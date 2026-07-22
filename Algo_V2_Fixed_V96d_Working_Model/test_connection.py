"""
test_connection.py - Broker session diagnostics
Run: python test_connection.py

Uses the application's authoritative BrokerSessionManager path so the test
never constructs a second SmartConnect session.
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import api_helper


def main() -> int:
    print("\n" + "=" * 60)
    print("  Angel One Broker Session Diagnostic")
    print("=" * 60 + "\n")

    result = api_helper.test_existing_broker_connection()
    for step in result.get("steps", []):
        print(step)

    print("\nDiagnostics:")
    print(json.dumps(result.get("diagnostics", {}), indent=2))

    if result.get("ok"):
        print("\nResult: existing authoritative session is healthy.")
        return 0

    print("\nResult: no reusable session is active yet.")
    print("Launch the dashboard once so BrokerSessionManager can establish the session,")
    print("then re-run this diagnostic to confirm login_count stays at 1.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
