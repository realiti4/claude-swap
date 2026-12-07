"""Tests for Claude Code process detection."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap.process_detection import (
    LAUNCH_MARKER_DIR,
    scan_launch_markers,
    write_launch_marker,
    PID_REUSE_SLACK_S,
    ClaudeSession,
    IdeInstance,
    _lstart_seconds,
    _stat_start_ticks,
    get_claude_dir,
    get_running_instances,
    is_pid_alive,
    list_ide_instances,
    list_sessions,
    pid_matches_record,
    process_is_claude,
    process_start_ticks,
    process_started_at,
    scan_sessions,
)
from claude_swap.printer import abbreviate_path, entrypoint_label, format_age


# --- get_claude_dir ---


class TestGetClaudeDir:
    def test_default_path(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            result = get_claude_dir()
            assert result == Path.home() / ".claude"

    def test_respects_env_var(self, tmp_path):
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(tmp_path)}):
            assert get_claude_dir() == tmp_path


# --- is_pid_alive ---


class TestIsPidAlive:
    # The os.kill(pid, 0) semantics below are the POSIX branch; on Windows
    # is_pid_alive() dispatches to _is_pid_alive_windows() and never calls
    # os.kill. Pin the platform so these exercise the intended path on any host.
    def test_alive_pid(self):
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("os.kill") as mock_kill:
            mock_kill.return_value = None
            assert is_pid_alive(12345) is True
            mock_kill.assert_called_once_with(12345, 0)

    def test_dead_pid(self):
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("os.kill", side_effect=OSError("No such process")):
            assert is_pid_alive(12345) is False

    def test_permission_error_means_alive(self):
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("os.kill", side_effect=PermissionError("Operation not permitted")):
            assert is_pid_alive(12345) is True

    def test_windows_dispatches_to_ctypes_impl(self):
        """On win32, is_pid_alive() delegates to the ctypes-based helper."""
        with patch("claude_swap.process_detection.sys.platform", "win32"), \
             patch(
                 "claude_swap.process_detection._is_pid_alive_windows",
                 return_value=True,
             ) as mock_win:
            assert is_pid_alive(12345) is True
            mock_win.assert_called_once_with(12345)

    def test_current_process_is_alive(self):
        """Smoke test on the real platform branch (win32 or POSIX)."""
        assert is_pid_alive(os.getpid()) is True

    def test_invalid_pid_zero(self):
        assert is_pid_alive(0) is False

    def test_invalid_pid_one(self):
        assert is_pid_alive(1) is False

    def test_negative_pid(self):
        assert is_pid_alive(-1) is False


# --- process start time / pid reuse ---


LSTART = "Wed Sep  2 20:35:59 2026"
LSTART_S = 1788381359
TICKS = "11485"
# /proc/<pid>/stat: pid, (comm), then the numeric fields; start time is 22nd.
STAT = (
    "4242 (claude) S 1 4242 4242 0 -1 4194560 1234 0 0 0 10 5 0 0 20 0 8 0 "
    f"{TICKS} 123456789 4321 18446744073709551615 1 1 0 0 0 0 0 0 0 0 0 0 0 "
    "17 3 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
)


class TestLstartSeconds:
    @pytest.mark.parametrize(
        "text, expected",
        [
            (LSTART, LSTART_S),
            ("Thu Jan  1 00:00:00 1970", 0),
            ("Tue Nov 14 22:13:20 2023", 1_700_000_000),
        ],
    )
    def test_parses_ps_lstart(self, text, expected):
        assert _lstart_seconds(text) == expected

    @pytest.mark.parametrize(
        "text",
        ["", "abc", "Wed Sep 2 20:35 2026", "Wed Foo  2 20:35:59 2026",
         "Wed Sep  2 20:35:59", "Wed Sep  2 20:35:xx 2026"],
    )
    def test_rejects_garbage(self, text):
        with pytest.raises(ValueError):
            _lstart_seconds(text)


class TestStatStartTicks:
    def test_reads_field_22(self):
        assert _stat_start_ticks(STAT) == TICKS

    def test_counts_from_the_last_parenthesis(self):
        """The command name may contain spaces and parentheses of its own."""
        assert _stat_start_ticks(STAT.replace("(claude)", "(my (odd) name)")) == TICKS

    @pytest.mark.parametrize(
        "text", ["", "4242 (claude) S 1 2 3", STAT.replace(TICKS, "x")]
    )
    def test_rejects_garbage(self, text):
        assert _stat_start_ticks(text) is None


class TestProcessStartTicks:
    def test_unreadable_is_unknowable(self):
        with patch.object(Path, "read_text", side_effect=OSError("no /proc")):
            assert process_start_ticks(4242) is None

    def test_reads_proc_stat(self):
        with patch.object(Path, "read_text", autospec=True, return_value=STAT) as read:
            assert process_start_ticks(4242) == TICKS
        assert read.call_args[0][0] == Path("/proc/4242/stat")

    @pytest.mark.skipif(sys.platform != "linux", reason="/proc is Linux")
    def test_own_process_matches_proc_self(self):
        expected = _stat_start_ticks(Path("/proc/self/stat").read_text())
        assert process_start_ticks(os.getpid()) == expected


class TestProcessStartedAt:
    def test_windows_is_unknowable(self):
        with patch("claude_swap.process_detection.sys.platform", "win32"), \
             patch("claude_swap.process_detection.subprocess.run") as run:
            assert process_started_at(1234) is None
        run.assert_not_called()

    def test_ps_failure_is_unknowable(self):
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("claude_swap.process_detection.subprocess.run",
                   side_effect=OSError("no ps")):
            assert process_started_at(1234) is None

    def test_unknown_pid_is_unknowable(self):
        proc = subprocess_result(returncode=1, stdout="")
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("claude_swap.process_detection.subprocess.run", return_value=proc):
            assert process_started_at(1234) is None

    def test_garbage_is_unknowable(self):
        proc = subprocess_result(returncode=0, stdout="??\n")
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("claude_swap.process_detection.subprocess.run", return_value=proc):
            assert process_started_at(1234) is None

    def test_reads_lstart_the_way_claude_does(self):
        """The record's ``procStart`` is claude's own ``LC_ALL=C TZ=UTC ps -o
        lstart=`` output; the live reading must match it to the second."""
        proc = subprocess_result(returncode=0, stdout=f"{LSTART}    \n")
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("claude_swap.process_detection.subprocess.run",
                   return_value=proc) as run:
            assert process_started_at(1234) == LSTART_S
        args, kwargs = run.call_args
        assert args[0] == ["ps", "-o", "lstart=", "-p", "1234"]
        assert kwargs["env"]["LC_ALL"] == "C"
        assert kwargs["env"]["TZ"] == "UTC"

    @pytest.mark.skipif(os.name != "posix", reason="ps is POSIX")
    def test_own_process_started_in_the_past(self):
        started = process_started_at(os.getpid())
        assert started is not None
        assert started <= time.time()


def subprocess_result(returncode: int, stdout: str):
    from subprocess import CompletedProcess

    return CompletedProcess(["ps"], returncode, stdout=stdout, stderr="")


class TestProcessIsClaude:
    def test_ps_failure_is_unknowable(self):
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("claude_swap.process_detection.subprocess.run",
                   side_effect=OSError("no ps")):
            assert process_is_claude(1234) is None

    @pytest.mark.parametrize(
        "line, expected",
        [
            ("claude           claude --resume 2d6cbe5d", True),
            ("node             node /usr/lib/node_modules/@anthropic-ai/claude-code/cli.js", True),
            ("2.1.258          /home/u/.local/share/claude/versions/2.1.258", True),
            ("vim              vim notes.md", False),
        ],
    )
    def test_judges_comm_and_args(self, line, expected):
        proc = subprocess_result(returncode=0, stdout=f"{line}\n")
        with patch("claude_swap.process_detection.sys.platform", "linux"), \
             patch("claude_swap.process_detection.subprocess.run",
                   return_value=proc) as run:
            assert process_is_claude(1234) is expected
        assert run.call_args[0][0] == ["ps", "-o", "comm=,args=", "-p", "1234"]


class TestPidMatchesRecord:
    @pytest.mark.parametrize("proc_start", [None, "", "garbage"])
    def test_unstamped_or_garbage_record_passes(self, proc_start):
        with patch("claude_swap.process_detection.process_started_at") as started:
            assert pid_matches_record(1234, proc_start) is True
        started.assert_not_called()

    def test_unknowable_start_passes(self):
        with patch("claude_swap.process_detection.process_started_at",
                   return_value=None), \
             patch("claude_swap.process_detection.process_is_claude") as is_claude:
            assert pid_matches_record(1234, LSTART) is True
        is_claude.assert_not_called()

    def test_same_start_ticks_is_the_recorded_process(self):
        """A Linux record stamps the /proc start time in ticks since boot,
        which the process keeps for life: equality is the whole test."""
        with patch("claude_swap.process_detection.process_start_ticks",
                   return_value=TICKS), \
             patch("claude_swap.process_detection.process_started_at") as started:
            assert pid_matches_record(1234, TICKS) is True
        started.assert_not_called()

    def test_other_start_ticks_is_a_recycled_pid(self):
        with patch("claude_swap.process_detection.process_start_ticks",
                   return_value="998877"), \
             patch("claude_swap.process_detection.process_is_claude") as is_claude:
            assert pid_matches_record(1234, TICKS) is False
        is_claude.assert_not_called()

    def test_unreadable_ticks_pass(self):
        """A FILETIME on Windows, or /proc hidden: no comparison is possible."""
        with patch("claude_swap.process_detection.process_start_ticks",
                   return_value=None):
            assert pid_matches_record(1234, "134332352612628209") is True

    @pytest.mark.parametrize(
        "started", [LSTART_S, LSTART_S - 3600, LSTART_S + PID_REUSE_SLACK_S // 2]
    )
    def test_process_not_younger_than_record_passes(self, started):
        with patch("claude_swap.process_detection.process_started_at",
                   return_value=started), \
             patch("claude_swap.process_detection.process_is_claude") as is_claude:
            assert pid_matches_record(1234, LSTART) is True
        is_claude.assert_not_called()

    def test_stranger_younger_than_record_is_a_recycled_pid(self):
        with patch("claude_swap.process_detection.process_started_at",
                   return_value=LSTART_S + 86400), \
             patch("claude_swap.process_detection.process_is_claude",
                   return_value=False):
            assert pid_matches_record(1234, LSTART) is False

    def test_claude_younger_than_record_is_kept(self):
        """Linux ps derives start times from a boot time that moves with the
        wall clock, so after a clock step a live session reads as younger
        than its own record. A claude at the pid is never a recycled pid."""
        with patch("claude_swap.process_detection.process_started_at",
                   return_value=LSTART_S + 86400), \
             patch("claude_swap.process_detection.process_is_claude",
                   return_value=True):
            assert pid_matches_record(1234, LSTART) is True

    def test_unknowable_identity_is_kept(self):
        with patch("claude_swap.process_detection.process_started_at",
                   return_value=LSTART_S + 86400), \
             patch("claude_swap.process_detection.process_is_claude",
                   return_value=None):
            assert pid_matches_record(1234, LSTART) is True


# --- list_sessions ---


def _write_session(sessions_dir: Path, pid: int, **overrides) -> Path:
    """Write a session PID file with sensible defaults."""
    data = {
        "pid": pid,
        "sessionId": f"session-{pid}",
        "cwd": "/home/user/project",
        "startedAt": int(time.time() * 1000),
        "kind": "interactive",
        "entrypoint": "cli",
    }
    data.update(overrides)
    path = sessions_dir / f"{pid}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestListSessions:
    def test_reads_valid_sessions(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001, entrypoint="cli", cwd="/home/user/app")
        _write_session(sessions_dir, 1002, entrypoint="claude-vscode", cwd="/home/user/web")

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_sessions(tmp_path)

        assert len(result) == 2
        pids = {s.pid for s in result}
        assert pids == {1001, 1002}

    def test_filters_dead_pids(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001)
        _write_session(sessions_dir, 1002)

        def alive(pid):
            return pid == 1001

        with patch("claude_swap.process_detection.is_pid_alive", side_effect=alive):
            result = list_sessions(tmp_path)

        assert len(result) == 1
        assert result[0].pid == 1001

    def test_filters_recycled_pids(self, tmp_path):
        """A crashed claude's record survives it; the OS may hand its pid to
        something else. Only a process that started when the record says its
        claude did is the recorded one."""
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001, procStart=LSTART)
        _write_session(sessions_dir, 1002, procStart=LSTART)

        def started(pid):
            return LSTART_S if pid == 1002 else LSTART_S + 86400

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True), \
             patch("claude_swap.process_detection.process_started_at",
                   side_effect=started), \
             patch("claude_swap.process_detection.process_is_claude",
                   return_value=False):
            result = list_sessions(tmp_path)

        assert [s.pid for s in result] == [1002]

    def test_filters_recycled_pids_by_start_ticks(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001, procStart=TICKS)
        _write_session(sessions_dir, 1002, procStart=TICKS)

        def ticks(pid):
            return TICKS if pid == 1002 else "998877"

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True), \
             patch("claude_swap.process_detection.process_start_ticks",
                   side_effect=ticks):
            result = list_sessions(tmp_path)

        assert [s.pid for s in result] == [1002]

    def test_unknowable_start_time_keeps_session(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001, procStart=LSTART)

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True), \
             patch("claude_swap.process_detection.process_started_at",
                   return_value=None):
            result = list_sessions(tmp_path)

        assert [s.pid for s in result] == [1001]

    def test_missing_sessions_dir(self, tmp_path):
        assert list_sessions(tmp_path) == []

    @pytest.mark.parametrize(
        "write_bad_file",
        [
            lambda p: p.write_text("not json{{{", encoding="utf-8"),
            lambda p: p.write_bytes(b"\xff\xfe{\"pid\": 1}"),
            lambda p: p.write_text(json.dumps({"pid": 2**31}), encoding="utf-8"),
            lambda p: p.write_text("[" * 2000 + "]" * 2000, encoding="utf-8"),
            lambda p: p.write_text("[]", encoding="utf-8"),
        ],
        ids=["invalid_json", "invalid_utf8", "pid_overflows_c_long",
             "json_nested_too_deep", "json_is_an_array"],
    )
    def test_corrupt_session_file_is_skipped(self, tmp_path, write_bad_file):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        write_bad_file(sessions_dir / "9999.json")

        result = list_sessions(tmp_path)
        assert result == []

    def test_missing_pid_field(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        (sessions_dir / "9999.json").write_text(
            json.dumps({"sessionId": "abc", "cwd": "/tmp"}), encoding="utf-8"
        )

        result = list_sessions(tmp_path)
        assert result == []

    def test_optional_status_field(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001, status="busy")

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_sessions(tmp_path)

        assert result[0].status == "busy"

    def test_status_absent(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001)

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_sessions(tmp_path)

        assert result[0].status is None

    def test_session_fields(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(
            sessions_dir, 5000,
            sessionId="sess-abc",
            cwd="/projects/foo",
            startedAt=1700000000000,
            kind="bg",
            entrypoint="claude-desktop",
        )

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_sessions(tmp_path)

        s = result[0]
        assert s.pid == 5000
        assert s.session_id == "sess-abc"
        assert s.cwd == "/projects/foo"
        assert s.started_at == 1700000000000
        assert s.kind == "bg"
        assert s.entrypoint == "claude-desktop"


# --- scan_sessions ---


class TestScanSessions:
    """The guard-shaped view, where "0 live" and "0 readable" must not
    collapse into the same answer."""

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_an_unlistable_sessions_dir_counts_as_unreadable(self, tmp_path):
        """A directory whose listing fails hides live records exactly the way
        an unparseable record does, so it must not answer "0 unreadable": the
        callers read that as "nobody there" and re-bootstrap the profile under
        a running claude.

        The REAL state, not a patched scan. `Path.glob` SUPPRESSES the
        listing's own OSError and answers an empty list, so a test that fakes
        the raise cannot see that the raise never happens.
        """
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, os.getpid())
        assert scan_sessions(tmp_path) != ([], 0), "test premise"

        os.chmod(sessions_dir, 0o300)  # searchable and writable, not listable
        try:
            sessions, unreadable = scan_sessions(tmp_path)
        finally:
            os.chmod(sessions_dir, 0o700)

        assert sessions == []
        assert unreadable > 0

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_an_unreachable_sessions_dir_counts_as_unreadable(self, tmp_path):
        """The same conflation one level up: `Path.is_dir()` answers False
        when the stat FAILS, not only when the directory is absent, so a
        profile root that cannot be traversed reads as a profile that never
        ran."""
        profile = tmp_path / "profile"
        sessions_dir = profile / "sessions"
        sessions_dir.mkdir(parents=True)
        _write_session(sessions_dir, os.getpid())

        os.chmod(profile, 0o600)  # readable, not searchable: the stat fails
        try:
            sessions, unreadable = scan_sessions(profile)
        finally:
            os.chmod(profile, 0o700)

        assert sessions == []
        assert unreadable > 0

    def test_a_missing_sessions_dir_is_provably_no_records(self, tmp_path):
        """The one scan failure that stays at 0: a profile that has never been
        run has no sessions directory, and refusing on that would block every
        destructive step on it permanently."""
        assert scan_sessions(tmp_path) == ([], 0)

    def test_record_name_casing_follows_the_platform_like_glob_did(self, tmp_path):
        """The listing used to be `glob("*.json")`, which is case-insensitive
        on Windows and case-sensitive elsewhere; the `iterdir` filter must
        keep that, so an upper-cased record is still seen where it used to
        be (the guard errs toward seeing records) and ignored where it was."""
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        record = _write_session(sessions_dir, os.getpid())
        record.rename(sessions_dir / f"{os.getpid()}.JSON")

        sessions, unreadable = scan_sessions(tmp_path)

        assert unreadable == 0
        assert len(sessions) == (1 if sys.platform == "win32" else 0)


# --- list_ide_instances ---


def _write_ide_lock(ide_dir: Path, port: int, **overrides) -> Path:
    """Write an IDE lockfile with sensible defaults."""
    data = {
        "pid": port + 1000,
        "workspaceFolders": ["/home/user/project"],
        "ideName": "Visual Studio Code",
        "transport": "ws",
    }
    data.update(overrides)
    path = ide_dir / f"{port}.lock"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class TestListIdeInstances:
    def test_reads_valid_lockfiles(self, tmp_path):
        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        _write_ide_lock(ide_dir, 45000, ideName="Visual Studio Code")
        _write_ide_lock(ide_dir, 45001, ideName="Cursor")

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_ide_instances(tmp_path)

        assert len(result) == 2
        names = {i.ide_name for i in result}
        assert names == {"Visual Studio Code", "Cursor"}

    def test_filters_dead_pids(self, tmp_path):
        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        _write_ide_lock(ide_dir, 45000, pid=2001)
        _write_ide_lock(ide_dir, 45001, pid=2002)

        with patch("claude_swap.process_detection.is_pid_alive", side_effect=lambda p: p == 2001):
            result = list_ide_instances(tmp_path)

        assert len(result) == 1
        assert result[0].pid == 2001

    def test_missing_ide_dir(self, tmp_path):
        assert list_ide_instances(tmp_path) == []

    @pytest.mark.parametrize(
        "write_bad_file",
        [
            lambda p: p.write_text("broken", encoding="utf-8"),
            lambda p: p.write_text(json.dumps({"pid": 2**31}), encoding="utf-8"),
            lambda p: p.write_text("[" * 2000 + "]" * 2000, encoding="utf-8"),
            lambda p: p.write_text("[]", encoding="utf-8"),
        ],
        ids=["invalid_json", "pid_overflows_c_long", "json_nested_too_deep",
             "json_is_an_array"],
    )
    def test_corrupt_json(self, tmp_path, write_bad_file):
        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        write_bad_file(ide_dir / "9999.lock")

        assert list_ide_instances(tmp_path) == []

    def test_missing_pid_field(self, tmp_path):
        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        (ide_dir / "9999.lock").write_text(
            json.dumps({"ideName": "VS Code"}), encoding="utf-8"
        )

        assert list_ide_instances(tmp_path) == []

    def test_port_from_filename(self, tmp_path):
        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        _write_ide_lock(ide_dir, 12345)

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_ide_instances(tmp_path)

        assert result[0].port == 12345

    def test_workspace_folders(self, tmp_path):
        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        _write_ide_lock(ide_dir, 45000, workspaceFolders=["/a", "/b"])

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            result = list_ide_instances(tmp_path)

        assert result[0].workspace_folders == ["/a", "/b"]


# --- get_running_instances ---


class TestGetRunningInstances:
    def test_returns_both(self, tmp_path):
        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        _write_session(sessions_dir, 1001)

        ide_dir = tmp_path / "ide"
        ide_dir.mkdir()
        _write_ide_lock(ide_dir, 45000)

        with patch("claude_swap.process_detection.is_pid_alive", return_value=True):
            sessions, ides = get_running_instances(tmp_path)

        assert len(sessions) == 1
        assert len(ides) == 1

    def test_empty_when_no_dirs(self, tmp_path):
        sessions, ides = get_running_instances(tmp_path)
        assert sessions == []
        assert ides == []


# --- Display helpers (in switcher.py) ---


class TestEntrypointLabel:
    @pytest.mark.parametrize(
        "entrypoint,expected",
        [
            ("cli", "CLI"),
            ("claude-vscode", "VS Code"),
            ("claude-desktop", "Desktop"),
            ("sdk-cli", "SDK"),
            ("mcp", "MCP"),
            ("unknown-thing", "unknown-thing"),
        ],
    )
    def test_known_and_unknown(self, entrypoint, expected):
        assert entrypoint_label(entrypoint) == expected


class TestAbbreviatePath:
    def test_replaces_home(self):
        home = str(Path.home())
        assert abbreviate_path(f"{home}/projects/foo") == "~/projects/foo"

    def test_non_home_path_unchanged(self):
        assert abbreviate_path("/opt/data/bar") == "/opt/data/bar"

    def test_home_root(self):
        home = str(Path.home())
        assert abbreviate_path(home) == "~"


class TestFormatAge:
    def test_just_now(self):
        now_ms = int(time.time() * 1000)
        assert format_age(now_ms) == "just now"

    def test_minutes(self):
        ms = int((time.time() - 300) * 1000)  # 5 minutes ago
        assert format_age(ms) == "5m ago"

    def test_hours(self):
        ms = int((time.time() - 7200) * 1000)  # 2 hours ago
        assert format_age(ms) == "2h ago"

    def test_days(self):
        ms = int((time.time() - 172800) * 1000)  # 2 days ago
        assert format_age(ms) == "2d ago"


class TestLaunchMarkers:
    """``cswap run`` and ``cswap rc`` leave a marker that stands in for the
    session record a Remote Control server does not write."""

    def test_a_written_marker_names_this_live_process(self, tmp_path):
        path = write_launch_marker(tmp_path)

        assert path.parent == tmp_path / LAUNCH_MARKER_DIR
        sessions, unreadable = scan_launch_markers(tmp_path)
        assert [s.pid for s in sessions] == [os.getpid()]
        assert sessions[0].kind == "cswap-launch"
        assert unreadable == 0

    def test_a_marker_of_an_exited_process_does_not_count(self, tmp_path):
        marker_dir = tmp_path / LAUNCH_MARKER_DIR
        marker_dir.mkdir()
        (marker_dir / "999999.json").write_text(json.dumps({"pid": 999999}))

        with patch("claude_swap.process_detection.is_pid_alive", return_value=False):
            assert scan_launch_markers(tmp_path) == ([], 0)

    def test_writing_removes_markers_of_exited_processes(self, tmp_path):
        marker_dir = tmp_path / LAUNCH_MARKER_DIR
        marker_dir.mkdir()
        dead = marker_dir / "999999.json"
        dead.write_text(json.dumps({"pid": 999999}))
        real_alive = __import__("claude_swap.process_detection", fromlist=["x"]).is_pid_alive

        with patch(
            "claude_swap.process_detection.is_pid_alive",
            side_effect=lambda pid: pid != 999999 and real_alive(pid),
        ):
            write_launch_marker(tmp_path)

        assert not dead.exists()
        assert (marker_dir / f"{os.getpid()}.json").exists()

    def test_an_unreadable_marker_is_counted(self, tmp_path):
        marker_dir = tmp_path / LAUNCH_MARKER_DIR
        marker_dir.mkdir()
        (marker_dir / "1234.json").write_text("{not json")

        assert scan_launch_markers(tmp_path) == ([], 1)

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows stamps no start")
    def test_the_marker_carries_this_process_start(self, tmp_path):
        """Stamped as claude stamps ``procStart``, so a recycled pid is told
        apart the same way."""
        path = write_launch_marker(tmp_path)

        stamp = json.loads(path.read_text())["procStart"]
        assert stamp
        assert pid_matches_record(os.getpid(), stamp)

    def test_no_marker_directory_holds_none(self, tmp_path):
        assert scan_launch_markers(tmp_path) == ([], 0)
