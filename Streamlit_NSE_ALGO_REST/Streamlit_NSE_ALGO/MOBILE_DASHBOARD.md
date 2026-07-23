# Mobile Dashboard

## Architecture

The mobile dashboard is a separate Streamlit client for the existing desktop app.

Flow:

Broker -> Desktop Engine -> MarketCache / Strategy Engine / Guardian -> shared DB + runtime JSON snapshot -> Mobile Dashboard -> Tailscale -> Android

The desktop app remains the single source of truth.

## Single-Engine Rule

`mobile_dashboard.py` and `mobile_state_adapter.py` do not import `api_helper.py`, `market_cache.py`, `dashboard.py`, or `trade_guardian.py`.

The mobile layer reads only:

- `runtime/mobile_status.json`
- `runtime/runtime_state.json`
- `runtime/control_requests.json`
- `data/trading_data.db`
- `logs/api.log`

Desktop-side execution stays in `dashboard.py`, which now:

- publishes `runtime/mobile_status.json`
- processes `runtime/control_requests.json`
- reuses existing safe desktop hooks for supported controls

## Data Sources

| Mobile Field | Source | Read Method | Freshness | Fallback | Risk |
|---|---|---|---|---|---|
| NIFTY / ATM / CE / PE live cards | `runtime/mobile_status.json` published from desktop `MarketCache` | JSON read | desktop snapshot cadence | empty values | stale snapshot if desktop not running |
| Broker / WS / breaker / alert pause | `runtime/mobile_status.json` from desktop connection state | JSON read | desktop snapshot cadence | `UNKNOWN` | depends on desktop publisher |
| Active alerts | `runtime/mobile_status.json` first, then `open_live_alerts` table | JSON read, SQLite read-only | snapshot cadence / DB state | empty list | snapshot may be ahead of DB during a live cycle |
| Today's alert history | `trade_history` table | SQLite read-only | DB write cadence | empty list | no derived values invented |
| Guardian state | `runtime/mobile_status.json` from desktop Guardian manager | JSON read | desktop snapshot cadence | `UNKNOWN` | requires desktop publisher |
| P&L summary | `runtime/mobile_status.json` first, then `trade_history` + active alerts | JSON read, SQLite read-only | snapshot cadence / DB state | zeros and `N/A` | unrealized depends on current snapshot |
| Strategy summary | `runtime/mobile_status.json` from existing `_live_strategy_signal` | JSON read | desktop cycle cadence | empty summary | no strategy re-execution on mobile |
| API log view | `logs/api.log` | tail text read | file write cadence | empty list | log rotation truncates older lines |

## Mobile Pages

- `LIVE`: NIFTY, ATM, CE/PE, broker/WS/data/guardian/breaker summary, P&L
- `ALERTS`: active alerts first, then today's closed-trade history
- `GUARDIAN`: published Guardian state only
- `P&L`: realized, unrealized, total, wins/losses, compact history
- `HEALTH`: connection, cache age, strategy summary, runtime state, API log tail
- `CONTROL`: safe queued controls only

## Authentication

Application-level authentication uses `config/mobile_access.json`.

- Password is stored as PBKDF2-SHA256 hash
- No password is stored in source
- Session timeout comes from config
- Logout is available in the mobile UI

Create the file interactively:

```bash
python mobile_control_adapter.py --init
```

Template:

- `config/mobile_access.example.json`

## Control Request Architecture

Mobile controls do not execute broker or recovery logic directly.

Flow:

1. Mobile UI writes a request to `runtime/control_requests.json`
2. Desktop `dashboard.py` claims pending requests
3. Desktop executes an existing safe hook where available
4. Desktop writes status/result back to the same request file
5. Mobile UI displays current request status

Supported controls in M1:

- `BROKER_RECONNECT`
- `WEBSOCKET_RESTART`
- `PAUSE_ALERTS`
- `RESUME_ALERTS`
- `REFRESH_MOBILE_STATUS`

Not wired in M1:

- `RECOVER_FEED`

Reason:

The desktop app does not yet expose one centralized feed-recovery hook that reuses the existing circuit-breaker recovery flow end-to-end.

Emergency Exit is not implemented in M1.

## Refresh Rules

The mobile UI uses one lightweight fragment refresh every 4 seconds.

This refresh:

- reads JSON
- performs read-only SQLite queries
- tails `api.log`

It does not:

- create a broker session
- start WebSocket
- execute strategies
- start Guardian
- fetch historical candles
- place orders

## Tailscale Setup

Start the dashboard:

```bash
run_mobile_dashboard.bat
```

Then access:

```text
http://100.68.6.122:8600
```

If Windows Firewall prompts, allow private-network access for the Python interpreter that runs Streamlit.

## Testing Procedure

1. Start the desktop app and let it publish `runtime/mobile_status.json`
2. Run `python mobile_control_adapter.py --init`
3. Start `run_mobile_dashboard.bat`
4. Test `http://localhost:8600`
5. Test `http://100.68.6.122:8600` from another Tailscale device
6. Confirm mobile pages update without creating any second engine activity

## Android Mobile-Data Test

1. Keep desktop PC online and Tailscale connected
2. Enable Tailscale on the Android phone
3. Turn Wi-Fi off on the phone
4. Open `http://100.68.6.122:8600`
5. Log in with the mobile dashboard credentials
6. Confirm the header snapshot time keeps changing

Status for this Android-over-mobile-data test is `NOT TESTED` unless you run it from the phone.

## Troubleshooting

- If login is blocked, create `config/mobile_access.json` with `python mobile_control_adapter.py --init`
- If live values are empty, confirm the desktop app is running and `runtime/mobile_status.json` is updating
- If control requests stay pending, confirm the desktop dashboard is open and processing reruns
- If Tailscale access fails, confirm the PC and phone are both connected to the same tailnet
- If localhost works but Tailscale does not, review Windows Firewall inbound rules for Python/Streamlit port `8600`

## Known Limitations

- `RECOVER_FEED` is intentionally not wired in M1
- Guardian cycle age is only as good as the published desktop state
- Unrealized P&L depends on current published price freshness
- Android/Tailscale live-device validation has not been performed in this implementation pass
- No mobile order placement or emergency exit is included

## Requirement Status

| Requirement | Files Changed | Implementation | Validation | Status |
|---|---|---|---|---|
| Separate mobile Streamlit app | `mobile_dashboard.py` | New companion UI | syntax/import validation | PASS |
| Read-only adapter layer | `mobile_state_adapter.py` | JSON + read-only SQLite access only | import validation | PASS |
| Safe control queue | `mobile_control_adapter.py`, `desktop_runtime.py`, `dashboard.py` | queued JSON requests processed by desktop | syntax/import validation | PASS |
| No duplicate engine activity | `mobile_dashboard.py`, `mobile_state_adapter.py` | no imports of engine-side modules in mobile layer | module import checks | PASS |
| Live / Alerts / Guardian / P&L / Health / Control pages | `mobile_dashboard.py` | all 6 pages added | local render start validation | PASS |
| Application-level auth | `mobile_control_adapter.py`, `config/mobile_access.example.json` | PBKDF2 hashed password config | code-path validation | PASS |
| Tailscale-ready run command | `run_mobile_dashboard.bat`, `run_mobile_dashboard.ps1` | binds `0.0.0.0:8600` | script inspection | PASS |
| Recover Data Feed control | `mobile_control_adapter.py`, `dashboard.py` | explicit not-wired state | UI/status path review | NOT IMPLEMENTED |
| Android mobile-data validation | none | user-run only | not executed here | NOT TESTED |
| Live-market validation | none | requires market session | not executed here | NOT LIVE-MARKET VALIDATED |
