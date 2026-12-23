"""Tests for the per-account usage store."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from claude_swap import oauth, usage_store
from claude_swap.poll_policy import (
    CANDIDATE_MAX_INTERVAL_S,
    NO_PLAN_ERROR,
    NO_PLAN_POLL_INTERVAL_S,
    POST_429_MIN_INTERVAL_S,
    RESET_SLACK_S,
)
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.usage_store import (
    BACKOFF_BASE_S,
    BACKOFF_CAP_S,
    CLAIM_TTL_S,
    SERVE_TTL_S,
    STALE_OK_S,
    TRUST_MAX_AGE_S,
    FetchRecord,
    UsageEntry,
    UsageStore,
    due_candidate,
    due_candidates,
    with_sentinel,
)

IDENT = {"1": ("a@x.com", ""), "2": ("b@x.com", "org-2")}
USAGE = {"five_hour": {"pct": 25.0}, "seven_day": {"pct": 10.0}}


class FakeClock:
    def __init__(self, start: float = 1_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    return UsageStore(tmp_path / "cache", clock=clock)


class TestSchema:
    def test_empty_when_missing(self, store):
        entries = store.entries(IDENT)
        assert entries["1"] == UsageEntry()
        assert entries["1"].decision_value() is None

    def test_versionless_legacy_snapshot_ignored(self, store):
        store.path.parent.mkdir(parents=True)
        store.path.write_text(
            json.dumps({"timestamp": 123, "data": {"1": USAGE}}), encoding="utf-8"
        )
        assert store.entries(IDENT)["1"].last_good is None

    def test_corrupt_file_ignored(self, store):
        store.path.parent.mkdir(parents=True)
        store.path.write_text("{not json", encoding="utf-8")
        assert store.entries(IDENT)["1"] == UsageEntry()

    def test_round_trip(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        assert raw["schemaVersion"] == 2
        row = raw["accounts"]["1"]
        assert row["email"] == "a@x.com"
        assert row["lastGood"] == USAGE
        assert row["fetchedAt"] == clock.now
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.age_s == 0.0
        assert entry.decision_value() == USAGE


class TestStaleOnError:
    def test_failure_preserves_last_good(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(60)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.age_s == 60.0
        assert entry.last_error == "http-429"
        assert entry.consecutive_failures == 1
        # Still trusted for decisions while within STALE_OK_S.
        assert entry.decision_value() == USAGE

    def test_too_stale_is_unknown_for_decisions(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(STALE_OK_S + 1)
        entry = store.entries(IDENT)["1"]
        assert entry.decision_value() is None
        # ... but display still sees the measurement + its age.
        assert entry.last_good == USAGE
        assert entry.age_s == STALE_OK_S + 1

    def test_success_clears_failure_state(self, store, clock):
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(5)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.last_error is None
        assert entry.backoff_until is None
        assert entry.decision_value() == USAGE

    def test_success_with_no_windows(self, store):
        store.record({"1": FetchRecord(usage=None)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.last_error is None
        assert entry.fetched_at is not None
        assert entry.decision_value() is None


class TestExtendedTrust:
    """Deliberate staleness (failure state, scheduler cadence) stays trusted."""

    def test_in_backoff_past_stale_ok_is_still_trusted(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(STALE_OK_S)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=480.0)}, IDENT
        )
        clock.advance(60)
        entry = store.entries(IDENT)["1"]
        assert entry.age_s > STALE_OK_S
        assert entry.in_backoff(clock.now)
        assert entry.trust_extended
        assert entry.decision_value() == USAGE

    def test_within_poll_plan_past_stale_ok_is_trusted(self, store, clock):
        store.record(
            {"1": FetchRecord(usage=USAGE), "2": FetchRecord(usage=USAGE)}, IDENT
        )
        due = clock.now + 600.0
        store.set_poll_plan({n: (due, 600.0) for n in ("1", "2")}, IDENT)
        clock.advance(400)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.decision_value() == USAGE
        # Past nextPollAt the poll is due but may not have been tried yet (a
        # tick is up to 360s long): the staleness is still scheduler-chosen.
        clock.advance(250)
        assert store.entries(IDENT)["1"].decision_value() == USAGE
        # Once the poll was attempted and no fresh fetch landed, it is not.
        store.claim(["2"], IDENT)
        clock.advance(CLAIM_TTL_S + 1)
        entries = store.entries(IDENT)
        assert entries["1"].decision_value() == USAGE
        assert entries["2"].decision_value() is None
        # Nor does an untried poll (a tick never reached it, or the hourly
        # attempt cap refused it) outlive one poll interval past nextPollAt.
        clock.now = due + 600.0 - 1
        assert store.entries(IDENT)["1"].decision_value() == USAGE
        clock.now = due + 600.0 + 1
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_trust_ceiling_wins_over_non_429_failure_state(self, store, clock):
        # A non-429 failure (timeout/network) past the general ceiling reads as
        # unknown: such an error is no evidence the last_good still holds, so
        # the unknown-path machinery must take back over.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S + 1)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 2
        assert entry.decision_value() is None

    def _usage_resetting_at(self, clock, seconds_ahead):
        from datetime import datetime, timezone

        iso = (
            datetime.fromtimestamp(clock.now + seconds_ahead, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        return {
            "five_hour": {"pct": 25.0, "resets_at": iso},
            "seven_day": {"pct": 10.0, "resets_at": iso},
        }

    def test_429_staleness_expires_at_window_reset(self, store, clock):
        # Once the window has reset, usage is zeroed and last_good is obsolete —
        # it reads as unknown so the unknown-path machinery takes over. This is
        # the natural, data-driven bound (no fixed clock): trust ends exactly
        # when the measured value can no longer hold.
        usage = self._usage_resetting_at(clock, 600.0)  # resets in 10 min
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(601.0)  # past the window reset
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.decision_value() is None
        assert entry.last_good == usage  # display still sees it

    @pytest.mark.parametrize("error,kwargs", [
        ("http-429", {"retry_after_s": 480.0}),
        ("timeout", {}),
    ])
    def test_a_failed_reading_is_trusted_up_to_the_poll_period(
        self, store, clock, error, kwargs
    ):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(error=error, **kwargs)}, IDENT)
        clock.advance(POST_429_MIN_INTERVAL_S)
        entry = store.entries(IDENT)["1"]
        assert entry.trust_extended
        assert entry.decision_value() == USAGE

    @pytest.mark.parametrize("error,kwargs", [
        ("http-429", {"retry_after_s": 480.0}),
        ("timeout", {}),
    ])
    def test_a_failed_reading_past_the_poll_period_is_unknown(
        self, store, clock, error, kwargs
    ):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(error=error, **kwargs)}, IDENT)
        clock.advance(POST_429_MIN_INTERVAL_S + 1)
        entry = store.entries(IDENT)["1"]
        assert not entry.trust_extended
        assert entry.decision_value() is None

    def test_backoff_expiry_does_not_extend_trust_past_the_poll_period(
        self, store, clock
    ):
        # A failed row is not trusted again once its OWN backoff expires,
        # up to TRUST_MAX_AGE_S or otherwise: backoff state does not
        # matter to trust, only age since the last success does.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(BACKOFF_BASE_S + 1)
        assert not store.entries(IDENT)["1"].in_backoff(clock.now)
        clock.advance(POST_429_MIN_INTERVAL_S)  # ...but still past the cap
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_a_far_future_429_reset_does_not_extend_trust_either(
        self, store, clock
    ):
        # A 429-frozen reading is not trusted up to its window's own
        # reset: a reset far in the future does not rescue a stale
        # poll past the poll period.
        from datetime import datetime, timezone

        far = (
            datetime.fromtimestamp(clock.now + 100_000.0, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        usage = {
            "five_hour": {"pct": 25.0, "resets_at": far},
            "seven_day": {"pct": 10.0, "resets_at": far},
        }
        store.record({"1": FetchRecord(usage=usage)}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        clock.advance(POST_429_MIN_INTERVAL_S + 1)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_trust_ceiling_wins_over_non_failed_stale_plan(self, store, clock):
        # A row past TRUST_MAX_AGE_S with no failure reads as unknown even
        # with a LIVE plan (nextPollAt still ahead) -- the ceiling must win
        # over the scheduler-cadence extension, not just over "no plan at
        # all" (which trust_extended would already refuse for its own
        # reason).
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan(
            {"1": (clock.now + TRUST_MAX_AGE_S + 500.0, 500.0)}, IDENT
        )
        clock.advance(TRUST_MAX_AGE_S + 1)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.decision_value() is None



class TestBackoff:
    def test_exponential_backoff(self, store, clock):
        expected = [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
        for i, want in enumerate(expected):
            store.record({"1": FetchRecord(error="http-500")}, IDENT)
            entry = store.entries(IDENT)["1"]
            assert entry.consecutive_failures == i + 1
            assert entry.backoff_until == pytest.approx(clock.now + want)
            clock.advance(want + 1)

    def test_backoff_cap(self):
        assert usage_store._failure_backoff_s(50, None) == BACKOFF_CAP_S

    def test_huge_failure_count_does_not_overflow(self):
        # A permanently failing account increments consecutiveFailures forever;
        # past 1024 failures 2**(n-1) no longer converts to float and the old
        # code raised OverflowError before min() could cap it — killing every
        # subsequent tick (the crash also stopped the state write, so the
        # counter never moved and the loop errored forever).
        assert usage_store._failure_backoff_s(1025, None) == BACKOFF_CAP_S
        assert usage_store._failure_backoff_s(10_000, 90.0) == BACKOFF_CAP_S

    def test_record_failure_on_saturated_counter_does_not_raise(self, store, clock):
        store.path.parent.mkdir(parents=True)
        store.path.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "accounts": {
                        "1": {
                            "email": "a@x.com",
                            "consecutiveFailures": 1024,
                            "lastError": "refresh-failed",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        store.record({"1": FetchRecord(error="refresh-failed")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 1025
        assert entry.backoff_until == pytest.approx(clock.now + BACKOFF_CAP_S)

    def test_retry_after_is_the_floor(self, store, clock):
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=90.0)}, IDENT
        )
        entry = store.entries(IDENT)["1"]
        # First failure computes 30s, but the server asked for 90s — honored as
        # the floor. No margin below BACKOFF_CAP_S: there our own curve already
        # governs, and adding to a short ask would overtake it.
        assert entry.backoff_until == pytest.approx(clock.now + 90.0)
        assert entry.in_backoff(clock.now + 89)
        assert not entry.in_backoff(clock.now + 91)

    def test_own_curve_may_exceed_retry_after(self):
        assert usage_store._failure_backoff_s(5, 10.0) == pytest.approx(480.0)
        assert BACKOFF_BASE_S * 2**4 == 480.0

    def test_edge_429_backoff_floors_at_edge_backoff(self, store, clock):
        # "Retry-After: 0" is the saturated-window edge: the token's rolling
        # hour is full and frees only as old requests age out, so even the
        # first backoff waits EDGE_BACKOFF_S; the exponential curve may push
        # past it, capped at BACKOFF_CAP_S.
        expected = [300.0, 300.0, 300.0, 300.0, 480.0, 600.0, 600.0]
        for i, want in enumerate(expected):
            store.record(
                {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
            )
            entry = store.entries(IDENT)["1"]
            assert entry.consecutive_failures == i + 1
            assert entry.backoff_until == pytest.approx(clock.now + want)
            clock.advance(want + 1)

    def test_a_non_429_retry_after_zero_does_not_take_the_saturated_edge(
        self, store, clock
    ):
        """I-4 (round-10 review): `retry_after_s == 0` used to return before
        the `rate_limited` arm split, so ANY error carrying `Retry-After: 0`
        (e.g. a Cloudflare 503 "retry now") took the 429-only saturated-edge
        floor (EDGE_BACKOFF_S=300s) meant for a rate-limited token's full
        rolling hour. `_classify_usage_error` (oauth.py) parses Retry-After
        for any HTTPError code, not just 429, so this is reachable. A 503
        asking to be retried immediately should fall through to the plain
        exponential curve instead, same as no Retry-After header at all.
        """
        store.record(
            {"1": FetchRecord(error="http-503", retry_after_s=0.0)}, IDENT
        )
        entry = store.entries(IDENT)["1"]
        # 30s: BACKOFF_BASE_S at failures=1, the plain curve — NOT 300s
        # (EDGE_BACKOFF_S), which is the 429-only saturated-edge floor.
        assert entry.backoff_until == pytest.approx(clock.now + 30.0)

    def test_retry_after_floor_is_capped(self):
        # A pathological Retry-After can never park an account for hours.
        assert usage_store._failure_backoff_s(1, 50000.0) == pytest.approx(
            usage_store.RETRY_AFTER_FLOOR_CAP_S
        )

    def test_hour_scale_retry_after_honored(self):
        # The usage endpoint's burst block spans its ~1h rolling window and the
        # server's Retry-After counts that down to a fixed deadline (measured;
        # probing does not re-arm it). Capping it to minutes just re-probes two
        # or three times inside a block that lasts the full window anyway —
        # wasted requests — so an hour-scale Retry-After is honored whole, plus
        # the margin, up to the safety cap.
        assert usage_store._failure_backoff_s(1, 3600.0) == pytest.approx(4500.0)
        assert usage_store.RETRY_AFTER_FLOOR_CAP_S >= 4500.0

    def test_hour_scale_margin_clears_the_measured_re_block_band(self):
        # Honoring Retry-After *exactly* puts the retry on the deadline itself,
        # where the server is not reliably ready: measured over this machine's
        # log (re-measured 2026-08-03, round 8, method in the
        # RETRY_AFTER_MARGIN_S comment), 20 of 35 block lapses re-blocked
        # within 900s of their own deadline (+2s … +887s) and each cost a
        # fresh full hour, while the next one after that is +1004s. ("20 of
        # 35", not "of 38": 3 of the 38 raw gaps are negative — not a uniform
        # mechanism (per-gap detail in the RETRY_AFTER_MARGIN_S comment) —
        # excluded from both numerator and denominator so the fraction stays
        # apples-to-apples; the prior "21 of 36"/"2 of 38" figures here
        # reproduce too, on the OTHER of two equally-valid readings — round 8
        # switched readings, it did not correct a non-reproducing figure; see
        # the RETRY_AFTER_MARGIN_S comment for which reading and why.) On the
        # hour-scale block that produced that evidence,
        # the margin must clear the whole 900s band (13s of clearance:
        # 900 - 887).
        assert usage_store._failure_backoff_s(1, 3600.0) - 3600.0 >= 900.0

    def test_a_short_accurate_block_is_not_inflated(self):
        # The re-block evidence is entirely hour-scale (40 of 41 blocks
        # opened at exactly 3600, re-measured 2026-08-03), while short blocks
        # were separately measured as accurate — Retry-After 300 meant a
        # 300s block. Inflating those on no
        # evidence is still wrong; the margin now stays off them by applying
        # only ABOVE BACKOFF_CAP_S (strictly — an ask OF exactly that is what
        # the saturated curve already waits) rather than by scaling with the ask.
        assert usage_store._failure_backoff_s(1, 300.0) == 300.0
        assert usage_store._failure_backoff_s(1, 3600.0) - 3600.0 == 900.0
        # The boundary itself, both sides. The > / >= mutation at
        # BACKOFF_CAP_S is caught by two tests: this boundary check (which is
        # why it earns its keep — a direct failure here says exactly what
        # broke) and, independently,
        # TestAdaptiveScheduler::test_consume_first_stale_target_holds_then_switches
        # — an unrelated scheduler test whose failure message says nothing
        # about backoff.
        cap = usage_store.BACKOFF_CAP_S
        assert usage_store._failure_backoff_s(1, cap) == cap
        assert usage_store._failure_backoff_s(1, cap + 1.0) == cap + 1.0 + 900.0

    def test_margin_survives_a_mid_block_observation(self):
        # The margin exists to land past a FIXED deadline, and Retry-After is a
        # countdown to it — so what the server reports depends on WHEN we ask.
        # The budget is account-scoped, so a second machine polling into a block
        # another one opened sees only the remainder: that is the normal case,
        # not an edge (34 of 75 observed 429s were mid-block, re-measured
        # 2026-08-03, round 8, method in the RETRY_AFTER_MARGIN_S comment).
        # A margin
        # computed as a FRACTION of the remainder shrinks toward zero as the
        # deadline nears — the 0.25 fraction this replaces made a 1800s
        # remainder land +450s and a 900s remainder land +225s, both inside
        # the measured +2s..+887s re-block band. An absolute margin does not
        # decay.
        for remaining in (3600.0, 1800.0, 900.0):
            overshoot = usage_store._failure_backoff_s(1, remaining) - remaining
            assert overshoot >= 900.0, (
                f"Retry-After {remaining}s lands {overshoot:.0f}s past the "
                "deadline, inside the measured re-block band"
            )

    def test_a_429_wait_is_the_deadline_plus_the_margin(self):
        """The wait comes from the server's deadline, and nothing trims it.

        An earlier revision passed a `trust_expires_in_s` and cut the ask back
        to the deadline when the 429 trust expired first, reasoning that the
        extra 900s bought blindness and no freshness. Measured, that trim can
        never salvage the trust it is named for — its precondition is
        `trust < ask` and the floor keeps `wait >= ask`, so the row is
        untrusted at release either way. Over 180 reachable reset offsets it
        fired 35 times and salvaged trust 0 times, and at every one of them
        BOTH waits released with the row unknown.

        What it did do is drop the wait onto the deadline, which is where the
        measured evidence says we re-block 10 of 19 times for a fresh hour (as
        measured when this was derived — the re-block fraction has since
        moved to 20 of 35, re-measured 2026-08-03, method corrected round 8;
        this episode model concerns the removed 429 trust-trim, out of the
        live path, and is not re-derived at the new fraction). Episode model
        on the original number, 3600 runs:

            with the trim    blind 1148s   requests 1.21
            without it       blind  550s   requests 1.00

        So the parameter is gone and the margin applies to every hour-scale
        429 wait.
        """
        for ask in (3601.0, 3600.0, 4000.0):
            wait = usage_store._failure_backoff_s(1, ask, rate_limited=True)
            expected = min(
                ask + usage_store.RETRY_AFTER_MARGIN_S,
                usage_store.RETRY_AFTER_FLOOR_CAP_S,
            )
            assert wait == expected, (
                f"ask {ask} -> wait {wait}, expected {expected}"
            )

    def test_each_arm_is_bounded_by_the_ceiling_its_own_trust_uses(self):
        """A non-429 park must never outlast TRUST_MAX_AGE_S, its own ceiling.

        Pins the PARK duration alone, against the constants `_failure_backoff_s`
        itself is built from — not `entries()`'s decision trust, which a failed
        row now caps at `poll_policy.POST_429_MIN_INTERVAL_S` (360s)
        regardless of arm, well inside this park cap. The 429 arm's own park
        cap (`RETRY_AFTER_FLOOR_CAP_S`, 4500s) is pinned by
        `test_the_floor_cap_is_the_measured_block_plus_the_margin` — there is
        no wider 429-only trust ceiling to check it against: every
        arm shares the one.
        """
        for ask in (3601.0, 4500.0, 7200.0, 86_400.0, float("inf")):
            wait = usage_store._failure_backoff_s(1, ask, rate_limited=False)
            assert wait <= usage_store.TRUST_MAX_AGE_S, (
                f"non-429 ask {ask} produced a {wait}s park, past its own "
                f"trust ceiling {usage_store.TRUST_MAX_AGE_S}s — blind for "
                f"{wait - usage_store.TRUST_MAX_AGE_S:.0f}s"
            )

    def test_the_margin_never_lifts_the_floor_cap(self):
        """`RETRY_AFTER_FLOOR_CAP_S` bounds how long a server ask can park us.

        The margin is added INSIDE that cap, so a pathological header cannot
        buy itself an extra 900s on top.
        """
        huge = 86_400.0
        wait = usage_store._failure_backoff_s(1, huge, rate_limited=True)
        assert wait <= usage_store.RETRY_AFTER_FLOOR_CAP_S, (
            f"a {huge:.0f}s ask produced a {wait:.0f}s wait — the trim wrote "
            "the ask straight through the cap that bounds it"
        )

    def test_short_asks_stay_on_our_own_curve(self):
        # Below BACKOFF_CAP_S the margin deliberately does not apply: our own
        # saturated curve already waits longer than the server asked, so adding
        # to the ask would only overtake it — test_own_curve_may_exceed_retry_after
        # and test_huge_failure_count_does_not_overflow both pin that. A block
        # whose REMAINDER has fallen under the cap therefore still retries near
        # its deadline; distinguishing that from a genuine short burst block
        # needs the row's own backoff state, not the ask, and is left to the
        # caller rather than guessed at here.
        assert usage_store._failure_backoff_s(1, 90.0) == 90.0
        assert usage_store._failure_backoff_s(10_000, 90.0) == BACKOFF_CAP_S

    def test_measured_burst_block_honored_exactly(self):
        # The real burst rule (measured 2026-07-06) sends Retry-After: 300 and
        # the block is exactly that long — honored as the floor, with no margin
        # added: 300 is under BACKOFF_CAP_S, where our own curve governs.
        assert usage_store._failure_backoff_s(1, 300.0) == pytest.approx(300.0)

    def test_the_floor_cap_is_the_measured_block_plus_the_margin(self):
        # RETRY_AFTER_FLOOR_CAP_S's own comment justifies it as "the measured
        # block (3600s) plus the margin" ("37 of 39 observed blocks opened at
        # exactly 3600, and 3600 + 900 = this"). Pinned outright: neither
        # test_hour_scale_retry_after_honored (hardcodes 4500.0, not tied to
        # the constant) nor test_retry_after_floor_is_capped (pins only that
        # a huge ask saturates AT the cap, whatever its value) would catch
        # the constant drifting off that arithmetic.
        assert usage_store.RETRY_AFTER_FLOOR_CAP_S == pytest.approx(
            3600.0 + usage_store.RETRY_AFTER_MARGIN_S
        )


class TestIdentityGuard:
    def test_slot_reuse_hides_old_usage(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        rebound = {"1": ("new@x.com", "")}
        assert store.entries(rebound)["1"] == UsageEntry()

    def test_same_email_different_org_is_a_different_account(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        rebound = {"1": ("a@x.com", "org-9")}
        assert store.entries(rebound)["1"] == UsageEntry()

    def test_write_replaces_mismatched_row(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        rebound = {"1": ("new@x.com", "")}
        store.record({"1": FetchRecord(error="timeout")}, rebound)
        entry = store.entries(rebound)["1"]
        assert entry.last_good is None  # old account's data did not survive
        assert entry.consecutive_failures == 1

    def test_untouched_slots_survive_subset_writes(self, store):
        store.record(
            {"1": FetchRecord(usage=USAGE), "2": FetchRecord(usage=USAGE)}, IDENT
        )
        store.record({"1": FetchRecord(error="timeout")}, {"1": IDENT["1"]})
        assert store.entries(IDENT)["2"].last_good == USAGE


class TestClaims:
    def test_claim_marks_in_flight(self, store, clock):
        claims = store.claim(["1"], IDENT)
        entry = store.entries(IDENT)["1"]
        assert set(claims) == {"1"}
        assert entry.claimed(clock.now)
        clock.advance(CLAIM_TTL_S + 1)
        assert not store.entries(IDENT)["1"].claimed(clock.now)

    def test_legacy_last_attempt_claim_is_honored_during_schema_overlap(
        self, store, clock
    ):
        store.claim(["1"], IDENT)
        raw = json.loads(store.path.read_text())
        row = raw["accounts"]["1"]
        row.pop("claimId")
        row.pop("claimUntil")
        store.path.write_text(json.dumps(raw))

        assert store.entries(IDENT)["1"].claimed(clock.now)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        clock.advance(11)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_claim_does_not_touch_measurement(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(100)
        store.claim(["1"], IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.age_s == 100.0

    def test_live_claim_outlasts_urgent_poll_interval(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert set(claims) == {"1"}
        clock.advance(61)
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_record_releases_long_claim_immediately(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert store.entries(IDENT)["1"].claimed(clock.now)
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT, claims) == {"1"}
        assert not store.entries(IDENT)["1"].claimed(clock.now)

    def test_failure_releases_claim(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert store.record({"1": FetchRecord(error="timeout")}, IDENT, claims) == {
            "1"
        }
        entry = store.entries(IDENT)["1"]
        assert not entry.claimed(clock.now)
        assert entry.last_error == "timeout"

    def test_sentinel_releases_claim_without_persisting_state(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        claimed_at = store.entries(IDENT)["1"].last_attempt_at
        clock.advance(1)
        assert store.record(
            {"1": FetchRecord(sentinel="token expired")}, IDENT, claims
        ) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert not entry.claimed(clock.now)
        assert entry.last_attempt_at == claimed_at
        assert entry.sentinel is None
        assert entry.last_good is None

    def test_expired_writer_cannot_clear_or_overwrite_new_lease(self, store, clock):
        first = store.reserve(["1"], IDENT, respect_plans=True)
        clock.advance(CLAIM_TTL_S + 1)
        second = store.reserve(["1"], IDENT, respect_plans=True)
        assert first["1"] != second["1"]

        assert store.record(
            {"1": FetchRecord(error="timeout")}, IDENT, first
        ) == set()
        entry = store.entries(IDENT)["1"]
        assert entry.claimed(clock.now)
        assert entry.last_error is None

        assert store.record(
            {"1": FetchRecord(usage=USAGE)}, IDENT, second
        ) == {"1"}
        assert store.entries(IDENT)["1"].last_good == USAGE

    def test_stale_writer_cannot_replace_a_rebound_identity(self, store, clock):
        stale_claim = store.reserve(["1"], IDENT, respect_plans=True)
        rebound = {"1": ("new@x.com", "org-new")}
        assert set(store.reserve(["1"], rebound, respect_plans=True)) == {"1"}

        assert store.record(
            {"1": FetchRecord(usage=USAGE)}, IDENT, stale_claim
        ) == set()
        entry = store.entries(rebound)["1"]
        assert entry.claimed(clock.now)
        assert entry.last_good is None

    def test_partial_records_can_reuse_their_explicit_claims(self, store):
        claims = store.reserve(["1", "2"], IDENT, respect_plans=True)
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT, claims) == {
            "1"
        }
        assert store.entries(IDENT)["2"].claimed(store.clock())

        assert store.record({"2": FetchRecord(usage=USAGE)}, IDENT, claims) == {
            "2"
        }
        entries = store.entries(IDENT)
        assert entries["1"].last_good == USAGE
        assert entries["2"].last_good == USAGE

    def test_mixed_record_accepts_only_the_current_claim(self, store, clock):
        first = store.reserve(["1", "2"], IDENT, respect_plans=True)
        clock.advance(CLAIM_TTL_S + 1)
        second = store.reserve(["1"], IDENT, respect_plans=True)
        assert first["1"] != second["1"]

        outcomes = {
            "1": FetchRecord(error="timeout"),
            "2": FetchRecord(usage=USAGE),
        }
        assert store.record(outcomes, IDENT, first) == {"2"}
        entries = store.entries(IDENT)
        assert entries["1"].last_error is None
        assert entries["1"].claimed(clock.now)
        assert entries["2"].last_good == USAGE

    def test_unfenced_record_cannot_overwrite_a_live_claim(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert store.record({"1": FetchRecord(error="timeout")}, IDENT) == set()
        entry = store.entries(IDENT)["1"]
        assert entry.claimed(clock.now)
        assert entry.last_error is None
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT, claims) == {
            "1"
        }

    def test_unfenced_record_accepts_after_a_claim_expires(self, store, clock):
        store.reserve(["1"], IDENT, respect_plans=True)
        clock.advance(CLAIM_TTL_S + 1)
        assert store.record({"1": FetchRecord(usage=USAGE)}, IDENT) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert not entry.claimed(clock.now)

    def test_credential_refresh_revokes_an_old_fetch_claim(self, store, clock):
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        store.clear_dead_token(["1"], IDENT)
        assert store.record(
            {"1": FetchRecord(error="invalid_grant")}, IDENT, claims
        ) == set()
        entry = store.entries(IDENT)["1"]
        assert not entry.claimed(clock.now)
        assert not entry.token_dead()
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_success_commits_its_new_plan_without_a_duplicate_window(
        self, store, clock
    ):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 60.0, 60.0)}, IDENT)
        clock.advance(61)
        claims = store.reserve(["1"], IDENT, respect_plans=False)
        assert set(claims) == {"1"}

        next_poll = clock.now + 300.0
        store.record(
            {"1": FetchRecord(usage=USAGE)},
            IDENT,
            claims,
            {"1": (next_poll, 300.0)},
        )
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at == next_poll
        assert entry.poll_interval_s == 300.0
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}


class TestSentinels:
    def test_sentinel_record_is_a_store_noop(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(sentinel="token expired")}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.sentinel is None  # never persisted
        assert entry.last_good == USAGE

    def test_refused_credential_stamp_rides_a_sentinel(self, store):
        """The one thing a sentinel persists: which access token a live
        session's fetch was refused with. Kept across plain sentinels,
        cleared by a success."""
        store.record(
            {"1": FetchRecord(sentinel="token expired", rejected_fp="sha256-at:abc")},
            IDENT,
        )
        assert store.entries(IDENT)["1"].rejected_fingerprint == "sha256-at:abc"
        store.record({"1": FetchRecord(sentinel="token expired")}, IDENT)
        assert store.entries(IDENT)["1"].rejected_fingerprint == "sha256-at:abc"
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert store.entries(IDENT)["1"].rejected_fingerprint is None

    def test_overlay_wins_decisions_but_not_display(self, store):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = with_sentinel(store.entries(IDENT)["1"], "token expired")
        assert entry.decision_value() == "token expired"
        assert entry.last_good == USAGE  # display can still show last-seen

    def test_with_sentinel_none_is_identity(self):
        entry = UsageEntry(last_good=USAGE)
        assert with_sentinel(entry, None) is entry


class TestFreshness:
    def test_fresh_within_serve_ttl(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.fresh(clock.now)
        assert entry.fresh(clock.now + SERVE_TTL_S)
        assert not entry.fresh(clock.now + SERVE_TTL_S + 1)


class TestPollPlan:
    def test_set_and_read_poll_plan(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 120.0, 120.0)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at == clock.now + 120.0
        assert entry.poll_interval_s == 120.0
        assert entry.last_good == USAGE  # untouched

    def test_poll_plan_clear(self, store, clock):
        store.set_poll_plan({"1": (clock.now + 120.0, 120.0)}, IDENT)
        store.set_poll_plan({"1": (None, None)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at is None
        assert entry.poll_interval_s is None


class TestDueCandidate:
    """The auto engine's one-alternate-per-tick candidate pick."""

    NOW = 1_000_000.0

    def test_missing_entry_is_most_due(self):
        entries = {"3": UsageEntry(fetched_at=self.NOW - 60, age_s=60.0)}
        assert due_candidate(["2", "3"], entries, self.NOW) == "2"

    def test_never_fetched_beats_fetched(self):
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 999, age_s=999.0),
            "3": UsageEntry(),  # row exists but never fetched
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_stalest_fetched_wins(self):
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 60, age_s=60.0),
            "3": UsageEntry(fetched_at=self.NOW - 300, age_s=300.0),
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"
        assert due_candidates(["2", "3"], entries, self.NOW) == ["3", "2"]

    def test_sentinel_accounts_skipped(self):
        entries = {"2": UsageEntry(sentinel="api-key")}
        assert due_candidate(["2"], entries, self.NOW) is None

    def test_backoff_skipped_until_it_expires(self):
        entries = {"2": UsageEntry(backoff_until=self.NOW + 10)}
        assert due_candidate(["2"], entries, self.NOW) is None
        assert due_candidate(["2"], entries, self.NOW + 11) == "2"

    def test_future_next_poll_at_skipped(self):
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 300, next_poll_at=self.NOW + 60),
            "3": UsageEntry(fetched_at=self.NOW - 60),
        }
        # "2" is stalest but not yet due per auto's learned plan → "3" wins.
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"
        assert due_candidates(["2", "3"], entries, self.NOW) == ["3"]

    def test_reset_parked_exhausted_plan_is_due_for_repair(self):
        exhausted = {"seven_day": {"pct": 100.0}}
        entries = {
            "2": UsageEntry(
                last_good=exhausted,
                fetched_at=self.NOW - 400,
                age_s=400.0,
                next_poll_at=self.NOW + 86_400,
                poll_interval_s=300.0,
            )
        }
        assert due_candidate(["2"], entries, self.NOW) == "2"

    def test_bounded_exhausted_plan_is_not_due_early(self):
        exhausted = {"seven_day": {"pct": 100.0}}
        entries = {
            "2": UsageEntry(
                last_good=exhausted,
                fetched_at=self.NOW - 400,
                age_s=400.0,
                next_poll_at=self.NOW + 600,
                poll_interval_s=600.0,
            )
        }
        assert due_candidate(["2"], entries, self.NOW) is None

    def test_parked_plan_is_repaired_after_scoped_model_is_deselected(self):
        entries = {
            "2": UsageEntry(
                last_good={
                    "five_hour": {"pct": 10.0},
                    "seven_day": {"pct": 10.0},
                    "scoped": [{"name": "Fable", "pct": 100.0}],
                },
                fetched_at=self.NOW - 400,
                age_s=400.0,
                next_poll_at=self.NOW + 86_400,
                poll_interval_s=300.0,
            )
        }
        # due_candidate has no current scoped-model selection: repair keys on
        # the impossible deadline shape rather than stale policy semantics.
        assert due_candidate(["2"], entries, self.NOW) == "2"

    def test_attempted_but_unmeasured_slot_yields_to_an_older_due_row(self):
        """A fetch-path sentinel (a live session's expired or refused
        credential) records no measurement, plan or backoff. Keyed on
        fetchedAt alone it stayed the stalest due row every tick and the
        other alternates were never polled; the pick keys on the attempt
        stamp reserve() writes, so a no-op pick rotates to the back."""
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 400, last_attempt_at=self.NOW - 400),
            "3": UsageEntry(last_attempt_at=self.NOW - 60),  # picked last tick, no data
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "2"
        # ...and comes back around once nothing was touched more recently,
        # so a rotated credential is noticed on the next idle tick.
        entries["2"] = UsageEntry(fetched_at=self.NOW - 30, last_attempt_at=self.NOW - 30)
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_adopted_reading_counts_as_a_touch(self):
        """``UsageStore.adopt`` moves fetchedAt without an attempt: the later
        of the two stamps is the touch, so a freshly adopted row is not the
        least recent."""
        entries = {
            "2": UsageEntry(fetched_at=self.NOW - 30, last_attempt_at=self.NOW - 900),
            "3": UsageEntry(fetched_at=self.NOW - 600, last_attempt_at=self.NOW - 600),
        }
        assert due_candidate(["2", "3"], entries, self.NOW) == "3"

    def test_none_when_no_candidates(self):
        assert due_candidate([], {}, self.NOW) is None


class TestDeadTokenQuarantine:
    """invalid_grant strikes → token_dead → quarantined from fetching."""

    def test_invalid_grant_advances_strikes(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        assert store.entries(IDENT)["1"].auth_dead_strikes == 1
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        assert store.entries(IDENT)["1"].auth_dead_strikes == 2

    def test_transient_error_does_not_advance_or_reset(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="http-429")}, IDENT)  # transient
        # 429 must neither bump nor clear the dead-token tally.
        assert store.entries(IDENT)["1"].auth_dead_strikes == 1

    def test_success_resets_strikes(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert store.entries(IDENT)["1"].auth_dead_strikes == 0

    def test_token_dead_at_threshold(self, store):
        assert not store.entries(IDENT)["1"].token_dead()  # no strikes yet
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        # A single server-confirmed invalid_grant is definitive.
        assert store.entries(IDENT)["1"].token_dead()

    def test_transient_error_alone_never_marks_dead(self, store):
        for _ in range(5):
            store.record({"1": FetchRecord(error="http-429")}, IDENT)
        assert not store.entries(IDENT)["1"].token_dead()

    def test_due_candidate_skips_dead_token(self, store, clock):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(10_000)  # past any backoff
        entries = store.entries(IDENT)
        assert entries["1"].token_dead()
        # A dead token is never nominated as the alternate to poll.
        assert due_candidate(["1"], entries, clock.now) is None

    def test_clear_dead_token_lifts_quarantine(self, store):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        assert store.entries(IDENT)["1"].token_dead()
        store.clear_dead_token(["1"], IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.auth_dead_strikes == 0
        assert not entry.token_dead()
        assert entry.last_error is None
        assert entry.backoff_until is None

    OUTCOME = {"1": FetchRecord(error="http-429", retry_after_s=900.0)}

    def _struck_and_leased(self, store, clock) -> dict[str, str]:
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S)
        return store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"})

    def test_a_lease_holders_clear_keeps_its_lease(self, store, clock):
        claims = self._struck_and_leased(store, clock)
        assert store.clear_dead_token(["1"], IDENT, claims=claims) == {"1"}
        assert not store.entries(IDENT)["1"].token_dead()
        # Its outcome lands, and the backoff is the row's own.
        assert store.record(self.OUTCOME, IDENT, claims) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.last_error == "http-429"
        assert entry.consecutive_failures == 1
        assert entry.backoff_until >= clock.now + 900

    def test_a_collector_without_the_lease_leaves_a_leased_row_alone(
        self, store, clock
    ):
        claims = self._struck_and_leased(store, clock)
        assert store.clear_dead_token(["1"], IDENT, claims={}) == set()
        assert store.clear_dead_token(["1"], IDENT, claims={"1": "not-mine"}) == set()
        assert store.entries(IDENT)["1"].token_dead()
        assert store.record(self.OUTCOME, IDENT, claims) == {"1"}
        # The lease ended with that record: now the stale strike may go.
        assert store.clear_dead_token(["1"], IDENT, claims={}) == {"1"}
        assert not store.entries(IDENT)["1"].token_dead()

    def test_a_collector_arriving_after_the_strike_is_gone_clears_nothing(
        self, store, clock
    ):
        claims = self._struck_and_leased(store, clock)
        store.clear_dead_token(["1"], IDENT, claims=claims)
        store.record(self.OUTCOME, IDENT, claims)
        deadline = store.entries(IDENT)["1"].backoff_until
        # A collector that saw the strike before all of that takes the lock
        # only now: the lease has ended, and the 429's deadline is on the row.
        assert store.clear_dead_token(["1"], IDENT, claims={}) == set()
        entry = store.entries(IDENT)["1"]
        assert entry.last_error == "http-429"
        assert entry.backoff_until == deadline

    def test_a_lease_nobody_finished_stops_holding_the_row_when_it_expires(
        self, store, clock
    ):
        self._struck_and_leased(store, clock)
        clock.advance(CLAIM_TTL_S + 1)
        assert store.clear_dead_token(["1"], IDENT, claims={}) == {"1"}

    def test_a_clear_without_claims_takes_the_lease_with_it(self, store, clock):
        claims = self._struck_and_leased(store, clock)
        assert store.clear_dead_token(["1"], IDENT) == {"1"}
        assert store.record(self.OUTCOME, IDENT, claims) == set()

    def test_a_quarantine_says_who_it_quarantined_and_why(self, store, caplog):
        """A permanent verdict that leaves no trace cannot be diagnosed.

        One `invalid_grant` is enough to quarantine a slot (the threshold is
        1), the account then reads "re-login needed" until a human logs in
        again, and nothing anywhere records that it happened. Measured in a
        live incident: four accounts across two machines were quarantined and
        the log held not one line about any of them, so the cause took hours
        to find and could only be reconstructed from the store's own row.

        The strike is the ONE place that knows the slot, the identity and the
        verdict at the moment it binds.
        """
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        said = " ".join(r.getMessage() for r in caplog.records)
        assert "1" in said and "a@x.com" in said, (
            f"the quarantine names neither the slot nor the account: {said!r}"
        )
        assert "invalid_grant" in said, (
            f"the quarantine does not say what the server answered: {said!r}"
        )

    def test_a_transient_failure_stays_quiet(self, store, caplog):
        """The control: a 429 must not produce the quarantine line.

        Without this the assertion above is satisfied by logging on every
        failure, which buries the one verdict that needs a human.
        """
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            store.record({"1": FetchRecord(error="http-429")}, IDENT)
        said = " ".join(r.getMessage() for r in caplog.records)
        assert "re-login" not in said and "quarantin" not in said, (
            f"a transient failure produced the quarantine line: {said!r}"
        )

    def test_a_credential_with_no_refresh_token_demands_a_re_login(
        self, store, caplog
    ):
        """A BOUND strike that no rotation can lift, so the binding is not the
        question -- rotatability is. ``no_refresh_token`` strikes too
        (PERMANENT_AUTH_ERRORS), and ``credential_fingerprint`` falls back to a
        full-CONTENT hash for a blob with no refresh token, which is truthy.
        Nothing rotates those bytes: only an explicit write replaces them.
        """
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            store.record({"1": FetchRecord(error="no_refresh_token",
                                           struck_fp="sha256-full:deadbeef")},
                         IDENT)
        said = " ".join(r.getMessage() for r in caplog.records)
        assert "only a re-login" in said, (
            f"a content-hash strike was told a rotation may lift it: {said!r}"
        )
        assert "rotation clears it" not in said, (
            f"a credential with no refresh token was promised a rotation: {said!r}"
        )
        # ARG SLOTS, not prose. Hardcoding `rec.error` renders a wrong cause
        # forever and the sentence still reads fine; only the slot catches it.
        slot, ident, err, remedy = caplog.records[-1].args[:4]
        assert (slot, ident, err) == ("1", "a@x.com", "no_refresh_token"), (
            f"the quarantine reported the wrong slot/identity/cause: "
            f"{(slot, ident, err)!r}"
        )


class TestReserve:
    """Atomic fetch reservation: eligibility re-checked under the lock."""

    def _stale(self, store, clock, num="1"):
        store.record({num: FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(SERVE_TTL_S + CLAIM_TTL_S + 1)

    def test_reserve_wins_and_stamps(self, store):
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        # The stamp is the claim: an immediate second reservation loses —
        # this is the double-fetch race the old read-then-claim flow allowed.
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_fresh_entry_not_won(self, store, clock):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(CLAIM_TTL_S + 1)  # claim expired, entry still fresh
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}

    def test_respect_plans_waits_for_next_poll(self, store, clock):
        self._stale(store, clock)
        store.set_poll_plan({"1": (clock.now + 300.0, 300.0)}, IDENT)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        clock.advance(301)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_overslept_repair_rechecks_current_plan_under_lock(self, store, clock):
        self._stale(store, clock)
        store.set_poll_plan({"1": (clock.now + 86_400.0, 300.0)}, IDENT)
        claims = store.reserve(
            ["1"], IDENT, respect_plans=True, repair_overslept=True
        )
        assert set(claims) == {"1"}

        # A concurrent winner can replace the obsolete plan before this
        # collector reserves again. The locked predicate sees that valid plan
        # and does not let repair mode bypass it.
        assert store.record(
            {"1": FetchRecord(usage=USAGE)},
            IDENT,
            claims,
            {"1": (clock.now + 300.0, 300.0)},
        ) == {"1"}
        clock.advance(SERVE_TTL_S + 1)
        store.set_poll_plan({"1": (clock.now + 300.0, 300.0)}, IDENT)
        assert store.reserve(
            ["1"], IDENT, respect_plans=False, repair_overslept=True
        ) == {}

    def test_scheduler_beats_the_ttl_when_due(self, store, clock):
        # Urgent cadence: a due plan wins even inside the serve TTL for the
        # scheduler; on-demand callers still respect freshness.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 60.0, 60.0)}, IDENT)
        clock.advance(61)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert set(store.reserve(["1"], IDENT, respect_plans=False)) == {"1"}

    def test_scheduler_may_fetch_a_not_due_stale_entry(self, store, clock):
        # Escalation semantics: an explicit set bypasses a future nextPollAt
        # when the entry has gone stale.
        self._stale(store, clock)
        store.set_poll_plan({"1": (clock.now + 600.0, 600.0)}, IDENT)
        assert set(store.reserve(["1"], IDENT, respect_plans=False)) == {"1"}

    def test_backoff_blocks_both_modes(self, store, clock):
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        clock.advance(BACKOFF_BASE_S - 1)  # completed claim gone, backoff still on
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_dead_token_never_won(self, store, clock):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(TRUST_MAX_AGE_S)  # backoff long gone; quarantine stays
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_struck_ok_lifts_the_dead_token_gate_for_the_named_slot_only(
        self, store, clock
    ):
        store.record(
            {
                "1": FetchRecord(error="invalid_grant"),
                "2": FetchRecord(error="invalid_grant"),
            },
            IDENT,
        )
        clock.advance(TRUST_MAX_AGE_S)
        won = store.reserve(["1", "2"], IDENT, respect_plans=True, struck_ok={"1"})
        assert set(won) == {"1"}
        # Winning the claim clears nothing: the outcome decides the strike.
        assert store.entries(IDENT)["1"].token_dead()

    def test_struck_ok_still_waits_out_backoff_and_a_live_claim(self, store, clock):
        store.record({"1": FetchRecord(error="invalid_grant")}, IDENT)
        clock.advance(BACKOFF_BASE_S - 1)
        assert store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"}) == {}
        clock.advance(2)
        assert set(
            store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"})
        ) == {"1"}
        # A second collector meets the first one's lease.
        assert store.reserve(["1"], IDENT, respect_plans=False, struck_ok={"1"}) == {}

    def test_unknown_row_and_identity_mismatch_win(self, store, clock):
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        # Slot reused by a different account: the old row is invisible and
        # replaced, so the new identity is fetch-eligible immediately.
        store.record({"2": FetchRecord(usage=USAGE)}, IDENT)
        other = {"2": ("new@x.com", "org-9")}
        assert set(store.reserve(["2"], other, respect_plans=True)) == {"2"}


class TestLast429Marker:
    def test_last_429_survives_recovery(self, store, clock):
        # The planner needs "was there a 429 recently?" even after a
        # successful fetch cleared the failure fields.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        t429 = clock.now
        clock.advance(400)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert entry.consecutive_failures == 0
        assert entry.last_429_at == pytest.approx(t429)

    def test_non_429_failures_leave_the_marker_alone(self, store, clock):
        store.record({"1": FetchRecord(error="timeout")}, IDENT)
        assert store.entries(IDENT)["1"].last_429_at is None


class TestRecent429AcrossHonoredBlock:
    """The AIMD floor/growth keys on "did this token 429 recently?". A 429 with
    an hour-scale Retry-After is honored as one backoff spanning the whole
    block, so there is exactly one stamp and no attempts until it lifts. The
    "recent" test must still be True at the first post-block success — otherwise
    the very cap raise that stops mid-window re-probing also silently disables
    the AIMD growth and the POST_429 floor, and N machines never converge.
    """

    def _recent_429(self, entry: UsageEntry, now: float) -> bool:
        # Mirror the scheduler's gate (switcher._persist_poll_plans). Extracted
        # onto the entry so it can be exercised through the store, which is the
        # only place the last429At/backoff timing interaction is real.
        return entry.recent_429(now)

    def test_recent_429_true_at_first_success_after_hour_block(
        self, store, clock
    ):
        # 429 with a full-hour Retry-After: honored as a single 3600s backoff.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        # The next attempt can only run once the backoff lifts — advance to the
        # earliest eligible moment, exactly what the engine does.
        clock.advance(before.backoff_until - clock.now)
        # First post-block success is being processed: the pre-fetch snapshot
        # must still count as "recently 429'd" so the plan keeps the floor.
        assert self._recent_429(before, clock.now) is True

    def test_recent_429_false_once_window_truly_elapsed(self, store, clock):
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        # Well past both the backoff and the recency window that follows it.
        # Derived from the honored backoff rather than hardcoded: the window is
        # anchored on when the backoff LIFTS, so it moves with the margin.
        clock.advance(
            (before.backoff_until - clock.now) + usage_store.RECENT_429_WINDOW_S + 1
        )
        assert self._recent_429(before, clock.now) is False

    def test_short_retry_after_recency_still_expires_normally(self, store, clock):
        # A short (Retry-After: 0) block anchors on its (short) 429 backoff and
        # so recency still elapses within a bounded window of the block — the
        # hour-scale anchoring must not leave a short block "recent" forever.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        clock.advance(before.backoff_until - clock.now)  # EDGE_BACKOFF_S later
        assert self._recent_429(before, clock.now) is True  # just lifted
        clock.advance(usage_store.RECENT_429_WINDOW_S)  # a full window on
        assert self._recent_429(before, clock.now) is False

    def test_unrelated_timeout_does_not_re_arm_recency(self, store, clock):
        # Regression: the backoff anchor must fire only while the LIVE backoff is
        # a 429 backoff. A token that 429'd long ago (window fully elapsed) then
        # hits an unrelated timeout gets a fresh backoffUntil but keeps its old
        # last429At; recency must stay False (the timeout is not a 429), or the
        # post-429 floor/urgent-suppression would spuriously re-engage.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        clock.advance(400)
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)  # recover
        clock.advance(usage_store.RECENT_429_WINDOW_S + 5000)  # 429 long gone
        assert self._recent_429(store.entries(IDENT)["1"], clock.now) is False
        store.record({"1": FetchRecord(error="timeout")}, IDENT)  # unrelated
        before = store.entries(IDENT)["1"]
        assert before.last_error == "timeout"
        assert before.last_429_at is not None  # stamp survives, but…
        clock.advance(before.backoff_until - clock.now)  # at the timeout's expiry
        assert self._recent_429(before, clock.now) is False  # …not re-armed


class TestHourScale429FloorEngagesThroughStore:
    """End-to-end through the store: a 429 with an hour-scale Retry-After, then
    the first post-block success, must still yield a post-429-floored plan. This
    is the integration the unit tests (which pass recent_429 directly) can't
    catch — it exercises the last429At/backoff-timing/recent_429 chain the
    scheduler actually runs (switcher._persist_poll_plans).
    """

    def _plan_after_first_success(self, store, clock, legacy_recency: bool):
        from claude_swap import poll_policy

        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        clock.advance(before.backoff_until - clock.now)  # earliest eligible
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        after = store.entries(IDENT)["1"]
        if legacy_recency:
            recent = (
                before.last_429_at is not None
                and (clock.now - before.last_429_at)
                < poll_policy.RECENT_429_WINDOW_S
            )
        else:
            recent = before.recent_429(clock.now)
        nxt, interval = poll_policy.plan_after_fetch(
            prev_interval_s=before.poll_interval_s,
            prev_usage=before.last_good,
            new_usage=after.last_good,
            is_active=False,
            threshold=90.0,
            models=(),
            recent_429=recent,
            now=clock.now,
            rng=lambda: 0.5,
        )
        return recent, interval

    def test_floor_engages_at_first_post_block_success(self, store, clock):
        from claude_swap import poll_policy

        recent, interval = self._plan_after_first_success(
            store, clock, legacy_recency=False
        )
        assert recent is True
        assert interval >= poll_policy.POST_429_MIN_INTERVAL_S

    def test_legacy_recency_would_drop_the_floor(self, store, clock):
        # Documents the regression the fix closes: with the old inline recency
        # (measured from the 429 stamp), the first post-block success sees
        # recent_429=False and the POST_429 floor never engages.
        from claude_swap import poll_policy

        recent, interval = self._plan_after_first_success(
            store, clock, legacy_recency=True
        )
        assert recent is False
        assert interval < poll_policy.POST_429_MIN_INTERVAL_S

    def test_repeated_429_episodes_converge_to_the_wide_ceiling(
        self, store, clock
    ):
        # The real convergence dynamic, driven end-to-end through the store:
        # each 429 episode (429 → honored backoff → first post-block success)
        # contributes one AIMD growth step, and successive episodes push the
        # persisted interval up to POST_429_MAX_INTERVAL_S. This is what lets N
        # machines sharing a token back off far enough to fit the budget — and
        # it only works because recent_429 is True at each episode's first
        # success (the fix). Uses short (60s) blocks so the episodes are quick;
        # the growth is independent of the block length.
        from claude_swap import poll_policy

        intervals = []
        for _ in range(6):
            store.record(
                {"1": FetchRecord(error="http-429", retry_after_s=60.0)}, IDENT
            )
            before = store.entries(IDENT)["1"]
            clock.advance(before.backoff_until - clock.now)
            store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
            after = store.entries(IDENT)["1"]
            nxt, interval = poll_policy.plan_after_fetch(
                prev_interval_s=before.poll_interval_s,
                prev_usage=before.last_good,
                new_usage=after.last_good,
                is_active=False,
                threshold=90.0,
                models=(),
                recent_429=before.recent_429(clock.now),
                now=clock.now,
                rng=lambda: 0.5,
            )
            store.set_poll_plan({"1": (nxt, interval)}, IDENT)
            intervals.append(interval)
            clock.advance(10)  # brief gap before the next episode

        assert intervals == sorted(intervals)  # monotonic growth
        assert intervals[-1] == poll_policy.POST_429_MAX_INTERVAL_S  # converged
        # and it climbed strictly while below the ceiling (real AIMD, not a jump)
        assert intervals[0] < intervals[2] < poll_policy.POST_429_MAX_INTERVAL_S


class TestClaimTrustBridge:
    def test_in_flight_claim_keeps_decision_trust(self, store, clock):
        # Reservation loser scenario: the entry is poll-due and past
        # STALE_OK_S, another process just won reserve() and is fetching.
        # The loser must keep trusting last-good for the claim window instead
        # of reading unknown (and e.g. counting an unhealthy tick).
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 400.0, 400.0)}, IDENT)
        clock.advance(401)  # poll-due, age > STALE_OK_S
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.trust_extended
        assert entry.decision_value() == USAGE
        clock.advance(CLAIM_TTL_S)  # claim expired, no result recorded
        assert store.entries(IDENT)["1"].decision_value() is None


class TestFingerprintBoundStrikes:
    """M3: a dead-token strike binds to the refresh-token fingerprint of the
    POSTed bytes. token_dead() holds only while the stored credential still
    fingerprints to the struck generation — any credential-writing path
    (add, import, switch persist, gate CAS) heals the strike automatically."""

    def _store(self, tmp_path):
        from claude_swap.usage_store import UsageStore
        return UsageStore(tmp_path / "usage.json")

    def _record_invalid_grant(self, store, num="1", fp="fp-dead"):
        from claude_swap.usage_store import FetchRecord
        identities = {num: ("a@example.com", "")}
        claims = store.reserve([num], identities, respect_plans=False)
        store.record(
            {num: FetchRecord(error="invalid_grant", struck_fp=fp)},
            identities, claims,
        )

    def test_strike_stamps_fingerprint(self, tmp_path):
        store = self._store(tmp_path)
        self._record_invalid_grant(store, fp="fp-A")
        entry = store.entries({"1": ("a@example.com", "")}, [])["1"]
        assert entry.auth_dead_strikes == 1
        assert entry.token_dead(stored_fp="fp-A") is True

    def test_strike_unbinds_on_fingerprint_mismatch(self, tmp_path):
        """The stored credential was replaced (new lineage) — the old strike
        no longer condemns the slot."""
        store = self._store(tmp_path)
        self._record_invalid_grant(store, fp="fp-A")
        entry = store.entries({"1": ("a@example.com", "")}, [])["1"]
        assert entry.token_dead(stored_fp="fp-B") is False

    def test_strike_without_fp_binds_unconditionally(self, tmp_path):
        """Legacy rows (no struck fingerprint recorded) keep today's
        behavior: dead until strikes reset."""
        store = self._store(tmp_path)
        self._record_invalid_grant(store, fp=None)
        entry = store.entries({"1": ("a@example.com", "")}, [])["1"]
        assert entry.token_dead(stored_fp="fp-anything") is True


class TestStruckFingerprintHygiene:
    """A new strike must never inherit a stale struckFingerprint from an
    earlier, already-healed strike: a legacy writer (struck_fp=None) binds
    unconditionally, and clearing a quarantine drops the fingerprint too."""

    def test_legacy_strike_overwrites_stale_fingerprint(self, store):
        ident = {"1": ("a@b.c", "")}
        store.record(
            {"1": FetchRecord(error="invalid_grant", struck_fp="sha256:old")},
            ident,
        )
        store.clear_dead_token(["1"], ident)
        # legacy writer strikes without a fingerprint
        store.record({"1": FetchRecord(error="invalid_grant")}, ident)
        entry = store.entries(ident)["1"]
        assert entry.struck_fingerprint is None
        # unconditional binding: differs-from-old-fp must NOT heal it
        assert entry.token_dead(stored_fp="sha256:new")

    def test_a_legacy_restrike_overwrites_a_live_stale_fingerprint(self, store):
        """The same promise, with nothing else nulling the field first.

        `test_legacy_strike_overwrites_stale_fingerprint` calls
        `clear_dead_token` between the two strikes, which already sets
        `struckFingerprint` to None — so a conditional write and an
        unconditional one agree, and the guard mutates green.

        Here the row keeps its old fingerprint right up to the legacy strike.
        A conditional write leaves "sha256:old" in place, and the strike then
        binds to a generation the legacy writer never POSTed: a credential
        matching "sha256:old" would be condemned on someone else's evidence,
        and the one actually struck would read as healed.
        """
        ident = {"1": ("a@b.c", "")}
        store.record(
            {"1": FetchRecord(error="invalid_grant", struck_fp="sha256:old")},
            ident,
        )
        assert store.entries(ident)["1"].struck_fingerprint == "sha256:old"
        # A legacy writer strikes with no fingerprint, on a LIVE row.
        store.record({"1": FetchRecord(error="invalid_grant")}, ident)
        entry = store.entries(ident)["1"]
        assert entry.struck_fingerprint is None, (
            "a legacy strike must bind unconditionally, not inherit the "
            "fingerprint of an earlier, differently-bound strike"
        )
        assert entry.token_dead(stored_fp="sha256:new")

    def test_clear_dead_token_drops_fingerprint(self, store):
        ident = {"1": ("a@b.c", "")}
        store.record(
            {"1": FetchRecord(error="invalid_grant", struck_fp="sha256:old")},
            ident,
        )
        store.clear_dead_token(["1"], ident)
        assert store.entries(ident)["1"].struck_fingerprint is None


class TestAdopt:
    """Readings another machine took for the same account (``import-usage``)."""

    def test_an_adopted_reading_keeps_a_first_strikes_doubt(self, store, clock):
        refused = FetchRecord(error="invalid_grant", struck_fp="sha256:a")
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(10)
        store.record({"1": refused}, IDENT)
        clock.advance(BACKOFF_CAP_S + 1)
        assert store.adopt({"1": (USAGE, 1.0)}, IDENT) == {"1"}
        assert not store.entries(IDENT)["1"].token_dead()
        clock.advance(SERVE_TTL_S)  # the adopted reading is stale again
        claims = store.reserve(["1"], IDENT, respect_plans=False)
        assert claims
        # The second strike condemns.
        store.record({"1": refused}, IDENT, claims)
        assert store.entries(IDENT)["1"].token_dead()

    def test_reading_is_backdated_by_its_age(self, store, clock):
        assert store.adopt({"1": (USAGE, 40.0)}, IDENT) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.last_good == USAGE
        assert entry.fetched_at == clock.now - 40.0
        assert entry.age_s == 40.0

    def test_never_downgrades_a_newer_local_reading(self, store, clock):
        local = {"five_hour": {"pct": 60.0}}
        store.record({"1": FetchRecord(usage=local)}, IDENT)
        clock.advance(10)
        # Measured 30s ago elsewhere: older than this machine's own fetch.
        assert store.adopt({"1": (USAGE, 30.0)}, IDENT) == set()
        assert store.entries(IDENT)["1"].last_good == local

    def test_fetch_state_is_left_alone(self, store, clock):
        # Failures, backoff and the 429 marker describe this machine's own
        # requests; a reading from elsewhere is no evidence about them.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        before = store.entries(IDENT)["1"]
        store.adopt({"1": (USAGE, 0.0)}, IDENT)
        after = store.entries(IDENT)["1"]
        assert after.last_good == USAGE
        assert after.consecutive_failures == before.consecutive_failures == 1
        assert after.last_error == "http-429"
        assert after.backoff_until == before.backoff_until
        assert after.last_429_at == before.last_429_at

    def test_hold_keeps_every_mode_off_until_it_lapses(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=600.0)
        clock.advance(SERVE_TTL_S + 1)  # stale: every mode would fetch now
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        assert store.reserve(
            ["1"], IDENT, respect_plans=False, repair_overslept=True
        ) == {}
        clock.advance(600.0)  # nobody renewed it
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_held_reading_stays_decision_trusted(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        clock.advance(STALE_OK_S + 1)
        entry = store.entries(IDENT)["1"]
        assert entry.held(clock.now)
        assert entry.decision_value() == USAGE
        clock.advance(900.0)
        assert store.entries(IDENT)["1"].decision_value() is None

    def test_hold_never_outlives_the_trust_ceiling(self, store, clock):
        # A reading already 3000s old may be trusted for 600s more, so a 3600s
        # hold is cut to that: a slot never sits unfetched on data too old to
        # act on.
        store.adopt({"1": (USAGE, 3000.0)}, IDENT, hold_s=3600.0)
        entry = store.entries(IDENT)["1"]
        assert entry.held_until == pytest.approx(entry.fetched_at + TRUST_MAX_AGE_S)
        clock.advance(TRUST_MAX_AGE_S - 3000.0)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_latest_hold_wins(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=60.0)
        assert store.entries(IDENT)["1"].held_until == clock.now + 60.0

    @staticmethod
    def _rejected_reading(
        clock, deadline_in: float, retry_after_s: float | None = 3600.0
    ) -> dict:
        """A setup-token header-probe reading refused for quota (see
        ``oauth.request_usage_via_probe``), its ``resets_at`` stamp
        ``deadline_in`` seconds from this clock's now. With a Retry-After
        that stamp is the server's deadline; without one it is the quota
        reset copied from the unified headers."""
        from datetime import datetime, timezone

        resets_at = datetime.fromtimestamp(
            clock.now + deadline_in, tz=timezone.utc
        ).isoformat()
        return {
            **USAGE,
            "rejected": {"retry_after_s": retry_after_s, "resets_at": resets_at},
            "source": oauth.USAGE_SOURCE_HEADERS,
        }

    def test_rejection_deadline_carries_over_as_backoff(self, store, clock):
        """A refused probe's deadline binds every machine: an adopted
        reading's absolute ``resets_at`` becomes this store's backoff, so no
        collector probes before it ends. The Retry-After (3600s) was
        relative to the other machine's fetch, so it is not re-added."""
        reading = self._rejected_reading(clock, 1800.0)
        assert store.adopt({"1": (reading, 1800.0)}, IDENT) == {"1"}
        entry = store.entries(IDENT)["1"]
        assert entry.backoff_until == pytest.approx(clock.now + 1800.0)
        assert entry.last_error is None and entry.consecutive_failures == 0
        clock.advance(SERVE_TTL_S + 1)  # stale: every mode would fetch now
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        clock.advance(1800.0)
        assert set(store.reserve(["1"], IDENT, respect_plans=False)) == {"1"}

    def test_rejection_without_retry_after_installs_no_backoff(self, store, clock):
        """No Retry-After means ``resets_at`` is the quota reset, not a
        deadline: like the local path (``record``), adoption leaves the row
        on bounded polling so an early quota grant is still observed."""
        reading = self._rejected_reading(clock, 1800.0, retry_after_s=None)
        assert store.adopt({"1": (reading, 0.0)}, IDENT) == {"1"}
        assert store.entries(IDENT)["1"].backoff_until is None
        # The same reading recorded locally installs none either.
        store.record({"2": FetchRecord(usage=reading)}, IDENT)
        assert store.entries(IDENT)["2"].backoff_until is None

    def test_past_or_unadopted_rejection_leaves_backoff_alone(self, store, clock):
        # A deadline already behind us is no reason to wait.
        store.adopt({"1": (self._rejected_reading(clock, -10.0), 0.0)}, IDENT)
        assert store.entries(IDENT)["1"].backoff_until is None
        # A reading older than this machine's own is not adopted, deadline
        # included.
        store.record({"2": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(10)
        assert store.adopt({"2": (self._rejected_reading(clock, 1800.0), 30.0)}, IDENT) == set()
        assert store.entries(IDENT)["2"].backoff_until is None

    def test_rejection_deadline_never_shortens_and_is_capped(self, store, clock):
        # This machine's own 429 already parks the row past the deadline.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=4000.0)}, IDENT
        )
        parked = store.entries(IDENT)["1"].backoff_until
        assert parked > clock.now + 1800.0
        store.adopt({"1": (self._rejected_reading(clock, 1800.0), 0.0)}, IDENT)
        assert store.entries(IDENT)["1"].backoff_until == parked
        # An absurd deadline is bounded like a 429's ask.
        store.adopt({"2": (self._rejected_reading(clock, 10 * 86400.0), 0.0)}, IDENT)
        assert store.entries(IDENT)["2"].backoff_until == pytest.approx(
            clock.now + usage_store.RETRY_AFTER_FLOOR_CAP_S
        )

    def _usage_resetting_in(self, clock, five_hour_s, scoped_s=None):
        from datetime import datetime, timezone

        def iso(ahead):
            return (
                datetime.fromtimestamp(clock.now + ahead, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        usage = {
            "five_hour": {"pct": 25.0, "resets_at": iso(five_hour_s)},
            "seven_day": {"pct": 10.0, "resets_at": iso(86_400.0)},
        }
        if scoped_s is not None:
            usage["scoped"] = [{"name": "Fable", "pct": 5.0, "resets_at": iso(scoped_s)}]
        return usage

    def test_hold_stops_at_the_readings_earliest_reset(self, store, clock):
        # Once a window rolls over, the held reading no longer describes it:
        # the hold must not keep this machine from reading the new window.
        usage = self._usage_resetting_in(clock, 300.0)
        store.adopt({"1": (usage, 0.0)}, IDENT, hold_s=900.0)
        assert store.entries(IDENT)["1"].held_until == pytest.approx(clock.now + 300.0)
        clock.advance(300.0)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_a_scoped_windows_reset_caps_the_hold_too(self, store, clock):
        # A scoped window counts whichever models this machine watches.
        usage = self._usage_resetting_in(clock, 3000.0, scoped_s=120.0)
        store.adopt({"1": (usage, 0.0)}, IDENT, hold_s=900.0)
        assert store.entries(IDENT)["1"].held_until == pytest.approx(clock.now + 120.0)

    def test_the_cap_comes_from_the_reading_kept(self, store, clock):
        # This machine's own reading is newer, so it is the one kept, and its
        # reset is the one the hold must not outrun.
        store.record({"1": FetchRecord(usage=self._usage_resetting_in(clock, 120.0))}, IDENT)
        imported = self._usage_resetting_in(clock, 3000.0)
        assert store.adopt({"1": (imported, 30.0)}, IDENT, hold_s=900.0) == set()
        assert store.entries(IDENT)["1"].held_until == pytest.approx(clock.now + 120.0)

    def test_a_reading_from_before_a_reset_is_not_held(self, store, clock):
        usage = self._usage_resetting_in(clock, -60.0)
        assert store.adopt({"1": (usage, 600.0)}, IDENT, hold_s=900.0) == {"1"}
        assert store.entries(IDENT)["1"].held_until is None

    def test_zero_hold_lifts_an_existing_hold(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=0.0)
        assert store.entries(IDENT)["1"].held_until is None
        clock.advance(SERVE_TTL_S + 1)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_no_hold_leaves_an_existing_hold_alone(self, store, clock):
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        store.adopt({"1": (USAGE, 0.0)}, IDENT)
        assert store.entries(IDENT)["1"].held_until == clock.now + 900.0

    def test_due_candidate_skips_a_held_slot(self, store, clock):
        store.adopt({"1": (USAGE, 0.0), "2": (USAGE, 0.0)}, IDENT, hold_s=600.0)
        plan = (clock.now + 60.0, 60.0)
        store.set_poll_plan({"1": plan, "2": plan}, IDENT)
        clock.advance(61)  # both plans due
        assert due_candidate(["1", "2"], store.entries(IDENT), clock.now) is None

    def test_a_claimed_fetch_still_records(self, store, clock):
        # A local collector already won the fetch when the reading arrives:
        # its lease is untouched, and its own newer result lands normally.
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        store.adopt({"1": (USAGE, 5.0)}, IDENT, hold_s=600.0)
        local = {"five_hour": {"pct": 61.0}}
        assert store.record({"1": FetchRecord(usage=local)}, IDENT, claims) == {"1"}
        assert store.entries(IDENT)["1"].last_good == local

    def test_row_of_another_account_is_replaced(self, store):
        store.record({"2": FetchRecord(usage=USAGE)}, {"2": ("old@x.com", "")})
        store.adopt({"2": (USAGE, 0.0)}, IDENT)
        row = json.loads(store.path.read_text(encoding="utf-8"))["accounts"]["2"]
        assert (row["email"], row["organizationUuid"]) == IDENT["2"]

    def test_a_hold_overrides_the_failed_row_trust_cap(self, store, clock):
        # A row with a local failure is normally trusted only within
        # POST_429_MIN_INTERVAL_S (360s) of its last reading. A hold
        # overrides that: adopt()'s own docstring promises the reading stays
        # "decision-trusted meanwhile", and the hold itself keeps every local
        # collector off the slot, so a failed row's own counters never get a
        # chance to clear while it lasts.
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        clock.advance(POST_429_MIN_INTERVAL_S + 1)
        entry = store.entries(IDENT)["1"]
        assert entry.held(clock.now)
        assert entry.trust_extended

    def test_the_failed_row_cap_returns_once_the_hold_ends(self, store, clock):
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=0.0)}, IDENT
        )
        store.adopt({"1": (USAGE, 0.0)}, IDENT, hold_s=900.0)
        clock.advance(900.0 + 1)
        entry = store.entries(IDENT)["1"]
        assert not entry.held(clock.now)
        assert not entry.trust_extended


class TestNoPlanSlot:
    """A slot whose usage answers "not allowed for this organization" has no
    plan to read: the kind sticks through later failures, and the row is
    planned a day out instead of every backoff."""

    def test_the_kind_survives_later_failures_and_a_success_clears_it(
        self, store, clock
    ):
        store.record({"1": FetchRecord(error=NO_PLAN_ERROR)}, IDENT)
        for n, error in enumerate(("http-429", "timeout", "http-503"), start=2):
            clock.advance(BACKOFF_CAP_S + 1)
            store.record({"1": FetchRecord(error=error)}, IDENT)
            entry = store.entries(IDENT)["1"]
            assert entry.last_error == NO_PLAN_ERROR
            assert entry.consecutive_failures == n
            assert entry.backoff_until > clock.now  # the backoff still re-arms
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        assert store.entries(IDENT)["1"].last_error is None

    def test_the_row_is_planned_a_day_out_from_its_latest_failure(
        self, store, clock
    ):
        store.record({"1": FetchRecord(error=NO_PLAN_ERROR)}, IDENT)
        clock.advance(BACKOFF_CAP_S + 1)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at == clock.now + NO_PLAN_POLL_INTERVAL_S
        assert entry.poll_interval_s == NO_PLAN_POLL_INTERVAL_S
        # Past the 429's backoff, the plan is what holds the row, in the
        # scheduler's escalating mode too.
        clock.advance(entry.backoff_until - clock.now + 1)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        clock.advance(NO_PLAN_POLL_INTERVAL_S)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    @pytest.fixture
    def commit(self, store):
        """Commit a fetch outcome with the plan the switcher computes for it."""
        stub = SimpleNamespace(
            _usage_store=store, _poll_policy_inputs=lambda: (90.0, None, ())
        )

        def commit(error, claims=None, **kw):
            records = {"1": FetchRecord(error=error, **kw)}
            plans = ClaudeAccountSwitcher._plans_after_fetch(
                stub, records, store.entries(IDENT), {"1": (None,) * 4 + (False,)}
            )
            store.record(records, IDENT, claims, plans)

        return commit

    def test_a_no_plan_row_is_asked_once_a_day(
        self, store, clock, commit
    ):
        # Measured: an enabled slot re-asked every 900 s drew
        # 403, 403, 403 and then 429 Retry-After 3600, in 12 of 12 cycles. No
        # sub-day rate is in evidence as safe, so one ask per day is the plan.
        commit(NO_PLAN_ERROR)
        clock.advance(BACKOFF_CAP_S + 1)
        commit(NO_PLAN_ERROR)
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at >= clock.now + NO_PLAN_POLL_INTERVAL_S
        assert entry.poll_interval_s >= NO_PLAN_POLL_INTERVAL_S
        for at in (entry.backoff_until + 1, clock.now + NO_PLAN_POLL_INTERVAL_S - 1):
            clock.advance(at - clock.now)
            assert store.reserve(["1"], IDENT, respect_plans=True) == {}
            assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        clock.advance(1)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_a_429_on_a_no_plan_row_keeps_the_kind_and_the_day(
        self, store, clock, commit
    ):
        commit(NO_PLAN_ERROR)
        clock.advance(BACKOFF_CAP_S + 1)
        commit("http-429", retry_after_s=3600.0)
        entry = store.entries(IDENT)["1"]
        assert entry.last_error == NO_PLAN_ERROR
        assert entry.backoff_until == (
            clock.now + 3600.0 + usage_store.RETRY_AFTER_MARGIN_S
        )
        assert entry.next_poll_at == clock.now + NO_PLAN_POLL_INTERVAL_S
        # The ask the plan allows draws the 403 again, and is again a day out.
        clock.advance(entry.next_poll_at - clock.now)
        claims = store.reserve(["1"], IDENT, respect_plans=True)
        assert set(claims) == {"1"}
        commit(NO_PLAN_ERROR, claims)
        entry = store.entries(IDENT)["1"]
        assert entry.next_poll_at == clock.now + NO_PLAN_POLL_INTERVAL_S
        clock.advance(entry.backoff_until - clock.now + 1)
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_the_first_success_is_planned_inside_the_candidate_ceiling(
        self, store, clock
    ):
        # A renewed slot whose usage moved must not halve the day-long
        # interval (12 h): the plan after its first success starts from the
        # candidate default, not from the no-plan one.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.record({"1": FetchRecord(error=NO_PLAN_ERROR)}, IDENT)
        pre = store.entries(IDENT)
        assert pre["1"].poll_interval_s == NO_PLAN_POLL_INTERVAL_S
        moved = {"five_hour": {"pct": 40.0}, "seven_day": {"pct": 10.0}}
        stub = SimpleNamespace(
            _usage_store=store, _poll_policy_inputs=lambda: (90.0, None, ())
        )
        plans = ClaudeAccountSwitcher._plans_after_fetch(
            stub,
            {"1": FetchRecord(usage=moved)},
            pre,
            {"1": (None, None, None, None, False)},
        )
        next_poll_at, interval = plans["1"]
        assert interval <= CANDIDATE_MAX_INTERVAL_S
        assert next_poll_at <= clock.now + CANDIDATE_MAX_INTERVAL_S

    def test_a_new_login_drops_the_day_long_plan(self, store, clock):
        store.record({"1": FetchRecord(error=NO_PLAN_ERROR)}, IDENT)
        clock.advance(BACKOFF_CAP_S + 1)
        store.clear_dead_token(["1"], IDENT)
        assert store.entries(IDENT)["1"].next_poll_at is None
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}

    def test_a_replan_never_pulls_a_no_plan_row_earlier(self, store, clock):
        # A slot that once read fine and then lapsed to no plan carries a
        # failure count, so the switch-time replan lands on `now`: one ask per
        # switch-in, which is the storm the day-long plan exists to prevent.
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        clock.advance(SERVE_TTL_S + 1)
        store.record({"1": FetchRecord(error=NO_PLAN_ERROR)}, IDENT)
        day = store.entries(IDENT)["1"].next_poll_at
        clock.advance(BACKOFF_CAP_S + 1)
        for plan in ((clock.now, 15.0), (None, None)):
            store.set_poll_plan({"1": plan}, IDENT)
            assert store.entries(IDENT)["1"].next_poll_at == day
            assert store.reserve(["1"], IDENT, respect_plans=True) == {}
            assert store.reserve(["1"], IDENT, respect_plans=False) == {}
        store.set_poll_plan({"1": (day + 60.0, 60.0)}, IDENT)  # later is fine
        assert store.entries(IDENT)["1"].next_poll_at == day + 60.0

    def test_a_replan_still_pulls_a_failed_row_to_now_and_leaves_its_429(
        self, store, clock
    ):
        store.record({"1": FetchRecord(usage=USAGE)}, IDENT)
        store.set_poll_plan({"1": (clock.now + 600.0, 600.0)}, IDENT)
        store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, IDENT
        )
        backoff = store.entries(IDENT)["1"].backoff_until

        store.set_poll_plan({"1": (clock.now, 180.0)}, IDENT)
        entry = store.entries(IDENT)["1"]
        assert (entry.next_poll_at, entry.backoff_until) == (clock.now, backoff)
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}  # still walled
        clock.advance(backoff - clock.now + 1)
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}


class TestAttemptLedger:
    """The hourly attempt cap: refuses reserve() outright, in every caller
    mode, once a row already holds ATTEMPTS_PER_HOUR_MAX attempts inside
    the trailing ATTEMPT_WINDOW_S — independent of backoff/plan state."""

    def _seed(self, store, num, **fields):
        store.path.parent.mkdir(parents=True, exist_ok=True)
        rows = {}
        if store.path.exists():
            rows = json.loads(store.path.read_text(encoding="utf-8")).get(
                "accounts", {}
            )
        row = {"email": IDENT[num][0], "organizationUuid": IDENT[num][1]}
        row.update(fields)
        rows[num] = row
        store.path.write_text(
            json.dumps({"schemaVersion": 2, "accounts": rows}), encoding="utf-8"
        )

    def test_at_cap_blocks_reserve_in_both_modes(self, store, clock):
        now = clock.now
        self._seed(
            store,
            "1",
            fetchedAt=now - SERVE_TTL_S - 1,  # stale
            nextPollAt=now - 1,  # poll-due
            attempts=[now - i * 10 for i in range(usage_store.ATTEMPTS_PER_HOUR_MAX)],
        )
        assert store.reserve(["1"], IDENT, respect_plans=True) == {}
        assert store.reserve(["1"], IDENT, respect_plans=False) == {}

    def test_due_candidate_skips_a_row_at_the_attempt_cap(self, store, clock):
        # due_candidate must not spend the auto engine's one alternate poll on
        # a row reserve() would then refuse outright — the same waste the
        # strike check's own docstring calls out for a struck row.
        now = clock.now
        self._seed(
            store,
            "1",
            fetchedAt=now - SERVE_TTL_S - 1,  # stale, most due
            nextPollAt=now - 1,  # poll-due
            attempts=[now - i * 10 for i in range(usage_store.ATTEMPTS_PER_HOUR_MAX)],
        )
        entries = store.entries(IDENT)
        assert usage_store.due_candidate(["1"], entries, now) is None

        # Control: the refusal tracks the trailing window, not something
        # permanent — once the OLDEST attempt ages past ATTEMPT_WINDOW_S,
        # exactly one slot frees and the row is picked again.
        window = usage_store.ATTEMPT_WINDOW_S
        oldest = now - (usage_store.ATTEMPTS_PER_HOUR_MAX - 1) * 10
        clock.advance(oldest + window + 1 - now)
        entries = store.entries(IDENT)
        assert usage_store.due_candidate(["1"], entries, clock.now) == "1"

    def test_an_aged_out_attempt_frees_a_slot_and_is_recorded(self, store, clock):
        now = clock.now
        window = usage_store.ATTEMPT_WINDOW_S
        attempts = [now - window - 1] + [
            now - i * 10 for i in range(usage_store.ATTEMPTS_PER_HOUR_MAX - 1)
        ]
        self._seed(
            store,
            "1",
            fetchedAt=now - SERVE_TTL_S - 1,
            nextPollAt=now - 1,
            attempts=attempts,
        )
        assert set(store.reserve(["1"], IDENT, respect_plans=True)) == {"1"}
        recorded = json.loads(store.path.read_text(encoding="utf-8"))["accounts"][
            "1"
        ]["attempts"]
        assert now in recorded
        assert all(t > now - window for t in recorded)  # the stale one is pruned


    def _sentinel_pass(self, store, **fields):
        claims = store.reserve(["1"], IDENT, respect_plans=False)
        if claims:
            record = FetchRecord(sentinel="token expired", **fields)
            store.record({"1": record}, IDENT, claims)
        return claims

    def test_a_sentinel_that_sent_nothing_is_not_counted(self, store, clock):
        for tick in range(usage_store.ATTEMPTS_PER_HOUR_MAX + 12):
            assert self._sentinel_pass(store), f"pass {tick} was refused"
            clock.advance(60)
        assert store.entries(IDENT)["1"].attempts_in_window == 0
        # So a renewed token is read at once.
        assert store.reserve(["1"], IDENT, respect_plans=False)

    def test_a_sentinel_after_a_request_still_counts(self, store, clock):
        assert self._sentinel_pass(store, sent=True)
        assert store.entries(IDENT)["1"].attempts_in_window == 1
        clock.advance(60)
        # An unfenced record reserved nothing, so it takes nothing back.
        store.record({"1": FetchRecord(sentinel="token expired")}, IDENT)
        assert store.entries(IDENT)["1"].attempts_in_window == 1

    def test_stamps_ahead_of_the_clock_do_not_count(self, store, clock):
        cap = usage_store.ATTEMPTS_PER_HOUR_MAX
        self._seed(store, "1", attempts=[clock.now + 100 + i for i in range(cap)])
        assert store.entries(IDENT)["1"].attempts_in_window == 0
        assert store.reserve(["1"], IDENT, respect_plans=False)


class TestSuspectDrop:
    """A success whose window reads far below the prior reading while
    that window's own reset is still ahead is held once, then believed."""

    @staticmethod
    def _reading(clock, five, seven, fable, *, reset_s=86_400.0):
        from datetime import datetime, timezone

        def iso(ahead):
            return (
                datetime.fromtimestamp(clock.now + ahead, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        at = iso(reset_s)
        return {
            "five_hour": {"pct": five, "resets_at": iso(3600.0)},
            "seven_day": {"pct": seven, "resets_at": at},
            "scoped": [{"name": "Fable", "pct": fable, "resets_at": at}],
        }

    @staticmethod
    def _stamp(store):
        row = json.loads(store.path.read_text(encoding="utf-8"))["accounts"]["1"]
        return row.get("suspectDrop")

    def test_a_far_lower_window_with_its_reset_ahead_is_held_once(
        self, store, clock, caplog
    ):
        prior = self._reading(clock, 0.0, 100.0, 100.0)
        store.record({"1": FetchRecord(usage=prior)}, IDENT)
        clock.advance(80.0)
        new = self._reading(clock, 3.0, 0.0, 0.0)
        with caplog.at_level(logging.INFO, logger="claude-swap"):
            store.record({"1": FetchRecord(usage=new)}, IDENT)

        held = store.entries(IDENT)["1"].decision_value()
        assert held["seven_day"] == prior["seven_day"]
        assert held["scoped"] == prior["scoped"]
        assert held["five_hour"] == new["five_hour"]  # the rest is taken
        assert self._stamp(store) is True
        said = " ".join(r.getMessage() for r in caplog.records)
        assert "Fable" in said and "100" in said
        assert prior["seven_day"]["resets_at"] in said
        assert new["seven_day"]["resets_at"] != prior["seven_day"]["resets_at"]
        assert new["seven_day"]["resets_at"] in said

    @pytest.mark.parametrize(
        "lose",
        [
            lambda u: u.pop("seven_day"),
            lambda u: u["seven_day"].update(pct=None),
            lambda u: u.pop("scoped"),
        ],
        ids=["seven_day absent", "seven_day pct None", "scoped absent"],
    )
    def test_a_window_the_reading_loses_is_held_like_a_drop(
        self, store, clock, caplog, lose
    ):
        prior = self._reading(clock, 0.0, 100.0, 100.0)
        store.record({"1": FetchRecord(usage=prior)}, IDENT)
        clock.advance(80.0)
        new = json.loads(json.dumps(prior))
        new["five_hour"]["pct"] = 3.0
        lose(new)
        with caplog.at_level(logging.INFO, logger="claude-swap"):
            store.record({"1": FetchRecord(usage=new)}, IDENT)

        held = store.entries(IDENT)["1"].decision_value()
        assert held == {**prior, "five_hour": new["five_hour"]}
        assert self._stamp(store) is True
        assert "None%" in " ".join(r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "prior_args, reset_s, advance, lose",
        [
            ((0.0, 10.0, 0.0), 86_400.0, 80.0, lambda u: u.pop("scoped")),
            ((0.0, 100.0, 100.0), 100.0, 200.0, lambda u: u.pop("seven_day")),
        ],
        ids=["low scoped window absent", "ended 7d window absent"],
    )
    def test_a_lost_window_that_is_no_real_drop_is_not_held(
        self, store, clock, prior_args, reset_s, advance, lose
    ):
        prior = self._reading(clock, *prior_args, reset_s=reset_s)
        store.record({"1": FetchRecord(usage=prior)}, IDENT)
        clock.advance(advance)
        new = json.loads(json.dumps(prior))
        lose(new)
        store.record({"1": FetchRecord(usage=new)}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() == new
        assert not self._stamp(store)

    def test_a_drop_after_the_prior_reset_is_a_genuine_reset(self, store, clock):
        prior = self._reading(clock, 0.0, 100.0, 100.0)
        store.record({"1": FetchRecord(usage=prior)}, IDENT)
        clock.advance(86_400.0)  # the prior 7d window has ended
        new = self._reading(clock, 0.0, 0.0, 0.0)
        store.record({"1": FetchRecord(usage=new)}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() == new
        assert not self._stamp(store)

    def test_the_next_contradicting_success_is_believed_and_clears_the_stamp(
        self, store, clock
    ):
        store.record({"1": FetchRecord(usage=self._reading(clock, 0.0, 100.0, 100.0))}, IDENT)
        clock.advance(80.0)
        new = self._reading(clock, 0.0, 0.0, 0.0)
        store.record({"1": FetchRecord(usage=new)}, IDENT)
        assert self._stamp(store) is True
        clock.advance(80.0)
        store.record({"1": FetchRecord(usage=new)}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() == new
        assert not self._stamp(store)

    @pytest.mark.parametrize(
        "seven, omit, held",
        [(10.0, False, False), (29.5, False, True), (10.0, True, True)],
        ids=[
            "7d falls in the same reading",
            "7d sub-point fall in the same reading",
            "scoped omitted beside a 7d that fell",
        ],
    )
    def test_a_scoped_drop_is_taken_only_beside_a_corroborating_7d(
        self, store, clock, seven, omit, held
    ):
        # A real early reset drops 7d (past the floor) and the scoped window
        # together. A scoped window the reading omits is never a reset.
        prior = self._reading(clock, 0.0, 30.0, 99.0)
        store.record({"1": FetchRecord(usage=prior)}, IDENT)
        clock.advance(80.0)
        new = self._reading(clock, 3.0, seven, 4.0)
        if omit:
            del new["scoped"]
        store.record({"1": FetchRecord(usage=new)}, IDENT)
        expected = {**new, "scoped": prior["scoped"]} if held else new
        assert store.entries(IDENT)["1"].decision_value() == expected
        assert bool(self._stamp(store)) is held

    def test_a_lone_scoped_drop_is_held_once(self, store, clock):
        store.record({"1": FetchRecord(usage=self._reading(clock, 0.0, 10.0, 99.0))}, IDENT)
        clock.advance(80.0)
        glitch = self._reading(clock, 0.0, 10.0, 4.0)
        store.record({"1": FetchRecord(usage=glitch)}, IDENT)
        assert store.entries(IDENT)["1"].decision_value()["scoped"][0]["pct"] == 99.0
        assert self._stamp(store) is True
        clock.advance(80.0)
        store.record({"1": FetchRecord(usage=glitch)}, IDENT)
        assert store.entries(IDENT)["1"].decision_value() == glitch
        assert not self._stamp(store)
