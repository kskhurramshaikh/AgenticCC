"""One-time Google sign-in for the agents' Google tools (run again only if access is revoked).

    python google_auth.py

Needs GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env (a "Desktop app" OAuth client in the Google
Cloud project). It prints a link; open it, sign in with the Blockverse account and allow. Your browser then
lands on a localhost page that may not load. Copy that page's full address and paste it here. The refresh
token is written into .env as GOOGLE_REFRESH_TOKEN.
"""
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

from dotenv import dotenv_values

from google_tools import SCOPES

ENV = Path(__file__).resolve().parent / ".env"
REDIRECT = "http://localhost:8765/"


def main() -> None:
    cfg = dotenv_values(ENV)
    cid, secret = cfg.get("GOOGLE_CLIENT_ID"), cfg.get("GOOGLE_CLIENT_SECRET")
    if not cid or not secret:
        raise SystemExit("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env first.")
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": REDIRECT, "response_type": "code", "scope": " ".join(SCOPES),
        "access_type": "offline", "prompt": "consent"})
    print("\nOpen this link, sign in with the Blockverse account and click Allow:\n\n" + url + "\n")
    pasted = input("Paste the full address of the page you land on: ").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code", [pasted])[0]
    data = urllib.parse.urlencode({"code": code, "client_id": cid, "client_secret": secret,
                                   "redirect_uri": REDIRECT, "grant_type": "authorization_code"}).encode()
    tok = json.load(urllib.request.urlopen("https://oauth2.googleapis.com/token", data))
    if "refresh_token" not in tok:
        raise SystemExit(f"No refresh token returned: {tok}")
    text = ENV.read_text()
    line = f"GOOGLE_REFRESH_TOKEN={tok['refresh_token']}"
    text = re.sub(r"^GOOGLE_REFRESH_TOKEN=.*$", line, text, flags=re.M) if "GOOGLE_REFRESH_TOKEN=" in text else text + "\n" + line + "\n"
    ENV.write_text(text)
    print("\nSaved GOOGLE_REFRESH_TOKEN to .env. Restart app.py to enable the Google tools.")


if __name__ == "__main__":
    main()
