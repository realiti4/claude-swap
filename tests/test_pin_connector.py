"""``cswap pin``, and the undo of the wiring the ``cswap_pin`` package writes."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from unittest.mock import patch

import pytest

from claude_swap import claude_locks, cli, oauth, pin
from claude_swap.session import SessionManager
from claude_swap.switcher import ClaudeAccountSwitcher
from tests.test_pin_package import stand_in

MARK = "_cswapPinWiredKeys"
USERS_PROXY = {"HTTPS_PROXY": "http://proxy.example.com:3128"}


def who(num: str) -> dict:
    return {
        "emailAddress": f"user{num}@example.com",
        "organizationUuid": f"org-{num}",
        "accountUuid": f"uuid-{num}",
    }


def read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def switcher(temp_home, monkeypatch) -> ClaudeAccountSwitcher:
    """Slot 1 is live, slot 2 is pinned, and no package is installed."""
    monkeypatch.setitem(sys.modules, "cswap_pin", None)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    accounts = {}
    for num in ("1", "2"):
        email = who(num)["emailAddress"]
        accounts[num] = {
            "email": email,
            "uuid": who(num)["accountUuid"],
            "organizationUuid": who(num)["organizationUuid"],
        }
        login = json.dumps({"claudeAiOauth": {
            "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}"}})
        switcher._write_account_credentials(num, email, login)
        switcher._write_account_config(
            num, email, json.dumps({"oauthAccount": who(num)}))
        if num == "1":
            switcher._write_credentials(login)
    switcher._write_json(switcher.sequence_file, {
        "activeAccountNumber": 1, "sequence": [1, 2], "accounts": accounts})
    record(switcher).write_text(json.dumps({"remoteControl": {
        "pinnedEmail": who("2")["emailAddress"],
        "pinnedOrganizationUuid": "org-2"}}))
    return switcher


def record(switcher, name="settings.json"):
    return switcher.backup_dir / name


@pytest.fixture
def port():
    """``port(live=...)``: a loopback port something does or does not listen on."""
    listening = []

    def make(live: bool = False) -> int:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        number = sock.getsockname()[1]
        if live:
            sock.listen(8)
            listening.append(sock)
        else:
            sock.close()
        return number

    yield make
    for sock in listening:
        sock.close()


def wire(switcher, path, port: int) -> None:
    """Write what the package writes into a config, and its receipt."""
    proxy = f"http://127.0.0.1:{port}"
    env = {"HTTPS_PROXY": proxy, "https_proxy": proxy,
           "CSWAP_PIN_PORT": str(port), "KEEP": "1"}
    switcher._write_json(path, {"oauthAccount": who("2"), "env": env})
    receipt = pin._receipt(switcher, path)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    switcher._write_json(receipt, {
        MARK: ["HTTPS_PROXY", "https_proxy", "CSWAP_PIN_PORT"],
        f"{MARK}Saved": USERS_PROXY})


def assert_undone(path) -> None:
    assert read(path)["env"] == {**USERS_PROXY, "KEEP": "1"}
    assert read(path)["oauthAccount"] == who("1")


@pytest.mark.parametrize("verb", ["clear", "heal_only", "ensure"])
def test_a_dead_wiring_is_undone_and_only_a_clear_drops_the_record(switcher, port, verb):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    assert pin.run(switcher, None, **{verb: True}) == 0
    assert_undone(path)
    assert (pin.pinned_identity(switcher) is None) is (verb == "clear")


@pytest.mark.parametrize("verb", ["heal_only", "ensure"])
def test_a_serving_port_is_left_alone(switcher, port, verb):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port(live=True))
    before = path.read_bytes()
    assert pin.run(switcher, None, **{verb: True}) == 0
    assert path.read_bytes() == before


def test_of_two_configs_only_the_dead_one_is_undone(switcher, port, temp_home, monkeypatch):
    default = switcher._get_claude_config_path()
    session = temp_home / "session"
    session.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(session))
    wire(switcher, default, port())
    wire(switcher, session / ".claude.json", port(live=True))
    before = (session / ".claude.json").read_bytes()
    pin.run(switcher, None, ensure=True)
    assert read(default)["env"] == {**USERS_PROXY, "KEEP": "1"}
    assert (session / ".claude.json").read_bytes() == before


def test_a_held_lock_keeps_the_record_and_the_wiring(switcher, port, monkeypatch, capsys):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    before = path.read_bytes()
    (path.parent / (path.name + ".lock")).mkdir()
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    assert pin.run(switcher, None, clear=True) == 1
    assert "Could not remove" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert pin.pinned_identity(switcher) is not None


@pytest.mark.parametrize("pinned", [True, False])
def test_without_a_wiring_the_users_proxy_stays_and_nothing_is_written(switcher, port, pinned):
    """The receipt is stale: the user set their own proxy after the wiring."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    switcher._write_json(path, {"oauthAccount": who("1"), "env": USERS_PROXY})
    if not pinned:
        record(switcher).unlink()
    before = path.stat().st_mtime_ns
    for verb in ("ensure", "heal_only", "clear"):
        assert pin.run(switcher, None, **{verb: True}) == 0
    assert path.stat().st_mtime_ns == before


@pytest.mark.parametrize("kind", ["local", "shared", "everywhere"])
def test_the_record_goes_from_where_it_is_and_a_shared_one_stays(switcher, temp_home, kind):
    """A symlinked settings.json is one record for every host linking it."""
    if kind == "local":
        record(switcher).rename(record(switcher, "settings.local.json"))
    else:
        shared = temp_home / "shared.json"
        record(switcher).rename(shared)
        record(switcher).symlink_to(shared)
    assert pin.run(switcher, None, clear=True, everywhere=kind == "everywhere") == 0
    assert pin.pinned_identity(switcher) is None
    assert (pin._raw_pin_record(switcher) is not None) is (kind == "shared")


def test_a_record_that_fits_two_slots_leaves_the_name_alone(switcher):
    """One address in two slots, and a record naming neither organization."""
    address = who("2")["emailAddress"]
    data = read(switcher.sequence_file)
    data["accounts"]["1"]["email"] = address
    switcher._write_json(switcher.sequence_file, data)
    record(switcher).write_text(
        json.dumps({"remoteControl": {"pinnedEmail": address}}))
    path = switcher._get_claude_config_path()
    signed_in = {"emailAddress": address, "accountUuid": "uuid-elsewhere"}
    switcher._write_json(path, {"oauthAccount": signed_in})
    pin.run(switcher, None, clear=True)
    assert read(path)["oauthAccount"] == signed_in


def test_a_clear_the_package_only_reports_done_is_finished_here(switcher, port, monkeypatch):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())

    def clear_pin(switcher, everywhere=False):
        record(switcher).unlink()
        return True, "done"

    stand_in(monkeypatch, clear_pin=clear_pin)
    pin.run(switcher, None, clear=True)
    assert read(path)["env"] == {**USERS_PROXY, "KEEP": "1"}


@pytest.mark.parametrize("healed", [True, False])
def test_ensure_takes_the_packages_false_as_final(switcher, port, monkeypatch, healed):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    stand_in(monkeypatch, heal_pin=lambda _s, **_kw: (healed, "x"))
    pin.run(switcher, None, ensure=True)
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is not healed


@pytest.mark.parametrize("answer", [("OK", "serving"), None])
def test_state_is_the_packages_verdict_else_one_word(switcher, monkeypatch, capsys, answer):
    stand_in(monkeypatch, pin_state=lambda _s: answer)
    assert pin.run(switcher, None, state=True) == 0
    assert capsys.readouterr().out == ("OK\n" if answer else "NOT-OK\n")


def pin_command(*argv: str) -> int:
    with patch.object(sys, "argv", ["cswap", "pin", *argv]), \
            pytest.raises(SystemExit) as exit_:
        cli.main()
    return exit_.value.code


@pytest.fixture(params=["absent", "broken", "windows"])
def unusable(request, switcher, monkeypatch) -> str:
    if request.param == "broken":
        stand_in(monkeypatch)
        monkeypatch.delattr(sys.modules["cswap_pin"], "proxy")
        monkeypatch.setitem(sys.modules, "cswap_pin.proxy", None)
    elif request.param == "windows":
        monkeypatch.setattr(sys, "platform", "win32")
    return request.param


def test_without_a_usable_package_only_the_undo_answers(unusable, switcher, port, capsys):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    assert pin_command("2") == 1
    said = capsys.readouterr()
    assert {"absent": "claude-swap[pin]", "broken": "not usable",
            "windows": "not available on Windows"}[unusable] in said.out + said.err
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")
    if unusable != "windows":
        assert_undone(path)
        assert pin_command("--clear") == 0
        assert pin.pinned_identity(switcher) is None


def command_args(argv, *, prog):
    return argparse.Namespace(argv=argv, prog=prog, debug=False,
                              ensure="--ensure" in argv)


def test_the_package_parses_and_runs_the_command(switcher, monkeypatch):
    seen = []
    stand_in(monkeypatch, command_args=command_args,
             command=lambda _s, args: seen.append(args) or 3)
    assert pin_command("2", "--anything") == 3
    assert seen[0].argv == ["2", "--anything"]
    assert seen[0].prog.endswith(" pin")


@pytest.mark.parametrize("fault", ["root", "switcher", "command"])
def test_ensure_is_silent_whatever_fails(switcher, monkeypatch, capsys, fault):
    def boom(*_a, **_kw):
        raise RuntimeError("boom")

    stand_in(monkeypatch, command_args=command_args,
             command=boom if fault == "command" else lambda _s, _a: 1)
    if fault == "root":
        monkeypatch.setattr("os.geteuid", lambda: 0, raising=False)
        monkeypatch.setattr(ClaudeAccountSwitcher, "_is_running_in_container",
                            lambda _s: False)
    elif fault == "switcher":
        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", boom)
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("answer", [None, {"A": "b"}])
def test_a_launch_the_package_did_not_route_undoes_a_dead_wiring(switcher, port, monkeypatch, answer):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    stand_in(monkeypatch, launch_env=lambda _s, env: answer)
    with patch("os.execvpe", side_effect=SystemExit(0)), pytest.raises(SystemExit):
        SessionManager(switcher)._exec("claude", [], {})
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is (answer is not None)


@pytest.mark.parametrize("org", ["org-2", "org-other"])
def test_removing_the_pinned_account_clears_the_pin(switcher, org):
    """The same address in another organization is another account."""
    record(switcher).write_text(json.dumps({"remoteControl": {
        "pinnedEmail": who("2")["emailAddress"], "pinnedOrganizationUuid": org}}))
    switcher.remove_account("2", assume_yes=True)
    assert (pin.pinned_identity(switcher) is None) is (org == "org-2")
    assert "2" not in read(switcher.sequence_file)["accounts"]


@pytest.mark.parametrize("held", [False, True])
def test_purge_takes_the_wiring_first_and_names_what_survives(
        switcher, port, monkeypatch, capsys, held):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    if held:
        (path.parent / (path.name + ".lock")).mkdir()
        monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    monkeypatch.setattr("builtins.input", lambda *_a: "y")
    switcher.purge()
    out = capsys.readouterr().out
    assert not switcher.backup_dir.exists()
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is held
    assert (str(path) in out and "CSWAP_PIN_PORT" in out) is held


@pytest.mark.parametrize("url, trusted", [
    ("https://api.anthropic.com/api/oauth/usage", True),
    (oauth.OAUTH_TOKEN_URL, False),
])
def test_only_the_api_host_takes_the_packages_tls_context(
        real_open_no_redirect, monkeypatch, url, trusted):
    context = oauth.ssl.create_default_context()
    stand_in(monkeypatch, client_ssl_context=lambda: context)
    with patch("urllib.request.build_opener") as build:
        build.return_value.open.return_value = "answer"
        try:
            oauth.open_no_redirect(oauth.urllib.request.Request(url), timeout=0.1)
        except OSError:
            pass
    used = [h._context for call in build.call_args_list
            for h in call.args if hasattr(h, "_context")]
    assert (used == [context]) is trusted
