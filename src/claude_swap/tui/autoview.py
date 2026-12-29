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

import time
from dataclasses import replace
from typing import TYPE_CHECKING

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
from claude_swap.oauth import FIVE_HOUR_LABEL, REJECTED_LABEL
from claude_swap.settings import SETTING_SPECS, load_settings, parse_model_names
from claude_swap.tui import data
from claude_swap.tui.modals import ConfirmModal
from claude_swap.tui.theme import Palette
from claude_swap.tui.widgets import (
    SPEND_LABEL,
    AccountsPanel,
    Chip,
    FullRow,
    fit_login,
    full_bodies,
    full_rows,
    login_segment,
    spend_chip,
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


def _candidate_chips(
    acc: AccountSnapshot, configured: set[str], now: float, palette: Palette
) -> dict[str, Chip]:
    """5h, 7d, watched and full models; all windows before an empty row."""
    last_good = acc.usage.last_good
    if acc.usage.sentinel is not None or not isinstance(last_good, dict):
        return {}

    def passed(window: tuple) -> bool:
        return window[0] != REJECTED_LABEL and oauth.window_reset_passed(
            {"resets_at": window[2]}, now
        )

    # Without its ``source``: a header reading short of a window is not fit to
    # rank, but its figures are still figures.
    windows = oauth.relevant_windows({**last_good, "source": None}, ("all",))
    spend = spend_chip(acc, now, palette)
    kept = [
        window for window in windows
        if window[0] in (FIVE_HOUR_LABEL, "7d", REJECTED_LABEL)
        or window[0].lower() in configured or "all" in configured
        or (window[1] >= 100 and not passed(window))
    ]
    chips = {}
    for window in kept or ([] if spend else windows):
        label, pct, resets_at = window
        if passed(window):
            chips[label] = Chip(Text(f"{label} ?", style=palette.muted))  # ended
            continue
        reset = data.reset_text({"resets_at": resets_at}, now)
        chips[label] = Chip(
            Text(data.chip_label(label, reset, pct), style=palette.muted),
            Text(f"{pct:.0f}%", style=palette.severity(pct)),
        )
    if spend:
        chips[SPEND_LABEL] = spend
    return chips


def _full_candidates(
    accs: list[AccountSnapshot], marks: dict[str, Text], configured: set[str],
    now: float, width: int, palette: Palette,
) -> list[Text] | None:
    """The full "Next best" rows, None where ``width`` has no room for them."""
    usage = []
    for acc in accs:
        chips = _candidate_chips(acc, configured, now, palette)
        words = None if chips else "usage unknown"
        if acc.usage.sentinel is not None:
            words = data.sentinel_label(acc.usage.sentinel, acc.number)
        usage.append((chips, Text(words, style=palette.muted) if words else None))
    bodies = full_bodies(usage, Text(" · ", style=palette.muted))
    rows = [
        FullRow(
            acc, Text(acc.number, style=palette.foreground),
            Text(acc.email, style=palette.foreground), body,
            marks.get(acc.number, Text()), free=note is not None,
        )
        for acc, body, (_chips, note) in zip(accs, bodies, usage)
    ]
    return full_rows(rows, width, now=now, palette=palette,
                     login_sep=Text("  "), indent="  ")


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
        redraw = lambda _form: self._on_snapshot(self.app.snapshot)
        self.watch(self.app, "rows_form", redraw, init=False)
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
        """Switch targets ranked by headroom against their own switch lines
        (best first) — the engine's own ordering."""
        # Same window set AND the same lines as the engine: autoswitch.model,
        # each account's own line (its policy threshold, else the session
        # threshold — `_settings` is what `_set_threshold` replaces), the
        # weekly line, and the session threshold as the ruler every account is
        # scored on, so the displayed ranking can never disagree with the
        # account it picks.
        palette = Palette.from_theme(self.app.current_theme)
        settings = self._settings
        models = parse_model_names(settings.model) if settings else ()
        threshold = settings.threshold if settings else 90.0
        weekly = settings.weekly_threshold if settings else None
        candidates = [
            acc for acc in snap.accounts
            if acc.number != active_number and acc.switchable
        ]
        ranked: list[tuple[float, str]] = []  # (sort key: -policy headroom, number)
        lines: dict[str, tuple[AccountSnapshot, Text, Text]] = {}  # (acc, name, the rest)
        marks: dict[str, Text] = {}  # the line a row names, for the full form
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
            head, entry = Text(), Text()
            head.append(f"\n  {acc.number:>2}  ", style=palette.foreground)
            head.append(acc.email, style=palette.foreground)
            if acc.usage.sentinel is not None:
                entry.append(
                    f"  {data.sentinel_label(acc.usage.sentinel, acc.number)}",
                    style=palette.muted,
                )
                ranked.append((998.0, acc.number))
            elif binding is None:
                entry.append("  ")
                entry.append_text(
                    spend_mini(acc, palette)
                    or Text("usage unknown", style=palette.muted)
                )
                ranked.append((999.0, acc.number))
            else:
                # The raw pct of the window that binds, and — only once the
                # lines differ, globally or for this account — the line it is
                # judged against.
                entry.append(
                    f"  {binding.label} {binding.pct:3.0f}% used",
                    style=palette.severity(binding.pct),
                )
                if weekly is not None or acc.policy.threshold is not None:
                    note = f"(line {pct_label(binding.line)}%)"
                    entry.append(f" {note}", style=palette.muted)
                    marks[acc.number] = Text(note, style=palette.muted)
                ranked.append((-binding.line_headroom, acc.number))
            lines[acc.number] = (acc, head, entry)

        text = Text()
        text.append("Next best", style=palette.muted)
        if not ranked:
            text.append("\n  no other switchable accounts", style=palette.muted)
            return text
        order = [lines[number] for _pct, number in sorted(ranked)]
        # The box has no width before its first layout; its CSS padding is 2 a side.
        budget = self.query_one("#candidates", Static).size.width or self.app.size.width - 4
        if self.app.rows_form == "full" and (full := _full_candidates(
            [acc for acc, _head, _tail in order], marks,
            {name.lower() for name in models}, time.time(), budget, palette,
        )):
            return Text("\n").join([text, *full])
        for row in fit_login(
            lambda login: [
                Text.assemble(head, tail, Text(login_segment(acc, login), style=palette.muted))
                for acc, head, tail in order
            ],
            budget,
        ):
            text.append(row)
        return text
