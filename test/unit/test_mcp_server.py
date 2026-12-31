"""Unit tests for src.Protokoll.mcp_server.server, through the SDK's client in memory. Skipped
without the MCP SDK (requirements-mcp.txt)."""

import logging

import pytest

pytest.importorskip("mcp.server.mcpserver")

import anyio
from mcp import Client

from src.Protokoll.internal.log_query import (LogFileInfo, LogFileList, LogOverview, LogText, QueryError, SearchMatch,
                                    SearchResult, SkippedFile, TrackerInfo)
from src.Protokoll.mcp_server.server import create_server, logger

pytestmark = pytest.mark.unit


class FakeQuery:
    def __init__(self):
        self.calls = []

    def list_trackers(self, check_cancelled):
        check_cancelled()  # Raises outside a worker thread of the server.
        return [TrackerInfo("app", "My app", True)]

    def list_log_files(self, tracker, limit, check_cancelled):
        if tracker != "app":
            raise QueryError("no such tracker")
        return LogFileList(
            [LogFileInfo("/a.log", 3, "2026-01-01T00:00:00+00:00", False, False, True, ["large"])], 1)

    def log_overview(self, tracker, path, max_chars, check_cancelled):
        return LogOverview(path, "text", 2, {"ERROR": 1, "no level": 1}, 1, 0, False, 0, 2)

    def read_log(self, tracker, path, before_offset, max_chars, check_cancelled):
        if path == "/crash":
            raise RuntimeError("private detail")
        return LogText(path, "text", None, True, 0)

    def search_logs(self, *args):
        self.calls.append(args[:-1])
        return SearchResult([SearchMatch("/a.log", 1, [1], "text")], 1, skipped=[SkippedFile("/b.log", "why")])


@pytest.fixture
def query():
    return FakeQuery()


def _use(query, action):
    async def run():
        async with Client(create_server(query)) as client:
            return await action(client)
    return anyio.run(run)


def _call(query, tool, **arguments):
    return _use(query, lambda client: client.call_tool(tool, arguments))


def test_tools_are_read_only_and_in_a_fixed_order(query):
    tools = _use(query, lambda client: client.list_tools()).tools
    assert [tool.name for tool in tools] == ["list_trackers", "list_log_files", "log_overview", "read_log",
                                              "search_logs"]
    for tool in tools:
        assert tool.description and tool.output_schema
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.open_world_hint is False


def test_results_are_structured(query):
    assert _call(query, "list_trackers").structured_content == {
        "trackers": [{"name": "app", "description": "My app", "encrypted_logs_readable": True}]}
    listed = _call(query, "list_log_files", tracker="app").structured_content["files"][0]
    assert (listed["path"], listed["warnings"]) == ("/a.log", ["large"])
    assert _call(query, "read_log", tracker="app", path="/a.log").structured_content == {
        "path": "/a.log", "text": "text", "start_offset": None, "has_earlier": True, "masked_credentials": 0}
    assert _call(query, "log_overview", tracker="app", path="/a.log").structured_content["level_counts"] == {
        "ERROR": 1, "no level": 1}
    overview = _call(query, "log_overview", tracker="app").structured_content
    assert (overview["path"], overview["files_covered"], overview["skipped"]) == (None, 2, [])
    found = _call(query, "search_logs", tracker="app", terms=["x"]).structured_content
    assert found["matches"][0]["matching_lines"] == [1]
    assert found["skipped"] == [{"path": "/b.log", "reason": "why"}]


def test_search_arguments_reach_the_query_in_order(query):
    _call(query, "search_logs", tracker="app", terms=["x", "y"], match="all", path="/a.log",
          context_before=1, context_after=2, limit=3, max_chars=4000)
    assert query.calls == [("app", ["x", "y"], "all", "/a.log", 1, 2, 3, 4000)]


def test_a_refusal_tells_the_client_why(query):
    result = _call(query, "list_log_files", tracker="other")
    assert result.is_error
    assert "no such tracker" in result.content[0].text


def test_a_crash_names_its_type_only(query):
    result = _call(query, "read_log", tracker="app", path="/crash")
    assert result.is_error
    assert "RuntimeError" in result.content[0].text
    assert "private detail" not in result.content[0].text


@pytest.mark.parametrize("arguments", [
    {"tracker": "app", "terms": []},
    {"tracker": "app", "terms": ["x"], "limit": 501},
    {"tracker": "app", "terms": ["x"], "match": "none"}])
def test_arguments_outside_the_limits_are_refused(query, arguments):
    assert _call(query, "search_logs", **arguments).is_error
    assert query.calls == []


def test_the_log_holds_nothing_of_the_request(query):
    messages = []

    class Collect(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = Collect()
    logger.addHandler(handler)
    try:
        _call(query, "search_logs", tracker="private-tracker", terms=["private-term"], path="/private")
        _call(query, "read_log", tracker="private-tracker", path="/crash")
    finally:
        logger.removeHandler(handler)
    assert len(messages) == 2
    assert messages[0].startswith("search_logs: ok") and messages[1].startswith("read_log: failed (RuntimeError)")
    assert "private" not in " ".join(messages)
