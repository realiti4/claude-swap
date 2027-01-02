"""Codex UI tests use an in-memory profile store and never run Codex."""

import sys
from dataclasses import dataclass, replace
from pathlib import Path
from queue import Queue
from threading import get_ident
from types import ModuleType, SimpleNamespace

import pytest

import claude_swap
from claude_swap import codex_views as views


@dataclass(frozen=True)
class Profile:
    name: str
    active: bool
    enabled: bool
    home: Path


@pytest.fixture
def backend(monkeypatch, tmp_path):
    rows = [
        Profile("work", True, True, tmp_path / "work"),
        Profile("personal", False, False, tmp_path / "personal"),
    ]
    calls = []
    profiles = ModuleType("claude_swap.codex_profiles")
    cli = ModuleType("claude_swap.codex_cli")

    class ProfileError(Exception):
        pass

    def switch(name, *, expected_home):
        assert expected_home == tmp_path / name
        calls.append(("switch", name))
        if not any(row.name == name and row.enabled for row in rows):
            raise ProfileError("private backend details")
        rows[:] = [replace(row, active=row.name == name) for row in rows]

    def set_enabled(name, enabled, *, expected_home):
        assert expected_home == tmp_path / name
        calls.append(("enabled", name, enabled))
        rows[:] = [
            replace(row, enabled=enabled) if row.name == name else row for row in rows
        ]

    def snapshot():
        calls.append(("quota",))
        return [
            (
                row,
                {
                    "windows": {"5h": {"usedPercent": 25, "resetsAt": 2000}},
                    "creditBalance": "12",
                }
                if row.enabled
                else None,
            )
            for row in rows
        ]

    profiles.profiles = rows.copy
    profiles.switch = switch
    profiles.set_enabled = set_enabled
    profiles.ProfileError = ProfileError
    cli.snapshot = snapshot
    monkeypatch.setattr(claude_swap, "codex_profiles", profiles, raising=False)
    monkeypatch.setitem(sys.modules, profiles.__name__, profiles)
    monkeypatch.setitem(sys.modules, cli.__name__, cli)
    monkeypatch.setattr(views, "time", lambda: 1000)
    return SimpleNamespace(rows=rows, calls=calls, profiles=profiles, cli=cli)


@pytest.mark.asyncio
async def test_tui_keyboard_switch_and_explicit_quota(backend):
    from textual.widgets import OptionList, Static

    app = views._tui_app()
    async with app.run_test(size=(40, 15)) as pilot:
        await app.workers.wait_for_complete()
        options = app.query_one(OptionList)
        status = app.query_one("#status", Static)
        assert "work (Active)" in str(options.get_option("work").prompt)
        assert "personal (Disabled)" in str(options.get_option("personal").prompt)
        assert "Quota not checked" in str(options.get_option("work").prompt)
        await pilot.press("down", "enter")
        assert "disabled" in str(status.content)
        assert backend.calls == []

        await pilot.press("e")
        await app.workers.wait_for_complete()
        assert options.highlighted_option.id == "personal"
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        assert "personal (Active)" in str(options.get_option("personal").prompt)
        assert backend.calls == [("enabled", "personal", True), ("switch", "personal")]

        await pilot.press("r")
        await app.workers.wait_for_complete()
        assert "5h: 75% left, Credits: 12" in str(options.get_option("personal").prompt)
        assert backend.calls[-1] == ("quota",)
        await pilot.press("q")


def test_failed_refresh_replaces_previous_quota_and_recovers(monkeypatch, backend):
    view = views._refresh()
    row = view.rows[0]
    snapshot = backend.cli.snapshot

    def fail():
        raise backend.profiles.ProfileError("private backend details")

    monkeypatch.setattr(backend.cli, "snapshot", fail)
    view.apply(views._refresh())
    assert view.rows[0] == row
    assert view.quota_label(row) == "Quota unavailable"
    assert view.message == "Could not refresh quota. Try again."
    monkeypatch.setattr(backend.cli, "snapshot", snapshot)
    view.apply(views._refresh())
    assert "75% left" in view.quota_label(row)
    monkeypatch.setattr(views, "time", lambda: 2000)
    assert view.quota_label(row) == "Quota expired; refresh"


def test_tui_noninteractive(monkeypatch, capsys):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert views.tui() == 1
    assert "interactive terminal" in capsys.readouterr().err


def test_menubar_platform_and_dependency_errors(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    assert views.menubar() == 1
    assert "only on macOS" in capsys.readouterr().err
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "rumps", None)
    assert views.menubar() == 1
    assert "claude-swap[menubar]" in capsys.readouterr().err


def test_menubar_actions_and_safe_failure(monkeypatch, backend):
    main_thread = get_ident()
    completions = Queue()
    checked = []
    monkeypatch.setattr(sys, "platform", "darwin")

    def call_after(callback, *args):
        assert get_ident() != main_thread
        completions.put((callback, args))

    def finish():
        callback, args = completions.get(timeout=5)
        callback(*args)

    class Menu(list):
        def add(self, item):
            assert get_ident() == main_thread
            self.append(item)

    class MenuItem(Menu):
        def __init__(self, title):
            self.title = title
            self.callback = None

        def set_callback(self, callback):
            assert get_ident() == main_thread
            self.callback = callback

    class App:
        def __init__(self, name, title, quit_button):
            assert quit_button is None
            assert title == "Codex"
            self.menu = Menu()

        def run(self):
            assert self.menu[0].title == "Loading profiles…"
            finish()
            status, work, personal, refresh, quit_item = self.menu
            assert quit_item.title == "Quit" and callable(quit_item.callback)
            assert "work (Active)" in work.title
            assert "personal (Disabled)" in personal.title
            assert work[0].callback is personal[0].callback is None
            assert backend.calls == []

            refresh.callback(refresh)
            assert status.title == "Refreshing quota…"
            assert refresh.callback is None
            finish()
            assert "75% left" in work.title
            assert "Quota unavailable" in personal.title

            personal[1].callback(personal[1])
            finish()
            assert personal[1].title == "Disable profile"
            personal[0].callback(personal[0])
            finish()
            assert "personal (Active)" in personal.title

            def fail(_, *, expected_home):
                raise backend.profiles.ProfileError("private backend details")

            backend.profiles.switch = fail
            work[0].callback(work[0])
            finish()
            assert "Could not switch" in status.title
            assert "private backend details" not in status.title
            assert "personal (Active)" in personal.title
            checked.append(True)

    rumps = ModuleType("rumps")
    rumps.App, rumps.MenuItem = App, MenuItem
    helpers = ModuleType("PyObjCTools.AppHelper")
    helpers.callAfter = call_after
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setitem(sys.modules, "PyObjCTools.AppHelper", helpers)
    assert views.menubar() == 0
    assert checked == [True]
    assert backend.calls == [
        ("quota",),
        ("enabled", "personal", True),
        ("switch", "personal"),
    ]
