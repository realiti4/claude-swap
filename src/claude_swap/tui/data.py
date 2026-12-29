"""Data service for the TUI: snapshots, blocking actions, display helpers.

The TUI never parses printed CLI output — it consumes
``ClaudeAccountSwitcher.accounts_snapshot`` (one collect pass, see
switcher.py) and renders structured data. Fetch pacing lives in
``claude_swap.snapshot_source.SnapshotSource`` (shared with any GUI shell);
this module re-exports it for the TUI's use.

Everything here is blocking (file locks, keychain subprocesses, network) and
must be called from a thread worker, never the UI event loop.
"""

from __future__ import annotations

import contextlib
import io
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from claude_swap import oauth, printer, usage_store
from claude_swap.autoswitch import (
    STATE_FILENAME,
    AutoSwitchEngine,
    _active_reading_blind,
    _headroom_by_account,
)
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.lines import window_line
from claude_swap.models import AccountsSnapshot
from claude_swap.settings import AutoSwitchSettings, parse_model_names
from claude_swap.snapshot_source import SnapshotSource
from claude_swap.switcher import last_seen_note, sentinel_note


# ---------------------------------------------------------------------------
# Blocking actions (switch/add/remove) run captured, off the UI thread
# ---------------------------------------------------------------------------


@dataclass
class ActionResult:
    """Outcome of a captured switcher action."""

    ok: bool
    output: str  # captured stdout+stderr, ANSI-colored (render with Text.from_ansi)
    payload: dict | None = None  # structured result for json-capable actions

    @property
    def first_line(self) -> str:
        """First non-empty output line, ANSI-stripped — notification material."""
        from rich.text import Text

        for line in self.output.splitlines():
            plain = Text.from_ansi(line).plain.strip()
            if plain:
                return plain
        return ""


def run_action(fn: Callable[[], dict | None]) -> ActionResult:
    """Run a switcher action capturing stdout+stderr (color forced on).

    ``sys.stdin`` is swapped for an empty stream so an unexpected ``input()``
    raises ``EOFError`` instead of freezing the app (in-scope actions never
    prompt once ``assume_yes``/explicit identifiers are used; this is
    defensive). The redirect is process-global for the duration — fine here
    because the TUI owns the terminal and nothing else prints while it runs.
    """
    buf = io.StringIO()
    payload: dict | None = None
    saved_stdin = sys.stdin
    sys.stdin = io.StringIO()
    try:
        with printer.force_color(), contextlib.redirect_stdout(
            buf
        ), contextlib.redirect_stderr(buf):
            try:
                payload = fn()
            except ClaudeSwitchError as e:
                print(f"Error: {e}")
                return ActionResult(False, buf.getvalue())
            except EOFError:
                print("Error: interactive input is not available here.")
                return ActionResult(False, buf.getvalue())
    finally:
        sys.stdin = saved_stdin
    return ActionResult(
        True, buf.getvalue(), payload if isinstance(payload, dict) else None
    )


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def sentinel_label(sentinel: str, account_num: str | int | None = None) -> str:
    """The same wording ``cswap list`` prints for this sentinel state."""
    return sentinel_note(sentinel, account_num)


def window_pct(last_good: dict | None, key: str) -> float | None:
    """Utilization pct of one window ("five_hour"/"seven_day"), if known."""
    if not isinstance(last_good, dict):
        return None
    window = last_good.get(key)
    if not isinstance(window, dict):
        return None
    pct = window.get("pct")
    return float(pct) if isinstance(pct, (int, float)) else None


def reset_text(window: dict | None, now: float) -> str | None:
    """Live countdown to one window's reset ("resets 2h 13m"), if known.

    Computed from ``resets_at`` at render time — the countdown the API sent
    was correct at *fetch* time and drifts as the measurement ages.
    """
    if not isinstance(window, dict):
        return None
    resets_at = window.get("resets_at")
    if not resets_at:
        return None
    try:
        ts = datetime.fromisoformat(str(resets_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    remaining = ts - now
    if remaining <= 0:
        return "resets now"
    return f"resets {format_duration(remaining)}"


def reset_clock(window: dict | None, now: float) -> str | None:
    """Absolute local reset time ("20:39" / "Jul 14 09:00"), if known.

    None once the reset has elapsed — "resets now" needs no clock.
    """
    if not isinstance(window, dict):
        return None
    resets_at = window.get("resets_at")
    if not resets_at:
        return None
    try:
        reset_utc = datetime.fromisoformat(str(resets_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if reset_utc.timestamp() - now <= 0:
        return None
    return oauth.reset_clock_string(
        reset_utc, datetime.fromtimestamp(now, tz=timezone.utc)
    )


def window_reset_text(last_good: dict | None, key: str, now: float) -> str | None:
    """`reset_text` for one of the top-level 5h/7d windows."""
    if not isinstance(last_good, dict):
        return None
    return reset_text(last_good.get(key), now)


def format_duration(seconds: float) -> str:
    """Compact duration: "45s", "12m", "2h 13m", "3d 4h"."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h}h {m}m" if m else f"{h}h"
    d, h = divmod(s // 3600, 24)
    return f"{d}d {h}h" if h else f"{d}d"


def format_age(age_s: float | None) -> str | None:
    """Measurement age note ("· 2m ago"); None while comfortably fresh."""
    if age_s is None or age_s < usage_store.SERVE_TTL_S:
        return None
    return f"· {format_duration(age_s)} ago"


def clock_stamp() -> str:
    """HH:MM:SS local-time stamp for the event log."""
    return time.strftime("%H:%M:%S")


# ---------------------------------------------------------------------------
# The engine's ranking, for the screens
# ---------------------------------------------------------------------------


def _engine_rules(**attributes: object) -> AutoSwitchEngine:
    """The engine's rules without an engine, which would take locks: only the
    attributes the called methods read are set."""
    rules = AutoSwitchEngine.__new__(AutoSwitchEngine)
    vars(rules).update(attributes)
    return rules


def read_engine_state(backup_dir: Path) -> dict:
    """The engine's state file as the engine reads it."""
    return _engine_rules(state_path=backup_dir / STATE_FILENAME)._read_state()


STAYING = "active account below its line: staying"


def out_of_rotation(snap: AccountsSnapshot, state: dict, now: float) -> dict[str, str]:
    """Account number to the reason the engine would not switch to it: the
    first that holds of ``disabled``, ``quarantined`` (in the engine's state
    file) and ``login ended``."""
    quarantine = state.get("quarantine")
    quarantined = quarantine if isinstance(quarantine, dict) else {}
    reasons: dict[str, str] = {}
    for acc in snap.accounts:
        if acc.disabled:
            reasons[acc.number] = "disabled"
        elif acc.number in quarantined:
            reasons[acc.number] = "quarantined"
        elif acc.login_expires_at is not None and acc.login_expires_at <= now:
            reasons[acc.number] = "login ended"
    return reasons


def rank_switch_candidates(
    snap: AccountsSnapshot,
    settings: AutoSwitchSettings,
    now: float,
    active_number: str | None,
    *,
    state: dict,
) -> tuple[list[str], str]:
    """``(ordered, note)``: accounts best first, and the line that says why a
    tick on these readings and this engine state would switch to nobody.

    With a note of ``""``, ``ordered`` is whom that tick would switch to. With
    ``STAYING`` it is who would follow: whom the tick would switch to with the
    active account at its line (empty under ``best``, whose rows go by
    headroom already). Any other note comes with an empty list.
    """
    ordered, note = _rank_tick(snap, settings, now, active_number, state=state)
    if note != STAYING or settings.strategy == "best":
        return ordered, note
    at_line = _with_active_at_its_line(snap, settings, active_number)
    followers, _note = _rank_tick(at_line, settings, now, active_number, state=state)
    return followers, STAYING


def _with_active_at_its_line(
    snap: AccountsSnapshot, settings: AutoSwitchSettings, active_number: str
) -> AccountsSnapshot:
    """``snap`` with the window binding the active account raised to its line.

    For an account the engine stays on, so it has such a window, under its
    line, and the raise lowers no figure.
    """
    active = next(acc for acc in snap.accounts if acc.number == active_number)
    rules = _engine_rules(_models=parse_model_names(settings.model))
    line = rules._resolve_thresholds(
        settings, policies={active_number: active.policy}
    )[active_number]
    usage = active.usage.last_good
    label = rules._binding(usage, settings, line).label
    pct = window_line(label, line, settings.weekly_threshold)
    key = {oauth.FIVE_HOUR_LABEL: "five_hour", "7d": "seven_day"}.get(label)
    if key:
        raised = {key: {**usage[key], "pct": pct}}
    else:  # a per-model window
        raised = {"scoped": [
            {**s, "pct": pct}
            if isinstance(s, dict) and s.get("name") == label
            and isinstance(s.get("pct"), (int, float))
            else s
            for s in usage["scoped"]
        ]}
    entry = replace(active.usage, last_good={**usage, **raised})
    return replace(
        snap,
        accounts=tuple(
            replace(acc, usage=entry) if acc is active else acc
            for acc in snap.accounts
        ),
    )


def _rank_tick(
    snap: AccountsSnapshot,
    settings: AutoSwitchSettings,
    now: float,
    active_number: str | None,
    *,
    state: dict,
) -> tuple[list[str], str]:
    """Whom one tick on ``snap`` would switch to, best first, else why nobody.

    Built from the engine's own rules and admitted as ``_tick_inner`` admits.
    Not mirrored: a quarantine released for a replaced login, the waits before
    a move (cooldown, unreadable ticks, idle token), the new reads before one,
    and the checks as a target is entered (a ``cswap run`` session that is
    live or unreadable, another account's login in the slot, a failed refresh
    or switch).
    """
    accounts = {acc.number: acc for acc in snap.accounts}
    current = active_number
    if current not in accounts:
        return [], "no managed active account: nothing judged"
    if accounts[current].kind == "api_key" and not settings.include_api_key_accounts:
        return [], "active account is an API key with no quota to watch: nothing judged"
    rules = _engine_rules(_models=parse_model_names(settings.model))
    entries = {num: acc.usage for num, acc in accounts.items()}
    usage = {num: entry.decision_value() for num, entry in entries.items()}
    headroom = _headroom_by_account(usage, rules._models)
    policies = {num: acc.policy for num, acc in accounts.items()}
    thresholds = rules._resolve_thresholds(settings, policies=policies)
    priority = settings.strategy == "priority-consume-first"
    consume_first = settings.strategy == "consume-first"

    active_headroom = headroom[current]
    binding = rules._binding(usage[current], settings, thresholds[current])
    below = binding is not None and not binding.over
    if (active_headroom is None or below) and _active_reading_blind(
        entries[current], now
    ):
        trigger = "active-stale"
    elif active_headroom is None:
        trigger = "failover"
    elif not below:
        trigger = "at-limit" if active_headroom <= 0 else "proactive"
    elif priority:
        trigger = "priority"
    elif consume_first:
        trigger = "consume-first"
    else:
        return [], STAYING

    switchable = [n for n, a in accounts.items() if a.switchable and not a.disabled]
    out = out_of_rotation(snap, state, now)
    candidates = [n for n in switchable if n != current and n not in out]
    oauth_candidates = [n for n in candidates if accounts[n].kind != "api_key"]

    if trigger == "active-stale":
        ordered = rules._rank_verified_landings(
            oauth_candidates=oauth_candidates, entries=entries, usage=usage,
            headroom=headroom, settings=settings, now=now,
            thresholds=thresholds, policies=policies,
        )
    elif priority:
        ordered, _known, _reset = rules._rank_priority_candidates(
            oauth_candidates=oauth_candidates, usage=usage, headroom=headroom,
            current=current, active_enabled=current in switchable,
            settings=settings, now=now, thresholds=thresholds,
            policies=policies,
        )
    else:
        recovered = rules._left_account_recovered(
            state, usage, headroom, active_headroom, settings, now, current,
            thresholds=thresholds, entries=entries,
        )
        no_return = rules._no_return_account(
            trigger, state, headroom, active_headroom, recovered, settings,
            current, usage=usage, thresholds=thresholds,
        )

        def ranked(barred: str | None) -> list[str]:
            return rules._rank_candidates(
                trigger=trigger, consume_first=consume_first,
                oauth_candidates=oauth_candidates, no_return=barred,
                usage=usage, headroom=headroom, current=current,
                active_headroom=active_headroom, settings=settings, now=now,
                thresholds=thresholds,
            )[0]

        ordered = ranked(no_return)
        if no_return is not None and not ordered and recovered:
            ordered = ranked(None)
    # The last resort, for an account that has to be left now.
    if (
        not ordered
        and settings.include_api_key_accounts
        and trigger in ("proactive", "at-limit", "failover")
    ):
        ordered = [n for n in candidates if accounts[n].kind == "api_key"]
    if ordered:
        return ordered, ""
    # These two move an account that is below its line, so with no one better it stays.
    if trigger in ("consume-first", "priority"):
        return [], STAYING
    if trigger == "active-stale":
        return [], "no candidate qualifies on the last readings"
    return [], "no candidate qualifies"


__all__ = [
    "ActionResult",
    "SnapshotSource",
    "format_age",
    "format_duration",
    "last_seen_note",
    "out_of_rotation",
    "rank_switch_candidates",
    "read_engine_state",
    "reset_clock",
    "reset_text",
    "run_action",
    "sentinel_label",
    "clock_stamp",
    "window_pct",
    "window_reset_text",
]
