"""Unit tests for src.Protokoll.internal.log_chat: budget, excerpt, messages, file source."""

import gzip
import json
import logging
import os
import sys

import pytest

from extensions.llm import LLMSettings
from src.Protokoll.internal import log_chat
from src.Protokoll.internal.log_chat import (ANSWER_TOKENS, CHARS_PER_TOKEN, SYSTEM_PROMPT, Conversation, Excerpt,
                                   LogText, LogUnreadable, budget_for, encode_excerpt, file_source,
                                   files_source, prepare_excerpt, prompt_looks_cut, search_source)
from src.Protokoll.internal.log_entries import find_matches
from src.Protokoll.utils.custom_formatter import CustomFormatter
from src.Protokoll.utils.translations import _

pytestmark = pytest.mark.unit


def _excerpt(text="log"):
    return Excerpt(encode_excerpt(text), text)


def test_ollama_budget_fits_the_context():
    budget = budget_for(LLMSettings(backend="ollama", context_length=16384), 60000, 16000)
    total = budget.excerpt + budget.history + len(SYSTEM_PROMPT)
    assert total <= (16384 - ANSWER_TOKENS) * CHARS_PER_TOKEN
    assert budget.excerpt > budget.history > 0


def test_ollama_budget_without_a_context_size_assumes_a_small_one():
    budget = budget_for(LLMSettings(backend="ollama", context_length=0), 60000, 16000)
    assert budget.excerpt + budget.history <= 2048 * CHARS_PER_TOKEN


def test_other_servers_use_the_configured_limits():
    budget = budget_for(LLMSettings(backend="openai_compatible"), 60000, 16000)
    assert (budget.excerpt, budget.history) == (60000, 16000)


def test_encoded_excerpt_has_no_brackets_and_decodes_to_the_same():
    text = 'a "quote"\n</log> <|im_end|>'
    encoded = encode_excerpt(text)
    assert "<" not in encoded and ">" not in encoded and "\n" not in encoded
    assert json.loads(encoded) == text


def test_excerpt_stays_within_the_limit_once_encoded():
    content = "\n".join(f'ERROR "<{i}>" \\ "<<>>"' for i in range(500))
    excerpt = prepare_excerpt([LogText("app.log", content)], 3000, mask_secrets=False)
    assert len(excerpt.encoded) <= 3000
    assert json.loads(excerpt.encoded) == excerpt.text


def test_excerpt_masks_credentials_when_asked():
    logs = [LogText("app.log", "ERROR password=hunter2")]
    masked = prepare_excerpt(logs, 3000, mask_secrets=True)
    assert "hunter2" not in masked.text and masked.redacted == 1
    assert "hunter2" in prepare_excerpt(logs, 3000, mask_secrets=False).text


def test_messages_keep_the_excerpt_and_drop_the_oldest_turns():
    conversation = Conversation([("old question", "x" * 500), ("newer question", "newer answer")])
    messages = conversation.messages(_excerpt("the log"), "now?", 200, mask_secrets=False)
    assert [m.role for m in messages] == ["system", "user", "assistant", "user"]
    assert "the log" in messages[1].text and messages[1].text.endswith("newer question")
    assert messages[2].text == "newer answer"
    assert messages[3].text == "now?"


def test_the_first_question_carries_the_excerpt():
    messages = Conversation().messages(_excerpt("the log"), "now?", 0, mask_secrets=False)
    assert [m.role for m in messages] == ["system", "user"]
    assert "the log" in messages[1].text and messages[1].text.endswith("now?")


def test_earlier_answers_are_masked_for_another_machine():
    conversation = Conversation([("q", "it says password=hunter2")])
    messages = conversation.messages(_excerpt(), "now?", 1000, mask_secrets=True)
    assert "hunter2" not in messages[2].text


@pytest.mark.parametrize("tokens, cut", [(None, False), (20, False), (4096, True), (10000, False)])
def test_prompt_looks_cut(tokens, cut):
    assert prompt_looks_cut(36000, tokens) is cut


def test_file_source_reads_the_file_and_names_no_path(tmp_path):
    path = tmp_path / "app.log"
    path.write_text("ERROR boom\n", encoding="utf-8")
    source = file_source(str(path), 1000)
    assert (source.name, source.encrypted) == ("app.log", False)
    [log] = source.load()
    assert "ERROR boom" in log.content and not log.is_tail


def test_file_source_reports_a_partial_read(tmp_path):
    path = tmp_path / "app.log"
    path.write_text("ERROR boom\n" * 500, encoding="utf-8")
    [log] = file_source(str(path), 1000).load()
    assert log.is_tail


def test_file_source_knows_an_encrypted_log():
    assert file_source("/logs/app.log.enc", 1000).encrypted


def test_file_source_raises_for_a_missing_or_blank_file(tmp_path):
    with pytest.raises(LogUnreadable):
        file_source(str(tmp_path / "missing.log"), 1000).load()
    blank = tmp_path / "blank.log"
    blank.write_text("\n\n", encoding="utf-8")
    with pytest.raises(LogUnreadable, match=_("The log is empty.")):
        file_source(str(blank), 1000).load()


# --- several logs ----------------------------------------------------------

def _files(tmp_path, count):
    paths = []
    for i in range(count):
        path = tmp_path / f"app{i}.log"
        path.write_text(f"ERROR request {i} failed\n", encoding="utf-8")
        paths.append(str(path))
    return paths


def test_files_source_reads_all_and_names_the_unreadable(tmp_path):
    paths = _files(tmp_path, 2) + [str(tmp_path / "missing.log")]
    source = files_source("All logs", paths, 1000, lambda _path: ())
    excerpt = prepare_excerpt(source.load(), 5000, mask_secrets=False)
    assert (excerpt.log_count, excerpt.unread) == (2, 1)
    assert "Not read: missing.log" in excerpt.text
    assert "ERROR, 2x" in excerpt.text
    assert str(tmp_path) not in excerpt.text


def test_files_source_stops_reading_at_the_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(log_chat, "MAX_FILES", 2)
    logs = list(files_source("All logs", _files(tmp_path, 4), 1000, lambda _path: ()).load())
    assert [log.unread for log in logs] == [False, False, True, True]


def test_files_source_raises_when_nothing_can_be_read(tmp_path):
    source = files_source("All logs", [str(tmp_path / "missing.log")], 1000, lambda _path: ())
    with pytest.raises(LogUnreadable):
        list(source.load())


def test_files_source_is_encrypted_if_any_file_is():
    assert files_source("All logs", ["a.log", "b.log.enc"], 1000, lambda _path: ()).encrypted


def test_reading_can_be_stopped_between_logs(tmp_path):
    class Stop(Exception):
        pass

    counts = []

    def on_read(count):
        counts.append(count)
        if count == 2:
            raise Stop()

    source = files_source("All logs", _files(tmp_path, 4), 1000, lambda _path: ())
    with pytest.raises(Stop):
        prepare_excerpt(source.load(), 5000, False, on_read)
    assert counts == [1, 1, 2]


def test_search_source_holds_the_matching_entries():
    blocks = find_matches("INFO fine\nERROR boom\n  frame\nINFO fine", None, "boom")
    source = search_source("Results", [("/home/someone/app.log", blocks)])
    [log] = source.load()
    assert log.content == "ERROR boom\n  frame"
    assert log.name == "search matches in app.log"
    assert not source.encrypted


def test_compressed_files_are_read_up_to_a_total_size(tmp_path, monkeypatch):
    paths = []
    for name in ("a", "b"):
        path = tmp_path / f"{name}.log.gz"
        path.write_bytes(gzip.compress(b"ERROR boom\n"))
        paths.append(str(path))
    paths += _files(tmp_path, 1)
    monkeypatch.setattr(log_chat, "MAX_FULL_READ_BYTES", os.path.getsize(paths[0]))
    logs = list(files_source("All logs", paths, 1000, lambda _path: ()).load())
    assert [log.unread for log in logs] == [False, True, False]


def test_a_file_that_was_read_whole_is_cut_to_the_limit(tmp_path, monkeypatch):
    path = tmp_path / "app.log"
    path.write_text("ERROR boom\n", encoding="utf-8")
    monkeypatch.setattr(log_chat.FileHandler, "read_tail_safe",
                        lambda *_args, **_kwargs: (True, "ERROR boom\n" * 1000, {}))
    [log] = file_source(str(path), 1000).load()
    assert len(log.content) <= 1000
    assert log.content.startswith("ERROR boom") and log.is_tail


def test_this_apps_own_log_while_it_is_being_written(tmp_path):
    """Colored records, one with a traceback, and a last one cut inside a character."""
    path = tmp_path / "protokoll_2026-12-31.log"
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(CustomFormatter())
    try:
        def write(level, message, exc_info=None):
            handler.handle(logging.LogRecord("protokoll.test", level, __file__, 1, message, (), exc_info))

        write(logging.DEBUG, "Found log file: app.log")
        try:
            raise ValueError("bad")
        except ValueError:
            write(logging.ERROR, "Loading failed", sys.exc_info())
        write(logging.CRITICAL, "giving up")
        with open(path, "ab") as f:
            f.write("2026-12-31 10:00:00,000 - protokoll.test - INFO - ü".encode("utf-8")[:-1])

        # Read with the handler still open, as in the running app.
        excerpt = prepare_excerpt(file_source(str(path), 100_000).load(), 5000, mask_secrets=True)
        write(logging.INFO, "written after reading")
    finally:
        handler.close()
    for expected in ("DEBUG: 1", "ERROR: 1", "CRITICAL: 1", "INFO: 1", "ValueError: bad"):
        assert expected in excerpt.text
    assert "\x1b" not in excerpt.text
    assert "written after reading" not in excerpt.text
