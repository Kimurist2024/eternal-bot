"""Google OAuth2 認証ヘルパー

初回実行時にブラウザで認証 → token.json に保存。
以降は自動的にリフレッシュ。
"""

import os
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]

BASE_DIR = Path(__file__).parent
CREDENTIALS_FILE = BASE_DIR / "credentials.json"
TOKEN_FILE = BASE_DIR / "token.json"


def get_credentials() -> Credentials | None:
    """保存済みトークンをロード、期限切れならリフレッシュ、なければOAuthフロー実行"""
    creds = None

    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json())
        return creds

    if not CREDENTIALS_FILE.exists():
        return None

    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN_FILE.write_text(creds.to_json())
    return creds


def get_gmail_service():
    """Gmail API サービスを取得"""
    creds = get_credentials()
    if not creds:
        return None
    return build("gmail", "v1", credentials=creds)


def get_calendar_service():
    """Google Calendar API サービスを取得"""
    creds = get_credentials()
    if not creds:
        return None
    return build("calendar", "v3", credentials=creds)
