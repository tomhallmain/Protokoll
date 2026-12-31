"""
UI tests (pytest-qt) for LLMSettingsDialog: the fields, the connection test and
saving. No server is contacted; the stored API key is a value in this test.
"""

import json
import threading

import pytest
from PyQt6.QtWidgets import QDialog, QMessageBox

import src.Protokoll.ui.llm_settings_dialog as dialog_module
import src.Protokoll.utils.llm_secrets as llm_secrets
from extensions.llm import HealthStatus
from src.Protokoll.ui.llm_settings_dialog import LLMSettingsDialog, server_lists_model
from src.Protokoll.utils.config_manager import ConfigManager
from src.Protokoll.utils.llm_secrets import ApiKeyUnreadable, get_api_key
from src.Protokoll.utils.translations import _

pytestmark = pytest.mark.ui

REMOTE_URL = "https://llm.example/v1"
REMOTE_SERVER = f"openai_compatible {REMOTE_URL}"


@pytest.fixture
def key_store(monkeypatch):
    """The stored (server, key) pair, in place of the encrypted store."""
    stored = {"pair": ("", "")}

    def read():
        if stored["pair"] is None:
            raise ApiKeyUnreadable()
        return stored["pair"]

    def write(server, key):
        stored["pair"] = (server, key) if key else ("", "")
        llm_secrets.forget_cached_api_key()
        return True

    monkeypatch.setattr(llm_secrets, "_read_store", read)
    monkeypatch.setattr(dialog_module, "set_api_key", write)
    return stored


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: shown.append(text))
    return shown


@pytest.fixture
def config(key_store):
    return ConfigManager()


@pytest.fixture
def open_dialog(qtbot, config, warnings):
    def open_():
        dialog = LLMSettingsDialog(config)
        qtbot.addWidget(dialog)
        qtbot.waitUntil(dialog.save_btn.isEnabled, timeout=5000)
        return dialog
    return open_


def _choose_remote(dialog, model="some-model"):
    dialog.backend_combo.setCurrentIndex(dialog.backend_combo.findData("openai_compatible"))
    dialog.base_url_edit.setText(REMOTE_URL)
    dialog.model_combo.setEditText(model)


def _result(dialog, health, models=None, error=""):
    return {"settings": dialog._entered_settings(), "health": health, "models": models, "error": error}


def test_opens_with_the_defaults(open_dialog):
    dialog = open_dialog()
    assert not dialog.enabled_check.isChecked()
    assert dialog.backend_combo.currentData() == "ollama"
    assert dialog.context_spin.value() == 16384


def test_save_writes_config_and_key(open_dialog, config):
    dialog = open_dialog()
    dialog.enabled_check.setChecked(True)
    _choose_remote(dialog)
    dialog.api_key_edit.setText("secret")
    dialog._on_save()

    assert dialog.result() == QDialog.DialogCode.Accepted
    text = config.config_file.read_text(encoding="utf-8")
    saved = json.loads(text)["llm"]
    assert (saved["enabled"], saved["backend"], saved["base_url"], saved["model"]) == (
        True, "openai_compatible", REMOTE_URL, "some-model")
    assert "secret" not in text
    assert get_api_key(REMOTE_SERVER) == "secret"


def test_changing_the_server_deletes_the_old_key(open_dialog, key_store):
    key_store["pair"] = (REMOTE_SERVER, "secret")
    dialog = open_dialog()
    dialog._on_save()
    assert key_store["pair"] == ("", "")


@pytest.mark.parametrize("remove, expected", [(False, (REMOTE_SERVER, "secret")), (True, ("", ""))])
def test_blank_key_field_keeps_the_key_unless_removal_is_checked(open_dialog, key_store, remove, expected):
    key_store["pair"] = (REMOTE_SERVER, "secret")
    dialog = open_dialog()
    _choose_remote(dialog)
    dialog.remove_key_check.setChecked(remove)
    dialog._on_save()
    assert key_store["pair"] == expected


def test_stored_key_is_not_shown(open_dialog, key_store):
    key_store["pair"] = (REMOTE_SERVER, "secret")
    dialog = open_dialog()
    _choose_remote(dialog)
    assert dialog.api_key_edit.text() == ""
    assert dialog.api_key_edit.placeholderText() == _("stored for this server; blank keeps it")


def test_unreadable_key_is_named_and_can_be_deleted(open_dialog, key_store):
    key_store["pair"] = None
    dialog = open_dialog()
    assert dialog.api_key_edit.placeholderText() == _("the stored key cannot be read; enter it again")
    dialog.remove_key_check.setChecked(True)
    dialog._on_save()
    assert key_store["pair"] == ("", "")


def test_dialog_opens_while_the_key_is_still_being_read(qtbot, config, monkeypatch):
    """The OS keyring can keep the read waiting."""
    release = threading.Event()

    def slow_read():
        release.wait(10)
        return "", ""

    monkeypatch.setattr(llm_secrets, "_read_store", slow_read)
    dialog = LLMSettingsDialog(config)
    qtbot.addWidget(dialog)
    try:
        assert not dialog.save_btn.isEnabled()
        _choose_remote(dialog)
    finally:
        release.set()
    qtbot.waitUntil(dialog.save_btn.isEnabled, timeout=5000)


def test_failed_save_is_shown_and_keeps_the_dialog_open(open_dialog, config, key_store, warnings, monkeypatch):
    dialog = open_dialog()
    dialog.api_key_edit.setText("secret")

    def fail(_values):
        raise OSError("disk full")

    monkeypatch.setattr(config, "set_many", fail)
    dialog._on_save()
    assert warnings == [_("The settings were not saved: {0}").format("disk full")]
    assert dialog.result() != QDialog.DialogCode.Accepted
    assert key_store["pair"] == ("", "")


def test_remote_server_needs_a_model_once_enabled(open_dialog, config, warnings):
    dialog = open_dialog()
    dialog.enabled_check.setChecked(True)
    _choose_remote(dialog, model="")
    dialog._on_save()
    assert len(warnings) == 1
    assert config.get(ConfigManager.LLM_BACKEND) == "ollama"


def test_opens_with_an_invalid_config(open_dialog, config):
    config.config["llm"] = {
        "backend": "nonsense", "timeout_seconds": "soon", "context_length": None, "model": 5}
    dialog = open_dialog()
    assert dialog.backend_combo.currentData() == "ollama"
    assert dialog.timeout_spin.value() == 180
    assert dialog.context_spin.value() == 16384
    assert dialog.model_combo.currentText() == ""
    dialog._on_save()
    assert config.get(ConfigManager.LLM_BACKEND) == "ollama"


def test_fields_follow_the_server(open_dialog):
    dialog = open_dialog()
    dialog.model_combo.setEditText("local-model")
    dialog.api_key_edit.setText("typed")
    assert dialog.context_spin.isEnabled()
    assert not dialog.daily_limit_spin.isEnabled()
    assert dialog.remote_label.isHidden()

    dialog.backend_combo.setCurrentIndex(dialog.backend_combo.findData("anthropic"))
    assert dialog.model_combo.currentText() == ""
    assert dialog.api_key_edit.text() == ""
    assert not dialog.context_spin.isEnabled()
    assert dialog.daily_limit_spin.isEnabled()
    assert not dialog.remote_label.isHidden()


def test_reset_fills_in_the_defaults_without_saving(open_dialog, config):
    config.set_many({ConfigManager.LLM_BACKEND: "anthropic", ConfigManager.LLM_MODEL: "m"})
    dialog = open_dialog()
    dialog.reset_btn.click()
    assert dialog.backend_combo.currentData() == "ollama"
    assert dialog.model_combo.currentText() == ""
    assert config.get(ConfigManager.LLM_BACKEND) == "anthropic"


def test_connection_test_offers_models_and_keeps_the_entered_one(open_dialog):
    dialog = open_dialog()
    dialog.model_combo.setEditText("mine")
    dialog._on_test_finished(_result(dialog, HealthStatus(True, True), models=["a", "b"]))
    assert [dialog.model_combo.itemText(i) for i in range(dialog.model_combo.count())] == ["a", "b"]
    assert dialog.model_combo.currentText() == "mine"
    assert _("The model \"{0}\" is not among them.").format("mine") in dialog.status_label.text()


def test_connection_test_reports_an_unreachable_server(qtbot, open_dialog):
    """End to end: the root conftest refuses the connection."""
    dialog = open_dialog()
    with qtbot.waitSignal(dialog._signals.test_finished, timeout=5000):
        dialog.test_btn.click()
    qtbot.waitUntil(dialog.test_btn.isEnabled, timeout=5000)
    assert dialog.status_label.text().startswith(_("Not reachable: {0}").format(""))


def test_connection_test_uses_the_entered_values_unsaved(qtbot, open_dialog, config, monkeypatch):
    dialog = open_dialog()
    tested = []

    def fake_check(settings):
        tested.append(settings)
        return {"settings": settings, "health": HealthStatus(True, True), "models": ["a"], "error": ""}

    monkeypatch.setattr(dialog_module, "check_server", fake_check)
    _choose_remote(dialog)
    dialog.api_key_edit.setText("secret")
    dialog.test_btn.click()
    qtbot.waitUntil(dialog.test_btn.isEnabled, timeout=5000)
    assert (tested[0].resolved_base_url, tested[0].api_key) == (REMOTE_URL, "secret")
    assert config.get(ConfigManager.LLM_BACKEND) == "ollama"


def test_result_for_a_server_no_longer_entered_is_dropped(open_dialog):
    dialog = open_dialog()
    result = _result(dialog, HealthStatus(True, True), models=["a"])
    _choose_remote(dialog)
    dialog._on_test_finished(result)
    assert dialog.model_combo.count() == 0
    assert dialog.status_label.text() == ""


def test_result_after_the_dialog_is_gone_is_harmless(qtbot, config, monkeypatch):
    started, release, done = threading.Event(), threading.Event(), threading.Event()

    def slow_check(settings):
        started.set()
        release.wait(10)
        done.set()
        return {"settings": settings, "health": HealthStatus(True, True), "models": [], "error": ""}

    monkeypatch.setattr(dialog_module, "check_server", slow_check)
    dialog = LLMSettingsDialog(config)
    dialog.test_btn.click()
    assert started.wait(5)
    with qtbot.waitSignal(dialog.destroyed, timeout=5000):
        dialog.deleteLater()
    release.set()
    assert done.wait(5)
    qtbot.wait(50)


def test_model_matches_with_and_without_latest_tag():
    assert server_lists_model(["mistral:latest"], "mistral")
    assert server_lists_model(["mistral"], "mistral")
    assert not server_lists_model(["mistral:7b"], "mistral")


def test_window_menu_opens_the_settings(window, monkeypatch):
    opened = []

    def fake_exec(self):
        opened.append((self.parent(), self.config))
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(LLMSettingsDialog, "exec", fake_exec)
    window.llm_settings_action.trigger()
    assert opened == [(window, window.config_manager)]
