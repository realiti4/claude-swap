"""A quarantine with no exit, enterable by a race.

`_row_eligible` refuses a struck row and `record` clears the strike only on a
success, so a quarantined slot can never reach the fetch that would prove it
alive. The strike can be a race artifact: a concurrent Claude Code, or another
machine, rotating the same lineage outside every lock cswap holds. The dead direction is pinned first and deliberately: this guard
trades a false alarm for a silent failure if it is one line too wide.
"""
from __future__ import annotations

import pytest

from claude_swap.usage_store import (
    AUTH_DEAD_STRIKES,
    BACKOFF_BASE_S,
    FetchRecord,
    UsageEntry,
    UsageStore,
    _row_eligible,
)

IDENT = {"1": ("a@x.com", "")}

#: A wide gap between the last success and the strike. The doubt has no time
#: bound, so the cases below supply a gap themselves to show that its width
#: does not end the doubt.
WIDE_GAP_S = 600.0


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


def _row(fetched_at, struck_at, strikes=AUTH_DEAD_STRIKES):
    # `lastAttemptAt` rides along at the same value: it is what a real row
    # looks like right after the strike, and it must NOT be what decides.
    return {"authDeadStrikes": strikes, "fetchedAt": fetched_at,
            "lastAttemptAt": struck_at, "struckAt": struck_at}


# --- the dead direction: a real quarantine must survive all of this ---

@pytest.mark.parametrize("fetched,struck,why", [
    (None, 2_000.0, "never succeeded, so nothing says it was ever alive"),
    (2_000.0, None, "no strike time recorded (legacy row), so no gap exists"),
    # NO WIDE-GAP CASE IS LISTED HERE: a
    # first strike after ANY prior success is doubted, because the racer
    # this guard names is a sibling machine and a sibling rotates on its own
    # schedule. What bounds the cost is the COUNT: see the two-strike
    # cases below, which no gap excuses.
    (2_000.0, 1_000.0, "struck BEFORE the success: a negative gap is not a race"),
])
def test_a_genuine_quarantine_is_not_released(fetched, struck, why):
    """No success inside the window means no evidence the lineage answered."""
    entry = UsageEntry(auth_dead_strikes=AUTH_DEAD_STRIKES,
                       fetched_at=fetched, struck_at=struck)
    assert entry.token_dead(), f"a dead token was released: {why}"
    assert not _row_eligible(_row(fetched, struck), now=9_999.0,
                             respect_plans=False), (
        f"a dead token was let back onto the fetch path: {why}"
    )


# --- the race direction ---

def test_a_strike_moments_after_a_success_is_not_read_as_dead():
    """A strike 310 s after a success."""
    entry = UsageEntry(auth_dead_strikes=AUTH_DEAD_STRIKES,
                       fetched_at=1_000.0, struck_at=1_310.0)
    assert not entry.token_dead(), (
        "a lineage that answered 310s before it was struck was condemned"
    )


def test_a_suspected_race_is_fetched_again():
    """The escape. Display alone would leave the row quarantined forever —
    only eligibility lets the success that clears the strike happen."""
    assert _row_eligible(_row(1_000.0, 1_310.0), now=9_999.0,
                         respect_plans=False), (
        "a suspected race stayed locked out of the fetch that would clear it"
    )


def test_the_retry_that_fails_again_makes_the_strike_stick(store, clock):
    """The guard must not loop. Nothing about the SECOND strike's gap excuses
    it: what ends the doubt is that a strike already stands, so the count
    reaches two — end to end through the store, not by hand."""
    store.record({"1": FetchRecord(usage={"five_hour": {"utilization": 1}})},
                 IDENT)
    clock.advance(310)
    store.record({"1": FetchRecord(error="invalid_grant", struck_fp="sha256:a")},
                 IDENT)
    assert not store.entries(IDENT)["1"].token_dead(), (
        "PREMISE: the first strike must be doubted"
    )

    clock.advance(WIDE_GAP_S + 1)
    store.record({"1": FetchRecord(error="invalid_grant", struck_fp="sha256:a")},
                 IDENT)
    entry = store.entries(IDENT)["1"]
    assert entry.token_dead(), (
        f"a lineage that failed TWICE was still excused as a race "
        f"(second strike {WIDE_GAP_S + 311:.0f}s after its last success): "
        f"fetched_at={entry.fetched_at} struck_at={entry.struck_at}"
    )


# --- the doubt must survive an attempt that carries no new evidence ---

def test_a_transient_retry_does_not_erase_the_doubt(store, clock):
    """The bound that makes the guard worth having. `lastAttemptAt` advances
    on EVERY attempt while `fetchedAt` moves only on a success, so measuring
    the gap between them lets a timeout — which is no evidence about the
    token — widen a doubted strike out of its own window. One invalid_grant
    plus one network blip would then quarantine a healthy account for good,
    which is the state this guard exists to prevent."""
    store.record({"1": FetchRecord(usage={"five_hour": {"utilization": 1}})}, IDENT)
    clock.advance(310)
    store.record({"1": FetchRecord(error="invalid_grant", struck_fp="sha256:a")},
                 IDENT)
    assert not store.entries(IDENT)["1"].token_dead(), "PREMISE: doubted"

    clock.advance(WIDE_GAP_S + 1)
    store.record({"1": FetchRecord(error="http-429")}, IDENT)
    entry = store.entries(IDENT)["1"]
    assert entry.auth_dead_strikes == AUTH_DEAD_STRIKES, (
        "PREMISE: a transient error must not advance the strike count"
    )
    assert not entry.token_dead(), (
        "a timeout carried no evidence about the token and still turned a "
        "doubted strike into a permanent quarantine"
    )
    # PACED, not free. Surviving a transient is only safe because the failure
    # backoff still holds the row off; without it a doubted row would be
    # re-POSTed every collect pass forever. Measured just UNDER a base
    # interval rather than at `now`, where any backoff at all passes and a
    # one-second one would slip through. Under, not on: `_row_eligible` uses
    # a strict `now < backoff_until`, so landing exactly on the boundary
    # would read as eligible.
    assert not _row_eligible(store._read_rows()["1"],
                             now=clock.now + BACKOFF_BASE_S - 1,
                             respect_plans=False), (
        "the doubt survived the transient AND the pacing that bounds it"
    )
    # DISPLAY IS THE LESSER HALF. Only a fetch can land the success that
    # clears the strike, so the row must stay ELIGIBLE — `now` is past the
    # failure backoff so the strike guard is the only thing that can veto.
    assert _row_eligible(store._read_rows()["1"], now=clock.now + 100_000,
                         respect_plans=False), (
        "a doubted row was locked out of the fetch that would clear it"
    )


def test_a_row_struck_before_the_field_existed_keeps_its_doubt(store, clock):
    """THE UPGRADE. The deployed release recorded `lastAttemptAt` and no
    `struckAt`, so reading the absence as "no evidence" re-condemns every row
    it had doubted — and only a fetch can clear a strike, so that quarantine
    is permanent. A struck legacy row is frozen out of fetches, which is
    exactly why `lastAttemptAt` has not moved since the strike and can stand
    in for it."""
    store._write_rows({"1": {
        "email": "a@x.com", "organizationUuid": "",
        "authDeadStrikes": AUTH_DEAD_STRIKES,
        "struckFingerprint": "sha256:a",
        "fetchedAt": clock.now, "lastAttemptAt": clock.now + 310,
    }})
    assert not store.entries(IDENT)["1"].token_dead(), (
        "upgrading condemned a row the previous release was doubting"
    )
    assert _row_eligible(store._read_rows()["1"], now=clock.now + 100_000,
                         respect_plans=False), (
        "upgrading locked a doubted row out of the fetch that would clear it"
    )

    # AND IT MUST SURVIVE TAKING THAT RETRY. `reserve` stamps `lastAttemptAt`
    # before the fetch, so a fallback that keeps reading that field un-dooubts
    # the row exactly once and then re-condemns it on a timeout that carried
    # no evidence — the one-shot migration this pins shut.
    clock.advance(700)
    assert store.reserve(["1"], IDENT, respect_plans=False)
    store.record({"1": FetchRecord(error="timeout")}, IDENT)
    entry = store.entries(IDENT)["1"]
    assert entry.auth_dead_strikes == AUTH_DEAD_STRIKES, "PREMISE: still one strike"
    assert not entry.token_dead(), (
        "a legacy row lost its doubt to a timeout, which is evidence of "
        "nothing, so the quarantine became permanent after one retry"
    )
