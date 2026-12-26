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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from claude_swap import oauth, printer, usage_store
from claude_swap.autoswitch import (
    STATE_FILENAME,
    AutoSwitchEngine,
    ThresholdMap,
    _active_reading_blind,
    _binding_at,
    _headroom_by_account,
    no_return_bar,
    rank_candidates_pass,
    rank_priority_candidates,
    rank_verified_landings,
    read_state_file,
)
from claude_swap.exceptions import ClaudeSwitchError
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


def read_engine_state(backup_dir: Path) -> dict:
    """The engine's state file, read without its lock; {} for a missing or
    garbled one."""
    return read_state_file(backup_dir / STATE_FILENAME)


STAYING = "active account below its line: staying"


def rank_switch_candidates(
    snap: AccountsSnapshot,
    settings: AutoSwitchSettings,
    now: float,
    active_number: str | None,
    *,
    state: dict,
    reasons_out: dict[str, str] | None = None,
) -> tuple[list[str], str]:
    """``(ordered, note)``: whom a tick on this snapshot and this engine
    state would switch to, best first, and the line that says why that is
    nobody, ``""`` when an account ranked. ``STAYING``: the tick runs no pass
    because the active account is below its line.

    Built from the engine's own pieces and admitted as ``_tick_inner`` admits.
    ``reasons_out`` gets the cause for a candidate left out.

    Not mirrored: a real tick first releasing a quarantine whose login was
    replaced, the waits before a move (cooldown, unreadable ticks, idle
    token), and whatever needs a request (peers read again, where they can
    be, before an ``active-stale`` move, the refetch before a consume-first
    or priority switch, the checks as a target is entered).
    """
    reasons = {} if reasons_out is None else reasons_out
    accounts = {acc.number: acc for acc in snap.accounts}
    current = active_number
    active = accounts.get(current)
    if active is None:
        return [], "no managed active account: nothing judged"
    if active.kind == "api_key" and not settings.include_api_key_accounts:
        return [], "active account is an API key with no quota to watch: nothing judged"
    models = parse_model_names(settings.model)
    entries = {num: acc.usage for num, acc in accounts.items()}
    usage = {num: entry.decision_value() for num, entry in entries.items()}
    headroom = _headroom_by_account(usage, models)
    policies = {num: acc.policy for num, acc in accounts.items()}
    thresholds = ThresholdMap(
        {n: p.threshold for n, p in policies.items() if p.threshold is not None},
        settings.threshold,
    )
    priority = settings.strategy == "priority-consume-first"
    consume_first = settings.strategy == "consume-first"

    active_headroom = headroom[current]
    below = False
    if active_headroom is not None:
        binding = _binding_at(usage[current], settings, models, thresholds[current])
        below = (
            not binding.over
            if binding is not None
            else (100.0 - active_headroom) < thresholds[current]
        )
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
    quarantine = state.get("quarantine")
    quarantined = set(quarantine) if isinstance(quarantine, dict) else set()
    candidates = [n for n in switchable if n != current and n not in quarantined]
    oauth_candidates = [n for n in candidates if accounts[n].kind != "api_key"]
    api_key_candidates = (
        [n for n in candidates if accounts[n].kind == "api_key"]
        if settings.include_api_key_accounts
        else []
    )
    reasons.update(dict.fromkeys(quarantined, "quarantined"))
    reasons.update({n: "disabled" for n, a in accounts.items() if a.disabled})

    if trigger == "active-stale":
        ordered = rank_verified_landings(
            models=models, oauth_candidates=oauth_candidates, entries=entries,
            usage=usage, headroom=headroom, settings=settings, now=now,
            thresholds=thresholds, policies=policies, reasons=reasons,
        )
    elif priority:
        ordered, _known, _reset = rank_priority_candidates(
            oauth_candidates=oauth_candidates, usage=usage, headroom=headroom,
            current=current, active_enabled=current in switchable,
            settings=settings, now=now, thresholds=thresholds,
            policies=policies, models=models,
        )
        for num in oauth_candidates:
            if num in ordered:
                continue
            if headroom[num] is None:
                reasons[num] = "usage unreadable"
            elif headroom[num] <= 0:
                reasons[num] = "at its limit"
            elif not AutoSwitchEngine._priority_ready(
                usage[num], headroom[num], settings, thresholds[num], models
            ):
                reasons[num] = "over the switch threshold"
            else:
                reasons[num] = "ranks after the active account"
    else:
        no_return, recovered = no_return_bar(
            models=models, trigger=trigger, state=state, usage=usage,
            headroom=headroom, current=current,
            active_headroom=active_headroom, settings=settings, now=now,
            thresholds=thresholds, entries=entries,
        )

        def ranked(barred: str | None) -> tuple[list[str], dict[str, str]]:
            why: dict[str, str] = {}
            ordered, _known, _reset = rank_candidates_pass(
                models=models, trigger=trigger, consume_first=consume_first,
                oauth_candidates=oauth_candidates, no_return=barred,
                usage=usage, headroom=headroom, current=current,
                active_headroom=active_headroom, settings=settings, now=now,
                thresholds=thresholds, reasons=why,
            )
            return ordered, why

        ordered, why = ranked(no_return)
        if no_return is not None and not ordered and recovered:
            unbarred = ranked(None)
            if unbarred[0]:
                ordered, why = unbarred
        reasons.update(why)
    # The last resort. A priority or consume-first move below the line never
    # takes it (an API-key account has no weekly window to consume), and an
    # active-stale move lands on a measured account only.
    if not ordered and trigger not in ("active-stale", "consume-first", "priority"):
        ordered = api_key_candidates
    api_key_cause = (
        "API key: last resort only" if settings.include_api_key_accounts
        else "API key, not included"
    )
    reasons.update({
        n: api_key_cause for n in candidates
        if accounts[n].kind == "api_key" and n not in ordered
    })
    if ordered:
        return ordered, ""
    if trigger == "active-stale":
        return ordered, "no candidate qualifies on the last readings"
    return ordered, "no candidate qualifies"


__all__ = [
    "STAYING",
    "ActionResult",
    "SnapshotSource",
    "format_age",
    "format_duration",
    "last_seen_note",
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
