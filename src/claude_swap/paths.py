"""Path resolution for Claude Code config and credential files.

Mirrors claude-code's own resolution so cswap reads and writes the same files
claude-code does. Key rules (from claude-code source):

- Config home: ``CLAUDE_CONFIG_DIR`` if set, else ``~/.claude``.
- Global config: ``<config_home>/.config.json`` (legacy) if it is a regular
  file that is non-empty, or empty and writable with no ``.claude.json`` (the
  rule of claude-code 2.1.299), otherwise
  ``(CLAUDE_CONFIG_DIR || $HOME)/.claude.json``. Note the asymmetry:
  ``.claude.json`` sits at homedir by default, not inside ``.claude/``.
- Credentials: ``.credentials.json`` in the secure-storage directory, which is
  ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` when that is defined (empty means
  ``~/.claude``) and the config home otherwise.

Also resolves the cswap backup root, which on Linux/WSL follows the XDG Base
Directory Specification (``$XDG_DATA_HOME/claude-swap``) and falls back to the
legacy ``~/.claude-swap-backup`` on macOS/Windows.

References:
- claude-code utils/env.ts getGlobalClaudeFile
- claude-code utils/secureStorage/plainTextStorage.ts getStoragePath
- XDG Base Directory Specification: https://specifications.freedesktop.org/basedir-spec/basedir-spec-latest.html
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
from pathlib import Path

from claude_swap.exceptions import MigrationError
from claude_swap.models import Platform

LEGACY_BACKUP_DIRNAME = ".claude-swap-backup"


def get_claude_config_home() -> Path:
    """Return the Claude config home directory (CLAUDE_CONFIG_DIR or ~/.claude)."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return Path(env)
    return Path.home() / ".claude"


def get_claude_settings_path() -> Path:
    """Return Claude Code's user settings file (``<config_home>/settings.json``)."""
    return get_claude_config_home() / "settings.json"


def _pick_global_config(legacy: Path, global_cfg: Path) -> Path:
    """Claude Code 2.1.299's choice between ``.config.json`` and ``.claude.json``."""
    try:
        st = legacy.stat()  # follows symlinks; an error makes the global file win
    except OSError:
        return global_cfg
    if stat.S_ISREG(st.st_mode) and (
        st.st_size > 0 or (st.st_mode & 0o222 and not os.path.exists(global_cfg))
    ):
        return legacy
    return global_cfg


def get_global_config_path() -> Path:
    """Return the path to the global Claude config file.

    Returns the legacy ``<config_home>/.config.json`` if Claude Code would use
    it (see :func:`_pick_global_config`), else
    ``(CLAUDE_CONFIG_DIR || $HOME)/.claude.json``.
    """
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(env) if env else Path.home()
    return _pick_global_config(
        get_claude_config_home() / ".config.json", base / ".claude.json"
    )


def get_default_claude_config_home() -> Path:
    """Return the *default* profile's config home, ignoring ``CLAUDE_CONFIG_DIR``.

    ``_read_capture_credentials`` has to tell an env var that names the default
    profile from one that names another, since only the former's credential is
    the active store's.
    """
    return Path.home() / ".claude"


def get_default_global_config_path() -> Path:
    """Return the global config path of the *default* profile.

    Same legacy fallback as :func:`get_global_config_path`, but deliberately
    ignores ``CLAUDE_CONFIG_DIR``: callers that mirror the user's real profile
    (session sharing) must not source from another session when invoked from
    inside one.
    """
    return _pick_global_config(
        get_default_claude_config_home() / ".config.json", Path.home() / ".claude.json"
    )


def get_credentials_path() -> Path:
    """Return the path to the Claude credentials file.

    Claude Code (2.1.322) keeps the file in its secure-storage directory:
    ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` when that is defined, where an empty
    value selects the default profile's ``~/.claude``, and the config home
    otherwise. Its Keychain item is named from the same variable (see
    ``credentials._active_oauth_keychain_services``), so the file and the item
    always belong to one profile.
    """
    secure_env = os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    if secure_env is None:
        return get_claude_config_home() / ".credentials.json"
    secure_home = Path(secure_env) if secure_env else get_default_claude_config_home()
    return secure_home / ".credentials.json"


def get_legacy_backup_root() -> Path:
    """Return the legacy (pre-XDG) backup root: ``~/.claude-swap-backup``."""
    return Path.home() / LEGACY_BACKUP_DIRNAME


def get_backup_root() -> Path:
    """Return the cswap backup root for the current platform.

    Linux/WSL: ``$XDG_DATA_HOME/claude-swap`` (default ``~/.local/share/claude-swap``).
    macOS/Windows/unknown: ``~/.claude-swap-backup`` (legacy layout).

    Per the XDG spec, ``$XDG_DATA_HOME`` is ignored when unset, empty, or
    non-absolute. A leading ``~`` is expanded so values like ``~/data`` set
    via systemd unit files or Dockerfiles (which don't get shell expansion)
    still work.
    """
    if Platform.detect() in (Platform.LINUX, Platform.WSL):
        xdg = os.environ.get("XDG_DATA_HOME", "")
        if xdg:
            xdg_path = Path(os.path.expanduser(xdg))
            if xdg_path.is_absolute():
                return xdg_path / "claude-swap"
        return Path.home() / ".local" / "share" / "claude-swap"
    return get_legacy_backup_root()


HISTORY_DIRNAME = "history"


def get_history_dir(backup_root: Path) -> Path:
    """Return the backup root's ``history/``: what cswap keeps that cannot be
    fetched or read again, the token ledger (``tokens.py``) and the usage
    readings (``usage_readings.py``). Unlike ``cache/``, it is not throwaway:
    the move from the legacy backup root carries it across
    (:func:`migrate_legacy_backup_dir`)."""
    return backup_root / HISTORY_DIRNAME


# A carry of history/ across filesystems (_carry_history) copies it under the
# first name in the legacy root, and sets the target's original aside under
# the second once the copy is complete.
_HISTORY_COPY_NAME = ".history.carrying"
_HISTORY_CARRIED_NAME = ".history.carried"

# Names that any prior cswap run may have created in the backup root without
# user data being present (logger output, update-check + usage cache, a
# history/ already carried). The migration treats a target containing only
# these as effectively empty, since wiping them loses no real state.
# HISTORY_DIRNAME is not one of them: the migration carries it across
# (_carry_history).
_THROWAWAY_NAMES = {"cache", _HISTORY_CARRIED_NAME}
_THROWAWAY_PREFIXES = ("claude-swap.log",)


def _target_has_meaningful_data(target: Path) -> bool:
    """Return True if target contains anything beyond throwaway artifacts
    and the ``history/`` that :func:`_carry_history` takes across."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    for entry in entries:
        if entry.name in _THROWAWAY_NAMES or entry.name == HISTORY_DIRNAME:
            continue
        if any(entry.name.startswith(p) for p in _THROWAWAY_PREFIXES):
            continue
        return True
    return False


def _history_holds_data(history: Path) -> bool:
    """Return True if ``history`` holds anything beyond the ``.<name>.lock``
    files that a run stopped before its first save leaves."""
    try:
        entries = list(history.iterdir())
    except FileNotFoundError:
        return False
    except NotADirectoryError:
        return True
    return any(not (e.name.startswith(".") and e.name.endswith(".lock")) for e in entries)


def _carry_history(target: Path, legacy: Path) -> None:
    """Move the target's ``history/`` into the legacy root, which the
    migration then moves to the target with it.

    A ``history/`` holding only lock files counts as absent on either side:
    the target's stays and is wiped with the throwaway artifacts, and the
    legacy root's is removed before the carry. Across filesystems the
    history is copied under a temporary name in the legacy root, renamed to
    ``history/`` once the copy is complete, and the target's original is
    then set aside to be wiped; a copy that a stopped run left unfinished is
    removed by the next (:func:`_remove_unfinished_copy`). A run stopped
    after the carry finds the history in the legacy root and only throwaway
    artifacts in the target, so the next run carries it on.

    Raises:
        MigrationError: when the legacy root's ``history/`` holds more than
            lock files too.
    """
    history = get_history_dir(target)
    if not _history_holds_data(history):
        return
    destination = get_history_dir(legacy)
    if os.path.lexists(destination):
        if _history_holds_data(destination):
            raise MigrationError(
                f"Both legacy ({legacy}) and new ({target}) backup paths hold token "
                f"and usage history ({HISTORY_DIRNAME}/). Refusing to merge or "
                f"overwrite: inspect both {HISTORY_DIRNAME}/ folders and move the "
                f"stale one aside before re-running."
            )
        _remove_lock_only_history(destination)
    try:
        os.rename(history, destination)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    copy = legacy / _HISTORY_COPY_NAME
    if os.path.islink(history):
        os.symlink(os.readlink(history), copy)
    else:
        os.mkdir(copy, 0o700)  # private while it fills, whatever the umask
        shutil.copytree(history, copy, symlinks=True, dirs_exist_ok=True)
    os.rename(copy, destination)
    os.rename(history, target / _HISTORY_CARRIED_NAME)


def _remove_lock_only_history(history: Path) -> None:
    """Remove a ``history/`` that holds nothing but lock files; for a link
    to one, the link alone."""
    if os.path.islink(history):
        os.unlink(history)
        return
    for entry in history.iterdir():
        entry.unlink()
    history.rmdir()


def _remove_unfinished_copy(legacy: Path) -> None:
    """Remove the copy of a ``history/`` that a carry across filesystems
    left unfinished in the legacy root; the target still holds the
    original (:func:`_carry_history`)."""
    copy = legacy / _HISTORY_COPY_NAME
    if os.path.islink(copy) or copy.is_file():
        copy.unlink()
    elif copy.exists():
        shutil.rmtree(copy)


def _wipe_throwaway_artifacts(target: Path) -> None:
    """Remove cache dir / log files / a lock-only history/ / a history/
    already carried, so shutil.move can land on target."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    target.rmdir()


def migration_flag_for(target: Path) -> Path:
    """The interrupted-migration flag for ``target``: a SIBLING of the
    backup root, not a child.

    Spell it here only -- this flag is what turns the collision refusal
    below into an rmtree of the destination, and a second copy drifts.
    """
    return target.parent / f".{target.name}.migrating"


def migrate_legacy_backup_dir(target: Path) -> bool:
    """Move the legacy backup directory to ``target`` if needed.

    Uses ``shutil.move`` (atomic ``rename`` on same FS; copy + unlink across
    FS) guarded by a ``<target>.migrating`` flag file. Touching the flag
    *before* the move and removing it *after* lets us tell an interrupted
    migration apart from a foreign collision on the next run:

    * Flag present, legacy still there → resume (discard any partial target
      and retry).
    * Flag present, legacy gone → previous run completed but didn't get to
      clean the flag; just unlink it.
    * No flag, both paths exist → genuine collision, refuse — *unless* the
      target only holds throwaway artifacts (cache/, log files) that any
      prior cswap run may have laid down before legacy reappeared (e.g.
      first run on a fresh box, then legacy synced in from another machine).
      In that case wipe the artifacts and migrate normally. A ``history/``
      beside them cannot be rebuilt: it moves into the legacy root first and
      arrives with it, unless the legacy root holds one too, which is a
      collision (:func:`_carry_history`). A copy of it that a stopped run
      left unfinished in the legacy root is removed first.

    Returns:
        True if the move ran in this call, False if it was a no-op.

    Raises:
        MigrationError: on a genuine collision, or when ``shutil.move`` fails.
    """
    legacy = get_legacy_backup_root()
    try:
        same_path = legacy.resolve() == target.resolve()
    except OSError:
        same_path = legacy == target
    if same_path:
        return False

    flag = migration_flag_for(target)

    if not legacy.exists():
        # Successful prior run that died before unlinking the flag.
        flag.unlink(missing_ok=True)
        return False

    try:
        _remove_unfinished_copy(legacy)
        if flag.exists():
            # Prior run was interrupted before completion. Discard any
            # (potentially partial) target and retry the move from legacy.
            if target.exists():
                shutil.rmtree(target)
        elif target.exists():
            if _target_has_meaningful_data(target):
                raise MigrationError(
                    f"Both legacy ({legacy}) and new ({target}) backup paths exist. "
                    f"Refusing to merge or overwrite — inspect both and remove the "
                    f"stale one manually before re-running."
                )
            _carry_history(target, legacy)
            _wipe_throwaway_artifacts(target)

        target.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
        shutil.move(legacy, target)
        flag.unlink()
    except OSError as exc:
        raise MigrationError(
            f"Migration of {legacy} → {target} failed: {exc}"
        ) from exc

    return True
