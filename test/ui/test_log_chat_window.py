"""
UI tests (pytest-qt) for LogChatWindow and its entry in the main window. The
client is a stand-in, so no server is contacted.
"""

import threading

import pytest
from PyQt6.QtWidgets import QDialog, QMessageBox, QPlainTextEdit

import src.Protokoll.ui.log_chat_window as chat_module
from extensions.llm import (GenerationResult, LLMGenerationCancelled, LLMResponseException, LLMSettings,
                            StreamChunk, Usage)
from src.Protokoll.internal.log_chat import LogSource, LogText, LogUnreadable
from src.Protokoll.internal.log_search import SearchOutcome
from src.Protokoll.internal.tracker import Tracker
from src.Protokoll.ui.log_chat_window import LogChatWindow
from src.Protokoll.utils.config_manager import ConfigManager
from src.Protokoll.utils.translations import _

pytestmark = pytest.mark.ui

REMOTE = dict(backend="openai_compatible", base_url="https://llm.example/v1", model="m")
TIMEOUT_MS = 5000


class FakeClient:
    """Answers with *result*, or raises it. With *hold*, waits to be cancelled
    after the first chunk."""

    def __init__(self, settings, result, hold=False):
        self.settings = settings
        self.result = result
        self.hold = hold
        self.requests = []
        self.cancelled = threading.Event()

    def is_thinking_model(self, _model):
        return False

    def generate(self, req, *, cancel, priority, on_chunk):
        self.requests.append(req)
        if isinstance(self.result, Exception):
            raise self.result
        on_chunk(StreamChunk(self.result.text, self.result.text, False))
        if self.hold:
            cancel.wait(10)
            self.cancelled.set()
            raise LLMGenerationCancelled()
        return self.result


@pytest.fixture
def config():
    manager = ConfigManager()
    manager.set(ConfigManager.LLM_ENABLED, True)
    return manager


@pytest.fixture
def chat(qtbot, config):
    window = LogChatWindow(config)
    qtbot.addWidget(window)
    return window


@pytest.fixture
def use_client(monkeypatch, config):
    def use(result=None, hold=False, **settings):
        if settings:
            config.set_many({f"llm.{name}": value for name, value in settings.items()})
        client = FakeClient(LLMSettings(**(settings or {"backend": "ollama"})),
                            result or GenerationResult("an answer"), hold)
        monkeypatch.setattr(chat_module, "get_llm_client", lambda _config: client)
        return client
    return use


def _source(content="ERROR boom", encrypted=False, name="app.log"):
    return LogSource(name, lambda: [LogText(name, content)], encrypted)


def _ask(qtbot, chat, question="why?"):
    with qtbot.waitSignal(chat.turn_ended, timeout=TIMEOUT_MS):
        chat.ask(question)


def _start_and_hold(qtbot, chat):
    chat.ask("why?")
    qtbot.waitUntil(lambda: "an answer" in chat.transcript.toPlainText(), timeout=TIMEOUT_MS)


def test_opening_sends_nothing(chat, use_client):
    client = use_client()
    chat.show_source(_source())
    assert not chat.is_busy
    assert client.requests == []


def test_question_and_follow_up(qtbot, chat, use_client):
    client = use_client()
    chat.show_source(_source())
    _ask(qtbot, chat, "why?")
    _ask(qtbot, chat, "and then?")

    text = chat.transcript.toPlainText()
    assert text.index("why?") < text.index("an answer") < text.index("and then?")
    assert text.count("an answer") == 2
    assert [m.role for m in client.requests[1].messages] == ["system", "user", "assistant", "user"]
    assert "ERROR boom" in client.requests[1].messages[1].text


def test_the_log_is_read_once_per_conversation(qtbot, chat, use_client):
    use_client()
    reads = []

    def load():
        reads.append(1)
        return [LogText("app.log", "ERROR boom")]

    chat.show_source(LogSource("app.log", load))
    _ask(qtbot, chat)
    _ask(qtbot, chat)
    assert len(reads) == 1


def test_a_long_excerpt_gets_more_time(qtbot, chat, use_client):
    client = use_client(**REMOTE)
    chat.show_source(_source("\n".join(f"INFO {'abcdefghij'[i % 10]} " + "x" * 80 for i in range(300))))
    _ask(qtbot, chat)
    assert client.requests[0].timeout > client.settings.timeout_seconds + 60


def test_markup_in_an_answer_stays_text(qtbot, chat, use_client):
    use_client(GenerationResult("<b>bold</b> & <img src=x>"))
    chat.show_source(_source())
    _ask(qtbot, chat)
    assert "<b>bold</b> & <img src=x>" in chat.transcript.toPlainText()


def test_the_final_answer_replaces_what_was_streamed(qtbot, chat, use_client):
    client = use_client()
    chat.show_source(_source())

    def generate(req, *, cancel, priority, on_chunk):
        on_chunk(StreamChunk("draft", "draft", False))
        return GenerationResult("final")

    client.generate = generate
    _ask(qtbot, chat)
    text = chat.transcript.toPlainText()
    assert "final" in text and "draft" not in text


@pytest.mark.parametrize("result, note, kept", [
    (GenerationResult("half", truncated=True), "[The answer was cut off at the length limit.]", True),
    (GenerationResult(""), "[The model returned no answer.]", False),
    (GenerationResult("no", finish_reason="refusal"),
     "[The model declined to answer or broke off its answer.]", False),
])
def test_unusable_answers_are_marked(qtbot, chat, use_client, result, note, kept):
    use_client(result)
    chat.show_source(_source())
    _ask(qtbot, chat)
    assert _(note) in chat.transcript.toPlainText()
    assert len(chat._session.conversation.turns) == (1 if kept else 0)
    assert chat.input_edit.text() == ("" if kept else "why?")


def test_failure_is_shown_and_the_question_kept(qtbot, chat, use_client):
    use_client(LLMResponseException("no such model"))
    chat.show_source(_source())
    chat.input_edit.setText("why?")
    _ask(qtbot, chat)
    assert _("[Error: {0}]").format("no such model") in chat.transcript.toPlainText()
    assert chat.input_edit.text() == "why?"
    assert chat.send_btn.isEnabled()


def test_unreadable_log_is_reported(qtbot, chat, use_client):
    client = use_client()

    def load():
        raise LogUnreadable("no key")

    chat.show_source(LogSource("app.log", load))
    _ask(qtbot, chat)
    assert _("[Error: {0}]").format("no key") in chat.transcript.toPlainText()
    assert client.requests == []


def test_stop_keeps_what_has_arrived(qtbot, chat, use_client):
    client = use_client(hold=True)
    chat.show_source(_source())
    _start_and_hold(qtbot, chat)
    chat.stop()
    assert client.cancelled.wait(5)
    text = chat.transcript.toPlainText()
    assert "an answer" in text and _("[Stopped]") in text
    assert not chat.is_busy
    assert chat.input_edit.text() == "why?"


def test_closing_during_an_answer_cancels_and_forgets(qtbot, chat, use_client):
    client = use_client(hold=True)
    chat.show_source(_source())
    _start_and_hold(qtbot, chat)
    chat.close()
    assert client.cancelled.wait(5)
    qtbot.wait(50)
    assert chat.transcript.toPlainText() == ""
    assert chat._session is None


def test_a_new_source_drops_the_running_answer(qtbot, chat, use_client):
    client = use_client(hold=True)
    chat.show_source(_source())
    _start_and_hold(qtbot, chat)
    chat.show_source(_source(name="other.log"))
    assert client.cancelled.wait(5)
    qtbot.wait(50)
    assert chat.transcript.toPlainText() == ""
    assert "other.log" in chat.source_label.text()


@pytest.mark.parametrize("encrypted, settings, asks", [
    (True, REMOTE, True), (False, REMOTE, False), (True, {}, False)])
def test_confirmation_for_an_encrypted_log_and_another_machine(
        qtbot, chat, use_client, monkeypatch, encrypted, settings, asks):
    client = use_client(**settings)
    asked = []

    def question(_parent, _title, text, *_args):
        asked.append(text)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", question)
    chat.show_source(_source(encrypted=encrypted))
    _ask(qtbot, chat)
    _ask(qtbot, chat)
    assert len(asked) == (1 if asks else 0)
    assert all("llm.example" in text for text in asked)
    assert len(client.requests) == 2


def test_declining_the_confirmation_sends_nothing(chat, use_client, monkeypatch):
    client = use_client(**REMOTE)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.No)
    chat.show_source(_source(encrypted=True))
    chat.input_edit.setText("why?")
    chat.ask("why?")
    assert not chat.is_busy
    assert client.requests == []
    assert chat.input_edit.text() == "why?"


def test_a_server_changed_after_asking_gets_nothing(qtbot, chat, use_client, config):
    client = use_client(**REMOTE)
    config.set(ConfigManager.LLM_BASE_URL, "https://other.example/v1")
    chat.show_source(_source())
    _ask(qtbot, chat)
    assert client.requests == []


@pytest.mark.parametrize("settings, sent", [(REMOTE, False), ({}, True)])
def test_credentials_are_masked_for_another_machine_only(qtbot, chat, use_client, settings, sent):
    client = use_client(**settings)
    chat.show_source(_source("ERROR password=hunter2"))
    _ask(qtbot, chat)
    assert ("hunter2" in client.requests[0].messages[1].text) is sent


def test_warns_when_the_server_read_only_part(qtbot, chat, use_client):
    use_client(GenerationResult("an answer", usage=Usage(prompt_tokens=1000)),
               backend="ollama", context_length=16384)
    chat.show_source(_source("\n".join(f"INFO line {'abcdefghij'[i % 10]} " + "x" * 80 for i in range(500))))
    _ask(qtbot, chat)
    assert chat.status_label.text() == _(
        "The server seems to have read only part of the log excerpt. "
        "Shorten the excerpt in the LLM settings or raise the server's context size.")


def test_sent_text_can_be_inspected(qtbot, chat, use_client):
    use_client()
    chat.show_source(_source("ERROR boom\nsecond line"))
    assert not chat.show_sent_btn.isEnabled()
    _ask(qtbot, chat)
    chat.show_sent_btn.click()
    dialog = chat.findChild(QDialog)
    shown = dialog.findChild(QPlainTextEdit).toPlainText()
    dialog.close()
    assert "ERROR boom\nsecond line" in shown and "why?" in shown


# --- main window -----------------------------------------------------------

def test_menu_says_why_analysis_is_unavailable(window):
    window._update_llm_menu()
    assert not window.analyze_file_action.isEnabled()
    assert window.analyze_file_action.toolTip() == _("Enable the LLM features in the LLM settings first.")

    window.config_manager.set(ConfigManager.LLM_ENABLED, True)
    window._update_llm_menu()
    assert not window.analyze_file_action.isEnabled()
    assert window.analyze_file_action.toolTip() == _("Select a log file first.")


def test_analyze_file_opens_a_conversation_that_closes_with_the_window(window, monkeypatch, tmp_path):
    path = tmp_path / "app.log"
    path.write_text("ERROR boom\n", encoding="utf-8")
    monkeypatch.setattr(window, "get_current_log_file_path", lambda: str(path))
    window.config_manager.set(ConfigManager.LLM_ENABLED, True)
    window._update_llm_menu()
    assert window.analyze_file_action.isEnabled()

    window.analyze_file_action.trigger()
    chat = window._chat_window
    assert chat.isVisible()
    assert "app.log" in chat.source_label.text()
    window.close()
    assert not chat.isVisible()
    assert chat._session is None


def _select_text(window, text):
    window.log_viewer.setPlainText(text)
    window.log_viewer.selectAll()


def test_menu_follows_selection_and_search(window):
    window.config_manager.set(ConfigManager.LLM_ENABLED, True)
    window._update_llm_menu()
    assert not window.explain_selection_action.isEnabled()
    assert not window.discuss_search_action.isEnabled()

    _select_text(window, "ERROR boom")
    window._shown_search = ("boom", SearchOutcome())
    menu = window._viewer_menu()
    assert window.explain_selection_action in menu.actions()
    assert window.explain_selection_action.isEnabled()
    assert window.discuss_search_action.isEnabled()
    menu.deleteLater()


@pytest.mark.parametrize("file_name, encrypted", [("app.log", False), ("app.log.enc", True)])
def test_explain_selection_uses_the_selected_lines(window, monkeypatch, file_name, encrypted):
    monkeypatch.setattr(window, "get_current_log_file_path", lambda: f"/logs/{file_name}")
    _select_text(window, "ERROR boom\n  frame")
    window.explain_selection()
    source = window._chat_window._session.source
    [log] = source.load()
    assert log.content == "ERROR boom\n  frame"
    assert log.name == f"selection from {file_name}"
    assert source.encrypted is encrypted


def test_search_results_can_be_discussed_until_the_view_changes(qtbot, window, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text("INFO fine\nERROR boom\n", encoding="utf-8")
    tracker = Tracker("my-app", config_manager=window.config_manager)
    tracker.add_log_directory(str(log_dir))
    window.current_tracker = tracker
    window.search_all_files.setChecked(True)
    window.search_edit.setText("boom")
    with qtbot.waitSignal(window.search_finished, timeout=TIMEOUT_MS):
        window.search_logs()

    window.discuss_search_results()
    [log] = window._chat_window._session.source.load()
    assert log.content.strip() == "ERROR boom"

    window._begin_viewer_update()
    assert window._shown_search is None


def test_analyze_all_takes_the_listed_logs_without_settings_files(window, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "app.log").write_text("ERROR boom\n", encoding="utf-8")
    (log_dir / "worker.log").write_text("ERROR boom\n", encoding="utf-8")
    (log_dir / "app.ini").write_text("password=hunter2\n", encoding="utf-8")
    tracker = Tracker("my-app", config_manager=window.config_manager)
    tracker.add_log_directory(str(log_dir))
    window.current_tracker = tracker
    window.update_log_files_list()

    window.analyze_all_log_files()
    logs = list(window._chat_window._session.source.load())
    assert sorted(log.name for log in logs) == ["app.log", "worker.log"]
