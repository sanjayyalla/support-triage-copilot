import base64
import hmac
import json
import os

from cryptography.fernet import Fernet

TICKET_LIFETIME_SECONDS = 12 * 60 * 60


def cipher() -> Fernet:
    secret = os.environ["SUPABASE_SECRET_KEY"].encode()
    key = hmac.digest(secret, b"support-copilot/browser-session/v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def seal_session(session: dict) -> str:
    return cipher().encrypt(json.dumps(session).encode()).decode()


def open_session(ticket: str) -> dict:
    return json.loads(cipher().decrypt(ticket.encode(), ttl=TICKET_LIFETIME_SECONDS))
