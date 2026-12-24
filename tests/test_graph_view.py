"""The page cswap tokens --graph draws (graph_view.py)."""

from __future__ import annotations

import itertools
import random
import re
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from rich.cells import cell_len
from rich.style import Style

from claude_swap import graph_view, list_view, printer
from claude_swap.token_series import AccountSeries, GraphAccount, Series, TokenGraph, Window
from claude_swap.tokens import ESTIMATE_NOTE, Coverage
from claude_swap.usage_bars import Palette

H, DAY, WEEK = 3600.0, 86400.0, 7 * 86400.0
M = 1_000_000


def _utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def _local(*args) -> float:
    """A local wall-clock time, so that a test of local days holds in every zone."""
    return datetime(*args).timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


NOW = _utc(2026, 12, 20, 8, 40)
# At noon UTC, so the legend names the same day in every zone within 11 hours of it.
HISTORY = _utc(2026, 11, 9, 12)
MODELS = _utc(2026, 11, 11, 12)
RESET = _utc(2026, 12, 22, 14)


def _day(ts: float) -> str:
    day = datetime.fromtimestamp(ts)
    return f"{day:%b} {day.day}"


def _coverage(history_from=HISTORY, models_from=MODELS, pending_until=None) -> Coverage:
    return Coverage(NOW, pending_until, 0 if pending_until is None else 1, history_from, NOW - 8 * DAY, models_from)


def _weeks(sents, *, end=RESET, length=WEEK, incomplete=(), approximate=(), running=True) -> tuple[Window, ...]:
    """Windows of ``length`` with ``sents``, oldest first, the last ending at
    ``end`` and running when ``running``; the indexes in ``incomplete`` and
    ``approximate`` are marked so."""
    count = len(sents)
    return tuple(
        Window(end - (count - i) * length, end - (count - i - 1) * length, sent, 0, 0, 0,
               i not in incomplete, i in approximate, running and i == count - 1)
        for i, sent in enumerate(sents)
    )


def _series(label, sents, pct=None, *, age=600.0, confirmed=False, **kw) -> Series:
    resets_at = _iso(kw.get("end", RESET)) if pct is not None else None
    fetched_at = NOW - age if pct is not None else None
    return Series(label, _weeks(sents, **kw), pct, resets_at, fetched_at, confirmed)


def _account(number=8, *, billing=(1200 * M, 2900 * M, 3600 * M), seven_day=None, scoped=(), five_hour=None,
             email="team@example.com", alias=None, tag=None, tier="team", billing_incomplete=(0,)) -> GraphAccount:
    plans = {"team": {"tier": "default_claude_max_5x", "organizationType": "claude_team"},
             "ultra": {"tier": "default_claude_max_20x", "organizationType": "claude_max",
                       "planDisplayName": "Ultra"}}
    billing_row = Series("billing", _weeks(billing, end=_utc(2027, 1, 10, 6), length=31 * DAY,
                                           incomplete=billing_incomplete))
    return GraphAccount(number, email, alias, tag, {"plan": plans[tier], "fetchedAt": NOW} if tier else None,
                        AccountSeries(billing_row, "subscription", seven_day, tuple(scoped), five_hour))


def _team(age=600.0, **kw) -> GraphAccount:
    """The plan's mockup account 8, made up, its reading ``age`` seconds old:
    every row, the 5h row with only its running window."""
    args = dict(
        seven_day=_series("7d", [300 * M, 550 * M, 970 * M, 1100 * M, 700 * M, 910 * M, 940 * M], 73.0,
                          age=age, incomplete=(0,)),
        scoped=[_series("Fable", [100 * M, 230 * M, 280 * M, 310 * M, 300 * M, 270 * M], 99.0, age=age,
                        incomplete=(0,))],
        five_hour=_series("5h", [290 * M], 61.0, age=age, end=_utc(2026, 12, 20, 11, 20), length=5 * H),
    )
    args.update(kw)
    return _account(**args)


def _ultra(**kw) -> GraphAccount:
    args = dict(
        number=14, email="ultra@example.com", tier="ultra",
        billing=(2100 * M, 4400 * M, 5700 * M),
        seven_day=_series("7d", [400 * M, 0, 1100 * M, 3000 * M, 1200 * M, 1300 * M, 820 * M], 60.0,
                          end=RESET + 20 * H, incomplete=(0,)),
        scoped=[_series("Fable", [50 * M, 240 * M, 260 * M, 255 * M, 250 * M, 250 * M], 100.0,
                        end=RESET + 20 * H, incomplete=(0,))],
    )
    args.update(kw)
    return _account(**args)


def _graph(*accounts, coverage=None) -> TokenGraph:
    return TokenGraph(tuple(accounts) or (_team(), _ultra()), coverage or _coverage(), NOW)


def _page(graph=None, columns=100, palette=Palette.DARK) -> list[str]:
    return [line.plain for line in graph_view.compact(graph or _graph(), columns, palette)]


def _header(lines: list[str], number: int = 8) -> str:
    return next(line for line in lines if line.startswith(f"{number:>3}  "))


def _titles(lines: list[str], number: int = 8) -> tuple[str, ...]:
    """The figures' titles of the account's rows, on its header line or the line after it."""
    at = lines.index(_header(lines, number))
    words = (lines[at] + " " + lines[at + 1]).split()
    return tuple(word for word in words if word in ("peak", "last", "now"))


def _rows(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("     ├") or line.startswith("     └")]


def _row(lines: list[str], label: str, nth: int = 0) -> str:
    return [line for line in _rows(lines) if line[7:].startswith(label)][nth]


def _legend(lines: list[str]) -> str:
    """The prose after the last row, unwrapped."""
    last = max(i for i, line in enumerate(lines) if line in _rows(lines))
    return " ".join(lines[last + 1:])


class TestFigure:
    @pytest.mark.parametrize("n, text", [
        (0, "0"), (999, "999"), (1000, "1.0k"), (1049, "1.0k"), (1050, "1.1k"), (9_949, "9.9k"), (9_950, "10k"),
        (999_499, "999k"), (999_500, "1.0M"), (3_640_000_000, "3.6G"), (910_000_000, "910M"),
        (80_000_000, "80M"), (999_500_000_000, "1.0T"), (2**53, "9.0P"),
    ])
    def test_three_significant_digits_with_the_unit_picked_after_rounding(self, n, text):
        assert graph_view.figure(n) == text

    def test_never_more_than_four_characters(self):
        draws, sweep = 20_000, range(0, 2_000_000, 7)
        # Sized before drawing: about 40 bytes per drawn value held; the
        # sweep is a range, read without a list.
        assert draws * 40 < 1_000_000 and len(sweep) < 300_000
        rng = random.Random(20261214)
        values = [int(10 ** rng.uniform(0, 17.9)) for _ in range(draws)]
        assert max(len(graph_view.figure(n)) for n in itertools.chain(values, sweep)) <= 4


class TestHeight:
    @pytest.mark.parametrize("steps", [8, 24])
    def test_each_step_covers_a_band_centred_on_it(self, steps):
        peak = 16 * steps * 1000
        for k in range(1, steps):
            edge = (2 * k + 1) * peak // (2 * steps)  # where step k + 1 begins
            assert graph_view.height(edge - 1, peak, steps) == k
            assert graph_view.height(edge, peak, steps) == k + 1
        assert graph_view.height(1, peak, steps) == 1
        assert graph_view.height(peak, peak, steps) == steps


class TestCells:
    def test_the_mockup(self):
        lines = _page()
        assert lines[:10] == [
            "Tokens this computer sent per window (input + cache): the use, not the limit",
            "  8  team@example.com  · Team    peak   last    now",
            "     ├ billing            ░▆│█   3.6G   2.9G   3.6G",
            "     ├ 7d             ░▄▇█▅▇│▇   1.1G   910M   940M  73%",
            "     ├ Fable           ░▆▇██│▇   310M   300M   270M  99%",
            "     └ 5h                   │█   290M          290M  61%",
            " 14  ultra@example.com  · Ultra  peak   last    now",
            "     ├ billing            ░▆│█   5.7G   4.4G   5.7G",
            "     ├ 7d             ░_▃█▃▃│▂   3.0G   1.3G   820M  60%",
            "     └ Fable           ░▇███│█   260M   250M   250M 100%",
        ]

    def test_an_incomplete_window_is_drawn_without_height_and_counts_in_no_figure(self):
        row = _series("7d", [900 * M, 400 * M, 800 * M, 600 * M], 50.0, incomplete=(0, 2))
        line = _row(_page(_graph(_account(seven_day=row))), "7d")
        assert "░▅░│█" in line
        assert line.split("│")[1].split() == ["█", "600M", "400M", "600M", "50%"]

    def test_a_window_that_sent_nothing_is_a_low_line(self):
        line = _row(_page(_graph(_account(seven_day=_series("7d", [5 * M, 0, 0], 1.0)))), "7d")
        assert "█_│_" in line and line.endswith("5.0M      0      0   1%")

    def test_the_running_window_counts_in_the_peak(self):
        line = _row(_page(_graph(_account(seven_day=_series("7d", [100 * M, 800 * M], 9.0)))), "7d")
        assert "▁│█" in line and line.endswith("800M   100M   800M   9%")

    def test_a_running_window_not_counted_in_full_reads_at_least(self):
        row = _series("7d", [100 * M, 50 * M], 9.0, incomplete=(1,))
        line = _row(_page(_graph(_account(seven_day=row))), "7d")
        assert "█│░" in line and line.endswith("100M   100M   ≥50M   9%")

    def test_a_rebuilt_window_draws_only_once_confirmed_and_marks_its_row(self):
        unconfirmed = _series("5h", [7 * M, 9 * M, 6 * M], 40.0, length=5 * H, end=NOW + 2 * H, approximate=(0, 2))
        lines = _page(_graph(_account(five_hour=unconfirmed)))
        # Its running window is rebuilt too, so it has no figure and no percentage.
        assert _row(lines, "5h").split()[2:] == ["░█│░", "9.0M", "9.0M"]
        confirmed = replace(unconfirmed, rebuild_confirmed=True)
        lines = _page(_graph(_account(five_hour=confirmed)))
        assert _row(lines, "5h ≈").split()[3:] == ["▆█│▅", "9.0M", "9.0M", "6.0M", "40%"]

    def test_a_rebuilt_running_window_has_no_figure_while_a_transcript_is_unread(self):
        # Its sum so far is then no lower bound: an unread request could open it earlier.
        confirmed = _series("5h", [7 * M, 9 * M, 6 * M], 40.0, length=5 * H, end=NOW + 2 * H, approximate=(0, 2),
                            incomplete=(2,), confirmed=True)
        lines = _page(_graph(_account(five_hour=confirmed), coverage=_coverage(pending_until=NOW - H)))
        assert _row(lines, "5h ≈").split()[3:] == ["▆█│░", "9.0M", "9.0M"]

    def test_the_percentage_goes_once_its_window_has_reset(self):
        row = _series("7d", [100 * M, 50 * M], 30.0, end=NOW + WEEK)
        passed = replace(row, resets_at=_iso(NOW - H))
        assert _row(_page(_graph(_account(seven_day=row))), "7d").endswith("  30%")
        assert _row(_page(_graph(_account(seven_day=passed))), "7d").endswith("100M   100M    50M")

    def test_a_long_label_ends_in_an_ellipsis(self):
        row = _series("Opus 4.8 with a long name", [100 * M, 50 * M], 3.0)
        lines = _page(_graph(_account(scoped=[row])))
        assert _row(lines, "Opus 4.8 wi… ")

    def test_a_label_of_wide_characters_is_cut_by_its_cells(self):
        # Seven characters of two cells each: fourteen cells.
        label = graph_view.shorten("模型名字五六七", graph_view.LABEL_MAX)
        assert label.startswith("模型名字五") and label.endswith("…")
        assert cell_len(label) <= graph_view.LABEL_MAX

    def test_a_label_of_wide_characters_keeps_the_rule_in_its_column(self):
        # Five characters of two cells each.
        graph = _graph(_account(scoped=[_series("模型名字五", [5 * M, 6 * M], 50.0)]))
        rule = graph_view.page_layout(graph, 100).rule
        assert [cell_len(line[:line.index("│")]) for line in _rows(_page(graph))] == [rule, rule]

    def test_a_row_without_a_running_window_ends_at_the_rule(self):
        # A 5-hour row whose reading names no window open.
        five = _series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW - H, running=False)
        line = _row(_page(_graph(_account(five_hour=five))), "5h")
        assert line.split()[2:] == ["▆█│", "9.0M", "9.0M"]

    def test_a_row_without_a_window_is_not_drawn(self):
        lines = _page(_graph(_account(seven_day=Series("7d", (), 12.0), five_hour=Series("5h", (), 0.0),
                                      scoped=[_series("Fable", [1 * M], 3.0)])))
        assert [line[7:].split()[0] for line in _rows(lines)] == ["billing", "Fable"]
        assert "5h row" not in _legend(lines)

    def test_a_cell_reads_the_same_at_every_width_and_beside_every_account(self):
        alone = _page(_graph(_ultra()))
        for columns in range(60, 120, 7):
            assert _row(_page(_graph(_team(), _ultra()), columns), "7d", 1).split()[2:] == (
                _row(alone, "7d").split()[2:])


def _long_rows(label: str) -> TokenGraph:
    """One account whose 7d row holds 58 past weeks, and a per-model row whose label is ``label``."""
    row = _series("7d", [k * M for k in range(1, 60)], 40.0)
    account = _account(seven_day=row, scoped=[_series(label, [5 * M, 6 * M], 50.0)], tier=None,
                       email="a@example.com")
    return _graph(account)


class TestLayout:
    @pytest.mark.parametrize("label, full, two, one", [("1234567", 59, 52, 45), ("12345678", 60, 53, 46)])
    def test_the_figures_give_way_last_first_while_fewer_than_sixteen_windows_fit(self, label, full, two, one):
        def titles(columns):
            return _titles(_page(_long_rows(label), columns))

        assert titles(full) == ("peak", "last", "now") and titles(full - 1) == ("peak", "now")
        assert titles(two) == ("peak", "now") and titles(two - 1) == ("now",)
        assert titles(one) == ("now",) and titles(one - 1) == ()
        assert _row(_page(_long_rows(label), one - 1), "7d").endswith("40%")

    def test_short_rows_keep_every_figure(self):
        assert _titles(_page(_graph(_team()), 52)) == ("peak", "last", "now")

    def test_the_cells_move_right_to_bring_the_titles_onto_the_header_only_where_that_fits(self):
        # The longest row, 7d, has six closed weeks: the rule sits after them unless moved.
        aged = _team(age=3 * H)
        lines = _page(_graph(aged), 100)
        assert lines[1] == "  8  team@example.com  · Team  · last read 3h ago  peak   last    now"
        assert lines[2].index("│") == lines[1].index("peak") - 5 > 8 + 7 + 6
        lines = _page(_graph(aged), 60)
        at = lines.index(_header(lines))
        assert lines[at] == "  8  team@example.com  · Team  · last read 3h ago"
        assert lines[at + 1].strip() == "peak   last    now"
        assert lines[at + 2].index("│") == lines[at + 1].index("peak") - 5 == 8 + 7 + 6

    def test_a_row_with_more_windows_than_fit_shows_the_newest_behind_a_mark(self):
        sents = [(k % 8 + 1) * M for k in range(40)]
        lines = _page(_graph(_account(seven_day=_series("7d", sents, 20.0))), 60)
        row = _row(lines, "7d")
        cells = row[row.index("‹") + 1:row.index("│")]
        drawn = _row(_page(_graph(_account(seven_day=_series("7d", sents, 20.0))), 200), "7d")
        assert drawn[drawn.index("│") - len(cells):drawn.index("│")] == cells
        assert "‹ older windows left out." in _legend(lines)

    def test_a_reading_whose_window_has_reset_leaves_its_room_to_windows(self):
        sents = [(k % 8 + 1) * M for k in range(40)]
        running = _series("7d", sents, 20.0)
        passed = graph_view.page_layout(_graph(_account(seven_day=replace(running, resets_at=_iso(NOW - H)))), 60)
        shown = graph_view.page_layout(_graph(_account(seven_day=running)), 60)
        assert (passed.percent, shown.percent) == (False, True)
        assert passed.figures == shown.figures and passed.area == shown.area + 5


class TestHeader:
    def test_an_old_reading_shows_its_age_when_a_row_shows_its_percentage(self):
        assert "last read 3h ago" in _header(_page(_graph(_team(age=3 * H))))
        assert "last read" not in _header(_page(_graph(_team(age=H))))
        assert "last read 2d ago" in _header(_page(_graph(_team(age=2 * DAY))))
        # In hours under a day and in days from one, as printer.format_age.
        assert "last read 23h ago" in _header(_page(_graph(_team(age=DAY - 60))))
        assert "last read 1d ago" in _header(_page(_graph(_team(age=DAY))))
        # Its window has reset, so no row shows its percentage.
        passed = replace(_series("7d", [1 * M], 5.0, age=3 * H), resets_at=_iso(NOW - 60))
        assert "last read" not in _header(_page(_graph(_account(seven_day=passed))))

    def test_too_wide_a_header_loses_the_end_of_its_email_then_its_alias_then_its_own(self):
        account = _team(email="platform-engineering@acme-corporation.example", alias="platform", tag="Acme")
        assert _header(_page(_graph(account), 60)) == "  8  platform  platform-engineering@acme-co…  [Acme]  · Team"
        assert _header(_page(_graph(replace(account, alias="a-very-long-alias-name")), 40)) == (
            "  8  a-very-long-…  pla…  [Acme]  · Team")
        assert _header(_page(_graph(replace(account, alias="dev", tag="A tag much too long")), 40)) == (
            "  8  dev  pla…  [A tag much too long]  …")

    def test_no_active_badge_and_no_plan_without_a_record(self):
        header = _header(_page(_graph(_account(tier=None, email="x@example.com"))))
        assert header.startswith("  8  x@example.com  ") and "·" not in header and "ACTIVE" not in header


class TestLegend:
    def test_the_mockup(self):
        lines = _page(_graph(_team(), _ultra()))
        assert lines[10:] == [
            "│ now: right of it the window still running. Columns: billing periods; weeks (7d",
            "and scoped windows share them); the 5h row shows only the window still running.",
            "Each row is scaled to its peak. _ nothing sent.",
            f"░ began before the history ({_day(HISTORY)}; per model {_day(MODELS)}).",
            "Per-account figures are an estimate: each request is credited from cswap's",
            "switch log, and the server's usage reading wins where they disagree.",
        ]
        assert _legend(lines).endswith(ESTIMATE_NOTE)

    def test_each_mark_is_explained_only_while_a_cell_shows_it(self):
        legend = _legend(_page(_graph(_team(scoped=[]), _ultra(seven_day=None, scoped=[]))))
        assert "_ nothing sent" not in legend and "per model" not in legend and "weeks" in legend
        # The 7d row's only ░ is cut off at 40 columns.
        row = _series("7d", [k * M for k in range(1, 40)], 40.0, incomplete=(0,))
        account = _account(seven_day=row, billing=(5 * M,), billing_incomplete=())
        assert "░" not in _legend(_page(_graph(account), 40))
        assert "began before the history" in _legend(_page(_graph(account), 200))

    def test_per_model_only_for_a_per_model_window_that_began_before_its_history(self):
        legend = _legend(_page(_graph(_team(scoped=[_series("Fable", [1 * M, 2 * M], 9.0)]))))
        assert f"(began before the history ({_day(HISTORY)}))" not in legend
        assert f"░ began before the history ({_day(HISTORY)})." in legend
        same = _coverage(models_from=HISTORY)
        assert "per model" not in _legend(_page(_graph(_team(), coverage=same)))

    def test_each_cause_of_an_undrawn_window(self):
        unread = _series("7d", [1 * M, 2 * M, 3 * M], 9.0, end=NOW + DAY)
        rebuilt = _series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW + 2 * H, approximate=(0,))
        account = _account(billing=(1 * M,), seven_day=replace(unread, windows=unread.windows[:1] + tuple(
            replace(w, complete=False) for w in unread.windows[1:])), five_hour=rebuilt)
        legend = _legend(_page(_graph(account)))
        assert "░ not fully read yet, or rebuilt from requests, not confirmed by the recorded readings." in legend
        # While a transcript is unread, the rebuild is not checked yet either.
        legend = _legend(_page(_graph(account, coverage=_coverage(pending_until=NOW - 2 * DAY))))
        assert ("░ not fully read yet. "
                "Still reading this computer's logs: ░ windows may fill in; run again.") in legend

    def test_while_no_reading_is_recorded_a_rebuilt_window_names_the_setting(self):
        rebuilt = _series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW + 2 * H, approximate=(0,))
        graph = replace(_graph(_account(billing=(1 * M,), billing_incomplete=(), five_hour=rebuilt)), recording=False)
        legend = _legend(_page(graph))
        assert ("░ rebuilt from requests, not confirmed: usage readings are recorded only while tokens.show "
                "is on.") in legend
        assert "by the recorded readings" not in legend
        # Without such a window the setting goes unnamed.
        assert "tokens.show" not in _legend(_page(replace(_graph(_team()), recording=False)))

    def test_before_the_first_full_read_every_undrawn_window_is_not_fully_read(self):
        coverage = Coverage(NOW, NOW, 10, None, 0.0, None)
        # A rebuilt 5-hour window the readings have not confirmed is one of them.
        account = _team(five_hour=_series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW + 2 * H,
                                          approximate=(0,)))
        incomplete = replace(account, series=replace(account.series, billing=Series("billing", tuple(
            replace(w, complete=False) for w in account.series.billing.windows))))
        legend = _legend(_page(_graph(incomplete, coverage=coverage)))
        assert "░ not fully read yet." in legend and "began before" not in legend and "rebuilt" not in legend

    def test_the_per_model_start_is_no_cause_for_a_7d_window(self):
        # A 7d window read in part, begun after the history start and before
        # the later start of the per-model sums, which a 7d row does not use.
        coverage = _coverage(models_from=_utc(2026, 12, 10, 12), pending_until=NOW - 2 * DAY)
        row = _series("7d", [1 * M, 2 * M, 3 * M], 9.0, incomplete=(1, 2))
        account = _account(seven_day=row, billing=(5 * M,), billing_incomplete=())
        legend = _legend(_page(_graph(account, coverage=coverage)))
        assert "░ not fully read yet." in legend and "began before" not in legend

    @pytest.mark.parametrize("offset, shared", [(1, True), (-60, True), (60, True), (61, False), (-61, False)])
    def test_weekly_rows_share_their_weeks_while_their_resets_lie_within_a_minute(self, offset, shared):
        team = _team(scoped=[_series("Fable", [1 * M, 2 * M], 9.0, end=RESET + offset)])
        words = "weeks (7d and scoped windows share them)" if shared else "weeks (each row by its own reset)"
        assert words in _legend(_page(_graph(team)))

    def test_weekly_rows_on_their_own_resets(self):
        team = _team(scoped=[_series("Fable", [1 * M, 2 * M], 9.0, end=RESET - 3 * H)])
        assert "weeks (each row by its own reset)" in _legend(_page(_graph(team)))
        no_7d = _ultra(seven_day=None)
        assert "weeks (each row by its own reset)" in _legend(_page(_graph(_team(), no_7d)))
        assert "Columns: billing periods; weeks." in _legend(_page(_graph(_ultra(seven_day=None))))

    def test_a_5h_row_with_past_windows_names_them(self):
        five = _series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW + 2 * H)
        assert "; 5h windows." in _legend(_page(_graph(_account(five_hour=five))))
        confirmed = replace(_series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW + 2 * H, approximate=(0,)),
                            rebuild_confirmed=True)
        assert "; 5h windows (≈ marks rebuilt ones)." in _legend(_page(_graph(_account(five_hour=confirmed))))

    def test_the_prose_wraps_at_eighty_columns_on_a_wider_page(self):
        lines = _page(_graph(), 200)
        legend = lines[lines.index(_rows(lines)[-1]) + 1:]
        assert max(len(line) for line in legend) == 80

    def test_a_page_is_drawn_at_least_forty_columns_wide(self):
        assert _page(_graph(), 20) == _page(_graph(), 40)

    def test_the_read_still_running_is_said_and_the_estimate_comes_last(self):
        lines = _page(_graph(_team(), coverage=_coverage(pending_until=NOW - 2 * DAY)))
        assert graph_view.STILL_READING in _legend(lines)
        assert _legend(lines).endswith(ESTIMATE_NOTE)
        assert graph_view.STILL_READING not in _legend(_page(_graph(_team())))


def _strip(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


@pytest.fixture
def truecolor(monkeypatch):
    """Colour on, rendered at truecolor by a new console. Rich keeps each
    parsed style with the codes of the depth it was first drawn at, so
    those caches start empty."""
    monkeypatch.setattr(printer, "_colors_enabled", True)
    monkeypatch.setattr(list_view, "_console", None)
    monkeypatch.setattr(list_view, "_COLOR_SYSTEM", "truecolor")
    for cached in (Style.parse, Style.normalize, Style._add, Style.clear_meta_and_links):
        cached.cache_clear()


class TestColour:
    def test_bars_take_one_span_per_run_and_the_percentage_its_severity(self, truecolor):
        lines = [list_view.to_ansi(line) for line in graph_view.compact(_graph(), 100, Palette.DARK)]
        seven_day = lines[3]
        assert "\x1b[2m░\x1b[0m\x1b[38;2;232;228;222m▄▇█▅▇\x1b[0m\x1b[2m│\x1b[0m\x1b[38;2;232;228;222m▇\x1b[0m" in seven_day
        assert seven_day.endswith("\x1b[38;2;215;175;95m  73%\x1b[0m")
        assert lines[2].endswith("   3.6G   2.9G   3.6G")  # billing, no percentage

    def test_the_mark_of_a_cut_row_is_dim(self, truecolor):
        sents = [(k % 8 + 1) * M for k in range(40)]
        graph = _graph(_account(seven_day=_series("7d", sents, 20.0)))
        lines = [list_view.to_ansi(line) for line in graph_view.compact(graph, 60, Palette.DARK)]
        seven_day = next(line for line in lines if "7d" in _strip(line))
        assert "\x1b[2m‹\x1b[0m\x1b[38;2;232;228;222m" in seven_day

    @pytest.mark.parametrize("palette", [Palette.DARK, Palette.LIGHT, Palette.BASIC], ids=["dark", "light", "basic"])
    def test_without_its_colour_codes_the_page_is_the_plain_one(self, truecolor, palette):
        graph = _graph(_team(), _ultra(), coverage=_coverage(pending_until=NOW - 2 * DAY))
        coloured = [list_view.to_ansi(line) for line in graph_view.compact(graph, 80, palette)]
        assert any("\x1b[" in line for line in coloured)
        assert [_strip(line) for line in coloured] == _page(graph, 80)

    def test_no_color_wins_over_force_color(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setattr(printer, "_colors_enabled", None)
        lines = graph_view.compact(_graph(), 100, Palette.DARK)
        assert [list_view.to_ansi(line) for line in lines] == [line.plain for line in lines]


# -- The width property ---------------------------------------------------------

# The histories and widths every page is drawn at.
HISTORY_DAYS = (0, 1, 7, 8, 31, 63, 90, 200, 365, 400)
WIDTHS = range(40, 201)
# The most windows a page of the property holds: twelve accounts of 400 days.
_MAX_PAGE_WINDOWS = 12 * 2_166


def _account_windows(days: int) -> int:
    """The most windows one made-up account holds over ``days``, as
    :func:`_windows_for` counts them: a billing row, four weekly rows and a
    5-hour row."""
    def count(length: float) -> int:
        return max(1, int(days * DAY // length) + 1)

    return count(31 * DAY) + 4 * count(WEEK) + count(5 * H)


def _windows_for(days: int, length: float, end: float, rng: random.Random, *, rebuilt: bool = False,
                 reading: bool = False, history: float) -> tuple[Window, ...]:
    """Windows of ``length`` over ``days`` up to ``end``, the last one
    running; with ``rebuilt``, half of them rebuilt, and a quarter of such
    rows without a running window, as a 5-hour row whose reading names none."""
    count = max(1, int(days * DAY // length) + 1)
    start = end - count * length
    running = not (rebuilt and rng.random() < 0.25)
    windows = []
    for i in range(count):
        begin = start + i * length
        sent = rng.choice([0, rng.randrange(1, 2000), rng.randrange(1, 10**9), rng.randrange(1, 2 * 10**12)])
        complete = begin >= history and not (reading and begin > NOW - 2 * DAY) and rng.random() > 0.05
        windows.append(Window(begin, begin + length, sent, 0, 0, 0, complete, rebuilt and rng.random() < 0.5,
                              running and i == count - 1))
    return tuple(windows)


def _made_up_account(number: int, days: int, rng: random.Random, history: float, reading: bool) -> GraphAccount:
    """One made-up account of a kind picked by ``number``: Team, Ultra, a
    null 7d, or billing only; with one to three per-model rows, one with a
    21-character name; a long email, an alias and a tag on some; stale and
    fresh readings; rebuilt 5-hour windows with and without the gate."""
    kind = number % 4
    age = rng.choice([60.0, 3 * H, 3 * DAY])
    gate = rng.random() < 0.5

    def weekly(label: str) -> Series:
        windows = _windows_for(days, WEEK, RESET + rng.choice([0, 3 * H]), rng, history=history, reading=reading)
        return Series(label, windows, rng.uniform(0, 100), _iso(windows[-1].end), NOW - age)

    billing = Series("billing", _windows_for(days, 31 * DAY, NOW + 20 * DAY, rng, history=history, reading=reading))
    if kind == 3:
        series = AccountSeries(billing, "calendar", None, (), None)
    else:
        names = ["Fable", "Opus 4.8", "A model with 21 chars"][:rng.randint(1, 3)]
        five = None
        if kind != 1:
            windows = _windows_for(days, 5 * H, NOW + 2 * H, rng, rebuilt=True, history=history, reading=reading)
            five = Series("5h", windows, rng.uniform(0, 100), _iso(windows[-1].end), NOW - age, gate)
        series = AccountSeries(billing, "subscription", None if kind == 2 else weekly("7d"),
                               tuple(weekly(name) for name in names), five)
    email = "platform-engineering@acme-corporation.example" if number % 3 == 0 else f"user{number}@example.com"
    return GraphAccount(number, email, "dev" if number % 5 == 0 else None, "Acme" if number % 2 else None,
                        {"plan": {"tier": "default_claude_max_5x", "organizationType": "claude_team"},
                         "fetchedAt": NOW}, series)


def _made_up_graph(days: int, accounts: int) -> TokenGraph:
    # Sized before anything is built (rule 1 of the resource ruling).
    assert accounts * _account_windows(days) <= _MAX_PAGE_WINDOWS
    rng = random.Random(days * 100 + accounts)
    history = NOW - days * DAY
    reading = days % 2 == 1
    coverage = _coverage(history_from=history, models_from=history + DAY, pending_until=NOW - DAY if reading else None)
    graph = TokenGraph(tuple(_made_up_account(n, days, rng, history, reading) for n in range(1, accounts + 1)),
                       coverage, NOW)
    assert sum(len(row.windows) for a in graph.accounts for row in a.series.rows()) <= accounts * _account_windows(days)
    return graph


def _room(page: graph_view.Layout, figures: tuple[str, ...], columns: int) -> int:
    """The cells left for windows beside the labels and ``figures``."""
    return columns - (8 + page.label_width) - 2 - 7 * len(figures) - 5 * page.percent


@pytest.mark.parametrize("accounts", [1, 12])
@pytest.mark.parametrize("days", HISTORY_DAYS)
def test_every_page_fits_its_width(days, accounts):
    graph = _made_up_graph(days, accounts)
    longest = max(len([w for w in row.windows if not w.current])
                  for account in graph.accounts for row in account.series.rows())
    sets = [("peak", "last", "now"), ("peak", "now"), ("now",), ()]
    previous = None
    for columns in WIDTHS:
        lines = [line.plain for line in graph_view.compact(graph, columns, Palette.DARK)]
        assert all(cell_len(line) <= columns for line in lines), columns
        assert all(line == line.rstrip() for line in lines), columns
        page = graph_view.page_layout(graph, columns)
        assert {line.index("│") for line in _rows(lines)} == {page.rule}, columns
        # A smaller set of figures only while the next larger one leaves too few windows.
        fuller = sets[:sets.index(page.figures)]
        assert all(_room(page, figures, columns) < min(longest, 16) for figures in fuller), columns
        if previous is not None:
            # A wider page never loses a figure, and with the same ones never loses a cell.
            assert len(page.figures) >= len(previous.figures), columns
            if page.figures == previous.figures:
                assert page.area >= previous.area, columns
        previous = page
        assert lines == [line.plain for line in graph_view.compact(graph, columns, Palette.DARK)], columns


@pytest.mark.parametrize("columns", [40, 60, 100])
def test_a_cut_row_shows_its_newest_windows_after_the_mark(columns):
    # An account with every row, its 5-hour row without a running window,
    # as when its reading names none.
    made_up = _made_up_graph(400, 4)
    account = made_up.accounts[3]
    five_hour = account.series.five_hour
    idle = replace(five_hour, windows=tuple(w for w in five_hour.windows if not w.current))
    graph = replace(made_up, accounts=(replace(account, series=replace(account.series, five_hour=idle)),))
    page, wide = graph_view.page_layout(graph, columns), graph_view.page_layout(graph, 10_000)
    lines = [line.plain for line in graph_view.compact(graph, columns, Palette.DARK)]
    full_lines = [line.plain for line in graph_view.compact(graph, 10_000, Palette.DARK)]
    drawn = [row for row in graph.accounts[0].series.rows() if row.windows]
    assert [row.label for row in drawn][:2] == ["billing", "7d"] and drawn[-1].label == "5h"
    for row, short, full in zip(drawn, _rows(lines), _rows(full_lines), strict=True):
        past = len([w for w in row.windows if not w.current])
        cells = short[page.rule - page.area:page.rule]
        assert (cells[0] == "‹") is (past > page.area)
        # Uncut, every closed window left of the rule.
        newest = full[wide.rule - wide.area:wide.rule]
        assert len(newest.lstrip(" ")) == past
        if past > page.area:
            assert newest.endswith(cells[1:])
        else:
            assert cells.endswith(newest[len(newest) - past:] if past else "")
        # Right of the rule the running window, or a blank without one.
        for line, rule in ((short, page.rule), (full, wide.rule)):
            assert line[rule] == "│" and (line[rule + 1:rule + 2].strip() == "") is (row.now is None)


# -- The tall form ----------------------------------------------------------------


def _tall(graph=None, columns=100, palette=Palette.DARK) -> list[str]:
    return [line.plain for line in graph_view.tall(graph or _graph(_team()), columns, palette)]


def _clock(ts: float) -> str:
    return f"{datetime.fromtimestamp(ts):%H:%M}"


def _measure(lines: list[str], label: str) -> list[str]:
    """The four lines of the measure labelled ``label``: three of bars, then its dates."""
    at = next(i for i, line in enumerate(lines) if line[5:].startswith(label + " "))
    return lines[at:at + 4]


def _area(line: str) -> str:
    """The cells between a measure's axis and its rule."""
    return line[line.index("┤") + 1:line.index("│")]


def _dates(measure: list[str]) -> str:
    """The dates under a measure's windows, the cells left of its rule."""
    return measure[3][measure[0].index("┤") + 1:measure[3].index("│")]


def _after(line: str) -> str:
    """What follows a measure's rule: the running window's cell and the figures."""
    return line[line.index("│") + 1:]


def _tall_legend(lines: list[str]) -> str:
    """The prose after the last measure, unwrapped."""
    last = max(i for i, line in enumerate(lines) if "│" in line and line.startswith("     "))
    return " ".join(lines[last + 1:])


def _five_hours(starts: list[float]) -> GraphAccount:
    """An account whose 5h row has a closed window at each of ``starts`` and the running one."""
    windows = tuple(Window(start, start + 5 * H, 1 * M, 0, 0, 0, True, False, False) for start in starts)
    windows += (Window(NOW - H, NOW + 4 * H, 1 * M, 0, 0, 0, True, False, True),)
    return _account(five_hour=Series("5h", windows, 30.0, _iso(NOW + 4 * H), NOW - 60), billing=(5 * M,),
                    billing_incomplete=())


# Central European Time as a POSIX rule, the zone of the graph goldens.
CET = "CET-1CEST,M3.5.0,M10.5.0/3"


@pytest.fixture
def cet():
    """The local zone set to :data:`CET` for one test, restored after;
    skipped where ``time.tzset`` is missing, that is on Windows."""
    if not hasattr(time, "tzset"):
        pytest.skip("the time zone needs time.tzset")
    with pytest.MonkeyPatch.context() as zone:
        zone.setenv("TZ", CET)
        time.tzset()
        try:
            yield
        finally:
            zone.undo()
            time.tzset()


class TestTall:
    def test_the_mockup(self):
        billing = [_utc(2026, 10, 9, 6), _utc(2026, 11, 9, 6), _utc(2026, 12, 10, 6)]
        assert _tall() == [
            "Tokens this computer sent per window (input + cache): the use, not the limit",
            "  8  team@example.com  · Team",
            "     billing  3.6G ┤       ▃      │█  now 3.6G",
            "                   ┤       █      │█  last 2.9G",
            "                 0 ┤░      █      │█",
            f"{'':20}{_day(billing[0]):<7}{_day(billing[1]):<7}│{_day(billing[2])}",
            "     7d       1.1G ┤      ▅ █   ▄ │▅  now 940M  73%",
            "                   ┤    ▄ █ █ ▇ █ │█  last 910M",
            "                 0 ┤  ░ █ █ █ █ █ │█",
            f"{'':22}{_day(RESET - 7 * WEEK):<12}│{_day(RESET - WEEK)}",
            "     Fable    310M ┤      ▂ ▆ █ ▇ │▅  now 270M  99%",
            "                   ┤      █ █ █ █ │█  last 300M",
            "                 0 ┤    ░ █ █ █ █ │█",
            f"{'':24}{_day(RESET - 6 * WEEK):<10}│{_day(RESET - WEEK)}",
            "     5h       290M ┤              │█  now 290M  61%",
            "                   ┤              │█",
            "                 0 ┤              │█",
            f"{'':34}│{_clock(_utc(2026, 12, 20, 6, 20))}",
            "│ now: right of it the window still running. Columns: billing periods; weeks (7d",
            "and scoped windows share them); the 5h row shows only the window still running.",
            "Each measure is scaled to the peak on its axis.",
            f"░ began before the history ({_day(HISTORY)}; per model {_day(MODELS)}).",
            "Per-account figures are an estimate: each request is credited from cswap's",
            "switch log, and the server's usage reading wins where they disagree.",
        ]

    def test_a_window_fills_twenty_four_steps_of_the_peak_eight_a_line(self):
        # Each window sends k / 24 of the peak for k in 1, 8, 9, 16, 17 and 24;
        # the running one 12 / 24.
        sents = [k * 100 * M for k in (1, 8, 9, 16, 17, 24, 12)]
        top, middle, bottom, _under = _measure(_tall(_graph(_account(seven_day=_series("7d", sents, 50.0)))), "7d")
        assert [_area(line)[2:] for line in (top, middle, bottom)] == [
            "        ▁ █ ",
            "    ▁ █ █ █ ",
            "▁ █ █ █ █ █ ",
        ]
        assert [_after(line)[0] for line in (top, middle, bottom)] == [" ", "▄", "█"]
        assert top.split("┤")[0].split()[-1] == "2.4G" and bottom.split("┤")[0].split()[-1] == "0"

    def test_an_undrawn_window_and_one_that_sent_nothing_sit_on_the_lowest_line(self):
        # The window not drawn sets no scale: the running one is the peak.
        row = _series("7d", [5 * M, 9 * M, 0, 6 * M], 9.0, incomplete=(1,))
        top, middle, bottom, _under = _measure(_tall(_graph(_account(seven_day=row))), "7d")
        assert [_area(line)[-6:] for line in (top, middle, bottom)] == ["▄     ", "█     ", "█ ░ _ "]
        assert _after(top) == "█  now 6.0M   9%"

    def test_a_billing_period_takes_seven_cells_while_that_leaves_room_for_its_periods(self):
        # Two closed periods: seven cells each while two fit, else two.
        layouts = {columns: graph_view.tall_layout(_graph(_team()), columns) for columns in (51, 50, 48)}
        assert [(page.billing_cells, page.figures) for page in layouts.values()] == [(7, True), (2, True), (7, False)]
        assert [page.area for page in layouts.values()] == [14, 12, 14]
        billing = _measure(_tall(_graph(_team()), 50), "billing")
        assert [_area(line) for line in billing[:3]] == ["          ▃ ", "          █ ", "        ░ █ "]
        # Too close for its date, each period's goes.
        assert _dates(billing) == " " * 12

    def test_a_cut_billing_row_keeps_seven_cells_while_three_periods_show(self):
        # Five closed periods: the windows get the width less 33 columns, and
        # the ‹ of a cut row takes one period's cells.
        graph = _graph(_account(billing=(5 * M,) * 6, billing_incomplete=()))
        layouts = {columns: graph_view.tall_layout(graph, columns) for columns in (53, 54, 60, 61)}
        assert {columns: (page.billing_cells, page.area) for columns, page in layouts.items()} == {
            53: (2, 10), 54: (2, 10), 60: (2, 10), 61: (7, 28)}
        billing = _measure(_tall(graph, 61), "billing")
        assert _area(billing[2]) == "‹      █      █      █      "
        starts = [window.start for window in graph.accounts[0].series.billing.windows]
        assert _dates(billing) == " " * 7 + "".join(f"{_day(start):<7}" for start in starts[2:5])
        # Three closed periods keep seven cells where all three fit.
        three = _graph(_account(billing=(5 * M,) * 4, billing_incomplete=()))
        assert [graph_view.tall_layout(three, columns).billing_cells for columns in (53, 54)] == [2, 7]

    def test_dates_go_newest_first_a_blank_apart_and_before_the_rule(self):
        # Weeks from Oct 7 at noon UTC: the first week of a month carries its
        # date where it fits, Dec 2's runs into the rule.
        end = _utc(2026, 12, 23, 12)
        row = _series("7d", [k * M for k in range(1, 12)], 9.0, end=end)
        measure = _measure(_tall(_graph(_account(seven_day=row, billing=(5 * M,), billing_incomplete=()))), "7d")
        starts = [end - (11 - i) * WEEK for i in range(10)]
        assert _dates(measure) == f"{_day(starts[0]):<8}{_day(starts[4]):<12}"
        assert _after(measure[3]) == _day(end - WEEK)

    def test_the_first_5h_window_of_each_day_carries_its_date(self):
        starts = [_local(2026, 12, day, hour, 30) for day in (15, 16, 17, 18) for hour in (11, 12)]
        measure = _measure(_tall(_graph(_five_hours(starts))), "5h")
        # Dec 18's date would run into the rule, and Dec 16's into Dec 17's.
        assert _dates(measure) == f"{_day(starts[0]):<8}{_day(starts[4]):<8}"
        assert _after(measure[3]) == _clock(NOW - H)

    def test_the_day_a_5h_window_is_dated_by_is_the_local_one(self, cet):
        # In Central European Time a window opened at 23:30 UTC is the first
        # of the next day, and one opened at 10:00 UTC the second.
        starts = [_utc(2026, 12, day, hour, minute) for day in (15, 16, 17) for hour, minute in ((10, 0), (23, 30))]
        measure = _measure(_tall(_graph(_five_hours(starts))), "5h")
        # Dec 17's and Dec 18's dates would run into the rule, Dec 15's into Dec 16's.
        assert _dates(measure) == "  " + f"{_day(starts[1]):<10}"

    def test_a_row_whose_windows_share_one_day_dates_the_oldest(self):
        starts = [_local(2026, 12, 18, hour, 30) for hour in (0, 5, 10, 15)]
        assert _dates(_measure(_tall(_graph(_five_hours(starts))), "5h")) == f"{_day(starts[0]):<8}"

    def test_every_billing_period_carries_its_date_two_in_one_month_too(self):
        starts = [_local(2026, 10, 1), _local(2026, 10, 31), _local(2026, 11, 30), _local(2026, 12, 31)]
        billing = Series("billing", tuple(
            Window(start, end, 5 * M, 0, 0, 0, True, False, start <= NOW < end)
            for start, end in zip(starts, starts[1:])
        ))
        account = _account()
        measure = _measure(_tall(_graph(replace(account, series=replace(account.series, billing=billing)))), "billing")
        assert _dates(measure) == f"{_day(starts[0]):<7}{_day(starts[1]):<7}"

    def test_the_rule_carries_the_running_window_s_start_only_while_its_bounds_stand(self):
        rebuilt = _series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW + 2 * H, approximate=(1,))
        lines = _tall(_graph(_account(five_hour=rebuilt)))
        assert _after(_measure(lines, "5h")[3]) == ""
        assert _after(_measure(lines, "5h")[2]) == "░"
        confirmed = replace(rebuilt, rebuild_confirmed=True)
        lines = _tall(_graph(_account(five_hour=confirmed)))
        assert _after(_measure(lines, "5h ≈")[3]) == _clock(NOW - 3 * H)
        idle = _series("5h", [7 * M, 9 * M], 40.0, length=5 * H, end=NOW - H, running=False)
        assert _after(_measure(_tall(_graph(_account(five_hour=idle))), "5h")[3]) == ""
        # Confirmed, but a transcript is unread: no start, and no figure.
        unread = replace(confirmed, windows=(confirmed.windows[0], replace(confirmed.windows[1], complete=False)))
        lines = _tall(_graph(_account(five_hour=unread), coverage=_coverage(pending_until=NOW - H)))
        assert [_after(line) for line in _measure(lines, "5h")] == ["", "   last 7.0M", "░", ""]

    def test_the_figures_give_way_to_the_percentage_while_fewer_than_eight_windows_fit(self):
        sents = [(k % 8 + 1) * M for k in range(40)]
        graph = _graph(_account(seven_day=_series("7d", sents, 20.0), billing=(5 * M,), billing_incomplete=()))
        wide, narrow = graph_view.tall_layout(graph, 53), graph_view.tall_layout(graph, 52)
        assert (wide.figures, wide.area, narrow.figures) == (True, 16, False)
        top, middle, _bottom, _under = _measure(_tall(graph, 52), "7d")
        assert _after(top)[1:] == "  20%" and _after(middle)[1:] == ""
        top, middle, _bottom, _under = _measure(_tall(graph, 53), "7d")
        assert _after(top)[1:] == "  now 8.0M  20%" and _after(middle)[1:] == "  last 7.0M"

    def test_a_row_with_more_windows_than_fit_shows_the_newest_behind_a_mark_on_its_lowest_line(self):
        sents = [(k % 8 + 1) * M for k in range(40)]
        graph = _graph(_account(seven_day=_series("7d", sents, 20.0), billing=(5 * M,), billing_incomplete=()))
        lines = _tall(graph, 60)
        page = graph_view.tall_layout(graph, 60)
        top, middle, bottom, _under = _measure(lines, "7d")
        slots = page.area // 2
        lead = page.area - slots * 2
        assert _area(bottom)[lead] == "‹" and _area(top)[lead] == _area(middle)[lead] == " "
        # The newest closed windows, as on a page wide enough for all of them.
        whole = _measure(_tall(graph, 200), "7d")[2]
        assert _area(bottom)[lead + 2:] == _area(whole)[-(slots - 1) * 2:]
        assert "‹ older windows left out." in _tall_legend(lines)
        assert "‹" not in _tall_legend(_tall(graph, 200))

    def test_the_legend_says_each_measure_is_scaled_to_its_axis(self):
        legend = _tall_legend(_tall(_graph(_account(seven_day=_series("7d", [5 * M, 0, 6 * M], 9.0)))))
        assert "Each measure is scaled to the peak on its axis. _ nothing sent." in legend
        assert legend.endswith(ESTIMATE_NOTE)

    def test_every_account_and_the_still_reading_line(self):
        lines = _tall(_graph(_team(), _ultra(), coverage=_coverage(pending_until=NOW - 2 * DAY)))
        assert [line for line in lines if line[3:5] == "  " and "@" in line] == [
            "  8  team@example.com  · Team", " 14  ultra@example.com  · Ultra"]
        assert graph_view.STILL_READING in _tall_legend(lines)

    def test_bars_take_one_span_per_run(self, truecolor):
        lines = [list_view.to_ansi(line) for line in graph_view.tall(_graph(_team()), 100, Palette.DARK)]
        bottom = _measure([_strip(line) for line in lines], "7d")[2]
        coloured = lines[[_strip(line) for line in lines].index(bottom)]
        assert "\x1b[2m░\x1b[0m \x1b[38;2;232;228;222m█\x1b[0m" in coloured
        assert coloured.endswith("\x1b[2m│\x1b[0m\x1b[38;2;232;228;222m█\x1b[0m")

    @pytest.mark.parametrize("palette", [Palette.DARK, Palette.LIGHT, Palette.BASIC], ids=["dark", "light", "basic"])
    def test_without_its_colour_codes_the_tall_page_is_the_plain_one(self, truecolor, palette):
        graph = _graph(_team(), coverage=_coverage(pending_until=NOW - 2 * DAY))
        coloured = [list_view.to_ansi(line) for line in graph_view.tall(graph, 80, palette)]
        assert any("\x1b[" in line for line in coloured)
        assert [_strip(line) for line in coloured] == _tall(graph, 80)

    def test_a_tall_page_is_drawn_at_least_forty_columns_wide(self):
        assert _tall(_graph(_team()), 20) == _tall(_graph(_team()), 40)

    def test_a_label_of_wide_characters_keeps_the_axis_and_the_rule_in_their_columns(self):
        # Five characters of two cells each, beside "billing".
        graph = _graph(_account(scoped=[_series("模型名字五", [5 * M, 6 * M], 50.0)]))
        page = graph_view.tall_layout(graph, 100)
        measures = [line for line in _tall(graph) if line.startswith("     ") and "│" in line]
        assert page.label_width == 10 and len(measures) == 8
        assert {cell_len(line[:line.index("│")]) for line in measures} == {page.rule}
        assert {cell_len(line[:line.index("┤")]) for line in measures if "┤" in line} == {page.lead - 1}


def _reset_since(account: GraphAccount) -> GraphAccount:
    """``account`` with each window of its reading reset an hour ago, so no row shows a percentage."""
    series = account.series

    def passed(row: Series | None) -> Series | None:
        return replace(row, resets_at=_iso(NOW - H)) if row is not None else None

    return replace(account, series=replace(series, seven_day=passed(series.seven_day),
                                           scoped=tuple(map(passed, series.scoped)),
                                           five_hour=passed(series.five_hour)))


# Each kind of made-up account (_made_up_account), drawn alone: its number,
# and whether each window of its reading has reset since.
TALL_KINDS = {
    "no-5h": (1, False), "no-7d": (2, False), "billing-only": (3, False), "every-row": (4, False),
    "every-row-reset": (4, True),
}


@pytest.mark.parametrize(("number", "reset"), list(TALL_KINDS.values()), ids=list(TALL_KINDS))
@pytest.mark.parametrize("days", HISTORY_DAYS)
def test_every_tall_page_fits_its_width(days, number, reset):
    made_up = _made_up_graph(days, 4)
    account = made_up.accounts[number - 1]
    graph = replace(made_up, accounts=(_reset_since(account) if reset else account,))
    for columns in WIDTHS:
        lines = _tall(graph, columns)
        assert all(cell_len(line) <= columns for line in lines), columns
        assert all(line == line.rstrip() for line in lines), columns
        page = graph_view.tall_layout(graph, columns)
        measures = [line for line in lines if line.startswith("     ") and "│" in line]
        assert measures and {line.index("│") for line in measures} == {page.rule}, columns
        assert {line.index("┤") for line in measures if "┤" in line} == {page.lead - 1}, columns
        assert lines == _tall(graph, columns), columns
