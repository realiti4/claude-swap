"""Tests for the Antigravity host primitives (quota, hubs, transcript)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from claude_swap import antigravity as agy

# `agy usage --json` as agy 1.5.30 printed it (descriptions shortened).
USAGE_ANSWER = {
    "conversation_id": "",
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.34002819657325745,
                            "reset_time": "2026-12-21T13:00:24Z",
                        },
                        {
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 0.36554479598999023,
                            "reset_time": "2026-12-15T04:00:24Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.5,
                            "reset_time": "2026-12-21T15:04:20Z",
                        },
                        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                    ],
                },
            ]
        },
    },
}


@pytest.fixture
def gemini_home(tmp_path, monkeypatch):
    home = tmp_path / ".gemini"
    (home / "config").mkdir(parents=True)
    monkeypatch.setenv(agy.AGY_HOME_ENV, str(home))
    return home


def _write_hub(home: Path, port: int, pid: int, token: str = "csrf") -> Path:
    daemon = home / "antigravity" / "daemon"
    daemon.mkdir(parents=True, exist_ok=True)
    path = daemon / f"hub_{port}.json"
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "httpPort": port,
                "httpsPort": port + 5,
                "lsVersion": "2.40.0",
                "csrfToken": token,
            }
        )
    )
    return path


def test_parse_usage_reads_every_bucket():
    buckets = agy.parse_usage(USAGE_ANSWER)
    assert [(b.group, b.window) for b in buckets] == [
        ("Gemini Models", "weekly"),
        ("Gemini Models", "5h"),
        ("Claude and GPT models", "weekly"),
        ("Claude and GPT models", "5h"),
    ]
    gemini_5h = buckets[1]
    assert gemini_5h.remaining == pytest.approx(0.3655, abs=1e-4)
    expected = datetime(2026, 12, 15, 4, 0, 24, tzinfo=UTC).timestamp()
    assert gemini_5h.reset_at == pytest.approx(expected)
    # A full bucket carries no reset time.
    assert buckets[3].remaining == 1.0 and buckets[3].reset_at is None
    assert not any(b.exhausted for b in buckets)


def test_parse_usage_skips_malformed_entries():
    answer = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "G",
                        "buckets": [
                            {"window": "5h"},
                            "junk",
                            {"window": "weekly", "remaining_fraction": 0},
                        ],
                    },
                    "junk",
                ]
            }
        }
    }
    buckets = agy.parse_usage(answer)
    assert len(buckets) == 1 and buckets[0].exhausted
    assert agy.parse_usage({}) == []


@pytest.mark.parametrize(
    ("model", "group"),
    [
        ("gemini-3.5-flash-lite", "Gemini Models"),
        ("gemini-4-neon-medium", "Gemini Models"),
        ("claude-sonnet-5-5", "Claude and GPT models"),
        ("gpt-oss-120b", "Claude and GPT models"),
        ("mystery-model", None),
        (None, None),
    ],
)
def test_group_for_model(model, group):
    assert agy.group_for_model(model, ["Gemini Models", "Claude and GPT models"]) == group


def test_usage_is_shared_through_the_cache(tmp_path, monkeypatch):
    calls = []

    def fake_fetch():
        calls.append(1)
        return agy.parse_usage(USAGE_ANSWER)

    monkeypatch.setattr(agy, "fetch_usage", fake_fetch)
    clock = [1000.0]
    first = agy.usage(tmp_path, max_age_s=60, now=lambda: clock[0])
    clock[0] += 59
    second = agy.usage(tmp_path, max_age_s=60, now=lambda: clock[0])
    assert len(calls) == 1 and first == second
    clock[0] += 2
    agy.usage(tmp_path, max_age_s=60, now=lambda: clock[0])
    assert len(calls) == 2


def test_live_hubs_keep_only_running_ones(gemini_home):
    _write_hub(gemini_home, 50800, pid=111)
    _write_hub(gemini_home, 58643, pid=222)
    (gemini_home / "antigravity" / "daemon" / "hub_1.json").write_text("not json")
    hubs = agy.live_hubs(alive=lambda pid: pid == 222, listening=lambda port: True)
    assert [(h.pid, h.http_port) for h in hubs] == [(222, 58643)]
    env = hubs[0].env()
    assert env["ANTIGRAVITY_LS_ADDRESS"] == "127.0.0.1:58643"
    assert env["ANTIGRAVITY_CSRF_TOKEN"] == "csrf"


def test_a_hub_whose_pid_looks_alive_but_port_is_closed_is_not_live(gemini_home):
    _write_hub(gemini_home, 50800, pid=111)
    _write_hub(gemini_home, 58643, pid=222)
    probed = []

    def listening(port):
        probed.append(port)
        return port == 58643

    hubs = agy.live_hubs(alive=lambda pid: pid == 111 or pid == 222, listening=listening)
    assert [h.pid for h in hubs] == [222]
    assert len(agy.read_hubs()) == 2


def test_the_port_is_not_probed_for_a_dead_pid(gemini_home):
    _write_hub(gemini_home, 50800, pid=111)
    probed = []
    agy.live_hubs(alive=lambda pid: False, listening=probed.append)
    assert probed == []


def test_port_open_tells_a_listening_port_from_a_closed_one():
    import socket

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        assert agy.port_open(port)
    assert not agy.port_open(port)


def test_hub_repr_keeps_the_csrf_token_out():
    assert "s3cret" not in repr(agy.Hub(1, 2, "s3cret", "d"))


def test_add_dirs_are_read_from_a_windows_command_line():
    line = (
        'agy.exe --hub "--add-dir=C:\\My Projects\\x" --add-dir=C:\\WORK\\B '
        '--add-dir="C:\\Q R" --port=1'
    )
    assert agy.parse_add_dirs(line) == ["C:\\My Projects\\x", "C:\\WORK\\B", "C:\\Q R"]


def test_hosting_hub_is_the_nearest_ancestor_hub():
    hubs = [agy.Hub(10, 1, "t", "a"), agy.Hub(20, 2, "t", "b")]
    assert agy.hosting_hub_pid(hubs, [5, 6, 20, 10]) == 20
    assert agy.hosting_hub_pid(hubs, [5, 6]) is None


def test_ancestors_of_this_process_include_its_parent():
    import os

    chain = agy.ancestor_pids()
    assert chain and chain[0] == os.getppid()


def test_covers_matches_the_folder_and_below():
    folders = ["c:\\WORK\\MEV_TECH\\MEV_TECH_API"]
    assert agy.covers(folders, "c:\\WORK\\MEV_TECH\\MEV_TECH_API\\src")
    assert agy.covers(folders, "c:/WORK/MEV_TECH/MEV_TECH_API")
    assert not agy.covers(folders, "c:\\WORK\\MEV_TECH\\MEV_TECH_API2")


def test_choose_hub_prefers_the_hooks_hub_then_the_workspace():
    hubs = [agy.Hub(10, 1, "t", "a"), agy.Hub(20, 2, "t", "b")]
    dirs = {10: ["/w/one"], 20: ["/w/two"]}
    pick = lambda pid, ws: agy.choose_hub("antigravity", pid, ws, hubs=hubs, add_dirs=dirs.get)  # noqa: E731
    assert pick(20, ["/w/one"]).pid == 20  # the hub that ran the hook wins
    assert pick(99, ["/w/one/sub"]).pid == 10  # that hub is gone: match the workspace
    assert pick(99, ["/elsewhere"]) is None  # never another window's hub
    assert pick(None, []) is None


@pytest.mark.parametrize(
    "path",
    [
        "C:\\Users\\u\\.gemini\\antigravity-cli\\brain\\abc\\.system_generated\\logs\\t.jsonl",
        "/home/u/.gemini/antigravity-cli/brain/abc/.system_generated/logs/t.jsonl",
    ],
)
def test_app_dir_comes_from_the_transcript_path(path):
    assert agy.app_dir_of(path) == "antigravity-cli"


def test_app_dir_defaults_without_a_transcript_path():
    assert agy.app_dir_of(None) == "antigravity"


def _step(index, type_, status="DONE", **extra):
    return json.dumps(
        {
            "step_index": index,
            "source": "MODEL",
            "type": type_,
            "status": status,
            "created_at": "2026-12-15T02:39:39Z",
            **extra,
        }
    )


def test_tail_steps_reads_the_end_and_drops_a_partial_line(tmp_path):
    path = tmp_path / "transcript.jsonl"
    lines = [_step(i, "GENERIC", content="x" * 200) for i in range(50)]
    lines.append(_step(50, "PLANNER_RESPONSE", "ERROR", error="RESOURCE_EXHAUSTED"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    steps = agy.tail_steps(path, max_bytes=1500)
    assert steps[-1].index == 50 and steps[-1].error == "RESOURCE_EXHAUSTED"
    assert all(s.index > 40 for s in steps)  # only the tail, the cut line dropped
    assert agy.last_index(steps) == 50
    assert agy.tail_steps(tmp_path / "missing.jsonl") == []
