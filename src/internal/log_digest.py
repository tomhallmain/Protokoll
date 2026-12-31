"""
Condensing logs to their problems, within a character budget.

A digest names the period and the number of entries per level, lists errors and
warnings grouped by what they have in common, across all logs given, and ends with
the last entries of each. All numbers are counted here, so a reader, a language
model included, need not count.

Recognized are logs whose entries begin with a timestamp or a level, and Rails
development logs, which have neither. In other text, lines mentioning an error are
picked out. Pure: text in, text out, in English whatever the locale.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property
from itertools import groupby
from typing import Dict, List, Optional, Tuple

from .log_entries import ANSI_ESCAPE_PATTERN, ENTRY_START_TIMESTAMP_PATTERN

#: Level given to an entry that has none but mentions an error.
POSSIBLE_ERROR = "POSSIBLE ERROR"

#: Levels a digest lists, by weight.
PROBLEM_LEVELS = {"CRITICAL": 4, "FATAL": 4, "ERROR": 3, POSSIBLE_ERROR: 2, "WARNING": 1}

# Upper case anywhere in the head of a line, or lower case where the notation marks
# it as a level: "[error]", "level=error", "error: ...".
_LEVEL = re.compile(
    r"^(?!\s).{0,120}?(?:\b(CRITICAL|FATAL|ERROR|WARNING|WARN|INFO|DEBUG|TRACE)\b"
    r"|(?:\[|\blevel=\"?)(critical|fatal|error|warning|warn|info|debug|trace)\b)"
    r"|^(critical|fatal|error|warning)(?=:)", re.DOTALL)
_TIMESTAMP = re.compile(r"\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?: ?[+-]\d{2}:?\d{2}\b|Z\b)?")
_MENTIONS_ERROR = re.compile(r"(?:error|exception)\b", re.IGNORECASE)

# "F, [2026-01-01T00:00:00.000000 #123] FATAL -- : [request id] message"
_RAILS_PREFIX = re.compile(r"^[A-Z], \[\S+ #(\d+)\]\s+[A-Z]+ -- [^:]*: ?((?:\[[^\]\s]+\] ?)*)(.*)$")
_RAILS_STARTED = re.compile(r"^Started [A-Z]+ \"[^\"]*\" for \S+ at ")
_RAILS_FAILED = re.compile(r"^Completed 5\d\d ")
_RAILS_EXCEPTION = re.compile(
    r"^(?=[\w:]*(?:Error|Exception|::))[A-Z]\w*(?:::[A-Z]\w*)* \((?!\d+(?:\.\d+)?ms)")

# What entries of one group may differ in, replaced in this order.
_VARIABLE_PARTS = (
    (_TIMESTAMP, "<time>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE), "<id>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE), "<hex>"),
    (re.compile(r"\b(?=[a-f]*\d)[0-9a-f]{8,}\b", re.IGNORECASE), "<hex>"),
    (re.compile(r"\d+"), "<n>"),
)

# Example lengths, longest first; 0 stands for the first line only.
_EXAMPLE_LIMITS = (4000, 1500, 600, 200, 0)
# Examples of at least this length come with the entries logged before them.
_CONTEXT_MIN_LIMIT = 600
_CONTEXT_ENTRIES = 3
# Share of the budget for the last entries, when not everything fits, and the
# least worth giving one log.
_TAIL_SHARE = 0.25
_MIN_TAIL_CHARS = 400
# Share of the budget for the list of logs.
_FILE_LIST_SHARE = 0.15
# Last entries are held up to this multiple of the budget, as runs of similar ones
# are condensed.
_KEEP_FACTOR = 4
# Names listed for one group, and of logs that were not read.
_MAX_NAMES = 5


@dataclass
class LogEntry:
    """One entry; *line* is the 1-based number of its first line in the text."""
    line: int
    level: str
    time: str
    lines: List[str]

    @property
    def text(self) -> str:
        return "\n".join(self.lines).rstrip()

    @cached_property
    def key(self) -> str:
        """The text without what similar entries may differ in."""
        text = self.text
        for pattern, replacement in _VARIABLE_PARTS:
            text = pattern.sub(replacement, text)
        return text


@dataclass
class ProblemGroup:
    """Entries that differ only in times, numbers and ids."""
    level: str
    #: Line of the first entry found, in the text read of its log.
    line: int
    #: Number of entries per log.
    files: Dict[str, int] = field(default_factory=dict)
    first_time: str = ""
    last_time: str = ""
    #: The latest entry in full, and the first lines of those logged before it.
    example: str = ""
    before: List[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return sum(self.files.values())


@dataclass
class LogDigest:
    text: str
    entry_count: int
    level_counts: Dict[str, int]
    groups: List[ProblemGroup]
    #: Groups the budget left no room for.
    omitted_groups: int = 0
    #: Whether *text* holds everything rather than examples and the last entries.
    complete: bool = False


@dataclass
class _LogSummary:
    name: str
    is_tail: bool
    entry_count: int
    level_counts: Dict[str, int]
    first_time: str
    last_time: str
    #: The last entries, or all of them if holds_all.
    entries: List[LogEntry]
    holds_all: bool

    def describe(self) -> str:
        period = f"{self.first_time} to {self.last_time}, " if self.first_time else ""
        end_only = ", only the end of the file" if self.is_tail else ""
        return f"{period}{self.entry_count} entries{_levels_text(self.level_counts)}{end_only}"


# ----------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------

def _level_of(line: str) -> str:
    match = _LEVEL.match(line)
    if not match:
        return ""
    level = next(group for group in match.groups() if group).upper()
    return "WARNING" if level == "WARN" else level


def _time_of(line: str) -> str:
    match = _TIMESTAMP.search(line[:200])
    return match.group(0) if match else ""


def _only_blank_after_first(entry: LogEntry) -> bool:
    return not any(line.strip() for line in entry.lines[1:])


def parse_entries(content: str) -> List[LogEntry]:
    """Split *content* into entries with their level and time, ANSI codes removed."""
    lines = [line.rstrip("\r") for line in ANSI_ESCAPE_PATTERN.sub("", content).split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    rails_development = any(_RAILS_STARTED.match(line) for line in lines)

    entries: List[LogEntry] = []
    time = ""
    recognized = False
    for number, line in enumerate(lines, 1):
        level = _level_of(line)
        starts = bool(level or ENTRY_START_TIMESTAMP_PATTERN.match(line))
        if starts:
            time = _time_of(line) or time
        elif rails_development:
            if _RAILS_STARTED.match(line):
                starts, time = True, _time_of(line)
            elif _RAILS_FAILED.match(line):
                starts, level = True, "ERROR"
            elif _RAILS_EXCEPTION.match(line):
                # Rails logs the failed request and its exception one after the
                # other; they are one problem.
                previous = entries[-1] if entries else None
                if not (previous and _RAILS_FAILED.match(previous.lines[0])
                        and _only_blank_after_first(previous)):
                    starts, level = True, "ERROR"
        if starts or not entries:
            entries.append(LogEntry(number, level, time, [line]))
            recognized = recognized or starts
        else:
            entries[-1].lines.append(line)

    if not recognized:
        entries = [LogEntry(number, "", _time_of(line), [line])
                   for number, line in enumerate(lines, 1) if line.strip()]
    entries = _join_rails_exceptions(entries)
    for entry in entries:
        if not entry.level and any(_MENTIONS_ERROR.search(line) for line in entry.lines):
            entry.level = POSSIBLE_ERROR
    return entries


def _join_rails_exceptions(entries: List[LogEntry]) -> List[LogEntry]:
    """Join an exception that was logged with one FATAL call per line."""
    joined: List[LogEntry] = []
    open_key: Optional[Tuple[str, str]] = None
    has_exception = False
    for entry in entries:
        match = _RAILS_PREFIX.match(entry.lines[0]) if entry.level == "FATAL" else None
        if not match:
            open_key = None
            joined.append(entry)
            continue
        key, message = (match.group(1), match.group(2)), match.group(3)
        is_exception = bool(_RAILS_EXCEPTION.match(message))
        if key == open_key and not (is_exception and has_exception):
            joined[-1].lines.extend([message, *entry.lines[1:]])
            has_exception = has_exception or is_exception
        else:
            joined.append(entry)
            open_key, has_exception = key, is_exception
    return joined


# ----------------------------------------------------------------------
# Grouping
# ----------------------------------------------------------------------

def _collect_problems(entries: List[LogEntry], name: str,
                      groups: Dict[Tuple[str, str], ProblemGroup]) -> None:
    """Add the errors and warnings of the log called *name* to *groups*."""
    latest: Dict[Tuple[str, str], int] = {}
    for index, entry in enumerate(entries):
        if entry.level not in PROBLEM_LEVELS:
            continue
        key = (entry.level, entry.key)
        group = groups.get(key)
        if group is None:
            group = groups[key] = ProblemGroup(entry.level, entry.line)
        if (entry.time >= group.last_time) if entry.time else (not group.example or key in latest):
            latest[key] = index
        group.files[name] = group.files.get(name, 0) + 1
        if entry.time:
            # Timestamps are written year first, so they sort as text.
            group.first_time = min(group.first_time or entry.time, entry.time)
            group.last_time = max(group.last_time, entry.time)
    for key, index in latest.items():
        groups[key].example = entries[index].text
        groups[key].before = [shorten_middle(entry.lines[0], 200)
                              for entry in entries[max(0, index - _CONTEXT_ENTRIES):index]]


def _by_importance(groups: Dict[Tuple[str, str], ProblemGroup]) -> List[ProblemGroup]:
    return sorted(groups.values(), key=lambda g: (-PROBLEM_LEVELS[g.level], -g.count))


def group_problems(entries: List[LogEntry]) -> List[ProblemGroup]:
    """Errors and warnings by kind: the most severe first, then the most frequent."""
    groups: Dict[Tuple[str, str], ProblemGroup] = {}
    _collect_problems(entries, "", groups)
    return _by_importance(groups)


# ----------------------------------------------------------------------
# Rendering
# ----------------------------------------------------------------------

def shorten_middle(text: str, limit: int) -> str:
    """*text* in at most *limit* characters. The start names the problem and the
    end of a traceback its cause, so the middle goes."""
    if len(text) <= limit:
        return text
    marker = "\n[... {0} characters left out ...]\n"
    room = limit - len(marker.format(len(text)))
    if room < 20:
        return text[:max(0, limit)]
    head = room // 2
    return text[:head] + marker.format(len(text) - room) + text[len(text) - (room - head):]


def _levels_text(counts: Dict[str, int]) -> str:
    levels = ", ".join(f"{level}: {count}" for level, count in Counter(counts).most_common())
    return f" ({levels})" if levels else ""


def _names_text(names: List[str]) -> str:
    more = len(names) - _MAX_NAMES
    return ", ".join(names[:_MAX_NAMES]) + (f" and {more} more" if more > 0 else "")


def _render_group(number: int, group: ProblemGroup, example_limit: int, name_files: bool) -> str:
    title = f"#{number} {group.level}, {group.count}x"
    if group.first_time and group.first_time != group.last_time:
        title += f", first {group.first_time}, last {group.last_time}"
    elif group.first_time:
        title += f", at {group.first_time}"
    if name_files:
        counts = sorted(group.files.items(), key=lambda item: -item[1])
        title += ", in " + _names_text([f"{name} ({count}x)" for name, count in counts])
    if not example_limit:
        return f"{title}: {shorten_middle(group.example.split(chr(10), 1)[0], 200)}\n"
    before = ""
    if group.before and example_limit >= _CONTEXT_MIN_LIMIT:
        before = "Logged before it:\n" + "\n".join(group.before) + "\nThe entry:\n"
    return f"{title}\n{before}{shorten_middle(group.example, example_limit)}\n\n"


def _render_groups(groups: List[ProblemGroup], room: int, name_files: bool,
                   limits=_EXAMPLE_LIMITS) -> Tuple[str, int]:
    """The groups in at most *room* characters, and how many were left out. What
    room is left after naming every group goes to the examples of the first ones."""
    if not groups:
        return "", 0
    blocks: List[str] = []
    for position, limit in enumerate(limits):
        blocks, spare = [], room
        for number, group in enumerate(groups, 1):
            blocks.append(_render_group(number, group, limit, name_files))
            spare -= len(blocks[-1])
            if spare < 0:
                break  # A large log can have many thousands of groups.
        if spare < 0:
            continue
        for index, group in enumerate(groups):
            for longer in limits[:position]:
                block = _render_group(index + 1, group, longer, name_files)
                if len(block) - len(blocks[index]) <= spare:
                    spare -= len(block) - len(blocks[index])
                    blocks[index] = block
                    break
        return "".join(blocks), 0

    note = "{0} more groups were left out for lack of space.\n"
    room -= len(note) + 10
    kept = []
    for block in blocks:
        if len(block) > room:
            break
        kept.append(block)
        room -= len(block)
    omitted = len(groups) - len(kept)
    return "".join(kept) + note.format(omitted), omitted


def _render_tail(entries: List[LogEntry], room: int) -> str:
    """As many of the last entries as fit into *room*, at least part of the last.
    Of a run of similar ones, the last stands for all."""
    kept: List[str] = []
    for _key, run in groupby(reversed(entries), key=lambda entry: entry.key):
        similar = [entry.text for entry in run]
        if len(similar) > 2:
            similar = [similar[0], f"[{len(similar) - 1} similar entries left out here]"]
        for text in similar:
            if len(text) + 1 > room:
                if not kept:
                    kept.append(shorten_middle(text, max(0, room - 1)))
                return "\n".join(reversed(kept))
            kept.append(text)
            room -= len(text) + 1
    return "\n".join(reversed(kept))


class DigestBuilder:
    """Takes in logs one at a time, so that only one is held whole, and condenses
    them together. Add the most recent first: it gets room before the others."""

    def __init__(self, max_chars: int):
        self.max_chars = max_chars
        self._logs: List[_LogSummary] = []
        self._groups: Dict[Tuple[str, str], ProblemGroup] = {}
        self._names: Counter = Counter()
        self._unread: List[str] = []

    def add(self, name: str, content: str, is_tail: bool = False) -> None:
        """Take in *content*, the log called *name*; *is_tail* says that it is only
        the end of the file."""
        self._names[name] += 1
        if self._names[name] > 1:
            name = f"{name} ({self._names[name]})"
        entries = parse_entries(content)
        _collect_problems(entries, name, self._groups)

        room = self.max_chars * _KEEP_FACTOR
        start = len(entries)
        while start > 0 and room > 0:
            start -= 1
            room -= sum(map(len, entries[start].lines))
        times = [entry.time for entry in entries if entry.time]
        self._logs.append(_LogSummary(
            name, is_tail, len(entries), dict(Counter(entry.level or "no level" for entry in entries)),
            times[0] if times else "", times[-1] if times else "", entries[start:], start == 0))

    def add_unread(self, name: str) -> None:
        """Name a log whose contents are missing from the digest."""
        self._unread.append(name)

    def build(self, max_chars: Optional[int] = None) -> LogDigest:
        """The digest in at most *max_chars* characters, by default and at most
        those given at the start. Logs that fit are included whole."""
        max_chars = self.max_chars if max_chars is None else min(max_chars, self.max_chars)
        several = len(self._logs) > 1
        groups = _by_importance(self._groups)
        counts: Counter = Counter()
        for log in self._logs:
            counts.update(log.level_counts)
        digest = LogDigest("", sum(log.entry_count for log in self._logs), dict(counts), groups)

        header = self._header(digest, int(max_chars * _FILE_LIST_SHARE))
        groups_title = "== Errors and warnings, similar ones grouped ==\n"

        if all(log.holds_all for log in self._logs):
            overview, omitted = _render_groups(groups, max_chars, several, limits=(0,))
            text = header + (groups_title + overview + "\n" if groups else "") + "\n\n".join(
                f"== Whole log{': ' + log.name if several else ''} ==\n"
                + "\n".join(entry.text for entry in log.entries) for log in self._logs)
            if not omitted and len(text) <= max_chars:
                digest.text, digest.complete = text, True
                return digest

        room = max_chars - len(header) - (len(groups_title) + 1 if groups else 0)
        tails = self._tails(int(room * _TAIL_SHARE) if groups else room)
        rendered, digest.omitted_groups = _render_groups(groups, room - len(tails), several)
        digest.text = (header + (groups_title + rendered + "\n" if groups else "") + tails)[:max(0, max_chars)]
        return digest

    def _header(self, digest: LogDigest, list_room: int) -> str:
        lines = []
        if len(self._logs) == 1:
            log = self._logs[0]
            lines.append(f"Log: {log.name}")
            if log.is_tail:
                lines.append("Only the end of the file was read; everything below refers to that part.")
            if log.first_time:
                lines.append(f"Period: {log.first_time} to {log.last_time}")
        else:
            lines.append(f"Logs: {len(self._logs)}")
            for index, log in enumerate(self._logs):
                line = f"- {log.name}: {log.describe()}"
                list_room -= len(line) + 1
                if list_room < 0:
                    lines.append(f"- and {len(self._logs) - index} more, included in all counts")
                    break
                lines.append(line)
        if self._unread:
            lines.append(f"Not read: {_names_text(self._unread)}")
        lines.append(f"Entries: {digest.entry_count}{_levels_text(digest.level_counts)}")
        lines.append(f"Kinds of errors and warnings: {len(digest.groups)}")
        return "\n".join(lines) + "\n\n"

    def _tails(self, room: int) -> str:
        """The last entries of each log, in at most *room* characters."""
        shown = self._logs[:max(1, room // _MIN_TAIL_CHARS)]
        parts = []
        for index, log in enumerate(shown):
            title = f"== Last entries{' of ' + log.name if len(self._logs) > 1 else ''} ==\n"
            share = room // (len(shown) - index)
            part = title + _render_tail(log.entries, share - len(title) - 2)
            parts.append(part)
            room -= len(part) + 2
        return "\n\n".join(parts)


def build_digest(content: str, name: str, max_chars: int, is_tail: bool = False) -> LogDigest:
    """Condense *content*, the log called *name*, into at most *max_chars* characters."""
    builder = DigestBuilder(max_chars)
    builder.add(name, content, is_tail)
    return builder.build()
