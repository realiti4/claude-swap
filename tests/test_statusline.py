"""Tests for ``cswap statusline`` (the status-line usage reading)."""

from __future__ import annotations

import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_swap import statusline
from claude_swap.usage_store import FetchRecord, UsageStore

EMAIL, ORG = "a@x.com", "org-1"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _assistant(ts: float, msg_id: str, model: str = "claude-fable-5") -> dict:
    return {"type": "assistant", "timestamp": _iso(ts),
            "message": {"id": msg_id, "model": model, "usage": {}}}


def _user(ts: float) -> dict:
    return {"type": "user", "timestamp": _iso(ts),
            "message": {"role": "user", "content": "hi"}}


def _write_transcript(path: Path, records: list[dict]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _document(transcript: Path | None, h5=30, d7=42, h5_reset=None, d7_reset=None) -> dict:
    now = time.time()
    doc: dict = {
        "session_id": "s",
        "rate_limits": {
            "five_hour": {"used_percentage": h5,
                          "resets_at": h5_reset or int(now // 3600 * 3600 + 7200)},
            "seven_day": {"used_percentage": d7,
                          "resets_at": d7_reset or int(now // 3600 * 3600 + 3 * 86400)},
        },
    }
    if transcript is not None:
        doc["transcript_path"] = str(transcript)
    return doc


class TestUsageFromStatus:
    def test_both_windows(self):
        usage = statusline.usage_from_status(
            {"rate_limits": {
                "five_hour": {"used_percentage": 12, "resets_at": 1794402000},
                "seven_day": {"used_percentage": 30, "resets_at": 1794895200},
            }}
        )
        assert usage["five_hour"]["pct"] == 12
        assert usage["seven_day"]["pct"] == 30
        assert datetime.fromisoformat(usage["seven_day"]["resets_at"]).timestamp() == 1794895200
        assert set(usage) == {"five_hour", "seven_day"}

    @pytest.mark.parametrize("document", [
        None,
        {},
        {"rate_limits": None},
        {"rate_limits": {"five_hour": {"used_percentage": 1, "resets_at": 1794402000}}},
        {"rate_limits": {"seven_day": {"used_percentage": "30", "resets_at": 1794895200}}},
        {"rate_limits": {"seven_day": {"used_percentage": True, "resets_at": 1794895200}}},
        {"rate_limits": {"seven_day": {"used_percentage": 30}}},
        {"rate_limits": {"seven_day": {"used_percentage": -1, "resets_at": 1794895200}}},
    ])
    def test_no_weekly_reading(self, document):
        assert statusline.usage_from_status(document) is None

    def test_unusable_five_hour_is_left_out(self):
        usage = statusline.usage_from_status(
            {"rate_limits": {
                "five_hour": {"used_percentage": None, "resets_at": 1794402000},
                "seven_day": {"used_percentage": 30, "resets_at": 1794895200},
            }}
        )
        assert set(usage) == {"seven_day"}


class TestLatestReply:
    def test_sent_at_the_record_before(self, tmp_path):
        t = 1_800_000_000.0
        path = _write_transcript(tmp_path / "s.jsonl", [
            _user(t), _assistant(t + 5, "m1"), _assistant(t + 9, "m1"),
            _user(t + 20), _assistant(t + 30, "m2"), _assistant(t + 31, "m2"),
        ])
        assert statusline.latest_reply(path) == (t + 30, t + 20)

    def test_synthetic_reply_skipped(self, tmp_path):
        t = 1_800_000_000.0
        path = _write_transcript(tmp_path / "s.jsonl", [
            _user(t), _assistant(t + 5, "m1"),
            _user(t + 20), _assistant(t + 21, "m2", model="<synthetic>"),
        ])
        assert statusline.latest_reply(path) == (t + 5, t)

    def test_long_gap_sends_at_the_reply(self, tmp_path):
        t = 1_800_000_000.0
        path = _write_transcript(tmp_path / "s.jsonl", [
            _user(t), _assistant(t + 3600, "m1"),
        ])
        assert statusline.latest_reply(path) == (t + 3600, t + 3600)

    def test_no_reply(self, tmp_path):
        path = _write_transcript(tmp_path / "s.jsonl", [_user(1_800_000_000.0)])
        assert statusline.latest_reply(path) is None
        assert statusline.latest_reply(tmp_path / "missing.jsonl") is None

    def test_reads_only_the_tail(self, tmp_path, monkeypatch):
        monkeypatch.setattr(statusline, "TRANSCRIPT_TAIL_BYTES", 400)
        t = 1_800_000_000.0
        records = [_user(t + i * 10) for i in range(30)] + [_assistant(t + 400, "m9")]
        path = _write_transcript(tmp_path / "s.jsonl", records)
        assert statusline.latest_reply(path) == (t + 400, t + 290)


class _Harness:
    """A stand-in switcher over a real store in a temp backup root."""

    def __init__(self, tmp_path: Path, monkeypatch, current: str | None = "1"):
        self.backup = tmp_path / "backup"
        self.backup.mkdir()
        self.store = UsageStore(self.backup / "cache")
        self.data = {"accounts": {"1": {"email": EMAIL, "organizationUuid": ORG}}}
        self.current = current
        fake = SimpleNamespace(
            backup_dir=self.backup,
            _usage_store=self.store,
            _get_sequence_data=lambda: self.data,
            current_account_number=lambda: self.current,
        )
        monkeypatch.setattr(
            "claude_swap.switcher.ClaudeAccountSwitcher", lambda *a, **k: fake
        )
        monkeypatch.setattr(statusline.paths, "get_backup_root", lambda: self.backup)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    def seed(self, h5=20.0, d7=40.0):
        now = time.time()
        usage = {
            "five_hour": {"pct": h5, "resets_at": _iso(now // 3600 * 3600 + 7200 + 0.96)},
            "seven_day": {"pct": d7, "resets_at": _iso(now // 3600 * 3600 + 3 * 86400 - 0.06)},
        }
        self.store.clock = lambda: now - 600
        self.store.record({"1": FetchRecord(usage=usage)}, {"1": (EMAIL, ORG)})
        self.store.clock = time.time

    def entry(self):
        return self.store.entries({"1": (EMAIL, ORG)})["1"]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    return _Harness(tmp_path, monkeypatch)


def _fresh_transcript(tmp_path: Path, age_s: float = 5.0) -> Path:
    now = time.time()
    return _write_transcript(tmp_path / "s.jsonl", [
        _user(now - age_s - 3), _assistant(now - age_s, "m1"),
    ])


class TestIngest:
    def test_default_login_recorded(self, harness, tmp_path):
        harness.seed()
        outcome = statusline.ingest(_document(_fresh_transcript(tmp_path)))
        assert outcome == "recorded"
        entry = harness.entry()
        assert entry.live_at is not None
        assert entry.last_good["seven_day"]["pct"] == 42

    def test_repeat_is_unchanged(self, harness, tmp_path):
        harness.seed()
        doc = _document(_fresh_transcript(tmp_path))
        assert statusline.ingest(doc) == "recorded"
        assert statusline.ingest(doc) == "unchanged"

    def test_no_transcript(self, harness):
        harness.seed()
        assert statusline.ingest(_document(None)) == "no-transcript"

    def test_no_rate_limits(self, harness, tmp_path):
        assert statusline.ingest({"transcript_path": str(tmp_path / "x")}) == "no-reading"

    def test_switch_after_send_skips(self, harness, tmp_path):
        harness.seed()
        stamp = datetime.fromtimestamp(time.time() - 2)
        (harness.backup / "claude-swap.log").write_text(
            f"{stamp:%Y-%m-%d %H:%M:%S},000 - INFO - Switched from account 2 to 1\n",
            encoding="utf-8",
        )
        assert statusline.ingest(_document(_fresh_transcript(tmp_path))) == "no-account"
        assert harness.entry().live_at is None

    def test_old_switch_does_not_skip(self, harness, tmp_path):
        harness.seed()
        stamp = datetime.fromtimestamp(time.time() - 3600)
        (harness.backup / "claude-swap.log").write_text(
            f"{stamp:%Y-%m-%d %H:%M:%S},000 - INFO - Switched from account 2 to 1\n",
            encoding="utf-8",
        )
        assert statusline.ingest(_document(_fresh_transcript(tmp_path))) == "recorded"

    def test_unmanaged_login(self, harness, tmp_path):
        harness.seed()
        harness.current = None
        assert statusline.ingest(_document(_fresh_transcript(tmp_path))) == "no-account"

    def test_foreign_config_dir(self, harness, tmp_path, monkeypatch):
        harness.seed()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
        assert statusline.ingest(_document(_fresh_transcript(tmp_path))) == "no-account"

    def _profile(self, harness, monkeypatch, email=EMAIL, org=ORG):
        from claude_swap.session import session_dir_for

        profile = session_dir_for(harness.backup, "1", EMAIL)
        profile.mkdir(parents=True)
        (profile / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": email, "organizationUuid": org}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
        return profile

    def test_session_profile_credited_to_its_slot(self, harness, tmp_path, monkeypatch):
        harness.seed()
        harness.current = "2"  # the default login is another account
        self._profile(harness, monkeypatch)
        assert statusline.ingest(_document(_fresh_transcript(tmp_path))) == "recorded"

    def test_drifted_session_profile_skipped(self, harness, tmp_path, monkeypatch):
        harness.seed()
        self._profile(harness, monkeypatch, email="other@x.com")
        assert statusline.ingest(_document(_fresh_transcript(tmp_path))) == "no-account"

    def test_reply_older_than_fetch_refused(self, harness, tmp_path):
        harness.seed()
        transcript = _fresh_transcript(tmp_path, age_s=3600)
        assert statusline.ingest(_document(transcript)) == "older"


class TestRun:
    def _stdin(self, monkeypatch, data: bytes):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))

    def test_no_command_prints_nothing(self, monkeypatch, capfd):
        self._stdin(monkeypatch, b"{}")
        monkeypatch.setattr(statusline, "ingest", lambda doc: "no-reading")
        assert statusline.run([]) == 0
        out, err = capfd.readouterr()
        assert out == "" and err == ""

    def test_wrapped_command_gets_stdin_and_its_exit_code(self, monkeypatch, capfd):
        payload = json.dumps({"model": {"display_name": "Fable"}}).encode()
        self._stdin(monkeypatch, payload)
        seen = []
        monkeypatch.setattr(statusline, "ingest", lambda doc: seen.append(doc) or "x")
        code = statusline.run([
            "--", sys.executable, "-c",
            (
                "import sys, json; d = json.load(sys.stdin); "
                "print(d['model']['display_name']); sys.exit(3)"
            ),
        ])
        assert code == 3
        assert capfd.readouterr().out == "Fable\n"
        assert seen == [{"model": {"display_name": "Fable"}}]

    def test_ingest_failure_never_breaks_the_line(self, monkeypatch, capfd):
        self._stdin(monkeypatch, b"{}")

        def boom(doc):
            raise RuntimeError("nope")

        monkeypatch.setattr(statusline, "ingest", boom)
        code = statusline.run(["--", sys.executable, "-c", "print('ok')"])
        assert code == 0
        assert capfd.readouterr().out == "ok\n"

    def test_bad_json_is_ignored(self, monkeypatch, capfd):
        self._stdin(monkeypatch, b"not json")
        code = statusline.run(["--", sys.executable, "-c", "print('ok')"])
        assert code == 0
        assert capfd.readouterr().out == "ok\n"

    def test_missing_command(self, monkeypatch, capfd):
        self._stdin(monkeypatch, b"{}")
        monkeypatch.setattr(statusline, "ingest", lambda doc: "no-reading")
        assert statusline.run(["--", "/nonexistent/cswap-test-command"]) == 127
        assert "cannot run" in capfd.readouterr().err


def test_cli_dispatches_statusline(monkeypatch):
    from claude_swap import cli

    calls = []
    monkeypatch.setattr(statusline, "run", lambda argv: calls.append(argv) or 4)
    monkeypatch.setattr(sys, "argv", ["cswap", "statusline", "--", "echo", "hi"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 4
    assert calls == [["--", "echo", "hi"]]
