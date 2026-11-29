"""Secrets live only in Windows Credential Manager (keyring backend).

No .env fallback: secrets are never written to disk by Jarvis, never logged,
never sent to Telegram or Claude prompts. Claude credentials are never handled by Jarvis:
they stay inside each Claude Code profile directory.
"""
from __future__ import annotations
import keyring
from keyring.errors import PasswordDeleteError

SERVICE = "jarvis-dev-bridge"

TELEGRAM_BOT_TOKEN = "telegram_bot_token"
TELEGRAM_CHAT_ID = "telegram_chat_id"
TELEGRAM_ALLOWED_USER_IDS = "telegram_allowed_user_ids"  # comma-separated
LOCAL_API_TOKEN = "local_api_token"                      # Phase C


def get_credential(name: str) -> str | None:
    return keyring.get_password(SERVICE, name) or None


def set_credential(name: str, value: str) -> None:
    keyring.set_password(SERVICE, name, value)


def delete_credential(name: str) -> None:
    try:
        keyring.delete_password(SERVICE, name)
    except PasswordDeleteError:
        pass


def backend_name() -> str:
    return type(keyring.get_keyring()).__name__
