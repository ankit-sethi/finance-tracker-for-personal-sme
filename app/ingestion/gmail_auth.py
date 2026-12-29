import os, pickle
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError

SCOPES = ['https://www.googleapis.com/auth/gmail.readonly']

_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CREDENTIALS_PATH = os.path.join(_APP_DIR, 'credentials.json')
_TOKEN_PATH = os.path.join(_APP_DIR, 'token.pkl')


def get_gmail_service(interactive: bool = True):
    """Return an authorised Gmail service.

    interactive=False is for scheduled runs: instead of opening a browser for a
    new sign-in (which would hang with nobody there), it raises an error that
    says to run `python main.py` once by hand.
    """

    creds = None

    try:
        if os.path.exists(_TOKEN_PATH):
            with open(_TOKEN_PATH, 'rb') as f:
                creds = pickle.load(f)

        if not creds or not creds.valid:

            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except RefreshError as e:
                    # Refresh token revoked or expired (Google expires them after
                    # 7 days while the OAuth app is in "Testing" status).
                    print(f"[GMAIL AUTH] Token refresh failed: {e}")
                    creds = None

            if not creds or not creds.valid:
                if not interactive:
                    raise RuntimeError(
                        "Gmail sign-in needed. Run `python main.py` from app/ once by hand "
                        "to sign in again, then the scheduled run will work."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(
                    _CREDENTIALS_PATH, SCOPES
                )
                creds = flow.run_local_server(port=0)

            with open(_TOKEN_PATH, 'wb') as f:
                pickle.dump(creds, f)

        service = build('gmail', 'v1', credentials=creds)

        # ⭐ Real connection verification
        profile = service.users().getProfile(userId='me').execute()
        print(f"[GMAIL AUTH] Connected to: {profile.get('emailAddress')}")

        return service

    except Exception as e:
        print("[GMAIL AUTH ERROR]", e)
        raise
