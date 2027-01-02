"""Local Codex profile metadata and homes, separate from Claude backups.

The configured backup parent is the trusted base. Managed paths below it must
not be links; on POSIX they must also be owned by this user and private. On
Windows, configure a user-private base: new directories inherit its ACLs.
Only registry metadata is read or written; profile home contents are opaque.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from claude_swap import paths
from claude_swap.exceptions import LockError
from claude_swap.fsutil import atomic_write_text, read_text_with_retry
from claude_swap.locking import FileLock

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_ID = re.compile(r"[a-f0-9]{32}")


class ProfileError(Exception):
    """A profile operation could not be completed."""


@dataclass(frozen=True)
class Profile:
    name: str
    home: Path
    enabled: bool
    active: bool
    archived: bool


@dataclass
class _Entry:
    id: str
    name: str
    enabled: bool
    archived: bool


def _name_key(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ProfileError(
            "Use 1–64 ASCII letters, digits, underscores or hyphens for a profile "
            "name, starting with a letter or digit."
        )
    return name.lower()


def _check_path(path: Path, *, directory: bool = False, missing_ok: bool = False) -> bool:
    """Check a managed path without following links, including junctions."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return False
        raise ProfileError(f"Missing Codex profile storage path: {path}") from None
    right_kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (
        not right_kind
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (not directory and info.st_nlink != 1)
    ):
        raise ProfileError(f"Unsafe Codex profile storage path: {path}")
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ProfileError(f"Codex profile storage path must be private: {path}")
    return True


def _ensure_dir(path: Path) -> None:
    if not _check_path(path, directory=True, missing_ok=True):
        path.mkdir(mode=0o700, exist_ok=True)
        _check_path(path, directory=True)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


@dataclass
class _Registry:
    index: Path
    homes: Path
    entries: dict[str, _Entry]
    active_id: str | None = None

    @classmethod
    def load(cls, root: Path) -> _Registry:
        index, homes = root / "registry.json", root / "homes"
        state = cls(index, homes, {})
        have_homes = _check_path(homes, directory=True, missing_ok=True)
        if not _check_path(index, missing_ok=True):
            if have_homes:
                raise ProfileError("Codex profile registry is missing; homes were kept.")
            return state

        try:
            raw = json.loads(read_text_with_retry(index), object_pairs_hook=_unique_keys)
            if (
                not isinstance(raw, dict)
                or raw.keys() != {"version", "active_id", "profiles"}
                or type(raw["version"]) is not int
                or raw["version"] != 1
                or not isinstance(raw["profiles"], list)
            ):
                raise ValueError
            ids: set[str] = set()
            for item in raw["profiles"]:
                if not isinstance(item, dict) or item.keys() != {
                    "id", "name", "enabled", "archived",
                }:
                    raise ValueError
                entry = _Entry(**item)
                key = _name_key(entry.name)
                if (
                    key in state.entries
                    or not isinstance(entry.id, str)
                    or not _ID.fullmatch(entry.id)
                    or entry.id in ids
                    or type(entry.enabled) is not bool
                    or type(entry.archived) is not bool
                    or (entry.archived and entry.enabled)
                ):
                    raise ValueError
                ids.add(entry.id)
                state.entries[key] = entry
            active_id = raw["active_id"]
            if active_id is not None and (
                not isinstance(active_id, str)
                or not any(e.id == active_id and e.enabled for e in state.entries.values())
            ):
                raise ValueError
            state.active_id = active_id
        except (ValueError, ProfileError, RecursionError):
            raise ProfileError("Codex profile registry is corrupt or unsupported.") from None

        if state.entries and not have_homes:
            raise ProfileError("Codex profile homes directory is missing.")
        for entry in state.entries.values():
            _check_path(homes / entry.id, directory=True)
        return state

    def save(self) -> None:
        data = {
            "version": 1,
            "active_id": self.active_id,
            "profiles": [asdict(entry) for entry in self.entries.values()],
        }
        atomic_write_text(self.index, json.dumps(data, indent=2) + "\n", follow_symlinks=False)

    def snapshot(self, entry: _Entry) -> Profile:
        return Profile(
            name=entry.name,
            home=self.homes / entry.id,
            enabled=entry.enabled,
            active=entry.id == self.active_id,
            archived=entry.archived,
        )

    def lookup(self, name: str) -> _Entry:
        entry = self.entries.get(_name_key(name))
        if entry is None:
            raise ProfileError(f"Unknown Codex profile: {name}")
        return entry

    def available(self, name: str) -> _Entry:
        entry = self.lookup(name)
        if entry.archived or not entry.enabled:
            raise ProfileError(f"Codex profile is {'archived' if entry.archived else 'disabled'}: {entry.name}")
        return entry


@contextmanager
def _locked_registry() -> Iterator[_Registry]:
    try:
        backup = paths.get_backup_root()
        base = backup.parent.resolve()
        base.mkdir(parents=True, exist_ok=True)
        root = base / f"{backup.name}-codex-profiles"
        _ensure_dir(root)
        lock = root / ".lock"
        # FileLock opens in write mode. Reserve a private file and reject links
        # before letting it open the path. Only this user can alter the root.
        try:
            lock.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        _check_path(lock)
        with FileLock(lock):
            yield _Registry.load(root)
    except (OSError, LockError) as exc:
        raise ProfileError(f"Could not access Codex profile storage: {exc}") from exc


def create(name: str) -> Profile:
    """Create an enabled profile; select it only if it is the first."""
    key = _name_key(name)
    with _locked_registry() as state:
        if key in state.entries:
            raise ProfileError(f"Codex profile name is already reserved: {name}")
        if not _check_path(state.homes, directory=True, missing_ok=True):
            # Establish an empty registry before allocating a home so that a
            # missing index can never silently reset a populated store.
            state.save()
            _ensure_dir(state.homes)
        for _ in range(10):
            entry_id = uuid4().hex
            try:
                (state.homes / entry_id).mkdir(mode=0o700)
            except FileExistsError:
                continue  # Never adopt an existing home, even if unregistered.
            break
        else:
            raise ProfileError("Could not allocate a unique Codex profile home.")
        entry = _Entry(entry_id, name, enabled=True, archived=False)
        if not state.entries:
            state.active_id = entry_id
        state.entries[key] = entry
        # If publication fails, keep the newly allocated home unregistered.
        state.save()
        return state.snapshot(entry)


def profiles(include_archived: bool = False) -> list[Profile]:
    """List registered profiles in creation order, excluding archives by default."""
    with _locked_registry() as state:
        return [
            state.snapshot(entry) for entry in state.entries.values()
            if include_archived or not entry.archived
        ]


def resolve(name: str | None = None) -> Profile:
    """Resolve an enabled, unarchived profile, defaulting to the selection."""
    with _locked_registry() as state:
        if name is None:
            for entry in state.entries.values():
                if entry.id == state.active_id:
                    return state.snapshot(entry)
            raise ProfileError("No active Codex profile. Select one first.")
        return state.snapshot(state.available(name))


def switch(name: str, *, expected_home: Path | None = None) -> Profile:
    """Select an enabled, unarchived profile without touching its home."""
    with _locked_registry() as state:
        entry = state.available(name)
        if expected_home is not None and state.homes / entry.id != expected_home:
            raise ProfileError("This profile changed. Refresh and try again.")
        state.active_id = entry.id
        state.save()
        return state.snapshot(entry)


def rename(name: str, new: str) -> Profile:
    """Rename a non-archived profile without moving its home."""
    key = _name_key(new)
    with _locked_registry() as state:
        entry = state.lookup(name)
        if entry.archived:
            raise ProfileError(f"Restore this Codex profile before renaming it: {entry.name}")
        if key in state.entries and state.entries[key] is not entry:
            raise ProfileError(f"Codex profile name is already reserved: {new}")
        old_key = _name_key(entry.name)
        entry.name = new
        state.entries = {key if k == old_key else k: e for k, e in state.entries.items()}
        state.save()
        return state.snapshot(entry)


def set_enabled(name: str, enabled: bool, *, expected_home: Path | None = None) -> Profile:
    """Enable or disable a non-archived profile; disabling clears its selection."""
    if type(enabled) is not bool:
        raise ProfileError("Enabled must be a boolean.")
    with _locked_registry() as state:
        entry = state.lookup(name)
        if entry.archived:
            raise ProfileError(f"Restore this Codex profile before changing it: {entry.name}")
        if expected_home is not None and state.homes / entry.id != expected_home:
            raise ProfileError("This profile changed. Refresh and try again.")
        entry.enabled = enabled
        if not enabled and state.active_id == entry.id:
            state.active_id = None
        state.save()
        return state.snapshot(entry)


def archive(name: str) -> Profile:
    """Hide and disable a profile while keeping its name and home reserved."""
    with _locked_registry() as state:
        entry = state.lookup(name)
        entry.archived = True
        entry.enabled = False
        if state.active_id == entry.id:
            state.active_id = None
        state.save()
        return state.snapshot(entry)


def restore(name: str) -> Profile:
    """Unarchive a profile, leaving it disabled until explicitly enabled."""
    with _locked_registry() as state:
        entry = state.lookup(name)
        if not entry.archived:
            raise ProfileError(f"Codex profile is not archived: {entry.name}")
        entry.archived = False
        state.save()
        return state.snapshot(entry)
