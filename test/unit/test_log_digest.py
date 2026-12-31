"""Unit tests for src.Protokoll.internal.log_digest: levels, grouping, Rails logs, budget."""

import pytest

from src.Protokoll.internal.log_digest import (POSSIBLE_ERROR, DigestBuilder, build_digest, group_problems, parse_entries,
                                     shorten_middle)

pytestmark = pytest.mark.unit

UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _line(second, level, message):
    return f"2026-12-31 10:{second // 60:02d}:{second % 60:02d},000 - app - {level} - {message}"


def _levels(content):
    return [entry.level for entry in parse_entries(content)]


def test_own_format_with_ansi_codes_and_traceback():
    content = "\n".join([
        _line(1, "INFO", "started"),
        "\x1b[31m" + _line(2, "ERROR", "failed"),
        "Traceback (most recent call last):",
        "ValueError: bad\x1b[0m",
        _line(3, "CRITICAL", "giving up"),
    ])
    entries = parse_entries(content)
    assert [e.level for e in entries] == ["INFO", "ERROR", "CRITICAL"]
    assert entries[1].time == "2026-12-31 10:00:02,000"
    assert entries[1].line == 2
    assert entries[1].text.endswith("ValueError: bad")


def test_the_level_field_counts_not_a_level_in_the_message():
    assert _levels(_line(1, "INFO", "no ERROR found")) == ["INFO"]


def test_warn_counts_as_warning():
    assert _levels("WARN slow\nWARNING slower") == ["WARNING", "WARNING"]


def test_entries_differing_in_numbers_and_ids_form_one_group():
    content = "\n".join([
        _line(1, "ERROR", f"job 17 for {UUID_A} failed at 0x1f"),
        _line(2, "WARNING", "slow"),
        _line(3, "ERROR", f"job 4 for {UUID_B} failed at 0xff"),
    ])
    groups = group_problems(parse_entries(content))
    assert [(g.level, g.count) for g in groups] == [("ERROR", 2), ("WARNING", 1)]
    assert (groups[0].first_time, groups[0].last_time) == (
        "2026-12-31 10:00:01,000", "2026-12-31 10:00:03,000")
    assert groups[0].line == 1
    assert "job 4" in groups[0].example


def test_severity_comes_before_frequency():
    content = "\n".join(
        [_line(i, "WARNING", "slow") for i in range(5)]
        + [_line(6, "ERROR", "one"), _line(7, "CRITICAL", "two")])
    assert [g.level for g in group_problems(parse_entries(content))] == ["CRITICAL", "ERROR", "WARNING"]


def test_rails_exception_logged_line_by_line_is_one_entry():
    def fatal(second, request, message):
        return f"F, [2026-12-31T10:00:0{second}.000000 #42] FATAL -- : [{request}] {message}"

    lines = []
    for second, request in ((1, UUID_A), (2, UUID_B)):
        lines += [
            f"I, [2026-12-31T10:00:0{second}.000000 #42]  INFO -- : [{request}] Completed 500",
            fatal(second, request, ""),
            fatal(second, request, "NoMethodError (undefined method `x' for nil):"),
            fatal(second, request, ""),
            fatal(second, request, "app/models/user.rb:12:in `name'"),
        ]
    entries = parse_entries("\n".join(lines))
    assert [e.level for e in entries] == ["INFO", "FATAL", "INFO", "FATAL"]
    assert "NoMethodError" in entries[1].text and "user.rb:12" in entries[1].text
    assert [(g.level, g.count) for g in group_problems(entries)] == [("FATAL", 2)]


def test_rails_development_log_without_prefixes():
    content = "\n".join([
        'Started GET "/users/1" for 127.0.0.1 at 2026-12-31 10:00:00 +0100',
        "Processing by UsersController#show as HTML",
        "  User Load (0.3ms)  SELECT 1",
        "Completed 500 Internal Server Error in 12ms",
        "",
        "NoMethodError (undefined method `x' for nil):",
        "",
        "app/models/user.rb:12:in `name'",
        'Started GET "/" for 127.0.0.1 at 2026-12-31 10:00:05 +0100',
        "Completed 200 OK in 3ms",
    ])
    entries = parse_entries(content)
    assert [e.level for e in entries] == ["", "ERROR", ""]
    assert entries[1].time == "2026-12-31 10:00:00 +0100"
    assert "NoMethodError" in entries[1].text and "user.rb:12" in entries[1].text


def test_text_without_levels_picks_out_lines_mentioning_errors():
    assert _levels("all fine\nsome error here\nValueException: x\nterrors") == [
        "", POSSIBLE_ERROR, POSSIBLE_ERROR, ""]


def test_a_short_log_is_included_whole():
    content = _line(1, "INFO", "started") + "\n" + _line(2, "ERROR", "failed")
    digest = build_digest(content, "app.log", 5000)
    assert digest.complete
    assert content in digest.text
    assert digest.level_counts == {"INFO": 1, "ERROR": 1}
    assert "Log: app.log" in digest.text


def test_a_long_log_is_grouped_and_ends_with_its_last_entries():
    content = "\n".join(
        [_line(i, "ERROR", f"request {i} failed") for i in range(300)] + [_line(301, "INFO", "the end")])
    digest = build_digest(content, "app.log", 3000, is_tail=True)
    assert not digest.complete
    assert len(digest.text) <= 3000
    assert "ERROR, 300x" in digest.text
    assert digest.text.endswith("the end")
    assert "Only the end of the file was read" in digest.text


@pytest.mark.parametrize("budget", [0, 50, 400, 1000, 5000, 20000])
def test_the_budget_holds_and_omitted_groups_are_named(budget):
    words = ["".join(chr(97 + (i // 26 ** p) % 26) for p in range(3)) for i in range(200)]
    content = "\n".join(_line(i, "ERROR", f"{word} " + "x" * 300) for i, word in enumerate(words))
    digest = build_digest(content, "app.log", budget)
    assert len(digest.text) <= budget
    assert len(digest.groups) == 200
    if budget == 5000:
        assert digest.omitted_groups > 0
        assert f"{digest.omitted_groups} more groups were left out" in digest.text


@pytest.mark.parametrize("content", ["", "\n\n"])
def test_empty_content(content):
    digest = build_digest(content, "app.log", 1000)
    assert digest.entry_count == 0
    assert digest.groups == []


@pytest.mark.parametrize("limit", [0, 10, 60, 200, 999])
def test_shorten_middle_keeps_start_and_end(limit):
    text = "start" + "x" * 990 + "cause"
    shortened = shorten_middle(text, limit)
    assert len(shortened) <= limit
    if limit >= 200:
        assert shortened.startswith("start") and shortened.endswith("cause")


def test_runs_of_similar_last_entries_are_condensed():
    content = "\n".join(
        [_line(0, "INFO", "before the run")] + [_line(i, "INFO", f"tick {i}") for i in range(1, 40)])
    digest = build_digest(content, "app.log", 1000)
    assert "before the run" in digest.text
    assert "[38 similar entries left out here]" in digest.text
    assert digest.text.endswith("tick 39")


def test_entries_logged_before_an_error_come_with_it():
    content = "\n".join(
        [_line(i, "INFO", "x" * 100 + chr(97 + i % 26)) for i in range(60)]
        + [_line(60, "INFO", "cache cleared"), _line(61, "ERROR", "lookup failed")]
        + [_line(i, "INFO", "y" * 100 + chr(97 + i % 26)) for i in range(62, 120)])
    digest = build_digest(content, "app.log", 3000)
    assert "cache cleared" in digest.text


# --- several logs ----------------------------------------------------------

def test_errors_are_grouped_across_logs():
    builder = DigestBuilder(5000)
    builder.add("new.log", _line(30, "ERROR", "request 7 failed"))
    builder.add("old.log", _line(10, "ERROR", "request 1 failed") + "\n" + _line(20, "ERROR", "request 2 failed"))
    digest = builder.build()
    [group] = digest.groups
    assert group.count == 3
    assert group.files == {"new.log": 1, "old.log": 2}
    assert (group.first_time, group.last_time) == ("2026-12-31 10:00:10,000", "2026-12-31 10:00:30,000")
    assert "request 7" in group.example
    assert "in old.log (2x), new.log (1x)" in digest.text
    assert digest.level_counts == {"ERROR": 3}


def test_logs_of_the_same_name_stay_apart():
    builder = DigestBuilder(5000)
    builder.add("app.log", "ERROR one")
    builder.add("app.log", "ERROR one")
    assert builder.build().groups[0].files == {"app.log": 1, "app.log (2)": 1}


@pytest.mark.parametrize("budget", [100, 1000, 5000, 30000])
def test_the_budget_holds_for_many_logs(budget):
    builder = DigestBuilder(budget)
    for number in range(80):
        builder.add(f"app-{number}.log", "\n".join(
            _line(i, "ERROR" if i % 3 else "INFO", f"{chr(97 + number % 26)} step {i} " + "x" * 80)
            for i in range(60)))
    digest = builder.build()
    assert len(digest.text) <= budget
    assert digest.entry_count == 80 * 60
    if budget >= 5000:
        assert "more, included in all counts" in digest.text
        assert "== Last entries of app-0.log ==" in digest.text


def test_a_smaller_build_does_not_change_a_later_one():
    builder = DigestBuilder(5000)
    builder.add("app.log", "\n".join(_line(i, "ERROR", f"failed {i}") for i in range(300)))
    text = builder.build().text
    assert len(builder.build(500).text) <= 500
    assert builder.build().text == text


def test_very_many_groups_and_a_huge_line_stay_within_the_budget():
    def word(i):
        return "".join(chr(103 + (i // 20 ** p) % 20) for p in range(4))

    lines = [_line(i % 3600, "ERROR", word(i)) for i in range(30000)]
    digest = build_digest("\n".join(lines + [_line(3599, "ERROR", "x" * 2_000_000)]), "app.log", 5000)
    assert len(digest.text) <= 5000
    assert digest.omitted_groups > 29000
