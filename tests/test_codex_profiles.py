"""Tests for the isolated Codex profile registry."""

from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import UUID

import pytest

from claude_swap import codex_profiles as registry, fsutil, paths
from claude_swap.codex_profiles import Profile, ProfileError


@pytest.fixture
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    backup = tmp_path.resolve() / "data" / "claude-backup"
    monkeypatch.setattr(paths, "get_backup_root", lambda: backup)
    return backup, backup.with_name("claude-backup-codex-profiles")


def test_create_isolates_homes_and_selects_only_the_first(storage, monkeypatch):
    backup, root = storage
    default_home = backup.parent / "default-codex"
    default_home.mkdir(parents=True)
    default_auth = default_home / "auth.json"
    default_auth.write_text("fixture: default Codex login", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(default_home))

    assert registry.profiles() == []
    with pytest.raises(ProfileError, match="No active"):
        registry.resolve()
    first = registry.create("Work_42")
    second = registry.create("Personal-1")

    assert first == Profile("Work_42", first.home, True, True, False)
    assert second == Profile("Personal-1", second.home, True, False, False)
    assert first.home.parent == second.home.parent == root / "homes"
    assert first.home != second.home
    for profile in (first, second):
        assert UUID(hex=profile.home.name).version == 4
        assert list(profile.home.iterdir()) == []
    assert registry.resolve() == registry.resolve("wORK_42") == first
    assert registry.profiles() == [first, second]
    assert not backup.exists()
    assert default_auth.read_text(encoding="utf-8") == "fixture: default Codex login"
    if os.name == "posix":
        for folder in (root, root / "homes", first.home, second.home):
            assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        for file in (root / ".lock", root / "registry.json"):
            assert stat.S_IMODE(file.stat().st_mode) == 0o600


@pytest.mark.parametrize("name", ["", "../work", "team/work", "a\\b", ".", "a b", "élan", "work\n", "a" * 65])
def test_rejects_unsafe_names_before_creating_storage(storage, name):
    _, root = storage
    with pytest.raises(ProfileError, match="ASCII"):
        registry.create(name)
    assert not root.exists()


def test_rename_is_case_insensitive_and_preserves_home_and_selection(storage):
    first = registry.create("Work")
    second = registry.create("Personal")
    with pytest.raises(ProfileError, match="already reserved"):
        registry.create("wORk")
    with pytest.raises(ProfileError, match="already reserved"):
        registry.rename("personal", "WORK")

    assert registry.rename("work", "WORK") == Profile("WORK", first.home, True, True, False)
    renamed = registry.rename("WORK", "Office")
    assert renamed == Profile("Office", first.home, True, True, False)
    assert registry.resolve() == renamed
    assert registry.profiles() == [renamed, second]
    with pytest.raises(ProfileError, match="Unknown"):
        registry.resolve("work")


def test_disable_clears_selection_and_enabling_does_not_select(storage):
    first = registry.create("Work")
    second = registry.create("Personal")
    assert registry.switch("PERSONAL") == Profile("Personal", second.home, True, True, False)
    assert not registry.resolve("work").active
    assert registry.set_enabled("work", False) == Profile("Work", first.home, False, False, False)
    assert registry.resolve().name == "Personal"
    assert registry.set_enabled("personal", False) == Profile("Personal", second.home, False, False, False)
    with pytest.raises(ProfileError, match="No active"):
        registry.resolve()
    with pytest.raises(ProfileError, match="disabled"):
        registry.resolve("personal")
    with pytest.raises(ProfileError, match="disabled"):
        registry.switch("work")
    assert not registry.create("Travel").active
    assert not registry.set_enabled("personal", True).active
    assert registry.switch("personal").active


def test_archive_reserves_name_and_restore_is_disabled_without_touching_home(storage):
    first = registry.create("Work")
    registry.create("Personal")
    auth = first.home / "auth.json"
    auth.write_text("fixture: managed Codex login", encoding="utf-8")
    auth_before = auth.stat().st_mtime_ns

    archived = registry.archive("WORK")
    assert archived == Profile("Work", first.home, False, False, True)
    assert registry.archive("work") == archived
    assert [p.name for p in registry.profiles()] == ["Personal"]
    assert registry.profiles(include_archived=True)[0] == archived
    with pytest.raises(ProfileError, match="No active"):
        registry.resolve()
    for operation in (registry.resolve, registry.switch):
        with pytest.raises(ProfileError, match="archived"):
            operation("work")
    with pytest.raises(ProfileError, match="already reserved"):
        registry.create("work")
    with pytest.raises(ProfileError, match="already reserved"):
        registry.rename("personal", "work")
    with pytest.raises(ProfileError, match="Restore"):
        registry.rename("work", "NewName")
    with pytest.raises(ProfileError, match="Restore"):
        registry.set_enabled("work", True)
    assert registry.restore("work") == Profile("Work", first.home, False, False, False)
    with pytest.raises(ProfileError, match="not archived"):
        registry.restore("work")
    with pytest.raises(ProfileError, match="disabled"):
        registry.resolve("work")
    assert not registry.set_enabled("work", True).active
    assert registry.switch("work").home == first.home
    assert auth.read_text(encoding="utf-8") == "fixture: managed Codex login"
    assert auth.stat().st_mtime_ns == auth_before


@pytest.mark.parametrize("problem", [
    "broken JSON", "invalid UTF-8", "duplicate key", "version", "duplicate name",
    "duplicate home", "escape", "unknown active", "disabled active", "enabled archive",
    "wrong flag type",
])
def test_corrupt_index_fails_closed(storage, problem):
    _, root = storage
    first = registry.create("Work")
    index = root / "registry.json"
    data = json.loads(index.read_text(encoding="utf-8"))
    entry = data["profiles"][0]
    if problem == "version":
        data["version"] = 2
    elif problem == "duplicate name":
        data["profiles"].append({**entry, "id": "1" * 32, "name": "wORK"})
    elif problem == "duplicate home":
        data["profiles"].append({**entry, "name": "Other"})
    elif problem == "escape":
        entry["id"] = "../outside"
    elif problem == "unknown active":
        data["active_id"] = "1" * 32
    elif problem == "disabled active":
        entry["enabled"] = False
    elif problem == "enabled archive":
        entry["archived"] = True
    elif problem == "wrong flag type":
        entry["enabled"] = 1
    payload = json.dumps(data).encode("utf-8")
    if problem == "broken JSON":
        payload = b"{not a registry"
    elif problem == "duplicate key":
        payload = b'{"version":2,' + payload[1:]
    elif problem == "invalid UTF-8":
        payload = b"\xff"
    index.write_bytes(payload)

    with pytest.raises(ProfileError, match="corrupt or unsupported"):
        registry.profiles()
    with pytest.raises(ProfileError, match="corrupt or unsupported"):
        registry.create("Other")
    assert index.read_bytes() == payload
    assert list(first.home.parent.iterdir()) == [first.home]


def test_missing_registry_does_not_reset_homes(storage):
    _, root = storage
    profile = registry.create("Work")
    (root / "registry.json").unlink()
    with pytest.raises(ProfileError, match="registry is missing"):
        registry.create("Work")
    assert profile.home.is_dir()
    assert not (root / "registry.json").exists()


def test_missing_home_is_not_recreated(storage):
    profile = registry.create("Work")
    profile.home.rmdir()
    with pytest.raises(ProfileError, match="Missing Codex profile storage path"):
        registry.resolve()
    assert not profile.home.exists()


def _symlink(link: Path, target: Path, *, directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is not supported in this test environment")


@pytest.mark.parametrize("component", ["root", "homes", "home", "index", "lock", "dangling index"])
def test_rejects_symlinks_at_every_managed_level(storage, component):
    backup, root = storage
    profile = registry.create("Work")
    link = {
        "root": root,
        "homes": root / "homes",
        "home": profile.home,
        "index": root / "registry.json",
        "lock": root / ".lock",
        "dangling index": root / "registry.json",
    }[component]
    directory = component in {"root", "homes", "home"}
    target = backup.parent / "outside"
    if component == "dangling index":
        link.unlink()
    else:
        # Keep the original metadata at the target so a followed link would work.
        link.rename(target)
    _symlink(link, target, directory=directory)
    if component == "lock":
        target.write_text("fixture: outside lock sentinel", encoding="utf-8")

    with pytest.raises(ProfileError, match="Unsafe"):
        registry.create("Other")
    assert link.is_symlink()
    if component == "lock":
        assert target.read_text(encoding="utf-8") == "fixture: outside lock sentinel"
    if component == "dangling index":
        assert not target.exists()


def test_rejects_hard_linked_lock_without_truncating_target(storage):
    backup, root = storage
    registry.profiles()
    outside = backup.parent / "outside"
    outside.write_text("fixture: outside hard-link sentinel", encoding="utf-8")
    lock = root / ".lock"
    lock.unlink()
    try:
        os.link(outside, lock)
    except (OSError, NotImplementedError):
        pytest.skip("Hard links are not supported in this test environment")
    with pytest.raises(ProfileError, match="Unsafe"):
        registry.profiles()
    assert outside.read_text(encoding="utf-8") == "fixture: outside hard-link sentinel"


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_rejects_non_private_root(storage):
    _, root = storage
    registry.profiles()
    root.chmod(0o755)
    with pytest.raises(ProfileError, match="must be private"):
        registry.create("Work")


def test_replace_failure_keeps_index_and_never_removes_homes(storage, monkeypatch):
    _, root = storage
    index = root / "registry.json"
    original_replace = fsutil.replace_with_retry

    def fail_publish(source, destination):
        homes = root / "homes"
        if destination == index and homes.is_dir() and any(homes.iterdir()):
            raise OSError("fixture: registry publishing failed")
        original_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(fsutil, "replace_with_retry", fail_publish)
        with pytest.raises(ProfileError, match="publishing failed"):
            registry.create("Work")

    orphan, = (root / "homes").iterdir()
    assert registry.profiles() == []
    assert not list(root.glob("*.tmp"))
    first = registry.create("Work")
    assert orphan.is_dir()
    assert first.home != orphan
    assert first.active


def test_serializes_creates_and_rejects_concurrent_duplicate_names(storage):
    names = ["Work", "wORK", "Personal", "Travel"]
    start = Barrier(len(names))

    def create_after_barrier(name):
        start.wait(timeout=10)
        try:
            return registry.create(name)
        except ProfileError as exc:
            assert "already reserved" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=len(names)) as workers:
        results = list(workers.map(create_after_barrier, names))
    registered = registry.profiles()
    assert set(registered) == {p for p in results if p is not None}
    assert {p.name.lower() for p in registered} == {"work", "personal", "travel"}
    assert len({p.home for p in registered}) == 3
    assert sum(p.active for p in registered) == 1


def test_renamed_profile_cannot_be_retargeted_by_stale_views(storage):
    original = registry.create("work")
    registry.rename("work", "new")
    replacement = registry.create("work")
    with pytest.raises(ProfileError, match="changed"):
        registry.switch("work", expected_home=original.home)
    with pytest.raises(ProfileError, match="changed"):
        registry.set_enabled("work", False, expected_home=original.home)
    assert registry.resolve().home == original.home
    assert registry.resolve("work") == replacement
