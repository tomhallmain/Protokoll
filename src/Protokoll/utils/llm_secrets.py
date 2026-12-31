"""The LLM server's API key, kept in the encrypted key store.

The key is stored together with the server it was entered for and handed out
for that server only, so changing the address, in the app or in config.json,
never sends one server's key to another.
"""

import json
import threading
from typing import Optional, Tuple

from .encryptor import (
    PasswordManager,
    decrypt_password,
    delete_stored_password,
    peek_passphrase,
    store_encrypted_password,
)
from .globals import AppInfo
from .logging_setup import get_logger

logger = get_logger("utils.llm_secrets")

_PASSWORD_ID = "llm_api_key"
_NO_KEY = ("", "")

_lock = threading.Lock()
# (server, key) as stored, or _NO_KEY; None before the first read. Decrypting
# derives the private key's storage key, which is slow.
_cached: Optional[Tuple[str, str]] = None


class ApiKeyUnreadable(Exception):
    """An API key is stored but cannot be decrypted."""


def _read_store() -> Tuple[str, str]:
    service, app_id = AppInfo.SERVICE_NAME, AppInfo.APP_IDENTIFIER
    try:
        encrypted = PasswordManager.retrieve_password(service, app_id, _PASSWORD_ID)
        if encrypted is None:
            return _NO_KEY
        # Decrypting without a passphrase would generate and store a new one.
        if not peek_passphrase(service, app_id):
            raise ValueError("no passphrase available")
        data = json.loads(decrypt_password(encrypted, service, app_id))
        return str(data["server"]), str(data["key"])
    except Exception as e:
        # The type only: the message can quote decrypted text.
        logger.error(f"The stored LLM API key cannot be read ({type(e).__name__})")
        raise ApiKeyUnreadable() from e


def get_api_key(server: str) -> str:
    """The key stored for *server*; empty if there is none, or only one for
    another server. Slow on the first call, so not for the GUI thread.

    Raises ApiKeyUnreadable if a key is stored but cannot be read."""
    global _cached
    with _lock:
        if _cached is None:
            _cached = _read_store()
        stored_server, key = _cached
    return key if stored_server == server else ""


def stored_key_server() -> str:
    """The server the stored key belongs to; empty if there is none. As slow
    as get_api_key, and raises ApiKeyUnreadable like it."""
    global _cached
    with _lock:
        if _cached is None:
            _cached = _read_store()
        return _cached[0]


def set_api_key(server: str, key: str) -> bool:
    """Store *key* for *server*, replacing any stored key; an empty *key*
    deletes it. False if the store could not be written.

    A change writes the key store, which also triggers its off-drive backup."""
    global _cached
    key = key.strip()
    service, app_id = AppInfo.SERVICE_NAME, AppInfo.APP_IDENTIFIER
    with _lock:
        try:
            if key:
                value = json.dumps({"server": server, "key": key})
                if not store_encrypted_password(service, app_id, _PASSWORD_ID, value):
                    return False
            elif PasswordManager.retrieve_password(service, app_id, _PASSWORD_ID) is not None:
                delete_stored_password(service, app_id, _PASSWORD_ID)
        except Exception as e:
            logger.error(f"Could not update the stored LLM API key ({type(e).__name__})")
            return False
        _cached = (server, key) if key else _NO_KEY
        return True


def forget_cached_api_key() -> None:
    """Read the store again on the next request."""
    global _cached
    with _lock:
        _cached = None
