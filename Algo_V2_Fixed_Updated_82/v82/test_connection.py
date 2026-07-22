"""
test_connection.py — Standalone Angel One API Connection Tester
Run:  python test_connection.py
No Streamlit needed. Run this FIRST to verify your API works.
"""

import os
import sys
import time

# ── Kill system proxy BEFORE requests is imported ─────────────────────────────
# Windows has a dead proxy at 127.0.0.1:9 in IE/registry (WinError 10061).
for _pk in ("HTTP_PROXY","HTTPS_PROXY","http_proxy","https_proxy","ALL_PROXY","all_proxy"):
    os.environ.pop(_pk, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

# Monkey-patch requests.Session so trust_env=False on every session (incl. SmartConnect's)
import requests as _req
_orig_init = _req.Session.__init__
def _no_proxy_init(self, *a, **kw):
    _orig_init(self, *a, **kw)
    self.trust_env = False
    self.proxies   = {"http": "", "https": ""}
_req.Session.__init__ = _no_proxy_init

print("\n" + "="*60)
print("  Angel One SmartAPI — Connection Test")
print("="*60 + "\n")

# ─── Step 1: Package check ───────────────────────────────────────
print("[1/6] Checking required packages...")
missing = []
try:
    from SmartApi import SmartConnect
    print("      ✅ SmartApi (smartapi-python) — OK")
except ImportError:
    missing.append("smartapi-python")
    print("      ❌ SmartApi NOT FOUND")

try:
    import pyotp
    print("      ✅ pyotp — OK")
except ImportError:
    missing.append("pyotp")
    print("      ❌ pyotp NOT FOUND")

if missing:
    print(f"\n  ⚠️  Missing packages: {', '.join(missing)}")
    print("  Run this command and restart:\n")
    print(f"      pip install {' '.join(missing)}\n")
    sys.exit(1)

# ─── Step 2: Read credentials ────────────────────────────────────
print("\n[2/6] Reading credentials from .env ...")

env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if not os.path.exists(env_path):
    print(f"      ❌ .env file not found at: {env_path}")
    sys.exit(1)

try:
    from dotenv import load_dotenv
    load_dotenv(env_path, override=True)
except ImportError:
    # manual parse fallback
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

def _clean(val):
    v = (val or "").strip()
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        v = v[1:-1].strip()
    return v

API_KEY     = _clean(os.getenv("API_KEY",     ""))
CLIENT_ID   = _clean(os.getenv("CLIENT_ID",   ""))
PIN         = _clean(os.getenv("PIN",         ""))
TOTP_SECRET = _clean(os.getenv("TOTP_SECRET", ""))

print(f"      API_KEY     = {API_KEY[:4]}{'*'*max(0,len(API_KEY)-4)}  (len={len(API_KEY)})")
print(f"      CLIENT_ID   = {CLIENT_ID}  (len={len(CLIENT_ID)})")
print(f"      PIN         = {'*'*len(PIN)}  (len={len(PIN)})")
print(f"      TOTP_SECRET = {TOTP_SECRET[:4]}{'*'*max(0,len(TOTP_SECRET)-4)}  (len={len(TOTP_SECRET)})")

missing_creds = [n for n,v in [("API_KEY",API_KEY),("CLIENT_ID",CLIENT_ID),
                                 ("PIN",PIN),("TOTP_SECRET",TOTP_SECRET)] if not v]
if missing_creds:
    print(f"\n      ❌ Missing in .env: {', '.join(missing_creds)}")
    print("      Edit .env and fill in all four values, then re-run.")
    sys.exit(1)
print("      ✅ All credentials present")

# ─── Step 3: TOTP ────────────────────────────────────────────────
print("\n[3/6] Generating TOTP...")
try:
    totp_code = pyotp.TOTP(TOTP_SECRET).now()
    print(f"      ✅ TOTP = {totp_code}  (valid for ~{30 - int(time.time()) % 30}s more)")
except Exception as e:
    print(f"      ❌ TOTP error: {e}")
    print("      TOTP_SECRET must be the base-32 secret from AngelOne (not the QR image URL).")
    sys.exit(1)

# ─── Step 4: SmartConnect + generateSession ──────────────────────
print("\n[4/6] Calling generateSession...")
try:
    api = SmartConnect(api_key=API_KEY)

    # Kill Windows registry proxy on the session
    _s = (getattr(api, '_SmartConnect__session', None) or
          getattr(api, 'reqsession', None) or
          getattr(api, 'session', None))
    if _s and hasattr(_s, 'trust_env'):
        _s.trust_env = False
        _s.proxies   = {"http": "", "https": ""}
        print("      ✅ Proxy disabled (trust_env=False)")
    else:
        print("      ⚠  Could not find session obj — proxy may still apply")

    data = api.generateSession(CLIENT_ID, PIN, totp_code)

    status = data.get("status")
    msg    = data.get("message", "")
    print(f"      status  = {status}")
    print(f"      message = {msg}")

    if data.get("data"):
        d = data["data"]
        jwt = str(d.get("jwtToken",""))
        print(f"      jwtToken (first 20 chars) = {jwt[:20]}...")
        print(f"      refreshToken present = {bool(d.get('refreshToken'))}")
    else:
        print(f"      ❌ No data in response: {data}")

    if not status:
        print(f"\n  ❌ LOGIN FAILED: {msg}")
        print("  Common causes:")
        print("    • Wrong PIN (it's your 4-digit AngelOne MPIN, not account password)")
        print("    • TOTP window expired — re-run within 30s")
        print("    • API key not active — check AngelOne dashboard → Apps")
        print("    • Account locked — too many failed attempts")
        sys.exit(1)

    print("      ✅ generateSession: LOGIN SUCCESSFUL")

except Exception as e:
    print(f"      ❌ Exception: {e}")
    import traceback; traceback.print_exc()
    sys.exit(1)

# ─── Step 5: generateToken (CRITICAL — was missing in old code) ──
print("\n[5/6] Calling generateToken(refreshToken)...")
try:
    refresh_token = data["data"]["refreshToken"]
    tok_resp = api.generateToken(refresh_token)
    new_jwt  = str(tok_resp.get("data",{}).get("jwtToken","") if tok_resp.get("data") else "")
    print(f"      ✅ generateToken OK — new JWT: {new_jwt[:20]}...")
except Exception as e:
    print(f"      ⚠️  generateToken error (non-fatal, continuing): {e}")

# ─── Step 6: Live LTP fetch ──────────────────────────────────────
print("\n[6/6] Fetching live LTP for NIFTY 50, BANKNIFTY, SENSEX...")

TEST_INSTRUMENTS = [
    ("NSE", "Nifty 50",  "99926000", "NIFTY 50"),
    ("NSE", "Nifty Bank","99926009", "BANKNIFTY"),
    ("BSE", "SENSEX",    "99919000", "SENSEX"),
]

all_ok = True
for exch, sym, token, label in TEST_INSTRUMENTS:
    try:
        r = api.ltpData(exch, sym, token)
        if r and r.get("status") and r.get("data"):
            ltp = r["data"].get("ltp","N/A")
            print(f"      ✅ {label:12s} ltpData  → ₹{ltp:>12,}")
        else:
            # fallback: getMarketData
            r2 = api.getMarketData("FULL", {exch: [token]})
            if r2 and r2.get("data") and r2["data"].get("fetched"):
                ltp = r2["data"]["fetched"][0].get("ltp","N/A")
                print(f"      ✅ {label:12s} mktData  → ₹{ltp:>12,}")
            else:
                print(f"      ⚠️  {label:12s} — ltpData: {r}, mktData: {r2}")
                all_ok = False
    except Exception as e:
        print(f"      ❌ {label:12s} error: {e}")
        all_ok = False

print("\n" + "="*60)
if all_ok:
    print("  🎉 ALL TESTS PASSED — API is working correctly!")
    print("  You can now start the dashboard: python -m streamlit run dashboard.py")
else:
    print("  ⚠️  Some tests had warnings — check output above.")
    print("  Core login works; individual instrument fetches may need token refresh.")
print("="*60 + "\n")
