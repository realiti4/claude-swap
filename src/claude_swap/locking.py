"""File locking for concurrent access protection."""

from __future__ import annotations

import errno
import sys
import threading
import time
from pathlib import Path
from typing import IO

# Platform-specific imports for file locking
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from claude_swap.exceptions import LockError

# What a lock attempt that does not wait fails with while another holder has
# the lock. flock(2) documents EWOULDBLOCK, which is EAGAIN on Linux and
# macOS. msvcrt.locking gives EACCES on Windows: the errno filelock 3.12 reads
# as "already locked" there, and the contention tests in tests/test_locking.py
# hold real locks on Windows CI. Any other error, including the other
# platform's code, means the lock cannot be taken at all, which waiting does
# not change.
_HELD_ERRNOS = (
    frozenset({errno.EACCES})
    if sys.platform == "win32"
    else frozenset({errno.EAGAIN, errno.EWOULDBLOCK})
)


def _lock_nowait(fd: int) -> None:
    """Lock ``fd`` exclusively without waiting; ``OSError`` when that fails."""
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


# FileLock is not reentrant: a second acquire of the same path, even from the
# thread that holds it, waits for itself and fails at the timeout. Code that can
# run both inside and outside a lock asks this set whether to take it.
_held: set[tuple[str, int]] = set()


def held_by_current_thread(lock_path: Path) -> bool:
    """Whether a FileLock on ``lock_path`` is held by the calling thread."""
    return (str(lock_path), threading.get_ident()) in _held


class FileLock:
    """Cross-process file lock using platform-specific APIs."""

    def __init__(self, lock_path: Path, timeout: float = 10.0):
        self.lock_path = lock_path
        self.timeout = timeout
        self._lock_file: IO | None = None
        self._locked = False

    def acquire(self, timeout: float | None = None) -> bool:
        """Acquire exclusive lock with timeout.

        Args:
            timeout: Maximum seconds to wait for lock. Defaults to the
                timeout given at construction.

        Returns:
            True if lock acquired, False if another holder kept it for the
            whole timeout.

        Raises:
            LockError: The lock could not be taken for a reason other than
                another holder, such as a file system without locking. It
                names the file and the reason, and is raised at once rather
                than retried.
            OSError: The lock file could not be opened.
        """
        if timeout is None:
            timeout = self.timeout
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock_file = open(self.lock_path, "w")

        start = time.monotonic()
        deadline = start + timeout
        while True:
            try:
                _lock_nowait(self._lock_file.fileno())
                self._locked = True
                self._held_key = (str(self.lock_path), threading.get_ident())
                _held.add(self._held_key)
                return True
            except OSError as e:
                if e.errno not in _HELD_ERRNOS:
                    self._lock_file.close()
                    self._lock_file = None
                    raise LockError(
                        f"Could not lock {self.lock_path}: {e.strerror or e}"
                    ) from e
                if time.monotonic() - start > timeout:
                    self._lock_file.close()
                    self._lock_file = None
                    return False
                # Clamped to the remaining budget, so `timeout` bounds the
                # call: the deadline check above cannot fire while a full
                # sleep is still running past it.
                time.sleep(max(0.0, min(0.1, deadline - time.monotonic())))

    def release(self) -> None:
        """Release the lock."""
        if self._lock_file and self._locked:
            lock_file = self._lock_file
            self._lock_file = None
            self._locked = False
            _held.discard(self._held_key)
            try:
                if sys.platform == "win32":
                    # Windows: unlock using msvcrt
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass  # File may already be unlocked
                else:
                    # POSIX: unlock using fcntl
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()

    def __enter__(self) -> FileLock:
        if not self.acquire():
            raise LockError("Failed to acquire lock - another instance may be running")
        return self

    def __exit__(self, *args) -> None:
        self.release()
