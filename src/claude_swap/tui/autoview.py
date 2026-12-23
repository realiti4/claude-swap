"""Live auto-switch screen: the real engine, visualized.

Runs :class:`AutoSwitchEngine` in a thread worker and renders its typed
events. Opens in **dry-run** — opening a view must never start switching
accounts on its own; going live is an explicit, confirmed action. The
engine's own state file semantics (shared cooldown, quarantine list, state
lock) make it safe to run alongside an external ``cswap auto``.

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
    ThresholdMap,
    _active_reading_blind,
    _binding_at,
    _headroom_by_account,
    consume_first_rank_key,
    empty_pass_refusal,
    no_peer_refusal,
    pct_label,
    rank_candidates_pass,
)
from claude_swap.json_output import USAGE_API_KEY, USAGE_NO_CREDENTIALS
from claude_swap.lines import binding_window
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.settings import (
    SETTING_SPECS,
    load_settings,
    parse_model_names,
    set_setting,
)
from claude_swap.tui import data
from claude_swap.tui.modals import ConfirmModal
from claude_swap.tui.theme import Palette
from claude_swap.tui.widgets import (
    AccountsPanel,
    fit_login,
    login_segment,
    spend_row,
    usage_rows,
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
    if role == "sev_crit" and getattr(event, "deliberate_wait", False):
        # The map keys on the KIND and this kind carries two states; the
        # critical colour overstates a hold whose gate proves every candidate
        # was READ and one still holds quota.
        role = "sev_warn"
    if role is not None:
        style = getattr(palette, role)
    else:
        style = palette.muted if event.kind in _QUIET_KINDS else palette.foreground
    text = Text()
    text.append(f"{data.clock_stamp()}  ", style=palette.muted)
    text.append(event.human(), style=style)
    return text


# Triggers whose pass the panel never runs, each with WHY: a state the tick
# acts on out of sight of a snapshot (an unreadable or blind active counts
# ticks toward leaving) or ranks through a pass of its own. Never "no candidate
# qualifies", the claim only a real, empty pass earns.
_UNMODELED_TEXT = {
    "below-threshold": "not previewed (active below threshold)",
    "unreadable-active": "not previewed (active status unknown)",
    "active-stale": "not previewed (active status stale)",
    "priority": "not previewed (priority strategy)",
}


# The panel's words for each refusal the tick reaches around its pass, one
# key per literal `no_peer_refusal` and `empty_pass_refusal` return (the
# engine's own reading of the state, shared with the tick). A hold the engine
# calls healthy (NO_ACTION) is worded as a hold, never as a block. The
# "below-threshold" here is the consume-first hold with no OAuth peer, not
# `best` below its line (`_UNMODELED_TEXT`).
_REFUSAL_TEXT = {
    "below-threshold": "holding (below its line, no other OAuth account to compare)",
    "no-candidates": "no account to switch to",
    "no-comparison": "no candidate has readable usage",
    "reset-unknown": "holding (the active account's weekly reset is unknown)",
    "already-consuming-soonest":
        "holding (no sooner-resetting account with room to spare)",
    "no-qualifying-candidate": "no candidate qualifies",
    "deliberate-wait": "holding for a nearer reset than any peer offers",
    "all-exhausted": "all accounts exhausted",
}


def _engine_order(
    snap: AccountsSnapshot,
    settings,
    active_number: str | None,
    now: float,
    *,
    overloaded: bool,
) -> tuple[list[str], str, set[str]]:
    """(ordered, note, short): the order the engine's own pass
    (`rank_candidates_pass`) gives this snapshot, never a key of the panel's
    own. The trigger comes from the active's reading as `_tick_inner`
    classifies it (`overloaded` is the engine's own verdict, a trace the
    snapshot lacks), and a trigger in `_UNMODELED_TEXT` runs no pass. The
    note is the panel's words for why nobody is previewed, empty when somebody
    is. `short` is the peers the landing-room bar alone refuses: admitted by
    the same pass with the margin at 0, the setting that removes the bar, and
    not at the configured one. State a snapshot lacks (cooldown, the no-return
    and refusal bars, quarantine, the failover count) is not modeled."""
    models = parse_model_names(settings.model)
    usage = {acc.number: acc.usage.decision_value() for acc in snap.accounts}
    bars = ThresholdMap(
        {a.number: a.policy.threshold for a in snap.accounts if a.policy.threshold is not None},
        settings.threshold,
    )
    headroom = _headroom_by_account(usage, models)
    active_h = headroom.get(active_number)
    blind = _active_reading_blind(
        next((a.usage for a in snap.accounts if a.number == active_number), None), now
    )
    if settings.strategy == "priority-consume-first":
        trigger = "priority"
    elif any(a.number == active_number and a.disabled for a in snap.accounts):
        trigger = "disabled-active"
    elif active_h is None:
        # Before `overloaded`: the burst outranks the headroom read only on
        # the tick's own gates (an API-key active it may not leave, a hold on
        # the active's last reading), which a snapshot cannot see.
        trigger = "active-stale" if blind else "unreadable-active"
    elif overloaded:
        trigger = "overloaded"
    else:
        # Each window against its own line, as the tick reads it.
        binding = _binding_at(usage.get(active_number), settings, models, bars[active_number])
        below = (
            not binding.over
            if binding is not None
            else (100.0 - active_h) < bars[active_number]
        )
        if below and blind:
            # The tick counts toward `active-stale` here and ranks nothing it
            # has not measured; a reading at or over a line is acted on, below.
            trigger = "active-stale"
        elif below:
            trigger = "consume-first" if settings.strategy == "consume-first" else "below-threshold"
        else:
            trigger = "at-limit" if active_h <= 0 else "proactive"
    if trigger in _UNMODELED_TEXT:
        return [], _UNMODELED_TEXT[trigger], set()

    peers = [
        a for a in snap.accounts
        if a.number != active_number and a.switchable and not a.disabled
    ]
    oauth_peers = [a.number for a in peers if a.kind != "api_key"]
    key_peers = [
        a.number for a in peers
        if a.kind == "api_key" and settings.include_api_key_accounts
    ]
    if refusal := no_peer_refusal(
        trigger=trigger, active_headroom=active_h,
        oauth_candidates=oauth_peers, api_key_candidates=key_peers,
    ):
        return [], _REFUSAL_TEXT[refusal], set()

    def rank(cfg):
        return rank_candidates_pass(
            models=models, trigger=trigger, consume_first=cfg.strategy == "consume-first",
            oauth_candidates=oauth_peers, no_return=None, usage=usage, headroom=headroom,
            current=active_number, active_headroom=active_h, settings=cfg, now=now,
            thresholds=bars,
        )

    ordered, any_known, active_reset_ts, waiting = rank(settings)
    short = (
        set(rank(replace(settings, hysteresis_pct=0.0))[0]) - set(ordered)
        if trigger == "consume-first" else set()
    )
    if not ordered and key_peers and trigger != "consume-first":
        # The tick's last resort when it must move: a metered API-key slot.
        return key_peers, "", short
    if ordered:
        return ordered, "", short
    return [], _REFUSAL_TEXT[empty_pass_refusal(
        trigger=trigger, any_known=any_known, active_reset_ts=active_reset_ts,
        waiting_for_recovery=waiting,
        candidate_headrooms=[headroom.get(n) for n in oauth_peers],
    )], short


class AutoScreen(Screen):
    BINDINGS = [
        Binding("l", "toggle_live", "Go live / dry-run"),
        Binding("t", "adjust_threshold", "Threshold"),
        Binding("c", "toggle_cache_aware", "Cache-aware"),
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
        # `cswap tui --auto` only. The engine starts LIVE without the modal
        # because the flag IS the consent, for that launch alone.
        self._start_live = start_live
        # Session-only threshold adjustment (t, then arrows). Never written
        # to settings.json — same memory-only precedent as the dry-run
        # toggle. ``_configured_threshold`` is the mount-time file value the
        # screen reverts to on exit; ``_entry_threshold`` is the value when
        # adjust mode was entered (wake/log only on a net change).
        self._adjusting = False
        self._configured_threshold: float | None = None
        self._entry_threshold: float | None = None
        # The file's strategy at mount: the pin arms cache-aware on it, so `c`
        # and the summary's cache-aware segment follow it, not the session copy.
        self._configured_strategy: str | None = None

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
        # The bar tick everywhere reads app.threshold_pct, loaded once at app
        # startup — sync it to the fresh file value so bars and engine agree,
        # and remember that value: unmount restores it (only the session
        # adjustment reverts, not this correction).
        self._configured_threshold = self._settings.threshold
        self._configured_strategy = self._settings.strategy
        self.app.threshold_pct = self._settings.threshold
        # The weekly line is not session-adjustable, so this is only the same
        # sync-to-the-file correction; nothing to restore on unmount.
        self.app.weekly_threshold_pct = self._settings.weekly_threshold
        self._update_summary()
        self.watch(self.app, "snapshot", self._on_snapshot)
        self.watch(self.app, "refresh_status", self._on_refresh_status)
        self.watch(self.app, "theme", self._on_theme_change)
        # ONLY `cswap tui --auto` starts LIVE. Entering the view from the
        # menu always starts dry-run, because opening a view must never
        # begin switching accounts — and a persisted "yes" is not consent
        # for a launch nobody asked to be live. A setting read
        # here would let one confirmed "Go live" make every later menu visit
        # switch accounts unasked, on every machine sharing settings.json.
        self._start_engine(dry_run=not self._start_live)

    def on_unmount(self) -> None:
        if self._engine is not None:
            self._engine.stop("view closed")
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

    def action_back(self) -> None:
        if self._adjusting:
            self._end_adjust()
            return
        self.app.pop_screen()

    # -- threshold adjust mode ------------------------------------------------

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in ("threshold_step", "adjust_done") and not self._adjusting:
            return False  # hidden and inert until adjust mode is armed
        if action == "toggle_cache_aware":
            return self._configured_strategy == "dynamic"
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

    def action_toggle_cache_aware(self) -> None:
        # Persisted, unlike `t`: the pin is another process and reads the
        # file. Nothing for the engine to apply (it never reads this).
        value = not load_settings(self.app.switcher.backup_dir).cache_aware
        try:
            set_setting(
                self.app.switcher.backup_dir, "autoswitch.cacheAware",
                "true" if value else "false",
            )
        except Exception as exc:  # best-effort, like the theme; never crash the UI
            self.notify(f"Could not save cache-aware: {exc}", severity="warning")
            return
        self._settings = replace(self._settings, cache_aware=value)
        self._update_summary()
        self.query_one("#event-log", RichLog).write(
            Text(
                f"— cache-aware {'on' if value else 'off'} —",
                style=Palette.from_theme(self.app.current_theme).muted,
            )
        )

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
        if self._configured_strategy == "dynamic":
            text.append(f" · cache-aware {'on' if self._settings.cache_aware else 'off'}")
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
            # This view reads the store only, so no other pass renews.
            renews_in_dry_run=True,
        )
        self._engine = engine
        # A LIVE request the engine could not honor: another LIVE engine holds
        # the machine's lock. Report what actually started, not what was asked
        # for — the badge reads engine.dry_run, so it is already right.
        dry_run = engine.dry_run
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
        # The engine can PROMOTE itself mid-run: a demotion is a contention
        # answer, and the holder eventually exits. Nothing else re-reads
        # `dry_run` after mount, so the badge would keep saying DRY-RUN over a
        # live engine — worse than the stuck-dry-run it fixes, because now the
        # display disagrees with what is actually switching accounts.
        self._update_badge()
        if event.kind == "switch":
            self.app.request_refresh()

    def action_toggle_live(self) -> None:
        if self._engine is None:
            return
        if self._engine.dry_run:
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
        else:
            self._restart_engine(dry_run=True)

    def _on_live_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._restart_engine(dry_run=False)

    def _restart_engine(self, *, dry_run: bool) -> None:
        if self._engine is not None:
            self._engine.stop("switched to dry-run" if dry_run else "switched to LIVE")
        self._start_engine(dry_run=dry_run)

    def _update_badge(self) -> None:
        badge = self.query_one("#mode-badge", Static)
        if self._engine is not None and not self._engine.dry_run:
            badge.update(" LIVE ")
            badge.set_classes("live")
        else:
            badge.update(" DRY-RUN ")
            badge.set_classes("dry")

    # -- candidates -----------------------------------------------------------

    def _on_refresh_status(self, _status: str) -> None:
        self._update_summary()

    def _on_snapshot(self, snap: AccountsSnapshot | None) -> None:
        if snap is None:
            return
        self.query_one("#candidates", Static).update(
            self._candidates_text(snap, active_number=snap.active_number)
        )

    def _candidates_text(
        self, snap: AccountsSnapshot, active_number: str | None
    ) -> Text:
        """Switch targets ranked the way the engine's strategy would rank them."""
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
        # The strategy's bare key, for the rows the engine's pass refuses.
        consume_first = bool(
            self._settings
            and self._settings.strategy in ("consume-first", "weekly-first")
        )
        now = time.time()
        # THE ENGINE'S OWN ADMISSION AND ORDER decide the rows it admits; a
        # refused row keeps the strategy's bare key below, behind every
        # admitted one.
        engine = self._engine
        ordered, note, short = (
            _engine_order(
                snap, settings, active_number, now,
                overloaded=engine is not None
                and active_number is not None
                and engine.overloaded_account == active_number,
            )
            if settings else ([], "", set())
        )
        ranked: list[tuple[tuple, str]] = []  # (sort key, number)
        # (acc while the row can carry a re-login note, name, the rest)
        lines: dict[str, tuple[AccountSnapshot | None, Text, Text]] = {}
        for acc in snap.accounts:
            if acc.number == active_number:
                continue
            # A slot with no stored login is still a place you can GO — that
            # is how you fill one. Dropping it from this list
            # entirely would show a machine with the roster but not the credentials
            # fewer accounts here than the engine's own log lists. A row
            # that says why it cannot be picked beats a row that isn't there.
            if not acc.switchable:
                head, entry = Text(), Text()
                head.append(f"\n  {acc.number:>2}  ", style=palette.muted)
                head.append(acc.email, style=palette.muted)
                # From SENTINEL_NOTES, not written here: an API-key slot has no
                # login to restore, and the switch screen reads the same table,
                # so both surfaces must describe a slot identically.
                # The slot's OWN sentinel first: unswitchable is not always
                # "nothing stored". A backup that exists but could not be READ
                # reads USAGE_KEYCHAIN_UNAVAILABLE, and sending that slot to
                # `cswap add` overwrites a working stored grant. `kind` still
                # wins for api_key — the sentinel diverges from it behind a
                # locked keychain.
                why = data.sentinel_label(
                    USAGE_API_KEY if acc.kind == "api_key"
                    else acc.usage.sentinel or USAGE_NO_CREDENTIALS,
                    acc.number,
                )
                entry.append(f"  {why}", style=palette.sev_warn)
                lines[acc.number] = (None, head, entry)  # no stored login, no re-login note
                ranked.append(((1000.0,), acc.number))   # last: never a target
                continue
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
                ranked.append(((998.0,), acc.number))
            elif binding is None:
                # An extra-usage (pay-as-you-go) account has no 5h/7d window,
                # so binding_window answers None — but it is not unknown, it has
                # a SPEND budget, and the watch screen already renders it.
                # `relevant_windows` excludes spend on purpose (a separate
                # axis from a rate-limit window), so this row was the only
                # place the same account read two different ways.
                spend = spend_row(
                    usage_rows(acc.usage.last_good, time.time())
                )
                if spend is not None:
                    _label, spend_pct, spend_suffix, _full = spend
                    entry.append("  $$ ", style=palette.muted)
                    entry.append(f"{spend_pct:.0f}%",
                                 style=palette.severity(spend_pct))
                    entry.append(f" · {spend_suffix}", style=palette.muted)
                else:
                    entry.append("  usage unknown", style=palette.muted)
                # RANKED LAST EITHER WAY. Spend is not headroom: folding it
                # into the sort key would change which account the engine
                # picks, and the ranking axis is not this row's to move.
                ranked.append(((999.0,), acc.number))
            else:
                # Per-window chips, from the same helper the dashboard uses
                # (data.window_chip_label) so one account cannot read two ways.
                chips = [
                    (key, label, data.window_pct(acc.usage.last_good, key))
                    for label, key in (("5h", "five_hour"), ("7d", "seven_day"))
                ]
                chips = [c for c in chips if c[2] is not None]
                if binding.label not in ("5h", "7d"):
                    # A per-model window binds: no top-level key (None reads
                    # no countdown in window_chip_label), so chip it from the
                    # binding itself, which also makes `chips` non-empty.
                    chips.append((None, binding.label, binding.pct))
                for i, (key, label, wpct) in enumerate(chips):
                    entry.append("  " if i == 0 else " · ", style=palette.muted)
                    entry.append(
                        data.window_chip_label(acc.usage.last_good, key, label, now),
                        style=palette.muted,
                    )
                    entry.append(f"{wpct:.0f}%", style=palette.severity(wpct))
                    if (
                        weekly is not None or acc.policy.threshold is not None
                    ) and label == binding.label:
                        entry.append(
                            f" (line {pct_label(binding.line)}%)",
                            style=palette.muted,
                        )
                if consume_first:
                    key = consume_first_rank_key(
                        acc.usage.last_good,
                        line,
                        now,
                        models,
                        weekly_threshold=weekly,
                        scale=threshold,
                    )
                else:
                    key = (-binding.line_headroom,)
                if acc.number in short:
                    entry.append(
                        "  too little room under its line", style=palette.sev_warn
                    )
                ranked.append((key, acc.number))
            lines[acc.number] = (acc, head, entry)

        text = Text()
        text.append("Next best", style=palette.muted)
        if not ranked:
            # Reached only when this is the sole account. Slots that cannot be
            # switched to are listed above with the reason, so "no other
            # accounts" is literal, not a filter's side effect.
            text.append("\n  no other accounts", style=palette.muted)
            return text
        if note:
            # Rows are still listed, but none is something a tick would switch to.
            text.append(f"\n  {note}", style=palette.muted)
        place = {number: i for i, number in enumerate(ordered)}
        order = [lines[number] for _key, number in sorted(
            ranked,
            key=lambda kn: ((0, place[kn[1]]) if kn[1] in place else (1, *kn[0]), kn[1]),
        )]
        # The box has no width before its first layout; its CSS padding is 2 a side.
        budget = self.query_one("#candidates", Static).size.width or self.app.size.width - 4
        # Only the rows that can carry a re-login note are fitted: an
        # unswitchable row's long note would otherwise fail every form and
        # drop the note from the rows that have one.
        fitted = iter(
            fit_login(
                lambda login: [
                    Text.assemble(
                        head, tail, Text(login_segment(acc, login), style=palette.muted)
                    )
                    for acc, head, tail in order
                    if acc
                ],
                budget,
            )
        )
        for acc, head, tail in order:
            text.append(next(fitted) if acc else Text.assemble(head, tail))
        return text
