"""Tests for the auto-switch engine (autoswitch.py)."""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import threading
import time
import urllib.error
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import autoswitch, oauth, poll_policy, signin
from claude_swap.autoswitch import (
    IDLE_HOLD_MAX_S,
    NO_RESET_FALLBACK_S,
    OVERLOAD_BACKOFF_S,
    SPENT_HEADROOM_PCT,
    AllExhaustedEvent,
    AutoSwitchEngine,
    ConfigWarningEvent,
    ErrorEvent,
    NoSwitchEvent,
    PollEvent,
    QuarantineEvent,
    SwitchEvent,
    TickOutcome,
    UnquarantineEvent,
    pct_label,
)
from claude_swap.exceptions import LockError
from claude_swap.json_output import (
    USAGE_API_KEY,
    USAGE_FOREIGN_CREDENTIAL,
    USAGE_KEYCHAIN_UNAVAILABLE,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
)
from claude_swap.paths import get_credentials_path
from claude_swap.usage_store import (
    BACKOFF_CAP_S,
    REFUSAL_BAR_S,
    USAGE_HEADER_5H_PCT,
    WALL_FALLBACK_S,
    FetchRecord,
    UsageEntry,
    UsageStore,
)
from claude_swap.models import Platform
from claude_swap.settings import AutoSwitchSettings, settings_path
from claude_swap.transfer import FORMAT_VERSION, import_accounts
from claude_swap.switcher import (
    LOGIN_RESTORE_RECHECK_MARGIN_S,
    LOGIN_RESTORE_SETTLE_FLOOR_S,
    ClaudeAccountSwitcher,
    LoginRestoreOutcome,
    LoginWrites,
)


class FakeClock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _iso_at(epoch: float) -> str:
    """An absolute epoch as the ISO-Z string a window's ``resets_at`` carries."""
    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _usage(pct: float, resets_at: str | None = None) -> dict:
    window: dict = {"pct": pct}
    if resets_at:
        window["resets_at"] = resets_at
    return {"five_hour": window, "seven_day": {"pct": 0.0}}


def _trace_line(status: int, path: str = "/v1/messages?beta=true") -> bytes:
    """One line of the pin's request trace, as `_message_error_burst`
    (autoswitch.py) parses it. Module-level so every test that fabricates
    trace content shares one spelling of the format."""
    return (
        f"[c1]     <- HTTP/1.1 {status} unknown  POST {path}  "
        "ua=claude-cli/2.1.278 (external, cli)\n"
    ).encode()


def _entry_for(value: dict | str | None, now: float) -> UsageEntry:
    """Synthesize the store entry a live fetch would have produced."""
    if isinstance(value, dict):
        return UsageEntry(last_good=value, fetched_at=now, age_s=0.0)
    if isinstance(value, str):
        return UsageEntry(sentinel=value)
    return UsageEntry()


def _seed_org_twin(h, num, email, org):
    """Seed a slot, then give its roster row an organizationUuid."""
    h.seed(num, email)
    d = h.switcher._get_sequence_data()
    d["accounts"][str(num)]["organizationUuid"] = org
    h.switcher._write_json(h.switcher.sequence_file, d)


def _blind_quarantine(h, num, email, reason="identity-conflict"):
    store = h.switcher._store
    real = store._read_account_credentials

    def unreadable(account_num, e, failed=None, cached=False):
        if account_num == num:
            if failed is not None:
                failed.append(True)
            return ""
        return real(account_num, e, failed, cached=cached)

    with patch.object(store, "_read_account_credentials", side_effect=unreadable):
        h.engine._quarantine(num, email, reason)


class EngineHarness:
    """Seeded switcher + engine + captured events, on the Linux file backend."""

    def __init__(self, temp_home: Path, **settings_kwargs):
        self.temp_home = temp_home
        # get_backup_root() (switcher.py) resolves via Path.home() on every
        # platform (both its XDG branch and its legacy
        # get_legacy_backup_root() fallback honour it, paths.py:101-108) —
        # but on LINUX/WSL, $XDG_DATA_HOME takes precedence over Path.home()
        # when set (paths.py:102-106). Patching Path.home() alone is not a
        # superset of patching $XDG_DATA_HOME alone: a developer/CI with
        # XDG_DATA_HOME exported would have every EngineHarness's XDG branch
        # resolve to that ONE ambient value regardless of Path.home(),
        # aliasing all harnesses in the process onto one store. Keep BOTH
        # patches — neither mechanism dominates the other, and each covers
        # the platforms/environments where the other is silent.
        with (
            patch("pathlib.Path.home", return_value=self.temp_home),
            patch.dict(
                os.environ,
                {"XDG_DATA_HOME": str(self.temp_home / ".local" / "share")},
            ),
        ):
            self.switcher = ClaudeAccountSwitcher()
            self.switcher.platform = Platform.LINUX
            self.switcher._setup_directories()
            self.switcher._init_sequence_file()
        self.settings = AutoSwitchSettings(**settings_kwargs)
        self.events: list = []
        self.clock = FakeClock()
        # Keep the usage store on the same fake clock as the engine so
        # freshness/claims/poll scheduling are deterministic in tests.
        self.switcher._usage_store.clock = self.clock
        self.engine = self._make_engine()

    def _make_engine(self, **kwargs) -> AutoSwitchEngine:
        return AutoSwitchEngine(
            self.switcher,
            self.settings,
            self.events.append,
            clock=self.clock,
            **kwargs,
        )

    def seed(self, num: int, email: str, *, expires_at: int | None = None) -> None:
        oauth_blob: dict = {
            "accessToken": f"sk-{num}",
            "refreshToken": f"rt-{num}",
        }
        if expires_at is not None:
            oauth_blob["expiresAt"] = expires_at
        self.switcher._write_account_credentials(
            str(num), email, json.dumps({"claudeAiOauth": oauth_blob})
        )
        self.switcher._write_account_config(
            str(num),
            email,
            json.dumps({
                "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"},
            }),
        )
        data = self.switcher._get_sequence_data()
        data["accounts"][str(num)] = {
            "email": email,
            "uuid": f"uuid-{num}",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
            data["sequence"].sort()
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        self.switcher._write_json(self.switcher.sequence_file, data)

    def make_live(self, email: str, num: int) -> None:
        # The login carries the account's uuid, as one stored by a Claude
        # Code sign-in does: which slot is active is read from the login.
        (self.temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live", "refreshToken": "rt-live",
                "accountUuid": f"uuid-{num}",
            },
        }))
        (self.temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"},
        }))

    def set_active(self, num: int) -> None:
        data = self.switcher._get_sequence_data()
        data["activeAccountNumber"] = num
        self.switcher._write_json(self.switcher.sequence_file, data)

    def tick_with_usage(self, usage: dict) -> TickOutcome:
        entries = {
            num: _entry_for(value, self.clock.now) for num, value in usage.items()
        }
        return self.tick_with_entries(entries)

    def tick_with_entries(self, entries: dict[str, UsageEntry]) -> TickOutcome:
        with patch.object(
            self.switcher, "usage_entries_by_account", return_value=entries
        ):
            return self.engine.tick()

    def active_number(self) -> int | None:
        return self.switcher._get_sequence_data()["activeAccountNumber"]

    def kinds(self) -> list[str]:
        return [e.kind for e in self.events]

    def state(self) -> dict:
        path = self.switcher.backup_dir / "autoswitch_state.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text())


@pytest.fixture
def harness(temp_home: Path) -> EngineHarness:
    h = EngineHarness(temp_home)
    h.seed(1, "a@example.com")
    h.seed(2, "b@example.com")
    h.seed(3, "c@example.com")
    h.make_live("a@example.com", 1)
    return h


@pytest.fixture
def no_usage_fetch(harness, monkeypatch):
    """A tick that is not handed its usage would fetch every seeded account for real."""
    monkeypatch.setattr(harness.switcher, "_run_usage_fetches", lambda *a, **k: {})


class TestEngineHarnessIsolation:
    """Pins the guarantee `EngineHarness.__init__`'s per-instance isolation
    exists for (see its docstring): two harnesses built against the SAME
    `temp_home` must not resolve to the same store.

    The prior form of this guard had no test that could kill it — reverting
    the scoping left the full suite green
    (`test_a_non_429_recorded_through_record_does_not_take_the_margin` no
    longer depends on it; that test's premise now stands on its own
    `record()` call). Without a test, a future cleanup could delete the
    isolation silently, and the next multi-harness test would alias two
    accounts' stores into one without any assertion noticing.

    An earlier fix scoped isolation on `$XDG_DATA_HOME`, which
    `get_backup_root()` only consults on LINUX/WSL (paths.py:101) — so
    the guard's OWN skipif, added because the mechanism is genuinely absent
    off Linux, also left the guard itself untested there (measured: skip
    forced + scoping reverted, full suite SURVIVED). The aliasing it
    guards against is real off Linux (direct probe: two harnesses on
    distinct subtrees collapsed to one store under the legacy
    ~/.claude-swap-backup path, and h1's seeded account silently became
    h2's). `Path.home()` is honoured by get_backup_root() on EVERY platform
    (both its XDG branch and its `get_legacy_backup_root()` fallback —
    paths.py:101-108), so scoping there instead makes the guard, and this
    test, load-bearing everywhere and lets the skipif be deleted.

    A "distinct subtree" harness (`EngineHarness(temp_home / "h1")`, the
    pattern this test and `decision_at()` in `TestAdaptiveScheduler` use)
    supports ONLY `seed()` and other `backup_dir`-scoped switcher calls.
    `Path.home()` is patched for `EngineHarness.__init__` only, not for the
    harness's lifetime, so after construction it reverts to whatever the
    ambient fixture set (the `temp_home` ROOT, not the subtree) — meaning
    `switcher.home` (cached at construction, `switcher.py:272`) disagrees
    with what any later `paths.*` call resolves. `make_live()` writes under
    `self.temp_home` (the subtree) and raises `FileNotFoundError` there
    (the subtree's `.claude/` is never created), and even if it didn't, the
    file would land somewhere production's own path resolution would not
    read. Do NOT call `make_live()` — or anything else that reads
    `paths.*` after construction — on a subtree harness; build it on
    `temp_home` directly instead (see `harness` fixture / `TestDecisionTable`).
    """

    @pytest.mark.parametrize(
        "platform",
        [Platform.LINUX, Platform.WSL, Platform.MACOS, Platform.WINDOWS],
    )
    def test_two_harnesses_on_one_temp_home_get_distinct_stores(
        self, temp_home, monkeypatch, platform
    ):
        # Two DIFFERENT subtrees of the same temp_home, matching the
        # existing multi-harness usage pattern (see decision_at() in
        # TestAdaptiveScheduler) — EngineHarness scopes isolation off the
        # exact temp_home argument it is given, not off a shared ambient
        # one, so distinct subtrees are what the guard promises to keep
        # separate. Parametrized over Platform.detect() (patched here, read
        # once inside ClaudeAccountSwitcher() before the harness pins
        # .platform = LINUX for the switcher's own runtime checks) so the
        # guard is pinned on macOS/Windows CI too, not only whichever OS
        # happens to run this suite.
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: platform))
        h1 = EngineHarness(temp_home / "h1")
        h2 = EngineHarness(temp_home / "h2")
        assert h1.switcher.backup_dir != h2.switcher.backup_dir, (
            f"both harnesses ({platform}) resolved to {h1.switcher.backup_dir} "
            "— EngineHarness.__init__'s isolation is not doing its job, so "
            "two harnesses alias each other's sequence.json/credentials/cache"
        )

        h1.seed(1, "a@example.com")
        h2.seed(1, "z@example.com")
        assert h1.switcher._get_sequence_data()["accounts"]["1"]["email"] == (
            "a@example.com"
        ), "h2's seed() bled into h1's store"
        assert h2.switcher._get_sequence_data()["accounts"]["1"]["email"] == (
            "z@example.com"
        ), "h1's seed() bled into h2's store"

    def test_two_harnesses_with_xdg_data_home_set_get_distinct_stores(
        self, temp_home, monkeypatch
    ):
        """The `Path.home()` patch is NOT a superset of the
        `$XDG_DATA_HOME` one. `get_backup_root()` gives `$XDG_DATA_HOME`
        precedence over `Path.home()` on Linux/WSL
        (paths.py:101-107) -- so a developer/CI with `XDG_DATA_HOME` exported
        still gets two harnesses colliding on ONE store, even though each
        harness's `Path.home()` differs. The prior test above cannot see this
        because the autouse `_isolate_real_home` fixture unconditionally
        `delenv`s `XDG_DATA_HOME`, so it must be re-set here, after that
        fixture has already run, to reproduce the defect at all.
        """
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        shared_xdg = temp_home / "shared-xdg"
        monkeypatch.setenv("XDG_DATA_HOME", str(shared_xdg))
        h1 = EngineHarness(temp_home / "h1")
        h2 = EngineHarness(temp_home / "h2")
        assert h1.switcher.backup_dir != h2.switcher.backup_dir, (
            f"both harnesses collapsed onto {h1.switcher.backup_dir} with "
            "XDG_DATA_HOME set -- Path.home() scoping alone does not "
            "override XDG_DATA_HOME's precedence on Linux/WSL"
        )

        h1.seed(1, "a@example.com")
        h2.seed(1, "z@example.com")
        assert h1.switcher._get_sequence_data()["accounts"]["1"]["email"] == (
            "a@example.com"
        ), "h2's seed() bled into h1's store"
        assert h2.switcher._get_sequence_data()["accounts"]["1"]["email"] == (
            "z@example.com"
        ), "h1's seed() bled into h2's store"


class TestDecisionTable:
    def test_below_threshold_is_no_action(self, harness):
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        outcome = harness.tick_with_usage({
            "1": _usage(50), "2": _usage(10), "3": _usage(10),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_over_threshold_switches_to_max_headroom(self, harness):
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(40), "3": _usage(20),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "proactive"
        assert switch.to_ref == {"number": 3, "email": "c@example.com"}
        assert harness.state()["lastSwitchTo"] == "3"

    def test_no_active_account(self, temp_home):
        h = EngineHarness(temp_home)
        assert h.engine.tick() is TickOutcome.NO_ACTION
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "no-active-account"
        ]

    def test_hysteresis_margin_blocks_marginal_candidates(self, harness):
        # threshold 90, hysteresis 10 → a candidate must beat the active
        # account's utilization by >= 10 points; 95→86 is only 9 better.
        # Failing the margin is NOT exhaustion: no all-exhausted event, no
        # reset-sleep — the next tick must stay at normal cadence so the
        # at-limit escape isn't missed when the active account tops out.
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(86), "3": _usage(88),
        })
        assert outcome is TickOutcome.BLOCKED
        assert harness.active_number() == 1
        assert not any(isinstance(e, AllExhaustedEvent) for e in harness.events)
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["no-qualifying-candidate"]
        assert harness.engine._sleep_until_ts is None
        delay = harness.engine._next_delay(outcome)
        assert delay <= 1.1 * harness.settings.interval_seconds

    def test_issue_115_strictly_better_candidate_switches(self, harness):
        # Regression for #115: active bound by 5h (99%), candidate bound by
        # 7d (89%). The old absolute bar (<= 80% used) vetoed the candidate;
        # the relative gate takes it: 89 < 90 and 99 - 89 >= 10.
        outcome = harness.tick_with_usage({
            "1": {"five_hour": {"pct": 99.0}, "seven_day": {"pct": 24.0}},
            "2": {"five_hour": {"pct": 3.0}, "seven_day": {"pct": 89.0}},
            "3": {"five_hour": {"pct": 95.0}, "seven_day": {"pct": 10.0}},
        })
        assert outcome is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "proactive"
        assert harness.active_number() == 2

    def test_the_active_does_not_take_the_wall_while_a_peer_can_serve(
        self, temp_home
    ):
        """Reaching the limit PINS every session on that account.

        A session that hits a session limit keeps retrying the account it was
        on: Claude Code rebuilds its client on 401/403 and socket errors and
        never on 429, so a switch afterwards reaches new requests only.
        Measured on a live fleet — a session bound to a slot whose 5-hour
        window returned two hours later sat idle while the active account
        carried 76% headroom.

        So "the active comes back soonest" must not buy riding it to 100% when
        a peer can still take work. The peer here returns LATER on purpose:
        under the recovery rule alone the engine would stay.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(99.0, 40.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 5 * 60)
        peer = _usage7(30.0, 95.0)
        peer["five_hour"]["resets_at"] = _iso_at(now + 3 * 3600)
        outcome = h.tick_with_usage({"1": active, "2": peer})
        assert outcome is TickOutcome.SWITCHED, (
            "the active is one point from the wall and the peer can still "
            "serve; staying pins every in-flight session on the account that "
            "is about to stop answering"
        )
        assert h.active_number() == 2

    def test_the_wall_is_taken_on_the_account_that_lifts_first(self, temp_home):
        """When nothing can serve, choose WHERE to be stuck.

        A session that reaches a session limit is pinned to the account it was
        on — Claude Code rebuilds its client on 401/403 and socket errors and
        never on 429 — so the banner clears when THAT account's window returns,
        whatever the fleet does afterwards. With every account spent the wall
        is unavoidable; being behind the one that lifts first is the whole
        difference between minutes and hours.

        The peer here is itself at its limit, which the ordinary rule excludes
        as a target outright. It is still the right place to be: it returns in
        ten minutes and the active does not return for three hours.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(100.0, 60.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 3 * 3600)
        soonest = _usage7(100.0, 60.0)
        soonest["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        outcome = h.tick_with_usage({"1": active, "2": soonest})
        assert outcome is TickOutcome.SWITCHED, (
            "both accounts are spent, so the wall is coming either way; the "
            "peer lifts in ten minutes and the active in three hours, and the "
            "session is pinned to whichever it is on when the limit lands"
        )
        assert h.active_number() == 2

    def test_a_spent_peer_that_lifts_later_is_still_refused(self, temp_home):
        """Landing on a spent account is only ever justified by a SOONER
        return; without that it is a strictly worse place to be stuck.

        NOT the control for the spent guard: on
        `at-limit` the ranking loop applies the same margin a few lines below,
        so this case passes with the guard deleted
        outright. What actually pins the guard is
        `test_a_disabled_active_keeps_the_recovery_margin`, on the one trigger
        that skips that second check.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(100.0, 60.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        later = _usage7(100.0, 60.0)
        later["five_hour"]["resets_at"] = _iso_at(now + 3 * 3600)
        outcome = h.tick_with_usage({"1": active, "2": later})
        assert outcome is not TickOutcome.SWITCHED
        assert h.active_number() == 1

    def test_a_spent_peer_never_beats_a_peer_that_can_still_serve(
        self, temp_home
    ):
        """THE OTHER CONTROL, and the one the relaxation's own gate misses.

        Landing on a spent account is justified only when NOTHING can serve --
        then the wall is coming either way and the choice is where to be stuck.
        `all_above` does not say that: every account being at/over the
        THRESHOLD leaves room for a peer holding real quota, and one that can
        still take work is strictly better than one that answers nothing for
        the next ten minutes.

        The two are separated by the spent peer's other window: half empty, so
        a ranking that credited it would put it first. Admission is where this
        case decides it: a spent candidate is refused while a peer holds more
        than `SPENT_HEADROOM_PCT`, and what is left ranks on raw headroom.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        # Blocked on the WEEKLY window, days out.
        active = _usage7(50.0, 100.0, _iso_at(now + 3 * 86400))
        # Spent on its 5-hour window and back in ten minutes -- sooner than the
        # active, so the spent relaxation admits it -- but holding half a week
        # of quota, so a score on that window alone would put it far above the peer.
        spent = _usage7(100.0, 50.0)
        spent["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        # Five points on both windows: over the threshold, so `all_above`
        # still holds, and able to answer a request right now.
        servable = _usage7(95.0, 95.0)
        outcome = h.tick_with_usage(
            {"1": active, "2": spent, "3": servable}
        )
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3, (
            "the engine took an account whose five-hour window is at 100% "
            "over one with five points of real headroom -- the session is "
            "pinned to whatever it lands on, so this buys ten minutes of "
            "answering nothing in exchange for a peer that could serve now"
        )

    def test_two_spent_accounts_do_not_alternate_across_ticks(self, temp_home):
        """The wall move is one-way, and it is the only rule here that ticks.

        `at-limit` skips the no-return bar by design, so nothing but the
        recovery hysteresis stands between "move to whoever lifts first" and a
        pair trading places every poll. Ticking is the whole point: every other
        case in this group observes the outbound leg only, which is exactly how
        an oscillation gets certified as a move.

        The guard is doubled, which this test is what showed: removing the
        spent guard's own margin alone leaves the ranking loop's margin, and
        the pair still holds. Removing BOTH makes this flap back on tick 2 --
        that is the control that gives the seven quiet ticks below any meaning.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        one = _usage7(100.0, 60.0)
        one["five_hour"]["resets_at"] = _iso_at(now + 3 * 3600)
        two = _usage7(100.0, 60.0)
        two["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        assert h.tick_with_usage({"1": one, "2": two}) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        for i in range(6):
            h.clock.advance(60)
            out = h.tick_with_usage({"1": one, "2": two})
            assert h.active_number() == 2, f"flapped back on tick {i + 2}: {out}"

    def test_the_wall_that_is_coming_is_not_only_the_five_hour_one(
        self, temp_home
    ):
        """"About to stop answering" is the BINDING window, not the 5-hour one.

        The active here is two points from its WEEKLY limit and wide open on
        its five-hour one, so a five-hour-only read calls it healthy and the
        engine sits until the wall lands -- pinning every session on it for the
        rest of that window. The peer holds eight points and its own weekly
        reset is ten days out, so there is somewhere to go.

        The same blind spot under `--models`: a pinned model's scoped weekly
        window reads 0.0 headroom on `account_headroom` while the five-hour
        figure still reports 100.0. `h` sees both; a five-hour read sees
        neither.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(0.0, 98.0, _iso_at(now + 3 * 3600))
        peer = _usage7(5.0, 92.0, _iso_at(now + 10 * 86400))
        outcome = h.tick_with_usage({"1": active, "2": peer})
        assert outcome is TickOutcome.SWITCHED, outcome
        assert h.active_number() == 2

    def test_a_pinned_models_own_wall_is_a_wall(self, temp_home):
        """The `--models` half of the same blind spot, through `tick()`.

        With a model pinned, that model's weekly window gates the work as hard
        as the five-hour one. `account_headroom` folds it in; a five-hour-only
        read of the same row reports 100.0 points free.

        The scoped window sits at 98, NOT at 100, on purpose. At 100 the active
        is at-limit and the ordinary escape moves the engine whatever this rule
        says -- a version of this case written that way passes with this
        rule removed, proving nothing. Two points short, the trigger
        is `proactive`, the peer's own reset is ten days out, and the recovery
        ordering says stay: this rule is the only thing that can move it.
        """
        h = EngineHarness(
            temp_home, threshold=90.0, hysteresis_pct=5.0, model="Fable"
        )
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = {
            "five_hour": {"pct": 0.0},
            "seven_day": {"pct": 10.0},
            "scoped": [{"name": "Fable", "pct": 98.0,
                        "resets_at": _iso_at(now + 3 * 3600)}],
        }
        peer = {
            "five_hour": {"pct": 5.0},
            "seven_day": {"pct": 10.0},
            "scoped": [{"name": "Fable", "pct": 92.0,
                        "resets_at": _iso_at(now + 9 * 86400)}],
        }
        outcome = h.tick_with_usage({"1": active, "2": peer})
        assert outcome is TickOutcome.SWITCHED, (
            "the active is two points from its pinned model's weekly wall "
            "and the peer holds eight -- a five-hour-only read calls the "
            f"active healthy and rides it into the wall: {outcome}"
        )
        assert h.active_number() == 2

    def _spent_fleet(self, temp_home, *, lifts_in):
        """Four slots, every one at its 5-hour limit, each lifting when told."""
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        for num, email in enumerate(("a", "b", "c", "d")[: len(lifts_in)], 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        usage = {}
        for num, mins in enumerate(lifts_in, 1):
            row = _usage7(100.0, 60.0)
            row["five_hour"]["resets_at"] = _iso_at(now + mins * 60)
            usage[str(num)] = row
        return h, usage

    def test_a_disabled_active_lands_on_the_peer_that_lifts_first(
        self, temp_home
    ):
        """`disabled-active` admits a spent peer on a RECOVERY argument, so it
        has to rank on one too.

        That trigger is not in `by_recovery_axis`, so the tiered recovery key
        is not used and the escape key is reached with no `escape_label` --
        `-h`, which is 0 for every spent account, leaving sequence order to
        pick. The engine then takes the lowest slot number, which is the exact
        inversion of the rule that admitted it.
        """
        h, usage = self._spent_fleet(temp_home, lifts_in=(60, 50, 10))
        h.switcher.set_account_disabled("1", True)
        outcome = h.tick_with_usage(usage)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3, (
            "slot 3 lifts in ten minutes and slot 2 in fifty; landing on 2 "
            "means the tie fell to slot order on the one trigger whose whole "
            "argument for moving was the return time"
        )

    def test_a_disabled_active_keeps_the_recovery_margin(self, temp_home):
        """THE MARGIN'S ONLY LOAD-BEARING PATH.

        On `at-limit` the ranking loop re-applies the same
        RECOVERY_HYSTERESIS_S test a few lines below, so deleting it from the
        spent guard changes nothing there. `disabled-active` skips that whole
        block, so here the guard's own margin is the only thing standing
        between "lifts first" and a peer four minutes sooner.
        """
        h, usage = self._spent_fleet(temp_home, lifts_in=(60, 56))
        h.switcher.set_account_disabled("1", True)
        assert h.tick_with_usage(usage) is not TickOutcome.SWITCHED, (
            "four minutes is inside RECOVERY_HYSTERESIS_S; taking it trades a "
            "credential rewrite for nothing and re-opens the flap the margin "
            "exists to bound"
        )
        assert h.active_number() == 1

    def test_an_active_that_is_not_about_to_wall_keeps_the_work(
        self, temp_home
    ):
        """THE SCOPING OF THE WALL RULE, which nothing else pins.

        Rule 1 bypasses the recovery hysteresis, so without `about_to_wall`
        it would fire whenever ANY peer can serve -- abandoning an active that
        is back in ten minutes for one that is back in four hours. Deleting
        `about_to_wall` alone passes the rest of this file.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(94.0, 60.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        peer = _usage7(92.0, 60.0)
        peer["five_hour"]["resets_at"] = _iso_at(now + 4 * 3600)
        outcome = h.tick_with_usage({"1": active, "2": peer})
        assert outcome is not TickOutcome.SWITCHED, (
            "the active holds six points and is back in ten minutes; the peer "
            f"holds eight and is back in four hours: {outcome}"
        )
        assert h.active_number() == 1

    def test_being_further_over_a_limit_does_not_outrank_lifting_first(
        self, temp_home
    ):
        """A tie the API is not obliged to give us.

        `utilization` is copied through unclamped, so a spent account can read
        100.5 and score BELOW one at exactly 100.0 on the escape key -- half a
        point, which this module calls noise, deciding against the return time
        it calls the only real question. Ranking spent candidates by reset
        only works if they actually tie, so the score is clamped.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now

        def row(pct5, mins):
            r = _usage7(pct5, 60.0)
            r["five_hour"]["resets_at"] = _iso_at(now + mins * 60)
            return r

        h.switcher.set_account_disabled("1", True)
        outcome = h.tick_with_usage(
            {"1": row(100.0, 60), "2": row(100.0, 50), "3": row(100.5, 10)}
        )
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): slot 3 is half a "
            "point further over its limit and lifts in ten minutes, slot 2 in "
            "fifty -- the half point is not a reason to wait forty more"
        )

    def test_an_unreadable_active_never_admits_a_spent_peer(self, temp_home):
        """`active_headroom is None` is not `active_headroom == 0`.

        On failover there is no measured active to rank a return against, so a
        spent peer must stay refused. This case pins the guard as a WHOLE --
        delete it and this fails -- not any one conjunct: `all_above`
        short-circuits first, but with it neutered the margin still refuses,
        because both recovery values are the 0.0 sentinel outside it. No test
        here can separate the three.
        """
        h, usage = self._spent_fleet(temp_home, lifts_in=(60, 10))
        usage["1"] = None                      # unreadable, not spent
        for _ in range(2):
            assert h.tick_with_usage(usage) is TickOutcome.NO_ACTION
        outcome = h.tick_with_usage(usage)
        assert h.active_number() == 1, (
            "failover took a peer that is itself at its limit: it can serve "
            f"nothing, and nothing measured the active it beat: {outcome}"
        )

    def test_consume_first_does_not_rank_a_disabled_escape_on_the_weekly(
        self, temp_home
    ):
        """The same inversion, one ranking arm over.

        `consume-first` is a preference about which account to burn NEXT, and
        it sat ahead of the escape arm for every trigger but `at-limit`. Once
        the spent guard began admitting candidates on a RECOVERY argument,
        `disabled-active` -- the one trigger that does so without reaching the
        tiered key -- landed here instead, ranked on a weekly reset those
        candidates were never selected for, and took the peer that lifts LAST.

        Its control is `test_a_disabled_active_lands_on_the_peer_that_lifts_first`:
        the same fleet on the default strategy, which chose correctly all along.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        # THE WEEKLY RESETS ARE THE POINT. Without them `reset_ts` is None for
        # every slot, the old key degenerates to `(inf, -0.0)`, and the wrong
        # answer comes from slot order rather than from the weekly axis -- a
        # fixture that a "add a recovery tiebreak to the weekly key" fix would
        # satisfy with the defect fully intact. Slot 2 holds the soonest
        # weekly, so a weekly-only key picks it while it is the peer
        # that lifts last.
        weeklies = {1: 3 * 86400, 2: 1 * 3600, 3: 6 * 86400}
        usage = {}
        for num, mins in enumerate((60, 50, 10), 1):
            row = _usage7(100.0, 60.0, _iso_at(now + weeklies[num]))
            row["five_hour"]["resets_at"] = _iso_at(now + mins * 60)
            usage[str(num)] = row
        h.switcher.set_account_disabled("1", True)
        outcome = h.tick_with_usage(usage)
        assert h.active_number() == 3, (
            f"consume-first landed on {h.active_number()} ({outcome}): slot 3 "
            "lifts in ten minutes and slot 2 in fifty, and the weekly reset "
            "is not why either of them was admitted"
        )

    def test_a_disabled_active_still_honours_consume_first_when_peers_are_healthy(
        self, temp_home
    ):
        """THE OTHER HALF, and the one an over-broad fix quietly costs.

        The spent guard admits on a recovery argument only under `all_above`,
        so that is the state where a candidate can be ranked on an axis it was
        not selected for. Below the threshold a disabled active's peers are
        just healthy accounts, and burning the most perishable weekly quota
        first is exactly what `--strategy consume-first` asks for.

        Excluding the TRIGGER rather than the STATE passes every other test in
        this file while silently dropping that.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        h.switcher.set_account_disabled("1", True)
        usage = {
            "1": _usage7(50.0, 50.0, _iso_at(now + 3 * 86400)),
            "2": _usage7(60.0, 60.0, _iso_at(now + 1 * 3600)),   # 40 pts, weekly in 1h
            "3": _usage7(30.0, 30.0, _iso_at(now + 6 * 86400)),  # 70 pts, weekly in 6d
        }
        outcome = h.tick_with_usage(usage)
        assert h.active_number() == 2, (
            f"landed on {h.active_number()} ({outcome}): slot 2 holds 40 "
            "points whose weekly window perishes in an hour and slot 3 holds "
            "70 with six days left -- consume-first exists to burn the first"
        )

    def test_a_near_limit_peer_does_not_win_the_weekly_arm(self, temp_home):
        """A soonest weekly reset is not a reason to land somewhere unusable.

        `disabled-active` skips the landing-health gate -- every escape does --
        so this arm is the one place a candidate reaches a ranking with no
        admission axis at all. One below-threshold peer is enough to make
        `all_above` False, and the weekly key then hands the tick to whichever
        account's weekly perishes soonest, however little it can serve.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        h.switcher.set_account_disabled("1", True)
        outcome = h.tick_with_usage({
            "1": _usage7(95.0, 95.0, _iso_at(now + 3 * 86400)),   # 5 pts
            "2": _usage7(98.0, 98.0, _iso_at(now + 1 * 3600)),    # 2 pts, weekly in 1h
            "3": _usage7(10.0, 10.0, _iso_at(now + 6 * 86400)),   # 90 pts, weekly in 6d
        })
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): slot 2 holds two "
            "points and slot 3 ninety -- a weekly window perishing in an hour "
            "is worth nothing on an account that cannot serve the tick"
        )

    def test_failover_does_not_escape_onto_a_near_limit_peer(self, temp_home):
        """The same arm, the other trigger that skips every gate.

        `all_above` is always False under failover -- the active is unreadable,
        so `_every_account_above_threshold` refuses -- which is why the state
        condition above cannot reach this. The landing tier can.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        usage = {
            "1": None,                                            # unreadable
            "2": _usage7(98.0, 98.0, _iso_at(now + 1 * 3600)),     # 2 pts
            "3": _usage7(10.0, 10.0, _iso_at(now + 6 * 86400)),    # 90 pts
        }
        for _ in range(2):
            assert h.tick_with_usage(usage) is TickOutcome.NO_ACTION
        outcome = h.tick_with_usage(usage)
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): the active is dead "
            "and this escape took the two-point account because its weekly "
            "perishes soonest"
        )

    def test_the_escape_does_not_land_on_a_peer_that_walls_immediately(
        self, temp_home
    ):
        """An escape ranks a peer under every one of its lines first.

        A peer with fifty points on the very window that blocked us and ONE
        point on its weekly is over its weekly line, so the escape's
        `(over, -lh)` key puts it after a peer holding forty on both. Landing
        on it would wall on the next request, and the following tick would pay
        a second credential swap to correct it.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        outcome = h.tick_with_usage({
            "1": _usage7(100.0, 50.0),   # at-limit on the 5h window
            "2": _usage7(50.0, 99.0),    # 50 on the 5h, ONE point on the 7d
            "3": _usage7(60.0, 60.0),    # 40 points on both
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): slot 2 holds one "
            "point of actual headroom on its weekly window, so the escape "
            "lands somewhere that stops answering immediately"
        )

    def test_a_peer_exactly_at_the_threshold_is_not_a_healthy_landing(
        self, temp_home
    ):
        """The `<` in the landing tier, which nothing else holds.

        The tier has to be the landing gate's complement, and `<=` would put an
        account sitting EXACTLY at the threshold — the one the landing gate
        rejects — in the healthy tier. `pct` is a float straight from the API
        against a round default, so exact equality is ordinary, not a knife
        edge, and the whole suite stays green when the two drift apart.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        h.switcher.set_account_disabled("1", True)
        outcome = h.tick_with_usage({
            "1": _usage7(95.0, 95.0, _iso_at(now + 3 * 86400)),
            "2": _usage7(90.0, 90.0, _iso_at(now + 1 * 3600)),   # EXACTLY at it
            "3": _usage7(10.0, 10.0, _iso_at(now + 6 * 86400)),
        })
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): slot 2 sits exactly "
            "at the threshold, which the landing gate calls unhealthy, so its "
            "sooner weekly must not outrank a peer with ninety points"
        )

    def test_a_perishing_weekly_does_not_beat_being_able_to_serve(
        self, temp_home
    ):
        """Tier 1 of the weekly key, where the escapes have no admission axis.

        Both peers are over the threshold, so neither is a healthy landing and
        the tier cannot separate them -- but two points is under two poll
        intervals of work by this module's own line, and nine "really is
        somewhere to work". A weekly window perishing in an hour is worth
        nothing on the account that cannot spend it.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        h.switcher.set_account_disabled("1", True)
        outcome = h.tick_with_usage({
            "1": _usage7(80.0, 80.0, _iso_at(now + 3 * 86400)),   # 20 pts
            "2": _usage7(98.0, 98.0, _iso_at(now + 1 * 3600)),    # 2 pts, weekly 1h
            "3": _usage7(91.0, 91.0, _iso_at(now + 6 * 86400)),   # 9 pts, weekly 6d
        })
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): slot 2 holds two "
            "points, below the bar this module calls spent, and slot 3 nine"
        )

    def test_a_high_threshold_does_not_make_a_spent_account_a_landing(
        self, temp_home
    ):
        """Servability and landing health are DIFFERENT bars, and above 97
        they disagree.

        "Healthy landing" is `h > 100 - threshold`, and the threshold is the
        user's to set anywhere up to 99.9 -- so above 97 the landing gate
        calls a spent account legal, and asking health first hands the weekly
        to an account with no room to spend it. Ordering the two the other way
        is identical everywhere below 97, where healthy already implies
        servable, so it only ever decides the case the gate gets wrong.
        """
        h = EngineHarness(temp_home, threshold=99.0, hysteresis_pct=1.0,
                          strategy="consume-first")
        for num, email in enumerate(("a", "b", "c"), 1):
            h.seed(num, f"{email}@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        outcome = h.tick_with_usage({
            "1": _usage7(99.5, 99.5, _iso_at(now + 5 * 86400)),   # 0.5 pt
            "2": _usage7(97.1, 97.1, _iso_at(now + 1 * 3600)),    # 2.9 pts, weekly 1h
            "3": _usage7(31.0, 31.0, _iso_at(now + 6 * 86400)),   # 69 pts, weekly 6d
        })
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} ({outcome}): slot 2 clears a "
            "threshold of 99 with 2.9 points, which is under the bar this "
            "module calls spent -- it cannot spend the weekly it is being "
            "chosen for, while slot 3 holds sixty-nine points"
        )

    def test_a_spent_peer_is_refused_even_when_the_servable_one_fails(
        self, temp_home
    ):
        """The spent bar decides ADMISSION, and the ranking cannot stand in.

        Its sibling above pins the same conjunct only through the head of the
        list: the escape key's servability tier sorts the spent peer last, so
        the winner is the same with the bar deleted and the case stops
        discriminating. `_tick_inner` iterates the WHOLE list, so a candidate
        the bar should have excluded is reachable the moment the peer ahead of
        it cannot be freshened -- and it is at 100% on its five-hour window.

        With only the sibling, the suite stays green with the bar deleted:
        a guard nothing kills.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(50.0, 100.0, _iso_at(now + 3 * 86400))
        spent = _usage7(100.0, 50.0)
        spent["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        servable = _usage7(95.0, 95.0)
        h.engine._freshen_target = (
            lambda num, email: "transient" if num == "3" else "ok"
        )
        outcome = h.tick_with_usage(
            {"1": active, "2": spent, "3": servable}
        )
        assert outcome is TickOutcome.ERROR, (
            f"expected the tail to be reached and refused, got {outcome}: "
            "staying put also happens when the ranking is EMPTY, and an empty "
            "ranking never exercises the bar this case exists for"
        )
        assert h.active_number() == 1, (
            f"landed on {h.active_number()} ({outcome}): slot 3 could not be "
            "freshened this tick, and the engine fell through to slot 2, "
            "whose five-hour window is at 100% and can answer nothing"
        )

    @pytest.mark.parametrize(
        "active_pct, peer_pct, moves",
        [
            (97.0, 95.0, False),  # 3 vs 5 points: short of min(2*3, 3+3) = 6
            (97.0, 94.0, True),   # 3 vs 6 points: the margin is met
            (97.5, 95.0, True),   # 2.5 vs 5 points: min(5, 5.5) = 5 is met
        ],
    )
    def test_the_capped_margin_decides_the_band_near_the_wall(
        self, temp_home, active_pct, peer_pct, moves
    ):
        """NO WALL BYPASS: the room margin decides, however near the wall.

        A rule that left an active at 3 points or less for ANY peer that could
        serve (above 3 points), whatever the recovery order, would move sooner.
        With every account over its lines the engine ranks
        by room, and its anti-flap margin is
        `min(2a, a + 3)` points, which upstream measured against ping-pong:
        active 97% (3 points) against a peer at 95% (5 points) holds, and
        the move comes once the active is down to 2.5 or
        the peer is up to 6 points. The peer's 5-hour window resets inside the
        recovery horizon, the shape such a bypass would target.
        """
        h = EngineHarness(temp_home, threshold=90.0, hysteresis_pct=5.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        now = h.clock.now
        active = _usage7(active_pct, 40.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 5 * 60)
        peer = _usage7(peer_pct, 40.0)
        peer["five_hour"]["resets_at"] = _iso_at(now + 3 * 3600)
        outcome = h.tick_with_usage({"1": active, "2": peer})
        if moves:
            assert outcome is TickOutcome.SWITCHED
            assert h.active_number() == 2
        else:
            assert outcome is not TickOutcome.SWITCHED
            assert h.active_number() == 1

    def test_proactive_never_lands_at_or_over_threshold(self, temp_home):
        # threshold 80, hysteresis 15: the candidate at 85% is five points
        # better than the active 90%, but it already sits over the threshold
        # and would re-trigger on the very next tick — blocked. The 79% peer
        # keeps this out of the every-account-above escape, which drops the
        # landing rule, and misses the 15-point margin itself.
        h = EngineHarness(
            temp_home, threshold=80.0, hysteresis_pct=15.0, strategy="best"
        )
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        outcome = h.tick_with_usage({
            "1": _usage(90), "2": _usage(85), "3": _usage(79),
        })
        assert outcome is TickOutcome.BLOCKED
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["no-qualifying-candidate"]

    def test_stable_landing_does_not_switch_back(self, temp_home):
        # Cooldown disabled so only the gate itself prevents flapping: after
        # 99→89 the roles reverse, and the old account (99%) can never beat
        # the new active (89%) — the move is one-way.
        h = EngineHarness(temp_home, cooldown_seconds=0.0, strategy="best")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        usage = {
            "1": {"five_hour": {"pct": 99.0}, "seven_day": {"pct": 24.0}},
            "2": {"five_hour": {"pct": 3.0}, "seven_day": {"pct": 89.0}},
        }
        assert h.tick_with_usage(usage) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(60)
        assert h.tick_with_usage(usage) is TickOutcome.NO_ACTION
        assert h.active_number() == 2
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_mixed_unknown_and_exhausted_is_not_all_exhausted(self, harness):
        # One candidate at its limit, the other unreadable this tick: usage
        # could recover any moment, so no long reset-sleep.
        outcome = harness.tick_with_usage({
            "1": _usage(95),
            "2": _usage(100, "2026-07-03T12:00:00Z"),
            "3": None,
        })
        assert outcome is TickOutcome.BLOCKED
        assert not any(isinstance(e, AllExhaustedEvent) for e in harness.events)
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["no-qualifying-candidate"]
        assert harness.engine._sleep_until_ts is None
        delay = harness.engine._next_delay(outcome)
        assert delay <= 1.1 * harness.settings.interval_seconds

    def test_stale_beyond_trust_blocks_all_exhausted(self, harness):
        # One candidate exhausted on trusted-stale data, the other's data aged
        # past every trust window (no failures, no plan — just overdue): the
        # unknown candidate could be viable, so no long reset-sleep.
        now = harness.clock.now
        reset = "2026-07-05T12:00:00Z"
        outcome = harness.tick_with_entries({
            "1": UsageEntry(last_good=_usage(95), fetched_at=now, age_s=0.0),
            "2": UsageEntry(
                last_good=_usage(100, reset), fetched_at=now - 400, age_s=400.0,
                consecutive_failures=1, trust_extended=True,
            ),
            "3": UsageEntry(last_good=_usage(10), fetched_at=now - 400, age_s=400.0),
        })
        assert outcome is TickOutcome.BLOCKED
        assert not any(isinstance(e, AllExhaustedEvent) for e in harness.events)
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["no-qualifying-candidate"]

    def test_trusted_stale_exhausted_set_still_fires_all_exhausted(self, harness):
        # Every candidate at its limit, known only through trusted-stale data
        # (in failure state) — that is still "known and exhausted".
        now = harness.clock.now
        reset = "2026-07-05T12:00:00Z"
        stale_exhausted = UsageEntry(
            last_good=_usage(100, reset), fetched_at=now - 400, age_s=400.0,
            consecutive_failures=1, trust_extended=True,
        )
        outcome = harness.tick_with_entries({
            "1": UsageEntry(last_good=_usage(95), fetched_at=now, age_s=0.0),
            "2": stale_exhausted,
            "3": stale_exhausted,
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = next(
            e for e in harness.events if isinstance(e, AllExhaustedEvent)
        )
        assert exhausted.earliest_reset_at == reset

    def test_cooldown_suppresses_proactive(self, harness):
        harness.engine._mutate_state(
            lambda s: s.update(lastSwitchAt=harness.clock() - 10)
        )
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(10), "3": _usage(10),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)] == [
            "cooldown"
        ]

    def test_at_limit_bypasses_cooldown(self, harness):
        harness.engine._mutate_state(
            lambda s: s.update(lastSwitchAt=harness.clock() - 10)
        )
        outcome = harness.tick_with_usage({
            "1": _usage(100), "2": _usage(10), "3": _usage(50),
        })
        assert outcome is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "at-limit"
        assert harness.active_number() == 2

    def test_cooldown_expires(self, harness):
        harness.engine._mutate_state(
            lambda s: s.update(lastSwitchAt=harness.clock())
        )
        harness.clock.advance(400)  # past the 300s default cooldown
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(10), "3": _usage(50),
        })
        assert outcome is TickOutcome.SWITCHED

    def test_unknown_active_usage_waits_then_fails_over(self, harness):
        usage = {"1": None, "2": _usage(10), "3": _usage(50)}
        assert harness.tick_with_usage(usage) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(usage) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(usage) is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "failover"
        assert harness.active_number() == 2

    def test_unhealthy_count_survives_a_fresh_engine_per_tick(self, harness):
        # `auto --once` builds a new engine every invocation.
        usage = {"1": None, "2": _usage(10), "3": _usage(50)}
        assert harness.tick_with_usage(usage) is TickOutcome.NO_ACTION
        assert harness.state()["unhealthyTicks"] == 1
        harness.engine = harness._make_engine()
        assert harness.tick_with_usage(usage) is TickOutcome.NO_ACTION
        harness.engine = harness._make_engine()
        assert harness.tick_with_usage(usage) is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_idle_hold_clock_survives_a_fresh_engine_per_tick(self, harness):
        held = {"1": USAGE_TOKEN_EXPIRED, "2": _usage(10), "3": _usage(20)}
        harness.tick_with_usage(held)
        harness.clock.advance(IDLE_HOLD_MAX_S + 1)
        harness.engine = harness._make_engine()
        assert harness.tick_with_usage(held) is TickOutcome.NO_ACTION
        assert harness.state()["unhealthyTicks"] == 1
        assert not any(
            isinstance(e, NoSwitchEvent) and e.reason == "active-idle"
            for e in harness.events[-2:]
        )

    def test_persisted_count_ignored_for_another_account_or_stale_tick(self, harness):
        unknown = {"1": None, "2": _usage(10), "3": _usage(50)}
        harness.tick_with_usage(unknown)
        harness.tick_with_usage(unknown)
        assert harness.state()["unhealthyTicks"] == 2
        harness.clock.advance(2 * IDLE_HOLD_MAX_S + 1)
        harness.engine = harness._make_engine()
        assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.state()["unhealthyTicks"] == 1
        harness.engine._mutate_state(lambda s: s.update(healthAccount="2"))
        harness.engine = harness._make_engine()
        assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.state()["unhealthyTicks"] == 1

    @pytest.mark.parametrize(
        "settle", [LoginRestoreOutcome.RESTORED, LoginRestoreOutcome.WAITING]
    )
    def test_a_settle_tick_on_a_fresh_engine_keeps_the_persisted_counters(
        self, harness, settle
    ):
        # The settle gate returns before the reseed, so a fresh engine has
        # no health account yet and must not persist its empty counters.
        unknown = {"1": None, "2": _usage(10), "3": _usage(50)}
        harness.tick_with_usage(unknown)
        before = harness.state()
        assert before["unhealthyTicks"] == 1
        harness.engine = harness._make_engine()
        with patch.object(
            harness.engine, "_settle_or_arm_wait", return_value=settle
        ):
            assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.state() == before

    def test_count_built_on_one_account_is_not_saved_under_the_next(self, harness):
        unknown = {"1": None, "2": None, "3": _usage(50)}
        harness.tick_with_usage(unknown)
        harness.tick_with_usage(unknown)
        assert harness.state()["unhealthyTicks"] == 2
        # Same engine, active account changes from 1 to 2 (e.g. by hand).
        harness.make_live("b@example.com", 2)
        assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        state = harness.state()
        assert state["healthAccount"] == "2"
        assert state["unhealthyTicks"] == 1
        harness.engine = harness._make_engine()
        assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.state()["unhealthyTicks"] == 2

    def test_no_active_tick_keeps_the_health_context(self, harness):
        unknown = {"1": None, "2": _usage(10), "3": _usage(50)}
        harness.tick_with_usage(unknown)
        harness.tick_with_usage(unknown)
        with patch.object(
            harness.switcher, "current_account_number", return_value=None
        ):
            harness.tick_with_usage(unknown)
        assert harness.engine._health_account == "1"
        assert harness.tick_with_usage(unknown) is TickOutcome.SWITCHED

    def test_dry_run_loop_reaches_would_failover_on_unknown_usage(self, harness):
        harness.engine = harness._make_engine(dry_run=True)
        unknown = {"1": None, "2": _usage(10), "3": _usage(50)}
        for _ in range(2):
            assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(unknown) is TickOutcome.SWITCHED
        assert harness.active_number() == 1
        assert "unhealthyTicks" not in harness.state()

    def test_dry_run_idle_hold_clock_survives_ticks(self, harness):
        harness.engine = harness._make_engine(dry_run=True)
        held = {"1": USAGE_TOKEN_EXPIRED, "2": _usage(10), "3": _usage(20)}
        harness.tick_with_usage(held)
        harness.clock.advance(IDLE_HOLD_MAX_S + 1)
        assert harness.tick_with_usage(held) is TickOutcome.NO_ACTION
        assert not any(
            isinstance(e, NoSwitchEvent) and e.reason == "active-idle"
            for e in harness.events[-2:]
        )

    def test_loop_progress_survives_a_long_gap_between_ticks(self, harness):
        unknown = {"1": None, "2": _usage(10), "3": _usage(50)}
        harness.tick_with_usage(unknown)
        harness.tick_with_usage(unknown)
        harness.clock.advance(3 * IDLE_HOLD_MAX_S)
        assert harness.tick_with_usage(unknown) is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_healthy_reading_clears_persisted_counters(self, harness):
        harness.tick_with_usage({"1": None, "2": _usage(10), "3": _usage(10)})
        harness.tick_with_usage({"1": _usage(50), "2": _usage(10), "3": _usage(10)})
        state = harness.state()
        assert "unhealthyTicks" not in state
        assert "idleHoldSince" not in state

    def test_known_active_usage_resets_unhealthy_counter(self, harness):
        unknown = {"1": None, "2": _usage(10), "3": _usage(10)}
        healthy = {"1": _usage(50), "2": _usage(10), "3": _usage(10)}
        harness.tick_with_usage(unknown)
        harness.tick_with_usage(unknown)
        harness.tick_with_usage(healthy)  # resets the counter
        assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.active_number() == 1

    def test_all_candidates_unknown_is_no_comparison(self, harness):
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": None, "3": None,
        })
        assert outcome is TickOutcome.BLOCKED
        assert [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)] == [
            "no-comparison"
        ]

    def test_tie_resolves_to_earliest_slot(self, harness):
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(30), "3": _usage(30),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_candidate_not_better_than_active_is_skipped(self, harness):
        # Active 91% used (9 headroom); candidates worse or equal → exhausted.
        outcome = harness.tick_with_usage({
            "1": _usage(91), "2": _usage(95), "3": _usage(99),
        })
        assert outcome is TickOutcome.BLOCKED
        assert harness.active_number() == 1

    def test_at_limit_escapes_hysteresis_bar(self, harness):
        # Active hard at 100%; the only room anywhere is a candidate at 85%,
        # which the proactive hysteresis bar (<=80%) would reject. At-limit is
        # an escape: any account with real headroom beats a blocked one.
        outcome = harness.tick_with_usage({
            "1": _usage(100), "2": _usage(85), "3": _usage(97),
        })
        assert outcome is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "at-limit"
        assert harness.active_number() == 2

    def test_at_limit_never_targets_another_at_limit_account(self, harness):
        outcome = harness.tick_with_usage({
            "1": _usage(100), "2": _usage(100), "3": _usage(100),
        })
        assert outcome is TickOutcome.BLOCKED
        assert harness.active_number() == 1

    def test_failover_ignores_hysteresis_bar(self, harness):
        # Active usage unreadable (auth likely dead); the only candidate with
        # room sits above the hysteresis bar — failover takes it anyway.
        usage = {"1": None, "2": _usage(85), "3": _usage(100)}
        harness.tick_with_usage(usage)
        harness.tick_with_usage(usage)
        outcome = harness.tick_with_usage(usage)
        assert outcome is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "failover"
        assert harness.active_number() == 2

    def test_unmanaged_live_login_is_never_touched(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        # The user logged in with an account cswap doesn't manage.
        h.make_live("stranger@example.com", 9)
        live_before = (temp_home / ".claude" / ".credentials.json").read_text()
        outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})
        assert outcome is TickOutcome.NO_ACTION
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["unmanaged-active-account"]
        assert (temp_home / ".claude" / ".credentials.json").read_text() == live_before

    def test_relabelled_config_does_not_change_which_account_is_judged(
        self, temp_home
    ):
        """#489: another host rewrote the config to name account 1 while the
        login is still account 2's. Account 2 is the one being used up, so it
        is the one judged and left, for the account the config names."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("b@example.com", 2)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "a@example.com", "accountUuid": "uuid-1"},
        }))
        assert h.switcher.current_account_number() == "2"
        outcome = h.tick_with_usage(
            {"1": _usage(10), "2": _usage(95), "3": _usage(50)}
        )
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 1
        assert h.state()["lastSwitchFrom"] == 2
        assert h.switcher.current_account_number() == "1"

    def test_login_of_no_managed_account_is_never_touched_under_a_managed_name(
        self, temp_home
    ):
        """The config names account 1, but the login's own ids are no
        managed account's: it is left alone like any login cswap does not
        manage."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 9)
        live_before = (temp_home / ".claude" / ".credentials.json").read_text()
        outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})
        assert outcome is TickOutcome.NO_ACTION
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["unmanaged-active-account"]
        assert (temp_home / ".claude" / ".credentials.json").read_text() == live_before

    def test_all_exhausted_carries_earliest_reset(self, harness):
        # A PEER HOLDS THE EARLIEST, or this cannot tell the announcement from
        # the active's own reset. It stays BLOCKED because that peer is only
        # three minutes sooner: taking the wall on the account that lifts first
        # needs RECOVERY_HYSTERESIS_S of daylight, and three minutes is inside
        # it. Both facts are load-bearing — with the active earliest, a mutant
        # announcing "the first blocked account" survives.
        outcome = harness.tick_with_usage({
            "1": _usage(100, "2026-07-03T11:00:00Z"),
            "2": _usage(100, "2026-07-03T10:57:00Z"),
            "3": _usage(100, "2026-07-03T12:00:00Z"),
        })
        assert outcome is TickOutcome.BLOCKED
        event = next(e for e in harness.events if isinstance(e, AllExhaustedEvent))
        assert event.earliest_reset_at == "2026-07-03T10:57:00Z"
        assert harness.engine._sleep_until_ts is not None
        # The other arm of `deliberate_wait`. Every peer here is at its limit,
        # so this IS the exhausted fleet -- and nothing else in the suite reads
        # the flag as False, which would let a real exhaustion be relabelled.
        assert event.deliberate_wait is False
        assert "all accounts exhausted" in event.human()

    def test_a_reset_already_past_is_not_provable_either(self, harness):
        """The `usable_at <= now` half, which nothing reads the flag for.

        Its sibling below puts the SAME past reset on all three accounts, so
        `earliest` is None whatever the flag says and the value is never
        consulted. Mixed -- one account already past, the others hours out --
        the two halves separate: a past reset means that account could return
        at any moment, so the fleet is no more provable than one with no reset
        at all, and announcing the next account's is a claim over it.
        """
        from datetime import datetime, timezone

        def _at(offset):
            return (
                datetime.fromtimestamp(harness.clock.now + offset, tz=timezone.utc)
                .isoformat().replace("+00:00", "Z")
            )

        outcome = harness.tick_with_usage({
            "1": _usage(100, _at(-60)),
            "2": _usage(100, _at(2 * 3600)),
            "3": _usage(100, _at(3 * 3600)),
        })
        assert outcome is TickOutcome.BLOCKED
        event = next(e for e in harness.events if isinstance(e, AllExhaustedEvent))
        assert event.earliest_reset_at is None, (
            f"announced {event.earliest_reset_at!r} while account 1's reset has "
            "already passed — it can return at any moment and nothing measured it"
        )
        assert harness.engine._sleep_until_ts is None, (
            "the sleep armed toward a later account's reset over one that is "
            "already due"
        )
        assert harness.engine._next_delay(outcome) == NO_RESET_FALLBACK_S

    @pytest.mark.parametrize("offset", [-60.0, 0.0])
    def test_all_exhausted_ignores_non_future_reset(self, harness, offset):
        from datetime import datetime, timezone

        reset = (
            datetime.fromtimestamp(harness.clock.now + offset, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        outcome = harness.tick_with_usage({
            "1": _usage(100, reset),
            "2": _usage(100, reset),
            "3": _usage(100, reset),
        })
        assert outcome is TickOutcome.BLOCKED
        event = next(e for e in harness.events if isinstance(e, AllExhaustedEvent))
        assert event.earliest_reset_at is None
        assert harness.engine._sleep_until_ts is None
        assert harness.engine._next_delay(outcome) == NO_RESET_FALLBACK_S


class TestAtLimitWallMarkOverridesTheActiveReading:
    """Rule 2: `UsageStore.mark_at_limit`'s wall mark makes
    `decision_value()` report the active account full for decisions
    regardless of a fresh poll, so autoswitch does not hold it as healthy --
    proven through the real tick (`entry.decision_value()` is what the
    engine actually reads), not a hand-rolled usage check."""

    def test_walled_active_is_left_despite_a_healthy_fresh_poll(self, harness):
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        now = harness.clock.now
        entries = {
            "1": UsageEntry(
                last_good=_usage(58.0), fetched_at=now, age_s=0.0, walled=True
            ),
            "2": _entry_for(_usage(10.0), now),
            "3": _entry_for(_usage(20.0), now),
        }
        outcome = harness.tick_with_entries(entries)
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() != 1
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "at-limit"

    def test_the_same_active_fresh_with_no_mark_is_held(self, harness):
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        outcome = harness.tick_with_usage({
            "1": _usage(58.0), "2": _usage(10.0), "3": _usage(20.0),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_a_marked_peer_is_taken_once_a_later_fetch_contradicts_the_mark(
        self, harness, no_usage_fetch
    ):
        from claude_swap.usage_store import CLAIM_TTL_S

        store = harness.switcher._usage_store
        emails = {"1": "a@example.com", "2": "b@example.com", "3": "c@example.com"}
        ident = {num: (email, "") for num, email in emails.items()}

        def fetch(num, pct):
            claims = store.claim([num], ident)
            store.record(
                {num: FetchRecord(usage=_usage(pct))}, ident, claims=claims
            )

        for num, pct in (("1", 95.0), ("2", 10.0), ("3", 100.0)):
            fetch(num, pct)
        store.mark_at_limit("2", ident, account_uuid="uuid-2")
        harness.clock.advance(1.0)
        harness.engine.tick()
        assert harness.active_number() == 1

        harness.clock.advance(CLAIM_TTL_S)
        fetch("2", 10.0)
        assert harness.engine.tick() is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_a_straggler_429_across_a_roll_does_not_strand_the_active_account(
        self, temp_home
    ):
        """One host: the pin relayed a 429 on active slot 8 that arrived 0.6 s
        after its stored 5h reset (a straggler past the roll). The mark ran the 5h
        fallback, outlived the roll by hours, and the next tick moved to
        7 (7d full) and declared "all accounts exhausted" while 8 read 6%.
        Driven through the real `mark_at_limit` and store, then the engine's
        own wake instant (reset + RESET_SLACK_S). Slots 6 and 11 are disabled.
        """
        h = EngineHarness(temp_home, strategy="best")
        for n in range(1, 12):
            h.seed(n, f"acct{n}@example.com")
        h.switcher.set_account_disabled("6", True)
        h.switcher.set_account_disabled("11", True)
        h.make_live("acct8@example.com", 8)
        h.set_active(8)
        store = h.switcher._usage_store
        ident = {str(n): (f"acct{n}@example.com", "") for n in range(1, 12)}

        reset = h.clock.now - 0.6
        pre_roll = {
            "five_hour": {"pct": 100.0, "resets_at": _iso_at(reset)},
            "seven_day": {"pct": 54.0},
        }
        store.record({"8": FetchRecord(usage=pre_roll)}, ident)
        store.mark_at_limit("8", ident, ("all",), account_uuid="uuid-8")

        h.clock.now = reset + poll_policy.RESET_SLACK_S
        now = h.clock.now
        fleet = {
            str(n): _usage7(0.0, 100.0, _iso_at(now + 4 * 3600 * (1 if n == 7 else 30)))
            for n in (1, 2, 3, 4, 5, 7, 9, 10)
        }
        fleet["8"] = {
            "five_hour": {"pct": 6.0, "resets_at": _iso_at(reset + 5 * 3600)},
            "seven_day": {"pct": 54.0},
        }
        store.record({n: FetchRecord(usage=u) for n, u in fleet.items()}, ident)

        assert h.tick_with_entries(store.entries(ident, ("all",))) is (
            TickOutcome.NO_ACTION
        )
        assert h.active_number() == 8
        assert not [
            e for e in h.events if isinstance(e, (SwitchEvent, AllExhaustedEvent))
        ]


class TestIdleHold:
    """Active token expired while Claude Code owns it → hold, don't fail over."""

    _HELD = {"1": USAGE_TOKEN_EXPIRED, "2": _usage(10), "3": _usage(20)}

    def test_token_expired_holds_instead_of_failover(self, harness):
        for _ in range(6):  # far past unhealthy_ticks (3)
            assert harness.tick_with_usage(self._HELD) is TickOutcome.NO_ACTION
            harness.clock.advance(60)
        assert harness.active_number() == 1
        assert not any(isinstance(e, SwitchEvent) for e in harness.events)
        reasons = {e.reason for e in harness.events if isinstance(e, NoSwitchEvent)}
        assert reasons == {"active-idle"}
        assert harness.engine._unhealthy_ticks == 0

    def test_idle_hold_slows_cadence(self, harness):
        outcome = harness.tick_with_usage(self._HELD)
        assert outcome is TickOutcome.NO_ACTION
        assert harness.engine._next_delay(outcome) >= NO_RESET_FALLBACK_S

    def test_idle_hold_cap_escalates_to_failover(self, harness):
        assert harness.tick_with_usage(self._HELD) is TickOutcome.NO_ACTION
        harness.clock.advance(IDLE_HOLD_MAX_S + 1)
        # Past the cap the sentinel counts as unhealthy again → failover after
        # unhealthy_ticks (3) consecutive ticks.
        assert harness.tick_with_usage(self._HELD) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(self._HELD) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(self._HELD) is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "failover"

    def test_recovery_resets_the_hold_clock(self, harness):
        healthy = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        harness.tick_with_usage(self._HELD)
        harness.clock.advance(IDLE_HOLD_MAX_S - 60)
        harness.tick_with_usage(healthy)  # user came back; token refreshed
        harness.clock.advance(120)
        # New expiry long after: the hold clock restarted, so still held.
        assert harness.tick_with_usage(self._HELD) is TickOutcome.NO_ACTION
        assert harness.engine._unhealthy_ticks == 0
        assert harness.active_number() == 1

    def test_plain_fetch_failure_still_counts_unhealthy(self, harness):
        # A None (network failure / dead creds) is NOT the idle sentinel:
        # unhealthy counting and the hold clock reset both apply.
        harness.tick_with_usage(self._HELD)
        unknown = {"1": None, "2": _usage(10), "3": _usage(20)}
        assert harness.tick_with_usage(unknown) is TickOutcome.NO_ACTION
        assert harness.engine._unhealthy_ticks == 1
        assert harness.engine._idle_hold_since is None

    @staticmethod
    def _expired_entries(last_error, backoff_until=None):
        return {
            "1": UsageEntry(
                sentinel=USAGE_TOKEN_EXPIRED,
                last_error=last_error,
                backoff_until=backoff_until,
                consecutive_failures=3,
            ),
            "2": UsageEntry(last_good=_usage(10), fetched_at=0.0, age_s=0.0),
            "3": UsageEntry(last_good=_usage(20), fetched_at=0.0, age_s=0.0),
        }

    @classmethod
    def _outage(cls, harness):
        # An outage keeps retrying, so each failure record pushes backoff_until.
        return cls._expired_entries("network", harness.clock.now)

    def test_backoff_cap_is_inside_the_network_hold_window(self):
        from claude_swap.usage_store import BACKOFF_CAP_S

        assert BACKOFF_CAP_S < IDLE_HOLD_MAX_S

    def test_network_cause_keeps_holding_past_the_cap(self, harness, caplog):
        """A refresh that failed for lack of network is not a dead token:
        no unhealthy count, no dead-token line, the cause named once."""
        with caplog.at_level("INFO", logger="claude-swap"):
            harness.tick_with_entries(self._outage(harness))
            harness.clock.advance(IDLE_HOLD_MAX_S + 1)
            for _ in range(5):
                outcome = harness.tick_with_entries(self._outage(harness))
                assert outcome is TickOutcome.NO_ACTION
                harness.clock.advance(60)
        assert harness.engine._unhealthy_ticks == 0
        assert harness.active_number() == 1
        text = [r.getMessage() for r in caplog.records]
        assert not any("dead refresh token" in t for t in text)
        assert sum("network" in t for t in text) == 1

    def test_network_line_returns_for_a_new_outage(self, harness, caplog):
        healthy = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        with caplog.at_level("INFO", logger="claude-swap"):
            harness.tick_with_entries(self._outage(harness))
            harness.clock.advance(IDLE_HOLD_MAX_S + 1)
            harness.tick_with_entries(self._outage(harness))
            harness.tick_with_usage(healthy)
            harness.tick_with_entries(self._outage(harness))
            harness.clock.advance(IDLE_HOLD_MAX_S + 1)
            harness.tick_with_entries(self._outage(harness))
        text = [r.getMessage() for r in caplog.records]
        assert sum("network" in t for t in text) == 2

    def test_stale_network_mark_past_the_cap_counts_and_logs(
        self, harness, caplog
    ):
        """The network is back and the refresh stays deferred: the old mark
        must not hold for ever."""
        store = harness.switcher._usage_store
        identities = {"1": ("a@example.com", "")}
        # Before expiry the usage fetch failed for lack of network.
        claims = store.reserve(["1"], identities, respect_plans=False)
        store.record({"1": FetchRecord(error="network")}, identities, claims)
        first = store.entries(identities)["1"]
        harness.tick_with_entries({
            **self._expired_entries("network"),
            "1": replace(first, sentinel=USAGE_TOKEN_EXPIRED),
        })
        # Past the failure's own backoff and the hold cap.
        harness.clock.advance(IDLE_HOLD_MAX_S + BACKOFF_CAP_S + 1)
        # The network is back; the refresh defers each pass (reserve stamps
        # lastAttemptAt, the sentinel record leaves lastError alone).
        claims = store.reserve(["1"], identities, respect_plans=False)
        store.record(
            {"1": FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)},
            identities,
            claims,
        )
        entry = store.entries(identities)["1"]
        assert entry.last_error == "network"
        entry = replace(entry, sentinel=USAGE_TOKEN_EXPIRED)
        entries = self._expired_entries("network")
        entries["1"] = entry
        with caplog.at_level("WARNING", logger="claude-swap"):
            assert harness.tick_with_entries(entries) is TickOutcome.NO_ACTION
        assert harness.engine._unhealthy_ticks == 1
        assert any(
            "dead refresh token" in r.getMessage() for r in caplog.records
        )

    def test_deferred_ticks_do_not_stretch_the_grace_past_the_failure(
        self, harness, caplog
    ):
        """One network failure, then deferred passes every minute: the hold
        ends IDLE_HOLD_MAX_S after the failure's backoff_until, not after a
        second window counted from the last tick."""
        store = harness.switcher._usage_store
        identities = {"1": ("a@example.com", "")}
        claims = store.reserve(["1"], identities, respect_plans=False)
        store.record({"1": FetchRecord(error="network")}, identities, claims)
        backoff_until = store.entries(identities)["1"].backoff_until
        deadline = backoff_until + IDLE_HOLD_MAX_S

        def deferred_tick():
            claims = store.reserve(["1"], identities, respect_plans=False)
            store.record(
                {"1": FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)},
                identities,
                claims,
            )
            entries = self._expired_entries("network")
            entries["1"] = replace(
                store.entries(identities)["1"], sentinel=USAGE_TOKEN_EXPIRED
            )
            return harness.tick_with_entries(entries)

        with caplog.at_level("INFO", logger="claude-swap"):
            assert deferred_tick() is TickOutcome.NO_ACTION
            while harness.clock.now + 60 <= deadline:
                harness.clock.advance(60)
                assert deferred_tick() is TickOutcome.NO_ACTION
                assert harness.engine._unhealthy_ticks == 0
            harness.clock.advance(deadline - harness.clock.now + 1)
            assert deferred_tick() is TickOutcome.NO_ACTION
        assert harness.engine._unhealthy_ticks == 1
        assert any(
            "dead refresh token" in r.getMessage() for r in caplog.records
        )

    def test_network_hold_restarts_the_grace_clock(self, harness):
        harness.tick_with_entries(self._outage(harness))
        harness.clock.advance(IDLE_HOLD_MAX_S + 1)
        harness.tick_with_entries(self._outage(harness))
        # The network returns and the failure is of another kind: the full
        # grace applies from here, not from the start of the outage.
        harness.clock.advance(60)
        assert harness.tick_with_entries(
            self._expired_entries("refresh-failed", harness.clock.now)
        ) is TickOutcome.NO_ACTION
        assert harness.engine._unhealthy_ticks == 0

    def test_network_line_once_when_ticks_alternate_with_unknown(
        self, harness, caplog
    ):
        unknown = {"1": None, "2": _usage(10), "3": _usage(20)}
        with caplog.at_level("INFO", logger="claude-swap"):
            for _ in range(3):
                harness.tick_with_entries(self._outage(harness))
                harness.tick_with_usage(unknown)
        text = [r.getMessage() for r in caplog.records]
        assert sum("network" in t for t in text) == 1

    def test_network_hold_detail_names_the_network(self, harness):
        harness.tick_with_entries(self._outage(harness))
        detail = harness.events[-1].detail
        assert "network" in detail
        assert "idle" not in detail

    def test_dead_grant_past_the_cap_still_counts_and_logs(self, harness, caplog):
        entries = self._expired_entries("invalid_grant")
        with caplog.at_level("INFO", logger="claude-swap"):
            harness.tick_with_entries(entries)
            harness.clock.advance(IDLE_HOLD_MAX_S + 1)
            harness.tick_with_entries(entries)
        assert harness.engine._unhealthy_ticks == 1
        assert any(
            "dead refresh token" in r.getMessage() for r in caplog.records
        )

    def test_foreign_credential_sentinel_fails_over_instead_of_holding(
        self, harness
    ):
        """The foreign sentinel (live credential proven to be another
        account's) must NOT idle-hold like TOKEN_EXPIRED: holding preserves
        the drift, while the failover switch stashes the foreign credential
        and restores the slot's backup — the switch IS the repair."""
        foreign = {
            "1": USAGE_FOREIGN_CREDENTIAL, "2": _usage(10), "3": _usage(20),
        }
        assert harness.tick_with_usage(foreign) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(foreign) is TickOutcome.NO_ACTION
        assert harness.tick_with_usage(foreign) is TickOutcome.SWITCHED
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "failover"
        assert harness.engine._idle_hold_since is None


class TestAdaptiveScheduler:
    """End-to-end through the real store: O(1) baseline, escalations,
    skip-to-reset, movement-based cadence."""

    @pytest.fixture(autouse=True)
    def _no_profile_probe(self):
        """Collect passes whose active credential drifted from the slot
        backup probe the profile oracle before resyncing — unpatched, a real
        HTTP call. "Probe failed" (resync skipped) is inert for scheduler
        behavior."""
        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=None
        ):
            yield

    def _harness(self, temp_home, monkeypatch, accounts=3, **settings_kwargs):
        monkeypatch.setattr("claude_swap.switcher._FETCH_STAGGER_S", 0)
        h = EngineHarness(temp_home, **settings_kwargs)
        emails = ["a@example.com", "b@example.com", "c@example.com"]
        for num in range(1, accounts + 1):
            h.seed(num, emails[num - 1])
        h.make_live("a@example.com", 1)
        monkeypatch.setattr(h.switcher, "_live_session_pids", lambda *a: [])
        return h

    @staticmethod
    def _counting_fetch(counts, usage_by_num, errors_by_num=None):
        def fake(num, email, creds, is_active=False, persist_credentials=None,
                 **kwargs):
            counts[num] = counts.get(num, 0) + 1
            error = (errors_by_num or {}).get(num)
            if error:
                return oauth.UsageOutcome(None, error=error)
            value = usage_by_num.get(num)
            return oauth.UsageOutcome(dict(value) if value else None)
        return fake

    def _tick(self, h, counts, usage_by_num, errors_by_num=None):
        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            side_effect=self._counting_fetch(counts, usage_by_num, errors_by_num),
        ):
            return h.engine.tick()

    def test_baseline_fetches_active_plus_every_due_candidate(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        usage = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        # t0: active (never fetched) + EVERY due candidate. One per tick left
        # the rest "usage unreadable" in the ranking while they queued.
        self._tick(h, counts, usage)
        assert counts == {"1": 1, "2": 1, "3": 1}
        # t60, t120: nobody due: everyone served from the store.
        for _ in range(2):
            h.clock.advance(60)
            self._tick(h, counts, usage)
        assert counts == {"1": 1, "2": 1, "3": 1}
        # t180: the active account's plan comes due.
        h.clock.advance(60)
        self._tick(h, counts, usage)
        assert counts == {"1": 2, "2": 1, "3": 1}

    def test_candidate_in_backoff_is_not_fetched_with_the_due_ones(
        self, temp_home, monkeypatch
    ):
        from claude_swap.usage_store import FetchRecord

        h = self._harness(temp_home, monkeypatch)
        h.switcher._usage_store.record(
            {"3": FetchRecord(error="http-429", retry_after_s=600.0)},
            {"3": ("c@example.com", "")},
        )
        counts: dict[str, int] = {}
        self._tick(h, counts, {"1": _usage(50), "2": _usage(10)})
        assert counts == {"1": 1, "2": 1}

    def test_near_threshold_escalates_to_full_refresh(self, temp_home, monkeypatch):
        # threshold 90, margin 15 → active at 80% is within the escalation band.
        h = self._harness(temp_home, monkeypatch)
        counts: dict[str, int] = {}
        outcome = self._tick(
            h, counts, {"1": _usage(80), "2": _usage(10), "3": _usage(20)}
        )
        assert outcome is TickOutcome.NO_ACTION  # still below the threshold
        assert counts == {"1": 1, "2": 1, "3": 1}  # but everyone got refreshed

    def test_active_unknown_escalates_before_failover(self, temp_home, monkeypatch):
        h = self._harness(temp_home, monkeypatch, unhealthy_ticks=1)
        counts: dict[str, int] = {}
        outcome = self._tick(
            h, counts,
            {"2": _usage(10), "3": _usage(50)},
            errors_by_num={"1": "timeout"},
        )
        # Candidate data was refreshed in the same tick the failover ran on.
        assert counts == {"1": 1, "2": 1, "3": 1}
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_active_cadence_floor_and_decay(self, temp_home, monkeypatch):
        # The active account polls at MIN_INTERVAL_S first; unmoved usage
        # decays the interval ×1.5 toward ACTIVE_MAX_INTERVAL_S.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(10), "2": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)  # never-fetched → fetched
        assert counts["1"] == 1
        for _ in range(2):  # ages 60s and 120s — inside the 180s floor
            h.clock.advance(60)
            self._tick(h, counts, usage)
        assert counts["1"] == 1
        h.clock.advance(60)  # age 180s → due again
        self._tick(h, counts, usage)
        assert counts["1"] == 2
        # Unmoved → interval decayed to 270s: not due at +240, due at +300.
        h.clock.advance(240)
        self._tick(h, counts, usage)
        assert counts["1"] == 2
        h.clock.advance(60)
        self._tick(h, counts, usage)
        assert counts["1"] == 3

    def test_urgent_cadence_when_burning_near_the_band(self, temp_home, monkeypatch):
        # Active moving inside the escalation band → 60s urgent cadence, so
        # a threshold crossing is seen within a minute of the previous poll.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(70), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        usage["1"] = _usage(80)  # burning: +10 pts, now inside the band
        h.clock.advance(180)
        self._tick(h, counts, usage)  # movement + in band → urgent plan
        assert counts["1"] == 2
        usage["1"] = _usage(84)
        h.clock.advance(60)
        self._tick(h, counts, usage)  # urgent plan due after only 60s
        assert counts["1"] == 3

    def test_in_band_without_movement_keeps_the_floor(self, temp_home, monkeypatch):
        # In the escalation band but not burning: no urgency — the normal
        # 180s floor applies (escalation keeps candidates fresh; it must not
        # re-fetch a fresh, unmoving active every tick).
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(80), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        for _ in range(2):
            h.clock.advance(60)
            self._tick(h, counts, usage)
        assert counts["1"] == 1  # not due inside the floor
        h.clock.advance(60)
        self._tick(h, counts, usage)
        assert counts["1"] == 2

    def test_urgent_band_follows_the_threshold(self, temp_home, monkeypatch):
        # The urgent band is distance-to-threshold, not absolute pct: with
        # threshold 50 (band edge 35), movement at 40% engages the urgent
        # cadence that the default threshold would ignore.
        h = self._harness(temp_home, monkeypatch, accounts=2, threshold=50)
        usage = {"1": _usage(30), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        usage["1"] = _usage(40)
        h.clock.advance(180)
        self._tick(h, counts, usage)  # movement inside the 35..50 band
        assert counts["1"] == 2
        usage["1"] = _usage(44)
        h.clock.advance(60)
        self._tick(h, counts, usage)  # urgent plan due after only 60s
        assert counts["1"] == 3

    def test_stale_candidate_plan_never_gates_the_active(
        self, temp_home, monkeypatch
    ):
        # Role change outside a cswap switch (e.g. manual login): the active
        # slot can carry a plan written while it was an idle candidate, up to
        # 600s out. The ACTIVE_MAX_INTERVAL_S age cap overrides it.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        h.switcher._usage_store.set_poll_plan(
            {"1": (h.clock.now + 600.0, 600.0)}, {"1": ("a@example.com", "")}
        )
        h.clock.advance(240)  # inside the bogus plan, under the age cap
        self._tick(h, counts, usage)
        assert counts["1"] == 1
        h.clock.advance(120)  # age 360 ≥ ACTIVE_MAX_INTERVAL_S
        self._tick(h, counts, usage)
        assert counts["1"] == 2

    def test_post_switch_defer_window_still_fetches_a_stale_active(
        self, temp_home, monkeypatch
    ):
        # poll_policy.POST_SWITCH_REPLAN_DEFER_S holds an on-demand caller
        # (statusline's `cswap list`) off the just-switched-to slot for 30s
        # so a free header reading gets a chance to land first — but the
        # engine's own tick must not honor that same deferral when the
        # slot's reading was ALREADY older than ACTIVE_MAX_INTERVAL_S at
        # switch time: the rule (a reading past its floor never gates
        # the active as healthy) holds inside the window too.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(20)}
        counts: dict[str, int] = {}
        ident1 = {"1": ("a@example.com", "")}
        ident2 = {"2": ("b@example.com", "")}
        store = h.switcher._usage_store

        # "1" carries a reading and plan shaped like an idle candidate right
        # before the switch this test is about to simulate: measured 660s
        # ago, with the wide candidate-style plan (up to 600s out) that
        # comes with never having been the active slot.
        old_store = UsageStore(store.path.parent, clock=lambda: h.clock.now - 660.0)
        old_store.record({"1": FetchRecord(usage=usage["1"])}, ident1)
        store.set_poll_plan({"1": (h.clock.now + 600.0, 600.0)}, ident1)
        # "2" is fresh and parked far out, so this tick's only due-ness
        # signal is "1"'s — otherwise the candidate's own decay would
        # confound the assertion.
        store.record(
            {"2": FetchRecord(usage=usage["2"])},
            ident2,
            plans={"2": (h.clock.now + 900.0, 500.0)},
        )

        h.switcher._replan_new_active("1", "a@example.com", "")
        entry = store.entries(ident1)["1"]
        assert entry.next_poll_at > h.clock.now  # inside the deferred window
        assert entry.age_s == pytest.approx(660.0)

        # An on-demand caller inside the window still respects the deferral
        # (the measured extra statusline attempt this window exists to stop).
        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            side_effect=self._counting_fetch(counts, usage),
        ):
            h.switcher.usage_entries_by_account(fetch=None)
        assert counts.get("1", 0) == 0

        h.clock.advance(10)  # 10s into the 30s window
        outcome = self._tick(h, counts, usage)
        assert counts.get("1", 0) == 1  # the engine fetched the stale active
        assert counts.get("2", 0) == 0  # not escalated: the parked candidate untouched
        assert outcome is TickOutcome.NO_ACTION

    def test_header_reading_does_not_retrigger_stale_active_plan(
        self, temp_home, monkeypatch
    ):
        # `record_header_reading` pushes `nextPollAt` out to `lastAttemptAt +
        # CANDIDATE_MAX_INTERVAL_S` the same way `_replan_new_active`'s
        # post-switch deferral does, but it is not a stuck defer — readings
        # keep arriving on their own. `stale_active_plan` must not mistake
        # that steady header-fed cadence for the stuck shape, or the engine
        # re-fetches every ~360s instead of the ~600s these readings are
        # meant to buy.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(20)}
        counts: dict[str, int] = {}
        ident1 = {"1": ("a@example.com", "")}
        ident2 = {"2": ("b@example.com", "")}
        store = h.switcher._usage_store

        self._tick(h, counts, usage)  # t=0: baseline fetch of "1" and "2"
        assert counts["1"] == 1
        store.set_poll_plan({"2": (h.clock.now + 900.0, 500.0)}, ident2)

        h.clock.advance(60)  # t=60: a free header reading lands on "1"
        headers = {USAGE_HEADER_5H_PCT: "0.5"}
        assert store.record_header_reading("1", ident1, headers) is True

        h.clock.advance(300)  # t=360: the reading is only 300s old
        outcome = self._tick(h, counts, usage)
        assert counts["1"] == 1  # not re-fetched: the header reading still serves
        assert outcome is TickOutcome.NO_ACTION

    def test_exhausted_active_is_rechecked_before_its_reset(
        self, temp_home, monkeypatch
    ):
        from datetime import datetime, timezone

        h = self._harness(temp_home, monkeypatch, accounts=1)
        reset_ts = h.clock.now + 7200.0
        reset_iso = (
            datetime.fromtimestamp(reset_ts, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        usage = {"1": _usage(100, reset_iso)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        assert counts["1"] == 1
        for _ in range(3):
            h.clock.advance(400)
            self._tick(h, counts, usage)
        assert counts["1"] == 2

    def test_engine_repairs_legacy_reset_parked_active_plan(
        self, temp_home, monkeypatch
    ):
        from datetime import datetime, timezone

        h = self._harness(temp_home, monkeypatch, accounts=1)
        reset_ts = h.clock.now + 86_400.0
        reset_iso = (
            datetime.fromtimestamp(reset_ts, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        usage = {"1": _usage(100, reset_iso)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        h.switcher._usage_store.set_poll_plan(
            {"1": (reset_ts, 300.0)}, {"1": ("a@example.com", "")}
        )

        h.clock.advance(400)
        self._tick(h, counts, usage)
        assert counts["1"] == 2
        entry = h.switcher._usage_store.entries(
            {"1": ("a@example.com", "")}
        )["1"]
        assert entry.next_poll_at is not None
        assert entry.next_poll_at < reset_ts

    def test_band_jump_is_seen_at_most_one_poll_late(
        self, temp_home, monkeypatch
    ):
        # Active at 40% jumps into the band between polls: the jump is picked
        # up on the next planned poll, escalates the same tick, and the
        # movement flips the active onto the urgent cadence.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(40), "2": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        usage["1"] = _usage(80)
        h.clock.advance(60)
        self._tick(h, counts, usage)  # plan-skipped: still believed at 40%
        assert counts["1"] == 1
        h.clock.advance(120)
        self._tick(h, counts, usage)  # planned poll sees 80% → escalate-all
        assert counts["1"] == 2
        assert counts["2"] == 1  # at the TTL edge: still served, not refetched
        h.clock.advance(60)
        self._tick(h, counts, usage)  # movement in band → urgent cadence
        assert counts["1"] == 3
        assert counts["2"] == 2  # now stale → the escalation refreshes it

    _EMAILS = {"1": "a@example.com", "2": "b@example.com", "3": "c@example.com"}

    def _refuse(self, h, num, retry_after_s=3600.0):
        """Record a usage 429 for one account, as a refused refresh does."""
        h.switcher._usage_store.record(
            {num: FetchRecord(error="http-429", retry_after_s=retry_after_s)},
            {num: (self._EMAILS[num], "")},
        )

    @staticmethod
    def _reasons(h):
        return [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]

    @staticmethod
    def _switches(h):
        return [
            (e.from_ref["number"], e.to_ref["number"], e.trigger)
            for e in h.events
            if isinstance(e, SwitchEvent)
        ]

    @pytest.mark.parametrize(
        "shape, pct, gap, known",
        [
            # +350 s: past STALE_OK_S, still within the 360 s trust of a failed row.
            ("far from its line", 50, 290, "5h 50% read 6m ago"),
            # Inside the band where a readable active has every peer refetched.
            ("near its line", 86, 290, "5h 86% read 6m ago"),
            # +460 s: the failed row's trust and the window's reset have lapsed.
            ("reading lapsed", 50, 400, "no current reading"),
        ],
    )
    def test_a_blind_active_counts_without_refetching_its_peers(
        self, temp_home, monkeypatch, shape, pct, gap, known
    ):
        # The active account's refreshes are being refused (429 with a long
        # Retry-After) and its last reading has aged past STALE_OK_S. The
        # store still trusts that reading as a lower bound, which cannot say
        # the account is still below its line (#208). The tick counts toward
        # leaving and says why; the active account's backoff is respected,
        # and its peers keep their ordinary poll plan while the count runs.
        h = self._harness(temp_home, monkeypatch)
        resets = _iso_at(h.clock.now + 300) if shape == "reading lapsed" else None
        usage = {"1": _usage(pct, resets), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        h.clock.advance(60)
        self._tick(h, counts, usage)
        self._refuse(h, "1", 600.0)
        h.clock.advance(gap)
        # This branch polls every due peer, and by now both are due. Push their
        # plans out so a fetch of either can only be an escalation.
        h.switcher._usage_store.set_poll_plan(
            {n: (h.clock.now + 600.0, 600.0) for n in ("2", "3")},
            {n: (self._EMAILS[n], "") for n in ("2", "3")},
        )
        counts.clear()
        h.events.clear()
        outcome = self._tick(h, counts, usage)
        assert outcome is TickOutcome.NO_ACTION
        assert h.engine._unhealthy_ticks == 1
        stale = [e for e in h.events if isinstance(e, NoSwitchEvent)]
        assert [e.reason for e in stale] == ["active-usage-stale"]
        assert stale[0].detail == (
            f"{known}, usage refresh rate-limited; 1/3 before "
            "moving to an account with a recent reading"
        )
        assert counts == {}  # backoff respected, peers on their plan: no escalate-all

    def test_a_429_frozen_active_reading_moves_to_a_measured_account(
        self, temp_home, monkeypatch
    ):
        # #208 as reported: line 85, the active account's last reading 58%,
        # then every refresh 429s while the account keeps being used. The
        # frozen 58% must not keep answering "below the line".
        h = self._harness(temp_home, monkeypatch, threshold=85.0, strategy="best")
        usage = {"1": _usage(58), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        h.clock.advance(60)
        self._tick(h, counts, usage)
        h.events.clear()
        errors = {"1": "http-429"}
        outcomes = []
        for _ in range(12):
            h.clock.advance(60)
            outcomes.append(self._tick(h, counts, usage, errors))
            if outcomes[-1] is TickOutcome.SWITCHED:
                break
        reasons = self._reasons(h)
        assert outcomes[-1] is TickOutcome.SWITCHED
        # While the reading is younger than STALE_OK_S it still decides
        # ("below-threshold"); once it ages past, two counted ticks, then the
        # move to the account with the most room, read in that same tick.
        assert reasons[-2:] == ["active-usage-stale", "active-usage-stale"]
        assert reasons.count("below-threshold") == len(reasons) - 2
        assert self._switches(h) == [(1, 2, "active-stale")]

    def test_two_rate_limited_accounts_do_not_swap(self, temp_home, monkeypatch):
        # Both accounts hold a reading and a refused refresh. Neither can be
        # measured, so neither is a reason to leave the other: nine ticks, no
        # switch, and no request sent into either backoff.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        self._refuse(h, "1")
        self._refuse(h, "2")
        h.clock.advance(400)
        counts.clear()
        h.events.clear()
        for _ in range(9):
            assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
            h.clock.advance(60)
        assert self._switches(h) == []
        assert h.active_number() == 1
        assert counts == {}
        assert self._reasons(h) == (
            ["active-usage-stale"] * 2 + ["no-verified-target"] * 7
        )

    def test_a_window_reset_during_the_backoff_still_needs_a_measured_account(
        self, temp_home, monkeypatch
    ):
        # The active account's window resets inside the 429's backoff, so the
        # store stops trusting its reading and the account reads as unknown.
        # The refusal is the same one: the engine still leaves only for a
        # measured account with room, never onto the 98% peer the failover
        # escape would take.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {
            "1": _usage(50, _iso_at(h.clock.now + 600)),
            "2": _usage(98),
        }
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        self._refuse(h, "1")
        h.clock.advance(700)
        h.events.clear()
        for _ in range(4):
            assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
            h.clock.advance(60)
        polls = [e for e in h.events if isinstance(e, PollEvent)]
        assert polls[-1].headroom["1"] is None
        reasons = self._reasons(h)
        assert reasons == ["active-usage-stale"] * 2 + ["no-verified-target"] * 2
        assert "no current reading" in [
            e for e in h.events if isinstance(e, NoSwitchEvent)
        ][-1].detail
        assert h.active_number() == 1
        # Once the peer has room, the same state moves to it.
        usage["2"] = _usage(20)
        h.clock.advance(200)
        assert self._tick(h, counts, usage) is TickOutcome.SWITCHED
        assert self._switches(h) == [(1, 2, "active-stale")]

    def test_a_blind_active_with_every_peer_spent_reads_them_on_their_plan_only(
        self, temp_home, monkeypatch
    ):
        # The real-fleet shape through the real store: the active is refused (429)
        # and both peers are spent. Past the count the landing read ignores
        # poll plans, which alone would re-read both peers about every
        # SERVE_TTL_S, a refresh-spending fetch apiece. They are read on the
        # spent cadence instead, and the tick waits for the earliest reset.
        h = self._harness(temp_home, monkeypatch)
        reset = h.clock.now + 7200.0
        usage = {
            "1": _usage(50),
            "2": _usage(100, _iso_at(reset)),
            "3": _usage(100, _iso_at(reset + 1800.0)),
        }
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        self._refuse(h, "1")
        h.clock.advance(400)
        outcomes = []
        for _ in range(2):  # the count: two ticks before the move is allowed
            outcomes.append(self._tick(h, counts, usage))
            h.clock.advance(60)
        before = dict(counts)
        h.events.clear()
        for _ in range(8):  # 480 s: one 600 s spent plan falls due, not three TTLs
            outcomes.append(self._tick(h, counts, usage))
            h.clock.advance(60)
        assert {n: counts[n] - before[n] for n in ("2", "3")} == {"2": 1, "3": 1}
        assert outcomes[-1] is TickOutcome.BLOCKED
        assert self._reasons(h) == ["no-verified-target"] * 8
        assert h.engine._sleep_until_ts == pytest.approx(
            reset + poll_policy.RESET_SLACK_S
        )
        assert h.engine._next_delay(outcomes[-1]) > 2 * h.settings.interval_seconds
        assert h.active_number() == 1

    def test_an_active_unreadable_for_another_reason_still_fails_over(
        self, temp_home, monkeypatch
    ):
        # Not a 429: nothing says the account is merely being throttled, so
        # the failover escape keeps its landing rule (any account with quota).
        h = self._harness(temp_home, monkeypatch, accounts=2, unhealthy_ticks=1)
        counts: dict[str, int] = {}
        outcome = self._tick(
            h, counts, {"2": _usage(98)}, errors_by_num={"1": "timeout"}
        )
        assert outcome is TickOutcome.SWITCHED
        assert self._switches(h) == [(1, 2, "failover")]

    def _leave_blind_for_2(self, h, counts, usage):
        """Account 1 goes blind and the engine moves to account 2."""
        self._tick(h, counts, usage)
        self._refuse(h, "1")
        h.clock.advance(400)
        for _ in range(3):
            outcome = self._tick(h, counts, usage)
            h.clock.advance(60)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_the_account_left_blind_is_not_returned_to_on_its_old_reading(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch, accounts=2, cooldown_seconds=0)
        usage = {"1": _usage(50), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._leave_blind_for_2(h, counts, usage)
        # Now account 2 goes blind, while account 1 is still refused.
        self._refuse(h, "2")
        h.clock.advance(400)
        h.events.clear()
        for _ in range(6):
            assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
            h.clock.advance(60)
        assert h.active_number() == 2
        assert self._reasons(h)[-1] == "no-verified-target"

    def test_the_account_left_blind_is_returned_to_once_it_reads_again(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._leave_blind_for_2(h, counts, usage)
        # Account 1's backoff runs out, then account 2 goes blind. Account 1
        # reads 50% again: no better than when it was left, but measured.
        h.clock.advance(4200)
        self._refuse(h, "2")
        h.clock.advance(400)
        h.events.clear()
        for _ in range(3):
            outcome = self._tick(h, counts, usage)
            h.clock.advance(60)
        assert outcome is TickOutcome.SWITCHED
        assert self._switches(h) == [(2, 1, "active-stale")]

    def test_the_move_off_a_blind_active_waits_out_the_cooldown(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(10)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        self._refuse(h, "1")
        h.clock.advance(400)
        h.engine._mutate_state(lambda s: s.update(lastSwitchAt=h.clock()))
        before = counts["2"]
        for _ in range(5):  # 0s..240s into the 300s cooldown
            assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
            h.clock.advance(60)
        assert self._reasons(h)[-3:] == ["cooldown"] * 3
        # Its own poll plan came due once. The landing check, which would
        # have read it again by now, does not run while the cooldown holds.
        assert counts["2"] == before + 1
        assert self._tick(h, counts, usage) is TickOutcome.SWITCHED
        assert self._switches(h) == [(1, 2, "active-stale")]

    def test_a_refresh_that_gets_through_clears_the_count(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch, strategy="best")
        usage = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        self._refuse(h, "1", 600.0)
        h.clock.advance(400)
        self._tick(h, counts, usage)
        h.clock.advance(60)
        self._tick(h, counts, usage)
        assert h.engine._unhealthy_ticks == 2
        h.clock.advance(200)  # past the 600s backoff
        h.events.clear()
        assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
        assert h.engine._unhealthy_ticks == 0
        assert self._reasons(h) == ["below-threshold"]

    @pytest.mark.parametrize(
        "pct, trigger", [(100, "at-limit"), (95, "proactive")]
    )
    def test_a_frozen_reading_at_or_over_its_line_leaves_at_once(
        self, temp_home, monkeypatch, pct, trigger
    ):
        # A lower bound does show a crossing. A refused refresh must not make
        # the engine wait out the count on a reading already at its line, nor
        # cost it the refresh of every peer that picks the best landing.
        h = self._harness(temp_home, monkeypatch)
        reading = _usage(pct, _iso_at(h.clock.now + 3 * 3600))
        h.switcher._usage_store.record(
            {"1": FetchRecord(usage=reading)}, {"1": ("a@example.com", "")}
        )
        self._refuse(h, "1")
        h.clock.advance(340)  # past STALE_OK_S, inside the 360 s trust of a failed row
        counts: dict[str, int] = {}
        outcome = self._tick(
            h, counts, {"1": reading, "2": _usage(40), "3": _usage(10)}
        )
        assert outcome is TickOutcome.SWITCHED
        assert self._switches(h) == [(1, 3, trigger)]
        assert counts == {"2": 1, "3": 1}

    def test_a_walled_active_with_a_stale_failing_reading_leaves_at_limit(
        self, temp_home, monkeypatch
    ):
        # The wall mark is fresher knowledge than the frozen reading: a
        # walled active whose fetches fail and whose reading is past
        # STALE_OK_S is full at once, not "unknown" for unhealthy_ticks.
        h = self._harness(temp_home, monkeypatch, threshold=85.0, strategy="best")
        usage = {"1": _usage(58), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        h.clock.advance(60)
        self._tick(h, counts, usage)
        ident = {"1": ("a@example.com", "")}
        store = h.switcher._usage_store
        store.record({"1": FetchRecord(error="http-429", retry_after_s=600.0)}, ident)
        store.mark_at_limit("1", ident, ("all",), account_uuid="uuid-1")
        h.clock.advance(290)  # +350 total: past STALE_OK_S
        h.events.clear()
        assert self._tick(h, counts, usage) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        assert [e.trigger for e in h.events if isinstance(e, SwitchEvent)] == [
            "at-limit"
        ]
        assert not [
            e for e in h.events
            if isinstance(e, NoSwitchEvent) and e.reason == "active-usage-unknown"
        ]

    def test_one_failed_refresh_of_a_recent_active_reading_is_trusted(
        self, temp_home, monkeypatch
    ):
        # A single 429 on a reading younger than STALE_OK_S changes nothing:
        # the reading is as recent as any trusted one.
        h = self._harness(temp_home, monkeypatch, strategy="best")
        usage = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        h.switcher._usage_store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=600.0)},
            {"1": ("a@example.com", "")},
        )
        h.clock.advance(120)
        h.events.clear()
        outcome = self._tick(h, counts, usage)
        assert outcome is TickOutcome.NO_ACTION
        assert h.engine._unhealthy_ticks == 0
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "below-threshold"
        ]

    def test_a_non_429_ask_is_bounded_at_its_own_trust_ceiling(
        self, temp_home, monkeypatch
    ):
        """A non-429 ask passes through untouched below its own trust ceiling,
        and is bounded AT it above — never left to park a row past the point
        `entries()` already reads it unknown.

        This test used to assert the opposite (`other == ask` at every ask up
        to 20000, i.e. no bound at all — `test_a_non_429_ask_passes_through_
        uncapped`). That was wrong: `_classify_usage_error` (oauth.py) parses
        Retry-After for ANY HTTPError code, not just 429, and the usage
        endpoint sits behind Cloudflare, which routinely emits Retry-After on
        503s. A `503 Retry-After: 86400` parked a row 24h with no bound at
        all — reproduced end-to-end (PR #197).

        A LATER FIX bounded it at `RETRY_AFTER_FLOOR_CAP_S` (4500) —
        reasoning "one ceiling for how long any ask can park a row" — but
        that is the 429 arm's ceiling, not this one's: `entries()` reads a
        non-429 row unknown once `TRUST_MAX_AGE_S` (3600) elapses past the
        last success, so a non-429 ask between 3600 and 4500 parked the row
        past its own trust for up to 900s (a regression against
        upstream/main introduced by this PR). The bound is now
        `TRUST_MAX_AGE_S`, the ceiling this arm's trust actually uses.

        Asks below the ceiling are asserted with `==`, not `<=`, so a
        reintroduced blanket clamp to something shorter still fails this
        test.
        """
        from claude_swap.usage_store import TRUST_MAX_AGE_S, _failure_backoff_s

        for ask in (601.0, 3600.0):
            other = _failure_backoff_s(1, ask, rate_limited=False)
            assert other == ask, (
                f"non-429 ask={ask:.0f} backs off {other:.0f}s — an ask below "
                "the trust ceiling must pass through untouched"
            )

        for ask in (3601.0, 4500.0, 7200.0, 10_000.0, 20_000.0, 86_400.0, float("inf")):
            other = _failure_backoff_s(1, ask, rate_limited=False)
            assert other == TRUST_MAX_AGE_S, (
                f"non-429 ask={ask} backs off {other}s, not the "
                f"{TRUST_MAX_AGE_S:.0f}s trust ceiling — a non-429 Retry-After "
                "can park a row past its own trust again"
            )

        # `float("inf")` and an overflow literal parse to the same IEEE inf
        # via `_classify_usage_error`'s `float(raw.strip())` (oauth.py); both
        # must land on the ceiling, never inf, or the row is wedged forever
        # and the wedge survives a restart (json.dumps writes the
        # non-standard `Infinity` literal).
        assert _failure_backoff_s(1, float("1e400"), rate_limited=False) == (
            TRUST_MAX_AGE_S
        ), "a 1e400 ask (parses to inf) must be bounded, not left infinite"

        # The margin still does its job where it was measured, and the 429
        # arm's own bound (already at the cap) is unaffected by this change.
        assert _failure_backoff_s(1, 3600.0, rate_limited=True) == 4500.0, (
            "the hour-scale 429 margin was lost"
        )
        assert _failure_backoff_s(1, float("inf"), rate_limited=True) == 4500.0, (
            "the 429 arm's own inf handling regressed"
        )

    def test_a_re_block_chain_spends_one_request_per_block(self, temp_home):
        """A chain of blocks costs one request each, however long it runs.

        This test used to assert `waited <= max(trust_left, floor)`, pinning a
        clip that shortened each wait to the row's remaining trust. That bound
        is satisfied by a wait of ZERO, and once the trust was spent the
        `max(..., computed)` floor supplied one — turning each further block
        into a burst of exponential-curve retries. What it called the
        anti-hammer floor doing its job was the ask being discarded.

        The budget is what a re-block chain actually threatens.
        `poll_policy` measured ~28-30 requests per trailing hour, per ACCOUNT,
        shared across every machine holding it. So the invariant is a request
        count, not an interval: each block costs exactly one poll, and four
        consecutive hour-long blocks cost four.
        """
        from claude_swap.usage_store import FetchRecord

        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        store = h.switcher._usage_store
        ids = {"1": ("a@example.com", "")}
        t0 = h.clock.now

        store.record({"1": FetchRecord(usage=_usage(50))}, ids)

        polls = 0
        for _ in range(4):
            # One block: poll, get 429, honor the wait it hands back.
            polls += 1
            store.record(
                {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, ids
            )
            h.clock.now = store.entries(ids)["1"].backoff_until or 0.0

        elapsed = h.clock.now - t0
        assert polls == 4, f"{polls} requests for 4 blocks"
        assert elapsed >= 4 * 3600.0, (
            f"4 blocks of 3600s each elapsed only {elapsed:.0f}s — a wait was "
            "cut short of the deadline the server actually gave"
        )

    def test_the_margin_is_not_traded_away_for_a_dead_scoped_window(self, temp_home):
        """A scoped window that already ended the trust does not shorten the wait.

        An earlier revision trimmed the ask back to the deadline here, on the
        reasoning that parking past a dead trust bought blindness for nothing.
        Measured, the trim never salvaged the trust — the row is unknown at
        release either way (see
        `test_a_429_wait_is_the_deadline_plus_the_margin`) — while landing on
        the deadline re-blocks 20 of 35 times for a fresh hour (of 35,
        not 38 raw gaps — 3 are negative, not a uniform
        mechanism (per-gap detail in the RETRY_AFTER_MARGIN_S comment),
        excluded from both numerator and denominator).

        So the wait stays deadline + margin whatever the scoped window says.
        What the scoped window still decides is whether the row SERVES its
        last_good, which `entries(models=...)` answers.
        """
        from claude_swap.usage_store import FetchRecord

        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        st = h.switcher._usage_store
        t0 = h.clock.now
        ident = {"1": ("a@example.com", "")}
        st.record({"1": FetchRecord(usage={
            "five_hour": {"pct": 50.0, "resets_at": _iso_at(t0 + 14400)},
            "seven_day": {"pct": 10.0, "resets_at": _iso_at(t0 + 400000)},
            "scoped": [{"name": "Fable", "pct": 60.0,
                        "resets_at": _iso_at(t0 + 1800)}],
        })}, ident)
        st.record({"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, ident)
        waited = st.entries(ident, models=("Fable",))["1"].backoff_until - t0
        assert waited == 4500.0, (
            f"waited {waited:.0f}s — the wait is the server's deadline plus "
            "the margin, and a dead scoped window does not buy it back"
        )

    def test_an_expired_trust_does_not_turn_one_block_into_a_request_storm(
        self, temp_home
    ):
        """Spent trust is not a licence to retry; the server's ask still governs.

        The sibling tests all assert `waited <= trust_left`, which is the
        direction that produced the defect: they are satisfied by a wait of
        ZERO. Once the clip drove the wait below `computed`, the
        `max(..., computed)` floor took over and returned the exponential
        curve — capped at `BACKOFF_CAP_S = 600` — so a live 3600s
        `Retry-After` became a 30s wait and the row re-polled through its own
        block. Measured on the pre-fix form, a genuine 3600s block with the
        5h window resetting 1800s in:

            req       t  Retry-After  trust_left    wait
              1       0         3600        1800    1800
              2    1800         1800           0      60
              3    1860         1740           0     120
              4    1980         1620           0     240
              5    2220         1380           0     480
              6    2700          900           0     600
              7    3300          300           0     600

        Seven requests inside one block, against a ~28-30/hour budget SHARED
        by every machine on the account, and the last retry lands at
        deadline+300s — inside the +2..887s band `RETRY_AFTER_MARGIN_S` exists
        to clear. Upstream spends two.

        Every retry from #2 on is also un-pollable AND unknown, the exact state
        the clip was added to prevent: `record()` writes `lastGood`/`fetchedAt`
        in the SUCCESS branch only, so a 429 refreshes nothing and the row
        stays unknown however often it is polled.

        Asserts the request count and the landing offset, not `waited <=
        trust_left` — a bound satisfied by retrying immediately cannot catch
        this.
        """
        from claude_swap.usage_store import RETRY_AFTER_MARGIN_S, FetchRecord

        block_s = 3600.0
        h = EngineHarness(temp_home, model="Fable")
        h.seed(1, "a@example.com")
        st = h.switcher._usage_store
        t0 = h.clock.now
        ident = {"1": ("a@example.com", "")}
        st.record({"1": FetchRecord(usage={
            "five_hour": {"pct": 50.0, "resets_at": _iso_at(t0 + 1800)},
            "seven_day": {"pct": 10.0, "resets_at": _iso_at(t0 + 400000)},
        })}, ident)

        requests = 0
        while h.clock.now - t0 < block_s and requests < 40:
            requests += 1
            # Retry-After counts down to a FIXED deadline: 40 of 41 measured
            # blocks opened at exactly 3600 and every
            # machine in an episode reported the same one.
            remaining = block_s - (h.clock.now - t0)
            st.record(
                {"1": FetchRecord(error="http-429", retry_after_s=remaining)},
                ident,
            )
            h.clock.now = st.entries(ident, models=("Fable",))["1"].backoff_until

        landed = h.clock.now - t0
        assert requests <= 2, (
            f"{requests} requests inside one {block_s:.0f}s block — upstream "
            "spends 2, and the usage endpoint's ~28-30/hour budget is shared "
            "across every machine on this account"
        )
        assert landed >= block_s + RETRY_AFTER_MARGIN_S, (
            f"the last retry lands at deadline+{landed - block_s:.0f}s, inside "
            f"the +2..{RETRY_AFTER_MARGIN_S:.0f}s band where 20 of 35 measured "
            "lapses re-blocked for a fresh hour"
        )

        # SECOND KILLING ASSERTION — the PARK BOUND itself.
        #
        # This test's own scenario asks exactly `block_s` = 3600s, where the
        # margin arm's uncapped sum (3600 + 900 = 4500) coincidentally lands
        # exactly ON `RETRY_AFTER_FLOOR_CAP_S`, so the loop above passes
        # identically whether the PARK BOUND is applied or not — confirmed by
        # mutation (removing the PARK BOUND entirely still leaves this test
        # green; 9 tests in the full suite die
        # without it, INCLUDING this test's own second assertion below — so
        # "and this was not that test" no longer holds; the loop above is
        # still one of the 9 that stays green without the bound, which is
        # exactly why this second assertion earns its keep). An ask
        # genuinely past the cap (4000s: 4000 + 900 = 4900, uncapped) is
        # needed to tell the two apart.
        from claude_swap.usage_store import (
            RETRY_AFTER_FLOOR_CAP_S,
            _failure_backoff_s,
        )

        past_cap_wait = _failure_backoff_s(1, 4000.0, rate_limited=True)
        assert past_cap_wait == RETRY_AFTER_FLOOR_CAP_S, (
            f"a 4000s ask (uncapped sum 4900s) waited {past_cap_wait:.0f}s, "
            f"not the {RETRY_AFTER_FLOOR_CAP_S:.0f}s PARK BOUND — an ask "
            "genuinely past the cap can park a row unboundedly again, the "
            "same request-storm shape this test otherwise guards"
        )

    def test_the_trim_never_lands_inside_the_re_block_band(self, temp_home):
        """A 429 wait must clear the WHOLE measured re-block band, not just
        avoid landing inside a window sized by the very margin under test.

        RETRY_AFTER_MARGIN_S is 900 because 20 of 35 measured lapses
        re-blocked at +2s..+887s past their own deadline ("of 35" not
        "of 38": 3 of the 38 raw gaps are negative
        — not a uniform mechanism (per-gap detail in the
        RETRY_AFTER_MARGIN_S comment) — excluded from both numerator and
        denominator), each earning a fresh hour. So `(deadline, deadline +
        900)` — the MEASURED band, a literal, independent of whatever
        `RETRY_AFTER_MARGIN_S` happens to be configured to — is the interval
        a 429 wait must clear.

        Why the bound is a literal: an assertion that compared
        `waited` (which the code under test computes AS `3600 +
        RETRY_AFTER_MARGIN_S`) against an upper bound of `3600.0 +
        RETRY_AFTER_MARGIN_S` — the SAME margin constant on both sides. So
        the upper edge of the band would always equal the wait itself, and
        `x < x` is false for any margin, including 0 and 450 — the assertion
        could not fail regardless of what the margin was set to. Mutation-
        confirmed: `RETRY_AFTER_MARGIN_S = 0.0` and `= 450.0` both still
        passed, and neutralising `oauth.relevant_windows` to always return
        `[]` (removing the scoped-window mechanism entirely) also still
        passed. Hence the comparison against `MEASURED_BAND_S`, a literal
        that does not consume `RETRY_AFTER_MARGIN_S`.

        The `for scoped in (3700, 4000, 4400)` loop that used to wrap this
        assertion is deleted: `_failure_backoff_s` takes no window argument,
        and the ONLY mechanism that ever made a scoped reset change the
        computed wait (a trust-based clip against a soon-resetting window)
        is absent (see `usage_store.py`'s "NO TRUST
        TRIM AGAINST THE SERVER'S DEADLINE"). All three scoped values
        therefore drove byte-identical `waited`; the loop exercised nothing
        that differed between iterations. A single scoped window is kept
        below (not swept) to confirm the record()->entries() round trip
        still produces the deadline+margin wait with a live scoped binding
        present, not to distinguish scoped values from each other.
        """
        from claude_swap.usage_store import FetchRecord

        MEASURED_BAND_S = 900.0  # the measured re-block band; NOT RETRY_AFTER_MARGIN_S

        h = EngineHarness(temp_home, model="Fable")
        h.seed(1, "a@example.com")
        st = h.switcher._usage_store
        t0 = h.clock.now
        ident = {"1": ("a@example.com", "")}
        st.record({"1": FetchRecord(usage={
            "five_hour": {"pct": 50.0, "resets_at": _iso_at(t0 + 7200)},
            "seven_day": {"pct": 10.0, "resets_at": _iso_at(t0 + 30 * 86400)},
            "scoped": [{"name": "Fable", "pct": 60.0,
                        "resets_at": _iso_at(t0 + 4000)}],
        })}, ident)
        st.record(
            {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, ident
        )
        waited = st.entries(ident, models=("Fable",))["1"].backoff_until - t0
        assert waited >= 3600.0 + MEASURED_BAND_S, (
            f"waited {waited:.0f}s, {waited - 3600:.0f}s past the deadline — "
            f"short of the measured {MEASURED_BAND_S:.0f}s re-block band"
        )

    def test_a_re_block_chain_does_not_shorten_its_own_waits(self, temp_home):
        """Every block waits deadline + margin, however deep into the chain.

        Clipping it to `max(min(4500, trust_left), floor)` is wrong,
        even on the reasoning that the row's own trust shrinks as the chain runs and
        a wait past it buys no data. The shrinking is real; acting on it is
        what was wrong. The stored trust is not a second deadline the wait must
        respect — see
        `test_shortening_a_429_wait_cannot_move_when_the_row_goes_unknown` —
        and clipping to it only drops later waits onto (or short of) the
        server's deadline, which is the 21-of-36 re-block band this PR exists
        to clear.

        So the invariant is a constant again. The five-hour window here resets
        at +16000 and the ceiling would bind at +7200, both well inside the
        chain: a wait that honors neither is the point.
        """
        from claude_swap.usage_store import FetchRecord

        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        st = h.switcher._usage_store
        t0 = h.clock.now
        ident = {"1": ("a@example.com", "")}
        st.record({"1": FetchRecord(usage={
            "five_hour": {"pct": 50.0, "resets_at": _iso_at(t0 + 16000)},
            "seven_day": {"pct": 0.0},
        })}, ident)

        for block in range(4):
            st.record(
                {"1": FetchRecord(error="http-429", retry_after_s=3600.0)}, ident
            )
            waited = st.entries(ident)["1"].backoff_until - h.clock.now
            assert waited == 4500.0, (
                f"block {block}: waited {waited:.0f}s, not the server's "
                "3600s deadline plus the 900s margin — a later block traded "
                "the margin away for trust it cannot salvage"
            )
            h.clock.advance(waited)

    def test_a_non_429_recorded_through_record_does_not_take_the_margin(
        self, temp_home
    ):
        """The call-site wiring, not just the helper.

        Every other test of the `rate_limited` guard calls
        `_failure_backoff_s` directly with an explicit keyword. Mutation-checked:
        deleting `rate_limited=` from `record()` — so every 503/504 falls back
        to the `True` default and takes the 429-only margin again — left the
        whole suite green. `record()` is the only path production reaches, so
        the guard was untested where it runs.

        Drives a REAL success through `record()` first, so `last_good` and
        `fetched_at` actually exist and are decision-trusted before the 503.
        The defect this test previously carried recorded neither
        (`last_good=None, fetched_at=None`) and asserted a trust
        relationship that was never exercised — masked by `EngineHarness`
        instances sharing one store (see its docstring), which supplied a
        `lastGood` left behind by an earlier test in the same file even with
        the success record deleted. Fixed at the harness level; this test's
        premise assertion now genuinely depends on the record() call above
        it, not on cross-test contamination.

        The ask is chosen strictly between `TRUST_MAX_AGE_S` (3600) and
        `RETRY_AFTER_FLOOR_CAP_S` (4500). Above `TRUST_MAX_AGE_S`, the
        correct non-429 wiring clips the wait to `TRUST_MAX_AGE_S` (its own
        trust ceiling, so a non-429 park never outlasts it). The buggy
        wiring (defaulting to `rate_limited=True`) takes the 429-only margin
        instead: `min(ask + 900, RETRY_AFTER_FLOOR_CAP_S)`
        = 4500 for any ask at or above 3600. The two provably disagree (3600
        vs 4500) for any ask in this range. `_classify_usage_error` parses
        Retry-After for ANY HTTPError code, so a 503 carrying this Retry-After
        is the reachable shape.
        """
        from claude_swap.usage_store import (
            RETRY_AFTER_FLOOR_CAP_S,
            TRUST_MAX_AGE_S,
            FetchRecord,
        )

        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        st = h.switcher._usage_store
        ident = {"1": ("a@example.com", "")}

        st.record({"1": FetchRecord(usage=_usage(50))}, ident)
        h.clock.advance(120.0)  # ages last_good, still well inside STALE_OK_S
        premise = st.entries(ident)["1"]
        assert premise.decision_value() is not None, "premise: last_good trusted"
        t1 = h.clock.now

        ask = (TRUST_MAX_AGE_S + RETRY_AFTER_FLOOR_CAP_S) / 2  # strictly between
        st.record({"1": FetchRecord(error="http-503", retry_after_s=ask)}, ident)
        entry = st.entries(ident)["1"]
        waited = entry.backoff_until - t1
        assert waited == TRUST_MAX_AGE_S, (
            f"a non-429 backed off {waited:.0f}s, not its own trust ceiling "
            f"{TRUST_MAX_AGE_S:.0f}s — it took the 429-only margin at the "
            "record() call site"
        )

    def test_all_exhausted_escalation_preserves_wider_plan(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        usage = {num: _usage(100) for num in ("1", "2", "3")}
        counts: dict[str, int] = {}
        assert self._tick(h, counts, usage) is TickOutcome.BLOCKED
        assert counts == {"1": 1, "2": 1, "3": 1}

        # Simulate the wider plan learned after repeated 429s. The next
        # all-exhausted wake may refresh other stale rows, but escalation must
        # not defeat this token's congestion-control interval.
        h.switcher._usage_store.set_poll_plan(
            {"2": (h.clock.now + 1800.0, 1800.0)},
            {"2": ("b@example.com", "")},
        )
        h.clock.advance(NO_RESET_FALLBACK_S)
        assert self._tick(h, counts, usage) is TickOutcome.BLOCKED
        assert counts["2"] == 1

    def test_all_exhausted_escalation_skips_a_no_plan_slot(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        usage = {"1": _usage(100), "3": _usage(100)}
        errors = {"2": poll_policy.NO_PLAN_ERROR}
        counts: dict[str, int] = {}
        assert self._tick(h, counts, usage, errors) is TickOutcome.BLOCKED
        assert counts == {"1": 1, "2": 1, "3": 1}

        # Its backoff has lapsed and every account is exhausted again: the
        # escalation must not spend a fetch on the slot that has no plan.
        h.clock.advance(NO_RESET_FALLBACK_S)
        assert self._tick(h, counts, usage, errors) is TickOutcome.BLOCKED
        assert counts["2"] == 1

    def test_an_enabled_no_plan_slot_is_re_asked_once_a_day(
        self, temp_home, monkeypatch
    ):
        # An enabled slot drew 429 Retry-After 3600 after three 403s 900 s
        # apart: no sub-day cadence is safe, and each 403 plans the next ask
        # a day out again.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        h.switcher._usage_store.record(
            {"2": FetchRecord(error=poll_policy.NO_PLAN_ERROR)},
            {"2": ("b@example.com", "")},
        )
        usage = {"1": _usage(50), "2": _usage(10)}
        errors = {"2": poll_policy.NO_PLAN_ERROR}
        counts: dict[str, int] = {}
        day = poll_policy.NO_PLAN_POLL_INTERVAL_S
        for advance, expected in (
            (day / 2, 0), (day / 2 + 1, 1), (day / 2, 1), (day / 2, 2)
        ):
            h.clock.advance(advance)
            self._tick(h, counts, usage, errors)
            assert counts.get("2", 0) == expected

    def test_all_exhausted_escalation_leaves_a_row_planned_at_the_exhausted_interval(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        usage = {num: _usage(100) for num in ("1", "2", "3")}
        counts: dict[str, int] = {}
        assert self._tick(h, counts, usage) is TickOutcome.BLOCKED

        # Stale (past the serve TTL) but not yet due on its own 600 s plan.
        h.clock.advance(NO_RESET_FALLBACK_S)
        assert self._tick(h, counts, usage) is TickOutcome.BLOCKED
        assert counts == {"1": 1, "2": 1, "3": 1}

    def test_exhausted_candidate_keeps_a_bounded_poll_plan(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        reset_iso = "2026-07-05T12:00:00Z"
        usage = {"1": _usage(50), "2": _usage(100, reset_iso), "3": _usage(20)}
        counts: dict[str, int] = {}
        for _ in range(3):
            self._tick(h, counts, usage)
            h.clock.advance(60)
        assert counts["2"] == 1
        entry = h.switcher._usage_store.entries(
            {"2": ("b@example.com", "")}
        )["2"]
        assert entry.poll_interval_s == poll_policy.EXHAUSTED_INTERVAL_S
        assert entry.next_poll_at is not None
        assert entry.next_poll_at <= (
            entry.fetched_at
            + poll_policy.EXHAUSTED_INTERVAL_S * (1 + poll_policy.JITTER_FRAC)
        )

    def test_poll_never_scheduled_past_a_window_reset(self, temp_home, monkeypatch):
        from datetime import datetime, timezone

        from claude_swap.autoswitch import RESET_SLACK_S

        # The candidate's default interval is 300s, but its 5h window resets
        # in 90s — its stored 40% is obsolete at the rollover, so the next
        # poll must be clamped to reset + slack rather than waiting it out.
        h = self._harness(temp_home, monkeypatch, accounts=2)
        reset_ts = h.clock.now + 90.0
        reset_iso = (
            datetime.fromtimestamp(reset_ts, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        usage = {"1": _usage(50), "2": _usage(40, reset_iso)}
        counts: dict[str, int] = {}
        self._tick(h, counts, usage)
        entry = h.switcher._usage_store.entries(
            {"2": ("b@example.com", "")}
        )["2"]
        assert entry.next_poll_at == pytest.approx(reset_ts + RESET_SLACK_S)
        # Learned cadence untouched by the clamp.
        assert entry.poll_interval_s == poll_policy.CANDIDATE_DEFAULT_INTERVAL_S

    def test_movement_adapts_poll_interval(self, temp_home, monkeypatch):
        h = self._harness(temp_home, monkeypatch, accounts=2)
        usage = {"1": _usage(50), "2": _usage(10)}
        counts: dict[str, int] = {}

        def interval() -> float | None:
            return h.switcher._usage_store.entries(
                {"2": ("b@example.com", "")}
            )["2"].poll_interval_s

        self._tick(h, counts, usage)          # first data point → base interval
        assert interval() == poll_policy.CANDIDATE_DEFAULT_INTERVAL_S  # 300s
        h.clock.advance(180)
        self._tick(h, counts, usage)          # not due yet (300s interval)
        assert counts["2"] == 1
        h.clock.advance(120)
        self._tick(h, counts, usage)          # unmoved → backs off ×1.5
        assert counts["2"] == 2
        assert interval() == 450.0
        h.clock.advance(450)
        usage["2"] = _usage(20)               # moved 10 pts on another machine
        self._tick(h, counts, usage)
        assert counts["2"] == 3
        assert interval() == 225.0            # halved: polled closer while moving

    def test_idle_hold_skips_candidate_polling(self, temp_home, monkeypatch):
        h = self._harness(temp_home, monkeypatch)
        # Active token locally expired. The first tick now ATTEMPTS the
        # locked refresh (the fix's whole point); when it fails transiently
        # (network down), the row enters a failure backoff and subsequent
        # ticks surface the expired sentinel statically → idle-hold, with no
        # candidate slot spent.
        (h.temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live", "refreshToken": "rt-live",
                "expiresAt": 1000,
            },
        }))
        # The slot backup must be expired too — a non-expired backup would be
        # restored without any POST (no failure, no backoff, no hold).
        h.seed(1, "a@example.com", expires_at=1000)
        usage = {"2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "network"),
        ):
            assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
            h.clock.advance(10)  # still inside the 30s failure backoff
            counts.clear()
            # Backoff established → the next tick polls nothing at all: the
            # active row is gated, the sentinel surfaces statically, and no
            # candidate slot is spent.
            assert self._tick(h, counts, usage) is TickOutcome.NO_ACTION
        assert counts == {}
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons[-1] == "active-idle"

    def test_poll_event_carries_fetch_errors(self, temp_home, monkeypatch):
        h = self._harness(temp_home, monkeypatch, accounts=2, unhealthy_ticks=3)
        counts: dict[str, int] = {}
        self._tick(
            h, counts, {"2": _usage(10)}, errors_by_num={"1": "http-429"}
        )
        poll = next(e for e in h.events if isinstance(e, PollEvent))
        assert poll.fetch_errors.get("1") == "http-429"
        assert "http-429" in poll.human()
        assert poll.to_json()["fetchErrors"] == {"1": "http-429"}

    def test_quarantined_candidate_never_consumes_the_poll_slot(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        h.engine._quarantine("2", "b@example.com", "invalid_grant")
        usage = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        for _ in range(3):
            self._tick(h, counts, usage)
            h.clock.advance(60)
        # The alternate slot always went to account 3; 2 is dead weight.
        assert "2" not in counts
        assert counts["3"] >= 1

    def test_disabled_account_polled_after_switchable_candidates_without_escalating(
        self, temp_home, monkeypatch
    ):
        h = self._harness(temp_home, monkeypatch)
        h.switcher.set_account_disabled("3", True)
        usage = {"1": _usage(50), "2": _usage(10), "3": _usage(20)}
        counts: dict[str, int] = {}
        # t0: switchable candidate 2 takes priority for the alternate slot.
        self._tick(h, counts, usage)
        assert counts == {"1": 1, "2": 1}
        # t60: candidate 2 is not due yet, so disabled account 3 is polled
        # for store-only display surfaces (menu bar, TUI auto screen).
        h.clock.advance(60)
        self._tick(h, counts, usage)
        assert counts == {"1": 1, "2": 1, "3": 1}
        # Escalation only refreshes switchable candidates, never disabled ones.
        h.clock.advance(360)
        usage["1"] = _usage(80)
        self._tick(h, counts, usage)
        assert counts == {"1": 2, "2": 2, "3": 1}

    def test_expired_active_enters_idle_hold_even_during_backoff(
        self, temp_home, monkeypatch
    ):
        """Regression: the owned+expired sentinel must not be hidden
        by the active row's failure backoff (e.g. a Retry-After window), or
        the engine would count unhealthy ticks toward a spurious failover."""
        from claude_swap.usage_store import FetchRecord

        h = self._harness(temp_home, monkeypatch)
        # Active token locally expired while an owner is present.
        (h.temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live", "refreshToken": "rt-live",
                "expiresAt": 1000,
            },
        }))
        # Active row sits in a long failure backoff → the fetch path (and its
        # own expired short-circuit) is unreachable this tick.
        h.switcher._usage_store.record(
            {"1": FetchRecord(error="http-429", retry_after_s=600.0)},
            {"1": ("a@example.com", "")},
        )
        counts: dict[str, int] = {}
        outcome = self._tick(h, counts, {"2": _usage(10), "3": _usage(20)})
        assert outcome is TickOutcome.NO_ACTION
        assert h.engine._unhealthy_ticks == 0
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["active-idle"]

    def test_consume_first_hold_never_escalates_below_threshold(
        self, temp_home, monkeypatch
    ):
        """Flat-traffic guard: a below-threshold consume-first tick that ends
        in a hold (no switch would fire) keeps the O(1) baseline — the
        phase-2 escalation is reserved for ticks that would actually switch.
        The fetch-set spy also catches an accidental all-candidates request
        that reserve() would have served from the store without HTTP."""
        h = self._harness(temp_home, monkeypatch, strategy="consume-first")
        # Active resets soonest -> every tick holds already-consuming-soonest.
        # five_hour 50 mirrors the baseline-cadence test's active plan.
        usage = {
            "1": _usage7(50, 20, _R_SOON),
            "2": _usage7(10, 10, _R_LATER),
            "3": _usage7(10, 10, _R_LATEST),
        }
        counts: dict[str, int] = {}
        fetch_sets: list[set] = []
        real_collect = h.switcher.usage_entries_by_account

        def spying_collect(*args, **kwargs):
            fetch_sets.append(set(kwargs.get("fetch") or ()))
            return real_collect(*args, **kwargs)

        with patch.object(
            h.switcher, "usage_entries_by_account", side_effect=spying_collect
        ):
            for _ in range(4):  # t0, t60, t120, t180
                outcome = self._tick(h, counts, usage)
                assert outcome is TickOutcome.NO_ACTION
                h.clock.advance(60)
        # (a) HTTP volume identical to the baseline cadence under `best`.
        assert counts == {"1": 2, "2": 1, "3": 1}
        # (b) only the two baseline fetches ran (t0: the active and both due
        # candidates; t180: the active). An escalation would add a third.
        assert [f for f in fetch_sets if f] == [{"1", "2", "3"}, {"1"}]

    def test_consume_first_stale_target_holds_then_switches(
        self, temp_home, monkeypatch
    ):
        """Stale-after-escalation: when the phase-2 refetch cannot freshen the
        chosen target (Retry-After backoff), the freshness gate holds with
        stale-usage instead of switching on old data; once the backoff lapses
        a later tick freshens the target and the switch lands."""
        h = self._harness(temp_home, monkeypatch, strategy="consume-first")
        counts: dict[str, int] = {}
        # Populate the store while the active account resets soonest (holds).
        view_a = {
            "1": _usage7(50, 20, _R_SOON),
            "2": _usage7(10, 10, _R_LATER),
            "3": _usage7(10, 10, _R_LATEST),
        }
        self._tick(h, counts, view_a)          # t0: fetches 1, 2
        h.clock.advance(60)
        self._tick(h, counts, view_a)          # t60: fetches 3
        assert counts == {"1": 1, "2": 1, "3": 1}
        # #2 enters a Retry-After backoff; its stored entry ages past the
        # serve TTL (180s) while staying inside decision trust (300s).
        h.switcher._usage_store.record(
            {"2": FetchRecord(error="http-429", retry_after_s=600.0)},
            {"2": ("b@example.com", "")},
        )
        h.clock.advance(181)                   # t241
        h.events.clear()
        # The active refetch now reports the LATEST reset, so stored #2
        # (age 241: decision-trusted, no longer fresh) is the provisional
        # pick — but phase 2 cannot freshen it through the backoff.
        view_b = {
            "1": _usage7(50, 20, _R_LATEST),
            "2": _usage7(10, 10, _R_LATER),
            "3": _usage7(10, 10, _R_LATEST),
        }
        outcome = self._tick(h, counts, view_b)
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert "stale-usage" in reasons
        assert counts["2"] == 1  # the backoff kept every refetch off #2
        # Backoff lapses -> a later tick freshens #2 and the switch lands.
        h.events.clear()
        h.clock.advance(700)
        outcome = self._tick(h, counts, view_b)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "consume-first"

    def test_consume_first_held_target_switches_though_stale_by_ttl(
        self, temp_home, monkeypatch
    ):
        """A target reading adopted from another machine (`cswap
        import-usage`) stays decision-trusted while its hold lasts, but its
        own freshness (``SERVE_TTL_S``, 180s) ages out well before the hold
        does — and ``_row_eligible`` also refuses to refetch a held row, so
        the phase-2 refetch can never freshen it either. The freshness gate
        must accept a held reading too, or a held target past 180s old is
        refused as stale-usage for as long as the hold lasts."""
        h = self._harness(temp_home, monkeypatch, strategy="consume-first")
        counts: dict[str, int] = {}
        # Populate the store while the active account resets soonest (holds).
        view_a = {
            "1": _usage7(50, 20, _R_SOON),
            "2": _usage7(10, 10, _R_LATER),
            "3": _usage7(10, 10, _R_LATEST),
        }
        self._tick(h, counts, view_a)          # t0: fetches 1, 2
        h.clock.advance(60)
        self._tick(h, counts, view_a)          # t60: fetches 3
        assert counts == {"1": 1, "2": 1, "3": 1}
        # #2's reading is adopted from another machine: 30s old at hand-over
        # (fresher than #2's own t0 fetch, so `adopt` actually replaces it),
        # held for 480s more. By the time phase 2 re-checks it below, it has
        # aged past SERVE_TTL_S (180s) on its own.
        adopted = h.switcher._usage_store.adopt(
            {"2": (_usage7(10, 10, _R_LATER), 30.0)},
            {"2": ("b@example.com", "")},
            hold_s=480.0,
        )
        assert adopted == {"2"}  # premise: this is an ADOPTED reading
        h.clock.advance(181)                   # active's plan is due again
        h.events.clear()
        # The active refetch now reports the LATEST reset, so stored #2
        # (adopted, held, stale by TTL) is the provisional pick — phase 2
        # cannot freshen it (`_row_eligible` refuses a held row), so it must
        # be usable on the hold alone.
        view_b = {
            "1": _usage7(50, 20, _R_LATEST),
            "2": _usage7(10, 10, _R_LATER),
            "3": _usage7(10, 10, _R_LATEST),
        }
        outcome = self._tick(h, counts, view_b)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert "stale-usage" not in reasons

    def test_sentinel_slot_does_not_starve_the_other_alternates(
        self, temp_home, monkeypatch
    ):
        """A live session's refused credential makes #2 a fetch-path sentinel
        every tick (stamped, no request). A sentinel record moves none of
        the staleness the picker used to key on, so #2 was the stalest due
        row forever and #3 never got the one alternate poll per tick. The
        picker keys on the last attempt instead, which reserve() stamps on
        every claim, so the no-op pick rotates to the back of the queue and
        the healthy alternate is polled when due."""
        import time

        h = self._harness(temp_home, monkeypatch)
        session_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-session-2",
                "refreshToken": "rt-session-2",
                "expiresAt": int((time.time() + 7200) * 1000),
            },
        })
        session_dir_2 = h.switcher._session_dir("2", "b@example.com")
        monkeypatch.setattr(
            h.switcher,
            "_live_session_pids",
            lambda num, email: [4242] if str(num) == "2" else [],
        )
        counts: dict[str, int] = {}
        fetch_sets: list[set] = []
        real_collect = h.switcher.usage_entries_by_account

        def spying_collect(*args, **kwargs):
            # Each tick first reads the store with fetch=set(); only the
            # planned collections are of interest here.
            if kwargs.get("fetch"):
                fetch_sets.append(set(kwargs["fetch"]))
            return real_collect(*args, **kwargs)

        def network(num, email, creds, is_active=False, **kwargs):
            counts[num] = counts.get(num, 0) + 1
            if creds == session_creds:
                return oauth.UsageOutcome(None, error="http-401")
            return oauth.UsageOutcome(_usage(10))

        with (
            patch(
                "claude_swap.session.read_session_credentials",
                side_effect=lambda d: session_creds if d == session_dir_2 else None,
            ),
            patch("claude_swap.oauth.try_fetch_usage_for_account", side_effect=network),
            patch.object(
                h.switcher, "usage_entries_by_account", side_effect=spying_collect
            ),
        ):
            for _ in range(8):  # t0 .. t420
                assert h.engine.tick() is TickOutcome.NO_ACTION
                h.clock.advance(60)
        # The refused credential drew exactly one request, then its stamp held.
        assert counts["2"] == 1
        # The healthy alternate was polled (first at t0, again once due).
        assert counts.get("3", 0) >= 1
        # An idle tick still re-derives the stamped slot at zero request cost,
        # so a rotated credential is noticed on the next tick, not minutes later.
        # This engine polls every due alternate in one pass, so t0 fetches #3
        # alongside the rest instead of waiting its turn at t60.
        assert fetch_sets[:3] == [{"1", "2", "3"}, {"2"}, {"2"}]  # t0, t60, t120


class TestABareLoginHealsItsSlotThroughTheEngineTick:
    """THE ACCEPTANCE TEST: a bare ``/login`` as a managed slot's own roster
    identity, no ``cswap add``, no ``cswap switch``, some UNRELATED account
    recorded as active -- driven from ``AutoSwitchEngine.tick()`` itself
    (never from ``_resync_rotated_backup``/``_adopt_login_into_slot``
    directly), asserting the STORED BACKUP file changed.

    Call chain this exercises, top to bottom: ``tick()`` -> ``_tick_inner()``
    -> ``current = switcher.current_account_number()`` (switcher.py:1997 --
    reads the LIVE LABEL, "deliberately no fallback to the recorded
    activeAccountNumber", so a `/login` makes this the logged-in slot on the
    very next tick regardless of the roster's stored field) ->
    ``_collect_scheduled_usage(current, ...)`` -> ``usage_entries_by_account``
    -> ``_build_accounts_info()`` (also LIVE-LABEL-based ``is_active``) ->
    ``_collect_usage_entries`` -> ``_fetch_account_usage`` (is_active=True)
    -> ``_fetch_active_usage`` -> (network accepts the fresh login) ->
    ``_resync_rotated_backup`` -> the oracle confirms the live bytes are
    this slot's own identity -> writes the fresh credential into the slot's
    stored backup, without touching ``activeAccountNumber``.
    """

    def _harness(self, temp_home, monkeypatch):
        monkeypatch.setattr("claude_swap.switcher._FETCH_STAGGER_S", 0)
        h = EngineHarness(temp_home)
        h.seed(1, "m@example.com")   # "whatever unrelated account active"
        h.seed(2, "n@example.com")   # slot N
        monkeypatch.setattr(h.switcher, "_live_session_pids", lambda *a: [])
        return h

    def test_a_relogin_as_slot_n_heals_its_backup_without_moving_active(
        self, temp_home, monkeypatch,
    ):
        h = self._harness(temp_home, monkeypatch)
        # Slot N's STORED BACKUP holds the WRONG account's bytes (the field
        # defect this whole class is about).
        h.switcher._write_account_credentials("2", "n@example.com", json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-wrong", "refreshToken": "rt-wrong"}}
        ), attributed=True)
        assert h.active_number() == 1, "premise: an unrelated account is active"

        # A bare /login as slot N's OWN roster identity -- no cswap add, no
        # cswap switch.
        h.make_live("n@example.com", 2)

        def fake_fetch(num, email, creds, is_active=False, **kwargs):
            return oauth.UsageOutcome({"five_hour": {"pct": 1.0}})

        with (
            patch("claude_swap.oauth.try_fetch_usage_for_account",
                  side_effect=fake_fetch),
            patch("claude_swap.oauth.fetch_oauth_profile",
                  return_value={"uuid": "uuid-2", "email": "n@example.com",
                                "organizationUuid": ""}),
        ):
            h.engine.tick()

        got = h.switcher._read_account_credentials("2", "n@example.com")
        assert json.loads(got)["claudeAiOauth"]["refreshToken"] == "rt-live", (
            f"slot N's stored backup was not healed by the login: {got!r}"
        )
        assert h.active_number() == 1, (
            "the roster's active pointer moved onto the account someone "
            "merely logged into"
        )

    def test_a_relogin_as_a_different_managed_slot_heals_that_slot_instead(
        self, temp_home, monkeypatch,
    ):
        """CROSS-WIRE arm, same entry point: the live LABEL claims slot 2,
        but the oracle resolves the live BYTES to slot 3 -- a THIRD slot,
        distinct from both the label's slot and the currently-active one
        (1), so a pointer move onto the resolved owner cannot hide behind
        it already being active by coincidence. The credential must land in
        slot 3 (the resolved owner), never in slot 2 (what the label/config
        names), and the active pointer must still not move off slot 1."""
        h = self._harness(temp_home, monkeypatch)
        h.seed(3, "p@example.com")
        h.switcher._write_account_credentials("3", "p@example.com", json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-3-old", "refreshToken": "rt-3-old",
                               "refreshTokenExpiresAt": 1_000_000}}
        ), attributed=True)
        assert h.active_number() == 1

        # A bare /login: label says slot 2, but the live bytes (a LATER
        # login than slot 3's stored generation) resolve to slot 3.
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live",
                              "refreshTokenExpiresAt": 1_100_000},
        }))
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "n@example.com", "accountUuid": "uuid-2"},
        }))

        def fake_fetch(num, email, creds, is_active=False, **kwargs):
            return oauth.UsageOutcome({"five_hour": {"pct": 1.0}})

        with (
            patch("claude_swap.oauth.try_fetch_usage_for_account",
                  side_effect=fake_fetch),
            patch("claude_swap.oauth.fetch_oauth_profile",
                  # ...but the bytes resolve to slot 3's identity.
                  return_value={"uuid": "uuid-3", "email": "p@example.com",
                                "organizationUuid": ""}),
        ):
            h.engine.tick()

        got3 = h.switcher._read_account_credentials("3", "p@example.com")
        assert json.loads(got3)["claudeAiOauth"]["refreshToken"] == "rt-live", (
            f"the resolved owner's slot was not healed: {got3!r}"
        )
        got2 = h.switcher._read_account_credentials("2", "n@example.com")
        assert json.loads(got2)["claudeAiOauth"]["refreshToken"] == "rt-2", (
            f"the CONFIG's slot (2) was overwritten with the login instead "
            f"of leaving it to the resolved owner (3): {got2!r}"
        )
        assert h.active_number() == 1, (
            "the roster's active pointer moved off the unrelated active "
            "slot onto the resolved owner"
        )


class TestABareLoginToAnUnownedIdentityGetsItsOwnSlotThroughTheEngineTick:
    """The `_register_login_as_new_slot` sibling of the healing class above:
    the oracle resolves the live login to an identity NO slot owns at all
    (no matching uuid, no matching (email, org) pair anywhere in the
    roster) -- `_adopt_login_into_slot` registers it a brand-new slot.

    Same rule as the healing arms: a bare ``/login``, no
    ``cswap add``, no ``cswap switch``, must never move the roster's
    ``activeAccountNumber``. Creating the slot is enrolment; only a switch
    activates one, and nobody asked for a switch.
    """

    def _harness(self, temp_home, monkeypatch):
        monkeypatch.setattr("claude_swap.switcher._FETCH_STAGGER_S", 0)
        h = EngineHarness(temp_home)
        h.seed(1, "m@example.com")   # some unrelated account, already active
        h.seed(2, "n@example.com")   # the slot the CONFIG label claims
        monkeypatch.setattr(h.switcher, "_live_session_pids", lambda *a: [])
        return h

    def test_an_unowned_login_gets_its_own_slot_without_moving_active(
        self, temp_home, monkeypatch,
    ):
        h = self._harness(temp_home, monkeypatch)
        assert h.active_number() == 1, "premise: an unrelated account is active"

        # A bare /login: the CONFIG label claims slot 2's identity (so the
        # engine fetches usage for slot 2), but the server resolves the live
        # bytes to an account NO slot owns at all -- a personal account, or
        # one whose uuid/org no longer resolves to anything in the roster.
        h.make_live("n@example.com", 2)

        def fake_fetch(num, email, creds, is_active=False, **kwargs):
            return oauth.UsageOutcome({"five_hour": {"pct": 1.0}})

        with (
            patch("claude_swap.oauth.try_fetch_usage_for_account",
                  side_effect=fake_fetch),
            patch("claude_swap.oauth.fetch_oauth_profile",
                  return_value={"uuid": "uuid-new", "email": "new@example.com",
                                "organizationUuid": ""}),
        ):
            h.engine.tick()

        data = h.switcher._get_sequence_data()
        new_num = next(
            (num for num, acc in data["accounts"].items()
             if acc.get("email") == "new@example.com"),
            None,
        )
        assert new_num is not None, "the unowned identity was never given a slot"
        got_new = h.switcher._read_account_credentials(new_num, "new@example.com")
        assert json.loads(got_new)["claudeAiOauth"]["refreshToken"] == "rt-live", (
            f"the new slot did not receive the live login's credential: {got_new!r}"
        )
        assert h.active_number() == 1, (
            "a bare /login to an account no slot owned moved the roster's "
            "active pointer onto the newly-registered slot"
        )


class TestActiveStaleLanding:
    """Where the engine may go when a 429 keeps the active account's usage
    from being read (`_active_reading_blind`), one decision per tick."""

    @staticmethod
    def _blind(
        value: dict, now: float, age: float = 900.0, trusted: bool = True
    ) -> UsageEntry:
        """The active account: read ``age`` seconds ago, refused since.
        ``trusted`` is whether the store still serves that reading; it stops
        once the reading's window has reset."""
        return UsageEntry(
            last_good=value, fetched_at=now - age, age_s=age,
            consecutive_failures=3, last_error="http-429",
            backoff_until=now + 3000, trust_extended=trusted,
        )

    @staticmethod
    def _read(value: dict, now: float, age: float = 0.0, failures: int = 0):
        """A peer: read ``age`` seconds ago, ``failures`` refusals since."""
        return UsageEntry(
            last_good=value, fetched_at=now - age, age_s=age,
            consecutive_failures=failures,
            last_error="http-429" if failures else None,
            trust_extended=bool(failures),
        )

    def _harness(self, temp_home, accounts=2, **settings) -> EngineHarness:
        h = EngineHarness(temp_home, **{"unhealthy_ticks": 1, **settings})
        emails = ["a@example.com", "b@example.com", "c@example.com"]
        for num in range(1, accounts + 1):
            h.seed(num, emails[num - 1])
        h.make_live("a@example.com", 1)
        return h

    @pytest.mark.parametrize(
        "peer_pct, age, failures, lands",
        [
            # Read in this pass with room under its line. Under `best` the
            # frozen 70% is not compared against: 74% would not beat it.
            (74, 0.0, 0, True),
            (98, 0.0, 0, False),   # over its line
            (85, 0.0, 0, False),   # under it, by less than the margin
            (10, 200.0, 0, False),  # a reading older than the serve TTL
            (10, 60.0, 1, False),  # a recent reading, refused since
        ],
    )
    def test_only_a_measured_account_with_room_is_a_landing(
        self, temp_home, peer_pct, age, failures, lands
    ):
        h = self._harness(temp_home)
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._blind(_usage(70), now),
            "2": self._read(_usage(peer_pct), now, age, failures),
        })
        if lands:
            assert outcome is TickOutcome.SWITCHED
            switch = next(e for e in h.events if isinstance(e, SwitchEvent))
            assert switch.trigger == "active-stale"
            assert h.active_number() == 2
        else:
            # Staying is "nothing to do" for `--once`, never "blocked".
            assert outcome is TickOutcome.NO_ACTION
            assert h.active_number() == 1
            hold = [e for e in h.events if isinstance(e, NoSwitchEvent)]
            assert [e.reason for e in hold] == ["no-verified-target"]
            assert hold[0].detail == (
                "5h 70% read 15m ago, usage refresh rate-limited; staying: "
                "no other account has a recent reading with room to spare"
            )

    def test_the_landing_with_the_most_room_wins(self, temp_home):
        h = self._harness(temp_home, accounts=3)
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._blind(_usage(70), now),
            "2": self._read(_usage(40), now),
            "3": self._read(_usage(20), now),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_consume_first_lands_on_the_soonest_weekly_reset(self, temp_home):
        # Every measured account with room qualifies, a later reset than the
        # active's included: this is a move away, not the below-line nudge.
        h = self._harness(temp_home, accounts=3, strategy="consume-first")
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._blind(_usage7(20, 20, _R_SOON), now),
            "2": self._read(_usage7(10, 10, _R_LATEST), now),
            "3": self._read(_usage7(40, 40, _R_LATER), now),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_priority_lands_on_the_highest_tier(self, temp_home):
        h = self._harness(
            temp_home, accounts=3, strategy="priority-consume-first"
        )
        h.switcher.set_account_priority("3", 100)
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._blind(_usage7(20, 20, _R_SOON), now),
            "2": self._read(_usage7(10, 10, _R_SOON), now),
            "3": self._read(_usage7(40, 40, _R_LATER), now),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    @pytest.mark.parametrize(
        "trusted, known",
        [(True, "5h 70% read 15m ago"), (False, "no current reading")],
    )
    def test_a_blind_account_with_no_peer_says_why_it_stays(
        self, temp_home, trusted, known
    ):
        # Nowhere to go: "nothing to do" (exit code 2), never a "blocked" a
        # cron wrapper would act on, and not a bare "below-threshold" on a
        # reading that cannot show it. The same before and after the
        # reading's window resets inside the backoff.
        h = self._harness(temp_home, accounts=1)
        outcome = h.tick_with_entries(
            {"1": self._blind(_usage(70), h.clock.now, trusted=trusted)}
        )
        assert outcome is TickOutcome.NO_ACTION
        hold = [e for e in h.events if isinstance(e, NoSwitchEvent)]
        assert [e.reason for e in hold] == ["no-verified-target"]
        assert hold[0].detail.startswith(f"{known}, usage refresh rate-limited")

    def test_an_api_key_account_is_not_a_landing(self, temp_home):
        # The last resort is for an account that must be left. A blind one
        # last read below its line is not that.
        h = self._harness(temp_home, include_api_key_accounts=True)
        data = h.switcher._get_sequence_data()
        data["accounts"]["2"]["kind"] = "api_key"
        h.switcher._write_json(h.switcher.sequence_file, data)
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._blind(_usage(70), now),
            "2": UsageEntry(sentinel="api key"),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1

    def test_no_proactive_return_to_the_account_left_blind_until_it_is_read(
        self, temp_home
    ):
        # Account 1 was left on a frozen 70% and is still refused when
        # account 2 crosses its line. That 70% is the number nobody trusted,
        # so it is no landing for an ordinary move. The escape at the limit
        # keeps its rule: any account with quota beats a spent one.
        h = self._harness(temp_home)
        now = h.clock.now
        assert h.tick_with_entries({
            "1": self._blind(_usage(70), now),
            "2": self._read(_usage(10), now),
        }) is TickOutcome.SWITCHED
        h.clock.advance(400)  # past the cooldown
        h.events.clear()
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._blind(_usage(70), now, age=1300.0),
            "2": self._read(_usage(91), now),
        })
        assert outcome is TickOutcome.BLOCKED
        assert h.active_number() == 2
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "no-qualifying-candidate"
        ]
        outcome = h.tick_with_entries({
            "1": self._blind(_usage(70), now, age=1300.0),
            "2": self._read(_usage(100), now),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 1
        assert [
            e.trigger for e in h.events if isinstance(e, SwitchEvent)
        ] == ["at-limit"]

    def test_a_refresh_landing_while_the_peers_are_read_cancels_the_move(
        self, temp_home
    ):
        # Another surface reads the active account between this tick's own
        # collection and its reading of the peers. The reason to leave is
        # gone, so the move is too.
        h = self._harness(temp_home)
        now = h.clock.now
        before = {
            "1": self._blind(_usage(70), now),
            "2": self._read(_usage(10), now),
        }
        after = {**before, "1": self._read(_usage(12), now)}

        def entries_for(fetch=None, **kwargs):
            return after if fetch == {"2"} else before

        with patch.object(
            h.switcher, "usage_entries_by_account", side_effect=entries_for
        ):
            outcome = h.engine.tick()
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        assert h.engine._unhealthy_ticks == 0
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "active-usage-refreshed"
        ]

    def test_an_active_walled_while_the_peers_are_read_cancels_the_move(
        self, temp_home
    ):
        # A wall mark landing in that window is fresher than the frozen
        # reading, so it is not blind: the move is cancelled and the next tick
        # reads the wall and leaves at-limit.
        h = self._harness(temp_home)
        now = h.clock.now
        before = {
            "1": self._blind(_usage(70), now),
            "2": self._read(_usage(10), now),
        }
        after = {**before, "1": replace(before["1"], walled=True)}

        def entries_for(fetch=None, **kwargs):
            return after if fetch == {"2"} else before

        with patch.object(
            h.switcher, "usage_entries_by_account", side_effect=entries_for
        ):
            outcome = h.engine.tick()
        assert outcome is TickOutcome.NO_ACTION
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "active-usage-refreshed"
        ]

    @pytest.mark.parametrize("bar", ["escaped", "refused"])
    def test_a_barred_peer_is_not_a_landing(self, temp_home, bar):
        # The API refused model requests on the peer, or the engine escaped it
        # for `overloaded` (`overload_backoff`): every trigger skips it, and an
        # active-stale move, which may always stay, has no release either.
        h = self._harness(temp_home)
        now = h.clock.now
        peer = self._read(_usage(10), now)
        if bar == "escaped":
            h.engine._overload_backoff = {"2": now + 900.0}
        else:
            peer = replace(peer, refused_until=now + 900.0)
        outcome = h.tick_with_entries({"1": self._blind(_usage(70), now), "2": peer})
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "no-verified-target"
        ]

    def test_a_stopped_engine_does_not_read_the_landings(self, temp_home):
        # The landing read POSTs one-time refresh grants, so it is gated like
        # every other fetch: a stop landing after the plan read ends the tick.
        h = self._harness(temp_home)
        now = h.clock.now
        entries = {
            "1": self._blind(_usage(70), now), "2": self._read(_usage(10), now),
        }
        late: list = []

        def read(**kw):
            if h.engine._stop.is_set() and kw.get("fetch"):
                late.append(kw["fetch"])
            if "scheduled" in kw:  # the plan read, the last before the tick decides
                h.engine._stop.set()
            return entries

        with patch.object(h.switcher, "usage_entries_by_account", side_effect=read):
            h.engine.tick()
        assert late == []
        assert h.active_number() == 1

    def test_a_later_proactive_move_may_return_to_the_account_left_blind(
        self, temp_home
    ):
        # Account 1 was left on a reading nobody trusted (70%). When account
        # 2 then crosses its line, account 1 at a measured 80% is a fair
        # landing: the no-return bar must not hold it to the 70% it was left
        # at, or the engine sits on account 2 until its limit.
        h = self._harness(temp_home)
        now = h.clock.now
        assert h.tick_with_entries({
            "1": self._blind(_usage(70), now),
            "2": self._read(_usage(10), now),
        }) is TickOutcome.SWITCHED
        h.clock.advance(400)  # past the cooldown
        now = h.clock.now
        outcome = h.tick_with_entries({
            "1": self._read(_usage(80), now),
            "2": self._read(_usage(91), now),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 1
        assert [
            e.trigger for e in h.events if isinstance(e, SwitchEvent)
        ] == ["active-stale", "proactive"]


class TestApiKeyAccounts:
    def _mark_api_key(self, harness, num: int) -> None:
        data = harness.switcher._get_sequence_data()
        data["accounts"][str(num)]["kind"] = "api_key"
        harness.switcher._write_json(harness.switcher.sequence_file, data)

    def test_api_key_candidate_excluded_by_default(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "key@token.local")
        h.make_live("a@example.com", 1)
        self._mark_api_key(h, 2)
        outcome = h.tick_with_usage({"1": _usage(95), "2": "api key"})
        assert outcome is TickOutcome.BLOCKED
        assert h.active_number() == 1

    def test_api_key_is_last_resort_when_included(self, temp_home):
        h = EngineHarness(temp_home, include_api_key_accounts=True)
        h.seed(1, "a@example.com")
        h.seed(2, "key@token.local")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        self._mark_api_key(h, 2)
        # A qualifying OAuth candidate wins over the API key...
        outcome = h.tick_with_usage({
            "1": _usage(95), "2": "api key", "3": _usage(10),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_api_key_used_when_oauth_exhausted(self, temp_home):
        h = EngineHarness(temp_home, include_api_key_accounts=True)
        h.seed(1, "a@example.com")
        h.seed(2, "key@token.local")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        self._mark_api_key(h, 2)
        outcome = h.tick_with_usage({
            "1": _usage(100), "2": "api key", "3": _usage(100),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_active_api_key_idles_engine(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "key@token.local")
        h.seed(2, "b@example.com")
        h.make_live("key@token.local", 1)
        self._mark_api_key(h, 1)
        outcome = h.tick_with_usage({"1": "api key", "2": _usage(10)})
        assert outcome is TickOutcome.NO_ACTION
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "active-api-key"
        ]

    def test_the_overload_bar_applies_to_an_api_key_landing_too(
        self, temp_home, tmp_path, monkeypatch
    ):
        """The overload backoff recorded for an api-key departure must also
        bar that account from being chosen through the api-key LAST-RESORT
        fallback (reached only when no OAuth candidate ranks) -- otherwise
        a proactive tick with no OAuth alternative lands straight back on
        the api-key account still inside its bar, the case fix 1 forbids
        for OAuth.
        """
        h = EngineHarness(temp_home, include_api_key_accounts=True)
        h.seed(1, "a@example.com")
        h.seed(2, "key2@token.local")
        h.seed(4, "key4@token.local")
        self._mark_api_key(h, 2)
        self._mark_api_key(h, 4)
        h.make_live("key2@token.local", 2)
        h.set_active(2)
        h.engine.settings = replace(h.engine.settings, strategy="best")

        trace = tmp_path / "trace.log"
        trace.write_bytes(b"")  # armed, empty -- the first tick's baseline
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace)

        outcome = h.tick_with_usage({
            "1": _usage(10.0), "2": "api key", "4": "api key",
        })
        assert outcome is TickOutcome.NO_ACTION  # baseline tick

        # A 529 burst on the active api-key account (2) escapes it to the
        # OAuth account (1) -- the only candidate that outranks the
        # api-key last-resort -- and bars account 2 for OVERLOAD_BACKOFF_S.
        trace.write_bytes(
            b"".join(_trace_line(s) for s in [529, 529, 529, 200, 200])
        )
        outcome = h.tick_with_usage({
            "1": _usage(10.0), "2": "api key", "4": "api key",
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 1
        assert h.state()["leftTrigger"] == "overloaded"

        # Past the cooldown, still inside the 900s overload backoff. Active
        # account 1 crosses the threshold (a proactive trigger) with no
        # OAuth peer at all -- both other accounts are api-key -- forcing
        # the last-resort fallback. Account 2 is barred; account 4 is not.
        h.clock.advance(301.0)
        outcome = h.tick_with_usage({
            "1": _usage(92.0), "2": "api key", "4": "api key",
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 4, (
            "the api-key last-resort fallback landed on the account still "
            "inside its overload backoff instead of skipping to the other "
            "one available"
        )

    def test_the_overload_bar_release_for_api_key_is_scoped_too(
        self, temp_home, tmp_path, monkeypatch
    ):
        """The api-key last-resort fallback's own bar-release arm
        (`ordered = unbarred_api_key or api_key_candidates`) is scoped like
        the OAuth release in `_rank`: unscoped, it would drop the
        overload bar on EVERY trigger, including `proactive`. A fleet with
        TWO api-key candidates (see
        `test_the_overload_bar_applies_to_an_api_key_landing_too` above)
        never reaches the `or` arm at all when a second, unbarred candidate
        is around to satisfy `unbarred_api_key` on its own -- this is the
        ONE-candidate fixture that actually exercises it.
        """
        h = EngineHarness(temp_home, include_api_key_accounts=True)
        h.seed(1, "a@example.com")
        h.seed(2, "key2@token.local")
        self._mark_api_key(h, 2)
        h.make_live("key2@token.local", 2)
        h.set_active(2)
        h.engine.settings = replace(h.engine.settings, strategy="best")

        trace = tmp_path / "trace.log"
        trace.write_bytes(b"")  # armed, empty -- the first tick's baseline
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace)

        outcome = h.tick_with_usage({"1": _usage(10.0), "2": "api key"})
        assert outcome is TickOutcome.NO_ACTION  # baseline tick

        # A 529 burst on the active api-key account (2) escapes it to the
        # only OAuth candidate (1), and bars account 2 for OVERLOAD_BACKOFF_S.
        trace.write_bytes(
            b"".join(_trace_line(s) for s in [529, 529, 529, 200, 200])
        )
        outcome = h.tick_with_usage({"1": _usage(10.0), "2": "api key"})
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 1
        assert h.state()["leftTrigger"] == "overloaded"

        # Past the cooldown, still inside the 900s overload backoff. Active
        # account 1 crosses the threshold (a proactive trigger) with no
        # OAuth peer at all -- account 2 is the ONLY other account, and it
        # is barred. An unscoped release would fall back to it anyway,
        # landing straight back on the account it had just escaped.
        h.clock.advance(301.0)
        outcome = h.tick_with_usage({"1": _usage(92.0), "2": "api key"})
        assert h.active_number() == 1, (
            "a proactive tick released the barred api-key account through "
            "the unscoped last-resort fallback and landed back on it "
            "inside its own backoff"
        )
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert "no-comparison" in reasons, reasons


class TestFreshening:
    def test_near_expiry_target_is_refreshed_and_persisted(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 60_000)
        h.make_live("a@example.com", 1)

        rotated = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-2-new",
                "refreshToken": "rt-2-new",
                "expiresAt": int(h.clock() * 1000) + 3_600_000,
            }
        })
        live_creds_path = temp_home / ".claude" / ".credentials.json"
        live_before = live_creds_path.read_text()
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(rotated, None),
        ) as mock_refresh:
            outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})

        assert outcome is TickOutcome.SWITCHED
        mock_refresh.assert_called_once()
        # Freshening itself never touched the active store (the switch did,
        # afterwards, via _perform_switch): the rotated token must have gone
        # through the backup, and now be live.
        assert "sk-2-new" in live_creds_path.read_text()
        assert live_creds_path.read_text() != live_before

    def test_fresh_target_is_not_refreshed(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials"
        ) as mock_refresh:
            outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})
        assert outcome is TickOutcome.SWITCHED
        mock_refresh.assert_not_called()

    def test_invalid_grant_quarantines_and_tries_next(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=1)  # long expired
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ):
            outcome = h.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(20),
            })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3  # next candidate after 2 was quarantined
        q = next(e for e in h.events if isinstance(e, QuarantineEvent))
        assert (q.number, q.reason) == ("2", "invalid_grant")
        assert "2" in h.state()["quarantine"]

    def test_switch_time_dead_credential_advances_to_next_candidate(
        self, temp_home
    ):
        """`_freshen_target` only catches a NEAR-EXPIRY token (this case is
        about a credential the API has already revoked that isn't near
        expiry) — so both candidates here are seeded far from expiry, and
        the dead verdict can only come from `_perform_switch`'s own liveness
        probe, hit through `switch_to` inside `_perform`. The tick must
        still land on the second candidate in the same tick, not read the
        freshly-struck slot as `already-active`."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.seed(3, "c@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)

        def fake_probe(token: str, timeout_s: float = 5.0) -> bool | None:
            return {"sk-2": False, "sk-3": True}.get(token)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ), patch(
            "claude_swap.oauth.probe_oauth_profile_live", side_effect=fake_probe
        ):
            outcome = h.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(20),
            })

        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3  # landed on 3 in the SAME tick
        q = next(e for e in h.events if isinstance(e, QuarantineEvent))
        assert (q.number, q.reason) == ("2", "invalid_grant")
        dead_events = [
            e for e in h.events
            if isinstance(e, NoSwitchEvent) and e.reason == "invalid_grant"
        ]
        assert dead_events  # not read as "already-active"
        assert "2" in dead_events[0].detail
        assert "b@example.com" in dead_events[0].detail

    def test_switch_time_unconfirmed_credential_advances_without_quarantine(
        self, temp_home
    ):
        """A real 401 whose escalation cannot confirm dead-or-alive (consume
        lock contention, a transient refresh failure) raises
        `TargetCredentialUnconfirmed`, not `TargetCredentialDead` — the slot
        must not be struck on an inconclusive probe, but the tick still must
        not stop and read it as `already-active`: it advances to the next
        healthy candidate in the SAME tick, same as a confirmed-dead one."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.seed(3, "c@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)

        def fake_probe(token: str, timeout_s: float = 5.0) -> bool | None:
            return {"sk-2": False, "sk-3": True}.get(token)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ), patch(
            "claude_swap.oauth.probe_oauth_profile_live", side_effect=fake_probe
        ), patch.object(
            h.switcher, "consume_backup_grant",
            return_value=oauth.RefreshOutcome(None, "consume-busy"),
        ):
            outcome = h.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(20),
            })

        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3  # landed on 3 in the SAME tick
        assert "2" not in h.state().get("quarantine", {})  # not struck
        assert not any(isinstance(e, QuarantineEvent) for e in h.events)
        unconfirmed_events = [
            e for e in h.events
            if isinstance(e, NoSwitchEvent)
            and e.reason == "target-credential-unconfirmed"
        ]
        assert unconfirmed_events  # not read as "already-active"
        assert "2" in unconfirmed_events[0].detail
        assert "b@example.com" in unconfirmed_events[0].detail

    def test_switch_time_unpersisted_successor_warns_against_retry(
        self, temp_home
    ):
        """A confirmed 401 whose escalation POSTed and burned the grant, but
        whose successor reached neither the store nor the stash
        (`stashed=False`, the `consume-gate-unpersisted` corner), must not
        collapse into the same "try again shortly" advice as a pre-POST
        transient: the backup still holds the spent generation, so a retry
        re-POSTs it and earns a strike on the very next pass. session.py's
        `cswap run` path already gives the opposite advice for this exact
        outcome (`outcome.stashed` False) — the switch path must too."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.seed(3, "c@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)

        rotated = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-2-new",
                "refreshToken": "rt-2-new",
                "expiresAt": int(h.clock() * 1000) + 3_600_000,
            }
        })

        def fake_probe(token: str, timeout_s: float = 5.0) -> bool | None:
            return {"sk-2": False, "sk-3": True}.get(token)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ), patch(
            "claude_swap.oauth.probe_oauth_profile_live", side_effect=fake_probe
        ), patch.object(
            h.switcher, "consume_backup_grant",
            return_value=oauth.RefreshOutcome(
                rotated, "transient", stashed=False
            ),
        ):
            outcome = h.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(20),
            })

        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3  # landed on 3 in the SAME tick
        assert "2" not in h.state().get("quarantine", {})  # not struck HERE
        unconfirmed_events = [
            e for e in h.events
            if isinstance(e, NoSwitchEvent)
            and e.reason == "target-credential-unconfirmed"
        ]
        assert unconfirmed_events
        detail = unconfirmed_events[0].detail
        assert "Try again shortly" not in detail
        assert "storage failure" in detail or "re-login" in detail

    def test_switch_time_stashed_successor_advises_safe_retry(self, temp_home):
        """The other demoted shape: the successor DID reach the stash
        (`stashed=True`). Retrying is safe here — the next pass adopts it —
        so the advice must say so, and must differ from the unpersisted
        corner's warning above."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.seed(3, "c@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)

        rotated = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-2-new",
                "refreshToken": "rt-2-new",
                "expiresAt": int(h.clock() * 1000) + 3_600_000,
            }
        })

        def fake_probe(token: str, timeout_s: float = 5.0) -> bool | None:
            return {"sk-2": False, "sk-3": True}.get(token)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ), patch(
            "claude_swap.oauth.probe_oauth_profile_live", side_effect=fake_probe
        ), patch.object(
            h.switcher, "consume_backup_grant",
            return_value=oauth.RefreshOutcome(
                rotated, "transient", stashed=True
            ),
        ):
            outcome = h.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(20),
            })

        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3
        unconfirmed_events = [
            e for e in h.events
            if isinstance(e, NoSwitchEvent)
            and e.reason == "target-credential-unconfirmed"
        ]
        assert unconfirmed_events
        detail = unconfirmed_events[0].detail
        assert "stash" in detail.lower()
        assert "storage failure" not in detail

    def test_transient_failure_skips_without_quarantine(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=1)
        h.make_live("a@example.com", 1)
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "transient"),
        ):
            outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})
        assert outcome is TickOutcome.ERROR
        assert h.active_number() == 1
        assert not h.state().get("quarantine")
        assert any(isinstance(e, ErrorEvent) for e in h.events)

    def test_live_session_target_is_skipped_even_with_fresh_token(self, temp_home):
        # Auto never activates an account that has a live `cswap run` session:
        # dual refresh-token ownership with nobody reading the warning.
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)
        target_session_dir = h.switcher._session_dir("2", "b@example.com")
        (target_session_dir / "sessions").mkdir(parents=True)
        (target_session_dir / "sessions" / "s1.json").write_text(
            json.dumps({"pid": os.getpid()}), encoding="utf-8"
        )
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials"
        ) as mock_refresh:
            outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})
        assert outcome is TickOutcome.BLOCKED
        mock_refresh.assert_not_called()
        assert h.active_number() == 1

    def test_at_limit_says_a_running_session_is_not_rescued(self, temp_home):
        """A switch changes the DEFAULT login. It cannot move a session-mode
        instance, which runs with CLAUDE_CONFIG_DIR on its own profile and its
        own `.credentials.json` — so escaping a limit for the account a live
        `cswap run` is using leaves that session exactly as stuck as it was.

        The engine already asks about live sessions, but only about the slot it
        is switching TO (`_freshen_target`). It never asks about the one it is
        LEAVING, which is the session that is actually blocked. The switch then
        succeeds, the event says so, and the user is still at their limit with
        nothing in the output saying why.

        This does not make the switch wrong — the next session gets the healthy
        account. It makes the SILENCE wrong.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)
        # live pids for the ACTIVE slot only; the target must stay activatable
        # or _freshen_target skips it and there is no switch to inspect.
        with patch.object(
            h.switcher,
            "live_session_pids_for",
            side_effect=lambda num, email: [4242] if num == "1" else [],
        ):
            outcome = h.tick_with_usage({"1": _usage(100), "2": _usage(10)})
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"
        joined = " ".join(sw.warnings).lower()
        assert "4242" in joined and "session" in joined, (
            "the escape must say that the live session-mode instance on the "
            "account it just left is NOT moved by this switch — it names the "
            f"pid so the user can act on it. warnings were: {sw.warnings!r}"
        )

    def test_control_no_live_session_carries_no_such_warning(self, temp_home):
        """CONTROL. Without a live session on the active slot the warning must
        be absent — otherwise the message is decoration rather than a fact."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=int(h.clock() * 1000) + 3_600_000)
        h.make_live("a@example.com", 1)
        with patch.object(
            h.switcher, "live_session_pids_for", side_effect=lambda num, email: []
        ):
            outcome = h.tick_with_usage({"1": _usage(100), "2": _usage(10)})
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        joined = " ".join(sw.warnings).lower()
        assert "session-mode" not in joined, (
            f"no live session, so no live-session warning. got: {sw.warnings!r}"
        )

    def test_live_session_near_expiry_is_skipped(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=1)  # long expired
        h.make_live("a@example.com", 1)
        target_session_dir = h.switcher._session_dir("2", "b@example.com")
        (target_session_dir / "sessions").mkdir(parents=True)
        (target_session_dir / "sessions" / "s1.json").write_text(
            json.dumps({"pid": os.getpid()}), encoding="utf-8"
        )
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials"
        ) as mock_refresh:
            outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})
        assert outcome is TickOutcome.BLOCKED
        mock_refresh.assert_not_called()
        assert h.active_number() == 1


class TestQuarantineLifecycle:
    def test_quarantine_persists_across_engine_instances(self, harness):
        harness.engine._quarantine("2", "b@example.com", "invalid_grant")
        harness.events.clear()
        # "Across instances" means a restart: the old engine is gone before
        # the new one exists. Stopping it releases the LIVE lock, so the
        # successor comes up LIVE — a fresh engine that silently demoted
        # itself would prove nothing about quarantine persistence.
        harness.engine.stop()
        fresh_engine = harness._make_engine()
        assert not fresh_engine.dry_run
        usage = {"1": _usage(95), "2": _usage(0), "3": _usage(50)}
        with patch.object(
            harness.switcher,
            "usage_entries_by_account",
            return_value={
                num: _entry_for(value, harness.clock.now)
                for num, value in usage.items()
            },
        ):
            outcome = fresh_engine.tick()
        # 2 has the most headroom but is quarantined → 3 wins.
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_a_quarantine_recorded_blind_is_not_lifted_by_a_readable_tick(
        self, harness
    ):
        """Guarding the RELEASE is half of it: the RECORD can be blind too.

        A read that failed when the quarantine was written fingerprints as
        None -- the same value a genuinely ABSENT backup records -- and the
        release then reads any later readable credential as "the user
        replaced it". The credential here never changes.
        """
        store = harness.switcher._store
        real_read = store._read_account_credentials

        def unreadable(account_num, email, failed=None, cached=False):
            if account_num == "2":
                if failed is not None:
                    failed.append(True)
                return ""
            return real_read(account_num, email, failed, cached=cached)

        # Blind at RECORD time only; the read works for every later tick.
        with patch.object(
            store, "_read_account_credentials", side_effect=unreadable,
        ):
            assert harness.switcher._read_account_credentials_ex(
                "2", "b@example.com") == ("", True), (
                "premise: the record-time read must report the failed verdict"
            )
            harness.engine._quarantine("2", "b@example.com", "identity-conflict")

        entry = (harness.state().get("quarantine") or {}).get("2")
        assert entry is not None, "premise: the slot must be quarantined"
        # PREMISE that holds in BOTH worlds: the record is blind. Asserting
        # the flag here instead would fail before the harm on the unfixed
        # code, where the key does not exist at all.
        assert entry.get("refreshTokenFingerprint") is None, (
            "premise: the record-time read failed, so no generation was learned"
        )
        harness.events.clear()

        harness.tick_with_usage({
            "1": _usage(95), "2": _usage(0), "3": _usage(50),
        })

        assert "2" in (harness.state().get("quarantine") or {}), (
            "DEFECT: a quarantine whose generation was never learned was "
            "released on a compare against a value nobody measured. For an "
            "identity conflict nothing re-checks before the switch, so the "
            "engine lands on the barred slot with every gauge normal"
        )
        assert not any(isinstance(e, UnquarantineEvent) for e in harness.events)
        # ...and the readable tick BOUND it, so the slot is not stuck blind.
        bound = (harness.state().get("quarantine") or {}).get("2")
        assert bound.get("fingerprintUnknown") is False, (
            "the tick that could read it must bind the generation, or the "
            "slot can never be released by an ordinary re-login"
        )
        assert bound.get("refreshTokenFingerprint"), (
            "binding must record the generation it just read"
        )

    def test_the_documented_recovery_lifts_a_blind_quarantine(self, harness):
        """`--add-account --slot N` is the recovery the product prints.

        A blind record has no generation to compare against, so the bind
        that keeps a transient read failure from releasing it would also
        take the REPLACEMENT as the quarantine's own generation. Every
        later compare then matches and the slot stays barred with nothing
        said — the user follows the printed instruction and watches it do
        nothing. The roster's own stamp separates the two.
        """
        store = harness.switcher._store
        real_read = store._read_account_credentials

        def unreadable(account_num, email, failed=None, cached=False):
            if account_num == "2":
                if failed is not None:
                    failed.append(True)
                return ""
            return real_read(account_num, email, failed, cached=cached)

        with patch.object(
            store, "_read_account_credentials", side_effect=unreadable,
        ):
            harness.engine._quarantine("2", "b@example.com", "identity-conflict")

        entry = (harness.state().get("quarantine") or {}).get("2")
        # PREMISE, true in both worlds: the record carries no generation.
        assert entry is not None
        assert entry.get("refreshTokenFingerprint") is None

        # The recovery: a fresh login captured into the same slot.
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-recovered", "refreshToken": "rt-recovered",
            }}),
            attributed=True,
        )
        data = harness.switcher._get_sequence_data()
        data["accounts"]["2"]["added"] = "2099-01-01T00:00:00Z"
        harness.switcher._write_json(harness.switcher.sequence_file, data)
        # PREMISE: the re-add is recorded strictly after the quarantine.
        assert data["accounts"]["2"]["added"] > entry["at"]
        harness.events.clear()

        harness.tick_with_usage({
            "1": _usage(95), "2": _usage(0), "3": _usage(50),
        })

        assert "2" not in (harness.state().get("quarantine") or {}), (
            "DEFECT: the user ran the recovery the quarantine notice names "
            "and the tick bound the replacement as the quarantine's own "
            "generation instead of releasing on it, so the slot stays barred"
        )
        assert any(
            isinstance(e, UnquarantineEvent) for e in harness.events
        ), "the release must be announced"

    def test_an_import_recovery_lifts_a_blind_quarantine(
        self, harness, tmp_path
    ):
        """`--import --force` replaces a slot's credential too.

        The roster stamp is what separates a recovery from an unchanged
        slot, so every command that replaces the credential has to move it.
        Copying the bundle's stamp would record a fact about
        the EXPORT -- older than any later quarantine by construction -- so
        the bind would take the restored credential as the quarantine's own
        generation and the slot would stay barred. A second import writes the
        same bytes, so it would not free it either.
        """
        from claude_swap.transfer import import_accounts

        store = harness.switcher._store
        real_read = store._read_account_credentials

        def unreadable(account_num, email, failed=None, cached=False):
            if account_num == "2":
                if failed is not None:
                    failed.append(True)
                return ""
            return real_read(account_num, email, failed, cached=cached)

        # The quarantine is recorded first; the user reads the notice and acts
        # later. Freeze its stamp rather than race the import inside one second.
        with patch.object(store, "_read_account_credentials", side_effect=unreadable), \
             patch("claude_swap.autoswitch._now_iso", return_value="2024-06-01T00:00:00Z"):
            harness.engine._quarantine("2", "b@example.com", "identity-conflict")
        entry = (harness.state().get("quarantine") or {})["2"]
        at = entry["at"]
        assert entry["refreshTokenFingerprint"] is None, "premise: blind record"

        # A bundle exported on a healthy day: it carries the ORIGINAL added.
        bundle = {"version": 1, "accounts": [{
            "email": "b@example.com", "number": 2, "uuid": "uuid-2",
            "organizationUuid": "", "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
            "credentials": {"claudeAiOauth": {"accessToken": "sk-RESTORED",
                                              "refreshToken": "rt-RESTORED"}},
            "config": {"oauthAccount": {"emailAddress": "b@example.com",
                                        "accountUuid": "uuid-2"}},
        }]}
        f = tmp_path / "backup.json"
        f.write_text(json.dumps(bundle))
        import_accounts(harness.switcher, str(f), force=True)

        added = harness.switcher._get_sequence_data()["accounts"]["2"]["added"]
        restored = harness.switcher._read_account_credentials("2", "b@example.com")
        print(f"\nafter import: added={added!r}  at={at!r}  added>at={added > at}")
        print(f"credential restored: {'sk-RESTORED' in (restored or '')}")
        # PREMISES: the import really replaced the credential.
        assert "sk-RESTORED" in (restored or ""), "premise: the import must land"
        harness.events.clear()
        for i in range(3):
            harness.tick_with_usage({"1": _usage(95), "2": _usage(0), "3": _usage(50)})
        q = harness.state().get("quarantine") or {}
        print(f"after 3 ticks: quarantined={'2' in q}  unq events={sum(isinstance(e, UnquarantineEvent) for e in harness.events)}")
        assert "2" not in q, (
            "DEFECT: the user restored a working credential with the product's own "
            f"import and the slot is still barred: {q.get('2')}"
        )

    def test_a_swap_carries_the_bar_to_the_account_s_new_slot(self, harness):
        """The bar is on a slot; `swap` and `move` move the account.

        Both exchange the roster rows AND the credentials, so the barred
        lineage lands on another number while this one has correctly
        stopped being about it. Released there, it is back in rotation
        immediately -- and `_freshen_target` answers "ok" without
        consuming a grant, so nothing re-checks the identity before the
        engine switches into it.
        """
        from claude_swap.autoswitch import SwitchEvent

        harness.engine._quarantine("2", "b@example.com", "identity-conflict")
        assert "2" in (harness.state().get("quarantine") or {}), "premise: slot 2 barred"

        harness.switcher.swap_accounts("2", "3")
        roster = harness.switcher._get_sequence_data()["accounts"]
        print(f"\nafter swap: slot2={roster['2']['email']}  slot3={roster['3']['email']}")
        # PREMISE: the barred ACCOUNT is now at slot 3.
        assert roster["3"]["email"] == "b@example.com"

        harness.events.clear()
        harness.tick_with_usage({"1": _usage(95), "2": _usage(100), "3": _usage(0)})
        q = harness.state().get("quarantine") or {}
        switched = [e for e in harness.events if isinstance(e, SwitchEvent)]
        unq = [e for e in harness.events if isinstance(e, UnquarantineEvent)]
        print(f"quarantine={list(q)}  unq={len(unq)}  switched={[getattr(e,'number',None) for e in switched]}")
        print(f"active={harness.active_number()}")
        assert harness.active_number() != 3, (
            "DEFECT: the swap moved the barred lineage to slot 3 and the bar "
            "stayed on slot 2, where it was correctly dropped as account-replaced; "
            "one tick later the engine is logged in on the account it barred"
        )

    def test_a_bar_is_not_carried_onto_a_same_address_sibling(
        self, harness, temp_home
    ):
        """An address is not an account.

        The personal/org pattern puts one address in two slots, and the
        codebase keys accounts on the `(email, organizationUuid)` composite
        everywhere else. Carrying on the address alone moves the bar onto
        the sibling -- and a blind record then BINDS that sibling's own
        generation, so no later compare can ever lift it.
        """
        _seed_org_twin(harness, 4, "b@example.com", "org-acme")

        # BLIND at record time: with a generation recorded, the next tick's
        # ordinary compare releases the carried bar and the harm is invisible.
        store = harness.switcher._store
        real_read = store._read_account_credentials

        def unreadable(account_num, email, failed=None, cached=False):
            if account_num == "2":
                if failed is not None:
                    failed.append(True)
                return ""
            return real_read(account_num, email, failed, cached=cached)

        with patch.object(store, "_read_account_credentials", side_effect=unreadable):
            harness.engine._quarantine("2", "b@example.com", "identity-conflict")
        assert (harness.state()["quarantine"]["2"]).get("fingerprintUnknown") is True, (
            "premise: the record must be blind"
        )
        assert "2" in (harness.state().get("quarantine") or {}), "premise: slot 2 barred"
        # PREMISE: two slots share the email and differ only by org.
        r = harness.switcher._get_sequence_data()["accounts"]
        assert r["2"]["email"] == r["4"]["email"] and r["2"]["organizationUuid"] != r["4"]["organizationUuid"]

        harness.switcher.remove_account("2", assume_yes=True)
        harness.events.clear()
        for _ in range(4):
            harness.tick_with_usage({"1": _usage(95), "3": _usage(50), "4": _usage(0)})

        q = harness.state().get("quarantine") or {}
        unq = [e for e in harness.events if isinstance(e, UnquarantineEvent)]
        assert "4" not in q, (
            "DEFECT: the bar was carried onto slot 4, a DIFFERENT account that "
            "shares only the email; the blind-bind then wrote slot 4's own "
            "fingerprint so no later compare can lift it"
        )

    def test_two_barred_slots_that_exchanged_keep_both_bars(
        self, harness, temp_home
    ):
        """A slot that is vacating is a place a bar may move to.

        Excluding every quarantined slot makes each carry blind to the
        other exactly when both moved, so one swap drops both bars and the
        engine is free to switch into the account it barred.
        """
        _seed_org_twin(harness, 4, "b@example.com", "org-acme")

        harness.engine._quarantine("2", "b@example.com", "identity-conflict")
        harness.engine._quarantine("3", "c@example.com", "identity-conflict")
        q0 = harness.state().get("quarantine") or {}
        assert set(q0) == {"2", "3"}, f"premise: both barred, got {list(q0)}"

        harness.switcher.swap_accounts("2", "3")
        r = harness.switcher._get_sequence_data()["accounts"]
        harness.events.clear()
        harness.tick_with_usage({"1": _usage(95), "2": _usage(0), "3": _usage(0), "4": _usage(100)})

        q = harness.state().get("quarantine") or {}
        unq = [(e.number, e.reason) for e in harness.events if isinstance(e, UnquarantineEvent)]
        assert set(q) == {"2", "3"}, (
            "DEFECT: swapping two barred slots dropped BOTH bars -- each carry "
            f"could not see the other because it is itself quarantined: {list(q)}"
        )

    def test_a_legacy_record_never_carries_a_bar(self, harness):
        """A record written before the composite names an ADDRESS.

        On the personal/org pair it cannot say which slot now holds the
        barred account, and carrying on the address alone puts the bar on
        the sibling -- where the blind bind writes THAT account's own
        generation and no later compare can lift it. Releasing is what
        this did before the carry existed; a guess is not.
        """
        _seed_org_twin(harness, 4, "b@example.com", "org-acme")

        """Every record the code wrote BEFORE the composite landed has no org
        key, and nothing upgrades one."""
        _blind_quarantine(harness, "2", "b@example.com")
        # Make it LEGACY, exactly as a record written by the shipped code is.
        def strip(state):
            state["quarantine"]["2"].pop("organizationUuid", None)
        harness.engine._mutate_state(strip)
        entry = harness.state()["quarantine"]["2"]
        assert "organizationUuid" not in entry, "premise: the record is legacy"
        assert entry.get("fingerprintUnknown") is True, "premise: blind"

        harness.switcher.remove_account("2", assume_yes=True)
        harness.events.clear()
        for _ in range(4):
            harness.tick_with_usage({"1": _usage(95), "3": _usage(50), "4": _usage(0)})

        q = harness.state().get("quarantine") or {}
        unq = [e for e in harness.events if isinstance(e, UnquarantineEvent)]
        assert "4" not in q, (
            "DEFECT: a LEGACY record matched on the address alone and carried the "
            "bar onto the org sibling; the blind bind then wrote slot 4's own "
            "generation so no later compare can lift it"
        )

    def test_a_release_does_not_eat_a_bar_carried_onto_the_same_slot(
        self, harness
    ):
        """A slot whose own record has nowhere to go is released, and the
        same slot is a legal carry TARGET -- so popping after writing drops
        the bar that just arrived, with no event naming its account."""
        _seed_org_twin(harness, 4, "b@example.com", "org-acme")

        """A slot can be both a carry TARGET and its own release source."""
        _blind_quarantine(harness, "2", "b@example.com")
        _blind_quarantine(harness, "3", "c@example.com")
        assert set(harness.state()["quarantine"]) == {"2", "3"}, "premise"

        harness.switcher.swap_accounts("2", "3")
        harness.switcher.remove_account("2", assume_yes=True)   # c@ leaves
        r = harness.switcher._get_sequence_data()["accounts"]
        assert "3" in r and r["3"]["email"] == "b@example.com", "premise: b@ is at slot 3"
        harness.events.clear()
        harness.tick_with_usage({"1": _usage(95), "3": _usage(0), "4": _usage(100)})

        q = harness.state().get("quarantine") or {}
        unq = [(e.number, e.email, e.reason) for e in harness.events
               if isinstance(e, UnquarantineEvent)]
        sw = [e for e in harness.events if isinstance(e, SwitchEvent)]
        assert "3" in q, (
            "DEFECT: the bar on b@ was carried to slot 3 and then popped by slot "
            f"3's OWN release, with no event naming b@; unq={unq}"
        )
        assert harness.active_number() != 3, (
            "DEFECT: the engine switched into the account it barred"
        )

    def test_an_org_backfill_is_not_the_account_moving(self, harness, temp_home):
        """`_migrate_org_fields` backfills `organizationUuid` on a pre-org
        row, and every other caller reads the migrated roster. Reading the
        plain one at either end makes that backfill look like a move."""

        """`_quarantine` and the release read the UNMIGRATED roster; every other
        caller reads the migrated one, which backfills organizationUuid."""
        d = harness.switcher._get_sequence_data()
        d["accounts"]["3"].pop("organizationUuid", None)      # a pre-org roster row
        harness.switcher._write_json(harness.switcher.sequence_file, d)
        harness.switcher._write_account_config("3", "c@example.com", json.dumps(
            {"oauthAccount": {"emailAddress": "c@example.com", "accountUuid": "uuid-3",
                              "organizationUuid": "org-backfilled",
                              "organizationName": "Backfilled"}}))
        # PREMISE, true in BOTH worlds: the roster row carries no org yet.
        assert "organizationUuid" not in harness.switcher._get_sequence_data()[
            "accounts"]["3"]
        harness.engine._quarantine("3", "c@example.com", "invalid_grant")
        rec = harness.state()["quarantine"]["3"]

        harness.switcher._get_sequence_data_migrated()        # the backfill any command runs
        row = harness.switcher._get_sequence_data()["accounts"]["3"]
        assert row.get("organizationUuid") == "org-backfilled", "premise: the backfill ran"
        harness.events.clear()
        harness.tick_with_usage({"1": _usage(95), "2": _usage(50), "3": _usage(0), "4": _usage(50)})

        q = harness.state().get("quarantine") or {}
        unq = [(e.number, e.reason) for e in harness.events if isinstance(e, UnquarantineEvent)]
        assert "3" in q, (
            f"DEFECT: an org BACKFILL read as the account moving and released a "
            f"standing bar with the false reason account-replaced; unq={unq}"
        )

    def test_an_unreadable_backup_does_not_lift_a_quarantine(self, harness):
        """"Could not read it" is not "the user replaced it".

        The plain reader answers "" for a failed read and for an absent one
        alike, so one locked Keychain or one EACCES fingerprints as None,
        differs from the recorded value, and drops the quarantine for good.
        An identity-conflict quarantine dropped that way does not re-arm.
        """
        harness.engine._quarantine("2", "b@example.com", "identity-conflict")
        assert "2" in (harness.state().get("quarantine") or {}), (
            "premise: the slot must start quarantined"
        )
        harness.events.clear()

        # Patched at the STORE, the one reader BOTH paths go through, so the
        # case exercises the same failure whichever reader the code uses --
        # a patch on the `_ex` variant alone would leave the plain reader
        # answering the real credential and the case would pass for the
        # wrong reason.
        store = harness.switcher._store
        real_read = store._read_account_credentials

        def unreadable(account_num, email, failed=None, cached=False):
            if account_num == "2":
                if failed is not None:
                    failed.append(True)
                return ""
            return real_read(account_num, email, failed, cached=cached)

        with patch.object(
            store, "_read_account_credentials", side_effect=unreadable,
        ):
            # PREMISE: both readers now report the canonical failed-read
            # verdicts, or this case is not about an unreadable backup.
            assert harness.switcher.read_account_credentials(
                "2", "b@example.com") == ""
            assert harness.switcher._read_account_credentials_ex(
                "2", "b@example.com") == ("", True)
            harness.tick_with_usage({
                "1": _usage(95), "2": _usage(0), "3": _usage(50),
            })

        assert "2" in (harness.state().get("quarantine") or {}), (
            "DEFECT: a transient read failure released the quarantine. The "
            "reason recorded is `credentials-replaced`, which is false, and "
            "for an identity conflict nothing re-checks before the switch: "
            "the engine then switches onto the barred slot with every gauge "
            "reading normal"
        )
        assert not any(isinstance(e, UnquarantineEvent) for e in harness.events)

    def test_replaced_credentials_lift_quarantine(self, harness):
        harness.engine._quarantine("2", "b@example.com", "invalid_grant")
        # User re-logged in and re-captured the slot: new refresh token.
        harness.switcher._write_account_credentials(
            "2",
            "b@example.com",
            json.dumps({
                "claudeAiOauth": {"accessToken": "sk-2b", "refreshToken": "rt-2b"},
            }),
        )
        harness.events.clear()
        outcome = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(0), "3": _usage(50),
        })
        assert any(isinstance(e, UnquarantineEvent) for e in harness.events)
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2
        assert "2" not in (harness.state().get("quarantine") or {})

    def test_state_lock_preserves_concurrent_writes(self, harness):
        # Simulate another engine writing between our read and our write: the
        # RMW under the state lock must preserve its quarantine entry.
        harness.engine._mutate_state(
            lambda s: s.setdefault("quarantine", {}).update(
                {"3": {"email": "c@example.com", "reason": "invalid_grant",
                       "at": "x", "refreshTokenFingerprint": None}}
            )
        )
        harness.engine._mutate_state(lambda s: s.update(lastSwitchAt=123.0))
        state = harness.state()
        assert state["lastSwitchAt"] == 123.0
        assert "3" in state["quarantine"]


class TestDryRunAndNoOp:
    def test_dry_run_mutates_nothing(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        h.engine = h._make_engine(dry_run=True)
        live_before = (temp_home / ".claude" / ".credentials.json").read_text()

        outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})

        assert outcome is TickOutcome.SWITCHED
        switch = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert switch.dry_run is True
        assert h.active_number() == 1  # unchanged
        assert (temp_home / ".claude" / ".credentials.json").read_text() == live_before
        assert h.state() == {}  # no lastSwitchAt recorded

    def test_dry_run_never_freshens_or_quarantines(self, temp_home):
        # A near-expiry target would normally be refreshed (a real token
        # rotation) and a dead one quarantined (a state write). Dry-run must
        # stop at the decision: no network, no writes of any kind.
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=1)  # long expired
        h.make_live("a@example.com", 1)
        h.engine = h._make_engine(dry_run=True)
        backup_before = h.switcher.read_account_credentials("2", "b@example.com")

        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials"
        ) as mock_refresh:
            outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})

        assert outcome is TickOutcome.SWITCHED  # reported the would-switch
        mock_refresh.assert_not_called()
        assert h.switcher.read_account_credentials("2", "b@example.com") == backup_before
        assert h.state() == {}  # no quarantine, no lastSwitchAt

    def test_dry_run_does_not_release_quarantines(self, temp_home):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        h.engine._quarantine("2", "b@example.com", "invalid_grant")
        # Replace the credential — a real tick would lift the quarantine.
        h.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {"accessToken": "n", "refreshToken": "n"}}),
        )
        h.events.clear()
        h.engine = h._make_engine(dry_run=True)
        state_before = h.state()

        outcome = h.tick_with_usage({"1": _usage(95), "2": _usage(10)})

        assert not any(isinstance(e, UnquarantineEvent) for e in h.events)
        assert h.state() == state_before  # state file untouched
        # And the still-recorded quarantine keeps 2 out of the dry-run plan.
        assert outcome is TickOutcome.BLOCKED

    def test_already_active_result_is_noop(self, harness):
        with patch.object(
            harness.switcher,
            "switch_to",
            return_value={"switched": False, "reason": "already-active"},
        ):
            outcome = harness.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(50),
            })
        assert outcome is TickOutcome.NO_ACTION
        assert "lastSwitchAt" not in harness.state()


class TestEventsShape:
    def test_every_event_has_envelope(self, harness):
        harness.tick_with_usage({"1": _usage(95), "2": _usage(10), "3": _usage(50)})
        assert harness.events
        for event in harness.events:
            payload = event.to_json()
            assert payload["schemaVersion"] == 1
            assert payload["event"] == event.kind
            assert payload["ts"].endswith("Z")

    def test_switch_event_refs_match_account_ref_shape(self, harness):
        harness.tick_with_usage({"1": _usage(95), "2": _usage(10), "3": _usage(50)})
        switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
        payload = switch.to_json()
        assert payload["from"] == {"number": 1, "email": "a@example.com"}
        assert payload["to"] == {"number": 2, "email": "b@example.com"}

    def test_poll_event_human_line(self, harness):
        harness.tick_with_usage({"1": _usage(42), "2": _usage(10), "3": None})
        poll = next(e for e in harness.events if isinstance(e, PollEvent))
        line = poll.human()
        assert "Account-1" in line and "42% used" in line
        # Others show per-window pcts, not just the ambiguous binding pct.
        assert "#2: 5h 10% · 7d 0%" in line
        assert "#3: ?" in line

    def test_poll_event_windows_match_the_decision_set(self, temp_home):
        # Scoped windows appear only when configured: rendering an ignored
        # Fable 100% next to a switch onto that account would read as a bug.
        usage = {
            "1": _usage(42),
            "2": {
                "five_hour": {"pct": 3.0},
                "seven_day": {"pct": 89.0},
                "scoped": [{"name": "Fable", "pct": 21.0}],
            },
        }

        def build(**kw):
            h = EngineHarness(temp_home, **kw)
            h.seed(1, "a@example.com")
            h.seed(2, "b@example.com")
            h.make_live("a@example.com", 1)
            return h

        plain = build()
        plain.tick_with_usage(usage)
        poll = next(e for e in plain.events if isinstance(e, PollEvent))
        assert "#2: 5h 3% · 7d 89%" in poll.human()
        assert "Fable" not in poll.human()
        assert poll.to_json()["windowsPct"]["2"] == {"5h": 3.0, "7d": 89.0}

        modeled = build(model="Fable")
        modeled.tick_with_usage(usage)
        poll = next(e for e in modeled.events if isinstance(e, PollEvent))
        assert "#2: 5h 3% · 7d 89% · Fable 21%" in poll.human()
        assert poll.to_json()["windowsPct"]["2"] == {
            "5h": 3.0, "7d": 89.0, "Fable": 21.0,
        }


class TestRunLoop:
    def test_loop_ticks_until_stopped(self, harness):
        ticks = []

        def fake_tick():
            ticks.append(1)
            if len(ticks) >= 2:
                harness.engine.stop()
            return TickOutcome.NO_ACTION

        with patch.object(harness.engine, "tick", side_effect=fake_tick), \
             patch.object(harness.engine._wake, "wait", return_value=None):
            assert harness.engine.run_loop() == 0
        assert len(ticks) == 2

    def test_loop_logs_settings_keys_nothing_reads_once(self, harness, caplog):
        settings_path(harness.switcher.backup_dir).write_text(
            json.dumps({"autoswitch": {"threshold": 98.0, "hysteresisPCT": 5}})
        )
        ticks = []

        def fake_tick():
            ticks.append(1)
            if len(ticks) >= 3:
                harness.engine.stop()
            return TickOutcome.NO_ACTION

        with patch.object(harness.engine, "tick", side_effect=fake_tick), \
             patch.object(harness.engine._wake, "wait", return_value=None), \
             caplog.at_level(logging.WARNING, logger="claude-swap"):
            assert harness.engine.run_loop() == 0
        assert len(ticks) == 3
        assert [
            message
            for message in (r.getMessage() for r in caplog.records)
            if message.startswith("settings.json:")
        ] == [
            "settings.json: 'autoswitch.hysteresisPCT' is not a key this version "
            "reads, so it has no effect; did you mean autoswitch.hysteresisPct?"
        ]

    def test_loop_survives_raising_tick(self, harness):
        calls = []

        def raising_inner():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            harness.engine.stop()
            return TickOutcome.NO_ACTION

        with patch.object(
            harness.engine, "_tick_inner", side_effect=raising_inner
        ), patch.object(harness.engine._wake, "wait", return_value=None):
            harness.engine.run_loop()
        assert len(calls) == 2
        assert any(isinstance(e, ErrorEvent) for e in harness.events)

    def test_next_delay_exception_retry_keeps_the_thundering_herd_jitter(
        self, harness
    ):
        """`tick()` documents "never raises" and has its own safety net, so
        run_loop's outer except is for `_next_delay`/the sleep emit, not for
        `tick()` -- it cannot retry through `_next_delay` on ITS OWN
        exception, but the flat `interval_seconds` fallback that replaced it
        must not drop the +-10% jitter `_next_delay` exists to add, or every
        machine erroring on the same upstream fault polls it in lockstep."""
        calls = []

        def fake_next_delay(outcome):
            calls.append(outcome)
            if len(calls) == 1:
                raise RuntimeError("boom")
            harness.engine.stop()
            return 0

        waits = []

        with patch.object(
            harness.engine, "tick", return_value=TickOutcome.NO_ACTION
        ), patch.object(
            harness.engine, "_next_delay", side_effect=fake_next_delay
        ), patch.object(
            harness.engine._wake, "wait", side_effect=lambda d=None: waits.append(d)
        ), patch("random.random", return_value=0.0):
            harness.engine.run_loop()
        assert waits[0] == pytest.approx(
            harness.engine.settings.interval_seconds * 0.9
        )

    def test_stop_before_start_is_not_lost(self, harness):
        # A stop() issued before the worker thread enters run_loop must not
        # be cleared away: the loop exits without a single tick.
        harness.engine.stop()
        with patch.object(harness.engine, "tick") as tick:
            assert harness.engine.run_loop() == 0
        tick.assert_not_called()

    def test_loop_survives_a_raising_next_delay(self, harness):
        """`_next_delay` and the sleep emit sit AFTER `tick()`'s own guard —
        a raise there must not escape `run_loop` unseen (`exit_on_error=False`
        would kill the TUI worker with nothing printed anywhere)."""
        calls = []

        def fake_next_delay(outcome):
            calls.append(outcome)
            if len(calls) == 1:
                raise RuntimeError("boom")
            harness.engine.stop()
            return 0

        with patch.object(
            harness.engine, "tick", return_value=TickOutcome.NO_ACTION
        ), patch.object(
            harness.engine, "_next_delay", side_effect=fake_next_delay
        ), patch.object(harness.engine._wake, "wait", return_value=None):
            assert harness.engine.run_loop() == 0
        assert len(calls) == 2
        assert any(isinstance(e, ErrorEvent) for e in harness.events)

    def test_normal_stop_leaves_no_engine_stopped_line(self, harness):
        # CONTROL for the exit-cleanup below: `stop()` already released the
        # LIVE lock and this exit is expected, so run_loop's own cleanup must
        # stay silent here — the guard that fires for every OTHER exit must
        # not fire for this one too. Read via `on_event` (unconditional),
        # not the decision log: `stop()` sets `dry_run = True`, which gates
        # the log write on its own and would pass this even unguarded.
        harness.engine.stop()
        assert harness.engine.run_loop() == 0
        assert not any(
            isinstance(e, ErrorEvent) and e.message.startswith("engine stopped:")
            for e in harness.events
        )

    def test_lock_drops_even_if_the_exit_announcement_raises(self, temp_home):
        """The exit's decision-log write sits ahead of the release -- nothing
        that can raise may sit between the exit and the release, or a process
        that cannot log its own death keeps `.auto-live.lock` forever, which is
        the exact bug this exit cleanup exists to close. The write is
        swallowed, so the loop still returns 0. Faked here (today's
        `RotatingFileHandler` swallows its own write errors via
        `Handler.handleError`) as an ordering pin against a future logger that
        does not."""
        h = EngineHarness(temp_home, decision_log=True)
        engine = h.engine
        assert engine._live_lock is not None, "premise: this engine is LIVE"

        class _BoomLogger:
            def info(self, *a, **kw):
                raise OSError("disk full")

        engine._decisions = _BoomLogger()
        engine._consumer_gone = True
        assert engine.run_loop() == 0
        assert engine._live_lock is None

    def test_lock_drops_even_if_the_exit_announcement_is_interrupted(self, temp_home):
        """`except Exception` does not catch a KeyboardInterrupt in the exit's
        decision-log write; the flip and the release still run."""
        h = EngineHarness(temp_home, decision_log=True)
        engine = h.engine
        assert engine._live_lock is not None, "premise: this engine is LIVE"

        class _InterruptLogger:
            def info(self, *a, **kw):
                raise KeyboardInterrupt

        engine._decisions = _InterruptLogger()
        engine._consumer_gone = True
        with pytest.raises(KeyboardInterrupt):
            engine.run_loop()
        assert engine._live_lock is None
        assert engine.dry_run is True

    def test_stop_initiated_exit_does_not_also_touch_the_live_lock(
        self, harness, monkeypatch
    ):
        """`stop()` releases under `_stop_lock` and decides `dry_run` itself
        (autoview's LIVE badge reads `not dry_run`). If run_loop's own
        cleanup ALSO calls `_release_live()` on this exit, the two race for
        `_live_lock`: `stop()` can find it already `None` and skip
        `dry_run = True`, leaving a dead engine badged LIVE."""
        engine = harness.engine
        calls = []
        monkeypatch.setattr(engine, "_release_live", lambda: calls.append(1))
        engine.stop()
        assert engine.run_loop() == 0
        assert calls == [], "run_loop must leave the LIVE release to stop()"

    def test_wake_during_tick_cuts_the_following_sleep_short(self, harness):
        # No wait patching on purpose: if the clear-at-top ordering were
        # wrong (wake cleared after the wait), the wake fired during tick 1
        # would be lost and the loop would block on the real 60s sleep —
        # caught by the join timeout instead of hanging the suite.
        ticks: list[int] = []

        def fake_tick():
            ticks.append(1)
            if len(ticks) == 1:
                harness.engine.wake()  # e.g. apply_threshold landed mid-tick
            else:
                harness.engine.stop()
            return TickOutcome.NO_ACTION

        with patch.object(harness.engine, "tick", side_effect=fake_tick):
            worker = threading.Thread(target=harness.engine.run_loop)
            worker.start()
            worker.join(timeout=10)
            finished = not worker.is_alive()
            harness.engine.stop()  # unblock a failing loop before asserting
            worker.join(timeout=5)
        assert finished
        assert len(ticks) == 2

    def test_blocked_with_reset_rechecks_at_exhausted_cadence(self, harness):
        harness.engine._sleep_until_ts = harness.clock() + 1800
        delay = harness.engine._next_delay(TickOutcome.BLOCKED)
        assert delay == poll_policy.EXHAUSTED_INTERVAL_S

    def test_blocked_exhausted_without_reset_uses_fallback(self, harness):
        harness.engine._sleep_until_ts = None
        harness.engine._blocked_wait_long = True
        assert harness.engine._next_delay(TickOutcome.BLOCKED) == 300.0

    def test_blocked_on_resolvable_condition_keeps_normal_cadence(self, harness):
        harness.engine._sleep_until_ts = None
        harness.engine._blocked_wait_long = False
        delay = harness.engine._next_delay(TickOutcome.BLOCKED)
        assert 0.9 * 60 <= delay <= 1.1 * 60

    def test_normal_delay_is_jittered_interval(self, harness):
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 60 <= delay <= 1.1 * 60

    def test_sleep_cap(self, harness):
        harness.engine._sleep_until_ts = harness.clock() + 50 * 3600
        assert (
            harness.engine._next_delay(TickOutcome.BLOCKED)
            == poll_policy.EXHAUSTED_INTERVAL_S
        )


class TestLoopObeysThePollPlan:
    """The loop must not oversleep the plan the planner wrote.

    When the active account burns near the threshold the planner tightens its
    row to URGENT_INTERVAL_S so the crossing is caught quickly. The loop used
    to sleep ``interval_seconds`` regardless, so on any machine configured
    slower than the plan (360s here, the default) that plan could not be
    honoured: the row could be due for a long time while the engine still
    had most of its sleep left, and the account would sit over the threshold
    until the process was restarted by hand.
    """

    def _plan(self, harness, *, due_in: float, num: str | None = None) -> None:
        if num is None:
            num = harness.engine.switcher.current_account_number()
        real = harness.engine.switcher.usage_entries_by_account

        def patched(fetch=frozenset(), **kw):
            entries = dict(real(fetch=fetch, **kw))
            entries[num] = replace(
                entries[num], next_poll_at=harness.clock() + due_in
            )
            return entries

        harness.engine.switcher.usage_entries_by_account = patched

    def test_sleep_is_cut_to_the_rows_next_poll(self, harness):
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        self._plan(harness, due_in=60.0)
        # Pre-fix this returned ~360s and the 60s plan silently ran late.
        assert harness.engine._next_delay(TickOutcome.NO_ACTION) == 60.0

    def test_never_sleeps_below_the_planners_own_floor(self, harness):
        """A row already overdue must not spin: the floor is the rate budget."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        self._plan(harness, due_in=-500.0)
        assert (
            harness.engine._next_delay(TickOutcome.NO_ACTION)
            == poll_policy.URGENT_INTERVAL_S
        )

    def test_a_relaxed_plan_never_lengthens_the_sleep(self, harness):
        """Only ever shortens — a distant plan must not stretch the cadence
        past what the user configured."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        self._plan(harness, due_in=3600.0)
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 360 <= delay <= 1.1 * 360

    def test_a_store_failure_leaves_the_cadence_alone(self, harness):
        def boom(*a, **k):
            raise RuntimeError("store unreadable")

        harness.engine.switcher.usage_entries_by_account = boom
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 60 <= delay <= 1.1 * 60

    def test_a_candidates_sooner_plan_shortens_the_sleep(self, harness):
        """A reset-driven wake is written to a CANDIDATE's own row
        (`plan_after_fetch`), not only the active account's — the loop must
        wake for it instead of oversleeping to the active row's cadence."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        current = harness.engine.switcher.current_account_number()
        candidate = "2" if current != "2" else "3"
        self._plan(harness, due_in=60.0, num=candidate)
        assert harness.engine._next_delay(TickOutcome.NO_ACTION) == 60.0

    def test_a_candidates_distant_plan_does_not_shorten_the_sleep(self, harness):
        """A candidate's plan far in the future must not pull the sleep in
        at all — only a SOONER plan (active or candidate) may shorten it."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        current = harness.engine.switcher.current_account_number()
        candidate = "2" if current != "2" else "3"
        self._plan(harness, due_in=3600.0, num=candidate)
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 360 <= delay <= 1.1 * 360

    def test_a_quarantined_candidates_frozen_plan_never_pins_the_floor(
        self, harness
    ):
        """A row `due_candidate` will never fetch again (quarantined, here
        via authDeadStrikes) must not vote: `record()` only writes
        `nextPollAt` on its success branch, so a quarantined row's plan is
        frozen at whatever it was when it stopped being fetched — counting
        it would pin the loop at URGENT_INTERVAL_S forever instead of the
        configured cadence."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        current = harness.engine.switcher.current_account_number()
        quarantined = "2" if current != "2" else "3"
        path = harness.switcher._usage_store.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schemaVersion": 2,
            "accounts": {
                quarantined: {
                    "email": f"{'b' if quarantined == '2' else 'c'}@example.com",
                    "organizationUuid": "",
                    "authDeadStrikes": 2,  # one is doubted: the row has a reading
                    "consecutiveFailures": 5,
                    "lastError": "invalid_grant",
                    "backoffUntil": 0.0,
                    "fetchedAt": harness.clock.now - 1000.0,
                    "nextPollAt": harness.clock.now - 500.0,
                    "lastGood": {"five_hour": {"pct": 10.0}},
                }
            },
        }))
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 360 <= delay <= 1.1 * 360, (
            f"a quarantined row's frozen next_poll_at pinned the sleep at "
            f"{delay}, not the configured 360s cadence"
        )

    def test_a_capped_candidates_frozen_plan_never_pins_the_floor(
        self, harness
    ):
        """A row already at its hourly ATTEMPTS_PER_HOUR_MAX cap is the same
        "cannot be fetched this pass" shape `due_candidate` already refuses
        (`reserve()` would refuse it too) — it must not vote here either, or
        an overdue-but-capped row pins the sleep at the floor for as long as
        its attempt window stays full."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        current = harness.engine.switcher.current_account_number()
        capped = "2" if current != "2" else "3"
        path = harness.switcher._usage_store.path
        path.parent.mkdir(parents=True, exist_ok=True)
        now = harness.clock.now
        path.write_text(json.dumps({
            "schemaVersion": 2,
            "accounts": {
                capped: {
                    "email": f"{'b' if capped == '2' else 'c'}@example.com",
                    "organizationUuid": "",
                    "attempts": [now - 10.0] * poll_policy.ATTEMPTS_PER_HOUR_MAX,
                    "fetchedAt": now - 1000.0,
                    "nextPollAt": now - 500.0,
                    "lastGood": {"five_hour": {"pct": 10.0}},
                }
            },
        }))
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 360 <= delay <= 1.1 * 360, (
            f"a capped row's overdue plan pinned the sleep at {delay}, not "
            f"the configured 360s cadence"
        )

    def test_a_disabled_slots_frozen_plan_never_pins_the_floor(self, harness):
        """A slot taken out of rotation by `cswap disable` is dropped from
        `switchable_account_numbers()`, not from the usage store — its own
        row is never touched, so a plan left behind from before it was
        disabled is frozen exactly like a quarantined row's, by a mechanism
        no per-entry store predicate (sentinel/backoff/token_dead) sees."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        current = harness.engine.switcher.current_account_number()
        disabled = "2" if current != "2" else "3"
        harness.switcher.set_account_disabled(disabled, True)
        self._plan(harness, due_in=-500.0, num=disabled)
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 360 <= delay <= 1.1 * 360, (
            f"a disabled slot's frozen next_poll_at pinned the sleep at "
            f"{delay}, not the configured 360s cadence"
        )

    def test_no_current_account_never_pins_the_floor(self, harness):
        """`current is None` (unmanaged or absent login) is a TICK-class
        exemption: `tick()` returns NO_ACTION before `_collect_scheduled_
        usage` ever runs, so no candidate can be fetched this tick at all —
        a switchable, unquarantined candidate's past-due plan can never be
        honoured and must not vote."""
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=360.0
        )
        harness.engine.switcher.current_account_number = lambda: None
        self._plan(harness, due_in=-500.0, num="2")
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert 0.9 * 360 <= delay <= 1.1 * 360, (
            f"an unmanaged login still let a candidate's frozen plan pin "
            f"the sleep at {delay}, not the configured 360s cadence"
        )


class TestSessionThreshold:
    """apply_threshold(): the TUI's session-only, mid-run override."""

    def test_apply_threshold_retargets_trigger_and_poll_pin(self, harness):
        harness.engine.apply_threshold(72.0)
        assert harness.engine.settings.threshold == 72.0
        # Poll-cadence planning follows the new value immediately.
        assert harness.switcher._poll_inputs_override == (72.0, None, ())
        # And the very next tick decides with it: 80% ≥ 72 switches, where
        # the constructed 90 would not have.
        outcome = harness.tick_with_usage({
            "1": _usage(80), "2": _usage(10), "3": _usage(10),
        })
        assert outcome is TickOutcome.SWITCHED

    def test_clear_poll_policy_inputs_unpins(self, harness):
        harness.engine.apply_threshold(72.0)
        harness.switcher.clear_poll_policy_inputs()
        assert harness.switcher._poll_inputs_override is None

    def _collect_fetch_sets(self, harness, threshold: float) -> list:
        entries = {
            n: _entry_for(_usage(80.0 if n == "1" else 10.0), harness.clock.now)
            for n in ("1", "2", "3")
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ) as collect:
            harness.engine._collect_scheduled_usage("1", threshold=threshold)
        return [c.kwargs.get("fetch") for c in collect.call_args_list]

    def test_collect_escalates_on_the_tick_snapshot_threshold(self, harness):
        # Escalation must key on the threshold captured by the tick, not a
        # re-read of self.settings (engine settings stay at 90 throughout).
        # Active at 80%: within ESCALATION_MARGIN_PCT of 90 → full refresh...
        assert {"1", "2", "3"} in self._collect_fetch_sets(harness, 90.0)
        # ...but not of 99.9 → baseline fetching only.
        assert {"1", "2", "3"} not in self._collect_fetch_sets(harness, 99.9)


class TestPctLabel:
    def test_whole_numbers_drop_the_decimal(self):
        assert pct_label(90.0) == "90"

    def test_fractional_threshold_keeps_one_decimal(self):
        # .0f would render the valid maximum 99.9 as a lying "100".
        assert pct_label(99.9) == "99.9"

    def test_configured_precision_is_preserved(self):
        # settings.json accepts arbitrary floats; display must not round.
        assert pct_label(85.55) == "85.55"
        assert pct_label(85.555555) == "85.555555"

    def test_float_noise_is_absorbed(self):
        assert pct_label(100.0 - 37.4) == "62.6"
        assert pct_label(99.85000000000001) == "99.85"

    def test_poll_event_shows_fractional_threshold(self):
        poll = PollEvent(
            active={"number": 1, "email": "a@example.com"},
            headroom={"1": 40.0},
            threshold=99.9,
        )
        assert "switch at 99.9%" in poll.human()

    def test_below_threshold_detail_shows_fractional_threshold(self, temp_home):
        h = EngineHarness(temp_home, threshold=99.9, strategy="best")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        h.tick_with_usage({"1": _usage(50), "2": _usage(10)})
        details = [
            e.detail for e in h.events if isinstance(e, NoSwitchEvent)
        ]
        assert details == ["5h 50% < 99.9%"]

    def test_below_threshold_detail_never_shows_impossible_comparison(
        self, temp_home
    ):
        # utilization 99.85 with threshold 99.9: .0f on the left side used
        # to render the logically impossible "100% < 99.9%".
        h = EngineHarness(temp_home, threshold=99.9, strategy="best")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        h.tick_with_usage({"1": _usage(99.85), "2": _usage(10)})
        details = [
            e.detail for e in h.events if isinstance(e, NoSwitchEvent)
        ]
        assert details == ["5h 99.85% < 99.9%"]


class TestTokenIdentity:
    """The token endpoint's free identity data: uuid backfill and the
    identity-conflict detector (the zero-request check that catches a
    poisoned slot the moment auto freshens it)."""

    def test_uuid_backfill_from_token_account_on_freshen(self, harness):
        data = harness.switcher._get_sequence_data()
        data["accounts"]["2"]["uuid"] = ""
        harness.switcher._write_json(harness.switcher.sequence_file, data)
        # Slot 2 near expiry → freshen path runs.
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2", "expiresAt": 0,
            }}),
        )
        fresh = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2f", "refreshToken": "rt-2f",
            "expiresAt": 99_999_999_999_000,
        }})
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(
                fresh, None,
                {"uuid": "uuid-2-real", "email": "b@example.com",
                 "organizationUuid": ""},
            ),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "ok"
        assert harness.switcher._get_sequence_data()["accounts"]["2"]["uuid"] == (
            "uuid-2-real"
        )

    def test_conflicting_token_identity_returns_identity_conflict(self, harness):
        """A slot whose credential authenticates as a different account is not
        a viable target — but the rotated generation is still persisted (the
        grant consumed its predecessor)."""
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2", "expiresAt": 0,
            }}),
        )
        fresh = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2f", "refreshToken": "rt-2f",
            "expiresAt": 99_999_999_999_000,
        }})
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(
                fresh, None,
                {"uuid": "uuid-somebody-else", "email": "z@example.com",
                 "organizationUuid": ""},
            ),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "identity-conflict"
        # The consumed generation's successor was persisted regardless.
        assert harness.switcher.read_account_credentials(
            "2", "b@example.com"
        ) == fresh

    def test_identity_conflict_quarantines_instead_of_activating(self, harness):
        """Tick path: the conflicted slot is quarantined (wrong-account switch
        prevented); rotation falls through to the next candidate."""
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2", "expiresAt": 0,
            }}),
        )
        fresh = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2f", "refreshToken": "rt-2f",
            "expiresAt": 99_999_999_999_000,
        }})

        def refresh(creds, **_kw):
            data = json.loads(creds)["claudeAiOauth"]
            if data["refreshToken"] == "rt-2":
                return oauth.RefreshOutcome(
                    fresh, None,
                    {"uuid": "uuid-somebody-else", "email": "z@example.com",
                     "organizationUuid": ""},
                )
            return oauth.RefreshOutcome(creds, None)

        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            side_effect=refresh,
        ):
            outcome = harness.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(80),
            })
        # Account 2 had the most headroom but is conflicted → quarantined,
        # and the switch landed elsewhere.
        assert "account-quarantined" in harness.kinds()
        q = harness.state().get("quarantine", {})
        assert q.get("2", {}).get("reason") == "identity-conflict"
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_dead_slot_quarantined_even_with_safety_copy_present(self, harness):
        """No automatic promotion (fail-open rework of the issue #117 guard):
        a dead slot is quarantined outright; safety copies are forensic
        material, and recovery is the documented /login + cswap add."""
        harness.switcher._store._write_unclaimed_credential(
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2-successor",
                "refreshToken": "rt-2-successor",
                "expiresAt": 99_999_999_999_000,
            }}),
            {"resolvedIdentity": {
                "uuid": "uuid-2", "email": "b@example.com",
                "organizationUuid": "",
            }},
        )
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2-dead", "refreshToken": "rt-2-dead",
                "expiresAt": 0,
            }}),
        )

        def refresh(creds, **_kw):
            data = json.loads(creds)["claudeAiOauth"]
            if data["refreshToken"] == "rt-2-dead":
                return oauth.RefreshOutcome(None, "invalid_grant")
            return oauth.RefreshOutcome(creds, None)

        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            side_effect=refresh,
        ):
            outcome = harness.tick_with_usage({
                "1": _usage(95), "2": _usage(10), "3": _usage(80),
            })
        q = harness.state().get("quarantine", {})
        assert q.get("2", {}).get("reason") == "invalid_grant"
        # The safety copy was not consumed, and the switch landed elsewhere.
        assert len(harness.switcher.list_unclaimed_credentials()) == 1
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_same_uuid_different_org_is_identity_conflict(self, harness):
        """Organization is part of account identity everywhere else in the
        codebase: the same account uuid under a different org is a conflict
        (org compared only when both sides record one)."""
        data = harness.switcher._get_sequence_data()
        data["accounts"]["2"]["organizationUuid"] = "org-2"
        harness.switcher._write_json(harness.switcher.sequence_file, data)
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2", "expiresAt": 0,
            }}),
        )
        fresh = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2f", "refreshToken": "rt-2f",
            "expiresAt": 99_999_999_999_000,
        }})
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(
                fresh, None,
                {"uuid": "uuid-2", "email": "b@example.com",
                 "organizationUuid": "org-other"},
            ),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "identity-conflict"

    def test_malformed_token_identity_never_breaks_freshen(self, harness):
        """A schema change feeding a non-string uuid must be ignored, not
        raise — by this point the refreshed credential is already persisted,
        and a crash here would skip the persist bookkeeping and error the
        tick."""
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2", "expiresAt": 0,
            }}),
        )
        fresh = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2f", "refreshToken": "rt-2f",
            "expiresAt": 99_999_999_999_000,
        }})
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(
                fresh, None, {"uuid": 12345, "email": ["weird"]},
            ),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "ok"
        assert harness.switcher.read_account_credentials(
            "2", "b@example.com"
        ) == fresh

    def test_blank_uuid_slot_with_org_conflict_quarantines_not_backfills(
        self, harness,
    ):
        """Org conflict must be checked before the blank-uuid backfill: a
        wrong-org credential is evidence the slot holds the wrong account,
        and backfilling its uuid would stick a foreign identity onto the
        slot (backfill never rewrites a non-empty uuid). Blank-uuid slots
        with a recorded org are what accounts added by older versions look
        like."""
        data = harness.switcher._get_sequence_data()
        data["accounts"]["2"]["uuid"] = ""
        data["accounts"]["2"]["organizationUuid"] = "org-A"
        harness.switcher._write_json(harness.switcher.sequence_file, data)
        harness.switcher._write_account_credentials(
            "2", "b@example.com",
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2", "expiresAt": 0,
            }}),
        )
        fresh = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2f", "refreshToken": "rt-2f",
            "expiresAt": 99_999_999_999_000,
        }})
        with patch(
            "claude_swap.autoswitch.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(
                fresh, None,
                {"uuid": "uuid-real", "email": "z@example.com",
                 "organizationUuid": "org-B"},
            ),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "identity-conflict"
        # The foreign uuid was NOT backfilled onto the slot.
        assert harness.switcher._get_sequence_data()["accounts"]["2"]["uuid"] == ""
        # The successor generation was still persisted (grant consumed it).
        assert harness.switcher.read_account_credentials(
            "2", "b@example.com"
        ) == fresh


def _model_usage(five_h: float, fable: float) -> dict:
    """Usage with a low 5h/7d but a per-model (Fable) weekly window."""
    return {
        "five_hour": {"pct": five_h},
        "seven_day": {"pct": 0.0},
        "scoped": [{"name": "Fable", "pct": fable}],
    }


class TestModelAwareSwitch:
    """`autoswitch.model` folds a per-model weekly limit into the decision."""

    def _seed(self, temp_home: Path, **kw) -> EngineHarness:
        h = EngineHarness(temp_home, **kw)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        return h

    def test_model_maxed_switches_despite_session_headroom(self, temp_home):
        # Active #1: 5h only 5% used, but Fable is maxed → must leave.
        h = self._seed(temp_home, model="Fable")
        outcome = h.tick_with_usage({
            "1": _model_usage(5, 100),
            "2": _model_usage(5, 30),
            "3": _model_usage(5, 60),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2  # most Fable headroom
        switch = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert switch.to_ref == {"number": 2, "email": "b@example.com"}

    def test_without_model_setting_the_same_usage_holds(self, temp_home):
        # Default engine ignores scoped windows → #1 reads 5% used, no switch.
        h = self._seed(temp_home, strategy="best")
        outcome = h.tick_with_usage({
            "1": _model_usage(5, 100),
            "2": _model_usage(5, 30),
            "3": _model_usage(5, 60),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_model_headroom_still_gated_by_session_window(self, temp_home):
        # Fable has room on every account, but #1's 5h is maxed → still leaves.
        h = self._seed(temp_home, model="Fable")
        outcome = h.tick_with_usage({
            "1": _model_usage(100, 40),
            "2": _model_usage(10, 40),
            "3": _model_usage(20, 40),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2  # lowest binding (max of 5h, Fable)

    def test_comma_separated_models_switch_on_any(self, temp_home):
        # Configured for "Fable,Opus"; active #1 is fine on Fable but maxed on
        # Opus → must leave. Candidate scoped windows carry both models.
        h = self._seed(temp_home, model="Fable,Opus")

        def usage(five_h, fable, opus):
            return {
                "five_hour": {"pct": five_h},
                "seven_day": {"pct": 0.0},
                "scoped": [
                    {"name": "Fable", "pct": fable},
                    {"name": "Opus", "pct": opus},
                ],
            }

        outcome = h.tick_with_usage({
            "1": usage(5, 20, 100),   # Opus maxed
            "2": usage(5, 20, 30),    # most headroom
            "3": usage(5, 20, 70),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_a_scoped_wall_escapes_to_the_peer_with_room_on_that_window(self, temp_home):
        # A walled decision value reads 7d AND Fable at 100; the escape must
        # rank on Fable, the window that walled us, not on the 7d tie-mate.
        h = self._seed(temp_home, model="all")

        def usage(fable, weekly):
            return {"five_hour": {"pct": 0.0}, "seven_day": {"pct": weekly},
                    "scoped": [{"name": "Fable", "pct": fable}]}

        outcome = h.tick_with_usage({
            "1": {"seven_day": {"pct": 100.0},
                  "scoped": [{"name": "Fable", "pct": 100.0}]},
            "2": usage(95, 10),
            "3": usage(10, 50),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_all_sentinel_binds_every_scoped_window(self, temp_home):
        # "all" needs no names: each account's own scoped windows bind,
        # whatever they're called.
        h = self._seed(temp_home, model="all")
        outcome = h.tick_with_usage({
            "1": {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 0.0},
                  "scoped": [{"name": "Sonnet", "pct": 100.0}]},
            "2": {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 0.0},
                  "scoped": [{"name": "Sonnet", "pct": 20.0}]},
            "3": {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 0.0},
                  "scoped": [{"name": "Opus", "pct": 60.0}]},
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_dual_exhausted_candidate_recovers_at_its_later_reset(self, temp_home):
        # #2 is blocked on both its 5h (resets 12:00) and Fable (15:00): it's
        # only usable again at the LATER one. #3 recovers later still (20:00),
        # so the all-exhausted wake is #2's Fable reset — which the old
        # earliest-of-any-window scan (12:00) would have jumped early for.
        h = self._seed(temp_home, model="Fable")
        fable_reset = "2026-07-05T15:00:00Z"
        outcome = h.tick_with_usage({
            "1": _model_usage(95, 10),
            "2": {
                "five_hour": {"pct": 100.0, "resets_at": "2026-07-05T12:00:00Z"},
                "seven_day": {"pct": 0.0},
                "scoped": [
                    {"name": "Fable", "pct": 100.0, "resets_at": fable_reset},
                ],
            },
            "3": {
                "five_hour": {"pct": 100.0, "resets_at": "2026-07-05T20:00:00Z"},
                "seven_day": {"pct": 0.0},
            },
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = next(e for e in h.events if isinstance(e, AllExhaustedEvent))
        assert exhausted.earliest_reset_at == fable_reset

    def test_unknown_recovery_falls_back_instead_of_oversleeping(self, temp_home):
        # #2 is exhausted with NO reset timestamp — it could recover any
        # moment. Sleeping toward #3's known 20:00 reset would suppress
        # checks for hours, so the wake time must be unprovable (bounded
        # blocked-cadence fallback instead of a reset sleep).
        h = self._seed(temp_home, model="Fable")
        outcome = h.tick_with_usage({
            "1": _model_usage(95, 10),
            "2": {
                "five_hour": {"pct": 0.0},
                "seven_day": {"pct": 0.0},
                "scoped": [{"name": "Fable", "pct": 100.0}],  # no resets_at
            },
            "3": {
                "five_hour": {"pct": 100.0, "resets_at": "2026-07-05T20:00:00Z"},
                "seven_day": {"pct": 0.0},
            },
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = next(e for e in h.events if isinstance(e, AllExhaustedEvent))
        assert exhausted.earliest_reset_at is None
        assert h.engine._sleep_until_ts is None
        assert h.engine._next_delay(outcome) == NO_RESET_FALLBACK_S

    def test_scoped_only_exhaustion_drives_the_wake_time(self, temp_home):
        # Candidates blocked ONLY by Fable: the wake must come from the scoped
        # reset — the 5h/7d-only scan would find no ≥100% window at all.
        h = self._seed(temp_home, model="Fable")
        fable_reset = "2026-07-06T09:00:00Z"
        blocked = {
            "five_hour": {"pct": 3.0, "resets_at": "2026-07-05T12:00:00Z"},
            "seven_day": {"pct": 0.0},
            "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": fable_reset}],
        }
        outcome = h.tick_with_usage({
            "1": _model_usage(95, 10), "2": blocked, "3": blocked,
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = next(e for e in h.events if isinstance(e, AllExhaustedEvent))
        assert exhausted.earliest_reset_at == fable_reset

    def test_scoped_binding_window_keeps_active_cadence_tight(self, temp_home):
        # Fable moving at 88% is inside the escalation band: with the model
        # configured the urgent cadence engages, while the 5%-used 5h window
        # alone would just decay the interval.
        kwargs = dict(
            prev_interval_s=poll_policy.MIN_INTERVAL_S,
            prev_usage=_model_usage(5, 84),
            new_usage=_model_usage(5, 88),
            is_active=True,
            threshold=90.0,
            recent_429=False,
            now=1000.0,
            rng=lambda: 0.5,
        )
        _, scoped = poll_policy.plan_after_fetch(models=("Fable",), **kwargs)
        assert scoped == poll_policy.URGENT_INTERVAL_S
        _, unscoped = poll_policy.plan_after_fetch(models=(), **kwargs)
        assert unscoped > poll_policy.MIN_INTERVAL_S  # plain decay

    def test_unmatched_model_name_warns_once(self, temp_home):
        h = self._seed(temp_home, model="Fabel")  # deliberate typo
        usage = {
            "1": _model_usage(5, 10),
            "2": _model_usage(5, 10),
            "3": _model_usage(5, 10),
        }
        h.tick_with_usage(usage)
        warnings = [e for e in h.events if isinstance(e, ConfigWarningEvent)]
        assert len(warnings) == 1
        assert "Fabel" in warnings[0].message
        assert warnings[0].to_json()["event"] == "config-warning"
        h.tick_with_usage(usage)
        warnings = [e for e in h.events if isinstance(e, ConfigWarningEvent)]
        assert len(warnings) == 1  # once per run, not per tick

    def test_no_false_warning_while_an_account_is_unreadable(self, temp_home):
        h = self._seed(temp_home, model="Fabel")
        h.tick_with_usage({
            "1": _model_usage(5, 10), "2": _model_usage(5, 10), "3": None,
        })
        assert not any(isinstance(e, ConfigWarningEvent) for e in h.events)
        # Once every account reports, the check completes and warns.
        h.tick_with_usage({
            "1": _model_usage(5, 10),
            "2": _model_usage(5, 10),
            "3": _model_usage(5, 10),
        })
        assert any(isinstance(e, ConfigWarningEvent) for e in h.events)

    def test_matching_name_never_warns(self, temp_home):
        h = self._seed(temp_home, model="Fable")
        h.tick_with_usage({
            "1": _model_usage(5, 10),
            "2": _model_usage(5, 10),
            "3": _model_usage(5, 10),
        })
        assert not any(isinstance(e, ConfigWarningEvent) for e in h.events)


# --- consume-first strategy ----------------------------------------------------

# Weekly-reset instants in ascending order (all valid ISO-8601, absolute).
# The 2024 dates are all far in the FUTURE relative to FakeClock's epoch
# (1_000_000.0 ≈ 1970-01-12); _R_PAST is before it.
_R_PAST = "1970-01-10T00:00:00Z"
_R_SOON = "2024-01-05T00:00:00Z"
_R_LATER = "2024-01-08T00:00:00Z"
_R_LATEST = "2024-01-10T00:00:00Z"


def _usage7(pct5: float, pct7: float, reset7: str | None = None) -> dict:
    """Usage with an explicit 7-day window (utilization + optional reset)."""
    seven: dict = {"pct": pct7}
    if reset7:
        seven["resets_at"] = reset7
    return {"five_hour": {"pct": pct5}, "seven_day": seven}


class TestConsumeFirstStrategy:
    def _harness(self, temp_home: Path) -> EngineHarness:
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        return h

    def test_below_threshold_switches_to_soonest_weekly_reset(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),    # active resets later
            "2": _usage7(10, 10, _R_SOON),     # soonest -> consume first
            "3": _usage7(10, 10, _R_LATEST),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "consume-first"
        assert sw.to_ref == {"number": 2, "email": "b@example.com"}

    def test_stays_when_active_already_resets_soonest(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_SOON),     # active is soonest -> stay
            "2": _usage7(10, 10, _R_LATER),
            "3": _usage7(10, 10, _R_LATEST),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["already-consuming-soonest"]

    def test_over_threshold_prefers_soonest_reset_over_max_headroom(self, temp_home):
        h = self._harness(temp_home)
        # Active over threshold -> must move. #2 has LESS headroom but resets
        # sooner; #3 has more headroom but resets latest. consume-first -> #2.
        outcome = h.tick_with_usage({
            "1": _usage7(95, 20, _R_LATER),
            "2": _usage7(50, 40, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_consume_first_is_the_default_strategy(self, temp_home):
        """The owner's order: drain the account whose weekly window resets
        soonest before it resets and the quota is wasted -- not opt-in,
        so DEFAULT settings (no strategy given) must already switch
        to the soonest-reset candidate, not the one with most headroom."""
        h = EngineHarness(temp_home)  # strategy defaults to consume-first now
        h.seed(4, "d@example.com")  # seeded (and made live) first -> active
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.seed(5, "e@example.com")
        h.seed(6, "f@example.com")
        h.make_live("d@example.com", 4)
        now = h.clock.now
        outcome = h.tick_with_usage({
            "4": _usage7(95.0, 95.0),                        # active, over threshold
            "6": _usage7(0.0, 37.0, _iso_at(now + 532800)),   # 6d4h -- most headroom
            "3": _usage7(34.0, 44.0, _iso_at(now + 201600)),  # 2d8h
            "2": _usage7(52.0, 62.0, _iso_at(now + 309600)),  # 3d14h
            "5": _usage7(32.0, 42.0, _iso_at(now + 108000)),  # 1d6h -- soonest
            "1": _usage7(52.0, 62.0, _iso_at(now + 414000)),  # 4d19h
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 5

    def test_a_consume_first_target_must_still_be_healthy(self, temp_home):
        """The threshold landing gate has no cover on the consume-first path.

        `if (100.0 - h) >= settings.threshold and not all_above: continue` ->
        `if False` survives the whole suite. On the `best` path the hysteresis
        gate below masks it; consume-first has no headroom test at all — its
        `elif` compares weekly resets only, so with the gate gone a 96%-used
        account whose weekly window resets sooner is a valid target. Measured:

            active 1: 60 pts (util 40%), weekly reset 500h
            peer   2:  4 pts (util 96%), weekly reset  10h
            ORIGINAL ranking=[]      tick -> NO_ACTION
            MUTANT   ranking=['2']   tick -> SWITCHED to 2

        Landing there re-triggers on the very next tick, which is the harm the
        comment on that gate describes.

        TWO accounts on purpose: a third healthy peer would win the sort and
        hide the defect behind a correct answer.
        """
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = h.tick_with_usage({
            "1": _usage7(40, 40, _R_LATEST),   # active, 60 pts, resets LAST
            "2": _usage7(96, 96, _R_SOON),     # 4 pts: sooner, but spent
        })
        assert outcome is not TickOutcome.SWITCHED, (
            "consume-first moved onto an account at 96% utilization because "
            "its weekly window resets sooner — it re-triggers next tick"
        )
        assert h.active_number() == 1

    def test_respects_cooldown(self, temp_home):
        h = self._harness(temp_home)  # default cooldown 300s
        h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        })
        assert h.active_number() == 2  # switched to soonest
        h.events.clear()
        # Now a sooner account (#3) appears, but we're within cooldown.
        outcome = h.tick_with_usage({
            "2": _usage7(20, 20, _R_LATER),
            "1": _usage7(10, 10, _R_LATEST),
            "3": _usage7(10, 10, _R_SOON),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 2
        assert "cooldown" in [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]

    def test_locked_recheck_stops_concurrent_engine(self, temp_home):
        """The under-lock cooldown recheck in _perform must cover consume-first.

        The tick-level gate reads state *before* the lock, so an engine that
        read state before another engine's switch passes it on a stale
        snapshot; only the recheck inside _perform serializes the two. Drive a
        loser engine through _perform with a stale pre-lock read and a usage
        view that ranks a different target, and assert it backs off instead of
        double-switching inside the cooldown window.

        The LIVE lock makes a second *LIVE* engine impossible, so this
        defends the layer under it: the state lock is what serializes a
        winner against any engine that reached _perform on a stale read.
        Construct the loser with the lock already released, then re-take it
        for the winner — the two are concurrent from _perform's point of
        view, which is the only view this test is about.
        """
        h = self._harness(temp_home)  # default cooldown 300s
        h.engine.stop()               # free the LIVE lock for the loser
        loser = h._make_engine()
        assert not loser.dry_run      # a demoted loser would never reach _perform
        # Release the loser's LIVE lock so the winner can take it, WITHOUT
        # setting `_stop` — a stopped engine now refuses at the freshen gate,
        # which is a different layer than the one under test here. This test is
        # about the state lock serializing two engines that both believe they
        # are running.
        loser._live_lock.release()
        loser._live_lock = None
        h.engine = h._make_engine()   # winner retakes the lock
        # Winner: 1 -> 2 (soonest reset), records lastSwitchAt.
        h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        })
        assert h.active_number() == 2
        h.events.clear()
        # Loser's first (pre-lock) state read predates the winner's write; its
        # usage view ranks #3 soonest, so it reaches _perform for a different
        # target and only the locked recheck can stop it.
        real_read = loser._read_state
        calls: list[bool] = []

        def racing_read() -> dict:
            calls.append(True)
            return {} if len(calls) == 1 else real_read()

        entries = {
            num: _entry_for(value, h.clock.now)
            for num, value in {
                "2": _usage7(20, 20, _R_LATER),
                "1": _usage7(10, 10, _R_LATEST),
                "3": _usage7(10, 10, _R_SOON),
            }.items()
        }
        with patch.object(loser, "_read_state", side_effect=racing_read):
            with patch.object(
                h.switcher, "usage_entries_by_account", return_value=entries
            ):
                outcome = loser.tick()
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 2  # no double-switch
        assert "cooldown" in [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]

    def test_reset_unknown_when_active_reset_missing(self, temp_home):
        # Active has no seven_day.resets_at: the strictly-sooner filter skips
        # every candidate, so the strategy is inert — say so, instead of the
        # false "already consuming soonest".
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20),              # no reset timestamp
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["reset-unknown"]

    def test_unreadable_candidates_stay_no_comparison(self, temp_home):
        # Every candidate unreadable this tick is a BLOCKED no-comparison for
        # any strategy — consume-first must not relabel it as a healthy hold.
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": None,
            "3": None,
        })
        assert outcome is TickOutcome.BLOCKED
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["no-comparison"]

    def test_exhausted_candidates_hold_without_false_reset_claim(self, temp_home):
        # All candidates at their limit while the active account is healthy:
        # staying put is right, but the detail must not claim the active
        # account resets first.
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(100, 100, _R_SOON),
            "3": _usage7(100, 100, _R_LATEST),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        holds = [e for e in h.events if isinstance(e, NoSwitchEvent)]
        assert [e.reason for e in holds] == ["already-consuming-soonest"]
        assert holds[0].detail == "no sooner-resetting account with room to spare"

    def test_single_account_below_threshold_is_no_action(self, temp_home):
        # Exit-code parity with `best`: a healthy below-threshold tick with
        # zero candidates is NO_ACTION/below-threshold, not BLOCKED/
        # no-candidates — cron wrappers key on the documented exit codes.
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.make_live("a@example.com", 1)
        outcome = h.tick_with_usage({"1": _usage7(20, 20, _R_SOON)})
        assert outcome is TickOutcome.NO_ACTION
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_api_key_only_peers_below_threshold_is_no_action(self, temp_home):
        # Same exit-code parity when the only alternatives are included
        # API-key accounts: they're never consume-first targets (no weekly
        # window), so a healthy below-threshold tick must stay
        # NO_ACTION/below-threshold — not fall through to a false
        # BLOCKED/no-comparison from the empty OAuth ranking.
        h = EngineHarness(
            temp_home, strategy="consume-first", include_api_key_accounts=True
        )
        h.seed(1, "a@example.com")
        h.seed(2, "key@token.local")
        h.make_live("a@example.com", 1)
        data = h.switcher._get_sequence_data()
        data["accounts"]["2"]["kind"] = "api_key"
        h.switcher._write_json(h.switcher.sequence_file, data)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_SOON),
            "2": "api key",
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_skips_sooner_account_that_is_exhausted(self, temp_home):
        h = self._harness(temp_home)
        # #2 resets soonest but is itself at its limit (no headroom) -> ignored;
        # #3 resets later but has room and is sooner than active -> switch there.
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATEST),   # active resets latest
            "2": _usage7(100, 100, _R_SOON),   # soonest but exhausted
            "3": _usage7(10, 10, _R_LATER),    # sooner than active, has room
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_best_strategy_unaffected_below_threshold(self, temp_home):
        # Regression: an explicit "best" still holds below threshold even
        # when a peer resets sooner — consume-first ranking never leaks in.
        h = EngineHarness(temp_home, strategy="best")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        assert [e.reason for e in h.events if isinstance(e, NoSwitchEvent)] == [
            "below-threshold"
        ]

    def test_candidate_with_past_reset_is_not_selected(self, temp_home):
        # A stale snapshot whose resets_at has already elapsed means the
        # weekly window just rolled over — the LEAST perishable quota. It
        # must rank as unknown, never as "soonest".
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_PAST),     # inverted pick pre-fix
            "3": _usage7(10, 10, _R_SOON),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.to_ref == {"number": 3, "email": "c@example.com"}

    def test_active_past_reset_holds_reset_unknown(self, temp_home):
        # The active account's own reset can be stale too: past == unknown,
        # which lands on the existing reset-unknown hold.
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(20, 20, _R_PAST),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATER),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["reset-unknown"]

    def _two_phase_tick(
        self, h: EngineHarness, stored: dict, fresh: dict
    ) -> tuple[TickOutcome, list[set]]:
        """Drive one tick where stored-snapshot collections serve ``stored``
        and the all-candidates escalation serves ``fresh``.

        These ticks run outside the escalation band (utilization far below
        threshold - ESCALATION_MARGIN_PCT), so the collector never escalates
        on its own and the only all-candidates call a tick can make is the
        consume-first phase-2 refetch — the returned fetch sets prove whether
        it happened.
        """
        fetch_sets: list[set] = []

        def collect(fetch=None, **_kwargs):
            requested = set(fetch or ())
            fetch_sets.append(requested)
            view = fresh if requested == {"1", "2", "3"} else stored
            return {
                num: _entry_for(value, h.clock.now)
                for num, value in view.items()
            }

        with patch.object(
            h.switcher, "usage_entries_by_account", side_effect=collect
        ):
            outcome = h.engine.tick()
        return outcome, fetch_sets

    def test_two_phase_refetch_disqualifies_stale_pick(self, temp_home):
        # The stored snapshot ranks #2; the phase-2 refetch shows it
        # exhausted. The tick must re-decide on the fresh data and hold.
        h = self._harness(temp_home)
        stored = {
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        }
        fresh = {
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(100, 100, _R_SOON),   # burned out since the snapshot
            "3": _usage7(10, 10, _R_LATEST),
        }
        outcome, fetch_sets = self._two_phase_tick(h, stored, fresh)
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["already-consuming-soonest"]
        assert fetch_sets.count({"1", "2", "3"}) == 1  # phase 2 fired once

    def test_two_phase_refetch_confirms_switch(self, temp_home):
        # Fresh data agrees with the stored pick: the switch proceeds through
        # the freshness gate (entries served by phase 2 are age-0).
        h = self._harness(temp_home)
        view = {
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        }
        outcome, fetch_sets = self._two_phase_tick(h, view, view)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        assert {"1", "2", "3"} in fetch_sets

    def test_two_phase_refetch_reranks_to_fresh_best(self, temp_home):
        # Phase 2 is a full re-rank, not a yes/no check on the provisional
        # target: #2 stays eligible on fresh data, but #3 now resets sooner
        # and must win.
        h = self._harness(temp_home)
        stored = {
            "1": _usage7(20, 20, _R_LATEST),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATER),
        }
        fresh = {
            "1": _usage7(20, 20, _R_LATEST),
            "2": _usage7(10, 10, _R_LATER),    # still sooner than active
            "3": _usage7(10, 10, _R_SOON),     # but #3 is now soonest
        }
        outcome, _ = self._two_phase_tick(h, stored, fresh)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_threshold_crossed_in_phase_two_holds_then_escapes_next_tick(
        self, temp_home
    ):
        # Deliberate design pin: phase 2 never re-classifies the trigger
        # mid-tick. When the fresh active is over the threshold with no
        # strictly-sooner candidate, the tick holds; the NEXT tick classifies
        # at-limit and escapes normally (no freshness gate on escapes).
        h = self._harness(temp_home)
        stored = {
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        }
        fresh = {
            "1": _usage7(100, 20, _R_LATER),   # crossed while the snapshot aged
            "2": _usage7(10, 10, _R_LATEST),   # no longer strictly sooner
            "3": _usage7(10, 10, _R_LATEST),
        }
        outcome, fetch_sets = self._two_phase_tick(h, stored, fresh)
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        assert not any(isinstance(e, SwitchEvent) for e in h.events)
        assert {"1", "2", "3"} in fetch_sets
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["already-consuming-soonest"]
        h.events.clear()
        outcome = h.tick_with_usage(fresh)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"


class TestWeeklyFirstStrategy:
    """`best`'s departure line, landing gates, hysteresis and escapes, with
    consume-first's ranking among the candidates `best` would accept: the
    soonest weekly reset first, headroom breaking ties."""

    def _harness(self, temp_home: Path, n: int = 3, **settings) -> EngineHarness:
        h = EngineHarness(temp_home, strategy="weekly-first", **settings)
        for num in range(1, n + 1):
            h.seed(num, f"{num}@example.com")
        h.make_live("1@example.com", 1)
        return h

    def _switch(self, h: EngineHarness) -> SwitchEvent:
        return next(e for e in h.events if isinstance(e, SwitchEvent))

    def test_is_a_valid_setting(self, tmp_path: Path):
        from claude_swap.settings import load_settings, set_setting

        set_setting(tmp_path, "autoswitch.strategy", "weekly-first")
        assert load_settings(tmp_path).strategy == "weekly-first"

    def test_holds_below_the_line_even_with_a_sooner_reset(self, temp_home):
        """The difference from consume-first: nothing moves below the line."""
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(50, 20, _R_LATEST),   # active, under 90, resets last
            "2": _usage7(10, 10, _R_SOON),     # would be consume-first's pick
            "3": _usage7(10, 10, _R_LATER),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        reasons = [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"]

    def test_at_the_line_takes_the_soonest_reset_over_more_headroom(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(95, 20, _R_LATER),    # active, over the 5h line
            "2": _usage7(50, 40, _R_SOON),     # less room, weekly resets first
            "3": _usage7(10, 10, _R_LATEST),   # most room (best's pick)
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        assert self._switch(h).trigger == "proactive"

    def test_weekly_line_departure_also_ranks_by_weekly_reset(self, temp_home):
        h = self._harness(temp_home, weekly_threshold=97.0)
        outcome = h.tick_with_usage({
            "1": _usage7(10, 98, _R_LATER),    # active, over its weekly line
            "2": _usage7(30, 60, _R_SOON),
            "3": _usage7(5, 5, _R_LATEST),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_a_peer_with_a_sliver_left_ranks_after_a_servable_one(self, temp_home):
        """A weekly line of 99 lets a 7d 97.5% peer (2.5 raw points, at or
        under SPENT_HEADROOM_PCT) pass the landing and hysteresis gates. It
        resets soonest, but the servability tier puts it after #3, which can
        still serve, so the soonest reset is picked among servable peers."""
        h = self._harness(temp_home, threshold=90.0, weekly_threshold=99.0)
        outcome = h.tick_with_usage({
            "1": _usage7(99.5, 10, _R_LATEST),  # active, over the 5h line
            "2": _usage7(10, 97.5, _R_SOON),    # resets first, 2.5 points left
            "3": _usage7(10, 20, _R_LATER),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_headroom_breaks_a_reset_tie(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(95, 20, _R_LATER),
            "2": _usage7(50, 40, _R_SOON),
            "3": _usage7(20, 30, _R_SOON),     # same reset, more room
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_respects_the_hysteresis_margin(self, temp_home):
        """Active 91% (9 pts); the margin is 10, so a target needs 19 pts.
        #2 resets soonest but has 15; #3 resets next and clears it; #4 has
        the most room and resets last."""
        h = self._harness(temp_home, n=4)
        outcome = h.tick_with_usage({
            "1": _usage7(91, 20, _R_LATEST),
            "2": _usage7(85, 20, _R_SOON),
            "3": _usage7(75, 20, _R_LATER),
            "4": _usage7(10, 10, _R_LATEST),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_skips_ineligible_sooner_resets(self, temp_home):
        """Sooner-resetting accounts `best` would not land on are skipped:
        one over its own (weekly) line, one unreadable."""
        h = self._harness(temp_home, n=5)
        outcome = h.tick_with_usage({
            "1": _usage7(95, 20, _R_LATEST),
            "2": _usage7(10, 95, _R_SOON),     # weekly over the line, resets first
            "3": None,                         # unreadable
            "4": _usage7(50, 40, _R_LATER),
            "5": _usage7(5, 5, _R_LATEST),     # most room
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 4

    def test_all_over_the_lines_falls_back_to_the_most_room(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(95, 50, _R_LATER),    # active, 5 pts
            "2": _usage7(97, 50, _R_SOON),     # 3 pts, weekly soonest
            "3": _usage7(91, 50, _R_LATEST),   # 9 pts, weekly last
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_at_limit_escape_ranks_like_best(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({
            "1": _usage7(100, 50, _R_LATER),
            "2": _usage7(97, 50, _R_SOON),     # over the line, resets first
            "3": _usage7(60, 50, _R_LATEST),   # most room
        })
        assert outcome is TickOutcome.SWITCHED
        assert self._switch(h).trigger == "at-limit"
        assert h.active_number() == 3

    def test_failover_ranks_like_best(self, temp_home):
        h = self._harness(temp_home)
        usage = {
            "1": None,
            "2": _usage7(50, 40, _R_SOON),
            "3": _usage7(10, 10, _R_LATEST),
        }
        assert h.tick_with_usage(usage) is TickOutcome.NO_ACTION
        assert h.tick_with_usage(usage) is TickOutcome.NO_ACTION
        assert h.tick_with_usage(usage) is TickOutcome.SWITCHED
        assert self._switch(h).trigger == "failover"
        assert h.active_number() == 3


class TestConsumeFirstDepartureRecordsItsOwnTrigger:
    """A `consume-first` departure's phase-2 refetch can write
    `(leftHeadroom, leftRecoveryAt) = (None, None)`, the exact snapshot
    shape a `failover` departure writes -- whenever the refetched active row
    has a `pct` but is otherwise unmeasurable in the SAME tick its weekly
    reset is known (`account_headroom` needs a numeric `pct`;
    `_seven_day_reset_ts` needs only `resets_at` -- one row can satisfy one
    and not the other, exactly what the normalizer emits for
    `utilization: null`). `_left_account_recovered` then infers the trigger
    from the two nulls and runs the FAILOVER legs (landing floor + recovery)
    on what was really an ORDINARY departure (dominance + self-improvement +
    recovery) -- and the two branches disagree.

    Fleet: barred peer 11 pts, active 5 pts, no resets anywhere. Failover's
    landing floor (`h > 100 - threshold` = 10) releases at 11. Ordinary's
    dominance ratio (`h > active*2+3` = 13) does not, self-improvement has
    no baseline to diff against (`leftHeadroom` genuinely unmeasured), and
    the recovery leg is inf-vs-inf. The two branches give OPPOSITE answers
    on the identical (None, None) snapshot -- only which trigger produced it
    tells them apart, and that is exactly the bit `leftTrigger` records.
    """

    def test_the_null_snapshot_answers_differently_by_recorded_trigger(self):
        from claude_swap.autoswitch import AutoSwitchEngine
        from claude_swap.settings import AutoSwitchSettings

        class Fake(AutoSwitchEngine):
            def __init__(self):
                self._models = ()

        e = Fake()
        settings = AutoSwitchSettings()
        now = 1_000_000.0
        usage = {"1": _usage(89.0), "2": _usage(95.0)}   # peer 11 pts, active 5 pts
        headroom = {"1": 11.0}

        failover_state = {
            "lastSwitchFrom": "1",
            "leftHeadroom": None,
            "leftRecoveryAt": None,
            "leftTrigger": "failover",
        }
        consume_first_state = {
            "lastSwitchFrom": "1",
            "leftHeadroom": None,
            "leftRecoveryAt": None,
            "leftTrigger": "consume-first",
        }

        failover_recovered = e._left_account_recovered(
            failover_state, usage, headroom, 5.0, settings, now, "2"
        )
        ordinary_recovered = e._left_account_recovered(
            consume_first_state, usage, headroom, 5.0, settings, now, "2"
        )
        assert failover_recovered is True, (
            "a real failover departure's landing floor (h > 10) releases "
            "on an 11-point peer with no baseline to diff against"
        )
        assert ordinary_recovered is False, (
            "a consume-first departure's dominance leg (h > active*2+3=13) "
            "does not clear at 11 points, and there is no leftHeadroom "
            "baseline to self-improve against -- must hold, not borrow the "
            "failover branch's more permissive landing floor"
        )

    def test_an_overloaded_departure_releases_without_improving_on_a_healthy_baseline(
        self,
    ):
        """`leftTrigger == "overloaded"` gets the SAME full exemption as
        `disabled-active`, not the ordinary dominance legs -- unlike a
        headroom-triggered departure, an overload departure's `leftHeadroom`
        is the ACTIVE's own (often healthy) reading at the moment of the 5xx
        burst, not a low bar the peer needs to beat. Requiring dominance
        over a baseline that was never low locks the peer out for days, far
        outliving `OVERLOAD_BACKOFF_S`'s own 900s wait -- see `_perform`,
        which already gates re-entry on that timer separately.
        """
        from claude_swap.autoswitch import AutoSwitchEngine
        from claude_swap.settings import AutoSwitchSettings

        class Fake(AutoSwitchEngine):
            def __init__(self):
                self._models = ()

        e = Fake()
        settings = AutoSwitchSettings()
        now = 1_000_000.0
        # The barred peer (1) and the active (2) are UNCHANGED since the
        # departure -- no burn, no improvement, exactly the condition that
        # never clears the ordinary dominance leg.
        usage = {"1": _usage(8.0)}
        headroom = {"1": 92.0}
        overloaded_state = {
            "lastSwitchFrom": "1",
            "leftHeadroom": 92.0,   # healthy at departure -- not a low bar
            "leftRecoveryAt": None,
            "leftTrigger": "overloaded",
        }
        recovered = e._left_account_recovered(
            overloaded_state, usage, headroom, 92.0, settings, now, "2"
        )
        assert recovered is True, (
            "an overload departure must release on its own backoff "
            "schedule, not on the ordinary headroom-improvement legs -- an "
            "unimproved but already-healthy peer stays locked out for days "
            "otherwise"
        )

    def test_pre_upgrade_null_snapshot_without_leftTrigger_still_infers_failover(
        self,
    ):
        """Backward compatibility: a record written before `leftTrigger`
        existed has no such key. Must fall back to the old two-null
        inference (failover) rather than crash or silently misclassify."""
        from claude_swap.autoswitch import AutoSwitchEngine
        from claude_swap.settings import AutoSwitchSettings

        class Fake(AutoSwitchEngine):
            def __init__(self):
                self._models = ()

        e = Fake()
        settings = AutoSwitchSettings()
        now = 1_000_000.0
        usage = {"1": _usage(89.0), "2": _usage(95.0)}
        headroom = {"1": 11.0}
        legacy_state = {
            "lastSwitchFrom": "1",
            "leftHeadroom": None,
            "leftRecoveryAt": None,
            # no "leftTrigger" key
        }
        recovered = e._left_account_recovered(
            legacy_state, usage, headroom, 5.0, settings, now, "2"
        )
        assert recovered is True, (
            "no leftTrigger recorded -> fall back to the pre-I-B inference "
            "(both null -> failover), same as before this fix"
        )

    def test_a_legacy_record_with_a_real_leftHeadroom_is_never_forced_through_the_failover_legs(
        self,
    ):
        """The fallback must only trigger on the OLD (None, None) shape, not
        unconditionally. A legacy record (no `leftTrigger`) with a REAL
        `leftHeadroom` is unambiguous -- it is an ordinary-path departure by
        construction (only `_perform`'s (None, None) write for failover ever
        leaves both null) -- and must still take the ordinary legs, not the
        more permissive failover landing floor, regardless of whether some
        future change makes the failover branch unconditional."""
        from claude_swap.autoswitch import AutoSwitchEngine
        from claude_swap.settings import AutoSwitchSettings

        class Fake(AutoSwitchEngine):
            def __init__(self):
                self._models = ()

        e = Fake()
        settings = AutoSwitchSettings()
        now = 1_000_000.0
        usage = {"1": _usage(89.0), "2": _usage(95.0)}  # peer 11 pts, active 5 pts
        headroom = {"1": 11.0}
        legacy_state_real_headroom = {
            "lastSwitchFrom": "1",
            "leftHeadroom": 10.0,
            "leftRecoveryAt": None,
            # no "leftTrigger" key
        }
        recovered = e._left_account_recovered(
            legacy_state_real_headroom, usage, headroom, 5.0, settings, now, "2"
        )
        assert recovered is False, (
            "leftHeadroom=10.0 is a real (non-null) baseline, so this is "
            "unambiguously an ORDINARY departure -- the failover landing "
            "floor (h > 10, which 11 clears) must NOT decide this; the "
            "ordinary legs (dominance h > active*2+3=13, self-improvement "
            "h >= left+3=13) both fail at h=11 and must hold"
        )

    def test_end_to_end_consume_first_departure_records_its_own_trigger(
        self, temp_home
    ):
        """Drive a real consume-first departure through `_perform` and read
        the persisted state back: `leftTrigger` must be `"consume-first"`,
        not silently absent."""
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        out = h.tick_with_usage({
            "1": _usage7(20, 20, _R_LATER),
            "2": _usage7(10, 10, _R_SOON),
        })
        assert out is TickOutcome.SWITCHED
        state = h.engine._read_state()
        assert state.get("leftTrigger") == "consume-first", (
            f"expected leftTrigger='consume-first', got {state.get('leftTrigger')!r}"
        )

    def test_end_to_end_failover_departure_records_its_own_trigger(
        self, temp_home
    ):
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        out = None
        for _ in range(3):
            out = h.tick_with_usage({"1": None, "2": _usage(4)})
            h.clock.advance(60.0)
        assert out is TickOutcome.SWITCHED
        state = h.engine._read_state()
        assert state.get("leftTrigger") == "failover", (
            f"expected leftTrigger='failover', got {state.get('leftTrigger')!r}"
        )


def _usage57(
    pct5: float, reset5: str | None, pct7: float, reset7: str | None = None
) -> dict:
    """Usage with both windows' utilization and optional resets."""
    five: dict = {"pct": pct5}
    if reset5:
        five["resets_at"] = reset5
    seven: dict = {"pct": pct7}
    if reset7:
        seven["resets_at"] = reset7
    return {"five_hour": five, "seven_day": seven}


class TestEveryAccountAboveThreshold:
    """With nothing under its switch lines, go to the account with the most
    room.

    The state that motivated the escape was measured, not imagined: all three
    accounts' 5-hour windows at 100/99/95%, threshold 90. Every candidate
    failed the "landing must be healthy" gate, so the engine sat still while
    the active account burned to 100% and Claude Code took a hard session
    limit. Claude Code's own retry timer is driven by the rate-limit headers
    it already received, so once that limit lands no credential swap can
    shorten it; the only cure is not to arrive there.

    WHERE to go is the most room before a limit (raw headroom, the lowest
    utilization on the fullest window), whatever the strategy, never the
    soonest reset. Measured over 32h of a 28-account fleet at threshold 80,
    ranking by soonest reset made every one of 18 switches onto a target
    already at 95% or more, and 6 of 14 session-limit bursts began 12-73s
    after a landing on a 98-99% five-hour window. A reset breaks an exact
    headroom tie and nothing else. `TestAllAboveRoomIsDistanceToTheLimit`
    covers fleets whose accounts carry different lines.

    Below the threshold nothing changes: a single healthy peer still wins the
    normal way, and the hysteresis margin still keeps two near-line accounts
    from ping-ponging.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def _fleet(self, temp_home, n: int, **settings) -> EngineHarness:
        h = EngineHarness(temp_home, **settings)
        for num in range(1, n + 1):
            h.seed(num, f"{num}@example.com")
        h.make_live("1@example.com", 1)
        return h

    def test_moves_to_the_account_with_the_most_room(self, harness):
        """The measured shape: active 99, peers 100 and 95. Account 3 is the
        only one with room, and it is where we must land."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._at(harness, 3600 * 2)),   # active, back in 2h
            "2": _usage(100, self._at(harness, 600)),       # at limit — never a target
            "3": _usage(95, self._at(harness, 480)),        # back in 8 minutes
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_most_room_wins_over_a_sooner_reset(self, harness):
        """A peer back in five minutes is still a peer at 97%: it reaches its
        limit within a poll or two, long before the reset helps."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._at(harness, 3600)),
            "2": _usage(91, self._at(harness, 3600 * 3)),  # most headroom, latest back
            "3": _usage(97, self._at(harness, 300)),       # least headroom, soonest back
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_the_measured_late_switch_lands_on_the_most_room(self, temp_home):
        """A real journal transcription, threshold 80.

        Account 53 at 90% (weekly-bound) moved to account 51, whose five-hour
        window read 99% and reset first, while account 37 sat at 81%. Account
        51 read 100% two minutes later. Account 37 has 19 points against the
        active's 10, short of the uncapped ratio's 20, so landing there needs
        the cap on the margin as well as the headroom ranking.
        """
        h = self._fleet(temp_home, 5, threshold=80.0, strategy="consume-first")
        outcome = h.tick_with_usage({
            # active (53): five-hour idle, weekly at 90%
            "1": _usage57(0, None, 90, self._at(h, 3 * 86400)),
            # 51: five-hour 99%, back in 20 minutes
            "2": _usage57(99, self._at(h, 1200), 33, self._at(h, 5 * 86400)),
            # 37: the most room left
            "3": _usage57(81, self._at(h, 7200), 11, self._at(h, 6 * 86400)),
            # 23 and 24: weekly-bound at 84% and 87%
            "4": _usage57(36, self._at(h, 10800), 84, self._at(h, 2 * 86400)),
            "5": _usage57(0, None, 87, self._at(h, 86400)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} — every account is over the line, "
            "and account 3 holds the most room"
        )

    def test_consume_first_ranks_by_room_not_by_weekly_reset(self, temp_home):
        """consume-first spends perishable weekly quota while some account
        sits below the line. With none there, its weekly order would pick
        the spent account resetting soonest."""
        h = self._fleet(temp_home, 3, strategy="consume-first")
        outcome = h.tick_with_usage({
            "1": _usage7(95, 50, _R_LATER),     # active, 5 pts
            "2": _usage7(97, 50, _R_SOON),      # 3 pts, weekly soonest
            "3": _usage7(91, 50, _R_LATEST),    # 9 pts, weekly last
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_an_at_limit_escape_ranks_by_room_under_consume_first(
        self, temp_home
    ):
        """The escapes skip the landing gate, and so skipped this ranking:
        consume-first's at-limit escape sorted by weekly reset and landed on
        a 97% account while a 91% one was free."""
        h = self._fleet(temp_home, 3, strategy="consume-first")
        outcome = h.tick_with_usage({
            "1": _usage7(100, 50, _R_LATER),    # active, at its limit
            "2": _usage7(97, 50, _R_SOON),
            "3": _usage7(91, 50, _R_LATEST),
        })
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"
        assert h.active_number() == 3

    def test_a_failover_ranks_by_room_when_every_candidate_is_above(
        self, temp_home
    ):
        """Failover cannot read the active, so the candidates alone decide
        whether nothing sits below the line."""
        h = self._fleet(temp_home, 3, strategy="consume-first")
        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                         # unreadable -> failover
                "2": _usage7(97, 50, _R_SOON),
                "3": _usage7(91, 50, _R_LATEST),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "failover"
        assert h.active_number() == 3

    def test_a_failover_with_a_healthy_candidate_keeps_its_strategy(
        self, temp_home
    ):
        """One candidate below the line keeps consume-first's own ordering,
        as before: the weekly-soonest account wins."""
        h = self._fleet(temp_home, 3, strategy="consume-first")
        outcome = None
        for _ in range(3):
            outcome = h.tick_with_usage({
                "1": None,
                "2": _usage7(40, 40, _R_SOON),
                "3": _usage7(10, 10, _R_LATEST),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_a_single_healthy_peer_still_wins_normally(self, harness):
        """The escape must not fire while an ordinary target exists."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._at(harness, 3600)),
            "2": _usage(95, self._at(harness, 60)),   # soonest, but still spent
            "3": _usage(20, self._at(harness, 3600 * 5)),  # healthy
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_below_threshold_is_untouched(self, harness):
        """Nothing about the ordinary below-threshold path changes."""
        outcome = harness.tick_with_usage({
            "1": _usage(50), "2": _usage(10), "3": _usage(10),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1

    def test_all_at_limit_still_reports_exhausted(self, harness):
        """h <= 0 is still never a target: with everything truly maxed there
        is nowhere to go and the exhausted path must still own that case."""
        outcome = harness.tick_with_usage({
            "1": _usage(100, self._at(harness, 600)),
            "2": _usage(100, self._at(harness, 300)),
            "3": _usage(100, self._at(harness, 900)),
        })
        assert outcome is TickOutcome.BLOCKED
        assert harness.active_number() == 1

    def test_an_unknown_reset_loses_a_headroom_tie(self, harness):
        """The reset breaks an exact tie, and a reset nobody knows must not
        masquerade as 'back immediately' and beat a measured one."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._at(harness, 3600)),
            "2": _usage(95),                          # no resets_at at all
            "3": _usage(95, self._at(harness, 600)),  # same room, known reset
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_does_not_flap_between_two_near_equal_accounts(self, harness):
        """The escape relaxes the percentage-point hysteresis, so it owes the
        anti-flap guarantee itself: one point of room is not worth a move,
        since the target burns it back within a poll or two."""
        first = harness.tick_with_usage({
            "1": _usage(96), "2": _usage(95), "3": _usage(100),
        })
        assert first is TickOutcome.BLOCKED, "one point is not worth a switch"
        assert harness.active_number() == 1

    def test_consume_first_gets_the_same_anti_flap_guard(self, temp_home):
        """The escape must not depend on which strategy is configured.

        `if consume_first:` used to catch first, so a consume-first user
        reached the ranking without ever passing the escape's own margin —
        filtering on one axis while sorting on another. A peer one point
        better whose weekly window resets sooner must not move it.
        """
        h = self._fleet(temp_home, 3, strategy="consume-first")
        outcome = h.tick_with_usage({
            "1": _usage7(96, 50, _R_LATEST),   # active, 4 pts
            "2": _usage7(95, 50, _R_SOON),     # 5 pts, weekly soonest
            "3": _usage7(100, 50, _R_LATER),
        })
        assert outcome is TickOutcome.BLOCKED, (
            "consume-first skipped the escape's margin"
        )
        assert h.active_number() == 1

    @pytest.mark.parametrize(
        "peer_pct, moves",
        [(87.0, True), (87.1, False)],
        ids=["13-points-moves", "12.9-points-holds"],
    )
    def test_the_margin_is_capped_at_spent_headroom_points(
        self, temp_home, peer_pct, moves
    ):
        """Above SPENT_HEADROOM_PCT of active headroom the margin is that many
        points, not twice the active: the ratio would ask for 20 points here
        and hold a 90% account while an 87% one sits idle."""
        h = self._fleet(temp_home, 2, threshold=80.0)
        outcome = h.tick_with_usage({
            "1": _usage(90),         # active, 10 pts
            "2": _usage(peer_pct),
        })
        assert (outcome is TickOutcome.SWITCHED) is moves
        assert h.active_number() == (2 if moves else 1)

    @pytest.mark.parametrize(
        "departure, recovery",
        [
            # Left at 5, recovers to 19 against the active's 10: past the
            # capped 13, short of the uncapped 20. 3 on 13 also clears.
            ((95, 85, 92), (81, 90, 87)),
            # Left at 1.5, recovers to 4.5 against the active's 2: past the
            # ratio's 4, short of the +3's 5. 3 on 4 also clears.
            ((98.5, 97, 99), (95.5, 98, 96)),
        ],
        ids=["above-cap", "below-cap"],
    )
    def test_a_recovered_account_clears_the_bar_at_the_capped_margin(
        self, temp_home, departure, recovery
    ):
        """The no-return bar's release asks for the same capped margin the
        ranking does, on both sides of the cap. A release that asks for more
        than `min(2 x active, active + 3)` keeps account 1 barred while 3,
        holding less room, clears the margin and takes the move."""
        h = self._fleet(temp_home, 3, threshold=80.0)
        assert h.tick_with_usage({
            str(n): _usage(pct) for n, pct in zip((1, 2, 3), departure)
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(400.0)

        outcome = h.tick_with_usage({
            str(n): _usage(pct) for n, pct in zip((1, 2, 3), recovery)
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 1, (
            f"landed on {h.active_number()} — account 1 has recovered and "
            "holds the most room"
        )

    @pytest.mark.parametrize(
        "peer_pct, moves",
        [(98.0, True), (98.1, False)],
        ids=["double-moves", "under-double-holds"],
    )
    def test_below_the_cap_the_ratio_decides(self, harness, peer_pct, moves):
        """Under SPENT_HEADROOM_PCT of active headroom the ratio is the smaller
        margin, so a near-limit active moves as soon as a peer doubles its
        runway rather than waiting for three extra points."""
        outcome = harness.tick_with_usage({
            "1": _usage(99),         # active, 1 pt
            "2": _usage(peer_pct),
            "3": _usage(100),
        })
        assert (outcome is TickOutcome.SWITCHED) is moves
        assert harness.active_number() == (2 if moves else 1)

    def test_at_limit_trigger_still_ignores_the_landing_rule(self, harness):
        """at-limit and failover skip the whole proactive block. The escape
        must not have made the active account's 100% case *narrower* — an
        account with real headroom still wins there regardless of resets."""
        outcome = harness.tick_with_usage({
            "1": _usage(100, self._at(harness, 60)),   # active, at limit
            "2": _usage(30, self._at(harness, 86400)),  # healthy but far reset
            "3": _usage(95, self._at(harness, 120)),    # soon but spent
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2, (
            "at-limit must still take the account with real headroom"
        )
        sw = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"


class TestAllAboveRoomIsDistanceToTheLimit:
    """Over every line, room is raw headroom, whatever line each account
    carries.

    Each window is judged against its own switch line: the weekly windows
    against `autoswitch.weeklyThreshold` when it is set, and an account's
    per-account threshold stands in for the global. Under the lines the
    ranking scores line headroom, the room left under each account's own
    lines. Past them that score is the room rescaled by how much room each
    line reserved, so an account on a higher line reads roomier than its
    quota is. A limit lands at 100% whatever line the window carries, so each
    fleet below, every account over its own lines, lands on the most raw room
    (`100 - max pct`) and measures the margin in it.
    """

    def _fleet(
        self, temp_home, lines: dict[str, float] | None = None, n: int = 3,
        **settings,
    ) -> EngineHarness:
        h = EngineHarness(temp_home, **settings)
        for num in range(1, n + 1):
            h.seed(num, f"{num}@example.com")
        h.make_live("1@example.com", 1)
        for num, line in (lines or {}).items():
            h.switcher.set_account_threshold(num, line)
        h.engine = h._make_engine()
        return h

    def test_a_higher_line_does_not_make_a_fuller_account_roomier(
        self, temp_home
    ):
        """Global 90. Account 2 sits at 96% on a 95 line (line headroom 8,
        raw room 4) and resets in ten minutes; account 3 sits at 85% on an 80
        line (line headroom 7.5, raw room 15). Line headroom and the soonest
        reset both take the account four points from a hard limit."""
        h = self._fleet(temp_home, {"2": 95.0, "3": 80.0})
        now = h.clock.now
        outcome = h.tick_with_usage({
            "1": _usage(99, _iso_at(now + 3 * 3600)),     # active, 1 pt
            "2": _usage(96, _iso_at(now + 600)),
            "3": _usage(85, _iso_at(now + 4.5 * 3600)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3, (
            f"landed on {h.active_number()} — every account is over its own "
            "line, and account 3 holds 15 points to account 2's 4"
        )

    def test_a_weekly_line_does_not_make_a_weekly_window_roomier(
        self, temp_home
    ):
        """Threshold 85, weekly line 97, every account over its lines.
        Account 2's weekly window at 98% scores 10 in line headroom, ahead of
        account 3's five-hour window at 91% (9), and resets in ten minutes;
        its raw room is 2 points against 9.

        A weekly point is more work than a five-hour one, but the engine has
        no exchange rate between windows, and the 97 line says when to leave
        a weekly window, not how large it is. So the nine points win.
        """
        h = self._fleet(temp_home, threshold=85.0, weekly_threshold=97.0)
        now = h.clock.now
        outcome = h.tick_with_usage({
            "1": _usage57(99, _iso_at(now + 3 * 3600), 10),     # active, 1 pt
            "2": _usage57(10, None, 98, _iso_at(now + 600)),
            "3": _usage57(91, _iso_at(now + 4.5 * 3600), 10),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_a_room_tie_reads_the_fullest_windows_reset(self, temp_home):
        """Threshold 85, weekly line 97, the active at its five-hour limit.
        Accounts 2 and 3 both hold 2 points of raw room. Account 2's room is
        held by its weekly window (98%, back in three days), though its line
        binds on the five-hour window (95%, back in ten minutes). Account 3's
        room is held by its five-hour window (98%, back in two hours).

        The tie breaks on the reset of the window the room is measured on.
        Read on the line-binding window instead, account 2 would win on its
        ten-minute reset, and that rollover leaves it at 98% weekly.
        """
        h = self._fleet(temp_home, threshold=85.0, weekly_threshold=97.0)
        now = h.clock.now
        outcome = h.tick_with_usage({
            "1": _usage57(100, _iso_at(now + 4 * 3600),
                          50, _iso_at(now + 5 * 86400)),
            "2": _usage57(95, _iso_at(now + 600),
                          98, _iso_at(now + 3 * 86400)),
            "3": _usage57(98, _iso_at(now + 7200),
                          10, _iso_at(now + 6 * 86400)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_the_margin_is_measured_on_room_not_line_headroom(self, temp_home):
        """Global 90, the active at 97% on a 95 line: raw room 3, line
        headroom 6. Account 2 at 94% on the global line doubles the room (6
        against 3) and clears the raw margin; in line headroom (6 against 6)
        it would hold the account three points from its limit."""
        h = self._fleet(temp_home, {"1": 95.0}, n=2)
        outcome = h.tick_with_usage({"1": _usage(97), "2": _usage(94)})
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_an_at_limit_escape_ranks_by_room_under_per_account_lines(
        self, temp_home
    ):
        """The escape skips the landing gate, and with `best` it sorted by
        line headroom: 96% on a 95 line (8) over 85% on an 80 line (7.5)."""
        h = self._fleet(temp_home, {"2": 95.0, "3": 80.0})
        outcome = h.tick_with_usage({
            "1": _usage(100), "2": _usage(96), "3": _usage(85),
        })
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"
        assert h.active_number() == 3

    def test_a_failover_ranks_by_room_under_per_account_lines(self, temp_home):
        """Failover cannot read the active, so the candidates' own lines
        alone decide that nothing sits under them."""
        h = self._fleet(temp_home, {"2": 95.0, "3": 80.0})
        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None, "2": _usage(96), "3": _usage(85),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "failover"
        assert h.active_number() == 3

    def test_an_escape_reads_each_windows_own_line(self, temp_home):
        """Threshold 85, weekly line 97. Account 2's weekly window at 93% is
        under its line, so not every candidate is over its lines and the
        at-limit escape ranks the ordinary way, by line headroom: account 2
        (18.5) over account 3's five-hour window at 90% (10). A census on one
        line would call 93% over 85 and take account 3 on raw room."""
        h = self._fleet(temp_home, threshold=85.0, weekly_threshold=97.0)
        outcome = h.tick_with_usage({
            "1": _usage7(100, 10), "2": _usage7(5, 93), "3": _usage7(90, 10),
        })
        assert outcome is TickOutcome.SWITCHED
        sw = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"
        assert h.active_number() == 2


class TestASoonerResetNeverBuysAMove:
    """Over the threshold, a sooner reset is never traded for room.

    The escape used to rank by soonest reset whenever a reset sat within four
    hours, or whenever every account was nearly spent, and so took the account
    returning first over one with room left. That account then reached its
    limit within a poll or two, long before its reset helped. Each shape below
    is decided on room alone.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    @pytest.mark.parametrize(
        "shape",
        [
            # active 9 left and back in 2h; the 2-point peer is back in 8 min
            lambda at: {"1": _usage(91, at(7200)), "2": _usage(94, at(1800)),
                        "3": _usage(98, at(480))},
            # the same trade with every reset days out
            lambda at: {"1": _usage(91, at(109 * 3600)),
                        "2": _usage(94, at(80 * 3600)),
                        "3": _usage(98, at(50 * 3600))},
            # a weekly-bound active days out, a peer's 5h window back in 8 min
            lambda at: {"1": _usage7(10, 96, at(109 * 3600)),
                        "2": _usage(98, at(480)),
                        "3": _usage(99, at(90 * 3600))},
            # the active's reset unknown
            lambda at: {"1": _usage(91), "2": _usage(98, at(80 * 3600)),
                        "3": _usage(99, at(50 * 3600))},
            # everything nearly spent; the peer holds less and resets sooner
            lambda at: {"1": _usage(97.5, at(500 * 3600)),
                        "2": _usage(98.0, at(490 * 3600)),
                        "3": _usage(100)},
        ],
        ids=[
            "minutes-away", "days-away", "weekly-bound-active",
            "unknown-active-reset", "spent-band",
        ],
    )
    def test_a_sooner_reset_on_less_room_does_not_move(self, harness, shape):
        outcome = harness.tick_with_usage(shape(lambda s: self._at(harness, s)))
        assert harness.active_number() == 1, (
            "traded room for a sooner reset on an account that reaches its "
            "limit first"
        )
        assert outcome is not TickOutcome.SWITCHED

    def test_a_peer_with_real_headroom_wins_whatever_its_reset(self, harness):
        """Ranking by room is not "never move": a peer holding materially
        more quota is the right landing, its reset days away or not."""
        outcome = harness.tick_with_usage({
            "1": _usage(97, self._at(harness, 50 * 3600)),   # active, 3 left
            "2": _usage(91, self._at(harness, 109 * 3600)),  # 9 left
            "3": _usage(98, self._at(harness, 60 * 3600)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_an_unreadable_peer_does_not_veto_the_escape(self, temp_home):
        """Every-candidate-above counts the MEASURED candidates. A sentinel
        row (unreadable credential, keychain locked) yields `None` headroom,
        and counting it would keep the landing rule on with nowhere to land."""
        h = EngineHarness(temp_home)
        for n, e in ((1, "a@example.com"), (2, "b@example.com"),
                     (3, "c@example.com"), (4, "d@example.com")):
            h.seed(n, e)
        h.make_live("a@example.com", 1)

        outcome = h.tick_with_usage({
            "1": _usage(99, self._at(h, 109 * 3600)),  # active, 1 left
            "2": _usage(95, self._at(h, 80 * 3600)),   # 5 left
            "3": _usage(99, self._at(h, 50 * 3600)),
            "4": USAGE_TOKEN_EXPIRED,                  # sentinel: headroom None
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2


class TestAHeadroomTieTakesTheSoonerReset:
    """Equal room, and the reset decides rather than the slot number."""

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def test_equal_headroom_takes_the_sooner_reset(self, harness):
        """Two peers with IDENTICAL headroom, one back in 5h and one in 500h.
        Without the reset in the key the tie falls through to sequence order,
        so the choice depends on which slot each account happens to occupy.
        Headroom still outranks it: the reset is the key's second element."""
        out = harness.tick_with_usage({
            "1": _usage(96, self._at(harness, 300 * 3600)),   # active, 4 pts
            "2": _usage(92, self._at(harness, 500 * 3600)),   # 8 pts, LAST
            "3": _usage(92, self._at(harness, 5 * 3600)),     # 8 pts, soonest
        })
        assert out is TickOutcome.SWITCHED
        assert harness.active_number() == 3, (
            "equal headroom, and the 5h reset lost to the 500h one on slot order"
        )


class TestAllAboveHeadroomDoesNotFlap:
    """Over the threshold the headroom ranking needs its own anti-flap margin.

    The first cut required only *strictly more* headroom, which is no margin
    at all: one point is enough to move, and the account we move to burns that
    point back within a poll or two. Measured live, four switches
    in 35 minutes, each buying one point and each costing a credential rewrite:

        +0 min   acct 1 (5% left) -> acct 2 (6%)
        +21 min  acct 2 (4% left) -> acct 1 (5%)
        +26 min  acct 1           -> acct 2
        +35 min  acct 2 (2% left) -> acct 1 (3%)

    The ordinary path uses ``hysteresis_pct`` (10 points), but that is
    unmeetable here by construction — everything is within a few points of its
    limit, so requiring ten would park the engine and let it ride into the
    wall, which is the failure #202 exists to prevent.

    A RATIO is the right unit in the endgame: with two points left, what
    matters is how many times more runway the target has, not how many points.
    Requiring the target to hold ``HORIZON_HEADROOM_RATIO`` times the active
    account's headroom makes the move one-way by construction — the reverse
    would need the new active to fall to a quarter of what it just beat. It
    is capped at ``SPENT_HEADROOM_PCT`` points, since past that the ratio asks
    for more room than an account over the line has; the no-return bar keeps
    the capped move one-way.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def _days_out(self, harness, hours):
        """Absolute reset ANCHORED on first use, per (harness, hours).

        `_at(harness, seconds)` computes `now + seconds` from the CURRENT
        clock every call. Called again after `harness.clock.advance(...)`
        with the same `hours`, that keeps producing "N hours from NOW",
        which never approaches -- a real `resets_at` is a fixed epoch, and
        the remaining time to it shrinks as the clock advances. Memoizing
        the first computed timestamp per (harness, hours) makes repeated
        calls in a multi-tick loop return the SAME absolute instant, so it
        genuinely draws nearer as the test's clock advances.
        """
        cache = self.__dict__.setdefault("_days_out_cache", {})
        key = (id(harness), hours)
        if key not in cache:
            cache[key] = self._at(harness, hours * 3600)
        return cache[key]

    def test_one_point_of_headroom_does_not_move(self, harness):
        """The measured flap: 95% active against a 94% peer, both days out."""
        outcome = harness.tick_with_usage({
            "1": _usage(95, self._days_out(harness, 109)),   # active, 5 left
            "2": _usage(94, self._days_out(harness, 80)),    # 6 left
            "3": _usage(99, self._days_out(harness, 50)),
        })
        assert harness.active_number() == 1, (
            "moved for one point of headroom; the target burns it back and the "
            "engine ping-pongs (measured: 4 switches in 35 minutes)"
        )
        assert outcome is not TickOutcome.SWITCHED

    def test_the_return_leg_is_blocked_too(self, harness):
        """Same shape with the roles reversed — symmetric, so neither leg runs."""
        outcome = harness.tick_with_usage({
            "1": _usage(96, self._days_out(harness, 109)),   # active, 4 left
            "2": _usage(95, self._days_out(harness, 80)),    # 5 left
            "3": _usage(99, self._days_out(harness, 50)),
        })
        assert harness.active_number() == 1
        assert outcome is not TickOutcome.SWITCHED

    def test_nine_points_beat_a_spent_peer_back_in_an_hour(self, harness):
        """Acct 2 works again in an hour but reaches its limit within a
        minute or two of landing; acct 3's nine points carry the session
        through that hour and past it."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._days_out(harness, 300)),    # active, 1 left
            "2": _usage(98.5, self._days_out(harness, 1)),    # 1.5 left, back in 1h
            "3": _usage(91, self._days_out(harness, 400)),    # 9 left
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3, (
            f"landed on {harness.active_number()} — took a peer with a point "
            "and a half over one holding nine"
        )

    def test_a_burn_walk_settles_instead_of_oscillating(self, harness):
        """A burn walk settles instead of oscillating.

        Only the active burns, both resets days out. The margin is measured
        against the active, and burn changes the active, so on its own a pair
        could clear it in both directions; the no-return bar is what stops
        the return leg. What must hold is that a walk SETTLES: at most two
        moves in 24 ticks, then stationary.
        """
        seen = []
        pct = {"1": 96.0, "2": 92.0}          # 4.0 and 8.0 points
        for _ in range(24):
            harness.tick_with_usage({
                "1": _usage(pct["1"], self._days_out(harness, 20)),
                "2": _usage(pct["2"], self._days_out(harness, 80)),
            })
            active = harness.active_number()
            seen.append(active)
            pct[str(active)] = min(99.95, pct[str(active)] + 0.25)   # burn
            harness.clock.advance(301.0)

        moves = [n for i, n in enumerate(seen) if i == 0 or n != seen[i - 1]]
        assert len(moves) <= 2, (
            f"move sequence {moves} — a burn walk that keeps moving is a flap, "
            "whatever axis each leg took"
        )
        assert seen[-4:] == [seen[-1]] * 4, (
            f"active trace {seen} — the walk never settled"
        )

    def test_the_no_return_filter_does_not_block_the_at_limit_escape(
        self, harness
    ):
        """Every sibling anti-flap gate is scoped to the proactive triggers.

        `at-limit` and `failover` skip them by design — there we are escaping a
        dead account, not optimising a return time. The no-return filter ran in
        `_tick_inner` BEFORE the trigger is consulted, so it stripped the
        candidate from those escapes too.

        Measured, 2 accounts, the active exhausted and the peer at full quota:

            base 9f35426   switches on tick 1
            here           switches=0, "no-candidates" every tick, 720 ticks

        Nothing releases it: `lastSwitchFrom` is only rewritten by a successful
        switch, and the field is what prevents the switch. On a 3-account fleet
        it also emits AllExhaustedEvent — a false claim that reaches the user
        as a macOS notification and a critical TUI row while a peer sits at 0%.
        """
        harness.engine._mutate_state(
            lambda st: st.__setitem__("lastSwitchFrom", "2")
        )
        outcome = harness.tick_with_usage({
            "1": _usage(100),      # active, exhausted -> at-limit
            "2": _usage(0),        # the account we left, now at full quota
        })
        assert outcome is TickOutcome.SWITCHED, (
            "the at-limit escape was refused because we had left that account "
            "once — the engine sits on an exhausted account with a peer at 0%"
        )
        assert harness.active_number() == 2

    def test_a_burn_walk_never_returns_to_what_it_left(self, harness):
        """A walk on a pair that starts level ends, however it moves.

        Measured before the no-return bar, only the active burning at 0.5
        pts/tick, both resets days out, 24 ticks:

            pcts (96,92) resets (20h, 80h)    moves [2, 1]        settles
            pcts (92,92) resets (500h,400h)   moves [1, 2, 1, 2]  does not

        The margin is measured against the ACTIVE, so burn walks the pair
        across it repeatedly and each crossing re-opens a move.

        Refusing the account we most recently left bounds it — but identity
        alone has no release, and on a 2-account fleet that is a permanent
        proactive lockout (see the sibling test). Released by asking the
        ranking, the walk is still BOUNDED: it ends, because each return has to
        clear the margin and burn makes that harder every time.

        A trace of the exact moves used to sit here. It has been re-taken three
        times and come back different every time — the walk depends on the
        release, and the release changed between every two traces. The
        assertion is on SETTLING for the same reason.

        So this asserts a BOUND, not zero returns. Zero was a property of the
        release-less filter, and that property is what made the lockout
        permanent. A walk that ends is the real requirement; the live incident
        this class documents was four moves in 35 minutes and still climbing.
        """
        pct = {"1": 92.0, "2": 92.0}
        seen = []
        # 60, not 24: the settling point moves with fleet size — a longer
        # ring walks further before it comes back — and 24 ticks caught this
        # shape mid-walk.
        for _ in range(60):
            harness.tick_with_usage({
                "1": _usage(pct["1"], self._days_out(harness, 500)),
                "2": _usage(pct["2"], self._days_out(harness, 400)),
            })
            active = harness.active_number()
            seen.append(active)
            pct[str(active)] = min(99.95, pct[str(active)] + 0.5)
            harness.clock.advance(301.0)

        moves = [n for i, n in enumerate(seen) if i == 0 or n != seen[i - 1]]
        # SETTLING is the property, not a move count. `len(moves) <= 4` was
        # true of this 2-account shape and false of every other — the bar
        # refuses only the ONE account left last, so a longer ring walks
        # further before it comes back, and every fleet size settles.
        #
        # The per-size counts that used to be quoted here did not re-measure
        # after the release changed. A count that holds for one fleet size and
        # one release reads as a bound and is neither. What the walk has to do
        # is END.
        assert len(set(seen[-8:])) == 1, (
            f"move sequence {moves} — the walk was still moving in the last "
            "eight ticks, so it does not settle at all"
        )

    def test_a_proactive_move_does_not_lock_out_the_next_one(self, harness):
        """The no-return filter has no release condition on a 2-account fleet.

        `lastSwitchFrom` is written only by a SUCCESSFUL switch, and on two
        accounts the filter removes the only candidate — so the switch that
        would rewrite it can never happen. Self-perpetuating, and persisted:
        it survives a restart and a week of wall clock.

        Reached by ONE ordinary proactive move, no seeded state. After it, the
        peer resets to full and the active keeps burning; every proactive tick
        answers "no-candidates" while a 0% account sits there. The engine
        escapes only at a hard 100%, which is the feature turned off — the
        user hits the limit they were supposed to be switched away from.

        Asserts on the SWITCH, not on the state field: the field being clear
        proves nothing about whether a move can happen, and the scoped filter
        deliberately leaves the field set on the at-limit path.
        """
        assert harness.tick_with_usage({
            "1": _usage(92, self._days_out(harness, 500)),
            "2": _usage(10, self._days_out(harness, 400)),
        }) is TickOutcome.SWITCHED
        assert harness.active_number() == 2
        harness.clock.advance(301.0)

        # The account we left is now fully reset; the new active burns on.
        outcomes = []
        for _ in range(20):
            outcomes.append(harness.tick_with_usage({
                "1": _usage(0, self._days_out(harness, 400)),
                "2": _usage(97, self._days_out(harness, 500)),
            }))
            harness.clock.advance(1801.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"20 ticks / 10h of outcomes {[o.name for o in outcomes]} — the "
            "peer was at 0% the whole time and the active burned to 97%. The "
            "one proactive move disabled proactive switching permanently."
        )

    def test_an_ordinary_departure_does_not_stall_on_a_weekly_bound_peer(
        self, temp_home
    ):
        """The anti-flap snapshot stalls ORDINARY departures too, not
        just failover, whenever the barred peer is weekly-bound.

        Same root as the failover recovery leg (a release keyed away from
        the ACTIVE), reached without any failover: an ordinary consume-first
        departure records
        `leftHeadroom`/`leftRecoveryAt`, and `_left_account_recovered`'s
        headroom leg (`h >= left_headroom + SPENT_HEADROOM_PCT`) can only
        rise when the barred peer's OWN headroom improves. A peer whose
        headroom is pinned by 7-day utilization (5-hour rollovers do not
        raise it) never improves, and its `resets_at` is a fixed absolute
        that never creeps nearer, so the recovery leg cannot fire either —
        both legs are permanently unsatisfiable even though the peer is
        already 35x better than the active.

        Peer 1's reset (20 days out) stays sooner than active account 2's
        (400 days out) throughout, so the ordinary consume-first
        reset-ordering gate does not exclude it either; only the anti-flap
        snapshot does.

        DISCRIMINATES RELATIONAL FROM ABSOLUTE: the first tick below
        (active_pct=50, active_headroom=50.0) is chosen so that ANY absolute
        floor at or below 70 — the defect class an earlier cut shipped,
        which this test could not tell apart from a relational fix — would
        release the peer immediately (70 clears a `>= floor<=70` bar
        outright), while the relational fix
        needs `70 > 50 x 2 + 3 = 103`, which is false, so it must still hold
        at that first tick. Only once the active has burned enough for the
        RATIO against it (not the peer's own absolute value) to clear does
        the release fire.
        """
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage7(30, 30, self._days_out(h, 20)),   # 70 pts, resets in 20d
            "2": _usage7(50, 50, self._days_out(h, 10)),   # 50 pts, resets SOONER
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(301.0)

        outcomes = []
        for active_pct in (50, 80, 90, 95, 98, 99.5, 100):
            outcomes.append(h.tick_with_usage({
                "1": _usage7(30, 30, self._days_out(h, 20)),   # frozen, 70 pts
                "2": _usage7(active_pct, active_pct, self._days_out(h, 400)),
            }))
            h.clock.advance(301.0)

        assert outcomes[0] is not TickOutcome.SWITCHED, (
            f"{[o.name for o in outcomes]} — the very first tick (active at "
            "50%, ratio only 1.4x) already switched. An absolute floor <= 70 "
            "would fire here immediately; the relational fix must not."
        )
        assert TickOutcome.SWITCHED in outcomes[:-1], (
            f"{[o.name for o in outcomes]} — peer 1 held 70 points the whole "
            "time, far ahead of the active, and the engine only returned "
            "once the active hit a hard 100%"
        )

    def test_a_filtered_candidate_does_not_forge_an_all_exhausted_claim(
        self, temp_home
    ):
        """The filter runs BEFORE `truly_exhausted`, so it hides the evidence.

        A healthy peer removed from `oauth_candidates` cannot make the `all()`
        False, and the engine then claims every account is exhausted. The user
        gets a macOS notification and a critical TUI row while that peer sits
        at 0%, and `_blocked_wait_long` stretches the poll interval, so the
        recovery it is wrong about arrives slower too.

        Needs a genuinely spent THIRD account: with only the filtered peer the
        list goes empty and the tick exits at `no-candidates` first — measured,
        3 ticks of `no-candidates` and no event. The false claim needs the
        remaining candidates to be real and all spent, which is the shape a
        user on three accounts actually hits.

        Reached on the proactive path, which the at-limit escape test does not
        cover. Asserts on the EVENT the user sees, not on the candidate list.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(100, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(301.0)

        h.events.clear()
        h.tick_with_usage({
            "1": _usage(0, self._days_out(h, 400)),    # the one we left: FULL
            "2": _usage(97, self._days_out(h, 500)),
            "3": _usage(100, self._days_out(h, 300)),  # genuinely spent
        })
        assert not any(isinstance(e, AllExhaustedEvent) for e in h.events), (
            f"events {[type(e).__name__ for e in h.events]} — account 1 is at "
            "0%; the fleet is not exhausted, the filter hid the one peer that "
            "disproves it"
        )

    def test_the_bar_does_not_hide_the_account_from_the_census(
        self, temp_home
    ):
        """Barring a candidate must not make it cease to EXIST.

        Removing it from `oauth_candidates` fed eight consumers a list with a
        healthy account missing. `truly_exhausted` is the loudest: measured,
        peer 1 holding 15 points while the engine emitted AllExhaustedEvent —
        a macOS notification and a critical TUI row — because `all()` over the
        shortened list was vacuously true.

        DRIVES THE BARRED BRANCH, which is the part the previous tests missed.
        Peer 15 pts against active 10 pts does NOT satisfy `left >= active x
        2`, so the release does not fire and the bar is genuinely in effect.
        Both earlier tests used a 0% peer against a 97% active, where the
        release always fired — measured, disabling the filter outright left
        the whole suite green.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(100, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(301.0)

        h.events.clear()
        h.tick_with_usage({
            "1": _usage(85, self._days_out(h, 400)),   # left; 15 pts, BARRED
            "2": _usage(90, self._days_out(h, 500)),   # active; 10 pts
            "3": _usage(100, self._days_out(h, 300)),  # genuinely spent
        })
        assert not any(isinstance(e, AllExhaustedEvent) for e in h.events), (
            f"events {[type(e).__name__ for e in h.events]} — account 1 holds "
            "15 points; barring it from the CHOICE must not erase it from the "
            "fleet"
        )

    def test_the_bar_lifts_when_it_would_leave_nothing(self, temp_home):
        """Identity has no release of its own, and the ratio cannot cover it.

        `lastSwitchFrom` is rewritten only by a successful switch — the one
        the bar prevents — so on two accounts it was permanent. The ratio
        release does not reach it either: `left >= active x 2` is unsatisfiable
        for any active headroom above 50, and consume-first fires exactly
        there. Measured before this: active 70 pts against a peer at 100 pts,
        20 ticks answering below-threshold, still locked after seven days.

        A bar that leaves the engine nothing to choose is a stall, not
        anti-flap.
        """
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage7(95, 95, self._days_out(h, 500)),
            "2": _usage7(5, 5, self._days_out(h, 400)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(301.0)

        outcomes = []
        for _ in range(20):
            outcomes.append(h.tick_with_usage({
                # left; weekly window resets SOONEST, which is what
                # consume-first ranks on
                "1": _usage7(0, 0, self._days_out(h, 10)),
                "2": _usage7(30, 30, self._days_out(h, 500)),   # active, 70 pts
            }))
            h.clock.advance(1801.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"20 ticks of {[o.name for o in outcomes]} — the only peer was "
            "barred with no way to lift it, so consume-first is off for good"
        )

    def test_the_bar_never_applies_to_an_escape(self, harness):
        """`at-limit` and `failover` skip every anti-flap gate by design.

        There we are escaping a dead or unreadable active, not optimising a
        return time — and the account we left may be the only place to go.
        Measured: dropping the trigger check left the full suite green, so
        nothing pinned it. The at-limit half is defended for the wrong reason
        (at-limit implies `active_headroom <= 0`, so the ratio release fires
        anyway); failover has no such accident, because an unreadable active
        gives `active_headroom is None` and the release cannot fire.

        Asserts on the BAR, not on a tick outcome: the ratio release makes the
        at-limit case pass either way, which is what hid this.
        """
        state = {"lastSwitchFrom": 1}
        # 12 pts against an active on 10: does NOT clear the capped margin
        # `min(active x 2, active + 3)` == 13, so the release cannot fire and
        # only the trigger check can answer. A peer far ahead would pass for
        # the wrong reason.
        headroom = {"1": 12.0, "2": 10.0, "3": 1.0}
        usage = {n: _usage(100.0 - h) for n, h in headroom.items()}
        for trigger in ("at-limit", "failover"):
            for active in (10.0, None):
                assert harness.engine._no_return_account(
                    trigger, state, headroom, active, ["1", "3"], harness.settings,
                    usage=usage,
                ) is None, (
                    f"trigger={trigger} active_headroom={active} barred the "
                    "account we left; an escape must reach every candidate"
                )
        # The control: the SAME state bars on a proactive tick.
        assert harness.engine._no_return_account(
            "proactive", state, headroom, 10.0, ["1", "3"], harness.settings,
            usage=usage,
        ) == "1", "premise: these inputs are barred when the trigger allows it"

    @pytest.mark.parametrize(
        "landed,live,expect",
        [
            ("2", 2, "3"),   # the engine is still standing where it landed
            ("2", 3, "1"),   # the user moved 2 -> 3 by hand
            (2, 2, "3"),     # same pair, `lastSwitchTo` recorded as an int
            (2, 3, "1"),
            (None, 3, "3"),  # pre-upgrade record: no `lastSwitchTo` at all
        ],
    )
    def test_the_bar_only_holds_while_the_engine_is_where_it_landed(
        self, temp_home, landed, live, expect
    ):
        """A MANUAL switch away from the landing undoes the move the bar guards.

        The bar refuses to undo THIS ENGINE'S own last move. Once the user
        switches by hand the engine is no longer sitting where it put itself
        and that move is already undone, so barring where it came FROM
        protects nothing — it just withholds the fleet's best account.
        Reproduced: engine 1 -> 2, user 2 -> 3 by hand, account 1 still
        barred while it holds the most room, so the engine holds a poorer
        active until the at-limit escape.

        NO RELEASE LEG COVERS IT. `_no_return_account` returns the barred
        account as soon as `recovered` is False, before its ratio leg is
        read, and the leaves-nothing retry in `_rank` is gated on the same
        `recovered`. Account 1 is 12 points here against 11 at departure and
        its binding reset is the SAME absolute instant, so nothing on any axis
        says it improved — measured, and that is what makes the hold
        permanent rather than momentary.

        THROUGH `tick()`, NOT THE PREDICATE: `current` has to be threaded
        from the call site into `_no_return_account`, and this module has
        already shipped a bar whose unit was pinned while its wiring was not
        (see `test_the_bar_reaches_the_ranking_through_tick`). Measured here:
        dropping `kw["current"]` at the call site leaves a direct-call test
        of the gate entirely green.

        TYPES DIFFER ACROSS THE COMPARISON: `lastSwitchTo` is written from
        `_perform`'s `number: str` while `lastSwitchFrom` comes from
        `account_ref(number: int | None, ...)`. The `landed=2` / `live=2` row
        is the one a bare `==` fails — `2 != "2"` releases a bar that must
        hold — so the row asserting the HOLD is what pins the normalisation.

        ABSENT `lastSwitchTo` KEEPS THE BAR: a record written before the key
        existed cannot prove the engine moved away, and this module treats
        every other missing field the same conservative way. Letting absence
        disarm would silently drop the anti-flap bound for one upgrade cycle
        — the last row, whose engine stays put exactly like the on-landing
        rows.
        """
        # Threshold 80 leaves room over the line for a margin the bar can
        # change: at 90 every account over it holds 10 points or fewer.
        h = EngineHarness(temp_home, threshold=80.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        # Fixed absolute instants: account 1's reset must be the SAME instant
        # at departure and on the deciding tick, or the recovery leg reads a
        # reset creeping nearer as a genuine improvement and releases.
        back = {n: self._at(h, secs) for n, secs in
                (("1", 1800.0), ("2", 7200.0), ("3", 3600.0))}

        assert h.tick_with_usage({
            "1": _usage(89, back["1"]),    # 11 pts: the departure baseline
            "2": _usage(10, back["2"]),
            "3": _usage(89, back["3"]),
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        state = h.engine._read_state()
        assert state["lastSwitchFrom"] == 1 and state["lastSwitchTo"] == "2", (
            f"premise: production writes an int `from` and a str `to` — got "
            f"{state.get('lastSwitchFrom')!r} / {state.get('lastSwitchTo')!r}"
        )
        h.engine._mutate_state(
            lambda st: st.pop("lastSwitchTo", None) if landed is None
            else st.__setitem__("lastSwitchTo", landed)
        )
        if live != 2:
            h.make_live("c@example.com", 3)   # the user switches BY HAND
        assert h.switcher.current_account_number() == str(live), (
            "premise: the live login is where this row says it is"
        )
        h.clock.advance(301.0)

        # Everything over the line. Account 1 holds the most room, but only a
        # point more than at departure and under `active x 2 + 3`, with the
        # same reset instant, so no release leg can fire on its own. Each
        # active's best peer clears the margin (2: 8.5 >= 5+3; 3: 12 >=
        # 8.5+3), so where the engine ends up is the bar's answer.
        h.tick_with_usage({
            "1": _usage(88, back["1"]),     # barred; 12 pts
            "2": _usage(95, back["2"]),     # 5 pts
            "3": _usage(91.5, back["3"]),   # 8.5 pts
        })
        # The LIVE login, not `activeAccountNumber`: a hand switch moves the
        # former and not the latter, which is the whole premise of this test.
        assert h.switcher.current_account_number() == expect, (
            f"lastSwitchTo={landed!r} live={live}: ended up on "
            f"{h.switcher.current_account_number()}, want {expect}. The bar "
            "must apply only while the engine is still standing on the "
            "account it switched to; a hand switch away undoes the move it "
            "guards"
        )

    def test_the_bar_actually_removes_the_account_from_the_ranking(
        self, harness
    ):
        """The bar has to BAR something, and nothing pinned that.

        Measured: disabling it outright — `if num == no_return` -> `if False`
        — left the whole suite green, this class included. Both sibling tests
        assert what happens when the bar is LIFTED (the census stays intact,
        the lockout ends), so neither notices when it never engages.

        Drives `_rank_candidates` directly. Through `tick()` the cooldown and
        the hysteresis gates decide these inputs first, so the same pair moves
        identically with the bar on and off — measured across 12 peer/active
        combinations, every one identical. The ranking is the only place the
        bar's effect is observable in isolation.
        """
        from claude_swap.settings import AutoSwitchSettings

        args = dict(
            trigger="proactive",
            consume_first=False,
            oauth_candidates=["1", "3"],
            usage={"1": _usage(40), "2": _usage(96), "3": _usage(99)},
            headroom={"1": 60.0, "2": 4.0, "3": 1.0},
            current="2",
            active_headroom=4.0,
            settings=AutoSwitchSettings(),
            now=harness.clock.now,
        )
        unbarred, _, _, _ = harness.engine._rank_candidates(no_return=None, **args)
        barred, _, _, _ = harness.engine._rank_candidates(no_return="1", **args)

        assert list(unbarred) == ["1"], (
            f"premise: account 1 holds 60 points against an active on 4 and "
            f"is the pick when nothing bars it — got {list(unbarred)}"
        )
        assert list(barred) == [], (
            f"the bar did not remove account 1 from the ranking: {list(barred)}"
        )

    def test_the_bar_lifts_when_the_only_alternative_cannot_be_chosen(
        self, temp_home
    ):
        """Existing is not the same as being an alternative.

        The leaves-nothing release asked whether any OTHER account exists. A
        third account that exists but can never qualify — at its limit, or with
        unreadable headroom — answered yes while offering the ranking nothing,
        so the release never fired and the n=2 stall simply moved to n>=3.

        Measured before this, one ordinary proactive move and no seeded state:
        30 ticks / 30h all BLOCKED with the active on 2 points and the barred
        peer on 3, while the same fleet with the bar cleared switches on the
        first tick.

        THIRD ACCOUNT AT ITS LIMIT on purpose: with a healthy third the bar is
        correct and the sibling tests cover it. The defect needs an alternative
        that the ranking loop would skip anyway. The barred peer has recovered
        (its binding reset is now 10h out, against 500h at departure) and
        clears the margin, but not the bar's own `left >= active x 2`
        release, so only the leaves-nothing retry can lift the bar.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(100, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(301.0)

        outcomes = []
        for _ in range(30):
            outcomes.append(h.tick_with_usage({
                "1": _usage(92.5, self._days_out(h, 10)),  # barred, 7.5 pts
                "2": _usage(96, self._days_out(h, 500)),   # active, 4 pts
                "3": _usage(100, self._days_out(h, 300)),  # exists, spent
            }))
            h.clock.advance(3601.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"30 ticks of {[o.name for o in outcomes[:6]]}… — the only "
            "choosable peer was barred and the third account is at its limit, "
            "so the bar left the engine nothing"
        )

    def test_the_bar_lifts_for_an_alternative_the_ranking_would_reject(
        self, temp_home
    ):
        """Not-at-its-limit is not the same as rankable.

        The predicate above was `(headroom.get(n) or 0.0) > 0.0` — "has any
        points left". That is only the FIRST of the gates a candidate must
        clear: over the threshold it also needs the margin
        (`_all_above_margin_met`). A third account holding ONE point clears
        `> 0.0` and nothing else, so the release stayed shut and the n>=3
        stall the release above was written for came straight back one point
        up.

        Measured, one ordinary proactive move and no seeded state: barred peer
        3.5 pts / back in 10h, active 2 pts / 500h out, third 1 pt — 30 ticks
        all BLOCKED. Here the barred peer holds 7.5 against an active on 4, so
        it clears the margin and misses the bar's ratio release. The control
        below is the same fleet with `lastSwitchFrom` popped and switches on
        the first tick, so the bar is the cause.

        This is the third time this release has been fixed one step short of
        the gate that actually decides (present -> not-at-limit -> rankable),
        which is why the fix is no longer a predicate that PREDICTS the
        ranking: `_tick_inner` now asks the ranking itself and re-ranks unbarred
        when the bar empties the list.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(99, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(301.0)

        outcomes = []
        for _ in range(30):
            outcomes.append(h.tick_with_usage({
                "1": _usage(92.5, self._days_out(h, 10)),   # barred, 7.5 pts
                "2": _usage(96, self._days_out(h, 500)),    # active, 4 pts
                "3": _usage(99, self._days_out(h, 300)),    # 1 pt: > 0, unrankable
            }))
            h.clock.advance(3601.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"30 ticks of {[o.name for o in outcomes[:6]]}… — the third "
            "account holds one point, which passes `> 0.0` and no ranking "
            "gate, so the bar left the engine nothing"
        )

    def test_an_unreadable_barred_account_does_not_crash_the_tick(
        self, harness
    ):
        """`headroom.get(barred)` is None when that slot's usage is unreadable.

        The ratio release compares it against `active_headroom * RATIO`, so
        without the None check the tick raises `TypeError: '>=' not supported
        between instances of 'NoneType' and 'float'` — inside `_tick_inner`,
        on an ordinary proactive tick, whenever the account we just left has
        no readable usage. Measured: dropping `left_headroom is not None` left
        the whole suite green, so nothing pinned it.

        Asserts the CALL returns rather than the tick outcome: which account
        wins is the ranking's business, and a crash is the defect.
        """
        state = {"lastSwitchFrom": 1}
        headroom = {"2": 10.0, "3": 40.0}       # slot 1 unreadable — absent
        usage = {n: _usage(100.0 - h) for n, h in headroom.items()}
        assert harness.engine._no_return_account(
            "proactive", state, headroom, 10.0, ["1", "3"], harness.settings,
            usage=usage,
        ) == "1", (
            "an unreadable barred account must still bar — unknown headroom "
            "is not evidence it beats us"
        )

    def test_the_same_fleet_moves_with_the_bar_cleared(self, temp_home):
        """The control for the test above: identical state, no bar.

        Without this, a stall could be the fleet's own numbers rather than the
        bar, and the assertion above would be measuring nothing. Same seeds,
        same usage, same clock — only `lastSwitchFrom` is popped.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(99, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(301.0)
        h.engine._mutate_state(lambda st: st.pop("lastSwitchFrom", None))

        assert h.tick_with_usage({
            "1": _usage(92.5, self._days_out(h, 10)),
            "2": _usage(96, self._days_out(h, 500)),
            "3": _usage(99, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED, (
            "the control blocked too — the stall above is the fleet's numbers, "
            "not the bar, and that assertion is measuring nothing"
        )

    def test_the_bar_reaches_the_ranking_through_tick(self, temp_home):
        """The bar's production WIRING, which nothing pinned.

        `_no_return_account` is computed inside `_rank` and threaded into
        `_rank_candidates`. Measured: replacing that computation with
        `no_return = None` — the whole feature off in production — left the
        full suite green. The only test of the bar's effect drives
        `_rank_candidates` directly and passes `no_return` by hand, so the unit
        was pinned and the integration was not: any refactor that drops the
        kwarg reverts the anti-flap bound silently.

        Asserts a DIFFERENT DESTINATION, not a block: the leaves-nothing
        release is now answered by the ranking itself, so a bar that empties
        the list re-ranks unbarred and the engine moves anyway. A fleet where
        the bar blocks therefore proves nothing about the wiring — the only
        observable left is the engine landing somewhere else.

        WITH THE ACTIVE ABOVE SPENT_HEADROOM_PCT, where the margin is capped
        and so smaller than the bar's own `left >= active x RATIO` release.
        Below it the two are the SAME inequality, so anything the bar could
        remove the loop had already dropped. Here the account we left clears
        the margin without having recovered, which is where the bar bites.

        ONE fleet, ticked twice: `temp_home` is a single home and a second
        `EngineHarness` over it inherits the first run's roster, so the control
        comes from popping `lastSwitchFrom`, not from a fresh box.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(50, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(301.0)
        assert h.engine._read_state().get("lastSwitchFrom") is not None, (
            "premise: the move recorded what it left"
        )

        # Account 1 holds a point more than at departure, under `active x 2
        # + 3`, on the same reset instant, so it has not recovered. Both peers
        # clear the active's margin of 7.
        second = {
            "1": _usage(91, self._days_out(h, 500)),     # left; 9 pts
            "2": _usage(96, self._days_out(h, 400)),     # active, 4 pts
            "3": _usage(92.5, self._days_out(h, 300)),   # 7.5 pts
        }
        assert h.tick_with_usage(second) is TickOutcome.SWITCHED
        assert h.active_number() == 3, (
            "the bar never reached the ranking through tick() — the engine "
            "went back to the account it had just left, which holds more "
            "room than the peer it should have taken"
        )

        # Control: same numbers, the bar removed — the most room wins. The
        # clock advances past the post-switch cooldown.
        h.make_live("b@example.com", 2)
        h.set_active(2)
        h.clock.advance(301.0)
        h.engine._mutate_state(lambda st: st.pop("lastSwitchFrom", None))
        assert h.tick_with_usage(second) is TickOutcome.SWITCHED
        assert h.active_number() == 1, (
            "premise: unbarred, the account we left holds the most room and IS "
            "the pick — without this the assertion above would pass on a "
            "fleet where 3 wins for its own reasons"
        )

    def test_the_release_needs_the_barred_account_to_have_improved(
        self, temp_home
    ):
        """An empty barred ranking is a reason to ASK, not a reason to release.

        On two accounts the barred ranking is ALWAYS empty — barring the only
        candidate necessarily empties the list — so a release keyed on
        emptiness alone is a no-op at n=2, which is the fleet size the flap was
        reported on. Measured on the emptiness-only release, sweeping active x
        barred headroom x both reset shapes through `_rank_candidates(
        no_return="1", oauth_candidates=["1"])`:

            n=2 barred-rank EMPTY=320 NONEMPTY=0

        So the retry fired every time and the bar never applied. The cited flap
        reproduced unchanged: pcts 92/92, resets 500h/400h, 60 ticks gave
        `[1, 2, 1, 2]` with the bar ON and `[1, 2, 1, 2]` with `lastSwitchFrom`
        popped every tick — identical, and worse than base's single move.

        WHAT SEPARATES THE TWO STATES is not the ranking, which only sees the
        present. It is whether the barred account is a different proposition
        from the one we left. At each leg of that walk it was not:

            t8   1->2   left 1 holding 4.0 pts, 500h out
            t20  2->1   account 1 holds 4.0 pts, 500h out   <- nothing changed
            t22  1->2   account 2 holds 2.0 pts, 400h out   <- nothing changed

        Every return won because the ACTIVE burned down, never because the
        target recovered. That is the flap, exactly.

        Both legs of the test below are the flap shape: the barred account is
        no better than we left it on either axis. The bar must hold even
        though the ranking is empty and the tick therefore does nothing.

        WALKED PAST THE OLD BOUNDARY: the pre-fix dominance leg was a bare
        `h > active x RATIO`, which held only up to and including ratio
        exactly 2.00 (`active=2.0` pts) and opened on the very next cell
        (`active=1.8`) — measured, on this fleet. The fixed leg adds a flat
        `+SPENT_HEADROOM_PCT` on top of the ratio, so the boundary against
        this same 4.0-pt frozen
        peer moves from `active=2.0` to `active=0.5` — the walk below covers
        every cell in between, well past where the bare ratio opened.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(96, self._days_out(h, 500)),   # 4 pts
            "2": _usage(92, self._days_out(h, 400)),   # 8 pts
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(3612.0)

        outcomes = []
        # 98 (2.0 pts, the old exact boundary) through 99.5 (0.5 pts, the new
        # boundary's last holding cell) — well past where the bare ratio
        # opened, at 1.8 pts.
        for active_pct in (98.0, 98.2, 98.4, 99.0, 99.5):
            outcomes.append(h.tick_with_usage({
                # unchanged since we left it: same headroom, same reset
                "1": _usage(96, self._days_out(h, 500)),
                "2": _usage(active_pct, self._days_out(h, 400)),   # active, burnt down
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED not in outcomes, (
            f"{[o.name for o in outcomes]} — the engine went back to an "
            "account that is exactly as we left it. The ranking flipped "
            "because the active burned, not because the target recovered; "
            "that is the flap this bar exists for."
        )

    def test_the_release_fires_on_this_same_fleet_once_the_peer_actually_improves(
        self, temp_home
    ):
        """The release partner for the hold above: SAME fleet, PEER moves.

        The sibling test proves the bar holds no matter how far the active
        burns while the peer is frozen. Without this partner, an
        over-conservative predicate that never releases at all — the
        permanent 2-account lockout this branch has already fixed twice —
        would also pass that test, since "never SWITCHED" is satisfied
        trivially by "never releases anything, ever". This uses the exact
        same departure (1 at 4.0 pts / 500h, 2 at 8.0 pts / 400h) and then
        lets account 1 recover to full quota while the active sits at the
        SAME 98% the sibling test holds at — the only variable that changes
        is the peer.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(96, self._days_out(h, 500)),   # 4 pts
            "2": _usage(92, self._days_out(h, 400)),   # 8 pts
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(3612.0)

        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                "1": _usage(0, self._days_out(h, 500)),    # RECOVERED: reset to full
                "2": _usage(98, self._days_out(h, 400)),   # active, same 98% as the hold
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} — account 1 reset to full quota, "
            "the peer's own state, and the engine never returned; a bar that "
            "never releases at any active burn is the permanent lockout, not "
            "anti-flap"
        )

    def test_a_departure_at_full_quota_is_immediately_eligible(self, temp_home):
        """`left_headroom == 100.0` must not be a permanent lockout.

        `h >= left_headroom + SPENT_HEADROOM_PCT` is `h >= 103.0` when the
        departure was recorded at a full 100.0 points — unsatisfiable forever,
        because `oauth.account_headroom` caps `h` at 100.0
        (`100 - max(pct)`, and pct cannot go negative). consume-first departs
        BELOW the threshold, so this is the routine case, not a corner one: a
        fresh/full account handed off to a sooner-resetting peer records
        exactly this.

        The account below holds the SAME 100.0 points at every check (never
        spent anything) and the SAME resets_at (no recovery-axis movement
        either) — the only way this switches is if a departure at the cap is
        treated as needing no recovery on the headroom axis.
        """
        h = EngineHarness(temp_home, strategy="consume-first", threshold=90.0)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage7(0.0, 0.0, self._days_out(h, 500)),
            "2": _usage7(0.0, 0.0, self._days_out(h, 100)),
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        assert h.engine._read_state().get("leftHeadroom") == 100.0, (
            "premise: consume-first recorded a full-quota departure"
        )
        h.clock.advance(301.0)

        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                # unchanged since departure on BOTH axes
                "1": _usage7(0.0, 0.0, self._days_out(h, 500)),
                "2": _usage7(90.0, 0.0, self._days_out(h, 100)),
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} — account 1 never dropped below a "
            "full 100.0 points and is the only peer; refusing it is the "
            "unsatisfiable-above-97 lockout, not anti-flap"
        )

    def test_the_clamp_stays_load_bearing_when_dominance_does_not_fire(
        self, harness
    ):
        """Dominance must not shadow the `min(..., 100.0)` clamp — a new
        leg silently disarming an existing guard's killer, a shape this
        module has hit before.

        The sibling test above (`test_a_departure_at_full_quota_is_
        immediately_eligible`) uses active=10, where dominance ALSO fires
        (`100 > 10*2+3`), so mutating away the clamp there is invisible: the
        dominance leg answers True regardless of the clamp. Isolate the
        clamp with an active_headroom chosen so dominance is FALSE
        (`100 > 60*2+3=123` is false) while the clamp (`100 >= min(98+3,
        100)`) is still True — exactly the shape measured (left=98 /
        peer=100 / active=60) as flipping between clamp on/off.
        """
        state = {"lastSwitchFrom": "1", "leftHeadroom": 98.0, "leftRecoveryAt": None}
        recovered = harness.engine._left_account_recovered(
            state,
            {"1": _usage(0)},
            {"1": 100.0},
            60.0,
            harness.settings,
            harness.clock(),
        )
        assert recovered is True, (
            "the clamp must still release a departure recorded at a near-full "
            "leftHeadroom even where dominance over the active does not fire"
        )
        # Control: without the clamp (`h >= left_headroom + SPENT_HEADROOM_PCT`
        # unclamped -> `h >= 101.0`), 100.0 fails and this would be False —
        # confirms the clamp, not some other leg, is what makes it True.
        assert not (100.0 >= 98.0 + SPENT_HEADROOM_PCT), (
            "premise: the unclamped threshold is unsatisfiable at h=100.0"
        )

    def test_the_dominance_leg_does_not_silently_read_an_unreadable_active_as_no_dominance(
        self, harness
    ):
        """`active_headroom is None` must not collapse onto the same
        answer as "the peer genuinely does not dominate".

        The consume-first two-phase commit reassigns `active_headroom` from
        an escalated refetch WITHOUT re-classifying the trigger
        (`autoswitch.py:1152-1168`) -- so a phase-2 refetch that cannot read
        the active reaches this predicate with `trigger in ("proactive",
        "consume-first")` (in scope for the bar) and `active_headroom is
        None`. Before the fix, the dominance leg's own `active_headroom is
        not None` guard silently turned "cannot compare" into "does not
        dominate", identical to a peer that genuinely fails the ratio test.

        Same peer (frozen at 40 pts, well past the `+SPENT_HEADROOM_PCT`
        margin at any active this small) with only the active's readability
        changed:

            active_headroom=2.0   (readable)   -> True
            active_headroom=None  (unreadable) -> must ALSO be True

        Measured pre-fix: readable gave True (`40 > 2*2+3`), unreadable gave
        False -- same peer, same reality, opposite answers, purely from
        losing the ability to read a THIRD account.
        """
        state = {"lastSwitchFrom": "2", "leftHeadroom": 40.0, "leftRecoveryAt": None}
        usage = {"2": _usage(60.0)}  # peer frozen at 40 pts headroom
        readable = harness.engine._left_account_recovered(
            state, usage, {"2": 40.0}, 2.0, harness.settings, harness.clock(), "1",
        )
        unreadable = harness.engine._left_account_recovered(
            state, usage, {"2": 40.0}, None, harness.settings, harness.clock(), "1",
        )
        assert readable is True, "premise: a readable, dominant active releases"
        assert unreadable is True, (
            f"readable={readable} unreadable={unreadable} -- the SAME peer, "
            "unchanged, must not flip to HOLD purely because the active "
            "became unreadable; that silently scores 'cannot read' the same "
            "as 'does not dominate'"
        )

    def test_no_return_account_does_not_re_bar_an_already_recovered_peer_when_the_active_is_unreadable(
        self, harness
    ):
        """Measured directly against `_no_return_account`: with `recovered`
        already established True, the function's OWN ratio leg has the same
        `active_headroom is None` ambiguity as the predicate that feeds it --
        an unreadable active must not re-impose the bar on a peer already
        judged recovered.

        `recovered=True` is fixed on both calls (this isolates
        `_no_return_account`'s own leg from the fix already applied to
        `_left_account_recovered`). Same barred peer at 40 pts, dominating a
        2-pt active by 20x -- readable releases (`None`); measured pre-fix
        that unreadable stayed barred (`'2'`) for the identical peer, purely
        because the second, redundant ratio check inside `_no_return_account`
        could not confirm dominance without a readable active.
        """
        state = {"lastSwitchFrom": "2", "leftHeadroom": 40.0, "leftRecoveryAt": None}
        headroom = {"2": 40.0}
        usage = {n: _usage(100.0 - h) for n, h in headroom.items()}
        for trigger in ("proactive", "consume-first"):
            readable = harness.engine._no_return_account(
                trigger, state, headroom, 2.0, recovered=True, settings=harness.settings,
                usage=usage,
            )
            unreadable = harness.engine._no_return_account(
                trigger, state, headroom, None, recovered=True, settings=harness.settings,
                usage=usage,
            )
            assert readable is None, f"premise: {trigger} releases when readable"
            assert unreadable is None, (
                f"trigger={trigger} readable={readable!r} "
                f"unreadable={unreadable!r} -- the same already-recovered peer "
                "must not be re-barred purely because the active became "
                "unreadable"
            )

    def test_the_all_spent_recovery_leg_carries_its_own_hysteresis(
        self, temp_home
    ):
        """The failover recovery leg needs a margin too.

        Without `RECOVERY_HYSTERESIS_S`, any reset that drifts a second
        nearer than the active's reads as "the barred peer recovered" --
        the same drift-is-not-recovery hole the ordinary path's recovery
        leg already guards against (`test_a_reset_that_crept_nearer_is_not_
        a_recovery`), but on the failover leg. Both accounts sit over the
        threshold (peer 5 pts, active 2 pts, threshold
        90 -> floor 10) so the landing leg cannot fire and only the
        recovery leg decides; the peer's reset is 60s sooner than the
        active's, well inside the 300s margin, so this must NOT release.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        state = {"lastSwitchFrom": "1", "leftHeadroom": None, "leftRecoveryAt": None}
        usage = {
            "1": _usage(95.0, self._at(h, 3600.0)),        # 5 pts, back in 1h
            "2": _usage(98.0, self._at(h, 3660.0)),        # 2 pts, back in 1h+60s
        }
        recovered = h.engine._left_account_recovered(
            state, usage, {"1": 5.0}, 2.0, h.settings, h.clock(), "2",
        )
        assert recovered is False, (
            "the peer's reset is only 60s sooner than the active's, well "
            "inside RECOVERY_HYSTERESIS_S (300s) -- without the margin any "
            "drift in resets_at releases the all-spent failover hold"
        )

    def test_the_dominance_fallback_does_not_fire_below_its_own_floor(
        self, harness
    ):
        """The unreadable-active fallback still has a floor -- it is not an
        unconditional release once the active goes unreadable.

        Ordinary-path snapshot (`leftHeadroom` a real baseline), active
        unreadable, and the peer currently BELOW the landing floor
        (`h=5 < 100-90=10`). None of the other legs can fire either (peer
        far under `left_headroom + SPENT_HEADROOM_PCT`, and no reset info
        at all so the recovery leg's `inf < inf - 300` is false), so a
        correct predicate holds.
        """
        state = {"lastSwitchFrom": "2", "leftHeadroom": 40.0, "leftRecoveryAt": None}
        usage = {"2": _usage(95.0)}  # 5 pts, no resets_at at all
        recovered = harness.engine._left_account_recovered(
            state, usage, {"2": 5.0}, None, harness.settings, harness.clock(), "1",
        )
        assert recovered is False, (
            "the peer is unreadable-active-fallback-eligible in shape only -- "
            "at 5 pts it is BELOW the landing floor (10), so the fallback "
            "must not release it just because the active went unreadable"
        )

    def test_no_return_accounts_unreadable_active_fallback_has_a_floor_too(
        self, harness
    ):
        """`_no_return_account`'s own unreadable-active fallback leg needs
        the same floor as the predicate that feeds it -- not an
        unconditional release once the active is unreadable.

        `recovered=True` fixed (isolates this leg). Barred peer at 5 pts,
        active unreadable -- 5 is BELOW the landing floor (10 at the
        default threshold), so the bar must still apply.
        """
        state = {"lastSwitchFrom": "2"}
        headroom = {"2": 5.0}
        usage = {n: _usage(100.0 - h) for n, h in headroom.items()}
        no_return = harness.engine._no_return_account(
            "proactive", state, headroom, None, recovered=True,
            settings=harness.settings, usage=usage,
        )
        assert no_return == "2", (
            "the barred peer at 5 pts is below the landing floor (10); an "
            "unreadable active must not unconditionally release it"
        )

    def test_a_reset_that_crept_nearer_is_not_a_recovery(self, temp_home):
        """The recovery leg carries `RECOVERY_HYSTERESIS_S`, and it must.

        Without a margin (`< was - 0.0`) any reset that moved a second nearer
        counts as the barred account "recovering", and a `resets_at` that
        drifts — a refetch landing a slightly different estimate, or simply a
        nearer window starting to bind — hands the flap a release for free.
        That is the same shape as the ratio gate before it was gated: a
        threshold burn crosses on its own.

        Measured with the margin removed: the walk below returns to account 1
        because its binding reset reads 60s nearer than the value recorded at
        departure, while its headroom is unchanged.

        `RECOVERY_HYSTERESIS_S` is longer than one poll cycle, so jitter on a
        reset timestamp cannot release the bar.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        depart = self._at(h, 500 * 3600)
        assert h.tick_with_usage({
            "1": _usage(96, depart),                    # 4 pts
            "2": _usage(92, self._days_out(h, 400)),    # 8 pts
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(3612.0)

        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                # same headroom as at departure; the reset crept 60s nearer,
                # which is well inside RECOVERY_HYSTERESIS_S
                "1": _usage(96, self._at(h, 500 * 3600 - 3612 - 60)),
                "2": _usage(98, self._days_out(h, 400)),
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED not in outcomes, (
            f"{[o.name for o in outcomes]} — a reset one minute nearer is not "
            "the barred account recovering; without the margin any drift in "
            "`resets_at` releases the bar"
        )

    def test_an_unschedulable_account_that_gained_a_reset_has_recovered(
        self, temp_home
    ):
        """`inf` is the right departure value for an unknown reset, not zero.

        `_binding_recovery_ts` returns `inf` for a binding window with no
        usable `resets_at` — an account nobody can schedule around — and
        `_perform` stores that as JSON `null`. Reading it back as `0.0` makes
        the recovery leg unsatisfiable, because no real timestamp is below
        `0 - RECOVERY_HYSTERESIS_S`, so an account that gained a reset while we
        were away is refused forever on that axis.

        That IS an improvement, and it is one the headroom leg cannot see: the
        account below holds the same 4 points it had at departure, so only the
        reset changed. Measured with the default flipped to `0.0`: 10 ticks
        BLOCKED with the peer back in an hour.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(96),                            # 4 pts, NO reset known
            "2": _usage(92, self._days_out(h, 400)),
        }) is TickOutcome.SWITCHED
        assert h.engine._read_state().get("leftRecoveryAt") is None, (
            "premise: the departure reset was unknown and stored as null"
        )
        h.clock.advance(3612.0)

        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                # SAME 4 points; only the reset is now known, and it is near
                "1": _usage(96, self._at(h, 3600)),
                "2": _usage(98, self._days_out(h, 400)),
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} — the barred account went from "
            "unschedulable to back-in-an-hour, which the headroom leg cannot "
            "see; reading the stored null as 0.0 makes that unreachable"
        )

    def test_a_switch_that_recorded_no_snapshot_still_releases(
        self, temp_home
    ):
        """No departure snapshot means release, and that direction is chosen.

        State written before `leftHeadroom`/`leftRecoveryAt` existed — an
        upgrade in place, with the file persisted across restarts — names a
        barred account and carries no evidence about it either way. The two
        failure modes are not symmetric: barring on absent evidence is the
        permanent proactive lockout this branch has already fixed twice, and it
        survives a restart and a week of wall clock, while releasing costs at
        most one extra move that the next switch then records properly.

        Measured with the default flipped to `return False`: the shape below
        answers BLOCKED for 20 ticks with a peer at full quota.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        # A pre-upgrade record: the bar is named, the snapshot is not there.
        h.engine._mutate_state(lambda st: st.update({"lastSwitchFrom": "2"}))
        h.engine._mutate_state(lambda st: st.pop("leftHeadroom", None))
        h.engine._mutate_state(lambda st: st.pop("leftRecoveryAt", None))
        assert "leftHeadroom" not in h.engine._read_state(), (
            "premise: the state carries no departure snapshot"
        )

        outcomes = []
        for _ in range(20):
            outcomes.append(h.tick_with_usage({
                "1": _usage(97, self._days_out(h, 500)),   # active, 3 pts
                "2": _usage(0, self._days_out(h, 400)),    # barred, FULL quota
            }))
            h.clock.advance(1801.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"20 ticks of {[o.name for o in outcomes[:6]]}… — state written "
            "before the snapshot field existed barred the only peer forever, "
            "which is the persisted lockout, not anti-flap"
        )

    def test_absence_of_a_snapshot_releases_even_a_poor_or_unreadable_peer(
        self, harness
    ):
        """The pre-upgrade absence guard must fire before the null check.

        The sibling test above only drives absence with a peer at FULL quota
        — `(headroom.get(barred) or 0.0) >= 100.0 - SPENT_HEADROOM_PCT` also
        happens to return `True` for that shape, so a suite with only that
        case cannot tell "the absence guard ran" from "the near-full floor
        happened to agree with it". Genuinely absent keys carry NO evidence
        either way (`_perform` never ran to record any), which is a different
        state from a failover's `(None, None)` — real evidence the departure
        was unmeasurable — and the two must not collapse onto the same
        answer merely because they share a code path once the leading `if
        "leftHeadroom" not in state: return True` guard is gone.

        Drives the two shapes that DO tell them apart: the barred account
        POOR (well under the near-full floor) and UNREADABLE (`headroom` is
        `None`, which the null-check branch maps to `0.0` via `or 0.0` and
        so also fails the floor). Absence must still release both.
        """
        state = {"lastSwitchFrom": "2"}  # pre-upgrade: keys genuinely absent

        assert harness.engine._left_account_recovered(
            state, {"2": _usage(96)}, {"2": 4.0}, 2.0, harness.settings, harness.clock()
        ) is True, (
            "a pre-upgrade record (no snapshot) must release even when the "
            "barred account is currently poor (4 pts) — absence of evidence "
            "is not the same state as a measured-unmeasurable failover"
        )
        assert harness.engine._left_account_recovered(
            state, {"2": None}, {"2": None}, 2.0, harness.settings, harness.clock()
        ) is True, (
            "a pre-upgrade record (no snapshot) must release even when the "
            "barred account is currently unreadable — absence of evidence "
            "releases regardless of what can be measured right now"
        )

    def test_a_failover_departure_does_not_disarm_the_bar(self, temp_home):
        """`(None, None)` from a failover must not read the same as `absent`.

        `_perform` writes `leftHeadroom`/`leftRecoveryAt` unconditionally on
        every trigger, including `failover`, where `active_headroom` is None
        (that is the definition of failover) and the recorded recovery is
        `inf` -> stored as `null`. The resulting state —
        `{"leftHeadroom": null, "leftRecoveryAt": null}`, KEYS PRESENT — is
        byte-identical over JSON to a pre-upgrade record where the keys were
        never written, and the old code read both with `state.get(...)`,
        which cannot tell presence-with-null from absence.

        Reached with a real failover (active usage unreadable for
        `unhealthy_ticks` ticks), then the classic flap shape: the barred
        account frozen at 4 pts, the new active burning from 4 pts down past
        the exact boundary (98.2%) a bare dominance leg opens at —
        `4.0 > 1.8 x 2` — walked further still, to a bare sliver (99.9%,
        0.1 pts). Measured on this exact fleet, the bare leg switched back
        to the frozen peer at 98.2%. This leaves the ORDINARY-path shape
        (`test_the_release_needs_the_barred_account_to_have_improved`) as
        the sibling proving the general
        dominance leg's own margin separately; this one is failover-only,
        which never reads `leftHeadroom`/`leftRecoveryAt` at all, so it also
        discriminates a relational fix from an absolute one: mutate the
        failover leg to a bare `h >= 4.0` (the peer's own constant value) and
        every tick below flips to SWITCHED, because that mutant no longer
        reads the active at all.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        frozen1 = self._days_out(h, 500)
        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                              # unreadable -> failover
                "2": _usage(4, self._days_out(h, 400)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        state = h.engine._read_state()
        assert "leftHeadroom" in state, (
            "premise: _perform writes the keys unconditionally even on failover"
        )
        assert state.get("leftHeadroom") is None
        assert state.get("leftRecoveryAt") is None

        h.clock.advance(301.0)
        outcomes = []
        # 98.0 (2.0 pts, the old boundary), 98.2 (1.8 pts, where the bare
        # leg opened), then further still down to a bare sliver — the peer
        # never moves, so nothing on this walk is evidence it improved.
        for active_pct in (98.0, 98.2, 98.4, 99.0, 99.5, 99.9):
            outcomes.append(h.tick_with_usage({
                "1": _usage(96, frozen1),                     # frozen, 4 pts
                "2": _usage(active_pct, self._days_out(h, 400)),
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED not in outcomes, (
            f"{[o.name for o in outcomes]} — a failover departure was treated "
            "as 'no evidence, release', undoing the failover once the active "
            "burned far enough, however far — the peer never changed"
        )

    def test_a_failover_departure_still_unreadable_does_not_crash_or_release(
        self, temp_home
    ):
        """The barred peer staying unreadable after a failover must hold cleanly.

        `_left_account_recovered`'s `(None, None)` branch reads the barred
        account's CURRENT headroom to tell "still unmeasurable" from
        "measurable again". `headroom.get(barred)` is `None` when the peer is
        still unreadable, and a comparison against that (`None >= 97.0`)
        raises `TypeError` in Python 3 rather than silently doing the wrong
        thing — so a guard that drops the `is not None` check is not a subtle
        release-too-early bug, it is a crash on every tick this shape
        produces. Guard against both: no exception, and no release on
        no-evidence-either-way.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                              # unreadable -> failover
                "2": _usage(4, self._days_out(h, 400)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

        h.clock.advance(301.0)
        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                "1": None,                                    # still unreadable
                "2": _usage(98, self._days_out(h, 400)),       # active, burnt down
            }))
            h.clock.advance(301.0)

        assert TickOutcome.ERROR not in outcomes, (
            f"{[o.name for o in outcomes]} — comparing the barred peer's "
            "unreadable (`None`) headroom against the release threshold must "
            "not raise; a bare `h >= ...` with no `is not None` guard does"
        )
        assert TickOutcome.SWITCHED not in outcomes, (
            f"{[o.name for o in outcomes]} — the barred peer never became "
            "readable; that is 'still unmeasurable', not a recovery"
        )

    def test_a_failover_departure_releases_once_the_peer_is_readable_again(
        self, temp_home
    ):
        """`(None, None)` must not be a PERMANENT lockout once the peer heals.

        The sibling test above holds the bar while the failed-over peer is
        STILL unreadable or still poor — correct, and the flap 0b369e0 fixed.
        But `_left_account_recovered`'s original fix (`return False`
        unconditionally on `(None, None)`) held it forever: nothing in that
        branch ever looked at the peer's CURRENT state, so a peer that went
        unreadable -> readable at full quota with a near reset could never
        release the proactive/consume-first bar. On a 2-account fleet there
        is no third account to switch to, so that is a permanent proactive
        lockout, not anti-flap.

        Same failover setup as the sibling test, but this time account 1
        comes back READABLE at full quota with a near reset while the active
        burns below the threshold — a real change of state, not a flap.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                              # unreadable -> failover
                "2": _usage(4, self._days_out(h, 400)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        state = h.engine._read_state()
        assert state.get("leftHeadroom") is None and state.get(
            "leftRecoveryAt"
        ) is None, "premise: a failover snapshot, keys present, values null"

        h.clock.advance(301.0)
        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                "1": _usage(0, self._days_out(h, 10)),    # READABLE, full, near reset
                "2": _usage(95, self._days_out(h, 400)),  # active below threshold
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} — peer 1 went unreadable -> "
            "readable at full quota with a near reset while the active fell "
            "below the threshold. The engine stayed put: a permanent "
            "proactive lockout, not the bounded hold this predicate should "
            "produce."
        )

    def test_a_failover_departure_releases_a_healthy_but_not_near_full_peer(
        self, temp_home
    ):
        """`(None, None)` must release a HEALTHY peer, not just a near-full one.

        `test_a_failover_departure_releases_once_the_peer_is_readable_again`
        only proves the bar is not PERMANENT — it drives the peer to a full
        100.0, which also clears a fixed near-100 floor. The original bug
        here was an absolute `>= 97.0` floor, unreachable for any peer that
        had spent more than 3% of its weekly window.

        THIS IS DELIBERATELY NOT RELATIONAL TO THE ACTIVE: making this
        branch dominance-vs-active is exactly what broke
        `test_a_failover_departure_does_not_disarm_the_bar`
        — a `(None, None)` snapshot has no recorded baseline for either
        headroom or recovery, so there is nothing to diff the ACTIVE's burn
        away from; any leg that reads the active here reproduces the flap the
        moment the active burns far enough, however far. What this branch
        uses instead is `h > 100 - settings.threshold`: the same "would the
        ranking accept this as a landing spot" test every candidate already
        passes (`:1617`), so the floor is the user's OWN policy rather than a
        hardcoded constant, and it moves when they change it. It genuinely
        cannot tell "the peer just recovered" from "the peer was always this
        good" — there is nothing recorded to tell them apart on a failover
        departure — so both land on RELEASE, which is the documented,
        measurement-backed choice (see `_left_account_recovered`'s docstring)
        for a case R-A and R-B cannot be separated in.

        Reached with a real failover, same setup as the sibling tests, then
        the peer comes back READABLE at 70 points (well over the default
        threshold-derived floor of 10, well over the 4-point flap the bar
        must still catch) while the active burns to 2.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                              # unreadable -> failover
                "2": _usage(4, self._days_out(h, 400)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        state = h.engine._read_state()
        assert state.get("leftHeadroom") is None and state.get(
            "leftRecoveryAt"
        ) is None, "premise: a failover snapshot, keys present, values null"

        h.clock.advance(301.0)
        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                "1": _usage(30, self._days_out(h, 10)),   # READABLE, 70 pts
                "2": _usage(98, self._days_out(h, 400)),  # active burnt to 2 pts
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} — peer 1 is READABLE at 70 points, "
            "35x the active's 2 points, and the engine never returned. The "
            "release floor is absolute (h >= 97), so any peer past 3% of its "
            "weekly window is held until the active hits its own limit."
        )

    def test_a_failover_departure_releases_when_the_peer_resets_first_in_the_all_spent_regime(
        self, temp_home
    ):
        """The failover floor is the exact complement of all-spent, so a
        peer that resets first can never release the bar.

        `_every_account_above_threshold` is True exactly when every account,
        active included, sits at or under `100 - threshold`. The failover
        release floor at `_left_account_recovered` demands the barred peer
        sit STRICTLY ABOVE `100 - threshold` -- the exact complement of the
        same quantity. So whenever the fleet is all-spent, the floor cannot
        be cleared by any measured headroom, and without the recovery leg the
        bar would hold until the active hit its own limit.

        Same failover setup as the sibling tests above, but both accounts
        now sit over the threshold (peer 4 pts, active 2.0 pts -- both under
        the default floor of 10, and the peer clears the margin) and the
        peer's binding reset is 5 minutes away against the active's 400 hours
        out. See the sibling test below for the snapshot-stripped control
        proving this exact fleet is choosable, so a stall here is the floor,
        not the ranking.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                              # unreadable -> failover
                "2": _usage(4, self._at(h, 400 * 3600)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        state = h.engine._read_state()
        assert state.get("leftHeadroom") is None and state.get(
            "leftRecoveryAt"
        ) is None, "premise: a failover snapshot, keys present, values null"

        h.clock.advance(301.0)
        outcomes = []
        for _ in range(8):
            outcomes.append(h.tick_with_usage({
                "1": _usage(96.0, self._at(h, 300.0)),      # 4 pts, 5 min out
                "2": _usage(98.0, self._days_out(h, 400)),  # 2.0 pts, 400h out
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} -- peer 1 sits over the threshold "
            "at 4 pts and resets in 5 minutes against the active's 2.0 pts / "
            "400h out; the floor `h > 100 - threshold` is the complement of "
            "all-spent so it can never release here however soon the peer "
            "returns"
        )

    def test_the_recovery_leg_requires_the_actives_reset_to_be_known_not_merely_absent(
        self, temp_home
    ):
        """`_binding_recovery_ts` returns `inf` in THREE states, and NONE of
        them means "never": no relevant window at all, no blocking window
        naming a parseable `resets_at`, and every blocking reset already
        elapsed. All three mean "we do not know". A bare
        predicate `peer < active - HYST` treats all of them alike, so an
        active whose `resets_at` is simply unreported reads as WORSE than a
        peer that is finite but arbitrarily far out (400h), and the bar
        releases onto it on no evidence at all.

        Same failover setup as the sibling all-spent tests above (peer
        barred at departure, active burns down), then a single tick with
        three
        variants of the active's reset -- only the active's `resets_at`
        differs across rows:

            active reset UNREPORTED  -> must BLOCK (hold: unknown != never)
            active resets in 500h    -> must SWITCH (the intended release)
            active resets in 10min   -> must BLOCK (guard still works)
        """
        cases = [
            (
                "active reset UNREPORTED (no resets_at)",
                lambda h: _usage(98.0),
                TickOutcome.BLOCKED,
                2,
            ),
            (
                "CONTROL active resets in 500h (finite, still later than peer)",
                lambda h: _usage(98.0, self._days_out(h, 500)),
                TickOutcome.SWITCHED,
                1,
            ),
            (
                "CONTROL active resets in 10min (finite, sooner than peer)",
                lambda h: _usage(98.0, self._at(h, 600)),
                TickOutcome.BLOCKED,
                2,
            ),
        ]
        for label, active_row, expected_outcome, expected_active in cases:
            h = EngineHarness(temp_home)
            h.seed(1, "a@example.com")
            h.seed(2, "b@example.com")
            h.make_live("a@example.com", 1)

            outcome = None
            for _ in range(3):  # unhealthy_ticks default is 3
                outcome = h.tick_with_usage({
                    "1": None,                              # unreadable -> failover
                    "2": _usage(4, self._at(h, 400 * 3600)),
                })
                h.clock.advance(60.0)
            assert outcome is TickOutcome.SWITCHED
            assert h.active_number() == 2

            h.clock.advance(301.0)
            out = h.tick_with_usage({
                "1": _usage(96.0, self._at(h, 400 * 3600)),  # barred peer, 400h out
                "2": active_row(h),                            # active
            })
            assert out is expected_outcome and h.active_number() == expected_active, (
                f"{label}: got {out.name}/active={h.active_number()}, want "
                f"{expected_outcome.name}/active={expected_active}"
            )

    def test_the_isfinite_guard_must_not_hold_when_a_near_peer_is_available(
        self, temp_home
    ):
        """`math.isfinite(active_recovery_ts)` reads ALL THREE `inf` states
        as "unknown, hold" -- but two of them are
        ordinary API shapes for an active that is plainly alive and burning:
        no `resets_at` reported, or a `resets_at` already elapsed. On those
        the bar now sits on a near-spent active even when the peer is back
        within `RECOVERY_HORIZON_S`.

        Same failover setup as the sibling all-spent tests (peer barred at
        departure, active burns down), then a single tick with four
        variants -- only the ACTIVE's `resets_at` (and, for NEG, the peer's)
        differs across rows:

            POS   active reset 400h out, peer back in ~50min  -> SWITCHED
            NEG   active reset 400h out, peer only 60s sooner -> BLOCKED
            DMG-a active reset UNREPORTED, peer back in ~50min-> SWITCHED
            DMG-b active reset in the PAST, peer back in ~50min-> SWITCHED

        POS/NEG must already pass unfixed -- they pin the guard's intended
        behaviour (both controls invariant, across the damage table).
        DMG-a/DMG-b fail against 5c69ad2 because `isfinite` reads the
        active's `inf` as "unknown" and holds even though the peer is
        inside the horizon.
        """
        cases = [
            (
                "POS active reset 400h out, peer ~50min out",
                lambda h: _usage(98.0, self._at(h, 400 * 3600)),
                lambda h: self._at(h, 3000.0),
                TickOutcome.SWITCHED,
                1,
            ),
            (
                "NEG active reset 400h out, peer only 60s sooner",
                lambda h: _usage(98.0, self._at(h, 400 * 3600)),
                lambda h: self._at(h, 400 * 3600 - 60.0),
                TickOutcome.BLOCKED,
                2,
            ),
            (
                "DMG-a active NO resets_at, peer ~50min out",
                lambda h: _usage(98.0),
                lambda h: self._at(h, 3000.0),
                TickOutcome.SWITCHED,
                1,
            ),
            (
                "DMG-b active reset in PAST, peer ~50min out",
                lambda h: _usage(98.0, self._at(h, -3600.0)),
                lambda h: self._at(h, 3000.0),
                TickOutcome.SWITCHED,
                1,
            ),
        ]
        for label, active_row, peer_reset, expected_outcome, expected_active in cases:
            h = EngineHarness(temp_home)
            h.seed(1, "a@example.com")
            h.seed(2, "b@example.com")
            h.make_live("a@example.com", 1)

            outcome = None
            for _ in range(3):  # unhealthy_ticks default is 3
                outcome = h.tick_with_usage({
                    "1": None,                              # unreadable -> failover
                    "2": _usage(4, self._at(h, 400 * 3600)),
                })
                h.clock.advance(60.0)
            assert outcome is TickOutcome.SWITCHED
            assert h.active_number() == 2

            h.clock.advance(301.0)
            out = h.tick_with_usage({
                "1": _usage(96.0, peer_reset(h)),  # barred peer, 4 pts (below floor)
                "2": active_row(h),                # active, 2 pts
            })
            assert out is expected_outcome and h.active_number() == expected_active, (
                f"{label}: got {out.name}/active={h.active_number()}, want "
                f"{expected_outcome.name}/active={expected_active}"
            )

    def test_left_snapshot_uses_the_ranking_now_not_a_fresh_clock_read(
        self, temp_home
    ):
        """`left_snapshot` used to re-read `self.clock()` AFTER the
        ranking had already decided on a `now`, instead of reusing
        that same value. On a fake, non-advancing clock the two reads are
        identical, so no existing test could see the difference -- on a real
        wall clock any elapsed time between the two reads (however small) can
        tip a reset that was still in the future at ranking time into the
        past by the second read, turning a real `leftRecoveryAt` into `null`.

        Drives that divergence directly with a scripted clock: the value
        returned to the ranking's `now=self.clock()` sits BEFORE the active's
        binding reset; the value that a SECOND, independent `self.clock()`
        call would see (what the old code did) sits AFTER it. The recorded
        `leftRecoveryAt` must reflect the ranking-time read.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        ranking_now = 1_000_000.0
        reset_at = self._iso_at(ranking_now + 100.0)   # future at ranking_now
        stale_reread = ranking_now + 200.0             # past reset_at

        # Enough values for the OLD code's clock() call order (pre-tick
        # check, ranking now, left_snapshot re-read, freshen expiry check,
        # _perform's lastSwitchAt) with a couple of spares so neither code
        # path can exhaust the sequence.
        clock_values = iter([
            ranking_now, ranking_now, stale_reread,
            stale_reread, stale_reread, stale_reread,
        ])
        with patch.object(h.engine, "clock", side_effect=lambda: next(clock_values)):
            outcome = h.tick_with_usage({
                "1": _usage(95, reset_at),
                "2": _usage(10),
            })
        assert outcome is TickOutcome.SWITCHED
        state = h.engine._read_state()
        assert state.get("leftRecoveryAt") == ranking_now + 100.0, (
            f"leftRecoveryAt={state.get('leftRecoveryAt')!r} -- a SECOND, "
            "independent clock() read after the ranking already decided "
            "would see the reset as already past and record None; the "
            "snapshot must use the value the ranking itself decided on"
        )

    def _iso_at(self, epoch_seconds):
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(epoch_seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def test_the_all_spent_stall_above_is_the_floor_not_the_fleet(
        self, temp_home
    ):
        """Control for the test above: strip the failover snapshot to the
        pre-upgrade shape on the IDENTICAL fleet, and it switches on the very
        next tick -- proving the stall above comes from the floor being the
        complement of all-spent, not from the fleet having nowhere to go.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):
            outcome = h.tick_with_usage({
                "1": None,
                "2": _usage(4, self._at(h, 400 * 3600)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

        # Strip to the pre-upgrade shape: barred is named, no departure
        # evidence recorded at all -- absence releases, by design.
        h.engine._mutate_state(lambda st: st.pop("leftHeadroom", None))
        h.engine._mutate_state(lambda st: st.pop("leftRecoveryAt", None))
        assert "leftHeadroom" not in h.engine._read_state()

        h.clock.advance(301.0)
        outcome = h.tick_with_usage({
            "1": _usage(96.0, self._at(h, 300.0)),
            "2": _usage(98.0, self._days_out(h, 400)),
        })
        assert outcome is TickOutcome.SWITCHED, (
            "the identical fleet with no departure snapshot recorded "
            "switches on the very next tick -- the fleet is choosable, so "
            "the failover-shaped stall in the sibling test is the floor's "
            "own construction, not a property of the ranking"
        )

    def test_a_failover_hold_still_escapes_at_limit(self, temp_home):
        """The failover hold blocks the PROACTIVE return, not every return.

        `_no_return_account` scopes at-limit and failover out of the bar by
        design (`if trigger not in ("proactive", "consume-first"): return
        None`) — a failover-installed hold hard-blocks the proactive path via
        `_left_account_recovered`'s unconditional `return False`, but that
        predicate is never even consulted on the at-limit path. Without this
        test, a permanent-forever hold (e.g. accidentally deleting the
        trigger scope check, or a future refactor routing at-limit through
        the same predicate) would pass every other test in this class and
        strand the engine on an exhausted account with a healthy peer sitting
        right there.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):  # unhealthy_ticks default is 3
            outcome = h.tick_with_usage({
                "1": None,                              # unreadable -> failover
                "2": _usage(4, self._days_out(h, 400)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        state = h.engine._read_state()
        assert "leftHeadroom" in state, (
            "premise: _perform writes the keys unconditionally even on failover"
        )
        assert state.get("leftHeadroom") is None
        assert state.get("leftRecoveryAt") is None

        h.clock.advance(301.0)
        outcomes = []
        for _ in range(3):
            outcomes.append(h.tick_with_usage({
                "1": _usage(96, self._days_out(h, 500)),   # frozen, 4 pts
                "2": _usage(98, self._days_out(h, 400)),   # active, burnt to 2 pts
            }))
            h.clock.advance(301.0)
        assert TickOutcome.SWITCHED not in outcomes, (
            f"{[o.name for o in outcomes]} — premise broken: the failover "
            "hold should still be blocking the proactive return here"
        )

        outcome = h.tick_with_usage({
            "1": _usage(0, self._days_out(h, 500)),     # barred, but FULL quota
            "2": _usage(100, self._days_out(h, 400)),   # active, exhausted -> at-limit
        })
        assert outcome is TickOutcome.SWITCHED, (
            "the failover hold blocked an at-limit escape onto a healthy peer "
            "— that is a permanent lockout, not the bounded hold this "
            "predicate is supposed to produce"
        )
        assert h.active_number() == 1

    def test_the_release_fires_when_the_barred_account_recovered(
        self, temp_home
    ):
        """The control: same fleet, same bar, the barred account IS better.

        Without this the assertion above would pass on a bar that never
        releases at all, which is the permanent 2-account lockout this branch
        already fixed twice. Only account 1's numbers differ — it reset to full
        quota — and that must move the engine.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(96, self._days_out(h, 500)),
            "2": _usage(92, self._days_out(h, 400)),
        }) is TickOutcome.SWITCHED
        h.clock.advance(3612.0)

        outcomes = []
        for _ in range(10):
            outcomes.append(h.tick_with_usage({
                "1": _usage(0, self._days_out(h, 500)),    # reset to FULL
                "2": _usage(98, self._days_out(h, 400)),
            }))
            h.clock.advance(301.0)

        assert TickOutcome.SWITCHED in outcomes, (
            f"{[o.name for o in outcomes]} — account 1 came back to full "
            "quota and is the only peer; refusing it is the permanent "
            "2-account lockout, not anti-flap"
        )

    def test_the_ratio_release_changes_where_the_engine_lands(self, temp_home):
        """`left >= active x HORIZON_HEADROOM_RATIO` — worth 50 points, unpinned.

        Measured: replacing the whole condition with `False` left the full
        suite green. It is not equivalent. `test_the_bar_never_applies_to_an_
        escape` deliberately uses 15 against 10 so the ratio CANNOT fire, and
        every other bar test releases through the emptiness path instead, so
        nothing observed the release doing its job.

        End-to-end after a 1->2 move, active 2 on 10 pts, the barred 1 on 80,
        a third peer on 30:

            release ON   -> SWITCHED to account 1 (80 pts)
            release OFF  -> SWITCHED to account 3 (30 pts)

        Asserts the DESTINATION: the tick switches either way, so an outcome
        assertion would pass with the release gone.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage(92, self._days_out(h, 500)),
            "2": _usage(10, self._days_out(h, 400)),
            "3": _usage(70, self._days_out(h, 300)),
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(301.0)

        assert h.tick_with_usage({
            "1": _usage(20, self._days_out(h, 500)),   # barred, 80 pts
            "2": _usage(90, self._days_out(h, 400)),   # active, 10 pts
            "3": _usage(70, self._days_out(h, 300)),   # peer, 30 pts
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 1, (
            f"landed on {h.active_number()} — the account we left now holds "
            "8x the active's headroom, which is a move the outbound leg would "
            "have made on its own merits, not the flip the bar refuses"
        )

    def test_the_bar_is_recomputed_on_the_phase_two_snapshot(self, temp_home):
        """Consume-first refetches, and the bar has to be re-asked.

        The two-phase commit replaces `usage`, `headroom` and `active_headroom`
        with an escalated refetch, then re-ranks — but the bar was computed
        once, before phase 1, from the STALE snapshot. `_no_return_account`'s
        ratio release consumes exactly the two values phase 2 replaces, so the
        bar is decided on data the ranking has already thrown away:

            no_return(stale: left=20, active=30) = '1'    (barred)
            no_return(fresh: left=90, active=15) = None   (released)

        Drives a real consume-first tick and swaps the snapshot underneath it:
        phase A serves the stale numbers, the phase-2 escalation (the only
        fetch that asks for every account) serves the fresh ones. On the fresh
        numbers the account we left holds 6x the active's headroom and its
        weekly window resets soonest, so it is the pick — unless the bar is
        still answering from the stale snapshot, where it lost by well under
        the ratio and stayed barred.
        """
        h = EngineHarness(temp_home, strategy="consume-first")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)

        assert h.tick_with_usage({
            "1": _usage7(20, 20, self._days_out(h, 500)),   # active, LAST
            "2": _usage7(5, 5, self._days_out(h, 10)),      # SOONEST
            "3": _usage7(5, 5, self._days_out(h, 400)),
        }) is TickOutcome.SWITCHED
        assert h.active_number() == 2
        h.clock.advance(301.0)

        stale = {
            "1": _usage7(80, 80, self._days_out(h, 10)),    # left; 20 pts
            "2": _usage7(70, 70, self._days_out(h, 500)),   # active; 30 pts
            "3": _usage7(60, 60, self._days_out(h, 400)),   # 40 pts
        }
        fresh = {
            "1": _usage7(10, 10, self._days_out(h, 10)),    # left; 90 pts NOW
            "2": _usage7(85, 85, self._days_out(h, 500)),   # active; 15 pts
            "3": _usage7(60, 60, self._days_out(h, 400)),   # 40 pts
        }

        def _serve(fetch=frozenset(), **kw):
            # The phase-2 escalation is the only call that asks for the whole
            # fleet; everything before it is the stale baseline.
            snap = fresh if len(fetch) >= 3 else stale
            return {n: _entry_for(v, h.clock.now) for n, v in snap.items()}

        with patch.object(
            h.switcher, "usage_entries_by_account", side_effect=_serve
        ):
            assert h.engine.tick() is TickOutcome.SWITCHED
        assert h.active_number() == 1, (
            f"landed on {h.active_number()} — on the FRESH snapshot the "
            "account we left holds 6x the active's headroom and its weekly "
            "window resets soonest, so the release fires; the bar was still "
            "answering from the stale snapshot the ranking had replaced"
        )

    def test_a_materially_better_peer_still_wins(self, harness):
        """The escape must survive: 2 points left against 10 is a real move."""
        outcome = harness.tick_with_usage({
            "1": _usage(98, self._days_out(harness, 109)),   # active, 2 left
            "2": _usage(90, self._days_out(harness, 80)),    # 10 left — 5x
            "3": _usage(99, self._days_out(harness, 50)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2


class TestTheReleasePredicateOneStateShapePerTest:
    """Every state shape `_left_account_recovered` must answer for, one test
    per shape.

    failover, peer readable and dominant AND CHANGED     -> RELEASE
    failover, peer FROZEN, active burning                -> HOLD
    failover, peer still poor                            -> HOLD
    failover, peer still unreadable                      -> HOLD
    ordinary departure, weekly-bound peer that recovered -> RELEASE
    pre-upgrade record (keys absent)                     -> RELEASE
    at-limit escape                                      -> works

    Some of these are also proven end-to-end elsewhere in this file
    (`test_a_failover_departure_does_not_disarm_the_bar` is the frozen-peer
    hold through a real tick loop,
    `test_a_switch_that_recorded_no_snapshot_still_releases` the pre-upgrade
    record, `test_a_failover_hold_still_escapes_at_limit` the at-limit
    escape); this class drives `_left_account_recovered` directly so each
    shape is checkable in isolation, against the exact state it names,
    without a multi-tick walk's other gates (cooldown, ranking, hysteresis)
    able to hide a wrong answer.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def test_failover_peer_readable_dominant_and_changed_releases(
        self, harness
    ):
        """A failover snapshot, peer now readable and clearly healthy.

        h=15: past the threshold-derived floor (`100 - 90 = 10`) but under
        20 and 50 — chosen so an absolute floor of 20 or 50 (both survived
        the mutation sweep otherwise) would give the WRONG answer (False)
        here, while the threshold-derived floor correctly releases. A peer
        at 70, past
        every plausible floor, would not tell the two apart.
        """
        state = {"lastSwitchFrom": "2", "leftHeadroom": None, "leftRecoveryAt": None}
        assert harness.engine._left_account_recovered(
            state, {"2": _usage(85)}, {"2": 15.0}, 2.0, harness.settings, harness.clock()
        ) is True, (
            "a failover departure with the peer now readable at 15 points "
            "(past the threshold-derived floor of 10, under any floor of "
            "20 or 50) must release"
        )

    def test_the_failover_floor_moves_with_the_users_threshold(self, temp_home):
        """The failover floor is `settings.threshold`-derived, not a fixed 10.

        At the default threshold (90) the floor happens to be exactly 10,
        indistinguishable from a hardcoded `h >= 10.0` (that mutation
        survived for exactly this reason). The property this branch actually
        claims is that the floor is the USER'S policy, so it
        must move when `settings.threshold` does: the SAME peer, held fixed
        at 35 points, must hold under a threshold whose floor sits above 35
        and release under one whose floor sits below it.
        """
        h_low = EngineHarness(temp_home, threshold=60.0)   # floor = 100-60 = 40
        h_low.seed(1, "a@example.com")
        h_low.seed(2, "b@example.com")
        h_low.make_live("a@example.com", 1)
        state = {"lastSwitchFrom": "2", "leftHeadroom": None, "leftRecoveryAt": None}
        assert h_low.engine._left_account_recovered(
            state, {"2": _usage(65)}, {"2": 35.0}, 2.0, h_low.settings, h_low.clock()
        ) is False, (
            "threshold=60 -> floor=40; a peer at 35 points is BELOW that "
            "floor and must hold"
        )

        h_high = EngineHarness(temp_home, threshold=71.0)  # floor = 100-71 = 29
        h_high.seed(1, "a@example.com")
        h_high.seed(2, "b@example.com")
        h_high.make_live("a@example.com", 1)
        assert h_high.engine._left_account_recovered(
            state, {"2": _usage(65)}, {"2": 35.0}, 2.0, h_high.settings, h_high.clock()
        ) is True, (
            "the SAME peer at 35 points, only `settings.threshold` changed "
            "(71 -> floor 29) — a hardcoded absolute floor would answer the "
            "same both times; this must flip, proving the floor is the "
            "user's own policy, not a fixed constant"
        )

    def test_failover_peer_frozen_active_burning_holds(self, temp_home):
        """A failover snapshot, peer frozen, only the active moves.

        End-to-end walk, not a direct predicate call: this is the exact
        shape an earlier cut shipped broken, so it is worth proving through
        the real tick loop rather than only the unit. See
        `test_a_failover_departure_does_not_disarm_the_bar` for the longer
        walk this is a focused version of.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)

        outcome = None
        for _ in range(3):
            outcome = h.tick_with_usage({
                "1": None,
                "2": _usage(4, self._at(h, 400 * 3600)),
            })
            h.clock.advance(60.0)
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

        h.clock.advance(301.0)
        outcome = h.tick_with_usage({
            "1": _usage(96, self._at(h, 500 * 3600)),   # frozen, 4 pts, below floor
            # active burnt past the bare-ratio boundary
            "2": _usage(98.2, self._at(h, 400 * 3600)),
        })
        assert outcome is not TickOutcome.SWITCHED, (
            "the peer never changed and is well under the threshold-derived "
            "floor; burning the active alone must not release a failover hold"
        )

    def test_failover_peer_still_poor_holds(self, harness):
        """A failover snapshot, peer readable but genuinely poor."""
        state = {"lastSwitchFrom": "2", "leftHeadroom": None, "leftRecoveryAt": None}
        # 5.0 < 100 - 90 = 10, the threshold-derived floor: readable, but poor.
        assert harness.engine._left_account_recovered(
            state, {"2": _usage(95)}, {"2": 5.0}, 2.0, harness.settings, harness.clock()
        ) is False, (
            "a failover departure with the peer readable but under the "
            "floor must hold — readable is not the same as recovered"
        )

    def test_failover_peer_still_unreadable_holds(self, harness):
        """A failover snapshot, peer still unreadable."""
        state = {"lastSwitchFrom": "2", "leftHeadroom": None, "leftRecoveryAt": None}
        assert harness.engine._left_account_recovered(
            state, {"2": None}, {"2": None}, 2.0, harness.settings, harness.clock()
        ) is False, (
            "a failover departure with the peer still unreadable must hold; "
            "unknown is not evidence of recovery"
        )

    def test_ordinary_departure_weekly_bound_peer_that_recovered_releases(
        self, harness
    ):
        """A real (non-failover) baseline, and the peer's WEEKLY window
        actually rolled over — genuine recovery on the recovery axis, which
        the headroom axis (pinned by 7-day utilization) cannot see at all.
        """
        state = {
            "lastSwitchFrom": "2",
            "leftHeadroom": 4.0,
            "leftRecoveryAt": harness.clock.now + 3600.0,  # was back in 1h
        }
        # Same 4.0 pts as departure (headroom leg cannot fire), but the
        # binding reset is now well past the old one plus the hysteresis
        # margin — a real recovery event, not drift.
        assert harness.engine._left_account_recovered(
            state,
            {"2": _usage(96, self._at(harness, 60.0))},  # now back in 1 MINUTE
            {"2": 4.0},
            8.0,
            harness.settings,
            harness.clock(),
        ) is True, (
            "the peer's weekly-bound reset moved meaningfully nearer, which "
            "is a real recovery event the headroom leg cannot see"
        )

    def test_pre_upgrade_record_keys_absent_releases(self, harness):
        """State written before the snapshot fields existed."""
        state = {"lastSwitchFrom": "2"}  # no leftHeadroom / leftRecoveryAt key
        assert harness.engine._left_account_recovered(
            state, {"2": _usage(96)}, {"2": 4.0}, 2.0, harness.settings, harness.clock()
        ) is True, (
            "absence of the snapshot fields (a pre-upgrade record) carries "
            "no evidence either way and must release, not hold forever"
        )

    def test_at_limit_escape_still_works(self, harness):
        """At-limit skips this predicate's bar entirely by trigger scope.

        `_no_return_account` (not `_left_account_recovered`) is what gates
        at-limit/failover out; this confirms the fix did not touch that
        scoping. See `test_a_failover_hold_still_escapes_at_limit` for the
        longer end-to-end version through a real failover-then-at-limit walk.
        """
        state = {"lastSwitchFrom": "2"}
        headroom = {"1": 0.0, "2": 100.0}
        usage = {n: _usage(100.0 - h) for n, h in headroom.items()}
        for active in (0.0, None):
            for recovered in (True, False):
                assert harness.engine._no_return_account(
                    "at-limit", state, headroom, active, recovered, harness.settings,
                    usage=usage,
                ) is None, (
                    "at-limit must escape the bar regardless of "
                    "active_headroom or the recovered predicate's answer"
                )


class TestASpentFleetRanksByRoomToo:
    """When every account is nearly spent, room still decides.

    A one-point edge is a few minutes of work, and that is the point: it is
    a few minutes more than the account resetting soonest has, and the
    all-exhausted sleep already wakes at the earliest reset once nothing has
    any room. Ranking a spent fleet by reset instead landed on 99% accounts
    that hit their limit before the reset arrived.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def test_an_even_spent_fleet_stays_put(self, harness):
        """99/99/99, the active resetting last: nobody has more room, so a
        move buys nothing but a credential rewrite."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._at(harness, 109 * 3600)),  # active, LAST
            "2": _usage(99, self._at(harness, 80 * 3600)),
            "3": _usage(99, self._at(harness, 50 * 3600)),   # SOONEST
        })
        assert outcome is not TickOutcome.SWITCHED
        assert harness.active_number() == 1

    def test_real_headroom_still_beats_a_sooner_reset(self, harness):
        """A peer holding ten points wins even though a spent one resets
        sooner."""
        outcome = harness.tick_with_usage({
            "1": _usage(98, self._at(harness, 109 * 3600)),  # active, 2 left
            "2": _usage(90, self._at(harness, 80 * 3600)),   # 10 left
            "3": _usage(99, self._at(harness, 50 * 3600)),   # 1 left, soonest
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_a_spent_fleet_takes_the_most_room(self, harness):
        """Every account under SPENT_HEADROOM_PCT. The point account 3 holds
        doubles the active's runway and clears the ratio; account 2 holds no
        more than the active, however soon it resets."""
        outcome = harness.tick_with_usage({
            "1": _usage(99.5, self._at(harness, 300 * 3600)),  # active, 0.5 pt
            "2": _usage(99.5, self._at(harness, 10 * 3600)),   # 0.5 pt, SOON
            "3": _usage(99.0, self._at(harness, 500 * 3600)),  # 1.0 pt, LAST
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3, (
            f"landed on {harness.active_number()} — took the soonest reset "
            "over twice the room"
        )


class TestEscapeBeforeTheLimitLands:
    """At the brink the ordinary proactive path already leaves — verified.

    I assumed ``at-limit`` firing only at exactly 0% meant an account rode to
    100% before escaping, and set out to move the trigger a point earlier.
    Measuring it refuted that: at 99% with a peer that has real headroom, the
    engine switches on the ORDINARY proactive path, because 99% is above the
    threshold and the peer clears the hysteresis margin easily.

    What actually happened in the 18:50 observation that prompted this: the
    only peers were 99% (one point) and 100% (never a target), so there was
    nowhere better and holding was correct.

    Kept as a regression pin: moving the at-limit trigger earlier looks
    appealing and is wrong — it skips the anti-flap margin, which belongs to
    `proactive`.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def test_at_99_the_proactive_path_already_escapes(self, harness):
        """No special trigger needed: 99% is over the threshold and a healthy
        peer clears the margin."""
        outcome = harness.tick_with_usage({
            "1": _usage(99, self._at(harness, 109 * 3600)),  # active, 1 left
            "2": _usage(70, self._at(harness, 80 * 3600)),   # 30 left
            "3": _usage(100, self._at(harness, 50 * 3600)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2
        sw = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "proactive", (
            "at-limit must stay bound to headroom <= 0: it skips the anti-flap "
            "margin that proactive owns"
        )

    @pytest.mark.parametrize("case,pcts", [
        # The only-spent-peers shape: nowhere better, so staying is right.
        ("at the brink with only spent peers", (99, 100, 100)),
        # A comfortable account is untouched: the hysteresis margin applies.
        ("below the brink, ordinary rules", (50, 45, 40)),
    ])
    def test_it_holds(self, harness, case, pcts):
        """Both halves of "no early escape": the two ends of the range hold for
        different reasons and neither needs a trigger of its own."""
        active, peer2, peer3 = pcts
        outcome = harness.tick_with_usage({
            "1": _usage(active, self._at(harness, 109 * 3600)),
            "2": _usage(peer2, self._at(harness, 80 * 3600)),
            "3": _usage(peer3, self._at(harness, 50 * 3600)),
        })
        assert outcome is not TickOutcome.SWITCHED, case


class TestReviewFindings202:
    """Three defects found reviewing #202, each reproduced before fixing.

    All three shared a cause worth naming: the code was written against the
    interval I happened to run (360s) and the account shapes I happened to
    test, not against the configurable range or the trigger matrix.
    """

    def _at(self, harness, seconds: float) -> str:
        from datetime import datetime, timezone

        return (
            datetime.fromtimestamp(harness.clock.now + seconds, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )

    def test_a_short_interval_is_never_lengthened(self, harness):
        """The default is 60s and the floor is 15s, not the 360s I developed
        against. max(min(delay, due_in), URGENT) RAISES a delay already below
        URGENT, so a 15s interval slept 60s — the exact opposite of the
        'only ever shortens' invariant this function claims."""
        num = harness.engine.switcher.current_account_number()
        real = harness.engine.switcher.usage_entries_by_account

        def patched(fetch=frozenset(), **kw):
            entries = dict(real(fetch=fetch, **kw))
            entries[num] = replace(entries[num], next_poll_at=harness.clock() + 5.0)
            return entries

        harness.engine.switcher.usage_entries_by_account = patched
        harness.engine.settings = replace(
            harness.engine.settings, interval_seconds=15.0
        )
        delay = harness.engine._next_delay(TickOutcome.NO_ACTION)
        assert delay <= 15.0 * 1.1, f"a 15s interval slept {delay:.1f}s"

    def test_recovery_reads_the_binding_windows_reset(self, harness):
        """Filtering unusable resets BEFORE taking the max let a lower window
        answer for the account: 7d at 95% with no reset and 5h at 40% resetting
        in an hour reported 'back in an hour', which is not what binds."""
        from claude_swap.autoswitch import _binding_recovery_ts

        now = harness.clock()
        usage = {
            "five_hour": {"pct": 40.0, "resets_at": self._at(harness, 3600)},
            "seven_day": {"pct": 95.0},  # binding, and no reset we can use
        }
        assert _binding_recovery_ts(usage, (), now) == float("inf")

    def test_at_limit_still_ranks_by_headroom_when_all_are_above(self, harness):
        """The gate was scoped to proactive/consume-first; the KEY was not, so
        at-limit silently re-ranked by soonest-recovery. My earlier at-limit
        test missed it because its healthy candidate made all_above False —
        this one keeps every account above the line, which is the combination
        that reaches the key."""
        outcome = harness.tick_with_usage({
            "1": _usage(100, self._at(harness, 60)),    # active, at its limit
            "2": _usage(91, self._at(harness, 86400)),  # most headroom, far reset
            "3": _usage(97, self._at(harness, 120)),    # soonest back, less room
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2, (
            "at-limit must take the most headroom, not the soonest recovery"
        )
        sw = next(e for e in harness.events if isinstance(e, SwitchEvent))
        assert sw.trigger == "at-limit"

class TestLiveLock:
    """Only one LIVE engine per machine.

    The hazard this closes: `_perform`'s state lock serializes the *write*,
    but the at-limit and failover triggers skip the cooldown check entirely
    (see `_perform`: only proactive/consume-first consult `_in_cooldown`), so
    two LIVE engines both decide to switch and the second undoes the first's
    choice. Measured in the field with two TUIs on one machine.
    """

    def test_second_live_engine_demotes_to_dry_run(self, harness):
        second = harness._make_engine()
        assert second.dry_run is True
        assert second.demoted_from_live is True
        # The winner is untouched.
        assert harness.engine.dry_run is False

    def test_a_demoted_engine_does_not_switch(self, harness):
        second = harness._make_engine()
        events: list = []
        second.on_event = events.append
        with patch.object(
            harness.switcher,
            "usage_entries_by_account",
            return_value={
                num: _entry_for(value, harness.clock.now)
                for num, value in {"1": _usage(95), "2": _usage(5)}.items()
            },
        ):
            outcome = second.tick()
        # NO_ACTION, not SWITCHED. `cli.py` documents 0 as "switched to
        # another account" and this process switched nothing — the engine
        # holding the LIVE lock is the one that will. Reporting 0 to a cron
        # wrapper is a lie about the active account. The event still carries
        # dry_run so the decision itself stays visible.
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1        # changed nothing
        assert any(e.dry_run for e in events if isinstance(e, SwitchEvent))

    def test_tick_keeps_its_never_raises_promise_when_the_lock_dir_is_unwritable(
        self, harness
    ):
        """`_retry_live_promotion` runs BEFORE tick()'s try, on purpose.

        The preamble's ordering is load-bearing and documented, so the guard
        belongs at the raising call rather than in a restructured tick. What
        must hold either way is the docstring: tick() returns an outcome.
        `cli.py` does `sys.exit(engine.tick().value)` with a documented
        0/1/2/3 contract, and an escaping OSError replaces that with a
        traceback and interpreter exit 1.
        """
        from claude_swap import autoswitch as autoswitch_mod

        engine = harness._make_engine()          # demoted: the fixture holds LIVE
        assert engine.demoted_from_live is True, (
            "premise: only a demoted engine retries the promotion"
        )

        def unwritable(self, *a, **kw):
            raise OSError(30, "Read-only file system")

        with patch.object(autoswitch_mod.FileLock, "acquire", unwritable):
            outcome = engine.tick()

        assert isinstance(outcome, TickOutcome)

    def test_constructing_a_live_engine_on_an_unwritable_dir_does_not_raise(
        self, harness
    ):
        """The same call, one frame earlier, with no guard on it.

        `_retry_live_promotion` catches `OSError` from `acquire()` because the
        acquire CREATES the lock's directory and file, so an unwritable
        `backup_dir` raises. `__init__` makes the identical call and did not,
        and it is on the ordinary CLI path: `cswap auto` builds the engine
        before `_auto_command`'s `except ClaudeSwitchError/KeyboardInterrupt`
        can mean anything, so a read-only backup dir replaced the documented
        0/1/2/3 exit with a traceback.

        Demoting is the answer the loser already gets. A machine that cannot
        take the lock cannot be the LIVE engine, whoever holds it and for
        whatever reason.
        """
        from claude_swap import autoswitch as autoswitch_mod

        def unwritable(self, *a, **kw):
            raise OSError(30, "Read-only file system")

        with patch.object(autoswitch_mod.FileLock, "acquire", unwritable):
            engine = harness._make_engine(dry_run=False)

        assert engine.dry_run is True, "it must not act without the lock"
        assert engine.demoted_from_live is True, (
            "the demotion is what the TUI renders, so it has to be set"
        )

    def test_a_lock_that_cannot_be_CREATED_is_not_reported_as_contention(
        self, harness
    ):
        """Demoting silently is worse than the raise it replaced.

        Swallowing `OSError` from `acquire()`, so a read-only
        backup dir cannot replace `cswap auto`'s documented 0/1/2/3 exit
        with a traceback, must not take the CONTENTION branch: there a
        writable dir with an unwritable `.auto-live.lock` — a root run, a
        tight umask — would say another engine holds the lock. There is no
        other engine, nothing is logged, `_retry_live_promotion` re-raises the
        same errno every tick so it never recovers, and every tick decides to
        switch and does not. A plain raise would at least be loud.

        The demotion is still right; the SENTENCE has to be about what
        happened.
        """
        from claude_swap import autoswitch as autoswitch_mod

        def unwritable(self, *a, **kw):
            raise OSError(13, "Permission denied")

        events: list = []
        with patch.object(autoswitch_mod.FileLock, "acquire", unwritable):
            engine = harness._make_engine(dry_run=False)
            engine.on_event = events.append
            with patch.object(
                harness.switcher, "usage_entries_by_account",
                return_value={
                    num: _entry_for(value, harness.clock.now)
                    for num, value in {"1": _usage(95), "2": _usage(5)}.items()
                },
            ):
                engine.tick()

        assert engine.demoted_from_live is True, "premise: it did not demote"
        said = [e.message for e in events
                if isinstance(e, ConfigWarningEvent)]
        assert said, "the demotion was silent — nothing said why it stopped"
        assert not any("already running" in m for m in said), (
            f"a lock that could not be created was reported as contention: {said}"
        )
        assert any("Permission denied" in m or "denied" in m.lower()
                   for m in said), (
            f"the cause the operator has to fix is not in the message: {said}"
        )

    def test_a_user_requested_dry_run_still_reports_switched(self, harness):
        """The other arm, which the demoted assertion must not take with it.

        `--dry-run` is a question: "what would you do?". SWITCHED answers it,
        and that is the contract this engine had before demotion started
        borrowing the same flag.
        """
        engine = harness.engine
        engine.dry_run = True
        assert engine.demoted_from_live is False, (
            "premise: this engine is dry-run BY REQUEST, not by demotion"
        )
        events: list = []
        engine.on_event = events.append
        with patch.object(
            harness.switcher,
            "usage_entries_by_account",
            return_value={
                num: _entry_for(value, harness.clock.now)
                for num, value in {"1": _usage(95), "2": _usage(5)}.items()
            },
        ):
            outcome = engine.tick()
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 1
        assert any(e.dry_run for e in events if isinstance(e, SwitchEvent))

    def test_stop_is_idempotent_and_reentrant(self, harness):
        """`cli.py` installs `stop()` as the SIGTERM handler on the MAIN thread.

        Python delivers signals on the main thread, interrupting whatever
        frame is running — including `_perform`, which owns the in-flight
        flag. So `stop()` can run ON TOP of the frame that would clear it,
        and a second SIGTERM (an impatient operator, systemd's retry) runs a
        second handler nested on the same thread.

        Without the guard both frames reach
        `self._live_lock.release()` and the inner one raises

            AttributeError: 'NoneType' object has no attribute 'release'

        which propagated into `_perform` INSIDE `with self._state_lock():`,
        past `atomic_write_json` — the account switched but `lastSwitchAt` was
        never written, so the next engine saw no cooldown. Eight concurrent
        `stop()` calls produced `ValueError: I/O operation on closed file`
        from `FileLock.release()` double-closing.
        """
        import threading

        engine = harness.engine
        errors: list = []

        def call_stop():
            try:
                engine.stop()
            except Exception as e:  # noqa: BLE001 - the point of the test
                errors.append(f"{type(e).__name__}: {e}")

        # NESTED, the signal shape: stop() runs on top of a stop() that is
        # inside its own wait. A plain barrier cannot model this — the second
        # frame must start while the first is blocked, on the SAME thread.
        engine._tick_in_flight.clear()
        depth = {"max": 0, "cur": 0}
        real_wait = engine._tick_in_flight.wait

        def reentrant_wait(timeout=None):
            depth["cur"] += 1
            depth["max"] = max(depth["max"], depth["cur"])
            try:
                if depth["cur"] == 1:
                    # The second SIGTERM, delivered on the same thread while
                    # the first handler is inside its wait. It must not touch
                    # the lock the outer frame is about to release.
                    call_stop()
                return True
            finally:
                depth["cur"] -= 1

        engine._tick_in_flight.wait = reentrant_wait
        try:
            call_stop()
        finally:
            engine._tick_in_flight.wait = real_wait
            engine._tick_in_flight.set()

        assert depth["max"] >= 1, "premise: the wait was reached"
        assert errors == [], f"a nested stop() raised {errors}"

        threads = [threading.Thread(target=call_stop) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)

        assert errors == [], f"concurrent stop() raised {errors}"
        engine.stop()          # and again, serially
        assert engine._live_lock is None

    def test_the_switch_flag_is_armed_before_the_stop_gate(self, harness):
        """The deferral had a two-statement hole at its own entrance.

        `_perform` tested `_stop` and THEN armed `_switch_in_flight`. A signal
        handler runs inside the frame it interrupts, so a SIGTERM between them
        found `own_tick=True, _switch_in_flight=False`, and `stop()` took the
        immediate-release path: measured, the switch ran to completion with
        LIVE already released and claimable by a successor.

        Asserts the ORDER directly. Driving a signal into that window needs
        `_stop.is_set` stubbed, and `stop()` calls it too — measured, the stub
        changes `stop()`'s own behaviour, so the test then reports a release
        on the FIXED code as well. A test whose instrument perturbs the thing
        it measures answers a different question; the order is the property,
        and it is observable without touching the runtime.
        """
        import inspect

        src = inspect.getsource(harness.engine._perform)
        arm = src.index("self._switch_in_flight = True")
        # THE GATE THAT GUARDS THE SWITCH, not any gate after the arm. Asking
        # "is there a gate below the arm" is `arm < max(gates)`, which a new
        # checkpoint anywhere below `switch_to` satisfies while the SIGTERM
        # window this exists for is fully reopened. The subject is the last
        # gate BEFORE the switch; the byte window this replaced picked its
        # gate by distance and raised `ValueError` once the anchor moved.
        gate = src.rfind("if self._stop.is_set():", 0, src.index("self.switcher.switch_to("))
        assert gate != -1, "premise: no `_stop` gate precedes the switch call"
        assert arm < gate, (
            "`_switch_in_flight` is armed after the `_stop` gate that guards "
            "the switch; a signal between them takes stop()'s "
            "immediate-release path"
        )

    def test_a_stopped_engine_does_not_fetch_usage(self, harness):
        """`stop()` returns while a worker is parked in an emit — by design.

        The exemption keeps the TUI from deadlocking, but the worker then
        WAKES and keeps going. Between `_tick_inner`'s entry gate and the
        freshen loop sits the usage collection, which POSTs one-time refresh
        grants. Without the gate: `usage fetches AFTER LIVE was
        released: [['2']]`, a stopped engine consuming grants for a
        successor that already owns the lock.

        Asserts on the FETCH, not on the outcome: a tick that returns
        NO_ACTION after fetching has already spent the grant.
        """
        engine = harness.engine
        fetched: list = []

        # Stopped DURING the tick, not before it. `_tick_inner`'s entry gate
        # already covers an engine stopped beforehand — measured, driving it
        # that way never reaches the collection at all, so the test passed
        # with the checkpoint removed. The real shape is a `stop()` landing
        # after the tick began, which is every TUI toggle and every SIGTERM.
        # Stopped on the FIRST no-network read, which is `_collect_scheduled
        # _usage`'s own `fetch=set()` probe — the last point before the three
        # network fetches. That is where a `stop()` released by the emit
        # exemption actually lands relative to them; hooking a later emit put
        # the stop AFTER the collection and the test passed with every guard
        # removed.
        calls = {"n": 0}
        real_entries = harness.switcher.usage_entries_by_account

        def record(*a, **kw):
            calls["n"] += 1
            if kw.get("fetch") or (a and a[0]):
                import traceback
                fr = [f for f in traceback.extract_stack()
                      if f.filename.endswith("/claude_swap/autoswitch.py")]
                fetched.append(fr[-1].lineno if fr else None)
            if calls["n"] == 1:
                engine._stop.set()      # the stop lands here
            return real_entries(*a, **kw)

        with patch.object(harness.switcher, "usage_entries_by_account", record):
            engine.tick()

        assert fetched == [], (
            f"a stopped engine ran {len(fetched)} usage fetch(es); the grants "
            "belong to whoever holds LIVE now"
        )

    def test_a_stop_during_the_promotion_does_not_strand_the_lock(
        self, harness
    ):
        """`acquire()` and the assignment are two statements.

        `stop()` between them reads `_live_lock is None`, returns, and the
        promotion then hands a real cross-process flock to an engine that will
        never tick again. Nothing reclaims it — `_release_live` runs only from
        `_perform`'s finally — so no engine on the machine can go LIVE until
        the process exits. Measured without the re-check:
        `stopped=True holds_lock=True successor_demoted=True`.

        Asserts a SUCCESSOR can take LIVE, not that `_live_lock` is None: the
        attribute is bookkeeping, the flock is the resource.
        """
        from claude_swap.locking import FileLock

        demoted = harness._make_engine(dry_run=False)
        assert demoted.demoted_from_live, "premise: the harness holds LIVE"
        harness.engine.stop()                       # the holder exits

        real_acquire = FileLock.acquire

        def acquire_then_stop(self, *a, **kw):
            ok = real_acquire(self, *a, **kw)
            if ok:
                demoted.stop()                      # lands in the window
            return ok

        FileLock.acquire = acquire_then_stop
        try:
            demoted._retry_live_promotion()
        finally:
            FileLock.acquire = real_acquire

        successor = harness._make_engine(dry_run=False)
        try:
            assert not successor.demoted_from_live, (
                "a stopped engine still holds the LIVE flock; nothing on this "
                "machine can go LIVE until the process exits"
            )
        finally:
            successor.stop()

    def test_a_signal_stop_during_the_publish_leaves_no_live_engine(
        self, harness
    ):
        """A signal handler runs on the tick's own thread, so the re-entrant
        `_stop_lock` does not hold its `stop()` off the promotion."""
        demoted = harness._make_engine(dry_run=False)
        assert demoted.demoted_from_live, "premise: the harness holds LIVE"
        harness.engine.stop()
        said: list = []
        demoted.on_event = said.append

        class _SignalAtTheFlip(AutoSwitchEngine):
            def __setattr__(self, name, value):
                if name == "dry_run" and value is False:
                    self.stop()
                super().__setattr__(name, value)

        demoted.__class__ = _SignalAtTheFlip
        demoted._retry_live_promotion()

        assert demoted.dry_run, "a stopped engine reads LIVE"
        assert not said, [e.message for e in said]
        successor = harness._make_engine(dry_run=False)
        try:
            assert not successor.demoted_from_live
        finally:
            successor.stop()

    def test_a_lock_error_that_changes_is_said_once_more(self, harness):
        """A cause that CHANGES has to be announced again.

        The first attempt loses on contention, so the operator is told another
        LIVE engine is running. The holder then exits while `backup_dir` goes
        read-only, and every attempt after that raises EROFS -- without the
        re-arm the operator hunts a process that no longer exists for the life
        of the run. Deleting the four lines that record it left the whole
        suite green.
        """
        import errno as _errno

        from claude_swap.locking import FileLock

        demoted = harness._make_engine(dry_run=False)
        try:
            assert demoted.demoted_from_live, "premise: the harness holds LIVE"
            real_acquire = FileLock.acquire
            box = [OSError(_errno.EACCES, "first")]

            def raising(self, *a, **kw):
                raise box[0]

            FileLock.acquire = raising
            try:
                demoted._demotion_announced = True
                demoted._retry_live_promotion()
                assert demoted._demotion_announced is False, (
                    "the first error was not recorded, so nothing re-announces"
                )

                demoted._demotion_announced = True
                demoted._retry_live_promotion()          # the SAME cause
                assert demoted._demotion_announced is True, (
                    "an unchanged cause was re-announced, so the operator gets "
                    "the same sentence every tick"
                )

                box[0] = OSError(_errno.EROFS, "second")  # the cause CHANGES
                demoted._retry_live_promotion()
                assert demoted._demotion_announced is False, (
                    "a changed cause was not re-armed, so whatever stopped the "
                    "FIRST attempt is reported for the life of the run"
                )
            finally:
                FileLock.acquire = real_acquire
        finally:
            demoted.stop()

    @pytest.mark.usefixtures("no_usage_fetch")
    def test_a_promotion_before_any_announcement_stays_silent(self, harness):
        """An errno recorded while nothing has been announced yet.

        That is the only state that discriminates the clearing: the cause is
        armed, the promotion then succeeds, and without the flag the
        reordered announce emits a stale cause AFTER "now LIVE".
        """
        import errno as _errno

        from claude_swap.locking import FileLock

        demoted = harness._make_engine(dry_run=False)
        try:
            assert demoted.demoted_from_live, "premise: the harness holds LIVE"
            real_acquire = FileLock.acquire

            def refuse(self, *a, **kw):
                raise OSError(_errno.EROFS, "read-only file system")

            FileLock.acquire = refuse
            try:
                demoted._retry_live_promotion()      # records, announces NOTHING
            finally:
                FileLock.acquire = real_acquire
            assert demoted._live_lock_error is not None, (
                "premise: the errno was never recorded"
            )
            assert demoted._demotion_announced is False, (
                "premise: something announced already, so this cannot "
                "discriminate the clearing"
            )

            harness.engine.stop()                    # the holder exits
            before = len(harness.events)
            demoted.tick()                           # this one promotes

            said = [getattr(e, "message", "") for e in harness.events[before:]]
            assert any("now LIVE" in m for m in said), (
                f"premise: the engine never promoted: {said}"
            )
                # COUNTED, NOT MATCHED. Keying on prose ties this to two
            # sentences forever, and a rewording of either one disarms it
            # silently. A promoting tick owes exactly one event, the
            # promotion's own.
            warned = [e for e in harness.events[before:]
                      if isinstance(e, ConfigWarningEvent)]
            assert len(warned) == 1, (
                "the promotion did not clear the cause it resolved, so a "
                "stale fault is announced after the engine went LIVE: "
                f"{[e.message for e in warned]}"
            )
        finally:
            demoted.stop()

    def test_contention_clears_an_errno_it_no_longer_explains(self, harness):
        """A cause that goes ERRNO -> CONTENTION must stop being reported.

        The errno arm re-arms when the cause changes; the contention arm was a
        bare `return`, so a run that started on an unwritable `backup_dir` and
        later lost only to another engine kept naming the filesystem fault for
        the life of the run -- the same harm the errno arm exists to prevent,
        in the direction it did not cover.
        """
        import errno as _errno

        from claude_swap.locking import FileLock

        demoted = harness._make_engine(dry_run=False)
        try:
            assert demoted.demoted_from_live, "premise: the harness holds LIVE"
            real_acquire = FileLock.acquire
            mode = {"raise": True}

            def flaky(self, *a, **kw):
                if mode["raise"]:
                    raise OSError(_errno.EROFS, "read-only file system")
                return False        # plain contention: somebody holds it

            FileLock.acquire = flaky
            try:
                demoted._retry_live_promotion()
                assert demoted._live_lock_error is not None, (
                    "premise: the errno was never recorded"
                )
                demoted._demotion_announced = True

                mode["raise"] = False          # the mount is fixed; a peer wins
                demoted._retry_live_promotion()
                assert demoted._live_lock_error is None, (
                    "contention left a filesystem errno recorded, so the "
                    "operator keeps being told to fix a mount that is fine"
                )
                assert demoted._demotion_announced is False, (
                    "the cause changed and nothing re-armed the announcement"
                )
            finally:
                FileLock.acquire = real_acquire
        finally:
            demoted.stop()

    def test_a_lock_that_cannot_be_taken_demotes_at_construction(self, harness):
        """`acquire` raises `LockError` (not OSError) when flock fails for a
        reason other than another holder; the constructor must demote and name
        the cause instead of raising."""
        import errno as _errno

        from claude_swap.exceptions import LockError
        from claude_swap.locking import FileLock

        real_acquire = FileLock.acquire

        def broken(self, *a, **kw):
            raise LockError(f"Could not lock {self.lock_path}: {_errno.ENOLCK}")

        FileLock.acquire = broken
        try:
            engine = harness._make_engine(dry_run=False)
        finally:
            FileLock.acquire = real_acquire
        try:
            assert engine.demoted_from_live and engine.dry_run
            assert isinstance(engine._live_lock_error, LockError)
            engine._announce_demotion()
            said = [getattr(e, "message", "") for e in harness.events]
            assert any("could not be taken" in m for m in said), said
            assert not any("another LIVE" in m for m in said), said
        finally:
            engine.stop()

    def test_a_retry_whose_lock_cannot_be_taken_never_raises(self, harness):
        import errno as _errno

        from claude_swap.exceptions import LockError
        from claude_swap.locking import FileLock

        demoted = harness._make_engine(dry_run=False)
        try:
            assert demoted.demoted_from_live, "premise: the harness holds LIVE"
            real_acquire = FileLock.acquire

            def broken(self, *a, **kw):
                raise LockError(f"Could not lock: {_errno.ENOLCK}")

            FileLock.acquire = broken
            try:
                demoted._retry_live_promotion()
            finally:
                FileLock.acquire = real_acquire
            assert isinstance(demoted._live_lock_error, LockError)
            assert demoted.demoted_from_live
        finally:
            demoted.stop()

    def test_a_stop_one_statement_later_does_not_strand_the_lock(
        self, harness
    ):
        """The sibling test fires `stop()` from inside `FileLock.acquire`.

        That lands BEFORE the re-check, which is exactly the case the
        re-check catches. One statement later, after the re-check passed and
        before `_live_lock = lock`, a stop reproduces the same symptom verbatim:
        `stop()` reads `_live_lock is None`, takes its idempotent early
        return, and the assignment then hands a live cross-process flock to an
        engine that will never tick again. Nothing reclaims it, so no engine
        on the machine can go LIVE until the process exits.

        Same window, second symptom: `dry_run = False` is published with no
        stop re-check after it either, and `autoview._update_badge` renders
        " LIVE " from exactly `not engine.dry_run` — so a dead engine reads
        LIVE. `test_a_stopped_engine_is_not_badged_live` covers the plain
        `stop()` path; this is the other way in.

        A check-then-act pair cannot be closed by adding a third check, so
        this drives the stop through `_stop_lock` — the one lock `stop()`
        itself takes. Serializing against that lock is what "indivisible with
        respect to `stop()`" means here; a fix that publishes outside it
        leaves the window open no matter how many checks precede it.
        """
        demoted = harness._make_engine(dry_run=False)
        assert demoted.demoted_from_live, "premise: the harness holds LIVE"
        harness.engine.stop()                       # the holder exits

        real_lock = demoted._stop_lock
        fired: list[bool] = []

        class _StopInsideTheWindow:
            """`stop()` lands after the re-check, before the publish."""

            def __enter__(self):
                real_lock.__enter__()
                # Once: the `stop()` below re-enters this same RLock.
                if not fired:
                    fired.append(True)
                    demoted.stop()
                return self

            def __exit__(self, *exc):
                return real_lock.__exit__(*exc)

        demoted._stop_lock = _StopInsideTheWindow()
        try:
            demoted._retry_live_promotion()
        finally:
            demoted._stop_lock = real_lock

        assert fired, (
            "premise: the acquire->publish transition must run under "
            "`_stop_lock`, the lock `stop()` also takes — outside it the "
            "window stays open and no number of re-checks closes it"
        )
        assert demoted.dry_run, (
            "a stopped engine reports dry_run=False after the promotion, so "
            "the badge reads LIVE for an engine that will never tick"
        )
        successor = harness._make_engine(dry_run=False)
        try:
            assert not successor.demoted_from_live, (
                "a stopped engine still holds the LIVE flock; nothing on this "
                "machine can go LIVE until the process exits"
            )
        finally:
            successor.stop()

    @pytest.mark.usefixtures("no_usage_fetch")
    def test_a_raising_consumer_does_not_escape_the_tick(self, harness):
        """`tick()` documents "Never raises" and its try covers only
        `_tick_inner`.

        So an emit from `_announce_demotion` / `_retry_live_promotion` (before
        the try) or from the except handlers (outside it) escaped. Measured
        through the real CLI: `cswap auto --once --json | head -1` closed the
        pipe and the documented 0/1/2/3 exit contract became a BrokenPipeError
        traceback, losing the tick's outcome.

        Drives BOTH shapes — the ordinary path and a pending demotion
        announcement — because fixing only the pre-try emits leaves the
        handlers open.
        """
        engine = harness.engine
        engine.on_event = lambda ev: (_ for _ in ()).throw(
            BrokenPipeError("consumer went away")
        )
        engine.tick()                     # must not raise

        second = harness._make_engine(dry_run=False)
        second.demoted_from_live = True
        second._demotion_announced = False
        second.on_event = lambda ev: (_ for _ in ()).throw(
            BrokenPipeError("consumer went away")
        )
        try:
            second.tick()                 # the pre-try emit path
        finally:
            second.stop()

    def test_a_stopped_engine_is_not_badged_live(self, harness):
        """`autoview` renders the badge from `not engine.dry_run`.

        Leaving it False after the release made a dead engine read " LIVE ".
        Masked in the normal flow because `_restart_engine` replaces `_engine`
        at once — but `_start_engine` can raise after this `stop()`, and the
        screen then points at the stopped one.
        """
        engine = harness.engine
        assert not engine.dry_run, "premise: this engine is LIVE"
        engine.stop()
        assert engine.dry_run, (
            "a stopped engine still reports dry_run=False, so the badge reads "
            "LIVE for an engine that will never tick"
        )

    def test_a_stop_mid_collection_is_not_an_unhealthy_tick(self, harness):
        """The stop-returns were indistinguishable from a failed fetch.

        Both guards returned an empty triple, so `headroom.get(current)` came
        back None and the tick charged `_unhealthy_ticks` — measured 0 -> 1 —
        while emitting nothing, so a `--once` run answered NO_ACTION with no
        reason line. Every other `_stop` checkpoint emits `engine-stopped`.
        """
        engine = harness.engine
        before = engine._unhealthy_ticks
        # Stopped on the collector's no-network probe — the last point before
        # its two network fetches, which is where the guards live. Stopping
        # earlier hits `_tick_inner`'s entry gate instead, and that one has
        # always emitted; the test would then pass without reaching the
        # guards at all.
        calls = {"n": 0}
        real = harness.switcher.usage_entries_by_account

        def stop_at_the_probe(*a, **kw):
            calls["n"] += 1
            out = real(*a, **kw)
            if calls["n"] == 1:
                engine._stop.set()
            return out

        harness.events.clear()
        with patch.object(
            harness.switcher, "usage_entries_by_account", stop_at_the_probe
        ):
            engine.tick()

        assert engine._unhealthy_ticks == before, (
            f"unhealthy_ticks {before} -> {engine._unhealthy_ticks}: a stop is "
            "not a fetch failure"
        )
        assert any(
            getattr(e, "reason", None) == "engine-stopped"
            for e in harness.events
        ), (
            f"events {[getattr(e, 'reason', type(e).__name__) for e in harness.events]}"
            " — the tick abandoned itself silently"
        )

    def test_a_demoted_engine_takes_live_once_the_holder_releases_it(
        self, harness
    ):
        """The demotion is decided in `__init__` and never revisited.

        A second TUI demotes to dry-run because the first holds the LIVE lock.
        That is right at the time. But when the first exits, the lock is free
        and nothing re-checks: `demoted_from_live` stays True, `_live_lock`
        stays None, and the dashboard reads DRY-RUN forever with no indication
        it will never change. The user's intent was LIVE — the demotion was a
        contention answer, not a preference.

        Asserts on the ENGINE's own state after a tick, not on the badge: the
        badge renders `dry_run` correctly either way, which is what made this
        invisible.
        """
        from claude_swap.locking import FileLock

        # The harness engine already holds LIVE — it IS the first TUI.
        assert harness.engine._live_lock is not None, "premise: harness is LIVE"

        second = harness._make_engine(dry_run=False)
        assert second.demoted_from_live and second.dry_run, (
            "premise: the second engine demoted"
        )

        harness.engine.stop()    # the first TUI exits, releasing LIVE

        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value={}
        ):
            second.tick()

        assert not second.dry_run, (
            "the holder is gone and LIVE is free, but the engine is still in "
            "dry-run — nothing re-checks, so it can never come back"
        )
        second.stop()

    def test_a_stopped_demoted_engine_makes_no_flock_attempt(self, harness):
        """`:841` (`if not self.demoted_from_live or self._stop.is_set():
        return`) is not redundant with `:870`'s post-acquire re-check.

        `:870` catches a `stop()` landing DURING the promotion and releases
        the lock afterwards — the outcome converges either way. But without
        `:841`, a stopped engine still ISSUES the flock acquire, and
        `timeout=0` means that attempt can WIN: measured, a stopped engine
        took the machine's LIVE lock (0 flock attempts -> 1, and the
        attempt succeeded). A concurrent successor's own `timeout=0`
        acquire then loses to a lock held by an engine that will never
        tick again.

        Pins the PRE-check: a stopped, demoted engine must issue ZERO
        acquire calls, not merely end up dry-run (which :870 alone would
        also produce, so an outcome-only assertion cannot tell the two
        gates apart, which is how this gate would survive mutation).
        """
        from claude_swap.locking import FileLock

        demoted = harness._make_engine(dry_run=False)
        assert demoted.demoted_from_live, "premise: the harness holds LIVE"
        demoted.stop()  # stopped BEFORE any retry -- the steady-state shape

        attempts: list[bool] = []
        real_acquire = FileLock.acquire

        def counting_acquire(self, *a, **kw):
            attempts.append(True)
            return real_acquire(self, *a, **kw)

        FileLock.acquire = counting_acquire
        try:
            demoted._retry_live_promotion()
        finally:
            FileLock.acquire = real_acquire

        assert attempts == [], (
            f"flock acquire attempts = {len(attempts)} — a stopped engine "
            "must never even TRY the machine's LIVE lock, not merely fail "
            "to keep it"
        )

    def test_a_sigterm_inside_the_switch_does_not_free_live_mid_switch(
        self, harness
    ):
        """`own_tick` skips the wait — it must not also skip the protection.

        A signal handler runs on the main thread inside the frame it
        interrupts, so a SIGTERM delivered while `_perform` is inside
        `switch_to` has `own_tick` True. Waiting there would deadlock, which is
        why the check exists. But returning immediately releases LIVE in the
        middle of a credential rewrite, and a successor — systemd
        `stop`/`start`, or a relaunched `cswap auto` — claims it and acts. That
        is the exact race the lock exists to prevent, reached through the
        handover instead of two TUIs.

        The shipped `own_tick` test only asserts `stop()` was FAST, which this
        satisfies while losing the lock.

        Asserts on the LOCK during the switch, not on `stop()`'s duration: a
        release deferred to the end of the tick is both fast and safe, and only
        a lock check can tell the two apart.
        """
        engine = harness.engine
        held_during_switch: list[bool] = []
        released: list[bool] = []

        class _Lock:
            def release(self):
                released.append(True)

        engine._live_lock = _Lock()

        real_switch = harness.switcher.switch_to

        def switch_then_sigterm(number, **kw):
            engine.stop()          # the handler, on this very thread
            held_during_switch.append(engine._live_lock is not None)
            return real_switch(number, **kw)

        with patch.object(
            harness.switcher, "switch_to", switch_then_sigterm
        ), patch.object(
            harness.switcher, "usage_entries_by_account",
            return_value={
                num: _entry_for(value, harness.clock.now)
                for num, value in {"1": _usage(95), "2": _usage(5)}.items()
            },
        ):
            engine.tick()

        assert held_during_switch == [True], (
            "LIVE was released while switch_to was still running; a successor "
            "can claim it and switch again inside one window"
        )
        assert released == [True], (
            "the deferred release never ran — the lock outlives the engine"
        )

    def test_the_release_warning_survives_a_consumer_that_cannot_take_it(
        self, harness, caplog
    ):
        """The one message that matters is the one that could not be delivered.

        When the ceiling expires, `stop()` releases LIVE anyway and warns that
        two engines may act once. It sent that through `_emit` — which in the
        TUI is `call_from_thread`, refused by Textual from the app's own
        thread, and `autoview._emit_from_thread` swallows the RuntimeError. So
        on the one surface where the timeout actually fires, the warning went
        nowhere.

        Stands the refusal in for Textual's: any consumer that raises. The
        logger has no thread affinity, which is the whole point — a warning
        routed through the UI thread cannot describe a UI thread that is stuck.
        """
        import logging

        engine = harness.engine
        engine.on_event = lambda e: (_ for _ in ()).throw(
            RuntimeError("must run in a different thread")
        )
        released: list[bool] = []

        class _Lock:
            def release(self):
                released.append(True)

        engine._live_lock = _Lock()
        engine._tick_thread_id = -1          # someone else's tick, not ours
        engine._tick_in_flight.clear()

        from claude_swap import autoswitch as autoswitch_mod

        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            with patch.object(autoswitch_mod, "_STOP_SWITCH_WAIT_S", 0.05):
                engine.stop()

        assert released == [True], "premise: the lock was released anyway"

        assert any(
            "two engines may act once" in r.getMessage() for r in caplog.records
        ), (
            f"log records {[r.getMessage() for r in caplog.records]} — the "
            "release warning was swallowed with the consumer's exception, so "
            "an operator has two engines and no explanation"
        )

    def test_the_release_warning_reaches_a_consumer_too(
        self, harness
    ):
        """The sibling test asserts on `caplog` only, so it passed while the
        `_emit` beside the log line was dead code on EVERY surface.

        `_stop.set()` is the FIRST statement of `stop()`, so an `_emit` that
        drops events lacking `.reason == "engine-stopped"` drops `ErrorEvent`, which has
        no `.reason` at all. `cswap auto --json` then gets no `error` record for
        the one condition where two engines can act at once, which is the
        single most important thing this engine can tell an operator.

        The log line matters for the TUI (Textual refuses `call_from_thread`
        from the app's own thread); the event matters for every consumer that
        is not the TUI. Both, not either.
        """
        import logging

        from claude_swap import autoswitch as autoswitch_mod

        engine = harness.engine
        released: list[bool] = []

        class _Lock:
            def release(self):
                released.append(True)

        engine._live_lock = _Lock()
        engine._tick_thread_id = -1          # someone else's tick, not ours
        engine._tick_in_flight.clear()
        harness.events.clear()

        with patch.object(autoswitch_mod, "_STOP_SWITCH_WAIT_S", 0.05):
            engine.stop()

        assert released == [True], "premise: the ceiling expired"
        assert any(
            isinstance(e, ErrorEvent) and "two engines may act once" in e.message
            for e in harness.events
        ), (
            f"events {[type(e).__name__ for e in harness.events]} — a JSONL "
            "consumer gets no `error` record for the one condition where two "
            "engines can act at once"
        )

    def test_the_release_warning_does_not_touch_the_workers_emit_flag(
        self, harness
    ):
        """`_emit_in_flight` belongs to the WORKER, and it has no refcount.

        Routing `stop()`'s own ceiling warning through `_emit` set the flag
        on this thread and cleared it in `finally` — so a worker that entered
        `on_event` in the meantime came back to a cleared flag, and the next
        `stop()` waited the whole ceiling instead of taking the exemption
        that exists to stop the TUI deadlocking.
        """
        from claude_swap import autoswitch as autoswitch_mod

        engine = harness.engine
        seen: list[bool] = []
        original = engine.on_event

        def watch(event):
            seen.append(engine._emit_in_flight.is_set())
            original(event)

        engine.on_event = watch

        class _Lock:
            def release(self):
                pass

        engine._live_lock = _Lock()
        engine._tick_thread_id = -1
        engine._tick_in_flight.clear()
        harness.events.clear()

        with patch.object(autoswitch_mod, "_STOP_SWITCH_WAIT_S", 0.05):
            engine.stop()

        assert seen, "premise: the ceiling expired and the warning was emitted"
        assert not any(seen), (
            "stop() marked the worker's emit flag while delivering its own "
            "message, so its finally clears a flag it never owned"
        )

    def test_stop_on_the_ui_thread_does_not_block_on_the_worker(self, harness):
        """`own_tick` covers ONE thread. The TUI has two, and it is the shape.

        The sibling test drives emit and `stop()` on the SAME thread, which is
        the SIGTERM shape: the handler runs inside the frame it interrupts, so
        `own_tick` is True and the wait is skipped. In the TUI the tick runs on
        a Textual worker and `stop()` is called from `on_unmount` /
        `_restart_engine` on the UI thread — `_tick_thread_id` is the worker's,
        `own_tick` is False, and `stop()` waits.

        Meanwhile the worker is inside `_emit` → `call_from_thread`, which
        blocks it until the UI thread runs the callback. The UI thread is in
        `stop()`. Neither can move, so the wait always runs to the ceiling:
        30s of frozen dashboard on every `l` toggle or screen exit that lands
        mid-emit.

        Not a race — the `_stop` checks added for the freshen loop GUARANTEE an
        emit at the next checkpoint once `_stop` is set, which is the first
        thing `stop()` does.

        Bounds the assertion well under the ceiling: the point is that the UI
        thread does not wait for a worker that is waiting for it, not the exact
        duration. A real `call_from_thread` is stood in for by a barrier with
        the same dependency, so the test needs no Textual app.
        """
        import threading
        import time

        engine = harness.engine
        emitted = threading.Event()
        ui_ran_callback = threading.Event()
        worker_released: list[bool] = []

        def emit_blocks_until_ui_runs_it(event):
            # What `call_from_thread` does: park the worker until the UI
            # thread executes the callback.
            emitted.set()
            ui_ran_callback.wait(10.0)
            worker_released.append(True)

        engine.on_event = emit_blocks_until_ui_runs_it

        def worker():
            with patch.object(
                harness.switcher, "usage_entries_by_account",
                return_value={
                    num: _entry_for(value, harness.clock.now)
                    for num, value in {"1": _usage(95), "2": _usage(5)}.items()
                },
            ):
                engine.tick()

        w = threading.Thread(target=worker, daemon=True)
        w.start()
        assert emitted.wait(10.0), "premise: the worker reached an emit"
        assert engine._tick_thread_id not in (None, threading.get_ident()), (
            "premise: the tick is on the OTHER thread, so own_tick is False"
        )

        t0 = time.monotonic()
        engine.stop()                       # the UI thread
        blocked = time.monotonic() - t0

        ui_ran_callback.set()               # the UI thread gets back to work
        w.join(10.0)

        assert blocked < 1.0, (
            f"stop() held the UI thread {blocked:.2f}s while the worker was "
            "waiting on that same thread to run its callback — the dashboard "
            "is frozen for the whole ceiling"
        )

    def test_stop_rereads_the_emit_gate_it_checked_before_waiting(
        self, harness
    ):
        """The sibling above waits for the emit BEFORE calling `stop()`, so it
        only ever drives the state the one-shot check already handled.

        The uncovered case is the ordinary one: `stop()` arrives while the
        worker is mid-tick and NOT yet emitting — inside a usage fetch, say.
        The gate reads clear, the wait is entered, and only then does the
        worker reach `_emit` and park on this thread. From that moment the
        wait cannot be satisfied by anything, because the thread the worker
        needs is the one sitting in it. A single read of the gate cannot see
        that; the wait has to re-read it.

        `_stop.set()` is the first statement of `stop()` and `_emit` has no
        stop gate by design, so an emit after the check is guaranteed on every
        path rather than being a narrow race.
        """
        import threading
        import time

        engine = harness.engine
        in_tick = threading.Event()
        release_worker = threading.Event()
        ui_ran_callback = threading.Event()

        def emit_blocks_until_ui_runs_it(event):
            ui_ran_callback.wait(10.0)

        engine.on_event = emit_blocks_until_ui_runs_it

        def parked_usage(*_a, **_kw):
            # The tick is underway and has emitted nothing yet.
            in_tick.set()
            release_worker.wait(10.0)
            return {
                num: _entry_for(value, harness.clock.now)
                for num, value in {"1": _usage(95), "2": _usage(5)}.items()
            }

        def worker():
            with patch.object(
                harness.switcher, "usage_entries_by_account", parked_usage
            ):
                engine.tick()

        w = threading.Thread(target=worker, daemon=True)
        w.start()
        assert in_tick.wait(10.0), "premise: the worker reached the tick body"
        assert not engine._emit_in_flight.is_set(), (
            "premise: nothing has emitted yet, so the gate reads clear"
        )
        assert engine._tick_thread_id not in (None, threading.get_ident()), (
            "premise: the tick is on the OTHER thread, so own_tick is False"
        )

        # Let the worker reach its emit only AFTER stop() is already waiting.
        threading.Timer(0.05, release_worker.set).start()

        t0 = time.monotonic()
        engine.stop()
        blocked = time.monotonic() - t0

        ui_ran_callback.set()
        w.join(10.0)

        assert blocked < 5.0, (
            f"stop() held the UI thread {blocked:.2f}s. The gate was clear "
            "when it was read and set a moment later, so a one-shot check "
            "commits the dashboard to the whole ceiling"
        )

    def test_stop_does_not_wait_on_a_tick_that_is_waiting_on_it(
        self, harness
    ):
        """The waiter must not be the thread the tick depends on.

        `_tick_in_flight` covers the whole tick, not only `switch_to`, and
        the whole tick includes `_emit`. In the TUI, `_emit_from_thread` is
        `app.call_from_thread`, which blocks the WORKER until the UI thread
        runs the callback — and `stop()` is called ON that UI thread
        (`_restart_engine`, `on_unmount`). Worker waits for UI, UI waits for
        worker.

        Measured on the shipped 30s ceiling: every `l` toggle or screen exit
        landing mid-emit froze the whole TUI for 30s, then logged "a tick did
        not finish".

        The same shape hangs `cswap auto`: `cli.py` installs `stop()` as the
        SIGTERM handler while `run_loop` is on the main thread, so the handler
        runs INSIDE the tick it interrupts and waits on a flag only that
        thread can set (measured 3.000s against a 3s ceiling).

        A wait whose own thread owns the work is not a wait, it is a
        deadlock — so `stop()` returns immediately when called from the thread
        running the tick.
        """
        import threading
        import time

        engine = harness.engine
        entered = threading.Event()
        elapsed: list[float] = []

        def emit_then_stop(event):
            if entered.is_set():
                return
            entered.set()
            t0 = time.monotonic()
            engine.stop()          # the UI thread, mid-emit
            elapsed.append(time.monotonic() - t0)

        engine.on_event = emit_then_stop
        with patch.object(
            harness.switcher, "usage_entries_by_account",
            return_value={
                num: _entry_for(value, harness.clock.now)
                for num, value in {"1": _usage(95), "2": _usage(5)}.items()
            },
        ):
            engine.tick()

        assert elapsed, "premise: stop() ran from inside the tick"
        assert elapsed[0] < 1.0, (
            f"stop() blocked {elapsed[0]:.2f}s waiting on the very tick whose "
            "thread called it — the TUI freezes and SIGTERM self-deadlocks"
        )

    def test_a_sigterm_deep_in_the_tick_does_not_block_on_its_own_thread(
        self, harness
    ):
        """`not own_tick` in the wait condition is load-bearing and untested.

        The two shipped tests reach `stop()` from inside `_emit` (exempted by
        `_emit_in_flight`) or inside `switch_to` (exempted by
        `_switch_in_flight`). A SIGTERM landing ANYWHERE ELSE in the tick —
        `_freshen_target`'s refresh POST is the widest such window — has all
        three flags in the one state only `own_tick` handles:
        `_tick_in_flight` clear, `_emit_in_flight` clear,
        `_switch_in_flight` False.

        With `not own_tick` removed and the ceiling patched to 2.0s the
        run shows `stop()` blocking the full 2.00s on its own thread
        and then logging the unsafe-release warning. At the shipped 30s
        ceiling that is a 30s `cswap auto` SIGTERM hang followed by an unsafe
        release — the signal handler waiting on a flag only the frame it
        interrupted can set.

        Bounded well under the patched ceiling: the point is that the handler
        does not wait on itself, not the exact duration.
        """
        import time

        from claude_swap import autoswitch as autoswitch_mod

        harness.seed(2, "b@example.com")
        engine = harness.engine
        elapsed: list[float] = []

        def freshen_then_sigterm(number, email):
            # The signal handler runs INSIDE the frame it interrupts, so this
            # is `stop()` on the tick's own thread with no flag exempting it.
            assert not engine._tick_in_flight.is_set(), "premise: tick running"
            assert not engine._emit_in_flight.is_set(), "premise: not emitting"
            assert not engine._switch_in_flight, "premise: not switching"
            t0 = time.monotonic()
            engine.stop()
            elapsed.append(time.monotonic() - t0)
            return "ok"

        engine._freshen_target = freshen_then_sigterm
        entries = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {"1": _usage(99), "2": _usage(5)}.items()
        }
        with patch.object(autoswitch_mod, "_STOP_SWITCH_WAIT_S", 2.0):
            with patch.object(
                harness.switcher, "usage_entries_by_account",
                return_value=entries,
            ):
                engine.tick()

        assert elapsed, "premise: stop() ran from inside the tick"
        assert elapsed[0] < 1.0, (
            f"stop() blocked {elapsed[0]:.2f}s waiting on the tick whose own "
            "thread called it — a SIGTERM to `cswap auto` hangs for the full "
            "ceiling and then releases LIVE unsafely"
        )

    def test_the_freshen_loop_stops_between_candidates(self, harness):
        """The ceiling is a backstop; the loop must not need it.

        `_STOP_SWITCH_WAIT_S` is 30s, and ONE candidate's freshen can serially
        take a consume-lock acquire (10s) + the slot FileLock (10s) + a
        refresh POST (10s). The loop iterates over EVERY candidate, so the
        ceiling sits below a single candidate's worst case, not above a
        tick's. Measured on the shipped ceiling:

            stop() gave up after 30.0s
            successor dry_run=False; predecessor tick still running=True
            predecessor freshened so far ['2'], in total ['2', '3']

        The successor holds LIVE while the predecessor keeps consuming
        one-time grants. Checking `_stop` between candidates bounds it by the
        work rather than by a number.
        """
        import threading

        engine = harness.engine
        entered = threading.Event()
        freshened: list[str] = []
        def spy(number, email):
            freshened.append(number)
            if not entered.is_set():
                entered.set()
                engine.stop()      # the handover happens here
            return "transient"     # keeps the loop moving to the next one

        engine._freshen_target = spy
        entries = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {
                "1": _usage(99), "2": _usage(5), "3": _usage(4),
            }.items()
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ):
            engine.tick()

        assert len(freshened) == 1, (
            f"freshened {freshened} after stop() — the loop kept POSTing "
            "one-time grants for accounts the successor already owns"
        )

    def test_the_freshen_loop_names_the_stop_not_a_stale_fetch(self, harness):
        """The sibling test asserts `len(freshened) == 1` and passes with the
        gate deleted, because `stop()` flips `dry_run = True` and the NEXT
        iteration took `_perform`'s dry-run branch and returned. The loop was
        bounded by that flip, not by the guard the test names.

        The flip does not decide it: `_perform` asks `_stop` before it
        reads `dry_run` — so the grants are bounded either way. What the gate
        still owns is the DIAGNOSIS. Reached from consume-first, the next
        iteration hits the staleness check first, and with the gate removed a
        stopped engine reports:

            reasons=['PollEvent', 'stale-usage']

        against `['PollEvent', 'engine-stopped']` unmutated. "usage could not
        be refreshed this tick (backoff or a concurrent poller); retrying"
        sends an operator after a fetch problem that does not exist, for an
        engine that simply stopped.

        Asserts the REASON, which is what the gate decides now, rather than
        the freshen count, which something else already bounds.
        """
        harness.seed(2, "b@example.com")
        harness.seed(3, "c@example.com")
        harness.settings = replace(harness.settings, strategy="consume-first")
        engine = harness._make_engine()
        engine.settings = harness.settings
        harness.engine.stop()          # free LIVE for the engine under test
        engine.dry_run = False

        freshened: list[str] = []

        def spy(number, email):
            freshened.append(number)
            if len(freshened) == 1:
                engine.stop()          # the handover happens here
            return "transient"         # keeps the loop moving to the next one

        engine._freshen_target = spy
        events: list = []
        engine.on_event = events.append
        entries = {
            "1": _entry_for(_usage7(20, 20, _R_LATEST), harness.clock.now),
            "2": _entry_for(_usage7(10, 10, _R_SOON), harness.clock.now),
            # The next candidate's entry is stale — the branch that runs
            # first once the gate is gone.
            "3": _entry_for(
                _usage7(10, 10, _R_LATER), harness.clock.now - 100_000
            ),
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ):
            engine.tick()

        assert freshened == ["2"], f"premise: the stop landed mid-loop, {freshened}"
        reasons = [e.reason for e in events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["engine-stopped"], (
            f"reasons {reasons} — a stopped engine blamed a stale fetch, "
            "sending an operator after a backoff/poller problem that is not "
            "happening"
        )

    def test_a_stopped_engine_does_not_finish_freshening(self, harness):
        """`_tick_in_flight` must cover the whole tick, not only `switch_to`.

        With only `switch_to` covered, the flag stays SET elsewhere, so `stop()`
        returns instantly and frees LIVE while the predecessor is still
        inside `_freshen_target`, which POSTs a ONE-TIME refresh grant.
        Measured that way:

            stop() returned in 0.000s; successor LIVE=True
            grants the STOPPED engine consumed after handover: ['2', '3']

        `test_a_stopped_engine_stops_MUTATING_not_just_switching` covers a
        tick that STARTS after `stop()`. This covers one already in flight,
        which is the common case: the TUI's `_restart_engine` stops and
        reconstructs in the same call while the worker is mid-tick.
        """
        import threading

        engine = harness.engine
        entered = threading.Event()
        release = threading.Event()
        freshened: list[str] = []
        real = engine._freshen_target

        def blocking_freshen(number, email):
            freshened.append(number)
            entered.set()
            release.wait(5)
            return real(number, email)

        engine._freshen_target = blocking_freshen
        entries = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {"1": _usage(95), "2": _usage(5)}.items()
        }

        def run():
            with patch.object(
                harness.switcher, "usage_entries_by_account", return_value=entries
            ):
                engine.tick()

        worker = threading.Thread(target=run)
        worker.start()
        try:
            assert entered.wait(5), "premise: a freshen is in flight"

            stopped = threading.Event()

            def do_stop():
                engine.stop()
                stopped.set()

            stopper = threading.Thread(target=do_stop)
            stopper.start()
            assert not stopped.wait(0.05), (
                "stop() returned while a freshen was in flight — it freed the "
                "LIVE lock and the predecessor went on to POST a one-time "
                "refresh grant for an account the successor now owns"
            )
        finally:
            release.set()
            worker.join(10)
            stopper.join(10)

    def test_the_LIVE_lock_is_not_freed_while_a_switch_is_in_flight(
        self, harness
    ):
        """`stop()` sets the flag AFTER releasing the lock, so the check is stale.

        `_perform` tests `_stop` under the state lock and then calls
        `switch_to` still holding it, which is correct against a successor
        that respects the state lock. But `stop()` releases the LIVE lock
        first, so a successor constructed in the same call — every caller does
        — claims LIVE while the predecessor's switch is still running. Both
        then act, and the at-limit escape skips the cooldown by design, so the
        second undoes the first's choice inside one cooldown window.

        That is the failure the LIVE lock exists to prevent, reached through
        the handover rather than through two TUIs.

        Setting the flag BEFORE the release closes it: any `_perform` that has
        not yet passed its check refuses, and one that has is already inside
        `switch_to` with the successor unable to hold LIVE yet.
        """
        import threading

        engine = harness.engine
        entered = threading.Event()
        release = threading.Event()
        real_switch = harness.switcher.switch_to

        def blocking_switch(number, **kw):
            entered.set()
            release.wait(5)
            return real_switch(number, **kw)

        entries = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {"1": _usage(100), "2": _usage(5)}.items()
        }
        outcome: list = []

        def run():
            with patch.object(harness.switcher, "switch_to", blocking_switch), \
                    patch.object(
                        harness.switcher, "usage_entries_by_account",
                        return_value=entries,
                    ):
                outcome.append(engine.tick())

        worker = threading.Thread(target=run)
        worker.start()
        assert entered.wait(5), "premise: a switch is in flight"

        stopped = threading.Event()

        def do_stop():
            engine.stop()
            stopped.set()

        stopper = threading.Thread(target=do_stop)
        stopper.start()
        assert not stopped.wait(0.05), (
            "stop() returned while a switch was in flight — it freed the LIVE "
            "lock without waiting for the state lock the switch holds"
        )
        # A successor built DURING the switch must not hold LIVE. Built after
        # it, taking LIVE is correct — the handover is complete.
        mid = harness._make_engine()
        assert mid.dry_run is True, (
            "a successor constructed while the predecessor's switch was still "
            "running took LIVE — two engines acting, which is what the lock "
            "prevents"
        )
        mid.stop()

        release.set()
        stopper.join(10)
        worker.join(10)

    def test_a_stopped_engine_writes_no_state_at_all(self, harness):
        """The gate has to precede the mutators, not sit among them.

        `_tick_inner` releases recovered quarantines and runs the scheduled
        usage collection — live fetches, refresh POSTs, usage-store and
        poll-plan writes — hundreds of lines before the candidate loop. A gate
        inside that loop stops the last mutation and none of the earlier ones.

        Measured, `stop()` then one `tick()`, with the gate at the loop:

            _release_recovered_quarantines   {"2": {...}} -> {}
            _collect_scheduled_usage         fetched ['1','2','3']
                                             consumed ['2']   (a one-time grant)
            usage store / poll plans         absent -> full rows

        Same harm the loop gate names, reached earlier: a departing engine
        acting for accounts its successor already owns.
        """
        engine = harness.engine
        released: list[str] = []
        collected: list[str] = []
        real_release = engine._release_recovered_quarantines
        real_collect = engine._collect_scheduled_usage

        def spy_release(state):
            released.append("called")
            return real_release(state)

        def spy_collect(*a, **kw):
            collected.append("called")
            return real_collect(*a, **kw)

        engine._release_recovered_quarantines = spy_release
        engine._collect_scheduled_usage = spy_collect
        engine.stop()
        engine.tick()

        assert released == [], "a stopped engine released quarantines"
        assert collected == [], (
            "a stopped engine ran the usage collection — live fetches, refresh "
            "POSTs and store writes for accounts its successor now owns"
        )

    def test_a_stopped_engine_stops_MUTATING_not_just_switching(self, harness):
        """`stop()` releases the LIVE lock synchronously; the tick does not stop.

        No caller joins the worker thread, so an in-flight tick runs to
        completion while its successor legitimately owns LIVE. `_perform`
        checks `_stop` under the state lock and correctly blocks the SWITCH,
        but the tick mutates well before reaching it:

            _freshen_target consults _stop? False   # POSTs a refresh grant
            _quarantine     consults _stop? False   # writes quarantine state
            _perform        consults _stop? True

        So the predecessor can consume a one-time refresh grant, or quarantine
        a slot, on behalf of an engine that has already handed over. The same
        reasoning that put a check in `_perform` applies here — the freshen is
        a mutation, which is why dry-run stops short of it too.
        """
        engine = harness.engine
        freshened: list[str] = []
        real = engine._freshen_target

        def spy(number, email):
            freshened.append(number)
            return real(number, email)

        engine._freshen_target = spy
        engine.stop()          # the successor may now claim LIVE

        with patch.object(
            harness.switcher,
            "usage_entries_by_account",
            return_value={
                num: _entry_for(value, harness.clock.now)
                for num, value in {"1": _usage(95), "2": _usage(5)}.items()
            },
        ):
            engine.tick()

        assert freshened == [], (
            f"a stopped engine freshened {freshened} — it POSTed a one-time "
            "refresh grant for an account its successor now owns"
        )

    def test_demotion_is_announced_once(self, harness):
        second = harness._make_engine()
        events: list = []
        second.on_event = events.append
        entries = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {"1": _usage(10), "2": _usage(10)}.items()
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ):
            second.tick()
            second.tick()
        warnings = [e for e in events if isinstance(e, ConfigWarningEvent)]
        assert len(warnings) == 1
        assert "already running" in warnings[0].message

    def test_an_explicit_dry_run_engine_never_takes_the_lock(self, temp_home):
        """A dry-run engine must not lock out the LIVE one — otherwise a
        watching TUI would demote the engine that does the work."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.engine.stop()
        watcher = h._make_engine(dry_run=True)
        assert watcher.dry_run is True
        assert watcher.demoted_from_live is False
        live = h._make_engine()
        assert live.dry_run is False               # the lock was free

    def test_stop_releases_the_lock_for_the_next_engine(self, harness):
        """The TUI's LIVE/dry-run toggle stops one engine and builds the next
        in the same call; a lock released only by the exiting worker thread
        would make the TUI demote itself."""
        harness.engine.stop()
        successor = harness._make_engine()
        assert successor.dry_run is False
        assert successor.demoted_from_live is False

    def test_the_lock_is_cross_process(self, harness, tmp_path):
        """flock, not a pid file: the guard has to hold against a separate
        process, which is the actual two-TUI shape."""
        import subprocess
        import sys
        import textwrap

        lock_path = harness.switcher.backup_dir / ".auto-live.lock"
        assert lock_path.exists()                  # the winner holds it
        code = textwrap.dedent(f"""
            from pathlib import Path
            from claude_swap.locking import FileLock
            print(FileLock(Path({str(lock_path)!r}), timeout=0).acquire())
        """)
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True
        )
        assert out.stdout.strip() == "False", out.stderr


def _seed_healed_strike(h: EngineHarness, num: str, email: str, *, stale: bool = False):
    """A row that trips `_collect_usage_entries`'s `elif` heal branch.

    switcher.py:4063  `_entry_token_dead(...)` -> False: it passes
        `stored_fp=fingerprint(backup)`, which != struckFingerprint, so
        `token_dead` returns False (the fingerprint healed the verdict).
    switcher.py:4065  `elif entry.auth_dead_strikes and entry.token_dead()`
        -> True: auth_dead_strikes == 1 == AUTH_DEAD_STRIKES, and
        `token_dead()` called with NO stored_fp skips the fingerprint check.
    switcher.py:4071  -> `clear_dead_token` -> `_mutate` -> `_write_rows`.
    """
    path = h.switcher._usage_store.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schemaVersion": 2,
        "accounts": {
            num: {
                "email": email,
                "organizationUuid": "",
                "authDeadStrikes": 1,
                "struckFingerprint": "fp-of-a-generation-that-is-gone",
                "consecutiveFailures": 3,
                "lastError": "invalid_grant",
                "backoffUntil": 9e18,
                # stale=True lets a successor's reserve() win the row later.
                "fetchedAt": h.clock.now - (100000.0 if stale else 0.0),
                "lastGood": {"five_hour": {"pct": 10.0}},
            }
        },
    }))
    return path


def _seed_stale_quarantine(h: EngineHarness, num: str, email: str) -> None:
    """Fingerprint no longer matches -> released next tick, which EMITS.
    That emit is the stop's landing site, and it is exempt from stop()'s
    wait by design (autoswitch.py's `_emit_in_flight` exemption)."""
    (h.switcher.backup_dir / "autoswitch_state.json").write_text(json.dumps({
        "schemaVersion": 1,
        "quarantine": {
            num: {
                "email": email,
                "reason": "invalid_grant",
                "at": "2024-01-01T00:00:00Z",
                "refreshTokenFingerprint": "stale-fingerprint",
            }
        },
    }))


def _run_write_probe(harness: EngineHarness, *, with_strike: bool):
    h = harness
    path = h.switcher._usage_store.path
    if with_strike:
        _seed_healed_strike(h, "2", "b@example.com")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schemaVersion": 2,
            "accounts": {
                "2": {
                    "email": "b@example.com",
                    "organizationUuid": "",
                    "authDeadStrikes": 0,          # <- the ONLY difference
                    "consecutiveFailures": 3,
                    "lastError": "invalid_grant",
                    "backoffUntil": 9e18,
                    "fetchedAt": h.clock.now,
                    "lastGood": {"five_hour": {"pct": 10.0}},
                }
            },
        }))
    _seed_stale_quarantine(h, "3", "c@example.com")

    before = json.loads(path.read_text())

    engine = h.engine            # holds the LIVE lock: built first
    assert not engine.dry_run, "probe needs a LIVE engine, not a demoted one"

    seen: list[str] = []
    fetch_calls: list = []
    writes: list[str] = []
    real = h.switcher.usage_entries_by_account
    real_write = h.switcher._usage_store._write_rows

    def spy(fetch=None, **kw):
        fetch_calls.append(set(fetch) if fetch is not None else None)
        return real(fetch=fetch, **kw)          # PASS-THROUGH, not a stub

    def spy_write(rows):
        writes.append("write")
        return real_write(rows)

    def on_event(ev) -> None:
        seen.append(ev.kind)
        if ev.kind == "account-unquarantined":
            engine._stop.set()                  # the stop lands in the emit

    engine.on_event = on_event
    with patch.object(h.switcher, "usage_entries_by_account", side_effect=spy), \
         patch.object(h.switcher._usage_store, "_write_rows", side_effect=spy_write), \
         patch.object(h.switcher, "_run_usage_fetches", return_value={}) as no_net:
        outcome = engine.tick()

    return {
        "outcome": outcome, "events": seen, "fetch_calls": fetch_calls,
        "store_writes": len(writes), "network": no_net.call_count,
        "before": before, "after": json.loads(path.read_text()),
    }


def test_repro_usage_json_written_after_stop(harness: EngineHarness):
    """RED with the gate absent, GREEN with it present."""
    r = _run_write_probe(harness, with_strike=True)
    b, a = r["before"]["accounts"]["2"], r["after"]["accounts"]["2"]

    # NON-VACUITY. Only facts that hold in BOTH worlds -- whether the
    # collection ran is exactly what the gate decides, so it is printed as a
    # diagnostic below, never asserted as a precondition.
    assert "account-unquarantined" in r["events"], r["events"]   # vector fired
    assert "no-switch" in r["events"], r["events"]               # tick aborted
    assert b["authDeadStrikes"] == 1                             # strike seeded

    print(f"\nA outcome={r['outcome']} events={r['events']}")
    print(f"A usage_entries_by_account calls = {r['fetch_calls']}   "
          f"(gate absent -> [set()], the :1574 pre-read; present -> [])")
    print(f"A _write_rows calls = {r['store_writes']}   network fetches = {r['network']}")
    print(f"A before: strikes={b['authDeadStrikes']} fp={b['struckFingerprint']!r} "
          f"failures={b['consecutiveFailures']} backoffUntil={b['backoffUntil']}")
    print(f"A after : strikes={a['authDeadStrikes']} fp={a['struckFingerprint']!r} "
          f"failures={a['consecutiveFailures']} backoffUntil={a['backoffUntil']}")
    print(f"A usage.json MUTATED AFTER STOP = {r['before'] != r['after']}")

    assert r["before"] == r["after"], (
        "a stopped engine wrote usage.json -- clear_dead_token ran below the "
        "pre-collection gate, reached via the pre-read at autoswitch.py:1574 which "
        "sits ABOVE _collect_scheduled_usage's own gate at :1628"
    )


def test_repro_control_no_strike_no_write(harness: EngineHarness):
    """CONTROL: identical vector, no strike to heal -> no writer reached.
    Green in BOTH worlds. If this ever goes red the probe is measuring
    something other than the heal path."""
    r = _run_write_probe(harness, with_strike=False)
    assert "account-unquarantined" in r["events"], r["events"]
    print(f"\nA-CONTROL store_writes={r['store_writes']} "
          f"MUTATED={r['before'] != r['after']}")
    assert r["before"] == r["after"]


# ======================= B: CONSEQUENCE DEMONSTRATION ======================


class TestStoppedEngineDoesNotAct:
    """A stopped engine must not switch, even mid-tick.

    ``stop()`` only asks the loop to exit; a tick already in flight runs to
    completion (Textual's ``run_worker`` is not exclusive, so the old worker
    is never cancelled). Every ``stop()`` caller constructs the successor
    immediately afterwards — ``_restart_engine`` and ``on_unmount`` +
    ``on_mount`` — so without this the predecessor can switch while the
    successor is LIVE, which is the two-engine race the lock exists to stop.
    """

    def test_a_stopped_engine_does_not_switch(self, harness):
        harness.engine.stop()
        outcome = harness.tick_with_usage({"1": _usage(95), "2": _usage(5)})
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1

    def test_a_stop_in_the_refresh_post_does_not_report_a_switch(
        self, harness
    ):
        """Exit 0 = SWITCHED for a switch that never happened.

        The freshen loop's `_stop` gate sits BEFORE `_freshen_target`, so a
        `stop()` landing inside the refresh POST (the widest window in the
        loop) is caught only by the re-check after the freshen returns and by
        `_perform`'s own `_stop` test. `stop()` also flips `dry_run` True, so
        with both checks gone `_perform` takes its dry-run branch, emits a
        `dryRun: true` SwitchEvent and returns SWITCHED.

        The result with both checks gone:

            outcome=SWITCHED exit_code=0 active=1

        `cli.py:703` is `sys.exit(engine.tick().value)`, so a cron wrapper
        keying on exit 0 records a successful switch that did not occur, the
        one-time grant is already spent, and the successor inherits a burned
        generation. The `dryRun: true` on the SwitchEvent is the only trace,
        and a reader of the exit code never sees it.

        `_EngineStopped` is the shape for this: abandon the tick, do not
        report work.
        """
        harness.seed(2, "b@example.com")
        engine = harness.engine
        assert not engine.dry_run, "premise: this engine is LIVE"

        def freshen_then_sigterm(number, email):
            engine.stop()      # SIGTERM lands inside the refresh POST
            return "ok"        # ... and the POST succeeded

        engine._freshen_target = freshen_then_sigterm
        harness.events.clear()
        entries = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {"1": _usage(99), "2": _usage(5)}.items()
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ):
            outcome = engine.tick()

        assert harness.active_number() == 1, "premise: nothing switched"
        assert outcome is not TickOutcome.SWITCHED, (
            f"exit {outcome.value} = SWITCHED while the active account is "
            f"still {harness.active_number()} — a cron wrapper records a "
            "switch that did not happen"
        )
        assert any(
            getattr(e, "reason", None) == "engine-stopped"
            for e in harness.events
        ), (
            f"events {[type(e).__name__ for e in harness.events]} — the tick "
            "abandoned itself with no reason line"
        )

    def test_stop_between_freshen_and_perform_reports_no_switch(self, harness):
        """Gate :1702, `_perform`'s own entry re-check, is not
        mutation-covered by anything else in the suite -- deleting it alone
        still leaves every other test passing (measured: full suite green
        with it disabled).

        `test_a_stop_in_the_refresh_post_does_not_report_a_switch` (above)
        lands its `stop()` INSIDE `_freshen_target`, which the freshen
        loop's OWN gate at :1336 catches immediately on the way back out --
        `_perform` is never even reached, so :1702 does nothing there.

        This lands `stop()` strictly AFTER `_freshen_target` returns "ok"
        and the loop's :1336 re-check has already passed -- in the one-
        statement gap between `return self._perform(...)` being called and
        `_perform`'s own first line running. `stop()` flips BOTH `_stop`
        and (moments later, under its own lock) `dry_run = True`; without
        :1702 as the FIRST statement in `_perform`, execution falls straight
        to `if self.dry_run:`, now True, and reports a fake dry-run SWITCHED
        for a switch that never ran on this now-dead engine.
        """
        harness.seed(2, "b@example.com")
        engine = harness.engine
        assert not engine.dry_run, "premise: this engine is LIVE"

        real_perform = engine._perform

        # Forwards whatever `_perform` actually takes. NOT because the arity
        # is unknown here — it is — but because this fake stands in for a
        # method other branches extend (a departure snapshot, a trigger
        # reason), and a fake pinned to today's arity fails with a TypeError
        # the tick's own error handler swallows into an ErrorEvent. That
        # reads as "the stop gate regressed" while the gate is fine, which
        # is the wrong bug to go looking for. `functools.wraps` keeps the
        # signature introspectable for anything that asks.
        @functools.wraps(real_perform)
        def perform_after_stop(*args, **kwargs):
            engine.stop()  # lands in the gap before _perform's own gate
            return real_perform(*args, **kwargs)

        engine._perform = perform_after_stop
        harness.events.clear()
        outcome = harness.tick_with_usage({"1": _usage(99), "2": _usage(5)})

        assert harness.active_number() == 1, "premise: nothing switched"
        assert outcome is not TickOutcome.SWITCHED, (
            f"exit {outcome.value} = SWITCHED while the active account is "
            f"still {harness.active_number()} — a cron wrapper records a "
            "switch that did not happen"
        )
        assert any(
            getattr(e, "reason", None) == "engine-stopped"
            for e in harness.events
        ), (
            f"events {[type(e).__name__ for e in harness.events]} — the tick "
            "abandoned itself with no reason line"
        )

    def test_the_last_candidates_stop_is_diagnosed_as_a_stop(self, harness):
        """The loop-top gate (:1304) only re-fires on the NEXT
        iteration. With exactly ONE candidate there is no next iteration —
        the loop falls out the bottom into the diagnosis block at
        :1371-1391, which has no gate of its own.

        Measured without the gate at :1336, one candidate, stop landing inside
        `_freshen_target` with status "transient":

            outcome=ERROR reason=None
            message='could not freshen any candidate (network?)'

        against the `engine-stopped` NO_ACTION every other stop path
        reports. A `cswap auto --once` SIGTERMed mid-refresh on a
        2-account machine would exit 1 and send the operator to check
        their network for a problem that is not there.
        """
        engine = harness.engine

        def freshen_then_stop(number, email):
            engine.stop()          # the SIGTERM lands inside the refresh POST
            return "transient"     # ... which failed for an unrelated reason

        engine._freshen_target = freshen_then_stop
        harness.events.clear()
        # Only "2" ranks as a candidate: "3" carries no usage entry this
        # tick, so `_rank_candidates` never sees it as known.
        outcome = harness.tick_with_usage({"1": _usage(95), "2": _usage(5)})

        assert outcome is not TickOutcome.ERROR, (
            f"outcome={outcome!r} — a stopped engine reported ERROR "
            "('could not freshen any candidate (network?)') for a tick "
            "that simply stopped"
        )
        reasons = [
            getattr(e, "reason", None) for e in harness.events
            if isinstance(e, NoSwitchEvent)
        ]
        assert reasons == ["engine-stopped"], (
            f"reasons={reasons} — a stopped engine blamed a network "
            "problem that never happened"
        )

    def test_the_last_candidates_stop_writes_no_quarantine(self, harness):
        """Second harm: `_quarantine` runs on the LAST candidate's
        status before the loop-top gate ever gets a chance to fire again.

        Measured without the gate at :1336, one candidate, stop landing inside
        `_freshen_target` with status "invalid_grant":

            {'2': {'email': 'b@example.com', 'reason': 'invalid_grant', ...}}

        written to disk AFTER `stop()` released LIVE — contradicting
        `test_a_stopped_engine_writes_no_state_at_all`'s invariant one
        branch over. The successor inherits a quarantine its predecessor
        wrote after handover: an account barred by a process that no
        longer owns the decision.
        """
        engine = harness.engine

        def freshen_then_stop(number, email):
            engine.stop()
            return "invalid_grant"

        engine._freshen_target = freshen_then_stop
        harness.events.clear()
        harness.tick_with_usage({"1": _usage(95), "2": _usage(5)})

        assert harness.state().get("quarantine", {}) == {}, (
            f"state={harness.state()} — a stopped engine quarantined an "
            "account on behalf of a successor that already owns LIVE"
        )

    def test_stop_between_candidates_freshens_no_further_candidate(
        self, harness
    ):
        """Gate :1304 (the loop-top gate, BETWEEN candidates) is not
        mutation-covered by anything else in the suite -- deleting it alone
        still leaves every other test passing. Every existing stop test in
        this loop lands the stop INSIDE `_freshen_target` for the LAST
        candidate, which the OTHER gate at :1336 catches
        immediately -- :1304 never even gets exercised.

        `engine._stop.set()` directly, NOT `engine.stop()`: `stop()` sets
        `_stop` first and only THEN flips `dry_run = True` under its own
        lock, a two-statement window a concurrent reader can observe between
        them. Calling `stop()` here collapses that window in-process --
        `dry_run` flips too, and the loop's OWN `if self.dry_run:` check
        (right after this gate) would mask a deleted :1304, freshening
        nothing regardless of the gate. `_stop.set()` alone reproduces
        exactly the window :1304 exists to close: `_stop` observed True,
        `dry_run` still False.

        Three candidates, most headroom first ("3" then "2"): "3"'s freshen
        fails with `invalid_grant`, quarantines (stop lands here), then
        `continue`s to the loop top for "2". With the gate present,
        `_freshen_target` is called once, for "3" only. Deleted, the loop
        proceeds to freshen "2" too -- a network POST for a successor that
        already owns LIVE.
        """
        harness.seed(4, "d@example.com")
        engine = harness.engine
        calls: list[str] = []
        real_quarantine = engine._quarantine

        def freshen(number, email):
            calls.append(number)
            return "invalid_grant" if number == "3" else "ok"

        def quarantine_then_stop(number, email, reason):
            real_quarantine(number, email, reason)
            engine._stop.set()  # lands right before the loop's `continue`

        engine._freshen_target = freshen
        engine._quarantine = quarantine_then_stop
        harness.events.clear()
        assert not engine.dry_run, "premise: this engine is LIVE"
        harness.tick_with_usage({
            "1": _usage(95), "2": _usage(50), "3": _usage(10), "4": _usage(80),
        })

        assert calls == ["3"], (
            f"_freshen_target calls={calls} -- a stopped engine freshened a "
            "candidate past the one that triggered the stop, for a "
            "successor that already owns LIVE"
        )

    def test_a_stop_before_the_collection_writes_no_usage_store_row(
        self, harness
    ):
        """The pre-collection gate is NOT redundant; the
        argument that it is redundant asks the wrong question.

        That argument is "nothing between here and `_collect_scheduled_usage`'s
        own gate emits or mutates". That gate is at :1628, but the method's
        FIRST statement is at :1574 --

            pre = self.switcher.usage_entries_by_account(fetch=set())

        -- which runs ABOVE it. `fetch=set()` makes it no-NETWORK, and the
        comment above the inner gate says exactly that ("touch no network and
        stay"). No-network is not no-write: it reaches
        `switcher.py:_collect_usage_entries` -> `usage_store.clear_dead_token`,
        which does `row["claimId"] = None` and `self._mutate(...)` -> a real
        `_write_rows`.

        Nulling `claimId` is not cosmetic. `record()` fences on it
        (`row.get("claimId") != expected -> continue`), so a stopped
        predecessor's write DISCARDS a successor's in-flight fetch.

        The stop is injected inside the unquarantine emit because that path is
        exempt from `stop()`'s wait by design -- which is precisely where the
        pre-collection gate catches it.
        """
        engine = harness.engine
        # A REAL strike, not `tick_with_usage`'s canned entries: reaching
        # `clear_dead_token` needs `auth_dead_strikes and token_dead()`,
        # which the plain harness never sets, so a spy on `_write_rows` was
        # vacuous when the fetch that reaches it was stubbed out too --
        # zero calls whether or not the gate exists. `tick_with_usage`
        # PATCHES OUT `usage_entries_by_account` (returns canned entries
        # directly), so it never reaches `switcher._collect_usage_entries`
        # at all; this drives `engine.tick()` with a PASS-THROUGH spy
        # instead, the same shape the real repro
        # (`test_repro_usage_json_written_after_stop`, above) uses.
        _seed_healed_strike(harness, "2", "b@example.com")
        _seed_stale_quarantine(harness, "3", "c@example.com")

        writes: list[str] = []
        store = engine.switcher._usage_store
        real_write = store._write_rows

        def spy_write(rows):
            writes.append("_write_rows")
            return real_write(rows)

        store._write_rows = spy_write

        real_release = engine._release_recovered_quarantines

        def release_then_stop(state):
            out = real_release(state)
            engine.stop()       # lands ahead of the pre-collection gate
            return out

        engine._release_recovered_quarantines = release_then_stop
        harness.events.clear()
        with patch.object(harness.switcher, "_run_usage_fetches", return_value={}):
            engine.tick()

        assert writes == [], (
            f"a stopped engine ran {writes} -- a usage-store write for a "
            "successor that already owns LIVE; clear_dead_token nulls "
            "claimId, the field record() fences on"
        )

        # Acceptance control (MINOR-2): the same vector, engine NOT stopped,
        # must actually reach `_write_rows` -- otherwise `writes == []`
        # above is vacuous and a later change that removes the write from
        # this path would pass silently with no signal. `engine` above
        # already released the machine's LIVE lock in `stop()`, but a fresh
        # `dry_run=True` engine avoids depending on that release timing --
        # `dry_run` does not gate the collector's heal-write path, only
        # whether `_perform` switches an account, so this is still the same
        # vector under test.
        _seed_healed_strike(harness, "2", "b@example.com")
        _seed_stale_quarantine(harness, "3", "c@example.com")
        control_engine = harness._make_engine(dry_run=True)
        control_writes: list[str] = []
        control_real_write = store._write_rows

        def control_spy_write(rows):
            control_writes.append("_write_rows")
            return control_real_write(rows)

        store._write_rows = control_spy_write
        with patch.object(
            harness.switcher, "_run_usage_fetches", return_value={}
        ):
            control_engine.tick()
        assert control_writes != [], (
            "acceptance control: the NOT-stopped engine ran 0 "
            "_write_rows calls on this same vector -- the assertion above "
            "would be vacuous"
        )

    def test_stop_inside_phase1_fetch_blocks_the_escalation_refetch(
        self, harness
    ):
        """Gate :1676 (escalation refetch) is not mutation-covered by
        anything else in the suite — deleting it alone still leaves every
        other test passing.

        A stop landing inside the phase-1 collection fetch surfaces on the
        way back from that call, before `_collect_scheduled_usage` has
        decided whether to escalate. Measured (two due candidates, active
        near the escalation band):

            gate present:  network_fetches == [['2', '3']]
            gate deleted:  network_fetches == [['2', '3'], ['1', '2', '3']]

        A stopped engine would issue a full 3-account fetch for a
        successor that already owns LIVE — exactly the harm the :1590
        comment above the phase-1 gate exists to prevent, one call later.
        """
        engine = harness.engine
        network_fetches: list[list[str]] = []
        canned = {
            num: _entry_for(value, harness.clock.now)
            for num, value in {
                "1": _usage(80), "2": _usage(10), "3": _usage(10),
            }.items()
        }

        def spy(fetch=None, **kw):
            if fetch:
                network_fetches.append(sorted(fetch))
                if len(network_fetches) == 1:
                    engine.stop()  # SIGTERM lands inside the phase-1 fetch
            return canned

        with patch.object(
            harness.switcher, "usage_entries_by_account", side_effect=spy
        ):
            engine.tick()

        assert network_fetches == [["2", "3"]], (
            f"network_fetches={network_fetches} — a stopped engine issued "
            "a full candidate refetch for a successor that already owns "
            "LIVE"
        )

    def test_stop_inside_phase1_fetch_blocks_the_consume_first_recheck(
        self, harness
    ):
        """Gate :1196 (consume-first two-phase-commit refetch) is not
        mutation-covered by anything else in the suite either — deleting it
        alone still leaves every other test passing. The sibling test above
        pins :1676; this pins the OTHER unmutated gate the same measurement
        names.

        `test_the_freshen_loop_names_the_stop_not_a_stale_fetch` pins the
        same invariant one branch over, but needs the switch-worthy
        candidate to be freshened first — a stop landing this early, before
        `_rank_candidates` even runs provisionally, is invisible to it.

        A stop landing inside `_collect_scheduled_usage`'s OWN phase-1
        fetch is far below the escalation band here (so that collection
        returns normally without ever reaching :1676), and surfaces only
        when the two-phase commit re-checks before spending its own
        refetch. Measured (active well below threshold, two due candidates):

            gate present:  network_fetches == [['2', '3']]
            gate deleted:  network_fetches == [['2', '3'], ['1', '2', '3']]
        """
        harness.settings = replace(harness.settings, strategy="consume-first")
        engine = harness._make_engine()
        engine.settings = harness.settings
        harness.engine.stop()  # free LIVE for the engine under test
        engine.dry_run = False

        network_fetches: list[list[str]] = []
        canned = {
            "1": _entry_for(_usage7(20, 20, _R_LATER), harness.clock.now),
            "2": _entry_for(_usage7(10, 10, _R_SOON), harness.clock.now),
            "3": _entry_for(_usage7(10, 10, _R_LATEST), harness.clock.now),
        }

        def spy(fetch=None, **kw):
            if fetch:
                network_fetches.append(sorted(fetch))
                if len(network_fetches) == 1:
                    engine.stop()  # SIGTERM lands inside the phase-1 fetch
            return canned

        with patch.object(
            harness.switcher, "usage_entries_by_account", side_effect=spy
        ):
            engine.tick()

        assert network_fetches == [["2", "3"]], (
            f"network_fetches={network_fetches} — a stopped engine issued "
            "a full candidate refetch for a successor that already owns "
            "LIVE"
        )

    def test_stop_is_diagnosed_before_the_unmanaged_active_advice(
        self, temp_home
    ):
        """Gate :934 sits before `current_account_number()` is even read, so
        it is the only thing that makes a stopped engine report
        `engine-stopped` on a live-but-unmanaged login — deleting it alone
        still leaves the whole suite green.

        Without it, `current` comes back None (unmanaged, not absent) and
        the tick falls all the way through to `has_live_login()`'s advice
        branch, which knows nothing about `_stop`. Measured:

            gate present:  reasons == ['engine-stopped']
            :934 deleted:  reasons == [None, 'unmanaged-active-account']

        A SIGTERM landing before this tick even starts would tell the
        operator to run `cswap --add-account` instead of saying the engine
        simply stopped.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.make_live("unmanaged@example.com", 99)  # not in sequence -> unmanaged
        h.engine.stop()

        outcome = h.engine.tick()

        assert outcome is TickOutcome.NO_ACTION
        reasons = [
            getattr(e, "reason", None) for e in h.events
            if isinstance(e, NoSwitchEvent)
        ]
        assert reasons == ["engine-stopped"], (
            f"reasons={reasons} — a stopped engine advised "
            "'cswap --add-account' instead of naming the stop"
        )

    def test_every_event_class_survives_a_stop(self, harness):
        """`_emit`'s stop gate exempted `.reason == "engine-stopped"`.

        Only 3 of the 9 event classes HAVE a `.reason` field, so the other 6
        were silently dropped once `_stop` was set — including the two emitted
        on paths that run after `stop()`: `SwitchEvent` (the dry-run switch
        above) and `ErrorEvent` (the "two engines may act once" warning, which
        `stop()` emits AFTER its own `_stop.set()`).

        A per-class opt-in is the defect one layer down: the next event class
        will not be on the list. This asserts the property structurally —
        `_emit` delivers what it is given — so a NEW class is safe by default
        rather than by remembering to update anything. The coverage assert
        below fails loudly if a class is added and not listed, instead of the
        class being quietly dropped at runtime.

        Delivering is the safe default: the gate was censoring the NARRATION
        of a stopped engine, which never stopped it acting — it only removed
        the evidence that it had.
        """
        import inspect

        from claude_swap import autoswitch as m

        samples = [
            m.AutoSwitchEvent(),
            m.PollEvent(active=None, headroom={}, threshold=80.0),
            m.SwitchEvent(trigger="proactive", from_ref=None, to_ref=None),
            m.NoSwitchEvent(reason="cooldown"),
            m.QuarantineEvent(number="2", email="b@example.com", reason="x"),
            m.UnquarantineEvent(number="2", email="b@example.com"),
            m.AllExhaustedEvent(earliest_reset_at=None),
            m.SleepEvent(seconds=1.0, until="2024-01-01T00:00:00Z"),
            m.ErrorEvent(message="two engines may act once"),
            m.ConfigWarningEvent(message="now LIVE"),
        ]
        discovered = {
            name
            for name, obj in vars(m).items()
            if inspect.isclass(obj)
            and name.endswith("Event")
            and issubclass(obj, m.AutoSwitchEvent)
        }
        assert {type(s).__name__ for s in samples} == discovered, (
            f"event classes {discovered - {type(s).__name__ for s in samples}}"
            " are not exercised here — a class `_emit` has never been proven "
            "to deliver"
        )

        engine = harness.engine
        engine.stop()
        assert engine._stop.is_set(), "premise: the engine is stopped"
        harness.events.clear()
        for event in samples:
            engine._emit(event)

        dropped = [
            type(s).__name__
            for s in samples
            if not any(e is s for e in harness.events)
        ]
        assert dropped == [], (
            f"{len(dropped)} of {len(samples)} event classes never reached "
            f"the consumer after stop(): {dropped}"
        )

    def test_stopping_mid_tick_aborts_the_switch(self, harness):
        """The real shape: the tick has already decided and is entering
        _perform when the user toggles the mode or leaves the screen."""
        real_lock = harness.engine._state_lock

        def stop_then_lock(*a, **kw):
            harness.engine.stop()          # the user toggles / leaves the screen
            return real_lock(*a, **kw)

        with patch.object(
            harness.engine, "_state_lock", side_effect=stop_then_lock
        ):
            with patch.object(harness.switcher, "switch_to") as sw:
                outcome = harness.tick_with_usage(
                    {"1": _usage(95), "2": _usage(5)}
                )
        sw.assert_not_called()
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1

    def test_next_delay_after_a_mid_tick_stop_writes_no_usage_store_row(
        self, harness
    ):
        """A third `fetch=set()` door, outside `tick()` entirely.

        `run_loop` calls `_next_delay(outcome)` AFTER `tick()` returns, and
        `_next_delay` -> `_respect_poll_plan` makes its OWN
        `usage_entries_by_account(fetch=set())` call at :2089 -- none of
        `tick()`'s nine `_stop` checkpoints (including the :1008 gate this
        defect family already fixed once) sit anywhere near it, because it
        is not inside `tick()` at all.

        The stop must land MID-TICK, in the `account-unquarantined` emit
        (exempt from `stop()`'s wait by design), not after a completed tick:
        a completed tick already healed the strike, and `_next_delay` would
        find nothing left to do -- proving nothing about this call site.
        `tick()` then raises `_EngineStopped` and returns NO_ACTION with the
        strike still present, exactly as `run_loop` drives it.

        Driven with a PASS-THROUGH spy on `usage_entries_by_account`, not a
        stub: `tick_with_usage` patches that method out entirely, which is
        why the sibling test at :1008 cannot see this class of defect
        either.
        """
        _seed_healed_strike(harness, "2", "b@example.com")
        _seed_stale_quarantine(harness, "3", "c@example.com")
        path = harness.switcher._usage_store.path
        before = json.loads(path.read_text())

        engine = harness.engine
        assert not engine.dry_run, "premise: this engine is LIVE"

        writes: list[str] = []
        store = engine.switcher._usage_store
        real_write = store._write_rows

        def spy_write(rows):
            writes.append("_write_rows")
            return real_write(rows)

        store._write_rows = spy_write

        def on_event(ev) -> None:
            if ev.kind == "account-unquarantined":
                engine._stop.set()  # SIGTERM lands mid-tick, same site the
                                     # in-tree repro for :1008 uses

        engine.on_event = on_event
        with patch.object(
            harness.switcher, "_run_usage_fetches", return_value={}
        ):
            outcome = engine.tick()
            # run_loop's own next step -- outside every `tick()` checkpoint.
            engine._next_delay(outcome)

        after = json.loads(path.read_text())
        b, a = before["accounts"]["2"], after["accounts"].get("2", {})
        assert writes == [], (
            f"a stopped engine's _next_delay -> _respect_poll_plan wrote "
            f"{writes} to usage.json -- clear_dead_token nulls claimId, the "
            f"field record() fences on, for a successor that already owns "
            f"LIVE. strikes {b.get('authDeadStrikes')} -> "
            f"{a.get('authDeadStrikes')}, claimId {b.get('claimId')!r} -> "
            f"{a.get('claimId')!r}"
        )

        # Acceptance control (MINOR-2): the same vector, engine NOT stopped,
        # must actually reach `_write_rows` -- otherwise `writes == []`
        # above is vacuous and a later change that removes the write from
        # this path would pass silently with no signal. `engine` above
        # already holds the machine's LIVE lock and stays stopped (`_stop`
        # is a one-shot flag), so the control uses a fresh `dry_run=True`
        # engine on the SAME switcher/store instead of contending for that
        # lock -- `dry_run` does not gate the collector's heal-write path,
        # only whether `_perform` switches an account, so this is still the
        # same vector under test.
        _seed_healed_strike(harness, "2", "b@example.com")
        _seed_stale_quarantine(harness, "3", "c@example.com")
        control_engine = harness._make_engine(dry_run=True)
        control_writes: list[str] = []
        control_real_write = store._write_rows

        def control_spy_write(rows):
            control_writes.append("_write_rows")
            return control_real_write(rows)

        store._write_rows = control_spy_write
        with patch.object(
            harness.switcher, "_run_usage_fetches", return_value={}
        ):
            control_outcome = control_engine.tick()
            control_engine._next_delay(control_outcome)
        assert control_writes != [], (
            "acceptance control: the NOT-stopped engine ran 0 "
            "_write_rows calls on this same vector -- the assertion above "
            "would be vacuous"
        )

class TestFreshenRoutesThroughGate:
    """M2: autoswitch's freshen no longer POSTs a raw snapshot — it routes
    through the switcher's consume gate (locked re-read + CAS persist)."""

    def test_lock_contention_is_not_reported_as_network_trouble(
        self, temp_home
    ):
        """Waiting on another gate is local, not a connection problem.

        The consume lock serializes gates per slot; a loser defers. That is the
        design working, and on a machine where the collector and a manual
        `cswap switch` overlap it happens routinely. Reporting it as "could not
        freshen any candidate (network?)" sends the user to check a connection
        that is fine, for a condition no network change can affect.
        """
        from claude_swap import oauth as oauth_mod

        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        with patch.object(
            harness.switcher, "consume_backup_grant",
            return_value=oauth_mod.RefreshOutcome(None, "consume-busy"),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "consume-busy", (
            f"got {status!r}: lock contention falls into the transient bucket "
            "and reads as (network?)"
        )

    def test_a_candidate_holding_the_live_grant_is_passed_over(
        self, temp_home
    ):
        """The gate leaves a grant the live login holds to Claude Code (#590).

        That is neither network trouble nor a dead token, so the candidate is
        skipped for the tick without an error and without a quarantine.
        """
        from claude_swap import oauth as oauth_mod

        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        with patch.object(
            harness.switcher, "consume_backup_grant",
            return_value=oauth_mod.RefreshOutcome(None, "live-login"),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "skip-live-login"

    def test_invalid_client_is_not_reported_as_network_trouble(
        self, temp_home
    ):
        """A rejected OAuth client must keep its own kind.

        oauth.py splits ``invalid_client`` out from ``invalid_grant`` precisely
        because it says nothing about any slot's refresh token — OUR client
        credential was rejected, which is systemic and deterministic. But
        _freshen_target maps every unrecognised kind to "transient", and a
        transient freshen failure surfaces as "could not freshen any candidate
        (network?)". A client_id rotation or block would then present as
        intermittent network trouble on every machine at once, with nothing
        naming the real cause — the same trap ``store-unmirrored`` was given
        its own kind to escape.
        """
        from claude_swap import oauth as oauth_mod

        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        with patch.object(
            harness.switcher, "consume_backup_grant",
            return_value=oauth_mod.RefreshOutcome(None, "invalid_client"),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "invalid_client", (
            f"got {status!r}: a systemic client rejection falls into the "
            "transient bucket and reads as (network?)"
        )

    def test_unreadable_stash_is_not_reported_as_network_trouble(
        self, temp_home
    ):
        """A permanently unreadable stash row is local and needs a human.

        The row is the sole copy of a generation the slot already consumed, so
        the gate defers on every pass — correctly, since nothing on disk tells
        a keychain locked for a minute from one locked forever. But an
        unrecognised kind maps to "transient", and the tick then renders
        "could not freshen any candidate (network?)" forever, on a condition
        no network change can affect and only the operator can clear.
        """
        from claude_swap import oauth as oauth_mod

        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        with patch.object(
            harness.switcher, "consume_backup_grant",
            return_value=oauth_mod.RefreshOutcome(None, "stash-unreadable"),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "stash-unreadable", (
            f"got {status!r}: an unreadable stash row falls into the "
            "transient bucket and reads as (network?)"
        )

    def test_store_unmirrored_keeps_its_own_kind(self, temp_home):
        """The precedent this mirrors, pinned so the two stay symmetric."""
        from claude_swap import oauth as oauth_mod

        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        with patch.object(
            harness.switcher, "consume_backup_grant",
            return_value=oauth_mod.RefreshOutcome(None, "store-unmirrored"),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "store-unmirrored"

    def test_a_condemned_lineage_is_not_reported_as_network_trouble(
        self, temp_home
    ):
        """A slot whose stored backup grant was already condemned as another
        account's (`_probe_verdicts[...] is False`, set by the active path's
        own oracle probe) must not fall into "transient": that renders as
        "could not freshen any candidate (network?)" and the slot silently
        stops refreshing until the daemon restarts, pointing the operator at
        the network when the real condition is a foreign credential in the
        slot's backup. Drives the real gate (no mock on
        ``consume_backup_grant``) so the deferral this pins is the one
        `switcher.py`'s condemned-lineage check actually takes.
        """
        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        stored = harness.switcher._read_account_credentials("2", "b@example.com")
        harness.switcher._probe_verdicts[
            harness.switcher._lineage_key(
                "2", "b@example.com",
                oauth.credential_fingerprint(stored) or "",
            )
        ] = False

        status = harness.engine._freshen_target("2", "b@example.com")

        assert status != "transient", (
            f"got {status!r}: a condemned lineage read as network trouble"
        )
        assert status == "lineage-condemned"

    def test_an_actionable_cause_is_not_hidden_by_a_self_clearing_one(
        self, temp_home
    ):
        """The tick reports ONE systemic cause, and it must be the actionable one.

        ``systemic`` was assigned unconditionally per candidate, so the LAST
        one won. ``consume-busy`` clears itself on the next pass; the other two
        need a human (unset an env var, chase a rejected client_id). Whenever a
        busy slot sorted after an unmirrored one, the message named the harmless
        cause and the real one was invisible — the same "reads as intermittent,
        nothing names the cause" trap these kinds were split out to escape.
        """
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com", expires_at=1)
        h.seed(3, "c@example.com", expires_at=1)
        h.make_live("a@example.com", 1)

        # Slot 2 needs a human (an env var is set); slot 3 clears itself.
        def by_slot(num, email, *a, **kw):
            return "store-unmirrored" if num == "2" else "consume-busy"

        with patch.object(
            h.engine, "_freshen_target", side_effect=by_slot
        ):
            h.tick_with_usage({
                "1": _usage7(95, 95, _R_LATER),   # active, over threshold
                "2": _usage7(10, 10, _R_SOON),
                "3": _usage7(10, 10, _R_LATEST),
            })

        errors = [e for e in h.events if getattr(e, "message", None)]
        assert errors, f"no error event; got kinds {h.kinds()}"
        msg = errors[-1].message
        assert "CLAUDE_SECURESTORAGE_CONFIG_DIR" in msg, (
            f"got {msg!r}: the self-clearing cause hid the one needing a human"
        )

        # lineage-condemned and identity-unreadable are likewise NOT
        # self-clearing (both need `cswap add` or a login) — asserting only
        # the STATUS elsewhere (test_a_condemned_lineage_is_not_reported_as_
        # network_trouble) does not pin the RANKING, so a status could exist
        # and still lose to consume-busy exactly like store-unmirrored did.
        for actionable, needle in (
            ("lineage-condemned", "condemned as"),
            ("identity-unreadable", "could not be read"),
            ("profile-unreadable", "Keychain item"),
        ):
            h2 = EngineHarness(temp_home / actionable)
            (temp_home / actionable / ".claude").mkdir(parents=True)
            h2.seed(1, "a@example.com")
            h2.seed(2, "b@example.com", expires_at=1)
            h2.seed(3, "c@example.com", expires_at=1)
            h2.make_live("a@example.com", 1)

            def by_slot2(num, email, *a, **kw):
                return actionable if num == "2" else "consume-busy"

            with patch.object(
                h2.engine, "_freshen_target", side_effect=by_slot2
            ):
                h2.tick_with_usage({
                    "1": _usage7(95, 95, _R_LATER),
                    "2": _usage7(10, 10, _R_SOON),
                    "3": _usage7(10, 10, _R_LATEST),
                })

            errors2 = [e for e in h2.events if getattr(e, "message", None)]
            assert errors2, f"no error event for {actionable}; got {h2.kinds()}"
            msg2 = errors2[-1].message
            assert needle in msg2, (
                f"got {msg2!r}: consume-busy hid {actionable!r}, the "
                "misattribution this ranking exists to prevent"
            )

    def test_a_real_transient_still_reads_transient(self, temp_home):
        from claude_swap import oauth as oauth_mod

        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)
        with patch.object(
            harness.switcher, "consume_backup_grant",
            return_value=oauth_mod.RefreshOutcome(None, "transient"),
        ):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "transient"

    def test_freshen_calls_consume_gate(self, temp_home, monkeypatch):
        from claude_swap import oauth as oauth_mod
        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)  # near-expiry
        eng = harness.engine
        gate_calls = {}
        fresh = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-y", "refreshToken": "rt-y",
                "expiresAt": 9999999999000,
            }
        })

        def gate(num, email, snapshot):
            gate_calls["args"] = (num, email, snapshot)
            return oauth_mod.RefreshOutcome(fresh, None)

        harness.switcher.consume_backup_grant = gate
        direct = {}
        def direct_post(*a, **k):
            direct["called"] = True
            return oauth_mod.RefreshOutcome(None, "transient")

        monkeypatch.setattr(
            oauth_mod, "try_refresh_oauth_credentials", direct_post
        )
        verdict = eng._freshen_target("2", "b@example.com")
        assert verdict == "ok"
        assert gate_calls["args"][0] == "2"
        assert "called" not in direct, "freshen must not POST outside the gate"

    def test_unreadable_session_record_does_not_spend_the_backup_grant(
        self, temp_home
    ):
        """``live_session_pids_for`` is scan-shaped: an unreadable session
        record contributes no PID, so it reads as "no live session" here --
        but not knowing is not the same as knowing nothing is live, and a
        live claude may already have rotated past the stored backup grant.
        The freshen must not spend it while a session record cannot be read."""
        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)  # near-expiry
        session_dir = harness.switcher._session_dir("2", "b@example.com")
        (session_dir / "sessions").mkdir(parents=True)
        (session_dir / "sessions" / "s1.json").write_text(
            "{ not json", encoding="utf-8"
        )
        with patch.object(
            harness.switcher, "consume_backup_grant"
        ) as gate:
            status = harness.engine._freshen_target("2", "b@example.com")
        assert not gate.called, (
            f"unreadable session record -> backup grant spent; status={status!r}"
        )

    def test_unreadable_session_record_skip_names_the_slot_and_record(
        self, temp_home, caplog
    ):
        """The fail-closed skip above is silent otherwise: nothing names the
        slot or the stuck record, so an account can sit out of the fleet
        forever with no lead to a human. The diagnostic must name both --
        and must be VISIBLE on the daemon's default run, which is INFO
        (logging_config.setup_logging with debug=False), not only under a
        caplog level forced down to DEBUG."""
        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)  # near-expiry
        session_dir = harness.switcher._session_dir("2", "b@example.com")
        (session_dir / "sessions").mkdir(parents=True)
        (session_dir / "sessions" / "s1.json").write_text(
            "{ not json", encoding="utf-8"
        )
        with caplog.at_level(logging.INFO, logger="claude-swap"):
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "skip-live-session"
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "2" in m and "b@example.com" in m and str(session_dir / "sessions") in m
            for m in messages
        ), f"skip left no diagnostic naming the slot and the record: {messages}"

    def test_control_readable_live_session_still_skips(self, temp_home):
        """The control: a readable record with a genuinely live pid must
        still stop the freshen. Drives the real predicate end to end (a
        session record naming this test process's own pid, so
        ``scan_live_sessions`` reads it as live) rather than patching a pid
        helper in isolation."""
        harness = EngineHarness(temp_home)
        harness.seed(2, "b@example.com", expires_at=1)  # near-expiry
        session_dir = harness.switcher._session_dir("2", "b@example.com")
        (session_dir / "sessions").mkdir(parents=True)
        (session_dir / "sessions" / "s1.json").write_text(
            json.dumps({"pid": os.getpid()}), encoding="utf-8"
        )
        with patch.object(harness.switcher, "consume_backup_grant") as gate:
            status = harness.engine._freshen_target("2", "b@example.com")
        assert status == "skip-live-session"
        assert not gate.called


class TestDisabledActiveAccount:
    """A DISABLED account the engine is sitting on must be left at once.

    `set_account_disabled`'s own docstring already promises it: "the
    auto-switch engine ... skip[s] disabled slots".
    `switchable_account_numbers()` honours that for CANDIDATES; nothing
    applies it to `current`. Reported and measured: a disabled, metered account
    with no 5h/7d window held the active slot while the engine reported
    `active-usage-unknown 1/3 before failover`, and it kept being billed for as
    long as it sat there. `autoswitch.py` contains ZERO references to `disabled`
    (control: switcher.py 36, cli.py 3, so the zero is a real absence rather
    than a broken grep).
    """

    def test_disabled_active_leaves_even_when_its_usage_reads_low(self, harness):
        """The case no gate can reach: the row reads FINE and reads LOW.

        `unhealthy_ticks` cannot help here — nothing is unhealthy. The engine
        reports below-threshold and parks on a slot the user withdrew from
        rotation, indefinitely.
        """
        harness.switcher.set_account_disabled("1", True)
        outcome = harness.tick_with_usage({
            "1": _usage(50), "2": _usage(40), "3": _usage(10),
        })
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert outcome is TickOutcome.SWITCHED, (
            f"parked on a disabled active; no-switch reasons={reasons}"
        )
        assert harness.active_number() == 3, "must land on the best candidate"

    def test_disabled_active_does_not_route_through_the_transient_gate(self, harness):
        """The measured acct7 shape: disabled AND no readable window.

        `unhealthy_ticks` is for TRANSIENT unreadability (network, lock
        contention, a failed refresh). `disabled` is a deterministic fact read
        from our own sequence.json, and an account with no quota window is
        unreadable permanently — so the 3-tick wait is guaranteed waste. At the
        TUI's measured ~5-minute cadence that is ~15 minutes of spending an
        account the user asked auto not to use.
        """
        harness.switcher.set_account_disabled("1", True)
        outcome = harness.tick_with_usage({
            "1": None, "2": _usage(40), "3": _usage(10),
        })
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert "active-usage-unknown" not in reasons, (
            f"disabled must not spend the transient gate; reasons={reasons}"
        )
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_control_an_ENABLED_active_still_obeys_the_threshold(self, harness):
        """CONTROL. Without it, a fix that switches on every tick would pass
        both tests above and break the whole policy."""
        outcome = harness.tick_with_usage({
            "1": _usage(50), "2": _usage(40), "3": _usage(10),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1


class TestDisableMessageMatchesTheNewBehaviour:
    """`cswap disable` must not promise a contract the engine breaks.

    Without `disabled-active`, "it
    stays live until you switch away; it just won't be an automatic switch
    target" is accurate; with it, that is a promise the engine breaks on its next
    tick. A message that describes behaviour the code does not have is worse
    than no message: it is why auto looks broken.
    """

    def test_disabling_the_active_slot_does_not_promise_it_stays(
        self, harness, capsys
    ):
        harness.switcher.set_account_disabled("1", True)
        out = capsys.readouterr().out
        # The contract, not a substring. "stays live until you switch away" is
        # still TRUE with no engine running, and saying so is useful; the
        # defect would be stating it UNCONDITIONALLY, which its distinctive
        # tail is the marker for. Forbidding the
        # phrase outright would fail a message that is correct.
        assert "it just won't be an automatic switch target" not in out, (
            "still the unconditional promise:\n" + out
        )
        assert "disabled-active" in out, (
            "the active case must name the trigger that will move off it:\n" + out
        )
        assert "next tick" in out, (
            "must say WHEN, or 'auto will move' reads as someday:\n" + out
        )

    def test_control_disabling_a_NON_active_slot_says_nothing_about_moving(
        self, harness, capsys
    ):
        """CONTROL: the notice is scoped to the ACTIVE slot. Without this, a
        message printed unconditionally would satisfy the test above."""
        harness.switcher.set_account_disabled("2", True)
        out = capsys.readouterr().out
        assert "Disabled Account-2" in out
        assert "active account" not in out, out


class TestDisabledActiveGateCollectorAndTrigger:
    """Three paths `disabled-active` has to reach.

    Each is the kind of gap that
    survives a green suite: an API-key gate returning before the branch, an
    escalation collector not told about the trigger, and a trigger
    STRING (the whole load-bearing argument for a new name) pinned by
    nothing at all.
    """

    @staticmethod
    def _mark_api_key(harness, num: int) -> None:
        data = harness.switcher._get_sequence_data()
        data["accounts"][str(num)]["kind"] = "api_key"
        harness.switcher._write_json(harness.switcher.sequence_file, data)

    def test_a_disabled_API_KEY_active_is_left_too(self, harness):
        """The API-key gate returns NO_ACTION BEFORE the disabled branch.

        `include_api_key_accounts` governs whether an API-key account may be a
        switch TARGET. It must not govern whether the engine may LEAVE one —
        and `cswap disable` has just promised the user it will.
        """
        self._mark_api_key(harness, 1)
        harness.switcher.set_account_disabled("1", True)
        outcome = harness.tick_with_usage({
            "1": None, "2": _usage(40), "3": _usage(10),
        })
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert "active-api-key" not in reasons, (
            f"stranded on a disabled API-key active; reasons={reasons}"
        )
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_control_an_ENABLED_api_key_active_is_still_left_alone(self, harness):
        """CONTROL. The API-key gate must keep working for enabled accounts —
        without this, deleting the gate entirely would pass the test above."""
        self._mark_api_key(harness, 1)
        outcome = harness.tick_with_usage({
            "1": None, "2": _usage(40), "3": _usage(10),
        })
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["active-api-key"]
        assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1

    def test_it_escalates_the_candidate_fetch_before_choosing(self, harness):
        """`disabled-active` must not decide on a stale candidate snapshot.

        The module documents the invariant at `_collect_scheduled_usage`:
        at-limit, proactive and ordinary failover "never run on the
        pre-escalation snapshot — those triggers imply the escalation
        condition". `escalate` keys only on the ACTIVE row's headroom, so a
        disabled active reading comfortably below the band satisfies neither
        leg and the switch is decided on candidate data up to
        CANDIDATE_MAX_INTERVAL_S old. Measured: it switched
        onto an account that was never fetched that tick.
        """
        harness.switcher.set_account_disabled("1", True)
        fetch_sets: list[set] = []
        entries = {
            n: _entry_for(v, harness.clock.now)
            for n, v in {"1": _usage(50), "2": _usage(40), "3": _usage(10)}.items()
        }

        def spying(*args, **kwargs):
            # Record what the tick ASKED to refresh, then answer with the canned
            # rows. Wrapping the real collector does not work: it has no
            # network here, so it fails BLOCKED on "fetch failed", i.e. for the
            # wrong reason entirely.
            fetch_sets.append(set(kwargs.get("fetch") or ()))
            return entries

        with patch.object(
            harness.switcher, "usage_entries_by_account", side_effect=spying
        ):
            outcome = harness.engine.tick()

        every = set().union(*fetch_sets) if fetch_sets else set()
        assert "3" in every, (
            "chose a candidate it never refreshed this tick; "
            f"fetch sets were {fetch_sets}"
        )
        assert outcome is TickOutcome.SWITCHED

    def test_overloaded_escalates_the_candidate_fetch_before_choosing(
        self, harness, tmp_path, monkeypatch
    ):
        """Same hazard as `disabled-active` above, for `overloaded`.

        `escalate` keyed only on the active row's headroom, so an
        `overloaded` tick firing while the active reads comfortably below
        the escalation band (no other leg satisfied) chose among candidate
        rows up to CANDIDATE_MAX_INTERVAL_S old -- an account this tick
        never fetched.
        """
        trace = tmp_path / "trace.log"
        trace.write_bytes(b"")  # armed, empty -- the first tick's baseline
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace)
        harness.engine.settings = replace(harness.engine.settings, strategy="best")

        entries = {
            n: _entry_for(v, harness.clock.now)
            for n, v in {
                "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
            }.items()
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ):
            outcome = harness.engine.tick()
        assert outcome is TickOutcome.NO_ACTION  # baseline tick, arms the trace

        trace.write_bytes(
            b"".join(_trace_line(s) for s in [529, 529, 529, 200, 200])
        )
        fetch_sets: list[set] = []

        def spying(*args, **kwargs):
            fetch_sets.append(set(kwargs.get("fetch") or ()))
            return entries

        with patch.object(
            harness.switcher, "usage_entries_by_account", side_effect=spying
        ):
            outcome = harness.engine.tick()

        every = set().union(*fetch_sets) if fetch_sets else set()
        assert "3" in every, (
            "an 'overloaded' escape chose a candidate it never refreshed "
            f"this tick; fetch sets were {fetch_sets}"
        )
        assert outcome is TickOutcome.SWITCHED

    def test_a_readable_disabled_active_clears_the_network_line_flag(
        self, harness
    ):
        """The disabled arm outranks the readable-headroom arm that clears
        `_network_outage_logged`, so it must clear it too."""
        harness.engine._network_outage_logged = True
        harness.switcher.set_account_disabled("1", True)
        harness.tick_with_usage({
            "1": _usage(50), "2": _usage(40), "3": _usage(10),
        })
        assert harness.engine._network_outage_logged is False

    def test_a_readable_overloaded_active_clears_the_network_line_flag(
        self, harness, tmp_path, monkeypatch
    ):
        """Same gap as the disabled arm, for `overloaded`."""
        trace = tmp_path / "trace.log"
        trace.write_bytes(b"")
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace)
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        entries = {
            n: _entry_for(v, harness.clock.now)
            for n, v in {
                "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
            }.items()
        }
        with patch.object(
            harness.switcher, "usage_entries_by_account", return_value=entries
        ):
            harness.engine.tick()               # baseline tick, arms the trace
            harness.engine._network_outage_logged = True
            trace.write_bytes(
                b"".join(_trace_line(s) for s in [529, 529, 529, 200, 200])
            )
            harness.engine.tick()
        assert [e.trigger for e in harness.events if e.kind == "switch"] == [
            "overloaded"
        ]
        assert harness.engine._network_outage_logged is False

    def test_the_trigger_string_itself_is_pinned(self, harness):
        """The trigger's name is a contract, so it is asserted by value.

        The name is load-bearing precisely because of what it is NOT in: every
        downstream gate keys on `trigger in ("proactive", "consume-first")`, and
        "at-limit" would re-enter tuples the design says it must stay out of.
        The CLI notice also tells the user to look for this exact string, so the
        two can desynchronise silently.
        """
        harness.switcher.set_account_disabled("1", True)
        harness.tick_with_usage({
            "1": _usage(50), "2": _usage(40), "3": _usage(10),
        })
        switches = [e for e in harness.events if e.kind == "switch"]
        assert [e.trigger for e in switches] == ["disabled-active"]
        assert harness.state()["leftTrigger"] == "disabled-active"


class TestReEnableIsNotBarredByTheNoReturnBar:
    """Re-enabling a slot the engine left must let it come back.

    The COMMON shapes, outside the band. A narrow band is the exception:
    see `TestDisabledActiveDepartureDoesNotBarTheReEnabledSlot` for the band
    (active_h 7..10, a peer inside a window at most 4 points wide above the
    hysteresis line, no usable resets_at: 8 of 160 swept shapes).
    These four shapes sit outside it and release without the band rule; they are
    kept because measuring only these four shapes would suggest the band
    defect is unreproducible.

    The premise is real: `disabled-active` departing an unreadable active
    persists ``leftHeadroom: null, leftRecoveryAt: null, leftTrigger:
    "disabled-active"``, and `_left_account_recovered` keys
    `is_failover_snapshot` on ``left_trigger == "failover"`` — False here — so a
    null-baseline record is read on the ordinary legs. Sweeping
    `_left_account_recovered` in isolation over 324 fleet shapes finds 84 (26%)
    where that fork changes the answer, which looks like a stranded engine.

    Measured end to end through `tick()`, these shapes do not strand: the bar is
    consulted (`_left_account_recovered` runs) and returns True on each,
    including the mediocre-peer and 99%-active ones — the latter has
    ``active_h=1``, where the band is empty. Four passing shapes were never
    evidence that no stranding exists, only that they were the wrong four.

    The reason it is right that it releases: the bar stops ping-ponging back to
    an account left for a QUOTA reason. This departure was a POLICY one, and the
    slot cannot be a candidate again until the user re-enables it — which is
    itself the signal that they want it back.
    """

    def test_a_re_enabled_account_is_reachable_again(self, harness):
        harness.switcher.set_account_disabled("1", True)
        first = harness.tick_with_usage({
            "1": None, "2": _usage(95), "3": _usage(40),
        })
        assert first is TickOutcome.SWITCHED
        assert harness.active_number() == 3
        st = harness.state()
        assert st["leftTrigger"] == "disabled-active"
        assert st["leftHeadroom"] is None, "the null baseline is the whole point"

        harness.switcher.set_account_disabled("1", False)
        harness.clock.advance(3600)          # past any cooldown
        second = harness.tick_with_usage({
            "1": _usage(5), "2": _usage(95), "3": _usage(95),
        })
        assert second is TickOutcome.SWITCHED, (
            "stranded: the no-return bar held against a slot the user "
            f"explicitly re-enabled. events={harness.kinds()}"
        )
        assert harness.active_number() == 1

    def test_control_a_FAILOVER_departure_still_obeys_its_own_legs(self, harness):
        """CONTROL. The release must be scoped to `disabled-active`; a real
        failover snapshot keeps the behaviour it already had, so this cannot be
        fixed by disabling the bar wholesale."""
        harness.tick_with_usage({"1": None, "2": _usage(40), "3": _usage(10)})
        harness.tick_with_usage({"1": None, "2": _usage(40), "3": _usage(10)})
        out = harness.tick_with_usage({"1": None, "2": _usage(40), "3": _usage(10)})
        assert out is TickOutcome.SWITCHED
        assert harness.state()["leftTrigger"] == "failover"


class TestDisabledActiveDepartureDoesNotBarTheReEnabledSlot:
    """The narrow band where the null-baseline snapshot really does strand.

    A `disabled-active` departure off an unreadable active persists
    ``leftHeadroom: null, leftRecoveryAt: null``. `_left_account_recovered`
    keys `is_failover_snapshot` on ``left_trigger == "failover"``, so this
    record runs the ORDINARY legs — which the code says are "only reached once
    a real baseline is confirmed to exist". There is none, so the headroom leg
    is skipped by its isinstance guard and the recovery leg compares against
    `inf`; the bar holds.

    It needs six things at once, which is why a first sweep of four shapes
    missed it entirely: null-baseline departure, re-enable, a proactive tick,
    ``active_h >= 7``, a peer inside a window at most 4 points wide above the
    hysteresis line, and that peer reporting a pct with NO usable ``resets_at``
    (any usable reset releases via the recovery leg instead). Measured: 8 of
    160 swept shapes fork on the bar, at
    ``active_h=7 peer=17 | 8/19 | 9/19,20,21 | 10/20,21,23``.

    Rare, but deterministic — and re-enabling a slot is the user saying they
    want it back, which is the one moment a bar against it is plainly wrong.
    """

    def test_the_re_enabled_slot_is_reachable_inside_the_band(self, harness):
        harness.switcher.set_account_disabled("1", True)
        first = harness.tick_with_usage({
            "1": None, "2": _usage(95), "3": _usage(10),
        })
        # Guard the instrument before trusting the verdict: a sweep of this
        # shape that skips it reported 160/160 "stranded" with the active never
        # having moved, which is impossible.
        assert first is TickOutcome.SWITCHED and harness.active_number() == 3, (
            "t1 instrument broken — the departure never happened"
        )
        st = harness.state()
        assert st["leftTrigger"] == "disabled-active"
        assert st["leftHeadroom"] is None and st["leftRecoveryAt"] is None

        harness.switcher.set_account_disabled("1", False)
        harness.clock.advance(10_000)
        second = harness.tick_with_usage({
            "1": _usage(80),   # peer_h = 20
            "2": _usage(99),   # h = 1, unusable
            "3": _usage(91),   # active_h = 9 -> proactive
        })
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert second is TickOutcome.SWITCHED, (
            f"barred from a slot the user re-enabled; reasons={reasons}"
        )
        assert harness.active_number() == 1

    def test_control_the_bar_still_holds_for_a_NON_reenabled_barred_slot(
        self, harness
    ):
        """CONTROL. Releasing on `disabled-active` must not release the bar
        generally — an ordinary proactive departure keeps its own legs, so this
        cannot be fixed by returning True unconditionally."""
        first = harness.tick_with_usage({
            "1": _usage(95), "2": _usage(1), "3": _usage(99),
        })
        assert first is TickOutcome.SWITCHED
        assert harness.state()["leftTrigger"] == "proactive"
        assert harness.state()["leftHeadroom"] is not None, (
            "an ordinary departure must record a real baseline"
        )


class TestDecisionLog:
    """Why a tick switched or did not — opt-in, one writer, its own file."""

    def test_off_by_default(self, harness):
        assert harness.settings.decision_log is False
        harness.engine._emit(NoSwitchEvent(reason="cooldown", detail="held"))
        assert not (
            harness.switcher.backup_dir / "autoswitch-decisions.log"
        ).exists()

    def test_on_writes_beside_claude_swap_log_and_nowhere_else(
        self, temp_home, caplog
    ):
        h = EngineHarness(temp_home, decision_log=True)
        ev = NoSwitchEvent(reason="cooldown", detail="held")

        with caplog.at_level(logging.DEBUG):
            h.engine._emit(ev)

        line = (h.switcher.backup_dir / "autoswitch-decisions.log").read_text()
        # UTC, from `event.ts`: the file exists to be joined against the usage
        # cache, and `%(asctime)s` is naive LOCAL.
        assert line.startswith(f"{ev.ts} "), f"want {ev.ts!r}, got {line[:40]!r}"
        assert "cooldown" in line
        # No parent, so nothing reaches the root chain -- swapping the direct
        # `Logger(...)` back to `getLogger` would spill every tick into
        # claude-swap.log, and this is what says so.
        assert "cooldown" not in caplog.text

    def test_the_writer_follows_the_LIVE_lock(self, temp_home):
        # Only the holder writes, and the gate is read live: a demoted engine
        # is silent, a stopped one goes silent, and one PROMOTED on a later
        # tick starts. Through `_retry_live_promotion`, the real path:
        # driving the bind hook directly would survive deleting
        # its call site.
        h = EngineHarness(temp_home, decision_log=True)
        log = h.switcher.backup_dir / "autoswitch-decisions.log"
        demoted = h._make_engine(dry_run=True)

        demoted._emit(NoSwitchEvent(reason="demoted", detail=""))
        h.engine.stop()
        h.engine._emit(NoSwitchEvent(reason="stopped", detail=""))
        written = log.read_text().splitlines()
        assert len(written) == 1 and "auto off:" in written[0], (
            "only the LIVE holder writes, and its stop is its last line"
        )

        demoted.demoted_from_live = True
        demoted._retry_live_promotion()
        assert demoted.dry_run is False, "the promotion itself did not happen"
        demoted._emit(NoSwitchEvent(reason="promoted", detail=""))

        assert "promoted" in log.read_text()

    @pytest.mark.parametrize(
        "decision_log, dry_run, in_flight, want",
        [
            (True, False, False, 1),
            # A stop landing mid-switch defers its release and a second one
            # finishes it: the re-entry sees `dry_run` already True.
            (True, False, True, 1),
            (False, False, False, 0),
            (True, True, False, 0),
        ],
    )
    def test_stopping_a_LIVE_engine_writes_one_auto_off_line(
        self, temp_home, decision_log, dry_run, in_flight, want
    ):
        h = EngineHarness(temp_home, decision_log=decision_log)
        engine = h._make_engine(dry_run=True) if dry_run else h.engine
        if in_flight:
            engine._tick_thread_id = threading.get_ident()
            engine._switch_in_flight = True

        engine.stop("view closed")
        engine._switch_in_flight = False
        engine.stop("again")

        log = h.switcher.backup_dir / "autoswitch-decisions.log"
        lines = log.read_text().splitlines() if log.exists() else []
        assert len(lines) == want, lines
        if want:
            assert re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ auto off: view closed", lines[0]
            ), lines[0]


class TestABrokenPipeEndsTheLoopInsteadOfOrphaningIt:
    """`_emit` swallows everything a consumer raises, and for `--once` that is
    right: `cswap auto --once --json | head -1` must keep its 0/1/2/3 exit
    contract when the pipe closes rather than turn into a traceback.

    In LOOP mode the same swallow removes the only thing that would stop the
    process. `head` exits after one line, Python ignores SIGPIPE, and every
    later print raises -- so the engine keeps ticking, keeps switching accounts
    and keeps holding `.auto-live.lock`, which also demotes any TUI opened
    afterwards. Nothing reaches a terminal.

    THE DISCRIMINATOR IS THE MODE, NOT THE EXCEPTION, and `_emit` cannot see
    the mode. So it records, and `run_loop` -- which `--once` never enters --
    is what stops.
    """

    @staticmethod
    def _no_waiting(engine, monkeypatch):
        """The loop's own sleep is not the subject, and waiting it out is how
        this case took two minutes and a mutant took four hundred seconds --
        the very hang it is testing for. Wake immediately; the return value is
        what the assertion reads.
        """
        monkeypatch.setattr(engine._wake, "wait", lambda _t=None: True)

    @pytest.mark.usefixtures("no_usage_fetch")
    def test_a_broken_pipe_ends_the_loop(self, harness, monkeypatch):
        engine = harness.engine
        self._no_waiting(engine, monkeypatch)
        engine.on_event = lambda ev: (_ for _ in ()).throw(
            BrokenPipeError(32, "Broken pipe")
        )
        assert engine.run_loop() == 0
        assert engine._consumer_gone is True

    @pytest.mark.usefixtures("no_usage_fetch")
    def test_a_broken_pipe_drops_the_live_lock(self, harness, monkeypatch):
        """The process outlives the loop with nothing left to release it.
        A dead engine holding LIVE blocks every later
        promotion, so the exit itself must drop `.auto-live.lock`."""
        engine = harness.engine
        self._no_waiting(engine, monkeypatch)
        assert engine._live_lock is not None, "premise: this engine is LIVE"
        engine.on_event = lambda ev: (_ for _ in ()).throw(
            BrokenPipeError(32, "Broken pipe")
        )
        assert engine.run_loop() == 0
        assert engine._live_lock is None

    def test_a_broken_pipe_exit_marks_the_engine_off_before_announcing_it(
        self, temp_home, monkeypatch
    ):
        """An exit that is not a `stop()` leaves a dead engine all the same:
        `autoview` badges from `not engine.dry_run` and redraws on the very
        event the exit emits, so the flip must land BEFORE that event. The
        decision log still says `error: engine stopped: <reason>` and nothing
        else: `auto off:` is `stop()`'s line, the owner's switch, and the
        verify and autoswitch watchers read an engine crash by the error line
        and the owner's switch by `auto off:`."""
        h = EngineHarness(temp_home, decision_log=True)
        engine = h.engine
        self._no_waiting(engine, monkeypatch)
        assert engine._live_lock is not None, "premise: this engine is LIVE"
        at_announce: list[bool] = []

        def on_event(ev):
            if isinstance(ev, ErrorEvent) and ev.message.startswith("engine stopped:"):
                at_announce.append(engine.dry_run)
            raise BrokenPipeError(32, "Broken pipe")

        engine.on_event = on_event
        assert engine.run_loop() == 0

        lines = (h.switcher.backup_dir / "autoswitch-decisions.log").read_text().splitlines()
        stopped = [ln for ln in lines if "error: engine stopped:" in ln]
        assert engine.dry_run is True
        assert len(stopped) == 1 and stopped[0].endswith(
            " error: engine stopped: consumer gone"
        )
        assert [ln for ln in lines if "auto off" in ln] == []
        assert engine._live_lock is None
        assert at_announce == [True], "the exit event reached the badge as LIVE"

    def test_an_epipe_oserror_is_the_same_exception(self):
        """Not a second path -- a PREMISE, and it is why the check is one
        isinstance. `OSError(EPIPE, ...)` constructs a BrokenPipeError: Python
        maps the errno to the subclass. A second clause reading `.errno` was
        dead code, and the case that "covered" it was re-measuring the first.
        """
        import errno as _errno

        assert isinstance(OSError(_errno.EPIPE, "Broken pipe"), BrokenPipeError)
        assert not isinstance(OSError(_errno.ENOSPC, "No space"), BrokenPipeError)

    def test_an_unrelated_consumer_error_does_not_end_it(self, harness):
        """THE CONTROL. Stopping on any consumer error would turn a TUI
        callback bug into a dead auto-switch engine, which is what the swallow
        exists to prevent. Asserted on the FLAG, because ending the loop here
        needs `stop()` and that would pass either way."""
        engine = harness.engine
        engine.on_event = lambda ev: (_ for _ in ()).throw(ValueError("a bug"))
        engine._emit(ConfigWarningEvent(message="x"))
        assert engine._consumer_gone is False

    def test_a_full_disk_in_a_consumer_does_not_end_it(self, harness):
        """The narrowing keys on the broken pipe, not on OSError at large."""
        import errno as _errno

        engine = harness.engine
        engine.on_event = lambda ev: (_ for _ in ()).throw(
            OSError(_errno.ENOSPC, "No space left")
        )
        engine._emit(ConfigWarningEvent(message="x"))
        assert engine._consumer_gone is False


class TestAClosedPipeDoesNotOutlastItsOwnSleep:
    """The flag is read at the TOP of the loop, so the sleep it is set in runs
    to completion first — up to `MAX_SLEEP_S` holding `.auto-live.lock`.

    Measured without `_emit` setting `_wake`: the loop sleeps 54s after the consumer is gone,
    and a rival engine started in that window cannot acquire LIVE. That is
    the harm the broken-pipe class above describes, arriving one sleep
    later instead of never.
    """

    @pytest.mark.usefixtures("no_usage_fetch")
    def test_the_loop_stops_within_the_tick_the_pipe_died_in(
        self, harness, monkeypatch
    ):
        engine = harness.engine
        slept: list[float] = []

        real_wait = engine._wake.wait

        def recording_wait(timeout=None):
            # FAITHFUL TO `Event.wait`: a wait that returns because the event
            # is SET is not a sleep. Replacing it outright makes `set()`
            # unobservable, and the case then fails on a fixed engine --
            # measured, it did.
            if engine._wake.is_set():
                return real_wait(0)
            slept.append(timeout or 0.0)
            return real_wait(0)

        monkeypatch.setattr(engine._wake, "wait", recording_wait)
        engine.on_event = lambda ev: (_ for _ in ()).throw(BrokenPipeError())

        assert engine.run_loop() == 0
        assert engine._consumer_gone is True
        assert slept == [] or max(slept) == 0.0, (
            f"the loop slept {max(slept):.1f}s after the consumer was gone, "
            "holding the LIVE lock for a window a rival engine is demoted in"
        )


class TestTheAtLimitEscapeDoesNotLandOnASliver:
    """Upstream issue: the escape landed on 2 points and stranded the fleet.

    At-limit skips the healthy-landing gate deliberately -- a blocked account
    is worth leaving for a working one -- so the only test a candidate faces
    is `h > 0` and the key falls through to `-h`. When NOTHING is working that
    picks whoever holds the largest sliver, which is routinely an account
    bound by its WEEKLY window with days to run, while the account being left
    was bound only by a five-hour window minutes from resetting.

    Reported tick: four accounts, threshold 95, active on 4 at its 5-hour
    limit with 40 minutes to go; peers at 0, 0 and 2 points, the 2-point one
    at 98% weekly with four days to run. The engine moved there, reported
    `all-exhausted` two minutes later, and named the active's own 40-minute
    reset as `earliestResetAt` -- it had the answer in hand and had already
    moved off it.

    `all_above` is the state where the recovery ranking exists, and it was
    scoped to the proactive triggers only. Failover stays out: there the
    active is dead or unreadable, and its reset is not a quota fact anyone can
    wait for.
    """

    def _args(self, harness, **over):
        from claude_swap.settings import AutoSwitchSettings

        now = harness.clock.now
        args = dict(
            trigger="at-limit",
            consume_first=False,
            no_return=None,
            oauth_candidates=["1", "2", "3"],
            usage={
                # The active: 5-hour window at its limit, back in 40 minutes.
                "4": _usage7(100.0, 40.0),
                "1": _usage7(100.0, 95.0),
                "2": _usage7(100.0, 100.0),
                # The sliver: 2 points, and they are on a WEEKLY window that
                # does not return for four days.
                "3": _usage7(1.0, 98.0, _iso_at(now + 4 * 86400)),
            },
            headroom={"1": 0.0, "2": 0.0, "3": 2.0, "4": 0.0},
            current="4",
            active_headroom=0.0,
            settings=AutoSwitchSettings(threshold=95.0),
            now=now,
        )
        args["usage"]["4"]["five_hour"]["resets_at"] = _iso_at(now + 40 * 60)
        args.update(over)
        return args

    def test_the_sliver_does_not_win_when_it_comes_back_last(self, harness):
        ordered, any_known, _, _ = harness.engine._rank_candidates(
            **self._args(harness)
        )
        assert any_known, "premise: the rows were unreadable, so nothing ranked"
        assert list(ordered) == [], (
            f"the escape chose {list(ordered)} — account 3 holds 2 points on a "
            "weekly window four days out, and the account being left is back "
            "in forty minutes. Landing there costs the fleet those four days"
        )

    def test_a_peer_back_sooner_than_the_active_still_wins(self, harness):
        """THE OVER-CORRECTION GUARD. Same shape, with the sliver's binding
        window resetting BEFORE the active's, so the move is the right one.

        It does NOT discriminate the fix: `-h` picks account 3 here too,
        because it is the only candidate with any headroom at all. What it
        catches is a gate that refuses every candidate once `all_above` holds
        -- which is what a fix one clause wider than this one produces, and
        the case above cannot see it."""
        now = harness.clock.now
        args = self._args(harness)
        args["usage"]["3"] = _usage7(1.0, 98.0, _iso_at(now + 5 * 60))
        ordered, _, _, _ = harness.engine._rank_candidates(**args)
        assert list(ordered) == ["3"], (
            f"got {list(ordered)} — account 3 is back in five minutes against "
            "the active's forty, which is the move the escape exists to make"
        )

    def test_no_knowable_reset_anywhere_still_lets_the_escape_escape(
        self, harness
    ):
        """`_binding_recovery_ts` answers `inf` for unknown AND for already
        past, so a fleet whose rows have gone stale makes every recovery
        `inf`. `inf >= inf - RECOVERY_HYSTERESIS_S` is True for every
        candidate, and the escape then refuses every landing FOREVER -- there
        is no state change that can clear it.

        The recovery axis needs a knowable return time for the account we are
        LEAVING. Without one there is nothing to rank against, and headroom is
        the only question left, which is what the escape did before.
        """
        args = self._args(harness)
        for u in args["usage"].values():
            for w in u.values():
                w.pop("resets_at", None)
        ordered, _, _, _ = harness.engine._rank_candidates(**args)
        assert list(ordered) == ["3"], (
            f"the escape chose {list(ordered)} — no window in the fleet says "
            "when anything comes back, so waiting for the active is waiting "
            "for a moment nothing can name"
        )

    def test_slivers_that_both_pass_the_wait_are_taken_soonest_return_first(
        self, harness
    ):
        """The wait is the gate; once two slivers pass it, the one that comes
        back first is the answer, not the one holding more.

        Active at its limit for five hours; peer 1 spent but back in ten
        minutes; peer 2 holding 2.5 points for the next four hours. Both beat
        the active's return by more than the hysteresis, so both pass. Ranking
        them by room lands on peer 2: about twenty-five minutes of work, then
        every session pinned on its wall for hours. Below SPENT_HEADROOM_PCT a
        headroom edge is under two poll intervals, so "who returns first" is
        the only question left (peer 1 is the pick).
        """
        now = harness.clock.now
        args = self._args(harness, oauth_candidates=["1", "2"])
        args["usage"] = {
            "4": _usage(100.0, _iso_at(now + 5 * 3600)),
            "1": _usage(100.0, _iso_at(now + 10 * 60)),
            "2": _usage(97.5, _iso_at(now + 4 * 3600)),
        }
        args["headroom"] = {"1": 0.0, "2": 2.5, "4": 0.0}
        ordered, _, _, waiting = harness.engine._rank_candidates(**args)
        assert list(ordered) == ["1", "2"], (
            f"got {list(ordered)} -- both slivers pass the wait, and peer 1 is "
            "back in ten minutes against peer 2's four hours"
        )
        assert not waiting

    def test_a_healthy_peer_is_still_taken_the_ordinary_way(self, harness):
        """The second control: this must change nothing when the fleet is not
        all above the threshold. A peer with real headroom wins on headroom,
        whatever its reset says."""
        now = harness.clock.now
        args = self._args(harness)
        args["usage"]["3"] = _usage7(1.0, 20.0, _iso_at(now + 4 * 86400))
        args["headroom"]["3"] = 80.0
        ordered, _, _, _ = harness.engine._rank_candidates(**args)
        assert list(ordered) == ["3"], (
            f"got {list(ordered)} — 80 points is a healthy landing and the "
            "escape must still take it"
        )


class TestTheDeliberateWaitNamesTheResetItIsWaitingFor:
    """The state the at-limit recovery ranking newly creates, and the outcome
    it did not have.

    An empty ranking from the escape means two different things now. Either
    nothing was viable -- keep the ordinary cadence, a candidate can turn
    viable at any moment -- or every peer holds a sliver that comes back LATER
    than the account we are on, and the engine has DECIDED to wait. Only the
    second has an end anybody can name.

    `truly_exhausted` cannot separate them: it asks whether every candidate is
    at zero, and the slivers are above zero by construction. So the wait was
    reported as `no-qualifying-candidate`, the reset-aware sleep never armed,
    and the engine polled its way through a window it had already measured.
    """

    def _tick(self, harness):
        now = harness.clock.now
        soon = _iso_at(now + 40 * 60)
        far = _iso_at(now + 4 * 86400)
        active = _usage7(100.0, 40.0)
        active["five_hour"]["resets_at"] = soon
        return harness.tick_with_usage({
            "1": active,                       # at its limit, back in 40 min
            "2": _usage7(1.0, 98.0, far),      # 2 points, weekly, 4 days out
            "3": _usage7(100.0, 100.0, far),   # nothing left at all
        })

    def test_the_wait_announces_the_reset_and_arms_the_sleep(self, harness):
        outcome = self._tick(harness)
        assert outcome is TickOutcome.BLOCKED
        assert harness.active_number() == 1, "premise: it moved, so it did not wait"
        exhausted = [e for e in harness.events if isinstance(e, AllExhaustedEvent)]
        assert exhausted, (
            "the engine held the machine for a reset it had measured and "
            "reported `no-qualifying-candidate` — the reason it waited is "
            f"nowhere in {[type(e).__name__ for e in harness.events]}"
        )
        assert exhausted[-1].earliest_reset_at is not None, (
            "the wait was announced without the moment it ends"
        )
        assert harness.engine._sleep_until_ts is not None, (
            "the reset-aware sleep never armed, so this polls the ordinary "
            "cadence for the whole window"
        )

    def test_a_deliberate_wait_is_not_reported_as_an_exhausted_fleet(
        self, harness
    ):
        """The wait's own gate proves the fleet is not exhausted.

        It is entered BECAUSE every candidate was read and one still holds
        quota, and then said "all accounts exhausted" to the panel, the JSON
        payload and the decision log.
        """
        outcome = self._tick(harness)
        assert outcome is TickOutcome.BLOCKED
        exhausted = [e for e in harness.events if isinstance(e, AllExhaustedEvent)]
        assert exhausted, "premise: no wait was announced, so there is nothing to judge"
        ev = exhausted[-1]
        assert ev.deliberate_wait is True, (
            "the wait was reported as an exhausted fleet, contradicting the "
            "precondition that created it"
        )
        assert "exhausted" not in ev.human(), (
            f"the human line still calls this an exhausted fleet: {ev.human()!r}"
        )

    def test_the_wait_announces_the_soonest_reset_it_can_prove(self, harness):
        """A peer that CAN prove a sooner return must not lose to the active's.

        The fallback substitutes the ACTIVE account's own recovery, which is
        the one value the gate guarantees is finite -- and is not the earliest.
        Any blocked peer with a provable reset before it is discarded, while
        `human()` renders the result as "earliest reset".
        """
        harness.seed(4, "d@example.com")
        now = harness.clock.now
        # THE PEER HOLDS THE EARLIEST, or this cannot tell the announcement
        # apart from the active's own recovery — which is the fallback the
        # docstring says must lose. It is four minutes sooner, inside
        # RECOVERY_HYSTERESIS_S, so taking the wall on the account that lifts
        # first does not fire and the tick still ends BLOCKED.
        active = _usage7(100.0, 40.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 14 * 60)
        unprovable = _usage7(100.0, 100.0)
        unprovable["five_hour"]["resets_at"] = None
        unprovable["seven_day"]["resets_at"] = None
        sooner = _usage7(100.0, 40.0)
        sooner["five_hour"]["resets_at"] = _iso_at(now + 10 * 60)
        outcome = harness.tick_with_usage({
            "1": active,
            "2": _usage7(1.0, 98.0, _iso_at(now + 4 * 86400)),
            "3": unprovable,
            "4": sooner,
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = [e for e in harness.events if isinstance(e, AllExhaustedEvent)]
        assert exhausted, "premise: no wait was announced, so there is nothing to judge"
        announced = exhausted[-1].earliest_reset_at
        assert announced == _iso_at(now + 10 * 60), (
            f"announced {announced!r}, but account 4 proves it returns at "
            f"{_iso_at(now + 10 * 60)!r} -- the wait named the active's own "
            "reset over one it could prove was ninety minutes sooner"
        )

    def test_an_unprovable_peer_keeps_the_bounded_recheck(self, harness):
        """Announcing a reset is not the same as sleeping toward it.

        `_earliest_recovery`'s own contract: a blocked account whose exhausted
        windows carry no reset "could recover at any moment, so ... let the
        bounded blocked-cadence fallback re-check, rather than sleeping toward
        another account's later known reset." `_blocked_wait_long` is already
        set five lines above, so the un-armed path is NO_RESET_FALLBACK_S --
        never the ordinary cadence, which is what arming it was justified by.
        """
        now = harness.clock.now
        active = _usage7(100.0, 40.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 41 * 60)
        unprovable = _usage7(100.0, 100.0)
        unprovable["five_hour"]["resets_at"] = None
        unprovable["seven_day"]["resets_at"] = None
        outcome = harness.tick_with_usage({
            "1": active,
            "2": _usage7(1.0, 98.0, _iso_at(now + 4 * 86400)),
            "3": unprovable,
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = [e for e in harness.events if isinstance(e, AllExhaustedEvent)]
        assert exhausted, "premise: no wait was announced, so there is nothing to judge"
        assert exhausted[-1].earliest_reset_at is not None, (
            "premise: nothing was announced, so announcing and sleeping cannot "
            "be told apart here"
        )
        assert harness.engine._next_delay(outcome) == NO_RESET_FALLBACK_S, (
            "the wait slept toward a reset while a peer could return at any "
            "moment -- `_earliest_recovery` refused to answer for exactly that "
            "reason, and the fallback overrode it"
        )

    def test_an_unreadable_candidate_is_not_announced_as_an_exhausted_fleet(
        self, harness
    ):
        """The state the readability half of the gate separates, and it had
        no witness at all.

        Every readable candidate is at zero, so there is nothing to land on --
        but one row could not be read, and an unreadable row is not a measured
        account. Announcing a reset here says the fleet is exhausted when one
        of its accounts may be perfectly healthy, and arms a sleep toward a
        moment nobody chose.

        `truly_exhausted` cannot cover it: it requires every candidate
        readable, and this one is not.
        """
        now = harness.clock.now
        active = _usage7(100.0, 40.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 40 * 60)
        outcome = harness.tick_with_usage({
            "1": active,
            "2": _usage7(100.0, 100.0, _iso_at(now + 11 * 86400)),
            "3": "usage-unavailable",
        })
        assert outcome is TickOutcome.BLOCKED
        assert not [e for e in harness.events if isinstance(e, AllExhaustedEvent)], (
            "a fleet with an unreadable row was announced as exhausted — that "
            "row may be a healthy account, and nothing here has measured it"
        )
        assert harness.engine._sleep_until_ts is None, (
            "the sleep armed toward a reset chosen over an account nobody read"
        )

    def test_a_readable_peer_with_room_does_not_excuse_an_unread_one(
        self, harness
    ):
        """The sibling above passes for a reason unrelated to the unread row.

        Its only other candidate is exhausted, so the headroom clause is
        False whatever the unreadable row holds. Give ONE peer a sliver and
        that clause is satisfied by the peer while the row nobody read goes
        through with it -- a deliberate wait announced and a reset-aware sleep
        armed over an account this tick never measured. Only the readability
        conjunct stops it.

        The gate has to ask about the SAME accounts the comment names: every
        candidate readable, not merely one of them holding room.
        """
        now = harness.clock.now
        active = _usage7(100.0, 40.0)
        active["five_hour"]["resets_at"] = _iso_at(now + 40 * 60)
        outcome = harness.tick_with_usage({
            "1": active,
            "2": _usage7(1.0, 98.0, _iso_at(now + 11 * 86400)),
            "3": "usage-unavailable",
        })
        assert outcome is TickOutcome.BLOCKED
        assert not [e for e in harness.events if isinstance(e, AllExhaustedEvent)], (
            "a wait was announced while one candidate's usage was never read; "
            "the readable peer's sliver is what satisfied the gate"
        )
        assert harness.engine._sleep_until_ts is None, (
            "the sleep armed toward a reset chosen over an account nobody read"
        )
        assert harness.engine._next_delay(outcome) < NO_RESET_FALLBACK_S, (
            "the poll was slowed for a fleet one of whose rows is unmeasured"
        )

    def test_an_ordinary_hysteresis_block_keeps_the_ordinary_cadence(
        self, harness
    ):
        """THE CONTROL, and it has to reach the SAME arm.

        A proactive tick whose candidates are all READABLE and healthy but
        none clears the hysteresis margin: `ordered` is empty for a reason
        that can change on the next poll, so no reset may be announced and no
        sleep armed. An unreadable fleet does NOT test this -- `any_known` is
        False there and the tick returns at `no-comparison`, several arms
        earlier, so the widening this control exists to catch sails past it.
        Measured: with the wait widened to every empty ranking, the
        unreadable-fleet version passed and this one fails.
        """
        # The hysteresis margin gate this control exercises is "best"'s;
        # consume-first (now the default) admits any below-threshold peer
        # once the active is over threshold, so it must be pinned to keep
        # testing what it tests.
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        outcome = harness.tick_with_usage({
            "1": _usage(92),   # active, over the threshold -> proactive
            "2": _usage(88),   # healthy, but only 4 points better than active
            "3": _usage(88),
        })
        assert outcome is TickOutcome.BLOCKED
        assert not [e for e in harness.events if isinstance(e, AllExhaustedEvent)], (
            "an ordinary hysteresis block was announced as a wait with an end"
        )
        assert harness.engine._sleep_until_ts is None


class TestActiveUnknownIsNotReportedAsAnExhaustedFleet:
    """One host: the active row went blind under a live usage-
    endpoint 429 backoff (record_header_reading's now-lifted refusal,
    usage_store.py) while its last real reading held 59% headroom. Every
    candidate genuinely was spent, and the engine reported `all accounts
    exhausted` over a row nobody had actually measured as spent this tick --
    `truly_exhausted` only ever asked about the CANDIDATES.

    A usage 429 is read as `active-stale` now (#620: the active leaves only for
    a measured account and otherwise stays), so the rows here fail another way
    (`http-500`) to keep reaching the hold for an unknown active; the 429 shape
    is the last test.
    """

    def test_active_unknown_with_a_healthy_last_read_holds(self, harness):
        harness.engine.settings = replace(harness.engine.settings, unhealthy_ticks=1)
        entries = {
            "1": UsageEntry(
                last_good=_usage(41.0),  # 59% headroom, well under threshold
                fetched_at=harness.clock.now - 5000.0,
                age_s=5000.0,
                consecutive_failures=1,
                last_error="http-500",
            ),
            "2": _entry_for(_usage(100.0), harness.clock.now),
            "3": _entry_for(_usage(100.0), harness.clock.now),
        }
        outcome = harness.tick_with_entries(entries)
        assert outcome is TickOutcome.BLOCKED
        assert not [e for e in harness.events if isinstance(e, AllExhaustedEvent)], (
            "the active's own last reading held 59% headroom -- the fleet "
            "was never measured exhausted"
        )
        holds = [
            e for e in harness.events
            if isinstance(e, NoSwitchEvent) and "active usage unknown" in e.detail
        ]
        assert holds, (
            "no hold reported; events="
            f"{[type(e).__name__ for e in harness.events]}"
        )

    def test_active_unknown_under_a_weekly_line_holds_on_the_binding_window(
        self, harness
    ):
        """The hold tests the active's last read against EACH window's own
        line, not the one raw threshold: 5h 5 / 7d 93 is 93% used overall
        (over T85) but 7d sits under its W97 line, so the active is healthy
        and the tick must hold, not report an exhausted fleet."""
        harness.engine.settings = replace(
            harness.engine.settings,
            unhealthy_ticks=1, threshold=85.0, weekly_threshold=97.0,
        )
        entries = {
            "1": UsageEntry(
                last_good=_usage7(5.0, 93.0),
                fetched_at=harness.clock.now - 5000.0,
                age_s=5000.0,
                consecutive_failures=1,
                last_error="http-500",
            ),
            "2": _entry_for(_usage(100.0), harness.clock.now),
            "3": _entry_for(_usage(100.0), harness.clock.now),
        }
        outcome = harness.tick_with_entries(entries)
        assert outcome is TickOutcome.BLOCKED
        assert not [e for e in harness.events if isinstance(e, AllExhaustedEvent)], (
            "the active's last read was under its own weekly line -- the "
            "fleet was never measured exhausted"
        )
        assert any(
            isinstance(e, NoSwitchEvent) and "active usage unknown" in e.detail
            for e in harness.events
        ), [type(e).__name__ for e in harness.events]

    def test_a_known_spent_active_still_reports_all_exhausted(self, harness):
        """CONTROL: a genuinely spent (not unknown) active must be
        unaffected -- the new guard only reads on `active_headroom is None`.
        """
        outcome = harness.tick_with_usage({
            "1": _usage(100.0),
            "2": _usage(100.0),
            "3": _usage(100.0),
        })
        assert outcome is TickOutcome.BLOCKED
        exhausted = [e for e in harness.events if isinstance(e, AllExhaustedEvent)]
        assert exhausted, "premise: a genuinely spent fleet must still be reported"
        assert "all accounts exhausted" in exhausted[-1].human()

    def _blind_active_entry(self, now, age_s=5000.0):
        """A row that read http-500 last attempt, decision-unknown this tick
        (``age_s`` past ``STALE_OK_S``), holding a healthy last-good 41%
        (59% headroom)."""
        return UsageEntry(
            last_good=_usage(41.0),
            fetched_at=now - age_s,
            age_s=age_s,
            consecutive_failures=1,
            last_error="http-500",
        )

    def _assert_still_reports_all_exhausted(self, harness, message):
        exhausted = [e for e in harness.events if isinstance(e, AllExhaustedEvent)]
        assert exhausted, message
        assert not any(
            isinstance(e, NoSwitchEvent) and "active usage unknown" in (e.detail or "")
            for e in harness.events
        )

    def test_hold_arms_the_same_wait_as_all_exhausted(self, harness):
        """The hold must be armed AT the all-exhausted emit point, after
        `_blocked_wait_long`/`_sleep_until_ts` are set -- so a hold tick sleeps
        exactly as long as the all-exhausted tick it replaces, instead of
        dropping to the ordinary ~60s cadence (`_next_delay`, autoswitch.py).
        """
        harness.engine.settings = replace(harness.engine.settings, unhealthy_ticks=1)
        now = harness.clock.now
        entries = {
            "1": self._blind_active_entry(now),
            "2": UsageEntry(
                last_good=_usage(100.0, "2026-07-03T10:57:00Z"),
                fetched_at=now, age_s=0.0,
            ),
            "3": UsageEntry(
                last_good=_usage(100.0, "2026-07-03T12:00:00Z"),
                fetched_at=now, age_s=0.0,
            ),
        }
        outcome = harness.tick_with_entries(entries)
        assert outcome is TickOutcome.BLOCKED
        holds = [
            e for e in harness.events
            if isinstance(e, NoSwitchEvent) and "active usage unknown" in (e.detail or "")
        ]
        assert holds, [type(e).__name__ for e in harness.events]
        assert harness.engine._blocked_wait_long is True
        from datetime import datetime, timezone
        expected = (
            datetime.fromisoformat("2026-07-03T10:57:00+00:00").timestamp()
            + poll_policy.RESET_SLACK_S
        )
        assert harness.engine._sleep_until_ts == pytest.approx(expected), (
            "the hold must arm the same reset-aware sleep the all-exhausted "
            f"case would have: {harness.engine._sleep_until_ts}"
        )
        delay = harness.engine._next_delay(outcome)
        assert delay > 2 * harness.settings.interval_seconds, (
            f"delay={delay}: dropped to the ordinary cadence instead of "
            "sleeping toward the earliest candidate reset"
        )

    def test_a_merely_unreadable_candidate_is_not_reported_as_a_hold(self, harness):
        """A hold checked BEFORE the no-qualifying-
        candidate return would also swallow that reason whenever a
        CANDIDATE is merely unreadable (not exhausted) this tick, on an
        active that is itself blind with a healthy last read. The
        check sits past that return, so this state is
        `no-qualifying-candidate`, never a "holding" line about the active.
        """
        harness.engine.settings = replace(harness.engine.settings, unhealthy_ticks=1)
        now = harness.clock.now
        entries = {
            "1": self._blind_active_entry(now),
            "2": UsageEntry(),  # unreadable this tick, not exhausted
            "3": _entry_for(_usage(100.0), now),
        }
        outcome = harness.tick_with_entries(entries)
        assert outcome is TickOutcome.BLOCKED
        assert not any(isinstance(e, AllExhaustedEvent) for e in harness.events)
        no_switches = [e for e in harness.events if isinstance(e, NoSwitchEvent)]
        reasons = [e.reason for e in no_switches]
        assert reasons == ["no-qualifying-candidate"], reasons
        assert not any("active usage unknown" in (e.detail or "") for e in no_switches)

    @staticmethod
    def _parked_peer(reset, now):
        """A spent peer on its exhausted-cadence plan: read 200s ago, next due
        in 400s, so the store still trusts the reading and the plan holds."""
        return UsageEntry(
            last_good=_usage(100.0, reset), fetched_at=now - 200.0, age_s=200.0,
            next_poll_at=now + 400.0,
            poll_interval_s=poll_policy.EXHAUSTED_INTERVAL_S, trust_extended=True,
        )

    @staticmethod
    def _tick_recording_fetches(harness, entries, fresh=None):
        """One tick; also every ``fetch`` set the engine asked the store for.
        An account in ``fresh`` reads as that entry once it is asked for."""
        asked: list = []

        def collect(fetch=None, **_):
            asked.append(set(fetch) if fetch is not None else None)
            return {
                n: (fresh or {}).get(n, e) if n in (fetch or ()) else e
                for n, e in entries.items()
            }

        with patch.object(
            harness.switcher, "usage_entries_by_account", side_effect=collect
        ):
            return harness.engine.tick(), asked

    @pytest.mark.parametrize("shape", ["unread", "trusted-lower-bound"])
    def test_a_429_blind_active_with_every_peer_spent_waits_for_the_earliest_reset(
        self, harness, shape
    ):
        """The same shape under #620: the active's refresh is refused (429)
        and every peer is spent, so no measured landing has room. It stays on
        `no-verified-target` without claiming exhaustion, and it waits as the
        all-exhausted case does: to the earliest reset, never at the ordinary
        cadence, and without reading a spent peer that is parked on its plan
        (the landing read ignores plans, so each tick would re-read both)."""
        from datetime import datetime

        harness.engine.settings = replace(harness.engine.settings, unhealthy_ticks=1)
        now = harness.clock.now
        active = {
            "unread": replace(self._blind_active_entry(now), last_error="http-429"),
            "trusted-lower-bound": UsageEntry(
                last_good=_usage(41.0), fetched_at=now - 900.0, age_s=900.0,
                consecutive_failures=3, last_error="http-429",
                backoff_until=now + 3000.0, trust_extended=True,
            ),
        }[shape]
        entries = {
            "1": active,
            "2": self._parked_peer("2026-07-03T10:57:00Z", now),
            "3": self._parked_peer("2026-07-03T12:00:00Z", now),
        }
        outcome, asked = self._tick_recording_fetches(harness, entries)
        assert outcome is TickOutcome.BLOCKED
        assert not any(isinstance(e, AllExhaustedEvent) for e in harness.events)
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["no-verified-target"]
        assert not [f for f in asked if f and f & {"2", "3"}], asked
        assert harness.engine._blocked_wait_long is True
        expected = (
            datetime.fromisoformat("2026-07-03T10:57:00+00:00").timestamp()
            + poll_policy.RESET_SLACK_S
        )
        assert harness.engine._sleep_until_ts == pytest.approx(expected)
        assert harness.engine._next_delay(outcome) > 2 * harness.settings.interval_seconds

    def test_a_blind_active_still_reads_and_lands_on_a_peer_that_is_not_spent(
        self, harness
    ):
        """The landing read keeps asking for a peer that could verify: only
        the parked spent one is left alone."""
        harness.engine.settings = replace(harness.engine.settings, unhealthy_ticks=1)
        now = harness.clock.now
        entries = {
            "1": replace(self._blind_active_entry(now), last_error="http-429"),
            "2": self._parked_peer("2026-07-03T10:57:00Z", now),
            "3": UsageEntry(last_good=_usage(10.0), fetched_at=now - 200.0, age_s=200.0),
        }
        outcome, asked = self._tick_recording_fetches(
            harness, entries, fresh={"3": _entry_for(_usage(10.0), now)}
        )
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3
        assert {"3"} in asked and not [f for f in asked if f and "2" in f], asked

    @pytest.mark.parametrize(
        "kind",
        ["disabled", "relogin-required", "stale-last-good", "unhealthy-last-read", "never-measured"],
    )
    def test_a_blind_active_that_is_not_a_budget_blindness_still_reports_all_exhausted(
        self, harness, kind
    ):
        """The hold is only for an active that went blind under the usage
        endpoint's shared budget while its last real reading was healthy.
        Every other shape keeps reporting `all accounts exhausted`:
        a disabled active (the user asked it out of rotation, whatever its
        usage); `USAGE_RELOGIN_REQUIRED` (the credential's own refresh failed,
        a real account problem); a last-good reading older than
        WALL_FALLBACK_S (it proves nothing about the active NOW); a last read
        AT/ABOVE the threshold (deleting the `< settings.threshold` comparison
        must fail this); and no last-good reading at all (deleting the
        `last_binding is not None` guard must fail this)."""
        harness.engine.settings = replace(harness.engine.settings, unhealthy_ticks=1)
        if kind == "disabled":
            harness.switcher.set_account_disabled("1", True)
        now = harness.clock.now
        entries = {
            "1": {
                "disabled": self._blind_active_entry(now),
                "relogin-required": UsageEntry(
                    sentinel=USAGE_RELOGIN_REQUIRED, last_good=_usage(41.0),
                    fetched_at=now - 5000.0, age_s=5000.0,
                ),
                "stale-last-good": self._blind_active_entry(now, age_s=WALL_FALLBACK_S + 1.0),
                "unhealthy-last-read": UsageEntry(
                    last_good=_usage(95.0),  # 5% headroom: at/over the threshold
                    fetched_at=now - 5000.0, age_s=5000.0,
                    consecutive_failures=1, last_error="http-500",
                ),
                "never-measured": UsageEntry(),
            }[kind],
            "2": _entry_for(_usage(100.0), now),
            "3": _entry_for(_usage(100.0), now),
        }
        outcome = harness.tick_with_entries(entries)
        assert outcome is TickOutcome.BLOCKED
        self._assert_still_reports_all_exhausted(
            harness, f"a blind active ({kind}) must not hold the fleet"
        )

class TestTheBindingRecoveryAgreesWithWhenTheAccountIsUsable:
    """`_binding_recovery_ts` and `_earliest_recovery` must not disagree about
    the SAME account, and on the ordinary exhausted shape they did.

    `_earliest_recovery` takes the LATEST reset among an account's >=100%
    windows, and says why: "an account blocked on both 5h and a scoped weekly
    limit isn't usable when the 5h rolls over". `_binding_recovery_ts` takes
    `max(windows, key=pct)`, and on a tie `max` returns the FIRST -- which is
    `5h`, because that is the order `relevant_windows` emits.

    So an account at 100/100 reports "back in 40 minutes" to the ranking and
    "back in four days" to the announcement, from one snapshot. The ranking
    then refuses every peer that returns inside those four days, and the
    engine says it is waiting for a reset it is not ranking against.
    """

    def test_a_tie_at_the_limit_reports_the_later_reset(self, harness):
        from claude_swap.autoswitch import _binding_recovery_ts

        now = harness.clock.now
        soon, far = _iso_at(now + 40 * 60), _iso_at(now + 4 * 86400)
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": soon},
            "seven_day": {"pct": 100.0, "resets_at": far},
        }
        got = _binding_recovery_ts(usage, (), now)
        assert got == pytest.approx(now + 4 * 86400), (
            f"reported back in {(got - now) / 3600:.1f}h — both windows are at "
            "the limit, so the account is not usable until the LATER one "
            "resets, which is what _earliest_recovery already says"
        )

    def test_a_single_binding_window_is_unchanged(self, harness):
        """THE CONTROL. Only the tie moves; one clear binding window must
        still report its own reset, not the latest in the account."""
        from claude_swap.autoswitch import _binding_recovery_ts

        now = harness.clock.now
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": _iso_at(now + 40 * 60)},
            "seven_day": {"pct": 40.0, "resets_at": _iso_at(now + 4 * 86400)},
        }
        assert _binding_recovery_ts(usage, (), now) == pytest.approx(now + 40 * 60)

    def test_the_two_readers_agree_when_the_blockers_are_NOT_tied(
        self, harness
    ):
        """A TIE AT 100 IS SUFFICIENT FOR AGREEMENT, NOT THE BOUNDARY OF IT.

        `_binding_recovery_ts` narrowed to the max-pct tie; the announcement
        takes EVERY window at or above 100. Those are the same subject only
        when the blockers carry an identical pct -- one ulp apart and the
        ranking says unknowable while the announcement names a moment, which
        is the crossing this function must handle.

        Nothing is at 100 by contract: `build_usage_result` copies
        `utilization` through with no clamp, and `account_headroom` documents
        <= 0 as "at OR OVER a limit".
        """
        now = 1_000_000.0

        def iso(dt):
            import time as _t
            return _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(now + dt))

        from claude_swap.autoswitch import _binding_recovery_ts
        from claude_swap.poll_policy import limiting_reset_ts

        usage = {"five_hour": {"pct": 100.0, "resets_at": iso(2400)},
                 "seven_day": {"pct": 100.5}}
        ranked = _binding_recovery_ts(usage, (), now)
        announced = limiting_reset_ts(usage, ())
        assert ranked == announced, (
            "two windows are blocking at unequal pct: the ranking reads "
            f"{ranked!r} and the announcement {announced!r}, so the engine "
            "sorts an account as unknowable while telling the user when it "
            "comes back"
        )

    def test_the_two_readers_agree_on_a_partly_unknown_tie(self, harness):
        """THE INVARIANT THIS CLASS IS NAMED FOR, and the shape that broke it
        in the other direction.

        A first fix made a tie where ANY member names no reset answer `inf`.
        That is more conservative and it is wrong here, because
        `limiting_reset_ts` -- what `_earliest_recovery` announces from --
        SKIPS a window with no reset and answers with the latest of the ones it
        has. So the pair disagreed again, now with the ranking calling `inf`
        what the announcement called forty minutes: the same crossing this
        class exists to prevent, pointing the other way.

        Asserted as AGREEMENT rather than against a hand-written number, so it
        cannot drift the way a copied expectation does. Scoped to a tie at 100,
        which is where the two functions have the same subject at all.
        """
        from claude_swap.autoswitch import _binding_recovery_ts
        from claude_swap.poll_policy import limiting_reset_ts

        now = harness.clock.now
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": _iso_at(now + 40 * 60)},
            "seven_day": {"pct": 100.0},          # blocked, and will not say for how long
        }
        assert _binding_recovery_ts(usage, (), now) == limiting_reset_ts(usage, ()), (
            "the ranking and the announcement read one account differently: "
            "the ranking sorts it last as unknowable while the announcement "
            "names a moment, so the engine waits for a reset it never ranked"
        )

    def test_a_tie_with_no_reset_at_all_is_unknown(self, harness):
        """THE CONTROL. Skipping unknown members is not the same as ignoring
        them: with NOT ONE tied window naming a reset there is nothing to take
        the latest OF, and both readers say so."""
        from claude_swap.autoswitch import _binding_recovery_ts
        from claude_swap.poll_policy import limiting_reset_ts

        now = harness.clock.now
        usage = {"five_hour": {"pct": 100.0}, "seven_day": {"pct": 100.0}}
        assert _binding_recovery_ts(usage, (), now) == float("inf")
        assert limiting_reset_ts(usage, ()) is None

    def test_the_wait_ranks_against_the_reset_it_announces(self, harness):
        """The consequence, through the engine: a peer with quota RIGHT NOW is
        refused, and the reset announced is one the ranking never used."""
        now = harness.clock.now
        active = _usage7(100.0, 100.0, _iso_at(now + 4 * 86400))
        active["five_hour"]["resets_at"] = _iso_at(now + 40 * 60)
        # PEER 2'S OWN BINDING WINDOW CARRIES A RESET. Its 5h is what binds it
        # (98 against 50), and a binding window with no `resets_at` is `inf` by
        # construction -- which would refuse it for a reason that has nothing
        # to do with the tie under test.
        peer = _usage7(98.0, 50.0, _iso_at(now + 4 * 86400))
        peer["five_hour"]["resets_at"] = _iso_at(now + 2 * 3600)
        outcome = harness.tick_with_usage({
            "1": active,
            "2": peer,                                            # 2 points, usable
            "3": _usage7(100.0, 100.0, _iso_at(now + 4 * 86400)),
        })
        assert outcome is TickOutcome.SWITCHED, (
            "the active is blocked for four days and account 2 has quota now — "
            "the escape held the machine on the dead account because the "
            "ranking read the 5-hour reset the account is not waiting for"
        )
        assert harness.active_number() == 2


class TestTracePath:
    """`_trace_path` talks to the optional `cswap_pin` extra directly
    (`cswap_pin.proxy.trace_target(certdir) -> str | None`) and is
    monkeypatched away everywhere else in this file -- exercised here
    directly, against a stub planted in `sys.modules`."""

    @pytest.mark.parametrize("answers", [True, False])
    def test_the_path_reflects_what_the_extra_answers(
        self, harness, monkeypatch, answers
    ):
        import sys
        import types

        wanted = str(Path(harness.switcher.backup_dir) / "pin-proxy" / "trace.log")
        stub = types.SimpleNamespace(
            trace_target=lambda certdir: wanted if answers else None
        )
        monkeypatch.setitem(sys.modules, "cswap_pin.proxy", stub)

        expected = Path(wanted) if answers else None
        assert autoswitch._trace_path(harness.switcher) == expected

    def test_none_when_the_extra_cannot_be_imported(self, harness, monkeypatch):
        def _raise(name, *a, **kw):
            raise ImportError(f"no module named {name!r}")

        monkeypatch.setattr(autoswitch.importlib, "import_module", _raise)

        assert autoswitch._trace_path(harness.switcher) is None


class TestOverloadedTrigger:
    """A 5xx burst on ``/v1/messages``, read from the pin's own request
    trace, escapes the active account even while usage headroom reads
    healthy -- autoswitch's headroom-only judgement never sees the
    provider's own outage. See ``_message_error_burst`` / ``_trace_path``
    (autoswitch.py).
    """

    def _write_trace(self, path: Path, statuses: list[int]) -> None:
        path.write_bytes(b"".join(_trace_line(s) for s in statuses))

    def _arm(self, harness, tmp_path, monkeypatch) -> Path:
        trace = tmp_path / "trace.log"
        trace.write_bytes(b"")  # armed, empty -- the first tick's baseline
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace)
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        return trace

    @pytest.mark.parametrize(
        "statuses, fires",
        [
            ([529, 529, 529, 200, 200], True),   # 3/5 = 60%, above the 50% share
            ([200, 200, 200, 529, 529], False),  # 2/5 = 40%, same sample size
        ],
    )
    def test_the_error_share_gates_the_switch(
        self, harness, tmp_path, monkeypatch, statuses, fires
    ):
        trace = self._arm(harness, tmp_path, monkeypatch)
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION  # baseline tick, everyone healthy
        self._write_trace(trace, statuses)
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        if fires:
            assert outcome is TickOutcome.SWITCHED
            switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
            assert switch.trigger == "overloaded"
            assert switch.to_ref["number"] != 1
            assert switch.detail == "3/5 5xx on /v1/messages", (
                f"the decision log line must name the burst that decided it, "
                f"not a bare trigger token -- got {switch.detail!r}"
            )
            assert harness.state()["leftTrigger"] == "overloaded"
        else:
            assert outcome is TickOutcome.NO_ACTION
            assert not any(isinstance(e, SwitchEvent) for e in harness.events)

    def test_a_single_tick_under_the_sample_floor_never_fires_alone(
        self, harness, tmp_path, monkeypatch
    ):
        """MESSAGE_ERROR_SAMPLE (5 calls) is a floor even at 100% failure --
        no existing case pinned it (every other overload test's single-tick
        burst already clears 5 calls). This is also the two-tick window's
        own control: after fix 2, an isolated tick like this one is the
        same shape as the first of a two-tick pair -- it must stay quiet on
        its own, or the window's floor is not really 5.
        """
        trace = self._arm(harness, tmp_path, monkeypatch)
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION  # baseline tick

        self._write_trace(trace, [529, 529, 529, 529])  # 4/4 = 100%, under sample
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert not any(isinstance(e, SwitchEvent) for e in harness.events)

    @pytest.mark.parametrize(
        "errors_per_tick, fires",
        [
            (2, True),   # 2/3 + 2/3 -> 4/6 = 66%, clears both sum thresholds
            (1, False),  # 1/3 + 1/3 -> 2/6 = 33%, sample clears but share doesn't
        ],
    )
    def test_a_burst_spread_across_two_ticks_is_still_seen(
        self, harness, tmp_path, monkeypatch, errors_per_tick, fires
    ):
        """A single tick under MESSAGE_ERROR_SAMPLE (5 calls) never fires
        alone, but the incident this gate is built for averaged ~3.6 calls
        a tick -- a real storm spread across a tick boundary must still be
        caught. The gate sums THIS tick's (server_errors, calls) with the
        PREVIOUS tick's, so two 3-call ticks add up to the 5-call sample.
        """
        trace = self._arm(harness, tmp_path, monkeypatch)
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION  # baseline tick

        statuses = [529] * errors_per_tick + [200] * (3 - errors_per_tick)
        with trace.open("ab") as f:
            f.write(b"".join(_trace_line(s) for s in statuses))
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION, (
            "a single 3-call tick must never fire alone -- it is under "
            "MESSAGE_ERROR_SAMPLE by itself either way"
        )
        assert not any(isinstance(e, SwitchEvent) for e in harness.events)

        with trace.open("ab") as f:
            f.write(b"".join(_trace_line(s) for s in statuses))
        harness.events.clear()
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        if fires:
            assert outcome is TickOutcome.SWITCHED
            switch = next(e for e in harness.events if isinstance(e, SwitchEvent))
            assert switch.trigger == "overloaded"
        else:
            assert outcome is TickOutcome.NO_ACTION
            assert not any(isinstance(e, SwitchEvent) for e in harness.events)

    def test_a_rotated_trace_file_re_baselines_and_decides_nothing(
        self, harness, tmp_path, monkeypatch
    ):
        trace = self._arm(harness, tmp_path, monkeypatch)
        self._write_trace(trace, [529] * 20)
        # Content already sitting in the trace before the engine's first
        # read must not be attributed to that tick.
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert harness.engine._message_trace_offset == trace.stat().st_size
        # Rotated: a fresh, shorter file landed at the same path.
        self._write_trace(trace, [529, 529, 529, 200, 200])
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert harness.engine._message_trace_offset == trace.stat().st_size

    def test_a_re_arm_to_a_different_path_re_baselines_even_onto_a_larger_file(
        self, harness, tmp_path, monkeypatch
    ):
        """`_trace_path` re-reads the pin's `trace-to` file every tick, so
        the operator can re-arm it at a DIFFERENT path mid-run. `size <
        since` alone (the rotation guard above) never catches this when the
        newly-armed file is BIGGER than the old offset -- exactly the case
        that matters: a small trace re-armed onto a pre-existing larger one
        leaves `since` pointing into that other file's unrelated history,
        and the next read counts an old 529 storm sitting there as live
        traffic.
        """
        trace1 = tmp_path / "trace1.log"
        # Five healthy lines already sitting in the FIRST trace before the
        # engine's first read -- gives the offset a non-zero value to carry
        # across the re-arm below (byte 0 of any file is always a valid
        # start, so a zero offset can't expose the bug).
        trace1.write_bytes(b"".join(_trace_line(200) for _ in range(5)))
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace1)
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION  # baseline tick
        offset_before = harness.engine._message_trace_offset
        assert offset_before == trace1.stat().st_size

        # A pre-existing, LARGER file lands at a DIFFERENT path -- the
        # operator re-arming `trace-to` mid-run, not a rotation of the same
        # file. Its own history (20 failing lines) predates this re-arm.
        trace2 = tmp_path / "trace2.log"
        trace2.write_bytes(b"".join(_trace_line(529) for _ in range(20)))
        assert trace2.stat().st_size > offset_before, (
            "the reproduction needs the new file bigger than the old "
            "offset -- `size < since` alone already catches the other case"
        )
        monkeypatch.setattr(autoswitch, "_trace_path", lambda switcher: trace2)
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION, (
            "a re-arm onto a different, larger trace file was read as live "
            "traffic instead of re-baselining"
        )
        assert not any(isinstance(e, SwitchEvent) for e in harness.events)
        assert harness.engine._message_trace_offset == trace2.stat().st_size

    def test_the_account_just_left_is_barred_until_its_backoff_elapses(
        self, harness, tmp_path, monkeypatch
    ):
        trace = self._arm(harness, tmp_path, monkeypatch)
        harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(5.0), "3": _usage(50.0),
        })
        self._write_trace(trace, [529, 529, 529, 200, 200])
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(5.0), "3": _usage(50.0),
        })
        assert outcome is TickOutcome.SWITCHED
        # Account 2 has more headroom than 3, so it wins the escape from 1.
        assert harness.active_number() == 2

        # Force another escape, off the NEW active (2): without the backoff,
        # account 1 (headroom 99) would beat account 3 (headroom 50) -- but 1
        # is still inside the backoff `_perform` just recorded for it.
        outcome = harness.tick_with_usage({
            "1": _usage(1.0), "2": _usage(100.0), "3": _usage(50.0),
        })
        assert outcome is TickOutcome.SWITCHED
        switch = next(
            e for e in reversed(harness.events) if isinstance(e, SwitchEvent)
        )
        assert switch.trigger == "at-limit"
        assert harness.active_number() == 3, (
            "account 1 was barred by its own just-recorded overload backoff, "
            "so the at-limit escape from 2 should have landed on 3, not 1"
        )

        # Past the backoff, the same escape (off the new active, 3) admits 1
        # again and its higher headroom wins it.
        harness.clock.advance(OVERLOAD_BACKOFF_S + 1)
        outcome = harness.tick_with_usage({
            "1": _usage(1.0), "2": _usage(50.0), "3": _usage(100.0),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 1

    def test_the_offset_re_baselines_after_a_switch_lands(
        self, harness, tmp_path, monkeypatch
    ):
        """`_message_trace_offset` must read as re-baselined once a switch
        LANDS, not leave it wherever the tick's own read stopped -- not by an
        explicit reset in `_perform`, but by `_tick_inner`'s own account
        check on the very next tick. A real pin
        keeps logging while the switch is in flight (freshening, the
        Keychain rewrite); bytes it writes in that window are the OLD
        account's, and an offset left behind hands them to whichever account
        the engine just moved TO -- two consecutive bursts must fire once
        each, not twice off the same underlying traffic.
        """
        trace = self._arm(harness, tmp_path, monkeypatch)
        harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(5.0), "3": _usage(50.0),
        })
        self._write_trace(trace, [529, 529, 529, 200, 200])

        real_switch_to = harness.switcher.switch_to

        def switch_and_log_more_traffic(identifier, json_output=False, force=False):
            # Traffic the OLD account generated after this tick's OWN read
            # already advanced past the burst above -- simulating a real
            # pin still logging while the switch is in flight.
            with trace.open("ab") as f:
                f.write(b"".join(_trace_line(s) for s in [529, 529, 529, 200, 200]))
            return real_switch_to(identifier, json_output=json_output, force=force)

        monkeypatch.setattr(
            harness.switcher, "switch_to", switch_and_log_more_traffic
        )
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(5.0), "3": _usage(50.0),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

        # Nothing new has happened since the switch landed. Without the
        # re-baseline, the offset is still where the TICK's own read
        # stopped -- before `switch_and_log_more_traffic`'s extra burst --
        # so this tick would read those bytes as fresh and fire
        # `overloaded` again on the account it just moved TO, though it
        # made no calls of its own.
        monkeypatch.setattr(harness.switcher, "switch_to", real_switch_to)
        harness.events.clear()
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(5.0), "3": _usage(50.0),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert not any(isinstance(e, SwitchEvent) for e in harness.events), (
            "fired a second time on the account it just moved to, off bytes "
            "the OLD account wrote during the switch -- the offset was "
            "never re-baselined to the trace's size after landing"
        )
        assert harness.active_number() == 2

    def test_the_overload_bar_releases_when_it_would_leave_nothing(
        self, harness, tmp_path, monkeypatch
    ):
        """A 2-account fleet (account 3 disabled, out of rotation): barring
        the account just left for `overloaded` empties the candidate list
        entirely. A bar in the census filter would, at n=2, leave the
        very next escape finding `candidates` already empty and returning
        BLOCKED `no-candidates` for the WHOLE 900s backoff -- parking the
        engine on an exhausted active with a live alternative sitting right
        there, barred. In `_rank`, the bar releases itself
        instead when it would leave nothing.
        """
        harness.switcher.set_account_disabled("3", True)
        trace = self._arm(harness, tmp_path, monkeypatch)
        harness.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        self._write_trace(trace, [529, 529, 529, 200, 200])
        outcome = harness.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2
        assert harness.state()["leftTrigger"] == "overloaded"

        # Account 2 (the only OTHER account -- 3 is disabled) is now at its
        # limit, and account 1 -- the sole remaining candidate -- is still
        # inside the backoff `_perform` just recorded for it.
        outcome = harness.tick_with_usage({"1": _usage(5.0), "2": _usage(100.0)})
        assert outcome is TickOutcome.SWITCHED, (
            f"barred from the only other account in a 2-account fleet, and "
            f"parked BLOCKED instead of releasing; events={harness.kinds()}"
        )
        assert harness.active_number() == 1

    def test_a_second_overloaded_fire_with_everything_barred_does_not_release(
        self, harness, tmp_path, monkeypatch
    ):
        """The release exercised above is right for `at-limit` (the account
        we are ON is genuinely exhausted, so parking BLOCKED helps nobody)
        but wrong for a SECOND `overloaded` fire: a provider-wide 529 storm
        bars whichever account it lands on next, so an unscoped release
        walks the whole fleet -- one switch every two ticks for the entire
        outage, each one burning a fresh-target refresh generation and
        rewriting the default login. Staying put is correct here: an
        account-specific 529 burst never reaches a second fire (only the
        account it escaped is barred), so a second fire finding everyone
        barred is provider-wide by construction and every peer is exactly
        as bad as the one just left.
        """
        harness.switcher.set_account_disabled("3", True)
        trace = self._arm(harness, tmp_path, monkeypatch)
        harness.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        self._write_trace(trace, [529, 529, 529, 200, 200])
        outcome = harness.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2
        assert harness.state()["leftTrigger"] == "overloaded"

        # The tick right after a switch lands is always a re-baseline (the
        # offset was reset to None) -- consume it before writing fresh
        # bytes so the next burst is read as new traffic on account 2, not
        # lumped in with the one that already fired on account 1.
        outcome = harness.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        assert outcome is TickOutcome.NO_ACTION

        # A second, distinct 529 burst -- this time on the account we just
        # moved TO. Account 1 (the only other account) is still inside the
        # backoff `_perform` recorded for it above.
        with trace.open("ab") as f:
            f.write(b"".join(_trace_line(s) for s in [529, 529, 529, 200, 200]))
        outcome = harness.tick_with_usage({"1": _usage(10.0), "2": _usage(10.0)})
        assert outcome is not TickOutcome.SWITCHED, (
            "a second overloaded fire with every candidate barred released "
            f"the bar and walked back to the account just left; "
            f"events={harness.kinds()}"
        )
        assert harness.active_number() == 2, (
            "the fleet-wide outage bounced the engine back to the account "
            "it escaped instead of staying put"
        )
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert "no-qualifying-candidate" in reasons, reasons

    @pytest.mark.parametrize("strategy", ["consume-first", "best"])
    def test_the_overload_bar_release_is_scoped_to_its_excluded_triggers(
        self, harness, tmp_path, monkeypatch, strategy
    ):
        """The overload-backoff release in `_rank` is scoped like every
        other bar there: `trigger not in ("proactive", "consume-first",
        "overloaded")`. `proactive` and `consume-first` already read an
        empty ranking as a correct NO_ACTION (`no-qualifying-candidate` /
        `already-consuming-soonest`), not the stall the release exists for
        -- an unscoped release lands straight back on the account still
        inside its 900s backoff, burning a refresh generation on a move
        that never had to happen. Both cases are needed: with
        `consume-first` alone, a mutation dropping
        `proactive` from the tuple survives the suite.
        """
        harness.switcher.set_account_disabled("3", True)
        trace = self._arm(harness, tmp_path, monkeypatch)
        harness.engine.settings = replace(harness.engine.settings, strategy=strategy)
        now = harness.clock.now
        if strategy == "consume-first":
            baseline = {
                "1": _usage7(10.0, 0.0, _iso_at(now + 5 * 86400)),
                "2": _usage7(10.0, 0.0, _iso_at(now + 5 * 86400)),
            }
            escape = {
                "1": _usage7(10.0, 0.0, _iso_at(now + 5 * 86400)),
                "2": _usage7(30.0, 0.0, _iso_at(now + 3 * 86400)),
            }
            # Account 1's fresh headroom (100) dominates active account 2's
            # (30) by more than HORIZON_HEADROOM_RATIO, so the ordinary
            # no-return bar releases on its own merits, AND account 1's
            # weekly window resets sooner (2 days out against 2's 4) so
            # consume-first's own ranking would otherwise pick it too --
            # the ONLY thing left barring it is the overload backoff.
            control = {
                "1": _usage7(0.0, 0.0, _iso_at(now + 2 * 86400)),
                "2": _usage7(70.0, 0.0, _iso_at(now + 4 * 86400)),
            }
        else:
            baseline = {"1": _usage(10.0), "2": _usage(10.0)}
            escape = {"1": _usage(10.0), "2": _usage(10.0)}
            # Active account 2 is over threshold (proactive trigger).
            # Account 1's headroom (80) clears both the below-threshold and
            # hysteresis gates a normal proactive landing needs -- the ONLY
            # thing left barring it is the overload backoff.
            control = {"1": _usage(20.0), "2": _usage(95.0)}

        harness.tick_with_usage(baseline)
        self._write_trace(trace, [529, 529, 529, 200, 200])
        outcome = harness.tick_with_usage(escape)
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2
        assert harness.state()["leftTrigger"] == "overloaded"

        # Past the 300s cooldown, still inside the 900s overload backoff.
        harness.clock.advance(301.0)
        harness.events.clear()
        outcome = harness.tick_with_usage(control)
        assert outcome is not TickOutcome.SWITCHED, (
            f"a {strategy!r}-strategy tick released the overload bar and "
            f"landed back on the still-barred account; events={harness.kinds()}"
        )
        assert not any(
            isinstance(e, SwitchEvent) and e.to_ref and e.to_ref["number"] == 1
            for e in harness.events
        ), "switched back onto the account still inside its overload backoff"
        assert harness.active_number() == 2
        expected_reason = (
            "already-consuming-soonest"
            if strategy == "consume-first"
            else "no-qualifying-candidate"
        )
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert expected_reason in reasons, reasons

    def test_a_hand_switch_off_engine_re_baselines_the_offset_and_carry(
        self, harness, tmp_path, monkeypatch
    ):
        """An ENGINE-performed switch (through `_perform`) is not alone in
        needing the trace offset and carry re-baselined. A hand `cswap switch` or a
        TUI switch moves the live login without ever calling `_perform`; without
        a re-baseline the carry and unread bytes would stay on the OLD account's
        traffic and get charged to whichever account the user just chose.
        """
        trace = self._arm(harness, tmp_path, monkeypatch)
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION  # baseline tick, account 1 active

        # A sub-floor burst on account 1 -- 2 errors on 3 calls, under
        # MESSAGE_ERROR_SAMPLE (5) -- fires nothing on its own but leaves
        # (2, 3) sitting in the carry for the next tick to add to.
        self._write_trace(trace, [529, 529, 200])
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION

        # A hand switch -- NOT through the engine's `_perform` -- moves the
        # live login to account 2. A real `cswap switch` moves the roster's
        # activeAccountNumber too, so the harness must follow it here.
        harness.make_live("b@example.com", 2)
        harness.set_active(2)

        # One more error call on its own is also under the floor, but
        # summed with account 1's carried (2, 3) it clears both
        # MESSAGE_ERROR_SAMPLE and the share -- without the account-change check
        # that burst is charged to account 2, which made one call of its own.
        # Appended, not overwritten: the file must stay at or above the
        # offset the previous tick's read stopped at, or the size-based
        # rotation guard alone would already re-baseline this, masking
        # whether the account-change check is doing the work.
        with trace.open("ab") as f:
            f.write(b"".join(_trace_line(s) for s in [529, 200]))
        outcome = harness.tick_with_usage({
            "1": _usage(10.0), "2": _usage(10.0), "3": _usage(10.0),
        })
        assert outcome is TickOutcome.NO_ACTION, (
            "fired 'overloaded' off account 1's carried errors, one tick "
            "after a hand switch moved the live login to account 2"
        )
        assert not any(isinstance(e, SwitchEvent) for e in harness.events)


class TestMessageErrorBurstOffsetAfterACappedRead:
    """A tick's read of the trace is capped at 1 MiB; the offset it hands
    back must be where THAT read stopped, not the file's current (larger)
    size, or every byte beyond the cap is skipped forever instead of being
    picked up on a later tick. See `_message_error_burst` (autoswitch.py)."""

    def test_bytes_past_the_cap_are_read_on_a_later_tick_not_lost(
        self, monkeypatch, tmp_path
    ):
        trace = tmp_path / "trace.log"
        ok_line = _trace_line(200)
        error_line = _trace_line(529)
        # A couple of healthy lines push past a (monkeypatched, tiny) cap,
        # then one error line sitting entirely beyond it -- exercises the
        # same code path a >1 MiB fixture would, without writing one, and
        # without duplicating the module's own cap literal.
        padding = ok_line * 2
        monkeypatch.setattr(autoswitch, "TRACE_READ_CAP_BYTES", len(padding) - 10)
        trace.write_bytes(padding + error_line)

        server_errors, _, offset_after_first = autoswitch._message_error_burst(
            trace, 0
        )
        assert server_errors == 0  # the error line sits well past the cap
        assert offset_after_first < trace.stat().st_size, (
            "a capped read must not report the file's full size as read"
        )

        server_errors2, calls2, _ = autoswitch._message_error_burst(
            trace, offset_after_first
        )
        assert calls2 == 1
        assert server_errors2 == 1, (
            "the error line beyond the first tick's cap must surface "
            "on a later tick, not be lost because the previous tick's "
            "offset jumped straight to the file's end -- and not "
            "double-counted, which `>= 1` could not tell apart from `== 2`"
        )


class TestMessageErrorBurstMatchesTheExactRoute:
    """`POST /v1/messages` is also a substring of `POST
    /v1/messages/count_tokens` -- a real, high-volume route the pin logs
    the same way. A bare substring match let a token-counting burst alone
    satisfy MESSAGE_ERROR_SAMPLE. See `_message_error_burst` (autoswitch.py).
    """

    def test_count_tokens_traffic_is_not_counted_as_messages_traffic(
        self, tmp_path
    ):
        trace = tmp_path / "trace.log"
        trace.write_bytes(
            b"".join(
                _trace_line(529, path="/v1/messages/count_tokens?beta=true")
                for _ in range(5)
            )
        )
        server_errors, calls, _ = autoswitch._message_error_burst(trace, 0)
        assert calls == 0, (
            "counted /v1/messages/count_tokens traffic as /v1/messages -- "
            "a route PREFIX match, not an exact one"
        )
        assert server_errors == 0

    @pytest.mark.parametrize(
        "route",
        ["/v1/messages/threads/thread_1/messages", "/v1/messages/evaluate_safeguards"],
    )
    def test_model_call_subroutes_are_counted(self, tmp_path, route):
        trace = tmp_path / "trace.log"
        trace.write_bytes(
            b"".join(_trace_line(529, path=f"{route}?beta=true") for _ in range(5))
        )
        server_errors, calls, _ = autoswitch._message_error_burst(trace, 0)
        assert (server_errors, calls) == (5, 5)

    @pytest.mark.parametrize(
        "route",
        [
            "/v1/messages/batches",
            "/v1/messages/threads",
            "/v1/messages/threads/x",
            "/v1/messages/threads//messages",
            "/v1/messages/threads/a/b/messages",
            "/v1/messages/threads/x/messages/y",
            "/v1/messages/evaluate_safeguards/x",
        ],
    )
    def test_other_subroutes_are_not_counted(self, tmp_path, route):
        trace = tmp_path / "trace.log"
        trace.write_bytes(
            b"".join(_trace_line(529, path=f"{route}?beta=true") for _ in range(5))
        )
        server_errors, calls, _ = autoswitch._message_error_burst(trace, 0)
        assert (server_errors, calls) == (0, 0)

    def test_control_messages_traffic_is_still_counted(self, tmp_path):
        """CONTROL. The exact-match fix must not stop matching the real
        route -- without this, requiring an exact but wrong comparison
        (e.g. against the query string too) would pass the test above."""
        trace = tmp_path / "trace.log"
        trace.write_bytes(b"".join(_trace_line(529) for _ in range(5)))
        server_errors, calls, _ = autoswitch._message_error_burst(trace, 0)
        assert calls == 5
        assert server_errors == 5


class TestSettleWiring:
    """`_settle_login_restore` wired into the engine:
    a login for a different managed slot (N=2) than the roster's active
    account (A=1) must hold the tick at NO_ACTION -- and, once N's own
    backup already holds it, `tick()` itself is the collect pass that puts
    A back live."""

    def _seed_settle_candidate(
        self, h: EngineHarness, *, age_s: float = 10.0,
    ) -> str:
        h.seed(1, "a@example.com", expires_at=99_999_999_999_999)
        h.seed(2, "b@example.com")
        h.set_active(1)
        login = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 99_999_999_999_999}})
        # N's (slot 2) own backup already holds the login -- the shape a
        # prior collect pass leaves. Attributed: this is slot 2's own
        # (b@example.com's) login, not a foreign identity.
        h.switcher._write_account_credentials(
            "2", "b@example.com", login, attributed=True,
        )
        h.switcher._write_credentials(login)
        (h.temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "b@example.com",
                              "accountUuid": "uuid-2"},
        }))
        path = get_credentials_path()
        now = time.time()
        os.utime(path, (now - age_s, now - age_s))
        return login

    def test_tick_performs_nothing_and_restores_a_past_the_floor(
        self, temp_home: Path,
    ):
        h = EngineHarness(temp_home)
        self._seed_settle_candidate(h, age_s=10.0)
        with patch.object(h.engine, "_perform") as perform:
            outcome = h.engine.tick()
        perform.assert_not_called()
        assert outcome is TickOutcome.NO_ACTION
        assert h.switcher._get_sequence_data()["activeAccountNumber"] == 1
        active_backup = h.switcher._read_account_credentials("1", "a@example.com")
        live_now = h.switcher._read_credentials()
        assert oauth.credential_fingerprint(live_now) == oauth.credential_fingerprint(
            active_backup
        ), "the tick's own settle-first call never restored A"
        assert [(e.kind, e.reason) for e in h.events] == [
            ("no-switch", "login-restored")
        ]

    def test_tick_waits_under_the_floor_and_touches_nothing(
        self, temp_home: Path,
    ):
        h = EngineHarness(temp_home)
        login = self._seed_settle_candidate(
            h, age_s=LOGIN_RESTORE_SETTLE_FLOOR_S - 1,
        )
        outcome = h.engine.tick()
        assert outcome is TickOutcome.NO_ACTION
        live_now = h.switcher._read_credentials()
        assert oauth.credential_fingerprint(live_now) == oauth.credential_fingerprint(
            login
        ), "an under-floor settle must never touch the live store"
        delay = h.engine._next_delay(outcome)
        assert 0 < delay <= (
            LOGIN_RESTORE_SETTLE_FLOOR_S + LOGIN_RESTORE_RECHECK_MARGIN_S
        ), (
            "a WAITING settle must recheck at the settle floor, not merely "
            "sooner than the ordinary cadence"
        )

    def test_tick_bails_when_the_collect_pass_itself_moves_the_identity(
        self, temp_home: Path, monkeypatch,
    ):
        """The collect pass's own `_resync_rotated_backup` no-drift return
        (call site a) can settle a login mid-pass. Everything gathered by
        that pass is keyed on the `current` read before it ran, so a tick
        that finds the identity moved underneath it must decide nothing
        from that stale snapshot."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "z@example.com")
        h.set_active(1)  # D == A at tick start: the top-of-tick settle is a no-op
        # A live login for slot 1 -- without it `current_account_number()`
        # is None and the tick bails before ever reaching its collect pass,
        # which would make this test pass whether or not the fix is there.
        h.make_live("a@example.com", 1)

        collected = {"ran": False}

        def _collect_moves_identity(current, *args, **kwargs):
            collected["ran"] = True
            h.switcher._write_credentials(json.dumps({"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2",
                "expiresAt": 99_999_999_999_999}}))
            (h.temp_home / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": "z@example.com",
                                  "accountUuid": "uuid-2"},
            }))
            return {}, {}, {}

        monkeypatch.setattr(
            h.engine, "_collect_scheduled_usage", _collect_moves_identity
        )
        with patch.object(h.engine, "_perform") as perform:
            outcome = h.engine.tick()
        assert collected["ran"], (
            "the tick never reached its collect pass -- this test cannot fail"
        )
        perform.assert_not_called()
        assert outcome is TickOutcome.NO_ACTION

    @pytest.mark.parametrize("restored_by", ["the-engine", "the-collect"])
    def test_tick_bails_when_the_collects_own_adopt_settles_mid_pass(
        self, temp_home: Path, monkeypatch, restored_by: str,
    ):
        """Call site (b): the collect pass's own resync can write N's backup
        mid-pass while `current_account_number()` never moves at all -- the
        live identity was already N's for the whole tick. The drift check
        alone (`current_account_number() != current`) cannot see this
        settle through; only a second `_settle_login_restore()` call, after
        the collect, catches it. The collect can also run the restore
        itself."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com", expires_at=99_999_999_999_999)
        h.seed(2, "z@example.com")  # N's own backup is stale: "rt-2"
        h.set_active(1)  # A = 1
        data = h.switcher._get_sequence_data()
        data["accounts"]["2"]["disabled"] = True
        h.switcher._write_json(h.switcher.sequence_file, data)
        login = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live-2", "refreshToken": "rt-live-2",
            "expiresAt": 99_999_999_999_999}})
        h.switcher._write_credentials(login)
        (h.temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "z@example.com",
                              "accountUuid": "uuid-2"},
        }))
        path = get_credentials_path()
        now = time.time()
        os.utime(path, (now - 10.0, now - 10.0))  # past the settle floor

        collected = {"ran": False}

        def _collect_adopts(current, *args, **kwargs):
            # The shape a real resync leaves: N's own backup now holds the
            # live login it was missing at tick start. Attributed: this is
            # slot 2's own (z@example.com's) login.
            collected["ran"] = True
            h.switcher._write_account_credentials(
                "2", "z@example.com", login, attributed=True,
            )
            if restored_by == "the-collect":
                h.switcher._settle_login_restore()
            return {}, {}, {}

        monkeypatch.setattr(h.engine, "_collect_scheduled_usage", _collect_adopts)
        with patch.object(h.engine, "_perform") as perform:
            outcome = h.engine.tick()
        assert collected["ran"], (
            "the tick never reached its collect pass -- this test cannot fail"
        )
        perform.assert_not_called()
        assert outcome is TickOutcome.NO_ACTION
        active_backup = h.switcher._read_account_credentials("1", "a@example.com")
        live_now = h.switcher._read_credentials()
        assert oauth.credential_fingerprint(live_now) == oauth.credential_fingerprint(
            active_backup
        ), "the second settle call (after the collect) never restored A"
        assert [e.reason for e in h.events if e.kind == "no-switch"] == [
            "login-restored"
        ]

    def test_a_restore_a_refresh_made_is_not_announced_by_a_later_tick(
        self, temp_home: Path,
    ):
        h = EngineHarness(temp_home)
        self._seed_settle_candidate(h)
        restored = h.switcher._settle_login_restore()
        assert restored is LoginRestoreOutcome.RESTORED

        h.engine.tick()

        assert "login-restored" not in [
            e.reason for e in h.events if e.kind == "no-switch"
        ]

    def test_a_hand_switch_after_the_restore_is_not_announced_over(
        self, temp_home: Path, monkeypatch,
    ):
        h = EngineHarness(temp_home)
        login = self._seed_settle_candidate(h)
        h.seed(3, "c@example.com")
        # No slot holds the login at tick start, so the collect pass restores.
        h.switcher._write_account_credentials(
            "2", "b@example.com",
            h.switcher._read_account_credentials("3", "c@example.com"),
        )
        h.make_live("a@example.com", 1)

        def _restore_then_switch_by_hand(current, *args, **kwargs):
            h.switcher._write_account_credentials("2", "b@example.com", login)
            h.switcher._write_credentials(login)
            (h.temp_home / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": "b@example.com",
                                  "accountUuid": "uuid-2"},
            }))
            now = time.time()
            os.utime(get_credentials_path(), (now - 10.0, now - 10.0))
            restored = h.switcher._settle_login_restore()
            assert restored is LoginRestoreOutcome.RESTORED
            h.make_live("c@example.com", 3)
            h.set_active(3)
            return {}, {}, {}

        monkeypatch.setattr(
            h.engine, "_collect_scheduled_usage", _restore_then_switch_by_hand
        )

        outcome = h.engine.tick()

        assert outcome is TickOutcome.NO_ACTION
        assert [e.reason for e in h.events if e.kind == "no-switch"] == []

    def test_tick_never_performs_while_a_consume_lock_is_held(
        self, temp_home: Path,
    ):
        """A TRANSIENT settle refusal -- someone else holds A's own
        `.consume-{A}.lock` -- must hold the tick at NO_ACTION, never fall
        through to an ordinary candidate search that could switch away from
        a disabled N."""
        from claude_swap.locking import FileLock

        h = EngineHarness(temp_home)
        self._seed_settle_candidate(h, age_s=10.0)  # A = 1, N = 2
        data = h.switcher._get_sequence_data()
        data["accounts"]["2"]["disabled"] = True
        h.switcher._write_json(h.switcher.sequence_file, data)
        held_lock = FileLock(h.switcher.credentials_dir / ".consume-1.lock")
        assert held_lock.acquire(timeout=0)
        try:
            with patch.object(h.engine, "_perform") as perform:
                outcome = h.engine.tick()
        finally:
            held_lock.release()
        perform.assert_not_called()
        assert outcome is TickOutcome.NO_ACTION
        delay = h.engine._next_delay(outcome)
        # A TRANSIENT WAITING is well past the settle floor already, so
        # arming on `write_time + floor + margin` (already behind `now`)
        # would spin `_next_delay` at its own 0.1s floor instead of
        # actually waiting out the margin.
        assert LOGIN_RESTORE_RECHECK_MARGIN_S / 2 < delay <= (
            LOGIN_RESTORE_RECHECK_MARGIN_S
        ), "a transient WAITING must not spin at the 0.1s floor"

    @pytest.mark.parametrize("renews", [False, True], ids=["cli", "tui"])
    def test_a_dry_run_decides_where_it_may_not_restore(
        self, temp_home: Path, renews: bool,
    ):
        """``cswap auto --dry-run``, a demoted engine and the TUI's view write
        no login, and go on with the pass about the signed-in account. Nothing
        would clear a suppressed restore sooner, so no recheck is armed."""
        h = EngineHarness(temp_home)
        h.engine.dry_run = True
        h.engine.renews_in_dry_run = renews
        login = self._seed_settle_candidate(h, age_s=10.0)

        h.tick_with_usage({"1": _usage(10.0), "2": _usage(100.0)})

        poll = next(e for e in h.events if isinstance(e, PollEvent))
        assert poll.active["number"] == 2
        assert [e.to_ref["number"] for e in h.events if e.kind == "switch"] == [1]
        assert h.switcher._read_credentials() == login
        assert h.engine._settle_wait_until is None

    def test_a_dry_run_waits_under_the_settle_floor(self, temp_home: Path):
        h = EngineHarness(temp_home)
        h.engine.dry_run = True
        self._seed_settle_candidate(h, age_s=LOGIN_RESTORE_SETTLE_FLOOR_S - 1)

        assert h.engine.tick() is TickOutcome.NO_ACTION
        assert h.events == []
        assert h.engine._settle_wait_until is not None

    def test_stop_never_clears_the_write_suppression(
        self, temp_home: Path,
    ):
        """`stop()` leaves the flag alone: cleared from the caller's thread, a
        tick already past its `_stop` gates would write.
        """
        h = EngineHarness(temp_home)
        h.engine.dry_run = True
        self._seed_settle_candidate(h, age_s=10.0)  # A = 1, N = 2
        with patch.object(h.engine, "_perform") as perform:
            h.engine.tick()
        perform.assert_not_called()
        assert h.switcher._login_writes is LoginWrites.NONE
        h.engine.stop()
        assert h.switcher._login_writes is LoginWrites.NONE, (
            "stop() must never clear the write suppression -- only this "
            "engine's own tick, on its own thread, ever does"
        )
        result: dict[str, LoginRestoreOutcome] = {}
        other_thread = threading.Thread(
            target=lambda: result.setdefault(
                "outcome", h.switcher._settle_login_restore()
            )
        )
        other_thread.start()
        other_thread.join()
        assert result["outcome"] is LoginRestoreOutcome.RESTORED, (
            "a different thread's restore must not be suppressed by this "
            "engine's own flag"
        )
        live_now = h.switcher._read_credentials()
        a_backup = h.switcher._read_account_credentials("1", "a@example.com")
        assert oauth.credential_fingerprint(live_now) == oauth.credential_fingerprint(
            a_backup
        ), "the restore must put A's own backup back on live"

    def test_run_loop_clears_the_write_suppression_on_a_reused_thread(
        self, temp_home: Path,
    ):
        """The flag is thread-local, so `stop()` (the sibling test
        above) correctly never touches it -- but the TUI's worker threads
        all come from Textual's one shared default executor
        (`run_in_executor(None, ...)`): a stopped engine's own thread is
        handed straight to the next refresh or user-initiated switch.
        A `run_loop` `finally` that clears the flag only on the
        unhandled-error/consumer-gone paths would leave a `stop()`-ped dry-run
        engine's True on its own thread for whatever runs there next."""
        from concurrent.futures import ThreadPoolExecutor

        h = EngineHarness(temp_home)
        h.engine.dry_run = True
        self._seed_settle_candidate(h, age_s=10.0)  # A = 1, N = 2
        tick_done = threading.Event()
        real_tick = h.engine.tick

        def tick_and_signal():
            result = real_tick()
            tick_done.set()
            return result

        h.engine.tick = tick_and_signal
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            run = executor.submit(h.engine.run_loop)
            assert tick_done.wait(5.0), "premise: the engine ticked once"
            h.engine.stop()
            assert run.result(timeout=5.0) == 0
            outcome = executor.submit(
                h.switcher._settle_login_restore
            ).result(timeout=5.0)
        finally:
            executor.shutdown(wait=True)
        assert outcome is LoginRestoreOutcome.RESTORED, (
            "a stopped engine's own write suppression must not survive "
            "onto the next job its thread runs"
        )

    def test_next_delay_rechecks_after_the_polls_own_collect_queues_a_settle(
        self, temp_home: Path, monkeypatch,
    ):
        """`_next_delay` checks `_settle_wait_until`
        BEFORE calling `_respect_poll_plan` -- but `_respect_poll_plan`'s own
        collect (`usage_entries_by_account`, whose `_collect_usage_entries`
        runs `_resync_rotated_backup`'s no-drift adopt) can itself make a
        restore pending ON DISK, with no signal reaching `_settle_wait_until`
        set before that call ran. A recheck after the delay is computed must
        still catch the fresh candidate and cap the sleep near the settle
        floor, not hand back the ordinary cadence."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com", expires_at=99_999_999_999_999)
        h.seed(2, "z@example.com")  # N's own backup starts stale ("rt-2")
        h.set_active(1)  # A = 1
        login = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 99_999_999_999_999}})
        h.switcher._write_credentials(login)  # fresh write: under the floor
        (h.temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "z@example.com",
                              "accountUuid": "uuid-2"},
        }))

        def _collect_adopts(fetch=None, *, scheduled=False):
            # The shape `_resync_rotated_backup`'s no-drift return leaves:
            # N's own backup adopts the live login mid-collect. Attributed:
            # this is slot 2's own (z@example.com's) login.
            h.switcher._write_account_credentials(
                "2", "z@example.com", login, attributed=True,
            )
            return {}

        monkeypatch.setattr(h.switcher, "usage_entries_by_account", _collect_adopts)
        h.engine._settle_wait_until = None
        delay = h.engine._next_delay(TickOutcome.NO_ACTION)
        assert delay <= LOGIN_RESTORE_SETTLE_FLOOR_S + LOGIN_RESTORE_RECHECK_MARGIN_S, (
            "a settle candidate that appeared inside `_respect_poll_plan`'s "
            "own collect must cap the sleep near the settle floor, not the "
            "ordinary cadence"
        )
        live_now = h.switcher._read_credentials()
        assert oauth.credential_fingerprint(live_now) == oauth.credential_fingerprint(
            login
        ), (
            "the fresh write is still under the settle floor, so this "
            "recheck must answer WAITING, not perform the restore early"
        )

    def test_next_delay_never_writes_once_stopped(
        self, temp_home: Path,
    ):
        """`run_loop` calls
        `_next_delay` on the tick's own thread AFTER `tick()` has returned
        -- `stop()` (a successor's SIGTERM, or the TUI's toggle) can land
        in that gap and already have handed LIVE away by the time this
        recheck runs. Unlike `_respect_poll_plan` just above it (stop-gated
        for the identical reason), this recheck had no `_stop` check of its
        own and could still perform the full restore write for an engine
        that no longer holds LIVE."""
        h = EngineHarness(temp_home)
        login = self._seed_settle_candidate(h, age_s=10.0)
        h.engine._stop.set()
        h.engine._next_delay(TickOutcome.NO_ACTION)
        live_now = h.switcher._read_credentials()
        assert oauth.credential_fingerprint(live_now) == oauth.credential_fingerprint(
            login
        ), "a stopped engine's delay computation must never perform the restore"

    def test_next_delay_recheck_swallows_a_raise(
        self, temp_home: Path,
    ):
        """The recheck
        calls `_settle_or_arm_wait` outside any try -- its settle's own
        pre-try reads (`_get_sequence_data()` on a torn `sequence.json`)
        can raise, and unguarded that would escape `_next_delay` into
        `run_loop`'s catch-all as a second ErrorEvent for the same tick.
        Guarded the same way `_respect_poll_plan` guards itself just above
        it: best-effort, the unshortened delay already computed stays
        safe."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.set_active(1)
        with patch.object(
            h.engine, "_settle_or_arm_wait",
            side_effect=RuntimeError("torn sequence.json"),
        ):
            delay = h.engine._next_delay(TickOutcome.NO_ACTION)  # must not raise
        assert delay > 0


class TestARefusedAccountIsBarredFromTheEnginesPick:
    """The pin's refusal entry (`switch(current_refused=True)`) leaves the
    account the API refused and marks it for `REFUSAL_BAR_S`. The mark lives
    in the usage store, so the engine in ANOTHER process reads it as
    `UsageEntry.refused_until`, and bars the account from its landing pick the
    way `overload_backoff` bars an account it escaped: every trigger skips it,
    and only an escape with nowhere else to go releases the bar."""

    IDENT = {
        "1": ("a@example.com", ""),
        "2": ("b@example.com", ""),
        "3": ("c@example.com", ""),
    }

    @pytest.mark.parametrize(
        "active_pct,advance,left_pct,landed,reasons",
        [
            # proactive: the bar holds, and is the tick's one and last reason
            (95.0, 0.0, 10.0, 2, ["account-refused"]),
            (95.0, REFUSAL_BAR_S + 1, 10.0, 1, []),  # the mark has expired
            (100.0, 0.0, 10.0, 1, []),  # at-limit, nowhere else: it releases
            # the marked account was never a landing spot: not the bar's doing
            (95.0, 0.0, 98.0, 2, ["no-qualifying-candidate"]),
        ],
    )
    def test_the_bar_holds_until_it_expires_and_never_strands_an_escape(
        self, harness, active_pct, advance, left_pct, landed, reasons
    ):
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        harness.switcher.set_account_disabled("3", True)
        # The entry the pin calls: leaves 1 for 2, though 1 reads healthier.
        with patch.object(
            harness.switcher, "_usage_by_account",
            return_value={"1": _usage(5.0), "2": _usage(10.0)},
        ):
            result = harness.switcher.switch(
                strategy="best", json_output=True, current_refused=True
            )
        assert result["to"]["number"] == 2
        harness.clock.advance(advance)
        harness.events.clear()

        # Entries as the real store holds them: the mark rides in `refused_until`.
        marks = harness.switcher._usage_store.entries(self.IDENT)
        outcome = harness.tick_with_entries({
            n: replace(
                _entry_for(v, harness.clock.now),
                refused_until=marks[n].refused_until,
            )
            for n, v in {"1": _usage(left_pct), "2": _usage(active_pct)}.items()
        })

        assert harness.active_number() == landed
        assert (outcome is TickOutcome.SWITCHED) == (landed == 1)
        holds = [e for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert [e.reason for e in holds] == reasons
        # Said once, and last: nothing else the tick emitted follows it.
        assert not reasons or harness.events[-1] is holds[-1]
        if reasons == ["account-refused"]:
            assert "Account-1" in holds[0].detail


class TestCacheAwareRules:
    """The cache-aware strategy's pure rules. The pin calls them
    in-process; the engine's own switching never reads the toggle."""

    DUE = dict(idle_s=3300, pings_since_request=0, ttl_s=3600,
               prefix_est=20_000, slot_kept=True)

    @pytest.mark.parametrize("override, due, why", [
        ({}, True, ""),
        ({"pings_since_request": 1}, True, ""),
        ({"idle_s": 7200, "ttl_s": 86400}, True, ""),
        ({"ttl_s": 300}, False, "5 min"),
        ({"ttl_s": 3599.9}, False, "5 min"),
        ({"idle_s": 3299.9}, False, "idle"),
        ({"pings_since_request": 2}, False, "pings"),
        ({"prefix_est": 19_999}, False, "prefix"),
        ({"slot_kept": False}, False, "kept"),
    ])
    def test_keepalive_due(self, override, due, why):
        got_due, got_why = autoswitch.keepalive_due(**{**self.DUE, **override})
        assert got_due is due
        assert (why in got_why) if why else got_why == ""

    @pytest.mark.parametrize("strategy, cache_aware, want", [
        ("dynamic", True, True), ("dynamic", False, False),
        ("consume-first", True, False), ("best", True, False),
    ])
    def test_cache_aware_active_needs_dynamic_and_the_toggle(
        self, strategy, cache_aware, want
    ):
        settings = AutoSwitchSettings(strategy=strategy, cache_aware=cache_aware)
        assert autoswitch.cache_aware_active(settings) is want


class TestWeeklyThreshold:
    """`autoswitch.weeklyThreshold`: a separate switch line for the 7d and
    per-model windows, applied where the engine compares (lines.py) while
    every logged number stays raw.

    Fleet shapes are yunjeongiya's on #355: two accounts, threshold 85 —
    account 3 at 5h 5 / 7d 93 was evacuated three ticks running (93 >= 85)
    onto account 2 at 5h 95, which then hit its limit.

    Not covered here, by design: with EVERY account over its lines the
    all-above escape ranks by raw room, not by these lines
    (`TestAllAboveRoomIsDistanceToTheLimit`, #342 / PR #473). An account over
    BOTH its lines reports the reset of the window with the least policy
    headroom although it stays over on the other (T85/W97: 5h 99 resetting
    in an hour beside 7d 98 resetting in days); only the no-return bar's
    release reads that reset, and a release never chooses the target.
    """

    _EMAILS = {1: "a@example.com", 2: "b@example.com", 3: "c@example.com"}

    def _harness(self, temp_home, accounts=(1, 2), **settings_kwargs):
        # `best` is what these lines were written against; the default is consume-first.
        kwargs = dict(
            strategy="best", threshold=85.0, weekly_threshold=97.0, hysteresis_pct=10.0
        )
        kwargs.update(settings_kwargs)
        h = EngineHarness(temp_home, **kwargs)
        for num in accounts:
            h.seed(num, self._EMAILS[num])
        h.make_live(self._EMAILS[accounts[0]], accounts[0])
        return h

    @staticmethod
    def _reasons(h):
        return [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]

    @staticmethod
    def _details(h):
        return [e.detail for e in h.events if isinstance(e, NoSwitchEvent)]

    def test_s1_a_weekly_window_under_its_own_line_holds(self, temp_home):
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({"1": _usage7(5, 93), "2": _usage7(95, 47)})
        assert outcome is TickOutcome.NO_ACTION
        assert self._reasons(h) == ["below-threshold"]
        # The detail quotes the comparison made: that window, its own line.
        assert self._details(h) == ["7d 93% < 97%"]
        poll = next(e for e in h.events if isinstance(e, PollEvent))
        payload = poll.to_json()
        assert payload["windowsPct"]["1"] == {"5h": 5.0, "7d": 93.0}  # raw
        assert payload["headroomPct"]["1"] == 7.0                      # raw
        assert payload["threshold"] == 85.0
        assert payload["weeklyThreshold"] == 97.0
        assert "Account-1 (a@example.com): 7d 93% used (switch at 97%)" in poll.human()
        assert "#2: 5h 95% · 7d 47%" in poll.human()                   # raw

    def test_poll_event_omits_the_weekly_line_when_unset(self, temp_home):
        h = self._harness(temp_home, weekly_threshold=None)
        h.tick_with_usage({"1": _usage7(42, 10), "2": _usage7(5, 5)})
        poll = next(e for e in h.events if isinstance(e, PollEvent))
        assert "weeklyThreshold" not in poll.to_json()
        assert "5h 42% used (switch at 85%)" in poll.human()

    def test_poll_event_human_names_the_binding_window_and_its_line(self):
        active = {"number": 1, "email": "a@example.com"}
        with_windows = PollEvent(
            active=active, headroom={"1": 7.0}, threshold=85.0,
            windows={"1": {"5h": 5.0, "7d": 93.0}}, weekly_threshold=97.0,
        )
        assert "7d 93% used (switch at 97%)" in with_windows.human()
        # No window data (older stores, sentinels): the account-wide form.
        bare = PollEvent(active=active, headroom={"1": 7.0}, threshold=85.0,
                         weekly_threshold=97.0)
        assert "93% used (switch at 85%)" in bare.human()
        default = PollEvent(
            active=active, headroom={"1": 58.0}, threshold=90.0,
            windows={"1": {"5h": 42.0, "7d": 10.0}},
        )
        assert "5h 42% used (switch at 90%)" in default.human()

    def test_s2_a_weekly_bound_candidate_is_taken_over_a_5h_bound_active(
        self, temp_home
    ):
        # Raw headroom 7 vs 5 fails the margin and parks on the 95% account
        # until at-limit; policy headroom 18.5 vs 5 moves.
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({"1": _usage7(95, 47), "2": _usage7(5, 93)})
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2
        switch = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "proactive"

    def test_s2_control_the_same_fleet_parks_without_a_weekly_line(self, temp_home):
        h = self._harness(temp_home, weekly_threshold=None)
        outcome = h.tick_with_usage({"1": _usage7(95, 47), "2": _usage7(5, 93)})
        assert outcome is TickOutcome.BLOCKED
        assert self._reasons(h) == ["no-qualifying-candidate"]

    def test_an_active_over_its_weekly_line_still_clears_hysteresis(self, temp_home):
        # A two-anchor rescale left 7d 98 at 14 policy points against a
        # 5h 80 candidate's 20 (5.9 < 10: parked until at-limit, where
        # today's engine switches). The third anchor sends the over-line band
        # to 0 at exhaustion: 10 vs 20.
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({"1": _usage7(5, 98), "2": _usage7(80, 47)})
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    @pytest.mark.parametrize("pct5", [86.7, 86.8])
    def test_the_binding_flip_is_continuous(self, temp_home, pct5):
        # Both 5.0 policy points: choosing the window by one score and
        # ranking by another made the second read 13.2 and refuse.
        h = self._harness(temp_home)
        outcome = h.tick_with_usage({"1": _usage7(pct5, 99), "2": _usage7(80, 10)})
        assert outcome is TickOutcome.SWITCHED

    def test_the_exact_boundary_at_the_weekly_line(self, temp_home):
        # T92/W86/hyst 10: the active sits exactly AT its weekly line (8.0
        # policy points) and the candidate exactly `hysteresis` better (18.0).
        h = self._harness(temp_home, threshold=92.0, weekly_threshold=86.0)
        outcome = h.tick_with_usage({"1": _usage7(0, 86), "2": _usage7(82, 0)})
        assert outcome is TickOutcome.SWITCHED

    @pytest.mark.parametrize(
        "pct7,expected", [(96.9, TickOutcome.NO_ACTION), (97.0, TickOutcome.SWITCHED)]
    )
    def test_s3_the_weekly_window_binds_exactly_at_its_line(
        self, temp_home, pct7, expected
    ):
        h = self._harness(temp_home)
        assert h.tick_with_usage({"1": _usage7(5, pct7), "2": _usage7(5, 5)}) is expected

    @pytest.mark.parametrize(
        "pct7,expected", [(97.0, TickOutcome.BLOCKED), (96.9, TickOutcome.SWITCHED)]
    )
    def test_s3_a_candidate_at_its_weekly_line_is_not_landable(
        self, temp_home, pct7, expected
    ):
        h = self._harness(temp_home)
        assert h.tick_with_usage({"1": _usage7(95, 10), "2": _usage7(5, pct7)}) is expected

    @pytest.mark.parametrize("base", [90.0, 95.0])
    @pytest.mark.parametrize("window", ["5h", "7d"])
    @pytest.mark.parametrize(
        "offset,expected",
        [(-0.1, TickOutcome.NO_ACTION), (0.0, TickOutcome.SWITCHED)],
    )
    def test_s4_with_weekly_unset_the_trigger_flips_where_the_scalar_did(
        self, temp_home, base, window, offset, expected
    ):
        """The backward-compatibility control (PR #329's shape): with no
        weekly line every window's line IS the threshold, on the boundary,
        on both windows, and on a non-default threshold."""
        h = self._harness(temp_home, threshold=base, weekly_threshold=None)
        pct = base + offset
        active = _usage7(pct, 0) if window == "5h" else _usage7(0, pct)
        assert h.tick_with_usage({"1": active, "2": _usage7(0, 0)}) is expected

    def _fetch_sets(self, h, active_usage, **lines):
        entries = {
            n: _entry_for(active_usage if n == "1" else _usage7(10, 10), h.clock.now)
            for n in ("1", "2", "3")
        }
        with patch.object(
            h.switcher, "usage_entries_by_account", return_value=entries
        ) as collect:
            h.engine._collect_scheduled_usage("1", **lines)
        return [c.kwargs.get("fetch") for c in collect.call_args_list]

    def test_s5_escalation_is_measured_against_each_windows_own_line(self, temp_home):
        h = self._harness(temp_home, accounts=(1, 2, 3))
        full = {"1", "2", "3"}
        lines = dict(threshold=85.0, weekly_threshold=97.0)
        assert full in self._fetch_sets(h, _usage7(20, 83), **lines)      # 83 >= 97 - 15
        assert full not in self._fetch_sets(h, _usage7(20, 81), **lines)  # 81 < 82
        assert full in self._fetch_sets(h, _usage7(20, 81), threshold=85.0)  # one line: 81 >= 70
        # No threshold passed: BOTH lines come from the engine's own settings.
        assert full not in self._fetch_sets(h, _usage7(20, 81))

    def test_the_phase2_refetch_reads_fresh_windows(self, temp_home):
        # consume-first decides on the stored snapshot, then re-decides on a
        # full refetch: a candidate that crossed its weekly line since the
        # snapshot must not be landed on.
        h = self._harness(temp_home, accounts=(1, 2, 3), strategy="consume-first")
        # 7d 80% stored: room enough under the 97 line for consume-first to
        # pick it on the snapshot, so the refetch is what must reject it.
        stored = {
            "1": _usage7(5, 50, _R_LATER),
            "2": _usage7(5, 80, _R_SOON),
            "3": _usage7(5, 50, _R_LATEST),
        }
        fresh = {**stored, "2": _usage7(5, 97, _R_SOON)}
        fetch_sets: list[set] = []

        def collect(fetch=None, **_kwargs):
            requested = set(fetch or ())
            fetch_sets.append(requested)
            view = fresh if requested == {"1", "2", "3"} else stored
            return {num: _entry_for(v, h.clock.now) for num, v in view.items()}

        with patch.object(h.switcher, "usage_entries_by_account", side_effect=collect):
            outcome = h.engine.tick()
        assert outcome is TickOutcome.NO_ACTION
        assert h.active_number() == 1
        assert self._reasons(h) == ["already-consuming-soonest"]
        assert fetch_sets.count({"1", "2", "3"}) == 1  # phase 2 fired once

    def test_s6_exhaustion_is_physical(self, temp_home):
        h = self._harness(temp_home)
        reset = _iso_at(h.clock.now + 3600)
        outcome = h.tick_with_usage({"1": _usage7(5, 100, reset), "2": _usage7(5, 5)})
        assert outcome is TickOutcome.SWITCHED
        switch = next(e for e in h.events if isinstance(e, SwitchEvent))
        assert switch.trigger == "at-limit"

    def test_s6_an_exhausted_weekly_window_is_never_a_target(self, temp_home):
        h = self._harness(temp_home, accounts=(1, 2, 3))
        far = _iso_at(h.clock.now + 5 * 86400)
        outcome = h.tick_with_usage({
            "1": _usage7(95, 10), "2": _usage7(5, 100, far), "3": _usage7(5, 50),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3

    def test_s6_the_all_exhausted_sleep_is_unchanged(self, temp_home):
        # The ACTIVE returns first, so there is nowhere sooner to be: the spent
        # wall switch (the next test) does not fire and the fleet is blocked.
        h = self._harness(temp_home)
        r1, r2 = h.clock.now + 3600, h.clock.now + 7200
        outcome = h.tick_with_usage({
            "1": _usage7(5, 100, _iso_at(r1)), "2": _usage7(5, 100, _iso_at(r2)),
        })
        assert outcome is TickOutcome.BLOCKED
        assert any(isinstance(e, AllExhaustedEvent) for e in h.events)
        assert h.engine._sleep_until_ts == pytest.approx(r1 + poll_policy.RESET_SLACK_S)

    def test_s6b_an_exhausted_fleet_moves_to_the_peer_that_returns_sooner(
        self, temp_home
    ):
        h = self._harness(temp_home)
        r1, r2 = h.clock.now + 7200, h.clock.now + 3600
        outcome = h.tick_with_usage({
            "1": _usage7(5, 100, _iso_at(r1)), "2": _usage7(5, 100, _iso_at(r2)),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_s7_the_lines_come_from_the_settings_object_not_the_file(self, temp_home):
        # The #355 anchor bug class: an engine running `--threshold 85` while
        # the file says 90, with the file's weekly line set to something that
        # would evacuate 7d 93 if anything read it.
        from claude_swap.settings import set_setting

        h = self._harness(temp_home)
        set_setting(h.switcher.backup_dir, "autoswitch.threshold", "90")
        set_setting(h.switcher.backup_dir, "autoswitch.weeklyThreshold", "50")
        outcome = h.tick_with_usage({"1": _usage7(5, 93), "2": _usage7(95, 47)})
        assert outcome is TickOutcome.NO_ACTION
        assert self._details(h) == ["7d 93% < 97%"]
        assert h.switcher._poll_inputs_override == (85.0, 97.0, ())

    @pytest.mark.parametrize(
        "active,expected,detail",
        [
            (_usage7(10, 85), TickOutcome.SWITCHED, None),
            (_usage7(85, 10), TickOutcome.NO_ACTION, "5h 85% < 90%"),
        ],
    )
    def test_a_weekly_line_below_the_5h_line_is_honoured(
        self, temp_home, active, expected, detail
    ):
        # "Keep a weekly reserve": T90/W80 is a legitimate policy.
        h = self._harness(temp_home, threshold=90.0, weekly_threshold=80.0)
        assert h.tick_with_usage({"1": active, "2": _usage7(5, 5)}) is expected
        if detail is not None:
            assert self._details(h) == [detail]

    @pytest.mark.parametrize(
        "fable,weekly,expected,detail",
        [
            (90.0, 97.0, TickOutcome.NO_ACTION, "Fable 90% < 97%"),
            (97.0, 97.0, TickOutcome.SWITCHED, None),
            (90.0, None, TickOutcome.SWITCHED, None),
        ],
    )
    def test_a_scoped_window_uses_the_weekly_line(
        self, temp_home, fable, weekly, expected, detail
    ):
        h = self._harness(temp_home, weekly_threshold=weekly, model="Fable")
        outcome = h.tick_with_usage({"1": _model_usage(5, fable), "2": _model_usage(5, 5)})
        assert outcome is expected
        if detail is not None:
            assert self._details(h) == [detail]

    @pytest.mark.parametrize(
        "pct7,expected", [(93.0, TickOutcome.BLOCKED), (90.0, TickOutcome.SWITCHED)]
    )
    def test_hysteresis_is_measured_in_policy_headroom(self, temp_home, pct7, expected):
        # Active 5h 90 -> 10 policy points. 7d 93 -> 18.5 (8.5 short of the
        # margin); 7d 90 -> 21.1. Raw headroom (10 vs 7 / 10) refuses both.
        h = self._harness(temp_home)
        assert h.tick_with_usage({"1": _usage7(90, 10), "2": _usage7(5, pct7)}) is expected

    def test_ranking_sorts_by_policy_headroom(self, temp_home):
        h = self._harness(temp_home, accounts=(1, 2, 3))
        outcome = h.tick_with_usage({
            "1": _usage7(95, 10), "2": _usage7(75, 10), "3": _usage7(5, 80),
        })
        assert outcome is TickOutcome.SWITCHED
        # 29.9 policy points beat 25; raw headroom (20 < 25) would pick 2.
        assert h.active_number() == 3

    def test_the_census_reads_each_windows_own_line(self, temp_home):
        # A single-line census would call 7d 93 "over" too and flip to the
        # all-above regime, where neither 7 nor 2 points of room clears the
        # margin against the active's 8, so it would hold instead of taking 2.
        h = self._harness(temp_home, accounts=(1, 2, 3))
        outcome = h.tick_with_usage({
            "1": _usage7(92, 10),
            "2": _usage7(5, 93, _R_LATEST),
            "3": _usage7(5, 98, _R_SOON),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 2

    def test_the_consume_first_hold_names_the_window(self, temp_home):
        h = self._harness(temp_home, accounts=(1,), strategy="consume-first")
        assert h.tick_with_usage({"1": _usage7(5, 93)}) is TickOutcome.NO_ACTION
        assert self._reasons(h) == ["below-threshold"]
        assert self._details(h) == ["7d 93% < 97%"]

    def test_the_no_return_release_reads_the_barred_accounts_own_lines(self, temp_home):
        h = self._harness(temp_home)
        state = {"lastSwitchFrom": "2"}
        usage = {"2": _usage7(5, 93)}
        released = h.engine._no_return_account(
            "proactive", state, {"2": 7.0}, None, True, h.settings, None, usage=usage
        )
        assert released is None
        held = h.engine._no_return_account(
            "proactive", state, {"2": 7.0}, None, True,
            AutoSwitchSettings(threshold=85.0), None, usage=usage,
        )
        assert held == "2"

    def test_the_failover_landing_leg_reads_the_peers_own_lines(self):
        class Fake(AutoSwitchEngine):
            def __init__(self):
                self._models = ()   # no self.settings: the parameter must do

        e = Fake()
        state = {
            "lastSwitchFrom": "1",
            "leftHeadroom": None,
            "leftRecoveryAt": None,
            "leftTrigger": "failover",
        }
        usage = {"1": _usage7(5, 93), "2": _usage7(95, 10)}
        headroom = {"1": 7.0}
        now = 1_000_000.0
        assert e._left_account_recovered(
            state, usage, headroom, 5.0,
            AutoSwitchSettings(threshold=85.0, weekly_threshold=97.0), now, "2",
        ) is True
        assert e._left_account_recovered(
            state, usage, headroom, 5.0, AutoSwitchSettings(threshold=85.0), now, "2",
        ) is False

    def test_binding_recovery_reads_the_window_with_the_least_policy_headroom(self):
        from claude_swap.autoswitch import _binding_recovery_ts

        now = 1_000_000.0
        usage = {
            "five_hour": {"pct": 90.0, "resets_at": _iso_at(now + 3600)},
            "seven_day": {"pct": 93.0, "resets_at": _iso_at(now + 100 * 3600)},
        }
        assert _binding_recovery_ts(
            usage, (), now, threshold=85.0, weekly_threshold=97.0
        ) == pytest.approx(now + 3600)
        # Today's max-pct answer without a weekly line.
        assert _binding_recovery_ts(usage, (), now) == pytest.approx(now + 100 * 3600)
        with pytest.raises(ValueError):
            _binding_recovery_ts(usage, (), now, weekly_threshold=97.0)

    def test_apply_threshold_keeps_the_weekly_pin(self, temp_home):
        h = self._harness(temp_home)
        h.engine.apply_threshold(72.0)
        assert h.switcher._poll_inputs_override == (72.0, 97.0, ())
        assert h.engine.settings.weekly_threshold == 97.0


def _header_usage(**windows) -> dict:
    """A setup-token header-probe reading (``source: headers``)."""
    return {**windows, "source": oauth.USAGE_SOURCE_HEADERS}


class TestHeaderProbeReadings:
    """Setup-token readings from rate-limit headers decide only when complete,
    and a refused probe never becomes a healthy landing spot."""

    def test_partial_reading_is_not_a_target(self, harness):
        # #2 shows only a 5h window at 5% (no 7d header): unknown, not 95%
        # headroom, so the switch lands on the measured #3.
        outcome = harness.tick_with_usage({
            "1": _usage(95),
            "2": _header_usage(five_hour={"pct": 5.0}),
            "3": _usage(40),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_complete_reading_is_a_target(self, harness):
        outcome = harness.tick_with_usage({
            "1": _usage(95),
            "2": _header_usage(five_hour={"pct": 5.0}, seven_day={"pct": 5.0}),
            "3": _usage(40),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_weekly_only_active_reading_does_not_fail_over(self, harness):
        # No 5h header (Ultra): the 7d reading decides, not unknown three ticks.
        harness.engine.settings = replace(harness.engine.settings, strategy="best")
        for _ in range(3):
            outcome = harness.tick_with_usage({
                "1": _header_usage(seven_day={"pct": 50.0}),
                "2": _usage(10),
                "3": _usage(10),
            })
            assert outcome is TickOutcome.NO_ACTION
        assert harness.active_number() == 1
        reasons = [e.reason for e in harness.events if isinstance(e, NoSwitchEvent)]
        assert reasons == ["below-threshold"] * 3

    def test_weekly_only_reading_is_a_target(self, harness):
        outcome = harness.tick_with_usage({
            "1": _usage(95),
            "2": _header_usage(seven_day={"pct": 0.0}),
            "3": _usage(40),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 2

    def test_rejected_probe_is_not_a_target(self, harness):
        outcome = harness.tick_with_usage({
            "1": _usage(95),
            "2": _header_usage(
                five_hour={"pct": 5.0},
                seven_day={"pct": 5.0},
                rejected={"retry_after_s": 600.0, "resets_at": _iso_at(
                    harness.clock.now + 600
                )},
            ),
            "3": _usage(40),
        })
        assert outcome is TickOutcome.SWITCHED
        assert harness.active_number() == 3

    def test_fable_switching_needs_the_fable_bucket(self, temp_home):
        h = EngineHarness(temp_home, model="Fable")
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.seed(3, "c@example.com")
        h.make_live("a@example.com", 1)
        outcome = h.tick_with_usage({
            "1": _model_usage(5, 100),
            # No 7d_oi header: Fable headroom unknown, so not a target.
            "2": _header_usage(five_hour={"pct": 5.0}, seven_day={"pct": 0.0}),
            "3": _model_usage(5, 60),
        })
        assert outcome is TickOutcome.SWITCHED
        assert h.active_number() == 3


class _TickingClock(FakeClock):
    """Strictly increasing, as wall time is: two reports never share a stamp."""

    def __call__(self) -> float:
        self.now += 1e-6
        return self.now


class TestReportReply:
    """`report_reply`: another process reports what a reply said, and the live
    engine decides on it."""

    @pytest.fixture(autouse=True)
    def _fast_polls(self, monkeypatch):
        monkeypatch.setattr(autoswitch, "REPORT_POLL_S", 0.005)
        monkeypatch.setattr(autoswitch, "REPORT_ANSWER_POLL_S", 0.005)
        monkeypatch.setattr(autoswitch, "REPORT_WAIT_S", 5.0)

    @pytest.fixture
    def h(self, harness, no_usage_fetch):
        clock = _TickingClock()
        harness.clock = harness.engine.clock = harness.switcher._usage_store.clock = clock
        assert harness.engine._live_lock is not None, "premise: this engine is LIVE"
        self._usage_rows(harness, {"1": _usage(5.0), "2": _usage(30.0), "3": _usage(50.0)})
        return harness

    @staticmethod
    def _ids(*nums):
        emails = {"1": "a@example.com", "2": "b@example.com", "3": "c@example.com"}
        return {n: (emails[n], "") for n in nums or emails}

    def _usage_rows(self, h, usage):
        h.switcher._usage_store.record(
            {n: FetchRecord(usage=u) for n, u in usage.items()}, self._ids(*usage)
        )

    def _entry(self, h, num):
        return h.switcher._usage_store.entries(self._ids(num))[num]

    @staticmethod
    def _caller(h):
        """The reporting process's own switcher, on the same store."""
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._usage_store.clock = h.clock
        assert switcher.backup_dir == h.switcher.backup_dir
        return switcher

    def _report(self, h, number, kind, **kw):
        return autoswitch.report_reply(self._caller(h), number, kind, **kw)

    def _leave(self, h, monkeypatch, kind, number="1", **kw):
        """Report while the LIVE engine is not looking: the caller gives up."""
        with monkeypatch.context() as m:
            m.setattr(autoswitch, "REPORT_WAIT_S", 0.02)
            self._report(h, number, kind, **kw)

    @staticmethod
    def _overlay(monkeypatch, num, sentinel):
        """Make slot ``num`` read with the collector's ``sentinel``."""
        real = ClaudeAccountSwitcher.usage_entries_by_account

        def entries(switcher, **kw):
            out = real(switcher, **kw)
            out[num] = replace(out[num], sentinel=sentinel)
            return out

        monkeypatch.setattr(ClaudeAccountSwitcher, "usage_entries_by_account", entries)

    @staticmethod
    @contextmanager
    def _running(engine):
        """``engine.run_loop`` in a thread, yielded once it sleeps. ``delays``
        holds every sleep it asked for; ``asleep`` is set at each."""
        delays: list[float] = []
        asleep = threading.Event()
        real_wait = engine._wake.wait

        def wait(delay=None):
            delays.append(delay)
            asleep.set()
            return real_wait(delay)

        with patch.object(engine._wake, "wait", wait):
            thread = threading.Thread(target=engine.run_loop, daemon=True)
            thread.start()
            try:
                assert asleep.wait(5)
                yield delays, asleep
            finally:
                engine.stop()
                thread.join(5)
                assert not thread.is_alive()

    @staticmethod
    def _switches(h):
        return [e for e in h.events if isinstance(e, SwitchEvent)]

    @staticmethod
    def _until(predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            assert time.monotonic() < deadline
            time.sleep(0.005)

    def test_a_limit_on_the_active_wakes_the_engine_which_leaves(self, h):
        with self._running(h.engine) as (delays, _):
            answer = self._report(
                h, "1", "limit", reset=h.clock.now + 3600, claim="five_hour"
            )
            assert delays[0] >= 30  # it was asleep on a long delay

        assert answer == {"moved": True, "until": None}
        assert h.active_number() == 2
        assert [e.trigger for e in self._switches(h)] == ["at-limit"]

    def test_with_no_engine_the_fact_is_stored_and_nothing_switches(self, h):
        h.engine.stop()
        reset = h.clock.now + 1000

        answer = self._report(h, "1", "limit", reset=reset, claim="seven_day")

        assert answer == {"moved": False, "until": pytest.approx(reset)}
        assert self._entry(h, "1").walled_window == "7d"
        assert h.active_number() == 1
        assert "report" not in h.state()

    def test_a_dry_run_engine_does_not_hear_a_report(self, h):
        h.engine.stop()
        engine = h._make_engine(dry_run=True)
        reset = h.clock.now + 1000
        with self._running(engine) as (delays, _):
            answer = self._report(h, "1", "limit", reset=reset)
            # One a LIVE engine left behind: a dry run does not take it up.
            report = {"at": h.clock.now, "number": "1", "kind": "refused"}
            engine._mutate_state(lambda state: state.update(report=report))
            assert engine._unheard_report() is None
            assert len(delays) == 1

        assert answer == {"moved": False, "until": pytest.approx(reset)}
        assert "reportAnswer" not in h.state()
        assert h.active_number() == 1

    def test_every_account_full_answers_with_the_engines_next_look(self, h):
        now = h.clock.now
        # The active returns first, so the engine has nowhere better to go.
        self._usage_rows(h, {
            "1": _usage(100.0, _iso_at(now + 3000)),
            "2": _usage(100.0, _iso_at(now + 5000)),
            "3": _usage(100.0, _iso_at(now + 8000)),
        })
        with self._running(h.engine):
            answer = self._report(h, "1", "limit", reset=now + 3000)

        look = now + 3000 + autoswitch.RESET_SLACK_S
        assert answer == {"moved": False, "until": pytest.approx(look, abs=1)}

    def test_a_live_engine_that_does_not_answer_is_waited_for_only_so_long(
        self, h, monkeypatch
    ):
        monkeypatch.setattr(autoswitch, "REPORT_WAIT_S", 0.03)

        answer = self._report(h, "1", "refused")  # LIVE lock held, no loop

        until = pytest.approx(h.clock.now + 0.03, abs=0.001)
        assert answer == {"moved": False, "until": until}

    def test_refused_leaves_stays_barred_and_a_hand_switch_back_holds(self, h):
        def decisions():
            return sum(isinstance(e, (NoSwitchEvent, SwitchEvent)) for e in h.events)

        with self._running(h.engine):
            assert self._report(h, "1", "refused") == {"moved": True, "until": None}
            assert h.active_number() == 2
            assert self._switches(h)[-1].detail == "the API refused requests on it"

            h.make_live("a@example.com", 1)
            h.set_active(1)
            seen = decisions()
            h.engine.wake()
            self._until(lambda: decisions() > seen)
            assert h.active_number() == 1
            assert len(self._switches(h)) == 1

            assert self._report(h, "1", "refused")["moved"]
            assert h.active_number() == 2
            assert self._report(h, "2", "refused")["moved"]

        assert h.active_number() == 3  # not 1, which has more room but is barred

    def test_overload_is_heard_only_once_the_burst_rule_holds(self, h):
        with self._running(h.engine):
            for calls, errors in ((4, 4), (10, 4)):
                answer = self._report(h, "1", "overload", calls=calls, errors=errors)
                assert answer == {"moved": False, "until": None}
            assert "report" not in h.state()

            assert self._report(h, "1", "overload", calls=10, errors=5)["moved"]

        assert [(e.trigger, e.detail) for e in self._switches(h)] == [
            ("overloaded", "reported server errors")
        ]
        assert h.engine.overloaded_account == "1"

    def test_headers_are_heard_only_when_the_reading_was_recorded(
        self, h, monkeypatch
    ):
        self._leave(h, monkeypatch, "headers", headers={})
        assert "report" not in h.state()

        self._leave(h, monkeypatch, "headers", headers={
            "anthropic-ratelimit-unified-5h-utilization": "0.42",
        })

        assert h.state()["report"]["kind"] == "headers"
        assert self._entry(h, "1").last_good["five_hour"]["pct"] == 42.0

    def test_a_report_on_another_slot_is_stored_and_answered_at_once(self, h):
        answer = self._report(h, "2", "refused")

        assert answer == {"moved": True, "until": None}
        assert self._entry(h, "2").refused_until
        assert "report" not in h.state()

    def test_an_unknown_slot_or_kind_stores_nothing(self, h):
        before = h.switcher._usage_store.path.read_text()

        assert self._report(h, "9", "limit") == {"moved": True, "until": None}
        with pytest.raises(ValueError):
            self._report(h, "1", "teapot")

        assert h.switcher._usage_store.path.read_text() == before
        assert "report" not in h.state()

    def test_two_reports_at_once_switch_once_and_both_are_answered(
        self, h, monkeypatch
    ):
        written = threading.Semaphore(0)
        real_write = autoswitch.atomic_write_json

        def write(path, data):
            real_write(path, data)
            if "report" in data and "reportAnswer" not in data:
                written.release()

        monkeypatch.setattr(autoswitch, "atomic_write_json", write)
        answers: list[dict] = []
        callers = [
            threading.Thread(
                target=lambda: answers.append(self._report(h, "1", "refused"))
            )
            for _ in range(2)
        ]
        for t in callers:
            t.start()
        for _ in callers:  # both waiting before the engine hears either
            assert written.acquire(timeout=5)
        with self._running(h.engine):
            for t in callers:
                t.join(10)

        assert answers == [{"moved": True, "until": None}] * 2
        assert len(self._switches(h)) == 1

    def test_a_report_older_than_the_wait_moves_nothing(self, h, monkeypatch):
        self._leave(h, monkeypatch, "refused")
        h.engine.stop()
        engine = h._make_engine()
        assert engine._unheard_report()["number"] == "1", "control: fresh is heard"

        h.clock.advance(autoswitch.REPORT_WAIT_S + 1)

        assert engine._unheard_report() is None
        with self._running(engine):
            assert not self._switches(h)

    def test_a_report_during_a_tick_is_answered_by_the_next_one(self, h):
        in_tick, release = threading.Event(), threading.Event()
        real_tick = h.engine.tick

        def held_tick():
            outcome = real_tick()
            if not in_tick.is_set():
                in_tick.set()
                assert release.wait(5)
            return outcome

        answers: list[dict] = []
        caller = threading.Thread(
            target=lambda: answers.append(self._report(h, "1", "refused"))
        )
        with patch.object(h.engine, "tick", held_tick):
            thread = threading.Thread(target=h.engine.run_loop, daemon=True)
            thread.start()
            try:
                assert in_tick.wait(5)
                caller.start()
                self._until(lambda: "report" in h.state())
                release.set()
                caller.join(10)
            finally:
                release.set()
                h.engine.stop()
                thread.join(5)

        assert answers == [{"moved": True, "until": None}]

    def test_an_error_in_the_listener_does_not_end_it(self, h, monkeypatch):
        real = h.engine._unheard_report
        raised = threading.Event()

        def flaky():
            if threading.current_thread().name == "cswap-reply-listener":
                if not raised.is_set():
                    raised.set()
                    raise RuntimeError("boom")
            return real()

        monkeypatch.setattr(h.engine, "_unheard_report", flaky)
        with self._running(h.engine):
            assert raised.wait(5)
            assert self._report(h, "1", "refused")["moved"]

    def test_a_failed_answer_write_does_not_lose_the_sleep(self, h, monkeypatch):
        monkeypatch.setattr(autoswitch, "REPORT_WAIT_S", 0.1)
        real_write = autoswitch.atomic_write_json

        def write(path, data):
            if "reportAnswer" in data:
                raise OSError("disk full")
            real_write(path, data)

        monkeypatch.setattr(autoswitch, "atomic_write_json", write)
        with self._running(h.engine) as (delays, asleep):
            asleep.clear()
            self._report(h, "1", "refused")
            assert asleep.wait(5)

        assert delays[-1] >= 30

    @pytest.mark.parametrize("later,kw", [
        ("headers", {"headers": {
            "anthropic-ratelimit-unified-5h-utilization": "0.42",
        }}),
        ("limit", {"reset": 0.0}),  # a mark already over
    ])
    def test_a_later_report_does_not_lose_an_unheard_refusal(
        self, h, monkeypatch, later, kw
    ):
        self._leave(h, monkeypatch, "refused")
        first = h.state()["report"]["at"]
        self._leave(h, monkeypatch, later, **kw)
        assert h.state()["report"]["at"] > first  # a running tick missed it

        with self._running(h.engine):
            pass

        assert h.active_number() == 2
        assert self._switches(h)[-1].detail == "the API refused requests on it"

    @pytest.mark.parametrize("closed", ["answered", "too old", "another slot"])
    def test_a_closed_refusal_lends_its_kind_to_nothing(
        self, h, monkeypatch, closed
    ):
        self._leave(h, monkeypatch, "refused")
        number = "1"
        if closed == "answered":
            answer = {"at": h.state()["report"]["at"], "until": 0}
            h.engine._mutate_state(lambda state: state.update(reportAnswer=answer))
        elif closed == "too old":
            h.clock.advance(autoswitch.REPORT_WAIT_S + 1)
        else:
            number = "2"
            h.make_live("b@example.com", 2)
            h.set_active(2)

        self._leave(h, monkeypatch, "headers", number, headers={
            "anthropic-ratelimit-unified-5h-utilization": "0.42",
        })

        assert h.state()["report"]["kind"] == "headers"

    _HEADERS = {"anthropic-ratelimit-unified-5h-utilization": "0.42"}

    @pytest.mark.parametrize("answer_lost", [False, True])
    def test_a_refusal_already_acted_on_is_not_heard_again(
        self, h, monkeypatch, answer_lost
    ):
        full = _usage(100.0, _iso_at(h.clock.now + 5000))
        self._usage_rows(h, {"2": full, "3": full})  # nowhere to go
        real_write, lose = autoswitch.atomic_write_json, [answer_lost]

        def write(path, data):
            # The first answer alone: nothing on disk then says it was heard.
            if "reportAnswer" in data and lose[0]:
                lose[0] = False
                raise OSError("disk full")
            real_write(path, data)

        monkeypatch.setattr(autoswitch, "atomic_write_json", write)
        in_tick, release = threading.Event(), threading.Event()
        real_tick = h.engine.tick
        overloaded: list[str | None] = []

        def held_tick():
            outcome = real_tick()
            overloaded.append(h.engine.overloaded_account)
            if not in_tick.is_set():
                in_tick.set()
                assert release.wait(5)
            return outcome

        caller = threading.Thread(
            target=lambda: self._report(h, "1", "headers", headers=self._HEADERS)
        )
        h.engine._mutate_state(lambda state: state.update(report={
            "at": h.clock.now, "kindAt": h.clock.now,
            "number": "1", "kind": "refused",
        }))
        first = h.state()["report"]["at"]
        with patch.object(h.engine, "tick", held_tick):
            thread = threading.Thread(target=h.engine.run_loop, daemon=True)
            thread.start()
            try:
                assert in_tick.wait(5)
                caller.start()
                self._until(lambda: h.state()["report"]["at"] > first)
                second = h.state()["report"]["at"]
                release.set()
                caller.join(10)
            finally:
                release.set()
                h.engine.stop()
                thread.join(5)

        assert not lose[0]
        assert h.state()["reportAnswer"]["at"] == second
        assert overloaded[:2] == ["1", None]

    def test_a_chain_of_reports_does_not_keep_a_refusal_past_the_wait(
        self, h, monkeypatch
    ):
        monkeypatch.setattr(autoswitch, "REPORT_WAIT_S", 0.1)
        self._report(h, "1", "refused")  # LIVE lock held, no loop
        for _ in range(2):  # each report is still open when the next arrives
            h.clock.advance(0.06)
            self._report(h, "1", "headers", headers=self._HEADERS)

        with self._running(h.engine):
            pass

        assert not self._switches(h)

    def test_a_second_engine_does_not_act_on_a_refusal_answered_before_it(
        self, h, monkeypatch
    ):
        self._leave(h, monkeypatch, "refused")
        first = h.state()["report"]["at"]
        self._leave(h, monkeypatch, "headers", headers=self._HEADERS)
        # The first engine's tick ended after the second report was written.
        answer = {"at": first, "until": 0}
        h.engine._mutate_state(lambda state: state.update(reportAnswer=answer))
        h.engine.stop()

        with self._running(h._make_engine()):
            pass

        assert not self._switches(h)

    @pytest.mark.parametrize("extra", [{}, {"kindAt": "now"}])
    def test_a_refusal_without_its_own_time_counts_for_nothing(self, h, extra):
        report = {"at": h.clock.now, "number": "1", "kind": "refused", **extra}
        h.engine._mutate_state(lambda state: state.update(report=report))

        with self._running(h.engine):
            pass

        assert h.state()["reportAnswer"]["at"] == report["at"]
        assert not self._switches(h)

    def test_a_stamp_from_the_future_does_not_close_a_new_report(self, h):
        later = h.clock.now + 1000  # the wall clock has since stepped back
        h.engine._mutate_state(lambda state: state.update(
            report={"at": later, "number": "1", "kind": "headers"},
            reportAnswer={"at": later, "until": 0},
        ))

        with self._running(h.engine):
            answer = self._report(h, "1", "refused")

        assert answer == {"moved": True, "until": None}
        assert h.active_number() == 2

    def test_another_callers_probe_is_not_read_as_an_engine(self, h, monkeypatch):
        h.engine.stop()
        prober = autoswitch.FileLock(
            h.switcher.backup_dir / autoswitch.LIVE_LOCK_FILENAME
        )
        assert prober.acquire()
        real_sleep = time.sleep

        def sleep(seconds):  # the other probe ends while this one waits
            prober.release()
            real_sleep(seconds)

        monkeypatch.setattr(time, "sleep", sleep)
        reset = h.clock.now + 1000
        try:
            answer = self._report(h, "1", "limit", reset=reset)
        finally:
            prober.release()

        assert answer == {"moved": False, "until": pytest.approx(reset)}
        assert "report" not in h.state()

    def test_a_second_engine_does_not_act_on_an_answered_report(self, h):
        with self._running(h.engine):
            assert self._report(h, "1", "refused")["moved"]
        h.make_live("a@example.com", 1)
        h.set_active(1)
        engine = h._make_engine()
        assert engine._live_lock is not None, "premise: it is LIVE"

        with self._running(engine):
            pass

        assert h.active_number() == 1
        assert len(self._switches(h)) == 1

    @pytest.mark.parametrize("sentinel,moved", [
        (USAGE_NO_CREDENTIALS, False),
        (USAGE_RELOGIN_REQUIRED, False),
        (USAGE_FOREIGN_CREDENTIAL, False),
        (USAGE_API_KEY, True),
        (USAGE_TOKEN_EXPIRED, True),
        (USAGE_KEYCHAIN_UNAVAILABLE, True),
    ])
    def test_a_login_with_no_usable_credential_is_not_moved_to(
        self, h, monkeypatch, sentinel, moved
    ):
        self._overlay(monkeypatch, "1", sentinel)

        answer = self._report(h, "2", "refused")

        assert answer == {"moved": moved, "until": None}

    @pytest.mark.parametrize("unusable", [
        "walled", "walled, token expired", "refused", "full", "dead login",
    ])
    def test_a_report_elsewhere_does_not_call_an_unusable_active_moved_to(
        self, h, monkeypatch, unusable
    ):
        store = h.switcher._usage_store
        until = None
        if unusable.startswith("walled"):
            until = h.clock.now + 1000
            store.mark_at_limit("1", self._ids("1"), wall_until=until)
            if unusable != "walled":
                self._overlay(monkeypatch, "1", USAGE_TOKEN_EXPIRED)
        elif unusable == "refused":
            until = h.clock.now + REFUSAL_BAR_S
            store.mark_refused("1", self._ids("1"))
        elif unusable == "full":
            self._usage_rows(h, {"1": _usage(100.0)})
        else:
            for _ in range(2):  # a lone first strike is doubted as a race
                store.record({"1": FetchRecord(error="invalid_grant")}, self._ids("1"))
            entries = self._caller(h).usage_entries_by_account(fetch=set())
            assert entries["1"].sentinel == USAGE_RELOGIN_REQUIRED, "premise"

        answer = self._report(h, "2", "refused")

        if until is not None:
            until = pytest.approx(until, abs=0.01)
        assert answer == {"moved": False, "until": until}

    @pytest.mark.parametrize("failing", ["lock", "write"])
    def test_a_state_file_it_cannot_write_reads_as_no_answer_in_time(
        self, h, monkeypatch, failing
    ):
        real_lock = autoswitch.FileLock

        def lock(path, **kw):
            if path.name == autoswitch.STATE_LOCK_FILENAME:
                raise LockError("held")
            return real_lock(path, **kw)

        def write(path, data):
            raise OSError("disk full")

        if failing == "lock":
            monkeypatch.setattr(autoswitch, "FileLock", lock)
        else:
            monkeypatch.setattr(autoswitch, "atomic_write_json", write)

        answer = self._report(h, "1", "refused")

        until = pytest.approx(h.clock.now + autoswitch.REPORT_WAIT_S, abs=0.01)
        assert answer == {"moved": False, "until": until}
        assert self._entry(h, "1").refused_until

    @pytest.mark.parametrize("ending", ["stop", "exception"])
    def test_no_report_writes_nothing_and_the_listener_ends_with_the_loop(
        self, h, ending
    ):
        def listeners():
            return [
                t for t in threading.enumerate() if t.name == "cswap-reply-listener"
            ]

        seen: list[int] = []

        def wait(delay=None):
            seen.append(len(listeners()))
            if ending == "exception":
                raise RuntimeError("boom")
            h.engine.stop()

        with patch.object(h.engine._wake, "wait", wait):
            if ending == "exception":
                with pytest.raises(RuntimeError):
                    h.engine.run_loop()
            else:
                assert h.engine.run_loop() == 0

        assert seen == [1]
        assert not listeners()
        assert not {"report", "reportAnswer"} & set(h.state())


def _oauth_creds(tag: str) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-ant-oat01-{tag}", "refreshToken": f"rt-{tag}",
        "expiresAt": 99999999999000,
    }})


def _dated_creds(tag: str, *, sign_in: int = 0, issued: int = 0) -> str:
    """``sign_in`` dates the login itself; blobs that share it are rotations
    of one, and ``issued`` orders their access tokens."""
    data = json.loads(_oauth_creds(tag))
    data["claudeAiOauth"]["refreshTokenExpiresAt"] = (
        4_000_000_000_000 + sign_in * 86_400_000
    )
    data["claudeAiOauth"]["expiresAt"] += issued
    return json.dumps(data)


_PROFILE_B = {
    "uuid": "uuid-2", "email": "b@example.com", "organizationUuid": "",
}


def _stored_config_for_b() -> dict:
    return {"oauthAccount": {
        "emailAddress": "b@example.com", "accountUuid": "uuid-2",
    }}


def _live_as_b(h: EngineHarness, creds: str) -> None:
    h.make_live("b@example.com", 2)
    (h.temp_home / ".claude" / ".credentials.json").write_text(creds)


def _store_by_login(h: EngineHarness, tag: str) -> None:
    result = signin.SignIn(
        email="b@example.com",
        organization_uuid="",
        organization_name="",
        account_uuid="uuid-2",
        credentials=_oauth_creds(tag),
        config=json.dumps(_stored_config_for_b()),
    )
    with patch("claude_swap.signin.require_code_input"), \
            patch("claude_swap.signin.run", return_value=result):
        h.switcher.login_account("2")


def _store_by_add(h: EngineHarness, tag: str) -> None:
    _live_as_b(h, _oauth_creds(tag))
    h.switcher.add_account()


def _store_by_add_slot(h: EngineHarness, tag: str, *, slot: int = 2) -> None:
    _live_as_b(h, _oauth_creds(tag))
    h.switcher.add_account(slot=slot, assume_yes=True)


def _store_by_token(
    h: EngineHarness, tag: str, *, slot: int | None = None
) -> None:
    h.switcher.add_account_from_token(
        f"sk-ant-oat01-{tag}", email="b@example.com", slot=slot
    )


def _store_by_import(h: EngineHarness, tag: str, *, force: bool = False) -> None:
    bundle = h.temp_home / "backup.cswap"
    bundle.write_text(json.dumps({"version": FORMAT_VERSION, "accounts": [{
        "number": 2,
        "email": "b@example.com",
        "uuid": "uuid-2",
        "added": "2023-01-01T00:00:00Z",
        "credentials": json.loads(_oauth_creds(tag)),
        "config": _stored_config_for_b(),
    }]}))
    # A plain import replaces only a slot marked dead.
    with patch.object(h.switcher, "_slot_token_dead", return_value=not force):
        import_accounts(h.switcher, str(bundle), force=force)


def _bar_blind(h: EngineHarness) -> None:
    """Bar slot 2 while its backup cannot be read, before any readable tick."""
    store = h.switcher._store
    real_read = store._read_account_credentials

    def unreadable(account_num, email, failed=None, cached=False):
        if account_num == "2":
            if failed is not None:
                failed.append(True)
            return ""
        return real_read(account_num, email, failed, cached=cached)

    with patch.object(
        store, "_read_account_credentials", side_effect=unreadable
    ), patch(
        "claude_swap.autoswitch._now_iso", return_value="2024-06-01T00:00:00Z"
    ):
        h.engine._quarantine("2", "b@example.com", "identity-conflict")
    assert h.state()["quarantine"]["2"]["refreshTokenFingerprint"] is None


def _release_pass(h: EngineHarness) -> dict:
    h.engine._release_recovered_quarantines(h.engine._read_state())
    return h.state().get("quarantine") or {}


class TestQuarantineRecordedBlind:
    """A bar whose login was never read is lifted by any new login stored
    into its slot, and by nothing else that stores."""

    @pytest.mark.parametrize(
        "store",
        [
            _store_by_login, _store_by_add, _store_by_add_slot,
            _store_by_token, _store_by_import,
        ],
        ids=["login", "add", "add-slot", "add-token", "import"],
    )
    def test_a_new_login_lifts_it(self, harness, store):
        _bar_blind(harness)

        store(harness, "new")

        harness.events.clear()
        assert "2" not in _release_pass(harness)
        assert any(isinstance(e, UnquarantineEvent) for e in harness.events)

    @pytest.mark.parametrize(
        "store",
        [
            _store_by_add, _store_by_add_slot, _store_by_token,
            functools.partial(
                _store_by_token, slot=2,
            ),
            functools.partial(_store_by_import, force=True),
        ],
        ids=["add", "add-slot", "add-token", "add-token-slot", "import-force"],
    )
    def test_the_same_login_stored_again_keeps_the_stamp(self, harness, store):
        def added() -> str:
            return harness.switcher._get_sequence_data()["accounts"]["2"]["added"]

        store(harness, "same")
        before = added()
        later = "2030-01-01T00:00:00Z"
        with patch("claude_swap.switcher.get_timestamp", return_value=later), \
                patch("claude_swap.transfer.get_timestamp", return_value=later):
            store(harness, "same")

        assert added() == before

    def test_a_read_between_the_credential_and_the_stamp_does_not_keep_it(
        self, harness
    ):
        """A tick can read the new login before the roster says it is new,
        and binds it to the bar. The stamp that follows still lifts it."""
        _bar_blind(harness)
        real_write = harness.switcher._write_account_credentials
        seen: list[dict] = []

        def write_then_tick(num, email, creds):
            real_write(num, email, creds)
            seen.append(_release_pass(harness))

        with patch.object(
            harness.switcher, "_write_account_credentials",
            side_effect=write_then_tick,
        ):
            _store_by_login(harness, "new")

        assert "2" in seen[0], "premise: the tick in between kept the bar"
        assert "2" not in _release_pass(harness)

    def test_the_settle_reads_a_bound_bar_as_lifted_by_a_new_login(
        self, harness
    ):
        """A restore asks the ledger too, with no engine pass in between."""
        _bar_blind(harness)
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _oauth_creds("new")
        )
        assert "2" in _release_pass(harness), "premise: bound to the new login"
        data = harness.switcher._get_sequence_data()
        data["accounts"]["2"]["added"] = "2030-01-01T00:00:00Z"
        harness.switcher._write_json(harness.switcher.sequence_file, data)

        assert not harness.switcher._engine_quarantined(
            "2", oauth.credential_fingerprint(_oauth_creds("new"))
        )

    @pytest.mark.parametrize("by", ["active", "owner"])
    @pytest.mark.parametrize("new_login", [True, False], ids=["login", "rotation"])
    def test_a_login_cswap_picks_up_itself_stamps_and_a_rotation_does_not(
        self, harness, by, new_login
    ):
        """A `/login` can reach its slot before the `add` the notice names,
        which then sees the same login."""
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        _bar_blind(harness)
        live = _dated_creds("new", sign_in=int(new_login))
        if by == "active":
            _live_as_b(harness, live)
            with patch(
                "claude_swap.oauth.fetch_oauth_profile", return_value=_PROFILE_B
            ):
                harness.switcher._resync_rotated_backup(
                    "2", "b@example.com", "", live
                )
        else:
            (harness.temp_home / ".claude" / ".credentials.json").write_text(live)
            harness.switcher._adopt_login_into_owner("1", live, _PROFILE_B)
        assert harness.switcher._read_account_credentials(
            "2", "b@example.com"
        ) == live or (by == "owner" and not new_login), "premise: adopted"

        assert ("2" not in _release_pass(harness)) is new_login

    @pytest.mark.parametrize(
        "path, new_login",
        [
            ("outgoing", True), ("outgoing", False),
            ("unresolved", True),
            ("foreign", True), ("foreign", False),
            ("foreign-empty", True),
        ],
        ids=[
            "outgoing-login", "outgoing-rotation",
            "unresolved-later-date",
            "foreign-login", "foreign-rotation", "foreign-empty-slot",
        ],
    )
    def test_a_switch_stamps_a_login_it_stores_and_not_a_rotation(
        self, harness, path, new_login
    ):
        """A switch can store the `/login` before the `add` the notice names.
        A login whose owner nothing names is stored too, and a later date on
        it lifts no bar: it may be another account's."""
        if path == "foreign-empty":
            harness.switcher._delete_account_credentials("2", "b@example.com")
        else:
            harness.switcher._write_account_credentials(
                "2", "b@example.com", _dated_creds("old")
            )
        _bar_blind(harness)
        live = _dated_creds("new", sign_in=int(new_login), issued=1)
        if path.startswith("foreign"):
            # The config still names slot 1, the login is slot 2's.
            (harness.temp_home / ".claude" / ".credentials.json").write_text(live)
        else:
            _live_as_b(harness, live)
            harness.set_active(2)

        profile = None if path == "unresolved" else _PROFILE_B
        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=profile
        ):
            harness.switcher.switch_to("3", json_output=True)

        assert harness.active_number() == 3, "premise: switched"
        assert harness.switcher._read_account_credentials(
            "2", "b@example.com"
        ) == live, "premise: stored"
        lifted = new_login and path != "unresolved"
        assert ("2" not in _release_pass(harness)) is lifted

    def test_a_switch_keeps_the_stamp_when_its_first_roster_write_fails(
        self, harness
    ):
        """The switch writes that list again, with the stamp in it."""
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        _bar_blind(harness)
        _live_as_b(harness, _dated_creds("new", sign_in=1))
        harness.set_active(2)
        write_json = harness.switcher._write_json
        failed: list[bool] = []

        def full_disk_once(path, data):
            if path == harness.switcher.sequence_file and not failed:
                failed.append(True)
                raise OSError(28, "No space left on device")
            write_json(path, data)

        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=_PROFILE_B
        ), patch.object(harness.switcher, "_write_json", full_disk_once):
            harness.switcher.switch_to("3", json_output=True)

        assert failed and harness.active_number() == 3, "premise: switched"
        assert "2" not in _release_pass(harness)

    def test_a_switch_does_not_date_a_login_over_a_backup_it_cannot_read(
        self, harness
    ):
        """Nothing shows it is another login than the one stored there."""
        def added() -> str:
            return harness.switcher._get_sequence_data()["accounts"]["2"]["added"]

        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        live = _dated_creds("new", sign_in=1, issued=1)
        _live_as_b(harness, live)
        harness.set_active(2)
        before = added()
        read = harness.switcher._read_account_credentials_ex

        def unreadable(num, email, **kwargs):
            return ("", True) if num == "2" else read(num, email, **kwargs)

        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=_PROFILE_B
        ), patch.object(
            harness.switcher, "_read_account_credentials_ex", unreadable
        ), patch(
            "claude_swap.switcher.get_timestamp",
            return_value="2030-01-01T00:00:00Z",
        ):
            harness.switcher.switch_to("3", json_output=True)

        assert harness.switcher._read_account_credentials(
            "2", "b@example.com"
        ) == live, "premise: stored"
        assert added() == before

    @pytest.mark.parametrize("path", ["outgoing", "foreign"])
    def test_a_switch_that_fails_after_storing_a_login_keeps_its_stamp(
        self, harness, path
    ):
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        _bar_blind(harness)
        live = _dated_creds("new", sign_in=1)
        if path == "foreign":
            (harness.temp_home / ".claude" / ".credentials.json").write_text(live)
        else:
            _live_as_b(harness, live)
            harness.set_active(2)

        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=_PROFILE_B
        ), patch.object(
            harness.switcher, "_prepare_credentials_for_activation",
            side_effect=OSError("gone"),
        ), pytest.raises(OSError):
            harness.switcher.switch_to("3", json_output=True)

        assert "2" not in _release_pass(harness)

    @pytest.mark.parametrize("new_login", [True, False], ids=["login", "rotation"])
    def test_a_stash_adopt_stamps_a_login_and_not_a_rotation(
        self, harness, new_login
    ):
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        _bar_blind(harness)
        parked = _dated_creds("new", sign_in=int(new_login))
        harness.switcher._store._write_unclaimed_credential(parked, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(parked),
            "resolvedIdentity": _PROFILE_B,
        })

        with patch.object(harness.switcher, "_slot_token_dead", return_value=True):
            assert harness.switcher._adopt_stashed_login_for_slot(
                "2", "b@example.com"
            )

        assert ("2" not in _release_pass(harness)) is new_login

    def test_a_stash_adopt_whose_stamp_fails_still_clears_the_strike(
        self, harness
    ):
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        parked = _dated_creds("new", sign_in=1)
        harness.switcher._store._write_unclaimed_credential(parked, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(parked),
            "resolvedIdentity": _PROFILE_B,
        })

        with patch.object(
            harness.switcher, "_slot_token_dead", return_value=True
        ), patch.object(
            harness.switcher, "_write_json", side_effect=OSError("full")
        ), patch.object(
            harness.switcher._usage_store, "clear_dead_token"
        ) as cleared:
            assert harness.switcher._adopt_stashed_login_for_slot(
                "2", "b@example.com"
            )

        cleared.assert_called_once()

    @pytest.mark.parametrize("by", ["run", "stash"])
    def test_an_adopt_does_not_date_a_rotation_when_its_own_read_fails(
        self, harness, by
    ):
        """The check before the adopt read the backup, the read beside the
        store does not. A session profile's login is stored undated; a
        set-aside one is left where it is."""
        def added() -> str:
            return harness.switcher._get_sequence_data()["accounts"]["2"]["added"]

        old = _dated_creds("old")
        harness.switcher._write_account_credentials("2", "b@example.com", old)
        _bar_blind(harness)
        rotated = _dated_creds("new", issued=1)
        if by == "run":
            profile_dir = harness.switcher._session_dir("2", "b@example.com")
            profile_dir.mkdir(parents=True)
            (profile_dir / ".credentials.json").write_text(rotated)
            (profile_dir / ".claude.json").write_text(
                json.dumps(_stored_config_for_b())
            )
        else:
            harness.switcher._store._write_unclaimed_credential(rotated, {
                "reason": "foreign",
                "configSlot": "1",
                "fingerprint": oauth.credential_fingerprint(rotated),
                "resolvedIdentity": _PROFILE_B,
            })
        before = added()
        read = harness.switcher._read_account_credentials_ex
        # For the stash, the mocked `_slot_token_dead` is the read that answers.
        answers = [True] if by == "run" else []

        def later_reads_fail(num, email, **kwargs):
            if num != "2" or (answers and answers.pop()):
                return read(num, email, **kwargs)
            return ("", True)

        with patch.object(
            harness.switcher, "_read_account_credentials_ex", later_reads_fail
        ), patch.object(
            harness.switcher, "_slot_token_dead", return_value=True
        ), patch(
            "claude_swap.switcher.get_timestamp",
            return_value="2030-01-01T00:00:00Z",
        ):
            if by == "run":
                assert harness.switcher._adopt_session_credential(
                    "2", "b@example.com", ""
                )
            else:
                assert not harness.switcher._adopt_stashed_login_for_slot(
                    "2", "b@example.com"
                )

        assert harness.switcher._read_account_credentials(
            "2", "b@example.com"
        ) == (rotated if by == "run" else old)
        assert added() == before
        assert "2" in _release_pass(harness)

    @pytest.mark.parametrize("new_login", [True, False], ids=["login", "rotation"])
    @pytest.mark.parametrize("by", ["run", "move", "swap", "refresh"])
    def test_a_session_profile_adopt_stamps_a_login_and_not_a_rotation(
        self, harness, by, new_login
    ):
        """A `/login` inside `cswap run` reaches the slot through the profile.
        Move and swap adopt it first, and then write the account list they
        read before. A refresh copies it into the backup on its own."""
        harness.switcher._write_account_credentials(
            "2", "b@example.com", _dated_creds("old")
        )
        _bar_blind(harness)
        profile_dir = harness.switcher._session_dir("2", "b@example.com")
        profile_dir.mkdir(parents=True)
        fresh = _dated_creds("new", sign_in=int(new_login), issued=1)
        (profile_dir / ".credentials.json").write_text(fresh)
        (profile_dir / ".claude.json").write_text(
            json.dumps(_stored_config_for_b())
        )

        slot = {"move": "5", "swap": "3"}.get(by, "2")
        if by == "run":
            assert harness.switcher._adopt_session_credential(
                "2", "b@example.com", ""
            )
        elif by == "refresh":
            with patch(
                "claude_swap.oauth.try_refresh_oauth_credentials",
                return_value=oauth.RefreshOutcome(None, "transient"),
            ):
                harness.switcher.consume_backup_grant(
                    "2", "b@example.com", _dated_creds("old")
                )
        elif by == "move":
            harness.switcher.move_account("2", "5")
        else:
            harness.switcher.swap_accounts("2", "3")
        assert harness.switcher._read_account_credentials(
            slot, "b@example.com"
        ) == fresh, "premise: adopted"

        if by in ("move", "swap"):
            assert slot in _release_pass(harness), "premise: the bar follows"
        assert (slot not in _release_pass(harness)) is new_login

    @pytest.mark.parametrize(
        "store", [_store_by_add_slot, _store_by_token], ids=["add", "add-token"]
    )
    @pytest.mark.parametrize("tag", ["same", "new"])
    def test_a_move_to_another_slot_stamps_only_a_new_login(
        self, harness, store, tag
    ):
        store(harness, "same", slot=2)
        data = harness.switcher._get_sequence_data()
        data["accounts"]["2"]["added"] = "2024-01-01T00:00:00Z"
        harness.switcher._write_json(harness.switcher.sequence_file, data)
        _bar_blind(harness)

        store(harness, tag, slot=5)

        assert "5" in _release_pass(harness), "premise: the bar follows the account"
        assert ("5" not in _release_pass(harness)) is (tag == "new")

    @pytest.mark.parametrize(
        "store",
        [
            _store_by_add, _store_by_token,
            functools.partial(_store_by_import, force=True),
        ],
        ids=["add", "add-token", "import"],
    )
    def test_the_stamp_is_on_disk_before_a_later_step_can_raise(
        self, harness, store
    ):
        """Run again, the command sees the same login and stamps nothing."""
        _bar_blind(harness)

        with patch.object(
            harness.switcher._usage_store, "clear_dead_token",
            side_effect=LockError("busy"),
        ), pytest.raises(LockError):
            store(harness, "new")

        assert "2" not in _release_pass(harness)


class TestADryRunWritesNoLogin:
    """A dry-run or demoted engine asks usage and caches it, but changes no
    login, no stash row and no account list, and renews nothing."""

    _EXPIRED = 1_000
    _SPENT_MS = 1_100_000_000_000  # a past date the expiry reader accepts

    def _world(self, temp_home: Path, **engine) -> EngineHarness:
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com", expires_at=99_999_999_999_999)
        h.seed(2, "b@example.com", expires_at=self._EXPIRED)
        h.seed(3, "c@example.com", expires_at=99_999_999_999_999)
        h.make_live("a@example.com", 1)
        # Slot 3 is dead and has a login set aside for it; another row can
        # never be used again.
        h.switcher._usage_store.record(
            {"3": FetchRecord(error="invalid_grant")},
            {"3": ("c@example.com", "")},
        )
        h.switcher._store._write_unclaimed_credential(
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-3-new", "refreshToken": "rt-3-new",
                "expiresAt": 99_999_999_999_999,
            }}),
            {"reason": "unresolved", "configSlot": "1", "resolvedIdentity": {
                "uuid": "uuid-3", "email": "c@example.com",
                "organizationUuid": "",
            }},
        )
        h.switcher._store._write_unclaimed_credential(
            json.dumps({"claudeAiOauth": {
                "accessToken": "sk-old", "refreshToken": "rt-old",
                "expiresAt": self._SPENT_MS,
                "refreshTokenExpiresAt": self._SPENT_MS,
            }}),
            {"reason": "alien", "configSlot": "1"},
        )
        # A row with no organization recorded.
        data = h.switcher._get_sequence_data()
        del data["accounts"]["2"]["organizationUuid"]
        h.switcher._write_json(h.switcher.sequence_file, data)
        if engine:
            h.engine = h._make_engine(**engine)
        return h

    @staticmethod
    def _logins(h: EngineHarness) -> dict:
        """Every login file, the stash and the account list, byte by byte."""
        files = [
            h.temp_home / ".claude" / ".credentials.json",
            h.temp_home / ".claude.json",
        ]
        files += [
            p for p in h.switcher.backup_dir.rglob("*")
            if p.is_file()
            and "cache" not in p.parts
            and p.suffix not in (".lock", ".log")
            and p.name != "autoswitch_state.json"
        ]
        return {str(p): p.read_bytes() for p in files}

    @staticmethod
    @contextlib.contextmanager
    def _server(rejected: tuple[str, ...] = ()):
        """Usage answers for every token but the ``rejected`` ones; yields the
        refresh grants posted."""
        posted: list[str] = []

        def usage(token, **kwargs):
            if token in rejected:
                raise urllib.error.HTTPError("u", 401, "no", None, None)
            return {"five_hour": {"utilization": 10.0}}

        def refresh(credentials, **kwargs):
            posted.append(credentials)
            return oauth.RefreshOutcome(json.dumps({"claudeAiOauth": {
                "accessToken": "sk-renewed", "refreshToken": "rt-renewed",
                "expiresAt": 99_999_999_999_999,
            }}), None)

        with patch("claude_swap.oauth.request_usage_data", usage), patch(
            "claude_swap.oauth.try_refresh_oauth_credentials", refresh
        ), patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=None
        ):
            yield posted

    def test_a_tick_changes_no_login_stash_or_account_list(
        self, temp_home: Path
    ):
        h = self._world(temp_home, dry_run=True)
        before = self._logins(h)

        with self._server() as posted:
            h.engine.tick()

        assert self._logins(h) == before
        assert posted == []
        entries = h.switcher._usage_store.entries(
            {"1": ("a@example.com", "")}
        )
        assert entries["1"].last_good is not None, "usage is still cached"

    def test_an_engine_demoted_by_another_writes_nothing_either(
        self, temp_home: Path
    ):
        h = self._world(temp_home)
        holder = h.engine
        demoted = h._make_engine()
        assert demoted.demoted_from_live
        before = self._logins(h)

        with self._server() as posted:
            demoted.tick()

        assert self._logins(h) == before
        assert posted == []
        holder.stop()

    @pytest.mark.parametrize("renews", [False, True], ids=["cli", "tui"])
    @pytest.mark.parametrize(
        "owner", [1, 2, 3], ids=["own", "another-accounts", "no-slots"]
    )
    def test_a_login_no_backup_holds_is_asked_whose_it_is(
        self, temp_home: Path, owner: int, renews: bool
    ):
        """The config names slot 1. Another account's usage is never cached
        as slot 1's, and nothing is written for a login that is its own."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com")
        h.seed(2, "b@example.com")
        h.make_live("a@example.com", 1)
        h.switcher._write_credentials(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 99_999_999_999_999,
        }}))
        # No uuid yet, so an answer about the slot's own account would add one.
        data = h.switcher._get_sequence_data()
        data["accounts"]["1"]["uuid"] = ""
        h.switcher._write_json(h.switcher.sequence_file, data)
        identity = {"1": ("a@example.com", "")}
        h.switcher._usage_store.record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 42.0}})}, identity
        )
        h.clock.now += 3_600
        h.engine = h._make_engine(dry_run=True, renews_in_dry_run=renews)
        before = self._logins(h)
        profile = {
            "uuid": f"uuid-{owner}", "organizationUuid": "",
            "email": {1: "a@example.com", 2: "b@example.com",
                      3: "c@example.com"}[owner],
        }

        with self._server(), patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=profile
        ):
            h.engine.tick()
            # The next pass answers from the remembered verdict.
            h.clock.now += 3_600
            h.engine.tick()

        entry = h.switcher._usage_store.entries(identity)["1"]
        if owner == 1:
            assert entry.last_good["five_hour"]["pct"] == 10.0
        else:
            assert entry.last_good == {"five_hour": {"pct": 42.0}}
        assert self._logins(h) == before

    def test_a_sign_in_whose_ids_no_slot_has_gets_no_slot(
        self, temp_home: Path
    ):
        """A live pass gives such a sign-in a slot of its own."""
        h = EngineHarness(temp_home)
        h.seed(1, "a@example.com", expires_at=99_999_999_999_999)
        h.make_live("a@example.com", 1)
        h.switcher._write_credentials(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 99_999_999_999_999, "accountUuid": "uuid-9",
        }}))
        h.engine.dry_run = True
        before = self._logins(h)

        with self._server(), patch(
            "claude_swap.oauth.fetch_oauth_profile",
            return_value={
                "uuid": "uuid-9", "email": "i@example.com",
                "organizationUuid": "",
            },
        ) as lookup:
            h.engine.tick()

            assert self._logins(h) == before

            h.switcher._login_writes = LoginWrites.ALL
            h.clock.now += 3_600
            h.switcher.usage_entries_by_account()

        assert h.switcher._get_sequence_data()["accounts"]["2"]["email"] == (
            "i@example.com"
        )
        lookup.assert_called_once()

    @staticmethod
    def _strike(h: EngineHarness, num: str, email: str, creds: str) -> None:
        h.switcher._usage_store.record(
            {num: FetchRecord(
                error="invalid_grant",
                struck_fp=oauth.credential_fingerprint(creds),
            )},
            {num: (email, "")},
        )
        h.clock.now += 3_600

    @pytest.mark.parametrize("struck", [False, True], ids=["healthy", "struck"])
    def test_it_takes_up_no_renewed_session_profile(
        self, temp_home: Path, struck: bool
    ):
        h = self._world(temp_home, dry_run=True)
        if struck:
            self._strike(h, "2", "b@example.com", (
                h.switcher._read_account_credentials("2", "b@example.com")
            ))
        profile = h.switcher._session_dir("2", "b@example.com")
        profile.mkdir(parents=True)
        (profile / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "emailAddress": "b@example.com", "accountUuid": "uuid-2",
        }}))
        (profile / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-2-session", "refreshToken": "rt-2-session",
                "expiresAt": 99_999_999_999_999,
            },
        }))
        before = self._logins(h)

        with self._server():
            h.engine.tick()

            assert self._logins(h) == before

            # On demand: every slot is a candidate, as it is not in a tick.
            h.switcher.usage_entries_by_account()

            assert self._logins(h) == before

            # A live pass takes the profile's login up.
            h.switcher._login_writes = LoginWrites.ALL
            h.switcher._session_login_checks.clear()
            h.clock.now += 3_600
            h.switcher.usage_entries_by_account()

        assert "sk-2-session" in h.switcher._read_account_credentials(
            "2", "b@example.com"
        )

    def test_it_takes_up_no_new_login_for_a_struck_active_slot(
        self, temp_home: Path
    ):
        h = self._world(temp_home, dry_run=True)
        h.switcher._write_credentials(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 99_999_999_999_999, "accountUuid": "uuid-1",
        }}))
        self._strike(h, "1", "a@example.com", (
            h.switcher._read_account_credentials("1", "a@example.com")
        ))

        with self._server():
            h.engine.tick()

        entry = h.switcher._usage_store.entries(
            {"1": ("a@example.com", "")}
        )["1"]
        assert entry.last_error == "invalid_grant", "no attempt was charged"

    def test_it_leaves_a_healed_strike_on_the_row(self, temp_home: Path):
        h = self._world(temp_home, dry_run=True)
        self._strike(h, "2", "b@example.com", json.dumps({"claudeAiOauth": {
            "accessToken": "sk-gone", "refreshToken": "rt-gone",
        }}))

        with self._server():
            h.engine.tick()

        entry = h.switcher._usage_store.entries(
            {"2": ("b@example.com", "")}
        )["2"]
        assert entry.auth_dead_strikes == 1

    def test_it_does_not_renew_the_live_login(self, temp_home: Path):
        h = self._world(temp_home, dry_run=True)
        h.switcher._write_credentials(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1", "refreshToken": "rt-1",
            "expiresAt": self._EXPIRED,
        }}))
        h.switcher._write_account_credentials(
            "1", "a@example.com", h.switcher._read_credentials()
        )
        before = self._logins(h)

        with self._server() as posted:
            h.engine.tick()

        assert posted == []
        assert self._logins(h) == before

    def test_a_view_that_nothing_else_renews_still_renews(
        self, temp_home: Path
    ):
        h = self._world(temp_home, dry_run=True, renews_in_dry_run=True)
        stash = h.switcher._store._list_unclaimed_credentials()

        with self._server(rejected=("sk-2",)) as posted:
            h.engine.tick()

        assert len(posted) == 1
        assert "sk-renewed" in h.switcher._read_account_credentials(
            "2", "b@example.com"
        )
        assert h.switcher._store._list_unclaimed_credentials() == stash

    @pytest.mark.parametrize(
        "writes, rows", [(LoginWrites.RENEWALS, 3), (LoginWrites.ALL, 2)],
        ids=["renewing-view", "live"],
    )
    def test_a_stash_a_renewal_makes_drops_no_other_row(
        self, temp_home: Path, writes: LoginWrites, rows: int,
    ):
        h = self._world(temp_home, dry_run=True, renews_in_dry_run=True)
        h.switcher._login_writes = writes

        h.switcher._stash_live_credential(
            h.switcher._read_credentials(), "unowned-live-login", "1", None
        )

        assert len(h.switcher._store._list_unclaimed_credentials()) == rows

    @pytest.mark.parametrize("expires_at", [_EXPIRED, 99_999_999_999_999],
                             ids=["expired", "rejected"])
    def test_what_it_stores_does_not_stop_a_later_renewal(
        self, temp_home: Path, expires_at: int
    ):
        h = self._world(temp_home, dry_run=True)
        h.seed(2, "b@example.com", expires_at=expires_at)
        with self._server(rejected=("sk-2",)) as posted:
            h.engine.tick()
            assert posted == []

            h.switcher._login_writes = LoginWrites.ALL
            h.clock.now += 3600
            h.switcher.usage_entries_by_account()

        assert len(posted) == 1
