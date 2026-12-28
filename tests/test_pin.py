"""A pin keeps the Claude config on account B (slot 2), whoever is logged in.
Slot 1 is A, slot 3 is C. A is recorded active unless a case says otherwise."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from claude_swap import oauth, pin, settings, transfer
from claude_swap import session as session_mod
from claude_swap.autoswitch import AutoSwitchEngine
from claude_swap.credentials import ActiveCredentials
from claude_swap.exceptions import (
    ClaudeCodeLockTimeout,
    ClaudeSwitchError,
    CredentialReadError,
    LockError,
)
from claude_swap.locking import FileLock
from claude_swap.paths import get_credentials_path
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.usage_store import FetchRecord

SLOTS = {"a": "1", "b": "2", "c": "3"}
FAR = 99_999_999_000_000
LOOKUP = "claude_swap.oauth.fetch_oauth_profile"
API_KEY = "sk-ant-api03-nobody-stores-this-key"


def identity(who: str) -> dict:
    return {
        "emailAddress": f"{who}@example.com",
        "accountUuid": f"uuid-{who}",
        "organizationUuid": f"org-{who}",
        "organizationName": f"Org {who.upper()}",
    }


def login(
    who: str, generation: int = 1, *, expires: int = FAR, ids: str = "",
    stamp: str = "",
) -> str:
    """Generation 1 is the one the slot's backup holds; a later one is what a
    refresh left, which only the sign-in's ``stamp`` still ties to it."""
    payload = {
        "accessToken": f"at-{who}-{generation}",
        "refreshToken": f"rt-{who}-{generation}",
        "expiresAt": expires + generation,
    }
    if ids:
        payload |= {"accountUuid": f"uuid-{ids}", "organizationUuid": f"org-{ids}"}
    if stamp:
        payload["refreshTokenExpiresAt"] = (
            5_000_000_000_000 + 100_000 * int(SLOTS[stamp]))
    return json.dumps({"claudeAiOauth": payload})


def emptied() -> str:
    """What Claude Code leaves after a refused refresh."""
    return json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": ""}})


def token_of(credentials: str) -> str:
    if credentials == API_KEY:
        return credentials
    return json.loads(credentials)["claudeAiOauth"]["refreshToken"]


def profile_of(token: str) -> dict:
    who = token.split("-")[1]
    return {
        "uuid": f"uuid-{who}",
        "email": f"{who}@example.com",
        "organizationUuid": f"org-{who}",
    }


def silent(token: str) -> None:
    return None


def sign_in(who: str) -> SimpleNamespace:
    return SimpleNamespace(
        email=f"{who}@example.com", organization_uuid=f"org-{who}",
        organization_name=f"Org {who.upper()}", account_uuid=f"uuid-{who}",
        credentials=login(who, 9),
        config=json.dumps({"oauthAccount": identity(who)}),
    )


class Machine:
    def __init__(self):
        s = self.s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._init_sequence_file()
        data = s._get_sequence_data()
        data["activeAccountNumber"] = 1
        for who, num in SLOTS.items():
            account = identity(who)
            data["accounts"][num] = {
                "email": account["emailAddress"],
                "uuid": account["accountUuid"],
                "organizationUuid": account["organizationUuid"],
                "organizationName": account["organizationName"],
            }
            data["sequence"].append(int(num))
        s._write_json(s.sequence_file, data)
        for who, num in SLOTS.items():
            self.store(who, login(who))
            config = json.dumps({"oauthAccount": identity(who)})
            s._write_account_config(num, f"{who}@example.com", config)
        self.name_in_config("b")

    def store(self, who: str, credentials: str) -> None:
        self.s._write_account_credentials(
            SLOTS[who], f"{who}@example.com", credentials)

    def stamp_backups(self) -> None:
        for who in SLOTS:
            self.store(who, login(who, stamp=who))

    def leave_in_store(self, text: str) -> None:
        """Clear the live store, the Keychain item too, then leave ``text`` in
        the credentials file."""
        self.s._store._clear_oauth_credential()
        get_credentials_path().write_text(text)

    def name_in_config(self, who: str) -> None:
        config = json.dumps({"oauthAccount": identity(who)})
        self.s._get_claude_config_path().write_text(config, encoding="utf-8")

    def pin(self, *, file=True, record=True, cleared=False) -> None:
        folder = self.s.backup_dir / "pin-proxy"
        folder.mkdir(exist_ok=True)
        if file:
            (folder / "pin-identity.json").write_text(json.dumps(identity("b")))
        if record:
            section = {
                "pinnedEmail": "b@example.com", "pinnedOrganizationUuid": "org-b"}
            (self.s.backup_dir / "settings.json").write_text(
                json.dumps({"remoteControl": section}))
        if cleared:
            (self.s.backup_dir / "pin-cleared").touch()

    def set_active(self, who: str) -> None:
        data = self.s._get_sequence_data()
        data["activeAccountNumber"] = int(SLOTS[who])
        self.s._write_json(self.s.sequence_file, data)

    def backup(self, num: str) -> dict:
        rows = self.s._get_sequence_data()["accounts"]
        raw = self.s._read_account_credentials(num, rows[num]["email"])
        return json.loads(raw)["claudeAiOauth"] if raw else {}

    def holders(self, credentials: str) -> str:
        """The slots whose backup holds this login's refresh token."""
        rows = self.s._get_sequence_data()["accounts"]
        return "".join(sorted(
            num for num in rows
            if self.backup(num).get("refreshToken") == token_of(credentials)
        ))

    def set_aside(self) -> str:
        return "".join(
            self.s._store._read_unclaimed_credential(entry)[0]
            for entry in self.s.list_unclaimed_credentials()
        )

    def stored(self) -> tuple:
        rows = self.s._get_sequence_data()["accounts"]
        return (
            rows,
            {num: self.backup(num) for num in rows},
            {n: self.s._read_account_config(n, r["email"]) for n, r in rows.items()},
        )

    def who_is_live(self) -> str:
        return self.s._get_current_account()[0]


@pytest.fixture
def machine(temp_home, monkeypatch):
    """A machine under the pin, A's login live, the server answering."""
    monkeypatch.setattr(LOOKUP, profile_of)
    machine = Machine()
    machine.pin()
    machine.s._write_credentials(login("a"))
    return machine


@pytest.fixture
def usage(monkeypatch):
    """The usage endpoint answering nothing; returns the refresh request."""
    refresh = Mock()
    monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", refresh)
    monkeypatch.setattr(
        oauth, "try_fetch_usage_for_account",
        Mock(return_value=oauth.UsageOutcome(None)))
    return refresh


def assert_filed_as_a(machine: Machine, num: str, live: str) -> None:
    rows, backups, configs = machine.stored()
    assert machine.holders(live) == num
    assert (rows[num]["uuid"], rows[num]["organizationName"]) == ("uuid-a", "Org A")
    named = json.loads(configs[num])["oauthAccount"]
    assert named["emailAddress"] == "a@example.com"
    assert named["accountUuid"] == "uuid-a"
    assert "accountUuid" not in backups[num]
    assert "organizationUuid" not in backups[num]


@pytest.mark.parametrize("slot", [None, 4])
@pytest.mark.parametrize("live, answers", [
    (login("a", ids="b"), False),               # a backup holds it
    # The sign-in's stamp, on a login that expires before the backup's.
    (login("a", 2, expires=1_000, ids="b", stamp="a"), False),
    (login("a", 2, ids="b"), True),             # only the server can say
], ids=["lineage", "stamp", "server"])
def test_add_files_the_login_under_its_own_account(
    machine, monkeypatch, live, answers, slot
):
    monkeypatch.setattr(LOOKUP, profile_of if answers else silent)
    machine.stamp_backups()
    if live == login("a", ids="b"):
        machine.store("a", login("a"))
    machine.s._write_credentials(live)

    machine.s.add_account(slot=slot, assume_yes=True)

    assert_filed_as_a(machine, str(slot or 1), live)


@pytest.mark.parametrize("missing", ["email", "organizationUuid", "the reply"])
def test_add_refuses_a_login_nobody_can_name(machine, monkeypatch, missing):
    """A reply with no organization block is not a personal account."""
    monkeypatch.setattr(
        LOOKUP,
        lambda token: None
        if missing == "the reply" else {**profile_of(token), missing: None},
    )
    machine.s._write_credentials(login("a", 2))
    before = machine.stored()

    with pytest.raises(ClaudeSwitchError, match="pinned account"):
        machine.s.add_account()

    assert machine.stored() == before


@pytest.mark.parametrize("live, moves", [
    (login("a", 2), "nobody"),
    (login("a", 2), "login"),
    (login("a", 2), "emptied"),
    (login("a"), "nobody"),
    (login("a"), "login"),
    (login("a"), "torn"),
], ids=["asked-logout", "asked-login", "asked-emptied", "proven-logout",
        "proven-login", "proven-torn-config"])
def test_add_refuses_when_the_login_moves_under_it(
    machine, monkeypatch, live, moves
):
    """The server answers once, about ``live``, and the machine moves then."""
    machine.s._write_credentials(live)

    def answer_once(token):
        monkeypatch.setattr(LOOKUP, silent)
        if moves in ("nobody", "torn"):
            text = "{}" if moves == "nobody" else "{torn"
            machine.s._get_claude_config_path().write_text(text)
        else:
            machine.s._write_credentials(
                login("c", 2) if moves == "login" else emptied())
        return profile_of(token)

    monkeypatch.setattr(LOOKUP, answer_once)
    before = machine.stored()

    with pytest.raises(ClaudeSwitchError):
        machine.s.add_account()

    assert machine.stored() == before


def test_add_proves_again_what_it_is_about_to_store(machine, monkeypatch):
    """A sign-in between the proof and the read of the bytes to store."""
    monkeypatch.setattr(LOOKUP, silent)
    read = machine.s._read_capture_credentials

    def signed_in_first():
        machine.s._write_credentials(login("c", 2))
        return read()

    monkeypatch.setattr(machine.s, "_read_capture_credentials", signed_in_first)
    before = machine.stored()

    with pytest.raises(ClaudeSwitchError):
        machine.s.add_account()

    assert machine.stored() == before


def test_add_refuses_a_logout_between_its_read_and_its_proof(
    machine, monkeypatch
):
    proofs = iter([machine.s._get_current_identity_triple(), None])
    monkeypatch.setattr(
        machine.s, "_get_current_identity_triple", lambda: next(proofs))
    before = machine.stored()

    with pytest.raises(ClaudeSwitchError):
        machine.s.add_account()

    assert machine.stored() == before


@pytest.mark.parametrize("slot", [None, 4])
def test_add_asks_once_and_stores_what_it_asked_about(
    machine, monkeypatch, capsys, slot
):
    """The config coming to name someone else meanwhile changes nothing."""
    live = login("a", 2)
    machine.s._write_credentials(live)

    def answer_once(token):
        monkeypatch.setattr(LOOKUP, silent)
        machine.name_in_config("c")
        return profile_of(token)

    monkeypatch.setattr(LOOKUP, answer_once)

    machine.s.add_account(slot=slot, assume_yes=True)

    assert_filed_as_a(machine, str(slot or 1), live)
    assert "could not verify" not in capsys.readouterr().out


def test_add_gives_a_new_account_nothing_of_the_pinned_one(machine):
    machine.s._write_credentials(login("a", 2).replace("at-a-", "at-d-"))

    machine.s.add_account()

    rows, _, configs = machine.stored()
    assert (rows["4"]["email"], rows["4"]["organizationName"]) == (
        "d@example.com", "")
    assert "Org B" not in configs["4"]
    assert "b@example.com" not in configs["4"]


def test_add_asks_under_the_logins_own_organization(machine, monkeypatch):
    ask = Mock(return_value="n")
    monkeypatch.setattr("builtins.input", ask)

    machine.s.add_account(slot=4)

    assert "Add a@example.com [Org A] to slot 4?" in ask.call_args.args[0]


@pytest.mark.parametrize("live, message", [
    (API_KEY, "add-token"),
    ("", "No credentials"),
    (json.dumps({"mcpOAuth": {}}), "pinned account"),  # no token to ask about
], ids=["api-key", "nothing", "mcp-only"])
def test_add_says_why_there_is_no_login_to_ask_about(machine, live, message):
    """No slot is recorded active, so an empty store names nobody either."""
    data = machine.s._get_sequence_data()
    data["activeAccountNumber"] = None
    machine.s._write_json(machine.s.sequence_file, data)
    if live:
        machine.s._write_credentials(live)
    else:
        machine.leave_in_store("")
    before = machine.stored()

    with pytest.raises(ClaudeSwitchError, match=message):
        machine.s.add_account()

    assert machine.stored() == before


@pytest.mark.parametrize("target", ["b", "c"])
@pytest.mark.parametrize("answers", [False, True])
def test_switch_files_the_live_login_under_its_own_account(
    machine, monkeypatch, answers, target
):
    """A's login was rotated. Its stamp proves it, or else the server names it.
    The recorded slot is C, the config names B: neither gets it."""
    monkeypatch.setattr(LOOKUP, profile_of if answers else silent)
    if not answers:
        machine.stamp_backups()
    machine.set_active("c")
    live = login("a", 2, ids="b", stamp="" if answers else "a")
    machine.s._write_credentials(live)

    machine.s.switch_to(SLOTS[target])

    assert machine.holders(live) == "1"
    assert token_of(machine.s._read_credentials()) == f"rt-{target}-1"


@pytest.mark.parametrize(
    "live", [login("a", 2, ids="c"), API_KEY], ids=["oauth", "api-key"])
def test_switch_sets_aside_a_login_nobody_can_place(
    machine, monkeypatch, capsys, live
):
    monkeypatch.setattr(LOOKUP, silent)
    machine.s._write_credentials(live)
    machine.name_in_config("b")
    if live == API_KEY:
        machine.s._write_credentials(live)
    before = machine.stored()[1]

    result = machine.s.switch_to("3", json_output=True)

    assert token_of(live) in machine.set_aside()
    assert machine.stored()[1] == before
    assert result["from"] == {"number": 1, "email": "a@example.com"}
    assert "Account-None" not in json.dumps(result) + capsys.readouterr().out


def test_a_forced_switch_pairs_no_slot_with_an_unknown_login(
    machine, monkeypatch
):
    monkeypatch.setattr(LOOKUP, silent)
    machine.s._write_credentials(login("a", 2))

    result = machine.s.switch_to("3", json_output=True, force=True)

    assert result["from"] == {"number": None, "email": "an unknown account"}


def test_switch_goes_ahead_once_the_recorded_slot_is_removed(
    machine, monkeypatch
):
    monkeypatch.setattr(LOOKUP, silent)
    live = login("a", 2)
    machine.s._write_credentials(live)
    machine.s.remove_account("1", assume_yes=True)
    before = machine.stored()

    machine.s.switch_to("3")

    assert token_of(machine.s._read_credentials()) == "rt-c-1"
    assert token_of(live) in machine.set_aside()
    assert machine.stored() == before


def test_a_switch_still_stores_a_setup_tokens_shared_fields(machine):
    """Its equal access token places it, though the shared fields moved."""
    token = {"claudeAiOauth": {"accessToken": "at-a-1"}}
    machine.store("a", json.dumps(token))
    live = json.dumps(token | {"mcpOAuth": {"server": {}}})
    machine.s._write_credentials(live)

    machine.s.switch_to("3")

    assert machine.s._read_account_credentials("1", "a@example.com") == live


@pytest.mark.parametrize("case", ["one slot", "two slots", "no pin folder"])
def test_a_setup_token_beside_mcp_sign_ins_keeps_its_slot(
    machine, monkeypatch, case
):
    """It has no sign-in stamp and the server cannot name it, and a switch adds
    the MCP sign-ins to the live store."""
    monkeypatch.setattr(LOOKUP, silent)
    token = {"claudeAiOauth": {"accessToken": "at-a-1"}}
    machine.store("a", json.dumps(token))
    if case == "two slots":
        machine.store("c", json.dumps(token))
    if case == "no pin folder":
        shutil.rmtree(machine.s.backup_dir / "pin-proxy")
    machine.s._write_credentials(json.dumps(token | {"mcpOAuth": {"server": {}}}))

    # Without a pin the config's name (B) answers.
    assert machine.s.current_account_number() == {
        "one slot": "1", "two slots": None, "no pin folder": "2"}[case]
    if case == "one slot":
        result = machine.s.switch(json_output=True)
        assert (result["from"]["number"], result["to"]["number"]) == (1, 2)


@pytest.mark.parametrize("case", [
    "silent", "server names another", "cleared", "no pin folder",
])
def test_a_switch_to_the_recorded_slot_does_not_lose_an_unplaced_login(
    machine, monkeypatch, case
):
    """No stored login places the live one. ``cleared``: the pin's ids stay on
    it and rule out the config's own name."""
    answers = case == "server names another"
    monkeypatch.setattr(LOOKUP, profile_of if answers else silent)
    ids = {"cleared": "b", "no pin folder": "d"}.get(case, "")
    live = login("c" if answers else "a", 2, ids=ids)
    if case in ("cleared", "no pin folder"):
        machine.name_in_config("a")
    if case == "cleared":
        (machine.s.backup_dir / "pin-proxy" / "pin-identity.json").unlink()
        (machine.s.backup_dir / "pin-cleared").touch()
    if case == "no pin folder":
        shutil.rmtree(machine.s.backup_dir / "pin-proxy")
    machine.s._write_credentials(live)
    before = machine.stored()

    result = machine.s.switch_to("1", json_output=True)

    now = machine.s._read_credentials()
    if case in ("silent", "cleared"):
        assert result["reason"] == "already-active"
        assert now == live
        assert machine.stored() == before
        assert machine.set_aside() == ""
        assert machine.s._get_sequence_data()["activeAccountNumber"] == 1
    else:
        # The switch runs: ids of an account no slot holds are evidence.
        assert token_of(now) == "rt-a-1"
        assert token_of(live) in machine.set_aside()


def test_a_switch_over_a_login_of_no_managed_account_is_reported(machine):
    """The server names it as nobody cswap manages, and the switch replaces it."""
    machine.s._write_credentials(login("x", 2))

    result = machine.s.switch_to("1", json_output=True)

    assert result["switched"] is True
    assert result["from"]["number"] is None
    assert token_of(machine.s._read_credentials()) == "rt-a-1"


@pytest.mark.parametrize(
    "case", ["mcp only", "api key", "emptied after a clear", "setup token"])
def test_a_switch_to_the_recorded_slot_restores_it_over_nothing_to_lose(
    machine, monkeypatch, case
):
    """The live store holds no refresh token that a stored login could cost."""
    monkeypatch.setattr(LOOKUP, silent)
    mcp = {"mcpOAuth": {"server": {}}}
    ids = {"accountUuid": "uuid-b", "organizationUuid": "org-b"}
    live = {
        "mcp only": json.dumps(mcp),
        "api key": API_KEY,
        "emptied after a clear": json.dumps(
            {"claudeAiOauth": json.loads(emptied())["claudeAiOauth"] | ids}),
        "setup token": json.dumps({"claudeAiOauth": {"accessToken": "at-x-1"}}),
    }[case]
    if case == "emptied after a clear":
        machine.name_in_config("a")
        (machine.s.backup_dir / "pin-proxy" / "pin-identity.json").unlink()
        (machine.s.backup_dir / "pin-cleared").touch()
    if case == "api key":
        machine.s._write_credentials(live)
    else:
        machine.leave_in_store(live)

    result = machine.s.switch_to("1", json_output=True)

    now = json.loads(machine.s._read_credentials())
    assert now["claudeAiOauth"]["refreshToken"] == "rt-a-1"
    # With the pin cleared, the config's own name still answers who was left.
    assert result["switched"] is (case != "emptied after a clear")
    if case == "mcp only":
        assert now["mcpOAuth"] == mcp["mcpOAuth"]
    if case == "api key":
        assert API_KEY in machine.set_aside()
    if case == "setup token":
        assert "at-x-1" in machine.set_aside()


@pytest.mark.parametrize("read", ["degraded", "keychain unavailable", "failed"])
def test_a_switch_to_the_recorded_slot_writes_nothing_on_an_uncertain_read(
    machine, monkeypatch, read
):
    monkeypatch.setattr(LOOKUP, silent)
    live = json.dumps({"mcpOAuth": {}})
    machine.leave_in_store(live)
    uncertain = {
        "degraded": ActiveCredentials(live, False, True),
        "keychain unavailable": ActiveCredentials(live, True, True),
        "failed": ActiveCredentials(None, False),
    }[read]
    monkeypatch.setattr(
        machine.s, "_read_active_credentials", lambda: uncertain)
    before = machine.stored()

    result = machine.s.switch_to("1", json_output=True)

    assert result["reason"] == "already-active"
    assert get_credentials_path().read_text() == live
    assert machine.stored() == before
    assert machine.set_aside() == ""


@pytest.mark.parametrize("target", ["1", "3"])
@pytest.mark.parametrize("generation", [2, 12], ids=["older", "newer"])
def test_a_switch_keeps_the_newer_of_the_live_login_and_a_later_sign_in(
    machine, caplog, generation, target
):
    """Only the server can say the live login is A's, and A was signed in
    again (generation 9) while it was live."""
    live = login("a", generation)
    machine.s._write_credentials(live)
    with patch("claude_swap.signin.run", return_value=sign_in("a")):
        machine.s.login_account("1", open_browser=True)
    caplog.set_level(logging.INFO)

    result = machine.s.switch_to(target, json_output=True)

    kept = f"rt-a-{max(generation, 9)}"
    assert machine.backup("1")["refreshToken"] == kept
    assert token_of(machine.s._read_credentials()) == (
        kept if target == "1" else "rt-c-1")
    assert not result["warnings"]
    assert "mismatch" not in caplog.text
    assert result["from"] == {"number": 1, "email": "a@example.com"}
    assert ("the stored login is newer" in caplog.text) is (generation < 9)
    if generation < 9:
        assert token_of(live) in machine.set_aside()


def test_a_switch_keeps_a_later_login_stored_with_the_pins_ids(machine):
    """A backup written before ids were stripped from it."""
    live = login("a", 2)
    machine.s._write_credentials(live)
    machine.s._store._write_account_credentials(
        "1", "a@example.com", login("a", 9, ids="b"))

    machine.s.switch_to("3")

    assert machine.backup("1")["refreshToken"] == "rt-a-9"
    assert token_of(live) in machine.set_aside()


@pytest.mark.parametrize("target", ["1", "3"])
def test_a_failed_write_of_the_recorded_slot_stops_the_switch(
    machine, monkeypatch, target
):
    """Only the server can say the live login is A's, and A's write fails."""
    live = login("a", 2)
    machine.s._write_credentials(live)
    monkeypatch.setattr(
        machine.s._store, "_write_account_credentials",
        Mock(side_effect=OSError("disk full")))
    config = machine.s._get_claude_config_path().read_text()

    with pytest.raises(OSError, match="disk full"):
        machine.s.switch_to(target, json_output=True)

    assert machine.s._read_credentials() == live
    assert machine.s._get_claude_config_path().read_text() == config


def test_a_switch_fills_a_recorded_slot_that_holds_no_login(machine):
    machine.store("a", "{}")
    live = login("a", 2)
    machine.s._write_credentials(live)

    machine.s.switch_to("3")

    assert machine.holders(live) == "1"


def test_a_switch_fills_in_the_recorded_slots_missing_uuid(machine):
    data = machine.s._get_sequence_data()
    del data["accounts"]["1"]["uuid"]
    machine.s._write_json(machine.s.sequence_file, data)
    live = login("a", 2)
    machine.s._write_credentials(live)

    machine.s.switch_to("3")

    assert machine.s._get_sequence_data()["accounts"]["1"]["uuid"] == "uuid-a"
    assert machine.holders(live) == "1"


def test_a_switch_writes_nothing_into_a_recorded_slot_it_cannot_read(
    machine, monkeypatch
):
    live = login("a", 2)
    machine.s._write_credentials(live)
    before = machine.stored()
    config = machine.s._get_claude_config_path().read_text()
    read = machine.s._read_account_credentials_ex

    with monkeypatch.context() as unreadable:
        unreadable.setattr(
            machine.s, "_read_account_credentials_ex",
            lambda num, *a, **k: ("", True) if num == "1" else read(num, *a, **k))
        with pytest.raises(CredentialReadError, match="nothing was changed"):
            machine.s.switch_to("3", json_output=True)

    assert machine.stored() == before
    assert machine.s._read_credentials() == live
    assert machine.s._get_claude_config_path().read_text() == config


@pytest.mark.parametrize("recorded", ["a", "b"])
@pytest.mark.parametrize("live", [
    login("a", 2, expires=1_000, ids="b"),
    login("a", 2, expires=1_000, stamp="a"),
], ids=["ids-of-b", "stamped-a"])
def test_a_usage_pass_never_spends_a_login_as_the_pinned_accounts(
    machine, usage, live, recorded
):
    machine.stamp_backups()
    machine.set_active(recorded)
    machine.s._write_credentials(live)
    before = machine.stored()

    machine.s._fetch_active_usage("2", "b@example.com", live, "org-b")

    usage.assert_not_called()
    assert machine.stored() == before
    assert machine.s._read_credentials() == live


def test_a_rotated_login_its_stamp_proves_is_resynced_into_its_own_slot(machine):
    machine.stamp_backups()
    live = login("a", 2, stamp="a")
    machine.s._write_credentials(live)

    for who, num in (("b", "2"), ("a", "1")):
        machine.s._resync_rotated_backup(
            num, f"{who}@example.com", f"org-{who}", live)

    assert machine.holders(live) == "1"


@pytest.mark.parametrize("live", ["", emptied()], ids=["empty", "emptied"])
def test_a_wiped_store_is_signed_in_again(machine, live):
    machine.leave_in_store(live)

    with patch("claude_swap.signin.run", return_value=sign_in("a")):
        machine.s.login_account("1", open_browser=True)

    assert token_of(machine.s._read_credentials()) == "rt-a-9"


@pytest.mark.parametrize("who, in_session", [("a", False), ("b", True)])
def test_run_goes_by_whose_login_is_live(machine, monkeypatch, who, in_session):
    launched = []
    monkeypatch.setattr(session_mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        session_mod.SessionManager, "setup_session",
        lambda self, *a, **k: (
            machine.s.backup_dir / "profile", SLOTS[who], f"{who}@example.com"))

    def fake_exec(self, claude_bin, claude_args, env):
        launched.append("CLAUDE_CONFIG_DIR" in env)
        raise SystemExit(0)

    monkeypatch.setattr(session_mod.SessionManager, "_exec", fake_exec)
    machine.stamp_backups()
    machine.s._write_credentials(login("a", 2, stamp="a"))

    with pytest.raises(SystemExit):
        session_mod.SessionManager(machine.s).run(SLOTS[who], [])

    assert launched == [in_session]


def test_an_export_takes_the_live_login_without_ids_or_the_pins_name(
    machine, temp_home
):
    machine.stamp_backups()
    machine.s._write_credentials(login("a", 2, ids="b", stamp="a"))
    out = temp_home / "export.json"

    transfer.export_accounts(machine.s, str(out))

    entry = json.loads(out.read_text())["accounts"][0]
    assert entry["email"] == "a@example.com"
    assert entry["config"]["oauthAccount"]["emailAddress"] == "a@example.com"
    exported = entry["credentials"]["claudeAiOauth"]
    assert exported["refreshToken"] == "rt-a-2"
    assert not {"accountUuid", "organizationUuid"} & set(exported)


@pytest.mark.parametrize("pinned", [True, False])
def test_under_a_pin_another_profile_refreshes_nothing(
    machine, temp_home, monkeypatch, pinned
):
    """An expired backup is only fetched with when it may be refreshed."""
    fetch = Mock(return_value=oauth.UsageOutcome(None))
    monkeypatch.setattr(oauth, "try_fetch_usage_for_account", fetch)
    if not pinned:
        shutil.rmtree(machine.s.backup_dir / "pin-proxy")
    other = temp_home / "other"
    other.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    stale = login("c", expires=1_000)
    machine.store("c", stale)

    machine.s._fetch_account_usage(
        (3, "c@example.com", "Org C", "org-c", False, stale, ""))

    assert fetch.called is not pinned


@pytest.mark.parametrize("command", [
    "list", "list a login no slot holds", "switch from an unmanaged name",
    "switch", "add", "login"])
def test_without_a_pin_folder_a_command_costs_what_it_did(
    temp_home, monkeypatch, usage, command
):
    """A record from a shared settings file, and no pin ever run here: nothing
    the pin brought reads a login or asks the server."""
    monkeypatch.setattr(LOOKUP, profile_of)
    machine = Machine()
    machine.pin()
    shutil.rmtree(machine.s.backup_dir / "pin-proxy")
    machine.name_in_config("a")
    config = machine.s._get_claude_config_path()
    if command == "switch from an unmanaged name":
        config.write_text(json.dumps({"oauthAccount": identity("d")}))
    # Indented, so that a config written again instead of stored shows.
    config.write_text(json.dumps(json.loads(config.read_text()), indent=2))
    ids = "" if command == "list a login no slot holds" else "a"
    machine.s._write_credentials(login("a", 2, ids=ids))
    s = machine.s
    ours = Mock()
    monkeypatch.setattr(s, "_ask_whose_login", ours)
    stamps = s._login_stamp_slot

    def pins_stamps(*args, strict=False, **kwargs):
        # The strict question is asked with or without a pin.
        if not strict:
            ours()
        return stamps(*args, strict=strict, **kwargs)

    monkeypatch.setattr(s, "_login_stamp_slot", pins_stamps)

    with patch("claude_swap.signin.run", return_value=sign_in("c")):
        {
            "list": lambda: s.list_accounts(json_output=True),
            "list a login no slot holds": lambda: s.list_accounts(
                json_output=True),
            "switch": lambda: s.switch_to("3", json_output=True),
            "switch from an unmanaged name": lambda: s.switch_to(
                "3", json_output=True),
            "add": s.add_account,
            "login": lambda: s.login_account("3", open_browser=True),
        }[command]()

    ours.assert_not_called()
    if command == "switch":
        assert machine.backup("1")["accountUuid"] == "uuid-a"
    if command == "add":
        assert s._read_account_config("1", "a@example.com") == config.read_text()


@pytest.mark.parametrize("sources, stands", [
    ({"file": True, "record": False}, True),
    ({"file": False, "record": True}, True),
    ({"file": True, "record": True, "cleared": True}, True),
    ({"file": False, "record": True, "cleared": True}, False),
    ({"file": False, "record": False}, False),
])
def test_what_makes_a_pin_stand(temp_home, monkeypatch, sources, stands):
    monkeypatch.setattr(LOOKUP, silent)
    machine = Machine()
    machine.pin(**sources)
    machine.s._write_credentials(login("a"))

    assert machine.who_is_live() == ("a@example.com" if stands else "b@example.com")


@pytest.mark.parametrize("case", [
    "two slots carry the stamp", "no stamp", "a slot cannot be read",
    "mcp sign-ins only", "degraded store", "degraded empty store",
    "unreadable store", "unreadable file", "another secure store",
])
def test_nobody_is_named_without_a_proof(machine, monkeypatch, temp_home, case):
    machine.stamp_backups()
    live = login("a", 2, stamp="a")
    if case == "two slots carry the stamp":
        machine.store("c", login("c", stamp="a"))
    elif case == "no stamp":
        live = login("a", 2)
    elif case == "a slot cannot be read":
        read = machine.s._read_account_credentials_ex
        monkeypatch.setattr(
            machine.s, "_read_account_credentials_ex",
            lambda num, *a, **k: ("", True) if num == "3" else read(num, *a, **k))
    elif case == "mcp sign-ins only":
        live = json.dumps({"mcpOAuth": {"server": {}}})
    elif case == "another secure store":
        monkeypatch.setenv(
            "CLAUDE_SECURESTORAGE_CONFIG_DIR", str(temp_home / "elsewhere"))
    machine.s._write_credentials(live)
    reads = {
        "degraded store": ActiveCredentials(login("a"), False, True),
        "degraded empty store": ActiveCredentials("", False, True),
        "unreadable store": ActiveCredentials(None, True, True),
        "unreadable file": ActiveCredentials(None, False, False),
    }
    if case in reads:
        monkeypatch.setattr(
            machine.s, "_read_active_credentials", lambda: reads[case])

    assert machine.who_is_live() == "an unknown account"
    assert machine.s.status(json_output=True)["active"] == {
        "email": "an unknown account", "managed": False}


def test_a_logged_out_config_names_nobody(machine):
    machine.s._get_claude_config_path().write_text("{}")

    assert machine.s._get_current_account() is None


def test_a_pin_before_the_first_account_names_nobody(machine):
    machine.s.sequence_file.unlink()

    assert machine.who_is_live() == "an unknown account"


def test_after_a_clear_ids_rule_the_name_out_but_name_no_slot(
    temp_home, monkeypatch
):
    monkeypatch.setattr(LOOKUP, silent)
    machine = Machine()
    machine.pin(file=False, cleared=True)
    machine.name_in_config("a")
    live = login("a", 2, ids="c")
    machine.s._write_credentials(live)

    machine.s.switch_to("2")

    assert machine.holders(live) == ""
    assert token_of(live) in machine.set_aside()


@pytest.mark.parametrize("live, slot", [
    (login("c", 2, expires=1_000, ids="c", stamp="c"), "3"),
    (login("c", 2, expires=1_000, ids="c"), None),
    (login("a", 2, ids="b", stamp="a"), "1"),
    (login("a", 2, ids="a"), "1"),
], ids=["another-stamped", "another-unstamped", "own-with-pinned-ids",
        "own-unstamped"])
def test_after_a_clear_a_relabelled_config_does_not_take_a_login(
    temp_home, monkeypatch, live, slot
):
    """Another host wrote A's name over the config; the login stayed."""
    monkeypatch.setattr(LOOKUP, silent)
    monkeypatch.setattr(
        oauth, "try_refresh_oauth_credentials", lambda *a, **k:
        oauth.RefreshOutcome(login("a", 3), None))
    monkeypatch.setattr(
        oauth, "try_fetch_usage_for_account",
        lambda *a, **k: oauth.UsageOutcome(None))
    machine = Machine()
    machine.pin(file=False, record=False)
    machine.stamp_backups()
    machine.name_in_config("a")
    machine.s._write_credentials(live)

    s = machine.s
    assert s._active_slot(
        s._get_sequence_data(), ("a@example.com", "org-a"))[0] == slot
    s.usage_entries_by_account()

    now = s._read_credentials()
    assert token_of(now) == token_of(live) or token_of(live) in machine.set_aside()


@pytest.mark.parametrize("expires, filed", [(FAR, "3"), (1_000, "")],
                         ids=["newer", "older"])
def test_after_a_clear_the_stamp_outranks_the_pinned_ids_at_a_switch(
    temp_home, monkeypatch, expires, filed
):
    """C's renewed login still carries A's ids, and the config names A. Only
    the sign-in's stamp says whose it is, and only a newer one is stored."""
    monkeypatch.setattr(LOOKUP, silent)
    machine = Machine()
    machine.pin(file=False, record=False)
    machine.stamp_backups()
    machine.name_in_config("a")
    live = login("c", 2, expires=expires, ids="a", stamp="c")
    machine.s._write_credentials(live)

    machine.s.switch_to("2")

    assert machine.holders(live) == filed
    assert token_of(live) in machine.set_aside()
    assert machine.backup("1")["refreshToken"] == "rt-a-1"
    assert "accountUuid" not in machine.backup("3")


def test_an_adopted_session_login_is_stored_without_ids(machine, monkeypatch):
    s = machine.s
    monkeypatch.setattr("claude_swap.session.profile_is_quiescent", lambda _: True)
    monkeypatch.setattr("claude_swap.session.read_session_identity", lambda _: {})
    profile = login("a", 2, ids="b")
    monkeypatch.setattr(s, "_session_profile_ahead", lambda *_: profile)

    assert s._adopt_session_credential_locked("1", "a@example.com", "org-a")

    assert "accountUuid" not in machine.backup("1")


def test_a_login_without_ids_is_stored_as_it_came(machine):
    spaced = json.dumps(json.loads(login("a", 2)), indent=2)

    machine.store("a", spaced)

    assert machine.s._read_account_credentials("1", "a@example.com") == spaced


def test_a_view_proves_a_stamp_from_the_cached_reads(machine, monkeypatch):
    """The slot whose stamp fits does not have the others read again."""
    machine.stamp_backups()
    machine.s._write_credentials(login("c", 2, stamp="c"))
    read = Mock(side_effect=machine.s._store._read_account_credentials)
    monkeypatch.setattr(machine.s._store, "_read_account_credentials", read)

    assert machine.who_is_live() == "c@example.com"

    # Each slot once for the lineage and once for the stamp.
    assert sorted(call.args[0] for call in read.call_args_list) == list(
        "112233")
    assert all(call.kwargs["cached"] for call in read.call_args_list)


@pytest.mark.parametrize("stored, recorded", [
    (None, "uuid-a"), ("uuid-old", "uuid-a"), (None, None),
], ids=["no-uuid", "old-uuid", "no-uuid-anywhere"])
def test_add_names_the_rosters_uuid_over_a_stored_config(
    machine, stored, recorded
):
    kept = identity("a") | {"displayName": "Stored A", "accountUuid": stored}
    if stored is None:
        del kept["accountUuid"]
    machine.s._write_account_config(
        "1", "a@example.com", json.dumps({"oauthAccount": kept}))
    data = machine.s._get_sequence_data()
    if recorded is None:
        del data["accounts"]["1"]["uuid"]
    machine.s._write_json(machine.s.sequence_file, data)

    machine.s.add_account()

    named = json.loads(machine.stored()[2]["1"])["oauthAccount"]
    assert named == identity("a") | {
        "displayName": "Stored A", "accountUuid": recorded or ""}


@pytest.mark.parametrize("slot", [None, 4])
@pytest.mark.parametrize("who", ["a", "b"])  # b: the pinned account's own login
def test_add_keeps_the_account_id_an_old_row_lacks(machine, who, slot):
    data = machine.s._get_sequence_data()
    del data["accounts"][SLOTS[who]]["uuid"]
    machine.s._write_json(machine.s.sequence_file, data)
    machine.s._write_credentials(login(who))

    machine.s.add_account(slot=slot, assume_yes=True)

    num = str(slot or SLOTS[who])
    rows, _, configs = machine.stored()
    assert json.loads(configs[num])["oauthAccount"]["accountUuid"] == f"uuid-{who}"
    if slot:
        assert rows[num]["uuid"] == f"uuid-{who}"


def test_add_never_fills_a_missing_id_with_the_pinned_accounts(machine):
    """The slot's stored config, where the id would come from, cannot be read."""
    data = machine.s._get_sequence_data()
    del data["accounts"]["1"]["uuid"]
    machine.s._write_json(machine.s.sequence_file, data)
    (machine.s.configs_dir / ".claude-config-1-a@example.com.json").write_bytes(
        b"\xff")
    machine.s._write_credentials(login("a"))

    machine.s.add_account()

    assert json.loads(machine.stored()[2]["1"])["oauthAccount"]["accountUuid"] == ""


def test_add_of_the_pinned_account_keeps_what_the_config_says_of_it(machine):
    named = identity("b") | {"displayName": "Live B"}
    machine.s._get_claude_config_path().write_text(
        json.dumps({"oauthAccount": named}))
    machine.s._write_credentials(login("b"))

    machine.s.add_account()

    assert json.loads(machine.stored()[2]["2"])["oauthAccount"] == named


def test_a_store_emptied_during_a_usage_pass_gets_the_stored_login_back(
    machine, usage
):
    machine.leave_in_store("")

    machine.s._fetch_active_usage(
        "1", "a@example.com", login("a", expires=1_000), "org-a")

    assert machine.holders(machine.s._read_credentials()) == "1"


def test_a_usage_pass_never_spends_a_login_nobody_can_place(machine, usage):
    live = login("d", expires=1_000)
    machine.s._write_credentials(live)
    before = machine.stored()

    machine.s._fetch_active_usage("1", "a@example.com", live, "org-a")

    usage.assert_not_called()
    assert machine.stored() == before
    assert machine.s._read_credentials() == live


# What the package remembers: more than the roster and the pin's file hold.
REMEMBERED = identity("b") | {"displayName": "Remembered"}


def package(monkeypatch, **functions) -> None:
    """Make ``cswap_pin.proxy`` a module holding ``functions``."""
    root = ModuleType("cswap_pin")
    root.__spec__ = ModuleSpec("cswap_pin", None)
    root.proxy = ModuleType("cswap_pin.proxy")
    vars(root.proxy).update(functions)
    monkeypatch.setitem(sys.modules, "cswap_pin", root)
    monkeypatch.setitem(sys.modules, "cswap_pin.proxy", root.proxy)


def unimportable(monkeypatch) -> list:
    """A ``cswap_pin`` that raises when imported; returns what was asked for."""
    asked: list[str] = []

    def find_spec(name, path=None, target=None):
        if name.partition(".")[0] == "cswap_pin":
            asked.append(name)
            raise ImportError(name)

    monkeypatch.delitem(sys.modules, "cswap_pin", raising=False)
    monkeypatch.delitem(sys.modules, "cswap_pin.proxy", raising=False)
    monkeypatch.setattr(
        sys, "meta_path",
        [SimpleNamespace(find_spec=find_spec), *sys.meta_path])
    return asked


def remembering(account: dict):
    def remembered_pin_identity(certdir):
        assert certdir.name == "pin-proxy"
        return account

    return remembered_pin_identity


class PackagePanic(BaseException):
    """What a panic in a Rust binding looks like: not an ``Exception``."""


def raiser(error: BaseException):
    def call(*args):
        raise error

    return call


NO_ANSWER = {
    "absent": None,  # the pin's files stand
    "function missing": None,
    "raising": raiser(RuntimeError("boom")),
    "panicking": raiser(PackagePanic("boom")),
}
NO_ACCOUNT = {
    "none": lambda *args: None,
    "not a dict": lambda *args: "b@example.com",
    "no address": lambda *args: {"accountUuid": "uuid-b"},
}


def answer_nothing(monkeypatch, case: str, name: str) -> None:
    if case == "absent":
        monkeypatch.setitem(sys.modules, "cswap_pin", None)
        return
    behaviour = (NO_ANSWER | NO_ACCOUNT)[case]
    package(monkeypatch, **({name: behaviour} if behaviour else {}))


def switched(machine, monkeypatch, *, force: bool, existing: bool) -> dict:
    """``cswap switch 3``; the config it left. Without ``existing`` the file
    is gone by the time it is written, so the stored one is written whole."""
    config = machine.s._get_claude_config_path()
    config.write_text(
        json.dumps({"oauthAccount": identity("b"), "projects": {}}))
    if not existing:
        write = machine.s._write_credentials

        def write_then_lose_the_config(credentials):
            write(credentials)
            config.unlink()

        monkeypatch.setattr(
            machine.s, "_write_credentials", write_then_lose_the_config)

    machine.s.switch_to("3", json_output=True, force=force)

    assert token_of(machine.s._read_credentials()) == "rt-c-1"
    written = json.loads(config.read_text())
    assert ("projects" in written) is existing
    return written["oauthAccount"]


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("force", [False, True])
def test_a_switch_writes_the_pinned_account(
    machine, monkeypatch, force, existing
):
    package(monkeypatch, remembered_pin_identity=remembering(REMEMBERED))
    stored = machine.stored()[2]["3"]

    named = switched(machine, monkeypatch, force=force, existing=existing)

    assert named == REMEMBERED
    assert machine.stored()[2]["3"] == stored


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("case", [*NO_ANSWER, *NO_ACCOUNT])
def test_a_switch_without_an_answer_writes_the_targets_name(
    machine, monkeypatch, case, force
):
    answer_nothing(monkeypatch, case, "remembered_pin_identity")

    named = switched(machine, monkeypatch, force=force, existing=True)

    assert named == identity("c")


def launched_env(machine, monkeypatch, slot: str = "") -> dict:
    """The env handed to claude: by ``cswap run slot``, or by the hand-over
    alone without one."""
    seen: dict = {}

    def hand_over(*args, **kwargs):
        seen["env"] = kwargs.get("env") or args[2]
        raise SystemExit(0)

    monkeypatch.setattr(session_mod.os, "execvpe", hand_over)
    monkeypatch.setattr(session_mod.subprocess, "run", hand_over)
    monkeypatch.setattr(session_mod.shutil, "which", lambda name: name)
    sessions = session_mod.SessionManager(machine.s)
    with pytest.raises(SystemExit):
        if slot:
            sessions.run(slot, [])
        else:
            sessions._exec("claude", [], {"A": "1"})
    return seen["env"]


def test_a_launch_gets_the_packages_env(machine, monkeypatch):
    package(
        monkeypatch,
        launch_env=lambda by, env: {**env, "BY": str(by is machine.s)},
    )

    assert launched_env(machine, monkeypatch) == {"A": "1", "BY": "True"}


@pytest.mark.parametrize("kind", ["oauth", "api_key"])
def test_a_session_profile_is_not_routed(machine, monkeypatch, kind):
    asked = Mock(return_value={"ROUTED": "1"})
    package(monkeypatch, launch_env=asked)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    profile = session_mod.session_dir_for(
        machine.s.backup_dir, "3", "c@example.com")
    expected = session_mod._probe_env(profile)
    if kind == "api_key":
        data = machine.s._get_sequence_data()
        data["accounts"]["3"]["kind"] = "api_key"
        machine.s._write_json(machine.s.sequence_file, data)
        machine.store("c", API_KEY)
        expected["ANTHROPIC_API_KEY"] = API_KEY
    else:
        monkeypatch.setattr(
            session_mod.SessionManager, "setup_session",
            lambda *a, **k: (profile, "3", "c@example.com"))

    assert launched_env(machine, monkeypatch, "3") == expected
    asked.assert_not_called()


def test_a_launch_on_the_default_login_gets_the_packages_env(
    machine, monkeypatch
):
    package(monkeypatch, launch_env=lambda by, env: {"ROUTED": "1"})

    assert launched_env(machine, monkeypatch, "1") == {"ROUTED": "1"}


def test_a_package_that_fails_half_way_leaves_the_env_alone(
    machine, monkeypatch
):
    def launch_env(by, env):
        env["A"] = "half"
        raise RuntimeError("boom")

    package(monkeypatch, launch_env=launch_env)

    assert launched_env(machine, monkeypatch) == {"A": "1"}


@pytest.mark.parametrize("force", [False, True])
def test_an_interrupted_package_call_leaves_the_login_and_the_config(
    machine, monkeypatch, force
):
    package(
        monkeypatch, remembered_pin_identity=raiser(KeyboardInterrupt()))
    config = machine.s._get_claude_config_path().read_bytes()

    with pytest.raises(KeyboardInterrupt):
        machine.s.switch_to("3", json_output=True, force=force)

    assert machine.s._read_credentials() == login("a")
    assert machine.s._get_claude_config_path().read_bytes() == config


@pytest.mark.parametrize("case", NO_ANSWER)
def test_a_launch_without_an_answer_keeps_its_env(machine, monkeypatch, case):
    answer_nothing(monkeypatch, case, "launch_env")

    assert launched_env(machine, monkeypatch) == {"A": "1"}


@pytest.mark.parametrize("answer", ["env", ["A"], {"A": 1}, {1: "a"}, {}])
def test_an_env_that_is_not_text_is_not_used(machine, monkeypatch, answer):
    package(monkeypatch, launch_env=lambda *args: answer)

    assert launched_env(machine, monkeypatch) == {"A": "1"}


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_goes_through_a_package_call(monkeypatch, error):
    package(monkeypatch, launch_env=raiser(error()))

    with pytest.raises(error):
        pin.ask("launch_env")


@pytest.mark.parametrize("state", ["no folder", "cleared"])
def test_without_a_pin_the_package_is_not_asked(temp_home, monkeypatch, state):
    """A record from a shared settings file names B, and no pin stands."""
    monkeypatch.setattr(LOOKUP, profile_of)
    machine = Machine()
    machine.pin(file=False, cleared=True)
    if state == "no folder":
        shutil.rmtree(machine.s.backup_dir / "pin-proxy")
    machine.name_in_config("a")
    machine.s._write_credentials(login("a"))
    imported = unimportable(monkeypatch)
    read = Mock()
    monkeypatch.setattr(pin, "settings", read)
    stored = json.loads(machine.stored()[2]["3"])["oauthAccount"]
    expected = temp_home / "expected.json"
    machine.s._write_json(expected, {"oauthAccount": stored})

    machine.s.switch_to("3", json_output=True)
    snapshot = machine.s.accounts_snapshot(fetch=set())
    env = launched_env(machine, monkeypatch)

    assert machine.s._get_claude_config_path().read_bytes() == (
        expected.read_bytes())
    assert machine.s._read_credentials() == login("c")
    assert not any(account.cloud_pinned for account in snapshot.accounts)
    assert env == {"A": "1"}
    assert not imported
    assert not read.mock_calls


# A new login the machine cannot place: the server names its account.

# C signs in anew: a sign-in date that no stored login has.
NEW = login("c", 2, stamp="c")
RENEWED = login("c", 3, stamp="c")


@pytest.fixture
def quota(monkeypatch):
    """The usage endpoint accepting every token."""
    reading = {"five_hour": {"pct": 1.0}, "seven_day": {"pct": 1.0}}
    monkeypatch.setattr(
        oauth, "try_fetch_usage_for_account",
        Mock(return_value=oauth.UsageOutcome(reading)))


@pytest.fixture
def lookups(monkeypatch, quota):
    """The profile endpoint, counted."""
    asked = Mock(side_effect=profile_of)
    monkeypatch.setattr(LOOKUP, asked)
    return asked


def signed_in(config: str, *, pinned: bool = False, live: str = NEW) -> Machine:
    """A machine whose live login is ``live``, the config naming ``config``."""
    machine = Machine()
    if pinned:
        machine.pin()
    machine.name_in_config(config)
    machine.s._write_credentials(live)
    now = [time.time()]
    machine.s._usage_store.clock = lambda: now[0]
    machine.later = lambda by=3600: now.__setitem__(0, now[0] + by)
    return machine


def strike(machine: Machine, who: str) -> None:
    """The server has refused the stored login of ``who``."""
    num = SLOTS[who]
    machine.s._usage_store.record(
        {num: FetchRecord(
            error="invalid_grant",
            struck_fp=oauth.credential_fingerprint(login(who)))},
        {num: (f"{who}@example.com", f"org-{who}")})


def tick(machine: Machine, **options) -> list:
    events: list = []
    AutoSwitchEngine(
        machine.s, settings.AutoSwitchSettings(), events.append, **options
    ).tick()
    return events


def usage_pass(machine: Machine) -> dict:
    return machine.s.usage_entries_by_account()


# "d" is an account with no slot.
NO_SLOT_ACTIVE = [("b", True), ("d", False)]
UNPLACED = pytest.mark.parametrize(
    "config, pinned", NO_SLOT_ACTIVE, ids=["pinned", "unmanaged-name"])
CHECK = pytest.mark.parametrize(
    "check", [tick, usage_pass], ids=["tick", "usage-pass"])


@CHECK
@UNPLACED
def test_a_login_no_slot_is_active_for_is_saved_in_its_accounts_slot(
    temp_home, lookups, config, pinned, check
):
    machine = signed_in(config, pinned=pinned)

    check(machine)

    assert machine.holders(NEW) == "3"
    assert machine.s.current_account_number() == "3"
    assert machine.s._get_sequence_data()["activeAccountNumber"] == 1
    assert machine.s._read_credentials() == NEW
    assert lookups.call_count == 1


def test_the_tick_goes_on_with_the_slot_it_saved(temp_home, lookups):
    machine = signed_in("d")

    events = tick(machine)

    assert events[0].active["number"] == 3


def test_a_dry_run_saves_no_login(temp_home, lookups):
    machine = signed_in("d")

    tick(machine, dry_run=True)

    assert machine.holders(NEW) == ""
    lookups.assert_not_called()


@pytest.mark.parametrize("config", ["d", "a"], ids=["unmanaged-name", "managed"])
def test_a_renewal_of_a_saved_login_is_saved_too(temp_home, lookups, config):
    machine = signed_in(config)
    usage_pass(machine)
    assert machine.holders(NEW) == "3"

    machine.s._write_credentials(RENEWED)
    machine.later()
    usage_pass(machine)

    assert machine.holders(RENEWED) == "3"


@pytest.mark.parametrize("struck", [False, True], ids=["working", "struck"])
def test_a_login_the_config_gives_another_account_is_saved_in_its_own(
    temp_home, lookups, struck
):
    machine = signed_in("a")
    if struck:
        strike(machine, "c")
    before = machine.backup("1")

    usage_pass(machine)

    assert machine.holders(NEW) == "3"
    assert machine.backup("1") == before
    assert machine.s._get_sequence_data()["activeAccountNumber"] == 1
    machine.later()
    entry = usage_pass(machine)["3"]
    assert (entry.sentinel, entry.auth_dead_strikes) == (None, 0)
    assert lookups.call_count == 1


def test_a_login_whose_ids_name_another_account_is_saved_in_its_own(
    temp_home, lookups
):
    live = login("c", 2, ids="c")
    machine = signed_in("a", live=live)

    usage_pass(machine)

    assert machine.holders(live) == "3"


@pytest.mark.parametrize("config", ["e", "a"], ids=["unmanaged-name", "managed"])
def test_a_login_of_an_account_with_no_slot_is_asked_about_once(
    temp_home, lookups, config
):
    live = login("d", 2)
    machine = signed_in(config, live=live)
    before = machine.stored()

    for _ in range(3):
        usage_pass(machine)
        machine.later()

    assert machine.stored() == before
    assert lookups.call_count == 1


def test_a_failed_lookup_is_asked_again(temp_home, lookups):
    machine = signed_in("d")
    lookups.side_effect = silent
    usage_pass(machine)
    assert machine.holders(NEW) == ""

    lookups.side_effect = profile_of
    machine.later()
    usage_pass(machine)

    assert machine.holders(NEW) == "3"


@pytest.mark.parametrize(
    "config, later", [("d", "d"), ("a", "a"), ("d", "a")],
    ids=["unmanaged-name", "managed", "named-since"])
def test_a_login_that_could_not_be_saved_is_saved_later_with_no_request(
    temp_home, lookups, config, later
):
    machine = signed_in(config)
    with patch("claude_swap.switcher.claude_credentials_lock",
               side_effect=ClaudeCodeLockTimeout("held")):
        usage_pass(machine)
    assert machine.holders(NEW) == ""

    machine.name_in_config(later)
    machine.later()
    usage_pass(machine)

    assert machine.holders(NEW) == "3"
    assert lookups.call_count == 1


def test_a_slot_with_no_account_id_takes_its_login(temp_home, lookups):
    machine = signed_in("d")
    set_slot(machine, uuid="")

    usage_pass(machine)

    assert machine.holders(NEW) == "3"


@pytest.mark.parametrize("case", ["degraded", "expired", "other-store"])
def test_a_login_that_cannot_be_asked_about_is_left_alone(
    temp_home, lookups, monkeypatch, case
):
    live = login("c", 2, stamp="c", expires=1_000) if case == "expired" else NEW
    machine = signed_in("d", live=live)
    if case == "degraded":
        monkeypatch.setattr(
            machine.s, "_read_active_credentials",
            lambda: ActiveCredentials(live, False, True))
    if case == "other-store":
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(temp_home))

    tick(machine)
    usage_pass(machine)

    assert machine.holders(live) == ""
    lookups.assert_not_called()


@pytest.mark.parametrize("command", [
    lambda m: m.s.usage_entries_by_account(fetch=set()),
    lambda m: m.s.accounts_snapshot(fetch=set()),
    lambda m: m.s.switch_to("1", json_output=True),
], ids=["store-only-pass", "store-only-snapshot", "switch-to"])
def test_a_command_that_reads_no_usage_saves_no_login(
    temp_home, lookups, command
):
    machine = signed_in("d")
    held = machine.backup("3")

    command(machine)

    assert machine.backup("3") == held


def test_a_placed_login_costs_no_lookup(temp_home, lookups):
    machine = signed_in("a", live=login("a"))

    usage_pass(machine)

    lookups.assert_not_called()


def session_login(machine: Machine, *, running: bool) -> tuple[Path, str]:
    """A newer login in the ``cswap run`` session of C's slot."""
    own = login("c", 5, stamp="c")
    folder = machine.s._session_dir("3", "c@example.com")
    folder.mkdir(parents=True)
    (folder / ".credentials.json").write_text(own)
    (folder / ".claude.json").write_text(
        json.dumps({"oauthAccount": identity("c")}))
    if running:
        (folder / "sessions").mkdir()
        (folder / "sessions" / f"{os.getpid()}.json").write_text(
            json.dumps({"pid": os.getpid()}))
    return folder, own


@pytest.mark.parametrize("running", [False, True], ids=["closed", "running"])
def test_a_newer_login_in_a_marked_slots_session_is_not_dropped(
    temp_home, lookups, running
):
    machine = signed_in("d")
    strike(machine, "c")
    folder, own = session_login(machine, running=running)

    for _ in range(2):
        usage_pass(machine)
        machine.later()

        assert machine.holders(NEW) == ""
        assert (folder / ".credentials.json").read_text() == own
        assert not session_mod.is_session_stale(folder)


@pytest.mark.parametrize("marked", [False, True], ids=["not-marked", "condemned"])
def test_a_session_login_that_no_mark_protects_gives_way(
    temp_home, lookups, marked
):
    machine = signed_in("d")
    session_login(machine, running=False)
    if marked:
        # A strike with no fingerprint condemns the slot and its session.
        machine.s._usage_store.record(
            {"3": FetchRecord(error="invalid_grant")},
            {"3": ("c@example.com", "org-c")})

    usage_pass(machine)

    assert machine.holders(NEW) == "3"


def test_an_empty_slot_takes_its_login(temp_home, lookups):
    machine = signed_in("d")
    machine.s._delete_account_credentials("3", "c@example.com")

    usage_pass(machine)

    assert machine.holders(NEW) == "3"


SETUP_TOKEN = json.dumps({"claudeAiOauth": {"accessToken": "at-c-setup"}})


@pytest.mark.parametrize(
    "held", [API_KEY, SETUP_TOKEN], ids=["api-key", "setup-token"])
def test_a_slot_that_holds_a_key_or_a_token_keeps_it(temp_home, lookups, held):
    machine = signed_in("d")
    set_slot(machine, uuid="")
    if held == API_KEY:
        set_slot(machine, kind="api_key")
    machine.store("c", held)

    for check in (usage_pass, tick, usage_pass):
        check(machine)
        machine.later()

        assert machine.s._read_account_credentials(
            "3", "c@example.com") == held
    assert lookups.call_count == 1


def set_slot(machine: Machine, **changes) -> None:
    """Change what the account list records about C's slot."""
    data = machine.s._get_sequence_data()
    data["accounts"]["3"] |= changes
    machine.s._write_json(machine.s.sequence_file, data)


def add_fourth(machine: Machine, email: str, uuid: str) -> None:
    """Slot 4, in organisation ``org-d``, holding D's login."""
    data = machine.s._get_sequence_data()
    data["accounts"]["4"] = {
        "email": email, "uuid": uuid, "organizationUuid": "org-d",
        "organizationName": "Org D",
    }
    data["sequence"].append(4)
    machine.s._write_json(machine.s.sequence_file, data)
    machine.s._write_account_credentials("4", email, login("d"))
    config = json.dumps({"oauthAccount": identity("d")})
    machine.s._write_account_config("4", email, config)


def logins_by_organisation(machine: Machine) -> dict:
    rows = machine.s._get_sequence_data()["accounts"]
    return {
        row["organizationUuid"]: machine.backup(num)["refreshToken"]
        for num, row in rows.items()
    }


def once(change):
    """``change``, made at the first call only."""
    pending = [change]

    def run():
        if pending:
            pending.pop()()

    return run


def at_the_lock_after_the_answer(monkeypatch, machine, lookups, change) -> None:
    """``change`` lands after the server's answer, before the account list is
    next locked."""
    answered = []
    change = once(change)

    def answer(token):
        answered.append(token)
        return profile_of(token)

    lookups.side_effect = answer
    enter = FileLock.__enter__

    def enter_late(lock):
        if answered and lock.lock_path == machine.s.lock_file:
            change()
        return enter(lock)

    monkeypatch.setattr(FileLock, "__enter__", enter_late)


@pytest.mark.parametrize("config", ["e", "a"], ids=["unmanaged-name", "managed"])
def test_a_swap_while_the_account_id_is_recorded_crosses_no_logins(
    temp_home, lookups, monkeypatch, config
):
    machine = signed_in(config)
    add_fourth(machine, "d@example.com", "uuid-d")
    set_slot(machine, uuid="")
    swap = once(lambda: machine.s.swap_accounts("3", "4"))
    record = machine.s.backfill_account_uuid

    def swap_first(*args, **kwargs):
        swap()
        record(*args, **kwargs)

    monkeypatch.setattr(machine.s, "backfill_account_uuid", swap_first)

    usage_pass(machine)

    assert logins_by_organisation(machine)["org-d"] == "rt-d-1"


@pytest.mark.parametrize("config", ["e", "a"], ids=["unmanaged-name", "managed"])
def test_a_swap_between_the_match_and_the_write_crosses_no_logins(
    temp_home, lookups, monkeypatch, config
):
    """One email in two organisations: one backup name per slot number."""
    machine = signed_in(config)
    add_fourth(machine, "c@example.com", "uuid-c")
    swap = once(lambda: machine.s.swap_accounts("3", "4"))
    match = machine.s._resolved_matches_slot_identity

    def match_then_swap(num, resolved):
        answer = match(num, resolved)
        if answer:
            swap()
        return answer

    monkeypatch.setattr(
        machine.s, "_resolved_matches_slot_identity", match_then_swap)
    at_the_lock_after_the_answer(monkeypatch, machine, lookups, swap)

    usage_pass(machine)

    held = logins_by_organisation(machine)
    assert held["org-d"] == "rt-d-1"
    assert held["org-c"] in ("rt-c-1", "rt-c-2")


@pytest.mark.parametrize("config", ["d", "a"], ids=["unmanaged-name", "managed"])
@pytest.mark.parametrize("blank", ["answer", "slot"])
def test_a_login_not_named_by_organisation_on_both_sides_is_not_saved(
    temp_home, lookups, config, blank
):
    machine = signed_in(config)
    if blank == "answer":
        lookups.side_effect = lambda token: {
            **profile_of(token), "organizationUuid": None}
    else:
        set_slot(machine, organizationUuid="")
    before = machine.stored()

    usage_pass(machine)

    assert machine.stored() == before


@pytest.mark.parametrize("case", ["add-token", "setup-token", "session-login"])
def test_what_lands_in_the_slot_before_the_lock_is_kept(
    temp_home, lookups, monkeypatch, case
):
    machine = signed_in("d")
    if case == "add-token":
        set_slot(machine, organizationUuid="")
        change = lambda: machine.s.add_account_from_token(
            "tok-c-setup", "c@example.com")
    elif case == "setup-token":
        change = lambda: machine.store("c", SETUP_TOKEN)
    else:
        strike(machine, "c")
        change = lambda: session_login(machine, running=False)
    at_the_lock_after_the_answer(monkeypatch, machine, lookups, change)

    usage_pass(machine)

    stored = machine.s._read_account_credentials("3", "c@example.com")
    if case == "session-login":
        folder = machine.s._session_dir("3", "c@example.com")
        assert stored == login("c")
        assert not session_mod.is_session_stale(folder)
    else:
        assert token_of(NEW) not in stored
        assert "tok-c-setup" in stored or stored == SETUP_TOKEN


def test_a_failing_lookup_is_not_repeated_on_every_pass(temp_home, lookups):
    machine = signed_in("d")
    lookups.side_effect = silent

    for _ in range(200):  # ten minutes of passes three seconds apart
        usage_pass(machine)
        machine.later(3)

    assert 1 < lookups.call_count <= 5
    lookups.side_effect = profile_of
    machine.later()
    usage_pass(machine)
    assert machine.holders(NEW) == "3"


@pytest.mark.parametrize("why", ["busy", "busy-roster", "replaced"])
def test_the_tick_takes_no_slot_for_a_login_it_could_not_save(
    temp_home, lookups, monkeypatch, why
):
    machine = signed_in("d")
    before = machine.stored()[1]
    if why == "busy":
        monkeypatch.setattr(
            "claude_swap.switcher.claude_credentials_lock",
            Mock(side_effect=ClaudeCodeLockTimeout("held")))
    elif why == "busy-roster":  # while the account id is recorded
        set_slot(machine, uuid="")
        monkeypatch.setattr(
            machine.s, "backfill_account_uuid",
            Mock(side_effect=LockError("held")))
    else:
        at_the_lock_after_the_answer(
            monkeypatch, machine, lookups,
            lambda: machine.s._write_credentials(login("d", 2)))

    events = tick(machine)

    assert machine.stored()[1] == before
    assert events[0].active is None
    assert events[1].reason == "unmanaged-active-account"


def test_a_config_that_names_no_account_is_left_to_the_user(temp_home, lookups):
    machine = signed_in("d")
    machine.s._get_claude_config_path().write_text("{}")
    before = machine.stored()

    events = tick(machine)
    usage_pass(machine)

    assert events[0].active is None
    assert events[1].reason == "no-active-account"
    assert machine.stored() == before
    lookups.assert_not_called()
