"""The optional Codex reading never uses a real CLI in tests."""

import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_swap import cli, codex_usage as codex

NOW = 1_800_000_000
WEEK = {"windowDurationMins": 10080, "usedPercent": 10, "resetsAt": NOW + 5000}
SHORT = {"windowDurationMins": 300, "usedPercent": 75, "resetsAt": NOW + 600}


@pytest.mark.parametrize("primary,secondary", [(WEEK, SHORT), (SHORT, WEEK), (WEEK, None)])
def test_duration_not_position(primary, secondary):
    data = codex._normalize({"primary": primary, "secondary": secondary, "credits": {"balance": "0"}}, NOW)
    assert data["windows"]["7d"] == {"usedPercent": 10, "resetsAt": NOW + 5000}
    assert ("5h" in data["windows"]) == bool(secondary)
    text = codex.format_usage(data)
    assert "10% used, 90% left" in text and "Extra credits: 0" in text


@pytest.mark.parametrize("fields", [
    {"usedPercent": True}, {"usedPercent": -1}, {"usedPercent": 101}, {"resetsAt": NOW},
    {"resetsAt": 10**100}, {"windowDurationMins": 0}, {"windowDurationMins": []},
])
def test_malformed_or_expired_window_does_not_hide_its_sibling(fields):
    data = codex._normalize({"primary": dict(WEEK, **fields), "secondary": SHORT}, NOW)
    assert set(data["windows"]) == {"5h"}


def test_non_plan_and_ambiguous_windows_are_not_guessed():
    assert codex._normalize({"limitId": "premium", "primary": WEEK}, NOW) is None
    assert codex._normalize({"primary": WEEK, "secondary": WEEK}, NOW) is None
    assert codex._normalize({}, NOW) is None


def test_protocol_ignores_notifications_and_does_not_forward_arbitrary_fields():
    proc = MagicMock(returncode=0)
    proc.wait = AsyncMock()
    proc.stdin.drain = AsyncMock()
    raw = {"primary": WEEK, "credits": {"balance": "unexpected"}, "private": "unexpected"}
    proc.stdout.readline = AsyncMock(side_effect=[
        b'{"id":1,"result":{}}', b'{"method":"notification"}',
        json.dumps({"id": 2, "result": {"rateLimits": raw}}).encode(),
    ])
    with patch.object(codex.shutil, "which", return_value="codex"), \
         patch.object(codex.asyncio, "create_subprocess_exec", return_value=proc), \
         patch.object(codex.time, "time", return_value=NOW):
        data = codex.read()
    assert data["creditBalance"] is None and "unexpected" not in json.dumps(data)
    methods = [json.loads(call.args[0])["method"] for call in proc.stdin.write.call_args_list]
    assert methods == ["initialize", "initialized", "account/rateLimits/read"]
    proc.stdin.close.assert_called_once()


@pytest.mark.parametrize("error", [TimeoutError(), EOFError(), ValueError("private")])
def test_failure_is_unavailable(error, capsys):
    with patch.object(codex.shutil, "which", return_value="codex"), patch.object(codex, "_request", side_effect=error):
        assert codex.read() is None
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("args", [[], ["--codex"], ["--codex", "--json"], ["--json"]])
def test_list_is_opt_in(args, capsys):
    with patch.object(cli, "ClaudeAccountSwitcher") as switcher, \
         patch.object(sys, "argv", ["cswap", "list", *args]), \
         patch("os.geteuid", return_value=1000, create=True), \
         patch("claude_swap.update_check.check_for_update", return_value=None), \
         patch.object(codex, "read", return_value=None) as read:
        switcher.return_value.list_accounts.return_value = {"accounts": []}
        cli.main()
    assert read.call_count == int("--codex" in args)
    out = capsys.readouterr().out
    if "--json" in args:
        expected = {"accounts": []}
        if "--codex" in args:
            expected["codex"] = None
        assert json.loads(out) == expected
    else:
        assert ("Codex usage unavailable" in out) == ("--codex" in args)


def test_timeout_stops_windows_launcher_and_children(tmp_path, monkeypatch):
    proc = MagicMock(pid=123, returncode=None)
    proc.wait = AsyncMock()
    proc.stdin.drain = AsyncMock()
    proc.stdout.readline = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    with patch.object(codex, "os", environ=codex.os.environ) as platform, \
         patch.object(codex.asyncio, "create_subprocess_exec", return_value=proc), \
         patch.object(codex.subprocess, "run") as stop:
        platform.name = "nt"
        with pytest.raises(TimeoutError):
            codex.asyncio.run(codex._request("codex"))
    assert stop.call_args.args[0] == [str(tmp_path / "System32" / "taskkill.exe"), "/PID", "123", "/T", "/F"]
    proc.wait.assert_awaited_once()
