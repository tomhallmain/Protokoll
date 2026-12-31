"""Unit tests for src.Protokoll.internal.log_query: what the MCP server hands out, and to whom."""

import bz2
import gzip
import os
import zipfile

import pytest

from src.Protokoll.internal import log_query
from src.Protokoll.internal.log_query import LogQuery, QueryError
from src.Protokoll.internal.tracker import MCP_ACCESS_ALL, MCP_ACCESS_NONE, MCP_ACCESS_PLAIN, Tracker
from src.Protokoll.utils.app_info_cache import AppInfoCache, CacheUnavailable
from src.Protokoll.utils.config_manager import ConfigManager
from src.Protokoll.utils.globals import AppInfo

pytestmark = pytest.mark.unit

LOG = ("2026-01-01 10:00:00 INFO started\n"
       "2026-01-01 10:00:01 ERROR Database gone\n"
       "Traceback (most recent call last):\n"
       "ValueError: bad host\n"
       "2026-01-01 10:00:02 INFO stopped\n")


@pytest.fixture
def logs(tmp_path):
    directory = tmp_path / "logs"
    directory.mkdir()
    return directory


@pytest.fixture
def share(logs):
    def _share(access=MCP_ACCESS_ALL, name="app", directory=logs):
        tracker = Tracker(name, "My app", ConfigManager())
        tracker.set_mcp_access(access)
        tracker.set_log_directories([str(directory)])
        return tracker
    return _share


def _write(path, text, age=0):
    path.write_bytes(text.encode("utf-8"))
    modified = 1_700_000_000 - age
    os.utime(path, (modified, modified))
    return str(path)


def _link(target, link):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("links cannot be created here")


def _names(result):
    return [os.path.basename(item.path) for item in result.files]


# --- access ----------------------------------------------------------------

def test_only_shared_trackers_are_visible(share, logs):
    path = _write(logs / "app.log", LOG)
    share(MCP_ACCESS_PLAIN, "plain")
    share(MCP_ACCESS_ALL, "all")
    share(MCP_ACCESS_NONE, "private")
    query = LogQuery()

    assert [(item.name, item.encrypted_logs_readable) for item in query.list_trackers()] == [
        ("all", True), ("plain", False)]
    messages = set()
    for name in ("private", "unknown"):
        for request in (lambda: query.list_log_files(name), lambda: query.read_log(name, path),
                        lambda: query.search_logs(name, ["error"])):
            with pytest.raises(QueryError) as error:
                request()
            messages.add(str(error.value))
    assert len(messages) == 1


def test_withdrawn_access_holds_from_the_next_call(share, logs):
    path = _write(logs / "app.log", LOG)
    tracker = share()
    query = LogQuery()
    assert query.read_log("app", path).text == LOG

    tracker.set_mcp_access(MCP_ACCESS_NONE)
    tracker.save_metadata()
    with pytest.raises(QueryError):
        query.read_log("app", path)
    assert query.list_trackers() == []


def test_a_damaged_cache_is_an_error_until_it_can_be_read_again(share, monkeypatch):
    monkeypatch.setattr(log_query, "_LOAD_RETRY_SECONDS", 0)
    tracker = share()
    query = LogQuery()
    cache_file = os.path.join(os.environ["PROTOKOLL_CACHE_DIR"], AppInfoCache.CACHE_FILENAME)
    with open(cache_file, "wb") as f:
        f.write(b"damaged")
    for _attempt in range(2):
        with pytest.raises(QueryError):
            query.list_trackers()

    tracker.save_metadata()
    assert [item.name for item in query.list_trackers()] == ["app"]


def test_without_an_existing_install_nothing_is_created(tmp_path):
    with pytest.raises(CacheUnavailable):
        LogQuery()
    assert not (tmp_path / "cache").exists()


def test_requests_change_nothing(share, logs, tmp_path, fake_keyring, write_encrypted_log):
    path = _write(logs / "app.log", LOG)
    write_encrypted_log(logs / "app.log.enc", ["ERROR encrypted"])
    share()

    def files():
        return {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}

    before, credentials = files(), dict(fake_keyring)
    query = LogQuery()
    query.list_trackers()
    query.list_log_files("app")
    query.read_log("app", path)
    query.log_overview("app", path)
    query.search_logs("app", ["error"])
    assert files() == before
    assert fake_keyring == credentials


# --- which files -----------------------------------------------------------

def test_lists_log_types_only_and_the_newest_first(share, logs):
    _write(logs / "old.log", LOG, age=100)
    _write(logs / "new.txt", LOG)
    for name in ("config.json", "app.ini", "data.csv"):
        _write(logs / name, "password=x")
    (logs / "settings.json.gz").write_bytes(gzip.compress(b"{}"))
    share()

    result = LogQuery().list_log_files("app")
    assert _names(result) == ["new.txt", "old.log"]
    assert result.total == 2
    limited = LogQuery().list_log_files("app", limit=1)
    assert _names(limited) == ["new.txt"]
    assert limited.total == 2


@pytest.mark.parametrize("name, shared", [
    ("app.log.gz", True), ("app.log.1.gz", True), ("app.2026-01-01.bz2", True), ("app.log.enc", True),
    ("config.json.gz", False), ("config.json.1.gz", False), ("app.ini.enc", False), ("config.json", False)])
def test_the_type_inside_a_container_decides(name, shared):
    assert log_query._has_shared_type(name) is shared


def test_the_list_names_files_that_are_not_text(share, logs):
    _write(logs / "app.log", LOG)
    (logs / "binary.log").write_bytes(b"\x00\x01" * 100)
    share()
    warnings = {os.path.basename(item.path): item.warnings for item in LogQuery().list_log_files("app").files}
    assert warnings["app.log"] == []
    assert len(warnings["binary.log"]) == 1


def test_refuses_paths_outside_the_tracker(share, logs, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _write(logs / "app.log", LOG)
    outside = _write(other / "other.log", LOG)
    config = _write(logs / "config.json", "{}")
    share()
    share(MCP_ACCESS_ALL, "other", other)
    query = LogQuery()
    for path in (outside, os.path.join(str(logs), "..", "other", "other.log"), config, "app.log", ""):
        with pytest.raises(QueryError):
            query.read_log("app", path)
        with pytest.raises(QueryError):
            query.search_logs("app", ["error"], path=path)


def test_a_link_counts_by_its_target(share, logs, tmp_path):
    _write(logs / "config.json", "ERROR")
    _link(_write(tmp_path / "outside.log", LOG), logs / "outside.log")
    _link(logs / "config.json", logs / "config.log")
    share()
    query = LogQuery()
    assert query.list_log_files("app").files == []
    assert query.search_logs("app", ["error"]).files_searched == 0
    with pytest.raises(QueryError):
        query.read_log("app", str(logs / "outside.log"))


def test_a_zip_archive_is_read_only_if_its_first_log_is_of_a_shared_type(share, logs):
    with zipfile.ZipFile(logs / "good.zip", "w") as archive:
        archive.writestr("app.log", LOG)
    with zipfile.ZipFile(logs / "bad.zip", "w") as archive:
        archive.writestr("folder.log/", "")
        archive.writestr("config.json", "ERROR secret")
    share()
    query = LogQuery()
    assert "Database gone" in query.read_log("app", str(logs / "good.zip")).text
    with pytest.raises(QueryError):
        query.read_log("app", str(logs / "bad.zip"))
    result = query.search_logs("app", ["error"])
    assert [os.path.basename(item.path) for item in result.matches] == ["good.zip"]
    assert [os.path.basename(item.path) for item in result.skipped] == ["bad.zip"]


# --- encrypted logs --------------------------------------------------------

def test_encrypted_logs_are_read_only_with_full_access(share, logs, write_encrypted_log):
    path = str(write_encrypted_log(logs / "app.log.enc", LOG.splitlines()))
    share(MCP_ACCESS_PLAIN, "plain")
    share(MCP_ACCESS_ALL, "all")
    query = LogQuery()

    assert query.read_log("all", path).text == LOG
    assert query.search_logs("all", ["database"]).total_matches == 1
    assert [item.readable for item in query.list_log_files("plain").files] == [False]
    with pytest.raises(QueryError):
        query.read_log("plain", path)
    result = query.search_logs("plain", ["database"])
    assert result.matches == [] and result.total_skipped == 1


def test_a_missing_key_does_not_reveal_the_identities_tried(share, logs, write_encrypted_log, fake_keyring):
    path = str(write_encrypted_log(logs / "x.log.enc", ["ERROR"], app_identifier="unrelated"))
    tracker = share()
    tracker.set_log_encryption("", "secret_identity")
    tracker.save_metadata()
    query = LogQuery()
    with pytest.raises(QueryError) as error:
        query.read_log("app", path)
    reason = query.search_logs("app", ["error"]).skipped[0].reason
    for message in (str(error.value), reason):
        assert "secret_identity" not in message
        assert AppInfo.LOG_ENCRYPTION_SERVICE not in message


# --- reading ---------------------------------------------------------------

def test_paging_backwards_returns_every_line_once(share, logs):
    text = "".join(f"2026-01-01 10:00:00 INFO line {number}\n" for number in range(400))
    path = _write(logs / "app.log", text)
    share()
    query = LogQuery()
    page = query.read_log("app", path, max_chars=log_query.MIN_CHARS)
    pages = [page.text]
    while page.has_earlier:
        page = query.read_log("app", path, page.start_offset, log_query.MIN_CHARS)
        assert len(page.text) <= log_query.MIN_CHARS
        pages.append(page.text)
    assert "".join(reversed(pages)) == text
    assert page.start_offset == 0
    with pytest.raises(QueryError):
        query.read_log("app", path, 0)
    with pytest.raises(QueryError):
        query.read_log("app", path, len(text) + 1)


def test_the_end_of_a_compressed_log_is_read_but_not_paged(share, logs):
    text = "".join(f"line {number}\n" for number in range(1000))
    (logs / "a.log.gz").write_bytes(gzip.compress(text.encode()))
    (logs / "b.log.bz2").write_bytes(bz2.compress(text.encode()))
    share()
    query = LogQuery()
    for name in ("a.log.gz", "b.log.bz2"):
        page = query.read_log("app", str(logs / name), max_chars=log_query.MIN_CHARS)
        assert page.text.endswith("line 999\n")
        assert page.text.startswith("line ")
        assert page.has_earlier and page.start_offset is None
        with pytest.raises(QueryError):
            query.read_log("app", str(logs / name), 10)


def test_an_empty_log_is_empty(share, logs):
    path = _write(logs / "app.log", "")
    share()
    page = LogQuery().read_log("app", path)
    assert (page.text, page.has_earlier) == ("", False)


def test_colors_are_removed_and_credentials_masked(share, logs):
    path = _write(logs / "app.log", "\x1b[31mERROR\x1b[0m login password=hunter2\n")
    share()
    query = LogQuery()
    page = query.read_log("app", path)
    match = query.search_logs("app", ["login"]).matches[0]
    assert page.text.strip() == match.text == "ERROR login password=[REDACTED]"
    assert page.masked_credentials == 1


# --- overview ---------------------------------------------------------------

def test_an_overview_counts_and_groups(share, logs):
    text = "".join(f"2026-01-01 10:00:{number:02d} ERROR job {number} failed, password=hunter2\n"
                   for number in range(3))
    path = _write(logs / "app.log", LOG + text)
    share()
    overview = LogQuery().log_overview("app", path)
    assert overview.level_counts == {"INFO": 2, "ERROR": 4}
    assert (overview.entry_count, overview.problem_kinds, overview.omitted_kinds) == (6, 2, 0)
    assert "ERROR, 3x" in overview.text
    assert "hunter2" not in overview.text and overview.masked_credentials == 3
    assert not overview.only_end_of_file


def test_an_overview_of_a_large_log_covers_its_end_within_the_limit(share, logs, monkeypatch):
    monkeypatch.setattr(log_query, "OVERVIEW_BYTES", 5000)
    text = "".join(f"2026-01-01 10:00:00 INFO line {number}\n" for number in range(1000))
    path = _write(logs / "app.log", text)
    (logs / "app.log.gz").write_bytes(gzip.compress(text.encode()))
    share()
    for name in (path, str(logs / "app.log.gz")):
        overview = LogQuery().log_overview("app", name, max_chars=log_query.MIN_CHARS)
        assert overview.only_end_of_file
        assert 0 < overview.entry_count < 1000
        assert len(overview.text) <= log_query.MIN_CHARS
        assert "Only the end of the file was read" in overview.text


def test_an_overview_needs_the_same_access_as_reading(share, logs, tmp_path, write_encrypted_log):
    path = str(write_encrypted_log(logs / "app.log.enc", LOG.splitlines()))
    share(MCP_ACCESS_PLAIN, "plain")
    share(MCP_ACCESS_ALL, "all")
    share(MCP_ACCESS_NONE, "private")
    query = LogQuery()
    assert query.log_overview("all", path).entry_count == 3
    for tracker, file in (("plain", path), ("private", path), ("all", _write(tmp_path / "outside.log", LOG))):
        with pytest.raises(QueryError):
            query.log_overview(tracker, file)


def test_an_overview_of_all_files_groups_across_them(share, logs, write_encrypted_log):
    (logs / "sub").mkdir()
    _write(logs / "a.log", "2026-01-01 10:00:00 ERROR job 1 failed, password=hunter2\n")
    _write(logs / "b.log", "2026-01-01 10:00:01 ERROR job 2 failed, password=hunter2\n", age=100)
    nested = _write(logs / "sub" / "a.log", "2026-01-01 10:00:02 INFO nested\n", age=200)
    encrypted = str(write_encrypted_log(logs / "app.log.enc", ["ERROR private"]))
    share(MCP_ACCESS_PLAIN)
    overview = LogQuery().log_overview("app")
    assert overview.path is None
    assert (overview.files_covered, overview.total_skipped, overview.files_not_reached) == (3, 1, 0)
    assert overview.skipped[0].path == encrypted
    assert overview.level_counts == {"ERROR": 2, "INFO": 1}
    assert (overview.problem_kinds, overview.masked_credentials) == (1, 2)
    assert "ERROR, 2x" in overview.text
    assert nested in overview.text  # Two files are called a.log.
    assert "Not read: app.log.enc" in overview.text
    assert "hunter2" not in overview.text and "private" not in overview.text


def test_an_overview_of_a_tracker_without_logs_is_empty(share):
    share()
    overview = LogQuery().log_overview("app")
    assert (overview.files_covered, overview.entry_count) == (0, 0)


def test_an_overview_of_all_files_ends_when_time_runs_out(share, logs):
    _write(logs / "new.log", LOG)
    _write(logs / "old.log", LOG, age=100)
    share()
    times = iter([0, 0, log_query.SEARCH_SECONDS + 1])
    overview = LogQuery(clock=lambda: next(times)).log_overview("app")
    assert (overview.files_covered, overview.files_not_reached) == (1, 1)
    assert "Not read: old.log" in overview.text


# --- searching -------------------------------------------------------------

def test_search_returns_whole_entries_with_line_numbers(share, logs):
    _write(logs / "app.log", LOG)
    share()
    result = LogQuery().search_logs("app", ["BAD HOST"])
    assert result.total_matches == 1 and not result.truncated
    match = result.matches[0]
    assert match.line == 2 and match.matching_lines == [4]
    assert match.text == "\n".join(LOG.splitlines()[1:4])


def test_all_terms_have_to_be_in_the_same_entry(share, logs):
    _write(logs / "app.log", LOG)
    share()
    query = LogQuery()
    assert query.search_logs("app", ["database", "valueerror"], "all").total_matches == 1
    assert query.search_logs("app", ["database", "started"], "all").total_matches == 0
    assert query.search_logs("app", ["database", "started"], "any").total_matches == 2


def test_terms_are_plain_text(share, logs):
    _write(logs / "app.log", LOG)
    share()
    query = LogQuery()
    assert query.search_logs("app", ["data.*"]).total_matches == 0
    with pytest.raises(QueryError):
        query.search_logs("app", [" "])


def test_context_counts_entries(share, logs):
    _write(logs / "app.log", LOG)
    share()
    match = LogQuery().search_logs("app", ["database"], context_before=1, context_after=1).matches[0]
    assert match.line == 1
    assert match.text == LOG.rstrip("\n")


def test_the_limit_keeps_the_most_recent_matches(share, logs):
    _write(logs / "old.log", "2026-01-01 10:00:00 ERROR oldest\n", age=100)
    _write(logs / "new.log", "".join(
        f"2026-01-02 10:00:0{number} ERROR number {number}\n2026-01-02 10:00:0{number} INFO between\n"
        for number in range(5)))
    share()
    result = LogQuery().search_logs("app", ["error"], limit=2)
    assert [match.text[-8:] for match in result.matches] == ["number 3", "number 4"]
    assert result.total_matches == 6
    assert result.truncated


def test_the_text_is_bounded(share, logs):
    _write(logs / "app.log", "2026-01-01 10:00:00 ERROR " + "x" * 5000 + "\n")
    share()
    result = LogQuery().search_logs("app", ["error"], max_chars=log_query.MIN_CHARS)
    assert result.truncated
    assert 0 < len(result.matches[0].text) <= log_query.MIN_CHARS


def test_utf16_does_not_stop_a_search(share, logs):
    (logs / "wide.log").write_bytes("ERROR wide\n".encode("utf-16"))
    _write(logs / "app.log", LOG)
    share()
    result = LogQuery().search_logs("app", ["error"])
    assert result.files_searched + result.total_skipped == 2
    assert any(match.path.endswith("app.log") for match in result.matches)


def test_a_search_ends_after_the_file_it_is_in_when_time_runs_out(share, logs):
    _write(logs / "a.log", LOG)
    _write(logs / "b.log", LOG, age=100)
    share()
    times = iter([0, 0, log_query.SEARCH_SECONDS + 1])
    result = LogQuery(clock=lambda: next(times)).search_logs("app", ["error"])
    assert result.files_searched == 1
    assert result.files_not_reached == 1


def test_a_cancelled_search_releases_the_lock(share, logs):
    _write(logs / "app.log", LOG)
    share()
    query = LogQuery()

    def cancel():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        query.search_logs("app", ["error"], check_cancelled=cancel)
    assert query.search_logs("app", ["error"]).total_matches == 1
