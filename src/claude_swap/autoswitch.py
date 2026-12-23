"""Auto-switch engine: poll usage, switch accounts before they hit rate limits.

``AutoSwitchEngine`` is UI-agnostic — no printing, no argparse, no TUI
imports. It composes a :class:`ClaudeAccountSwitcher`, evaluates a threshold
policy each :meth:`~AutoSwitchEngine.tick`, and reports everything through
typed events handed to an ``on_event`` callback; the CLI renders them as
human lines or JSONL, and any future frontend (TUI dashboard, menubar) can
consume the same stream.

Policy in one paragraph: when any of the active account's usage windows (5h,
7d, and the per-model windows named by ``settings.model``) reaches its own
switch line — that account's **effective threshold** (its per-account
override where one is set, otherwise ``settings.threshold``), or
``settings.weekly_threshold`` for the windows that reset weekly once that is
set — switch to the candidate with the most headroom measured against its
own lines (see ``lines.py``; with one line it is plain ``100 - max pct``) —
proactively, so the old account is
still valid while a running Claude Code picks the new one up (this is what
makes the macOS ~30s Keychain cache latency harmless). Candidates must sit
below every one of their lines and beat the active account by
``hysteresis_pct`` points so two accounts hovering at a line never
ping-pong, and a ``cooldown_seconds`` floor bounds the switch rate (bypassed
only when the active account is hard at its limit). Physical questions —
exhausted, at its limit, when does quota return — read the raw percentages. Before
activation the target's token is *freshened* (refreshed if it expires within
10 minutes — twice Claude Code's refresh buffer, so a running Claude Code's
under-lock re-read sees a fresh token and aborts its own refresh); a target
whose refresh token is dead gets quarantined instead of activated. When the
active account's own usage becomes unreadable for ``unhealthy_ticks``
consecutive ticks, the engine fails over to any healthy candidate. When it is
a 429 that keeps the active account's usage from being refreshed, the engine
instead leaves only for an account it has just measured with room to spare
(``_active_reading_blind``).

Cooldown and quarantine persist in ``<backup_root>/autoswitch_state.json``
(so cron-driven ``cswap auto --once`` ticks behave across processes), mutated
read-modify-write under a dedicated file lock.
"""

from __future__ import annotations

import enum
import importlib
import json
import logging
import math
import random
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

from claude_swap import oauth, poll_policy
from claude_swap.exceptions import ClaudeSwitchError, LockError, TargetSlotError
from claude_swap.json_output import SCHEMA_VERSION, USAGE_TOKEN_EXPIRED
from claude_swap.lines import (
    BindingWindow,
    binding_window,
    line_room,
    weekly_capped,
    window_line,
)
from claude_swap.locking import FileLock
from claude_swap.logging_config import decision_logger
from claude_swap.models import AccountPolicy
from claude_swap.poll_policy import (
    ESCALATION_MARGIN_PCT,
    RESET_SLACK_S,
    binding_pct,
)
from claude_swap.settings import (
    AutoSwitchSettings,
    atomic_write_json,
    load_settings,
    log_unrecognized_keys,
    parse_model_names,
)
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.usage_store import (
    STALE_OK_S,
    UsageEntry,
    due_candidate,
    plan_oversleeps_interval,
)

STATE_FILENAME = "autoswitch_state.json"
STATE_LOCK_FILENAME = ".autoswitch_state.lock"
STATE_SCHEMA_VERSION = 1
# Held for the lifetime of a LIVE engine; a second one starts dry-run.
LIVE_LOCK_FILENAME = ".auto-live.lock"

_logger = logging.getLogger("claude-swap")

# Systemic freshen refusals, MOST ACTIONABLE FIRST. Deterministic conditions
# that every candidate hits identically, so the tick reports one of them —
# and the order decides which, because reporting the wrong one is how a cause
# needing a human hides behind one that clears itself. store-unmirrored and
# invalid_client stay until somebody unsets an env var or fixes a client
# registration, and stash-unreadable until they unlock a keychain, fix a mode,
# or purge the row; consume-busy is gone by the next pass. stash-unreadable is
# the one that is per-SLOT rather than global, which costs nothing here: this
# message is only ever emitted when NO candidate freshened, so naming the real
# cause of the only slot that had one beats "(network?)".
_SYSTEMIC_MESSAGES = {
    "store-unmirrored": "CLAUDE_SECURESTORAGE_CONFIG_DIR is set — unset it or "
                        "run cswap from a normal shell",
    "invalid_client": "cswap's OAuth client was rejected — systemic, not this "
                      "account",
    "stash-unreadable": "a stashed successor is unreadable — unlock the "
                        "keychain or fix the file, then retry; "
                        "`cswap unclaimed` inspects it",
    "consume-busy": "another cswap surface holds the slot — retries next pass",
}
# Insertion order IS the precedence order, so the remedy and its rank cannot
# drift apart.
_SYSTEMIC_STATUSES = tuple(_SYSTEMIC_MESSAGES)

# Freshen targets whose access token expires within this window: twice Claude
# Code's own 5-minute refresh buffer, so its post-lock "abort refresh if not
# expired" re-read holds with margin after our swap.
FRESHEN_BUFFER_MS = 10 * 60 * 1000

# Sleep caps around a known quota reset (RESET_SLACK_S lives in poll_policy
# with the rest of the cadence numbers). Recheck at the exhausted-account poll
# cadence: providers can grant quota before the previously reported reset, and
# a long engine sleep must not suppress the fetch that discovers it.
MAX_SLEEP_S = poll_policy.EXHAUSTED_INTERVAL_S
NO_RESET_FALLBACK_S = 300.0

# Idle-hold cap (elapsed, not ticks — the hold itself slows the cadence to
# NO_RESET_FALLBACK_S): an owned-and-expired token normally means Claude Code
# is idle and will self-heal on next use, but a *dead* refresh token with an
# active user would look identical forever, so after this long the engine
# falls back to normal unhealthy counting.
IDLE_HOLD_MAX_S = 30 * 60.0

# Margin on the reset axis for the no-return bar's release
# (`_left_account_recovered`): the account we left counts as recovered only
# once its binding reset has moved at least this much nearer. Five minutes is
# comfortably longer than one poll cycle, so measurement jitter on a reset
# timestamp cannot release the bar.
RECOVERY_HYSTERESIS_S = 300.0

# How near a peer's binding reset must be for the failover release in
# `_left_account_recovered` to trust it when the active's own reset reads
# unknown. A 5h window can be up to 5h from resetting, so 4h keeps most of a
# five-hour cycle inside it.
RECOVERY_HORIZON_S = 4 * 3600.0

# Anti-flap margin when every account is over its own switch lines, as a
# RATIO rather than percentage points: strictly-more is no margin at all — one
# point moves the engine, the target burns it back, and it ping-pongs. The cap
# below lets the reverse margin reopen after ordinary burn, so the no-return
# bar (`_no_return_account`), not this ratio, keeps the move one-way.
#
# CAPPED at SPENT_HEADROOM_PCT points (`_all_above_margin_met`). Uncapped, the
# ratio's margin grows with the active's headroom, so with the threshold at 80
# an active holding 10 points refused a peer holding 19: the engine stayed at
# 90% while an 81% account sat idle, and both lie above the line, where the
# only question left is which account has the most room. Below the cap the
# ratio is the smaller margin and still decides.
HORIZON_HEADROOM_RATIO = 2.0

# A headroom edge smaller than this is noise: a point is under ten minutes of
# work, less than two poll intervals. It caps the anti-flap margin above, and
# the no-return bar's release asks the account we left to have gained at least
# this much.
SPENT_HEADROOM_PCT = 3.0

# The wall of the primary (`_expiring_walk`): it is spent to a 1-point band and
# left at a 99% reading. Not 100: a departure at the limit is a live 429 the pin
# relays as a 401, which kills subagents. Every other account keeps
# SPENT_HEADROOM_PCT, and an account's own threshold replaces either.
PRIMARY_WALL_PCT = 1.0

# Waiting on the active is safe only while what must be spent by a sooner reset fits
# in this share of the fleet's burn until then, so demand that halves lapses nothing.
LAPSE_MARGIN = 0.5

# With a pin that keeps each live conversation on its account, the primary drains once
# this long at the burn is left to its wall: new work goes on to the next one.
DRAIN_S = 30 * 60.0

# An account not in use drains within this many DRAIN_S: it returns only once the burn
# has halved, or its rest could lapse.
DRAIN_AWAY = 2

# A draining account whose room is over this share of what the burn spends by its reset
# could lapse it: it is taken back, and does not drain again before that reset.
DRAIN_BACK = 0.2

# A latched reset is a row's own window within this: ``resets_at`` jitters.
_SAME_WINDOW_S = 3600.0

# The burn is read from the 7d rises of this long, over at least BURN_MIN_SPAN_S.
BURN_WINDOW_S = 3 * 3600.0
BURN_MIN_SPAN_S = 600.0

# The engine's own wake floor while the active is within two margins of that
# bar. With `intervalSeconds` at 360, the engine can
# read 96% at one tick and a wall at the next, never seeing the 3-point band
# it is supposed to act in. Set to `poll_policy.URGENT_INTERVAL_S`, the
# tightest cadence the planner will fetch a burning active at, because a wake
# inside `poll_policy.SERVE_TTL_S` (180s) of the last read is served from the
# store with no API call: looking this often is nearly free, and it lets the
# engine act on each urgent fetch the tick it lands instead of up to
# `interval_seconds` later. This and SPENT_HEADROOM_PCT are the calibration
# knobs if the fleet is ever measured walling from inside the band.
DANGER_INTERVAL_S = poll_policy.URGENT_INTERVAL_S


def proactive_switch_bar_pct(strategy: str, threshold: float) -> float:
    """The used-% a candidate is blocked at.

    Where the proactive arm fires, as a panel displays it, and also the
    value every landing-gate, ranking-key and
    label comparison in ``_rank_candidates_pass`` (and its TUI/decision-log
    mirrors) reads, except `dynamic_self_walled`, deliberately kept on the
    raw threshold (see its own comment).

    Under ``dynamic`` this is NOT ``settings.threshold`` — the proactive arm
    is gated on ``_about_to_wall`` (headroom <= SPENT_HEADROOM_PCT), measured
    against the dynamic-widened headroom (``_dynamic_active_headroom``), so
    the true bar is ``100 - SPENT_HEADROOM_PCT`` regardless of the configured
    threshold. `best`/`consume-first` still gate on the raw threshold, so
    they get it back unchanged (a panel printing
    ``settings.threshold`` under dynamic misreports the engine's real bar).
    """
    if strategy == "dynamic":
        return 100.0 - SPENT_HEADROOM_PCT
    return threshold


def _ruler(settings: AutoSwitchSettings) -> float:
    """The one threshold every account's windows are scored on
    (``lines.line_headroom``'s ``T``): the strategy's bar, so accounts on
    different own lines compare directly and ranking, hysteresis and recovery
    all pick the same window for one account."""
    return proactive_switch_bar_pct(settings.strategy, settings.threshold)


def _binding_at(
    value: dict | str | None,
    settings: AutoSwitchSettings,
    models: Sequence[str],
    threshold: float | None = None,
) -> BindingWindow | None:
    """The window binding one account under ``settings``' lines on the window
    set ``models`` (see ``lines.binding_window``), or None when it reports no
    window. ``threshold`` replaces ``settings.threshold`` as the 5h line (and
    the weekly lines while no weekly line is set): an account's own switch
    threshold, or the strategy's bar. The score stays on
    ``_ruler``'s one scale. A module function, not a method, so the
    static ranking pass (and the "Next best" panel through it) needs no
    engine instance."""
    return binding_window(
        oauth.relevant_windows(value if isinstance(value, dict) else None, models),
        settings.threshold if threshold is None else threshold,
        settings.weekly_threshold,
        scale=_ruler(settings),
    )


def _over_at(
    value: dict | str | None,
    settings: AutoSwitchSettings,
    models: Sequence[str],
    threshold: float | None = None,
) -> bool | None:
    """Whether any window is at or over its line (``_binding_at``'s verdict);
    None when the account reports no window."""
    binding = _binding_at(value, settings, models, threshold)
    return None if binding is None else binding.over


def _room_at(
    value: dict | str | None,
    settings: AutoSwitchSettings,
    models: Sequence[str],
    line: float,
) -> float | None:
    """Points left before one account's nearest line under ``settings``' lines
    on the window set ``models`` (see ``lines.line_room``), or None when it
    reports no window. Same inputs as ``_binding_at``."""
    return line_room(
        oauth.relevant_windows(value if isinstance(value, dict) else None, models),
        line,
        settings.weekly_threshold,
    )


# Strategies that rank by soonest weekly reset rather than most headroom.
# `dynamic` shares consume-first's ranking key (and every gate keyed on the
# below-threshold "consume-first" trigger, which this literal also drives —
# `trigger = settings.strategy` when the strategy is one of these) and adds
# its own behaviour on top, gated separately on `settings.strategy ==
# "dynamic"` so `consume-first` itself is untouched by that addition.
CONSUME_FIRST_STRATEGIES = ("consume-first", "dynamic")

# Triggers a switch is still subject to the ordinary cooldown/freshness gates
# under, alongside the existing proactive/consume-first set (`dynamic`'s
# `alternation` — a discretionary, healthy-active move, gated exactly like
# `proactive` so it cannot bypass either check by being new).
_COOLDOWN_GATED_TRIGGERS = (
    "proactive", "alternation", "priority", "active-stale", *CONSUME_FIRST_STRATEGIES,
)
_FRESHEN_GATED_TRIGGERS = ("proactive", "alternation", "failover", *CONSUME_FIRST_STRATEGIES)


def _capped_weekly_line(
    cap: float | None, weekly: float | None, threshold: float
) -> float | None:
    """The weekly input cadence and escalation read: the active's weekly cap
    folded into the weekly line (the 5h line stands in while none is set), so
    the urgent band and the escalation fetch open before the cap, not after."""
    if cap is None or cap >= 100.0:
        return weekly
    return min(cap, threshold if weekly is None else weekly)


def _wall_headroom(own_bar: float | None, default: float = SPENT_HEADROOM_PCT) -> float:
    """The headroom `dynamic` calls walled for one account: its own switch
    threshold (the ``threshold`` key, a used-%) when it has one, else ``default``
    (``SPENT_HEADROOM_PCT``; the primary's is ``PRIMARY_WALL_PCT``). The one place
    a per-account bar becomes a wall, so the land bar and the hold bar of an
    account stay the same number."""
    return default if own_bar is None else 100.0 - own_bar


def over_own_threshold(
    num: str,
    usage: Mapping[str, dict | str | None],
    settings: AutoSwitchSettings,
    models: Sequence[str],
    bars: Mapping[str, float],
) -> bool:
    """Whether ``num`` sits at or over its OWN switch threshold (`dynamic`: raw binding
    headroom against its own wall, every window alike; the others: any window at its
    line), the line the trigger classifies an active account by. A fleet-wide model
    blackout widens only the ACTIVE's verdict (`_dynamic_active_headroom`), never a
    peer's. The tick and the "Next best" panel drop such a peer at candidate selection,
    so no trigger or regime lands on it. ``bars.get`` reads the overrides only: an
    account without one, and a reading that carries no window, is never over."""
    own = bars.get(num)
    if own is None:
        return False
    value = usage.get(num)
    if settings.strategy != "dynamic":
        return bool(_over_at(value, settings, models, own))
    h = oauth.account_headroom(value if isinstance(value, dict) else None, models)
    return h is not None and h <= _wall_headroom(own)


def _departure_wall(
    current: str | None, expiring: Sequence[str], bars: Mapping[str, float]
) -> float:
    """The headroom the active leaves at: its own bar's, else ``PRIMARY_WALL_PCT`` when
    it is the primary (``expiring``, the walk's account) or only drains (`_DrainTo`),
    else ``SPENT_HEADROOM_PCT``."""
    primary = current in expiring or any(isinstance(n, _DrainTo) for n in expiring)
    return _wall_headroom(
        bars.get(current), PRIMARY_WALL_PCT if primary else SPENT_HEADROOM_PCT
    )


def _about_to_wall(
    active_headroom: float | None, wall: float = SPENT_HEADROOM_PCT
) -> bool:
    """Whether the active account's binding headroom is at the wall.

    THE ONE predicate `dynamic`'s proactive-arm trigger classification and
    its ranking pass both read: a second, independently-written copy
    is exactly the kind of two-call-site drift this file guards against
    (see ``_dynamic_active_headroom``'s docstring).
    """
    return (active_headroom or 0.0) <= wall


def _cooldown_yields_to_the_wall(
    strategy: str,
    active_headroom: float | None,
    wall: float = SPENT_HEADROOM_PCT,
) -> bool:
    """Whether the anti-flap cooldown must stand aside.

    The land bar and the hold bar are the same number. `_rank_dynamic_
    candidates` drops every candidate at `h <= SPENT_HEADROOM_PCT` and the
    landing-healthy gate needs `h > SPENT_HEADROOM_PCT`, so the engine
    REFUSES to land on an account down here — while
    `_classify_dynamic_trigger` still calls the whole band `proactive`,
    which is in `_COOLDOWN_GATED_TRIGGERS`, so a `dynamic` active sits
    unservable for the full `cooldown_seconds`. An account the engine
    would refuse to land on is one it must be free to leave.

    IT CANNOT FLAP, BY CONSTRUCTION, and that is the check the tests make
    rather than a scenario: outside the at-limit escape
    (`dynamic_at_limit_escape`), landing requires `h >
    SPENT_HEADROOM_PCT` and this departure requires `h <=
    SPENT_HEADROOM_PCT` — the two conditions are disjoint, so the ordinary
    landing path can never pick the account just left. The escape itself
    CAN land on an `h <= SPENT_HEADROOM_PCT` candidate (that is its whole
    purpose — choosing WHERE a walled fleet is stuck), but it fires only
    when the active is ALSO walled (`about_to_wall`, the same condition
    this function gates cooldown on), and the account just left is
    excluded by its own number (`no_return`), not by headroom, so the
    escape's bypass cannot re-pick it either. Either path, the bypass can
    only produce a chain of departures onto accounts with room or a
    genuinely sooner recovery, bounded by the roster.

    NOT the exemption `_in_cooldown`'s docstring records as reverted: that
    one lived inside `_in_cooldown` on its own fresh, unwidened `h <= 0`
    store read, at a trigger (`at-limit`) no cooldown-gated caller reaches.
    This reads the tick's own already-widened `active_headroom` at the call
    site, and `dynamic` only — `best` and `consume-first` keep the cooldown
    they have: nothing here moves them.
    """
    return (
        strategy == "dynamic"
        and active_headroom is not None
        and _about_to_wall(active_headroom, wall)
    )


def _walled_may_take_any_room(about_to_wall: bool, candidate_headroom: float) -> bool:
    """Whether a WALLED active must yield to THIS candidate regardless of
    reset order: the mirror of the trigger's guard, read in the opposite
    direction. That guard stops a HEALTHY active leaving for a candidate
    whose reset is merely sooner; this stops a WALLED one staying for a
    candidate whose reset is merely later. One function for both readings
    of the same ``about_to_wall``/``peer_can_serve`` pair, not a second,
    independently-written copy of it (see ``_about_to_wall``'s docstring).
    """
    return about_to_wall and candidate_headroom > SPENT_HEADROOM_PCT


def _classify_dynamic_trigger(
    active_headroom: float, wall: float = SPENT_HEADROOM_PCT
) -> str:
    """`dynamic`'s own trigger classification: the bare `threshold` is not
    read, `_about_to_wall` (``wall``, SPENT_HEADROOM_PCT unless the active
    has its own switch threshold) is the only bar for the proactive arm;
    every other reading with headroom left is
    `dynamic-healthy`.
    """
    if active_headroom <= 0:
        return "at-limit"
    if _about_to_wall(active_headroom, wall):
        return "proactive"
    # Resolved by the caller, once `oauth_candidates` exists — either
    # `alternation` or a `below-threshold` NO_ACTION.
    return "dynamic-healthy"


def _is_warm(number: str, last_active_at: dict, now: float, cache_ttl_seconds: float) -> bool:
    """Whether ``number``'s cached org context is still inside the TTL.

    Absent from ``last_active_at`` (never departed, or a fleet from before
    this field existed) reads as cold, never warm — an unmeasured candidate
    is not evidence its context is loaded.
    """
    ts = last_active_at.get(number)
    return ts is not None and (now - ts) < cache_ttl_seconds


def _unreadable_reason(entries: dict | None, num: str, now: float) -> str:
    """Why a candidate's decision value is None, in the panel's plain words.

    A reading that merely aged past the trust window with no failure and no
    backoff is "overdue", not unreadable: nothing failed, whatever its poll
    plan says, the next poll just has not landed. One that failed or is in
    backoff while its last reading is still drawn names that reading's age and
    the failure ("last read 10m ago, rate-limited until 20:00"); a backoff with
    no failure behind it (a successful fetch carrying a probe rejection's
    Retry-After) says when polling resumes, not that a fetch failed. No reading
    at all, or ``entries=None`` (the engine, which collects no reasons), keeps
    the generic wording.
    """
    entry = (entries or {}).get(num)
    if entry is None or entry.decision_value() is not None or entry.last_good is None:
        return "usage unreadable"
    if not entry.consecutive_failures and not entry.in_backoff(now):
        return "usage overdue for refresh"
    why = entry.last_error or "last fetch failed"
    if entry.in_backoff(now):
        clock = oauth.reset_clock_string(
            datetime.fromtimestamp(entry.backoff_until, tz=timezone.utc),
            datetime.fromtimestamp(now, tz=timezone.utc),
        )
        if entry.last_error == "http-429":
            why = f"rate-limited until {clock}"
        elif entry.consecutive_failures or entry.last_error:
            why = f"{why}, retry at {clock}"
        else:  # a successful fetch whose probe rejection set a Retry-After
            why = f"no poll before {clock}"
    if entry.age_s is None:
        return why
    h, m = divmod(max(int(entry.age_s), 0) // 60, 60)
    age = f"{h}h {m}m" if h else f"{m}m" if m else "<1m"
    return f"last read {age} ago, {why}"


# The charge lands on `floor_headroom`, which includes a pinned model's scoped
# window. The 5h window's presence alone picks the unit (`_has_no_five_hour`
# reads no model window): with a running 5h the full cost is charged in 5h
# points; with none, cost / 4.4, a 7d window's budget over a 5h one's (the
# replay's median 7d units per 1% over its 5h units per 1%: 9.06M / 2.08M,
# alternation-replay.md, "Calibration"), a scoped window taking that 7d ratio
# until its own is measured.
WEEKLY_OVER_FIVE_HOUR = 4.4

# `cold_switch_cost_pct` is the Ultra (Max 20x) figure; a Max 5x account has a
# quarter of the budget, so the same landing is 4x the percent (the replay's
# `--big-x 0.25`).
# shortcut: a tier-less "Max" label scales 1.0 (undercharged if it is really 5x),
# upgrade when such a blob is seen.
_PLAN_COST_SCALE = {"Max 5x": 4.0}


def _plan_weight(plan: str | None) -> float:
    """One of this account's 7d points in Ultra points."""
    return 1.0 / _PLAN_COST_SCALE.get(plan, 1.0)


def _has_no_five_hour(usage: dict | str | None) -> bool:
    """Whether a readable usage reports windows and none is a 5h one (the
    window was removed: ``five_hour`` null or absent). An idle ``{0, null}`` 5h
    is still a window, and an unreadable reading is not "no 5h window"."""
    windows = oauth.relevant_windows(usage if isinstance(usage, dict) else None, ())
    return bool(windows) and all(label != oauth.FIVE_HOUR_LABEL for label, _, _ in windows)


def _cold_landing_cost_pct(
    usage: dict | str | None, cost_pct: float, plan: str | None = None
) -> float:
    """Headroom a cold landing eats on this account's binding window, in that
    window's own percent. ``cost_pct`` (``cold_switch_cost_pct``) is Ultra 5h
    points, scaled by the account's ``plan`` (``_PLAN_COST_SCALE``) and charged
    as it stands wherever a 5h window exists. With none it is charged to the
    7d, never to nothing, converted by ``WEEKLY_OVER_FIVE_HOUR``. The same
    figure is the bare floor a WARM candidate must clear, never 0."""
    cost_pct *= _PLAN_COST_SCALE.get(plan, 1.0)
    return cost_pct / WEEKLY_OVER_FIVE_HOUR if _has_no_five_hour(usage) else cost_pct


# A 7d window resetting within this is spent or lost: its account ranks first.
PERISH_SOON_S = 24 * 3600.0


def _perish_then_room_key(usage: dict | str | None, headroom: float, now: float) -> tuple:
    """Sort key (the replay's ``rank_new``): accounts whose 7d resets
    within ``PERISH_SOON_S`` first, soonest first (use it or lose it); the rest
    by most headroom. An account reset to 0% and not used since reports no
    ``resets_at``: it sits in the second group at full headroom, so it ranks
    first there, never last as an "unknown reset sorts to +inf" key would have it."""
    reset_ts = _seven_day_reset_ts(usage, now)
    if reset_ts is not None and reset_ts - now <= PERISH_SOON_S:
        return (0, reset_ts, -headroom)
    return (1, 0.0, -headroom)


def expiring_order(
    accounts: Sequence[str],
    usage: Mapping[str, dict | str | None],
    headroom: Mapping[str, float | None],
    bars: Mapping[str, float],
    caps: Mapping[str, float | None],
    plans: Mapping[str, str | None],
    landing_cost: Callable[[str], float],
    now: float,
) -> list[str]:
    """The primary, as a list of at most one account: the soonest-resetting
    account whose 7d room is worth spending first, spent to ``PRIMARY_WALL_PCT``.
    ``accounts[0]`` is the active, the rest the admissible OAuth candidates. This runs the
    walk at no switch cost (``switch_cost`` 0) and no burn: the engine's own primary is
    the walk ``dynamic_expiring_walk`` runs. See ``_expiring_walk``."""
    rows = _expiring_walk(accounts, usage, headroom, bars, caps, plans, landing_cost, now, 0.0)
    return [n for n, _, _ in rows]


_WalkRows = list[tuple[str, float, float]]  # (account, room, reset) rows


class _DrainTo(str):
    """A primary only the drain calls for. The tick logs the switch to it ``drain``, and
    the active, still the lapse rule's primary, keeps that wall (`_departure_wall`)."""


def _drain_latch(saved: object) -> dict[str, float]:
    """The saved ``drain`` latch, account -> the reset it was taken back for. A
    malformed value reads as empty."""
    if not isinstance(saved, dict):
        return {}
    return {n: reset for n, reset in saved.items() if _is_number(reset)}


def _expiring_walk(
    accounts: Sequence[str],
    usage: Mapping[str, dict | str | None],
    headroom: Mapping[str, float | None],
    bars: Mapping[str, float],
    caps: Mapping[str, float | None],
    plans: Mapping[str, str | None],
    landing_cost: Callable[[str], float],
    now: float,
    burn: float,
    switch_cost: float = 0.0,
    by_hand: bool = False,
    taken_back: dict[str, float] | None = None,
) -> _WalkRows:
    """The primary's ``(account, room, reset)`` row, ``room`` its Ultra points to its
    wall, or no row when no account qualifies.

    An account qualifies when it is readable with room under its wall (its own bar,
    else ``PRIMARY_WALL_PCT``) and the weekly cap, and serves (``headroom`` over that
    wall on every window). What a cold landing costs against the room is no test: only
    a cold landing the 5h window cannot absorb waits for its roll, since it would wall
    that window on arrival. The first candidate is the first in 7d reset order that is
    the active (``accounts[0]``) or whose room exceeds ``switch_cost`` (Ultra points),
    else the first with room.

    It takes over from a qualifying active only when waiting could lapse quota: the
    active's room plus that of the sooner accounts over ``switch_cost``, added in reset
    order, exceeds ``LAPSE_MARGIN`` of what ``burn`` (Ultra points a second) spends by
    one of their resets. Otherwise the active is the primary. ``burn`` 0 lets it take over.

    ``by_hand``, the user switched to the active: while it serves, only the sooner
    accounts' own room counts in that test (every row is sooner than an active with no
    known reset, which then has no row and names nobody), and ``burn`` 0 moves nobody.

    ``taken_back``, the drain latch (account -> reset), arms draining; None is off. The
    active's row drains when ``burn`` spends its room within ``DRAIN_S`` (30 minutes),
    any other within ``DRAIN_AWAY`` times that (an hour), unless that room is over
    ``DRAIN_BACK`` of what ``burn`` spends by its reset: then it is added to
    ``taken_back``, in place, and drains no more in that window. A draining account other
    than the active takes nothing over and adds no room, unless no other row is left.
    While the active drains and nothing takes over, the primary is the first other row
    over ``switch_cost``, marked `_DrainTo`; with none the active stays. An active the
    user switched to does not drain.
    """
    seen: dict[str, tuple[float, float]] = {}
    for n, value in usage.items():
        pct = _window_pcts(value if isinstance(value, dict) else None, ()).get("7d")
        reset = _seven_day_reset_ts(value, now)
        if pct is not None and reset is not None:
            seen[n] = (pct, reset)
    rows: _WalkRows = []
    for n in sorted((n for n in accounts if n in seen), key=lambda n: seen[n][1]):
        pct, reset = seen[n]
        wall = _wall_headroom(bars.get(n), PRIMARY_WALL_PCT)
        room = 100.0 - pct - wall
        if caps.get(n) is not None and caps[n] < 100.0:  # 100 is no cap (models.py)
            weekly = max(  # a header-probe reading shows no `all` window: its 7d is what is known
                (p for w, p, _ in oauth.relevant_windows(usage[n], ("all",)) if w != "5h"),
                default=pct,
            )
            room = min(room, caps[n] - weekly)
        five = _window_pcts(usage[n], ()).get("5h")
        if (
            (headroom.get(n) or 0.0) <= wall
            or room <= 0
            or (five is not None and 100.0 - five - landing_cost(n) <= wall)
        ):
            continue
        rows.append((n, room * _plan_weight(plans.get(n)), reset))
    if not rows:
        return []
    current = accounts[0]
    draining: set[str] = set()
    if taken_back is not None:
        for n, room, reset in rows:
            latched = abs(taken_back.get(n, -math.inf) - reset) < _SAME_WINDOW_S
            if latched or room > (1 if n == current else DRAIN_AWAY) * DRAIN_S * burn:
                continue
            if room > DRAIN_BACK * burn * (reset - now):
                taken_back[n] = reset
            else:
                draining.add(n)
        if by_hand:
            draining.discard(current)
        rows = [r for r in rows if r[0] == current or r[0] not in draining] or rows
    first = next((r for r in rows if r[0] == current or r[1] > switch_cost), rows[0])
    active = next((r for r in rows if r[0] == current), None)
    # An active with no row because it was never measured still serves; one at its wall does not.
    serves = (headroom.get(current) or 0.0) > _wall_headroom(bars.get(current))
    stands = by_hand and (active is not None or (current not in seen and serves))
    if active is None and not stands:
        return [first]
    if first is not active and (burn or not stands):
        must_spend = 0.0 if stands else active[1]
        sooner = rows if active is None else rows[: rows.index(active)]
        for _, room, reset in (r for r in sooner if r[1] > switch_cost):
            must_spend += room
            if must_spend > LAPSE_MARGIN * burn * (reset - now):
                return [first]
    if active is None:
        return []
    if current in draining:
        for n, room, reset in rows:
            if n != current and room > switch_cost:
                return [(_DrainTo(n), room, reset)]
    return [active]


def _is_number(value: object) -> bool:
    """A JSON number: ``bool`` is an ``int`` in Python and none here."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_number_pair(value: object) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(map(_is_number, value))


def _burn_record_is_live(record: object, now: float) -> bool:
    """Whether a saved burn record can be read on: well formed, and ticked within the
    ``BURN_WINDOW_S`` before ``now``. A tick after ``now`` is a clock stepped back."""
    return (
        isinstance(record, dict)
        and _is_number(record.get("since"))
        and _is_number(record.get("at"))
        and 0 <= now - record["at"] <= BURN_WINDOW_S
        and isinstance(record.get("levels"), dict)
        and all(map(_is_number_pair, record["levels"].values()))
        and isinstance(record.get("rises"), list)
        and all(map(_is_number_pair, record["rises"]))
    )


def _burn_record(
    saved: object,
    levels: Mapping[str, float],
    read_at: Mapping[str, float],
    plans: Mapping[str, str | None],
    now: float,
) -> dict:
    """The burn record after this tick's 7d readings (whole percents, per account):
    ``since`` when it started, ``at`` this tick, each account's ``levels``
    ``[percent, time read]``, and the ``rises`` ``[time, Ultra points]`` of the last
    ``BURN_WINDOW_S``. A reading's time is ``read_at``'s, else ``now``.

    An account seen first counts nothing, as does one whose last reading is over
    ``BURN_WINDOW_S`` older than this one; one with no reading keeps its level. A rise
    counts by the share of the time between its two readings that is after ``since``.
    A fall of over a point is a window roll: the level follows. A fall of a point is
    the reading's jitter: the level stays, so a reading that flips adds nothing. A
    saved record `_burn_record_is_live` refuses starts afresh.
    """
    if _burn_record_is_live(saved, now):
        since, kept, rises = saved["since"], dict(saved["levels"]), saved["rises"]
    else:
        since, kept, rises = now, {}, []
    rises = [r for r in rises if now - r[0] <= BURN_WINDOW_S]
    # shortcut: a slot's new account can hold a takeover 3 h, store identities if that recurs
    for n, level in levels.items():
        read = read_at.get(n, now)
        last, last_read = kept.get(n, (None, 0.0))
        if last is not None and read - last_read <= BURN_WINDOW_S:
            if level > last:
                after = max(0.0, read - max(last_read, since))
                share = after / (read - last_read) if after else 0.0
                rises.append([now, (level - last) * _plan_weight(plans.get(n)) * share])
            elif level >= last - 1:
                level = last
        kept[n] = [level, read]
    return {"since": since, "at": now, "levels": kept, "rises": rises}


def _burn_rate(record: object, now: float) -> float:
    """Ultra 7d points a second the fleet burns by ``_burn_record``'s record: its rises
    over the time it covers. 0.0 with no record to read."""
    if not _burn_record_is_live(record, now):
        return 0.0
    spent = sum(points for at, points in record["rises"] if now - at <= BURN_WINDOW_S)
    return spent / min(BURN_WINDOW_S, max(BURN_MIN_SPAN_S, now - record["since"]))


def _hhmm_z(ts: float, now: float) -> str:
    """UTC with a Z, as the log's own times; a day or more out it names the weekday."""
    return datetime.fromtimestamp(ts, timezone.utc).strftime(
        "%H:%MZ" if abs(ts - now) < 24 * 3600 else "%a %H:%MZ"
    )


def _plan_note(burn: float, rows: _WalkRows, now: float, bars: Mapping[str, float]) -> str:
    """What `dynamic` plans, for the holds: the primary's room to its wall and the
    reset it is spent before, and the share of the fleet's turns that room covers at
    the measured burn."""
    if not rows:
        return "nothing expiring; no account has 7d room it can spend now"
    n, room, reset = rows[0]
    note = (
        f"#{n}: {room:.0f} pts to {100.0 - _wall_headroom(bars.get(n), PRIMARY_WALL_PCT):g}% "
        f"by {_hhmm_z(reset, now)}"
    )
    if burn:
        note += f", ~{min(room / (burn * (reset - now)), 1.0) * 100:.0f}% of turns"
    return note


def _stay_progress(
    saved: object, account: str, since: float | None, levels: dict[str, float]
) -> dict:
    """The tracker of the active's stay after this tick's reading.

    ``anchor`` is the binding window's level at the landing (or at the last
    window roll), ``rise`` the points spent before that roll, ``ran`` whether
    any window has risen since the landing, ``levels`` the last reading (kept
    here, not in memory: a ``--once`` run or a restart builds a new engine).
    A reading that FELL against the last one is a roll: the spend before it is
    kept (``prev - anchor``) and the stay re-anchors at the new level, so a roll
    neither stalls the step nor discards what was spent. ``saved`` that is not
    this stay's tracker (an old state file, another account, another landing, a
    malformed value) anchors afresh at this reading.

    shortcut: readings are whole percents and a one-point dip (an out-of-order
    response) counts as a roll, so a reading that flips adds a point of spend
    per dip, not per stay; upgrade if the step is ever set under about 5.
    """
    level = max(levels.values())
    valid = (
        isinstance(saved, dict)
        and saved.get("account") == account
        and saved.get("since") == since
        and all(_is_number(saved.get(k)) for k in ("anchor", "rise"))
    )
    if not valid:
        return {
            "account": account, "since": since, "anchor": level, "rise": 0.0,
            "ran": False, "levels": levels,
        }
    anchor, rise, ran = float(saved["anchor"]), float(saved["rise"]), bool(saved.get("ran"))
    prev_levels = saved.get("levels")
    if not (isinstance(prev_levels, dict) and all(map(_is_number, prev_levels.values()))):
        prev_levels = None
    prev_level = max(prev_levels.values()) if prev_levels else anchor
    if level < prev_level:
        rise += max(prev_level - anchor, 0.0)
        anchor = level
    ran = ran or rise + level - anchor > 0 or any(
        pct > prev_levels.get(label, pct) for label, pct in levels.items() if prev_levels
    )
    return {
        "account": account, "since": since, "anchor": anchor, "rise": rise,
        "ran": ran, "levels": levels,
    }


def _step_due(
    track: dict, level: float, now: float, since: float | None, step: float, dwell_s: float
) -> bool:
    """Whether the stay has spent ``step`` points, or the step cannot be
    measured: the dwell is served, traffic ran, and the whole-percent reading
    has not moved since the landing. A stay whose reading moved by less than
    the step keeps waiting for it; an active that served nothing never rotates."""
    if track["rise"] + level - track["anchor"] >= step:
        return True
    return (
        since is not None
        and now - since >= dwell_s
        and track["ran"]
        and track["rise"] == 0.0
        and int(level) == int(track["anchor"])
    )


def _rank_dynamic_candidates(
    oauth_candidates: Sequence[str],
    headroom: dict[str, float | None],
    usage: dict[str, dict | str | None],
    now: float,
    last_active_at: dict,
    cache_ttl_seconds: float,
    reasons: dict[str, str] | None = None,
    entries: dict | None = None,
    bars: dict[str, float] | None = None,
) -> tuple[list[str], list[str]]:
    """WARM-tiered candidates for a `dynamic` proactive/alternation switch
    with each tier sorted by `_perish_then_room_key` (a 7d reset within a
    day first, the rest by most headroom), never the
    hysteresis-margin key `best` uses, since a wall is coming either way and
    the question is only which account serves it, same reasoning
    `_rank_candidates_pass`'s at-limit escape already applies. EVERY
    candidate, warm or cold, is filtered here at ``SPENT_HEADROOM_PCT``
    (the `peer_can_serve` idiom `_rank_candidates_pass` already uses for the
    same question). The cold floor (`cold_switch_cost_pct`) is a
    separate, HIGHER bar the caller applies on top for an ORDINARY cold
    admission (a walled candidate against a still-healthy active, or an
    alternation partner). NOT true once `model_window_dropped` fires:
    there the caller's bar is `_blackout_retry_admission_bar`'s
    relative margin over what the active already reads on this axis (a
    cold candidate ALSO still floored at `cold_switch_cost_pct`, never
    lower — see that function's own docstring), because the question is a
    genuine rescue against a dead active, not an ordinary departure — a bare
    ``headroom > 0`` let the no-return bar's own
    "barred list is empty and the account recovered [on the RESET axis, not
    headroom] — retry unbarred" fallback re-admit a candidate sitting at the
    wall right back, because that fallback trusts `recovered` alone and
    never re-checks headroom (found live: A at h=3 -> B, B burns to h=3, A's
    reset alone "recovers" while its headroom never moves -> back to A ->
    repeat every cooldown).

    ``reasons``, when given, receives a short plain-words cause per dropped
    candidate (the "Next best" panel's side channel); the engine passes none.
    """
    reasons = {} if reasons is None else reasons
    warm: list[tuple[tuple, str]] = []
    cold: list[tuple[tuple, str]] = []
    for num in oauth_candidates:
        h = headroom.get(num)
        # A candidate past its OWN switch threshold (`bars`) is as unlandable
        # as a spent one: it would leave again on the next tick.
        if h is None or h <= _wall_headroom((bars or {}).get(num)):
            reasons[num] = (
                _unreadable_reason(entries, num, now) if h is None
                else "no headroom left"
            )
            continue
        key = _perish_then_room_key(usage.get(num), h, now)
        bucket = warm if _is_warm(num, last_active_at, now, cache_ttl_seconds) else cold
        bucket.append((key, num))
    warm.sort(key=lambda t: t[0])
    cold.sort(key=lambda t: t[0])
    return [num for _, num in warm], [num for _, num in cold]


def cold_landing_cost(
    n: str, usage: Mapping[str, dict | str | None], entries: Mapping[str, UsageEntry],
    settings: AutoSwitchSettings,
) -> float:
    """What a cold landing on ``n`` eats on its binding window (`_cold_landing_cost_pct`
    at its plan): the figure the tick, `dynamic_candidate_order` and the panel price by."""
    return _cold_landing_cost_pct(
        usage.get(n), settings.cold_switch_cost_pct, getattr(entries.get(n), "plan", None)
    )


def dynamic_expiring_walk(
    current: str | None,
    oauth_candidates: Sequence[str],
    usage: Mapping[str, dict | str | None],
    headroom: Mapping[str, float | None],
    bars: Mapping[str, float],
    policies: Mapping[str, AccountPolicy],
    entries: Mapping[str, UsageEntry],
    last_active_at: dict,
    settings: AutoSwitchSettings,
    now: float,
    burn: float,
    by_hand: bool,
    taken_back: dict[str, float] | None = None,
) -> _WalkRows:
    """`_expiring_walk` on the inputs the tick reads: the tick and the "Next best"
    panel both call it, so one fleet names one primary. An active the user switched
    to is read as `walled` reads it (`_dynamic_active_headroom`)."""
    if by_hand:
        widened = _dynamic_active_headroom(
            settings, parse_model_names(settings.model), usage, current,
            headroom.get(current), bars,
        )
        headroom = {**headroom, current: widened}

    def landing_cost(n: str) -> float:
        """A cold landing's cost in 5h points, scaled by plan."""
        if n == current or _is_warm(n, last_active_at, now, settings.cache_ttl_seconds):
            return 0.0
        return _cold_landing_cost_pct(
            None, settings.cold_switch_cost_pct, getattr(entries.get(n), "plan", None)
        )

    return _expiring_walk(
        [current, *oauth_candidates], usage, headroom, bars,
        {n: p.weekly_cap for n, p in policies.items()},
        {n: getattr(e, "plan", None) for n, e in entries.items()},
        landing_cost, now, burn, settings.switch_cost_pct, by_hand, taken_back,
    )


def _expiring_ahead(
    expiring: list[str], current: str | None, walled: bool
) -> list[str]:
    """The primary a healthy active yields to: ``expiring`` unless the active is it.
    None while it sits at its wall: its escape prices the landing instead."""
    return [] if walled or current in expiring else expiring


def _step_admissible(
    ranked: Sequence[str],
    floor_headroom: Mapping[str, float | None],
    cold: set[str],
    cold_cost: Callable[[str], float],
    settings: AutoSwitchSettings,
) -> list[str]:
    """The ``ranked`` candidates that keep a step's worth of room, ``step + SPENT``
    points, after a cold landing's re-write is charged to them (`_step_alternation`'s cut)."""
    need = settings.alternation_chunk_pct + SPENT_HEADROOM_PCT
    return [
        n for n in ranked
        if (floor_headroom.get(n) or 0.0) - (cold_cost(n) if n in cold else 0.0) >= need
    ]


def _clears_landing_floor(
    n: str,
    *,
    floor_headroom: Mapping[str, float | None],
    usage: Mapping[str, dict | str | None],
    current: str,
    models: Sequence[str],
    cold: set[str],
    cold_cost: Callable[[str], float],
    now: float,
) -> bool:
    """The time-only alternation's landing floor (``alternation_chunk_pct`` 0): a warm
    candidate keeps the cold cost's worth of headroom, a cold one strictly more than
    ``SPENT_HEADROOM_PCT`` after paying it. A candidate whose 7d resets before the active's
    is waived on that window alone: its other windows still clear it."""
    h = floor_headroom.get(n, 0.0)
    if _perishes_before_active(usage.get(n), usage.get(current), now):
        windows = oauth.relevant_windows(usage.get(n), models)
        h = 100.0 - max((pct for label, pct, _ in windows if label != "7d"), default=0.0)
    if n in cold:
        return h - cold_cost(n) > SPENT_HEADROOM_PCT
    return h >= cold_cost(n)


def _rotation_order(
    warm: Sequence[str],
    cold: Sequence[str],
    headroom: Mapping[str, float | None],
    usage: Mapping[str, dict | str | None],
    settings: AutoSwitchSettings,
    now: float,
) -> list[str]:
    """The order `dynamic-healthy` rotates its landing in, before any admission. The
    percent step (the default) ranks warm and cold in one list by
    `_perish_then_room_key`; the time-only alternation (``alternation_chunk_pct``
    0) lists warm before cold."""
    if settings.alternation_chunk_pct <= 0:
        return [*warm, *cold]
    return sorted(
        (*warm, *cold),
        key=lambda n: _perish_then_room_key(usage.get(n), headroom.get(n) or 0.0, now),
    )


def _escape_order(
    candidates: Sequence[str],
    usage: Mapping[str, dict | str | None],
    models: Sequence[str],
    bars: Mapping[str, float],
    settings: AutoSwitchSettings,
    last_active_at: dict,
    now: float,
) -> list[str]:
    """The order a walled active leaves by: soonest binding-window recovery,
    warmth only breaking an exact tie (it never outranks a candidate that comes back
    sooner, and never keeps the active walled)."""
    return sorted(
        candidates,
        key=lambda n: (
            _binding_recovery_ts(
                usage.get(n),
                models,
                now,
                threshold=bars.get(n, settings.threshold),
                weekly_threshold=settings.weekly_threshold,
                scale=_ruler(settings),
            ),
            0 if _is_warm(n, last_active_at, now, settings.cache_ttl_seconds) else 1,
        ),
    )


def _walled_escape_candidates(
    warm: Sequence[str],
    cold: Sequence[str],
    headroom: Mapping[str, float | None],
    current: str | None,
    cost: Callable[[str], float],
    *,
    dropped: bool,
) -> list[str]:
    """Who a walled active may leave for, before `_escape_order` ranks them: the
    tick's selection, which `dynamic_candidate_order` shares. Where it admits nobody both
    rotate (`_rotation_order`) instead.

    ``warm``/``cold`` are ranked on ``headroom``'s axis; ``dropped`` marks the unmodeled
    retry, which fires only once nothing is left model-gated. There the active
    must itself be stranded (own room under its cold cost) for a peer to be an escape,
    since one walled by the same model is no improvement (measured: round-robin onto the
    worse every tick); warm then clears the relative bar, cold also its cost, with `>=`
    as the move is forced. Not dropped, cold is admitted only if it clears its cost or
    no warm one does (then it is the last resort of a dead active).
    """
    if dropped:
        if headroom.get(current, 0.0) >= cost(current):
            return []
        warm_bar = _blackout_retry_admission_bar(headroom, current)
        return [n for n in warm if headroom.get(n, 0.0) > warm_bar] + [
            n for n in cold
            if headroom.get(n, 0.0) >= _blackout_retry_admission_bar(headroom, current, cost(n))
        ]
    partnered = any(headroom.get(n, 0.0) >= cost(n) for n in warm)
    return [*warm, *(n for n in cold if not partnered or headroom.get(n, 0.0) >= cost(n))]


_ROOM_AXIS = "7d reset within 24h, then most room"


def dynamic_candidate_order(
    pool: Sequence[str],
    headroom: dict[str, float | None],
    usage: dict[str, dict | str | None],
    entries: Mapping[str, UsageEntry],
    bars: dict[str, float],
    last_active_at: dict,
    settings: AutoSwitchSettings,
    now: float,
    *,
    current: str | None,
    expiring: list[str],
    trigger: str = "proactive",
    model_window_dropped: bool = False,
    reasons: dict[str, str] | None = None,
    raw_active_headroom: float | None = None,
    models: Sequence[str] = (),
) -> tuple[list[str], str]:
    """The order `dynamic` takes its candidates in, and what it sorted on: the "Next
    best" panel builds it here from the same pieces the tick's two arms rank by.

    `proactive`: warm before cold, each tier by `_perish_then_room_key`; no state lifts
    a peer's own line (the pool holds none at or over it, `over_own_threshold`), and the
    cold tier puts the candidates that clear their plan-scaled landing cost first (not on
    the unmodeled retry, ``model_window_dropped``, whose floor the tick applies itself).
    The primary (``expiring``) goes in front when the pass admitted it.

    `dynamic-healthy`: an active whose own model-gated reading (``raw_active_headroom``,
    the widened one for an account the user switched to)
    is at its wall leaves by `_escape_order` over `_walled_escape_candidates`, the
    tick's own selection; where that admits nobody, and for any other active, the order
    is `_rotation_order` and the primary (``expiring``), unless the active is it
    (`_expiring_ahead`), goes in front, admitted or not. Admission (the landing floor,
    the step) is the tick's, not applied here.

    ``reasons`` is the panel's side channel (see `_rank_dynamic_candidates`); the tick
    passes none.
    """
    proactive = trigger == "proactive"
    ttl = settings.cache_ttl_seconds
    warm, cold = _rank_dynamic_candidates(
        pool, headroom, usage, now, last_active_at, ttl, reasons, entries, bars
    )
    axis = f"warm, then {_ROOM_AXIS}"
    if proactive:
        if cold and not model_window_dropped:
            cold.sort(
                key=lambda n: headroom.get(n, 0.0) < cold_landing_cost(n, usage, entries, settings)
            )
            axis = (
                "warm, then cold that clear their landing cost, then other cold, "
                f"each by {_ROOM_AXIS}"
            )
        ordered, front = warm + cold, expiring
    else:
        walled = _about_to_wall(raw_active_headroom, _departure_wall(current, expiring, bars))
        front = _expiring_ahead(expiring, current, walled)
        escape: list[str] = []
        if walled:
            escape = _escape_order(
                _walled_escape_candidates(
                    warm, cold, headroom, current,
                    lambda n: cold_landing_cost(n, usage, entries, settings),
                    dropped=model_window_dropped,
                ),
                usage, models, bars, settings, last_active_at, now,
            )
        if escape:
            ordered, axis = escape, "soonest to recover, warm on a tie"
        else:
            ordered = _rotation_order(warm, cold, headroom, usage, settings, now)
            if settings.alternation_chunk_pct > 0:
                axis = _ROOM_AXIS
    # The tick lands on the primary a healthy active yields to whatever the rotation's
    # floor says. On `proactive` the walk's own 1-point wall admits it, not the 3-point cut
    # above (a headroom in (1, 3] is healthy for a primary); one barred from `pool` stays out.
    front = front if not proactive else [n for n in front if n in pool]
    ordered = [*front, *(n for n in ordered if n not in front)]
    return ordered, (f"expiring window, then {axis}" if front else axis)


def _blackout_retry_admission_bar(
    floor_headroom: dict[str, float | None],
    current: str,
    cold_floor: float | None = None,
) -> float:
    """The candidate admission bar once ``dynamic``'s unmodeled-retry has
    legitimately dropped the model set for ranking, shared by the
    `proactive` arm's `cold_floor` and the `dynamic-healthy` arm's
    walled-escape admission -- the SAME retry, the same question, in both
    places it is asked.

    An ABSOLUTE bar cannot answer it on its own: 12% unmodeled headroom is
    a real rescue against an active genuinely pinned at 5%, and worthless
    noise against one already holding 60% (both routed through this
    retry, only one is a genuine improvement). So the bar is, first, a
    margin over what the active ALREADY reads on this same axis --
    ``SPENT_HEADROOM_PCT``, the same churn margin `_rank_dynamic_
    candidates` already applies to drop a candidate with nothing worth
    taking.

    ``cold_floor``, passed only for a COLD candidate (never a warm one --
    a warm switch has no re-write cost to price), also floors the bar at
    ``settings.cold_switch_cost_pct``: that constant prices the real cost
    of a cold landing (~19 5h-points, settings.py), which does not shrink
    just because the active's own reading is low. Without it, a chain of
    cold rewrites each barely clearing the PREVIOUS active's margin nets
    a real loss every time it fires, however small the active's own
    reading gets.
    """
    relative = floor_headroom.get(current, 0.0) + SPENT_HEADROOM_PCT
    return max(relative, cold_floor) if cold_floor is not None else relative


def candidate_usage_is_stale(entry: UsageEntry | None, now: float) -> bool:
    """Whether a candidate's cached usage cannot be trusted for admission.

    Unreadable, past ``UsageEntry.fresh``'s TTL (the collector could not
    refresh it this tick — backoff or a concurrent poller) UNLESS it is
    held (``UsageEntry.held``, ``cswap import-usage``): the store itself
    refuses to refetch a held row, so the freshness bar must accept a held
    reading too, or a held candidate past the TTL is refused forever. Also
    a collector-struck (``invalid_grant``) token (``token_dead()``,
    unqualified — the same unbound call ``due_candidate`` uses).
    `_tick_inner`'s consume-first admission HOLD only — sliding to a
    worse-ranked candidate defeats consume-first's point, so it holds on
    anything less than fresh or held. `proactive` has its own, looser bar:
    ``candidate_is_untrustworthy``. `failover` gates on ``token_dead()``
    alone (a backed-off peer is a fine target when the ACTIVE credential is
    the one failing).
    """
    return (
        entry is None
        or not (entry.fresh(now) or entry.held(now))
        or entry.token_dead()
    )


def candidate_is_untrustworthy(entry: UsageEntry | None, now: float) -> bool:
    """Whether a candidate carries the INCIDENT'S OWN SIGNATURE, `proactive`'s
    admission bar — the same one the TUI panel already keys on to mark a row
    "stale" (``autoview.py``'s ``in_backoff``/``consecutive_failures``
    check), plus ``token_dead()``.

    Deliberately NOT ``candidate_usage_is_stale``: a merely-old poll
    (``not entry.fresh(now)``) is not disqualifying on its own —
    ``decision_value()`` already trusts a row well past ``fresh()``'s TTL
    (``STALE_OK_S``), and refusing on staleness alone blocks a healthy row a
    live claim just hasn't re-aged yet exactly as hard as a genuinely bad
    one. It also refuses the API-key last-resort sentinel forever: that slot
    is never fetched, so ``fetched_at`` never advances and ``fresh()`` is
    permanently False. ``entry is None`` is not a ranked OAuth candidate
    (``_rank`` drops headroom-``None``) and is skipped defensively.

    An active backoff or a run of failures is ALSO not disqualifying on its
    own: ``fetched_at`` moves only on success and ``backoffUntil``/
    ``consecutiveFailures`` only on failure, so "succeeded 30s ago, then one
    poll 429'd" carries both signals while the reading is still fresh and
    decision-trusted — refusing it here for the whole backoff (up to
    ``RATE_LIMIT_TRUST_MAX_AGE_S``, hours) contradicts the failover arm's own
    principle just below: a backed-off peer is a fine target when its cached
    figures can still be trusted. So the two combine: only a candidate that
    is BOTH in backoff/failing AND whose reading ``decision_value()`` no
    longer trusts (``entry.decision_value() is None``) is refused — "we
    genuinely have no usable reading", not merely "polling is having a bad
    day".
    """
    return (
        entry is None
        or entry.token_dead()
        or (
            (entry.in_backoff(now) or entry.consecutive_failures > 0)
            and entry.decision_value() is None
        )
    )


def _all_above_margin_met(candidate_headroom: float, active_headroom: float) -> bool:
    """Does a candidate beat the active by enough to move, every account over
    its own switch lines?

    The margin is ``HORIZON_HEADROOM_RATIO`` times the active's headroom, capped
    at ``SPENT_HEADROOM_PCT`` points. Either alone fails a measured case:

        no margin       active 5 pts, peer 6: moves, burns the point back,
                        and moves again (four switches in 35 minutes)
        ratio alone     active 10 pts, peer 19: holds a 90% account while an
                        81% one sits idle

    Both sides are RAW headroom (``100 - max pct``), never line headroom: past
    its lines an account's line headroom is its room rescaled by how much room
    its line reserved, and a ratio against a line every account has already
    crossed measures the policy, not the quota (the reason the ratio and
    ``SPENT_HEADROOM_PCT`` stay raw everywhere else).

    The cap leaves the move one-way: the return leg is the no-return bar's call
    (`_no_return_account`), and burn on the new active opens that bar only once
    the active is down to a sliver (`_left_account_recovered`).

    The no-return bar's release (`_no_return_account`) reuses this margin in
    every regime, so a recovered account that clears it is never still barred.
    """
    required = min(
        active_headroom * HORIZON_HEADROOM_RATIO,
        active_headroom + SPENT_HEADROOM_PCT,
    )
    return candidate_headroom >= required


# Ceiling on `stop()`'s wait for an in-flight TICK before it frees the LIVE
# lock. `_tick_in_flight` brackets the whole tick, refresh POSTs included, so
# this is a network budget; an unbounded wait would freeze the TUI's toggle.
_STOP_SWITCH_WAIT_S = 30.0
# Wait slice: `stop()` must re-read the emit gate rather than block for the
# whole ceiling on a check it took once.
_STOP_WAIT_SLICE_S = 0.05


class _EngineStopped(Exception):
    """`stop()` landed mid-tick; abandon the tick without pretending to fail.

    Every `_stop` checkpoint raises this so `tick()` emits `engine-stopped`
    once. Returning an empty result instead is indistinguishable from a fetch
    that answered nothing, and charges `_unhealthy_ticks` for a stop."""

# Adaptive scheduling: the baseline request volume is O(1) per tick — the
# active account plus ONE due candidate (stalest data first) — instead of
# every account in parallel, and the per-account cadence itself (movement,
# threshold distance, urgent mode, 429 recovery) lives in poll_policy, is
# persisted in the usage store by whichever collector fetched, and is shared
# by every surface. The engine escalates to a full candidate refresh only
# when a switch could actually be near: one of the active account's windows
# within ESCALATION_MARGIN_PCT of its own switch line, or active usage unknown
# (failover needs fresh candidate data). The consume-first trigger can fire outside
# that escalation band; there it decides provisionally on the stored
# snapshot and escalates at commit time, when a switch would actually fire
# (the two-phase commit in _tick_inner).


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _read_state_file(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _pin_holds_conversations(backup_dir: Path) -> bool:
    """Whether an installed cswap-pin keeps each live conversation on its account
    across a switch, and has that armed: only then does draining the primary pay."""
    try:
        pin = importlib.import_module("cswap_pin.proxy")
        return (
            pin.HOLDS_CONVERSATIONS is True
            and pin.session_affinity_config(Path(backup_dir) / "pin-proxy") is not None
        )
    except Exception:  # noqa: BLE001 -- an optional package must not break a tick
        return False


def last_engine_switch(backup_dir: Path) -> tuple[str, str] | None:
    """The newest switch on record as (target slot, trigger): the engine's
    (``lastSwitchTrigger``, else ``leftTrigger``), a hand's (``manual``) or the
    pin's wall switch (``lastLimitSwitchTrigger``, else ``at-limit``).
    cswap-pin's session-affinity keep reads it and yields its keep to
    ``expiring-window`` and ``manual``. A missing or malformed field drops that
    entry; ``None`` when neither is left. No lock: the writers are atomic."""
    return _newest_switch(_read_state_file(backup_dir / STATE_FILENAME))


def _newest_switch(state: Mapping) -> tuple[str, str] | None:
    """``last_engine_switch`` on an already read state file."""
    engine_trigger = state.get("lastSwitchTrigger") or state.get("leftTrigger")
    limit_trigger = state.get("lastLimitSwitchTrigger") or "at-limit"
    entries = []
    for at, to, trigger in (
        ("lastManualSwitchAt", "lastManualSwitchTo", "manual"),
        ("lastSwitchAt", "lastSwitchTo", engine_trigger),
        ("lastLimitSwitchAt", "lastLimitSwitchTo", limit_trigger),
    ):
        when, slot = state.get(at), state.get(to)
        if (
            isinstance(when, (int, float))
            and isinstance(slot, (str, int))
            and isinstance(trigger, str)
        ):
            entries.append((when, str(slot), trigger))
    # max keeps the first of equal times, so a tie reads as the hand switch.
    return max(entries, key=lambda e: e[0])[1:] if entries else None


def pct_label(value: float) -> str:
    """A percentage for display, as configured: 85.555555 stays itself
    (never a rounded "85.5556") and 99.9 never becomes a lying "100" the
    way ``.0f`` renders it. Ten significant digits still absorb IEEE float
    noise (~15th digit) in computed utilizations (100.0 - headroom).
    Displayed comparisons must format BOTH sides with this helper — mixing
    formatters can render an impossible "85.5556% < 85.555555%"."""
    return f"{value:.10g}"


def _vetoed_clause(vetoed: list[str], thresholds: Mapping[str, float]) -> str:
    """Names each peer the own-line veto dropped, with its line ("" if none)."""
    if not vetoed:
        return ""
    names = ", ".join(f"Account-{n} (line {pct_label(thresholds[n])}%)" for n in vetoed)
    return f"{names} at or over its own threshold"


def _below_line_detail(
    binding: BindingWindow | None, active_headroom: float, threshold: float
) -> str:
    """The below-threshold hold, quoting the comparison the engine made: the
    binding window's own pct against its own line ("7d 93% < 97%"), so the
    detail cannot read as a contradiction once the lines differ. The
    account-wide form is only for an account with no readable window, which
    a readable headroom rules out."""
    if binding is None:
        return f"{pct_label(100.0 - active_headroom)}% < {pct_label(threshold)}%"
    return f"{binding.label} {pct_label(binding.pct)}% < {pct_label(binding.line)}%"


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AutoSwitchEvent:
    """Base event. ``to_json()`` payloads are additive: consumers must ignore
    unknown ``event`` kinds and unknown fields."""

    kind: ClassVar[str] = "event"
    ts: str = field(default_factory=_now_iso, kw_only=True)

    def _fields(self) -> dict:
        return {}

    def to_json(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "event": self.kind,
            "ts": self.ts,
            **self._fields(),
        }

    def human(self) -> str:  # pragma: no cover - overridden
        return self.kind


@dataclass(frozen=True)
class PollEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "poll"
    active: dict | None  # account_ref shape, or None
    headroom: dict[str, float | None]  # account number → headroom pct (None=unknown)
    threshold: float
    # The used-% the ACTIVE account is left at: its own switch threshold when
    # it has one, else `proactive_switch_bar_pct`. Additive field: absent
    # (None) callers fall back to `threshold` below.
    switch_bar: float | None = None
    # account number → the used-% a candidate is refused at (its own switch
    # threshold, else the strategy's bar), for `_describe`. Not serialized;
    # a number it lacks falls back to `switch_bar`.
    landing_bars: dict[str, float] = field(default_factory=dict)
    # The tick's strategy, for `human()`: under `dynamic` the active leaves on
    # raw headroom against its own bar, so the weekly line is not the line it
    # is quoted against. Not serialized.
    strategy: str | None = None
    # account number → last fetch-error cause ("http-429", "timeout", ...) for
    # accounts whose usage is unknown this tick. Additive field.
    fetch_errors: dict[str, str] = field(default_factory=dict)
    # account number → ordered window label → utilization pct ("5h", "7d",
    # then scoped model display names). Additive field: the binding pct alone
    # (e.g. "89%") hides which window binds — #115 was reported off that
    # ambiguity.
    windows: dict[str, dict[str, float]] = field(default_factory=dict)
    # account number → its spend (pay-as-you-go credit) reading, when it has
    # one: {"pct", "used", "limit"}. A spend-only account reports no 5h/7d/
    # model window at all, so `windows`/`headroom` are structurally empty for
    # it — exactly the shape `_describe` otherwise reads as "genuinely
    # unreadable" and prints a bare "?" for, collapsing "no windows by
    # design" into "could not read". Additive field.
    spend: dict[str, dict] = field(default_factory=dict)
    # The switch line of the weekly windows (7d and per-model) when one is
    # configured; ``threshold`` stays the 5h window's. Additive field, emitted
    # only when set. Every pct above stays RAW: the lines are applied where
    # the engine compares, never to the numbers it logs.
    weekly_threshold: float | None = None
    # account number → why auto-switch will not pick it ("disabled",
    # "quarantined", "no backup" or "weekly cap 80%", one per account), so such
    # a row does not read like a pickable one. Additive field.
    excluded: dict[str, str] = field(default_factory=dict)

    def _fields(self) -> dict:
        fields = {
            "active": self.active,
            "headroomPct": self.headroom,
            "threshold": self.threshold,
        }
        if self.switch_bar is not None:
            fields["switchBar"] = self.switch_bar
        if self.fetch_errors:
            fields["fetchErrors"] = self.fetch_errors
        if self.windows:
            fields["windowsPct"] = self.windows
        if self.spend:
            fields["spend"] = self.spend
        if self.weekly_threshold is not None:
            fields["weeklyThreshold"] = self.weekly_threshold
        if self.excluded:
            fields["excluded"] = self.excluded
        return fields

    def _describe(self, num: str) -> str:
        reason = self.excluded.get(num)
        text = self._describe_reading(num)
        return f"{text} ({reason})" if reason else text

    def _describe_reading(self, num: str) -> str:
        wins = self.windows.get(num)
        if wins:
            text = " · ".join(f"{name} {pct:.0f}%" for name, pct in wins.items())
            # WHAT actually blocks this candidate — a full 5h/7d block, or
            # only its pinned model's window (which the engine's fallback in
            # `_rank_candidates` can rank around; see `classify_candidate_block`).
            # This candidate's own landing bar, else the same fallback
            # as `human()` below: `switch_bar`, never the raw `threshold`
            # alone under `dynamic`.
            kind, model = classify_candidate_block(
                wins.items(),
                self.landing_bars.get(
                    num,
                    self.switch_bar if self.switch_bar is not None else self.threshold,
                ),
                self.weekly_threshold,
            )
            if num in self.excluded:
                return text  # one reason per row, and the exclusion wins
            if kind == "full":
                text += f" ({model} full)"
            elif kind == "model":
                text += f" ({model_block_label(model)})"
            return text
        h = self.headroom.get(num)
        if h is not None:
            return f"{100 - h:.0f}%"
        spend = self.spend.get(num)
        if spend is not None:
            return (
                f"$$ {spend['pct']:.0f}% "
                f"(${spend['used']:,.2f}/${spend['limit']:,.2f})"
            )
        err = self.fetch_errors.get(num)
        return f"? ({err})" if err else "?"

    def human(self) -> str:
        if self.active is None:
            return "poll: no active account"
        num = self.active.get("number")
        h = self.headroom.get(str(num))
        # The active's own bar stands in for the 5h line, as in the engine.
        bar = self.switch_bar if self.switch_bar is not None else self.threshold
        line = bar
        wins = self.windows.get(str(num))
        if wins:
            # Name the binding window and quote ITS line: "93% used (switch
            # at 85%)" reads as a contradiction once the weekly window has a
            # line of its own, and the bare pct hid which window bound (the
            # #115 ambiguity). Same rule as the engine's trigger.
            binding = binding_window(
                ((label, pct, None) for label, pct in wins.items()),
                bar,
                None if self.strategy == "dynamic" else self.weekly_threshold,
            )
            used = f"{binding.label} {binding.pct:.0f}% used"
            line = binding.line
        elif h is not None:
            used = f"{100 - h:.0f}% used"
        else:
            err = self.fetch_errors.get(str(num))
            used = f"usage unknown ({err})" if err else "usage unknown"
        others = ", ".join(
            f"#{n}: {self._describe(n)}"
            for n in self.headroom
            if n != str(num)
        )
        tail = f" | others: {others}" if others else ""
        return (
            f"Account-{num} ({self.active.get('email')}): {used} "
            f"(switch at {pct_label(line)}%){tail}"
        )


@dataclass(frozen=True)
class SwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "switch"
    # proactive | at-limit | failover | consume-first | priority | alternation
    # | expiring-window | drain | disabled-active | weekly-capped | active-stale
    trigger: str
    from_ref: dict | None
    to_ref: dict | None
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def _fields(self) -> dict:
        return {
            "trigger": self.trigger,
            "from": self.from_ref,
            "to": self.to_ref,
            "warnings": self.warnings,
            "dryRun": self.dry_run,
        }

    def human(self) -> str:
        src = (
            f"Account-{self.from_ref.get('number')}" if self.from_ref else "(none)"
        )
        dst = (
            f"Account-{self.to_ref.get('number')} ({self.to_ref.get('email')})"
            if self.to_ref
            else "?"
        )
        prefix = "[dry-run] would switch" if self.dry_run else "Switched"
        return f"{prefix} {src} -> {dst} ({self.trigger})"


@dataclass(frozen=True)
class NoSwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "no-switch"
    reason: str
    detail: str = ""

    def _fields(self) -> dict:
        return {"reason": self.reason, "detail": self.detail}

    def human(self) -> str:
        return f"no switch: {self.reason}" + (f" ({self.detail})" if self.detail else "")


@dataclass(frozen=True)
class QuarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-quarantined"
    number: str
    email: str
    reason: str

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        return (
            f"Account-{self.number} ({self.email}) quarantined: {self.reason}. "
            f"Log in with it and run 'cswap --add-account --slot {self.number}' "
            "to recover."
        )


@dataclass(frozen=True)
class UnquarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-unquarantined"
    number: str
    email: str
    reason: str = "credentials-replaced"

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        return f"Account-{self.number} ({self.email}) back in rotation ({self.reason})"


@dataclass(frozen=True)
class AllExhaustedEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "all-exhausted"
    earliest_reset_at: str | None
    # TWO STATES REACH THIS ARM AND ONLY ONE IS EXHAUSTION. A deliberate wait
    # is entered BECAUSE every candidate was READ and one still holds quota,
    # so reporting it as an exhausted fleet contradicts its own precondition,
    # in the panel, the JSON and the log. Readability is what carries the
    # gate: every candidate was read, and the consumer separately requires
    # that one of them still holds room.
    deliberate_wait: bool = False
    # The account `earliest_reset_at` is timing, an account_ref shape
    # (`_ref`) like `active`/`from_ref`/`to_ref` elsewhere -- `_earliest_
    # recovery` takes the minimum over EVERY account, active included, so
    # without this `human()` had no way to say whether the wait it announced
    # was for the active's own reset or a peer's. Additive field.
    waiting_on: dict | None = None

    def _fields(self) -> dict:
        return {
            "earliestResetAt": self.earliest_reset_at,
            "deliberateWait": self.deliberate_wait,
            "waitingOn": self.waiting_on,
        }

    def human(self) -> str:
        what = (
            "holding for a nearer reset than any peer offers"
            if self.deliberate_wait
            else "all accounts exhausted"
        )
        who = f" (Account-{self.waiting_on['number']})" if self.waiting_on else ""
        if self.earliest_reset_at:
            return f"{what}; earliest reset {self.earliest_reset_at}{who}"
        return f"{what}; no reset time known"


@dataclass(frozen=True)
class SleepEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "sleep"
    seconds: float
    until: str

    def _fields(self) -> dict:
        return {"seconds": round(self.seconds, 1), "until": self.until}

    def human(self) -> str:
        return f"sleeping {self.seconds / 60:.0f}m (until {self.until})"


@dataclass(frozen=True)
class ErrorEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "error"
    message: str
    transient: bool = True

    def _fields(self) -> dict:
        return {"message": self.message, "transient": self.transient}

    def human(self) -> str:
        return f"error: {self.message}" + (" (will retry)" if self.transient else "")


@dataclass(frozen=True)
class ConfigWarningEvent(AutoSwitchEvent):
    """A configuration value is syntactically fine but provably inert (e.g.
    an ``autoswitch.model`` name no account reports). Not an error: the
    engine keeps running on the axes that do exist."""

    kind: ClassVar[str] = "config-warning"
    message: str

    def _fields(self) -> dict:
        return {"message": self.message}

    def human(self) -> str:
        return f"warning: {self.message}"


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class TickOutcome(enum.Enum):
    """Outcome of one evaluation tick; values double as --once exit codes."""

    SWITCHED = 0
    ERROR = 1
    NO_ACTION = 2
    BLOCKED = 3  # wanted to switch but no viable target / all exhausted


# Quarantine state persisted fingerprints from a local refresh-token-only
# helper; oauth.credential_fingerprint is identical for refresh-token creds.
# Setup-token quarantines stored None where the shared helper now yields a
# full-content hash — those release once on first recheck and re-quarantine on
# the next dead freshen (one harmless extra cycle, migration only).
_refresh_fingerprint = oauth.credential_fingerprint


def _window_pcts(
    usage: dict | None, models: tuple[str, ...] = ()
) -> dict[str, float]:
    """Ordered window label → pct: "5h", "7d", then configured scoped names.

    Deliberately restricted to the windows the *decision* reads (same
    ``models`` filter): showing an unconfigured scoped window at 100% next
    to a switch onto that account would look like a bug, when the engine
    correctly ignored it. Full per-model usage lives in ``cswap list``.
    """
    return {
        name: pct for name, pct, _ in oauth.relevant_windows(usage, models)
    }


# Reset math moved to poll_policy with the cadence numbers; aliased for the
# engine's sleep scheduling and the test suite.
_limiting_reset_ts = poll_policy.limiting_reset_ts
_earliest_future_reset_ts = poll_policy.earliest_future_reset_ts
_parse_reset_ts = poll_policy.parse_reset_ts


def _seven_day_reset_ts(usage: dict | str | None, now: float) -> float | None:
    """Epoch of an account's 7-day (weekly) window reset, or None if unknown
    or already past.

    The consume-first strategy ranks by this — the weekly window is the
    perishable quota (the 5-hour one recycles too fast to be worth planning
    around). A stale snapshot can carry a ``resets_at`` that has since
    elapsed; treated as a real instant it would sort the *just-rolled-over*
    account (the least perishable quota of all) as "soonest", so past ==
    unknown. Plain ``ts <= now``: RESET_SLACK_S is poll-scheduling lag
    tolerance, not ranking input — padding here would turn a genuinely
    imminent reset into a false reset-unknown hold.
    """
    if isinstance(usage, dict):
        window = usage.get("seven_day")
        if isinstance(window, dict):
            ts = _parse_reset_ts(window.get("resets_at"))
            if ts is not None and ts > now:
                return ts
    return None


def _perishes_before_active(
    candidate_usage: dict | str | None,
    active_usage: dict | str | None,
    now: float,
) -> bool:
    """Whether a candidate's 7-day window resets sooner than the active's own.
    The active's own headroom will still be there next tick, but a
    candidate's window that resets first expires whatever it is not spent
    on. Both read through `_seven_day_reset_ts`. A None (unknown or already
    past) CANDIDATE reset is never "sooner" -- it sorts to +inf like the
    ranking key `_rank_dynamic_candidates` already uses, and must keep
    losing, the same reading `_seven_day_reset_ts` already gives it (past
    == unknown). A None ACTIVE reset is conservative instead, never +inf:
    it collapses "just rolled over, nothing pending" with "never fetched"
    indistinguishably, and only the first of those would justify waiving
    the floor for every candidate with a real reset at once -- an
    ambiguous signal must not carry that much weight.
    """
    candidate_ts = _seven_day_reset_ts(candidate_usage, now)
    if candidate_ts is None:
        return False
    active_ts = _seven_day_reset_ts(active_usage, now)
    return active_ts is not None and candidate_ts < active_ts


def consume_first_rank_key(
    usage: dict | str | None,
    threshold: float,
    now: float,
    models: Sequence[str] = (),
    *,
    weekly_threshold: float | None = None,
    scale: float | None = None,
) -> tuple:
    """Consume-first sort key for one candidate account.

    Same two tiers ``_rank_candidates`` gates on below the threshold —
    servable (``h > SPENT_HEADROOM_PCT``) before landing-healthy — then
    soonest 7-day reset, most headroom breaking ties. Pulled out so a display
    built from this key agrees with the account the engine picks WHEN the
    engine itself ranks through this key -- not every ``dynamic`` tick does
    (see the TUI panel's own comment on this).
    """
    h = oauth.account_headroom(usage, models)
    if h is None:
        h = 0.0
    reset_ts = _seven_day_reset_ts(usage, now)
    # Landing health and the tie-break against each window's OWN line (lines.py);
    # with one line ``over`` is ``100 - h >= threshold`` and ``line_headroom`` is
    # ``h``, bit for bit.
    binding = binding_window(
        oauth.relevant_windows(usage if isinstance(usage, dict) else None, models),
        threshold,
        weekly_threshold,
        scale=scale,
    )
    over = binding.over if binding is not None else (100.0 - h) >= threshold
    lh = binding.line_headroom if binding is not None else h
    return (
        0 if h > SPENT_HEADROOM_PCT else 1,
        1 if over else 0,
        reset_ts if reset_ts is not None else float("inf"),
        -lh,
    )


def _binding_recovery_ts(
    usage: dict | str | None,
    models: Sequence[str],
    now: float,
    *,
    threshold: float | None = None,
    weekly_threshold: float | None = None,
    scale: float | None = None,
) -> float:
    """When this account's *binding* window comes back, as a sort key.

    The binding window is the one holding the account back — the window with
    the least headroom against its own switch line (``lines.binding_window``),
    which with one line is simply the highest utilization among the windows
    that gate it (the same set ``account_headroom`` measures, so ranking and
    headroom can never disagree about which window matters). Its reset is the
    moment the account becomes useful again. With a weekly line both lines
    are required; without one the threshold cannot change the answer.

    TWO RULES, and which one applies depends on whether anything is AT a
    limit. Below 100 the binding window is the one named above and its
    own reset is the answer. Once any window is at or over 100 the account is
    back only when the LAST of those blockers resets, which is a different
    window whenever a weekly limit is spent alongside a five-hour one.

    So this and ``account_headroom`` DO name different windows, by design.
    Headroom is ``100 - max(pct)`` and answers "how blocked"; this answers
    "when usable". Measured on 5h at 100.5 resetting in 40 minutes with 7d at
    100.0 four days out: headroom is set by the 5h, and this returns the 7d,
    because the account is not usable when the five-hour window rolls over.

    Not the weekly window: with every account in the 90s the thing that
    decides where to go is which 5-hour window rolls over first, and that is
    routinely minutes away while the weekly one is days away.

    Returns ``inf`` when unknown or already past, so such accounts sort last
    rather than masquerading as "back immediately" — a stale ``resets_at``
    would otherwise rank a snapshot nobody has refreshed above a measured,
    genuinely imminent one.
    """
    # Pick the BINDING window first, then ask for its reset. Filtering on the
    # reset before the max lets a lower window win whenever the binding one's
    # reset is unknown or past — measured: 7d at 95% with no resets_at and 5h
    # at 40% resetting in an hour returned "back in an hour", which is the
    # opposite of what binds. An account whose binding window has no usable
    # reset is one we cannot schedule around, and inf sorts it last.
    windows = list(oauth.relevant_windows(usage, models))
    if not windows:
        return float("inf")
    # Tied windows all bind, so the account is back only when the LAST of them
    # resets. Take the binding PCT: `max(windows)` returns the FIRST of a tie
    # and `relevant_windows` emits 5h before 7d.
    binding = max(w[1] for w in windows)
    # A WEEKLY LINE moves which window binds below the limit (lines.binding_window).
    if weekly_threshold is not None and binding < 100.0:
        if threshold is None:
            raise ValueError("threshold is required alongside weekly_threshold")
        resets_at = binding_window(
            windows, threshold, weekly_threshold, scale=scale
        ).resets_at
        ts = _parse_reset_ts(resets_at)
        return ts if ts is not None and ts > now else float("inf")
    # At or above the limit every blocker counts -- exactly the set
    # `limiting_reset_ts` reads, which is what announces from here. Below it
    # the max-pct tie binds. Narrowing the at-limit case to the tie makes the
    # two readers agree only when the blockers are bit-identical, and
    # `utilization` is copied through unclamped, so one ulp apart the ranking
    # says unknowable while the announcement names a moment. A tied window
    # with no reset is skipped rather than fatal for the same reason.
    blocking = (
        (lambda pct: pct >= 100.0) if binding >= 100.0
        else (lambda pct: pct == binding)
    )
    stamps = [ts for ts in
              (_parse_reset_ts(w[2]) for w in windows if blocking(w[1]))
              if ts is not None]
    return max(stamps) if stamps and max(stamps) > now else float("inf")


class ThresholdMap(dict):
    """Effective switch threshold per account number — total by construction.

    Every account with a per-account override maps to that override; every
    other account, including one that is not in the fleet at all, reads the
    global ``autoswitch.threshold``. Totality lives here rather than at each
    of the ten call sites: they subscript directly (``thresholds[num]``), and
    a ``.get(num, default)`` convention would be one forgotten default away
    from a ``KeyError`` mid-tick, in a code path that runs unattended.
    """

    def __init__(self, overrides: Mapping[str, float], default: float) -> None:
        super().__init__(overrides)
        self.default = default

    def __missing__(self, key: str) -> float:
        return self.default


def _every_candidate_above_threshold(
    candidates: Sequence[str],
    over: dict[str, bool | None],
) -> bool:
    """Whether every measured candidate is at or over its own switch lines.

    An unmeasured candidate (``None`` = no readable window) does not block the
    verdict (it may be healthy, but it cannot be *chosen* either — the caller
    skips unreadable rows) as long as at least one candidate was measured.
    """
    # Each flag is that account's verdict against ITS OWN lines, so a fleet is
    # only "all above" when no account has room under the rule it is actually
    # governed by. One account with a higher line still sitting under it is a
    # real landing spot, and the all-above regime must not swallow it.
    measured = [over.get(n) for n in candidates if over.get(n) is not None]
    if not measured:
        return False
    return all(measured)


def _every_account_above_threshold(
    candidates: Sequence[str],
    over: dict[str, bool | None],
    active_over: bool | None,
) -> bool:
    """Whether the active account AND every measured candidate are at or over
    their own switch lines (a candidate's own, when it has one) — the state
    where "land somewhere healthy" has no answer. The ACTIVE is judged past the
    strategy's threshold AND its own line, whichever is higher (the caller
    builds both verdicts): an account under its own line is not in trouble, and
    recovery ranking must not pull it onto a peer with less room.

    Requires the active account's own verdict to be known (``None`` = no
    readable window): without it we do not know we are in this state, and
    guessing here would relax the landing rule on an ordinary tick. Reads the
    same per-window verdict as the trigger and the landing gate, so the three
    cannot disagree about what "above the threshold" means.
    """
    if not active_over:
        return False
    return _every_candidate_above_threshold(candidates, over)


def _ref(number: str, email: str) -> dict:
    return {"number": int(number), "email": email}


def _headroom_by_account(
    usage: dict[str, dict | str | None], models: tuple[str, ...]
) -> dict[str, float | None]:
    """Per-account headroom derived from decision values."""
    return {
        num: oauth.account_headroom(
            value if isinstance(value, dict) else None, models
        )
        for num, value in usage.items()
    }


def _dynamic_active_headroom(
    settings: "AutoSwitchSettings",
    models: tuple[str, ...],
    usage: dict[str, dict | str | None],
    current: str,
    active_headroom: float | None,
    thresholds: Mapping[str, float] | None = None,
) -> float | None:
    """Widen ``active_headroom`` to the unmodeled 5h/7d value under
    ``dynamic``, so the trigger classification and every re-rank this tick
    read the active account on the same basis. ``headroom`` is always
    model-gated (folds ``models`` in), so a pinned model's own window can
    read the ACTIVE as blocked while its 5h/7d have real room — this only
    widens, never narrows, and only runs under ``strategy == "dynamic"``.
    Both the first classification and the consume-first phase-2 refetch
    call this on the SAME axis — a second, independent computation at
    either site is how the trigger and the re-rank end up deciding on
    different bases within one tick.

    Only when :func:`_model_window_binds_everywhere` says the model window
    is a fleet-wide blackout: a real candidate still open on the model
    axis (this account's own window bites nobody else) must read the
    active as genuinely walled, or the engine calls a fully-blocked active
    HEALTHY and never leaves it (an active with Fable at 100% stays
    pinned while a candidate with Fable at 82% has room and sits
    idle).
    """
    if settings.strategy != "dynamic" or not models or active_headroom is None:
        return active_headroom
    if not _model_window_binds_everywhere(
        usage, models, settings.threshold, settings.weekly_threshold, thresholds
    ):
        return active_headroom
    unmodeled = _headroom_by_account(usage, ()).get(current)
    if unmodeled is not None and unmodeled > active_headroom:
        return unmodeled
    return active_headroom


def classify_candidate_block(
    windows: Iterable[tuple[str, float]],
    threshold: float,
    weekly_threshold: float | None = None,
) -> tuple[str, str | None]:
    """Why one candidate is blocked at ``threshold`` (and ``weekly_threshold``
    for the weekly windows, when set), given its windows.

    ``windows`` is any iterable of ``(label, pct)`` — the same labels
    :func:`oauth.relevant_windows` reports, "5h"/"7d" plus each configured
    model's scoped display name. A window blocks when its OWN pct is at or
    over ITS OWN line (``lines.window_line``) — the landing gate's own
    arithmetic (``_rank_candidates_pass``: ``binding.over``, which with one
    line is ``(100.0 - h) >= bar`` where ``h = 100 - max(pcts)``, i.e. the
    binding pct itself, and ``bar`` is
    ``proactive_switch_bar_pct(strategy, settings.threshold)`` — the raw
    threshold for every strategy but ``dynamic``), read per window
    instead of folded across all of them. Three outcomes: ``"open"``
    (nothing blocks), ``"full"`` (a 5h/7d window blocks — no model choice
    escapes that one, named the same way a model block already is: the
    first in `windows` order, i.e. 5h before 7d when both block), or
    ``"model"`` (every blocking window is a scoped model window, naming
    the first — dropping that model from the criteria set is what escapes
    it, not moving accounts). This is a report, not a
    decision: the engine's own model-window fallback in ``_rank_candidates``
    already acts on the same distinction, so the panel and the decision log
    read it here instead of re-deriving it and risking a different answer.
    """
    blocking = [
        (label, pct)
        for label, pct in windows
        if pct >= window_line(label, threshold, weekly_threshold)
    ]
    if not blocking:
        return "open", None
    # 5h/7d before models in `relevant_windows` order, so the first
    # matching entry in `blocking` is deterministically 5h over 7d. A refused
    # probe's `rejected` window is the account at its limit: full, not a model.
    full_labels = ("5h", "7d", oauth.REJECTED_LABEL)
    full = next((label for label, _ in blocking if label in full_labels), None)
    if full is not None:
        return "full", full
    return "model", blocking[0][0]


def model_block_label(model: str) -> str:
    """The shared "blocked by this model's window alone" chip/log text.

    ONE function so the panel, the decision log, and any future
    ``cswap list`` reader change together (the way the TUI's
    ``chip_label`` does) — a second, independently-worded copy is how a
    rename like this one (``-only`` -> ``-walled``, the owner read "only"
    as "can ONLY serve this model", backwards from the intent: the
    account's 5h/7d still have room, only the model window blocks) drifts
    between call sites.
    """
    return f"{model}-walled"


def _model_window_binds_everywhere(
    usage: dict[str, dict | str | None],
    models: tuple[str, ...],
    threshold: float,
    weekly_threshold: float | None = None,
    lines: Mapping[str, float] | None = None,
) -> bool:
    """True only when the model window blocks every account in ``usage``
    (model-gated) and at least one of them is blocked ONLY by that window
    (:func:`classify_candidate_block` returns ``"model"``, never
    ``"open"``) — i.e. dropping ``models`` is what rescues the fleet, not
    a stand-in for a genuine 5h/7d exhaustion. "A MODEL WINDOW IS NOT A
    BLACKOUT" only holds where staying model-gated is worse than
    every alternative; the moment ANY account (the active included, since
    it is always a key of ``usage``) is still OPEN with the model folded
    in, the window does not bind everywhere. `_rank_candidates`'s retry,
    the proactive/alternation ranker's copy of it, and
    `_dynamic_active_headroom`'s widening all consume this ONE predicate
    rather than re-deriving their own — the duplicated retry (measured
    as a fleet stuck switching onto, and then pinned on, a
    Fable-100% wall while a real Fable-82% candidate sat idle) is what
    happens when they don't.

    An account with NO readable 5h/7d window at all — an unreadable fetch,
    or a spend-only credit slot — is SKIPPED, never read as "open":
    ``classify_candidate_block([], threshold)`` returns ``"open"`` for that
    empty window list exactly as it would for a genuinely open account, so
    one such account in the fleet would silently disarm this predicate for
    every genuinely model-only-walled account (measured: a
    spend-only slot #8 held `all accounts exhausted` while a real Fable
    candidate's 5h/7d sat open).

    ``lines`` holds per-account overrides (the tick's ``ThresholdMap``): an
    account is judged on its own line, the one the ranking lands it on, any
    other on ``threshold``.
    """
    if not models:
        return False
    saw_model_only_wall = False
    for num, value in usage.items():
        windows = [
            (label, pct)
            for label, pct, _ in oauth.relevant_windows(
                value if isinstance(value, dict) else None, models
            )
        ]
        if not windows:
            continue
        outcome, _ = classify_candidate_block(
            windows, (lines or {}).get(num, threshold), weekly_threshold
        )
        if outcome == "open":
            return False
        if outcome == "model":
            saw_model_only_wall = True
    return saw_model_only_wall


def record_manual_switch(
    switcher: ClaudeAccountSwitcher,
    source: str,
    from_ref: dict | None,
    to_ref: dict | None,
) -> None:
    """A hand switch leaves the engine's trace: a decisions-log line
    (when ``decision_log`` is on) and, for a real move, ``lastActiveAt`` for
    BOTH accounts at the hand's own time, so no dwell or warmth reads the
    engine's stale stamp, and ``lastManualSwitchAt``/``To``, by which
    `dynamic` keeps a healthy account the user switched to (`_newest_switch`).
    Not ``lastSwitchTo``/``lastSwitchFrom``/``leftTrigger``: the no-return bar
    is disarmed by a hand switch on purpose.

    Called only through `ClaudeAccountSwitcher._record_manual_switch`, by hand
    callers (TUI, CLI, menubar) that run with no engine of their own, so it
    writes the files itself; never by the engine, whose `_perform` holds the
    state lock across its own switch. Nothing escapes it: a record must never
    fail the switch it follows.
    """
    try:
        moved = from_ref != to_ref
        event = (
            SwitchEvent(trigger=f"manual: {source}", from_ref=from_ref, to_ref=to_ref)
            if moved
            else NoSwitchEvent(reason="already-active", detail=f"manual: {source}")
        )
        backup_dir = switcher.backup_dir
        if load_settings(backup_dir).decision_log:
            decision_logger(backup_dir).info("%s %s", event.ts, event.human())
        if moved:
            path = backup_dir / STATE_FILENAME
            with FileLock(backup_dir / STATE_LOCK_FILENAME):
                state = _read_state_file(path)
                stamps = state.get("lastActiveAt")
                stamps = dict(stamps) if isinstance(stamps, dict) else {}
                now = switcher._usage_store.clock()
                for ref in (from_ref, to_ref):
                    if ref and ref.get("number") is not None:
                        stamps[str(ref["number"])] = now
                state["schemaVersion"] = STATE_SCHEMA_VERSION
                state["lastActiveAt"] = stamps
                if to_ref and to_ref.get("number") is not None:
                    state["lastManualSwitchAt"] = now
                    state["lastManualSwitchTo"] = str(to_ref["number"])
                atomic_write_json(path, state)
    except Exception:  # noqa: BLE001 -- a record must never fail the switch
        _logger.warning("could not record the manual switch", exc_info=True)


def record_limit_switch(
    switcher: ClaudeAccountSwitcher, to_ref: dict | None, trigger: str = "at-limit"
) -> None:
    """The pin's 429 wall switch leaves its trace: it calls ``switch()``
    with no ``manual_source``, so without this ``last_engine_switch`` keeps
    answering with the engine's older switch. Only ``lastLimitSwitchAt``,
    ``lastLimitSwitchTo`` and ``lastLimitSwitchTrigger`` (the pin's own trigger,
    e.g. ``refused``), the engine's and the hand's records untouched. Nothing
    escapes it: a record must never fail the switch it follows."""
    try:
        if to_ref and to_ref.get("number") is not None:
            backup_dir = switcher.backup_dir
            path = backup_dir / STATE_FILENAME
            with FileLock(backup_dir / STATE_LOCK_FILENAME):
                state = _read_state_file(path)
                state["schemaVersion"] = STATE_SCHEMA_VERSION
                state["lastLimitSwitchAt"] = switcher._usage_store.clock()
                state["lastLimitSwitchTo"] = str(to_ref["number"])
                state["lastLimitSwitchTrigger"] = trigger
                atomic_write_json(path, state)
    except Exception:  # noqa: BLE001 -- a record must never fail the switch
        _logger.warning("could not record the at-limit switch", exc_info=True)


def _active_reading_blind(entry: UsageEntry | None, now: float) -> bool:
    """Whether a 429 is keeping the ACTIVE account's usage from being read.

    True while the account's usage refresh is being refused with a 429 and
    the reading it left behind is older than ``STALE_OK_S``, or there is
    none.

    The store keeps such a reading decision-trusted until its window resets,
    because usage only rises within a window: the reading is a lower bound.
    A lower bound can show that an account has reached its line. It cannot
    show that the account is still below it, and the active account is the
    one being spent while its refresh is refused (#208: a frozen 70% under a
    90 line while the account stood at 96%).

    So the engine reads the stored value in one direction only. At or over a
    line it acts on it like any other reading. Below every line, or with the
    store's trust gone (the window reset during the backoff), the tick counts
    toward ``unhealthy_ticks`` and the engine then leaves under the
    ``active-stale`` trigger: after the cooldown, and only for an account
    ``_rank_verified_landings`` accepts. With no such account it stays, since
    an account it cannot measure is no better a place to be.

    One 429 starts the count. A ``Retry-After: 3600`` is honored as a
    75-minute backoff (``usage_store._failure_backoff_s``), so waiting for a
    second refusal would wait that long.

    A reading another machine hands over (``cswap import-usage``) is being
    refreshed there, so it is not blind. A failure other than a 429 keeps the
    store's own trust rules and, once those lapse, the failover.
    """
    return (
        entry is not None
        and entry.sentinel is None
        and entry.last_error == "http-429"
        and (entry.age_s is None or entry.age_s > STALE_OK_S)
        and not entry.held(now)
    )


def _reading_verified(entry: UsageEntry | None, now: float) -> bool:
    """Whether an account's stored reading is a current measurement: taken
    within the serve TTL, with no failed refresh since. ``fresh`` alone reads
    the time of the last success, which a later 429 does not move."""
    return (
        entry is not None
        and entry.sentinel is None
        and entry.consecutive_failures == 0
        and entry.fresh(now)
    )


def _left_blind_unread(
    state: dict, entries: Mapping[str, UsageEntry], current: str | None
) -> str | None:
    """The account the engine left under ``active-stale`` and has not read
    since, while the engine still stands where that move put it: its stored
    reading is the number nobody trusted, so an ordinary move may not return
    to it (`_left_account_recovered`, `dynamic`'s rotation and escapes)."""
    if state.get("leftTrigger") != "active-stale" or state.get("lastSwitchFrom") is None:
        return None
    left = str(state["lastSwitchFrom"])
    landed_on = state.get("lastSwitchTo")
    if landed_on is not None and current is not None and str(landed_on) != str(current):
        return None
    entry = entries.get(left)
    return left if entry is None or entry.consecutive_failures > 0 else None


def _healthy_peers(
    settings: AutoSwitchSettings,
    state: dict,
    entries: Mapping[str, UsageEntry],
    current: str | None,
    oauth_candidates: Sequence[str],
) -> list[str]:
    """``oauth_candidates`` less the account left under ``active-stale`` and not
    read since (`_left_blind_unread`, `dynamic` only): the peers a healthy active's
    own moves (the primary's walk, the rotation, the walled escape) may name. The
    tick and the "Next best" panel both read it, so one fleet names one primary."""
    unread = (
        _left_blind_unread(state, entries, current)
        if settings.strategy == "dynamic"
        else None
    )
    return [n for n in oauth_candidates if n != unread]


def _blind_detail(binding: BindingWindow | None, entry: UsageEntry | None) -> str:
    """What the engine last knew of an active account that is
    ``_active_reading_blind``, for the events that explain a hold or a move."""
    if binding is None or entry is None or entry.age_s is None:
        return "no current reading, usage refresh rate-limited"
    return (
        f"{binding.label} {pct_label(binding.pct)}% read "
        f"{round(entry.age_s / 60)}m ago, usage refresh rate-limited"
    )


class AutoSwitchEngine:
    """Threshold-policy auto-switcher over a :class:`ClaudeAccountSwitcher`.

    ``on_event`` receives every :class:`AutoSwitchEvent`; exceptions it raises
    are not caught (a broken frontend should fail loudly in tests). ``clock``
    is wall time (persisted cooldown timestamps must survive processes).
    """

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.switcher = switcher
        self.settings = settings
        # Model(s) whose per-model weekly limit also binds the switch decision
        # (empty = account-wide 5h/7d only). ``settings.model`` is a comma-
        # separated list ("Fable", "Opus,Sonnet", "all"); parse once here and
        # pass everywhere usage windows are read — decisions, cadence, and
        # reset scheduling must all see the same axes.
        self._models = parse_model_names(settings.model)
        # Poll plans written by the collector must key on the same lines/
        # models the engine decides with (CLI overrides included), not on
        # whatever the settings file happens to say.
        # The fleet MINIMUM, not the global: poll_policy's urgent mode fires
        # at `new_pct >= threshold - 15`, so the lowest line in the fleet is
        # the one that decides when collection must already be tight. Taking
        # the minimum can only make collection earlier, never lazier — the
        # safe direction when accounts disagree about where their line is.
        switcher.set_poll_policy_inputs(
            self._min_effective_threshold(), settings.weekly_threshold, self._models
        )
        self.on_event = on_event
        self.dry_run = dry_run
        self.state_path = state_path or (switcher.backup_dir / STATE_FILENAME)
        self.clock = clock
        # Only one LIVE engine per machine. Two of them race: `_perform`'s
        # state lock serializes the *write*, but at-limit and failover skip
        # the cooldown by design, so both decide independently and the second
        # switches away from what the first just chose. The loser is demoted
        # to dry-run, not refused: a second TUI must still show its dashboard.
        # flock rides the open file description, so a killed holder frees it
        # with no stale-pid sweep of ours.
        self._live_lock: FileLock | None = None
        self.demoted_from_live = False
        # The errno that stopped us, when it was not contention. None means
        # the ordinary case: somebody else holds it.
        self._live_lock_error: OSError | LockError | None = None
        if not self.dry_run:
            lock = FileLock(switcher.backup_dir / LIVE_LOCK_FILENAME, timeout=0)
            try:
                got = lock.acquire()
            except (OSError, LockError) as exc:
                # `acquire()` CREATES the lock's directory and file, so an
                # unwritable backup_dir raises here -- the same reason
                # `_retry_live_promotion` guards the identical call. This one
                # is on the ordinary CLI path, ahead of anything that could
                # turn it into an exit code, so it replaced `cswap auto`'s
                # documented 0/1/2/3 with a traceback.
                #
                # Demoting is the answer the loser already gets. WHY is not:
                # a lock nobody can create is not a lock somebody else holds,
                # and saying "another engine is running" about a machine with
                # no other engine sends the operator looking for a process
                # that does not exist while every tick decides to switch and
                # does not.
                got = False
                self._live_lock_error = exc
            if got:
                self._live_lock = lock
            else:
                self.dry_run = True
                self.demoted_from_live = True
        self._decisions = None
        self._stop = threading.Event()
        # Cuts the current inter-tick sleep short (a session threshold change
        # from the TUI should show a fresh decision now, not next interval).
        self._wake = threading.Event()
        # Clear for the whole tick. `stop()` waits on it before freeing the
        # LIVE lock, so a successor cannot start acting while the
        # predecessor's tick is still mutating.
        self._tick_in_flight = threading.Event()
        self._tick_in_flight.set()
        # WHICH thread runs the tick, so `stop()` can tell "wait for the
        # worker" from "I am the worker" — waiting in the second case
        # deadlocks the TUI's toggle and `cswap auto`'s SIGTERM alike.
        self._tick_thread_id: int | None = None
        # Set while the worker is parked INSIDE `on_event`, the one state
        # `stop()` must not wait on: in the TUI that callback runs on the very
        # thread calling `stop()`. `_tick_thread_id` cannot answer this — it
        # says who runs the tick, and here that is correctly someone else.
        self._emit_in_flight = threading.Event()
        # Set when `stop()` could not release LIVE safely because the SWITCH is
        # on the calling thread. The tick's own exit path does it instead.
        self._release_pending = False
        # True only while `switch_to` is rewriting credentials — narrower than
        # `_tick_in_flight`, because the REWRITE is what a successor must not
        # interleave with.
        self._switch_in_flight = False
        # `stop()` is both a SIGTERM handler and a TUI callback, so it can
        # arrive on top of itself; non-reentrant it double-released the lock.
        self._stop_lock = threading.RLock()
        self._unhealthy_ticks = 0
        # Set once the network cause of an expired active token is logged;
        # cleared when the outage ends so the next one is logged again.
        self._network_outage_logged = False
        self._health_account: str | None = None
        # Both set per tick: a known-reset sleep target, and whether a BLOCKED
        # outcome is static enough (truly exhausted / no candidates) to wait
        # longer than the normal interval.
        self._sleep_until_ts: float | None = None
        self._blocked_wait_long = False
        # Per tick too: whether the active is inside the danger band, which
        # bounds `_next_delay`'s sleep.
        self._danger_band = False
        # Per tick too: slot -> own threshold (the tick's ThresholdMap, read with
        # `.get`, so overrides only), and the headroom the active account is
        # walled at (its own, or SPENT_HEADROOM_PCT).
        self._bars: dict[str, float] = {}
        self._active_wall = SPENT_HEADROOM_PCT
        # Per tick: the vetoed-peer clause `_emit` appends to every NoSwitchEvent,
        # cleared when the tick ends so it never reaches an event outside it.
        self._veto_note = ""
        # The percent step's tracker: this process's last, kept for a dry run
        # (which writes no state).
        self._stay: dict | None = None
        # Idle-hold: when the active token expired while Claude Code owns it
        # (and is therefore idle), crawl instead of counting unhealthy ticks.
        # ``_idle_hold_since`` survives across ticks (elapsed-time cap);
        # ``_idle_hold_slow`` is per-tick like ``_blocked_wait_long``.
        self._idle_hold_since: float | None = None
        self._idle_hold_slow = False
        # One-shot typo guard for ``autoswitch.model``: resolved (and possibly
        # warned) on the first tick where every relevant account has readable
        # usage — adaptive polling legitimately leaves gaps before that.
        self._model_check_done = not self._models
        self._demotion_announced = not self.demoted_from_live
        # Set by `_emit` when a consumer's pipe is gone; only `run_loop` reads
        # it. `--once` never reaches that loop, which is why the emit records
        # rather than raises.
        self._consumer_gone = False

    def _announce_demotion(self) -> None:
        """Say once, on the first tick, that this engine lost the LIVE lock.

        Not from ``__init__``: the frontend installs its event sink after
        construction (Textual also refuses a ``call_from_thread`` from the
        thread that built the app), so a constructor emit reaches nobody.
        On ``tick`` rather than ``run_loop`` because ``cswap auto --once``
        never enters the loop — a cron tick that demoted itself must still
        say so.
        """
        if self._demotion_announced:
            return
        self._demotion_announced = True
        if self._live_lock_error is not None:
            self._emit(
                ConfigWarningEvent(
                    message=f"the LIVE auto-switch lock could not be taken "
                            f"({self._live_lock_error}) — this one is watching "
                            f"only (dry-run), and it will keep retrying"
                )
            )
            return
        self._emit(
            ConfigWarningEvent(
                message="another LIVE auto-switch engine is already running "
                        "on this machine — this one is watching only "
                        "(dry-run)"
            )
        )

    # -- state file ---------------------------------------------------------

    def _state_lock(self) -> FileLock:
        return FileLock(self.state_path.parent / STATE_LOCK_FILENAME)

    def _read_state(self) -> dict:
        return _read_state_file(self.state_path)

    def _mutate_state(self, mutator: Callable[[dict], None]) -> dict:
        """Read-modify-write the state file under its lock; returns new state.

        The lock prevents two concurrent engines (loop + cron ``--once``) from
        overwriting each other's quarantine/cooldown updates. Never called
        while any other lock is held.
        """
        with self._state_lock():
            state = self._read_state()
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            mutator(state)
            atomic_write_json(self.state_path, state)
            return state

    # -- quarantine -----------------------------------------------------------

    def _quarantine(self, number: str, email: str, reason: str) -> None:
        # THE READER THAT SEPARATES FAILED FROM ABSENT, here as well as at
        # the release. A failed read fingerprints as None, which is exactly
        # what a genuinely ABSENT backup records -- and the release then
        # reads any later readable credential as "the user replaced it".
        # Guarding only the release leaves that hole open from this end.
        creds, unreadable = self.switcher._read_account_credentials_ex(
            number, email
        )
        fingerprint = None if unreadable else (
            _refresh_fingerprint(creds) if creds else None
        )

        def add(state: dict) -> None:
            # THE MIGRATED ROSTER, as every other caller reads. The plain
            # one has no `organizationUuid` on a pre-org row, so a later
            # backfill -- which any ordinary command runs -- makes the
            # composite compare read a standing bar as "the account moved"
            # and release it with a false `account-replaced`.
            row = ((self.switcher._get_sequence_data_migrated() or {})
                   .get("accounts", {}).get(number) or {})
            state.setdefault("quarantine", {})[number] = {
                "email": email,
                # THE COMPOSITE, because an address alone is not an account:
                # the personal/org pattern puts one address in two slots, and
                # a carry that matches on the address moves the bar onto the
                # sibling. A persisted record may not carry this key.
                "organizationUuid": row.get("organizationUuid") or "",
                "reason": reason,
                "at": _now_iso(),
                "refreshTokenFingerprint": fingerprint,
                # None means ABSENT; this says the generation was never
                # learned, so nothing may release on a compare against it.
                "fingerprintUnknown": unreadable,
            }

        self._mutate_state(add)
        self._emit(QuarantineEvent(number=number, email=email, reason=reason))

    def _release_recovered_quarantines(self, state: dict) -> dict:
        """Drop quarantine entries whose credential was replaced since.

        A changed refresh-token fingerprint (or a removed/re-added slot) means
        the user re-logged in and re-captured the account — the dead lineage
        is gone, so it re-enters rotation.
        """
        quarantine = state.get("quarantine")
        if not isinstance(quarantine, dict) or not quarantine:
            return state
        to_release: list[tuple[str, str, str]] = []
        to_bind: list[tuple[str, str | None]] = []
        to_rekey: list[tuple[str, str]] = []
        roster = (
            self.switcher._get_sequence_data_migrated() or {}
        ).get("accounts", {})

        def _identity(num: str) -> tuple[str, str] | None:
            row = roster.get(num)
            if not isinstance(row, dict):
                return None
            return (row.get("email") or "", row.get("organizationUuid") or "")

        def _recorded(e: dict) -> tuple[str, str | None]:
            org = e.get("organizationUuid")
            return (e.get("email", ""), org if isinstance(org, str) else None)

        def _is(now: tuple[str, str] | None, rec: tuple[str, str | None]) -> bool:
            if now is None or not rec[0]:
                return False
            # A record written before the org was captured can only match on
            # the address, which is why an ambiguous one is released below
            # rather than guessed at.
            return now[0] == rec[0] if rec[1] is None else now == (rec[0], rec[1])

        # A slot whose identity is UNCHANGED keeps its own bar, so it is not
        # a place another may move to. One that MOVED is vacating, which is
        # what lets two barred slots exchange.
        staying = {
            n for n, e in quarantine.items() if _is(_identity(n), _recorded(e))
        }
        for number, entry in quarantine.items():
            recorded = _recorded(entry)
            barred_email = recorded[0]
            if not _is(_identity(number), recorded):
                # THE BAR IS ON A SLOT AND THE ACCOUNT CAN MOVE. `swap` and
                # `move` exchange the roster rows AND the credentials, so the
                # barred lineage lands on another number while this one has
                # correctly stopped being about it. Releasing without looking
                # puts it straight back in rotation, and nothing re-checks an
                # identity conflict before the switch. Only when exactly one
                # OTHER unbarred slot holds it: two would be a guess.
                # A LEGACY RECORD NEVER CARRIES. It names an address, not
                # an account, so on the personal/org pair it cannot say
                # which slot now holds the barred one -- and carrying on
                # the address alone puts the bar on the sibling, where the
                # blind bind writes THAT account's generation and no later
                # compare can lift it. Releasing is what this did before
                # the carry existed; a guess is not.
                elsewhere = [] if recorded[1] is None else [
                    n for n in roster
                    if n != number
                    and n not in staying
                    and _is(_identity(n), recorded)
                ]
                if barred_email and len(elsewhere) == 1:
                    to_rekey.append((number, elsewhere[0]))
                    continue
                to_release.append(
                    (number, barred_email, "account-replaced")
                )
                continue
            # Past the identity test, so the slot still holds the account
            # the record names and the two spellings are the same string.
            email_now = barred_email
            # THE READ THAT SEPARATES FAILED FROM ABSENT. The plain reader
            # answers "" for both, so one locked Keychain or one EACCES
            # fingerprints as None, differs from the recorded value, and
            # releases a quarantine on nothing -- permanently, and with a
            # `credentials-replaced` reason that is false. An
            # identity-conflict quarantine released that way does not
            # re-arm: the next tick's `_freshen_target` returns "ok"
            # without consuming a grant, so nothing re-checks the identity
            # before the switch.
            creds, unreadable = self.switcher._read_account_credentials_ex(
                number, email_now
            )
            if unreadable:
                continue
            fingerprint = _refresh_fingerprint(creds) if creds else None
            if entry.get("fingerprintUnknown"):
                # THE DOCUMENTED RECOVERY, WHICH THE BIND WOULD SWALLOW.
                # `QuarantineEvent.human` tells the user to log in and run
                # `--add-account --slot N`, and that rewrites this stamp.
                # Without the check the bind takes the replacement as the
                # quarantine's OWN generation, every later compare matches,
                # and the slot stays barred with nothing said. Strictly
                # after, so an add in the same second as the quarantine --
                # a slot that conflicted the moment it was added -- is not
                # read as a recovery. Both stamps are fixed-width UTC ISO.
                added = roster.get(number, {}).get("added", "")
                at = entry.get("at", "")
                if added and at and added > at:
                    to_release.append(
                        (number, email_now, "credentials-replaced")
                    )
                    continue
                # The generation this quarantine binds to was never learned,
                # so a difference here is not evidence of a replacement.
                # Bind it now that the read worked and let the ordinary
                # compare decide from the next tick -- releasing instead is
                # how a slot barred for an identity conflict came back.
                to_bind.append((number, fingerprint))
                continue
            if fingerprint != entry.get("refreshTokenFingerprint"):
                to_release.append((number, email_now, "credentials-replaced"))
        if not to_release and not to_bind and not to_rekey:
            return state

        def drop(s: dict) -> None:
            q = s.get("quarantine")
            if isinstance(q, dict):
                # POP EVERY SOURCE BEFORE WRITING ANY TARGET. Two barred
                # slots that exchanged are each other's target, so writing
                # in step would overwrite the second bar with the first.
                # RELEASES FIRST. A slot whose own record has nowhere to
                # go is released, and the same slot is a legal carry TARGET
                # -- so popping after writing drops the bar that just
                # arrived, with no event naming the account it was about.
                for number, _, _ in to_release:
                    q.pop(number, None)
                carried: dict[str, dict] = {}
                for old_num, new_num in to_rekey:
                    row = q.pop(old_num, None)
                    if isinstance(row, dict):
                        carried[new_num] = row
                q.update(carried)
                for number, fp in to_bind:
                    row = q.get(number)
                    if isinstance(row, dict):
                        row["refreshTokenFingerprint"] = fp
                        row["fingerprintUnknown"] = False

        state = self._mutate_state(drop)
        for number, email, reason in to_release:
            self._emit(UnquarantineEvent(number=number, email=email, reason=reason))
        return state

    # -- freshening -----------------------------------------------------------

    def _freshen_target(self, number: str, email: str) -> str:
        """Ensure a candidate's stored token outlives Claude Code's 5-min
        refresh buffer before it gets activated.

        Returns ``"ok"``, ``"invalid_grant"`` (dead lineage — quarantine),
        ``"identity-conflict"`` (alive but authenticates as a different
        account — quarantine, do not activate), ``"transient"`` (network
        trouble — try again next tick), ``"skip-live-session"`` or
        ``"skip-live-login"`` (the live login already holds this slot's
        grant). Only ever touches the slot's *backup* store; the active
        credential belongs to Claude Code.
        """
        if self.switcher.account_kind_for(number) == "api_key":
            return "ok"  # API keys don't expire/refresh
        if self.switcher.live_session_pids_for(number, email):
            # A live `cswap run` session owns this account's token in its own
            # profile. Auto-activating it as the default login too would put
            # one rotating refresh token in two config dirs (the stale-copy
            # failure class) with nobody reading the warning — and its quota
            # is already being consumed by that session anyway. Manual
            # switch_to keeps its warn-and-proceed behavior; auto skips.
            return "skip-live-session"
        creds = self.switcher.read_account_credentials(number, email)
        if not creds:
            return "transient"
        data = oauth.extract_oauth_data(creds)
        if not data:
            return "invalid_grant"
        expires_at = data.get("expiresAt")
        now_ms = self.clock() * 1000
        near_expiry = (
            isinstance(expires_at, (int, float))
            and now_ms + FRESHEN_BUFFER_MS >= expires_at
        )
        if not near_expiry:
            # This proves only that the STORED token outlives the refresh
            # buffer, never that the account is a live target — that liveness
            # gap is closed at admission (the stale-usage exclusion above
            # `_tick_inner`'s freshen loop). For a HELD candidate, admission
            # trusts the READING through the hold (`UsageEntry.held`), not a
            # fresh fetch; the credential itself is still unproved by that,
            # which is what this freshen step checks.
            return "ok"
        # The consume gate serializes every backup-rt POST (the recovery
        # branch in `_fetch_active_usage` is a second call site, under the
        # same per-slot consume lock):
        # it re-reads under the slot lock (our snapshot may be superseded),
        # consults the session profile for a newer generation, and persists
        # via fingerprint CAS — so a freshen racing the collector (or a
        # sibling surface) can no longer double-consume one grant.
        outcome = self.switcher.consume_backup_grant(number, email, creds)
        if outcome.error is None and outcome.credentials:
            # The gate already persisted the successor (or adopted a racing
            # writer's newer lineage) under its own lock.
            if self._note_token_identity(number, outcome.token_account):
                # The slot's stored credential authenticates as a *different*
                # account — activating it would put the user on the wrong
                # account with every gauge reading normal. Not a viable
                # target; the caller quarantines it (released automatically
                # once the credential is replaced by a re-add).
                return "identity-conflict"
            return "ok"
        if outcome.error in ("invalid_grant", "no_refresh_token"):
            return "invalid_grant"
        if outcome.error == "live-login":
            # The live login already holds this slot's grant, so the gate
            # left it to Claude Code. Not network trouble and not a dead
            # token: pass over the candidate for this tick.
            return "skip-live-login"
        if outcome.error in _SYSTEMIC_STATUSES:
            # Deterministic conditions, not network trouble: every candidate
            # refuses identically and keeps refusing until something outside
            # this process changes — the shell for store-unmirrored (an
            # inherited CLAUDE_SECURESTORAGE_CONFIG_DIR), our OAuth client
            # registration for invalid_client. Reported distinctly so the tick
            # error names the real cause instead of "(network?)", which would
            # send the user to check a connection that is fine.
            return outcome.error
        return "transient"

    def _note_token_identity(
        self, number: str, token_account: dict | None
    ) -> bool:
        """Use the token endpoint's free identity to verify/backfill a slot.

        The refresh grant just ran against the slot's own stored credential,
        so ``token_account`` (when the server includes it) names who that
        credential really is. Returns True on a *conflict*: the credential
        authenticates under a different organization than the slot records
        (org compared first, whenever both sides record one), or as a
        different account uuid. An empty slot uuid (blank-uuid records from
        older versions, add-token placeholders) is backfilled — but only
        when no org conflict exists: a wrong-org credential is evidence the
        slot holds the wrong account, and backfilling *its* uuid would
        poison the slot's identity record (backfill never rewrites a
        non-empty uuid, so that corruption would be sticky).

        ``_parse_token_account`` already enforces a strict boundary, but this
        identity is opportunistic — re-check types here so malformed data can
        never break the freshen that carried it (the successor credential is
        already persisted by the time this runs).
        """
        if not isinstance(token_account, dict):
            return False
        ta_uuid = token_account.get("uuid")
        if not isinstance(ta_uuid, str) or not ta_uuid.strip():
            return False
        ta_uuid = ta_uuid.strip()
        slot_identity = self.switcher.account_identity(number)
        ta_org = token_account.get("organizationUuid")
        slot_org = slot_identity.get("organizationUuid") or ""
        if isinstance(ta_org, str) and ta_org and slot_org and ta_org != slot_org:
            return True
        if not slot_identity.get("uuid"):
            try:
                self.switcher.backfill_account_uuid(number, ta_uuid)
            except Exception as e:  # never let bookkeeping break a freshen
                _logger.debug("uuid backfill failed for account %s: %r", number, e)
            return False
        return slot_identity["uuid"] != ta_uuid

    # -- tick -----------------------------------------------------------------

    def _release_live(self) -> None:
        """Drop the LIVE lock, once. Idempotent by construction.

        `stop()` does NOT route through this — it detaches `_live_lock` before
        the wait on purpose, so a nested `stop()` (a second SIGTERM while the
        first is still waiting) hits the `is None` early return instead of
        entering the wait a second time.
        """
        lock, self._live_lock = self._live_lock, None
        if lock is not None:
            lock.release()

    def _retry_live_promotion(self) -> None:
        """Reclaim LIVE once the holder exits — a demotion is contention, not
        a preference, and `__init__` decides it once.

        `timeout=0`, so a still-held lock costs one failed flock per tick.
        """
        if not self.demoted_from_live or self._stop.is_set():
            return
        lock = FileLock(self.switcher.backup_dir / LIVE_LOCK_FILENAME, timeout=0)
        try:
            if not lock.acquire():
                # CONTENTION CLEARS A RECORDED ERRNO. The errno arm below
                # re-arms when the cause CHANGES; without the same here, a
                # run that started on an unwritable backup_dir and later lost
                # only to another engine kept reporting the filesystem fault
                # that no longer exists, for the life of the run.
                if self._live_lock_error is not None:
                    self._live_lock_error = None
                    self._demotion_announced = False
                return
        except (OSError, LockError) as exc:
            # `acquire()` creates the lock's directory and file, so an
            # unwritable backup_dir raises — and this runs BEFORE `tick()`'s
            # try, whose "never raises" is cli.py's 0/1/2/3 exit contract.
            # Staying demoted one more tick is the right answer here.
            #
            # Recorded, so a cause that CHANGES gets said once more rather
            # than being reported forever as whatever stopped the first
            # attempt.
            # `repr` carries the type AND the args, so it is the whole of the
            # two-part compare this replaced.
            if repr(self._live_lock_error) != repr(exc):
                self._live_lock_error = exc
                self._demotion_announced = False
            return
        # PUBLISH FIRST, THEN ASK, under `stop()`'s own lock. A re-check before
        # the assignment cannot close the window: a `stop()` landing between
        # them finds `_live_lock is None`, takes its idempotent early return,
        # and the assignment then hands a live cross-process flock to an engine
        # that will never tick again — and nothing else reclaims it. Asking
        # after the publish is total, because by then there is something to
        # find. The emit stays outside the block: `stop()` is reachable from
        # the consumer's callback.
        with self._stop_lock:
            self._live_lock = lock
            if self._stop.is_set():
                # A `stop()` ran and found nothing to release, so the release
                # is ours. The display flags below stay at their demoted
                # values, which is what a stopped engine must show.
                self._release_live()
                return
            self.dry_run = False
            self.demoted_from_live = False
            # THE FLAG, NOT THE ERRNO. `tick()` retries BEFORE it announces,
            # so leaving this False lets `_announce_demotion` run on the very
            # tick that promoted and emit the CONTENTION sentence right after
            # "now LIVE". Clearing `_live_lock_error` too was dead: both its
            # readers are unreachable once the two assignments above land.
            self._demotion_announced = True
        self._emit(
            ConfigWarningEvent(
                message="the LIVE holder released the lock — this engine is "
                        "now LIVE"
            )
        )

    def tick(self) -> TickOutcome:
        """Evaluate once: poll usage, maybe switch. Never raises."""
        # RETRY FIRST. `_announce_demotion` sets its flag on every path, so
        # announcing ahead of the retry makes the promotion's own clearing
        # unreachable and the tick that succeeds emits the stale cause
        # immediately followed by "now LIVE". Safe only because that clearing
        # also sets the flag: without it this order announces a demotion for
        # an engine that is now LIVE.
        self._retry_live_promotion()
        self._announce_demotion()
        # Brackets the WHOLE tick, not just the switch: every mutation below
        # belongs to the engine that started it, freshening included.
        # ID FIRST, THEN CLEAR. A signal handler runs inside the frame it
        # interrupts, so a SIGTERM between these two statements must not see
        # "a tick is running" with no thread id to compare against; the other
        # order leaves a stale id with the flag still set, which `stop()`
        # reads as "no tick running" — what it gets when none is.
        self._tick_thread_id = threading.get_ident()
        self._tick_in_flight.clear()
        try:
            outcome = self._tick_inner()
            self._persist_health_counters(self._health_account)
            return outcome
        except _EngineStopped:
            # THE one place a mid-tick stop becomes an outcome. Every
            # checkpoint raises rather than carrying its own copy of "emit
            # engine-stopped, return NO_ACTION" — copies drift, and the one
            # that was missing let a stop report exit 0 = SWITCHED.
            self._emit(NoSwitchEvent(reason="engine-stopped"))
            return TickOutcome.NO_ACTION
        except ClaudeSwitchError as e:
            self._emit(ErrorEvent(message=str(e), transient=True))
            return TickOutcome.ERROR
        except Exception as e:  # pragma: no cover - safety net
            self._emit(
                ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
            )
            return TickOutcome.ERROR
        finally:
            # And the mirror on the way out: SET first, so the window is again
            # "flag set, id stale" rather than "flag clear, id gone".
            self._tick_in_flight.set()
            self._tick_thread_id = None
            self._veto_note = ""

    def _resolve_thresholds(
        self, settings: AutoSwitchSettings | None = None,
        *, policies: Mapping[str, AccountPolicy] | None = None,
    ) -> ThresholdMap:
        """The effective threshold for every account, resolved once per tick.

        Resolution is ``policy(n).threshold if set else settings.threshold``.
        The result is passed DOWN as a parameter rather than looked up where
        it is needed: ``_rank_candidates`` is documented pure and runs twice
        per tick under the consume-first two-phase commit, so a store read
        inside it could decide phase 1 and phase 2 on different lines.

        The ``settings`` argument exists so a tick resolves against the same
        snapshot it gates with, even if ``apply_threshold()`` lands mid-tick.
        """
        effective = settings or self.settings
        if policies is None:
            policies = self.switcher.account_policies()
        return ThresholdMap(
            {
                num: policy.threshold
                for num, policy in policies.items()
                if policy.threshold is not None
            },
            effective.threshold,
        )

    def _min_effective_threshold(
        self, thresholds: ThresholdMap | None = None
    ) -> float:
        """The lowest effective threshold across switchable accounts.

        Used only for poll cadence (``set_poll_policy_inputs``), never for a
        switch decision — cadence is fleet-wide, so it has to be tight enough
        for whichever account crosses its own line first. With no overrides
        this is exactly ``settings.threshold``.

        ``thresholds`` lets a tick reuse the map it already resolved, so the
        cadence it pins and the lines it gates on come from one store read of
        one snapshot. Callers outside a tick (construction, ``apply_threshold``)
        omit it and resolve their own.
        """
        thresholds = thresholds if thresholds is not None else self._resolve_thresholds()
        values = [
            thresholds[num]
            for num in self.switcher.switchable_account_numbers()
        ]
        return min(values) if values else self.settings.threshold

    def _refresh_poll_policy_inputs(
        self, thresholds: ThresholdMap, weekly_cap: float | None = None
    ) -> None:
        """Re-pin poll cadence from this tick's threshold map.

        ``set_poll_policy_inputs`` used to be called in exactly two places,
        ``__init__`` and ``apply_threshold()``. Neither is on the path a
        *persisted* policy write takes: ``cswap threshold 1 50`` runs in a
        separate process from ``cswap auto``, so a running engine re-read the
        new line for its DECISION every tick (``_resolve_thresholds``) while
        its CADENCE stayed pinned to the minimum as it stood at boot.

        That defeats the reason the cadence is pinned to the fleet minimum at
        all. The minimum is chosen because ``poll_policy``'s urgent mode
        fires at ``new_pct >= threshold - 15``, so the fleet minimum can only
        make collection *earlier* — never lazier, and no crossing is missed.
        A stale 90 against a live 50 goes urgent at 75% instead of 35%, which
        is lazier in exactly the direction that reason rules out, on every
        tick until the process restarts.

        Called before ``_collect_scheduled_usage`` so the tick that discovers
        the change also plans on it. The pin itself is a bare attribute write
        (``ClaudeAccountSwitcher.set_poll_policy_inputs``); the only added
        per-tick cost is one ``switchable_account_numbers()`` read, which
        ``_tick_inner`` already performs for candidate construction.
        """
        lowest = self._min_effective_threshold(thresholds)
        self.switcher.set_poll_policy_inputs(
            lowest,
            _capped_weekly_line(weekly_cap, self.settings.weekly_threshold, lowest),
            self._models,
        )
        self.switcher.set_poll_weekly_cap(weekly_cap)

    def _load_health_counters(self, state: dict, current: str) -> None:
        """Seed the unreadable-active counters from the state file.

        They are persisted so a fresh engine per tick (``auto --once``) keeps
        counting toward failover instead of restarting at zero. Counters left
        by another account, or by a tick longer ago than twice the idle-hold cap,
        are dropped. Until the managed active account changes the in-memory values
        are authoritative, so dry-run (which never persists) and long gaps
        between loop ticks keep their progress.
        """
        ticks = state.get("unhealthyTicks")
        since = state.get("idleHoldSince")
        at = state.get("healthTickAt")
        fresh = (
            state.get("healthAccount") == current
            and isinstance(at, (int, float))
            and not isinstance(at, bool)
            and 0 <= self.clock() - at <= 2 * IDLE_HOLD_MAX_S
        )
        self._unhealthy_ticks = (
            ticks
            if fresh
            and isinstance(ticks, int)
            and not isinstance(ticks, bool)
            and ticks > 0
            else 0
        )
        self._idle_hold_since = (
            float(since)
            if fresh
            and isinstance(since, (int, float))
            and not isinstance(since, bool)
            else None
        )

    def _persist_health_counters(self, current: str | None) -> None:
        if self.dry_run:
            return
        ticks, since = self._unhealthy_ticks, self._idle_hold_since
        now = self.clock()

        def store(state: dict) -> None:
            if current is not None and (ticks or since is not None):
                state["unhealthyTicks"] = ticks
                state["idleHoldSince"] = since
                state["healthAccount"] = current
                state["healthTickAt"] = now
            else:
                for key in (
                    "unhealthyTicks", "idleHoldSince", "healthAccount",
                    "healthTickAt",
                ):
                    state.pop(key, None)

        stored = self._read_state()
        if not (ticks or since is not None) and "healthAccount" not in stored:
            return
        self._mutate_state(store)

    def _tick_inner(self) -> TickOutcome:
        self._sleep_until_ts = None
        self._blocked_wait_long = False
        self._idle_hold_slow = False
        if self._stop.is_set():
            # BEFORE the mutators, not among them. `stop()` releases the LIVE
            # lock synchronously and no caller joins the worker, so the
            # successor may already own LIVE while this tick runs on. Below
            # this line the tick releases quarantines, fetches live, POSTs
            # one-time refresh grants and writes usage rows and poll plans —
            # all for accounts it has handed over. A gate further down stops
            # the last of those and none of the earlier ones.
            raise _EngineStopped()
        settings = self.settings
        priority_mode = settings.strategy == "priority-consume-first"
        state = self._read_state()
        if not self.dry_run:
            # Dry-run must not write anything, so recovered quarantines are
            # only released (state mutation) on real ticks.
            state = self._release_recovered_quarantines(state)
        quarantined = set(
            state.get("quarantine", {})
            if isinstance(state.get("quarantine"), dict)
            else {}
        )

        current = self.switcher.current_account_number()
        # A tick with no managed active account keeps the current context;
        # a different account reseeds from the state file so its counts are
        # never inherited from the previous one.
        if current is not None and current != self._health_account:
            self._load_health_counters(state, current)
            self._health_account = current
        if current is None:
            self._emit(
                PollEvent(
                    active=None,
                    headroom={},
                    threshold=settings.threshold,
                    weekly_threshold=settings.weekly_threshold,
                )
            )
            if self.switcher.has_live_login():
                # Live login exists but cswap doesn't manage it: never act —
                # a switch would overwrite it without a backup.
                self._emit(
                    NoSwitchEvent(
                        reason="unmanaged-active-account",
                        detail="run 'cswap --add-account' to include it in rotation",
                    )
                )
            else:
                self._emit(
                    NoSwitchEvent(
                        reason="no-active-account",
                        detail="log in and run 'cswap --add-account' first",
                    )
                )
            return TickOutcome.NO_ACTION

        current_email = self.switcher.account_email(current)
        active_ref = _ref(current, current_email) if current_email else {
            "number": int(current),
            "email": "",
        }

        # NOT redundant with the gate inside `_collect_scheduled_usage`: that
        # one sits at the first NETWORK fetch, and the statement above it is a
        # `fetch=set()` read — no network, but not no WRITE. It reaches
        # `usage_store.clear_dead_token`, which nulls `claimId`, the field
        # `record()` fences on, so a stopped predecessor discards a
        # successor's in-flight fetch.
        if self._stop.is_set():
            raise _EngineStopped()

        # One resolution per tick, threaded down as a parameter from here on.
        # Every gate below reads `thresholds[...]`; the map is total, so an
        # account absent from it (never sequenced, just removed) reads the
        # global rather than raising mid-tick.
        policies = self.switcher.account_policies()
        thresholds = self._resolve_thresholds(settings, policies=policies)
        active_cap = policies.get(current, AccountPolicy()).weekly_cap
        # Cadence follows the same snapshot, and does so BEFORE collection is
        # planned below — see `_refresh_poll_policy_inputs`.
        self._refresh_poll_policy_inputs(thresholds, active_cap)
        # AN ACCOUNT'S OWN THRESHOLD (the `threshold` key, a used-%) REPLACES
        # THE STRATEGY'S BAR FOR THAT ACCOUNT ONLY, and only where a bar is
        # applied: leaving it while it is active (`departure_pct`,
        # `_active_wall`) and refusing to land on it while it is a candidate
        # (`cand_bar`, `_rank_dynamic_candidates`), because an account past
        # its own line would leave again next tick. Land bar and hold bar are
        # one number per account, so the anti-flap argument of
        # `_cooldown_yields_to_the_wall` holds per account. `_bars` is that
        # same map, read with `.get(num, bar)`: it holds the overrides only, so
        # an account without one falls to the strategy's bar (97 under
        # `dynamic`), where `thresholds[num]` would give the global. A VETO on
        # the landing side, not a preference: a peer at or over its own line
        # is dropped at candidate selection (`over_own_threshold`), so no
        # trigger, escape or regime lands on it, and a spent fleet leaves the
        # active where it is until a reset frees a slot. An account without an
        # override reads exactly as before. Poll cadence follows the fleet's
        # lowest line (`_refresh_poll_policy_inputs`).
        self._bars = thresholds
        self._active_wall = _wall_headroom(self._bars.get(current))
        last_active_at = state.get("lastActiveAt")
        last_active_at = last_active_at if isinstance(last_active_at, dict) else {}
        switchable = self.switcher.switchable_account_numbers()

        def _capped(
            num: str, usage: Mapping[str, dict | str | None]
        ) -> tuple[str, float] | None:
            """(window, pct) past the account's weekly cap in ``usage``, else
            None. A veto, applied to the active (must leave) and to the
            candidate set before any ranking or escape reads it."""
            return weekly_capped(
                policies.get(num, AccountPolicy()).weekly_cap, usage.get(num)
            )

        own_bars: Mapping[str, float] = self._bars

        def _over_own(num: str, usage: Mapping[str, dict | str | None]) -> bool:
            """A veto like `_capped`: a peer at or over its OWN threshold is
            never entered, by any trigger or regime."""
            return over_own_threshold(num, usage, settings, self._models, own_bars)

        def _after_refetch(peers: list[str], usage: Mapping[str, dict | str | None]) -> list[str]:
            """``peers`` still eligible on a fresh read: it can carry one past its
            weekly cap or its own line. Both vetoes apply, and the line's is named."""
            fresh = [n for n in peers if _capped(n, usage) is None]
            vetoed.extend(n for n in fresh if _over_own(n, usage))
            self._veto_note = _vetoed_clause(vetoed, own_bars)
            return [n for n in fresh if not _over_own(n, usage)]

        # -- candidate selection ------------------------------------------
        # One function of a reading of the store each, because the collector asks
        # them on its own first read (`departure_wall`): the line it holds a blind
        # active under must be the one the tick leaves it by.
        def _peers_on(usage):
            """(eligible, vetoed, candidates, oauth_candidates) on ``usage``."""
            eligible = [
                num
                for num in switchable
                if num != current and num not in quarantined and _capped(num, usage) is None
            ]
            vetoed = [num for num in eligible if _over_own(num, usage)]
            candidates = [num for num in eligible if num not in vetoed]
            oauth_candidates = [
                n for n in candidates if self.switcher.account_kind_for(n) != "api_key"
            ]
            return eligible, vetoed, candidates, oauth_candidates

        # The burn the walk reads: the saved record, until a live tick has added this
        # tick's readings. A dry run reads it as the "Next best" panel does.
        burn_record = state.get("burn")
        by_hand = _newest_switch(state) == (current, "manual")
        # The drain latch the walks add to; None while no pin keeps live conversations.
        taken_back = None
        if settings.strategy == "dynamic" and _pin_holds_conversations(self.switcher.backup_dir):
            taken_back = _drain_latch(state.get("drain"))

        def _walk_on(entries, usage, peers, now):
            """The primary's walk (`dynamic_expiring_walk`) over ``peers``."""
            return dynamic_expiring_walk(
                current, peers, usage, _headroom_by_account(usage, self._models),
                self._bars, policies, entries, last_active_at, settings, now,
                _burn_rate(burn_record, now), by_hand, taken_back,
            )

        def _plan_on(entries, usage, oauth_candidates, now):
            """(healthy_peers, walk, wall): the peers a healthy active's own moves
            may name (`_healthy_peers`: a rotation, an expiring window or the
            walled escape does not return to the account left under `active-stale`
            until it is read; at the wall `_dynamic_rank` and the at-limit escape
            rule), the primary's walk over them, and the wall the active leaves at.
            The primary (`_expiring_walk`) is spent to `PRIMARY_WALL_PCT` and the
            wall is that while it is the active, a draining one included, so the
            classification below leaves it at a 99% reading. `_bars` stays the
            owner's thresholds (it also feeds the poll cadence)."""
            healthy_peers = _healthy_peers(settings, state, entries, current, oauth_candidates)
            walk: _WalkRows = []
            if settings.strategy == "dynamic":
                walk = _walk_on(entries, usage, healthy_peers, now)
            wall = _departure_wall(current, [n for n, _, _ in walk], self._bars)
            return healthy_peers, walk, wall

        entries, usage, headroom = self._collect_scheduled_usage(
            current,
            quarantined,
            threshold=thresholds[current],
            # `dynamic` leaves on raw headroom against the own bar, every
            # window alike (`_classify_dynamic_trigger`): a weekly line would
            # put the escalation band above a switch the trigger already makes.
            weekly_threshold=_capped_weekly_line(
                active_cap,
                None if settings.strategy == "dynamic" else settings.weekly_threshold,
                thresholds[current],
            ),
            weekly_cap=active_cap,
            departure_wall=lambda entries, usage, now: _plan_on(
                entries, usage, _peers_on(usage)[3], now
            )[2],
        )
        eligible, vetoed, candidates, oauth_candidates = _peers_on(usage)
        self._veto_note = _vetoed_clause(vetoed, thresholds)
        # Read for the walk, which only `dynamic` runs: a tick of another strategy
        # reads the clock where it always did (a test pins that order).
        now = self.clock() if settings.strategy == "dynamic" else None
        if now is not None and not self.dry_run:
            burn_record = self._track_burn(burn_record, usage, entries, now)
        healthy_peers, walk, self._active_wall = _plan_on(
            entries, usage, oauth_candidates, now
        )
        expiring = [n for n, _, _ in walk]
        if not self.dry_run:
            # The walk over every peer has latched all that a later one could.
            self._store_drain(state.get("drain"), taken_back, now)
        bar = proactive_switch_bar_pct(settings.strategy, settings.threshold)
        unavailable = self._unavailable_peers(usage)
        self._emit(
            PollEvent(
                active=active_ref,
                headroom=headroom,
                threshold=thresholds[current],
                switch_bar=self._bars.get(
                    current,
                    100.0 - self._active_wall if settings.strategy == "dynamic" else bar,
                ),
                landing_bars={num: self._bars.get(num, bar) for num in headroom},
                strategy=settings.strategy,
                weekly_threshold=settings.weekly_threshold,
                excluded={
                    num: unavailable.get(num)
                    or f"weekly cap {pct_label(policies[num].weekly_cap)}%"
                    for num in headroom
                    if num in unavailable or _capped(num, usage) is not None
                },
                fetch_errors={
                    num: entry.last_error
                    for num, entry in entries.items()
                    if usage.get(num) is None and entry.last_error
                },
                windows={
                    num: pcts
                    for num, value in usage.items()
                    if (pcts := _window_pcts(
                        value if isinstance(value, dict) else None, self._models
                    ))
                },
                spend={
                    num: value["spend"]
                    for num, value in usage.items()
                    if isinstance(value, dict) and isinstance(value.get("spend"), dict)
                },
            )
        )

        if not self._model_check_done:
            self._check_model_names(quarantined, usage)

        # `include_api_key_accounts` decides whether an API-key account may be a
        # switch TARGET. It must not decide whether the engine may LEAVE one:
        # this gate returns before the disabled branch below, so a disabled
        # API-key active was stranded exactly as the OAuth one was — while
        # `cswap disable` had just promised the user it would be moved off.
        if (
            self.switcher.account_kind_for(current) == "api_key"
            and not settings.include_api_key_accounts
            and not self.switcher.is_account_disabled(current)
        ):
            self._emit(
                NoSwitchEvent(
                    reason="active-api-key",
                    detail="API-key accounts have no quota to watch",
                )
            )
            return TickOutcome.NO_ACTION

        active_capped = _capped(current, usage)
        active_headroom = headroom.get(current)
        active_binding: BindingWindow | None = None
        # THE ACTUAL (never-widened) MODEL-GATED READING, kept alongside the
        # widened one below for the dynamic-healthy arm's own walled-escape
        # gate: the widen can call an active "healthy" on its 5h/7d while
        # it is genuinely at 100% on the model this host runs — correct for
        # trigger classification (a real non-model candidate must not be
        # abandoned for a false blackout), wrong for "is there really
        # nothing wrong with sitting here", which is what the escape needs.
        raw_active_headroom = active_headroom
        # THE MODEL BASIS, RE-PICKED EACH TICK (dynamic only). `headroom` is
        # always model-gated (folds `self._models` in), so a pinned model's
        # own window can read the ACTIVE as blocked while its 5h/7d have
        # real room — the mirror image of "a model window is not a
        # blackout" for candidates, applied to the account we are sitting
        # on. Without this, dynamic departs an account whose 5h/7d have
        # room for everything except that one model, even though nothing
        # forces it to leave: the model wall only bites the work that uses
        # that model, and the landing rule already re-admits that account as
        # a target once here. `best`/`consume-first` are unaffected — this
        # only widens `active_headroom`, never narrows it, and only runs
        # under `strategy == "dynamic"`. The consume-first phase-2 refetch
        # below re-derives `active_headroom` from a fresh `headroom` too —
        # calling the same helper there is what keeps them on one axis.
        active_headroom = _dynamic_active_headroom(
            settings, self._models, usage, current, active_headroom, thresholds
        )
        # Whether the active is at its wall, for a healthy tick's own moves and for
        # a blind active alike. One the user switched to is read widened: where the
        # model window binds everywhere it is no wall, and the hand switch stands.
        walled = _about_to_wall(
            active_headroom if by_hand else raw_active_headroom, self._active_wall
        )
        # The danger band: two margins of the bar, on the SAME widened reading
        # the trigger is classified from. `dynamic` only, so `best` and
        # `consume-first` keep their sleep byte for byte.
        #
        # RECOMPUTED HERE AND DELIBERATELY NOT CLEARED with the other
        # per-tick flags above: every path that leaves this method earlier
        # (an unreadable store, a raised collector, an API-key active)
        # would otherwise report "not in band" for an active the LAST tick
        # measured in it, and the engine would sleep the full interval for
        # exactly the tick whose reading failed. A carried-over True costs
        # one extra wake, served from the store inside SERVE_TTL_S; a
        # carried-over False costs the observation this rule exists for.
        self._danger_band = (
            settings.strategy == "dynamic"
            and active_headroom is not None
            and active_headroom <= 2 * SPENT_HEADROOM_PCT
        )
        # Each window against its OWN line, the closest one decides (see
        # lines.py); the account's own bar stands in for the 5h line (and
        # for the weekly windows while no weekly line is set).
        departure_pct = self._bars.get(current, settings.threshold)
        below = False
        if active_headroom is not None:
            active_binding = self._binding(
                usage.get(current), settings, threshold=departure_pct
            )
            if settings.strategy == "dynamic":
                # `dynamic` leaves at its wall, not at its line: a blind
                # active short of the wall is still unmeasured.
                below = not walled
            elif active_binding is not None:
                below = not active_binding.over
            else:
                below = (100.0 - active_headroom) < departure_pct
        active_entry = entries.get(current)
        # A DISABLED ACTIVE IS NOT A LANDING SPOT. `disable` withdraws a slot
        # from automatic selection and `switchable_account_numbers()` honours
        # that for CANDIDATES, but nothing applied it to the slot the engine is
        # sitting ON, so auto parked there indefinitely — billing a metered
        # account the user had asked it to leave alone.
        #
        # Decided BEFORE headroom, because neither branch below can reach it: a
        # readable low row parks on `below-threshold`, and an unreadable one
        # spends `unhealthy_ticks`, which is a gate for TRANSIENT failure.
        # `disabled` is read from our own sequence.json, so no retry can change
        # it.
        #
        # Its own trigger name rather than "at-limit": every gate on the
        # switching path keys on `trigger in ("proactive", "consume-first")`,
        # so a new value falls to the at-limit/failover side — no cooldown, no
        # no-return bar, no hysteresis — which is what "leave now" needs.
        # Reusing "at-limit" would also lie in `state["leftTrigger"]`.
        if self.switcher.is_account_disabled(current):
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            if active_headroom is not None:
                self._network_outage_logged = False
            trigger = "disabled-active"
        elif active_capped is not None:
            # A CAP IS NOT A LINE: no strategy, cooldown, hysteresis or
            # no-return bar relaxes it, and "every peer is walled" is no
            # reason to stay. Its own trigger name for the same reason as
            # `disabled-active` (`leftTrigger` must not lie); outside the
            # cooldown and freshness sets, so it leaves now.
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            if active_headroom is not None:
                self._network_outage_logged = False
            trigger = "weekly-capped"
        elif (active_headroom is None or below) and _active_reading_blind(
            active_entry, self.clock()
        ):
            # A reading at or over its line never comes here: a crossing the
            # store still trusts is acted on below, at once.
            self._idle_hold_since = None
            self._unhealthy_ticks += 1
            if self._unhealthy_ticks < settings.unhealthy_ticks:
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-stale",
                        detail=(
                            f"{_blind_detail(active_binding, active_entry)}; "
                            f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} "
                            "before moving to an account with a recent reading"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
            trigger = "active-stale"
        elif active_headroom is not None:
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            self._network_outage_logged = False
            if settings.strategy == "dynamic":
                trigger = _classify_dynamic_trigger(active_headroom, self._active_wall)
            elif below:
                if settings.strategy not in CONSUME_FIRST_STRATEGIES and not priority_mode:
                    self._emit(
                        NoSwitchEvent(
                            reason="below-threshold",
                            # Both sides through pct_label: .0f utilization could
                            # display an impossible "100% < 99.9%".
                            detail=_below_line_detail(
                                active_binding, active_headroom, departure_pct
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # consume-first: below the threshold we still proactively move to
                # whichever account's weekly window resets soonest, to burn the
                # most-perishable quota first. Candidate selection decides whether
                # a sooner-resetting account with room actually exists.
                trigger = "priority" if priority_mode else settings.strategy
            else:
                # Exhaustion is physical: at-limit reads the raw headroom.
                trigger = "at-limit" if active_headroom <= 0 else "proactive"
        else:
            if usage.get(current) == USAGE_TOKEN_EXPIRED:
                # Expired and the refresh could not complete this pass (lock
                # contention, unattributable lineage, failed persist, or the
                # row's failure backoff gating the fetch). The locked-refresh
                # path retries on later passes — no quota burn, nothing to
                # switch for yet; crawl slowly instead of burning failover
                # ticks (Finding 2 of the usage-lapse investigation).
                now = self.clock()
                if self._idle_hold_since is None:
                    self._idle_hold_since = now
                # The grace is anchored to the last network failure's
                # backoff_until: a failure record alone writes it (a deferred
                # pass leaves it), so repeated failures push the anchor and
                # deferred passes cannot stretch the window.
                if (
                    active_entry is not None
                    and active_entry.last_error == "network"
                    and active_entry.backoff_until is not None
                ):
                    self._idle_hold_since = max(
                        self._idle_hold_since,
                        min(now, active_entry.backoff_until),
                    )
                    network = now - self._idle_hold_since <= IDLE_HOLD_MAX_S
                else:
                    network = False
                if network and not self._network_outage_logged:
                    self._network_outage_logged = True
                    _logger.info(
                        "Active token expired and the refresh could not "
                        "reach the network; holding until it returns"
                    )
                elif not network:
                    self._network_outage_logged = False
                if now - self._idle_hold_since <= IDLE_HOLD_MAX_S:
                    self._unhealthy_ticks = 0
                    self._idle_hold_slow = True
                    self._emit(
                        NoSwitchEvent(
                            reason="active-idle",
                            detail=(
                                "token expired and the refresh cannot reach "
                                "the network; resumes when it returns"
                                if network
                                else "token expired while Claude Code is "
                                "idle; resumes on next use"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # Held far longer than any idle nap should need — likely a
                # dead refresh token with an *active* user. Fall through to
                # normal unhealthy counting so failover can still happen.
                _logger.warning(
                    "Active token expired and owned for over %.0f minutes; "
                    "resuming unhealthy counting (dead refresh token?)",
                    IDLE_HOLD_MAX_S / 60,
                )
            else:
                self._idle_hold_since = None
            self._unhealthy_ticks += 1
            if self._unhealthy_ticks < settings.unhealthy_ticks:
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-unknown",
                        detail=(
                            f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} "
                            "before failover"
                        ),
                    )
                )
                return TickOutcome.NO_ACTION
            trigger = "failover"
            # A failover has not read the active, so it holds rather than land
            # over a line, a peer's strategy bar (97 under `dynamic`) included. A peer
            # spent on 5h/7d is left to the ranking's "at its limit" refusal, so an
            # exhausted fleet is still reported as one (read unmodeled: `dynamic`'s
            # model retry ranks on that axis). The veto reads both axes: a header probe
            # with no window for the model is unknown on `self._models`, not on `()`.
            own_bars = {n: self._bars.get(n, bar) for n in eligible}
            spent = {
                n for n, h in _headroom_by_account(usage, ()).items()
                if h is not None and h <= 0
            }
            vetoed = [
                n for n in eligible if n not in spent and (
                    _over_own(n, usage) or over_own_threshold(n, usage, settings, (), own_bars)
                )
            ]
            self._veto_note = _vetoed_clause(vetoed, own_bars)
            candidates = [num for num in eligible if num not in vetoed]
            oauth_candidates = [
                n for n in candidates if self.switcher.account_kind_for(n) != "api_key"
            ]

        if (
            trigger in _COOLDOWN_GATED_TRIGGERS
            and not _cooldown_yields_to_the_wall(
                settings.strategy, active_headroom, self._active_wall
            )
            and self._in_cooldown(state)
        ):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        # Priority's strict landing would hold a capped active in place.
        priority_mode = priority_mode and trigger != "weekly-capped"

        # The no-return bar itself lives in `_rank` below: it is a statement
        # about the CHOICE, so it belongs where the choice is made rather than
        # in this census of what exists. See `_no_return_account` for the
        # incident, the scoping, and the release.
        api_key_candidates = (
            [n for n in candidates if self.switcher.account_kind_for(n) == "api_key"]
            if settings.include_api_key_accounts
            else []
        )
        if trigger == "active-stale" and not oauth_candidates:
            # No OAuth peer to measure: staying, as "nothing to do", whether
            # or not the store still serves the last reading, so the outcome
            # does not change when that reading's window resets. An API-key
            # account is the last resort for an account that must be left,
            # which this is not.
            return self._stay_blind(active_binding, active_entry)

        # `dynamic`'s OWN admission+ranking for its `proactive` and healthy-
        # active triggers, resolved BEFORE `_rank_candidates_pass` ever
        # runs for either. NEVER that function: its landing-healthy gate is
        # hysteresis-MARGIN based (`h - active_headroom >= hysteresis_pct`),
        # which a WARM candidate with less headroom than a cold one can
        # never clear against an `about_to_wall` active (measured: "warm
        # ranks first despite less headroom" is unreachable
        # through it). The cold floor is an ABSOLUTE bar, not a margin, so
        # it replaces that gate rather than layering onto it. `at-limit`/
        # `failover` keep the unchanged function entirely (their own
        # trigger literals never reach this block). NOT true once
        # `model_window_dropped` fires below: on that path the
        # floor becomes `_blackout_retry_admission_bar`'s RELATIVE margin
        # over what the active already reads on the unmodeled axis,
        # precisely because the question there is a genuine rescue against
        # a dead active, not an ordinary departure from a healthy one.
        # Deliberately no `cold_floor` at this call site (below),
        # unlike the dynamic-healthy arm's own cold bucket: the
        # `proactive` trigger is only reachable at a widened active headroom
        # in `(0, SPENT_HEADROOM_PCT]`, where staying put is not an
        # alternative — there is nothing to price a real cold-switch cost
        # against, and a literal `cold_switch_cost_pct` floor here refuses
        # the owner's own pinned rescue
        # (`test_the_owners_specimen_switches_to_3`, #3 at unmodeled 12
        # against an active at 3: `max(3 + 3, 20) = 20` would hold it
        # forever). A next author "restoring" it here breaks that test.
        #
        # `_no_return_account` applies here exactly as `_rank`'s own
        # closure applies it: rank with the account just left barred, and
        # retry once WITHOUT the bar only when that empties the list AND
        # `_left_account_recovered` says the barred account is a genuinely
        # different proposition than when we left it — never on emptiness
        # alone (n=2 always empties the barred list). `"proactive"` is the
        # one literal `_no_return_account` itself recognizes, and this
        # helper (`_dynamic_rank`) is used only by the `proactive` arm
        # below — the `dynamic-healthy` arm does NOT call it (see that
        # arm's own comment: the bar would permanently block a deliberate,
        # healthy alternation between two unchanged accounts).
        # What a cold landing eats and the bare floor a warm one must clear
        # (the same figure), per account: 5h points where a 5h window exists,
        # 7d points where not, scaled by the account's plan.
        def _cold_cost(n: str) -> float:
            return cold_landing_cost(n, usage, entries, settings)

        def _dynamic_rank(cands, hroom, at_now, active_h, dropped=False):
            recovered = self._left_account_recovered(
                state, usage, hroom, active_h, settings, at_now, current,
                thresholds=thresholds, entries=entries,
            )
            no_return = self._no_return_account(
                "proactive", state, hroom, active_h, recovered, settings, current,
                thresholds=thresholds, usage=usage,
            )

            def rank(pool):
                return dynamic_candidate_order(
                    pool, hroom, usage, entries, self._bars, last_active_at,
                    settings, at_now, current=current,
                    expiring=expiring, model_window_dropped=dropped,
                )[0]

            ordered = rank([n for n in cands if n != no_return])
            # A bar on an account that is no candidate this tick bars nothing.
            bar_active = no_return in cands
            if no_return is not None and not ordered and recovered:
                ordered = rank(cands)
                bar_active = False
            return ordered, bar_active

        # A healthy active's switch to the primary is logged `expiring-window`, or
        # `drain` where only the drain calls for it (`_DrainTo`), while every gate
        # downstream keeps reading `alternation`.
        logged_trigger: str | None = None

        # A healthy active that is not the primary yields to it. A `walled` one leaves
        # by the walled escape below, which prices the landing and breaks ties by
        # warmth; a hand-chosen one is not walled by a model window full everywhere.
        healthy = trigger == "dynamic-healthy"
        ahead = _expiring_ahead(expiring, current, walled) if healthy else []
        # The active is itself the primary: it is spent to its wall.
        spend_first = healthy and bool(expiring) and not walled and not ahead

        dynamic_ordered: list[str] | None = None
        dynamic_any_known = True
        if settings.strategy == "dynamic" and trigger == "proactive":
            now = self.clock()
            dynamic_ordered, bar_active = _dynamic_rank(
                oauth_candidates, headroom, now, active_headroom,
            )
            floor_headroom = headroom
            model_window_dropped = False
            if (
                not dynamic_ordered
                and self._models
                and _model_window_binds_everywhere(
                    usage, self._models, settings.threshold,
                    settings.weekly_threshold, thresholds,
                )
            ):
                # A MODEL WINDOW IS NOT A BLACKOUT — ONLY where it
                # binds everywhere (`_model_window_binds_everywhere`, the
                # one predicate `_rank_candidates`'s own model retry also
                # consumes): every candidate blocked only by the model set
                # folds to headroom 0 above and is dropped before ever
                # being ranked, but only a fleet-wide model wall (the
                # active included) makes dropping the model set the right
                # call — retry once on the unmodeled (5h/7d only) axis.
                unmodeled = _headroom_by_account(usage, ())
                dynamic_ordered, bar_active = _dynamic_rank(
                    oauth_candidates, unmodeled, now, unmodeled.get(current),
                    dropped=True,
                )
                floor_headroom = unmodeled
                model_window_dropped = True
            # On
            # THIS arm the `cold_switch_cost_pct` floor is a PREFERENCE,
            # never a veto: never walling beats keeping a warm cache, so the
            # floor only orders candidates. It is unrelated to the
            # land-bar/hold-bar rule. The active is
            # already walled (headroom in `(0, SPENT_HEADROOM_PCT]`) --
            # staying put is not an alternative here (see the comment
            # above `_dynamic_rank`). A flat `>=` filter would drop
            # every below-floor candidate outright, so a genuinely spent
            # active with none clearing the floor would sit refused
            # (`below-floor`) tick after tick and only move once it hit
            # 100% (`at-limit`) -- onto the very candidate the floor had
            # just refused. Taking `cold_ordered` unpartitioned
            # instead over-corrects: a below-floor
            # candidate that merely resets sooner then outranks a
            # floor-clearing one, landing on the worse account. A STABLE
            # PARTITION keeps `cold_ordered`'s own order within each half
            # but always tries every floor-clearing candidate first
            # (`dynamic_candidate_order`).
            if model_window_dropped:
                cold_floor = _blackout_retry_admission_bar(floor_headroom, current)
                cold_ordered = [
                    n for n in dynamic_ordered
                    if not _is_warm(n, last_active_at, now, settings.cache_ttl_seconds)
                ]
                dynamic_ordered = [
                    n for n in dynamic_ordered
                    if n not in cold_ordered or floor_headroom.get(n, 0.0) > cold_floor
                ]
                if cold_ordered and not dynamic_ordered:
                    self._emit(
                        NoSwitchEvent(
                            reason="below-floor",
                            detail=(
                                f"{len(cold_ordered)} cold candidate(s) below "
                                f"the {pct_label(cold_floor)}% floor"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
            if not dynamic_ordered and bar_active:
                # The no-return bar is holding this, not a
                # genuinely viable-free fleet -- a deliberate hold pending
                # recovery.
                self._emit(
                    NoSwitchEvent(
                        reason="no-viable-target",
                        detail="the only candidate is barred pending recovery",
                    )
                )
                return TickOutcome.NO_ACTION
            if not dynamic_ordered:
                # Nothing cleared even the warm floor, and no bar is
                # holding it -- fall through to the shared exhausted-fleet
                # handling below (BLOCKED, the sleep, the api-key last
                # resort) exactly as best/consume-first do, instead of
                # returning early.
                dynamic_any_known = any(
                    floor_headroom.get(n) is not None for n in oauth_candidates
                )
        elif ahead:
            if self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION
            trigger = "alternation"
            logged_trigger = "expiring-window"
            # A primary that cannot be entered must not hide the next one: walk
            # again without those listed, until it names the active or nobody.
            dynamic_ordered = []
            while ahead:
                dynamic_ordered += ahead
                peers = [n for n in healthy_peers if n not in dynamic_ordered]
                ahead = _expiring_ahead(
                    [n for n, _, _ in _walk_on(entries, usage, peers, now)],
                    current, walled,
                )
        elif by_hand and healthy and not walled:
            # The user chose this account: no step, dwell or sooner reset moves it.
            detail = (
                f"active account is healthy ({pct_label(active_headroom)}% headroom, "
                "not about to wall); you switched here by hand"
            )
            if walk:
                detail += "; " + _plan_note(
                    _burn_rate(burn_record, now), walk, now, self._bars
                )
            self._emit(NoSwitchEvent(reason="below-threshold", detail=detail))
            return TickOutcome.NO_ACTION
        elif settings.strategy == "dynamic" and trigger == "dynamic-healthy":
            now = self.clock()
            # NOT `_dynamic_rank`: the no-return bar would permanently
            # block the deliberate, healthy alternation between two
            # unchanged accounts (never "recovered").
            warm_ordered, cold_ordered = _rank_dynamic_candidates(
                healthy_peers, headroom, usage, now, last_active_at,
                settings.cache_ttl_seconds, bars=self._bars,
            )
            floor_headroom = headroom
            model_window_dropped = False
            if (
                not warm_ordered
                and not cold_ordered
                and self._models
                and _model_window_binds_everywhere(
                    usage, self._models, settings.threshold,
                    settings.weekly_threshold, thresholds,
                )
            ):
                # A MODEL WINDOW IS NOT A BLACKOUT, same retry as the
                # `proactive` arm above: `_dynamic_active_headroom` widens a
                # fleet-wide-walled active's own headroom to its unmodeled
                # value, which reads HEALTHY here rather than `at-limit` —
                # so this arm, not `_rank_candidates`'s own retry, is what
                # ranks the candidates, and it must drop the model set the
                # same way once every candidate folds to headroom 0 on it.
                unmodeled = _headroom_by_account(usage, ())
                warm_ordered, cold_ordered = _rank_dynamic_candidates(
                    healthy_peers, unmodeled, usage, now, last_active_at,
                    settings.cache_ttl_seconds, bars=self._bars,
                )
                floor_headroom = unmodeled
                model_window_dropped = True
            # With `alternation_chunk_pct` > 0 (the default) the percent
            # step below decides WHEN and over WHICH list (warm and cold in
            # one, no perishing waiver); everything here describes the
            # time-only arm (`alternationChunkPct` 0).
            #
            # Alternation: a warm partner past the floor, once we've sat
            # on the active for a full chunk. The floor
            # (`_clears_the_landing_floor`, per-tier, below) is the ONLY
            # ordinary admission bar -- no comparison against
            # `active_headroom` at all (a 10-point headroom-gap ceiling here
            # would refuse a `77 vs 28` gap on every tick, so a
            # rotation between a healthy active and a heavily-spent
            # warm partner would never
            # fire). It would be
            # unsatisfiable for exactly the shape it would price: a
            # partner warmed by departing the active at ITS OWN wall
            # (`proactive`, `_about_to_wall`) is necessarily a
            # heavily-spent one, and the ceiling would refuse that same
            # partner the moment it cooled toward a healthy active -- a
            # near-equal pair born from an ordinary alternation swap
            # (never a wall departure) is never the problem
            # (`test_alternation_still_fires_for_a_near_equal_warm_
            # partner` clears such a ceiling fine). Safe with no ceiling:
            # headroom is not consumed by switching, so a wide gap gives
            # back nothing real, and the dwell chunk alone bounds the
            # cadence (one switch per `alternation_chunk_seconds`) -- an
            # idle pair (the owner's own shape, nothing spending) just
            # keeps trading the active back and forth, which IS the
            # cache-warm rotation asked for; a partner that DOES burn
            # below the floor during its own chunk simply stops being
            # admissible next tick, so a genuinely spending pair still
            # settles rather than ping-ponging. Warm ranks ahead of cold
            # so the rotation stays a two-account pair either way. One
            # list, shared with `dynamic_ordered` below, so the fallback
            # past an untrustworthy top pick lands under the same bar.
            #
            # The floor prices a switch against headroom that will
            # still be there later -- false for a candidate whose 7-day
            # window resets BEFORE the active's, since its remaining room
            # expires unspent regardless. That is false for THAT WINDOW
            # ONLY. A perishing candidate is waived on its 7-day headroom
            # and no other: its 5h and pinned-model-window headroom (every
            # window but the 7d, read on the axis `floor_headroom` is on)
            # must still clear the same per-tier floor below (measured
            # in a live run: a warm 5h 86 / 7d 61 candidate, headroom 14 and
            # 5h-bound, was admitted because its 7d reset sooner -- the 5h
            # window does not perish). It may still come from
            # `cold_ordered`, and still had to clear `SPENT_HEADROOM_PCT`
            # to reach either list at all.
            #
            # The list is `warm_ordered + cold_ordered`, warm first, so
            # a lapsed rotation (no partner has switched inside the TTL,
            # `warm_ordered` empty) restarts on a cold one rather than
            # holding forever -- `_is_warm` still decides which tier a
            # candidate sorts into, not whether it is reachable at
            # all. The floor is a per-tier reading of the same `cold_
            # switch_cost_pct` (below). A live rotation is unchanged
            # because `next(iter(...))` still finds its warm partner first
            # in the concatenation.
            #
            # A cold landing is not free the way a warm one is: `cold_
            # switch_cost_pct` IS the measured re-write cost (settings.py's
            # own docstring, "~19 5h-points"), so a cold candidate admitted
            # at the bare floor arrives with only a sliver left -- a real
            # regression out of a voluntary, unforced move with no wall to
            # escape. The cold half must still read healthy AFTER paying
            # the cost, STRICTLY past `SPENT_HEADROOM_PCT` -- `>=` at
            # exactly `cold_switch_cost_pct + SPENT_HEADROOM_PCT` would
            # admit a candidate landing at precisely the headroom
            # `_about_to_wall` itself calls walled.
            # Warm pays no re-write cost, so its floor stays the bare,
            # unchanged `>=`.
            cold_set = set(cold_ordered)
            axis_models = () if model_window_dropped else self._models

            def _clears_the_landing_floor(n):
                return _clears_landing_floor(
                    n, floor_headroom=floor_headroom, usage=usage, current=current,
                    models=axis_models, cold=cold_set, cold_cost=_cold_cost, now=now,
                )
            rotation = _rotation_order(
                warm_ordered, cold_ordered, floor_headroom, usage, settings, now
            )
            alternation_admissible = [n for n in rotation if _clears_the_landing_floor(n)]
            since = last_active_at.get(current)
            rotation_due = since is not None and now - since >= settings.alternation_chunk_seconds
            if settings.alternation_chunk_pct > 0:
                # The step replaces the dwell timer (and, with it, the
                # warm-before-cold split and the perishing waiver below).
                alternation_admissible, rotation_due = self._step_alternation(
                    state=state, usage=usage, current=current, since=since, now=now,
                    settings=settings, warm_ordered=warm_ordered,
                    cold_ordered=cold_ordered, ranked=rotation,
                    floor_headroom=floor_headroom,
                    active_headroom=active_headroom, cold_cost=_cold_cost,
                )
            # Neither the step nor the dwell moves the primary.
            if spend_first:
                alternation_admissible = []
            partner = next(iter(alternation_admissible), None)
            # BOUNDED WALLED-ESCAPE: `raw_active_headroom` is the
            # NEVER-widened model-gated reading — the widen above can call
            # this active "healthy" (dynamic-healthy, not at-limit) purely
            # because its 5h/7d have room, even while it sits at 100% on the
            # model this host actually runs. Correct for trigger
            # classification; wrong for "is it fine to keep sitting here",
            # which is what decides whether to hold for warmth or escape.
            # Fires whenever the active is genuinely at its own wall —
            # `partner`'s existence is no VETO on this escape gate
            # (with such a veto, a warm
            # partner clearing the ordinary `cold_switch_cost_pct` bar holds
            # a genuinely-walled-right-now active for a full `alternation_
            # chunk_seconds` before taking the very candidate this escape
            # picks immediately). It is still a hard gate on
            # the ordinary dwell/alternation branch below (`elif partner is
            # None or ...`) -- an admissible warm partner not yet dwelt on
            # still holds there; only THIS escape, urgent by definition,
            # bypasses it. Lands on whichever admissible candidate (real
            # headroom, no fixed percentage line) recovers soonest, cold or
            # warm alike.
            # Selected by `_walled_escape_candidates`, the panel's own call: on the
            # retry's unmodeled axis only an active stranded there takes a peer.
            escapees: list[str] = []
            if walled:
                escapees = _escape_order(
                    _walled_escape_candidates(
                        warm_ordered, cold_ordered, floor_headroom, current, _cold_cost,
                        dropped=model_window_dropped,
                    ),
                    usage, self._models, thresholds, settings, last_active_at, now,
                )
            if escapees:
                if self._in_cooldown(state):
                    self._emit(NoSwitchEvent(reason="cooldown"))
                    return TickOutcome.NO_ACTION
                trigger = "alternation"
                # The full ranked list, not just its head — a top
                # escapee whose credential turns out to be struck/backed-
                # off must not strand the tick when a lower-ranked one is
                # admissible (the `proactive` arm's own `dynamic_ordered`
                # is already `warm_ordered + [floor-clearing cold]` for the
                # same reason).
                dynamic_ordered = escapees
            elif not alternation_admissible or not rotation_due:
                # One label per story: a warm partner not yet
                # dwelt on, or a cold one below the floor.
                # `partner is not None` (a perishing candidate, or
                # a cold one the floor alone already admits) reads
                # the same as a warm partner here -- held by dwell, not by
                # the floor -- or `below-floor` would blame a bar that
                # already admitted it. Nothing can clear
                # `_clears_the_landing_floor` while `partner is None`
                # (no giveback ceiling lets a floor-clearing
                # candidate fall through here as `cold`),
                # so `below-floor` alone covers every cold candidate left
                # in this branch.
                #
                # In step mode a tick the step does not yet call for
                # returns no partner at all, so the chain above would blame the
                # floor for what the step holds: `below-threshold`, the
                # watcher's quiet label for a hold by design.
                step_holds = (
                    settings.alternation_chunk_pct > 0 and not rotation_due
                    and not spend_first
                )
                if spend_first or warm_ordered or partner is not None or step_holds:
                    reason = "below-threshold"
                elif cold_ordered:
                    reason = "below-floor"
                else:
                    reason = "below-threshold"
                # The active is healthy (not about to wall) here on
                # EITHER side of `settings.threshold` -- no `< threshold`
                # comparison, which can print a false "95% < 90%".
                healthy = (
                    f"active account is healthy ({pct_label(active_headroom)}"
                    "% headroom, not about to wall)"
                )
                # The hold says the plan (`_plan_note`) after the cause that holds.
                detail = healthy + (
                    "; the alternation step is not reached" if step_holds else ""
                )
                if spend_first or not expiring:
                    detail += "; " + _plan_note(
                        _burn_rate(burn_record, now), walk, now, self._bars
                    )
                self._emit(NoSwitchEvent(reason=reason, detail=detail))
                return TickOutcome.NO_ACTION
            else:
                if self._in_cooldown(state):
                    self._emit(NoSwitchEvent(reason="cooldown"))
                    return TickOutcome.NO_ACTION
                trigger = "alternation"
                # The full admissible warm list, not just `partner`
                # — an untrustworthy top pick must not strand the tick when
                # a lower-ranked warm candidate is admissible.
                dynamic_ordered = alternation_admissible

        if (
            trigger in (*CONSUME_FIRST_STRATEGIES, "priority")
            and not oauth_candidates
            and active_headroom is not None
        ):
            # Healthy below-threshold account with no OAuth peer to compare
            # against — the same state `best` reports as below-threshold
            # NO_ACTION before ever reaching candidate selection. API-key
            # candidates don't change the outcome: they have no weekly window
            # to consume, so a consume-first nudge never targets them. Keep
            # the exit-code contract identical across strategies: cron
            # wrappers keying on BLOCKED must not see false "blocked" from
            # the flag alone.
            self._emit(
                NoSwitchEvent(
                    reason="below-threshold",
                    detail=_below_line_detail(
                        active_binding, active_headroom, departure_pct
                    ),
                )
            )
            return TickOutcome.NO_ACTION

        def _hold_over_own() -> TickOutcome:
            """Held on purpose, not stranded: any tick can free a slot (a reset,
            a fresh reading), so the ordinary cadence stands, not a long sleep.
            The reason stays `no-qualifying-candidate`, the one the watchers read
            as the designed hold."""
            self._emit(NoSwitchEvent(
                reason="no-qualifying-candidate",
                detail=(
                    "no other account to land on"
                    + (
                        f"; Account-{current} is past its weekly cap "
                        f"({active_capped[0]} {pct_label(active_capped[1])}%)"
                        if active_capped else ""
                    )
                ),
            ))
            return TickOutcome.BLOCKED

        if not oauth_candidates and not api_key_candidates:
            if vetoed:
                return _hold_over_own()
            # Won't change until the user adds/recovers an account — no point
            # re-polling at full cadence.
            self._blocked_wait_long = True
            self._emit(NoSwitchEvent(
                reason="no-candidates",
                detail=(
                    f"Account-{current} is past its weekly cap "
                    f"({active_capped[0]} {pct_label(active_capped[1])}%) "
                    "and no other account is eligible"
                    if active_capped else ""
                ),
            ))
            return TickOutcome.BLOCKED

        consume_first = settings.strategy in CONSUME_FIRST_STRATEGIES

        def _rank(**kw):
            """Rank with the no-return bar, and WITHOUT it if that empties AND
            the barred account is a different proposition from the one we left.

            Emptiness alone cannot be the release. On two accounts there is
            exactly one candidate, so barring it ALWAYS empties the list —
            measured, sweeping active x barred headroom x both reset shapes,
            `n=2 barred-rank EMPTY=320 NONEMPTY=0`. An emptiness-only release
            therefore fires every tick and the bar is inert at the fleet size
            the flap was reported on: pcts 92/92, resets 500h/400h, 60 ticks
            gave `[1, 2, 1, 2]` with the bar on and the identical `[1, 2, 1, 2]`
            with `lastSwitchFrom` popped every tick.

            "BARRING LEAVES NOTHING" AND "WE ARE FLAPPING" ARE DIFFERENT
            STATES, and at n=2 they are always the same state — which is how
            one swallowed the other. The ranking cannot separate them: it sees
            only the present, and both look like an empty list. What separates
            them is WHY the ranking flipped. Traced at each leg of that walk:

                t8   1->2   left 1 holding 4.0 pts, 500h out
                t20  2->1   account 1 still 4.0 pts, still 500h out
                t22  1->2   account 2 still 2.0 pts, still 400h out

            Every return won because the ACTIVE burned down, never because the
            target recovered. So the release asks the one question the ranking
            cannot: is the account we left better than when we left it?

            ON BOTH AXES AN ACCOUNT CAN IMPROVE ON, each with its own margin —
            ``SPENT_HEADROOM_PCT`` of headroom (below that an edge is under two
            poll intervals of work) or a binding reset ``RECOVERY_HYSTERESIS_S``
            sooner. An account's headroom rises only when a window rolls over
            and its binding reset only moves nearer when a nearer window
            starts binding, so both are real events rather than the boundary
            crossings burn manufactures for free.

            Emptiness still decides whether to ASK. Where the bar leaves a
            real alternative it simply applies, so a fleet with somewhere else
            to go is untouched by any of this.

            Cheap: the retry runs only when the barred list came back empty,
            which is the tick that was about to do nothing anyway.
            """
            if trigger == "active-stale":
                # Its own landing rule, and no no-return bar: the account
                # this engine left qualifies again only once it has been
                # read anew, which is what the bar would otherwise ask.
                return (
                    self._rank_verified_landings(
                        oauth_candidates=kw["oauth_candidates"],
                        entries=entries, usage=kw["usage"],
                        headroom=kw["headroom"], settings=settings,
                        now=kw["now"], thresholds=thresholds, policies=policies,
                    ),
                    True,
                    None,
                    False,
                )
            if priority_mode:
                # Strict landing and a stable priority/reset ordering make the
                # legacy escape/no-return heuristics unnecessary. A recovered
                # higher tier must be able to reclaim work immediately after
                # the configured cooldown, even when it is the account we left.
                return self._rank_priority_candidates(
                    oauth_candidates=kw["oauth_candidates"],
                    usage=kw["usage"], headroom=kw["headroom"],
                    current=current, active_enabled=current in switchable,
                    settings=settings, now=kw["now"], thresholds=thresholds,
                    policies=policies, models=self._models,
                )
            # Recomputed per snapshot, never once per tick: the consume-first
            # two-phase commit replaces `headroom` and `active_headroom` and
            # re-ranks, and the ratio release consumes exactly those two
            # values. Computed once, the bar answered from a snapshot the
            # ranking had already thrown away — `left=20 active=30` bars,
            # `left=90 active=10` releases, and phase 2 is where that flips.
            recovered = self._left_account_recovered(
                state,
                kw["usage"],
                kw["headroom"],
                kw["active_headroom"],
                kw["settings"],
                kw["now"],
                kw["current"],
                thresholds=kw["thresholds"],
                entries=entries,
            )
            no_return = self._no_return_account(
                trigger,
                state,
                kw["headroom"],
                kw["active_headroom"],
                recovered,
                kw["settings"],
                kw["current"],
                thresholds=kw["thresholds"],
                usage=kw["usage"],
            )
            ranked = self._rank_candidates(no_return=no_return, **kw)
            if no_return is not None and not ranked[0] and recovered:
                unbarred = self._rank_candidates(no_return=None, **kw)
                if unbarred[0]:
                    return unbarred
            return ranked

        if trigger == "active-stale":
            # The landing must be measured in this pass, and an idle peer is
            # otherwise read every five to ten minutes. Asked for only now,
            # once the count and the cooldown allow a move, so the ticks
            # spent waiting keep every peer on its own poll plan. The active
            # row is left to its own backoff.
            if self._stop.is_set():
                raise _EngineStopped()
            entries = self.switcher.usage_entries_by_account(
                fetch=set(oauth_candidates)
            )
            if not _active_reading_blind(entries.get(current), self.clock()):
                # Another surface read the active account while this tick
                # ran. The reason to leave is gone; the next tick decides on
                # the new reading.
                self._unhealthy_ticks = 0
                self._emit(
                    NoSwitchEvent(
                        reason="active-usage-refreshed",
                        detail="read again during this check",
                    )
                )
                return TickOutcome.NO_ACTION
            usage = {num: entry.decision_value() for num, entry in entries.items()}
            headroom = _headroom_by_account(usage, self._models)
            active_headroom = headroom.get(current)
            oauth_candidates = _after_refetch(oauth_candidates, usage)

        decided_now = self.clock()
        if dynamic_ordered is not None:
            # Already admitted+ranked above: never re-enter
            # `_rank_candidates_pass`.
            ordered, any_known, active_reset_ts, waiting_for_recovery = (
                dynamic_ordered, dynamic_any_known, None, False
            )
        else:
            ordered, any_known, active_reset_ts, waiting_for_recovery = _rank(
                trigger=trigger,
                consume_first=consume_first,
                oauth_candidates=oauth_candidates,
                usage=usage,
                headroom=headroom,
                current=current,
                active_headroom=active_headroom,
                settings=settings,
                now=decided_now,
                thresholds=thresholds,
            )

        if trigger == "active-stale" and not ordered:
            return self._stay_blind(active_binding, active_entry)

        if (
            trigger != "active-stale"
            and (trigger in CONSUME_FIRST_STRATEGIES or priority_mode)
            and ordered
        ):
            # Two-phase commit: the provisional pick may have ridden a
            # snapshot up to CANDIDATE_MAX_INTERVAL_S stale — consume-first
            # decides below the threshold, where the collector only escalates
            # inside the ESCALATION_MARGIN_PCT band (flat-traffic invariant).
            # A switch is imminent, so spend the fetches now and re-decide on
            # fresh data.
            # reserve() serves just-fetched accounts from the store, so this
            # is cheap in-tick and plan-bounded across ticks. The trigger is
            # deliberately NOT re-classified if the fresh active crossed the
            # threshold: a still-qualifying sooner target switches anyway,
            # and otherwise the next tick escalates normally and escapes.
            if self._stop.is_set():
                raise _EngineStopped()
            entries = self.switcher.usage_entries_by_account(
                fetch={current, *candidates}
            )
            usage = {num: entry.decision_value() for num, entry in entries.items()}
            headroom = _headroom_by_account(usage, self._models)
            active_headroom = _dynamic_active_headroom(
                settings, self._models, usage, current, headroom.get(current),
                thresholds,
            )
            decided_now = self.clock()
            oauth_candidates = _after_refetch(oauth_candidates, usage)
            ordered, any_known, active_reset_ts, waiting_for_recovery = _rank(
                trigger=trigger,
                consume_first=consume_first,
                oauth_candidates=oauth_candidates,
                usage=usage,
                headroom=headroom,
                current=current,
                active_headroom=active_headroom,
                settings=settings,
                now=decided_now,
                thresholds=thresholds,
            )

        priority_active_ready = (
            priority_mode
            and current in switchable
            and self._priority_ready(
                usage.get(current), headroom.get(current), settings,
                thresholds[current], self._models,
            )
        )
        if (
            not ordered
            and api_key_candidates
            and trigger not in (*CONSUME_FIRST_STRATEGIES, "priority")
            and not priority_active_ready
            # `dynamic` reaches "proactive" at an account's OWN line too, where
            # staying is a choice: only the real wall must move onto a meter.
            and not (
                settings.strategy == "dynamic"
                and trigger == "proactive"
                and not _about_to_wall(active_headroom)
            )
        ):
            # Last resort when we must move: metered API-key accounts
            # (unmeasurable headroom). Never for a below-threshold consume-first
            # nudge — those API-key accounts have no weekly window to consume.
            ordered = api_key_candidates

        if not ordered:
            if priority_active_ready:
                self._emit(NoSwitchEvent(
                    reason="already-consuming-priority",
                    detail="no usable account has higher priority or an earlier weekly reset in this tier",
                ))
                return TickOutcome.NO_ACTION
            if priority_mode:
                self._emit(NoSwitchEvent(
                    reason="no-qualifying-candidate",
                    detail=(
                        "no candidate is below every switch line with readable "
                        "usage; waiting for recovery"
                    ),
                ))
                return TickOutcome.BLOCKED
            if not any_known:
                # No candidate readable this tick — true for every strategy,
                # and must not be dressed up as a consume-first hold.
                self._emit(
                    NoSwitchEvent(
                        reason="no-comparison",
                        detail="no candidate has readable usage",
                    )
                )
                return TickOutcome.BLOCKED
            if trigger in CONSUME_FIRST_STRATEGIES:
                # Below the threshold and healthy: staying put is a correct
                # outcome, never a block. Distinguish *why* nothing qualified
                # so an opted-in user can see the strategy working (or inert).
                if active_reset_ts is None:
                    # The strictly-sooner filter skips every candidate when the
                    # active account's weekly reset is unknown — without this
                    # reason the strategy would look enabled while doing
                    # nothing, with no way to tell.
                    self._emit(
                        NoSwitchEvent(
                            reason="reset-unknown",
                            detail=(
                                "active account's weekly reset time is "
                                "unknown; consume-first is idle until it "
                                "is reported"
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # Covers both "everyone resets later" and "sooner ones have no
                # room" — don't claim the active account resets first when the
                # real story may be exhausted candidates.
                self._emit(
                    NoSwitchEvent(
                        reason="already-consuming-soonest",
                        detail="no sooner-resetting account with room to spare",
                    )
                )
                return TickOutcome.NO_ACTION
            # "All exhausted" (and its bounded reset-aware sleep) only when it's
            # literally true: every candidate's usage is known and at its
            # limit. A candidate that merely failed the proactive hysteresis
            # gate, or one whose usage is unreadable this tick, can become
            # viable at any moment — and the active account can hit 100% and
            # need the at-limit escape — so those keep the normal cadence.
            candidate_headrooms = [headroom.get(n) for n in oauth_candidates]
            truly_exhausted = all(
                h is not None and h <= 0 for h in candidate_headrooms
            )
            if vetoed and (truly_exhausted or waiting_for_recovery):
                # Not "all exhausted": a peer with room is only barred by its own line.
                return _hold_over_own()
            if not truly_exhausted and not waiting_for_recovery:
                self._emit(
                    NoSwitchEvent(
                        reason="no-qualifying-candidate",
                        detail=(
                            "no candidate is below its switch lines and better "
                            "than the active account by the hysteresis "
                            "margin, or usage is unreadable this tick"
                        ),
                    )
                )
                return TickOutcome.BLOCKED
            # A DELIBERATE WAIT IS NOT A FAILURE TO FIND A LANDING, and it
            # ends where an exhausted fleet's does: the earliest reset. The
            # escape reaches it when every peer holds a sliver that returns
            # LATER than the account we are on -- which `truly_exhausted`
            # cannot see, because those slivers are above zero. Reported as
            # the block above, it kept the ordinary cadence for the whole
            # window and never named the reset it had just measured.
            self._blocked_wait_long = True
            earliest, earliest_num, all_provable = self._earliest_recovery(usage)
            earliest_ts = earliest.timestamp() if earliest is not None else None
            if not all_provable:
                # A blocked account that cannot prove its return may beat any
                # reset we DID measure, so never sleep toward one -- and
                # `_blocked_wait_long` above already holds the un-armed path
                # at NO_RESET_FALLBACK_S, not the ordinary cadence.
                # An exhausted fleet then has no end to name. A deliberate
                # wait does: the earliest moment a blocked account PROVED,
                # which is what it is holding out for.
                if truly_exhausted:
                    earliest_ts = None
                    earliest_num = None
            elif earliest_ts is not None:
                self._sleep_until_ts = earliest_ts + RESET_SLACK_S
            self._emit(
                AllExhaustedEvent(
                    earliest_reset_at=(
                        datetime.fromtimestamp(earliest_ts, tz=timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                        if earliest_ts is not None
                        else None
                    ),
                    deliberate_wait=not truly_exhausted,
                    waiting_on=(
                        _ref(earliest_num, self.switcher.account_email(earliest_num))
                        if earliest_num is not None
                        else None
                    ),
                )
            )
            return TickOutcome.BLOCKED

        # -- freshen + switch ----------------------------------------------
        # The departure snapshot of the account we are leaving, taken from the
        # SAME `usage`/`headroom` the ranking just decided on — for
        # consume-first that is the phase-2 refetch, not the stale one.
        left_snapshot = (
            active_headroom,
            _binding_recovery_ts(
                usage.get(current),
                self._models,
                decided_now,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=_ruler(settings),
            ),
        )
        transient_failure = False
        systemic = ""
        for num in ordered:
            if self._stop.is_set():
                # BETWEEN CANDIDATES, so `stop()`'s wait is bounded by the
                # work: `_STOP_SWITCH_WAIT_S` sits below one candidate's worst
                # case (consume lock + slot FileLock + refresh POST), and the
                # loop runs over every candidate.
                raise _EngineStopped()
            email = self.switcher.account_email(num)
            is_priority = priority_mode and num in oauth_candidates
            if trigger in _FRESHEN_GATED_TRIGGERS or is_priority:
                # The phase-2 refetch is best-effort: the collector refuses
                # accounts in failure backoff or claimed by a concurrent
                # poller, which then serve their stored entries. No trigger
                # is an escape from that — never land on stale or provably
                # dead cached usage; `_freshen_target` cannot close this gap
                # itself (its own near-expiry fast path returns "ok" without
                # ever reading the collector's verdict on this candidate).
                # `proactive` has no phase-2 refetch of its own, so this reads
                # the same scheduled-collection entry a backed-off or
                # repeatedly-failing candidate was already serving stale.
                # Priority rotation gates every trigger, but an unusable active
                # account must not be stranded by one stale candidate when a
                # lower-ranked fresh target can take over.
                entry = entries.get(num)
                # `self.clock()` short-circuited, not eagerly evaluated: a
                # None entry must call it zero times, matching every other
                # clock read on this path (call-order-sensitive tests script
                # the clock as a fixed sequence).
                if is_priority:
                    # Priority rotation lands only on fresh data, escapes and
                    # failover included: the strict-landing contract has no
                    # looser bar for a backed-off peer.
                    unusable = entry is None or candidate_usage_is_stale(
                        entry, self.clock()
                    )
                elif trigger == "failover":
                    # Failover is the ACTIVE credential failing, and a peer
                    # in a 429 backoff is exactly what `trust_extended` keeps
                    # serving past `fresh()`'s TTL so it stays a usable
                    # target (usage_store's own reasoning). The full
                    # staleness predicate here would refuse every backed-off
                    # peer and leave the engine `no-viable-target` on a fleet
                    # whose credentials are all fine — only a struck
                    # credential disqualifies a failover target.
                    unusable = entry is not None and entry.token_dead()
                elif trigger in ("proactive", "alternation"):
                    # `candidate_usage_is_stale`'s full staleness bar (a
                    # merely-old `fetched_at`) permanently refuses the
                    # API-key last-resort sentinel (never fetched, so never
                    # fresh) and a decision-trusted row a live claim just
                    # hasn't re-aged yet. `proactive` never has a phase-2
                    # refetch of its own to escape a stale-but-fine row with
                    # (see the comment above), so it gates on the incident's
                    # own signature instead — see `candidate_is_untrustworthy`.
                    # `alternation` is the same shape: a healthy,
                    # discretionary move with no phase-2 refetch either.
                    unusable = entry is None or candidate_is_untrustworthy(
                        entry, self.clock()
                    )
                else:
                    unusable = entry is None or candidate_usage_is_stale(
                        entry, self.clock()
                    )
                if unusable:
                    if trigger in CONSUME_FIRST_STRATEGIES or is_priority:
                        # Sliding to a worse-ranked, later-reset candidate
                        # defeats consume-first's whole point (burn the
                        # soonest-resetting quota first) — hold instead and
                        # retry next tick. A priority rotation off a usable
                        # active holds for the same reason, but is skipped
                        # past when the active cannot be kept.
                        self._emit(
                            NoSwitchEvent(
                                reason="stale-usage",
                                detail=(
                                    f"account {num} usage could not be "
                                    "refreshed this tick (backoff, a hold, "
                                    "or a concurrent poller); retrying"
                                ),
                            )
                        )
                        if is_priority and not priority_active_ready:
                            continue
                        return TickOutcome.NO_ACTION
                    # `proactive`/`failover`: a stale top candidate must not
                    # park the engine at the wall while a healthy, lower-
                    # ranked candidate goes untried — skip it. A DISTINCT
                    # literal from the hold above: this tick abandons the
                    # candidate and usually goes on to switch, and a watcher
                    # reading `stale-usage` (the literal of a real stall)
                    # ahead of a `Switched` line would report the move as a
                    # stall.
                    self._emit(
                        NoSwitchEvent(
                            reason="stale-candidate-skipped",
                            detail=(
                                f"account {num} skipped for admission this "
                                "tick (usage not refreshable, or its "
                                "credential is struck)"
                            ),
                        )
                    )
                    continue
            label = "drain" if isinstance(num, _DrainTo) else logged_trigger
            if self.dry_run:
                # Dry-run stops at the decision: no token refresh, no
                # quarantine writes — freshening is a mutation.
                return self._perform(
                    num, email, trigger, left_snapshot, label, decided_on=current
                )
            status = self._freshen_target(num, email)
            if self._stop.is_set():
                # `_freshen_target` POSTs the consume-gate refresh, the one
                # mutation here that can outlast a stop landing INSIDE it. The
                # gate above re-fires only on the NEXT iteration, which the
                # last candidate does not have, so it would fall through to the
                # diagnosis block (reporting ERROR "(network?)" for a plain
                # stop) and to `_quarantine`. Both are reached only past this
                # point, so one check before any status branch closes them.
                raise _EngineStopped()
            if status == "identity-conflict":
                # The slot's credential is alive but belongs to a different
                # account — switching onto it would silently run the wrong
                # account. Quarantine (auto-released once a re-add replaces
                # the credential).
                self._quarantine(num, email, "identity-conflict")
                continue
            if status == "invalid_grant":
                self._quarantine(num, email, "invalid_grant")
                continue
            if status == "transient":
                transient_failure = True
                continue
            if status in _SYSTEMIC_STATUSES:
                # ONE cause is reported, so it must be the one worth acting
                # on. Assigning unconditionally made it the LAST candidate's,
                # and `consume-busy` clears itself on the next pass while the
                # other two need a human — unset an env var, chase a rejected
                # client_id. So a busy slot sorting after an unmirrored one
                # named the harmless cause and hid the real one: exactly the
                # "reads as intermittent, nothing names it" trap these kinds
                # were split out of "transient" to escape.
                if not systemic or _SYSTEMIC_STATUSES.index(
                    status
                ) < _SYSTEMIC_STATUSES.index(systemic):
                    systemic = status
                continue
            if status in ("skip-live-session", "skip-live-login"):
                continue
            try:
                return self._perform(
                    num, email, trigger, left_snapshot, label, decided_on=current
                )
            except TargetSlotError as e:
                self._emit(
                    NoSwitchEvent(reason="target-unusable", detail=f"Account-{num}: {e}")
                )

        if logged_trigger:
            # A discretionary pull never blocks or fails a healthy active.
            self._emit(
                NoSwitchEvent(
                    reason="below-threshold",
                    detail=(
                        f"active account is healthy ({pct_label(active_headroom)}% headroom, "
                        f"not about to wall); {len(ordered)} account(s) "
                        "could not be landed on"
                        + (f"; {_SYSTEMIC_MESSAGES[systemic]}" if systemic else "")
                    ),
                )
            )
            return TickOutcome.NO_ACTION
        if systemic or transient_failure:
            self._emit(
                ErrorEvent(
                    message="could not freshen: " + _SYSTEMIC_MESSAGES[systemic]
                    if systemic
                    else "could not freshen any candidate (network?)",
                    transient=True,
                )
            )
            return TickOutcome.ERROR
        self._emit(
            NoSwitchEvent(
                reason="no-viable-target",
                detail=f"{len(ordered)} ranked candidate(s), none freshened",
            )
        )
        return TickOutcome.BLOCKED

    def _no_return_account(
        self,
        trigger: str,
        state: dict,
        headroom: dict[str, float | None],
        active_headroom: float | None,
        recovered: bool,
        settings: AutoSwitchSettings,
        current: str | None = None,
        *,
        usage: dict[str, dict | str | None],
        # Optional so a caller with no per-account context (and every
        # pre-existing test that exercises this helper directly) keeps
        # today's exact semantics: one global line for every account. The
        # engine's own tick always passes the resolved map explicitly.
        thresholds: Mapping[str, float] | None = None,
    ) -> str | None:
        """The account this engine most recently left, while it is still barred.

        NEVER UNDO THE PREVIOUS MOVE. Each anti-flap margin is measured against
        the ACTIVE, and burn changes the active, so a burning pair can clear the
        margin in both directions. Measured, only the active burning:
        `[1, 2, 1, 2]` where one move was due.

        SCOPED like every sibling gate — `at-limit` and `failover` skip the
        anti-flap gates by design. Unscoped this stranded a 2-account fleet on
        an exhausted active with the peer at 0%.

        AND SCOPED TO THE ENGINE'S OWN LANDING (`lastSwitchTo == current`).
        The bar refuses to undo THIS ENGINE'S last move; once the user
        switches by hand the engine is no longer sitting where it put itself
        and that move is already undone, so the bar protects nothing and
        merely withholds the fleet's best account. Reproduced: engine 1 -> 2,
        user 2 -> 3 by hand, account 1 on 4 pts still barred against an
        active on 2, every reset far out, no release leg reachable — the
        `not recovered` return below fires before the ratio leg is read, and
        `recovered` is False because account 1 was 4 pts at departure too.
        The engine then holds the worse account until the at-limit escape.
        Both sides are `str`-normalised: `lastSwitchTo` is a `str` from
        `_perform` and `lastSwitchFrom` an `int` from `account_ref`. A state
        record written before `lastSwitchTo` existed has no such key and
        cannot prove the engine moved away, so it KEEPS the bar — the same
        conservative reading this module gives every other missing field, and
        the only one that does not silently drop the anti-flap bound for an
        upgrade cycle.

        RELEASED when the account we left now beats us by the margin the
        all-above ranking uses (`_all_above_margin_met`): that is not the flip
        this bars, it is a move the outbound leg would have made on its own
        merits — BUT ONLY IF IT HAS ACTUALLY RECOVERED. The ratio compares
        against the ACTIVE, and the active burns, so ungated it comes true on
        a target that has done nothing. Measured on the cited walk, the barred
        account held 4.0 pts at departure and 4.0 pts at every return; the
        ratio fired purely because the active fell to 2.0, which is the flap
        arriving through the release instead of through the ranking.
        `recovered` is that gate, computed once per snapshot by
        `_left_account_recovered` and shared with the leaves-nothing retry in
        `_rank` so the two cannot disagree.

        THE LEAVES-NOTHING RELEASE IS NOT HERE. It used to be, and it was
        rewritten twice for the same reason both times: this function cannot
        see the gates that decide. `lastSwitchFrom` is rewritten only by a
        successful switch — the one thing the bar prevents — so a bar that
        empties the ranking is permanent, and each attempt to predict emptiness
        landed one gate short of the ranking loop:

            all(n == barred ...)              "does another account EXIST"
            (headroom.get(n) or 0.0) > 0.0    "is another account not at its limit"

        The loop also applies each candidate's own lines and the all-above
        margin (`_all_above_margin_met`). A third account on ONE point clears
        both predicates above and neither of those, so the n=2 stall came back
        at n>=3.

        `_rank` now ASKS the ranking instead: it ranks with the bar, and
        re-ranks without it when the result is empty. That is exact by
        construction, and cannot be one gate behind because it is not a
        separate copy of the gates.

        EMPTINESS ALONE IS NOT THE RELEASE, though — see `_rank`. At n=2 the
        barred ranking is always empty, so an emptiness-only retry is a no-op
        at exactly the fleet size the flap was reported on. Both the retry and
        the ratio above are gated on `recovered`, which is the one question the
        ranking cannot answer: is this a different account from the one we
        left, or only a different active?
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        came_from = state.get("lastSwitchFrom")
        if trigger not in ("proactive", *CONSUME_FIRST_STRATEGIES) or came_from is None:
            return None
        # Only while we are still standing where that switch put us. A manual
        # switch away already undid the move, so there is nothing left to
        # refuse to undo. `str` on both sides: `lastSwitchTo` is written from
        # `_perform`'s `number: str`, `lastSwitchFrom` from `account_ref`'s
        # `number: int`, and an int/str mismatch here would disarm the bar
        # everywhere rather than only after a hand switch.
        landed_on = state.get("lastSwitchTo")
        if landed_on is not None and current is not None:
            if str(landed_on) != str(current):
                return None
        # No membership check on `oauth_candidates`: the loop compares
        # `num == no_return` while iterating that same list, so naming an
        # account that is not in it bars nothing. The check was a no-op and
        # nothing killed it under mutation.
        barred = str(came_from)
        if not recovered:
            return barred        # the ratio below burns true on its own; see above
        left_headroom = headroom.get(barred)
        if left_headroom is not None:
            if active_headroom is not None:
                if _all_above_margin_met(left_headroom, active_headroom):
                    return None               # beats us outright; not a flip
            elif settings is not None:
                # An unreadable active must not be silently scored as "the
                # peer does not beat it" -- same landing-eligible fallback
                # `_left_account_recovered` uses when it, too, has no active
                # to compare against: would the ranking accept the peer as a
                # landing spot, i.e. is it under every one of its own lines?
                left = self._binding(usage.get(barred), settings, thresholds[barred])
                if left is not None and not left.over:
                    return None
        return barred

    def _left_account_recovered(
        self,
        state: dict,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        current: str | None = None,
        *,
        # Optional so a caller with no per-account context (and every
        # pre-existing test that exercises this helper directly) keeps
        # today's exact semantics: one global line for every account. The
        # engine's own tick always passes the resolved map explicitly.
        thresholds: Mapping[str, float] | None = None,
        # The tick's entries, for the one departure that is judged on more
        # than a decision value (`active-stale`, below).
        entries: Mapping[str, UsageEntry] | None = None,
    ) -> bool:
        """Is the account we left a better proposition than when we left it?

        This is the release the bar needs and the ranking cannot supply. A bar
        that leaves nothing is a stall, but "leaves nothing" is also what every
        flap looks like on two accounts, so lifting on emptiness alone lifts
        always. The distinction is not in the present state — it is between the
        present and the moment of departure, which is why `_perform` records
        that moment (`leftHeadroom` / `leftRecoveryAt`) alongside
        `lastSwitchFrom`.

        Measured on the walk this guard exists for, the barred account was
        IDENTICAL at every return — same headroom, same reset — and only the
        active had changed. That is the flap: the ranking flipped underneath a
        target that did nothing.

        FAILOVER FIRST, before any leg reads the active — checked ahead of
        dominance, because dominance-first starves this branch:
        `test_a_failover_departure_does_not_disarm_the_bar` broke on its
        FIRST tick the instant the active fell far enough for `4.0 > active
        x 2` to go true (measured at active=1.8, one fifth of a point past
        the boundary this branch's own sibling test already sits on).
        A `(None, None)` snapshot means severity was genuinely unmeasured at
        departure — there is no `leftHeadroom` to diff against and never was
        — so the two signals that do not depend on the active's LIVE state
        are (1) whether the peer, right now, would itself be a healthy place
        to land: under every one of its own switch lines (`not binding.over`)
        -- the complement of `_every_account_above_threshold` for a peer with
        no switch threshold of its own (deliberately judged at the raw
        `settings.threshold` and the weekly line, so a peer's own line
        does not move it), not `_rank_candidates`'s own landing gate, which
        under `dynamic` reads the wider `proactive_switch_bar_pct` bar
        instead; the two agree for every OTHER strategy, where `bar`
        hands `threshold` straight back; and (2), when the landing floor
        cannot answer, whether the peer's own binding reset is meaningfully
        sooner than the active's. The landing floor is UNSATISFIABLE
        whenever the fleet is all-spent — the recovery leg is what keeps
        the hold from becoming unconditional in exactly that regime. Neither
        leg can tell "genuinely recovered" from "was already this good" —
        there is
        nothing recorded to tell them apart. Measured which side the landing
        floor should land on: sweeping mutations of this same leg for the
        ordinary path showed an absolute floor is silently reintroducible
        with a green suite, so this is not free of that risk either — the
        difference is this constant is the user's own switch lines (the
        peer's effective threshold — its per-account override, else
        `settings.threshold` — and `settings.weekly_threshold`), not a
        hardcoded number, so a
        user's OWN policy decides how conservative the hold is, and it moves
        when they change it (pinned directly, below). Deliberately MORE
        conservative than the ordinary path below: a peer sitting at 4 points
        held through the whole walk that broke a bare dominance leg, with no
        upper bound short of the peer crossing the threshold itself OR its
        binding reset pulling meaningfully ahead of the active's. Bounded,
        not permanent — at-limit still escapes untouched
        (`_no_return_account` scopes this trigger out entirely), and the
        recovery leg means the bound is no longer just "the active reaches
        its own hard limit": a peer that resets first releases the hold on
        its own schedule, without the active ever needing to burn down to it.

        THE ORDINARY PATH HAS A REAL BASELINE (`leftHeadroom` is a number,
        not null), so it gets three legs, checked in this order, each with
        the margin its axis already uses. Burn cannot manufacture any of
        them: headroom rises only when a window rolls over, the ratio needs
        the active to lose more than half its remaining headroom AND clear
        an extra `SPENT_HEADROOM_PCT` on top, and the binding reset moves
        nearer only when a nearer window starts binding.

          dominance   `> active x HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT`
                      against the ACTIVE. A peer moved AWAY from for a reason
                      other than headroom (e.g. consume-first's reset
                      ordering) can dominate the active from the moment it
                      was left, and self-improvement against its own
                      departure baseline never fires for an account that had
                      nothing to improve on. The `+SPENT_HEADROOM_PCT` on top
                      of the bare ratio is what the bare ratio misses:
                      measured on this branch's own flap fleet (peer frozen
                      4.0 pts, active burning 98.0% -> 98.4%), it flips
                      true at active=1.8 pts purely because the active kept
                      burning; the same walk with the margin added stays
                      false through active=1.6 and only opens once the active
                      is down to a genuine sliver (`x < 0.5`), which is the
                      at-limit escape's territory, not a return worth calling
                      anti-flap. `test_a_burn_walk_never_returns_to_what_it_
                      left` still settles with the margin in place — it makes
                      the boundary harder to cross, not impossible.
          headroom    `+SPENT_HEADROOM_PCT` against the DEPARTURE baseline
                      — below that an edge is under two poll intervals.
          recovery    `-RECOVERY_HYSTERESIS_S` against the DEPARTURE
                      baseline — longer than one poll cycle, so jitter on a
                      reset timestamp is not a recovery.

        AN ACTIVE AT ITS OWN LINE RELEASES a peer with `hysteresis_pct` of room
        under all of its own, ahead of those legs: that crossing is a change in
        the active that a ranking flip never produces, so returning is forced,
        not a flap.

        NO SNAPSHOT MEANS RELEASE. State written before this field existed, or
        by a switch that never recorded one, carries no evidence either way —
        and of the two failure modes the permanent proactive lockout is the
        worse one, because it is persisted and survives a restart and a week of
        wall clock. Absence of evidence releases. This only gates the
        proactive/consume-first return; `_no_return_account` scopes at-limit
        and failover out of the bar by design, so either trigger still
        escapes the account untouched, and the next successful switch
        overwrites the snapshot outright.
        """
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        came_from = state.get("lastSwitchFrom")
        if came_from is None:
            # Unreachable through `_no_return_account`, the only caller: it
            # returns `None` at its own `came_from is None` check before
            # `recovered` is ever read. Kept `True` (not load-bearing) so a
            # future direct caller gets "no evidence, release" rather than a
            # silent hold.
            return True
        barred = str(came_from)
        if "leftHeadroom" not in state:
            return True          # pre-upgrade record: genuinely no evidence
        if state.get("leftTrigger") == "disabled-active":
            # Re-enabling the slot is what makes it a candidate again, so the
            # departure reason is already gone and the bar has nothing to
            # protect against. It also cannot answer honestly below: such a
            # departure off an unreadable active writes (None, None), and
            # `is_failover_snapshot` keys on "failover", so the record would
            # run the ordinary legs against a baseline that does not exist.
            return True
        h = headroom.get(barred)
        left_headroom = state.get("leftHeadroom")
        left_recovery = state.get("leftRecoveryAt")
        # A `consume-first` departure can ALSO write (None, None) -- the
        # same shape a real failover writes -- whenever the phase-2 refetch's
        # active row is unmeasurable for headroom but still has a known
        # weekly reset (the split shape `oauth.
        # build_usage_result` emits for `utilization: null` plus a
        # `resets_at`). Inferring "failover" from the two nulls then ran the
        # more permissive failover legs (landing floor + recovery-only) on
        # what was really an ordinary departure -- reachable on 32%+ of
        # swept fleets, both directions. `leftTrigger` records the actual
        # trigger so this never has to guess again; a record written before
        # this field existed has no such key, so fall back to the old
        # two-null inference for it (unchanged behaviour for pre-upgrade
        # state).
        left_trigger = state.get("leftTrigger")
        # Left because a 429 kept it from being read. Until a refresh of it
        # succeeds, the number it shows is the one that was not trusted,
        # however good it looks beside the active's.
        if entries is not None and _left_blind_unread(state, entries, current):
            return False
        is_failover_snapshot = (
            # `active-stale` left with no baseline it trusted, like failover.
            left_trigger in ("failover", "active-stale")
            if left_trigger is not None
            else (left_headroom is None and left_recovery is None)
        )
        if is_failover_snapshot:
            # Failover: real departure, severity unmeasured at the time --
            # not absence of evidence, and there is no baseline to diff
            # against (that is exactly what "unmeasured" means), so this
            # cannot use the active's HEADROOM at all -- see docstring for
            # why reading the active's headroom here is wrong, and the walk
            # that proved it. Two legs, both read-only against CURRENT state
            # (no departure baseline exists to diff against):
            #
            #   landing   `not peer.over` -- under every one of its own
            #             lines, the complement of
            #             `_every_account_above_threshold` for a peer with
            #             no switch threshold of its own (kept on the raw
            #             `settings.threshold` and the weekly line; a
            #             peer's own line is not read), NOT
            #             `_rank_candidates`'s own landing gate, which
            #             reads the wider dynamic bar under `dynamic`.
            #   recovery  the peer's binding reset is meaningfully sooner
            #             than the ACTIVE's binding reset. Needed because
            #             `landing` is unsatisfiable by construction whenever
            #             the fleet is all-spent, so without this leg the bar
            #             would hold until the active hit its limit. Releasing
            #             the bar does not choose the peer; the room ranking
            #             and its margin still decide.
            #
            # Burn cannot fake the recovery leg: a reset moves nearer only
            # when a nearer window starts binding, never as a side effect
            # of the active spending down -- the failure mode a bare
            # dominance leg has, guarded directly in the mutation table.
            peer = self._binding(usage.get(barred), settings, thresholds[barred])
            if peer is not None and not peer.over:
                return True
            peer_recovery_ts = _binding_recovery_ts(
                usage.get(barred),
                self._models,
                now,
                threshold=thresholds[barred],
                weekly_threshold=settings.weekly_threshold,
                scale=_ruler(settings),
            )
            active_recovery_ts = _binding_recovery_ts(
                usage.get(current),
                self._models,
                now,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=_ruler(settings),
            )
            # The active's recovery must be a REAL measurement, not merely
            # "larger". `_binding_recovery_ts` returns `inf` in exactly THREE
            # states, and they do not mean the same thing: no relevant window
            # at all, no tied window naming a parseable `resets_at`, or every
            # tied reset already elapsed. Reading `inf` as "never" made
            # `peer < inf - HYST` true for ANY finite peer reset, releasing
            # onto a peer arbitrarily far out on no evidence. `math.isfinite`
            # requires the active to have a genuine, known reset before the
            # comparison even runs -- unknown holds, exactly like unreadable
            # already does on the headroom axis.
            #
            # But two of those three are ordinary shapes for an active that is
            # plainly alive and burning -- a `pct` with no `resets_at`, or one
            # already elapsed -- not unknowns. Reading all three as "unknown,
            # hold" pins the engine on a near-spent active for up to a full
            # window even when the peer is back within `RECOVERY_HORIZON_S`.
            # Requiring EITHER a known
            # active reset OR a peer inside that horizon keeps `isfinite`'s
            # intended release (a known active vs. an arbitrarily-far peer
            # still needs `isfinite`) while letting a near peer through
            # regardless of why the active's own reset reads `inf`.
            return (
                (
                    math.isfinite(active_recovery_ts)
                    or peer_recovery_ts - now <= RECOVERY_HORIZON_S
                )
                and peer_recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S
            )
        # Dominance over the ACTIVE, only reached once a real baseline is
        # confirmed to exist above -- a peer that was already miles ahead of
        # the active at departure (moved for a DIFFERENT reason -- e.g.
        # consume-first's reset ordering, not headroom) never "improves" on
        # its own baseline and would stall on self-improvement alone despite
        # dominating throughout.
        #
        # `active_headroom is None` means "we could not read the active this
        # tick" -- reachable through the consume-first two-phase commit,
        # which reassigns `active_headroom` from a fresh
        # refetch without re-classifying the trigger. That is a DIFFERENT
        # state from "readable, but does not dominate" and must not answer
        # the same way: fall back to the landing-eligible test the failover
        # branch above uses when IT has no baseline to compare against
        # either, rather than silently treating "unreadable" as "no
        # dominance".
        #
        # DEFENSIVE, not currently outcome-changing: measured exhaustively,
        # `active_headroom=None` on this path closes
        # BOTH of `_rank_candidates`'s gates before this leg is ever asked
        # (`_every_account_above_threshold` is False on a None active, and
        # the consume-first `active_reset_ts` gate is None too), so no
        # fleet shape has been found where this branch changes a `tick()`
        # outcome. Kept because the call IS reachable (confirmed via the
        # phase-2 refetch) and a future change to those gates could make it
        # live without anyone revisiting this function -- silently reading
        # None as "no dominance" would then be exactly the bug the
        # unreadable-active fallback was added for.
        # FLEET CHURN, dynamic only: a departure recorded with `leftTrigger`
        # in `CONSUME_FIRST_STRATEGIES` left for RESET ordering, not because
        # the barred account ran low — so it can dominate the account we
        # landed on from the moment we left (the docstring's own case), and
        # re-testing that same dominance here is not evidence of anything
        # having improved. Measured: a consume-first-style departure to a
        # sooner-resetting peer, then every following tick re-admitted the
        # barred account through this leg alone (its headroom never moved)
        # and the reset-ordering key sent the engine straight back,
        # ping-ponging on two accounts neither of which ever changed.
        # Skipped only for that recorded shape — an ordinary (headroom- or
        # at-limit-driven) departure keeps the leg, exactly as `best` and
        # `consume-first` still do; those are untouched by this gate.
        #
        # BUT the ping-pong this guards against is two accounts flapping on
        # a VOLUNTARY reset-ordering return, neither of which ever needed to
        # move. It is not evidence that a FORCED return is wrong: once the
        # active itself has burned down to the switch threshold, the engine
        # must land on whatever the strategy would actually pick, same as an
        # ordinary departure — hiding the best candidate here just delays
        # the correct switch by a tick or two of cooldown. `active_headroom`
        # and the active's line `thresholds[current]` are already in hand; no
        # new state.
        left_for_reset = (
            settings.strategy == "dynamic"
            and state.get("leftTrigger") in CONSUME_FIRST_STRATEGIES
        )
        active_at_threshold = (
            active_headroom is not None
            and active_headroom <= 100.0 - thresholds[current]
        )
        if active_at_threshold:
            room = _room_at(
                usage.get(barred), settings, self._models, thresholds[barred]
            )
            if room is not None and room >= settings.hysteresis_pct:
                return True
        if h is not None:
            if active_headroom is not None:
                if (
                    (not left_for_reset or active_at_threshold)
                    and h > active_headroom * HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT
                ):
                    return True
            elif not left_for_reset:
                peer = self._binding(
                    usage.get(barred), settings, thresholds[barred]
                )
                if peer is not None and not peer.over:
                    return True
        if (
            isinstance(left_headroom, (int, float))
            and h is not None
            and h >= min(left_headroom + SPENT_HEADROOM_PCT, 100.0)
        ):
            return True
        # `None` is the JSON-safe spelling of "unknown or already past", which
        # `_binding_recovery_ts` returns as `inf`: an account nobody can
        # schedule around. Moving off it onto a real reset IS the improvement.
        was = left_recovery if isinstance(left_recovery, (int, float)) else float("inf")
        return (
            _binding_recovery_ts(
                usage.get(barred),
                self._models,
                now,
                threshold=thresholds[barred],
                weekly_threshold=settings.weekly_threshold,
                scale=_ruler(settings),
            )
            < was - RECOVERY_HYSTERESIS_S
        )

    @staticmethod
    def _priority_ready(
        value: dict | str | None, headroom: float | None,
        settings: AutoSwitchSettings, threshold: float,
        models: Sequence[str],
    ) -> bool:
        """Priority rotation never lands at or above any configured line."""
        binding = _binding_at(value, settings, models, threshold)
        return (
            headroom is not None and headroom > 0
            and binding is not None and not binding.over
        )

    @staticmethod
    def _rank_priority_candidates(
        *, oauth_candidates: list[str],
        usage: dict[str, dict | str | None], headroom: dict[str, float | None],
        current: str, active_enabled: bool, settings: AutoSwitchSettings,
        now: float, thresholds: Mapping[str, float],
        policies: Mapping[str, AccountPolicy], models: Sequence[str],
    ) -> tuple[list[str], bool, float | None, bool]:
        """Highest usable tier, then earliest weekly reset, with stable ties.

        Pure snapshot ranking, also used after the pre-switch refresh. Unknown
        reset times sort last within a tier; an eligible active account wins
        equal keys, so changing usage alone cannot cause ping-pong. Unlike the
        existing strategies, even at-limit/failover never selects an account
        at its switch line. Priorities do not bypass eligibility checks.

        Returns the same four-tuple as ``_rank_candidates``; the last element
        is always False, since this ranking holds and polls rather than
        waiting on a recovery time. Static, with a module-level alias below,
        so the "Next best" panel ranks through it without an engine instance.
        """
        ready = AutoSwitchEngine._priority_ready

        def key(num: str) -> tuple[int, float]:
            reset = _seven_day_reset_ts(usage.get(num), now)
            return (-policies.get(num, AccountPolicy()).priority,
                    reset if reset is not None else float("inf"))

        active_key = (
            key(current)
            if active_enabled and ready(
                usage.get(current), headroom.get(current), settings,
                thresholds[current], models,
            ) else None
        )
        ordered = [
            num for num in oauth_candidates
            if ready(usage.get(num), headroom.get(num), settings, thresholds[num], models)
            and (active_key is None or key(num) < active_key)
        ]
        ordered.sort(key=key)  # Sequence order breaks candidate ties.
        return (
            ordered,
            any(headroom.get(num) is not None for num in oauth_candidates),
            _seven_day_reset_ts(usage.get(current), now),
            False,
        )

    def _stay_blind(
        self, binding: BindingWindow | None, entry: UsageEntry | None
    ) -> TickOutcome:
        """Keep a blind active account for want of a measured landing.
        Staying is the decision, not a block: nothing measured is better."""
        self._emit(
            NoSwitchEvent(
                reason="no-verified-target",
                detail=(
                    f"{_blind_detail(binding, entry)}; staying: no other "
                    "account has a recent reading with room to spare"
                ),
            )
        )
        return TickOutcome.NO_ACTION

    def _rank_verified_landings(
        self, *, oauth_candidates: list[str], entries: Mapping[str, UsageEntry],
        usage: dict[str, dict | str | None], headroom: dict[str, float | None],
        settings: AutoSwitchSettings, now: float,
        thresholds: Mapping[str, float], policies: Mapping[str, AccountPolicy],
    ) -> list[str]:
        """Where an ``active-stale`` move may land, best first.

        The move is made because the active account cannot be measured, so
        the landing has to be: a reading that is ``_reading_verified``, below
        every one of its own lines, with the hysteresis margin of room under
        each (the room a ``consume-first`` landing needs, for the same
        reason: the cooldown this move starts must not hold the engine on an
        account about to cross). Under ``dynamic`` the bar is its wall instead
        (``_wall_headroom``, as ``_rank_dynamic_candidates`` admits), since a
        fleet sits between its line and its wall by design and the cooldown
        yields at the wall. The active's stored number is not compared
        against, since it is the one figure here that is not a measurement.

        Ordered as the strategy orders a forced move: by tier then soonest
        weekly reset under ``priority-consume-first``, soonest weekly reset
        under ``consume-first``, ``dynamic`` and ``weekly-first``, else most
        headroom against the account's own lines.
        """
        dynamic = settings.strategy == "dynamic"
        by_reset = settings.strategy in (*CONSUME_FIRST_STRATEGIES, "weekly-first")
        by_tier = settings.strategy == "priority-consume-first"
        ranked: list[tuple[tuple, str]] = []
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None or h <= 0 or not _reading_verified(entries.get(num), now):
                continue
            if dynamic:
                if h <= _wall_headroom(thresholds.get(num)):
                    continue
            else:
                room = _room_at(usage.get(num), settings, self._models, thresholds[num])
                if room is None:
                    room = thresholds[num] - (100.0 - h)
                if room <= 0 or room < settings.hysteresis_pct:
                    continue
            binding = self._binding(usage.get(num), settings, thresholds[num])
            lh = binding.line_headroom if binding is not None else h
            reset = _seven_day_reset_ts(usage.get(num), now)
            soonest = reset if reset is not None else float("inf")
            if by_tier:
                key: tuple = (-policies.get(num, AccountPolicy()).priority, soonest)
            elif by_reset:
                key = (soonest, -lh)
            else:
                key = (-lh,)
            ranked.append((key, num))
        # List order (sequence order) breaks ties.
        ranked.sort(key=lambda t: t[0])
        return [num for _, num in ranked]

    def _rank_candidates(
        self,
        *,
        trigger: str,
        consume_first: bool,
        oauth_candidates: list[str],
        no_return: str | None,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        current: str,
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        # See `_no_return_account`: optional, defaulting to the global line
        # for every account, so a caller without per-account context behaves
        # exactly as this function did before per-account thresholds existed.
        thresholds: Mapping[str, float] | None = None,
    ) -> tuple[list[str], bool, float | None, bool]:
        """Rank on the configured model window, and once on 5h/7d alone if
        that leaves nothing AND the model window binds everywhere.

        A MODEL WINDOW IS NOT A BLACKOUT — ONLY where it binds everywhere.
        ``self._models`` folds a pinned model's scoped window into every
        headroom read, so a candidate whose ONLY over-bar window is that
        model is dropped as an unhealthy landing exactly like one that is
        genuinely spent on 5h/7d. When every candidate AND the active
        carry the same model bar, the ranking empties and the active
        account is stuck at the wall with 5h/7d room going unused, so the
        retry drops the model set and re-ranks on 5h/7d alone. But the
        model-gated pass can also empty because the active itself still
        has real model headroom and simply outranks every candidate on
        that axis (nothing wrong with staying put) — dropping the model
        set THERE moves the fleet onto a wall nothing forced it onto
        (measured). ``_model_window_binds_everywhere`` is what
        tells the two apart: it is false the moment ANY account, active
        included, is still open with the model folded in. A candidate
        blocked on 5h/7d as well stays blocked in the second pass too, so
        this is the whole rule, not half of one — a real blackout still
        comes back empty and the caller's existing blackout path is
        untouched.
        """
        kw = dict(
            trigger=trigger,
            consume_first=consume_first,
            oauth_candidates=oauth_candidates,
            no_return=no_return,
            usage=usage,
            current=current,
            settings=settings,
            now=now,
            thresholds=thresholds,
        )
        # THE PRIMARY PASS RANKS ON `headroom`, WHICH IS ALWAYS MODEL-GATED —
        # so `active_headroom` here must be too, even under `dynamic` where
        # the caller's copy was widened to the unmodeled 5h/7d value for
        # trigger classification (`_dynamic_active_headroom`, above). Passing
        # the widened value through mixed a margin between two different
        # axes: `h - active_headroom` compared a model-gated candidate to an
        # unmodeled active, understating the bar and admitting a candidate
        # the model-gated axis alone would have refused. `headroom.get
        # (current)` is that same widened value's PRE-widen input, so this is
        # a no-op for `best`/`consume-first` (never widened) and only changes
        # `dynamic`'s primary pass.
        ordered, any_known, active_reset_ts, waiting, _axis = self._rank_candidates_pass(
            models=self._models, headroom=headroom, active_headroom=headroom.get(current), **kw
        )
        if settings.strategy != "dynamic":
            return ordered, any_known, active_reset_ts, waiting
        result = (ordered, any_known, active_reset_ts, waiting)
        # `dynamic` ONLY. Any strategy with `self._models` set whose
        # model-gated pass empties re-ranked on 5h/7d alone and could move
        # there — including `best`/`consume-first`, which must never
        # re-target off a plain model-gated exhaustion the owner has not
        # asked either of them to look past.
        if (
            not ordered
            and self._models
            and _model_window_binds_everywhere(
                usage, self._models, settings.threshold,
                settings.weekly_threshold, thresholds,
            )
        ):
            fallback_headroom = _headroom_by_account(usage, ())
            fb = self._rank_candidates_pass(
                models=(),
                headroom=fallback_headroom,
                active_headroom=fallback_headroom.get(current),
                **kw,
            )
            if fb[0]:
                return fb[:4]
        return result

    @staticmethod
    def _rank_candidates_pass(
        *,
        models: Sequence[str],
        trigger: str,
        consume_first: bool,
        oauth_candidates: list[str],
        no_return: str | None,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        current: str,
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        reasons: dict[str, str] | None = None,
        entries: dict | None = None,
        thresholds: Mapping[str, float] | None = None,
    ) -> tuple[list[str], bool, float | None, bool, str | None]:
        """Filter and rank OAuth candidates for this tick's trigger, on one
        window set (``models``); pure, no state writes, called at most
        twice per tick by ``_rank_candidates`` (see its docstring), and by
        the "Next best" panel through the module-level ``rank_candidates_pass``
        alias below (a static method needs no engine instance) -- the panel
        gets the engine's own admission instead of a second, hand-matched
        copy of it. 5th element: the axis ``ordered`` sorted on, or
        ``None`` when nothing ranked -- read off, never re-derived.
        ``reasons``, when given, receives a short plain-words cause per
        dropped candidate (the panel's side channel); the engine passes none.
        ``thresholds`` is the per-account switch thresholds as a
        ``ThresholdMap`` (the engine's tick map), which the panel rebuilds from
        each row's ``policy.threshold``. ``.get(num, bar)`` reads an account
        without an override at the strategy's bar; ``thresholds[num]`` reads it
        at the global threshold.
        """
        reasons = {} if reasons is None else reasons
        if thresholds is None:
            thresholds = ThresholdMap({}, settings.threshold)
        # weekly-first is `best` with consume-first's ranking: the same
        # departure line, landing gates, hysteresis and escapes as `best`, but
        # a proactive move picks the eligible account whose weekly window
        # resets soonest, since its unused weekly quota is lost first.
        weekly_first = settings.strategy == "weekly-first"
        # consume-first ranks by soonest weekly reset; a proactive (below-
        # threshold) target must reset strictly sooner than where we are.
        active_reset_ts = (
            _seven_day_reset_ts(usage.get(current), now) if consume_first else None
        )
        # WHICH WINDOW BLOCKED US. `headroom` is `100 - max(all windows)`:
        # right for "is this account usable at all", wrong for "which account
        # best escapes the window that just blocked me". At-limit skips every
        # proactive gate, so the sort key is the only thing left choosing the
        # target. Read once here; used only by `dynamic`'s at-limit key.
        escape_label = (
            oauth.binding_window_label(usage.get(current), models)
            if trigger == "at-limit"
            else None
        )
        # THE BAR MOST ADMISSION/RANKING/LABEL DECISIONS BELOW READ:
        # under `dynamic` this is `proactive_switch_bar_pct`'s 97 (100 -
        # SPENT_HEADROOM_PCT), not `settings.threshold` (90) — the owner's
        # live case, account 4 at 7d 95%/headroom 5 with its reset hours
        # away, is exactly the headroom `dynamic` exists to spend before it
        # resets, not a blocked candidate. Every other strategy gets
        # `settings.threshold` back unchanged, so this is a no-op for them.
        # One exception below, `dynamic_self_walled`, deliberately keeps
        # `settings.threshold` -- see its own comment for why `bar` would
        # make that specific check always false.
        bar = proactive_switch_bar_pct(settings.strategy, settings.threshold)
        # The binding window under THIS snapshot's lines — the consume-first
        # phase-2 refetch hands in fresh `usage`, so nothing the trigger
        # computed is reused here. Each account is judged at its own bar (its
        # own switch threshold, else the strategy's), the weekly windows at
        # the weekly line when one is set.
        active_binding = _binding_at(
            usage.get(current), settings, models, thresholds.get(current, bar)
        )
        # Policy headroom against the active's own lines, for the hysteresis
        # gate and the sort keys below; raw when it reports no window.
        active_lh = (
            active_binding.line_headroom
            if active_binding is not None
            else active_headroom
        )
        # When NOTHING is under its lines — the active account and every
        # candidate each at or over its own switch lines — "land somewhere
        # healthy" has no answer, and holding out for one costs the user the
        # session. Sitting still means burning the active account to 100% and
        # taking a hard limit with a peer that still has room never tried. So
        # in that state the landing rule is dropped and every strategy ranks
        # by the most room left before a limit: RAW headroom, `100 - max pct`
        # over the 5h, 7d and configured per-model windows, whatever lines
        # they carry.
        #
        # Not by soonest reset. Ranking a nearly spent account ahead of one
        # with room because its window rolls over first lands on it at 98-99%,
        # where it hits its limit within a poll or two, and holds the active
        # there too while a peer that resets sooner is preferred to one with
        # real room. Measured over 32h of a 28-account fleet: every one of 18
        # switches onto a target already at 95% or more came through that
        # ranking. A reset only breaks an exact room tie. When every
        # candidate is exhausted nothing qualifies, and the all-exhausted
        # sleep wakes at the earliest reset, where that account has the most
        # room.
        #
        # Not by line headroom either. Past its lines an account's line
        # headroom is its room rescaled by how much room its line reserved,
        # so with per-account lines (global 90) a 96% account on a 95 line
        # scores 8 against an 85% account on an 80 line's 7.5, and the
        # ranking lands on the one four points from a hard limit: the failure
        # above, through a different door. Every account here has crossed the
        # lines that make line headroom meaningful, and the anti-flap margin
        # is raw (`_all_above_margin_met`), so the key is raw too, keeping
        # the filter and the sort on one axis. The cost is that a weekly point
        # counts the same as a five-hour one, though it is more work; the
        # engine has no exchange rate between windows, and a line is a policy
        # on when to leave, not a measure of capacity.
        #
        # Deliberately narrow. It engages only when every measured OAuth
        # candidate is at/over its own lines, so a single peer still under
        # them wins the normal way. A proactive move needs the active over
        # its lines too; the escapes leave whatever the active reads, and
        # failover cannot read it at all, so for them the candidates alone
        # decide.
        over_by_account = {
            num: _over_at(usage.get(num), settings, models, thresholds[num])
            for num in oauth_candidates
        }
        if trigger in ("at-limit", "failover", "weekly-capped"):
            all_above = _every_candidate_above_threshold(
                oauth_candidates, over_by_account
            )
        else:
            all_above = _every_account_above_threshold(
                oauth_candidates,
                over_by_account,
                _over_at(
                    usage.get(current),
                    settings,
                    models,
                    max(settings.threshold, thresholds.get(current, 0.0)),
                ),
            )
        # THE BINDING WINDOW, not the five-hour one. "About to stop answering"
        # is distance to the NEAREST wall, which is what `account_headroom`
        # already measures: an active two points from its WEEKLY limit walls
        # for a week, and under `--models` a pinned model's scoped window can
        # sit at 100 while the five-hour read still says 100 points free. Both
        # cases are invisible to a five-hour-only axis, and the candidate side
        # of this rule has always used `h`, so the two now ask one question.
        about_to_wall = _about_to_wall(active_headroom)
        # The most headroom any candidate with a READABLE row offers. Unknown
        # headrooms are skipped rather than counted as zero: a row we cannot
        # read is not evidence of an empty account (one sentinel row, an
        # expired token or a locked keychain, once parked the engine on the
        # account resetting LAST). The no-return bar is not filtered out: this
        # answers whether the FLEET has quota, not which account to move to.
        best_candidate_headroom = max(
            (h for h in map(headroom.get, oauth_candidates) if h is not None),
            default=0.0,
        )
        active_recovery_ts = (
            _binding_recovery_ts(
                usage.get(current),
                models,
                now,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=_ruler(settings),
            )
            if all_above
            else 0.0  # unread unless all_above; never a live sentinel
        )
        # AT-LIMIT WAITS ON A KNOWN RETURN WHEN NOTHING IS WORTH HAVING, and
        # only then. The escape skips the landing gate on purpose -- a blocked
        # account is worth leaving for a WORKING one -- so the room key is all
        # that is left choosing, and once no peer holds more than a sliver
        # that picks whoever holds the largest one. Reported upstream: a
        # 2-point account at 98% weekly won over an active bound only by a
        # five-hour window forty minutes from resetting, and `all-exhausted`
        # two minutes later named that same forty-minute reset.
        #
        # `SPENT_HEADROOM_PCT` is the discriminator, and the room ranking's own
        # noise floor: below it a headroom edge is under two poll intervals,
        # so the only question left is who returns first. Above it room keeps
        # deciding -- a 9-point peer really is somewhere to work while the
        # active waits out its window.
        #
        # NOT failover: there the active is dead or unreadable, so its
        # recovery time is not a quota fact anyone can wait for.
        dynamic_landing = settings.strategy == "dynamic"
        # ONE NAME FOR BOTH THE GATE AND THE KEY. Deliberately NOT narrowed for
        # `dynamic`: the `waiting` flag below reads it for every
        # strategy, including dynamic's own genuine at-limit blackouts.
        by_recovery_axis = (
            all_above
            and trigger == "at-limit"
            # A KNOWABLE RETURN FOR THE ACCOUNT WE ARE LEAVING, or there is
            # nothing to rank against. `_binding_recovery_ts` answers `inf` for
            # unknown AND for already past, so a fleet whose rows have gone
            # stale makes every recovery `inf` -- `inf >= inf -
            # RECOVERY_HYSTERESIS_S` then refuses every candidate, and no state
            # this branch can reach clears it. Waiting is only a choice when
            # something can say what for.
            and active_recovery_ts != float("inf")
            # ONLY THE CANDIDATE SIDE IS ASKED. The active's own headroom is
            # zero here: `at-limit` is set only when the active is at zero.
            and best_candidate_headroom <= SPENT_HEADROOM_PCT
        )
        # `dynamic`'s own landing bar (below) exists to keep a
        # PROACTIVE move off a still-walled candidate — it has no business
        # gating the at-limit escape, which is choosing WHERE to be stuck,
        # not whether to move at all. Scoped to exactly the case
        # `by_recovery_axis` carves out for every other strategy
        # (at-limit, all_above, a knowable return, nothing healthy to land
        # on): there `dynamic` takes the same wait gate and sort key as
        # `best`/`consume-first` do, below. Every other dynamic landing
        # decision (the bar itself, the proactive/all_above case) is
        # `dynamic`'s own.
        #
        # `about_to_wall` EARNS THE BYPASS; `by_recovery_axis` ALONE DOES
        # NOT. `by_recovery_axis`'s at-limit disjunct reads
        # `best_candidate_headroom` (the fleet's best offer), never the
        # ACTIVE's own headroom. So on the 5h/7d retry (the same "active
        # not `about_to_wall`" call `test_the_at_limit_arm_never_lands_on_
        # a_candidate_still_at_the_wall` covers) a fleet where every
        # candidate sits inside `SPENT_HEADROOM_PCT` makes
        # `by_recovery_axis` true while the active itself is not stuck,
        # and an escape gated on that alone would bypass the landing-health
        # gate onto a still-walled candidate the ordinary rule refuses
        # (`test_the_at_limit_escape_never_bypasses_the_landing_
        # bar_for_a_healthy_active`: active headroom 8, candidate headroom
        # 2). "Choosing WHERE to be stuck" presupposes the active IS
        # stuck.
        dynamic_at_limit_escape = dynamic_landing and about_to_wall and by_recovery_axis

        def most_room(num: str, h: float) -> tuple:
            # Most raw headroom, the binding window's reset breaking an exact
            # tie: the all-above key, and a consume-first escape's below its
            # room bar. Clamped at zero: `pct` is copied through unclamped, so
            # a spent candidate at 100.5 would lose to one at 100.0 on half a
            # point this module calls noise.
            return (-max(h, 0.0), _binding_recovery_ts(usage.get(num), models, now))

        qualifying: list[tuple[tuple, str]] = []
        key_axis: dict[str, str] = {}  # per candidate, set alongside its key
        tight_seen: set[bool] = set()  # whether each qualifier ranks behind on room
        any_known = False
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None:
                reasons[num] = _unreadable_reason(entries, num, now)
                continue
            any_known = True          # it EXISTS and is readable either way
            recovery_ts = (
                _binding_recovery_ts(
                    usage.get(num),
                    models,
                    now,
                    threshold=thresholds[num],
                    weekly_threshold=settings.weekly_threshold,
                    scale=_ruler(settings),
                )
                if all_above
                else 0.0
            )
            # This candidate's own line when it has one (see `thresholds`), so the
            # landing gate and the health tier below read the same number.
            cand_bar = thresholds.get(num, bar)
            if h <= 0:
                # SPENT IS NOT DISQUALIFYING WHEN NOTHING CAN SERVE. A limited
                # session is pinned to the account it was on -- Claude Code
                # rebuilds its client on 401/403 and socket errors, never on
                # 429 -- so the wall is coming either way and the only choice
                # left is which account to be behind.
                #
                # "NOTHING CAN SERVE" IS `best_candidate_headroom`, never
                # `all_above`: over the THRESHOLD still leaves a peer holding
                # real quota. `dynamic`'s escape key below ranks on the window
                # that blocked the ACTIVE, and `headroom_on_window` is only
                # safe there because usability was already decided -- so
                # admitting a spent candidate while a usable peer exists is
                # what breaks it.
                #
                # BOTH RETURNS MUST BE PROVABLE. `_binding_recovery_ts` answers
                # `inf` for unknown AND for already past, which are opposite
                # facts: an active whose reset has passed can return at any
                # moment and must not lose to a peer hours out.
                #
                # `all_above` FIRST, and it is what makes the rest safe to
                # read: it is False whenever the active is unmeasured, which is
                # the state `(active_headroom or 0.0)` cannot tell from a spent
                # one. This branch IS reached on failover -- the exhausted-fleet
                # exit is downstream of the ranking, not before it.
                #
                # NO TEST CAN KILL `all_above` ALONE, and that is measured
                # rather than missing: both recovery values are read as
                # `... if all_above else 0.0`, so with it gone the margin below
                # compares 0.0 to 0.0 and refuses anyway. Do not read a green
                # suite as permission to delete it -- a precondition belongs in
                # its guard, not in a sentinel two variables away.
                #
                # A CAPPED ACTIVE ASKS NO RECOVERY MARGIN: staying is the one
                # thing the cap forbids, so with every peer over its lines a
                # spent one is admitted whenever it returns (the all-above
                # key below orders them soonest return first).
                #
                # NEVER ON FAILOVER: the active was not read, so there is
                # no provable return to beat, and the 5h/7d retry's unmodeled
                # reading of a header-probe active can still show one.
                if not (
                    (all_above and trigger == "weekly-capped")
                    or (
                        all_above
                        and trigger != "failover"
                        and (active_headroom or 0.0) <= 0
                        and best_candidate_headroom <= SPENT_HEADROOM_PCT
                        and active_recovery_ts != float("inf")
                        and recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S
                    )
                ):
                    reasons[num] = "at its limit"
                    continue  # itself at its limit — never a target
            if num == no_return:
                reasons[num] = "just left"
                continue  # the account we just left; see _no_return_account
            binding = _binding_at(usage.get(num), settings, models, cand_bar)
            # Policy headroom against the candidate's own lines, and whether
            # any of them is reached; raw `h` / the single line when it
            # reports no window (a readable headroom rules that out).
            lh = binding.line_headroom if binding is not None else h
            # Points left before the candidate reaches the nearest of its own
            # lines, each window in its own points (`lines.line_room`); the
            # single line against raw `h` when it reports no window.
            room = _room_at(usage.get(num), settings, models, thresholds[num])
            if room is None:
                room = thresholds[num] - (100.0 - h)
            over = (
                binding.over
                if binding is not None
                else (100.0 - h) >= cand_bar
            )
            reset_ts = (
                _seven_day_reset_ts(usage.get(num), now)
                if consume_first or weekly_first
                else None
            )
            # A forced (proactive) move first prefers targets with the
            # hysteresis margin of room (#504). `dynamic` keeps its own bar and
            # keys, so for it this is False on every candidate and
            # orders nothing.
            tight = (
                not dynamic_landing
                and trigger == "proactive"
                and room < settings.hysteresis_pct
            )
            if (
                by_recovery_axis
                or trigger in ("proactive", *CONSUME_FIRST_STRATEGIES)
                or (trigger == "at-limit" and not about_to_wall)
            ):
                # Landing must be healthy: an account at/over any of its own
                # lines would re-trigger on the very next tick. At-limit and failover
                # are escapes that skip this whole block — any account with real
                # headroom beats a blocked or dead one. Failover's over-line candidates
                # with room were already cut at selection.
                #
                # AT-LIMIT ONLY WHEN `about_to_wall` IS FALSE ON THIS AXIS.
                # `about_to_wall` is axis-local (computed from the
                # `active_headroom` this very call was passed), so it is the
                # one signal that tells apart the two calls `_rank_candidates`
                # makes with the SAME trigger name: the model-gated pass where
                # at-limit's premise ("the active is genuinely blocked") holds,
                # and the 5h/7d retry where the active can easily hold real
                # headroom on this axis even though the model gate spent it.
                # The escape's landing-gate bypass is earned by the former, not
                # inherited by the latter — without this, the retry admitted
                # ANY readable candidate for an at-limit trigger unconditionally
                # (measured: a 3-account fleet at the same model bar switched
                # on every tick, `[2,1,2,1,...]`).
                # THE LANDING RULE (dynamic only): never admit a candidate
                # with no room on the axis this pass ranks by, even when
                # every account is above the threshold — UNLESS the active
                # itself is genuinely walled (`dynamic_at_limit_escape`):
                # there "recovers soonest" is not a future
                # optimisation, it is the only question left, the same one
                # `best`/`consume-first`'s own at-limit escape below already
                # answers on a spent active. The `all_above` escape below
                # exists so a proactive/at-limit trigger can still move when
                # nothing currently qualifies, but for a trigger OTHER than
                # a genuinely walled at-limit, a peer's return is a future
                # fact, and landing on it NOW moved the engine onto an
                # account that was ITSELF still blocked (measured live: a
                # proactive move onto an account whose own 5h was already at
                # the switch threshold, which the very next tick read as
                # `cooldown` while still blocked, and the tick after that had
                # burned worse). `best`/`consume-first` keep the escape
                # unchanged — this is additive, gated on the strategy AND on
                # `about_to_wall`, not the strategy alone.
                if over and not (
                    (all_above and not dynamic_landing) or dynamic_at_limit_escape
                ):
                    reasons[num] = "over the switch threshold"
                    continue
                if (all_above and not dynamic_landing) or dynamic_at_limit_escape:
                    # Checked before the strategies, because with nothing under
                    # its lines the strategy question is moot: consume-first
                    # exists to spend perishable WEEKLY quota, and every account
                    # here is about to be blocked on a window. Both strategies
                    # want the account with the most room, so both take this
                    # gate and the matching key below. (Ordering matters: `if
                    # consume_first` catching first filtered on weekly ordering
                    # while the key sorted on room, two different axes, and
                    # left consume-first users with no anti-flap guard at all.)
                    if by_recovery_axis:
                        # A sliver is worth moving to only if it comes back
                        # meaningfully sooner than the account we are on;
                        # otherwise wait. Room is noise here, so the margin
                        # on it is not asked: it would refuse a peer past a
                        # hundred percent (`h < 0`) the spent guard admitted.
                        if recovery_ts >= active_recovery_ts - RECOVERY_HYSTERESIS_S:
                            reasons[num] = "recovers no sooner"
                            continue
                    elif not _all_above_margin_met(h, active_headroom or 0.0):
                        reasons[num] = "headroom margin too small"
                        continue
                elif (
                    trigger in CONSUME_FIRST_STRATEGIES
                    or settings.strategy == "consume-first"
                ):
                    # Below the threshold (`trigger` itself is "consume-first"
                    # or "dynamic"): purely proactive on reset ordering, only
                    # move to accounts whose weekly window resets sooner than
                    # the active one.
                    #
                    # `consume-first` STRATEGY, any OTHER trigger (over-
                    # threshold `proactive`, or `at-limit` with the active not
                    # `about_to_wall`): admitted unconditionally, no reset
                    # comparison at all — this is `consume-first`'s BASE
                    # behaviour, kept exactly as it is: consume-first
                    # reads it with no anti-flap comparison, and a real
                    # anti-flap gate here needs its own
                    # change. `dynamic` does not get this: its own
                    # `proactive`/`at-limit` triggers fall to the hysteresis
                    # leg below instead, same as `best`.
                    #
                    # `_walled_may_take_any_room` GATED TO `dynamic_landing`.
                    # `trigger` is literally "consume-first" or "dynamic" only
                    # for the (non-dynamic) `consume-first` strategy below its
                    # threshold — `dynamic`'s own trigger classification
                    # (`_classify_dynamic_trigger`) never produces either
                    # string, so an ungated call here changed ONLY
                    # `consume-first`'s own admission (measured: a departure
                    # threshold above ~97 let a walled consume-first active
                    # take any real-headroom candidate regardless of reset
                    # order). `consume-first`'s behaviour is pinned
                    # byte-identical to base, so
                    # the escape is inert unless
                    # `dynamic_landing` — which, for the same reason, this
                    # branch never reaches (dynamic's triggers fall to the
                    # hysteresis leg above). Left named, not deleted, so a
                    # future change for `dynamic` has the mirror
                    # function ready rather than reinventing it.
                    if (
                        trigger in CONSUME_FIRST_STRATEGIES
                        and not (
                            dynamic_landing
                            and _walled_may_take_any_room(about_to_wall, h)
                        )
                        and (
                            reset_ts is None
                            or active_reset_ts is None
                            or reset_ts >= active_reset_ts
                        )
                    ):
                        reasons[num] = (
                            "weekly reset unknown"
                            if reset_ts is None or active_reset_ts is None
                            else "weekly reset not sooner"
                        )
                        continue
                    # ...and only with room to spend it: at least the hysteresis
                    # margin under every one of its lines. The move is
                    # opportunistic, and the cooldown it starts would hold auto on
                    # a target a few points short of its line while it crosses it
                    # and runs out (measured: 5h 85% under a 90 line, landed on,
                    # 92/93/99% held by cooldown, the session limit hit at 100%).
                    if trigger == "consume-first" and room < settings.hysteresis_pct:
                        reasons[num] = "too little room under its line"
                        continue
                elif active_headroom is not None:
                    # best, and also dynamic's `proactive` trigger (over
                    # threshold): the candidate must beat the active account
                    # by the full hysteresis margin (a one-way move like
                    # 99%→89% qualifies; near-line pairs can't flap back),
                    # measured in policy headroom (each window against its own
                    # line, see lines.py) so a 7d 93% candidate under a 97 line
                    # beats a 5h 95% active under 85 -- raw headroom (7 vs 5)
                    # would park on the account about to hit its limit.
                    # `active_headroom` is the axis THIS pass ranks by — the
                    # model-gated one on the primary call, `fallback_headroom
                    # [current]` on the 5h/7d retry — so a landing is always
                    # an improvement on the axis that admitted it.
                    if lh - active_lh < settings.hysteresis_pct:
                        reasons[num] = "headroom margin too small"
                        continue
            if all_above:
                # Every trigger, escapes included: at-limit and failover skip
                # the gate above, but an escape sorting by consume-first's
                # weekly key here lands on whichever spent account resets
                # first, and one sorting by line headroom on whichever sits on
                # the highest line. The reset breaks an exact room tie, where
                # sooner is plainly better than a lower slot number. It is the
                # reset of the window the room is measured on, the fullest one
                # (no lines passed), since its rollover is what gives the
                # account room again.
                #
                # Under the at-limit wait every peer holds a sliver at most, so
                # who returns first leads and room breaks the tie. `dynamic`
                # keeps its full-account tier in front: a FULL account (h <= 0) serves
                # nothing until it resets, one at 0 < h serves now.
                neg_room, reset = most_room(num, h)
                key: tuple = (
                    (dynamic_landing and h <= 0, reset, neg_room)
                    if by_recovery_axis
                    else (neg_room, reset)
                )
                key_axis[num] = "soonest to recover" if by_recovery_axis else "most headroom"
            elif consume_first and (trigger != "at-limit" or not dynamic_landing):
                # Soonest weekly reset first (unknown resets sort last), most
                # policy headroom breaks ties, then sequence order.
                #
                # A PREFERENCE ABOUT WHICH ACCOUNT TO BURN NEXT, so a `dynamic`
                # escape does not belong: `at-limit` is a stopped session, and
                # it ranks on the axis that blocked. The other strategies take
                # upstream's escape tier (#305) over this key instead. The
                # all-above states never reach this arm; they rank on room.
                #
                # TIERED, because `disabled-active` and `failover` reach this
                # arm with NO admission axis (both skip the landing gate), and
                # an untiered weekly key takes whichever quota perishes
                # soonest however little that account can serve.
                #
                # TWO TIERS AND NOT ONE. Servability and landing health are
                # different bars — `h > SPENT_HEADROOM_PCT` against
                # `h > 100 - bar` (`bar` is `proactive_switch_bar_pct`
                # -- `settings.threshold` itself for consume-first, fixed at
                # 97 for dynamic). Folded together, health hides servability
                # inside its own top level. Their order is immaterial and
                # needs no test: for consume-first, servable-but-unhealthy
                # needs a threshold under 97 and spent-but-healthy needs one
                # over it, so no ONE fleet can hold both; under dynamic the
                # two floors coincide by construction (`bar == 100 -
                # SPENT_HEADROOM_PCT`) and the tiers simply agree.
                key = (
                    tight,
                    *consume_first_rank_key(
                        usage.get(num), cand_bar, now, models,
                        weekly_threshold=settings.weekly_threshold,
                        scale=_ruler(settings),
                    ),
                )
                key_axis[num] = "soonest reset"
            elif weekly_first and trigger == "proactive":
                # Soonest weekly reset first (unknown resets sort last), most
                # policy headroom breaks ties, then sequence order. weekly-first
                # keeps `best`'s headroom order for the at-limit and failover
                # escapes, which may land on accounts over their lines.
                key = (tight, reset_ts if reset_ts is not None else float("inf"), -lh)
                key_axis[num] = "soonest reset"
            elif not dynamic_landing:
                # Upstream's escape order (#305): most line headroom, `over`
                # prepended below. The blocked-window axis is `dynamic`'s.
                key = (-lh,)
                key_axis[num] = "most headroom"
            else:
                # `dynamic`'s at-limit escape, on the axis that actually
                # blocked us. Falls back to `-lh` when the label is unknown
                # (usage without window data) or the candidate does not report
                # that window, so an account we cannot compare on the escape
                # axis is ordered by the binding number rather than dropped.
                #
                # THIS NUMBER ORDERS; IT DOES NOT DECIDE USABILITY. One clear
                # window says nothing about the rest, so the servability tier
                # goes first -- without it a peer with fifty points here and
                # one overall wins, walls on the next request, and the tick
                # after pays a second swap. A spent candidate never reaches
                # this arm: the spent guard admits one only under `all_above`,
                # which ranks on room above.
                #
                # Clamped so a window past 100 does not outrank 100.0 on half a
                # point this module calls noise.
                escape_h = (
                    oauth.headroom_on_window(
                        usage.get(num), escape_label, models
                    )
                    if escape_label
                    else None
                )
                # SERVABILITY TIERS IT, because `escape_h` orders and does not
                # decide usability: the bar it is paired with is `h > 0`, so a
                # peer with fifty points on the blocked window and ONE on its
                # weekly outranks one holding forty on both, walls on the next
                # request, and the tick after pays a second swap to correct it.
                # `SPENT_HEADROOM_PCT` is the module's own "can this serve".
                #
                # `dynamic` ONLY (never excluded, only re-ranked, so a true
                # emergency where nothing clears the threshold still lands
                # somewhere): `escape_h` ranks by the axis that blocked the
                # ACTIVE, not this candidate's OWN worst window, so a peer
                # that is itself over `settings.threshold` on a different
                # axis (its own 5h, say) can outrank one with real headroom
                # everywhere purely because it happens to be clear on the
                # window the active is walled on -- landing there re-triggers
                # the very next tick (measured live: a
                # Fable-100 active passed over a Fable-89/5h-40/7d-65
                # candidate for a Fable-10/5h-91 one).
                #
                # DELIBERATELY THE ACCOUNT'S OWN LINE (`settings.threshold`
                # when it has none), NOT `bar`.
                # `bar == 100 - SPENT_HEADROOM_PCT` for dynamic exactly, so
                # `h > SPENT_HEADROOM_PCT and (100.0 - h) >= bar` would read
                # `h > 3 and h <= 3` -- always false, silently disabling
                # this demotion for every dynamic fleet (measured: it
                # stopped catching the Fable-10/5h-91 case above).
                #
                # This does reach real dynamic fleets -- `at-limit` excludes
                # itself from the reset-ordered `consume_first_rank_key` arm
                # above (`trigger != "at-limit"`), so an at-limit tick that
                # is not `all_above` (which ranks on room) lands here, and a
                # candidate with h in (3, 10] (91%
                # on its own binding window, say) is demoted by THIS check.
                # Not a "which candidate is blocked" decision either way --
                # it only re-ranks within an already-admitted escape set --
                # so it keeps the account's own line.
                # `h > SPENT_HEADROOM_PCT` not asked here: the tier below
                # checks `h <= SPENT_HEADROOM_PCT` FIRST, so this is only
                # ever consulted once that has already failed.
                dynamic_self_walled = _over_at(
                    usage.get(num), settings, models, thresholds[num]
                )
                # THREE TIERS, NOT TWO. Folding "genuinely unservable" (h <=
                # SPENT_HEADROOM_PCT) and "self-walled but has real spare
                # headroom" (`dynamic_self_walled`) into one tier let a
                # candidate with almost nothing left (h=1, say) beat one
                # with a real margin (h=5, self-walled only because its OWN
                # binding window happens to read high) purely on `escape_h`
                # magnitude -- measured: a 1-point weekly account outranking
                # a 5-point one because the 1-point account's escape axis
                # read cleaner. Self-walled is worse than open but still
                # better than actually dying.
                key = (
                    (
                        2 if h <= SPENT_HEADROOM_PCT
                        else 1 if dynamic_self_walled
                        else 0
                    ),
                    -max(escape_h if escape_h is not None else lh, 0.0),
                )
                key_axis[num] = "at-limit escape" if escape_h is not None else "most headroom"
            if (
                not dynamic_landing
                and trigger in ("at-limit", "failover")
                and not all_above
            ):
                # Escapes skip the landing gate on purpose (any account with
                # real headroom beats a dead one) but must still prefer a target
                # that can keep working, and one below its lines first: ranking
                # by weekly reset alone escaped onto an account at Fable 94% of
                # a 90 line while one at 1% / 3% was free (#305), and a target
                # over a line is left again at the next cooldown.
                if not consume_first:
                    # best's key is already headroom; a room bar on top would
                    # let a tenth of a point of room outrank points of headroom.
                    key = (over, *key)
                elif not over and room >= settings.hysteresis_pct:
                    # Room to spare, the hysteresis margin under every line:
                    # safe to spend the soonest weekly reset first.
                    key = (0, *key)
                else:
                    # Without it the reset order would take 7d 97.9% under a 98 line
                    # over 44%. Most raw headroom instead, as when nothing is
                    # under its lines (all_above, above), under-line first.
                    key = (1, over, *most_room(num, h))
                    key_axis[num] = "most headroom"
                    tight = True  # behind the roomy ones on room, as a tight forced move is
            qualifying.append((key, num))
            tight_seen.add(tight)
        # Ascending by the strategy's key; list order (sequence order) breaks ties.
        qualifying.sort(key=lambda t: t[0])
        ordered = [num for _, num in qualifying]
        axis = key_axis.get(ordered[0]) if ordered else None  # winner's own axis
        if axis == "soonest reset" and len(tight_seen) > 1:
            # Room ranks ahead of the reset here, so a roomy winner beat a sooner one on room.
            axis = "room under its line, then soonest reset"
        # EVERY CANDIDATE READABLE, not merely one of them holding room. A
        # row we could not read may be a healthy account, and announcing a
        # reset over it claims a fleet nobody measured.
        #
        # A `best_candidate_headroom > 0` conjunct stood here and could not
        # change any outcome. Under the readability requirement no row is
        # skipped, so it says `max(headroom) > 0`, which is exactly
        # `not truly_exhausted` -- and the sole consumer already requires
        # that before it reads this value, so the one state the conjunct
        # decided differently is one the consumer skips either way.
        waiting = bool(
            trigger == "at-limit" and by_recovery_axis and not ordered
            and all(headroom.get(n) is not None for n in oauth_candidates)
        )
        return ordered, any_known, active_reset_ts, waiting, axis

    # -- adaptive usage scheduling ---------------------------------------------

    def _collect_scheduled_usage(
        self,
        current: str,
        quarantined: set[str] = frozenset(),
        *,
        threshold: float | None = None,
        weekly_threshold: float | None = None,
        weekly_cap: float | None = None,
        departure_wall: Callable[
            [dict, dict[str, dict | str | None], float], float
        ] | None = None,
    ) -> tuple[dict, dict[str, dict | str | None], dict[str, float | None]]:
        """Two-phase usage collection with an O(1) baseline.

        Phase A fetches the active account (when its persisted poll plan says
        it is due — poll_policy's urgent mode is what tightens that cadence
        near the band) plus ONE due candidate (the one with the stalest data
        — never-fetched first, then oldest fetch); everyone else is served
        from the usage store. Phase B refetches ALL candidates and recomputes
        before any switch decision when a switch could be near: one of the
        active account's windows within ``ESCALATION_MARGIN_PCT`` of its own
        switch line, or active usage unknown (failover must not run on stale
        candidate data). Not while the active account is blind below its
        lines (``_active_reading_blind``): its reading cannot move, and the
        tick reads the landings itself once it may leave. Under ``dynamic`` the
        line is the wall the tick leaves by (``departure_wall``, asked on this
        first read: the primary's is a point wide); without it the engine's
        ``_active_wall`` stands.
        At-limit, proactive, and ordinary unknown-usage failover selection
        never runs on the pre-escalation snapshot — those triggers imply the
        escalation condition. ``disabled-active`` does not imply it (a disabled
        active can read comfortably below the band), so it is named explicitly
        in ``escalate`` below rather than arriving through a headroom condition (the deliberate exception: an owned-and-expired
        active is excluded above, so a post-idle-hold failover can run
        without escalating). The consume-first trigger can fire outside the
        escalation band, so it instead decides *provisionally* on the stored
        snapshot and, only when a switch would fire, re-runs an escalated
        collection and re-verifies the choice in ``_tick_inner`` (two-phase
        commit), plus a per-target ``UsageEntry.fresh`` gate before
        performing.

        Stalest-first needs no rotation cursor: it reads the persisted store,
        so the loop and cron-driven ``--once`` runs schedule identically.
        Backoff (``backoffUntil``) is enforced by the collector even for the
        active account — a Retry-After must never be defeated — and during an
        idle-hold no candidate is polled at all (slow crawl for everything).
        Adapted cadences are persisted by the collector itself after each
        fetch (shared with every other surface), not by the engine.

        Returns ``(entries, usage, headroom)`` where ``usage`` carries
        decision values and ``headroom`` the derived headroom per account.
        """
        now = self.clock()
        # Quarantined accounts can never be switch targets, so spending the
        # single alternate poll slot (or an escalation fetch) on one is wasted.
        candidates = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n != current and n not in quarantined
        ]

        pre = self.switcher.usage_entries_by_account(fetch=set())
        plan: set[str] = set()
        active_pre = pre.get(current)
        # The active account is nominated when never fetched, poll-due per its
        # persisted plan, or (no plan yet) past the normal cadence floor. The
        # collector's reserve() honors due-ness even inside the serve TTL, so
        # an urgent plan (60s while burning near the band) actually fetches.
        # A candidate-style plan (slower than any active plan can be) left
        # over from a role change the switcher never saw (e.g. a manual
        # login) is overridden past the active age cap. Exhausted accounts
        # carry their own bounded plan and become due normally.
        stale_candidate_plan = (
            active_pre is not None
            and active_pre.age_s is not None
            and active_pre.age_s >= poll_policy.ACTIVE_MAX_INTERVAL_S
            and (active_pre.poll_interval_s or 0.0)
            > poll_policy.ACTIVE_MAX_INTERVAL_S
            and (binding_pct(active_pre.last_good, self._models) or 0.0) < 100.0
        )
        overslept_plan = (
            active_pre is not None
            and plan_oversleeps_interval(active_pre, now)
        )
        if (
            active_pre is None
            or active_pre.age_s is None
            or stale_candidate_plan
            or overslept_plan
            or (
                active_pre.next_poll_at is not None
                and now >= active_pre.next_poll_at
            )
            or (
                active_pre.next_poll_at is None
                and active_pre.age_s >= poll_policy.MIN_INTERVAL_S
            )
        ):
            plan.add(current)
        if self._idle_hold_since is None:
            pick = due_candidate(candidates, pre, now)
            if pick is None:
                disabled = [
                    n
                    for n in self.switcher.disabled_account_numbers()
                    if n != current and n not in quarantined
                ]
                pick = due_candidate(disabled, pre, now)
            if pick is not None:
                plan.add(pick)
        # A STOPPED ENGINE ISSUES NO FETCHES, and an entry gate is not enough:
        # `stop()` returns while a worker is parked in an emit (the exemption
        # that keeps the TUI from deadlocking), and that worker then wakes and
        # runs on — including the path that POSTs one-time refresh grants,
        # spent for a successor that already owns the lock. This method has
        # three fetch sites, so the gate sits at each; the `fetch=set()` reads
        # touch no network and stay.
        if self._stop.is_set():
            raise _EngineStopped()
        entries = self.switcher.usage_entries_by_account(
            fetch=plan,
            # A candidate-style plan on the active slot is deliberately
            # overridden after the active age cap; every other baseline
            # nomination preserves a valid future plan under the store lock.
            scheduled=not stale_candidate_plan,
        )
        usage = {num: entry.decision_value() for num, entry in entries.items()}

        active_value = usage.get(current)
        active_headroom = oauth.account_headroom(
            active_value if isinstance(active_value, dict) else None, self._models
        )
        # The caller's tick-snapshotted lines, so one tick fetches and decides
        # on the same values even if apply_threshold() lands mid-tick. No
        # threshold means "the engine's own" for BOTH lines: None is a legal
        # weekly value, so it cannot mean "not passed".
        if threshold is None:
            threshold = self.settings.threshold
            weekly_threshold = self.settings.weekly_threshold
        # Any window of the active within the margin of ITS OWN line: a 5h
        # window closing on its line under a flat, higher weekly window is a
        # switch that is near, whatever the binding max says. With one line
        # this is exactly "binding utilization within the margin".
        active_windows = list(
            oauth.relevant_windows(
                active_value if isinstance(active_value, dict) else None, self._models
            )
        )
        near_a_line = any(
            pct >= window_line(label, threshold, weekly_threshold) - ESCALATION_MARGIN_PCT
            for label, pct, _ in active_windows
        )
        # A blind active below its lines is waiting out its count, on a
        # reading that cannot move. The tick reads the landings itself once
        # it may leave (`_tick_inner`), so refreshing every peer on each
        # waiting tick would only spend their request budgets.
        blind = _active_reading_blind(entries.get(current), now)
        if self.settings.strategy == "dynamic":
            # Leaves at its wall or its weekly cap, as `_tick_inner` does. A
            # waiting collector escalates nothing, so this first read is the one
            # the tick decides on and the wall asked of it is the tick's own.
            wall = (
                departure_wall(entries, usage, now)
                if blind and departure_wall is not None
                else self._active_wall
            )
            at_a_line = (
                active_headroom is not None and _about_to_wall(active_headroom, wall)
            ) or weekly_capped(weekly_cap, active_value) is not None
        else:
            at_a_line = any(
                pct >= window_line(label, threshold, weekly_threshold)
                for label, pct, _ in active_windows
            )
        waiting_blind = blind and not at_a_line
        escalate = bool(candidates) and (
            # A disabled active switches on ANY headroom, including one well
            # below the band, which satisfies neither leg below — without this
            # the choice runs on candidate rows up to CANDIDATE_MAX_INTERVAL_S
            # old, i.e. onto an account it never fetched that tick.
            self.switcher.is_account_disabled(current)
            or (
                not waiting_blind
                and (
                    (active_headroom is None and active_value != USAGE_TOKEN_EXPIRED)
                    or (active_headroom is not None and near_a_line)
                )
            )
        )
        if escalate:
            escalation_fetch = {current, *candidates}
            # Escalation may beat ordinary candidate plans to obtain a fresh
            # switch decision, but a decision-trusted exhausted row cannot be
            # a target. Preserve any wider post-429 plan instead of refetching
            # that token at the bounded all-exhausted wake cadence.
            for num in tuple(escalation_fetch):
                entry = entries.get(num)
                value = usage.get(num)
                planned_headroom = oauth.account_headroom(
                    value if isinstance(value, dict) else None, self._models
                )
                if (
                    entry is not None
                    and entry.next_poll_at is not None
                    and now < entry.next_poll_at
                    and (entry.poll_interval_s or 0.0)
                    > poll_policy.EXHAUSTED_INTERVAL_S
                    and planned_headroom is not None
                    and planned_headroom <= 0
                ):
                    escalation_fetch.remove(num)
            if self._stop.is_set():
                raise _EngineStopped()   # see the note above the plan fetch
            entries = self.switcher.usage_entries_by_account(
                fetch=escalation_fetch
            )
            usage = {num: entry.decision_value() for num, entry in entries.items()}

        headroom = _headroom_by_account(usage, self._models)
        return entries, usage, headroom

    def _perform(
        self,
        number: str,
        email: str,
        trigger: str,
        left: tuple[float | None, float],
        logged_trigger: str | None = None,
        *,
        decided_on: str,
    ) -> TickOutcome:
        # `decided_on` is the active account this tick judged.
        # `trigger` keys every gate here and the recorded `leftTrigger`;
        # `logged_trigger`, when given, is only what the SwitchEvent names.
        # ASK `_stop`, NOT `dry_run`. `stop()` sets `dry_run = True` so the
        # badge cannot read " LIVE " for a dead engine; that is a DISPLAY
        # fact, and reading it here as "the user asked for dry-run" makes a
        # stopped engine take the dry-run branch and return SWITCHED — exit 0
        # to a cron wrapper for a switch that never happened. At the top of
        # `_perform`, not at its two call sites, because guarding call sites
        # is how the next one gets missed.
        if self._stop.is_set():
            raise _EngineStopped()
        if self.dry_run:
            current = self.switcher.current_account_number()
            current_email = self.switcher.account_email(current) if current else ""
            self._emit(
                SwitchEvent(
                    trigger=logged_trigger or trigger,
                    from_ref=_ref(current, current_email) if current else None,
                    to_ref=_ref(number, email),
                    dry_run=True,
                )
            )
            # DEMOTED IS NOT DRY-RUN. `__init__` sets `dry_run` when another
            # engine holds the LIVE lock, collapsing "show me what would
            # happen" onto "this process is not the one that acts". A demoted
            # `--once` returning 0 tells a cron wrapper it switched accounts
            # while the active one is untouched. It took no action; say so.
            return (
                TickOutcome.NO_ACTION
                if self.demoted_from_live
                else TickOutcome.SWITCHED
            )

        # Hold the state lock across the whole recheck -> switch -> record
        # sequence so two concurrent engines (loop + cron --once) make one
        # serialized decision: the loser re-reads the winner's lastSwitchAt
        # and backs off instead of double-switching. No deadlock cycle: the
        # switch path (cswap FileLock + Claude Code locks) never takes the
        # state lock, except for a hand caller's `manual_source` record
        # (`record_manual_switch`), which the engine never passes.
        with self._state_lock():
            state = self._read_state()
            # `left[0]` is the tick's own widened `active_headroom`, taken
            # from the same pass the ranking decided on — the recheck must
            # yield to the wall on the SAME reading the gate above did, or
            # the bypass is undone here under the lock.
            if (
                trigger in _COOLDOWN_GATED_TRIGGERS
                and not _cooldown_yields_to_the_wall(
                    self.settings.strategy, left[0], self._active_wall
                )
                and self._in_cooldown(state)
            ):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION

            # A switch made while this tick read usage (by hand, the pin's, a
            # login) stands: the decision was about another account.
            if self.switcher.current_account_number() != decided_on:
                self._emit(
                    NoSwitchEvent(
                        reason="active-changed",
                        detail="the active account changed while this check ran",
                    )
                )
                return TickOutcome.NO_ACTION

            # A stopped engine must not act: `stop()` only asks the loop to
            # exit, a tick in flight runs on, and every caller builds the
            # successor right after. Tested under the state lock, so the
            # successor cannot switch between this test and ours.
            # ARMED BEFORE THE `_stop` TEST. A signal handler runs inside the
            # frame it interrupts, so a SIGTERM between the two statements
            # would see `own_tick=True, _switch_in_flight=False` and take
            # `stop()`'s immediate-release path, freeing LIVE mid-rewrite.
            # Arming first leaves only a "flagged but not yet switching"
            # window, where deferring is harmless — the `finally` runs anyway.
            self._switch_in_flight = True
            try:
                if self._stop.is_set():
                    raise _EngineStopped()

                result = self.switcher.switch_to(number, json_output=True)
            finally:
                self._switch_in_flight = False
                if self._release_pending:
                    # A `stop()` arrived on this thread mid-switch and deferred
                    # its release to here. Same thread, so no lock needed.
                    self._release_pending = False
                    self._release_live()
            if not result or not result.get("switched"):
                self._emit(
                    NoSwitchEvent(
                        reason="already-active",
                        detail=(result or {}).get("reason", ""),
                    )
                )
                return TickOutcome.NO_ACTION

            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = number
            # WHERE we came from, so the next tick can refuse to undo this,
            # and WHAT IT LOOKED LIKE, so that refusal has a release that burn
            # cannot fake. See `_left_account_recovered` for why the present
            # state alone cannot supply one. `inf` is stored as null: it is not
            # portable JSON, and every other reader of this file would have to
            # learn about it.
            state["lastSwitchFrom"] = (result.get("from") or {}).get("number")
            state["leftHeadroom"], recovery = left
            state["leftRecoveryAt"] = None if recovery == float("inf") else recovery
            # A `consume-first` phase-2 refetch can write the SAME (None,
            # None) shape a `failover` departure writes, whenever the
            # refetched active row has a `pct` but is otherwise unmeasurable
            # in the same tick its weekly reset is known --
            # `account_headroom` needs a numeric `pct`, `_seven_day_reset_ts`
            # needs only `resets_at`. Inferring the trigger from the two
            # nulls then runs the wrong legs. Record it directly so the
            # reader never has to guess.
            state["leftTrigger"] = trigger
            # What the pin reads (`last_engine_switch`); `leftTrigger` stays the gate's.
            state["lastSwitchTrigger"] = logged_trigger or trigger
            # Per-account "last touched" epoch: the outgoing account
            # (so a LATER tick can tell its cache has gone cold) and the
            # incoming one (`number`, so alternation's chunk timer knows
            # when we arrived here). One dict serves both purposes and keeps
            # one entry per account, where the `lastSwitchAt` scalar above
            # holds only the MOST RECENT switch and so no other account's
            # own time. `dynamic` only reads it, but every
            # strategy writes it (cheap, and a later `dynamic` switch needs
            # the history from before it was ever selected).
            last_active_at = state.get("lastActiveAt")
            last_active_at = dict(last_active_at) if isinstance(last_active_at, dict) else {}
            if state["lastSwitchFrom"] is not None:
                last_active_at[str(state["lastSwitchFrom"])] = state["lastSwitchAt"]
            last_active_at[str(number)] = state["lastSwitchAt"]
            state["lastActiveAt"] = last_active_at
            atomic_write_json(self.state_path, state)

        warnings = list(result.get("warnings", []))
        # A SWITCH CHANGES THE DEFAULT LOGIN AND NOTHING ELSE. A session-mode
        # instance runs with CLAUDE_CONFIG_DIR on its own profile, so the
        # account it authenticates as cannot be moved from out here: escaping
        # a limit helps the NEXT session and leaves that one as blocked as it
        # was. `_freshen_target` asks about live sessions on the slot being
        # switched TO; this asks about the one being LEFT, which is the
        # session that is actually stuck. The switch is still right, and
        # the warning names what it cannot reach.
        departing = result.get("from") or {}
        dep_num, dep_email = departing.get("number"), departing.get("email")
        if dep_num and dep_email:
            try:
                pids = self.switcher.live_session_pids_for(str(dep_num), dep_email)
            except Exception:  # noqa: BLE001 — a warning must never fail a switch
                pids = []
            if pids:
                warnings.append(
                    f"session-mode instance(s) still running on account "
                    f"{dep_num}: {', '.join(str(p) for p in pids)} — a switch "
                    f"moves the default login only, so those keep using "
                    f"account {dep_num} until they exit and re-run `cswap run`"
                )
        self._emit(
            SwitchEvent(
                trigger=logged_trigger or trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=warnings,
            )
        )
        return TickOutcome.SWITCHED

    # -- helpers --------------------------------------------------------------

    def _binding(
        self,
        value: dict | str | None,
        settings: AutoSwitchSettings,
        threshold: float | None = None,
        *,
        models: Sequence[str] | None = None,
    ) -> BindingWindow | None:
        """The window binding this account under the tick's lines (see
        ``_binding_at``), or None when it reports no window. Reads
        ``models`` (default ``self._models``) and the ``settings`` it is
        handed, never ``self.settings``: a tick snapshots its settings once,
        and the ranking helpers are exercised directly on bare engines."""
        return _binding_at(
            value, settings, self._models if models is None else models, threshold
        )

    def _in_cooldown(self, state: dict) -> bool:
        """Time-gate a rapid re-switch.

        A model-headroom-based exemption lived here briefly:
        exempt a WALLED active (``h <= 0`` on ``self._models``) from the
        full ``cooldown_seconds``. Reverted — `h <= 0` on that axis is the
        same predicate that already classifies `at-limit`
        (`_classify_dynamic_trigger`), and `at-limit` is not in
        `_COOLDOWN_GATED_TRIGGERS`, so no caller this exemption was meant
        to help ever reaches it: the roster it was written for bypasses
        cooldown structurally, before `_in_cooldown` is even called. Where
        it WAS reachable, it fired on the wrong signal — its own fresh,
        unwidened store read could show `h <= 0` even after
        `_dynamic_active_headroom` had already widened the tick's own
        `active_headroom` and ruled the active NOT walled, so a widened
        `proactive` tick bypassed cooldown on every tick regardless. The
        real defect this was chasing (over-trigger holding a walled active)
        is real but unresolved here — a candidate-aware re-key would need
        to run after candidate selection, downstream of this call site, not
        a small change to this function.
        """
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)):
            return False
        return (self.clock() - last) < self.settings.cooldown_seconds

    def _track_burn(
        self,
        saved: object,
        usage: Mapping[str, dict | str | None],
        entries: Mapping[str, UsageEntry],
        now: float,
    ) -> dict:
        """``saved`` with this tick's 7d readings (`_burn_record`), stored for the
        next tick. The record only advises the walk, so a failed write is logged and
        the tick goes on with it."""
        levels = {
            num: pcts["7d"]
            for num, value in usage.items()
            if "7d" in (pcts := _window_pcts(value if isinstance(value, dict) else None, ()))
        }
        plans = {num: getattr(entry, "plan", None) for num, entry in entries.items()}
        read_at = {
            num: entry.fetched_at
            for num, entry in entries.items()
            if entry.fetched_at is not None
        }
        record = _burn_record(saved, levels, read_at, plans, now)
        try:
            self._mutate_state(lambda state: state.__setitem__("burn", record))
        except (OSError, LockError):
            _logger.warning("could not store the burn record", exc_info=True)
        return record

    def _store_drain(
        self, saved: object, taken_back: dict[str, float] | None, now: float | None
    ) -> None:
        """Keep the drain latch for the next tick and the "Next best" panel, without
        the windows that have reset; the key is there only while draining is armed.
        Written on a change only, and a failed write is logged."""
        if taken_back is not None:
            taken_back = {n: reset for n, reset in taken_back.items() if reset > now}
        if taken_back == saved:
            return

        def store(state: dict) -> None:
            if taken_back is None:
                state.pop("drain", None)
            else:
                state["drain"] = taken_back

        try:
            self._mutate_state(store)
        except (OSError, LockError):
            _logger.warning("could not store the drain latch", exc_info=True)

    def _step_alternation(
        self,
        *,
        state: dict,
        usage: dict[str, dict | str | None],
        current: str,
        since: float | None,
        now: float,
        settings: AutoSwitchSettings,
        warm_ordered: Sequence[str],
        cold_ordered: Sequence[str],
        ranked: Sequence[str],
        floor_headroom: dict[str, float | None],
        active_headroom: float,
        cold_cost: Callable[[str], float],
    ) -> tuple[list[str], bool]:
        """`dynamic`'s percent step: ``(ordered, ready)``, the targets a
        rotation may land on and whether it should happen now.

        The step is measured on the active's 5h/7d windows (the replay's
        binding window; a model window gates a landing, it does not time a
        stay). Warm and cold candidates compete in ONE list (``ranked``, from
        `_rotation_order`); a candidate must keep ``step + SPENT`` points
        after the landing's re-write is charged to it (cold only), the replay's
        ``h >= step + SPENT + landing %``. NOT shipped: the replay's "landing
        under 1% of its larger window" veto, which needs the prefix size the
        engine cannot see; the replay finds it never binds (B=1 and B=100 give
        the same rows).

        PLANNED FORCED LANDING (the order's requirement 1, which the replay's
        PLAN knob did not meet): when the warm set's room (the active's and
        every warm candidate's headroom above the wall) falls under what the
        next forced move needs, ``step + SPENT``, the top ranked cold landing that
        keeps ``step + SPENT`` after its re-write, and more than the active has,
        is taken NOW, while the prefix is smallest, at most once per dwell.
        """
        levels = _window_pcts(usage.get(current), ())
        if not levels:
            return [], False
        saved = self._stay if self.dry_run else state.get("alternation")
        track = _stay_progress(saved, current, since, levels)
        if track != saved:
            self._stay = track
            if not self.dry_run:
                self._mutate_state(lambda st: st.__setitem__("alternation", track))
        step = settings.alternation_chunk_pct
        need = step + SPENT_HEADROOM_PCT
        cold = set(cold_ordered)
        dwell = settings.alternation_chunk_seconds
        h = {n: floor_headroom.get(n) or 0.0 for n in (*warm_ordered, *cold_ordered)}

        def room(n: str) -> float:
            return h[n] - (cold_cost(n) if n in cold else 0.0)

        if _step_due(track, max(levels.values()), now, since, step, dwell):
            return _step_admissible(ranked, floor_headroom, cold, cold_cost, settings), True
        if since is None or now - since < dwell:
            return [], False
        warm_room = max(active_headroom - SPENT_HEADROOM_PCT, 0.0) + sum(
            max(h[n] - SPENT_HEADROOM_PCT, 0.0) for n in warm_ordered
        )
        if warm_room >= need:
            return [], False
        # Only where the landing leaves a step's worth of room and more than
        # staying has: a sliver after the re-write just moves the wall (and pays
        # the rewrite twice).
        return [
            n for n in ranked if n in cold and room(n) >= need and room(n) > active_headroom
        ], True

    def _check_model_names(
        self, quarantined: set[str], usage: dict[str, dict | str | None]
    ) -> None:
        """One-shot ``autoswitch.model`` typo guard.

        A configured name that no account reports means the filter looks
        active while gating nothing. That's only provable once every
        relevant oauth account has readable usage this tick — adaptive
        polling legitimately leaves gaps before that — and never worth a
        forced refresh of its own.
        """
        wanted = {m.lower(): m for m in self._models if m.lower() != "all"}
        if not wanted:
            self._model_check_done = True  # bare "all" needs no name match
            return
        relevant = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n not in quarantined
            and self.switcher.account_kind_for(n) != "api_key"
        ]
        values = [usage.get(n) for n in relevant]
        readable = [v for v in values if isinstance(v, dict)]
        if not readable or len(readable) != len(values):
            return  # not every account observed yet — re-check next tick
        seen = {
            s["name"].lower()
            for v in readable
            for s in (v.get("scoped") or [])
            if isinstance(s, dict) and isinstance(s.get("name"), str)
        }
        self._model_check_done = True
        missing = [name for low, name in wanted.items() if low not in seen]
        if missing:
            self._emit(
                ConfigWarningEvent(
                    message=(
                        f"autoswitch.model: {', '.join(missing)} matches no "
                        "account's usage windows — only the 5h/7d limits are "
                        "being watched for it (typo?)"
                    )
                )
            )

    def _unavailable_peers(
        self, usage: dict[str, dict | str | None]
    ) -> dict[str, str]:
        """Accounts in ``usage`` candidate selection drops for a reason other
        than a cap or a line, mapped to that reason."""
        disabled = set(self.switcher.disabled_account_numbers())
        switchable = set(self.switcher.switchable_account_numbers())
        quarantine = self._read_state().get("quarantine")
        quarantined = set(quarantine) if isinstance(quarantine, dict) else set()
        return {
            num: "disabled" if num in disabled
            else "quarantined" if num in quarantined
            else "no backup"
            for num in usage
            if num in disabled or num in quarantined or num not in switchable
        }

    def _earliest_recovery(
        self, usage: dict[str, dict | str | None]
    ) -> tuple[datetime | None, str | None, bool]:
        """Earliest moment any account becomes usable again (UTC), which
        account that is, and whether every blocked account could prove one.

        Per account that's the *latest* reset among its ≥100% relevant
        windows, plus, past its weekly cap, every weekly window at or over
        the cap (an account blocked on both 5h and a scoped weekly limit
        isn't usable when the 5h rolls over), then the minimum across
        accounts, the active one included (its recovery also ends the
        blocked state) and any other in :meth:`_unavailable_peers` excluded
        (the engine will never act on its reset).
        A blocked account whose exhausted windows carry no
        reset time at all could recover at any moment. That does not erase
        what the others proved, so it is reported as the third element
        rather than by discarding the first two: the caller ANNOUNCES the
        earliest provable moment and keeps the bounded blocked-cadence
        re-check, rather than sleeping toward a reset that peer may beat."""
        earliest: float | None = None
        earliest_num: str | None = None
        all_provable = True
        now = self.clock()
        current = self.switcher.current_account_number()
        skip = set(self._unavailable_peers(usage)) - {current}
        policies = self.switcher.account_policies()
        for num, value in usage.items():
            if num in skip or not isinstance(value, dict):
                continue
            cap = policies.get(num, AccountPolicy()).weekly_cap
            capped = weekly_capped(cap, value) is not None
            blocked = [
                resets_at
                for _, pct, resets_at in oauth.relevant_windows(value, self._models)
                if pct >= 100.0
            ]
            if not blocked and not capped:
                continue  # not exhausted — doesn't gate the blocked state
            usable_at = _limiting_reset_ts(value, self._models)
            if capped:
                lifts = [
                    _parse_reset_ts(resets_at)
                    for label, pct, resets_at in oauth.relevant_windows(value, ("all",))
                    if label != oauth.FIVE_HOUR_LABEL and pct >= cap
                ]
                usable_at = max(
                    (t for t in (usable_at, *lifts) if t is not None), default=None
                )
            if usable_at is None or usable_at <= now:
                all_provable = False  # could return at any moment — don't oversleep
                continue
            if earliest is None or usable_at < earliest:
                earliest = usable_at
                earliest_num = num
        if earliest is None:
            return None, None, all_provable
        return (
            datetime.fromtimestamp(earliest, tz=timezone.utc),
            earliest_num,
            all_provable,
        )

    def _emit(self, event: AutoSwitchEvent) -> None:
        if self._veto_note and isinstance(event, NoSwitchEvent):
            event = replace(
                event, detail="; ".join(filter(None, (event.detail, self._veto_note)))
            )
        # `human()` is what the TUI panel renders, so log and screen cannot
        # drift. Gated live, not on a snapshot: `stop()` sets `dry_run`, and an
        # engine demoted at start-up can take the lock on any later tick. One
        # writer per machine -- `RotatingFileHandler` has no cross-process
        # interlock, and a TUI demoted to dry-run still emits every tick.
        if self.settings.decision_log and not self.dry_run:
            if self._decisions is None:
                self._decisions = decision_logger(self.switcher.backup_dir)
            self._decisions.info("%s %s", event.ts, event.human())

        # `_emit_in_flight` marks the one state `stop()` must not wait on: in
        # the TUI `on_event` is `call_from_thread`, which parks the worker
        # until the UI thread runs it, and `stop()` is called ON that thread.
        # Worker waits for UI, UI waits for worker.
        #
        # FLAG FIRST, then call. Setting it afterwards leaves bytecodes in
        # which a worker about to enter the callback looks idle to `stop()`;
        # setting it first can only make `stop()` skip a wait it did not need,
        # and the `finally` clears it either way.
        self._emit_in_flight.set()
        try:
            # NO STOP GATE HERE. A gate keyed on `.reason == "engine-stopped"`
            # dropped the 6 of 9 event classes that have no `.reason`,
            # including two emitted after `_stop` is set. A stopped engine is
            # stopped by the `_stop` checkpoints in the tick; suppressing
            # events never made one act, it only removed the evidence.
            self.on_event(event)
        except Exception as exc:  # noqa: BLE001 — see below
            # A BROKEN PIPE IS THE CONSUMER BEING GONE, and it is RECORDED
            # rather than raised: `--once` must keep its 0/1/2/3 exit contract
            # through a closed pipe, and this method cannot tell that mode from
            # the loop. `run_loop` reads the flag and stops; nothing reads it on
            # the `--once` path, so that contract is untouched.
            if isinstance(exc, BrokenPipeError):
                self._consumer_gone = True
                # AND WAKE THE SLEEP THIS WAS SET IN. `run_loop` reads the
                # flag at the TOP, so without this the inter-tick sleep the
                # emit happened inside runs to completion first -- up to
                # MAX_SLEEP_S holding `.auto-live.lock`, which demotes every
                # engine started in that window. Measured: 58s. `set()` on an
                # Event is safe from any thread and `--once` never waits on
                # it, so the exit contract is untouched.
                self._wake.set()
            # A CONSUMER EXCEPTION IS NOT THE ENGINE'S FAILURE. `tick()`
            # documents "Never raises" but its `try` covers only
            # `_tick_inner`, so an emit from `_announce_demotion` /
            # `_retry_live_promotion` or from the except handlers escapes it —
            # `cswap auto --once --json | head -1` turned the documented
            # 0/1/2/3 exit contract into a BrokenPipeError traceback.
            # BaseException is deliberately NOT caught: a KeyboardInterrupt
            # inside a callback is the user asking to stop.
            _logger.warning(f"auto-switch event consumer raised: {exc}")
        finally:
            self._emit_in_flight.clear()

    # -- loop -------------------------------------------------------------------

    def stop(self) -> None:
        """Ask ``run_loop`` to exit; wakes it from any sleep. Safe to call
        before the loop starts — the stop is never cleared, so the loop
        exits immediately (engines are single-use).

        Releases the LIVE lock here, not in ``run_loop``: the TUI's dry-run /
        LIVE toggle stops one engine and constructs the next in the same call,
        and a lock freed only by the exiting worker thread would still be held
        when the successor claims it — so this instance would demote itself.

        But not while a switch is in flight. ``_perform`` tests ``_stop``
        under the STATE lock and calls ``switch_to`` still holding it, which
        is correct against a successor that respects that lock — and a
        successor already owning LIVE reaches ``_perform`` on its own
        schedule. ``_switch_in_flight`` closes that: the release waits on the
        switch rather than on the state lock, which ``_perform`` already holds
        and which callers reach through this method.
        """
        self._stop.set()
        self._wake.set()
        with self._stop_lock:
            if self._live_lock is None:
                return          # already released; idempotent and reentrant
            lock, self._live_lock = self._live_lock, None
            # A STOPPED ENGINE IS NOT LIVE. `autoview` renders the badge from
            # `not engine.dry_run`, so leaving it False makes a dead engine
            # read " LIVE " — normally masked by `_restart_engine` replacing
            # `_engine` at once, except when `_start_engine` raises and the
            # screen still points at the stopped one.
            self.dry_run = True
            # Waiting on the tick's OWN thread can never be satisfied: the
            # flag is set by the frame this call is standing on.
            own_tick = self._tick_thread_id == threading.get_ident()
            # `own_tick` says the wait would deadlock. It does NOT say the
            # release is safe: a SIGTERM handler runs inside the frame it
            # interrupts, so `own_tick` is True mid-`switch_to` too, and
            # freeing LIVE there lets a successor claim it and switch again
            # inside one window. Deferred rather than waited — the tick's exit
            # path is on this same thread, a few statements later.
            if own_tick and self._switch_in_flight:
                self._live_lock = lock
                self._release_pending = True
                return
            # A tick parked in `on_event` is not doing work, and in the TUI it
            # is parked on THIS thread — the same circular wait `own_tick`
            # closes for SIGTERM, one thread over. SLICED because the emit gate
            # must be re-read: a worker entering `on_event` AFTER a one-shot
            # check parks on this very thread, and the wait can never be
            # satisfied from then on.
            finished = own_tick or self._tick_in_flight.is_set()
            deadline = time.monotonic() + _STOP_SWITCH_WAIT_S
            while not finished and not self._emit_in_flight.is_set():
                if time.monotonic() >= deadline:
                    break
                finished = self._tick_in_flight.wait(_STOP_WAIT_SLICE_S)
            if (
                not own_tick
                and not self._emit_in_flight.is_set()
                and not finished
            ):
                # The ceiling is a deliberate trade (blocking a TUI toggle or
                # a SIGTERM forever is worse than the race), but a silent one
                # leaves an operator with two engines and no explanation.
                # THE LOG as well as `_emit`: the one surface where this fires
                # is the TUI, where `on_event` is `call_from_thread`, which
                # Textual refuses from the app's own thread — so a message
                # about a stuck UI thread would be delivered through it.
                message = (
                    f"a tick did not finish within "
                    f"{_STOP_SWITCH_WAIT_S:.0f}s of stop(); releasing the LIVE "
                    "lock anyway, so two engines may act once"
                )
                _logger.warning(message)
                # NOT through `_emit`: it brackets the call with
                # `_emit_in_flight`, which is the WORKER's flag and has no
                # refcount, so this thread's `finally` would clear it under a
                # worker parked in `on_event` — and the next `stop()` then
                # waits the full ceiling instead of taking the exemption.
                try:
                    self.on_event(ErrorEvent(message=message, transient=True))
                except Exception as exc:  # noqa: BLE001 — see `_emit`
                    _logger.warning(
                        f"auto-switch event consumer raised: {exc}"
                    )
            lock.release()

    def wake(self) -> None:
        """Cut the current inter-tick sleep short and tick now."""
        self._wake.set()

    def apply_threshold(self, threshold: float) -> None:
        """Session override from the TUI: retarget the trigger and poll
        cadence mid-run. Threshold only — the model axes (and their derived
        state) are fixed at construction. The frozen-settings swap is atomic
        and each tick snapshots ``self.settings`` once, so no locking."""
        self.settings = replace(self.settings, threshold=threshold)
        # Recomputed, not passed through: a per-account override may still be
        # lower than the new session global, and cadence follows the minimum.
        self.switcher.set_poll_policy_inputs(
            self._min_effective_threshold(),
            self.settings.weekly_threshold,
            self._models,
        )

    def apply_strategy(self, strategy: str) -> None:
        """Session override from the TUI: retarget which strategy the next
        tick ranks by. Same atomic frozen-settings swap as
        `apply_threshold`, and the same "never written to settings.json"
        precedent — the TUI mutates its own in-memory copy and hands it
        here; nothing here touches disk."""
        self.settings = replace(self.settings, strategy=strategy)
        # `_danger_band` is deliberately not cleared per tick, so it would
        # otherwise outlive the strategy it was measured under and cap a
        # `best`/`consume-first` sleep on the next tick that raises before
        # the recompute — the one path where a non-dynamic tick reads this
        # flag at all.
        self._danger_band = False

    def _next_delay(self, outcome: TickOutcome) -> float:
        interval = self.settings.interval_seconds
        if self._danger_band:
            interval = min(interval, DANGER_INTERVAL_S)
        if outcome is TickOutcome.BLOCKED:
            if self._sleep_until_ts is not None:
                delay = self._sleep_until_ts - self.clock()
                return min(max(delay, interval), MAX_SLEEP_S)
            if self._blocked_wait_long:
                # Truly exhausted with no reset time known / no candidates.
                return max(interval, NO_RESET_FALLBACK_S)
            # Blocked on something that can resolve any tick (hysteresis,
            # unreadable usage) — keep the normal cadence so the at-limit
            # escape isn't missed.
        elif outcome is TickOutcome.NO_ACTION and self._idle_hold_slow:
            # Idle-hold: Claude is idle on an expired token — nothing changes
            # until the user comes back, so crawl. Worst case protection
            # resumes one slow tick after they do.
            return max(interval, NO_RESET_FALLBACK_S)
        # ±10% jitter so multiple machines don't synchronize their API hits.
        return self._respect_poll_plan(interval * (0.9 + 0.2 * random.random()))

    def _respect_poll_plan(self, delay: float) -> float:
        """Shorten a normal-cadence sleep to the store's own next-poll time.

        The planner tightens the active row to URGENT_INTERVAL_S while it
        burns toward the threshold, but the loop always slept
        ``interval_seconds`` — so the plan ran late. Measured mid-episode: the
        row was due 112s ago while the engine still had minutes of sleep left.

        Only ever shortens, never below the planner's floor: the 429 budget
        lives in the plan, and this makes the loop obey it rather than
        override it. Best-effort — the unshortened delay is always safe.

        Stop-gated, and OUTSIDE ``tick()``: ``run_loop`` calls this via
        ``_next_delay`` after ``tick()`` has returned, so none of its `_stop`
        checkpoints cover it. ``fetch=set()`` is no-NETWORK but not no-WRITE —
        it reaches ``usage_store.clear_dead_token``, nulling ``claimId``, the
        field ``record()`` fences on, for a successor that already owns LIVE.
        Guarded at the engine's own call site rather than in the switcher:
        every other ``fetch=set()`` caller is a plain store-only read with no
        `_stop` concept, and legitimately wants the heal write.
        """
        if self._stop.is_set():
            return delay
        try:
            current = self.switcher.current_account_number()
            if current is None:
                return delay
            entry = self.switcher.usage_entries_by_account(fetch=set()).get(current)
            if entry is None or entry.next_poll_at is None:
                return delay
            due_in = entry.next_poll_at - self.clock()
            # Clamp the DEADLINE, not the result. max(min(delay, due_in), U)
            # raises a delay that was ALREADY below U: at the configurable
            # floor of 15s it turns a 13.5s jittered sleep into 60s, and at
            # the 60s default it flattens the entire lower jitter half.
            # Bounding due_in instead keeps "only ever shortens" true at every
            # configured interval, and still refuses to poll faster than the
            # planner's own floor when the row is overdue.
            return min(delay, max(due_in, poll_policy.URGENT_INTERVAL_S))
        except Exception:
            return delay

    def run_loop(self) -> int:
        """Tick forever (until :meth:`stop`); a failing tick never kills it."""
        # Once per loop, not per tick: a settings key nothing reads would
        # otherwise leave the loop running on a default with no trace of why.
        log_unrecognized_keys(self.switcher.backup_dir)
        while True:
            # Clear at the top, not after the wait: a wake() racing a wait
            # timeout is then never lost — the tick right after this clear
            # already sees whatever settings that wake announced.
            self._wake.clear()
            if self._stop.is_set():
                return 0
            # NOBODY IS LISTENING. `cswap auto --json | head -1` closes the pipe
            # after one line; Python ignores SIGPIPE, so every later emit raises
            # and swallowing that keeps the engine ticking, keeps it
            # switching accounts and holding `.auto-live.lock`, which also
            # demotes any TUI opened afterwards, with nothing reaching a
            # terminal. Releasing the lock is `stop`'s job; no consumer
            # wraps `run_loop` in a `finally`, so what actually drops the
            # flock here is the process exiting.
            if self._consumer_gone:
                return 0
            try:
                outcome = self.tick()
            except Exception as e:  # pragma: no cover - tick() already guards
                self._emit(
                    ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
                )
                outcome = TickOutcome.ERROR
            delay = self._next_delay(outcome)
            if delay > self.settings.interval_seconds * 1.5:
                until = datetime.now(timezone.utc) + timedelta(seconds=delay)
                self._emit(
                    SleepEvent(
                        seconds=delay,
                        until=until.isoformat(timespec="seconds").replace(
                            "+00:00", "Z"
                        ),
                    )
                )
            self._wake.wait(delay)


# Direct module-level names, not `AutoSwitchEngine._rank_candidates_pass` and
# `._rank_priority_candidates`: a caller that only wants the (pure, static)
# ranking -- the "Next best" panel -- needs no engine instance to reach it.
rank_candidates_pass = AutoSwitchEngine._rank_candidates_pass
rank_priority_candidates = AutoSwitchEngine._rank_priority_candidates
