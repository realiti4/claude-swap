"""``cswap pin``, and the undo of the wiring the ``cswap_pin`` package writes."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from contextlib import nullcontext
from functools import partial
from unittest.mock import patch

import pytest

from claude_swap import claude_locks, cli, oauth, pin, signin
from claude_swap.credentials import ActiveCredentials
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.locking import FileLock
from claude_swap.session import SessionManager
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.transfer import export_accounts, import_accounts
from tests.test_pin_package import launched_env, stand_in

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


PROXY_KEYS = ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"]


def wire(switcher, path, port: int) -> None:
    """Write what the package writes into a config, and its receipt."""
    wired = dict.fromkeys(PROXY_KEYS, f"http://127.0.0.1:{port}") | {
        "NODE_EXTRA_CA_CERTS": str(switcher.backup_dir / "pin-proxy" / "ca.pem"),
        "CSWAP_PIN_PORT": str(port)}
    switcher._write_json(
        path, {"oauthAccount": who("2"), "env": wired | {"KEEP": "1"}})
    receipt = pin._receipt(switcher, path)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    switcher._write_json(
        receipt, {MARK: list(wired), f"{MARK}Saved": USERS_PROXY})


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


def sign_in(switcher, num: str, **ids) -> None:
    """The login of the profile this terminal reads becomes ``num``'s."""
    switcher._write_credentials(json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}", **ids}}))


def sign_out(switcher) -> None:
    """Drop that login from wherever this platform keeps it: on macOS the
    Keychain, with no credentials file to unlink."""
    switcher._store._clear_oauth_credential()
    assert not switcher._read_credentials()


def add_third_slot(switcher) -> None:
    email = who("3")["emailAddress"]
    switcher._write_account_credentials("3", email, json.dumps({"claudeAiOauth": {
        "accessToken": "sk-3", "refreshToken": "rt-3"}}))
    switcher._write_account_config(
        "3", email, json.dumps({"oauthAccount": who("3")}))
    data = read(switcher.sequence_file)
    data["accounts"]["3"] = {
        "email": email, "uuid": "uuid-3", "organizationUuid": "org-3"}
    data["sequence"].append(3)
    switcher._write_json(switcher.sequence_file, data)


def sign_in_elsewhere(switcher, monkeypatch, profile, signed_in="3") -> None:
    """Add a third slot, then read ``profile``, signed in as ``signed_in``.
    ``cswap add`` under a second profile records its slot as the active one."""
    add_third_slot(switcher)
    data = read(switcher.sequence_file) | {"activeAccountNumber": 3}
    switcher._write_json(switcher.sequence_file, data)
    profile.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    sign_in(switcher, signed_in)


def one_answer_package(switcher, monkeypatch, *paths) -> None:
    """A package that drops the wiring of each of ``paths`` and the record, and
    writes the one answer it is given over this terminal's name without
    looking."""
    def clear_pin(switcher, everywhere=False):
        answer = pin._live_login_for_config(switcher)
        for path in paths:
            raw = read(path) | {"env": {**USERS_PROXY, "KEEP": "1"}}
            if answer and path == switcher._get_claude_config_path():
                raw["oauthAccount"] = answer
            switcher._write_json(path, raw)
        record(switcher).unlink()
        return True, "done"

    stand_in(monkeypatch, clear_pin=clear_pin)


def test_of_two_configs_only_the_dead_one_is_undone(switcher, port, temp_home, monkeypatch):
    default = switcher._get_claude_config_path()
    profile = temp_home / "profile"
    sign_in_elsewhere(switcher, monkeypatch, profile)
    wire(switcher, default, port())
    wire(switcher, profile / ".claude.json", port(live=True))
    before = (profile / ".claude.json").read_bytes()
    pin.run(switcher, None, ensure=True)
    assert_undone(default)
    assert (profile / ".claude.json").read_bytes() == before


@pytest.mark.parametrize("verb, package", [
    ("clear", False), ("ensure", False), ("clear", True)])
@pytest.mark.parametrize("session, signed_in", [
    (False, "3"), (False, "nobody"), (True, "3"), (True, "2")])
def test_each_config_takes_the_name_of_its_own_login(
        switcher, port, temp_home, monkeypatch, capsys, verb, package, session,
        signed_in):
    """A second profile or a session profile, with the pin on slot 2. A login
    that nothing names leaves its config as it is, and a clear says so."""
    default = switcher._get_claude_config_path()
    profile = (switcher.backup_dir / "sessions" / "2" if session
               else temp_home / "profile")
    sign_in_elsewhere(switcher, monkeypatch, profile, signed_in)
    paths = default, profile / ".claude.json"
    for path in paths:
        wire(switcher, path, port())
    if package:
        one_answer_package(switcher, monkeypatch, *paths)
    left = signed_in == "nobody" and verb == "clear"
    assert pin.run(switcher, None, **{verb: True}) == 0
    assert read(default)["oauthAccount"] == who("1")
    assert read(paths[1])["oauthAccount"] == who(
        "2" if signed_in == "nobody" else signed_in)
    assert ("still names" in capsys.readouterr().out) is left
    assert (pin.pinned_identity(switcher) is not None) is (verb == "ensure")


def remembering_package(switcher, monkeypatch, *paths) -> list:
    """`one_answer_package`, which also remembers the pinned name for as long
    as its memo is there, as a switch asks it. Returns the clears it ran."""
    memo = switcher.backup_dir / "pin-proxy" / "pin-identity.json"
    memo.parent.mkdir(exist_ok=True)
    memo.write_text(json.dumps(who("2")))
    one_answer_package(switcher, monkeypatch, *paths)
    proxy = sys.modules["cswap_pin.proxy"]
    asked, clear = [], proxy.clear_pin
    proxy.clear_pin = lambda *args: asked.append(args) or clear(*args)
    proxy.remembered_pin_identity = (
        lambda _certdir: read(memo) if memo.exists() else None)
    return asked


def says(num: str) -> dict:
    """The server's profile of ``num``'s login."""
    return {"uuid": f"uuid-{num}", "email": f"user{num}@example.com",
            "organizationUuid": f"org-{num}"}


def server(monkeypatch, answers: dict) -> list:
    """``answers`` is ``{access token: profile}``; any other token gets no
    answer. Returns the tokens asked about."""
    asked = []
    monkeypatch.setattr(
        oauth, "fetch_oauth_profile",
        lambda token: asked.append(token) or answers.get(token))
    return asked


STILL_NAMED = (
    "still names the pinned account as logged in", "until a switch", "`/login`")
RECEIPT_UNDO = {**USERS_PROXY, "KEEP": "1"}


@pytest.mark.parametrize("way", ["switch", "renewed", "its backup"])
@pytest.mark.parametrize("package", [False, True])
def test_a_clear_takes_effect_over_a_login_that_says_nothing(
        switcher, port, temp_home, monkeypatch, capsys, package, way):
    """One profile. A second one left slot 3 recorded as active, slot 1's
    login, without ids, has been rotated past its backup, and no answer
    comes."""
    path = switcher._get_claude_config_path()
    sign_in_elsewhere(switcher, monkeypatch, temp_home / "profile")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    sign_in(switcher, "rotated")
    wire(switcher, path, port())
    memo = switcher.backup_dir / "pin-proxy" / "pin-identity.json"
    if package:
        remembering_package(switcher, monkeypatch, path)
    server(monkeypatch, {})

    assert pin.run(switcher, None, clear=True) == 0
    said = capsys.readouterr().out
    for named in (str(path), *STILL_NAMED):
        assert named in said
    assert "cannot tell" not in said
    assert "another `cswap pin --clear`" not in said  # it would prove nothing
    assert read(path)["oauthAccount"] == who("2")
    assert read(path)["env"] == RECEIPT_UNDO
    assert pin._raw_pin_record(switcher) is None
    assert not memo.exists()

    if way == "switch":
        switcher.switch_to("1")
    else:
        # A second clear has no record: the accounts pinned here say which name.
        if way == "renewed":
            sign_in(switcher, "renewed")
            server(monkeypatch, {"sk-renewed": says("1")})
        else:
            sign_in(switcher, "1")
        assert pin.run(switcher, None, clear=True) == 0
        assert "still names" not in capsys.readouterr().out
    assert read(path)["oauthAccount"] == who("1")


@pytest.mark.parametrize("stored", ["2", "3"])
def test_a_stored_config_that_names_another_account_gives_no_name(
        switcher, port, stored):
    add_third_slot(switcher)
    switcher._write_account_config(
        "1", who("1")["emailAddress"],
        json.dumps({"oauthAccount": who(stored)}))
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == who("1")


def test_a_name_that_is_the_logins_own_is_not_rewritten(switcher):
    """A second clear over an account pinned before and since signed in to."""
    assert pin.run(switcher, None, clear=True) == 0
    path = switcher._get_claude_config_path()
    own = who("2") | {"organizationRole": "admin"}
    switcher._write_json(path, {"oauthAccount": own})
    sign_in(switcher, "2")
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == own


def one_person(switcher, blank: str | None) -> dict:
    """Slot 1, live, is slot 2's person in another organization, and ``blank``
    is the slot of the two that records none. The config names slot 2, the
    pin. ``{slot: its identity}``."""
    data = read(switcher.sequence_file)
    names = {}
    for num in ("1", "2"):
        org = "" if num == blank else f"org-{num}"
        names[num] = who("2") | {"organizationUuid": org}
        if not org:
            del names[num]["organizationUuid"]
        data["accounts"][num] |= {
            "email": names[num]["emailAddress"], "uuid": "uuid-2",
            "organizationUuid": org}
        switcher._write_account_config(
            num, names[num]["emailAddress"],
            json.dumps({"oauthAccount": names[num]}))
        switcher._write_account_credentials(
            num, names[num]["emailAddress"], json.dumps({"claudeAiOauth": {
                "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}"}}))
    switcher._write_json(switcher.sequence_file, data)
    record(switcher).write_text(json.dumps({"remoteControl": {
        "pinnedEmail": names["2"]["emailAddress"],
        "pinnedOrganizationUuid": names["2"].get("organizationUuid", "")}}))
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": names["2"]})
    return names


@pytest.mark.parametrize("removed", [False, True])
@pytest.mark.parametrize("blank", ["1", "2", None])
def test_one_persons_other_organization_gets_its_own_name(
        switcher, capsys, blank, removed):
    names = one_person(switcher, blank)
    if removed:
        switcher.remove_account("2", assume_yes=True)
    else:
        assert pin.run(switcher, None, clear=True) == 0
    assert read(switcher._get_claude_config_path())["oauthAccount"] == names["1"]
    assert "still names" not in capsys.readouterr().out


def test_a_name_left_after_the_pinned_row_went_is_said(
        switcher, monkeypatch, capsys):
    """The row is gone and the record still stands, so only the organization
    tells the pin's name from the login's."""
    one_person(switcher, "1")
    data = read(switcher.sequence_file)
    del data["accounts"]["2"]
    data["sequence"] = [1]
    switcher._write_json(switcher.sequence_file, data)
    path = switcher._get_claude_config_path()
    (path.parent / (path.name + ".lock")).mkdir()
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    assert pin.run(switcher, None, clear=True) == 0
    assert "still names" in capsys.readouterr().out


def test_the_package_runs_after_the_undo_so_a_changed_proxy_stays(
        switcher, port, monkeypatch):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    mine = "http://mine.example.com:8080"
    raw = read(path)
    raw["env"]["HTTPS_PROXY"] = mine
    switcher._write_json(path, raw)

    def clear_pin(switcher, everywhere=False):
        # As 0.1.446 does: every key its receipt lists goes, and what they
        # displaced comes back.
        receipt = read(pin._receipt(switcher, path))
        if receipt[MARK]:
            raw = read(path)
            env = {k: v for k, v in raw["env"].items() if k not in receipt[MARK]}
            raw["env"] = env | receipt[f"{MARK}Saved"]
            switcher._write_json(path, raw)
        record(switcher).unlink()
        return True, "done"

    stand_in(monkeypatch, clear_pin=clear_pin)
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["env"] == {"HTTPS_PROXY": mine, "KEEP": "1"}


def test_the_package_is_not_asked_over_what_the_undo_left(
        switcher, port, monkeypatch):
    """Its own undo goes by the receipt and takes a proxy set since."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    (path.parent / (path.name + ".lock")).mkdir()
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    asked = []
    stand_in(monkeypatch, clear_pin=lambda *a: asked.append(a))
    pin.run(switcher, None, clear=True)
    assert asked == []
    assert pin._raw_pin_record(switcher) is None


@pytest.mark.parametrize("config", ["without the wiring", "gone"])
def test_a_leftover_receipt_is_emptied_before_the_package_is_asked(
        switcher, port, monkeypatch, config):
    """A write cut short between the two files leaves one. 0.1.446 removes
    every key a receipt lists, so it must not see this one."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    if config == "gone":
        path.unlink()
    else:
        switcher._write_json(path, {"oauthAccount": who("1"), "env": USERS_PROXY})
    seen = []
    stand_in(monkeypatch, clear_pin=lambda *_a: seen.append(
        read(pin._receipt(switcher, path))))
    assert pin.run(switcher, None, clear=True) == 0
    assert seen == [{MARK: []}]


@pytest.mark.parametrize("stuck", ["the pin record", "pin-identity.json"])
def test_what_still_leads_to_the_pin_is_said_whatever_else_failed(
        switcher, port, monkeypatch, capsys, stuck):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    (path.parent / (path.name + ".lock")).mkdir()
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    if stuck == "pin-identity.json":
        (switcher.backup_dir / "pin-proxy" / stuck).mkdir(parents=True)
    else:
        def refuse(*_a):
            raise OSError("read-only")

        monkeypatch.setattr(pin, "_drop_record", refuse)
    assert pin.run(switcher, None, clear=True) == 1
    said = capsys.readouterr().out
    for named in (stuck, str(path), "still leads to the pin", "CSWAP_PIN_PORT"):
        assert named in said


def test_a_config_that_cannot_be_read_is_named(switcher, port, capsys):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    path.write_text("{")
    assert pin.run(switcher, None, clear=True) == 1
    said = capsys.readouterr().out
    assert str(path) in said and "run `cswap pin --clear` again" in said
    assert pin._raw_pin_record(switcher) is None


def test_purge_says_nothing_of_a_name_the_server_confirmed(
        switcher, port, monkeypatch, capsys):
    wire(switcher, switcher._get_claude_config_path(), port())
    sign_in(switcher, "2new")
    asked = server(monkeypatch, {"sk-2new": says("2")})
    monkeypatch.setattr("builtins.input", lambda *_a: "y")
    switcher.purge()
    assert "still named" not in capsys.readouterr().out
    assert asked == ["sk-2new"]


@pytest.mark.parametrize("package", [False, True])
@pytest.mark.parametrize("answer, named", [
    # The slot's stored config, which holds more than the answer does.
    (says("1"), {**who("1"), "organizationName": "One"}),
    # No slot's account.
    (says("9"), who("9")),
    # A slot's address, now another account's.
    ({**says("1"), "uuid": "uuid-new"}, {**who("1"), "accountUuid": "uuid-new"}),
])
def test_a_clear_takes_the_servers_word_for_a_login_that_does_not_say(
        switcher, port, monkeypatch, package, answer, named):
    path = switcher._get_claude_config_path()
    switcher._write_account_config("1", "user1@example.com", json.dumps(
        {"oauthAccount": {**who("1"), "organizationName": "One"}}))
    wire(switcher, path, port())
    sign_in(switcher, "rotated")
    ran = remembering_package(switcher, monkeypatch, path) if package else []
    memo = switcher.backup_dir / "pin-proxy" / "pin-identity.json"
    memo.parent.mkdir(exist_ok=True)
    memo.write_text(json.dumps(who("2")))
    asked = server(monkeypatch, {"sk-rotated": answer})

    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == named
    assert read(path)["env"] == {**USERS_PROXY, "KEEP": "1"}
    assert pin._raw_pin_record(switcher) is None
    assert not memo.exists()
    assert asked == ["sk-rotated"]
    assert len(ran) == package


def test_the_pinned_accounts_own_rotated_login_finishes_a_clear(
        switcher, port, monkeypatch):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    sign_in(switcher, "2new")
    server(monkeypatch, {"sk-2new": says("2")})
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == who("2")
    assert pin._raw_pin_record(switcher) is None


@pytest.mark.parametrize("package", [False, True])
@pytest.mark.parametrize("session", [False, True])
def test_two_configs_that_do_not_say_each_get_their_own_answer(
        switcher, port, temp_home, monkeypatch, package, session):
    default = switcher._get_claude_config_path()
    sign_in(switcher, "rotated")
    profile = (switcher.backup_dir / "sessions" / "2" if session
               else temp_home / "profile")
    sign_in_elsewhere(switcher, monkeypatch, profile, "other")
    paths = default, profile / ".claude.json"
    for path in paths:
        wire(switcher, path, port())
    if package:
        one_answer_package(switcher, monkeypatch, *paths)
    asked = server(
        monkeypatch, {"sk-rotated": says("1"), "sk-other": says("3")})

    assert pin.run(switcher, None, clear=True) == 0
    assert [read(path)["oauthAccount"] for path in paths] == [who("1"), who("3")]
    assert pin._raw_pin_record(switcher) is None
    assert sorted(asked) == ["sk-other", "sk-rotated"]


@pytest.mark.parametrize("answer", [
    {**says("1"), "email": None}, {**says("1"), "email": ""},
    {**says("1"), "organizationUuid": None},
])
def test_an_answer_that_proves_nothing_names_nobody(
        switcher, port, monkeypatch, capsys, answer):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    sign_in(switcher, "rotated")
    asked = server(monkeypatch, {"sk-rotated": answer})
    assert pin.run(switcher, None, clear=True) == 0
    said = capsys.readouterr().out
    for named in STILL_NAMED:
        assert named in said
    assert asked == ["sk-rotated"]
    assert read(path)["oauthAccount"] == who("2")
    assert pin._raw_pin_record(switcher) is None


# The pinned account's answer writes nothing new, and is void all the same.
@pytest.mark.parametrize("answered", ["1", "2"])
def test_a_sign_in_after_the_answer_voids_it(
        switcher, port, monkeypatch, capsys, answered):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    sign_in(switcher, "rotated")
    asked = []

    def fetch(token):
        asked.append(token)
        sign_in(switcher, "later")
        return says(answered)

    monkeypatch.setattr(oauth, "fetch_oauth_profile", fetch)
    assert pin.run(switcher, None, clear=True) == 0
    assert "still names" in capsys.readouterr().out
    assert asked == ["sk-rotated"]
    assert read(path)["oauthAccount"] == who("2")


@pytest.mark.parametrize("default_login", ["1", "rotated"])
# "profile" is this terminal's own ``CLAUDE_CONFIG_DIR``.
@pytest.mark.parametrize("store", [None, "", "profile", "store"])
def test_a_store_variable_leaves_no_login_to_be_read_for_another_profile(
        switcher, port, temp_home, monkeypatch, capsys, store, default_login):
    """Defined and empty, it selects the default profile's store for every
    config. Non-empty, it names a store of its own."""
    default = switcher._get_claude_config_path()
    sign_in(switcher, default_login)
    profile = temp_home / "profile"
    sign_in_elsewhere(switcher, monkeypatch, profile, "other")
    paths = default, profile / ".claude.json"
    for path in paths:
        wire(switcher, path, port())
    if store is not None:
        monkeypatch.setenv(
            "CLAUDE_SECURESTORAGE_CONFIG_DIR",
            store and str(temp_home / store))
    asked = server(
        monkeypatch, {"sk-rotated": says("1"), "sk-other": says("3")})
    sent = ["sk-rotated"] if default_login == "rotated" else []
    named = ["1", "3"] if store is None else ["1", "2"] if not store else ["2", "2"]

    assert pin.run(switcher, None, clear=True) == 0
    assert [read(path)["oauthAccount"] for path in paths] == [
        who(num) for num in named]
    assert sorted(asked) == sorted(
        sent + ["sk-other"] if store is None else sent if not store else [])
    assert ("still names" in capsys.readouterr().out) is (store is not None)

    # A second clear, without the variable.
    if store is not None:
        monkeypatch.delenv("CLAUDE_SECURESTORAGE_CONFIG_DIR")
        assert pin.run(switcher, None, clear=True) == 0
        assert [read(path)["oauthAccount"] for path in paths] == [
            who("1"), who("3")]


@pytest.mark.parametrize("verb, case", [
    ("clear", "the login says"),
    ("clear", "no pin"),
    ("clear", "another name"),
    ("clear", "another credential store"),
    # A fallback file behind a locked Keychain can hold an older login.
    ("clear", "a stale read"),
    ("ensure", "rotated"),
    ("ensure", "the package heals"),
    ("heal_only", "rotated"),
    ("heal_only", "the package heals"),
])
def test_no_request_is_sent(
        switcher, port, temp_home, monkeypatch, capsys, verb, case):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    if case != "the login says":
        sign_in(switcher, "rotated")
    if case == "no pin":
        record(switcher).unlink()
    if case == "another name":
        switcher._write_json(path, read(path) | {"oauthAccount": who("9")})
    if case == "another credential store":
        monkeypatch.setenv(
            "CLAUDE_SECURESTORAGE_CONFIG_DIR", str(temp_home / "store"))
    if case == "a stale read":
        stale = switcher._read_active_credentials()._replace(degraded=True)
        monkeypatch.setattr(switcher, "_read_active_credentials", lambda: stale)
    if case == "the package heals":
        stand_in(monkeypatch, heal_pin=lambda _s, **_kw: (
            pin._live_login_for_config(switcher) is not None, "x"))
    asked = server(monkeypatch, {"sk-rotated": says("1")})
    pin.run(switcher, None, **{verb: True})
    assert asked == []
    if case == "another credential store":
        assert read(path)["oauthAccount"] == who("2")
        assert "still names" in capsys.readouterr().out


def test_a_name_that_could_not_be_written_after_the_record_went_is_said(
        switcher, monkeypatch, capsys):
    """The login says whose the config is, and its lock is held."""
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("2")})
    (path.parent / (path.name + ".lock")).mkdir()
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    stand_in(monkeypatch,
             clear_pin=lambda _s, _e=False: (record(switcher).unlink(), "done"))
    assert pin.run(switcher, None, clear=True) == 0
    said = capsys.readouterr().out
    assert "still names the pinned account" in said
    assert "another `cswap pin --clear`" in said

    (path.parent / (path.name + ".lock")).rmdir()
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == who("1")


def test_removing_the_pinned_account_goes_through_a_clear_that_names_nobody(
        switcher, port, capsys):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    sign_in(switcher, "rotated")

    switcher.remove_account("2", assume_yes=True)
    assert "still names the pinned account" in capsys.readouterr().out
    assert "2" not in read(switcher.sequence_file)["accounts"]
    assert pin._raw_pin_record(switcher) is None
    assert "CSWAP_PIN_PORT" not in read(path)["env"]

    # No slot has the name left, so a plain switch to the live slot rewrites it.
    switcher.switch_to("1")
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == who("1")
    assert pin._raw_pin_record(switcher) is None


def left_by_a_clear(switcher, port, monkeypatch, login: str, **claims) -> None:
    """``login`` is signed in and the server says nothing: the clear leaves the
    config naming slot 2, the old pin."""
    add_third_slot(switcher)
    sign_in(switcher, login, **claims)
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    server(monkeypatch, {})
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == who("2")


@pytest.mark.parametrize("slot", [None, 2])
# A third account's new login, and the old pin's own.
@pytest.mark.parametrize("login, owner", [("3x", "3"), ("2x", "2")])
def test_add_after_a_clear_asks_whose_login_the_left_name_covers(
        switcher, port, monkeypatch, login, owner, slot):
    left_by_a_clear(switcher, port, monkeypatch, login)
    before = {num: stored(switcher, num) for num in "123"}

    with pytest.raises(ClaudeSwitchError) as refused:
        switcher.add_account(slot=slot, assume_yes=True)

    assert {num: stored(switcher, num) for num in "123"} == before
    said = str(refused.value)
    assert "pinned here before" in said
    assert "run the command again when the server can be reached" in said
    assert "cswap pin" not in said

    server(monkeypatch, {f"sk-{login}": says(owner)})
    switcher.add_account()
    after = {num: stored(switcher, num) for num in "123"}
    assert f"rt-{login}" in after.pop(owner)
    assert after == {num: before[num] for num in after}


def test_add_takes_a_left_name_that_the_stored_login_shows(
        switcher, port, monkeypatch):
    left_by_a_clear(switcher, port, monkeypatch, "2")
    switcher.add_account()
    assert read(switcher.sequence_file)["activeAccountNumber"] == 2


def test_an_add_judges_a_left_name_by_this_profiles_login_alone(
        switcher, temp_home, monkeypatch):
    """Reading the default profile from another swaps ``CLAUDE_CONFIG_DIR``
    under the TUI's other threads."""
    sign_in_elsewhere(switcher, monkeypatch, temp_home / "profile")
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("3")})
    switcher._write_json(switcher.sequence_file, read(switcher.sequence_file) | {
        "everPinned": [["uuid-3", "org-3"]]})
    other = []
    monkeypatch.setattr(SessionManager, "_default_login_account",
                        lambda *_a: other.append(1))
    switcher.add_account()
    assert other == []


@pytest.mark.parametrize("then", ["add", "clear"])
@pytest.mark.parametrize("pinned", ["a token", "no organization in its row"])
def test_a_name_the_clear_leaves_is_known_afterwards(
        switcher, port, monkeypatch, pinned, then):
    """The row has no account id (`cswap add-token`), or no organization where
    Claude Code has filled one into the config."""
    data = read(switcher.sequence_file)
    data["accounts"]["2"]["organizationUuid"] = ""
    named = who("2")
    if pinned == "a token":
        data["accounts"]["2"]["uuid"] = ""
        named = {"emailAddress": named["emailAddress"], "accountUuid": "",
                 "organizationUuid": None}
        switcher._write_account_config(
            "2", named["emailAddress"], json.dumps({"oauthAccount": named}))
    switcher._write_json(switcher.sequence_file, data)
    record(switcher).write_text(json.dumps({"remoteControl": {
        "pinnedEmail": named["emailAddress"]}}))
    add_third_slot(switcher)
    sign_in(switcher, "3x")
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    switcher._write_json(path, read(path) | {"oauthAccount": named})
    server(monkeypatch, {})
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == named

    if then == "add":
        with pytest.raises(ClaudeSwitchError, match="pinned here before"):
            switcher.add_account()
    else:
        server(monkeypatch, {"sk-3x": says("3")})
        assert pin.run(switcher, None, clear=True) == 0
        assert read(path)["oauthAccount"] == who("3")


def test_a_clear_starts_no_roster_for_the_name_it_leaves(switcher, port, capsys):
    """A pin record can come with a settings file from another machine."""
    switcher.sequence_file.unlink()
    wire(switcher, switcher._get_claude_config_path(), port())
    sign_in(switcher, "rotated")
    assert pin.run(switcher, None, clear=True) == 0
    assert "still names" in capsys.readouterr().out
    assert not switcher.sequence_file.exists()


def pin_args(argv, *, prog):
    return argparse.Namespace(account=argv[0], debug=False)


@pytest.mark.parametrize("case, recorded, after", [
    # A number that another account has taken since it was recorded.
    ("number taken", 2, 1),
    ("second profile", 3, 1),
    # The tokens Claude Code empties when a refresh is rejected.
    ("signed out", 2, 2),
    ("a login of no slot", 2, 2),
    ("pinned already", 2, 2),
])
def test_setting_a_first_pin_records_the_login_in_use(
        switcher, temp_home, monkeypatch, capsys, case, recorded, after):
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("1")})
    if case == "second profile":
        sign_in_elsewhere(switcher, monkeypatch, temp_home / "profile")
    # Listed already, so that only the recorded slot can change the roster.
    data = read(switcher.sequence_file) | {
        "activeAccountNumber": recorded, "everPinned": [["uuid-2", "org-2"]]}
    switcher._write_json(switcher.sequence_file, data)
    if case != "pinned already":
        record(switcher).write_text("{}")
    if case == "signed out":
        switcher._write_credentials(json.dumps(
            {"claudeAiOauth": {"accessToken": "", "refreshToken": ""}}))
    if case == "a login of no slot":
        sign_in(switcher, "stranger")
        switcher._write_json(path, {"oauthAccount": {
            "emailAddress": "someone@example.org", "accountUuid": "uuid-s"}})
    files = record(switcher), path, switcher.sequence_file
    before = [file.read_bytes() for file in files]
    ran = []
    stand_in(monkeypatch, command_args=pin_args,
             command=lambda _s, args: ran.append(args.account) or 0)

    assert pin_command("2") == 0
    assert ran == ["2"]
    if after == recorded:
        assert [file.read_bytes() for file in files] == before
    else:
        assert read(switcher.sequence_file)["activeAccountNumber"] == after


def pinning_package(monkeypatch, command) -> None:
    stand_in(monkeypatch, command_args=pin_args, command=command)


@pytest.mark.parametrize("ending", ["returns 1", "raises"])
@pytest.mark.parametrize("configs", [1, 2])
def test_a_first_pin_that_does_not_start_leaves_the_configs_their_names(
        switcher, port, temp_home, monkeypatch, capsys, configs, ending):
    """The package names the pinned account and wires before its proxy starts,
    and drops the record when it does not. Slot 1's login, without ids, has
    been rotated past its backup: only its config says whose it is."""
    record(switcher).write_text("{}")
    paths = [switcher._get_claude_config_path()]
    switcher._write_json(paths[0], {"oauthAccount": who("1")})
    sign_in(switcher, "rotated")
    if configs == 2:
        profile = temp_home / "profile"
        sign_in_elsewhere(switcher, monkeypatch, profile)
        paths.append(profile / ".claude.json")
        switcher._write_json(paths[1], {"oauthAccount": who("3")})
    names = [read(path)["oauthAccount"] for path in paths]

    def fails(switcher, _args):
        for path in paths:
            wire(switcher, path, port())
        if ending == "raises":
            raise RuntimeError("the proxy did not start")
        print("no proxy is running")
        return 1

    pinning_package(monkeypatch, fails)
    assert pin_command("2") == 1
    said = capsys.readouterr()
    assert ("the proxy did not start" if ending == "raises"
            else "no proxy is running") in said.out + said.err
    assert "may still name" not in said.out + said.err
    assert [read(path)["oauthAccount"] for path in paths] == names
    for path in paths:
        assert read(path)["env"] == {**USERS_PROXY, "KEEP": "1"}

    pinning_package(monkeypatch, lambda _s, _a: 0)
    assert pin_command("2") == 0
    assert read(switcher.sequence_file)["activeAccountNumber"] == 1


def failed_first_pin(
        switcher, monkeypatch, capsys, fails, *, on_windows=False) -> str:
    """``cswap pin 2`` over a package that runs ``fails`` and returns 1.
    What it wrote to stderr."""
    pinning_package(monkeypatch, lambda _s, _a: fails() or 1)
    assert pin_command("2", on_windows=on_windows) == 1
    return capsys.readouterr().err


NOT_PUT_BACK = ("may still name", "/login", "cswap switch <num> --force",
                "which may be older than the one in use", "before another `cswap pin`")


def test_a_switch_during_a_first_pin_keeps_the_new_logins_name(
        switcher, port, monkeypatch, capsys):
    """The package waits for its proxy with the record standing, so a switch in
    that time installs its own login and writes the pinned name."""
    pinned = record(switcher).read_text()
    record(switcher).write_text("{}")
    add_third_slot(switcher)
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("1")})

    def switches(_switcher, _args):
        record(switcher).write_text(pinned)
        wire(switcher, path, port())
        switcher.switch_to("3")
        assert read(path)["oauthAccount"] == who("2")
        record(switcher).write_text("{}")
        return 1

    stand_in(
        monkeypatch, command_args=pin_args, command=switches,
        remembered_pin_identity=lambda _certdir: (
            who("2") if pin.pinned_identity(switcher) else None))
    assert pin_command("2") == 1
    assert read(path)["oauthAccount"] == who("3")
    assert read(switcher.sequence_file)["activeAccountNumber"] == 3
    assert "may still name" not in capsys.readouterr().err


def test_a_failed_first_pin_on_a_signed_out_machine_leaves_no_name(
        switcher, port, monkeypatch, capsys):
    """``/logout`` removes the name with the login, and the package's write is
    then the only name there: under it no switch goes through."""
    record(switcher).write_text("{}")
    sign_out(switcher)
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {})

    said = failed_first_pin(
        switcher, monkeypatch, capsys, lambda: wire(switcher, path, port()))
    assert "oauthAccount" not in read(path)
    assert read(path)["env"] == {**USERS_PROXY, "KEEP": "1"}
    assert "may still name" not in said
    switcher.switch_to("1")
    assert read(path)["oauthAccount"] == who("1")


@pytest.mark.parametrize("login", ["1", "rotated", "signed out"])
@pytest.mark.parametrize("fault", ["held", "unreadable"])
def test_a_name_that_cannot_be_put_back_is_said(
        switcher, port, monkeypatch, capsys, fault, login):
    record(switcher).write_text("{}")
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("1")})
    if login == "rotated":
        sign_in(switcher, "rotated")
    if login == "signed out":
        sign_out(switcher)
        switcher._write_json(path, {})
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    lock = path.parent / (path.name + ".lock")

    def fails():
        wire(switcher, path, port())
        if fault == "held":
            lock.mkdir()
        else:
            path.write_text("{")

    said = failed_first_pin(switcher, monkeypatch, capsys, fails)
    for named in (str(path), *NOT_PUT_BACK):
        assert named in said
    assert said.count("may still name") == 1
    if fault == "held":
        lock.rmdir()
        assert read(path)["oauthAccount"] == who("2")
    switcher.switch_to("1", force=True)
    assert read(path)["oauthAccount"] == who("1")


@pytest.mark.parametrize("stuck", [False, True])
def test_a_failed_first_pin_leaves_no_memo_of_the_name(
        switcher, port, monkeypatch, capsys, stuck):
    record(switcher).write_text("{}")
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("1")})
    memo = switcher.backup_dir / "pin-proxy" / "pin-identity.json"

    def remembers():
        wire(switcher, path, port())
        memo.parent.mkdir()
        if stuck:
            (memo / "in-the-way").mkdir(parents=True)
        else:
            memo.write_text(json.dumps(who("2")))

    said = failed_first_pin(
        switcher, monkeypatch, capsys, remembers, on_windows=not stuck)
    assert memo.exists() is stuck
    assert (str(memo) in said) is stuck
    # No pin was set, so none was removed.
    assert "Removed the cloud pin" not in said
    assert read(path)["oauthAccount"] == who("1")
    assert "may still name" not in said


def test_a_failed_pin_over_a_standing_pin_changes_nothing_here(
        switcher, port, monkeypatch):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    before = path.read_bytes()
    pinning_package(monkeypatch, lambda _s, _a: 1)
    assert pin_command("1", on_windows=True) == 1
    assert path.read_bytes() == before
    assert pin.pinned_identity(switcher) is not None


def stored(switcher, num: str) -> str:
    """Slot ``num``'s stored login."""
    return switcher._read_account_credentials(num, who(num)["emailAddress"])


def pins(switcher, pinned: str):
    """A package whose pin writes the record ``pinned`` and succeeds."""
    def command(_switcher, _args):
        record(switcher).write_text(pinned)
        return 0

    return command


@pytest.fixture(params=["cswap pin", "the record alone"])
def set_by(request) -> str:
    """The record alone: written by another host that shares it, or before
    ``cswap pin`` listed the accounts."""
    return request.param


# Each slot's login stamp: a refresh keeps it, so it names a rotated login.
STAMP = {"1": 1_000_000_000_000, "2": 2_000_000_000_000}


def stamp_backup(switcher, num: str) -> None:
    switcher._write_account_credentials(
        num, who(num)["emailAddress"], json.dumps({"claudeAiOauth": {
            "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}",
            "refreshTokenExpiresAt": STAMP[num]}}))


def once_pinned_and_cleared(
        switcher, monkeypatch, set_by="cswap pin", *, live_expires=None,
        slot2_expires=None, stamped=False):
    """A pin of slot 2 and ``cswap pin --clear``, then slot 1's login with the
    pin's ids still on it (a ``/login`` made under the pin), rotated past its
    backup. The record that pins slot 2 again."""
    pinned = record(switcher).read_text()
    if set_by == "cswap pin":
        record(switcher).write_text("{}")
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("1")})
    switcher._write_account_credentials(
        "2", who("2")["emailAddress"], json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2", "refreshToken": "rt-2",
            "expiresAt": slot2_expires}}))
    if set_by == "cswap pin":
        pinning_package(monkeypatch, pins(switcher, pinned))
        assert pin_command("2") == 0
    assert pin.run(switcher, None, clear=True) == 0
    assert pin._raw_pin_record(switcher) is None
    assert read(switcher.sequence_file)["activeAccountNumber"] == 1
    if stamped:
        stamp_backup(switcher, "1")
    sign_in(switcher, "rotated", accountUuid="uuid-2", organizationUuid="org-2",
            expiresAt=live_expires,
            refreshTokenExpiresAt=STAMP["1"] if stamped else None)
    return pinned


def test_the_next_pin_still_records_the_login_in_use(
        switcher, monkeypatch, set_by):
    pinned = once_pinned_and_cleared(switcher, monkeypatch, set_by, stamped=True)
    slot2 = stored(switcher, "2")
    pinning_package(monkeypatch, pins(switcher, pinned))
    assert pin_command("2") == 0
    assert read(switcher.sequence_file)["activeAccountNumber"] == 1
    assert stored(switcher, "2") == slot2
    assert read(switcher._get_claude_config_path())["oauthAccount"] == who("1")


def usage_pass(switcher, monkeypatch) -> list:
    """One usage pass, over a server that renews any login. The refresh tokens
    it was sent."""
    posted = []

    def renew(credentials, **_kw):
        posted.append(oauth.extract_oauth_data(credentials)["refreshToken"])
        return oauth.RefreshOutcome(json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new"}}), None)

    monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", renew)
    monkeypatch.setattr(oauth, "try_fetch_usage_for_account",
                        lambda *_a, **_kw: oauth.UsageOutcome({}))
    switcher.usage_entries_by_account()
    return posted


@pytest.mark.parametrize("copy_fails", [False, True])
# Slot 1's stored login is renewed, or still valid and copied over.
@pytest.mark.parametrize("slot1_expires", [2_000, 9_999_999_999_000])
def test_a_listed_accounts_relabelled_login_is_copied_before_it_is_replaced(
        switcher, monkeypatch, slot1_expires, copy_fails):
    """Another host relabelled the config to slot 1 while slot 2's own login
    stayed, rotated past its backup and expired."""
    record(switcher).write_text("{}")
    switcher._write_json(switcher.sequence_file, read(switcher.sequence_file) | {
        "everPinned": [["uuid-2", "org-2"]]})
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    switcher._write_account_credentials(
        "1", who("1")["emailAddress"], json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1", "refreshToken": "rt-1",
            "expiresAt": slot1_expires}}))
    sign_in(switcher, "rotated", accountUuid="uuid-2", organizationUuid="org-2",
            expiresAt=1_000)
    live = switcher._read_credentials()
    if copy_fails:
        def refuse(*_a):
            raise OSError("no space")

        monkeypatch.setattr(switcher, "_stash_live_credential", refuse)

    usage_pass(switcher, monkeypatch)

    copies = [switcher._store._read_unclaimed_credential(entry)[0]
              for entry in switcher.list_unclaimed_credentials()]
    if copy_fails:
        assert switcher._read_credentials() == live
    else:
        assert live in [switcher._read_credentials(), *copies]


def short_roster_lock(monkeypatch) -> None:
    """A held roster lock is given up on at once, not after ten seconds."""
    monkeypatch.setattr(pin, "FileLock", partial(FileLock, timeout=0.1))


def test_the_next_pin_lists_the_account_before_it_judges_the_login(
        switcher, monkeypatch):
    """A pin cleared before the accounts were listed."""
    pinned = record(switcher).read_text()
    record(switcher).write_text("{}")
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    stamp_backup(switcher, "1")
    sign_in(switcher, "rotated", accountUuid="uuid-2", organizationUuid="org-2",
            refreshTokenExpiresAt=STAMP["1"])
    pinning_package(monkeypatch, pins(switcher, pinned))
    assert pin_command("2") == 0
    data = read(switcher.sequence_file)
    assert data["activeAccountNumber"] == 1
    assert data["everPinned"] == [["uuid-2", "org-2"]]


def copied_ids_under_slot_1(switcher, *, listed: bool, recorded: int) -> None:
    """No pin stands, the config names slot 1, and slot 2 is to be pinned."""
    record(switcher).write_text("{}")
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    data = read(switcher.sequence_file) | {"activeAccountNumber": recorded}
    if listed:
        data["everPinned"] = [["uuid-2", "org-2"]]
    switcher._write_json(switcher.sequence_file, data)
    for num in STAMP:
        stamp_backup(switcher, num)


COPIED = {"accountUuid": "uuid-2", "organizationUuid": "org-2"}


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("proof", ["stamp", "backup"])
@pytest.mark.parametrize("whose", ["1", "2"])
def test_proof_names_a_login_whose_ids_and_config_disagree(
        switcher, monkeypatch, listed, proof, whose):
    copied_ids_under_slot_1(switcher, listed=listed, recorded=3 - int(whose))
    if proof == "backup":
        sign_in(switcher, whose, **COPIED)
    else:
        sign_in(switcher, "rotated", refreshTokenExpiresAt=STAMP[whose], **COPIED)
    pinning_package(monkeypatch, lambda _s, _a: 0)
    assert pin_command("2") == 0
    assert read(switcher.sequence_file)["activeAccountNumber"] == int(whose)


@pytest.mark.parametrize("why", [
    "another account's ids", "another account's ids, listed",
    "a name pinned before", "the package's memo"])
def test_a_first_pin_that_cannot_tell_the_login_records_nothing_and_goes_ahead(
        switcher, monkeypatch, why):
    copied_ids_under_slot_1(switcher, listed="listed" in why, recorded=2)
    path = switcher._get_claude_config_path()
    if why == "a name pinned before":
        data = read(switcher.sequence_file)
        data["everPinned"] = [["uuid-1", "org-1"]]
        switcher._write_json(switcher.sequence_file, data)
        sign_in(switcher, "rotated")
    else:
        sign_in(switcher, "rotated", **COPIED)
    if why == "the package's memo":
        # A clear on another host left the memo here.
        switcher._write_json(path, {"oauthAccount": who("2")})
        data = read(switcher.sequence_file) | {"activeAccountNumber": 1}
        switcher._write_json(switcher.sequence_file, data)
    recorded = read(switcher.sequence_file)["activeAccountNumber"]
    ran = []
    stand_in(
        monkeypatch, command_args=pin_args,
        command=lambda _s, _a: ran.append(1) or 0,
        **({"remembered_pin_identity": lambda _d: who("2")}
           if why == "the package's memo" else {}))

    assert pin_command("2") == 0
    assert ran == [1]
    assert read(switcher.sequence_file)["activeAccountNumber"] == recorded


@pytest.mark.parametrize("named", ["1", "2"])
def test_a_first_pin_takes_the_configs_name_where_nothing_speaks_against_it(
        switcher, monkeypatch, named):
    """The pinned account's own name too: this pin lists it, no earlier one."""
    record(switcher).write_text("{}")
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who(named)})
    data = read(switcher.sequence_file) | {
        "activeAccountNumber": 3 - int(named)}
    switcher._write_json(switcher.sequence_file, data)
    sign_in(switcher, "rotated")
    pinning_package(monkeypatch, lambda _s, _a: 0)
    assert pin_command("2") == 0
    assert read(switcher.sequence_file)["activeAccountNumber"] == int(named)


def test_a_stamp_does_not_name_a_slot_the_ids_rule_out(switcher, monkeypatch):
    copied_ids_under_slot_1(switcher, listed=True, recorded=2)
    sign_in(switcher, "rotated", accountUuid="uuid-s",
            refreshTokenExpiresAt=STAMP["1"])
    before = switcher.sequence_file.read_bytes()
    pinning_package(monkeypatch, lambda _s, _a: 0)
    assert pin_command("2") == 0
    assert switcher.sequence_file.read_bytes() == before


@pytest.mark.parametrize("ids", [{}, COPIED])
def test_a_clear_names_a_rotated_login_by_its_stamp_without_a_request(
        switcher, port, monkeypatch, ids):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    for num in STAMP:
        stamp_backup(switcher, num)
    sign_in(switcher, "rotated", refreshTokenExpiresAt=STAMP["1"], **ids)
    asked = server(monkeypatch, {})
    assert pin.run(switcher, None, clear=True) == 0
    assert_undone(path)
    assert pin._raw_pin_record(switcher) is None
    assert asked == []


@pytest.mark.parametrize("fault", ["held", "write fails"])
def test_a_clear_goes_through_when_the_account_cannot_be_listed(
        switcher, port, monkeypatch, caplog, fault):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    short_roster_lock(monkeypatch)
    write = switcher._write_json

    def refuse(target, data):
        if target == switcher.sequence_file:
            raise OSError("no space")
        write(target, data)

    if fault == "write fails":
        monkeypatch.setattr(switcher, "_write_json", refuse)
    with FileLock(switcher.lock_file) if fault == "held" else nullcontext():
        assert pin.run(switcher, None, clear=True) == 0
    assert_undone(path)
    assert pin._raw_pin_record(switcher) is None
    assert caplog.text.count("was not listed") == 1


def test_a_clear_lists_the_account_once_and_a_second_one_writes_nothing(
        switcher):
    assert pin.run(switcher, None, clear=True) == 0
    assert read(switcher.sequence_file)["everPinned"] == [["uuid-2", "org-2"]]
    before = switcher.sequence_file.stat().st_mtime_ns
    assert pin.run(switcher, None, clear=True) == 0
    assert switcher.sequence_file.stat().st_mtime_ns == before


def test_removing_the_pinned_account_keeps_it_listed(
        switcher, monkeypatch, caplog):
    short_roster_lock(monkeypatch)
    switcher.remove_account("2", assume_yes=True)
    data = read(switcher.sequence_file)
    assert "2" not in data["accounts"]
    assert data["everPinned"] == [["uuid-2", "org-2"]]
    assert pin._raw_pin_record(switcher) is None
    assert "was not listed" not in caplog.text


def test_purge_of_a_pinned_account_takes_no_roster_lock(
        switcher, monkeypatch, caplog):
    """The roster goes with the backup directory: nothing to list it in."""
    monkeypatch.setattr(pin, "FileLock", None)
    monkeypatch.setattr("builtins.input", lambda *_a: "y")
    switcher.purge()
    assert not switcher.backup_dir.exists()
    assert "was not listed" not in caplog.text


@pytest.mark.parametrize("slot2_expires", [500, 2_000, 9_999_999_999_000])
def test_a_usage_pass_keeps_an_ever_pinned_slot_and_the_login_apart(
        switcher, monkeypatch, set_by, slot2_expires):
    """The login in use has expired; slot 2's stored one is older, later and
    expired too, or still valid."""
    once_pinned_and_cleared(
        switcher, monkeypatch, set_by, live_expires=1_000,
        slot2_expires=slot2_expires)
    live = switcher._read_credentials()
    posted = usage_pass(switcher, monkeypatch)
    assert switcher._read_credentials() == live
    assert "rt-rotated" not in posted
    assert "rt-rotated" not in stored(switcher, "2")
    assert read(switcher.sequence_file)["activeAccountNumber"] == 1
    assert read(switcher._get_claude_config_path())["oauthAccount"] == who("1")


@pytest.mark.parametrize("copy_fails", [False, True])
# Slot 2's stored login is renewed, or still valid and copied over.
@pytest.mark.parametrize("slot2_expires", [2_000, 9_999_999_999_000])
def test_a_usage_pass_keeps_the_login_a_left_name_covers(
        switcher, port, monkeypatch, slot2_expires, copy_fails):
    """A third account's expired login, without ids, under the name the clear
    left: the pass takes it for slot 2's."""
    left_by_a_clear(switcher, port, monkeypatch, "3x", expiresAt=1_000)
    switcher._write_account_credentials(
        "2", who("2")["emailAddress"], json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2", "refreshToken": "rt-2",
            "expiresAt": slot2_expires}}))
    live = switcher._read_credentials()
    if copy_fails:
        def refuse(*_a):
            raise OSError("no space")

        monkeypatch.setattr(switcher, "_stash_live_credential", refuse)

    usage_pass(switcher, monkeypatch)

    copies = [switcher._store._read_unclaimed_credential(entry)[0]
              for entry in switcher.list_unclaimed_credentials()]
    if copy_fails:
        assert switcher._read_credentials() == live
    else:
        assert live in [switcher._read_credentials(), *copies]


def exported(switcher, temp_home, account: str | None) -> dict:
    """``{email: access token}`` of what ``cswap export`` writes."""
    out = temp_home / "accounts.json"
    export_accounts(switcher, str(out), account)
    return {one["email"]: one["credentials"]["claudeAiOauth"]["accessToken"]
            for one in read(out)["accounts"]}


@pytest.mark.parametrize("account", [None, "2"])
@pytest.mark.parametrize("answers", [True, False])
# Two other accounts' rotated logins, under the name the clear left.
@pytest.mark.parametrize("login", ["1x", "3x"])
def test_export_files_no_other_login_under_a_left_name(
        switcher, port, monkeypatch, temp_home, login, answers, account):
    left_by_a_clear(switcher, port, monkeypatch, login)
    server(monkeypatch, {f"sk-{login}": says(login[0])} if answers else {})

    wrote = exported(switcher, temp_home, account)

    assert wrote == {who(num)["emailAddress"]: f"sk-{num}"
                     for num in ([account] if account else "123")}


@pytest.mark.parametrize("answers", [True, False])
def test_export_takes_the_left_names_own_login_on_the_servers_word(
        switcher, port, monkeypatch, temp_home, answers):
    left_by_a_clear(switcher, port, monkeypatch, "2x")
    server(monkeypatch, {"sk-2x": says("2")} if answers else {})

    wrote = exported(switcher, temp_home, "2")

    assert wrote == {who("2")["emailAddress"]: "sk-2x" if answers else "sk-2"}


@pytest.mark.parametrize("login", ["1x", "3x", "2x"])
def test_run_asks_whose_login_a_left_name_covers(
        switcher, port, monkeypatch, temp_home, login):
    left_by_a_clear(switcher, port, monkeypatch, login)
    server(monkeypatch, {f"sk-{login}": says(login[0])})
    monkeypatch.setattr("claude_swap.session.shutil.which", lambda _n: "claude")
    monkeypatch.setattr(SessionManager, "setup_session", lambda *_a, **_kw: (
        temp_home / "session", "2", who("2")["emailAddress"]))

    env = launched_env(
        monkeypatch, lambda: SessionManager(switcher).run("2", []))

    # Plain claude on the default login only where that login is account 2's.
    assert ("CLAUDE_CONFIG_DIR" not in env) is (login == "2x")


def signs_in(switcher, monkeypatch, num: str, *args) -> None:
    """``cswap login``, where the sign-in returns ``num``'s new login."""
    account = who(num)
    result = signin.SignIn(
        email=account["emailAddress"], organization_name="",
        organization_uuid=account["organizationUuid"],
        account_uuid=account["accountUuid"],
        credentials=json.dumps({"claudeAiOauth": {
            "accessToken": f"sk-{num}n", "refreshToken": f"rt-{num}n"}}),
        config=json.dumps({"oauthAccount": account}))
    monkeypatch.setattr(signin, "run", lambda *_a, **_k: result)
    switcher.login_account(*args, open_browser=True)


@pytest.mark.parametrize("by_number", [False, True])
@pytest.mark.parametrize("answers", [True, False])
def test_a_sign_in_as_the_left_name_leaves_another_accounts_login_live(
        switcher, port, monkeypatch, capsys, answers, by_number):
    left_by_a_clear(switcher, port, monkeypatch, "3x")
    server(monkeypatch, {"sk-3x": says("3")} if answers else {})
    live = switcher._read_credentials()
    capsys.readouterr()

    signs_in(switcher, monkeypatch, "2", *["2"] * by_number)

    assert switcher._read_credentials() == live
    assert "rt-2n" in stored(switcher, "2")
    said = capsys.readouterr().out
    assert "Updated credentials" in said
    assert "Claude Code now uses" not in said
    # Said only where nothing shows whose the login is.
    assert ("cswap switch 2 --force" in said) is not answers


@pytest.mark.parametrize("by_number", [False, True])
def test_a_sign_in_as_the_account_in_use_under_a_left_name_knows_it_is(
        switcher, port, monkeypatch, by_number):
    """Account 3's stored login is live, under the name of account 2."""
    left_by_a_clear(switcher, port, monkeypatch, "3x")
    before = switcher._read_credentials()
    switcher._write_account_credentials("3", who("3")["emailAddress"], before)

    signs_in(switcher, monkeypatch, "3", *["3"] * by_number)

    # As without a left name: kept, or replaced where its number was named.
    if by_number:
        assert "rt-3n" in switcher._read_credentials()
    else:
        assert stored(switcher, "3") == before


def test_a_sign_in_as_the_pinned_account_offers_no_switch(
        switcher, monkeypatch, capsys):
    """Under a pin the config's name is meant to differ from the login."""
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("2")})
    sign_in(switcher, "rotated")
    server(monkeypatch, {})

    signs_in(switcher, monkeypatch, "2", "2")

    assert "--force" not in capsys.readouterr().out


def test_a_sign_in_as_the_left_names_own_login_replaces_it_on_the_servers_word(
        switcher, port, monkeypatch):
    left_by_a_clear(switcher, port, monkeypatch, "2x")
    server(monkeypatch, {"sk-2x": says("2")})

    signs_in(switcher, monkeypatch, "2", "2")

    assert "rt-2n" in switcher._read_credentials()


def test_a_live_store_that_cannot_be_read_is_not_the_left_names_login(
        switcher, port, monkeypatch, capsys):
    left_by_a_clear(switcher, port, monkeypatch, "3x")
    monkeypatch.setattr(switcher, "_read_credentials", lambda: None)
    capsys.readouterr()

    signs_in(switcher, monkeypatch, "2")

    assert "rt-2n" in stored(switcher, "2")
    assert "Claude Code is using" not in capsys.readouterr().out


# The second is what Claude Code leaves when a refresh is rejected.
NO_TOKEN = {"signed out": "", "emptied": json.dumps(
    {"claudeAiOauth": {"accessToken": "", "refreshToken": ""}})}


def leave_no_token(switcher, how: str) -> str:
    if NO_TOKEN[how]:
        switcher._write_credentials(NO_TOKEN[how])
    else:
        sign_out(switcher)
    return switcher._read_credentials()


@pytest.mark.parametrize("by_number", [False, True])
@pytest.mark.parametrize("store", NO_TOKEN)
def test_a_sign_in_as_the_left_name_over_no_token_goes_live(
        switcher, port, monkeypatch, capsys, store, by_number):
    left_by_a_clear(switcher, port, monkeypatch, "3x")
    leave_no_token(switcher, store)
    # Without its number, only a login marked dead is replaced.
    monkeypatch.setattr(switcher, "_slot_token_dead", lambda *_a: True)
    capsys.readouterr()

    signs_in(switcher, monkeypatch, "2", *["2"] * by_number)

    assert "rt-2n" in switcher._read_credentials()
    assert "Claude Code now uses" in capsys.readouterr().out


@pytest.mark.parametrize("read_as", [
    ActiveCredentials(None, False),
    ActiveCredentials("", True, True),
    ActiveCredentials(NO_TOKEN["emptied"], False, True),
], ids=["read error", "keychain unavailable", "a fallback's"])
def test_a_store_not_read_for_certain_is_not_taken_to_hold_no_token(
        switcher, port, monkeypatch, read_as):
    left_by_a_clear(switcher, port, monkeypatch, "3x")
    before = leave_no_token(switcher, "signed out")
    monkeypatch.setattr(switcher, "_read_active_credentials", lambda: read_as)

    signs_in(switcher, monkeypatch, "2", "2")

    assert switcher._read_credentials() == before
    assert "rt-2n" in stored(switcher, "2")


def test_a_clear_lists_the_account_id_only_the_config_had(
        switcher, port, monkeypatch):
    """The pinned row has no account id, and the clear corrects the name."""
    data = read(switcher.sequence_file)
    data["accounts"]["2"]["uuid"] = ""
    switcher._write_json(switcher.sequence_file, data)
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    switcher._write_json(path, read(path) | {"oauthAccount": who("2")})
    server(monkeypatch, {})

    assert pin.run(switcher, None, clear=True) == 0

    assert read(path)["oauthAccount"] == who("1")
    assert ["uuid-2", "org-2"] in read(switcher.sequence_file)["everPinned"]


def test_another_profile_spends_no_grant_the_default_login_holds_under_a_left_name(
        switcher, port, monkeypatch, temp_home):
    """``cswap add`` files account 3's login into its slot, and the config keeps
    the name of account 2."""
    left_by_a_clear(switcher, port, monkeypatch, "3x")
    server(monkeypatch, {"sk-3x": says("3")})
    switcher.add_account()
    assert read(switcher._get_claude_config_path())["oauthAccount"] == who("2")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(temp_home / "second"))
    posted = []

    def renew(credentials, *_a, **_kw):
        posted.append(oauth.extract_oauth_data(credentials)["refreshToken"])
        return oauth.RefreshOutcome(None, "invalid_grant")

    def fetch(num, email, credentials, *_a, refresh_via=None, **_kw):
        if refresh_via:  # as for an expired login
            refresh_via(num, email, credentials)
        return oauth.UsageOutcome({})

    monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", renew)
    monkeypatch.setattr(oauth, "try_fetch_usage_for_account", fetch)

    switcher.usage_entries_by_account()

    assert "rt-3x" not in posted


def test_a_switch_away_without_a_lookup_keeps_an_ever_pinned_slot(
        switcher, monkeypatch, set_by):
    """The login in use is newer than slot 2's stored one."""
    once_pinned_and_cleared(
        switcher, monkeypatch, set_by, live_expires=1_000, slot2_expires=500)
    add_third_slot(switcher)
    slot2 = stored(switcher, "2")
    switcher.switch_to("3")
    assert stored(switcher, "2") == slot2
    assert read(switcher.sequence_file)["activeAccountNumber"] == 3
    assert read(switcher._get_claude_config_path())["oauthAccount"] == who("3")


def test_a_failed_pin_after_a_cleared_one_names_the_login_in_use(
        switcher, port, monkeypatch, capsys, set_by):
    once_pinned_and_cleared(switcher, monkeypatch, set_by, stamped=True)
    path = switcher._get_claude_config_path()
    said = failed_first_pin(
        switcher, monkeypatch, capsys, lambda: wire(switcher, path, port()),
        on_windows=set_by == "the record alone")
    assert read(path)["oauthAccount"] == who("1")
    assert "may still name" not in said


@pytest.mark.parametrize("when", ["first pin", "over a pin", "signed out"])
def test_an_account_is_listed_as_pinned_before_the_package_runs(
        switcher, monkeypatch, when):
    if when != "over a pin":
        record(switcher).write_text("{}")
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    if when == "signed out":
        sign_out(switcher)
    seen = []
    pinning_package(monkeypatch, lambda _s, _a: seen.append(
        read(switcher.sequence_file).get("everPinned")) or 0)
    assert pin_command("2") == 0
    assert pin_command("2") == 0
    assert seen == [[["uuid-2", "org-2"]]] * 2


@pytest.mark.parametrize("account, listed", [
    ("9", None), ("no uuid", [["user2@example.com", "org-2"]])])
def test_an_account_without_an_id_is_listed_by_its_address(
        switcher, monkeypatch, account, listed):
    if account == "no uuid":
        account = "2"
        data = read(switcher.sequence_file)
        data["accounts"]["2"]["uuid"] = ""
        switcher._write_json(switcher.sequence_file, data)
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    ran = []
    pinning_package(monkeypatch, lambda _s, args: ran.append(args.account) or 0)
    assert pin_command(account) == 0
    assert ran == [account]
    assert read(switcher.sequence_file).get("everPinned") == listed


@pytest.mark.parametrize("listed, ids, stripped", [
    ([["uuid-2", "org-2"]], ("uuid-2", "org-2"), True),
    ([["uuid-2", "org-2"]], ("uuid-2", ""), True),
    ([["uuid-2", ""]], ("uuid-2", "org-2"), True),
    # The same person's account in another organization.
    ([["uuid-2", "org-2"]], ("uuid-2", "org-other"), False),
    ([["uuid-2", "org-2"]], ("uuid-1", "org-1"), False),
    # Listed by its address, for want of an account id.
    ([["user2@example.com", "org-2"]], ("uuid-2", "org-2"), False),
    ([["uuid-1", "org-1"], ["uuid-2", "org-2"]], ("uuid-2", "org-2"), True),
    # Not what cswap writes: read as none.
    ("uuid-2", ("uuid-2", "org-2"), False),
    ({"uuid-2": "org-2"}, ("uuid-2", "org-2"), False),
    ([["uuid-2", "org-2"], 5], ("uuid-2", "org-2"), False),
])
def test_the_ids_of_an_account_pinned_here_say_nothing(
        switcher, listed, ids, stripped):
    record(switcher).write_text("{}")
    switcher._write_json(
        switcher.sequence_file,
        read(switcher.sequence_file) | {"everPinned": listed})
    login = json.dumps({"claudeAiOauth": {
        "accessToken": "sk", "accountUuid": ids[0], "organizationUuid": ids[1]}})
    assert (oauth.login_account_ids(
        pin.without_pinned_ids(switcher, login)) is None) is stripped


def test_the_list_of_pinned_accounts_outlives_the_roster_commands(
        switcher, temp_home):
    listed = [["uuid-9", "org-9"]]

    def check():
        assert read(switcher.sequence_file)["everPinned"] == listed

    switcher._write_json(
        switcher.sequence_file,
        read(switcher.sequence_file) | {"everPinned": listed})
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    record(switcher).write_text("{}")
    switcher.switch_to("2")
    check()
    switcher.swap_accounts("1", "2")
    check()
    switcher.move_account("1", "5")
    check()
    sign_in(switcher, "1", accountUuid="uuid-1", organizationUuid="org-1")
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": who("1")})
    switcher.add_account()
    check()
    export_accounts(switcher, str(temp_home / "accounts.json"))
    switcher.remove_account("5", assume_yes=True)
    check()
    import_accounts(switcher, str(temp_home / "accounts.json"))
    check()


def test_a_config_that_does_not_name_the_pin_gets_no_answer(
        switcher, port, monkeypatch):
    """A sign-in that no slot knows: the recorded slot is not its name."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    stranger = {"emailAddress": "someone@example.org", "accountUuid": "uuid-s"}
    switcher._write_json(path, read(path) | {"oauthAccount": stranger})
    sign_in(switcher, "s")
    one_answer_package(switcher, monkeypatch, path)
    assert pin.run(switcher, None, clear=True) == 0
    assert read(path)["oauthAccount"] == stranger


def test_the_logins_are_read_before_the_package_drops_the_record(
        switcher, port, monkeypatch):
    """Slot 1's login with the pin's ids on it, which only the record can tell
    from the pinned account's own."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    sign_in(switcher, "1", accountUuid="uuid-2", organizationUuid="org-2")
    stand_in(monkeypatch,
             clear_pin=lambda _s, _e=False: (record(switcher).unlink(), "done"))
    assert pin.run(switcher, None, clear=True) == 0
    assert_undone(path)


@pytest.mark.parametrize("recorded, uuids", [(None, True), (9, True), (1, False)])
def test_a_login_names_its_config_whatever_the_roster_records(
        switcher, recorded, uuids):
    """No recorded slot, a recorded slot that is gone, and accounts without an
    account uuid."""
    data = read(switcher.sequence_file)
    data["activeAccountNumber"] = recorded
    if not uuids:
        for num, row in data["accounts"].items():
            row["uuid"] = ""
            stored = who(num)
            del stored["accountUuid"]
            switcher._write_account_config(
                num, row["email"], json.dumps({"oauthAccount": stored}))
    switcher._write_json(switcher.sequence_file, data)
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": who("2")})
    pin.run(switcher, None, clear=True)
    assert read(path)["oauthAccount"]["emailAddress"] == who("1")["emailAddress"]


@pytest.mark.parametrize("how", ["package", "undo", "wiring left", "stuck"])
def test_a_clear_removes_the_packages_memo_of_the_pinned_name(
        switcher, port, monkeypatch, capsys, how):
    """A switch writes that name back for as long as the file is there."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    memo = switcher.backup_dir / "pin-proxy" / "pin-identity.json"
    memo.parent.mkdir()
    if how == "stuck":
        (memo / "in-the-way").mkdir(parents=True)
    else:
        memo.write_text(json.dumps(who("2")))
    if how == "wiring left":
        pin._receipt(switcher, path).unlink()
    if how == "package":
        one_answer_package(switcher, monkeypatch, path)

    ok = how in ("package", "undo")
    assert pin.run(switcher, None, clear=True) == (0 if ok else 1)
    assert memo.exists() is (how == "stuck")
    assert (str(memo) in capsys.readouterr().out) is (how == "stuck")


@pytest.mark.parametrize("stored_org, here, renamed", [
    # A stored config without an organization, a config Claude Code filled in.
    (None, who("2"), True),
    # One person's accounts in two organizations share a uuid.
    ("org-2", {**who("2"), "organizationUuid": "org-other"}, False),
    ("org-2", {**who("2"), "accountUuid": "uuid-elsewhere"}, False),
    # The same person's personal account, which is a slot of its own.
    ("org-2", {**who("2"), "organizationUuid": ""}, False),
])
def test_the_account_id_decides_whose_name_a_config_carries(
        switcher, stored_org, here, renamed):
    stored = who("2")
    if stored_org is None:
        del stored["organizationUuid"]
    switcher._write_account_config(
        "2", stored["emailAddress"], json.dumps({"oauthAccount": stored}))
    if here["organizationUuid"] == "":
        data = read(switcher.sequence_file)
        data["accounts"]["3"] = {
            "email": here["emailAddress"], "uuid": here["accountUuid"],
            "organizationUuid": ""}
        switcher._write_json(switcher.sequence_file, data)
    path = switcher._get_claude_config_path()
    switcher._write_json(path, {"oauthAccount": here})
    pin.run(switcher, None, clear=True)
    assert read(path)["oauthAccount"] == (who("1") if renamed else here)


@pytest.mark.parametrize("theirs", [
    "http://mine.example.com:8080",
    # A port that only starts like the pin's.
    "http://127.0.0.1:{port}0",
])
@pytest.mark.parametrize("verb", ["clear", "ensure"])
@pytest.mark.parametrize("key", PROXY_KEYS)
def test_a_proxy_pointed_elsewhere_since_the_wiring_stays(
        switcher, port, verb, theirs, key):
    path = switcher._get_claude_config_path()
    dead = port()
    wire(switcher, path, dead)
    raw = read(path)
    raw["env"][key] = theirs.format(port=dead)
    switcher._write_json(path, raw)
    assert pin.run(switcher, None, **{verb: True}) == 0
    assert read(path)["env"] == {
        **USERS_PROXY, key: theirs.format(port=dead), "KEEP": "1"}


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("receipt", ["gone", "unreadable"])
def test_a_port_without_a_receipt_is_named_and_never_called_cleared(
        switcher, port, capsys, receipt, recorded):
    path = switcher._get_claude_config_path()
    dead = port()
    wire(switcher, path, dead)
    if receipt == "gone":
        pin._receipt(switcher, path).unlink()
    else:
        pin._receipt(switcher, path).write_text("{")
    if not recorded:
        record(switcher).unlink()
    env = read(path)["env"]

    assert pin.run(switcher, None, ensure=True) == 0
    assert capsys.readouterr() == ("", "")
    assert pin_command("--state") == 0
    assert capsys.readouterr().out == "NOT-OK\n"
    assert pin.run(switcher, None, clear=True) == 1
    said = capsys.readouterr().out
    for named in (str(path), "HTTPS_PROXY", "https_proxy", "CSWAP_PIN_PORT"):
        assert named in said
    assert str(dead) not in said and "127.0.0.1" not in said
    assert "delete those entries from its \"env\" block" in said
    assert "again" not in said
    assert read(path)["env"] == env
    assert pin._raw_pin_record(switcher) is None


def test_a_second_clear_finishes_what_a_held_lock_left(
        switcher, port, monkeypatch, capsys):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    before = path.read_bytes()
    lock = path.parent / (path.name + ".lock")
    lock.mkdir()
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    assert pin.run(switcher, None, clear=True) == 1
    said = capsys.readouterr().out
    for named in (str(path), "still leads to the pin", "HTTPS_PROXY",
                  "CSWAP_PIN_PORT", "run `cswap pin --clear` again"):
        assert named in said
    assert "127.0.0.1" not in said
    assert path.read_bytes() == before
    assert pin._raw_pin_record(switcher) is None

    lock.rmdir()
    assert pin.run(switcher, None, clear=True) == 0
    assert_undone(path)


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


@pytest.mark.parametrize(
    "kind", ["local", "local, the package says no", "shared", "everywhere"])
def test_the_record_goes_from_where_it_is_and_a_shared_one_stays(
        switcher, temp_home, monkeypatch, kind):
    """A symlinked settings.json is one record for every host linking it."""
    if kind.startswith("local"):
        record(switcher).rename(record(switcher, "settings.local.json"))
        if kind != "local":
            # It reads the overlay and drops the pair from settings.json only.
            stand_in(monkeypatch, clear_pin=lambda _s, _e=False: (False, "no"))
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


def test_the_packages_clear_finds_what_it_asks_the_host_for(
        switcher, port, monkeypatch, capsys):
    """It runs after the undo, while the record stands."""
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    seen = []

    def clear_pin(switcher, everywhere=False):
        pinned = pin._pinned_email_now(switcher)
        seen.append((
            pin._live_login_for_config(switcher),
            pin._config_names_the_pin(
                switcher, read(path)["oauthAccount"], pinned),
            pin._config_names_the_pin(switcher, who("2"), pinned)))
        return True, "the package's own clear"

    stand_in(monkeypatch, clear_pin=clear_pin)
    assert pin.run(switcher, None, clear=True) == 0
    assert seen == [(None, False, True)]
    assert capsys.readouterr().out == "Unpinned the cloud account\n"
    assert_undone(path)


@pytest.mark.parametrize("healed", [True, False])
def test_ensure_takes_the_packages_false_as_final(switcher, port, monkeypatch, healed):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    stand_in(monkeypatch, heal_pin=lambda _s, **_kw: (healed, "x"))
    pin.run(switcher, None, ensure=True)
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is not healed


@pytest.mark.parametrize("answer, installed, word", [
    (("OK", "serving"), True, "OK"),
    (None, True, "UNKNOWN"),
    (None, False, "NOT-OK"),
])
def test_state_is_the_packages_verdict_else_one_word(
        switcher, monkeypatch, capsys, answer, installed, word):
    """A pin is left: the record stands."""
    if installed:
        stand_in(monkeypatch, pin_state=lambda _s: answer)
    assert pin.run(switcher, None, state=True) == 0
    assert capsys.readouterr().out == f"{word}\n"


def pin_command(*argv: str, on_windows: bool = False) -> int:
    """``cswap pin``'s exit code. Windows answers ``--ensure`` and refuses the
    rest, so a test is skipped there unless ``on_windows`` says that the
    refusal satisfies it."""
    # os.name, not sys.platform, which the "windows" case of `unusable` patches.
    if os.name == "nt" and not on_windows and "--ensure" not in argv:
        pytest.skip("`cswap pin` is not available on Windows")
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
    assert pin_command("2", on_windows=unusable == "windows") == 1
    said = capsys.readouterr()
    assert {"absent": "claude-swap[pin]", "broken": "not usable",
            "windows": "not available on Windows"}[unusable] in said.out + said.err
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")
    if unusable != "windows":
        assert_undone(path)
        assert pin_command("--clear") == 0
        assert pin.pinned_identity(switcher) is None


@pytest.mark.parametrize("method, broken, command", [
    ("uv", False, "uv tool install --force"),
    ("pipx", False, "pipx install --force"),
    (None, False, "pip install"),
    ("uv", True, "uv tool install --force --reinstall"),
    ("pipx", True, "pipx install --force"),
    (None, True, "pip install --force-reinstall"),
])
def test_the_install_hint_reaches_an_install_that_is_already_there(
        switcher, monkeypatch, capsys, method, broken, command):
    monkeypatch.setattr(
        "claude_swap.update_check._detect_install_method", lambda: method)
    if broken:
        stand_in(monkeypatch)
        monkeypatch.delattr(sys.modules["cswap_pin"], "proxy")
        monkeypatch.setitem(sys.modules, "cswap_pin.proxy", None)
    assert pin_command("2") == 1
    said = capsys.readouterr()
    assert f"{command} 'claude-swap[pin]'" in said.out + said.err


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


@pytest.mark.parametrize("answer", [None, "as given", {"A": "b"}])
def test_a_launch_the_package_did_not_route_undoes_a_dead_wiring(switcher, port, monkeypatch, answer):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    stand_in(monkeypatch, launch_env=lambda _s, env: (
        env if answer == "as given" else answer))
    launched_env(monkeypatch, lambda: SessionManager(switcher)._exec(
        "claude", [], {"PATH": "/bin"}))
    routed = answer == {"A": "b"}
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is routed


@pytest.mark.parametrize("org", ["org-2", "org-other"])
def test_removing_the_pinned_account_clears_the_pin(switcher, org):
    """The same address in another organization is another account."""
    record(switcher).write_text(json.dumps({"remoteControl": {
        "pinnedEmail": who("2")["emailAddress"], "pinnedOrganizationUuid": org}}))
    switcher.remove_account("2", assume_yes=True)
    assert (pin.pinned_identity(switcher) is None) is (org == "org-2")
    assert "2" not in read(switcher.sequence_file)["accounts"]


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("fault", [None, "held", "no receipt"])
def test_purge_takes_the_wiring_first_and_names_what_survives(
        switcher, port, monkeypatch, capsys, fault, unknown):
    path = switcher._get_claude_config_path()
    wire(switcher, path, port())
    if unknown:
        sign_in(switcher, "rotated")
    if fault == "no receipt":
        pin._receipt(switcher, path).unlink()
    if fault == "held":
        (path.parent / (path.name + ".lock")).mkdir()
        monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    monkeypatch.setattr("builtins.input", lambda *_a: "y")
    switcher.purge()
    out = capsys.readouterr().out
    assert not switcher.backup_dir.exists()
    left = fault is not None
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is left
    assert (str(path) in out and "CSWAP_PIN_PORT" in out) is left
    assert ("Could not remove the pin's wiring" in out) is left
    # The record goes with the backup directory: no second clear can follow.
    assert "cswap pin --clear" not in out
    assert "Kept the cloud pin record" not in out
    # A held lock keeps the name too, whatever the login says.
    named = read(path)["oauthAccount"] == who("2")
    assert named is (unknown or fault == "held")
    assert ("/login" in out) is named
    assert (f"still named in {path}" in out) is named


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
