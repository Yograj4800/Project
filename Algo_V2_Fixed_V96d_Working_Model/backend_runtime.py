from __future__ import annotations

import json
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, Optional

import api_helper
from trade_guardian import GuardianAction, get_or_create_manager

IST = timezone(timedelta(hours=5, minutes=30))


def _now_iso() -> str:
    return datetime.now(IST).isoformat()


def _runtime_log(msg: str) -> None:
    try:
        api_helper._log(msg)
    except Exception:
        pass


@dataclass
class BackendConfigSnapshot:
    trading_mode_requested: str = "PAPER"
    trading_mode_applied: str = "PAPER"
    trading_mode_effective: str = "PAPER"
    guardian_authority_requested: bool = True
    guardian_authority_applied: bool = True
    guardian_authority_effective: bool = True
    global_portfolio_authority_requested: str = "OFF"
    global_portfolio_authority_applied: str = "OFF"
    global_portfolio_authority_effective: str = "OFF"
    legacy_admission_requested: bool = True
    legacy_admission_applied: bool = True
    legacy_admission_effective: bool = True
    live_history_mode_requested: str = "MINIMAL_REQUIRED_ONLY"
    live_history_mode_applied: str = "MINIMAL_REQUIRED_ONLY"
    live_history_mode_effective: str = "MINIMAL_REQUIRED_ONLY"
    source: str = "backend_default"
    requested_timestamp: str = field(default_factory=_now_iso)
    applied_timestamp: str = field(default_factory=_now_iso)
    ack: str = "APPLIED"
    configuration_version: int = 1

    def to_dict(self) -> dict:
        return dict(self.__dict__)


class BackendConfigService:
    def __init__(self):
        self._lock = threading.RLock()
        self._path = os.path.join(api_helper.RUNTIME_STATE_DIR, "backend_config.json")
        self._snapshot = BackendConfigSnapshot()
        self._load()
        self._apply_to_process()

    def _load(self) -> None:
        if not os.path.exists(self._path):
            self._save()
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._snapshot = BackendConfigSnapshot(**{**self._snapshot.to_dict(), **data})
        except Exception as exc:
            _runtime_log(f"[BackendConfig] load failed: {exc}")

    def _save(self) -> None:
        try:
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._snapshot.to_dict(), fh, indent=2)
            os.replace(tmp, self._path)
        except Exception as exc:
            _runtime_log(f"[BackendConfig] save failed: {exc}")

    def _apply_to_process(self) -> None:
        api_helper._GLOBAL_AUTHORITY_MODE = bool(self._snapshot.guardian_authority_effective)
        api_helper._GLOBAL_PORTFOLIO_AUTHORITY = str(self._snapshot.global_portfolio_authority_effective)
        api_helper._TRADING_MODE_DEFAULT = str(self._snapshot.trading_mode_effective)
        api_helper._LEGACY_ADMISSION_DEFAULT = bool(self._snapshot.legacy_admission_effective)
        api_helper._HISTORY_STATE["mode"] = str(self._snapshot.live_history_mode_effective)

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot.to_dict()

    def update(self, **changes: Any) -> dict:
        with self._lock:
            now = _now_iso()
            for key, value in changes.items():
                if hasattr(self._snapshot, key):
                    setattr(self._snapshot, key, value)
            self._snapshot.applied_timestamp = now
            self._snapshot.requested_timestamp = now
            self._snapshot.configuration_version += 1
            self._snapshot.ack = "APPLIED"
            self._apply_to_process()
            self._save()
            return self._snapshot.to_dict()


class BackendStateStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._active_alerts: Dict[str, dict] = api_helper.load_open_live_alerts(today_only=True)
        self._closed_alerts: list[dict] = api_helper.load_trade_history(days=7)
        self._acks: list[dict] = []

    def active_alerts(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._active_alerts.items()}

    def put_active(self, alert: dict) -> None:
        contract = str(alert.get("Contract", "")).strip()
        if not contract:
            return
        with self._lock:
            self._active_alerts[contract] = dict(alert)
        api_helper.save_alert_full_state(alert)

    def pop_active(self, contract: str) -> Optional[dict]:
        with self._lock:
            alert = self._active_alerts.pop(contract, None)
        if alert:
            api_helper.delete_open_live_alert_state(contract)
        return alert

    def close_alert(self, contract: str, *, exit_reason: str, exit_price: float, action: str = "EXIT") -> Optional[dict]:
        alert = self.pop_active(contract)
        if not alert:
            return None
        entry = float(alert.get("Entry", 0) or 0)
        qty = int(alert.get("_lots", 1) or 1) * int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE)
        pnl_pct = ((float(exit_price) - entry) / entry * 100.0) if entry > 0 else 0.0
        pnl_inr = (float(exit_price) - entry) * qty
        alert["Status"] = "CLOSED"
        alert["Action"] = action
        alert["Exit Reason"] = exit_reason
        alert["Exit Price"] = float(exit_price)
        alert["Exit Time"] = datetime.now().strftime("%d-%b %H:%M")
        api_helper.save_closed_trade(alert, exit_reason, pnl_pct, pnl_inr)
        with self._lock:
            self._closed_alerts.append(dict(alert))
        self.add_ack({"contract": contract, "action": action, "reason": exit_reason, "ts": _now_iso()})
        return alert

    def add_ack(self, ack: dict) -> None:
        with self._lock:
            self._acks.append(dict(ack))
            self._acks = self._acks[-100:]

    def acks(self) -> list[dict]:
        with self._lock:
            return list(self._acks)


class HeartbeatRegistry:
    DEFAULTS = {
        "AUTH": 120.0,
        "REST": 60.0,
        "HISTORY": 60.0,
        "WEBSOCKET": 15.0,
        "TICKS": 15.0,
        "LIVE_CANDLE_BUILDER": 15.0,
        "STRATEGY_ENGINE": 15.0,
        "ALERT_PIPELINE": 15.0,
        "GUARDIAN": 15.0,
        "MOBILE_WORKER": 30.0,
        "STATE_PUBLISHER": 30.0,
        "STREAMLIT_UI": 60.0,
    }

    def __init__(self):
        self._lock = threading.RLock()
        self._items = {
            name: {
                "state": "idle",
                "last_started_at": None,
                "last_success_at": None,
                "last_duration_ms": 0.0,
                "stale_after_sec": stale,
                "last_error": "",
                "restart_count": 0,
                "current_work_id": "",
            }
            for name, stale in self.DEFAULTS.items()
        }

    def begin(self, name: str, work_id: str = "") -> float:
        with self._lock:
            hb = self._items[name]
            hb["state"] = "running"
            hb["last_started_at"] = _now_iso()
            hb["current_work_id"] = work_id
        return time.perf_counter()

    def end(self, name: str, started: float, *, ok: bool, error: str = "") -> None:
        with self._lock:
            hb = self._items[name]
            hb["last_duration_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            hb["state"] = "healthy" if ok else "error"
            hb["last_error"] = "" if ok else str(error)[:200]
            if ok:
                hb["last_success_at"] = _now_iso()
            hb["current_work_id"] = ""

    def restart(self, name: str) -> None:
        with self._lock:
            self._items[name]["restart_count"] += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._items.items()}


class GuardianService:
    def __init__(self, state_store: BackendStateStore, config: BackendConfigService, heartbeats: HeartbeatRegistry):
        self._state_store = state_store
        self._config = config
        self._heartbeats = heartbeats
        self._manager = get_or_create_manager()

    @property
    def manager(self):
        return self._manager

    def start_for_alert(self, alert: dict) -> bool:
        authority = bool(self._config.snapshot().get("guardian_authority_effective", True))
        contract = str(alert.get("Contract", ""))
        opp = ""
        if contract.endswith("CE"):
            opp = contract[:-2] + "PE"
        elif contract.endswith("PE"):
            opp = contract[:-2] + "CE"
        return self._manager.start_guardian(
            contract=contract,
            entry_price=float(alert.get("Entry", 0) or 0),
            entry_snapshot=alert.get("Entry Snapshot", {}) or {},
            strategy=str(alert.get("Strategy", "")),
            lots=int(alert.get("_lots", 1) or 1),
            lot_size=int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE),
            opposite_contract=opp,
            target_price=float(alert.get("Target", 0) or 0),
            partial_booking_enabled=bool(alert.get("_partial_booking_enabled", True)),
            partial_booking_pct=int(alert.get("_partial_booking_pct", 50) or 50),
            authority_mode=authority,
        )

    def process_actions(self) -> list[dict]:
        started = self._heartbeats.begin("GUARDIAN", "drain_actions")
        applied: list[dict] = []
        try:
            for ga in self._manager.get_pending_actions():
                action_name = getattr(ga, "action", "")
                contract = getattr(ga, "contract", "")
                if contract and contract in self._state_store.active_alerts():
                    alert = self._state_store.active_alerts()[contract]
                    if action_name in ("TRAIL_SL", "TRAIL_TARGET"):
                        if getattr(ga, "new_sl", None) is not None:
                            alert["Current Stop Loss"] = float(ga.new_sl)
                        if getattr(ga, "new_target", None) is not None:
                            alert["Current Target"] = float(ga.new_target)
                        alert["Action Notes"] = str(getattr(ga, "reason", "") or action_name)
                        self._state_store.put_active(alert)
                        applied.append({"contract": contract, "action": action_name})
                    elif action_name and "EXIT" in action_name:
                        self._state_store.close_alert(
                            contract,
                            exit_reason=str(getattr(ga, "reason", action_name)),
                            exit_price=float(getattr(ga, "live_price", alert.get("Current Price", alert.get("Entry", 0))) or 0),
                            action=action_name,
                        )
                        self._manager.stop_guardian(contract)
                        applied.append({"contract": contract, "action": action_name})
            self._heartbeats.end("GUARDIAN", started, ok=True)
            return applied
        except Exception as exc:
            self._heartbeats.end("GUARDIAN", started, ok=False, error=str(exc))
            raise


class AlertPipelineService:
    def __init__(self, state_store: BackendStateStore, guardian_service: GuardianService, config: BackendConfigService, heartbeats: HeartbeatRegistry):
        self._state_store = state_store
        self._guardian_service = guardian_service
        self._config = config
        self._heartbeats = heartbeats

    def register_paper_alert(self, alert: dict) -> dict:
        started = self._heartbeats.begin("ALERT_PIPELINE", str(alert.get("Contract", "")))
        try:
            alert = dict(alert)
            alert.setdefault("Status", "OPEN")
            alert.setdefault("Action", "BUY")
            alert.setdefault("Arrival Time", datetime.now().strftime("%Y-%m-%d %H:%M"))
            alert["_partial_booking_enabled"] = bool(alert.get("_partial_booking_enabled", True))
            alert["_partial_booking_pct"] = int(alert.get("_partial_booking_pct", 50) or 50)
            alert["_trading_mode"] = self._config.snapshot()["trading_mode_effective"]
            self._state_store.put_active(alert)
            self._guardian_service.start_for_alert(alert)
            self._heartbeats.end("ALERT_PIPELINE", started, ok=True)
            return alert
        except Exception as exc:
            self._heartbeats.end("ALERT_PIPELINE", started, ok=False, error=str(exc))
            raise


class MobileCommandService:
    def __init__(self, state_store: BackendStateStore, heartbeats: HeartbeatRegistry):
        self._state_store = state_store
        self._heartbeats = heartbeats

    def process(self, command: dict) -> dict:
        started = self._heartbeats.begin("MOBILE_WORKER", str(command.get("command", "")))
        try:
            cmd = str(command.get("command", "")).upper()
            contract = str(command.get("contract", ""))
            if cmd == "EXIT":
                alert = self._state_store.active_alerts().get(contract)
                if not alert:
                    raise KeyError(contract)
                exit_price = float(alert.get("Current Price", alert.get("Entry", 0)) or 0)
                self._state_store.close_alert(contract, exit_reason="MOBILE EXIT", exit_price=exit_price, action="MOBILE_EXIT")
            elif cmd == "RAISE_SL":
                alert = self._state_store.active_alerts().get(contract)
                if not alert:
                    raise KeyError(contract)
                new_sl = float(command.get("new_sl", alert.get("Current Stop Loss", alert.get("Stop Loss", 0))) or 0)
                alert["Current Stop Loss"] = new_sl
                alert["Action Notes"] = "MOBILE RAISE SL"
                self._state_store.put_active(alert)
                self._state_store.add_ack({"contract": contract, "action": "MOBILE_RAISE_SL", "new_sl": new_sl, "ts": _now_iso()})
            else:
                raise ValueError(f"Unsupported command: {cmd}")
            self._heartbeats.end("MOBILE_WORKER", started, ok=True)
            return {"ok": True, "command": cmd, "contract": contract}
        except Exception as exc:
            self._heartbeats.end("MOBILE_WORKER", started, ok=False, error=str(exc))
            return {"ok": False, "error": str(exc), "command": command.get("command", "")}


class RuntimeWatchdogService:
    def __init__(self, heartbeats: HeartbeatRegistry):
        self._heartbeats = heartbeats
        self._workers: Dict[str, Callable[[], None]] = {}

    def register_worker(self, name: str, restart_cb: Callable[[], None]) -> None:
        self._workers[name] = restart_cb

    def recover_targeted(self, name: str) -> None:
        self._heartbeats.restart(name)
        cb = self._workers.get(name)
        if cb:
            cb()


class BackendRuntime:
    def __init__(self):
        self.config = BackendConfigService()
        self.state_store = BackendStateStore()
        self.heartbeats = HeartbeatRegistry()
        self.guardian_service = GuardianService(self.state_store, self.config, self.heartbeats)
        self.alert_pipeline = AlertPipelineService(self.state_store, self.guardian_service, self.config, self.heartbeats)
        self.mobile_commands = MobileCommandService(self.state_store, self.heartbeats)
        self.watchdog = RuntimeWatchdogService(self.heartbeats)

    def snapshot(self) -> dict:
        return {
            "config": self.config.snapshot(),
            "active_alerts": self.state_store.active_alerts(),
            "acks": self.state_store.acks(),
            "heartbeats": self.heartbeats.snapshot(),
        }


_BACKEND_RUNTIME: Optional[BackendRuntime] = None
_BACKEND_RUNTIME_LOCK = threading.Lock()


def get_backend_runtime() -> BackendRuntime:
    global _BACKEND_RUNTIME
    with _BACKEND_RUNTIME_LOCK:
        if _BACKEND_RUNTIME is None:
            _BACKEND_RUNTIME = BackendRuntime()
    return _BACKEND_RUNTIME
