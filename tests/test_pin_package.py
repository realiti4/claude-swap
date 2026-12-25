"""What claude-swap asks of the optional ``cswap_pin`` package."""

from __future__ import annotations

import importlib.machinery
import json
import sys
import types
from unittest.mock import patch

import pytest

from claude_swap import session as session_mod
from claude_swap.exceptions import ConfigError
from claude_swap.switcher import ClaudeAccountSwitcher

PINNED = {
    "emailAddress": "pinned@example.com",
    "organizationUuid": "org-pin",
    "accountUuid": "uuid-3",
}


def stand_in(monkeypatch, **functions) -> None:
    """Make ``cswap_pin.proxy`` a module holding ``functions``."""
    package = types.ModuleType("cswap_pin")
    package.__spec__ = importlib.machinery.ModuleSpec("cswap_pin", None)
    package.proxy = types.ModuleType("cswap_pin.proxy")
    vars(package.proxy).update(functions)
    monkeypatch.setitem(sys.modules, "cswap_pin", package)
    monkeypatch.setitem(sys.modules, "cswap_pin.proxy", package.proxy)


def remembers(monkeypatch, identity=PINNED) -> None:
    def remembered_pin_identity(certdir):
        assert certdir.name == "pin-proxy"
        return identity

    stand_in(monkeypatch, remembered_pin_identity=remembered_pin_identity)


def identity(num: str) -> dict:
    if num == "3":
        return dict(PINNED)
    return {
        "emailAddress": f"user{num}@example.com",
        "organizationUuid": "",
        "accountUuid": f"uuid-{num}",
    }


def login(num: str, generation: int = 1) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{num}-{generation}",
        "refreshToken": f"rt-{num}-{generation}",
        "expiresAt": 4_000_000_000_000 + generation,
    }})


@pytest.fixture
def switcher(temp_home) -> ClaudeAccountSwitcher:
    """Three slots, slot 1 live, slot 3 the one the package pinned."""
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    accounts = {}
    for num in ("1", "2", "3"):
        who = identity(num)
        accounts[num] = {
            "email": who["emailAddress"],
            "uuid": who["accountUuid"],
            "organizationUuid": who["organizationUuid"],
        }
        switcher._write_account_credentials(num, who["emailAddress"], login(num))
        switcher._write_account_config(
            num, who["emailAddress"], json.dumps({"oauthAccount": who})
        )
    switcher._write_json(switcher.sequence_file, {
        "activeAccountNumber": 1, "sequence": [1, 2, 3], "accounts": accounts,
    })
    switcher._write_credentials(login("1"))
    switcher._write_json(
        switcher._get_claude_config_path(),
        {"oauthAccount": identity("1"), "projects": {"/p": {}}},
    )
    return switcher


def config(switcher) -> dict:
    return json.loads(switcher._get_claude_config_path().read_text())


def stored_config(switcher, num: str) -> str:
    return switcher._read_account_config(num, identity(num)["emailAddress"])


def assert_switched_under_the_pin(switcher, target_config: str) -> None:
    assert config(switcher)["oauthAccount"] == PINNED
    assert switcher._read_credentials() == login("2")
    assert switcher._get_sequence_data()["activeAccountNumber"] == 2
    assert stored_config(switcher, "2") == target_config


class TestSwitchNamesThePinnedAccount:
    @pytest.mark.parametrize("existing", [True, False])
    def test_ordinary_switch(self, switcher, monkeypatch, existing):
        remembers(monkeypatch)
        before = stored_config(switcher, "2")
        write = switcher._write_credentials

        def write_then_lose_the_config(creds):
            write(creds)
            if not existing:
                switcher._get_claude_config_path().unlink()

        monkeypatch.setattr(
            switcher, "_write_credentials", write_then_lose_the_config
        )

        switcher.switch_to("2", json_output=True)

        assert_switched_under_the_pin(switcher, before)
        assert ("projects" in config(switcher)) is existing

    @pytest.mark.parametrize("existing", [True, False])
    def test_direct_activation(self, switcher, monkeypatch, existing):
        remembers(monkeypatch)
        before = stored_config(switcher, "2")
        if not existing:
            switcher._get_claude_config_path().unlink()

        switcher.switch_to("2", json_output=True, force=True)

        assert_switched_under_the_pin(switcher, before)
        assert ("projects" in config(switcher)) is existing

    @pytest.mark.parametrize("force", [False, True])
    def test_a_target_backup_without_an_identity_is_still_refused(
        self, switcher, monkeypatch, force
    ):
        remembers(monkeypatch)
        switcher._write_account_config("2", "user2@example.com", "{}")

        with pytest.raises(Exception, match="Invalid oauthAccount in backup"):
            switcher.switch_to("2", json_output=True, force=force)

        assert config(switcher)["oauthAccount"] == identity("1")


class PackagePanic(BaseException):
    """What a panic in a Rust binding looks like: not an ``Exception``."""


def raiser(error: BaseException):
    def call(*args):
        raise error

    return call


WITHOUT_AN_ANSWER = {
    "absent": None,
    "function missing": {},
    "raising": RuntimeError("boom"),
    "panicking": PackagePanic("boom"),
    "none": lambda *args: None,
    "not a dict": lambda *args: "pinned@example.com",
    # Written to .claude.json this would read as signed out.
    "no address": lambda *args: {"accountUuid": "uuid-3"},
}


def install(monkeypatch, case: str, name: str) -> None:
    behaviour = WITHOUT_AN_ANSWER[case]
    if case == "absent":
        monkeypatch.setitem(sys.modules, "cswap_pin", None)
        return
    if isinstance(behaviour, BaseException):
        behaviour = raiser(behaviour)
    stand_in(monkeypatch, **({name: behaviour} if behaviour else {}))


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("case", WITHOUT_AN_ANSWER)
def test_switch_without_an_answer_is_unchanged(
    switcher, monkeypatch, tmp_path, case, force
):
    install(monkeypatch, case, "remembered_pin_identity")
    expected = tmp_path / "expected.json"
    switcher._write_json(
        expected, {**config(switcher), "oauthAccount": identity("2")}
    )

    switcher.switch_to("2", json_output=True, force=force)

    assert switcher._get_claude_config_path().read_bytes() == expected.read_bytes()
    assert switcher._read_credentials() == login("2")


class Launched(Exception):
    pass


def launched_env(switcher, monkeypatch, env: dict) -> dict:
    """The env ``_exec`` hands to claude."""
    seen: dict = {}

    def hand_over(*args, **kwargs):
        seen["env"] = kwargs.get("env") or args[2]
        raise Launched

    monkeypatch.setattr(session_mod.os, "execvpe", hand_over)
    monkeypatch.setattr(session_mod.subprocess, "run", hand_over)
    with pytest.raises(Launched):
        session_mod.SessionManager(switcher)._exec("claude", [], env)
    return seen["env"]


class TestLaunch:
    def test_the_package_env_is_handed_over(self, switcher, monkeypatch):
        calls = []

        def launch_env(asked_by, env):
            calls.append(asked_by)
            return {**env, "HTTPS_PROXY": "http://127.0.0.1:1"}

        stand_in(monkeypatch, launch_env=launch_env)

        env = launched_env(switcher, monkeypatch, {"A": "1"})

        assert env == {"A": "1", "HTTPS_PROXY": "http://127.0.0.1:1"}
        assert calls == [switcher]

    # The last two are about the identity, not about a launch's env.
    @pytest.mark.parametrize("case", list(WITHOUT_AN_ANSWER)[:-2])
    def test_without_an_answer_the_env_is_the_same(
        self, switcher, monkeypatch, case
    ):
        install(monkeypatch, case, "launch_env")

        assert launched_env(switcher, monkeypatch, {"A": "1"}) == {"A": "1"}


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_goes_through(monkeypatch, error):
    from claude_swap import pin_package

    stand_in(monkeypatch, launch_env=raiser(error()))

    with pytest.raises(error):
        pin_package.ask("launch_env")


class TestTheLoginUnderThePin:
    """After a switch ``.claude.json`` names the pinned account, so that name
    must not be read as the owner of the live login."""

    def switch_to_slot_2_then_rotate(self, switcher, monkeypatch) -> None:
        """Switch under the pin, then let Claude Code refresh slot 2's login."""
        remembers(monkeypatch)
        switcher.switch_to("2", json_output=True)
        switcher._write_credentials(login("2", 2))

    def test_the_active_account_stays_the_switched_one(self, switcher, monkeypatch):
        self.switch_to_slot_2_then_rotate(switcher, monkeypatch)

        assert switcher.current_account_number() == "2"

    def test_an_unchanged_login_needs_no_lookup(self, switcher, monkeypatch):
        remembers(monkeypatch)
        switcher.switch_to("2", json_output=True)

        with patch("claude_swap.oauth.fetch_oauth_profile") as lookup:
            switcher.switch_to("1", json_output=True)

        lookup.assert_not_called()

    def test_an_add_does_not_file_the_login_under_the_pinned_account(
        self, switcher, monkeypatch
    ):
        # The ownership lookup gives no answer here, as it does offline.
        self.switch_to_slot_2_then_rotate(switcher, monkeypatch)

        with pytest.raises(ConfigError, match="pinned account"):
            switcher.add_account()

        assert switcher._read_account_credentials(
            "3", PINNED["emailAddress"]
        ) == login("3")

    def test_a_sign_in_as_the_pinned_account_can_still_be_added(
        self, switcher, monkeypatch
    ):
        remembers(monkeypatch)
        switcher.switch_to("2", json_output=True)
        signed_in = json.loads(login("3", 2))
        signed_in["claudeAiOauth"].update(
            accountUuid="uuid-3", organizationUuid="org-pin"
        )
        switcher._write_credentials(json.dumps(signed_in))

        switcher.add_account()

        stored = switcher._read_account_credentials("3", PINNED["emailAddress"])
        assert json.loads(stored)["claudeAiOauth"]["refreshToken"] == "rt-3-2"

    @pytest.mark.parametrize(
        "num, expected", [("3", ("updated", "3", False)), ("2", ("kept", "2", True))]
    )
    def test_a_new_sign_in_knows_which_account_is_live(
        self, switcher, monkeypatch, num, expected
    ):
        self.switch_to_slot_2_then_rotate(switcher, monkeypatch)
        who = identity(num)
        result = types.SimpleNamespace(
            email=who["emailAddress"],
            organization_uuid=who["organizationUuid"],
            organization_name="",
            account_uuid=who["accountUuid"],
            config=json.dumps({"oauthAccount": who}),
        )

        assert switcher._store_sign_in(result, login(num, 3), None, None) == expected

    def test_a_forced_switch_reports_the_account_it_left(self, switcher, monkeypatch):
        self.switch_to_slot_2_then_rotate(switcher, monkeypatch)

        result = switcher.switch_to("1", json_output=True, force=True)

        assert result["from"] == {"number": 2, "email": "user2@example.com"}

    def test_the_default_login_stays_protected_from_another_profile(
        self, switcher, monkeypatch, tmp_path
    ):
        remembers(monkeypatch)
        switcher.switch_to("2", json_output=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

        assert switcher._is_default_login_from_another_profile(
            "user2@example.com", ""
        )

    def test_the_next_switch_backs_the_login_up_into_its_own_slot(
        self, switcher, monkeypatch
    ):
        self.switch_to_slot_2_then_rotate(switcher, monkeypatch)

        def profile(token):
            num = token.split("-")[1]
            who = identity(num)
            return {
                "email": who["emailAddress"],
                "organizationUuid": who["organizationUuid"],
                "uuid": who["accountUuid"],
            }

        with patch("claude_swap.oauth.fetch_oauth_profile", profile):
            result = switcher.switch_to("1", json_output=True)

        assert result["from"]["number"] == 2
        assert result["warnings"] == []
        assert switcher._read_account_credentials(
            "2", "user2@example.com"
        ) == login("2", 2)
        assert switcher._read_account_credentials(
            "3", PINNED["emailAddress"]
        ) == login("3")
        assert json.loads(stored_config(switcher, "2"))["oauthAccount"][
            "emailAddress"
        ] == "user2@example.com"

    def test_a_sign_in_as_the_pinned_account_is_not_filed_under_the_active_one(
        self, switcher, monkeypatch
    ):
        remembers(monkeypatch)
        switcher.switch_to("2", json_output=True)
        switcher._write_credentials(login("3", 2))

        switcher.switch_to("1", json_output=True)

        assert switcher._read_account_credentials(
            "2", "user2@example.com"
        ) == login("2")
