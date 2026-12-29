"""Sign the normal Claude Desktop app in as the active account (macOS).

``cswap switch`` changes the login of Claude Code. The Desktop app keeps its
own sign-in, so it stays on the account it was last signed in to. This module
moves that sign-in with the active account: it keeps one *slot* per account
under ``<backup>/desktop-slots/`` and, when the active account is not the one
Desktop shows, quits Desktop, saves the sign-in it holds, writes the wanted
account's in, and starts Desktop again.

What a slot holds, all treated as opaque and never read, logged or printed:

- the ``oauth:*`` keys, ``lastKnownAccountUuid`` and ``lastActiveOrgUuid`` of
  the app's ``config.json``, and the account's own entry of its
  ``nonHardwareKey`` map. The rest of ``config.json`` is left alone.
- ``Cookies`` and ``Cookies-journal``.

Nothing else in the data folder is written, so the Code tab's conversation
list, the caches and the window layout stay as they are.

Rules this module keeps:

- Files are written only while no copy of the normal app runs. The copies
  ``cswap desktop N`` starts carry ``--user-data-dir`` and are never touched.
- Desktop is quit only while it looks idle: no Code conversation had activity
  in the last :data:`IDLE_SECONDS` and none waits for input. Otherwise the
  swap is skipped and retried on the next tick.
- Refresh tokens rotate, so a slot is only good until the app uses its
  copy. Before every swap the sign-in Desktop holds is written back to its own
  slot, and a failed write restores the files from a backup taken first.
- The app is never signed out through its own menu: that can revoke the
  refresh token being saved. :func:`sign_out_locally` only removes the files'
  sign-in, so the slot just saved stays valid.
- The Code tab's conversation list is kept per account uuid in
  ``claude-code-sessions/<account>/<org>``. :func:`sync_sessions` copies the
  newest record of each conversation into every account's real folder while
  Desktop is quit, so every account lists the same conversations. Folders are
  never symlinks: Desktop fails to save sessions through one.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from claude_swap import spawn
from claude_swap.desktop import (
    BUNDLE_ID,
    DesktopError,
    _launch_env,
    _launch_lock,
    _process_list,
    _wait_for,
    profile_name,
    supported,
)
from claude_swap.settings import atomic_write_json

_logger = logging.getLogger("claude-swap")

SLOTS_DIRNAME = "desktop-slots"
BACKUPS_DIRNAME = "_backups"
STATE_FILE = "state.json"
COOKIE_FILES = ("Cookies", "Cookies-journal")
PLAIN_KEYS = ("lastKnownAccountUuid", "lastActiveOrgUuid")
OAUTH_PREFIX = "oauth:"
HARDWARE_KEY_MAP = "nonHardwareKey"
SESSIONS_DIRNAME = "claude-code-sessions"

IDLE_SECONDS = 60.0
QUIT_TIMEOUT_S = 30.0
START_TIMEOUT_S = 20.0
KEEP_BACKUPS = 5


class SwapOutcome:
    """Why :func:`reconcile` did what it did."""

    DONE = "swapped"
    SAME = "already-on-account"
    NO_SLOT = "no-slot"
    BUSY = "busy"
    UNSUPPORTED = "unsupported"
    CANNOT_TELL = "cannot-tell"
    FAILED = "failed"


@dataclass(frozen=True)
class SwapResult:
    outcome: str
    detail: str = ""


def default_data_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "Claude"


def slots_root(backup_dir: Path) -> Path:
    return backup_dir / SLOTS_DIRNAME


def slot_dir(backup_dir: Path, email: str, org_uuid: str) -> Path:
    return slots_root(backup_dir) / profile_name(email, org_uuid)


def has_slot(slot: Path) -> bool:
    return (slot / STATE_FILE).is_file()


# -- the normal app ---------------------------------------------------------


def _main_app_pids(rows: list[tuple[int, str]]) -> list[int]:
    """Pids of the normal app's main process: the bundle's executable with
    no ``--user-data-dir`` and no ``--type=``. The copies of
    ``cswap desktop N`` and the helper processes carry one or the other."""
    pids = []
    for pid, command in rows:
        if ".app/Contents/MacOS/Claude" not in command:
            continue
        if "--user-data-dir" in command or " --type=" in command:
            continue
        head = command.split(" --", 1)[0]
        if head.endswith("/Contents/MacOS/Claude"):
            pids.append(pid)
    return pids


def main_app_pids(
    process_list: Callable[[], list[tuple[int, str]] | None] | None = None,
) -> list[int] | None:
    """None when the process list cannot be read; never taken for "none"."""
    rows = (process_list or _process_list)()
    return None if rows is None else _main_app_pids(rows)


def quit_main_app(
    process_list: Callable[[], list[tuple[int, str]] | None] | None = None,
    *,
    timeout_s: float = QUIT_TIMEOUT_S,
    kill: Callable[[int, int], None] = os.kill,
) -> bool:
    """Ask the normal app to quit and wait until its main process is gone.
    False when it is still there after ``timeout_s``: the caller writes
    nothing then."""
    pids = main_app_pids(process_list)
    if pids is None:
        return False
    for pid in pids:
        try:
            kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError:
            return False
    return bool(_wait_for(lambda: main_app_pids(process_list) == [], timeout_s))


def start_main_app() -> None:
    """Start the normal app, with the environment of a login session."""
    try:
        proc = spawn.run(
            ["/usr/bin/open", "-b", BUNDLE_ID],
            capture_output=True,
            text=True,
            timeout=10.0,
            env=_launch_env(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise DesktopError(f"Could not start Claude Desktop: {e}") from e
    if proc.returncode != 0:
        raise DesktopError("Could not start Claude Desktop. Is it installed?")


# -- idle check -------------------------------------------------------------


def is_idle(
    data_dir: Path, *, now: float | None = None, idle_seconds: float | None = None
) -> bool:
    """Whether quitting Desktop would not cut off a Code conversation.

    Busy when any conversation shows activity in the last ``idle_seconds``
    (default :data:`IDLE_SECONDS`), or a ``waiting-input`` marker is present. Anything
    unreadable counts as busy.
    """
    now = time.time() if now is None else now
    limit = IDLE_SECONDS if idle_seconds is None else idle_seconds
    root = data_dir / SESSIONS_DIRNAME
    try:
        for marker in root.rglob("waiting-input"):
            if marker.is_dir():
                if any(marker.iterdir()):
                    return False
            elif marker.stat().st_size > 0:
                return False
        for path in root.rglob("local_*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            stamp = data.get("lastActivityAt") if isinstance(data, dict) else None
            if isinstance(stamp, (int, float)) and now - stamp / 1000.0 < limit:
                return False
    except OSError:
        return False
    return True


# -- sign-in files ----------------------------------------------------------


def _read_config(data_dir: Path) -> dict:
    data = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise DesktopError("Claude Desktop's config.json is not an object")
    return data


def signed_in_uuid(data_dir: Path) -> str | None:
    """Account uuid Desktop last had signed in, or None when unknown."""
    try:
        value = _read_config(data_dir).get("lastKnownAccountUuid")
    except (OSError, ValueError, DesktopError):
        return None
    return value.strip() or None if isinstance(value, str) else None


def _auth_view(config: dict, account_uuid: str) -> dict:
    view = {
        k: v for k, v in config.items()
        if k.startswith(OAUTH_PREFIX) or k in PLAIN_KEYS
    }
    hardware = config.get(HARDWARE_KEY_MAP)
    if isinstance(hardware, dict) and account_uuid in hardware:
        view[HARDWARE_KEY_MAP] = {account_uuid: hardware[account_uuid]}
    return view


def save_to_slot(data_dir: Path, slot: Path, account_uuid: str) -> None:
    """Write the sign-in the app holds into ``slot``. The app must not run."""
    view = _auth_view(_read_config(data_dir), account_uuid)
    if not any(k.startswith(OAUTH_PREFIX) for k in view):
        raise DesktopError("Claude Desktop holds no sign-in to save")
    slot.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in COOKIE_FILES:
        src = data_dir / name
        if src.exists():
            shutil.copy2(src, slot / name)
        else:
            (slot / name).unlink(missing_ok=True)
    atomic_write_json(slot / STATE_FILE, {"accountUuid": account_uuid, "config": view})
    os.chmod(slot / STATE_FILE, 0o600)


def _write_config(data_dir: Path, config: dict) -> None:
    atomic_write_json(data_dir / "config.json", config)
    os.chmod(data_dir / "config.json", 0o600)


def restore_from_slot(data_dir: Path, slot: Path) -> str:
    """Write ``slot``'s sign-in into the app's files; return its account
    uuid. The app must not run."""
    saved = json.loads((slot / STATE_FILE).read_text(encoding="utf-8"))
    account_uuid = saved["accountUuid"]
    view = saved["config"]
    config = _read_config(data_dir)
    for key in [k for k in config if k.startswith(OAUTH_PREFIX)]:
        del config[key]
    for key in PLAIN_KEYS:
        config.pop(key, None)
    config.update({k: v for k, v in view.items() if k != HARDWARE_KEY_MAP})
    if HARDWARE_KEY_MAP in view:
        merged = dict(config.get(HARDWARE_KEY_MAP) or {})
        merged.update(view[HARDWARE_KEY_MAP])
        config[HARDWARE_KEY_MAP] = merged
    for name in COOKIE_FILES:
        src = slot / name
        dst = data_dir / name
        if src.exists():
            shutil.copy2(src, dst)
        else:
            dst.unlink(missing_ok=True)
    _write_config(data_dir, config)
    return account_uuid


def sign_out_locally(data_dir: Path) -> None:
    """Remove the sign-in from the app's files without a server sign-out, so
    the refresh token of a slot already saved stays valid. The app must not
    run."""
    config = _read_config(data_dir)
    for key in [k for k in config if k.startswith(OAUTH_PREFIX)]:
        del config[key]
    for key in PLAIN_KEYS:
        config.pop(key, None)
    _write_config(data_dir, config)
    for name in COOKIE_FILES:
        (data_dir / name).unlink(missing_ok=True)


def _backup_live(data_dir: Path, backup_dir: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = slots_root(backup_dir) / BACKUPS_DIRNAME / stamp
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("config.json", *COOKIE_FILES):
        src = data_dir / name
        if src.exists():
            shutil.copy2(src, dest / name)
    old = sorted(p for p in dest.parent.iterdir() if p.is_dir())
    for stale in old[:-KEEP_BACKUPS]:
        shutil.rmtree(stale, ignore_errors=True)
    return dest


def _restore_backup(data_dir: Path, backup: Path) -> None:
    for name in ("config.json", *COOKIE_FILES):
        src = backup / name
        if src.exists():
            shutil.copy2(src, data_dir / name)
        else:
            (data_dir / name).unlink(missing_ok=True)


# -- conversation list ------------------------------------------------------


def _activity(path: Path) -> float:
    """When a conversation record was last active (its own field, else mtime)."""
    try:
        value = json.loads(path.read_text()).get("lastActivityAt")
        if isinstance(value, (int, float)):
            return float(value)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        return path.stat().st_mtime * 1000
    except OSError:
        return 0.0


def _copy_atomic(src: Path, dst: Path) -> None:
    tmp = dst.with_name(f".{dst.name}.cswap-tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def sync_sessions(data_dir: Path, account_uuid: str, org_uuid: str) -> str | None:
    """Give ``claude-code-sessions/<account>/<org>`` the same conversation
    records as every other account's folder, newest copy of each winning.

    Every folder stays a real directory: Claude Desktop cannot save sessions
    through a symlinked one (ENOTDIR). Only run while Desktop is quit. Nothing
    is deleted. A link left by an older version is replaced by a real folder
    holding the same records. Returns a note on trouble, else None.
    """
    if not account_uuid or not org_uuid:
        return None
    root = data_dir / SESSIONS_DIRNAME
    if not root.is_dir():
        return None
    mine = root / account_uuid / org_uuid
    try:
        if mine.is_symlink():
            target = mine.resolve()
            mine.unlink()
            mine.mkdir(mode=0o700, parents=True)
            for rec in target.glob("local_*.json"):
                _copy_atomic(rec, mine / rec.name)
        mine.mkdir(mode=0o700, parents=True, exist_ok=True)
        folders = [mine]
        for account in root.iterdir():
            if not account.is_dir() or account.is_symlink():
                continue
            for org in account.iterdir():
                if org.is_dir() and not org.is_symlink() and org != mine:
                    folders.append(org)
        newest: dict[str, tuple[float, Path]] = {}
        for folder in folders:
            for rec in folder.glob("local_*.json"):
                at = _activity(rec)
                if rec.name not in newest or at > newest[rec.name][0]:
                    newest[rec.name] = (at, rec)
        for name, (at, src) in newest.items():
            for folder in folders:
                dst = folder / name
                if dst != src and (not dst.exists() or _activity(dst) < at):
                    _copy_atomic(src, dst)
    except OSError as e:
        return f"could not sync conversations: {e}"
    return None


# -- the swap ---------------------------------------------------------------


def _accounts(switcher) -> dict[str, dict]:
    return (switcher._get_sequence_data() or {}).get("accounts", {})


def _slot_for(switcher, account: dict) -> Path:
    return slot_dir(
        switcher.backup_dir,
        account.get("email", ""),
        account.get("organizationUuid", "") or "",
    )


def capture(switcher, data_dir: Path | None = None, *, restart: bool = True) -> SwapResult:
    """Save the sign-in Desktop holds into the slot of the account it shows."""
    data_dir = data_dir or default_data_dir()
    if not supported():
        return SwapResult(SwapOutcome.UNSUPPORTED)
    lock = _launch_lock()
    try:
        uuid = signed_in_uuid(data_dir)
        owner = next(
            (a for a in _accounts(switcher).values()
             if (a.get("uuid") or "").strip() == uuid),
            None,
        )
        if not uuid or owner is None:
            return SwapResult(
                SwapOutcome.NO_SLOT,
                "Desktop is signed in as an account cswap does not manage",
            )
        running = main_app_pids()
        if running is None:
            return SwapResult(SwapOutcome.CANNOT_TELL, "cannot read the process list")
        if running and not quit_main_app():
            return SwapResult(SwapOutcome.FAILED, "Claude Desktop did not quit")
        save_to_slot(data_dir, _slot_for(switcher, owner), uuid)
        if running and restart:
            start_main_app()
        return SwapResult(SwapOutcome.DONE, f"saved {owner.get('email', '')}")
    finally:
        lock.release()


def reconcile(
    switcher,
    data_dir: Path | None = None,
    *,
    now: float | None = None,
    force: bool = False,
    idle_seconds: float | None = None,
) -> SwapResult:
    """Make Desktop's sign-in the active account's, when it is not.

    Never raises: a failure comes back as :data:`SwapOutcome.FAILED`.
    """
    data_dir = data_dir or default_data_dir()
    if not supported():
        return SwapResult(SwapOutcome.UNSUPPORTED)
    try:
        active = switcher.current_account_number()
        accounts = _accounts(switcher)
        wanted = accounts.get(str(active)) if active else None
        if not wanted:
            return SwapResult(SwapOutcome.NO_SLOT, "no active account")
        wanted_uuid = (wanted.get("uuid") or "").strip()
        shown = signed_in_uuid(data_dir)
        if shown == wanted_uuid:
            return SwapResult(SwapOutcome.SAME)
        wanted_slot = _slot_for(switcher, wanted)
        if not has_slot(wanted_slot):
            return SwapResult(
                SwapOutcome.NO_SLOT,
                f"no saved Desktop sign-in for {wanted.get('email', '')}",
            )
        running = main_app_pids()
        if running is None:
            return SwapResult(SwapOutcome.CANNOT_TELL, "cannot read the process list")
        if running and not force and not is_idle(data_dir, now=now, idle_seconds=idle_seconds):
            return SwapResult(SwapOutcome.BUSY, "a Code conversation is active")

        lock = _launch_lock()
        try:
            if running and not quit_main_app():
                return SwapResult(SwapOutcome.FAILED, "Claude Desktop did not quit")
            backup = _backup_live(data_dir, switcher.backup_dir)
            try:
                outgoing = next(
                    (a for a in accounts.values()
                     if shown and (a.get("uuid") or "").strip() == shown),
                    None,
                )
                if outgoing is not None:
                    save_to_slot(data_dir, _slot_for(switcher, outgoing), shown)
                restore_from_slot(data_dir, wanted_slot)
                note = sync_sessions(
                    data_dir, wanted_uuid, wanted.get("organizationUuid", "") or ""
                )
                if note:
                    _logger.warning("desktop swap: %s", note)
            except Exception:
                _restore_backup(data_dir, backup)
                raise
            finally:
                if running:
                    try:
                        start_main_app()
                    except DesktopError as e:
                        _logger.warning("desktop swap: %s", e)
        finally:
            lock.release()
        return SwapResult(SwapOutcome.DONE, wanted.get("email", ""))
    except Exception as e:
        return SwapResult(SwapOutcome.FAILED, f"{type(e).__name__}: {e}")


def prepare_sign_in(switcher, data_dir: Path | None = None) -> SwapResult:
    """Save the current sign-in, remove it locally and start Desktop at its
    login screen, for adding the next account's slot."""
    data_dir = data_dir or default_data_dir()
    saved = capture(switcher, data_dir, restart=False)
    if saved.outcome != SwapOutcome.DONE:
        return saved
    lock = _launch_lock()
    try:
        if main_app_pids():
            return SwapResult(SwapOutcome.FAILED, "Claude Desktop is still running")
        sign_out_locally(data_dir)
        start_main_app()
    finally:
        lock.release()
    return SwapResult(SwapOutcome.DONE, "sign in as the next account, then run capture")
