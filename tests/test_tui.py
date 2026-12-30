"""Tests for the Textual TUI: data service units + Pilot-driven app tests.

The Pilot tests run the real app headlessly against a ``FakeSwitcher`` that
implements exactly the structured surface the TUI consumes
(``accounts_snapshot``, ``switch_to``/``switch``/``remove_account``/add
flows) — no scraping, no real credentials, no network.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.cells import cell_len

from claude_swap import pin
from claude_swap.autoswitch import ConfigWarningEvent, NoSwitchEvent, SwitchEvent
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED
from claude_swap.models import AccountPolicy, AccountSnapshot, AccountsSnapshot
from claude_swap.poll_policy import NO_PLAN_ERROR
from claude_swap.settings import set_setting
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.tui import data as tui_data
from claude_swap.tui.autoview import _full_candidates
from claude_swap.tui.theme import Palette
from claude_swap.tui.widgets import _full_marks, full_minis
from claude_swap.usage_store import UsageEntry
from tests.test_switcher import _TWO_ORGS, _managing


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _iso_in(seconds: float) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def make_entry(
    pct5: float | None = 25.0,
    pct7: float | None = 10.0,
    *,
    sentinel: str | None = None,
    age_s: float = 5.0,
    scoped: list[tuple[str, float]] | None = None,
    spend: dict | None = None,
) -> UsageEntry:
    """``pct5``/``pct7`` of None omit that window (e.g. annual plans lack 7d)."""
    if sentinel is not None:
        return UsageEntry(sentinel=sentinel)
    last_good: dict = {}
    if pct5 is not None:
        last_good["five_hour"] = {"pct": pct5, "resets_at": _iso_in(7200)}
    if pct7 is not None:
        last_good["seven_day"] = {"pct": pct7, "resets_at": _iso_in(86400 * 3)}
    if scoped is not None:
        last_good["scoped"] = [
            {"name": name, "pct": pct, "resets_at": _iso_in(86400 * 2)}
            for name, pct in scoped
        ]
    if spend is not None:
        last_good["spend"] = spend
    return UsageEntry(
        last_good=last_good,
        fetched_at=time.time() - age_s,
        age_s=age_s,
    )


def _spend(pct: float) -> dict:
    """A monthly budget ``pct`` percent used, with a reset still to come."""
    return {
        "used": pct,
        "limit": 100.0,
        "pct": pct,
        "currency": "USD",
        "resets_at": _iso_in(86400 * 9),
    }


def make_account(
    number: int | str,
    *,
    active: bool = False,
    switchable: bool = True,
    kind: str = "oauth",
    entry: UsageEntry | None = None,
    email: str | None = None,
    alias: str = "",
    disabled: bool = False,
    access_token_fp: str | None = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        number=str(number),
        email=email or f"user{number}@example.com",
        org_name="",
        org_uuid="",
        is_active=active,
        kind=kind,
        switchable=switchable,
        usage=entry if entry is not None else make_entry(),
        alias=alias,
        disabled=disabled,
        access_token_fp=access_token_fp,
    )


def make_usage_at(
    fetched_at: float | None,
    pct: float = 25.0,
    *,
    sentinel: str | None = None,
) -> UsageEntry:
    return UsageEntry(
        sentinel=sentinel,
        last_good={"five_hour": {"pct": pct, "resets_at": _iso_in(7200)}},
        fetched_at=fetched_at,
        age_s=(time.time() - fetched_at) if fetched_at is not None else None,
    )


class FakeSwitcher:
    """Structured-surface stand-in for ClaudeAccountSwitcher."""

    def __init__(self, accounts: list[AccountSnapshot], backup_dir: Path):
        self._accounts = list(accounts)
        self.backup_dir = backup_dir
        self.active = next(
            (a.number for a in accounts if a.is_active), None
        )
        self.calls: list[tuple] = []
        self.fetch_sets: list[set[str] | None] = []
        self.plan_refreshes = 0
        self.desktop_notes: dict[str, str] = {}
        #: The ``shown`` row each add-token was handed.
        self.shown: list[dict | None] = []

    # -- surface the TUI consumes ------------------------------------------

    def desktop_removal_note(self, account_num: str) -> str | None:
        return self.desktop_notes.get(str(account_num))

    def refresh_subscription_plans(self) -> None:
        self.plan_refreshes += 1

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self.fetch_sets.append(fetch)
        return AccountsSnapshot(
            active_number=self.active,
            accounts=tuple(self._accounts),
            taken_at=time.time(),
        )

    def current_account_number(self) -> str | None:
        return self.active

    def account_policies(self) -> dict:
        return {}

    def switchable_account_numbers(self) -> list[str]:
        return []

    def switch_to(
        self, identifier: str, json_output: bool = False, force: bool = False
    ) -> dict:
        self.calls.append(("switch_to", str(identifier)))
        old = self.active
        self.active = str(identifier)
        self._accounts = [
            dataclasses.replace(a, is_active=(a.number == self.active))
            for a in self._accounts
        ]
        return {
            "switched": True,
            "from": {"number": int(old) if old else None, "email": ""},
            "to": {
                "number": int(identifier),
                "email": f"user{identifier}@example.com",
            },
            "reason": "requested",
        }

    def switch(self, strategy: str | None = None, json_output: bool = False) -> dict:
        self.calls.append(("switch", strategy))
        return {"switched": False, "from": None, "to": None, "reason": "no-better-target"}

    def remove_account(
        self, identifier: str, assume_yes: bool = False, shown: dict | None = None
    ) -> None:
        self.calls.append(("remove", str(identifier), assume_yes))
        self._accounts = [a for a in self._accounts if a.number != str(identifier)]
        print(f"Removed account {identifier}")

    def set_account_disabled(self, identifier: str, disabled: bool) -> None:
        self.calls.append(("set_disabled", str(identifier), disabled))
        self._accounts = [
            dataclasses.replace(a, disabled=disabled)
            if a.number == str(identifier)
            else a
            for a in self._accounts
        ]
        verb = "Disabled" if disabled else "Enabled"
        print(f"{verb} Account-{identifier}")

    def add_account(self, slot: int | None = None, assume_yes: bool = False) -> None:
        self.calls.append(("add", slot, assume_yes))
        print("Added Account 9: fresh@example.com")

    def add_account_from_token(
        self,
        token: str,
        email: str | None = None,
        slot: int | None = None,
        assume_yes: bool = False,
        shown: dict | None = None,
    ) -> None:
        self.shown.append(shown)
        self.calls.append(("add_token", token, email, slot, assume_yes))
        print(f"Added Account {slot or 9}")

    def login_account(self) -> None:
        self.calls.append(("login",))
        print("Added Account 9: signed-in@example.com")

    def set_poll_policy_inputs(
        self, threshold: float, weekly_threshold: float | None, models: tuple[str, ...]
    ) -> None:
        self._poll_inputs_override = (threshold, weekly_threshold, models)

    def clear_poll_policy_inputs(self) -> None:
        self._poll_inputs_override = None


class BlockingSnapshotSwitcher(FakeSwitcher):
    """Fake switcher with independently gated normal/store snapshot lanes."""

    def __init__(
        self,
        normal_account: AccountSnapshot,
        store_account: AccountSnapshot,
        backup_dir: Path,
    ):
        super().__init__([normal_account], backup_dir)
        self.normal_account = normal_account
        self.store_account = store_account
        self.normal_started = threading.Event()
        self.normal_release = threading.Event()
        self.normal_done = threading.Event()
        self.store_started = threading.Event()
        self.store_release = threading.Event()
        self.store_done = threading.Event()
        self.block_store = False

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self.fetch_sets.append(fetch)
        if fetch is None:
            self.normal_started.set()
            self.normal_release.wait(timeout=2)
            self.normal_done.set()
            account = self.normal_account
        else:
            self.store_started.set()
            if self.block_store:
                self.store_release.wait(timeout=2)
            self.store_done.set()
            account = self.store_account
        return AccountsSnapshot(
            active_number=account.number,
            accounts=(account,),
            taken_at=time.time(),
        )


class RealRosterSwitcher(FakeSwitcher):
    """The dashboard's snapshot and remove over a real account list."""

    def __init__(self, real: ClaudeAccountSwitcher, backup_dir: Path):
        super().__init__([], backup_dir)
        self.real = real

    def rows(self) -> dict:
        return self.real._get_sequence_data()["accounts"]

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        self._accounts = [
            dataclasses.replace(
                make_account(int(num), email=row["email"]),
                org_name=row["organizationName"],
                org_uuid=row["organizationUuid"],
            )
            for num, row in sorted(self.rows().items())
        ]
        return super().accounts_snapshot(fetch)

    def remove_account(self, identifier: str, assume_yes: bool = False, **shown) -> None:
        self.real.remove_account(identifier, assume_yes, **shown)


def make_app(fake: FakeSwitcher):
    from claude_swap.tui.app import CswapApp

    return CswapApp(fake)


async def settle(pilot) -> None:
    """Let thread workers finish and their UI updates apply.

    The (fake) auto engine worker deliberately runs until its screen stops
    it, so waiting on it would block; wait on everything else.
    """
    app = pilot.app
    pending = [w for w in app.workers if w.group != "engine"]
    if pending:
        await app.workers.wait_for_complete(pending)
    await pilot.pause()
    await pilot.pause()


async def wait_event(event: threading.Event, timeout: float = 1.0) -> None:
    assert await asyncio.to_thread(event.wait, timeout)


async def menu_select(pilot, action_id: str) -> None:
    """Drive the dashboard menu: highlight the entry by id, press Enter."""
    from textual.widgets import ListView

    from claude_swap.tui.widgets import MenuItem

    menu = pilot.app.screen.query_one("#menu", ListView)
    items = list(menu.query(MenuItem))
    menu.index = next(
        i for i, item in enumerate(items) if item.action_id == action_id
    )
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


# ---------------------------------------------------------------------------
# Data service units (sync)
# ---------------------------------------------------------------------------


class TestFormatting:
    def test_format_duration(self):
        assert tui_data.format_duration(42) == "42s"
        assert tui_data.format_duration(180) == "3m"
        assert tui_data.format_duration(7980) == "2h 13m"
        assert tui_data.format_duration(3600 * 26) == "1d 2h"

    def test_format_age_fresh_is_silent(self):
        # Ages inside the serve TTL are the polling cadence at work, not
        # staleness worth flagging.
        assert tui_data.format_age(3.0) is None
        assert tui_data.format_age(120) is None
        assert tui_data.format_age(None) is None
        assert tui_data.format_age(400) == "· 6m ago"

    def test_sentinel_labels_match_cswap_list(self):
        # The TUI must describe sentinel states with the exact wording `cswap
        # list` prints — owned-and-expired means Claude Code refreshes the
        # active account, not that the user must re-login.
        assert (
            tui_data.sentinel_label(USAGE_TOKEN_EXPIRED)
            == "token expired — refresh deferred this pass; retries automatically"
        )
        from claude_swap.switcher import SENTINEL_NOTES

        for sentinel, note in SENTINEL_NOTES.items():
            assert tui_data.sentinel_label(sentinel) == note
        assert tui_data.sentinel_label("unknown state") == "unknown state"

    def test_sentinel_card_shows_last_seen_like_cswap_list(self):
        # A sentinel is a live overlay — the entry can still carry the last
        # good measurement, and `cswap list` prints it as a "last seen" line.
        # The card must too (except for API-key accounts, which have no quota).
        from claude_swap.tui.widgets import account_card_text

        entry = UsageEntry(
            sentinel=USAGE_TOKEN_EXPIRED,
            last_good={"five_hour": {"pct": 53.0}},
            fetched_at=time.time() - 720,
            age_s=720.0,
        )
        card = account_card_text(make_account(1, active=True, entry=entry), 80).plain
        assert "token expired — refresh deferred this pass; retries automatically" in card
        assert "last seen 53% used" in card

        no_history = account_card_text(
            make_account(1, entry=UsageEntry(sentinel=USAGE_TOKEN_EXPIRED)), 80
        ).plain
        assert "last seen" not in no_history

        api_key = account_card_text(
            make_account(
                1,
                kind="api_key",
                entry=dataclasses.replace(entry, sentinel=USAGE_API_KEY),
            ),
            80,
        ).plain
        assert "last seen" not in api_key

    def test_account_card_uses_light_palette_when_passed(self):
        from claude_swap.tui.theme import ACCENT_LIGHT, CSWAP_LIGHT, Palette
        from claude_swap.tui.widgets import account_card_text

        acc = make_account(1, active=True, entry=make_entry(pct5=95.0))
        text = account_card_text(acc, 100, palette=Palette.from_theme(CSWAP_LIGHT))
        styles = {str(span.style) for span in text.spans}
        assert any(ACCENT_LIGHT in s for s in styles)  # active marker uses light accent

    def test_window_helpers(self):
        entry = make_entry(pct5=47.0)
        assert tui_data.window_pct(entry.last_good, "five_hour") == 47.0
        assert tui_data.window_pct(None, "five_hour") is None
        text = tui_data.window_reset_text(entry.last_good, "five_hour", time.time())
        assert text is not None and text.startswith("resets ")
        assert tui_data.window_reset_text(None, "five_hour", time.time()) is None

    def test_reset_clock(self):
        # Same-day reset → bare HH:MM; a reset days out carries its date.
        now = time.time()
        entry = make_entry()  # 5h resets in 2h, 7d in 3d
        clock5 = tui_data.reset_clock(entry.last_good["five_hour"], now)
        assert clock5 is not None and clock5.count(":") == 1
        clock7 = tui_data.reset_clock(entry.last_good["seven_day"], now)
        import calendar

        months = list(calendar.month_abbr)[1:]
        assert clock7 is not None and any(m in clock7 for m in months)

    def test_reset_clock_unknown_or_elapsed_is_none(self):
        now = time.time()
        assert tui_data.reset_clock(None, now) is None
        assert tui_data.reset_clock({"pct": 5.0}, now) is None
        assert tui_data.reset_clock({"resets_at": "garbage"}, now) is None
        # elapsed reset: the row says "resets now" — no clock to show
        elapsed = {"resets_at": _iso_in(-60)}
        assert tui_data.reset_clock(elapsed, now) is None
        assert tui_data.reset_text(elapsed, now) == "resets now"

    def test_window_past_its_reset_is_a_row_drawn_as_unknown(self):
        # Issue #376: the stored figure describes the window that ended, so
        # the row has none and no at-limit or pace marker, and says how long
        # ago it ended and when.
        from claude_swap.tui.widgets import mini_account_text, usage_rows

        entry = make_entry(pct5=19.0, pct7=22.0, scoped=[("Fable", 100.0)])
        entry.last_good["five_hour"]["resets_at"] = _iso_in(-(3 * 3600 + 330))
        entry.last_good["scoped"][0]["resets_at"] = _iso_in(-(3 * 3600 + 330))
        now = time.time()
        five, seven, fable = usage_rows(entry.last_good, now, entry.fetched_at)
        assert five[:3] == ("5h", None, "reset 3h 5m ago")
        assert five[3].startswith("reset 3h 5m ago · ")
        assert seven[:2] == ("7d", 22.0) and seven[2].startswith("resets ")
        assert fable[:3] == ("Fable", None, "reset 3h 5m ago")
        mini = mini_account_text(make_account(2, entry=entry), now).plain
        assert "5h ? · 7d 22%" in mini and "Fable" not in mini


def _bump(path: Path) -> None:
    """A write as a stat stamp sees it: a later mtime, same size and inode."""
    ns = path.stat().st_mtime_ns + 1_000_000
    os.utime(path, ns=(ns, ns))


class TestSnapshotSource:
    def _source(self, tmp_path: Path, accounts=None):
        fake = FakeSwitcher(
            accounts
            or [make_account(1, active=True), make_account(2)],
            tmp_path,
        )
        return fake, tui_data.SnapshotSource(fake)

    def test_every_pass_is_store_governed(self, tmp_path):
        # Pacing lives in the usage store (poll plans + freshness + atomic
        # reservation), so every take is the same on-demand pass `cswap list`
        # runs — including the user's explicit refresh, which cannot bypass
        # the store's per-account cadence.
        fake, source = self._source(tmp_path)
        source.take()
        source.take()
        source.take(full=True)
        assert fake.fetch_sets == [None, None, None]

    def test_store_only_never_fetches(self, tmp_path):
        fake, source = self._source(tmp_path)
        source.take(store_only=True)
        assert fake.fetch_sets == [set()]

    # -- the store-only poll re-reads only when a tracked stamp moved ---------

    def _stamped(self, tmp_path):
        """A source over a macOS-shaped scratch HOME: a login keychain file, the
        plaintext credentials file, the backup root with its state directories,
        and a clock the test moves."""
        home = Path.home()
        files = [
            home / "Library" / "Keychains" / "login.keychain-db",
            home / ".claude" / ".credentials.json",
        ]
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        dirs = [tmp_path / "cache", tmp_path / "credentials"]
        for path in dirs:
            path.mkdir()
        clock = [1000.0]
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        source = tui_data.SnapshotSource(fake, clock=lambda: clock[0])
        return fake, source, clock, {"keychain": files[0], "plaintext": files[1],
                                     "state": tmp_path, "cache": dirs[0],
                                     "credentials": dirs[1]}

    def test_store_only_polls_inside_the_floor_read_the_store_once(self, tmp_path):
        fake, source, clock, _ = self._stamped(tmp_path)
        fake._accounts = [make_account(1, active=True, entry=make_usage_at(990.0))]
        source.take(store_only=True)
        for _ in range(9):  # nine more 3 s polls, all inside 30 s
            clock[0] += 3.0
            polled = source.take(store_only=True)
        assert fake.fetch_sets == [set()]
        # The reused snapshot is as of now, not of the read.
        assert polled.taken_at == 1027.0
        assert polled.accounts[0].usage.age_s == 37.0

    def test_an_invalidate_during_a_take_is_not_lost(self, tmp_path):
        fake, source, _, _ = self._stamped(tmp_path)
        real = fake.accounts_snapshot

        def invalidated_meanwhile(fetch=None):
            snap = real(fetch=fetch)
            if len(fake.fetch_sets) == 1:
                source.invalidate()
            return snap

        fake.accounts_snapshot = invalidated_meanwhile
        source.take(store_only=True)
        source.take(store_only=True)
        assert fake.fetch_sets == [set(), set()]

    def test_plans_refresh_only_after_the_store_was_read(self, tmp_path):
        """refresh_plans re-reads every slot's credential, so a poll that reused
        the snapshot owes none: the reread floor would otherwise be moot."""
        fake, source, clock, handles = self._stamped(tmp_path)
        for _ in range(5):  # five 3 s polls, all inside 30 s
            source.take(store_only=True)
            source.refresh_plans()
            clock[0] += 3.0
        assert fake.plan_refreshes == 1
        _bump(handles["keychain"])
        source.take(store_only=True)
        source.refresh_plans()
        source.refresh_plans()  # nothing was read in between
        assert fake.plan_refreshes == 2

    @pytest.mark.parametrize("move, kwargs", [
        (lambda h, c, s: _bump(h["keychain"]), {"store_only": True}),
        (lambda h, c, s: _bump(h["plaintext"]), {"store_only": True}),
        (lambda h, c, s: _bump(h["state"]), {"store_only": True}),
        # a file replaced inside one of these does not move the root
        (lambda h, c, s: _bump(h["cache"]), {"store_only": True}),
        (lambda h, c, s: _bump(h["credentials"]), {"store_only": True}),
        (lambda h, c, s: c.__setitem__(0, c[0] + 30.0), {"store_only": True}),
        (lambda h, c, s: c.__setitem__(0, c[0] - 1.0), {"store_only": True}),  # went back
        (lambda h, c, s: s.invalidate(), {"store_only": True}),  # the TUI forces one
        (lambda h, c, s: None, {"store_only": True, "full": True}),
        (lambda h, c, s: None, {}),  # a fetch-eligible pass is never skipped
    ])
    def test_a_moved_stamp_a_forced_refresh_or_the_floor_reads_again(
        self, tmp_path, move, kwargs
    ):
        fake, source, clock, handles = self._stamped(tmp_path)
        source.take(store_only=True)
        move(handles, clock, source)
        source.take(**kwargs)
        assert len(fake.fetch_sets) == 2

    def test_a_rewritten_pin_identity_reads_again(self, tmp_path):
        # One directory down: writing it moves no stamped directory.
        fake, source, _, handles = self._stamped(tmp_path)
        identity = handles["state"] / pin.PIN_DIRNAME / pin.PIN_IDENTITY_FILENAME
        identity.parent.mkdir()
        identity.write_bytes(b"x")
        source.take(store_only=True)
        _bump(identity)
        source.take(store_only=True)
        assert len(fake.fetch_sets) == 2

    def test_without_a_keychain_stamp_every_poll_reads(self, tmp_path):
        fake, source, _, handles = self._stamped(tmp_path)
        handles["keychain"].unlink()  # not macOS, or unreadable: today's cadence
        source.take(store_only=True)
        source.take(store_only=True)
        assert len(fake.fetch_sets) == 2

    def test_expired_sentinel_retained_until_fetched_at_advances(self, tmp_path):
        # The credential is still the rejected bytes (same access_token_fp on
        # both passes): the worker just has not produced a new fetch yet.
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
            access_token_fp="fp-rejected",
        )
        fresh_same_stamp = make_account(
            1, active=True, entry=make_usage_at(100.0),
            access_token_fp="fp-rejected",
        )
        fresh_new_stamp = make_account(1, active=True, entry=make_usage_at(101.0))
        fake, source = self._source(tmp_path, [expired])

        assert source.take().accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [fresh_same_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [fresh_new_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel is None

    def test_expired_sentinel_clears_once_credential_is_healthy_again(self, tmp_path):
        # Claude Code refreshed the rejected credential (a new fingerprint)
        # while a 429 backoff held `fetched_at` still: the badge must go.
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
            access_token_fp="fp-rejected",
        )
        healthy_same_stamp = make_account(
            1, active=True, entry=make_usage_at(100.0),
            access_token_fp="fp-refreshed",
        )
        fake, source = self._source(tmp_path, [expired])

        assert source.take().accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [healthy_same_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel is None

    def test_expired_sentinel_clears_on_superseding_sentinel(self, tmp_path):
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        api_key = make_account(
            1,
            active=True,
            kind="api_key",
            entry=make_usage_at(None, sentinel=USAGE_API_KEY),
        )
        fake, source = self._source(tmp_path, [expired])

        source.take()
        fake._accounts = [api_key]
        assert source.take(store_only=True).accounts[0].usage.sentinel == USAGE_API_KEY

    def test_expired_sentinel_clears_on_identity_replacement(self, tmp_path):
        expired = make_account(
            1,
            active=True,
            email="old@example.com",
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        replacement = make_account(
            1,
            active=True,
            email="new@example.com",
            entry=make_usage_at(100.0),
        )
        fake, source = self._source(tmp_path, [expired])

        source.take()
        fake._accounts = [replacement]
        assert source.take(store_only=True).accounts[0].usage.sentinel is None

    def test_late_worker_fetched_at_regression_is_rejected(self, tmp_path):
        newer = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        older = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        fake, source = self._source(tmp_path, [newer])

        source.take()
        fake._accounts = [older]
        snap = source.take(store_only=True)
        usage = snap.accounts[0].usage
        assert usage.fetched_at == 200.0
        assert usage.last_good["five_hour"]["pct"] == 80.0

    def test_late_expired_sentinel_cannot_replace_newer_usage(self, tmp_path):
        newer = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        older = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, pct=10.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        fake, source = self._source(tmp_path, [newer])

        source.take()
        fake._accounts = [older]
        usage = source.take(store_only=True).accounts[0].usage
        assert usage.sentinel is None
        assert usage.fetched_at == 200.0
        assert usage.last_good["five_hour"]["pct"] == 80.0


class TestUsageRows:
    """The card's rows must mirror the CLI's _format_usage_lines semantics."""

    def test_absent_window_produces_no_row(self):
        from claude_swap.tui.widgets import usage_rows

        entry = make_entry(pct5=47.0, pct7=None)  # annual plan: no 7d window
        labels = [label for label, *_ in usage_rows(entry.last_good, time.time())]
        assert labels == ["5h"]

    def test_scoped_models_and_over_limit_marker(self):
        from claude_swap.tui.widgets import usage_rows

        entry = make_entry(scoped=[("Fable", 100.0), ("Opus", 12.0)])
        rows = usage_rows(entry.last_good, time.time())
        labels = [label for label, *_ in rows]
        assert labels == ["5h", "7d", "Fable", "Opus"]
        fable = next(row for row in rows if row[0] == "Fable")
        assert "(!)" in fable[2]
        # the marker stays terminal in the clock-extended variant too
        assert fable[3].endswith("(!)") and " · " in fable[3]

    def test_spend_row_first_with_amounts(self):
        from claude_swap.tui.widgets import usage_rows

        entry = make_entry(spend={"used": 12.5, "limit": 50.0, "pct": 25.0, "currency": "USD"})
        rows = usage_rows(entry.last_good, time.time())
        assert rows[0][0] == "$$"
        assert "$12.50 / $50.00" in rows[0][2]

    def test_suffix_full_extends_countdown_with_clock(self):
        from claude_swap.tui.widgets import usage_rows

        entry = make_entry(pct5=47.0)
        row5 = usage_rows(entry.last_good, time.time())[0]
        assert row5[2].startswith("resets ")
        assert row5[3].startswith(row5[2] + " · ")

    def test_spend_clock_sits_with_reset_not_after_amounts(self):
        from claude_swap.tui.widgets import usage_rows

        entry = make_entry(
            spend={
                "used": 12.5,
                "limit": 50.0,
                "pct": 25.0,
                "currency": "USD",
                "resets_at": _iso_in(7200),
            }
        )
        spend = usage_rows(entry.last_good, time.time())[0]
        assert spend[0] == "$$"
        assert " · " in spend[3]
        assert spend[3].index(" · ") < spend[3].index("$12.50")

    def test_no_data_no_rows(self):
        from claude_swap.tui.widgets import usage_rows

        assert usage_rows(None, time.time()) == []
        assert usage_rows({}, time.time()) == []

    def test_window_without_a_figure_is_a_row_drawn_as_unknown(self):
        # ``utilization: null`` keeps its row with no pct; the card draws it as
        # "usage unknown".
        from claude_swap.tui.widgets import account_card_text, mini_account_text, usage_rows

        entry = make_entry(pct5=47.0, pct7=12.0)
        entry.last_good["five_hour"]["pct"] = None
        now = time.time()
        rows = usage_rows(entry.last_good, now)
        assert [(label, pct) for label, pct, *_ in rows] == [("5h", None), ("7d", 12.0)]
        assert rows[0][2].startswith("resets ")
        card = account_card_text(make_account(1, entry=entry), 80, now=now).plain
        assert "5h" in card and "usage unknown" in card and " 0%" not in card
        mini = mini_account_text(make_account(2, entry=entry), now).plain
        assert "5h ? · 7d 12%" in mini

    @pytest.mark.parametrize("key", ["five_hour", "seven_day"])
    @pytest.mark.parametrize("width", [60, 70, 80])
    def test_unknown_row_stays_within_the_card_width(self, key, width):
        # "usage unknown" is wider than " NNN%": the row must budget for it
        # when deciding whether the clock-extended reset suffix fits.
        from claude_swap.tui.widgets import account_card_text

        entry = make_entry(pct5=47.0, pct7=12.0)
        entry.last_good[key]["pct"] = None
        card = account_card_text(make_account(1, entry=entry), width, now=time.time()).plain
        assert all(len(line) <= width for line in card.splitlines()), card

    def test_seven_day_ahead_of_pace_marker(self):
        # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
        from claude_swap.tui.widgets import usage_rows

        now = time.time()
        last_good = {"seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 6)}}
        row = usage_rows(last_good, now, now)[0]
        assert "(ahead of pace)" in row[2]
        assert "(ahead of pace)" in row[3]

    def test_five_hour_never_shows_pace_marker(self):
        from claude_swap.tui.widgets import usage_rows

        now = time.time()
        last_good = {"five_hour": {"pct": 90.0, "resets_at": _iso_in(3600 * 4)}}
        row = usage_rows(last_good, now, now)[0]
        assert "pace" not in row[2]

    def test_scoped_ahead_of_pace_marker(self):
        from claude_swap.tui.widgets import usage_rows

        now = time.time()
        last_good = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": _iso_in(86400 * 6)}]}
        row = usage_rows(last_good, now, now)[0]
        assert "(ahead of pace)" in row[2]

    def test_maxed_scoped_marker_wins_over_pace(self):
        from claude_swap.tui.widgets import usage_rows

        now = time.time()
        last_good = {"scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso_in(86400 * 6)}]}
        row = usage_rows(last_good, now, now)[0]
        assert "(!)" in row[2]
        assert "ahead of pace" not in row[2]

    def test_rejected_probe_shows_a_maxed_row(self):
        from claude_swap.tui.widgets import usage_rows

        now = time.time()
        last_good = {
            "five_hour": {"pct": 20.0},
            "seven_day": {"pct": 30.0},
            "rejected": {"retry_after_s": 3600.0, "resets_at": _iso_in(3600)},
            "source": "headers",
        }
        label, pct, suffix, _full = usage_rows(last_good, now, now)[-1]
        assert (label, pct) == ("probe", 100.0)
        assert suffix.startswith("rejected (!)") and "resets" in suffix

    def test_no_pace_marker_without_fetched_at(self):
        from claude_swap.tui.widgets import usage_rows

        now = time.time()
        last_good = {"seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 6)}}
        row = usage_rows(last_good, now)[0]
        assert "pace" not in row[2]

    def test_card_shows_clock_only_where_it_fits(self):
        # Per-row degradation: the wide card shows every clock, a mid width
        # keeps 5h/7d clocks while the longer spend row falls back to its
        # countdown, and a narrow card is exactly the old countdown-only look.
        from claude_swap.tui.widgets import account_card_text

        entry = make_entry(
            spend={
                "used": 12.5,
                "limit": 50.0,
                "pct": 25.0,
                "currency": "USD",
                "resets_at": _iso_in(7200),
            }
        )
        acc = make_account(1, active=True, entry=entry)

        wide = account_card_text(acc, 100).plain
        assert wide.count(" · ") == 3

        mid_lines = account_card_text(acc, 78).plain.splitlines()
        spend_line = next(line for line in mid_lines if "$12.50" in line)
        assert " · " not in spend_line
        for line in mid_lines:
            if "resets" in line and "$12.50" not in line:
                assert " · " in line

        narrow = account_card_text(acc, 40).plain
        assert " · " not in narrow


class TestMiniAccountText:
    def test_rejected_probe_is_flagged(self):
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = UsageEntry(
            last_good={
                "five_hour": {"pct": 20.0},
                "seven_day": {"pct": 30.0},
                "rejected": {"retry_after_s": None, "resets_at": None},
            },
            fetched_at=now,
            age_s=0.0,
        )
        text = mini_account_text(make_account(1, entry=entry), now).plain
        assert text.endswith("5h 20% · 7d 30% · rejected (!)")

    def test_seven_day_ahead_of_pace_marker(self):
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = UsageEntry(
            last_good={"seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 6)}},
            fetched_at=now,
            age_s=0.0,
        )
        acc = make_account(1, entry=entry)
        assert "(ahead)" in mini_account_text(acc, now).plain

    def test_five_hour_never_shows_pace_marker(self):
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = UsageEntry(
            last_good={"five_hour": {"pct": 90.0, "resets_at": _iso_in(3600 * 4)}},
            fetched_at=now,
            age_s=0.0,
        )
        acc = make_account(1, entry=entry)
        assert "pace" not in mini_account_text(acc, now).plain

    def test_no_pace_marker_without_fetched_at(self):
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = UsageEntry(
            last_good={"seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 6)}},
            fetched_at=None,
            age_s=None,
        )
        acc = make_account(1, entry=entry)
        assert "pace" not in mini_account_text(acc, now).plain

    @pytest.mark.parametrize(
        "pct5, pct7, scoped, spent, usage",
        [
            (30.0, 50.0, None, 95.0, "5h 30% · 7d 50% · $$ 95%"),
            (30.0, None, [("Fable", 100.0)], 95.0, "5h 30% · Fable (!) · $$ 95%"),
            (None, None, None, 95.0, "$$ 95%"),
            (None, None, None, 100.0, "$$ 100%"),
        ],
    )
    def test_spend_percentage_ends_the_usage(self, pct5, pct7, scoped, spent, usage):
        from claude_swap.tui.widgets import mini_account_text

        entry = make_entry(pct5, pct7, scoped=scoped, spend=_spend(spent))
        text = mini_account_text(make_account(1, entry=entry), time.time()).plain
        assert text.partition("]   ")[2] == usage

    def test_stale_spend_percentage_is_dimmed(self):
        from claude_swap.tui.widgets import mini_account_text
        from claude_swap.usage_store import STALE_OK_S

        entry = make_entry(spend=_spend(95.0), age_s=STALE_OK_S + 1)
        text = mini_account_text(make_account(1, entry=entry), time.time())
        (style,) = [s.style for s in text.spans if text.plain[s.start:s.end] == "95%"]
        assert str(style).endswith(" dim")

    @pytest.mark.parametrize("show", [True, False])
    def test_org_tag_follows_show_tag(self, show):
        from claude_swap.tui.widgets import account_card_text, mini_account_text

        acc = dataclasses.replace(make_account(1, active=True), org_name="acme")
        card = account_card_text(acc, 80, show_tag=show).plain
        mini = mini_account_text(acc, time.time(), show_tag=show).plain
        assert ("[acme]" in card) is show
        assert ("[acme]" in mini) is show


class TestOrgTagSetting:
    @pytest.mark.parametrize(
        "mode, shown", [("on", (True, True, True)), ("off", (False, False, False))]
    )
    def test_org_tag_on_and_off_ignore_email_sharing(self, tmp_path, mode, shown):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"orgTag": mode}}))
        accounts = [
            make_account(n, email=email)
            for n, email in ((1, "dup@example.com"), (2, "dup@example.com"), (3, "solo@example.com"))
        ]
        app = make_app(FakeSwitcher(accounts, tmp_path))
        app.snapshot = AccountsSnapshot(
            active_number=None, accounts=tuple(accounts), taken_at=time.time()
        )
        assert tuple(app.tag_shown(a) for a in accounts) == shown


class TestRunAction:
    def test_captures_output_and_payload(self):
        def fn():
            print("hello")
            return {"switched": True}

        result = tui_data.run_action(fn)
        assert result.ok and result.payload == {"switched": True}
        assert "hello" in result.output

    def test_switch_error_is_captured_not_raised(self):
        from claude_swap.exceptions import ClaudeSwitchError

        def fn():
            raise ClaudeSwitchError("boom")

        result = tui_data.run_action(fn)
        assert not result.ok
        assert "boom" in result.output

    def test_unexpected_input_becomes_eoferror(self):
        def fn():
            input("should not block")

        result = tui_data.run_action(fn)
        assert not result.ok
        assert "interactive input" in result.output

    def test_first_line_strips_ansi(self):
        def fn():
            print("\x1b[1mBold headline\x1b[0m")

        assert tui_data.run_action(fn).first_line == "Bold headline"


# ---------------------------------------------------------------------------
# Pilot tests (async)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDashboard:
    async def test_panel_shows_active_full_and_others_mini(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(47.0, 63.0)),
                make_account(2, entry=make_entry(92.0, 71.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            assert "user1@example.com" in panel and "● active" in panel
            assert "resets" in panel  # the active card is the full one
            assert "user2@example.com" in panel and "92%" in panel
            # the mini line has no bars — bar glyphs only in the active card
            mini_part = panel.split("user2@example.com", 1)[1]
            assert "━" not in mini_part

    async def test_the_active_cards_tick_is_at_the_accounts_own_line(self, tmp_path):
        from claude_swap.tui.widgets import AccountsPanel
        from claude_swap.usage_bars import bar_cells

        active = dataclasses.replace(
            make_account(1, active=True), policy=AccountPolicy(threshold=50.0)
        )
        app = make_app(FakeSwitcher([active, make_account(2)], tmp_path))
        async with app.run_test(size=(80, 40)) as pilot:
            await settle(pilot)
            card = app.screen.query_one(AccountsPanel).render().plain
        line = next(ln for ln in card.splitlines() if ln.strip().startswith("5h"))
        bar = line.split()[1]
        width = len(bar)
        assert bar == bar_cells(25.0, width, threshold=50.0).plain
        assert bar != bar_cells(25.0, width, threshold=90.0).plain

    async def test_disabled_marker_on_active_card_and_mini(self, tmp_path):
        # A disabled account is still shown; it's just annotated so the user
        # can see it's held out of auto-rotation — on the full card when it's
        # the active login, and on the one-line form otherwise.
        fake = FakeSwitcher(
            [
                make_account(1, active=True, disabled=True),
                make_account(2, disabled=True),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            assert "● active" in panel  # still the active card
            # both the active card and the mini row carry the marker
            assert panel.count("(disabled)") == 2

    async def test_active_card_skips_absent_window_and_shows_scoped(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(
                    1,
                    active=True,
                    entry=make_entry(pct5=47.0, pct7=None, scoped=[("Fable", 62.0)]),
                )
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            assert "5h" in panel
            assert "7d" not in panel  # annual plan: no invented row
            assert "usage unknown" not in panel
            assert "Fable" in panel and "62%" in panel

    async def test_mini_line_skips_absent_window(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True),
                make_account(2, entry=make_entry(pct5=92.0, pct7=None)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            mini_part = panel.split("user2@example.com", 1)[1]
            assert "5h 92%" in mini_part
            assert "7d" not in mini_part

    async def test_mini_line_shows_a_budget_only_account(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True),
                make_account(2, entry=make_entry(None, None, spend=_spend(95.0))),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            mini_part = panel.split("user2@example.com", 1)[1]
            assert "$$ 95%" in mini_part
            assert "usage unknown" not in mini_part

    async def test_menu_is_default_navigation_and_nests(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            from claude_swap.tui.widgets import MenuItem

            menu = app.screen.query_one("#menu", ListView)
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids == [
                "switch",
                "watch",
                "auto",
                "add-menu",
                "disable-menu",
                "remove-menu",
                "theme-menu",
                "quit",
            ]
            # nest into Add (index 3), then back out with escape
            await pilot.press("down", "down", "down", "enter")
            await pilot.pause()
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids == ["add-signin", "add-login", "add-token", "back"]
            await pilot.press("escape")
            await pilot.pause()
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids[0] == "switch"

    async def test_remove_menu_shows_alias_before_email(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, alias="dev"),
                make_account(2, email="plain@example.com"),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            from claude_swap.tui.widgets import MenuItem

            await menu_select(pilot, "remove-menu")
            from textual.widgets import Static

            menu = app.screen.query_one("#menu", ListView)
            labels = [
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            ]
            assert any("dev (user1@example.com)" in label for label in labels)
            assert any("plain@example.com" in label for label in labels)
            assert not any("(plain@example.com)" in label for label in labels)

    async def test_remove_menu_label_renders_bracket_tag_literally(self, tmp_path):
        # The remove menu labels each account with `[{display_tag}]`, and an
        # org name of "red" makes that literally "[red]" — a valid Rich
        # color markup tag. MenuItem must render it as text, not consume it
        # as styling (which would silently drop the tag from the label).
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"orgTag": "on"}}))
        fake = FakeSwitcher(
            [dataclasses.replace(make_account(1, active=True), org_name="red")],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView, Static

            from claude_swap.tui.widgets import MenuItem

            await menu_select(pilot, "remove-menu")
            menu = app.screen.query_one("#menu", ListView)
            labels = [
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            ]
            assert any("[red]" in label for label in labels)

    async def test_org_tag_auto_tags_only_shared_email_on_every_view(self, tmp_path):
        from textual.widgets import ListView, Static

        from claude_swap.tui.widgets import AccountCard, AccountsPanel, MenuItem

        accounts = [
            dataclasses.replace(
                make_account(n, active=n == 1, email=email), org_name=org
            )
            for n, email, org in (
                (1, "dup@example.com", "orgA"),
                (2, "dup@example.com", "orgB"),
                (3, "solo@example.com", "solo"),
            )
        ]
        app = make_app(FakeSwitcher(accounts, tmp_path))

        def tags(text: str) -> set[str]:
            return {o for o in ("orgA", "orgB", "solo") if f"[{o}]" in text}

        async with app.run_test(size=(100, 32)) as pilot:
            # Menus entered by action, not keys: one pause instead of five.
            await app.workers.wait_for_complete(
                [w for w in app.workers if w.group != "engine"]
            )
            assert tags(app.screen.query_one(AccountsPanel).render().plain) == {
                "orgA", "orgB"
            }
            await app.screen._dispatch("remove-menu")
            menu = app.screen.query_one("#menu", ListView)
            labels = " ".join(
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            )
            assert tags(labels) == {"orgA", "orgB"}
            app.screen.action_open_switch()
            await pilot.pause()
            cards = " ".join(c.render().plain for c in app.screen.query(AccountCard))
            assert tags(cards) == {"orgA", "orgB"}

    async def test_back_menu_entry_pops_submenu(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            from claude_swap.tui.widgets import MenuItem

            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "back")
            menu = app.screen.query_one("#menu", ListView)
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids[0] == "switch"

    async def test_vim_keys_move_menu_cursor(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView

            menu = app.screen.query_one("#menu", ListView)
            assert menu.index == 0
            await pilot.press("j")
            assert menu.index == 1
            await pilot.press("k")
            assert menu.index == 0

    async def test_s_opens_switch_screen_and_enter_switches(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from claude_swap.tui.dashboard import DashboardScreen, SwitchScreen
            from claude_swap.tui.widgets import AccountItem

            assert isinstance(app.screen, SwitchScreen)
            listview = app.screen.query_one("#accounts", ListView)
            items = list(listview.query(AccountItem))
            assert [item.number for item in items] == ["1", "2"]
            assert listview.index == 0  # starts on the active account
            await pilot.press("down", "enter")
            await settle(pilot)
            assert ("switch_to", "2") in fake.calls
            assert isinstance(app.screen, DashboardScreen)  # popped back
            assert app.snapshot.active_number == "2"

    async def test_switch_screen_escape_backs_out(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("enter")  # menu: Switch account…
            await pilot.pause()
            from claude_swap.tui.dashboard import DashboardScreen, SwitchScreen

            assert isinstance(app.screen, SwitchScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert not any(call[0] == "switch_to" for call in fake.calls)

    async def test_sign_in_via_menu_hands_over_the_terminal_and_shows_the_result(
        self, tmp_path, monkeypatch
    ):
        """The headless test driver cannot suspend, so ``suspend`` is replaced
        by a marker that records the sign-in ran inside it."""
        import contextlib

        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        suspended: list[int] = []

        @contextlib.contextmanager
        def suspend():
            yield
            suspended.append(len(fake.calls))

        monkeypatch.setattr(app, "suspend", suspend)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-signin")
            from claude_swap.tui.modals import ConfirmModal, OutputModal

            assert isinstance(app.screen, ConfirmModal)
            assert not fake.calls
            await pilot.press("y")
            await settle(pilot)
            assert fake.calls == [("login",)]
            assert suspended == [1]
            assert isinstance(app.screen, OutputModal)
            assert app.busy is False

    async def test_sign_in_via_menu_cancel_is_safe(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-signin")
            await pilot.press("n")
            await settle(pilot)
            assert not fake.calls

    async def test_an_unexpected_sign_in_error_keeps_the_dashboard_open(
        self, tmp_path, monkeypatch
    ):
        """Reported like the error of any other action, once the app has the
        terminal back."""
        import contextlib

        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        resumed: list[bool] = []

        @contextlib.contextmanager
        def suspend():
            yield
            resumed.append(True)

        def login_account():
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(app, "suspend", suspend)
        monkeypatch.setattr(fake, "login_account", login_account)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            app._on_signin_confirm(True)
            await settle(pilot)
            from claude_swap.tui.dashboard import DashboardScreen

            assert resumed == [True]
            assert isinstance(app.screen, DashboardScreen)
            assert [n.message for n in app._notifications] == [
                "Action failed: [Errno 28] No space left on device"
            ]

    async def test_sign_in_where_the_terminal_cannot_be_handed_over(self, tmp_path):
        """No sign-in is started; the notice names the command to run."""
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            app._on_signin_confirm(True)
            await settle(pilot)
            from claude_swap.tui.dashboard import DashboardScreen

            assert not fake.calls
            assert isinstance(app.screen, DashboardScreen)

    async def test_remove_via_menu_confirms_then_removes(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            await menu_select(pilot, "remove:2")
            from claude_swap.tui.modals import ConfirmModal

            assert isinstance(app.screen, ConfirmModal)
            await pilot.press("y")
            await settle(pilot)
            assert ("remove", "2", True) in fake.calls

    async def test_remove_confirmation_names_the_desktop_folder(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        fake.desktop_notes["2"] = "Its Claude Desktop folder (3 MB) is deleted too."
        app = make_app(fake)
        seen: list[str] = []
        pushed = app.push_screen

        def push(screen, *args, **kwargs):
            seen.append(getattr(screen, "_message", ""))
            return pushed(screen, *args, **kwargs)

        app.push_screen = push
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            app.confirm_remove(make_account(2))
            await settle(pilot)
            app.confirm_remove(make_account(1))
            await settle(pilot)
        asked = [m for m in seen if "Remove account" in m]
        assert "Its Claude Desktop folder (3 MB) is deleted too." in asked[0]
        assert "Claude Desktop" not in asked[1]

    async def test_remove_via_menu_cancel_is_safe(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            await menu_select(pilot, "remove:1")
            await pilot.press("n")
            await settle(pilot)
            assert not any(call[0] == "remove" for call in fake.calls)

    async def test_disable_via_menu_toggles_without_confirm(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "disable-menu")
            await menu_select(pilot, "disable:2")  # no modal — direct action
            await settle(pilot)
            assert ("set_disabled", "2", True) in fake.calls
            # the submenu pops back to root after the toggle
            from textual.widgets import ListView

            from claude_swap.tui.widgets import MenuItem

            menu = app.screen.query_one("#menu", ListView)
            ids = [item.action_id for item in menu.query(MenuItem)]
            assert ids[0] == "switch"

    async def test_disable_menu_row_reflects_state_and_re_enables(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2, disabled=True)],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "disable-menu")
            from textual.widgets import ListView, Static

            from claude_swap.tui.widgets import MenuItem

            menu = app.screen.query_one("#menu", ListView)
            labels = [
                item.query_one(Static).render().plain for item in menu.query(MenuItem)
            ]
            # the already-disabled account offers to enable; the active one to disable
            assert any("(disabled)" in label and "enable" in label for label in labels)
            assert any("disable" in label and "(disabled)" not in label for label in labels)
            # selecting the disabled account flips it back on
            await menu_select(pilot, "disable:2")
            await settle(pilot)
            assert ("set_disabled", "2", False) in fake.calls

    async def test_modal_arrow_keys_choose_button(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            await menu_select(pilot, "remove:2")  # → confirm modal
            # focus starts on the confirm button; → moves to Cancel, enter presses it
            await pilot.press("right", "enter")
            await settle(pilot)
            assert not any(call[0] == "remove" for call in fake.calls)
            # reopen (menu index still on account 2), ← back to confirm, press it
            await pilot.press("enter")
            await pilot.pause()
            await pilot.press("right", "left", "enter")
            await settle(pilot)
            assert ("remove", "2", True) in fake.calls

    async def test_full_refresh_binding(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await pilot.press("f")
            await settle(pilot)
            assert fake.fetch_sets[-1] is None  # full on-demand pass

    async def test_a_requested_refresh_makes_the_source_read(self, tmp_path, monkeypatch):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        invalidated = []
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            monkeypatch.setattr(app.source, "invalidate", lambda: invalidated.append(1))
            app.request_refresh()  # a switch or any user action asks for one this way
            assert invalidated == [1]

    async def test_add_token_via_menu_passes_assume_yes(self, tmp_path):
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-token")
            from textual.widgets import Input

            app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
            app.screen.query_one("#slot", Input).value = "5"
            await pilot.click("#add")
            await settle(pilot)
            assert ("add_token", "sk-ant-oat01-test", None, 5, True) in fake.calls
            assert fake.shown == [{}]  # slot 5 was shown as free

    async def test_add_token_overwrite_hands_over_the_row_it_named(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-token")
            from textual.widgets import Input

            app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
            app.screen.query_one("#slot", Input).value = "2"
            await pilot.click("#add")
            await pilot.pause()
            fake._accounts[1] = make_account(2, email="later@example.com")
            app.snapshot = fake.accounts_snapshot()
            await pilot.press("y")
            await settle(pilot)
            assert [row["email"] for row in fake.shown] == ["user2@example.com"]

    async def test_add_token_with_a_slot_waits_for_the_account_list(self, tmp_path):
        release = threading.Event()

        class NoListYet(FakeSwitcher):
            def accounts_snapshot(self, fetch: set[str] | None = None):
                release.wait(timeout=5)
                return super().accounts_snapshot(fetch)

        fake = NoListYet([make_account(2)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            try:
                await menu_select(pilot, "add-menu")
                await menu_select(pilot, "add-token")
                from textual.widgets import Input

                app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
                app.screen.query_one("#slot", Input).value = "2"
                await pilot.click("#add")
                await pilot.pause()
                said = [n.message for n in app._notifications]
            finally:
                release.set()
            await settle(pilot)
        assert any("account list is still loading" in message for message in said)
        assert not any(call[0] == "add_token" for call in fake.calls)

    async def test_remove_acts_on_the_row_the_user_picked(self, temp_home):
        """The list is drawn once and the snapshot is polled under it: the slot
        holds another account by the pick, and a third by the answer."""
        switcher = _managing(_TWO_ORGS)
        fake = RealRosterSwitcher(switcher, temp_home)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            app.snapshot = fake.accounts_snapshot()
            await menu_select(pilot, "remove:2")
            dialog = app.screen.query_one(".modal-body").render().plain
            ClaudeAccountSwitcher().add_account_from_token(
                "tok-c", "c@x.com", slot=2, assume_yes=True
            )
            app.snapshot = fake.accounts_snapshot()
            await pilot.press("y")
            await settle(pilot)
            from claude_swap.tui.modals import OutputModal

            assert isinstance(app.screen, OutputModal)
            screen = app.screen.query_one(".modal-output Static").render().plain
        assert "Remove account 2 (me@x.com [org-two])?" in dialog
        assert "Slot 2 now holds c@x.com [personal]; it held me@x.com [org-two]" in (
            " ".join(screen.split())
        )
        assert sorted(row["email"] for row in fake.rows().values()) == [
            "c@x.com", "me@x.com",
        ]

    async def test_remove_line_keeps_its_row_when_the_menu_is_built_twice(
        self, tmp_path
    ):
        fake = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "remove-menu")
            fake._accounts[1] = make_account(2, email="later@example.com")
            app.snapshot = fake.accounts_snapshot()
            await app.screen._dispatch("remove-menu")  # a second Enter, before a redraw
            await pilot.pause()
            await menu_select(pilot, "back")
            from textual.widgets import ListView, Static

            line = app.screen.query_one("#menu", ListView).children[1]
            label = line.query_one(Static).render().plain
            await menu_select(pilot, "remove:2")
            dialog = app.screen.query_one(".modal-body").render().plain
        assert "user2@example.com" in label
        assert "user2@example.com" in dialog

    async def test_add_token_occupied_slot_asks_first(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "add-menu")
            await menu_select(pilot, "add-token")
            from textual.widgets import Input

            app.screen.query_one("#token", Input).value = "sk-ant-oat01-test"
            app.screen.query_one("#slot", Input).value = "2"
            await pilot.click("#add")
            await pilot.pause()
            from claude_swap.tui.modals import ConfirmModal

            assert isinstance(app.screen, ConfirmModal)  # overwrite confirm
            await pilot.press("n")
            await settle(pilot)
            assert not any(call[0] == "add_token" for call in fake.calls)

    async def test_empty_state_hint_in_panel(self, tmp_path):
        fake = FakeSwitcher([], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            assert "No managed accounts yet" in panel

    async def test_palette_is_disabled(self, tmp_path):
        from claude_swap.tui.app import CswapApp

        assert CswapApp.ENABLE_COMMAND_PALETTE is False


@pytest.mark.asyncio
class TestWatchScreen:
    def _fake(self, tmp_path):
        return FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )

    async def test_w_opens_monitor_without_cursor(self, tmp_path):
        app = make_app(self._fake(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            from textual.widgets import ListView

            from claude_swap.tui.dashboard import WatchScreen
            from claude_swap.tui.widgets import AccountItem

            assert isinstance(app.screen, WatchScreen)
            listview = app.screen.query_one("#accounts", ListView)
            assert len(list(listview.query(AccountItem))) == 2  # full cards
            assert listview.index is None  # monitor mode: no cursor
            await pilot.press("enter")  # inert while just watching
            await settle(pilot)
            assert not any(call[0] == "switch_to" for call in fake_calls(app))

    async def test_s_arms_selection_switch_stays_watching(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            from textual.widgets import ListView

            from claude_swap.tui.dashboard import WatchScreen

            listview = app.screen.query_one("#accounts", ListView)
            assert listview.index == 0  # cursor armed, on the active account
            await pilot.press("down", "enter")
            await settle(pilot)
            assert ("switch_to", "2") in fake.calls
            assert isinstance(app.screen, WatchScreen)  # stayed watching
            assert app.screen.query_one("#accounts", ListView).index is None
            assert app.snapshot.active_number == "2"

    async def test_escape_disarms_then_leaves(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            await pilot.press("s")
            await pilot.pause()
            await pilot.press("escape")  # disarm selection only
            await pilot.pause()
            from textual.widgets import ListView

            from claude_swap.tui.dashboard import DashboardScreen, WatchScreen

            assert isinstance(app.screen, WatchScreen)
            assert app.screen.query_one("#accounts", ListView).index is None
            await pilot.press("escape")  # now leave
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert not any(call[0] == "switch_to" for call in fake.calls)

    async def test_menu_watch_entry_opens_it(self, tmp_path):
        app = make_app(self._fake(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await menu_select(pilot, "watch")
            from claude_swap.tui.dashboard import WatchScreen

            assert isinstance(app.screen, WatchScreen)

    async def test_app_start_watch_stacks_over_dashboard(self, tmp_path):
        from claude_swap.tui.app import CswapApp

        app = CswapApp(self._fake(tmp_path), start="watch")
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            from claude_swap.tui.dashboard import DashboardScreen, WatchScreen

            assert isinstance(app.screen, WatchScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)

    async def test_blocked_normal_allows_store_only_repaint_without_stale_overpaint(
        self, tmp_path
    ):
        normal = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        store = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        fake = BlockingSnapshotSwitcher(normal, store, tmp_path)
        app = make_app(fake)

        async with app.run_test(size=(100, 40)) as pilot:
            await wait_event(fake.normal_started)
            app._tick()
            await wait_event(fake.store_done)
            await pilot.pause()
            assert app.snapshot.accounts[0].usage.last_good["five_hour"]["pct"] == 80.0

            fake.normal_release.set()
            await wait_event(fake.normal_done)
            await pilot.pause()
            assert app.snapshot.accounts[0].usage.last_good["five_hour"]["pct"] == 80.0
            assert fake.fetch_sets == [None, set()]

    async def test_late_normal_can_advance_usage_after_store_repaint(self, tmp_path):
        normal = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        store = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        fake = BlockingSnapshotSwitcher(normal, store, tmp_path)
        app = make_app(fake)

        async with app.run_test(size=(100, 40)) as pilot:
            await wait_event(fake.normal_started)
            app._tick()
            await wait_event(fake.store_done)
            await pilot.pause()
            assert app.snapshot.accounts[0].usage.last_good["five_hour"]["pct"] == 10.0

            fake.normal_release.set()
            await wait_event(fake.normal_done)
            await pilot.pause()
            assert app.snapshot.accounts[0].usage.last_good["five_hour"]["pct"] == 80.0

    async def test_repeated_ticks_keep_store_lane_single_flight(self, tmp_path):
        normal = make_account(1, active=True, entry=make_usage_at(100.0, pct=10.0))
        store = make_account(1, active=True, entry=make_usage_at(200.0, pct=80.0))
        fake = BlockingSnapshotSwitcher(normal, store, tmp_path)
        fake.block_store = True
        app = make_app(fake)

        async with app.run_test(size=(100, 40)):
            await wait_event(fake.normal_started)
            app._tick()
            await wait_event(fake.store_started)
            app._tick()
            app._tick()
            assert fake.fetch_sets == [None, set()]
            fake.store_release.set()
            fake.normal_release.set()
            await wait_event(fake.store_done)
            await wait_event(fake.normal_done)

    async def test_store_only_mode_launches_only_store_lane(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            fake.fetch_sets.clear()
            app.set_store_only(True)
            await settle(pilot)
            assert fake.fetch_sets == [set()]

    async def test_auto_mode_refreshes_plans_outside_the_snapshot(self, tmp_path):
        fake = self._fake(tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            assert fake.plan_refreshes == 0
            app.set_store_only(True)
            await settle(pilot)
            assert fake.plan_refreshes >= 1

    async def test_watch_title_shows_snapshot_age_and_long_refresh(self, tmp_path):
        app = make_app(self._fake(tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            await pilot.press("w")
            await pilot.pause()
            from textual.widgets import Static

            title = app.screen.query_one("#list-title", Static)
            # Fresh snapshots stay quiet; the age note is a staleness alarm.
            assert "snapshot" not in title.render().plain
            app.snapshot = dataclasses.replace(
                app.snapshot, taken_at=time.time() - app.SNAPSHOT_AGE_NOTE_S - 1.0
            )
            app._update_refresh_status()
            await pilot.pause()
            assert "snapshot 1m ago" in title.render().plain
            app._normal_refreshing = True
            app._normal_started_at = time.time() - app.POLL_INTERVAL_S - 1.0
            app._update_refresh_status()
            await pilot.pause()
            assert "refreshing" in title.render().plain


def fake_calls(app) -> list[tuple]:
    return app.switcher.calls



class _FakeEngine:
    """Stands in for AutoSwitchEngine: records construction, blocks until stop."""

    instances: list["_FakeEngine"] = []

    def __init__(self, switcher, settings, on_event, *, dry_run=False, **kwargs):
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self.demoted_from_live = False
        self.stopped = False
        self.applied_thresholds: list[float] = []
        self.wakes = 0
        self._stop = threading.Event()
        _FakeEngine.instances.append(self)

    def run_loop(self) -> int:
        self.on_event(NoSwitchEvent(reason="cooldown"))
        self._stop.wait(30)
        return 0

    def stop(self) -> None:
        self.stopped = True
        self._stop.set()

    def apply_threshold(self, threshold: float) -> None:
        self.settings = dataclasses.replace(self.settings, threshold=threshold)
        self.applied_thresholds.append(threshold)

    def wake(self) -> None:
        self.wakes += 1


@pytest.fixture
def fake_engine(monkeypatch):
    _FakeEngine.instances = []
    monkeypatch.setattr(
        "claude_swap.tui.autoview.AutoSwitchEngine", _FakeEngine
    )
    return _FakeEngine


@pytest.mark.asyncio
class TestAutoScreen:
    async def _open(self, pilot):
        await settle(pilot)
        await pilot.press("g")
        await pilot.pause()

    async def test_opens_in_dry_run_and_store_only(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            from claude_swap.tui.autoview import AutoScreen

            assert isinstance(app.screen, AutoScreen)
            assert len(fake_engine.instances) == 1
            assert fake_engine.instances[0].dry_run is True
            assert app._store_only is True
            await settle(pilot)
            # engine event reached the log via call_from_thread
            from textual.widgets import RichLog

            assert len(app.screen.query_one("#event-log", RichLog).lines) > 0

    async def test_the_auto_flag_opens_the_view_and_starts_live(
        self, tmp_path, fake_engine
    ):
        """Both halves in one: `--auto` must SHOW the auto view (not merely
        construct it and never push it) and the engine it starts must be LIVE."""
        from textual.widgets import Static

        from claude_swap.tui.app import CswapApp
        from claude_swap.tui.autoview import AutoScreen

        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = CswapApp(fake, start="auto")
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause(0)  # `pause()` waits for cpu idle, about 0.1 s
            assert isinstance(app.screen, AutoScreen)
            assert fake_engine.instances, "no engine was constructed"
            assert fake_engine.instances[-1].dry_run is False, (
                "--auto did not start a LIVE engine"
            )
            badge = app.screen.query_one("#mode-badge", Static)
            assert badge.render().plain.strip() == "LIVE"

    async def test_summary_shows_snapshot_age(self, tmp_path, fake_engine):
        """An old snapshot, or a refresh running long, leads the summary line:
        the auto screen only reads the store, so a hung read must show."""
        from textual.widgets import Static

        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)  # on_mount starts a store worker
            summary = app.screen.query_one("#auto-summary", Static)
            assert "snapshot" not in summary.render().plain
            app.snapshot = dataclasses.replace(
                app.snapshot, taken_at=time.time() - app.SNAPSHOT_AGE_NOTE_S - 1.0
            )
            app._update_refresh_status()
            await pilot.pause()
            # leading: the title row is one line and clips the end of the text
            assert summary.render().plain.startswith("snapshot 1m ago · auto-switch")
            app._normal_refreshing = True
            app._normal_started_at = time.time() - app.POLL_INTERVAL_S - 1.0
            app._update_refresh_status()
            await pilot.pause()
            assert "refreshing" in summary.render().plain

    async def test_go_live_requires_confirmation(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("l")
            await pilot.pause()
            from claude_swap.tui.modals import ConfirmModal

            assert isinstance(app.screen, ConfirmModal)
            await pilot.press("y")
            await settle(pilot)
            assert len(fake_engine.instances) == 2
            assert fake_engine.instances[0].stopped is True
            assert fake_engine.instances[1].dry_run is False

    async def test_back_stops_engine_and_restores_fetching(
        self, tmp_path, fake_engine
    ):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("escape")
            await settle(pilot)
            from claude_swap.tui.dashboard import DashboardScreen

            assert isinstance(app.screen, DashboardScreen)
            assert fake_engine.instances[0].stopped is True
            assert app._store_only is False

    async def test_threshold_adjust_is_session_only(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            screen = app.screen
            assert app.threshold_pct == 90.0  # mount syncs to the file value
            await pilot.press("right")  # inert outside adjust mode
            await pilot.pause()
            assert screen._settings.threshold == 90.0
            await pilot.press("t", "right", "right", "right")
            await pilot.pause()
            assert screen._settings.threshold == 93.0
            assert app.threshold_pct == 93.0
            engine = fake_engine.instances[0]
            assert engine.applied_thresholds == [91.0, 92.0, 93.0]
            from textual.widgets import Static

            summary = screen.query_one("#auto-summary", Static)
            assert "threshold 93% (session)" in summary.render().plain
            await pilot.press("enter")
            await pilot.pause()
            assert engine.wakes == 1  # one forced tick on leaving the mode
            # the override lives in memory only — nothing was persisted
            assert not (tmp_path / "settings.json").exists()
            # a dry↔live restart rebuilds the engine from the adjusted copy
            await pilot.press("l")
            await pilot.pause()
            await pilot.press("y")
            await settle(pilot)
            assert fake_engine.instances[1].settings.threshold == 93.0
            await pilot.press("escape")
            await settle(pilot)
            # leaving the screen reverts the tick and unpins poll planning
            assert app.threshold_pct == 90.0
            assert fake._poll_inputs_override is None

    async def test_threshold_adjust_escape_exits_mode_not_screen(
        self, tmp_path, fake_engine
    ):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            from claude_swap.tui.autoview import AutoScreen

            await pilot.press("t")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, AutoScreen)
            # no net change → no forced tick
            assert fake_engine.instances[0].wakes == 0
            await pilot.press("escape")
            await settle(pilot)
            from claude_swap.tui.dashboard import DashboardScreen

            assert isinstance(app.screen, DashboardScreen)

    async def test_threshold_clamps_and_keeps_meaningful_decimals(
        self, tmp_path, fake_engine
    ):
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"threshold": 99.0},
        }))
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            screen = app.screen
            await pilot.press("t", "right", "right")
            await pilot.pause()
            assert screen._settings.threshold == 99.9  # spec's upper bound
            from textual.widgets import Static

            summary = screen.query_one("#auto-summary", Static)
            # never a lying "100%"
            assert "threshold 99.9% (session)" in summary.render().plain
            screen.action_threshold_step(-60.0)
            await pilot.pause()
            assert screen._settings.threshold == 40.0  # spec's lower bound

    async def test_candidates_ranked_by_headroom(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(80.0, 10.0)),
                make_account(3, entry=make_entry(15.0, 5.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user3@example.com") < plain.index(
                "user2@example.com"
            )

    async def test_candidates_rank_by_policy_headroom_under_a_weekly_line(
        self, tmp_path, fake_engine
    ):
        """The 'Next best' list is the engine's own ordering: under a weekly
        line a 7d 93% account outranks a 5h 95% one (18.5 vs 5 policy points;
        raw pct would put it last), each row names the window that binds and
        the line it is judged against, and the summary shows the line."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold": 85, "weeklyThreshold": 97},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(5.0, 93.0)),
                make_account(3, entry=make_entry(95.0, 47.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user2@example.com") < plain.index(
                "user3@example.com"
            )
            assert "7d  93% used (line 97%)" in plain
            assert "5h  95% used (line 85%)" in plain
            summary = app.screen.query_one("#auto-summary", Static).render().plain
            assert "threshold 85%" in summary and "weekly 97%" in summary
            assert app.weekly_threshold_pct == 97.0

    async def test_candidates_follow_a_session_threshold_adjust(
        self, tmp_path, fake_engine
    ):
        """The list ranks by the lines in force: a session adjust must re-rank
        it and move the 5h rows' line label at once, not at the next snapshot.
        At 85/97 the 7d 93% row (18.5 policy points) outranks the 5h 83% row
        (17); at 88/97 it falls to 15.6 and the order flips."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold": 85, "weeklyThreshold": 97},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(83.0, 10.0)),
                make_account(3, entry=make_entry(5.0, 93.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user3@example.com") < plain.index("user2@example.com")
            assert "5h  83% used (line 85%)" in plain
            await pilot.press("t", "right", "right", "right")
            await pilot.pause()
            assert app.screen._settings.threshold == 88.0
            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user2@example.com") < plain.index("user3@example.com")
            assert "5h  83% used (line 88%)" in plain
            assert "7d  93% used (line 97%)" in plain

    async def test_candidates_show_no_line_without_a_weekly_one(
        self, tmp_path, fake_engine
    ):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(2, entry=make_entry(42.0, 10.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert "5h  42% used" in plain
            assert "(line" not in plain
            summary = app.screen.query_one("#auto-summary", Static).render().plain
            assert "weekly" not in summary
            assert app.weekly_threshold_pct is None

    async def test_candidates_ranking_honors_configured_model(
        self, tmp_path, fake_engine
    ):
        """The 'Next best' ranking must use the same window set as the
        engine: with autoswitch.model set, a Fable-bound account ranks by
        its Fable pct, not its roomy 5h."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"model": "Fable"},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(
                    2, entry=make_entry(10.0, 5.0, scoped=[("Fable", 95.0)])
                ),
                make_account(
                    3, entry=make_entry(50.0, 5.0, scoped=[("Fable", 20.0)])
                ),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            # On 5h alone #2 (10% used) would rank first; Fable 95% binds it
            # below #3 (50% binding).
            assert plain.index("user3@example.com") < plain.index(
                "user2@example.com"
            )

    async def test_a_promoted_engine_updates_the_badge(
        self, tmp_path, contended_fake_engine
    ):
        """Another engine holds the lock, then exits: the screen says dry-run
        for the refused LIVE request, and LIVE once the engine promotes."""
        from textual.widgets import RichLog, Static

        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("l")
            await pilot.pause()
            await pilot.press("y")
            await settle(pilot)
            engine = contended_fake_engine.instances[-1]
            badge = app.screen.query_one("#mode-badge", Static)
            log = app.screen.query_one("#event-log", RichLog)
            assert badge.has_class("dry")
            assert "LIVE (will" not in "".join(line.text for line in log.lines)

            engine.promote.set()
            await wait_event(engine.promoted)

            assert badge.has_class("live")

    async def test_a_dead_engine_does_not_keep_the_live_badge(
        self, tmp_path, monkeypatch
    ):
        """The real engine, ending on an error rather than by `stop()`: the
        badge redraws on the event the exit emits."""
        from textual.widgets import Static

        from claude_swap.autoswitch import AutoSwitchEngine, TickOutcome

        die = threading.Event()

        def broken_wait(timeout=None):
            raise RuntimeError("boom")

        def tick(engine):
            die.wait(5)
            engine._wake.wait = broken_wait
            return TickOutcome.NO_ACTION

        monkeypatch.setattr(AutoSwitchEngine, "tick", tick)
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("l")
            await pilot.pause()
            await pilot.press("y")
            await settle(pilot)
            engine = app.screen._engine
            badge = app.screen.query_one("#mode-badge", Static)
            assert badge.has_class("live")

            die.set()
            for _ in range(200):
                if badge.has_class("dry"):
                    break
                await asyncio.sleep(0.01)

            assert engine.dry_run is True
            assert badge.has_class("dry")

    async def test_the_key_asks_again_after_a_demoted_engine_dies(
        self, tmp_path, monkeypatch
    ):
        """A crashed engine waits for no lock, so there is no request to
        withdraw."""
        from textual.widgets import RichLog

        from claude_swap.autoswitch import (
            LIVE_LOCK_FILENAME,
            AutoSwitchEngine,
            TickOutcome,
        )
        from claude_swap.locking import FileLock
        from claude_swap.tui.modals import ConfirmModal

        die = threading.Event()

        def broken_wait(timeout=None):
            raise RuntimeError("boom")

        def tick(engine):
            die.wait(5)
            engine._wake.wait = broken_wait
            return TickOutcome.NO_ACTION

        monkeypatch.setattr(AutoSwitchEngine, "tick", tick)
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        holder = FileLock(fake.backup_dir / LIVE_LOCK_FILENAME, timeout=0)
        assert holder.acquire()
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("l")
            await pilot.pause()
            await pilot.press("y")
            await settle(pilot)
            engine = app.screen._engine
            assert engine.demoted_from_live

            log = app.screen.query_one("#event-log", RichLog)
            die.set()
            for _ in range(200):
                if "engine stopped" in "".join(line.text for line in log.lines):
                    break
                await asyncio.sleep(0.01)
            assert "engine stopped" in "".join(line.text for line in log.lines)

            await pilot.press("l")
            await pilot.pause()

            assert isinstance(app.screen, ConfirmModal)
        holder.release()

    async def test_the_key_withdraws_a_waiting_live_request(
        self, tmp_path, monkeypatch
    ):
        """The real engine, demoted by a held lock, shows standby: the key
        returns it to a plain dry run, which does not take over when the lock
        comes free."""
        from textual.widgets import RichLog, Static

        from claude_swap.autoswitch import (
            LIVE_LOCK_FILENAME,
            AutoSwitchEngine,
            TickOutcome,
        )
        from claude_swap.locking import FileLock
        from claude_swap.tui.modals import ConfirmModal

        monkeypatch.setattr(
            AutoSwitchEngine, "tick", lambda engine: TickOutcome.NO_ACTION
        )
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        holder = FileLock(fake.backup_dir / LIVE_LOCK_FILENAME, timeout=0)
        assert holder.acquire()
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await pilot.press("l")
            await pilot.pause()
            await pilot.press("y")
            await settle(pilot)
            assert app.screen._engine.demoted_from_live
            badge = app.screen.query_one("#mode-badge", Static)
            log = app.screen.query_one("#event-log", RichLog)
            assert str(badge.render()) == " STANDBY "
            assert "engine started: STANDBY" in "".join(l.text for l in log.lines)

            await pilot.press("l")
            await pilot.pause()

            assert not isinstance(app.screen, ConfirmModal)
            engine = app.screen._engine
            holder.release()
            engine._retry_live_promotion()
            assert engine.dry_run and not engine.demoted_from_live
            assert str(badge.render()) == " DRY-RUN "

    async def test_the_key_withdraws_a_request_being_promoted(
        self, tmp_path, monkeypatch, fake_engine
    ):
        """A promotion landing while the key reads the flags: still a
        withdrawal, with no question asked."""
        from claude_swap.tui.modals import ConfirmModal

        class Promoting(fake_engine):
            armed = False

            @property
            def dry_run(self):
                value = self._dry_run
                if self.armed:
                    self._dry_run = self.demoted_from_live = False
                return value

            @dry_run.setter
            def dry_run(self, value):
                self._dry_run = value

        monkeypatch.setattr(
            "claude_swap.tui.autoview.AutoSwitchEngine", Promoting
        )
        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            screen = app.screen
            engine = screen._engine
            engine.demoted_from_live = True
            toggle = screen.action_toggle_live

            def toggle_armed():
                # Armed at the key press, so no earlier redraw uses it up.
                engine.armed = True
                toggle()

            monkeypatch.setattr(screen, "action_toggle_live", toggle_armed)

            await pilot.press("l")
            await pilot.pause()

            assert engine.armed
            assert not isinstance(app.screen, ConfirmModal)
            assert engine.stopped and app.screen._engine.dry_run

    async def test_candidates_show_the_spend_of_a_budget_only_account(
        self, tmp_path, fake_engine
    ):
        fake = FakeSwitcher(
            [
                make_account(1, active=True),
                make_account(2, entry=make_entry(None, None, spend=_spend(95.0))),
                make_account(3, entry=make_entry(42.0, 10.0, spend=_spend(60.0))),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            rows = plain.splitlines()[1:]
            # Ranked last, as an account without a binding window is.
            assert rows[0].endswith("user3@example.com  5h  42% used")
            assert rows[1].endswith("user2@example.com  $$ 95%")


class _ContendedFakeEngine:
    """An engine that always starts demoted, as one does while another holds
    the LIVE lock; setting ``promote`` makes it take over from its worker."""

    instances: list["_ContendedFakeEngine"] = []

    def __init__(self, switcher, settings, on_event, *, dry_run=False, **kwargs):
        self.settings = settings
        self.on_event = on_event
        self.dry_run = True
        self.demoted_from_live = not dry_run
        self.promote = threading.Event()
        # set once the UI has handled the promotion's event
        self.promoted = threading.Event()
        self._stop = threading.Event()
        _ContendedFakeEngine.instances.append(self)

    def run_loop(self) -> int:
        while not self._stop.is_set():
            if self.promote.wait(0.05):
                self.promote.clear()
                self.dry_run = self.demoted_from_live = False
                self.on_event(ConfigWarningEvent(message="now LIVE"))
                self.promoted.set()
        return 0

    def stop(self) -> None:
        self._stop.set()


@pytest.fixture
def contended_fake_engine(monkeypatch):
    _ContendedFakeEngine.instances = []
    monkeypatch.setattr(
        "claude_swap.tui.autoview.AutoSwitchEngine", _ContendedFakeEngine
    )
    return _ContendedFakeEngine


class TestEventText:
    def test_switch_event_styling_and_content(self):
        event = SwitchEvent(
            trigger="proactive",
            from_ref={"number": 1, "email": "a@x.com"},
            to_ref={"number": 2, "email": "b@x.com"},
        )
        from claude_swap.tui.autoview import event_text

        assert event.human() in event_text(event).plain

    def test_event_text_uses_light_accent_for_switch(self):
        from claude_swap.tui.autoview import event_text
        from claude_swap.tui.theme import ACCENT_LIGHT, CSWAP_LIGHT, Palette

        event = SwitchEvent(
            trigger="proactive",
            from_ref={"number": 1, "email": "a@x.com"},
            to_ref={"number": 2, "email": "b@x.com"},
        )
        text = event_text(event, palette=Palette.from_theme(CSWAP_LIGHT))
        assert any(ACCENT_LIGHT in str(s.style) for s in text.spans)


# ---------------------------------------------------------------------------
# accounts_snapshot on the real switcher
# ---------------------------------------------------------------------------


class TestAccountsSnapshot:
    def test_one_pass_snapshot(self, temp_home, mock_claude_config):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        data = switcher._get_sequence_data()
        data["sequence"] = [1, 2]
        data["accounts"] = {
            "1": {"email": "test@example.com", "uuid": "test-uuid-1234"},
            "2": {"email": "other@example.com", "uuid": "uuid-2"},
        }
        switcher._write_json(switcher.sequence_file, data)

        snap = switcher.accounts_snapshot(fetch=set())  # store-only: no network
        assert snap.active_number == "1"
        assert [acc.number for acc in snap.accounts] == ["1", "2"]
        active = snap.accounts[0]
        assert active.is_active and active.email == "test@example.com"
        assert all(acc.kind == "oauth" for acc in snap.accounts)
        # No stored credential backups: nothing is switchable, and usage is
        # sentinel'd rather than fetched.
        assert all(not acc.switchable for acc in snap.accounts)
        assert all(acc.usage.sentinel is not None for acc in snap.accounts)
        assert isinstance(snap.taken_at, float)


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class TestBareInvocation:
    def test_bare_tty_launches_tui(self, monkeypatch, temp_home):
        import claude_swap.cli as cli
        import claude_swap.tui as tui

        launched = {}

        def fake_run(switcher, start="dashboard", mouse=True):
            launched["switcher"] = switcher
            launched["start"] = start
            launched["mouse"] = mouse
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert "switcher" in launched
        assert launched["start"] == "dashboard"
        assert launched["mouse"] is True

    def test_bare_non_tty_keeps_usage_error(self, monkeypatch, temp_home):
        import claude_swap.cli as cli

        monkeypatch.setattr(sys, "argv", ["cswap"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2  # argparse usage error

    def test_cswap_watch_opens_tui_on_watch_page(self, monkeypatch, temp_home):
        import claude_swap.cli as cli
        import claude_swap.tui as tui

        launched = {}

        def fake_run(switcher, start="dashboard", mouse=True):
            launched["start"] = start
            launched["mouse"] = mouse
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap", "watch"])
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert launched["start"] == "watch"
        assert launched["mouse"] is True


class TestNoMouse:
    @pytest.mark.parametrize("command", ["tui", "watch"])
    def test_flag_starts_the_dashboard_without_mouse(
        self, command, monkeypatch, temp_home
    ):
        import claude_swap.cli as cli
        from claude_swap.tui.app import CswapApp

        ran = []
        monkeypatch.setattr(CswapApp, "run", lambda self, **kwargs: ran.append(kwargs))
        for argv in (["cswap", command], ["cswap", command, "--no-mouse"]):
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
            assert excinfo.value.code == 0
        assert ran == [{"mouse": True}, {"mouse": False}]

    def test_flag_is_rejected_for_other_commands(self, monkeypatch, temp_home, capsys):
        import claude_swap.cli as cli

        monkeypatch.setattr(sys, "argv", ["cswap", "list", "--no-mouse"])
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2
        assert "--no-mouse can only be used with 'tui' or 'watch'" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Theme wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestThemeWiring:
    async def test_mount_selects_light_theme_from_settings(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "light"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-light"

    async def test_auto_setting_uses_detected_light(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "auto"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        from claude_swap.tui.app import CswapApp
        app = CswapApp(fake, detected="light")
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-light"

    async def test_auto_setting_no_detection_falls_back_to_dark(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "auto"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        from claude_swap.tui.app import CswapApp
        app = CswapApp(fake, detected=None)
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-dark"

    async def test_toggle_cycles_dark_light_auto(self, tmp_path):
        (tmp_path / "settings.json").write_text(json.dumps({"ui": {"theme": "dark"}}))
        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        from claude_swap.tui.app import CswapApp
        app = CswapApp(fake, detected="light")
        async with app.run_test() as pilot:
            await settle(pilot)
            assert app.theme == "cswap-dark"          # setting dark
            app.action_toggle_theme(); await pilot.pause()
            assert app.theme == "cswap-light"          # → light
            app.action_toggle_theme(); await pilot.pause()
            assert app.theme == "cswap-light"          # → auto, detected=light
            assert json.loads((tmp_path / "settings.json").read_text())["ui"]["theme"] == "auto"
            app.action_toggle_theme(); await pilot.pause()
            assert app.theme == "cswap-dark"           # → back to dark

    async def test_theme_menu_marks_current_and_applies(self, tmp_path):
        from textual.widgets import ListView, Static

        from claude_swap.tui.widgets import MenuItem

        fake = FakeSwitcher([make_account("1", active=True)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            assert app._theme_name == "auto"  # default
            await menu_select(pilot, "theme-menu")
            menu = app.screen.query_one("#menu", ListView)
            labels = [it.query_one(Static).render().plain for it in menu.query(MenuItem)]
            assert any("dark" in lbl for lbl in labels)
            assert any("light" in lbl for lbl in labels)
            current = next(lbl for lbl in labels if "auto" in lbl)
            assert "●" in current  # the current theme is marked
            await menu_select(pilot, "theme:light")
            assert app._theme_name == "light"
            assert app.theme == "cswap-light"


class TestWeeklyTick:
    def test_the_weekly_rows_tick_at_the_weekly_line(self):
        from claude_swap.tui.widgets import account_card_text
        from claude_swap.usage_bars import BAR_TICK

        acc = make_account(
            1, active=True, entry=make_entry(50.0, 50.0, scoped=[("Fable", 50.0)])
        )

        def ticks(**lines):
            plain = account_card_text(acc, 100, **lines).plain
            rows = {
                ln.split()[0]: ln
                for ln in plain.splitlines()
                if ln.strip().startswith(("5h", "7d", "Fable"))
            }
            return {label: ln.index(BAR_TICK) for label, ln in rows.items()}

        with_weekly = ticks(threshold=85.0, weekly_threshold=97.0)
        assert with_weekly["7d"] > with_weekly["5h"]
        assert with_weekly["Fable"] == with_weekly["7d"]
        without = ticks(threshold=85.0)
        assert without["5h"] == without["7d"] == without["Fable"] == with_weekly["5h"]


@pytest.mark.asyncio
@pytest.mark.parametrize("live", ["1", "3"])  # the card form, the mini form
async def test_only_the_pinned_organization_is_marked(temp_home, monkeypatch, live):
    from claude_swap.tui.widgets import AccountsPanel
    from tests.test_pin import package

    rows = {"1": ("same@example.com", "org-a"),
            "2": ("same@example.com", "org-b"),
            "3": ("other@example.com", "")}
    accounts = {
        num: {"email": email, "organizationUuid": org, "organizationName": org}
        for num, (email, org) in rows.items()
    }
    package(monkeypatch, remembered_pin_identity=lambda certdir: {
        "emailAddress": "same@example.com", "organizationUuid": "org-a",
    })
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    (switcher.backup_dir / "pin-proxy").mkdir()
    (switcher.backup_dir / "pin-proxy" / "pin-identity.json").write_text("{}")
    switcher._write_json(switcher.sequence_file, {
        "activeAccountNumber": int(live), "sequence": [1, 2, 3],
        "accounts": accounts,
    })
    switcher._write_json(switcher._get_claude_config_path(), {"oauthAccount": {
        "emailAddress": rows[live][0], "organizationUuid": rows[live][1],
    }})
    monkeypatch.setattr(
        switcher, "_collect_usage_entries",
        lambda info, **_: {str(row[0]): make_entry() for row in info},
    )
    monkeypatch.setattr(switcher, "_plans_for_pass", lambda *_: {})

    app = make_app(switcher)
    async with app.run_test(size=(100, 32)) as pilot:
        await settle(pilot)
        panel = app.screen.query_one(AccountsPanel).render().plain

    marked = [line for line in panel.splitlines() if "○ cloud" in line]
    assert len(marked) == 1 and "[org-a]" in marked[0], panel


# -- the short and full forms of the one-line account rows (``ui.rows``) -------


def _window(pct: float, minutes: int) -> dict:  # 30s to spare when drawn
    return {"pct": pct, "resets_at": _iso_in(minutes * 60 + 30)}


def _entry(**last_good) -> UsageEntry:
    return UsageEntry(last_good=last_good, fetched_at=time.time() - 5, age_s=5.0)


def _row_accounts(scoped: bool = True) -> list[AccountSnapshot]:
    """Nine made-up accounts, the first active; ``scoped``: per-model windows."""
    def used(pct5, left5, pct7, left7, fable) -> UsageEntry:  # percent, minutes
        models = [{"name": "Fable", **_window(fable, left7)}] if scoped else []
        return _entry(five_hour=_window(pct5, left5), seven_day=_window(pct7, left7), scoped=models)

    rows = {
        "kim@example.com.au": used(12, 200, 41, 3180, 8),
        "dev@example.com": used(4, 250, 20, 7320, 0),
        "firstname.lastname@mail.example.com": used(33, 105, 96, 2520, 2),
        "operations@example.com": used(0, 295, 88, 4380, 100),
        "research.group@example.org": used(61, 40, 9, 9000, 13),
        "billing@example.com": used(100, 124, 57, 50, 21),
        "spending-only@example.com": _entry(spend={"used": 19, "limit": 20, "pct": 95}),
        "api-key-account@example.com": UsageEntry(sentinel=USAGE_API_KEY),
        "long.name.of.a.team@example.net": UsageEntry(),
    }
    accounts = [make_account(n, active=n == 1, email=email, entry=usage)
                for n, (email, usage) in enumerate(rows.items(), 1)]
    accounts[4] = dataclasses.replace(accounts[4], login_expires_at=time.time() + (132 * 60 + 10) * 60)  # 5d 12h
    return accounts


def _mark_accounts() -> list[AccountSnapshot]:
    """Accounts that between them carry every mark and note of a full row."""
    def used(five, seven, **scoped) -> UsageEntry:
        models = [{"name": name, **_window(pct, 3180)} for name, pct in scoped.items()]
        return _entry(five_hour=_window(five, 200), seven_day=_window(seven, 3180), scoped=models)

    ended = _window(100, -60)
    rows = [
        ("kim@example.com", used(1, 1)),
        ("dev@example.com", used(12, 41, Sonnet=8, Fable=7)),
        ("dev@example.com", _entry(**used(4, 20, Fable=100).last_good, rejected=_window(100, 200))),
        ("billing@example.com", UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)),
        ("research@example.org", dataclasses.replace(used(33, 50), last_error=NO_PLAN_ERROR)),
        ("token@example.com", _entry(rejected=_window(100, 200))),
        ("idle@example.com", _entry(five_hour=ended, seven_day=_window(9, 3180),
                                    scoped=[{"name": "Sonnet", **ended}, {"name": "Fable", **ended}])),
        ("token@example.org", _entry(five_hour=_window(3, 200), seven_day=_window(40, 3180),
                                     scoped=[{"name": "Fable", **ended}], rejected=_window(100, 200))),
        ("token@example.net", _entry(seven_day=_window(100, 3180), rejected=_window(100, 200))),
    ]
    accounts = [make_account(n, active=n == 1, email=email, entry=usage)
                for n, (email, usage) in enumerate(rows, 1)]
    accounts[1] = dataclasses.replace(
        accounts[1], alias="work", org_name="Acme", policy=AccountPolicy(threshold=75.0),
        subscription_plan={"plan": {"organizationType": "claude_team"}, "fetchedAt": time.time()},
    )
    accounts[2] = dataclasses.replace(accounts[2], cloud_pinned=True, disabled=True)
    accounts[7] = dataclasses.replace(accounts[7], policy=AccountPolicy(threshold=75.0))  # a mark beside "refused"
    return accounts


def _rows_app(tmp_path, rows: str = "short", scoped: bool = True, accounts=None, **autoswitch):
    (tmp_path / "settings.json").write_text(json.dumps({"ui": {"rows": rows}, "autoswitch": autoswitch}))
    return make_app(FakeSwitcher(accounts or _row_accounts(scoped), tmp_path))


def _listed(app) -> tuple[list[str], int, int]:
    """The shown screen's list: ``(rows, its box's screen lines, its width)``."""
    if box := app.screen.query("#candidates"):
        rows = box.first().render().plain.split("\n")[1:]
    else:
        box = app.screen.query("#accounts-panel")
        rows = box.first().render().plain.split("\n\n", 1)[1].split("\n")
    return rows, box.first().size.height, box.first().size.width


async def _both_lists(app, width: int) -> list[tuple[list[str], int, int]]:
    async with app.run_test(size=(width, 60)) as pilot:
        await settle(pilot)
        dashboard = _listed(app)
        await pilot.press("g")
        await settle(pilot)
        return [dashboard, _listed(app)]


@pytest.mark.asyncio
class TestRowForms:
    @pytest.mark.parametrize("width", [80, 120])
    async def test_the_short_rows_are_the_default(self, tmp_path, fake_engine, width):
        dashboard, next_best = await _both_lists(make_app(FakeSwitcher(_row_accounts(), tmp_path)), width)
        assert dashboard[0] == [
            " 2  dev@example.com   5h 4% · 7d 20%",
            " 3  firstname.lastname@mail.example.com   5h 33% · 7d 96% (ahead)",
            " 4  operations@example.com   5h 0% · 7d 88% (ahead) · Fable (!)",
            " 5  research.group@example.org   5h 61% · 7d 9% · re-login in 5d 12h",
            " 6  billing@example.com   5h 100% (resets 2h 4m) · 7d 57%",
            " 7  spending-only@example.com   $$ 95%",
            " 8  api-key-account@example.com   API key (no quota)",
            " 9  long.name.of.a.team@example.net   usage unknown",
        ]
        assert next_best[0] == [
            "   2  dev@example.com  7d  20% used",
            "   5  research.group@example.org  5h  61% used  re-login in 5d 12h",
            "   4  operations@example.com  7d  88% used",
            "   3  firstname.lastname@mail.example.com  7d  96% used",
            "   6  billing@example.com  5h 100% used",
            "   8  api-key-account@example.com  API key (no quota)",
            "   7  spending-only@example.com  $$ 95%",
            "   9  long.name.of.a.team@example.net  usage unknown",
        ]

    @pytest.mark.parametrize("scoped", [True, False])
    async def test_full_rows_do_not_wrap_at_80(self, tmp_path, fake_engine, scoped):
        short = await _both_lists(_rows_app(tmp_path, "short", scoped), 80)
        full = await _both_lists(_rows_app(tmp_path, "full", scoped), 80)
        for (rows, height, box), (short_rows, short_height, _) in zip(full, short):
            assert all(cell_len(row) <= box for row in rows), rows
            assert height == short_height
            # With a full third window neither list has room: both draw the short rows.
            assert rows == short_rows if scoped else "7d(⟳" in rows[0]

    async def test_full_rows_at_120(self, tmp_path, fake_engine):
        app = _rows_app(tmp_path, "full", model="Fable", weeklyThreshold=97)
        dashboard, next_best = await _both_lists(app, 120)
        assert dashboard[0] == [
            " 2  dev@example.com             5h(⟳4h10m):  4%  7d(⟳5d02h): 20%  Fable(⟳5d02h):  0%",
            " 3  firstname.lastname@mail.e…  5h(⟳1h45m): 33%  7d(⟳1d18h): 96%  Fable(⟳1d18h):  2%      (ahead)",
            " 4  operations@example.com      5h(⟳4h55m):  0%  7d(⟳3d01h): 88%  Fable(⟳3d01h):100% (!)  (ahead)",
            " 5  research.group@example.org  5h(⟳0h40m): 61%  7d(⟳6d06h):  9%  Fable(⟳6d06h): 13%              · re-login in 5d",
            " 6  billing@example.com         5h(⟳2h04m):100%  7d(⟳0h50m): 57%  Fable(⟳0h50m): 21%",
            " 7  spending-only@example.com   $$ 95% · $19.00 / $20.00",
            " 8  api-key-account@example.c…  API key (no quota)",
            " 9  long.name.of.a.team@examp…  usage unknown",
        ]
        assert next_best[0] == [
            "   2  dev@example.com         5h(⟳4h10m):  4% · 7d(⟳5d02h): 20% · Fable(⟳5d02h):  0%      (line 97%)",
            "   5  research.group@exampl…  5h(⟳0h40m): 61% · 7d(⟳6d06h):  9% · Fable(⟳6d06h): 13%      (line 90%)  re-login in 5d",
            "   3  firstname.lastname@ma…  5h(⟳1h45m): 33% · 7d(⟳1d18h): 96% · Fable(⟳1d18h):  2%      (line 97%)",
            "   4  operations@example.com  5h(⟳4h55m):  0% · 7d(⟳3d01h): 88% · Fable(⟳3d01h):100% (!)  (line 97%)",
            "   6  billing@example.com     5h(⟳2h04m):100% · 7d(⟳0h50m): 57% · Fable(⟳0h50m): 21%      (line 90%)",
            "   8  api-key-account@examp…  API key (no quota)",
            "   7  spending-only@example…  $$ 95% · $19.00 / $20.00",
            "   9  long.name.of.a.team@e…  usage unknown",
        ]

    async def test_full_rows_carry_every_mark_and_note(self, tmp_path, fake_engine):
        accounts = _mark_accounts()
        app = _rows_app(tmp_path, "full", accounts=accounts, model="sonnet")
        dashboard, next_best = await _both_lists(app, 170)
        assert dashboard[0] == [
            " 2  work (dev@example.com)  [Acme]      5h(⟳3h20m): 12%  7d(⟳2d05h): 41%  Sonnet(⟳2d05h):  8%                          th 75% · Team",
            " 3  dev@example.com         [personal]  5h(⟳3h20m):  4%  7d(⟳2d05h): 20%                       Fable(⟳2d05h):100% (!)  ○ cloud (disabled)",
            " 4  billing@example.com                 re-login needed \u2014 refresh token dead; run: cswap login 4",
            " 5  research@example.org                5h(⟳3h20m): 33%  7d(⟳2d05h): 50%",
            " 6  token@example.com                   usage unknown                                                                  refused",
            " 7  idle@example.com                    5h    ?          7d(⟳2d05h):  9%  Sonnet    ?",
            " 8  token@example.org                   5h(⟳3h20m):  3%  7d(⟳2d05h): 40%                                               refused th 75%",
            " 9  token@example.net                                    7d(⟳2d05h):100%",
        ]
        assert next_best[0] == [
            "   2  dev@example.com       5h(⟳3h20m): 12% · 7d(⟳2d05h): 41% · Sonnet(⟳2d05h):  8%                           (line 75%)",
            "   5  research@example.org  5h(⟳3h20m): 33% · 7d(⟳2d05h): 50%",
            "   3  dev@example.com       5h(⟳3h20m):  4% · 7d(⟳2d05h): 20%                       · Fable(⟳2d05h):100% (!)",
            "   6  token@example.com     usage unknown                                                                     refused",
            "   7  idle@example.com      5h    ?         · 7d(⟳2d05h):  9% · Sonnet    ?",
            "   8  token@example.org     5h(⟳3h20m):  3% · 7d(⟳2d05h): 40%                                                 refused (line 75%)",
            "   9  token@example.net                       7d(⟳2d05h):100%",
            "   4  billing@example.com   re-login needed \u2014 refresh token dead; run: cswap login 4",
        ]
        # The login command is whole above, and no other row moves for it.
        app = _rows_app(tmp_path, "full", accounts=[a for a in accounts if a.number != "4"], model="sonnet")
        for listed, without in zip((dashboard, next_best), await _both_lists(app, 170)):
            assert without[0] == [row for row in listed[0] if not row.lstrip().startswith("4 ")]
        few = [accounts[0], accounts[3], accounts[4]]  # the 5h and 7d columns alone
        rows = (await _both_lists(_rows_app(tmp_path, "full", accounts=few), 120))[0][0]
        assert rows[0].endswith("refresh token dead; run: cswap login 4")
        assert {s.style for s in _full_marks(accounts[2], False, Palette.DARK).spans} == {Palette.DARK.muted}
        two, now = [accounts[3], accounts[7]], time.time()  # 4's note is muted in "Next best" alone, 8's mark in both
        drawn = [*full_minis(two, now, 170, palette=Palette.DARK, tag_shown=bool, models=()), *_full_candidates(two, {}, (), now, 170, Palette.DARK)]
        styles = [{s.style for s in row.spans if word in row.plain[s.start:s.end]} for row, word in zip(drawn, ("re-login", "refused") * 2)]
        assert styles == [{Palette.DARK.sev_warn}, *[{Palette.DARK.muted}] * 3]

    async def test_ctrl_s_changes_both_lists_and_keeps_the_choice(self, tmp_path, fake_engine, monkeypatch):
        def full() -> bool:
            return "5h(⟳4h10m):" in _listed(app)[0][0]
        def named() -> bool:  # the key, in the footer
            return any(k.description == "Details" for k in app.screen.query("FooterKey"))
        async def press(*keys) -> None:
            for key in keys:
                await pilot.press(key)
                await settle(pilot)
        def refuse(*_):
            raise OSError("read-only")

        settings = tmp_path / "settings.json"
        app = _rows_app(tmp_path)
        async with app.run_test(size=(120, 60)) as pilot:
            await settle(pilot)
            for opens in ("s", "w"):  # Switch, Watch: no rows, so no key
                await press(opens)
                assert not named()
                await press("ctrl+s", "escape")
                assert named() and app.rows_form == "short"
            await press("ctrl+s")
            assert full() and json.loads(settings.read_text())["ui"]["rows"] == "full"
            assert "Account rows: full, where they fit" in [n.message for n in app._notifications]
            assert "Fable(⟳5d02h)" not in _listed(app)[0][0]
            set_setting(tmp_path, "autoswitch.model", "Fable")  # the auto view reads it
            await press("g")
            assert full() and named()
            await press("escape")
            assert "Fable(⟳5d02h)" in _listed(app)[0][0]
        app = make_app(FakeSwitcher(_row_accounts(), tmp_path))
        async with app.run_test(size=(120, 60)) as pilot:
            await settle(pilot)
            assert full()
            await press("g", "ctrl+s")
            assert not full()
            assert json.loads(settings.read_text())["ui"]["rows"] == "short"
            await press("escape")
            assert not full()
            monkeypatch.setattr("claude_swap.tui.app.set_setting", refuse)
            await press("ctrl+s")
            assert full() and app.is_running
            assert "warning" in [n.severity for n in app._notifications]

    async def test_a_narrowed_auto_view_redraws_its_rows(self, tmp_path, fake_engine, monkeypatch):
        monkeypatch.setattr("claude_swap.tui.app.CswapApp.POLL_INTERVAL_S", 3600)
        app = _rows_app(tmp_path, "full", scoped=False)
        async with app.run_test(size=(120, 60)) as pilot:
            await settle(pilot)
            await pilot.press("g")
            await settle(pilot)
            await pilot.resize_terminal(80, 60)
            await settle(pilot)
            rows, height, box = _listed(app)
        assert box == 76 and all(cell_len(row) <= box for row in rows), rows
        assert height == len(rows) + 1  # the heading
