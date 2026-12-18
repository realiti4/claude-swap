"""Each per-model weekly limit in this computer's tokens.

``cswap tokens --graph --quota`` sets the tokens this computer sent in each
per-model weekly window (Fable and the like) beside the usage readings
``usage_readings`` recorded of that window. A week's figure is the weighted
tokens (:class:`Weights`) sent from the week's start up to a moment its
reading stood at a whole percent from :data:`MIN_PCT` to :data:`MAX_PCT`,
times 100, divided by that percent: what a whole limit holds at that rate,
in this computer's tokens ("local tokens per server percent"). Use this
computer cannot see makes a figure low, and tokens credited to the wrong
account move it either way. This module decides the weeks, their figures
and the marks as a pure function of each account's stored usage reading,
plan record and token history and of the recorded readings; it reads no
file. ``graph_quota.py`` draws them.

Weeks
-----
A row's weeks follow its window's schedule (``token_series.weekly_bounds``)
through the reset of the account's stored reading, else the newest one
recorded (``token_series.weekly_anchor``). A reading belongs to the week
whose end lies within ``usage_readings.RESET_TOLERANCE_S`` of its reset, if
it was taken before that reset. While its reset lies ahead, the stored
reading counts as one more of the running week, taken when it was fetched,
since the recorder skips a reading that has not changed; a closed week has
the recorded ones alone, which the next fetch leaves as they are. A week
is summed from the hour that holds its start, as the hourly sums hold it
(weekly windows start on whole hours, ``token_windows``).

Which reading
-------------
A week's readings are taken in time order, and one whose whole percent is
below an earlier one's ends them: the count restarted (a limit reset or a
grant), so it and the later ones are left out. A whole percent stood from
the first reading that shows it to the last. The week takes the highest
percent from MIN_PCT to MAX_PCT with a moment the token history cuts at
exactly: while the week runs, that first reading, which the requests kept
one by one cover; once it has closed, the first whole hour from that
reading to the last, which the hourly sums cut at too. A closed week's
readings and sums are then kept as they are, so its figure stays what it
was when the week ended. The server's percentage is read in whole
percents, so a figure can be up to 1/pct off (5 % at 20 %).

Counted in full
---------------
A week counts only when its sum is final (``token_series.complete``, for
the window's models) and the recorded readings were read back to its
start. A row's ``median`` is over its closed weeks counted above 0,
``last`` is the latest of them, and ``change`` sets ``last`` against the
median of the weeks before it, once :data:`CHANGE_MIN_WEEKS` of them are.

Marks and scales
----------------
Per window and plan (``subscription.plan_label``), an account whose median
lies more than :data:`OUTLIER_FACTOR` from the median of the plan's medians
is marked, once :data:`OUTLIER_MIN_ACCOUNTS` of them are known; the
accounts without a plan record form a group of their own, in which none is
marked. A plan's scale is the largest figure of its unmarked accounts. Both
are taken over every account, whichever are drawn, so naming accounts
changes no mark and no bar.
"""

from __future__ import annotations

import bisect
import math
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import NamedTuple

from claude_swap import subscription, token_series, token_windows
from claude_swap.token_series import TokenIndex
from claude_swap.tokens import Coverage
from claude_swap.usage_readings import RESET_TOLERANCE_S, Point

# The whole percents a week's figure is taken at: below 20 one percent of
# rounding is over 5 % of the figure, and at 100 the limit stopped the use.
MIN_PCT, MAX_PCT = 20, 99
# A row's change shows once this many counted weeks precede its last one.
CHANGE_MIN_WEEKS = 3
# An account whose median lies more than this factor from its plan's median
# is marked, once that many of the plan's accounts have a median.
OUTLIER_FACTOR = 1.5
OUTLIER_MIN_ACCOUNTS = 3
_HOUR_S = 3600

# Why a week is not counted in full (Week.cause): it began before the
# history this computer has read, transcripts that could add to it are
# unread, no percent of it can be cut exactly, or its readings were not read.
BEFORE, UNREAD, UNCUT, LATE = "before", "unread", "uncut", "late"


class Weights(NamedTuple):
    """What a token of each kind weighs against an input token in a week's
    figure.

    :data:`WEIGHTS` holds the standard multipliers of Anthropic's API price
    list (https://platform.claude.com/docs/en/about-claude/pricing): a cache
    write at the 5-minute cache's "1.25x base input price" (the 1-hour
    cache's is 2x), a cache read at the standard 0.1x, and output at five
    times input, as on every model the list prices. Its cache-read lines
    are::

        Cache hits and refreshes on Claude Fable 5.2, Claude Mythos 5.2,
        Claude Fable 5.1, and Claude Mythos 5.1 are priced at 0.025x the
        base input price.
        Cache hits and refreshes on Claude Opus 5.5 and Claude Sonnet 5.5
        are priced at 0.05x the base input price.
        All other models use the standard 0.1x multiplier.

    How a subscription's percentage weighs tokens is not published, so one
    set of weights for every model is a model of it, kept fixed so that
    weeks compare; it weighs a Fable cache read four times its price and an
    Opus 5.5 one twice.
    """

    input: float
    cache_write: float
    cache_read: float
    output: float


WEIGHTS = Weights(input=1.0, cache_write=1.25, cache_read=0.1, output=5.0)


@dataclass(frozen=True)
class Account:
    """One managed account as the quota reads it: its slot ``number``,
    identity ``tag``, stored plan ``record`` (None when never read), last
    good usage reading (``usage``, None when it has none) and when that was
    taken, and its token history (``index``)."""

    number: int
    tag: str
    record: dict | None
    usage: dict | None
    fetched_at: float | None
    index: TokenIndex


@dataclass(frozen=True)
class Week:
    """One week of a row, from ``start`` to ``end`` (module docstring).

    ``current`` marks the week still running. ``pct`` is the whole percent
    its figure is taken at and ``at`` the moment cut at, None while it has
    no reading from MIN_PCT to MAX_PCT, or ``at`` alone while that percent
    has no moment to cut at. ``value`` is the figure (local tokens per
    server percent) when the week is counted in full, else ``cause`` says
    why it is not.
    """

    start: float
    end: float
    current: bool = False
    pct: int | None = None
    at: float | None = None
    value: float | None = None
    cause: str | None = None


@dataclass(frozen=True)
class Row:
    """One account's weeks of one per-model window, oldest first.

    ``plan`` is its plan's label and ``record`` the plan record, both None
    without a record; ``now`` the stored reading's percentage
    while the week it describes runs; ``median`` and ``last`` those of its
    closed weeks counted above 0, ``change`` the last against the median of
    the weeks before it (a fraction), and ``marked`` whether its median lies
    too far from its plan's (module docstring).
    """

    number: int
    plan: str | None
    record: dict | None
    weeks: tuple[Week, ...]
    now: float | None = None
    median: float | None = None
    last: float | None = None
    change: float | None = None
    marked: bool = False


@dataclass(frozen=True)
class Block:
    """One per-model window (``name``) and the rows drawn of it, grouped by
    plan in the order of their first account, each group in list order;
    ``scales`` maps each plan to its scale (module docstring)."""

    name: str
    rows: tuple[Row, ...]
    scales: Mapping[str | None, float]


@dataclass(frozen=True)
class QuotaGraph:
    """What ``cswap tokens --graph --quota`` draws as of ``now``.

    ``coverage`` is how far the ledger has read, None when nothing was
    (``failed`` when an error stopped the read, else Claude Code has no
    transcripts here); ``readings_from`` when the recorded readings begin,
    None when none is; ``recording`` whether usage readings are recorded
    (``tokens.show``); ``complete_from`` the time from which they were read
    (``usage_readings.scoped_points``), which a week that starts before it
    is not counted for. There are blocks only with both coverage and
    readings.
    """

    blocks: tuple[Block, ...]
    coverage: Coverage | None
    now: float
    readings_from: float | None = None
    recording: bool = True
    failed: bool = False
    complete_from: float | None = None


def weighted(sent: int, received: int, cache_read: int, cache_write: int, weights: Weights = WEIGHTS) -> float:
    """Tokens weighted by kind (:class:`Weights`); ``cache_read`` and
    ``cache_write`` are part of ``sent``."""
    return (
        (sent - cache_read - cache_write) * weights.input
        + cache_write * weights.cache_write
        + cache_read * weights.cache_read
        + received * weights.output
    )


def usable(points: Iterable[Point]) -> list[Point]:
    """``points`` in time order, up to the first whose whole percent is below
    an earlier one's (module docstring, "Which reading")."""
    out: list[Point] = []
    top = -math.inf
    for point in sorted(points, key=lambda point: point.ts):
        whole = math.floor(point.pct)
        if whole < top:
            break
        top = whole
        out.append(point)
    return out


def cut(first: float, last: float, ingest_from: float, closed: bool) -> float | None:
    """The moment a percent read from ``first`` to ``last`` is cut at:
    ``first`` while its week runs and the requests kept one by one (from
    ``ingest_from``) cover it, else the first whole hour from ``first`` to
    ``last``; None when there is none."""
    if not closed and first >= ingest_from:
        return first
    hour = math.ceil(first / _HOUR_S) * _HOUR_S
    return float(hour) if hour <= last else None


def choose(points: Sequence[Point], ingest_from: float, closed: bool) -> tuple[int, float | None] | None:
    """The whole percent from MIN_PCT to MAX_PCT a week's figure is taken at
    among its usable ``points``, and the moment cut at: the highest percent
    that has one, else the highest, at None; None without such a percent."""
    spans: dict[int, tuple[float, float]] = {}
    for point in points:
        whole = math.floor(point.pct)
        if MIN_PCT <= whole <= MAX_PCT:
            first, _last = spans.get(whole, (point.ts, point.ts))
            spans[whole] = (first, point.ts)
    for whole in sorted(spans, reverse=True):
        at = cut(*spans[whole], ingest_from, closed)
        if at is not None:
            return whole, at
    return (max(spans), None) if spans else None


def week(
    start: float,
    end: float,
    now: float,
    points: Sequence[Point],
    index: TokenIndex,
    fragment: str,
    coverage: Coverage,
    complete_from: float,
) -> Week:
    """The week from ``start`` to ``end`` as of ``now``, from its readings
    ``points`` and the history ``index`` of the models ``fragment`` selects;
    the readings were read back to ``complete_from`` (module docstring)."""
    current = start <= now < end
    if start < complete_from:
        return Week(start, end, current, cause=LATE)
    chosen = choose(usable(points), coverage.ingest_from, closed=not current)
    if chosen is None:
        return Week(start, end, current)
    pct, at = chosen
    if at is None:
        return Week(start, end, current, pct, cause=UNCUT)
    begin = math.floor(start / _HOUR_S) * _HOUR_S
    if not token_series.complete(begin, at, coverage, fragment):
        cause = BEFORE if token_series.before_history(begin, coverage, per_model=True) else UNREAD
        return Week(start, end, current, pct, at, cause=cause)
    sent, received, cache_read, cache_write = index.window(begin, at, fragment)
    return Week(start, end, current, pct, at, weighted(sent, received, cache_read, cache_write) * 100 / pct)


def account_weeks(
    bounds: Sequence[tuple[float, float]],
    points: Iterable[Point],
    index: TokenIndex,
    fragment: str,
    coverage: Coverage,
    now: float,
    complete_from: float,
) -> tuple[Week, ...]:
    """The weeks of ``bounds``, oldest first, each from the ``points`` that
    belong to it (module docstring, "Weeks")."""
    ends = [end for _start, end in bounds]
    belong: list[list[Point]] = [[] for _ in bounds]
    for point in points:
        if point.ts >= point.reset:
            continue
        i = bisect.bisect_left(ends, point.reset - RESET_TOLERANCE_S)
        if i < len(ends) and ends[i] - point.reset <= RESET_TOLERANCE_S:
            belong[i].append(point)
    return tuple(
        week(start, end, now, belong[i], index, fragment, coverage, complete_from)
        for i, (start, end) in enumerate(bounds)
    )


def summary(weeks: Sequence[Week]) -> tuple[float | None, float | None, float | None]:
    """A row's ``median``, ``last`` and ``change`` (module docstring,
    "Counted in full"), None where it has none."""
    values = [w.value for w in weeks if not w.current and w.value is not None and w.value > 0]
    if not values:
        return None, None, None
    before = values[:-1]
    change = values[-1] / statistics.median(before) - 1 if len(before) >= CHANGE_MIN_WEEKS else None
    return statistics.median(values), values[-1], change


def _pct(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def account_rows(
    account: Account,
    points: Mapping[tuple[str, str], Sequence[Point]],
    coverage: Coverage,
    now: float,
    since: float,
    complete_from: float,
) -> list[tuple[str, Row]]:
    """One account's rows from the week that holds ``since``, each with the
    name of its window: one per per-model window its stored reading names,
    in the reading's order, then one per other window its recorded readings
    name, by name; none for a window with no reset to place weeks by."""
    usage = account.usage if isinstance(account.usage, dict) else {}
    stored: dict[str, dict] = {}
    for window in usage.get("scoped") or ():
        if isinstance(window, dict) and isinstance(window.get("name"), str):
            stored.setdefault(window["name"], window)
    recorded_names = {name for tag, name in points if tag == account.tag}
    plan = account.record.get("plan") if isinstance(account.record, dict) else None
    label = subscription.plan_label(plan) if isinstance(plan, dict) else None
    rows = []
    for name in [*stored, *sorted(recorded_names - stored.keys())]:
        recorded = points.get((account.tag, name), ())
        window = stored.get(name, {})
        bounds = token_series.weekly_bounds(
            token_series.weekly_anchor(window.get("resets_at"), [point.reset for point in recorded]), now, since
        )
        if not bounds:
            continue
        readings = list(recorded)
        pct, reset = _pct(window.get("pct")), token_series.weekly_anchor(window.get("resets_at"))
        running = pct is not None and reset is not None and reset > now
        if running and account.fetched_at is not None:
            readings.append(Point(account.fetched_at, pct, reset))
        weeks = account_weeks(
            bounds, readings, account.index, token_windows.model_fragment(name), coverage, now, complete_from
        )
        median, last, change = summary(weeks)
        rows.append((name, Row(
            account.number, label, account.record, weeks,
            pct if running else None, median, last, change,
        )))
    return rows


def _marked(rows: Sequence[Row]) -> set[int]:
    """The numbers of the rows of one plan whose median lies more than
    OUTLIER_FACTOR from the median of their medians, once enough are known."""
    medians = {row.number: row.median for row in rows if row.median is not None}
    if len(medians) < OUTLIER_MIN_ACCOUNTS:
        return set()
    centre = statistics.median(medians.values())
    return {
        number for number, median in medians.items()
        if not centre / OUTLIER_FACTOR <= median <= centre * OUTLIER_FACTOR
    }


def _scale(rows: Sequence[Row]) -> float:
    """The largest figure of the unmarked ``rows`` of one plan, of every row
    when they have none, and 0 without a figure."""
    for kept in ([row for row in rows if not row.marked], rows):
        values = [w.value for row in kept for w in row.weeks if w.value]
        if values:
            return max(values)
    return 0.0


def blocks(
    accounts: Sequence[Account],
    points: Mapping[tuple[str, str], Sequence[Point]],
    coverage: Coverage,
    now: float,
    since: float,
    complete_from: float,
    drawn: Collection[int] | None = None,
) -> tuple[Block, ...]:
    """Every per-model window's block as of ``now``, from the week that holds
    ``since``.

    ``accounts`` are every managed account in list order; ``points`` the
    recorded readings by identity tag and window name
    (``usage_readings.scoped_points``), read back to ``complete_from``.
    Marks and scales are taken over every account; the rows are those of
    the accounts numbered in ``drawn`` (every account for None), and a
    window without one has no block. Blocks follow the order in which the
    accounts first name their windows.
    """
    by_name: dict[str, list[Row]] = {}
    for account in accounts:
        for name, row in account_rows(account, points, coverage, now, since, complete_from):
            by_name.setdefault(name, []).append(row)
    out = []
    for name, rows in by_name.items():
        plans: dict[str | None, list[Row]] = {}
        for row in rows:
            plans.setdefault(row.plan, []).append(row)
        marked = set().union(*(_marked(group) for plan, group in plans.items() if plan is not None))
        rows = [replace(row, marked=row.number in marked) for row in rows]
        scales = {plan: _scale([row for row in rows if row.plan == plan]) for plan in plans}
        shown = [row for row in rows if drawn is None or row.number in drawn]
        order = dict.fromkeys(row.plan for row in shown)
        if shown:
            out.append(Block(name, tuple(row for plan in order for row in shown if row.plan == plan), scales))
    return tuple(out)
