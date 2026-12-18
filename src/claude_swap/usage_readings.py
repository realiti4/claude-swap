"""Every usage reading that changed, kept so token use can be set beside it.

``cache/usage.json`` (``usage_store.py``) holds one reading per account and
overwrites it on every fetch, so it cannot say how full a window was last
week. This module keeps that history: a row each time an account's reading
changes, so the token figures counted from this computer's transcripts
(``tokens.py``) can be compared with the server's percentages over weeks.

Files
-----
A reading cannot be fetched again once it has changed, so the rows live in
the backup root's ``history/`` (``paths.get_history_dir``), a directory of
mode 0700 beside the token ledger, never in ``cache/``, which a migration of
the backup root may wipe:

* ``usage-YYYY-MM.jsonl`` holds the rows stamped in one UTC month and is only
  ever appended to (mode 0600). The first row of a new month deletes every
  month that ended :data:`tokens.HISTORY_DAYS` or more ago, the history the
  hourly token sums keep.
* ``usage-state.json`` holds each account's last row, which the next reading
  is compared with. Losing it costs one extra row per account.
* ``.usage-readings.lock`` is the writers' lock, named apart from the
  usage store's ``cache/.usage.lock``.

A row is one JSON object per line, keys in this order::

    {"ts":T,"tag":"<identity tag>","acct":8,"h5":61,"h5_reset":T,"d7":73,
     "d7_reset":T,"models":{"Fable":{"pct":99,"reset":T}},"prev":T}

``T`` is a UTC time spelled ``YYYY-MM-DDTHH:MM:SSZ``. ``ts`` is when the
reading was taken. ``tag`` is :func:`tokens.identity_tag`, the key the token
ledger credits by: a row never holds an email, an organization id or an
account uuid. ``acct`` is the slot that took the reading, for information
only, since ``swap`` and ``move`` renumber slots. ``h5`` and ``d7`` are the
5-hour and 7-day percentages and ``models`` the per-model windows by name:
a whole number or hundredths, null when the window came without a figure,
and the key absent when the reading has no such window. A reset is rounded
to the second and absent when the window has none. ``prev`` is the
account's reading before this one (its ``fetchedAt``, which can be an
imported reading), so the use behind a changed row happened between
``prev`` and ``ts``, unless that reading could not be recorded (a busy lock,
a full month or an I/O error) or was taken while ``tokens.show`` was off;
it is absent when unknown. Spend is not kept. The field names follow the
rows of https://github.com/realiti4/claude-swap/pull/538 where they
overlap, with ``tag`` in place of its account uuid.

What counts as a change
-----------------------
A reading is written when it differs from the account's last row: a window
appears or disappears, a percentage reaches another whole number or turns
null or back, or a reset appears, disappears or moves by more than
:data:`RESET_TOLERANCE_S`. Whole numbers, because the header probe reports
hundredths and would otherwise write a row on nearly every poll; a minute,
because resets jitter by under a second around their grid (see
``token_windows.py``). While nothing changes, the reading is written again
every :data:`HEARTBEAT_S`, so a longer gap between an account's rows means no
cswap process read it then, or ``tokens.show`` was off. A reading no newer
than the account's last row adds nothing and is skipped, unless that row is
stamped more than :data:`CLOCK_SKEW_S` ahead of now by a clock since set back.

Who writes
----------
Rows are written only while the token figures are on (``tokens.show``),
since they are kept to compare with them. The usage collector
(``switcher._collect_usage_entries``) then hands over each reading
``UsageStore.record`` accepted with no error and no sentinel, after the
store's lock is released, stamped with a clock read taken just before the
store stamps ``fetchedAt``. ``cswap import-usage`` hands over the readings
``UsageStore.adopt`` took, stamped the same way less each reading's age. A
pass that serves every account from the store writes nothing.

Best effort
-----------
Recording never raises: an error is logged, as a warning at most once per
:data:`_WARN_EVERY_S`, and costs that pass's rows; a reading whose time or
identity cannot be spelled costs only its own. ``.usage-readings.lock``
is a leaf lock, never held together with another and waited for at most
:data:`LOCK_TIMEOUT_S`; a pass that finds it held writes nothing, and the
change is written by a later pass. Rows are appended before
``usage-state.json`` is replaced, and both reach the disk, so a crash in
between costs at most one repeated row. There is at most one row per
fetch, and ``poll_policy`` fetches an account at most once a minute, so
:data:`MONTH_CAP_BYTES` stops only a runaway writer.

Readers take no lock. A line a writer is still appending, or one a crash
tore, does not parse and is skipped, and the next row appended to that file
starts on a line of its own.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from operator import attrgetter
from pathlib import Path
from typing import NamedTuple

from claude_swap.fsutil import make_private_dir
from claude_swap.locking import FileLock
from claude_swap.paths import get_history_dir
from claude_swap.poll_policy import parse_reset_ts
from claude_swap.settings import atomic_write_json
from claude_swap.tokens import FIVE_HOUR_S, HISTORY_DAYS, identity_tag

_logger = logging.getLogger("claude-swap")

# Each account's last row, which the next reading is compared with.
STATE_FILENAME = "usage-state.json"
# The writers' lock; readers take none.
LOCK_FILENAME = ".usage-readings.lock"
# A state file of another version reads as empty, costing one row per account.
STATE_VERSION = 1
# Rewritten this often while unchanged; a longer gap means nobody read it or tokens.show was off.
HEARTBEAT_S = 6 * 3600.0
# Resets jitter by under a second around their grid; a larger move is a new reset.
RESET_TOLERANCE_S = 60.0
# A last row stamped further ahead of now came from a clock since set back.
CLOCK_SKEW_S = 300.0
# A pass that waits this long for the lock leaves its change to a later pass.
LOCK_TIMEOUT_S = 0.5
# Stops only a runaway writer: 20 accounts read every 180 s fill about 60 MB.
MONTH_CAP_BYTES = 128 * 1024 * 1024
# A failure that repeats on every poll is logged as a warning at most this often.
_WARN_EVERY_S = 3600.0
# The last second every platform's gmtime spells, 2999-12-31 23:59:59 UTC (Windows' stops after
# 3000); a reset past it is treated as absent.
_MAX_EPOCH = 32503679999.0
# Every row starts with its stamp, so a reader can skip a line without parsing it.
_ROW_PREFIX = b'{"ts":"'
# Length of that stamp, YYYY-MM-DDTHH:MM:SSZ.
_STAMP_LEN = 20
# Month file names; anything else in the directory is left alone.
_MONTH_FILE = re.compile(r"usage-([0-9]{4})-(0[1-9]|1[0-2])\.jsonl")
# The two fields five_hour_resets reads, found in a row's documented key order.
_TAG_AND_H5_RESET = re.compile(rb'"tag":"([^"\\]+)".*?"h5_reset":"([^"\\]+)"')

# When each kind of warning was last logged (time.monotonic), per process.
_warned_at: dict[str, float] = {}


@dataclass(frozen=True)
class Reading:
    """One fresh usage reading of an account, as :func:`record` takes it.

    ``usage`` is the dict ``oauth.build_usage_result`` builds. ``ts`` is when
    the reading was taken and ``prev`` when this computer read the account
    before, None when unknown, both in Unix time.
    """

    slot: str
    email: str
    org_uuid: str
    usage: object
    ts: float
    prev: float | None = None


@dataclass(frozen=True)
class Window:
    """One window of a row: its percentage and its reset, either may be None."""

    pct: float | None
    reset: float | None


@dataclass(frozen=True)
class Row:
    """One recorded row, as :func:`read_rows` returns it.

    ``five_hour`` and ``seven_day`` are None when the reading had no such
    window, and ``scoped`` maps each per-model window's name to it. ``slot``
    is the slot that took the reading, None when unknown. Times are Unix
    time.
    """

    ts: float
    tag: str
    slot: int | None
    five_hour: Window | None
    seven_day: Window | None
    scoped: dict[str, Window]
    prev: float | None


class Point(NamedTuple):
    """One recorded reading of a per-model window, as :func:`scoped_points`
    returns it: when it was taken, its percentage and its reset, Unix time."""

    ts: float
    pct: float
    reset: float


def record(backup_root: Path, readings: Iterable[Reading], now: float) -> int:
    """Append a row for each reading that changed, and return how many.

    ``backup_root`` is cswap's backup root, whose ``history/`` holds the
    rows. ``now`` is the caller's clock, which judges a last row stamped
    ahead of it and the retention. Never raises: an error is logged and
    costs this pass's rows.
    """
    try:
        return _record(backup_root, readings, now)
    except Exception as exc:
        _warn("error", "Usage readings not recorded: %s", type(exc).__name__)
        _logger.debug("Usage readings not recorded", exc_info=True)
        return 0


def read_rows(backup_root: Path, since: float, until: float) -> list[Row]:
    """Return the rows stamped from ``since`` to ``until`` inclusive, oldest first.

    A line that does not parse, such as a torn one, is skipped, and so is a
    file that cannot be read. Takes no lock and never raises. Only the tests
    call it, to see what was recorded.
    """
    try:
        return _read(get_history_dir(backup_root), since, until)
    except Exception:
        _logger.debug("Usage readings not read", exc_info=True)
        return []


def first_row_at(backup_root: Path) -> float | None:
    """Return when the kept rows begin: the stamp of the oldest month's first row.

    Months that ended :data:`tokens.HISTORY_DAYS` ago are deleted, and a
    reading imported late can be older than rows written before it, so this
    is within an import's age of the oldest kept row. None when nothing is
    recorded. Never raises.
    """
    try:
        for _month, path in _month_files(get_history_dir(backup_root)):
            try:
                with open(path, "rb") as handle:
                    for line in handle:
                        row = _parse_row(line)
                        if row is not None:
                            return row.ts
            except OSError:
                continue
    except Exception:
        _logger.debug("Usage readings not read", exc_info=True)
    return None


def scoped_points(
    backup_root: Path,
    since: float,
    until: float,
    stop_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[tuple[str, str], list[Point]], float]:
    """Return each per-model window's readings stamped from ``since`` to
    ``until`` inclusive, and the time from which none is missing.

    Maps ``(identity tag, window name)`` to the readings of the rows that
    give that window a percentage and a reset, oldest first. Month files
    are read newest first; once ``clock()`` reaches ``stop_at``, between
    two of them, no older one is read, so the readings are complete only
    from the end of the newest month left unread; the newest month is
    always read. A line that does not parse, such as a torn one, is skipped,
    and so is a file that cannot be read. Takes no lock and never raises:
    no reading, complete from ``since``, on any error.
    """
    try:
        return _scoped_points(get_history_dir(backup_root), since, until, stop_at, clock)
    except Exception:
        _logger.debug("Usage readings not read", exc_info=True)
        return {}, since


def five_hour_resets(
    backup_root: Path, since: float, until: float
) -> dict[str, list[float]]:
    """Return the recorded 5-hour resets of the windows that start in a time range.

    Maps each identity tag to the distinct resets, rounded to the second and
    sorted, of its rows whose 5-hour window starts (the reset less five
    hours) at or after ``since`` and before ``until``. A reading is taken
    inside its window, so only rows stamped from ``since`` to five hours past
    ``until`` are read, and of each only its tag and 5-hour reset: the token
    ledger calls this inside its fold. Resets a few seconds apart are all
    kept. Takes no lock and never raises: {} on any error.
    """
    try:
        found: dict[str, set[float]] = {}
        for line in _stamped_lines(get_history_dir(backup_root), since, until + FIVE_HOUR_S):
            if not line.endswith(b"}\n"):
                continue  # torn: every row is written whole, with its newline
            match = _TAG_AND_H5_RESET.search(line)
            if match is None:
                continue
            reset = _reset_time(match.group(2).decode("ascii", "replace"))
            if reset is None:
                continue
            reset = float(round(reset))
            if since <= reset - FIVE_HOUR_S < until:
                found.setdefault(match.group(1).decode("ascii", "replace"), set()).add(reset)
        return {tag: sorted(resets) for tag, resets in found.items()}
    except Exception:
        _logger.debug("Usage readings not read", exc_info=True)
        return {}


# -- writing ------------------------------------------------------------------


def _record(backup_root: Path, readings: Iterable[Reading], now: float) -> int:
    """:func:`record` without its guard: take the lock, then write."""
    pending = []
    for reading in readings:
        windows = _windows(reading.usage)
        if windows and _number(reading.ts) is not None:
            pending.append((reading, windows))
    if not pending:
        return 0
    directory = get_history_dir(backup_root)
    make_private_dir(directory)
    lock = FileLock(directory / LOCK_FILENAME, timeout=LOCK_TIMEOUT_S)
    if not lock.acquire():
        _logger.debug("Usage readings: lock busy, the change waits for a later pass")
        return 0
    try:
        return _write(directory, pending, now)
    finally:
        lock.release()


def _write(directory: Path, pending: list[tuple[Reading, dict]], now: float) -> int:
    """Append the rows that are due, month by month, then save the state."""
    state_path = directory / STATE_FILENAME
    tags = _load_tags(state_path)
    last: dict[str, tuple[float, dict | None] | None] = {}
    months: dict[str, list[tuple[str, str, dict]]] = {}
    for reading, windows in sorted(pending, key=lambda item: item[0].ts):
        try:
            tag = identity_tag(reading.email, reading.org_uuid)
            if tag not in last:
                last[tag] = _last_row(tags.get(tag))
            if not _due(reading.ts, windows, last[tag], now):
                continue
            row = _row(reading, tag, windows)
            line = json.dumps(row, separators=(",", ":")) + "\n"
        except (ValueError, OverflowError, OSError) as exc:
            # A time or identity that cannot be spelled costs only this row.
            _logger.debug("Usage reading not recorded: %s", type(exc).__name__)
            continue
        entry = {"ts": reading.ts, "w": windows}
        months.setdefault(row["ts"][:7], []).append((tag, line, entry))
        last[tag] = (reading.ts, windows)

    written = 0
    for month in sorted(months):
        rows = months[month]
        path = directory / f"usage-{month}.jsonl"
        try:
            appended, created = _append(
                path, "".join(line for _tag, line, _entry in rows).encode("utf-8")
            )
        except OSError as exc:
            _warn("error", "Usage readings not recorded: %s", type(exc).__name__)
            _logger.debug("Usage readings not recorded", exc_info=True)
            continue
        if not appended:
            _warn("full", "Usage readings not recorded: %s is full", path.name)
            continue
        if created:
            _prune(directory, now)
        written += len(rows)
        for tag, _line, entry in rows:
            tags[tag] = entry
    if written:
        horizon = now - HISTORY_DAYS * 86400
        kept = {}
        for tag, entry in tags.items():
            entry_last = _last_row(entry)
            if entry_last is not None and entry_last[0] >= horizon:
                kept[tag] = entry
        atomic_write_json(state_path, {"version": STATE_VERSION, "tags": kept})
    return written


def _due(
    ts: float, windows: dict, last: tuple[float, dict | None] | None, now: float
) -> bool:
    """Whether a reading gets a row (module docstring, what counts as a change)."""
    if last is None or last[0] > now + CLOCK_SKEW_S:
        return True
    last_ts, last_windows = last
    if ts <= last_ts:
        return False
    return ts - last_ts >= HEARTBEAT_S or _changed(windows, last_windows)


def _changed(new: dict, old: dict | None) -> bool:
    """Whether a reading's windows differ from the last row's; a damaged
    state entry (None) counts as a change."""
    if old is None or new.keys() != old.keys():
        return True
    pairs = [(new[key], old[key]) for key in ("h5", "d7") if key in new]
    if "models" in new:
        if new["models"].keys() != old["models"].keys():
            return True
        pairs.extend(
            (window, old["models"][name]) for name, window in new["models"].items()
        )
    return any(_window_changed(window, before) for window, before in pairs)


def _window_changed(window: tuple, before: tuple) -> bool:
    """Whether one window moved: another whole percent, a figure or a reset
    that appeared or went, or a reset more than RESET_TOLERANCE_S away."""
    (pct, reset), (old_pct, old_reset) = window, before
    if (pct is None) != (old_pct is None) or (reset is None) != (old_reset is None):
        return True
    if pct is not None and math.floor(pct) != math.floor(old_pct):
        return True
    return reset is not None and abs(reset - old_reset) > RESET_TOLERANCE_S


def _windows(usage: object) -> dict:
    """A reading's windows as rows keep them, each as ``(pct, reset)``.

    ``{"h5": ..., "d7": ..., "models": {name: ...}}`` with a key only for a
    window the reading has; empty when it has none (no usage, or spend
    only).
    """
    if not isinstance(usage, dict):
        return {}
    out: dict = {}
    for key, name in (("five_hour", "h5"), ("seven_day", "d7")):
        window = usage.get(key)
        if isinstance(window, dict):
            out[name] = (_pct(window.get("pct")), _reset(window.get("resets_at")))
    models: dict[str, tuple] = {}
    scoped = usage.get("scoped")
    if isinstance(scoped, list):
        for window in scoped:
            if not isinstance(window, dict):
                continue
            name = window.get("name")
            if isinstance(name, str) and name and name not in models:
                models[name] = (_pct(window.get("pct")), _reset(window.get("resets_at")))
    if models:
        out["models"] = models
    return out


def _row(reading: Reading, tag: str, windows: dict) -> dict:
    """The row of a reading, keys in the documented order."""
    row: dict = {"ts": _iso(reading.ts), "tag": tag}
    slot = reading.slot
    if isinstance(slot, str) and slot.isascii() and slot.isdigit():
        row["acct"] = int(slot)
    for key in ("h5", "d7"):
        if key in windows:
            pct, reset = windows[key]
            row[key] = _pct_value(pct)
            if reset is not None:
                row[f"{key}_reset"] = _iso(reset)
    if "models" in windows:
        models: dict = {}
        for name, (pct, reset) in windows["models"].items():
            models[name] = {"pct": _pct_value(pct)}
            if reset is not None:
                models[name]["reset"] = _iso(reset)
        row["models"] = models
    prev = _number(reading.prev)
    if prev is not None and 0 <= prev < reading.ts:
        row["prev"] = _iso(prev)
    return row


def _append(path: Path, data: bytes) -> tuple[bool, bool]:
    """Append whole rows to a month file.

    Returns ``(appended, created)``: appended is False when the file has
    reached MONTH_CAP_BYTES, and created says the file was empty before. A
    file whose last line is torn gets a newline first, so the torn line
    cannot swallow the first row.
    """
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size >= MONTH_CAP_BYTES:
            return False, False
        if size:
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                data = b"\n" + data
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise OSError(f"no progress appending to {path.name}")
            view = view[count:]
        # On disk before the state that names these rows is.
        os.fsync(fd)
        return True, size == 0
    finally:
        os.close(fd)


def _prune(directory: Path, now: float) -> None:
    """Delete the month files that ended HISTORY_DAYS or more before now."""
    horizon = now - HISTORY_DAYS * 86400
    for month, path in _month_files(directory):
        if _month_end(month) <= horizon:
            try:
                path.unlink()
            except OSError:
                _logger.debug("Usage readings: %s not pruned", path.name, exc_info=True)


def _load_tags(path: Path) -> dict:
    """The state's entries by tag; empty when the file is missing,
    unreadable or of another version."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        return {}
    tags = state.get("tags")
    return tags if isinstance(tags, dict) else {}


def _last_row(entry: object) -> tuple[float, dict | None] | None:
    """A state entry as ``(ts, windows)``.

    None when it has no usable stamp, and windows None when they are not in
    the shape :func:`_windows` builds.
    """
    if not isinstance(entry, dict):
        return None
    ts = _number(entry.get("ts"))
    if ts is None:
        return None
    return ts, _stored_windows(entry.get("w"))


def _stored_windows(value: object) -> dict | None:
    """Windows read back from the state, or None when damaged."""
    if not isinstance(value, dict):
        return None
    out: dict = {}
    for key, raw in value.items():
        if key in ("h5", "d7"):
            pair = _stored_pair(raw)
            if pair is None:
                return None
            out[key] = pair
        elif key == "models" and isinstance(raw, dict) and raw:
            models = {name: _stored_pair(item) for name, item in raw.items()}
            if None in models.values():
                return None
            out[key] = models
        else:
            return None
    return out


def _stored_pair(raw: object) -> tuple[float | None, float | None] | None:
    """A stored ``[pct, reset]``, or None when it is not two numbers or nulls."""
    if not isinstance(raw, list) or len(raw) != 2:
        return None
    pair = []
    for item in raw:
        number = None if item is None else _number(item)
        if item is not None and number is None:
            return None
        pair.append(number)
    return pair[0], pair[1]


def _warn(kind: str, message: str, *args: object) -> None:
    """Log a warning at most once per _WARN_EVERY_S for each kind, else at
    debug level, so a failure that repeats on every poll does not flood the
    log."""
    now = time.monotonic()
    last = _warned_at.get(kind)
    if last is None or now - last >= _WARN_EVERY_S:
        _warned_at[kind] = now
        _logger.warning(message, *args)
    else:
        _logger.debug(message, *args)


# -- reading ------------------------------------------------------------------


def _read(directory: Path, since: float, until: float) -> list[Row]:
    """:func:`read_rows` without its guard."""
    rows: list[Row] = []
    for line in _stamped_lines(directory, since, until):
        row = _parse_row(line)
        if row is not None and since <= row.ts <= until:
            rows.append(row)
    rows.sort(key=lambda row: row.ts)
    return rows


def _stamped_lines(directory: Path, since: float, until: float) -> Iterable[bytes]:
    """Yield the lines whose stamp lies from ``since`` to ``until``, to the
    second, unparsed, month by month. A file that cannot be read is skipped
    whole."""
    low = _iso(math.floor(_clamp(since)))
    high = _iso(math.ceil(_clamp(until)))
    for month, path in _month_files(directory):
        if low[:7] <= month <= high[:7]:
            yield from _lines_in(path, low.encode("ascii"), high.encode("ascii"))


def _lines_in(path: Path, low: bytes, high: bytes) -> list[bytes]:
    """The lines of the month file ``path`` whose stamp lies from ``low`` to
    ``high`` (both spelled as rows spell them), unparsed; none when the file
    cannot be read."""
    start = len(_ROW_PREFIX)
    end = start + _STAMP_LEN
    try:
        with open(path, "rb") as handle:
            return [line for line in handle if line.startswith(_ROW_PREFIX) and low <= line[start:end] <= high]
    except OSError:
        _logger.debug("Usage readings: %s not read", path.name, exc_info=True)
        return []


def _scoped_points(
    directory: Path, since: float, until: float, stop_at: float | None, clock: Callable[[], float]
) -> tuple[dict[tuple[str, str], list[Point]], float]:
    """:func:`scoped_points` without its guard."""
    low = _iso(math.floor(_clamp(since)))
    high = _iso(math.ceil(_clamp(until)))
    months = [(month, path) for month, path in _month_files(directory) if low[:7] <= month <= high[:7]]
    found: dict[tuple[str, str], list[Point]] = {}
    complete_from = since
    for n, (month, path) in enumerate(reversed(months)):
        if n and stop_at is not None and clock() >= stop_at:
            complete_from = _month_end(month)
            break
        for line in _lines_in(path, low.encode("ascii"), high.encode("ascii")):
            # Only a row with a per-model window is parsed.
            scoped = _scoped_windows(line) if b'"models":' in line else None
            if scoped is None or not since <= scoped[1] <= until:
                continue
            tag, ts, windows = scoped
            for name, pct, reset in windows:
                found.setdefault((tag, name), []).append(Point(ts, pct, reset))
    for points in found.values():
        points.sort(key=attrgetter("ts"))
    return found, complete_from


def _scoped_windows(line: bytes) -> tuple[str, float, list[tuple[str, float, float]]] | None:
    """The tag, stamp and per-model windows with a percentage and a reset
    of the row on one line, read as :func:`_parse_row` reads them; None when
    the line is not a row with per-model windows."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    tag, models, ts = data.get("tag"), data.get("models"), _time(data.get("ts"))
    if not isinstance(tag, str) or not isinstance(models, dict) or ts is None:
        return None
    windows = []
    for name, window in models.items():
        if isinstance(window, dict):
            pct, reset = _number(window.get("pct")), _reset_time(window.get("reset"))
            if pct is not None and reset is not None:
                windows.append((name, pct, reset))
    return tag, ts, windows


def _parse_row(line: bytes) -> Row | None:
    """The row on one line, or None when the line is not one."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    tag, ts = data.get("tag"), _time(data.get("ts"))
    if not isinstance(tag, str) or ts is None:
        return None
    slot = data.get("acct")
    scoped: dict[str, Window] = {}
    models = data.get("models")
    if isinstance(models, dict):
        for name, window in models.items():
            if isinstance(window, dict):
                scoped[name] = Window(
                    _number(window.get("pct")), _reset_time(window.get("reset"))
                )
    return Row(
        ts=ts,
        tag=tag,
        slot=slot if isinstance(slot, int) and not isinstance(slot, bool) else None,
        five_hour=_row_window(data, "h5"),
        seven_day=_row_window(data, "d7"),
        scoped=scoped,
        prev=_time(data.get("prev")),
    )


def _row_window(data: dict, key: str) -> Window | None:
    """The ``h5`` or ``d7`` window of a parsed row, None when absent."""
    if key not in data:
        return None
    return Window(_number(data[key]), _reset_time(data.get(f"{key}_reset")))


def _month_files(directory: Path) -> list[tuple[str, Path]]:
    """The month files in ``directory`` as ``(YYYY-MM, path)``, oldest first."""
    found = []
    for path in directory.glob("usage-*.jsonl"):
        match = _MONTH_FILE.fullmatch(path.name)
        if match:
            found.append((f"{match.group(1)}-{match.group(2)}", path))
    return sorted(found)


def _month_end(month: str) -> float:
    """The first instant of the UTC month after ``month`` (``YYYY-MM``)."""
    year, number = int(month[:4]), int(month[5:7])
    year, number = (year + 1, 1) if number == 12 else (year, number + 1)
    try:
        return datetime(year, number, 1, tzinfo=timezone.utc).timestamp()
    except ValueError:  # a year datetime cannot spell: never pruned
        return math.inf


# -- values -------------------------------------------------------------------


def _iso(epoch: float) -> str:
    """A Unix time as rows spell it, ``YYYY-MM-DDTHH:MM:SSZ`` (json_output's form)."""
    return (
        datetime.fromtimestamp(epoch, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _clamp(epoch: float) -> float:
    """A Unix time brought within what :func:`_iso` can spell."""
    return min(max(epoch, 0.0), _MAX_EPOCH)


def _number(value: object) -> float | None:
    """A finite number as a float, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _pct(value: object) -> float | None:
    """A window's percentage as rows keep it: hundredths at most, None when
    the window came without a figure."""
    number = _number(value)
    return None if number is None else round(number, 2)


def _pct_value(pct: float | None) -> float | int | None:
    """A kept percentage as a row spells it: an int when whole."""
    return int(pct) if pct is not None and pct.is_integer() else pct


def _reset(value: object) -> float | None:
    """A window's ``resets_at`` as rows keep it: Unix time rounded to the
    second, None when absent or unreadable."""
    if not isinstance(value, str):
        return None
    parsed = parse_reset_ts(value)
    if parsed is None or not 0 <= parsed <= _MAX_EPOCH:
        return None
    return float(round(parsed))


def _time(value: object) -> float | None:
    """A row's ``ts`` or ``prev`` as Unix time, None when not a time."""
    return parse_reset_ts(value) if isinstance(value, str) else None


def _reset_time(value: object) -> float | None:
    """A row's reset as Unix time, None when not a time; one reset repeats
    over many rows, so its parse is cached."""
    return _cached_time(value) if isinstance(value, str) else None


@functools.lru_cache(maxsize=4096)
def _cached_time(text: str) -> float | None:
    """:func:`poll_policy.parse_reset_ts`, cached."""
    return parse_reset_ts(text)
