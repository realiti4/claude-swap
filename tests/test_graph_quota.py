"""The page cswap tokens --graph --quota draws (graph_quota.py)."""

from __future__ import annotations

import random
import re
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from rich.cells import cell_len
from rich.style import Style

from claude_swap import graph_quota, list_view, printer
from claude_swap.token_quota import BEFORE, LATE, UNCUT, UNREAD, Block, QuotaGraph, Row, Week
from claude_swap.tokens import ESTIMATE_NOTE, Coverage
from claude_swap.usage_bars import Palette

DAY, WEEK = 86400.0, 7 * 86400.0
M = 1_000_000


def _utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def _day(ts: float) -> str:
    day = datetime.fromtimestamp(ts)
    return f"{day:%b} {day.day}"


NOW = _utc(2026, 12, 20, 8, 40)
RESET = _utc(2026, 12, 22, 14)
# At noon UTC, so the legend names the same day in every zone within 11 hours of it.
HISTORY = _utc(2026, 8, 22, 12)
MODELS = _utc(2026, 9, 11, 12)
READINGS = _utc(2026, 10, 1, 12)
TEAM = {"plan": {"tier": "default_claude_max_5x", "organizationType": "claude_team"}, "fetchedAt": NOW}
ULTRA = {"plan": {"tier": "default_claude_max_20x", "organizationType": "claude_max", "planDisplayName": "Ultra"},
         "fetchedAt": NOW}


def _coverage(history_from=HISTORY, models_from=MODELS, pending_until=None) -> Coverage:
    return Coverage(NOW, pending_until, 0 if pending_until is None else 1, history_from, NOW - 8 * DAY, models_from)


def _weeks(values, running=None, causes=None) -> tuple[Week, ...]:
    """Closed weeks of ``values``, oldest first, then the running one;
    ``causes`` maps an index to why that week is not counted."""
    out = []
    for i, value in enumerate(values):
        start = RESET - (len(values) - i + 1) * WEEK
        out.append(Week(start, start + WEEK, False, value=value, cause=(causes or {}).get(i)))
    out.append(Week(RESET - WEEK, RESET, True, value=running))
    return tuple(out)


def _row(number, plan, record, values, running=None, now=None, median=None, last=None, change=None,
         marked=False, causes=None) -> Row:
    return Row(number, plan, record, _weeks(values, running, causes), now, median, last, change, marked)


def _mockup_block() -> Block:
    """Team 8, 9 and 10 (10 credited twice its use, so marked), Ultra 13 and 14."""
    return Block("Fable", (
        _row(8, "Team", TEAM, [31 * M] * 8 + [None, 25 * M], 25 * M, 96.0, 31.2 * M, 25 * M, -0.2, causes={8: UNCUT}),
        _row(9, "Team", TEAM, [31 * M] * 6 + [None, 31 * M, 25 * M, 25 * M], 25 * M, 12.0, 31.2 * M, 25 * M, -0.2),
        _row(10, "Team", TEAM, [62 * M] * 8 + [50 * M] * 2, 50 * M, 64.0, 62.3 * M, 50 * M, -0.2, marked=True),
        _row(13, "Ultra", ULTRA, [58 * M] * 8 + [None, 58 * M], 58 * M, 100.0, 58 * M, 58 * M, 0.0,
             causes={8: BEFORE}),
        _row(14, "Ultra", ULTRA, [58 * M] * 4 + [None, 58 * M, 0, 58 * M, 58 * M, 58 * M], None, 7.0, 58 * M,
             58 * M, 0.0),
    ), {"Team": 32 * M, "Ultra": 58 * M})


def _graph(*blocks, coverage=None, readings_from=READINGS, recording=True, complete_from=None) -> QuotaGraph:
    return QuotaGraph(tuple(blocks) or (_mockup_block(),), coverage or _coverage(), NOW, readings_from, recording,
                      complete_from=complete_from)


@pytest.fixture
def zone(request):
    """The local zone set to ``request.param``, a POSIX TZ string, for one
    test, restored after; skipped where ``time.tzset`` is missing, that is
    on Windows."""
    if not hasattr(time, "tzset"):
        pytest.skip("the time zone needs time.tzset")
    with pytest.MonkeyPatch.context() as patched:
        patched.setenv("TZ", request.param)
        time.tzset()
        try:
            yield
        finally:
            patched.undo()
            time.tzset()


def _page(graph=None, columns=100, palette=Palette.DARK) -> list[str]:
    return [line.plain for line in graph_quota.draw(graph or _graph(), columns, palette)]


def _rows(lines: list[str]) -> list[str]:
    return [line for line in lines if "│" in line and not line.startswith("│")]


def _legend(lines: list[str]) -> str:
    """The prose after the last row, unwrapped."""
    last = max(i for i, line in enumerate(lines) if "│" in line and not line.startswith("│"))
    return " ".join(lines[last + 1:])


class TestFigure:
    @pytest.mark.parametrize("value, text", [
        (0, "0"), (999.4, "999"), (999.5, "1.00k"), (1000, "1.00k"), (5_005_000, "5.01M"),
        (31_150_000, "31.2M"), (31_149_999, "31.1M"), (310_000_000, "310M"), (9_995_000, "10.0M"),
        (999_500_000, "1.00G"), (99_949_999, "99.9M"), (99_950_000, "100M"),
    ])
    def test_three_significant_digits_with_the_unit_picked_after_rounding(self, value, text):
        assert graph_quota.figure(value) == text

    def test_never_more_than_five_characters(self):
        for exponent in range(16):
            for mantissa in (1.0, 1.004999, 1.005, 9.9949, 9.995, 99.949, 99.95, 999.49, 999.5):
                assert len(graph_quota.figure(mantissa * 10**exponent)) <= 5

    @pytest.mark.parametrize("change, text", [(-0.2, "-20%"), (0.05, "+5%"), (0.004, "0%"), (-0.005, "0%"),
                                              (-0.006, "-1%"), (0.125, "+13%"), (-0.125, "-12%"), (1.5, "+150%"),
                                              (-0.9999, "-100%"), (9.994, "+999%")])
    def test_change_is_a_signed_whole_percent(self, change, text):
        assert graph_quota.change_text(change) == text

    @pytest.mark.parametrize("change", [9.996, 100.0, 1e6])
    def test_a_change_above_999_percent_leaves_its_column_a_blank(self, change):
        assert graph_quota.change_text(change) == ">+999%"


class TestRows:
    def test_the_mockup(self):
        assert _page()[:7] == [
            "Fable: weighted tokens this computer sent per 100 % of the weekly limit",
            "                          median   last   now change",
            " Team     8  ████████░▆│▆  31.2M  25.0M   96%   -20%",
            "          9  ██████ █▆▆│▆  31.2M  25.0M   12%   -20%",
            "         10? ██████████│█  62.3M  50.0M   64%   -20%",
            " Ultra   13  ████████░█│█  58.0M  58.0M  100%     0%",
            "         14  ████ █_███│   58.0M  58.0M    7%     0%",
        ]

    def test_a_week_is_drawn_in_eighths_of_its_plan_s_scale_and_one_above_it_at_the_top(self):
        values = [1 * M, 2 * M, 4 * M, 6 * M, 8 * M, 16 * M]
        block = Block("Fable", (_row(1, "Team", TEAM, values, 8 * M), _row(2, "Team", TEAM, values, marked=True)),
                      {"Team": 8 * M})
        first, second = _page(_graph(block))[2:4]
        assert first.split() == ["Team", "1", "▁▂▄▆██│█"]
        assert second.split() == ["2?", "▁▂▄▆██│"]

    def test_each_kind_of_week_has_its_glyph(self):
        block = Block("Fable", (_row(1, "Team", TEAM, [None, 0, 5 * M, None], None, causes={0: LATE}),),
                      {"Team": 5 * M})
        assert _page(_graph(block))[2] == " Team    1  ░_█ │"

    def test_a_row_without_a_percentage_now_keeps_each_figure_under_its_title(self):
        # The stored reading's reset has passed: no percentage, the figures after it in place.
        block = Block("Fable", (
            _row(1, "Team", TEAM, [M, 2 * M], M, None, 1.5 * M, 2 * M, -0.2),
            _row(2, "Team", TEAM, [2 * M, M], None, 40.0, 1.5 * M, M, 0.05),
        ), {"Team": 2 * M})
        assert _page(_graph(block))[1:4] == [
            "                 median   last   now change",
            " Team    1  ▄█│▄  1.50M  2.00M         -20%",
            "         2  █▄│   1.50M  1.00M   40%    +5%",
        ]

    def test_the_plan_label_shows_on_its_group_s_first_row_and_unknown_without_a_record(self):
        long_plan = {"plan": {"tier": "x", "planDisplayName": "Team Premium Seat"}, "fetchedAt": NOW}
        block = Block("Fable", (
            _row(3, "Team Premium Seat", long_plan, [M]), _row(4, "Team Premium Seat", long_plan, [M]),
            _row(5, None, None, [M]), _row(6, "Team", TEAM, [M]), _row(7, None, None, [M]),
        ), {"Team Premium Seat": M, None: M, "Team": M})
        rows = _page(_graph(block))[2:7]
        assert [row[:20] for row in rows] == [
            " Team Premiu…    3  ",
            "                 4  ",
            " unknown         5  ",
            " Team            6  ",
            " unknown         7  ",
        ]

    def test_a_plan_label_of_wide_characters_keeps_the_rule_in_its_column(self):
        # Three characters of two cells each.
        wide = {"plan": {"tier": "x", "planDisplayName": "チーム"}, "fetchedAt": NOW}
        block = Block("Fable", (_row(3, "チーム", wide, [M, 2 * M]), _row(6, "Team", TEAM, [M, 2 * M])),
                      {"チーム": 2 * M, "Team": 2 * M})
        rule = graph_quota.page_layout(_graph(block), 100).rule
        rows = _rows(_page(_graph(block)))
        assert [cell_len(line[:line.index("│")]) for line in rows] == [rule, rule]
        assert rows[0].startswith(" チーム    3 ") and rows[1].startswith(" Team      6 ")

    def test_a_row_with_more_weeks_than_fit_shows_the_newest_behind_a_mark(self):
        values = [(k % 8 + 1) * M for k in range(30)]
        block = Block("Fable", (_row(1, "Team", TEAM, values, 4 * M, 50.0, 4 * M, M, 0.1),), {"Team": 8 * M})
        page = graph_quota.page_layout(_graph(block), 60)
        [line] = _rows(_page(_graph(block), 60))
        cells = line[line.index("1") + 3:line.index("│")]
        assert cells[0] == "‹" and len(cells) == page.area
        assert cells[1:] == "".join("▁▂▃▄▅▆▇█"[k % 8] for k in range(30))[-(page.area - 1):]
        assert "‹ older weeks left out." in _legend(_page(_graph(block), 60))

    @pytest.mark.parametrize("columns, figures, area", [
        (100, ("median", "last", "now", "change"), 10),
        (50, ("median", "last", "now", "change"), 8),
        (49, ("median", "now", "change"), 10),
        (43, ("median", "now", "change"), 8),
        (42, ("median", "change"), 10),
        (40, ("median", "change"), 10),
    ])
    def test_the_figures_give_way_last_first_while_fewer_than_eight_weeks_fit(self, columns, figures, area):
        # The mockup's longest row holds ten closed weeks.
        page = graph_quota.page_layout(_graph(), columns)
        assert (page.figures, page.area) == (figures, area)
        titles = _page(_graph(), columns)[1 if columns >= 71 else 2].split()
        assert tuple(titles) == figures

    def test_a_long_history_keeps_only_change_on_the_narrowest_page(self):
        values = [M] * 40
        block = Block("Fable", (_row(1, "Enterprise Premium", None, values, M, 50.0, M, M, 0.0),),
                      {"Enterprise Premium": M})
        page = graph_quota.page_layout(_graph(block), 40)
        assert page.figures == ("change",) and page.area == 40 - (8 + 12) - 2 - 7

    def test_a_page_is_drawn_at_least_forty_columns_wide(self):
        assert _page(columns=10) == _page(columns=40)
        assert graph_quota.page_layout(_graph(), 10) == graph_quota.page_layout(_graph(), 40)


class TestLegend:
    def test_the_mockup(self):
        lines = _page()
        assert lines[7:] == [
            "│ now: right of it the week still running. A week is the weighted tokens this",
            "computer sent from its start until its usage reading stood at its highest whole",
            "percent from 20 to 99 (in a closed week, at a whole hour), × 100 ÷ that percent;",
            "weights: input 1, cache write 1.25, cache read 0.1, output 5. Blank: no such",
            "reading. change: the last week against the median of the weeks before it.",
            "Each plan has a scale of its own. _ nothing sent from this computer.",
            f"░ not counted in full: began before the history ({_day(HISTORY)}; per model {_day(MODELS)}), or",
            "no percent from 20 to 99 stood at a whole hour.",
            "? over 1.5× from its plan's median: tokens credited to the wrong account, or use",
            "this computer cannot see.",
            "Whole percents put a figure up to 1/pct off (5 % at 20 %); use elsewhere makes",
            f"it low. Readings recorded since {_day(READINGS)}.",
            "Per-account figures are an estimate: each request is credited from cswap's",
            "switch log, and the server's usage reading wins where they disagree.",
        ]

    def test_each_mark_is_explained_only_while_a_week_or_row_shows_it(self):
        block = Block("Fable", (_row(1, "Team", TEAM, [M, 2 * M], M, 50.0, M, 2 * M),), {"Team": 2 * M})
        legend = _legend(_page(_graph(block)))
        assert "░" not in legend and "_ nothing" not in legend and "?" not in legend and "‹" not in legend

    @pytest.mark.parametrize("cause, text", [
        (UNREAD, "░ not counted in full: not fully read yet."),
        (UNCUT, "░ not counted in full: no percent from 20 to 99 stood at a whole hour."),
    ])
    def test_each_cause_of_a_week_not_counted(self, cause, text):
        block = Block("Fable", (_row(1, "Team", TEAM, [None, M], M, causes={0: cause}),), {"Team": M})
        assert text in _legend(_page(_graph(block)))

    @pytest.mark.parametrize("zone, reached", [
        ("UTC0", "Dec 1"), ("JST-9", "Dec 1 09:00"), ("NPT-5:45", "Dec 1 05:45"), ("EST5", "Nov 30 19:00"),
    ], ids=["utc", "east", "east-quarter-hour", "west"], indirect=["zone"])
    def test_weeks_whose_readings_were_not_read_name_when_the_read_reached_back_to(self, zone, reached):
        # The readings are read by UTC month, so the read reaches back to the first instant of one.
        block = Block("Fable", (_row(1, "Team", TEAM, [None, M], M, causes={0: LATE}),), {"Team": M})
        assert (
            f"░ not counted in full: the readings before {reached} were not read in time (--weeks N reads"
            " fewer)."
        ) in _legend(_page(_graph(block, complete_from=_utc(2026, 12, 1))))
        assert "░ not counted in full: the readings were not read in time (--weeks N reads fewer)." in _legend(
            _page(_graph(block)))

    def test_before_the_first_full_read_every_week_not_counted_is_not_fully_read(self):
        block = Block("Fable", (_row(1, "Team", TEAM, [None, M], M, causes={0: BEFORE}),), {"Team": M})
        coverage = _coverage(history_from=None, models_from=None, pending_until=NOW - DAY)
        legend = _legend(_page(_graph(block, coverage=coverage)))
        assert "░ not counted in full: not fully read yet." in legend
        assert graph_quota.STILL_READING in legend

    def test_the_per_model_start_shows_only_when_it_is_later(self):
        block = Block("Fable", (_row(1, "Team", TEAM, [None, M], M, causes={0: BEFORE}),), {"Team": M})
        legend = _legend(_page(_graph(block, coverage=_coverage(models_from=HISTORY))))
        assert f"began before the history ({_day(HISTORY)})." in legend

    def test_while_no_closed_week_counts_the_page_says_so(self):
        young = _row(1, "Team", TEAM, [None], 3 * M, 40.0)
        legend = _legend(_page(_graph(Block("Fable", (young,), {"Team": 3 * M}))))
        assert "No closed week counts yet: median, last and change fill in as weeks close" in legend
        # Once one row has a median, the page has a counted week.
        older = _row(2, "Team", TEAM, [M, M], 3 * M, 40.0, M, M)
        assert "No closed week" not in _legend(_page(_graph(Block("Fable", (young, older), {"Team": 3 * M}))))
        assert "No closed week" not in _legend(_page())

    def test_with_tokens_show_off_the_page_says_readings_wait_for_it(self):
        legend = _legend(_page(_graph(recording=False)))
        assert "Usage readings are recorded only while tokens.show is on." in legend
        assert "tokens.show" not in _legend(_page())

    def test_the_still_reading_line_and_the_estimate_last(self):
        legend = _legend(_page(_graph(coverage=_coverage(pending_until=NOW - DAY)), 200))
        assert legend.endswith(ESTIMATE_NOTE)
        assert legend.index(graph_quota.STILL_READING) < legend.index("Whole percents") < legend.index(ESTIMATE_NOTE)
        assert graph_quota.STILL_READING not in _legend(_page())


class TestEmpty:
    def test_with_no_reading_recorded_the_page_names_the_setting_that_records_them(self):
        lines = _page(_graph(readings_from=None))
        text = " ".join(lines)
        assert lines[0].startswith("Weekly limits in this computer's tokens: no usage reading is recorded yet.")
        assert "while tokens.show is on" in text and "│" not in text

    def test_with_tokens_show_off_it_says_how_to_turn_it_on(self):
        text = " ".join(_page(_graph(readings_from=None, recording=False)))
        assert "only while tokens.show is on, and it is off: cswap config set tokens.show true turns it on." in text

    def test_with_no_per_model_window(self):
        graph = QuotaGraph((), _coverage(), NOW, READINGS)
        assert _page(graph) == ["No per-model weekly window, such as Fable, is in these accounts' usage readings."]


def _strip(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.fixture
def truecolor(monkeypatch):
    """Colour on, rendered at truecolor by a new console, Rich's caches of parsed styles empty."""
    monkeypatch.setattr(printer, "_colors_enabled", True)
    monkeypatch.setattr(list_view, "_console", None)
    monkeypatch.setattr(list_view, "_COLOR_SYSTEM", "truecolor")
    for cached in (Style.parse, Style.normalize, Style._add, Style.clear_meta_and_links):
        cached.cache_clear()


class TestColour:
    def test_bars_take_one_span_per_run_and_the_marks_their_colours(self, truecolor):
        lines = [list_view.to_ansi(line) for line in graph_quota.draw(_graph(), 100, Palette.DARK)]
        team = lines[2]
        bar = "\x1b[38;2;232;228;222m"
        assert f"{bar}████████\x1b[0m\x1b[2m░\x1b[0m{bar}▆\x1b[0m\x1b[2m│\x1b[0m" in team
        assert team.startswith(" \x1b[38;2;135;175;215mTeam\x1b[0m") and "\x1b[2m  8\x1b[0m" in team
        assert "\x1b[38;2;215;95;95m   96%\x1b[0m" in team
        assert "\x1b[38;2;215;175;95m?\x1b[0m" in lines[4]
        # A blank week carries no style.
        assert "█ █" in _strip(lines[3]) and "\x1b[0m \x1b[38" in lines[3]

    def test_the_mark_of_a_cut_row_is_dim(self, truecolor):
        values = [(k % 8 + 1) * M for k in range(30)]
        block = Block("Fable", (_row(1, "Team", TEAM, values, 4 * M, 50.0, 4 * M, M, 0.1),), {"Team": 8 * M})
        [row] = [line for line in graph_quota.draw(_graph(block), 60, Palette.DARK) if _rows([line.plain])]
        assert "\x1b[2m‹\x1b[0m" in list_view.to_ansi(row)

    @pytest.mark.parametrize("nothing", ["no-reading", "tokens-show-off", "no-window"])
    def test_a_page_with_nothing_to_draw_is_dim(self, truecolor, nothing):
        graph = {
            "no-reading": lambda: _graph(readings_from=None),
            "tokens-show-off": lambda: _graph(readings_from=None, recording=False),
            "no-window": lambda: QuotaGraph((), _coverage(), NOW, READINGS),
        }[nothing]()
        lines = graph_quota.draw(graph, 100, Palette.DARK)
        assert lines and [list_view.to_ansi(line) for line in lines] == [f"\x1b[2m{line.plain}\x1b[0m" for line in lines]

    @pytest.mark.parametrize("palette", [Palette.DARK, Palette.LIGHT, Palette.BASIC], ids=["dark", "light", "basic"])
    def test_without_its_colour_codes_the_page_is_the_plain_one(self, truecolor, palette):
        graph = _graph(coverage=_coverage(pending_until=NOW - DAY))
        coloured = [list_view.to_ansi(line) for line in graph_quota.draw(graph, 80, palette)]
        assert any("\x1b[" in line for line in coloured)
        assert [_strip(line) for line in coloured] == _page(graph, 80)

    def test_no_color_wins_over_force_color(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setattr(printer, "_colors_enabled", None)
        lines = graph_quota.draw(_graph(), 100, Palette.DARK)
        assert [list_view.to_ansi(line) for line in lines] == [line.plain for line in lines]


# -- The width property ---------------------------------------------------------

HISTORY_WEEKS = (0, 1, 4, 9, 30, 57)
WIDTHS = range(40, 201)
_PLANS = ("Team", "Ultra", "Enterprise Premium", None)
# Changes as fractions: none, down to -99.99 %, either side of +999 %, and far past it.
_CHANGES = (None, -0.9999, -0.995, 0.0, 12.3, 9.994, 9.996, 1e2, 1e4, 1e6)


def _made_up_graph(weeks: int, accounts: int) -> QuotaGraph:
    """Two blocks of ``accounts`` made-up rows of ``weeks`` closed weeks and
    a running one: every kind of week, marks, plans with a long label and
    none, and every figure present or absent."""
    # Sized before anything is built (rule 1 of the resource ruling): two blocks of rows.
    assert 2 * accounts * (weeks + 1) <= 2 * 12 * 58
    rng = random.Random(weeks * 100 + accounts)

    def week_value():
        return rng.choice([None, 0, rng.uniform(1, 999), rng.uniform(1e3, 1e9), rng.uniform(1e9, 2e12)])

    blocks = []
    for name in ("Fable", "A model with 21 chars"):
        rows = []
        for number in range(1, accounts + 1):
            plan = _PLANS[number % len(_PLANS)]
            values = [week_value() for _ in range(weeks)]
            causes = {i: rng.choice([BEFORE, UNREAD, UNCUT, LATE]) for i, v in enumerate(values) if v is None
                      and rng.random() < 0.5}
            rows.append(_row(number * 7, plan, None, values, week_value(), rng.choice([None, 0.0, 47.5, 100.0]),
                             rng.choice([None, rng.uniform(1, 2e12)]), rng.choice([None, rng.uniform(1, 2e12)]),
                             rng.choice(_CHANGES), marked=rng.random() < 0.2, causes=causes))
        rows.sort(key=lambda row: _PLANS.index(row.plan))
        blocks.append(Block(name, tuple(rows), {plan: rng.uniform(1, 2e12) for plan in _PLANS}))
    return QuotaGraph(tuple(blocks), _coverage(pending_until=NOW - DAY if weeks % 2 else None), NOW, READINGS,
                      recording=weeks % 3 != 0)


# The cells each figure takes, its title right-aligned over it.
_WIDTHS = {"median": 7, "last": 7, "now": 6, "change": 7}


def _room(page: graph_quota.Layout, figures: tuple[str, ...], columns: int) -> int:
    return columns - (8 + page.label_width) - 2 - sum(_WIDTHS[name] for name in figures)


def _figures_under_their_titles(lines: list[str], page: graph_quota.Layout) -> None:
    """Each figure a row shows ends where its title ends, a blank before
    it; nothing follows the last one."""
    for i, line in enumerate(lines):
        if "│" not in line or line.startswith("│"):
            continue
        at = page.rule + 2
        titles = lines[i - 1] if "│" not in lines[i - 1] else None
        for name in page.figures:
            end = at + _WIDTHS[name]
            cell = line.ljust(end)[at:end]
            assert cell[0] == " " and (cell.isspace() or cell[-1] != " "), (name, line)
            if titles is not None:
                assert titles[:end].endswith(name), (name, titles)
            at = end
        assert len(line) <= at, line


@pytest.mark.parametrize("accounts", [1, 12])
@pytest.mark.parametrize("weeks", HISTORY_WEEKS)
def test_every_page_fits_its_width(weeks, accounts):
    graph = _made_up_graph(weeks, accounts)
    sets = [("median", "last", "now", "change"), ("median", "now", "change"), ("median", "change"), ("change",), ()]
    previous = None
    for columns in WIDTHS:
        lines = [line.plain for line in graph_quota.draw(graph, columns, Palette.DARK)]
        assert all(cell_len(line) <= columns for line in lines), columns
        assert all(line == line.rstrip() for line in lines), columns
        page = graph_quota.page_layout(graph, columns)
        rows = [line for line in lines if "│" in line and not line.startswith("│")]
        assert len(rows) == 2 * accounts and {line.index("│") for line in rows} == {page.rule}, columns
        _figures_under_their_titles(lines, page)
        fuller = sets[:sets.index(page.figures)]
        assert all(_room(page, figures, columns) < min(weeks, 8) for figures in fuller), columns
        if previous is not None:
            # A wider page never loses a figure, and with the same ones never loses a cell.
            assert len(page.figures) >= len(previous.figures), columns
            if page.figures == previous.figures:
                assert page.area >= previous.area, columns
        previous = page


@pytest.mark.parametrize("palette", [Palette.DARK, Palette.LIGHT, Palette.BASIC], ids=["dark", "light", "basic"])
def test_colour_never_changes_a_page_s_text(truecolor, palette):
    for weeks in (0, 9, 57):
        graph = _made_up_graph(weeks, 12)
        for columns in (40, 77, 200):
            coloured = [list_view.to_ansi(line) for line in graph_quota.draw(graph, columns, palette)]
            plain = [line.plain for line in graph_quota.draw(graph, columns, palette)]
            assert [_strip(line) for line in coloured] == plain, (weeks, columns)


def test_a_marked_row_is_marked_on_the_page_whatever_its_width():
    graph = _made_up_graph(30, 12)
    marked = [(row.number, row.marked) for block in graph.blocks for row in block.rows]
    assert any(flag for _number, flag in marked)
    for columns in (40, 100):
        width = graph_quota.page_layout(graph, columns).label_width
        rows = [line for line in _page(graph, columns) if "│" in line and not line.startswith("│")]
        assert [(int(line[width + 3:width + 6]), line[width + 6] == "?") for line in rows] == marked, columns


def test_a_row_draws_on_its_block_s_scale_whichever_rows_are_drawn():
    graph = _graph()
    block = graph.blocks[0]
    alone = replace(graph, blocks=(replace(block, rows=block.rows[1:2]),))
    assert _page(alone)[2].split("│")[0].split()[-1] == _page(graph)[3].split("│")[0].split()[-1] == "██████ █▆▆"[-3:]
