"""Conversation with the configured language model about logs.

Reading them, reading the API key and the request itself run on a daemon
thread per question. Its results carry the generation the question was asked
under, and those of an earlier generation are dropped. Text from the model and
from logs is shown in plain-text widgets, so markup in it stays text.
"""

import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Set
from urllib.parse import urlsplit

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                            QPlainTextEdit, QPushButton, QVBoxLayout, QWidget)

from extensions.llm import (PRIORITY_INTERACTIVE, CancelToken, GenerationRequest, GenerationResult,
                            LLMGenerationCancelled, LLMResponseException, LLMSettings, LLMUnavailable, Message)
from extensions.llm.client import THINKING_MODEL_MIN_TIMEOUT
from extensions.llm.postprocess import streaming_visible_response, thinking_chars_in_progress

from ..internal.log_chat import (Conversation, Excerpt, LogSource, LogUnreadable, budget_for,
                                 prepare_excerpt, prompt_looks_cut, request_timeout)
from ..utils.config_manager import ConfigManager
from ..utils.llm_config import get_llm_client, llm_settings_from_config, server_id
from ..utils.logging_setup import get_logger
from ..utils.theme_manager import ThemeManager
from ..utils.translations import _

logger = get_logger('ui.log_chat_window')

#: Shortest time between two updates of a growing answer.
STREAM_UPDATE_SECONDS = 0.1
#: Finish reasons of an answer the server withheld or broke off for its content.
REFUSAL_REASONS = ("refusal", "content_filter")


@dataclass
class SentRequest:
    """What went out with one question."""
    messages: List[Message]
    excerpt: Excerpt
    host: str
    is_remote: bool

    @property
    def char_count(self) -> int:
        return sum(len(message.text) for message in self.messages)

    def readable(self) -> str:
        """All messages, the log excerpt with its line breaks."""
        return "\n\n".join(
            f"[{message.role}]\n{message.text.replace(self.excerpt.encoded, self.excerpt.text, 1)}"
            for message in self.messages)


class _ChatSignals(QObject):
    """Carries a worker's results to the GUI thread; each has the generation
    first. Has no parent, so a worker can still emit after the window is gone."""
    reading = pyqtSignal(int, int)          # logs read so far
    sending = pyqtSignal(int, object)       # SentRequest
    progress = pyqtSignal(int, str, bool)   # answer so far, whether the model is reasoning
    finished = pyqtSignal(int, object)      # GenerationResult
    failed = pyqtSignal(int, str)


def _host_of(settings: LLMSettings) -> str:
    return urlsplit(settings.resolved_base_url).hostname or settings.resolved_base_url


class _ChatSession:
    """One conversation's state. Its logs are read for the first question, and later
    answers refer to the same text. They are read again only if changed settings
    call for another excerpt: holding many logs would take too much memory."""

    def __init__(self, source: LogSource):
        self.source = source
        self.conversation = Conversation()
        # Servers the user agreed to send an encrypted log's contents to.
        self.confirmed_servers: Set[str] = set()
        self._lock = threading.Lock()
        self._excerpt = None  # ((max_chars, mask_secrets), Excerpt)

    def excerpt(self, max_chars: int, mask_secrets: bool, on_read: Callable[[int], None]) -> Excerpt:
        """The excerpt for these limits; raises LogUnreadable. *on_read* is as for
        prepare_excerpt."""
        with self._lock:
            key = (max_chars, mask_secrets)
            if self._excerpt is None or self._excerpt[0] != key:
                self._excerpt = key, prepare_excerpt(self.source.load(), max_chars, mask_secrets, on_read)
            return self._excerpt[1]


class LogChatWindow(QWidget):
    """Stays open beside the main window. show_source() starts a conversation;
    nothing is sent before the user asks a question."""

    #: A question has been answered, has failed or was stopped.
    turn_ended = pyqtSignal()

    def __init__(self, config: ConfigManager, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.config = config
        self._session: Optional[_ChatSession] = None
        self._generation = 0
        self._cancel: Optional[CancelToken] = None
        self._question = ""
        self._sent: Optional[SentRequest] = None
        # The part of the answer on screen, and where it starts in the transcript.
        self._answer = ""
        self._answer_start = 0

        self._signals = _ChatSignals()
        self._signals.reading.connect(self._on_reading)
        self._signals.sending.connect(self._on_sending)
        self._signals.progress.connect(self._on_progress)
        self._signals.finished.connect(self._on_finished)
        self._signals.failed.connect(self._on_failed)

        self.setWindowTitle(_("Log Analysis"))
        self.resize(760, 640)
        layout = QVBoxLayout(self)

        header = QHBoxLayout()
        self.source_label = QLabel()
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        self.source_label.setWordWrap(True)
        header.addWidget(self.source_label, 1)
        self.show_sent_btn = QPushButton(_("Show Sent Text"))
        self.show_sent_btn.clicked.connect(self._show_sent)
        header.addWidget(self.show_sent_btn)
        layout.addLayout(header)

        self.transcript = QPlainTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setUndoRedoEnabled(False)
        layout.addWidget(self.transcript, 1)

        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        suggestions = QHBoxLayout()
        self.summarize_btn = QPushButton(_("Summarize Errors"))
        self.summarize_btn.clicked.connect(lambda: self.ask(_(
            "Summarize the errors and warnings in this log: which kinds are there, how often did "
            "each occur, and which matter most?")))
        self.cause_btn = QPushButton(_("Find the Cause"))
        self.cause_btn.clicked.connect(lambda: self.ask(_(
            "What is the most likely cause of the most serious error in this log, and what should "
            "I check first?")))
        self.explain_btn = QPushButton(_("Explain"))
        self.explain_btn.clicked.connect(lambda: self.ask(_(
            "Explain these log entries: what do they mean, and do they point to a problem?")))
        suggestions.addWidget(self.explain_btn)
        suggestions.addWidget(self.summarize_btn)
        suggestions.addWidget(self.cause_btn)
        suggestions.addStretch()
        self.copy_btn = QPushButton(_("Copy"))
        self.copy_btn.setToolTip(_("Copy the whole conversation"))
        self.copy_btn.clicked.connect(
            lambda: QApplication.clipboard().setText(self.transcript.toPlainText()))
        self.new_btn = QPushButton(_("New"))
        self.new_btn.setToolTip(_("Start over with the current contents of the log"))
        self.new_btn.clicked.connect(self._restart)
        suggestions.addWidget(self.copy_btn)
        suggestions.addWidget(self.new_btn)
        layout.addLayout(suggestions)

        entry = QHBoxLayout()
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText(_("Ask about this log..."))
        self.input_edit.returnPressed.connect(self._ask_entered)
        self.send_btn = QPushButton(_("Send"))
        self.send_btn.clicked.connect(self._ask_entered)
        self.stop_btn = QPushButton(_("Stop"))
        self.stop_btn.clicked.connect(self.stop)
        entry.addWidget(self.input_edit, 1)
        entry.addWidget(self.send_btn)
        entry.addWidget(self.stop_btn)
        layout.addLayout(entry)

        self.setStyleSheet(ThemeManager.get_dialog_style())
        self._update_controls()

    # ------------------------------------------------------------------
    # Conversation
    # ------------------------------------------------------------------

    @property
    def is_busy(self) -> bool:
        return self._cancel is not None

    def show_source(self, source: LogSource):
        """Start a conversation about *source*, ending the current one."""
        self._abandon_request()
        self._session = _ChatSession(source)
        self._sent = None
        self.transcript.clear()
        self.status_label.setText(_("Nothing is sent until you ask a question."))
        self.source_label.setText(_("Log: {0}").format(source.name))
        self._update_controls()
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_edit.setFocus()

    def _restart(self):
        if self._session is not None:
            self.show_source(self._session.source)

    def _ask_entered(self):
        self.ask(self.input_edit.text())

    def ask(self, question: str):
        question = question.strip()
        session = self._session
        if not question or session is None or self.is_busy:
            return
        try:
            # Without the key, which is slow to read; the worker does that.
            settings = llm_settings_from_config(self.config, api_key="")
        except LLMUnavailable as e:
            self.status_label.setText(str(e))
            return
        server = server_id(settings)
        if not self._may_send(session, settings, server):
            return

        self._generation += 1
        self._cancel = CancelToken()
        self._question = question
        self._answer = ""
        if self.input_edit.text().strip() == question:
            self.input_edit.clear()
        self._append(_("You: {0}").format(question) + "\n\n")
        self._answer_start = self._end_position()
        self.status_label.setText(_("Reading the log..."))
        self._update_controls()
        threading.Thread(
            target=self._work, name="log-chat", daemon=True,
            args=(self._signals, self.config, session, self._generation, self._cancel, question, server),
        ).start()

    def _may_send(self, session: _ChatSession, settings: LLMSettings, server: str) -> bool:
        """Ask before an encrypted log's contents go to another machine, once per
        conversation and server."""
        if not (session.source.encrypted and settings.is_remote) or server in session.confirmed_servers:
            return True
        answer = QMessageBox.question(
            self, _("Encrypted Log"),
            _("\"{0}\" contains text from an encrypted log. To answer, it is sent to {1} "
              "decrypted. Send it?").format(
                session.source.name, _host_of(settings)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return False
        session.confirmed_servers.add(server)
        return True

    @staticmethod
    def _work(signals: _ChatSignals, config: ConfigManager, session: _ChatSession, generation: int,
              cancel: CancelToken, question: str, server: str):
        """Answer one question; runs on the worker thread. Prompts and answers
        must not reach the app's log, which is a plaintext file."""
        try:
            client = get_llm_client(config)
            settings = client.settings
            if server_id(settings) != server:
                # The user saw, and may have agreed to, another server.
                raise LLMUnavailable(_("The LLM settings have changed. Ask again."))
            remote = settings.is_remote
            limits = [config.get(key) for key in (
                ConfigManager.LLM_MAX_PROMPT_CHARS, ConfigManager.LLM_MAX_HISTORY_CHARS)]
            if not all(isinstance(limit, int) and limit >= 0 for limit in limits):
                raise LLMUnavailable(_("The LLM configuration is invalid: {0}").format(limits))
            budget = budget_for(settings, *limits)
            def on_read(count):
                cancel.raise_if_cancelled()
                signals.reading.emit(generation, count)

            excerpt = session.excerpt(budget.excerpt, remote, on_read)
            messages = session.conversation.messages(excerpt, question, budget.history, mask_secrets=remote)
            cancel.raise_if_cancelled()
            sent = SentRequest(messages, excerpt, _host_of(settings), remote)
            signals.sending.emit(generation, sent)

            timeout = settings.timeout_seconds
            if not settings.model or client.is_thinking_model(settings.model):
                timeout = max(timeout, THINKING_MODEL_MIN_TIMEOUT)
            timeout = request_timeout(timeout, sent.char_count)

            last_update = 0.0

            def on_chunk(chunk):
                nonlocal last_update
                now = time.monotonic()
                if now - last_update >= STREAM_UPDATE_SECONDS:
                    last_update = now
                    signals.progress.emit(generation, streaming_visible_response(chunk.accumulated),
                                          thinking_chars_in_progress(chunk.accumulated) > 0)

            result = client.generate(GenerationRequest(messages, timeout=timeout), cancel=cancel,
                                     priority=PRIORITY_INTERACTIVE, on_chunk=on_chunk)
        except LLMGenerationCancelled:
            return  # Whoever cancelled has updated the window.
        except (LLMResponseException, LogUnreadable) as e:
            signals.failed.emit(generation, str(e))
        except Exception as e:
            logger.error(f"Log analysis failed: {type(e).__name__}")
            signals.failed.emit(generation, _("Unexpected error: {0}").format(type(e).__name__))
        else:
            signals.finished.emit(generation, result)

    def stop(self):
        """Stop the running answer; what has arrived stays in the transcript."""
        if self.is_busy:
            self._abandon_request()
            self._end_turn(note=_("[Stopped]"), restore_question=True)

    def _abandon_request(self):
        """Cancel the running request, if any, and ignore what it still delivers."""
        self._generation += 1
        cancel, self._cancel = self._cancel, None
        if cancel is not None:
            # Closing the connection can wait for the thread reading from it.
            threading.Thread(target=cancel.cancel, name="log-chat-cancel", daemon=True).start()

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------

    def _on_reading(self, generation: int, count: int):
        if generation == self._generation:
            self.status_label.setText(_("Reading the logs... ({0})").format(count))

    def _on_sending(self, generation: int, sent: SentRequest):
        if generation != self._generation:
            return
        self._sent = sent
        parts = [_("Log: {0}").format(self._session.source.name),
                 _("{0} characters sent to {1}").format(f"{sent.char_count:,}", sent.host)]
        if sent.is_remote:
            parts.append(_("another machine"))
        if sent.excerpt.log_count > 1:
            parts.append(_("logs: {0}").format(sent.excerpt.log_count))
        if sent.excerpt.tails:
            parts.append(_("read only at the end: {0}").format(sent.excerpt.tails))
        if sent.excerpt.unread:
            parts.append(_("not read: {0}").format(sent.excerpt.unread))
        if sent.excerpt.omitted_groups:
            parts.append(_("kinds of errors left out: {0}").format(sent.excerpt.omitted_groups))
        if sent.excerpt.redacted:
            parts.append(_("credentials masked: {0}").format(sent.excerpt.redacted))
        self.source_label.setText(" · ".join(parts))
        self.status_label.setText(_("Waiting for the answer..."))
        self._update_controls()

    def _on_progress(self, generation: int, answer: str, reasoning: bool):
        if generation != self._generation:
            return
        self._show_answer(answer)
        if reasoning:
            self.status_label.setText(_("The model is reasoning..."))
        elif answer:
            self.status_label.setText(_("Answering..."))

    def _on_finished(self, generation: int, result: GenerationResult):
        if generation != self._generation:
            return
        self._show_answer(result.text)
        refused = result.finish_reason in REFUSAL_REASONS
        if refused:
            note = _("[The model declined to answer or broke off its answer.]")
        elif result.is_empty():
            note = _("[The answer ran out of room before it began. Raise the context size or shorten the log excerpt.]") \
                if result.truncated else _("[The model returned no answer.]")
        elif result.truncated:
            note = _("[The answer was cut off at the length limit.]")
        else:
            note = ""
        usable = not refused and not result.is_empty()
        if usable:
            self._session.conversation.turns.append((self._question, result.text))
        cut = result.usage is not None and prompt_looks_cut(self._sent.char_count, result.usage.prompt_tokens)
        self._end_turn(note, restore_question=not usable, status=_(
            "The server seems to have read only part of the log excerpt. "
            "Shorten the excerpt in the LLM settings or raise the server's context size.") if cut else "")

    def _on_failed(self, generation: int, message: str):
        if generation == self._generation:
            self._end_turn(note=_("[Error: {0}]").format(message), restore_question=True)

    def _end_turn(self, note: str = "", restore_question: bool = False, status: str = ""):
        self._cancel = None
        if note:
            self._append(("\n" if self._answer else "") + note)
        self._append("\n\n")
        if restore_question and not self.input_edit.text():
            self.input_edit.setText(self._question)
        self.status_label.setText(status)
        self._update_controls()
        self.turn_ended.emit()

    # ------------------------------------------------------------------
    # Widgets
    # ------------------------------------------------------------------

    def _update_controls(self):
        ready = self._session is not None and not self.is_busy
        for button in (self.send_btn, self.explain_btn, self.summarize_btn, self.cause_btn):
            button.setEnabled(ready)
        self.stop_btn.setEnabled(self.is_busy)
        self.new_btn.setEnabled(self._session is not None)
        self.show_sent_btn.setEnabled(self._sent is not None)

    def _end_position(self) -> int:
        return self.transcript.document().characterCount() - 1

    def _append(self, text: str):
        self._replace_from(self._end_position(), text)

    def _show_answer(self, answer: str):
        """Show *answer* as the running turn's."""
        if answer.startswith(self._answer):
            self._append(answer[len(self._answer):])
        else:
            self._replace_from(self._answer_start, answer)
        self._answer = answer

    def _replace_from(self, position: int, text: str):
        """Replace the transcript from *position* on, keeping the reader's place
        unless they are at the end."""
        bar = self.transcript.verticalScrollBar()
        at_end = bar.value() >= bar.maximum()
        cursor = QTextCursor(self.transcript.document())
        cursor.setPosition(position)
        cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(text)
        if at_end:
            bar.setValue(bar.maximum())

    def _show_sent(self):
        if self._sent is None:
            return
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(_("Sent Text"))
        dialog.resize(760, 600)
        layout = QVBoxLayout(dialog)
        hint = QLabel(_("Sent with the last question to {0}. The log excerpt is shown with its line "
                        "breaks; it is sent as one JSON string.").format(self._sent.host))
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        text = QPlainTextEdit(self._sent.readable())
        text.setReadOnly(True)
        layout.addWidget(text)
        dialog.setStyleSheet(ThemeManager.get_dialog_style())
        dialog.open()

    def closeEvent(self, event):
        """End the conversation: it can hold a decrypted log."""
        self._abandon_request()
        self._session = None
        self._sent = None
        self._question = self._answer = ""
        self.transcript.clear()
        self.input_edit.clear()
        self._update_controls()
        super().closeEvent(event)
