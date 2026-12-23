"""Per-account usage table: last-known-good measurements + fetch/backoff state.

Replaces the all-or-nothing 15s snapshot that previously lived in
``cache/usage.json`` (now ``schemaVersion: 2``; a version-less legacy file is
treated as empty — its data had a 15s shelf life anyway). One failed round
trip no longer blanks every account: a failure updates the error/backoff
fields and never touches the last-good measurement (stale-on-error). The
table is shared by ``--list``/``--status`` (on-demand refresh of stale
entries) and ``cswap auto`` (scheduled polling), so each learns from the
other's fetches.

The store persists only *measurements* (``lastGood``) and *fetch state*
(failures, backoff, poll schedule). Sentinel states ("api key",
"token expired", ...) are derived fresh by the collector on every pass and
overlaid on the read model (``UsageEntry.sentinel``) — never written to disk,
so a stale sentinel can't outlive the condition that produced it.

Locking protocol (never holds the lock across network I/O):
(a) lock → read, decide/claim the fetch set (stamp ``claimUntil``) → unlock;
(b) fetch with no lock held;
(c) lock → re-read, merge outcomes, clear the claim, write → unlock.
The bounded lease lets concurrent collectors skip accounts another process is
still fetching; recording the outcome releases it and a crashed claimer ages
out. The collector records per *batch*, so a fast account's lease is held
until its batch's slowest fetch lands — the lease TTL is sized for the whole
batch, not one request.
"""

from __future__ import annotations

import logging
import json
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from claude_swap.locking import FileLock
from claude_swap import oauth
from claude_swap.poll_policy import (
    ATTEMPT_WINDOW_S,
    ATTEMPTS_PER_HOUR_MAX,
    CANDIDATE_MAX_INTERVAL_S,
    EDGE_BACKOFF_S,
    EXHAUSTED_INTERVAL_S,
    JITTER_FRAC,
    NO_PLAN_ERROR,
    NO_PLAN_POLL_INTERVAL_S,
    POST_429_MIN_INTERVAL_S,
    RECENT_429_WINDOW_S,
    RESET_SLACK_S,
    SERVE_TTL_S,
    parse_reset_ts,
)
from claude_swap.settings import atomic_write_json

_logger = logging.getLogger("claude-swap")

SCHEMA_VERSION = 2

# Freshness is the reader's judgment per purpose, not a global TTL.
# SERVE_TTL_S (re-exported from poll_policy — fresher than this → serve
# without fetching) doubles as the per-account sustained-rate governor: see
# poll_policy's module docstring for the measured budget it must stay under.
STALE_OK_S = 300.0  # trusted for switch decisions; older → headroom unknown
# Covers the bounded refresh + usage path, the full inventory's stagger, and
# executor queueing, so another surface cannot reclaim a request that is still
# in flight. A crashed collector waiting 90s remains below the provider-safe
# polling interval.
CLAIM_TTL_S = 90.0  # in-flight claim window: skip just-claimed accounts
LEGACY_CLAIM_TTL_S = 10.0  # additive-schema overlap with older collectors

# Fallback span for `UsageStore.mark_at_limit` when the walled row carries no
# stored reading to key its expiry on (the widest ordinary window: 5h).
WALL_FALLBACK_S = 18000.0
# A later fetch lifts a mark only with every window under this: a reading of 99%
# has been seen under a minute before a real refusal.
WALL_LIFT_PCT = 95.0
# How long `UsageStore.mark_refused` keeps an account out of the engine's
# landing pick (the span, and the reason, of autoswitch's `OVERLOAD_BACKOFF_S`).
REFUSAL_BAR_S = 900.0


def _live_claim(
    claim_until: float | None, last_attempt_at: float | None, now: float
) -> bool:
    """Whether a collector's fetch lease on a row is still live.

    ``claim_until`` (the fenced lease) wins when present; rows written by an
    older process fall back to ``lastAttemptAt`` + ``LEGACY_CLAIM_TTL_S``.
    The single source of truth for claim liveness — ``UsageEntry.claimed``,
    ``entries()``, and ``_row_eligible`` must all agree, or concurrent
    collectors double-fetch. (``record()`` deliberately checks only the
    fenced form; see its comment.)
    """
    if claim_until is not None:
        return now < claim_until
    return (
        last_attempt_at is not None
        and (now - last_attempt_at) < LEGACY_CLAIM_TTL_S
    )

# Deliberate staleness (a scheduler cadence not yet due or its poll not yet
# attempted, a live fetch lease, or a live hold from `cswap import-usage`)
# extends decision trust past STALE_OK_S, but never past this ceiling: an
# account with nothing scheduled must eventually read as unknown so the
# unknown-path machinery (escalate-all, unhealthy ticks, verified failover)
# takes back over. A row
# whose last poll attempt FAILED does not use this ceiling UNLESS it is also
# held: it is capped at poll_policy.POST_429_MIN_INTERVAL_S instead (see
# UsageStore.entries), whatever Retry-After or any window reset says — a
# throttled or erroring account must go unknown for decisions quickly, not
# stay trusted on the strength of a stale measurement, unless another
# machine is actively handing it readings, in which case the hold keeps it
# trusted up to this wider ceiling instead.
TRUST_MAX_AGE_S = 3600.0

# Failure backoff when the server sent no Retry-After: 30s · 2^(n-1), capped.
BACKOFF_BASE_S = 30.0
BACKOFF_CAP_S = 600.0
# Exponent clamp: a permanently failing account increments its failure count
# forever, and 2**n stops converting to float at n >= 1024 (OverflowError).
# The curve already saturates at BACKOFF_CAP_S by shift 5, so any cap above
# that is behaviour-preserving.
BACKOFF_MAX_SHIFT = 32

# The usage endpoint enforces a request budget on non-first-party
# User-Agents (proven: an idle token, polling alone trips it;
# poll_policy documents the measured shape — an hour-scale window, exact edge
# algorithm undocumented). Nothing below depends on whether the budget is
# scoped to the account/org or to the token — the wait comes from the
# server's own deadline either way. Cumulative polling from cswap's own
# surfaces is what saturates it.
# Retry-After tells the rules apart:
# - "Retry-After: 0" = the saturated-budget edge: the trailing hour's budget
#   is spent and frees only as old requests age out, so immediate retries
#   mostly prolong the oscillating state. Wait at least
#   poll_policy.EDGE_BACKOFF_S before probing again.
# - "Retry-After: N>0" = the burst rule (several rapid requests on one token
#   → hard block; measured: accurate, counts down, not extended by probing).
#   Honored as the wait, up to a safety cap so a pathological header can
#   never park an account for hours.
# The cap spans the usage endpoint's ~1h rolling window: a saturating burst
# blocks the token for up to a full trailing hour, and the server's Retry-After
# reports that horizon accurately — it counts down to a fixed wall-clock
# deadline and is NOT re-armed by probing (measured: three probes in one
# episode all reported the same deadline). Capping below it (the old 900s) just
# meant re-probing two or three times inside a block that was going to last the
# full window anyway — wasted requests against the very budget we are trying to
# let recover, with no benefit. Honoring the whole Retry-After spends one
# request per block instead. The cap still bounds a pathological header to one
# window, never hours.
#
# Honoring it EXACTLY is not enough: the retry lands ON the deadline, where
# the server is not reliably ready. Measured over this machine's whole log
# (the "21 of 36"/"2 of 38" figures
# do reproduce under the method below, on the OTHER of its two valid
# readings; the figures below use the OPENING-deadline reading, those use
# the LAST-deadline reading (see METHOD for why); these figures age as the log grows —
# re-derive rather than trust them verbatim, using the method below), 20 of
# 35 lapses re-blocked within 900s
# of their own deadline (+2s..+887s), each earning a fresh full hour; the
# next one is +1004s, so the distribution is bimodal and 900s is the edge of
# the band — with only 13s of clearance (900 - 887), not the 185s an earlier,
# wrong figure implied. ("20 of 35", not "of 38": the denominator is
# restricted to the 35 POSITIVE lapse gaps, matching the numerator — 3 of the
# 38 raw gaps are negative, and mixing them into an "of 38" denominator
# understates the fraction. The negative gaps are NOT a uniform mechanism —
# measured per gap: acct2 block10→11 (no within-block revision at all, a
# single-observation block whose NEXT block's opening simply lands later);
# block11→12 (the deadline was revised BACKWARD 903s mid-block, the opposite
# of "forward"); block12→13 (deadline unchanged mid-block). None is a forward
# revision. What they share is only the effect, not the cause: each next
# block's opening observation lands before the prior block's own deadline —
# a real event, just not a lapse to measure. Excluding them from a lapse-gap
# analysis is still correct on that basis: a block that never lapsed has no
# lapse gap.) The margin is
# ABSOLUTE, not a fraction of the ask: Retry-After counts down to a fixed
# deadline, so a machine polling into a block another one opened sees only
# the remainder, and a fraction of that shrinks toward zero exactly when it
# matters.
#
# METHOD (re-derive with this, not ad hoc, to get the same numbers): parse
# ``claude-swap.log`` lines "Usage fetch failed for account N: http-429,
# retry-after Ks"; EXCLUDE K == 0 (the saturated-budget edge above, a
# different rule from the burst block this margin is sized against — 439 such
# lines in that log, and mixing them into the block counts is what
# produced the earlier wrong figures); group the remaining events per account
# into blocks by clustering on the deadline ``ts + K`` (a new block opens when
# the deadline jumps forward past a tolerance — stable for any tolerance from
# 5s to 300s). 41 blocks result, 40 of them opened at exactly K=3600; 34 of
# 75 observations land mid-block (not block-opening); the lapse gap is each
# block's next observation's timestamp minus the PRIOR block's deadline —
# where a block has more than one observation (a mid-block deadline
# revision), "the block's deadline" means its OPENING observation's deadline
# — the reading used below and the same one "40 of them opened at exactly
# K=3600" reads, so every figure in this comment stays internally consistent
# on one reading. Picking the block's LAST observation's deadline instead
# does NOT fail to reproduce: it is equally stable at every tolerance from 5s
# to 900s and gives "21 of 36"/"2 of 38", the figures this comment used to
# carry before round 8. The two readings differ on exactly ONE gap (acct2
# block11→12): its opening observation asks K=3600, but two later
# observations in the same block report a deadline 903s EARLIER, so OPENING
# reads that gap as -900.1s (excluded, negative) while LAST reads it as
# +3.0s (included, a lapse inside the band). Either reading sizes the
# constant identically — both put the band edge at +887s, so
# RETRY_AFTER_MARGIN_S = 900 clears it with 13s to spare under both.
RETRY_AFTER_MARGIN_S = 900.0
# Bounds Retry-After + MARGIN_S, so a pathological header still cannot park an
# account for hours. Sized to clear the measured shape: 40 of 41 observed
# blocks opened at exactly 3600 (method above), and
# 3600 + 900 = this. At an ask of exactly this value the margin is already
# fully eaten, and beyond it the wait is SHORTER than the server asked — a
# guaranteed 429, costing one request rather than a fresh hour (probing does
# not re-arm a block). Above 3600 the cap eats
# the margin (a 3700s ask keeps only +800s), which is deliberate — an ask past
# the measured window is already outside the evidence, and bounding it matters
# more there than preserving a margin derived from hour-scale blocks. If real
# blocks ever open above 3600, raise this with the shape rather than letting
# the cap silently shorten the margin.
RETRY_AFTER_FLOOR_CAP_S = 4500.0

# A dead refresh-token lineage (the token endpoint answered ``invalid_grant``,
# e.g. "Refresh token not found or invalid") can never recover on its own —
# though the ACCOUNT can, without a human, once the live client rotates to a
# generation the strike did not condemn. One such answer is already
# definitive: the server explicitly rejected the grant, which no transient
# 429/timeout/network blip does, so there is nothing to gain by retrying (and
# each retry with a dead token just draws a fresh 401/429). At this many
# strikes the account is quarantined: no more fetches, and the collector
# surfaces "re-login needed". (``reserve``'s ``struck_ok`` is how a
# replacement login gets its attempt.) A single success, a credential refresh
# via login/add, or a rotation that moves the stored fingerprint off the
# condemned generation resets the count and lifts the quarantine. Raise to 2 if a
# buffer against a one-off misclassification is ever wanted; the trade-off
# is a ~10-min-slower verdict
# (the failure backoff between the two strikes).
AUTH_DEAD_STRIKES = 1


def _strike_time(row: dict) -> float | None:
    """When this row's strike landed.

    Falls back to `lastAttemptAt` for a struck row written before `struckAt`
    existed: that is the field the previous release measured, so this
    reproduces its reading rather than re-condemning every row it was
    doubting — which no later fetch could undo, the strike being what blocks
    the fetch that would clear it.

    The fallback only ever has to answer once. `reserve` migrates such a row
    before it overwrites `lastAttemptAt`, so the value read here has not been
    moved by an attempt.
    """
    at = _num_or_none(row.get("struckAt"))
    return at if at is not None else _num_or_none(row.get("lastAttemptAt"))


def _strike_is_suspected_race(
    strikes: int, fetched_at: float | None, struck_at: float | None
) -> bool:
    """Whether to doubt this row's FIRST strike because a success preceded it.

    Only a row at or below the threshold is doubted, so this permits one POST
    THAT RETURNS A VERDICT: the retry either succeeds (`record` zeroes the
    count) or lands a second strike no window can excuse. That keeps the
    endless-401 loop away and makes the width non-critical -- erring either
    way costs one fetch.

    A TRANSIENT failure returns no verdict, and since it advances neither
    `struckAt` nor the strike count the doubt survives it. That is deliberate:
    a timeout is no evidence about the token, so a possibly-live one should
    keep being retried -- paced by `backoffUntil`, which every RECORDED
    failure sets (an outcome fenced out by a stale claim records nothing at
    all, so it neither strikes nor paces).

    THE STRIKE'S OWN TIME, not `lastAttemptAt`. That field advances on every
    attempt -- `reserve` stamps it before the fetch and `record` stamps it for
    any outcome -- so a timeout, or a collector killed mid-fetch, would widen
    a doubted strike out of its window having learned nothing about the token.
    One `invalid_grant` plus one network blip then quarantines a healthy
    account permanently, which is the state this guard exists to prevent.

    Missing either timestamp is "no evidence", not "a race", so rows struck
    before `struckAt` existed read as they did. A negative gap is not one
    either: there the success is the LATER event and already zeroed the strike.
    """
    if strikes > AUTH_DEAD_STRIKES:
        return False
    if fetched_at is None or struck_at is None:
        return False
    return struck_at >= fetched_at


# Fetch errors that prove the stored credential is permanently unusable (vs.
# transient 429/timeout/network). Only these advance the dead-token strike
# count; everything else leaves it untouched (a transient error is no evidence
# the token is alive *or* dead). "no_refresh_token" is equally unretryable:
# a credential with no refresh token cannot be healed by any retry.
PERMANENT_AUTH_ERRORS = frozenset({"invalid_grant", "no_refresh_token"})

# (email, organizationUuid) — the identity a slot number currently maps to.
Identity = tuple[str, str]


@dataclass(frozen=True)
class FetchRecord:
    """Outcome of one fetch attempt, as handed to :meth:`UsageStore.record`.

    Exactly one of three shapes:
    - success: ``error`` and ``sentinel`` are None (``usage`` may still be
      None when the response carried no window data);
    - failure: ``error`` set (with optional ``retry_after_s``);
    - sentinel: ``sentinel`` set — a derived state ("token expired" with an
      owner present, ...), recorded as a no-op: sentinels are re-derived every
      pass and never persisted.
    """

    usage: dict | None = None
    error: str | None = None
    retry_after_s: float | None = None
    sentinel: str | None = None
    # Fingerprint of the credential whose refresh token was POSTed when a
    # permanent auth error came back. Strikes bind to it: token_dead() holds
    # only while the stored credential still fingerprints to the struck
    # generation, so any credential-writing path heals the strike without a
    # bespoke clear call. None on non-auth outcomes (and from writers that
    # predate the field — those strikes bind unconditionally, the legacy
    # behavior).
    struck_fp: str | None = None
    # Hash of the access token a live session's read-only fetch was refused
    # with. Rides on the sentinel and is the one thing a sentinel record
    # persists: later passes skip the request while the credential still
    # carries that token, and a success clears it.
    rejected_fp: str | None = None
    # The plan label (``oauth.plan_label``) of the credential the fetch held.
    # Display only; stamped on the row beside ``lastGood``, never inside it.
    plan: str | None = None


@dataclass(frozen=True)
class UsageEntry:
    """Read model of one account's usage state at collect time.

    ``sentinel`` is the collector's live overlay (never persisted); all other
    fields mirror the stored row, except ``age_s`` (the age of ``last_good``)
    and ``trust_extended``, both computed at snapshot time.
    """

    sentinel: str | None = None
    last_good: dict | None = None
    fetched_at: float | None = None
    age_s: float | None = None
    last_attempt_at: float | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    backoff_until: float | None = None
    next_poll_at: float | None = None
    poll_interval_s: float | None = None
    # When this token last answered 429 (any Retry-After). Deliberately NOT
    # cleared by a later success: the planner keeps the cadence floored at
    # poll_policy.POST_429_MIN_INTERVAL_S until RECENT_429_WINDOW_S has
    # passed, giving the saturated rolling-hour window time to age out.
    last_429_at: float | None = None
    # Consecutive permanent-auth failures (``invalid_grant``). At or above
    # AUTH_DEAD_STRIKES the token is treated as dead: see ``token_dead``.
    auth_dead_strikes: int = 0
    # Fingerprint of the generation the strikes condemned (absent on legacy
    # rows → strikes bind unconditionally). See ``token_dead``.
    struck_fingerprint: str | None = None
    # When the most recent strike landed (at AUTH_DEAD_STRIKES = 1, the only
    # one). Populated by `entries`, which falls back to `lastAttemptAt` for
    # rows written before this field existed — see `_strike_time`.
    struck_at: float | None = None
    # The refused access token a live session's fetch stamped (see
    # ``FetchRecord.rejected_fp``); None once a fetch succeeds.
    rejected_fingerprint: str | None = None
    # Staleness past STALE_OK_S is still decision-trusted when it is
    # *deliberate*: the scheduler itself chose the cadence (within
    # nextPollAt, or past it with the poll unattempted), a fetch lease is
    # live, or the row is held for another machine's reading. Capped at
    # TRUST_MAX_AGE_S. A row whose last poll attempt FAILED never sets this
    # from any of those UNLESS it is also held — see UsageStore.entries, which
    # caps a failed, unheld row's trust at poll_policy.POST_429_MIN_INTERVAL_S
    # directly. Computed by UsageStore.entries().
    trust_extended: bool = False
    # Appended to preserve positional compatibility for the older read-model
    # fields while exposing whether a fetch lease is currently live.
    claim_until: float | None = None
    # An out-of-band signal (the pin's own 429 on /v1/messages, not this
    # poller) marked this slot at-limit until a persisted deadline that has
    # not yet passed — see UsageStore.mark_at_limit. Overrides last_good for
    # DECISIONS only; display still reads last_good/age_s as measured. A later
    # fetch under WALL_LIFT_PCT removes the mark (``record``). A LEGACY mark (no
    # ``walledUuid``) is not walled while the row's own good poll reads every
    # window under 100% — see _wall_is_contradicted.
    walled: bool = False
    # The mark's own deadline (epoch seconds), while `walled` -- the synthetic
    # reading `decision_value()` builds keys its `resets_at` on this, not the
    # poller's own reset, so a reader like autoswitch's
    # `_seven_day_reset_unmeasured` sees a real deadline rather than "never
    # reported" and can't pick the walled slot as a last-chance probe target.
    walled_until: float | None = None
    # The window the mark found binding (``mark_at_limit``): "5h", "7d" or a
    # per-model name; None on a legacy mark or one made with no stored reading.
    walled_window: str | None = None
    # Attempts still inside the trailing ATTEMPT_WINDOW_S (the same pruned
    # count _row_eligible refuses reserve() on at ATTEMPTS_PER_HOUR_MAX).
    # Exposed so a read-model consumer like due_candidate can honor the same
    # cap without a second copy of the count.
    attempts_in_window: int = 0
    # Until when a reading adopted from another machine (``cswap
    # import-usage``) keeps every collector off this slot. Appended for the
    # same positional compatibility as ``claim_until``.
    held_until: float | None = None
    # Until when `UsageStore.mark_refused` keeps this slot out of the engine's
    # landing pick; None once lapsed. Overrides no reading, unlike `walled`.
    refused_until: float | None = None
    # The stamped plan label, for display (see ``FetchRecord.plan``).
    plan: str | None = None

    def fresh(self, now: float, ttl: float = SERVE_TTL_S) -> bool:
        return self.fetched_at is not None and (now - self.fetched_at) <= ttl

    def in_backoff(self, now: float) -> bool:
        return self.backoff_until is not None and now < self.backoff_until

    def held(self, now: float) -> bool:
        """Whether an adopted reading's hold still keeps collectors off."""
        return self.held_until is not None and now < self.held_until

    def recent_429(self, now: float) -> bool:
        """Whether this token 429'd recently enough to keep the post-429 cadence.

        Recency is measured from when the 429's honored backoff *lifts*, not
        from the 429 itself. An hour-scale Retry-After is honored as one long
        backoff during which no attempt runs, so the only 429 stamp is at the
        block's start; measuring recency from the stamp would make the first
        post-block success (which can't happen until the backoff lifts) see a
        window that has already fully elapsed — the AIMD growth and the
        POST_429 floor would never engage, and machines sharing the token could
        not converge. Anchoring on the backoff's end keeps "recent" true across
        the first post-block success while a short (``Retry-After: 0``) block
        still expires normally. Bounded by ``RECENT_429_WINDOW_S`` past the
        anchor so it clears once the saturated window has aged out.
        """
        if self.last_429_at is None:
            return False
        anchor = self.last_429_at
        # Use the backoff anchor only while the LIVE backoff is a 429 backoff.
        # last429At is never cleared, but backoffUntil/lastError are rewritten by
        # any later failure — so without the lastError guard an unrelated timeout
        # on a token that 429'd long ago would install a fresh backoffUntil and
        # spuriously re-arm the post-429 cadence. Success clears lastError and
        # backoffUntil; only a 429 sets last429At and backoffUntil together.
        if (
            self.last_error == "http-429"
            and self.backoff_until is not None
            and self.backoff_until > anchor
        ):
            anchor = self.backoff_until
        return now < anchor + RECENT_429_WINDOW_S

    def claimed(self, now: float) -> bool:
        """Whether another collector's bounded fetch lease is still live."""
        return _live_claim(self.claim_until, self.last_attempt_at, now)

    def token_dead(
        self,
        threshold: int = AUTH_DEAD_STRIKES,
        stored_fp: str | None = None,
    ) -> bool:
        """Whether the stored credential's refresh-token lineage is provably dead.

        True once ``invalid_grant`` has recurred ``threshold`` times without an
        intervening success. Such an account is quarantined: not fetched (see
        ``due_candidate`` and the collector) and surfaced as "re-login needed".

        Strikes condemn the GENERATION that was POSTed, not the slot: when
        the caller passes the currently-stored credential's fingerprint and
        it differs from the struck one, the credential has been replaced
        since the verdict — the strike no longer applies (any writing path
        heals it, mirroring #142's identity-not-slot rule). A row struck
        before fingerprints were recorded binds unconditionally.
        """
        if self.auth_dead_strikes < threshold:
            return False
        if _strike_is_suspected_race(
            self.auth_dead_strikes, self.fetched_at, self.struck_at
        ):
            return False
        if (
            stored_fp is not None
            and self.struck_fingerprint is not None
            and stored_fp != self.struck_fingerprint
        ):
            return False
        return True

    def decision_value(self) -> dict | str | None:
        """The ``dict | sentinel | None`` value switch decisions run on.

        Sentinel wins; else, while ``walled``, a synthetic full reading (an
        out-of-band at-limit signal outranks whatever the poller has) built
        by ``_walled_decision_value``; else last-good while it is recent
        enough to trust (≤ ``STALE_OK_S``, or ``trust_extended`` for
        deliberate staleness); else None (unknown). The ``STALE_OK_S``/
        ``trust_extended`` test is this method's own, on age alone.
        ``entries()`` caps a row whose last poll attempt FAILED at
        ``poll_policy.POST_429_MIN_INTERVAL_S`` (360s), so such a row still
        reaches the ``trust_extended`` branch between ``STALE_OK_S`` (300s)
        and that cap; a row whose last attempt did not fail, or is held for
        another machine's reading, keeps the wider ``TRUST_MAX_AGE_S``
        ceiling instead, also past ``nextPollAt`` while the due poll is
        unattempted (it waits for the next tick). Display code reads
        ``last_good``/``age_s`` directly instead — it may show older data,
        annotated with its age.
        """
        if self.sentinel is not None:
            return self.sentinel
        if self.walled:
            return _walled_decision_value(
                self.last_good, self.walled_until, self.walled_window
            )
        if (
            self.last_good is not None
            and self.age_s is not None
            and (self.age_s <= STALE_OK_S or self.trust_extended)
        ):
            return self.last_good
        return None


def _plan_oversleeps_interval(
    next_poll_at: float | None,
    poll_interval_s: float | None,
    now: float,
) -> bool:
    """Whether a deadline cannot have come from the bounded planner."""
    if next_poll_at is None:
        return False
    interval = max(poll_interval_s or EXHAUSTED_INTERVAL_S, EXHAUSTED_INTERVAL_S)
    latest_normal_poll = now + interval * (1.0 + JITTER_FRAC) + RESET_SLACK_S
    return next_poll_at > latest_normal_poll


def plan_oversleeps_interval(entry: UsageEntry, now: float) -> bool:
    """Whether a row carries an obsolete reset-parked plan.

    Reset-parking releases stored a distant reset deadline while retaining the
    much shorter learned interval. Detect that impossible shape structurally,
    independent of the current model selection, so changing scoped models
    cannot leave an otherwise usable account parked until the old reset.
    """
    return _plan_oversleeps_interval(
        entry.next_poll_at,
        entry.poll_interval_s,
        now,
    )


def due_candidates(
    candidates: list[str], entries: dict[str, UsageEntry], now: float
) -> list[str]:
    """Every due candidate, least recently attempted or measured first.

    Due = past its ``nextPollAt``, not in failure backoff, not held for
    another machine's reading (``UsageStore.adopt``), and not already at its
    hourly attempt cap (``ATTEMPTS_PER_HOUR_MAX``, the same count
    ``_row_eligible`` refuses ``reserve()`` on — picking a capped row here
    would waste the pass, since ``reserve()`` would then refuse it too).
    Sentinel accounts (api-key / no credentials) have nothing to fetch. A
    perpetually failing account can't monopolize the slot: its backoff
    removes it from the due set between attempts.

    Used by the auto engine to poll each due alternate once per pass: a due
    row stays decision-trusted for one poll interval past ``nextPollAt``
    (``UsageStore.entries``), so the pass fetches it before that runs out;
    one left waiting longer reads no decision value and is dropped from the
    ranking as unreadable.
    Poll plans
    (``nextPollAt``/``pollIntervalS``) are written by whichever collector
    fetched (see the plan persistence in ``_collect_usage_entries``), so
    every surface inherits the same adaptive cadence.

    THE STRIKE CHECK IS DELIBERATELY UNBOUND — it asks ``token_dead()`` with no
    ``stored_fp``, so a strike condemning a generation the slot no longer holds
    still refuses it. The bound verdict ranges over BOTH stored sources (see
    ``switcher._entry_token_dead``) and this function can read neither. The
    entries come from ``_collect_usage_entries``, which has already healed
    every case it could decide and sentinelled every confirmed-dead one; what
    reaches here is "could not determine", where that scan relies on this
    refusal to keep the row out of a fetch. Binding it would not merely drop a
    guard, it would WASTE the pass: ``_row_eligible`` refuses a struck row
    under the write lock regardless, so ``reserve`` returns nothing and an
    alternate poll is spent on a row that cannot be fetched.
    """
    due: list[tuple[float, str]] = []
    for num in candidates:
        entry = entries.get(num)
        if entry is None:
            due.append((0.0, num))
            continue
        if entry.sentinel is not None:
            continue
        if entry.attempts_in_window >= ATTEMPTS_PER_HOUR_MAX:
            continue  # reserve() would refuse it too; don't waste the pass
        if entry.token_dead():
            continue  # quarantined; what lifts it is the docstring's business
        if entry.in_backoff(now):
            continue
        if entry.held(now):
            continue
        if (
            entry.next_poll_at is not None
            and now < entry.next_poll_at
            and not plan_oversleeps_interval(entry, now)
        ):
            continue
        # Least recently touched wins: the last attempt (``reserve`` stamps
        # it on every claim) or the last measurement, whichever is later. A
        # fetch-path sentinel -- a live session's expired or refused
        # credential -- records no measurement, plan or backoff, so keyed on
        # ``fetchedAt`` alone that slot stayed the stalest due row and took
        # this pick every tick while the other alternates went unpolled;
        # keyed on the attempt, a no-op pick rotates to the back and only
        # fills ticks nothing else is due on, where re-deriving it costs no
        # request. An adopted reading (``adopt``) moves ``fetchedAt`` with no
        # attempt, hence the later of the two. A never-touched row keys 0.
        due.append(
            (max(entry.fetched_at or 0.0, entry.last_attempt_at or 0.0), num)
        )
    due.sort()
    return [num for *_, num in due]


def due_candidate(
    candidates: list[str], entries: dict[str, UsageEntry], now: float
) -> str | None:
    """The first of ``due_candidates``, or None."""
    return next(iter(due_candidates(candidates, entries, now)), None)


def _earliest_reset(last_good: dict | None, models: tuple[str, ...] = ()) -> float | None:
    """Epoch of the soonest relevant window to roll over, or None if unknown.

    The soonest one is what matters: once it resets, usage there is zeroed and
    the whole snapshot is obsolete, so a later window cannot rescue it. Windows
    carrying no ``resets_at`` contribute nothing rather than a guess. A
    non-dict ``last_good`` needs no guard here: ``oauth.relevant_windows``
    already returns ``[]`` for any non-dict input.
    """
    resets = [
        ts
        for _, _, resets_at in oauth.relevant_windows(last_good, models)
        if (ts := parse_reset_ts(resets_at)) is not None
    ]
    return min(resets) if resets else None


# A success whose window reads this many points below the prior reading while
# that window's own reset is still ahead contradicts it (`record`).
SUSPECT_DROP_PCT = 25.0
# A 7d fall under this many points is header rounding or jitter, not a reset.
SEVEN_FALL_PCT = 1.0


def _seven_pct(reading: dict) -> float | None:
    window = reading.get("seven_day")
    return _num_or_none(window.get("pct")) if isinstance(window, dict) else None


def _hold_suspect_drops(
    prior: object, new: object, now: float, header_drop: bool = False
) -> tuple[object, list[tuple]]:
    """``new`` with each window that contradicts ``prior`` replaced by its prior
    entry, and the ``(label, prior_entry, new_entry)`` replaced.

    A drop (a window now absent or non-numeric reads as 0%) with the prior window's
    reset still ahead cannot be a reset, so it is held once as a bad answer
    (one numeric 0% from the endpoint read as an idle account for two minutes);
    once the reset has passed it is a genuine one and never held.
    A scoped drop beside a 7d that fell unheld, or that a header reading lowered
    first (``header_drop``, a mixed-vintage baseline), is a real reset: not held,
    but only for a scoped window the reading carries (an omitted one is held).
    """
    if not isinstance(prior, dict) or not isinstance(new, dict):
        return new, []
    held: list[tuple] = []

    def check(label: object, old: object, cur: object, corroborated: bool = False) -> object:
        if not isinstance(old, dict):
            return cur
        was = old.get("pct")
        now_pct = cur.get("pct") if isinstance(cur, dict) else None
        ts = parse_reset_ts(old.get("resets_at"))
        # A window the reading omits or leaves non-numeric counts as 0%.
        if (
            not (corroborated and isinstance(now_pct, (int, float)))
            and isinstance(was, (int, float))
            and ts is not None
            and now < ts
            and was - (now_pct if isinstance(now_pct, (int, float)) else 0.0)
            >= SUSPECT_DROP_PCT
        ):
            held.append((label, old, cur if isinstance(cur, dict) else {}))
            return old
        return cur

    out = dict(new)
    for key in ("five_hour", "seven_day"):
        if (cur := check(key, prior.get(key), new.get(key))) is not None:
            out[key] = cur
    old7, new7 = _seven_pct(prior), _seven_pct(new)
    seven_fell = (
        old7 is not None and new7 is not None and old7 - new7 >= SEVEN_FALL_PCT
    )
    exempt = (header_drop or seven_fell) and not any(h[0] == "seven_day" for h in held)
    old_scoped, new_scoped = prior.get("scoped"), new.get("scoped")
    old_scoped = old_scoped if isinstance(old_scoped, list) else []
    new_scoped = new_scoped if isinstance(new_scoped, list) else []
    by_name = {s.get("name"): s for s in old_scoped if isinstance(s, dict)}
    kept = [
        check(s.get("name"), by_name.get(s.get("name")), s, exempt)
        if isinstance(s, dict)
        else s
        for s in new_scoped
    ]
    seen = {s.get("name") for s in new_scoped if isinstance(s, dict)}
    # A prior window the new list omits comes back (`check` returns it only if held).
    kept += [o for n, o in by_name.items() if n not in seen and check(n, o, None) is o]
    if kept:
        out["scoped"] = kept
    return out, held


def _reset_ts_to_resets_at(ts: float) -> str:
    """Epoch seconds as the ISO-8601 ``resets_at`` string ``oauth`` writes and
    ``poll_policy.parse_reset_ts`` reads back (same pattern as
    ``oauth.refresh_token_expiry_display``)."""
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# The same 5h/7d rate-limit headers Claude Code itself reads off every
# ``/v1/messages`` reply (confirmed against the 2.1.281 binary), free on any
# request that already went out. No per-model window rides in them.
USAGE_HEADER_5H_PCT = "anthropic-ratelimit-unified-5h-utilization"
USAGE_HEADER_5H_RESET = "anthropic-ratelimit-unified-5h-reset"
USAGE_HEADER_7D_PCT = "anthropic-ratelimit-unified-7d-utilization"
USAGE_HEADER_7D_RESET = "anthropic-ratelimit-unified-7d-reset"


def _header_pct(headers: Mapping[str, str], key: str) -> float | None:
    """A rate-limit header's utilization, as this store's 0-100 ``pct``
    scale (``oauth.build_usage_result``'s shape).

    The header itself is a 0-1 FRACTION, clamped — confirmed against Claude
    Code 2.1.281's own parser (``Math.max(0, Math.min(1, Number(raw)))``,
    then rendered for display as ``Math.round(utilization*100)``), matching
    an earlier probe that read ``0.12`` off a live reply. None when the
    header is absent or not a number.
    """
    raw = headers.get(key)
    if raw is None:
        return None
    try:
        fraction = float(raw)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, fraction)) * 100.0


def _header_reset(headers: Mapping[str, str], key: str) -> str | None:
    """A rate-limit reset header (Unix seconds) as the stored ``resets_at``
    ISO string, or None when absent/unparseable/out of range: ``inf``
    (``OverflowError``), a millisecond epoch overflowing the year field
    (``ValueError``, e.g. "1790206800000"), "nan" (``ValueError``), or a
    platform ``time_t`` rejection (``OSError``) must all read as "no reset
    known", never propagate into the pin's request path."""
    raw = headers.get(key)
    if raw is None:
        return None
    try:
        ts = float(raw)
    except (TypeError, ValueError):
        return None
    try:
        return _reset_ts_to_resets_at(ts)
    except (OverflowError, ValueError, OSError):
        return None


def _wall_is_contradicted(
    last_good: object, consecutive_failures: int, under: float = 100.0
) -> bool:
    """Whether a reading contradicts a wall mark: its poll succeeded and every
    window it reports (5h, 7d, every per-model one, the pin's ``all`` basis)
    reads below ``under`` percent.

    ``record`` asks this, under ``WALL_LIFT_PCT``, of a fetch that started more
    than ``CLAIM_TTL_S`` after the mark. ``entries`` asks it, under 100, of the
    stored reading for a LEGACY mark (no ``walledUuid``), which can be another
    account's 429, attributed to this slot by a wall memo keyed on the slot
    number (one host, one slot), and records no write time and no account. A
    window the reading lacks is not a window at the wall, and a failed last
    poll is not a measurement, so neither voids the mark.
    """
    if consecutive_failures:
        return False
    pcts = [pct for _, pct, _ in oauth.relevant_windows(last_good, ("all",))]
    return bool(pcts) and max(pcts) < under


def _walled_decision_value(
    last_good: dict | None,
    walled_until: float | None,
    window: str | None = None,
) -> dict:
    """The synthetic full reading ``UsageEntry.decision_value`` reports while
    ``walled``.

    Starts from the stored ``seven_day`` and ``scoped``: a reader like
    autoswitch's ``_seven_day_reset_ts`` must see the real weekly
    reset, or a walled 5h-only slot reads as "weekly reset never reported" and
    becomes eligible as a last-chance probe target despite the wall. Forces
    ``window``, the one ``mark_at_limit`` found binding, full; with none
    recorded (a legacy mark, or no stored reading at the time) it is 5h.
    Either way a reading with no running 5h window marks 7d instead, so such an
    account is never read "5h full". A named window other than 5h forces 7d
    too, the one every reader includes: a reader's models may leave a scoped
    name out, and a later poll may stop listing it. A window forced full
    carries the mark's own deadline (``walled_until``, its ``resets_at``)
    unless the stored one already reads 100%, which keeps its real reset: a
    guess lifts with the mark, not days later. ``seven_day`` is synthesized the
    same way when nothing stored carries it, so every window carries the
    mark's deadline instead of one appearing unmeasured.
    """
    resets_at = _reset_ts_to_resets_at(walled_until) if walled_until is not None else None
    full: dict = {"pct": 100.0}
    if resets_at is not None:
        full["resets_at"] = resets_at
    value: dict = {
        k: v for k, v in last_good.items() if k in ("seven_day", "scoped")
    } if isinstance(last_good, dict) else {}
    if window in (None, oauth.FIVE_HOUR_LABEL) and last_good and not oauth.five_hour_live(last_good):
        window = "7d"  # never "5h full" with no running 5h window
    if window in (None, oauth.FIVE_HOUR_LABEL):
        value["five_hour"] = dict(full)
    elif oauth.five_hour_live(last_good):
        value["five_hour"] = last_good["five_hour"]

    def forced(w: dict) -> dict:
        pct = w.get("pct")
        if isinstance(pct, (int, float)) and pct >= 100.0:
            return w
        # The stored `clock` and `countdown` describe the real reset, not the mark's.
        return {k: v for k, v in w.items() if k not in ("clock", "countdown")} | full

    seven = value.get("seven_day") or dict(full)
    if window not in (None, oauth.FIVE_HOUR_LABEL):
        seven = forced(seven)
        if window != "7d":
            value["scoped"] = [
                forced(w) if w.get("name") == window else w
                for w in value.get("scoped") or []
            ]
    value["seven_day"] = seven
    return value


def _rejection_backoff_until(usage: dict | None, now: float) -> float | None:
    """When a reading from a refused setup-token header probe (``rejected``
    with a Retry-After, see ``oauth.request_usage_via_probe``) allows the
    next request, or None. Stored as ``backoffUntil``, which every fetch
    path's eligibility (``_row_eligible``, ``due_candidate``) already honors,
    so no collect probes the account again before the server's deadline.
    Bounded by the same park cap as a 429's ask, so an absurd value cannot
    wedge the row."""
    rejected = usage.get("rejected") if isinstance(usage, dict) else None
    retry_after = rejected.get("retry_after_s") if isinstance(rejected, dict) else None
    if not isinstance(retry_after, (int, float)) or not retry_after > 0:
        return None
    return now + min(float(retry_after), RETRY_AFTER_FLOOR_CAP_S)


def _rejection_deadline(usage: dict | None, now: float) -> float | None:
    """Absolute end of the server's Retry-After on a confirmed probe
    rejection a reading carries, bounded like
    :func:`_rejection_backoff_until`, or None when it is unusable or already
    past. For a reading taken on another machine (:meth:`UsageStore.adopt`)
    the Retry-After was relative to that machine's fetch, so only the
    absolute ``rejected.resets_at`` stamp carries over. Without a positive
    ``retry_after_s`` that stamp is the quota reset the probe copied from the
    unified headers, not a deadline: the local path installs no backoff for
    it either, so bounded polling can still observe an early grant."""
    rejected = usage.get("rejected") if isinstance(usage, dict) else None
    if not isinstance(rejected, dict):
        return None
    retry_after = rejected.get("retry_after_s")
    if not isinstance(retry_after, (int, float)) or not retry_after > 0:
        return None
    ts = parse_reset_ts(rejected.get("resets_at"))
    if ts is None or ts <= now:
        return None
    return min(ts, now + RETRY_AFTER_FLOOR_CAP_S)


def _failure_backoff_s(
    consecutive_failures: int,
    retry_after_s: float | None,
    *,
    rate_limited: bool = True,
) -> float:
    """Seconds to stay in backoff after a failed fetch."""
    computed = min(
        BACKOFF_BASE_S * (2 ** min(max(0, consecutive_failures - 1), BACKOFF_MAX_SHIFT)),
        BACKOFF_CAP_S,
    )
    if retry_after_s is None:
        return computed
    if retry_after_s == 0:
        if not rate_limited:
            # `Retry-After: 0` on a non-429 (e.g. a Cloudflare 503 saying
            # "retry now") is not the saturated-budget edge — that rule was
            # measured on the usage endpoint's 429s only (poll_policy
            # docstring; see the ceiling discussion above). Fall through to
            # the plain exponential curve, same as no header at all.
            return computed
        # Saturated-budget edge: wait before probing again.
        return min(max(computed, EDGE_BACKOFF_S), BACKOFF_CAP_S)
    # Burst rule: the server's ask plus a margin (bounded by the cap); our own
    # curve may still wait longer. Only above BACKOFF_CAP_S, because a short
    # ask was separately measured as ACCURATE — not because the curve
    # out-waits it. It does not: at `failures=1` computed is 30s, so a 300s ask
    # lands exactly on the server's deadline, and the claim only becomes true
    # at `failures=6` where computed reaches the cap. Strict: an ask OF exactly
    # BACKOFF_CAP_S is what the saturated curve already waits.
    #
    # RESIDUE: an hour-scale block whose REMAINDER falls under BACKOFF_CAP_S
    # takes no margin and still retries near its deadline. Nothing local
    # separates that ask from a genuine short burst block, so it is left open.
    asked = retry_after_s
    # `rate_limited` gates ONLY the margin below — whether evidence measured
    # on usage-endpoint 429 blocks applies here. It does NOT gate the PARK
    # BOUND a few lines down, which applies to every ask unconditionally.
    # Before this bound was restored, the cap lived inside this same `if`
    # (`min(ask + margin, CAP)`), so `rate_limited` silently answered two
    # unrelated questions — "does the measured margin evidence apply" and
    # "may this ask park a row for a day" — through one flag. Separating them
    # is why the bound is now its own unconditional statement below.
    if retry_after_s > BACKOFF_CAP_S and rate_limited:
        # THE MARGIN IS 429-ONLY. It was measured on usage-endpoint blocks.
        # A failed row's stale data stays decision-trusted only
        # to `fetched_at + poll_policy.POST_429_MIN_INTERVAL_S` (360s) on
        # EVERY arm — no window-reset component, and no separate wider
        # ceiling for the 429 arm, which gets no trust age
        # of its own; the exception is a row also HELD for another machine's
        # reading (`cswap import-usage`), which keeps the wider
        # `TRUST_MAX_AGE_S` ceiling instead: the hold's own promise that a
        # handed-over reading stays trusted outranks this row's own failure
        # state (`UsageStore.entries`). So the 4500s wait never sits inside its own
        # trust, not even for a row fresh at the moment it failed: `record()`
        # writes `fetchedAt` on SUCCESS only, so a chain of failed blocks
        # keeps measuring trust from the first success while each block adds
        # another full wait, and past block 1 the row is blind for the whole
        # thing, not a growing fraction of it (measured end-to-end through
        # `store.record()` / `entries().decision_value()`; ``blind`` is the
        # duration both un-pollable and unknown at once):
        #
        #     block 1  wait [    0,  4500]  trust ends   360  blind   4140s
        #     block 2  wait [ 4500,  9000]  trust ends   360  blind   4500s (whole block)
        #     block 3  wait [ 9000, 13500]  trust ends   360  blind   4500s (whole block)
        #
        # record_header_reading is the one exception: a reply header
        # can refresh `fetchedAt` on an http-429 row mid-block without a
        # `record()` success, shortening these figures when the pin's own
        # traffic supplies one.
        #
        # That is the tradeoff this margin makes in exchange for fewer
        # requests, and it is worth stating at its true, now much larger,
        # size rather than as a single-block figure.
        #
        # Every other failure (non-429 included) uses the SAME
        # POST_429_MIN_INTERVAL_S ceiling — there is no separate non-429
        # ceiling either. `_classify_usage_error` parses Retry-After
        # for ANY HTTPError code, not just 429, so a non-429 error carrying a
        # long one still parks the row on the non-429 arm's own cap
        # (`TRUST_MAX_AGE_S`, 3600s, below) — see the non-429 table further
        # down for the same blind-window shape on that arm.
        #
        # Capping the constant instead would land a 3600s ask exactly on its
        # deadline — the defect this whole change exists to fix.
        #
        # No cap here: `min(x, RETRY_AFTER_FLOOR_CAP_S)` would be redundant
        # with the PARK BOUND below, which still applies
        # `RETRY_AFTER_FLOOR_CAP_S` unconditionally on this (`rate_limited`)
        # arm — `min(min(x, c), c) == min(x, c)`. Re-verified after B1 (the
        # PARK BOUND split by arm): still dead, because this branch is only
        # reached when `rate_limited` is True, and that is exactly the arm
        # the PARK BOUND still caps at `RETRY_AFTER_FLOOR_CAP_S`. Confirmed
        # by mutation: adding it back (`min(x, RETRY_AFTER_FLOOR_CAP_S)`
        # around the line below) survives the full suite.
        asked = retry_after_s + RETRY_AFTER_MARGIN_S
    # PARK BOUND — every ask is capped, arm-specific
    # (`RETRY_AFTER_FLOOR_CAP_S` for 429, `TRUST_MAX_AGE_S` for non-429), but
    # neither cap is the ceiling decision trust actually uses:
    # `entries()` caps a failed row's trust at
    # `poll_policy.POST_429_MIN_INTERVAL_S` (360s) on BOTH arms (see the
    # table above). This restores nothing about trust: `entries()` still
    # reads the row unknown once POST_429_MIN_INTERVAL_S elapses past the
    # last SUCCESS, with or without this line, so a capped ask is still
    # released un-pollable and unknown together — now for nearly its whole
    # length on both arms. What this bounds is the PARK itself — how long
    # the row can be held un-pollable — not whether it is trusted at the end
    # of it.
    #
    # Without it BOTH arms are at risk of parking indefinitely:
    # `_classify_usage_error` (oauth.py) parses Retry-After for ANY HTTPError
    # code, not just 429, and the usage endpoint sits behind Cloudflare, which
    # emits Retry-After on 503s as routine overload signaling. Measured: a
    # `503 Retry-After: 86400` parks the row 24h, and `Retry-After: inf`
    # (Python parses "inf", "Infinity", and any overflow literal like "1e400"
    # to `float('inf')`) wedges the row permanently — `json.dumps` writes the
    # non-standard `Infinity` literal, which survives a restart.
    #
    # A PRIOR REVISION reused RETRY_AFTER_FLOOR_CAP_S (4500) for both arms,
    # reasoning "one answer to how long any ask can park a row". Keeping the
    # two PARK caps arm-specific is still right: PARK bounds how long a row
    # is un-pollable, a question with no single right answer across arms
    # (`test_each_arm_is_bounded_by_the_ceiling_its_own_trust_uses` pins
    # each PARK cap against its own arm's constant); unifying the DECISION
    # TRUST ceiling across arms is a separate matter (it is
    # `poll_policy.POST_429_MIN_INTERVAL_S`), not this bound's job.
    #
    # The line above does NOT close the blind window
    # in general, on either arm: the blind window is not always 0.
    # Measured through `store.record()` and `entries()`.
    # The bound below
    # compares the wrong pair of quantities:
    # `asked` is a DURATION measured from the FAILURE (now), but the ceiling
    # it is capped against (`RETRY_AFTER_FLOOR_CAP_S` / `TRUST_MAX_AGE_S`) is
    # an AGE measured from the last SUCCESS (`fetchedAt`), which `entries()`
    # actually uses. Those agree only when the row was already fresh (age 0)
    # at the moment it failed.
    #
    # NOTE: a non-429 park cap
    # (TRUST_MAX_AGE_S) equal to the decision-trust ceiling
    # `entries()` checks against would, on that arm
    # alone, reduce the gap to the row's age at failure, an ARM-SPECIFIC
    # coincidence. Decision trust is
    # `poll_policy.POST_429_MIN_INTERVAL_S` (360s) on BOTH arms, so neither
    # arm's park cap equals its trust ceiling and there is no such
    # coincidence: every table below shows a large blind window from
    # a small age at failure. Measured end-to-end through
    # `store.record()` / `entries().decision_value()`, with a control (row
    # already fresh at failure — still blind, since even age 0 now exceeds
    # nothing: the park itself now vastly outlasts the ceiling):
    #
    #  age@fail     ask    park   blind  verdict
    #         0    5000    3600    3240  blind   <- CONTROL: even fresh is blind now
    #         1    5000    3600    3241  blind
    #       120    5000    3600    3360  blind
    #       300    5000    3600    3540  blind
    #      1800    5000    3600    3600  blind   <- capped at park: age@fail already exceeds the ceiling
    #      3599    5000    3600    3600  blind
    #       300    4000    3600    3540  blind
    #       300    3600    3600    3540  blind
    #       300     600     600     540  blind   <- even the shortest ask goes blind now
    #
    # Blind = the row is in backoff (un-pollable) AND `decision_value()` is
    # None (unknown) at the same instant. Every row above is the non-429
    # (`rate_limited=False`) arm, where the park cap is TRUST_MAX_AGE_S
    # (3600) — the ask=4000/3600 rows show the SAME park (3600) as ask=5000
    # once the ask exceeds it. General form, both arms:
    # `blind = park - max(0, ceiling - age_at_fail)`, where `ceiling` is
    # `poll_policy.POST_429_MIN_INTERVAL_S` (360) on BOTH arms,
    # so `blind` saturates at the full `park` once `age_at_fail >= ceiling`,
    # which happens almost immediately (360s in) rather than needing the
    # park's own length (3600s or 4500s) to elapse first.
    #
    # The table below compares parks under a 7200s trust ceiling on the
    # 429 arm, not under the single 360s
    # `poll_policy.POST_429_MIN_INTERVAL_S` ceiling that the table above
    # uses. No 7200s ceiling applies in the code, so the numbers in the
    # table below do not describe current behaviour. Read them only as a
    # comparison of the two park caps.
    #
    # The table above does not show the blind window is only
    # PRE-EXISTING. That it matches a real upstream/main worktree byte
    # for byte proves nothing about the 429 arm either,
    # because
    # the table above is entirely the non-429 arm, whose cap
    # (TRUST_MAX_AGE_S = 3600) this PR does not touch — of course it is
    # byte-identical to upstream, whose non-429 cap is also 3600. The arm
    # this PR DOES change is the 429 arm (RETRY_AFTER_FLOOR_CAP_S: upstream
    # 3600 -> this PR's 4500), and there the blind window regresses. Same
    # probe, `error="http-429"`, ask=3600 (so the margin-adjusted ask always
    # exceeds the cap on both trees):
    #
    #  age@fail   PR park  PR blind   upstream park  upstream blind
    #         0      4500         0            3600               0
    #      2701      4500         1            3600               0   <- +1s
    #      3600      4500       900            3600               0   <- +900s
    #      5000      4500      2300            3600            1400   <- +900s
    #
    # Onset moves from age 3600 (upstream) to age 2700 (this PR) — 900s
    # earlier — and every age past onset is a flat +900s worse than
    # upstream. This is reachable with no contrived staleness: after one 429
    # block the row's age at the next failure IS the park length, so a real
    # chain of blocks compounds it (see the block table above and the
    # DECISION note below).
    # `autoswitch.py` reads a blind row as `active_headroom is None` and
    # turns it into failover pressure — the exact downstream consequence
    # round 6 was written to remove, and on the 429 arm this PR makes it
    # worse than upstream, not merely pre-existing.
    #
    # DECISION: left open, not closed, WITH the 429 numbers
    # above.
    #
    # The fix needs no signature change in `_failure_backoff_s` (which
    # would have to know the row's age at the moment it failed) and does
    # not ripple past this bound. Measured:
    # `record()` already computes
    # `row["backoffUntil"] = now + _failure_backoff_s(...)` at the one call
    # site (usage_store.py, in `record()`'s failure branch) and already
    # holds `fetchedAt` in the same row. Clamping the PRODUCT there —
    # `min(now + _failure_backoff_s(...), fetchedAt + ceiling)` — needs no
    # change to this function's signature and touches none of the tests that
    # call it directly:
    #
    #   as shipped                                       :  park 4500s  blind  900s
    #   call-site clamp min(now+wait, fetchedAt+ceiling)  :  park 3600s  blind    0s
    #   _failure_backoff_s signature UNCHANGED             :  4500s still returned
    #
    # The real reason to keep this open is the one below, not a signature
    # change: that call-site clamp is the SAME trim NO TRUST TRIM AGAINST THE
    # SERVER'S DEADLINE (a few lines down) spent a full section arguing
    # against removing — it bounds `backoffUntil` against
    # `fetchedAt + ceiling`, exactly the quantity that section calls a no-op-
    # or-futile clip. Measured driving one 3600s block at three row ages:
    #
    #   age@open=0     AS SHIPPED 1 request, lands deadline+900s
    #                  CLAMPED    1 request, lands deadline+900s   <- no-op, matches the trim's own finding
    #   age@open=3600  AS SHIPPED 1 request, lands deadline+900s
    #                  CLAMPED    1 request, lands deadline+0s     <- lands ON the deadline: the defect this PR fixes
    #   age@open=7000  AS SHIPPED 1 request, lands deadline+900s
    #                  CLAMPED    many requests, does not cleanly converge  <- the request storm the trim section measured
    #
    # So the clamp is not a smaller, safer version of the removed trim — past
    # the ceiling it reproduces the same request-storm failure mode that trim
    # was measured to cause, with the same ceiling. A follow-up landing this
    # needs the same episode measurement the trim section did before it can
    # ship, not merely a signature check. Tracked as a follow-up, not fixed
    # here.
    asked = min(asked, RETRY_AFTER_FLOOR_CAP_S if rate_limited else TRUST_MAX_AGE_S)
    # NO TRUST TRIM AGAINST THE SERVER'S DEADLINE. Cutting a 429 wait back to
    # the deadline when the stored trust expires first cannot salvage that
    # trust — `trust < ask` is its own precondition and the floor keeps
    # `wait >= ask`, so the row is untrusted at release either way (measured:
    # fired 35 of 180 offsets, salvaged 0). It only lands us on the deadline,
    # where 10 of 19 lapses re-block for a fresh hour (as measured when this
    # was derived — the re-block fraction has since moved to 20 of 35
    # (measured with the OPENING-deadline reading: see
    # RETRY_AFTER_MARGIN_S); the episode model below is not re-derived at the
    # new fraction, since it concerns the removed 429 trust-trim and is out
    # of the live path).
    # Episode model on the original number, 3600 runs:
    #
    #     with the trim    blind 1148s   requests 1.21
    #     without it       blind  550s   requests 1.00
    #
    # NOR AGAINST OUR OWN. A previous round clipped the wait to the row's
    # remaining trust, reading `min(earliest reset, fetchedAt + ceiling)` as a
    # second, independent deadline. It is not one, for two reasons.
    #
    # The clip is a no-op or it is futile, with no third case. Where
    # `trust_left >= wait` it changes nothing; where `trust_left < wait` it
    # returns `max(trust_left, computed) >= trust_left`, so the row is unknown
    # at release by construction — "still trusted at release" would need
    # `release < trust_left`, which that same expression forbids. Enumerated
    # over every positive ask and every reachable `trust_left`: 12,188,000
    # evaluations, 5,616,144 shortened a wait, 0 released with the row trusted.
    #
    # And the wait cannot move the deadline it was clipping against.
    # `entries()` decides trust from `lastGood`/`fetchedAt`, which `record()`
    # writes in the SUCCESS branch only — a 429 refreshes neither (unless a
    # header reading lands one, record_header_reading). So the
    # instant the row goes unknown is fixed by the last successful fetch, and a
    # shorter wait only samples that same instant more often, one request each.
    # Un-pollable and unknown are independent axes; the previous round treated
    # them as one window and tried to close the second by shortening the first.
    #
    # What the clip cost, measured over reset offsets 1..7200s against a 3600s
    # block (requests spent inside the block, and seconds unknown before a poll
    # could next succeed):
    #
    #     clipped     3.95 requests (worst 10)   73525s
    #     unclipped   1.00 requests (worst  1)    1406s
    #
    # Worse on both axes, because the usage endpoint's 429 is a REQUEST-RATE
    # block, not a quota-window one: `poll_policy` measured ~28-30 requests
    # per trailing hour per budget identity, where "capacity returns only as
    # old requests age out". A 5h/7d/scoped reset is a different axis and cannot lift it,
    # while every extra retry is itself a request in that trailing hour — so
    # the retries push out the very horizon they are retrying against.
    return max(asked, computed)


class UsageStore:
    """The ``cache/usage.json`` table. All writes go read-modify-write under
    ``cache/.usage.lock``; reads are lock-free (writes are atomic replaces).

    Every method takes the caller's current ``identities`` map (slot number →
    ``(email, organizationUuid)``) and only ever touches rows for those slots:
    a row whose stored identity differs is invisible to reads and replaced on
    write, so slot reuse never serves the previous account's usage. Rows for
    slots outside the map are left alone (callers like ``--status`` operate
    on a single slot).
    """

    def __init__(self, cache_dir: Path, clock: Callable[[], float] = time.time):
        self.path = cache_dir / "usage.json"
        self._lock_path = cache_dir / ".usage.lock"
        self.clock = clock

    # -- raw I/O ------------------------------------------------------------

    def _lock(self) -> FileLock:
        return FileLock(self._lock_path)

    def _read_rows(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        if not isinstance(raw, dict) or raw.get("schemaVersion") != SCHEMA_VERSION:
            return {}  # legacy snapshot or future schema: start empty
        rows = raw.get("accounts")
        return rows if isinstance(rows, dict) else {}

    def _write_rows(self, rows: dict[str, dict]) -> None:
        atomic_write_json(
            self.path, {"schemaVersion": SCHEMA_VERSION, "accounts": rows}
        )

    @staticmethod
    def _matches(row: object, identity: Identity) -> bool:
        return (
            isinstance(row, dict)
            and row.get("email") == identity[0]
            and row.get("organizationUuid", "") == identity[1]
        )

    def _fresh_row(self, identity: Identity) -> dict:
        return {"email": identity[0], "organizationUuid": identity[1]}

    # -- read model -----------------------------------------------------------

    def entries(
        self,
        identities: dict[str, Identity],
        models: tuple[str, ...] = (),
    ) -> dict[str, UsageEntry]:
        """Identity-guarded snapshot for the given slots (empty entry when the
        row is missing or belongs to a different account).

        ``models`` is accepted for call-site symmetry with ``mark_at_limit``
        (which does consume it, to pick the earliest relevant-window reset a
        wall mark expires at) but is not itself read here: the walled flag on
        each row is a deadline comparison against ``now``, which a LEGACY
        mark (no ``walledUuid``) also needs the row's own reading to leave
        standing (see ``_wall_is_contradicted``)."""
        now = self.clock()
        rows = self._read_rows()
        out: dict[str, UsageEntry] = {}
        for num, identity in identities.items():
            row = rows.get(num)
            if not self._matches(row, identity):
                out[num] = UsageEntry()
                continue
            assert isinstance(row, dict)
            fetched_at = row.get("fetchedAt")
            if not isinstance(fetched_at, (int, float)):
                fetched_at = None
            last_good = row.get("lastGood")
            age_s = (now - fetched_at) if fetched_at is not None else None
            consecutive_failures = int(row.get("consecutiveFailures") or 0)
            next_poll_at = _num_or_none(row.get("nextPollAt"))
            poll_interval_s = _num_or_none(row.get("pollIntervalS"))
            last_attempt_at = _num_or_none(row.get("lastAttemptAt"))
            claim_until = _num_or_none(row.get("claimUntil"))
            walled_until = _num_or_none(row.get("walledUntil"))
            held_until = _num_or_none(row.get("heldUntil"))
            refused_until = _num_or_none(row.get("refusedUntil"))
            # At nextPollAt the entry is due (strict <, as in due_candidate),
            # but a tick can be minutes away, so its staleness stays
            # scheduler-chosen until its poll was attempted (lastAttemptAt,
            # stamped on claim and on record, reaches nextPollAt) or one poll
            # interval past nextPollAt (at least POST_429_MIN_INTERVAL_S, the
            # longest tick) has run out. By then the first tick at or after
            # nextPollAt had its chance, and a row it declined (the hourly
            # attempt cap) must not keep the unknown-path takeover off for the
            # rest of TRUST_MAX_AGE_S. A live claim keeps the
            # trust bridge up: when another collector just won the fetch, this
            # reader must not flip trusted → unknown (and e.g. count an
            # unhealthy tick) for the seconds the result is in flight.
            #
            # A live hold is deliberate staleness as well: another machine
            # polls this account and hands its readings over, so between two
            # hand-overs the last one is what decisions should run on. It
            # overrides the failed-row cap below, matching adopt()'s promise
            # that a held reading stays "decision-trusted meanwhile" — the
            # hold itself keeps local collectors off the slot, so a failed
            # row's own counters never get a chance to clear while it lasts.
            held = held_until is not None and now < held_until
            # A row whose last poll attempt FAILED (any error, 429 included)
            # is capped at POST_429_MIN_INTERVAL_S past the last success,
            # full stop — never the scheduler-cadence/live-claim extension
            # below, and never a window's own reset: a reading the poller
            # could not refresh must go unknown quickly, not stay trusted on
            # an old percentage. A row that has NOT failed (or is held) keeps
            # the scheduler-cadence/live-claim extension, capped at
            # TRUST_MAX_AGE_S, exactly as before.
            if consecutive_failures > 0 and not held:
                trust_extended = (
                    age_s is not None and age_s <= POST_429_MIN_INTERVAL_S
                )
            else:
                within_ceiling = age_s is not None and age_s <= TRUST_MAX_AGE_S
                live_claim = _live_claim(claim_until, last_attempt_at, now)
                poll_grace_s = max(poll_interval_s or 0.0, POST_429_MIN_INTERVAL_S)
                poll_untried = (
                    next_poll_at is not None
                    and now < next_poll_at + poll_grace_s
                    and (last_attempt_at is None or last_attempt_at < next_poll_at)
                )
                trust_extended = within_ceiling and (
                    (next_poll_at is not None and now < next_poll_at)
                    or poll_untried
                    or live_claim
                    or held
                )
            out[num] = UsageEntry(
                last_good=last_good if isinstance(last_good, dict) else None,
                fetched_at=fetched_at,
                age_s=age_s,
                last_attempt_at=last_attempt_at,
                consecutive_failures=consecutive_failures,
                last_error=row.get("lastError"),
                backoff_until=_num_or_none(row.get("backoffUntil")),
                next_poll_at=next_poll_at,
                poll_interval_s=poll_interval_s,
                last_429_at=_num_or_none(row.get("last429At")),
                auth_dead_strikes=int(row.get("authDeadStrikes") or 0),
                struck_fingerprint=row.get("struckFingerprint"),
                struck_at=_strike_time(row),
                rejected_fingerprint=row.get("rejectedFingerprint"),
                trust_extended=trust_extended,
                claim_until=claim_until,
                walled=walled_until is not None
                and now < walled_until
                and (
                    "walledUuid" in row
                    or not _wall_is_contradicted(
                        last_good, consecutive_failures
                    )
                ),
                walled_until=walled_until,
                walled_window=(
                    row["walledWindow"]
                    if isinstance(row.get("walledWindow"), str)
                    else None
                ),
                attempts_in_window=len(_pruned_attempts(row, now)),
                held_until=held_until,
                refused_until=(
                    refused_until
                    if refused_until is not None and now < refused_until
                    else None
                ),
                plan=row["plan"] if isinstance(row.get("plan"), str) else None,
            )
        return out

    # -- writes ---------------------------------------------------------------

    def _mutate(
        self,
        identities: dict[str, Identity],
        nums: Iterable[str],
        mutator: Callable[[str, dict], None],
    ) -> None:
        """Read-modify-write rows for ``nums`` under the lock. A row whose
        stored identity mismatches is replaced with a fresh one first."""
        with self._lock():
            rows = self._read_rows()
            for num in nums:
                identity = identities[num]
                if not self._matches(rows.get(num), identity):
                    rows[num] = self._fresh_row(identity)
                mutator(num, rows[num])
            self._write_rows(rows)

    def claim(
        self, nums: Iterable[str], identities: dict[str, Identity]
    ) -> dict[str, str]:
        """Lease the slots about to be fetched, returning their fencing ids."""
        nums = list(nums)
        if not nums:
            return {}
        now = self.clock()
        claims = {num: uuid.uuid4().hex for num in nums}
        self._mutate(
            identities,
            nums,
            lambda num, row: row.update(
                lastAttemptAt=now,
                claimId=claims[num],
                claimUntil=now + CLAIM_TTL_S,
            ),
        )
        return claims

    def reserve(
        self,
        nums: Iterable[str],
        identities: dict[str, Identity],
        *,
        respect_plans: bool,
        repair_overslept: bool = False,
        struck_ok: Iterable[str] = (),
    ) -> dict[str, str]:
        """Atomically win the right to fetch: re-check eligibility and stamp
        a bounded lease in one locked pass, returning slot → fencing id.

        Deciding eligibility on a lock-free :meth:`entries` read and then
        claiming separately lets two collectors both pass the check and both
        fetch; the re-check under the lock closes that window. Eligibility:
        not quarantined (dead token), not in failure backoff, not held for
        another machine's reading (:meth:`adopt`), not claimed within
        ``CLAIM_TTL_S``, not already holding ``ATTEMPTS_PER_HOUR_MAX``
        attempts inside the trailing ``ATTEMPT_WINDOW_S`` (the row's own
        ``attempts`` ledger, pruned and stamped with ``now`` here on a win —
        binds in every caller mode below, forced or scheduled), and then by
        caller mode —

        - ``respect_plans=True`` (on-demand callers: list/status/switch,
          dashboards): the entry must be stale (older than ``SERVE_TTL_S``)
          *and* poll-due (past ``nextPollAt``, or no plan yet). When
          ``repair_overslept`` is set, a structurally obsolete reset-parked
          plan is also due; that predicate is re-checked under this lock.
        - ``respect_plans=False`` (the auto engine's deliberate schedule):
          poll-due *or* stale — a due entry may be re-fetched inside the
          serve TTL (that is how the bounded urgent cadence beats the TTL),
          and an escalation refresh may fetch a not-yet-due candidate. With
          ``repair_overslept``, this becomes the non-escalating scheduler mode:
          due plans and stale impossible plans win, but valid future plans do
          not.

        ``struck_ok`` names slots the dead-token gate does not hold back: the
        caller has found a login for them other than the struck generation
        and will save it before it fetches. Every other gate still applies,
        so the attempt is paced like any fetch, and the strike itself is left
        for the outcome to clear.
        """
        nums = list(nums)
        if not nums:
            return {}
        struck_ok = set(struck_ok)
        now = self.clock()
        won: dict[str, str] = {}
        with self._lock():
            rows = self._read_rows()
            for num in nums:
                identity = identities[num]
                row = rows.get(num)
                if not self._matches(row, identity):
                    rows[num] = row = self._fresh_row(identity)
                else:
                    assert isinstance(row, dict)
                    if not _row_eligible(
                        row,
                        now,
                        respect_plans,
                        repair_overslept,
                        struck_ok=num in struck_ok,
                    ):
                        continue
                claim_id = uuid.uuid4().hex
                # A row struck before `struckAt` existed carries its strike
                # time in `lastAttemptAt`, and the stamp below is about to
                # overwrite it. Migrate here, once, or the doubt such a row is
                # owed survives exactly one retry and a timeout then condemns
                # it forever.
                if row.get("struckAt") is None and int(
                    row.get("authDeadStrikes") or 0
                ):
                    row["struckAt"] = row.get("lastAttemptAt")
                row["lastAttemptAt"] = now
                row["attempts"] = _pruned_attempts(row, now) + [now]
                row["claimId"] = claim_id
                row["claimUntil"] = now + CLAIM_TTL_S
                won[num] = claim_id
            if won:
                self._write_rows(rows)
        return won

    def record(
        self,
        outcomes: dict[str, FetchRecord],
        identities: dict[str, Identity],
        claims: dict[str, str] | None = None,
        plans: dict[str, tuple[float | None, float | None]] | None = None,
    ) -> set[str]:
        """Merge outcomes fenced by the leases that produced them.

        A late writer whose lease or slot identity was replaced is ignored
        without touching the newer row. Success and failure are mutually
        exclusive writers: success resets the failure fields, failure never
        touches ``lastGood``/``fetchedAt``. A supplied success plan commits
        in the same transaction as its measurement. Sentinel records clear
        only the claim and are otherwise never persisted, save the refused
        credential stamp one may carry. Unfenced callers
        (no ``claims``) defer to a live lease but never to an expired one.
        A fenced success that started more than ``CLAIM_TTL_S`` after a wall
        mark and contradicts it removes the mark (see ``mark_at_limit``).
        Returns the accepted slots.
        """
        if not outcomes:
            return set()
        now = self.clock()
        accepted: set[str] = set()

        def apply(num: str, row: dict) -> None:
            accepted.add(num)
            rec = outcomes[num]
            row["claimId"] = None
            row["claimUntil"] = 0.0
            if rec.sentinel is not None:
                if rec.rejected_fp is not None:
                    row["rejectedFingerprint"] = rec.rejected_fp
                return
            # The claim's stamp is when this fetch started; unfenced, unknown.
            started = (
                None if claims is None else _num_or_none(row.get("lastAttemptAt"))
            )
            row["lastAttemptAt"] = now
            if rec.plan:
                row["plan"] = rec.plan
            if rec.error is None:
                usage, held = rec.usage, []
                # Hold once: a stamped row's next success is believed as is,
                # so a vendor's early reset never reads full for days.
                if not row.get("suspectDrop"):
                    usage, held = _hold_suspect_drops(
                        row.get("lastGood"),
                        rec.usage,
                        now,
                        bool(row.get("headerSevenDayDrop")),
                    )
                row["suspectDrop"] = bool(held)
                row.pop("headerSevenDayDrop", None)
                if held:
                    _logger.info(
                        "Account %s: this reading contradicts the prior one "
                        "with the prior reset still ahead, so the prior is "
                        "kept for one fetch: %s",
                        num,
                        "; ".join(
                            f"{label} {old.get('pct')}% (resets "
                            f"{old.get('resets_at')}) -> {cur.get('pct')}% "
                            f"(resets {cur.get('resets_at')})"
                            for label, old, cur in held
                        ),
                    )
                row["lastGood"] = usage
                row["fetchedAt"] = now
                marked_at = _num_or_none(row.get("walledAt"))
                # A marked per-model window the reading does not list is not
                # answered by it; nor is any window a claim named.
                answered = [w[0] for w in oauth.relevant_windows(usage, ("all",))]
                if not row.get("walledClaim"):
                    answered += [
                        None, oauth.FIVE_HOUR_LABEL, "7d", oauth.REJECTED_LABEL,
                    ]
                if (
                    started is not None
                    and marked_at is not None
                    # ``switch()`` marks then collects in one call, and the
                    # usage endpoint may trail the refusal.
                    and started > marked_at + CLAIM_TTL_S
                    and _wall_is_contradicted(usage, 0, WALL_LIFT_PCT)
                    # The spend cap is no relevant window, but can be the wall.
                    and (usage.get("spend") or {}).get("pct", 0) < WALL_LIFT_PCT
                    and row.get("walledWindow") in answered
                ):
                    for key in (
                        "walledUntil", "walledAt", "walledUuid", "walledWindow",
                        "walledClaim",
                    ):
                        row.pop(key, None)
                    _logger.info(
                        "Account %s: a later fetch reads every window under "
                        "%d%%, so its at-limit mark is removed",
                        num, WALL_LIFT_PCT,
                    )
                # Replace the old, possibly due plan in the outcome transaction
                # so no collector can slip into a record→replan gap.
                plan = plans.get(num) if plans is not None else None
                if plan is not None:
                    row["nextPollAt"], row["pollIntervalS"] = plan
                row["consecutiveFailures"] = 0
                row["lastError"] = None
                # A confirmed probe rejection's Retry-After is a deadline no
                # collector may fetch before (see _rejection_backoff_until).
                row["backoffUntil"] = _rejection_backoff_until(rec.usage, now)
                row["rejectedFingerprint"] = None
                row["authDeadStrikes"] = 0  # a success proves the token is alive
                row["struckAt"] = None
            else:
                failures = int(row.get("consecutiveFailures") or 0) + 1
                row["consecutiveFailures"] = failures
                # A no-plan slot keeps its kind through a later 429/timeout:
                # only a success clears it. Its plan (below) is a day out, so
                # the backoff is not what paces it.
                if row.get("lastError") != NO_PLAN_ERROR:
                    row["lastError"] = rec.error
                if row["lastError"] == NO_PLAN_ERROR:
                    row["nextPollAt"] = now + NO_PLAN_POLL_INTERVAL_S
                    row["pollIntervalS"] = NO_PLAN_POLL_INTERVAL_S
                if rec.error == "http-429":
                    # Kept across later successes: the poll planner floors the
                    # cadence while a 429 is recent (see UsageEntry.last_429_at).
                    row["last429At"] = now
                row["backoffUntil"] = now + _failure_backoff_s(
                    failures,
                    rec.retry_after_s,
                    rate_limited=rec.error == "http-429",
                )
                # Only a permanent-auth failure advances the dead-token count; a
                # transient error (429/timeout) leaves it as-is — it is no
                # evidence either way and must not reset a real dead-token tally.
                if rec.error in PERMANENT_AUTH_ERRORS:
                    row["authDeadStrikes"] = int(row.get("authDeadStrikes") or 0) + 1
                    # The strike's own time. `lastAttemptAt` moves on every
                    # attempt, so only this can bound the race doubt.
                    row["struckAt"] = now
                    # SAY SO. This is the only place that knows the slot, the
                    # identity and the verdict at the moment it binds, and at
                    # AUTH_DEAD_STRIKES=1 one line here is the whole
                    # difference between a diagnosable quarantine and an
                    # account that silently starts demanding a re-login.
                    # Measured in a live incident: four accounts across two
                    # machines quarantined, not one line about any of them.
                    if int(row["authDeadStrikes"]) >= AUTH_DEAD_STRIKES:
                        _ident = identities.get(num) if identities else None
                        # WHAT LIFTS IT IS WHETHER THESE BYTES CAN ROTATE.
                        # `sha256:` is minted only when a refresh token existed
                        # (oauth.credential_fingerprint), and on the ACTIVE slot
                        # the live client rotates it with no human — which is
                        # why the line hedges rather than promises: an IDLE slot
                        # needs an explicit write too, as do a `sha256-full:`
                        # content hash (no_refresh_token) and an unbound strike.
                        # Routing on the fingerprint rather than on `rec.error`
                        # keeps a future PERMANENT_AUTH_ERRORS member correct
                        # with no edit here.
                        _lifted_by = (
                            "a credential rotation clears it — automatic "
                            "only on the active slot — so this may already be "
                            "stale; a re-login is needed only if it persists"
                            if (rec.struck_fp or "").startswith("sha256:")
                            else "only a re-login replacing the stored "
                                 "credential clears it"
                        )
                        # THE LINE MUST SAY WHAT THE VERDICT SAYS. It fired
                        # on the RAW count while `token_dead` doubted the same
                        # strike, so a slot that keeps being fetched was
                        # announced as quarantined and the remedy named a
                        # re-login nobody needed — the consume-gate race reads
                        # exactly like an expired token in the one place a
                        # person looks.
                        _doubted = _strike_is_suspected_race(
                            int(row["authDeadStrikes"]),
                            _num_or_none(row.get("fetchedAt")),
                            now,
                        )
                        if _doubted:
                            _logger.info(
                                "Account %s (%s): a refresh answered %s, but "
                                "this lineage has succeeded before, so this "
                                "first strike is DOUBTED as a race — the slot "
                                "keeps being fetched and one retry settles it. "
                                "No re-login is implied. Strike %s of %s.",
                                num,
                                (_ident[0] if _ident else "unknown"),
                                rec.error,
                                row["authDeadStrikes"],
                                AUTH_DEAD_STRIKES,
                            )
                        else:
                            # NOT "the token endpoint answered":
                            # no_refresh_token is decided before any request
                            # is built.
                            _logger.warning(
                                "Account %s (%s) is quarantined: its stored "
                                "credential's refresh failed with %s, so it is "
                                "not fetched and reads "
                                "\"re-login may be needed\" — %s. Strike %s of "
                                "%s.",
                                num,
                                (_ident[0] if _ident else "unknown"),
                                rec.error,
                                _lifted_by,
                                row["authDeadStrikes"],
                                AUTH_DEAD_STRIKES,
                            )
                    # Additive field (absent/None = legacy unconditional
                    # binding). Always overwrite: a legacy writer's strike
                    # must bind unconditionally, not inherit a stale
                    # fingerprint from an earlier, already-healed strike.
                    row["struckFingerprint"] = rec.struck_fp

        with self._lock():
            rows = self._read_rows()
            for num in outcomes:
                identity = identities[num]
                row = rows.get(num)
                expected: str | None = None
                if claims is not None:
                    expected = claims.get(num)
                    if (
                        expected is None
                        or not self._matches(row, identity)
                        or not isinstance(row, dict)
                        or row.get("claimId") != expected
                    ):
                        continue
                elif (
                    isinstance(row, dict)
                    and row.get("claimId") is not None
                    # Only a live lease defers an unfenced writer; a crashed
                    # claimer's leftover ticket must age out, not block forever.
                    and now < (_num_or_none(row.get("claimUntil")) or 0.0)
                ):
                    continue
                elif not self._matches(row, identity):
                    rows[num] = row = self._fresh_row(identity)
                assert isinstance(row, dict)
                apply(num, row)
            if accepted:
                self._write_rows(rows)
        return accepted

    def mark_at_limit(
        self,
        num: str,
        identities: dict[str, Identity],
        models: tuple[str, ...] = (),
        account_uuid: str | None = None,
        wall_until: float | None = None,
        claim: str | None = None,
    ) -> None:
        """Persist that ``num`` is at its limit, per a signal the poller
        cannot see (the pin's own 429 on ``/v1/messages``, not a fetch).

        ``account_uuid`` is the roster's account on ``num`` when the caller
        names it, stored as ``walledUuid``. The key's presence (a null value
        when the uuid is unknown) makes the stored reading unable to void the
        mark; a mark without it is LEGACY and yields to the row's own
        reading (see ``_wall_is_contradicted``). A mark kept past an
        account change needs no check of its own: the row's
        (email, organizationUuid) guard already reads another account's row
        as empty and replaces it on the next write.

        Expires at ``min(`` the row's OWN stored reading's earliest
        relevant-window reset still ahead, ``now + WALL_FALLBACK_S)``, by the
        FULL (100%) windows first: while any is still ahead the span is that
        earliest reset over ALL relevant windows (not the full window's own
        reset), whatever else rolled; else one that rolled within
        ``RESET_SLACK_S`` is a straggler 429 and marks nothing; else the
        reading is stale and the mark is ``WALL_FALLBACK_S``. With no full
        window, one that rolled within ``RESET_SLACK_S`` marks nothing. ``wall_until``, the 429's own
        reset as the caller measured it, caps the result. A 5h window's
        own reset sits inside ``WALL_FALLBACK_S`` so the mark expires at
        that genuine reset, but a stored 7d (or scoped, or malformed
        far-future) reset is capped at the fallback instead, well before its
        own reset: the mark lifts on the trade that a possibly-early release
        beats parking it for days; ``WALL_FALLBACK_S`` from now alone when no
        reading is stored to key it on. A 5h window that is not running
        (``oauth.five_hour_live``) takes no part in the span, and is never the
        window marked full (see ``walledWindow``). While the mark has not
        expired, ``entries()`` reports the slot as walled and
        ``UsageEntry.decision_value()`` reads it full for decisions. A
        repeated call overwrites any prior mark with this newer observation.

        ``claim`` is the reply's
        ``anthropic-ratelimit-unified-representative-claim``, which names the
        limit: its window (the claim itself when unknown) is marked instead of
        the guess, and only a reading that lists that window lifts the mark.

        ``record`` removes the mark early on a fenced, successful fetch that
        started more than ``CLAIM_TTL_S`` (90 s) after it (``walledAt``), reads
        every window and any spend cap under ``WALL_LIFT_PCT``, and lists the
        marked per-model window. A failed fetch, or one started sooner, lifts
        nothing. Nothing else lifts it: ``record_header_reading`` and ``adopt``
        never check, and a header-probe reading (``source: headers``) does not
        count as complete here.
        """
        now = self.clock()
        fallback = now + WALL_FALLBACK_S

        def apply(_num: str, row: dict) -> None:
            last_good = row.get("lastGood")
            five_live = oauth.five_hour_live(last_good)
            # A 5h window that is not running sets no span and is no wall.
            readings = [
                w for w in oauth.relevant_windows(last_good, models)
                if five_live or w[0] != oauth.FIVE_HOUR_LABEL
            ]
            windows = [
                (pct, ts)
                for _, pct, resets_at in readings
                if (ts := parse_reset_ts(resets_at)) is not None
            ]
            full = [ts for pct, ts in windows if pct >= 100.0]
            ahead = min([ts for _, ts in windows if ts > now] + [fallback])
            rolled = [ts for _, ts in windows if now - RESET_SLACK_S < ts <= now]
            if full and max(full) > now:  # the wall is still ahead
                until = ahead
            elif full:  # it just rolled: a straggler; long ago: stale
                until = min((ts for ts in full if ts > now - RESET_SLACK_S), default=fallback)
            else:
                until = min(rolled) if rolled else ahead
            row["walledUntil"] = until if wall_until is None else min(until, wall_until)
            row["walledAt"] = now
            row["walledUuid"] = account_uuid
            # The 429 does not name its window on this path: one already at
            # 100 in the stored reading is the wall, else a running 5h is the
            # long-standing guess, else the highest weekly one. No reading, no
            # guess (None keeps the full 5h-and-7d synthesis).
            top = max(readings, key=lambda w: w[1], default=("7d", 0.0))
            if claim:
                row["walledClaim"] = claim
                row["walledWindow"] = {
                    "five_hour": oauth.FIVE_HOUR_LABEL, "seven_day": "7d",
                    **{c: name for name, c in oauth._UNIFIED_SCOPED_WINDOWS.values()},
                }.get(claim, claim)
            else:
                row.pop("walledClaim", None)
                row["walledWindow"] = (
                    None if not last_good
                    else top[0] if top[1] >= 100.0 or not five_live
                    else oauth.FIVE_HOUR_LABEL
                )

        self._mutate(identities, [num], apply)

    def mark_refused(self, num: str, identities: dict[str, Identity]) -> None:
        """Persist that the API refused a model request on ``num``, an answer
        no profile probe or usage reading carries. ``entries()`` reports
        ``refused_until`` for ``REFUSAL_BAR_S``. Unlike ``mark_at_limit`` it
        touches no reading, so no other reader (nor a hand switch) changes."""
        until = self.clock() + REFUSAL_BAR_S
        self._mutate(
            identities, [num], lambda _n, row: row.update(refusedUntil=until)
        )

    def record_header_reading(
        self,
        num: str,
        identities: dict[str, Identity],
        headers: Mapping[str, str],
    ) -> bool:
        """Record a 5h/7d reading straight off a ``/v1/messages`` reply's own
        rate-limit headers (see the ``USAGE_HEADER_*`` names above) — no
        fetch involved, free on a request that already went out. Not an
        attempt: never touches the attempt ledger and never resets
        failure/backoff state (a header reading says nothing about whether
        the next real fetch will succeed). Other stored windows (per-model,
        extra usage — the headers carry neither) are left as they were.

        Sets ``fetchedAt`` to ``now`` so the reading is trusted immediately,
        but leaves the real endpoint still due at ``lastAttemptAt +
        CANDIDATE_MAX_INTERVAL_S`` (``nextPollAt = max(existing, that)`` —
        never pulled EARLIER than a plan already in place), so while replies
        keep flowing the endpoint is still asked at least every
        ``CANDIDATE_MAX_INTERVAL_S`` for what these headers don't carry,
        instead of on every scheduled tick -- except an http-429 row, which
        stays un-probed until ``backoffUntil`` regardless of ``nextPollAt``.
        A row with no ``lastAttemptAt`` (never fetched) has no attempt to
        defer from. With no ``nextPollAt`` it is given ``now`` (and
        ``pollIntervalS = CANDIDATE_MAX_INTERVAL_S`` if it has none): due for
        the engine's own gate, which an absent plan never is while readings
        keep the row fresh, and read by an outside reader (``now >
        nextPollAt + pollIntervalS``) as a missed cycle only after 600s with
        no fetch. A ``nextPollAt`` already in place is left as written.

        Callers must throttle themselves — the pin calls this at most once
        per 30s per slot; a hot path replying every request would otherwise
        write the store that often.

        Records nothing and returns False when the row carries any auth
        strike (``authDeadStrikes`` > 0), or any endpoint failure whose
        ``lastError`` is not ``"http-429"``: a header reading refreshes only
        a row whose last endpoint fetch either succeeded or hit the usage
        endpoint's own budget. Bumping ``fetchedAt`` on a struck or
        non-429-failed row would otherwise reach past the endpoint's own
        failure/strike machinery — erasing ``_strike_is_suspected_race``'s
        doubt (it compares the strike time against ``fetchedAt``) and
        letting ``entries()`` trust the row again at age 0 through the whole
        backoff — so the strike and non-429 failure state stays keyed on the
        endpoint alone.

        A row failed with ``http-429`` is the one exception: a reply
        header is a genuine current reading of the ACCOUNT, and a 429 on the
        usage endpoint (a shared budget, not an account signal) says nothing
        about it. Recorded exactly as a healthy row is — ``lastGood`` and
        ``fetchedAt`` update — while ``consecutiveFailures``, ``lastError``,
        ``last429At`` and ``backoffUntil`` are left untouched, so no
        endpoint poll is invited before the backoff itself clears.

        Returns True when a reading was recorded (a 5h or 7d utilization
        header was present and the row was eligible); False, recording
        nothing, otherwise. A reply with no 5h header (an account with no
        running 5h window) still records its 7d reading and carries no 5h
        window: the stored one is dropped, not trusted as fresh.
        """
        five_pct = _header_pct(headers, USAGE_HEADER_5H_PCT)
        seven_pct = _header_pct(headers, USAGE_HEADER_7D_PCT)
        if five_pct is None and seven_pct is None:
            return False
        five_reset = _header_reset(headers, USAGE_HEADER_5H_RESET)
        seven_reset = _header_reset(headers, USAGE_HEADER_7D_RESET)
        recorded = False

        def apply(_num: str, row: dict) -> None:
            nonlocal recorded
            if int(row.get("authDeadStrikes") or 0) > 0 or (
                int(row.get("consecutiveFailures") or 0) > 0
                and row.get("lastError") != "http-429"
            ):
                return
            recorded = True
            now = self.clock()
            last_good = dict(row.get("lastGood") or {})
            if five_pct is not None:
                five_entry: dict = {"pct": five_pct}
                if five_reset is not None:
                    five_entry["resets_at"] = five_reset
                last_good["five_hour"] = five_entry
            else:
                last_good.pop("five_hour", None)
            if seven_pct is not None:
                old7 = _seven_pct(last_good)
                if old7 is not None and old7 - seven_pct >= SEVEN_FALL_PCT:
                    row["headerSevenDayDrop"] = True  # read by `record`
                seven_entry: dict = {"pct": seven_pct}
                if seven_reset is not None:
                    seven_entry["resets_at"] = seven_reset
                last_good["seven_day"] = seven_entry
            row["lastGood"] = last_good
            row["fetchedAt"] = now
            existing_next = _num_or_none(row.get("nextPollAt"))
            last = _num_or_none(row.get("lastAttemptAt"))
            if last is not None:
                floor = last + CANDIDATE_MAX_INTERVAL_S
                row["nextPollAt"] = (
                    floor if existing_next is None else max(existing_next, floor)
                )
            elif existing_next is None:
                # Never attempted, no plan: due now for the engine's gate; the
                # interval is a deadline for an outside reader, not a cadence.
                row["nextPollAt"] = now
                if _num_or_none(row.get("pollIntervalS")) is None:
                    row["pollIntervalS"] = CANDIDATE_MAX_INTERVAL_S

        self._mutate(identities, [num], apply)
        return recorded

    def adopt(
        self,
        readings: dict[str, tuple[dict, float]],
        identities: dict[str, Identity],
        hold_s: float | None = None,
    ) -> set[str]:
        """Merge measurements another machine took for the same accounts.

        ``readings`` maps slot → ``(usage, age_s)``: the usage dict in the
        shape :func:`oauth.build_usage_result` produces, and how old that
        measurement was when it was handed over. An age rather than a
        timestamp, so the two machines' clocks never have to agree:
        ``fetchedAt`` becomes ``now - age_s`` on this store's clock.

        A reading replaces ``lastGood`` only when it is newer than the stored
        one, so a measurement this machine made itself is never downgraded.
        Fetch state (failures, backoff, poll plan, claim) is left alone: it
        describes this machine's own requests, and a fetch already in flight
        still records normally when it lands. The one exception is a
        confirmed probe rejection's deadline (``rejected.resets_at``, see
        :func:`_rejection_deadline`): the server's refusal binds the account
        on every machine, so an adopted one extends ``backoffUntil`` the way
        :meth:`record` does for a local probe, never shortening a later one.

        ``hold_s`` > 0 stamps ``heldUntil``: no collector fetches the slot
        before then (``_row_eligible``, ``due_candidate``), and its last-good
        stays decision-trusted meanwhile. The hold never runs past the stored
        reading's earliest window reset, scoped windows included (after it the
        reading no longer describes that window), nor past ``TRUST_MAX_AGE_S``
        from the stored measurement, so a slot cannot sit unfetched on data
        too old to act on, and a producer that stops renewing it gets ordinary
        collection back when it lapses. The latest hold replaces an earlier
        one, so ``hold_s`` 0 lifts it; ``None`` leaves it as it is. Returns
        the slots whose ``lastGood`` was replaced.
        """
        if not readings:
            return set()
        now = self.clock()
        adopted: set[str] = set()

        def apply(num: str, row: dict) -> None:
            usage, age_s = readings[num]
            fetched_at = now - max(0.0, age_s)
            stored = _num_or_none(row.get("fetchedAt"))
            if stored is None or fetched_at > stored:
                row["lastGood"] = usage
                row.pop("headerSevenDayDrop", None)  # the baseline is replaced whole
                row["fetchedAt"] = fetched_at
                stored = fetched_at
                adopted.add(num)
                deadline = _rejection_deadline(usage, now)
                current = _num_or_none(row.get("backoffUntil"))
                if deadline is not None and (current is None or deadline > current):
                    row["backoffUntil"] = deadline
            if hold_s is None:
                return
            held_until = min(now + hold_s, stored + TRUST_MAX_AGE_S)
            # Every scoped window, not only the models this machine watches:
            # the store does not know them, and a hold lifted early costs one
            # fetch at most.
            reset_at = _earliest_reset(row.get("lastGood"), ("all",))
            if reset_at is not None:
                held_until = min(held_until, reset_at)
            if held_until > now:
                row["heldUntil"] = held_until
            else:
                row.pop("heldUntil", None)

        self._mutate(identities, readings.keys(), apply)
        return adopted

    def set_poll_plan(
        self,
        plans: dict[str, tuple[float | None, float | None]],
        identities: dict[str, Identity],
    ) -> None:
        """Persist the scheduler's per-slot ``(nextPollAt, pollIntervalS)``.

        A no-plan row's day-long plan is never pulled earlier here: the
        switch-time replan targets ``now`` for any row with a failure count,
        which would ask a no-plan token once per switch-in. Only a later plan
        replaces it; `clear_dead_token` is the one way to drop it. Neither
        field touched here is ``backoffUntil``, so a live 429 wall is never
        shortened by a replan.
        """
        if not plans:
            return

        def apply(num: str, row: dict) -> None:
            next_poll_at, interval = plans[num]
            held = _num_or_none(row.get("nextPollAt"))
            if (
                row.get("lastError") == NO_PLAN_ERROR
                and held is not None
                and (next_poll_at is None or next_poll_at < held)
            ):
                return
            row["nextPollAt"] = next_poll_at
            row["pollIntervalS"] = interval

        self._mutate(identities, plans.keys(), apply)

    def clear_dead_token(
        self,
        nums: Iterable[str],
        identities: dict[str, Identity],
        *,
        revoke_claim: bool = True,
        strike_only: bool = False,
        expected_fingerprints: dict[str, str | None] | None = None,
        claims: dict[str, str] | None = None,
    ) -> set[str]:
        """Lift the dead-token quarantine for slots whose credential was refreshed.

        Called after a re-login/add rewrites a slot's stored credential: the
        strike count (and, for the default full clear, the failure/backoff
        state riding with it) no longer reflects reality, and the account
        must become fetch-eligible again so the next pass can prove the new
        token good. A no-op for rows with no strikes.

        The defaults are for a caller that REWROTE the credential: that
        lineage is dead, so its fetch lease and its whole failure history go
        with it. The three keywords are the opposite caller — the collector,
        which merely OBSERVES a strike heal from a lock-free ``fetch=set()``
        read and has no credential change of its own to fence:

        ``revoke_claim=False`` keeps ``claimId``, the field ``record()``
        fences on, so a different collector's in-flight lease survives.
        ``strike_only=True`` keeps ``consecutiveFailures``/``lastError``/
        ``backoffUntil``: a fingerprint that stopped matching is no evidence
        the server's 429 throttle lifted. ``expected_fingerprints`` re-checks
        ``struckFingerprint`` UNDER THIS METHOD'S LOCK against what that
        lock-free read saw, so a strike landing in the gap is not overwritten
        by a stale decision; a row that no longer matches is left alone.

        ``claims`` is the collector's way to clear without taking a row away
        from a fetch in flight, and it implies ``revoke_claim=False``: the slot
        → lease ids it holds itself (empty when it holds none). It clears on
        what it read, so:

        - a slot named in ``claims`` is cleared only while that lease is still
          the row's, and the lease is kept: :meth:`record` then accepts the
          holder's outcome, and the backoff a failure sets is the row's own;
        - any other slot is cleared only when it still carries a strike and
          no live lease is on it. Under a lease, the holder clears it, or a
          later pass does once the lease has ended. With no strike left,
          someone else cleared it since the caller looked, and the failure
          state now on the row belongs to a newer fetch.

        Returns the slots cleared.
        """
        nums = list(nums)
        if not nums:
            return set()
        now = self.clock()
        cleared: set[str] = set()

        def apply(num: str, row: dict) -> None:
            if (
                expected_fingerprints is not None
                and row.get("struckFingerprint") != expected_fingerprints.get(num)
            ):
                return  # the row moved since the caller's lock-free read
            if claims is not None:
                if num in claims:
                    if row.get("claimId") != claims[num]:
                        return
                elif not int(row.get("authDeadStrikes") or 0) or _live_claim(
                    _num_or_none(row.get("claimUntil")),
                    _num_or_none(row.get("lastAttemptAt")),
                    now,
                ):
                    return
            # BOTH DIRECTIONS OR NEITHER: a transition log that speaks only
            # on the way in reports every recovery as a permanent fault. Only
            # a struck row speaks — every re-login and add calls this on
            # unstruck rows, and a line per call would bury the transitions.
            if int(row.get("authDeadStrikes") or 0) >= AUTH_DEAD_STRIKES:
                # STORE-FACT WORDING (transfer.py's own rule): this method
                # never reads a credential and only the collector path passes a
                # fingerprint, so a comparison claim is one it did not make —
                # and false outright for a forced import of the byte-identical
                # generation (`same_generation`).
                _logger.info(
                    "Account %s (%s) is out of quarantine: its dead-token "
                    "strike was cleared, so it is fetched again.",
                    num,
                    identities[num][0],  # _mutate already indexed it
                )
            cleared.add(num)
            if revoke_claim and claims is None:
                row["claimId"] = None
                row["claimUntil"] = 0.0
            row["authDeadStrikes"] = 0
            row["struckFingerprint"] = None
            row["struckAt"] = None
            if not strike_only:
                # A strike heal is evidence the FINGERPRINT no longer matches,
                # not evidence the server's own 429 throttle lifted:
                # `backoffUntil`/`lastError` are the server's word, and erasing
                # them re-opens a token still inside its own block. The
                # unconditional copy of these three lines that the merge left
                # below this guard defeated it entirely.
                if row.get("lastError") == NO_PLAN_ERROR:
                    # A new login may carry a plan: drop the day-long one.
                    row["nextPollAt"] = row["pollIntervalS"] = None
                row["consecutiveFailures"] = 0
                row["lastError"] = None
                row["backoffUntil"] = None

        self._mutate(identities, nums, apply)
        return cleared


def _num_or_none(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _pruned_attempts(row: dict, now: float) -> list[float]:
    """The row's ``attempts`` ledger, filtered to timestamps still inside
    ``ATTEMPT_WINDOW_S``. A row with no ledger (stored without one,
    or never fetched) reads as empty rather than refusing it."""
    ledger = row.get("attempts")
    if not isinstance(ledger, list):
        return []
    cutoff = now - ATTEMPT_WINDOW_S
    return [t for t in ledger if isinstance(t, (int, float)) and t > cutoff]


def _row_eligible(
    row: dict,
    now: float,
    respect_plans: bool,
    repair_overslept: bool = False,
    *,
    struck_ok: bool = False,
) -> bool:
    """Fetch eligibility of a stored row, evaluated under the write lock
    (see :meth:`UsageStore.reserve` for the two caller modes and
    ``struck_ok``)."""
    # The hourly attempt cap binds in every mode, forced or scheduled: a row
    # that already spent its budget this trailing hour is ineligible however
    # due or stale it looks.
    if len(_pruned_attempts(row, now)) >= ATTEMPTS_PER_HOUR_MAX:
        return False
    # A suspected race stays eligible ON PURPOSE: the strike blocks the fetch,
    # and only a fetch can succeed, so vetoing here is what made one
    # `invalid_grant` permanent. Backoff below still paces the single retry.
    if (
        not struck_ok
        and int(row.get("authDeadStrikes") or 0) >= AUTH_DEAD_STRIKES
        and not _strike_is_suspected_race(
            int(row.get("authDeadStrikes") or 0),
            _num_or_none(row.get("fetchedAt")),
            _strike_time(row),
        )
    ):
        return False
    backoff_until = _num_or_none(row.get("backoffUntil"))
    if backoff_until is not None and now < backoff_until:
        return False
    held_until = _num_or_none(row.get("heldUntil"))
    if held_until is not None and now < held_until:
        return False
    if _live_claim(
        _num_or_none(row.get("claimUntil")),
        _num_or_none(row.get("lastAttemptAt")),
        now,
    ):
        return False
    fetched_at = _num_or_none(row.get("fetchedAt"))
    stale = fetched_at is None or (now - fetched_at) > SERVE_TTL_S
    next_poll_at = _num_or_none(row.get("nextPollAt"))
    poll_due = next_poll_at is not None and now >= next_poll_at
    if (
        row.get("lastError") == NO_PLAN_ERROR
        and next_poll_at is not None
        and not poll_due
    ):
        return False  # its day-long plan binds in every mode, escalation included
    overslept = repair_overslept and _plan_oversleeps_interval(
        next_poll_at,
        _num_or_none(row.get("pollIntervalS")),
        now,
    )

    if respect_plans:
        return stale and (poll_due or next_poll_at is None or overslept)
    if repair_overslept:
        return poll_due or (stale and (next_poll_at is None or overslept))
    return poll_due or stale


def with_sentinel(entry: UsageEntry, sentinel: str | None) -> UsageEntry:
    """Overlay a derived sentinel state on a stored entry (read model only)."""
    if sentinel is None:
        return entry
    return replace(entry, sentinel=sentinel)


def json_decision_value(entry: UsageEntry) -> dict | str | None:
    """Decision-grade value for a JSON export (``--list``/``--status``).

    Same as ``entry.decision_value()`` except a walled row's synthetic full
    reading (built only to drive the switch decision) never substitutes for
    the real measurement: exporting it as "ok" would hand ``cswap
    import-usage`` a fabricated reading to persist as a real lastGood. A
    sentinel still wins and the STALE_OK_S/``trust_extended`` freshness gate
    still applies, from the entry's own stored reading — this only turns
    ``walled`` off before those checks run.
    """
    return replace(entry, walled=False).decision_value()
