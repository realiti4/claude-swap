"""What ``cswap gui`` shows and does, with no toolkit in it.

The window (``gui/window.py``) draws these cards and calls these helpers.
Keeping them free of tkinter lets the tests run them on any machine, display
or not, and keeps account logic out of the window: a card is built from the
same ``AccountsSnapshot`` the TUI renders, in the CLI's own wording for every
state ("usage unavailable (setup-tokens cannot read the usage endpoint …)",
"re-login needed …"), with the switch lines ``usage_bars.switch_line``
assigns.

Sign-in and session mode are the actions that leave the process. Claude
Code's ``claude auth login`` and ``cswap run`` both take over a terminal
(see ``signin.py`` and ``session.py``), and a window has none, so
:func:`open_terminal` runs them in a new terminal window, as the macOS menu
bar does for its sign-in. A new account appears in the window when its next
snapshot is taken.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from claude_swap import oauth, subscription, usage_store
from claude_swap.exceptions import ValidationError
from claude_swap.fsutil import atomic_write_text
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED
from claude_swap.launch_agent import resolve_program
from claude_swap.mappings import MappingStore
from claude_swap.models import (
    AccountSnapshot,
    normalize_account_priority,
    normalize_account_threshold,
)
from claude_swap.printer import abbreviate_path, entrypoint_label, ide_short_name
from claude_swap.settings import (
    SettingSpec,
    effective_settings,
    format_setting_value,
    parse_setting_value,
    set_setting,
    unset_setting,
)
from claude_swap.switcher import ERROR_NOTES, last_seen_note, sentinel_note
from claude_swap.transfer import import_usage
from claude_swap.tui.data import format_duration
from claude_swap.usage_bars import switch_line
from claude_swap.usage_rows import UsageRow, build_usage_rows

#: Linux terminals, tried in order, each with the flag after which it takes
#: the command to run as separate arguments.
LINUX_TERMINALS = (
    ("gnome-terminal", "--"),
    ("konsole", "-e"),
    ("xfce4-terminal", "-x"),
    ("x-terminal-emulator", "-e"),
    ("xterm", "-e"),
)


@dataclass(frozen=True)
class Bar:
    """One usage window. ``pct`` is None for a window that has reset since
    the reading, whose stored figure describes the window that ended.
    ``line`` is the auto-switch line the window is judged against."""

    label: str
    pct: float | None
    detail: str
    line: float | None = None


@dataclass(frozen=True)
class Card:
    """One account as the window draws it."""

    number: str
    title: str  # the alias, else the email
    alias: str
    email: str
    badges: tuple[str, ...]  # org name or "personal", plan, "API key", "disabled"
    active: bool
    kind: str = "oauth"
    disabled: bool = False
    threshold: float | None = None  # the account's own switch-away line
    priority: int = 0
    bars: tuple[Bar, ...] = ()
    note: str | None = None
    login: str | None = None  # "login expires Nov 14 03:00  in 5d 12h"
    relogin: bool = False  # the stored login is dead or expired: offer a sign-in
    running: str | None = None  # Claude Code instances on the default login


def _bar(row: UsageRow, line: float | None) -> Bar:
    countdown, clock = row.reset or ("", "")
    if row.kind == "spend":
        detail = f"{row.amounts}  resets {clock}" if clock else row.amounts or ""
    elif row.kind == "passed":
        detail = f"reset {clock}"
    elif row.kind == "rejected":
        detail = f"rejected until {clock}  in {countdown}" if clock else "rejected"
    else:
        detail = (f"resets {clock}  in {countdown}" if clock else "") + row.marker
    return Bar(row.label, row.pct, detail.strip(), line)


def _login_note(expires_at: float | None, quarantined: bool) -> tuple[str | None, bool]:
    """The login-expiry note and whether the login has expired, while the
    login is due (``oauth.login_time_left``)."""
    left = oauth.login_time_left(expires_at, quarantined)
    if left is None:
        return None, False
    clock = oauth.login_expiry_clock(expires_at)
    if left <= 0:
        return f"login expired {clock}: sign in again", True
    return f"login expires {clock}  in {oauth.format_countdown(left)}", False


def card_for(
    acc: AccountSnapshot,
    threshold: float | None = None,
    weekly_threshold: float | None = None,
    running: str | None = None,
) -> Card:
    """The card for one account of a snapshot.

    ``threshold`` and ``weekly_threshold`` are ``autoswitch.threshold`` and
    ``autoswitch.weeklyThreshold``. The account's own threshold, when set,
    replaces the first, as it does in the engine. ``running`` is
    :func:`running_summary`; the instances it counts run on the default
    login, so only the active account's card carries it.
    """
    badges = [acc.display_tag]
    plan = subscription.plan_label((acc.subscription_plan or {}).get("plan"))
    if plan:
        badges.append(plan)
    if acc.kind == "api_key":
        badges.append("API key")
    if acc.disabled:
        badges.append("disabled")
    entry = acc.usage
    quarantined = entry.sentinel == USAGE_RELOGIN_REQUIRED
    own_line = acc.policy.threshold if acc.policy.threshold is not None else threshold
    bars: tuple[Bar, ...] = ()
    note = None
    if entry.sentinel is not None:
        note = sentinel_note(entry.sentinel, acc.number)
        seen = last_seen_note(entry)
        if seen is not None and entry.sentinel != USAGE_API_KEY:
            note += f"\n{seen}"
    elif entry.last_good is not None:
        bars = tuple(
            _bar(row, switch_line(row.label, own_line, weekly_threshold))
            for row in build_usage_rows(entry.last_good, entry.fetched_at)
        )
        if entry.age_s is not None and entry.age_s >= usage_store.SERVE_TTL_S:
            note = f"read {format_duration(entry.age_s)} ago"
            if entry.last_error:
                note = f"last {note} ({entry.last_error})"
    else:
        note = "usage unavailable"
        if entry.last_error:
            note += f" ({ERROR_NOTES.get(entry.last_error, entry.last_error)})"
    login, expired = _login_note(acc.login_expires_at, quarantined)
    return Card(
        number=acc.number,
        title=acc.alias or acc.email,
        alias=acc.alias,
        email=acc.email,
        badges=tuple(badges),
        active=acc.is_active,
        kind=acc.kind,
        disabled=acc.disabled,
        threshold=acc.policy.threshold,
        priority=acc.policy.priority,
        bars=bars,
        note=note,
        login=login,
        relogin=quarantined or expired,
        running=running if acc.is_active else None,
    )


def running_summary(sessions, ide_instances) -> str | None:
    """"Running: CLI in ~/proj (2), VS Code in ~/repo": the Claude Code
    instances ``process_detection.get_running_instances`` found, grouped by
    kind and folder as ``cswap list`` groups them."""
    counts: dict[tuple[str, str], int] = {}
    for session in sessions:
        key = (entrypoint_label(session.entrypoint), abbreviate_path(session.cwd))
        counts[key] = counts.get(key, 0) + 1
    for ide in ide_instances:
        for folder in ide.workspace_folders:
            key = (ide_short_name(ide.ide_name), abbreviate_path(folder))
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return None
    parts = [
        f"{label} in {where}" + (f" ({n})" if n > 1 else "")
        for (label, where), n in counts.items()
    ]
    return "Running: " + ", ".join(parts)


def parse_slot(text: str) -> int | None:
    """A slot number typed into a form; None when left empty."""
    text = text.strip()
    if not text:
        return None
    if not text.isdecimal() or int(text) < 1:
        raise ValidationError(f"A slot is a whole number from 1, not '{text}'.")
    return int(text)


def add_token(
    switcher, token: str, email: str = "", alias: str = "", slot: str = ""
) -> None:
    """Add a setup-token or API key, then give its slot ``alias``.

    An empty token is refused here: ``add_account_from_token`` reads ``""``
    as "prompt on the terminal", which a window does not have. A taken
    ``slot`` is overwritten: the window asks before it gets here.
    """
    token = token.strip()
    if not token or token == "-":
        raise ValidationError("Paste a setup token (sk-ant-oat…) or an API key.")
    number = switcher.add_account_from_token(
        token=token, email=email.strip() or None, slot=parse_slot(slot),
        assume_yes=True,
    )
    if number is not None and alias.strip():
        switcher.set_alias(number, alias.strip())


def rename_alias(switcher, number: str, alias: str) -> None:
    """Set an account's alias; an empty one removes it."""
    if alias.strip():
        switcher.set_alias(number, alias.strip())
    else:
        switcher.unset_alias(number)


def save_policy(switcher, number: str, threshold: str, priority: str) -> None:
    """Set an account's own switch-away threshold and priority tier; an empty
    field returns that one to the default. Both are checked before either is
    written, so a bad priority never leaves a new threshold half-saved."""
    threshold, priority = threshold.strip(), priority.strip()
    try:
        if threshold:
            normalize_account_threshold(threshold)
        if priority:
            normalize_account_priority(priority)
    except ValueError as e:
        raise ValidationError(str(e)) from None
    switcher.set_account_threshold(number, threshold or None)
    switcher.set_account_priority(number, priority or None)


@dataclass(frozen=True)
class SettingField:
    """One ``cswap config`` key as the settings dialog edits it. ``text`` is
    the value set in the file, empty while the key is at its default."""

    spec: SettingSpec
    text: str
    default: str


def setting_fields(backup_dir: Path) -> list[SettingField]:
    """Every ``cswap config`` key, in ``cswap config``'s order."""
    return [
        SettingField(
            spec,
            format_setting_value(value) if is_set else "",
            format_setting_value(spec.default),
        )
        for spec, value, is_set in effective_settings(backup_dir)
    ]


def save_settings(backup_dir: Path, edits: dict[str, str]) -> list[str]:
    """Write what the settings dialog changed; return the keys written.

    ``edits`` maps each dotted key to its field's text, empty for "back to
    the default". Every value is parsed (``settings.parse_setting_value``,
    the check ``cswap config set`` makes) before any is written, so one bad
    field saves nothing. A field left as it was writes nothing either.
    """
    rows = {
        spec.dotted: (spec, value, is_set)
        for spec, value, is_set in effective_settings(backup_dir)
    }
    changes: list[tuple[str, str | None]] = []
    for key, text in edits.items():
        spec, value, is_set = rows[key]
        text = text.strip()
        if not text:
            if is_set:
                changes.append((key, None))
        elif parse_setting_value(spec, text) != value or not is_set:
            changes.append((key, text))
    for key, text in changes:
        if text is None:
            unset_setting(backup_dir, key)
        else:
            set_setting(backup_dir, key, text)
    return [key for key, _text in changes]


def mapping_rows(switcher) -> list[tuple[str, str]]:
    """``(folder, "account 2 (me@example.com)")`` for every ``cswap map``."""
    rows = []
    for folder, entry in sorted(MappingStore(switcher.backup_dir).all().items()):
        slot, email = switcher.slot_for_directory(folder)
        who = (
            f"account {slot} ({email})" if slot
            else f"{entry.get('email', '?')} (account removed)"
        )
        rows.append((folder, f"{folder}  →  {who}"))
    return rows


def map_folder(switcher, folder: str, number: str) -> None:
    """``cswap map <number> <folder>``: ``cswap run`` there uses the account."""
    _num, email, org_uuid = switcher.resolve_account(number)
    MappingStore(switcher.backup_dir).set(folder, email, org_uuid)
    print(f"Mapped {folder} to account {number} ({email}).")


def unmap_folder(switcher, folder: str) -> None:
    """``cswap unmap <folder>``."""
    if MappingStore(switcher.backup_dir).remove(folder):
        print(f"Removed the mapping for {folder}.")


def unclaimed_rows(switcher) -> list[tuple[str, str]]:
    """``(id, line)`` per stashed credential, worded as ``cswap unclaimed``."""
    return [
        (
            entry_id,
            f"{entry_id}  slot {meta.get('configSlot') or '?'}  "
            f"{meta.get('reason') or 'orphaned (no manifest row)'}",
        )
        for entry_id, meta in sorted(switcher.list_unclaimed_credentials().items())
    ]


def drop_unclaimed(switcher, entry_id: str) -> None:
    """Delete one stashed credential, as ``cswap unclaimed --purge`` does."""
    switcher._store._remove_unclaimed_credential(entry_id)
    print(f"Dropped {entry_id}.")


def parse_hold(text: str) -> float | None:
    """``--hold`` for ``import-usage``: None when left empty, which is not 0
    (0 lifts a hold early)."""
    text = text.strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValidationError(f"The hold is a number of seconds, not '{text}'.") from None
    if value < 0:
        raise ValidationError("The hold cannot be negative.")
    return value


def import_usage_readings(switcher, path: str, hold: str = "") -> None:
    """``cswap import-usage <path> [--hold SECONDS]``."""
    import_usage(switcher, path, hold_s=parse_hold(hold))


def command_argv(args: Sequence[str]) -> list[str]:
    """``cswap <args>``, through the installed console script."""
    return [*resolve_program(), *args]


def command_line(args: Sequence[str]) -> str:
    """:func:`command_argv` as a line to paste into this platform's shell."""
    argv = command_argv(args)
    return subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)


def open_terminal(backup_dir: Path, args: Sequence[str], name: str) -> bool:
    """Run ``cswap <args>`` in a new terminal window that stays open after it.

    On Windows and macOS the command goes through a script beside the
    backups, ``gui-<name>.cmd`` or ``gui-<name>.command``. Each action names
    its own, because a shell reads a script while it runs it: rewriting one
    a terminal is still running (a long ``cswap run``) would change what that
    terminal does next. On Linux the first of ``LINUX_TERMINALS`` found runs
    it through ``sh -c``.

    Returns False when no terminal was found (a Linux desktop with none of
    ``LINUX_TERMINALS``); the caller then shows :func:`command_line` to run
    by hand. Raises ``OSError`` or ``CalledProcessError`` when the terminal
    could not be started.
    """
    argv = command_argv(args)
    if sys.platform == "win32":
        script = backup_dir / f"gui-{name}.cmd"
        atomic_write_text(
            script, f"@echo off\r\n{subprocess.list2cmdline(argv)}\r\npause\r\n"
        )
        subprocess.Popen(
            ["cmd", "/c", str(script)],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10),
        )
        return True
    shell = f'{shlex.join(argv)}; printf "\\nPress Enter to close. "; read _'
    if sys.platform == "darwin":
        script = backup_dir / f"gui-{name}.command"
        atomic_write_text(script, f"#!/bin/sh\n{shell}\n", mode=0o700)
        subprocess.run(["open", str(script)], check=True)
        return True
    for terminal, flag in LINUX_TERMINALS:
        path = shutil.which(terminal)
        if path:
            subprocess.Popen([path, flag, "sh", "-c", shell])
            return True
    return False
