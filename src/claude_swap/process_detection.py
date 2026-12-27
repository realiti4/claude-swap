"""Detect running Claude Code instances.

Reads session PID files (~/.claude/sessions/{pid}.json) and IDE lockfiles
(~/.claude/ide/{port}.lock) to determine which Claude Code instances are
currently running. Uses the same mechanism Claude Code itself uses internally.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from claude_swap import spawn
from claude_swap.paths import get_claude_config_home

logger = logging.getLogger(__name__)

# A session record names a pid, and the OS recycles pids: once the claude
# that wrote the record is gone, the number can belong to anything. The
# record also carries claude's reading of its own start (``procStart``): on
# Linux the ``/proc/<pid>/stat`` start time in clock ticks since boot, fixed
# for the process's lifetime, and elsewhere ``ps -o lstart``, a wall-clock
# time. Only the latter needs slack, for the small clock steps that move a
# ``ps`` start time on some platforms.
PID_REUSE_SLACK_S = 120

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass
class ClaudeSession:
    """A running Claude Code session from ~/.claude/sessions/{pid}.json."""

    pid: int
    session_id: str
    cwd: str
    started_at: int  # epoch milliseconds
    kind: str  # "interactive", "bg", "daemon", "daemon-worker"
    entrypoint: str  # "cli", "claude-vscode", "claude-desktop", "sdk-cli", "mcp"
    status: str | None = None  # "busy", "idle", "waiting", "shell"
    # What Claude Code calls the session: the title it generated or the user
    # set, else a name made from the directory ("workspace-4b"). Present in
    # every record seen from 2.1.321 to 2.1.353.
    name: str | None = None


@dataclass(frozen=True)
class SessionHost:
    """Where a running session can be found, as far as ``ps`` can tell."""

    tty: str | None = None  # "ttys037", "pts/3"
    remote_control_pid: int | None = None  # the server that started it


@dataclass
class IdeInstance:
    """A running IDE instance from ~/.claude/ide/{port}.lock."""

    port: int  # from filename
    pid: int
    ide_name: str  # "Visual Studio Code", "Cursor", "Windsurf"
    workspace_folders: list[str] = field(default_factory=list)


def get_claude_dir() -> Path:
    """Return the Claude config directory, respecting CLAUDE_CONFIG_DIR."""
    return get_claude_config_home()


def is_pid_alive(pid: int) -> bool:
    """Check whether a process with the given PID is running.

    Cross-platform:
    - macOS/Linux/WSL: os.kill(pid, 0)
    - Windows: ctypes OpenProcess
    """
    if pid <= 1:
        return False

    if sys.platform == "win32":
        return _is_pid_alive_windows(pid)

    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        # EPERM means the process exists but we lack permission
        return True
    except OSError:
        return False


def _is_pid_alive_windows(pid: int) -> bool:
    """Windows-specific PID liveness check using ctypes."""
    try:
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return False
    except Exception:
        return False


def _ps(pid: int, *columns: str, timeout: float = 5) -> str | None:
    """``ps -o`` ``columns`` for ``pid``, or None when unknowable.

    POSIX only, under ``LC_ALL=C TZ=UTC`` like claude's own reading. ``-ww``
    because procps cuts ``args`` at ``$COLUMNS`` when that is exported and
    stdout is not a terminal (measured with procps-ng 4.0.4). Windows and
    every failure answer None: not knowing must never be read as "not the
    recorded process".
    """
    if sys.platform == "win32":
        return None
    try:
        proc = spawn.run(
            ["ps", "-ww", "-o", ",".join(f"{c}=" for c in columns), "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
            rerun_if_signalled=True,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # ValueError: output that does not decode (UnicodeDecodeError).
        return None
    text = proc.stdout.strip()
    if proc.returncode != 0 or not text:
        return None
    return text


def process_started_at(pid: int) -> int | None:
    """Epoch seconds at which ``pid`` started, or None when unknowable.

    Read the way claude stamps ``procStart`` into its record, ``ps -o
    lstart=`` under ``LC_ALL=C TZ=UTC``, so the two agree to the second for
    the same process.
    """
    text = _ps(pid, "lstart")
    if text is None:
        return None
    try:
        return _lstart_seconds(text)
    except ValueError:
        return None


def _lstart_seconds(text: str) -> int:
    """``Wed Sep  2 20:35:59 2026``, the ``ps -o lstart`` format under
    ``LC_ALL=C TZ=UTC``, as epoch seconds. Parsed by hand because ``strptime``
    reads month names in the process locale."""
    parts = text.split()
    if len(parts) != 5 or parts[1] not in _MONTHS:
        raise ValueError(text)
    _, month, day, clock, year = parts
    hours, minutes, seconds = (int(p) for p in clock.split(":"))
    return calendar.timegm(
        (int(year), _MONTHS.index(month) + 1, int(day), hours, minutes, seconds, 0, 0, 0)
    )


def process_start_ticks(pid: int) -> str | None:
    """``/proc/<pid>/stat``'s start time, in clock ticks since boot, or None
    when unreadable. Linux by construction: the file exists nowhere else."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    return _stat_start_ticks(text)


def _stat_start_ticks(text: str) -> str | None:
    """Field 22 of a ``/proc/<pid>/stat`` line, as the string claude stamps
    into ``procStart``. The command name sits in parentheses before the
    numeric fields and may itself contain spaces or parentheses, so the
    fields are counted from the last closing one."""
    _, _, rest = text.rpartition(")")
    fields = rest.split()
    if len(fields) <= 19 or not fields[19].isdigit():
        return None
    return fields[19]


def process_is_claude(pid: int) -> bool | None:
    """Does the process at ``pid`` look like a claude, or None when unknowable.

    Judged from ``ps -o comm=,args=``: the native binary and the symlink to
    it are named ``claude``, and an npm install runs ``cli.js`` out of a
    ``claude-code`` package directory.
    """
    text = _ps(pid, "comm", "args")
    if text is None:
        return None
    return "claude" in text.lower()


# Spent on ``ps`` for one message, whatever the number of sessions: the
# message may be built under cswap's account lock, whose default timeout is
# 10 seconds (``locking.py``).
SESSION_HOSTS_BUDGET_S = 2.0

# ``claude rc`` is the short form of ``claude remote-control`` (Claude Code
# 2.1.333, see ``cli._rc_command``).
_REMOTE_CONTROL_COMMANDS = ("remote-control", "rc")


def session_hosts(
    sessions: Sequence[ClaudeSession], budget_s: float = SESSION_HOSTS_BUDGET_S
) -> list[SessionHost]:
    """Where each of ``sessions`` runs: its terminal and the Remote Control
    server above it, as far as ``ps`` tells within ``budget_s``.

    A session started by ``claude remote-control`` is a child of that server
    (measured on macOS and Linux with 2.1.353), and the server is what the
    user sees in the terminal. Up to two ``ps`` calls per session, one per
    distinct parent, so this is for messages and not for scans. A session
    whose ``ps`` fails, or that the budget no longer covers, gets an empty
    host, as every session does on Windows.
    """
    deadline = time.monotonic() + budget_s
    servers: dict[int, bool] = {}
    return [_session_host(s.pid, deadline, servers) for s in sessions]


def _session_host(pid: int, deadline: float, servers: dict[int, bool]) -> SessionHost:
    """``session_hosts`` for one pid. ``servers`` caches, per parent pid,
    whether it is a Remote Control server."""
    left = deadline - time.monotonic()
    if left <= 0:
        return SessionHost()
    fields = (_ps(pid, "tty", "ppid", timeout=left) or "").split()
    if len(fields) != 2 or not (fields[1].isascii() and fields[1].isdecimal()):
        return SessionHost()
    tty = None if fields[0] in ("?", "??", "-") else fields[0]
    parent = int(fields[1])
    if parent not in servers:
        left = deadline - time.monotonic()
        args = _ps(parent, "args", timeout=left) if parent > 0 and left > 0 else None
        servers[parent] = _is_remote_control_server(args or "")
    return SessionHost(tty=tty, remote_control_pid=parent if servers[parent] else None)


def _is_remote_control_server(args: str) -> bool:
    """Is ``args``, a ``ps -o args`` line, a claude running Remote Control?

    True when a claude executable is followed by ``remote-control`` or
    ``rc`` as its first non-option argument. The line is only tested, never
    returned, because arguments can hold secrets. Arguments are split on
    whitespace, so an executable path with a space in it is not recognised,
    which leaves the label out.
    """
    words = args.split()
    for i, word in enumerate(words):
        if _is_claude_executable(word):
            rest = [w for w in words[i + 1:] if not w.startswith("-")]
            return bool(rest) and rest[0] in _REMOTE_CONTROL_COMMANDS
    return False


def _is_claude_executable(word: str) -> bool:
    """The native binary or its ``claude`` link, a versioned binary under
    ``.../claude/versions/``, or the ``cli.js`` of an npm install."""
    path = PurePosixPath(word)
    parts = path.parts
    if path.name == "claude":
        return True
    if any(a == "claude" and b == "versions" for a, b in zip(parts, parts[1:])):
        return True
    return path.name == "cli.js" and any(p.startswith("claude-code") for p in parts)


def pid_matches_record(pid: int, proc_start: str | None) -> bool:
    """Is the live process at ``pid`` the one that wrote a record stamped
    ``proc_start``, claude's reading of its own start?

    On Linux the stamp is the ``/proc/<pid>/stat`` start time in clock ticks
    since boot, which a process keeps for life and no two processes at one
    pid share, so equality is the whole test and no clock domain is
    involved. Elsewhere it is ``ps -o lstart``, a wall-clock time: a
    recycled pid belongs to a process that started after the recorded claude
    did, and only that direction disqualifies, and only a stranger. Some
    ``ps`` builds derive every start time from a boot time that moves with
    each wall-clock step (a WSL2 resume re-syncing the clock steps it by the
    whole sleep), so a live session can read as younger than its own record;
    a claude at the pid is kept either way, and a pid genuinely recycled by
    another claude lingers only for that process's lifetime, which is what
    happened before this check. Everything unknowable (Windows, whose stamp
    is a FILETIME with no ``/proc`` to check it against, ``ps`` unavailable,
    an unstamped or unparseable record) passes, because "cannot tell" must
    never turn a live session into "nobody there".
    """
    if not proc_start:
        return True
    if proc_start.isdigit():
        ticks = process_start_ticks(pid)
        return ticks is None or ticks == proc_start
    try:
        recorded = _lstart_seconds(proc_start)
    except ValueError:
        return True
    started = process_started_at(pid)
    if started is None or started <= recorded + PID_REUSE_SLACK_S:
        return True
    return process_is_claude(pid) is not False


def scan_sessions(claude_dir: Path | None = None) -> tuple[list[ClaudeSession], int]:
    """Live sessions, and how many records could NOT be read.

    A record counts as live only when its pid is alive AND still belongs to
    the claude that wrote it (see ``pid_matches_record``): a crashed claude
    leaves its record behind, and the OS can hand the number to something
    else.

    Two kinds of caller read this directory and they need opposite things from
    an unparseable record:

    - A SCAN (a listing, a status display) wants it skipped. One bad file must
      not take out the whole listing.
    - A GUARD wants to know. ``0 live`` and ``0 readable`` are the same list,
      and only the first is safe to act on -- the callers gate ``_bootstrap``
      (which deletes a profile's Keychain entry and overwrites
      ``.credentials.json``) and account removal, so reading "could not tell"
      as "nobody there" runs them underneath a live instance.

    So the count is returned rather than swallowed, and ``list_sessions``
    below is the scan-shaped view that drops it.

    ``iterdir``, NOT ``glob`` behind an ``is_dir`` check: both of those
    suppress the ``OSError`` they hit, so a sessions directory that cannot be
    listed -- or one whose stat fails because the profile root cannot be
    traversed -- arrived at the GUARD as an empty directory rather than an
    unknown one. Such a directory contributes exactly 1, which makes the count
    a lower bound on the records at stake rather than a tally of them; every
    caller only asks whether it is zero.

    A MISSING directory is the one scan failure that still counts 0: a profile
    that has never been run holds no records, and refusing on it would block
    every guarded step against it permanently.
    """
    sessions_dir = (claude_dir or get_claude_dir()) / "sessions"
    try:
        # ``match`` keeps the platform casing the old ``glob`` had (a
        # ``.JSON`` record still counts on Windows); ``endswith`` would not.
        paths = [p for p in sessions_dir.iterdir() if p.match("*.json")]
    except FileNotFoundError:
        return [], 0
    except OSError as exc:
        logger.debug("Cannot list session directory %s: %s", sessions_dir, exc)
        return [], 1

    sessions = []
    unreadable = 0
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid = data["pid"]
            if not is_pid_alive(pid):
                continue
            if not pid_matches_record(pid, data.get("procStart")):
                logger.debug(
                    "Skipping session file %s: pid %s was recycled", path, pid
                )
                continue
            sessions.append(ClaudeSession(
                pid=pid,
                session_id=data.get("sessionId", ""),
                cwd=data.get("cwd", ""),
                started_at=data.get("startedAt", 0),
                kind=data.get("kind", ""),
                entrypoint=data.get("entrypoint", ""),
                status=data.get("status"),
                name=data.get("name"),
            ))
        except (
            json.JSONDecodeError,   # malformed JSON
            KeyError,               # required field missing
            TypeError,              # field has the wrong type (e.g. pid not an int)
            AttributeError,         # valid JSON that is not an object: a
                                    # top-level array reaches `.get` as a list.
                                    # Also how a too-deep nesting lands where
                                    # the parser's recursion limit is high
                                    # enough not to raise -- it differs per
                                    # machine, so BOTH outcomes must be inert.
            ValueError,             # includes UnicodeDecodeError from read_text
            OverflowError,          # pid too large for os.kill's C long (is_pid_alive)
            RecursionError,         # pathologically nested JSON in json.loads
            OSError,
        ) as exc:
            unreadable += 1
            logger.debug("Skipping session file %s: %s", path, exc)
    return sessions, unreadable


def list_sessions(claude_dir: Path | None = None) -> list[ClaudeSession]:
    """Live sessions. A record that cannot be read is SKIPPED.

    SCAN USE ONLY. The returned list cannot distinguish "no live sessions"
    from "no readable records", so anything gating a destructive step must
    call :func:`scan_sessions` and treat a non-zero count as live.
    """
    return scan_sessions(claude_dir)[0]


def list_ide_instances(claude_dir: Path | None = None) -> list[IdeInstance]:
    """Read IDE lockfiles and return only those with alive processes."""
    ide_dir = (claude_dir or get_claude_dir()) / "ide"
    if not ide_dir.is_dir():
        return []

    instances = []
    for path in ide_dir.glob("*.lock"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pid = data.get("pid")
            if pid is None or not is_pid_alive(pid):
                continue
            port = int(path.stem)
            instances.append(IdeInstance(
                port=port,
                pid=pid,
                ide_name=data.get("ideName", "Unknown IDE"),
                workspace_folders=data.get("workspaceFolders", []),
            ))
        except (
            json.JSONDecodeError,   # malformed JSON
            KeyError,               # required field missing
            TypeError,              # field has the wrong type (e.g. pid not an int)
            AttributeError,         # valid JSON that is not an object: a
                                    # top-level array reaches `.get` as a list.
                                    # Also how a too-deep nesting lands where
                                    # the parser's recursion limit is high
                                    # enough not to raise -- it differs per
                                    # machine, so BOTH outcomes must be inert.
            ValueError,             # includes UnicodeDecodeError from read_text
            OverflowError,          # pid too large for os.kill's C long (is_pid_alive)
            RecursionError,         # pathologically nested JSON in json.loads
            OSError,
        ) as exc:
            logger.debug("Skipping IDE lockfile %s: %s", path, exc)
    return instances


def get_running_instances(
    claude_dir: Path | None = None,
) -> tuple[list[ClaudeSession], list[IdeInstance]]:
    """Return all running Claude Code sessions and IDE instances."""
    resolved = claude_dir or get_claude_dir()
    return list_sessions(resolved), list_ide_instances(resolved)
