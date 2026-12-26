"""macOS menu bar app for claude-swap (``cswap --menubar``).

A thin GUI shell over ``ClaudeAccountSwitcher`` and the core auto-switch engine
(``claude_swap.autoswitch``) — it never re-implements account, usage, or
auto-switch logic. Usage for display comes from ``switcher.accounts_snapshot()``
(backed by the shared usage store); auto-switching, when enabled, runs the same
``AutoSwitchEngine`` the CLI's ``cswap auto`` drives, sharing
``autoswitch_state.json`` and the ``autoswitch.*`` settings. The menu bar keeps
only its own display preferences.

Built on ``rumps`` (an optional extra, macOS only). The pure helpers below
(settings, formatting, log parsing) are import-safe without rumps so they can be
unit-tested in CI; ``rumps`` is imported lazily inside the app glue.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import plistlib
import re
import shlex
import sys
import threading
import time
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from claude_swap import launch_agent, oauth, pace
from claude_swap.exceptions import ClaudeSwitchError, CredentialReadError
from claude_swap.fsutil import atomic_write_text
from claude_swap.printer import warning
from claude_swap.switcher import SENTINEL_NOTES, USAGE_RELOGIN_REQUIRED, sentinel_note

ICON = "⇄"
REFRESH_CHOICES: tuple[int, ...] = (30, 60, 300)
AUTO_THRESHOLD_CHOICES: tuple[int, ...] = (80, 90, 95, 98)
TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")
SWITCH_HISTORY_LIMIT = 10
# How long an identical engine error stays quiet after being surfaced. The
# engine retries every tick, so an unconditional notification is a storm; an
# unconditional drop is how a broken auto-switch looked healthy for two days.
ENGINE_ERROR_REPEAT_S = 3600.0
NOTIFICATION_BUNDLE_ID = "com.claude-swap.menubar"


def ensure_notification_identity(
    executable: Path | None = None,
    *,
    platform: str = sys.platform,
) -> Path | None:
    """Ensure rumps can resolve a bundle identifier for notifications.

    Fallback for runs outside the wrapper bundle (``claude_swap.app_bundle``),
    whose Info.plist already carries the identifier: a bare command-line
    interpreter has no app bundle, so rumps looks for an ``Info.plist`` beside
    it. uv/pipx reinstalls can recreate that environment; repair the tiny
    plist on every launch when needed.
    """
    if platform != "darwin":
        return None
    path = (executable or Path(sys.executable)).parent / "Info.plist"
    data: dict = {}
    try:
        if path.exists():
            try:
                loaded = plistlib.loads(path.read_bytes())
            except Exception:
                loaded = None  # unreadable/corrupt — rebuild from scratch
            if isinstance(loaded, dict):
                data = loaded
        changed = False
        if not data.get("CFBundleIdentifier"):
            data["CFBundleIdentifier"] = NOTIFICATION_BUNDLE_ID
            changed = True
        if not data.get("CFBundleName"):
            data["CFBundleName"] = "claude-swap"
            changed = True
        if changed or not path.exists():
            # atomic: an interrupted write must not leave a half-written plist
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(plistlib.dumps(data))
            os.replace(tmp, path)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        logging.getLogger("claude-swap").warning(
            "Could not prepare menu-bar notification identity: %s", exc
        )
        return None
    return path


@dataclass
class MenuBarSettings:
    """User-configurable menu bar display behavior, persisted as JSON.

    Only display preferences and the auto-switch on/off toggle live here.
    Auto-switch *policy* (threshold, cooldown, hysteresis, …) is core config,
    read/written through ``claude_swap.settings`` (the ``autoswitch.*`` keys),
    so the CLI and the menu bar share one source of truth.
    """

    show_account_name: bool = True
    title_pct: str = "both"  # one of TITLE_PCT_CHOICES
    title_scoped: bool = False  # append per-model weekly limits (e.g. Fable) to the title
    refresh_interval: int = 60
    auto_switch_enabled: bool = False

    @classmethod
    def load(cls, path: Path) -> "MenuBarSettings":
        """Load settings, falling back to defaults on any problem.

        Unknown keys are ignored; a value whose type doesn't match the field
        default is dropped (that field keeps its default). A missing or
        unparseable file yields all-defaults.
        """
        defaults = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs = {}
        for f in fields(cls):
            if f.name in raw and isinstance(raw[f.name], type(getattr(defaults, f.name))):
                kwargs[f.name] = raw[f.name]
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write settings as pretty JSON, creating parent directories.

        Atomic, because the CLI and the running menu bar both write this file
        and :meth:`load` reads a torn write as all-defaults, which would turn
        auto-switch off without anyone touching the menu.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(asdict(self), indent=2), mode=0o600)


# ---- pure display helpers (operate on the usage-window dict shape produced by
# ---- oauth.build_usage_result / stored in UsageEntry.last_good) --------------

def tightest_pct(usage: dict | str | None) -> float | None:
    """Highest 5h/7d utilization percentage, or None if unknown.

    Surfaces the binding window's utilization for display. Spend is excluded —
    it isn't a rate-limit window.
    """
    if not isinstance(usage, dict):
        return None
    pcts = [
        window["pct"]
        for window in (usage.get("five_hour"), usage.get("seven_day"))
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float))
    ]
    return max(pcts) if pcts else None


def _window_pct(usage: dict | str | None, key: str) -> float | None:
    """Utilization pct for a usage window (``five_hour``/``seven_day``), or None."""
    if isinstance(usage, dict):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            return float(window["pct"])
    return None


def _resets_at_ts(window: dict | str | None) -> float:
    """POSIX timestamp of a usage window's ``resets_at``; inf if missing/bad."""
    if isinstance(window, dict):
        ra = window.get("resets_at")
        if isinstance(ra, str):
            try:
                return datetime.fromisoformat(ra).timestamp()
            except ValueError:
                pass
    return float("inf")


def _live_countdown(window: dict | str | None, now: float) -> str | None:
    """Time until a usage window resets, computed live from ``resets_at``.

    The cached usage dict's ``countdown`` string is frozen at fetch time, so a
    stale (e.g. last-known-good) entry would show a wrong remaining time. Deriving
    it from the absolute ``resets_at`` keeps it correct between/without refetches.
    Returns ``None`` when there's no ``resets_at`` or it has already passed.
    """
    ts = _resets_at_ts(window)
    if ts == float("inf"):
        return None
    remaining = int(ts - now)
    if remaining <= 0:
        return None
    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _title_figure(window: dict | None, now: float) -> str | None:
    """A window's figure for the title: ``"47%"``, or ``"?"`` once its
    recorded reset has passed (``oauth.window_reset_passed``: the stored
    figure describes the window that ended). The placeholder keeps the other
    figures in place, since the title tells 5h from 7d by position alone.
    None for a window the account lacks or one reported without a figure.
    """
    if oauth.window_reset_passed(window, now):
        return "?"
    if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
        return f"{window['pct']:.0f}%"
    return None


MENU_NOTE_LIMIT = 40

# A reading older than this many display intervals is called stale in the
# health row, but never sooner than STALE_USAGE_FLOOR_S: while the engine
# runs, the display reads store-only and the engine polls the active account
# on its own cadence, so three short display intervals would be too strict.
STALE_REFRESH_INTERVALS = 3
STALE_USAGE_FLOOR_S = 15 * 60


@dataclass(frozen=True)
class EngineStoppedEvent:
    """Queued by the menu bar's engine thread when its ``run_loop`` ends.

    Carries the engine object, not just a flag: a restart starts the
    replacement before the old thread has finished, so the old thread's exit
    must be matched against the engine the app hosts *now* before anything is
    cleared (see :func:`engine_exit_applies`). ``error`` is the exception that
    ended the loop, or None when it returned on its own.
    """

    kind: ClassVar[str] = "engine-stopped"
    engine: object
    error: str | None = None

    def human(self) -> str:
        return self.error or "the engine loop ended on its own"


def engine_exit_applies(current, stopped) -> bool:
    """Whether a stopped engine is the one the menu bar currently hosts.

    False for a predecessor that finished after a restart, and for an engine
    the app already let go of through its own stop.
    """
    return current is not None and current is stopped


def _age_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if hours < 1:
        return f"{minutes}m ago"
    if days < 1:
        return f"{hours}h {minutes % 60}m ago"
    return f"{days}d {hours % 24}h ago"


def active_usage_age(snapshot: dict, now: float | None = None) -> float | None:
    """Seconds since the active account's usage was last read, or None.

    The health row dates the measurement, not the display's last look at the
    store: a store-only refresh (the engine paces all fetching while it runs)
    would otherwise call a two-hour-old reading "just now".
    """
    now = time.time() if now is None else now
    for row in snapshot.get("accounts") or []:
        if row[2]:  # is_active
            fetched_at = row[7]
            return max(0.0, now - fetched_at) if fetched_at else None
    return None


def health_label(
    *,
    auto_enabled: bool,
    engine_running: bool,
    usage_age: float | None,
    refresh_interval: int,
) -> tuple[str, bool]:
    """The menu's first row: ``(label, attention)``.

    Four states hide behind "the icon is there": auto-switch off in settings,
    enabled with the engine running, enabled with no engine (it failed to
    start or its thread died), and usage that stopped being read. The row
    names the first three and dates the fourth from the active account's last
    reading (:func:`active_usage_age`); ``attention`` is True for the state
    that needs a click, so the caller can wire a restart to the row and flag
    the title.
    """
    if not auto_enabled:
        status, attention = "Auto-switch off", False
    elif engine_running:
        status, attention = "Auto-switch running", False
    else:
        status, attention = "⚠ Auto-switch stopped, click to restart", True
    stale_after = max(STALE_REFRESH_INTERVALS * refresh_interval, STALE_USAGE_FLOOR_S)
    if usage_age is None:
        usage = "no usage reading yet"
    elif usage_age > stale_after:
        usage = f"usage stale, read {_age_text(usage_age)}"
    else:
        usage = f"usage read {_age_text(usage_age)}"
    return f"{status} · {usage}", attention


def menu_note(note: str, limit: int = MENU_NOTE_LIMIT) -> str:
    """The state half of a sentinel note, sized for a menu row.

    ``SENTINEL_NOTES`` carry a remedy after an em dash ("re-login needed —
    refresh token dead; run: cswap login"), which
    ``cswap list`` has the width for. A menu is as wide as its widest row, so
    one expired account otherwise doubles the menu and pushes every other
    row's numbers to the far edge. The row keeps the state; the full note
    travels as the row's tooltip (see ``rebuild_menu``).
    """
    state = note.split(" — ", 1)[0].strip()
    if len(state) > limit:
        state = state[: limit - 1].rstrip() + "…"
    return state


def _set_tooltip(item, text: str) -> None:
    """Attach ``text`` as the row's hover tooltip; NSMenuItem carries one natively."""
    ns_item = getattr(item, "_menuitem", None)
    if ns_item is not None and hasattr(ns_item, "setToolTip_"):
        ns_item.setToolTip_(text)


def usage_summary(
    usage: dict | str | None, now: float | None = None, fetched_at: float | None = None
) -> str:
    """One-line usage summary for an account row (reset countdown computed live).

    ``fetched_at`` is the underlying measurement's fetch time (may be older
    than ``now`` when serving last-good data) — used only to flag a weekly
    window that's meaningfully ahead of pace (issue #125), never the 5h one.
    """
    if isinstance(usage, str):
        return menu_note(usage)
    if usage is None:
        return "usage unavailable"
    if now is None:
        now = time.time()
    parts: list[str] = []
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        # A refused setup-token probe leads the row: the account is at its
        # limit until the refusal ends, however low the windows below read.
        seg = "rejected (!)"
        countdown = _live_countdown(rejected, now)
        if countdown:
            seg += f" ({countdown})"
        parts.append(seg)
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = usage.get(key)
        if oauth.window_reset_passed(window, now):
            # The stored figure describes the window that ended: no figure,
            # and nothing to measure against pace.
            parts.append(f"{label} ?")
            continue
        pace_result = None
        if key == "seven_day":
            pace_result = pace.compute_pace(window, fetched_at=fetched_at)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            seg = f"{label} {window['pct']:.0f}%"
            if key == "seven_day" and pace_result and pace_result.ahead:
                seg += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"  # time until this window resets
            parts.append(seg)
    # Per-model weekly limits (e.g. Fable), from the usage API's ``limits`` array.
    for window in usage.get("scoped") or []:
        if oauth.window_reset_passed(window, now):
            if window.get("name"):
                parts.append(f"{window['name']} ?")  # as the 5h/7d rows above
            continue
        pace_result = pace.compute_pace(window, fetched_at=fetched_at)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)) and window.get("name"):
            seg = f"{window['name']} {window['pct']:.0f}%"
            if window["pct"] >= 100:
                seg += " (!)"  # maxed model — the usual reason to switch
            elif pace_result and pace_result.ahead:
                seg += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"
            parts.append(seg)
    spend = usage.get("spend")
    if isinstance(spend, dict) and isinstance(spend.get("pct"), (int, float)):
        parts.append(f"$ {spend['pct']:.0f}%")
    return " · ".join(parts) if parts else "usage unavailable"


def format_account_label(
    num,
    email: str,
    usage: dict | str | None,
    now: float | None = None,
    alias: str | None = None,
    disabled: bool = False,
    fetched_at: float | None = None,
    login_expires_at: float | None = None,
    quarantined: bool = False,
) -> str:
    """Build one account row's menu label.

    Ends with ``· re-login in 5d 12h`` while the slot's stored login is due
    (:func:`oauth.format_login_expiry`, the same judgement the CLI/TUI views
    use), last so its position is what stays constant in a proportional-font
    NSMenu row.
    """
    label = f"{alias}  ({email})" if alias else email
    marker = "  (disabled)" if disabled else ""
    row = f"{num}  {label}{marker}  {usage_summary(usage, now, fetched_at)}"
    note = oauth.format_login_expiry(login_expires_at, quarantined, now)
    return f"{row} · {note}" if note else row


def _local_part(email: str, limit: int = 12) -> str:
    """Email text before '@', truncated with a trailing '*' marker."""
    local = email.split("@", 1)[0]
    if len(local) > limit:
        return local[: limit - 1] + "*"
    return local


def _scoped_weekly_stand_in(usage: dict, now: float) -> str | None:
    """The 7d slot's figure for an account with no overall weekly window.

    Team and Enterprise seats report ``seven_day`` as null; their only weekly
    limit is a per-model ``scoped`` window (#476). The fullest one whose reset
    lies ahead stands in, named so it is not read as an overall weekly cap:
    ``"Fable 12%"``. Only when the usage has no ``seven_day`` window at all.
    """
    if isinstance(usage.get("seven_day"), dict):
        return None
    scoped = [
        w for w in usage.get("scoped") or []
        if isinstance(w, dict) and w.get("name") and isinstance(w.get("pct"), (int, float))
    ]
    if not scoped:
        return None
    window = max(scoped, key=lambda w: (not oauth.window_reset_passed(w, now), w["pct"]))
    figure = _title_figure(window, now)
    return f"{window['name']} {figure}" if figure is not None else None


def format_title(
    active_email: str | None,
    active_usage: dict | str | None,
    settings: MenuBarSettings,
    now: float | None = None,
    alias: str | None = None,
    *,
    attention: bool = False,
) -> str:
    """Build the menu-bar title from the active account and settings.

    ``attention`` prefixes a warning sign: auto-switch is enabled but not
    running, which the closed menu would otherwise never show.
    """
    icon = f"⚠ {ICON}" if attention else ICON
    if active_email is None:
        return icon
    if now is None:
        now = time.time()
    segments: list[str] = []
    if settings.show_account_name:
        segments.append(alias if alias else _local_part(active_email))
    if isinstance(active_usage, dict) and isinstance(active_usage.get("rejected"), dict):
        segments.append("rejected (!)")
    windows = active_usage if isinstance(active_usage, dict) else {}
    for key, shown_in in (("five_hour", ("5h", "both")), ("seven_day", ("7d", "both"))):
        if settings.title_pct in shown_in:
            figure = _title_figure(windows.get(key), now)
            if figure is not None:
                segments.append(figure)
            elif key == "seven_day" and not settings.title_scoped:
                fallback = _scoped_weekly_stand_in(windows, now)
                if fallback is not None:
                    segments.append(fallback)
    if settings.title_scoped:
        # Per-model weekly limits (e.g. Fable), same shape as the dropdown
        # rows; named so multiple scoped models stay distinguishable.
        for window in windows.get("scoped") or []:
            figure = _title_figure(window, now)
            if figure is not None and window.get("name"):
                segments.append(f"{window['name']} {figure}")
    if not segments:
        return icon
    return f"{icon} " + " · ".join(segments)


def format_usage_log(email: str, usage: dict | str | None) -> str | None:
    """A log line of an account's session (5h) and weekly (7d) limits.

    Uses each window's absolute reset ``clock`` rather than a live countdown,
    since log lines are already timestamped. Returns ``None`` when no numeric
    window is available (sentinels, ``None``, or spend-only) so callers can skip
    logging nothing.
    """
    parts: list[str] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        pct = _window_pct(usage, key)
        if pct is None:
            continue
        window = usage.get(key)  # a dict — _window_pct found a numeric pct in it
        clock = window.get("clock") if isinstance(window, dict) else None
        seg = f"{label} {pct:.0f}%"
        if clock:
            seg += f" (resets {clock})"
        parts.append(seg)
    if not parts:
        return None
    return f"usage {email}: " + " · ".join(parts)


def _usage_log_key(usage: dict | str | None) -> tuple[float | None, float | None]:
    """De-dupe key for usage logging: the (5h, 7d) percentages only.

    Reset clocks change every refresh; keying on the percentages means an idle
    account isn't re-logged every cycle.
    """
    return (_window_pct(usage, "five_hour"), _window_pct(usage, "seven_day"))


_SWITCH_LOG_RE = re.compile(r"Switched from account (\d+) to (\d+)")


def should_surface_engine_error(event, surfaced: dict, now: float) -> bool:
    """Whether a hosted engine's error event should reach the log and the user.

    ``surfaced`` maps each message to when it was last surfaced (monotonic
    seconds) and is updated when this returns True. A message not seen within
    ``ENGINE_ERROR_REPEAT_S`` is surfaced; otherwise it stays quiet — per
    message, so two errors alternating tick by tick can't defeat the limit.
    """
    message = getattr(event, "message", None)
    if not message:
        return False
    # Only the first line, because the lines after it can describe running
    # sessions, whose status and age change from one tick to the next. Digits
    # stripped so a message carrying a changing id, count or time is still one
    # error, and stale entries pruned so the table stays bounded.
    key = re.sub(r"\d+", "#", message.split("\n", 1)[0])
    for k in [k for k, t in surfaced.items() if now - t >= ENGINE_ERROR_REPEAT_S]:
        del surfaced[k]
    if key in surfaced:
        return False
    surfaced[key] = now
    return True


def parse_switch_history(log_text: str, limit: int = SWITCH_HISTORY_LIMIT) -> list[str]:
    """Recent account switches from the log, most-recent first.

    Reads the ``Switched from account X to Y`` lines the switcher logs and pairs
    each with its timestamp (trimmed to the minute). Returns at most ``limit``
    entries like ``"3 → 1   2026-06-27 02:06"``. Any unparseable line is skipped.
    """
    out: list[str] = []
    for line in log_text.splitlines():
        m = _SWITCH_LOG_RE.search(line)
        if not m:
            continue
        stamp = line.split(" - ", 1)[0].strip()[:16]  # "YYYY-MM-DD HH:MM"
        out.append(f"{m.group(1)} → {m.group(2)}   {stamp}")
    return out[-limit:][::-1]


LOGIN_COMMAND_NAME = "login.command"


def write_login_command(backup_dir: Path, program: list[str]) -> Path:
    """Write the script that runs ``cswap login`` in a terminal window.

    Claude Code's sign-in is a terminal prompt and the menu bar has no
    terminal. macOS opens a ``.command`` file in the user's terminal app, so
    the menu item hands the sign-in over through one. The file holds the
    command line and nothing else.
    """
    path = backup_dir / LOGIN_COMMAND_NAME
    atomic_write_text(path, f"#!/bin/sh\nexec {shlex.join([*program, 'login'])}\n")
    path.chmod(0o700)
    return path


def _account_display_usage(entry, account_num: str | int | None = None) -> dict | str | None:
    """Menu-display usage for a ``UsageEntry``.

    A human-readable note for a sentinel state (token expired / API key /
    keychain unavailable), otherwise the last-good measurement dict, otherwise
    ``None``.
    """
    if entry.sentinel:
        return sentinel_note(entry.sentinel, account_num)
    return entry.last_good


EMPTY_SNAPSHOT: dict = {
    "accounts": [],
    "active_number": None,
    "active_email": None,
    "active_usage": None,
    "active_alias": None,
}


def _adapt_snapshot(snap) -> dict:
    """Adapt an ``AccountsSnapshot`` to the menu bar's render dict.

    Shape: ``{"accounts": [(num, email, is_active, display_usage, last_good, alias, disabled, fetched_at, login_expires_at, quarantined), ...],
    "active_number": str | None, "active_email": str | None,
    "active_usage": dict | str | None,
    "active_alias": str | None}``. The snapshot itself is produced by
    ``SnapshotSource`` (the paced read path), so this is a pure transform — no
    fetching, no I/O. Per-account ``fetched_at`` is the underlying
    measurement's fetch time, used only for the pace marker (issue #125).
    ``login_expires_at``/``quarantined`` are the same fields the TUI's re-login
    note reads (``AccountSnapshot.login_expires_at``, sentinel ==
    ``USAGE_RELOGIN_REQUIRED``) — no extra credential read.
    """
    accounts = []
    active_number = None
    active_email = None
    active_usage = None
    active_alias = None
    for acc in snap.accounts:
        display = _account_display_usage(acc.usage, acc.number)
        accounts.append(
            (
                acc.number, acc.email, acc.is_active, display, acc.usage.last_good,
                acc.alias, acc.disabled, acc.usage.fetched_at,
                acc.login_expires_at, acc.usage.sentinel == USAGE_RELOGIN_REQUIRED,
            )
        )
        if acc.is_active:
            active_number = str(acc.number)
            active_email, active_usage, active_alias = acc.email, display, acc.alias
    return {
        "accounts": accounts,
        "active_number": active_number,
        "active_email": active_email,
        "active_usage": active_usage,
        "active_alias": active_alias,
    }


def _take_worker_snapshot(
    snapshot_source, *, full: bool, has_engine: bool
) -> tuple[dict, bool]:
    """Take and adapt one display snapshot; returns ``(snap, store_only)``.

    Routine ticks read store-only while the hosted auto-switch engine is
    running; an explicit Refresh now (``full=True``) still runs a store-governed
    on-demand pass.
    """
    store_only = has_engine and not full
    raw = snapshot_source.take(full=full, store_only=store_only)
    return _adapt_snapshot(raw), store_only


# macOS 26 stopped drawing status items for processes launched through an
# exec trampoline, and a CPython *framework* build is exactly that: its
# ``bin/python3.x`` is a stub that posix_spawns into ``Python.app``
# (Mac/Tools/pythonw.c). Homebrew and python.org ship framework builds;
# uv-managed and most other interpreters do not.
#
# Measured on macOS 26.6.2 with rumps 0.4.0, same bare rumps app throughout:
#
#   Homebrew 3.14.6   sys._framework 'Python'   no status item
#   Homebrew 3.10.21  sys._framework 'Python'   no status item
#   uv 3.14.7         sys._framework ''         status item drawn
#   uv 3.13.15        sys._framework ''         status item drawn
#
# The interpreter version is not the variable; the build is.


MIN_AFFECTED_MACOS = 26


def _macos_major(mac_ver: str | None = None) -> int | None:
    """Major version of the running macOS, or None if it cannot be read."""
    raw = platform.mac_ver()[0] if mac_ver is None else mac_ver
    head = raw.split(".")[0]
    return int(head) if head.isdigit() else None


def framework_build_warning(
    framework=None, install_method=None, mac_ver: str | None = None
) -> str | None:
    """Text to show when this interpreter cannot draw a status item.

    Returns None wherever the menu bar is known to work. Both halves of the
    condition matter: the evidence is a framework build *on macOS 26*, and
    framework builds draw fine on earlier releases — gating on the build alone
    would nag every Homebrew user on macOS 14 or 15, on every launch and in
    the service log on every restart.

    Nothing here can fix the incompatibility. The point is that it fails
    silently, with a healthy process and empty logs, so it is worth one line.
    """
    fw = getattr(sys, "_framework", "") if framework is None else framework
    if not fw:
        return None

    major = _macos_major(mac_ver)
    if major is None or major < MIN_AFFECTED_MACOS:
        return None

    if install_method is None:
        from claude_swap.update_check import _detect_install_method

        install_method = _detect_install_method()

    if install_method == "uv":
        remedy = (
            "  uv tool install --managed-python --force 'claude-swap[menubar]'"
        )
    elif install_method == "pipx":
        remedy = (
            "  Reinstall against a non-framework interpreter, e.g. one from "
            "`uv python install 3.13`:\n"
            "  pipx install --force --python <that python> 'claude-swap[menubar]'"
        )
    else:
        remedy = (
            "  Reinstall against a non-framework interpreter "
            "(uv-managed ones are; Homebrew and python.org are not)."
        )

    return (
        "This is a framework build of Python, which on macOS 26 has been "
        "observed not to draw the menu bar icon: the process runs and logs "
        "nothing, but no status item appears.\n" + remedy
    )


def format_artifact_status(
    busy: bool,
    progress,
    cached_count: int,
    auto_enabled: bool,
) -> str:
    """Single-line status text for the Artifacts submenu's header row."""
    if busy:
        if progress is None:
            return "Syncing artifacts…"
        phase = getattr(progress, "phase", "") or "sync"
        cur = int(getattr(progress, "current", 0) or 0)
        total = int(getattr(progress, "total", 0) or 0)
        label = (getattr(progress, "label", "") or "").strip()
        if len(label) > 22:
            label = label[:21] + "…"
        counter = f"{cur}/{total}" if total > 0 else "…"
        suffix = f" · {label}" if label else ""
        return f"Syncing [{phase} {counter}]{suffix}"
    auto_text = "Auto: On" if auto_enabled else "Auto: Off"
    return f"Synced: {cached_count} · {auto_text}"


def format_artifact_notification(report) -> tuple[str, str]:
    """Build ``(subtitle, message)`` for a macOS notification after sync/share."""
    if report.expired_accounts:
        who = ", ".join(report.expired_accounts)
        return (
            "Artifact sync — session expired",
            f"Re-add claude.ai sessionKey for {who} (`cswap artifact add-session`).",
        )
    if report.errors and not (report.accepted or report.upgraded):
        return ("Artifact sync failed", report.errors[0][:140])
    parts: list[str] = []
    if report.accepted:
        parts.append(f"{report.accepted} accepted")
    if report.upgraded:
        parts.append(f"{report.upgraded} upgraded")
    if report.already_synced:
        parts.append(f"{report.already_synced} already synced")
    body = ", ".join(parts) if parts else f"checked {report.artifacts_checked} artifact(s)"
    if report.errors:
        body += f" ({len(report.errors)} error(s))"
    return ("Artifacts synced", body)


def extract_clipboard_artifact_url(text: str) -> str:
    """Return ``text`` stripped if it looks like a claude.ai artifact URL, else ''."""
    s = (text or "").strip()
    if not s or "claude.ai" not in s:
        return ""
    from claude_swap.artifact_sync import parse_artifact_ref

    try:
        parse_artifact_ref(s)
        return s
    except ValueError:
        return ""


def _read_clipboard_text() -> str:
    """Best-effort macOS clipboard read via NSPasteboard (empty string on failure)."""
    try:
        import AppKit

        pb = AppKit.NSPasteboard.generalPasteboard()
        val = pb.stringForType_(AppKit.NSPasteboardTypeString)
        return str(val) if val else ""
    except Exception:  # noqa: BLE001
        return ""


def run(switcher) -> int:
    """Entry point for ``cswap --menubar``. Blocks until the user quits."""
    try:
        import rumps  # lazy: optional dependency, imported only when launching
        import AppKit  # ships with rumps (pyobjc-framework-Cocoa), never fails alone
    except ImportError as e:
        # This module is import-safe without rumps by design, so the CLI's
        # guard around ``from claude_swap.menubar import run`` can never see a
        # missing extra — the failure lands here at call time. Raise the
        # error type the CLI already renders cleanly instead of a traceback.
        raise ClaudeSwitchError(
            "Menu bar mode requires 'rumps'. "
            "Install with: pip install 'claude-swap[menubar]'"
        ) from e

    from claude_swap import app_bundle

    # Hop into the wrapper .app before anything AppKit-side is set up, so the
    # status item's owner has a bundle identifier that menu bar managers can
    # key on. Returns only when staying in this interpreter (already bundled,
    # opted out, framework build, or the bundle could not be built).
    app_bundle.maybe_reexec(switcher.backup_dir)
    switcher._artifacts.background = True
    if not app_bundle.in_bundle():
        ensure_notification_identity()
    try:
        # Pid and build of this worker, so a later `cswap menubar` or
        # `cswap upgrade` can tell an instance of an old build from the
        # installed one. Never worth failing the start over.
        launch_agent.write_worker_stamp(switcher.backup_dir)
    except OSError:
        switcher._logger.debug("could not write the menu bar worker stamp", exc_info=True)
    _warn = framework_build_warning()
    if _warn:
        # stderr, not stdout: launchd sends stdout to the .log file where it
        # would sit in a block buffer for the life of the process, and the
        # install output points the user at the .err file anyway. stderr stays
        # line-buffered even when redirected, so it lands immediately.
        warning(_warn, file=sys.stderr)

    # rumps never sets an activation policy, so under a framework Python the
    # process launches as a regular app and parks a "Python" icon in the Dock
    # for as long as the menu bar runs. Accessory keeps the status item and
    # dialog windows but stays out of the Dock and the Cmd-Tab switcher.
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory
    )

    from claude_swap.autoswitch import AutoSwitchEngine
    from claude_swap.settings import load_settings, set_setting
    from claude_swap.snapshot_source import SnapshotSource

    settings_path = switcher.backup_dir / "menubar_settings.json"
    log_path = switcher.backup_dir / "claude-swap.log"

    class MenuBarApp(rumps.App):
        def __init__(self):
            super().__init__(ICON, quit_button=None)
            self.switcher = switcher
            self.settings = MenuBarSettings.load(settings_path)
            # The supported paced read path: per refresh it fetches only the
            # active account plus (at most once per freshness window) one stale
            # alternate, so an open menu costs O(1) requests per window instead
            # of a full pass per tick — which kept every token at its per-account
            # rate-limit edge. Reused across refreshes to hold its pacing state.
            self._snapshot_source = SnapshotSource(switcher)
            self.snapshot = dict(EMPTY_SNAPSHOT)
            self._dirty = False
            self._snapshot_at = 0.0
            self._refreshing = False
            self._config_path = switcher._get_claude_config_path()
            self._config_mtime = 0.0
            self._config_email: str | None = None  # the account the config last named
            self._last_usage_log: dict = {}  # account num -> last-logged (5h, 7d) key
            # Auto-switch engine (the same one `cswap auto` runs), hosted in a
            # background thread while enabled.
            self._engine = None
            # Why the engine is not running although auto-switch is enabled:
            # a failed start or a thread that died. Shown in the health row.
            self._engine_failure: str | None = None
            self._engine_events: list = []
            self._event_lock = threading.Lock()
            self._engine_errors_surfaced: dict[str, float] = {}
            self._health_item = None
            self._health_attention = False
            self._artifact_lock = threading.Lock()
            self._artifact_busy = False
            self._artifact_progress = None
            self._artifact_notice = None
            self._artifact_status_item = None
            self.rebuild_menu()
            # Background display refresh on the user's interval, plus a fast
            # UI-sync tick that applies snapshots + engine events on the main thread.
            self.refresh_timer = rumps.Timer(self.on_refresh_tick, self.settings.refresh_interval)
            self.refresh_timer.start()
            self.sync_timer = rumps.Timer(self.on_sync_tick, 1)
            self.sync_timer.start()
            self.refresh_async()  # first display fetch
            if self.settings.auto_switch_enabled:
                self._start_engine()

        # ---- display refresh plumbing ----------------------------------------
        def refresh_async(self, full=False):
            if self._refreshing:
                return  # in-flight guard: one worker at a time (SnapshotSource
                        # pacing state is only touched by this single worker)
            self._refreshing = True
            threading.Thread(target=self._worker, args=(full,), daemon=True).start()

        def _worker(self, full):
            # Lock-free handoff: worker only rebinds plain attributes (atomic in
            # CPython); the main-thread sync tick reads them. While the engine
            # runs it already paces all fetching, so routine display ticks read
            # store-only; an explicit Refresh now (full=True) still runs a
            # store-governed pass.
            try:
                try:
                    snap, store_only = _take_worker_snapshot(
                        self._snapshot_source,
                        full=full,
                        has_engine=self._engine is not None,
                    )
                except Exception:
                    # Keep the last good snapshot rather than blanking the menu.
                    self.switcher._logger.debug("menubar snapshot failed", exc_info=True)
                    return
                self._log_usage(snap)
                self.snapshot = snap
                self._snapshot_at = time.time()
                self._dirty = True  # picked up by on_sync_tick on the main thread
                if store_only:
                    self._snapshot_source.refresh_plans()
                self.switcher._artifacts.maybe_sync_artifacts(snap.get("active_number"))
            finally:
                self._refreshing = False

        def _log_usage(self, snap):
            """Log each account's session/weekly limits when they change.

            Runs on every refresh (background thread; the logger is thread-safe)
            but de-dupes per account on the (5h, 7d) percentages so an idle
            machine doesn't churn the rotating log with identical lines.
            """
            for (
                num, email, _is_active, _display, last_good, _alias, _disabled, _fetched_at,
                _login_expires_at, _quarantined,
            ) in snap["accounts"]:
                key = _usage_log_key(last_good)
                if key == (None, None) or self._last_usage_log.get(num) == key:
                    continue
                line = format_usage_log(email, last_good)
                if line:
                    self.switcher._logger.info(line)
                    self._last_usage_log[num] = key

        def on_refresh_tick(self, _timer):
            self.refresh_async()

        def on_sync_tick(self, _timer):
            if self._dirty:
                self._dirty = False
                self.rebuild_menu()
            self._detect_active_change()
            self._drain_engine_events()
            self._drain_artifact_events()
            self._refresh_health_row()

        def _health(self):
            return health_label(
                auto_enabled=self.settings.auto_switch_enabled,
                engine_running=self._engine is not None,
                usage_age=active_usage_age(self.snapshot),
                refresh_interval=self.settings.refresh_interval,
            )

        def _refresh_health_row(self):
            """Keep the first row current between rebuilds.

            Rebuilds follow successful refreshes; a refresh that keeps failing
            never triggers one, so the row would say "read 2m ago" for hours,
            which is the very state it exists to show. Text changes go in
            place; a change of state (attention on or off) rebuilds, since the
            row's action and the title change with it.
            """
            if self._health_item is None:
                return
            label, attention = self._health()
            if attention != self._health_attention:
                self.rebuild_menu()
            elif label != self._health_item.title:
                self._health_item.title = label

        def _detect_active_change(self):
            # Reflect account switches from any source (menu, CLI, auto engine)
            # within ~1s. A switch rewrites the account ~/.claude.json names,
            # and reading that is cheap -- no Keychain or usage API -- so we can
            # do it on every tick. We gate the read on the file's mtime (a cheap
            # stat) so a large config isn't parsed each second, and only kick a
            # refresh when the named email actually changed (Claude Code rewrites
            # this file often for unrelated reasons). The refresh then reads
            # which account is active from the login. The name is compared
            # with the last name seen, not with the active account: the two
            # can differ for as long as another host's relabel stands, and
            # every rewrite of the file would start a refresh.
            if self._refreshing:
                return  # a worker is already in-flight; it refreshes the marker
            try:
                mtime = self._config_path.stat().st_mtime
            except OSError:
                return
            if mtime == self._config_mtime:
                return
            self._config_mtime = mtime
            current = self.switcher._get_current_account()
            email = current[0] if current else None
            if email and email != self._config_email:
                self._config_email = email
                self.refresh_async()

        # ---- auto-switch engine ----------------------------------------------
        def _start_engine(self):
            """Run the core AutoSwitchEngine (live) in a background thread."""
            if self._engine is not None:
                return
            try:
                engine = AutoSwitchEngine(
                    self.switcher,
                    load_settings(self.switcher.backup_dir),
                    self._on_engine_event,
                    dry_run=False,
                )
            except Exception as e:  # never let a bad start crash the menu bar
                self.switcher._logger.warning("auto-switch engine failed to start: %s", e)
                rumps.notification("claude-swap", "Auto-switch failed to start", str(e))
                self._engine_failure = str(e)
                self._dirty = True  # the health row picks it up on the next tick
                return
            self._engine = engine
            self._engine_failure = None
            threading.Thread(target=self._run_engine, args=(engine,), daemon=True).start()

        def _run_engine(self, engine):
            # Engine thread. Whatever ends the loop, tell the main thread which
            # engine ended; it decides whether that is still the hosted one.
            error = None
            try:
                engine.run_loop()
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                self.switcher._logger.debug("auto-switch engine crashed", exc_info=True)
            finally:
                self._on_engine_event(EngineStoppedEvent(engine, error))

        def _stop_engine(self):
            if self._engine is not None:
                self._engine.stop()
                self._engine = None
            self._engine_failure = None

        def _restart_engine(self):
            """Apply changed core settings by restarting the running engine."""
            if self._engine is not None:
                self._stop_engine()
                self._start_engine()

        def _on_engine_event(self, event):
            # Runs on the engine thread; must not raise. Queue for the main
            # thread, which surfaces notifications and reacts on the sync tick.
            with self._event_lock:
                self._engine_events.append(event)

        def _drain_engine_events(self):
            with self._event_lock:
                events, self._engine_events = self._engine_events, []
            for ev in events:
                if ev.kind == "switch" and not getattr(ev, "dry_run", False):
                    rumps.notification("claude-swap", "Auto-switched account", ev.human())
                    self.refresh_async()  # reflect the switch promptly
                elif ev.kind == "account-quarantined":
                    rumps.notification("claude-swap", "Account quarantined", ev.human())
                elif ev.kind == "all-exhausted":
                    rumps.notification("claude-swap", "All accounts exhausted", ev.human())
                elif ev.kind == "config-warning":
                    # e.g. an autoswitch.model name no account reports — the
                    # engine emits it once per run; dropping it would leave a
                    # menu-bar user with a silently inert filter.
                    rumps.notification("claude-swap", "Configuration warning", ev.human())
                elif ev.kind == "error":
                    # A failed tick. The engine retries by itself, so dropping
                    # this hid a switch that could never succeed; say it once
                    # per distinct message, then stay quiet for a while.
                    if should_surface_engine_error(
                        ev, self._engine_errors_surfaced, time.monotonic()
                    ):
                        # The first line: the lines after it can describe
                        # running sessions, titles included, which the log
                        # file keeps.
                        headline = ev.message.split("\n", 1)[0]
                        self.switcher._logger.warning(
                            "auto-switch %s", replace(ev, message=headline).human()
                        )
                        rumps.notification("claude-swap", "Auto-switch error", ev.human())
                elif ev.kind == "engine-stopped":
                    # The thread behind the hosted engine ended without us
                    # stopping it. Before this the reference stayed set: the
                    # display kept reading store-only for an engine that no
                    # longer fetched, and the menu kept looking enabled.
                    if engine_exit_applies(self._engine, ev.engine):
                        self._engine = None
                        self._engine_failure = ev.human()
                        self.switcher._logger.warning(
                            "auto-switch stopped (%s); the menu bar keeps showing "
                            "usage but will not switch until it is restarted",
                            self._engine_failure,
                        )
                        rumps.notification(
                            "claude-swap",
                            "Auto-switch stopped",
                            f"{self._engine_failure}. Open the menu to restart it.",
                        )
                        self.rebuild_menu()
                        self.refresh_async()  # display fetching resumes on its own

        def _threshold(self) -> int:
            """Current auto-switch threshold from core settings (for the menu)."""
            try:
                return int(load_settings(self.switcher.backup_dir).threshold)
            except Exception:
                return 0

        # ---- menu construction -----------------------------------------------
        def rebuild_menu(self):
            health, attention = self._health()
            self._health_attention = attention
            self.title = format_title(
                self.snapshot["active_email"],
                self.snapshot["active_usage"],
                self.settings,
                alias=self.snapshot.get("active_alias"),
                attention=attention,
            )
            # Stop a rumps memory leak: rumps registers each menu item's callback
            # in the process-global NSApp._ns_to_py_and_callback, but Menu.clear()
            # never removes them, so rebuilding the whole menu on every refresh
            # leaks every item forever (~1GB after days on a busy machine). Purge
            # this menu's entries before we tear it down. We walk the *native*
            # NSMenu tree (itemArray, recursing into submenus) rather than the
            # rumps Python dict: that dict is keyed by title and silently drops
            # same-title items, which would leave leaked entries behind.
            # Guard the private rumps attribute: if a future rumps release renames
            # it, degrade to "leaks again" rather than crashing on every rebuild.
            _reg = getattr(rumps.rumps.NSApp, "_ns_to_py_and_callback", None)
            if _reg is not None:
                def _purge(nsmenu):
                    for _it in nsmenu.itemArray():
                        _reg.pop(_it, None)
                        _sub = _it.submenu()
                        if _sub is not None:
                            _purge(_sub)
                _purge(self.menu._menu)
            self.menu.clear()
            account_items = []
            for (
                num, email, is_active, display, _last_good, alias, disabled, fetched_at,
                login_expires_at, quarantined,
            ) in self.snapshot["accounts"]:
                item = rumps.MenuItem(
                    format_account_label(
                        num, email, display, alias=alias, disabled=disabled, fetched_at=fetched_at,
                        login_expires_at=login_expires_at, quarantined=quarantined,
                    ),
                    callback=self._make_switch_to(num),
                )
                item.state = 1 if is_active else 0
                if isinstance(display, str) and display != menu_note(display):
                    # The row shows the state; the remedy is a hover away.
                    _set_tooltip(item, display)
                account_items.append(item)
            if not account_items:
                account_items.append(rumps.MenuItem("No managed accounts", callback=None))

            health_item = rumps.MenuItem(
                health, callback=self.on_restart_engine if attention else None
            )
            if attention and self._engine_failure:
                _set_tooltip(health_item, self._engine_failure)
            self._health_item = health_item

            self.menu = [
                health_item,
                None,
                *account_items,
                None,
                rumps.MenuItem("Rotate to next", callback=self._switch(None)),
                rumps.MenuItem("Switch to best", callback=self._switch("best")),
                rumps.MenuItem("Next available", callback=self._switch("next-available")),
                None,
                self._add_menu(rumps),
                self._disable_menu(rumps),
                self._remove_menu(rumps),
                rumps.MenuItem("Refresh current credentials", callback=self.on_refresh_creds),
                self._artifacts_menu(rumps),
                self._history_menu(rumps),
                None,
                self._settings_menu(rumps),
                rumps.MenuItem("Refresh now", callback=self.on_refresh_now),
                rumps.MenuItem("Quit", callback=self.on_quit),
            ]

        def _add_menu(self, rumps):
            menu = rumps.MenuItem("Add account")
            menu.add(rumps.MenuItem(
                "Sign in to another account…", callback=self.on_add_signin
            ))
            menu.add(rumps.MenuItem("From current login", callback=self.on_add_login))
            if hasattr(self.switcher, "add_account_from_token"):
                menu.add(rumps.MenuItem("From setup-token…", callback=self.on_add_token))
            return menu

        def _remove_menu(self, rumps):
            menu = rumps.MenuItem("Remove account")
            accounts = self.snapshot["accounts"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for (
                num, email, _is_active, _display, _last_good, alias, _disabled, _fetched_at,
                _login_expires_at, _quarantined,
            ) in accounts:
                label = f"{num}  {alias}  ({email})" if alias else f"{num}  {email}"
                menu.add(rumps.MenuItem(label, callback=self._make_remove(num)))
            return menu

        def _disable_menu(self, rumps):
            menu = rumps.MenuItem("Disable / enable account")
            accounts = self.snapshot["accounts"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for (
                num, email, _is_active, _display, _last_good, alias, disabled, _fetched_at,
                _login_expires_at, _quarantined,
            ) in accounts:
                name = f"{alias}  ({email})" if alias else email
                item = rumps.MenuItem(
                    f"{num}  {name}", callback=self._make_toggle_disabled(num, disabled)
                )
                # A check-mark reads as "held out of rotation" — same glyph the
                # active row uses, but here it means disabled, not selected.
                item.state = 1 if disabled else 0
                menu.add(item)
            return menu

        def _artifacts_menu(self, rumps):
            from claude_swap import artifact_sync as art
            from claude_swap.settings import load_artifact_settings

            root = self.switcher.backup_dir
            art_settings = load_artifact_settings(root)
            cached = art.ArtifactSyncState(root).summary()["count"]
            with self._artifact_lock:
                busy = self._artifact_busy
                prog = self._artifact_progress

            menu = rumps.MenuItem("Artifacts")
            status_text = format_artifact_status(busy, prog, cached, art_settings.enabled)
            status_item = rumps.MenuItem(status_text, callback=None)
            self._artifact_status_item = status_item
            menu.add(status_item)

            expiring: list[str] = []
            for acc in art.load_artifact_accounts(root):
                if not acc.has_session():
                    expiring.append(f"{acc.email or acc.slot} (missing)")
                    continue
                days = acc.days_until_expiry()
                if days is not None and days <= 5:
                    expiring.append(
                        f"{acc.email} ({'expired' if days <= 0 else f'{days:.0f}d'})"
                    )
            if expiring:
                menu.add(rumps.MenuItem(f"⚠ Sessions: {', '.join(expiring)}", callback=None))

            menu.add(None)
            menu.add(
                rumps.MenuItem(
                    "Sync recent artifacts (10)",
                    callback=None if busy else self._make_sync_artifacts(10),
                )
            )
            menu.add(
                rumps.MenuItem(
                    "Sync all recent artifacts (48)",
                    callback=None if busy else self._make_sync_artifacts(48),
                )
            )
            menu.add(
                rumps.MenuItem(
                    "Share artifact URL…",
                    callback=None if busy else self.on_share_artifact,
                )
            )
            menu.add(None)
            auto_item = rumps.MenuItem("Auto-sync artifacts", callback=self.on_toggle_artifact_sync)
            auto_item.state = 1 if art_settings.enabled else 0
            menu.add(auto_item)
            return menu

        def _drain_artifact_events(self):
            with self._artifact_lock:
                busy = self._artifact_busy
                prog = self._artifact_progress
                notice, self._artifact_notice = self._artifact_notice, None

            if busy and self._artifact_status_item is not None:
                from claude_swap import artifact_sync as art
                from claude_swap.settings import load_artifact_settings

                root = self.switcher.backup_dir
                text = format_artifact_status(
                    True,
                    prog,
                    art.ArtifactSyncState(root).summary()["count"],
                    load_artifact_settings(root).enabled,
                )
                if self._artifact_status_item.title != text:
                    self._artifact_status_item.title = text

            if notice is not None:
                subtitle, message = notice
                rumps.notification("claude-swap", subtitle, message)
                self.rebuild_menu()

        def _start_artifact_job(self, job_fn):
            with self._artifact_lock:
                if self._artifact_busy:
                    return
                self._artifact_busy = True
                self._artifact_progress = None

            self.rebuild_menu()

            def _on_progress(ev):
                with self._artifact_lock:
                    self._artifact_progress = ev

            def _worker():
                try:
                    rep = job_fn(_on_progress)
                    notice = format_artifact_notification(rep)
                except Exception as exc:  # noqa: BLE001
                    self.switcher._logger.warning("menubar artifact job failed: %s", exc)
                    notice = ("Artifact sync failed", str(exc)[:140])
                finally:
                    with self._artifact_lock:
                        self._artifact_busy = False
                        self._artifact_progress = None
                with self._artifact_lock:
                    self._artifact_notice = notice

            threading.Thread(target=_worker, name="artifact-sync", daemon=True).start()

        def _make_sync_artifacts(self, limit: int):
            def cb(_sender):
                from claude_swap import artifact_sync as art

                root = self.switcher.backup_dir
                self._start_artifact_job(
                    lambda on_prog: art.sync_artifacts(
                        root, limit=limit, on_progress=on_prog
                    )
                )
            return cb

        def on_share_artifact(self, _sender):
            import AppKit
            from claude_swap import artifact_sync as art

            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            default_url = extract_clipboard_artifact_url(_read_clipboard_text())
            win = rumps.Window(
                title="Share Claude Artifact",
                message="Artifact URL, UUID, or Base58 slug (shared as editor to all other accounts):",
                default_text=default_url,
                ok="Share",
                cancel="Cancel",
                dimensions=(420, 24),
            )
            resp = win.run()
            ref = (resp.text or "").strip() if resp.clicked == 1 else ""
            if not ref:
                return
            try:
                art.parse_artifact_ref(ref)
            except ValueError as exc:
                rumps.alert(title="claude-swap", message=str(exc))
                return

            root = self.switcher.backup_dir
            active = self.snapshot.get("active_number")
            self._start_artifact_job(
                lambda on_prog: art.share_artifact(
                    root,
                    ref,
                    active_slot=str(active) if active is not None else None,
                    on_progress=on_prog,
                )
            )

        def on_toggle_artifact_sync(self, _sender):
            from claude_swap.settings import load_artifact_settings, set_artifact_sync_enabled

            root = self.switcher.backup_dir
            current = load_artifact_settings(root)
            set_artifact_sync_enabled(root, not current.enabled)
            self.switcher._artifacts.reload_settings()
            self.rebuild_menu()

        def _history_menu(self, rumps):
            menu = rumps.MenuItem("Switch history")
            try:
                text = log_path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            entries = parse_switch_history(text)
            if entries:
                for line in entries:
                    menu.add(rumps.MenuItem(line, callback=None))
            else:
                menu.add(rumps.MenuItem("No switches logged yet", callback=None))
            menu.add(None)
            menu.add(rumps.MenuItem("Open full log…", callback=self.on_open_log))
            return menu

        def _settings_menu(self, rumps):
            menu = rumps.MenuItem("Settings")
            name_item = rumps.MenuItem("Show account name in menu bar", callback=self.on_toggle_name)
            name_item.state = 1 if self.settings.show_account_name else 0
            menu.add(name_item)

            title_pct = rumps.MenuItem("Title percentage")
            tp_labels = {"off": "None", "5h": "Session (5h)",
                         "7d": "Weekly (7d)", "both": "Both (5h · 7d)"}
            for mode in TITLE_PCT_CHOICES:
                ch = rumps.MenuItem(tp_labels[mode], callback=self._make_title_pct(mode))
                ch.state = 1 if self.settings.title_pct == mode else 0
                title_pct.add(ch)
            menu.add(title_pct)

            scoped_item = rumps.MenuItem(
                "Show model limits in title", callback=self.on_toggle_scoped
            )
            scoped_item.state = 1 if self.settings.title_scoped else 0
            menu.add(scoped_item)

            interval = rumps.MenuItem("Refresh interval")
            labels = {30: "30 seconds", 60: "60 seconds", 300: "5 minutes"}
            for secs in REFRESH_CHOICES:
                choice = rumps.MenuItem(labels[secs], callback=self._make_interval(secs))
                choice.state = 1 if self.settings.refresh_interval == secs else 0
                interval.add(choice)
            menu.add(interval)

            auto_item = rumps.MenuItem("Auto-switch accounts", callback=self.on_toggle_autoswitch)
            auto_item.state = 1 if self.settings.auto_switch_enabled else 0
            menu.add(auto_item)

            threshold_menu = rumps.MenuItem("Auto-switch threshold")
            current = self._threshold()
            for pct in AUTO_THRESHOLD_CHOICES:
                ch = rumps.MenuItem(f"{pct}%", callback=self._make_threshold(pct))
                ch.state = 1 if current == pct else 0
                threshold_menu.add(ch)
            menu.add(threshold_menu)

            menu.add(None)
            # Checked = the plist sits in ~/Library/LaunchAgents, where launchd
            # scans at login. The state is read from disk on every rebuild so a
            # change made from the CLI shows up here too.
            login_item = rumps.MenuItem("Start at login", callback=self.on_toggle_login)
            login_item.state = 1 if launch_agent.start_at_login_enabled() else 0
            menu.add(login_item)

            return menu

        # ---- callbacks --------------------------------------------------------
        def _save_and_rebuild(self):
            self.settings.save(settings_path)
            self.rebuild_menu()

        def _guard(self, fn):
            """Run a switcher action, surfacing ClaudeSwitchError via an alert."""
            try:
                fn()
                return True
            except ClaudeSwitchError as e:
                rumps.alert(title="claude-swap", message=str(e))
                return False

        def _notify_switched(self):
            rumps.notification(
                "claude-swap",
                "Account switched",
                "Switch takes effect within ~30s — restart Claude Code to apply immediately.",
            )

        def _make_switch_to(self, num):
            def cb(_sender):
                if self._guard(lambda: self.switcher.switch_to(str(num))):
                    self._notify_switched()
                    self.refresh_async()
            return cb

        def _switch(self, strategy):
            def cb(_sender):
                if self._guard(lambda: self.switcher.switch(strategy=strategy)):
                    self._notify_switched()
                    self.refresh_async()
            return cb

        def _make_remove(self, num):
            def cb(_sender):
                desktop_note = self.switcher.desktop_removal_note(str(num))
                if rumps.alert(
                    title="Remove account",
                    message=f"Remove account {num}?"
                    + (f"\n\n{desktop_note}" if desktop_note else ""),
                    ok="Remove",
                    cancel="Cancel",
                ) == 1:  # 1 == OK
                    if self._guard(lambda: self.switcher.remove_account(str(num), assume_yes=True)):
                        self.refresh_async()
            return cb

        def _make_toggle_disabled(self, num, disabled):
            # `disabled` is this row's current state; selecting it flips it.
            target = not disabled
            def cb(_sender):
                if self._guard(
                    lambda: self.switcher.set_account_disabled(str(num), target)
                ):
                    self.refresh_async()
            return cb

        def on_add_signin(self, _sender):
            import subprocess
            try:
                script = write_login_command(
                    self.switcher.backup_dir, launch_agent.resolve_program()
                )
                subprocess.run(["open", str(script)], check=True)
            except (OSError, subprocess.CalledProcessError) as e:
                rumps.alert(
                    title="claude-swap",
                    message=f"Couldn't open a terminal for the sign-in ({e}). "
                            "Run `cswap login` in a terminal instead.",
                )

        def on_add_login(self, _sender):
            if self._guard(self.switcher.add_account):
                self.refresh_async()

        def on_add_token(self, _sender):
            # A menu-bar (accessory) app isn't the active app, so a modal
            # rumps.Window can render black/blank until we bring the app
            # forward. Activate before showing the input dialogs.
            import AppKit
            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            email_win = rumps.Window(
                title="Add account from setup-token",
                message="Email for this token:",
                ok="Next", cancel="Cancel", dimensions=(320, 24),
            )
            email_resp = email_win.run()
            if email_resp.clicked != 1 or not email_resp.text.strip():
                return
            token_win = rumps.Window(
                title="Add account from setup-token",
                message="Setup token (sk-ant-oat01-…):",
                ok="Add", cancel="Cancel", dimensions=(320, 24),
            )
            token_resp = token_win.run()
            if token_resp.clicked != 1 or not token_resp.text.strip():
                return
            if self._guard(lambda: self.switcher.add_account_from_token(
                token=token_resp.text.strip(), email=email_resp.text.strip(), slot=None,
            )):
                self.refresh_async()

        def on_open_log(self, _sender):
            import subprocess
            # Reveal the log in Finder (-R); if it doesn't exist yet, open the dir.
            target = log_path if log_path.exists() else log_path.parent
            subprocess.run(["open", "-R", str(target)], check=False)

        def on_refresh_creds(self, _sender):
            if self.switcher._get_current_account() is None:
                rumps.alert(title="claude-swap",
                            message="No active Claude Code login detected. Log in first.")
                return
            try:
                self.switcher.add_account(slot=None)
            except CredentialReadError:
                # The Keychain did not answer (locked, or `security` timed out).
                # A launchd agent reads the Keychain like any other process of
                # the user's session, so relaunching from a Terminal is not a
                # fix; an earlier version of this alert claimed it was.
                rumps.alert(
                    title="claude-swap",
                    message="Couldn't read the active credential: the Keychain didn't "
                            "answer (locked, or the security call timed out). Unlock it "
                            "or try again in a moment; `cswap add` in a Terminal shows "
                            "the full error.",
                )
                return
            except ClaudeSwitchError as e:
                rumps.alert(title="claude-swap", message=str(e))
                return
            self.refresh_async()

        def on_refresh_now(self, _sender):
            self.refresh_async(full=True)  # explicit user refresh → full pass

        def on_quit(self, _sender):
            self._stop_engine()
            rumps.quit_application()

        def on_toggle_name(self, _sender):
            self.settings.show_account_name = not self.settings.show_account_name
            self._save_and_rebuild()

        def on_toggle_scoped(self, _sender):
            self.settings.title_scoped = not self.settings.title_scoped
            self._save_and_rebuild()

        def _make_title_pct(self, mode):
            def cb(_sender):
                self.settings.title_pct = mode
                self._save_and_rebuild()
            return cb

        def _make_interval(self, secs):
            def cb(_sender):
                self.settings.refresh_interval = secs
                # rumps 0.4.0's Timer.interval setter is a no-op while running
                # unless a full interval has elapsed; stop/start forces the new
                # cadence to take effect immediately.
                self.refresh_timer.stop()
                self.refresh_timer.interval = secs
                self.refresh_timer.start()
                self._save_and_rebuild()
            return cb

        def on_toggle_login(self, _sender):
            # Moves the plist between its two homes; launchd is not touched, so
            # the app whose menu was just clicked keeps running either way.
            enabled = not launch_agent.start_at_login_enabled()
            try:
                launch_agent.set_start_at_login(
                    enabled, backup_dir=self.switcher.backup_dir
                )
            except (ClaudeSwitchError, OSError) as e:
                rumps.alert(
                    title="claude-swap", message=f"Couldn't change Start at login: {e}"
                )
                return
            self.rebuild_menu()

        def on_toggle_autoswitch(self, _sender):
            self.settings.auto_switch_enabled = not self.settings.auto_switch_enabled
            self.settings.save(settings_path)
            if self.settings.auto_switch_enabled:
                self._start_engine()
            else:
                self._stop_engine()
            self.rebuild_menu()

        def on_restart_engine(self, _sender):
            # The health row's click while auto-switch is enabled but not running.
            self._engine_failure = None
            self._start_engine()
            self.rebuild_menu()

        def _make_threshold(self, pct):
            def cb(_sender):
                try:
                    set_setting(self.switcher.backup_dir, "autoswitch.threshold", str(pct))
                except Exception as e:
                    rumps.alert(title="claude-swap", message=f"Couldn't set threshold: {e}")
                    return
                self._restart_engine()  # apply immediately if running
                self.rebuild_menu()
            return cb

    MenuBarApp().run()
    return 0
