"""Which tokens each row of ``cswap list`` shows.

A usage reading says how full a window is; the token ledger (``tokens.py``)
says what was sent and received when. This module decides the *span* each
row's figure covers, as a pure function of the reading, the plan record and
the settings, and shapes the result for the views. It plays the role
``pace.py`` plays for the pace marker. The rules as users see them are in
``docs/tokens.md``; what follows is how they are derived.

A window's span starts ``resets_at`` minus its length, rounded to the
second: the usage API reports ``resets_at`` with sub-second jitter on a grid
(ten minutes for the 5-hour window, whole hours for the weekly ones, on the
readings checked), so the start is exact once rounded. A window whose reset
has passed shows no figure, as the usage rows do. A 5-hour reading with no
``resets_at`` means no window was open when it was read; while that reading
is younger than five hours, every request sent since it opened the current
window, so the figure since the reading is exact.

The billing period is taken to renew on the subscription's monthly
anniversary when the plan record carries ``subscriptionCreatedAt`` (Claude
Code 2.1.287 reads that field from the same profile endpoint; nothing cswap
reads states the renewal date), floored to the hour the ledger
rolls history up by: the period turns at that whole hour, so the minutes
before the anchor's own minute count in the new period, as the hourly sums
count them. A subscription whose first hour has not begun is not an anchor
yet. Otherwise the period starts at local midnight of the
``tokens.billingDay`` setting, or of the first of the month, at that date's
own UTC offset; where that offset is not a whole number of hours, at the
next whole hour, so the hourly sums hold the period's first hour whole and
``since`` still names the local date.

The previous billing period is the one in force a second before the
current one began, by the same rules, and ends where the current one
begins; both bounds are whole hours, so the hourly sums hold it exactly.
For a subscription whose current period is its first, it is the month
before instead, by the same anniversary, so that it too spans a month and
not the setting's or the calendar's stretch before the subscription began.
The views show its figure only while at least ``PREVIOUS_MIN_PERCENT`` of
it lies at or after the history start (``tokens.Coverage.history_from``),
as a lower bound while it starts before then or transcripts are unread.
Below that they leave it out, with one note naming the day the history
starts; while that start is unknown, they leave it out under the
still-reading note.

The periods before those two (``billing_periods``) follow the current
period's rule month by month: by the anniversary, also before the
subscription began, as for the month before a first period; else by the
setting's or the calendar's local midnight.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from claude_swap import oauth, pace
from claude_swap.poll_policy import parse_reset_ts
from claude_swap.tokens import FIVE_HOUR_S, Count, Span

_HOUR_S = 3600

ANCHOR_SUBSCRIPTION = "subscription"
ANCHOR_SETTING = "setting"
ANCHOR_CALENDAR = "calendar"

# Least percent of the previous period at or after the history start for its figure to show.
PREVIOUS_MIN_PERCENT = 90


@dataclass(frozen=True)
class Figure:
    """One figure of the views.

    Tokens sent and received since ``start``, or from ``start`` to ``end``
    for a period that has closed. ``complete`` is False while unread
    transcripts could add to it.
    """

    start: float
    sent: int
    received: int
    complete: bool
    end: float | None = None


@dataclass(frozen=True)
class AccountTokens:
    """One account's figures.

    The billing period (``anchor`` says what started it), the 5h and 7d
    windows, the per-model windows by name, and the billing period before
    the current one (``previous``). A window without a span has no figure
    (None).
    """

    period: Figure | None
    anchor: str
    five_hour: Figure | None
    seven_day: Figure | None
    scoped: dict[str, Figure]
    previous: Figure | None = None

    def figure(self, label: str) -> Figure | None:
        """The figure of a usage row by its label (``oauth.FIVE_HOUR_LABEL``,
        ``7d`` or a scoped window's name)."""
        if label == oauth.FIVE_HOUR_LABEL:
            return self.five_hour
        if label == "7d":
            return self.seven_day
        return self.scoped.get(label)

    def figures(self) -> list[Figure]:
        """Return every figure the account shows: the period, then its windows.

        The previous period is left out: the views show it only when enough
        of it was read (``shows_previous``).
        """
        return [
            figure
            for figure in (self.period, self.five_hour, self.seven_day, *self.scoped.values())
            if figure is not None
        ]


def window_start(
    window: dict | None, length_s: float, fetched_at: float | None, now: float
) -> float | None:
    """When the window a reading describes began, or None for no figure
    (module docstring)."""
    if not isinstance(window, dict):
        return None
    if oauth.window_reset_passed(window, now):
        return None
    resets_at = parse_reset_ts(window.get("resets_at"))
    if resets_at is not None:
        return float(round(resets_at)) - length_s
    pct = window.get("pct")
    if (
        isinstance(pct, (int, float))
        and not isinstance(pct, bool)
        and pct == 0
        and fetched_at is not None
        and now - fetched_at < length_s
    ):
        return fetched_at
    return None


def model_fragment(name: str) -> str:
    """The piece of a model id that a scoped window's display name selects:
    ``"Fable"`` -> ``"fable"`` (``claude-fable-5-1``), ``"Opus 4.8"`` ->
    ``"opus-4-8"``, which ``claude-opus-5-5`` does not contain."""
    return re.sub(r"[\s.]+", "-", name.strip().lower())


def period_start(
    anchor_ts: float | None, billing_day: int | None, now: float
) -> tuple[float, str]:
    """When the current billing period began and which anchor decided it
    (module docstring)."""
    if anchor_ts is not None and _floor_hour(anchor_ts) <= now:
        anchor = datetime.fromtimestamp(anchor_ts, tz=timezone.utc)
        current = datetime.fromtimestamp(now, tz=timezone.utc)
        year, month = current.year, current.month
        start = _floor_hour(_anniversary(anchor, year, month).timestamp())
        if start > now:
            year, month = _month_before(year, month)
            start = _floor_hour(_anniversary(anchor, year, month).timestamp())
        return start, ANCHOR_SUBSCRIPTION
    day = billing_day if billing_day is not None else 1
    label = ANCHOR_SETTING if billing_day is not None else ANCHOR_CALENDAR
    local = datetime.fromtimestamp(now)
    year, month = local.year, local.month
    start = _local_midnight(year, month, day)
    if start > now:
        year, month = _month_before(year, month)
        start = _local_midnight(year, month, day)
    return start, label


def period_bounds(
    anchor_ts: float | None, billing_day: int | None, now: float
) -> tuple[float, float, str]:
    """Return the previous period's start, the current one's, and its anchor.

    The previous billing period ends where the current one begins (module
    docstring).
    """
    start, anchor = period_start(anchor_ts, billing_day, now)
    if anchor == ANCHOR_SUBSCRIPTION and start == _floor_hour(anchor_ts):
        # The subscription's first period: the month before, by its anniversary.
        first = datetime.fromtimestamp(start, tz=timezone.utc)
        year, month = _month_before(first.year, first.month)
        created = datetime.fromtimestamp(anchor_ts, tz=timezone.utc)
        return _floor_hour(_anniversary(created, year, month).timestamp()), start, anchor
    previous, _anchor = period_start(anchor_ts, billing_day, start - 1)
    return previous, start, anchor


def billing_periods(
    anchor_ts: float | None, billing_day: int | None, now: float, since: float
) -> tuple[list[tuple[float, float]], str]:
    """Return the billing periods that end after ``since``, oldest first, and their anchor.

    Each period is ``(start, end)``. The last is the current one, which ends
    where the next begins, and the one before it is :func:`period_bounds`'
    previous period; the others step back month by month by the same rule
    (module docstring). ``since`` is a time, not minus infinity.
    """
    start, anchor = period_start(anchor_ts, billing_day, now)
    if anchor == ANCHOR_SUBSCRIPTION:
        created = datetime.fromtimestamp(anchor_ts, tz=timezone.utc)
        current = datetime.fromtimestamp(start, tz=timezone.utc)

        def begins(year: int, month: int) -> float:
            return _floor_hour(_anniversary(created, year, month).timestamp())
    else:
        day = billing_day if billing_day is not None else 1
        current = datetime.fromtimestamp(start)

        def begins(year: int, month: int) -> float:
            return _local_midnight(year, month, day)

    year, month = current.year, current.month
    end = begins(*((year, month + 1) if month < 12 else (year + 1, 1)))
    if anchor != ANCHOR_SUBSCRIPTION and anchor_ts is not None and _floor_hour(anchor_ts) < end:
        end = _floor_hour(anchor_ts)  # a subscription that begins first starts the next period
    periods = [(start, end)]
    while periods[-1][0] > since:
        year, month = _month_before(year, month)
        periods.append((begins(year, month), periods[-1][0]))
    periods.reverse()
    return periods, anchor


def shows_previous(previous: Figure, history_from: float | None) -> bool:
    """Whether the views show the previous period's figure.

    They do while at least ``PREVIOUS_MIN_PERCENT`` of it lies at or after
    ``history_from``, compared in whole seconds so that exactly that share
    shows; never while the history start is unknown.
    """
    if history_from is None or previous.end is None or previous.end <= previous.start:
        return False
    covered = max(0.0, previous.end - max(previous.start, history_from))
    return covered * 100 >= (previous.end - previous.start) * PREVIOUS_MIN_PERCENT


def _floor_hour(ts: float) -> float:
    """``ts`` floored to the whole hour, as the ledger's hourly sums are."""
    return float(int(ts // _HOUR_S) * _HOUR_S)


def _month_before(year: int, month: int) -> tuple[int, int]:
    return (year, month - 1) if month > 1 else (year - 1, 12)


def _anniversary(anchor: datetime, year: int, month: int) -> datetime:
    """The anchor's time of day on its day of ``month``, clamped to the
    month's length (a subscription started on the 31st renews on the 30th
    of a shorter month)."""
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return anchor.replace(year=year, month=month, day=day)


def _local_midnight(year: int, month: int, day: int) -> float:
    """Local midnight of ``day`` of ``month``, clamped to the month's length,
    at that date's own UTC offset (a naive time takes it), raised to the next
    whole hour where the offset is not one (module docstring)."""
    day = min(day, calendar.monthrange(year, month)[1])
    midnight = datetime(year, month, day).timestamp()
    return -(-midnight // _HOUR_S) * _HOUR_S


def account_spans(
    tag: str,
    usage: dict | None,
    fetched_at: float | None,
    anchor_ts: float | None,
    billing_day: int | None,
    now: float,
) -> tuple[dict[str, Span], str]:
    """Return the spans one account's rows show, and the period's anchor label.

    The spans are keyed ``period``, ``previous``, ``five_hour``,
    ``seven_day`` and ``scoped:<name>``. ``previous`` is the billing period
    before the current one, which ends where ``period`` starts. ``usage`` is
    the account's last good reading, or None when it has none (then only the
    two periods are counted).
    """
    spans: dict[str, Span] = {}
    previous, start, anchor = period_bounds(anchor_ts, billing_day, now)
    spans["period"] = Span(tag, start)
    spans["previous"] = Span(tag, previous, end=start)
    if not isinstance(usage, dict):
        return spans, anchor
    for key, label, length in (
        ("five_hour", "five_hour", FIVE_HOUR_S),
        ("seven_day", "seven_day", pace.WEEKLY_PERIOD_S),
    ):
        start = window_start(usage.get(key), length, fetched_at, now)
        if start is not None:
            spans[label] = Span(tag, start)
    for window in usage.get("scoped") or []:
        if not isinstance(window, dict) or not isinstance(window.get("name"), str):
            continue
        start = window_start(window, pace.WEEKLY_PERIOD_S, fetched_at, now)
        if start is not None:
            spans[f"scoped:{window['name']}"] = Span(tag, start, model_fragment(window["name"]))
    return spans, anchor


def assemble(spans: dict[str, Span], counts: dict[str, Count], anchor: str) -> AccountTokens:
    """The figures of one account from its spans and their counts."""
    def figure(key: str) -> Figure | None:
        span, count = spans.get(key), counts.get(key)
        if span is None or count is None:
            return None
        return Figure(span.start, count.sent, count.received, count.complete, span.end)

    scoped = {
        key.removeprefix("scoped:"): fig
        for key in spans
        if key.startswith("scoped:") and (fig := figure(key)) is not None
    }
    return AccountTokens(
        period=figure("period"),
        anchor=anchor,
        five_hour=figure("five_hour"),
        seven_day=figure("seven_day"),
        scoped=scoped,
        previous=figure("previous"),
    )
