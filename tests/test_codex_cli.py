"""Exercise the actual Codex profile dispatch without using a developer login."""

import json
import os
import sys
from unittest.mock import patch

import pytest

from claude_swap import cli, codex_cli as cmd, codex_profiles as profiles


@pytest.fixture(autouse=True)
def isolate(temp_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(temp_home / "unmanaged"))
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "not-a-token")
    monkeypatch.setattr(cmd, "_binary", lambda: "fake-codex")
    with patch.object(cmd.codex_usage, "read", return_value=None) as reader, \
         patch.object(cmd, "_invoke", return_value=0) as invoke:
        yield invoke, reader


def test_cli_does_not_construct_a_claude_switcher(capsys):
    with patch.object(sys, "argv", ["cswap", "codex", "list", "--json"]), \
         patch.object(cli, "ClaudeAccountSwitcher") as switcher, pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"schemaVersion": 1, "profiles": []}
    switcher.assert_not_called()


def test_sign_in_and_run_do_not_change_the_parent_or_each_other(isolate):
    invoke, _ = isolate
    original = os.environ["CODEX_HOME"]
    assert cmd.main(["add", "work", "--device-auth"]) == 0
    work = profiles.resolve("work")
    invoke.assert_called_once_with(work, ["login", "--device-auth"])
    assert cmd.main(["add", "home", "--no-login"]) == 0
    assert cmd.main(["switch", "home"]) == 0
    home = profiles.resolve()
    assert home.home != work.home
    assert cmd.main(["run", "work", "--", "exec", "a single prompt"]) == 0
    selected = invoke.call_args.args[0]
    assert selected.home == work.home
    assert invoke.call_args.args[1] == ["exec", "a single prompt"]
    env = cmd._environment(selected)
    assert env["CODEX_HOME"] == str(work.home)
    assert not {"OPENAI_API_KEY", "CODEX_ACCESS_TOKEN"}.intersection(env)
    assert os.environ["CODEX_HOME"] == original
    assert cmd.main(["run"]) == 0
    invoke.assert_called_with(home, [], interactive=True)


def test_offline_and_disabled_do_not_start_codex(isolate, capsys):
    invoke, reader = isolate
    for name in ("work", "home", "old"):
        profiles.create(name)
    cmd.main(["disable", "work"])
    cmd.main(["remove", "old"])
    cmd.main(["list", "--offline"])
    reader.assert_not_called()
    capsys.readouterr()
    assert cmd.main(["ls", "--json", "--all"]) == 0
    out = capsys.readouterr().out
    assert {p["name"] for p in json.loads(out)["profiles"]} == {"work", "home", "old"}
    assert "not-a-key" not in out and str(profiles.resolve("home").home) not in out
    reader.assert_called_once()
    assert reader.call_args.kwargs["env"]["CODEX_HOME"] == str(profiles.resolve("home").home)
    assert cmd.main(["run", "work"]) == 1
    assert cmd.main(["run", "old"]) == 1
    invoke.assert_not_called()


def test_failed_login_is_recoverable_and_status_is_explicit(isolate, capsys):
    invoke, _ = isolate
    invoke.return_value = 7
    assert cmd.main(["add", "work"]) == 7
    assert "cswap codex login work" in capsys.readouterr().err
    invoke.return_value = 0
    assert cmd.main(["login", "work"]) == 0
    assert cmd.main(["status"]) == 0
    invoke.assert_called_with(profiles.resolve("work"), ["login", "status"])
    assert cmd.main(["usage", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["profiles"][0]["usage"] is None


def test_logout_is_explicit_and_archive_is_reversible(isolate):
    invoke, _ = isolate
    original = profiles.create("work")
    for args in (["logout", "work"], ["run", "--", "logout"]):
        with pytest.raises(SystemExit):
            cmd.main(args)
    invoke.assert_not_called()
    assert cmd.main(["logout", "work", "--yes"]) == 0
    invoke.assert_called_once_with(original, ["logout"])
    for args in (["rename", "work", "client"], ["remove", "client"], ["restore", "client"], ["enable", "client"]):
        assert cmd.main(args) == 0
    assert profiles.resolve("client").home == original.home
