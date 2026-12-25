"""What claude-swap asks of the optional ``cswap_pin`` package."""

from __future__ import annotations

import importlib.machinery
import json
import sys
import types
from unittest.mock import patch

import pytest

from claude_swap import oauth, session as session_mod, signin, transfer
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


def login(num: str, generation: int = 1, *, ids=False, expires=None) -> str:
    stamped = {"accountUuid": identity(num)["accountUuid"]} if ids else {}
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{num}-{generation}",
        "refreshToken": f"rt-{num}-{generation}",
        "expiresAt": expires or 4_000_000_000_000 + generation,
        **stamped,
    }})


def profile(token: str) -> dict:
    """The server's answer for a ``login`` access token."""
    who = identity(token.split("-")[1])
    return {
        "email": who["emailAddress"],
        "organizationUuid": who["organizationUuid"],
        "uuid": who["accountUuid"],
    }


PROFILE = "claude_swap.oauth.fetch_oauth_profile"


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


@pytest.fixture
def pinned(switcher, monkeypatch) -> ClaudeAccountSwitcher:
    """Switched to slot 2 under the pin: ``.claude.json`` names slot 3."""
    remembers(monkeypatch)
    switcher.switch_to("2", json_output=True)
    return switcher


def config(switcher) -> dict:
    return json.loads(switcher._get_claude_config_path().read_text())


def backup(switcher, num: str) -> str:
    return switcher._read_account_credentials(num, identity(num)["emailAddress"])


def stored_config(switcher, num: str) -> str:
    return switcher._read_account_config(num, identity(num)["emailAddress"])


def collect(switcher, refreshed: str | None = None) -> list[str]:
    """One usage pass; the logins whose grant it posted."""
    posted: list[str] = []

    def refresh(credentials, *args, **kwargs):
        posted.append(credentials)
        return oauth.RefreshOutcome(refreshed, None if refreshed else "transient")

    usage = oauth.UsageOutcome({"five_hour": {"pct": 22}})
    with patch(
        "claude_swap.oauth.try_fetch_usage_for_account", return_value=usage
    ), patch("claude_swap.oauth.try_refresh_oauth_credentials", refresh):
        switcher._collect_usage_entries(switcher._build_accounts_info())
    return posted


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("force", [False, True])
def test_a_switch_names_the_pinned_account(
    switcher, monkeypatch, force, existing
):
    remembers(monkeypatch)
    before = stored_config(switcher, "2")
    write = switcher._write_credentials

    def write_then_lose_the_config(creds):
        write(creds)
        if not existing:
            switcher._get_claude_config_path().unlink()

    monkeypatch.setattr(switcher, "_write_credentials", write_then_lose_the_config)

    switcher.switch_to("2", json_output=True, force=force)

    assert config(switcher)["oauthAccount"] == PINNED
    assert ("projects" in config(switcher)) is existing
    assert switcher._read_credentials() == login("2")
    assert switcher._get_sequence_data()["activeAccountNumber"] == 2
    assert stored_config(switcher, "2") == before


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


def launched_env(monkeypatch, launch) -> dict:
    """The env ``launch`` hands to claude."""
    seen: dict = {}

    def hand_over(*args, **kwargs):
        seen["env"] = kwargs.get("env") or args[2]
        raise Launched

    monkeypatch.setattr(session_mod.os, "execvpe", hand_over)
    monkeypatch.setattr(session_mod.subprocess, "run", hand_over)
    with pytest.raises(Launched):
        launch()
    return seen["env"]


def exec_env(switcher, monkeypatch) -> dict:
    manager = session_mod.SessionManager(switcher)
    return launched_env(
        monkeypatch, lambda: manager._exec("claude", [], {"A": "1"})
    )


def test_the_package_env_is_handed_to_claude(switcher, monkeypatch):
    stand_in(
        monkeypatch,
        launch_env=lambda asked_by, env: {**env, "BY": str(asked_by is switcher)},
    )

    assert exec_env(switcher, monkeypatch) == {"A": "1", "BY": "True"}


# The last two are about the identity, not about a launch's env.
@pytest.mark.parametrize("case", list(WITHOUT_AN_ANSWER)[:-2])
def test_a_launch_without_an_answer_keeps_its_env(switcher, monkeypatch, case):
    install(monkeypatch, case, "launch_env")

    assert exec_env(switcher, monkeypatch) == {"A": "1"}


@pytest.mark.parametrize("answer", ["env", ["A"], {"A": 1}, {1: "a"}, {}])
def test_an_env_that_is_not_text_is_not_used(switcher, monkeypatch, answer):
    stand_in(monkeypatch, launch_env=lambda *args: answer)

    assert exec_env(switcher, monkeypatch) == {"A": "1"}


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_goes_through(monkeypatch, error):
    from claude_swap import pin_package

    stand_in(monkeypatch, launch_env=raiser(error()))

    with pytest.raises(error):
        pin_package.ask("launch_env")


@pytest.mark.parametrize("ids", [False, True])
def test_a_collect_saves_the_rotated_login(pinned, ids):
    rotated = login("2", 2, ids=ids)
    pinned._write_credentials(rotated)

    with patch(PROFILE, profile):
        collect(pinned)

    assert backup(pinned, "2") == rotated
    assert pinned.current_account_number() == "2"


def test_the_expired_login_is_refreshed_as_the_switched_slot(pinned):
    expired = login("2", expires=1000)
    pinned._write_credentials(expired)
    pinned._write_account_credentials("2", "user2@example.com", expired)

    posted = collect(pinned, refreshed=login("2", 2))

    assert posted == [expired]
    assert backup(pinned, "2") == login("2", 2)
    assert backup(pinned, "3") == login("3")
    assert not pinned._live_identity_matches(PINNED["emailAddress"], "org-pin")


@pytest.mark.parametrize("json_output", [True, False])
def test_rotation_goes_on_with_the_pinned_account_outside_the_roster(
    switcher, monkeypatch, json_output
):
    remembers(monkeypatch, {**PINNED, "emailAddress": "gone@example.com"})
    switcher.switch_to("2", json_output=True)
    monkeypatch.setattr(switcher, "list_accounts", lambda **kwargs: None)

    switcher.switch(json_output=json_output)

    assert switcher._read_credentials() == login("3")


def test_the_next_switch_backs_the_login_up_into_its_own_slot(pinned):
    pinned._write_credentials(login("2", 2))

    with patch(PROFILE, profile):
        result = pinned.switch_to("1", json_output=True)

    assert (result["from"]["number"], result["warnings"]) == (2, [])
    assert (backup(pinned, "2"), backup(pinned, "3")) == (login("2", 2), login("3"))
    assert json.loads(stored_config(pinned, "2"))["oauthAccount"] == identity("2")


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("server", [lambda token: None, profile])
def test_a_sign_in_as_the_pinned_account_never_becomes_the_recorded_slots(
    pinned, server, expired
):
    # A login without ids, so only the server can say whose it is.
    own = login("2", expires=1000 if expired else None)
    pinned._write_account_credentials("2", "user2@example.com", own)
    signed_in = login("3", 2, expires=2000 if expired else None)
    pinned._write_credentials(signed_in)

    with patch(PROFILE, server):
        posted = collect(pinned, refreshed=login("3", 3))
        assert pinned._read_credentials() == signed_in
        pinned.switch_to("1", json_output=True)

    assert signed_in not in posted
    assert backup(pinned, "2") == own


@pytest.mark.parametrize("num", ["1", "3"])
def test_an_add_is_refused_offline_and_goes_through_when_confirmed(pinned, num):
    def stored():
        return pinned.sequence_file.read_bytes(), [backup(pinned, n) for n in "123"]

    pinned._write_credentials(login(num, 2, ids=True))
    before = stored()

    with pytest.raises(ConfigError, match="pinned account"):
        pinned.add_account()

    assert stored() == before
    if num == "3":  # the server confirms the account the config names
        pinned._write_credentials(login("3", 2))
        with patch(PROFILE, profile):
            pinned.add_account()
        assert backup(pinned, "3") == login("3", 2)


@pytest.mark.parametrize(
    "num, expected", [("3", ("updated", "3", False)), ("2", ("kept", "2", True))]
)
def test_a_new_sign_in_knows_which_account_is_live(pinned, num, expected):
    pinned._write_credentials(login("2", 2))
    who = identity(num)
    result = types.SimpleNamespace(
        email=who["emailAddress"], organization_name="",
        organization_uuid=who["organizationUuid"],
        account_uuid=who["accountUuid"],
        config=json.dumps({"oauthAccount": who}),
    )

    assert pinned._store_sign_in(result, login(num, 3), None, None) == expected


def export(switcher, tmp_path) -> dict:
    """The exported credentials by address."""
    transfer.export_accounts(switcher, str(tmp_path / "out.json"))
    exported = json.loads((tmp_path / "out.json").read_text())["accounts"]
    return {a["email"]: a["credentials"] for a in exported}


def test_every_view_of_the_default_login_takes_the_switched_slot(
    pinned, monkeypatch, tmp_path
):
    pinned._write_credentials(login("2", 2))
    monkeypatch.setattr(oauth, "fetch_oauth_profile", profile)

    by_email = export(pinned, tmp_path)
    assert by_email["user2@example.com"] == json.loads(login("2", 2))
    assert by_email[PINNED["emailAddress"]] == json.loads(login("3"))

    # `cswap run` from another profile: a launch of slot 2 is plain claude.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert pinned._is_default_login_from_another_profile("user2@example.com", "")
    monkeypatch.setattr(session_mod.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(
        session_mod.SessionManager, "setup_session",
        raiser(AssertionError("a second copy of the default login")),
    )
    manager = session_mod.SessionManager(pinned)
    assert "CLAUDE_CONFIG_DIR" not in launched_env(
        monkeypatch, lambda: manager.run("2", [])
    )


def test_without_the_package_a_forced_switch_reports_what_the_config_named(
    switcher, monkeypatch
):
    monkeypatch.setitem(sys.modules, "cswap_pin", None)
    switcher._write_credentials(login("1", 2))
    switcher._write_json(
        switcher._get_claude_config_path(), {"oauthAccount": identity("2")}
    )

    result = switcher.switch_to("1", json_output=True, force=True)

    assert json.dumps(result) == (
        '{"schemaVersion": 1, "switched": true, '
        '"from": {"number": 1, "email": "user2@example.com"}, '
        '"to": {"number": 1, "email": "user1@example.com"}, '
        '"strategy": "direct", "reason": "switched", '
        '"message": "Switched to Account-1 (user1@example.com)", "warnings": []}'
    )


@pytest.mark.parametrize("ids", [False, True])
def test_a_session_shell_reads_its_own_config_as_it_is(pinned, monkeypatch, ids):
    # `cswap run 3`'s shell, whose login rotated.
    profile_dir = session_mod.session_dir_for(
        pinned.backup_dir, "3", PINNED["emailAddress"]
    )
    profile_dir.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile_dir))
    pinned._write_json(pinned._get_claude_config_path(), {"oauthAccount": PINNED})
    own = login("3", 2, ids=ids, expires=None if ids else 1000)
    pinned._write_credentials(own)

    with patch(PROFILE, profile):
        posted = collect(pinned)

    assert "rt-2-" not in pinned._read_credentials()
    assert not [grant for grant in posted if "rt-2-" in grant]
    if ids:
        assert backup(pinned, "3") == own


def test_a_removed_recorded_slot_leaves_nobody_behind_the_name(pinned, capsys):
    live = login("2", 2, expires=1000)
    pinned._write_credentials(live)
    pinned.remove_account("2", assume_yes=True)

    collect(pinned)

    assert pinned._read_credentials() == live
    assert pinned.current_account_number() is None
    capsys.readouterr()
    pinned.status()
    assert "not a managed account" in capsys.readouterr().out
    assert pinned.status(json_output=True)["active"] == {
        "email": PINNED["emailAddress"], "managed": False,
    }

    with patch(PROFILE, lambda token: None):
        pinned.switch_to("1", json_output=True)

    assert pinned._read_credentials() == login("1")
    assert len(pinned.list_unclaimed_credentials()) == 1


SERVER_SAYS = {
    "another account": profile,
    "the slot's": lambda token: profile("sk-2-1"),
    "no answer": lambda token: None,
}


@pytest.mark.parametrize("says", SERVER_SAYS)
def test_export_and_run_ask_whose_login_only_the_record_names(
    pinned, monkeypatch, tmp_path, capsys, says
):
    # `/login` as the pinned account, without ids, while slot 2 is recorded.
    signed_in = login("3", 2)
    pinned._write_credentials(signed_in)
    monkeypatch.setattr(oauth, "fetch_oauth_profile", SERVER_SAYS[says])
    monkeypatch.setattr(session_mod.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(
        session_mod.SessionManager, "setup_session",
        lambda *args, **kwargs: (tmp_path, "2", "user2@example.com"),
    )

    by_email = export(pinned, tmp_path)
    err = capsys.readouterr().err
    manager = session_mod.SessionManager(pinned)
    env = launched_env(monkeypatch, lambda: manager.run("2", []))

    expected = signed_in if says == "the slot's" else login("2")
    assert by_email["user2@example.com"] == json.loads(expected)
    assert ("did not say" in err) is (says == "no answer")
    in_a_profile = env.get("CLAUDE_CONFIG_DIR") == str(tmp_path)
    assert in_a_profile is (says == "another account")


@pytest.mark.parametrize("decided_by", ["ids", "backup", "pinned", "no pin"])
def test_a_login_no_request_is_needed_for(
    pinned, monkeypatch, tmp_path, decided_by
):
    live = login("2", 1 if decided_by == "backup" else 2, ids=decided_by == "ids")
    pinned._write_credentials(live)
    if decided_by == "pinned":
        data = pinned._get_sequence_data()
        pinned._write_json(
            pinned.sequence_file, {**data, "activeAccountNumber": 3}
        )
    if decided_by == "no pin":
        remembers(monkeypatch, None)
    monkeypatch.setattr(
        oauth, "fetch_oauth_profile", raiser(AssertionError("asked"))
    )

    by_email = export(pinned, tmp_path)

    owner = "user2@example.com"
    if decided_by in ("pinned", "no pin"):
        owner = PINNED["emailAddress"]
    assert by_email[owner] == json.loads(live)


def test_an_add_is_refused_when_the_reply_names_no_organization(pinned):
    # One person's second organization has the pinned account's id.
    pinned._write_credentials(login("3", 2))

    with patch(
        PROFILE, lambda token: {**profile(token), "organizationUuid": None}
    ), pytest.raises(ConfigError, match="names no organization"):
        pinned.add_account()

    assert backup(pinned, "3") == login("3")


def test_status_reads_the_config_once(pinned, monkeypatch, capsys):
    pinned._write_credentials(login("4", ids=True))
    # A sign-out right after the first read.
    reads = iter([(PINNED["emailAddress"], "org-pin")])
    monkeypatch.setattr(pinned, "_get_current_account", lambda: next(reads, None))

    pinned.status()

    out = capsys.readouterr().out
    assert f"(.claude.json names {PINNED['emailAddress']})" in out


@pytest.mark.parametrize("removed, says", [
    (False, "still signed in as user2@example.com."),
    (True, "still signed in, to an account that is not managed."),
])
def test_a_sign_in_says_who_is_still_signed_in(
    pinned, monkeypatch, capsys, removed, says
):
    pinned._write_credentials(login("2", 2))
    if removed:
        pinned.remove_account("2", assume_yes=True)
    who = identity("4")
    result = signin.SignIn(
        email=who["emailAddress"], organization_name="",
        organization_uuid="", account_uuid=who["accountUuid"],
        credentials=login("4"), config=json.dumps({"oauthAccount": who}),
    )
    monkeypatch.setattr(signin, "run", lambda *args, **kwargs: result)

    with patch(PROFILE, profile):
        pinned.login_account(open_browser=True)

    assert says in capsys.readouterr().out
