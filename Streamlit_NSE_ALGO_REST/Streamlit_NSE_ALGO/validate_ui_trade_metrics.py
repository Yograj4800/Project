from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import api_helper


ROOT = Path(__file__).resolve().parent
MOBILE_DASHBOARD = ROOT / "mobile_dashboard.py"
MOBILE_STATE_ADAPTER = ROOT / "mobile_state_adapter.py"
DASHBOARD = ROOT / "dashboard.py"
MOBILE_CONTROL_ADAPTER = ROOT / "mobile_control_adapter.py"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _check(condition: bool, name: str, detail: str) -> tuple[str, str, str]:
    return ("PASS" if condition else "FAIL", name, detail)


def _card_order_check(source: str) -> tuple[str, str, str]:
    start = source.find("def _render_market_snapshot")
    end = source.find("_render_html_grid(cards)", start)
    snippet = source[start:end] if start >= 0 and end >= 0 else source
    labels = [
        "Market Phase",
        "Tick Freshness",
        "ATM Strike",
        "NIFTY 50",
        "ATM CE",
        "ATM PE",
    ]
    positions = [snippet.find(label) for label in labels]
    return _check(
        all(pos >= 0 for pos in positions) and positions == sorted(positions),
        "mobile-market-order",
        "LIVE cards render as Market Phase, Tick Freshness, ATM Strike, NIFTY 50, ATM CE, ATM PE.",
    )


def _removed_health_fields_check(source: str) -> list[tuple[str, str, str]]:
    removed = ["Shutdown", "Build", "Commit", "Dash SHA", "Guardian SHA", "Market SHA", "Authority SHA"]
    return [_check(label not in source, f"mobile-health-{label.lower().replace(' ', '-')}", f"{label} removed from mobile health strip.") for label in removed]


def _status_pill_check(source: str) -> tuple[str, str, str]:
    return _check(
        'label_text.upper() == status_text.upper()' in source and 'f"{label_text}: {status_text}"' in source,
        "mobile-status-pill",
        "Status pill collapses duplicate labels such as CLOSED:CLOSED.",
    )


def _history_payload_check(source: str) -> list[tuple[str, str, str]]:
    required_tokens = [
        '"invested_amount"',
        '"roi_pct"',
        '"quantity"',
        '"lot_count"',
        '"lot_size"',
        '"exit_reason"',
        "exit_reason, lots, lot_size",
    ]
    return [_check(token in source, f"history-payload-{idx}", f"Contains {token}.") for idx, token in enumerate(required_tokens, start=1)]


def _desktop_log_columns_check(source: str) -> list[tuple[str, str, str]]:
    checks = [
        _check('"Invested"' in source, "desktop-log-invested", "Desktop alert log exposes Invested column."),
        _check('"ROI %"' in source, "desktop-log-roi", "Desktop alert log exposes ROI % column."),
        _check('subset=[col for col in ["ROI %", "Profit (₹)"] if col in _disp.columns]' in source, "desktop-log-coloring", "Desktop alert log colors ROI % and Profit (₹)."),
    ]
    return checks


def _trade_metric_math_check() -> list[tuple[str, str, str]]:
    explicit_quantity = {"entry_price": 100.0, "quantity": 1300, "profit_inr": 1300.0}
    lot_count_row = {"entry_price": 100.0, "lot_count": 2, "lot_size": 65, "profit_inr": 650.0}
    missing_quantity = {"entry_price": 100.0, "profit_inr": 500.0}
    legacy_missing = {"Entry": "₹100.00", "Profit (₹)": "₹500", "Profit %": "+5.00%"}
    private_lots = {"entry_price": 100.0, "_lots": 1, "_lot_size": 65, "profit_inr": 325.0}
    return [
        _check(api_helper.calculate_trade_quantity(explicit_quantity) == 1300, "metric-explicit-quantity", "Explicit quantity is used as-is."),
        _check(api_helper.calculate_invested_amount(explicit_quantity) == 130000.0, "metric-explicit-invested", "Invested amount uses explicit quantity."),
        _check(api_helper.calculate_trade_quantity(lot_count_row) == 130, "metric-lot-count-quantity", "lot_count and lot_size derive quantity."),
        _check(api_helper.calculate_invested_amount(lot_count_row) == 13000.0, "metric-lot-count-invested", "lot_count row invested amount is correct."),
        _check(api_helper.calculate_trade_quantity(missing_quantity) is None, "metric-missing-quantity", "Missing quantity fields do not invent quantity."),
        _check(api_helper.calculate_invested_amount(missing_quantity) is None, "metric-missing-invested", "Missing quantity fields produce no invested amount."),
        _check(api_helper.calculate_trade_roi_pct(missing_quantity) is None, "metric-missing-roi", "Missing quantity fields produce no ROI."),
        _check(api_helper.normalize_trade_metrics(legacy_missing).get("invested_amount") is None, "metric-legacy-invested", "Legacy rows without quantity display Invested as N/A."),
        _check(api_helper.normalize_trade_metrics(legacy_missing).get("roi_pct") is None, "metric-legacy-roi", "Legacy rows without quantity display ROI as N/A."),
        _check(api_helper.calculate_trade_quantity(private_lots) == 65, "metric-private-lots", "Explicit _lots and _lot_size derive quantity."),
    ]


def _credential_masking_check() -> list[tuple[str, str, str]]:
    import_result = subprocess.run(
        [sys.executable, "-c", "import api_helper"],
        cwd=str(ROOT),
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    combined_output = f"{import_result.stdout}\n{import_result.stderr}"
    unmasked_client_id = re.search(r"CLIENT_ID=[A-Z0-9]{8,}", combined_output)
    return [
        _check(api_helper.mask_secret("AACI136273") != "AACI136273", "mask-client-id", "mask_secret masks client IDs."),
        _check(api_helper.mask_secret("LKUUABCD1234") == "LKUU****", "mask-api-key", "mask_secret keeps only a short prefix."),
        _check(unmasked_client_id is None, "mask-import-stdout", "Import stdout does not expose an unmasked CLIENT_ID."),
    ]


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    mobile_dashboard_source = _read(MOBILE_DASHBOARD)
    mobile_state_adapter_source = _read(MOBILE_STATE_ADAPTER)
    dashboard_source = _read(DASHBOARD)

    checks: list[tuple[str, str, str]] = []
    checks.append(_card_order_check(mobile_dashboard_source))
    checks.extend(_removed_health_fields_check(mobile_dashboard_source))
    checks.append(_status_pill_check(mobile_dashboard_source))
    checks.extend(_history_payload_check(mobile_state_adapter_source))
    checks.extend(_desktop_log_columns_check(dashboard_source))
    checks.extend(_trade_metric_math_check())
    checks.extend(_credential_masking_check())
    checks.append(_check(MOBILE_CONTROL_ADAPTER.exists(), "mobile-control-source", "mobile_control_adapter.py exists in source tree."))

    for status, name, detail in checks:
        print(f"{status} | {name} | {detail}")

    return 0 if all(status == "PASS" for status, _, _ in checks) else 2


if __name__ == "__main__":
    raise SystemExit(main())
