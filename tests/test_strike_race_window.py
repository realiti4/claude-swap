"""One refused refresh of a login that has a reading can be a race.

A concurrent Claude Code, or another machine, can rotate the same lineage
outside every lock cswap holds, and only a fetch can prove the slot alive. So
the row stays fetchable until a second refusal, and meanwhile gives no switch
decision its reading.
"""
from __future__ import annotations

import json

import pytest

from claude_swap import oauth
from claude_swap.autoswitch import SwitchEvent, TickOutcome
from claude_swap.usage_store import (
    AUTH_DEAD_STRIKES,
    BACKOFF_BASE_S,
    FetchRecord,
    UsageStore,
    _row_eligible,
)
from tests.test_autoswitch import EngineHarness, _usage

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


# --- the engine decides on a doubted slot as on a refused one ---

IDENTS = {"1": ("a@example.com", ""), "2": ("b@example.com", "")}


def _two_accounts(temp_home, monkeypatch, **settings) -> EngineHarness:
    monkeypatch.setattr("claude_swap.oauth.fetch_oauth_profile", lambda *a, **k: None)
    h = EngineHarness(temp_home, **settings)
    for num, (email, _org) in IDENTS.items():
        h.seed(int(num), email, expires_at=99_999_999_999_000)
    h.make_live("a@example.com", 1)
    monkeypatch.setattr(h.switcher, "_live_session_pids", lambda *a: [])
    return h


def _record(h, num: str, **outcome) -> None:
    h.switcher._usage_store.record({num: FetchRecord(**outcome)}, IDENTS)


def _refuse(h, num: str) -> None:
    creds = h.switcher.read_account_credentials(num, IDENTS[num][0])
    _record(h, num, error="invalid_grant",
            struck_fp=oauth.credential_fingerprint(creds))


def test_a_doubted_slot_is_not_a_switch_target(temp_home, monkeypatch):
    h = _two_accounts(temp_home, monkeypatch)
    _record(h, "1", usage=_usage(95))
    _record(h, "2", usage=_usage(10))
    h.clock.advance(60)
    _refuse(h, "2")
    entries = h.switcher._usage_store.entries(IDENTS)
    assert not entries["2"].token_dead(), "PREMISE: doubted"

    assert h.tick_with_entries(entries) is not TickOutcome.SWITCHED
    assert h.active_number() == 1


def test_a_doubted_strike_clears_once_no_stored_source_holds_the_generation(
    temp_home, monkeypatch
):
    h = _two_accounts(temp_home, monkeypatch)
    _record(h, "1", usage=_usage(20))
    _record(h, "2", usage=_usage(10))
    h.clock.advance(60)
    _refuse(h, "1")  # bound to the backup's generation; the live one differs
    _refuse(h, "2")
    h.switcher._write_account_credentials("2", IDENTS["2"][0], json.dumps({
        "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new"},
    }))
    assert h.switcher._usage_store.entries(IDENTS)["2"].in_backoff(h.clock.now)

    entries = h.switcher._collect_usage_entries(
        h.switcher._build_accounts_info(), set()
    )

    assert entries["2"].auth_dead_strikes == 0
    assert entries["2"].decision_value() == _usage(10)
    # The active slot's backup still holds the refused generation.
    assert entries["1"].auth_dead_strikes == 1
    assert not entries["1"].token_dead()
    assert entries["1"].decision_value() is None


def test_a_doubted_active_slot_with_an_expired_token_is_not_idle_held(
    temp_home, monkeypatch
):
    h = _two_accounts(temp_home, monkeypatch, unhealthy_ticks=1)
    (h.temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live",
                          "expiresAt": 1000},
    }))
    _record(h, "1", usage=_usage(10))
    _record(h, "2", usage=_usage(10))
    h.clock.advance(10)
    _refuse(h, "1")  # its backoff keeps this tick's fetch off the row
    monkeypatch.setattr(
        "claude_swap.oauth.try_fetch_usage_for_account",
        lambda *a, **k: oauth.UsageOutcome(_usage(10)),
    )

    assert h.engine.tick() is TickOutcome.SWITCHED
    assert h.active_number() == 2


def test_a_doubted_active_slot_that_then_429s_fails_over(temp_home, monkeypatch):
    h = _two_accounts(temp_home, monkeypatch, unhealthy_ticks=1)
    _record(h, "1", usage=_usage(70))
    h.clock.advance(400)
    _record(h, "2", usage=_usage(10))
    _record(h, "2", error="network")  # trusted, but no verified landing
    _refuse(h, "1")
    _record(h, "1", error="http-429")

    outcome = h.tick_with_entries(h.switcher._usage_store.entries(IDENTS))

    assert outcome is TickOutcome.SWITCHED
    assert next(e for e in h.events if isinstance(e, SwitchEvent)).trigger == "failover"
