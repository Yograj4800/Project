| Requirement | Status | Files changed | Validation |
|---|---|---|---|
| Strategy Engine tab | PASS | `dashboard.py`, `strategies.py` | Final `🧬 STRATEGY ENGINE` tab added; validator confirms it reads passive diagnostics only. |
| Strategy Heartbeat | PASS | `dashboard.py`, `strategies.py` | Sidebar heartbeat now reflects production-cycle timestamps, counts, and last error without controlling scheduling. |
| Alert Rejection Monitor | PASS | `dashboard.py`, `api_helper.py` | Added bounded rejection-detail logging, summary counters, clear actions, and detail table. |
| Re-entry Cooldown 2–10 | PASS | `dashboard.py` | Centralized `_configured_reentry_cooldown_mins()` clamps to 2–10 with default 5 and feeds existing cooldown reads only. |
| System Health | PASS | `dashboard.py` | Added read-only Strategy Engine, logger, cooldown, freshness, and registry rows while preserving existing V82 health rows. |
| Matrix telemetry | PASS | `dashboard.py` | Added compact Cache / Refresh / Cycles strip under Live Strategy Matrix heading using existing timestamps and counters. |
| AUTO-PILOT message | PASS | `dashboard.py` | Added full-width AUTO-PILOT OFF message box directly below telemetry strip. |
| Strategy result parity | PASS | `strategies.py`, `validate_v82_strategy_ui_selective_port.py` | Baseline AST checks plus deterministic DataFrame parity passed for protected strategies and both master brains. |
| Alert-generation parity | PASS | `dashboard.py`, `validate_v82_strategy_ui_selective_port.py` | Protected alert-registration and cooldown function bodies match baseline V82. |
| Zero UI history calls | PASS | `dashboard.py`, `validate_v82_strategy_ui_selective_port.py` | Validator confirms Strategy Engine tab contains no history-fetch calls. |
| Zero UI broker calls | PASS | `api_helper.py`, `dashboard.py`, `validate_v82_strategy_ui_selective_port.py` | Protected broker/history functions unchanged; UI additions are read-only. |
| No duplicate strategy execution | PASS | `dashboard.py`, `strategies.py`, `validate_v82_strategy_ui_selective_port.py` | Validator confirms Strategy Engine tab performs no strategy runs. |
| Validator exit code 0 | PASS | `validate_v82_strategy_ui_selective_port.py` | `python validate_v82_strategy_ui_selective_port.py` exited with code `0`. |

Files changed for the selective port:

- `v82/api_helper.py`
- `v82/dashboard.py`
- `v82/strategies.py`
- `v82/validate_v82_strategy_ui_selective_port.py`
- `v82/_validation_baseline/api_helper.py`
- `v82/_validation_baseline/dashboard.py`
- `v82/_validation_baseline/strategies.py`

Notes:

- The selective port preserves V82 alert-generation and strategy-decision behaviour; only UI, diagnostics, monitoring, and cooldown configuration wiring were updated.
- Before/after screenshots were not captured in this terminal-only run.
