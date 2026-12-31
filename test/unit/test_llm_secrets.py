"""Unit tests for src.Protokoll.utils.llm_secrets: the LLM API key in the encrypted store."""

import pytest

import src.Protokoll.utils.llm_secrets as llm_secrets
from src.Protokoll.utils.llm_secrets import ApiKeyUnreadable, forget_cached_api_key, get_api_key, set_api_key

pytestmark = pytest.mark.unit

SERVER = "openai_compatible https://a.example/v1"


@pytest.fixture
def stored(monkeypatch):
    """A dict in place of the key store and its encryption."""
    values = {}

    class Passwords:
        @staticmethod
        def retrieve_password(_service, _app, password_id):
            return values.get(password_id)

    def store(_service, _app, password_id, value):
        values[password_id] = value.encode("utf-8")
        return True

    monkeypatch.setattr(llm_secrets, "PasswordManager", Passwords)
    monkeypatch.setattr(llm_secrets, "store_encrypted_password", store)
    monkeypatch.setattr(llm_secrets, "delete_stored_password",
                        lambda _service, _app, password_id: values.pop(password_id))
    monkeypatch.setattr(llm_secrets, "decrypt_password",
                        lambda encrypted, _service, _app: encrypted.decode("utf-8"))
    monkeypatch.setattr(llm_secrets, "peek_passphrase", lambda _service, _app: "passphrase")
    return values


def test_no_key_is_an_empty_string(stored):
    assert get_api_key(SERVER) == ""


def test_key_is_given_only_to_its_server(stored):
    assert set_api_key(SERVER, " secret ")
    forget_cached_api_key()
    assert get_api_key(SERVER) == "secret"
    assert get_api_key("openai_compatible https://b.example/v1") == ""


def test_empty_key_deletes_the_stored_one(stored):
    assert set_api_key(SERVER, "secret")
    assert set_api_key(SERVER, "")
    assert stored == {}
    assert get_api_key(SERVER) == ""


def test_an_unreadable_key_can_be_deleted(stored):
    stored["llm_api_key"] = b"not json"
    assert set_api_key(SERVER, "")
    assert stored == {}


def test_key_is_decrypted_once(stored, monkeypatch):
    assert set_api_key(SERVER, "secret")
    forget_cached_api_key()
    calls = []
    decrypt = llm_secrets.decrypt_password
    monkeypatch.setattr(llm_secrets, "decrypt_password",
                        lambda *args: calls.append(1) or decrypt(*args))
    get_api_key(SERVER)
    get_api_key(SERVER)
    assert calls == [1]


@pytest.mark.parametrize("value", [b"not json", b'"text"', b'{"server": "s"}'])
def test_unreadable_entry_is_not_reported_as_no_key(stored, value):
    stored["llm_api_key"] = value
    with pytest.raises(ApiKeyUnreadable):
        get_api_key(SERVER)


def test_missing_passphrase_is_not_replaced(stored, monkeypatch):
    """Decrypting would generate a new one."""
    assert set_api_key(SERVER, "secret")
    forget_cached_api_key()
    monkeypatch.setattr(llm_secrets, "peek_passphrase", lambda _service, _app: None)

    def decrypt(*_args):
        raise AssertionError("decrypted without a passphrase")

    monkeypatch.setattr(llm_secrets, "decrypt_password", decrypt)
    with pytest.raises(ApiKeyUnreadable) as error:
        get_api_key(SERVER)
    assert isinstance(error.value.__cause__, ValueError)


def test_failed_store_is_reported_and_keeps_the_old_key(stored, monkeypatch):
    assert set_api_key(SERVER, "old")
    monkeypatch.setattr(llm_secrets, "store_encrypted_password", lambda *_args: False)
    assert not set_api_key(SERVER, "new")
    assert get_api_key(SERVER) == "old"


def test_round_trip_through_the_real_key_store():
    """Against the isolated key store and keyring of this test."""
    pytest.importorskip("cryptography")
    assert set_api_key(SERVER, "secret")
    forget_cached_api_key()
    assert get_api_key(SERVER) == "secret"
