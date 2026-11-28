"""One-time YouTube OAuth setup.

Run this once so the agent can post comments as the ministry's channel:

    python scripts/youtube_auth.py

It opens a browser, asks you to sign in as the ministry channel, and writes a
refresh token to the path in YOUTUBE_OAUTH_TOKEN_FILE. The agent reuses and
refreshes that token on its own afterwards.

Before running, in Google Cloud Console:
  1. create a project and enable "YouTube Data API v3"
  2. create an OAuth client ID of type "Desktop app"
  3. download the JSON and save it at the path in YOUTUBE_OAUTH_CLIENT_SECRETS
  4. add the ministry's Google account as a test user on the OAuth consent
     screen (or publish the app) so it is allowed to authorise
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gbilewatch.config import env, load_env  # noqa: E402

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]


def main() -> int:
    load_env()
    secrets = env("YOUTUBE_OAUTH_CLIENT_SECRETS", "secrets/client_secret_youtube.json")
    token_path = env("YOUTUBE_OAUTH_TOKEN_FILE", "secrets/token_youtube.json")

    secrets_file = Path(secrets)
    if not secrets_file.exists():
        print("No OAuth client secrets at %s" % secrets_file)
        print("Download the Desktop-app OAuth client JSON from Google Cloud")
        print("Console and save it there, then run this again.")
        return 1

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("google-auth-oauthlib is missing. Run: pip install -r requirements.txt")
        return 1

    print("A browser window will open. Sign in as the ministry's YouTube channel")
    print("- not your personal account.\n")

    flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), SCOPES)
    credentials = flow.run_local_server(port=0, prompt="consent")

    out = Path(token_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(credentials.to_json(), encoding="utf-8")
    try:
        out.chmod(0o600)
    except OSError:
        pass

    print("\nSaved the token to %s" % out)
    print("Check it with: python -m gbilewatch doctor")
    return 0


if __name__ == "__main__":
    sys.exit(main())
