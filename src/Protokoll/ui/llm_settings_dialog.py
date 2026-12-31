"""Settings for the LLM server: backend, address, model, API key and limits,
with a connection test. Saved to config.json, the API key to the encrypted
key store."""

import threading
from dataclasses import replace

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
                            QLineEdit, QMessageBox, QPushButton, QSpinBox, QVBoxLayout)

from extensions.llm import LLMClient, LLMResponseException, LLMSettings, LLMUnavailable
from extensions.llm.settings import (
    BACKEND_ANTHROPIC,
    BACKEND_OLLAMA,
    BACKEND_OPENAI_COMPATIBLE,
    DEFAULT_BASE_URLS,
)

from ..utils.config_manager import ConfigManager
from ..utils.llm_config import TEXT_BACKENDS, llm_settings_from_config, server_id
from ..utils.llm_secrets import ApiKeyUnreadable, get_api_key, set_api_key, stored_key_server
from ..utils.logging_setup import get_logger
from ..utils.theme_manager import ThemeManager
from ..utils.translations import _

logger = get_logger('ui.llm_settings_dialog')


def backend_label(backend: str) -> str:
    return {
        BACKEND_OLLAMA: _("Ollama"),
        BACKEND_OPENAI_COMPATIBLE: _("OpenAI-compatible (Basalt, llama.cpp, LM Studio, vLLM)"),
        BACKEND_ANTHROPIC: _("Anthropic (Claude, paid)"),
    }.get(backend, backend)


def server_lists_model(models: list, model: str) -> bool:
    """Ollama lists "mistral" as "mistral:latest"; both spellings match."""
    return model in models or f"{model}:latest" in models


def check_server(settings: LLMSettings) -> dict:
    """Ask the server for its state and models; generates no text."""
    client = LLMClient(settings)
    result = {"settings": settings, "health": client.health(use_cache=False), "models": None, "error": ""}
    if result["health"].reachable:
        try:
            result["models"] = client.list_models()
        except LLMResponseException as e:
            result["error"] = str(e)
    return result


def _as_int(value, default: int) -> int:
    """*value* from a hand-edited config.json as an int the spin boxes take."""
    try:
        return max(0, min(int(value), 2**31 - 1))
    except (OverflowError, TypeError, ValueError):
        return default


class _WorkerSignals(QObject):
    """Carries results of the background threads to the GUI thread. Has no
    parent, so a thread can still emit after the dialog is gone."""
    #: Server the stored API key belongs to ("" for none), and whether a stored
    #: key could not be read.
    key_loaded = pyqtSignal(str, bool)
    test_finished = pyqtSignal(object)
    test_failed = pyqtSignal(str)


class LLMSettingsDialog(QDialog):
    """Accepted once the settings are saved; they apply to the next request."""

    def __init__(self, config: ConfigManager, parent=None):
        super().__init__(parent)
        self.config = config
        # Server the stored key belongs to; None until the background read is done.
        self._key_server = None
        self._key_unreadable = False
        # Server the model field belongs to.
        self._model_server = None

        self._signals = _WorkerSignals()
        self._signals.key_loaded.connect(self._on_key_loaded)
        self._signals.test_finished.connect(self._on_test_finished)
        self._signals.test_failed.connect(self._on_test_failed)

        self.setWindowTitle(_("LLM Settings"))
        self.setModal(True)
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)

        self.enabled_check = QCheckBox(_("Enable LLM features"))
        layout.addWidget(self.enabled_check)

        form = QFormLayout()
        self.backend_combo = QComboBox()
        for backend in TEXT_BACKENDS:
            self.backend_combo.addItem(backend_label(backend), backend)
        form.addRow(_("Backend:"), self.backend_combo)

        self.base_url_edit = QLineEdit()
        form.addRow(_("Server URL (blank = default):"), self.base_url_edit)

        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        form.addRow(_("Model:"), self.model_combo)

        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow(_("API key:"), self.api_key_edit)
        self.remove_key_check = QCheckBox(_("Delete the stored API key"))
        form.addRow("", self.remove_key_check)

        self.timeout_spin = self._spin_box(5, 3600)
        self.timeout_spin.setSuffix(_(" s"))
        self.timeout_spin.setToolTip(_(
            "Models that reason before answering get at least 300 seconds. "
            "Questions about a log get extra time for reading it."))
        form.addRow(_("Timeout:"), self.timeout_spin)

        self.context_spin = self._spin_box(0, 2_000_000, 1024)
        self.context_spin.setSpecialValueText(_("Server default"))
        self.context_spin.setToolTip(_(
            "Context size in tokens. A larger one takes longer log excerpts and needs more graphics memory."))
        form.addRow(_("Context size (Ollama):"), self.context_spin)

        self.keep_alive_edit = QLineEdit()
        self.keep_alive_edit.setPlaceholderText(_("e.g. 10m, or -1 to keep the model loaded"))
        form.addRow(_("Keep model loaded (Ollama):"), self.keep_alive_edit)

        self.daily_limit_spin = self._spin_box(0, 100_000)
        self.daily_limit_spin.setSpecialValueText(_("No limit"))
        self.daily_limit_spin.setToolTip(_("Applies to servers on other machines only."))
        form.addRow(_("Requests per day:"), self.daily_limit_spin)

        self.prompt_chars_spin = self._spin_box(2_000, 2_000_000, 1000)
        self.prompt_chars_spin.setToolTip(_("The most characters of a log sent with a question."))
        form.addRow(_("Log excerpt (characters):"), self.prompt_chars_spin)

        self.history_chars_spin = self._spin_box(0, 2_000_000, 1000)
        self.history_chars_spin.setToolTip(_("The most characters of earlier questions and answers sent along."))
        form.addRow(_("Conversation (characters):"), self.history_chars_spin)
        layout.addLayout(form)

        self.remote_label = QLabel(_(
            "This server is on another machine: log contents you send to it leave this computer."))
        self.remote_label.setWordWrap(True)
        layout.addWidget(self.remote_label)

        self.test_btn = QPushButton(_("Test Connection"))
        # Not the default button, or Enter in a field would start a test.
        self.test_btn.setAutoDefault(False)
        self.test_btn.clicked.connect(self._on_test_clicked)
        layout.addWidget(self.test_btn)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch()

        buttons = QDialogButtonBox()
        self.save_btn = buttons.addButton(_("Save"), QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(_("Cancel"), QDialogButtonBox.ButtonRole.RejectRole)
        self.reset_btn = buttons.addButton(_("Reset to Defaults"), QDialogButtonBox.ButtonRole.ResetRole)
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        self.reset_btn.clicked.connect(self._reset)
        layout.addWidget(buttons)

        self.setStyleSheet(ThemeManager.get_dialog_style())

        self._load(self.config.get)
        self.backend_combo.currentIndexChanged.connect(self._on_server_changed)
        self.base_url_edit.textChanged.connect(self._on_server_changed)
        self._start_loading_key()

    @staticmethod
    def _spin_box(minimum: int, maximum: int, step: int = 1) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setSingleStep(step)
        return spin

    # ------------------------------------------------------------------
    # Fields
    # ------------------------------------------------------------------

    def _default(self, key: str):
        section, name = key.split(".")
        return self.config.default_config[section][name]

    def _reset(self):
        """Put the defaults into the fields; nothing is saved yet."""
        self._load(self._default)

    def _load(self, get):
        """Fill the fields from *get*, a function of the config key. A value of
        the wrong type becomes the default, so an invalid config.json can be
        repaired here."""
        def number(spin, key):
            spin.setValue(_as_int(get(key), self._default(key)))

        def text(key):
            value = get(key)
            return value if isinstance(value, str) else self._default(key)

        self.enabled_check.setChecked(get(ConfigManager.LLM_ENABLED) is True)
        index = self.backend_combo.findData(text(ConfigManager.LLM_BACKEND).strip().lower())
        self.backend_combo.setCurrentIndex(max(index, 0))
        self.base_url_edit.setText(text(ConfigManager.LLM_BASE_URL))
        self.keep_alive_edit.setText(text(ConfigManager.LLM_KEEP_ALIVE))
        number(self.timeout_spin, ConfigManager.LLM_TIMEOUT_SECONDS)
        number(self.context_spin, ConfigManager.LLM_CONTEXT_LENGTH)
        number(self.daily_limit_spin, ConfigManager.LLM_DAILY_REQUEST_LIMIT)
        number(self.prompt_chars_spin, ConfigManager.LLM_MAX_PROMPT_CHARS)
        number(self.history_chars_spin, ConfigManager.LLM_MAX_HISTORY_CHARS)
        self._model_server = server_id(self._server_settings())
        self.model_combo.clear()
        self.model_combo.setEditText(text(ConfigManager.LLM_MODEL))
        self._update_server_fields()

    def _values(self) -> dict:
        return {
            ConfigManager.LLM_ENABLED: self.enabled_check.isChecked(),
            ConfigManager.LLM_BACKEND: self.backend_combo.currentData(),
            ConfigManager.LLM_BASE_URL: self.base_url_edit.text().strip(),
            ConfigManager.LLM_MODEL: self.model_combo.currentText().strip(),
            ConfigManager.LLM_TIMEOUT_SECONDS: self.timeout_spin.value(),
            ConfigManager.LLM_CONTEXT_LENGTH: self.context_spin.value(),
            ConfigManager.LLM_KEEP_ALIVE: self.keep_alive_edit.text().strip(),
            ConfigManager.LLM_DAILY_REQUEST_LIMIT: self.daily_limit_spin.value(),
            ConfigManager.LLM_MAX_PROMPT_CHARS: self.prompt_chars_spin.value(),
            ConfigManager.LLM_MAX_HISTORY_CHARS: self.history_chars_spin.value(),
        }

    def _server_settings(self) -> LLMSettings:
        """The entered server alone; valid whatever the other fields hold."""
        return LLMSettings(backend=self.backend_combo.currentData(), base_url=self.base_url_edit.text())

    def _entered_settings(self) -> LLMSettings:
        """The fields as settings, without an API key. Raises LLMUnavailable
        for invalid values."""
        values = self._values()
        return llm_settings_from_config(
            self.config,
            backend=values[ConfigManager.LLM_BACKEND],
            base_url=values[ConfigManager.LLM_BASE_URL],
            model=values[ConfigManager.LLM_MODEL],
            timeout_seconds=values[ConfigManager.LLM_TIMEOUT_SECONDS],
            context_length=values[ConfigManager.LLM_CONTEXT_LENGTH],
            keep_alive=values[ConfigManager.LLM_KEEP_ALIVE],
            daily_request_limit=values[ConfigManager.LLM_DAILY_REQUEST_LIMIT],
            api_key="",
        )

    def _on_server_changed(self, *_args):
        """A model name and a typed key belong to the server they were entered for."""
        server = server_id(self._server_settings())
        if server != self._model_server:
            self._model_server = server
            self.model_combo.clear()
            self.model_combo.setEditText("")
            self.api_key_edit.clear()
            self.status_label.clear()
        self._update_server_fields()

    def _update_server_fields(self):
        settings = self._server_settings()
        is_ollama = settings.backend == BACKEND_OLLAMA
        self.base_url_edit.setPlaceholderText(DEFAULT_BASE_URLS[settings.backend])
        self.model_combo.lineEdit().setPlaceholderText(
            _("required for a server on another machine") if settings.is_remote
            else _("blank = first model the server lists"))
        self.context_spin.setEnabled(is_ollama)
        self.keep_alive_edit.setEnabled(is_ollama)
        self.daily_limit_spin.setEnabled(settings.is_remote)
        self.remote_label.setVisible(settings.is_remote)
        self._update_key_fields()

    # ------------------------------------------------------------------
    # API key
    # ------------------------------------------------------------------

    def _start_loading_key(self):
        """Find out in the background whose key is stored: reading it derives
        an encryption key and can wait for the OS keyring."""
        signals = self._signals

        def load():
            try:
                server, unreadable = stored_key_server(), False
            except ApiKeyUnreadable:
                server, unreadable = "", True
            signals.key_loaded.emit(server, unreadable)

        # Saving needs the answer, to know whether a stored key has to go.
        self.save_btn.setEnabled(False)
        threading.Thread(target=load, name="llm-settings-key", daemon=True).start()

    def _on_key_loaded(self, server: str, unreadable: bool):
        self._key_server = server
        self._key_unreadable = unreadable
        self.save_btn.setEnabled(True)
        self._update_key_fields()

    def _update_key_fields(self):
        has_key = bool(self._key_server) and self._key_server == server_id(self._server_settings())
        if self._key_server is None:
            placeholder = _("checking for a stored key...")
        elif self._key_unreadable:
            placeholder = _("the stored key cannot be read; enter it again")
        elif has_key:
            placeholder = _("stored for this server; blank keeps it")
        else:
            placeholder = _("none stored for this server")
        self.api_key_edit.setPlaceholderText(placeholder)
        removable = has_key or self._key_unreadable
        self.remove_key_check.setEnabled(removable)
        if not removable:
            self.remove_key_check.setChecked(False)

    def _save_key(self) -> bool:
        """Store or delete the API key as entered. A key stored for another
        server is deleted along with the change of server."""
        server = server_id(self._server_settings())
        new_key = self.api_key_edit.text().strip()
        if new_key:
            return set_api_key(server, new_key)
        if self.remove_key_check.isChecked() or (self._key_server and self._key_server != server):
            return set_api_key(server, "")
        return True

    # ------------------------------------------------------------------
    # Connection test
    # ------------------------------------------------------------------

    def _on_test_clicked(self):
        """Test the server in the fields, saved or not."""
        try:
            settings = self._entered_settings()
        except LLMUnavailable as e:
            self.status_label.setText(str(e))
            return
        self.test_btn.setEnabled(False)
        self.status_label.setText(_("Testing {0}...").format(settings.resolved_base_url))
        signals = self._signals
        entered_key = self.api_key_edit.text().strip()

        def test():
            try:
                key = entered_key or get_api_key(server_id(settings))
            except ApiKeyUnreadable:
                key = ""
            try:
                result = check_server(replace(settings, api_key=key))
            except Exception as e:
                logger.error(f"LLM connection test failed: {type(e).__name__}")
                signals.test_failed.emit(str(e))
            else:
                signals.test_finished.emit(result)

        threading.Thread(target=test, name="llm-settings-test", daemon=True).start()

    def _on_test_failed(self, message: str):
        self.test_btn.setEnabled(True)
        self.status_label.setText(_("Test failed: {0}").format(message))

    def _on_test_finished(self, result: dict):
        self.test_btn.setEnabled(True)
        health, models, settings = result["health"], result["models"], result["settings"]
        if server_id(settings) != server_id(self._server_settings()):
            return  # The fields name another server by now.
        if not health.reachable:
            self.status_label.setText(_("Not reachable: {0}").format(health.detail))
            return
        lines = [_("Reachable.") if health.ready else _("Reachable, but not ready: {0}").format(health.detail)]
        if models is None:
            if health.ready:
                lines.append(_("Could not list models: {0}").format(result["error"]))
        elif not models:
            lines.append(_("The server lists no models."))
        else:
            current = self.model_combo.currentText()
            self.model_combo.clear()
            self.model_combo.addItems(models)
            self.model_combo.setEditText(current)
            lines.append(_("Models: {0}").format(", ".join(models)))
            model = current.strip()
            if model and not server_lists_model(models, model):
                lines.append(_("The model \"{0}\" is not among them.").format(model))
        self.status_label.setText("\n".join(lines))

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------

    def _on_save(self):
        try:
            settings = self._entered_settings()
        except LLMUnavailable as e:
            self._warn(str(e))
            return
        if self.enabled_check.isChecked() and settings.is_remote and not settings.model:
            self._warn(_("Choose a model for a server on another machine. "
                         "\"Test Connection\" lists the ones it offers."))
            return
        try:
            self.config.set_many(self._values())
        except OSError as e:
            self._warn(_("The settings were not saved: {0}").format(e))
            return
        if not self._save_key():
            self._warn(_("The settings were saved, but the stored API key could not be changed."))
            return
        self.accept()

    def _warn(self, message: str):
        QMessageBox.warning(self, _("LLM Settings"), message)
