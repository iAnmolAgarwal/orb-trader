"""Morning access-token helper — HUMAN IN THE LOOP, run before each session.

Kite access tokens expire daily (flushed early morning). This script:
  1. prints the Kite login URL,
  2. you log in IN YOUR BROWSER (password + your own 2FA),
  3. you paste back the `request_token` from the redirect URL,
  4. it exchanges the token (generate_session) and writes state/kite_token.json.

It deliberately automates NOTHING about login or 2FA — scraping the login
flow violates broker terms (spec §0.5). Do not "improve" this.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import Settings, ensure_runtime_dirs  # noqa: E402
from brokers.zerodha import (build_login_url, exchange_request_token,  # noqa: E402
                             write_token_file)


def main() -> int:
    settings = Settings.from_env()
    if not settings.kite_api_key or not settings.kite_api_secret:
        print("ERROR: KITE_API_KEY / KITE_API_SECRET missing from .env")
        return 1
    ensure_runtime_dirs()
    print("1) Open this URL in your browser and log in:\n")
    print("   " + build_login_url(settings.kite_api_key))
    print("\n2) After login you are redirected to your app's redirect URL.")
    print("   Copy the `request_token` query parameter from that URL.\n")
    request_token = input("3) Paste request_token here: ").strip()
    if not request_token:
        print("ERROR: empty request_token")
        return 1
    try:
        session = exchange_request_token(settings.kite_api_key,
                                         settings.kite_api_secret,
                                         request_token)
    except Exception as exc:
        print(f"ERROR: token exchange failed: {exc}")
        print("request_tokens are single-use and short-lived — log in again "
              "and retry promptly.")
        return 1
    path = write_token_file(session["access_token"])
    print(f"\nOK: access token for user {session.get('user_id', '?')} written "
          f"to {path}")
    print("Valid until Zerodha's early-morning flush tomorrow. Next: "
          "`python scripts/fetch_instruments.py`, then `python main.py --paper`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
