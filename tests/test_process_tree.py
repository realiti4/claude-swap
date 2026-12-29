"""Direct tests for ``claude_swap.process_tree.run_and_reap``."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from claude_swap import process_tree


def _pid_alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _wait_for_exit_windows(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while _pid_alive_windows(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _pid_alive_windows(pid)


def test_run_and_reap_returns_completed_process():
    result = process_tree.run_and_reap(
        [sys.executable, "-c", "import sys; print('hi'); print('err', file=sys.stderr)"],
        env=dict(os.environ),
        timeout=10,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "hi"
    assert result.stderr.strip() == "err"


def test_run_and_reap_raises_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        process_tree.run_and_reap(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=dict(os.environ),
            timeout=0.3,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object behavior")
class TestWindowsJobReaping:
    def test_reaps_grandchild_left_behind(self, tmp_path: Path):
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import subprocess, sys, pathlib\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            "    stdin=subprocess.DEVNULL,\n"
            "    stdout=subprocess.DEVNULL,\n"
            "    stderr=subprocess.DEVNULL,\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('done')\n"
        )
        result = process_tree.run_and_reap(
            [sys.executable, "-c", script],
            env=dict(os.environ),
            timeout=10,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == "done"
        grandchild_pid = int(pid_file.read_text().strip())
        assert _wait_for_exit_windows(grandchild_pid)

    def test_timeout_reaps_grandchild_holding_inherited_pipes(self, tmp_path: Path):
        pid_file = tmp_path / "grandchild.pid"
        script = (
            "import subprocess, sys, pathlib\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "print('child-done', flush=True)\n"
        )
        started = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired) as exc_info:
            process_tree.run_and_reap(
                [sys.executable, "-c", script],
                env=dict(os.environ),
                timeout=0.5,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert "child-done" in (exc_info.value.output or "")
        grandchild_pid = int(pid_file.read_text().strip())
        assert _wait_for_exit_windows(grandchild_pid)

    @pytest.mark.parametrize(
        "exc_cls",
        [KeyboardInterrupt, RuntimeError],
        ids=["ctrl-c", "runtime-error"],
    )
    def test_exception_while_readers_active_reaps_tree_promptly(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc_cls: type[BaseException],
    ):
        """A non-TimeoutExpired exception (such as Ctrl+C) raised while
        communicate()'s reader threads are active terminates the job before
        Popen.__exit__() closes pipes and waits, so unwind is immediate and
        neither child nor grandchild survives."""
        pids_file = tmp_path / "pids.txt"
        script = (
            "import os, subprocess, sys, time, pathlib\n"
            "p = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
            ")\n"
            "print('ready', flush=True)\n"
            f"pathlib.Path({str(pids_file)!r}).write_text(f'{{os.getpid()}} {{p.pid}}')\n"
            "time.sleep(60)\n"
        )

        active_proc: list[subprocess.Popen[str]] = []
        orig_communicate = subprocess.Popen._communicate
        orig_join = threading.Thread.join

        def spy_communicate(self, *args, **kwargs):
            active_proc.append(self)
            return orig_communicate(self, *args, **kwargs)

        def interrupt_while_readers_active(self, timeout=None):
            if active_proc and self is getattr(active_proc[0], "stdout_thread", None):
                deadline = time.monotonic() + 10.0
                while not pids_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                proc = active_proc[0]
                stderr_t = getattr(proc, "stderr_thread", None)
                assert self.is_alive()
                assert stderr_t is not None and stderr_t.is_alive()
                raise exc_cls("interrupted while readers active")
            return orig_join(self, timeout=timeout)

        monkeypatch.setattr(subprocess.Popen, "_communicate", spy_communicate)
        monkeypatch.setattr(threading.Thread, "join", interrupt_while_readers_active)

        started = time.monotonic()
        with pytest.raises(exc_cls, match="interrupted while readers active"):
            process_tree.run_and_reap(
                [sys.executable, "-c", script],
                env=dict(os.environ),
                timeout=30,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        child_pid, grandchild_pid = (int(x) for x in pids_file.read_text().split())
        assert _wait_for_exit_windows(child_pid)
        assert _wait_for_exit_windows(grandchild_pid)
