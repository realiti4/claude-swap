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

import os
import shutil
import stat
from pathlib import Path

from claude_swap.exceptions import MigrationError
from claude_swap.locking import FileLock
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


# Names that any prior cswap run may have created in the backup root without
# user data being present (logger output, update-check + usage cache). The
# migration treats a target containing only these as effectively empty, since
# wiping them loses no real state.
_THROWAWAY_NAMES = {"cache"}
_THROWAWAY_PREFIXES = ("claude-swap.log",)


def _target_has_meaningful_data(target: Path) -> bool:
    """Return True if target contains anything beyond throwaway artifacts."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    for entry in entries:
        if entry.name in _THROWAWAY_NAMES:
            continue
        if any(entry.name.startswith(p) for p in _THROWAWAY_PREFIXES):
            continue
        return True
    return False


def _wipe_throwaway_artifacts(target: Path) -> None:
    """Remove cache dir / log files so the move can land on target."""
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
    below into a copy over the destination, and a second copy drifts.
    """
    return target.parent / f".{target.name}.migrating"


def migrate_legacy_backup_dir(target: Path) -> bool:
    """Move the legacy backup directory to ``target`` if needed.

    A real folder goes through ``shutil.move`` (atomic ``rename`` on same FS;
    copy + unlink across FS). A linked one is replaced by a link at ``target``
    to what it points to; the old link stays when ``target`` is inside that
    folder. Both are guarded by a ``<target>.migrating`` flag file: touching
    the flag *before* the move and removing it *after* lets us tell an
    interrupted migration apart from a foreign collision on the next run:

    * Flag present, legacy still there → resume (copy what legacy still has
      over the target, then delete legacy, or only the link if it is one).
    * Flag present, legacy gone or the same folder as the target → nothing is
      left to move; a previous run didn't get to clean the flag, so unlink it.
    * No flag, both paths exist → genuine collision, refuse — *unless* the
      target only holds throwaway artifacts (cache/, log files) that any
      prior cswap run may have laid down before legacy reappeared (e.g.
      first run on a fresh box, then legacy synced in from another machine).
      In that case wipe the artifacts and migrate normally.

    A lock on a ``.lock`` sibling of the target lets one process at a time
    judge these states and move the folder.

    Returns:
        True if the move ran in this call, False if it was a no-op.

    Raises:
        MigrationError: on a genuine collision, when ``target`` is inside the
            old folder, or when the move or its resume fails.
        LockError: when another process keeps the lock for too long, or the
            file system cannot lock.
    """
    legacy = get_legacy_backup_root()
    try:
        same_path = legacy.resolve() == target.resolve()
    except OSError:
        same_path = legacy == target
    flag = migration_flag_for(target)

    if same_path or not legacy.exists():
        # Nothing to move. A run that died may have left the flag. Looked up
        # first: a read-only file system refuses the unlink of an absent file.
        # Another start may remove the flag in between.
        if flag.exists():
            flag.unlink(missing_ok=True)
        return False

    inside_legacy = (
        f"The new backup path ({target}) is inside the old one ({legacy}), "
        f"so the folder cannot be moved there. Set XDG_DATA_HOME to a "
        f"folder outside {legacy} and re-run."
    )
    try:
        # shutil.move can miss this through a link, then delete both folders.
        # Refused before the lock, whose file would lie inside the old folder.
        # A linked old folder is not copied: a new link to what it points to is
        # made, which is safe. The link is read first, since another start may
        # move it at any moment.
        if not legacy.is_symlink() and legacy.resolve() in target.resolve().parents:
            raise MigrationError(inside_legacy)
        with FileLock(flag.with_suffix(".lock")):
            # Another start may have moved the folder since it was seen, or
            # stopped in a move of a link with both paths on the same folder.
            if not legacy.exists() or (target.exists() and legacy.samefile(target)):
                flag.unlink(missing_ok=True)
                return False
            if flag.exists():
                # Prior run was interrupted, in the copy or in the delete: a file
                # may be whole only in the target, so never delete the target.
                if target.exists():
                    # Only a linked old folder gets here with the target inside.
                    if legacy.resolve() in target.resolve().parents:
                        raise MigrationError(inside_legacy)
                    # copytree replaces neither a symlink nor a read-only file.
                    for path in legacy.rglob("*"):
                        if path.is_symlink() or not path.is_dir():
                            (target / path.relative_to(legacy)).unlink(missing_ok=True)
                    shutil.copytree(legacy, target, symlinks=True, dirs_exist_ok=True)
                    if legacy.is_symlink():
                        legacy.unlink()  # what it points to stays
                    else:
                        shutil.rmtree(legacy)
                    flag.unlink(missing_ok=True)
                    return True
            elif target.exists():
                if _target_has_meaningful_data(target):
                    raise MigrationError(
                        f"Both legacy ({legacy}) and new ({target}) backup paths exist. "
                        f"Refusing to merge or overwrite — inspect both and remove the "
                        f"stale one manually before re-running."
                    )
                _wipe_throwaway_artifacts(target)

            flag.touch()
            if legacy.is_symlink():
                # shutil.move keeps a link's text, and a relative one leads
                # elsewhere from the target. The new link is made before the old
                # one is removed, so a stop keeps the logins at one of them.
                if target.is_symlink() and not target.exists():
                    target.unlink()  # a stopped move left a link to nowhere
                # A target inside the folder may run through the old link, so that
                # link stays: both paths end on one folder. Asked before the new
                # link, which makes the target resolve to the folder itself.
                keep_legacy = legacy.resolve() in target.resolve().parents
                os.symlink(legacy.parent / os.readlink(legacy), target)
                if not keep_legacy:
                    legacy.unlink()
            else:
                shutil.move(legacy, target)
            flag.unlink(missing_ok=True)
    except OSError as exc:
        raise MigrationError(
            f"Migration of {legacy} → {target} failed: {exc}"
        ) from exc

    return True
