"""Byte-for-byte goldens of ``cswap tokens`` and its graph.

Each case runs ``cswap tokens`` end to end (``cli._tokens_command``) in the
temporary home, over made-up transcripts and switch log lines, checks that
it writes nothing to stderr and compares what it prints with its file under
``tests/goldens/graph``: the report and its ``--json`` in each argument form
the command takes, past the default ``--limit`` and at the edges of the
window, while the read is complete, still reading, failed or without
transcripts, in colour and on a terminal, and ``--help`` 100 columns wide;
and ``--graph`` over the stored usage readings, piped and on a terminal,
from 40 to 200 columns, with colour in each palette and turned off by
``NO_COLOR``, for one account and for twelve or thirteen, over histories of
none, 20 and 400 days, while the read is complete, still reading, failed or
without transcripts, with no account at all, and with past 5-hour windows
rebuilt from requests that the recorded readings confirm for one account
and not for another; the graph's ``--json``, and ``--tall`` for one
account, in most of those states; and ``--quota`` over ten weeks of usage
readings recorded every two hours, in those states, with the read of the
readings cut, with readings of a day or of none, and with ``tokens.show``
off. The clocks and the time zone are those
of ``tests/test_display_goldens.py``, whose builder writes the scenarios;
the goldens and their update variable are this module's own.

A ``.txt`` golden ends every line in ``|``, so trailing blanks stay visible,
and writes each ESC byte as the four characters ``\\x1b``. A ``.json``
golden holds the document as the command prints it.

To accept a change to the output, run::

    CSWAP_GRAPH_GOLDENS_UPDATE=1 uv run pytest tests/test_graph_goldens.py -n 0

It rewrites each golden the run renders differently, or writes it for a new
case, and fails that case, so the run lists them for review.

The cases that run the report are skipped where ``time.tzset`` is missing,
that is on Windows.
"""

import difflib
import os
import shutil
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from rich.style import Style

from claude_swap import cli, json_output, list_view, printer, switcher, tokens, usage_readings
from claude_swap.token_series import five_hour_bounds
from claude_swap.usage_store import UsageStore
from tests import test_display_goldens as display
from tests.test_display_goldens import frozen  # noqa: F401 - the fixture, used by name

GOLDENS = Path(__file__).parent / "goldens" / "graph"
UPDATE_VARIABLE = "CSWAP_GRAPH_GOLDENS_UPDATE"

NOW, M, H, D, MIL = display.NOW, display.M, display.H, display.D, display.MIL
Acct, Req, Scenario = display.Acct, display.Req, display.Scenario

needs_tzset = pytest.mark.skipif(not hasattr(time, "tzset"), reason="the time zone needs time.tzset")


# -- Made-up history ----------------------------------------------------------


def _log(sw, at: float, message: str) -> None:
    """Append one line to claude-swap.log, stamped ``at`` seconds from NOW in local time."""
    stamp = datetime.fromtimestamp(NOW + at)
    with open(sw.backup_dir / "claude-swap.log", "a", encoding="utf-8") as log:
        log.write(f"{stamp:%Y-%m-%d %H:%M:%S},000 - INFO - {message}\n")


def _tool_result(at: float) -> dict:
    """A tool's output carried back to the model: no prompt, but it sends the next request."""
    return {"type": "user", "timestamp": display.iso(NOW + at),
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}}


def _transcript(path: Path, records: list[dict], last: float) -> None:
    """Write ``records``, the file modified two seconds after ``last`` (from NOW)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(display._line(record) for record in records), encoding="utf-8")
    os.utime(path, (NOW + last + 2, NOW + last + 2))


def _switches() -> Scenario:
    """Two accounts today and slot 3's, removed since, over the last five days.

    Slot 3's requests count as ``?``, and the last switch lands half a
    minute before a request.
    """
    accounts = (Acct("1", "one@example.com", "org-one"), Acct("2", "two@example.com", "org-two"))
    intervals = (
        (-5 * D, "1", (Req(-5 * D + 10 * M, inp=1_200, cache_read=3 * MIL, out=40_000),)),
        (-3 * D, "3", (Req(-3 * D + 10 * M, display.FABLE, inp=800, cache_read=2 * MIL, out=25_000),)),
        (-2 * D, "2", (Req(-2 * D + 10 * M, inp=500, cache_read=MIL, out=9_000),)),
        (-20 * H, "1", (Req(-19 * H, display.OPUS_48, inp=300, cache_read=400_000, out=3_000),)),
        # Sent half a minute after the switch.
        (-2 * H, "2", (Req(-2 * H + 30, inp=250, cache_read=150_000, cache_write=2_000, out=1_500),)),
    )
    return Scenario(accounts, "2", intervals)


def _build_switches(home: Path, monkeypatch):
    """The ``_switches`` scenario, plus the transcripts its intervals do not write.

    A prompt the switch 20 hours ago splits between slots 2 and 1, a
    subagent of slot 3's session, and a session in a project whose folder
    name is longer than the report's column. All of it is read before the
    command runs.
    """
    sw = display.build(home, _switches(), monkeypatch)
    _log(sw, -2 * D + H, "Removed account 3: gone@example.com")
    project = display._project(home)
    _transcript(project / "split.jsonl", [
        display._prompt(NOW - 20 * H - 40),
        display._reply(NOW - 20 * H - 39, "split-1", Req(0, inp=600, cache_read=900_000, out=4_000)),
        _tool_result(-20 * H + 20),
        display._reply(NOW - 20 * H + 21, "split-2",
                       Req(0, display.FABLE, inp=200, cache_read=700_000, out=6_000)),
    ], -20 * H + 21)
    _transcript(project / "s01" / "subagents" / "agent-a.jsonl", [
        {**display._prompt(NOW - 3 * D + 11 * M), "message": {"role": "user", "content": "the parent's task"}},
        display._reply(NOW - 3 * D + 11 * M + 1, "sub-1",
                       Req(0, display.FABLE, inp=400, cache_read=1_500_000, out=12_000)),
    ], -3 * D + 11 * M + 1)
    long_name = "/home/u/a-much-longer-project-name"
    _transcript(home / ".claude" / "projects" / "-home-u-a-much-longer-project-name" / "long.jsonl", [
        {**display._prompt(NOW - 30 * H), "cwd": long_name},
        display._reply(NOW - 30 * H + 1, "long-1",
                       Req(0, display.OPUS_48, inp=700, cache_read=2_500_000, out=30_000)),
    ], -30 * H + 1)
    tokens.ledger_for(sw.backup_dir).refresh(sw.token_roster(), force=True)
    return sw


def _busy() -> Scenario:
    """Thirty prompts of one request each over the last 23 hours, more than
    the report lists by default, each of a size of its own."""
    requests = tuple(Req(-23 * H + k * 45 * M, inp=1_000 * (k + 1), cache_read=10_000 * (k + 1),
                         out=100 * (k + 1)) for k in range(30))
    return Scenario((Acct("1", "one@example.com", "org-one"),), "1", ((-24 * H, "1", requests),))


def _edges() -> Scenario:
    """A request at the start of the 24-hour and of the 192-hour window, and
    one a minute before and after each, each of a size of its own."""
    sent_at = (-192 * H - M, -192 * H, -192 * H + M, -24 * H - M, -24 * H, -24 * H + M)
    requests = tuple(Req(at, inp=(6 - n) * 100_000, out=(6 - n) * 1_000) for n, at in enumerate(sent_at))
    return Scenario((Acct("1", "one@example.com", "org-one"),), "1", ((-193 * H, "1", requests),))


def _year() -> Scenario:
    """Twelve accounts over 400 days of history, each in turn for fourteen
    hours with three requests of sizes of their own: a Max account with two
    per-model windows, one of them on its own reset, Team with and without
    a weekly window, Ultra, Pro and Enterprise, a reading three hours old, a
    weekly window whose reset has passed, an idle 5-hour window, and an
    account without a reading."""
    max_plan = display._max_plan("2025-07-03T06:20:00Z")
    team = display.plan("default_claude_max_5x", org_type="claude_team", name="Team")
    window, scoped, reading = display.window, display.scoped, display.reading
    week = display.WEEK
    accounts = (
        Acct("1", "max1@example.com", "org-1", plan=max_plan, entry=reading({
            "five_hour": window(34, 3 * H + 20 * M), "seven_day": window(62, week),
            "scoped": [scoped("Fable", 100, week), scoped("Opus 4.8", 41, week)]})),
        Acct("2", "team2@example.com", "org-2", "Acme", plan=team, entry=reading({
            "five_hour": window(12, 4 * H + 10 * M), "seven_day": window(55, 2 * D),
            "scoped": [scoped("Fable", 40, 2 * D)]})),
        Acct("3", "ultra3@example.com", "org-3", plan=display._ultra_plan(), entry=reading({
            "seven_day": window(60, 2 * D), "scoped": [scoped("Fable", 99, 2 * D)]})),
        Acct("4", "team4@example.com", "org-4", plan=team, entry=reading({
            "five_hour": window(8, H + 50 * M), "scoped": [scoped("Fable", 20, 6 * D)]})),
        Acct("5", "max5@example.com", "org-5", plan=display._max_plan("2025-04-06T09:00:00Z"), entry=reading({
            "five_hour": window(41, 4 * H), "seven_day": window(30, 4 * D)}, age=3 * H)),
        Acct("6", "pro6@example.com", "org-6",
             plan=display.plan("default_claude_ai", org_type="claude_pro", name="Pro",
                               created="2024-11-08T14:05:00Z"),
             entry=reading({"five_hour": window(5, 2 * H), "seven_day": window(10, 3 * D)})),
        Acct("7", "max7@example.com", "org-7", plan=max_plan, entry=reading({
            "five_hour": window(20, 30 * M), "seven_day": window(50, -H)}, age=120)),
        Acct("8", "max8@example.com", "org-8", plan=max_plan, entry=reading({
            "five_hour": {"pct": 0.0}, "seven_day": window(3, 6 * D)})),
        Acct("9", "busy9@example.com", "org-9", plan=max_plan),
        Acct("10", "ent10@example.com", "org-10", "Globex",
             plan=display.plan("default_claude_zero", org_type="claude_enterprise",
                               created="2025-01-05T23:20:00Z"),
             entry=reading({"five_hour": window(None, 2 * H), "seven_day": window(18, 6 * D),
                            "scoped": [scoped("Fable", 9, 6 * D)]})),
        Acct("11", "ultra11@example.com", "org-11", plan=display._ultra_plan("2025-12-01T10:00:00Z"), entry=reading({
            "seven_day": window(20, 4 * D), "scoped": [scoped("Fable", 25, 4 * D)]})),
        Acct("12", "max12@example.com", "org-12", plan=max_plan, entry=reading({
            "five_hour": window(66, 3 * H), "seven_day": window(70, D),
            "scoped": [scoped("Fable", 80, D), scoped("Opus 4.8", 10, D - 3 * H)]})),
    )
    turns = int(400 * D // (14 * H))
    # Sized before they are built: three requests a turn.
    assert turns * 3 < 3_000
    intervals = []
    for k in range(turns):
        start = -400 * D + H + k * 14 * H
        slot = str(k % 12 + 1)
        size = 5 + (k * k * 7 + int(slot) * 11) % 50
        requests = tuple(
            Req(start + at, model, inp=1_000 * (1 + k % 7), cache_read=size * MIL * share,
                out=10_000 * (1 + (k + int(slot)) % 9))
            for at, model, share in ((H, "claude-opus-5-5", 3), (4 * H, display.FABLE, 2),
                                     (9 * H, display.OPUS_48, 1))
        )
        intervals.append((start, slot, requests))
    return Scenario(accounts, "1", tuple(intervals), cleanup_days=400)


def _gate() -> Scenario:
    """Two accounts in turn every day for twelve days, each request a size
    of its own: slot 1 from 06:00 UTC, its first request at 08:05 and one
    at 10:00, slot 2 from 14:00 with one at 15:03; today, so far, slot 1's
    first. Slot 1's reading names today's window; slot 2's has none open."""
    team = display.plan("default_claude_max_5x", org_type="claude_team", name="Team")
    accounts = (
        Acct("1", "max1@example.com", "org-1", plan=display._max_plan("2025-07-03T06:20:00Z"),
             entry=display.reading({"five_hour": display.window(40, 4 * H + 20 * M),
                                    "seven_day": display.window(30, 3 * D)})),
        Acct("2", "team2@example.com", "org-2", plan=team,
             entry=display.reading({"five_hour": {"pct": 0.0}, "seven_day": display.window(20, 5 * D)})),
    )
    intervals = []
    for d in range(12, -1, -1):
        day = -d * D
        first = Req(day - 35 * M, inp=2_000, cache_read=(30 + 17 * d % 41) * MIL, out=90_000)
        later = Req(day + H + 20 * M, display.FABLE, inp=1_000, cache_read=(10 + 7 * d % 19) * MIL, out=40_000)
        intervals.append((day - 2 * H - 40 * M, "1", (first, later) if d else (first,)))
        if d:
            intervals.append((day + 5 * H + 20 * M, "2", (
                Req(day + 6 * H + 23 * M, inp=1_500, cache_read=(20 + 11 * d % 37) * MIL, out=60_000),
            )))
    return Scenario(accounts, "1", tuple(intervals), cleanup_days=20)


def _gate_readings() -> list[usage_readings.Reading]:
    """The 5-hour readings the recorder kept of ``_gate``'s accounts, every
    other day: slot 1's reset where the ten-minute floor of its first
    request puts it, slot 2's twenty minutes before, as use this computer
    never saw would open its window."""
    readings = []
    for d in range(12, 0, -1):
        day = NOW - d * D
        if d % 2:
            slot, email, reset, taken = "1", "max1@example.com", day + 4 * H + 20 * M, day + H
        else:
            slot, email, reset, taken = "2", "team2@example.com", day + 11 * H, day + 7 * H
        usage = {"five_hour": {"pct": 30.0, "resets_at": display.iso(reset)}}
        readings.append(usage_readings.Reading(slot, email, f"org-{slot}", usage, taken))
    return readings


# The weekly limit world: six accounts with a Fable window and one without,
# their Fable use from this computer over ten weeks, and the readings cswap
# took of every account every two hours over the two days more before it.
_QUOTA_HISTORY_DAYS = 70
_QUOTA_READ_DAYS = 72
# A Fable request: 20k input, 4M cache read, 200k cache write, 80k output,
# weighing 1.07M tokens (token_quota.WEIGHTS).
_QUOTA_REQUEST = (20_000, 4 * MIL, 200_000, 80_000)
_QUOTA_WEIGHT = 1_070_000


@dataclass(frozen=True)
class _QuotaAccount:
    """One account of the world: its running week ends ``reset_in`` from
    NOW's hour; its limit is ``limit`` weighted tokens, ``changed`` from the
    week ``changed_at`` weeks before the running one on (0: none);
    ``credited`` times its use is credited to it; its sessions start at
    ``hour`` (UTC) each time; ``special`` maps a week (counted back from the
    running one) to what happens in it."""

    slot: str
    email: str
    org: str
    plan: dict | None
    reset_in: float
    limit: int
    hour: int
    changed: int = 0
    changed_at: int = 0
    credited: int = 1
    special: tuple = ()


def _quota_accounts() -> tuple[_QuotaAccount, ...]:
    team = display.plan("default_claude_max_5x", org_type="claude_team", name="Team")
    ultra = display._ultra_plan()
    return (
        # Team's limit falls a fifth three weeks back; account 1 gets a grant
        # one week, account 2 sends too little one week and is used elsewhere
        # another, and account 3 is credited twice its use.
        _QuotaAccount("1", "team1@example.com", "org-1", team, 2 * D + 5 * H, 30 * MIL, 1,
                      changed=24 * MIL, changed_at=3, special=((7, "grant"),)),
        _QuotaAccount("2", "team2@example.com", "org-2", team, 3 * D + 2 * H, 30 * MIL, 4,
                      changed=24 * MIL, changed_at=3, special=((5, "little"), (3, "elsewhere"))),
        _QuotaAccount("3", "team3@example.com", "org-3", team, 4 * D + 7 * H, 30 * MIL, 7,
                      changed=24 * MIL, changed_at=3, credited=2),
        # Ultra: account 4 goes from 55 % to its limit between two readings
        # one week, account 5 is used only elsewhere one week.
        _QuotaAccount("4", "ultra4@example.com", "org-4", ultra, D + 9 * H, 58 * MIL, 10, special=((6, "limit"),)),
        _QuotaAccount("5", "ultra5@example.com", "org-5", ultra, 5 * D + 3 * H, 58 * MIL, 13,
                      special=((4, "away"),)),
        # A setup token reading Fable through the header probe has no plan record.
        _QuotaAccount("6", "setup-token-6@token.local", "", None, 6 * D + 11 * H, 20 * MIL, 16),
    )


def _at_hour(ts: float, hour: int) -> float:
    """The first time from ``ts`` on that is 25 minutes past ``hour`` (UTC)."""
    at = ts // D * D + hour * H + 25 * M
    return at if at >= ts else at + D


def _quota_world() -> tuple[list, list[usage_readings.Reading], dict[str, tuple[dict, float]]]:
    """The world's sessions (each ``(start, slot, requests)``, from NOW),
    the readings taken every two hours, and each account's last reading and
    its age.

    An account's Fable reading is its use since its week began (or since a
    grant restarted the count), its own credited share of its requests here
    and its use elsewhere, in whole percents of its limit, up to 100.
    """
    start = NOW - _QUOTA_HISTORY_DAYS * D
    polls = [NOW - _QUOTA_READ_DAYS * D + 13 * M + j * 2 * H for j in range(_QUOTA_READ_DAYS * 12)]
    # Sized before anything is built: a reading per poll and account.
    assert len(polls) * 7 < 7_000
    sessions, readings, last = [], [], {}
    for acct in _quota_accounts():
        end = NOW // H * H + acct.reset_in
        special = dict(acct.special)
        # Per week, oldest first: its bounds and limit, the local requests'
        # times and weights, use elsewhere, and when a grant restarted it.
        weeks = []
        for k in range(int((end - polls[0]) // (7 * D)) + 1, -1, -1):
            week_end = end - k * 7 * D
            week_start = week_end - 7 * D
            limit = acct.changed if acct.changed and k <= acct.changed_at else acct.limit
            kind = special.get(k)
            scale = 10 if kind == "limit" else 1
            local, elsewhere = [], []
            for day in (1,) if kind in ("little", "limit") else () if kind == "away" else (1, 3, 5):
                first = _at_hour(week_start + day * D, acct.hour)
                count = 2 if kind == "little" else 6 if kind == "limit" else 4 + (k * 3 + int(acct.slot)) % 5
                times = [first + i * 10 * M for i in range(count)]
                if times[0] < start or times[-1] >= NOW:
                    continue
                local += [(t, _QUOTA_WEIGHT * scale) for t in times]
                sessions.append((first - 5 * M, acct.slot, tuple(
                    Req(t - NOW, display.FABLE, *(n * scale for n in _QUOTA_REQUEST)) for t in times)))
            if kind == "elsewhere":
                elsewhere.append((week_start + 2 * D + 12 * H, limit // 2))
            if kind == "away":
                elsewhere.append((week_start + 2 * D, limit * 2 // 5))
            grant = week_start + 2 * D if kind == "grant" else None
            weeks.append((week_start, week_end, limit, local, elsewhere, grant))
        for ts in polls:
            [(week_start, week_end, limit, local, elsewhere, grant)] = [w for w in weeks if w[0] <= ts < w[1]]
            begin = grant if grant is not None and ts >= grant else week_start
            used = sum(w for t, w in local if begin <= t < ts) / acct.credited
            used += sum(w for t, w in elsewhere if begin <= t < ts)
            pct = float(min(100, int(100 * used // limit)))
            usage = {"seven_day": display.window(pct // 2, week_end - NOW),
                     "scoped": [display.scoped("Fable", pct, week_end - NOW)]}
            readings.append(usage_readings.Reading(acct.slot, acct.email, acct.org, usage, ts))
            last[acct.slot] = (usage, NOW - ts)
    for ts in polls:
        usage = {"seven_day": display.window(5.0, 3 * D + 6 * H)}
        readings.append(usage_readings.Reading("7", "max7@example.com", "org-7", usage, ts))
        last["7"] = (usage, NOW - ts)
    sessions.sort(key=lambda session: session[0])
    # No session overlaps the next, so the switch log credits each request to its account.
    assert all(a[2][-1].at + NOW < b[0] for a, b in zip(sessions, sessions[1:]))
    return sessions, readings, last


def _quota(**settings) -> Scenario:
    """The weekly limit world's accounts, each with its last reading stored, and its sessions."""
    sessions, _readings, last = _quota_world()
    accounts = tuple(
        Acct(acct.slot, acct.email, acct.org, plan=acct.plan, entry=display.reading(*last[acct.slot]))
        for acct in _quota_accounts()
    ) + (Acct("7", "max7@example.com", "org-7", plan=display._max_plan("2025-07-03T06:20:00Z"),
              entry=display.reading(*last["7"])),)
    intervals = tuple((start - NOW, slot, requests) for start, slot, requests in sessions)
    return Scenario(accounts, "1", intervals, cleanup_days=_QUOTA_HISTORY_DAYS, settings=settings)


def _quota_stored(since: float | None = None, until: float | None = None, **settings):
    """Build the weekly limit world, with the readings taken from ``since``
    on and before ``until`` recorded before the ledger's first read, as a
    list that fetched them leaves them, and each account's last reading
    stored."""
    def built(home, monkeypatch):
        sc = _quota(**settings)
        sw = display.build(home, sc, monkeypatch, prescan=False)
        rows = [
            reading for reading in _quota_world()[1]
            if (since is None or reading.ts >= since) and (until is None or reading.ts < until)
        ]
        if rows:
            assert usage_readings.record(sw.backup_dir, rows, NOW) > 0
        tokens.ledger_for(sw.backup_dir).refresh(sw.token_roster(), force=True)
        sw._usage_store.adopt(
            {a.slot: (a.entry.last_good, a.entry.age_s or 0.0) for a in sc.accounts},
            {a.slot: (a.email, a.org_uuid) for a in sc.accounts},
        )
        return sw

    return built


def _stored(scenario, recorded=None):
    """Build ``scenario`` with each account's reading stored, as a list
    that fetched them leaves them, since the graph reads no other; with
    ``recorded``, the usage readings it gives are recorded before the
    ledger's first read."""
    def built(home, monkeypatch):
        sc = scenario()
        sw = display.build(home, sc, monkeypatch, prescan=recorded is None)
        if recorded is not None:
            rows = recorded()
            assert usage_readings.record(sw.backup_dir, rows, NOW) == len(rows)
            tokens.ledger_for(sw.backup_dir).refresh(sw.token_roster(), force=True)
        readings = {
            a.slot: (a.entry.last_good, a.entry.age_s or 0.0)
            for a in sc.accounts if a.entry is not None and isinstance(a.entry.last_good, dict)
        }
        sw._usage_store.adopt(readings, {a.slot: (a.email, a.org_uuid) for a in sc.accounts})
        return sw

    return built


SCENARIOS = {
    # The display goldens' thirteen accounts over a 20-day history.
    "fleet": lambda home, monkeypatch: display.build(home, display.fleet(), monkeypatch),
    "switches": _build_switches,
    "busy": lambda home, monkeypatch: display.build(home, _busy(), monkeypatch),
    "edges": lambda home, monkeypatch: display.build(home, _edges(), monkeypatch),
    # The same with every reading stored, for the graph.
    "graph": _stored(display.fleet),
    # A history that begins this hour.
    "graph-fresh": _stored(lambda: replace(display.fleet(), cleanup_days=0)),
    "graph-year": _stored(_year),
    # Rebuilt 5-hour windows the recorded readings confirm for one account
    # and refute for the other.
    "graph-gate": _stored(_gate, _gate_readings),
    # The weekly limit world with its readings of ten weeks and two days,
    # of the last twenty hours only, and of none; with tokens.show turned
    # off five days ago, so that the readings stop there while each
    # account's stored one is fresh; and with it off and none recorded.
    "quota": _quota_stored(),
    "quota-young": _quota_stored(since=NOW - 20 * H),
    "quota-empty": _quota_stored(since=NOW + 1),
    "quota-off": _quota_stored(until=NOW - 5 * D, **{"tokens.show": "false"}),
    "quota-empty-off": _quota_stored(since=NOW + 1, **{"tokens.show": "false"}),
    # No account is managed.
    "nobody": lambda home, monkeypatch: None,
    # Nothing written: the command stops in its parser.
    "none": lambda home, monkeypatch: None,
}


# -- Read states --------------------------------------------------------------


def _complete(sw, monkeypatch, home):
    """Every transcript was read before the command, which reads nothing new."""


def _kept(sw, monkeypatch, home):
    """Claude Code's projects/ folder is gone; a new process loads the ledger as saved."""
    shutil.rmtree(home / ".claude" / "projects")
    monkeypatch.setattr(tokens, "_LEDGERS", {})
    # Bound to time.time as a default argument.
    tokens.ledger_for(sw.backup_dir).clock = lambda: NOW


def _reading(sw, monkeypatch, home):
    """A transcript the command's read has no time left for."""
    display._write_requests(display._project(home) / "late.jsonl", "late",
                            (Req(-2 * D, inp=9_000, out=900),))
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    # The walk lists fewer than 500 entries, so it is not cut; the read stops
    # before the file's first piece.
    monkeypatch.setattr(tokens, "deadline_for", lambda started, budget=0.0: time.monotonic() - 10)


def _failed(sw, monkeypatch, home):
    """An error stops the command's read."""
    def fail(*_a, **_kw):
        raise OSError("golden failure")

    monkeypatch.setattr(tokens.Ledger, "_scan_all", fail)


def _empty(sw, monkeypatch, home):
    """No transcripts here, and no read ever kept a ledger."""
    shutil.rmtree(home / ".claude" / "projects")
    (sw.backup_dir / "history" / tokens.CACHE_FILENAME).unlink()
    monkeypatch.setattr(tokens, "_LEDGERS", {})


def _late(sw, monkeypatch, home):
    """The read of the recorded usage readings has no time left past its newest month."""
    monkeypatch.setattr(switcher, "_QUOTA_READ_UNTIL_S", -1000.0)


STATES = {
    "complete": _complete,
    "kept": _kept,
    "reading": _reading,
    "failed": _failed,
    "empty": _empty,
    "late": _late,
}


# -- Cases --------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One run of ``cswap tokens`` and the golden it must print.

    ``argv`` follows ``cswap tokens``. ``state`` sets up the read before
    the run, ``colour`` turns the styling on, ``terminal`` makes stdout a
    terminal, and ``columns`` is ``COLUMNS``: the width argparse wraps the
    help to and the graph is drawn at, also the terminal's with
    ``terminal``; None leaves it unset on a stdout of no size. Without
    ``exported``, ``COLUMNS`` is unset and the terminal alone is
    ``columns`` wide, as under a shell that does not export it.
    ``palette`` is the graph's: ``dark`` and ``light`` by the CLI theme on
    a terminal of every colour, ``basic`` on one of 16. ``no_color`` sets
    ``NO_COLOR`` and ``FORCE_COLOR`` for the colour detection to read.
    """

    golden: str
    scenario: str
    argv: tuple[str, ...] = ()
    state: str = "complete"
    colour: bool = False
    columns: int | None = 100
    terminal: bool = False
    palette: str = "dark"
    no_color: bool = False
    exported: bool = True


def _forms(golden: str, *forms: tuple[str, ...], scenario: str = "fleet", **kw) -> list[Case]:
    """One case per argument form, all of them printing ``golden``."""
    return [Case(golden, scenario, form, **kw) for form in forms]


# Cases that share a golden print the same bytes and must keep doing so:
# abbreviations, explicit defaults, the clamped hours and every order of the
# arguments print what their plain form prints, and a terminal of any width
# what a pipe gets.
CASES = [
    *_forms("report.txt", (), ("--hours", "24"), ("--limit", "25"), ("--hours=24", "--limit=25")),
    *_forms("report--192h.txt", ("--hours", "192"), ("--hours=192",), ("--ho", "192"),
            ("--hours", "1000")),
    *_forms("report--limit0.txt", ("--limit", "0"), ("--li", "0"), ("--lim=0",), ("--limit", "-1")),
    *_forms("report--192h--limit3.txt", ("--hours", "192", "--limit", "3"),
            ("--limit", "3", "--hours", "192")),
    # Fewer than 0.1 hours is read as 0.1.
    *_forms("report--min.txt", ("--hours", "0"), ("--hours", "-5")),
    *_forms("report.json", ("--json",), ("--js",), ("--j",)),
    *_forms("report--192h.json", ("--json", "--hours", "192"), ("--hours", "192", "--json"),
            ("--j", "--ho", "192"), ("--json", "--hours", "1000")),
    *_forms("report--min.json", ("--json", "--hours", "0"), ("--json", "--hours", "-5")),
    *_forms("report--limit0.json", ("--json", "--limit", "0")),
    # More prompts than the default --limit lists.
    *_forms("busy.txt", (), ("--limit", "25"), ("--limit=25",), scenario="busy"),
    *_forms("busy--limit26.txt", ("--limit", "26"), scenario="busy"),
    *_forms("busy.json", ("--json",), ("--json", "--limit", "25"), scenario="busy"),
    # A window holds what was sent at or after its start, which can fall
    # between two whole minutes.
    *_forms("edges.txt", (), scenario="edges"),
    *_forms("edges.json", ("--json",), scenario="edges"),
    *_forms("edges--192h.txt", ("--hours", "192"), scenario="edges"),
    *_forms("edges--192h.json", ("--json", "--hours", "192"), scenario="edges"),
    *_forms("edges--23.99h.txt", ("--hours", "23.99"), scenario="edges"),
    Case("report--colour.txt", "fleet", colour=True),
    # Without projects/, the report holds what the ledger kept.
    Case("report.txt", "fleet", state="kept"),
    Case("report.json", "fleet", ("--json",), state="kept"),
    Case("report--reading.txt", "fleet", state="reading"),
    Case("report--reading--colour.txt", "fleet", state="reading", colour=True),
    Case("report--reading.json", "fleet", ("--json",), state="reading"),
    Case("report--failed.txt", "fleet", state="failed"),
    Case("report--failed--colour.txt", "fleet", state="failed", colour=True),
    Case("report--failed.json", "fleet", ("--json",), state="failed"),
    Case("empty.txt", "fleet", state="empty"),
    Case("empty.json", "fleet", ("--json",), state="empty"),
    # A removed account, a prompt split by a switch, calls just after one,
    # a subagent and a long project name.
    Case("switches.txt", "switches"),
    Case("switches--colour.txt", "switches", colour=True),
    Case("switches--192h.txt", "switches", ("--hours", "192")),
    Case("switches--192h.json", "switches", ("--json", "--hours", "192")),
    *[Case(golden, scenario, argv, columns=columns, terminal=True)
      for golden, scenario, argv in (("report.txt", "fleet", ()), ("switches.txt", "switches", ()),
                                     ("report.json", "fleet", ("--json",)))
      for columns in (60, 80)],
    *_forms("help--100.txt", ("--help",), ("-h",), scenario="none"),
    # The graph of every account's tokens per usage window, piped 100 columns
    # wide by COLUMNS or by default, on a terminal of that width, with colour
    # off by NO_COLOR over FORCE_COLOR, with --weeks reaching past the
    # history, and from what the ledger kept once projects/ is gone. No line
    # of the fleet's page is wider than 80 columns; the year's below tells
    # the widths apart.
    *_forms("graph.txt", ("--graph",), ("--g",), ("--graph", "--weeks", "58"), ("--graph", "--weeks", "1000"),
            scenario="graph"),
    Case("graph.txt", "graph", ("--graph",), columns=None),
    Case("graph.txt", "graph", ("--graph",), terminal=True),
    Case("graph.txt", "graph", ("--graph",), no_color=True),
    Case("graph.txt", "graph", ("--graph",), state="kept"),
    *[Case(f"graph--{width}.txt", "graph", ("--graph",), columns=width) for width in (40, 52, 60, 80, 200)],
    Case("graph--dark.txt", "graph", ("--graph",), colour=True),
    Case("graph--light.txt", "graph", ("--graph",), colour=True, palette="light"),
    Case("graph--basic.txt", "graph", ("--graph",), colour=True, palette="basic"),
    Case("graph--reading.txt", "graph", ("--graph",), state="reading"),
    Case("graph--reading--dark.txt", "graph", ("--graph",), state="reading", colour=True),
    *_forms("graph--one.txt", ("--graph", "1"), ("--graph", "max@example.com"), ("--graph", "1", "1"),
            scenario="graph"),
    *_forms("graph--two.txt", ("--graph", "acme", "1"), ("--graph", "1", "3"), ("--graph", "3", "--graph", "1"),
            scenario="graph"),
    *_forms("graph--weeks2.txt", ("--graph", "--weeks", "2"), ("--weeks", "2", "--graph"), ("--graph", "--we=2"),
            scenario="graph"),
    # A history that begins this hour; one of 400 days at three widths, 100
    # columns wide by default and on a terminal, as wide as the terminal
    # without COLUMNS, and for one account.
    Case("graph--fresh.txt", "graph-fresh", ("--graph",)),
    Case("year.txt", "graph-year", ("--graph",)),
    Case("year.txt", "graph-year", ("--graph",), columns=None),
    Case("year.txt", "graph-year", ("--graph",), terminal=True),
    Case("year--60.txt", "graph-year", ("--graph",), columns=60),
    Case("year--60.txt", "graph-year", ("--graph",), columns=60, terminal=True, exported=False),
    Case("year--200.txt", "graph-year", ("--graph",), columns=200),
    Case("year--one.txt", "graph-year", ("--graph", "3")),
    # Past 5-hour windows rebuilt from requests, drawn for the account whose
    # recorded readings confirm the rebuild and not for the other.
    Case("graph--gate.txt", "graph-gate", ("--graph",)),
    # Nothing to draw.
    Case("graph--failed.txt", "graph", ("--graph",), state="failed"),
    Case("graph--empty.txt", "graph", ("--graph",), state="empty"),
    Case("graph--nobody.txt", "nobody", ("--graph",)),
    # The graph's every window as JSON: over the whole history, from what the
    # ledger kept once projects/ is gone, with colour asked for on a terminal,
    # and on one 40 columns wide; for one account over the last two weeks and
    # during a cut read; with past 5-hour windows rebuilt from requests, after
    # a failed read, and with nothing to draw: no transcripts and no ledger, or
    # no account.
    *_forms("graph.json", ("--graph", "--json"), ("--json", "--graph"), ("--g", "--j"),
            ("--graph", "--weeks", "1000", "--json"), scenario="graph"),
    Case("graph.json", "graph", ("--graph", "--json"), state="kept"),
    Case("graph.json", "graph", ("--graph", "--json"), colour=True, terminal=True),
    Case("graph.json", "graph", ("--graph", "--json"), columns=40, terminal=True),
    *_forms("graph--one--weeks2.json", ("--graph", "1", "--weeks", "2", "--json"),
            ("--json", "--we=2", "--graph", "max@example.com"), scenario="graph"),
    Case("graph--one--reading.json", "graph", ("--graph", "1", "--json"), state="reading"),
    Case("graph--gate.json", "graph-gate", ("--graph", "--json")),
    Case("graph--failed.json", "graph", ("--graph", "--json"), state="failed"),
    Case("graph--empty.json", "graph", ("--graph", "--json"), state="empty"),
    Case("graph--empty.json", "nobody", ("--graph", "--json")),
    # One account three lines a measure (--tall): named in each form, piped
    # and on a terminal 100 columns wide, with colour off by NO_COLOR over
    # FORCE_COLOR, from what the ledger kept, in colour, during a cut read;
    # an account named by alias and number at once; one of 400 days at four
    # widths, one whose history begins this hour, rebuilt 5-hour windows the
    # readings confirm and refute, and the only account of a fleet of one.
    *_forms("tall.txt", ("--graph", "1", "--tall"), ("--tall", "--graph", "max@example.com"),
            ("--graph", "1", "1", "--t"), scenario="graph"),
    Case("tall.txt", "graph", ("--graph", "1", "--tall"), terminal=True),
    Case("tall.txt", "graph", ("--graph", "1", "--tall"), no_color=True),
    Case("tall.txt", "graph", ("--graph", "1", "--tall"), state="kept"),
    Case("tall--dark.txt", "graph", ("--graph", "1", "--tall"), colour=True),
    Case("tall--basic.txt", "graph", ("--graph", "1", "--tall"), colour=True, palette="basic"),
    Case("tall--reading.txt", "graph", ("--graph", "1", "--tall"), state="reading"),
    *_forms("tall--acme.txt", ("--graph", "acme", "3", "--tall"), ("--graph", "3", "--tall"), scenario="graph"),
    Case("tall--year.txt", "graph-year", ("--graph", "1", "--tall")),
    Case("tall--year.txt", "graph-year", ("--graph", "1", "--tall"), columns=None),
    *[Case(f"tall--year--{width}.txt", "graph-year", ("--graph", "1", "--tall"), columns=width)
      for width in (40, 60, 200)],
    Case("tall--fresh.txt", "graph-fresh", ("--graph", "1", "--tall")),
    Case("tall--gate.txt", "graph-gate", ("--graph", "1", "--tall")),
    Case("tall--gate--2.txt", "graph-gate", ("--graph", "2", "--tall")),
    Case("tall--alone.txt", "busy", ("--graph", "--tall")),
    # --tall over the last two weeks, and as --graph where there is nothing
    # to draw: after a failed read, without transcripts or a ledger, and
    # with no account.
    *_forms("tall--weeks2.txt", ("--graph", "1", "--tall", "--weeks", "2"),
            ("--weeks", "2", "--t", "--graph", "max@example.com"), scenario="graph"),
    Case("tall.txt", "graph", ("--graph", "1", "--tall", "--weeks", "1000")),
    Case("graph--failed.txt", "graph", ("--graph", "1", "--tall"), state="failed"),
    Case("graph--empty.txt", "graph", ("--graph", "1", "--tall"), state="empty"),
    Case("graph--nobody.txt", "nobody", ("--graph", "--tall")),
    # Each per-model weekly limit in this computer's tokens (--quota), over
    # ten weeks of readings: in each argument form, piped 100 columns wide by
    # COLUMNS or by default, on a terminal, with colour off by NO_COLOR over
    # FORCE_COLOR, from what the ledger kept, over --weeks reaching past the
    # readings, and 200 columns wide, which draws what 100 do; at 60 and 40
    # columns, in each palette, for two accounts, over the last four weeks,
    # during a cut read of the transcripts and of the readings, with the
    # readings of the last twenty hours only, with none, with tokens.show
    # off since, and where there is nothing to draw.
    *_forms("quota.txt", ("--graph", "--quota"), ("--quota", "--graph"), ("--graph", "--q"),
            ("--graph", "--quota", "--weeks", "1000"), scenario="quota"),
    Case("quota.txt", "quota", ("--graph", "--quota"), columns=None),
    Case("quota.txt", "quota", ("--graph", "--quota"), terminal=True),
    Case("quota.txt", "quota", ("--graph", "--quota"), no_color=True),
    Case("quota.txt", "quota", ("--graph", "--quota"), state="kept"),
    Case("quota.txt", "quota", ("--graph", "--quota"), columns=200),
    *[Case(f"quota--{width}.txt", "quota", ("--graph", "--quota"), columns=width) for width in (40, 60)],
    Case("quota--dark.txt", "quota", ("--graph", "--quota"), colour=True),
    Case("quota--light.txt", "quota", ("--graph", "--quota"), colour=True, palette="light"),
    Case("quota--basic.txt", "quota", ("--graph", "--quota"), colour=True, palette="basic"),
    *_forms("quota--named.txt", ("--graph", "1", "ultra4@example.com", "--quota"),
            ("--graph", "4", "--graph", "1", "--quota"), scenario="quota"),
    Case("quota--weeks4.txt", "quota", ("--graph", "--quota", "--weeks", "4")),
    Case("quota--reading.txt", "quota", ("--graph", "--quota"), state="reading"),
    Case("quota--late.txt", "quota", ("--graph", "--quota"), state="late"),
    Case("quota--young.txt", "quota-young", ("--graph", "--quota")),
    Case("quota--empty.txt", "quota-empty", ("--graph", "--quota")),
    Case("quota--empty--off.txt", "quota-empty-off", ("--graph", "--quota")),
    Case("quota--off.txt", "quota-off", ("--graph", "--quota")),
    Case("graph--failed.txt", "quota", ("--graph", "--quota"), state="failed"),
    Case("graph--empty.txt", "quota", ("--graph", "--quota"), state="empty"),
    Case("graph--nobody.txt", "nobody", ("--graph", "--quota")),
]


def _encode(out: str) -> str:
    """Printed text as a ``.txt`` golden holds it (module docstring)."""
    assert out.endswith("\n")
    return "".join(line.replace("\x1b", "\\x1b") + "|\n" for line in out[:-1].split("\n"))


class _FrozenStore(UsageStore):
    """The usage store a command builds, on the frozen clock: its default
    clock is bound to time.time where the class is defined."""

    def __init__(self, cache_dir: Path, clock=None):
        super().__init__(cache_dir, clock=lambda: NOW)


def _fresh_styles() -> None:
    """Empty Rich's caches of parsed styles: each keeps the colour codes of
    the depth it was first drawn at, which another test may have chosen."""
    for cached in (Style.parse, Style.normalize, Style._add, Style.clear_meta_and_links):
        cached.cache_clear()


def render(case: Case, home: Path, monkeypatch, capsys) -> str:
    """What ``cswap tokens`` prints for the case, encoded as its golden holds it."""
    sw = SCENARIOS[case.scenario](home, monkeypatch)
    STATES[case.state](sw, monkeypatch, home)
    monkeypatch.setattr(switcher, "UsageStore", _FrozenStore)
    if case.no_color:
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setenv("FORCE_COLOR", "1")
        monkeypatch.setattr(printer, "_colors_enabled", None)
    else:
        monkeypatch.setattr(printer, "_colors_enabled", case.colour)
    if case.palette == "light":
        monkeypatch.setattr(printer, "_theme", "light")
    elif case.palette == "basic":
        monkeypatch.setattr(list_view, "_COLOR_SYSTEM", "standard")
    if case.colour:
        _fresh_styles()
    # The program name in the help and errors comes from argv[0]; argparse
    # wraps to COLUMNS.
    monkeypatch.setattr(sys, "argv", ["cswap", "tokens", *case.argv])
    if case.columns is None or not case.exported:
        monkeypatch.delenv("COLUMNS", raising=False)

        def size(*_args):
            if case.columns is None:
                raise OSError("not a terminal")
            return os.terminal_size((case.columns, 24))

        monkeypatch.setattr(os, "get_terminal_size", size)
    else:
        monkeypatch.setenv("COLUMNS", str(case.columns))
    capsys.readouterr()
    if case.terminal:
        # Captured stdout that says it is a terminal, which printer asks.
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        assert printer.terminal_columns() == case.columns
    try:
        cli._tokens_command(list(case.argv))
    except SystemExit as exc:  # --help
        assert exc.code == 0
    out, err = capsys.readouterr()
    assert err == ""
    return out if case.golden.endswith(".json") else _encode(out)


# -- Goldens ------------------------------------------------------------------


# The case of this run that matched or wrote each golden: a later case that differs fails.
_SEEN: dict[str, Case] = {}


def _check_golden(case: Case, actual: str, update: bool) -> None:
    """Pass if ``actual`` is ``case``'s golden, else fail.

    With ``update`` a golden that differs, or is missing, is written first.
    Cases that share a golden must render the same bytes, so a case that
    differs from the golden another case of this run matched or wrote fails
    and writes nothing.
    """
    path = GOLDENS / case.golden
    expected = path.read_text(encoding="utf-8") if path.exists() else None
    if actual == expected:
        _SEEN[case.golden] = case
        return
    if update:
        if case.golden in _SEEN:
            pytest.fail(
                f"{case} renders other bytes than {_SEEN[case.golden]}, which this run matched or wrote;"
                " one of them needs a golden of its own",
                pytrace=False,
            )
        GOLDENS.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        _SEEN[case.golden] = case
        pytest.fail(f"{case.golden} written", pytrace=False)
    diff = "".join(difflib.unified_diff(
        (expected or "").splitlines(keepends=True), actual.splitlines(keepends=True),
        f"tests/goldens/graph/{case.golden}", "rendered",
    ))
    pytest.fail(
        f"{case.golden} renders differently:\n{diff}\n"
        f"{UPDATE_VARIABLE}=1 with -n 0 rewrites it (module docstring).",
        pytrace=False,
    )


def _case_id(case: Case) -> str:
    width = f"@columns-{case.columns}" if case.columns not in (None, 100) and not case.terminal else ""
    terminal = f"@terminal-{case.columns}" if case.terminal else ""
    unset = "@no-columns" if case.columns is None or not case.exported else ""
    no_color = "@no-color" if case.no_color else ""
    return f"{case.golden}@{case.state}{width}{terminal}{unset}{no_color}:{' '.join(case.argv) or 'no-args'}"


def _update() -> bool:
    """Whether this run rewrites the goldens it renders differently (module docstring)."""
    update = os.environ.get(UPDATE_VARIABLE) == "1"
    if update and os.environ.get("PYTEST_XDIST_WORKER"):
        # One process sees every case of a golden, so it can tell when two of them differ.
        pytest.fail(f"{UPDATE_VARIABLE} runs with -n 0", pytrace=False)
    return update


@needs_tzset
@pytest.mark.parametrize("case", [case for case in CASES if case.scenario != "none"], ids=_case_id)
def test_cswap_tokens_prints_its_golden(case, temp_home, frozen, monkeypatch, capsys):
    _check_golden(case, render(case, temp_home, monkeypatch, capsys), _update())


@pytest.mark.parametrize("case", [case for case in CASES if case.scenario == "none"], ids=_case_id)
def test_the_help_prints_its_golden(case, temp_home, monkeypatch, capsys):
    """The parser prints the help and exits before any clock or zone is read."""
    _check_golden(case, render(case, temp_home, monkeypatch, capsys), _update())


def test_every_golden_belongs_to_a_case():
    assert {path.name for path in GOLDENS.iterdir()} == {case.golden for case in CASES}


def test_every_case_has_an_id_of_its_own():
    """A failure names the case that broke, its width included."""
    ids = [_case_id(case) for case in CASES]
    assert sorted(ids) == sorted(set(ids))


@needs_tzset
@pytest.mark.parametrize("case", [case for case in CASES if case.scenario == "nobody"], ids=_case_id)
def test_the_graph_of_no_account_writes_nothing(case, temp_home, frozen, monkeypatch, capsys):
    """Each form of the graph run with no account managed leaves the temporary home as it was."""
    def tree():
        return {path: (path.stat().st_mtime_ns, path.stat().st_size) for path in temp_home.rglob("*")}

    before = tree()
    render(case, temp_home, monkeypatch, capsys)
    assert tree() == before


# -- Refusals -----------------------------------------------------------------


# What argparse refuses, and the last line it prints for each.
REFUSALS = [
    (("3",), "unrecognized arguments: 3"),
    (("--json", "extra"), "unrecognized arguments: extra"),
    (("--h", "5"), "ambiguous option: --h could match --help, --hours"),
    (("--hours", "abc"), "argument --hours: invalid float value: 'abc'"),
    (("--limit", "2.5"), "argument --limit: invalid int value: '2.5'"),
    (("--hours",), "argument --hours: expected one argument"),
    (("--limit",), "argument --limit: expected one argument"),
    # The graph's options, in the order they are checked.
    (("--weeks", "2"), "--weeks can only be used with --graph"),
    (("--hours", "24", "--graph"), "--hours cannot be combined with --graph"),
    (("--graph", "1", "--li", "3"), "--limit cannot be combined with --graph"),
    (("--graph", "--limit", "1", "--hours", "1"), "--hours cannot be combined with --graph"),
    (("--graph", "--hours", "1", "--json"), "--hours cannot be combined with --graph"),
    (("--graph", "--limit", "1", "--json"), "--limit cannot be combined with --graph"),
    (("--graph", "--weeks", "0"), "--weeks must be a positive number of weeks"),
    (("--graph", "--weeks", "-3", "--json"), "--weeks must be a positive number of weeks"),
    (("--graph", "--weeks", "two"), "argument --weeks: invalid int value: 'two'"),
    (("--graph", "1", "--weeks", "2", "3"), "unrecognized arguments: 3"),
    (("--tall",), "--tall can only be used with --graph"),
    (("--tall", "--hours", "5"), "--tall can only be used with --graph"),
    (("--weeks", "2", "--tall"), "--weeks can only be used with --graph"),
    (("--graph", "--limit", "3", "--tall"), "--limit cannot be combined with --graph"),
    (("--graph", "--tall", "--weeks", "0", "--json"), "--weeks must be a positive number of weeks"),
    (("--graph", "1", "--tall", "--json"), "--tall cannot be combined with --json"),
    (("--quota",), "--quota can only be used with --graph"),
    (("--quota", "--hours", "5"), "--quota can only be used with --graph"),
    (("--tall", "--quota"), "--tall can only be used with --graph"),
    (("--graph", "--hours", "1", "--quota"), "--hours cannot be combined with --graph"),
    (("--graph", "--quota", "--weeks", "0"), "--weeks must be a positive number of weeks"),
    (("--graph", "1", "--tall", "--quota"), "--tall cannot be combined with --quota"),
    (("--graph", "--tall", "--quota", "--json"), "--tall cannot be combined with --quota"),
    (("--graph", "--quota", "--json"), "--quota cannot be combined with --json"),
    (("--json", "--q", "--graph", "3"), "--quota cannot be combined with --json"),
]


@pytest.mark.parametrize(("argv", "error"), REFUSALS, ids=[" ".join(argv) for argv, _ in REFUSALS])
def test_a_refused_form_keeps_its_error_text(argv, error, monkeypatch, capsys):
    """Each refusal exits 2 before anything is read, with its last line as it was.

    The usage line argparse prints above that line is the help's, which
    ``help--100.txt`` pins.
    """
    monkeypatch.setattr(sys, "argv", ["cswap", "tokens", *argv])
    with patch.object(cli, "ClaudeAccountSwitcher", side_effect=AssertionError("read")), \
         pytest.raises(SystemExit) as exc:
        cli._tokens_command(list(argv))
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and out == ""
    assert err.splitlines()[-1] == f"cswap tokens: error: {error}"


@needs_tzset
@pytest.mark.parametrize("argv", [("--graph", "--tall"), ("--graph", "1", "3", "--tall"), ("--graph", "acme", "2", "--t")],
                         ids=["every-account", "two-numbers", "alias-and-number"])
def test_tall_of_more_than_one_account_is_refused_before_the_ledger_is_read(argv, temp_home, frozen, monkeypatch, capsys):
    """The accounts are counted as named, after the account list resolves
    them, and the refusal comes before any transcript or ledger is read."""
    SCENARIOS["graph"](temp_home, monkeypatch)
    monkeypatch.setattr(tokens, "ledger_for", lambda *_a, **_kw: pytest.fail("ledger opened"))
    monkeypatch.setattr(sys, "argv", ["cswap", "tokens", *argv])
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli._tokens_command(list(argv))
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and out == ""
    assert err.splitlines()[-1] == "cswap tokens: error: --tall draws one account: name it after --graph"


# -- The graph against the list -----------------------------------------------


def _figure(window, closed: bool) -> dict:
    """A graph window as the list's ``--json`` gives a token figure."""
    fields = {"start": json_output._timestamp(window.start)}
    if closed:
        fields["end"] = json_output._timestamp(window.end)
    return {**fields, "sent": window.sent, "received": window.received, "complete": window.complete}


@needs_tzset
@pytest.mark.parametrize(("scenario", "count"), [(display.fleet, 36), (display.billing_day, 13)],
                         ids=["fleet", "billing-day"])
def test_each_window_the_list_shows_is_the_same_on_the_graph(scenario, count, temp_home, frozen, monkeypatch):
    """The list and the graph sum one ledger over the same spans.

    On the fleet, and on three of its accounts with ``tokens.billingDay``
    set, every account the list shows usage for (a sentinel aside): the
    billing period and the one before it, while it is on the graph, and
    each running window. A window whose reset has passed (the graph rolls it
    forward) and a 5-hour reading that names no running window (the list
    counts it from the reading, the graph rebuilds any window opened since)
    have no list figure or no graph window to compare.
    """
    sw = _stored(scenario)(temp_home, monkeypatch)
    sentinels = {a.slot for a in scenario().accounts if a.entry is not None and a.entry.sentinel is not None}
    listed = {str(row["number"]): row["tokens"] for row in sw.list_accounts(json_output=True)["accounts"]}
    compared = []
    graph = sw.token_graph()
    for account in graph.accounts:
        slot, series = str(account.number), account.series
        if slot in sentinels:
            continue
        figures = listed[slot]
        billing = series.billing.windows
        pairs = [("period", billing[-1])]
        if len(billing) > 1:
            pairs.append(("previousPeriod", billing[-2]))
        if "sevenDay" in figures:
            pairs.append(("sevenDay", series.seven_day.now))
        five_hour = series.five_hour
        if "fiveHour" in figures and five_hour is not None and five_hour_bounds(five_hour.resets_at, graph.now):
            pairs.append(("fiveHour", five_hour.now))
        for key, window in pairs:
            assert figures[key] == _figure(window, key == "previousPeriod"), (slot, key)
            compared.append(key)
        for figure in figures.get("scoped", []):
            row = next(row for row in series.scoped if row.label == figure["name"])
            assert {**figure, "name": None} == {"name": None, **_figure(row.now, False)}, (slot, figure["name"])
            compared.append(figure["name"])
    assert len(compared) == count, compared


# -- The update ---------------------------------------------------------------


def _goldens_in(tmp_path: Path, monkeypatch, *names: str) -> None:
    """Point the module at copies of ``names`` in ``tmp_path``, so nothing under tests/ is written."""
    for name in names:
        (tmp_path / name).write_bytes((GOLDENS / name).read_bytes())
    monkeypatch.setitem(globals(), "GOLDENS", tmp_path)
    monkeypatch.setitem(globals(), "_SEEN", {})


def _case(golden: str) -> Case:
    return next(case for case in CASES if case.golden == golden)


def test_an_update_rewrites_each_golden_the_run_renders_differently(tmp_path, monkeypatch):
    """Its case fails, so the run lists what it wrote; a golden that matches stays as it is."""
    _goldens_in(tmp_path, monkeypatch, "report.txt", "empty.txt")
    report, empty = _case("report.txt"), _case("empty.txt")
    report_text = (tmp_path / "report.txt").read_text(encoding="utf-8")
    empty_text = (tmp_path / "empty.txt").read_text(encoding="utf-8")

    # Without an update the case fails with its diff and the golden stays.
    with pytest.raises(pytest.fail.Exception, match=r"(?s)report\.txt renders differently.*\+moved\|"):
        _check_golden(report, "moved|\n", update=False)
    assert (tmp_path / "report.txt").read_text(encoding="utf-8") == report_text

    _check_golden(empty, empty_text, update=True)
    with pytest.raises(pytest.fail.Exception, match=r"^report\.txt written$"):
        _check_golden(report, "moved|\n", update=True)
    # A new case's golden is written the same way.
    with pytest.raises(pytest.fail.Exception, match=r"^report--min\.txt written$"):
        _check_golden(_case("report--min.txt"), "new|\n", update=True)

    assert (tmp_path / "empty.txt").read_text(encoding="utf-8") == empty_text
    assert (tmp_path / "report.txt").read_text(encoding="utf-8") == "moved|\n"
    assert (tmp_path / "report--min.txt").read_text(encoding="utf-8") == "new|\n"


def test_an_update_creates_the_goldens_directory(tmp_path, monkeypatch):
    """An update creates a missing goldens directory, so deleting it records every golden afresh."""
    _goldens_in(tmp_path / "graph", monkeypatch)
    with pytest.raises(pytest.fail.Exception, match=r"^report\.txt written$"):
        _check_golden(_case("report.txt"), "new|\n", update=True)
    assert (tmp_path / "graph" / "report.txt").read_text(encoding="utf-8") == "new|\n"


def test_an_update_keeps_a_golden_another_case_of_the_run_rendered_otherwise(tmp_path, monkeypatch):
    """Cases that share a golden render the same bytes, so the later case fails and writes nothing."""
    _goldens_in(tmp_path, monkeypatch, "report.txt", "empty.txt")
    report, empty = _case("report.txt"), _case("empty.txt")
    empty_text = (tmp_path / "empty.txt").read_text(encoding="utf-8")

    _check_golden(empty, empty_text, update=True)
    with pytest.raises(pytest.fail.Exception, match="renders other bytes"):
        _check_golden(replace(empty, argv=("--hours", "24")), "other|\n", update=True)
    with pytest.raises(pytest.fail.Exception, match="written"):
        _check_golden(report, "moved|\n", update=True)
    with pytest.raises(pytest.fail.Exception, match="renders other bytes"):
        _check_golden(replace(report, argv=("--hours", "24")), "other|\n", update=True)

    assert (tmp_path / "empty.txt").read_text(encoding="utf-8") == empty_text
    assert (tmp_path / "report.txt").read_text(encoding="utf-8") == "moved|\n"


@pytest.mark.parametrize(
    ("value", "worker", "outcome"),
    [
        pytest.param(None, None, "renders differently", id="unset"),
        pytest.param("0", None, "renders differently", id="zero"),
        pytest.param("1", None, "written", id="update"),
        pytest.param("1", "gw0", "runs with -n 0", id="update-under-xdist"),
    ],
)
def test_only_an_update_in_one_process_rewrites_a_stale_golden(
    value, worker, outcome, tmp_path, temp_home, monkeypatch, capsys
):
    """A case whose golden is stale fails; the update variable without xdist rewrites it first."""
    case = _case("help--100.txt")
    _goldens_in(tmp_path, monkeypatch, case.golden)
    golden = tmp_path / case.golden
    committed = golden.read_text(encoding="utf-8")
    golden.write_text("stale|\n", encoding="utf-8")
    # The display goldens' variable does not reach this module's goldens.
    monkeypatch.setenv("CSWAP_GOLDENS_UPDATE", "1")
    for name, setting in ((UPDATE_VARIABLE, value), ("PYTEST_XDIST_WORKER", worker)):
        if setting is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, setting)

    with pytest.raises(pytest.fail.Exception, match=outcome):
        test_the_help_prints_its_golden(case, temp_home, monkeypatch, capsys)
    assert golden.read_text(encoding="utf-8") == (committed if outcome == "written" else "stale|\n")
