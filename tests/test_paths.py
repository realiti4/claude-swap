"""Tests for claude_swap.paths resolver helpers.

These tests verify that cswap resolves Claude Code config/credential paths the
same way claude-code itself does. If these drift from claude-code's behavior,
cswap will read the wrong files and misattribute accounts (see issue #16).
"""

from __future__ import annotations

import errno
import os
import shutil
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import cli
from claude_swap.exceptions import MigrationError
from claude_swap.locking import FileLock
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


def _refuse_unlink(monkeypatch: pytest.MonkeyPatch, flag: Path, code: int) -> None:
    """Make ``unlink`` of ``flag`` alone fail with ``code``."""
    real = Path.unlink

    def unlink(self, missing_ok=False):
        if self == flag:
            raise OSError(code, os.strerror(code), str(self))
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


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
        assert not (target.parent / f".{target.name}.lock").exists()

    def test_move_finished_by_another_start_is_left_alone(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The old folder was there when asked and is moved right after, while
        the other process's flag is still on disk.
        """
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text("{}")
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.parent.mkdir(parents=True)
        real_exists = Path.exists
        other_start_ran = False

        def exists(path: Path, **kwargs) -> bool:
            nonlocal other_start_ran
            answer = real_exists(path, **kwargs)
            if path == legacy and not other_start_ran:
                other_start_ran = True
                (target.parent / f".{target.name}.migrating").touch()
                shutil.move(legacy, target)
            return answer

        monkeypatch.setattr(Path, "exists", exists)

        assert migrate_legacy_backup_dir(target) is False
        assert (target / "sequence.json").read_text() == "{}"
        assert not (target.parent / f".{target.name}.migrating").exists()

    def test_second_start_waits_for_a_slow_move(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A move across file systems copies before it deletes the old folder."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text("{}")
        target = isolated_home / ".local" / "share" / "claude-swap"
        copied, finish = threading.Event(), threading.Event()
        moves = []

        def slow_move(src: Path, dst: Path) -> None:
            moves.append(src)
            shutil.copytree(src, dst)
            copied.set()
            finish.wait(5)
            shutil.rmtree(src)

        monkeypatch.setattr("claude_swap.paths.shutil.move", slow_move)
        results = {}

        def start(name: str) -> None:
            results[name] = migrate_legacy_backup_dir(target)

        first = threading.Thread(target=start, args=("first",), daemon=True)
        second = threading.Thread(target=start, args=("second",), daemon=True)
        first.start()
        assert copied.wait(5)
        second.start()
        second.join(0.5)
        assert second.is_alive()
        assert len(moves) == 1
        finish.set()
        first.join(5)
        second.join(5)

        assert results == {"first": True, "second": False}
        assert (target / "sequence.json").read_text() == "{}"

    def test_flag_removed_by_a_third_start_during_the_move(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text("{}")
        target = isolated_home / ".local" / "share" / "claude-swap"
        real_move = shutil.move
        third = []

        def move_then_third_start(src: Path, dst: Path) -> None:
            real_move(src, dst)
            third.append(migrate_legacy_backup_dir(target))

        monkeypatch.setattr("claude_swap.paths.shutil.move", move_then_third_start)

        assert migrate_legacy_backup_dir(target) is True
        assert third == [False]
        assert (target / "sequence.json").read_text() == "{}"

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

    def test_resumes_after_interrupted_move(self, isolated_home: Path):
        """Flag present + legacy still there = previous run was interrupted.

        What legacy still has is copied over the target, which is never deleted.
        """
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "sequence.json").write_text('{"src": "legacy"}')
        (legacy / "read-only").write_text("legacy")
        (legacy / "read-only").chmod(0o444)
        (legacy / "link").symlink_to("sequence.json")
        (legacy / "sub").mkdir()
        (legacy / "dir-link").symlink_to("sub")

        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        (target / "sequence.json").write_text('{"sr')
        (target / "read-only").write_text("cut")
        (target / "read-only").chmod(0o444)
        (target / "link").symlink_to("sequence.json.old")
        (target / "dir-link").symlink_to("sub.old")
        (target / "only-in-target").write_text("kept")
        flag = target.parent / f".{target.name}.migrating"
        flag.touch()

        assert migrate_legacy_backup_dir(target) is True
        assert not legacy.exists()
        assert not flag.exists()
        assert (target / "sequence.json").read_text() == '{"src": "legacy"}'
        assert (target / "read-only").read_text() == "legacy"
        assert os.readlink(target / "link") == "sequence.json"
        assert os.readlink(target / "dir-link") == "sub"
        assert (target / "only-in-target").read_text() == "kept"

    def test_resumes_from_a_linked_legacy(self, isolated_home: Path):
        """The link is removed. The folder it points to is not ours to delete."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        (real / "credentials").mkdir(parents=True)
        (real / "credentials" / "a.enc").write_text("login")
        (real / "sequence.json").write_text('{"src": "legacy"}')
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        (target / "sequence.json").write_text('{"sr')
        migration_flag_for(target).touch()

        assert migrate_legacy_backup_dir(target) is True
        assert not os.path.lexists(legacy)
        for folder in (real, target):
            assert (folder / "credentials" / "a.enc").read_text() == "login"
            assert (folder / "sequence.json").read_text() == '{"src": "legacy"}'
        assert not migration_flag_for(target).exists()

    def test_both_paths_on_one_folder_leaves_no_flag(self, isolated_home: Path):
        """A flag left here would turn a later collision into a resume."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        real.mkdir()
        (real / "login").write_text("login")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.parent.mkdir(parents=True)
        target.symlink_to(real)
        migration_flag_for(target).touch()

        assert migrate_legacy_backup_dir(target) is False
        assert (legacy / "login").read_text() == "login"
        assert (target / "login").read_text() == "login"
        assert not migration_flag_for(target).exists()

    @pytest.mark.parametrize("interrupted", [True, False])
    def test_refuses_a_target_inside_legacy(
        self, isolated_home: Path, interrupted: bool
    ):
        """A data home that is a link to the old folder: deleting that folder
        takes the target too."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.mkdir()
        (legacy / "login").write_text("legacy")
        (isolated_home / "data").symlink_to(legacy)
        target = isolated_home / "data" / "claude-swap"
        if interrupted:
            target.mkdir()
            (target / "login").write_text("target")
            migration_flag_for(target).touch()

        with pytest.raises(MigrationError, match="is inside the old one"):
            migrate_legacy_backup_dir(target)

        assert (legacy / "login").read_text() == "legacy"
        if interrupted:
            assert (target / "login").read_text() == "target"
        assert migration_flag_for(target).exists() is interrupted
        # The refusal comes before the lock, which would write into legacy.
        assert not migration_flag_for(target).with_suffix(".lock").exists()

    @pytest.mark.parametrize("interrupted", [True, False])
    def test_moves_a_linked_legacy_into_what_it_points_to(
        self, isolated_home: Path, interrupted: bool
    ):
        """A new link is made, which works even into its own folder. The old
        link stays, since both paths are then one folder."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        real.mkdir()
        (real / "login").write_text("legacy")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        target = real / "claude-swap"
        if interrupted:
            migration_flag_for(target).touch()

        assert migrate_legacy_backup_dir(target) is True
        assert legacy.is_symlink()
        assert (target / "login").read_text() == "legacy"
        assert not migration_flag_for(target).exists()

    @pytest.mark.parametrize("through", ["the old link", "a link to it"])
    def test_keeps_the_old_link_the_new_path_runs_through(
        self, isolated_home: Path, through: str
    ):
        """The data home is the linked old folder: without that link the new
        path leads nowhere."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        real.mkdir()
        (real / "login").write_text("login")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        data_home = legacy
        if through == "a link to it":
            data_home = isolated_home / "data"
            data_home.symlink_to(legacy)
        target = data_home / "claude-swap"

        assert migrate_legacy_backup_dir(target) is True
        assert (target / "login").read_text() == "login"
        assert migrate_legacy_backup_dir(target) is False
        assert (target / "login").read_text() == "login"
        assert not migration_flag_for(target).exists()

    @pytest.mark.parametrize("relative", [True, False])
    def test_moved_link_leads_to_the_same_folder(
        self, isolated_home: Path, relative: bool
    ):
        """A relative text, as GNU stow writes it, leads elsewhere from the
        new path. An absolute one is kept."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "Dropbox" / "cswap"
        real.mkdir(parents=True)
        (real / "login").write_text("login")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to("Dropbox/cswap" if relative else real)
        target = isolated_home / ".local" / "share" / "claude-swap"

        assert migrate_legacy_backup_dir(target) is True
        assert not os.path.lexists(legacy)
        assert (target / "login").read_text() == "login"
        assert os.readlink(target) == str(real)
        assert os.listdir(real) == ["login"]
        assert not migration_flag_for(target).exists()

    def test_replaces_the_dead_link_a_stopped_move_left(self, isolated_home: Path):
        """A move across file systems that kept a relative text, stopped before
        it removed the old link."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "Dropbox" / "cswap"
        real.mkdir(parents=True)
        (real / "login").write_text("login")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to("Dropbox/cswap")
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.parent.mkdir(parents=True)
        target.symlink_to("Dropbox/cswap")
        migration_flag_for(target).touch()

        assert migrate_legacy_backup_dir(target) is True
        assert (target / "login").read_text() == "login"
        assert not os.path.lexists(legacy)
        assert not migration_flag_for(target).exists()

    def test_stop_before_the_old_link_is_removed_keeps_the_logins(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "Dropbox" / "cswap"
        real.mkdir(parents=True)
        (real / "login").write_text("login")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to("Dropbox/cswap")
        target = isolated_home / ".local" / "share" / "claude-swap"
        real_unlink = Path.unlink

        def unlink(path: Path, *args, **kwargs) -> None:
            if path == legacy:
                raise OSError("unlink stopped")
            real_unlink(path, *args, **kwargs)

        with monkeypatch.context() as patched:
            patched.setattr(Path, "unlink", unlink)
            with pytest.raises(MigrationError, match="unlink stopped"):
                migrate_legacy_backup_dir(target)

        assert migrate_legacy_backup_dir(target) is False
        assert (target / "login").read_text() == "login"
        assert not migration_flag_for(target).exists()

    def test_refuses_to_resume_a_linked_legacy_into_a_folder_inside_it(
        self, isolated_home: Path
    ):
        """A resume copies, and the copy of a folder into itself cannot end."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        target = real / "claude-swap"
        target.mkdir(parents=True)
        (real / "login").write_text("legacy")
        (target / "login").write_text("target")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        migration_flag_for(target).touch()

        with pytest.raises(MigrationError, match="is inside the old one"):
            migrate_legacy_backup_dir(target)

        assert (legacy / "login").read_text() == "legacy"
        assert (target / "login").read_text() == "target"

    def test_linked_legacy_moved_by_another_start_is_not_refused(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The other start finishes just as this one reads the link."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        real.mkdir()
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        target = real / "claude-swap"
        real_is_symlink = Path.is_symlink

        def is_symlink(path: Path) -> bool:
            if path == legacy and os.path.lexists(legacy):
                legacy.rename(target)
            return real_is_symlink(path)

        monkeypatch.setattr(Path, "is_symlink", is_symlink)

        assert migrate_legacy_backup_dir(target) is False

    @pytest.mark.parametrize("interrupted", [True, False])
    def test_both_paths_on_one_folder_under_the_lock_keeps_the_logins(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
    ):
        """A move of a link makes the target link, then removes the old one.
        Another start can stop between the two."""
        if os.name == "nt":
            pytest.skip("symlinks need a privilege on Windows")
        real = isolated_home / "real"
        (real / "credentials").mkdir(parents=True)
        (real / "credentials" / "a.enc").write_text("login")
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        legacy.symlink_to(real)
        target = isolated_home / ".local" / "share" / "claude-swap"
        real_acquire = FileLock.acquire

        def acquire(lock: FileLock, timeout: float | None = None) -> bool:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(real)
            if interrupted:
                migration_flag_for(target).touch()
            return real_acquire(lock, timeout)

        monkeypatch.setattr(FileLock, "acquire", acquire)

        assert migrate_legacy_backup_dir(target) is False
        assert (target / "credentials" / "a.enc").read_text() == "login"
        assert (legacy / "credentials" / "a.enc").read_text() == "login"
        assert not migration_flag_for(target).exists()

    def test_interrupted_delete_of_legacy_loses_no_login(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A move across file systems copies, then deletes. A stop during the
        delete leaves a whole target and only part of legacy."""
        legacy = isolated_home / LEGACY_BACKUP_DIRNAME
        (legacy / "credentials").mkdir(parents=True)
        logins = ["a.enc", "b.enc"]
        for name in logins:
            (legacy / "credentials" / name).write_text(name)
        target = isolated_home / ".local" / "share" / "claude-swap"

        def no_rename(*args, **kwargs):
            raise OSError(errno.EXDEV, "cross-device link")

        def half_delete(path, *args, **kwargs):
            (Path(path) / "credentials" / "a.enc").unlink()
            raise OSError("delete stopped")

        with monkeypatch.context() as patched:
            patched.setattr(os, "rename", no_rename)
            patched.setattr(shutil, "rmtree", half_delete)
            with pytest.raises(MigrationError, match="delete stopped"):
                migrate_legacy_backup_dir(target)

        assert migrate_legacy_backup_dir(target) is True
        for name in logins:
            assert (target / "credentials" / name).read_text() == name
        assert not legacy.exists()
        assert not migration_flag_for(target).exists()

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

    def test_absent_flag_on_a_read_only_parent_does_not_stop_the_start(
        self, isolated_home: Path, monkeypatch
    ):
        """A read-only parent answers EROFS even for an absent file."""
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        flag = target.parent / f".{target.name}.migrating"
        _refuse_unlink(monkeypatch, flag, errno.EROFS)

        assert migrate_legacy_backup_dir(target) is False

    def test_flag_removed_by_another_start_before_the_unlink(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        flag = target.parent / f".{target.name}.migrating"
        flag.touch()
        real_exists = Path.exists

        def exists(path: Path, **kwargs) -> bool:
            if path == flag:
                flag.unlink()
                return True
            return real_exists(path, **kwargs)

        monkeypatch.setattr(Path, "exists", exists)

        assert migrate_legacy_backup_dir(target) is False
        assert not real_exists(flag)

    @pytest.mark.parametrize("code", [errno.EROFS, errno.EPERM])
    def test_flag_that_cannot_be_removed_stops_the_start(
        self, isolated_home: Path, monkeypatch, code
    ):
        target = isolated_home / ".local" / "share" / "claude-swap"
        target.mkdir(parents=True)
        flag = target.parent / f".{target.name}.migrating"
        flag.touch()
        _refuse_unlink(monkeypatch, flag, code)

        with pytest.raises(OSError) as raised:
            migrate_legacy_backup_dir(target)

        assert raised.value.errno == code
        assert flag.exists()

    def test_status_starts_under_a_read_only_parent(
        self, temp_home: Path, monkeypatch, capsys
    ):
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        target = get_backup_root()
        target.mkdir(parents=True)
        _refuse_unlink(
            monkeypatch, target.parent / f".{target.name}.migrating", errno.EROFS
        )
        monkeypatch.setattr("sys.argv", ["cswap", "status"])
        monkeypatch.setattr("os.geteuid", lambda: 1000, raising=False)
        monkeypatch.setattr(
            "claude_swap.update_check.check_for_update", lambda *a, **k: None
        )

        cli.main()  # an exit other than 0 raises SystemExit

        assert "Status" in capsys.readouterr().out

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
