"""Per-prompt token counts read from Claude Code transcripts (tokens.py).

Transcripts are written to a temporary directory in the shape Claude Code
2.1.331 writes them. Nothing here reads a real ~/.claude.
"""

import json
import os
import time
from datetime import datetime, timezone

import pytest

from claude_swap import tokens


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


def _switch_line(ts, from_slot, to_slot):
    """One claude-swap.log line, stamped the way logging_config stamps it (local time, ms)."""
    stamp = datetime.fromtimestamp(ts)
    return (f"{stamp:%Y-%m-%d %H:%M:%S},{stamp.microsecond // 1000:03d} - INFO - "
            f"Switched from account {from_slot} to {to_slot}\n")


def _log_switches(backup, *switches, name="claude-swap.log"):
    """Write ``(ts, from, to)`` switches to the log (or a rotated copy of it)."""
    (backup / name).write_text(
        "".join(_switch_line(*sw) for sw in switches), encoding="utf-8"
    )


@pytest.fixture
def env(tmp_path):
    backup = tmp_path / "cswap"
    backup.mkdir()
    config = tmp_path / "claude"
    project = config / "projects" / "-home-x-myproject"
    project.mkdir(parents=True)
    return backup, config, project


def _write(path, records, mode="w"):
    with open(path, mode, encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")


def _ledger(backup, config):
    ledger = tokens.Ledger(backup, config_dir=config)
    ledger.refresh(force=True)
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
    ledger.refresh(force=True)
    assert ledger.prompts()[0].calls == 1
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line[20:] + "\n")
    ledger.refresh(force=True)
    assert ledger.prompts()[0].calls == 2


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
    _write(project / "s.jsonl", [_user(now - 10, "zebra-prompt-text"), _reply(now - 9, "m1")])
    _ledger(backup, config)
    cached = (backup / "cache" / tokens.CACHE_FILENAME).read_text()
    # Neither the prompt nor the reply ("secret reply" in _reply).
    assert "zebra-prompt-text" not in cached and "secret" not in cached
    # The cwd is reduced to its folder name ("myproject").
    assert "/home/x" not in cached
    # No transcript path either: not the config dir (on macOS a tmp path under
    # /private/var, on a real machine the home directory), and not Claude
    # Code's project folder, which spells out the cwd ("-home-x-myproject").
    assert str(config) not in cached
    assert project.name not in cached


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
    assert "zebrauser" not in (backup / "cache" / tokens.CACHE_FILENAME).read_text()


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


def test_missing_projects_dir_is_harmless(tmp_path):
    ledger = tokens.Ledger(tmp_path, config_dir=tmp_path / "nothing")
    ledger.refresh(force=True)
    assert ledger.prompts() == []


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


def test_main_transcripts_are_read_before_subagent_transcripts():
    # A subagent request finds its prompt in the parent's file, so the parent
    # must be read first on a fresh scan, whatever order the directory lists.
    from pathlib import Path
    paths = [Path("p/sess1/subagents/a.jsonl"), Path("p/sess1.jsonl"), Path("p/zz.jsonl")]
    ordered = sorted(paths, key=tokens._transcript_order)
    assert ordered[-1].parent.name == "subagents"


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


def test_switch_times_keep_their_milliseconds(env):
    # Sent 0.3 s before a switch logged at ...,800 ms. Dropping the
    # milliseconds would move the switch earlier than the request.
    backup, config, project = env
    base = float(int(time.time()) - 1000)
    _log_switches(backup, (base + 0.8, "1", "2"))
    _write(project / "s.jsonl", [_user(base + 0.5), _reply(base + 2, "m1")])
    assert set(_ledger(backup, config).totals(0)) == {"1"}


def test_a_cache_from_an_older_version_is_rebuilt(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1", inp=42)])
    cache = backup / "cache" / tokens.CACHE_FILENAME
    cache.parent.mkdir()
    cache.write_text(json.dumps({"version": 1, "files": {}, "requests": [[1, 2]], "prompts": {}}))
    assert _ledger(backup, config).prompts()[0].sent == 42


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


def _owner(account, org="org-1"):
    """The ``session-owner`` record Claude Code writes (it has no timestamp)."""
    return {"type": "session-owner", "accountUuid": account, "organizationUuid": org,
            "via": "login", "sessionId": "x"}


LOGINS = {("acct-1", "org-1"): "1", ("acct-2", "org-1"): "2"}


def test_a_cswap_run_session_is_credited_to_its_own_account(env):
    # `cswap run 2` while account 1 is the default login, nothing logged:
    # the run session's owner is account 2, so its requests are account 2's.
    backup, config, project = env
    now = time.time()
    _write(project / "default.jsonl", [_owner("acct-1"), _user(now - 20), _reply(now - 19, "m1")])
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m2", inp=7)])
    ledger = _ledger(backup, config)
    totals = ledger.totals(0, "1", LOGINS)
    assert set(totals) == {"1", "2"}
    assert totals["2"]["sent"] == 7
    assert [p.account for p in ledger.prompts(0, "1", LOGINS)] == ["1", "2"]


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
    logins = {**LOGINS, ("acct-3", "org-1"): "3"}
    totals = _ledger(backup, config).totals(0, "3", logins)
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
    assert set(_ledger(backup, config).totals(0, "2", LOGINS)) == {"1", "2"}


def test_a_session_of_an_unknown_login_is_credited_by_time(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_owner("acct-9"), _user(now - 10), _reply(now - 9, "m1")])
    assert set(_ledger(backup, config).totals(0, "1", LOGINS)) == {"1"}


def test_session_owners_survive_the_cache(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    _ledger(backup, config)
    reloaded = tokens.Ledger(backup, config_dir=config)  # from the cache, no rescan
    assert set(reloaded.totals(0, "1", LOGINS)) == {"2"}
    assert "acct-2" in (backup / "cache" / tokens.CACHE_FILENAME).read_text()


def test_the_json_report_says_the_account_split_is_an_estimate():
    from claude_swap import cli
    assert cli._tokens_json(24, {}, [])["accountsEstimated"] is True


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


def test_the_text_report_says_the_account_split_is_an_estimate(capsys):
    from claude_swap import cli
    cli._print_tokens_report(24, {}, [])
    assert "estimate" in capsys.readouterr().out


def _renumber_line(ts, text="Moved slot: 1 (a@example.com) -> 4"):
    stamp = datetime.fromtimestamp(ts)
    return f"{stamp:%Y-%m-%d %H:%M:%S},{stamp.microsecond // 1000:03d} - INFO - {text}\n"


def test_a_refresh_while_a_reply_is_awaited_keeps_the_session_start(env):
    # Read once after the prompt, before its reply; a switch then lands. The
    # session started on account 1 (its owner), so it is a default-login
    # session and its later request follows the switch.
    backup, config, project = env
    base = time.time() - 1000
    _write(project / "s.jsonl", [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m0")])
    ledger = _ledger(backup, config)
    _write(project / "s.jsonl", [_user(base + 150)], mode="a")
    ledger.refresh(force=True)
    _log_switches(backup, (base + 200, "1", "2"))
    _write(project / "s.jsonl", [
        _reply(base + 300, "m1"), _owner("acct-1"), _user(base + 400), _reply(base + 401, "m2"),
    ], mode="a")
    ledger.refresh(force=True)
    totals = ledger.totals(0, "2", LOGINS)
    # m1 answers the prompt sent at +150, before the switch: account 1.
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 2, "2": 1}


def test_a_session_entry_outlives_its_aged_out_requests_while_its_file_is_tracked(env):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    ledger = _ledger(backup, config)
    started = ledger._sessions["s"][2:]
    ledger._prune(now)  # every request is now older than the cutoff
    assert ledger._sessions["s"][2:] == started


@pytest.mark.parametrize("sessions", [
    {"s": None}, {"s": ["a", "b", 1.0]}, {"s": ["a", "b", "x", 1.0]}, ["oops"],
    {"s": [1, 2, 3.0, 4.0]},
])
def test_a_damaged_sessions_cache_is_dropped_and_rebuilt(env, sessions):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    cache = backup / "cache" / tokens.CACHE_FILENAME
    cache.parent.mkdir()
    cache.write_text(json.dumps({
        "version": tokens.CACHE_VERSION, "files": {"k": None}, "requests": [["x"] * 10],
        "prompts": {"p": None}, "sessions": sessions,
    }))
    ledger = _ledger(backup, config)
    assert set(ledger.totals(0, "1", LOGINS)) == {"2"}
    assert ledger.prompts(0, "1", LOGINS)[0].account == "2"
    assert json.loads(cache.read_text())["sessions"]["run"][0] == "acct-2"


def test_a_resumed_session_starts_at_its_own_first_request(env):
    # A resumed session copies the old session's records (same message ids)
    # under the login it resumed on. Its start is its own first request, so
    # a default-login resume on account 2 follows later switches.
    backup, config, project = env
    base = time.time() - 5000
    _log_switches(backup, (base + 1000, "1", "2"), (base + 3000, "2", "3"))
    _write(project / "old.jsonl", [_owner("acct-1"), _user(base + 100), _reply(base + 101, "m1")])
    # "new" sorts before "old" by name: it must still be read after it.
    _write(project / "new.jsonl", [
        _owner("acct-2"), _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 2000), _reply(base + 2001, "m2"),
        _user(base + 4000), _reply(base + 4001, "m3"),
    ])
    os.utime(project / "old.jsonl", (base + 200, base + 200))
    logins = {**LOGINS, ("acct-3", "org-1"): "3"}
    totals = _ledger(backup, config).totals(0, "3", logins)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 1, "2": 1, "3": 1}


def test_a_session_older_than_a_renumbering_is_credited_by_time(env):
    # Started on account 1, switched to 2, then account 1 moved to slot 2:
    # the log's "1" is not today's "1", so the session is not pinned.
    backup, config, project = env
    base = time.time() - 1000
    log = _switch_line(base + 500, "1", "2") + _renumber_line(
        base + 800, "Swapped slots: 1 (a@example.com) <-> 2 (b@example.com)"
    )
    (backup / "claude-swap.log").write_text(log, encoding="utf-8")
    _write(project / "s.jsonl", [
        _owner("acct-1"), _user(base + 100), _reply(base + 101, "m1"),
        _user(base + 700), _reply(base + 701, "m2"),
    ])
    swapped = {("acct-1", "org-1"): "2", ("acct-2", "org-1"): "1"}
    totals = _ledger(backup, config).totals(0, "1", swapped)
    assert {slot: row["calls"] for slot, row in totals.items()} == {"1": 1, "2": 1}


def test_a_session_started_after_a_renumbering_can_still_be_pinned(env):
    backup, config, project = env
    base = time.time() - 1000
    (backup / "claude-swap.log").write_text(
        _renumber_line(base + 50, "Removed account 3: c@example.com"), encoding="utf-8"
    )
    _write(project / "run.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "m1")])
    assert set(_ledger(backup, config).totals(0, "1", LOGINS)) == {"2"}


def test_with_no_switch_logged_an_owner_other_than_current_is_pinned(env):
    # The maintainer's case: `cswap run 2` while 1 is active and nothing was
    # ever switched. The default-login session stays on 1.
    backup, config, project = env
    now = time.time()
    _write(project / "a.jsonl", [_owner("acct-1"), _user(now - 30), _reply(now - 29, "m1")])
    _write(project / "b.jsonl", [_owner("acct-2"), _user(now - 20), _reply(now - 19, "m2")])
    totals = _ledger(backup, config).totals(0, "1", LOGINS)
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
    assert set(_ledger(backup, config).totals(0, "1", logins)) == expected


def test_an_owner_record_after_the_first_request_still_counts(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_user(now - 10), _reply(now - 9, "m1"), _owner("acct-2")])
    assert set(_ledger(backup, config).totals(0, "1", LOGINS)) == {"2"}


def test_a_subagent_of_a_run_session_is_credited_with_it(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 20), _reply(now - 19, "m1")])
    sub = project / "run" / "subagents"
    sub.mkdir(parents=True)
    _write(sub / "agent-1.jsonl", [_user(now - 15, "do x"), _reply(now - 14, "m2")])
    totals = _ledger(backup, config).totals(0, "1", LOGINS)
    assert set(totals) == {"2"} and totals["2"]["calls"] == 2


def test_a_session_with_an_owner_but_no_request_pins_nothing(env):
    backup, config, project = env
    now = time.time()
    _write(project / "idle.jsonl", [_owner("acct-2"), _user(now - 10)])
    _write(project / "s.jsonl", [_user(now - 5), _reply(now - 4, "m1")])
    ledger = _ledger(backup, config)
    assert "idle" not in ledger._sessions
    assert set(ledger.totals(0, "1", LOGINS)) == {"1"}


def test_a_pinned_prompt_is_not_split_by_a_default_login_switch(env):
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 500, "1", "3"))
    _write(project / "run.jsonl", [
        _owner("acct-2"), _user(base + 100), _reply(base + 101, "m1"),
        _tool_result(base + 501), _reply(base + 502, "m2"),
    ])
    logins = {**LOGINS, ("acct-3", "org-1"): "3"}
    [prompt] = _ledger(backup, config).prompts(0, "3", logins)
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
    logins = {**LOGINS, ("acct-3", "org-1"): "3"}
    totals = _ledger(backup, config).totals(0, "3", logins)
    assert totals["2"]["uncertain_calls"] == 0
    assert totals["3"]["uncertain_calls"] == 1


def test_a_version_2_cache_is_rescanned_so_owners_are_read(env):
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    cache = backup / "cache" / tokens.CACHE_FILENAME
    cache.parent.mkdir()
    cache.write_text(json.dumps({"version": 2, "files": {}, "requests": [], "prompts": {}}))
    assert set(_ledger(backup, config).totals(0, "1", LOGINS)) == {"2"}


class _StubSwitcher:
    def __init__(self, backup, accounts):
        self.backup_dir = backup
        self._accounts = accounts

    def _get_sequence_data(self):
        return {"accounts": self._accounts}

    def current_account_number(self):
        return "1"


def test_stored_logins():
    from claude_swap import cli
    stub = _StubSwitcher(None, {
        "1": {"uuid": "acct-1", "organizationUuid": "org-1"},
        "2": {"uuid": "acct-2"},
        "3": {"uuid": ""},
        "4": "not a record",
        5: {"uuid": "acct-5", "organizationUuid": None},
    })
    assert cli._stored_logins(stub) == {
        ("acct-1", "org-1"): "1", ("acct-2", ""): "2", ("acct-5", ""): "5",
    }


def test_tokens_command_json_credits_run_sessions(env, monkeypatch, capsys):
    from claude_swap import cli
    backup, config, project = env
    now = time.time()
    _write(project / "run.jsonl", [_owner("acct-2"), _user(now - 10), _reply(now - 9, "m1")])
    stub = _StubSwitcher(backup, {
        "1": {"uuid": "acct-1", "organizationUuid": "org-1"},
        "2": {"uuid": "acct-2", "organizationUuid": "org-1"},
    })
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", lambda: stub)
    monkeypatch.setattr(tokens, "_LEDGERS", {})
    monkeypatch.setattr(tokens, "get_claude_config_home", lambda: config)
    cli._tokens_command(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["accountsEstimated"] is True
    assert set(out["totals"]) == {"2"}
    assert out["prompts"][0]["account"] == "2"


def test_a_default_login_session_opened_just_before_a_switch_is_not_pinned(env):
    # Opened while account 1 was active (owner 1), switched to 2 before the
    # first request: still a default-login session, credited by time.
    backup, config, project = env
    base = time.time() - 1000
    _log_switches(backup, (base + 200, "1", "2"))
    _write(project / "s.jsonl", [
        _owner("acct-1"), {**_user(base + 100, "hi"), "type": "system"},
        _user(base + 300), _reply(base + 301, "m1"),
    ])
    assert set(_ledger(backup, config).totals(0, "2", LOGINS)) == {"2"}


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
def test_a_record_of_an_unexpected_shape_is_skipped_and_the_scan_goes_on(env, make):
    backup, config, project = env
    now = time.time()
    _write(project / "s.jsonl", [make(now - 20), _user(now - 10), _reply(now - 9, "m1", inp=7)])
    ledger = _ledger(backup, config)
    [prompt] = ledger.prompts()
    assert (prompt.calls, prompt.sent) == (1, 7)
    # The scan finished, so what it read is saved for the next run.
    assert (backup / "cache" / tokens.CACHE_FILENAME).exists()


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


def test_a_record_dated_before_1970_is_no_time(env):
    # A record dated before 1970 is skipped as one without a timestamp is.
    backup, config, project = env
    now = time.time()
    assert tokens._parse_iso_timestamp("1969-12-31T23:58:20Z") is None
    _write(project / "s.jsonl", [{**_user(now - 30), "timestamp": "1969-12-31T23:58:20Z"},
                                 _user(now - 10), _reply(now - 9, "m1", inp=7)])
    assert [p.sent for p in _ledger(backup, config).prompts()] == [7]


def test_a_transcript_that_cannot_be_opened_does_not_stop_the_others(env):
    backup, config, project = env
    now = time.time()
    # A folder stands in for a transcript that cannot be opened. It is read first.
    (project / "a.jsonl").mkdir()
    _write(project / "s.jsonl", [_user(now - 10), _reply(now - 9, "m1")])
    assert [p.calls for p in _ledger(backup, config).prompts()] == [1]


def test_a_default_login_session_opened_after_the_active_slot_moved_is_not_pinned(env):
    # By the log account 1 is active. It then moves to slot 4, which logs no
    # switch. A default-login session opened after that is owned by today's
    # slot 4 while the log still says 1. It is not a `cswap run` session: the
    # next switch takes it to account 2.
    backup, config, project = env
    base = time.time() - 1000
    (backup / "claude-swap.log").write_text(
        _switch_line(base + 100, "2", "1")
        + _renumber_line(base + 200, "Moved slot: 1 (a@example.com) -> 4")
        + _switch_line(base + 500, "4", "2"),
        encoding="utf-8",
    )
    _write(project / "s.jsonl", [
        _owner("acct-1"), _user(base + 300), _reply(base + 301, "m1"),
        _user(base + 600), _reply(base + 601, "m2"),
    ])
    logins = {("acct-1", "org-1"): "4", ("acct-2", "org-1"): "2"}
    totals = _ledger(backup, config).totals(0, "2", logins)
    assert totals["2"]["calls"] == 1


def test_with_no_switch_logged_a_renumbering_does_not_stop_pinning(env):
    # With no switch in the log the active account is the current one, in
    # today's numbers whatever was moved since. A `cswap run 2` session that
    # began before the move is still account 2's.
    backup, config, project = env
    base = time.time() - 1000
    (backup / "claude-swap.log").write_text(
        _renumber_line(base + 500, "Moved slot: 1 (a@example.com) -> 4"), encoding="utf-8"
    )
    _write(project / "run.jsonl", [_owner("acct-2"), _user(base + 100), _reply(base + 101, "m1")])
    logins = {("acct-1", "org-1"): "4", ("acct-2", "org-1"): "2"}
    assert set(_ledger(backup, config).totals(0, "4", logins)) == {"2"}
