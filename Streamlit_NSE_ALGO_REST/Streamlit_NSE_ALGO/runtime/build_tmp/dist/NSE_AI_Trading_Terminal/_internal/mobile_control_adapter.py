from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta

from desktop_runtime import (
    NOT_WIRED_MOBILE_CONTROLS,
    SUPPORTED_MOBILE_CONTROLS,
    list_control_requests,
    queue_control_request,
)
from runtime_paths import MOBILE_ACCESS_CONFIG_PATH


DEFAULT_SESSION_TIMEOUT_MINUTES = 30
PASSWORD_SCHEME = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 200000


def generate_password_hash(password: str, *, salt: bytes | None = None, iterations: int = PASSWORD_ITERATIONS) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return (
        f"{PASSWORD_SCHEME}${iterations}$"
        f"{base64.urlsafe_b64encode(salt).decode('ascii')}$"
        f"{base64.urlsafe_b64encode(digest).decode('ascii')}"
    )


def verify_password(password: str, encoded_hash: str) -> bool:
    try:
        scheme, iterations_s, salt_b64, digest_b64 = encoded_hash.split("$", 3)
        if scheme != PASSWORD_SCHEME:
            return False
        iterations = int(iterations_s)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_b64.encode("ascii"))
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(expected, actual)
    except Exception:
        return False


def load_mobile_access_config() -> dict:
    if not MOBILE_ACCESS_CONFIG_PATH.exists():
        return {}
    try:
        data = json.loads(MOBILE_ACCESS_CONFIG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def mobile_access_ready() -> bool:
    config = load_mobile_access_config()
    return bool(config.get("username") and config.get("password_hash"))


def write_mobile_access_config(username: str, password: str, session_timeout_minutes: int = DEFAULT_SESSION_TIMEOUT_MINUTES) -> dict:
    MOBILE_ACCESS_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "username": username.strip(),
        "password_hash": generate_password_hash(password),
        "session_timeout_minutes": max(5, int(session_timeout_minutes or DEFAULT_SESSION_TIMEOUT_MINUTES)),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    MOBILE_ACCESS_CONFIG_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def get_mobile_access_metadata() -> dict:
    config = load_mobile_access_config()
    return {
        "configured": bool(config.get("username") and config.get("password_hash")),
        "username": config.get("username", ""),
        "session_timeout_minutes": int(config.get("session_timeout_minutes", DEFAULT_SESSION_TIMEOUT_MINUTES) or DEFAULT_SESSION_TIMEOUT_MINUTES),
        "config_path": str(MOBILE_ACCESS_CONFIG_PATH),
    }


def _session_secret(config: dict) -> bytes:
    material = f"{config.get('password_hash', '')}|{config.get('updated_at', '')}|{config.get('username', '')}"
    return hashlib.sha256(material.encode("utf-8")).digest()


def issue_mobile_session_token(username: str) -> tuple[str, datetime] | tuple[None, None]:
    config = load_mobile_access_config()
    expected_username = str(config.get("username", "")).strip()
    if not config or not expected_username or username.strip() != expected_username:
        return None, None
    timeout_minutes = int(config.get("session_timeout_minutes", DEFAULT_SESSION_TIMEOUT_MINUTES) or DEFAULT_SESSION_TIMEOUT_MINUTES)
    expires_at = datetime.now() + timedelta(minutes=max(5, timeout_minutes))
    payload = {
        "username": expected_username,
        "expires_at": expires_at.isoformat(timespec="seconds"),
    }
    payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_json).decode("ascii").rstrip("=")
    signature = hmac.new(_session_secret(config), payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return f"{payload_b64}.{sig_b64}", expires_at


def validate_mobile_session_token(token: str) -> tuple[bool, str, datetime | None]:
    raw_token = str(token or "").strip()
    if not raw_token or "." not in raw_token:
        return False, "", None
    config = load_mobile_access_config()
    if not config:
        return False, "", None
    try:
        payload_b64, sig_b64 = raw_token.split(".", 1)
        expected_sig = hmac.new(_session_secret(config), payload_b64.encode("ascii"), hashlib.sha256).digest()
        actual_sig = base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4))
        if not hmac.compare_digest(expected_sig, actual_sig):
            return False, "", None
        payload_json = base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4))
        payload = json.loads(payload_json.decode("utf-8"))
        username = str(payload.get("username", "")).strip()
        expires_raw = str(payload.get("expires_at", "")).strip()
        expires_at = datetime.fromisoformat(expires_raw)
        if username != str(config.get("username", "")).strip():
            return False, "", None
        if datetime.now() >= expires_at:
            return False, username, expires_at
        return True, username, expires_at
    except Exception:
        return False, "", None


def authenticate_mobile_user(username: str, password: str) -> tuple[bool, str, datetime | None]:
    config = load_mobile_access_config()
    if not config:
        return False, "mobile_access.json is missing. Run: python mobile_control_adapter.py --init", None
    if username.strip() != str(config.get("username", "")):
        return False, "Invalid username or password.", None
    if not verify_password(password, str(config.get("password_hash", ""))):
        return False, "Invalid username or password.", None
    timeout_minutes = int(config.get("session_timeout_minutes", DEFAULT_SESSION_TIMEOUT_MINUTES) or DEFAULT_SESSION_TIMEOUT_MINUTES)
    return True, "Authenticated.", datetime.now() + timedelta(minutes=max(5, timeout_minutes))


def request_control_action(
    request_type: str,
    source: str = "MOBILE",
    payload: dict | None = None,
    *,
    dedupe_keys: tuple[str, ...] = (),
) -> dict:
    request_type = str(request_type or "").upper()
    if request_type in NOT_WIRED_MOBILE_CONTROLS:
        return {
            "accepted": False,
            "status": "NOT_WIRED",
            "result_message": NOT_WIRED_MOBILE_CONTROLS[request_type],
            "request_type": request_type,
        }
    if request_type not in SUPPORTED_MOBILE_CONTROLS:
        return {
            "accepted": False,
            "status": "FAILED",
            "result_message": f"Unsupported control: {request_type}",
            "request_type": request_type,
        }

    payload = dict(payload or {})
    existing = list_control_requests()
    for item in reversed(existing):
        if str(item.get("request_type", "")).upper() != request_type:
            continue
        if dedupe_keys:
            item_payload = dict(item.get("request_payload", {}) or {})
            if any(str(item_payload.get(key, "") or "") != str(payload.get(key, "") or "") for key in dedupe_keys):
                continue
        if str(item.get("status", "")).upper() in {"QUEUED", "RUNNING", "PENDING", "PROCESSING"}:
            return {
                "accepted": False,
                "status": str(item.get("status", "QUEUED") or "QUEUED").upper(),
                "result_message": f"{request_type} already has an active desktop request.",
                "request_type": request_type,
                "request_id": item.get("request_id"),
            }
        break

    payload = {
        "request_id": str(uuid.uuid4()),
        "request_type": request_type,
        "requested_at": datetime.now().isoformat(timespec="seconds"),
        "source": source,
        "status": "QUEUED",
        "started_at": None,
        "completed_at": None,
        "result": "",
        "error": "",
        "request_payload": payload,
    }
    queue_control_request(payload)
    payload["accepted"] = True
    payload["result_message"] = "Request queued for the desktop engine."
    return payload


def request_feed_recovery(symbol: str | None = None, timeframe_key: str | None = None) -> dict:
    payload = {}
    if symbol:
        payload["symbol"] = symbol
    if timeframe_key:
        payload["timeframe_key"] = timeframe_key
    return request_control_action("RECOVER_FEED", payload=payload)


def request_broker_reconnect() -> dict:
    return request_control_action("BROKER_RECONNECT")


def request_websocket_restart() -> dict:
    return request_control_action("WEBSOCKET_RESTART")


def request_pause_alerts() -> dict:
    return request_control_action("PAUSE_ALERTS")


def request_resume_alerts() -> dict:
    return request_control_action("RESUME_ALERTS")


def request_refresh_mobile_status() -> dict:
    return request_control_action("REFRESH_MOBILE_STATUS")


def request_trade_exit(*, trade_id: str, alert_id: str, contract: str) -> dict:
    payload = {
        "trade_id": str(trade_id or "").strip(),
        "alert_id": str(alert_id or "").strip(),
        "contract": str(contract or "").strip(),
        "requested_by": "MOBILE",
        "reason": "MANUAL_MOBILE_EXIT",
    }
    return request_control_action("EXIT_TRADE", payload=payload, dedupe_keys=("trade_id", "alert_id", "contract"))


def request_raise_sl(
    *,
    trade_id: str,
    alert_id: str,
    contract: str,
    old_sl: float,
    requested_sl: float,
) -> dict:
    payload = {
        "trade_id": str(trade_id or "").strip(),
        "alert_id": str(alert_id or "").strip(),
        "contract": str(contract or "").strip(),
        "old_sl": float(old_sl or 0.0),
        "requested_sl": float(requested_sl or 0.0),
        "requested_by": "MOBILE",
    }
    return request_control_action("RAISE_SL", payload=payload, dedupe_keys=("trade_id", "alert_id", "contract"))


def get_control_request_status(limit: int = 20) -> list[dict]:
    return list(reversed(list_control_requests()[-limit:]))


def _init_cli() -> int:
    print(f"Writing mobile access config to: {MOBILE_ACCESS_CONFIG_PATH}")
    username = input("Username: ").strip()
    if not username:
        print("Username is required.")
        return 1
    password = getpass.getpass("Password: ")
    confirm = getpass.getpass("Confirm password: ")
    if not password:
        print("Password is required.")
        return 1
    if password != confirm:
        print("Passwords did not match.")
        return 1
    timeout_raw = input(f"Session timeout minutes [{DEFAULT_SESSION_TIMEOUT_MINUTES}]: ").strip()
    timeout_minutes = int(timeout_raw or DEFAULT_SESSION_TIMEOUT_MINUTES)
    write_mobile_access_config(username, password, timeout_minutes)
    print("mobile_access.json created successfully.")
    return 0


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--init":
        raise SystemExit(_init_cli())
    print("Usage: python mobile_control_adapter.py --init")
