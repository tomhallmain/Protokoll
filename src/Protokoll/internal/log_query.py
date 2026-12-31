"""
Read-only access to the logs of the trackers shared with the MCP server.

Every call checks the current access settings, so one that has been withdrawn holds
from the next call on. Results hold log text with credentials masked and ANSI codes
removed. Messages are in English: a program reads them. No SDK and no Qt.
"""

import os
import re
import threading
import time
import zipfile
from bisect import bisect_right
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from ..utils.app_info_cache import CacheUnavailable
from ..utils.config_manager import ConfigManager
from ..utils.encryptor import clear_key_store_cache
from ..utils.file_handler import FileHandler
from ..utils.globals import AppInfo
from .log_digest import DigestBuilder, shorten_middle
from .log_entries import ANSI_ESCAPE_PATTERN, group_matches, split_into_entries
from .secret_redaction import redact
from .tracker import MCP_ACCESS_ALL, MCP_ACCESS_NONE, Tracker

DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 500
DEFAULT_MAX_CHARS = 20_000
MAX_CHARS = 100_000
MIN_CHARS = 1_000
MAX_CONTEXT_ENTRIES = 20
MAX_TERMS = 20
#: Going through a tracker's files ends after the one it is at once this has passed.
SEARCH_SECONDS = 60.0

#: How much of each file's end an overview covers. Condensing holds every entry in memory and
#: cannot be cancelled part way.
OVERVIEW_BYTES = 10 * 1024 * 1024

MATCH_ANY = "any"
MATCH_ALL = "all"

#: File types handed out. The app lists further ones, such as .json and .yaml, which
#: can be configuration files with credentials.
SHARED_EXTENSIONS = {".log", ".txt", ".out", ".err", ".trace", ".dump"}
_CONTAINER_EXTENSIONS = {".gz", ".bz2", ".enc"}

# Another process can be writing the cache at the moment it is read.
_LOAD_ATTEMPTS = 3
_LOAD_RETRY_SECONDS = 0.2

_NOT_SHARED = "encrypted, and its tracker does not share decrypted logs"
_NOT_DECRYPTED = "encrypted, and it cannot be decrypted with the keys at hand"


class QueryError(Exception):
    """A request that cannot be served; the message is meant for the client."""


class _LogUnreadable(QueryError):
    def __init__(self, reason: str):
        super().__init__(f"The log cannot be read: {reason}.")
        self.reason = reason


@dataclass
class TrackerInfo:
    name: str
    description: str
    encrypted_logs_readable: bool


@dataclass
class LogFileInfo:
    path: str
    size: int
    modified: str
    compressed: bool
    encrypted: bool
    readable: bool
    warnings: List[str]


@dataclass
class LogFileList:
    files: List[LogFileInfo]
    total: int


@dataclass
class LogText:
    path: str
    text: str
    #: Where *text* starts in the file, to read on from; None where a file cannot be
    #: read from an offset.
    start_offset: Optional[int]
    has_earlier: bool
    masked_credentials: int


@dataclass
class SkippedFile:
    path: str
    reason: str


@dataclass
class LogOverview:
    #: None for an overview of all of a tracker's files.
    path: Optional[str]
    text: str
    entry_count: int
    level_counts: Dict[str, int]
    problem_kinds: int
    #: Kinds *text* had no room for.
    omitted_kinds: int
    #: Whether a file was too large to cover from its start.
    only_end_of_file: bool
    masked_credentials: int
    files_covered: int
    files_not_reached: int = 0
    skipped: List[SkippedFile] = field(default_factory=list)
    total_skipped: int = 0


@dataclass
class SearchMatch:
    path: str
    #: Line number of the first line of *text*, which can span several entries.
    line: int
    matching_lines: List[int]
    text: str


@dataclass
class SearchResult:
    matches: List[SearchMatch] = field(default_factory=list)
    total_matches: int = 0
    truncated: bool = False
    files_searched: int = 0
    files_not_reached: int = 0
    skipped: List[SkippedFile] = field(default_factory=list)
    total_skipped: int = 0
    masked_credentials: int = 0


def _bounded(value: int, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def _has_shared_type(path: str) -> bool:
    """Whether a file of this name may be handed out. "app.log.gz" goes by its inner
    name; a zip archive's contents are checked when it is read."""
    name = Path(path)
    suffix = name.suffix.lower()
    if suffix == ".zip":
        return True
    while suffix in _CONTAINER_EXTENSIONS:
        name = name.with_suffix("")
        suffix = name.suffix.lower()
        if suffix not in FileHandler.LOG_EXTENSIONS and suffix not in _CONTAINER_EXTENSIONS:
            # "app.2026-01-01.gz" has no type to go by and counts as a log;
            # "config.json.1.gz" has one further in.
            known = {part.lower() for part in name.suffixes} & set(FileHandler.LOG_EXTENSIONS)
            return known <= SHARED_EXTENSIONS
    return suffix in SHARED_EXTENSIONS


def _is_below(path: str, directories: Sequence[str]) -> bool:
    """Whether *path* lies in one of *directories*; all of them resolved."""
    path = os.path.normcase(path)
    for directory in directories:
        directory = os.path.normcase(directory)
        try:
            if os.path.commonpath([path, directory]) == directory:
                return True
        except ValueError:
            pass  # On another drive.
    return False


def _distinct_names(paths: Sequence[str]) -> List[str]:
    """The files' names, or the whole path where several share one."""
    counts = Counter(map(os.path.basename, paths))
    return [os.path.basename(path) if counts[os.path.basename(path)] == 1 else path for path in paths]


def _same_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


class LogQuery:
    """Answers one request at a time. Raises CacheUnavailable on creation if the
    app's state cannot be read."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._config = ConfigManager(read_only=True)
        self._handler = FileHandler()
        self._lock = threading.Lock()
        self._clock = clock

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    def list_trackers(self, check_cancelled: Callable[[], None] = lambda: None) -> List[TrackerInfo]:
        with self._request(check_cancelled):
            trackers = filter(None, map(self._shared_tracker, self._config.list_tracker_names()))
            return [TrackerInfo(tracker.name, tracker.description, tracker.mcp_access == MCP_ACCESS_ALL)
                    for tracker in sorted(trackers, key=lambda tracker: tracker.name.lower())]

    def list_log_files(self, tracker: str, limit: int = DEFAULT_LIST_LIMIT,
                       check_cancelled: Callable[[], None] = lambda: None) -> LogFileList:
        with self._request(check_cancelled):
            shared = self._tracker(tracker)
            files = self._files(shared)
            return LogFileList(
                [LogFileInfo(
                    path=info["path"], size=info["size"],
                    modified=datetime.fromtimestamp(info["last_modified"]).astimezone().isoformat(timespec="seconds"),
                    compressed=info["is_compressed"], encrypted=info["is_encrypted"],
                    readable=self._may_read(shared, info), warnings=list(info["warnings"]))
                 for info in files[:_bounded(limit, 1, MAX_LIST_LIMIT)]],
                len(files))

    def read_log(self, tracker: str, path: str, before_offset: Optional[int] = None,
                 max_chars: int = DEFAULT_MAX_CHARS,
                 check_cancelled: Callable[[], None] = lambda: None) -> LogText:
        """The end of a log, or the part before *before_offset*, a start_offset
        returned earlier."""
        max_chars = _bounded(max_chars, MIN_CHARS, MAX_CHARS)
        with self._request(check_cancelled):
            shared = self._tracker(tracker)
            file_info = self._file(shared, path)
            if before_offset is None:
                content, start_offset, has_earlier = self._read_end(shared, file_info, max_chars)
            else:
                self._require_readable(shared, file_info)
                if file_info["is_compressed"] or file_info["is_encrypted"]:
                    raise QueryError("Only the end of a compressed or encrypted log can be read. "
                                     "Use search_logs to find earlier entries.")
                if not 0 < before_offset <= file_info["size"]:
                    raise QueryError("before_offset is outside the file. Use the start_offset of an earlier "
                                     "result; without has_earlier there is nothing before it.")
                content, start_offset, has_earlier = self._within(max_chars, file_info, self._handler.read_range_safe(
                    file_info["path"], before_offset, max_chars))
            text, masked = redact(ANSI_ESCAPE_PATTERN.sub("", content))
            return LogText(file_info["path"], text, start_offset, has_earlier, masked)

    def log_overview(self, tracker: str, path: Optional[str] = None, max_chars: int = DEFAULT_MAX_CHARS,
                     check_cancelled: Callable[[], None] = lambda: None) -> LogOverview:
        """Counts per level, errors and warnings grouped, and the last entries, of one
        log or of all of the tracker's together."""
        max_chars = _bounded(max_chars, MIN_CHARS, MAX_CHARS)
        with self._request(check_cancelled):
            deadline = self._clock() + SEARCH_SECONDS
            shared = self._tracker(tracker)
            files = [self._file(shared, path)] if path is not None else self._files(shared)
            names = _distinct_names([file_info["path"] for file_info in files])
            builder = DigestBuilder(max_chars)
            covered = masked = not_reached = 0
            only_end = False
            skipped = []
            for index, file_info in enumerate(files):
                check_cancelled()
                if self._clock() > deadline:
                    not_reached = len(files) - index
                    for name in names[index:]:
                        builder.add_unread(name)
                    break
                try:
                    content, _start_offset, has_earlier = self._read_end(shared, file_info, OVERVIEW_BYTES)
                except _LogUnreadable as e:
                    if path is not None:
                        raise
                    skipped.append(SkippedFile(file_info["path"], e.reason))
                    builder.add_unread(names[index])
                    continue
                check_cancelled()
                # Before condensing, which can cut a credential off from what identifies it.
                content, count = redact(ANSI_ESCAPE_PATTERN.sub("", content))
                check_cancelled()
                builder.add(names[index], content, has_earlier)
                covered += 1
                masked += count
                only_end = only_end or has_earlier
            digest = builder.build()
            return LogOverview(
                files[0]["path"] if path is not None else None, digest.text, digest.entry_count,
                digest.level_counts, len(digest.groups), digest.omitted_groups, only_end, masked, covered,
                not_reached, skipped[:DEFAULT_LIST_LIMIT], len(skipped))

    def search_logs(self, tracker: str, terms: Sequence[str], match: str = MATCH_ANY,
                    path: Optional[str] = None, context_before: int = 0, context_after: int = 0,
                    limit: int = DEFAULT_LIST_LIMIT, max_chars: int = DEFAULT_MAX_CHARS,
                    check_cancelled: Callable[[], None] = lambda: None) -> SearchResult:
        """Entries containing any or all of *terms*, whatever their case. Beyond the
        limits, the most recent ones are returned and the others only counted."""
        terms = [term for term in terms if term.strip()][:MAX_TERMS]
        if not terms:
            raise QueryError("Give at least one search term.")
        if match not in (MATCH_ANY, MATCH_ALL):
            raise QueryError("match must be \"any\" or \"all\".")
        context = (_bounded(context_before, 0, MAX_CONTEXT_ENTRIES), _bounded(context_after, 0, MAX_CONTEXT_ENTRIES))
        entries_left = _bounded(limit, 1, MAX_LIST_LIMIT)
        chars_left = _bounded(max_chars, MIN_CHARS, MAX_CHARS)

        with self._request(check_cancelled):
            deadline = self._clock() + SEARCH_SECONDS
            shared = self._tracker(tracker)
            files = [self._file(shared, path)] if path is not None else self._files(shared)
            result = SearchResult()
            for index, file_info in enumerate(files):
                check_cancelled()
                if self._clock() > deadline:
                    result.files_not_reached = len(files) - index
                    break
                file_path = file_info["path"]
                reason = self._refusal(shared, file_info)
                if not reason:
                    success, content, info = self._handler.read_file_safe(
                        file_path, key_candidates=shared.log_key_candidates(file_path))
                    reason = "" if success else self._failure(file_info, info)
                if reason:
                    result.total_skipped += 1
                    if len(result.skipped) < DEFAULT_LIST_LIMIT:
                        result.skipped.append(SkippedFile(file_path, reason))
                    continue
                result.files_searched += 1

                lines = ANSI_ESCAPE_PATTERN.sub("", content).replace("\r\n", "\n").split("\n")
                if not lines[-1]:
                    lines.pop()  # What follows the last line break is not a line.
                found = _matching_entries(lines, terms, match)
                result.total_matches += len(found)
                kept = found[-entries_left:] if entries_left and chars_left else []
                result.truncated = result.truncated or len(kept) < len(found)
                entries_left -= len(kept)

                in_file = []
                blocks = group_matches(lines, {line for entry in kept for line in entry}, True, *context)
                for block in reversed(blocks):
                    rows = [row for entry in block for row in entry]
                    text, masked = redact("\n".join(text for _number, text, _is_match in rows))
                    if len(text) > chars_left:
                        result.truncated = True
                        if result.matches or in_file:
                            chars_left = 0
                            break
                        text = shorten_middle(text, chars_left)
                    chars_left -= len(text)
                    result.masked_credentials += masked
                    in_file.append(SearchMatch(
                        file_path, rows[0][0], [number for number, _text, is_match in rows if is_match], text))
                result.matches.extend(reversed(in_file))
            return result

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    def _require_readable(self, tracker: Tracker, file_info: Dict[str, Any]) -> None:
        reason = self._refusal(tracker, file_info)
        if reason:
            raise _LogUnreadable(reason)

    def _read_end(self, tracker: Tracker, file_info: Dict[str, Any],
                  max_size: int) -> Tuple[str, Optional[int], bool]:
        """The end of a log, as _within() returns it."""
        self._require_readable(tracker, file_info)
        path = file_info["path"]
        if file_info["is_compressed"]:
            # Bounded by the unpacked size, which reading only the tail is not.
            outcome = self._handler.read_file_safe(path)
        else:
            outcome = self._handler.read_tail_safe(path, max_size, key_candidates=tracker.log_key_candidates(path))
        return self._within(max_size, file_info, outcome)

    def _within(self, max_chars: int, file_info: Dict[str, Any],
                outcome: Tuple[bool, str, Dict[str, Any]]) -> Tuple[str, Optional[int], bool]:
        """What FileHandler read, cut to its last *max_chars*, the offset it starts at
        if known, and whether the file has content before it."""
        success, content, info = outcome
        if not success:
            raise _LogUnreadable(self._failure(file_info, info))
        start_offset = info.get("start_offset")
        has_earlier = bool(start_offset) or bool(info.get("is_tail"))
        if len(content) > max_chars:
            content = content[-max_chars:]
            content = content[content.find("\n") + 1:] or content
            start_offset, has_earlier = None, True
        return content, start_offset, has_earlier

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------

    @contextmanager
    def _request(self, check_cancelled: Callable[[], None]) -> Iterator[None]:
        """Wait for the running request, then bring the access settings up to date."""
        while not self._lock.acquire(timeout=0.5):
            check_cancelled()
        try:
            self._refresh()
            yield
        finally:
            self._lock.release()

    def _refresh(self) -> None:
        for attempt in range(_LOAD_ATTEMPTS):
            if attempt:
                time.sleep(_LOAD_RETRY_SECONDS)
                # The app can have replaced its keys since they were read.
                clear_key_store_cache(AppInfo.SERVICE_NAME, AppInfo.APP_IDENTIFIER)
            try:
                self._config.app_info_cache.load_if_changed()
                return
            except CacheUnavailable:
                continue
        raise QueryError("Protokoll's settings cannot be read at the moment. Try again shortly.")

    def _shared_tracker(self, name: str) -> Optional[Tracker]:
        metadata = self._config.get_tracker_metadata(name)
        if metadata is None:
            return None
        try:
            tracker = Tracker.from_metadata(metadata, self._config)
        except (KeyError, TypeError, ValueError):
            return None
        return None if tracker.mcp_access == MCP_ACCESS_NONE else tracker

    def _tracker(self, name: str) -> Tracker:
        tracker = self._shared_tracker(name)
        if tracker is None:
            # The same for a tracker that exists and is not shared.
            raise QueryError("There is no shared tracker of that name. Use list_trackers.")
        return tracker

    def _files(self, tracker: Tracker) -> List[Dict[str, Any]]:
        """The tracker's files that may be named, the most recent first. A link counts
        by what it points to."""
        directories = [os.path.realpath(directory) for directory in tracker.get_log_directories()]
        files = {}
        for info in tracker.get_log_files():
            target = os.path.realpath(info["path"])
            if (_has_shared_type(info["path"]) and _has_shared_type(target)
                    and _is_below(target, directories)):
                files.setdefault(os.path.normcase(target), info)
        return sorted(files.values(), key=lambda info: info["last_modified"], reverse=True)

    def _file(self, tracker: Tracker, path: str) -> Dict[str, Any]:
        wanted = _same_path(path)
        for info in self._files(tracker):
            if _same_path(info["path"]) == wanted:
                return info
        raise QueryError("The tracker has no such log file. Use a path from list_log_files.")

    @staticmethod
    def _may_read(tracker: Tracker, file_info: Dict[str, Any]) -> bool:
        return not file_info["is_encrypted"] or tracker.mcp_access == MCP_ACCESS_ALL

    def _refusal(self, tracker: Tracker, file_info: Dict[str, Any]) -> str:
        """Why the file's contents are not handed out; empty if they are."""
        if not self._may_read(tracker, file_info):
            return _NOT_SHARED
        if file_info["path"].lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(file_info["path"]) as archive:
                    # FileHandler reads the first member that counts as a log.
                    member = next((name for name in archive.namelist()
                                   if FileHandler.is_log_file(name) and not name.endswith("/")), "")
            except (OSError, zipfile.BadZipFile):
                return "not a readable zip archive"
            if Path(member).suffix.lower() not in SHARED_EXTENSIONS:
                return "the archive does not start with a log file"
        return ""

    @staticmethod
    def _failure(file_info: Dict[str, Any], read_info: Dict[str, Any]) -> str:
        """Why reading failed. FileHandler's message about a missing key names the
        identities it tried, so it is replaced."""
        if file_info["is_encrypted"] and file_info["size"] <= FileHandler.MAX_FILE_SIZE:
            return _NOT_DECRYPTED
        return str(read_info.get("error") or "unknown error").rstrip(".")


def _matching_entries(lines: List[str], terms: Sequence[str], match: str) -> List[List[int]]:
    """For each entry that matches, in order, the indices of its lines with a term."""
    pattern = re.compile("|".join(map(re.escape, terms)), re.IGNORECASE)
    hits = [index for index, line in enumerate(lines) if pattern.search(line)]
    if not hits:
        return []
    bounds: List[Tuple[int, int]] = split_into_entries(lines)
    starts = [start for start, _end in bounds]
    by_entry: Dict[int, List[int]] = {}
    for index in hits:
        by_entry.setdefault(bisect_right(starts, index) - 1, []).append(index)
    if match == MATCH_ANY:
        return list(by_entry.values())

    wanted = [term.lower() for term in terms]
    found = []
    for entry, indices in by_entry.items():
        text = "\n".join(lines[index] for index in indices).lower()
        if all(term in text for term in wanted):
            found.append(indices)
    return found
