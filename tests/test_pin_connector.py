"""``cswap pin``, and the undo of the wiring the ``cswap_pin`` package writes.
A pin keeps the Claude config on account B (slot 2); slot 1 is A, slot 3 is C."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import sys
from unittest.mock import Mock, patch

import pytest

from claude_swap import claude_locks, cli, oauth, pin, transfer
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.locking import FileLock
from claude_swap.paths import get_credentials_path, get_default_global_config_path
from claude_swap.session import SessionManager
from tests.test_pin import (
    LOOKUP,
    Machine,
    emptied,
    identity,
    launched_env,
    login,
    package,
    unimportable,
)
from tests.test_session import make_live

MARK = "_cswapPinWiredKeys"
USERS_PROXY = {"HTTPS_PROXY": "http://user:s3cret@proxy.example.com:3128"}
RESTORED = {**USERS_PROXY, "KEEP": "1"}
PROXY_KEYS = ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"]


def read(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def named(path=None) -> dict | None:
    return read(path or get_default_global_config_path()).get("oauthAccount")


@pytest.fixture
def machine(temp_home, monkeypatch) -> Machine:
    """The pin stands with A's login live, and no package is installed."""
    monkeypatch.setitem(sys.modules, "cswap_pin", None)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.1)
    monkeypatch.setattr(LOOKUP, Mock(side_effect=AssertionError("a request")))
    machine = Machine()
    machine.pin()
    machine.s._write_credentials(login("a"))
    return machine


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


def wire(machine, port: int, path=None):
    """Write what the package writes into a config, and its receipt."""
    s = machine.s
    path = path or s._get_claude_config_path()
    wired = dict.fromkeys(PROXY_KEYS, f"http://127.0.0.1:{port}") | {
        "NODE_EXTRA_CA_CERTS": str(s.backup_dir / "pin-proxy" / "ca.pem"),
        "CSWAP_PIN_PORT": str(port)}
    config = read(path) if path.exists() else {"oauthAccount": identity("b")}
    s._write_json(path, config | {"env": wired | {"KEEP": "1"}})
    receipt = pin._receipt(s, path)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    s._write_json(receipt, {MARK: list(wired), f"{MARK}Saved": USERS_PROXY})
    return path


def memo(machine):
    return machine.s.backup_dir / "pin-proxy" / "pin-identity.json"


def second_profile(machine, temp_home, monkeypatch, *, named_as, signed_in):
    """A second profile this terminal reads, and its config."""
    profile = temp_home / "profile"
    profile.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    path = profile / ".claude.json"
    path.write_text(json.dumps({"oauthAccount": identity(named_as)}))
    machine.s._write_credentials(login(signed_in))
    return path


def hold_lock(path) -> None:
    (path.parent / (path.name + ".lock")).mkdir()


# -- the names the package takes ---------------------------------------------


def test_the_package_finds_the_record_and_the_marker(machine):
    s = machine.s
    both = ("b@example.com", "org-b")
    assert pin._raw_pin_record(s) == pin._pinned_email_now(s) == both
    assert pin.pinned_identity(s) == both
    (s.backup_dir / "pin-cleared").touch()
    assert pin._raw_pin_record(s) == both
    assert pin._pinned_email_now(s) is pin.pinned_identity(s) is None
    assert pin._slot_for(s, *both) == "2"
    assert pin._slot_for(s, "b@example.com", "org-other") is None
    assert pin._config_address({"emailAddress": "B@Example.com"}) == both[0]
    assert pin._config_address({"emailAddress": None}) == ""
    assert "s3cret" not in pin._safe(USERS_PROXY["HTTPS_PROXY"])


def test_a_hand_edited_record_is_no_pin(machine):
    (machine.s.backup_dir / "settings.json").write_text(
        json.dumps({"remoteControl": "b@example.com"}))
    assert pin.pinned_identity(machine.s) is None


@pytest.mark.parametrize("stored, expected", [
    # What Claude Code added stays.
    (identity("b") | {"role": "admin"}, identity("b") | {"role": "admin"}),
    # A stored config can name another account: the roster answers.
    (identity("c"), identity("b")),
    # One added from a token has no account uuid; the roster's row can.
    ({**identity("b"), "accountUuid": ""}, identity("b")),
])
def test_the_identity_for_a_config_is_the_slots_own(machine, stored, expected):
    machine.s._write_account_config(
        "2", "b@example.com", json.dumps({"oauthAccount": stored}))
    assert pin.identity_for_config(
        machine.s, email="b@example.com", num="2") == expected


def test_no_slot_for_the_pinned_organization_names_nobody(machine):
    """The address alone would name its slot in another organization."""
    slot = pin._slot_for(machine.s, "b@example.com", "org-other")
    assert pin.identity_for_config(
        machine.s, email="b@example.com", num=slot) is None


def rotated(machine) -> None:
    """A's login refreshed past its backup: only the stamp still ties it."""
    machine.stamp_backups()
    machine.s._write_credentials(login("a", 2, stamp="a"))


def stale_read(machine) -> None:
    """A fallback file behind a locked Keychain can hold an older login."""
    read_active = machine.s._read_active_credentials
    machine.s._read_active_credentials = (
        lambda: read_active()._replace(degraded=True))


PROVEN = {
    "its backup": lambda machine: None,
    "its stamp": rotated,
}
UNPROVEN = {
    "nobody's login": lambda m: m.s._write_credentials(login("d")),
    # The recorded slot and the config's name are not proof.
    "an empty store": lambda m: m.leave_in_store(""),
    "emptied tokens": lambda m: m.leave_in_store(emptied()),
    "a stale read": stale_read,
}


@pytest.mark.parametrize("case", [*PROVEN, *UNPROVEN])
def test_the_live_login_for_a_config_is_proven_or_none(machine, case):
    (PROVEN | UNPROVEN)[case](machine)
    assert pin._live_login_for_config(machine.s) == (
        identity("a") if case in PROVEN else None)


@pytest.mark.parametrize("current, names", [
    (identity("b"), True),
    ({"emailAddress": "B@EXAMPLE.COM"}, True),
    ({**identity("b"), "emailAddress": "renamed@example.com"}, True),
    (identity("c"), False),
    # One person's account in another organization.
    ({**identity("b"), "organizationUuid": "org-other"}, False),
    (None, False),
])
def test_what_names_the_pin(machine, current, names):
    record = pin._raw_pin_record(machine.s)
    assert pin._config_names_the_pin(machine.s, current, record) is names


# -- a clear -----------------------------------------------------------------


def test_a_clear_undoes_the_pin_and_names_the_proven_login(machine, port):
    path = wire(machine, port())

    assert pin.clear_pin(machine.s) == (True, "Unpinned the cloud account")

    assert read(path) == {"oauthAccount": identity("a"), "env": RESTORED}
    assert read(pin._receipt(machine.s, path)) == {MARK: []}
    assert pin._raw_pin_record(machine.s) is None
    assert not memo(machine).exists()


def test_a_clear_removes_a_name_nothing_proves(machine):
    """Claude Code writes its own login's name when there is none."""
    UNPROVEN["nobody's login"](machine)
    assert pin.clear_pin(machine.s)[0] is True
    assert named() is None
    assert not pin.stands(machine.s)


def test_another_credential_store_proves_nothing(
        machine, temp_home, monkeypatch):
    monkeypatch.setenv(
        "CLAUDE_SECURESTORAGE_CONFIG_DIR", str(temp_home / "store"))
    assert pin.clear_pin(machine.s)[0] is True
    assert named() is None


def test_a_name_that_is_the_logins_own_keeps_its_fields(machine):
    own = identity("b") | {"organizationRole": "admin"}
    path = machine.s._get_claude_config_path()
    machine.s._write_json(path, {"oauthAccount": own})
    machine.s._write_credentials(login("b"))
    # The name stays, so its lock is not asked for.
    hold_lock(path)
    assert pin.clear_pin(machine.s)[0] is True
    assert read(path)["oauthAccount"] == own


@pytest.mark.parametrize("named_as", ["b", "c"])
def test_each_profile_takes_the_name_of_its_own_login(
        machine, temp_home, monkeypatch, named_as):
    """The default profile holds A and names B, the pin. The second holds C:
    under the pin's name it takes C's, and its own true name stays."""
    own = identity("c") | {"organizationRole": "admin"}
    path = second_profile(
        machine, temp_home, monkeypatch, named_as=named_as, signed_in="c")
    if named_as == "c":
        path.write_text(json.dumps({"oauthAccount": own}))

    assert pin.clear_pin(machine.s)[0] is True

    assert named() == identity("a")
    assert named(path) == (own if named_as == "c" else identity("c"))


def test_a_store_variable_leaves_no_login_to_be_read_for_another_profile(
        machine, temp_home, monkeypatch):
    """Defined and empty, it selects the default profile's store for every
    config."""
    path = second_profile(
        machine, temp_home, monkeypatch, named_as="b", signed_in="c")
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "")

    assert pin.clear_pin(machine.s)[0] is True

    assert named() == identity("a")
    assert named(path) is None


def test_a_clear_without_a_pin_leaves_every_name(machine):
    memo(machine).unlink()
    (machine.s.backup_dir / "settings.json").unlink()
    assert pin.clear_pin(machine.s) == (True, "No cloud account pinned")
    assert named() == identity("b")


@pytest.mark.parametrize("source", ["file", "record"])
def test_either_source_says_which_name_is_the_pins(machine, source):
    gone = memo(machine) if source == "record" else (
        machine.s.backup_dir / "settings.json")
    gone.unlink()
    assert pin.clear_pin(machine.s)[0] is True
    assert named() == identity("a")


def packages_clear(machine, monkeypatch, then=lambda path: None) -> Mock:
    """A package that takes its wiring and the record, then does ``then``."""
    def clear_pin(switcher, everywhere=False):
        path = switcher._get_claude_config_path()
        if path.exists():
            raw = read(path) | {"env": RESTORED}
            path.write_text(json.dumps(raw))
        (switcher.backup_dir / "settings.json").unlink(missing_ok=True)
        then(path)
        return False, "what a call says is not the verdict"

    ran = Mock(side_effect=clear_pin)
    package(monkeypatch, clear_pin=ran)
    return ran


@pytest.mark.parametrize("answers", [True, False])
def test_the_package_clears_and_cswap_undoes_only_when_it_cannot(
        machine, port, monkeypatch, answers):
    path = wire(machine, port())
    undo = Mock(wraps=pin.undo_wiring)
    monkeypatch.setattr(pin, "undo_wiring", undo)
    ran = packages_clear(machine, monkeypatch)
    if not answers:
        ran.side_effect = RuntimeError("boom")

    assert pin.clear_pin(machine.s, True) == (True, "Unpinned the cloud account")

    ran.assert_called_once_with(machine.s, True)
    assert undo.called is not answers
    assert read(path)["env"] == RESTORED


def test_the_name_a_running_daemon_writes_back_is_corrected(
        machine, monkeypatch):
    """It writes the pinned name for as long as the identity file is there."""
    seen = []

    def write_back(path):
        seen.append(memo(machine).exists())
        machine.name_in_config("b")

    packages_clear(machine, monkeypatch, write_back)
    assert pin.clear_pin(machine.s)[0] is True
    assert seen == [True]
    assert named() == identity("a")
    assert not memo(machine).exists()


def test_no_switch_comes_between_the_login_read_and_the_name_written(
        machine, monkeypatch):
    free = []
    packages_clear(machine, monkeypatch, lambda _path: free.append(
        FileLock(machine.s.lock_file).acquire(timeout=0)))
    pin.clear_pin(machine.s)
    assert free == [False]


def test_the_packages_clear_gets_what_it_asks_cswap_for(machine, monkeypatch):
    """The calls 0.1.447 makes while it clears, under the roster lock here."""
    seen = []

    def clear_pin(switcher, everywhere=False):
        pinned = pin._pinned_email_now(switcher)
        seen.append((
            pinned,
            pin._live_login_for_config(switcher),
            pin._config_names_the_pin(switcher, identity("b"), pinned)))
        return True, "done"

    package(monkeypatch, clear_pin=clear_pin)
    pin.clear_pin(machine.s)
    assert seen == [(("b@example.com", "org-b"), identity("a"), True)]


@pytest.mark.parametrize("fault", ["held", "unreadable"])
def test_a_config_that_cannot_be_named_leaves_the_pin_standing(
        machine, port, monkeypatch, fault):
    path = wire(machine, port())
    if fault == "held":
        hold_lock(path)
    else:
        path.write_text("{")
    before = path.read_bytes()
    ran = packages_clear(machine, monkeypatch)

    ok, message = pin.clear_pin(machine.s)

    assert ok is False
    assert str(path) in message and "`cswap pin --clear` again" in message
    assert path.read_bytes() == before
    assert pin.stands(machine.s) and memo(machine).exists()
    assert pin._raw_pin_record(machine.s) is not None
    ran.assert_not_called()


@pytest.mark.parametrize("profiles", ["one", "two"])
def test_a_name_that_could_not_be_corrected_at_the_end_says_to_switch(
        machine, temp_home, monkeypatch, profiles):
    """A second clear would no longer know whose name it was."""
    path = get_default_global_config_path()
    if profiles == "two":
        second_profile(
            machine, temp_home, monkeypatch, named_as="c", signed_in="c")

    def write_back(_path):
        machine.s._write_json(
            path, read(path) | {"oauthAccount": identity("b")})
        hold_lock(path)

    packages_clear(machine, monkeypatch, write_back)
    ok, message = pin.clear_pin(machine.s)
    assert ok is False
    assert f"{path} may still name" in message
    assert ("in a terminal that uses that config, switch to another account "
            "and back") in message
    assert "pin --clear" not in message
    assert not memo(machine).exists()

    # Following it: A is logged in there, and a switch to A writes nothing.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (path.parent / (path.name + ".lock")).rmdir()
    machine.s.switch_to("3")
    machine.s.switch_to("1")
    assert named() == identity("a")


@pytest.mark.parametrize("over, held", [
    (True, False), (False, False), (True, True)])
def test_a_name_written_back_is_corrected_before_a_wiring_is_reported(
        machine, port, monkeypatch, over, held):
    """Once the package has dropped the record and the file. While they are
    there the pin's name is the right one. A rename that fails is said."""
    path = wire(machine, port())
    pin._receipt(machine.s, path).unlink()

    def clear_pin(switcher, everywhere=False):
        machine.s._write_json(path, read(path) | {"oauthAccount": identity("b")})
        if over:
            (switcher.backup_dir / "settings.json").unlink()
            memo(machine).unlink()
        if held:
            hold_lock(path)
        return True, "done"

    package(monkeypatch, clear_pin=clear_pin)

    ok, message = pin.clear_pin(machine.s)

    assert ok is False and "still leads to the pin" in message
    assert named(path) == identity("a" if over and not held else "b")
    said = f"{path} may still name the pinned account as logged in"
    assert (said in message) is held


def test_a_config_damaged_during_the_clear_is_to_be_repaired(
        machine, port, monkeypatch):
    path = wire(machine, port())

    def clear_pin(switcher, everywhere=False):
        path.write_text("{")
        return True, "done"

    package(monkeypatch, clear_pin=clear_pin)

    ok, message = pin.clear_pin(machine.s)

    assert ok is False
    assert f"{path} could not be read and may still lead to the pin" in message
    assert "delete those entries" not in message
    assert pin._raw_pin_record(machine.s) is not None


def test_a_damaged_config_keeps_the_receipt_that_undoes_its_wiring(
        machine, port, monkeypatch, capsys):
    """Also with no record and no identity file to say that a pin stands."""
    path = wire(machine, port())
    memo(machine).unlink()
    (machine.s.backup_dir / "settings.json").unlink()
    wired = path.read_bytes()
    path.write_text("{")
    monkeypatch.setattr("builtins.input", lambda *_a: "y")

    ok, message = pin.clear_pin(machine.s)
    assert ok is False
    assert str(path) in message and "a pin may still stand" in message
    with pytest.raises(ClaudeSwitchError):
        machine.s.purge()
    assert pin._receipt(machine.s, path).exists()
    capsys.readouterr()
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")
    assert pin.run(machine.s, None, state=True) == 0
    said = capsys.readouterr()
    assert said.out == "NOT-OK\n"
    assert "a pin may be left that cannot be checked" in said.err

    path.write_bytes(wired)
    assert pin.clear_pin(machine.s)[0] is True
    assert read(path)["env"] == RESTORED


@pytest.mark.parametrize("case, says", [
    ("dead port", "Removed a cloud pin wiring"),
    ("no receipt", "A cloud pin wiring is left"),
    ("live port", "A cloud pin wiring is left"),
    ("damaged before the command", "A cloud pin wiring is left"),
    ("damaged before its lock", "A cloud pin wiring is left"),
    ("nothing wired", "Nothing to heal"),
])
def test_heal_says_whether_a_wiring_is_left(
        machine, port, monkeypatch, capsys, case, says):
    path = machine.s._get_claude_config_path()
    if case != "nothing wired":
        wire(machine, port(live=case == "live port"))
    if case == "no receipt":
        pin._receipt(machine.s, path).unlink()
    elif case == "damaged before the command":
        path.write_text("{")
    elif case == "damaged before its lock":
        # Between the probe of its port and its lock.
        monkeypatch.setattr("time.sleep", lambda _s: path.write_text("{"))

    assert pin.run(machine.s, None, heal_only=True) == 0

    assert capsys.readouterr().out.startswith(says)
    if case == "dead port":
        assert read(path)["env"] == RESTORED


@pytest.mark.parametrize("fault", ["no receipt", "unreadable receipt", "held"])
def test_a_wiring_that_stays_is_named_and_keeps_the_record(
        machine, port, caplog, fault):
    path = wire(machine, port())
    receipt = pin._receipt(machine.s, path)
    if fault == "no receipt":
        receipt.unlink()
    elif fault == "unreadable receipt":
        receipt.write_text("{")
    else:
        # The name is already right, so only the undo wants the lock.
        machine.s._write_credentials(login("b"))
        hold_lock(path)
    env = read(path)["env"]
    kept = receipt.read_bytes() if receipt.exists() else None

    ok, message = pin.clear_pin(machine.s)

    assert ok is False
    for part in (str(path), "HTTPS_PROXY", "CSWAP_PIN_PORT"):
        assert part in message
    by_hand = "delete those entries from its \"env\" block"
    assert (by_hand in message) is (fault != "held")
    assert ("`cswap pin --clear` again" in message) is (fault == "held")
    assert read(path)["env"] == env
    assert (receipt.read_bytes() if receipt.exists() else None) == kept
    assert pin._raw_pin_record(machine.s) is not None
    for said in (message, caplog.text):
        assert "s3cret" not in said and "127.0.0.1" not in said


@pytest.mark.parametrize("stuck", ["the pin record", "pin-identity.json"])
def test_what_cannot_be_removed_is_named(machine, monkeypatch, stuck):
    if stuck == "pin-identity.json":
        memo(machine).unlink()
        (memo(machine) / "in-the-way").mkdir(parents=True)
    else:
        monkeypatch.setattr(pin, "_drop_record", Mock(side_effect=OSError("ro")))
    ok, message = pin.clear_pin(machine.s)
    assert ok is False and stuck in message


@pytest.mark.parametrize("kind", ["local", "shared", "everywhere"])
def test_the_record_goes_from_where_it_is_and_a_shared_one_stays(
        machine, temp_home, kind):
    """A symlinked settings.json is one record for every host linking it."""
    record = machine.s.backup_dir / "settings.json"
    if kind == "local":
        record.rename(record.with_name("settings.local.json"))
    else:
        shared = temp_home / "shared.json"
        record.rename(shared)
        record.symlink_to(shared)

    assert pin.clear_pin(machine.s, kind == "everywhere")[0] is True

    assert pin.pinned_identity(machine.s) is None
    assert (pin._raw_pin_record(machine.s) is not None) is (kind == "shared")


@pytest.mark.parametrize("theirs", [
    "http://mine.example.com:8080",
    # A port that only starts like the pin's.
    "http://127.0.0.1:{port}0",
])
@pytest.mark.parametrize("verb", ["clear", "ensure"])
@pytest.mark.parametrize("key", PROXY_KEYS)
def test_a_proxy_pointed_elsewhere_since_the_wiring_stays(
        machine, port, verb, theirs, key):
    dead = port()
    path = wire(machine, dead)
    raw = read(path)
    raw["env"][key] = theirs.format(port=dead)
    machine.s._write_json(path, raw)
    assert pin.run(machine.s, None, **{verb: True}) == 0
    assert read(path)["env"] == {**RESTORED, key: theirs.format(port=dead)}


def test_a_ca_of_the_users_set_since_the_wiring_stays(machine, port):
    path = wire(machine, port())
    raw = read(path)
    raw["env"]["NODE_EXTRA_CA_CERTS"] = "/etc/ssl/own-ca.pem"
    machine.s._write_json(path, raw)
    assert pin.clear_pin(machine.s)[0] is True
    assert read(path)["env"] == {
        **RESTORED, "NODE_EXTRA_CA_CERTS": "/etc/ssl/own-ca.pem"}


def displaced_an_older_wiring(machine, port) -> tuple:
    """A wiring whose receipt saved an older pin's, with the user's own values
    beside it."""
    old = port()
    path = wire(machine, port())
    theirs = USERS_PROXY | {
        "ALL_PROXY": "http://all.example.com:3128",
        "SSL_CERT_FILE": "/etc/ssl/ssl.pem",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/requests.pem",
        "CURL_CA_BUNDLE": "/etc/ssl/curl.pem"}
    older = {
        "https_proxy": f"http://127.0.0.1:{old}",
        "NODE_EXTRA_CA_CERTS": str(machine.s.backup_dir / "pin-proxy" / "ca.pem"),
        "CSWAP_PIN_PORT": str(old)}
    receipt = pin._receipt(machine.s, path)
    machine.s._write_json(
        receipt, read(receipt) | {f"{MARK}Saved": older | theirs})
    return path, theirs


def test_an_older_pins_saved_wiring_gives_back_what_was_not_its_own(
        machine, port):
    path, theirs = displaced_an_older_wiring(machine, port)
    since = {"CURL_CA_BUNDLE": "/etc/ssl/set-since.pem"}
    raw = read(path)
    machine.s._write_json(path, raw | {"env": raw["env"] | since})

    assert pin.clear_pin(machine.s)[0] is True

    assert read(path)["env"] == theirs | since | {"KEEP": "1"}


def test_a_proxy_the_package_put_back_is_not_reported_as_the_pins(
        machine, port, monkeypatch):
    path, theirs = displaced_an_older_wiring(machine, port)

    def clear_pin(switcher, everywhere=False):
        machine.s._write_json(path, read(path) | {"env": theirs})
        (switcher.backup_dir / "settings.json").unlink()
        return True, "done"

    package(monkeypatch, clear_pin=clear_pin)

    assert pin.clear_pin(machine.s) == (True, "Unpinned the cloud account")


# -- the verbs ---------------------------------------------------------------


@pytest.mark.parametrize("verb", ["heal_only", "ensure"])
@pytest.mark.parametrize("live", [False, True])
def test_only_a_dead_wiring_is_undone_and_the_record_stays(
        machine, port, verb, live):
    path = wire(machine, port(live=live))
    before = path.read_bytes()
    assert pin.run(machine.s, None, **{verb: True}) == 0
    assert (path.read_bytes() == before) is live
    if not live:
        assert read(path) == {"oauthAccount": identity("b"), "env": RESTORED}
    assert pin.pinned_identity(machine.s) is not None


@pytest.mark.parametrize("healed", [True, False])
def test_ensure_takes_the_packages_false_as_final(
        machine, port, monkeypatch, healed):
    path = wire(machine, port())
    package(monkeypatch, heal_pin=lambda _s, **_kw: (healed, "x"))
    pin.run(machine.s, None, ensure=True)
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is not healed


@pytest.mark.parametrize("verb", ["heal_only", "ensure"])
@pytest.mark.parametrize("case", ["pinned", "cleared here", "no package"])
def test_the_folder_is_there_before_the_package_heals(
        machine, monkeypatch, verb, case):
    """A record taken over from shared settings: the package writes the name
    before it makes the folder."""
    folder = machine.s.backup_dir / "pin-proxy"
    memo(machine).unlink()
    folder.rmdir()
    if case == "cleared here":
        (machine.s.backup_dir / "pin-cleared").touch()
    seen = []
    if case != "no package":
        package(monkeypatch, heal_pin=lambda _s, **_kw: (
            seen.append(folder.is_dir()), (False, "x"))[1])

    assert pin.run(machine.s, None, **{verb: True}) == 0

    assert folder.is_dir() is (case == "pinned")
    if case == "pinned":
        assert seen == [True]


def test_ensure_does_nothing_without_a_pin(machine, monkeypatch, capsys):
    (machine.s.backup_dir / "settings.json").unlink()
    heal = Mock()
    package(monkeypatch, heal_pin=heal)
    before = machine.s._get_claude_config_path().read_bytes()
    assert pin.run(machine.s, None, ensure=True) == 0
    heal.assert_not_called()
    assert capsys.readouterr() == ("", "")
    assert machine.s._get_claude_config_path().read_bytes() == before


@pytest.mark.parametrize("answer, installed, word", [
    (("OK", "serving"), True, "OK"),
    (None, True, "UNKNOWN"),
    (None, False, "NOT-OK"),
])
def test_state_is_the_packages_verdict_else_one_word(
        machine, monkeypatch, capsys, answer, installed, word):
    """A pin is left: the record stands."""
    if installed:
        package(monkeypatch, pin_state=lambda _s: answer)
    assert pin.run(machine.s, None, state=True) == 0
    assert capsys.readouterr().out == f"{word}\n"


def test_the_certdir_needs_no_package(machine, capsys):
    assert pin.run(machine.s, None, get_certdir=True) == 0
    assert capsys.readouterr().out == f"{machine.s.backup_dir / 'pin-proxy'}\n"


# -- `cswap pin` -------------------------------------------------------------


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


def broken_package(monkeypatch) -> None:
    package(monkeypatch)
    monkeypatch.delattr(sys.modules["cswap_pin"], "proxy")
    monkeypatch.setitem(sys.modules, "cswap_pin.proxy", None)


@pytest.fixture(params=["absent", "broken", "windows"])
def unusable(request, machine, monkeypatch) -> str:
    if request.param == "broken":
        broken_package(monkeypatch)
    elif request.param == "windows":
        monkeypatch.setattr(sys, "platform", "win32")
    return request.param


def test_without_a_usable_package_only_the_undo_answers(
        unusable, machine, port, capsys):
    path = wire(machine, port())
    assert pin_command("2", on_windows=unusable == "windows") == 1
    said = capsys.readouterr()
    assert {"absent": "claude-swap[pin]", "broken": "needs a working cswap-pin",
            "windows": "not available on Windows"}[unusable] in said.out + said.err
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")
    if unusable != "windows":
        assert read(path)["env"] == RESTORED
        assert pin_command("--clear") == 0
        assert pin.pinned_identity(machine.s) is None


@pytest.mark.parametrize("method, command", [
    ("uv", "uv tool install --force --reinstall"),
    ("pipx", "pipx install --force"),
    (None, "pip install --force-reinstall"),
])
def test_the_install_hint_reaches_an_install_that_is_already_there(
        machine, monkeypatch, capsys, method, command):
    monkeypatch.setattr(
        "claude_swap.update_check._detect_install_method", lambda: method)
    assert pin_command("2") == 1
    said = capsys.readouterr()
    assert f"{command} 'claude-swap[pin]'" in said.out + said.err


def command_args(argv, *, prog):
    return argparse.Namespace(argv=argv, prog=prog, debug=False,
                              ensure="--ensure" in argv)


def test_the_package_parses_and_runs_the_command(machine, monkeypatch):
    seen = []
    package(monkeypatch, command_args=command_args,
            command=lambda _s, args: seen.append(args) or 3)
    assert pin_command("2", "--anything") == 3
    assert seen[0].argv == ["2", "--anything"]
    assert seen[0].prog.endswith(" pin")


@pytest.mark.parametrize("fault", ["root", "switcher", "command"])
def test_ensure_is_silent_whatever_fails(machine, monkeypatch, capsys, fault):
    def boom(*_a, **_kw):
        raise RuntimeError("boom")

    package(monkeypatch, command_args=command_args,
            command=boom if fault == "command" else lambda _s, _a: 1)
    if fault == "root":
        monkeypatch.setattr("os.geteuid", lambda: 0, raising=False)
        monkeypatch.setattr(
            type(machine.s), "_is_running_in_container", lambda _s: False)
    elif fault == "switcher":
        monkeypatch.setattr(cli, "ClaudeAccountSwitcher", boom)
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("text", ["{", '{"ui": {"theme": "sepia"}}'])
def test_ensure_says_nothing_of_a_bad_setting(machine, monkeypatch, capsys, text):
    (machine.s.backup_dir / "settings.json").write_text(text)
    # As in a fresh process: nothing takes this logger's warnings yet, so
    # Python prints them.
    logger = logging.getLogger("claude-swap")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", False)
    assert pin_command("--ensure") == 0
    assert capsys.readouterr() == ("", "")


def test_a_pin_command_keeps_the_users_theme(machine, monkeypatch):
    (machine.s.backup_dir / "settings.json").write_text(
        '{"ui": {"theme": "light"}}')
    themes = []
    monkeypatch.setattr(cli.printer, "set_theme", themes.append)
    package(monkeypatch, command_args=command_args, command=lambda _s, _a: 0)
    assert pin_command("2") == 0
    assert themes == ["light"]


# -- a launch ----------------------------------------------------------------


@pytest.mark.parametrize(
    "case", ["no package", "not routed", "routed", "session", "no folder"])
def test_a_launch_the_package_did_not_route_undoes_a_dead_wiring(
        machine, port, monkeypatch, case):
    path = wire(machine, port())
    if case != "no package":
        package(monkeypatch, launch_env=lambda _s, env: (
            env | {"ROUTED": "1"} if case == "routed" else env))
    if case == "no folder":
        memo(machine).unlink()
        memo(machine).parent.rmdir()
    env = {"PATH": "/bin"}
    if case == "session":
        env["CLAUDE_CONFIG_DIR"] = str(machine.s.backup_dir / "sessions" / "2")

    def hand_over(*args, **kwargs):
        raise SystemExit(0)

    monkeypatch.setattr("claude_swap.session.os.execvpe", hand_over)
    monkeypatch.setattr("claude_swap.session.subprocess.run", hand_over)
    with pytest.raises(SystemExit):
        SessionManager(machine.s)._exec("claude", [], env)

    undone = case in ("no package", "not routed")
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is not undone


# -- remove, purge, requests -------------------------------------------------


@pytest.mark.parametrize(
    "case", ["pinned", "clear fails", "another org", "slot refilled"])
def test_removing_the_pinned_account_clears_the_pin_first(
        machine, port, capsys, case):
    path = wire(machine, port())
    if case == "slot refilled":
        shown = read(machine.s.sequence_file)["accounts"]["3"]
        before = path.read_bytes()
        with pytest.raises(ClaudeSwitchError):
            machine.s.remove_account("2", assume_yes=True, shown=shown)
        assert path.read_bytes() == before
        assert pin.pinned_identity(machine.s) == ("b@example.com", "org-b")
        return
    if case == "clear fails":
        pin._receipt(machine.s, path).unlink()
    if case == "another org":
        (machine.s.backup_dir / "settings.json").write_text(json.dumps(
            {"remoteControl": {"pinnedEmail": "b@example.com",
                               "pinnedOrganizationUuid": "org-other"}}))

    machine.s.remove_account("2", assume_yes=True)

    assert "2" not in read(machine.s.sequence_file)["accounts"]
    said = capsys.readouterr().out
    assert ("Cloud pin" in said) is (case != "another org")
    assert ("CSWAP_PIN_PORT" in read(path)["env"]) is (case != "pinned")
    assert (str(path) in said) is (case == "clear fails")


def test_a_session_opened_during_the_question_leaves_the_pin(
        machine, port, monkeypatch):
    path = wire(machine, port())
    before = path.read_bytes()

    def answer(_question):
        make_live(machine.s._session_dir("2", "b@example.com"))
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    with pytest.raises(ClaudeSwitchError, match="live session"):
        machine.s.remove_account("2")

    assert path.read_bytes() == before
    assert pin.pinned_identity(machine.s) == ("b@example.com", "org-b")


def test_a_removal_goes_on_when_the_clear_raises(machine, monkeypatch, capsys):
    monkeypatch.setattr(
        pin, "_clear_pin_locked", Mock(side_effect=OSError("disk full")))
    machine.s.remove_account("2", assume_yes=True)
    assert "2" not in read(machine.s.sequence_file)["accounts"]
    assert "Cloud pin not cleared (disk full)" in capsys.readouterr().out


@pytest.mark.parametrize("fault", [None, "held", "no receipt"])
def test_purge_clears_the_pin_first_and_is_refused_when_it_cannot(
        machine, port, monkeypatch, capsys, fault):
    path = wire(machine, port())
    if fault == "no receipt":
        pin._receipt(machine.s, path).unlink()
    if fault == "held":
        hold_lock(path)
    before = machine.stored()
    monkeypatch.setattr("builtins.input", lambda *_a: "y")

    if fault is None:
        machine.s.purge()
        assert not machine.s.backup_dir.exists()
        assert read(path)["env"] == RESTORED
        return
    with pytest.raises(ClaudeSwitchError) as refused:
        machine.s.purge()

    assert str(path) in str(refused.value)
    assert "Nothing was removed" in str(refused.value)
    assert machine.stored() == before
    assert "CSWAP_PIN_PORT" in read(path)["env"]


@pytest.mark.parametrize("verb", ["remove", "purge"])
def test_without_the_folder_remove_and_purge_leave_the_pin_alone(
        machine, monkeypatch, verb):
    memo(machine).unlink()
    memo(machine).parent.rmdir()
    if verb == "purge":
        machine.s._get_claude_config_path().write_text("{")
    clear = Mock()
    # Both verbs reach the body: a removal directly, a purge through clear_pin.
    monkeypatch.setattr(pin, "_clear_pin_locked", clear)
    monkeypatch.setattr("builtins.input", lambda *_a: "y")
    if verb == "remove":
        machine.s.remove_account("2", assume_yes=True)
    else:
        machine.s.purge()
    clear.assert_not_called()


@pytest.mark.parametrize("url, pinned_session, trusted", [
    ("https://api.anthropic.com/api/oauth/usage", True, True),
    (oauth.OAUTH_TOKEN_URL, True, False),
    ("https://api.anthropic.com/api/oauth/usage", False, False),
])
def test_only_the_api_host_takes_the_packages_certificate(
        real_open_no_redirect, machine, monkeypatch, url, pinned_session,
        trusted):
    """The pin's folder stands in every case."""
    context = oauth.ssl.create_default_context()
    if pinned_session:
        monkeypatch.setenv("CSWAP_PIN_PORT", "1234")
        package(monkeypatch, client_ssl_context=lambda: context)
        asked = []
    else:
        asked = unimportable(monkeypatch)
    with patch("urllib.request.build_opener") as build:
        build.return_value.open.return_value = "answer"
        try:
            oauth.open_no_redirect(oauth.urllib.request.Request(url), timeout=0.1)
        except OSError:
            pass
    used = [h._context for call in build.call_args_list
            for h in call.args if hasattr(h, "_context")]
    assert (used == [context]) is trusted
    assert asked == []


# -- what a slot stores ------------------------------------------------------


@pytest.mark.parametrize("damage", [None, "{"])
def test_a_switch_back_after_a_clear_brings_no_wiring_back(
        machine, port, damage):
    """A stored config is written whole where the live one is lost."""
    path = wire(machine, port())
    machine.s.switch_to("3", json_output=True)
    assert pin_command("--clear") == 0
    if damage is None:
        path.unlink()
    else:
        path.write_text(damage)

    machine.s.switch_to("1", json_output=True)

    assert read(path)["env"] == RESTORED
    assert named() == identity("a")


@pytest.mark.parametrize("receipt", ["emptied", "gone"])
def test_without_its_receipt_only_the_pins_entries_leave_a_config(
        machine, port, receipt):
    path = wire(machine, port())
    text = path.read_text()
    if receipt == "emptied":
        machine.s._write_json(pin._receipt(machine.s, path), {MARK: []})
    else:
        pin._receipt(machine.s, path).unlink()

    kept = json.loads(pin.without_wiring(machine.s, text))

    assert kept["env"] == {"KEEP": "1"}
    for other in ("not json", "[1]", '{"env": {"KEEP":"1"}}'):
        assert pin.without_wiring(machine.s, other) == other
    shutil.rmtree(machine.s.backup_dir / "pin-proxy")
    assert pin.without_wiring(machine.s, text) == text


def test_an_entry_the_receipt_does_not_list_leaves_a_config_too(machine, port):
    """A text stored under an older wiring holds more than this receipt lists."""
    path = wire(machine, port())
    receipt = pin._receipt(machine.s, path)
    listed = [k for k in read(receipt)[MARK] if k != "ALL_PROXY"]
    machine.s._write_json(receipt, read(receipt) | {MARK: listed})

    kept = json.loads(pin.without_wiring(machine.s, path.read_text()))

    assert kept["env"] == RESTORED


def test_a_full_export_of_the_live_config_carries_no_wiring(
        machine, port, temp_home):
    machine.name_in_config("a")
    wire(machine, port())
    out = temp_home / "export.json"

    transfer.export_accounts(machine.s, str(out), account="1", full=True)

    entry = json.loads(out.read_text())["accounts"][0]
    assert entry["config"]["env"] == RESTORED


# -- what stays of #746's rule -----------------------------------------------


@pytest.mark.parametrize("who", ["a", "b", "c"])
def test_a_second_profile_spends_no_grant_of_a_split_default_store(
        machine, temp_home, monkeypatch, who):
    """The default profile's Keychain item and its credentials file can hold
    different logins. Under a pin no slot is refreshed from another profile."""
    get_credentials_path().write_text(login("c", 2))
    second_profile(machine, temp_home, monkeypatch, named_as="a", signed_in="a")
    assert machine.s._is_default_login_from_another_profile(
        f"{who}@example.com", f"org-{who}")
