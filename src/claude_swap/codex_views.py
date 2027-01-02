"""Opt-in Codex profile views. Only an explicit refresh requests live quota."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from time import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from claude_swap.codex_profiles import Profile


@dataclass
class _Profiles:
    rows: list[Profile] = field(default_factory=list)
    message: str = "Loading profiles…"
    quotas: dict[tuple[str, Path], dict | None] | None = None

    def apply(self, result: _Profiles) -> None:
        self.rows, self.message = result.rows, result.message
        if result.quotas is not None:
            self.quotas = result.quotas
        elif self.quotas is not None:
            self.quotas = {
                key: self.quotas[key]
                for row in self.rows
                if (key := (row.name, row.home)) in self.quotas
            }

    def quota_label(self, row: Profile) -> str:
        key = (row.name, row.home)
        if self.quotas is None or key not in self.quotas:
            return "Quota not checked"
        data = self.quotas[key] or {}
        windows = data.get("windows", {})
        now = time()
        parts = [
            f"{label}: {100 - window['usedPercent']}% left"
            for label in ("5h", "7d")
            if (window := windows.get(label)) and window["resetsAt"] > now
        ]
        if not parts:
            return "Quota expired; refresh" if windows else "Quota unavailable"
        if data.get("creditBalance") is not None:
            parts.append(f"Credits: {data['creditBalance']}")
        return ", ".join(parts)


def _display_name(name: str) -> str:
    return "".join(char if char.isprintable() else "�" for char in name)


def _profile_label(row: Profile) -> str:
    status = "Active" if row.active else "Enabled"
    if not row.enabled:
        status = "Active, disabled" if row.active else "Disabled"
    return f"{_display_name(row.name)} ({status})"


def _read_profiles(message: str = "") -> _Profiles:
    try:
        from claude_swap import codex_profiles as profiles

        rows = profiles.profiles()
    except Exception:
        # Do not echo backend exceptions: they may contain private details.
        return _Profiles(message=f"{message} Could not read Codex profiles.".strip())
    return _Profiles(rows, message or ("" if rows else "No Codex profiles configured."))


def _refresh() -> _Profiles:
    try:
        from claude_swap.codex_cli import snapshot

        entries = snapshot()
    except Exception:
        result = _read_profiles("Could not refresh quota. Try again.")
        result.quotas = {(row.name, row.home): None for row in result.rows}
        return result
    return _Profiles(
        [row for row, _ in entries],
        "Quota checked." if entries else "No Codex profiles configured.",
        {(row.name, row.home): data for row, data in entries},
    )


def _change(row: Profile, *, switch: bool) -> _Profiles:
    name = _display_name(row.name)
    try:
        from claude_swap import codex_profiles as profiles

        if switch:
            profiles.switch(row.name, expected_home=row.home)
            message = f"Switched to {name}."
        else:
            profiles.set_enabled(row.name, not row.enabled, expected_home=row.home)
            message = f"{'Disabled' if row.enabled else 'Enabled'} {name}."
    except Exception:
        action = "switch profiles" if switch else "change profile availability"
        message = f"Could not {action}. Check your Codex profile setup and try again."
    return _read_profiles(message)


def _tui_app():
    import asyncio

    from textual.app import App, ComposeResult
    from textual.widgets import OptionList, Static
    from textual.widgets.option_list import Option

    class CodexApp(App):
        CSS = "OptionList { height: 1fr; } Static { height: auto; }"
        BINDINGS = [("r", "refresh_quota"), ("e", "toggle_profile"), ("q", "quit")]

        def __init__(self):
            super().__init__()
            self.view = _Profiles()
            self.busy = False

        def compose(self) -> ComposeResult:
            yield Static("Codex profiles", markup=False)
            yield Static(
                "↑/↓ Move · Enter Switch · E Enable/disable · R Refresh quota · Q Quit",
                markup=False,
            )
            yield OptionList(markup=False)
            yield Static(id="status", markup=False)

        def on_mount(self) -> None:
            self.query_one(OptionList).focus()
            self.submit(_read_profiles, self.view.message)

        def submit(self, operation, message: str) -> None:
            if not self.busy:
                self.busy = True
                self.query_one("#status", Static).update(message)
                self.run_worker(self.perform(operation))

        async def perform(self, operation) -> None:
            self.view.apply(await asyncio.to_thread(operation))
            options = self.query_one(OptionList)
            selected = options.highlighted_option
            options.set_options(
                Option(
                    f"{_profile_label(row)} — {self.view.quota_label(row)}", id=row.name
                )
                for row in self.view.rows
            )
            if self.view.rows:
                active = next(
                    (i for i, row in enumerate(self.view.rows) if row.active), 0
                )
                options.highlighted = next(
                    (
                        i
                        for i, row in enumerate(self.view.rows)
                        if selected and row.name == selected.id
                    ),
                    active,
                )
            self.query_one("#status", Static).update(self.view.message)
            self.busy = False

        def action_refresh_quota(self) -> None:
            self.submit(_refresh, "Refreshing quota…")

        def action_toggle_profile(self) -> None:
            options = self.query_one(OptionList)
            if options.highlighted is not None:
                row = self.view.rows[options.highlighted]
                self.submit(lambda: _change(row, switch=False), "Updating profile…")

        def on_option_list_option_selected(
            self, event: OptionList.OptionSelected
        ) -> None:
            if self.busy:
                return
            row = next(
                (row for row in self.view.rows if row.name == event.option_id), None
            )
            if row is None or row.active:
                return
            if not row.enabled:
                self.query_one("#status", Static).update(
                    "That profile is disabled. Press E to enable it."
                )
                return
            self.submit(lambda: _change(row, switch=True), "Switching profile…")

    return CodexApp()


def tui() -> int:
    """Open the keyboard-driven profile picker on an interactive terminal."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Codex TUI requires an interactive terminal.", file=sys.stderr)
        return 1
    try:
        app = _tui_app()
    except ImportError:
        print("Codex TUI requires Textual.", file=sys.stderr)
        return 1
    app.run(mouse=False)
    return app.return_code or 0


def menubar() -> int:
    """Run the standalone macOS Codex menu until the user quits."""
    if sys.platform != "darwin":
        print("Codex menu bar is available only on macOS.", file=sys.stderr)
        return 1
    try:
        import rumps
        from PyObjCTools.AppHelper import callAfter
    except ImportError:
        print(
            "Codex menu bar requires the claude-swap[menubar] extra.", file=sys.stderr
        )
        return 1
    from threading import Thread

    view = _Profiles()
    busy = False
    shown = -1
    profile_items = []
    try:
        app = rumps.App("cswap Codex", title="Codex", quit_button=None)
        status = rumps.MenuItem(view.message)
        refresh = rumps.MenuItem("Refresh quota")
        quit_item = rumps.MenuItem("Quit")
        quit_item.set_callback(lambda _: rumps.quit_application())

        def submit(operation, message: str) -> None:
            nonlocal busy
            if busy:
                return
            busy = True
            render(message)

            def work() -> None:
                callAfter(finish, operation())

            # Let profile changes and subprocess cleanup finish on quit.
            Thread(target=work).start()

        def finish(result: _Profiles) -> None:
            nonlocal busy
            view.apply(result)
            busy = False
            render()

        def render(message: str = "") -> None:
            nonlocal shown
            status.title = message or view.message or "Codex profiles"
            refresh.set_callback(
                None if busy else lambda _: submit(_refresh, "Refreshing quota…")
            )
            # Reuse native items: rumps retains callback registrations after removal.
            while len(profile_items) < len(view.rows):
                row_item = rumps.MenuItem("Profile")
                switch = rumps.MenuItem("Switch to profile")
                toggle = rumps.MenuItem("Enable profile")
                row_item.add(switch)
                row_item.add(toggle)
                profile_items.append((row_item, switch, toggle))
            for row, (item, switch, toggle) in zip(view.rows, profile_items):
                item.title = f"{_profile_label(row)} — {view.quota_label(row)}"
                switch.set_callback(
                    None
                    if busy or row.active or not row.enabled
                    else lambda _, row=row: submit(
                        lambda: _change(row, switch=True), "Switching profile…"
                    )
                )
                toggle.title = "Disable profile" if row.enabled else "Enable profile"
                toggle.set_callback(
                    None
                    if busy
                    else lambda _, row=row: submit(
                        lambda: _change(row, switch=False), "Updating profile…"
                    )
                )
            if shown != len(view.rows):
                app.menu.clear()
                app.menu.add(status)
                for item, _, _ in profile_items[: len(view.rows)]:
                    app.menu.add(item)
                app.menu.add(refresh)
                app.menu.add(quit_item)
                shown = len(view.rows)

        submit(_read_profiles, view.message)
        app.run()
    except Exception:
        print(
            "Could not run the Codex menu bar. Use a macOS desktop session and try again.",
            file=sys.stderr,
        )
        return 1
    return 0
