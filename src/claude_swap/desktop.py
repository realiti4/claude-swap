"""Claude Desktop, one window per account (macOS, experimental).

``cswap desktop N`` starts a copy of the Claude Desktop app on a data folder
of its own, ``<backup root>/desktop/<account>``. The app keeps its sign-in in
its data folder, so each account's window stays signed in to that account and
no window signs another out. cswap never reads or writes that sign-in: the
first time a window opens, the person signs in there, and nothing here checks
which account they chose.

The data folder is chosen with Chromium's ``--user-data-dir`` switch, which
Anthropic does not document for this app. Measured on Claude Desktop
18.35363.2 on macOS:

- A copy started with the switch keeps what it stores in that folder and runs
  beside the normal app, which keeps ``~/Library/Application Support/Claude``.
- Nothing in the app stops a second copy on the same folder: two ran on one
  folder side by side. So :func:`open_window` holds a lock from its look at
  the process list until the copy it started is in that list, and brings a
  running copy forward instead of starting another. Deleting a folder takes
  the same lock, and ``cswap purge`` holds it from its last look for an open
  window until the backup directory is gone (:func:`starts_held`).
- ``open`` hands the app the caller's environment. A terminal's variables
  (``CLAUDE_CONFIG_DIR``, ``CLAUDE_CODE_OAUTH_TOKEN``, a virtualenv) would
  reach the app and the Claude Code it runs, so the app is started with the
  few variables a login session has.
- The main process carries the switch on its command line and no ``--type=``
  argument; the helper processes carry both.
- ``config.json`` in the data folder records the uuid of the account last
  seen signed in (``lastKnownAccountUuid``) and keeps it after a sign-out.
  :func:`last_account_uuid` reads that one key, for display only. The same
  file holds the app's sign-in, which is never read.

Every copy shares ``~/.claude`` and ``~/.claude.json`` with the command line:
settings, MCP servers, skills and project memory. The Code tab's own list of
conversations is kept in the data folder per signed-in account, so one
account's window does not list another's.

The folder name comes from the account's email and organisation, not its slot
number, so ``cswap swap`` and ``cswap move`` leave it alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from claude_swap import spawn
from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.locking import FileLock
from claude_swap.paths import get_default_claude_config_home

BUNDLE_ID = "com.anthropic.claudefordesktop"
DESKTOP_DIRNAME = "desktop"
DOWNLOAD_URL = "https://claude.ai/download"

LAUNCH_LOCK = ".cswap-desktop.lock"
# Measured on 18.35363.2: the main process was in the process list within half
# a second of the start, and the folder had its first files within one.
_START_TIMEOUT_S = 20.0
_FIRST_FILES_TIMEOUT_S = 10.0
_POLL_S = 0.25
_LOCK_TIMEOUT_S = _START_TIMEOUT_S + 10.0
_HELPER_TIMEOUT_S = 10.0

# What a login session gives an app started from the Dock or Finder, as far
# as the app needs it. launchd adds its own on top.
_LAUNCH_ENV_KEYS = ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG")
_LAUNCH_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

_ACTIVATE_SCRIPT = (
    'ObjC.import("AppKit");'
    "var app = $.NSRunningApplication"
    ".runningApplicationWithProcessIdentifier({pid});"
    "app.isNil() ? false"
    " : app.activateWithOptions($.NSApplicationActivateAllWindows);"
)


class DesktopError(ClaudeSwitchError):
    """A Claude Desktop window could not be opened, or its folder removed."""


@dataclass(frozen=True)
class OpenResult:
    """What :func:`open_window` did.

    ``started`` is False when a running copy was brought forward. ``first_use``
    says the folder held nothing before this start, so nobody has signed in
    there. ``folder_unused`` says the app started and still left the folder
    empty: that build did not take the switch.
    """

    pid: int
    started: bool
    first_use: bool = False
    folder_unused: bool = False


def supported() -> bool:
    """Whether this platform has ``cswap desktop``."""
    return sys.platform == "darwin"


def desktop_root(backup_dir: Path) -> Path:
    return backup_dir / DESKTOP_DIRNAME


def profile_name(email: str, org_uuid: str) -> str:
    """Folder name for an account: its email made safe for a path, then
    eight hex digits of a hash of the exact email and organisation.

    The hash is what keeps two accounts apart. The readable part cannot:
    ``dev+work@x.co`` and ``dev_work@x.co`` both read ``dev_work_x.co``, a
    file system that ignores case makes one name of two spellings, and two
    accounts can share an email across organisations.
    """
    from claude_swap.session import slugify_email

    digest = hashlib.sha256(f"{email}\n{org_uuid or ''}".encode()).hexdigest()
    return f"{slugify_email(email)}-{digest[:8]}"


def profile_dir(backup_dir: Path, email: str, org_uuid: str) -> Path:
    """The data folder of an account's desktop window."""
    return desktop_root(backup_dir) / profile_name(email, org_uuid)


def has_profile(profile: Path) -> bool:
    """Whether a window ever ran on this folder."""
    try:
        return any(profile.iterdir())
    except OSError:
        return False


def _process_list() -> list[tuple[int, str]] | None:
    """``(pid, command line)`` of every process, or None when ``ps`` fails."""
    try:
        proc = spawn.run(
            ["/bin/ps", "-axww", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    rows: list[tuple[int, str]] = []
    for line in proc.stdout.splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            rows.append((int(pid), command))
    return rows


def _main_pids_in(rows: list[tuple[int, str]], profile: Path) -> list[int]:
    """Pids in ``rows`` that are the app's main process on ``profile``.

    ``ps`` joins the arguments with spaces, so the switch is matched as text
    that ends at a space or at the end of the line. A folder name made by
    :func:`profile_name` holds no space, so one folder cannot be read as the
    start of another. The program must be an app bundle's own executable,
    which leaves out the ``open`` that carries the switch for a moment.
    """
    switch = f"--user-data-dir={profile}"
    pids = []
    for pid, command in rows:
        at = command.find(switch)
        if at < 0 or " --type=" in command:
            continue
        if ".app/Contents/MacOS/" not in command[:at]:
            continue
        after = command[at + len(switch): at + len(switch) + 1]
        if after in ("", " "):
            pids.append(pid)
    return pids


def main_pids(profile: Path) -> list[int] | None:
    """Pids of the app's main process running on ``profile``; None when the
    process list cannot be read, which a caller must not take for "none"."""
    rows = _process_list()
    return None if rows is None else _main_pids_in(rows, profile)


def open_folders(backup_dir: Path) -> set[str] | None:
    """Names of the folders under the desktop root that a window is running
    on; None when the process list cannot be read."""
    rows = _process_list()
    if rows is None:
        return None
    root = desktop_root(backup_dir)
    try:
        names = [p.name for p in root.iterdir() if p.is_dir()]
    except OSError:
        return set()
    return {name for name in names if _main_pids_in(rows, root / name)}


def _launch_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _LAUNCH_ENV_KEYS if os.environ.get(k)}
    env["PATH"] = _LAUNCH_PATH
    return env


def _start(profile: Path) -> None:
    """Start a new copy of the app on ``profile`` and return at once."""
    try:
        proc = spawn.run(
            [
                "/usr/bin/open", "-n", "-b", BUNDLE_ID,
                "--args", f"--user-data-dir={profile}",
            ],
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_S,
            env=_launch_env(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise DesktopError(f"Could not start Claude Desktop: {e}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        raise DesktopError(
            "Could not start Claude Desktop. Is it installed? "
            f"({DOWNLOAD_URL})" + (f"\n{detail[-1]}" if detail else "")
        )


def focus(pid: int) -> bool:
    """Bring the copy of the app with this pid to the front."""
    try:
        proc = spawn.run(
            [
                "/usr/bin/osascript", "-l", "JavaScript",
                "-e", _ACTIVATE_SCRIPT.format(pid=int(pid)),
            ],
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _wait_for(check, timeout_s: float, *, clock=time.monotonic, sleep=time.sleep):
    """``check()``'s first truthy answer within ``timeout_s``, else its last."""
    deadline = clock() + timeout_s
    while True:
        answer = check()
        if answer or clock() >= deadline:
            return answer
        sleep(_POLL_S)


def launch_lock_path() -> Path:
    """The file of the lock that orders window starts and folder deletions.

    It sits in the default ``~/.claude``, beside ``session.MIGRATION_LOCK``,
    and not in the backup directory: ``cswap purge`` deletes that directory
    while it holds this lock, and a lock file deleted while held lets the
    next start take a fresh one. So purge leaves this file behind.
    """
    return get_default_claude_config_home() / LAUNCH_LOCK


def _launch_lock() -> FileLock:
    lock = FileLock(launch_lock_path(), timeout=_LOCK_TIMEOUT_S)
    if not lock.acquire():
        raise LockError(
            "Another cswap is opening a Claude Desktop window or deleting "
            "its folder; try again."
        )
    return lock


@contextmanager
def starts_held():
    """Keep window starts waiting for the length of the block.

    ``cswap purge`` wraps its last look for an open window and the deletion
    that follows in this. A start that waited then finds the backup directory
    gone and stops (:func:`open_window`). Does nothing where no window can be
    started.
    """
    if not supported():
        yield
        return
    lock = _launch_lock()
    try:
        yield
    finally:
        lock.release()


def open_window(profile: Path) -> OpenResult:
    """Open the desktop window that runs on ``profile``, or bring it forward
    when it is already open.

    Refuses when the process list cannot be read: starting a second copy on a
    folder that already has one is the thing this function exists to prevent.
    """
    if not supported():
        raise DesktopError("cswap desktop works on macOS only for now.")
    lock = _launch_lock()
    try:
        running = main_pids(profile)
        if running is None:
            raise DesktopError(
                "Could not read the process list, so cswap cannot tell "
                "whether this window is already open. Nothing was started."
            )
        if running:
            focus(running[0])
            return OpenResult(pid=running[0], started=False)

        # The desktop root is made without its parents: a backup directory
        # that is gone was purged while this start waited for the lock, and
        # the account went with it.
        try:
            profile.parent.mkdir(exist_ok=True)
            profile.mkdir(mode=0o700, exist_ok=True)
        except FileNotFoundError:
            raise DesktopError(
                "cswap's data was removed while this waited (`cswap purge`?). "
                "Nothing was started."
            ) from None
        first_use = not has_profile(profile)
        _start(profile)
        started = _wait_for(lambda: main_pids(profile), _START_TIMEOUT_S)
        if not started:
            raise DesktopError(
                "Claude Desktop was started but did not show up within "
                f"{_START_TIMEOUT_S:.0f} seconds. Check whether a window "
                "opened before running this again."
            )
        folder_unused = first_use and not _wait_for(
            lambda: has_profile(profile), _FIRST_FILES_TIMEOUT_S
        )
        return OpenResult(
            pid=started[0], started=True,
            first_use=first_use, folder_unused=folder_unused,
        )
    finally:
        lock.release()


def last_account_uuid(profile: Path) -> str | None:
    """The uuid of the account the window on ``profile`` last had signed in,
    or None when the app recorded none. The app does not clear it on
    sign-out, so it says who was there last, not that anyone is signed in."""
    try:
        data = json.loads((profile / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("lastKnownAccountUuid") if isinstance(data, dict) else None
    return value.strip() or None if isinstance(value, str) else None


def folder_size(profile: Path) -> int:
    """Bytes the files under ``profile`` take, links not followed."""
    total = 0
    stack = [profile]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def remove_profile(profile: Path) -> bool:
    """Delete an account's desktop folder, and with it that window's sign-in
    and its list of conversations. Returns False when there was none.

    Refuses while a window runs on it, and when that cannot be told.
    """
    if not profile.exists():
        return False
    lock = _launch_lock()
    try:
        ensure_closed(profile)
        shutil.rmtree(profile)
    finally:
        lock.release()
    return True


def ensure_none_open(backup_dir: Path) -> None:
    """Raise unless it is certain that no window runs on any folder under
    the desktop root."""
    root = desktop_root(backup_dir)
    if not supported() or not root.is_dir():
        return
    open_now = open_folders(backup_dir)
    if open_now is None:
        raise DesktopError(
            "Could not read the process list, so cswap cannot tell whether "
            f"a Claude Desktop window is using a folder in {root}. Nothing "
            "was deleted."
        )
    if open_now:
        raise DesktopError(
            "Claude Desktop window(s) opened with `cswap desktop` are "
            f"running: {', '.join(sorted(open_now))}. Quit them first, then "
            "run this again."
        )


def ensure_closed(profile: Path) -> None:
    """Raise unless it is certain that no window runs on ``profile``."""
    if not supported() or not profile.exists():
        return
    running = main_pids(profile)
    if running is None:
        raise DesktopError(
            "Could not read the process list, so cswap cannot tell whether "
            f"a Claude Desktop window is using {profile}. Nothing was deleted."
        )
    if running:
        raise DesktopError(
            f"A Claude Desktop window is open on {profile}. Quit that "
            "window, then run this again."
        )
