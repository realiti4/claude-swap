"""Token counts read from Claude Code transcripts (tokens.py).

Transcripts are written to a temporary directory in the shape Claude Code
2.1.287 writes them, and ``session-owner`` records as 2.1.331 writes them.
Nothing here reads a real ~/.claude.
"""

import contextlib
import functools
import itertools
import json
import logging
import os
import random
import shutil
import stat
import sys
import threading
import time
from datetime import datetime, timezone

import pytest

from claude_swap import json_output, subscription, token_series, token_windows, tokens, usage_readings
from claude_swap.locking import FileLock

DAY = 86400
# Today's roster for most tests: three slots, slot 1 live.
ROSTER = tokens.Roster({"1": "one@x\n", "2": "two@x\n", "3": "three@x\n"}, active="1")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _user(ts, text="hello", **extra):
    return {"type": "user", "timestamp": _iso(ts), "cwd": "/home/x/myproject",
            "message": {"role": "user", "content": text}, **extra}


def _reply(ts, msg_id, *, inp=10, cache_read=0, cache_write=0, out=5, model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": _iso(ts), "message": {
        "id": msg_id, "model": model, "content": [{"type": "text", "text": "secret reply"}],
        "usage": {"input_tokens": inp, "cache_read_input_tokens": cache_read,
                  "cache_creation_input_tokens": cache_write, "output_tokens": out}}}


def _tool_result(ts):
    """A "user" record that carries a tool's output back to the model.

    It is not a prompt, but it is what triggers the next request, so its
    time is that request's send time.
    """
    return {"type": "user", "timestamp": _iso(ts),
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "x"}]}}


def _retry(ts, retry_in_ms):
    """The ``system`` record Claude Code writes before it retries a request."""
    return {"type": "system", "subtype": "api_error", "timestamp": _iso(ts),
            "retryInMs": retry_in_ms, "retryAttempt": 1, "maxRetries": 10}


def _stamp(ts):
    stamp = datetime.fromtimestamp(ts)
    return f"{stamp:%Y-%m-%d %H:%M:%S},{stamp.microsecond // 1000:03d} - INFO - "


def _switch_line(ts, from_slot, to_slot):
    """One claude-swap.log line, stamped the way logging_config stamps it (local time, ms)."""
    return f"{_stamp(ts)}Switched from account {from_slot} to {to_slot}\n"


def _log_switches(backup, *switches, name="claude-swap.log"):
    """Write ``(ts, from, to)`` switches to the log (or a rotated copy of it)."""
    (backup / name).write_text(
        "".join(_switch_line(*sw) for sw in switches), encoding="utf-8"
    )


def _log_lines(backup, *lines, name="claude-swap.log"):
    """Write ``(ts, message)`` log lines of any kind."""
    (backup / name).write_text(
        "".join(f"{_stamp(ts)}{message}\n" for ts, message in lines), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _utc():
    """Pin the local zone to UTC: log stamps are local times, and a stamp in
    the hour a daylight-saving change repeats reads as its first occurrence."""
    if not hasattr(time, "tzset"):
        yield
        return
    with pytest.MonkeyPatch.context() as zone:
        zone.setenv("TZ", "UTC0")
        time.tzset()
        try:
            yield
        finally:
            zone.undo()
            time.tzset()


# Half an hour off UTC's hours and no clock change, as a POSIX rule: log
# stamps read back unchanged, and a local time taken for UTC is 5:30 off.
KOLKATA = "IST-5:30"


@pytest.fixture
def zone(request):
    """The local zone ``request.param`` for one test, over the module's UTC
    (None keeps UTC); skipped where there is no ``time.tzset``. Hour starts
    cached in another zone are dropped, so the test computes its own."""
    spec = getattr(request, "param", None)
    if spec is None:
        yield
        return
    if not hasattr(time, "tzset"):
        pytest.skip("no time.tzset")
    with pytest.MonkeyPatch.context() as local:
        local.setenv("TZ", spec)
        time.tzset()
        tokens._hour_start.cache_clear()
        try:
            yield
        finally:
            local.undo()
            time.tzset()
            tokens._hour_start.cache_clear()


@pytest.fixture
def env(tmp_path, temp_home):
    """A backup root, the default profile's config home in a temporary home,
    and a project folder in it."""
    backup = tmp_path / "cswap"
    backup.mkdir()
    config = temp_home / ".claude"
    project = config / "projects" / "-home-x-myproject"
    project.mkdir(parents=True)
    return backup, config, project


def _write(path, records, mode="w"):
    with open(path, mode, encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")


def _ledger(backup, config, roster=ROSTER, **kwargs):
    ledger = tokens.Ledger(backup, config_dir=config, **kwargs)
    ledger.refresh(roster, force=True)
    return ledger


def test_groups_requests_under_their_prompt(env):
    backup, config, project = env
    now = time.time()
    _write(project / "sess1.jsonl", [
        _user(now - 100, "first"),
        _reply(now - 99, "m1", inp=100, cache_read=900, out=10),
        _reply(now - 98, "m2", inp=50, cache_read=1000, cache_write=50, out=20),
        _user(now - 50, "second"),
        _reply(now - 49, "m3", inp=5, out=1),
    ])
    prompts = _ledger(backup, config).prompts()
    assert [p.calls for p in prompts] == [2, 1]
    first = prompts[0]
    assert first.sent == 100 + 900 + 50 + 1000 + 50
    assert first.received == 30
    assert first.cache_read == 1900
    assert first.peak_context == 1100
    assert first.project == "myproject"
    assert first.models == {"claude-opus-5-5": 2}


def test_repeated_message_id_is_counted_once(env):
    # One response split over several content-block records repeats its usage.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1"), _reply(now - 9, "m1")])
    assert _ledger(backup, config).prompts()[0].calls == 1


def test_non_prompts_do_not_start_a_prompt(env):
    backup, config, project = env
    now = time.time()
    tool_result = {"type": "user", "timestamp": _iso(now - 8),
                   "message": {"content": [{"type": "tool_result", "content": "x"}]}}
    _write(project / "s.jsonl", [
        _user(now - 10),
        _reply(now - 9, "m1"),
        tool_result,
        _user(now - 7, isMeta=True),
        _reply(now - 6, "m2"),
    ])
    prompts = _ledger(backup, config).prompts()
    assert len(prompts) == 1 and prompts[0].calls == 2


def test_synthetic_records_are_skipped(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", model="<synthetic>")])
    assert _ledger(backup, config).prompts() == []


def _reply_with(ts, **message):
    """A reply whose ``message`` has some fields replaced."""
    record = _reply(ts, "m0")
    record["message"].update(message)
    return record


@pytest.mark.parametrize("make", [
    lambda ts: {**_reply(ts, "m0"), "message": "not an object"},
    lambda ts: _reply_with(ts, id=["m0"]),
    lambda ts: _reply_with(ts, model={"name": "opus"}),
    lambda ts: _reply_with(ts, usage={"input_tokens": "many", "output_tokens": 5}),
    lambda ts: _reply_with(ts, usage={"input_tokens": 10, "output_tokens": [5]}),
    lambda ts: _reply_with(ts, usage={"input_tokens": -3, "output_tokens": 5}),
    lambda ts: _reply_with(ts, usage={"input_tokens": 10**400, "output_tokens": 5}),
    lambda ts: {**_user(ts), "message": "not an object"},
    lambda ts: {**_user(ts), "message": {"content": [{"type": ["text"]}]}},
], ids=["message", "id", "model", "count-text", "count-list", "count-negative", "count-huge",
        "user-message", "block-type"])
def test_a_record_of_an_unexpected_shape_is_skipped_and_later_refreshes_go_on(env, make):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [make(now - 20), _user(now - 10), _reply(now - 9, "m1", inp=7)])
    ledger = _ledger(backup, config)
    assert [(p.calls, p.sent) for p in ledger.prompts()] == [(1, 7)]
    assert ledger.coverage().complete
    _write(project / "s.jsonl", [_user(now - 5), _reply(now - 4, "m2", inp=3)], mode="a")
    ledger.refresh(ROSTER, force=True)
    again = tokens.Ledger(backup, config_dir=config)
    assert [(p.calls, p.sent) for p in again.prompts(roster=ROSTER)] == [(1, 7), (1, 3)]


def test_a_line_nested_deeper_than_the_parser_goes_is_skipped(env):
    backup, config, project = env
    now = time.time()
    deep = '{"type":"user","x":' + "[" * 100_000 + "]" * 100_000 + "}\n"
    assert len(deep) < 250_000  # sized before it is written
    (project / "s.jsonl").write_text(deep, encoding="utf-8")
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=7)], mode="a")
    assert [(p.calls, p.sent) for p in _ledger(backup, config).prompts()] == [(1, 7)]


def test_a_time_the_platform_cannot_convert_is_no_time(monkeypatch):
    # datetime.timestamp() may raise OverflowError or OSError far from now on
    # platforms with a narrow mktime; Linux converts these, hence the stand-in.
    class _Unconvertible(datetime):
        def timestamp(self):
            raise OverflowError("date value out of range")

        @classmethod
        def fromisoformat(cls, value):
            return cls(1, 1, 1)

    monkeypatch.setattr(tokens, "datetime", _Unconvertible)
    assert tokens._parse_iso_timestamp("0001-01-01T00:00:00Z") is None


def test_a_record_dated_before_1970_is_no_time_and_its_transcript_loads_back(env):
    # A stored ledger holds no time before 1970. A record dated so is no
    # time, so its transcript's entries load back and it is not read again
    # from its start.
    backup, config, project = env
    now = time.time()
    assert tokens._parse_iso_timestamp("1969-12-31T23:58:20Z") is None
    _write(project / "s.jsonl", [{**_user(now - 30), "timestamp": "1969-12-31T23:58:20Z"},
                                 _user(now - 10), _reply(now - 9, "m1", inp=7)])
    saved = _ledger(backup, config)
    loaded = tokens.Ledger(backup, config_dir=config)
    assert loaded._files == saved._files and loaded._sessions == saved._sessions
    assert [p.sent for p in loaded.prompts(roster=ROSTER)] == [7]


def _deny(monkeypatch, name):
    """Make the transcript called ``name`` fail to open, as one without read
    permission does."""
    real_open = open

    def guarded(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == name:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(tokens, "open", guarded, raising=False)


@pytest.mark.parametrize("unreadable", ["folder", "denied"])
def test_a_transcript_that_cannot_be_opened_does_not_stop_the_others(env, monkeypatch, unreadable):
    backup, config, project = env
    now = time.time()
    if unreadable == "folder":
        (project / "a.jsonl").mkdir()  # named like a transcript, walked as a session's folder
    else:
        _write(project / "a.jsonl", [_user(now - 20), _reply(now - 19, "m0")])
        _deny(monkeypatch, "a.jsonl")
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    os.utime(project / "s.jsonl", (now - 100, now - 100))  # read after a.jsonl
    assert [p.calls for p in _ledger(backup, config).prompts()] == [1]


def test_an_unreadable_transcript_counts_as_unread_until_it_can_be_read(env, monkeypatch):
    # It may hold requests from any time before its last change, so the
    # figures from then on stay lower bounds, and nothing is folded past them.
    backup, config, project = env
    now = time.time()
    old = now - 9 * DAY
    _write(project / "a.jsonl", [_user(old), _reply(old + 1, "m0", inp=1000)])
    os.utime(project / "a.jsonl", (now - 60, now - 60))
    _write(project / "b.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=7)])
    span = tokens.Span(ROSTER.tags()["1"], now - 10 * DAY)
    with monkeypatch.context() as denied:
        _deny(denied, "a.jsonl")
        ledger = _ledger(backup, config, clock=_clock(now))
        coverage = ledger.coverage()
        assert not coverage.complete and coverage.pending_until == pytest.approx(now - 60, abs=1)
        assert coverage.pending_bytes == (project / "a.jsonl").stat().st_size
        [count] = ledger.span_totals([span], ROSTER)
        assert (count.sent, count.complete) == (7, False)
        assert not ledger._hours
    ledger.refresh(ROSTER, force=True)
    [count] = ledger.span_totals([span], ROSTER)
    assert (count.sent, count.complete) == (1007, True)
    assert ledger._hours and ledger.coverage().complete


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_link_named_like_a_transcript_is_read_only_when_it_leads_to_one(env):
    # A dangling link and a link to a folder can never be read, so they do
    # not hold the figures back; a link to a transcript is read.
    backup, config, project = env
    now = time.time()
    os.symlink(project / "missing.jsonl", project / "dangling.jsonl")
    (config / "elsewhere").mkdir()
    os.symlink(config / "elsewhere", project / "folder.jsonl")
    _write(config / "elsewhere" / "kept.jsonl", [_user(now - 20), _reply(now - 19, "m0", inp=5)])
    os.symlink(config / "elsewhere" / "kept.jsonl", project / "linked.jsonl")
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=7)])
    ledger = _ledger(backup, config)
    coverage = ledger.coverage()
    assert coverage.complete and coverage.pending_bytes == 0
    assert [p.sent for p in ledger.prompts()] == [5, 7]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_lines_appended_to_a_linked_transcript_are_read_by_the_next_refresh(env):
    # A link counts as the transcript it leads to. The link's own size, the
    # length of the path it holds, is less than the first read takes, so it
    # would hide the lines appended after that read.
    backup, config, project = env
    now = time.time()
    target = config / "elsewhere" / "kept.jsonl"
    target.parent.mkdir()
    _write(target, [_user(now - 20), _reply(now - 19, "m0", inp=5)])
    os.symlink(target, project / "linked.jsonl")
    assert os.lstat(project / "linked.jsonl").st_size < target.stat().st_size
    assert [p.sent for p in _ledger(backup, config).prompts()] == [5]
    _write(target, [_user(now - 10), _reply(now - 9, "m1", inp=7)], mode="a")
    assert [p.sent for p in _ledger(backup, config).prompts()] == [5, 7]


def test_subagent_requests_join_the_parent_prompt(env):
    backup, config, project = env
    now = time.time()
    _write(project / "sess1.jsonl", [_user(now - 100), _reply(now - 99, "m1")])
    sub = project / "sess1" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-a.jsonl", [_user(now - 98, "do a thing"), _reply(now - 97, "s1")])
    prompts = _ledger(backup, config).prompts()
    assert len(prompts) == 1
    assert prompts[0].calls == 2


def test_workflow_agent_files_join_the_parent_prompt(env):
    # Workflow runs write deeper: <session>/subagents/workflows/<run>/<agent>.jsonl.
    # Any file below the session's directory is one of its subagents.
    backup, config, project = env
    now = time.time()
    _write(project / "sess1.jsonl", [_user(now - 100), _reply(now - 99, "m1")])
    run = project / "sess1" / "subagents" / "workflows" / "wf_1"
    run.mkdir(parents=True)
    _write(run / "agent-a.jsonl", [
        _user(now - 98, "do a thing", isSidechain=True), _reply(now - 97, "s1"),
    ])
    [prompt] = _ledger(backup, config).prompts()
    assert prompt.key == "sess1:1" and prompt.calls == 2


def test_incremental_read_and_partial_line(env):
    backup, config, project = env
    now = time.time()
    path = project / "s.jsonl"
    _write(path, [_user(now - 10), _reply(now - 9, "m1")])
    ledger = _ledger(backup, config)
    # A half-written line is left for later, then completed.
    line = json.dumps(_reply(now - 8, "m2"), separators=(",", ":"))
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line[:20])
    ledger.refresh(ROSTER, force=True)
    assert ledger.prompts()[0].calls == 1
    assert ledger.coverage().complete  # a tail being written is not "unread"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line[20:] + "\n")
    ledger.refresh(ROSTER, force=True)
    assert ledger.prompts()[0].calls == 2


def test_an_old_unterminated_tail_is_skipped(env):
    # A crash can leave a file ending without a newline. Once it is older
    # than a request could take, it is stepped over instead of re-read.
    backup, config, project = env
    now = time.time()
    path = project / "s.jsonl"
    _write(path, [_user(now - 10), _reply(now - 9, "m1")])
    with open(path, "ab") as fh:
        fh.write(b"\x00" * 50)
    old = now - tokens._MAX_REQUEST_S - 60
    os.utime(path, (old, old))
    ledger = _ledger(backup, config)
    [info] = ledger._files.values()
    assert info["off"] == path.stat().st_size
    assert ledger.prompts()[0].calls == 1


def test_cache_survives_a_restart(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    _ledger(backup, config)
    reloaded = tokens.Ledger(backup, config_dir=config)  # no refresh: cache only
    assert reloaded.prompts()[0].sent == 42


def test_no_text_or_path_is_stored(env):
    backup, config, project = env
    now = time.time()
    _log_lines(backup, (now - 20, "Removed account 3: zebra@removed.example"),
               (now - 19, "Added account 3: zebra@added.example (org: personal)"))
    _write(project / "s.jsonl", [_user(now - 10, "zebra-prompt-text"), _reply(now - 9, "m1")])
    _ledger(backup, config)
    cached = (backup / "history" / tokens.CACHE_FILENAME).read_text()
    # Neither the prompt nor the reply ("secret reply" in _reply).
    assert "zebra-prompt-text" not in cached and "secret" not in cached
    # The cwd is reduced to its folder name ("myproject").
    assert "/home/x" not in cached
    # No transcript path either: not the config dir (on macOS a tmp path under
    # /private/var, on a real machine the home directory), and not Claude
    # Code's project folder, which spells out the cwd ("-home-x-myproject").
    assert str(config) not in cached
    assert project.name not in cached
    # No email: not the roster's, not one from a log line.
    assert "@" not in cached


def test_a_session_started_in_the_home_directory_shows_as_tilde(env, monkeypatch):
    # The folder name of $HOME is the user name, which must not be stored.
    backup, config, project = env
    # expanduser reads HOME on POSIX and USERPROFILE on Windows.
    monkeypatch.setenv("HOME", "/home/zebrauser")
    monkeypatch.setenv("USERPROFILE", "/home/zebrauser")
    now = time.time()
    _write(project / "s.jsonl", [
        {**_user(now - 10), "cwd": "/home/zebrauser"}, _reply(now - 9, "m1"),
    ])
    assert _ledger(backup, config).prompts()[0].project == "~"
    assert "zebrauser" not in (backup / "history" / tokens.CACHE_FILENAME).read_text()


def test_requests_are_credited_to_the_account_active_at_the_time(env):
    backup, config, project = env
    base = time.time() - 1000
    switch_at = datetime.fromtimestamp(base + 500).strftime("%Y-%m-%d %H:%M:%S")
    (backup / "claude-swap.log").write_text(
        f"{switch_at},000 - INFO - Switched from account 1 to 2\n", encoding="utf-8"
    )
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 700), _reply(base + 701, "m2"),
    ])
    ledger = _ledger(backup, config)
    assert [p.account for p in ledger.prompts()] == ["1", "2"]
    assert set(ledger.totals(0)) == {"1", "2"}


def test_without_any_switch_the_live_slot_pays(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    roster = tokens.Roster({"1": "one@x\n", "2": "two@x\n"}, active="2")
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}


@pytest.mark.parametrize("line, roster, paid", [
    ("Moved slot: 1 (a@x) -> 4", tokens.Roster({"4": "one@x\n", "2": "two@x\n"}, active="4"), "4"),
    ("Swapped slots: 1 (a@x) <-> 2 (b@x)", tokens.Roster({"1": "one@x\n", "2": "two@x\n"}, active="1"), "1"),
], ids=["move", "swap"])
def test_with_no_switch_logged_a_renumbering_keeps_the_live_account_paying(env, line, roster, paid):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 500, line))
    _write(project / "s.jsonl", [_user(base + 100), _reply(base + 101, "m1"),
                                 _user(base + 600), _reply(base + 601, "m2")])
    ledger = _ledger(backup, config, roster)
    assert [p.account for p in ledger.prompts(roster=roster)] == [paid, paid]


def test_a_switch_after_a_move_is_read_in_the_slot_numbers_of_its_day(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 2 to 1"),
               (base + 200, "Moved slot: 1 (a@example.com) -> 4"),
               (base + 500, "Switched from account 4 to 2"))
    _write(project / "s.jsonl", [_user(base + 300), _reply(base + 301, "m1"),
                                 _user(base + 600), _reply(base + 601, "m2")])
    roster = tokens.Roster({"4": "a@example.com\norg-1", "2": "b@example.com\norg-1"}, active="2")
    ledger = _ledger(backup, config, roster)
    assert [p.account for p in ledger.prompts(roster=roster)] == ["4", "2"]


def test_a_request_before_a_switch_keeps_its_account_through_a_later_swap(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 500, "Switched from account 1 to 2"),
               (base + 800, "Swapped slots: 1 (a@example.com) <-> 2 (b@example.com)"))
    _write(project / "s.jsonl", [_user(base + 100), _reply(base + 101, "m1"),
                                 _user(base + 700), _reply(base + 701, "m2")])
    roster = tokens.Roster({"2": "a@example.com\norg-1", "1": "b@example.com\norg-1"}, active="1")
    ledger = _ledger(backup, config, roster)
    assert [p.account for p in ledger.prompts(roster=roster)] == ["2", "1"]


def test_missing_projects_dir_is_harmless(tmp_path):
    ledger = tokens.Ledger(tmp_path, config_dir=tmp_path / "nothing")
    ledger.refresh(ROSTER, force=True)
    assert ledger.prompts() == []
    assert not (tmp_path / "history").exists()  # no ledger file and no lock file


def test_a_ledger_whose_projects_folder_is_gone_reads_the_account_changes_logged_since(env):
    # Slot 2 was active when the request was sent. The folder then went away,
    # and the two slots were swapped: the request the ledger kept follows its
    # account to slot 1, as with the folder there, and nothing is written.
    backup, config, project = env
    base = time.time() - 1000
    switched = (base + 100, "Switched from account 1 to 2")
    _log_lines(backup, switched)
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1")])
    before = tokens.Roster({"1": "two@x\n", "2": "one@x\n", "3": "three@x\n"}, active="2")
    assert [p.account for p in _ledger(backup, config, before).prompts()] == ["2"]
    shutil.rmtree(config / "projects")
    _log_lines(backup, switched, (base + 500, "Swapped slots: 1 (a@x) <-> 2 (b@x)"))
    saved = (backup / "history" / tokens.CACHE_FILENAME).read_bytes()
    ledger = tokens.Ledger(backup, config_dir=config)  # the next command
    assert ledger.refresh(ROSTER, force=True)
    assert [p.account for p in ledger.prompts()] == ["1"]
    assert (backup / "history" / tokens.CACHE_FILENAME).read_bytes() == saved


def test_a_ledger_without_its_projects_folder_reads_the_log_only_under_its_scan_lock(env):
    # A thread that holds the lock is scanning: the refresh returns at once
    # without reading the log, and the next refresh reads it.
    backup, config, _project = env
    shutil.rmtree(config / "projects")
    _log_switches(backup, (time.time() - 100, "1", "2"))
    ledger = tokens.Ledger(backup, config_dir=config)
    with ledger._scan_lock:
        assert ledger.refresh(ROSTER, force=True)
        assert ledger._events == []
    assert ledger.refresh(ROSTER, force=True)
    assert [event.kind for event in ledger._events] == ["switch"]


def test_transcripts_and_the_cleanup_period_follow_claude_config_dir(temp_home, monkeypatch):
    # Claude Code keeps its whole config home, transcripts included, where
    # CLAUDE_CONFIG_DIR points; the default profile is then not read.
    profile = temp_home / "profile"
    project = profile / "projects" / "-home-x-myproject"
    project.mkdir(parents=True)
    (profile / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 10}), encoding="utf-8")
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    monkeypatch.setattr(tokens, "_LEDGERS", {})
    assert tokens.transcripts_present()
    default = temp_home / ".claude" / "projects" / "-home-x-other"
    default.mkdir(parents=True)
    _write(default / "d.jsonl", [_user(now - 10), _reply(now - 9, "d1", inp=5)])
    ledger = tokens.ledger_for(temp_home / "cswap")
    ledger.refresh(ROSTER, force=True)
    assert [p.sent for p in ledger.prompts()] == [42]
    assert ledger.coverage().history_from == tokens._history_floor(ledger.coverage().scanned_at, 10 * DAY)
    # A ledger built without a home takes the variable too, and the shared
    # ledger is the set home's.
    assert tokens.Ledger(temp_home / "cswap").projects_dir == (profile / "projects").resolve()
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert tokens.ledger_for(temp_home / "cswap") is not ledger


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_profile_that_links_projects_knows_each_transcript_under_one_key(temp_home, monkeypatch):
    # A `cswap run` profile links projects/ to the default one; whichever
    # home is set, a transcript is read once, into the default's ledger.
    shared = temp_home / ".claude" / "projects" / "-home-x-myproject"
    shared.mkdir(parents=True)
    now = time.time()
    _write(shared / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    profile = temp_home / "profile"
    profile.mkdir()
    os.symlink(temp_home / ".claude" / "projects", profile / "projects")
    backup = temp_home / "cswap"
    by_default = tokens.Ledger(backup)
    by_default.refresh(ROSTER, force=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    by_profile = tokens.Ledger(backup)
    assert by_profile.projects_dir == by_default.projects_dir
    assert by_profile.cache_path == by_default.cache_path == backup / "history" / tokens.CACHE_FILENAME
    by_profile.refresh(ROSTER, force=True)
    assert by_profile._files == by_default._files


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_profile_that_links_projects_keeps_its_own_cleanup_period(temp_home, monkeypatch):
    # Claude Code run under the profile deletes by the profile's settings.
    shared = temp_home / ".claude" / "projects" / "-home-x-myproject"
    shared.mkdir(parents=True)
    now = time.time()
    _write(shared / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    profile = temp_home / "profile"
    profile.mkdir()
    os.symlink(temp_home / ".claude" / "projects", profile / "projects")
    (profile / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 10}), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    monkeypatch.setattr(tokens, "_LEDGERS", {})
    ledger = tokens.ledger_for(temp_home / "cswap")
    ledger.refresh(ROSTER, force=True)
    coverage = ledger.coverage()
    assert coverage.history_from == tokens._history_floor(coverage.scanned_at, 10 * DAY)


def test_a_scan_under_another_config_home_keeps_to_its_own_ledger(temp_home, monkeypatch):
    # The default profile cannot read a transcript of nine days ago yet. A
    # refresh under another CLAUDE_CONFIG_DIR reads a projects/ of its own;
    # it neither forgets the default's files nor folds past that request.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    backup = temp_home / "cswap"
    now = time.time()
    old = now - 9 * DAY
    default = temp_home / ".claude" / "projects" / "-home-x-myproject"
    default.mkdir(parents=True)
    _write(default / "a.jsonl", [_user(old), _reply(old + 1, "m0", inp=1000)])
    os.utime(default / "a.jsonl", (now - 60, now - 60))
    _write(default / "b.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=7)])
    profile = temp_home / "profile"
    other = profile / "projects" / "-home-x-other"
    other.mkdir(parents=True)
    _write(other / "o.jsonl", [_user(now - 20), _reply(now - 19, "o1", inp=5)])
    span = tokens.Span(ROSTER.tags()["1"], now - 10 * DAY)
    with monkeypatch.context() as denied:
        _deny(denied, "a.jsonl")
        tokens.Ledger(backup, clock=_clock(now)).refresh(ROSTER, force=True)
        denied.setenv("CLAUDE_CONFIG_DIR", str(profile))
        elsewhere = tokens.Ledger(backup, clock=_clock(now))
        elsewhere.refresh(ROSTER, force=True)
    [count] = elsewhere.span_totals([span], ROSTER)
    assert (count.sent, count.complete) == (5, True)
    ledger = tokens.Ledger(backup, clock=_clock(now))
    assert ledger.cache_path.name == tokens.CACHE_FILENAME != elsewhere.cache_path.name
    ledger.refresh(ROSTER, force=True)
    [count] = ledger.span_totals([span], ROSTER)
    assert (count.sent, count.complete) == (1007, True)


# -- Edge cases raised in review of #612 (zyuzka) ----------------------------
#
# A switch can land while a request is in flight, while a prompt is being
# answered, while two sessions run side by side, or while a subagent works.
# Each request must go to the account it was *sent* on. And one response can
# appear in more than one record or file, and must be counted once.


def test_request_in_flight_during_a_switch_stays_with_the_account_that_sent_it(env):
    # Sent on account 1 at +100, switch to 2 at +105, reply written at +110.
    # The reply's own timestamp is after the switch, but the request left
    # (and was paid for) before it.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 105, "1", "2"))
    _write(project / "s.jsonl", [_user(base + 100), _reply(base + 110, "m1", inp=40)])
    ledger = _ledger(backup, config)
    assert ledger.totals(0) == {
        "1": {"sent": 40, "received": 5, "calls": 1, "prompts": 1, "cache_read": 0,
              "uncertain_calls": 0, "uncertain_sent": 0}
    }
    assert ledger.prompts()[0].accounts == {"1": {"calls": 1, "sent": 40, "received": 5}}


def test_a_switch_mid_prompt_splits_that_prompt_between_accounts(env):
    # One prompt, two requests: the first on account 1, then a switch while a
    # tool ran, then the second on account 2. Crediting the whole prompt to
    # whoever was active when it was typed would bill account 1 for both.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 100),
        _reply(base + 101, "m1", inp=10, out=1),   # sent +100 -> account 1
        _tool_result(base + 200),                  # tool finished after the switch
        _reply(base + 201, "m2", inp=20, out=2),   # sent +200 -> account 2
    ])
    ledger = _ledger(backup, config)

    [prompt] = ledger.prompts()
    assert prompt.account == "1"  # who served the first request
    assert prompt.split
    assert prompt.accounts == {
        "1": {"calls": 1, "sent": 10, "received": 1},
        "2": {"calls": 1, "sent": 20, "received": 2},
    }

    totals = ledger.totals(0)
    assert (totals["1"]["sent"], totals["2"]["sent"]) == (10, 20)
    # A split prompt counts once under each account that served it.
    assert totals["1"]["prompts"] == totals["2"]["prompts"] == 1


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_split_prompt_names_its_accounts_in_the_order_they_were_sent_on(env, copy_read_first):
    # A session forked after a compaction holds a copy of m2 alone. Read
    # first, that copy comes before m1 in the ledger, and account 2 must
    # still come second.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=10, out=1),
        _tool_result(base + 200), _reply(base + 201, "m2", inp=20, out=2),
    ])
    _write(project / "fork.jsonl", [
        {"type": "system", "subtype": "compact_boundary", "timestamp": _iso(base + 300)},
        _user(base + 300, "summary", isCompactSummary=True), _reply(base + 201, "m2", inp=20, out=2),
    ])
    # The newest session is read first.
    os.utime(project / ("s.jsonl" if copy_read_first else "fork.jsonl"), (base + 202, base + 202))
    [prompt] = _ledger(backup, config).prompts()
    assert (prompt.account, list(prompt.accounts)) == ("1", ["1", "2"])


def test_a_split_prompt_puts_an_account_only_its_subagent_sent_on_in_send_order(env):
    # m1 goes on account 1, the subagent's s1 on 2 and m3 on 3. The subagent's
    # transcript is read after its session's.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"), (base + 300, "2", "3"))
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=10, out=1),
        _tool_result(base + 400), _reply(base + 401, "m3", inp=30, out=3),
    ])
    sub = project / "s" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-a.jsonl", [_user(base + 200, "do x"), _reply(base + 201, "s1", inp=20, out=2)])
    [prompt] = _ledger(backup, config).prompts()
    assert (prompt.account, list(prompt.accounts)) == ("1", ["1", "2", "3"])


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_split_prompt_names_its_models_in_the_order_they_were_sent_to(env, copy_read_first):
    # A session forked after a compaction holds a copy of m2, which went to
    # another model than m1 and m3. Read first, that copy comes before m1 in
    # the ledger, and its model must still come second.
    backup, config, project = env
    base = time.time() - 1000
    other = "claude-haiku-5"
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=10, out=1),
        _tool_result(base + 200), _reply(base + 201, "m2", inp=20, out=2, model=other),
        _tool_result(base + 250), _reply(base + 251, "m3", inp=30, out=3),
    ])
    _write(project / "fork.jsonl", [
        {"type": "system", "subtype": "compact_boundary", "timestamp": _iso(base + 300)},
        _user(base + 300, "summary", isCompactSummary=True), _reply(base + 201, "m2", inp=20, out=2, model=other),
    ])
    # The newest session is read first.
    os.utime(project / ("s.jsonl" if copy_read_first else "fork.jsonl"), (base + 202, base + 202))
    [prompt] = _ledger(backup, config).prompts()
    assert (list(prompt.accounts), list(prompt.models)) == (["1", "2"], ["claude-opus-5-5", other])


@pytest.mark.parametrize("newer", ["agent-a", "agent-b"])
def test_models_first_sent_at_the_same_time_go_by_name(env, newer):
    # Two subagents start at once from one prompt, each on a model of its
    # own; a session's subagents are read newest first.
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "s.jsonl", [_user(base + 100), _reply(base + 101, "m1", inp=10, out=1)])
    sub = project / "s" / "subagents"
    sub.mkdir(parents=True)
    for name, model in (("agent-a", "claude-b"), ("agent-b", "claude-a")):
        _write(sub / f"{name}.jsonl", [_user(base + 200, "task"), _reply(base + 201, f"{name}-r", model=model)])
        at = base + (300 if name == newer else 250)
        os.utime(sub / f"{name}.jsonl", (at, at))
    [prompt] = _ledger(backup, config).prompts()
    assert list(prompt.models) == ["claude-opus-5-5", "claude-a", "claude-b"]


def test_requests_just_after_a_switch_are_reported_as_uncertain(env):
    # Crediting by send time assumes Claude Code used the new login from its
    # first request after the switch. Nothing in the transcript proves it, so
    # requests sent within UNCERTAIN_AFTER_SWITCH_S of a switch are counted
    # separately, to show how much of the report rests on that assumption.
    backup, config, project = env
    base = time.time() - 1000
    window = tokens.UNCERTAIN_AFTER_SWITCH_S
    _log_switches(backup, (base + 100, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 50), _reply(base + 51, "m1", inp=1),                  # before: sure
        _tool_result(base + 110), _reply(base + 111, "m2", inp=2),         # 10 s after: unsure
        _tool_result(base + 100 + window + 5), _reply(base + 100 + window + 6, "m3", inp=4),
    ])
    totals = _ledger(backup, config).totals(0)
    assert (totals["1"]["uncertain_calls"], totals["1"]["uncertain_sent"]) == (0, 0)
    assert (totals["2"]["uncertain_calls"], totals["2"]["uncertain_sent"]) == (1, 2)
    assert totals["2"]["calls"] == 2  # still credited to the new account


@pytest.mark.parametrize("after, uncertain", [(59.5, 1), (60.0, 0)], ids=["inside", "at-the-end"])
def test_the_uncertain_band_ends_a_minute_after_the_switch(env, after, uncertain):
    # docs/tokens.md: requests sent within a minute after a switch. Whole
    # seconds, since a log stamp keeps milliseconds only.
    backup, config, project = env
    base = float(int(time.time()) - 1000)
    _log_switches(backup, (base + 100, "1", "2"))
    _write(project / "s.jsonl", [_user(base + 100 + after), _reply(base + 101 + after, "m1", inp=3)])
    totals = _ledger(backup, config).totals(0)
    assert (totals["2"]["calls"], totals["2"]["uncertain_calls"]) == (1, uncertain)


def test_overlapping_sessions_are_each_credited_by_time(env):
    # Two terminals, one login. Session A runs across the switch, session B
    # starts after it. Each request goes to the account of its own send time.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 300, "1", "2"))
    _write(project / "a.jsonl", [
        _user(base + 100), _reply(base + 101, "a1", inp=1),
        _tool_result(base + 350), _reply(base + 351, "a2", inp=2),
    ])
    _write(project / "b.jsonl", [
        _user(base + 200), _reply(base + 201, "b1", inp=4),
        _tool_result(base + 400), _reply(base + 401, "b2", inp=8),
    ])
    totals = _ledger(backup, config).totals(0)
    assert totals["1"]["sent"] == 1 + 4   # a1, b1: both sent before +300
    assert totals["2"]["sent"] == 2 + 8   # a2, b2: both sent after
    assert totals["1"]["prompts"] == totals["2"]["prompts"] == 2


def test_subagent_requests_after_a_switch_go_to_the_new_account(env):
    # The parent prompt was typed on account 1. Its subagent kept working
    # after the switch to 2, and those requests were paid by 2.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "sess1.jsonl", [_user(base + 100), _reply(base + 101, "m1", inp=10)])
    sub = project / "sess1" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-a.jsonl", [
        _user(base + 102, "parent's instructions"), _reply(base + 103, "s1", inp=20),
        _tool_result(base + 200), _reply(base + 201, "s2", inp=40),
    ])
    [prompt] = _ledger(backup, config).prompts()
    assert prompt.key == "sess1:1"  # joined the parent prompt, not "sess1:0"
    assert {slot: share["sent"] for slot, share in prompt.accounts.items()} == {
        "1": 10 + 20, "2": 40,
    }


def test_newest_sessions_are_read_first_and_main_transcripts_before_their_subagents(env):
    # A subagent request finds its prompt in the parent's file, so the parent
    # is read first; the newest session comes first, so a bounded read
    # completes the recent windows before the old ones.
    backup, config, project = env
    now = time.time()
    _write(project / "old.jsonl", [_user(now - 500), _reply(now - 499, "o1")])
    _write(project / "new.jsonl", [_user(now - 100), _reply(now - 99, "n1")])
    sub = project / "new" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-a.jsonl", [_user(now - 98, isSidechain=True), _reply(now - 97, "s1")])
    os.utime(project / "old.jsonl", (now - 499, now - 499))
    os.utime(project / "new.jsonl", (now - 99, now - 99))
    os.utime(sub / "agent-a.jsonl", (now - 97, now - 97))
    ledger = tokens.Ledger(backup, config_dir=config)
    walked, _cut = ledger._walk(None)
    ordered = [item[0].name for item in ledger._scan_order(walked)]
    assert ordered == ["new.jsonl", "agent-a.jsonl", "old.jsonl"]


def test_a_response_copied_into_a_resumed_session_is_counted_once(env):
    # Resuming or forking a session starts a new file that repeats earlier
    # records, message ids included. Counting per file would double them.
    backup, config, project = env
    now = time.time()
    original = [_user(now - 100), _reply(now - 99, "m1", inp=100)]
    _write(project / "first.jsonl", original)
    _write(project / "resumed.jsonl", original + [_user(now - 50), _reply(now - 49, "m2", inp=7)])
    ledger = _ledger(backup, config)
    assert sum(p.calls for p in ledger.prompts()) == 2
    assert sum(row["sent"] for row in ledger.totals(0).values()) == 100 + 7


def test_a_response_copied_into_a_later_scan_is_still_counted_once(env):
    # Same as above, but the copy appears after the original was already
    # read. The message ids remembered in the cache must catch it.
    backup, config, project = env
    now = time.time()
    _write(project / "first.jsonl", [_user(now - 100), _reply(now - 99, "m1", inp=100)])
    _ledger(backup, config)
    _write(project / "resumed.jsonl", [_user(now - 100), _reply(now - 99, "m1", inp=100)])
    restarted = _ledger(backup, config)  # loads the cache, then reads the copy
    assert sum(p.calls for p in restarted.prompts()) == 1


def test_a_copy_keeps_the_earliest_send_time_whatever_the_read_order(env):
    # A copy that Claude Code re-stamped later must not move the request
    # across a switch, whichever file is read first.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "first.jsonl", [_user(base + 100), _reply(base + 101, "m1", out=5)])
    _write(project / "copy.jsonl", [_user(base + 200), _reply(base + 201, "m1", out=9)])
    for order in ((base + 101, base + 201), (base + 201, base + 101)):
        os.utime(project / "first.jsonl", (order[0], order[0]))
        os.utime(project / "copy.jsonl", (order[1], order[1]))
        for stale in (backup / "history").glob("*"):
            stale.unlink()
        totals = _ledger(backup, config).totals(0)
        assert set(totals) == {"1"}
        assert (totals["1"]["calls"], totals["1"]["received"]) == (1, 9)


def _carried_over(summary_ts, reply_ts, msg_id):
    """The start of the transcript a compacted session goes on in.

    As Claude Code 2.1.287 and 2.1.346 write it: the boundary, the summary,
    then a copy of a reply from before the compaction with its time and
    message id and all four usage counts 0.
    """
    return [{"type": "system", "subtype": "compact_boundary", "timestamp": _iso(summary_ts)},
            _user(summary_ts, "summary", isCompactSummary=True),
            _reply(reply_ts, msg_id, inp=0, out=0)]


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_reply_copied_with_zero_usage_counts_once_with_its_own_sizes(env, copy_read_first):
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "old.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    _write(project / "new.jsonl", [
        *_carried_over(base + 300, base + 101, "m1"), _user(base + 400), _reply(base + 401, "m2", inp=7, out=2),
    ])
    # The newest session is read first.
    os.utime(project / ("old.jsonl" if copy_read_first else "new.jsonl"), (base + 402, base + 402))
    prompts = _ledger(backup, config).prompts()
    assert [(p.calls, p.sent, p.received) for p in prompts] == [(1, 952, 30), (1, 7, 2)]


def test_a_reply_read_a_refresh_after_its_zero_usage_copy_keeps_its_own_sizes(env):
    # The original transcript cannot be opened when the copy is read, and is
    # read on the next refresh.
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "old.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    _write(project / "new.jsonl", [
        *_carried_over(base + 300, base + 101, "m1"), _user(base + 400), _reply(base + 401, "m2", inp=7, out=2),
    ])
    scan_file = tokens.Ledger._scan_file

    def unreadable(self, path, *args, **kwargs):
        if path.name == "old.jsonl":
            raise PermissionError(13, "Permission denied")
        return scan_file(self, path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tokens.Ledger, "_scan_file", unreadable)
        assert sum(p.sent for p in _ledger(backup, config).prompts()) == 7
    prompts = _ledger(backup, config).prompts()
    assert [(p.calls, p.sent, p.received) for p in prompts] == [(1, 952, 30), (1, 7, 2)]


def test_a_zero_usage_copy_of_a_reply_sent_before_the_eight_days_kept_adds_nothing(env):
    # The reply was sent nine days ago and its session went on, so its
    # transcript is read; the copy, with the reply's time, comes later.
    backup, config, project = env
    now = time.time()
    sent = now - 9 * DAY
    _write(project / "old.jsonl", [
        _user(sent), _reply(sent + 1, "m1", inp=2, cache_read=900, cache_write=50, out=30),
        _user(now - 100), _reply(now - 99, "m2", inp=5, out=1),
    ])
    _ledger(backup, config)
    _write(project / "new.jsonl", [
        *_carried_over(now - 50, sent + 1, "m1"), _user(now - 40), _reply(now - 39, "m3", inp=7, out=2),
    ])
    prompts = _ledger(backup, config).prompts()
    assert [(p.calls, p.sent, p.received) for p in prompts] == [(1, 5, 1), (1, 7, 2)]


def test_a_record_with_all_four_usage_counts_zero_is_no_request(env):
    # The zero-usage copy of a reply no transcript holds, and an all-zero
    # record after an owner record: neither counts, notes the session or
    # places the owner record; the next request does.
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "new.jsonl", [
        _owner("acct-1"), *_carried_over(base + 300, base + 101, "m1"), _user(base + 400),
        _reply(base + 401, "m2", inp=7, out=2), _owner("acct-2"), _reply(base + 500, "m3", inp=0, out=0),
        _user(base + 600), _reply(base + 601, "m4", inp=5, out=1),
    ])
    ledger = _ledger(backup, config)
    assert [(p.calls, p.sent, p.received) for p in ledger.prompts()] == [(1, 7, 2), (1, 5, 1)]
    meta = ledger._sessions["new"]
    assert meta[tokens._FIRST] == pytest.approx(base + 400, abs=0.01)
    assert [record[0] for record in meta[tokens._OWNERS]] == [
        pytest.approx(base + 400, abs=0.01), pytest.approx(base + 600, abs=0.01)]


@pytest.mark.parametrize(("counts", "sent", "received", "cache_read"), [
    ((500, 0, 0, 0), 500, 0, 0),
    ((0, 500, 0, 0), 500, 0, 500),
    ((0, 0, 500, 0), 500, 0, 0),
    ((0, 0, 0, 500), 0, 500, 0),
], ids=["input", "cache-read", "cache-write", "output"])
def test_a_reply_with_only_one_usage_count_above_zero_is_a_request(env, counts, sent, received, cache_read):
    # Each count alone above 0 makes a request, and is all the reply sent or
    # received: only a reply whose four counts are all 0 made no request.
    backup, config, project = env
    base = time.time() - 1000
    inp, read, write, out = counts
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=inp, cache_read=read, cache_write=write, out=out),
    ])
    [prompt] = _ledger(backup, config).prompts()
    assert (prompt.calls, prompt.sent, prompt.received, prompt.cache_read) == (1, sent, received, cache_read)


@pytest.mark.parametrize(("first", "later", "sent", "cache_read"), [
    ((0, 900, 50), (2, 0, 0), 950, 900),
    ((0, 0, 100), (60, 0, 0), 100, 0),
    ((10, 0, 0), (0, 10, 0), 10, 0),
    ((2, 0, 0), (0, 900, 50), 950, 900),
    ((60, 0, 0), (0, 0, 100), 100, 0),
    ((60, 0, 0), (0, 100, 0), 100, 100),
], ids=["larger-read-first", "not-field-by-field", "tie-keeps-the-first", "larger-read-later",
        "more-by-cache-write", "more-by-cache-read"])
def test_copies_of_a_reply_keep_the_input_sizes_of_the_copy_that_sent_the_most(env, first, later, sent, cache_read):
    # Input, cache read and cache write come together from the copy whose
    # sum of the three is the largest, and a tie keeps the copy read first.
    backup, config, project = env
    base = time.time() - 1000
    for name, (inp, read, write), mtime in (("a", first, base + 300), ("b", later, base + 200)):
        _write(project / f"{name}.jsonl", [
            _user(base + 100), _reply(base + 101, "m1", inp=inp, cache_read=read, cache_write=write),
        ])
        # The newest session is read first.
        os.utime(project / f"{name}.jsonl", (mtime, mtime))
    [prompt] = _ledger(backup, config).prompts()
    assert (prompt.calls, prompt.sent, prompt.cache_read) == (1, sent, cache_read)


@pytest.mark.parametrize("summary_first", [True, False], ids=["after-the-summary", "first-in-the-file"])
def test_a_zero_usage_copy_does_not_trigger_the_next_request(env, summary_first):
    # m2 follows the copy of m1 with no user record between, 209 s after the
    # copy's time: it was sent after the summary, or when it was written,
    # not when m1 was. The switch to account 2 lies between.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 200, "1", "2"))
    _write(project / "old.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    copy = _carried_over(base + 300, base + 101, "m1")
    _write(project / "new.jsonl", [*(copy if summary_first else copy[-1:]), _reply(base + 310, "m2", inp=7, out=2)])
    totals = _ledger(backup, config).totals(0)
    assert {slot: (row["calls"], row["sent"]) for slot, row in totals.items()} == {"1": (1, 952), "2": (1, 7)}


def test_a_record_claude_code_made_up_still_triggers_the_next_request(env):
    # A record Claude Code made up locally has all four counts 0 too, but is
    # no reply: like a user record, it marks when the next request was
    # triggered, here after the switch to account 2.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 200, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=5, out=1),
        _reply(base + 250, "x1", inp=0, out=0, model="<synthetic>"), _reply(base + 260, "m2", inp=7, out=2),
    ])
    totals = _ledger(backup, config).totals(0)
    assert {slot: (row["calls"], row["sent"]) for slot, row in totals.items()} == {"1": (1, 5), "2": (1, 7)}


def test_a_block_after_a_tool_result_is_not_a_new_request(env):
    # With parallel tool calls Claude Code writes: block 1 (tool call), its
    # tool result, block 2 (tool call) - all from one response. Block 2
    # repeats the message id and must not count as a second request.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [
        _user(now - 10), _reply(now - 9, "m1"), _tool_result(now - 8), _reply(now - 7, "m1"),
    ])
    assert _ledger(backup, config).prompts()[0].calls == 1


def test_a_later_block_reporting_more_output_wins(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", out=5),
                                 _reply(now - 8, "m1", out=9)])
    assert _ledger(backup, config).prompts()[0].received == 9


def test_a_long_gap_before_a_reply_falls_back_to_the_reply_time(env):
    # A trigger an hour before its reply is not a real request time (the
    # session was resumed, or the trigger record is missing). Use the reply
    # time, which puts this request after the switch.
    backup, config, project = env
    base = time.time() - 10_000
    _log_switches(backup, (base + 1800, "1", "2"))
    _write(project / "s.jsonl", [_user(base), _reply(base + 3600, "m1")])
    assert set(_ledger(backup, config).totals(0)) == {"2"}


def test_a_retried_request_is_sent_when_the_retry_goes_out(env):
    # The prompt was typed on account 1, the first attempt failed, and the
    # retry Claude Code announced went out after the switch: account 2 paid.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 100), _retry(base + 120, 60_000), _reply(base + 185, "m1"),
    ])
    assert set(_ledger(backup, config).totals(0)) == {"2"}


@pytest.mark.parametrize("delay", [10**400, -5, 2 * 3600 * 1000])
def test_a_retry_announced_out_of_reach_moves_no_send_time(env, delay):
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "s.jsonl", [_user(base + 100), _retry(base + 120, delay), _reply(base + 185, "m1")])
    [request] = _ledger(backup, config)._requests
    assert request.sent_ts == pytest.approx(base + 100, abs=0.01)  # the prompt stays the trigger


def test_hours_filter_uses_the_send_time(env):
    # Sent before the cut-off, written after it: outside the window, like
    # the list's figures (one notion of time).
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "s.jsonl", [_user(base + 90), _reply(base + 110, "m1")])
    ledger = _ledger(backup, config)
    assert ledger.totals(base + 100) == {}
    assert ledger.prompts(base + 100) == []
    assert set(ledger.totals(base + 80)) == {"1"}


def test_switches_in_rotated_logs_are_read(env):
    # The log rotates at 1 MB. A switch only in claude-swap.log.1 must still
    # count, or older requests land on the wrong account.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 100, "1", "2"), name="claude-swap.log.1")
    _log_switches(backup, (base + 500, "2", "3"))
    _write(project / "s.jsonl", [
        _user(base + 50), _reply(base + 51, "m1"),
        _user(base + 200), _reply(base + 201, "m2"),
        _user(base + 600), _reply(base + 601, "m3"),
    ])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["1", "2", "3"]


def test_switches_survive_log_rotation(env):
    # Once read, a switch stays in the ledger even after the log that held
    # it is gone.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 100, "1", "2"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1")])
    _ledger(backup, config)
    (backup / "claude-swap.log").unlink()
    _write(project / "s.jsonl", [_user(base + 300), _reply(base + 301, "m2")], mode="a")
    assert set(_ledger(backup, config).totals(0)) == {"2"}


def test_switch_times_keep_their_milliseconds(env):
    # Sent 0.3 s before a switch logged at ...,800 ms. Dropping the
    # milliseconds would move the switch earlier than the request.
    backup, config, project = env
    base = float(int(time.time()) - 1000)
    _log_switches(backup, (base + 0.8, "1", "2"))
    _write(project / "s.jsonl", [_user(base + 0.5), _reply(base + 2, "m1")])
    assert set(_ledger(backup, config).totals(0)) == {"1"}


def test_activations_and_a_switch_from_nowhere_count_as_switches(env):
    # A forced activation and a switch with no prior live account are logged
    # with other words than a plain switch.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup,
               (base + 100, "Switched from account None to 2"),
               (base + 300, "Activated account 3 (forced, backup of current login skipped)"),
               (base + 500, "Activated account 1 (no prior live account)"))
    _write(project / "s.jsonl", [
        _user(base + 50), _reply(base + 51, "m0"),
        _user(base + 200), _reply(base + 201, "m1"),
        _user(base + 400), _reply(base + 401, "m2"),
        _user(base + 600), _reply(base + 601, "m3"),
    ])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["?", "2", "3", "1"]


def test_a_line_read_again_under_another_time_zone_is_the_same_event(env, monkeypatch):
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 100, "1", "2"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1")])
    ledger = _ledger(backup, config)
    assert len(ledger._events) == 1
    if sys.platform == "win32":
        return  # no tzset
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    time.tzset()
    try:
        ledger.refresh(ROSTER, force=True)
        assert len(ledger._events) == 1
        assert set(ledger.totals(0)) == {"2"}
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


# -- Identity: history follows the account through renumbering ---------------


def test_history_follows_an_account_through_a_swap(env):
    # Slot 2 was active when the request was sent; the two slots were then
    # swapped, so that account is slot 1 today.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 1 to 2"),
               (base + 500, "Swapped slots: 1 (a@x) <-> 2 (b@x)"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1"),
                                 _user(base + 600), _reply(base + 601, "m2")])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["1", "1"]


def test_history_follows_an_account_through_a_move(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 1 to 2"),
               (base + 500, "Moved slot: 2 (a@x) -> 5"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1")])
    roster = tokens.Roster({"1": "one@x\n", "5": "five@x\n"}, active="5")
    assert [p.account for p in _ledger(backup, config, roster).prompts(roster=roster)] == ["5"]


def test_a_removed_account_resolves_through_the_line_that_re_added_it(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 1 to 2"),
               (base + 500, "Removed account 2: two@x"),
               (base + 600, "Added account 2: two@x (org: personal)"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1")])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["2"]


def test_a_removed_account_never_resolves_to_a_live_one_by_email_alone(env):
    # The slot was re-used by another account: the old one's tokens stay
    # under a tag of their own ("?" in the slot views).
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 1 to 2"),
               (base + 500, "Removed account 2: old@x"),
               (base + 600, "Added account 2 from file: two@x"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1")])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["?"]


# A plain add stores the login Claude Code is using and makes it the active
# account; cswap logs only the add line, no switch.
_PLAIN_ADD = (
    "Switched from account 1 to 2",
    "Added account 3: three@x (org: personal)",
    "Switched from account 3 to 1",
)


def _three_prompts(project, base):
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1"),
                                 _user(base + 400), _reply(base + 401, "m2"),
                                 _user(base + 600), _reply(base + 601, "m3")])


def test_a_plain_add_makes_the_added_account_the_one_that_pays(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, *zip((base + 100, base + 300, base + 500), _PLAIN_ADD))
    _three_prompts(project, base)
    assert [p.account for p in _ledger(backup, config).prompts()] == ["2", "3", "1"]


def test_requests_before_the_first_account_line_go_to_the_account_a_plain_add_saved(env):
    # Claude Code was signed in to that account when cswap added it, which is
    # a better guess for the time before than today's live slot.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 300, "Added account 2: two@x (org: personal)"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1"),
                                 _user(base + 400), _reply(base + 401, "m2")])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["2", "2"]


def test_a_plain_update_makes_that_slot_the_one_that_pays(env):
    # The slot is still resolved after a later removal and a re-add by
    # sign-in, which itself changes no account.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 1 to 2"),
               (base + 300, "Updated credentials for account 3: three@x"),
               (base + 500, "Removed account 3: three@x"),
               (base + 550, "Added account 3 by sign-in: three@x (org: personal)"))
    _three_prompts(project, base)
    assert [p.account for p in _ledger(backup, config).prompts()] == ["2", "3", "3"]


def test_sign_in_lines_and_an_add_from_a_token_change_no_account(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 1 to 2"),
               (base + 300, "Updated credentials for account 3 by sign-in: three@x"),
               (base + 350, "Added account 5 by sign-in: five@x (org: personal)"),
               (base + 500, "Added account 4 from token: four@x"))
    _three_prompts(project, base)
    roster = tokens.Roster({**ROSTER.slots, "4": "four@x\n", "5": "five@x\n"}, active="2")
    ledger = _ledger(backup, config, roster)
    assert [p.account for p in ledger.prompts(roster=roster)] == ["2", "2", "2"]


def test_a_plain_update_is_resolved_through_later_renumbering(env):
    # The only account line: slot 3 was live before it too, and that account
    # is slot 1 today.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 300, "Updated credentials for account 3: one@x"),
               (base + 500, "Swapped slots: 3 (one@x) <-> 1 (three@x)"))
    _write(project / "s.jsonl", [_user(base + 200), _reply(base + 201, "m1"),
                                 _user(base + 400), _reply(base + 401, "m2")])
    assert [p.account for p in _ledger(backup, config).prompts()] == ["1", "1"]


def test_a_plain_add_or_update_opens_no_uncertain_band(env):
    # Claude Code already used the login cswap recorded, so the requests right
    # after the line do not rest on it picking up a switch.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Added account 2: two@x (org: personal)"),
               (base + 300, "Updated credentials for account 3: three@x"))
    _write(project / "s.jsonl", [_user(base + 110), _reply(base + 111, "m1"),
                                 _user(base + 310), _reply(base + 311, "m2")])
    totals = _ledger(backup, config).totals(0)
    assert [(totals[slot]["calls"], totals[slot]["uncertain_calls"]) for slot in ("2", "3")] == [
        (1, 0), (1, 0),
    ]


def test_identity_tag_matches_the_plan_store_key():
    assert tokens.identity_tag("a@x", "org-1") == tokens.tag_for_key(
        subscription.identity_key("a@x", "org-1")
    )
    assert tokens.identity_tag("a@x", None) == tokens.tag_for_key(
        subscription.identity_key("a@x", "")
    )


# -- Sessions on their own login (cswap run) ---------------------------------


def _owner(account, org="org-1"):
    """The ``session-owner`` record Claude Code writes (it has no timestamp)."""
    return {"type": "session-owner", "accountUuid": account, "organizationUuid": org,
            "via": "login", "sessionId": "x"}


LOGINS = {("acct-1", "org-1"): "1", ("acct-2", "org-1"): "2"}


def _with_logins(logins=LOGINS, active="1", slots=ROSTER.slots):
    """Today's roster with the stored logins, (account id, organization id) -> slot."""
    return tokens.Roster(slots, active, logins)


def test_a_cswap_run_session_is_credited_to_its_own_account(env):
    # `cswap run 2` while account 1 is the default login, nothing logged:
    # the run session's owner is account 2, so its requests are account 2's.
    backup, config, project = env
    now = time.time()
    _write(project / "default.jsonl", [_owner("acct-1"), _user(now - 20), _reply(now - 19, "m1")])
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m2", inp=7)])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    totals = ledger.totals(0, roster)
    assert set(totals) == {"1", "2"}
    assert totals["2"]["sent"] == 7
    assert [p.account for p in ledger.prompts(0, roster)] == ["1", "2"]


def test_a_cswap_run_session_ignores_switches_of_the_default_login(env):
    # The default login switches 1 -> 3 mid-session; the `cswap run 2`
    # session keeps paying with account 2, and nothing of it is uncertain.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 500, "1", "3"))
    _write(project / "run.jsonl", [
        _owner("acct-2"),
        _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 501), _reply(base + 502, "m2"),
    ])
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert set(totals) == {"2"}
    assert totals["2"]["calls"] == 2
    assert totals["2"]["uncertain_calls"] == 0


def test_a_default_login_session_still_follows_the_switch_log(env):
    # Started on account 1 (its owner stays 1), switched to 2 part-way:
    # requests after the switch are account 2's, as before.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 500, "1", "2"))
    _write(project / "s.jsonl", [
        _owner("acct-1"),
        _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 700), _reply(base + 701, "m2"),
    ])
    roster = _with_logins(active="2")
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"1", "2"}


def test_a_session_of_an_unknown_login_is_credited_by_time(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_owner("acct-9"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"1"}


def test_session_owners_survive_the_cache(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    _ledger(backup, config, roster)
    reloaded = tokens.Ledger(backup, config_dir=config)  # from the cache, no rescan
    assert set(reloaded.totals(0, roster)) == {"2"}
    # The ledger keeps hashes of the owner's ids, never the ids.
    cached = (backup / "history" / tokens.CACHE_FILENAME).read_text()
    assert "acct-2" not in cached and "org-1" not in cached


def test_a_refresh_while_a_reply_is_awaited_keeps_the_session_start(env):
    # Read once after the prompt, before its reply; a switch then lands. The
    # session started on account 1 (its owner), so it is a default-login
    # session and its later request follows the switch.
    backup, config, project = env
    base = time.time() - 1000
    roster = _with_logins(active="2")
    _write(project / "s.jsonl", [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m0")])
    ledger = _ledger(backup, config, roster)
    _write(project / "s.jsonl", [_user(base + 150)], mode="a")
    ledger.refresh(roster, force=True)
    _log_switches(backup, (base + 200, "1", "2"))
    _write(project / "s.jsonl", [
        _reply(base + 300, "m1"), _owner("acct-1"), _user(base + 400), _reply(base + 401, "m2"),
    ], mode="a")
    ledger.refresh(roster, force=True)
    totals = ledger.totals(0, roster)
    # m1 answers the prompt sent at +150, before the switch: account 1.
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 2, "2": 1}


def test_a_session_entry_outlives_its_aged_out_requests_while_its_file_is_tracked(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    started = ledger._session_starts()["s"]
    ledger._fold(now + tokens.RETENTION_S + 2 * 3600, roster)  # folds every request
    assert not ledger._requests
    assert ledger._session_starts()["s"] == started


def test_a_run_session_keeps_its_start_once_its_first_request_is_folded(env):
    # `cswap run 2` began nine days ago while 1 was the default login; the
    # log then switched 1 -> 2 and 2 -> 3. With its first request folded, it
    # still began on 1, so its later requests stay account 2's.
    backup, config, project = env
    now = time.time()
    _log_switches(backup, (now - 5 * DAY, "1", "2"), (now - 2 * DAY, "2", "3"))
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(now - 9 * DAY), _reply(now - 9 * DAY + 1, "m1"),
        _user(now - 4 * DAY), _reply(now - 4 * DAY + 1, "m2"),
        _user(now - 3600), _reply(now - 3599, "m3"),
    ])
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    ledger = _ledger(backup, config, roster, clock=_clock(now))
    assert {r.msg_id for r in ledger._requests} == {"m2", "m3"}
    totals = ledger.totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 2}


def test_a_resume_keeps_its_own_first_request_as_its_start_once_folded(env):
    # A default-login resume on account 2 of a session begun on 1 copies m1,
    # sends m2 while 2 is the default login, and m3 after a switch to 3.
    # With m1 and m2 folded, it still started at m2, on its owner's account,
    # so m3 follows the switch. The copy is kept under the resume.
    backup, config, project = env
    now = time.time()
    _log_switches(backup, (now - 11 * DAY, "1", "2"), (now - 5 * DAY, "2", "3"))
    copied = [_user(now - 12 * DAY), _reply(now - 12 * DAY + 1, "m1")]
    _write(project / "b-orig.jsonl", [_owner("acct-1"), *copied])
    _write(project / "a-resume.jsonl", [
        _owner("acct-2"), *copied, _user(now - 10 * DAY), _reply(now - 10 * DAY + 1, "m2"),
        _user(now - 3600), _reply(now - 3599, "m3"),
    ])
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    ledger = _ledger(backup, config, roster, clock=_clock(now))
    assert {r.msg_id for r in ledger._requests} == {"m3"}
    totals = ledger.totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"3": 1}


def test_the_fold_drops_the_copies_of_the_requests_it_folds(env):
    backup, config, project = env
    now = time.time()
    old = now - 9 * DAY
    copied = [_user(old), _reply(old + 1, "m1")]
    _write(project / "a.jsonl", copied)
    _write(project / "b.jsonl", [*copied, _user(now - 10), _reply(now - 9, "m2")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger._hours and {r.msg_id for r in ledger._requests} == {"m2"}
    assert ledger._copies == {}


def test_a_session_keeps_its_entry_while_its_requests_outlive_its_deleted_transcript(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    (project / "run.jsonl").unlink()
    ledger.refresh(roster, force=True)  # forgets the file, then folds and prunes
    assert set(ledger.totals(0, roster)) == {"2"}


def test_a_session_that_only_holds_copies_keeps_its_entry_after_its_transcript_is_deleted(env):
    # The `cswap run 2` session b-old was resumed on the default login by
    # a-new; the request they share is kept under a-new.
    backup, config, project = env
    base = time.time() - 5000
    copied = [_user(base + 100), _reply(base + 101, "m1")]
    _write(project / "b-old.jsonl", [_owner("acct-2"), *copied])
    _write(project / "a-new.jsonl", [_owner("acct-1"), *copied, _user(base + 2000), _reply(base + 2001, "m2")])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    (project / "b-old.jsonl").unlink()
    ledger.refresh(roster, force=True)
    totals = ledger.totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 1, "1": 1}


@pytest.mark.parametrize("sessions", [
    {"s": None}, {"s": ["a", "b", None, 1.0, 1.0]}, {"s": ["a", "b", None, "x", 1.0, None]},
    ["oops"], {"s": [1, 2, None, 3.0, 4.0, None]},
])
def test_a_damaged_sessions_cache_is_dropped_and_rebuilt(env, sessions):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    cache = backup / "history" / tokens.CACHE_FILENAME
    cache.parent.mkdir()
    cache.write_text(json.dumps({
        "version": tokens.CACHE_VERSION, "files": {"k": None}, "requests": [["x"] * 10],
        "prompts": {"p": None}, "sessions": sessions,
    }))
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    assert set(ledger.totals(0, roster)) == {"2"}
    assert ledger.prompts(0, roster)[0].account == "2"
    assert json.loads(cache.read_text())["sessions"]["run"][0] == tokens._login_hash("acct-2")


def test_a_damaged_session_entry_is_rebuilt_from_its_transcript(env):
    # The transcript was read past its owner's record, so it is read again.
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    _ledger(backup, config, roster)
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    raw["sessions"]["run"] = "damaged"
    cache.write_text(json.dumps(raw))
    ledger = _ledger(backup, config, roster)
    assert set(ledger.totals(0, roster)) == {"2"}
    assert ledger.totals(0, roster)["2"]["calls"] == 1


@pytest.mark.parametrize("damage", [
    lambda raw: raw["sessions"]["b-run"].__setitem__(3, "x"),
    lambda raw: raw["sessions"]["b-run"].__setitem__(1, ["x"]),
    lambda raw: raw["sessions"]["b-run"].__setitem__(5, "x"),
    lambda raw: raw["sessions"]["b-run"].__setitem__(6, [["x", "a", None]]),
    lambda raw: raw["sessions"]["b-run"][6][0].__setitem__(slice(1, 3), [5, None]),
    lambda raw: raw["sessions"]["b-run"][6][0].__setitem__(slice(1, 3), [["x"], None]),
    lambda raw: raw.update(sessions=["oops"]),
    lambda raw: raw.update(copies=["oops"]),
], ids=["begins", "login", "own", "owner-records", "owner-account-number", "owner-account-list",
        "sessions", "copies"])
def test_a_damaged_session_or_copy_of_a_saved_ledger_is_read_again(env, damage, caplog):
    # The `cswap run 2` session b-run, resumed on the default login by a-new,
    # with a switch logged, so that a damaged time or owner would reach the
    # crediting.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 500, "1", "3"))
    copied = [_user(base + 100), _reply(base + 101, "m1")]
    _write(project / "b-run.jsonl", [_owner("acct-2"), *copied])
    _write(project / "a-new.jsonl", [_owner("acct-1"), *copied, _user(base + 200), _reply(base + 201, "m2")])
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 1, "1": 1}
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    damage(raw)
    cache.write_text(json.dumps(raw))
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 1, "1": 1}
    assert "refresh failed" not in caplog.text


def test_a_session_entry_without_its_owner_records_is_read_again_from_its_transcript(env, caplog):
    # An entry of six fields lacks the owner records: it is dropped, and the
    # transcript, read again from its start, gives the session its records.
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    records = _ledger(backup, config, roster)._sessions["run"][tokens._OWNERS]
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    raw["sessions"]["run"] = raw["sessions"]["run"][:6]
    cache.write_text(json.dumps(raw))
    ledger = _ledger(backup, config, roster)
    assert ledger._sessions["run"][tokens._OWNERS] == records and len(records) == 1
    assert set(ledger.totals(0, roster)) == {"2"}
    assert "refresh failed" not in caplog.text


def test_a_file_entry_that_names_no_session_is_dropped_with_its_damaged_session(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    _ledger(backup, config, roster)
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    [info] = raw["files"].values()
    info["s"] = None
    raw["sessions"]["run"] = "damaged"
    cache.write_text(json.dumps(raw))
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}


@pytest.mark.parametrize("field, value", [("first", "x"), ("owner", ["x"]), ("owner", [1, None])],
                         ids=["first", "owner-short", "owner-type"])
def test_a_damaged_file_entry_of_a_session_awaiting_its_reply_is_read_again(env, field, value, caplog):
    # Read once before the reply: the session has no entry yet, and its
    # file entry holds what its first request takes, when the transcript
    # began and its owner.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 50, "3", "1"))
    _write(project / "run.jsonl", [_owner("acct-2"), _user(base + 100)])
    roster = _with_logins()
    _ledger(backup, config, roster)
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    [info] = raw["files"].values()
    info[field] = value
    cache.write_text(json.dumps(raw))
    _write(project / "run.jsonl", [_reply(base + 101, "m1")], mode="a")
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}
    assert "refresh failed" not in caplog.text


def test_an_emptied_copy_entry_is_dropped_and_every_transcript_read_again(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config)
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    raw["copies"] = {"m1": []}
    cache.write_text(json.dumps(raw))
    loaded = tokens.Ledger(backup, config_dir=config)
    assert loaded._copies == {} and loaded._files == {}


def test_a_reply_repeated_in_its_own_transcript_is_no_copy(env):
    # Claude Code writes one record per content block, each with the
    # response's message id; no other session holds it.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1"), _reply(now - 9, "m1")])
    saved = _ledger(backup, config)
    assert saved._copies == {}
    assert tokens.Ledger(backup, config_dir=config)._files == saved._files


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_resumed_session_starts_at_its_own_first_request(env, copy_read_first):
    # A resumed session copies the old session's records (same message ids)
    # under the login it resumed on. Its start is its own first request, so
    # a default-login resume on account 2 follows later switches, whichever
    # file is read first.
    backup, config, project = env
    base = time.time() - 5000
    _log_switches(backup, (base + 1000, "1", "2"), (base + 3000, "2", "3"))
    _write(project / "old.jsonl", [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m1")])
    _write(project / "new.jsonl", [
        _owner("acct-2"), _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 2000), _reply(base + 2001, "m2"),
        _user(base + 4000), _reply(base + 4001, "m3"),
    ])
    # The newest session is read first.
    older = project / ("old.jsonl" if copy_read_first else "new.jsonl")
    os.utime(older, (base + 4002, base + 4002))
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 1, "2": 1, "3": 1}


# (owner of the original, owner of the session that resumed it) -> the slot
# each of their requests is credited to, with slot 1 the default login.
_RESUMES = {
    "run-resumes-default": (("acct-1", "acct-2"), ["1", "2"]),
    "default-resumes-run": (("acct-2", "acct-1"), ["2", "1"]),
    "run-resumes-run": (("acct-2", "acct-2"), ["2", "2"]),
}


@pytest.mark.parametrize("resume", list(_RESUMES))
@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
@pytest.mark.parametrize("names", [("old", "new"), ("a-old", "b-new")], ids=["copy-sorts-first", "copy-sorts-last"])
def test_copied_requests_stay_with_the_session_they_were_sent_in(env, resume, copy_read_first, names):
    # A copy in a resumed session carries the original's message id and send
    # time; the account that paid is the original session's.
    backup, config, project = env
    (original_owner, resumed_owner), paid = _RESUMES[resume]
    original, resumed = (project / f"{name}.jsonl" for name in names)
    base = time.time() - 5000
    _write(original, [_owner(original_owner), _user(base + 100), _reply(base + 101, "m1")])
    _write(resumed, [_owner(resumed_owner), _user(base + 100), _reply(base + 101, "m1"),
                     _user(base + 2000), _reply(base + 2001, "m2")])
    os.utime(original if copy_read_first else resumed, (base + 2002, base + 2002))
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    every = {slot: row["calls"] for slot, row in ledger.totals(0, roster).items()}
    assert every == {slot: paid.count(slot) for slot in paid}
    assert set(ledger.totals(base + 1000, roster)) == {paid[1]}


@pytest.mark.parametrize("fork_read_first", [True, False], ids=["fork-read-first", "original-read-first"])
def test_copies_that_only_sessions_of_one_account_hold_go_to_it(env, fork_read_first):
    # A fork of a `cswap run 2` session, on account 2 too, copies r1 and r2
    # and sends r3; the original then sends r4. Neither had started by r1,
    # as each starts at a request of its own, and both run as account 2.
    backup, config, project = env
    base = time.time() - 5000
    sent = [_user(base + 100), _reply(base + 101, "r1"), _user(base + 200), _reply(base + 201, "r2")]
    _write(project / "a.jsonl", [_owner("acct-2"), *sent, _user(base + 400), _reply(base + 401, "r4")])
    _write(project / "b.jsonl", [_owner("acct-2"), *sent, _user(base + 300), _reply(base + 301, "r3")])
    os.utime(project / ("a.jsonl" if fork_read_first else "b.jsonl"), (base + 500, base + 500))
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 4}


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_copy_that_a_default_login_session_also_holds_goes_by_time(env, copy_read_first):
    # A `cswap run 2` session resumed a default-login one and sent nothing.
    # Both hold the copy from their first request on, and only one of them
    # runs as account 2.
    backup, config, project = env
    base = time.time() - 5000
    _write(project / "a-old.jsonl", [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m1")])
    _write(project / "b-new.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "m1")])
    os.utime(project / ("a-old.jsonl" if copy_read_first else "b-new.jsonl"), (base + 200, base + 200))
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 1}


def test_a_session_that_holds_only_copies_starts_at_its_first_request(env):
    backup, config, project = env
    base = time.time() - 5000
    for name in ("a", "b"):
        _write(project / f"{name}.jsonl", [_user(base + 100), _reply(base + 101, "m1"),
                                           _user(base + 200), _reply(base + 201, "m2")])
    starts = _ledger(backup, config)._session_starts()
    assert starts == {"a": pytest.approx(base + 100, abs=0.01), "b": pytest.approx(base + 100, abs=0.01)}


@pytest.mark.parametrize("fork_read_first", [True, False], ids=["fork-read-first", "original-read-first"])
def test_a_fork_that_sent_nothing_decides_the_copies_of_an_original_that_went_on(env, fork_read_first):
    # The default-login a-old sends m1 and m2, and later m3; the `cswap run 2`
    # b-new holds copies of m1 and m2 and has sent nothing. Its start is its
    # first copy, and a-old's is m3, so b-new alone had started by then: the
    # transcripts read the same as when a-old resumed b-new and went on.
    backup, config, project = env
    base = time.time() - 5000
    copied = [_user(base + 100), _reply(base + 101, "m1"), _user(base + 200), _reply(base + 201, "m2")]
    _write(project / "a-old.jsonl", [_owner("acct-1"), *copied, _user(base + 400), _reply(base + 401, "m3")])
    _write(project / "b-new.jsonl", [_owner("acct-2"), *copied])
    os.utime(project / ("a-old.jsonl" if fork_read_first else "b-new.jsonl"), (base + 500, base + 500))
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 2, "1": 1}


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_zero_usage_copy_leaves_the_reply_with_the_run_session_that_sent_it(env, copy_read_first):
    # A `cswap run 2` session is compacted and goes on in a transcript of the
    # default login's, under that transcript's own owner record. The copied
    # reply stays account 2's; what the new transcript sends goes by time.
    backup, config, project = env
    base = time.time() - 5000
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(base + 100),
        _reply(base + 101, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    _write(project / "resumed.jsonl", [
        _owner("acct-1"), *_carried_over(base + 300, base + 101, "m1"),
        _user(base + 400), _reply(base + 401, "m2", inp=7, out=2),
    ])
    os.utime(project / ("run.jsonl" if copy_read_first else "resumed.jsonl"), (base + 402, base + 402))
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    every = {slot: (row["calls"], row["sent"], row["received"]) for slot, row in totals.items()}
    assert every == {"2": (1, 952, 30), "1": (1, 7, 2)}


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_session_that_holds_only_a_zero_usage_copy_does_not_share_the_reply(env, copy_read_first):
    # The `cswap run 2` reply had no trigger within 15 minutes, so it was
    # sent when it was written; the default login's session that holds its
    # zero-usage copy has sent nothing. The reply stays account 2's.
    backup, config, project = env
    base = time.time() - 5000
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(base), _reply(base + 1000, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    _write(project / "resumed.jsonl", [_owner("acct-1"), *_carried_over(base + 3000, base + 1000, "m1")])
    os.utime(project / ("run.jsonl" if copy_read_first else "resumed.jsonl"), (base + 3001, base + 3001))
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: (row["calls"], row["sent"]) for slot, row in totals.items()} == {"2": (1, 952)}


def test_a_zero_usage_copy_of_a_reply_no_longer_kept_leaves_its_run_session_pinned(env):
    # `cswap run 2` goes on after a compaction. Its last reply was sent before
    # the eight days kept and written after their start, when account 2 was
    # the default login. Its zero-usage copy, with the reply's time, must not
    # move the session's start back to then.
    backup, config, project = env
    now = time.time() // 3600 * 3600 + 1800
    line = now - 8 * DAY - 1800  # the hour the eight days kept begin in
    _log_switches(backup, (now - 10 * DAY, "1", "2"), (now - 5 * DAY, "2", "1"))
    roster = _with_logins()
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(line - 60), _reply(line + 60, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    os.utime(project / "run.jsonl", (now - 600, now - 600))
    _ledger(backup, config, roster, clock=_clock(now))
    _write(project / "resumed.jsonl", [
        _owner("acct-2"), *_carried_over(now - 300, line + 60, "m1"),
        _user(now - 200), _reply(now - 199, "m2", inp=7, out=4),
    ])
    os.utime(project / "resumed.jsonl", (now - 100, now - 100))
    totals = _ledger(backup, config, roster, clock=_clock(now)).totals(0, roster)
    assert {slot: (row["calls"], row["sent"], row["received"]) for slot, row in totals.items()} == {"2": (1, 7, 4)}


@pytest.mark.parametrize("layout", ["main", "subagent"])
def test_a_zero_usage_copy_that_opens_a_transcript_does_not_begin_its_session(env, layout):
    # `cswap run 2` goes on after a compaction in a transcript, or a subagent
    # transcript, whose first record with a time is the zero-usage copy,
    # timed when account 2 was the default login. The session begins after
    # the switch back to account 1, so its requests stay account 2's.
    backup, config, project = env
    now = time.time()
    copied = now - 2 * DAY
    _log_switches(backup, (now - 3 * DAY, "1", "2"), (now - DAY, "2", "1"))
    roster = _with_logins()
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(copied - 60), _reply(copied, "m1", inp=2, cache_read=900, cache_write=50, out=30),
    ])
    if layout == "main":
        _write(project / "resumed.jsonl", [
            _owner("acct-2"), _reply(copied, "m1", inp=0, out=0),
            _user(now - 300), _reply(now - 299, "m2", inp=5, out=1),
            _user(now - 200), _reply(now - 199, "m3", inp=7, out=4),
        ])
    else:
        _write(project / "resumed.jsonl", [
            _owner("acct-2"), _user(now - 300), _reply(now - 299, "m2", inp=5, out=1),
        ])
        sub = project / "resumed" / "subagents"
        sub.mkdir(parents=True)
        _write(sub / "agent-a.jsonl", [
            _reply(copied, "m1", inp=0, out=0), _user(now - 200, "task"), _reply(now - 199, "m3", inp=7, out=4),
        ])
    totals = _ledger(backup, config, roster).totals(0, roster)
    every = {slot: (row["calls"], row["sent"], row["received"]) for slot, row in totals.items()}
    assert every == {"2": (3, 964, 35)}


def test_a_session_older_than_a_renumbering_is_credited_by_time(env):
    # Started on account 1, switched to 2, then slots 1 and 2 were swapped.
    # The session began on its owner's account, so it is not pinned, and its
    # requests follow the accounts through the swap.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 500, "Switched from account 1 to 2"),
               (base + 800, "Swapped slots: 1 (a@example.com) <-> 2 (b@example.com)"))
    _write(project / "s.jsonl", [
        _owner("acct-1"), _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 700), _reply(base + 701, "m2"),
    ])
    swapped = {("acct-1", "org-1"): "2", ("acct-2", "org-1"): "1"}
    roster = tokens.Roster({"1": "b@example.com\norg-1", "2": "a@example.com\norg-1"}, "1", swapped)
    ledger = _ledger(backup, config, roster)
    totals = ledger.totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 1, "2": 1}
    assert [p.account for p in ledger.prompts(0, roster)] == ["2", "1"]


def test_a_session_started_after_a_renumbering_can_still_be_pinned(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 50, "Removed account 3: c@example.com"))
    _write(project / "run.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "m1")])
    roster = _with_logins(slots={"1": "one@x\n", "2": "two@x\n"})
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}


def test_with_no_switch_logged_an_owner_other_than_current_is_pinned(env):
    # The maintainer's case: `cswap run 2` while 1 is active and nothing was
    # ever switched. The default-login session stays on 1.
    backup, config, project = env
    now = time.time()
    _write(project / "a.jsonl", [_owner("acct-1"), _user(now - 30), _reply(now - 29, "m1")])
    _write(project / "b.jsonl", [_owner("acct-2"), _user(now - 20), _reply(now - 19, "m2")])
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 1, "2": 1}


@pytest.mark.parametrize("owner_org, logins, expected", [
    ("", {("acct-2", "org-1"): "2"}, {"2"}),                  # no org on the owner: by account
    ("org-9", {("acct-2", "org-1"): "2"}, {"1"}),             # another org: not this slot
    ("org-9", {("acct-2", ""): "2"}, {"2"}),                  # stored without an org: matches
    ("org-b", {("acct-2", "org-a"): "2", ("acct-2", "org-b"): "3"}, {"3"}),  # exact pair
    ("", {("acct-2", "org-a"): "2", ("acct-2", "org-b"): "3"}, {"1"}),       # ambiguous
])
def test_owner_organisation_matching(env, owner_org, logins, expected):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [
        _owner("acct-2", owner_org), _user(now - 10), _reply(now - 9, "m1"),
    ])
    roster = _with_logins(logins)
    assert set(_ledger(backup, config, roster).totals(0, roster)) == expected


def test_an_owner_record_after_the_first_request_still_counts(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_user(now - 10), _reply(now - 9, "m1"), _owner("acct-2")])
    roster = _with_logins()
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}


@pytest.mark.parametrize("copy_read_first", [True, False], ids=["copy-read-first", "original-read-first"])
def test_a_session_runs_under_the_owner_record_in_effect_at_its_start(env, copy_read_first):
    # A default-login resume of a `cswap run 2` session whose transcript
    # carries the original's owner record ahead of its own: the resume starts
    # at r2, under its own record, account 1, and the copy stays with account 2.
    backup, config, project = env
    base = time.time() - 5000
    _write(project / "a-run.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "r1")])
    _write(project / "b-resume.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "r1"),
                                        _owner("acct-1"), _user(base + 2000), _reply(base + 2001, "r2")])
    os.utime(project / ("a-run.jsonl" if copy_read_first else "b-resume.jsonl"), (base + 2002, base + 2002))
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 1, "1": 1}


@pytest.mark.parametrize("reads", [1, 2], ids=["one-read", "a-read-before-the-switch"])
def test_a_later_owner_record_moves_no_request_of_the_session(env, reads):
    # A default-login session on account 1 sends m1 and m2. After a switch to
    # 2 its transcript holds a record naming account 2, and it sends m3. The
    # record in effect at its start names account 1, active then, so the
    # session goes by time.
    backup, config, project = env
    base = time.time() - 1000
    head = [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m1"),
            _user(base + 200), _reply(base + 201, "m2")]
    tail = [_owner("acct-2"), _user(base + 400), _reply(base + 401, "m3")]
    roster = _with_logins(active="2")
    if reads == 2:
        _write(project / "s.jsonl", head)
        ledger = _ledger(backup, config, _with_logins())
        assert {slot: row["calls"] for slot, row in ledger.totals(0).items()} == {"1": 2}
        _write(project / "s.jsonl", tail, mode="a")
    else:
        _write(project / "s.jsonl", head + tail)
        ledger = tokens.Ledger(backup, config_dir=config)
    _log_switches(backup, (base + 300, "1", "2"))
    ledger.refresh(roster, force=True)
    assert {slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} == {"1": 2, "2": 1}


def test_of_owner_records_placed_at_one_request_the_last_read_is_in_effect(env):
    # b-new, a default-login resume of a-old, holds the copy r1, then three
    # records before its own first request r2, the last naming account 1
    # again. That one is in effect at its start, so b-new goes by time.
    backup, config, project = env
    base = time.time() - 5000
    copied = [_user(base + 100), _reply(base + 101, "r1")]
    _write(project / "a-old.jsonl", [_owner("acct-1"), *copied])
    _write(project / "b-new.jsonl", [_owner("acct-1"), *copied, _owner("acct-2"), _owner("acct-1"),
                                     _user(base + 2000), _reply(base + 2001, "r2")])
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 2}


def test_a_session_with_no_owner_record_before_its_start_runs_under_the_first_one_after_it(env):
    # Both records follow m1, so none is in effect at the session's start,
    # and the first one read after it counts, as releases 1.6.0 and 1.7.0
    # take the first record read once a session has an entry: account 2, for
    # all three requests.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 30), _reply(now - 29, "m1"), _owner("acct-2"),
                                 _user(now - 20), _reply(now - 19, "m2"), _owner("acct-1"),
                                 _user(now - 10), _reply(now - 9, "m3")])
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 3}


def test_an_owner_record_of_a_login_no_slot_stores_reads_the_same_in_one_refresh_or_two(env):
    # A `cswap run 2` session sends m1; its transcript then names a login no
    # slot stores and sends m2. The record in effect at its start names
    # account 2, so both requests are account 2's however the reads fall.
    backup, config, project = env
    base = time.time() - 1000
    head = [_owner("acct-2"), _user(base + 100), _reply(base + 101, "m1")]
    tail = [_owner("acct-9"), _user(base + 200), _reply(base + 201, "m2")]
    roster = _with_logins()
    whole, stepwise = backup / "whole", backup / "stepwise"
    whole.mkdir()
    stepwise.mkdir()
    _write(project / "s.jsonl", head)
    two = _ledger(stepwise, config, roster)
    _write(project / "s.jsonl", tail, mode="a")
    two.refresh(roster, force=True)
    one = _ledger(whole, config, roster)
    calls = [{slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} for ledger in (one, two)]
    assert calls == [{"2": 2}, {"2": 2}]


def test_a_session_whose_owner_changes_is_decided_again(env):
    # Read before the original's transcript is listed, the resume b-new
    # starts at r1, under the copied record of account 2, and is credited to
    # it. Once a-run is read, r1 is a copy and b-new starts at r2, under its
    # own record, a login no slot stores: the decision made for account 2 is
    # dropped and r2 goes by time, as a single read gives.
    backup, config, project = env
    base = time.time() - 5000
    copied = [_user(base + 100), _reply(base + 101, "r1")]
    roster = _with_logins()
    whole, stepwise = backup / "whole", backup / "stepwise"
    whole.mkdir()
    stepwise.mkdir()
    _write(project / "b-new.jsonl", [_owner("acct-2"), *copied, _owner("acct-9"),
                                     _user(base + 2000), _reply(base + 2001, "r2")])
    two = _ledger(stepwise, config, roster)
    assert {slot: row["calls"] for slot, row in two.totals(0, roster).items()} == {"2": 2}
    _write(project / "a-run.jsonl", [_owner("acct-2"), *copied])
    two.refresh(roster, force=True)
    one = _ledger(whole, config, roster)
    calls = [{slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} for ledger in (one, two)]
    assert calls == [{"2": 1, "1": 1}, {"2": 1, "1": 1}]


def test_a_session_decided_again_for_a_stored_login_keeps_that_decision_where_no_login_is_named(env):
    # As above, with b-new's own record naming account 3, the stored login of
    # slot 3, which is not active: once a-run is read, b-new is decided for
    # account 3, and its entry names that owner. A roster that names no
    # login, or holds the live slot alone as cswap status sums with, keeps
    # that decision, in this command and the next.
    backup, config, project = env
    base = time.time() - 5000
    copied = [_user(base + 100), _reply(base + 101, "r1")]
    logins = {**LOGINS, ("acct-3", "org-1"): "3"}
    roster = _with_logins(logins)
    _write(project / "b-new.jsonl", [_owner("acct-2"), *copied, _owner("acct-3"),
                                     _user(base + 2000), _reply(base + 2001, "r2", inp=7)])
    ledger = _ledger(backup, config, roster)
    assert {slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} == {"2": 2}
    _write(project / "a-run.jsonl", [_owner("acct-2"), *copied])
    ledger.refresh(roster, force=True)
    assert {slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} == {"2": 1, "3": 1}
    saved = json.loads((backup / "history" / tokens.CACHE_FILENAME).read_text())
    assert saved["sessions"]["b-new"][:2] == [tokens._login_hash("acct-3"), tokens._login_hash("acct-3", "org-1")]
    unnamed = tokens.Roster(ROSTER.slots, "1")
    live_alone = tokens.Roster({"1": ROSTER.slots["1"]}, "1", logins)
    for reader in (ledger, tokens.Ledger(backup, config_dir=config)):
        assert {slot: row["calls"] for slot, row in reader.totals(0, unnamed).items()} == {"2": 1, "3": 1}
        assert reader.span_totals([tokens.Span(ROSTER.tags()["1"], 0.0)], live_alone)[0].sent == 0


def test_an_owner_change_read_by_a_cancelled_refresh_drops_the_decision_made_for_the_old_owner(env):
    # The refresh that reads a-run is cancelled once it has read it, so it
    # records no decision. b-new's owner has changed all the same, to a
    # login no slot stores: a query does not take the decision recorded for
    # account 2, and r2 goes by time.
    backup, config, project = env
    base = time.time() - 5000
    copied = [_user(base + 100), _reply(base + 101, "r1")]
    roster = _with_logins()
    _write(project / "b-new.jsonl", [_owner("acct-2"), *copied, _owner("acct-9"),
                                     _user(base + 2000), _reply(base + 2001, "r2")])
    ledger = _ledger(backup, config, roster)
    _write(project / "a-run.jsonl", [_owner("acct-2"), *copied])
    cancel = threading.Event()
    scan_file = tokens.Ledger._scan_file

    def read_then_cancel(self, *args, **kwargs):
        finished = scan_file(self, *args, **kwargs)
        cancel.set()
        return finished

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(tokens.Ledger, "_scan_file", read_then_cancel)
        ledger.refresh(roster, cancel=cancel, force=True)
    assert ledger._sessions["b-new"][tokens._PIN] == ROSTER.tags()["2"]
    assert {slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} == {"2": 1, "1": 1}


def test_a_transcript_read_again_from_its_start_places_each_owner_record_where_it_was(env):
    # A record that repeats the one before it adds nothing, and the last one
    # waits for a request to follow it. Read again from the start, as after
    # a lost file entry, the records are placed as the first read placed
    # them, each once.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_owner("acct-1"), _user(now - 30), _reply(now - 29, "m1"),
                                 _owner("acct-1"), _user(now - 20), _reply(now - 19, "m2"), _owner("acct-2")])
    roster = _with_logins()
    records = _ledger(backup, config, roster)._sessions["s"][tokens._OWNERS]
    assert [record[0] for record in records] == [pytest.approx(now - 30, abs=0.01), None]
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    raw["files"] = {}
    cache.write_text(json.dumps(raw))
    again = _ledger(backup, config, roster)
    assert again._sessions["s"][tokens._OWNERS] == records
    assert set(again.totals(0, roster)) == {"1"}


def test_a_resume_read_again_once_its_copy_is_folded_stays_under_its_own_record(env):
    # The `cswap run 2` session a-old sent r1 nine days ago. Its default-login
    # resume b-new holds the copy under the copied record, then its own
    # record, account 1, and r2. Read again from the start once r1 is folded,
    # each record of b-new is placed where it was, and r2 goes by time.
    backup, config, project = env
    now = time.time()
    copied = [_user(now - 9 * DAY), _reply(now - 9 * DAY + 1, "r1")]
    _write(project / "a-old.jsonl", [_owner("acct-2"), *copied])
    _write(project / "b-new.jsonl", [_owner("acct-2"), *copied, _owner("acct-1"),
                                     _user(now - 10), _reply(now - 9, "r2")])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster, clock=_clock(now))
    assert [r.msg_id for r in ledger._requests] == ["r2"]
    assert {slot: row["calls"] for slot, row in ledger.totals(0, roster).items()} == {"1": 1}
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text())
    raw["files"] = {}
    cache.write_text(json.dumps(raw))
    again = _ledger(backup, config, roster, clock=_clock(now))
    assert again._sessions["b-new"][tokens._OWNERS] == ledger._sessions["b-new"][tokens._OWNERS]
    assert {slot: row["calls"] for slot, row in again.totals(0, roster).items()} == {"1": 1}


def test_an_owner_record_in_a_subagent_transcript_does_not_override_the_session_s(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 20), _reply(now - 19, "m1")])
    sub = project / "run" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-1.jsonl", [_owner("acct-1"), _user(now - 15, "do x"), _reply(now - 14, "m2")])
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 2}


def test_a_subagent_of_a_run_session_is_credited_with_it(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 20), _reply(now - 19, "m1")])
    sub = project / "run" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-1.jsonl", [_user(now - 15, "do x"), _reply(now - 14, "m2")])
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert set(totals) == {"2"} and totals["2"]["calls"] == 2


def test_a_subagent_transcript_read_with_its_session_keeps_the_owner_record_the_main_one_ends_with(env):
    # The main transcript names its owner only after its first request, and
    # the subagent's transcript is new in the same refresh.
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_user(now - 20), _reply(now - 19, "m1"), _owner("acct-2")])
    sub = project / "run" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-1.jsonl", [_user(now - 15, "do x"), _reply(now - 14, "m2")])
    roster = _with_logins()
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 2}


def test_a_session_with_an_owner_but_no_request_pins_nothing(env):
    backup, config, project = env
    now = time.time()
    _write(project / "idle.jsonl", [_owner("acct-2"), _user(now - 10)])
    _write(project / "s.jsonl", [_user(now - 5), _reply(now - 4, "m1")])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster)
    assert "idle" not in ledger._sessions
    assert set(ledger.totals(0, roster)) == {"1"}


def test_a_pinned_prompt_is_not_split_by_a_default_login_switch(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 500, "1", "3"))
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(base + 100), _reply(base + 101, "m1"),
        _tool_result(base + 501), _reply(base + 502, "m2"),
    ])
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    [prompt] = _ledger(backup, config, roster).prompts(0, roster)
    assert prompt.accounts.keys() == {"2"} and not prompt.split


def test_only_default_login_requests_near_a_switch_are_uncertain(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 500, "1", "3"))
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 510), _reply(base + 511, "m2"),
    ])
    _write(project / "s.jsonl", [
        _owner("acct-1"), _user(base + 90), _reply(base + 91, "m3"),
        _user(base + 512), _reply(base + 513, "m4"),
    ])
    roster = _with_logins({**LOGINS, ("acct-3", "org-1"): "3"}, active="3")
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert totals["2"]["uncertain_calls"] == 0
    assert totals["3"]["uncertain_calls"] == 1


def test_an_older_ledger_version_is_rescanned_so_owners_are_read(env):
    # A ledger file of an older layout is set aside, and the transcripts are
    # read again, owner records included.
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    roster = _with_logins()
    own = backup / "history" / tokens.CACHE_FILENAME
    own.parent.mkdir()
    own.write_text(json.dumps({"version": tokens.CACHE_VERSION - 1, "files": {}, "requests": [], "prompts": {}}))
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}
    assert list(own.parent.glob(tokens.CACHE_FILENAME + ".unusable-*"))


def test_tokens_command_json_credits_run_sessions(temp_home, mock_claude_config, monkeypatch, capsys):
    from claude_swap import cli
    from claude_swap.switcher import ClaudeAccountSwitcher
    now = time.time()
    project = temp_home / ".claude" / "projects" / "-home-x-myproject"
    project.mkdir(parents=True)
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    stored = ClaudeAccountSwitcher()
    stored._setup_directories()
    stored._write_json(stored.sequence_file, {
        "activeAccountNumber": 1, "sequence": [1, 2],
        "accounts": {
            "1": {"email": "test@example.com", "uuid": "acct-1", "organizationUuid": ""},
            "2": {"email": "two@example.com", "uuid": "acct-2", "organizationUuid": "org-1"},
        },
    })
    monkeypatch.setattr(tokens, "_LEDGERS", {})
    cli._tokens_command(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["accountsEstimated"] is True
    assert set(out["totals"]) == {"2"}
    assert out["prompts"][0]["account"] == "2"


@pytest.mark.parametrize("subagent", [False, True], ids=["alone", "with-a-subagent"])
def test_a_default_login_session_opened_just_before_a_switch_is_not_pinned(env, subagent):
    # Opened while account 1 was active (owner 1), switched to 2 before the
    # first request: still a default-login session, credited by time. A
    # subagent transcript, read after it and begun later, does not move
    # when the session began.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 200, "1", "2"))
    _write(project / "s.jsonl", [
        _owner("acct-1"), {**_user(base + 100, "hi"), "type": "system"},
        _user(base + 300), _reply(base + 301, "m1"),
    ])
    if subagent:
        sub = project / "s" / "subagents"
        sub.mkdir(parents=True)
        _write(sub / "agent-1.jsonl", [_user(base + 350, "do x"), _reply(base + 351, "m2")])
    roster = _with_logins(active="2")
    totals = _ledger(backup, config, roster).totals(0, roster)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 2 if subagent else 1}


def test_a_default_login_session_opened_after_the_active_slot_moved_is_not_pinned(env):
    # By the log account 1 is active. It then moves to slot 4, which logs no
    # switch. A default-login session opened after that is owned by today's
    # slot 4, the account that was active: it is not a `cswap run` session,
    # and the next switch takes it to account 2.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 100, "Switched from account 2 to 1"),
               (base + 200, "Moved slot: 1 (a@example.com) -> 4"),
               (base + 500, "Switched from account 4 to 2"))
    _write(project / "s.jsonl", [
        _owner("acct-1"), _user(base + 300), _reply(base + 301, "m1"),
        _user(base + 600), _reply(base + 601, "m2"),
    ])
    roster = tokens.Roster({"4": "a@example.com\norg-1", "2": "b@example.com\norg-1"}, "2",
                           {("acct-1", "org-1"): "4", ("acct-2", "org-1"): "2"})
    ledger = _ledger(backup, config, roster)
    assert ledger.totals(0, roster)["2"]["calls"] == 1
    assert [p.account for p in ledger.prompts(0, roster)] == ["4", "2"]


def test_with_no_switch_logged_a_renumbering_does_not_stop_pinning(env):
    # With no switch in the log the active account is the current one,
    # whatever was moved since. A `cswap run 2` session that began before the
    # move is still account 2's.
    backup, config, project = env
    base = time.time() - 1000
    _log_lines(backup, (base + 500, "Moved slot: 1 (a@example.com) -> 4"))
    _write(project / "run.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "m1")])
    roster = tokens.Roster({"4": "a@example.com\norg-1", "2": "b@example.com\norg-1"}, "4",
                           {("acct-1", "org-1"): "4", ("acct-2", "org-1"): "2"})
    assert set(_ledger(backup, config, roster).totals(0, roster)) == {"2"}


def test_a_run_session_counts_in_its_owner_s_figures_and_folds_into_its_hours(env):
    backup, config, project = env
    now = time.time()
    old = now - 9 * DAY
    _write(project / "run.jsonl", [_owner("acct-2"), _user(old), _reply(old + 1, "m1", inp=100),
                                   _user(now - 10), _reply(now - 9, "m2", inp=7)])
    roster = _with_logins()
    ledger = _ledger(backup, config, roster, clock=_clock(now))
    assert ledger._hours and all(r.sent_ts >= ledger.coverage().ingest_from for r in ledger._requests)
    one, two = (roster.tags()[slot] for slot in ("1", "2"))
    assert set(ledger._hours) == set(ledger._windows) == {two}
    counts = ledger.span_totals([tokens.Span(one, now - 10 * DAY), tokens.Span(two, now - 10 * DAY)], roster)
    assert [c.sent for c in counts] == [0, 107]


def test_a_default_login_session_keeps_its_split_when_its_account_is_removed(env):
    # Owned by account 1, the default login when it began: credited by time
    # around the switch to 2, and still so once account 1 is removed, in
    # the totals and in the hours the fold then writes.
    backup, config, project = env
    now = time.time()
    base = now - 9 * DAY
    switch = (base + 500, "Switched from account 1 to 2")
    _log_lines(backup, switch)
    _write(project / "s.jsonl", [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m1", inp=100),
                                 _user(base + 700), _reply(base + 701, "m2", inp=7)])
    ledger = _ledger(backup, config, _with_logins(active="2"), clock=_clock(base + 1000))
    assert {slot: row["calls"] for slot, row in ledger.totals(0).items()} == {"1": 1, "2": 1}
    _log_lines(backup, switch, (base + 800, "Removed account 1: one@x"))
    removed = _with_logins({("acct-2", "org-1"): "2"}, active="2", slots={"2": "two@x\n"})
    ledger.refresh(removed, force=True)
    assert {slot: row["calls"] for slot, row in ledger.totals(0).items()} == {"?": 1, "2": 1}
    ledger.clock = _clock(now)
    ledger.refresh(removed, force=True)  # folds both requests
    assert not ledger._requests
    two = removed.tags()["2"]
    [count] = ledger.span_totals([tokens.Span(two, now - 10 * DAY)], removed)
    assert count.sent == 7


def test_a_run_session_of_an_account_removed_since_shows_as_unknown(env):
    # Its requests stay with the account's identity, like the hours folded
    # before the removal, rather than going to the default login.
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, _with_logins())
    _log_lines(backup, (now - 5, "Removed account 2: two@x"))
    removed = _with_logins({("acct-1", "org-1"): "1"}, slots={"1": "one@x\n"})
    ledger = _ledger(backup, config, removed)
    assert [p.account for p in ledger.prompts(0, removed)] == ["?"]
    assert set(ledger.totals(0, removed)) == {"?"}


# -- Reading within a time budget --------------------------------------------


def _ticking_monotonic(monkeypatch, step=1.0):
    """``time.monotonic`` that advances ``step`` on every call."""
    counter = itertools.count()
    monkeypatch.setattr(tokens.time, "monotonic", lambda: next(counter) * step)


def test_a_deadline_stops_the_read_and_the_next_refresh_resumes_it(env, monkeypatch):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 100 + i, f"p{i}") if i % 2 == 0 else _reply(now - 100 + i, f"m{i}")
                                 for i in range(40)])
    monkeypatch.setattr(tokens, "READ_CHUNK", 400)
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    ledger = tokens.Ledger(backup, config_dir=config)
    ledger.refresh(ROSTER, deadline=tokens.time.monotonic() + 5, force=True)
    cut = ledger.coverage()
    assert not cut.complete and cut.pending_bytes > 0
    read_so_far = sum(p.calls for p in ledger.prompts())
    assert 0 < read_so_far < 20
    assert not cut.covers(now - 100)
    [info] = ledger._files.values()
    assert info["off"] > 0
    ledger.refresh(ROSTER, force=True)
    assert ledger.coverage().complete
    assert sum(p.calls for p in ledger.prompts()) == 20
    one_shot = tokens.Ledger(backup / "other", config_dir=config)
    one_shot.refresh(ROSTER, force=True)
    assert ledger.totals(0) == one_shot.totals(0)


def test_a_line_longer_than_a_piece_is_read_whole(env, monkeypatch):
    backup, config, project = env
    now = time.time()
    monkeypatch.setattr(tokens, "READ_CHUNK", 64)
    _write(project / "s.jsonl", [_user(now - 10, "x" * 500), _reply(now - 9, "m1", inp=42)])
    assert _ledger(backup, config).prompts()[0].sent == 42


def test_a_cancelled_refresh_saves_nothing(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    cancel = threading.Event()
    cancel.set()
    ledger = tokens.Ledger(backup, config_dir=config)
    ledger.refresh(ROSTER, cancel=cancel, force=True)
    assert not (backup / "history" / tokens.CACHE_FILENAME).exists()


def test_the_refresh_thread_finishes_and_can_be_waited_for(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    ledger = tokens.Ledger(backup, config_dir=config)
    refresh = tokens.start_refresh(ledger, ROSTER, None, force=True)
    assert refresh.wait(10.0)
    assert ledger.prompts()[0].calls == 1


def test_a_refresh_that_stops_on_an_error_says_so_and_names_only_its_type(env, monkeypatch, caplog):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])

    def broken(*_args, **_kwargs):
        raise RuntimeError("/home/someone/.claude/projects/x.jsonl")

    monkeypatch.setattr(tokens.Ledger, "_scan_file", broken)
    ledger = tokens.Ledger(backup, config_dir=config)
    assert ledger.refresh(ROSTER, force=True) is False
    assert "token ledger refresh failed: RuntimeError" in caplog.text and "/home/" not in caplog.text
    # Nothing it read counts as complete, and the next refresh is not throttled.
    assert not ledger.coverage().complete
    assert ledger.refresh(ROSTER) is False
    refresh = tokens.start_refresh(ledger, ROSTER, None, force=True)
    assert refresh.wait(10.0) and refresh.failed
    monkeypatch.undo()
    refresh = tokens.start_refresh(ledger, ROSTER, None, force=True)
    assert refresh.wait(10.0) and not refresh.failed


def _held_load(monkeypatch) -> tuple[threading.Event, list[float]]:
    """Hold ``tokens.ledger_for`` until the returned event is set. The list
    gets the ``time.monotonic`` each load returned at."""
    release = threading.Event()
    loads: list[float] = []
    load = tokens.ledger_for

    def held(*args, **kwargs):
        assert release.wait(10.0)
        ledger = load(*args, **kwargs)
        loads.append(time.monotonic())
        return ledger

    monkeypatch.setattr(tokens, "ledger_for", held)
    return release, loads


def test_a_scan_loads_the_ledger_on_a_thread_of_its_own_then_refreshes_it(env, monkeypatch):
    # start_scan returns while the load is held, so the caller fetches usage
    # meanwhile; the refresh started on the loaded ledger reads the transcript.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=7)])
    release, loads = _held_load(monkeypatch)
    before = time.monotonic()
    # The command began two seconds before the scan.
    scan = tokens.start_scan(backup, ROSTER, before - 2.0)
    returned = time.monotonic()
    assert loads == [] and scan.load_s is None
    release.set()
    refresh = scan.loaded()
    # How long the load took, held until the release, from the scan's start.
    [loaded_at] = loads
    assert loaded_at - returned <= scan.load_s <= time.monotonic() - before
    assert refresh.wait(10.0) and not refresh.failed
    assert refresh.ledger is tokens.ledger_for(backup, config)
    assert refresh.ledger.totals(0)["1"]["sent"] == 7


@pytest.mark.parametrize("spent", [False, True], ids=["budget-left", "budget-spent"])
def test_a_scan_takes_its_deadline_once_the_ledger_is_loaded(env, monkeypatch, spent):
    # The load counts against the command's budget, and a refresh started
    # after the budget is spent still reads for MIN_SCAN_S.
    backup, _config, _project = env
    started = time.monotonic() - (10.0 if spent else 0.0)
    release, loads = _held_load(monkeypatch)
    scan = tokens.start_scan(backup, ROSTER, started)
    release.set()
    refresh = scan.loaded()
    after = time.monotonic()
    [loaded_at] = loads
    budget_end = started + tokens.SCAN_BUDGET_S
    assert max(budget_end, loaded_at + tokens.MIN_SCAN_S) <= refresh.deadline
    assert refresh.deadline <= max(budget_end, after + tokens.MIN_SCAN_S)


@pytest.mark.parametrize("budget", [None, 1.25, -0.5], ids=["whole-budget", "part-kept", "all-kept"])
def test_a_deadline_ends_the_budget_after_the_start_or_reads_a_little_once_it_is_spent(monkeypatch, budget):
    # A command that keeps part of the budget for work after the read passes
    # the rest; what it keeps never stops a read before MIN_SCAN_S.
    monkeypatch.setattr(tokens.time, "monotonic", lambda: 1000.0)
    kept = {} if budget is None else {"budget": budget}
    reads = tokens.SCAN_BUDGET_S if budget is None else budget
    assert tokens.deadline_for(999.0, **kept) == max(999.0 + reads, 1000.0 + tokens.MIN_SCAN_S)
    assert tokens.deadline_for(990.0, **kept) == 1000.0 + tokens.MIN_SCAN_S


def test_a_scan_loads_the_config_home_of_when_it_started(env, monkeypatch, tmp_path):
    # The load thread takes no path from the environment, so one that
    # outlives its command, or its test, still reads the ledger it was
    # started for.
    backup, config, _project = env
    release, _loads = _held_load(monkeypatch)
    scan = tokens.start_scan(backup, ROSTER, time.monotonic())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    release.set()
    refresh = scan.loaded()
    assert refresh.ledger.config_home == config
    assert refresh.ledger is tokens.ledger_for(backup, config)


class _Stop(BaseException):
    """Raised past every ``except Exception``, as the suite's write guard is."""


@pytest.mark.parametrize("error", [OSError("unreadable"), _Stop("refused")], ids=["error", "base-exception"])
def test_a_scan_whose_load_fails_raises_that_where_it_is_waited_for(env, monkeypatch, error):
    backup, _config, _project = env

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(tokens, "ledger_for", fail)
    scan = tokens.start_scan(backup, ROSTER, time.monotonic())
    with pytest.raises(type(error)) as raised:
        scan.loaded()
    assert raised.value is error


def test_a_second_scan_within_the_throttle_reads_nothing_new(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config)
    _write(project / "s.jsonl", [_tool_result(now - 5), _reply(now - 4, "m2")], mode="a")
    again = tokens.Ledger(backup, config_dir=config)  # another process
    again.refresh(ROSTER)
    assert again.prompts()[0].calls == 1
    again.refresh(ROSTER, force=True)
    assert again.prompts()[0].calls == 2


@pytest.mark.parametrize("forced", [True, False], ids=["forced", "after-the-throttle"])
def test_a_scan_that_reads_and_changes_nothing_stamps_its_start_and_leaves_the_ledger(env, monkeypatch, forced):
    # Rewriting a heavy ledger takes most of a second. The stamp beside it
    # keeps when the scan started, for the throttle and the pause rule. Both
    # scans fall in one hour, since a scan in the next moves the fold line.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    _ledger(backup, config, clock=_clock(now))
    cache = backup / "history" / tokens.CACHE_FILENAME
    saved, mtime_ns = cache.read_bytes(), cache.stat().st_mtime_ns
    again = tokens.Ledger(backup, config_dir=config, clock=_clock(now + 60))  # another process
    assert again.refresh(ROSTER, force=forced)
    assert (cache.read_bytes(), cache.stat().st_mtime_ns) == (saved, mtime_ns)
    later = tokens.Ledger(backup, config_dir=config, clock=_clock(now + 70))
    assert later.coverage().scanned_at == now + 60
    # A list within the throttle of the stamped scan reads nothing.
    walks = []
    monkeypatch.setattr(later, "_walk", lambda *args: walks.append(args) or ([], False))
    assert later.refresh(ROSTER)
    assert walks == []


def test_a_stamp_written_after_the_load_counts_before_the_next_refresh(env, monkeypatch):
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    _ledger(backup, config, clock=_clock(now))
    first = tokens.Ledger(backup, config_dir=config, clock=_clock(now + 70))
    tokens.Ledger(backup, config_dir=config, clock=_clock(now + 60)).refresh(ROSTER, force=True)
    walks = []
    monkeypatch.setattr(first, "_walk", lambda *args: walks.append(args) or ([], False))
    assert first.refresh(ROSTER)
    assert walks == [] and first.coverage().scanned_at == now + 60


@pytest.mark.parametrize("change", ["line-without-request", "log-line", "file-deleted"])
def test_a_scan_that_reads_or_changes_anything_saves_the_ledger(env, change):
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    _append(project / "t.jsonl", now - 90, "m2")
    _ledger(backup, config, clock=_clock(now))
    if change == "line-without-request":
        _write(project / "s.jsonl", [_tool_result(now - 50)], mode="a")
        os.utime(project / "s.jsonl", (now - 49, now - 49))
    elif change == "log-line":
        _log_switches(backup, (now - 40, "1", "2"))
    else:
        (project / "t.jsonl").unlink()
    assert tokens.Ledger(backup, config_dir=config, clock=_clock(now + 60)).refresh(ROSTER, force=True)
    raw = json.loads((backup / "history" / tokens.CACHE_FILENAME).read_text(encoding="utf-8"))
    assert raw["scannedAt"] == now + 60
    size = (project / "s.jsonl").stat().st_size
    assert {
        "line-without-request": any(info["off"] == size for info in raw["files"].values()),
        "log-line": len(raw["events"]) == 1,
        "file-deleted": len(raw["files"]) == 1,
    }[change]


@pytest.mark.parametrize("before", ["throttled-refresh", "cancelled-scan"])
def test_a_scan_that_reads_nothing_saves_what_the_ledger_took_in_since_its_last_save(env, before):
    # The same ledger took in a log line within the throttle, or read a
    # request in a scan cancelled before its save. The next scan reads
    # nothing new, and the file still lacks it.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    ledger = _ledger(backup, config, clock=_clock(now))
    ledger.clock = _clock(now + 10)
    if before == "throttled-refresh":
        _log_switches(backup, (now + 5, "1", "2"))
        assert ledger.refresh(ROSTER)
    else:
        _append(project / "s.jsonl", now + 5, "m2")
        cancel = threading.Event()
        scan_file = tokens.Ledger._scan_file

        def read_then_cancel(self, *args, **kwargs):
            finished = scan_file(self, *args, **kwargs)
            cancel.set()
            return finished

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(tokens.Ledger, "_scan_file", read_then_cancel)
            assert ledger.refresh(ROSTER, cancel=cancel, force=True)
    ledger.clock = _clock(now + 30)
    assert ledger.refresh(ROSTER, force=True)
    raw = json.loads((backup / "history" / tokens.CACHE_FILENAME).read_text(encoding="utf-8"))
    assert raw["scannedAt"] == now + 30
    assert (len(raw["events"]), len(raw["requests"])) == {"throttled-refresh": (1, 1), "cancelled-scan": (0, 2)}[before]


def test_a_scan_that_decides_a_session_for_its_own_login_saves_the_decision(env):
    # The run session's login is stored after the first read. The next scan
    # reads nothing new but credits the session to it, and a command whose
    # roster names no login keeps that decision, read from the file.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 100), _reply(now - 99, "m1")])
    _ledger(backup, config, clock=_clock(now))
    _ledger(backup, config, _with_logins(), clock=_clock(now + 60))
    totals = tokens.Ledger(backup, config_dir=config).totals(0, tokens.Roster(ROSTER.slots, "1"))
    assert {slot: row["calls"] for slot, row in totals.items()} == {"2": 1}


def test_a_scan_that_moves_the_history_start_saves_it(env):
    # Thirty hours after the last scan, with a cleanup period of a day, a scan
    # reads nothing new but moves the history start, which the next command
    # reads from the file.
    backup, config, project = env
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 1}))
    _append(project / "s.jsonl", _when(2026, 12, 10, 12), "m1")
    before = _ledger(backup, config, clock=_clock(_when(2026, 12, 11))).coverage().history_from
    moved = _ledger(backup, config, clock=_clock(_when(2026, 12, 12, 6))).coverage().history_from
    assert moved > before
    assert tokens.Ledger(backup, config_dir=config).coverage().history_from == moved


def test_a_scan_whose_walk_is_cut_short_saves_that_files_may_be_unread(env, monkeypatch):
    # The deadline stops the walk before it lists every file and nothing is
    # read: the next command reads from the file that a figure may be low.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _write(project / "s.jsonl", [_user(now - 100), _reply(now - 99, "m1")])
    _ledger(backup, config, clock=_clock(now))
    cut = tokens.Ledger(backup, config_dir=config, clock=_clock(now + 60))
    walk = cut._walk
    monkeypatch.setattr(cut, "_walk", lambda stop_at: (walk(stop_at)[0], True))
    assert cut.refresh(ROSTER, force=True)
    assert tokens.Ledger(backup, config_dir=config).coverage().pending_until == now + 60


def test_a_stamped_scan_is_the_last_one_for_the_cleanup_pause(env):
    # Twenty hours after a save a scan finds nothing new; twenty hours later,
    # 40 hours after the save, no pause longer than a day has passed.
    backup, config, project = env
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 1}))
    _append(project / "s.jsonl", _when(2026, 12, 10, 12), "m1")
    history_from = _ledger(backup, config, clock=_clock(_when(2026, 12, 11))).coverage().history_from
    _ledger(backup, config, clock=_clock(_when(2026, 12, 11, 20)))
    assert _ledger(backup, config, clock=_clock(_when(2026, 12, 12, 16))).coverage().history_from == history_from


@pytest.mark.parametrize("stamp", [
    lambda mtime_ns, at: json.dumps({"ledger": mtime_ns + 1, "scannedAt": at}),
    lambda mtime_ns, at: json.dumps({"ledger": str(mtime_ns), "scannedAt": at}),
    lambda mtime_ns, at: json.dumps({"ledger": mtime_ns, "scannedAt": "x"}),
    lambda mtime_ns, at: json.dumps([mtime_ns, at]),
    lambda mtime_ns, at: "{",
], ids=["another-file", "mtime-text", "time-text", "list", "not-json"])
def test_a_stamp_of_another_ledger_file_or_a_damaged_one_is_ignored(env, stamp):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 100), _reply(now - 99, "m1")])
    _ledger(backup, config, clock=_clock(now))
    cache = backup / "history" / tokens.CACHE_FILENAME
    cache.with_name(cache.name + ".scanned").write_text(stamp(cache.stat().st_mtime_ns, now + 600))
    assert tokens.Ledger(backup, config_dir=config).coverage().scanned_at == now


def test_a_scan_that_changes_nothing_saves_a_ledger_file_removed_since_the_load(env):
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    ledger = _ledger(backup, config, clock=_clock(now))
    cache = backup / "history" / tokens.CACHE_FILENAME
    cache.unlink()
    ledger.clock = _clock(now + 60)
    assert ledger.refresh(ROSTER, force=True)
    assert json.loads(cache.read_text(encoding="utf-8"))["scannedAt"] == now + 60


def test_a_scan_whose_stamp_cannot_be_written_saves_the_ledger(env, monkeypatch):
    # Else nothing would keep when the scan started.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    _ledger(backup, config, clock=_clock(now))
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now + 60))
    write = tokens.atomic_write_bytes

    def no_stamp(path, data, **kwargs):
        if path == ledger.stamp_path:
            raise PermissionError("read-only")
        write(path, data, **kwargs)

    monkeypatch.setattr(tokens, "atomic_write_bytes", no_stamp)
    assert ledger.refresh(ROSTER, force=True)
    assert json.loads(ledger.cache_path.read_text(encoding="utf-8"))["scannedAt"] == now + 60
    assert not ledger.stamp_path.exists()


def test_a_stamp_older_than_the_ledger_file_s_scan_leaves_the_last_scan_at_the_file_s(env):
    # A scan whose clock was read before another process saved stamps a
    # start older than that save's, for the file as saved.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    _ledger(backup, config, clock=_clock(now))
    cache = backup / "history" / tokens.CACHE_FILENAME
    stamp = {"ledger": cache.stat().st_mtime_ns, "scannedAt": now - 600}
    cache.with_name(cache.name + ".scanned").write_text(json.dumps(stamp))
    assert tokens.Ledger(backup, config_dir=config).coverage().scanned_at == now


def test_each_ledger_file_keeps_a_stamp_of_its_own(env, temp_home):
    # Another config home's projects/ folder has a ledger file of its own
    # in the same history/, and each scan that changes nothing stamps it.
    backup, config, project = env
    profile = temp_home / "profile"
    other = profile / "projects" / "-home-x-other"
    other.mkdir(parents=True)
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    _append(other / "o.jsonl", now - 90, "o1")
    homes = (config, profile)
    caches = [_ledger(backup, home, clock=_clock(now)).cache_path for home in homes]
    # A stamp names its ledger file by mtime; two saves in one clock tick can share one.
    mtimes = [caches[0].stat().st_mtime_ns, caches[0].stat().st_mtime_ns + 10**9]
    os.utime(caches[1], ns=(mtimes[1], mtimes[1]))
    for home in homes:
        assert tokens.Ledger(backup, config_dir=home, clock=_clock(now + 60)).refresh(ROSTER, force=True)
    assert [cache.stat().st_mtime_ns for cache in caches] == mtimes
    assert [tokens.Ledger(backup, config_dir=home).coverage().scanned_at for home in homes] == [now + 60] * 2


def test_a_scan_that_moves_only_the_fold_line_saves_it(env):
    # An hour on, the fold line moves an hour though no request is old
    # enough to fold, and the next command reads it from the file.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    first = _ledger(backup, config, clock=_clock(now)).coverage().ingest_from
    _ledger(backup, config, clock=_clock(now + 3600))
    assert tokens.Ledger(backup, config_dir=config).coverage().ingest_from == first + 3600


def test_a_scan_that_moves_only_the_history_start_saves_it(env):
    # A ledger file can hold a model start after its history start
    # (Coverage.models_from). A pause longer than the cleanup period then
    # moves the history start up to the cleanup line, short of the model start.
    backup, config, project = env
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 1}))
    _append(project / "s.jsonl", _when(2026, 12, 10, 12), "m1")
    _ledger(backup, config, clock=_clock(_when(2026, 12, 11)))
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text(encoding="utf-8"))
    raw["modelsFrom"] = _when(2026, 12, 11, 12)
    cache.write_text(json.dumps(raw), encoding="utf-8")
    _ledger(backup, config, clock=_clock(_when(2026, 12, 12, 6)))
    coverage = tokens.Ledger(backup, config_dir=config).coverage()
    assert (coverage.history_from, coverage.models_from) == (_when(2026, 12, 11, 6), _when(2026, 12, 11, 12))


def test_a_command_reads_for_three_seconds_and_a_list_at_most_every_fifteen():
    # docs/tokens.md states both numbers.
    assert (tokens.SCAN_BUDGET_S, tokens.REFRESH_MIN_S) == (3.0, 15.0)


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_on_windows_any_unread_file_leaves_every_span_incomplete(monkeypatch, platform):
    # Elsewhere a span that starts after the newest unread file's mtime is
    # covered (Coverage.covers).
    monkeypatch.setattr(sys, "platform", platform)
    coverage = tokens.Coverage(scanned_at=2000.0, pending_until=1500.0, pending_bytes=10,
                               history_from=1000.0, ingest_from=0.0)
    assert coverage.covers(1600.0) is (platform != "win32")
    assert coverage.covers(1400.0) is False


def test_the_throttle_does_not_apply_while_files_are_unread(env, monkeypatch):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 100 + i, f"p{i}") if i % 2 == 0 else _reply(now - 100 + i, f"m{i}")
                                 for i in range(40)])
    monkeypatch.setattr(tokens, "READ_CHUNK", 400)
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    ledger = tokens.Ledger(backup, config_dir=config)
    ledger.refresh(ROSTER, deadline=tokens.time.monotonic() + 5, force=True)
    assert not ledger.coverage().complete
    ledger.refresh(ROSTER)  # inside REFRESH_MIN_S, but files are pending
    assert ledger.coverage().complete


def test_a_scan_held_by_another_process_is_skipped(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    ledger = tokens.Ledger(backup, config_dir=config)
    lock = FileLock(ledger.lock_path)
    assert lock.acquire(timeout=1)
    try:
        ledger.refresh(ROSTER, force=True)
        assert ledger.prompts() == []
    finally:
        lock.release()
    ledger.refresh(ROSTER, force=True)
    assert ledger.prompts()[0].calls == 1


def test_another_process_saves_are_taken_before_scanning(env):
    backup, config, project = env
    now = time.time()
    _write(project / "a.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    first = _ledger(backup, config)
    _write(project / "b.jsonl", [_user(now - 8), _reply(now - 7, "m2")])
    _ledger(backup, config)  # another process reads b and saves
    first.refresh(ROSTER, force=True)
    assert sum(p.calls for p in first.prompts()) == 2


def test_a_never_scanned_ledger_covers_nothing(env):
    backup, config, project = env
    ledger = tokens.Ledger(backup, config_dir=config)
    assert not ledger.coverage().covers(0)
    [count] = ledger.span_totals([tokens.Span("x", 0)], ROSTER)
    assert not count.complete


def test_a_save_between_the_reload_and_the_file_lock_is_kept(env, monkeypatch):
    # Another process saves after this one reloaded but before it takes the
    # lock, and Claude Code then deletes the transcript only that save read.
    backup, config, project = env
    now = time.time()
    _write(project / "a.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=1)])
    _write(project / "b.jsonl", [_user(now - 8), _reply(now - 7, "m2", inp=10)])
    first = tokens.Ledger(backup, config_dir=config)

    class SavedMeanwhile(FileLock):
        fired = False

        def acquire(self, timeout=None):
            if not SavedMeanwhile.fired:
                SavedMeanwhile.fired = True
                tokens.Ledger(backup, config_dir=config).refresh(ROSTER, force=True)
                (project / "b.jsonl").unlink()
            return super().acquire(timeout)

    monkeypatch.setattr(tokens, "FileLock", SavedMeanwhile)
    first.refresh(ROSTER, force=True)
    assert sum(p.sent for p in first.prompts()) == 11
    on_disk = tokens.Ledger(backup, config_dir=config)
    assert sum(p.sent for p in on_disk.prompts(roster=ROSTER)) == 11


def test_a_walk_cut_by_the_deadline_leaves_figures_from_before_the_scan_incomplete(env, monkeypatch):
    # The walk checks its deadline every 500 entries. New requests only in
    # files it never listed must not read as complete, and the throttle must
    # not hold back the read that finds them. 600 one-line files: about 0.2 MB.
    backup, config, project = env
    now = time.time()
    for i in range(600):
        _write(project / f"s{i:03d}.jsonl", [_reply(now - 100 + i * 0.01, f"m{i}", inp=1, out=0)])
    ledger = _ledger(backup, config)
    with os.scandir(project) as it:
        listed_last = [entry.name for entry in it][-50:]
    for name in listed_last:
        _write(project / name, [_reply(now - 1, f"new-{name}", inp=1000, out=0)], mode="a")
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    span = tokens.Span(ROSTER.tags()["1"], now - 200)
    ledger.refresh(ROSTER, deadline=tokens.time.monotonic(), force=True)
    assert not ledger.coverage().complete
    assert [(c.sent, c.complete) for c in ledger.span_totals([span], ROSTER)] == [(600, False)]
    ledger.refresh(ROSTER)  # inside REFRESH_MIN_S, not forced
    assert ledger.coverage().complete
    assert [(c.sent, c.complete) for c in ledger.span_totals([span], ROSTER)] == [(50_600, True)]


# -- Older history -----------------------------------------------------------


def _clock(ts):
    return lambda: ts


def test_old_requests_are_folded_into_hourly_sums_and_the_period_sum_is_unchanged(env):
    backup, config, project = env
    now = time.time()
    old, recent = now - 20 * DAY, now - 2 * DAY
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1", inp=100, out=3),
                                 _user(recent), _reply(recent + 1, "m2", inp=7, out=1)])
    tag = ROSTER.tags()["1"]
    span = tokens.Span(tag, now - 30 * DAY)
    ledger = _ledger(backup, config, clock=_clock(now))
    [before] = ledger.span_totals([span], ROSTER)
    assert (before.sent, before.received, before.complete) == (107, 4, True)
    assert len(ledger._requests) == 1 and ledger._hours[tag]
    assert ledger.totals(0)["1"]["calls"] == 1  # the per-prompt views keep 8 days
    [after] = tokens.Ledger(backup, config_dir=config).span_totals([span], ROSTER)
    assert (after.sent, after.received) == (107, 4)


def test_the_requests_held_are_those_kept_one_by_one_and_a_load_holds_them(env):
    # What cswap tokens --graph sizes its read reserve by before it reads:
    # a folded request does not count, and a response seen twice counts once.
    backup, config, project = env
    now = time.time()
    old, recent = now - 20 * DAY, now - 2 * DAY
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1"), _reply(old + 2, "m2"),
                                 _user(recent), _reply(recent + 1, "m3"), _reply(recent + 1, "m3"),
                                 _reply(recent + 2, "m4")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger._hours and ledger.request_count() == 2
    assert tokens.Ledger(backup, config_dir=config, clock=_clock(now)).request_count() == 2


def test_the_fold_waits_for_a_complete_scan(env, monkeypatch):
    backup, config, project = env
    now = time.time()
    old = now - 20 * DAY
    _write(project / "s.jsonl", [_user(old + i, f"p{i}") if i % 2 == 0 else _reply(old + i, f"m{i}")
                                 for i in range(40)])
    monkeypatch.setattr(tokens, "READ_CHUNK", 400)
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    ledger.refresh(ROSTER, deadline=tokens.time.monotonic() + 5, force=True)
    assert not ledger.coverage().complete
    assert ledger._hours == {} and ledger._requests
    ledger.refresh(ROSTER, force=True)
    assert ledger.coverage().complete and not ledger._requests


def test_a_copy_older_than_the_fold_line_is_not_counted_again(env):
    backup, config, project = env
    now = time.time()
    old = now - 20 * DAY
    _write(project / "first.jsonl", [_user(old), _reply(old + 1, "m1", inp=100)])
    _ledger(backup, config, clock=_clock(now))
    _write(project / "resumed.jsonl", [_user(old), _reply(old + 1, "m1", inp=100)])
    ledger = _ledger(backup, config, clock=_clock(now))
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], now - 30 * DAY)], ROSTER)
    assert count.sent == 100


def test_hours_older_than_the_history_floor_are_dropped(env):
    backup, config, project = env
    now = time.time()
    ancient = now - (tokens.HISTORY_DAYS + 2) * DAY
    _write(project / "s.jsonl", [_user(ancient), _reply(ancient + 1, "m1", inp=100),
                                 _user(now - 10), _reply(now - 9, "m2", inp=1)])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger._hours == {}
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], 0)], ROSTER)
    assert (count.sent, count.complete) == (1, False)  # before the history floor


def test_resumed_pieces_equal_one_pass_with_the_fold(env, monkeypatch):
    backup, config, project = env
    now = time.time()
    records = []
    for i in range(30):
        at = now - 20 * DAY + i * 3600 * 20
        records += [_user(at, f"p{i}"), _reply(at + 1, f"m{i}", inp=i + 1, out=1)]
    _write(project / "s.jsonl", records)
    one_shot = _ledger(backup / "one", config, clock=_clock(now))
    monkeypatch.setattr(tokens, "READ_CHUNK", 400)
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    pieces = tokens.Ledger(backup / "pieces", config_dir=config, clock=_clock(now))
    for _ in range(100):
        pieces.refresh(ROSTER, deadline=tokens.time.monotonic() + 6, force=True)
        if pieces.coverage().complete:
            break
    assert pieces.coverage().complete
    span = tokens.Span(ROSTER.tags()["1"], now - 30 * DAY)
    assert pieces.span_totals([span], ROSTER) == one_shot.span_totals([span], ROSTER)
    assert pieces._hours == one_shot._hours
    assert pieces._windows == one_shot._windows and one_shot._windows
    assert pieces.totals(0) == one_shot.totals(0)


def test_history_starts_where_claude_code_stops_deleting_sessions(env):
    # Claude Code deletes sessions older than cleanupPeriodDays, so a first
    # scan can account for nothing older than that.
    backup, config, project = env
    now = time.time()
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 10}))
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger.coverage().history_from == tokens._floor_hour(now - 10 * DAY)
    assert not ledger.coverage().covers(now - 11 * DAY)
    assert ledger.coverage().covers(now - 9 * DAY)



def test_a_cleanup_period_past_any_number_reads_as_unset(env):
    backup, config, project = env
    now = time.time()
    (config / "settings.json").write_text('{"cleanupPeriodDays": 1e400}')
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger.coverage().history_from == tokens._floor_hour(now - 30 * DAY)


def test_history_reaches_the_floor_when_claude_code_keeps_sessions_longer(env):
    backup, config, project = env
    now = time.time()
    days = tokens.HISTORY_DAYS + 10
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": days}))
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger.coverage().history_from == tokens._floor_hour(now - tokens.HISTORY_S)


def test_a_cold_build_reads_back_only_as_far_as_claude_code_keeps_sessions(env):
    # The hourly sums reach back further than Claude Code keeps sessions, so
    # a first scan neither opens older files nor counts older requests.
    backup, config, project = env
    now = time.time()
    stale = now - 35 * DAY
    _write(project / "stale.jsonl", [_user(stale), _reply(stale + 1, "m1", inp=100)])
    os.utime(project / "stale.jsonl", (stale + 1, stale + 1))
    long_ago = now - 31 * DAY
    _write(project / "long.jsonl", [_user(long_ago), _reply(long_ago + 1, "m2", inp=10),
                                    _user(now - 10), _reply(now - 9, "m3", inp=1)])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger._hours == {}
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], 0)], ROSTER)
    assert count.sent == 1


def test_a_first_read_whose_walk_is_cut_sets_no_history_start(env):
    # Until a read has listed every transcript, the graph's tokenScan has a
    # null historyFrom and its rows start at the first read's cleanup line.
    backup, config, project = env
    now = _when(2026, 12, 10, 12, 10)
    _append(project / "s.jsonl", now - 100, "m1")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    walk = ledger._walk
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(ledger, "_walk", lambda stop_at: (walk(stop_at)[0], True))
        assert ledger.refresh(ROSTER, force=True)
    coverage = ledger.coverage()
    graph = json_output.token_graph_to_json(token_series.TokenGraph((), coverage, now))
    assert coverage.history_from is None and graph["tokenScan"]["historyFrom"] is None
    assert token_series.earliest(coverage, now) == tokens._history_floor(now, 30 * DAY)
    assert ledger.refresh(ROSTER, force=True)
    assert ledger.coverage().history_from == tokens._history_floor(now, 30 * DAY)


def test_a_scan_weeks_later_keeps_the_hourly_sums_and_the_history_start(env):
    # Claude Code deletes the transcripts behind an hourly sum, so a later
    # complete scan keeps the sum and the history start as they were.
    backup, config, project = env
    # The pause stays inside Claude Code's cleanup period.
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 60}))
    now = time.time()
    old = now - 25 * DAY
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1", inp=100, out=3)])
    history_from = _ledger(backup, config, clock=_clock(now)).coverage().history_from
    later = _ledger(backup, config, clock=_clock(now + 40 * DAY))
    assert later.coverage().complete
    assert later.coverage().history_from == history_from
    [count] = later.span_totals([tokens.Span(ROSTER.tags()["1"], history_from)], ROSTER)
    assert (count.sent, count.received, count.complete) == (100, 3, True)


@pytest.mark.parametrize("pause_days, moved", [(31, True), (29, False)])
def test_a_pause_longer_than_claude_codes_cleanup_moves_the_history_start(env, pause_days, moved):
    # Claude Code may delete a transcript written during a longer pause
    # before any scan reads it, so the figures from before its line are
    # lower bounds.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    first = _ledger(backup, config, clock=_clock(now)).coverage().history_from
    later = now + pause_days * DAY
    coverage = _ledger(backup, config, clock=_clock(later)).coverage()
    if moved:
        assert coverage.history_from == tokens._floor_hour(later - 30 * DAY)
        assert not coverage.covers(now)
    else:
        assert coverage.history_from == first
        assert coverage.covers(now)


def _when(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


# A subscription that renews on the 3rd at 06:00 UTC.
_RENEWS_ON_THE_3RD = _when(2025, 6, 3, 6)


def _append(path, sent, msg_id, **usage):
    """One prompt and its reply at ``sent``, the file's mtime just after them."""
    _write(path, [_user(sent), _reply(sent + 1, msg_id, **usage)], mode="a")
    os.utime(path, (sent + 2, sent + 2))


def _previous_period(ledger, now):
    """The previous billing period's figure at ``now``, and the history start."""
    previous, start, _anchor = token_windows.period_bounds(_RENEWS_ON_THE_3RD, None, now)
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], previous, end=start)], ROSTER)
    figure = token_windows.Figure(previous, count.sent, count.received, count.complete, start)
    return figure, ledger.coverage().history_from


def test_a_pause_longer_than_the_cleanup_hides_a_previous_period_it_overlaps(env):
    # A transcript written during the pause may have been deleted unread, so
    # the history start rises to the cleanup line and a previous period the
    # pause overlaps falls below 90 % covered; its sums are kept.
    backup, config, project = env
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 30}))
    _append(project / "s.jsonl", _when(2026, 12, 10, 12), "m1", inp=4000, out=40)
    before = _ledger(backup, config, clock=_clock(_when(2026, 12, 20)))
    assert before.coverage().history_from == _when(2026, 11, 20)
    later = _when(2027, 1, 21)  # 32 days on
    figure, history_from = _previous_period(_ledger(backup, config, clock=_clock(later)), later)
    assert history_from == _when(2026, 12, 22)
    assert (figure.start, figure.end) == (_when(2026, 12, 3, 6), _when(2027, 1, 3, 6))
    assert (figure.sent, figure.received, figure.complete) == (4000, 40, False)
    # 294 of its 744 hours lie at or after the history start: 39.5 %.
    assert (figure.end - history_from, figure.end - figure.start) == (294 * 3600, 744 * 3600)
    assert not token_windows.shows_previous(figure, history_from)


def test_a_pause_just_longer_than_the_cleanup_hides_a_period_read_in_full_before_it(env):
    # The ledger records no gaps, only how far back its history reaches: a
    # previous period read in full before a pause longer than Claude Code's
    # cleanup period is hidden after it, though no transcript of it was lost.
    backup, config, project = env
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 30}))
    path = project / "s.jsonl"
    for msg_id, sent, scan in (
        ("m1", _when(2026, 11, 25, 12), _when(2026, 12, 1)),
        ("m2", _when(2026, 12, 10, 12), _when(2026, 12, 25)),
        ("m3", _when(2026, 12, 28, 12), _when(2027, 1, 3, 12)),
    ):
        _append(path, sent, msg_id, inp=1000, out=10)
        ledger = _ledger(backup, config, clock=_clock(scan))
    figure, history_from = _previous_period(ledger, _when(2027, 1, 3, 12))
    assert (figure.start, figure.end) == (_when(2026, 12, 3, 6), _when(2027, 1, 3, 6))
    assert (figure.sent, figure.received, figure.complete) == (2000, 20, True)
    assert history_from == _when(2026, 11, 1)
    assert token_windows.shows_previous(figure, history_from)
    later = _when(2027, 2, 3, 1)  # 30 days 13 hours after the last scan
    figure, history_from = _previous_period(_ledger(backup, config, clock=_clock(later)), later)
    assert (figure.start, figure.end) == (_when(2026, 12, 3, 6), _when(2027, 1, 3, 6))
    assert (figure.sent, figure.received, figure.complete) == (2000, 20, False)
    assert history_from == _when(2027, 1, 4, 1)
    assert not token_windows.shows_previous(figure, history_from)


def test_the_hourly_sums_are_kept_for_a_year_of_billing_periods():
    assert tokens.HISTORY_DAYS >= 400


def test_span_totals_by_window_and_model(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 150, "1", "2"))
    _write(project / "s.jsonl", [
        _user(base + 100), _reply(base + 101, "m1", inp=10, out=1, model="claude-opus-5-5"),
        _tool_result(base + 200), _reply(base + 201, "m2", inp=20, out=2, model="claude-fable-5-1"),
        _tool_result(base + 300), _reply(base + 301, "m3", inp=40, out=4, model="claude-opus-5-5"),
    ])
    ledger = _ledger(backup, config)
    tags = ROSTER.tags()
    counts = ledger.span_totals([
        tokens.Span(tags["1"], base),
        tokens.Span(tags["2"], base),
        tokens.Span(tags["2"], base + 250),
        tokens.Span(tags["2"], base, "fable"),
        tokens.Span(tags["3"], base),
    ], ROSTER)
    assert [(c.sent, c.received, c.complete) for c in counts] == [
        (10, 1, True), (60, 6, True), (40, 4, True), (20, 2, True), (0, 0, True),
    ]


def test_a_request_sent_at_the_end_belongs_to_the_next_span(env):
    backup, config, project = env
    # Whole seconds, so each stamp parses back to exactly the time written.
    now = float(int(time.time()))
    end = now - 1000
    _write(project / "s.jsonl", [
        _user(end - 1), _reply(end, "m1", inp=10, out=1),
        _tool_result(end), _reply(end + 1, "m2", inp=200, out=20),
    ])
    tag = ROSTER.tags()["1"]
    counts = _ledger(backup, config, clock=_clock(now)).span_totals([
        tokens.Span(tag, end - 100, end=end), tokens.Span(tag, end), tokens.Span(tag, end - 100),
        # An empty span sums nothing.
        tokens.Span(tag, end, end=end),
    ], ROSTER)
    assert [(c.sent, c.received, c.complete) for c in counts] == [
        (10, 1, True), (200, 20, True), (210, 21, True), (0, 0, True),
    ]


def test_an_end_does_not_make_a_span_complete(env, monkeypatch):
    # An unread file can hold requests from any time before it was last
    # written, and nothing before the history start was ever read, so a span
    # that starts before either is incomplete wherever it ends.
    backup, config, project = env
    now = float(int(time.time()))
    path = project / "s.jsonl"
    _write(path, [_user(now - 3 * DAY), _reply(now - 3 * DAY + 1, "m1", inp=10)])
    os.utime(path, (now - 2 * DAY, now - 2 * DAY))
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    ledger.refresh(ROSTER, deadline=tokens.time.monotonic(), force=True)
    assert ledger.coverage().pending_until == now - 2 * DAY
    tag = ROSTER.tags()["1"]
    unread = tokens.Span(tag, now - 4 * DAY, end=now - 3 * DAY + 3600)
    straddle = tokens.Span(tag, now - 4 * DAY, end=now - DAY)
    counts = ledger.span_totals([unread, straddle], ROSTER)
    assert [(c.sent, c.complete) for c in counts] == [(0, False), (0, False)]
    ledger.refresh(ROSTER, force=True)
    counts = ledger.span_totals([unread, straddle], ROSTER)
    assert [(c.sent, c.complete) for c in counts] == [(10, True), (10, True)]
    history_from = ledger.coverage().history_from
    counts = ledger.span_totals([
        tokens.Span(tag, history_from - 2 * DAY, end=history_from - DAY),
        tokens.Span(tag, history_from - DAY, end=history_from),
        tokens.Span(tag, history_from, end=history_from + DAY),
        tokens.Span(tag, history_from - DAY, end=history_from + DAY),
    ], ROSTER)
    assert [c.complete for c in counts] == [False, False, True, False]


@pytest.mark.parametrize("damage", [
    {"files": ["oops"]},
    {"prompts": {"p": None}},
    {"prompts": {"p": ["x", "s", "proj"], "q": [1.0, "s", "proj"]}},
    {"requests": [["x"] * 10]},
    {"events": [["2026-12-01 10:00:00,000", "switch", None, "1", None, "x"],
                ["2026-12-01 10:00:01,000", "switch", None, "1", None, 1.0]]},
    {"events": [["2026-12-01 10:00:00,000", ["switch"], None, "1", None, 1.0]]},
    {"requests": [[1.0, -1e300, "s", None, "m", "x", 1, 0, 0, 1]]},
    {"events": [["2026-12-01 10:00:00,000", "switch", None, "1", None, float("nan")]]},
    {"prompts": {"p": [float("inf"), "s", "proj"]}},
    {"files": {"k": {"off": 0, "prev": float("nan")}}},
    {"hours": {"t": {"2026-13-01T00": [1, 1]}}},
    {"hours": {"t": {"2026-12-01T00": [10**400, 1]}}},
    {"hours": {"t": None}},
    {"scannedAt": "x"},
    {"ingestFrom": "x"},
    {"historyFrom": "x"},
    {"pendingBytes": "x"},
], ids=["files", "prompt-none", "prompt-time", "request", "event-time", "event-kind",
        "request-time-range", "event-time-nan", "prompt-time-inf", "file-prev-nan", "hours-key",
        "hours-count-huge", "hours", "scanned-at", "ingest-from", "history-from", "pending-bytes"])
def test_a_damaged_cache_entry_is_dropped_and_the_ledger_reads_on(env, damage, caplog):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    cache = backup / "history" / tokens.CACHE_FILENAME
    cache.parent.mkdir()
    base = {"version": tokens.CACHE_VERSION, "files": {}, "requests": [], "prompts": {},
            "events": [], "hours": {}, "sessions": {}, "copies": {}}
    cache.write_text(json.dumps({**base, **damage}), encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config)
    ledger.refresh(ROSTER)  # not forced, as a list runs it
    assert [p.sent for p in ledger.prompts()] == [42]
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], now - 3600)], ROSTER)
    assert count.sent == 42
    assert "refresh failed" not in caplog.text


# A stored request row with every field of its type.
_ROW = [1.7e9, 1.7e9, "s", "s:1", "claude-opus-5-5", "msg_1", 10, 20, 30, 40]


@pytest.mark.parametrize("field, value", [
    (0, 0), (0, tokens._MAX_TIME), (1, 1_700_000_000), (3, None), (4, None), (5, None), (6, 0), (9, 2**53),
], ids=["time-zero", "time-last", "sent-whole", "prompt-none", "model-none", "id-none", "count-zero", "count-max"])
def test_a_stored_request_row_is_kept_at_the_edge_of_each_field(field, value):
    row = list(_ROW)
    row[field] = value
    assert tokens._valid_request(row)


@pytest.mark.parametrize("field, value", [
    *[(field, value) for field in (0, 1) for value in (-1.0, tokens._MAX_TIME + 1, float("nan"), float("inf"), True,
                                                      "1", None)],
    (2, None), (2, 5), (3, 5), (4, ["m"]), (5, True),
    *[(field, value) for field in (6, 7, 8, 9) for value in (-1, 2**53 + 1, 1.0, True, None, "1")],
])
def test_a_stored_request_row_is_dropped_for_a_field_out_of_its_type_or_range(field, value):
    row = list(_ROW)
    row[field] = value
    assert not tokens._valid_request(row)


def test_a_stored_request_row_is_a_list_of_ten_fields():
    assert tokens._valid_request(list(_ROW))
    assert not any(tokens._valid_request(row) for row in (tuple(_ROW), _ROW[:9], [*_ROW, 1], None, "row"))


@pytest.mark.parametrize("value, length, valid", [
    ([0, 1, 2**53, 5], 4, True), ([1, 2], 2, True), ([1, 2, 3], 4, False), ([1, 2, 3, 4, 5], 4, False),
    ((1, 2, 3, 4), 4, False), ([1, 2, 3, -1], 4, False), ([2**53 + 1, 1, 1, 1], 4, False),
    ([1, 1.0, 1, 1], 4, False), ([1, 1, True, 1], 4, False), ([1, 1, 1, None], 4, False), (["1", 1], 2, False),
    (None, 4, False),
], ids=["four", "two", "short", "long", "tuple", "negative", "past-max", "float", "bool", "none", "text", "no-list"])
def test_stored_counts_are_a_list_of_whole_numbers_in_range(value, length, valid):
    assert tokens._valid_counts(value, length) is valid


def test_a_damaged_read_state_is_dropped_and_the_file_read_again_without_counting_twice(env, caplog):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    _ledger(backup, config)
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text(encoding="utf-8"))
    for info in raw["files"].values():
        info["off"] = "x"
    raw["scannedAt"] = None
    cache.write_text(json.dumps(raw), encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config)
    ledger.refresh(ROSTER)
    assert [p.sent for p in ledger.prompts()] == [42]
    assert "refresh failed" not in caplog.text


@pytest.mark.parametrize("lost", ["request", "cell"])
def test_a_dropped_request_or_hourly_sum_leaves_the_figures_before_it_incomplete(env, lost):
    # Such a row exists nowhere else, so a figure that would have counted it
    # is a lower bound from then on.
    backup, config, project = env
    now = time.time()
    old = now - 20 * DAY
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1", inp=100),
                                 _user(now - 10), _reply(now - 9, "m2", inp=1)])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger.coverage().covers(now - 25 * DAY)
    cache = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(cache.read_text(encoding="utf-8"))
    if lost == "request":
        raw["requests"][0][7] = "x"
    else:
        [cells] = raw["hours"].values()
        cells[next(iter(cells))] = None
    cache.write_text(json.dumps(raw), encoding="utf-8")
    reloaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert reloaded.coverage().history_from == cache.stat().st_mtime
    assert not reloaded.coverage().covers(now - 25 * DAY)


def test_a_saved_ledger_loads_back_whole(env):
    # Every structure the ledger saves must pass its own checks on load, or
    # the next save would drop it for good.
    backup, config, project = env
    now = time.time()
    old = now - 20 * DAY
    _log_lines(backup, (old - 100, "Switched from account 1 to 2"),
               (now - 50, "Moved slot: 2 (two@x) -> 3"))
    _write(project / "s.jsonl", [_owner("acct-2"), _user(old), _reply(old + 1, "m1", inp=100),
                                 _user(now - 10), _reply(now - 9, "m2", inp=1)])
    _write(project / "copy.jsonl", [_user(now - 10), _reply(now - 9, "m2", inp=1)])
    saved = _ledger(backup, config, _with_logins(), clock=_clock(now))
    assert saved._hours and saved._requests and saved._events and saved._windows
    assert saved._sessions and saved._copies
    loaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    for name in ("_requests", "_hours", "_windows", "_files", "_prompts", "_events", "_sessions", "_copies"):
        assert getattr(loaded, name) == getattr(saved, name), name
    assert loaded.coverage() == saved.coverage()
    # The same after a fold, with a model start later than the history start.
    models_from = tokens._floor_hour(old - DAY)
    _with_hours(backup, {}, models_from=models_from)
    later = now + 9 * DAY
    folded = _ledger(backup, config, clock=_clock(later))
    assert folded._hours and folded._windows
    assert folded.coverage().models_from == models_from > folded.coverage().history_from
    loaded = tokens.Ledger(backup, config_dir=config, clock=_clock(later))
    for name in ("_requests", "_hours", "_windows", "_files", "_prompts", "_events", "_sessions", "_copies"):
        assert getattr(loaded, name) == getattr(folded, name), name
    assert loaded.coverage() == folded.coverage()


def test_a_cache_from_an_older_version_is_rebuilt(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    cache = backup / "history" / tokens.CACHE_FILENAME
    cache.parent.mkdir()
    cache.write_text(json.dumps({"version": 0, "files": {}, "requests": [[1, 2]], "prompts": {}}))
    assert _ledger(backup, config).prompts()[0].sent == 42


def test_the_save_reserve_grows_with_the_rows_to_write(env):
    backup, config, project = env
    ledger = tokens.Ledger(backup, config_dir=config)
    empty = ledger._save_reserve_s()
    ledger._requests = [tokens._Request(0, 0, "s", None, "m", str(i), 1, 0, 0, 1) for i in range(100_000)]
    assert ledger._save_reserve_s() == pytest.approx(empty + 100_000 * tokens.SAVE_RESERVE_PER_REQUEST_S)


@pytest.mark.parametrize("n, text", [
    (812, "812"), (45_200, "45.2k"), (1_234_567, "1.2M"), (2_940_000_000, "2.9G"),
    (0, "0"), (999, "999"), (1_000, "1.0k"), (999_949, "999.9k"), (999_950, "1.0M"),
    (999_949_999, "999.9M"), (999_950_000, "1.0G"),
])
def test_human(n, text):
    assert tokens.human(n) == text


def test_short_model():
    assert tokens.short_model("claude-opus-5-5") == "opus 5.5"
    assert tokens.short_model(None) == "?"


def test_the_json_report_says_the_account_split_is_an_estimate():
    from claude_swap import cli
    assert cli._tokens_json(24, {}, [])["accountsEstimated"] is True


def test_the_text_report_says_the_account_split_is_an_estimate(capsys):
    from claude_swap import cli
    cli._print_tokens_report(24, {}, [])
    assert "estimate" in capsys.readouterr().out


def test_the_json_report_uses_camel_case_keys_and_an_iso_time():
    from claude_swap import cli
    totals = {"1": {"sent": 30, "received": 5, "calls": 2, "prompts": 1, "cache_read": 20,
                    "uncertain_calls": 1, "uncertain_sent": 15}}
    prompt = tokens.Prompt(
        key="s:1", session="s", project="myproject", account="1",
        ts=datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc).timestamp(),
        calls=2, sent=30, received=5, cache_read=20, peak_context=18,
        models={"claude-opus-5-5": 2},
        accounts={"1": {"calls": 2, "sent": 30, "received": 5}},
    )
    out = cli._tokens_json(24, totals, [prompt])
    assert out["totals"] == {"1": {
        "sent": 30, "received": 5, "calls": 2, "prompts": 1, "cacheRead": 20,
        "uncertainCalls": 1, "uncertainSent": 15,
    }}
    assert out["prompts"] == [{
        "ts": "2026-12-01T09:30:00Z", "account": "1",
        "accounts": {"1": {"calls": 2, "sent": 30, "received": 5}},
        "project": "myproject", "calls": 2, "sent": 30, "received": 5,
        "cacheRead": 20, "peakContext": 18, "models": {"claude-opus-5-5": 2},
    }]


# -- The ledger in history/, with hourly sums per model --------------------------


def _with_hours(backup, hours, history_from=None, models_from=None):
    """Add ``hours``, hourly sums per model, to the saved ledger's, with the
    history and model starts given, and return its contents."""
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    for tag, cells in hours.items():
        raw["hours"].setdefault(tag, {}).update(cells)
    if history_from is not None:
        raw["historyFrom"] = history_from
    if models_from is not None:
        raw["modelsFrom"] = models_from
    own.write_text(json.dumps(raw), encoding="utf-8")
    return raw


def _credited_rows(raw, roster):
    """The request rows of a saved ledger, each with the account its stored
    account changes credit it to."""
    events = sorted((tokens._Event(*row) for row in raw["events"]), key=lambda e: e.ts)
    timeline = tokens._build_timeline(events, roster)
    return [(timeline.at(row.sent_ts), row) for row in (tokens._Request(*r) for r in raw["requests"])]


def _saved_counts(raw, spans, roster):
    """What a saved ledger holds over each span, summed without the
    ledger's code: rows credited by its stored account changes, the hourly
    sums of the models a filter selects for a span that starts before
    ingestFrom, and a filtered span that starts before modelsFrom
    incomplete."""
    events = sorted((tokens._Event(*row) for row in raw["events"]), key=lambda e: e.ts)
    timeline = tokens._build_timeline(events, roster)
    rows = [tokens._Request(*row) for row in raw["requests"]]
    coverage = tokens.Coverage(raw["scannedAt"], raw["pendingUntil"], raw["pendingBytes"],
                               raw["historyFrom"], raw["ingestFrom"])
    counts = []
    for span in spans:
        count = tokens.Count()
        for row in rows:
            if (row.sent_ts >= span.start and timeline.at(row.sent_ts) == span.tag
                    and (span.fragment is None or span.fragment in (row.model or ""))):
                count.sent += row.sent
                count.received += row.output_tokens
        if span.start < raw["ingestFrom"]:
            start_key = tokens._hour_key(span.start)
            for key, models in raw["hours"].get(span.tag, {}).items():
                for model, (inp, read, write, out) in models.items():
                    if key >= start_key and (span.fragment is None or span.fragment in model):
                        count.sent += inp + read + write
                        count.received += out
            if span.fragment is not None and span.start < raw["modelsFrom"]:
                count.complete = False
        count.complete = count.complete and coverage.covers(span.start)
        counts.append(count)
    return counts


def test_the_ledger_and_its_lock_are_in_history_not_in_the_cache(env):
    # Claude Code deletes the transcripts behind the hourly sums, so the
    # ledger stays out of cache/, which a migration may wipe.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    ledger = _ledger(backup, config)
    history = backup / "history"
    assert (ledger.cache_path, ledger.lock_path) == (history / "tokens.json", history / ".tokens.lock")
    assert sorted(path.name for path in history.iterdir()) == [".tokens.lock", "tokens.json"]
    assert json.loads(ledger.cache_path.read_text(encoding="utf-8"))["version"] == tokens.CACHE_VERSION == 1
    assert not (backup / "cache").exists()
    # Another config home's ledger lies beside it, named by a hash of its projects/.
    profile = config.parent / "profile"
    (profile / "projects").mkdir(parents=True)
    key = tokens._file_key((profile / "projects").resolve())
    elsewhere = tokens.Ledger(backup, config_dir=profile)
    assert (elsewhere.cache_path, elsewhere.lock_path) == (
        history / f"tokens.{key}.json", history / f".tokens.{key}.lock")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_history_folder_and_the_ledger_are_readable_by_this_user_only(env):
    # Under a umask that leaves new files readable by others, as the lock
    # would create the folder if it came first.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    umask = os.umask(0o022)
    try:
        ledger = _ledger(backup, config)
    finally:
        os.umask(umask)
    assert stat.S_IMODE(ledger.cache_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(ledger.cache_path.stat().st_mode) == 0o600
    # A folder another program opened up is narrowed again by the next refresh.
    ledger.cache_path.parent.chmod(0o755)
    _ledger(backup, config)
    assert stat.S_IMODE(ledger.cache_path.parent.stat().st_mode) == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_first_refresh_cancelled_before_its_save_leaves_the_history_folder_private(env):
    # No save narrows the folder then, and the lock is all it holds.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    cancel = threading.Event()
    cancel.set()
    umask = os.umask(0o022)
    try:
        tokens.Ledger(backup, config_dir=config).refresh(ROSTER, cancel=cancel, force=True)
    finally:
        os.umask(umask)
    history = backup / "history"
    assert [path.name for path in history.iterdir()] == [tokens.LOCK_FILENAME]
    assert stat.S_IMODE(history.stat().st_mode) == 0o700


def _released_ledger(now):
    """The ledger ``cswap tokens`` of releases 1.6.0 and 1.7.0 keeps in
    ``cache/tokens_ledger.json``, with made-up ids and a request of 500
    tokens no transcript here holds."""
    row = [now - 9, now - 10, "old", "old:1", "claude-opus-5-5", "m-old", 500, 0, 0, 1]
    return {"version": 4, "files": {"0123456789abcdef": {"ino": 1, "off": 99, "n": 1, "last": "old:1"}},
            "requests": [row], "prompts": {"old:1": [now - 10, "old", "myproject"]},
            "sessions": {"old": ["made-up-account", "made-up-org", now - 10, now - 11]}}


# The lists the open audit hook adds to while a test listens (_opened_paths).
_OPEN_LISTENERS: list[list[str]] = []


def _note_open(event, args):
    """Audit hook: add the path of each file opened to every listener."""
    if event == "open" and _OPEN_LISTENERS and isinstance(args[0], (str, bytes, os.PathLike)):
        for listener in _OPEN_LISTENERS:
            listener.append(os.fsdecode(args[0]))


@functools.cache
def _install_open_hook() -> None:
    """Add :func:`_note_open` once per process; an audit hook cannot be removed."""
    sys.addaudithook(_note_open)


@contextlib.contextmanager
def _opened_paths():
    """Yield a list that, once the block has run, holds the real path of each
    file opened in it by any means: ``open``, ``Path.read_bytes``, ``os.open``."""
    _install_open_hook()
    opened: list[str] = []
    _OPEN_LISTENERS.append(opened)
    real: list[str] = []
    try:
        yield real
    finally:
        _OPEN_LISTENERS.remove(opened)
        real.extend(os.path.realpath(path) for path in opened)


def test_the_released_ledger_is_never_opened_and_stays_byte_identical(env):
    backup, config, project = env
    now = time.time()
    released = backup / "cache" / "tokens_ledger.json"
    released.parent.mkdir()
    released.write_text(json.dumps(_released_ledger(now)), encoding="utf-8")
    before = (released.read_bytes(), released.stat().st_mtime_ns)
    old = now - 20 * DAY
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1", inp=100),
                                 _user(now - 10), _reply(now - 9, "m2", inp=7)])
    with _opened_paths() as opened:
        ledger = _ledger(backup, config, clock=_clock(now))
        reloaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    # Read to the end, folded, saved and loaded back.
    assert ledger.coverage().complete and ledger._hours
    assert os.path.realpath(reloaded.cache_path) in opened
    assert os.path.realpath(released) not in opened
    [count] = reloaded.span_totals([tokens.Span(ROSTER.tags()["1"], 0.0)], ROSTER)
    assert count.sent == 107
    assert (released.read_bytes(), released.stat().st_mtime_ns) == before


def _hours_ledger(now):
    """A ledger with account events and hourly sums: a request of 5,000
    tokens and an hourly sum of 7,000 that no transcript here holds."""
    hour = tokens._hour_key(now - 20 * DAY)
    return {"version": 3, "scannedAt": now - 60, "ingestFrom": tokens._floor_hour(now - 8 * DAY),
            "historyFrom": tokens._floor_hour(now - 40 * DAY), "pendingUntil": None, "pendingBytes": 0,
            "files": {}, "prompts": {}, "events": [], "hours": {ROSTER.tags()["1"]: {hour: [7000, 7]}},
            "requests": [[now - 9, now - 10, "gone", None, "claude-opus-5-5", "m-gone", 5000, 0, 0, 1]]}


@pytest.mark.parametrize("held", [_released_ledger, _hours_ledger], ids=["released", "events-and-hours"])
def test_a_first_run_builds_the_ledger_from_the_transcripts_alone(env, monkeypatch, held):
    # Without history/tokens.json, the runs read the transcripts within their
    # budget, each going on where the last one stopped, back to Claude Code's
    # cleanup line. cache/tokens_ledger.json is not read, whatever it holds.
    backup, config, project = env
    now = time.time()
    released = backup / "cache" / "tokens_ledger.json"
    released.parent.mkdir()
    released.write_text(json.dumps(held(now)), encoding="utf-8")
    before = released.read_bytes()
    stale = now - 35 * DAY
    _write(project / "stale.jsonl", [_user(stale), _reply(stale + 1, "m-stale", inp=100)])
    os.utime(project / "stale.jsonl", (stale + 1, stale + 1))
    records = []
    for i in range(20):
        at = now - 20 * DAY + i * DAY
        records += [_user(at, f"p{i}"), _reply(at + 1, f"m{i}", inp=i + 1)]
    _write(project / "s.jsonl", records)
    monkeypatch.setattr(tokens, "READ_CHUNK", 400)
    monkeypatch.setattr(tokens, "MIN_SCAN_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_S", 0.0)
    monkeypatch.setattr(tokens, "SAVE_RESERVE_PER_REQUEST_S", 0.0)
    _ticking_monotonic(monkeypatch)
    first = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert (first._requests, first._hours, first.coverage().scanned_at) == ([], {}, None)
    first.refresh(ROSTER, deadline=tokens.time.monotonic() + 5, force=True)
    assert not first.coverage().complete
    for _ in range(100):
        ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))  # the next command
        ledger.refresh(ROSTER, deadline=tokens.time.monotonic() + 5, force=True)
        if ledger.coverage().complete:
            break
    coverage = ledger.coverage()
    assert coverage.complete and coverage.history_from == tokens._floor_hour(now - 30 * DAY)
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], 0.0)], ROSTER)
    assert count.sent == sum(range(1, 21))
    assert released.read_bytes() == before


def test_an_unreadable_ledger_file_is_set_aside_and_the_ledger_built_again(env, caplog):
    # Its bytes stay for whoever can read them.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    own.write_text("not json", encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    [aside] = (backup / "history").glob(tokens.CACHE_FILENAME + ".unusable-*")
    assert aside.read_text(encoding="utf-8") == "not json" and not own.exists()
    assert ledger._requests == [] and "moved aside" in caplog.text
    ledger.refresh(ROSTER, force=True)
    assert [r.sent for r in ledger._requests] == [42]
    assert json.loads(own.read_text(encoding="utf-8"))["version"] == tokens.CACHE_VERSION


def test_a_ledger_of_a_later_build_is_neither_read_nor_replaced(env, caplog):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    own = backup / "history" / tokens.CACHE_FILENAME
    own.parent.mkdir()
    later = json.dumps({"version": tokens.CACHE_VERSION + 1, "hours": {"t": {"2026-01-01T00": 1}}})
    own.write_text(later, encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert not ledger.refresh(ROSTER, force=True)
    assert not ledger._save_cache()
    assert own.read_text(encoding="utf-8") == later
    assert "written by a later build" in caplog.text


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_an_unreadable_own_file_that_cannot_be_moved_is_left_alone(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    history = backup / "history"
    history.mkdir()
    own = history / tokens.CACHE_FILENAME
    own.write_text("not json", encoding="utf-8")
    history.chmod(0o500)
    try:
        ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
        assert not ledger.refresh(ROSTER, force=True)
        assert own.read_text(encoding="utf-8") == "not json"
    finally:
        history.chmod(0o700)


def test_folded_hours_keep_each_model_and_its_four_counts(env):
    backup, config, project = env
    now = time.time()
    at = tokens._floor_hour(now - 10 * DAY) + 60
    _write(project / "s.jsonl", [
        _user(at), _reply(at + 1, "m1", inp=1, cache_read=20, cache_write=300, out=4000),
        _tool_result(at + 2), _reply(at + 3, "m2", inp=5, cache_read=6, cache_write=7, out=8,
                                     model="claude-fable-5-1"),
        _tool_result(at + 4), _reply(at + 5, "m3", inp=1, cache_read=1, cache_write=1, out=1,
                                     model="claude-fable-5-1"),
    ])
    ledger = _ledger(backup, config, clock=_clock(now))
    tag = ROSTER.tags()["1"]
    assert ledger._hours == {tag: {tokens._hour_key(at): {
        "claude-opus-5-5": [1, 20, 300, 4000], "claude-fable-5-1": [6, 7, 8, 9]}}}
    fable, every = ledger.span_totals([tokens.Span(tag, at - 3600, "fable"), tokens.Span(tag, at - 3600)], ROSTER)
    assert (fable.sent, fable.received, fable.complete) == (21, 9, True)
    assert (every.sent, every.received, every.complete) == (342, 4009, True)


def test_an_hourly_sum_on_the_end_hour_belongs_to_the_next_span(env):
    backup, config, project = env
    now = float(int(time.time()))
    hour = tokens._floor_hour(now - 20 * DAY)
    _write(project / "s.jsonl", [
        _user(hour - 60), _reply(hour - 59, "m1", inp=1, out=1),
        _user(hour), _reply(hour + 1, "m2", inp=20, out=2),
        _user(hour + 60), _reply(hour + 61, "m3", inp=300, out=3),
    ])
    ledger = _ledger(backup, config, clock=_clock(now))
    tag = ROSTER.tags()["1"]
    assert sorted(ledger._hours[tag]) == [tokens._hour_key(hour - 3600), tokens._hour_key(hour)]
    counts = ledger.span_totals([
        tokens.Span(tag, hour - 3600, end=hour), tokens.Span(tag, hour), tokens.Span(tag, hour - 3600),
        # An end inside a folded hour leaves that hour to the span that starts there.
        tokens.Span(tag, hour - 3600, end=hour + 1800), tokens.Span(tag, hour + 1800),
        # So does an end in the hour that holds the start, and an empty span sums nothing.
        tokens.Span(tag, hour + 600, end=hour + 1800), tokens.Span(tag, hour + 1800, end=hour - 1800),
    ], ROSTER)
    assert [(c.sent, c.received, c.complete) for c in counts] == [
        (1, 1, True), (320, 5, True), (321, 6, True), (1, 1, True), (320, 5, True), (0, 0, True), (0, 0, True),
    ]


def test_hours_before_the_model_start_count_in_totals_and_leave_model_sums_incomplete(env):
    # An hour of no known model, as a ledger built elsewhere can hold before
    # its model start.
    backup, config, project = env
    now = time.time()
    at = now - 3 * DAY
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1", inp=10, model="claude-fable-5-1")])
    ingest = _ledger(backup, config, clock=_clock(now)).coverage().ingest_from
    tag = ROSTER.tags()["1"]
    _with_hours(backup, {tag: {tokens._hour_key(ingest - 2 * 3600): {"?": [1000, 0, 0, 1]}}},
                history_from=ingest - DAY, models_from=ingest)
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    every, fable, later = ledger.span_totals([
        tokens.Span(tag, ingest - DAY), tokens.Span(tag, ingest - DAY, "fable"), tokens.Span(tag, ingest, "fable"),
    ], ROSTER)
    assert (every.sent, every.complete) == (1010, True)
    assert (fable.sent, fable.complete) == (10, False)
    assert (later.sent, later.complete) == (10, True)


def test_a_first_build_keeps_every_hour_by_model(env):
    backup, config, project = env
    now = time.time()
    at = now - 20 * DAY
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1", inp=10, model="claude-fable-5-1")])
    ledger = _ledger(backup, config, clock=_clock(now))
    coverage = ledger.coverage()
    assert coverage.models_from == coverage.history_from
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], coverage.history_from, "fable")], ROSTER)
    assert (count.sent, count.complete) == (10, True)


def test_the_ledger_file_keeps_no_unsplit_hours_and_a_load_reads_none(env):
    # Hourly sums are kept per model only; an "unsplit" key in the file,
    # sums of sent and received with no model, counts nowhere.
    backup, config, project = env
    now = time.time()
    at = now - 20 * DAY
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1", inp=10)])
    ledger = _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    assert "unsplit" not in raw and raw["hours"]
    tag = ROSTER.tags()["1"]
    raw["unsplit"] = {tag: {tokens._hour_key(now - 25 * DAY): [5000, 5]}}
    own.write_text(json.dumps(raw), encoding="utf-8")
    loaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert loaded.span_totals([tokens.Span(tag, 0.0)], ROSTER) == [tokens.Count(10, 5, False)]
    assert loaded.coverage() == ledger.coverage()


def test_a_first_fold_of_weeks_of_rows_keeps_every_figure(env, monkeypatch):
    # A ledger that kept raw rows for 45 days, with hours of no known model
    # before them, folds every row older than eight days at once. No span the
    # views ask for may change. 600 requests.
    backup, config, project = env
    now = time.time()
    monkeypatch.setattr(tokens, "RETENTION_S", 45 * DAY)
    records, switches = [], []
    for i in range(600):
        at = now - 30 * DAY + i * 72 * 60
        model = "claude-fable-5-1" if i % 3 == 0 else "claude-opus-5-5"
        records += [_user(at, f"p{i}"), _reply(at + 1, f"m{i}", inp=10 + i, cache_read=i, out=1 + i % 7,
                                                model=model)]
        if i % 40 == 0:
            switches.append((at - 30, str(1 + (i // 40) % 3), str(1 + (i // 40 + 1) % 3)))
    assert len(records) == 1200
    _write(project / "s.jsonl", records)
    _log_switches(backup, *switches)
    built = _ledger(backup, config, clock=_clock(now))
    ingest = built.coverage().ingest_from
    tags = ROSTER.tags()
    no_model = {"?": [20000, 0, 0, 20]}
    hours = {tags["1"]: {tokens._hour_key(ingest - 30 * 3600): no_model},
             tags["2"]: {tokens._hour_key(ingest - 2 * DAY): no_model, tokens._hour_key(ingest - 3600): no_model}}
    raw = _with_hours(backup, hours, history_from=ingest - 3 * DAY, models_from=ingest)
    monkeypatch.setattr(tokens, "RETENTION_S", 8 * DAY)
    starts = [0.0, raw["historyFrom"], tokens._floor_hour(now - 31 * DAY), tokens._floor_hour(now - 20 * DAY),
              now - 7 * DAY, now - 5 * 3600,
              ingest - 30 * 3600, ingest - 2 * DAY + 1800]  # at an hour of no model, and inside one
    spans = [tokens.Span(tag, start, fragment) for tag in tags.values() for start in starts
             for fragment in (None, "fable")]
    expected = _saved_counts(raw, spans, ROSTER)

    loaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert loaded.span_totals(spans, ROSTER) == expected
    loaded.refresh(ROSTER, force=True)  # folds at eight days
    coverage = loaded.coverage()
    assert coverage.ingest_from == tokens._floor_hour(now - 8 * DAY)
    assert (coverage.history_from, coverage.models_from) == (raw["historyFrom"], ingest)
    assert loaded.span_totals(spans, ROSTER) == expected
    reloaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert reloaded.span_totals(spans, ROSTER) == expected
    total = sum(c.sent for c in reloaded.span_totals([tokens.Span(t, 0.0) for t in tags.values()], ROSTER))
    assert total == sum(tokens._Request(*row).sent for row in raw["requests"]) + 60000
    unknown = [key for cells in reloaded._hours.values() for key, models in cells.items() if "?" in models]
    by_model = [key for cells in reloaded._hours.values() for key, models in cells.items() if "?" not in models]
    assert max(unknown) < tokens._hour_key(ingest) <= min(by_model)
    # Each 5-hour window holds every request of its account sent inside it.
    credited = _credited_rows(raw, ROSTER)
    assert reloaded._windows and reloaded._windows == loaded._windows
    for tag, windows in reloaded._windows.items():
        assert all(a.end <= b.start for a, b in zip(windows, windows[1:]))
        assert windows[0].start >= ingest
        for window in windows:
            recount = {}
            for row_tag, row in credited:
                if row_tag == tag and window.start <= row.sent_ts < window.end:
                    tokens._add_request(recount, row)
            assert window.models == recount


def test_damaged_hours_are_dropped_on_load_and_leave_the_figures_before_them_incomplete(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    raw["hours"] = {"t": {"2026-11-20T10": {"claude-opus-5-5": [1, 2, 3, 4], "bad": [1, 2]}, "x": 5}}
    own.write_text(json.dumps(raw), encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert ledger._hours == {"t": {"2026-11-20T10": {"claude-opus-5-5": [1, 2, 3, 4]}}}
    assert ledger.coverage().history_from == own.stat().st_mtime
    assert ledger.coverage().models_from >= ledger.coverage().history_from


@pytest.mark.parametrize("damage", [
    {"hours": {"T": {"2026-11-20T10": {"claude-opus-5-5": [1, 2, 3, 4], "bad": [1, 2]}}}},
    {"hours": {"T": {"2026-13-01T00": {"claude-opus-5-5": [1, 2, 3, 4]}}}},
    {"hours": [1]},
    {"hours": {"T": {"2026-11-20T10": [1, 2, 3, 4]}}},
    {"hours": {"T": 5}},
], ids=["model", "hour-key", "hours-list", "model-cells", "tag"])
def test_each_lost_sum_on_its_own_moves_the_history_start(env, damage):
    # A sum exists nowhere else: losing any one of them marks the figures
    # before the file's last save as lower bounds.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now))
    tag = ROSTER.tags()["1"]
    damage = json.loads(json.dumps(damage).replace('"T"', json.dumps(tag)))
    saved_at = now - 2 * DAY
    path = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.update(damage)
    path.write_text(json.dumps(raw), encoding="utf-8")
    os.utime(path, (saved_at, saved_at))
    assert tokens.Ledger(backup, config_dir=config, clock=_clock(now)).coverage().history_from == saved_at


def test_the_model_start_moves_with_the_history_start(env):
    # No hour before the history start can count by model.
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now))
    later = now + 31 * DAY  # a pause longer than Claude Code's cleanup period
    coverage = _ledger(backup, config, clock=_clock(later)).coverage()
    assert coverage.models_from == coverage.history_from == tokens._floor_hour(later - 30 * DAY)
    # A model start the file names is kept, no earlier than the history start.
    own = backup / "history" / tokens.CACHE_FILENAME
    start = coverage.history_from
    for named, kept in ((start - DAY, start), (start + DAY, start + DAY), (None, start)):
        raw = json.loads(own.read_text(encoding="utf-8"))
        raw["modelsFrom"] = named
        own.write_text(json.dumps(raw), encoding="utf-8")
        assert tokens.Ledger(backup, config_dir=config, clock=_clock(later)).coverage().models_from == kept


def test_a_forgotten_scan_state_takes_the_model_start_to_the_last_save_with_the_history_start(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    raw.update(modelsFrom=now - 3600, scannedAt="damaged")
    own.write_text(json.dumps(raw), encoding="utf-8")
    os.utime(own, (now - 10 * DAY, now - 10 * DAY))
    coverage = _ledger(backup, config, clock=_clock(now)).coverage()
    assert coverage.history_from == coverage.models_from == now - 10 * DAY



def test_a_forgotten_scan_state_reads_nothing_twice_and_marks_the_sums_it_cannot_place(env):
    # A request folded into the hourly sums, its transcript no longer listed:
    # with the scan state forgotten, a fresh read must neither count it again
    # nor call the figures before the last save complete.
    backup, config, project = env
    now = time.time()
    old = now - 10 * DAY
    path = project / "s.jsonl"
    _write(path, [_user(old), _reply(old + 1, "m1", inp=1000)])
    os.utime(path, (old + 1, old + 1))
    _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    raw.update(files={}, requests=[], scannedAt="damaged")
    own.write_text(json.dumps(raw), encoding="utf-8")
    ledger = _ledger(backup, config, clock=_clock(now))
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], now - 20 * DAY)], ROSTER)
    assert (count.sent, count.complete) == (1000, False)


def test_a_dropped_row_before_the_first_walk_still_moves_the_history_start(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    raw.update(historyFrom=None, requests=raw["requests"] + [["damaged"]])
    own.write_text(json.dumps(raw), encoding="utf-8")
    os.utime(own, (now - 3600, now - 3600))
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger.coverage().history_from == now - 3600


def test_a_scan_state_time_past_any_date_is_forgotten_like_a_damaged_one(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    raw.update(scannedAt=1e20)
    own.write_text(json.dumps(raw), encoding="utf-8")
    loaded = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert loaded.coverage().scanned_at is None
    loaded.refresh(ROSTER)
    assert loaded.coverage().scanned_at == now


def test_requests_are_kept_one_by_one_for_eight_days(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 9 * DAY), _reply(now - 9 * DAY + 1, "m1"),
                                 _user(now - 7 * DAY), _reply(now - 7 * DAY + 1, "m2")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert tokens.RETENTION_S == 8 * DAY
    assert [r.msg_id for r in ledger._requests] == ["m2"]


# -- Every window of an account in one pass (Ledger.history) -------------------


def _recount(requests, cells, ingest_from, span):
    """Sum a history over ``span`` one entry at a time, by span_totals' rule."""
    sums = [0, 0, 0, 0]
    entries = [(r.sent_ts, r.model or "", r.input_tokens, r.cache_read, r.cache_write, r.output_tokens)
               for r in requests if span.start <= r.sent_ts < span.end]
    if span.start < ingest_from:
        entries += [cell for cell in cells
                    if tokens._floor_hour(span.start) <= cell[0] < tokens._floor_hour(span.end)]
    for _at, model, inp, read, write, out in entries:
        if span.fragment is None or span.fragment in model:
            sums[0] += inp + read + write
            sums[1] += out
            sums[2] += read
            sums[3] += write
    return tuple(sums)


@pytest.mark.parametrize("zone", [None, KOLKATA], indirect=True, ids=["utc", "kolkata"])
def test_the_history_sums_what_span_totals_sums_with_a_cswap_run_session_pinned(env, zone):
    # 20 days of seeded requests: default-login sessions that the switch log
    # credits to slots 1 and 3, and a `cswap run 2` session and its resume
    # five days ago, which copies it up to then and goes on beside it, both
    # credited to account 2 by their owner record. The fold at eight days
    # puts the older ones into hourly sums. A TokenIndex over each account's
    # history sums what span_totals sums, so a graph and the list credit
    # every request alike.
    backup, config, project = env
    # A fixed clock off the whole hour, so the seed decides every time.
    now = _when(2026, 12, 20, 8, 40, 17)
    rng = random.Random(23)
    roster = _with_logins()
    tags = roster.tags()
    two = tags["2"]
    models = ("claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-4-5")

    def prompts(count, first, last, name):
        records = []
        for i, at in enumerate(sorted(rng.uniform(first, last) for _ in range(count))):
            usage = dict(inp=rng.randrange(1, 2000), cache_read=rng.randrange(20000),
                         cache_write=rng.randrange(3000), out=rng.randrange(1, 500), model=rng.choice(models))
            records += [_user(at, f"{name}{i}"), _reply(at + 1, f"{name}-{i}", **usage)]
        return records

    early = [_owner("acct-2"), *prompts(110, now - 19 * DAY, now - 5 * DAY, "r")]
    files = {f"default{n}": prompts(200, now - 20 * DAY, now - 60, f"d{n}") for n in range(3)}
    files["run"] = early + prompts(40, now - 5 * DAY + 300, now - 60, "s")
    files["resume"] = early + prompts(30, now - 5 * DAY + 600, now - 60, "x")
    switches = [(now - 20 * DAY + k * 37 * 3600 + 0.5, *(("3", "1") if k % 2 else ("1", "3")))
                for k in range(13)]
    assert sum(len(json.dumps(r, separators=(",", ":"))) + 1 for records in files.values() for r in records) < 1_000_000
    _log_switches(backup, *switches)
    for name, records in files.items():
        _write(project / f"{name}.jsonl", records)
        os.utime(project / f"{name}.jsonl", (now - 30, now - 30))
    _ledger(backup, config, roster, clock=_clock(now))
    # Sums per model from later on than the history start.
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    raw["modelsFrom"] = now - 15 * DAY
    own.write_text(json.dumps(raw), encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    coverage = ledger.coverage()
    assert ledger._requests and ledger._hours and ledger._copies
    assert coverage.models_from == now - 15 * DAY > coverage.history_from

    history = ledger.history(roster, tags.values())
    assert sum(len(requests) for requests, _cells in history.values()) == len(ledger._requests)
    # The run session pays with account 2, which the switch log never made live.
    timeline = ledger._timeline(roster)
    assert len(history[two][0]) > 50 and all(timeline.at(r.sent_ts) != two for r in history[two][0])
    assert history[two][1]

    points = [now - 32 * DAY + rng.random() * 33 * DAY for _ in range(60)]
    points += [coverage.ingest_from, coverage.history_from, coverage.models_from, now]
    spans = []
    for _ in range(160):
        start, end = sorted(rng.sample(points, 2))
        spans += [tokens.Span(tag, start, rng.choice((None, "fable", "opus")), end) for tag in tags.values()]
    indexes = {tag: token_series.TokenIndex(requests, cells, coverage.ingest_from)
               for tag, (requests, cells) in history.items()}
    counts = ledger.span_totals(spans, roster)
    assert sum(count.sent > 0 for count in counts) > 240
    for span, count in zip(spans, counts):
        sums = indexes[span.tag].window(span.start, span.end, span.fragment)
        assert sums[:2] == (count.sent, count.received), span
        assert sums == _recount(*history[span.tag], coverage.ingest_from, span), span
        assert token_series.complete(span.start, span.end, coverage, span.fragment) == count.complete, span

    # With a transcript written two days ago still unread, a span that ended
    # by the fold line stays complete, as nothing sent before it is read.
    ledger._pending_until = now - 2 * DAY
    coverage = ledger.coverage()
    for span, count in zip(spans, ledger.span_totals(spans, roster)):
        expected = count.complete
        if span.end <= coverage.ingest_from:
            expected = span.start >= coverage.history_from and (
                span.fragment is None or span.start >= coverage.models_from)
        assert token_series.complete(span.start, span.end, coverage, span.fragment) == expected, span


def test_the_history_holds_the_requests_by_send_time_and_the_hourly_sums_by_hour(env):
    backup, config, project = env
    now = float(int(time.time()))
    one = ROSTER.tags()["1"]
    _write(project / "s.jsonl", [
        _user(now - 9 * DAY), _reply(now - 9 * DAY + 1, "m1", inp=10, cache_read=20, cache_write=30, out=40),
        _user(now - 10 * DAY), _reply(now - 10 * DAY + 1, "m2", inp=1, cache_read=2, cache_write=3, out=4,
                                      model="claude-fable-5-1"),
        _user(now - 60), _reply(now - 59, "m3"), _user(now - 120), _reply(now - 119, "m4"),
    ])
    ledger = _ledger(backup, config, clock=_clock(now))
    saved = _files_as_they_are(backup)
    history = ledger.history(ROSTER, [one, ROSTER.tags()["2"]])
    requests, cells = history[one]
    assert [r.msg_id for r in requests] == ["m4", "m3"]
    assert cells == [(tokens._floor_hour(now - 10 * DAY), "claude-fable-5-1", 1, 2, 3, 4),
                     (tokens._floor_hour(now - 9 * DAY), "claude-opus-5-5", 10, 20, 30, 40)]
    assert history[ROSTER.tags()["2"]] == ([], [])
    assert set(history) == {one, ROSTER.tags()["2"]}
    assert ledger.history(ROSTER, []) == {}
    # Reading the history writes nothing.
    assert _files_as_they_are(backup) == saved


def _files_as_they_are(root):
    """Each file under ``root`` with its inode and modification time."""
    return {path: (path.stat().st_ino, path.stat().st_mtime_ns) for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("zone", [None, KOLKATA], indirect=True, ids=["utc", "kolkata"])
def test_an_hour_key_reads_back_as_the_hour_it_names(zone):
    start = _when(2027, 12, 31, 20)
    for hour in range(0, 2 * 366 * 24, 7):
        ts = start + hour * 3600 + 1799.5
        assert tokens._hour_start(tokens._hour_key(ts)) == tokens._floor_hour(ts)
    assert tokens._hour_start("2028-02-29T05") == _when(2028, 2, 29, 5)
    assert tokens._hour_start("2026-02-30T05") == _when(2026, 2, 28, 23, 30)


def test_a_damaged_hour_key_sums_in_the_history_as_span_totals_sums_it(env):
    # The load checks a key's shape only, and span_totals compares keys as
    # text: February 30 counts in a span that holds February's last hour.
    backup, config, project = env
    now = float(int(time.time()))
    _write(project / "s.jsonl", [_user(now - 60), _reply(now - 59, "m1")])
    _ledger(backup, config, clock=_clock(now))
    one = ROSTER.tags()["1"]
    keys = ("2026-02-28T22", "2026-02-28T23", "2026-02-30T05", "2025-02-29T05", "2026-03-01T00", "0000-01-01T00")
    _with_hours(backup, {one: {key: {"claude-opus-5-5": [10**n, 0, 0, n]} for n, key in enumerate(keys)}})
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    requests, cells = ledger.history(ROSTER, [one])[one]
    assert [(cell[0], cell[2]) for cell in cells] == [
        (_when(2025, 2, 28, 23, 30), 1000), (_when(2026, 2, 28, 22), 1), (_when(2026, 2, 28, 23), 10),
        (_when(2026, 2, 28, 23, 30), 100), (_when(2026, 3, 1), 10000)]
    index = token_series.TokenIndex(requests, cells, ledger.coverage().ingest_from)
    edges = [_when(2025, 2, 28, 23), _when(2025, 3, 1), _when(2026, 2, 28, 22, 30), _when(2026, 2, 28, 23),
             _when(2026, 2, 28, 23, 59), _when(2026, 3, 1), _when(2026, 3, 1, 0, 30), _when(2026, 3, 2)]
    spans = [tokens.Span(one, start, None, end) for start, end in itertools.combinations(edges, 2)]
    counts = ledger.span_totals(spans, ROSTER)
    assert {count.sent for count in counts} >= {1, 110, 1000, 10000}
    for span, count in zip(spans, counts):
        assert index.window(span.start, span.end)[:2] == (count.sent, count.received), span


# -- Past 5-hour windows --------------------------------------------------------

H = 3600
X = 1_797_000_000 // 600 * 600  # on the ten-minute grid


def _row(ts, inp=1, model="claude-opus-5-5", out=1):
    return tokens._Request(ts, ts, "s", None, model, None, inp, 0, 0, out)


def _shape(windows, at=X):
    """Each window as (start, end, source, rule_start), relative to ``at``."""
    return [(w.start - at, w.end - at, w.source, None if w.rule_start is None else w.rule_start - at)
            for w in windows]


def test_a_window_opens_at_the_ten_minute_floor_of_the_first_request_and_chains():
    rows = [_row(X + 180), _row(X + 4 * H, inp=2, model="claude-fable-5-1"),
            _row(X + 5 * H + 60, inp=4), _row(X + 11 * H, inp=8)]
    windows = tokens._five_hour_windows(rows, [], None, True, X + 24 * H)
    assert _shape(windows) == [(0, 5 * H, "rebuilt", None), (5 * H, 10 * H, "rebuilt", None),
                               (11 * H, 16 * H, "rebuilt", None)]
    assert windows[0].models == {"claude-opus-5-5": [1, 0, 0, 1], "claude-fable-5-1": [2, 0, 0, 1]}
    assert [w.models for w in windows[1:]] == [{"claude-opus-5-5": [4, 0, 0, 1]},
                                              {"claude-opus-5-5": [8, 0, 0, 1]}]
    # A window that opens at or after the fold line waits for a later fold.
    assert _shape(tokens._five_hour_windows(rows, [], None, True, X + 5 * H)) == [(0, 5 * H, "rebuilt", None)]
    # Chained to the window stored before, it opens no earlier than that one reset.
    [chained] = tokens._five_hour_windows([_row(X + 400)], [], X + 300, False, X + 24 * H)
    assert (chained.start, chained.end) == (X + 300, X + 300 + 5 * H)


def test_an_observed_window_replaces_an_overlapping_rebuilt_one():
    rows = [_row(X + 180), _row(X + 2 * H + 700, inp=2), _row(X + 3 * H, inp=4)]
    windows = tokens._five_hour_windows(rows, [X + 7 * H + 0.4], None, True, X + 24 * H)
    # The first request would have opened a window the observed one overlaps,
    # so it belongs to none.
    assert _shape(windows) == [(2 * H, 7 * H, "observed", 2 * H + 600)]
    assert windows[0].models == {"claude-opus-5-5": [6, 0, 0, 2]}


def test_an_observed_window_with_no_request_from_here_is_stored_empty():
    assert tokens._five_hour_windows([], [X + 5 * H], None, False, X + 24 * H) == [
        tokens._Window(X, X + 5 * H, "observed", None, {})]


def test_an_observed_window_that_overlaps_the_one_before_is_skipped():
    # Two readings of one window a second apart, and one that overlaps the
    # window stored before.
    assert _shape(tokens._five_hour_windows([], [X + 5 * H, X + 5 * H + 1], None, False, X + 24 * H)) == [
        (0, 5 * H, "observed", None)]
    assert tokens._five_hour_windows([], [X + 5 * H], X + H, False, X + 24 * H) == []


def test_windows_that_meet_end_to_start_keep_their_requests_and_sources():
    # A rebuilt window ending where an observed one starts.
    assert _shape(tokens._five_hour_windows([_row(X + 60)], [X + 10 * H], None, True, X + 24 * H)) == [
        (0, 5 * H, "rebuilt", None), (5 * H, 10 * H, "observed", None)]
    # Two observed windows, end to start.
    assert _shape(tokens._five_hour_windows([], [X + 5 * H, X + 10 * H], None, False, X + 24 * H)) == [
        (0, 5 * H, "observed", None), (5 * H, 10 * H, "observed", None)]
    # An observed window that starts where the stored one reset.
    assert _shape(tokens._five_hour_windows([], [X + 10 * H], X + 5 * H, False, X + 24 * H)) == [
        (5 * H, 10 * H, "observed", None)]


def test_a_request_sent_on_the_fold_line_is_counted_once(env):
    backup, config, project = env
    now = time.time()
    line = tokens._floor_hour(now - 8 * DAY)
    _write(project / "s.jsonl", [_user(line), _reply(line + 1, "m1", inp=42)])
    ledger = _ledger(backup, config, clock=_clock(now))
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], 0.0)], ROSTER)
    assert count.sent == 42
    assert [r.msg_id for r in ledger._requests] == ["m1"]  # not older than the line: kept one by one


def test_closed_spans_equal_a_recount_and_add_up_to_the_open_span(env):
    # 240 seeded requests over 50 days (about 100 kB) under a 60-day cleanup:
    # folded hours, some of no known model, and raw rows, on three accounts. At
    # whole-hour bounds a recount of the requests splits exactly where the
    # hourly sums do.
    backup, config, project = env
    (config / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 60}))
    now = float(int(time.time()))
    rng = random.Random(14)
    tags = ROSTER.tags()
    first, second = now - 31 * DAY + 1234, now - 3 * DAY + 567
    _log_switches(backup, (first, "1", "2"), (second, "2", "3"))
    requests, records = [], []
    for i, offset in enumerate(sorted(rng.sample(range(0, 50 * DAY, 3), 240))):
        sent = now - 50 * DAY + offset
        tag = tags["1" if sent < first else "2" if sent < second else "3"]
        model = rng.choice(["claude-opus-5-5", "claude-fable-5-1"])
        inp, read, write, out = (rng.randrange(1, 1000), rng.randrange(5000), rng.randrange(500),
                                 rng.randrange(1, 300))
        requests.append((sent, tag, model, inp + read + write, out))
        records += [_user(sent, f"p{i}"), _reply(sent + 1, f"m{i}", inp=inp, cache_read=read,
                                                 cache_write=write, out=out, model=model)]
    assert sum(len(json.dumps(r, separators=(",", ":"))) + 1 for r in records) < 200_000
    ingest, split = tokens._floor_hour(now - tokens.RETENTION_S), tokens._floor_hour(now - 40 * DAY)
    bounds = sorted({ingest, split} | {tokens._floor_hour(now - rng.randrange(52 * DAY)) for _ in range(21)})
    pairs = list(itertools.combinations(bounds, 2))
    assert len(pairs) <= 300
    _write(project / "s.jsonl", records)
    built = _ledger(backup, config, clock=_clock(now))
    assert built.coverage().ingest_from == ingest and built._requests and built._hours
    # Slot 1's hours before the split keep only sent and received, as cells
    # of no known model, before a model start at the split.
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    cells = raw["hours"][tags["1"]]
    for key in [key for key in cells if key < tokens._hour_key(split)]:
        models = cells[key].values()
        cells[key] = {"?": [sum(m[0] + m[1] + m[2] for m in models), 0, 0, sum(m[3] for m in models)]}
    raw.update(modelsFrom=split)
    own.write_text(json.dumps(raw), encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert ledger.coverage().models_from == split

    def recount(span):
        """Sum the generated requests inside ``span``; an hour of no known model matches no filter."""
        sums = [0, 0]
        for sent, tag, model, size, out in requests:
            if tag != span.tag or sent < span.start or (span.end is not None and sent >= span.end):
                continue
            no_model = tag == tags["1"] and sent < split
            if span.fragment is not None and (no_model or span.fragment not in model):
                continue
            sums[0] += size
            sums[1] += out
        return tuple(sums)

    keys = [(tag, fragment) for tag in tags.values() for fragment in (None, "fable")]
    spans = [tokens.Span(tag, start, fragment, end) for start, end in [*pairs, *((b, None) for b in bounds)]
             for tag, fragment in keys]
    got = {}
    for span, count in zip(spans, ledger.span_totals(spans, ROSTER)):
        assert (count.sent, count.received) == recount(span), span
        assert count.complete == (span.fragment is None or span.start >= split), span
        got[span] = (count.sent, count.received)
    for a, b in pairs:
        for tag, fragment in keys:
            closed, rest = got[tokens.Span(tag, a, fragment, b)], got[tokens.Span(tag, b, fragment)]
            assert (closed[0] + rest[0], closed[1] + rest[1]) == got[tokens.Span(tag, a, fragment)]


def test_no_window_is_stored_until_five_quiet_hours_are_known():
    rows = [_row(X + 60), _row(X + 2 * H), _row(X + 7 * H + 60)]
    assert _shape(tokens._five_hour_windows(rows, [], None, False, X + 24 * H)) == [
        (7 * H, 12 * H, "rebuilt", None)]


def test_windows_are_stored_once_at_the_fold_and_completed_across_the_line(env):
    backup, config, project = env
    now = time.time()
    line = tokens._floor_hour(now - 8 * DAY)
    _write(project / "s.jsonl", [
        _user(line - 2 * H + 180), _reply(line - 2 * H + 181, "m1", inp=1),
        _tool_result(line + H), _reply(line + H + 1, "m2", inp=2),
        _user(line + 4 * H), _reply(line + 4 * H + 1, "m3", inp=4),
    ])
    tag = ROSTER.tags()["1"]

    def windows(at):
        ledger = _ledger(backup, config, clock=_clock(at))
        return [(w.start - line, w.end - line, w.source, w.models) for w in ledger._windows.get(tag, [])]

    first = (-2 * H, 3 * H, "rebuilt", {"claude-opus-5-5": [3, 0, 0, 10]})
    assert windows(now) == [first]
    second = (4 * H, 9 * H, "rebuilt", {"claude-opus-5-5": [4, 0, 0, 5]})
    assert windows(now + 5 * H) == [first, second]
    assert windows(now + 6 * H) == [first, second]  # a later fold stores nothing twice


def test_two_folds_of_a_fixed_history_save_these_windows_byte_for_byte(env):
    # Read at X and two days later: rebuilt windows that wait for five quiet
    # hours, chain and cross a fold line; observed ones with a request, without
    # one, and one that leaves a request in no window; a reading only; no account;
    # a request sent as a stored window resets; and the requests read out of order.
    backup, config, project = env
    first, second = float(X), float(X + 2 * DAY)
    history = int(tokens._floor_hour(first - 30 * DAY))
    line, next_line = int(tokens._floor_hour(first - 8 * DAY)), int(tokens._floor_hour(second - 8 * DAY))
    _log_switches(backup, (X - 16 * DAY, "1", "2"), (X - 12 * DAY + 6 * H, "2", "8"),
                  (X - 10 * DAY, "8", "1"), (X - 7 * DAY - H, "1", "2"))
    opus, fable = "claude-opus-5-5", "claude-fable-5-1"
    # The later requests go in the newer transcript, which the ledger reads first.
    earlier, later = [], []
    for at, msg_id, inp, model in [
        (history + 2 * H, "a1", 10, opus), (history + 3 * H, "a2", 20, opus),
        (history + 9 * H, "a3", 30, opus), (history + 12 * H, "a4", 40, fable),
        (history + 14 * H + 60, "a5", 50, opus),
        (X - 15 * DAY + 1200, "b1", 60, opus), (X - 14 * DAY, "b2", 70, opus),
        (X - 13 * DAY + 300, "b3", 80, opus), (X - 13 * DAY + 3 * H, "b4", 90, fable),
        (X - 11 * DAY + H, "q1", 100, opus),
        (line - 2 * H + 180, "a6", 110, opus), (line + H, "a7", 120, fable),
        (line + 3 * H, "a9", 125, fable), (line + 3 * H + 120, "a8", 130, opus),
        (X - 7 * DAY + 600, "b5", 140, opus), (next_line - H, "b6", 150, fable), (next_line + 2 * H, "b7", 160, opus),
    ]:
        (earlier if at < X - 9 * DAY else later).extend(
            [_user(at), _reply(at + 1, msg_id, inp=inp, cache_read=2 * inp, out=inp // 10, model=model)])
    _write(project / "a.jsonl", earlier)
    _write(project / "b.jsonl", later)
    os.utime(project / "a.jsonl", (first - 120, first - 120))
    os.utime(project / "b.jsonl", (first - 60, first - 60))
    tags = ROSTER.tags()
    recorded = {
        tags["2"]: [X - 15 * DAY + 5 * H + 0.4, X - 13 * DAY + 7 * H, X - 12 * DAY + 5 * H, X - 7 * DAY + 5 * H],
        tags["3"]: [X - 10 * DAY + 5 * H],
        "?": [X - 11 * DAY + 5 * H],
    }

    def resets(since, until):
        """The recorded resets of the windows that start in the range, as usage_readings reads them."""
        return {tag: [end for end in ends if since <= round(end) - 5 * H < until] for tag, ends in recorded.items()}

    one = [
        [history + 9 * H, history + 14 * H, "rebuilt", None, {opus: [30, 60, 0, 3], fable: [40, 80, 0, 4]}],
        [history + 14 * H, history + 19 * H, "rebuilt", None, {opus: [50, 100, 0, 5]}],
        [line - 2 * H, line + 3 * H, "rebuilt", None, {opus: [110, 220, 0, 11], fable: [120, 240, 0, 12]}],
        [line + 3 * H, line + 8 * H, "rebuilt", None, {fable: [125, 250, 0, 12], opus: [130, 260, 0, 13]}],
    ]
    two = [
        [X - 15 * DAY, X - 15 * DAY + 5 * H, "observed", X - 15 * DAY + 1200, {opus: [60, 120, 0, 6]}],
        [X - 14 * DAY, X - 14 * DAY + 5 * H, "rebuilt", None, {opus: [70, 140, 0, 7]}],
        [X - 13 * DAY + 2 * H, X - 13 * DAY + 7 * H, "observed", X - 13 * DAY + 3 * H, {fable: [90, 180, 0, 9]}],
        [X - 12 * DAY, X - 12 * DAY + 5 * H, "observed", None, {}],
        [X - 7 * DAY, X - 7 * DAY + 5 * H, "observed", X - 7 * DAY + 600, {opus: [140, 280, 0, 14]}],
        [next_line - H, next_line + 4 * H, "rebuilt", None, {fable: [150, 300, 0, 15], opus: [160, 320, 0, 16]}],
    ]
    three = [[X - 10 * DAY, X - 10 * DAY + 5 * H, "observed", None, {}]]

    def saved(expected):
        """Check that the ledger file holds each account's windows as ``expected`` spells them."""
        text = (backup / "history" / tokens.CACHE_FILENAME).read_bytes()
        assert set(json.loads(text)["windows"]) == set(expected)
        # The order of the accounts follows a set's; each one's windows are found as saved.
        for tag, rows in expected.items():
            assert f'"{tag}":{json.dumps(rows, separators=(",", ":"))}'.encode() in text, tag

    tokens.Ledger(backup, config_dir=config, clock=_clock(first), five_hour_resets=resets).refresh(ROSTER, force=True)
    saved({tags["1"]: one[:3], tags["2"]: two[:4], tags["3"]: three})
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(second), five_hour_resets=resets)
    ledger.refresh(ROSTER, force=True)
    assert ledger.coverage().ingest_from == next_line
    saved({tags["1"]: one, tags["2"]: two, tags["3"]: three})


def _folds_around_the_line(env, sent, ends):
    """Slot 1's 5-hour windows, in times from the fold line of a read at X:
    those the fold at X stores, those five_hour_history then places, and
    those the fold two days later stores. ``sent`` are its requests and
    ``ends`` its recorded resets, in times from the same line."""
    backup, config, project = env
    first, line = float(X), int(tokens._floor_hour(X - 8 * DAY))
    _write(project / "s.jsonl", [record for i, at in enumerate(sent)
                                 for record in (_user(line + at), _reply(line + at + 1, f"m{i}"))])
    os.utime(project / "s.jsonl", (first - 60, first - 60))
    one = ROSTER.tags()["1"]

    def resets(since, until):
        """The recorded resets of the windows that start in the range, as usage_readings reads them."""
        return {one: [line + end for end in ends if since <= line + end - 5 * H < until]}

    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(first), five_hour_resets=resets)
    ledger.refresh(ROSTER, force=True)
    stored = _shape(ledger._windows[one], line)
    rows = ledger.history(ROSTER, [one])[one][0]
    placed = [(w[0] - line, w[1] - line, w[6]) for w in ledger.five_hour_history({one: rows}, {}, None, first)[one][0]]
    later = tokens.Ledger(backup, config_dir=config, clock=_clock(first + 2 * DAY), five_hour_resets=resets)
    later.refresh(ROSTER, force=True)
    return stored, placed, _shape(later._windows[one], line)


def test_a_recorded_window_that_opens_where_the_stored_ones_end_is_placed_as_recorded(env):
    # Use across the fold line with resets on the grid: the window recorded
    # after the one the first fold stores opens the moment that one resets.
    stored, placed, later = _folds_around_the_line(env, [-2 * H, 3 * H], [2 * H, 7 * H])
    assert stored == [(-3 * H, 2 * H, "observed", -2 * H)]
    assert placed == [(-3 * H, 2 * H, False), (2 * H, 7 * H, False)]
    assert later == [(-3 * H, 2 * H, "observed", -2 * H), (2 * H, 7 * H, "observed", 3 * H)]


def test_a_window_recorded_past_the_fold_line_leaves_the_request_before_it_in_no_window(env):
    # The window recorded past the line opens two hours after it, so the
    # request an hour before the line would open one that overlaps it.
    stored, placed, later = _folds_around_the_line(env, [-14 * H, -H], [-10 * H, 7 * H])
    assert stored == [(-15 * H, -10 * H, "observed", -14 * H)]
    assert placed == [(-15 * H, -10 * H, False), (2 * H, 7 * H, False)]
    assert later == [(-15 * H, -10 * H, "observed", -14 * H), (2 * H, 7 * H, "observed", None)]


def test_a_stored_window_chains_from_the_moment_it_resets_even_at_the_history_start(env):
    backup, config, _ = env
    ledger = tokens.Ledger(backup, config_dir=config)
    line = int(tokens._floor_hour(X))
    ledger._history_from = ledger._ingest_from = line
    ledger._windows = {"t": [tokens._Window(line - 5 * H, line, "rebuilt", None, {})]}

    def after(sent):
        """The windows requests ``sent`` (from the line) open after the stored one."""
        rows = [_row(line + at) for at in sent]
        return _shape(ledger._windows_after_stored("t", rows, (), float("inf"), float("inf")), line)

    # A request sent the second the stored window resets opens the next one.
    assert after([0]) == [(0, 5 * H, "rebuilt", None)]
    # Chained, a request opens a window though five quiet hours inside the
    # history are not known before it.
    assert after([600]) == [(600, 5 * H + 600, "rebuilt", None)]


def test_recorded_resets_reach_the_fold(env):
    backup, config, project = env
    now = time.time()
    line = tokens._floor_hour(now - 8 * DAY)
    at = int(line) - 3 * DAY + 1234
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1")])
    tags = ROSTER.tags()
    calls = []

    def resets(since, until):
        calls.append((since, until))
        return {tags["1"]: [at - 1000 + 5 * H], tags["2"]: [at + 4 * H], "?": [at + 5 * H]}

    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now), five_hour_resets=resets)
    ledger.refresh(ROSTER, force=True)
    assert calls == [(tokens._floor_hour(now - 30 * DAY), line + 5 * H)]
    assert _shape(ledger._windows[tags["1"]], at) == [(-1000, 5 * H - 1000, "observed", -(at % 600))]
    assert ledger._windows[tags["1"]][0].models == {"claude-opus-5-5": [10, 0, 0, 5]}
    # An account with a reading but no request from here.
    assert _shape(ledger._windows[tags["2"]], at) == [(-H, 4 * H, "observed", None)]
    assert set(ledger._windows) == {tags["1"], tags["2"]}


def test_a_reset_reader_that_fails_leaves_every_window_rebuilt(env, caplog):
    backup, config, project = env
    now = time.time()
    at = tokens._floor_hour(now - 10 * DAY) + 60
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1")])

    def broken(since, until):
        raise OSError("unreadable")

    caplog.set_level(logging.DEBUG, logger="claude-swap")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now), five_hour_resets=broken)
    ledger.refresh(ROSTER, force=True)
    [window] = ledger._windows[ROSTER.tags()["1"]]
    assert (window.start, window.source) == (int(at - 60), "rebuilt")
    assert "recorded 5-hour resets unreadable" in caplog.text


def test_requests_of_an_unknown_account_open_no_window(env):
    backup, config, project = env
    now = time.time()
    at = now - 10 * DAY
    _log_switches(backup, (at - 100, "1", "8"))
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert "?" in ledger._hours and ledger._windows == {}


def test_damaged_windows_are_dropped_on_load_and_move_no_history_start(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    built = _ledger(backup, config, clock=_clock(now))
    own = backup / "history" / tokens.CACHE_FILENAME
    raw = json.loads(own.read_text(encoding="utf-8"))
    good = [X, X + 5 * H, "rebuilt", None, {"claude-opus-5-5": [1, 0, 0, 1]}]
    raw["windows"] = {
        "t": [[X + 6 * H, X + 11 * H, "rebuilt", None, {"m": [1, 2]}], [X + H, X + 6 * H, "rebuilt", None, {}],
              good, [X, "?"], 7, [X + 5 * H, X + 10 * H, ["observed"], None, {}],
              [X + 20 * H, 10**12, "rebuilt", None, {}]],
        "u": "x",
    }
    own.write_text(json.dumps(raw), encoding="utf-8")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    assert ledger._windows == {"t": [tokens._Window(*good)]}
    assert ledger.coverage() == built.coverage()


def test_after_a_pause_longer_than_the_cleanup_the_windows_start_again(env):
    # Requests sent during the pause may have been deleted unread, so no
    # window chains across it or opens before the moved history start.
    backup, config, project = env
    now = time.time()
    tag = ROSTER.tags()["1"]
    old = tokens._floor_hour(now - 10 * DAY) + 60
    _write(project / "a.jsonl", [_user(old), _reply(old + 1, "m1"),
                                 _user(now - DAY), _reply(now - DAY + 1, "m2")])
    first = _ledger(backup, config, clock=_clock(now))._windows[tag]
    assert _shape(first, old - 60) == [(0, 5 * H, "rebuilt", None)]
    later = now + 31 * DAY
    history = tokens._floor_hour(later - 30 * DAY)
    new = tokens._floor_hour(now + 11 * DAY) + 60
    _write(project / "b.jsonl", [_user(new), _reply(new + 1, "m3"),
                                 _user(new + 6 * H), _reply(new + 6 * H + 1, "m4")])

    def resets(since, until):
        return {tag: [history - H + 5 * H]}  # a reading of a window that opened before the history start

    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(later), five_hour_resets=resets)
    ledger.refresh(ROSTER, force=True)
    assert ledger.coverage().history_from == history
    windows = ledger._windows[tag]
    assert windows[0] == first[0]
    assert _shape(windows[1:], new - 60) == [(0, 5 * H, "rebuilt", None), (6 * H, 11 * H, "rebuilt", None)]


def test_five_quiet_hours_are_known_only_inside_the_history_and_without_a_sum(env):
    backup, config, _ = env
    ledger = tokens.Ledger(backup, config_dir=config)
    line = tokens._floor_hour(X)
    ledger._history_from, ledger._ingest_from = line - 10 * H, line
    first = line + 1800  # the account's first raw request
    assert ledger._quiet_before("t", first)
    ledger._hours = {"t": {tokens._hour_key(line - H): {"?": [1, 0, 0, 1]}}}
    assert not ledger._quiet_before("t", first)
    # A sum in the hour the stretch starts in counts, wherever in it.
    ledger._hours = {"t": {tokens._hour_key(line - 5 * H): {"claude-opus-5-5": [1, 0, 0, 1]}}}
    assert not ledger._quiet_before("t", first)
    assert ledger._quiet_before("u", first)
    ledger._hours = {}
    ledger._history_from = line - 4 * H
    assert not ledger._quiet_before("t", first)
    ledger._history_from = None
    assert not ledger._quiet_before("t", first)


def test_a_first_request_near_the_history_start_opens_no_window(env):
    backup, config, project = env
    now = time.time()
    history = tokens._floor_hour(now - 30 * DAY)
    _write(project / "s.jsonl", [_user(history + 2 * H), _reply(history + 2 * H + 1, "m1"),
                                 _user(history + 3 * H), _reply(history + 3 * H + 1, "m2"),
                                 _user(history + 9 * H), _reply(history + 9 * H + 1, "m3")])
    ledger = _ledger(backup, config, clock=_clock(now))
    assert ledger.coverage().history_from == history
    assert _shape(ledger._windows[ROSTER.tags()["1"]], history) == [(9 * H, 14 * H, "rebuilt", None)]


# -- The rebuild check (rebuild_confirmed, Ledger.five_hour_history) -----------

# A day of requests from here, each window's first a few minutes past the
# ten-minute grid: the floor rule opens their windows at X, 7h, 13h and 20h.
_SENT = (180, 2 * H, 7 * H + 300, 13 * H + 60, 20 * H + 540)
_FLOOR_ENDS = (X + 5 * H, X + 12 * H, X + 18 * H, X + 25 * H)


def _alone(*sent):
    """The 5-hour windows requests sent at ``sent`` (from X) open by themselves."""
    return tokens._five_hour_windows([_row(X + at) for at in sent], [], None, True, float("inf"))


def test_rebuilt_windows_are_confirmed_by_three_recorded_resets_each_a_minute_close():
    rebuilt = _alone(*_SENT)
    assert [w.start - X for w in rebuilt] == [0, 7 * H, 13 * H, 20 * H]
    now = X + DAY
    week = now - 7 * DAY
    ends = [X + 5 * H + 0.3, X + 12 * H + 60, X + 18 * H - 60]
    assert tokens.rebuild_confirmed(rebuilt, ends, week, now)
    # Two checks are too few, readings younger than a week too young, and a
    # reset 61 s from where its rebuilt window ends fails the account.
    assert not tokens.rebuild_confirmed(rebuilt, ends[:2], week, now)
    assert not tokens.rebuild_confirmed(rebuilt, ends, week + 1, now)
    assert not tokens.rebuild_confirmed(rebuilt, ends, None, now)
    assert not tokens.rebuild_confirmed(rebuilt, [*ends, X + 25 * H + 61], week, now)


def test_a_reset_read_again_or_without_a_rebuilt_window_in_reach_is_no_new_check():
    rebuilt, now = _alone(*_SENT), X + DAY
    # The first window read twice a second apart, a window none of the
    # rebuilt ones overlaps, and one that starts where the last rebuilt one ends.
    ends = [X + 5 * H, X + 5 * H + 1, X + 12 * H, X + 30 * H, X + 31 * H]
    assert not tokens.rebuild_confirmed(rebuilt, ends, now - 7 * DAY, now)
    assert tokens.rebuild_confirmed(rebuilt, [*ends, X + 18 * H], now - 7 * DAY, now)
    # Read again a minute later, the first window is still one check.
    assert not tokens.rebuild_confirmed(rebuilt, [X + 5 * H, X + 5 * H + 60, X + 12 * H], now - 7 * DAY, now)


def test_a_chain_of_rebuilt_windows_is_confirmed_by_resets_read_a_second_off_their_ends():
    # Use without a pause: each window opens where the one before it reset,
    # so each reset has two rebuilt windows within reach.
    rebuilt, now = _alone(180, 5 * H + 30, 10 * H + 30, 15 * H + 30), X + DAY
    assert [w.start - X for w in rebuilt] == [0, 5 * H, 10 * H, 15 * H]
    late = [X + 5 * H + 0.6, X + 10 * H + 0.6, X + 15 * H + 0.6]
    early = [X + 10 * H - 1, X + 15 * H - 1, X + 20 * H - 1]
    for ends in (late, early):
        assert tokens.rebuild_confirmed(rebuilt, ends, now - 7 * DAY, now), ends


@pytest.mark.parametrize("offset", [0.6, -1.0], ids=["read-late", "read-early"])
def test_a_window_of_use_elsewhere_that_meets_a_rebuilt_one_by_its_jitter_is_no_check(offset):
    # Another computer used the account from 18h to 23h, between windows of
    # this computer's own. Read a second off the grid, its window meets the
    # rebuilt window after it, or the one before it, by that second.
    rebuilt, now = _alone(180, 7 * H + 60, 13 * H + 60, 23 * H + 60), X + 2 * DAY
    ends = [X + 5 * H, X + 12 * H, X + 18 * H, X + 23 * H + offset]
    assert tokens.rebuild_confirmed(rebuilt, ends, now - 7 * DAY, now)


def test_a_reset_is_in_reach_of_a_rebuilt_window_that_overlaps_its_window_by_more_than_a_minute():
    rebuilt, now = _alone(180, 12 * H + 60, 24 * H + 60, 36 * H + 60), X + 3 * DAY
    passing = [X + 5 * H, X + 17 * H, X + 29 * H]
    assert tokens.rebuild_confirmed(rebuilt, passing, now - 7 * DAY, now)
    # Resets whose windows overlap the start of the window at 36h, or the end
    # of the one at 24h, by a minute or by a minute and a second. Each ends
    # hours from the end of that window, so one in reach fails the account.
    for end, in_reach in ((X + 36 * H + 60, False), (X + 36 * H + 61, True),
                          (X + 34 * H - 60, False), (X + 34 * H - 61, True)):
        assert tokens.rebuild_confirmed(rebuilt, [*passing, end], now - 7 * DAY, now) is not in_reach, end


@pytest.mark.parametrize("world", ["round-up", "elsewhere", "misattributed"])
def test_a_rebuild_the_recorded_resets_disagree_with_is_not_confirmed(world):
    now = X + DAY
    if world == "round-up":
        # The server opens a window at the next ten minutes, not the last.
        rebuilt, ends = _alone(*_SENT), [end + 600 for end in _FLOOR_ENDS]
    elif world == "elsewhere":
        # Use this computer never saw opened the second window 20 minutes early.
        rebuilt, ends = _alone(*_SENT), [_FLOOR_ENDS[0], _FLOOR_ENDS[1] - 1200, *_FLOOR_ENDS[2:]]
    else:
        # A request credited here two hours before a window, which another account paid for.
        rebuilt, ends = _alone(-2 * H, *_SENT), _FLOOR_ENDS
    assert tokens.rebuild_confirmed(_alone(*_SENT), _FLOOR_ENDS, now - 7 * DAY, now)
    assert not tokens.rebuild_confirmed(rebuilt, ends, now - 7 * DAY, now)


def test_the_5h_history_is_what_the_next_folds_store(env):
    # 300 seeded requests (about 90 kB) over four weeks on two accounts, and
    # recorded resets of windows that open on the grid, early, or with no
    # request from here: the windows at X are those a fold nine days on stores.
    backup, config, project = env
    rng = random.Random(23)
    _log_switches(backup, (X - 25 * DAY, "1", "2"), (X - 12 * DAY, "2", "1"), (X - 4 * DAY, "1", "2"))
    records = []
    for i, at in enumerate(sorted(X - 28 * DAY + rng.randrange(28 * DAY) for _ in range(300))):
        model = rng.choice(["claude-opus-5-5", "claude-fable-5-1"])
        records += [_user(at), _reply(at + 1, f"m{i}", inp=1 + i, cache_read=2 * i, cache_write=i % 7, model=model)]
    assert sum(len(json.dumps(record)) for record in records) < 200_000
    _write(project / "s.jsonl", records)
    os.utime(project / "s.jsonl", (X - 60, X - 60))
    tags = [ROSTER.tags()["1"], ROSTER.tags()["2"]]
    recorded = {tag: [X - 28 * DAY + rng.randrange(28 * DAY) // 600 * 600 + 5 * H + rng.random() for _ in range(40)]
                for tag in tags}

    def resets(since, until):
        return {tag: [end for end in ends if since <= round(end) - 5 * H < until] for tag, ends in recorded.items()}

    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(float(X)), five_hour_resets=resets)
    ledger.refresh(ROSTER, force=True)
    requests = {tag: rows for tag, (rows, _cells) in ledger.history(ROSTER, tags).items()}
    placed = ledger.five_hour_history(requests, {}, None, float(X))
    later = tokens.Ledger(backup, config_dir=config, clock=_clock(float(X + 9 * DAY)), five_hour_resets=resets)
    later.refresh(ROSTER, force=True)
    assert later.coverage().ingest_from > X
    for tag in tags:
        windows = later._windows[tag]
        assert placed[tag] == ([tokens._window_sums(window) for window in windows], False)
        assert {window.source for window in windows} == {"observed", "rebuilt"}
        assert 0 < len(ledger._windows[tag]) < len(windows)


def test_the_5h_history_confirms_a_rebuild_the_recorded_resets_agree_with(env):
    backup, config, project = env
    now = float(X + DAY)
    _write(project / "s.jsonl", [
        record for at in _SENT for record in (
            _user(X + at), _reply(X + at + 1, f"m{at}", cache_read=100, cache_write=1000))])
    one = ROSTER.tags()["1"]
    # The recorder read the first two windows; the stored reading names the
    # running one, which checks the rebuild but is placed only once recorded.
    recorded = {one: [X + 5 * H + 0.3, X + 12 * H]}
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now),
                           five_hour_resets=lambda since, until: recorded)
    ledger.refresh(ROSTER, force=True)

    def saved():
        """Each file the ledger keeps, by name: its inode, modification time and bytes."""
        return {path.name: (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
                for path in (backup / "history").iterdir() if path.is_file()}

    before = saved()
    rows = ledger.history(ROSTER, [one])[one][0]
    week = now - 7 * DAY
    windows, confirmed = ledger.five_hour_history({one: rows}, {one: [X + 25 * H]}, week, now)[one]
    assert [(w[0] - X, w[1] - X, w[6]) for w in windows] == [
        (0, 5 * H, False), (7 * H, 12 * H, False), (13 * H, 18 * H, True), (20 * H, 25 * H, True)]
    # One request in the rebuilt window: sent is input and both cache counts.
    assert windows[2][2:6] == (1110, 5, 100, 1000)
    assert confirmed
    # Readings younger than a week, or two checks without the reading's reset.
    assert not ledger.five_hour_history({one: rows}, {one: [X + 25 * H]}, week + 1, now)[one][1]
    assert not ledger.five_hour_history({one: rows}, {}, week, now)[one][1]
    # A recorded window 20 minutes before the rebuild's: placed as recorded, and the rebuild fails.
    recorded[one] = [X + 5 * H, X + 12 * H - 1200]
    windows, confirmed = ledger.five_hour_history({one: rows}, {one: [X + 25 * H]}, week, now)[one]
    assert (windows[1][0] - X, windows[1][6], confirmed) == (7 * H - 1200, False, False)
    assert ledger.five_hour_history({ROSTER.tags()["2"]: []}, {}, week, now) == {ROSTER.tags()["2"]: ([], False)}
    # The view stores nothing.
    assert saved() == before


def test_a_stored_reading_s_reset_checks_the_rebuild_but_places_no_window(env):
    # Nothing is recorded, as while tokens.show is off, and the stored reading
    # names a window that opened 20 minutes before the rebuilt one. A fold
    # never sees that reading, so the view places what the fold stores.
    backup, config, project = env
    now = float(X + DAY)
    _write(project / "s.jsonl", [record for at in _SENT for record in (_user(X + at), _reply(X + at + 1, f"m{at}"))])
    os.utime(project / "s.jsonl", (now - 60, now - 60))
    one = ROSTER.tags()["1"]
    recorded = {}
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now),
                           five_hour_resets=lambda since, until: recorded)
    ledger.refresh(ROSTER, force=True)
    rows = ledger.history(ROSTER, [one])[one][0]
    stored = {one: [X + 12 * H - 1200]}
    windows, confirmed = ledger.five_hour_history({one: rows}, stored, now - 7 * DAY, now)[one]
    later = tokens.Ledger(backup, config_dir=config, clock=_clock(now + 9 * DAY),
                          five_hour_resets=lambda since, until: recorded)
    later.refresh(ROSTER, force=True)
    assert windows == [tokens._window_sums(window) for window in later._windows[one]]
    assert [(w[0] - X, w[6]) for w in windows] == [(0, True), (7 * H, True), (13 * H, True), (20 * H, True)]
    # Beside three recorded resets the rebuild agrees with, the reading's refutes it.
    recorded[one] = [X + 5 * H, X + 18 * H, X + 25 * H]
    assert ledger.five_hour_history({one: rows}, {}, now - 7 * DAY, now)[one][1]
    assert not ledger.five_hour_history({one: rows}, stored, now - 7 * DAY, now)[one][1]


def test_a_window_rebuilt_since_the_fold_line_is_not_final_until_every_transcript_is_read(env, monkeypatch):
    # An older transcript that cannot be read yet holds a request that opens
    # the window before the request read. The window rebuilt from what was
    # read is not final, and the rebuild is checked only after the full read.
    backup, config, project = env
    now, day = float(X + 5 * DAY + 12 * H), X + 4 * DAY
    one = ROSTER.tags()["1"]
    records = [record for k in range(4) for record in (_user(X + k * DAY + 180), _reply(X + k * DAY + 181, f"g{k}"))]
    _write(project / "read.jsonl", [*records, _user(day + 20 * H), _reply(day + 20 * H + 1, "read", inp=1000)])
    os.utime(project / "read.jsonl", (day + 20 * H + 60, day + 20 * H + 60))
    _write(project / "older.jsonl", [_user(day + 18 * H + 1800), _reply(day + 18 * H + 1801, "older", inp=1000)])
    os.utime(project / "older.jsonl", (day + 18 * H + 1860, day + 18 * H + 1860))
    recorded = {one: [X + k * DAY + 5 * H for k in range(4)]}
    usage = {"five_hour": {"pct": 10.0, "resets_at": _iso(now + 2 * H)}}

    def last(ledger):
        """The last past 5-hour window as the graph draws it, and the row's verdict."""
        rows, coverage = ledger.history(ROSTER, [one])[one][0], ledger.coverage()
        placed, confirmed = ledger.five_hour_history({one: rows}, {}, now - 8 * DAY, now)[one]
        row = token_series.account_series(
            token_series.TokenIndex(rows, [], coverage.ingest_from), usage, now, None, None, coverage, now,
            five_hour_past=placed, rebuild_confirmed=confirmed).five_hour
        window = row.windows[-2]
        return window.start - day, window.end - day, window.sent, row.shown(window), row.rebuild_confirmed

    with monkeypatch.context() as denied:
        _deny(denied, "older.jsonl")
        ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now),
                               five_hour_resets=lambda since, until: recorded)
        ledger.refresh(ROSTER, force=True)
        assert not ledger.coverage().complete
        assert last(ledger) == (20 * H, 25 * H, 1000, False, False)
    ledger.refresh(ROSTER, force=True)
    assert last(ledger) == (18 * H + 1800, 23 * H + 1800, 2000, True, True)


@pytest.mark.parametrize("unread, confirmed", [
    # Opens the fourth window half an hour early, so it ends 30 minutes before its recorded reset.
    (3 * DAY - 1800, False),
    # Falls inside the fourth window, which ends at its recorded reset.
    (3 * DAY + 2 * H, True),
], ids=["refutes", "agrees"])
def test_the_rebuild_is_checked_only_once_every_transcript_is_read(env, monkeypatch, unread, confirmed):
    # What was read alone rebuilds four windows that each end at a recorded
    # reset; the transcript that cannot be read yet decides whether all do.
    backup, config, project = env
    now = float(X + 6 * DAY)
    one = ROSTER.tags()["1"]
    records = [record for k in range(4) for record in (_user(X + k * DAY + 180), _reply(X + k * DAY + 181, f"g{k}"))]
    _write(project / "read.jsonl", records)
    os.utime(project / "read.jsonl", (X + 3 * DAY + 240, X + 3 * DAY + 240))
    _write(project / "older.jsonl", [_user(X + unread), _reply(X + unread + 1, "older")])
    os.utime(project / "older.jsonl", (X + unread + 60, X + unread + 60))
    recorded = {one: [X + k * DAY + 5 * H for k in range(4)]}

    def verdict(ledger):
        rows = ledger.history(ROSTER, [one])[one][0]
        return ledger.five_hour_history({one: rows}, {}, now - 8 * DAY, now)[one][1]

    with monkeypatch.context() as denied:
        _deny(denied, "older.jsonl")
        ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now),
                               five_hour_resets=lambda since, until: recorded)
        ledger.refresh(ROSTER, force=True)
        assert not ledger.coverage().complete
        assert verdict(ledger) is False
    ledger.refresh(ROSTER, force=True)
    assert ledger.coverage().complete
    assert verdict(ledger) is confirmed


def test_a_rebuilt_running_window_has_no_figure_until_every_transcript_is_read(env, monkeypatch):
    # The stored reading's window has reset, so the running one is rebuilt
    # from requests. An older transcript that cannot be read yet holds a
    # request that opens it earlier: until then its bounds, and so its sum,
    # are not known, even with the rebuild confirmed.
    backup, config, project = env
    day = X + 4 * DAY
    now = float(day + 22 * H)
    one = ROSTER.tags()["1"]
    records = [record for k in range(4) for record in (_user(X + k * DAY + 180), _reply(X + k * DAY + 181, f"g{k}"))]
    _write(project / "read.jsonl", [*records, _user(day + 20 * H), _reply(day + 20 * H + 1, "read", inp=1000)])
    os.utime(project / "read.jsonl", (day + 20 * H + 60, day + 20 * H + 60))
    _write(project / "older.jsonl", [_user(day + 18 * H + 1800), _reply(day + 18 * H + 1801, "older", inp=1000)])
    os.utime(project / "older.jsonl", (day + 18 * H + 1860, day + 18 * H + 1860))
    recorded = {one: [X + k * DAY + 5 * H for k in range(4)]}
    usage = {"five_hour": {"pct": 30.0, "resets_at": _iso(day + 5 * H)}}

    def running(ledger):
        """The running window's start, sum and whether it has a figure, as the graph draws it."""
        rows, coverage = ledger.history(ROSTER, [one])[one][0], ledger.coverage()
        placed, confirmed = ledger.five_hour_history({one: rows}, {}, now - 8 * DAY, now)[one]
        row = token_series.account_series(
            token_series.TokenIndex(rows, [], coverage.ingest_from), usage, now - 3 * H, None, None, coverage, now,
            five_hour_past=placed, rebuild_confirmed=confirmed).five_hour
        return row.now.start - day, row.now.sent, row.now.approximate, row.now_confirmed is not None

    with monkeypatch.context() as denied:
        _deny(denied, "older.jsonl")
        ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now),
                               five_hour_resets=lambda since, until: recorded)
        ledger.refresh(ROSTER, force=True)
        assert not ledger.coverage().complete
        assert running(ledger) == (20 * H, 1000, True, False)
    ledger.refresh(ROSTER, force=True)
    assert running(ledger) == (18 * H + 1800, 2000, True, True)


@pytest.mark.parametrize("error", [OSError("unreadable"), ValueError("unreadable")], ids=["os-error", "other-error"])
def test_the_5h_history_rebuilds_every_window_while_the_resets_are_unreadable(env, caplog, error):
    backup, config, project = env
    now = float(X + DAY)
    _write(project / "s.jsonl", [record for at in _SENT for record in (_user(X + at), _reply(X + at + 1, f"m{at}"))])
    one = ROSTER.tags()["1"]

    def broken(since, until):
        raise error

    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now), five_hour_resets=broken)
    ledger.refresh(ROSTER, force=True)
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    rows = ledger.history(ROSTER, [one])[one][0]
    windows, confirmed = ledger.five_hour_history({one: rows}, {one: [X + 25 * H]}, now - 8 * DAY, now)[one]
    assert [w[6] for w in windows] == [True, True, True, True] and not confirmed
    assert "recorded 5-hour resets unreadable" in caplog.text



def test_a_removed_account_s_requests_and_readings_keep_separate_tags(env):
    # The removal line names only the email, so the ledger cannot tell which
    # identity the recorder's readings of that account carry.
    backup, config, project = env
    now = time.time()
    at = tokens._floor_hour(now - 10 * DAY) + 1234
    _log_lines(backup, (at - 100, "Switched from account 1 to 3"), (at + H, "Removed account 3: three@x"))
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1")])
    roster = tokens.Roster({"1": "one@x\n", "2": "two@x\n"}, active="1")
    identity = tokens.identity_tag("three@x", "")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now),
                           five_hour_resets=lambda since, until: {identity: [at - 1000 + 5 * H]})
    ledger.refresh(roster, force=True)
    [removed] = [tag for tag in ledger._windows if tag.startswith("removed:")]
    assert [w.source for w in ledger._windows[removed]] == ["rebuilt"]
    assert [(w.source, w.models) for w in ledger._windows[identity]] == [("observed", {})]


def test_a_fold_that_stops_on_an_error_leaves_the_ledger_as_it_was(env, monkeypatch):
    # Two requests in two hours; the second hour's key fails mid-fold. A fold
    # done in place would hold the first request twice: summed and raw.
    backup, config, project = env
    now = time.time()
    old = tokens._floor_hour(now - 10 * DAY) + 60
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1", inp=500),
                                 _tool_result(old + 2 * H), _reply(old + 2 * H + 1, "m2", inp=5)])
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    monkeypatch.setattr(tokens, "RETENTION_S", 30 * DAY)
    ledger.refresh(ROSTER, force=True)  # read, nothing folded yet
    before = (list(ledger._requests), ledger._ingest_from, json.dumps(ledger._hours), json.dumps(ledger._windows),
              json.dumps(ledger._sessions), json.dumps(ledger._copies))
    monkeypatch.setattr(tokens, "RETENTION_S", 8 * DAY)
    keys = []
    hour_key = tokens._hour_key

    def fails_on_the_second(ts):
        keys.append(ts)
        if len(keys) == 2:
            raise RuntimeError("bug")
        return hour_key(ts)

    monkeypatch.setattr(tokens, "_hour_key", fails_on_the_second)
    with pytest.raises(RuntimeError):
        ledger._fold(now, ROSTER)
    monkeypatch.setattr(tokens, "_hour_key", hour_key)
    after = (list(ledger._requests), ledger._ingest_from, json.dumps(ledger._hours), json.dumps(ledger._windows),
             json.dumps(ledger._sessions), json.dumps(ledger._copies))
    assert after == before
    [count] = ledger.span_totals([tokens.Span(ROSTER.tags()["1"], 0.0)], ROSTER)
    assert count.sent == 505


def test_a_run_whose_clock_was_far_ahead_neither_prunes_the_history_nor_drops_new_requests(env):
    backup, config, project = env
    now = time.time()
    old = now - 20 * DAY
    _write(project / "s.jsonl", [_user(old), _reply(old + 1, "m1", inp=100)])
    _ledger(backup, config, clock=_clock(now))
    tag = ROSTER.tags()["1"]
    # More than a year ahead: the folded hours stay.
    ahead = _ledger(backup, config, clock=_clock(now + 401 * DAY))
    assert ahead._hours.get(tag)
    # Nine days ahead, then right again: a request sent now still counts.
    _ledger(backup, config, clock=_clock(now + 9 * DAY))
    _write(project / "s.jsonl", [_user(now + 600), _reply(now + 601, "m2", inp=7)], mode="a")
    right = _ledger(backup, config, clock=_clock(now + 1200))
    [count] = right.span_totals([tokens.Span(tag, now)], ROSTER)
    assert count.sent == 7


def test_a_scan_time_ahead_of_the_clock_does_not_hold_back_the_next_read(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config, clock=_clock(now + 3600))  # the clock was an hour ahead
    _write(project / "s.jsonl", [_user(now - 5), _reply(now - 4, "m2")], mode="a")
    ledger = tokens.Ledger(backup, config_dir=config, clock=_clock(now))
    ledger.refresh(ROSTER)  # not forced, as a list runs it
    assert [r.msg_id for r in ledger._requests] == ["m1", "m2"]


def test_the_shared_ledger_reads_the_resets_the_recorder_kept(env):
    backup, config, project = env
    now = time.time()
    at = tokens._floor_hour(now - 10 * DAY) + 1234
    _write(project / "s.jsonl", [_user(at), _reply(at + 1, "m1")])
    reset = datetime.fromtimestamp(at - 1000 + 5 * H, tz=timezone.utc).isoformat()
    reading = usage_readings.Reading("1", "one@x", "", {"five_hour": {"pct": 10, "resets_at": reset}}, at)
    assert usage_readings.record(backup, [reading], at) == 1
    ledger = tokens.ledger_for(backup, config)
    ledger.clock = _clock(now)
    ledger.refresh(ROSTER, force=True)
    [window] = ledger._windows[ROSTER.tags()["1"]]
    assert (window.start, window.source) == (int(at) - 1000, "observed")


class _GmtimeTo3000(datetime):
    """A datetime whose fromtimestamp fails past 3000-12-31 23:59:59 UTC, as
    Windows' gmtime does (Microsoft's _gmtime64 documentation)."""

    @classmethod
    def fromtimestamp(cls, t, tz=None):
        if t > 32535215999.0:
            raise OSError(22, "Invalid argument")
        return super().fromtimestamp(t, tz)


def test_every_time_a_ledger_accepts_is_one_every_platform_can_spell(monkeypatch):
    monkeypatch.setattr(tokens, "datetime", _GmtimeTo3000)
    assert tokens._is_time(tokens._MAX_TIME)
    assert tokens._hour_key(tokens._MAX_TIME).startswith("2999-12-31T23")
    assert not tokens._is_time(32535216000.0)
