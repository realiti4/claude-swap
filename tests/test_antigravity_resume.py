"""Tests for Antigravity auto-continue: arm, readiness, the waiter, the plugin."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from claude_swap import antigravity as agy
from claude_swap import antigravity_resume as ar
from claude_swap.settings import ResumeSettings

CONV = "273eabc8-9bf5-406b-b461-c4cbccb99cba"
NOW = 1_800_000_000.0


@pytest.fixture
def gemini_home(tmp_path, monkeypatch):
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    (home / "antigravity" / "daemon").mkdir(parents=True)
    monkeypatch.setenv(agy.AGY_HOME_ENV, str(home))
    return home


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "backup"
    path.mkdir()
    return path


def _step(index, type_, status="DONE", **extra):
    return json.dumps(
        {"step_index": index, "source": "SYSTEM", "type": type_, "status": status, **extra}
    )


def _transcript(home: Path, *lines: str) -> Path:
    logs = home / "antigravity" / "brain" / CONV / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "transcript.jsonl"
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    (logs / "transcript_full.jsonl").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    return path


def _append(path: Path, *lines: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("".join(line + "\n" for line in lines))


def _payload(home: Path, **overrides) -> dict:
    """A Stop payload shaped like the one Antigravity sent on 2026-12-15."""
    logs = home / "antigravity" / "brain" / CONV / ".system_generated" / "logs"
    payload = {
        "artifactDirectoryPath": str(home / "antigravity" / "brain" / CONV),
        "continuationActive": False,
        "conversationId": CONV,
        "cwd": "",
        "error": "RESOURCE_EXHAUSTED: quota exceeded for the Gemini Models group",
        "executionNum": 0,
        "fullyIdle": True,
        "hookEventName": "Stop",
        "lastUserInput": "do the thing",
        "modelName": "gemini-3.5-flash-lite",
        "rootConversationId": CONV,
        "terminationReason": "ERROR",
        "transcriptPath": str(logs / "transcript_full.jsonl"),
        "workspacePaths": ["C:\\WORK\\PROJ"],
    }
    payload.update(overrides)
    return payload


def _bucket(group="Gemini Models", window="5h", remaining=0.0, reset_at=NOW + 3600):
    return agy.Bucket(group=group, window=window, remaining=remaining, reset_at=reset_at)


SETTINGS = ResumeSettings(slack_seconds=10.0, max_consecutive=3, notify=True, enabled=True)


# --- arm --------------------------------------------------------------------


def test_arm_ignores_a_normal_stop(root, gemini_home):
    spawned = []
    outcome = ar.arm(
        root,
        _payload(gemini_home, terminationReason="NO_TOOL_CALL"),
        settings=SETTINGS,
        spawn=spawned.append,
    )
    assert outcome == "not-an-error" and spawned == []
    assert ar.load_record(root, CONV) is None


def test_arm_records_an_error_stop_and_spawns_one_waiter(root, gemini_home):
    _transcript(
        gemini_home,
        _step(0, "USER_INPUT"),
        _step(1, "PLANNER_RESPONSE", "ERROR"),
        _step(2, "ERROR_MESSAGE"),
    )
    spawned = []
    outcome = ar.arm(
        root,
        _payload(gemini_home),
        now=NOW,
        ancestors=[1, 2],
        settings=SETTINGS,
        spawn=spawned.append,
    )
    assert outcome == "armed" and spawned == [CONV]
    record = ar.load_record(root, CONV)
    assert record.state == ar.WAITING and record.stop_step == 2
    assert record.model == "gemini-3.5-flash-lite" and record.workspaces == ("C:\\WORK\\PROJ",)
    assert record.transcript_path.endswith("transcript.jsonl")  # the light one, not _full

    lock = ar._waiter_lock(root, CONV)
    assert lock.acquire(timeout=0)
    try:  # a waiter is alive: a second stop only updates the record
        assert (
            ar.arm(
                root,
                _payload(gemini_home),
                now=NOW + 5,
                ancestors=[],
                settings=SETTINGS,
                spawn=spawned.append,
            )
            == "updated"
        )
    finally:
        lock.release()
    assert spawned == [CONV]


def test_arm_remembers_the_hub_that_ran_the_hook(root, gemini_home, monkeypatch):
    monkeypatch.setattr(
        agy, "read_hubs", lambda app_dir="antigravity": [agy.Hub(4012, 58643, "t", "d")]
    )
    monkeypatch.setattr(agy, "port_open", lambda port: pytest.fail("arm probed a port"))
    ar.arm(
        root,
        _payload(gemini_home),
        now=NOW,
        ancestors=[900, 901, 4012],
        settings=SETTINGS,
        spawn=lambda c: None,
    )
    assert ar.load_record(root, CONV).hub_pid == 4012


def test_arm_skips_a_data_dir_without_windows(root, gemini_home):
    cli = str(
        gemini_home / "antigravity-cli" / "brain" / CONV / "x" / "logs" / "transcript_full.jsonl"
    )
    spawned = []
    outcome = ar.arm(
        root,
        _payload(gemini_home, transcriptPath=cli),
        now=NOW,
        ancestors=[],
        settings=SETTINGS,
        spawn=spawned.append,
    )
    assert outcome == ar.UNSUPPORTED and spawned == []


def test_arm_while_paused_still_starts_a_waiter_that_holds(root, gemini_home):
    spawned = []
    outcome = ar.arm(
        root,
        _payload(gemini_home),
        now=NOW,
        ancestors=[],
        settings=replace(SETTINGS, enabled=False),
        spawn=spawned.append,
    )
    # Without a waiter, `cswap resume on` would leave this stop waiting for good.
    assert outcome == "paused" and spawned == [CONV]
    assert "off" in ar.load_record(root, CONV).detail


def test_loop_guard_gives_up_after_continues_without_progress(root, gemini_home, monkeypatch):
    notes = []
    monkeypatch.setattr(ar, "notify", lambda *a, **k: notes.append(a))
    path = _transcript(gemini_home, _step(0, "USER_INPUT"), _step(1, "PLANNER_RESPONSE", "ERROR"))
    for n in range(5):
        ar.arm(
            root,
            _payload(gemini_home),
            now=NOW + n,
            ancestors=[],
            settings=SETTINGS,
            spawn=lambda c: None,
        )
        record = ar.load_record(root, CONV)
        if record.state == ar.GAVE_UP:
            break
        # our continue lands, and the very next model call fails again
        delivered = agy.last_index(agy.tail_steps(path)) + 1
        _append(
            path,
            _step(delivered, "SYSTEM_MESSAGE", content=ar.MARKER),
            _step(delivered + 1, "PLANNER_RESPONSE", "ERROR"),
        )
        ar.mutate_record(
            root, CONV, lambda r, d=delivered: replace(r, state=ar.RESUMED, delivered_step=d)
        )
    record = ar.load_record(root, CONV)
    assert record.state == ar.GAVE_UP and record.consecutive == 3
    assert notes and "stopped" in notes[0][0]


def test_loop_guard_resets_after_real_progress(root, gemini_home):
    path = _transcript(gemini_home, _step(0, "USER_INPUT"), _step(1, "PLANNER_RESPONSE", "ERROR"))
    ar.arm(
        root, _payload(gemini_home), now=NOW, ancestors=[], settings=SETTINGS, spawn=lambda c: None
    )
    ar.mutate_record(
        root, CONV, lambda r: replace(r, state=ar.RESUMED, delivered_step=2, consecutive=2)
    )
    _append(
        path,
        _step(2, "SYSTEM_MESSAGE"),
        _step(3, "PLANNER_RESPONSE", "DONE"),
        _step(4, "PLANNER_RESPONSE", "ERROR"),
    )
    ar.arm(
        root,
        _payload(gemini_home),
        now=NOW + 60,
        ancestors=[],
        settings=SETTINGS,
        spawn=lambda c: None,
    )
    assert ar.load_record(root, CONV).consecutive == 0


# --- readiness ----------------------------------------------------------------


def _record(**kw) -> ar.AgyRecord:
    base = {
        "conversation_id": CONV,
        "app_dir": "antigravity",
        "transcript_path": "t",
        "armed_at": NOW,
        "model": "gemini-3.5-flash-lite",
        "error": "RESOURCE_EXHAUSTED",
    }
    base.update(kw)
    return ar.AgyRecord(**base)


def test_spent_bucket_waits_for_the_latest_spent_reset():
    buckets = [
        _bucket(window="5h", reset_at=NOW + 600),
        _bucket(window="weekly", reset_at=NOW + 9000),
        _bucket(group="Claude and GPT models", remaining=1.0, reset_at=None),
    ]
    verdict = ar.evaluate(_record(), buckets, NOW)
    assert verdict.kind == "wait" and verdict.until == NOW + 9000
    assert verdict.group == "Gemini Models"


def test_another_groups_spent_bucket_does_not_hold_this_model():
    buckets = [
        _bucket(group="Claude and GPT models", remaining=0.0),
        _bucket(group="Gemini Models", remaining=0.4),
    ]
    assert ar.evaluate(_record(resets_at=NOW - 5), buckets, NOW).kind == "ready"


def test_an_error_that_is_not_a_quota_is_left_alone():
    record = _record(error="response was blocked by content safety filters")
    assert ar.evaluate(record, [_bucket(remaining=0.4)], NOW).kind == "not-a-limit"


def test_a_quota_error_with_nothing_spent_retries_after_a_backoff():
    verdict = ar.evaluate(_record(), [_bucket(remaining=0.4)], NOW)
    assert verdict.kind == "wait" and verdict.until == NOW + ar.QUOTA_TEXT_BACKOFF_S


# --- the waiter -------------------------------------------------------------


class FakeClock:
    def __init__(self, start=NOW):
        self.t = start

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += max(seconds, 0.01)


def _armed(root, gemini_home, **record_kw):
    path = _transcript(gemini_home, _step(0, "USER_INPUT"), _step(1, "PLANNER_RESPONSE", "ERROR"))
    record = ar.AgyRecord(
        conversation_id=CONV,
        app_dir="antigravity",
        transcript_path=str(path),
        armed_at=NOW,
        stop_step=1,
        model="gemini-3.5-flash-lite",
        error="RESOURCE_EXHAUSTED",
        updated_at=NOW,
        **record_kw,
    )
    ar.mutate_record(root, CONV, lambda prev: record)
    return path


HUB = agy.Hub(4012, 58643, "t", "d")


def _waiter(root, clock, usage, hub=HUB, sent=None, notes=None, **kw):
    def send(h, conv, text):
        sent.append((h.pid, conv, text))
        path = Path(ar.load_record(root, conv).transcript_path)
        nxt = agy.last_index(agy.tail_steps(path)) + 1
        _append(path, _step(nxt, "SYSTEM_MESSAGE", content=f"[Message] content={text}"))

    return ar.AgyWaiter(
        root,
        CONV,
        clock=clock,
        sleep=clock.sleep,
        usage_fn=usage,
        choose_hub_fn=lambda r: hub,
        send_fn=send,
        notify_fn=lambda *a, **k: (notes if notes is not None else []).append(a),
        settings=kw.pop("settings", SETTINGS),
    )


def test_waiter_sleeps_to_the_reset_then_continues(root, gemini_home):
    _armed(root, gemini_home)
    clock, sent, notes, fetches = FakeClock(), [], [], []

    def usage():
        fetches.append(clock.t)
        spent = clock.t < NOW + 3600
        return [_bucket(remaining=0.0 if spent else 1.0, reset_at=NOW + 3600)]

    outcome = _waiter(root, clock, usage, sent=sent, notes=notes).run()
    assert outcome == ar.RESUMED
    assert len(fetches) == 2  # once to classify, once to confirm: never a poll loop
    assert fetches[1] >= NOW + 3600 + SETTINGS.slack_seconds
    assert sent and sent[0][:2] == (4012, CONV) and ar.MARKER in sent[0][2]
    record = ar.load_record(root, CONV)
    assert record.state == ar.RESUMED and record.delivered_step == 2
    assert notes and "continued" in notes[0][0]


def test_waiter_stands_down_when_the_user_carries_on(root, gemini_home):
    path = _armed(root, gemini_home)
    clock, sent = FakeClock(), []

    def usage():
        _append(path, _step(2, "USER_INPUT"))  # the user typed while we waited
        return [_bucket(remaining=0.0, reset_at=NOW + 3600)]

    assert _waiter(root, clock, usage, sent=sent).run() == ar.MOVED_ON
    assert sent == []


def test_waiter_leaves_a_non_quota_error_alone(root, gemini_home):
    _armed(root, gemini_home)
    ar.mutate_record(root, CONV, lambda r: replace(r, error="file does not exist"))
    sent = []
    assert (
        _waiter(root, FakeClock(), lambda: [_bucket(remaining=0.5)], sent=sent).run()
        == ar.NOT_A_LIMIT
    )
    assert sent == []


def test_waiter_holds_a_reset_beyond_max_wait(root, gemini_home):
    _armed(root, gemini_home)
    notes, sent = [], []
    usage = lambda: [_bucket(window="weekly", remaining=0.0, reset_at=NOW + 5 * 86400)]  # noqa: E731
    outcome = _waiter(root, FakeClock(), usage, sent=sent, notes=notes).run()
    assert outcome == ar.TIMED_OUT and sent == []
    assert notes and "held" in notes[0][0]


def test_waiter_waits_for_a_window_instead_of_using_another(root, gemini_home):
    _armed(root, gemini_home, resets_at=NOW - 100)
    clock, sent = FakeClock(), []
    hubs = iter([None, None, agy.Hub(4012, 58643, "t", "d")])
    waiter = _waiter(root, clock, lambda: [_bucket(remaining=1.0, reset_at=None)], sent=sent)
    waiter.choose_hub_fn = lambda r: next(hubs)
    assert waiter.run() == ar.RESUMED and len(sent) == 1


def test_waiter_reports_a_message_that_never_arrives(root, gemini_home):
    _armed(root, gemini_home, resets_at=NOW - 100)
    notes = []
    waiter = _waiter(
        root, FakeClock(), lambda: [_bucket(remaining=1.0, reset_at=None)], notes=notes
    )
    waiter.send_fn = lambda h, c, t: None  # accepted, but nothing lands in the transcript
    assert waiter.run() == ar.UNDELIVERED
    assert notes and "failed" in notes[0][0]


def test_now_flag_skips_the_wait(root, gemini_home):
    _armed(root, gemini_home)
    ar.force_flag(root, CONV).touch()
    sent = []
    usage = lambda: pytest.fail("a forced continue must not wait on quota")  # noqa: E731
    assert _waiter(root, FakeClock(), usage, sent=sent).run() == ar.RESUMED
    assert "cswap agy now" in sent[0][2] and not ar.force_flag(root, CONV).exists()


def _rearm(root, gemini_home, path, clock, spawned):
    """The continue just sent runs straight into the quota and stops again."""
    nxt = agy.last_index(agy.tail_steps(path)) + 1
    _append(path, _step(nxt, "PLANNER_RESPONSE", "ERROR"))
    ar.arm(
        root,
        _payload(gemini_home),
        now=clock.t,
        ancestors=[],
        settings=SETTINGS,
        spawn=spawned.append,
    )


def test_continues_that_keep_hitting_the_quota_trip_the_loop_guard(root, gemini_home, monkeypatch):
    """The next stop lands while the waiter is still confirming its continue:
    the same waiter takes it over, and the loop guard counts it."""
    monkeypatch.setattr(ar, "notify", lambda *a, **k: None)
    path = _armed(root, gemini_home, resets_at=NOW - 100)
    clock, sent, spawned = FakeClock(), [], []
    pending = []

    def send(h, conv, text):
        sent.append(text)
        if len(sent) > SETTINGS.max_consecutive + 1:
            pytest.fail("the loop guard never tripped")
        pending.append(text)  # lands in the transcript during the confirmation

    def sleep(seconds):
        if pending:
            nxt = agy.last_index(agy.tail_steps(path)) + 1
            _append(path, _step(nxt, "SYSTEM_MESSAGE", content=f"content={pending.pop()}"))
            _rearm(root, gemini_home, path, clock, spawned)
        clock.sleep(seconds)

    waiter = _waiter(root, clock, lambda: [_bucket(remaining=1.0, reset_at=None)])
    waiter.send_fn, waiter.sleep = send, sleep
    waiter.run()
    record = ar.load_record(root, CONV)
    assert record.state == ar.GAVE_UP and record.consecutive == 3
    assert len(sent) == 3 and spawned == []  # one waiter throughout, no orphan


def test_a_stop_that_lands_before_the_send_returns_still_counts(root, gemini_home):
    path = _armed(root, gemini_home, resets_at=NOW - 100)
    clock, sent, spawned = FakeClock(), [], []

    def send(h, conv, text):
        sent.append(text)
        nxt = agy.last_index(agy.tail_steps(path)) + 1
        _append(path, _step(nxt, "SYSTEM_MESSAGE", content=f"content={text}"))
        if len(sent) == 1:  # the turn fails and the hook arms before send-message returns
            _rearm(root, gemini_home, path, clock, spawned)

    waiter = _waiter(root, clock, lambda: [_bucket(remaining=1.0, reset_at=None)])
    waiter.send_fn = send
    assert waiter.run() == ar.RESUMED
    record = ar.load_record(root, CONV)
    assert record.consecutive == 1 and len(sent) == 2 and spawned == []


def test_a_stop_that_lands_after_the_continue_is_confirmed_is_not_orphaned(root, gemini_home):
    path = _armed(root, gemini_home, resets_at=NOW - 100)
    clock, sent, spawned = FakeClock(), [], []
    calls = []

    def notify_fn(*a, **k):  # the waiter is still running (and holding its lock) here
        calls.append(a)
        if len(calls) == 1:
            _rearm(root, gemini_home, path, clock, spawned)

    waiter = _waiter(root, clock, lambda: [_bucket(remaining=1.0, reset_at=None)], sent=sent)
    waiter.notify_fn = notify_fn
    assert waiter.run() == ar.RESUMED
    record = ar.load_record(root, CONV)
    assert record.state == ar.RESUMED and record.consecutive == 1
    assert len(sent) == 2 and spawned == []


def test_waiter_gives_up_when_the_quota_stays_unreadable(root, gemini_home):
    _armed(root, gemini_home)
    clock, notes, fetches = FakeClock(), [], []

    def usage():
        fetches.append(clock.t)
        raise agy.AgyError("not signed in")

    assert _waiter(root, clock, usage, notes=notes).run() == ar.TIMED_OUT
    assert clock.t - NOW <= SETTINGS.max_wait_hours * 3600 + ar.RECHECK_MIN_S + ar.SLICE_S
    assert len(fetches) <= SETTINGS.max_wait_hours * 3600 / ar.RECHECK_MIN_S + 2
    assert notes and "held" in notes[0][0]


def test_waiter_tolerates_a_busy_usage_cache(root, gemini_home):
    from claude_swap.exceptions import LockError

    _armed(root, gemini_home)
    clock, calls = FakeClock(), []

    def usage():
        calls.append(clock.t)
        if len(calls) == 1:
            raise LockError("usage cache busy")
        return [_bucket(remaining=1.0, reset_at=None)]

    _armed(root, gemini_home, resets_at=NOW - 100)
    assert _waiter(root, clock, usage, sent=[]).run() == ar.RESUMED


def test_resume_off_holds_a_waiter_that_is_already_waiting(root, gemini_home):
    from claude_swap.settings import set_setting

    _armed(root, gemini_home)
    clock, sent, turned_on = FakeClock(), [], []
    reset = NOW + 3600

    def usage():
        if clock.t < reset:
            set_setting(root, "resume.enabled", "false")  # `cswap resume off` mid-wait
            return [_bucket(remaining=0.0, reset_at=reset)]
        return [_bucket(remaining=1.0, reset_at=None)]

    def sleep(seconds):
        clock.sleep(seconds)
        if not turned_on and clock.t > reset + 5 * 3600:
            set_setting(root, "resume.enabled", "true")  # `cswap resume on`
            turned_on.append(clock.t)

    def send(h, conv, text):
        sent.append(clock.t)
        nxt = agy.last_index(agy.tail_steps(Path(ar.load_record(root, conv).transcript_path)))
        _append(
            Path(ar.load_record(root, conv).transcript_path),
            _step(nxt + 1, "SYSTEM_MESSAGE", content=f"content={text}"),
        )

    waiter = _waiter(root, clock, usage, settings=None)
    waiter.sleep, waiter.send_fn = sleep, send
    assert waiter.run() == ar.RESUMED
    assert turned_on and sent and sent[0] >= turned_on[0]


def test_a_failed_send_is_reported(root, gemini_home):
    _armed(root, gemini_home, resets_at=NOW - 100)
    notes = []
    waiter = _waiter(
        root, FakeClock(), lambda: [_bucket(remaining=1.0, reset_at=None)], notes=notes
    )

    def send(h, c, t):
        raise agy.AgyError("connection refused")

    waiter.send_fn = send
    assert waiter.run() == ar.UNDELIVERED
    assert "send failed" in ar.load_record(root, CONV).detail
    assert notes and "failed" in notes[0][0]


def test_a_continue_sent_by_a_waiter_that_died_is_not_sent_twice(root, gemini_home):
    path = _armed(root, gemini_home, resets_at=NOW - 100, last_resume_at=NOW, delivered_step=1)
    _append(path, _step(2, "SYSTEM_MESSAGE", content=f"content={ar.MARKER} go on"))
    sent = []
    waiter = _waiter(root, FakeClock(), lambda: [_bucket(remaining=1.0, reset_at=None)], sent=sent)
    assert waiter.run() == ar.RESUMED and sent == []
    assert ar.load_record(root, CONV).delivered_step == 2


def test_reconcile_restarts_or_finishes_waiters_that_died(root, gemini_home, tmp_path):
    path = _armed(root, gemini_home)
    spawned = []
    ar.reconcile_orphans(root, NOW, spawn=spawned.append)
    assert spawned == [CONV]  # still stopped: a new waiter picks it up
    assert ar.load_record(root, CONV).state == ar.WAITING

    lock = ar._waiter_lock(root, CONV)
    assert lock.acquire(timeout=0)
    try:
        ar.reconcile_orphans(root, NOW, spawn=spawned.append)
    finally:
        lock.release()
    assert spawned == [CONV]  # a live waiter keeps its record

    _append(path, _step(2, "USER_INPUT"))
    ar.reconcile_orphans(root, NOW, spawn=spawned.append)
    assert ar.load_record(root, CONV).state == ar.MOVED_ON and spawned == [CONV]


def test_cancel_leaves_a_record_that_finished_meanwhile(root, gemini_home, monkeypatch, capsys):
    from claude_swap import antigravity_cli

    _armed(root, gemini_home)
    waiting = ar.load_record(root, CONV)
    ar.mutate_record(root, CONV, lambda r: replace(r, state=ar.RESUMED))
    monkeypatch.setattr(ar, "list_records", lambda backup_root: [waiting])
    assert antigravity_cli.continue_or_cancel(root, "cancel", [CONV[:8]], False) == 0
    assert ar.load_record(root, CONV).state == ar.RESUMED


# --- the plugin -------------------------------------------------------------


def test_install_writes_the_plugin_and_enables_it_once(root, gemini_home):
    config = gemini_home / "config" / "config.json"
    config.write_text(
        json.dumps({"plugins": {"masterai": {"enabled": True}}, "userSettings": {"x": 1}})
    )
    notes = ar.install_plugin(root, python="C:\\Py Dir\\python.exe")
    hooks = json.loads((ar.plugin_dir() / "hooks.json").read_text())
    assert hooks["claude-swap"]["Stop"][0]["command"] == '"C:\\Py Dir\\python.exe" hooks/stop.py'
    data = json.loads(config.read_text())
    assert data["plugins"] == {"masterai": {"enabled": True}, "claude-swap": {"enabled": True}}
    assert data["userSettings"] == {"x": 1}
    assert any("snapshot" in n for n in notes)
    assert list((root / "antigravity" / "snapshots").glob("config.*.json"))
    assert ar.install_plugin(root, python="C:\\Py Dir\\python.exe") == []  # idempotent
    assert ar.plugin_state()["enabled"] is True


def test_install_keeps_a_plugin_the_user_disabled(root, gemini_home):
    config = gemini_home / "config" / "config.json"
    config.write_text(json.dumps({"plugins": {"claude-swap": {"enabled": False}}}))
    notes = ar.install_plugin(root, python="py")
    assert json.loads(config.read_text())["plugins"]["claude-swap"] == {"enabled": False}
    assert any("left disabled" in n for n in notes)


def test_uninstall_removes_only_ours(root, gemini_home):
    config = gemini_home / "config" / "config.json"
    config.write_text(json.dumps({"plugins": {"masterai": {"enabled": True}}}))
    ar.install_plugin(root, python="py")
    ar.uninstall_plugin(root)
    assert json.loads(config.read_text())["plugins"] == {"masterai": {"enabled": True}}
    assert not ar.plugin_dir().exists()


def test_stop_script_answers_a_normal_stop_with_an_empty_object(root, gemini_home):
    ar.install_plugin(root, python=sys.executable)
    script = ar.plugin_dir() / "hooks" / "stop.py"
    payload = json.dumps({"conversationId": CONV, "terminationReason": "NO_TOOL_CALL"})
    proc = subprocess.run(
        [sys.executable, str(script)], input=payload, capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0 and proc.stdout == "{}"
    assert '"-m", "claude_swap", "agy", "arm"' in script.read_text()


def test_arm_logs_the_error_text_to_the_cswap_log(root, gemini_home, caplog):
    error = "transport error (ResourceExhausted, HTTP 429): Individual quota reached."
    with caplog.at_level("INFO", logger="claude-swap"):
        ar.arm(
            root,
            _payload(gemini_home, error=error),
            now=NOW,
            ancestors=[],
            settings=SETTINGS,
            spawn=lambda c: None,
        )
    assert any(
        r.name == "claude-swap" and "Individual quota reached" in r.getMessage()
        for r in caplog.records
    )


def test_usage_marks_a_spent_bucket_without_printing_none(root, monkeypatch, capsys):
    from claude_swap import antigravity_cli

    buckets = [_bucket(window="5h", remaining=0.0), _bucket(window="weekly", remaining=0.5)]
    monkeypatch.setattr(agy, "usage", lambda state_dir, max_age_s=60: buckets)
    antigravity_cli.show_usage(root, as_json=False)
    out = capsys.readouterr().out
    assert "Gemini Models" in out and "0.0% left" in out and "50.0% left" in out
    assert "None" not in out
