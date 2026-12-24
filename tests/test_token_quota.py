"""Each per-model weekly limit in this computer's tokens (token_quota.py)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from claude_swap import token_quota, tokens
from claude_swap.token_quota import (
    BEFORE, LATE, UNCUT, UNREAD, WEIGHTS, Account, Row, Week, Weights,
)
from claude_swap.token_series import TokenIndex
from claude_swap.usage_readings import Point

H = 3600.0
DAY = 86400.0
WEEK = 7 * DAY
M = 1_000_000


def _utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


NOW = _utc(2026, 12, 20, 8, 40)
# The running week's end: a reset on the whole hour, two days ahead.
RESET = _utc(2026, 12, 22, 14)
FOLD = _utc(2026, 12, 12, 8)
FABLE = "claude-fable-5-1"


def _coverage(history_from=NOW - 60 * DAY, ingest_from=FOLD, models_from=None, pending_until=None) -> tokens.Coverage:
    return tokens.Coverage(NOW, pending_until, 0 if pending_until is None else 1, history_from, ingest_from,
                           models_from if models_from is not None else history_from)


def _request(sent_ts, inp=0, read=0, write=0, out=0, model=FABLE):
    return tokens._Request(sent_ts, sent_ts, "s", None, model, None, inp, read, write, out)


def _hourly(start, hours, per_hour, model=FABLE):
    """Hourly sums of ``per_hour`` input tokens from the hour that holds ``start``."""
    first = start // H * H
    return [(first + k * H, model, per_hour, 0, 0, 0) for k in range(hours)]


def _points(*readings) -> list[Point]:
    """Readings ``(ts, pct)`` of the running week."""
    return [Point(ts, pct, RESET) for ts, pct in readings]


class TestTheUnit:
    def test_the_standard_multipliers(self):
        assert WEIGHTS == Weights(input=1.0, cache_write=1.25, cache_read=0.1, output=5.0)

    def test_each_kind_weighs_its_multiplier_and_cache_counts_are_part_of_sent(self):
        assert token_quota.weighted(1000, 10, 600, 200) == pytest.approx(200 + 250 + 60 + 50)
        assert token_quota.weighted(1000, 0, 0, 0) == 1000
        assert token_quota.weighted(0, 3, 0, 0) == 15
        assert token_quota.weighted(1000, 10, 600, 200, Weights(1, 1, 1, 1)) == 1010


class TestWhichReading:
    def test_readings_go_in_time_order_until_a_whole_percent_falls(self):
        points = [Point(5, 41.0, RESET), Point(1, 20.0, RESET), Point(3, 30.5, RESET), Point(4, 30.1, RESET),
                  Point(6, 2.0, RESET), Point(7, 50.0, RESET)]
        # 30.5 and 30.1 are the same whole percent; the grant at 6 restarts the count.
        assert [p.ts for p in token_quota.usable(points)] == [1, 3, 4, 5]

    @pytest.mark.parametrize("closed, first, last, at", [
        # The running week cuts at its first reading once the requests kept one by one cover it.
        (False, FOLD + 1800, FOLD + 1900, FOLD + 1800),
        (False, FOLD - 1800, FOLD, FOLD),
        (False, FOLD - 1800, FOLD - 1, None),
        # A closed week cuts at a whole hour, wherever the fold line is.
        (True, FOLD + 1800, FOLD + 1800 + 1799, None),
        (True, FOLD + 1800, FOLD + 1800 + 1800, FOLD + H),
        (True, FOLD + H, FOLD + H, FOLD + H),
        (True, FOLD + 1, FOLD + 1, None),
    ])
    def test_the_moment_a_percent_is_cut_at(self, closed, first, last, at):
        assert token_quota.cut(first, last, FOLD, closed) == at

    def test_the_highest_percent_with_a_moment(self):
        points = [Point(FOLD + 10 * H + 600, 35.0, RESET), Point(FOLD + 11 * H + 60, 35.9, RESET),
                  Point(FOLD + 11 * H + 300, 60.0, RESET), Point(FOLD + 11 * H + 900, 99.0, RESET),
                  Point(FOLD + 11 * H + 1000, 100.0, RESET)]
        # 99 and 60 change before a whole hour; 35 stood across 11:00.
        assert token_quota.choose(points, FOLD, closed=True) == (35, FOLD + 11 * H)
        # While the week runs, its first reading of 99.
        assert token_quota.choose(points, FOLD, closed=False) == (99, FOLD + 11 * H + 900)

    def test_a_week_with_readings_but_no_moment_names_its_highest_percent(self):
        points = [Point(FOLD + 600, 25.0, RESET), Point(FOLD + 700, 70.0, RESET)]
        assert token_quota.choose(points, FOLD, closed=True) == (70, None)

    @pytest.mark.parametrize("pcts, chosen", [([19.99, 100.0], None), ([20.0], 20), ([99.99], 99), ([], None)])
    def test_only_whole_percents_from_20_to_99_count(self, pcts, chosen):
        points = [Point(FOLD + k * H, pct, RESET) for k, pct in enumerate(pcts)]
        result = token_quota.choose(points, FOLD, closed=False)
        assert (result[0] if result else None) == chosen


def _index(requests=(), cells=()) -> TokenIndex:
    return TokenIndex(list(requests), list(cells), FOLD)


class TestAWeek:
    def test_a_week_runs_from_its_start_up_to_but_not_at_its_end(self):
        end = RESET - WEEK
        assert not token_quota.week(end - WEEK, end, end, [], _index(), "fable", _coverage(), 0.0).current
        assert token_quota.week(end, RESET, end, [], _index(), "fable", _coverage(), 0.0).current

    def test_its_figure_is_the_weighted_tokens_to_the_moment_per_server_percent(self):
        start = RESET - WEEK
        index = _index([
            _request(start + H, inp=1000, read=8000, write=400, out=100),
            _request(start + 2 * H, inp=500, read=4000, out=60),
            # Another model, and a request after the moment.
            _request(start + 3 * H, inp=7777, model="claude-opus-5-5"),
            _request(start + 5 * H, inp=9999),
        ])
        week = token_quota.week(start, RESET, NOW, _points((start + 4 * H, 25.0)), index, "fable", _coverage(), 0.0)
        weighted = 1500 + 400 * 1.25 + 12000 * 0.1 + 160 * 5
        assert week == Week(start, RESET, True, 25, start + 4 * H, pytest.approx(weighted * 100 / 25))

    def test_a_closed_week_before_the_fold_line_is_cut_at_a_whole_hour_of_the_hourly_sums(self):
        end = RESET - 2 * WEEK
        start = end - WEEK
        index = _index(cells=_hourly(start, 30, 1000))
        points = [Point(start + 20 * H + 120, 30.0, end), Point(start + 21 * H + 120, 30.0, end)]
        week = token_quota.week(start, end, NOW, points, index, "fable", _coverage(), 0.0)
        # The hour that holds the start counts, as for every window that starts before the fold line.
        assert (week.pct, week.at, week.current) == (30, start + 21 * H, False)
        assert week.value == pytest.approx(21 * 1000 * 100 / 30)

    def test_a_week_with_no_reading_from_20_to_99_has_no_figure(self):
        start = RESET - WEEK
        week = token_quota.week(start, RESET, NOW, _points((start + H, 12.0)), _index(), "fable", _coverage(), 0.0)
        assert week == Week(start, RESET, True)

    def test_a_week_whose_readings_cannot_be_cut_is_not_counted(self):
        end = RESET - WEEK
        start = end - WEEK
        points = [Point(start + 600, 40.0, end), Point(start + 700, 41.0, end)]
        week = token_quota.week(start, end, NOW, points, _index(), "fable", _coverage(), 0.0)
        assert week == Week(start, end, False, 41, cause=UNCUT)

    def test_a_week_that_starts_before_the_readings_read_is_not_counted(self):
        start = RESET - WEEK
        points = _points((start + H, 50.0))
        week = token_quota.week(start, RESET, NOW, points, _index(), "fable", _coverage(), start + 1)
        assert week == Week(start, RESET, True, cause=LATE)
        assert token_quota.week(start, RESET, NOW, points, _index(), "fable", _coverage(), start).pct == 50

    @pytest.mark.parametrize("coverage, cause", [
        (_coverage(history_from=NOW - 10 * DAY), BEFORE),
        # Before the fold line the per-model sums start at modelsFrom.
        (_coverage(models_from=NOW - 11 * DAY), BEFORE),
        (_coverage(pending_until=NOW - DAY), UNREAD),
    ], ids=["history", "models", "unread"])
    def test_a_week_whose_sum_is_not_final_says_why(self, coverage, cause):
        end = RESET - WEEK
        start = end - WEEK
        # Cut after the fold line, so that only a read back to the start makes the sum final.
        points = [Point(end - 3 * H, 50.0, end), Point(end - 2 * H, 50.0, end)]
        week = token_quota.week(start, end, NOW, points, _index(), "fable", coverage, 0.0)
        assert (week.pct, week.at, week.value, week.cause) == (50, end - 3 * H, None, cause)

    def test_a_closed_week_that_ended_by_the_fold_line_counts_while_files_are_unread(self):
        end = FOLD - WEEK
        points = [Point(end - 3 * H, 50.0, end), Point(end - H, 50.0, end)]
        week = token_quota.week(end - WEEK, end, NOW, points, _index(), "fable",
                                _coverage(pending_until=NOW - DAY), 0.0)
        assert week.value == 0 and week.cause is None

    def test_a_week_is_summed_from_the_hour_that_holds_its_start_wherever_the_fold_line_is(self):
        start = _utc(2026, 11, 29, 14, 30)
        end = start + WEEK
        points = [Point(start + 2 * H, 50.0, end), Point(start + 3 * H, 50.0, end)]
        # 5,000 tokens sent ten minutes before the start, 1,000 ten minutes after.
        before, after = _request(start - 600, inp=5000), _request(start + 600, inp=1000)
        figures = []
        for fold, requests, cells in (
            # Before the fold line reaches the start, the requests are kept one by one;
            (_utc(2026, 11, 29, 14), [before, after], []),
            # after, the hour that holds the start is one hourly sum.
            (_utc(2026, 11, 30), [], [(_utc(2026, 11, 29, 14), FABLE, 6000, 0, 0, 0)]),
        ):
            coverage = _coverage(ingest_from=fold)
            week = token_quota.week(start, end, NOW, points, TokenIndex(requests, cells, fold), "fable",
                                    coverage, 0.0)
            figures.append((week.at, week.value))
        # Cut at 17:00, the first whole hour the 50 % stood at.
        assert figures == [(start + 2 * H + 1800, 6000 * 100 / 50)] * 2


class TestAccountWeeks:
    def test_a_reading_joins_the_week_its_reset_ends_within_a_minute(self):
        bounds = [(RESET - 2 * WEEK, RESET - WEEK), (RESET - WEEK, RESET)]
        index = _index(cells=_hourly(RESET - 2 * WEEK, 10, 100))
        points = [
            # The first week's two readings, a minute either side; together they stand across a whole hour.
            Point(RESET - WEEK - 5 * DAY + 600, 40.0, RESET - WEEK + 60),
            Point(RESET - WEEK - 5 * DAY + H + 600, 40.0, RESET - WEEK - 60),
            # A minute and a second off either side of a week's end, and one taken at its own reset.
            Point(RESET - WEEK - 5 * DAY + 2 * H, 90.0, RESET - WEEK - 61),
            Point(RESET - WEEK - 5 * DAY + 3 * H, 90.0, RESET - WEEK - 61),
            Point(RESET - 6 * DAY, 90.0, RESET + 61),
            Point(RESET, 90.0, RESET),
        ]
        first, running = token_quota.account_weeks(bounds, points, index, "fable", _coverage(), NOW, 0.0)
        assert (first.pct, first.at, first.current) == (40, RESET - WEEK - 5 * DAY + H, False)
        assert first.value == pytest.approx(1000 * 100 / 40)
        assert running == Week(RESET - WEEK, RESET, True)


class TestSummary:
    @staticmethod
    def _weeks(*values, running=None):
        weeks = [Week(k * WEEK, (k + 1) * WEEK, value=v) for k, v in enumerate(values)]
        weeks.append(Week(len(values) * WEEK, (len(values) + 1) * WEEK, True, value=running))
        return weeks

    def test_median_and_last_of_the_closed_weeks_counted_above_zero(self):
        weeks = self._weeks(10.0, None, 0.0, 30.0, 20.0, running=99.0)
        assert token_quota.summary(weeks) == (20.0, 20.0, None)

    def test_change_needs_three_weeks_before_the_last(self):
        assert token_quota.summary(self._weeks(10.0, 20.0, 16.0))[2] is None
        median, last, change = token_quota.summary(self._weeks(10.0, 20.0, 30.0, 16.0))
        assert (median, last, change) == (18.0, 16.0, pytest.approx(16.0 / 20.0 - 1))

    def test_a_row_with_no_counted_week(self):
        assert token_quota.summary(self._weeks(None, 0.0, running=5.0)) == (None, None, None)


def _plan(label: str) -> dict:
    tiers = {"Team": {"tier": "default_claude_max_5x", "organizationType": "claude_team"},
             "Ultra": {"tier": "default_claude_max_20x", "organizationType": "claude_max",
                       "planDisplayName": "Ultra"}}
    return {"plan": tiers[label], "fetchedAt": NOW}


def _reading(pct=50.0, reset=RESET, name="Fable") -> dict:
    window = {"name": name, "pct": pct}
    if reset is not None:
        window["resets_at"] = _iso(reset)
    return {"seven_day": {"pct": 10.0, "resets_at": _iso(reset or RESET)}, "scoped": [window]}


class TestAccountRows:
    def test_a_row_per_window_the_stored_reading_names_then_per_window_recorded(self):
        tag = "t1"
        usage = {"scoped": [{"name": "Opus 4.8", "pct": 30.0, "resets_at": _iso(RESET)},
                            {"name": "Fable", "pct": 60.0, "resets_at": _iso(RESET - 3 * H)}]}
        points = {(tag, "Sonnet"): [Point(NOW - DAY, 40.0, RESET)], (tag, "Fable"): [],
                  ("other", "Haiku"): [Point(NOW - DAY, 40.0, RESET)]}
        account = Account(3, tag, _plan("Team"), usage, NOW - H, _index())
        rows = token_quota.account_rows(account, points, _coverage(), NOW, NOW - 3 * WEEK, 0.0)
        assert [name for name, _row in rows] == ["Opus 4.8", "Fable", "Sonnet"]
        (_, opus), (_, fable), (_, sonnet) = rows
        assert [w.end for w in fable.weeks] == [RESET - 3 * H - k * WEEK for k in (3, 2, 1, 0)]
        assert (opus.number, opus.plan, opus.now, fable.now, sonnet.now) == (3, "Team", 30.0, 60.0, None)
        # The stored reading counts as a reading of its week, taken when it was fetched.
        assert (opus.weeks[-1].pct, opus.weeks[-1].at) == (30, NOW - H)

    def test_without_a_stored_reset_the_newest_recorded_one_places_the_weeks(self):
        points = {("t", "Fable"): [Point(NOW - 9 * DAY, 30.0, RESET - 2 * WEEK + 20),
                                   Point(NOW - 2 * DAY, 25.0, RESET - 30)]}
        # A stored percentage without a reset names no week: no percentage now, and no reading of the week.
        account = Account(1, "t", None, _reading(pct=30.0, reset=None), NOW - H, _index())
        [(name, row)] = token_quota.account_rows(account, points, _coverage(), NOW, NOW - WEEK, 0.0)
        assert (name, row.plan, row.now) == ("Fable", None, None)
        assert [w.end for w in row.weeks] == [RESET - 30 - WEEK, RESET - 30]
        assert row.weeks[-1].pct == 25

    def test_a_window_with_no_reset_anywhere_has_no_row(self):
        account = Account(1, "t", None, _reading(reset=None), NOW, _index())
        assert token_quota.account_rows(account, {}, _coverage(), NOW, NOW - WEEK, 0.0) == []

    @pytest.mark.parametrize("reset", [NOW - 60, NOW])
    def test_the_percentage_now_only_while_its_reset_lies_ahead(self, reset):
        account = Account(1, "t", None, _reading(pct=77.0, reset=reset), NOW - H, _index())
        [(_name, row)] = token_quota.account_rows(account, {}, _coverage(), NOW, NOW - WEEK, 0.0)
        assert row.now is None and row.weeks[-1].current

    def test_a_stored_reading_without_its_fetch_time_is_no_reading_of_its_week(self):
        # UsageStore.entries gives no fetch time for a row whose fetchedAt is not a number.
        account = Account(1, "t", None, _reading(pct=50.0), None, _index())
        [(_name, row)] = token_quota.account_rows(account, {}, _coverage(), NOW, NOW - WEEK, 0.0)
        assert row.now == 50.0 and row.weeks[-1] == Week(RESET - WEEK, RESET, True)

    def test_a_stored_window_that_is_not_an_object_or_has_no_name_is_left_out(self):
        usage = {"scoped": ["Fable", {"name": "Fable", "pct": 40.0, "resets_at": _iso(RESET)}, {"pct": 3.0}]}
        account = Account(1, "t", None, usage, NOW - H, _index())
        rows = token_quota.account_rows(account, {}, _coverage(), NOW, NOW - WEEK, 0.0)
        assert [(name, row.now) for name, row in rows] == [("Fable", 40.0)]

    def test_windows_only_the_recorded_readings_name_follow_by_name(self):
        # Seven names, so that a set's own order is this one only by a rare chance.
        recorded = ["Sonnet", "Haiku", "Zephyr", "Mythos", "Aurora", "Kestrel", "Lumen", "Opus 4.8"]
        points = {("t", name): [Point(NOW - DAY, 40.0, RESET)] for name in recorded}
        usage = {"scoped": [{"name": "Opus 4.8", "pct": 30.0, "resets_at": _iso(RESET)}]}
        account = Account(1, "t", None, usage, NOW - H, _index())
        rows = token_quota.account_rows(account, points, _coverage(), NOW, NOW - WEEK, 0.0)
        assert [name for name, _row in rows] == [
            "Opus 4.8", "Aurora", "Haiku", "Kestrel", "Lumen", "Mythos", "Sonnet", "Zephyr",
        ]

    def test_a_closed_week_keeps_its_figure_once_the_stored_reading_moves_on(self):
        end = RESET - WEEK
        start = end - WEEK
        index = _index(cells=_hourly(start, 30, 1000))
        # 45 % recorded at start + 10:50; the recorder skipped the unchanged 45 % fetched at start + 11:20.
        points = {("t", "Fable"): [Point(start + 10 * H + 3000, 45.0, end)]}
        stored = Account(1, "t", None, _reading(pct=45.0, reset=end), start + 11 * H + 1200, index)
        # The next fetch, in the running week, replaces the stored reading.
        fetched = Account(1, "t", None, _reading(pct=3.0, reset=RESET), NOW - H, index)
        closed = []
        for account in (stored, fetched):
            [(_name, row)] = token_quota.account_rows(account, points, _coverage(), NOW, NOW - 2 * WEEK, 0.0)
            closed.append(next(week for week in row.weeks if week.end == end))
        assert closed == [Week(start, end, False, 45, cause=UNCUT)] * 2


def _row_values(row: Row) -> list:
    return [w.value for w in row.weeks]


class TestBlocks:
    @staticmethod
    def _account(number, plan, per_hour, tag=None, name="Fable", running=1):
        """An account whose readings stood at 50 % across a whole hour of each of
        four closed weeks and the running one, its use ``per_hour`` an hour,
        ``running`` times that in the running week."""
        tag = tag or f"tag-{number}"
        weeks = [(RESET - (k + 1) * WEEK, RESET - k * WEEK) for k in range(4, -1, -1)]
        points = []
        for start, end in weeks:
            points += [Point(start + 10 * H + 60, 50.0, end), Point(start + 11 * H + 60, 50.0, end)]
        cells = [cell for start, _end in weeks for cell in _hourly(start, 11, per_hour)]
        requests = [_request(start + h * H + 1, inp=per_hour * (running if end == RESET else 1))
                    for start, end in weeks if start >= FOLD for h in range(11)]
        account = Account(number, tag, _plan(plan) if plan else None, _reading(name=name), NOW - H,
                          TokenIndex(requests, [c for c in cells if c[0] < FOLD], FOLD))
        return account, {(tag, name): points}

    def _blocks(self, specs, drawn=None):
        accounts, points = [], {}
        for spec in specs:
            account, own = self._account(*spec)
            accounts.append(account)
            points.update(own)
        return token_quota.blocks(accounts, points, _coverage(), NOW, NOW - 5 * WEEK, 0.0, drawn)

    def test_rows_grouped_by_plan_in_the_order_of_their_first_account(self):
        [block] = self._blocks([(1, "Team", 100), (2, "Ultra", 300), (3, "Team", 100), (4, None, 100)])
        assert block.name == "Fable"
        assert [(row.number, row.plan) for row in block.rows] == [(1, "Team"), (3, "Team"), (2, "Ultra"),
                                                                   (4, None)]
        # The 50 % reading is cut at 11:00, the hour that holds the start counted: 11 hours.
        assert block.rows[0].median == pytest.approx(11 * 100 * 2)
        assert block.scales == {"Team": pytest.approx(2200), "Ultra": pytest.approx(6600),
                                None: pytest.approx(2200)}

    @pytest.mark.parametrize("base, third, marked", [(100, 150, False), (100, 151, True), (150, 100, False),
                                                     (150, 99, True)])
    def test_an_account_more_than_one_and_a_half_times_from_its_plan_s_median_is_marked(self, base, third, marked):
        [block] = self._blocks([(1, "Team", base), (2, "Team", base), (3, "Team", third)])
        assert [row.marked for row in block.rows] == [False, False, marked]
        assert block.scales["Team"] == pytest.approx(22 * (base if marked else max(base, third)))

    def test_the_running_week_counts_toward_its_plan_s_scale(self):
        [block] = self._blocks([(1, "Team", 100, None, "Fable", 4), (2, "Team", 100)])
        # Eleven hours to the 50 % reading of the running week, at 400 an hour.
        assert block.rows[0].weeks[-1].value == pytest.approx(11 * 400 * 2)
        assert block.scales == {"Team": pytest.approx(11 * 400 * 2)}

    def test_marks_need_three_medians_of_one_plan(self):
        [block] = self._blocks([(1, "Team", 100), (2, "Team", 400), (3, "Ultra", 100), (4, None, 100),
                                (5, None, 100), (6, None, 900)])
        assert not any(row.marked for row in block.rows)

    def test_a_filter_changes_no_mark_and_no_scale(self):
        everyone = [(1, "Team", 100), (2, "Team", 100), (3, "Team", 400), (4, "Ultra", 300)]
        [whole] = self._blocks(everyone)
        [named] = self._blocks(everyone, drawn={3})
        assert [row.number for row in named.rows] == [3] and named.rows[0].marked
        assert named.scales == whole.scales and named.rows[0] == whole.rows[2]
        assert self._blocks(everyone, drawn={9}) == ()

    def test_a_block_per_window_in_the_order_accounts_first_name_them(self):
        blocks = self._blocks([(1, "Team", 100, "a", "Opus 4.8"), (2, "Team", 100, "b", "Fable"),
                               (3, "Team", 100, "c", "Opus 4.8")])
        assert [(block.name, [row.number for row in block.rows]) for block in blocks] == [
            ("Opus 4.8", [1, 3]), ("Fable", [2]),
        ]
        assert [block.name for block in self._blocks([(1, "Team", 100, "a", "Opus 4.8"),
                                                      (2, "Team", 100, "b", "Fable")], drawn={2})] == ["Fable"]
