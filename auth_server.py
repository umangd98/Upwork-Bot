"""
auth_server.py — Connect to Upwork from a terminal (entrypoint.py --cli).

Prints the authorize URL and waits for you to paste the callback URL. In a browser, use the
portal's /login instead (access.py).
"""

import os
import sys

# Allow OAuth2 over plain HTTP (needed for localhost development)
os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

import upwork

from upwork_client import build_config, save_token


def run_cli_auth() -> None:
    """Interactive CLI-based OAuth2 flow."""
    client = upwork.Client(build_config())
    authorization_url, _state = client.get_authorization_url()

    print("\n🔐  Upwork OAuth2 — CLI Mode")
    print("=" * 60)
    print("1. Open the following URL in your browser:\n")
    print(f"   {authorization_url}\n")
    print("2. Authorize the application.")
    print("3. You will be redirected to a URL (it may fail to load).")
    print("   Copy the FULL URL from your browser's address bar")
    print("   and paste it below.\n")

    callback_url = input("Paste callback URL here: ").strip()
    if not callback_url:
        print("❌  No URL provided. Exiting.")
        sys.exit(1)

    try:
        token = client.get_access_token(callback_url)
        save_token(token)
        print("\n✅  Authentication successful! Tokens saved.")
    except Exception as exc:
        print(f"\n❌  Token exchange failed: {exc}")
        sys.exit(1)
