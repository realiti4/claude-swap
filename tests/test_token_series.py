"""Token use per window, back through the history (token_series.py)."""

from __future__ import annotations

import sys
from datetime import datetime, timezone

import pytest

from claude_swap import token_series, token_windows, tokens
from claude_swap.token_series import Series, TokenIndex, Window

H = 3600.0
DAY = 86400.0
WEEK = 7 * DAY


def _utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


NOW = _utc(2026, 12, 20, 8, 40)
# A reading's weekly reset, two days ahead, on the whole hour with the usage API's jitter.
RESET = _utc(2026, 12, 22, 10)


def _request(sent_ts, inp=10, read=0, write=0, out=1, model="claude-opus-5-5"):
    return tokens._Request(sent_ts, sent_ts, "s", None, model, None, inp, read, write, out)


def _coverage(history_from=NOW - 40 * DAY, ingest_from=NOW - 8 * DAY, models_from=None, pending_until=None,
              scanned_at=NOW):
    return tokens.Coverage(scanned_at, pending_until, 0, history_from, ingest_from,
                           models_from if models_from is not None else history_from)


class TestTokenIndex:
    def test_a_window_sums_the_requests_sent_from_its_start_to_before_its_end(self):
        rows = [_request(NOW - 5 * H, inp=1), _request(NOW - 2 * H, inp=10, read=100, write=1000, out=7),
                _request(NOW - H, inp=20, read=200, write=2000, out=3), _request(NOW, inp=2)]
        index = TokenIndex(rows, [], ingest_from=NOW - DAY)
        assert index.window(NOW - 2 * H, NOW) == (3330, 10, 300, 3000)
        assert index.window(NOW - 2 * H - 1, NOW + 1) == (3332, 11, 300, 3000)
        assert index.window(NOW - 5 * H, NOW - 2 * H) == (1, 1, 0, 0)

    def test_a_window_that_starts_before_the_fold_line_adds_whole_hours(self):
        # As Ledger.span_totals: the hour that holds the start counts, the
        # hour that holds the end does not. A ledger whose clock ran ahead
        # can hold an hourly sum past its fold line (the last one here).
        fold = _utc(2026, 12, 12, 9)
        cells = [(fold - k * H, "claude-opus-5-5", k, 10 * k, 100 * k, 1) for k in (4, 3, 2, 1)]
        cells.append((fold, "claude-opus-5-5", 7000, 0, 0, 9))
        rows = [_request(fold + 60, inp=5, out=2)]
        index = TokenIndex(rows, cells, ingest_from=fold)
        # From inside the hour four before the line to inside the one two before it.
        assert index.window(fold - 4 * H + 1800, fold - 2 * H + 60) == (444 + 333, 2, 70, 700)
        assert index.window(fold - 3 * H, fold + H) == (333 + 222 + 111 + 7000 + 5, 14, 60, 600)
        # A window from the line on counts only requests.
        assert index.window(fold, fold + H) == (5, 2, 0, 0)

    def test_a_model_filter_selects_requests_and_hourly_sums_by_model_id(self):
        fold = _utc(2026, 12, 12, 9)
        cells = [(fold - H, "claude-fable-5-1", 1, 0, 0, 1), (fold - H, "claude-opus-5-5", 10, 0, 0, 1),
                 (fold - H, "?", 100, 0, 0, 1)]
        rows = [_request(fold + 1, inp=1000, model="claude-fable-5-1"), _request(fold + 2, inp=10000),
                _request(fold + 3, inp=100000, model=None)]
        index = TokenIndex(rows, cells, ingest_from=fold)
        assert index.window(fold - H, fold + H, "fable") == (1001, 2, 0, 0)
        assert index.window(fold - H, fold + H, "opus-5-5") == (10010, 2, 0, 0)
        assert index.window(fold - H, fold + H) == (111111, 6, 0, 0)

    def test_an_empty_model_filter_selects_what_span_totals_selects(self):
        # Every model id contains "", and a request without one has the empty id.
        fold = _utc(2026, 12, 12, 9)
        rows = [_request(fold + 1, inp=1, model=None), _request(fold + 2, inp=10, model="claude-fable-5-1")]
        index = TokenIndex(rows, [(fold - H, "?", 100, 0, 0, 1)], ingest_from=fold)
        assert index.window(fold - H, fold + H, "") == index.window(fold - H, fold + H) == (111, 3, 0, 0)
        assert index.window(fold - H, fold + H, "fable") == (10, 1, 0, 0)

    def test_an_empty_or_reversed_window_sums_nothing(self):
        index = TokenIndex([_request(NOW)], [(_utc(2026, 12, 10, 8), "m", 1, 1, 1, 1)], ingest_from=NOW - DAY)
        assert index.window(NOW, NOW) == (0, 0, 0, 0)
        assert index.window(NOW - 9 * DAY, NOW - 20 * DAY) == (0, 0, 0, 0)
        assert TokenIndex([], [], ingest_from=0.0).window(0.0, NOW, "fable") == (0, 0, 0, 0)


class TestComplete:
    FOLD = NOW - 8 * DAY

    @pytest.fixture(autouse=True)
    def _off_windows(self, monkeypatch):
        # The cases follow Coverage.covers' rule off Windows; the last test sets win32.
        monkeypatch.setattr(sys, "platform", "linux")

    @pytest.mark.parametrize("coverage, start, end, fragment, done", [
        (_coverage(scanned_at=None), NOW - DAY, NOW, None, False),
        (_coverage(history_from=None), NOW - DAY, NOW, None, False),
        (_coverage(), NOW - 41 * DAY, NOW - 34 * DAY, None, False),
        (_coverage(), NOW - 40 * DAY, NOW - 33 * DAY, None, True),
        # A per-model window before the fold line needs the model start.
        (_coverage(models_from=NOW - 20 * DAY), NOW - 21 * DAY, NOW - 14 * DAY, "fable", False),
        (_coverage(models_from=NOW - 20 * DAY), NOW - 20 * DAY, NOW - 13 * DAY, "fable", True),
        (_coverage(models_from=NOW - 20 * DAY), NOW - 21 * DAY, NOW - 14 * DAY, None, True),
        (_coverage(models_from=NOW - 2 * DAY), NOW - 7 * DAY, NOW, "fable", True),
        # From the fold line on every request is kept with its model.
        (_coverage(models_from=NOW - 2 * DAY), FOLD, NOW, "fable", True),
        (_coverage(models_from=NOW - 2 * DAY), FOLD - 1, NOW, "fable", False),
        # An unread file written at pending_until.
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 2 * DAY, NOW, None, True),
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 4 * DAY, NOW, None, False),
        # A record is never newer than its file: one stamped as the file was written can be unread.
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 3 * DAY, NOW, None, False),
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 3 * DAY + 1, NOW, None, True),
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 12 * DAY, NOW - 5 * DAY, None, False),
        # Nothing unread can add to a window that ended by the fold line.
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 15 * DAY, NOW - 8 * DAY, None, True),
        (_coverage(pending_until=NOW), NOW - 15 * DAY, NOW - 8 * DAY + 1, None, False),
        (_coverage(pending_until=NOW), NOW - 39 * DAY, NOW - 32 * DAY, None, True),
        (_coverage(pending_until=NOW, models_from=NOW - 20 * DAY), NOW - 21 * DAY, NOW - 14 * DAY, "fable", False),
    ], ids=["never-scanned", "no-history-start", "before-the-history", "at-the-history-start",
            "model-before-its-start", "model-at-its-start", "all-models-before-the-model-start",
            "model-after-the-fold-line", "model-at-the-fold-line", "model-just-before-the-fold-line",
            "after-an-unread-file", "before-an-unread-file", "when-an-unread-file-was-written",
            "a-second-after-an-unread-file", "unread-file-window-across-the-line", "unread-file-window-before-the-line",
            "cut-walk-window-past-the-line", "cut-walk-window-before-the-line", "cut-walk-model-before-its-start"])
    def test_a_window_is_complete_once_nothing_unread_can_add_to_it(self, coverage, start, end, fragment, done):
        assert token_series.complete(start, end, coverage, fragment) is done

    @pytest.mark.parametrize("coverage, start, done, placed", [
        # From the fold line on, any unread file can hold a request that opens it earlier.
        (_coverage(pending_until=NOW - 3 * DAY), NOW - 2 * DAY, False, True),
        (_coverage(pending_until=NOW - 3 * DAY), FOLD, False, False),
        (_coverage(), FOLD, True, True),
        # An unread file last written before the line can still hold such a request.
        (_coverage(pending_until=FOLD - H), FOLD, False, True),
        (_coverage(pending_until=FOLD - H), FOLD - 1, True, True),
        # Before the line a fold stored it, after a read of every file.
        (_coverage(pending_until=NOW - 3 * DAY), FOLD - 5 * H, True, True),
        (_coverage(pending_until=NOW - 3 * DAY), FOLD - 2 * H, False, False),
    ], ids=["since-the-line", "at-the-line", "at-the-line-all-read", "at-the-line-older-file-unread",
            "just-before-the-line-older-file-unread", "stored", "stored-across-the-line"])
    def test_a_rebuilt_5h_window_since_the_fold_line_waits_for_every_file(self, coverage, start, done, placed):
        # placed: the same window placed by a reading.
        assert token_series.complete(start, start + 5 * H, coverage, rebuilt=True) is done
        assert token_series.complete(start, start + 5 * H, coverage) is placed

    @pytest.mark.parametrize("coverage, start, per_model, before", [
        (_coverage(history_from=None, scanned_at=None), NOW - DAY, False, True),
        (_coverage(), NOW - 40 * DAY - 1, False, True),
        (_coverage(), NOW - 40 * DAY, False, False),
        (_coverage(models_from=NOW - 20 * DAY), NOW - 21 * DAY, False, False),
        (_coverage(models_from=NOW - 20 * DAY), NOW - 21 * DAY, True, True),
        (_coverage(models_from=NOW - 20 * DAY), NOW - 20 * DAY, True, False),
        # From the fold line on every request is kept with its model.
        (_coverage(models_from=NOW - 2 * DAY), NOW - 7 * DAY, True, False),
        (_coverage(models_from=NOW - 2 * DAY), FOLD, True, False),
        (_coverage(models_from=NOW - 2 * DAY), FOLD - 1, True, True),
        # Without a model start, a per-model window before the fold line.
        (tokens.Coverage(NOW, None, 0, NOW - 40 * DAY, FOLD, None), FOLD - 1, True, True),
        (tokens.Coverage(NOW, None, 0, NOW - 40 * DAY, FOLD, None), FOLD, True, False),
        # Unread files make a window incomplete, not early.
        (_coverage(pending_until=NOW), NOW - 2 * DAY, False, False),
    ], ids=["no-history-start", "before-the-history", "at-the-history-start", "all-models-before-the-model-start",
            "model-before-its-start", "model-at-its-start", "model-after-the-fold-line", "model-at-the-fold-line",
            "model-just-before-the-fold-line", "no-model-start-just-before-the-fold-line",
            "no-model-start-at-the-fold-line", "unread-files"])
    def test_a_window_began_before_its_history_where_complete_says_so(self, coverage, start, per_model, before):
        assert token_series.before_history(start, coverage, per_model) is before
        if coverage.scanned_at is not None and before:
            assert not token_series.complete(start, start + DAY, coverage, "fable" if per_model else None)

    def test_on_windows_only_the_fold_line_completes_a_window_while_files_are_unread(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        coverage = _coverage(pending_until=NOW - 3 * DAY)
        assert not token_series.complete(NOW - 2 * DAY, NOW, coverage)
        assert token_series.complete(NOW - 15 * DAY, NOW - 8 * DAY, coverage)


class TestEarliest:
    def test_the_history_start_else_the_fold_line_of_a_first_read_else_now(self):
        assert token_series.earliest(_coverage(), NOW) == NOW - 40 * DAY
        assert token_series.earliest(_coverage(history_from=None, ingest_from=NOW - 30 * DAY), NOW) == NOW - 30 * DAY
        assert token_series.earliest(_coverage(history_from=None, ingest_from=0.0, scanned_at=None), NOW) == NOW

    def test_never_past_the_hourly_sums_kept_nor_after_now(self):
        assert token_series.earliest(_coverage(history_from=0.0), NOW) == NOW - tokens.HISTORY_S
        assert token_series.earliest(_coverage(history_from=NOW + H), NOW) == NOW


class TestWeeklyBounds:
    def test_the_last_week_runs_and_ends_at_the_reset(self):
        bounds = token_series.weekly_bounds(RESET, NOW, NOW - 3 * WEEK)
        assert bounds == [(RESET - (k + 1) * WEEK, RESET - k * WEEK) for k in (3, 2, 1, 0)]

    @pytest.mark.parametrize("weeks", [1, 3, 17])
    def test_a_passed_reset_rolls_forward_by_whole_weeks(self, weeks):
        stale = RESET - weeks * WEEK
        assert token_series.weekly_bounds(stale, NOW, NOW - WEEK) == token_series.weekly_bounds(RESET, NOW, NOW - WEEK)

    def test_at_the_reset_the_new_week_runs(self):
        assert token_series.weekly_bounds(RESET, RESET, RESET - 1) == [(RESET - WEEK, RESET), (RESET, RESET + WEEK)]
        assert token_series.weekly_bounds(RESET, RESET - 1, RESET - 1) == [(RESET - WEEK, RESET)]

    def test_a_week_that_ends_at_since_is_left_out(self):
        assert token_series.weekly_bounds(RESET, NOW, RESET - 2 * WEEK) == [
            (RESET - 2 * WEEK, RESET - WEEK), (RESET - WEEK, RESET)]
        assert token_series.weekly_bounds(RESET, NOW, RESET - 2 * WEEK - 1)[0] == (RESET - 3 * WEEK, RESET - 2 * WEEK)

    def test_no_reset_gives_no_windows(self):
        assert token_series.weekly_bounds(None, NOW, NOW - WEEK) == []


class TestWeeklyAnchor:
    def test_the_reading_s_reset_to_the_second(self):
        assert token_series.weekly_anchor(_iso(RESET + 0.4), [RESET - 3 * WEEK + H]) == RESET
        assert token_series.weekly_anchor(_iso(RESET - 0.31)) == RESET

    def test_without_one_the_newest_recorded_reset(self):
        assert token_series.weekly_anchor(None, [RESET - 3 * WEEK + 0.2, RESET - WEEK - 0.4]) == RESET - WEEK
        # The newest listed first, then an older reset on another schedule.
        assert token_series.weekly_anchor(None, [RESET - WEEK - 0.4, RESET - 3 * WEEK + 5 * H]) == RESET - WEEK
        assert token_series.weekly_anchor("garbage", [RESET - WEEK]) == RESET - WEEK
        assert token_series.weekly_anchor(None) is None
        assert token_series.weekly_anchor(None, []) is None


class TestFiveHourBounds:
    def test_the_running_window_ends_at_the_reading_s_reset(self):
        reset = _utc(2026, 12, 20, 11, 20)
        assert token_series.five_hour_bounds(_iso(reset + 0.37), NOW) == (reset - 5 * H, reset)

    @pytest.mark.parametrize("resets_at", [None, "garbage", _iso(NOW), _iso(NOW - 60), _iso(NOW + 0.4)],
                             ids=["none", "unreadable", "at-now", "passed", "rounds-to-now"])
    def test_no_window_runs_without_a_reset_ahead(self, resets_at):
        assert token_series.five_hour_bounds(resets_at, NOW) is None


def _window(start, sent=1, complete=True, approximate=False, current=False, end=None):
    return Window(start, start + WEEK if end is None else end, sent, 0, 0, 0, complete, approximate, current)


class TestSeries:
    def test_peak_last_and_now_take_the_windows_drawn_with_a_height(self):
        windows = (_window(0, 900, complete=False), _window(WEEK, 500), _window(2 * WEEK, 700),
                   _window(3 * WEEK, 700), _window(4 * WEEK, 300, complete=False), _window(5 * WEEK, 600, current=True))
        row = Series("7d", windows)
        assert row.peak == windows[3]  # the latest of two equal ones, not the incomplete 900
        assert row.last == windows[3]
        assert row.now == windows[5]

    def test_the_running_window_can_be_the_peak_and_is_never_the_last(self):
        windows = (_window(0, 100), _window(WEEK, 800, complete=False, current=True))
        row = Series("7d", windows)
        assert row.now == windows[1] and row.last == windows[0]
        assert row.peak == windows[0]
        windows = (_window(0, 100), _window(WEEK, 800, current=True))
        assert Series("7d", windows).peak == windows[1]

    def test_rebuilt_windows_draw_only_once_confirmed(self):
        windows = (_window(0, 100), _window(WEEK, 800, approximate=True))
        assert [Series("5h", windows).shown(w) for w in windows] == [True, False]
        assert Series("5h", windows).peak == windows[0]
        confirmed = Series("5h", windows, rebuild_confirmed=True)
        assert [confirmed.shown(w) for w in windows] == [True, True]
        assert confirmed.peak == confirmed.last == windows[1]

    def test_a_window_stands_unless_rebuilt_and_not_confirmed_whether_or_not_counted_in_full(self):
        windows = (_window(0, 100), _window(WEEK, 800, approximate=True, current=True),
                   _window(2 * WEEK, 50, complete=False, current=True))
        assert [Series("5h", windows).confirmed(w) for w in windows] == [True, False, True]
        assert [Series("5h", windows, rebuild_confirmed=True).confirmed(w) for w in windows] == [True, True, True]
        assert not Series("5h", windows).shown(windows[2])

    def test_the_running_window_counts_as_confirmed_while_its_bounds_stand(self):
        placed, rebuilt = _window(WEEK, 800, current=True), _window(WEEK, 800, approximate=True, current=True)
        assert Series("5h", (_window(0, 100), placed)).now_confirmed == placed
        assert Series("5h", (_window(0, 100), rebuilt)).now_confirmed is None
        assert Series("5h", (_window(0, 100), rebuilt), rebuild_confirmed=True).now_confirmed == rebuilt
        assert Series("5h", (_window(0, 100, approximate=True),), rebuild_confirmed=True).now_confirmed is None

    def test_a_rebuilt_window_s_bounds_stand_only_once_it_is_complete(self):
        # While a transcript is unread, a request in it could open the window earlier.
        unread = _window(WEEK, 800, complete=False, approximate=True, current=True)
        placed = _window(WEEK, 800, complete=False, current=True)
        row = Series("5h", (_window(0, 100), unread), rebuild_confirmed=True)
        assert not row.confirmed(unread) and row.now_confirmed is None
        assert Series("5h", (_window(0, 100), placed)).now_confirmed == placed

    def test_no_window_gives_no_figure(self):
        row = Series("7d", ())
        assert (row.peak, row.last, row.now, row.now_confirmed) == (None, None, None, None)

    def test_the_percentage_holds_while_its_reset_lies_ahead(self):
        assert Series("7d", (), 73.0, _iso(NOW + 60)).pct_now(NOW) == 73.0
        assert Series("7d", (), 73.0, _iso(NOW)).pct_now(NOW) is None
        assert Series("7d", (), 73.0, _iso(NOW - 60)).pct_now(NOW) is None
        assert Series("7d", (), 73.0, None).pct_now(NOW) is None
        assert Series("billing", ()).pct_now(NOW) is None


class TestSameSchedule:
    def _row(self, end):
        return Series("x", (_window(end - 2 * WEEK, end=end - WEEK), _window(end - WEEK, current=True, end=end)))

    def test_rows_whose_running_weeks_end_within_a_minute_share_columns(self):
        assert token_series.same_schedule(self._row(RESET), self._row(RESET + 1))
        assert token_series.same_schedule(self._row(RESET), self._row(RESET - 60))
        assert not token_series.same_schedule(self._row(RESET), self._row(RESET + 61))
        assert not token_series.same_schedule(self._row(RESET), self._row(RESET - 2 * H))

    def test_a_row_without_a_running_week_shares_none(self):
        assert not token_series.same_schedule(self._row(RESET), None)
        assert not token_series.same_schedule(self._row(RESET), Series("x", ()))
        assert not token_series.same_schedule(Series("x", ()), self._row(RESET))


# -- One account's rows ---------------------------------------------------------

FOLD = _utc(2026, 12, 12, 8)
SUBSCRIBED = _utc(2025, 3, 14, 7, 30)


def _history():
    """An index over 40 days: hourly sums before the fold line, every six
    hours one of each of two models, and requests after it up to now,
    every hour, alternating the models."""
    cells = [
        (hour, model, 1000, 10, 100, 1)
        for hour in [FOLD - k * 6 * H for k in range(1, 32 * 4)]
        for model in ("claude-fable-5-1", "claude-opus-5-5")
    ]
    cells.sort(key=lambda cell: cell[0])
    rows = [
        _request(FOLD + 60 + k * H, inp=7, read=70, write=700, out=3,
                 model="claude-fable-5-1" if k % 2 else "claude-opus-5-5")
        for k in range(int((NOW - FOLD) // H) + 1)
    ]
    return TokenIndex(rows, cells, ingest_from=FOLD)


def _max_reading():
    return {
        "five_hour": {"pct": 61.0, "resets_at": _iso(_utc(2026, 12, 20, 11, 20) + 0.4)},
        "seven_day": {"pct": 73.0, "resets_at": _iso(RESET + 0.31)},
        "scoped": [
            {"name": "Fable", "pct": 99.0, "resets_at": _iso(RESET + 0.4)},
            {"name": "Opus 4.8", "pct": 5.0, "resets_at": _iso(RESET - 3 * H)},
        ],
    }


def _series(usage, coverage=None, **kwargs):
    args = dict(fetched_at=NOW - 2 * H, anchor_ts=SUBSCRIBED, billing_day=None,
                coverage=coverage or _coverage(history_from=NOW - 30 * DAY, ingest_from=FOLD), now=NOW)
    args.update(kwargs)
    return token_series.account_series(_history(), usage, **args)


class TestAccountSeries:
    def test_a_reading_gives_billing_its_weekly_rows_and_the_5h_row_in_order(self):
        rows = _series(_max_reading())
        assert [row.label for row in rows.rows()] == ["billing", "7d", "Fable", "Opus 4.8", "5h"]
        assert rows.anchor == "subscription"
        assert token_series.same_schedule(rows.seven_day, rows.scoped[0])
        assert not token_series.same_schedule(rows.seven_day, rows.scoped[1])

    def test_each_window_holds_the_index_sum_over_its_bounds(self):
        index, rows = _history(), _series(_max_reading())
        since = NOW - 30 * DAY
        periods, _anchor = token_windows.billing_periods(SUBSCRIBED, None, NOW, since)
        weeks = token_series.weekly_bounds(RESET, NOW, since)
        opus_weeks = token_series.weekly_bounds(RESET - 3 * H, NOW, since)
        for row, bounds, fragment in ((rows.billing, periods, None), (rows.seven_day, weeks, None),
                                      (rows.scoped[0], weeks, "fable"), (rows.scoped[1], opus_weeks, "opus-4-8")):
            assert [(w.start, w.end) for w in row.windows] == bounds, row.label
            for window in row.windows:
                assert (window.sent, window.received, window.cache_read, window.cache_write) == (
                    index.window(window.start, window.end, fragment)), row.label
                assert window.current is (window.start <= NOW < window.end)
        assert sum(w.current for w in rows.billing.windows) == 1
        assert rows.scoped[0].windows[-1].sent > 0 and rows.scoped[1].windows[-1].sent == 0
        [five] = rows.five_hour.windows
        reset = _utc(2026, 12, 20, 11, 20)
        assert (five.start, five.end, five.current) == (reset - 5 * H, reset, True)
        assert five.sent == index.window(reset - 5 * H, reset)[0] > 0

    def test_a_window_is_complete_by_the_coverage_and_its_model_start(self):
        coverage = _coverage(history_from=NOW - 30 * DAY, ingest_from=FOLD, models_from=NOW - 16 * DAY)
        rows = _series(_max_reading(), coverage)
        for row, fragment in ((rows.billing, None), (rows.seven_day, None), (rows.scoped[0], "fable")):
            assert [w.complete for w in row.windows] == [
                token_series.complete(w.start, w.end, coverage, fragment) for w in row.windows]
        assert [w.complete for w in rows.seven_day.windows] == [False, True, True, True, True]
        assert [w.complete for w in rows.scoped[0].windows] == [False, False, False, True, True]

    def test_at_a_reset_the_new_window_is_the_running_one(self):
        rows = _series(_max_reading(), now=RESET)
        old, new = rows.seven_day.windows[-2:]
        assert (old.end, old.current, new.start, new.current) == (RESET, False, RESET, True)
        assert rows.seven_day.pct_now(RESET) is None

    def test_rows_reach_back_to_the_window_that_holds_the_history_start_or_since(self):
        rows = _series(_max_reading())
        for row in (rows.billing, rows.seven_day):
            assert row.windows[0].start <= NOW - 30 * DAY < row.windows[0].end
        rows = _series(_max_reading(), since=NOW - 2 * WEEK)
        for row in (rows.billing, rows.seven_day, *rows.scoped):
            assert row.windows[0].start <= NOW - 2 * WEEK < row.windows[0].end
        assert len(rows.seven_day.windows) == 3
        # A since inside the current billing period leaves the periods before it out.
        rows = _series(_max_reading(), since=NOW - 3 * DAY)
        periods, _anchor = token_windows.billing_periods(SUBSCRIBED, None, NOW, NOW - 3 * DAY)
        assert [(w.start, w.end) for w in rows.billing.windows] == periods and len(periods) == 1

    def test_a_since_before_the_history_start_reaches_back_only_to_it(self):
        rows = _series(_max_reading(), since=NOW - 60 * DAY)
        for row in (rows.billing, rows.seven_day, *rows.scoped):
            assert row.windows[0].start <= NOW - 30 * DAY < row.windows[0].end, row.label

    def test_the_rows_keep_the_reading_as_read(self):
        rows = _series(_max_reading())
        assert [(row.label, row.pct, row.resets_at, row.fetched_at) for row in rows.rows()] == [
            ("billing", None, None, None),
            ("7d", 73.0, _iso(RESET + 0.31), NOW - 2 * H),
            ("Fable", 99.0, _iso(RESET + 0.4), NOW - 2 * H),
            ("Opus 4.8", 5.0, _iso(RESET - 3 * H), NOW - 2 * H),
            ("5h", 61.0, _iso(_utc(2026, 12, 20, 11, 20) + 0.4), NOW - 2 * H),
        ]
        assert [row.pct_now(NOW) for row in rows.rows()] == [None, 73.0, 99.0, 5.0, 61.0]

    def test_a_value_of_another_type_is_not_read(self):
        usage = _max_reading()
        usage["seven_day"]["pct"] = True
        usage["five_hour"]["resets_at"] = int(NOW + H)
        usage["scoped"] += [{"pct": 3.0, "resets_at": _iso(RESET)}, "junk", {"name": 7, "pct": 3.0}]
        rows = _series(usage)
        assert (rows.seven_day.pct, rows.seven_day.resets_at) == (None, _iso(RESET + 0.31))
        assert (rows.five_hour.pct, rows.five_hour.resets_at, rows.five_hour.windows) == (61.0, None, ())
        assert [row.label for row in rows.rows()] == ["billing", "7d", "Fable", "Opus 4.8", "5h"]

    def test_a_reading_without_a_weekly_window_has_no_7d_row(self):
        usage = _max_reading()
        usage["seven_day"] = None
        assert [row.label for row in _series(usage).rows()] == ["billing", "Fable", "Opus 4.8", "5h"]

    def test_a_reading_without_a_5h_window_has_no_5h_row(self):
        usage = _max_reading()
        del usage["five_hour"]
        usage["scoped"] = []
        assert [row.label for row in _series(usage).rows()] == ["billing", "7d"]

    def test_without_a_reading_only_billing(self):
        rows = _series(None, anchor_ts=None, billing_day=20)
        assert [row.label for row in rows.rows()] == ["billing"]
        assert rows.anchor == "setting"

    def test_the_inputs_after_now_are_given_by_name(self):
        # Given by place, the 5-hour windows would take the recorded resets' place.
        with pytest.raises(TypeError):
            token_series.account_series(_history(), _max_reading(), NOW - 2 * H, SUBSCRIBED, None, _coverage(), NOW,
                                        NOW - WEEK)

    def test_a_5h_reading_with_no_window_open_gives_a_row_without_windows(self):
        # The list counts such a fresh reading from its fetch; the graph
        # draws no window it cannot place.
        usage = _max_reading()
        usage["five_hour"] = {"pct": 0.0, "resets_at": None}
        rows = _series(usage)
        assert rows.five_hour.windows == () and rows.five_hour.pct == 0.0

    def test_a_weekly_row_without_a_reset_takes_the_newest_recorded_one(self):
        usage = _max_reading()
        usage["seven_day"] = {"pct": 12.0}
        del usage["scoped"][1]["resets_at"]
        rows = _series(usage, weekly_resets={"7d": [RESET - 5 * WEEK + 0.2, RESET - 3 * WEEK]}, since=NOW - WEEK)
        assert [(w.start, w.end) for w in rows.seven_day.windows] == token_series.weekly_bounds(RESET, NOW, NOW - WEEK)
        assert rows.seven_day.pct_now(NOW) is None
        assert rows.scoped[1].windows == ()

    def test_the_reading_s_running_5h_window_replaces_a_window_placed_over_it(self):
        reset = _utc(2026, 12, 20, 11, 20)
        placed = [
            (NOW - DAY - 5 * H, NOW - DAY, 5, 5, 0, 0, False),  # ends where the row starts
            (reset - 10 * H, reset - 5 * H, 50, 6, 1, 2, False),  # ends where the running one starts
            (reset - 4 * H, reset + H, 70, 7, 3, 4, True),  # rebuilt over the running window
        ]
        rows = _series(_max_reading(), since=NOW - DAY, five_hour_past=placed, rebuild_confirmed=True)
        five = rows.five_hour
        assert [(w.start, w.end) for w in five.windows] == [(reset - 10 * H, reset - 5 * H), (reset - 5 * H, reset)]
        assert five.windows[0] == Window(reset - 10 * H, reset - 5 * H, 50, 6, 1, 2, True, False, False)
        assert five.rebuild_confirmed and five.now == five.windows[1]

    def test_the_5h_row_starts_at_the_placed_window_that_holds_the_row_s_start(self):
        placed = [(NOW - DAY - 7 * H, NOW - DAY - 2 * H, 5, 5, 0, 0, False),
                  (NOW - DAY - 2 * H, NOW - DAY + 3 * H, 9, 9, 0, 0, False)]
        five = _series(_max_reading(), since=NOW - DAY, five_hour_past=placed).five_hour
        assert [(w.start, w.end, w.sent) for w in five.windows[:-1]] == [(NOW - DAY - 2 * H, NOW - DAY + 3 * H, 9)]

    def test_a_placed_5h_window_is_complete_by_the_coverage(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")  # Coverage.covers' rule off Windows
        coverage = _coverage(history_from=NOW - 30 * DAY, ingest_from=FOLD, pending_until=NOW - 3 * DAY)
        placed = [
            (NOW - 30 * DAY - 2 * H, NOW - 30 * DAY + 3 * H, 5, 5, 0, 0, False),  # starts before the history
            (NOW - 20 * DAY, NOW - 20 * DAY + 5 * H, 6, 6, 0, 0, False),  # ended by the fold line
            (NOW - 4 * DAY, NOW - 4 * DAY + 5 * H, 7, 7, 0, 0, False),  # starts before an unread file
            (NOW - 2 * DAY, NOW - 2 * DAY + 5 * H, 8, 8, 0, 0, False),
        ]
        five = _series(_max_reading(), coverage, five_hour_past=placed).five_hour
        assert [w.sent for w in five.windows[:-1]] == [5, 6, 7, 8]
        assert [w.complete for w in five.windows] == [False, True, False, True, True]
        assert [w.complete for w in five.windows] == [
            token_series.complete(w.start, w.end, coverage) for w in five.windows]

    def test_a_5h_window_rebuilt_since_the_fold_line_is_not_final_while_a_file_is_unread(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")  # Coverage.covers' rule off Windows
        placed = [
            (FOLD - 2 * DAY, FOLD - 2 * DAY + 5 * H, 5, 5, 0, 0, True),  # stored by a fold
            (NOW - 2 * DAY, NOW - 2 * DAY + 5 * H, 7, 7, 0, 0, True),  # rebuilt since the fold line
            (NOW - DAY, NOW - DAY + 5 * H, 8, 8, 0, 0, False),  # placed by a recorded reset
        ]
        for pending_until, complete in ((NOW - 3 * DAY, [True, False, True]), (None, [True, True, True])):
            coverage = _coverage(history_from=NOW - 30 * DAY, ingest_from=FOLD, pending_until=pending_until)
            five = _series(_max_reading(), coverage, five_hour_past=placed, rebuild_confirmed=True).five_hour
            assert [w.complete for w in five.windows[:-1]] == complete, pending_until

    def test_a_rebuilt_window_still_running_is_current_when_the_reading_names_none(self):
        usage = _max_reading()
        usage["five_hour"] = {"pct": 40.0, "resets_at": _iso(NOW - 10 * H)}
        placed = [(NOW - 2 * H, NOW + 3 * H, 30, 3, 0, 0, True)]
        five = _series(usage, five_hour_past=placed).five_hour
        assert five.now == Window(NOW - 2 * H, NOW + 3 * H, 30, 3, 0, 0, True, True, True)
        assert not five.shown(five.now) and five.pct_now(NOW) is None
