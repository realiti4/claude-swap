"""A quarantine with no exit, enterable by a race.

`_row_eligible` refuses a struck row and `record` clears the strike only on a
success, so a quarantined slot can never reach the fetch that would prove it
alive. The strike can be a race artifact: a concurrent Claude Code, or another
machine, rotating the same lineage outside every lock cswap holds.
"""
from __future__ import annotations

import pytest

from claude_swap.usage_store import (
    AUTH_DEAD_STRIKES,
    BACKOFF_BASE_S,
    FetchRecord,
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


def test_the_retry_that_fails_again_makes_the_strike_stick(store, clock):
    """The guard must not loop. Nothing about the SECOND strike's gap excuses
    it: what ends the doubt is that a strike already stands, so the count
    reaches two, end to end through the store, not by hand."""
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
    assert entry.token_dead(), "a lineage that failed twice was still excused"


# --- the doubt must survive an attempt that carries no new evidence ---

def test_a_transient_retry_does_not_erase_the_doubt(store, clock):
    """A transient failure is no evidence about the token, so the doubt
    survives it: one invalid_grant plus one network blip must not quarantine a
    healthy account for good."""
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
    # clears the strike, so the row must stay ELIGIBLE: `now` is past the
    # failure backoff so the strike guard is the only thing that can veto.
    assert _row_eligible(store._read_rows()["1"], now=clock.now + 100_000,
                         respect_plans=False), (
        "a doubted row was locked out of the fetch that would clear it"
    )
