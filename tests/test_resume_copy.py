"""Tests for carry-on copies (resume_copy.py): who may be copied where, the
``claude -p --fork-session`` command line and its environment, the ledger
that routes later messages into the same copy, the prompt hook and its
watcher, and the auto-continue waiter handing a stranded session over.

Claude Code itself is never started: a fake launcher writes what the copy's
transcript would hold."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import resume as rs
from claude_swap import resume_copy as rc
from claude_swap import transcript as tx
from claude_swap.process_detection import ClaudeSession
from tests.test_transcript import _ts, assistant, human, limit_stop, write, wrong_owner

SID = "41fad98a-27b8-499d-bf23-4588962b72a3"
OWNER = ("a@example.com", "org-a")
LIVE = ("b@example.com", "org-b")


def owner_record(org: str, account: str = "acct", via: str | None = "login") -> dict:
    record = {"type": "session-owner", "accountUuid": account, "organizationUuid": org}
    if via is not None:
        record["via"] = via
    return record


def stranded(path: Path, now: float, text: str = "please fix the login page") -> Path:
    """A session that belongs to OWNER, refused when its user typed again."""
    return write(
        path,
        owner_record(OWNER[1]),
        {"type": "ai-title", "aiTitle": "Login page fixes"},
        human("h1", now - 100, "start"),
        {
            **assistant("a1", now - 90, "done"),
            "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "done"}]},
        },
        owner_record(OWNER[1]),
        human("h2", now - 1, text),
        wrong_owner("r1", now),
    )


class FakeClock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.001)


@dataclass
class FakeAccounts:
    plans: dict = field(default_factory=lambda: {"org-a": "claude_pro", "org-b": "claude_max"})
    slots: dict = field(default_factory=lambda: {LIVE: "2"})
    disabled: set = field(default_factory=set)
    pct: float | None = 10.0

    def plan_type(self, org):
        return self.plans.get(org)

    def email_for(self, org):
        return {"org-a": OWNER[0], "org-b": LIVE[0]}.get(org)

    def slot_for(self, identity):
        return self.slots.get(identity)

    def is_disabled(self, slot):
        return slot in self.disabled

    def usage_pct(self, slot, now):
        return self.pct


@dataclass
class FakeProcess:
    pid: int = 999_999
    code: int | None = 0

    def poll(self):
        return self.code


class FakeLauncher:
    """Writes what Claude Code would: the copy's transcript, owned by the
    live account, with the message it was given and an answer."""

    def __init__(self, clock: FakeClock, answer: str = "ok"):
        self.clock = clock
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, argv, cwd, env, stdin, log):
        prompt = Path(stdin).read_text(encoding="utf-8")
        fork = "--fork-session" in argv
        target = argv[argv.index("--session-id") + 1] if fork else argv[argv.index("--resume") + 1]
        self.calls.append({"argv": argv, "cwd": cwd, "env": env, "prompt": prompt, "id": target})
        at = self.clock.now
        records = [
            owner_record(LIVE[1]),
            {
                "type": "user",
                "uuid": f"u{len(self.calls)}",
                "timestamp": _ts(at),
                "message": {"role": "user", "content": prompt},
            },
        ]
        if self.answer == "ok":
            records.append(assistant(f"c{len(self.calls)}", at + 1, "carrying on"))
        elif self.answer == "refused":
            records.append(wrong_owner(f"c{len(self.calls)}", at + 1))
        self.copy_dir.mkdir(parents=True, exist_ok=True)
        path = self.copy_dir / f"{target}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in records)
        Path(log).write_text("boom: no network" if self.answer == "exit" else "", encoding="utf-8")
        return FakeProcess(code=1 if self.answer == "exit" else None)


@pytest.fixture
def backup(tmp_path: Path) -> Path:
    path = tmp_path / "backup"
    path.mkdir()
    return path


@pytest.fixture
def world(tmp_path: Path, backup: Path):
    clock = FakeClock(1_800_000_000.0)
    project = tmp_path / "home" / ".claude" / "projects" / "c--work-proj"
    project.mkdir(parents=True)
    source = stranded(project / f"{SID}.jsonl", clock.now)
    cwd = tmp_path / "proj"
    cwd.mkdir()
    launcher = FakeLauncher(clock)
    launcher.copy_dir = project
    accounts = FakeAccounts()
    carrier = rc.Carrier(
        backup,
        config_home=tmp_path / "home" / ".claude",
        global_config=tmp_path / "home" / ".claude.json",
        env={"PATH": "x", "CLAUDE_CODE_MESSAGING_TOKEN": "t" * 32, "CLAUDECODE": "1"},
        clock=clock,
        sleep=clock.sleep,
        launcher=launcher,
        accounts=accounts,
        binary="/opt/claude",
    )

    class World:
        pass

    w = World()
    w.clock, w.project, w.source, w.cwd = clock, project, source, cwd
    w.launcher, w.accounts, w.carrier, w.backup = launcher, accounts, carrier, backup
    w.live = LIVE
    return w


def run(w, fn):
    with (
        patch.object(rc, "read_identity", side_effect=lambda _p: w.live),
        patch.object(rc, "find_session", return_value=None),
    ):
        return fn()


# ---------------------------------------------------------------------------
# Transcript facts
# ---------------------------------------------------------------------------


class TestTranscriptFacts:
    def test_the_owner_is_the_last_session_owner_record(self, tmp_path):
        path = write(tmp_path / "t.jsonl", owner_record("org-old", via=None), owner_record("org-a"))
        assert tx.session_owner(path) == tx.SessionOwner("org-a", "acct", "login")

    def test_no_owner_record_is_none(self, tmp_path):
        assert tx.session_owner(write(tmp_path / "t.jsonl", human("h", 1.0))) is None

    def test_refusals_dont_move_the_anchor_or_the_model(self, tmp_path):
        path = stranded(tmp_path / "t.jsonl", 2000.0)
        assert tx.last_answer_uuid(path) == "a1"
        assert tx.last_model(path) == "claude-opus-5-5"

    def test_a_custom_title_wins_over_the_generated_one(self, tmp_path):
        path = write(
            tmp_path / "t.jsonl",
            {"type": "custom-title", "customTitle": "Mine"},
            {"type": "ai-title", "aiTitle": "Generated"},
        )
        assert tx.session_title(path) == "Mine"

    def test_copies_are_recognized_by_either_marker(self, tmp_path):
        new = write(
            tmp_path / "new.jsonl",
            {
                "type": "derived-from",
                "sessions": [{"id": "src-1", "via": "fork"}, {"id": "x", "via": "compact"}],
            },
        )
        forked = {**human("h", 1.0), "forkedFrom": {"sessionId": "src-2"}}
        old = write(tmp_path / "old.jsonl", forked)
        assert tx.copied_from(new) == {"src-1"}
        assert tx.copied_from(old) == {"src-2"}

    def test_answer_since_tells_a_refusal_from_a_reply(self, tmp_path):
        path = write(
            tmp_path / "t.jsonl",
            assistant("a0", 10.0),
            wrong_owner("r", 20.0),
            assistant("a1", 30.0),
        )
        assert tx.answer_since(path, 15.0).wrong_owner
        assert tx.answer_since(path, 25.0).ok
        assert tx.answer_since(path, 35.0) is None

    def test_prompt_recorded_at_matches_the_typed_text(self, tmp_path):
        path = write(tmp_path / "t.jsonl", human("h1", 10.0, "first"), human("h2", 20.0, "second"))
        assert tx.prompt_recorded_at(path, "first", 0.0) == pytest.approx(10.0)
        assert tx.prompt_recorded_at(path, "not typed", 0.0) == pytest.approx(20.0)  # last human
        assert tx.prompt_recorded_at(path, "first", 25.0) is None


# ---------------------------------------------------------------------------
# Who may be copied where
# ---------------------------------------------------------------------------


class TestCopyBlocker:
    def test_personal_to_personal_is_allowed(self):
        assert rc.copy_blocker(FakeAccounts(), "org-a", LIVE, 0.0) is None

    @pytest.mark.parametrize("kind", ["claude_team", "claude_enterprise", "claude_free", None])
    def test_never_from_or_to_a_non_personal_or_unknown_plan(self, kind):
        for org in ("org-a", "org-b"):
            accounts = FakeAccounts()
            accounts.plans[org] = kind
            blocker = rc.copy_blocker(accounts, "org-a", LIVE, 0.0)
            assert blocker is not None and not blocker.transient

    def test_an_account_cswap_doesnt_manage_is_refused(self):
        blocker = rc.copy_blocker(FakeAccounts(slots={}), "org-a", LIVE, 0.0)
        assert blocker is not None and not blocker.transient

    def test_disabled_or_exhausted_live_accounts_wait(self):
        disabled = rc.copy_blocker(FakeAccounts(disabled={"2"}), "org-a", LIVE, 0.0)
        exhausted = rc.copy_blocker(FakeAccounts(pct=100.0), "org-a", LIVE, 0.0)
        assert disabled.transient and exhausted.transient

    def test_continuing_a_copy_on_its_own_account_skips_the_plan_checks(self):
        accounts = FakeAccounts(plans={})
        assert rc.copy_blocker(accounts, "org-b", LIVE, 0.0, crosses_accounts=False) is None


# ---------------------------------------------------------------------------
# The command line and its environment
# ---------------------------------------------------------------------------


class TestLaunchShape:
    def test_a_fork_names_its_id_and_keeps_bypass_mode(self):
        argv = rc.build_argv(
            "claude",
            rc.CopyRequest(
                SID, True, "copy-1", "X (continued)", "claude-opus-5-5[1m]", "bypassPermissions"
            ),
        )
        assert argv[:4] == ["claude", "-p", "--resume", SID]
        assert argv[argv.index("--session-id") + 1] == "copy-1"
        assert "--fork-session" in argv and "--allow-dangerously-skip-permissions" in argv
        assert argv[argv.index("--model") + 1] == "claude-opus-5-5[1m]"
        assert "--allow-account-switch" not in argv  # useless outside print mode

    def test_in_place_has_no_fork_flags_and_default_mode_no_flag(self):
        argv = rc.build_argv(
            "claude",
            rc.CopyRequest("copy-1", False, "copy-1", None, "bad model; rm -rf", "default"),
        )
        assert "--fork-session" not in argv and "--session-id" not in argv
        assert "--permission-mode" not in argv and "--model" not in argv

    def test_the_child_env_drops_everything_that_binds_the_parent_session(self):
        env = rc.child_env(
            {
                "PATH": "p",
                "CLAUDECODE": "1",
                "CLAUDE_PID": "7",
                "CLAUDE_EFFORT": "high",
                "CLAUDE_CODE_SESSION_ID": "s",
                "CLAUDE_CODE_MESSAGING_TOKEN": "t",
                "CLAUDE_AGENT_SDK_VERSION": "1",
                "CLAUDE_CONFIG_DIR": "/x",
                "CLAUDE_CODE_GIT_BASH_PATH": "C:/git/bash.exe",
            }
        )
        assert env == {"PATH": "p", "CLAUDE_CODE_GIT_BASH_PATH": "C:/git/bash.exe"}

    def test_the_build_matching_the_session_is_preferred(self, tmp_path):
        home = tmp_path
        name = "claude.exe" if os.name == "nt" else "claude"
        for version in ("2.1.300", "2.1.353", "2.1.400"):
            binary = (
                home
                / ".vscode"
                / "extensions"
                / f"anthropic.claude-code-{version}-win32-x64"
                / "resources"
                / "native-binary"
                / name
            )
            binary.parent.mkdir(parents=True)
            binary.write_text("")
        found = rc.find_claude_binary("2.1.353", {"PATH": ""}, home=home)
        assert "2.1.353" in found
        with patch.object(rc.shutil, "which", return_value=None):
            assert "2.1.400" in rc.find_claude_binary(None, {"PATH": ""}, home=home)

    def test_the_prompt_is_read_by_the_copy_and_then_gone(self, tmp_path):
        """The copy holds its prompt open as stdin while it runs. On Windows
        deleting it then raised WinError 32 and crashed the watcher after the
        copy had started (found live 2026-12-21)."""
        import subprocess
        import sys

        prompt, log = tmp_path / "x.prompt.txt", tmp_path / "x.log"
        prompt.write_text("typed " * 5000, encoding="utf-8")  # past any pipe buffer
        child = [
            sys.executable,
            "-c",
            "import sys,time; d=sys.stdin.read(); time.sleep(1); print(len(d))",
        ]
        process = rc.launch(child, str(tmp_path), dict(os.environ), prompt, log)
        try:
            rc._discard(prompt)  # while the copy still holds it: never raises
            assert not prompt.exists()
        finally:
            subprocess.Popen.wait(process, timeout=60)
        assert log.read_text().strip() == "30000"
        assert not prompt.exists()

    def test_base_name_drops_earlier_suffixes(self):
        assert rc.base_name("Fix (continued) (continued)") == "Fix"


# ---------------------------------------------------------------------------
# Carrying on
# ---------------------------------------------------------------------------


class TestCarrier:
    def test_a_stranded_session_is_forked_with_the_unsent_message(self, world):
        w = world
        result = run(
            w,
            lambda: w.carrier.carry_on(
                SID, w.source, str(w.cwd), messages=["please fix the login page"]
            ),
        )
        assert result.ok and result.name == "Login page fixes (continued)"
        [call] = w.launcher.calls
        assert "--fork-session" in call["argv"] and call["cwd"] == str(w.cwd)
        assert call["prompt"].startswith(rs.MARKER)
        assert "please fix the login page" in call["prompt"] and OWNER[0] in call["prompt"]
        assert "CLAUDE_CODE_MESSAGING_TOKEN" not in call["env"] and "CLAUDECODE" not in call["env"]
        entry = rc.load_ledger(w.backup)["copies"][SID]
        assert entry["copyId"] == result.copy_id and entry["anchor"] == "a1"
        assert not list(rc.copies_dir(w.backup).glob("*.prompt.txt"))  # what was typed isn't kept

    def test_a_later_message_goes_on_in_the_same_copy(self, world):
        w = world
        first = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["one"]))
        # The user typed into the original again; it was refused again.
        with w.source.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(human("h3", w.clock.now, "two")) + "\n")
            fh.write(json.dumps(wrong_owner("r2", w.clock.now + 1)) + "\n")
        second = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["two"]))
        assert second.ok and second.copy_id == first.copy_id
        argv = w.launcher.calls[1]["argv"]
        assert "--fork-session" not in argv and argv[argv.index("--resume") + 1] == first.copy_id

    def test_after_another_switch_the_copy_is_copied_again(self, world):
        w = world
        first = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["one"]))
        w.live = ("c@example.com", "org-c")
        w.accounts.plans["org-c"] = "claude_pro"
        w.accounts.slots[w.live] = "3"
        second = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["two"]))
        argv = w.launcher.calls[1]["argv"]
        assert "--fork-session" in argv and argv[argv.index("--resume") + 1] == first.copy_id
        assert second.copy_id != first.copy_id

    def test_a_repeated_continue_for_the_same_stop_is_not_sent_twice(self, world):
        w = world
        assert run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd))).ok
        again = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd)))
        assert again.ok and again.already and len(w.launcher.calls) == 1

    def test_the_users_own_session_is_never_run_in_the_background(self, world):
        w = world
        w.live = OWNER
        w.accounts.slots[OWNER] = "1"
        result = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["x"]))
        assert not result.ok and result.transient and not w.launcher.calls

    def test_a_team_account_is_never_copied_to(self, world):
        w = world
        w.accounts.plans["org-b"] = "claude_team"
        result = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["x"]))
        assert not result.ok and not result.transient and not w.launcher.calls

    def test_a_copy_refused_too_is_reported(self, world):
        w = world
        w.launcher.answer = "refused"
        result = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["x"]))
        assert not result.ok and "refused" in result.detail
        assert SID not in rc.load_ledger(w.backup)["copies"]

    def test_claude_exiting_without_an_answer_is_reported_with_its_output(self, world):
        w = world
        w.launcher.answer = "exit"
        result = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["x"]))
        assert not result.ok and "no network" in result.detail

    def test_a_copy_still_running_takes_the_next_message_after(self, world):
        w = world
        first = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["one"]))
        copy_path = w.project / f"{first.copy_id}.jsonl"
        alive = iter([True, True, False])
        with (
            patch.object(rc, "is_pid_alive", side_effect=lambda _pid: next(alive, False)),
            patch.object(
                rc.Path,
                "stat",
                autospec=True,
                side_effect=lambda p, **k: (
                    os.stat_result((0,) * 7 + (w.clock.now,) * 3) if p == copy_path else os.stat(p)
                ),
            ),
        ):
            second = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["two"]))
        assert second.ok and len(w.launcher.calls) == 2

    def test_a_copy_open_in_a_tab_is_left_to_the_user(self, world):
        w = world
        first = run(w, lambda: w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["one"]))
        tab = ClaudeSession(
            pid=1234,
            session_id=first.copy_id,
            cwd=str(w.cwd),
            started_at=0,
            kind="interactive",
            entrypoint="claude-vscode",
        )
        with (
            patch.object(rc, "read_identity", side_effect=lambda _p: w.live),
            patch.object(rc, "find_session", return_value=tab),
        ):
            second = w.carrier.carry_on(SID, w.source, str(w.cwd), messages=["two"])
        assert not second.ok and "type there" in second.detail and len(w.launcher.calls) == 1


class TestPrune:
    def test_old_logs_runs_and_chains_go_and_recent_ones_stay(self, backup):
        now = 1_800_000_000.0
        work = rc.copies_dir(backup)
        work.mkdir(parents=True)
        old_log, new_log = work / "old.log", work / "new.log"
        for path, age in ((old_log, 8 * 86400), (new_log, 3600)):
            path.write_text("x")
            os.utime(path, (now - age, now - age))
        rc._update_ledger(
            backup,
            lambda d: d.update(
                runs={"old": {"pid": 1, "at": now - 8 * 86400}, "new": {"pid": 2, "at": now - 60}},
                copies={
                    "old": {"copyId": "c1", "at": now - 31 * 86400},
                    "week": {"copyId": "c2", "at": now - 8 * 86400},
                },
            ),
        )
        rc.prune_copies(backup, now)
        ledger = rc.load_ledger(backup)
        assert set(ledger["runs"]) == {"new"}
        assert set(ledger["copies"]) == {"week"}  # a chain outlives its run log
        assert not old_log.exists() and new_log.exists()


# ---------------------------------------------------------------------------
# The prompt hook and its watcher
# ---------------------------------------------------------------------------


def _settings(backup: Path, **resume) -> None:
    (backup / "settings.json").write_text(json.dumps({"resume": resume}))


def _hook(w, prompt="please fix the login page") -> dict:
    return {
        "session_id": SID,
        "transcript_path": str(w.source),
        "cwd": str(w.cwd),
        "prompt": prompt,
        "hook_event_name": "UserPromptSubmit",
    }


def note(w, hook_input, spawned):
    with patch.object(rc, "read_identity", side_effect=lambda _p: w.live):
        return rc.note_prompt(
            w.backup,
            hook_input,
            config_home=w.project.parent.parent,
            global_config=w.project / "g.json",
            clock=w.clock,
            spawn=spawned.append,
        )


class TestNotePrompt:
    def test_off_by_default(self, world):
        spawned = []
        assert note(world, _hook(world), spawned) == "off" and not spawned

    def test_a_prompt_to_a_session_of_another_account_starts_a_watcher(self, world):
        _settings(world.backup, autoCopy=True)
        spawned = []
        assert note(world, _hook(world), spawned) == "watching" and spawned == [SID]
        pending = rc._load_pending(world.backup, SID)
        assert [p["text"] for p in pending["prompts"]] == ["please fix the login page"]

    def test_the_own_account_and_our_own_continue_are_left_alone(self, world):
        _settings(world.backup, autoCopy=True)
        spawned = []
        assert note(world, _hook(world, rs.MARKER + " continue"), spawned) == "ours"
        world.live = OWNER
        assert note(world, _hook(world), spawned) == "own-account" and not spawned

    def test_a_second_prompt_joins_the_running_watcher(self, world):
        _settings(world.backup, autoCopy=True)
        spawned = []
        lock = rc.watch_lock(world.backup, SID)
        rc.copies_dir(world.backup).mkdir(parents=True, exist_ok=True)
        assert lock.acquire(timeout=0)
        try:
            assert note(world, _hook(world, "two"), spawned) == "queued" and not spawned
        finally:
            lock.release()


@dataclass
class FakeCarrier:
    config_home: Path
    global_config: Path
    result: rc.CopyOutcome = field(
        default_factory=lambda: rc.CopyOutcome(
            True, "the copy took over", "copy-9", "X (continued)"
        )
    )
    calls: list = field(default_factory=list)
    first: list = field(default_factory=list)  # outcomes returned before ``result``
    backup: Path | None = None  # set: record whether the typed messages are still noted
    seen_pending: list = field(default_factory=list)

    def carry_on(self, session_id, transcript, cwd, **kwargs):
        self.calls.append((session_id, kwargs))
        if self.backup is not None:
            self.seen_pending.append(rc._pending_path(self.backup, session_id).exists())
        return self.first.pop(0) if self.first else self.result


def watcher(w, carrier):
    copied, failed = [], []
    watch = rc.PromptWatcher(
        w.backup,
        SID,
        carrier=carrier,
        clock=w.clock,
        sleep=w.clock.sleep,
        on_copied=lambda n, d: copied.append(d),
        on_failed=lambda n, d: failed.append(d),
    )
    with patch.object(rc, "find_session", return_value=None):
        return watch.run(), copied, failed


class TestPromptWatcher:
    def _noted(self, w):
        _settings(w.backup, autoCopy=True, copyAfterSeconds=20)
        assert note(w, _hook(w), []) == "watching"

    def test_a_refused_prompt_is_carried_on_after_the_grace(self, world):
        w = world
        self._noted(w)
        carrier = FakeCarrier(w.project.parent.parent, w.project / "g.json")
        start = w.clock.now
        outcome, copied, failed = watcher(w, carrier)
        assert outcome == rs.COPIED and copied and not failed
        [(sid, kwargs)] = carrier.calls
        assert sid == SID and kwargs["messages"] == ["please fix the login page"]
        assert w.clock.now >= start + 20  # it left time to press "Continue in a copy"
        record = rs.load_record(w.backup, SID)
        assert record.state == rs.COPIED and record.copy_session_id == "copy-9"
        assert not rc._load_pending(w.backup, SID)

    def test_a_prompt_that_went_through_is_left_alone(self, world):
        w = world
        w.source.write_text("")
        write(
            w.source,
            owner_record(OWNER[1]),
            human("h2", w.clock.now - 1, "please fix the login page"),
            assistant("ok", w.clock.now + 1),
        )
        self._noted(w)
        carrier = FakeCarrier(w.project.parent.parent, w.project / "g.json")
        outcome, copied, _ = watcher(w, carrier)
        assert outcome == "sent" and not carrier.calls and not copied

    def test_a_copy_made_by_hand_stands_the_watcher_down(self, world):
        w = world
        self._noted(w)
        hand = write(
            w.project / "hand-made.jsonl",
            {"type": "derived-from", "sessions": [{"id": SID, "via": "fork"}]},
        )
        os.utime(hand, (w.clock.now + 3, w.clock.now + 3))  # made just after the refusal
        carrier = FakeCarrier(w.project.parent.parent, w.project / "g.json")
        outcome, _, _ = watcher(w, carrier)
        assert outcome == "copied-by-hand" and not carrier.calls

    def test_a_failure_is_said(self, world):
        w = world
        self._noted(w)
        carrier = FakeCarrier(
            w.project.parent.parent,
            w.project / "g.json",
            result=rc.CopyOutcome(False, "the active account is on a team plan"),
        )
        outcome, copied, failed = watcher(w, carrier)
        assert outcome == "not-copied" and not copied and "team plan" in failed[0]
        assert not rc._load_pending(w.backup, SID)  # a lasting reason: nothing to retry

    def test_a_message_typed_while_a_copy_is_being_made_waits_for_it(self, world):
        """The waiter holds the carry lock while it carries a refused
        continue; "carry on pls" typed meanwhile must not be dropped."""
        w = world
        self._noted(w)
        busy = rc.CopyOutcome(False, "another copy of it is being made", transient=True)
        carrier = FakeCarrier(
            w.project.parent.parent, w.project / "g.json", first=[busy, busy], backup=w.backup
        )
        outcome, copied, failed = watcher(w, carrier)
        assert outcome == rs.COPIED and copied and not failed
        assert [c[1]["messages"] for c in carrier.calls] == [["please fix the login page"]] * 3
        assert carrier.seen_pending == [True, True, True]  # kept until it went on
        assert not rc._load_pending(w.backup, SID)

    def test_a_copy_that_never_becomes_possible_is_said_after_a_while(self, world):
        w = world
        self._noted(w)
        no_login = rc.CopyOutcome(False, "no account is signed in", transient=True)
        carrier = FakeCarrier(w.project.parent.parent, w.project / "g.json", result=no_login)
        start = w.clock.now
        outcome, copied, failed = watcher(w, carrier)
        assert outcome == "not-copied" and "no account" in failed[0]
        assert w.clock.now - start >= rc.COPY_RETRY_MAX_S
        assert not rc._load_pending(w.backup, SID)

    def test_its_own_account_back_means_typing_it_there_again(self, world):
        w = world
        self._noted(w)
        back = rc.CopyOutcome(
            False, "it is on its own account again", transient=True, own_account=True
        )
        carrier = FakeCarrier(w.project.parent.parent, w.project / "g.json", result=back)
        outcome, copied, failed = watcher(w, carrier)
        assert outcome == "own-account" and len(carrier.calls) == 1
        assert "type your message there again" in failed[0]


# ---------------------------------------------------------------------------
# The auto-continue waiter hands a stranded session over
# ---------------------------------------------------------------------------


class TestWaiterCopies:
    def _harness(self, backup, tmp_path, auto_copy: bool):
        from tests.test_resume import WaiterHarness, _record

        _settings(backup, autoCopy=auto_copy)
        transcript = write(tmp_path / "t.jsonl", human("h1", 900.0), limit_stop("s1", 1000.0))
        h = WaiterHarness(
            backup,
            transcript,
            _record(resets_at=1300.0),
            rs.LiveContext(identity=("b@example.com", "")),
        )
        h.answers = [lambda u, t: wrong_owner(u, t + 6.0)]
        h.copied = []
        h.waiter.on_copied = lambda n, d: h.copied.append(d)
        h.carrier = FakeCarrier(Path("cfg"), Path("g.json"))
        h.waiter._carrier = h.carrier
        return h

    def test_a_refused_continue_is_carried_on_in_a_copy(self, backup, tmp_path):
        h = self._harness(backup, tmp_path, auto_copy=True)
        assert h.run() == rs.COPIED
        assert len(h.posted) == 1 and len(h.carrier.calls) == 1
        assert h.carrier.calls[0][1].get("messages", ()) == ()  # a continue, not a typed message
        assert h.copied and not h.gave_up  # news, but not "needs you"
        assert h.record().state == rs.COPIED

    def test_without_auto_copy_it_waits_for_the_owner(self, backup, tmp_path):
        h = self._harness(backup, tmp_path, auto_copy=False)
        original = h.clock.sleep

        def stop_after_a_while(seconds):
            original(seconds)
            if h.clock.now > 1000.0 + 600:
                rs.mutate_record(backup, SID, lambda p: rs.replace(p, state=rs.CANCELLED))

        h.waiter.sleep = stop_after_a_while
        assert h.run() == rs.CANCELLED
        assert not h.carrier.calls and h.gave_up  # told once: only the owner continues it
