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
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

from claude_swap import oauth, poll_policy
from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.json_output import (
    SCHEMA_VERSION,
    USAGE_FOREIGN_CREDENTIAL,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from claude_swap.lines import BindingWindow, binding_window, line_room, window_line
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
from claude_swap.switcher import (
    LOGIN_RESTORE_RECHECK_MARGIN_S,
    LOGIN_RESTORE_SETTLE_FLOOR_S,
    ClaudeAccountSwitcher,
    LoginRestoreOutcome,
)
from claude_swap.usage_store import (
    STALE_OK_S,
    WALL_FALLBACK_S,
    UsageEntry,
    due_candidates,
    plan_oversleeps_interval,
)

STATE_FILENAME = "autoswitch_state.json"
STATE_LOCK_FILENAME = ".autoswitch_state.lock"
STATE_SCHEMA_VERSION = 1
# Held for the lifetime of a LIVE engine; a second one starts dry-run.
LIVE_LOCK_FILENAME = ".auto-live.lock"
# `report_reply`: how long its caller waits for the engine, which is also how
# old a report may be and still be heard; then how often each side looks.
REPORT_WAIT_S = 30.0
REPORT_ANSWER_POLL_S = 0.1
REPORT_POLL_S = 1.0

_logger = logging.getLogger("claude-swap")

# Systemic freshen refusals, MOST ACTIONABLE FIRST. Deterministic conditions
# that every candidate hits identically, so the tick reports one of them —
# and the order decides which, because reporting the wrong one is how a cause
# needing a human hides behind one that clears itself. store-unmirrored and
# invalid_client stay until somebody unsets an env var or fixes a client
# registration, stash-unreadable until they unlock a keychain or fix the
# file, lineage-condemned until a re-add replaces the credential, and
# identity-unreadable until `.claude.json` is readable again (a login) or a
# re-add — consume-busy alone clears itself on the next pass, so it ranks
# LAST: hiding any of the other four behind it is the same misattribution
# stash-unreadable was split out of "transient" to escape. stash-unreadable is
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
    "stash-write-failed": "an in-memory successor could not be written "
                        "back — fix the storage failure, then retry",
    "lineage-condemned": "the slot's stored credential was condemned as "
                        "another account's — `cswap add` replaces it",
    "identity-unreadable": "the slot's session profile identity could not "
                        "be read — a login rewrites it, or `cswap add` "
                        "replaces the stored credential",
    "live-store-unreadable": "the live credential store could not be read "
                        "— unlock the keychain or fix the file, then retry",
    "live-store-current": "the live credential store already holds this "
                        "slot's lineage — clears once another account is "
                        "switched to",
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


def _binding_at(
    value: dict | str | None,
    settings: AutoSwitchSettings,
    models: Sequence[str],
    line: float,
) -> BindingWindow | None:
    """The window binding one account under ``settings``' lines on the window
    set ``models`` (see ``lines.binding_window``), or None when it reports no
    window. ``line`` is the account's effective threshold. A module function,
    so the static ranking pass (and the "Next best" panel through it) needs no
    engine instance."""
    return binding_window(
        oauth.relevant_windows(value if isinstance(value, dict) else None, models),
        line,
        settings.weekly_threshold,
        scale=settings.threshold,
    )


def _room_at(
    value: dict | str | None,
    settings: AutoSwitchSettings,
    models: Sequence[str],
    line: float,
) -> float | None:
    """Points left before one account's nearest line (see ``lines.line_room``),
    or None when it reports no window. Same inputs as ``_binding_at``."""
    return line_room(
        oauth.relevant_windows(value if isinstance(value, dict) else None, models),
        line,
        settings.weekly_threshold,
    )


MESSAGE_ERROR_SAMPLE = 5
MESSAGE_ERROR_SHARE = 0.5
# Per-tick cap on how many trace bytes `_message_error_burst` reads -- named
# so the test exercising the cap can shrink it instead of writing >1 MiB of
# fixture traffic to exercise the same code path.
TRACE_READ_CAP_BYTES = 1024 * 1024
# The request paths that run a model, the ones whose 529s count.
_MODEL_CALL_ROUTE = re.compile(
    rb"/v1/messages(/threads/[^/]+/messages|/evaluate_safeguards)?"
)

# How long the account just escaped for `overloaded` is barred from being a
# landing spot again, so alternation does not rotate straight back into it
# before the provider's outage clears. 15 minutes: long enough to outlast a
# short blip, short enough that a fleet with nowhere else to go is not parked
# for an hour on one account's turn.
OVERLOAD_BACKOFF_S = 900.0


def _is_error_burst(errors: int, calls: int) -> bool:
    """Whether server errors are enough of the calls to read as overloaded."""
    return calls >= MESSAGE_ERROR_SAMPLE and errors >= calls * MESSAGE_ERROR_SHARE


def _trace_path(switcher: ClaudeAccountSwitcher) -> Path | None:
    """The pin's request trace file, or None when there is nothing to read.

    ponytail: talks to ``cswap_pin.proxy`` directly instead of through a
    ``claude_swap.pin`` adapter -- this file has no such adapter yet, and
    this is the only caller. No ``invalidate_caches()`` call: `importlib`'s
    own `FileFinder` re-stats its directory's mtime on every `import_module`,
    so a pin installed into an already-scanned site-packages after start-up
    is found on the very next tick without it.

    FIRST CEILING: a pin too old to expose ``trace_target`` at all returns
    None here, before `_message_error_burst` ever runs. Measured: this
    fork's own venv carries ``cswap_pin-0.1.143``, which has no
    ``trace_target`` -- the ``except Exception`` above catches the
    resulting ``AttributeError`` and every tick reads a no-op.
    """
    try:
        proxy = importlib.import_module("cswap_pin.proxy")
        target = proxy.trace_target(Path(switcher.backup_dir) / "pin-proxy")
        return Path(target) if target else None
    except Exception as exc:  # noqa: BLE001 -- the `cswap-pin` package, if importable, must not break a tick
        _logger.debug("cswap_pin.proxy.trace_target unavailable: %s", exc)
        return None


def _message_error_burst(
    path: Path | None, since: int | None
) -> tuple[int, int, int] | None:
    """Server-error share on model-call routes since byte offset ``since``.

    Returns ``(server_errors, calls, new_offset)`` counted over trace bytes
    written after ``since``, or None when there is nothing to read: no trace
    target armed (``path`` is None), or the file could not be read. Never
    raises -- every OSError path returns None, so this diagnostic can never
    break a tick. ``path`` is resolved once per tick by the caller (via
    `_trace_path`), not here.

    ``since=None`` (no baseline yet) and a rotated (shorter) file both
    answer ``(0, 0, <current size>)``: zero calls counted is what makes the
    caller decide nothing on either, using the exact same check it uses for
    "not enough samples yet" -- no separate first-read flag needed.

    A single tick reads at most ``TRACE_READ_CAP_BYTES``. ``new_offset`` is
    where THAT read stopped, not the file's current size, so a tick whose
    window grew past the cap defers the remainder to the next tick instead
    of skipping it -- the offset never jumps past bytes this call never
    looked at.

    Never double-counted: each byte the cap admits lands in exactly one
    tick's ``chunk``. A line straddling the cap boundary is dropped
    entirely, not counted on either side -- and that can also MANUFACTURE a
    fire, not only suppress one: dropping a straddling 200 removes a call
    from the denominator too, so 3 errors on 7 calls (no fire, 43%) reads as
    3 on 6 (fire, 50%) with one fewer healthy line counted.
    """
    if path is None:
        return None
    try:
        size = path.stat().st_size
        if since is None or size < since:
            return (0, 0, size)
        with path.open("rb") as f:
            f.seek(since)
            chunk = f.read(min(size - since, TRACE_READ_CAP_BYTES))
    except OSError:
        return None
    calls = server_errors = 0
    for line in chunk.split(b"\n"):
        if b"<- HTTP/1.1 " not in line:
            continue
        try:
            route = line.split(b"POST ", 1)[1].split(b" ", 1)[0].split(b"?", 1)[0]
        except IndexError:
            continue
        # Only model-call routes count, matched whole and never by prefix:
        # `/v1/messages/count_tokens` is a high-volume route the pin logs the
        # same way but runs no model, so its traffic must not fill the sample.
        if not _MODEL_CALL_ROUTE.fullmatch(route):
            continue
        try:
            status = int(line.split(b"<- HTTP/1.1 ", 1)[1].split(b" ", 1)[0])
        except (ValueError, IndexError):
            continue
        calls += 1
        if status == 529:
            # ponytail: only 529 counts here, not the wider 500/502 a naive
            # ">= 500" read would also catch -- the pin answers its OWN
            # egress failures on this route with a synthesized 503, so
            # ">= 500" would fire on a LOCAL network fault. Honest ceiling:
            # a genuine provider 500/502 storm does not fire this trigger.
            #
            # SECOND, INVISIBLE CEILING: this parse is a hand-copied contract
            # with the pin's trace format -- too old or too new writes a
            # line this parser never matches, and `calls=0` then reads like
            # an idle fleet. Measured minimum: cswap-pin 0.1.148 is the
            # first release whose response line carries method and path.
            server_errors += 1
    return (server_errors, calls, since + len(chunk))


def no_peer_refusal(
    *,
    trigger: str,
    active_headroom: float | None,
    oauth_candidates: Sequence[str],
    api_key_candidates: Sequence[str],
) -> str | None:
    """The refusal before any pass runs, when no OAuth peer exists: a healthy
    below-line hold for the consume-first family (API-key candidates do not
    change it, they have no weekly window to consume), else the lack of any
    candidate. None when a pass has someone to rank. The tick and the "Next
    best" panel share this one reading."""
    if (
        trigger in ("consume-first", "priority")
        and not oauth_candidates
        and active_headroom is not None
    ):
        return "below-threshold"
    if not oauth_candidates and not api_key_candidates:
        return "no-candidates"
    return None


def empty_pass_refusal(
    *,
    trigger: str,
    any_known: bool,
    active_reset_ts: float | None,
    waiting_for_recovery: bool,
    candidate_headrooms: Sequence[float | None],
) -> str:
    """Why a pass that admitted nobody holds, from what the pass returned (see
    ``_rank_candidates_pass``) and the model-gated headroom of the OAuth
    candidates. Not the priority strategy's, which has its own pass. The tick
    and the "Next best" panel share this one reading."""
    if not any_known:
        return "no-comparison"
    if trigger == "consume-first":
        return "reset-unknown" if active_reset_ts is None else "already-consuming-soonest"
    if all(h is not None and h <= 0 for h in candidate_headrooms):
        return "all-exhausted"
    return "deliberate-wait" if waiting_for_recovery else "no-qualifying-candidate"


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


def _overload_bar_releases(trigger: str) -> bool:
    """May a barred-empty ranking fall back to the unfiltered candidate
    list, dropping the overload bar to retry rather than staying BLOCKED?

    Only on an escape. ``proactive``, ``consume-first`` and ``priority``
    already read an empty ranking as the correct outcome, not a stall to
    retry out of; and
    releasing on a SECOND ``overloaded`` fire walks the whole fleet one
    switch every two ticks (each fire bars the account it lands on next, so
    the next fire finds everyone barred and would release right back).

    That "next fire finds everyone barred" claim assumes a peer to walk to.
    At two usable accounts there is none: the "peer" a second ``overloaded``
    fire needs IS the one just barred, so that tick emits
    ``no-qualifying-candidate`` BLOCKED until the bar clears instead --
    bounded by OVERLOAD_BACKOFF_S and self-clearing, so the wait is correct
    even though the walk above never happens there.

    ONE predicate for every such release arm -- `_rank`'s OAuth bar and the
    api-key last-resort fallback in `_tick_inner` both call this rather than
    each spelling the trigger tuple inline: spelled there, the rule lives
    at one call site, and another arm can be left unscoped because it
    never inherits a change made at the first.
    """
    return trigger not in ("proactive", "consume-first", "priority", "overloaded")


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


class _CandidateDead(Exception):
    """`_perform`'s `switch_to` call hit `target-credential-dead` or
    `target-credential-unconfirmed` (the switch-time liveness
    guard, past `_freshen_target`'s own near-expiry check). Raised from
    inside `_perform`'s ``with self._state_lock():`` block, so the
    quarantine write (which takes that same non-reentrant lock via
    `_mutate_state`) cannot happen here — the `for num in ordered` loop in
    `_tick_inner` catches this AFTER the lock has released on unwind,
    advances to the next candidate in the SAME tick rather than reading the
    freshly-refused slot as "already-active", and quarantines only when
    `confirmed` is True: an unconfirmed 401 (consume-busy, a transient
    refresh failure, `store-unmirrored`) proves nothing about the
    credential, so striking the slot on it would be a guess."""

    def __init__(self, number: str, email: str, detail: str, confirmed: bool = True):
        super().__init__(f"account {number} ({email}): {detail}")
        self.number = number
        self.email = email
        self.confirmed = confirmed

# Adaptive scheduling: the baseline request volume is O(1) per tick — the
# active account plus every DUE candidate (stalest data first) — instead of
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


def pct_label(value: float) -> str:
    """A percentage for display, as configured: 85.555555 stays itself
    (never a rounded "85.5556") and 99.9 never becomes a lying "100" the
    way ``.0f`` renders it. Ten significant digits still absorb IEEE float
    noise (~15th digit) in computed utilizations (100.0 - headroom).
    Displayed comparisons must format BOTH sides with this helper — mixing
    formatters can render an impossible "85.5556% < 85.555555%"."""
    return f"{value:.10g}"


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
    # account number → last fetch-error cause ("http-429", "timeout", ...) for
    # accounts whose usage is unknown this tick. Additive field.
    fetch_errors: dict[str, str] = field(default_factory=dict)
    # account number → ordered window label → utilization pct ("5h", "7d",
    # then scoped model display names). Additive field: the binding pct alone
    # (e.g. "89%") hides which window binds — #115 was reported off that
    # ambiguity.
    windows: dict[str, dict[str, float]] = field(default_factory=dict)
    # The switch line of the weekly windows (7d and per-model) when one is
    # configured; ``threshold`` stays the 5h window's. Additive field, emitted
    # only when set. Every pct above stays RAW: the lines are applied where
    # the engine compares, never to the numbers it logs.
    weekly_threshold: float | None = None

    def _fields(self) -> dict:
        fields = {
            "active": self.active,
            "headroomPct": self.headroom,
            "threshold": self.threshold,
        }
        if self.fetch_errors:
            fields["fetchErrors"] = self.fetch_errors
        if self.windows:
            fields["windowsPct"] = self.windows
        if self.weekly_threshold is not None:
            fields["weeklyThreshold"] = self.weekly_threshold
        return fields

    def _describe(self, num: str) -> str:
        wins = self.windows.get(num)
        if wins:
            return " · ".join(f"{name} {pct:.0f}%" for name, pct in wins.items())
        h = self.headroom.get(num)
        if h is not None:
            return f"{100 - h:.0f}%"
        err = self.fetch_errors.get(num)
        return f"? ({err})" if err else "?"

    def human(self) -> str:
        if self.active is None:
            return "poll: no active account"
        num = self.active.get("number")
        h = self.headroom.get(str(num))
        line = self.threshold
        wins = self.windows.get(str(num))
        if wins:
            # Name the binding window and quote ITS line: "93% used (switch
            # at 85%)" reads as a contradiction once the weekly window has a
            # line of its own, and the bare pct hid which window bound (the
            # #115 ambiguity). Same rule as the engine's trigger.
            binding = binding_window(
                ((label, pct, None) for label, pct in wins.items()),
                self.threshold,
                self.weekly_threshold,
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
    # proactive | at-limit | failover | consume-first | priority |
    # disabled-active | overloaded | active-stale
    trigger: str
    from_ref: dict | None
    to_ref: dict | None
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False
    detail: str = ""

    def _fields(self) -> dict:
        return {
            "trigger": self.trigger,
            "from": self.from_ref,
            "to": self.to_ref,
            "warnings": self.warnings,
            "dryRun": self.dry_run,
            "detail": self.detail,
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
        trigger_label = f"{self.trigger}: {self.detail}" if self.detail else self.trigger
        return f"{prefix} {src} -> {dst} ({trigger_label})"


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

    def _fields(self) -> dict:
        return {
            "earliestResetAt": self.earliest_reset_at,
            "deliberateWait": self.deliberate_wait,
        }

    def human(self) -> str:
        what = (
            "holding for a nearer reset than any peer offers"
            if self.deliberate_wait
            else "all accounts exhausted"
        )
        if self.earliest_reset_at:
            return f"{what}; earliest reset {self.earliest_reset_at}"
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
    correctly ignored it. Full per-model usage lives in ``cswap list``. A 5h
    window that is not running is left out, as on every other screen, but only
    after ``relevant_windows``: a header reading counts as complete only with
    its 5h window present.
    """
    live = oauth.five_hour_live(usage)
    return {
        name: pct
        for name, pct, _ in oauth.relevant_windows(usage, models)
        if live or name != oauth.FIVE_HOUR_LABEL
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


def consume_first_rank_key(
    usage: dict | str | None,
    threshold: float,
    now: float,
    models: Sequence[str] = (),
    *,
    weekly_threshold: float | None = None,
    scale: float | None = None,
    tight: bool = False,
) -> tuple:
    """Consume-first sort key for one candidate account.

    Same two tiers ``_rank_candidates`` gates on below the threshold —
    servable (``h > SPENT_HEADROOM_PCT``) before landing-healthy — then
    soonest 7-day reset, most headroom breaking ties. Pulled out so a display
    built from this key can never disagree with the account the engine would
    switch to. ``threshold`` is the account's own line and ``scale`` the global
    one it is measured against (``lines.binding_window``).

    ``tight`` is the leading tier of a forced (proactive) move: a target with
    fewer than ``hysteresis_pct`` points of room under its nearest line
    (``lines.line_room``) would need leaving again within the cooldown the move
    starts, so it sorts after every target with room. ``key[0]`` is the tier.
    """
    h = oauth.account_headroom(usage, models)
    if h is None:
        h = 0.0
    reset_ts = _seven_day_reset_ts(usage, now)
    # Landing health and the tie-break against each window's OWN line (lines.py); with one
    # line ``over`` is ``100 - h >= threshold`` and ``line_headroom`` is ``h``, bit for bit.
    binding = binding_window(
        oauth.relevant_windows(usage if isinstance(usage, dict) else None, models),
        threshold,
        weekly_threshold,
        scale=scale,
    )
    over = binding.over if binding is not None else (100.0 - h) >= threshold
    lh = binding.line_headroom if binding is not None else h
    return (
        tight,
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
    limit. Below 100 the binding window is the one above (the highest utilization
    with one line) and its own reset is the answer. Once any window is at or over 100 the account is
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
    their own switch lines — the state where "land somewhere healthy" has no
    answer.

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


def cache_aware_active(settings: AutoSwitchSettings) -> bool:
    """Whether the cache-aware strategy is on: `dynamic` plus its toggle. The
    pin arms its per-session keep and keep-alive on this and nothing else; the
    engine's own switching never reads it."""
    return settings.strategy == "dynamic" and settings.cache_aware


# Keep-alive gate (measured over 7 days of
# main-thread rows on one host). A ping extends a cache by one TTL for ~0.05 of a
# full read, so it pays only where a return is likely enough.
KEEPALIVE_MIN_TTL_S = 3600.0  # only the 1 h tier; the 5 min tier's r/w is 4%, unmeasured
KEEPALIVE_IDLE_S = 3300.0  # 55 min: late enough to be a real idle, early enough to beat the 60 min expiry
KEEPALIVE_MAX_PINGS = 2  # ping 1 nets +68.5M eq, ping 2 +13.9M, ping 3 +0.25M (noise), 4+ negative
KEEPALIVE_MIN_PREFIX = 20_000  # tokens: the replay that sized the rule counted only prefixes this large


def keepalive_due(
    *,
    idle_s: float,
    pings_since_request: int,
    ttl_s: float,
    prefix_est: int,
    slot_kept: bool,
) -> tuple[bool, str]:
    """Whether an idle session's cache is worth a keep-alive ping now:
    ``(True, "")``, or ``(False, why)``. ``idle_s`` is the seconds since the
    session's last real request or last keep-alive ping, whichever is later.
    ``slot_kept`` is the pin's keep decision at request time (kept in the
    snapshot, not resting, not dropped after a reply at its bar)."""
    if ttl_s < KEEPALIVE_MIN_TTL_S:
        return False, "a 5 min cache tier is not worth a ping"
    if not slot_kept:
        return False, "its slot is not kept"
    if idle_s < KEEPALIVE_IDLE_S:
        return False, "not idle long enough"
    if pings_since_request >= KEEPALIVE_MAX_PINGS:
        return False, "pings since its last request are spent"
    if prefix_est < KEEPALIVE_MIN_PREFIX:
        return False, "its prefix is too small to pay"
    return True, ""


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
    refreshed there, so it is not blind, and neither is a wall mark
    (``walled``), which is fresher knowledge than the frozen reading and which
    ``decision_value`` already overrides. A failure other than a 429 keeps the
    store's own trust rules and, once those lapse, the failover.
    """
    return (
        entry is not None
        and entry.sentinel is None
        and entry.last_error == "http-429"
        and not entry.walled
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


def _parked_exhausted(
    entry: UsageEntry | None, value: dict | str | None, models: Sequence[str],
    now: float,
) -> bool:
    """Whether a spent account is parked on its exhausted-cadence plan: a
    decision-trusted reading with no headroom and a poll plan at or beyond
    that cadence not yet due. Such an account cannot be a target, so a read
    that ignores plans (escalation, the ``active-stale`` landing) leaves it
    alone: ``plan_after_fetch`` polls it again when the plan falls due."""
    headroom = oauth.account_headroom(
        value if isinstance(value, dict) else None, models
    )
    return (
        entry is not None
        and entry.next_poll_at is not None
        and now < entry.next_poll_at
        and (entry.poll_interval_s or 0.0) >= poll_policy.EXHAUSTED_INTERVAL_S
        and headroom is not None
        and headroom <= 0
    )


def _blind_detail(binding: BindingWindow | None, entry: UsageEntry | None) -> str:
    """What the engine last knew of an active account that is
    ``_active_reading_blind``, for the events that explain a hold or a move."""
    if binding is None or entry is None or entry.age_s is None:
        return "no current reading, usage refresh rate-limited"
    return (
        f"{binding.label} {pct_label(binding.pct)}% read "
        f"{round(entry.age_s / 60)}m ago, usage refresh rate-limited"
    )


def _stamp(entry: object, key: str = "at") -> float | None:
    """The time ``entry`` holds under ``key``, None when it holds none."""
    value = entry.get(key) if isinstance(entry, dict) else None
    return value if isinstance(value, (int, float)) else None


def _open_report(state: dict, now: float) -> dict | None:
    """The state's ``report`` that no engine has answered, while it is at most
    ``REPORT_WAIT_S`` old. A kind no newer than the last answer has been heard,
    so it is dropped."""
    report = state.get("report")
    at, answered = _stamp(report), _stamp(state.get("reportAnswer"))
    if at is None or now - at > REPORT_WAIT_S:
        return None
    if answered is not None:
        if at <= answered:
            return None
        kind_at = _stamp(report, "kindAt")
        if kind_at is not None and kind_at <= answered:
            return {**report, "kind": None}
    return report


def _ask_live_engine(
    switcher: ClaudeAccountSwitcher, number: str, kind: str
) -> dict | None:
    """Leave a ``report`` in the engine's state file and wait for the answer.
    None when no LIVE engine is running to give one."""
    backup_dir = switcher.backup_dir
    path = backup_dir / STATE_FILENAME
    clock = switcher._usage_store.clock
    # The wait outlasts another caller's probe, which is not an engine.
    live = FileLock(backup_dir / LIVE_LOCK_FILENAME, timeout=0.2)
    try:
        # An engine starting in this instant loses the lock: a loop takes it on
        # its next tick, `cswap auto --once` runs its one tick as a dry run.
        if live.acquire():
            live.release()
            return None
    except (OSError, LockError):
        return None
    try:
        with FileLock(backup_dir / STATE_LOCK_FILENAME):
            state = _read_state_file(path)
            now = clock()
            unheard = _open_report(state, now) or {}
            # Above both times held, so a wall clock that stepped back neither
            # closes this report nor lets an old answer answer it.
            held = (_stamp(state.get(k)) for k in ("report", "reportAnswer"))
            above = [math.nextafter(t, math.inf) for t in held if t is not None]
            at = kind_at = max([now, *above])
            # One report is held, and a refusal or burst is nowhere else: an
            # open one moves to a later headers or limit report on the same
            # slot, with its own time.
            if (
                kind not in ("refused", "overload")
                and unheard.get("number") == number
                and unheard.get("kind") in ("refused", "overload")
            ):
                kind, kind_at = unheard["kind"], unheard.get("kindAt")
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["report"] = {
                "at": at, "kindAt": kind_at, "number": number, "kind": kind,
            }
            atomic_write_json(path, state)
    except (OSError, LockError) as exc:
        _logger.warning(f"report not left for the engine: {exc}")
    else:
        deadline = time.monotonic() + REPORT_WAIT_S
        while time.monotonic() < deadline:
            answer = _read_state_file(path).get("reportAnswer")
            if (
                isinstance(answer, dict)
                and isinstance(answer.get("at"), (int, float))
                and answer["at"] >= at
            ):
                return answer
            time.sleep(REPORT_ANSWER_POLL_S)
    return {"until": clock() + REPORT_WAIT_S}


def report_reply(
    switcher: ClaudeAccountSwitcher,
    number: str,
    kind: str,
    *,
    reset: float | None = None,
    claim: str | None = None,
    headers: Mapping[str, str] | None = None,
    errors: int = 0,
    calls: int = 0,
) -> dict:
    """Take what an API reply said about slot ``number``, from a process that
    sees the replies, and let the LIVE engine decide on it.

    ``kind`` is ``limit`` (``reset``, ``claim``: see
    ``UsageStore.mark_at_limit``), ``refused``, ``headers`` (the reply's
    rate-limit ``headers``) or ``overload`` (``errors`` server errors in
    ``calls`` requests). A limit, refusal or reading is stored whichever slot
    it names. The engine is told only about the active one, and is then waited
    for; with no LIVE engine nothing switches.

    Returns ``{"moved", "until"}``: whether the active account is now another,
    usable one; else when to look again (None when nothing says). A refusal or
    burst is acted on at most once and is not retried, so the caller reports
    each one it relays, whatever ``until`` says.

    Its presence is the capability probe.
    """
    if kind not in ("limit", "refused", "overload", "headers"):
        raise ValueError(f"unknown reply kind: {kind!r}")
    number = str(number)
    store = switcher._usage_store
    info = (switcher._get_sequence_data() or {}).get("accounts", {}).get(number)
    tell = info is not None
    if info is not None:
        ids = {number: (info.get("email", ""), info.get("organizationUuid", "") or "")}
        if kind == "limit":
            store.mark_at_limit(
                number, ids, ("all",), account_uuid=info.get("uuid"),
                wall_until=reset, claim=claim,
            )
        elif kind == "refused":
            store.mark_refused(number, ids)
        elif kind == "headers":
            tell = switcher.record_usage_headers(number, headers or {})
        else:
            tell = _is_error_burst(errors, calls)
    answer = None
    if tell and number == switcher.current_account_number():
        answer = _ask_live_engine(switcher, number, kind)

    active = switcher.current_account_number()
    entry = UsageEntry()
    if active is not None:
        entry = switcher.usage_entries_by_account(fetch=set()).get(active, entry)
    headroom = _headroom_by_account(
        {active: entry.decision_value()},
        parse_model_names(load_settings(switcher.backup_dir).model),
    )[active]
    moved = (
        active not in (None, number)
        and entry.sentinel not in (
            USAGE_NO_CREDENTIALS, USAGE_RELOGIN_REQUIRED, USAGE_FOREIGN_CREDENTIAL,
        )
        and not entry.walled
        and entry.refused_until is None
        and (headroom is None or headroom > 0)
    )
    if moved:
        until = None
    elif answer is not None:
        until = answer.get("until")
    else:
        marks = (entry.walled_until if entry.walled else None, entry.refused_until)
        until = max((t for t in marks if t is not None), default=None)
    return {"moved": moved, "until": until}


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
        # Per-tick, set when `_settle_login_restore` answered WAITING
        # this tick -- the settle floor hasn't passed yet, so the next tick
        # should land just past it rather than on the ordinary cadence.
        self._settle_wait_until: float | None = None
        # Per-tick: the first settle gate returned before the health reseed,
        # so the counters in memory are not yet this account's.
        self._tick_settled = False
        # Idle-hold: when the active token expired while Claude Code owns it
        # (and is therefore idle), crawl instead of counting unhealthy ticks.
        # ``_idle_hold_since`` survives across ticks (elapsed-time cap);
        # ``_idle_hold_slow`` is per-tick like ``_blocked_wait_long``.
        self._idle_hold_since: float | None = None
        self._idle_hold_slow = False
        # Byte offset into the pin's trace the last tick read up to. None
        # until the first successful read takes its baseline; see
        # `_message_error_burst`.
        self._message_trace_offset: int | None = None
        # The (trace PATH, active account) pair the offset above was
        # baselined against. The pin's trace-to file can be re-armed at a
        # different path mid-run, and a `size < since` check alone misses
        # that when the newly-armed file is BIGGER than the old offset --
        # exactly the re-arm that matters. A switch re-baselines the same
        # way -- ENGINE (once, via `_perform`), hand (`cswap switch`), or
        # TUI, all read back here as the same `current` -- so bytes the OLD
        # account's traffic wrote never carry onto whichever account a
        # later tick finds active.
        self._message_trace_key: tuple[Path | None, str | None] | None = None
        # The previous tick's own (server_errors, calls), summed with this
        # tick's to evaluate MESSAGE_ERROR_SAMPLE/MESSAGE_ERROR_SHARE over a
        # bounded two-tick window instead of one tick alone -- a burst
        # spread across a tick boundary must still be seen. Cleared
        # whenever the offset re-baselines (see `tick()`), so a stale count
        # never combines with a fresh account's or a fresh file's.
        self._message_error_carry: tuple[int, int] | None = None
        # Account number -> the epoch when an `overloaded` departure's backoff
        # clears; see `OVERLOAD_BACKOFF_S` and `_perform`. Engine-lifetime,
        # not persisted -- like `_message_trace_offset` above, which the
        # trigger already depends on for the same scope.
        self._overload_backoff: dict[str, float] = {}
        # The account the last tick found overloaded, else None: a 5xx burst is
        # read off the pin's trace, which no snapshot carries, so the "Next
        # best" panel asks the engine. The number, not a flag: after a switch
        # the new active is not the overloaded one.
        self.overloaded_account: str | None = None
        # The `report_reply` report this tick acts on, and the newest one taken
        # up; only `run_loop` sets them.
        self._report: dict | None = None
        self._heard_at = 0.0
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
                # and the slot stays barred with nothing said.
                # THE ONE PREDICATE, shared with `_engine_quarantined` (the
                # settle, which uses it with no engine ticking at all) --
                # see `_fingerprint_unknown_recovered`'s own
                # docstring.
                if self.switcher._fingerprint_unknown_recovered(
                    number, entry.get("at", "")
                ):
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
        from claude_swap.session import scan_live_sessions

        session_dir = self.switcher._session_dir(number, email)
        # One scan carries both the live pids and the unreadable count, so
        # a record that cannot be parsed is never lost behind a pid-only
        # check: either signal alone is enough to skip below.
        sessions, unreadable = scan_live_sessions(session_dir)
        if sessions or unreadable:
            # A live `cswap run` session owns this account's token in its own
            # profile -- or its record could not be read, which is not
            # evidence that nothing is live, and a live claude may already
            # have rotated past the stored backup grant this freshen would
            # otherwise consume. Auto-activating it as the default login too
            # would put one rotating refresh token in two config dirs (the
            # stale-copy failure class) with nobody reading the warning — and
            # its quota is already being consumed by that session anyway.
            # Manual switch_to keeps its warn-and-proceed behavior; auto
            # skips.
            if unreadable and not sessions:
                # No live pid was found, so this skip is the unreadable-record
                # case, not a known-live one -- the slot leaves the fleet
                # silently until a human happens to find the stuck record
                # (Claude Code's own files; cswap never deletes them). Name
                # the slot and the directory, the same shape as
                # `_ensure_no_live_session`'s identical verdict.
                # WARNING, not debug: the daemon runs at INFO by default
                # (logging_config.setup_logging), and a debug-level record
                # here never reaches the log file or console at all --
                # silently removing a slot from the fleet earns better than
                # a level nobody enables.
                _logger.warning(
                    "Account-%s (%s): %d session record(s) in %s could "
                    "not be read, so whether a Claude instance is live "
                    "cannot be determined; skipping as a freshen "
                    "candidate until repaired",
                    number, email, unreadable, session_dir / "sessions",
                )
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
            if not self._tick_settled:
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

    def _settle_or_arm_wait(self) -> LoginRestoreOutcome:
        """Call ``_settle_login_restore()`` and, on WAITING, arm the recheck
        delay ``_next_delay`` reads. Shared by both of ``_tick_inner``'s own
        call sites -- before ``current`` is read, and again after the
        collect pass, whose own resync can settle a login mid-pass without
        moving ``current_account_number()`` at all (see the second call
        site's comment) -- and by ``_next_delay``'s own recheck,
        once the ordinary cadence is computed.

        A suppressed WAITING (``self.dry_run``) is never armed: the write
        stays suppressed for as long as this engine runs, so nothing here
        would ever clear it sooner, and arming it would spin every tick at
        the 1s recheck margin instead of the ordinary cadence for no gain.
        """
        settle = self.switcher._settle_login_restore()
        if settle is LoginRestoreOutcome.WAITING and not self.dry_run:
            # Real wall time, not `self.clock()`: the floor is measured
            # against a real filesystem mtime (or Keychain `mdat`), which
            # only the OS's own clock can be compared against -- `self.clock`
            # is a test/cooldown seam that need not track it.
            write_time = self.switcher._live_write_time()
            now = time.time()
            if write_time is not None and (now - write_time) < (
                LOGIN_RESTORE_SETTLE_FLOOR_S
            ):
                self._settle_wait_until = (
                    write_time
                    + LOGIN_RESTORE_SETTLE_FLOOR_S
                    + LOGIN_RESTORE_RECHECK_MARGIN_S
                )
            else:
                # Past the floor already, so this WAITING is one of the
                # TRANSIENT refusals (a lock held elsewhere, a backup read
                # that failed this instant) -- `write_time + floor + margin`
                # is already behind `now`, and arming on it would make
                # `_next_delay` spin at its own 0.1s floor instead of
                # actually waiting out the margin.
                self._settle_wait_until = now + LOGIN_RESTORE_RECHECK_MARGIN_S
        return settle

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

    def _refresh_poll_policy_inputs(self, thresholds: ThresholdMap) -> None:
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
        self.switcher.set_poll_policy_inputs(
            self._min_effective_threshold(thresholds),
            self.settings.weekly_threshold,
            self._models,
        )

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
        self._settle_wait_until = None
        # A demoted engine forces
        # `dry_run` True the same way an explicit one does, so this one
        # flag covers both -- every settle call this tick and every one
        # `_resync_rotated_backup`'s own collect-path call makes must
        # refuse to write, the same way every OTHER mutation below is
        # gated on `dry_run`.
        self.switcher._suppress_login_restore_write = self.dry_run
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

        # Settle before `current` is read -- a live login can be a
        # different managed slot's own (already safely in its backup) while
        # the roster still names another account active. RESTORED puts the
        # roster's account back and WAITING means it's too soon to (Claude
        # Code's own `/login` write is non-atomic); either way this tick
        # decides nothing from a `current` that is about to change or that
        # cannot yet be acted on.
        self._tick_settled = self._settle_or_arm_wait() in (
            LoginRestoreOutcome.RESTORED, LoginRestoreOutcome.WAITING,
        )
        if self._tick_settled:
            return TickOutcome.NO_ACTION

        # Read once, ahead of the trace block below, which needs THIS
        # tick's value to tell a switched-away account from the one the
        # last tick's offset/carry were baselined against.
        current = self.switcher.current_account_number()

        # Read the pin's trace for a 5xx burst FIRST, before any early return
        # below: `no-active-account` and `active-api-key` can each hold for
        # hours, and this call needs no fact those returns would gate.
        current_trace_path = _trace_path(self.switcher)
        # A re-arm at a different path re-baselines too, same as `since is
        # None`: `_message_error_burst`'s own `size < since` check never
        # catches a re-arm onto a pre-existing LARGER file. A switch away
        # re-baselines the same way -- see `_message_trace_key`'s comment
        # in `__init__`.
        trace_key = (current_trace_path, current)
        key_changed = trace_key != self._message_trace_key
        self._message_trace_key = trace_key
        effective_since = (
            None
            if key_changed
            else self._message_trace_offset
        )
        overload_burst = _message_error_burst(current_trace_path, effective_since)
        is_overloaded = False
        overload_detail = ""
        if overload_burst is not None:
            server_errors, calls, new_offset = overload_burst
            rebaselined = (
                effective_since is None or new_offset < effective_since
            )
            self._message_trace_offset = new_offset
            carry_errors, carry_calls = (
                (0, 0) if rebaselined else (self._message_error_carry or (0, 0))
            )
            self._message_error_carry = (server_errors, calls)
            window_errors = server_errors + carry_errors
            window_calls = calls + carry_calls
            is_overloaded = _is_error_burst(window_errors, window_calls)
        # A reported refusal or error burst on the active account counts as the
        # trace's burst does, on this one tick.
        report = self._report or {}
        reported = ""
        if report.get("number") == current:
            if report.get("kind") == "refused":
                reported = "the API refused requests on it"
            elif report.get("kind") == "overload":
                reported = "reported server errors"
        is_overloaded = is_overloaded or bool(reported)
        self.overloaded_account = current if is_overloaded else None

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
        # Cadence follows the same snapshot, and does so BEFORE collection is
        # planned below — see `_refresh_poll_policy_inputs`.
        self._refresh_poll_policy_inputs(thresholds)
        entries, usage, headroom = self._collect_scheduled_usage(
            current,
            quarantined,
            threshold=thresholds[current],
            weekly_threshold=settings.weekly_threshold,
            overloaded=is_overloaded,
        )
        # The collect pass above can itself settle a login restore
        # (`_resync_rotated_backup`'s no-drift return) mid-pass -- if the
        # live identity moved out from under `current` while collecting,
        # everything gathered above (`headroom`, `active_ref`) is keyed on
        # an account that is no longer live, so this tick decides nothing
        # from it.
        if self.switcher.current_account_number() != current:
            return TickOutcome.NO_ACTION
        # The collect's own adopt can ALSO leave `current` unchanged
        # -- the live identity was already D's for the whole tick, and the
        # adopt only just gave D's backup the fingerprint the settle above
        # needed. The drift check above catches a MOVED identity, never a
        # freshly SETTLED one, so it is re-checked here rather than trusted.
        if self._settle_or_arm_wait() in (
            LoginRestoreOutcome.RESTORED, LoginRestoreOutcome.WAITING,
        ):
            return TickOutcome.NO_ACTION
        self._emit(
            PollEvent(
                active=active_ref,
                headroom=headroom,
                # The active account's own line: the number the CLI and TUI
                # render as "the threshold" must be the one the departure
                # gate below actually used, or the UI contradicts the engine.
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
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

        active_headroom = headroom.get(current)
        active_binding: BindingWindow | None = None
        below = False
        if active_headroom is not None:
            # Each window against its OWN line, the closest one decides (see
            # lines.py). A readable headroom means a readable window, so the
            # account-wide fallback is unreachable; kept as the exact old test.
            active_binding = self._binding(
                usage.get(current), settings, thresholds[current]
            )
            below = (
                not active_binding.over
                if active_binding is not None
                else (100.0 - active_headroom) < thresholds[current]
            )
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
        elif is_overloaded:
            # Also outranks the headroom read below: the API itself is not
            # honouring what it reports right now, whatever it says.
            self._unhealthy_ticks = 0
            self._idle_hold_since = None
            if active_headroom is not None:
                self._network_outage_logged = False
            trigger = "overloaded"
            overload_detail = (
                reported or f"{window_errors}/{window_calls} 5xx on /v1/messages"
            )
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
            if below:
                if settings.strategy != "consume-first" and not priority_mode:
                    self._emit(
                        NoSwitchEvent(
                            reason="below-threshold",
                            # Both sides through pct_label: .0f utilization could
                            # display an impossible "100% < 99.9%".
                            detail=_below_line_detail(
                                active_binding,
                                active_headroom,
                                thresholds[current],
                            ),
                        )
                    )
                    return TickOutcome.NO_ACTION
                # consume-first: below the threshold we still proactively move to
                # whichever account's weekly window resets soonest, to burn the
                # most-perishable quota first. Candidate selection decides whether
                # a sooner-resetting account with room actually exists.
                trigger = "priority" if priority_mode else "consume-first"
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

        if (
            trigger in ("proactive", "consume-first", "priority", "active-stale")
            and self._in_cooldown(state)
        ):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        # -- candidate selection ------------------------------------------
        # An account the API refused a model request on (another process's
        # `switch(current_refused=True)`, via the usage store) is barred like
        # one escaped for `overloaded`: same bar, same release, and the same
        # span (`REFUSAL_BAR_S`).
        refusal_bar = {
            n: e.refused_until for n, e in entries.items() if e.refused_until
        }
        overload_backoff = {
            n: max(self._overload_backoff.get(n, 0.0), refusal_bar.get(n, 0.0))
            for n in self._overload_backoff.keys() | refusal_bar.keys()
        }
        switchable = self.switcher.switchable_account_numbers()
        candidates = [
            num
            for num in switchable
            if num != current and num not in quarantined
        ]
        oauth_candidates = [
            n for n in candidates if self.switcher.account_kind_for(n) != "api_key"
        ]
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
        no_peer = no_peer_refusal(
            trigger=trigger,
            active_headroom=active_headroom,
            oauth_candidates=oauth_candidates,
            api_key_candidates=api_key_candidates,
        )
        if no_peer == "below-threshold":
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
                        active_binding, active_headroom, thresholds[current]
                    ),
                )
            )
            return TickOutcome.NO_ACTION
        if no_peer == "no-candidates":
            # Won't change until the user adds/recovers an account — no point
            # re-polling at full cadence.
            self._blocked_wait_long = True
            self._emit(NoSwitchEvent(reason="no-candidates"))
            return TickOutcome.BLOCKED

        consume_first = settings.strategy == "consume-first"
        # Under priority an overloaded active has no rank to defend (a disabled
        # one is already outside `switchable`).
        active_in_rotation = current in switchable and trigger != "overloaded"

        def _rank(*, overload_backoff=overload_backoff, **kw):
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

            `overload_backoff` (see `OVERLOAD_BACKOFF_S`) gets the same
            shape, but with no `recovered` gate -- it is a plain timer, not
            an anti-flap check, so a bar that would leave nothing simply
            releases rather than parking the engine BLOCKED for the whole
            backoff, scoped the same way: see `_overload_bar_releases`'s
            docstring for which triggers release and why.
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
                        overload_backoff=overload_backoff,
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
                # The overload and refusal bars are not anti-flap: the API is
                # failing on that account, so they bind here too, and release
                # on the same escapes as above.
                def rank_priority(backoff):
                    return self._rank_priority_candidates(
                        oauth_candidates=kw["oauth_candidates"],
                        usage=kw["usage"], headroom=kw["headroom"],
                        current=current, active_enabled=active_in_rotation,
                        settings=settings, now=kw["now"], thresholds=thresholds,
                        policies=policies, overload_backoff=backoff,
                    )

                ranked = rank_priority(overload_backoff)
                if not ranked[0] and overload_backoff and _overload_bar_releases(trigger):
                    unbarred = rank_priority({})
                    if unbarred[0]:
                        return unbarred
                return ranked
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
            ranked = self._rank_candidates(
                no_return=no_return, overload_backoff=overload_backoff, **kw
            )
            if not ranked[0]:
                if no_return is not None and recovered:
                    unbarred = self._rank_candidates(
                        no_return=None, overload_backoff=overload_backoff, **kw
                    )
                    if unbarred[0]:
                        return unbarred
                if overload_backoff and _overload_bar_releases(trigger):
                    unbarred = self._rank_candidates(
                        no_return=no_return, overload_backoff={}, **kw
                    )
                    if unbarred[0]:
                        return unbarred
            return ranked

        if trigger == "active-stale":
            # The landing must be measured in this pass, and an idle peer is
            # otherwise read every five to ten minutes. Asked for only now,
            # once the count and the cooldown allow a move, so the ticks
            # spent waiting keep every peer on its own poll plan. The active
            # row is left to its own backoff, and a spent peer parked on its
            # plan is not read (the read ignores plans, so every tick would).
            if self._stop.is_set():
                raise _EngineStopped()
            entries = self.switcher.usage_entries_by_account(
                fetch={
                    n for n in oauth_candidates
                    if not _parked_exhausted(
                        entries.get(n), usage.get(n), self._models, self.clock()
                    )
                }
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

        decided_now = self.clock()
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
            # Every peer spent: wait for the earliest reset as an exhausted
            # fleet does, not at the ordinary cadence.
            spent = empty_pass_refusal(
                trigger=trigger, any_known=any_known,
                active_reset_ts=active_reset_ts,
                waiting_for_recovery=waiting_for_recovery,
                candidate_headrooms=[headroom.get(n) for n in oauth_candidates],
            ) == "all-exhausted"
            return self._stay_blind(
                active_binding, active_entry, usage if spent else None
            )

        if (
            trigger != "active-stale"
            and (trigger == "consume-first" or priority_mode)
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
            active_headroom = headroom.get(current)
            decided_now = self.clock()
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

        priority_active_ready = priority_mode and active_in_rotation and self._priority_ready(
            usage.get(current), headroom.get(current), settings, thresholds[current]
        )
        if (
            not ordered and api_key_candidates
            and trigger not in ("consume-first", "priority")
            and not priority_active_ready
        ):
            # Last resort when we must move: metered API-key accounts
            # (unmeasurable headroom). Never for a below-threshold consume-first
            # nudge — those API-key accounts have no weekly window to consume.
            #
            # Barred the same as an OAuth candidate: `_rank_candidates` never
            # sees this list, so without a bar here the backoff recorded for
            # an api-key departure was never read, and (e.g.) a proactive
            # tick with no OAuth alternative could land straight back on an
            # api-key account still inside its 900s bar. Same
            # release-if-it-leaves-nothing shape as the OAuth bar in `_rank`
            # above, through the same `_overload_bar_releases` predicate --
            # see its docstring for the escape-only scoping.
            unbarred_api_key = [
                n for n in api_key_candidates
                if decided_now >= (overload_backoff.get(n) or 0)
            ]
            ordered = unbarred_api_key
            if not ordered and _overload_bar_releases(trigger):
                ordered = api_key_candidates

        if not ordered:
            # The refusal bar is the reason only when ranking without it would
            # have picked someone: the tick's one and last NoSwitchEvent. It
            # holds only where `_rank` did not release it, so it is a hold
            # (BLOCKED), or for a consume-first nudge a correct stay.
            if refusal_bar and (
                would_have_landed := _rank(
                    overload_backoff=self._overload_backoff,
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
                )[0]
            ):
                self._emit(
                    NoSwitchEvent(
                        reason="account-refused",
                        detail=(
                            "the API refused model requests on Account-"
                            + ", Account-".join(would_have_landed)
                            + "; not a landing spot while the refusal mark holds"
                        ),
                    )
                )
                return (
                    TickOutcome.NO_ACTION
                    if trigger in ("consume-first", "priority")
                    else TickOutcome.BLOCKED
                )
            if priority_active_ready:
                self._emit(NoSwitchEvent(
                    reason="already-consuming-priority",
                    detail="no usable account has higher priority or an earlier weekly reset in this tier",
                ))
                return TickOutcome.NO_ACTION
            if priority_mode:
                self._emit(NoSwitchEvent(
                    reason="no-qualifying-candidate",
                    detail="no candidate is below every switch line with readable usage; waiting for recovery",
                ))
                return TickOutcome.BLOCKED
            refusal = empty_pass_refusal(
                trigger=trigger,
                any_known=any_known,
                active_reset_ts=active_reset_ts,
                waiting_for_recovery=waiting_for_recovery,
                candidate_headrooms=[headroom.get(n) for n in oauth_candidates],
            )
            if refusal == "no-comparison":
                # No candidate readable this tick — true for every strategy,
                # and must not be dressed up as a consume-first hold.
                self._emit(
                    NoSwitchEvent(
                        reason="no-comparison",
                        detail="no candidate has readable usage",
                    )
                )
                return TickOutcome.BLOCKED
            if trigger == "consume-first":
                # Below the threshold and healthy: staying put is a correct
                # outcome, never a block. Distinguish *why* nothing qualified
                # so an opted-in user can see the strategy working (or inert).
                if refusal == "reset-unknown":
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
            truly_exhausted = refusal == "all-exhausted"
            if refusal == "no-qualifying-candidate":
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
            earliest, earliest_ts = self._arm_reset_wait(
                usage, truly_exhausted=truly_exhausted
            )
            # THE ACTIVE CAN BE BLIND WITHOUT BEING SPENT. `truly_exhausted`
            # above answers only for the CANDIDATES; a `None` active_headroom
            # means this tick never measured the active at all (that is what
            # put `trigger` on the failover path in the first place). Its own
            # last real reading is the only fact this tick has for it — while
            # that reading was healthy and recent, reporting "all accounts
            # exhausted" claims a fleet state nobody measured (one host,
            # observed: the active held 59% headroom at its last read,
            # unseen for ~70 minutes under a live usage-endpoint 429).
            #
            # Checked HERE, after both wait flags above are armed, so a hold
            # shares the all-exhausted case's cadence exactly -- only the
            # reported line differs.
            #
            # Scoped to a genuine usage-READ failure: `disabled-active` and
            # the sentinel values below are real, non-budget reasons the
            # active went blind, so a "holding" line over them would misname
            # the cause. A last-good reading older than WALL_FALLBACK_S (the
            # widest ordinary window: 5h) has outlived its own window's
            # usefulness and proves nothing about now either.
            active_value = usage.get(current)
            if (
                active_headroom is None
                and trigger != "disabled-active"
                and active_value != USAGE_RELOGIN_REQUIRED
                and active_value != USAGE_TOKEN_EXPIRED
            ):
                last_active = entries.get(current)
                # Each window against its OWN line, like the trigger above;
                # None means the last read carried no window at all.
                last_binding = self._binding(
                    last_active.last_good if last_active else None,
                    settings,
                    thresholds[current],
                )
                if (
                    last_binding is not None
                    and not last_binding.over
                    and last_active.age_s is not None
                    and last_active.age_s <= WALL_FALLBACK_S
                ):
                    detail = "active usage unknown, holding"
                    if earliest is not None:
                        detail += (
                            "; earliest reset "
                            + earliest.isoformat().replace("+00:00", "Z")
                        )
                    self._emit(
                        NoSwitchEvent(reason="active-usage-unknown", detail=detail)
                    )
                    return TickOutcome.BLOCKED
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
                scale=settings.threshold,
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
            if trigger == "consume-first" or (priority_mode and num in oauth_candidates):
                # The phase-2 refetch is best-effort: the collector refuses
                # accounts in failure backoff or claimed by a concurrent
                # poller, which then serve their stored entries. Consume-first
                # is opportunistic, not an escape — never act on stale data
                # or slide to a worse-ranked target; hold and retry next tick.
                # Priority rotation also requires fresh target data for escapes,
                # but an unusable active account must not be stranded by one
                # stale candidate when a lower-ranked fresh target can take over.
                entry = entries.get(num)
                now = self.clock()
                # A held reading (`UsageStore.adopt`) is usable here too: the
                # hold is what refuses `reserve()` the refetch in the first
                # place, and adopt()'s own docstring promises it stays
                # decision-trusted while the hold lasts.
                if entry is None or not (entry.fresh(now) or entry.held(now)):
                    self._emit(
                        NoSwitchEvent(
                            reason="stale-usage",
                            detail=(
                                f"account {num} usage could not be refreshed "
                                "this tick (backoff, a hold, or a concurrent "
                                "poller); retrying"
                            ),
                        )
                    )
                    if priority_mode and not priority_active_ready:
                        continue
                    return TickOutcome.NO_ACTION
            if self.dry_run:
                # Dry-run stops at the decision: no token refresh, no
                # quarantine writes — freshening is a mutation.
                return self._perform(
                    num, email, trigger, left_snapshot, switch_detail=overload_detail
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
                    num, email, trigger, left_snapshot, switch_detail=overload_detail
                )
            except _CandidateDead as exc:
                if exc.confirmed:
                    # Past `_perform`'s `with self._state_lock():`, which
                    # has released on unwind — safe to take it again here
                    # via `_quarantine`'s own `_mutate_state`.
                    self._quarantine(exc.number, exc.email, "invalid_grant")
                    self._emit(
                        NoSwitchEvent(reason="invalid_grant", detail=str(exc))
                    )
                else:
                    self._emit(
                        NoSwitchEvent(
                            reason="target-credential-unconfirmed",
                            detail=str(exc),
                        )
                    )
                continue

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
        self._emit(NoSwitchEvent(reason="no-viable-target"))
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
        if trigger not in ("proactive", "consume-first") or came_from is None:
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
        to land: under every one of its own switch lines (`not
        binding.over`), the same "would the ranking accept this as a landing
        spot" test the landing gate in `_rank_candidates` already runs on
        every candidate, reused rather than inventing a fresh
        constant; and (2), when the landing floor cannot answer, whether the
        peer's own binding reset is meaningfully sooner than the active's.
        The landing floor is the exact complement of
        `_every_account_above_threshold`, so it is UNSATISFIABLE whenever
        the
        fleet is all-spent — the recovery leg is what keeps the hold from
        becoming unconditional in exactly that regime. Neither leg can tell
        "genuinely recovered" from "was already this good" — there is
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
        if state.get("leftTrigger") in ("disabled-active", "overloaded"):
            # Re-enabling the slot is what makes it a candidate again, so the
            # departure reason is already gone and the bar has nothing to
            # protect against. It also cannot answer honestly below: such a
            # departure off an unreadable active writes (None, None), and
            # `is_failover_snapshot` keys on "failover", so the record would
            # run the ordinary legs against a baseline that does not exist.
            # See `test_an_overloaded_departure_releases_without_improving_
            # on_a_healthy_baseline` for why `overloaded` gets the same
            # exemption.
            #
            # DECLARED CEILING: this exemption reads `leftTrigger`, PERSISTED
            # in state.json, but the bar actually protecting an `overloaded`
            # departure is `_overload_backoff` -- engine-lifetime only, never
            # persisted (see `_message_trace_key`'s comment in
            # `__init__` for the same split). An engine restart inside the
            # 900s window loses that in-memory bar and finds this exemption
            # still in force, `leftTrigger` having survived the restart --
            # so nothing bars an immediate flap back onto the account just
            # left. Bounded by OVERLOAD_BACKOFF_S and overwritten by the
            # next real departure; not fixed here.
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
        if left_trigger == "active-stale" and entries is not None:
            # Left because a 429 kept it from being read. Until a refresh of
            # it succeeds, the number it shows is the one that was not
            # trusted, however good it looks beside the active's.
            left = entries.get(barred)
            if left is None or left.consecutive_failures > 0:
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
            #             lines: would the ranking accept this peer as a
            #             landing spot right now (the landing gate in
            #             `_rank_candidates`)?
            #   recovery  the peer's binding reset is meaningfully sooner
            #             than the ACTIVE's binding reset. Needed because
            #             `landing` is the exact complement of `_every_
            #             account_above_threshold`: whenever the fleet is
            #             all-spent, `landing` is unsatisfiable by
            #             construction, so without this leg the bar would
            #             hold until the active hit its limit. Releasing the
            #             bar does not choose the peer; the room ranking and
            #             its margin still decide.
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
                scale=settings.threshold,
            )
            active_recovery_ts = _binding_recovery_ts(
                usage.get(current),
                self._models,
                now,
                threshold=thresholds[current],
                weekly_threshold=settings.weekly_threshold,
                scale=settings.threshold,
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
        if h is not None:
            if active_headroom is not None:
                if h > active_headroom * HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT:
                    return True
            else:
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
                scale=settings.threshold,
            )
            < was - RECOVERY_HYSTERESIS_S
        )

    def _priority_ready(
        self, value: dict | str | None, headroom: float | None,
        settings: AutoSwitchSettings, threshold: float,
    ) -> bool:
        """Priority rotation never lands at or above any configured line."""
        binding = self._binding(value, settings, threshold)
        return (
            headroom is not None and headroom > 0
            and binding is not None and not binding.over
        )

    def _rank_priority_candidates(
        self, *, oauth_candidates: list[str],
        usage: dict[str, dict | str | None], headroom: dict[str, float | None],
        current: str, active_enabled: bool, settings: AutoSwitchSettings,
        now: float, thresholds: Mapping[str, float],
        policies: Mapping[str, AccountPolicy],
        overload_backoff: Mapping[str, float] | None = None,
    ) -> tuple[list[str], bool, float | None, bool]:
        """Highest usable tier, then earliest weekly reset, with stable ties.

        Pure snapshot ranking, also used after the pre-switch refresh. Unknown
        reset times sort last within a tier; an eligible active account wins
        equal keys, so changing usage alone cannot cause ping-pong. Unlike the
        existing strategies, even at-limit/failover never selects an account
        at its switch line. Priorities do not bypass eligibility checks, nor
        the overload and refusal bars (``overload_backoff``).

        Returns the same four-tuple as ``_rank_candidates``; the last element
        is always False, since this ranking holds and polls rather than
        waiting on a recovery time.
        """
        def key(num: str) -> tuple[int, float]:
            reset = _seven_day_reset_ts(usage.get(num), now)
            return (-policies.get(num, AccountPolicy()).priority,
                    reset if reset is not None else float("inf"))

        active_key = (
            key(current)
            if active_enabled and self._priority_ready(
                usage.get(current), headroom.get(current), settings, thresholds[current]
            ) else None
        )
        ordered = [
            num for num in oauth_candidates
            if self._priority_ready(usage.get(num), headroom.get(num), settings, thresholds[num])
            and now >= ((overload_backoff or {}).get(num) or 0)
            and (active_key is None or key(num) < active_key)
        ]
        ordered.sort(key=key)  # Sequence order breaks candidate ties.
        return (
            ordered,
            any(headroom.get(num) is not None for num in oauth_candidates),
            _seven_day_reset_ts(usage.get(current), now),
            False,
        )

    def _arm_reset_wait(
        self, usage: dict[str, dict | str | None], *, truly_exhausted: bool
    ) -> tuple[datetime | None, float | None]:
        """Arm the bounded, reset-aware sleep an exhausted fleet takes (see
        ``_next_delay``) and return the earliest reset and the instant the
        sleep ends. Every tick that ends BLOCKED on a wait goes through here."""
        self._blocked_wait_long = True
        earliest, all_provable = self._earliest_recovery(usage)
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
        elif earliest_ts is not None:
            self._sleep_until_ts = earliest_ts + RESET_SLACK_S
        return earliest, earliest_ts

    def _stay_blind(
        self,
        binding: BindingWindow | None,
        entry: UsageEntry | None,
        spent_usage: dict[str, dict | str | None] | None = None,
    ) -> TickOutcome:
        """Keep a blind active account for want of a measured landing: a
        decision, so NO_ACTION. With every peer spent (``spent_usage``, their
        readings) it is a wait with an end, and ends BLOCKED so
        ``_next_delay`` honors it."""
        detail = (
            f"{_blind_detail(binding, entry)}; staying: no other "
            "account has a recent reading with room to spare"
        )
        outcome = TickOutcome.NO_ACTION
        if spent_usage is not None:
            earliest, _ = self._arm_reset_wait(spent_usage, truly_exhausted=True)
            outcome = TickOutcome.BLOCKED
            if earliest is not None:
                detail += "; earliest reset " + earliest.isoformat().replace(
                    "+00:00", "Z"
                )
        self._emit(NoSwitchEvent(reason="no-verified-target", detail=detail))
        return outcome

    def _rank_verified_landings(
        self, *, oauth_candidates: list[str], entries: Mapping[str, UsageEntry],
        usage: dict[str, dict | str | None], headroom: dict[str, float | None],
        settings: AutoSwitchSettings, now: float,
        thresholds: Mapping[str, float], policies: Mapping[str, AccountPolicy],
        overload_backoff: Mapping[str, float] | None = None,
    ) -> list[str]:
        """Where an ``active-stale`` move may land, best first.

        The move is made because the active account cannot be measured, so
        the landing has to be: a reading that is ``_reading_verified``, below
        every one of its own lines, with the hysteresis margin of room under
        each (the room a ``consume-first`` landing needs, for the same
        reason: the cooldown this move starts must not hold the engine on an
        account about to cross). The active's stored number is not compared
        against, since it is the one figure here that is not a measurement.

        Ordered as the strategy orders a forced move: by tier then soonest
        weekly reset under ``priority-consume-first``, soonest weekly reset
        under ``consume-first`` and ``weekly-first``, else most headroom
        against the account's own lines.
        """
        by_reset = settings.strategy in ("consume-first", "weekly-first")
        by_tier = settings.strategy == "priority-consume-first"
        ranked: list[tuple[tuple, str]] = []
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None or h <= 0 or not _reading_verified(entries.get(num), now):
                continue
            if now < ((overload_backoff or {}).get(num) or 0):
                continue  # barred (escaped or API-refused); staying needs no release
            room = self._room(usage.get(num), settings, thresholds[num])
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

    def _rank_candidates(self, **kw) -> tuple[list[str], bool, float | None, bool]:
        """``_rank_candidates_pass`` on the engine's own window set (see it for
        the arguments and the four-tuple). The entry point every tick caller
        uses."""
        return self._rank_candidates_pass(models=self._models, **kw)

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
        overload_backoff: dict[str, float] | None = None,
        # See `_no_return_account`: optional, defaulting to the global line
        # for every account, so a caller without per-account context behaves
        # exactly as this function did before per-account thresholds existed.
        thresholds: Mapping[str, float] | None = None,
    ) -> tuple[list[str], bool, float | None, bool]:
        """Filter and rank OAuth candidates for this tick's trigger.

        Returns ``(ordered, any_known, active_reset_ts, waiting_for_recovery)``.
        Pure — no emits, no state writes — so the consume-first two-phase
        commit can run it twice per tick: on the stored snapshot to decide
        provisionally, then on the escalated refetch to re-verify before
        switching. ``_rank_candidates`` (above) is the entry point every tick
        caller uses. A static method, so the "Next best" panel reaches it
        through the module-level ``rank_candidates_pass`` with no engine
        instance.

        ``waiting_for_recovery`` is the one thing the caller cannot re-derive
        without restating four conditions this method already evaluated: an
        EMPTY ``ordered`` from the at-limit escape means two different things.
        Either nothing was viable, or the escape ranked on recovery and every
        peer comes back later than the account we are on — a decision to WAIT,
        with an end the engine can name. Reported as the same generic block,
        the second would keep the ordinary cadence through a window already
        measured.
        """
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
        # One binding window per account under THIS snapshot's lines — the
        # consume-first phase-2 refetch hands in fresh `usage`, so nothing the
        # trigger computed is reused here.
        bindings = {
            num: _binding_at(usage.get(num), settings, models, thresholds[num])
            for num in (*oauth_candidates, current)
        }
        active_binding = bindings[current]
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
            num: (b.over if b is not None else None) for num, b in bindings.items()
        }
        if trigger in ("at-limit", "failover"):
            all_above = _every_candidate_above_threshold(
                oauth_candidates, over_by_account
            )
        else:
            all_above = _every_account_above_threshold(
                oauth_candidates,
                over_by_account,
                active_binding.over if active_binding is not None else None,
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
                scale=settings.threshold,
            )
            if all_above
            else 0.0  # unread unless all_above; never a live sentinel
        )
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

        def most_room(num: str, h: float) -> tuple:
            # Most raw headroom, the binding window's reset breaking an exact
            # tie: the all-above key, and a consume-first escape's below its
            # room bar. Clamped at zero: `pct` is copied through unclamped, so
            # a spent candidate at 100.5 would lose to one at 100.0 on half a
            # point this module calls noise.
            return (-max(h, 0.0), _binding_recovery_ts(usage.get(num), models, now))

        qualifying: list[tuple[tuple, str]] = []
        any_known = False
        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None:
                continue
            any_known = True          # it EXISTS and is readable either way
            recovery_ts = (
                _binding_recovery_ts(
                    usage.get(num),
                    models,
                    now,
                    threshold=thresholds[num],
                    weekly_threshold=settings.weekly_threshold,
                    scale=settings.threshold,
                )
                if all_above
                else 0.0
            )
            if h <= 0:
                # SPENT IS NOT DISQUALIFYING WHEN NOTHING CAN SERVE. A limited
                # session is pinned to the account it was on -- Claude Code
                # rebuilds its client on 401/403 and socket errors, never on
                # 429 -- so the wall is coming either way and the only choice
                # left is which account to be behind.
                #
                # "NOTHING CAN SERVE" IS `best_candidate_headroom`, never
                # `all_above`: over the THRESHOLD still leaves a peer holding
                # real quota. Admitting a spent candidate while a usable peer
                # exists would let the escape keys below pick it.
                #
                # BOTH RETURNS MUST BE PROVABLE. `_binding_recovery_ts` answers
                # `inf` for unknown AND for already past, which are opposite
                # facts: an active whose reset has passed can return at any
                # moment and must not lose to a peer hours out.
                #
                # `all_above` FIRST. For the escapes it ignores the active, so
                # an unmeasured one reads `(active_headroom or 0.0)` as spent;
                # `active_recovery_ts != inf` is what refuses that state (no
                # window means `inf`). This branch IS reached on failover --
                # the exhausted-fleet exit is downstream of the ranking.
                #
                # NO TEST CAN KILL `all_above` ALONE, and that is measured
                # rather than missing: both recovery values are read as
                # `... if all_above else 0.0`, so with it gone the margin below
                # compares 0.0 to 0.0 and refuses anyway. Do not read a green
                # suite as permission to delete it -- a precondition belongs in
                # its guard, not in a sentinel two variables away.
                if not (
                    all_above
                    and (active_headroom or 0.0) <= 0
                    and best_candidate_headroom <= SPENT_HEADROOM_PCT
                    and active_recovery_ts != float("inf")
                    and recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S
                ):
                    continue  # itself at its limit — never a target
            if num == no_return:
                continue  # the account we just left; see _no_return_account
            if now < ((overload_backoff or {}).get(num) or 0):
                continue  # backed off after an `overloaded` departure; see _perform
            binding = bindings[num]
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
                else (100.0 - h) >= thresholds[num]
            )
            reset_ts = (
                _seven_day_reset_ts(usage.get(num), now)
                if consume_first or weekly_first
                else None
            )
            # A forced (proactive) move first prefers targets with the
            # hysteresis margin of room: one a few points under its line would
            # need leaving again within the cooldown it is about to start.
            tight = trigger == "proactive" and room < settings.hysteresis_pct
            if by_recovery_axis and (
                recovery_ts >= active_recovery_ts - RECOVERY_HYSTERESIS_S
            ):
                # A sliver is worth moving to only if it comes back
                # meaningfully sooner than the account we are on; otherwise
                # wait. This gates admission and the room key below orders
                # whoever passes, so the two never disagree about the winner.
                continue
            if trigger in ("proactive", "consume-first"):
                # Landing must be healthy: an account at/over any of its own
                # lines would re-trigger on the very next tick. At-limit and
                # failover are escapes that skip this whole block — any account
                # with real headroom beats a blocked or dead one.
                if over and not all_above:
                    continue
                if all_above:
                    # Checked before the strategies, because with nothing under
                    # its lines the strategy question is moot: consume-first
                    # exists to spend perishable WEEKLY quota, and every account
                    # here is about to be blocked on a window. Both strategies
                    # want the account with the most room, so both take this
                    # gate and the matching key below. (Ordering matters: `if
                    # consume_first` catching first filtered on weekly ordering
                    # while the key sorted on room, two different axes, and
                    # left consume-first users with no anti-flap guard at all.)
                    if not _all_above_margin_met(h, active_headroom or 0.0):
                        continue
                elif consume_first:
                    # Purely proactive on reset ordering: below the threshold,
                    # only move to accounts whose weekly window resets sooner
                    # than the active one (above the threshold we must move, so
                    # any healthy account qualifies and the sort picks soonest).
                    if trigger == "consume-first" and (
                        reset_ts is None
                        or active_reset_ts is None
                        or reset_ts >= active_reset_ts
                    ):
                        continue
                    # ...and only with room to spend it: at least the hysteresis
                    # margin under every one of its lines. The move is
                    # opportunistic, and the cooldown it starts would hold auto on
                    # a target a few points short of its line while it crosses it
                    # and runs out (measured: 5h 85% under a 90 line, landed on,
                    # 92/93/99% held by cooldown, the session limit hit at 100%).
                    if trigger == "consume-first" and room < settings.hysteresis_pct:
                        continue
                elif active_headroom is not None:
                    # best: the candidate must beat the active account by the
                    # full hysteresis margin (a one-way move like 99%→89%
                    # qualifies; near-line pairs can't flap back). Measured in
                    # policy headroom, so a 7d 93% candidate under a 97 line
                    # beats a 5h 95% active under 85 — raw headroom (7 vs 5)
                    # would park on the account about to hit its limit.
                    if lh - active_lh < settings.hysteresis_pct:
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
                # account room again. A spent candidate the guard above
                # admitted scores 0, not below it: `pct` is copied through
                # unclamped, so 100.5 would otherwise lose to 100.0 on half a
                # point this module calls noise, and the reset decides (see
                # `most_room`).
                #
                # REVERSED UNDER THE AT-LIMIT WAIT (`by_recovery_axis`): every
                # peer it admits holds a sliver at most, where a headroom edge
                # is noise and the only question left is who returns first.
                # Room breaks an exact tie there.
                neg_room, reset = most_room(num, h)
                key: tuple = (reset, neg_room) if by_recovery_axis else (neg_room, reset)
            elif consume_first or (weekly_first and trigger == "proactive"):
                # Soonest weekly reset first (unknown resets sort last), most
                # headroom breaks ties, then sequence order.
                #
                # weekly-first reaches this arm only on `proactive`, where every
                # candidate passed the landing gate, so the `over` tier is
                # constant. The servability tier is not: a weekly line above 97
                # admits a candidate with <= SPENT_HEADROOM_PCT raw headroom,
                # which sorts after every servable one. So weekly-first lands
                # on the soonest weekly reset among servable candidates.
                #
                # An at-limit or failover escape takes upstream's tier below
                # over this key (#305). The all-above states never reach this
                # arm; they rank on room.
                #
                # TIERED, because `disabled-active` and `failover` reach this
                # arm with NO admission axis (both skip the landing gate), and
                # an untiered weekly key takes whichever quota perishes
                # soonest however little that account can serve.
                #
                # TWO TIERS AND NOT ONE. Servability and landing health are
                # different bars — `h > SPENT_HEADROOM_PCT` against
                # `h > 100 - threshold`, which the user sets — and above 97
                # the landing gate calls a spent account a legal landing.
                # Folded together, health hides servability inside its own top
                # level. Their order is immaterial and needs no test:
                # servable-but-unhealthy requires a threshold under 97 and
                # spent-but-healthy over it, so no ONE fleet can hold both --
                # and it takes both to order a pair differently.
                # `tight` leads the key. The Next best panel reads this pass's order (`tui.autoview._engine_order`).
                key = consume_first_rank_key(
                    usage.get(num),
                    thresholds[num],
                    now,
                    models,
                    weekly_threshold=settings.weekly_threshold,
                    scale=settings.threshold,
                    tight=tight,
                )
            else:
                key = (-lh,)
            if trigger in ("at-limit", "failover") and not all_above:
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
            qualifying.append((key, num))
        # Ascending by the strategy's key; list order (sequence order) breaks ties.
        qualifying.sort(key=lambda t: t[0])
        ordered = [num for _, num in qualifying]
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
        return ordered, any_known, active_reset_ts, waiting

    # -- adaptive usage scheduling ---------------------------------------------

    def _collect_scheduled_usage(
        self,
        current: str,
        quarantined: set[str] = frozenset(),
        *,
        threshold: float | None = None,
        overloaded: bool = False,
        weekly_threshold: float | None = None,
    ) -> tuple[dict, dict[str, dict | str | None], dict[str, float | None]]:
        """Two-phase usage collection with an O(1) baseline.

        Phase A fetches the active account (when its persisted poll plan says
        it is due — poll_policy's urgent mode is what tightens that cadence
        near the band) plus every due candidate (stalest data first —
        never-fetched, then oldest fetch; a due row has no decision value, so
        one left queued would drop out of the ranking); everyone else is
        served from the usage store. Phase B refetches ALL candidates and recomputes
        before any switch decision when a switch could be near: one of the
        active account's windows within ``ESCALATION_MARGIN_PCT`` of its own
        switch line, or active usage unknown (failover must not run on stale
        candidate data). Not while the active account is blind below its
        lines (``_active_reading_blind``): its reading cannot move, and the
        tick reads the landings itself once it may leave.
        At-limit, proactive, and ordinary unknown-usage failover selection
        never runs on the pre-escalation snapshot — those triggers imply the
        escalation condition. Neither ``disabled-active`` nor ``overloaded``
        implies it (a disabled active, or one the trace's own 5xx burst is
        escaping, can each read comfortably below the band), so both are
        named explicitly in ``escalate`` below rather than arriving through a
        headroom condition (the deliberate exception: an owned-and-expired
        active is excluded above, so a post-idle-hold failover can run
        without escalating). The consume-first trigger can fire outside the
        escalation band, so it instead decides *provisionally* on the stored
        snapshot and, only when a switch would fire, re-runs an escalated
        collection and re-verifies the choice in ``_tick_inner`` (two-phase
        commit), plus a per-target ``UsageEntry.fresh`` gate (or a live hold
        from ``cswap import-usage``, which stands in for freshness while it
        lasts) before performing.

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
        # Quarantined accounts can never be switch targets, so spending a
        # baseline poll (or an escalation fetch) on one is wasted.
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
        # `_replan_new_active`'s post-switch deferral (POST_SWITCH_REPLAN_DEFER_S)
        # can leave `nextPollAt` further out than any jittered *normal* active
        # cadence could ever schedule from `fetchedAt` — the deferral term, not
        # the interval, is what is holding the row not-due, and that deferral
        # exists only to give an on-demand caller's own poll-due check a
        # moment to be beaten by a free header reading (see poll_policy.py);
        # the engine's own scheduled cadence must not honor it, or a reading
        # already stale at switch time stays decision-trusted for the whole
        # window. `record_header_reading` pushes `nextPollAt` out the
        # same way (to `lastAttemptAt + CANDIDATE_MAX_INTERVAL_S`; a row never
        # attempted keeps a plan in place, and with none is given `now`), but that
        # is the intended cadence for a row fed by free readings, not a stuck
        # defer, so the `next_poll_at - now <= POST_SWITCH_REPLAN_DEFER_S`
        # check below keeps this scoped to a plan still inside the post-switch
        # window instead of firing on every header-fed active slot.
        # The trade, stated outright: outside this window (`next_poll_at -
        # now > POST_SWITCH_REPLAN_DEFER_S`), a header-fed reading can decide
        # for the active slot until `nextPollAt` (`lastAttemptAt +
        # CANDIDATE_MAX_INTERVAL_S`, i.e. up to ~600s since the last real
        # endpoint attempt), but only once 300s+ has passed with no fresh
        # header reading on that slot: with a request at least every 30s (the
        # pin's own per-slot header throttle), `fetchedAt` stays under ~60s
        # old, and a pin 429 still marks the slot walled out-of-band
        # regardless (`UsageStore.mark_at_limit`, independent of this poll
        # cadence). The same `next_poll_at - now <= POST_SWITCH_REPLAN_DEFER_S`
        # scoping also matches a header-fed row in its last 30s, pulling it
        # forward by at most that much, which is harmless. A widened post-429
        # interval (necessarily above the active ceiling) is excluded from this
        # check by the `<= ACTIVE_MAX_INTERVAL_S` clause below, but
        # `stale_candidate_plan` above matches any `poll_interval_s >
        # ACTIVE_MAX_INTERVAL_S`, so a post-429 plan on the active is still
        # forced through once its reading is 300s old (pre-existing behavior).
        stale_active_plan = (
            active_pre is not None
            and active_pre.age_s is not None
            and active_pre.age_s >= poll_policy.ACTIVE_MAX_INTERVAL_S
            and active_pre.next_poll_at is not None
            and active_pre.fetched_at is not None
            and (active_pre.poll_interval_s or 0.0)
            <= poll_policy.ACTIVE_MAX_INTERVAL_S
            and active_pre.next_poll_at
            > active_pre.fetched_at
            + poll_policy.ACTIVE_MAX_INTERVAL_S * (1.0 + poll_policy.JITTER_FRAC)
            and active_pre.next_poll_at - now <= poll_policy.POST_SWITCH_REPLAN_DEFER_S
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
            or stale_active_plan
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
            due = due_candidates(candidates, pre, now)
            if not due:
                # Disabled accounts are never ranked; one is polled per tick,
                # and only when no switchable candidate is due, for the
                # store-only display surfaces (menu bar, TUI auto screen).
                disabled = [
                    n
                    for n in self.switcher.disabled_account_numbers()
                    if n != current and n not in quarantined
                ]
                due = due_candidates(disabled, pre, now)[:1]
            plan.update(due)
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
            # A candidate-style or post-switch-deferred plan on the active
            # slot is deliberately overridden after the active age cap;
            # every other baseline nomination preserves a valid future plan
            # under the store lock.
            scheduled=not (stale_candidate_plan or stale_active_plan),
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
        waiting_blind = _active_reading_blind(entries.get(current), now) and not any(
            pct >= window_line(label, threshold, weekly_threshold)
            for label, pct, _ in active_windows
        )
        escalate = bool(candidates) and (
            # A disabled or overloaded active switches on ANY headroom,
            # including one well below the band, which satisfies neither leg
            # below: without this the choice runs on candidate rows up to
            # CANDIDATE_MAX_INTERVAL_S old, i.e. onto an account it never
            # fetched that tick.
            self.switcher.is_account_disabled(current)
            or overloaded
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
            # a target. Preserve any plan at or beyond the all-exhausted wake
            # cadence (plan_after_fetch plans an exhausted row at exactly
            # that) instead of refetching that token.
            for num in tuple(escalation_fetch):
                if _parked_exhausted(
                    entries.get(num), usage.get(num), self._models, now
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
        switch_detail: str = "",
    ) -> TickOutcome:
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
                    trigger=trigger,
                    from_ref=_ref(current, current_email) if current else None,
                    to_ref=_ref(number, email),
                    dry_run=True,
                    detail=switch_detail,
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
        # state lock.
        with self._state_lock():
            state = self._read_state()
            if (
                trigger in ("proactive", "consume-first", "priority", "active-stale")
                and self._in_cooldown(state)
            ):
                self._emit(NoSwitchEvent(reason="cooldown"))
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
                reason = (result or {}).get("reason", "")
                if reason == "target-credential-dead":
                    # Freshening (`_freshen_target`) only catches a near-
                    # expiry token; `switch_to`'s own liveness probe just
                    # proved this one dead right now, after `_perform`
                    # already committed to it. The quarantine write itself
                    # cannot happen here: `_mutate_state` takes this same
                    # non-reentrant `_state_lock`, so the caller quarantines
                    # once this raise has unwound out of the `with` above.
                    detail = (result or {}).get("message", "")
                    raise _CandidateDead(number, email, detail)
                if reason == "target-credential-unconfirmed":
                    # A real 401 whose escalation gave no verdict (consume-
                    # busy, transient, store-unmirrored) — `switch_to` did
                    # not strike the slot, and neither do we; advance to the
                    # next candidate instead of stopping the tick here and
                    # reporting a refused slot as "already-active".
                    detail = (result or {}).get("message", "")
                    raise _CandidateDead(number, email, detail, confirmed=False)
                self._emit(
                    NoSwitchEvent(reason="already-active", detail=reason)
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
            if trigger == "overloaded" and state["lastSwitchFrom"] is not None:
                self._overload_backoff[str(state["lastSwitchFrom"])] = (
                    self.clock() + OVERLOAD_BACKOFF_S
                )
            atomic_write_json(self.state_path, state)

        # No explicit `_message_trace_offset` reset here: the switch changes
        # `current`, and `_tick_inner` re-baselines off that on the very
        # next tick -- see `_message_trace_key`'s comment in `__init__`.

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
                trigger=trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=warnings,
                detail=switch_detail,
            )
        )
        return TickOutcome.SWITCHED

    # -- helpers --------------------------------------------------------------

    def _binding(
        self, value: dict | str | None, settings: AutoSwitchSettings, line: float
    ) -> BindingWindow | None:
        """The window binding this account under the tick's lines (see
        ``lines.binding_window``), or None when it reports no window. ``line``
        is the account's effective threshold from the tick's map. Reads
        only ``self._models`` and the ``settings`` it is handed, never
        ``self.settings``: a tick snapshots its settings once, and the ranking
        helpers are exercised directly on bare engines."""
        return _binding_at(value, settings, self._models, line)

    def _room(
        self, value: dict | str | None, settings: AutoSwitchSettings, line: float
    ) -> float | None:
        """Points left before this account's nearest line under the tick's
        lines (see ``lines.line_room``), or None when it reports no window.
        Same inputs as ``_binding``."""
        return _room_at(value, settings, self._models, line)

    def _in_cooldown(self, state: dict) -> bool:
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)):
            return False
        return (self.clock() - last) < self.settings.cooldown_seconds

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

    def _earliest_recovery(
        self, usage: dict[str, dict | str | None]
    ) -> tuple[datetime | None, bool]:
        """Earliest moment any account becomes usable again (UTC), and whether
        every blocked account could prove one.

        Per account that's the *latest* reset among its ≥100% relevant
        windows — an account blocked on both 5h and a scoped weekly limit
        isn't usable when the 5h rolls over — then the minimum across
        accounts, the active one included (its recovery also ends the
        blocked state). A blocked account whose exhausted windows carry no
        reset time at all could recover at any moment. That does not erase
        what the others proved, so it is reported as the second element
        rather than by discarding the first: the caller ANNOUNCES the
        earliest provable moment and keeps the bounded blocked-cadence
        re-check, rather than sleeping toward a reset that peer may beat."""
        earliest: float | None = None
        all_provable = True
        now = self.clock()
        for value in usage.values():
            if not isinstance(value, dict):
                continue
            blocked = [
                resets_at
                for _, pct, resets_at in oauth.relevant_windows(value, self._models)
                if pct >= 100.0
            ]
            if not blocked:
                continue  # not exhausted — doesn't gate the blocked state
            usable_at = _limiting_reset_ts(value, self._models)
            if usable_at is None or usable_at <= now:
                all_provable = False  # could return at any moment — don't oversleep
                continue
            if earliest is None or usable_at < earliest:
                earliest = usable_at
        if earliest is None:
            return None, all_provable
        return datetime.fromtimestamp(earliest, tz=timezone.utc), all_provable

    def _emit(self, event: AutoSwitchEvent) -> None:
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

    def stop(self, reason: str = "stopped") -> None:
        """Ask ``run_loop`` to exit; wakes it from any sleep. Safe to call
        before the loop starts — the stop is never cleared, so the loop
        exits immediately (engines are single-use).

        A LIVE engine's stop writes one ``<ts> auto off: <reason>`` decision-log
        line; ``reason`` is a short caller label, never account text.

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

        Never touches the switcher's write suppression:
        that flag is thread-local, set only by this
        engine's own tick on its own thread, and a stop can land from
        elsewhere (the TUI, a SIGTERM handler outside the tick's own frame).
        Clearing it here on the tick's thread, ahead of ``_stop``, would let
        a tick past the ``_stop`` gates in ``_tick_inner``/``_next_delay``
        but not yet at ``_settle_login_restore``'s flag check, read False and
        write. Left to clear itself: ``_tick_inner`` sets it fresh every
        tick to ``self.dry_run``, and ``run_loop``'s own ``finally`` clears
        it unconditionally on every exit path, this ``stop()``'d
        one included -- the thread this engine last ticked on is not
        retired, the TUI hands it straight to the next refresh or
        user-initiated switch through the one shared executor pool, and a
        stale flag left there would suppress a write for an engine that
        never asked for it.
        """
        self._stop.set()
        self._wake.set()
        with self._stop_lock:
            if self._live_lock is None:
                return          # already released; idempotent and reentrant
            lock, self._live_lock = self._live_lock, None
            # Once: `dry_run` is the gate and flips just below, so a deferred
            # release re-enters with it True. Not via `_emit`/`on_event` (see
            # the stuck-tick warning below); a failed write never strands the lock.
            if self.settings.decision_log and not self.dry_run:
                try:
                    if self._decisions is None:
                        self._decisions = decision_logger(self.switcher.backup_dir)
                    self._decisions.info("%s auto off: %s", _now_iso(), reason)
                except Exception as exc:  # noqa: BLE001 — the lock comes first
                    _logger.warning(f"auto-off decision line not written: {exc}")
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

    def _unheard_report(self) -> dict | None:
        """The state file's open report this LIVE engine has yet to take up."""
        if self.dry_run:
            return None
        report = _open_report(self._read_state(), self.clock())
        return report if report and report["at"] > self._heard_at else None

    def _take_up_report(self) -> dict | None:
        """The report the next tick acts on. Its kind counts only when the
        refusal or burst is newer than every report taken up before, and at
        most ``REPORT_WAIT_S`` old."""
        report = self._unheard_report()
        if report is None:
            return None
        kind_at = _stamp(report, "kindAt")
        counts = (
            kind_at is not None
            and kind_at > self._heard_at
            and self.clock() - kind_at <= REPORT_WAIT_S
        )
        self._heard_at = report["at"]
        return report if counts else {**report, "kind": None}

    def _listen_for_reports(self, done: threading.Event) -> None:
        """Cut the sleep short when a report arrives, until ``done``."""
        while not done.wait(REPORT_POLL_S):
            try:
                if self._unheard_report() is not None:
                    self.wake()
            except Exception:  # noqa: BLE001 -- the next look asks again
                _logger.debug("report listener failed", exc_info=True)

    def _answer_report(self, delay: float) -> None:
        """Tell the `report_reply` caller when this engine looks next."""
        report, self._report = self._report, None
        if report is None:
            return
        until = self._sleep_until_ts
        answer = {
            "at": report["at"],
            "until": self.clock() + delay if until is None else until,
        }
        try:
            self._mutate_state(lambda state: state.update(reportAnswer=answer))
        except Exception as exc:  # noqa: BLE001 -- the sleep matters more
            _logger.warning(f"report answer not written: {exc}")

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

    def _next_delay(self, outcome: TickOutcome) -> float:
        interval = self.settings.interval_seconds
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
        elif outcome is TickOutcome.NO_ACTION and self._settle_wait_until is not None:
            # The last settle said WAITING -- either the floor since
            # the live store's own write hasn't passed yet (armed at
            # write_time + floor + margin), or one of the TRANSIENT
            # refusals past the floor already (a lock held elsewhere, a
            # backup read that failed this instant), which re-arm at
            # now + margin instead so this recheck lands just past the
            # margin rather than racing the floor a second time. Either
            # way: recheck just past it rather than on the ordinary
            # cadence, which could be minutes. Real wall time again,
            # matching how `_settle_wait_until` itself was computed. Capped
            # at `interval`: a write time read as FUTURE (clock skew, a bad
            # mtime) must not sleep the engine past its own ordinary
            # cadence either.
            return min(max(self._settle_wait_until - time.time(), 0.1), interval)
        # ±10% jitter so multiple machines don't synchronize their API hits.
        delay = self._respect_poll_plan(interval * (0.9 + 0.2 * random.random()))
        # `_respect_poll_plan`'s own
        # collect (`usage_entries_by_account` -> `_resync_rotated_backup`'s
        # no-drift adopt) can itself make a restore pending ON DISK, with
        # no signal reaching `_settle_wait_until` above -- that check ran
        # BEFORE this call. Recheck now that the delay is computed, and cap
        # it the same way an already-armed wait would.
        #
        # Stop-gated, same reason `_respect_poll_plan` guards itself just
        # above (see its own docstring): `run_loop` calls this on the
        # tick's own thread AFTER `tick()` has returned, so a `stop()`
        # landing in that gap may already have handed LIVE to a successor
        # by the time this recheck runs -- performing the write here would
        # do it for an engine that no longer holds LIVE.
        if self._stop.is_set():
            return delay
        # A suppressed WAITING leaves `_settle_wait_until` unarmed (see
        # `_settle_or_arm_wait`'s own docstring) -- guard on it too, not
        # just the outcome, or this falls back to the ordinary cadence
        # already computed above instead of a `None` arithmetic error.
        #
        # Guarded the same way `_respect_poll_plan` guards itself: this
        # runs OUTSIDE `tick()`'s own try, on `run_loop`'s thread AFTER
        # `tick()` has returned, and `_settle_or_arm_wait`'s pre-try reads
        # (`_get_sequence_data()` on a torn ``sequence.json``) can raise --
        # unguarded, that reaches `run_loop`'s catch-all as a second
        # ErrorEvent for the same tick. Best-effort: the unshortened delay
        # already computed above is always safe.
        try:
            if (
                self._settle_or_arm_wait() is LoginRestoreOutcome.WAITING
                and self._settle_wait_until is not None
            ):
                delay = min(delay, max(self._settle_wait_until - time.time(), 0.1))
        except Exception:
            pass
        return delay

    def _respect_poll_plan(self, delay: float) -> float:
        """Shorten a normal-cadence sleep to the store's own next-poll time.

        Takes the min over every row the planner could fetch, plus the
        active account unconditionally: a candidate's reset-driven wake
        (``plan_after_fetch`` pins its ``next_poll_at`` to its own reset)
        must cut the sleep too, or a reset that makes a candidate
        immediately due waits for the active row's cadence instead.

        Fetchable is a STRUCTURAL test and a STORE-level test, and a row
        excluded by either must not vote — ``record()`` writes
        ``nextPollAt`` only on its success branch, so an unfetchable row's
        plan is frozen wherever it was left and would otherwise pin every
        sleep at ``URGENT_INTERVAL_S`` forever:

        - structurally: ``{current} | switchable_account_numbers() -
          quarantined`` mirrors the candidate list ``_collect_scheduled_usage``
          builds — a disabled slot or one in the engine's own quarantine
          ledger is never planned or fetched regardless of its stored state;
        - at the store: ``due_candidates`` additionally skips a row that is
          ``sentinel``, in backoff, a dead token (e.g. quarantined by
          ``authDeadStrikes``), or already at its hourly attempt cap
          (``ATTEMPTS_PER_HOUR_MAX`` — ``reserve()`` would refuse it too)
          even though it passed the structural test — same reason, a
          different mechanism recording it.

        The active row is exempt from the store-level test (it always votes
        when eligible at all), matching every other call site that reads its
        usage unconditionally; a sentinelled OR backed-off active (e.g. an
        hour-scale post-429 backoff, where ``last_good`` stays decision-
        trusted so the tick reads healthy) can still pin a sleep at a past
        deadline for as long as that state lasts — bounded only by the
        backoff's own expiry, not by anything in this function or in
        ``tick()``.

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

        ``current is None`` (an unmanaged or absent login) is a TICK-class
        exemption, not a row-class one: ``tick()`` returns ``NO_ACTION``
        before ever calling ``_collect_scheduled_usage`` in that state, so no
        candidate can be fetched this tick regardless of its plan — a due
        candidate's vote could never be honoured, so it must not be counted.
        """
        if self._stop.is_set():
            return delay
        try:
            current = self.switcher.current_account_number()
            if current is None:
                return delay
            now = self.clock()
            state = self._read_state()
            quarantined = set(
                state.get("quarantine", {})
                if isinstance(state.get("quarantine"), dict)
                else {}
            )
            votable = set(self.switcher.switchable_account_numbers()) - quarantined
            votable.add(current)
            entries = self.switcher.usage_entries_by_account(fetch=set())
            due_ats = [
                entry.next_poll_at
                for num, entry in entries.items()
                if entry.next_poll_at is not None
                and num in votable
                and (
                    num == current
                    or not (
                        entry.sentinel
                        or entry.in_backoff(now)
                        or entry.token_dead()
                        or entry.attempts_in_window
                        >= poll_policy.ATTEMPTS_PER_HOUR_MAX
                    )
                )
            ]
            if not due_ats:
                return delay
            due_in = min(due_ats) - now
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
        """Tick forever (until :meth:`stop`); a failing tick never kills it.

        `finally` marks the engine off (`dry_run = True`), drops the LIVE lock
        and announces the exit for every path but `stop()`'s own — that one
        already released it under `_stop_lock` and decided `dry_run`;
        releasing here too would race it for `_live_lock` and can make it skip
        that flip.
        """
        done = threading.Event()
        listener = threading.Thread(
            target=self._listen_for_reports, args=(done,),
            name="cswap-reply-listener", daemon=True,
        )
        try:
            listener.start()
            # Once per loop, not per tick: a settings key nothing reads would
            # otherwise leave the loop running on a default with no trace of why.
            log_unrecognized_keys(self.switcher.backup_dir)
            while True:
                # Clear at the top, not after the wait: a wake() racing a wait
                # timeout is then never lost — the tick right after this
                # clear already sees whatever settings that wake announced.
                self._wake.clear()
                if self._stop.is_set():
                    return 0
                if self._consumer_gone:
                    return 0
                try:
                    self._report = self._take_up_report()
                    outcome = self.tick()
                    delay = self._next_delay(outcome)
                    self._answer_report(delay)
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
                except Exception as e:  # pragma: no cover - tick() already guards
                    self._emit(
                        ErrorEvent(message=f"{type(e).__name__}: {e}", transient=True)
                    )
                    # Not `_next_delay(ERROR)`: that is the function that may
                    # itself have just raised. Same +-10% jitter by hand so a
                    # fleet-wide fault doesn't poll it in lockstep.
                    delay = self.settings.interval_seconds * (0.9 + 0.2 * random.random())
                self._wake.wait(delay)
        finally:
            done.set()
            if listener.is_alive():
                listener.join()
            if not self._stop.is_set():
                reason = "consumer gone" if self._consumer_gone else "unhandled error"
                event = ErrorEvent(message=f"engine stopped: {reason}", transient=False)
                # THE LINE FIRST, THEN THE FLIP: `_emit` logs only while
                # `dry_run` is False, and the badge (`not engine.dry_run`)
                # redraws on this very event. So write the line here, flip,
                # and `_emit` writes nothing. `auto off:` stays `stop()`'s;
                # the watchers read a crash by this line. A failed write never
                # strands the lock.
                try:
                    if self.settings.decision_log and not self.dry_run:
                        if self._decisions is None:
                            self._decisions = decision_logger(self.switcher.backup_dir)
                        self._decisions.info("%s %s", event.ts, event.human())
                except Exception as exc:  # noqa: BLE001 — the lock comes first
                    _logger.warning(f"engine-stopped decision line not written: {exc}")
                finally:
                    self.dry_run = True
                    self._release_live()
                self._emit(event)
            # UNCONDITIONALLY, on both exit paths. This runs on the
            # worker's own thread, after its last tick, so it never races
            # `stop()` (which never touches this thread-local flag at all
            # -- see `stop()`'s own docstring). The TUI's thread workers
            # share ONE executor pool, so a thread this engine no longer
            # ticks on is not retired, it is handed to the next refresh or
            # user-initiated switch -- leaving the flag conditioned on
            # `_stop` left it True there whenever `stop()` was the exit,
            # and the next job on that thread read "waiting: write
            # suppressed" for an engine that had already stopped.
            self.switcher._suppress_login_restore_write = False


# A direct module-level name, not `AutoSwitchEngine._rank_candidates_pass`: a
# caller that only wants the (pure, static) ranking -- the "Next best" panel --
# needs no engine instance to reach it.
rank_candidates_pass = AutoSwitchEngine._rank_candidates_pass
