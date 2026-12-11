"""`cswap login` (ClaudeAccountSwitcher.login_account).

The sign-in itself is `signin.run`, replaced here by the `SignIn` it would
return; these tests are about which slot a completed sign-in lands in and
what is left untouched.
"""
import json
import os
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import signin
from claude_swap.credentials import ActiveCredentials
from claude_swap.exceptions import (
    ConfigError,
    SignInError,
    SwitchError,
    ValidationError,
)
from claude_swap.switcher import ClaudeAccountSwitcher

REQUIRE_CODE_INPUT = signin.require_code_input


@pytest.fixture(autouse=True)
def code_input(monkeypatch):
    """A terminal to paste the code into, whatever the test runner's own
    standard input is."""
    monkeypatch.setattr(signin, "require_code_input", lambda: None)


@pytest.fixture
def null_input(monkeypatch):
    """Standard input is the null device, as in a coding agent's shell tool."""
    fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(signin, "require_code_input", partial(REQUIRE_CODE_INPUT, fd))
    yield
    os.close(fd)


def _creds(tag: str) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-ant-oat01-{tag}", "refreshToken": f"rt-{tag}",
        "expiresAt": 99999999999000}})


def _account(email: str, org: str, uuid: str) -> dict:
    return {
        "emailAddress": email, "accountUuid": uuid,
        "organizationUuid": org, "organizationName": f"{org} name" if org else "",
    }


def _sign_in(email: str, org: str, uuid: str, tag: str = "new") -> signin.SignIn:
    account = _account(email, org, uuid)
    return signin.SignIn(
        email=email,
        organization_uuid=org,
        organization_name=account["organizationName"],
        account_uuid=uuid,
        credentials=_creds(tag),
        config=json.dumps({"oauthAccount": account}),
    )


A = ("a@example.com", "org-a", "u-a")
B = ("b@example.com", "org-b", "u-b")
C = ("c@example.com", "org-c", "u-c")


def _switcher(temp_home: Path, *, live=A, stored=((1, A),)) -> ClaudeAccountSwitcher:
    """A switcher whose live login is ``live`` and whose slots are ``stored``."""
    s = ClaudeAccountSwitcher()
    s._setup_directories()
    s._init_sequence_file()
    if live is not None:
        s._get_claude_config_path().write_text(
            json.dumps({"oauthAccount": _account(*live), "numStartups": 7}),
            encoding="utf-8",
        )
    data = s._get_sequence_data()
    for num, (email, org, uuid) in stored:
        data["accounts"][str(num)] = {
            "email": email, "uuid": uuid, "organizationUuid": org,
            "organizationName": f"{org} name", "added": "2026-01-01T00:00:00Z",
        }
        data["sequence"].append(num)
        s._write_account_credentials(str(num), email, _creds(f"old{num}"))
        s._write_account_config(
            str(num), email, json.dumps({"oauthAccount": _account(email, org, uuid)})
        )
        if live is not None and (email, org) == live[:2]:
            data["activeAccountNumber"] = num
    s._write_json(s.sequence_file, data)
    return s


def _login(s: ClaudeAccountSwitcher, result, *args, **kwargs):
    with patch("claude_swap.signin.run", return_value=result) as run:
        s.login_account(*args, **kwargs)
    return run


# -- a new account -----------------------------------------------------------


def test_a_new_account_gets_the_next_slot_and_is_not_activated(
    temp_home: Path, capsys
):
    s = _switcher(temp_home)
    live_before = s._get_claude_config_path().read_bytes()

    _login(s, _sign_in(*B))

    data = s._get_sequence_data()
    assert data["accounts"]["2"]["email"] == "b@example.com"
    assert data["accounts"]["2"]["uuid"] == "u-b"
    assert data["accounts"]["2"]["organizationUuid"] == "org-b"
    assert data["sequence"] == [1, 2]
    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    stored_config = json.loads(s._read_account_config("2", "b@example.com"))
    assert stored_config["oauthAccount"]["emailAddress"] == "b@example.com"
    # The login Claude Code is using, and cswap's record of it, are untouched.
    assert data["activeAccountNumber"] == 1
    assert s._get_claude_config_path().read_bytes() == live_before
    out = capsys.readouterr().out
    assert "Added" in out and "Account 2" in out
    assert "still signed in as a@example.com" in out
    assert "cswap switch 2" in out


def test_a_new_account_with_no_live_login_says_how_to_start_using_it(
    temp_home: Path, capsys
):
    s = _switcher(temp_home, live=None, stored=())

    _login(s, _sign_in(*B))

    assert s._get_sequence_data()["accounts"]["1"]["email"] == "b@example.com"
    assert s._get_sequence_data()["activeAccountNumber"] is None
    out = capsys.readouterr().out
    assert "Claude Code is not signed in" in out and "cswap switch 1" in out


def test_the_same_address_in_another_organization_is_a_new_account(temp_home: Path):
    s = _switcher(temp_home)

    _login(s, _sign_in("a@example.com", "org-other", "u-a2"))

    accounts = s._get_sequence_data()["accounts"]
    assert accounts["2"]["organizationUuid"] == "org-other"
    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")


def test_an_alias_is_set_on_the_new_account(temp_home: Path):
    s = _switcher(temp_home)

    _login(s, _sign_in(*B), alias="Work")

    assert s._get_sequence_data()["accounts"]["2"]["alias"] == "work"


def test_an_alias_another_account_holds_stores_nothing(temp_home: Path):
    s = _switcher(temp_home)
    s.set_alias("1", "work")

    with pytest.raises(ValidationError, match="already used by account 1"):
        _login(s, _sign_in(*B), alias="work")

    assert "2" not in s._get_sequence_data()["accounts"]


def test_the_email_hint_is_passed_to_the_sign_in(temp_home: Path):
    s = _switcher(temp_home)

    run = _login(s, _sign_in(*B), email="b@example.com", sso=True)

    run.assert_called_once_with(
        s.backup_dir, email="b@example.com", sso=True, open_browser=False
    )


def test_the_link_is_left_to_the_person_unless_the_browser_is_asked_for(
    temp_home: Path, capsys
):
    """By default the sign-in says where to open the link; with the browser
    asked for, that is passed on and the instruction is not printed."""
    s = _switcher(temp_home)

    _login(s, _sign_in(*B))
    assert "private window" in capsys.readouterr().out.split("Added")[0]

    run = _login(s, _sign_in(*C), open_browser=True)
    run.assert_called_once_with(s.backup_dir, email=None, sso=False, open_browser=True)
    assert "Open the link below" not in capsys.readouterr().out


def test_a_sign_in_with_nowhere_to_paste_the_code_is_refused_before_it_starts(
    temp_home: Path, null_input, capsys
):
    """Claude Code would wait for the code forever: the error is all that
    is printed."""
    s = _switcher(temp_home)

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(SignInError, match="nowhere to paste"):
            s.login_account()

    run.assert_not_called()
    assert capsys.readouterr().out == ""
    assert list(s._get_sequence_data()["accounts"]) == ["1"]


def test_with_the_browser_no_code_is_needed(temp_home: Path, null_input):
    """The browser hands the sign-in back to Claude Code by itself."""
    s = _switcher(temp_home)

    run = _login(s, _sign_in(*B), open_browser=True)

    run.assert_called_once()
    assert list(s._get_sequence_data()["accounts"]) == ["1", "2"]


def test_the_instruction_names_the_account_being_signed_in_again(
    temp_home: Path, capsys
):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    _login(s, _sign_in(*B), "2")

    assert "sign in as b@example.com" in capsys.readouterr().out


def test_a_sign_in_as_another_address_than_asked_stores_nothing(temp_home: Path):
    s = _switcher(temp_home)

    with pytest.raises(SignInError, match="not c@example.com") as e:
        _login(s, _sign_in(*B), email="c@example.com")

    assert "private window" in str(e.value)
    assert list(s._get_sequence_data()["accounts"]) == ["1"]


def test_a_cancelled_sign_in_changes_nothing(temp_home: Path, capsys):
    s = _switcher(temp_home)
    before = s.sequence_file.read_bytes()

    _login(s, None)

    assert s.sequence_file.read_bytes() == before
    assert "cancelled" in capsys.readouterr().out.lower()


# -- an account that already has a slot --------------------------------------


def test_an_idle_account_gets_the_new_login_without_naming_it(
    temp_home: Path, capsys
):
    """Its stored login can be dead without cswap knowing (#674), so the
    login that just came back replaces it. The live login is not touched,
    and the output says how to sign in a different account."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live1"))
    s.set_alias("2", "spare")
    live_config = s._get_claude_config_path().read_bytes()

    with patch.object(s._usage_store, "clear_dead_token") as clear, \
         patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*B))

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    clear.assert_called_once_with(["2"], {"2": ("b@example.com", "org-b")})
    activate.assert_not_called()
    data = s._get_sequence_data()
    assert list(data["accounts"]) == ["1", "2"]
    assert data["accounts"]["2"]["alias"] == "spare"
    assert data["activeAccountNumber"] == 1
    assert s._read_active_credentials().value == _creds("live1")
    assert s._get_claude_config_path().read_bytes() == live_config
    out = capsys.readouterr().out
    assert "Updated credentials" in out and "Account 2" in out
    assert "private window" in out


def test_naming_the_account_replaces_even_a_healthy_login(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    run = _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    # The stored address is what gets pre-filled on the sign-in page.
    run.assert_called_once_with(
        s.backup_dir, email="b@example.com", sso=False, open_browser=False
    )


def test_naming_an_account_and_signing_in_as_another_stores_nothing(
    temp_home: Path,
):
    """Neither the named slot nor a new one: the person asked for account 2."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    with pytest.raises(SignInError, match="Account 2 is b@example.com") as e:
        _login(s, _sign_in(*C), "2")

    assert "c@example.com" in str(e.value)
    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")
    assert list(s._get_sequence_data()["accounts"]) == ["1", "2"]


def test_an_account_can_be_named_by_alias(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s.set_alias("2", "spare")

    _login(s, _sign_in(*B), "spare")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")


@pytest.mark.parametrize("named", [True, False])
def test_an_address_that_now_belongs_to_another_account_stores_nothing(
    temp_home: Path, named
):
    """Same address and organization, another account id: the slot's login
    is not replaced and is not reported as already saved."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    args = ("2",) if named else ()

    with pytest.raises(SignInError, match="account ids differ") as e:
        _login(s, _sign_in("b@example.com", "org-b", "u-b-recreated"), *args)

    assert "cswap remove 2" in str(e.value)
    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")
    assert s._get_sequence_data()["accounts"]["2"]["uuid"] == "u-b"


def test_a_slot_without_an_account_id_gets_the_one_that_came_back(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, ("b@example.com", "org-b", ""))))

    _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    assert s._get_sequence_data()["accounts"]["2"]["uuid"] == "u-b"


def test_a_failed_config_write_leaves_the_slot_with_the_login_it_had(
    temp_home: Path,
):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    with patch.object(s, "_write_account_config", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")


def test_a_slot_that_changed_hands_during_the_sign_in_is_not_replaced(
    temp_home: Path,
):
    """Account 2 was B when the command started. The slots were swapped
    while the browser was open and the browser came back as C, which now
    sits in slot 2: C's stored login is not what was asked to be replaced."""
    s = _switcher(temp_home, stored=((1, A), (2, B), (3, C)))

    def swap_then_return(*args, **kwargs):
        s.swap_accounts("2", "3")
        return _sign_in(*C)

    with patch("claude_swap.signin.run", side_effect=swap_then_return):
        with pytest.raises(SignInError, match="Account 2 is b@example.com"):
            s.login_account("2")

    assert s._read_account_credentials("2", "c@example.com") == _creds("old3")


def test_the_named_account_moved_during_the_sign_in_is_reported(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B), (3, C)))

    def swap_then_return(*args, **kwargs):
        s.swap_accounts("2", "3")
        return _sign_in(*B)

    with patch("claude_swap.signin.run", side_effect=swap_then_return):
        with pytest.raises(SignInError, match="removed or moved"):
            s.login_account("2")

    assert s._read_account_credentials("3", "b@example.com") == _creds("old2")


def test_the_dead_mark_is_read_under_the_lock(temp_home: Path):
    """Read before the lock, the mark could be cleared by another cswap that
    repaired the slot in between, and that repair would then be replaced."""
    from claude_swap.locking import FileLock

    s = _switcher(temp_home)
    lock_held = []

    def dead(num, email):
        probe = FileLock(s.lock_file)
        free = probe.acquire(timeout=0)
        if free:
            probe.release()
        lock_held.append(not free)
        return False

    with patch.object(s, "_slot_token_dead", side_effect=dead):
        _login(s, _sign_in(*A))

    assert lock_held == [True]
    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")


# -- the account Claude Code is using ----------------------------------------


def test_the_live_account_with_a_healthy_login_is_left_alone(
    temp_home: Path, capsys
):
    """Replacing it would rewrite the login running sessions use, for what
    is usually the browser holding it while another account was wanted.
    The output says the sign-in was not saved and how to save it."""
    s = _switcher(temp_home)

    with patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*A))

    activate.assert_not_called()
    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")
    out = capsys.readouterr().out
    assert "the new sign-in was not saved" in out
    assert "private window" in out
    assert "cswap login 1" in out


def test_renewing_the_live_account_rewrites_the_live_login_from_the_slot(
    temp_home: Path, capsys
):
    s = _switcher(temp_home)
    seen = {}

    def activate(data, target, identity, current, *, warnings_out, **kwargs):
        # The slot already holds the new login when the activation reads it.
        seen["slot"] = s._read_account_credentials("1", "a@example.com")
        seen["call"] = (target, identity, current, kwargs)
        warnings_out.append("the old login could not be kept")

    with patch.object(s, "_activate_stored_login", side_effect=activate):
        _login(s, _sign_in(*A), "1")

    assert seen["slot"] == _creds("new")
    assert seen["call"] == (
        "1", ("a@example.com", "org-a"), "1",
        {"emit_output": False, "force_activate": True},
    )
    captured = capsys.readouterr()
    assert "Claude Code now uses the new login" in captured.out
    assert "the old login could not be kept" in captured.out + captured.err


def test_a_dead_live_account_is_repaired_without_naming_it(temp_home: Path):
    s = _switcher(temp_home)

    with patch.object(s, "_slot_token_dead", return_value=True), \
         patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*A))

    activate.assert_called_once()
    assert activate.call_args.args[1] == "1"
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")


def test_renewing_the_live_account_really_replaces_the_live_credential(
    temp_home: Path,
):
    """The same, with the activation not replaced: the live store and the
    live config's account section end up holding the new login."""
    s = _switcher(temp_home)
    s._write_credentials(_creds("live-old"))

    _login(s, _sign_in(*A), "1")

    assert s._read_active_credentials().value == _creds("new")
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "a@example.com"
    assert live["numStartups"] == 7
    assert s._get_sequence_data()["activeAccountNumber"] == 1


def test_renewing_the_live_account_probes_refreshes_and_strikes_nothing(
    temp_home: Path,
):
    """A login just minted has nothing to probe: the activation gets no
    ``probed_fp``, so it spends no refresh grant, adds no mark, and its
    result carries no ``validated`` key. The quarantine the login repairs is
    cleared; the wall (the account's usage cap, which a login does not lift)
    stands."""
    from claude_swap.usage_store import FetchRecord

    s = _switcher(temp_home)
    identity = ("a@example.com", "org-a")
    s._usage_store.record({"1": FetchRecord(error="invalid_grant")}, {"1": identity})
    s._usage_store.mark_at_limit("1", {"1": identity}, account_uuid="u-a")
    before = s._usage_store.entries({"1": identity})["1"]
    assert before.token_dead() and before.walled, "premise: struck and walled"
    seen = {}
    activate = s._activate_stored_login

    def spy(*args, **kwargs):
        seen["result"] = activate(*args, **kwargs)
        return seen["result"]

    with patch.object(s, "_activate_stored_login", side_effect=spy), \
         patch("claude_swap.oauth.probe_oauth_profile_live") as probe, \
         patch("claude_swap.oauth.try_refresh_oauth_credentials") as refresh, \
         patch.object(s, "consume_backup_grant") as consume, \
         patch.object(s, "_probe_target_credential") as guard, \
         patch.object(s, "_strike_dead_target") as strike:
        _login(s, _sign_in(*A), "1")

    for seam in (probe, refresh, consume, guard, strike):
        seam.assert_not_called()
    assert "validated" not in seen["result"]
    assert s._read_active_credentials().value == _creds("new")
    after = s._usage_store.entries({"1": identity})["1"]
    assert not after.token_dead() and not s._slot_token_dead("1", identity[0])
    assert after.walled and after.walled_until == before.walled_until


def test_a_slot_read_that_comes_back_empty_does_not_clear_the_live_login(
    temp_home: Path,
):
    """The activation lands on an empty slot by clearing the live login. From
    a login just stored for the slot Claude Code is using, that would clear
    the login the sign-in was meant to renew: it refuses instead."""
    s = _switcher(temp_home)
    s._write_credentials(_creds("live-old"))

    with patch.object(s, "_read_target_credentials", return_value=""):
        with pytest.raises(SwitchError, match="cswap switch 1 --force"):
            _login(s, _sign_in(*A), "1")

    assert s._read_active_credentials().value == _creds("live-old")


def test_a_failed_activation_says_the_slot_was_updated_and_what_to_run(
    temp_home: Path,
):
    s = _switcher(temp_home)

    with patch.object(
        s, "_activate_stored_login", side_effect=SwitchError("busy.")
    ):
        with pytest.raises(SwitchError, match="cswap switch 1 --force") as e:
            _login(s, _sign_in(*A), "1")

    assert "busy." in str(e.value)
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")


def test_a_switch_right_after_renewing_the_live_account_finds_both_in_step(
    temp_home: Path,
):
    """Another cswap switches away the moment the renewal lets go of its
    locks. The slot and the live store already hold the new login by then, so
    the slot keeps it and the other switch stands."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live-old"))

    # The first thing login_account does once its locks are released.
    with patch.object(
        s._usage_store, "clear_dead_token",
        side_effect=lambda *a, **k: s.switch_to("2"),
    ):
        _login(s, _sign_in(*A), "1")

    stored = json.loads(s._read_account_credentials("1", "a@example.com"))
    assert stored["claudeAiOauth"]["refreshToken"] == "rt-new"
    assert s._get_sequence_data()["activeAccountNumber"] == 2
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "b@example.com"


def test_a_switch_made_while_the_browser_was_open_is_left_standing(
    temp_home: Path, capsys
):
    """The person switched to another account before the sign-in finished:
    the slot gets the new login and the live login is not touched."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("old1"))

    def switch_then_return(*args, **kwargs):
        s.switch_to("2")
        capsys.readouterr()
        return _sign_in(*A)

    with patch("claude_swap.signin.run", side_effect=switch_then_return), \
         patch.object(s, "_activate_stored_login") as activate:
        s.login_account("1")

    activate.assert_not_called()
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._get_sequence_data()["activeAccountNumber"] == 2
    out = capsys.readouterr().out
    assert "Updated credentials" in out
    assert "now uses the new login" not in out


def test_a_live_login_under_another_account_id_is_not_rewritten(temp_home: Path):
    """The live config names the same address and organization under another
    account id: the slot is renewed and the live login is left alone."""
    s = _switcher(temp_home, live=("a@example.com", "org-a", "u-a-other"))
    s._write_credentials(_creds("live-other"))

    with patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*A), "1")

    activate.assert_not_called()
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("live-other")


@pytest.mark.parametrize("failing_write, slot_after", [(1, "old1"), (2, "new")])
def test_a_roster_write_that_fails_while_renewing_the_live_account(
    temp_home: Path, failing_write, slot_after
):
    """Renewing the live account writes the roster twice: with the slot, and
    with the live rewrite. A failure of the first leaves the slot's login as
    it was. A failure of the second leaves the new login in the slot and the
    old one live, and the error says so and what to run."""
    s = _switcher(temp_home)
    s._write_credentials(_creds("live-old"))
    write_json, roster_writes = s._write_json, []

    def flaky(path, data, *args, **kwargs):
        if path == s.sequence_file:
            roster_writes.append(path)
            if len(roster_writes) == failing_write:
                raise OSError("disk full")
        return write_json(path, data, *args, **kwargs)

    expected = OSError if failing_write == 1 else SwitchError
    with patch.object(s, "_write_json", side_effect=flaky):
        with pytest.raises(expected, match="disk full") as e:
            _login(s, _sign_in(*A), "1")

    assert s._read_account_credentials("1", "a@example.com") == _creds(slot_after)
    assert s._read_active_credentials().value == _creds("live-old")
    if failing_write == 2:
        assert "stored login was updated" in str(e.value)
        assert "cswap switch 1 --force" in str(e.value)


def test_the_live_account_without_a_slot_is_left_to_add(temp_home: Path, capsys):
    s = _switcher(temp_home, stored=())

    _login(s, _sign_in(*A))

    assert s._get_sequence_data()["accounts"] == {}
    assert "cswap add" in capsys.readouterr().out


# -- a slot with no stored login (a roster import leaves one) -----------------


def _with_empty_slot_2(temp_home: Path) -> ClaudeAccountSwitcher:
    """Slots 1 (live, active) and 2, which holds no login."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live-old"))
    s._delete_account_credentials("2", "b@example.com")
    return s


def test_a_login_on_an_empty_slot_is_stored_not_kept(temp_home: Path, capsys):
    s = _with_empty_slot_2(temp_home)
    live_before = s._get_claude_config_path().read_bytes()

    _login(s, _sign_in(*B))

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    out = capsys.readouterr().out
    assert "Updated credentials" in out
    # Slot 2 is not the account Claude Code is using: that login is untouched.
    assert s._read_active_credentials().value == _creds("live-old")
    assert s._get_claude_config_path().read_bytes() == live_before


def test_a_slot_read_that_failed_is_not_an_empty_slot(temp_home: Path, capsys):
    """A Keychain nobody can read answers "nothing" for a slot that has a
    login: the login Claude Code is using is kept, never replaced on the
    guess. (A saved account not in use is replaced either way.)"""
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    with patch.object(s, "_read_account_credentials_ex", return_value=("", True)):
        _login(s, _sign_in(*A))

    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")
    assert "Its login was kept" in capsys.readouterr().out


def test_a_bare_login_on_the_live_accounts_empty_slot_is_stored_and_activated(
    temp_home: Path, capsys
):
    """The account Claude Code is using, whose slot holds no login: a bare
    sign-in is saved to the slot and rewrites the live login, never "kept"
    with the slot left empty."""
    s = _switcher(temp_home)
    s._write_credentials(_creds("live-old"))
    s._delete_account_credentials("1", "a@example.com")

    with patch.object(
        s, "_activate_stored_login", wraps=s._activate_stored_login
    ) as activate:
        _login(s, _sign_in(*A))

    activate.assert_called_once()
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("new")
    out = capsys.readouterr().out
    assert "Claude Code now uses the new login" in out
    assert "Its login was kept" not in out


@pytest.mark.parametrize("named", [("2",), ()], ids=["named", "bare"])
def test_a_login_on_the_empty_slot_claude_code_was_landed_on_is_activated(
    temp_home: Path, capsys, named
):
    """`_switch_to_empty_slot` logs Claude Code out and records the slot as
    active. A login stored for it and left in the slot would leave Claude Code
    logged out, with nothing saying how to activate it."""
    s = _with_empty_slot_2(temp_home)
    assert s.switch_to("2", json_output=True)["needsLogin"] is True
    capsys.readouterr()

    _login(s, _sign_in(*B), *named)

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("new")
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "b@example.com"
    assert s._get_sequence_data()["activeAccountNumber"] == 2
    assert "Claude Code now uses the new login" in capsys.readouterr().out


def test_activating_a_slot_left_logged_out_restores_no_live_login(
    temp_home: Path,
):
    """There is no live login to put back if the activation fails part-way:
    it is asked for as on a machine with none, not as a renewal."""
    s = _with_empty_slot_2(temp_home)
    s.switch_to("2", json_output=True)

    with patch.object(
        s, "_activate_stored_login", wraps=s._activate_stored_login
    ) as activate:
        _login(s, _sign_in(*B), "2")

    assert activate.call_args.args[2:4] == (None, None)


def test_an_empty_slot_recorded_active_does_not_overwrite_another_live_login(
    temp_home: Path,
):
    """Claude Code was logged in as someone else after the landing: the login
    stored for the empty slot is not written over it."""
    s = _with_empty_slot_2(temp_home)
    data = s._get_sequence_data()
    data["activeAccountNumber"] = 2
    s._write_json(s.sequence_file, data)

    _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("live-old")
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "a@example.com"


@pytest.mark.parametrize(
    "read",
    [ActiveCredentials("", True, True), ActiveCredentials(None, False, False)],
    ids=["degraded", "failed"],
)
def test_an_unanswered_live_read_does_not_activate_the_empty_slot_recorded_active(
    temp_home: Path, capsys, read
):
    """A locked Keychain or a credentials file that will not read is not
    "Claude Code is logged out": a login may sit behind it, and activating
    would write over it with no safety copy. The slot keeps the new login."""
    s = _with_empty_slot_2(temp_home)
    s.switch_to("2", json_output=True)
    s._write_credentials(_creds("unseen-live"))
    capsys.readouterr()

    with patch.object(s._store, "_read_active_credentials", return_value=read), \
         patch.object(
             s, "_activate_stored_login", wraps=s._activate_stored_login
         ) as activate:
        _login(s, _sign_in(*B), "2")

    activate.assert_not_called()
    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("unseen-live")
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert "oauthAccount" not in live
    assert "now uses the new login" not in capsys.readouterr().out


# -- refusals before and after the sign-in -----------------------------------


def test_a_credential_that_is_another_accounts_is_refused(temp_home: Path):
    """What the scratch store held does not belong to the account the scratch
    config names (a Keychain item left by a dead run): nothing is stored."""
    s = _switcher(temp_home)

    with patch("claude_swap.oauth.fetch_oauth_profile",
               return_value={"uuid": "u-someone-else", "email": "x@example.com",
                             "organizationUuid": "org-x"}):
        with pytest.raises(ConfigError, match="does not belong"):
            _login(s, _sign_in(*B))

    assert list(s._get_sequence_data()["accounts"]) == ["1"]


def test_an_account_and_an_email_together_are_rejected_before_signing_in(
    temp_home: Path,
):
    s = _switcher(temp_home)

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(ValidationError, match="--email cannot be combined"):
            s.login_account("1", email="a@example.com")

    run.assert_not_called()


def test_an_api_key_account_has_no_sign_in(temp_home: Path):
    s = _switcher(temp_home, stored=())
    s.add_account_from_token("sk-ant-api03-key")

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(ValidationError, match="API key"):
            s.login_account("1")

    run.assert_not_called()


def test_a_setup_token_account_records_no_account_to_sign_in_as(temp_home: Path):
    s = _switcher(temp_home, stored=())
    s.add_account_from_token("sk-ant-oat01-setup")

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(ValidationError, match="added from a token"):
            s.login_account("1")

    run.assert_not_called()


def test_an_account_removed_during_the_sign_in_is_reported(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    def remove_then_return(*args, **kwargs):
        s.remove_account("2", assume_yes=True)
        return _sign_in(*B)

    with patch("claude_swap.signin.run", side_effect=remove_then_return):
        with pytest.raises(SignInError, match="was removed"):
            s.login_account("2")

    assert list(s._get_sequence_data()["accounts"]) == ["1"]


# -- the surrounding messages -------------------------------------------------


def test_add_on_an_account_already_saved_points_at_login(
    temp_home: Path, capsys
):
    s = _switcher(temp_home)

    with patch.object(s, "_read_capture_credentials", return_value=_creds("live")):
        s.add_account()

    out = capsys.readouterr().out
    assert "Updated credentials" in out
    assert "cswap login" in out


def test_the_relogin_note_names_the_account_when_it_is_known():
    from claude_swap.switcher import (
        SENTINEL_NOTES, USAGE_RELOGIN_REQUIRED, USAGE_API_KEY, sentinel_note,
    )

    assert sentinel_note(USAGE_RELOGIN_REQUIRED, 3).endswith("run: cswap login 3")
    assert sentinel_note(USAGE_RELOGIN_REQUIRED).endswith("run: cswap login")
    assert sentinel_note(USAGE_API_KEY, 3) == SENTINEL_NOTES[USAGE_API_KEY]
    assert sentinel_note("some other state", 3) == "some other state"
