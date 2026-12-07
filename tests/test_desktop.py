"""Tests for ``claude_swap.desktop``: one Claude Desktop window per account.

Nothing here starts an app or reads the real process list: the process list,
the lock file a running copy holds on Windows, the start and the activation
are stand-ins. ``FakeMac`` and ``FakeWindows`` each pin their platform's way,
whatever the host is.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from claude_swap import desktop
from claude_swap.exceptions import LockError
from claude_swap.locking import FileLock

APP = "/Applications/Claude.app/Contents/MacOS/Claude"
HELPER = (
    "/Applications/Claude.app/Contents/Frameworks/Claude Helper (Renderer).app"
    "/Contents/MacOS/Claude Helper (Renderer)"
)
# profile_name("user@example.com", "")
PINNED_NAME = "user_example.com-fd911bd8"


class FakeMac:
    """A process list, and an app that joins it when started."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.rows: list[tuple[int, str]] | None = [(100, APP)]
        self.starts: list[Path] = []
        self.focused: list[int] = []
        self.appears = True
        self.writes_files = True
        self.on_start = None
        monkeypatch.setattr(desktop, "supported", lambda: True)
        monkeypatch.setattr(desktop, "_windows", lambda: False)
        monkeypatch.setattr(desktop, "_process_list", lambda: self.rows)
        monkeypatch.setattr(desktop, "_start", self._start)
        monkeypatch.setattr(desktop, "focus", self._focus)
        monkeypatch.setattr(desktop, "_POLL_S", 0)
        monkeypatch.setattr(desktop, "_START_TIMEOUT_S", 0.05)
        monkeypatch.setattr(desktop, "_FIRST_FILES_TIMEOUT_S", 0.05)

    def run(self, profile: Path, pid: int = 4242) -> None:
        self.rows.append((pid, f"{APP} --user-data-dir={profile}"))
        self.rows.append(
            (pid + 1, f"{HELPER} --type=renderer --user-data-dir={profile}")
        )

    def _start(self, profile: Path) -> None:
        self.starts.append(profile)
        if self.on_start:
            self.on_start()
        if self.appears:
            self.run(profile)
        if self.writes_files:
            (profile / "Preferences").write_text("{}")

    def _focus(self, pid: int) -> bool:
        self.focused.append(pid)
        return True


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> FakeMac:
    return FakeMac(monkeypatch)


@pytest.fixture
def profile(tmp_path: Path) -> Path:
    return desktop.profile_dir(tmp_path, "user@example.com", "org-1234-5678")


class TestProfileName:
    def test_readable_email_then_eight_hex_digits(self):
        name = desktop.profile_name("user@example.com", "1a2b3c4d-5e6f-7890")
        slug, _, digest = name.rpartition("-")
        assert slug == "user_example.com"
        assert len(digest) == 8 and set(digest) <= set("0123456789abcdef")

    def test_name_is_the_same_every_time(self):
        """Pinned: another name would leave a signed-in folder behind."""
        assert desktop.profile_name("user@example.com", "") == PINNED_NAME

    def test_addresses_that_read_alike_get_two_folders(self):
        """Both are valid addresses and both read ``dev_work_example.com``."""
        plus = desktop.profile_name("dev+work@example.com", "org-1")
        underscore = desktop.profile_name("dev_work@example.com", "org-1")
        assert plus != underscore
        assert plus.rpartition("-")[0] == underscore.rpartition("-")[0]

    def test_spellings_that_differ_only_in_case_do_not_meet_on_disk(self):
        upper = desktop.profile_name("User@Example.com", "")
        lower = desktop.profile_name("user@example.com", "")
        assert upper.lower() != lower.lower()

    def test_one_email_in_two_organisations_gets_two_folders(self):
        assert desktop.profile_name("u@x.co", "aaaaaaaa-1") != desktop.profile_name(
            "u@x.co", "bbbbbbbb-1"
        )

    def test_no_space_or_separator_survives(self):
        name = desktop.profile_name("we ird/na\\me@x.co", "../../etc")
        assert " " not in name and "/" not in name and "\\" not in name

    def test_folder_sits_under_the_desktop_root(self, tmp_path: Path):
        folder = desktop.profile_dir(tmp_path, "a@b.co", "")
        assert folder.parent == tmp_path / "desktop"
        assert folder.name == desktop.profile_name("a@b.co", "")


class TestMainPids:
    def test_main_process_is_found_and_helpers_are_not(self, tmp_path: Path):
        folder = tmp_path / "desktop" / "a_b.co"
        rows = [
            (1, APP),
            (2, f"{APP} --user-data-dir={folder}"),
            (3, f"{HELPER} --type=renderer --user-data-dir={folder}"),
            (4, f"{APP} --user-data-dir={folder} --some-flag"),
        ]
        assert desktop._main_pids_in(rows, folder) == [2, 4]

    def test_folder_that_only_starts_the_same_is_another_window(
        self, tmp_path: Path
    ):
        folder = tmp_path / "desktop" / "a_b.co-1a2b3c4d"
        rows = [(2, f"{APP} --user-data-dir={folder}5")]
        assert desktop._main_pids_in(rows, folder) == []

    def test_the_open_command_that_carries_the_switch_is_not_the_app(
        self, tmp_path: Path
    ):
        folder = tmp_path / "desktop" / "a_b.co"
        rows = [(
            7,
            f"/usr/bin/open -n -b {desktop.BUNDLE_ID} --args "
            f"--user-data-dir={folder}",
        )]
        assert desktop._main_pids_in(rows, folder) == []

    def test_unreadable_process_list_is_not_an_empty_one(
        self, mac: FakeMac, profile: Path
    ):
        mac.rows = None
        assert desktop.main_pids(profile) is None

    def test_ps_failure_reads_as_unknown(self, monkeypatch: pytest.MonkeyPatch):
        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "nope")

        monkeypatch.setattr(desktop.spawn, "run", run)
        assert desktop._process_list() is None

    def test_ps_output_is_split_into_pid_and_command(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 0, f"    1 /sbin/launchd\n 4242 {APP} --x=1\n", ""
            )

        monkeypatch.setattr(desktop.spawn, "run", run)
        assert desktop._process_list() == [
            (1, "/sbin/launchd"), (4242, f"{APP} --x=1"),
        ]


class TestOpenWindow:
    def test_first_start_makes_the_folder_and_waits_for_the_app(
        self, mac: FakeMac, profile: Path
    ):
        result = desktop.open_window(profile)
        assert mac.starts == [profile]
        assert result == desktop.OpenResult(pid=4242, started=True, first_use=True)
        assert mac.focused == []

    def test_open_window_is_brought_forward_and_nothing_is_started(
        self, mac: FakeMac, profile: Path
    ):
        mac.run(profile, pid=555)
        result = desktop.open_window(profile)
        assert mac.starts == []
        assert mac.focused == [555]
        assert result == desktop.OpenResult(pid=555, started=False)

    def test_a_folder_already_used_is_not_a_first_use(
        self, mac: FakeMac, profile: Path
    ):
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("x")
        assert desktop.open_window(profile).first_use is False

    def test_unreadable_process_list_starts_nothing(
        self, mac: FakeMac, profile: Path
    ):
        mac.rows = None
        with pytest.raises(desktop.DesktopError, match="process list"):
            desktop.open_window(profile)
        assert mac.starts == []

    def test_an_app_that_never_shows_up_is_an_error(
        self, mac: FakeMac, profile: Path
    ):
        mac.appears = False
        with pytest.raises(desktop.DesktopError, match="did not show up"):
            desktop.open_window(profile)

    def test_an_app_that_leaves_the_folder_empty_is_reported(
        self, mac: FakeMac, profile: Path
    ):
        mac.writes_files = False
        result = desktop.open_window(profile)
        assert result.started and result.folder_unused

    def test_the_start_runs_under_the_launch_lock(
        self, mac: FakeMac, profile: Path
    ):
        held: list[bool] = []

        def probe() -> None:
            other = FileLock(desktop.launch_lock_path())
            got = other.acquire(timeout=0)
            held.append(not got)
            other.release()

        mac.on_start = probe
        desktop.open_window(profile)
        assert held == [True]
        with FileLock(desktop.launch_lock_path(), timeout=0):
            pass  # released afterwards

    def test_a_second_cswap_waits_and_then_gives_up(
        self, mac: FakeMac, profile: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(desktop, "_LOCK_TIMEOUT_S", 0.05)
        with FileLock(desktop.launch_lock_path()):
            with pytest.raises(LockError):
                desktop.open_window(profile)
        assert mac.starts == []

    def test_a_start_that_finds_the_backup_directory_gone_starts_nothing(
        self, mac: FakeMac, tmp_path: Path
    ):
        """``cswap purge`` ran while this start waited for the lock, and the
        account went with the directory. Nothing is made again."""
        backup = tmp_path / "purged"
        profile = desktop.profile_dir(backup, "user@example.com", "")
        with pytest.raises(desktop.DesktopError, match="Nothing was started"):
            desktop.open_window(profile)
        assert mac.starts == []
        assert not backup.exists()

    def test_other_platforms_are_refused(
        self, mac: FakeMac, profile: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(desktop, "supported", lambda: False)
        with pytest.raises(desktop.DesktopError, match="macOS"):
            desktop.open_window(profile)
        assert not profile.exists()


class TestStartsHeld:
    def test_a_start_waits_while_starts_are_held(
        self, mac: FakeMac, profile: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(desktop, "_LOCK_TIMEOUT_S", 0.05)
        with desktop.starts_held():
            with pytest.raises(LockError):
                desktop.open_window(profile)
        assert mac.starts == []
        desktop.open_window(profile)
        assert mac.starts == [profile]

    def test_lock_file_outlives_the_backup_directory(
        self, mac: FakeMac, tmp_path: Path
    ):
        """``cswap purge`` deletes the backup directory while it holds the
        lock. A lock file inside it would be deleted too, and the next start
        would take a fresh one."""
        backup = tmp_path / "backup"
        desktop.profile_dir(backup, "user@example.com", "").mkdir(parents=True)
        with desktop.starts_held():
            assert backup not in desktop.launch_lock_path().parents
            shutil.rmtree(backup)
            other = FileLock(desktop.launch_lock_path())
            assert not other.acquire(timeout=0)
        assert desktop.launch_lock_path().exists()

    def test_nothing_is_held_where_no_window_can_start(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(desktop, "supported", lambda: False)
        with desktop.starts_held():
            assert not desktop.launch_lock_path().exists()


class TestStart:
    def test_app_is_started_by_bundle_id_with_a_login_session_environment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        calls: list[tuple[list[str], dict]] = []

        def run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(desktop.spawn, "run", run)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("LANG", "en_US.UTF-8")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "not-for-the-app")
        monkeypatch.setenv("VIRTUAL_ENV", "/venv")
        desktop._start_mac(tmp_path / "desktop" / "a_b.co")

        (cmd, kwargs), = calls
        assert cmd == [
            "/usr/bin/open", "-n", "-b", "com.anthropic.claudefordesktop",
            "--args", f"--user-data-dir={tmp_path / 'desktop' / 'a_b.co'}",
        ]
        env = kwargs["env"]
        assert env["HOME"] == str(tmp_path)
        assert env["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
        assert set(env) <= {
            "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "PATH",
        }

    def test_a_failed_start_says_where_to_get_the_app(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, "", "Unable to find application\n"
            )

        monkeypatch.setattr(desktop.spawn, "run", run)
        with pytest.raises(desktop.DesktopError) as caught:
            desktop._start_mac(tmp_path)
        assert desktop.DOWNLOAD_URL in str(caught.value)
        assert "Unable to find application" in str(caught.value)


class TestFolderFacts:
    def test_last_account_reads_only_its_own_key(self, tmp_path: Path):
        (tmp_path / "config.json").write_text(json.dumps({
            "lastKnownAccountUuid": " uuid-2 ",
            "oauth:tokenCache": "never-read",
        }))
        assert desktop.last_account_uuid(tmp_path) == "uuid-2"

    @pytest.mark.parametrize(
        "text", ["", "not json", "[]", "{}", '{"lastKnownAccountUuid": 5}',
                 '{"lastKnownAccountUuid": "  "}'],
    )
    def test_last_account_is_none_when_the_app_recorded_none(
        self, tmp_path: Path, text: str
    ):
        (tmp_path / "config.json").write_text(text)
        assert desktop.last_account_uuid(tmp_path) is None

    def test_last_account_of_a_folder_without_the_file(self, tmp_path: Path):
        assert desktop.last_account_uuid(tmp_path) is None

    def test_size_adds_up_the_files(self, tmp_path: Path):
        (tmp_path / "a").write_bytes(b"x" * 10)
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "b").write_bytes(b"y" * 5)
        assert desktop.folder_size(tmp_path) == 15
        assert desktop.folder_size(tmp_path / "missing") == 0

    def test_has_profile(self, tmp_path: Path):
        assert not desktop.has_profile(tmp_path / "missing")
        assert not desktop.has_profile(tmp_path)
        (tmp_path / "x").write_text("")
        assert desktop.has_profile(tmp_path)

    def test_open_folders_names_the_folders_with_a_window(
        self, mac: FakeMac, tmp_path: Path
    ):
        one = desktop.profile_dir(tmp_path, "one@x.co", "")
        two = desktop.profile_dir(tmp_path, "two@x.co", "")
        one.mkdir(parents=True)
        two.mkdir(parents=True)
        mac.run(two)
        assert desktop.open_folders(tmp_path) == {two.name}
        mac.rows = None
        assert desktop.open_folders(tmp_path) is None

    def test_open_folders_without_a_desktop_root(self, mac: FakeMac, tmp_path: Path):
        assert desktop.open_folders(tmp_path) == set()

    def test_a_desktop_root_that_cannot_be_listed_is_not_no_window(
        self, mac: FakeMac, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The purge guard reads this answer, so a failed listing must not
        pass for an empty one."""
        root = desktop.desktop_root(tmp_path)
        root.mkdir()
        scan, is_dir = os.scandir, Path.is_dir

        def scandir(path):
            if Path(path) == root:
                raise PermissionError("no access")
            return scan(path)

        # What Path.is_dir answers on an error in Python 3.14.
        monkeypatch.setattr(
            Path, "is_dir", lambda self, **kw: self != root and is_dir(self, **kw)
        )
        monkeypatch.setattr(desktop.os, "scandir", scandir)
        with pytest.raises(desktop.DesktopError, match="no access"):
            desktop.open_folders(tmp_path)
        with pytest.raises(desktop.DesktopError, match="Could not list"):
            desktop.ensure_none_open(tmp_path)

    def test_a_folder_whose_kind_cannot_be_read_is_not_passed_over(
        self, mac: FakeMac, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        class Entry:
            name = "one_x.co-0a1b2c3d"

            def is_dir(self):
                raise PermissionError("no access")

        @contextmanager
        def scandir(path):
            yield [Entry()]

        monkeypatch.setattr(desktop.os, "scandir", scandir)
        with pytest.raises(desktop.DesktopError, match="no access"):
            desktop.open_folders(tmp_path)

    def test_no_folders_means_no_window_without_a_look_at_what_runs(
        self, mac: FakeMac, tmp_path: Path
    ):
        """A purge with no desktop folder does not need the process list."""
        mac.rows = None
        desktop.ensure_none_open(tmp_path)
        desktop.desktop_root(tmp_path).mkdir()
        (desktop.desktop_root(tmp_path) / ".DS_Store").write_text("")
        assert desktop.open_folders(tmp_path) == set()
        desktop.ensure_none_open(tmp_path)


class TestRemoveProfile:
    def _used(self, profile: Path) -> Path:
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("x")
        return profile

    def test_folder_of_a_closed_window_is_deleted(
        self, mac: FakeMac, profile: Path
    ):
        assert desktop.remove_profile(self._used(profile)) is True
        assert not profile.exists()

    def test_nothing_to_delete(self, mac: FakeMac, profile: Path):
        assert desktop.remove_profile(profile) is False

    def test_open_window_keeps_its_folder(self, mac: FakeMac, profile: Path):
        mac.run(self._used(profile))
        with pytest.raises(desktop.DesktopError, match="Quit that window"):
            desktop.remove_profile(profile)
        assert (profile / "Cookies").exists()

    def test_unreadable_process_list_deletes_nothing(
        self, mac: FakeMac, profile: Path
    ):
        self._used(profile)
        mac.rows = None
        with pytest.raises(desktop.DesktopError, match="Nothing was deleted"):
            desktop.remove_profile(profile)
        assert (profile / "Cookies").exists()

    def test_lock_is_released_after_a_refusal(self, mac: FakeMac, profile: Path):
        mac.run(self._used(profile))
        with pytest.raises(desktop.DesktopError):
            desktop.remove_profile(profile)
        with FileLock(desktop.launch_lock_path(), timeout=0):
            pass


def test_focus_reports_what_the_script_printed(monkeypatch: pytest.MonkeyPatch):
    answers = iter(["true\n", "false\n"])
    seen: list[list[str]] = []

    def run(cmd, **kwargs):
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, next(answers), "")

    monkeypatch.setattr(desktop.spawn, "run", run)
    assert desktop.focus(4242) is True
    assert desktop.focus(4242) is False
    assert seen[0][:3] == ["/usr/bin/osascript", "-l", "JavaScript"]
    assert "runningApplicationWithProcessIdentifier(4242)" in seen[0][-1]


def test_wait_for_stops_at_the_deadline():
    now = [0.0]
    asked: list[float] = []

    def check():
        asked.append(now[0])
        return []

    def sleep(seconds: float) -> None:
        now[0] += 1.0

    assert desktop._wait_for(check, 3.0, clock=lambda: now[0], sleep=sleep) == []
    assert asked == [0.0, 1.0, 2.0, 3.0]


class FakeWindows:
    """Data folders, the lock file a running copy holds in its folder, and
    an app that takes the lock when started."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.held: set[Path] = set()
        self.cannot_tell: set[Path] = set()
        self.starts: list[Path] = []
        self.takes_folder = True
        monkeypatch.setattr(desktop, "supported", lambda: True)
        monkeypatch.setattr(desktop, "_windows", lambda: True)
        monkeypatch.setattr(desktop, "_lock_held", self._lock_held)
        monkeypatch.setattr(desktop, "_start", self._start)
        monkeypatch.setattr(desktop, "focus", self._never)
        monkeypatch.setattr(desktop, "_process_list", self._never)
        monkeypatch.setattr(desktop, "_POLL_S", 0)
        monkeypatch.setattr(desktop, "_START_TIMEOUT_S", 0.05)
        monkeypatch.setattr(desktop, "_FIRST_FILES_TIMEOUT_S", 0.05)

    def _lock_held(self, profile: Path) -> bool | None:
        return None if profile in self.cannot_tell else profile in self.held

    def _start(self, profile: Path) -> None:
        self.starts.append(profile)
        if self.takes_folder and profile not in self.held:
            self.held.add(profile)
            (profile / "lockfile").write_text("")

    def _never(self, *args):
        raise AssertionError("the macOS way was used on Windows")


@pytest.fixture
def win(monkeypatch: pytest.MonkeyPatch) -> FakeWindows:
    return FakeWindows(monkeypatch)


class TestOpenWindowOnWindows:
    def test_first_start_waits_until_the_copy_holds_its_lock(
        self, win: FakeWindows, profile: Path
    ):
        result = desktop.open_window(profile)
        assert win.starts == [profile]
        assert result == desktop.OpenResult(pid=None, started=True, first_use=True)

    def test_running_copy_is_brought_forward_by_starting_it_again(
        self, win: FakeWindows, profile: Path
    ):
        """The app hands a start on a folder to the copy running there, and
        that copy shows its window."""
        profile.mkdir(parents=True)
        win.held.add(profile)
        result = desktop.open_window(profile)
        assert win.starts == [profile]
        assert result == desktop.OpenResult(pid=None, started=False)

    def test_a_folder_already_used_is_not_a_first_use(
        self, win: FakeWindows, profile: Path
    ):
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("x")
        assert desktop.open_window(profile).first_use is False

    def test_lock_that_cannot_be_checked_starts_nothing(
        self, win: FakeWindows, profile: Path
    ):
        win.cannot_tell.add(profile)
        with pytest.raises(desktop.DesktopError, match="lock file") as caught:
            desktop.open_window(profile)
        assert "Nothing was started" in str(caught.value)
        assert win.starts == []

    def test_a_copy_that_never_takes_the_folder_is_an_error(
        self, win: FakeWindows, profile: Path
    ):
        """A build that ignored the switch runs on the normal folder, or
        hands over to the normal app, and this folder stays without a lock."""
        win.takes_folder = False
        with pytest.raises(desktop.DesktopError, match="did not show up") as caught:
            desktop.open_window(profile)
        assert "did not use the folder" in str(caught.value)

    def test_a_start_waits_while_starts_are_held(
        self, win: FakeWindows, profile: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(desktop, "_LOCK_TIMEOUT_S", 0.05)
        with desktop.starts_held():
            with pytest.raises(LockError):
                desktop.open_window(profile)
        assert win.starts == []


class TestFoldersOnWindows:
    def _used(self, profile: Path) -> Path:
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("x")
        return profile

    def test_folder_of_a_copy_that_was_quit_is_deleted(
        self, win: FakeWindows, profile: Path
    ):
        assert desktop.remove_profile(self._used(profile)) is True
        assert not profile.exists()

    def test_running_copy_keeps_its_folder_and_the_refusal_says_how_to_quit(
        self, win: FakeWindows, profile: Path
    ):
        """Closing the window leaves the app running on Windows."""
        win.held.add(self._used(profile))
        with pytest.raises(desktop.DesktopError, match="Quit that window") as caught:
            desktop.remove_profile(profile)
        assert "Exit in the File menu" in str(caught.value)
        assert (profile / "Cookies").exists()

    def test_lock_that_cannot_be_checked_deletes_nothing(
        self, win: FakeWindows, profile: Path
    ):
        win.cannot_tell.add(self._used(profile))
        with pytest.raises(desktop.DesktopError, match="Nothing was deleted") as caught:
            desktop.remove_profile(profile)
        assert "lock file" in str(caught.value)
        assert (profile / "Cookies").exists()

    def test_open_folders_names_the_folders_with_a_running_copy(
        self, win: FakeWindows, tmp_path: Path
    ):
        one = self._used(desktop.profile_dir(tmp_path, "one@example.com", ""))
        two = self._used(desktop.profile_dir(tmp_path, "two@example.com", ""))
        win.held.add(two)
        assert desktop.open_folders(tmp_path) == {two.name}
        win.cannot_tell.add(one)
        assert desktop.open_folders(tmp_path) is None

    def test_purge_guard_names_the_running_folders_and_how_to_quit(
        self, win: FakeWindows, tmp_path: Path
    ):
        two = self._used(desktop.profile_dir(tmp_path, "two@example.com", ""))
        desktop.ensure_none_open(tmp_path)
        win.held.add(two)
        with pytest.raises(desktop.DesktopError, match=two.name) as caught:
            desktop.ensure_none_open(tmp_path)
        assert "Exit in the File menu" in str(caught.value)

    def test_what_could_not_be_told_is_named_per_platform(
        self, win: FakeWindows, monkeypatch: pytest.MonkeyPatch
    ):
        assert "lock file" in desktop.cannot_tell()
        monkeypatch.setattr(desktop, "_windows", lambda: False)
        assert desktop.cannot_tell() == "Could not read the process list"


class TestLockHeld:
    """What the answer to opening the lock file for writing means."""

    @pytest.mark.parametrize(
        ("error", "held"),
        [
            (0, False),    # opened: left behind, held by nobody
            (2, False),    # no such file
            (3, False),    # no such folder
            (32, True),    # sharing violation: a copy holds it
            (5, None),     # access denied says nothing either way
            (-1, None),
        ],
    )
    def test_error_code_to_answer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error, held
    ):
        asked: list[Path] = []

        def open_error(path: Path) -> int:
            asked.append(path)
            return error

        monkeypatch.setattr(desktop, "_open_error", open_error)
        assert desktop._lock_held(tmp_path) is held
        assert asked == [tmp_path / "lockfile"]

    def test_a_failed_ask_is_not_an_answer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        def open_error(path: Path) -> int:
            raise OSError("no kernel32")

        monkeypatch.setattr(desktop, "_open_error", open_error)
        assert desktop._lock_held(tmp_path) is None

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
    def test_against_a_file_held_the_way_the_app_holds_it(self, tmp_path: Path):
        """Chromium opens the file for writing, shares it for reading only
        and has it deleted when the handle closes."""
        import ctypes
        from ctypes import wintypes

        assert desktop._lock_held(tmp_path / "missing") is False
        assert desktop._lock_held(tmp_path) is False

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        generic_write, share_read, create_always = 0x40000000, 0x1, 2
        delete_on_close = 0x04000000
        handle = kernel32.CreateFileW(
            str(tmp_path / "lockfile"), generic_write, share_read, None,
            create_always, delete_on_close, None,
        )
        assert handle != wintypes.HANDLE(-1).value
        try:
            assert desktop._lock_held(tmp_path) is True
        finally:
            kernel32.CloseHandle(handle)
        assert not (tmp_path / "lockfile").exists()
        assert desktop._lock_held(tmp_path) is False

        (tmp_path / "lockfile").write_text("")  # left behind by a power cut
        assert desktop._lock_held(tmp_path) is False


class TestStartOnWindows:
    @pytest.fixture
    def install(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        """A per-user install, a login environment that names it, and a
        record of what was started."""
        local = tmp_path / "Local"
        launcher = local / "AnthropicClaude" / "claude.exe"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("")
        self.login_env = {"LocalAppData": str(local), "Path": "C:\\Windows"}
        self.spawned: list[tuple[list[str], dict]] = []
        monkeypatch.setattr(desktop, "_login_env", lambda: self.login_env)
        monkeypatch.setattr(
            desktop, "_spawn_detached",
            lambda argv, env: self.spawned.append((argv, env)),
        )
        return launcher

    def test_launcher_is_started_on_the_folder_with_the_login_environment(
        self, install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "not-for-the-app")
        monkeypatch.setenv("VIRTUAL_ENV", "/venv")
        folder = tmp_path / "with space" / "a_b.co"
        desktop._start_windows(folder)

        (argv, env), = self.spawned
        assert argv == [str(install), f"--user-data-dir={folder}"]
        assert env == {"LocalAppData": str(install.parents[1]), "Path": "C:\\Windows"}

    def test_start_goes_to_the_launcher_on_windows(
        self, install: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        monkeypatch.setattr(desktop, "_windows", lambda: True)
        desktop._start(tmp_path / "a_b.co")
        assert self.spawned[0][0][0] == str(install)

    def test_missing_launcher_says_the_msix_package_is_not_supported(
        self, install: Path
    ):
        install.unlink()
        with pytest.raises(desktop.DesktopError) as caught:
            desktop._start_windows(Path("x"))
        assert str(install) in str(caught.value)
        assert "MSIX" in str(caught.value)
        assert desktop.DOWNLOAD_URL in str(caught.value)
        assert self.spawned == []

    def test_login_environment_without_the_folder_starts_nothing(
        self, install: Path
    ):
        self.login_env = {"Path": "C:\\Windows"}
        with pytest.raises(desktop.DesktopError, match="LOCALAPPDATA"):
            desktop._start_windows(Path("x"))
        assert self.spawned == []

    def test_unreadable_login_environment_starts_nothing(
        self, install: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def login_env():
            raise OSError("no token")

        monkeypatch.setattr(desktop, "_login_env", login_env)
        with pytest.raises(desktop.DesktopError, match="no token"):
            desktop._start_windows(Path("x"))
        assert self.spawned == []

    def test_a_launcher_that_cannot_be_run_is_reported(
        self, install: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def spawn(argv, env):
            raise OSError("not a valid application")

        monkeypatch.setattr(desktop, "_spawn_detached", spawn)
        with pytest.raises(desktop.DesktopError, match="Could not start"):
            desktop._start_windows(Path("x"))

    def test_program_is_started_detached_from_the_console(
        self, block_real_desktop_start, monkeypatch: pytest.MonkeyPatch
    ):
        calls: list[tuple[list[str], dict]] = []
        monkeypatch.setattr(
            desktop.subprocess, "Popen",
            lambda argv, **kwargs: calls.append((argv, kwargs)),
        )
        block_real_desktop_start(["launcher", "--x"], {"A": "1"})

        (argv, kwargs), = calls
        assert argv == ["launcher", "--x"]
        assert kwargs["env"] == {"A": "1"}
        assert kwargs["creationflags"] == 0x00000008 | 0x00000200
        assert {kwargs["stdin"], kwargs["stdout"], kwargs["stderr"]} == {
            subprocess.DEVNULL
        }

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows login environment")
    def test_login_environment_leaves_out_what_only_this_process_holds(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("CSWAP_ONLY_IN_THIS_PROCESS", "1")
        names = {name.upper() for name in desktop._login_env()}
        assert "CSWAP_ONLY_IN_THIS_PROCESS" not in names
        # The machine's variables: the user's depend on the session the
        # tests run in.
        assert {"SYSTEMROOT", "PATH"} <= names

    @pytest.mark.skipif(sys.platform != "win32", reason="UTF-16 wide strings")
    def test_environment_block_with_a_character_outside_the_basic_plane(self):
        """Such a character takes two units in the block, and the strings
        after it must still be found."""
        import ctypes

        text = "FIRST=1\0NOTE=a\U0001F600b\0=C:=C:\\x\0LocalAppData=C:\\y\0\0"
        block = ctypes.create_string_buffer(text.encode("utf-16-le"))
        assert desktop._env_block(ctypes.addressof(block)) == {
            "FIRST": "1",
            "NOTE": "a\U0001F600b",
            "LocalAppData": "C:\\y",
        }
