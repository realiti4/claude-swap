"""Tests for ``claude_swap.desktop``: one Claude Desktop window per account.

Nothing here starts an app or reads the real process list: the process list,
the start and the activation are stand-ins.
"""

from __future__ import annotations

import json
import shutil
import subprocess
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
        desktop._start(tmp_path / "desktop" / "a_b.co")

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
            desktop._start(tmp_path)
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
