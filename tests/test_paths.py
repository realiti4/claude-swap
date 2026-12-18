"""Tests for claude_swap.paths resolver helpers.

These tests verify that cswap resolves Claude Code config/credential paths the
same way claude-code itself does. If these drift from claude-code's behavior,
cswap will read the wrong files and misattribute accounts (see issue #16).
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import paths, tokens, usage_readings
from claude_swap.exceptions import MigrationError
from claude_swap.models import Platform
from claude_swap.paths import (
    LEGACY_BACKUP_DIRNAME,
    get_backup_root,
    get_claude_config_home,
    get_claude_settings_path,
    get_credentials_path,
    get_default_global_config_path,
    get_global_config_path,
    get_legacy_backup_root,
    migrate_legacy_backup_dir,
    migration_flag_for,
)


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Temp HOME with CLAUDE_CONFIG_DIR unset."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    with patch("pathlib.Path.home", return_value=home):
        yield home


def _fill_history(root: Path, home: Path) -> dict[str, bytes]:
    """Fill ``root``'s history/ as a first run does, with a token ledger read
    from a made-up transcript and one usage reading, and return its files."""
    project = home / ".claude" / "projects" / "-home-x-app"
    project.mkdir(parents=True, exist_ok=True)
    sent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    reply = {"type": "assistant", "timestamp": sent, "message": {
        "id": "m1", "model": "claude-opus-5-5", "usage": {"input_tokens": 5, "output_tokens": 1}}}
    (project / "s.jsonl").write_text(json.dumps(reply) + "\n")
    assert tokens.Ledger(root, config_dir=home / ".claude").refresh(tokens.Roster({}), force=True)
    now = time.time()
    reading = usage_readings.Reading("1", "user@example.com", "", {"five_hour": {"pct": 1.0}}, now)
    assert usage_readings.record(root, [reading], now) == 1
    return _history_files(root)


def _history_files(root: Path) -> dict[str, bytes]:
    """The bytes of each file in ``root``'s history/ by name; empty without one."""
    history = root / "history"
    if not history.exists():
        return {}
    return {path.name: path.read_bytes() for path in history.iterdir()}


def _two_filesystems(monkeypatch: pytest.MonkeyPatch, *roots: Path) -> None:
    """Make ``os.rename`` refuse to move anything from one of ``roots`` to
    another, as across filesystems (EXDEV); ``shutil.move`` then copies."""
    rename = os.rename

    def root_of(path) -> Path | None:
        path = Path(path)
        return next((root for root in roots if root == path or root in path.parents), None)

    def cross_device_rename(src, dst, *args, **kwargs):
        if root_of(src) != root_of(dst):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", cross_device_rename)


def _copying_history_with(monkeypatch: pytest.MonkeyPatch, history: Path, copy_function) -> None:
    """Make a copy of ``history`` copy each file through ``copy_function``,
    which ``shutil.copytree`` calls on every platform. On Windows,
    ``shutil.copy2`` of Python 3.12 and later copies through
    ``_winapi.CopyFile2`` and calls ``shutil.copyfile`` only when that
    refuses the file."""
    copytree = shutil.copytree

    def copytree_through(src, dst, *args, **kwargs):
        if Path(src) == history:
            kwargs["copy_function"] = copy_function
        return copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", copytree_through)


class TestGetClaudeConfigHome:
    def test_default_is_dot_claude_in_home(self, isolated_home: Path):
        assert get_claude_config_home() == isolated_home / ".claude"

    def test_respects_env_var(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        custom = tmp_path / "custom-claude"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
        assert get_claude_config_home() == custom


class TestGetClaudeSettingsPath:
    def test_default_is_settings_json_in_dot_claude(self, isolated_home: Path):
        assert get_claude_settings_path() == isolated_home / ".claude" / "settings.json"

    def test_respects_claude_config_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        custom = tmp_path / "custom-claude"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
        assert get_claude_settings_path() == custom / "settings.json"


class TestGetGlobalConfigPath:
    def test_default_returns_homedir_claude_json(self, isolated_home: Path):
        """Without CCD, claude-code writes .claude.json at $HOME, not inside .claude/."""
        assert get_global_config_path() == isolated_home / ".claude.json"

    def test_ccd_set_returns_ccd_claude_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        custom = tmp_path / "ccd"
        custom.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
        assert get_global_config_path() == custom / ".claude.json"

    def test_legacy_config_json_takes_precedence(self, isolated_home: Path):
        """If ~/.claude/.config.json exists, claude-code uses that (legacy)."""
        config_home = isolated_home / ".claude"
        config_home.mkdir(exist_ok=True)
        legacy = config_home / ".config.json"
        legacy.write_text("{}")
        assert get_global_config_path() == legacy

    def test_legacy_config_json_in_ccd_takes_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        custom = tmp_path / "ccd"
        custom.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
        legacy = custom / ".config.json"
        legacy.write_text("{}")
        assert get_global_config_path() == legacy


@pytest.mark.parametrize(
    "resolver", [get_global_config_path, get_default_global_config_path]
)
@pytest.mark.parametrize(
    "legacy_kind, global_present, expect_legacy",
    [
        ("absent", False, False),
        ("empty", True, False),
        ("empty", False, True),
        ("empty_readonly", False, False),
        ("nonempty", True, True),
        ("directory", False, False),
    ],
)
def test_legacy_config_rule_matches_claude_code_2_1_299(
    isolated_home: Path, resolver, legacy_kind, global_present, expect_legacy
):
    """An empty .config.json only wins while it is writable and .claude.json is absent."""
    legacy = isolated_home / ".claude" / ".config.json"
    legacy.parent.mkdir()
    if legacy_kind == "directory":
        legacy.mkdir()
    elif legacy_kind != "absent":
        legacy.write_text("{}" if legacy_kind == "nonempty" else "")
        if legacy_kind == "empty_readonly":
            legacy.chmod(0o444)
    global_cfg = isolated_home / ".claude.json"
    if global_present:
        global_cfg.write_text("{}")
    assert resolver() == (legacy if expect_legacy else global_cfg)


class TestGetCredentialsPath:
    def test_default_inside_dot_claude(self, isolated_home: Path):
        assert get_credentials_path() == isolated_home / ".claude" / ".credentials.json"

    def test_respects_ccd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        custom = tmp_path / "ccd"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
        assert get_credentials_path() == custom / ".credentials.json"

    def test_follows_a_defined_secure_storage_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Claude Code 2.1.322 reads the file from the secure-storage directory,
        which the override names ahead of ``CLAUDE_CONFIG_DIR``."""
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "ccd"))
        secure = tmp_path / "secure"
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(secure))
        assert get_credentials_path() == secure / ".credentials.json"

    def test_an_empty_secure_storage_override_selects_the_default_home(
        self, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "ccd"))
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "")
        assert get_credentials_path() == isolated_home / ".claude" / ".credentials.json"


class TestGetBackupRoot:
    """Linux/WSL: XDG-aware path. Other platforms: legacy ~/.claude-swap-backup."""

    def test_linux_default_is_xdg_data_home(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        assert get_backup_root() == isolated_home / ".local" / "share" / "claude-swap"

    def test_linux_respects_xdg_data_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        custom = tmp_path / "xdg"
        monkeypatch.setenv("XDG_DATA_HOME", str(custom))
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        assert get_backup_root() == custom / "claude-swap"

    def test_linux_ignores_empty_xdg_data_home(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("XDG_DATA_HOME", "")
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        assert get_backup_root() == isolated_home / ".local" / "share" / "claude-swap"

    def test_linux_ignores_relative_xdg_data_home(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # Per the XDG spec, relative paths must be ignored.
        monkeypatch.setenv("XDG_DATA_HOME", "relative/path")
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        assert get_backup_root() == isolated_home / ".local" / "share" / "claude-swap"

    def test_linux_expands_tilde_in_xdg_data_home(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # systemd unit files / Dockerfiles set env vars without shell
        # expansion, so a literal ``~/foo`` must still resolve correctly.
        monkeypatch.setenv("XDG_DATA_HOME", "~/custom-data")
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        assert get_backup_root() == isolated_home / "custom-data" / "claude-swap"

    def test_wsl_uses_xdg_layout(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.WSL))
        assert get_backup_root() == isolated_home / ".local" / "share" / "claude-swap"

    def test_macos_uses_legacy_layout(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.MACOS))
        assert get_backup_root() == isolated_home / LEGACY_BACKUP_DIRNAME

    def test_windows_uses_legacy_layout(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.WINDOWS))
        assert get_backup_root() == isolated_home / LEGACY_BACKUP_DIRNAME

    def test_legacy_helper_returns_home_dot_claude_swap_backup(
        self, isolated_home: Path
    ):
        assert get_legacy_backup_root() == isolated_home / LEGACY_BACKUP_DIRNAME


class TestMigrateLegacyBackupDir:
    def test_no_legacy_is_noop(self, isolated_home: Path):
        target = isolated_home / ".local" / "share" / "claude-swap"
        assert migrate_legacy_backup_dir(target) is False
        assert not target.exists()

    def test_target_equals_legacy_is_noop(self, isolated_home: Path):
        # macOS/Windows: backup_root == legacy. Migration must not touch it.
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "marker").write_text("keep me")
        assert migrate_legacy_backup_dir(legacy) is False
        assert (legacy / "marker").read_text() == "keep me"

    def test_moves_legacy_to_target(self, isolated_home: Path):
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"k": 1}')
        nested = legacy / "configs"
        nested.mkdir()
        (nested / "x.json").write_text("{}")

        target = isolated_home / ".local" / "share" / "claude-swap"
        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"k": 1}'
        assert (target / "configs" / "x.json").read_text() == "{}"

    def test_collision_raises_migration_error(self, isolated_home: Path):
        """Both paths exist → refuse to merge or overwrite."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')

        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        (target / "sequence.json").write_text('{"src": "target"}')

        with pytest.raises(MigrationError, match="Refusing to merge"):
            migrate_legacy_backup_dir(target)
        # Neither path is touched on collision.
        assert (legacy / "sequence.json").read_text() == '{"src": "legacy"}'
        assert (target / "sequence.json").read_text() == '{"src": "target"}'

    def test_target_with_only_throwaway_artifacts_is_wiped(self, isolated_home: Path):
        """Run-1 created cache/log in target; legacy appears later → migrate anyway.

        Regression: pre-fix this raised "Both legacy and new exist" because
        any prior cswap invocation laid down cache/ + claude-swap.log in the
        XDG path even when no real data was present.
        """
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')

        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "cache" / "update_check.json").write_text("{}")
        (target / "claude-swap.log").write_text("noise")
        (target / "claude-swap.log.1").write_text("rotated")

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        # Throwaway artifacts were replaced by legacy contents.
        assert not (target / "cache").exists()
        assert not (target / "claude-swap.log").exists()

    def test_target_with_real_data_alongside_artifacts_still_collides(
        self, isolated_home: Path
    ):
        """Cache/log next to real data → still a collision, must refuse."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')

        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        (target / "sequence.json").write_text('{"src": "target"}')

        with pytest.raises(MigrationError, match="Refusing to merge"):
            migrate_legacy_backup_dir(target)
        assert (legacy / "sequence.json").read_text() == '{"src": "legacy"}'
        assert (target / "sequence.json").read_text() == '{"src": "target"}'

    def test_target_history_is_carried_across_when_the_legacy_has_none(
        self, isolated_home: Path
    ):
        """A first run on a fresh box may write the token and usage history
        before the legacy root is synced in. That history cannot be rebuilt,
        so the move keeps it while the cache and the log go."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')

        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "cache" / "update_check.json").write_text("{}")
        (target / "claude-swap.log").write_text("noise")
        saved = _fill_history(target, isolated_home)

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        assert _history_files(target) == saved
        assert not (target / "cache").exists()
        assert not (target / "claude-swap.log").exists()
        if os.name != "nt":
            assert (target / "history").stat().st_mode & 0o777 == 0o700
            assert (target / "history" / "tokens.json").stat().st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("locks_in, history_in", [
        ("target", None), ("target", "legacy"), ("legacy", "target"),
    ], ids=["in-the-target-alone", "in-the-target-beside-a-legacy-history",
            "in-the-legacy-root-beside-a-target-history"])
    def test_a_history_holding_only_lock_files_counts_as_absent(
        self, isolated_home: Path, locks_in: str, history_in: str | None
    ):
        """A first run stopped before its first save leaves only a lock, in
        the target or, synced from a Mac, in the legacy root."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        root = {"target": target, "legacy": legacy}
        (root[locks_in] / "history").mkdir()
        (root[locks_in] / "history" / ".tokens.lock").write_text("")
        (root[locks_in] / "history" / ".usage-readings.lock").write_text("")
        if history_in == "legacy":
            (legacy / "history").mkdir()
            (legacy / "history" / "tokens.json").write_text('{"src": "legacy"}')
        kept = {"tokens.json": b'{"src": "legacy"}'} if history_in == "legacy" else {}
        if history_in == "target":
            kept = _fill_history(target, isolated_home)

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        assert _history_files(target) == kept

    def test_both_roots_holding_history_collide(self, isolated_home: Path):
        """Two histories are not merged: neither is touched, and the error
        names the folder."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        (legacy / "history").mkdir(parents=True)
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        (legacy / "history" / "tokens.json").write_text('{"src": "legacy"}')

        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        saved = _fill_history(target, isolated_home)

        with pytest.raises(MigrationError, match="Refusing to merge") as refused:
            migrate_legacy_backup_dir(target)
        assert "history/" in str(refused.value)
        assert _history_files(target) == saved and len(saved) == 5
        assert _history_files(legacy) == {"tokens.json": b'{"src": "legacy"}'}
        assert (legacy / "sequence.json").read_text() == '{"src": "legacy"}'
        assert (target / "claude-swap.log").read_text() == "noise"

    def test_a_failed_move_after_the_history_was_carried_loses_nothing(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The target's history goes into the legacy root before the move, so
        a move that fails leaves it there for the next run to bring."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        saved = _fill_history(target, isolated_home)
        move = shutil.move

        def failing_move(src, dst, *args, **kwargs):
            if Path(src) == legacy:
                raise PermissionError("simulated EACCES")
            return move(src, dst, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr("claude_swap.paths.shutil.move", failing_move)
            with pytest.raises(MigrationError, match="failed"):
                migrate_legacy_backup_dir(target)

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        assert _history_files(target) == saved

    def test_a_history_carried_across_filesystems_arrives_whole_and_private(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        saved = _fill_history(target, isolated_home)
        _two_filesystems(monkeypatch, target, legacy)

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert _history_files(target) == saved and len(saved) == 5
        assert sorted(path.name for path in target.iterdir()) == ["history", "sequence.json"]
        if os.name != "nt":
            assert (target / "history").stat().st_mode & 0o777 == 0o700
            assert (target / "history" / "tokens.json").stat().st_mode & 0o777 == 0o600

    def test_a_carry_across_filesystems_cut_short_leaves_no_history_behind_and_runs_again(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The copy becomes the legacy root's history/ only once complete, so
        a disk that fills mid-copy leaves the target's history whole and no
        second history/ to choose from; the next run removes the unfinished
        copy and carries the history again."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        saved = _fill_history(target, isolated_home)
        _two_filesystems(monkeypatch, target, legacy)
        copied: list[str] = []

        def full_after_one_file(src, dst, *args, **kwargs):
            if copied:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            copied.append(str(dst))
            return shutil.copy2(src, dst, *args, **kwargs)

        with monkeypatch.context() as full:
            _copying_history_with(full, target / "history", full_after_one_file)
            with pytest.raises(MigrationError, match="failed"):
                migrate_legacy_backup_dir(target)
        assert len(copied) == 1 and _history_files(target) == saved
        assert not (legacy / "history").exists()

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        assert _history_files(target) == saved
        assert sorted(path.name for path in target.iterdir()) == ["history", "sequence.json"]

    def test_a_carry_refused_on_one_filesystem_moves_nothing(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Only a move across filesystems is copied: any other refusal to
        rename history/ stops the run with nothing moved or wiped, and the
        next run carries it."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        saved = _fill_history(target, isolated_home)
        rename = os.rename

        def refused(src, dst, *args, **kwargs):
            if Path(src) == target / "history":
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
            return rename(src, dst, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(os, "rename", refused)
            with pytest.raises(MigrationError, match="failed"):
                migrate_legacy_backup_dir(target)
        assert _history_files(target) == saved
        assert sorted(path.name for path in legacy.iterdir()) == ["sequence.json"]
        assert (target / "claude-swap.log").read_text() == "noise"

        assert migrate_legacy_backup_dir(target) is True
        assert _history_files(target) == saved

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_a_copy_of_history_across_filesystems_is_private_while_it_fills(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        saved = _fill_history(target, isolated_home)
        _two_filesystems(monkeypatch, target, legacy)
        modes: set[int] = set()

        def noting_the_copy_s_mode(src, dst, *args, **kwargs):
            modes.add((legacy / ".history.carrying").stat().st_mode & 0o777)
            return shutil.copy2(src, dst, *args, **kwargs)

        _copying_history_with(monkeypatch, target / "history", noting_the_copy_s_mode)
        umask = os.umask(0o022)
        try:
            assert migrate_legacy_backup_dir(target) is True
        finally:
            os.umask(umask)
        assert modes == {0o700} and _history_files(target) == saved

    @pytest.mark.skipif(os.name == "nt", reason="symlinks are POSIX-only")
    @pytest.mark.parametrize("unfinished", [False, True], ids=["carried", "after-an-unfinished-copy"])
    def test_a_linked_history_carried_across_filesystems_arrives_as_the_same_link(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, unfinished: bool
    ):
        """What the link names stays where it is; the link a stopped run
        left as the unfinished copy is removed, not what it names."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        elsewhere = isolated_home / "elsewhere"
        saved = _fill_history(elsewhere, isolated_home)
        (target / "history").symlink_to(elsewhere / "history")
        if unfinished:
            (legacy / ".history.carrying").symlink_to(elsewhere / "history")
        _two_filesystems(monkeypatch, target, legacy)

        assert migrate_legacy_backup_dir(target) is True
        assert os.readlink(target / "history") == str(elsewhere / "history")
        assert sorted(path.name for path in target.iterdir()) == ["history", "sequence.json"]
        assert _history_files(elsewhere) == saved and len(saved) == 5

    @pytest.mark.skipif(os.name == "nt", reason="symlinks are POSIX-only")
    def test_a_legacy_history_linked_to_a_folder_of_lock_files_loses_only_the_link(
        self, isolated_home: Path
    ):
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        locks = isolated_home / "locks"
        locks.mkdir()
        (locks / ".tokens.lock").write_text("")
        (legacy / "history").symlink_to(locks)
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        saved = _fill_history(target, isolated_home)

        assert migrate_legacy_backup_dir(target) is True
        assert not (target / "history").is_symlink() and _history_files(target) == saved
        assert [path.name for path in locks.iterdir()] == [".tokens.lock"]

    @pytest.mark.parametrize("filesystems", [1, 2], ids=["one-filesystem", "two-filesystems"])
    def test_a_move_stopped_between_the_carry_and_the_wipe_is_completed_by_the_next_run(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, filesystems: int
    ):
        """The history sits in the legacy root with no migration flag yet, and
        the target holds only throwaway artifacts, the original a carry
        across filesystems set aside among them."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "claude-swap.log").write_text("noise")
        saved = _fill_history(target, isolated_home)
        if filesystems == 2:
            _two_filesystems(monkeypatch, target, legacy)
        wipe = paths._wipe_throwaway_artifacts
        calls: list[Path] = []

        def stopped_once(root: Path) -> None:
            calls.append(root)
            if len(calls) == 1:
                raise PermissionError("simulated EACCES")
            wipe(root)

        monkeypatch.setattr(paths, "_wipe_throwaway_artifacts", stopped_once)
        with pytest.raises(MigrationError, match="failed"):
            migrate_legacy_backup_dir(target)
        assert _history_files(legacy) == saved
        assert not (target / "history").exists() and not migration_flag_for(target).exists()

        assert migrate_legacy_backup_dir(target) is True
        assert len(calls) == 2 and not legacy.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        assert _history_files(target) == saved
        assert sorted(path.name for path in target.iterdir()) == ["history", "sequence.json"]

    def test_legacy_history_is_carried_by_the_move(self, isolated_home: Path):
        """A legacy root's history, as in one synced from a Mac, where the
        legacy path is the backup root, arrives intact; the target's cache,
        holding the ledger of releases 1.6.0 and 1.7.0, is wiped."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        saved = _fill_history(legacy, isolated_home)

        target = isolated_home / ".local" / "share" / "claude-swap"
        (target / "cache").mkdir(parents=True)
        (target / "cache" / "tokens_ledger.json").write_text('{"version": 4}')

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert _history_files(target) == saved and len(saved) == 5
        assert not (target / "cache").exists()

    def test_resumes_after_interrupted_move(self, isolated_home: Path):
        """Flag present + legacy still there = previous run was interrupted.

        Discard any partial target and retry the move.
        """
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')

        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        (target / "stale-partial.json").write_text("garbage")
        flag = target.parent / f".{target.name}.migrating"
        flag.touch()

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert not flag.exists()
        assert not (target / "stale-partial.json").exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'

    def test_cleans_stale_flag_after_completed_move(self, isolated_home: Path):
        """Flag present + legacy gone = move completed but flag wasn't unlinked.

        Just clean the flag; do NOT touch the (complete) target.
        """
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        (target / "sequence.json").write_text('{"complete": true}')
        flag = target.parent / f".{target.name}.migrating"
        flag.touch()

        assert migrate_legacy_backup_dir(target) is False
        assert not flag.exists()
        # Target is untouched.
        assert (target / "sequence.json").read_text() == '{"complete": true}'

    def test_oserror_is_wrapped(self, isolated_home, monkeypatch):
        """Filesystem errors surface as MigrationError, not raw OSError."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text("{}")
        target = isolated_home / ".local" / "share" / "claude-swap"

        def exploding_move(*args, **kwargs):
            raise PermissionError("simulated EACCES")

        monkeypatch.setattr("claude_swap.paths.shutil.move", exploding_move)

        with pytest.raises(MigrationError, match="failed"):
            migrate_legacy_backup_dir(target)
        # Legacy untouched (the real shutil.move was never called).
        assert (legacy / "sequence.json").read_text() == "{}"

    def test_preserves_file_modes(self, isolated_home: Path):
        if os.name == "nt":
            pytest.skip("POSIX file modes not meaningful on Windows")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir(mode=0o700)
        cred = legacy / "credentials" / ".creds-1-user@example.com.enc"
        cred.parent.mkdir(mode=0o700)
        cred.write_text("data")
        os.chmod(cred, 0o600)

        target = isolated_home / ".local" / "share" / "claude-swap"
        assert migrate_legacy_backup_dir(target) is True
        moved = target / "credentials" / ".creds-1-user@example.com.enc"
        assert moved.stat().st_mode & 0o777 == 0o600
        assert (target / "credentials").stat().st_mode & 0o777 == 0o700
