"""Claude Desktop, one window per account (macOS and Windows, experimental).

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

Measured on the same version on Windows 11, installed per user in
``%LOCALAPPDATA%\\AnthropicClaude``. The MSIX package was not measured, and
nothing is started where the per-user launcher is missing:

- ``claude.exe`` in the install folder is a launcher. It starts the current
  version's ``claude.exe`` with its own arguments and environment and was
  gone 0.3 seconds later. A copy started with the switch keeps what it
  stores, its logs too, in that folder and runs beside the normal app, which
  keeps ``%APPDATA%\\Claude``. A folder path with a space and an accented
  letter worked.
- The app allows one copy per folder. A start on a folder with a running copy
  ended by itself within three seconds, and the running copy showed its
  window, also a minimised or a closed one. So a window is brought forward
  by starting the app on its folder again (:func:`_bring_forward`).
- Closing the window leaves the app running. Exit in the File menu of the
  window ends it.
- A running copy holds ``lockfile`` in its data folder: opening that file for
  writing fails with a sharing violation for as long as the copy runs. The
  file was gone when the copy ended, by Exit or by a forced end, and one
  left behind with no copy running opened and did not stop a start. That
  file is how a copy is found (:func:`_lock_held`), and not the process
  list: the processes of one copy write the folder three ways on their
  command lines, and reading those took a PowerShell call of 0.27 seconds.
- A started program inherits the caller's environment, through the launcher
  too. ``CreateEnvironmentBlock`` gives the variables of a new login session
  without the caller's own, and the app is started with those
  (:func:`_login_env`).

Seen on macOS: every copy shares ``~/.claude`` and ``~/.claude.json`` with
the command line: settings, MCP servers, skills and project memory. The Code
tab's own list of conversations is kept in the data folder per signed-in
account, so one account's window does not list another's.

The folder name comes from the account's email and organisation, not its slot
number, so ``cswap swap`` and ``cswap move`` leave it alone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from claude_swap import spawn
from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.locking import FileLock
from claude_swap.paths import get_default_claude_config_home

_logger = logging.getLogger("claude-swap")

BUNDLE_ID = "com.anthropic.claudefordesktop"
DESKTOP_DIRNAME = "desktop"
DOWNLOAD_URL = "https://claude.ai/download"
UNSUPPORTED = "cswap desktop works on macOS and Windows only for now."

LAUNCH_LOCK = ".cswap-desktop.lock"
# Measured on 18.35363.2: on macOS the main process was in the process list
# within half a second of the start, and the folder had its first files within
# one. On Windows the copy held its lock file within 0.3 seconds.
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

# Windows. The launcher of the per-user install, under %LOCALAPPDATA%, and the
# file a running copy holds open in its data folder.
_WINDOWS_LAUNCHER = ("AnthropicClaude", "claude.exe")
_WINDOWS_LAUNCHER_HINT = "%LOCALAPPDATA%\\AnthropicClaude\\claude.exe"
_LOCK_FILE = "lockfile"
_WINDOWS_QUIT_HINT = (
    " Closing a window does not quit the app there: choose Exit in the File "
    "menu of the window. `cswap desktop <account>` shows a closed window "
    "again."
)
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_ALL = 0x00000007
_OPEN_EXISTING = 3
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_SHARING_VIOLATION = 32
_TOKEN_DUPLICATE = 0x0002
_TOKEN_QUERY = 0x0008
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200


class DesktopError(ClaudeSwitchError):
    """A Claude Desktop window could not be opened, or its folder removed."""


@dataclass(frozen=True)
class OpenResult:
    """What :func:`open_window` did.

    ``started`` is False when a running copy was brought forward. ``first_use``
    says the folder held nothing before this start, so nobody has signed in
    there. ``folder_unused`` says the app started and still left the folder
    empty: that build did not take the switch. ``pid`` is the copy's main
    process, and None on Windows, where a copy is known by the lock file it
    holds.
    """

    pid: int | None
    started: bool
    first_use: bool = False
    folder_unused: bool = False


def supported() -> bool:
    """Whether this platform has ``cswap desktop``."""
    return sys.platform in ("darwin", "win32")


def _windows() -> bool:
    """Whether a copy is started and found the Windows way."""
    return sys.platform == "win32"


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


def _open_error(path: Path) -> int:
    """The Windows error code of opening ``path`` for writing, 0 when it
    opened. Nothing is written, and the handle is closed at once."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW(
        str(path), _GENERIC_WRITE, _FILE_SHARE_ALL, None, _OPEN_EXISTING, 0, None
    )
    if handle == wintypes.HANDLE(-1).value:
        return ctypes.get_last_error() or -1
    kernel32.CloseHandle(handle)
    return 0


def _lock_held(profile: Path) -> bool | None:
    """Whether a copy of the app is running on ``profile``, on Windows; None
    when that cannot be told.

    A running copy holds ``lockfile`` in its data folder and lets nobody else
    write to it, so the open fails with a sharing violation. No file, no
    folder, or a file that opens means no copy: the file goes with its
    holder, and one left behind by a power cut is held by nobody. Any other
    failure says nothing either way.
    """
    try:
        error = _open_error(profile / _LOCK_FILE)
    except OSError as e:
        _logger.debug("desktop: could not ask for the lock file in %s: %s", profile, e)
        return None
    if error in (0, _ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
        return False
    if error == _ERROR_SHARING_VIOLATION:
        return True
    _logger.debug("desktop: lock file in %s: Windows error %d", profile, error)
    return None


def _look() -> Callable[[Path], list[int] | bool | None] | None:
    """One look at what is running, as a function that takes a data folder
    and gives the copy of the app running on it; None when the look failed.

    The function's answer is falsy when no copy runs on the folder, and None
    when that cannot be told. macOS knows a copy by its main process and
    answers with the pids, read from one process list. Windows knows it by
    the lock file it holds and answers True.
    """
    if _windows():
        return _lock_held
    rows = _process_list()
    return None if rows is None else lambda profile: _main_pids_in(rows, profile)


def _copy_on(profile: Path) -> list[int] | bool | None:
    """The copy of the app running on ``profile``, as :func:`_look` gives it;
    None when that cannot be told, which a caller must not take for "none"."""
    return _lock_held(profile) if _windows() else main_pids(profile)


def _pid(copy: list[int] | bool) -> int | None:
    """The pid of a copy :func:`_copy_on` found, where it is known by one."""
    return copy[0] if isinstance(copy, list) else None


def cannot_tell() -> str:
    """Why it could not be told whether a copy is running, as the start of a
    sentence."""
    if _windows():
        return "Could not check the lock file Claude Desktop keeps in its data folder"
    return "Could not read the process list"


def _quit_hint() -> str:
    """What a refusal adds after telling the person to quit a window."""
    return _WINDOWS_QUIT_HINT if _windows() else ""


def _not_on_folder_hint() -> str:
    """What the report of a start that did not show up adds on Windows,
    where a copy shows up by taking the lock file in its folder."""
    if not _windows():
        return ""
    return (
        " If your normal Claude Desktop window came forward instead, this "
        "version of the app did not use the folder cswap gave it."
    )


def open_folders(backup_dir: Path) -> set[str] | None:
    """Names of the folders under the desktop root that a window is running
    on; None when that cannot be told. Raises when the root is there and
    cannot be read: that is not "no window".

    The folders are read with ``os.scandir``, whose entries raise on an
    error. ``Path.is_dir`` answers False on one (read in Python 3.14.3),
    which would pass a folder over.
    """
    root = desktop_root(backup_dir)
    try:
        with os.scandir(root) as entries:
            names = [entry.name for entry in entries if entry.is_dir()]
    except (FileNotFoundError, NotADirectoryError):
        return set()
    except OSError as e:
        raise DesktopError(
            f"Could not list the folders in {root}, so cswap cannot tell "
            f"whether a Claude Desktop window is using one of them: {e}"
        ) from e
    if not names:
        return set()
    look = _look()
    if look is None:
        return None
    found = {name: look(root / name) for name in names}
    if None in found.values():
        return None
    return {name for name, copy in found.items() if copy}


def _launch_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _LAUNCH_ENV_KEYS if os.environ.get(k)}
    env["PATH"] = _LAUNCH_PATH
    return env


def _start_mac(profile: Path) -> None:
    """Start a new copy of the app on ``profile`` through ``open``."""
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


def _env_block(address: int) -> dict[str, str]:
    """The variables in the Windows environment block at ``address``: one
    ``NAME=value`` string after another, each ended by a null, and an empty
    string at the end."""
    import ctypes

    env: dict[str, str] = {}
    while entry := ctypes.wstring_at(address):
        # The block is UTF-16, so a character outside the basic plane is one
        # character in ``entry`` and two units in the block.
        address += len(entry.encode("utf-16-le", "surrogatepass")) + 2
        name, equals, value = entry.partition("=")
        if name and equals:
            env[name] = value
    return env


def _login_env() -> dict[str, str]:
    """The variables a new login session of this user gets, on Windows: the
    machine's and the user's, as the registry has them, and none that only
    the calling process holds."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    userenv.CreateEnvironmentBlock.argtypes = [
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL,
    ]
    userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        _TOKEN_QUERY | _TOKEN_DUPLICATE,
        ctypes.byref(token),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        block = ctypes.c_void_p()
        if not userenv.CreateEnvironmentBlock(ctypes.byref(block), token, False):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return _env_block(block.value)
        finally:
            userenv.DestroyEnvironmentBlock(block)
    finally:
        kernel32.CloseHandle(token)


def _spawn_detached(argv: list[str], env: dict[str, str]) -> None:
    """Start a program that outlives this process and shares nothing with
    its console."""
    subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
    )


def _start_windows(profile: Path) -> None:
    """Start the app on ``profile`` through the per-user install's launcher,
    with a login session's variables, and return at once.

    Where a copy already runs on ``profile`` the app hands the start over to
    it, and that copy shows its window.
    """
    try:
        env = _login_env()
    except OSError as e:
        raise DesktopError(
            f"Could not read the variables to start Claude Desktop with: {e}"
        ) from e
    local = next((v for k, v in env.items() if k.upper() == "LOCALAPPDATA"), "")
    launcher = Path(local, *_WINDOWS_LAUNCHER)
    if not local or not launcher.is_file():
        raise DesktopError(
            "Could not start Claude Desktop: no launcher at "
            f"{launcher if local else _WINDOWS_LAUNCHER_HINT}. Is the app "
            f"installed? ({DOWNLOAD_URL}) cswap desktop works with the app "
            "installed per user. The MSIX package of the app is not "
            "supported: it was not tried."
        )
    try:
        _spawn_detached([str(launcher), f"--user-data-dir={profile}"], env)
    except OSError as e:
        raise DesktopError(f"Could not start Claude Desktop: {e}") from e


def _start(profile: Path) -> None:
    """Start a new copy of the app on ``profile`` and return at once."""
    if _windows():
        _start_windows(profile)
    else:
        _start_mac(profile)


def _bring_forward(profile: Path, copy: list[int] | bool) -> None:
    """Show the window of ``copy``, which is running on ``profile``. On
    Windows the app does that itself when it is started on the folder again."""
    if _windows():
        _start(profile)
    else:
        focus(copy[0])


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

    Refuses when it cannot be told whether a copy runs on the folder:
    starting a second copy on a folder that already has one is the thing this
    function exists to prevent.
    """
    if not supported():
        raise DesktopError(UNSUPPORTED)
    lock = _launch_lock()
    try:
        running = _copy_on(profile)
        if running is None:
            raise DesktopError(
                f"{cannot_tell()}, so cswap cannot tell "
                "whether this window is already open. Nothing was started."
            )
        if running:
            _bring_forward(profile, running)
            return OpenResult(pid=_pid(running), started=False)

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
        started = _wait_for(lambda: _copy_on(profile), _START_TIMEOUT_S)
        if not started:
            raise DesktopError(
                "Claude Desktop was started but did not show up within "
                f"{_START_TIMEOUT_S:.0f} seconds. Check whether a window "
                "opened before running this again." + _not_on_folder_hint()
            )
        folder_unused = first_use and not _wait_for(
            lambda: has_profile(profile), _FIRST_FILES_TIMEOUT_S
        )
        return OpenResult(
            pid=_pid(started), started=True,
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
    if not supported():
        return
    root = desktop_root(backup_dir)
    open_now = open_folders(backup_dir)
    if open_now is None:
        raise DesktopError(
            f"{cannot_tell()}, so cswap cannot tell whether "
            f"a Claude Desktop window is using a folder in {root}. Nothing "
            "was deleted."
        )
    if open_now:
        raise DesktopError(
            "Claude Desktop window(s) opened with `cswap desktop` are "
            f"running: {', '.join(sorted(open_now))}. Quit them first, then "
            "run this again." + _quit_hint()
        )


def ensure_closed(profile: Path) -> None:
    """Raise unless it is certain that no window runs on ``profile``."""
    if not supported() or not profile.exists():
        return
    running = _copy_on(profile)
    if running is None:
        raise DesktopError(
            f"{cannot_tell()}, so cswap cannot tell whether "
            f"a Claude Desktop window is using {profile}. Nothing was deleted."
        )
    if running:
        raise DesktopError(
            f"A Claude Desktop window is open on {profile}. Quit that "
            "window, then run this again." + _quit_hint()
        )
