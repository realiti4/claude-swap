"""What claude-swap asks of the optional ``cswap_pin`` package."""

from __future__ import annotations

import contextlib
import importlib.machinery
import json
import sys
import types
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import app_bundle, launch_agent, menubar, oauth, signin, transfer
from claude_swap import session as session_mod
from claude_swap.credentials import ActiveCredentials
from claude_swap.exceptions import ConfigError
from claude_swap.json_output import USAGE_FOREIGN_CREDENTIAL
from claude_swap.paths import get_claude_config_home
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


def login(
    num: str, generation: int = 1, *, ids=False, expires=None, stamped=False
) -> str:
    extra = {"accountUuid": identity(num)["accountUuid"]} if ids else {}
    if stamped:  # the login's own stamp, which a refresh keeps
        extra["refreshTokenExpiresAt"] = 5_000_000_000_000 + 100_000 * int(num)
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-{num}-{generation}",
        "refreshToken": f"rt-{num}-{generation}",
        "expiresAt": expires or 4_000_000_000_000 + generation,
        **extra,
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


def collect(
    switcher, refreshed: str | None = None, entries: dict | None = None,
    refused: bool = False,
) -> list[str]:
    """One usage pass; the logins whose grant it posted."""
    posted: list[str] = []

    def refresh(credentials, *args, **kwargs):
        posted.append(credentials)
        return oauth.RefreshOutcome(refreshed, None if refreshed else "transient")

    usage = oauth.UsageOutcome({"five_hour": {"pct": 22}})
    # ``refused``: the server turns every token away, so the pass goes on to
    # the refresh an expired login gets.
    asked = patch(
        "claude_swap.oauth.request_usage_data",
        MagicMock(side_effect=urllib.error.HTTPError("", 401, "expired", {}, None)),
    ) if refused else patch(
        "claude_swap.oauth.try_fetch_usage_for_account", return_value=usage
    )
    with asked, patch("claude_swap.oauth.try_refresh_oauth_credentials", refresh):
        read = switcher._collect_usage_entries(switcher._build_accounts_info())
    if entries is not None:
        entries.update(read)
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
    assert pinned._is_default_login_from_another_profile(
        "2", "user2@example.com", ""
    )
    monkeypatch.setattr(session_mod.shutil, "which", lambda name: "claude")
    monkeypatch.setattr(
        session_mod.SessionManager, "setup_session",
        raiser(AssertionError("a second copy of the default login")),
    )
    manager = session_mod.SessionManager(pinned)
    assert "CLAUDE_CONFIG_DIR" not in launched_env(
        monkeypatch, lambda: manager.run("2", [])
    )


@contextlib.contextmanager
def second_profile(monkeypatch, tmp_path):
    """Another ordinary profile (``CLAUDE_CONFIG_DIR``), with its own store."""
    home = tmp_path / "second"
    home.mkdir(exist_ok=True)
    with monkeypatch.context() as env:
        env.setenv("CLAUDE_CONFIG_DIR", str(home))
        yield


@pytest.fixture
def record_on_one(switcher, monkeypatch) -> ClaudeAccountSwitcher:
    """Pinned on slot 3, with slot 1 switched to and recorded."""
    remembers(monkeypatch)
    switcher.switch_to("2", json_output=True)
    switcher.switch_to("1", json_output=True)
    return switcher


@pytest.mark.parametrize("stale_backup", [False, True])
def test_another_profiles_switch_does_not_license_a_refresh(
    record_on_one, monkeypatch, tmp_path, stale_backup
):
    switcher = record_on_one
    live = login("1", 2, expires=1000)
    switcher._write_credentials(live)
    with second_profile(monkeypatch, tmp_path):
        switcher.switch_to("2", json_output=True)
    if stale_backup:  # expired too, so a refresh would post its grant
        switcher._write_account_credentials(
            "2", "user2@example.com", login("2", expires=1000)
        )
    assert switcher._get_sequence_data()["activeAccountNumber"] == 2

    posted = collect(switcher, refreshed=login("2", 2))

    assert switcher._read_credentials() == live
    assert not [grant for grant in posted if "rt-2-" in grant]


def test_a_second_profiles_collect_leaves_the_default_logins_grant(
    record_on_one, monkeypatch, tmp_path
):
    switcher = record_on_one
    own = login("1", expires=1000)
    switcher._write_credentials(own)
    switcher._write_account_credentials("1", "user1@example.com", own)
    posted: list[str] = []

    def refresh(credentials, *args, **kwargs):
        posted.append(credentials)
        return oauth.RefreshOutcome(login("1", 2), None)

    def refused(*args, **kwargs):
        raise urllib.error.HTTPError("", 401, "expired", {}, None)

    monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", refresh)
    monkeypatch.setattr(oauth, "request_usage_data", refused)
    with second_profile(monkeypatch, tmp_path):
        switcher.switch_to("2", json_output=True)
        switcher._collect_usage_entries(switcher._build_accounts_info())

    assert own not in posted
    assert backup(switcher, "1") == own


def stamp_the_backups(switcher, expires=None) -> None:
    for num in ("1", "2", "3"):
        switcher._write_account_credentials(
            num, identity(num)["emailAddress"],
            login(num, stamped=True, expires=expires),
        )


def rotates_after_a_second_profiles_switch(
    switcher, monkeypatch, tmp_path, *, expired: bool
) -> str:
    """Pinned and live on slot 3, ``switch 2`` in a second profile (which
    records 2), then Claude Code renews slot 3's login."""
    remembers(monkeypatch)
    stamp_the_backups(switcher)
    switcher.switch_to("3", json_output=True)
    with second_profile(monkeypatch, tmp_path):
        switcher.switch_to("2", json_output=True)
    if expired:
        stamp_the_backups(switcher, expires=500)
    rotated = login("3", 2, stamped=True, expires=1000 if expired else None)
    switcher._write_credentials(rotated)
    assert switcher._get_sequence_data()["activeAccountNumber"] == 2
    return rotated


@pytest.mark.parametrize("expired", [False, True])
def test_the_pinned_accounts_rotated_login_stays_its_slots(
    switcher, monkeypatch, tmp_path, expired
):
    rotated = rotates_after_a_second_profiles_switch(
        switcher, monkeypatch, tmp_path, expired=expired
    )
    entries: dict = {}

    with patch(PROFILE, profile):
        posted = collect(switcher, entries=entries, refused=expired)

    assert not [grant for grant in posted if "rt-3-1" in grant]
    assert switcher._read_credentials() == rotated
    assert entries["2"].sentinel != USAGE_FOREIGN_CREDENTIAL
    if not expired:
        assert backup(switcher, "3") == rotated


def test_a_second_profile_leaves_the_default_logins_rotated_grant(
    switcher, monkeypatch, tmp_path
):
    rotates_after_a_second_profiles_switch(
        switcher, monkeypatch, tmp_path, expired=True
    )

    with second_profile(monkeypatch, tmp_path), patch(PROFILE, profile):
        posted = collect(switcher, refused=True)

    assert not [grant for grant in posted if "rt-3-" in grant]


@pytest.mark.parametrize("case", [
    "one slot", "two slots", "degraded read", "raising read", "another store",
])
def test_the_stamp_answers_only_for_one_slot_and_a_certain_read(
    pinned, monkeypatch, case
):
    stamp_the_backups(pinned)
    live = login("1", 2, stamped=True)  # slot 2 is recorded
    pinned._write_credentials(live)
    if case == "two slots":
        pinned._write_account_credentials(
            "3", PINNED["emailAddress"], login("1", 3, stamped=True)
        )
    if case == "degraded read":  # a fallback file behind a failed Keychain
        monkeypatch.setattr(
            pinned, "_read_active_credentials",
            lambda: ActiveCredentials(live, False, True),
        )
    if case == "raising read":  # an unsearchable ~/.claude, say
        monkeypatch.setattr(
            pinned, "_read_active_credentials", raiser(PermissionError())
        )
    if case == "another store":  # Claude Code may use another login
        monkeypatch.setenv(
            "CLAUDE_SECURESTORAGE_CONFIG_DIR", str(get_claude_config_home())
        )

    owner = "user1@example.com" if case == "one slot" else "user2@example.com"
    assert pinned._live_account() == (owner, "")


def test_ids_against_the_stamp_leave_the_record_to_answer(pinned):
    # The package alone names the pin, so its ids on another login stay.
    stamp_the_backups(pinned)
    live = json.loads(login("2", 2, stamped=True))
    live["claudeAiOauth"].update(
        accountUuid=PINNED["accountUuid"], organizationUuid="org-pin"
    )
    pinned._write_credentials(json.dumps(live))
    data = pinned._get_sequence_data()
    data["activeAccountNumber"] = None
    pinned._write_json(pinned.sequence_file, data)

    assert pinned._live_account() is None


def test_a_login_the_server_confirmed_is_refreshed_under_a_pin(pinned):
    live = login("2", 2, expires=1000)
    pinned._write_account_credentials(
        "2", "user2@example.com", login("2", expires=500)
    )
    pinned._write_credentials(live)
    pinned._probe_verdicts[pinned._lineage_key(
        "2", "user2@example.com", oauth.credential_fingerprint(live)
    )] = True

    assert collect(pinned, refreshed=login("2", 3)) == [live]
    assert pinned._read_credentials() == login("2", 3)


@pytest.mark.parametrize("left", ["", "{}"])
def test_a_store_emptied_under_a_pin_is_not_restored(pinned, left):
    expired = login("2", expires=1000)
    pinned._write_credentials(left)  # after the collector read ``expired``

    with patch(
        "claude_swap.oauth.try_refresh_oauth_credentials",
        raiser(AssertionError("posted")),
    ):
        pinned._fetch_active_usage("2", "user2@example.com", expired, "")

    assert pinned._read_credentials() == left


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


@pytest.mark.parametrize("says, ids", [
    *((says, False) for says in SERVER_SAYS), ("another account", True),
])
def test_export_and_run_ask_whose_login_only_the_record_names(
    pinned, monkeypatch, tmp_path, capsys, says, ids
):
    # `/login` as the pinned account while slot 2 is recorded.
    signed_in = login("3", 2, ids=ids)
    pinned._write_credentials(signed_in)
    # The pin's record in the settings, which says the ids may be its stamp.
    (pinned.backup_dir / "settings.json").write_text(json.dumps({"remoteControl": {
        "pinnedEmail": PINNED["emailAddress"],
        "pinnedOrganizationUuid": PINNED["organizationUuid"],
    }}))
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


def test_the_pinned_slot_is_asked_about_like_any_other(
    pinned, monkeypatch, tmp_path
):
    # `/login` as an unmanaged account while the pinned slot is recorded.
    pinned.switch_to("3", json_output=True)
    pinned._write_credentials(login("4"))
    monkeypatch.setattr(oauth, "fetch_oauth_profile", profile)

    by_email = export(pinned, tmp_path)

    assert by_email[PINNED["emailAddress"]] == json.loads(login("3"))


def test_the_pinned_ids_on_a_login_do_not_make_it_the_pinned_slots(
    pinned, monkeypatch, tmp_path
):
    pinned.switch_to("3", json_output=True)
    (pinned.backup_dir / "settings.json").write_text(json.dumps({"remoteControl": {
        "pinnedEmail": PINNED["emailAddress"],
        "pinnedOrganizationUuid": PINNED["organizationUuid"],
    }}))
    # `/login` as an unmanaged account, carrying the pinned account's ids.
    stamped = json.loads(login("4"))
    stamped["claudeAiOauth"]["accountUuid"] = PINNED["accountUuid"]
    pinned._write_credentials(json.dumps(stamped))
    monkeypatch.setattr(oauth, "fetch_oauth_profile", profile)

    by_email = export(pinned, tmp_path)

    assert by_email[PINNED["emailAddress"]] == json.loads(login("3"))


@pytest.mark.parametrize("decided_by", ["ids", "backup", "no pin"])
def test_a_login_no_request_is_needed_for(
    pinned, monkeypatch, tmp_path, decided_by
):
    live = login("2", 1 if decided_by == "backup" else 2, ids=decided_by == "ids")
    pinned._write_credentials(live)
    if decided_by == "no pin":
        remembers(monkeypatch, None)
    monkeypatch.setattr(
        oauth, "fetch_oauth_profile", raiser(AssertionError("asked"))
    )

    by_email = export(pinned, tmp_path)

    owner = "user2@example.com"
    if decided_by == "no pin":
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


def signs_in(monkeypatch, num: str, credentials: str) -> None:
    """Make ``cswap login`` come back with ``num``'s account."""
    who = identity(num)
    result = signin.SignIn(
        email=who["emailAddress"], organization_name="",
        organization_uuid=who["organizationUuid"],
        account_uuid=who["accountUuid"],
        credentials=credentials, config=json.dumps({"oauthAccount": who}),
    )
    monkeypatch.setattr(signin, "run", lambda *args, **kwargs: result)


def only_the_record(switcher, monkeypatch, num: str) -> None:
    """The settings record pins slot ``num``'s account, with no package."""
    who = identity(num)
    (switcher.backup_dir / "settings.json").write_text(json.dumps({"remoteControl": {
        "pinnedEmail": who["emailAddress"],
        "pinnedOrganizationUuid": who["organizationUuid"],
    }}))
    monkeypatch.setitem(sys.modules, "cswap_pin", None)


@pytest.mark.parametrize("source", ["package", "record"])
@pytest.mark.parametrize("then", ["login", "move", "import", "add-token"])
def test_a_number_taken_again_is_not_the_recorded_slot(
    switcher, monkeypatch, tmp_path, then, source
):
    # Pinned on slot 1, while slot 3 is live and recorded.
    remembers(monkeypatch, identity("1"))
    switcher.switch_to("3", json_output=True)
    if source == "record":
        only_the_record(switcher, monkeypatch, "1")
    envelope = tmp_path / "out.json"
    transfer.export_accounts(switcher, str(envelope), account="3")
    live = login("3", 2, expires=1000)
    switcher._write_credentials(live)
    if then != "add-token":
        switcher.remove_account("3", assume_yes=True)

    with patch(PROFILE, profile):
        if then == "login":
            signs_in(monkeypatch, "4", login("4"))
            switcher.login_account(open_browser=True)
        elif then == "move":
            switcher.move_account("2", "3")
        elif then == "import":
            # Another machine's account under the number, named as active.
            data = json.loads(envelope.read_text())
            who = identity("4")
            data["accounts"][0].update(
                email=who["emailAddress"], uuid=who["accountUuid"],
                organizationUuid="", config={"oauthAccount": who},
                credentials=json.loads(login("4")),
            )
            envelope.write_text(json.dumps(data))
            transfer.import_accounts(switcher, str(envelope))
        else:
            switcher.add_account_from_token(
                "sk-ant-oat01-token", slot=3, assume_yes=True
            )
        assert "3" in switcher._get_sequence_data()["accounts"]
        assert switcher.current_account_number() is None
        collect(switcher, refreshed=login("4", 2))

    assert switcher._read_credentials() == live


def test_an_account_add_token_moves_stays_the_recorded_one(pinned):
    pinned.add_account_from_token(
        "sk-ant-oat01-token", slot=5, email="user2@example.com"
    )

    assert pinned._get_sequence_data()["activeAccountNumber"] == 5


@pytest.mark.parametrize("source", ["package", "record", None])
def test_removing_the_recorded_slot_clears_the_record_only_under_a_pin(
    switcher, monkeypatch, source
):
    if source == "package":
        remembers(monkeypatch)
    elif source == "record":
        only_the_record(switcher, monkeypatch, "3")
    else:
        monkeypatch.setitem(sys.modules, "cswap_pin", None)

    switcher.remove_account("1", assume_yes=True)

    recorded = switcher._get_sequence_data()["activeAccountNumber"]
    assert recorded == (None if source else 1)


def test_the_pin_record_alone_puts_the_pinned_name_to_the_record(
    pinned, monkeypatch, tmp_path
):
    # The package is gone and the config still has the name it pinned.
    only_the_record(pinned, monkeypatch, "3")
    live = login("2", 2)
    pinned._write_credentials(live)
    monkeypatch.setattr(oauth, "fetch_oauth_profile", profile)

    by_email = export(pinned, tmp_path)

    assert by_email[PINNED["emailAddress"]] == json.loads(login("3"))
    assert by_email["user2@example.com"] == json.loads(live)


@pytest.mark.parametrize("target", ["2", None])
def test_a_sign_in_after_a_login_as_the_pinned_account_fills_its_slot(
    pinned, monkeypatch, target
):
    signed_in = login("3", 2)
    pinned._write_credentials(signed_in)
    signs_in(monkeypatch, "2", login("2", 5))

    with patch(PROFILE, profile):
        pinned.login_account(target, open_browser=True)

    assert backup(pinned, "2") == login("2", 5)
    assert pinned._read_credentials() == signed_in


def test_the_menu_bar_sees_a_switch_under_the_pin(pinned, monkeypatch):
    """The config keeps the pinned account's name through a switch."""
    apps = []

    class App:
        def __init__(self, *args, **kwargs):
            self.menu = MagicMock()

        def run(self):
            apps.append(self)

    rumps = MagicMock(App=App)
    rumps.rumps.NSApp = None
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setitem(sys.modules, "AppKit", MagicMock())
    monkeypatch.setattr(app_bundle, "maybe_reexec", lambda root: None)
    monkeypatch.setattr(app_bundle, "in_bundle", lambda: True)
    monkeypatch.setattr(launch_agent, "write_worker_stamp", lambda root: None)
    monkeypatch.setattr(menubar, "threading", MagicMock())
    menubar.run(pinned)
    app = apps[0]
    seen = []
    app.refresh_async = lambda: seen.append(app._config_email)
    app._refreshing = False

    app._detect_active_change()
    pinned.switch_to("1", json_output=True)
    app._config_mtime = 0.0
    live = MagicMock(wraps=pinned._read_active_credentials)
    monkeypatch.setattr(pinned, "_read_active_credentials", live)
    app._detect_active_change()

    live.assert_not_called()  # the one-second timer reads JSON only
    assert seen == ["user2@example.com", "user1@example.com"]
