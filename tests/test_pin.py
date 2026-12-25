"""The Claude config names the pinned account (B, slot 2), whoever is live.
Slot 1 is A (recorded active), slot 3 is C."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from claude_swap import oauth, pin
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.switcher import ClaudeAccountSwitcher

SLOTS = {"a": "1", "b": "2", "c": "3"}
FAR = 99_999_999_000_000
# (refresh token generation, access expiry) per state.
LOGINS = {"held": (1, FAR), "renewed": (2, FAR + 1_000), "lapsed": (3, 1_000),
          "own": (1, 1_000)}
RECORD = {"pinnedEmail": "b@example.com", "pinnedOrganizationUuid": "org-b"}
LOOKUP = "claude_swap.oauth.fetch_oauth_profile"


def identity(who: str, org: str | None = None) -> dict:
    return {
        "emailAddress": f"{who}@example.com",
        "accountUuid": f"uuid-{who}",
        "organizationUuid": org or f"org-{who}",
        "organizationName": f"Org {who.upper()}",
    }


def login(
    who: str, state: str = "held", ids: str | None = None, stamped: bool = False
) -> str:
    generation, expires = LOGINS[state]
    payload = {
        "accessToken": f"at-{who}-{generation}",
        "refreshToken": f"rt-{who}-{generation}",
        "expiresAt": expires,
    }
    if ids:
        payload |= {"accountUuid": f"uuid-{ids}", "organizationUuid": f"org-{ids}"}
    if stamped:  # as Claude Code writes it; a refresh keeps it
        payload["refreshTokenExpiresAt"] = 5_000_000_000_000 + 100_000 * int(SLOTS[who])
    return json.dumps({"claudeAiOauth": payload})


def profile_of(token: str) -> dict:
    who = token.split("-")[1]
    return {
        "uuid": f"uuid-{who}",
        "email": f"{who}@example.com",
        "organizationUuid": f"org-{who}",
    }


def add_row(data: dict, num: str, who: str, org: str | None = None) -> None:
    row = identity(who, org)
    data["accounts"][num] = {
        "email": row["emailAddress"],
        "uuid": row["accountUuid"],
        "organizationUuid": row["organizationUuid"],
        "organizationName": row["organizationName"],
    }
    data["sequence"].append(int(num))


class Machine:
    def __init__(self):
        s = self.s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._init_sequence_file()
        self.change_roster(lambda data: [
            data.update(activeAccountNumber=1),
            *(add_row(data, num, who) for who, num in SLOTS.items()),
        ])
        for who, num in SLOTS.items():
            email = f"{who}@example.com"
            s._write_account_credentials(num, email, login(who))
            config = json.dumps({"oauthAccount": identity(who)})
            s._write_account_config(num, email, config)
        self.name_in_config("b")

    def name_in_config(self, who: str, org: str | None = None) -> None:
        config = json.dumps({"oauthAccount": identity(who, org)})
        self.s._get_claude_config_path().write_text(config, encoding="utf-8")

    def pin(self, cleared: bool = False) -> None:
        settings = json.dumps({"remoteControl": RECORD})
        (self.s.backup_dir / "settings.json").write_text(settings)
        if cleared:
            (self.s.backup_dir / "pin-cleared").touch()

    def change_roster(self, change) -> None:
        data = self.s._get_sequence_data()
        change(data)
        self.s._write_json(self.s.sequence_file, data)

    def backups(self) -> dict[str, dict]:
        out = {}
        for num, row in self.s._get_sequence_data()["accounts"].items():
            raw = self.s._read_account_credentials(num, row["email"])
            out[num] = json.loads(raw)["claudeAiOauth"] if raw else {}
        return out

    def stored(self) -> tuple:
        rows = self.s._get_sequence_data()["accounts"]
        configs = {
            n: self.s._read_account_config(n, r["email"]) for n, r in rows.items()
        }
        return rows, self.backups(), configs

    def run(self, op: str, live: str) -> str:
        """``op``'s outcome: the slots now holding the live login's refresh
        token, with ``!`` in front when the command refused."""
        self.s._write_credentials(live)
        before = self.stored()
        refused = ""
        try:
            if op == "add":
                self.s.add_account()
            elif op == "add_slot":
                self.s.add_account(slot=4, assume_yes=True)
            else:
                self.s.switch_to(SLOTS[op[-1]])
        except ClaudeSwitchError:
            refused = "!"
            assert self.stored() == before
        token = json.loads(live)["claudeAiOauth"]["refreshToken"]
        holders = "".join(sorted(
            num for num, stored in self.backups().items()
            if stored.get("refreshToken") == token
        ))
        if not holders:
            # In no slot: still live, or set aside. Never lost.
            assert token in (self.s._read_credentials() or "") or any(
                token in self.s._store._read_unclaimed_credential(entry)[0]
                for entry in self.s.list_unclaimed_credentials()
            )
        return refused + holders


@pytest.fixture
def pinned_machine(temp_home, monkeypatch):
    """A machine under the record, A's login live, the server answering."""
    monkeypatch.setattr(LOOKUP, profile_of)
    machine = Machine()
    machine.pin()
    machine.s._write_credentials(login("a"))
    return machine


# (live login, ids on it, its state), server answers, command,
# outcome under the pin, outcome without a standing record.
CELLS = [
    ("a b renewed", False, "switch_c", "", "2"),
    ("a b held", False, "switch_c", "1", "1"),
    ("a - held", False, "switch_b", "1", "1"),
    ("b b renewed", False, "switch_c", "", "2"),
    ("a - renewed", True, "add", "1", "!"),
    ("a - renewed", True, "add_slot", "4", "!"),
    ("a - renewed", False, "add", "!", "2"),
    ("a - held", False, "add", "!1", "12"),
    ("b - renewed", True, "add", "2", "2"),
    ("b b held", True, "add_slot", "4", "4"),
]


@pytest.mark.parametrize("record", ["pinned", "none", "cleared"])
@pytest.mark.parametrize("cell, answers, op, pinned, unpinned", CELLS)
def test_what_a_command_does_with_the_live_login(
    temp_home, monkeypatch, record, cell, answers, op, pinned, unpinned
):
    who, ids, state = cell.split()
    monkeypatch.setattr(LOOKUP, profile_of if answers else lambda token: None)
    machine = Machine()
    if record != "none":
        machine.pin(cleared=record == "cleared")

    outcome = machine.run(op, login(who, state, None if ids == "-" else ids))

    assert outcome == (pinned if record == "pinned" else unpinned)
    if record != "pinned":
        return
    rows, backups, configs = machine.stored()
    for num in rows:
        if rows[num]["email"] != "b@example.com":
            assert backups[num].get("accountUuid") != "uuid-b", num
            assert "b@example.com" not in configs[num], num
    if op.startswith("add") and not outcome.startswith("!"):
        row = rows[outcome]
        assert (row["uuid"], row["organizationName"]) == (
            f"uuid-{who}", f"Org {who.upper()}"
        )


@pytest.mark.parametrize("moves", ["config", "login", "store emptied"])
@pytest.mark.parametrize("slot", [None, 3])
def test_add_refuses_what_changed_after_the_server_named_it(
    pinned_machine, monkeypatch, moves, slot
):
    """The server then goes silent: nothing else can tell a new token is not A's."""
    def name_once(token):
        monkeypatch.setattr(LOOKUP, lambda _: None)
        if moves == "config":
            pinned_machine.name_in_config("c")
        else:
            pinned_machine.s._write_credentials(login("c") if moves == "login" else "")
        return profile_of(token)

    monkeypatch.setattr(LOOKUP, name_once)
    before = pinned_machine.stored()

    with pytest.raises(ClaudeSwitchError):
        pinned_machine.s.add_account(slot=slot, assume_yes=True)

    assert pinned_machine.stored() == before


@pytest.mark.parametrize("missing", ["email", "organizationUuid", "the reply"])
def test_add_refuses_a_login_the_server_does_not_name(
    pinned_machine, monkeypatch, missing
):
    """A reply with no organization block is not a personal account. An
    expired login gets no reply however often it is asked."""
    monkeypatch.setattr(
        LOOKUP,
        lambda token: None
        if missing == "the reply" else {**profile_of(token), missing: None},
    )
    before = pinned_machine.stored()

    with pytest.raises(ClaudeSwitchError, match="pinned account") as refused:
        pinned_machine.s.add_account()

    assert "log in again" in str(refused.value)
    assert "when the server can be reached" in str(refused.value)
    assert "cswap pin" not in str(refused.value)
    assert pinned_machine.stored() == before


def test_add_over_the_pinned_slot_once_the_config_names_the_login(
    pinned_machine, monkeypatch
):
    """Nothing is asked then. The login can still carry the pinned stamp, and
    the add removes the row that says whose it is before it writes."""
    monkeypatch.setattr(LOOKUP, lambda _: None)
    pinned_machine.name_in_config("a")
    pinned_machine.s._write_credentials(login("a", "renewed", "b"))

    pinned_machine.s.add_account(slot=2, assume_yes=True)

    stored = pinned_machine.backups()["2"]
    assert stored["refreshToken"] == "rt-a-2"
    assert "accountUuid" not in stored


def test_one_address_in_two_organizations(pinned_machine, monkeypatch):
    """One person's two organizations share a uuid; only the pinned one's ids
    are the pin's, and the server's organization picks the slot."""
    pinned_machine.change_roster(lambda data: add_row(data, "4", "b", "org-x"))
    monkeypatch.setattr(LOOKUP, lambda t: {**profile_of(t), "organizationUuid": "org-x"})
    sibling = login("b", "renewed", "b").replace("org-b", "org-x")
    pinned_machine.s._write_credentials(sibling)

    pinned_machine.s.add_account()

    stored = pinned_machine.backups()
    assert stored["4"]["refreshToken"] == "rt-b-2"
    assert stored["4"]["organizationUuid"] == "org-x"
    assert stored["2"]["refreshToken"] == "rt-b-1"


@pytest.mark.parametrize("recorded, cell, ids, broken, kept", [
    (1, "a lapsed", "b", "", "rt-a-3"),
    (2, "b lapsed", None, "", "rt-b-3"),
    (2, "a lapsed", None, "", "rt-a-3"),
    (2, "a lapsed", "b", "", "rt-a-3"),
    (1, "b own", None, "", "rt-b-1"),
    (2, "b own", None, "live", "rt-b-2"),
    (2, "b own", None, "live, new process", "rt-b-2"),
    (2, "b own", None, "live, new process, no stamp", "rt-b-1"),
    (2, "a lapsed", None, "another login", "rt-a-3"),
    (2, "b lapsed", None, "told", "rt-b-1"),
    (2, "b lapsed", None, "told copy", "rt-b-3"),
    (2, "b lapsed", None, "told copy backup", "rt-b-2"),
])
def test_what_a_usage_collect_does_with_an_expired_live_login(
    pinned_machine, monkeypatch, recorded, cell, ids, broken, kept
):
    """The config names B whoever is live, so only a login proven B's is renewed
    or replaced: its backup's lineage, or one the server confirmed (``told``).
    Another lineage is copied aside first, and a failed copy keeps it unless the
    renewed login is nowhere. The stamp proves it too, so a new process
    repairs a failed live write. With A recorded, nothing is sent or changed."""
    stamped = broken in ("live, new process", "another login")
    usage = oauth.UsageOutcome(None)
    renewed = oauth.RefreshOutcome(login("b", "renewed", stamped=stamped), None)
    monkeypatch.setattr(oauth, "try_fetch_usage_for_account", Mock(return_value=usage))
    refresh = Mock(return_value=renewed)
    monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", refresh)
    pinned_machine.change_roster(lambda d: d.update(activeAccountNumber=recorded))
    s = pinned_machine.s
    if "backup" in broken:
        s._write_account_credentials("2", "b@example.com", login("b", "own"))
        monkeypatch.setattr(s, "_write_account_credentials", Mock(side_effect=OSError))
    if "copy" in broken:
        monkeypatch.setattr(
            s._store, "_write_unclaimed_credential", Mock(side_effect=OSError))
    if stamped:
        for who, num in SLOTS.items():
            backup = login(who, stamped=True)
            s._write_account_credentials(num, f"{who}@example.com", backup)
    live = login(*cell.split(), ids, stamped)
    s._write_credentials(live)
    roster, backups = s._get_sequence_data(), pinned_machine.backups()
    if "told" in broken:
        fingerprint = oauth.credential_fingerprint(live)
        s._probe_verdicts[s._lineage_key("2", "b@example.com", fingerprint)] = True
    if broken.startswith("live"):
        with monkeypatch.context() as failing:
            failing.setattr(s, "_write_credentials", Mock(side_effect=OSError))
            s._fetch_active_usage("2", "b@example.com", live, "org-b")
        if "new process" in broken:
            s = ClaudeAccountSwitcher()
    s._fetch_active_usage("2", "b@example.com", live, "org-b")

    assert json.loads(s._read_credentials())["claudeAiOauth"]["refreshToken"] == kept
    token = json.loads(live)["claudeAiOauth"]["refreshToken"]
    aside = any(
        token in s._store._read_unclaimed_credential(entry)[0]
        for entry in s.list_unclaimed_credentials()
    )
    assert aside is (broken in ("live", "live, new process", "told"))
    assert s._get_sequence_data() == roster
    if recorded == 1 or (broken in ("", "another login") and kept == token):
        assert pinned_machine.backups() == backups
        refresh.assert_not_called()


def test_a_stamp_on_a_login_is_not_its_identity(pinned_machine, monkeypatch):
    s = pinned_machine.s
    s._write_credentials(login("a", "held", "b"))
    assert s.live_login_account(s._get_current_account()) == ("a@example.com", "org-a")
    monkeypatch.setattr("claude_swap.session.profile_is_quiescent", lambda _: True)
    monkeypatch.setattr("claude_swap.session.read_session_identity", lambda _: {})
    profile = login("a", "renewed", "b")
    monkeypatch.setattr(s, "_session_profile_ahead", lambda *_: profile)

    assert s._adopt_session_credential_locked("1", "a@example.com", "org-a")

    assert "accountUuid" not in pinned_machine.backups()["1"]


@pytest.mark.parametrize("settings, local, expected", [
    ({"remoteControl": RECORD}, None, ("b@example.com", "org-b")),
    ({"remoteControl": RECORD},
     {"remoteControl": {"pinnedEmail": "c@example.com"}},
     ("c@example.com", "org-b")),
    ({"remoteControl": {"pinnedEmail": "b@example.com"}}, None,
     ("b@example.com", "")),
    ({"remoteControl": {"pinnedEmail": 5}}, None, None),
    ("{not json", None, None),
])
def test_the_pin_record(temp_home, settings, local, expected):
    s = ClaudeAccountSwitcher()
    s._setup_directories()
    for name, content in (("settings.json", settings), ("settings.local.json", local)):
        if content is not None:
            text = content if isinstance(content, str) else json.dumps(content)
            (s.backup_dir / name).write_text(text)

    assert pin.pinned_identity(s) == expected


@pytest.mark.parametrize("row, named, ids, stripped", [
    ("gone", "b", "b", True),
    ("no uuid", "b", "b", True),
    ("gone", "a", "a", False),
    ("whole", "b", "a", False),
])
def test_whose_ids_are_the_pinned_ones(temp_home, row, named, ids, stripped):
    """The roster says which uuid is the pinned account's, else the config
    while it names that account. A colleague in its organization keeps theirs."""
    machine = Machine()
    machine.pin()
    if row != "whole":
        machine.change_roster(
            lambda data: data["accounts"].pop("2") if row == "gone"
            else data["accounts"]["2"].update(uuid="")
        )
    machine.name_in_config(named, "org-b")
    colleague = login("a", "renewed", ids).replace("org-a", "org-b")

    machine.s._write_account_credentials("1", "a@example.com", colleague)

    assert ("accountUuid" not in machine.backups()["1"]) is stripped


def test_a_login_without_ids_reads_no_settings(monkeypatch):
    monkeypatch.setattr(pin, "pinned_identity", lambda _: pytest.fail("read"))

    assert pin.without_pinned_ids(None, login("a")) == login("a")
