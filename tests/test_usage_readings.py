"""The usage reading recorder (usage_readings.py).

Every test writes to a temporary backup root with made-up accounts.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import threading
import time
from datetime import datetime, timezone

import pytest

from claude_swap import subscription, tokens, usage_readings
from claude_swap.locking import FileLock
from claude_swap.usage_readings import HEARTBEAT_S, Reading, Window

EMAIL = "alice@example.com"
ORG = "made-up-org-0f3a"
TAG = tokens.identity_tag(EMAIL, ORG)


def _at(text: str) -> float:
    """A UTC time written in ISO 8601, as Unix time."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


T0 = _at("2026-12-14T09:12:03Z")
H5_RESET = "2026-12-14T13:10:00.412+00:00"
D7_RESET = "2026-12-15T09:00:00+00:00"


def _window(pct, resets_at=None) -> dict:
    """One window as oauth.build_usage_result stores it."""
    window = {"pct": pct}
    if resets_at is not None:
        # Derived display strings the recorder does not keep.
        window["resets_at"], window["countdown"], window["clock"] = resets_at, "4h", "13:10"
    return window


def _usage(h5=(61.0, H5_RESET), d7=(73.0, D7_RESET), fable=(99.0, D7_RESET)) -> dict:
    """A usage dict in oauth.build_usage_result's shape; a None window is absent."""
    usage: dict = {}
    if h5 is not None:
        usage["five_hour"] = _window(*h5)
    if d7 is not None:
        usage["seven_day"] = _window(*d7)
    if fable is not None:
        usage["scoped"] = [{"name": "Fable", **_window(*fable)}]
    return usage


def _reading(ts: float, usage, slot: str = "8", prev: float | None = None) -> Reading:
    return Reading(slot, EMAIL, ORG, usage, ts, prev)


def _record(root, *readings: Reading) -> int:
    """Record one pass, its clock at the newest reading."""
    return usage_readings.record(root, readings, max(r.ts for r in readings))


def _dir(root):
    """The folder the recorder keeps its files in."""
    return root / "history"


def _month(root, month: str = "2026-12"):
    return _dir(root) / f"usage-{month}.jsonl"


def _rows(root, month: str = "2026-12") -> list[dict]:
    return [json.loads(line) for line in _month(root, month).read_bytes().splitlines()]


def _state(root) -> bytes:
    return (_dir(root) / usage_readings.STATE_FILENAME).read_bytes()


@pytest.fixture
def root(tmp_path):
    """A backup root, made by the first row written."""
    return tmp_path / "cswap"


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch):
    """Each test starts with no warning logged, as a new process does."""
    monkeypatch.setattr(usage_readings, "_warned_at", {})


def test_a_first_reading_writes_one_row_in_the_documented_shape(root):
    usage = _usage()
    usage["spend"] = {"used": 1.0, "limit": 10.0, "pct": 10.0, "currency": "USD"}
    reading = _reading(T0, usage, prev=_at("2026-12-14T09:07:01Z"))

    assert usage_readings.record(root, [reading], T0) == 1

    assert _month(root).read_bytes() == (
        b'{"ts":"2026-12-14T09:12:03Z","tag":"' + TAG.encode() + b'","acct":8,'
        b'"h5":61,"h5_reset":"2026-12-14T13:10:00Z","d7":73,'
        b'"d7_reset":"2026-12-15T09:00:00Z",'
        b'"models":{"Fable":{"pct":99,"reset":"2026-12-15T09:00:00Z"}},'
        b'"prev":"2026-12-14T09:07:01Z"}\n'
    )
    # The tag the token ledger credits the account's slot by.
    roster = tokens.Roster({"8": subscription.identity_key(EMAIL, ORG)})
    assert TAG == roster.tags()["8"]
    directory = _dir(root)
    assert sorted(p.name for p in directory.iterdir()) == [
        ".usage-readings.lock", "usage-2026-12.jsonl", "usage-state.json",
    ]
    if sys.platform != "win32":
        assert stat.S_IMODE(_month(root).stat().st_mode) == 0o600
        assert stat.S_IMODE((directory / "usage-state.json").stat().st_mode) == 0o600
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_an_unchanged_reading_waits_for_the_six_hour_heartbeat(root):
    usage = _usage()
    assert _record(root, _reading(T0, usage)) == 1
    assert _record(root, _reading(T0 + 60, usage)) == 0
    assert _record(root, _reading(T0 + HEARTBEAT_S - 1, usage)) == 0
    assert _record(root, _reading(T0 + HEARTBEAT_S, usage)) == 1

    first, heartbeat = _rows(root)
    assert heartbeat.pop("ts") == "2026-12-14T15:12:03Z"
    first.pop("ts")
    assert heartbeat == first


def test_a_new_whole_percent_writes_a_row_and_a_fraction_does_not(root):
    steps = [
        # (5h %, Fable %, rows written)
        (61.234, 99.0, 1),
        (61.97, 99.0, 0),
        (62.0, 99.0, 1),
        (62.0, 99.99, 0),
        (62.0, 100.0, 1),
    ]
    for n, (h5, fable, rows) in enumerate(steps):
        usage = _usage(h5=(h5, H5_RESET), fable=(fable, D7_RESET))
        assert _record(root, _reading(T0 + 60 * n, usage)) == rows, (h5, fable)

    assert [(row["h5"], row["models"]["Fable"]["pct"]) for row in _rows(root)] == [
        (61.23, 99), (62, 99), (62, 100),
    ]


def test_reset_jitter_is_no_change_but_a_new_or_missing_reset_is(root):
    resets = [
        ("2026-12-14T13:10:00.412+00:00", 1),
        # Sub-second jitter, and a whole minute away: the same reset.
        ("2026-12-14T13:09:59.300+00:00", 0),
        ("2026-12-14T13:11:00.400+00:00", 0),
        # The next window.
        ("2026-12-14T18:10:00.100+00:00", 1),
    ]
    for n, (resets_at, rows) in enumerate(resets):
        usage = _usage(h5=(61.0, resets_at))
        assert _record(root, _reading(T0 + 60 * n, usage)) == rows, resets_at
    # No window open: the reset is gone.
    assert _record(root, _reading(T0 + 300, _usage(h5=(0.0, None)))) == 1

    rows = _rows(root)
    assert [row.get("h5_reset") for row in rows] == [
        "2026-12-14T13:10:00Z", "2026-12-14T18:10:00Z", None,
    ]
    assert rows[-1]["h5"] == 0 and "h5_reset" not in rows[-1]



def test_a_reset_that_appears_on_an_unchanged_figure_writes_a_row(root):
    # A 5-hour window opens at 0%: only its reset is new.
    assert _record(root, _reading(T0, _usage(h5=(0.0, None)))) == 1
    assert _record(root, _reading(T0 + 60, _usage(h5=(0.0, H5_RESET)))) == 1
    assert [row.get("h5_reset") for row in _rows(root)] == [None, "2026-12-14T13:10:00Z"]


def test_per_model_windows_that_change_names_write_a_row_each(root):
    def scoped(*names):
        return {**_usage(fable=None), "scoped": [{"name": name, **_window(5.0, D7_RESET)} for name in names]}

    sequence = [("Fable",), ("Opus",), ("Fable", "Opus"), ("Fable",)]
    for n, names in enumerate(sequence):
        assert _record(root, _reading(T0 + 60 * n, scoped(*names))) == 1, names
    assert [sorted(row["models"]) for row in _rows(root)] == [sorted(names) for names in sequence]


def test_a_window_that_appears_or_disappears_writes_a_row(root):
    steps = [
        _usage(fable=None),
        _usage(),  # Fable appears
        _usage(d7=None),  # the weekly window is gone
        _usage(h5=(None, H5_RESET), d7=None),  # reported without a figure
        _usage(h5=(None, H5_RESET), d7=None),
    ]
    written = [_record(root, _reading(T0 + 60 * n, usage)) for n, usage in enumerate(steps)]
    assert written == [1, 1, 1, 1, 0]

    rows = _rows(root)
    assert "models" not in rows[0]
    assert rows[1]["models"] == {"Fable": {"pct": 99, "reset": "2026-12-15T09:00:00Z"}}
    assert "d7" not in rows[2] and "d7_reset" not in rows[2]
    assert rows[3]["h5"] is None and rows[3]["h5_reset"] == "2026-12-14T13:10:00Z"

    # A scoped entry without a name is no window; one without a figure is null.
    odd = _usage(h5=None, d7=None, fable=None)
    odd["scoped"] = [{"name": "", "pct": 5.0}, {"pct": 5.0}, "junk", {"name": "Opus", "pct": "x"}]
    assert _record(root, _reading(T0 + 600, odd)) == 1
    assert _rows(root)[-1]["models"] == {"Opus": {"pct": None}}


def test_a_reading_older_than_the_last_row_is_not_written(root):
    assert _record(root, _reading(T0, _usage())) == 1
    # A cswap import-usage reading taken before the row this computer wrote.
    late = _reading(T0 - 30, _usage(h5=(70.0, H5_RESET)))
    assert usage_readings.record(root, [late], T0) == 0
    same_time = _reading(T0, _usage(h5=(70.0, H5_RESET)))
    assert usage_readings.record(root, [same_time], T0) == 0
    assert len(_rows(root)) == 1


def test_a_last_row_stamped_by_a_clock_that_ran_ahead_is_ignored(root):
    ahead = T0 + 2 * 3600
    assert usage_readings.record(root, [_reading(ahead, _usage())], ahead) == 1
    # The clock was set back two hours: the last row lies in the future.
    assert usage_readings.record(root, [_reading(T0, _usage())], T0) == 1
    assert usage_readings.record(root, [_reading(T0 + 60, _usage())], T0 + 60) == 0
    assert [row["ts"] for row in _rows(root)] == [
        "2026-12-14T11:12:03Z", "2026-12-14T09:12:03Z",
    ]


@pytest.mark.parametrize("usage", [
    None,
    {"spend": {"used": 1.0, "limit": 10.0, "pct": 10.0, "currency": "USD"}},
    {"rejected": {"retry_after_s": 60, "resets_at": None}},
])
def test_a_reading_with_no_window_writes_nothing_and_creates_nothing(root, usage):
    assert usage_readings.record(root, [_reading(T0, usage)], T0) == 0
    assert not root.exists()


def test_rows_carry_no_email_or_organization(root):
    readings = [
        Reading("1", "alice@example.com", "made-up-org-0f3a", _usage(), T0),
        Reading("2", "bob@example.com", "", _usage(fable=None), T0, prev=T0 - 300),
    ]
    assert usage_readings.record(root, readings, T0) == 2
    later = [Reading(r.slot, r.email, r.org_uuid, r.usage, T0 + HEARTBEAT_S) for r in readings]
    assert usage_readings.record(root, later, T0 + HEARTBEAT_S) == 2

    files = list(_dir(root).iterdir())
    assert {p.name for p in files} == {".usage-readings.lock", "usage-state.json", "usage-2026-12.jsonl"}
    for path in files:
        content = path.read_bytes()
        for secret in (b"@", b"alice", b"bob", b"example.com", b"made-up-org"):
            assert secret not in content, (path.name, secret)


def test_rows_go_to_the_month_of_their_utc_time_and_old_months_are_pruned(root):
    directory = _dir(root)
    directory.mkdir(parents=True)
    for name in ("usage-2025-10.jsonl", "usage-2025-11.jsonl", "usage-notes.jsonl", "tokens.json"):
        (directory / name).write_bytes(b"{}\n")
    new_year = _at("2027-01-01T00:00:00Z")
    readings = [
        Reading("1", "alice@example.com", "", _usage(), new_year - 30),
        Reading("2", "bob@example.com", "", _usage(), new_year + 30),
    ]

    assert usage_readings.record(root, readings, new_year + 30) == 2

    assert [row["ts"] for row in _rows(root, "2026-12")] == ["2026-12-31T23:59:30Z"]
    assert [row["ts"] for row in _rows(root, "2027-01")] == ["2027-01-01T00:00:30Z"]
    # 2025-10 ended 426 days before, 2025-11 396 days before (HISTORY_DAYS is 400).
    assert tokens.HISTORY_DAYS == 400
    assert not (directory / "usage-2025-10.jsonl").exists()
    assert (directory / "usage-2025-11.jsonl").exists()
    assert (directory / "usage-notes.jsonl").exists()
    assert (directory / "tokens.json").read_bytes() == b"{}\n"  # the token ledger shares the folder


def test_a_full_month_takes_no_more_rows(root, monkeypatch, caplog):
    assert _record(root, _reading(T0, _usage())) == 1
    state = _state(root)
    monkeypatch.setattr(usage_readings, "MONTH_CAP_BYTES", 100)

    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        assert _record(root, _reading(T0 + 60, _usage(h5=(70.0, H5_RESET)))) == 0
        assert _record(root, _reading(T0 + 120, _usage(h5=(71.0, H5_RESET)))) == 0

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["Usage readings not recorded: usage-2026-12.jsonl is full"]
    assert _state(root) == state
    assert len(_rows(root)) == 1


@pytest.mark.parametrize("bad", ["time", "identity"])
def test_a_reading_that_cannot_be_spelled_costs_only_its_own_row(root, bad):
    if bad == "time":
        broken = _reading(1e12, _usage())  # past the latest time a row can carry
    else:
        broken = Reading("9", "\ud800@example.com", ORG, _usage(), T0)  # a lone surrogate
    written = usage_readings.record(root, [broken, _reading(T0, _usage())], T0)
    assert written == 1
    [row] = _rows(root)
    assert row["tag"] == TAG


@pytest.mark.parametrize(
    "case", ["history-is-a-file", "state-is-garbage", "state-entry-damaged", "tag-raises"]
)
def test_recording_never_raises(root, monkeypatch, case):
    directory = _dir(root)
    state_path = directory / usage_readings.STATE_FILENAME
    if case == "history-is-a-file":
        root.mkdir()
        directory.write_text("not a directory")
    elif case == "state-is-garbage":
        directory.mkdir(parents=True)
        state_path.write_bytes(b"\x00{not json")
    elif case == "state-entry-damaged":
        directory.mkdir(parents=True)
        damaged = {"ts": T0 - 60, "w": {"h5": "61"}}
        state_path.write_text(json.dumps({"version": 1, "tags": {TAG: damaged}}))
    else:
        def broken(email, org_uuid):
            raise RuntimeError("no tag")

        monkeypatch.setattr(usage_readings, "identity_tag", broken)

    written = usage_readings.record(root, [_reading(T0, _usage())], T0)

    if case in ("history-is-a-file", "tag-raises"):
        assert written == 0
        return
    assert written == 1
    entry = json.loads(state_path.read_text())["tags"][TAG]
    assert entry["ts"] == T0
    assert entry["w"]["h5"] == [61.0, _at("2026-12-14T13:10:00Z")]


def test_an_unwritable_month_file_is_skipped_without_raising(root):
    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("needs file permissions that bind this user")
    assert _record(root, _reading(T0, _usage())) == 1
    state = _state(root)
    _month(root).chmod(0o400)
    try:
        assert _record(root, _reading(T0 + 60, _usage(h5=(70.0, H5_RESET)))) == 0
        assert _state(root) == state
    finally:
        _month(root).chmod(0o600)
    assert _record(root, _reading(T0 + 120, _usage(h5=(70.0, H5_RESET)))) == 1


def test_a_held_lock_skips_the_batch_and_the_change_is_written_later(root):
    directory = _dir(root)
    holder = FileLock(directory / usage_readings.LOCK_FILENAME, timeout=0)
    assert holder.acquire()
    try:
        started = time.monotonic()
        assert _record(root, _reading(T0, _usage())) == 0
        assert time.monotonic() - started < 2.0
    finally:
        holder.release()
    assert not _month(root).exists()

    assert _record(root, _reading(T0, _usage())) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_pass_that_finds_the_lock_held_still_makes_the_folder_private(root):
    # Under a umask that leaves new folders readable by others, the holder's
    # lock creates history/ open, and the pass writes no state that would
    # narrow it.
    directory = _dir(root)
    umask = os.umask(0o022)
    try:
        holder = FileLock(directory / usage_readings.LOCK_FILENAME, timeout=0)
        assert holder.acquire()
    finally:
        os.umask(umask)
    try:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o755
        assert _record(root, _reading(T0, _usage())) == 0
    finally:
        holder.release()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_concurrent_recorders_write_one_row_per_change(root):
    reading = _reading(T0, _usage())
    barrier = threading.Barrier(8)
    written: list[int] = []

    def recorder():
        barrier.wait()
        written.append(usage_readings.record(root, [reading], T0))

    threads = [threading.Thread(target=recorder) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(written) == [0] * 7 + [1]
    assert len(_rows(root)) == 1


def test_a_torn_last_line_is_skipped_and_the_next_row_starts_on_its_own_line(root):
    assert _record(root, _reading(T0, _usage())) == 1
    with open(_month(root), "ab") as handle:
        handle.write(b'{"ts":"2026-12-14T09:13:03Z","tag":"' + TAG[:5].encode())

    assert _record(root, _reading(T0 + 120, _usage(h5=(70.0, H5_RESET)))) == 1

    first, torn, row, end = _month(root).read_bytes().split(b"\n")
    assert torn.startswith(b'{"ts":"2026-12-14T09:13:03Z"') and end == b""
    assert json.loads(row)["h5"] == 70
    rows = usage_readings.read_rows(root, T0 - 1, T0 + 3600)
    assert [r.five_hour.pct for r in rows] == [61.0, 70.0]


# The last second Windows' gmtime spells, 3000-12-31 23:59:59 UTC (Microsoft's _gmtime64 documentation).
_WINDOWS_LAST_SECOND = 32535215999.0


class _GmtimeTo3000(datetime):
    """A datetime whose fromtimestamp fails past 3000, as on Windows."""

    @classmethod
    def fromtimestamp(cls, t, tz=None):
        if t > _WINDOWS_LAST_SECOND:
            raise OSError(22, "Invalid argument")
        return super().fromtimestamp(t, tz)


def test_rows_are_read_up_to_any_time_where_gmtime_stops_after_3000(root, monkeypatch):
    monkeypatch.setattr(usage_readings, "datetime", _GmtimeTo3000)
    assert _record(root, _reading(T0, _usage())) == 1
    [row] = usage_readings.read_rows(root, 0, float("inf"))
    assert row.ts == T0


def test_read_rows_returns_the_range_oldest_first(tmp_path):
    root = tmp_path / "cswap"
    assert usage_readings.read_rows(root, 0, 2e9) == []
    assert usage_readings.first_row_at(root) is None

    december = _at("2026-12-01T01:00:00Z")
    november = _at("2026-11-30T23:00:00Z")
    alice = Reading("3", "alice@example.com", "", _usage(), december, prev=december - 300)
    carol = Reading("5", "carol@example.com", "", _usage(), december - 600)
    bob = Reading("12", "bob@example.com", "made-up-org-0f3a", _usage(h5=None, fable=None), november)
    # Newest first, each in its own pass, as late imports arrive.
    for reading in (alice, carol, bob):
        assert usage_readings.record(root, [reading], december) == 1

    tags = {
        tokens.identity_tag(r.email, r.org_uuid): name
        for r, name in ((alice, "alice"), (bob, "bob"), (carol, "carol"))
    }
    rows = usage_readings.read_rows(root, november, december)
    assert [(tags[r.tag], r.ts) for r in rows] == [
        ("bob", november), ("carol", december - 600), ("alice", december),
    ]
    bob_row, _carol_row, alice_row = rows
    week = Window(73.0, _at(D7_RESET))
    assert alice_row.five_hour == Window(61.0, _at("2026-12-14T13:10:00Z"))
    assert alice_row.seven_day == week
    assert alice_row.scoped == {"Fable": Window(99.0, _at(D7_RESET))}
    assert (alice_row.slot, alice_row.prev) == (3, december - 300)
    assert (bob_row.five_hour, bob_row.seven_day, bob_row.scoped) == (None, week, {})
    assert (bob_row.slot, bob_row.prev) == (12, None)

    assert [tags[r.tag] for r in usage_readings.read_rows(root, december - 600, december - 600)] == ["carol"]
    assert [tags[r.tag] for r in usage_readings.read_rows(root, december - 599, december + 60)] == ["alice"]
    assert usage_readings.read_rows(root, november + 1, december - 601) == []
    assert usage_readings.first_row_at(root) == november


def test_five_hour_resets_lists_each_account_s_distinct_resets_by_window_start(tmp_path):
    root = tmp_path / "cswap"
    assert usage_readings.five_hour_resets(root, 0, 2e9) == {}

    def h5(pct, resets_at):
        return _usage(h5=(pct, resets_at), fable=None)

    def reading(email, when, usage):
        return Reading("1", email, "", usage, _at(when))

    readings = [
        # One window, read on both sides of the month's end, its reset jittering.
        reading("alice@example.com", "2026-11-30T21:00:00Z", h5(10.0, "2026-12-01T01:10:00.412Z")),
        reading("alice@example.com", "2026-11-30T23:59:00Z", h5(20.0, "2026-12-01T01:09:59.300Z")),
        reading("alice@example.com", "2026-12-01T00:30:00Z", h5(30.0, "2026-12-01T01:10:00.200Z")),
        reading("alice@example.com", "2026-12-01T02:30:00Z", h5(5.0, "2026-12-01T07:00:00.600Z")),
        reading("bob@example.com", "2026-11-30T22:30:00Z", h5(1.0, "2026-12-01T03:20:00Z")),
        # No window open, and no 5-hour window at all.
        reading("carol@example.com", "2026-12-01T00:00:00Z", h5(0.0, None)),
        reading("dave@example.com", "2026-12-01T00:00:00Z", _usage(h5=None)),
    ]
    assert usage_readings.record(root, readings, _at("2026-12-01T02:30:00Z")) == 7
    alice, bob = (tokens.identity_tag(e, "") for e in ("alice@example.com", "bob@example.com"))
    with open(_month(root), "ab") as handle:
        handle.write(
            b'{"ts":"2026-12-01T00:40:00Z","tag":"' + alice.encode()
            + b'","h5":31,"h5_reset":"2026-12-01T05:40:00Z"'
        )

    everything = usage_readings.five_hour_resets(
        root, _at("2026-11-30T00:00:00Z"), _at("2026-12-02T00:00:00Z")
    )
    assert everything == {
        alice: [
            _at("2026-12-01T01:09:59Z"), _at("2026-12-01T01:10:00Z"),
            _at("2026-12-01T07:00:01Z"),
        ],
        bob: [_at("2026-12-01T03:20:00Z")],
    }
    # A window counts by its start, the reset less five hours: since is
    # inclusive, until exclusive.
    assert usage_readings.five_hour_resets(
        root, _at("2026-11-30T20:10:00Z"), _at("2026-12-01T02:00:01Z")
    ) == {alice: [_at("2026-12-01T01:10:00Z")], bob: [_at("2026-12-01T03:20:00Z")]}
    assert usage_readings.five_hour_resets(
        root, _at("2026-11-30T20:09:59Z"), _at("2026-11-30T22:20:00Z")
    ) == {alice: [_at("2026-12-01T01:09:59Z"), _at("2026-12-01T01:10:00Z")]}


_A, _B = "a1a1a1a1a1a1a1a1", "b2b2b2b2b2b2b2b2"
# Month files as a reader may find them, line by line: rows a writer
# appended, lines that are no row (one with a time where a row's stamp
# stands), a line a crash tore and the writer's next append ended, rows
# whose per-model windows are not objects, a last row without its newline,
# and a reset with a fraction.
_FIXED_MONTHS = {
    "2026-10": (
        f'{{"ts":"2026-10-31T22:00:00Z","tag":"{_A}","acct":1,"h5":10,"h5_reset":"2026-11-01T02:00:00Z",'
        f'"d7":3,"d7_reset":"2026-11-06T09:00:00Z"}}\n'
        f'{{"ts":"2026-10-31T23:59:59Z","tag":"{_B}","acct":2,"d7":40,"d7_reset":"2026-11-05T10:00:00Z",'
        f'"models":{{"Fable":{{"pct":55.5,"reset":"2026-11-05T10:00:00Z"}}}}}}\n'
    ),
    "2026-11": (
        f'{{"ts":"2026-11-01T00:00:00Z","tag":"{_A}","acct":1,"h5":15,"h5_reset":"2026-11-01T02:00:01Z",'
        f'"prev":"2026-10-31T22:00:00Z"}}\n'
        "not a row\n"
        f'{{"tz":"2026-11-01T01:00:00Z","tag":"{_A}","h5":2,"h5_reset":"2026-11-01T06:00:00Z"}}\n'
        f'{{"ts":"2026-11-01T01:30:00Z","tag":"{_B}","h5":null,"h5_reset":"2026-11-01T05:30:00Z"}}\n'
        f'{{"ts":"2026-11-01T02:00:00Z","tag":"{_A}","h5":20,"h5_re\n'
        f'{{"ts":"2026-11-01T03:00:00Z","tag":"{_A}","acct":1,"h5":1,"h5_reset":"2026-11-01T08:00:00Z"}}\n'
        f'{{"ts":"2026-11-01T03:30:00Z","tag":"{_A}","acct":1,"models":["Fable"]}}\n'
        f'{{"ts":"2026-11-01T04:00:00Z","tag":"{_B}","models":{{"Fable":null}}}}\n'
        f'{{"ts":"2026-11-30T23:59:59Z","tag":"{_B}","acct":2,"h5":30,"h5_reset":"2026-12-01T01:00:00Z",'
        f'"models":{{"Fable":{{"pct":60,"reset":"2026-12-03T10:00:00Z"}},"Opus 4.8":{{"pct":null}}}}}}\n'
        f'{{"ts":"2026-11-30T23:59:59Z","tag":"{_A}","h5":40,"h5_reset":"2026-12-01T03:59:59Z"}}'
    ),
    "2026-12": (
        f'{{"ts":"2026-12-01T00:00:00Z","tag":"{_A}","acct":3,"h5":45,"h5_reset":"2026-12-01T04:00:00Z","d7":50}}\n'
        f'{{"ts":"2026-12-01T00:00:00Z","tag":"{_B}","acct":"2","d7":41}}\n'
        "\n"
        f'{{"ts":"2026-12-01T06:00:00Z","tag":"{_B}","h5":5,"h5_reset":"2026-12-01T10:59:59.600Z"}}\n'
    ),
}


def _fixed_history(root) -> None:
    """Write :data:`_FIXED_MONTHS`, a month that cannot be opened (a
    folder), and files whose names are no month's, each holding a row."""
    directory = _dir(root)
    directory.mkdir(parents=True)
    for month, text in _FIXED_MONTHS.items():
        (directory / f"usage-{month}.jsonl").write_bytes(text.encode("ascii"))
    (directory / "usage-2026-09.jsonl").mkdir()
    stray = f'{{"ts":"2026-11-15T12:00:00Z","tag":"{_A}","h5":99,"h5_reset":"2026-11-15T16:00:00Z"}}\n'
    for name in ("usage-2026-13.jsonl", "usage-2026-11.jsonl.tmp", "notes.txt"):
        (directory / name).write_text(stray, encoding="ascii")


def test_the_readers_take_a_fixed_history_line_by_line(tmp_path):
    """What read_rows and five_hour_resets return from the fixed months:
    each reads the month files its range reaches, oldest first, and of them
    the lines stamped in that range, to the second; read_rows parses each
    such line whole, and five_hour_resets only a whole line's tag and 5-hour
    reset."""
    root = tmp_path / "cswap"
    _fixed_history(root)
    at = _at

    def row(ts, tag, slot=None, five_hour=None, seven_day=None, scoped=None, prev=None):
        return usage_readings.Row(at(ts), tag, slot, five_hour, seven_day, scoped or {}, prev and at(prev))

    rows = [
        row("2026-10-31T22:00:00Z", _A, 1, Window(10.0, at("2026-11-01T02:00:00Z")),
            Window(3.0, at("2026-11-06T09:00:00Z"))),
        row("2026-10-31T23:59:59Z", _B, 2, None, Window(40.0, at("2026-11-05T10:00:00Z")),
            {"Fable": Window(55.5, at("2026-11-05T10:00:00Z"))}),
        row("2026-11-01T00:00:00Z", _A, 1, Window(15.0, at("2026-11-01T02:00:01Z")),
            prev="2026-10-31T22:00:00Z"),
        row("2026-11-01T01:30:00Z", _B, None, Window(None, at("2026-11-01T05:30:00Z"))),
        row("2026-11-01T03:00:00Z", _A, 1, Window(1.0, at("2026-11-01T08:00:00Z"))),
        row("2026-11-01T03:30:00Z", _A, 1),
        row("2026-11-01T04:00:00Z", _B),
        row("2026-11-30T23:59:59Z", _B, 2, Window(30.0, at("2026-12-01T01:00:00Z")), None,
            {"Fable": Window(60.0, at("2026-12-03T10:00:00Z")), "Opus 4.8": Window(None, None)}),
        row("2026-11-30T23:59:59Z", _A, None, Window(40.0, at("2026-12-01T03:59:59Z"))),
        row("2026-12-01T00:00:00Z", _A, 3, Window(45.0, at("2026-12-01T04:00:00Z")), Window(50.0, None)),
        row("2026-12-01T00:00:00Z", _B, None, None, Window(41.0, None)),
        row("2026-12-01T06:00:00Z", _B, None, Window(5.0, at("2026-12-01T10:59:59.600Z"))),
    ]
    assert usage_readings.read_rows(root, 0, 2e9) == rows
    # From the last second of one month to the first of the next, both included.
    assert usage_readings.read_rows(root, at("2026-11-30T23:59:59Z"), at("2026-12-01T00:00:00Z")) == rows[7:11]
    assert usage_readings.read_rows(root, at("2026-10-31T23:59:59Z"), at("2026-11-01T00:00:00Z")) == rows[1:3]
    # A range that does not start or end on a whole second.
    assert usage_readings.read_rows(
        root, at("2026-11-01T00:00:00Z") + 0.5, at("2026-11-01T03:00:00Z") - 0.5
    ) == rows[3:4]
    assert usage_readings.read_rows(
        root, at("2026-11-01T00:00:00Z") - 0.5, at("2026-11-01T03:00:00Z") + 0.5
    ) == rows[2:5]
    # The folder named as a month, and a range between rows.
    assert usage_readings.read_rows(root, at("2026-09-01T00:00:00Z"), at("2026-09-30T23:59:59Z")) == []
    assert usage_readings.read_rows(root, at("2026-11-15T00:00:00Z"), at("2026-11-16T00:00:00Z")) == []

    assert usage_readings.five_hour_resets(root, 0, 2e9) == {
        _A: [at("2026-11-01T02:00:00Z"), at("2026-11-01T02:00:01Z"), at("2026-11-01T08:00:00Z"),
             at("2026-12-01T04:00:00Z")],
        _B: [at("2026-11-01T05:30:00Z"), at("2026-12-01T01:00:00Z"), at("2026-12-01T11:00:00Z")],
    }
    # A window counts by its start, since included and until not; the rows
    # read reach five hours past until, into the next month.
    assert usage_readings.five_hour_resets(
        root, at("2026-10-31T21:00:00Z"), at("2026-10-31T21:00:01Z")
    ) == {_A: [at("2026-11-01T02:00:00Z")]}
    assert usage_readings.five_hour_resets(
        root, at("2026-10-31T21:00:00Z"), at("2026-10-31T21:00:02Z")
    ) == {_A: [at("2026-11-01T02:00:00Z"), at("2026-11-01T02:00:01Z")]}
    assert usage_readings.five_hour_resets(
        root, at("2026-11-30T20:00:00Z"), at("2026-12-01T06:00:00Z")
    ) == {_A: [at("2026-12-01T04:00:00Z")], _B: [at("2026-12-01T01:00:00Z")]}
    assert usage_readings.five_hour_resets(
        root, at("2026-11-30T20:00:00Z"), at("2026-12-01T06:00:00Z") + 0.5
    ) == {_A: [at("2026-12-01T04:00:00Z")], _B: [at("2026-12-01T01:00:00Z"), at("2026-12-01T11:00:00Z")]}
    assert usage_readings.five_hour_resets(root, at("2026-09-01T00:00:00Z"), at("2026-09-30T00:00:00Z")) == {}


def _points_of(rows) -> dict:
    """The per-model readings of ``rows`` that have a percentage and a reset, by tag and name."""
    out: dict = {}
    for row in rows:
        for name, window in row.scoped.items():
            if window.pct is not None and window.reset is not None:
                out.setdefault((row.tag, name), []).append(usage_readings.Point(row.ts, window.pct, window.reset))
    return out


def _three_months(root) -> None:
    """Readings of three accounts over three months, recorded pass by pass:
    per-model windows that change, one without a figure, one without a
    reset, and readings with no per-model window."""
    def scoped(*windows):
        return [{"name": name, "pct": pct, **({"resets_at": reset} if reset else {})}
                for name, pct, reset in windows]

    start = _at("2026-10-20T00:00:00Z")
    for n in range(48):
        ts = start + n * 36 * 3600
        week = datetime.fromtimestamp(start + (n // 5 + 1) * 7 * 86400, timezone.utc).isoformat()
        readings = [
            Reading("1", "alice@example.com", "", {"scoped": scoped(("Fable", 10.0 + n % 5 * 20.5, week))}, ts),
            Reading("2", "bob@example.com", "made-up-org-0f3a", {"seven_day": {"pct": float(n % 7)}, "scoped": scoped(
                ("Fable", None if n % 4 == 0 else float(n % 9 * 11), week),
                ("Opus 4.8", float(n % 3 * 30), None if n % 5 == 0 else week))}, ts + 1),
            Reading("3", "carol@example.com", "", {"five_hour": {"pct": float(n % 6)}}, ts + 2),
        ]
        usage_readings.record(root, readings, ts + 2)


@pytest.mark.parametrize("history", ["recorded", "fixed"])
def test_scoped_points_are_the_per_model_readings_read_rows_gives(tmp_path, history):
    root = tmp_path / "cswap"
    (_three_months if history == "recorded" else _fixed_history)(root)
    ranges = [(0, 2e9), (_at("2026-11-01T00:00:00Z"), _at("2026-11-30T23:59:59Z")),
              (_at("2026-10-31T23:59:59Z") + 0.5, _at("2026-12-03T10:00:00Z") - 0.5)]
    for since, until in ranges:
        points, complete_from = usage_readings.scoped_points(root, since, until)
        assert points == _points_of(usage_readings.read_rows(root, since, until)), (since, until)
        assert complete_from == since
    every = usage_readings.scoped_points(root, 0, 2e9)[0]
    assert all(len(points) for points in every.values())
    if history == "recorded":
        names = {name for _tag, name in every}
        assert names == {"Fable", "Opus 4.8"} and sum(map(len, every.values())) > 60
    else:
        assert every == {(_B, "Fable"): [
            usage_readings.Point(_at("2026-10-31T23:59:59Z"), 55.5, _at("2026-11-05T10:00:00Z")),
            usage_readings.Point(_at("2026-11-30T23:59:59Z"), 60.0, _at("2026-12-03T10:00:00Z")),
        ]}


def test_scoped_points_read_the_newest_month_first_and_stop_between_months(tmp_path):
    root = tmp_path / "cswap"
    _three_months(root)
    assert [path.name for _month, path in usage_readings._month_files(_dir(root))] == [
        "usage-2026-10.jsonl", "usage-2026-11.jsonl", "usage-2026-12.jsonl",
    ]
    since, until = _at("2026-10-01T00:00:00Z"), _at("2027-01-01T00:00:00Z")
    rows = usage_readings.read_rows(root, since, until)
    calls = []

    def ticking():
        calls.append(len(calls) + 1)
        return float(len(calls))

    # The clock is read before each month but the newest: 1 before November, 2 before October.
    points, complete_from = usage_readings.scoped_points(root, since, until, stop_at=2.0, clock=ticking)
    assert calls == [1, 2] and complete_from == _at("2026-11-01T00:00:00Z")
    assert points == _points_of([row for row in rows if row.ts >= complete_from])
    # A stop already reached reads the newest month alone.
    points, complete_from = usage_readings.scoped_points(root, since, until, stop_at=0.0, clock=ticking)
    assert complete_from == _at("2026-12-01T00:00:00Z")
    assert points == _points_of([row for row in rows if row.ts >= complete_from]) != {}
    # A range that starts within the month left unread, and one of the newest month alone.
    for since_day, complete in (("2026-11-15", "2026-12-01"), ("2026-12-05", "2026-12-05")):
        later = _at(f"{since_day}T00:00:00Z")
        assert usage_readings.scoped_points(root, later, until, stop_at=0.0, clock=ticking)[1] == _at(
            f"{complete}T00:00:00Z")
    # Without a stop every month is read.
    calls.clear()
    assert usage_readings.scoped_points(root, since, until, clock=ticking) == (_points_of(rows), since)
    assert calls == []


def test_scoped_points_never_raise(tmp_path, monkeypatch):
    root = tmp_path / "cswap"
    _three_months(root)

    def fail(_directory):
        raise RuntimeError("listing failed")

    monkeypatch.setattr(usage_readings, "_month_files", fail)
    assert usage_readings.scoped_points(root, 5.0, 2e9) == ({}, 5.0)


def test_polling_stays_under_100_kib_a_day(root):
    accounts, interval, days = 15, 300, 2
    passes = days * 86400 // interval
    # Sized before anything is built: 8,640 readings of a few hundred bytes.
    assert passes * accounts == 8_640
    start = _at("2026-12-07T00:00:00Z")

    for n in range(passes):
        now = start + n * interval
        readings = [
            Reading(
                str(i + 1), f"user{i + 1}@example.com", "", _simulated(i, n, start, now),
                now, prev=None if n == 0 else now - interval,
            )
            for i in range(accounts)
        ]
        usage_readings.record(root, readings, now)

    size = sum(
        p.stat().st_size for p in _dir(root).glob("usage-*.jsonl")
    )
    assert 0 < size / days < 100 * 1024


def _simulated(account: int, n: int, start: float, now: float) -> dict:
    """One account's reading in the polling simulation.

    The 15 accounts take turns in use, two hours each. The one in use climbs
    10 % an hour in the 5-hour window its turn opens and 0.5 % an hour in its
    week; the others hold still, and their window closes five hours after
    their turn began. Odd accounts report hundredths, as the header probe
    does, and every reset jitters by under a second.
    """
    accounts, turn = 15, 7200
    jitter = ((n * 7 + account) % 13) / 10 - 0.9

    def iso(epoch: float) -> str:
        return datetime.fromtimestamp(epoch + jitter, timezone.utc).isoformat()

    def pct(value: float) -> float:
        return round(value, 2) if account % 2 else float(int(value))

    since_first_turn = now - start - account * turn
    turns, into = divmod(since_first_turn, turn * accounts) if since_first_turn >= 0 else (0, None)
    usage: dict = {}
    if into is not None and into < 5 * 3600:
        in_use = min(into, turn)
        usage["five_hour"] = _window(pct(10.0 * in_use / 3600), iso(now - into + 5 * 3600))
    else:
        usage["five_hour"] = _window(0.0)
    hours_used = (turns * turn + (min(into, turn) if into is not None else 0)) / 3600
    weekly = 10 + 0.5 * hours_used
    usage["seven_day"] = _window(pct(weekly), iso(start + 7 * 86400 + account * 3600))
    if account % 3 == 0:
        fable = pct(min(100.0, weekly * 1.3))
        usage["scoped"] = [{"name": "Fable", **_window(fable, iso(start + 7 * 86400))}]
    return usage
