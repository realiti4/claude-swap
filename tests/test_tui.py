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
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from claude_swap.autoswitch import ConfigWarningEvent, NoSwitchEvent, SwitchEvent
from claude_swap.json_output import (
    USAGE_API_KEY,
    USAGE_KEYCHAIN_UNAVAILABLE,
    USAGE_TOKEN_EXPIRED,
)
from claude_swap.models import AccountPolicy, AccountSnapshot, AccountsSnapshot
from claude_swap.settings import AutoSwitchSettings
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.tui import data as tui_data
from claude_swap.usage_store import STALE_OK_S, UsageEntry
from tests._digest_harness import _entry_for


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
    policy: AccountPolicy = AccountPolicy(),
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
        policy=policy,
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
        self.manual_sources: list[str | None] = []
        self.fetch_sets: list[set[str] | None] = []
        self.plan_refreshes = 0
        self.desktop_notes: dict[str, str] = {}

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

    def switch_to(
        self,
        identifier: str,
        json_output: bool = False,
        force: bool = False,
        manual_source: str | None = None,
    ) -> dict:
        self.calls.append(("switch_to", str(identifier)))
        self.manual_sources.append(manual_source)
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

    def switch(
        self,
        strategy: str | None = None,
        json_output: bool = False,
        manual_source: str | None = None,
    ) -> dict:
        self.calls.append(("switch", strategy))
        self.manual_sources.append(manual_source)
        return {"switched": False, "from": None, "to": None, "reason": "no-better-target"}

    def remove_account(self, identifier: str, assume_yes: bool = False) -> None:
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

    def set_account_weekly_cap(self, identifier: str, pct: float | None) -> None:
        self.calls.append(("set_cap", str(identifier), pct))
        self._accounts = [
            dataclasses.replace(a, policy=AccountPolicy(weekly_cap=pct))
            if a.number == str(identifier)
            else a
            for a in self._accounts
        ]
        print(f"Set Account-{identifier} weekly cap")

    def set_account_threshold(self, identifier: str, pct: float | None) -> None:
        self.calls.append(("set_threshold", str(identifier), pct))

    def add_account(self, slot: int | None = None, assume_yes: bool = False) -> None:
        self.calls.append(("add", slot, assume_yes))
        print("Added Account 9: fresh@example.com")

    def add_account_from_token(
        self,
        token: str,
        email: str | None = None,
        slot: int | None = None,
        assume_yes: bool = False,
    ) -> None:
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


def make_app(fake: FakeSwitcher):
    from claude_swap.tui.app import CswapApp

    return CswapApp(fake)


@pytest.fixture
def quick_pilot(monkeypatch):
    """Poll Textual's idle check every 1 ms instead of every 20 ms.

    ``pilot.pause()`` waits on ``wait_for_idle`` once and ``pilot.press()``
    twice, and each wait sleeps at least one ``SLEEP_GRANULARITY`` (20 ms) per
    look at the process CPU. The rule it applies (CPU under 5% of wall clock
    means settled) is unchanged; only the look is twenty times as frequent.
    """
    monkeypatch.setattr("textual._wait.SLEEP_GRANULARITY", 0.001)
    monkeypatch.setattr("textual._wait.SLEEP_IDLE", 0.001 / 20.0)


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


async def push_auto(app) -> None:
    """Open the auto view over a ready app: awaiting the push is its mount, so
    neither a `g` press nor a settle is owed. The first refresh worker only
    ends once its snapshot is applied, so waiting on it is waiting on that."""
    from claude_swap.tui.autoview import AutoScreen

    await app.workers.wait_for_complete()
    await app.push_screen(AutoScreen())


async def wait_for(pilot, read, expected) -> None:
    """Pause until ``read()`` equals ``expected``, bounded, else fail saying what it read.

    A list rebuild runs in an awaited watcher that one ``pilot.pause()`` under
    ``quick_pilot`` can outrun: the idle check compares CPU time over 1 ms, and
    Windows' CPU clock ticks every 15.6 ms, so it reads idle while work is queued.
    """
    got = read()
    for _ in range(200):
        if got == expected:
            return
        await pilot.pause()
        got = read()
    pytest.fail(f"still {got!r}, expected {expected!r}")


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
    # `press` already waits for the key to be handled and the app to go idle.
    await pilot.press("enter")


async def menu_dispatch(pilot, action_id: str) -> None:
    """`menu_select` without the key press: the entry must be listed, then
    the screen's own handler for it runs awaited."""
    from textual.widgets import ListView

    from claude_swap.tui.widgets import MenuItem

    menu = pilot.app.screen.query_one("#menu", ListView)
    assert action_id in [item.action_id for item in menu.query(MenuItem)]
    await pilot.app.screen._dispatch(action_id)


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
            == "token expired — auto-refreshing on the next pass (≤1m); no action needed"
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
        assert "token expired — auto-refreshing on the next pass (≤1m); no action needed" in card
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
        # The reset chip puts the 7d figure after a colon.
        assert "5h ? · 7d(⟳" in mini and "):22%" in mini and "Fable" not in mini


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

    def test_expired_sentinel_retained_until_fetched_at_advances(self, tmp_path):
        expired = make_account(
            1,
            active=True,
            entry=make_usage_at(100.0, sentinel=USAGE_TOKEN_EXPIRED),
        )
        fresh_same_stamp = make_account(1, active=True, entry=make_usage_at(100.0))
        fresh_new_stamp = make_account(1, active=True, entry=make_usage_at(101.0))
        fake, source = self._source(tmp_path, [expired])

        assert source.take().accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [fresh_same_stamp]
        assert source.take(store_only=True).accounts[0].usage.sentinel == USAGE_TOKEN_EXPIRED
        fake._accounts = [fresh_new_stamp]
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
        # The reset chip puts the 7d figure after a colon.
        assert "5h ? · 7d(⟳" in mini and "):12%" in mini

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
        assert text.endswith("5h:20% · 7d:30% · rejected (!)")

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

    def test_window_reads_the_same_as_the_auto_views_chip(self):
        """One account must not read two ways on two screens.

        The dashboard rendered `5h 100% (resets 2h 28m)` while the auto view
        rendered `5h(⟳2h28m):100%` for the same window in the same second.
        Both now come from data.window_chip_label, so a change to one surface
        cannot silently diverge from the other.
        """
        from claude_swap.tui import data
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        # +1s so the truncating duration format cannot land on 2h27m when the
        # render happens a hair after _iso_in computed the deadline.
        last_good = {
            "five_hour": {"pct": 100.0, "resets_at": _iso_in(3600 * 2 + 1680 + 1)}
        }
        acc = make_account(
            1, entry=UsageEntry(last_good=last_good, fetched_at=now, age_s=0.0)
        )
        chip = data.window_chip_label(last_good, "five_hour", "5h", now)
        assert chip == "5h(⟳2h28m):"
        assert f"{chip}100%" in mini_account_text(acc, now).plain

    @pytest.mark.parametrize(
        "age_s, expect_dim",
        [(5.0, False), (STALE_OK_S + 100, True)],
        ids=["fresh", "stale"],
    )
    def test_a_spend_only_account_shows_spend_not_usage_unknown(
        self, age_s, expect_dim
    ):
        """PROBE: the same defect `TestUnswitchableRowsAreListed` fixed on the
        auto view, on the dashboard's mini line.

        An extra-usage (pay-as-you-go) account has neither a 5h nor a 7d
        window, only `spend`, so a loop over the windows alone falls through to
        "usage unknown" while `usage_rows` IN THIS FILE renders `$$ 51%
        $10.29 / $50.00` for the same `last_good`. One
        account must not read two ways on two screens.

        Also covers staleness: every other pct in this file dims once the
        measurement is older than `STALE_OK_S` (`account_card_text` dims the
        very same `$$` row on the card for this same account), so the mini
        line's spend pct must too — an undimmed reading asserts a freshness
        the code never checked.

        Display only: spend is a budget, not rate-limit headroom, and nothing
        here feeds a ranking.
        """
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = make_entry(
            pct5=None, pct7=None, age_s=age_s,
            spend={"used": 10.29, "limit": 20.0, "pct": 51.45, "currency": "USD"},
        )
        text = mini_account_text(make_account(1, entry=entry), now)
        out = text.plain
        assert "usage unknown" not in out, (
            f"a spend-only account still reads as unknown: {out!r}"
        )
        assert "51%" in out, out
        assert "$10.29" in out and "$20.00" in out, out
        pct_span = next(s for s in text.spans if out[s.start : s.end] == "51%")
        assert ("dim" in str(pct_span.style)) == expect_dim, (
            f"age_s={age_s}: expected dim={expect_dim}, style={pct_span.style!r}"
        )

    def test_CONTROL_no_windows_and_no_spend_still_says_unknown(self):
        """CONTROL for the probe: "usage unknown" is still the right answer
        with genuinely nothing to show. Deleting the phrase would pass the row
        above and lose the real signal."""
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = make_entry(pct5=None, pct7=None)
        out = mini_account_text(make_account(1, entry=entry), now).plain
        assert "usage unknown" in out, (
            f"CONTROL BROKEN: an account with no usage stopped saying so: {out!r}"
        )

    @pytest.mark.parametrize(
        "age_s,expect_dim",
        [(5.0, False), (STALE_OK_S + 100, True)],
        ids=["fresh", "stale"],
    )
    def test_scoped_only_account_below_the_cap_is_shown_not_usage_unknown(
        self, age_s, expect_dim
    ):
        """PROBE: the mini line's maxed-scoped loop only fires at/over 100%,
        so an account whose only window is a per-model (e.g. Fable) limit
        below its cap fell all the way through to "usage unknown" — while
        `account_card_text` renders the same `Fable 99%` row from the same
        `usage_rows` one screen over. The same rendering need as the spend
        row's, here for a scoped window.

        Staleness rides the same axis as the spend row above: this branch is
        the OTHER place a pct is emitted, and an undimmed reading asserts a
        freshness the code never checked.
        """
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = make_entry(
            pct5=None, pct7=None, age_s=age_s, scoped=[("Fable", 99.0)]
        )
        text = mini_account_text(make_account(1, entry=entry), now)
        out = text.plain
        assert "usage unknown" not in out, (
            f"a scoped-only account below its cap still reads as unknown: {out!r}"
        )
        assert "Fable" in out and "99%" in out, out
        pct_span = next(s for s in text.spans if out[s.start : s.end] == "99%")
        assert ("dim" in str(pct_span.style)) == expect_dim, (
            f"age_s={age_s}: expected dim={expect_dim}, style={pct_span.style!r}"
        )

    def test_spend_shows_alongside_a_healthy_window_not_hidden_behind_it(self):
        """PROBE: the spend row only rendered inside `if not parts:`, so a
        95%-spent budget vanished behind ANY healthy 5h/7d window — the mini
        line said "5h:10%" and nothing else, while the card shows both rows
        for the same account. Spend is a separate axis from a rate-limit
        window (never enters the ranking), so hiding it behind one is not a
        real precedence, just an accident of the fallback's shape.
        """
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        entry = make_entry(
            pct5=10.0, pct7=None,
            spend={"used": 19.0, "limit": 20.0, "pct": 95.0, "currency": "USD"},
        )
        out = mini_account_text(make_account(1, entry=entry), now).plain
        assert "10%" in out, out
        assert "95%" in out, (
            f"a 95%-spent budget vanished behind a healthy window: {out!r}"
        )
        assert "10% \u00b7 $$" in out, (
            f"the window and the spend row ran together: {out!r}"
        )

    def test_countdown_shows_below_100_too(self):
        """A window's worth IS when it comes back, which is exactly what you
        compare while picking an account — so it is not hidden until 100%."""
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        last_good = {"five_hour": {"pct": 42.0, "resets_at": _iso_in(3600 + 1)}}
        acc = make_account(
            1, entry=UsageEntry(last_good=last_good, fetched_at=now, age_s=0.0)
        )
        assert "5h(⟳1h):42%" in mini_account_text(acc, now).plain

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

    def test_a_value_error_is_not_swallowed(self):
        """Only `ClaudeSwitchError` is an action's reported failure; a stray
        `ValueError` is a bug and must not read as a clean "Error: ..." line."""
        def fn():
            raise ValueError("bug")

        with pytest.raises(ValueError):
            tui_data.run_action(fn)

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

    async def test_threshold_badge_on_active_card_and_mini(self, tmp_path):
        fake = FakeSwitcher(
            [
                make_account(1, active=True, policy=AccountPolicy(threshold=80.0)),
                make_account(2, policy=AccountPolicy(threshold=85.0)),
                make_account(3),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from claude_swap.tui.widgets import AccountsPanel

            panel = app.screen.query_one(AccountsPanel).render().plain
            assert "th 80%" in panel and "th 85%" in panel
            assert len(re.findall(r"th \d+%", panel)) == 2  # the default-line one is unmarked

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
            # The window reads as one chip now — "5h(⟳1h59m):92%" — built by
            # the same helper the auto view uses. Assert the parts that carry
            # the meaning (which window, what pct), not the spacing between
            # them, so the two surfaces can keep sharing one format.
            assert "5h(" in mini_part and ":92%" in mini_part
            assert "7d" not in mini_part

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
                "cap-menu",
                # No "pin-menu": the cloud pin row appears only when the
                # optional extra is installed, which it is not in CI.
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
            assert fake.manual_sources == ["tui"]  # the hand switch names itself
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
            app.confirm_remove("2", "two@example.com")
            await settle(pilot)
            app.confirm_remove("1", "one@example.com")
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

    @pytest.mark.usefixtures("quick_pilot")
    async def test_cap_menu_sets_and_clears_an_accounts_weekly_cap(self, tmp_path):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2, policy=AccountPolicy(weekly_cap=85.0))],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            from textual.widgets import ListView, Static

            from claude_swap.tui.widgets import MenuItem

            def labels():
                menu = app.screen.query_one("#menu", ListView)
                return [
                    item.query_one(Static).render().plain
                    for item in menu.query(MenuItem)
                ]

            await menu_dispatch(pilot, "cap-menu")
            rows = labels()
            assert any("2" in r and "85%" in r for r in rows), rows
            assert any("1" in r and "none" in r for r in rows), rows
            await menu_dispatch(pilot, "cap:1")
            assert "100%" in labels()  # 100 is "use to exhaustion"
            await menu_dispatch(pilot, "set-cap:1:80")
            await app.workers.wait_for_complete()
            assert ("set_cap", "1", 80.0) in fake.calls
            # A cap hands the 5h window to the global line: the old own line goes.
            assert ("set_threshold", "1", None) in fake.calls
            # back at the root, not stranded in the submenu
            menu = app.screen.query_one("#menu", ListView)
            assert [i.action_id for i in menu.query(MenuItem)][0] == "switch"

            await menu_dispatch(pilot, "cap-menu")
            await menu_dispatch(pilot, "cap:2")
            await menu_dispatch(pilot, "set-cap:2:default")
            await app.workers.wait_for_complete()
            assert ("set_cap", "2", None) in fake.calls
            assert ("set_threshold", "2", None) in fake.calls

    @pytest.mark.usefixtures("quick_pilot")
    async def test_a_rejected_cap_is_reported_not_raised(self, tmp_path):
        """`set_account_weekly_cap` rejects a value out of range with
        `ValueError`; the action reports it like any switcher error."""

        class Rejecting(FakeSwitcher):
            def set_account_weekly_cap(self, identifier, pct):
                raise ValueError("weekly cap must be between 50 and 100")

        app = make_app(Rejecting([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 32)) as pilot:
            await settle(pilot)
            await menu_dispatch(pilot, "cap-menu")
            await menu_dispatch(pilot, "cap:1")
            await menu_dispatch(pilot, "set-cap:1:80")
            await app.workers.wait_for_complete()
            from claude_swap.tui.modals import OutputModal

            assert isinstance(app.screen, OutputModal)
            assert not app.busy
            assert "between 50 and 100" in app.screen._output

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


def _order_fixture_accounts():
    """Active "3", usable "5" (ranks first only by admission, never by
    sorting numbers), unusable "2"/"4"/"12" (disabled/expired/full). "12"
    is a genuine candidate the pass refused, "2" (disabled) and "4" (expired)
    are non-targets; none is ever picked, so all three sort by 7d reset."""
    return [
        make_account(3, active=True, entry=make_entry(95.0, 95.0)),
        make_account(5, entry=make_entry(5.0, 5.0)),
        make_account(2, entry=make_entry(20.0, 20.0), disabled=True),
        make_account(4, entry=make_entry(sentinel=USAGE_TOKEN_EXPIRED)),
        make_account(12, entry=UsageEntry(
            last_good={
                "five_hour": {"pct": 50.0, "resets_at": _iso_in(7200)},
                "seven_day": {"pct": 100.0, "resets_at": _iso_in(86400 * 6)},
            },
            fetched_at=time.time() - 5.0, age_s=5.0,
        )),
    ]


_ORDER_SETTINGS = AutoSwitchSettings(strategy="best", threshold=90.0)

# The time-only alternation: the arm where warmth ranks (the percent step lists
# warm and cold together).
_WARM_ORDER_SETTINGS = AutoSwitchSettings(
    strategy="dynamic", threshold=90.0, alternation_chunk_pct=0.0
)


def _warm_fixture_accounts():
    """Active "1" healthy (50/50, `dynamic-healthy`); "2" a warm partner
    (last active 20m ago, cached org context inside the default 1h
    `cache_ttl_seconds`) with a 5-day weekly reset; "3" cold (never
    active) with the SOONER 1-day reset. The time-only alternation lists
    a warm candidate ahead of every cold one regardless of reset time, so
    every screen must list "2" before "3": the other surfaces must agree
    with the auto view, not just re-derive it.
    "3" sits at 5h 85%: a cold landing's cost does not fit what is left, so it is
    not the primary, and 2 (the next reset) is listed first."""
    return [
        make_account(1, active=True, entry=make_entry(50.0, 50.0)),
        make_account(2, entry=UsageEntry(
            last_good={
                "five_hour": {"pct": 40.0},
                "seven_day": {"pct": 40.0, "resets_at": _iso_in(5 * 86400)},
            },
            fetched_at=time.time(), age_s=0.0,
        )),
        make_account(3, entry=UsageEntry(
            last_good={
                "five_hour": {"pct": 85.0},
                "seven_day": {"pct": 10.0, "resets_at": _iso_in(1 * 86400)},
            },
            fetched_at=time.time(), age_s=0.0,
        )),
    ]


ROOM_KEY = "7d reset within 24h, then most room"
WARM_KEY = f"warm, then {ROOM_KEY}"
COLD_PARTITION_KEY = (
    "warm, then cold that clear their landing cost, then other cold, "
    "each by 7d reset within 24h, then most room"
)
ESCAPE_KEY = "soonest to recover, warm on a tie"
ROOM_THEN_RESET = "Next best (room under its line, then soonest reset)"


def _autoview_text(snap, active, settings, last_active_at=None, state=None):
    """The "Next best" panel's rendered text (``state``: the engine's state file as
    the screen read it; else just its ``lastActiveAt``)."""
    from unittest.mock import MagicMock, patch

    from claude_swap.tui.autoview import AutoScreen
    from claude_swap.tui.theme import CSWAP_DARK

    v = AutoScreen.__new__(AutoScreen)
    v._settings = settings
    v._engine_state = state if state is not None else {"lastActiveAt": last_active_at or {}}
    app = MagicMock(current_theme=CSWAP_DARK)
    # The rows are fitted to the box's width, which an unmounted screen has no query for.
    box = MagicMock(size=MagicMock(width=200))
    with patch.object(AutoScreen, "app", property(lambda s: app)), \
            patch.object(AutoScreen, "query_one", return_value=box):
        return str(v._candidates_text(snap, active_number=active))


def _autoview_order(snap, active, settings, last_active_at=None, state=None):
    """The account numbers "Next best" renders, in its own displayed order."""
    rendered = _autoview_text(snap, active, settings, last_active_at, state)
    others = [acc.number for acc in snap.accounts if acc.number != active]
    return sorted(others, key=lambda n: rendered.index(f"user{n}@example.com"))


class TestReadEngineState:
    """The engine's own safety contract (`_read_state_file`): a missing or
    garbled state file reads as no state (no cached warm context, no account
    left blind), never raises -- the file being unreadable is no different
    from the engine's own read of it."""

    def test_no_file_returns_empty(self, tmp_path):
        assert tui_data.read_engine_state(tmp_path) == {}

    def test_non_json_file_returns_empty(self, tmp_path):
        (tmp_path / "autoswitch_state.json").write_text("not json{")
        assert tui_data.read_engine_state(tmp_path) == {}


class TestOrderedAccounts:
    """One order every listing screen renders -- never a re-derived key."""

    def test_matches_the_auto_switch_view_and_sorts_non_candidates_by_7d_reset(self):
        """The candidate "5" leads, on BOTH screens; "2" (disabled, 7d back in
        3d), "12" (refused, back in 6d) and "4" (token expired, no reset) follow
        by that reset, unknown last."""
        snap = AccountsSnapshot(
            accounts=_order_fixture_accounts(), active_number="3", taken_at=0.0
        )
        order = tui_data.ordered_accounts(snap, _ORDER_SETTINGS, time.time())
        assert order == ["3", "5", "2", "12", "4"], order  # active pinned first
        assert order[1:] == _autoview_order(snap, "3", _ORDER_SETTINGS)

    def test_unmodeled_trigger_keys_stay_in_sync_with_the_auto_view_text(self):
        """Two files key the same trigger names; a name added to one alone
        is a silent mis-render, not an import error."""
        from claude_swap.tui import autoview

        assert set(autoview._UNMODELED_TEXT) == tui_data._UNMODELED_TRIGGERS

    def test_refused_rows_order_by_their_7d_reset_not_the_binding_recovery(self):
        """Two refused peers: "2" binds on its 5h window (back in 1h) with a 7d
        reset in 5d; "3" binds on its 7d window (back in 2d). Neither is a
        target, so the row whose 7d resets first leads: "3"."""
        active = {"five_hour": {"pct": 95.0, "resets_at": _iso_in(600)},
                  "seven_day": {"pct": 20.0, "resets_at": _iso_in(86400)}}
        soonest_via_5h = {
            "five_hour": {"pct": 99.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 50.0, "resets_at": _iso_in(86400 * 5)},
        }
        later_via_7d = {
            "five_hour": {"pct": 10.0, "resets_at": _iso_in(1800)},
            "seven_day": {"pct": 99.0, "resets_at": _iso_in(86400 * 2)},
        }
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=UsageEntry(
                    last_good=active, fetched_at=time.time(), age_s=0.0)),
                make_account(2, entry=UsageEntry(
                    last_good=soonest_via_5h, fetched_at=time.time(), age_s=0.0)),
                make_account(3, entry=UsageEntry(
                    last_good=later_via_7d, fetched_at=time.time(), age_s=0.0)),
            ],
            active_number="1", taken_at=0.0,
        )
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        order = tui_data.ordered_accounts(snap, settings, time.time())
        assert order == ["1", "3", "2"], order
        assert order[1:] == _autoview_order(snap, "1", settings)

    def test_a_disabled_slot_and_a_refused_row_list_by_7d_reset(self):
        """A disabled slot (7d back in 10m) and a refused row (7d back in 2d)
        are both non-targets: the one that resets sooner leads."""
        active = {"five_hour": {"pct": 95.0, "resets_at": _iso_in(600)},
                  "seven_day": {"pct": 20.0, "resets_at": _iso_in(86400)}}
        waiting = {
            "five_hour": {"pct": 99.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 99.0, "resets_at": _iso_in(86400 * 2)},
        }
        disabled_soon = {
            "five_hour": {"pct": 10.0, "resets_at": _iso_in(300)},
            "seven_day": {"pct": 10.0, "resets_at": _iso_in(600)},
        }
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=UsageEntry(
                    last_good=active, fetched_at=time.time(), age_s=0.0)),
                make_account(3, entry=UsageEntry(
                    last_good=waiting, fetched_at=time.time(), age_s=0.0)),
                make_account(2, entry=UsageEntry(
                    last_good=disabled_soon, fetched_at=time.time(), age_s=0.0),
                    disabled=True),
            ],
            active_number="1", taken_at=0.0,
        )
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        order = tui_data.ordered_accounts(snap, settings, time.time())
        assert order == ["1", "2", "3"], order
        assert order[1:] == _autoview_order(snap, "1", settings)

    def test_a_disabled_spend_only_row_sorts_by_the_one_non_candidate_key(self):
        """Both screens key a row the engine does not pick by `non_candidate_key`
        (soonest 7d reset, an unknown one last). "3" (disabled, window-based, a
        7d reset in a day) lists before "2" (disabled, spend-only, no reset),
        though account NUMBER alone would print "2" first."""
        active = {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 5.0}}
        window_based_disabled = {
            "five_hour": {"pct": 20.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 20.0, "resets_at": _iso_in(86400)},
        }
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=UsageEntry(
                    last_good=active, fetched_at=time.time(), age_s=0.0)),
                make_account(3, entry=UsageEntry(
                    last_good=window_based_disabled, fetched_at=time.time(),
                    age_s=0.0), disabled=True),
                make_account(2, entry=make_entry(None, None), disabled=True),
            ],
            active_number="1", taken_at=0.0,
        )
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        order = tui_data.ordered_accounts(snap, settings, time.time())
        assert order == ["1", "3", "2"], order
        assert order[1:] == _autoview_order(snap, "1", settings)

    def test_matches_next_best_on_a_warm_partner_fixture(self, tmp_path):
        """`ordered_accounts` called `rank_switch_candidates` with no
        `last_active_at`, so the account list (Switch/Watch) and the
        AccountsPanel minis never saw a warm partner -- only AutoScreen
        read the state file. On this fixture "Next best" lists "2" (warm)
        before "3" (cold, sooner reset); `ordered_accounts` must agree."""
        snap = AccountsSnapshot(
            accounts=_warm_fixture_accounts(), active_number="1", taken_at=0.0
        )
        (tmp_path / "autoswitch_state.json").write_text(json.dumps({
            "lastActiveAt": {"2": time.time() - 20 * 60},
        }))
        state = tui_data.read_engine_state(tmp_path)
        order = tui_data.ordered_accounts(
            snap, _WARM_ORDER_SETTINGS, time.time(), state=state
        )
        assert order[1:] == ["2", "3"], order
        assert order[1:] == _autoview_order(
            snap, "1", _WARM_ORDER_SETTINGS, state=state
        )

    def test_an_unranked_no_plan_slot_sorts_after_an_unswitchable_one(self):
        """A no-plan slot (`oauth_not_allowed_for_organization`) the pass did
        not rank sinks below even an unswitchable slot, on BOTH screens: the
        panel keys it (1001.0,), so the bucket here must put it after the
        unswitchable (4,) one too, not in the waiting tier by its chips. Its
        poll is stale (past `STALE_OK_S`), so `decision_value()` is None and
        the pass drops it; "3" sorts before "4" by number, so only the tier
        puts it last."""
        no_plan = dataclasses.replace(
            make_entry(10.0, 5.0, age_s=STALE_OK_S + 60),
            last_error="oauth_not_allowed_for_organization",
        )
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(95.0, 20.0)),
                make_account(2, entry=make_entry(5.0, 5.0)),
                make_account(3, entry=no_plan),
                make_account(4, switchable=False),
            ],
            active_number="1", taken_at=0.0,
        )
        order = tui_data.ordered_accounts(snap, _ORDER_SETTINGS, time.time())
        assert order == ["1", "2", "4", "3"], order
        assert order[1:] == _autoview_order(snap, "1", _ORDER_SETTINGS)


class TestRankSwitchReasons:
    """`reasons_out` names why the engine's own pass dropped a candidate."""

    @staticmethod
    def _weekly(reset_in_s, pct=10.0):
        window = {"pct": pct}
        if reset_in_s is not None:
            window["resets_at"] = _iso_in(reset_in_s)
        return UsageEntry(
            last_good={"five_hour": {"pct": pct}, "seven_day": window},
            fetched_at=time.time(), age_s=0.0,
        )

    def _reasons(self, settings, *accounts):
        snap = AccountsSnapshot(
            accounts=list(accounts), active_number="1", taken_at=0.0
        )
        reasons: dict = {}
        tui_data.rank_switch_candidates(snap, settings, time.time(), "1", None, reasons)
        return reasons

    def test_consume_first_names_a_later_or_an_unknown_weekly_reset(self):
        """"weekly reset not sooner" claims the candidate's reset is KNOWN and
        no sooner than the active's; an unknown reset (on either side, or
        already past) is "weekly reset unknown", never the first wording."""
        settings = AutoSwitchSettings(strategy="consume-first", threshold=90.0)
        reasons = self._reasons(
            settings,
            make_account(1, active=True, entry=self._weekly(3 * 86400)),
            make_account(2, entry=self._weekly(6 * 86400)),
            make_account(3, entry=self._weekly(None)),
        )
        assert reasons == {
            "2": "weekly reset not sooner", "3": "weekly reset unknown",
        }, reasons
        reasons = self._reasons(
            settings,
            make_account(1, active=True, entry=self._weekly(None)),
            make_account(2, entry=self._weekly(6 * 86400)),
        )
        assert reasons == {"2": "weekly reset unknown"}, reasons

    def test_dynamic_names_an_unreadable_and_a_spent_candidate(self):
        reasons = self._reasons(
            _WARM_ORDER_SETTINGS,
            make_account(1, active=True, entry=make_entry(50.0, 50.0)),
            make_account(2, entry=make_entry(sentinel=USAGE_TOKEN_EXPIRED)),
            make_account(3, entry=make_entry(100.0, 5.0)),
            make_account(4, entry=make_entry(5.0, 5.0)),
        )
        assert reasons == {
            "2": "usage unreadable", "3": "no headroom left",
        }, reasons

    def test_an_overdue_reading_is_not_called_unreadable(self):
        """A row whose last good reading aged past `STALE_OK_S` with no failure
        says it is overdue, whatever its poll plan (its chips still show the
        reading); a failure count names the reading's age and the failure
        instead (below), on both passes. A backoff with no failure behind it (a
        successful fetch carrying a probe rejection's Retry-After) names the
        age and when polling resumes, never "last fetch failed"."""
        now = time.time()
        stale = make_entry(61.0, 96.0, age_s=STALE_OK_S + 60)
        planned = dataclasses.replace(stale, next_poll_at=now - 5)
        failing = dataclasses.replace(stale, consecutive_failures=2)
        backed_off = dataclasses.replace(stale, backoff_until=now + 600)
        for settings in (
            _WARM_ORDER_SETTINGS,
            AutoSwitchSettings(strategy="consume-first", threshold=90.0),
        ):
            reasons = self._reasons(
                settings,
                make_account(1, active=True, entry=make_entry(50.0, 50.0)),
                make_account(2, entry=planned),
                make_account(3, entry=stale),
                make_account(4, entry=failing),
                make_account(5, entry=backed_off),
            )
            assert reasons == {
                "2": "usage overdue for refresh",
                "3": "usage overdue for refresh",
                "4": "last read 6m ago, last fetch failed",
                "5": f"last read 6m ago, no poll before "
                     f"{self._clock(backed_off.backoff_until, now)}",
            }, (settings.strategy, reasons)

    @staticmethod
    def _clock(ts, now):
        from claude_swap import oauth

        return oauth.reset_clock_string(
            datetime.fromtimestamp(ts, tz=timezone.utc),
            datetime.fromtimestamp(now, tz=timezone.utc),
        )

    def test_a_failed_candidate_names_its_last_reading_and_the_retry(self):
        """A failed or backed-off row still draws its last reading, so the
        reason names that reading's age and the failure (the 429 case says
        when the rate limit lifts); a row with no reading at all stays
        "usage unreadable", failure or not."""
        now = time.time()
        read = make_entry(61.0, 94.0, age_s=600)
        limited = dataclasses.replace(
            read, consecutive_failures=1, last_error="http-429",
            backoff_until=now + 1500,
        )
        broken = dataclasses.replace(
            read, age_s=7500, consecutive_failures=2, last_error="http-500",
        )
        blind = UsageEntry(
            consecutive_failures=3, last_error="http-429", backoff_until=now + 600
        )
        for settings in (
            _WARM_ORDER_SETTINGS,
            AutoSwitchSettings(strategy="consume-first", threshold=90.0),
        ):
            reasons = self._reasons(
                settings,
                make_account(1, active=True, entry=make_entry(50.0, 50.0)),
                make_account(2, entry=limited),
                make_account(3, entry=broken),
                make_account(4, entry=blind),
            )
            assert reasons == {
                "2": f"last read 10m ago, rate-limited until "
                     f"{self._clock(limited.backoff_until, now)}",
                "3": "last read 2h 5m ago, http-500",
                "4": "usage unreadable",
            }, (settings.strategy, reasons)

    def test_an_age_under_a_minute_or_skewed_reads_under_one_minute(
        self, monkeypatch
    ):
        """The trust window (300s) keeps a reading younger than a minute out
        of this wording, so the window is dropped (the active keeps its
        reading by trust extension) to reach it: a sub-minute age and one
        ahead of the reader's clock (fetchedAt skew) read "<1m", never "0m"
        or "-1h 59m"."""
        from claude_swap import usage_store

        monkeypatch.setattr(usage_store, "STALE_OK_S", -1e9)
        active = dataclasses.replace(make_entry(50.0, 50.0), trust_extended=True)
        for age_s in (30, -7140):
            entry = dataclasses.replace(
                make_entry(61.0, 94.0, age_s=age_s),
                consecutive_failures=2, last_error="http-500",
            )
            reasons = self._reasons(
                AutoSwitchSettings(strategy="consume-first", threshold=90.0),
                make_account(1, active=True, entry=active),
                make_account(2, entry=entry),
            )
            assert reasons == {"2": "last read <1m ago, http-500"}, (age_s, reasons)


class TestRankSwitchOwnBars:
    """An account's own switch threshold (per-account bars) reaches the
    panel's pass as it reaches the engine's tick (`self._bars`): the row
    carries it as `policy.threshold`, and every bar the engine reads per
    account is that number, never the strategy's."""

    @staticmethod
    def _rank(settings, *accounts):
        snap = AccountsSnapshot(
            accounts=list(accounts), active_number="1", taken_at=0.0
        )
        return snap, tui_data.rank_switch_candidates(snap, settings, time.time(), "1")

    def test_best_refuses_a_candidate_past_its_own_bar(self):
        """Active at 95%, #2 at 70% under its own bar of 60, #3 at 75% under
        the strategy's 90: the engine refuses #2 (it would leave again next
        tick) and lands on #3, so #2 must not head the list."""
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        snap, (ordered, _axis, trigger, _unmodeled) = self._rank(
            settings,
            make_account(1, active=True, entry=make_entry(95.0, 10.0)),
            make_account(2, entry=make_entry(70.0, 10.0), policy=AccountPolicy(threshold=60.0)),
            make_account(3, entry=make_entry(75.0, 10.0)),
        )
        assert trigger == "proactive", trigger
        assert ordered == ["3"], ordered
        assert _autoview_order(snap, "1", settings) == ["3", "2"]

    def test_best_leaves_an_active_at_its_own_bar(self):
        """Active at 85% with its own bar of 80 under `best` (90): the engine
        departs it (`departure_pct`), so the panel must not read it as
        below the threshold and show nothing."""
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        _snap, (ordered, _axis, trigger, unmodeled) = self._rank(
            settings,
            make_account(
                1, active=True, entry=make_entry(85.0, 10.0), policy=AccountPolicy(threshold=80.0)
            ),
            make_account(2, entry=make_entry(10.0, 10.0)),
        )
        assert (trigger, unmodeled) == ("proactive", False)
        assert ordered == ["2"], ordered

    def test_a_row_reads_its_own_bar_in_its_line_chip_and_its_block(self):
        """The row text is the engine's reading too: #2 (5h 70%, own bar 60)
        under best/90 beside a 97 weekly line is refused at 60, so its chip
        names line 60 (not the strategy's 90) and the block is the window's,
        not an unexplained "not a candidate"."""
        settings = AutoSwitchSettings(
            strategy="best", threshold=90.0, weekly_threshold=97.0
        )
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(95.0, 10.0)),
                make_account(2, entry=make_entry(70.0, 10.0), policy=AccountPolicy(threshold=60.0)),
                make_account(3, entry=make_entry(75.0, 10.0)),
            ],
            active_number="1",
            taken_at=0.0,
        )
        rows = _autoview_text(snap, "1", settings).split("\n")
        row2 = next(r for r in rows if "user2@example.com" in r)
        row3 = next(r for r in rows if "user3@example.com" in r)
        assert re.search(r"5h\S*:70% \(line 60%\)", row2), row2
        assert "not a candidate" not in row2, row2
        assert re.search(r"5h\S*:75% \(line 90%\)", row3), row3

    def test_dynamic_walls_the_active_at_its_own_bar_and_refuses_peers_past_theirs(
        self,
    ):
        """Under `dynamic` an active with its own bar of 80 walls at headroom
        20 (`_active_wall`), not 3: "proactive" there, and #2 (85%, past its
        own bar of 80) is as unlandable as a spent peer."""
        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        _snap, (ordered, _axis, trigger, _unmodeled) = self._rank(
            settings,
            make_account(
                1, active=True, entry=make_entry(80.0, 10.0), policy=AccountPolicy(threshold=80.0)
            ),
            make_account(2, entry=make_entry(85.0, 10.0), policy=AccountPolicy(threshold=80.0)),
            make_account(3, entry=make_entry(50.0, 10.0)),
        )
        assert trigger == "proactive", trigger
        assert ordered == ["3"], ordered

    def test_dynamic_active_at_the_real_wall_never_lists_a_peer_past_its_own_bar(self):
        """Every peer past its own line and the active at the REAL wall
        (headroom 2 <= 3): the engine holds (an own line is a veto), so the
        panel lists nobody."""
        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        _snap, (ordered, _axis, trigger, _unmodeled) = self._rank(
            settings,
            make_account(
                1, active=True, entry=make_entry(98.0, 10.0), policy=AccountPolicy(threshold=80.0)
            ),
            make_account(2, entry=make_entry(85.0, 10.0), policy=AccountPolicy(threshold=80.0)),
        )
        assert trigger == "proactive", trigger
        assert ordered == [], ordered

    @pytest.mark.parametrize("strategy", ["dynamic", "best"])
    def test_an_escape_never_lists_a_peer_past_its_own_bar(self, strategy):
        """At its limit the active takes any room, but the peer past its own
        line (#2, 53% on a 50 line) is out of the pool, not ranked behind #3."""
        settings = AutoSwitchSettings(strategy=strategy, threshold=90.0)
        reasons: dict = {}
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(100.0, 10.0)),
                make_account(2, entry=make_entry(53.0, 10.0), policy=AccountPolicy(threshold=50.0)),
                make_account(3, entry=make_entry(40.0, 10.0)),
            ],
            active_number="1",
            taken_at=0.0,
        )
        ordered, _axis, trigger, _unmodeled = tui_data.rank_switch_candidates(
            snap, settings, time.time(), "1", None, reasons
        )
        assert (trigger, ordered) == ("at-limit", ["3"])
        assert reasons["2"] == "at or over its own threshold"


class TestPanelOrderIsTheEnginesOrder:
    """The panel asks the engine who can be picked, so where the engine
    has its own order the panel's list is the order a real tick acts on: its
    top row is the account the tick switches to. Pinned for two of upstream's
    regimes, each with an order of its own:
    `priority-consume-first` (tier, then soonest weekly reset) and a fleet
    entirely over its lines (most room, whatever returns first); and the weekly
    cap's veto (a capped peer is never listed, a capped active is left at once)."""

    @staticmethod
    def _tick_and_panel(
        temp_home, fleet, *, tiers=None, caps=None, now=None, state=None, **kw
    ):
        """Tick the real engine on ``fleet`` (account 1 active); return the
        account it switched to, the panel's ordered list and its rendered text
        for the same fleet. ``caps`` maps an account to its weekly cap; ``now``
        moves the engine's clock off its fake epoch, for a fleet whose resets
        are read against the wall clock. ``state`` is the engine's state file as
        the tick reads it (``lastActiveAt``, the stay tracker); the panel reads
        the same ``lastActiveAt``."""
        from claude_swap.autoswitch import TickOutcome
        from tests.test_autoswitch import EngineHarness

        tiers, caps = tiers or {}, caps or {}
        h = EngineHarness(temp_home, **kw)
        if now is not None:
            h.clock.now = now
        for num in fleet:
            h.seed(int(num), f"user{num}@example.com")
        h.make_live("user1@example.com", 1)
        for num, tier in tiers.items():
            h.switcher.set_account_priority(num, tier)
        for num, cap in caps.items():
            h.switcher.set_account_weekly_cap(num, cap)
        if state is not None:
            (h.switcher.backup_dir / "autoswitch_state.json").write_text(
                json.dumps({"schemaVersion": 1, **state})
            )
        last_active_at = (state or {}).get("lastActiveAt")
        assert h.tick_with_usage(fleet) is TickOutcome.SWITCHED
        snap = AccountsSnapshot(
            accounts=[
                make_account(
                    num,
                    active=num == "1",
                    entry=UsageEntry(
                        last_good=value, fetched_at=time.time(), age_s=0.0
                    ),
                    policy=AccountPolicy(
                        priority=tiers.get(num, 0), weekly_cap=caps.get(num)
                    ),
                )
                for num, value in fleet.items()
            ],
            active_number="1",
            taken_at=0.0,
        )
        settings = AutoSwitchSettings(**kw)
        ordered = tui_data.rank_switch_candidates(
            snap, settings, time.time(), "1", last_active_at
        )[0]
        return (
            str(h.active_number()), ordered,
            _autoview_text(snap, "1", settings, last_active_at),
        )

    @pytest.mark.parametrize("dry_run", [False, True], ids=["live", "dry-run"])
    @pytest.mark.parametrize(
        ("sooner_h", "lands_on"), [(120, 1), (96, 2)], ids=["held", "taken-over"]
    )
    def test_dynamic_names_the_primary_the_tick_does_by_the_measured_burn(
        self, temp_home, sooner_h, lands_on, dry_run
    ):
        """1 (active, 67 points to 99%) and 2 (39 points) at 2 points an hour: 2's
        reset is taken early only once half that burn cannot spend both by it."""
        from claude_swap.autoswitch import TickOutcome
        from tests.test_autoswitch import EngineHarness

        h = EngineHarness(temp_home, strategy="dynamic")
        h.clock.now = time.time()
        for num in (1, 2, 3):
            h.seed(num, f"user{num}@example.com")
        h.make_live("user1@example.com", 1)

        def w(seven, secs):
            return {
                "five_hour": {"pct": 10.0},
                "seven_day": {"pct": seven, "resets_at": _iso_in(secs)},
            }

        fleet = {
            "1": w(32.0, 6 * 86400),
            "2": w(60.0, sooner_h * 3600),
            "3": w(10.0, 6.5 * 86400),
        }
        burn = {
            "since": h.clock.now - 3 * 3600, "at": h.clock.now, "levels": {},
            "rises": [[h.clock.now, 6.0]],
        }
        state_file = h.switcher.backup_dir / "autoswitch_state.json"
        state_file.write_text(json.dumps({"schemaVersion": 1, "burn": burn}))
        state = tui_data.read_engine_state(h.switcher.backup_dir)
        if dry_run:
            h.engine = h._make_engine(dry_run=True)
        written = state_file.read_bytes()
        outcome = h.tick_with_usage(fleet)
        assert (outcome is TickOutcome.SWITCHED) is (lands_on == 2)
        if dry_run:
            assert state_file.read_bytes() == written
        else:
            assert h.active_number() == lands_on, outcome
        snap = AccountsSnapshot(
            accounts=[
                make_account(
                    num, active=num == "1",
                    entry=UsageEntry(last_good=value, fetched_at=time.time(), age_s=0.0),
                )
                for num, value in fleet.items()
            ],
            active_number="1", taken_at=0.0,
        )
        ordered, axis, *_ = tui_data.rank_switch_candidates(
            snap, AutoSwitchSettings(strategy="dynamic"), time.time(), "1", state=state
        )
        assert axis.startswith("expiring window") is (lands_on == 2), (ordered, axis)
        if lands_on == 2:
            assert ordered[0] == "2", ordered

    @pytest.mark.asyncio
    async def test_the_engine_log_states_the_plan_of_a_held_primary_without_a_turn(
        self, temp_home, tmp_path, fake_engine
    ):
        from claude_swap.autoswitch import NoSwitchEvent
        from tests.test_autoswitch import EngineHarness
        from textual.widgets import RichLog

        h = EngineHarness(temp_home, strategy="dynamic")
        h.clock.now = time.time()
        for num in (1, 2, 3):
            h.seed(num, f"user{num}@example.com")
        h.make_live("user1@example.com", 1)
        h.tick_with_usage({
            str(num): {
                "five_hour": {"pct": 10.0},
                "seven_day": {"pct": 40.0, "resets_at": _iso_in(num * 86400)},
            }
            for num in (1, 2, 3)
        })
        hold = next(e for e in h.events if isinstance(e, NoSwitchEvent))
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(200, 40)) as pilot:
            await push_auto(app)
            app.screen._on_engine_event(hold)
            await pilot.pause()
            shown = " ".join(
                line.text.strip() for line in app.screen.query_one("#event-log", RichLog).lines
            )
            assert "pts to 99%" in shown, shown
            assert "warming" not in shown, shown

    @pytest.mark.parametrize("active_pct", [50.0, 96.0])
    def test_priority_consume_first_lists_tier_first_then_the_soonest_reset(
        self, temp_home, active_pct
    ):
        """The active is below its line (a priority move off a healthy
        account) or over it (a proactive one); either way the order is tier,
        then weekly reset, and an account over its own line is never listed
        however high its tier."""
        def w(pct, days):
            return {
                "five_hour": {"pct": pct},
                "seven_day": {"pct": 10.0, "resets_at": _iso_in(days * 86400)},
            }

        fleet = {
            "1": w(active_pct, 9),   # tier 0
            "2": w(95.0, 1),         # tier 100, but over its line
            "3": w(20.0, 2),         # tier 100
            "4": w(10.0, 1 / 24),    # tier 50, the soonest reset of all
            "5": w(20.0, 1),         # tier 100, ahead of 3 on reset
        }
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, fleet, tiers={"2": 100, "3": 100, "4": 50, "5": 100},
            strategy="priority-consume-first", threshold=90.0,
            cooldown_seconds=0.0,
        )
        assert engine_pick == "5"
        assert ordered == ["5", "3", "4"], ordered
        assert "Next best (highest tier, then soonest reset)" in rendered, rendered
        positions = [rendered.index(f"user{n}@example.com") for n in ordered]
        assert positions == sorted(positions), rendered

    @pytest.mark.parametrize("strategy", ["best", "consume-first"])
    def test_a_fleet_entirely_over_its_lines_lists_the_most_room_first(
        self, temp_home, strategy
    ):
        """Every account is past the 90 line, so the engine ranks by room
        and holds the move to a capped margin (6 points against the
        active's 3): #2 holds 8, #3 holds 7 and returns sooner, and #4
        holds 4, returns soonest of all and misses the
        margin."""
        def w(pct, secs):
            return {
                "five_hour": {"pct": pct, "resets_at": _iso_in(secs)},
                "seven_day": {"pct": 10.0},
            }

        fleet = {
            "1": w(97.0, 4 * 3600),
            "2": w(92.0, 900),
            "3": w(93.0, 600),
            "4": w(96.0, 300),
        }
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, fleet, strategy=strategy, threshold=90.0,
        )
        assert engine_pick == "2"
        assert ordered == ["2", "3"], ordered
        assert "Next best (most headroom)" in rendered, rendered

    @pytest.mark.parametrize(
        "strategy, active_five, cand_five, pick, legend",
        [
            ("consume-first", 96.0, (85.0, 10.0), "3", ROOM_THEN_RESET),
            ("weekly-first", 96.0, (85.0, 10.0), "3", ROOM_THEN_RESET),
            ("consume-first", 100.0, (85.0, 10.0), "3", ROOM_THEN_RESET),
            ("consume-first", 96.0, (85.0, 85.0), "2", "Next best (soonest reset)"),
            ("weekly-first", 96.0, (85.0, 85.0), "2", "Next best (soonest reset)"),
        ],
        ids=[
            "consume-first-forced", "weekly-first-forced", "consume-first-at-limit",
            "consume-first-uniform-tight", "weekly-first-uniform-tight",
        ],
    )
    def test_the_legend_names_room_when_room_decided_the_winner(
        self, temp_home, strategy, active_five, cand_five, pick, legend
    ):
        """#2 resets soonest but holds 5 points under its 90 line, under the
        10-point margin; #3 resets later and holds room. A move forced by the
        active's line (96%, or 100% for the at-limit escape) puts room ahead of
        the reset, so the tick lands on #3 and the legend must not claim the
        reset ordered them. With #3 tight too only the reset is left, and the
        legend says that."""
        def w(five, days):
            return {
                "five_hour": {"pct": five},
                "seven_day": {"pct": 10.0, "resets_at": _iso_in(days * 86400)},
            }

        fleet = {"1": w(active_five, 9), "2": w(cand_five[0], 1), "3": w(cand_five[1], 5)}
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, fleet, strategy=strategy, threshold=90.0, cooldown_seconds=0.0,
            now=time.time(),
        )
        assert engine_pick == pick, engine_pick
        assert ordered[0] == engine_pick, (ordered, engine_pick)
        assert legend in rendered, rendered

    @pytest.mark.parametrize("strategy", ["best", "consume-first", "dynamic"])
    def test_a_capped_peer_with_the_most_room_is_not_the_top_pick(
        self, temp_home, strategy
    ):
        """#2 holds the most room (48 points against 40) but its 7d reading
        is past its weekly cap, which the engine vetoes before ranking: the
        tick lands on #3, and so must the panel's order, which every screen
        (`ordered_accounts`) reads."""
        def w(pct5, pct7):
            return {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}}

        fleet = {"1": w(98.0, 10.0), "2": w(5.0, 52.0), "3": w(60.0, 10.0)}
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, fleet, caps={"2": 50.0}, strategy=strategy, threshold=90.0,
            cooldown_seconds=0.0,
        )
        assert engine_pick == "3"
        assert ordered == ["3"], ordered

    @pytest.mark.parametrize("strategy", ["best", "consume-first", "priority-consume-first"])
    def test_a_capped_active_below_its_line_is_left_at_once(self, temp_home, strategy):
        """The active reads 20% on 5h but 60% on 7d against a cap of 50: the
        engine leaves it now (`weekly-capped`), so the panel previews the move
        instead of "not previewed (active below threshold)"."""
        def w(pct5, pct7):
            return {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}}

        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, {"1": w(20.0, 60.0), "2": w(10.0, 10.0)},
            caps={"1": 50.0}, strategy=strategy, threshold=90.0,
            cooldown_seconds=0.0,
        )
        assert engine_pick == "2"
        assert ordered == ["2"], ordered
        assert "not previewed" not in rendered, rendered

    def test_a_peer_under_a_cap_does_not_stop_a_spent_peer_being_admitted(
        self, temp_home
    ):
        """The capped active asks no recovery margin of a spent peer when
        every peer the engine counts is over its lines. #3 is capped, so the
        engine does not count it: #2 (spent) is the only candidate and is
        taken. Counting #3 (under its lines) would refuse #2 "at its limit"."""
        def w(pct5, pct7):
            return {"five_hour": {"pct": pct5}, "seven_day": {"pct": pct7}}

        engine_pick, ordered, _rendered = self._tick_and_panel(
            temp_home, {"1": w(20.0, 60.0), "2": w(100.0, 10.0), "3": w(10.0, 55.0)},
            caps={"1": 50.0, "3": 50.0}, strategy="best", threshold=90.0,
            cooldown_seconds=0.0,
        )
        assert engine_pick == "2"
        assert ordered == ["2"], ordered

    def test_a_fleet_of_capped_peers_reads_no_candidate_qualifies(self):
        """Only #2 is ranked and it is capped: the engine finds no candidate,
        so the panel says so rather than offering a top row."""
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(96.0, 10.0)),
                make_account(
                    2, entry=make_entry(5.0, 52.0), policy=AccountPolicy(weekly_cap=50.0)
                ),
            ],
            active_number="1", taken_at=0.0,
        )
        ordered, *_ = tui_data.rank_switch_candidates(snap, settings, time.time(), "1")
        assert ordered == [], ordered
        text = _autoview_text(snap, "1", settings)
        assert "no candidate qualifies" in text and "Next best (" not in text, text
        row = next(ln for ln in text.splitlines() if "user2@example.com" in ln)
        assert "capped" in row and "not a candidate" not in row, row

    def test_a_quarantined_peer_is_no_candidate_though_its_usage_reads_clean(self):
        """The tick drops every slot in `state["quarantine"]` (`_peers_on`), the
        identity-conflict kind carrying no `USAGE_RELOGIN_REQUIRED` sentinel: #2
        has headroom and reads clean, yet the panel offers no top row for it."""
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(96.0, 10.0)),
                make_account(2, entry=make_entry(5.0, 10.0)),
            ],
            active_number="1", taken_at=0.0,
        )
        state = {"quarantine": {"2": {"email": "user2@example.com"}}}
        ordered, *_ = tui_data.rank_switch_candidates(
            snap, settings, time.time(), "1", state=state
        )
        assert ordered == [], ordered
        text = _autoview_text(snap, "1", settings, state=state)
        assert "no candidate qualifies" in text and "Next best (" not in text, text

    def test_a_capped_peer_takes_the_same_place_on_both_screens(self):
        """#2 is capped and its 7d window resets in 1h; #3 is refused (95%
        against the 90 line) and its 7d resets in 3 days. Neither is a target,
        so both screens list them by that reset, #2 first."""
        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        capped = UsageEntry(
            last_good={
                "five_hour": {"pct": 5.0, "resets_at": _iso_in(7200)},
                "seven_day": {"pct": 52.0, "resets_at": _iso_in(3600)},
            },
            fetched_at=time.time(), age_s=0.0,
        )
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(96.0, 10.0)),
                make_account(2, entry=capped, policy=AccountPolicy(weekly_cap=50.0)),
                make_account(3, entry=make_entry(95.0, 10.0)),
            ],
            active_number="1", taken_at=0.0,
        )
        order = tui_data.ordered_accounts(snap, settings, time.time())
        assert order == ["1", "2", "3"], order
        assert order[1:] == _autoview_order(snap, "1", settings)

    @pytest.mark.parametrize(
        "active_resets_in, trigger",
        [(20 * 3600, "dynamic-healthy"), (6 * 86400, "proactive")],
        ids=["primary", "partner"],
    )
    def test_an_active_at_97_is_walled_unless_it_is_the_primary(
        self, active_resets_in, trigger
    ):
        """The soonest reset is spent to 99%, so the panel's trigger for an active
        at 97% (5h) reads healthy while it is that account, as the tick does."""
        def entry(five, secs):
            return UsageEntry(
                last_good={
                    "five_hour": {"pct": five},
                    "seven_day": {"pct": 10.0, "resets_at": _iso_in(secs)},
                },
                fetched_at=time.time(), age_s=0.0,
            )

        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=entry(97.0, active_resets_in)),
                make_account(2, entry=entry(10.0, 2 * 86400)),
            ],
            active_number="1", taken_at=0.0,
        )
        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        got = tui_data.rank_switch_candidates(snap, settings, time.time(), "1")
        assert got[2] == trigger, got

    @staticmethod
    def _plan_snap(active_resets_in):
        def entry(five, seven, secs):
            return UsageEntry(
                last_good={
                    "five_hour": {"pct": five},
                    "seven_day": {"pct": seven, "resets_at": _iso_in(secs)},
                },
                fetched_at=time.time(), age_s=0.0,
            )

        return AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=entry(10.0, 40.0, active_resets_in)),
                make_account(2, entry=entry(10.0, 20.0, 2 * 86400)),
                make_account(3, entry=entry(10.0, 25.0, 3 * 86400)),
            ],
            active_number="1", taken_at=0.0,
        )

    @pytest.mark.parametrize(
        "active_resets_in", [20 * 3600, 6 * 86400],
        ids=["the-active-is-the-primary", "a-partner-is-the-primary"],
    )
    def test_dynamic_prints_no_plan_line(self, active_resets_in):
        """The engine's hold line (`_plan_note`: points to 99%, share of turns) stays
        in its decisions log; the panel never prints it."""
        now = time.time()
        rendered = _autoview_text(
            self._plan_snap(active_resets_in), "1",
            AutoSwitchSettings(strategy="dynamic", threshold=90.0),
            {"2": now - 3000, "3": now - 100},
        )
        assert rendered.startswith("Next best"), rendered
        for text in ("pts to", "of turns"):
            assert text not in rendered, rendered

    def test_a_capped_api_key_peer_is_not_the_last_resort(self):
        """The engine drops a capped peer before it splits the rest by kind,
        so a capped API-key slot is no last resort either."""
        settings = AutoSwitchSettings(
            strategy="best", threshold=90.0, include_api_key_accounts=True
        )
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(96.0, 10.0)),
                make_account(
                    2, kind="api_key", entry=make_entry(5.0, 52.0),
                    policy=AccountPolicy(weekly_cap=50.0),
                ),
            ],
            active_number="1", taken_at=0.0,
        )
        ordered, *_ = tui_data.rank_switch_candidates(snap, settings, time.time(), "1")
        assert ordered == [], ordered

    @pytest.mark.parametrize(
        "five, resets, pick, header",
        [
            (97.0, True, "2", f"expiring window, then {COLD_PARTITION_KEY}"),
            (10.0, True, "2", f"expiring window, then {ROOM_KEY}"),
            (99.0, False, "3", COLD_PARTITION_KEY),
        ],
        ids=["walled-primary", "healthy-primary", "walled-no-reset-known"],
    )
    def test_dynamic_lists_the_account_the_tick_lands_on_first_and_names_its_key(
        self, temp_home, five, resets, pick, header
    ):
        """Account 2 (7d 40%, a reset 20 h out) is the soonest reset, the primary, so
        it is pulled ahead of 3 (98 points of room), which the most-room key alone
        ranks first. The tick lands on 2, and the panel's order and header are the
        tick's, never "(soonest reset)". With no reset known there is no primary."""
        def w(five_pct, seven_pct, secs):
            seven = {"pct": seven_pct}
            if resets:
                seven["resets_at"] = _iso_in(secs)
            return {"five_hour": {"pct": five_pct}, "seven_day": seven}

        fleet = {
            "1": w(five, 10.0, 6 * 86400),
            "2": w(10.0, 40.0, 20 * 3600),
            "3": w(10.0, 2.0, 6 * 86400),
            "4": w(100.0, 1.0, 6 * 86400),
        }
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, fleet, strategy="dynamic", threshold=90.0, cooldown_seconds=0.0,
            now=time.time(),
        )
        assert engine_pick == pick
        assert ordered == [pick, "3" if pick == "2" else "2"], ordered
        assert f"Next best ({header})" in rendered, rendered

    def test_a_healthy_active_lists_the_account_the_tick_rotates_to_first(self, temp_home):
        """Nothing expires (no 7d reset anywhere) and the active has spent its
        20-point step. The percent step ranks warm and cold together, most room
        first: the tick lands on cold 3 (90) over warm 2 (60), and the panel
        lists 3 first under a key that does not put warm first."""
        def w(five, seven):
            return {"five_hour": {"pct": five}, "seven_day": {"pct": seven}}

        now = time.time()
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, {"1": w(20.0, 20.0), "2": w(5.0, 40.0), "3": w(5.0, 10.0)},
            strategy="dynamic", threshold=90.0, cooldown_seconds=0.0, now=now,
            state={
                "lastActiveAt": {"1": now - 700, "2": now - 1200},
                "alternation": {
                    "account": "1", "since": now - 700, "anchor": 20.0, "rise": 20.0,
                    "ran": True,
                },
            },
        )
        assert engine_pick == "3"
        assert ordered == ["3", "2"], ordered
        assert f"Next best ({ROOM_KEY})" in rendered, rendered

    def test_a_walled_active_lists_the_accounts_in_the_order_it_escapes_by(self, temp_home):
        """Active 1 is walled on Fable (100%) while its 5h/7d read healthy, and
        every peer is Fable-walled too. With no 7d reset reported there is no
        primary, so the walled escape takes whichever recovers soonest (3, back
        in 1h) over the roomier 2 (back in 5h), which the step's most-room key
        would list first."""
        def u(seven, fable_secs):
            return {
                "five_hour": {"pct": 0.0},
                "seven_day": {"pct": seven},
                "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso_in(fable_secs)}],
            }

        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, {"1": u(95.0, 4 * 3600), "2": u(40.0, 5 * 3600), "3": u(70.0, 3600)},
            strategy="dynamic", threshold=90.0, model="Fable", cooldown_seconds=0.0,
            now=time.time(),
        )
        assert engine_pick == "3"
        assert ordered == ["3", "2"], ordered
        assert f"Next best ({ESCAPE_KEY})" in rendered, rendered

    def test_a_walled_active_with_no_escape_lists_the_rotation_order(self, temp_home):
        """Active 1 is walled on Fable but its own 5h/7d room (80) clears the
        cold cost, so there is no blackout to escape: the escape admits nobody
        and the tick rotates by the step, most room first. 3 (80 room, back in
        5h) goes ahead of 2 (60, back in 1h), which the escape would list first;
        the header is the rotation's. No 7d reset is reported, so there is no
        primary."""
        def u(seven, fable_secs):
            return {
                "five_hour": {"pct": 20.0},
                "seven_day": {"pct": seven},
                "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso_in(fable_secs)}],
            }

        now = time.time()
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, {"1": u(20.0, 4 * 3600), "2": u(40.0, 3600), "3": u(10.0, 5 * 3600)},
            strategy="dynamic", threshold=90.0, model="Fable", cooldown_seconds=0.0, now=now,
            state={
                "lastActiveAt": {"1": now - 700},
                "alternation": {
                    "account": "1", "since": now - 700, "anchor": 20.0, "rise": 20.0,
                    "ran": True,
                },
            },
        )
        assert engine_pick == "3"
        assert ordered == ["3", "2"], ordered
        assert f"Next best ({ROOM_KEY})" in rendered, rendered

    def test_a_walled_active_lists_only_the_accounts_the_escape_admits(self, temp_home):
        """Every account is over the 40 line on Fable, the active's at 100. Warm 2
        holds 50 and is back in 5h; cold 3 holds 15, under its cost of 20, and
        is back in 1h. A qualified warm partner exists, so the escape refuses
        3 whatever its recovery: the tick takes 2 and the panel lists only 2."""
        def u(fable, fable_secs):
            return {
                "five_hour": {"pct": 10.0},
                "seven_day": {"pct": 10.0, "resets_at": _iso_in(3 * 86400)},
                "scoped": [{"name": "Fable", "pct": fable, "resets_at": _iso_in(fable_secs)}],
            }

        now = time.time()
        engine_pick, ordered, rendered = self._tick_and_panel(
            temp_home, {"1": u(100.0, 4 * 3600), "2": u(50.0, 5 * 3600), "3": u(85.0, 3600)},
            strategy="dynamic", threshold=40.0, model="Fable", cooldown_seconds=0.0, now=now,
            state={"lastActiveAt": {"2": now - 100}},
        )
        assert engine_pick == "2"
        assert ordered == ["2"], ordered
        assert f"Next best ({ESCAPE_KEY})" in rendered, rendered

    def test_rows_that_are_not_candidates_follow_every_candidate_soonest_7d_reset_first(self):
        """A capped, a disabled, a spend-only, an unreadable and an at-the-line
        row are never a target. They list behind the candidate in the order
        their 7d windows reset (unknown last), not in the fixed order of what
        kept them out, and `ordered_accounts` lists them the same way; a slot
        with no stored login trails them all."""
        def w(days):
            return UsageEntry(
                last_good={
                    "five_hour": {"pct": 5.0},
                    "seven_day": {"pct": 52.0, "resets_at": _iso_in(days * 86400)},
                },
                fetched_at=time.time(), age_s=0.0,
            )

        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(20.0, 10.0)),
                make_account(2, entry=make_entry(10.0, 10.0)),
                make_account(3, entry=w(5), policy=AccountPolicy(weekly_cap=50.0)),
                make_account(4, entry=w(2), disabled=True),
                make_account(5, entry=make_entry(None, None, spend={
                    "used": 1.0, "limit": 5.0, "pct": 20.0, "currency": "USD",
                })),
                make_account(6, entry=make_entry(sentinel="token expired")),
                make_account(7, entry=w(3), disabled=True),
                make_account(8, entry=UsageEntry(
                    last_good={
                        "five_hour": {"pct": 98.0, "resets_at": _iso_in(3600)},
                        "seven_day": {"pct": 10.0, "resets_at": _iso_in(4 * 86400)},
                    },
                    fetched_at=time.time(), age_s=0.0,
                )),
                make_account(9, switchable=False),
            ],
            active_number="1", taken_at=0.0,
        )
        order = _autoview_order(snap, "1", settings)
        assert order == ["2", "4", "7", "8", "3", "5", "6", "9"], order
        assert tui_data.ordered_accounts(snap, settings, time.time())[1:] == order


class TestPanelReadsABlindActiveAsTheTickDoes:
    """A 429 on the active's usage refresh with its last reading older than
    STALE_OK_S is `_active_reading_blind`: the store still serves that reading,
    but the tick counts toward leaving (`active-usage-stale`) and moves only to
    a peer it has read. The panel asks the same predicate, so it claims no list
    from a reading the tick will not act on, and it prices the fleet on the
    peers the tick keeps (`healthy_peers`), never on the account left blind and
    not read since: one fleet names one primary."""

    @staticmethod
    def _fleet(temp_home, accounts=3, **settings):
        """``accounts`` seeded accounts, 1 active, on a clock at the wall time."""
        from tests.test_autoswitch import EngineHarness

        h = EngineHarness(temp_home, **settings)
        for n in range(1, accounts + 1):
            h.seed(n, f"user{n}@example.com")
        h.make_live("user1@example.com", 1)
        h.clock.now = time.time()
        return h

    @staticmethod
    def _win(five, seven=10.0, reset_s=None):
        window = {"pct": seven}
        if reset_s is not None:
            window["resets_at"] = _iso_in(reset_s)
        return {"five_hour": {"pct": five}, "seven_day": window}

    @staticmethod
    def _blind(value, now):
        from tests.test_autoswitch import TestActiveStaleLanding

        return TestActiveStaleLanding._blind(value, now)

    @staticmethod
    def _tick_and_panel(h, entries):
        """Tick ``h``'s engine on ``entries`` (account 1 active); return the
        snapshot, the state file as the tick read it and the panel's ranking of
        the same entries."""
        state = tui_data.read_engine_state(h.switcher.backup_dir)
        h.tick_with_entries(entries)
        snap = AccountsSnapshot(
            accounts=[
                make_account(n, active=n == "1", entry=e) for n, e in entries.items()
            ],
            active_number="1",
            taken_at=0.0,
        )
        ranking = tui_data.rank_switch_candidates(
            snap, h.settings, h.clock.now, "1", state=state
        )
        return snap, state, ranking

    @staticmethod
    def _holds(h):
        return [e.reason for e in h.events if isinstance(e, NoSwitchEvent)]

    @pytest.mark.parametrize("strategy", ["best", "consume-first", "dynamic"])
    def test_a_blind_active_below_its_lines_is_not_previewed(self, temp_home, strategy):
        """Its stored 50% is a lower bound, so the tick holds `active-usage-stale`.
        A panel ranking on that reading would list peers (or say "not previewed
        (active below threshold)") for a move the tick does not make."""
        h = self._fleet(temp_home, strategy=strategy)
        now = h.clock.now
        entries = {
            "1": self._blind(self._win(50.0), now),
            "2": _entry_for(self._win(10.0), now),
            "3": _entry_for(self._win(20.0), now),
        }
        snap, state, (ordered, _axis, trigger, unmodeled) = self._tick_and_panel(h, entries)
        assert self._holds(h) == ["active-usage-stale"]
        assert (trigger, ordered, unmodeled) == ("active-stale", [], True)
        rendered = _autoview_text(snap, "1", h.settings, state=state)
        assert "not previewed (active status stale)" in rendered, rendered

    @pytest.mark.parametrize(
        ("strategy", "frozen"), [("best", 95.0), ("dynamic", 99.5)],
        ids=["over-its-line", "at-its-wall"],
    )
    def test_a_blind_active_at_a_line_is_ranked_and_the_tick_lands_on_the_top_row(
        self, temp_home, strategy, frozen
    ):
        """A lower bound can show a line reached: the tick acts on it at once,
        and the panel lists the peers it would take, best first."""
        h = self._fleet(temp_home, strategy=strategy)
        now = h.clock.now
        entries = {
            "1": self._blind(self._win(frozen), now),
            "2": _entry_for(self._win(10.0), now),
            "3": _entry_for(self._win(40.0), now),
        }
        _snap, _state, (ordered, _axis, trigger, _unmodeled) = self._tick_and_panel(h, entries)
        assert trigger == "proactive"
        assert ordered and str(h.active_number()) == ordered[0]

    @pytest.mark.parametrize(
        ("own_reset_s", "peer_reset_s", "holds"),
        [
            (7200.0, 5 * 86400.0, True),    # the primary: left at 99, not at 97
            (6 * 86400.0, 7200.0, False),   # a peer is the primary: left at 97
        ],
        ids=["the-primary", "not-the-primary"],
    )
    def test_a_blind_dynamic_active_at_98_waits_only_as_the_primary(
        self, temp_home, own_reset_s, peer_reset_s, holds
    ):
        """98% reads 2 points of room: inside the 3-point wall of an ordinary
        active, outside the 1-point wall of the primary, whose 7d resets first."""
        h = self._fleet(temp_home, strategy="dynamic")
        now = h.clock.now
        entries = {
            "1": self._blind(self._win(10.0, 98.0, own_reset_s), now),
            "2": _entry_for(self._win(10.0, 10.0, peer_reset_s), now),
            "3": _entry_for(self._win(20.0, 20.0, 6 * 86400.0), now),
        }
        _snap, _state, (ordered, _axis, trigger, _unmodeled) = self._tick_and_panel(h, entries)
        if holds:
            assert self._holds(h) == ["active-usage-stale"]
            assert (trigger, ordered) == ("active-stale", [])
        else:
            assert trigger == "proactive"
            assert ordered and str(h.active_number()) == ordered[0]

    def test_every_trigger_the_tick_assigns_is_one_the_panel_classifies(self):
        """A trigger the tick assigns and the panel does not classify previews the wrong
        state. An upstream merge that adds one fails here: teach
        `rank_switch_candidates`, or list it with the panel state it reads as."""
        import inspect

        from claude_swap.autoswitch import AutoSwitchEngine

        ticked = set(re.findall(r'\btrigger = "([a-z-]+)"', inspect.getsource(AutoSwitchEngine._tick_inner)))
        classified = set(re.findall(r'return "([a-z-]+)"', inspect.getsource(tui_data.rank_switch_candidates)))
        # `alternation` is the move a `dynamic-healthy` ranking makes, `failover` what
        # the panel reads as `unreadable-active`: the panel ranks from the state.
        assert ticked - {"alternation", "failover"} <= classified, ticked - classified

    @pytest.mark.parametrize("strategy", ["dynamic", "best"])
    def test_an_active_at_its_wall_takes_the_account_left_blind_when_it_has_the_most_room(
        self, temp_home, strategy
    ):
        """The filter is for a healthy active's own moves (the walk, the rotation).
        At the wall the tick's pool is whole, and an account with room beats a
        spent one: 1 at 98% goes to 2, left under `active-stale` but roomiest, and
        the panel's top row is the same 2 (`proactive` keeps `oauth_candidates`)."""
        from tests.test_autoswitch import _left_blind_state

        h = self._fleet(temp_home, strategy=strategy)
        _left_blind_state(h, left=2, landed_on=1)
        h.engine = h._make_engine()
        now = h.clock.now
        entries = {
            "1": _entry_for(self._win(98.0, 98.0), now),
            "2": self._blind(self._win(10.0), now),
            "3": _entry_for(self._win(40.0), now),
        }
        _snap, _state, (ordered, _axis, trigger, _unmodeled) = self._tick_and_panel(h, entries)
        assert trigger == "proactive"
        assert (str(h.active_number()), ordered[0]) == ("2", "2"), ordered

    def test_the_account_left_blind_is_not_the_panels_primary(self, temp_home):
        """2 resets in 2 h with room, and was left under `active-stale`: its 87%
        is the reading nobody trusted, so the tick prices the fleet without it and
        moves to 3 (`TestAnExpiringWindowPullsTheSwitch`). Every screen lists 3
        first; pricing 2 in would put it first as the expiring window."""
        from tests.test_autoswitch import (
            TestAnExpiringWindowPullsTheSwitch,
            _left_blind_state,
            _xw_harness,
        )

        h = _xw_harness(temp_home)
        _left_blind_state(h, left=2, landed_on=1)
        usage = TestAnExpiringWindowPullsTheSwitch._fleet(h)
        now = h.clock.now
        entries = {n: _entry_for(v, now) for n, v in usage.items()}
        entries["2"] = self._blind(usage["2"], now)
        h.engine = h._make_engine()
        reasons: dict = {}
        state = tui_data.read_engine_state(h.switcher.backup_dir)
        h.tick_with_entries(entries)
        assert h.active_number() == 3
        snap = AccountsSnapshot(
            accounts=[make_account(n, active=n == "1", entry=e) for n, e in entries.items()],
            active_number="1",
            taken_at=0.0,
        )
        ordered, *_ = tui_data.rank_switch_candidates(
            snap, h.settings, now, "1", reasons_out=reasons, state=state
        )
        assert ordered == ["3"], ordered
        assert tui_data.ordered_accounts(snap, h.settings, now, state=state)[1] == "3"
        assert "not read since" in reasons["2"], reasons


@pytest.mark.asyncio
class TestSharedAccountOrder:
    """Dashboard/Switch/Watch render `ordered_accounts`; Remove/Disable keep slot order."""

    @pytest.mark.usefixtures("quick_pilot")
    async def test_opening_the_auto_view_resyncs_auto_settings(self, tmp_path, fake_engine):
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        (tmp_path / "settings.json").write_text(
            json.dumps({"schemaVersion": 1, "autoswitch": {"strategy": "best"}})
        )
        async with app.run_test(size=(100, 40)):
            assert app.auto_settings.strategy == "consume-first"  # stale copy
            await push_auto(app)
            assert app.auto_settings.strategy == "best"

    @pytest.mark.usefixtures("quick_pilot")
    async def test_listing_screens_read_a_tick_that_lands_while_they_render(
        self, tmp_path, monkeypatch
    ):
        """A burn record ticked as the state file is read holds the primary on the
        active, so the warm 3 lists before the sooner cold 2."""
        from textual.widgets import ListView

        from claude_swap.tui.dashboard import SwitchScreen
        from claude_swap.tui.widgets import AccountItem, AccountsPanel

        def account(num, seven, days, active=False):
            usage = {
                "five_hour": {"pct": 10.0},
                "seven_day": {"pct": seven, "resets_at": _iso_in(days * 86400)},
            }
            entry = UsageEntry(last_good=usage, fetched_at=time.time(), age_s=0.0)
            return make_account(num, active=active, entry=entry)

        (tmp_path / "settings.json").write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"strategy": "dynamic", "alternationChunkPct": 0},
        }))
        read = tui_data.read_engine_state

        def read_after_a_tick(backup_dir):
            now = time.time()
            burn = {
                "since": now - 3 * 3600, "at": now, "levels": {},
                "rises": [[now, 6.0]],
            }
            return {**read(backup_dir), "burn": burn, "lastActiveAt": {"3": now - 1200}}

        monkeypatch.setattr(tui_data, "read_engine_state", read_after_a_tick)
        # The panel's minis keep slot order in its text, so its own order is read.
        orders: list[list[str]] = []
        rank = tui_data.ordered_accounts

        def recorded(*args, **kwargs):
            orders.append(rank(*args, **kwargs))
            return orders[-1]

        monkeypatch.setattr(tui_data, "ordered_accounts", recorded)
        accounts = [
            account(1, 32.0, 6, active=True), account(2, 60.0, 5),
            account(3, 10.0, 6.5),
        ]
        app = make_app(FakeSwitcher(accounts, tmp_path))
        async with app.run_test(size=(100, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.screen.query_one(AccountsPanel).render()
            assert orders[-1] == ["1", "3", "2"]
            screen = SwitchScreen()
            await app.push_screen(screen)
            await pilot.pause()
            listview = screen.query_one("#accounts", ListView)
            numbers = [item.number for item in listview.query(AccountItem)]
            assert numbers == ["1", "3", "2"]

    @pytest.mark.usefixtures("quick_pilot")
    async def test_every_listing_screen_follows_the_shared_order(self, tmp_path):
        """A state file on disk, so the reference order below actually
        depends on `last_active_at` (`dynamic`, the warm-partner fixture)
        -- a fixture with no state file passes even when a surface skips
        the read entirely, since `last_active_at={}` and `{}` agree."""
        from textual.widgets import ListView

        from claude_swap.tui.dashboard import SwitchScreen, WatchScreen
        from claude_swap.tui.widgets import AccountItem, AccountsPanel

        (tmp_path / "settings.json").write_text(
            json.dumps({"schemaVersion": 1, "autoswitch": {
                "strategy": "dynamic", "alternationChunkPct": 0,
            }})
        )
        (tmp_path / "autoswitch_state.json").write_text(json.dumps({
            "lastActiveAt": {"2": time.time() - 20 * 60},
        }))
        fake = FakeSwitcher(_warm_fixture_accounts(), tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await app.workers.wait_for_complete()
            order = tui_data.ordered_accounts(
                fake.accounts_snapshot(), app.auto_settings, time.time(),
                state=tui_data.read_engine_state(tmp_path),
            )
            assert order[1:] == ["2", "3"], order  # warm outranks sooner cold
            panel = app.screen.query_one(AccountsPanel).render().plain
            positions = [panel.index(f"user{n}@example.com") for n in order]
            assert positions == sorted(positions)
            for screen in (SwitchScreen(), WatchScreen()):  # one mount, pushed in turn
                await app.push_screen(screen)
                await pilot.pause()
                listview = screen.query_one("#accounts", ListView)
                numbers = [item.number for item in listview.query(AccountItem)]
                assert numbers == order

    @pytest.mark.usefixtures("quick_pilot")
    async def test_remove_and_disable_menus_keep_slot_order_and_say_so(
        self, tmp_path
    ):
        from textual.widgets import ListView, Static

        from claude_swap.tui.widgets import MenuItem

        fake = FakeSwitcher(_order_fixture_accounts(), tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)):
            await app.workers.wait_for_complete()
            screen = app.screen
            menu = screen.query_one("#menu", ListView)
            for menu_id, prefix in (("remove-menu", "remove:"), ("disable-menu", "disable:")):
                assert menu_id in [i.action_id for i in menu.query(MenuItem)]  # listed at the root
                await screen._dispatch(menu_id)  # awaited: the sub-menu is rendered on return
                title = screen.query_one("#menu-title", Static).render().plain
                assert "slot order" in title
                assert "numbers stay put" in title  # states the reason, not just the label
                ids = [
                    item.action_id for item in menu.query(MenuItem)
                    if item.action_id.startswith(prefix)
                ]
                assert ids == [f"{prefix}{n}" for n in ("3", "5", "2", "4", "12")]
                await screen._dispatch("back")

    @pytest.mark.usefixtures("quick_pilot")
    async def test_switch_cursor_follows_the_account_when_order_changes(
        self, tmp_path
    ):
        from textual.widgets import ListView

        from claude_swap.tui.dashboard import SwitchScreen
        from claude_swap.tui.widgets import AccountItem

        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(95.0, 95.0)),
                make_account(2, entry=make_entry(30.0, 30.0)),
                make_account(3, entry=make_entry(5.0, 5.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await app.workers.wait_for_complete()
            await app.push_screen(SwitchScreen())
            listview = app.screen.query_one("#accounts", ListView)

            def numbers() -> list[str]:
                return [item.number for item in listview.query(AccountItem)]

            # "3" (5%) ranks ahead of "2" (30%); _numbers is set once the build,
            # cursor included, is done
            await wait_for(pilot, lambda: app.screen._numbers, ["1", "3", "2"])
            listview.index = 2  # cursor on the worse one, "2"

            swapped = [  # invert the ranking: "2" becomes the better candidate
                dataclasses.replace(a, usage=make_entry(5.0, 5.0))
                if a.number == "2"
                else dataclasses.replace(a, usage=make_entry(30.0, 30.0))
                if a.number == "3"
                else a
                for a in fake._accounts
            ]
            app.snapshot = AccountsSnapshot(
                active_number="1", accounts=tuple(swapped), taken_at=time.time()
            )
            # the row order really flipped, and the cursor followed "2"
            await wait_for(pilot, lambda: (numbers(), listview.index), (["1", "2", "3"], 1))


def fake_calls(app) -> list[tuple]:
    return app.switcher.calls



class _FakeEngine:
    """Stands in for AutoSwitchEngine: records construction, blocks until stop."""

    instances: list["_FakeEngine"] = []

    def __init__(self, switcher, settings, on_event, *, dry_run=False, **kwargs):
        self.settings = settings
        self.on_event = on_event
        self.dry_run = dry_run
        self.stopped = False
        self.applied_thresholds: list[float] = []
        self.applied_strategies: list[str] = []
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

    def apply_strategy(self, strategy: str) -> None:
        self.settings = dataclasses.replace(self.settings, strategy=strategy)
        self.applied_strategies.append(strategy)

    def wake(self) -> None:
        self.wakes += 1


@pytest.fixture
def fake_engine(monkeypatch):
    _FakeEngine.instances = []
    monkeypatch.setattr(
        "claude_swap.tui.autoview.AutoSwitchEngine", _FakeEngine
    )
    return _FakeEngine


class _ContendedFakeEngine:
    """Stands in for AutoSwitchEngine, but ALWAYS starts demoted regardless
    of the requested ``dry_run`` -- simulating a second engine that lost the
    LIVE lock to a holder already running. ``promote()`` then simulates
    ``_retry_live_promotion`` succeeding once the holder exits: flips
    ``dry_run``/``demoted_from_live`` and emits the same event kind
    (``config-warning``) the real method does, with NO further human action
    -- exactly what the contended-start tests pin.
    """

    instances: list["_ContendedFakeEngine"] = []

    def __init__(self, switcher, settings, on_event, *, dry_run=False, **kwargs):
        self.settings = settings
        self.on_event = on_event
        self.dry_run = True                 # always demoted on construction
        self.demoted_from_live = True
        self.stopped = False
        self._stop = threading.Event()
        self._promote_requested = threading.Event()
        _ContendedFakeEngine.instances.append(self)

    def run_loop(self) -> int:
        # `on_event` -- like the real engine's -- must run from THIS worker
        # thread: `_emit_from_thread` reaches it via Textual's
        # `call_from_thread`, which raises RuntimeError (silently swallowed)
        # when called from the app's own thread. `promote()` merely flags
        # the request from the test's thread; the actual emit happens here,
        # matching where the real `_retry_live_promotion` runs.
        self.on_event(NoSwitchEvent(reason="cooldown"))
        while not self._stop.is_set():
            if self._promote_requested.wait(0.05):
                self._promote_requested.clear()
                self.dry_run = False
                self.demoted_from_live = False
                self.on_event(
                    ConfigWarningEvent(
                        message="the LIVE holder released the lock — this "
                                "engine is now LIVE"
                    )
                )
        return 0

    def stop(self) -> None:
        self.stopped = True
        self._stop.set()

    def apply_threshold(self, threshold: float) -> None:
        pass

    def apply_strategy(self, strategy: str) -> None:
        pass

    def wake(self) -> None:
        pass

    def promote(self) -> None:
        self._promote_requested.set()

    def wait_promoted(self, timeout: float = 1.0) -> bool:
        """Block until `run_loop`'s worker thread has flipped `dry_run`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.dry_run:
                return True
            time.sleep(0.01)
        return not self.dry_run


@pytest.fixture
def contended_fake_engine(monkeypatch):
    _ContendedFakeEngine.instances = []
    monkeypatch.setattr(
        "claude_swap.tui.autoview.AutoSwitchEngine", _ContendedFakeEngine
    )
    return _ContendedFakeEngine


@pytest.mark.asyncio
class TestAutoScreen:
    async def _open(self, pilot):
        await settle(pilot)
        await pilot.press("g")
        await pilot.pause()

    async def _push_auto(self, pilot):
        """`_open` without the `g` key press, which `_open`'s own cases prove."""
        from claude_swap.tui.autoview import AutoScreen

        await settle(pilot)
        await pilot.app.push_screen(AutoScreen())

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

    async def test_a_promoted_engine_updates_the_badge(
        self, tmp_path, contended_fake_engine
    ):
        """The engine PROMOTES itself mid-run, with no human action.

        Nothing else re-reads `dry_run` after mount, so without the refresh in
        `_on_engine_event` the badge keeps reading DRY-RUN over an engine that
        is now switching accounts -- worse than the stuck-dry-run it fixes,
        because the display then contradicts what is happening. Deleting that
        one call left the suite green: `contended_fake_engine` was built for
        exactly this and no case used it.
        """
        from textual.widgets import Static

        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._open(pilot)
            engine = contended_fake_engine.instances[0]
            badge = app.screen.query_one("#mode-badge", Static)
            assert badge.has_class("dry"), (
                "premise: the screen did not open demoted, so a later LIVE "
                "badge would prove nothing"
            )

            engine.promote()
            assert engine.wait_promoted(), "premise: the engine never promoted"
            await settle(pilot)

            assert badge.has_class("live"), (
                "the badge still reads DRY-RUN over an engine that is now "
                "LIVE and switching accounts"
            )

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

    @pytest.mark.usefixtures("quick_pilot")
    async def test_strategy_cycle_is_session_only(self, tmp_path, fake_engine):
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            from textual import events

            from claude_swap.tui.autoview import AutoScreen

            await app.push_screen(AutoScreen())
            screen = app.screen
            assert screen._settings.strategy == "consume-first"  # the default
            from textual.widgets import Static

            summary = screen.query_one("#auto-summary", Static)
            assert "consume-first" in summary.render().plain
            # CONTROL: a non-dynamic strategy still shows the configured
            # threshold — without this, the dynamic-strategy assertion below
            # would pass even if "threshold " never printed at all.
            assert "threshold 90%" in summary.render().plain
            # the one real key: it proves the `s` binding reaches the action,
            # posted as the driver posts it (pilot.press and pilot.pause wait
            # for CPU idle); the action is synchronous, so wait for its effect
            # and call the rest of the cycle directly.
            app.post_message(events.Key("s", "s"))
            for _ in range(100):
                await asyncio.sleep(0)
                if screen._settings.strategy == "dynamic":
                    break
            assert screen._settings.strategy == "dynamic"
            engine = fake_engine.instances[0]
            assert engine.applied_strategies == ["dynamic"]
            assert engine.wakes == 1  # a forced tick shows the new strategy
            assert "dynamic (session)" in summary.render().plain
            assert "switch at 97%" in summary.render().plain
            assert app.threshold_pct == 97.0
            # dynamic's configured threshold is not the engine's real bar —
            # at rest (not adjusting) the header must not claim it is.
            assert "threshold" not in summary.render().plain
            # A session OVERRIDE does not outlive the adjust mode: ending it
            # (`enter`) returns to "at rest", where dynamic's header names
            # only the bar in force, never the configured threshold, even
            # though the override still steers ranking underneath.
            screen.action_adjust_threshold()
            assert "threshold 90%" in summary.render().plain  # shown while adjusting
            screen.action_threshold_step(1)
            assert screen._settings.threshold == 91.0
            screen.action_adjust_done()
            assert "threshold" not in summary.render().plain, (
                f"a non-bar threshold leaked at rest under dynamic: "
                f"{summary.render().plain!r}"
            )
            assert "switch at 97%" in summary.render().plain
            screen.action_cycle_strategy()
            assert screen._settings.strategy == "best"
            screen.action_cycle_strategy()
            assert screen._settings.strategy == "consume-first"  # wraps around
            screen.action_cycle_strategy()  # leave a non-default value to revert
            # the override lives in memory only — nothing was persisted
            assert not (tmp_path / "settings.json").exists()
            # the session strategy does not outlive the screen: a fresh open
            # reverts to the file value, same precedent as the threshold.
            await app.pop_screen()
            await app.push_screen(AutoScreen())
            assert app.screen._settings.strategy == "consume-first"

    @pytest.mark.usefixtures("quick_pilot")
    async def test_summary_quotes_the_bar_the_engine_leaves_the_active_at(
        self, tmp_path, fake_engine
    ):
        """Under dynamic the primary is held to 99, not the flat 97: the
        summary reads the poll's `switch_bar`, and drops it on a strategy change
        or a switch."""
        (tmp_path / "settings.json").write_text(json.dumps({
            "schemaVersion": 1, "autoswitch": {"strategy": "dynamic"},
        }))
        fake = FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path)
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            from textual.widgets import Static

            from claude_swap.autoswitch import PollEvent, SwitchEvent
            from claude_swap.tui.autoview import AutoScreen

            await app.push_screen(AutoScreen())
            screen = app.screen
            summary = screen.query_one("#auto-summary", Static)
            assert "switch at 97%" in summary.render().plain  # before any poll
            screen._on_engine_event(PollEvent(
                active=None, headroom={}, threshold=90.0, switch_bar=99.0,
                strategy="dynamic",
            ))
            assert "switch at 99%" in summary.render().plain
            screen.action_adjust_threshold()
            screen.action_threshold_step(1)  # dynamic's bar ignores the threshold
            assert "switch at 99%" in summary.render().plain
            # threshold 97 equals the recomputed bar, not the engine's 99
            screen._set_threshold(97.0)
            screen.action_adjust_done()
            assert "switch at 99%" in summary.render().plain
            screen._on_engine_event(SwitchEvent(
                trigger="proactive", from_ref=None, to_ref=None,
            ))
            assert "99" not in summary.render().plain
            assert "threshold 97%" in summary.render().plain
            # Non-dynamic, no override: the engine's bar IS the threshold, so a
            # step must not leave the previous bar quoted until the next poll.
            screen.action_cycle_strategy()
            assert screen._settings.strategy == "best"
            screen._on_engine_event(PollEvent(
                active=None, headroom={}, threshold=97.0, switch_bar=97.0,
                strategy="best",
            ))
            screen._set_threshold(98.0)
            assert "threshold 98%" in summary.render().plain
            assert "97" not in summary.render().plain, summary.render().plain

    async def test_strategy_cycle_starts_over_from_a_strategy_outside_it(
        self, tmp_path, fake_engine
    ):
        """`priority-consume-first` is a valid configured strategy that the
        session cycle does not offer; a bare `tuple.index` on it raises,
        so `s` starts the cycle over instead."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"strategy": "priority-consume-first"},
        }))
        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            from claude_swap.tui.autoview import AutoScreen

            await app.push_screen(AutoScreen())
            screen = app.screen
            assert screen._settings.strategy == "priority-consume-first"
            screen.action_cycle_strategy()
            assert screen._settings.strategy == "best"

    @pytest.mark.usefixtures("quick_pilot")
    async def test_strategy_cycle_refreshes_a_strategy_gated_footer(
        self, tmp_path, fake_engine
    ):
        from textual import events
        from textual.binding import Binding
        from textual.widgets import Footer
        from textual.widgets._footer import FooterKey

        from claude_swap.tui.autoview import AutoScreen

        class GatedScreen(AutoScreen):
            # no shipped binding gates on strategy; this stands in for one
            BINDINGS = [Binding("c", "probe", "Probe")]

            def check_action(self, action, parameters):
                if action == "probe":
                    return self._settings.strategy == "dynamic"
                return super().check_action(action, parameters)

            def action_probe(self) -> None:
                pass

        fake = FakeSwitcher(
            [make_account(1, active=True), make_account(2)], tmp_path
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 24)) as pilot:
            await app.push_screen(GatedScreen())
            await settle(pilot)

            def footer_keys() -> list[str]:
                footer = app.screen.query_one(Footer)
                return [k.key for k in footer.query(FooterKey)]

            async def footer_shows_c(shown: bool) -> bool:
                # The footer recomposes after the next refresh, which
                # settle() does not wait for; poll it, bounded.
                for _ in range(200):
                    if ("c" in footer_keys()) is shown:
                        return True
                    await pilot.pause()
                return False

            assert await footer_shows_c(False), footer_keys()  # consume-first
            # Keys posted as the driver posts them: the action is synchronous
            # and the footer poll is the wait, so no idle waits.
            app.post_message(events.Key("s", "s"))  # -> dynamic
            assert await footer_shows_c(True), footer_keys()
            assert app.screen._settings.strategy == "dynamic"
            app.post_message(events.Key("s", "s"))  # -> best
            assert await footer_shows_c(False), footer_keys()
            assert app.screen._settings.strategy == "best"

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
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"strategy": "best"},
        }))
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
            assert re.search(r"7d\S*:93% \(line 97%\)", plain), plain
            assert re.search(r"5h\S*:95% \(line 85%\)", plain), plain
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
            assert re.search(r"5h\S*:83% \(line 85%\)", plain), plain
            await pilot.press("t", "right", "right", "right")
            await pilot.pause()
            assert app.screen._settings.threshold == 88.0
            plain = app.screen.query_one("#candidates", Static).render().plain
            assert plain.index("user2@example.com") < plain.index("user3@example.com")
            assert re.search(r"5h\S*:83% \(line 88%\)", plain), plain
            assert re.search(r"7d\S*:93% \(line 97%\)", plain), plain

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
            assert re.search(r"5h\S*:42%", plain), plain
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
            "schemaVersion": 1,
            "autoswitch": {"model": "Fable", "strategy": "best"},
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

    @pytest.mark.usefixtures("quick_pilot")
    async def test_candidates_drop_the_model_gate_when_every_row_is_model_only(
        self, tmp_path, fake_engine
    ):
        """Both candidates' ONLY over-bar window is the pinned model, exactly
        the shape ``_rank_candidates`` (autoswitch.py) retries on 5h/7d alone
        for — but that retry is `dynamic`-only (autoswitch.py:2400): `best`/
        `consume-first` never rank on 5h/7d alone, so under those strategies
        the panel must NOT drop the model gate either, even here. `strategy`
        must be `dynamic` for the panel to take this path at all — ranking on
        the model-gated axis here would name #2 (99% Fable) the worse account
        when its real 5h is #3's better one: the two are on OPPOSITE sides of
        `-Fable, +5h` vs `+Fable, -5h`. Both Fable values sit over the dynamic
        landing bar (97, not the raw 90 threshold), or #2 reads "open"
        on the model axis directly and the model gate never needs to drop."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"model": "Fable", "strategy": "dynamic", "threshold": 90},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(
                    2, entry=make_entry(20.0, 5.0, scoped=[("Fable", 99.0)])
                ),
                make_account(
                    3, entry=make_entry(60.0, 5.0, scoped=[("Fable", 98.0)])
                ),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._push_auto(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            # #2's real 5h (20%) beats #3's (60%): once the model gate drops
            # (neither #2 nor #3 has a 5h/7d window over the bar on its own),
            # #2 must rank first — ranking on the model-gated axis instead
            # would put #3 first (98% Fable < 99% Fable).
            assert plain.index("user2@example.com") < plain.index(
                "user3@example.com"
            )

    @pytest.mark.usefixtures("quick_pilot")
    async def test_candidates_keep_the_model_gate_under_best_even_when_every_row_is_model_only(
        self, tmp_path, fake_engine
    ):
        """The regression this gate exists to stop: both candidates blocked
        ONLY by the pinned model (their 5h/7d are open; only the Fable
        window is over the bar), but `strategy: "best"` — the engine's own
        retry never drops the model set for `best`/`consume-first`
        (autoswitch.py:2400), so the panel must not either: both rows stay
        labelled "Fable-walled", the model-gated block reason, never a
        5h-based ranking (which `dynamic`, not exercised by this fleet,
        would take instead).

        With the active also above the threshold (91% 5h) every account here
        is at/over the bar, so `_rank_candidates_pass`'s `all_above` recovery
        axis applies and admits neither candidate — "next best" must say so
        rather than picking a top row the engine would never reach for."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"model": "Fable", "strategy": "best", "threshold": 90},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(91.0, 20.0)),
                make_account(
                    2, entry=make_entry(20.0, 5.0, scoped=[("Fable", 95.0)])
                ),
                make_account(
                    3, entry=make_entry(60.0, 5.0, scoped=[("Fable", 90.0)])
                ),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await self._push_auto(pilot)
            await settle(pilot)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert "no candidate qualifies" in plain, plain
            assert plain.count("Fable-walled") == 2, (
                f"both rows must stay model-gated, never re-ranked on the "
                f"5h axis `best` never uses: {plain!r}"
            )

    @pytest.mark.usefixtures("quick_pilot")
    async def test_candidates_rank_unconditionally_under_a_disabled_active(
        self, tmp_path, fake_engine
    ):
        """The engine checks `is_account_disabled(current)` FIRST and
        unconditionally, before any headroom reading, and its trigger --
        "disabled-active" -- is in neither gated tuple, so a disabled
        active's own healthy headroom (50%) must never derive "proactive"
        here and gate out a low-headroom candidate the way it would for a
        merely-healthy active. #2's own utilization (96% 5h) is itself over
        the threshold (90) -- excluded by the landing-health gate under
        "proactive" before `best`'s hysteresis margin is ever reached -- but
        a disabled active must still rank it rather than report no
        candidate at all."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"strategy": "best", "threshold": 90},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, disabled=True, entry=make_entry(50.0, 50.0)),
                make_account(2, entry=make_entry(96.0, 5.0)),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)):
            await push_auto(app)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert "no candidate qualifies" not in plain, plain

    @pytest.mark.usefixtures("quick_pilot")
    async def test_candidates_dynamic_retry_ranks_once_the_model_gate_drops(
        self, tmp_path, fake_engine
    ):
        """A single trigger, carried into both the model-gated pass and the
        5h/7d retry, must still let the retry itself land a real ranking --
        this is the case the retry exists for, not merely a case that
        returns empty either way. The active is genuinely spent on BOTH 5h
        and 7d (100%/100%), so widening is a no-op and the trigger
        classifies "at-limit" on either axis; #2 is maxed ONLY on the pinned
        Fable window (100%) with 5h/7d wide open (10%/5%). On the
        model-gated axis #2 reads spent too (headroom 0), which sends the
        pass onto `dynamic`'s own recovery axis; there `dynamic`'s landing
        rule refuses to admit ANY zero-headroom account unconditionally --
        unlike `best`/`consume-first`, which would still take the recovery
        escape -- so the primary pass comes back empty and
        `_model_window_binds_everywhere` sends it to the retry; there, with
        the model dropped, #2's real 5h/7d headroom (90) has nothing to
        exclude it and the retry ranks it.
        """
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"model": "Fable", "strategy": "dynamic", "threshold": 90},
        }))
        fake = FakeSwitcher(
            [
                make_account(1, active=True, entry=make_entry(100.0, 100.0)),
                make_account(
                    2, entry=make_entry(10.0, 5.0, scoped=[("Fable", 100.0)])
                ),
            ],
            tmp_path,
        )
        app = make_app(fake)
        async with app.run_test(size=(100, 40)):
            await push_auto(app)
            from textual.widgets import Static

            plain = app.screen.query_one("#candidates", Static).render().plain
            assert "no candidate qualifies" not in plain, plain

    async def test_candidates_drain_soonest_seven_day_reset_first(
        self, tmp_path, fake_engine
    ):
        """Under the default (consume-first) strategy, `_rank_candidates_pass`
        only ever admits an account whose 7-day reset comes SOONER than the
        active's own -- moving to one that resets LATER would waste nothing
        yet and is not something a consume-first tick would do (it revisits
        the rest on later ticks, once the active's own reset moves). Of six
        peers only "5" resets sooner than the active's 1.75 days out; the
        other four must be named "not a candidate", and -- unranked as they
        are -- still keep the fallback's own soonest-reset order, never the
        account number."""
        import json as _json

        (tmp_path / "settings.json").write_text(_json.dumps({
            "schemaVersion": 1, "autoswitch": {"threshold": 90},
        }))

        def _entry(pct7: float, reset7_s: float, pct5: float | None = None) -> UsageEntry:
            if pct5 is None:
                pct5 = pct7 - 10.0  # seeded below 7d: immaterial to the order
            last_good = {
                "five_hour": {"pct": pct5, "resets_at": _iso_in(7200)},
                "seven_day": {"pct": pct7, "resets_at": _iso_in(reset7_s)},
            }
            return UsageEntry(last_good=last_good, fetched_at=time.time() - 5.0, age_s=5.0)

        fake = FakeSwitcher(
            [
                make_account(  # active: 5h 38% resets 55m, 7d 53% resets 1d18h
                    4, active=True,
                    entry=UsageEntry(
                        last_good={
                            "five_hour": {"pct": 38.0, "resets_at": _iso_in(3300)},
                            "seven_day": {"pct": 53.0, "resets_at": _iso_in(151200)},
                        },
                        fetched_at=time.time() - 5.0, age_s=5.0,
                    ),
                ),
                make_account(6, entry=_entry(37.0, 532800, pct5=0.0)),
                make_account(3, entry=_entry(44.0, 201600)),
                make_account(2, entry=_entry(62.0, 309600)),
                make_account(5, entry=_entry(42.0, 108000)),
                make_account(1, entry=_entry(62.0, 414000)),  # cloud/OAuth slot
                make_account(
                    7, kind="api_key",
                    entry=make_entry(
                        pct5=None, pct7=None,
                        spend={"used": 1.0, "limit": 100.0, "pct": 1.0, "currency": "USD"},
                    ),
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
            positions = [
                plain.index(f"user{n}@example.com")
                for n in ("5", "3", "2", "1", "6", "7")
            ]
            assert positions == sorted(positions), plain
            assert plain.count("not a candidate") == 4, plain


class TestEventText:
    def test_switch_event_styling_and_content(self):
        event = SwitchEvent(
            trigger="proactive",
            from_ref={"number": 1, "email": "a@x.com"},
            to_ref={"number": 2, "email": "b@x.com"},
        )
        from claude_swap.tui.autoview import event_text

        assert event.human() in event_text(event).plain

    def test_a_deliberate_wait_is_not_painted_as_an_exhausted_fleet(self):
        """`_EVENT_ROLES` keys on the KIND, and one kind carries two states.

        `sev_crit` is the fifth surface saying "exhausted" about a hold whose
        own gate proves every candidate was READ and one still holds quota.

        This case builds the event directly, so it cannot witness that gate;
        `test_a_readable_peer_with_room_does_not_excuse_an_unread_one` is the
        one that does.
        """
        from claude_swap.autoswitch import AllExhaustedEvent
        from claude_swap.tui.autoview import event_text

        wait = AllExhaustedEvent(earliest_reset_at=None, deliberate_wait=True)
        real = AllExhaustedEvent(earliest_reset_at=None, deliberate_wait=False)
        styles = lambda e: {str(s.style) for s in event_text(e).spans}
        assert styles(wait) != styles(real), (
            "a deliberate hold is painted exactly like an exhausted fleet: "
            f"{styles(wait)}"
        )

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

    def test_snapshot_carries_an_accounts_own_threshold(
        self, temp_home, mock_claude_config
    ):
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
        switcher.set_account_threshold("2", 85.0)

        snap = switcher.accounts_snapshot(fetch=set())
        assert [acc.policy.threshold for acc in snap.accounts] == [None, 85.0]


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class TestBareInvocation:
    def test_bare_tty_launches_tui(self, monkeypatch, temp_home):
        import claude_swap.cli as cli
        import claude_swap.tui as tui

        launched = {}

        def fake_run(switcher, start="dashboard"):
            launched["switcher"] = switcher
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap"])
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert "switcher" in launched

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

        def fake_run(switcher, start="dashboard"):
            launched["start"] = start
            return 0

        monkeypatch.setattr(sys, "argv", ["cswap", "watch"])
        monkeypatch.setattr(tui, "run", fake_run)
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 0
        assert launched["start"] == "watch"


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



class TestTheAutoFlagIsTheOnlyRouteToLive:
    """`cswap tui --auto` is the one thing that starts a LIVE engine.

    A bare `cswap tui` lands on the dashboard, and reaching the auto view
    from the menu watches without switching — opening a view must never
    begin switching accounts. That the menu route starts dry-run is asserted
    by `TestAutoScreen::test_opens_in_dry_run_and_store_only`, which drives
    the real keypress; these two cover the flag's own halves.

    A persisted `autoStartLive` setting overriding this would let one
    confirmed "Go live" make every later launch switch accounts unasked, on
    every machine sharing settings.json. No such setting exists.
    """

    @pytest.mark.asyncio
    async def test_a_bare_launch_lands_on_the_dashboard_with_no_engine(
        self, tmp_path, fake_engine
    ):
        from claude_swap.tui.dashboard import DashboardScreen

        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = make_app(fake)  # default start="dashboard", no --auto
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            assert isinstance(app.screen, DashboardScreen)
            assert fake_engine.instances == [], (
                "a bare launch constructed the auto-switch engine"
            )

    @pytest.mark.asyncio
    async def test_the_auto_flag_opens_the_view_and_starts_live(
        self, tmp_path, fake_engine
    ):
        """Both halves in one: `--auto` must SHOW the auto view (not merely
        construct-and-never-push it) and the engine it starts must be LIVE.
        Splitting these let a mutation that dropped the `push_screen` call
        survive — the constructed-engine assertion passed on its own."""
        from claude_swap.tui.app import CswapApp
        from claude_swap.tui.autoview import AutoScreen

        fake = FakeSwitcher([make_account(1, active=True)], tmp_path)
        app = CswapApp(fake, start="auto")
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            assert isinstance(app.screen, AutoScreen)
            assert fake_engine.instances, "no engine was constructed"
            assert fake_engine.instances[-1].dry_run is False, (
                "--auto did not start a LIVE engine"
            )

class TestNextBestMarksStaleUsage:
    """The 'Next best' panel must not present a candidate's cached figures
    as live when its last poll failed (an active backoff, a run of
    failures) — and must NOT mark a healthy row merely because its
    `fetched_at` is past the 180 s serve TTL, which is most of every poll
    cycle."""

    def _render(self, snap, active, *, settings=None):
        from unittest.mock import MagicMock, patch
        from claude_swap.tui.autoview import AutoScreen
        from claude_swap.settings import AutoSwitchSettings
        from claude_swap.tui.theme import CSWAP_DARK

        v = AutoScreen.__new__(AutoScreen)
        v._settings = settings or AutoSwitchSettings(strategy="best")
        app = MagicMock()
        app.current_theme = CSWAP_DARK
        # The rows are fitted to the box's width, which an unmounted screen has no query for.
        box = MagicMock(size=MagicMock(width=200))
        with patch.object(AutoScreen, "app", property(lambda s: app)), \
                patch.object(AutoScreen, "query_one", return_value=box):
            return str(v._candidates_text(snap, active_number=active))

    @pytest.mark.parametrize(
        ("last_error", "mark", "other"),
        [
            ("http-429", "stale", "no plan"),
            ("oauth_not_allowed_for_organization", "no plan", "stale"),
        ],
        ids=["transient", "lapsed-plan"],
    )
    def test_a_backed_off_candidate_is_marked(self, last_error, mark, other):
        stale_entry = UsageEntry(
            last_good=make_entry(0.0, 0.0).last_good,
            fetched_at=time.time() - 1000.0,
            age_s=1000.0,
            consecutive_failures=9,
            last_error=last_error,
            backoff_until=time.time() + 400.0,
            trust_extended=True,
        )
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(95.0, 20.0)),
                make_account(2, entry=stale_entry),
            ],
            active_number="1",
            taken_at=0.0,
        )
        out = self._render(snap, active="1")
        assert "user2@example.com" in out
        row2 = out[out.index("user2@example.com"):]
        assert mark in row2, f"no {mark} mark on the backed-off row: {out!r}"
        assert other not in row2, f"{other} on the {mark} row: {out!r}"

    def test_a_healthy_candidate_past_the_serve_ttl_is_not_marked(self):
        """I-c: a healthy row at age 300 s (no failures, no backoff) is a
        row the engine lands on happily; marking it `stale` on the TTL
        made the panel cry wolf on most candidates most of the time."""
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(95.0, 20.0)),
                make_account(2, entry=make_entry(0.0, 0.0, age_s=300.0)),
            ],
            active_number="1",
            taken_at=0.0,
        )
        out = self._render(snap, active="1")
        row2 = out[out.index("user2@example.com"):]
        assert "stale" not in row2, f"a healthy row was marked stale: {out!r}"

    def test_a_fresh_candidate_is_not_marked(self):
        """Control: the same panel, no backoff/failures — no mark."""
        snap = AccountsSnapshot(
            accounts=[
                make_account(1, active=True, entry=make_entry(95.0, 20.0)),
                make_account(2, entry=make_entry(0.0, 0.0)),
            ],
            active_number="1",
            taken_at=0.0,
        )
        out = self._render(snap, active="1")
        row2 = out[out.index("user2@example.com"):]
        assert "stale" not in row2, f"a fresh row was marked stale: {out!r}"


class TestUnswitchableRowsAreListed:
    """A slot you cannot switch to must still appear, with the reason.

    Filtered out of "Next best", it would vanish: on a machine that
    has imported the account roster but not the credentials (which is the
    normal state right after a sync, since credentials deliberately do not
    travel), the auto view would show fewer accounts than the engine's own log
    line lists. An absent row reads as "not configured"; a row that
    says why reads as "here is what to do".
    """

    def _snap(self, *accounts):
        from claude_swap.models import AccountsSnapshot
        return AccountsSnapshot(
            accounts=list(accounts), active_number=None, taken_at=0.0
        )

    def _acct(self, number, email, *, switchable, kind="oauth", last_good=None,
              sentinel=None, disabled=False, usage=None):
        from unittest.mock import MagicMock
        a = MagicMock()
        a.number, a.email, a.switchable, a.kind = number, email, switchable, kind
        a.disabled = disabled
        a.login_expires_at = None
        a.policy = AccountPolicy()  # the row's default, not an auto-mocked threshold
        # A real UsageEntry, not a MagicMock -- `.decision_value()` (the
        # ranking pass's own read) is real code, not an auto-mocked
        # callable, and needs actual `sentinel`/`last_good`/`age_s` to
        # answer correctly. `age_s=0.0` reads as freshly-fetched.
        # `usage`, when given, is a caller-built `UsageEntry` (e.g. a
        # stale one, `age_s` past `STALE_OK_S`) that overrides the
        # freshly-fetched default entirely.
        a.usage = usage or UsageEntry(
            sentinel=sentinel, last_good=last_good,
            fetched_at=time.time(), age_s=0.0,
        )
        return a

    def _render(self, snap, active, *, settings=None, backup_dir=None):
        from unittest.mock import MagicMock, patch
        from claude_swap.tui.autoview import AutoScreen
        from claude_swap.settings import AutoSwitchSettings

        v = AutoScreen.__new__(AutoScreen)
        v._settings = settings or AutoSwitchSettings()
        # Real read off `backup_dir`'s state file when a test supplies one
        # (`data.read_engine_state`'s own safety contract otherwise applies
        # to `getattr`'s `{}` default -- no `backup_dir` here is not the
        # panel's "no access", just this call not exercising it).
        v._engine_state = tui_data.read_engine_state(backup_dir) if backup_dir else {}
        from claude_swap.tui.theme import CSWAP_DARK
        app = MagicMock()
        app.current_theme = CSWAP_DARK      # Palette.from_theme reads real fields
        # The rows are fitted to the box's width, which an unmounted screen has no query for.
        box = MagicMock(size=MagicMock(width=200))
        with patch.object(AutoScreen, "app", property(lambda s: app)), \
                patch.object(AutoScreen, "query_one", return_value=box):
            return str(v._candidates_text(snap, active_number=active))

    def test_a_credential_less_slot_is_shown_with_what_to_do(self):
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("4", "new@x.com", switchable=False),
        ), active="1")
        assert "new@x.com" in out, "the slot must not be hidden"
        # Naming the state is not enough — "no credentials" leaves the user
        # to guess, and the obvious guess (/login right where you are) writes
        # the login to whatever slot is active instead of this one.
        assert "switch here" in out
        assert "log in" in out

    def test_an_api_key_slot_says_api_key_not_re_login(self):
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("5", "console-api@token.local",
                       switchable=False, kind="api_key"),
        ), active="1")
        assert "console-api@token.local" in out
        assert "API key" in out
        # There is no login to restore for an API key slot.
        assert "cswap add" not in out

    def test_an_api_key_slot_says_api_key_even_behind_a_locked_keychain(self):
        """CONTROL for the probe below: consulting the sentinel must not let it
        overrule `kind`.

        `dashboard.py`'s pin-menu comment records the measured divergence — an
        API-key slot behind a locked macOS keychain derives
        USAGE_KEYCHAIN_UNAVAILABLE — and `kind` is the fact the CLI and set_pin
        refuse on. "try again" is wrong advice for a slot that has no login to
        come back to, however many times you retry.
        """
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("5", "console-api@token.local", switchable=False,
                       kind="api_key", sentinel=USAGE_KEYCHAIN_UNAVAILABLE),
        ), active="1")
        assert "API key" in out, (
            f"the sentinel overruled `kind` — the divergence dashboard.py's "
            f"pin menu documents: {out!r}"
        )
        assert "keychain" not in out, out

    def test_an_unreadable_slot_says_keychain_not_no_stored_login(self):
        """PROBE for the two rows above: a slot whose backup EXISTS but could
        not be read right now (locked keychain, no GUI session) is unswitchable
        for a different reason, and its own sentinel already says which.

        An arm that does not consult it prints the `no stored login —
        switch here, then log in (`cswap add` …)` advice, and taking it burns a
        working stored grant by overwriting it with whatever is live. The same
        dead end `switcher.py`'s `_static_usage_sentinel` comment describes;
        this arm must not reach it either.
        """
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("4", "locked@x.com", switchable=False,
                       sentinel=USAGE_KEYCHAIN_UNAVAILABLE),
        ), active="1")
        assert "locked@x.com" in out
        assert "keychain unavailable" in out, (
            f"the real sentinel was shadowed by the hardcoded pair: {out!r}"
        )
        assert "cswap add" not in out, (
            f"advice that overwrites a good stored credential: {out!r}"
        )

    def test_a_slot_that_needs_a_login_names_its_number_as_the_switch_screen_does(self):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("4", "dead@x.com", switchable=False,
                       sentinel=USAGE_RELOGIN_REQUIRED),
        ), active="1")
        assert out.rstrip().endswith("run: cswap login 4"), out

    def test_a_spend_only_account_shows_its_spend_not_usage_unknown(self):
        """An extra-usage (pay-as-you-go) account has no 5h/7d window, so the
        binding-window helper answers None, and a row left at "usage unknown"
        would contradict the watch screen's `$$ 51%  $10.29 / $20.00` for the same
        account from the same `last_good`. One account cannot read two ways.

        `relevant_windows` excludes `spend` deliberately — it is a separate
        axis from a rate-limit window and must not enter the ranking — so this
        is a RENDERING gap, not a missing window. The row stays sorted last.
        """
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("6", "paid@x.com", switchable=True, last_good={
                "spend": {"pct": 51.45, "used": 10.29, "limit": 20.0},
            }),
        ), active="1")
        assert "usage unknown" not in out, (
            f"a spend-only account still reads as unknown: {out!r}"
        )
        assert "$10.29" in out and "$20.00" in out, out
        assert "51%" in out, out

    def test_spend_does_not_enter_the_ranking(self):
        """Showing spend must not make it a sort key. Spend is a budget, not
        rate-limit headroom, and `relevant_windows` excludes it from every
        decision — a spend-only account ranks last whatever its percentage,
        or the display would quietly change which account the engine picks.

        Measured by the row ORDER: a 1%-spent account still sorts behind a
        95%-used oauth account, which it would overtake on any spend-aware key.
        """
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "busy@x.com", switchable=True, last_good={
                "five_hour": {"pct": 95.0}, "seven_day": {"pct": 95.0},
            }),
            self._acct("6", "cheap@x.com", switchable=True, last_good={
                "spend": {"pct": 1.0, "used": 0.2, "limit": 20.0},
            }),
        ), active="1")
        assert out.index("busy@x.com") < out.index("cheap@x.com"), (
            f"spend entered the ranking — a barely-spent account outranked a "
            f"95%-used one: {out!r}"
        )

    def test_a_disabled_spend_only_account_names_why_it_is_never_chosen(self):
        """Every other Next-best row says why it is excluded (no login,
        API key, blocked window), so a spend-only account held out of auto
        rotation must say so too: without a label nothing next to it says
        why it never gets picked."""
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("8", "credit@x.com", switchable=True, disabled=True,
                       last_good={
                           "spend": {"pct": 45.0, "used": 207.69, "limit": 466.0},
                       }),
        ), active="1")
        assert "auto-swap disabled" in out, (
            f"a disabled spend-only account gave no reason it is never "
            f"chosen: {out!r}"
        )

    def test_CONTROL_an_enabled_spend_only_account_names_no_reason(self):
        """CONTROL: an ENABLED spend-only account must not gain the label —
        it is spend-only that keeps it out of ranking, not `disabled`."""
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("6", "cheap@x.com", switchable=True, last_good={
                "spend": {"pct": 1.0, "used": 0.2, "limit": 20.0},
            }),
        ), active="1")
        assert "auto-swap disabled" not in out, (
            f"CONTROL BROKEN: an enabled account was labeled disabled: {out!r}"
        )

    def test_CONTROL_an_account_with_no_usage_at_all_still_says_unknown(self):
        """The control: "usage unknown" is still the right answer when there
        is genuinely nothing to show. A fix that removes the phrase outright
        would pass the row above and lose the real signal."""
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("7", "silent@x.com", switchable=True),
        ), active="1")
        assert "usage unknown" in out, (
            f"CONTROL BROKEN: an account with no usage stopped saying so: {out!r}"
        )

    def test_a_7d_exhausted_account_never_outranks_a_5h_exhausted_one(self):
        """The panel takes the engine's order, not one of its own from the
        raw window pcts, so a 7d-exhausted account never outranks a
        5h-exhausted one the engine can reach. The engine only admits an
        at-limit escape through a conjunction that needs the ACTIVE account
        at its own limit too -- so the active here is 5h-exhausted with no 7d
        window at all (an annual-plan style reading).
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="consume-first", threshold=90.0)
        active = {"five_hour": {"pct": 100.0, "resets_at": _iso_in(4 * 3600)}}
        seven_day_full = {
            "five_hour": {"pct": 20.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 100.0, "resets_at": _iso_in(3 * 86400)},
        }
        five_hour_full = {
            "five_hour": {"pct": 100.0, "resets_at": _iso_in(300)},
            "seven_day": {"pct": 10.0, "resets_at": _iso_in(5 * 86400)},
        }
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "sevenday@x.com", switchable=True,
                       last_good=seven_day_full),
            self._acct("3", "fivehour@x.com", switchable=True,
                       last_good=five_hour_full),
        ), active="1", settings=settings)
        assert out.index("fivehour@x.com") < out.index("sevenday@x.com"), (
            f"the 7d-exhausted account outranked the 5h-exhausted one the "
            f"engine could still reach: {out!r}"
        )
        assert "7d full" in out, (
            f"the excluded 7d-exhausted row gave no reason: {out!r}"
        )

    def test_CONTROL_a_7d_exhausted_account_alone_is_excluded_not_ranked(self):
        """CONTROL for the row above: with no 5h-exhausted peer to land on,
        the 7d-exhausted account is still excluded (the engine's own
        conjunction never admits it), and the panel must say so rather than
        naming it "Next best" — the empty-competitive-list case, distinct
        from "no other accounts" (there IS another account, just none the
        engine would pick).
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="consume-first", threshold=90.0)
        active = {"five_hour": {"pct": 100.0, "resets_at": _iso_in(4 * 3600)}}
        seven_day_full = {
            "five_hour": {"pct": 20.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 100.0, "resets_at": _iso_in(3 * 86400)},
        }
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "sevenday@x.com", switchable=True,
                       last_good=seven_day_full),
        ), active="1", settings=settings)
        assert "no candidate qualifies" in out, (
            f"an unusable account was ranked as next best instead: {out!r}"
        )
        assert "7d full" in out, (
            f"the excluded 7d-exhausted row gave no reason: {out!r}"
        )

    def test_dynamic_healthy_ranks_through_the_engines_own_warm_cold_mechanism(self):
        """`dynamic`'s own steady state (the active neither at-limit nor
        about to wall) never reaches `rank_candidates_pass` on a real tick
        -- `_tick_inner` ranks it with the separate warm/cold-tiered
        `_rank_dynamic_candidates` instead (the `dynamic-healthy` arm's own
        `_rank_dynamic_candidates` call). The panel must
        call that SAME pure function, not stay silent about it: a healthy
        candidate clearing both `SPENT_HEADROOM_PCT` and `settings.
        cold_switch_cost_pct` IS knowable here, so "not previewed" must not
        appear (owner decision: all three surfaces follow the
        dynamic engine's own ranking)."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        active = {
            "five_hour": {"pct": 20.0},
            "seven_day": {"pct": 20.0, "resets_at": _iso_in(5 * 86400)},
        }
        candidate = {
            "five_hour": {"pct": 5.0},
            "seven_day": {"pct": 5.0, "resets_at": _iso_in(3 * 86400)},
        }
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "candidate@x.com", switchable=True,
                       last_good=candidate),
        ), active="1", settings=settings)
        assert "no candidate qualifies" not in out, (
            f"a real, healthy candidate was ranked: {out!r}"
        )
        assert "not previewed" not in out, (
            f"the engine's own warm/cold ranking is knowable here -- "
            f"staying silent is the false claim: {out!r}"
        )
        row2 = out[out.index("candidate@x.com"):]
        assert "not a candidate" not in row2, (
            f"the engine's own next pick was labelled never a candidate: {out!r}"
        )

    def test_dynamic_ranks_two_cold_candidates_by_soonest_weekly_reset(self):
        """The engine's own `_rank_dynamic_candidates` ranks a `dynamic`
        proactive/healthy tick's candidates by a 7d reset within 24 h first,
        then most headroom, never by `_binding_recovery_ts` (whichever window actually
        blocks THIS account -- the waiting tier's own key, for a candidate
        the pass never ranked at all). "2" is 5h 60% (its OWN binding
        window, back in 1h) and 7d 20% (back in 6d); "3" is 5h 5% and 7d
        30% (its OWN binding window, back in 1d). Both are cold (no cached
        org context) and both clear `SPENT_HEADROOM_PCT` -- the engine
        ranks [3, 2] (3's 7d reset is within 24 h); `_binding_recovery_ts`
        reads [2, 3] instead (1h < 1d on each account's own binding
        window) -- the wrong key for this state.
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        active = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 10.0}}
        acc2 = {
            "five_hour": {"pct": 60.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 20.0, "resets_at": _iso_in(6 * 86400)},
        }
        acc3 = {
            "five_hour": {"pct": 5.0, "resets_at": _iso_in(4 * 3600)},
            "seven_day": {"pct": 30.0, "resets_at": _iso_in(1 * 86400)},
        }
        snap = self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "b@x.com", switchable=True, last_good=acc2),
            self._acct("3", "c@x.com", switchable=True, last_good=acc3),
        )
        ordered, *_ = tui_data.rank_switch_candidates(
            snap, settings, time.time(), "1"
        )
        assert ordered == ["3", "2"], ordered

    def test_the_panel_admits_a_headroom_candidate_with_hours_to_reset_under_dynamic(
        self,
    ):
        """The owner's live case: account 4 at 7d 95%
        (headroom 5) with its reset hours away must read as open on the
        panel too, and rank ahead of a peer with more headroom but a
        reset days out -- the panel's label and its "Next best" order
        must never disagree with the engine (`proactive_switch_bar_pct`,
        97 under dynamic). The proactive arm's cold-floor partition
        (floor-clearing cold first) does not apply on the
        HEALTHY trigger: `dynamic_candidate_order` sorts the cold tier
        by it only when `trigger == "proactive"`. On `dynamic-healthy`
        the order is `_rotation_order`'s (a 7d reset within 24 h
        first, then most room) with the primary in front, which
        ranks #4 (reset ~6.5h out) ahead of #2 (reset ~5.8d out)
        even though #2 clears the cold floor and #4,
        cold at only 5 headroom,
        does not.
        """
        from claude_swap.settings import AutoSwitchSettings
        from tests.test_autoswitch import _iso_at

        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        out = self._render(self._snap(
            self._acct("7", "active@x.com", switchable=True, last_good={
                "five_hour": {"pct": 5.0}, "seven_day": {"pct": 18.0},
            }),
            self._acct("4", "close@x.com", switchable=True, last_good={
                "five_hour": {"pct": 5.0}, "seven_day": {
                    "pct": 95.0, "resets_at": _iso_at(time.time() + 23340),
                },
            }),
            self._acct("2", "far@x.com", switchable=True, last_good={
                "five_hour": {"pct": 5.0}, "seven_day": {
                    "pct": 40.0, "resets_at": _iso_at(time.time() + 500000),
                },
            }),
        ), active="7", settings=settings)

        rows = {
            email: next(line for line in out.split("\n") if email in line)
            for email in ("close@x.com", "far@x.com")
        }
        assert "full" not in rows["close@x.com"], rows["close@x.com"]
        assert ">=" not in rows["close@x.com"], rows["close@x.com"]
        assert out.index("close@x.com") < out.index("far@x.com"), (
            f"the panel's 'Next best' order disagrees with the engine: {out!r}"
        )

    def test_the_proactive_arms_cold_floor_partition_ranks_the_floor_clearer_first(
        self,
    ):
        """The owner's fixture above, widened at the active only: account 7
        at 7d 98% (headroom 2) is inside `SPENT_HEADROOM_PCT` (3.0), so
        `_classify_dynamic_trigger` reads `proactive`, not `dynamic-
        healthy`: the ONE trigger on which the cold-floor partition applies
        (`dynamic_candidate_order`'s own `cold.sort`, reached only when
        `trigger == "proactive"`). Both #4 and #2 stay cold
        (no `last_active_at`); #4
        (`close@x.com`, headroom 5) is below `cold_switch_cost_pct` (the
        20.0 default) and #2 (`far@x.com`, headroom 60) clears it, so the
        floor-clearer must rank first even though its reset is not
        known. A mutant collapsing the partition to `ordered = warm + cold`
        for `trigger == "proactive"` too falls back to `_rank_dynamic_
        candidates`' own order, a 7d reset within 24 h first (close's is
        hours out), and reads close before far instead.
        """
        from claude_swap.settings import AutoSwitchSettings
        from tests.test_autoswitch import _iso_at

        settings = AutoSwitchSettings(strategy="dynamic", threshold=90.0)
        out = self._render(self._snap(
            self._acct("7", "active@x.com", switchable=True, last_good={
                "five_hour": {"pct": 5.0}, "seven_day": {"pct": 98.0},
            }),
            # 5h 85 keeps close from being the primary (a cold landing costs 20),
            # and far has no reset known, so neither is pulled ahead of the partition.
            self._acct("4", "close@x.com", switchable=True, last_good={
                "five_hour": {"pct": 85.0}, "seven_day": {
                    "pct": 95.0, "resets_at": _iso_at(time.time() + 23340),
                },
            }),
            self._acct("2", "far@x.com", switchable=True, last_good={
                "five_hour": {"pct": 5.0}, "seven_day": {"pct": 40.0},
            }),
        ), active="7", settings=settings)

        assert out.index("far@x.com") < out.index("close@x.com"), (
            f"the proactive arm's cold-floor partition must rank the "
            f"floor-clearer first: {out!r}"
        )

    def test_a_warm_partner_outranks_a_cold_peer_with_more_room(self, tmp_path):
        """`_rank_dynamic_on` ranks warmth by `last_active_at`; with a hardcoded `{}`
        no candidate would ever be warm. The engine writes `lastActiveAt` to
        `<backup_dir>/autoswitch_state.json` on every switch; the panel must read
        that file. With the time-only alternation (`alternation_chunk_pct` 0,
        the arm where warmth ranks) "2", active 20m ago, goes ahead of "3" (cold,
        90 points of room against 60): without the file "3" is first. No window
        carries a 7d reset, so nothing expires and the order is the key's alone."""
        active = {"five_hour": {"pct": 50.0}, "seven_day": {"pct": 50.0}}
        warm_partner = {"five_hour": {"pct": 40.0}, "seven_day": {"pct": 40.0}}
        cold_roomier = {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 10.0}}
        (tmp_path / "autoswitch_state.json").write_text(json.dumps({
            "lastActiveAt": {"2": time.time() - 20 * 60},
        }))
        settings = AutoSwitchSettings(
            strategy="dynamic", threshold=90.0, alternation_chunk_pct=0.0
        )
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "warm@x.com", switchable=True, last_good=warm_partner),
            self._acct("3", "cold@x.com", switchable=True, last_good=cold_roomier),
        ), active="1", settings=settings, backup_dir=tmp_path)
        assert out.index("warm@x.com") < out.index("cold@x.com"), (
            f"the roomier cold candidate outranked the warm one -- "
            f"lastActiveAt never reached this panel: {out!r}"
        )
        assert f"Next best ({WARM_KEY})" in out, out

    def test_weekly_first_lists_the_soonest_reset_first_under_its_axis(self):
        """weekly-first's proactive arm ranks through the engine's own pass
        (soonest weekly reset, headroom breaking ties), and the panel names
        that axis, as it does for consume-first."""
        active = {"five_hour": {"pct": 95.0}, "seven_day": {"pct": 50.0}}

        def cand(pct, days):
            return {
                "five_hour": {"pct": pct},
                "seven_day": {"pct": pct, "resets_at": _iso_in(days * 86400)},
            }

        settings = AutoSwitchSettings(strategy="weekly-first", threshold=90.0)
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "later@x.com", switchable=True, last_good=cand(10.0, 5)),
            self._acct("3", "sooner@x.com", switchable=True, last_good=cand(40.0, 1)),
        ), active="1", settings=settings)
        assert out.index("sooner@x.com") < out.index("later@x.com"), out
        assert "Next best (soonest reset)" in out, out

    def test_a_disabled_account_with_the_most_headroom_is_not_offered(self):
        """Every OTHER unswitchable/blocked row already says why, and so does a
        `disabled` one, in the real-usage (chip) branch as much as in the
        spend-only branch. The
        disabled slot here has the SOONEST weekly reset of the three (1 day,
        against the active's 10 and the enabled peer's 3) -- under
        consume-first that is exactly what wins the competitive ranking, so
        without the `and not acc.disabled` filter on `oauth_candidates` this
        account would be admitted AND rank first, not merely tie on
        headroom. It must not be offered at all.
        """
        active = {
            "five_hour": {"pct": 10.0},
            "seven_day": {"pct": 10.0, "resets_at": _iso_in(10 * 86400)},
        }
        enabled = {
            "five_hour": {"pct": 5.0},
            "seven_day": {"pct": 5.0, "resets_at": _iso_in(3 * 86400)},
        }
        disabled = {
            "five_hour": {"pct": 0.0},
            "seven_day": {"pct": 0.0, "resets_at": _iso_in(1 * 86400)},
        }
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("9", "enabled@x.com", switchable=True, last_good=enabled),
            self._acct("8", "disabled@x.com", switchable=True,
                       last_good=disabled, disabled=True),
        ), active="1")
        assert "auto-swap disabled" in out, (
            f"the disabled account gave no reason it is never chosen: {out!r}"
        )
        assert out.index("enabled@x.com") < out.index("disabled@x.com"), (
            f"the disabled account, with more headroom, outranked the "
            f"enabled one: {out!r}"
        )

    def test_below_threshold_under_best_reads_not_previewed(self):
        """Below threshold under `best`: real NO_ACTION, reads "not
        previewed", never "no candidate qualifies"/`dynamic`'s reason."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="best", threshold=90.0)
        active = {"five_hour": {"pct": 20.0}, "seven_day": {"pct": 20.0}}
        candidate = {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 5.0}}
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "candidate@x.com", switchable=True, last_good=candidate),
        ), active="1", settings=settings)
        assert "not previewed (active below threshold)" in out, out
        assert "no candidate qualifies" not in out and "not a candidate" not in out, out

    def test_an_api_key_last_resort_is_not_asserted_as_no_candidate(self):
        """`_tick_inner` takes `api_key_candidates` as a last resort whenever
        `not ordered and trigger not in CONSUME_FIRST_STRATEGIES`
        (autoswitch.py :2600) -- which covers `proactive`/`at-limit`/
        `disabled-active` under the default (consume-first) strategy too,
        not just `best`: those trigger literals are never the strategy's own
        name. With no OAuth peer and `include_api_key_accounts` on, the next
        tick switches to the API-key slot, so the panel must not claim "no
        candidate qualifies" -- the false-claim class `_UNMODELED_TEXT` stops.
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(include_api_key_accounts=True)
        active = {"five_hour": {"pct": 95.0}, "seven_day": {"pct": 20.0}}
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "apikey@x.com", switchable=True, kind="api_key",
                       last_good={}),
        ), active="1", settings=settings)
        assert "no candidate qualifies" not in out, (
            f"the API-key slot is the engine's own last-resort pick, not "
            f"'no candidate qualifies': {out!r}"
        )

    def test_CONTROL_the_api_key_last_resort_needs_the_flag(self):
        """CONTROL for the row above: same fleet, `include_api_key_accounts`
        off -- the engine never falls back to the API-key slot either, so
        "no candidate qualifies" is the honest claim here."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(include_api_key_accounts=False)
        active = {"five_hour": {"pct": 95.0}, "seven_day": {"pct": 20.0}}
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "apikey@x.com", switchable=True, kind="api_key",
                       last_good={}),
        ), active="1", settings=settings)
        assert "no candidate qualifies" in out, out

    def test_CONTROL_the_api_key_last_resort_is_withheld_when_unmodeled(self):
        """CONTROL: a real below-threshold tick returns NO_ACTION at
        autoswitch.py :1945, before :2600's last resort is ever reached --
        so an API-key candidate present under `include_api_key_accounts`
        must not make the fallback fire and swallow the "not previewed"
        text the way "no candidate qualifies" was swallowed above."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="best", threshold=90.0,
                                       include_api_key_accounts=True)
        active = {"five_hour": {"pct": 20.0}, "seven_day": {"pct": 20.0}}
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "apikey@x.com", switchable=True, kind="api_key",
                       last_good={}),
        ), active="1", settings=settings)
        assert "not previewed (active below threshold)" in out, out

    def test_CONTROL_the_api_key_last_resort_waits_for_the_priority_active_to_hit_its_line(
        self,
    ):
        """`priority-consume-first` below its line is a `priority` tick, which
        is outside the engine's last-resort set (autoswitch.py: `trigger not in
        (*CONSUME_FIRST_STRATEGIES, "priority")`): it holds rather than move
        onto a metered account. Over its line the last resort stands."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(
            strategy="priority-consume-first", threshold=90.0,
            include_api_key_accounts=True,
        )

        def render(active_pct):
            active = {"five_hour": {"pct": active_pct}, "seven_day": {"pct": 20.0}}
            return self._render(self._snap(
                self._acct("1", "active@x.com", switchable=True, last_good=active),
                self._acct("2", "apikey@x.com", switchable=True, kind="api_key",
                           last_good={}),
            ), active="1", settings=settings)

        assert "no candidate qualifies" in render(20.0)
        assert "no candidate qualifies" not in render(95.0)

    def test_the_api_key_last_resort_sorts_above_a_refused_oauth_row(self):
        """The fallback (:539) can set `ordered` to an API-key row while a
        refused OAuth peer is also listed -- that peer is not the engine's
        pick, so it must not sort ABOVE the one that is. The spend/sentinel
        branches used their own hard-coded (998.0,)/(999.0,) keys, never
        `ordered_rank`, so a row the engine refused always outranked the
        engine's own last-resort pick.

        `sentinel=USAGE_API_KEY`, not `last_good={}`: a real switchable
        API-key account always carries that sentinel (switcher.py:5184's
        `_static_usage_sentinel`), so this is the branch (:577) a live TUI
        actually reaches, not the spend one (:590) an empty `last_good`
        would exercise instead.
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy="consume-first", threshold=90.0,
                                       include_api_key_accounts=True)
        active = {"five_hour": {"pct": 100.0, "resets_at": _iso_in(4 * 3600)}}
        seven_day_full = {
            "five_hour": {"pct": 20.0, "resets_at": _iso_in(3600)},
            "seven_day": {"pct": 100.0, "resets_at": _iso_in(3 * 86400)},
        }
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, last_good=active),
            self._acct("2", "sevenday@x.com", switchable=True,
                       last_good=seven_day_full),
            self._acct("3", "apikey@x.com", switchable=True, kind="api_key",
                       sentinel=USAGE_API_KEY),
        ), active="1", settings=settings)
        assert out.index("apikey@x.com") < out.index("sevenday@x.com"), (
            f"the engine's own pick sorted behind a row it refused: {out!r}"
        )

    def test_CONTROL_a_sentinel_blocked_candidate_does_not_enter_the_ranking(self):
        """CONTROL for the `ordered_rank` arm added to the sentinel branch:
        a sentinel-blocked account is never in `ordered_rank` (its
        `decision_value()` is the sentinel string, so headroom reads None
        and `_rank_candidates_pass` drops it) -- an unconditional top key
        there would put an unusable row above a real peer, the same
        false-claim class this task closes. The active must itself be
        readable and over threshold (else the pass never runs at all and
        neither row reaches this arm, `not previewed` instead) and the
        sentinel row must carry the LOWER account number: a mutated
        unconditional `(0, 0)` ties the peer's own `(0, 0)`, and the tie
        breaks on `acc.number` as a string -- a higher-numbered sentinel
        row would let that tie-break mask the mutation.
        """
        active = {"five_hour": {"pct": 95.0}, "seven_day": {"pct": 20.0}}
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, last_good=active),
            self._acct("2", "expired@x.com", switchable=True,
                       sentinel=USAGE_TOKEN_EXPIRED),
            self._acct("3", "healthy@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 10.0},
            }),
        ), active="1")
        assert "not previewed" not in out, (
            f"the ranking pass never ran, so this control tested nothing: {out!r}"
        )
        assert out.index("healthy@x.com") < out.index("expired@x.com"), (
            f"a sentinel-blocked row outranked a real peer: {out!r}"
        )

    def test_an_unreadable_active_is_not_asserted_as_failover(self):
        """Real `failover` needs consecutive unreadable ticks; one is not
        enough to tell apart from still-counting/idle-held/no-active."""
        candidate = {"five_hour": {"pct": 5.0}, "seven_day": {"pct": 5.0}}
        out = self._render(self._snap(
            self._acct("1", "active@x.com", switchable=True, sentinel=USAGE_TOKEN_EXPIRED),
            self._acct("2", "candidate@x.com", switchable=True, last_good=candidate),
        ), active="1")
        assert "not previewed (active status unknown)" in out and "not a candidate" not in out, out

    def test_the_legend_prints_the_engines_own_axis(self):
        """The legend names `_rank_candidates_pass`'s own 5th return value,
        not a re-derived key. With every account over its line the engine
        ranks by room, so the peer that returns LATER but holds more heads the
        list under "most headroom"; at the active's limit it waits on the
        soonest return instead, and the legend says so."""
        from claude_swap.settings import AutoSwitchSettings

        def week(pct, hours):
            return {
                "five_hour": {"pct": 0.0},
                "seven_day": {"pct": pct, "resets_at": _iso_in(hours * 3600)},
            }

        def render(active, sooner, later):
            return self._render(self._snap(
                self._acct("1", "active@x.com", switchable=True, last_good=active),
                self._acct("2", "sooner@x.com", switchable=True, last_good=sooner),
                self._acct("3", "later@x.com", switchable=True, last_good=later),
            ), active="1", settings=AutoSwitchSettings(strategy="best", threshold=90.0))

        out = render(week(97.0, 20), week(93.0, 5), week(92.0, 6))
        assert out.index("later@x.com") < out.index("sooner@x.com"), out
        assert "Next best (most headroom)" in out, out
        assert "Next best (soonest to recover)" not in out, out

        out = render(week(100.0, 20), week(99.0, 5), week(98.5, 6))
        assert out.index("sooner@x.com") < out.index("later@x.com"), out
        assert "Next best (soonest to recover)" in out, out

    def test_unswitchable_rows_sort_last(self):
        out = self._render(self._snap(
            self._acct("4", "empty@x.com", switchable=False),
            self._acct("1", "a@x.com", switchable=True),
        ), active="9")
        assert out.index("a@x.com") < out.index("empty@x.com")

    def test_the_panel_labels_a_model_only_block_and_a_full_block(self):
        """`classify_candidate_block`'s two blocked outcomes must both reach
        the panel, not just `model` — the decision log already appends
        `(<window> full)` for `full` (`_describe`), and the chip colour
        alone does not say which window blocked: it is driven by the fixed
        WARN/CRIT constants in `theme.py`, not by `settings.threshold`, so
        at an off-default threshold the colour and the block classification
        can disagree. `full` is reserved for actual exhaustion (100%,
        `test_the_full_tag_reads_the_dynamic_switch_bar_not_the_threshold`)
        so the full-block fixture here must genuinely exhaust its window,
        not merely sit at/over the bar."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(model="Fable", threshold=90.0)
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            # Model-only block: 5h/7d have room, only the pinned model's
            # scoped window is over the bar.
            self._acct("2", "model-only@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0},
                "scoped": [{"name": "Fable", "pct": 95.0}],
            }),
            # Full block: 5h is genuinely exhausted (100%), no model choice
            # escapes it. `full` means nothing-left, not merely over the
            # bar -- see the parametrized test below: a blocked-but-not-
            # exhausted window prints no marker.
            self._acct("3", "c@x.com", switchable=True, last_good={
                "five_hour": {"pct": 100.0}, "seven_day": {"pct": 5.0},
                "scoped": [{"name": "Fable", "pct": 10.0}],
            }),
        ), active="1", settings=settings)
        assert "Fable-walled" in out, out
        assert "  5h full" in out, out

    def test_a_passed_window_reads_the_same_on_the_panel_and_the_dashboard(self):
        """One account must not read two ways on two screens. Upstream #625
        draws a window whose reset has passed as `5h ?` (the stored figure
        describes the window that ended); the Next-best row drew
        `5h(⟳now):100%` beside a `5h full` label for the same account."""
        from claude_swap.settings import AutoSwitchSettings
        from claude_swap.tui.widgets import mini_account_text

        now = time.time()
        passed = {"resets_at": _iso_in(-60)}
        entry = UsageEntry(
            last_good={
                "five_hour": {"pct": 100.0, **passed},
                "seven_day": {"pct": 5.0, "resets_at": _iso_in(86400 * 3)},
                "scoped": [{"name": "Fable", "pct": 100.0, **passed}],
            },
            fetched_at=now - 10, age_s=10.0,
        )
        panel = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "b@x.com", switchable=True, usage=entry),
        ), active="1", settings=AutoSwitchSettings(model="Fable"))
        mini = mini_account_text(make_account(2, entry=entry), now).plain
        for out in (panel, mini):
            assert "5h ? · 7d(⟳" in out and "):5%" in out, out
            assert "100%" not in out and "5h(⟳" not in out, out
        # The chips read `?`; the label is the engine's veto on the stored
        # figure, as in the decision log (5h before Fable).
        assert "Fable ?" in panel and "  5h full" in panel, panel
        assert "-walled" not in panel, panel
        # Every window past its reset: the chip reads `?`, the label still
        # names the stored figure's veto.
        only = UsageEntry(
            last_good={"five_hour": {"pct": 100.0, **passed}},
            fetched_at=now - 10, age_s=10.0,
        )
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "b@x.com", switchable=True, usage=only),
        ), active="1", settings=AutoSwitchSettings())
        assert "5h ?" in out and "100%" not in out and "  5h full" in out, out

    @pytest.mark.parametrize(
        ("active_pct", "header"),
        [(95.0, "no candidate qualifies"), (20.0, "not previewed (active below threshold)")],
        ids=["engine-ran", "engine-not-run"],
    )
    def test_a_passed_window_still_carries_the_engines_full_label(self, active_pct, header):
        """The engine reads the stored 5h figure whether or not its reset has
        passed, so the label is `classify_candidate_block` over every window,
        as the decision log prints it: only the chip reads `5h ?`. A live 7d
        at 100% behind it keeps its chip, and a live Fable at 100% is never
        called `Fable-walled` ("5h/7d have room"). With the engine pass not
        run (active below its line) the label is the only reason on the row."""
        from claude_swap.settings import AutoSwitchSettings

        def render(second_window):
            return self._render(self._snap(
                self._acct("1", "a@x.com", switchable=True, last_good={
                    "five_hour": {"pct": active_pct}, "seven_day": {"pct": 20.0},
                    "scoped": [{"name": "Fable", "pct": 20.0}],
                }),
                self._acct("2", "b@x.com", switchable=True, last_good={
                    "five_hour": {"pct": 100.0, "resets_at": _iso_in(-60)},
                    **second_window,
                }),
            ), active="1", settings=AutoSwitchSettings(
                model="Fable", threshold=90.0, strategy="best"))

        live = {"resets_at": _iso_in(86400 * 3)}
        out = render({"seven_day": {"pct": 100.0, **live}})
        assert header in out, out
        assert "5h ?" in out and "7d(⟳" in out and "):100%" in out, out
        assert "  5h full" in out and "7d full" not in out, out
        out = render({
            "seven_day": {"pct": 5.0, **live},
            "scoped": [{"name": "Fable", "pct": 100.0, **live}],
        })
        assert "5h ?" in out and "  5h full" in out and "Fable-walled" not in out, out

    @pytest.mark.parametrize("active_pct", [95.0, 20.0], ids=["engine-ran", "engine-not-run"])
    @pytest.mark.parametrize("window", ["5h", "7d"])
    def test_a_passed_window_over_its_line_but_under_100_still_reads_full(self, active_pct, window):
        """A passed window stored at 95% against a line of 90 reads `?` on its
        chip, so the chip shows no figure: the decision log's `(5h full)` must
        print on the row too, or the row has no figure, label or reason."""
        from claude_swap.settings import AutoSwitchSettings

        stored = {"pct": 95.0, "resets_at": _iso_in(-60)}
        other = {"pct": 5.0, "resets_at": _iso_in(86400 * 3)}
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, last_good={
                "five_hour": {"pct": active_pct}, "seven_day": {"pct": 20.0},
            }),
            self._acct("2", "b@x.com", switchable=True, last_good={
                "five_hour": stored if window == "5h" else other,
                "seven_day": stored if window == "7d" else other,
            }),
        ), active="1", settings=AutoSwitchSettings(
            threshold=90.0, weekly_threshold=90.0, strategy="best"))
        assert f"{window} ?" in out and f"  {window} full" in out, out
        assert "95%" not in out and "not a candidate" not in out, out

    def test_a_passed_model_window_alone_still_reads_walled_as_the_log_does(self):
        """A model window past its reset (stored 100%) with 5h/7d open is
        still what the engine and the decision log call Fable-walled."""
        from claude_swap.settings import AutoSwitchSettings

        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "b@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0},
                "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso_in(-60)}],
            }),
        ), active="1", settings=AutoSwitchSettings(model="Fable", threshold=90.0))
        assert "Fable ?" in out and "Fable-walled" in out, out

    def test_a_rejected_probe_keeps_its_reading_after_its_reset_passes(self):
        """A refused probe is not a usage window that ended: it stays at its
        limit as `rejected full`, never `rejected ?`."""
        from claude_swap.settings import AutoSwitchSettings

        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "refused@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0},
                "rejected": {"retry_after_s": None, "resets_at": _iso_in(-60)},
            }),
        ), active="1", settings=AutoSwitchSettings())
        assert "rejected ?" not in out and "  rejected full" in out, out

    def test_the_panel_still_calls_a_window_that_has_not_reset_full(self):
        """CONTROL for the test above: a window that has not reset keeps its
        figure, its countdown and the `5h full` label."""
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "b@x.com", switchable=True, last_good={
                "five_hour": {"pct": 100.0, "resets_at": _iso_in(3600)},
                "seven_day": {"pct": 5.0},
            }),
        ), active="1")
        assert "5h(⟳" in out and "100%" in out and "  5h full" in out, out

    def test_the_full_tag_reads_the_dynamic_switch_bar_not_the_threshold(self):
        """`full` is reserved for actual exhaustion (a window's own pct at
        or over 100) -- never merely at or over the landing bar
        (`proactive_switch_bar_pct`, 97% at the default threshold under
        `dynamic`, 100 minus `SPENT_HEADROOM_PCT`). A window at or over that
        bar but still under 100 carries NO marker, because
        a ">= <bar>%" form is noise ("97% >= 97%"), the chips already
        show the figure and the "not a candidate" reason speaks for the
        refusal. A candidate under the bar
        (over the raw `settings.threshold` of 90, still open on the
        engine's actual bar) reads plain "open", neither tag. CONTROL:
        a genuinely exhausted row (100%) must still read `full`, proving
        the fix does not just delete the tag.
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(threshold=90.0, strategy="dynamic")
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0},
            }),
            # 95%: over the raw threshold (90) but under the dynamic switch
            # bar (97) -- open, no block label at all.
            self._acct("2", "open@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 95.0},
            }),
            # 98%: at/over the dynamic switch bar, still under 100 -- no
            # marker, never "full".
            self._acct("3", "between@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 98.0},
            }),
            # CONTROL: 100%, genuinely exhausted.
            self._acct("4", "full@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 100.0},
            }),
        ), active="1", settings=settings)
        row2 = out[out.index("open@x.com"):out.index("between@x.com")]
        assert "full" not in row2 and ">=" not in row2, out
        row3 = out[out.index("between@x.com"):out.index("full@x.com")]
        assert ">=" not in row3 and "full" not in row3, out
        row4 = out[out.index("full@x.com"):]
        assert "7d full" in row4, out
        assert ">=" not in row4, out

    def test_a_refused_row_names_the_reason_the_pass_dropped_it(self):
        """`not a candidate` carries the engine's own reason (the pass's
        `reasons` side channel), never a plain refusal the owner has to
        guess at. `best`, threshold 90, hysteresis 10: the
        active (92%) is over the bar, the 20% peer is admitted, and the 85%
        peer (under the bar, so still "open") has 7 points more headroom
        than the active, short of the 10-point margin."""
        from claude_swap.settings import AutoSwitchSettings

        def windows(pct):
            return {"five_hour": {"pct": pct}, "seven_day": {"pct": 5.0}}

        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, last_good=windows(92.0)),
            self._acct("2", "open@x.com", switchable=True, last_good=windows(20.0)),
            self._acct("3", "close@x.com", switchable=True, last_good=windows(85.0)),
        ), active="1", settings=AutoSwitchSettings(threshold=90.0, strategy="best"))
        assert "not a candidate" not in out[:out.index("close@x.com")], out
        assert "not a candidate (headroom margin too small)" in out, out

    def test_the_consume_first_landing_room_bar_names_its_reason(self):
        """The pass's landing-room bar (#504) drops a peer with a sooner weekly
        reset but under the hysteresis margin of room below its line, and the
        row says so rather than a bare `not a candidate`. `consume-first`,
        threshold 90, hysteresis 10: the 85% peer has 5 points of room."""
        from claude_swap.settings import AutoSwitchSettings

        def windows(pct, reset_in):
            return {
                "five_hour": {"pct": pct},
                "seven_day": {"pct": 5.0, "resets_at": _iso_in(reset_in)},
            }

        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, last_good=windows(50.0, 86400 * 5)),
            self._acct("2", "open@x.com", switchable=True, last_good=windows(20.0, 86400 * 2)),
            self._acct("3", "tight@x.com", switchable=True, last_good=windows(85.0, 86400)),
        ), active="1", settings=AutoSwitchSettings(
            threshold=90.0, hysteresis_pct=10.0, strategy="consume-first",
        ))
        assert "not a candidate" not in out[:out.index("tight@x.com")], out
        assert "not a candidate (too little room under its line)" in out, out

    def test_a_no_plan_row_names_why_and_sorts_after_every_other_row(self):
        """A slot whose usage poll answered `oauth_not_allowed_for_
        organization` (subscription inactive) renders that reason INSTEAD
        of chips and `stale`, and goes behind even an unswitchable slot."""
        no_plan = UsageEntry(
            last_good={"five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0}},
            fetched_at=time.time(), age_s=0.0, consecutive_failures=3,
            last_error="oauth_not_allowed_for_organization",
        )
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("5", "noplan@x.com", switchable=True, usage=no_plan),
            self._acct("4", "empty@x.com", switchable=False),
        ), active="1")
        row = out.rstrip().splitlines()[-1]
        assert "noplan@x.com" in row, out
        assert row.endswith("no plan (subscription inactive)"), out
        assert "5h" not in row and "%" not in row and "stale" not in row, out

    def test_a_no_plan_row_the_pass_ranked_keeps_its_ranked_place(self):
        """`decision_value()` keeps serving `last_good` for a while after
        polls fail, so the pass can still RANK a no-plan slot: drawing it last
        would put the engine's actual pick below a refused row while the
        header names its axis. It renders as a normal row, the reason a
        marker after the chips."""
        no_plan = UsageEntry(
            last_good={"five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0}},
            fetched_at=time.time(), age_s=0.0, consecutive_failures=3,
            last_error="oauth_not_allowed_for_organization",
        )
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, last_good={
                "five_hour": {"pct": 95.0}, "seven_day": {"pct": 20.0},
            }),
            self._acct("2", "full@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 100.0},
            }),
            self._acct("3", "noplan@x.com", switchable=True, usage=no_plan),
        ), active="1")
        assert "no candidate qualifies" not in out, (
            f"the pass ranked nothing, so this tested nothing: {out!r}"
        )
        assert out.index("noplan@x.com") < out.index("full@x.com"), out
        row = next(r for r in out.splitlines() if "noplan@x.com" in r)
        assert "5h" in row and row.endswith("no plan (subscription inactive)"), out

    def test_the_panel_reads_a_rejected_probe_as_full_not_model_walled(self):
        """A refused probe puts the account at its limit (a 100% `rejected`
        window): no model choice escapes it, so the row must not read
        `rejected-walled` (dropping a model would open it)."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(model="Fable", threshold=90.0)
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "refused@x.com", switchable=True, last_good={
                "five_hour": {"pct": 10.0}, "seven_day": {"pct": 5.0},
                "scoped": [{"name": "Fable", "pct": 20.0}],
                "rejected": {"retry_after_s": 3600.0, "resets_at": None},
            }),
        ), active="1", settings=settings)
        assert "rejected-walled" not in out, out
        assert "  rejected full" in out, out

    @pytest.mark.parametrize("strategy", ["dynamic", "consume-first"])
    def test_the_full_label_is_reserved_for_actual_exhaustion(self, strategy):
        """The owner's report: a 7d window at 92% printed `7d
        full` against the configured threshold of 90 -- a claim of
        nothing-left that was false. `full` means nothing left (pct
        >= 100); a window under 100 prints no marker at all, however close
        it sits to the landing bar (a `98% >= 97%`
        form is noise).

        Parametrized so the rule holds under every strategy.
        """
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(strategy=strategy, threshold=90.0)
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("2", "hundred@x.com", switchable=True, last_good={
                "five_hour": {"pct": 0.0}, "seven_day": {"pct": 100.0},
            }),
            self._acct("3", "ninetytwo@x.com", switchable=True, last_good={
                "five_hour": {"pct": 0.0}, "seven_day": {"pct": 92.0},
            }),
            self._acct("4", "fifty@x.com", switchable=True, last_good={
                "five_hour": {"pct": 0.0}, "seven_day": {"pct": 50.0},
            }),
            self._acct("5", "ninetyeight@x.com", switchable=True, last_good={
                "five_hour": {"pct": 0.0}, "seven_day": {"pct": 98.0},
            }),
        ), active="1", settings=settings)

        rows = {
            email: next(line for line in out.split("\n") if email in line)
            for email in (
                "hundred@x.com", "ninetytwo@x.com", "fifty@x.com",
                "ninetyeight@x.com",
            )
        }
        assert "7d full" in rows["hundred@x.com"], rows["hundred@x.com"]
        for email in ("ninetytwo@x.com", "fifty@x.com", "ninetyeight@x.com"):
            assert "full" not in rows[email], rows[email]
            assert ">=" not in rows[email], rows[email]

    def test_the_panel_chips_include_the_window_its_label_names(self):
        """A row's chips and its label must read the SAME window set — a
        `model`-blocked row whose chips are a literal 5h/7d pair names the
        scoped window in its label and never prints
        it. Account #4's real values: 5h 28%, 7d 70%, Fable 91%,
        threshold 90, model Fable: the label reads `Fable-walled`, so
        the chips must show `Fable:91%` alongside `5h:28%`/`7d:70%`."""
        from claude_swap.settings import AutoSwitchSettings

        settings = AutoSwitchSettings(model="Fable", threshold=90.0)
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True),
            self._acct("4", "d@x.com", switchable=True, last_good={
                "five_hour": {"pct": 28.0}, "seven_day": {"pct": 70.0},
                "scoped": [{"name": "Fable", "pct": 91.0}],
            }),
        ), active="1", settings=settings)
        assert "Fable-walled" in out, out
        assert "Fable:91%" in out, out

    def test_panel_top_matches_the_engines_pick_under_consume_first(
        self, temp_home
    ):
        """The engine's own model-window fallback (`_rank_candidates`,
        autoswitch.py) only drops the model set under `strategy ==
        "dynamic"` (`autoswitch.py:2400`) — `best`/`consume-first` never
        rank on 5h/7d alone. The panel's `rank_models` fallback must be
        gated the same way, or under `consume-first` it names a top row
        the engine is forbidden to pick.

        Four accounts, `model="Fable"`, `threshold=90`, `strategy=
        "consume-first"`: every candidate is blocked on the model-gated
        axis (account 2 on its own 5h window, 3 and 4 only on Fable), so
        an ungated panel drops `models` and ranks 3/4 on 5h/7d alone,
        naming account 3 top. The real engine, ticked on the identical
        fleet, switches to account 2 — the panel must agree.
        """
        from tests.test_autoswitch import EngineHarness, _iso_at
        from claude_swap.autoswitch import TickOutcome
        from claude_swap.settings import AutoSwitchSettings

        h = EngineHarness(
            temp_home, model="Fable", threshold=90.0, strategy="consume-first",
        )
        for num, email in (
            (1, "a@x.invalid"), (2, "b@x.invalid"),
            (3, "c@x.invalid"), (4, "d@x.invalid"),
        ):
            h.seed(num, email)
        h.make_live("a@x.invalid", 1)

        def w(five_h, seven_d, fable, hours_out):
            d = {
                "five_hour": {"pct": five_h},
                "seven_day": {
                    "pct": seven_d,
                    "resets_at": _iso_at(h.clock.now + hours_out * 3600),
                },
            }
            if fable is not None:
                d["scoped"] = [{"name": "Fable", "pct": fable}]
            return d

        fleet = {
            "1": w(0, 91, 99, 10),
            "2": w(91, 5, None, 5),
            "3": w(20, 50, 100, 20),
            "4": w(5, 88, 95, 40),
        }
        out = h.tick_with_usage(fleet)
        assert out is TickOutcome.SWITCHED, f"expected a switch, got {out}"
        engine_pick = str(h.active_number())

        settings = AutoSwitchSettings(
            model="Fable", threshold=90.0, strategy="consume-first",
        )
        rendered = self._render(self._snap(
            self._acct("1", "a@x.invalid", switchable=True, last_good=fleet["1"]),
            self._acct("2", "b@x.invalid", switchable=True, last_good=fleet["2"]),
            self._acct("3", "c@x.invalid", switchable=True, last_good=fleet["3"]),
            self._acct("4", "d@x.invalid", switchable=True, last_good=fleet["4"]),
        ), active="1", settings=settings)
        # A row's POSITION falls back to unranked/sequence order when the
        # panel refuses to rank at all ("no candidate qualifies") -- so
        # `panel_top` alone cannot tell a real top pick from that fallback
        # naming the same account by coincidence.
        assert "no candidate qualifies" not in rendered, (
            f"the panel refused to rank at all instead of naming a top "
            f"pick: {rendered!r}"
        )
        emails = {"2": "b@x.invalid", "3": "c@x.invalid", "4": "d@x.invalid"}
        positions = {n: rendered.index(e) for n, e in emails.items()}
        panel_top = min(positions, key=positions.get)
        assert panel_top == engine_pick, (
            f"panel top={panel_top!r}, engine picked {engine_pick!r} — "
            f"panel out:\n{rendered}"
        )

    def test_panel_names_a_held_import_the_top_pick_when_the_engine_switches_to_it(
        self, temp_home, monkeypatch
    ):
        """A candidate's freshness gate (`candidate_usage_is_stale`,
        autoswitch.py) accepts a HELD reading (`cswap import-usage`) too,
        so a consume-first tick can switch to a target that is stale by
        `SERVE_TTL_S` on its own but still held. The panel's ranking
        never gated on that freshness bar at all -- `rank_switch_
        candidates` reads `decision_value()`, which already trusts a
        held row through `trust_extended` -- so it must show the held
        row as the top pick whenever the engine actually switches to it.
        Resets are real-clock future timestamps, not the engine suite's
        own FakeClock literals: the panel's own ranking runs on
        `time.time()`, and a reset already past THAT clock reads as
        unknown (`_seven_day_reset_ts`), which would refuse every
        candidate for a reason that has nothing to do with this test."""
        from unittest.mock import patch

        from claude_swap import oauth
        from claude_swap.autoswitch import TickOutcome
        from claude_swap.settings import AutoSwitchSettings
        from tests.test_autoswitch import EngineHarness, _iso_at

        monkeypatch.setattr("claude_swap.switcher._FETCH_STAGGER_S", 0)
        h = EngineHarness(temp_home, strategy="consume-first", threshold=90.0)
        for num, email in (
            (1, "a@x.invalid"), (2, "b@x.invalid"), (3, "c@x.invalid"),
        ):
            h.seed(num, email)
        h.make_live("a@x.invalid", 1)
        monkeypatch.setattr(h.switcher, "_live_session_pids", lambda *a: [])

        real_now = time.time()

        def w(five_h, seven_d, hours_out):
            return {
                "five_hour": {"pct": five_h},
                "seven_day": {
                    "pct": seven_d,
                    "resets_at": _iso_at(real_now + hours_out * 3600),
                },
            }

        # Populate the store while the active account resets soonest --
        # consume-first has nothing to switch to yet.
        view_a = {"1": w(50, 20, 24), "2": w(10, 10, 240), "3": w(10, 10, 480)}
        # The active's own refetch now reports the LATEST reset, so stored
        # #2 (adopted, held, stale by TTL) becomes the provisional pick.
        view_b = {"1": w(50, 20, 600), "2": w(10, 10, 240), "3": w(10, 10, 480)}

        def fetch_from(view):
            def fake_fetch(num, email, creds, is_active=False,
                            persist_credentials=None, **kwargs):
                value = view.get(str(num))
                return oauth.UsageOutcome(dict(value) if value else None)
            return fake_fetch

        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            side_effect=fetch_from(view_a),
        ):
            h.engine.tick()          # t0: fetches 1, 2
            h.clock.advance(60)
            h.engine.tick()          # t60: fetches 3

        # #2's reading is adopted from another machine, held for 480s more.
        h.switcher._usage_store.adopt(
            {"2": (w(10, 10, 240), 30.0)},
            {"2": ("b@x.invalid", "")}, hold_s=480.0,
        )
        # 320s past adoption (age 350s): stale by SERVE_TTL_S (180s) *and*
        # past STALE_OK_S (300s) -- trusted only through the still-live
        # hold (lifts at 480s), never through age alone.
        h.clock.advance(320)

        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            side_effect=fetch_from(view_b),
        ):
            outcome = h.engine.tick()
        assert outcome is TickOutcome.SWITCHED
        engine_pick = str(h.active_number())
        assert engine_pick == "2"  # premise: the engine picked the held row

        # The store's per-account rows the collect phase just wrote (the
        # active's own refetch to `view_b`, #2's untouched held row) --
        # what a panel polling right after that phase, still showing #1
        # active, would render.
        ident = {
            "1": ("a@x.invalid", ""), "2": ("b@x.invalid", ""),
            "3": ("c@x.invalid", ""),
        }
        entries = h.switcher._usage_store.entries(ident)

        settings = AutoSwitchSettings(strategy="consume-first", threshold=90.0)
        rendered = self._render(self._snap(
            self._acct("1", "a@x.invalid", switchable=True, usage=entries["1"]),
            self._acct("2", "b@x.invalid", switchable=True, usage=entries["2"]),
            self._acct("3", "c@x.invalid", switchable=True, usage=entries["3"]),
        ), active="1", settings=settings)
        assert "no candidate qualifies" not in rendered, (
            f"the panel refused to rank at all instead of naming a top "
            f"pick: {rendered!r}"
        )
        emails = {"2": "b@x.invalid", "3": "c@x.invalid"}
        positions = {n: rendered.index(e) for n, e in emails.items()}
        panel_top = min(positions, key=positions.get)
        assert panel_top == engine_pick, (
            f"panel top={panel_top!r}, engine picked {engine_pick!r} — "
            f"panel out:\n{rendered}"
        )

    def test_an_unranked_row_still_orders_a_known_reset_before_an_unknown_one(self):
        """When the active's own usage reading is stale (`age_s` past
        `STALE_OK_S`, `decision_value()` -> None) the ranking pass never
        runs (`trigger == "unreadable-active"`, `ordered` empty) and every
        candidate falls to the panel's fallback key -- which must still
        order a known 7-day reset before an unknown one
        (`_seven_day_reset_ts`, `+inf` for unknown), never the account
        NUMBER STRING: an unknown-reset account ("2") must not sort above
        a known, soon-reset one ("3").
        """
        stale_active = UsageEntry(
            last_good={
                "five_hour": {"pct": 20.0},
                "seven_day": {"pct": 20.0, "resets_at": _iso_in(8 * 86400)},
            },
            fetched_at=time.time() - STALE_OK_S - 100.0,
            age_s=STALE_OK_S + 100.0,
        )
        unknown = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 10.0}}
        known_soon = {
            "five_hour": {"pct": 10.0},
            "seven_day": {"pct": 10.0, "resets_at": _iso_in(5 * 86400)},
        }
        out = self._render(self._snap(
            self._acct("1", "a@x.com", switchable=True, usage=stale_active),
            self._acct("2", "b@x.com", switchable=True, last_good=unknown),
            self._acct("3", "c@x.com", switchable=True, last_good=known_soon),
        ), active="1")
        # CONTROL that the ranking pass really never ran -- else `ordered_
        # rank` could supply this same order for an unrelated reason and
        # the assertion below would cover nothing.
        assert "not previewed (active status unknown)" in out, (
            f"the ranking pass ran after all, so this test proves nothing "
            f"about the fallback key: {out!r}"
        )
        positions = {n: out.index(e) for n, e in
                     {"2": "b@x.com", "3": "c@x.com"}.items()}
        panel_top = min(positions, key=positions.get)
        assert panel_top == "3", (
            f"panel put the unknown-reset account on top ({panel_top!r}) "
            f"while the active account's own reset is stale and unknown to "
            f"the engine -- panel out:\n{out}"
        )


@pytest.mark.asyncio
class TestNeedsLoginIsReported:
    """Landing on a credential-less slot logs the machine OUT.

    `switch_to` reports that with `needsLogin`, and the notification path read
    only `switched` — so the one switch that leaves the user unable to work
    announced itself exactly like a working one.
    """

    class _EmptySlotSwitcher(FakeSwitcher):
        def switch_to(
            self,
            identifier: str,
            json_output: bool = False,
            force: bool = False,
            manual_source: str | None = None,
        ) -> dict:
            payload = super().switch_to(identifier, json_output, force, manual_source)
            payload["needsLogin"] = True
            payload["reason"] = "switched-needs-login"
            payload["message"] = (
                f"Switched to Account-{identifier} "
                f"(user{identifier}@example.com) — no stored login; run /login"
            )
            return payload

    async def test_the_switch_notification_says_a_login_is_needed(self, tmp_path):
        fake = self._EmptySlotSwitcher(
            [make_account("1", active=True), make_account("2")], tmp_path
        )
        app = make_app(fake)
        seen: list[tuple[str, dict]] = []
        async with app.run_test() as pilot:
            await settle(pilot)
            app.notify = lambda msg, **kw: seen.append((str(msg), kw))
            app.do_switch("2")
            await settle(pilot)

        assert seen, "the switch produced no notification at all"
        body = " ".join(m for m, _ in seen)
        assert "/login" in body, (
            f"a switch that logged the machine out reported a plain success: "
            f"{seen!r}"
        )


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


def _blackout_fleet(h, **over) -> dict:
    """Fable is full on every account; 2 resets first, 1 is active."""
    from tests.test_autoswitch import _xw_fable

    return {
        "1": _xw_fable(h, 10.0, 32.0, 6 * 86400),
        "2": _xw_fable(h, 10.0, 60.0, 40 * 3600),
        "3": _xw_fable(h, 10.0, 10.0, 6.5 * 86400),
        "4": _xw_fable(h, 100.0, 100.0, 6.9 * 86400),
        **over,
    }


def _panel_of(h, entries, active="1"):
    """The "Next best" ranking of ``entries`` on the state file and the account
    settings as they stand."""
    policies = h.switcher.account_policies()
    snap = AccountsSnapshot(
        accounts=[
            make_account(
                int(n), active=n == active, entry=e,
                disabled=h.switcher.is_account_disabled(n),
                policy=policies.get(n, AccountPolicy()),
            )
            for n, e in entries.items()
        ],
        active_number=active, taken_at=0.0,
    )
    state = tui_data.read_engine_state(h.switcher.backup_dir)
    return tui_data.rank_switch_candidates(snap, h.settings, h.clock.now, active, state=state)


def _entries(h, fleet) -> dict:
    return {
        n: UsageEntry(last_good=v, fetched_at=h.clock.now, age_s=0.0)
        for n, v in fleet.items()
    }


@pytest.mark.parametrize("case", [
    "full", "a-peer-at-98", "the-active-at-98", "a-peer-at-96", "a-peer-at-93",
    "disabled", "capped", "quarantined",
])
def test_dynamic_panel_names_the_ticks_primary_in_a_fleet_wide_model_blackout(
    temp_home, case
):
    """The panel prices the primary as the tick does, and still lists the rest
    behind it. A peer ends a blackout with over six points of room on the model; an
    account no switch may land on ends none, however open its model window."""
    from claude_swap.autoswitch import TickOutcome
    from tests.test_autoswitch import _xw_fable, _xw_harness

    h = _xw_harness(temp_home, model="Fable")
    h.clock.now = time.time()
    lands, over = 2, {}
    if case == "a-peer-at-98":
        over = {"3": _xw_fable(h, 10.0, 10.0, 6.5 * 86400, fable=98.0)}
    elif case == "the-active-at-98":
        over = {"1": _xw_fable(h, 10.0, 32.0, 6 * 86400, fable=98.0)}
    elif case == "a-peer-at-96":
        over = {"3": _xw_fable(h, 10.0, 10.0, 6.5 * 86400, fable=96.0)}
    elif case == "a-peer-at-93":
        lands, over = 3, {"3": _xw_fable(h, 10.0, 10.0, 6.5 * 86400, fable=93.0)}
    elif case != "full":
        over = {"4": _xw_fable(h, 10.0, 60.0, 4 * 86400, fable=5.0)}
    if case == "disabled":
        h.switcher.set_account_disabled("4", True)
    elif case == "capped":
        h.switcher.set_account_weekly_cap("4", 50)
    elif case == "quarantined":
        h.engine._quarantine("4", "acct4@example.invalid", "invalid_grant")
    fleet = _blackout_fleet(h, **over)
    ordered, key, *_ = _panel_of(h, _entries(h, fleet))
    assert h.tick_with_usage(fleet) is TickOutcome.SWITCHED
    assert h.active_number() == lands
    assert ordered[0] == str(lands)
    assert key.startswith("expiring window, then ") is (lands == 2)


def test_dynamic_panel_reads_the_active_on_5h_and_7d_through_a_dip(temp_home):
    """2, full on the model, is active and 1 reads 96 under a line of 97: still a
    blackout, so the panel's trigger is the tick's healthy one, not `at-limit`."""
    from claude_swap.autoswitch import TickOutcome
    from tests.test_autoswitch import _xw_fable, _xw_harness

    h = _xw_harness(temp_home, model="Fable", threshold=97.0)
    h.clock.now = time.time()
    h.make_live("acct2@example.invalid", 2)
    fleet = _blackout_fleet(h, **{"1": _xw_fable(h, 10.0, 32.0, 6 * 86400, fable=96.0)})
    fleet["3"] = fleet["4"]
    _ordered, _key, trigger, unmodeled = _panel_of(h, _entries(h, fleet), active="2")
    assert h.tick_with_usage(fleet) is TickOutcome.NO_ACTION
    assert (trigger, unmodeled) == ("dynamic-healthy", False)


def test_dynamic_panel_asks_the_account_left_blind_nothing_of_a_blackout(temp_home):
    from tests.test_autoswitch import (
        TestActiveStaleLanding, _left_blind_state, _xw_fable, _xw_harness,
    )

    h = _xw_harness(temp_home, model="Fable")
    h.clock.now = time.time()
    _left_blind_state(h, left=2, landed_on=1)
    fleet = _blackout_fleet(h, **{
        "2": _xw_fable(h, 10.0, 60.0, 40 * 3600, fable=50.0),
        "3": _xw_fable(h, 10.0, 10.0, 3 * 86400),
    })
    entries = _entries(h, fleet)
    entries["2"] = TestActiveStaleLanding._blind(fleet["2"], h.clock.now)
    ordered, key, *_ = _panel_of(h, entries)
    h.tick_with_entries(entries)
    assert (h.active_number(), ordered[0]) == (3, "3")
    assert key.startswith("expiring window, then ")


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_pilot")
async def test_next_best_shows_the_primary_of_a_model_blackout(tmp_path, fake_engine):
    """Fable is full or nearly so everywhere (3 has 4 points): the screen lists the
    account resetting first, 2, under the expiring-window header."""
    import json
    from types import SimpleNamespace

    from textual.widgets import Static

    from tests.test_autoswitch import _xw_fable

    h = SimpleNamespace(clock=SimpleNamespace(now=time.time()))
    fleet = _blackout_fleet(h, **{"3": _xw_fable(h, 10.0, 10.0, 6.5 * 86400, fable=96.0)})
    (tmp_path / "settings.json").write_text(json.dumps({
        "schemaVersion": 1, "autoswitch": {"model": "Fable", "strategy": "dynamic"},
    }))
    accounts = [
        make_account(int(n), active=n == "1", entry=e)
        for n, e in _entries(h, fleet).items()
    ]
    app = make_app(FakeSwitcher(accounts, tmp_path))
    async with app.run_test(size=(200, 40)) as pilot:
        await push_auto(app)
        await settle(pilot)
        header, first, *_ = app.screen.query_one("#candidates", Static).render().plain.split("\n")
    assert header.startswith("Next best (expiring window, then "), header
    assert "user2@example.com" in first, first


def test_dynamic_panel_reads_a_blind_active_in_a_blackout_as_the_tick_does(temp_home):
    from tests.test_autoswitch import TestActiveStaleLanding, _xw_fable, _xw_harness

    h = _xw_harness(temp_home, model="Fable")
    h.clock.now = time.time()
    fleet = _blackout_fleet(h, **{"1": _xw_fable(h, 10.0, 95.0, 4 * 86400)})
    entries = _entries(h, fleet)
    entries["1"] = TestActiveStaleLanding._blind(fleet["1"], h.clock.now)
    ordered, _key, trigger, unmodeled = _panel_of(h, entries)
    h.tick_with_entries(entries)
    assert [e.reason for e in h.events if e.kind == "no-switch"] == ["active-usage-stale"]
    assert (ordered, trigger, unmodeled) == ([], "active-stale", True)


@pytest.mark.parametrize("by_hand", [True, False], ids=["hand-stand", "held-primary"])
def test_dynamic_panel_lists_no_escape_for_an_active_the_tick_holds_in_a_blackout(
    temp_home, by_hand
):
    """The active stands (the user's choice, or it is the primary): the list is the
    rotation's order, not the walled escape's."""
    from claude_swap.autoswitch import TickOutcome
    from tests.test_autoswitch import _xw_fable, _xw_harness

    h = _xw_harness(temp_home, model="Fable")
    h.clock.now = time.time()
    active = "1"
    fleet = _blackout_fleet(h, **{"1": _xw_fable(h, 10.0, 32.0, 20 * 3600)})
    if by_hand:
        h.switcher.switch_to("3", json_output=True, manual_source="cli")
        active = "3"
        del fleet["3"]["seven_day"]["resets_at"]
    entries = _entries(h, fleet)
    ordered, key, trigger, _unmodeled = _panel_of(h, entries, active=active)
    assert h.tick_with_entries(entries) is TickOutcome.NO_ACTION
    assert trigger == "dynamic-healthy"
    assert ordered
    assert key == "7d reset within 24h, then most room"


def _hand_held_fleet(temp_home):
    """A dynamic fleet whose user switched to 3; 2 resets in 3 h with 39 points."""
    from tests.test_autoswitch import _xw, _xw_harness

    h = _xw_harness(temp_home)
    h.clock.now = time.time()
    h.switcher.switch_to("3", json_output=True, manual_source="tui")
    return h, {
        "1": _xw(h, 10.0, 32.0, 6 * 86400),
        "2": _xw(h, 10.0, 60.0, 3 * 3600),
        "3": _xw(h, 10.0, 10.0, 5 * 86400),
        "4": _xw(h, 100.0, 100.0, 6.9 * 86400),
    }


@pytest.mark.parametrize(("burn", "moves"), [(30.0, False), (20.0, True)])
def test_dynamic_panel_agrees_with_the_tick_on_a_hand_switch(temp_home, burn, moves):
    from tests.test_autoswitch import _xw_burn

    h, fleet = _hand_held_fleet(temp_home)
    _xw_burn(h, burn)
    snap = AccountsSnapshot(
        accounts=[
            make_account(
                int(num), active=num == "3",
                entry=UsageEntry(last_good=value, fetched_at=h.clock.now, age_s=0.0),
            )
            for num, value in fleet.items()
        ],
        active_number="3", taken_at=0.0,
    )
    ordered, key, *_ = tui_data.rank_switch_candidates(
        snap, h.settings, h.clock.now, "3",
        state=tui_data.read_engine_state(h.switcher.backup_dir),
    )
    h.tick_with_usage(fleet)
    assert h.active_number() == (2 if moves else 3)
    assert key.startswith("expiring window") is moves, (ordered, key)
    if moves:
        assert ordered[0] == "2", ordered


@pytest.mark.asyncio
async def test_the_engine_log_says_why_a_hand_switch_holds(temp_home, tmp_path, fake_engine):
    from textual.widgets import RichLog

    h, fleet = _hand_held_fleet(temp_home)
    h.tick_with_usage(fleet)
    hold = [e for e in h.events if isinstance(e, NoSwitchEvent)][-1]
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(200, 40)) as pilot:
        await push_auto(app)
        app.screen._on_engine_event(hold)
        await pilot.pause()
        shown = " ".join(
            line.text.strip() for line in app.screen.query_one("#event-log", RichLog).lines
        )
        assert "you switched here by hand" in shown, shown
        assert "pts to 99%" in shown, shown
