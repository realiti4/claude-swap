"""Live auto-switch screen: the real engine, visualized.

Runs :class:`AutoSwitchEngine` in a thread worker and renders its typed
events. Opens in **dry-run**, since opening a view must never start switching
accounts on its own: going live is an explicit, confirmed action, or the
``cswap tui --auto`` flag. The engine's own state file semantics (shared
cooldown, quarantine list, state lock) make it safe to run alongside an
external ``cswap auto``.

The active account's full card sits on top (same widget as the dashboard's
panel, with the threshold tick); this screen adds the engine badge, the
ranked switch candidates, and the decision log. While it is up, the app's
snapshot poller runs store-only: the engine is the only fetcher.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace
from itertools import product
from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Footer, RichLog, Static

from claude_swap import oauth
from claude_swap.autoswitch import (
    AutoSwitchEngine,
    AutoSwitchEvent,
    pct_label,
)
from claude_swap.lines import binding_window
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.settings import SETTING_SPECS, load_settings, parse_model_names
from claude_swap.tui import data
from claude_swap.tui.modals import ConfirmModal
from claude_swap.tui.theme import Palette
from claude_swap.tui.widgets import (
    AccountsPanel,
    fit_login,
    login_segment,
    spend_mini,
)

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

_EVENT_ROLES = {
    "switch": "accent",
    "error": "sev_warn",
    "account-quarantined": "sev_warn",
    "all-exhausted": "sev_crit",
}
_QUIET_KINDS = {"poll", "no-switch", "sleep", "account-unquarantined"}


def event_text(event: AutoSwitchEvent, *, palette: Palette = Palette.DARK) -> Text:
    """Log line for one engine event, styled like the CLI's human renderer."""
    role = _EVENT_ROLES.get(event.kind)
    if role is not None:
        style = getattr(palette, role)
    else:
        style = palette.muted if event.kind in _QUIET_KINDS else palette.foreground
    text = Text()
    text.append(f"{data.clock_stamp()}  ", style=palette.muted)
    text.append(event.human(), style=style)
    return text


def _aligned(
    rows: list[Text], parts: list[tuple[Text, Text, Text]], budget: int
) -> list[Text]:
    """``rows`` with their usage at one column and the percentages under each
    other. ``parts`` holds each row's ``(name, window label, what follows)``.
    The name and label widths are the pair that lines up the most rows, the
    narrowest on a tie. A row that does not fit them stays as it is."""

    def spaces(column, label_width, row, name, label, rest) -> tuple[int, int] | None:
        """The spaces after ``row``'s name and label in these widths, or None."""
        if name.cell_len > column or label.cell_len > label_width:
            return None
        # "%" goes to the same place after every label, a spend's included.
        fill = label_width - label.cell_len + 4 - rest.plain.index("%") if label else 0
        gaps = column - name.cell_len, max(fill, 0)
        return gaps if cell_len(row.plain.strip("\n")) + sum(gaps) <= budget else None

    lines = [(row, *part) for row, part in zip(rows, parts)]
    names = {name.cell_len for name, _label, _rest in parts}
    labels = {label.cell_len for _name, label, _rest in parts}
    best = max(
        sorted(product(names, labels)),
        key=lambda pair: sum(spaces(*pair, *line) is not None for line in lines),
    )
    aligned = []
    for row, name, label, rest in lines:
        if gaps := spaces(*best, row, name, label, rest):
            start, end = len(name), len(name) + len(label)
            row = Text.assemble(
                row[:start], " " * gaps[0], row[start:end], " " * gaps[1], row[end:]
            )
        aligned.append(row)
    return aligned


class AutoScreen(Screen):
    BINDINGS = [
        Binding("l", "toggle_live", "Go live / dry-run"),
        Binding("t", "adjust_threshold", "Threshold"),
        Binding("left", "threshold_step(-1)", "-1%"),
        Binding("right", "threshold_step(1)", "+1%"),
        Binding("enter", "adjust_done", "Done"),
        Binding("escape,q", "back", "Back"),
    ]

    app: "CswapApp"

    def __init__(self, *, start_live: bool = False) -> None:
        super().__init__()
        self._engine: AutoSwitchEngine | None = None
        self._settings = None
        self._start_live = start_live
        # Session-only threshold adjustment (t, then arrows). Never written
        # to settings.json — same memory-only precedent as the dry-run
        # toggle. ``_configured_threshold`` is the mount-time file value the
        # screen reverts to on exit; ``_entry_threshold`` is the value when
        # adjust mode was entered (wake/log only on a net change).
        self._adjusting = False
        self._configured_threshold: float | None = None
        self._entry_threshold: float | None = None

    def compose(self) -> ComposeResult:
        yield AccountsPanel(show_minis=False, id="auto-active-panel")
        with Vertical(id="auto-top"):
            with Horizontal(id="auto-title-row"):
                yield Static(" DRY-RUN ", id="mode-badge", classes="dry")
                yield Static("", id="auto-summary")
            yield Static("", id="candidates")
        yield RichLog(id="event-log", highlight=False, markup=False, wrap=True)
        yield Footer()

    # -- lifecycle ----------------------------------------------------------

    def on_mount(self) -> None:
        self.app.set_store_only(True)
        self._settings = load_settings(self.app.switcher.backup_dir)
        # The bar tick reads app.threshold_pct unless the account has its own.
        # It is loaded once at app startup: sync it so bars and engine agree,
        # and remember that value: unmount restores it (only the session
        # adjustment reverts, not this correction).
        self._configured_threshold = self._settings.threshold
        self.app.threshold_pct = self._settings.threshold
        # The weekly line is not session-adjustable, so this is only the same
        # sync-to-the-file correction; nothing to restore on unmount.
        self.app.weekly_threshold_pct = self._settings.weekly_threshold
        self._update_summary()
        self.watch(self.app, "snapshot", self._on_snapshot)
        self.watch(self.app, "refresh_status", self._on_refresh_status)
        self.watch(self.app, "theme", self._on_theme_change)
        # LIVE only for `cswap tui --auto`: the flag is the consent, for that
        # launch alone. No saved setting does this, since one confirmed "Go
        # live" would then make every later menu visit switch accounts unasked.
        self._start_engine(dry_run=not self._start_live)

    def on_unmount(self) -> None:
        if self._engine is not None:
            self._engine.stop()
        # A session threshold must not outlive the engine it steered: unpin
        # the poll planner and put the bar tick back on the file value.
        self.app.switcher.clear_poll_policy_inputs()
        if self._configured_threshold is not None:
            self.app.threshold_pct = self._configured_threshold
        self.app.set_store_only(False)

    def _on_theme_change(self, _theme: str) -> None:
        self._update_summary()
        self._update_badge()
        snap = self.app.snapshot
        if snap is not None:
            self._on_snapshot(snap)

    def on_resize(self) -> None:
        # The list is padded to the box's width, known once the layout is. The
        # screen may have been left by then, its widgets gone with it.
        self.call_after_refresh(
            lambda: self.is_running and self._on_snapshot(self.app.snapshot)
        )

    def _on_refresh_status(self, _status: str) -> None:
        self._update_summary()

    def action_back(self) -> None:
        if self._adjusting:
            self._end_adjust()
            return
        self.app.pop_screen()

    # -- threshold adjust mode ------------------------------------------------

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("threshold_step", "adjust_done") and not self._adjusting:
            return False  # hidden and inert until adjust mode is armed
        return True

    def action_adjust_threshold(self) -> None:
        if self._adjusting:
            self._end_adjust()
            return
        self._adjusting = True
        self._entry_threshold = self._settings.threshold
        self._update_summary()
        self.refresh_bindings()

    def action_adjust_done(self) -> None:
        if self._adjusting:
            self._end_adjust()

    def action_threshold_step(self, delta: float) -> None:
        if not self._adjusting:
            return
        spec = SETTING_SPECS["autoswitch.threshold"]
        value = min(spec.hi, max(spec.lo, self._settings.threshold + delta))
        self._set_threshold(value)

    def _end_adjust(self) -> None:
        self._adjusting = False
        self._update_summary()
        self.refresh_bindings()
        if self._settings.threshold == self._entry_threshold:
            return  # no net change: nothing to announce, no tick to force
        if self._engine is not None:
            self._engine.wake()  # show a decision at the new value now
        self.query_one("#event-log", RichLog).write(
            Text(
                f"— threshold set to {pct_label(self._settings.threshold)}% "
                "for this session —",
                style=Palette.from_theme(self.app.current_theme).muted,
            )
        )

    def _set_threshold(self, value: float) -> None:
        if value == self._settings.threshold:
            return
        self._settings = replace(self._settings, threshold=value)
        if self._engine is not None:
            self._engine.apply_threshold(value)
        self.app.threshold_pct = value
        self.query_one("#auto-active-panel", AccountsPanel).refresh()
        self._update_summary()
        # The Next best list ranks by the lines in force, so it must follow
        # the session value now rather than at the next snapshot: under a
        # weekly line the order and the 5h rows' "(line N%)" both move.
        self._on_snapshot(self.app.snapshot)

    def _update_summary(self) -> None:
        palette = Palette.from_theme(self.app.current_theme)
        text = Text()
        # Leading: #auto-title-row is one line and clips the end of the text.
        if self.app.refresh_status:
            text.append(f"{self.app.refresh_status} · ", style=palette.sev_warn)
        text.append("auto-switch · ")
        text.append(
            f"threshold {pct_label(self._settings.threshold)}%",
            style=palette.accent if self._adjusting else "",
        )
        if self._settings.threshold != self._configured_threshold:
            text.append(" (session)", style=palette.muted)
        if self._settings.weekly_threshold is not None:
            text.append(
                f" · weekly {pct_label(self._settings.weekly_threshold)}%"
            )
        text.append(f" · poll every {self._settings.interval_seconds:.0f}s")
        if self._adjusting:
            text.append("   ← → adjust · enter done", style=palette.muted)
        self.query_one("#auto-summary", Static).update(text)

    # -- engine -------------------------------------------------------------

    def _start_engine(self, *, dry_run: bool) -> None:
        engine = AutoSwitchEngine(
            self.app.switcher,
            self._settings,
            self._emit_from_thread,
            dry_run=dry_run,
        )
        self._engine = engine
        # A demoted engine refused a LIVE request: report what started. Read
        # before the worker starts, which may promote it.
        standby, dry_run = engine.demoted_from_live, engine.dry_run
        self.run_worker(
            engine.run_loop,
            thread=True,
            group="engine",
            exit_on_error=False,
            name=f"auto-engine-{'dry' if dry_run else 'live'}",
        )
        self._update_badge()
        log = self.query_one("#event-log", RichLog)
        mode = "DRY-RUN (watching only)" if dry_run else "LIVE (will switch accounts)"
        if standby:
            mode = "STANDBY (goes live when it can)"
        log.write(
            Text(
                f"— engine started: {mode} —",
                style=Palette.from_theme(self.app.current_theme).muted,
            )
        )

    def _emit_from_thread(self, event: AutoSwitchEvent) -> None:
        """Engine ``on_event`` callback — runs on the worker thread."""
        try:
            self.app.call_from_thread(self._on_engine_event, event)
        except Exception:
            # App/screen tearing down mid-tick; the event has nowhere to go.
            pass

    def _on_engine_event(self, event: AutoSwitchEvent) -> None:
        if not self.is_attached:
            return
        palette = Palette.from_theme(self.app.current_theme)
        self.query_one("#event-log", RichLog).write(event_text(event, palette=palette))
        # A demoted engine can promote itself mid-run.
        self._update_badge()
        if event.kind == "switch":
            self.app.request_refresh()

    def action_toggle_live(self) -> None:
        if self._engine is None:
            return
        # A demoted engine has asked for LIVE already: the key withdraws that.
        # Demotion read first: a promotion clears `dry_run` before it.
        if self._engine.demoted_from_live or not self._engine.dry_run:
            self._restart_engine(dry_run=True)
        else:
            self.app.push_screen(
                ConfirmModal(
                    "Go live? claude-swap will switch your active account "
                    "automatically when the threshold is reached.\n\n"
                    "(Same behavior as running `cswap auto` in a terminal.)",
                    title="Go live",
                    yes_label="Go live",
                ),
                self._on_live_confirm,
            )

    def _on_live_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._restart_engine(dry_run=False)

    def _restart_engine(self, *, dry_run: bool) -> None:
        if self._engine is not None:
            self._engine.stop()
        self._start_engine(dry_run=dry_run)

    def _update_badge(self) -> None:
        badge = self.query_one("#mode-badge", Static)
        engine = self._engine
        # Demotion read first: a promotion clears `dry_run` before it.
        standby = engine is not None and engine.demoted_from_live
        if engine is not None and not engine.dry_run:
            badge.update(" LIVE ")
            badge.set_classes("live")
        else:
            badge.update(" STANDBY " if standby else " DRY-RUN ")
            badge.set_classes("dry")

    # -- candidates -----------------------------------------------------------

    def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        if snap is None:
            return
        self.query_one("#candidates", Static).update(
            self._candidates_text(snap, active_number=snap.active_number)
        )

    def _candidates_text(
        self, snap: AccountsSnapshot, active_number: str | None
    ) -> Text:
        """Who would follow, in the engine's own order, then the other
        switchable ones: those with room by headroom against their own switch
        lines, then the spent ones by when they can serve again."""
        # The rows' figures read the same window set and lines as the engine:
        # autoswitch.model, each account's own line (its policy threshold, else
        # the session threshold, `_settings` being what `_set_threshold`
        # replaces) and the weekly line.
        palette = Palette.from_theme(self.app.current_theme)
        settings = self._settings
        models = parse_model_names(settings.model) if settings else ()
        threshold = settings.threshold if settings else 90.0
        weekly = settings.weekly_threshold if settings else None
        candidates = [
            acc for acc in snap.accounts
            if acc.number != active_number and acc.switchable
        ]
        now = time.time()
        ordered, note = data.rank_switch_candidates(
            snap, settings, now, active_number,
            state=data.read_engine_state(self.app.switcher.backup_dir),
        )
        # (group, sort key within it, number). Groups: room, spent, sentinel,
        # no reading.
        ranked: list[tuple[int, float, str]] = []
        # (acc, name, window label, what follows it)
        lines: dict[str, tuple[AccountSnapshot, Text, Text, Text]] = {}
        for acc in candidates:
            line = (
                acc.policy.threshold if acc.policy.threshold is not None else threshold
            )
            binding = binding_window(
                oauth.relevant_windows(acc.usage.last_good, models),
                line,
                weekly,
                scale=threshold,
            )
            head, label, entry = Text(), Text(), Text()
            head.append(f"\n  {acc.number:>2}  ", style=palette.foreground)
            head.append(acc.email, style=palette.foreground)
            if acc.usage.sentinel is not None:
                entry.append(
                    f"  {data.sentinel_label(acc.usage.sentinel, acc.number)}",
                    style=palette.muted,
                )
                ranked.append((2, 0.0, acc.number))
            elif binding is None:
                spend = spend_mini(acc, palette)
                if spend is None:
                    entry.append("  ")
                    entry.append("usage unknown", style=palette.muted)
                else:  # "$$" stands where a window's label does
                    label.append("  ")
                    label.append_text(spend[:2])
                    entry.append_text(spend[2:])
                ranked.append((3, 0.0, acc.number))
            else:
                # The raw pct of the window that binds, and — only once the
                # lines differ, globally or for this account — the line it is
                # judged against.
                style = palette.severity(binding.pct)
                label.append(f"  {binding.label}", style=style)
                entry.append(f" {binding.pct:3.0f}% used", style=style)
                if weekly is not None or acc.policy.threshold is not None:
                    entry.append(
                        f" (line {pct_label(binding.line)}%)", style=palette.muted
                    )
                if oauth.account_headroom(acc.usage.last_good, models) <= 0:
                    spent = oauth.account_availability(acc.usage.last_good, now, models)
                    if spent.state == "usable":  # every reset has passed
                        back = -math.inf
                    else:
                        back = spent.resets_ts or math.inf
                    ranked.append((1, back, acc.number))
                else:
                    ranked.append((0, -binding.line_headroom, acc.number))
            lines[acc.number] = (acc, head, label, entry)

        text = Text()
        text.append("Next best", style=palette.muted)
        if not ranked:
            text.append("\n  no other switchable accounts", style=palette.muted)
            return text
        place = {number: i for i, number in enumerate(ordered)}
        if note:
            text.append(f"\n  {note}", style=palette.muted)
        order = [
            lines[number]
            for *_key, number in sorted(
                ranked, key=lambda row: (place.get(row[-1], len(place)), *row)
            )
        ]
        # The box has no width before its first layout; its CSS padding is 2 a side.
        budget = self.query_one("#candidates", Static).size.width or self.app.size.width - 4
        rows = fit_login(
            lambda login: [
                Text.assemble(head, label, tail, Text(login_segment(acc, login), style=palette.muted))
                for acc, head, label, tail in order
            ],
            budget,
        )
        # Padded after the login form is chosen: padding never costs a note.
        for row in _aligned(rows, [part for _acc, *part in order], budget):
            text.append(row)
        return text
