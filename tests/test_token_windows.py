"""The spans behind the token figures of cswap list (token_windows.py)."""

from __future__ import annotations

import calendar
import time
from datetime import datetime, timedelta, timezone

import pytest

from claude_swap import token_windows
from claude_swap.tokens import Count, Span

DAY = 86400.0
WEEK = 7 * DAY


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


# Time zones as POSIX rules, so no tz database is needed: Zurich changes its
# clocks, Kolkata does not.
ZURICH = "CET-1CEST,M3.5.0,M10.5.0/3"
KOLKATA = "IST-5:30"
LOS_ANGELES = "PST8PDT,M3.2.0,M11.1.0"
NEPAL = "NPT-5:45"
NEWFOUNDLAND = "NST3:30NDT,M3.2.0,M11.1.0"
# Its clocks jump from 00:00 to 01:00 on Sunday Sep 6 2026: that date has no local midnight.
MISSING_MIDNIGHT = "XST4XDT,M9.1.0/0,M4.1.0/0"
# Lord Howe moves its clocks by half an hour: local midnight is a whole UTC hour in summer only.
LORD_HOWE = "<+1030>-10:30<+11>-11,M10.1.0,M4.1.0"


@pytest.fixture
def local_zone():
    """Pin the local time zone for one test (``pin(spec)``), restored after."""
    if not hasattr(time, "tzset"):
        pytest.skip("no time.tzset")
    with pytest.MonkeyPatch.context() as zone:
        def pin(spec: str) -> None:
            zone.setenv("TZ", spec)
            time.tzset()

        try:
            yield pin
        finally:
            zone.undo()
            time.tzset()


class TestWindowStart:
    def test_an_open_window_starts_a_length_before_its_reset(self):
        now = 1_800_000_000.0
        window = {"pct": 40.0, "resets_at": _iso(now + 3600 + 0.371)}
        assert token_windows.window_start(window, token_windows.FIVE_HOUR_S, now - 60, now) == pytest.approx(now + 3600 - 5 * 3600)

    def test_jitter_is_rounded_away(self):
        now = 1_800_000_000.0
        start = token_windows.window_start({"pct": 1.0, "resets_at": _iso(now + 3599.6)}, 3600, now, now)
        assert start == now  # 3599.6 rounds to 3600

    def test_a_passed_reset_gives_no_figure(self):
        now = 1_800_000_000.0
        assert token_windows.window_start({"pct": 40.0, "resets_at": _iso(now - 1)}, 3600, now - 7200, now) is None

    def test_no_window_open_counts_since_a_fresh_reading(self):
        now = 1_800_000_000.0
        assert token_windows.window_start({"pct": 0.0}, token_windows.FIVE_HOUR_S, now - 600, now) == now - 600

    def test_no_window_open_but_a_stale_reading_gives_no_figure(self):
        now = 1_800_000_000.0
        assert token_windows.window_start({"pct": 0.0}, token_windows.FIVE_HOUR_S, now - 6 * 3600, now) is None

    @pytest.mark.parametrize("window", [None, {"pct": None}, {"pct": 12.0}, {"pct": 0.0, "resets_at": "garbage"}])
    def test_nothing_to_go_on_gives_no_figure(self, window):
        now = 1_800_000_000.0
        if window and window.get("resets_at") == "garbage":
            # Unreadable reset, pct 0 and a fresh reading: counts since the reading.
            assert token_windows.window_start(window, 3600, now - 10, now) == now - 10
            return
        assert token_windows.window_start(window, 3600, now - 10, now) is None


@pytest.mark.parametrize("name, fragment", [
    ("Fable", "fable"), ("Opus 4.8", "opus-4-8"), ("  Sonnet 4.5 ", "sonnet-4-5"),
])
def test_model_fragment(name, fragment):
    assert token_windows.model_fragment(name) == fragment


def test_the_fragment_selects_the_model_family_only():
    assert token_windows.model_fragment("Fable") in "claude-fable-5-1"
    assert token_windows.model_fragment("Opus 4.8") not in "claude-opus-5-5"


class TestPeriodStart:
    def _utc(self, *args) -> float:
        return datetime(*args, tzinfo=timezone.utc).timestamp()

    def test_anniversary_this_month_when_it_has_passed(self):
        anchor = self._utc(2026, 3, 14, 7, 30)
        now = self._utc(2026, 12, 20, 12, 0)
        start, label = token_windows.period_start(anchor, None, now)
        assert (start, label) == (self._utc(2026, 12, 14, 7, 0), "subscription")

    def test_previous_month_when_the_anniversary_is_still_ahead(self):
        anchor = self._utc(2026, 3, 14, 7, 30)
        now = self._utc(2026, 12, 3, 12, 0)
        start, _label = token_windows.period_start(anchor, None, now)
        assert start == self._utc(2026, 11, 14, 7, 0)

    def test_january_falls_back_to_december(self):
        anchor = self._utc(2026, 3, 20, 0, 0)
        now = self._utc(2027, 1, 5, 0, 0)
        start, _label = token_windows.period_start(anchor, None, now)
        assert start == self._utc(2026, 12, 20, 0, 0)

    @pytest.mark.parametrize("year, month, last", [(2026, 2, 28), (2028, 2, 29), (2026, 4, 30)])
    def test_a_31st_anchor_clamps_to_the_month_end(self, year, month, last):
        anchor = self._utc(2025, 10, 31, 9, 0)
        now = self._utc(year, month, last, 23, 0)
        start, _label = token_windows.period_start(anchor, None, now)
        assert start == self._utc(year, month, last, 9, 0)

    @pytest.mark.parametrize("zone, now, day, start", [
        (ZURICH, (2026, 12, 11, 12), 11, (2026, 12, 11)),
        (KOLKATA, (2026, 12, 11, 12), 20, (2026, 11, 20, 0, 30)),  # +5:30: the next whole hour
        (ZURICH, (2026, 12, 31, 12), None, (2026, 12, 1)),
        (ZURICH, (2026, 4, 15, 12), 31, (2026, 3, 31)),
        (ZURICH, (2026, 3, 30, 12), None, (2026, 3, 1)),
        (ZURICH, (2026, 11, 10, 12), 15, (2026, 10, 15)),
        (LOS_ANGELES, (2026, 11, 20, 12), None, (2026, 11, 1)),
        (LOS_ANGELES, (2026, 3, 20, 12), 5, (2026, 3, 5)),
    ], ids=["same-day", "still-ahead", "calendar-on-the-31st", "clamped", "zurich-spring", "zurich-autumn",
            "los-angeles-autumn", "los-angeles-spring"])
    def test_a_setting_or_calendar_period_starts_at_local_midnight(self, local_zone, zone, now, day, start):
        local_zone(zone)
        begun, label = token_windows.period_start(None, day, datetime(*now).timestamp())
        assert label == ("setting" if day is not None else "calendar")
        assert begun == datetime(*start).timestamp()

    def test_the_period_changes_at_the_anniversary_hour(self):
        anchor = self._utc(2026, 7, 13, 12, 9, 19)
        start, _label = token_windows.period_start(anchor, None, self._utc(2026, 12, 13, 12, 5))
        assert start == self._utc(2026, 12, 13, 12, 0)

    def test_an_anchor_within_the_current_hour_starts_the_period_there(self):
        anchor = self._utc(2026, 12, 10, 20, 10)
        assert token_windows.period_start(anchor, None, self._utc(2026, 12, 10, 20, 5)) == (
            self._utc(2026, 12, 10, 20, 0), "subscription")

    @pytest.mark.parametrize("day, label", [(None, "calendar"), (20, "setting")])
    def test_a_subscription_that_has_not_begun_is_not_an_anchor(self, day, label):
        anchor = self._utc(2026, 12, 25, 10, 0)
        _start, used = token_windows.period_start(anchor, day, self._utc(2026, 12, 10, 20, 0))
        assert used == label

    @pytest.mark.parametrize("zone, minutes", [(KOLKATA, 30), ("NPT-5:45", 45), (ZURICH, 0)])
    def test_a_local_midnight_inside_an_hour_starts_the_period_at_the_next_whole_hour(self, local_zone, zone, minutes):
        local_zone(zone)
        start, _label = token_windows.period_start(None, None, datetime(2026, 12, 11, 12).timestamp())
        assert start == datetime(2026, 12, 1, 0, minutes).timestamp()
        assert start % 3600 == 0

    def test_the_subscription_anchor_wins_over_the_setting(self):
        anchor = self._utc(2026, 3, 14, 0, 0)
        _start, label = token_windows.period_start(anchor, 20, self._utc(2026, 12, 20))
        assert label == "subscription"


def _month_before(year: int, month: int) -> tuple[int, int]:
    return (year, month - 1) if month > 1 else (year - 1, 12)


def _anniversary_a_month_before(anchor_ts: float, start: float) -> float:
    """The anchor's UTC day and time in the month before ``start``'s,
    clamped to that month's length and floored to the hour."""
    first = datetime.fromtimestamp(start, tz=timezone.utc)
    year, month = _month_before(first.year, first.month)
    anchor = datetime.fromtimestamp(anchor_ts, tz=timezone.utc)
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day).timestamp() // 3600 * 3600


def _local_midnight_a_month_before(day: int | None, start: float) -> float:
    """Local midnight of ``day`` (the 1st when None) in the month before
    ``start``'s local month, clamped, raised to the next whole hour."""
    first = datetime.fromtimestamp(start)
    year, month = _month_before(first.year, first.month)
    midnight = datetime(year, month, min(day or 1, calendar.monthrange(year, month)[1])).timestamp()
    return -(-midnight // 3600) * 3600


# Subscriptions that began before the walk: days 1, 15 and 28 to 31 and
# Feb 28, each at three times of day.
_ANCHORS_BEFORE = [
    _utc(2025, month, day, hour, minute)
    for month, day in ((1, 1), (1, 15), (1, 28), (1, 29), (1, 30), (1, 31), (2, 28))
    for hour, minute in ((0, 0), (9, 30), (23, 55))
]
# Subscriptions that begin during it, so their first period is one of its turns.
_ANCHORS_DURING = [
    _utc(2026, 3, 31, 10, 20), _utc(2026, 7, 15, 23, 55), _utc(2026, 8, 29, 9, 30), _utc(2026, 12, 1, 0, 20),
    _utc(2027, 1, 30, 0, 0), _utc(2027, 2, 28, 9, 30), _utc(2027, 5, 31, 23, 55),
]


class TestPeriodBounds:
    """The billing period before the current one (``period_bounds``)."""

    @pytest.mark.parametrize("anchor, now, previous, start", [
        ((2026, 3, 14, 7, 30), (2026, 12, 20, 12), (2026, 11, 14, 7), (2026, 12, 14, 7)),
        ((2025, 10, 31, 9), (2026, 3, 15), (2026, 1, 31, 9), (2026, 2, 28, 9)),
        ((2025, 10, 31, 9), (2026, 3, 31, 23), (2026, 2, 28, 9), (2026, 3, 31, 9)),
        ((2025, 10, 31, 9), (2028, 3, 31, 23), (2028, 2, 29, 9), (2028, 3, 31, 9)),
        ((2025, 10, 31, 9), (2026, 5, 15), (2026, 3, 31, 9), (2026, 4, 30, 9)),
        ((2024, 2, 29, 10), (2027, 3, 10), (2027, 1, 29, 10), (2027, 2, 28, 10)),
        ((2026, 3, 20), (2027, 1, 5), (2026, 11, 20), (2026, 12, 20)),
        ((2025, 1, 1, 0, 30), (2026, 12, 15), (2026, 11, 1), (2026, 12, 1)),
        ((2025, 1, 1, 0, 30), (2027, 1, 1, 0, 10), (2026, 12, 1), (2027, 1, 1)),
        ((2025, 6, 10, 8, 55), (2026, 12, 10, 8, 40), (2026, 11, 10, 8), (2026, 12, 10, 8)),
        ((2026, 1, 31, 23, 30), (2026, 3, 1), (2026, 1, 31, 23), (2026, 2, 28, 23)),
    ], ids=["anniversary", "31st-feb", "31st-mar", "31st-leap", "31st-apr", "feb-29", "january",
            "first-of-month", "new-year", "later-this-hour", "31st-late-utc"])
    def test_a_subscription_period_and_the_one_before_it(self, request, anchor, now, previous, start):
        # The anniversary is a UTC time: neither the local zone nor the setting moves it.
        expected = (_utc(*previous), _utc(*start), "subscription")
        zones = [None, ZURICH, KOLKATA, LOS_ANGELES] if hasattr(time, "tzset") else [None]
        for zone in zones:
            if zone is not None:
                request.getfixturevalue("local_zone")(zone)
            for day in (None, 20):
                assert token_windows.period_bounds(_utc(*anchor), day, _utc(*now)) == expected, (zone, day)

    @pytest.mark.parametrize("day", [None, 20], ids=["calendar", "setting"])
    def test_a_subscription_in_its_first_period_takes_the_month_before_it_began(self, local_zone, day):
        # Not the setting's or the calendar's stretch before it began: a month
        # by the same anniversary.
        local_zone(ZURICH)
        created = _utc(2026, 12, 5, 10, 20)
        assert token_windows.period_bounds(created, day, _utc(2026, 12, 12)) == (
            _utc(2026, 11, 5, 10), _utc(2026, 12, 5, 10), "subscription")

    @pytest.mark.parametrize("created, now, previous", [
        ((2026, 3, 31, 10, 20), (2026, 4, 5), (2026, 2, 28, 10)),
        ((2028, 3, 30, 23, 55), (2028, 4, 1), (2028, 2, 29, 23)),
        ((2027, 1, 15, 0, 30), (2027, 1, 15, 0, 5), (2026, 12, 15, 0)),
        ((2026, 12, 1, 0, 20), (2026, 12, 10), (2026, 11, 1, 0)),
    ], ids=["clamped-to-february", "leap-february", "its-first-hour", "first-of-the-month"])
    def test_the_month_before_a_first_period_follows_the_anniversary_rules(self, created, now, previous):
        anchor = _utc(*created)
        start = anchor // 3600 * 3600
        assert token_windows.period_bounds(anchor, None, _utc(*now)) == (_utc(*previous), start, "subscription")

    @pytest.mark.parametrize("zone, now, day, previous, start, hours", [
        (ZURICH, (2026, 12, 11, 12), None, (2026, 11, 1), (2026, 12, 1), 720),
        (ZURICH, (2026, 11, 10, 12), None, (2026, 10, 1), (2026, 11, 1), 745),
        (ZURICH, (2026, 4, 10, 12), None, (2026, 3, 1), (2026, 4, 1), 743),
        (LOS_ANGELES, (2026, 11, 20, 12), None, (2026, 10, 1), (2026, 11, 1), 744),
        (KOLKATA, (2026, 12, 11, 12), None, (2026, 11, 1, 0, 30), (2026, 12, 1, 0, 30), 720),
        (NEPAL, (2026, 12, 11, 12), None, (2026, 11, 1, 0, 45), (2026, 12, 1, 0, 45), 720),
        (NEWFOUNDLAND, (2026, 12, 11, 12), None, (2026, 11, 1, 0, 30), (2026, 12, 1, 0, 30), 721),
        (ZURICH, (2026, 3, 15, 12), 31, (2026, 1, 31), (2026, 2, 28), 672),
        (ZURICH, (2026, 4, 15, 12), 31, (2026, 2, 28), (2026, 3, 31), 743),
        (ZURICH, (2026, 12, 11, 12), 11, (2026, 11, 11), (2026, 12, 11), 720),
        (ZURICH, (2026, 1, 5, 12), 20, (2025, 11, 20), (2025, 12, 20), 720),
        (MISSING_MIDNIGHT, (2026, 9, 20, 12), 6, (2026, 8, 6), (2026, 9, 6, 1), 744),
        (MISSING_MIDNIGHT, (2026, 10, 20, 12), 6, (2026, 9, 6, 1), (2026, 10, 6), 719),
        (LORD_HOWE, (2026, 11, 10, 12), None, (2026, 10, 1, 0, 30), (2026, 11, 1), 743),
        (LORD_HOWE, (2027, 5, 10, 12), None, (2027, 4, 1), (2027, 5, 1, 0, 30), 721),
    ], ids=["calendar", "autumn-change", "spring-change", "los-angeles", "kolkata", "nepal", "newfoundland",
            "31st-feb", "31st-mar", "same-day", "january", "missing-midnight", "after-missing-midnight",
            "lord-howe-spring", "lord-howe-autumn"])
    def test_a_setting_or_calendar_period_and_the_one_before_it(
        self, local_zone, zone, now, day, previous, start, hours
    ):
        local_zone(zone)
        before, begun, label = token_windows.period_bounds(None, day, datetime(*now).timestamp())
        assert label == ("setting" if day is not None else "calendar")
        assert (before, begun) == (datetime(*previous).timestamp(), datetime(*start).timestamp())
        assert begun - before == hours * 3600
        assert before % 3600 == 0 and begun % 3600 == 0

    @pytest.mark.parametrize("anchor", [None, (2026, 12, 20, 12), (2026, 12, 10, 21, 10)],
                             ids=["lapsed", "future", "next-hour"])
    @pytest.mark.parametrize("day, previous, start, label", [
        (None, (2026, 11, 1), (2026, 12, 1), "calendar"),
        (20, (2026, 10, 20), (2026, 11, 20), "setting"),
    ], ids=["calendar", "setting"])
    def test_without_a_begun_subscription_both_periods_follow_the_fallback(
        self, local_zone, anchor, day, previous, start, label
    ):
        local_zone(ZURICH)
        anchor_ts = _utc(*anchor) if anchor is not None else None
        assert token_windows.period_bounds(anchor_ts, day, _utc(2026, 12, 10, 20, 5)) == (
            datetime(*previous).timestamp(), datetime(*start).timestamp(), label)

    def test_each_new_period_makes_the_old_one_the_previous_one(self, local_zone):
        # Two years in 13-hour steps under every rule. Outside a subscription's first period,
        # the previous period is the one in force a second before the current one began and
        # the one a month before; at a turn that keeps the label, it is the old current one.
        nows = [_utc(2026, 1, 1) + k * 13 * 3600 for k in range(1348)]
        rules = [(ZURICH, anchor, None) for anchor in _ANCHORS_BEFORE]
        rules += [(ZURICH, anchor, day) for anchor in _ANCHORS_DURING for day in (None, 31)]
        rules += [
            (zone, None, day)
            for zone in ("UTC0", ZURICH, LOS_ANGELES, NEPAL, NEWFOUNDLAND, MISSING_MIDNIGHT, LORD_HOWE)
            for day in (None, 6, 31)
        ]
        assert len(rules) * len(nows) < 80_000
        for zone, anchor_ts, day in rules:
            local_zone(zone)
            turns = first_periods = 0
            last: tuple[float, str] | None = None
            for now in nows:
                previous, start, label = token_windows.period_bounds(anchor_ts, day, now)
                assert (start, label) == token_windows.period_start(anchor_ts, day, now)
                assert previous < start <= now and previous % 3600 == 0 and start % 3600 == 0
                assert 671 * 3600 <= start - previous <= 745 * 3600, (zone, anchor_ts, day, now)
                if label == "subscription":
                    a_month_before = _anniversary_a_month_before(anchor_ts, start)
                    first = start == anchor_ts // 3600 * 3600
                else:
                    a_month_before = _local_midnight_a_month_before(day, start)
                    first = False
                if first:
                    first_periods += 1
                    assert previous == a_month_before, (zone, anchor_ts, day, now)
                else:
                    a_second_before, _label = token_windows.period_start(anchor_ts, day, start - 1)
                    assert previous == a_second_before == a_month_before, (zone, anchor_ts, day, now)
                if last is not None and start != last[0]:
                    turns += 1
                    if label == last[1]:
                        assert previous == last[0], (zone, anchor_ts, day, now)
                last = (start, label)
            assert turns >= 23, (zone, anchor_ts, day)
            assert (first_periods > 0) == (anchor_ts in _ANCHORS_DURING), (zone, anchor_ts, day)


class TestBillingPeriods:
    """Every billing period back to a given time (``billing_periods``)."""

    def test_the_periods_end_on_the_current_and_previous_one_and_step_back_by_the_same_rule(self, local_zone):
        # Two years in 37-hour steps, each reaching back 100 days, under every
        # rule of the previous-period walk: each period starts a month before
        # the next by the current period's rule, as period_bounds takes the
        # one before the current, and the current one ends where the next starts.
        nows = [_utc(2026, 1, 1) + k * 37 * 3600 for k in range(474)]
        rules = [(ZURICH, anchor, None) for anchor in _ANCHORS_BEFORE]
        rules += [(ZURICH, anchor, day) for anchor in _ANCHORS_DURING for day in (None, 31)]
        rules += [
            (zone, None, day)
            for zone in ("UTC0", ZURICH, KOLKATA, LOS_ANGELES, NEPAL, NEWFOUNDLAND, MISSING_MIDNIGHT, LORD_HOWE)
            for day in (None, 6, 31)
        ]
        assert len(rules) * len(nows) < 30_000
        for zone, anchor_ts, day in rules:
            local_zone(zone)
            for now in nows:
                since = now - 100 * DAY
                periods, label = token_windows.billing_periods(anchor_ts, day, now, since)
                previous, start, anchor = token_windows.period_bounds(anchor_ts, day, now)
                case = (zone, anchor_ts, day, now)
                assert label == anchor, case
                assert [period[0] for period in periods[-2:]] == [previous, start], case
                assert periods[0][0] <= since < periods[0][1], case
                assert token_windows.period_start(anchor_ts, day, periods[-1][1])[0] == periods[-1][1], case
                for (begin, end), (following, _end) in zip(periods, periods[1:]):
                    assert end == following, case
                for begin, end in periods:
                    assert begin % 3600 == 0 and end % 3600 == 0 and end - begin <= 745 * 3600, case
                    # Only a subscription that begins during it cuts a period short.
                    assert end - begin >= 671 * 3600 or end == anchor_ts // 3600 * 3600 > now, case
                for (begin, _end), (following, _next_end) in zip(periods, periods[1:]):
                    if label == "subscription":
                        assert begin == _anniversary_a_month_before(anchor_ts, following), case
                    else:
                        assert begin == _local_midnight_a_month_before(day, following), case

    @pytest.mark.parametrize("day", [None, 20], ids=["calendar", "setting"])
    def test_the_anniversary_steps_back_past_the_subscription_s_start(self, local_zone, day):
        local_zone(ZURICH)
        created = _utc(2026, 12, 5, 10, 20)
        periods, label = token_windows.billing_periods(created, day, _utc(2026, 12, 12), _utc(2026, 9, 20))
        assert label == "subscription"
        assert periods == [
            (_utc(2026, 9, 5, 10), _utc(2026, 10, 5, 10)),
            (_utc(2026, 10, 5, 10), _utc(2026, 11, 5, 10)),
            (_utc(2026, 11, 5, 10), _utc(2026, 12, 5, 10)),
            (_utc(2026, 12, 5, 10), _utc(2027, 1, 5, 10)),
        ]

    def test_a_subscription_that_begins_during_the_current_period_ends_it_there(self, local_zone):
        local_zone(ZURICH)
        created = _utc(2026, 12, 20, 9, 30)
        periods, label = token_windows.billing_periods(created, None, _utc(2026, 12, 10), _utc(2026, 11, 15))
        assert label == "calendar"
        assert periods == [
            (datetime(2026, 11, 1).timestamp(), datetime(2026, 12, 1).timestamp()),
            (datetime(2026, 12, 1).timestamp(), _utc(2026, 12, 20, 9)),
        ]

    def test_calendar_periods_step_across_a_clock_change(self, local_zone):
        local_zone(ZURICH)
        periods, label = token_windows.billing_periods(
            None, None, datetime(2026, 12, 11, 12).timestamp(), datetime(2026, 9, 15).timestamp()
        )
        assert label == "calendar"
        months = [datetime(year, month, 1).timestamp()
                  for year, month in ((2026, 9), (2026, 10), (2026, 11), (2026, 12), (2027, 1))]
        assert periods == list(zip(months, months[1:]))
        assert [(end - begin) // 3600 for begin, end in periods] == [720, 745, 720, 744]

    def test_a_period_that_ends_at_the_given_time_is_left_out(self, local_zone):
        local_zone("UTC0")
        now = _utc(2026, 12, 11, 12)
        assert token_windows.billing_periods(None, None, now, _utc(2026, 11, 1)) == (
            [(_utc(2026, 11, 1), _utc(2026, 12, 1)), (_utc(2026, 12, 1), _utc(2027, 1, 1))], "calendar")
        assert token_windows.billing_periods(None, 20, now, _utc(2026, 11, 20, 0, 0, 1)) == (
            [(_utc(2026, 11, 20), _utc(2026, 12, 20))], "setting")
        assert token_windows.billing_periods(None, None, now, now) == (
            [(_utc(2026, 12, 1), _utc(2027, 1, 1))], "calendar")


class TestShowsPrevious:
    """Whether the views show the previous period's figure (``shows_previous``)."""

    @pytest.mark.parametrize("hours, covered, shown", [
        (720, 648 * 3600, True),
        (720, 648 * 3600 - 1, False),
        (720, 647 * 3600, False),
        (744, 670 * 3600, True),
        (744, 669 * 3600, False),
        (720, 720 * 3600, True),
        (720, 0, False),
    ], ids=["90.0", "a-second-short", "89.9", "90.05-of-744", "89.92-of-744", "all", "none"])
    def test_at_least_90_percent_inside_the_history(self, hours, covered, shown):
        start = 1_800_000_000.0
        end = start + hours * 3600
        assert token_windows.shows_previous(token_windows.Figure(start, 1, 1, False, end), end - covered) is shown

    def test_a_history_that_starts_before_the_period_covers_it_and_one_after_it_none(self):
        start = 1_800_000_000.0
        end = start + 720 * 3600
        previous = token_windows.Figure(start, 1, 1, True, end)
        assert token_windows.shows_previous(previous, start - DAY)
        assert not token_windows.shows_previous(previous, end + 3600)
        assert token_windows.PREVIOUS_MIN_PERCENT == 90

    def test_without_a_history_start_or_a_closed_period_nothing_shows(self):
        start = 1_800_000_000.0
        end = start + 720 * 3600
        assert not token_windows.shows_previous(token_windows.Figure(start, 1, 1, True, end), None)
        assert not token_windows.shows_previous(token_windows.Figure(start, 1, 1, True), start)
        assert not token_windows.shows_previous(token_windows.Figure(start, 1, 1, True, start), start - DAY)


class TestAccountSpans:
    def test_rows_with_a_window_get_a_span_and_scoped_rows_a_fragment(self):
        now = 1_800_000_000.0
        usage = {
            "five_hour": {"pct": 0.0},
            "seven_day": {"pct": 50.0, "resets_at": _iso(now + 2 * DAY)},
            "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso(now + 2 * DAY)}],
        }
        spans, anchor = token_windows.account_spans("tag", usage, now - 100, None, None, now)
        assert anchor == "calendar"
        assert spans["five_hour"] == Span("tag", now - 100)
        assert spans["seven_day"] == Span("tag", now + 2 * DAY - WEEK)
        assert spans["scoped:Fable"] == Span("tag", now + 2 * DAY - WEEK, "fable")
        assert spans["period"].tag == "tag"

    def test_no_reading_gives_the_period_and_the_one_before(self):
        spans, _anchor = token_windows.account_spans("tag", None, None, None, None, 1_800_000_000.0)
        assert list(spans) == ["period", "previous"]
        period, previous = spans["period"], spans["previous"]
        assert previous.tag == "tag" and previous.fragment is None
        assert previous.start < previous.end == period.start and period.end is None

    def test_a_passed_window_has_no_span(self):
        now = 1_800_000_000.0
        usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(now - 5)}}
        spans, _anchor = token_windows.account_spans("tag", usage, now - 100, None, None, now)
        assert "seven_day" not in spans


def test_assemble_maps_counts_back_to_figures():
    spans = {
        "period": Span("t", 1.0), "five_hour": Span("t", 2.0),
        "scoped:Fable": Span("t", 3.0, "fable"), "scoped:Opus": Span("t", 4.0, "opus"),
    }
    counts = {
        "period": Count(10, 1, True), "five_hour": Count(5, 2, False),
        "scoped:Fable": Count(3, 3, True),
    }
    acct = token_windows.assemble(spans, counts, "setting")
    assert acct.period == token_windows.Figure(1.0, 10, 1, True)
    assert acct.five_hour == token_windows.Figure(2.0, 5, 2, False)
    assert acct.seven_day is None
    assert list(acct.scoped) == ["Fable"]  # no count, no figure
    assert acct.figure("5h") == acct.five_hour
    assert acct.figure("Fable") == acct.scoped["Fable"]
    assert acct.figure("7d") is None


def test_assemble_keeps_the_previous_period_and_its_end():
    spans = {"period": Span("t", 10.0), "previous": Span("t", 1.0, end=10.0)}
    counts = {"period": Count(10, 1, True), "previous": Count(7, 2, False)}
    acct = token_windows.assemble(spans, counts, "subscription")
    assert acct.previous == token_windows.Figure(1.0, 7, 2, False, 10.0)
    assert acct.period == token_windows.Figure(10.0, 10, 1, True)
    # The views show the previous period only when enough of it was read.
    assert acct.figures() == [acct.period]
