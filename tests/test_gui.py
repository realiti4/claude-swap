"""Tests for the graphical window (``cswap gui``): cards, actions, terminals, CLI."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import cli, gui, oauth
from claude_swap.exceptions import ValidationError
from claude_swap.gui import model
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountPolicy, AccountSnapshot, AccountsSnapshot
from claude_swap.usage_store import UsageEntry


def _iso(hours: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _account(number: str = "2", usage: UsageEntry | None = None, **fields) -> AccountSnapshot:
    values = dict(
        number=number,
        email=f"user{number}@example.com",
        org_name="",
        org_uuid="",
        is_active=False,
        kind="oauth",
        switchable=True,
        usage=usage or UsageEntry(),
    )
    values.update(fields)
    return AccountSnapshot(**values)


def _reading(age_s: float = 0.0, **fields) -> UsageEntry:
    return UsageEntry(
        last_good={
            "five_hour": {"pct": 38.0, "resets_at": _iso(2)},
            "seven_day": {"pct": 95.0, "resets_at": _iso(100)},
        },
        fetched_at=time.time() - age_s,
        age_s=age_s,
        **fields,
    )


class TestCardFor:
    def test_measured_account(self):
        card = model.card_for(_account(usage=_reading(), alias="dev", is_active=True))
        assert (card.title, card.alias, card.active) == ("dev", "dev", True)
        assert card.badges == ("personal",)
        assert [(bar.label, bar.pct) for bar in card.bars] == [("5h", 38.0), ("7d", 95.0)]
        assert card.bars[0].detail.startswith("resets ")
        assert card.note is None
        assert card.login is None
        assert not card.relogin

    def test_title_falls_back_to_email(self):
        assert model.card_for(_account("4")).title == "user4@example.com"

    def test_org_plan_and_disabled_badges(self):
        card = model.card_for(_account(
            org_name="Acme",
            disabled=True,
            subscription_plan={"plan": {"planDisplayName": "Ultra"}, "fetchedAt": time.time()},
        ))
        assert card.badges == ("Acme", "Ultra", "disabled")
        assert card.disabled

    def test_setup_token_without_usage_says_why(self):
        card = model.card_for(_account(usage=UsageEntry(last_error="setup-token")))
        assert card.note.startswith(
            "usage unavailable (setup-tokens cannot read the usage endpoint"
        )
        assert card.bars == ()

    def test_dead_login_offers_sign_in_for_that_slot(self):
        card = model.card_for(_account("3", usage=UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)))
        assert card.relogin
        assert card.note.endswith("cswap login 3")

    def test_api_key_account(self):
        card = model.card_for(_account(kind="api_key", usage=UsageEntry(sentinel=USAGE_API_KEY)))
        assert "API key" in card.badges
        assert card.kind == "api_key"
        assert card.note == "API key (no quota)"

    def test_old_reading_after_a_failed_fetch_says_so(self):
        card = model.card_for(_account(usage=_reading(age_s=7200, last_error="http-429")))
        assert card.note == "last read 2h ago (http-429)"
        assert len(card.bars) == 2


class TestSwitchLines:
    def test_one_line_marks_every_window(self):
        card = model.card_for(_account(usage=_reading()), threshold=90.0)
        assert [bar.line for bar in card.bars] == [90.0, 90.0]

    def test_weekly_line_marks_the_weekly_window(self):
        card = model.card_for(_account(usage=_reading()), 90.0, 97.0)
        assert [bar.line for bar in card.bars] == [90.0, 97.0]

    def test_account_threshold_replaces_the_global_one(self):
        acc = _account(usage=_reading(), policy=AccountPolicy(threshold=80.0, priority=5))
        assert [bar.line for bar in model.card_for(acc, 90.0).bars] == [80.0, 80.0]
        assert [bar.line for bar in model.card_for(acc, 90.0, 97.0).bars] == [80.0, 97.0]
        card = model.card_for(acc, 90.0)
        assert (card.threshold, card.priority) == (80.0, 5)

    def test_no_settings_no_line(self):
        assert [bar.line for bar in model.card_for(_account(usage=_reading())).bars] == [None, None]


class TestLoginExpiry:
    def test_a_login_due_soon_is_announced(self):
        expires = time.time() + oauth.LOGIN_DUE_WITHIN_S / 2
        card = model.card_for(_account(usage=_reading(), login_expires_at=expires))
        assert card.login.startswith("login expires ")
        assert not card.relogin

    def test_an_expired_login_offers_sign_in(self):
        card = model.card_for(_account(usage=_reading(), login_expires_at=time.time() - 60))
        assert card.login.startswith("login expired ")
        assert card.relogin

    def test_a_distant_expiry_says_nothing(self):
        expires = time.time() + oauth.LOGIN_DUE_WITHIN_S * 2
        assert model.card_for(_account(login_expires_at=expires)).login is None


class TestActions:
    def test_add_token_aliases_the_slot_it_landed_in(self):
        switcher = MagicMock()
        switcher.add_account_from_token.return_value = "4"
        model.add_token(switcher, " sk-ant-oat01-x ", "", " work ")
        switcher.add_account_from_token.assert_called_once_with(
            token="sk-ant-oat01-x", email=None, slot=None, assume_yes=True
        )
        switcher.set_alias.assert_called_once_with("4", "work")

    def test_add_token_passes_the_email_label(self):
        switcher = MagicMock()
        model.add_token(switcher, "sk-ant-oat01-x", "me@example.com")
        assert switcher.add_account_from_token.call_args.kwargs["email"] == "me@example.com"
        switcher.set_alias.assert_not_called()

    def test_nothing_stored_means_no_alias(self):
        switcher = MagicMock()
        switcher.add_account_from_token.return_value = None
        model.add_token(switcher, "sk-ant-oat01-x", alias="work")
        switcher.set_alias.assert_not_called()

    @pytest.mark.parametrize("token", ["", "   ", "-"])
    def test_add_token_refuses_a_value_that_would_prompt(self, token):
        switcher = MagicMock()
        with pytest.raises(ValidationError):
            model.add_token(switcher, token)
        switcher.add_account_from_token.assert_not_called()

    def test_rename_alias_sets_or_clears(self):
        switcher = MagicMock()
        model.rename_alias(switcher, "2", " dev ")
        switcher.set_alias.assert_called_once_with("2", "dev")
        model.rename_alias(switcher, "2", "  ")
        switcher.unset_alias.assert_called_once_with("2")

    def test_save_policy_sets_both(self):
        switcher = MagicMock()
        model.save_policy(switcher, "2", " 85 ", "100")
        switcher.set_account_threshold.assert_called_once_with("2", "85")
        switcher.set_account_priority.assert_called_once_with("2", "100")

    def test_save_policy_empty_fields_restore_defaults(self):
        switcher = MagicMock()
        model.save_policy(switcher, "2", "", " ")
        switcher.set_account_threshold.assert_called_once_with("2", None)
        switcher.set_account_priority.assert_called_once_with("2", None)

    @pytest.mark.parametrize("threshold, priority", [("150", ""), ("85", "x"), ("abc", "5")])
    def test_save_policy_checks_both_before_writing_either(self, threshold, priority):
        switcher = MagicMock()
        with pytest.raises(ValidationError):
            model.save_policy(switcher, "2", threshold, priority)
        switcher.set_account_threshold.assert_not_called()
        switcher.set_account_priority.assert_not_called()


class TestRunning:
    def test_groups_instances_by_kind_and_folder(self, monkeypatch):
        monkeypatch.setattr(model, "abbreviate_path", lambda p: p)
        sessions = [
            SimpleNamespace(entrypoint="cli", cwd="/w/a"),
            SimpleNamespace(entrypoint="cli", cwd="/w/a"),
        ]
        ides = [SimpleNamespace(ide_name="Visual Studio Code", workspace_folders=["/w/b"])]
        summary = model.running_summary(sessions, ides)
        assert summary.startswith("Running: ")
        assert "in /w/a (2)" in summary and "in /w/b" in summary

    def test_nothing_running(self):
        assert model.running_summary([], []) is None

    def test_only_the_active_card_carries_it(self):
        assert model.card_for(_account("1", is_active=True), running="Running: x").running == "Running: x"
        assert model.card_for(_account("2"), running="Running: x").running is None


class TestTokenSlot:
    @pytest.mark.parametrize("text, slot", [("", None), (" 3 ", 3)])
    def test_parse_slot(self, text, slot):
        assert model.parse_slot(text) == slot

    @pytest.mark.parametrize("text", ["0", "-1", "two", "1.5"])
    def test_parse_slot_refuses(self, text):
        with pytest.raises(ValidationError):
            model.parse_slot(text)

    def test_add_token_into_a_slot(self):
        switcher = MagicMock()
        model.add_token(switcher, "sk-ant-oat01-x", slot="3")
        assert switcher.add_account_from_token.call_args.kwargs["slot"] == 3


class TestSettings:
    def _field(self, tmp_path, key):
        return next(f for f in model.setting_fields(tmp_path) if f.spec.dotted == key)

    def test_fields_show_set_values_and_defaults(self, tmp_path):
        from claude_swap.settings import set_setting

        set_setting(tmp_path, "autoswitch.threshold", "85")
        field = self._field(tmp_path, "autoswitch.threshold")
        assert (field.text, field.default) == ("85", "90")
        assert self._field(tmp_path, "autoswitch.cooldownSeconds").text == ""

    def test_save_writes_only_what_changed(self, tmp_path):
        from claude_swap.settings import set_setting

        set_setting(tmp_path, "autoswitch.threshold", "85")
        edits = {f.spec.dotted: f.text for f in model.setting_fields(tmp_path)}
        assert model.save_settings(tmp_path, edits) == []
        edits["autoswitch.strategy"] = "weekly-first"
        edits["autoswitch.threshold"] = ""
        assert sorted(model.save_settings(tmp_path, edits)) == [
            "autoswitch.strategy", "autoswitch.threshold",
        ]
        assert self._field(tmp_path, "autoswitch.strategy").text == "weekly-first"
        assert self._field(tmp_path, "autoswitch.threshold").text == ""

    def test_one_bad_value_saves_nothing(self, tmp_path):
        from claude_swap.exceptions import ClaudeSwitchError

        edits = {"autoswitch.strategy": "weekly-first", "autoswitch.threshold": "150"}
        with pytest.raises(ClaudeSwitchError):
            model.save_settings(tmp_path, edits)
        assert self._field(tmp_path, "autoswitch.strategy").text == ""


class TestFoldersAndStash:
    def test_map_list_and_unmap_a_folder(self, tmp_path, capsys):
        switcher = MagicMock(backup_dir=tmp_path)
        switcher.resolve_account.return_value = ("2", "me@example.com", "org-1")
        switcher.slot_for_directory.return_value = ("2", "me@example.com")
        folder = str(tmp_path / "work")

        model.map_folder(switcher, folder, "2")
        rows = model.mapping_rows(switcher)
        assert len(rows) == 1 and rows[0][1].endswith("account 2 (me@example.com)")

        model.unmap_folder(switcher, rows[0][0])
        assert model.mapping_rows(switcher) == []

    def test_a_removed_account_is_named(self, tmp_path):
        switcher = MagicMock(backup_dir=tmp_path)
        switcher.resolve_account.return_value = ("2", "me@example.com", "")
        model.map_folder(switcher, str(tmp_path), "2")
        switcher.slot_for_directory.return_value = (None, "me@example.com")
        assert model.mapping_rows(switcher)[0][1].endswith("me@example.com (account removed)")

    def test_stashed_credentials(self):
        switcher = MagicMock()
        switcher.list_unclaimed_credentials.return_value = {
            "b": {"configSlot": "2", "reason": "foreign"},
            "a": {},
        }
        assert model.unclaimed_rows(switcher) == [
            ("a", "a  slot ?  orphaned (no manifest row)"),
            ("b", "b  slot 2  foreign"),
        ]
        model.drop_unclaimed(switcher, "b")
        switcher._store._remove_unclaimed_credential.assert_called_once_with("b")

    @pytest.mark.parametrize("text, hold", [("", None), ("0", 0.0), (" 600 ", 600.0)])
    def test_parse_hold(self, text, hold):
        assert model.parse_hold(text) == hold

    @pytest.mark.parametrize("text", ["-5", "soon"])
    def test_parse_hold_refuses(self, text):
        with pytest.raises(ValidationError):
            model.parse_hold(text)

    def test_import_usage_readings_passes_the_hold(self, monkeypatch):
        calls = []
        monkeypatch.setattr(model, "import_usage", lambda s, p, hold_s: calls.append((p, hold_s)))
        model.import_usage_readings(MagicMock(), "usage.json", "600")
        assert calls == [("usage.json", 600.0)]


class TestTerminal:
    @pytest.fixture(autouse=True)
    def _program(self, monkeypatch):
        monkeypatch.setattr(model, "resolve_program", lambda: ["/opt/cswap"])

    @pytest.fixture
    def written(self, monkeypatch):
        files = {}
        monkeypatch.setattr(
            model, "atomic_write_text", lambda path, text, **kw: files.update({path: (text, kw)})
        )
        return files

    def test_windows_runs_a_pausing_script_in_a_new_console(self, monkeypatch, tmp_path, written):
        monkeypatch.setattr(sys, "platform", "win32")
        popen = MagicMock()
        monkeypatch.setattr(subprocess, "Popen", popen)

        assert model.open_terminal(tmp_path, ["run", "2"], "run-2")

        script = tmp_path / "gui-run-2.cmd"
        assert written == {script: ("@echo off\r\n/opt/cswap run 2\r\npause\r\n", {})}
        assert popen.call_args.args[0] == ["cmd", "/c", str(script)]
        assert popen.call_args.kwargs["creationflags"] == getattr(
            subprocess, "CREATE_NEW_CONSOLE", 0x10
        )

    def test_macos_opens_an_executable_command_file(self, monkeypatch, tmp_path, written):
        monkeypatch.setattr(sys, "platform", "darwin")
        run = MagicMock()
        monkeypatch.setattr(subprocess, "run", run)

        assert model.open_terminal(tmp_path, ["login", "2"], "login-2")

        script = tmp_path / "gui-login-2.command"
        text, kw = written[script]
        assert text.startswith("#!/bin/sh\n/opt/cswap login 2; printf ")
        assert kw == {"mode": 0o700}
        run.assert_called_once_with(["open", str(script)], check=True)

    def test_linux_uses_the_first_terminal_found(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(
            model.shutil, "which",
            lambda name: "/usr/bin/konsole" if name == "konsole" else None,
        )
        popen = MagicMock()
        monkeypatch.setattr(subprocess, "Popen", popen)

        assert model.open_terminal(tmp_path, ["login"], "login")

        argv = popen.call_args.args[0]
        assert argv[:4] == ["/usr/bin/konsole", "-e", "sh", "-c"]
        assert argv[4].startswith("/opt/cswap login;")
        assert argv[4].endswith("read _")

    def test_linux_without_a_terminal_reports_it(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(model.shutil, "which", lambda name: None)
        popen = MagicMock()
        monkeypatch.setattr(subprocess, "Popen", popen)

        assert not model.open_terminal(tmp_path, ["login"], "login")
        popen.assert_not_called()

    @pytest.mark.parametrize(
        "platform, expected",
        [("linux", "'/opt/my tools/cswap' run 2"), ("win32", '"/opt/my tools/cswap" run 2')],
    )
    def test_command_line_is_quoted_for_the_platform(self, monkeypatch, platform, expected):
        monkeypatch.setattr(model, "resolve_program", lambda: ["/opt/my tools/cswap"])
        monkeypatch.setattr(sys, "platform", platform)
        assert model.command_line(["run", "2"]) == expected


class TestRun:
    def test_missing_tkinter_names_the_fix(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "tkinter", None)
        assert gui.run(MagicMock()) == 1
        err = capsys.readouterr().err
        assert "python3-tk" in err and "cswap tui" in err

    def test_no_display_points_at_the_tui(self, monkeypatch, capsys):
        tkinter = pytest.importorskip("tkinter")

        def no_display():
            raise tkinter.TclError("no display name and no $DISPLAY environment variable")

        monkeypatch.setattr(tkinter, "Tk", no_display)
        assert gui.run(MagicMock()) == 1
        assert "cswap tui" in capsys.readouterr().err


def test_cli_gui_subcommand_opens_the_window():
    with patch("claude_swap.cli.ClaudeAccountSwitcher") as switcher_cls, \
         patch("claude_swap.gui.run", return_value=0) as run, \
         patch.object(sys, "argv", ["cswap", "gui"]), \
         patch("os.geteuid", return_value=1000, create=True):
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
    assert excinfo.value.code == 0
    run.assert_called_once_with(switcher_cls.return_value)


def _widgets(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _widgets(child)


def _destroyed(root) -> bool:
    import tkinter

    try:
        return not root.winfo_exists()
    except tkinter.TclError:
        return True


def _pump(root, until, seconds: float = 10.0) -> None:
    """Run the Tk loop until ``until()`` holds or the root is destroyed."""
    import tkinter

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not _destroyed(root):
        try:
            root.update()
        except tkinter.TclError:
            return
        if until():
            return
        time.sleep(0.01)


def test_every_dialog_opens_and_closes(tmp_path):
    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError:
        pytest.skip("no display")
    from claude_swap.gui import dialogs

    def close_when_shown():
        shown = [
            w for w in root.winfo_children()
            if isinstance(w, tkinter.Toplevel) and w.winfo_viewable()
        ]
        for dialog in shown:
            dialog.destroy()
        if not shown:
            root.after(20, close_when_shown)

    try:
        for open_dialog in (
            lambda: dialogs.TokenDialog(root, title="Add setup token"),
            lambda: dialogs.PolicyDialog(root, model.card_for(_account()), 90.0),
            lambda: dialogs.SettingsDialog(root, model.setting_fields(tmp_path)),
            lambda: dialogs.TextDialog(root, "Token status", "line one\nline two"),
            lambda: dialogs.ListDialog(root, "Folder mappings", "intro", [("a", "a  →  x")], "Remove"),
        ):
            root.after(20, close_when_shown)
            assert open_dialog().result is None
    finally:
        root.destroy()


def test_window_draws_cards_runs_auto_switch_and_closes(monkeypatch):
    tkinter = pytest.importorskip("tkinter")
    try:
        root = tkinter.Tk()
    except tkinter.TclError:
        pytest.skip("no display")
    from tkinter import ttk

    from claude_swap.gui import window

    snap = AccountsSnapshot(
        active_number="1",
        accounts=(
            _account("1", usage=_reading(), is_active=True),
            _account("2", usage=UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)),
        ),
        taken_at=time.time(),
    )
    takes: list[bool] = []

    class FakeSource:
        def __init__(self, switcher):
            pass

        def take(self, store_only: bool = False):
            takes.append(store_only)
            return snap

        def refresh_plans(self):
            pass

    engines = []

    class FakeEngine:
        def __init__(self, switcher, settings, on_event):
            self.on_event = on_event
            self.stopped = threading.Event()
            engines.append(self)

        def run_loop(self):
            self.on_event(SimpleNamespace(kind="poll", human=lambda: "poll"))
            self.stopped.wait(10)

        def stop(self):
            self.stopped.set()

        def wake(self):
            pass

    monkeypatch.setattr(window, "SnapshotSource", FakeSource)
    monkeypatch.setattr(window, "AutoSwitchEngine", FakeEngine)
    monkeypatch.setattr(
        window, "load_settings",
        lambda _dir: SimpleNamespace(threshold=90.0, weekly_threshold=None),
    )
    monkeypatch.setattr(window.messagebox, "askyesno", lambda *a, **k: True)
    monkeypatch.setattr(window, "get_running_instances", lambda: ([], []))
    try:
        app = window.GuiApp(root, MagicMock())
        _pump(root, lambda: app.cards is not None)
        assert [card.number for card in app.cards] == ["1", "2"]
        assert [bar.line for bar in app.cards[0].bars] == [90.0, 90.0]
        widgets = list(_widgets(app.list))
        assert [w.cget("text") for w in widgets if isinstance(w, ttk.Button)] == ["Sign in again"]
        assert sum(isinstance(w, ttk.Menubutton) for w in widgets) == 2
        assert takes == [False]

        app.auto.set(True)
        app.toggle_auto()
        _pump(root, lambda: app.auto_status.get().startswith("on, checked"))
        app.refresh()
        _pump(root, lambda: True in takes)
        assert True in takes  # the engine is the only fetcher while it runs

        # Saved auto-switch settings restart the engine; other settings do not.
        from claude_swap.tui.data import ActionResult

        app._settings_saved(ActionResult(True, "", {"written": ["ui.theme"]}))
        assert len(engines) == 1
        app._settings_saved(ActionResult(True, "", {"written": ["autoswitch.threshold"]}))
        assert len(engines) == 2 and engines[0].stopped.is_set()
        assert app.auto.get()

        app.close()
        _pump(root, lambda: False)
        assert _destroyed(root)  # once the worker and the engine are done
        assert all(engine.stopped.is_set() for engine in engines)
        assert not app.worker.is_alive()
        assert not any(t.is_alive() for t in app.engine_threads)
    finally:
        try:
            root.destroy()
        except tkinter.TclError:
            pass
