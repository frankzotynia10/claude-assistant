"""One-time Google sign-in. Run on a PC with a browser, then copy the token to the server.

    python -m scripts.auth_google path\\to\\client_secret.json

Writes google_token.json into DATA_DIR (default ./data). Copy that file into the container's
/data folder (on Unraid: /mnt/user/appdata/claude-assistant/).
"""
import os
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out = Path(os.environ.get("DATA_DIR", "data"))
    out.mkdir(parents=True, exist_ok=True)
    flow = InstalledAppFlow.from_client_secrets_file(sys.argv[1], SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    (out / "google_token.json").write_text(creds.to_json(), encoding="utf-8")
    print(f"Saved {out / 'google_token.json'}")


if __name__ == "__main__":
    main()
