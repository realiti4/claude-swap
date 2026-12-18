"""The ``cswap gui`` window (tkinter).

What it shows comes from ``gui.model``; what it does is a switcher call, a
``transfer`` call or a ``gui.model`` helper, the same code the commands run.
Snapshot passes, dialog data and actions run on one worker thread, one at a
time, so the Tk loop never touches file locks, keychain subprocesses or the
network, and ``run_action``'s process-wide output capture never overlaps
another job. Results come back through a queue the Tk loop drains.

Auto-switch runs the same ``AutoSwitchEngine`` as ``cswap auto`` on a thread
of its own, with the same settings and state file, so it agrees with any
``cswap auto`` running beside it. While it runs it is the only fetcher: the
window's snapshots read the usage store only, as the TUI's auto screen does.
It is off whenever the window opens, and turning it on asks first. Saving
auto-switch settings restarts it, so the new values apply at once.

Closing the window waits for the running job and each engine's current tick:
a switch or a token refresh cut off half-way could leave the live login and
its slot out of step.
"""

from __future__ import annotations

import queue
import subprocess
import threading
import time
import tkinter as tk
from functools import partial
from tkinter import filedialog, font, messagebox, simpledialog, ttk

from claude_swap import transfer, usage_bars
from claude_swap.autoswitch import AutoSwitchEngine
from claude_swap.gui import model
from claude_swap.gui.dialogs import (
    ListDialog,
    PolicyDialog,
    SettingsDialog,
    TextDialog,
    TokenDialog,
)
from claude_swap.process_detection import get_running_instances
from claude_swap.settings import load_settings
from claude_swap.snapshot_source import SnapshotSource
from claude_swap.tui.data import ActionResult, run_action

#: Snapshot cadence, the TUI's. The usage store decides when a pass actually
#: fetches, so repainting this often sends no extra requests.
POLL_MS = 3000
DRAIN_MS = 100
BAR_W, BAR_H = 150, 8
READING = "Reading accounts…"
NO_ACCOUNTS = "No accounts yet. Add one with “Add account”."
#: Engine events that only say it is alive; they update the badge, not the
#: status line.
QUIET_EVENTS = ("poll", "no-switch", "sleep")
BACKUP_FILES = (("claude-swap backup", "*.cswap"), ("All files", "*"))
PLAINTEXT_NOTE = "The file holds your logins in plain text. Keep it somewhere private."


def _plain(text: str) -> str:
    """Captured output without its ANSI colours."""
    from rich.text import Text

    return Text.from_ansi(text).plain.strip()


def _fill(pct: float) -> str:
    if pct >= usage_bars.CRIT_PCT:
        return usage_bars.SEV_CRIT_LIGHT
    if pct >= usage_bars.WARN_PCT:
        return usage_bars.SEV_WARN_LIGHT
    return usage_bars.SEV_OK_LIGHT


class GuiApp:
    """The window: a card per account, and the actions on them."""

    def __init__(self, root: tk.Tk, switcher) -> None:
        self.root = root
        self.switcher = switcher
        self.source = SnapshotSource(switcher)
        self.jobs: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()
        self.cards: list[model.Card] | None = None
        self.settings = None
        self.busy = False
        self.reading = False
        self.closing = False
        self.engine: AutoSwitchEngine | None = None
        # Every engine thread started, so closing waits for a stopped engine
        # that is still finishing its tick as well as the current one.
        self.engine_threads: list[threading.Thread] = []

        self.bold = font.nametofont("TkDefaultFont").copy()
        self.bold.configure(weight="bold")
        root.title("claude-swap")
        root.minsize(560, 380)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_menu_bar()

        bar = ttk.Frame(root, padding=8)
        bar.pack(fill="x")
        switch = ttk.Menubutton(bar, text="Switch")
        switch_menu = tk.Menu(switch, tearoff=False)
        switch_menu.add_command(
            label="To the account with the most quota left", command=self.switch_best
        )
        switch_menu.add_command(label="To the next account", command=self.switch_next)
        switch_menu.add_command(
            label="To the next account not at its limit",
            command=self.switch_next_available,
        )
        switch["menu"] = switch_menu
        switch.pack(side="left")
        add = ttk.Menubutton(bar, text="Add account")
        add["menu"] = self._add_menu(add)
        add.pack(side="left", padx=6)
        self.auto = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            bar, text="Auto-switch", variable=self.auto, command=self.toggle_auto
        ).pack(side="left", padx=6)
        self.auto_status = tk.StringVar(value="")
        ttk.Label(
            bar, textvariable=self.auto_status, foreground=usage_bars.MUTED_LIGHT
        ).pack(side="left")

        self.status = tk.StringVar(value=READING)
        ttk.Label(
            root, textvariable=self.status, padding=(8, 0), wraplength=540,
            justify="left",
        ).pack(fill="x")

        body = ttk.Frame(root)
        body.pack(fill="both", expand=True, padx=8, pady=8)
        self.canvas = tk.Canvas(
            body, highlightthickness=0,
            background=ttk.Style().lookup("TFrame", "background"),
        )
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.list = ttk.Frame(self.canvas)
        self.list.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        item = self.canvas.create_window((0, 0), window=self.list, anchor="nw")
        self.canvas.bind(
            "<Configure>", lambda e: self.canvas.itemconfigure(item, width=e.width)
        )
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        root.bind_all("<MouseWheel>", self._wheel)
        root.bind_all("<Button-4>", lambda _e: self.canvas.yview_scroll(-1, "units"))
        root.bind_all("<Button-5>", lambda _e: self.canvas.yview_scroll(1, "units"))

        self.worker = threading.Thread(target=self._work, name="cswap-gui", daemon=True)
        self.worker.start()
        root.after(DRAIN_MS, self._drain)
        self._poll()

    def _add_menu(self, parent: tk.Misc) -> tk.Menu:
        menu = tk.Menu(parent, tearoff=False)
        menu.add_command(label="Save the current login…", command=self.add_current)
        menu.add_command(label="Sign in to another account…", command=self.sign_in)
        menu.add_command(label="Add a setup token or API key…", command=self.add_token)
        return menu

    def _build_menu_bar(self) -> None:
        menu_bar = tk.Menu(self.root)
        accounts = self._add_menu(menu_bar)
        accounts.add_separator()
        accounts.add_command(label="Import accounts…", command=self.import_backup)
        accounts.add_command(
            label="Export all accounts…", command=partial(self.export, None)
        )
        menu_bar.add_cascade(label="Accounts", menu=accounts)
        tools = tk.Menu(menu_bar, tearoff=False)
        tools.add_command(label="Settings…", command=self.open_settings)
        tools.add_command(label="Folder mappings…", command=self.open_mappings)
        tools.add_separator()
        tools.add_command(label="Token status", command=self.token_status)
        tools.add_command(label="Stashed credentials…", command=self.open_unclaimed)
        tools.add_command(label="Import usage readings…", command=self.import_usage)
        menu_bar.add_cascade(label="Tools", menu=tools)
        self.root.config(menu=menu_bar)

    # -- worker -----------------------------------------------------------------

    def _work(self) -> None:
        while True:
            job = self.jobs.get()
            if job is None:
                return
            fn, then = job
            try:
                result = fn()
            except Exception as e:  # reported in the window by ``then``
                result = e
            self.results.put((then, result))

    def _drain(self) -> None:
        while True:
            try:
                then, result = self.results.get_nowait()
            except queue.Empty:
                break
            then(result)
        if (
            self.closing
            and not self.worker.is_alive()
            and not any(t.is_alive() for t in self.engine_threads)
            and self.results.empty()
        ):
            self.root.after_cancel(self._poll_after)
            self.root.destroy()
            return
        self.root.after(DRAIN_MS, self._drain)

    def close(self) -> None:
        """Hide the window now; destroy it once the running work is done."""
        self.closing = True
        self.root.withdraw()
        self._stop_engine()
        self.jobs.put(None)

    def _fetch(self, fn, then) -> None:
        """Read what a dialog needs on the worker, then open it with ``then``."""
        self.jobs.put((fn, partial(self._fetched, then)))

    def _fetched(self, then, result) -> None:
        if isinstance(result, Exception):
            messagebox.showerror("claude-swap", str(result), parent=self.root)
        elif not self.closing:
            then(result)

    # -- snapshots --------------------------------------------------------------

    def _poll(self) -> None:
        self.refresh()
        self._poll_after = self.root.after(POLL_MS, self._poll)

    def refresh(self) -> None:
        if self.reading or self.closing:
            return
        self.reading = True
        self.jobs.put((self._take, self._show))

    def _take(self):
        """One snapshot, the settings its switch lines come from, and the
        Claude Code instances on the default login (worker)."""
        settings = load_settings(self.switcher.backup_dir)
        if self.engine is not None:
            snap = self.source.take(store_only=True)
            self.source.refresh_plans()
        else:
            snap = self.source.take()
        try:
            running = model.running_summary(*get_running_instances())
        except Exception:  # display only, as in ``cswap list``
            running = None
        return snap, settings, running

    def _show(self, result) -> None:
        self.reading = False
        if isinstance(result, Exception):
            self.status.set(f"Could not read the accounts: {result}")
            return
        snap, self.settings, running = result
        cards = [
            model.card_for(
                acc, self.settings.threshold, self.settings.weekly_threshold, running
            )
            for acc in snap.accounts
        ]
        if not cards:
            self.status.set(NO_ACCOUNTS)
        elif self.status.get() in (READING, NO_ACCOUNTS):
            self.status.set("")
        if cards != self.cards:
            self.cards = cards
            self._render(cards)

    def _render(self, cards: list[model.Card]) -> None:
        for child in self.list.winfo_children():
            child.destroy()
        for card in cards:
            self._draw(card)

    def _draw(self, card: model.Card) -> None:
        frame = ttk.Frame(
            self.list, padding=8, relief="solid" if card.active else "groove",
            borderwidth=2 if card.active else 1,
        )
        frame.pack(fill="x", pady=4)
        head = ttk.Frame(frame)
        head.pack(fill="x")
        mark = "● " if card.active else ""
        ttk.Label(
            head, text=f"{mark}{card.number}  {card.title}", font=self.bold
        ).pack(side="left")
        tags = "  ".join(f"[{badge}]" for badge in card.badges)
        if card.alias:
            tags = f"{card.email}  {tags}"
        ttk.Label(head, text=tags, foreground=usage_bars.MUTED_LIGHT).pack(
            side="left", padx=8
        )
        actions = ttk.Menubutton(head, text="Actions")
        actions["menu"] = self._card_menu(actions, card)
        actions.pack(side="right")
        if card.relogin:
            ttk.Button(
                head, text="Sign in again", command=partial(self.sign_in, card.number)
            ).pack(side="right", padx=4)
        if card.active:
            ttk.Label(head, text="active", foreground=usage_bars.ACCENT_LIGHT).pack(
                side="right", padx=4
            )
        for bar in card.bars:
            self._draw_bar(frame, bar)
        for text, colour in (
            (card.note, usage_bars.MUTED_LIGHT),
            (card.login, usage_bars.SEV_CRIT_LIGHT if card.relogin else usage_bars.MUTED_LIGHT),
            (card.running, usage_bars.MUTED_LIGHT),
        ):
            if text:
                ttk.Label(
                    frame, text=text, foreground=colour, wraplength=500, justify="left"
                ).pack(fill="x", pady=(4, 0))
        if not card.active:
            self._clickable(frame, card.number)

    def _card_menu(self, parent: tk.Misc, card: model.Card) -> tk.Menu:
        menu = tk.Menu(parent, tearoff=False)
        menu.add_command(label="Rename alias…", command=partial(self.rename, card))
        menu.add_command(
            label="Auto-switch settings…", command=partial(self.edit_policy, card)
        )
        menu.add_command(
            label="Enable in auto-switch" if card.disabled else "Disable in auto-switch",
            command=partial(self.toggle_disabled, card),
        )
        menu.add_command(label="Move to slot…", command=partial(self.move, card))
        menu.add_separator()
        if card.kind != "api_key":
            # Sign-in and session mode are for subscription logins; `cswap
            # run` refuses API-key accounts.
            menu.add_command(
                label="Sign in again…", command=partial(self.sign_in, card.number)
            )
            menu.add_command(
                label="Run in a new terminal",
                command=partial(self.run_in_terminal, card.number),
            )
            menu.add_command(
                label="Remote Control in a new terminal",
                command=partial(self.remote_control, card.number),
            )
            menu.add_command(
                label="Use for a folder…", command=partial(self.map_folder, card)
            )
        menu.add_command(
            label="Export this account…", command=partial(self.export, card.number)
        )
        menu.add_separator()
        menu.add_command(label="Remove…", command=partial(self.remove, card))
        return menu

    def _draw_bar(self, parent: ttk.Frame, bar: model.Bar) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=1)
        ttk.Label(row, text=bar.label, width=6).pack(side="left")
        canvas = tk.Canvas(
            row, width=BAR_W, height=BAR_H, highlightthickness=0,
            background=usage_bars.TRACK_LIGHT,
        )
        canvas.pack(side="left", padx=4)
        if bar.pct is not None:
            filled = BAR_W * min(max(bar.pct, 0.0), 100.0) / 100
            canvas.create_rectangle(0, 0, filled, BAR_H, fill=_fill(bar.pct), width=0)
        if bar.line is not None:
            x = BAR_W * min(max(bar.line, 0.0), 100.0) / 100
            canvas.create_rectangle(
                x - 1, 0, x + 1, BAR_H, fill=usage_bars.FOREGROUND_LIGHT, width=0
            )
        pct = "   ?" if bar.pct is None else f"{bar.pct:3.0f}%"
        ttk.Label(row, text=pct, width=5).pack(side="left")
        ttk.Label(row, text=bar.detail, foreground=usage_bars.MUTED_LIGHT).pack(
            side="left", padx=4
        )

    def _clickable(self, widget: tk.Misc, number: str) -> None:
        """A click anywhere on a card but its buttons switches to it."""
        if isinstance(widget, (ttk.Button, ttk.Menubutton)):
            return
        widget.bind("<Button-1>", lambda _e: self.switch(number))
        widget.configure(cursor="hand2")
        for child in widget.winfo_children():
            self._clickable(child, number)

    def _wheel(self, event: tk.Event) -> None:
        # Windows reports multiples of 120 per notch, macOS small counts.
        delta = event.delta
        step = -(delta // 120) if abs(delta) >= 120 else -delta
        self.canvas.yview_scroll(int(step), "units")

    # -- auto-switch ------------------------------------------------------------

    def toggle_auto(self) -> None:
        if not self.auto.get():
            self._stop_engine()
            return
        if not messagebox.askyesno(
            "Auto-switch",
            "Turn on auto-switch?\n\nclaude-swap will switch your active "
            "account by itself when it reaches its switch line, the same as "
            "running `cswap auto`. It stays on until you turn it off or close "
            "this window.",
            parent=self.root,
        ):
            self.auto.set(False)
            return
        self._start_engine()

    def _start_engine(self) -> None:
        self.engine = AutoSwitchEngine(
            self.switcher, load_settings(self.switcher.backup_dir), self._from_engine
        )
        thread = threading.Thread(
            target=self.engine.run_loop, name="cswap-gui-auto", daemon=True
        )
        self.engine_threads.append(thread)
        thread.start()
        self.auto.set(True)
        self.auto_status.set("on, first check running…")

    def _stop_engine(self) -> None:
        """Ask the engine to stop; its thread ends after the current tick."""
        if self.engine is not None:
            self.engine.stop()
            self.engine.wake()
            self.engine = None
        self.auto.set(False)
        self.auto_status.set("")

    def _from_engine(self, event) -> None:
        """Engine ``on_event`` callback: runs on the engine's thread."""
        self.results.put((self._engine_event, event))

    def _engine_event(self, event) -> None:
        if self.engine is None:
            return  # an event from an engine that was just stopped
        if event.kind in QUIET_EVENTS:
            self.auto_status.set(f"on, checked {time.strftime('%H:%M')}")
        else:
            self.status.set(event.human())
        if event.kind == "switch":
            self.refresh()

    # -- actions ----------------------------------------------------------------

    def _run(self, label: str, fn, then=None) -> None:
        if self.busy:
            self.status.set("Another action is still running.")
            return
        self.busy = True
        self.status.set(f"{label}…")
        self.jobs.put((partial(run_action, fn), partial(self._finished, label, then)))

    def _finished(self, label: str, then, result) -> None:
        self.busy = False
        if isinstance(result, Exception):
            self.status.set(f"{label} failed.")
            messagebox.showerror(
                label, f"{type(result).__name__}: {result}", parent=self.root
            )
        elif not result.ok:
            self.status.set(f"{label} failed.")
            messagebox.showerror(
                label, _plain(result.output) or "It failed.", parent=self.root
            )
        elif then is not None:
            then(result)
        else:
            self.status.set(result.first_line or f"{label}: done.")
        self.refresh()

    def _show_output(self, title: str):
        """A ``then`` that shows everything an action printed."""

        def show(result: ActionResult) -> None:
            self.status.set(result.first_line or f"{title}: done.")
            TextDialog(self.root, title, _plain(result.output))

        return show

    def switch(self, number: str) -> None:
        self._run(
            f"Switching to account {number}",
            partial(self.switcher.switch_to, number, json_output=True),
            self._switched,
        )

    def switch_best(self) -> None:
        self._run(
            "Switching to the account with the most quota left",
            partial(self.switcher.switch, strategy="best", json_output=True),
            self._switched,
        )

    def switch_next(self) -> None:
        self._run(
            "Switching to the next account",
            partial(self.switcher.switch, json_output=True),
            self._switched,
        )

    def switch_next_available(self) -> None:
        self._run(
            "Switching to the next account not at its limit",
            partial(self.switcher.switch, strategy="next-available", json_output=True),
            self._switched,
        )

    def _switched(self, result: ActionResult) -> None:
        payload = result.payload or {}
        if payload.get("switched"):
            to = payload.get("to") or {}
            who = to.get("email") or f"account {to.get('number')}"
            message = f"Switched to {who}. {self.switcher.switch_followup()}"
        else:
            message = str(payload.get("reason") or "No switch was needed.")
        self.status.set("\n".join([message, *(payload.get("warnings") or [])]))

    def add_current(self) -> None:
        if messagebox.askyesno(
            "Save the current login",
            "Save the login Claude Code is using now as a managed account?\n\n"
            "If it is already managed, its stored login is refreshed in place.",
            parent=self.root,
        ):
            self._run("Saving the current login", self.switcher.add_account)

    def add_token(self) -> None:
        form = TokenDialog(self.root, title="Add setup token").result
        if not form:
            return
        slot = model.parse_slot(form[3])
        taken = next((c for c in self.cards or () if c.number == str(slot)), None)
        if taken is not None and not messagebox.askyesno(
            "Overwrite slot",
            f"Slot {slot} holds {taken.email}. Replace it with this token?",
            icon="warning",
            parent=self.root,
        ):
            return
        self._run("Adding the account", partial(model.add_token, self.switcher, *form))

    def rename(self, card: model.Card) -> None:
        alias = simpledialog.askstring(
            "Alias",
            f"Alias for account {card.number} ({card.email}).\n"
            "Leave it empty to remove the alias.",
            initialvalue=card.alias,
            parent=self.root,
        )
        if alias is not None:
            self._run(
                f"Setting the alias of account {card.number}",
                partial(model.rename_alias, self.switcher, card.number, alias),
            )

    def edit_policy(self, card: model.Card) -> None:
        default = self.settings.threshold if self.settings is not None else None
        form = PolicyDialog(self.root, card, default).result
        if form:
            self._run(
                f"Saving the auto-switch settings of account {card.number}",
                partial(model.save_policy, self.switcher, card.number, *form),
            )

    def toggle_disabled(self, card: model.Card) -> None:
        verb = "Enabling" if card.disabled else "Disabling"
        self._run(
            f"{verb} account {card.number} in auto-switch",
            partial(self.switcher.set_account_disabled, card.number, not card.disabled),
        )

    def move(self, card: model.Card) -> None:
        slot = simpledialog.askinteger(
            "Move to slot",
            f"Move account {card.number} ({card.email}) to which slot?\n"
            "If another account is there, the two swap.",
            minvalue=1,
            parent=self.root,
        )
        if slot is not None and str(slot) != card.number:
            self._run(
                f"Moving account {card.number} to slot {slot}",
                partial(self.switcher.move_account, card.number, str(slot)),
            )

    def remove(self, card: model.Card) -> None:
        if messagebox.askyesno(
            "Remove account",
            f"Remove account {card.number} ({card.email})?\n\n"
            "Its stored login is deleted from claude-swap. You can add it again "
            "later from “Add account”.",
            icon="warning",
            parent=self.root,
        ):
            self._run(
                f"Removing account {card.number}",
                partial(self.switcher.remove_account, card.number, assume_yes=True),
            )

    def export(self, number: str | None) -> None:
        which = f"account {number}" if number else "all accounts"
        path = filedialog.asksaveasfilename(
            parent=self.root, title=f"Export {which}", defaultextension=".cswap",
            filetypes=BACKUP_FILES,
        )
        if not path:
            return
        full = messagebox.askyesnocancel(
            "Export",
            f"{PLAINTEXT_NOTE}\n\nInclude everything, the whole ~/.claude.json "
            "and credential object? Choose Yes only for a backup to restore on "
            "this computer. No exports each account's own login, which is what "
            "another machine needs.",
            parent=self.root,
        )
        if full is not None:
            self._run(
                f"Exporting {which}",
                partial(transfer.export_accounts, self.switcher, path, account=number, full=full),
            )

    def import_backup(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root, title="Import accounts", filetypes=BACKUP_FILES
        )
        if not path:
            return
        force = messagebox.askyesnocancel(
            "Import",
            "Replace accounts that already exist here with the ones in the "
            "file?\n\nNo skips them, except one whose login is dead, which is "
            "replaced either way. Yes overwrites them.",
            parent=self.root,
        )
        if force is not None:
            self._run(
                "Importing accounts",
                partial(transfer.import_accounts, self.switcher, path, force),
                self._show_output("Import accounts"),
            )

    def import_usage(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root,
            title="Usage readings: `cswap list --json` from another machine",
            filetypes=(("JSON", "*.json"), ("All files", "*")),
        )
        if not path:
            return
        hold = simpledialog.askstring(
            "Hold",
            "For how many seconds should this machine leave these accounts to "
            "the readings instead of fetching them itself?\n"
            "Empty: no hold. 0: lift an earlier hold.",
            parent=self.root,
        )
        if hold is not None:
            self._run(
                "Importing usage readings",
                partial(model.import_usage_readings, self.switcher, path, hold),
                self._show_output("Import usage readings"),
            )

    def token_status(self) -> None:
        self._run(
            "Reading token status",
            partial(self.switcher.list_accounts, show_token_status=True),
            self._show_output("Token status"),
        )

    def open_settings(self) -> None:
        self._fetch(partial(model.setting_fields, self.switcher.backup_dir), self._edit_settings)

    def _edit_settings(self, fields: list[model.SettingField]) -> None:
        edits = SettingsDialog(self.root, fields).result
        if edits is not None:
            self._run("Saving settings", partial(self._save_settings, edits), self._settings_saved)

    def _save_settings(self, edits: dict[str, str]) -> dict:
        """Worker: write the settings; the payload names the keys written."""
        return {"written": model.save_settings(self.switcher.backup_dir, edits)}

    def _settings_saved(self, result: ActionResult) -> None:
        written = (result.payload or {}).get("written") or []
        self.status.set(f"Saved {', '.join(written)}." if written else "Nothing changed.")
        if self.engine is not None and any(k.startswith("autoswitch.") for k in written):
            self._stop_engine()
            self._start_engine()  # the engine reads its settings when it starts

    def open_mappings(self) -> None:
        self._fetch(partial(model.mapping_rows, self.switcher), self._pick_mapping)

    def _pick_mapping(self, rows: list[tuple[str, str]]) -> None:
        folder = ListDialog(
            self.root,
            "Folder mappings",
            "`cswap run` in a mapped folder, or a folder inside it, uses that "
            "account. Map a folder from an account's Actions → Use for a folder.",
            rows,
            "Remove mapping",
        ).result
        if folder:
            self._run(
                "Removing the mapping", partial(model.unmap_folder, self.switcher, folder)
            )

    def map_folder(self, card: model.Card) -> None:
        folder = filedialog.askdirectory(
            parent=self.root, title=f"Folder for account {card.number}", mustexist=True
        )
        if folder:
            self._run(
                f"Mapping the folder to account {card.number}",
                partial(model.map_folder, self.switcher, folder, card.number),
            )

    def open_unclaimed(self) -> None:
        self._fetch(partial(model.unclaimed_rows, self.switcher), self._pick_unclaimed)

    def _pick_unclaimed(self, rows: list[tuple[str, str]]) -> None:
        entry = ListDialog(
            self.root,
            "Stashed credentials",
            "Logins claude-swap set aside when a switch found credentials it "
            "could not match to the account being left. They are never used "
            "by themselves. Dropping one deletes it for good; `cswap login` "
            "signs an account in again.",
            rows,
            "Drop entry…",
        ).result
        if entry and messagebox.askyesno(
            "Drop entry", f"Delete {entry} for good?", icon="warning", parent=self.root
        ):
            self._run(
                f"Dropping {entry}", partial(model.drop_unclaimed, self.switcher, entry)
            )

    def sign_in(self, number: str | None = None) -> None:
        self._in_terminal(
            ["login", number] if number else ["login"],
            f"login-{number}" if number else "login",
            "Finish signing in in the terminal window. The account shows up here "
            "when it is done.",
        )

    def run_in_terminal(self, number: str) -> None:
        self._in_terminal(
            ["run", number],
            f"run-{number}",
            f"Account {number} is running in a new terminal window. Everything "
            "else stays on your current account.",
        )

    def remote_control(self, number: str) -> None:
        self._in_terminal(
            ["rc", number],
            f"rc-{number}",
            f"Remote Control for account {number} is starting in a new terminal window.",
        )

    def _in_terminal(self, args: list[str], name: str, started: str) -> None:
        try:
            opened = model.open_terminal(self.switcher.backup_dir, args, name)
        except (OSError, subprocess.CalledProcessError):
            opened = False
        if opened:
            self.status.set(started)
            return
        command = model.command_line(args)
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        messagebox.showinfo(
            "claude-swap",
            "No terminal window could be opened. Run this command in a "
            f"terminal; it is copied to your clipboard:\n\n{command}",
            parent=self.root,
        )
