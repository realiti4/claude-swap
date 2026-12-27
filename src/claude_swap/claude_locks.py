"""Cooperate with Claude Code's own advisory locks while mutating its files.

Claude Code guards its OAuth token refresh with the npm ``proper-lockfile``
package, and its ``~/.claude.json`` writes with the same mechanism on the
config file. The protocol (verified against the 2.1.218 bundle):

- The lock artifact is a **directory**; ``mkdir`` atomicity is the mutex.
- The refresh path takes **two** locks, in order: the primary
  ``<config-home>/.oauth_refresh.lock``, then the legacy
  ``<config-home>.lock`` (``~/.claude.lock``) kept for compatibility with
  external tools. Both run ``stale: 60000, update: 5000`` — a credential
  lock is stale only past **60s**, and live holders touch every 5s. On a
  contended legacy lock Claude Code releases the primary and retries.
- The config lock (``~/.claude.json.lock``) keeps the older defaults:
  stale after 10s, touched every 5s.
- Claude Code retries a held credentials lock 5 times with 1-2s jittered
  sleeps before giving up, so briefly holding it is fully cooperative.

Holding these locks while swapping credentials closes the one real race with a
running Claude Code: its refresh reads credentials, refreshes over the network,
and saves — all under both credential locks — so a swap landing inside that
window would be overwritten by the refreshed old-account token (and the
just-taken backup would keep a pre-rotation refresh token). Under the lock,
Claude Code's own double-checked re-read sees the swapped (non-expired)
credential and aborts the refresh instead.

References (claude-code 2.1.218 bundle): the ``uKi`` lock-options helper
(``lockfilePath: join(dir, ".oauth_refresh.lock"), stale: 60000, update:
5000``) and ``CKi`` (dual acquisition, legacy released-on-contention with
``tengu_oauth_refresh_legacy_lock_contended`` telemetry).
"""

from __future__ import annotations

import errno
import logging
import os
import random
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from claude_swap.exceptions import ClaudeCodeLockTimeout
from claude_swap.paths import get_claude_config_home, get_global_config_path

# Claude Code's credential-refresh locks run ``stale: 60000, update: 5000``
# (2.1.218 ``uKi``): a lock younger than 60s belongs to a live holder and
# must never be stolen — the holder's toucher may stall well past 10s
# (suspend, blocked event loop) while it still legitimately owns the lock.
CREDENTIALS_STALENESS_S = 60.0
# The config lock (~/.claude.json.lock) keeps the older proper-lockfile
# defaults: stale after 10s, touched every 5s.
CONFIG_STALENESS_S = 10.0
# We touch a little faster than CC's 5s for margin.
TOUCH_INTERVAL_S = 3.0
# Claude Code holds the credentials lock for one token-endpoint round trip
# (sub-second to a few seconds); its config lock for a local RMW. 9s of
# bounded waiting comfortably outlasts both without stalling the CLI forever.
# Note this is a PER-LOCK budget: claude_credentials_lock acquires two locks
# sequentially, so its worst case is ~2x this value.
DEFAULT_TIMEOUT_S = 9.0
# A short back-off after an arm declines, so the retry loop cannot spin hot.
_DECLINE_BACKOFF_S = 0.05
# A stale-lock takeover is a stat followed by an rmdir or rename, and two waiters
# that both saw the same dead holder could each run it: the second one then hit
# the first waiter's fresh lock (#420). Takeovers are serialized through this
# sibling directory and re-check staleness inside it. Claude Code never looks
# at it, so the lock protocol itself is unchanged.
TAKEOVER_SUFFIX = ".takeover"
# The takeover directory is held for one stat + rmdir or rename; older than this,
# its holder died mid-takeover.
TAKEOVER_STALENESS_S = 5.0

_logger = logging.getLogger("claude-swap")


def credentials_lock_dir() -> Path:
    """Legacy credential lock (``~/.claude.lock``) — CC still takes it for
    compatibility; external exclusion today rests on this one."""
    home = get_claude_config_home()
    return home.parent / (home.name + ".lock")


def oauth_refresh_lock_dir() -> Path:
    """Claude Code's primary OAuth refresh lock
    (``<config-home>/.oauth_refresh.lock``, 2.1.218+)."""
    return get_claude_config_home() / ".oauth_refresh.lock"


def config_lock_dir() -> Path:
    """Lock directory guarding the global config file (``~/.claude.json.lock``)."""
    path = get_global_config_path()
    return path.parent / (path.name + ".lock")


def _delete_pending(exc: OSError) -> bool:
    """EACCES from a name whose `rmdir` is still delete-pending: Windows only."""
    return os.name == "nt" and isinstance(exc, PermissionError)


def _nap(want: float, start: float, timeout: float) -> None:
    """Sleep at most what is LEFT of the budget, never a full jitter draw.

    The deadline is checked at the top of the loop, so a sleep longer than the
    remainder would run to completion first and the raise would land late.
    Clamping to the remainder rather than to `timeout` keeps that true on the
    SECOND retry too -- `min(want, timeout)` is a no-op once most of the
    budget is already spent.

    Never negative: an expired budget sleeps zero and the caller's next
    deadline check raises, which is the same instant either way.
    """
    left = timeout - (time.monotonic() - start)
    if left > 0:
        time.sleep(min(want, left))


def _clear_dead_dir(path: Path, staleness: float) -> bool:
    """Remove a dead holder's directory, renaming it aside if it is not empty.

    ``rmdir`` cannot remove a directory holding a file, and no file is deleted,
    so the whole directory moves to ``<name>.set-aside-<ns>``. The name
    follows the ``.oauth_refresh.lock.set-aside-`` string in Claude Code 2.1.354.

    Returns False, leaving the directory in place, if it is no longer older
    than ``staleness`` when the rename is due.
    """
    try:
        os.rmdir(path)
    except OSError as e:
        if e.errno != errno.ENOTEMPTY:
            raise
        # The failed rmdir sits between the caller's staleness check and the
        # rename, so check again: a lock its holder refreshed meanwhile, or a
        # fresh one taken at the same path, is live.
        if time.time() - os.lstat(path).st_mtime <= staleness:
            return False
        aside = f"{path}.set-aside-{time.time_ns()}"
        os.rename(path, aside)
        _logger.warning("Dead lock %s was not empty; renamed it to %s", path, aside)
    return True


def _remove_if_still_stale(lock_dir: Path, staleness: float) -> bool:
    """Clear ``lock_dir`` if it is still stale, under the takeover directory.

    Returns True if this call cleared it. False means another waiter is mid-
    takeover, the lock was already gone or retaken, or it can't be cleared.
    """
    takeover = lock_dir.with_name(lock_dir.name + TAKEOVER_SUFFIX)
    try:
        os.mkdir(takeover)
    except FileExistsError:
        try:
            if time.time() - os.lstat(takeover).st_mtime > TAKEOVER_STALENESS_S:
                try:
                    # Its holder died mid-takeover.
                    _clear_dead_dir(takeover, TAKEOVER_STALENESS_S)
                except NotADirectoryError:
                    os.unlink(takeover)  # a file or symlink; not ours to keep
        except OSError:
            pass
        return False
    except OSError:
        return False
    try:
        # Re-check inside: the waiter before us may already have removed the
        # dead lock and taken a fresh one at the same path.
        if time.time() - os.stat(lock_dir).st_mtime <= staleness:
            return False
        return _clear_dead_dir(lock_dir, staleness)
    except OSError:
        return False
    finally:
        try:
            os.rmdir(takeover)
        except OSError:
            pass


@contextmanager
def proper_lockfile(
    lock_dir: Path,
    *,
    timeout: float | None = None,
    staleness: float = CONFIG_STALENESS_S,
):
    """Acquire a proper-lockfile-compatible directory lock.

    Blocks up to ``timeout`` seconds (default ``DEFAULT_TIMEOUT_S``, resolved
    at call time so tests can shorten it), taking over locks whose mtime is
    older than ``staleness``, touches the directory mtime while held so other
    holders don't deem us stale, and removes it on exit. A directory that was
    taken over meanwhile is neither touched nor removed.

    Raises:
        ClaudeCodeLockTimeout: The lock stayed held past ``timeout``.
    """
    if timeout is None:
        timeout = DEFAULT_TIMEOUT_S
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    while True:
        try:
            # Wall time, since a suspend counts; taken before the `mkdir`, so
            # that a freeze right after it counts too.
            last_ok = time.time()
            os.mkdir(lock_dir)
            break
        except FileExistsError:
            pass
        except OSError as exc:
            # A REFUSED `mkdir` MADE NOTHING, so the name is a peer's and is
            # never removed here. Delete-pending falls through as contention.
            if not _delete_pending(exc):
                raise
        if time.monotonic() - start > timeout:
            raise ClaudeCodeLockTimeout(
                f"Could not acquire {lock_dir.name} — Claude Code appears "
                "to be refreshing credentials. Retry in a few seconds."
            )
        try:
            held_mtime = os.stat(lock_dir).st_mtime
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError) and not _delete_pending(exc):
                raise
            # BACK OFF HERE TOO. A dangling symlink at the lock path answers
            # FileExistsError to mkdir and FileNotFoundError to stat, so this
            # arm can repeat for the whole budget.
            _nap(_DECLINE_BACKOFF_S, start, timeout)
            continue
        if time.time() - held_mtime > staleness:
            # Dead holder per the protocol: remove and retake. Declining --
            # a peer retook it, or the corpse could not be removed -- must
            # not spin hot, and must not sleep past the deadline.
            if not _remove_if_still_stale(lock_dir, staleness):
                _nap(_DECLINE_BACKOFF_S, start, timeout)
            continue
        _nap(0.25 + random.random() * 0.25, start, timeout)

    # The stamp says the directory is still ours: a takeover needs one older
    # than `staleness`, so a new directory cannot carry it by chance.
    try:
        ours = os.stat(lock_dir).st_mtime_ns
    except FileNotFoundError:
        ours = -1  # gone: whatever stands here next is a peer's
    except OSError:
        ours = None  # unknown until the first refresh sets one
    stop_touching = threading.Event()
    warned = False

    def _still_ours() -> bool:
        mtime = os.stat(lock_dir).st_mtime_ns
        if ours is None:
            # Nobody may take the lock over before it is `staleness` old.
            return time.time() - last_ok < staleness
        return mtime == ours

    def _touch() -> None:
        nonlocal ours, warned, last_ok
        while not stop_touching.wait(TOUCH_INTERVAL_S):
            try:
                if not _still_ours():
                    return  # taken over, or old enough to have been
                # Our own value, not a read-back that could be a new holder's;
                # even, so a filesystem with 2 s steps keeps it unchanged.
                stamp = int(time.time()) // 2 * 2_000_000_000
                os.utime(lock_dir, ns=(stamp, stamp))
                ours = stamp
                # THE LATCH IS PER FREEZE, NOT PER HOLD: a refresh that lands
                # ends the episode the warning describes, so the next freeze
                # is a new fact and the takeover it precedes needs saying.
                last_ok, warned = time.time(), False
            except FileNotFoundError:
                return  # gone; nothing left to keep alive
            except OSError as e:
                # Transient, so stay armed: absence is terminal and every
                # other errno is not. Re-checking the path to tell them apart
                # is a second syscall that can fail the same way, and from
                # 3.14 one that reads absence out of a permission error.
                #
                # WARN ONLY ONCE THE SENTENCE IS TRUE. It describes a freeze
                # that outlives `staleness`; firing on the first failure
                # announced imminent theft over a lock that stayed fresh.
                if not warned and time.time() - last_ok > staleness:
                    warned = True
                    _logger.warning(
                        "Could not refresh %s (%s); its mtime stops advancing, "
                        "so a waiter may take it over as stale",
                        lock_dir,
                        e,
                    )

    toucher = threading.Thread(target=_touch, daemon=True)
    toucher.start()
    try:
        yield
    finally:
        stop_touching.set()
        toucher.join(timeout=1.0)
        try:
            if _still_ours():
                os.rmdir(lock_dir)
            else:
                _logger.warning(
                    "Lock %s changed while held (taken over as stale?)", lock_dir
                )
        except FileNotFoundError:
            _logger.warning(
                "Lock %s vanished while held (taken over as stale?)", lock_dir
            )
        except OSError as e:
            _logger.warning("Failed to release lock %s: %s", lock_dir, e)


@contextmanager
def claude_credentials_lock(*, timeout: float | None = None):
    """Hold Claude Code's credential-refresh locks, in CC's own order.

    2.1.218 takes ``<config-home>/.oauth_refresh.lock`` first, then the
    legacy ``~/.claude.lock``; on legacy contention it releases the primary
    before retrying. Mirroring both the pair and the order means a waiting
    cswap and a waiting Claude Code can never deadlock against each other,
    and exclusion holds even after CC drops the legacy lock. Both use CC's
    60s staleness — never steal a lock a live CC may still hold.
    """
    with (
        proper_lockfile(
            oauth_refresh_lock_dir(),
            timeout=timeout,
            staleness=CREDENTIALS_STALENESS_S,
        ),
        proper_lockfile(
            credentials_lock_dir(),
            timeout=timeout,
            staleness=CREDENTIALS_STALENESS_S,
        ),
    ):
        yield


@contextmanager
def claude_config_lock(*, timeout: float | None = None):
    """Hold Claude Code's global-config write lock (``~/.claude.json.lock``)."""
    with proper_lockfile(config_lock_dir(), timeout=timeout):
        yield
