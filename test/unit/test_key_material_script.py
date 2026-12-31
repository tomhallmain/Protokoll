"""scripts/key_material.py reset: discard a private key that does not open."""

import argparse
import importlib.util
import os

import pytest

from src.Protokoll.utils.globals import AppInfo

pytestmark = pytest.mark.unit

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "key_material.py")


def _load():
    spec = importlib.util.spec_from_file_location("key_material_script", os.path.abspath(_SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _args(**overrides):
    values = {"yes": True, "force": False, "include_legacy": False}
    values.update(overrides)
    return argparse.Namespace(**values)


def test_reset_discards_a_key_that_does_not_open(monkeypatch, tmp_path):
    script = _load()
    discarded = []
    monkeypatch.setattr(script, "has_prior_key_material", lambda s, a: True)
    monkeypatch.setattr(script, "private_key_error", lambda s, a: "InvalidTag")
    monkeypatch.setattr(script, "read_key_store", lambda s, a: {"encryptor_type": "standard"})
    monkeypatch.setattr(script, "discard_key_material", lambda s, a: discarded.append((s, a)))
    monkeypatch.setattr(script, "_encrypted_cache_path", lambda: str(tmp_path / "absent.enc"))

    assert script.cmd_reset(_args()) == 0
    assert discarded == [(AppInfo.SERVICE_NAME, AppInfo.APP_IDENTIFIER)]


def test_reset_leaves_a_key_that_opens(monkeypatch, tmp_path):
    script = _load()
    monkeypatch.setattr(script, "has_prior_key_material", lambda s, a: True)
    monkeypatch.setattr(script, "private_key_error", lambda s, a: None)
    monkeypatch.setattr(script, "read_key_store", lambda s, a: {"encryptor_type": "standard"})
    monkeypatch.setattr(script, "discard_key_material", lambda s, a: pytest.fail("discarded"))
    monkeypatch.setattr(script, "_encrypted_cache_path", lambda: str(tmp_path / "absent.enc"))

    assert script.cmd_reset(_args()) == 0


def test_reset_refuses_while_an_encrypted_cache_exists(monkeypatch, tmp_path):
    script = _load()
    cache = tmp_path / "app_info_cache.enc"
    cache.write_bytes(b"ciphertext")
    monkeypatch.setattr(script, "has_prior_key_material", lambda s, a: True)
    monkeypatch.setattr(script, "private_key_error", lambda s, a: "InvalidTag")
    monkeypatch.setattr(script, "read_key_store", lambda s, a: {"encryptor_type": "standard"})
    monkeypatch.setattr(script, "discard_key_material", lambda s, a: pytest.fail("discarded"))
    monkeypatch.setattr(script, "_encrypted_cache_path", lambda: str(cache))

    assert script.cmd_reset(_args()) == 1


def test_reset_force_discards_despite_an_encrypted_cache(monkeypatch, tmp_path):
    script = _load()
    cache = tmp_path / "app_info_cache.enc"
    cache.write_bytes(b"ciphertext")
    discarded = []
    monkeypatch.setattr(script, "has_prior_key_material", lambda s, a: True)
    monkeypatch.setattr(script, "private_key_error", lambda s, a: "InvalidTag")
    monkeypatch.setattr(script, "read_key_store", lambda s, a: {"encryptor_type": "standard"})
    monkeypatch.setattr(script, "discard_key_material", lambda s, a: discarded.append(a))
    monkeypatch.setattr(script, "_encrypted_cache_path", lambda: str(cache))

    assert script.cmd_reset(_args(force=True)) == 0
    assert discarded == [AppInfo.APP_IDENTIFIER]


def test_reset_discards_nothing_when_the_keychain_cannot_be_read(monkeypatch, tmp_path):
    script = _load()

    def unreadable(s, a):
        raise RuntimeError("keychain locked")

    monkeypatch.setattr(script, "has_prior_key_material", lambda s, a: True)
    monkeypatch.setattr(script, "private_key_error", unreadable)
    monkeypatch.setattr(script, "read_key_store", lambda s, a: {"encryptor_type": "standard"})
    monkeypatch.setattr(script, "discard_key_material", lambda s, a: pytest.fail("discarded"))
    monkeypatch.setattr(script, "_encrypted_cache_path", lambda: str(tmp_path / "absent.enc"))

    assert script.cmd_reset(_args()) == 1
