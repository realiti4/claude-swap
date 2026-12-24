"""The pin record: the Claude config names a pinned account (B) while the
live login may be another account's.

Slot 1 is A (recorded active), slot 2 is B (pinned, named by the config),
slot 3 is C. The live login is A's or B's, carries no account ids, its own,
or B's (Claude Code stamps the config's account on whatever is live), and is
the one its slot holds, a renewal of it, or a new sign-in.
"""

from __future__ import annotations

import base64
import json
from itertools import product
from pathlib import Path

import pytest

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.switcher import ClaudeAccountSwitcher

SLOTS = {"a": "1", "b": "2", "c": "3"}
FAR = 99_999_999_000_000
# (refresh token generation, access expiry, refresh-token expiry) per state.
LOGINS = {
    "held": (1, FAR, FAR),
    "renewed": (2, FAR + 1_000, FAR + 100),
    "new": (9, FAR + 1_000, FAR + 864_000_000),
}
CELLS = [
    (live, ids, state, answers)
    for live, ids, state, answers in product(
        "ab", ("none", "own", "pin"), LOGINS, (False, True)
    )
    # B's own ids and B's stamp are the same bytes.
    if not (live == "b" and ids == "pin")
]
OPS = ("switch_c", "switch_b", "add", "add_slot")


def identity(who: str, org: str | None = None) -> dict:
    return {
        "emailAddress": f"{who}@example.com",
        "accountUuid": f"uuid-{who}",
        "organizationUuid": org or f"org-{who}",
        "organizationName": f"Org {who.upper()}",
    }


def login(who: str, state: str = "held", ids: str | None = None) -> str:
    generation, expires, refresh_expires = LOGINS[state]
    oauth = {
        "accessToken": f"at-{who}-{generation}",
        "refreshToken": f"rt-{who}-{generation}",
        "expiresAt": expires,
        "refreshTokenExpiresAt": refresh_expires,
    }
    if ids:
        oauth["accountUuid"] = f"uuid-{ids}"
        oauth["organizationUuid"] = f"org-{ids}"
    return json.dumps({"claudeAiOauth": oauth})


def profile_of(token: str) -> dict:
    who = token.split("-")[1]
    return {
        "uuid": f"uuid-{who}",
        "email": f"{who}@example.com",
        "organizationUuid": f"org-{who}",
    }


class Machine:
    def __init__(self, *, backup_ids: bool = False):
        s = self.s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._init_sequence_file()
        data = s._get_sequence_data()
        for who, num in SLOTS.items():
            row = identity(who)
            data["accounts"][num] = {
                "email": row["emailAddress"],
                "uuid": row["accountUuid"],
                "organizationUuid": row["organizationUuid"],
                "organizationName": row["organizationName"],
                "added": "2026-01-01T00:00:00Z",
            }
        data["sequence"] = [1, 2, 3]
        data["activeAccountNumber"] = 1
        s._write_json(s.sequence_file, data)
        for who, num in SLOTS.items():
            email = f"{who}@example.com"
            s._write_account_credentials(
                num, email, login(who, ids=who if backup_ids else None),
                attributed=True,
            )
            s._write_account_config(
                num, email, json.dumps({"oauthAccount": identity(who)})
            )
        self.name_in_config("b")

    def name_in_config(self, who: str, org: str | None = None) -> None:
        self.s._get_claude_config_path().write_text(
            json.dumps({"oauthAccount": identity(who, org)}), encoding="utf-8"
        )

    def pin(self, cleared: bool = False) -> None:
        (self.s.backup_dir / "settings.json").write_text(json.dumps({
            "remoteControl": {
                "pinnedEmail": "b@example.com",
                "pinnedOrganizationUuid": "org-b",
            },
        }))
        if cleared:
            (self.s.backup_dir / "pin-cleared").touch()

    def backups(self) -> dict[str, dict]:
        out = {}
        for num, row in self.s._get_sequence_data()["accounts"].items():
            raw = self.s._read_account_credentials(num, row["email"])
            out[num] = json.loads(raw)["claudeAiOauth"] if raw else {}
        return out

    def stored(self) -> tuple:
        rows = self.s._get_sequence_data()["accounts"]
        return (
            rows,
            self.backups(),
            {n: self.s._read_account_config(n, r["email"]) for n, r in rows.items()},
        )

    def run(self, op: str, live: str) -> str:
        """``op``'s outcome: the slots now holding the live login's refresh
        token, with ``!`` in front when the command refused."""
        self.s._write_credentials(live)
        before = self.stored()
        self.error = ""
        refused = ""
        try:
            if op == "switch_c":
                self.s.switch_to("3")
            elif op == "switch_b":
                self.s.switch_to("2")
            elif op == "add":
                self.s.add_account()
            else:
                self.s.add_account(slot=4, assume_yes=True)
        except ClaudeSwitchError as e:
            refused, self.error = "!", str(e)
            assert self.stored() == before
        token = json.loads(live)["claudeAiOauth"]["refreshToken"]
        holders = "".join(sorted(
            num for num, oauth in self.backups().items()
            if oauth.get("refreshToken") == token
        ))
        if not holders:
            # In no slot: still live, or set aside. Never lost.
            kept = [self.s._read_credentials() or ""] + [
                p.read_text(errors="replace")
                for p in self.s.backup_dir.rglob("*") if p.is_file()
            ]
            assert any(token in text or _decoded_has(text, token) for text in kept)
        return refused + holders


def _decoded_has(text: str, token: str) -> bool:
    try:
        return token.encode() in base64.b64decode(text)
    except ValueError:
        return False


@pytest.fixture
def server(monkeypatch):
    """``server(answers)``: whether the profile lookup resolves a token."""
    def use(answers: bool) -> None:
        monkeypatch.setattr(
            "claude_swap.oauth.fetch_oauth_profile",
            profile_of if answers else (lambda token: None),
        )
    return use


# What each command does with no pin record. One line per (live login, its ids,
# its state): "switch_c switch_b add add_slot", server silent | answering.
NO_PIN = """
a none held    | 1 1 12 14 | 1 1 !1 !1
a none renewed | - - 2 4   | 1 1 ! !
a none new     | - - 2 4   | 1 1 ! !
a own  held    | 1 1 12 14 | 1 1 !1 !1
a own  renewed | 1 1 2 4   | 1 1 ! !
a own  new     | 1 1 2 4   | 1 1 ! !
a pin  held    | 1 1 12 14 | 1 1 !1 !1
a pin  renewed | 2 - 2 4   | 1 1 ! !
a pin  new     | 2 - 2 4   | 1 1 ! !
b none held    | 2 2 2 4   | 2 2 2 4
b none renewed | - - 2 4   | 2 2 2 4
b none new     | - - 2 4   | 2 2 2 4
b own  held    | 2 2 2 4   | 2 2 2 4
b own  renewed | 2 - 2 4   | 2 2 2 4
b own  new     | 2 - 2 4   | 2 2 2 4
"""
TABLE = {
    tuple(key.split()): [column.split() for column in columns]
    for key, *columns in (line.split("|") for line in NO_PIN.split("\n") if line)
}


def unpinned(live, ids, state, answers, op) -> str:
    return TABLE[live, ids, state][answers][OPS.index(op)].replace("-", "")


def pinned(live, ids, state, answers, op) -> str:
    """What each command owes under the pin record."""
    own = SLOTS[live]
    if op.startswith("switch"):
        # B's ids say nothing under the pin, on B's own login too, so they
        # count as none. With the server silent, a renewed or new login then
        # reaches no slot.
        ids = "none" if ids == "pin" or (live, ids) == ("b", "own") else ids
        return unpinned(live, ids, state, answers, op)
    if not answers:
        return "!" + (own if state == "held" else "")
    return own if op == "add" else "4"


def play(cell, op, server, record: str) -> Machine:
    live, ids, state, answers = cell
    server(answers)
    machine = Machine(backup_ids=ids == "own")
    if record != "none":
        machine.pin(cleared=record == "cleared")
    stamp = {"none": None, "own": live, "pin": "b"}[ids]
    machine.outcome = machine.run(op, login(live, state, stamp))
    return machine


def cell_id(cell) -> str:
    live, ids, state, answers = cell
    return f"{live}-{ids}-{state}-{'answers' if answers else 'silent'}"


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("cell", CELLS, ids=cell_id)
def test_pinned_login_is_filed_under_its_own_account(temp_home, server, cell, op):
    machine = play(cell, op, server, "pinned")

    assert machine.outcome == pinned(*cell, op)
    rows = machine.s._get_sequence_data()["accounts"]
    backups = machine.backups()
    for num, row in rows.items():
        if row["email"] == "b@example.com":
            continue
        assert backups[num].get("accountUuid") != "uuid-b", num
        stored = machine.s._read_account_config(num, row["email"])
        assert "b@example.com" not in stored, num
    if op.startswith("add") and machine.error:
        assert "pinned account" in machine.error
        assert "cswap pin" not in machine.error


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("cell", CELLS, ids=cell_id)
@pytest.mark.parametrize("record", ["none", "cleared"])
def test_without_a_standing_record_nothing_changes(temp_home, server, record, cell, op):
    assert play(cell, op, server, record).outcome == unpinned(*cell, op)


@pytest.fixture
def pinned_machine(temp_home, server):
    """A machine under the record, A's login live, the server answering."""
    server(True)
    machine = Machine()
    machine.pin()
    machine.s._write_credentials(login("a"))
    return machine


@pytest.mark.parametrize("slot", [None, 4])
def test_add_refuses_a_config_that_moves_during_the_lookup(
    pinned_machine, monkeypatch, slot
):
    def sign_in_meanwhile(token):
        pinned_machine.name_in_config("c")
        return profile_of(token)

    monkeypatch.setattr("claude_swap.oauth.fetch_oauth_profile", sign_in_meanwhile)
    before = pinned_machine.stored()

    with pytest.raises(ClaudeSwitchError, match="changed"):
        pinned_machine.s.add_account(slot=slot)

    assert pinned_machine.stored() == before


def test_add_refuses_a_credential_that_is_not_the_one_the_server_named(
    pinned_machine, monkeypatch
):
    """The login changes right after the server names it, and the server then
    goes silent, so nothing else could tell the new token is not A's."""
    def name_once(token):
        monkeypatch.setattr("claude_swap.oauth.fetch_oauth_profile", lambda _: None)
        pinned_machine.s._write_credentials(login("c", "new"))
        return profile_of(token)

    monkeypatch.setattr("claude_swap.oauth.fetch_oauth_profile", name_once)
    before = pinned_machine.stored()

    with pytest.raises(ClaudeSwitchError):
        pinned_machine.s.add_account()

    assert pinned_machine.stored() == before


def test_add_over_the_pinned_slot_stores_none_of_its_ids(pinned_machine):
    """The add removes the pinned row before it writes, and the stamp must
    still go."""
    pinned_machine.s._write_credentials(login("a", "new", "b"))

    pinned_machine.s.add_account(slot=2, assume_yes=True)

    stored = pinned_machine.backups()["2"]
    assert stored["refreshToken"] == "rt-a-9"
    assert "accountUuid" not in stored


@pytest.mark.parametrize("slot", ["1", "4"])
def test_add_under_the_pin_keeps_the_organization_name(pinned_machine, slot):
    pinned_machine.s.add_account(slot=int(slot), assume_yes=True)

    row = pinned_machine.s._get_sequence_data()["accounts"][slot]
    assert (row["uuid"], row["organizationUuid"], row["organizationName"]) == (
        "uuid-a", "org-a", "Org A"
    )


def test_one_address_in_two_organizations(pinned_machine, monkeypatch):
    """One person's two organizations share a uuid; only the pinned one's ids
    are the pin's, and the server's organization picks the slot."""
    s = pinned_machine.s
    data = s._get_sequence_data()
    data["accounts"]["4"] = {
        "email": "b@example.com", "uuid": "uuid-b", "organizationUuid": "org-x",
        "organizationName": "Org X", "added": "2026-01-01T00:00:00Z",
    }
    data["sequence"].append(4)
    s._write_json(s.sequence_file, data)
    sibling = json.loads(login("b", "new", "b"))
    sibling["claudeAiOauth"]["organizationUuid"] = "org-x"
    monkeypatch.setattr(
        "claude_swap.oauth.fetch_oauth_profile",
        lambda token: {**profile_of(token), "organizationUuid": "org-x"},
    )
    s._write_credentials(json.dumps(sibling))

    s.add_account()

    stored = pinned_machine.backups()
    assert stored["4"]["refreshToken"] == "rt-b-9"
    assert stored["4"]["organizationUuid"] == "org-x"
    assert stored["2"]["refreshToken"] == "rt-b-1"


@pytest.mark.parametrize("record", ["none", "pinned"])
def test_a_session_profile_adopted_into_its_backup(temp_home, monkeypatch, record):
    machine = Machine()
    if record == "pinned":
        machine.pin()
    monkeypatch.setattr("claude_swap.session.profile_is_quiescent", lambda _: True)
    monkeypatch.setattr("claude_swap.session.read_session_identity", lambda _: {})
    monkeypatch.setattr(
        machine.s, "_session_profile_ahead",
        lambda *_: login("a", "renewed", "b"),
    )

    assert machine.s._adopt_session_credential_locked("1", "a@example.com", "org-a")

    assert machine.backups()["1"].get("accountUuid") == (
        None if record == "pinned" else "uuid-b"
    )


RECORD = {"pinnedEmail": "b@example.com", "pinnedOrganizationUuid": "org-b"}
PAIR = ("b@example.com", "org-b")


@pytest.mark.parametrize(
    "settings, local, expected",
    [
        ({"remoteControl": RECORD}, None, PAIR),
        (None, {"remoteControl": RECORD}, PAIR),
        (
            {"remoteControl": RECORD},
            {"remoteControl": {"pinnedEmail": "c@example.com"}},
            ("c@example.com", "org-b"),
        ),
        ({"remoteControl": RECORD}, {"remoteControl": {"pinnedEmail": None}}, None),
        ({"remoteControl": RECORD}, "{not json", PAIR),
        ({"remoteControl": {"pinnedEmail": "b@example.com"}}, None, ("b@example.com", "")),
        ("{not json", None, None),
        ({"remoteControl": {"pinnedEmail": 5}}, None, None),
        ({"remoteControl": "b@example.com"}, None, None),
        (None, None, None),
    ],
)
def test_the_pin_record(temp_home, settings, local, expected):
    from claude_swap import pin

    s = ClaudeAccountSwitcher()
    s._setup_directories()
    for name, content in (("settings.json", settings), ("settings.local.json", local)):
        if content is not None:
            text = content if isinstance(content, str) else json.dumps(content)
            (s.backup_dir / name).write_text(text)

    assert pin.pinned_identity(s) == expected


@pytest.mark.parametrize("missing", ["email", "organizationUuid"])
@pytest.mark.parametrize("slot", [None, 4])
def test_add_refuses_a_profile_that_does_not_name_the_account(
    pinned_machine, monkeypatch, slot, missing
):
    """A reply with no organization block is not a personal account."""
    monkeypatch.setattr(
        "claude_swap.oauth.fetch_oauth_profile",
        lambda token: {**profile_of(token), missing: None},
    )
    before = pinned_machine.stored()

    with pytest.raises(ClaudeSwitchError, match="pinned account"):
        pinned_machine.s.add_account(slot=slot, assume_yes=True)

    assert pinned_machine.stored() == before


@pytest.mark.parametrize(
    "live",
    [
        login("a"),
        json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": ""}}),
    ],
    ids=["unanswered", "wiped"],
)
def test_add_refusal_names_both_ways_out(pinned_machine, server, live):
    """An expired or wiped login gets no answer however often it is asked."""
    server(False)
    pinned_machine.s._write_credentials(live)

    with pytest.raises(ClaudeSwitchError) as refused:
        pinned_machine.s.add_account()

    assert "log in again" in str(refused.value)
    assert "when the server can be reached" in str(refused.value)


@pytest.mark.parametrize("slot", [None, 4])
def test_add_refuses_a_changed_login_when_the_store_cannot_be_read_again(
    pinned_machine, monkeypatch, slot
):
    """What the server was asked about must be what gets stored."""
    def name_once(token):
        monkeypatch.setattr("claude_swap.oauth.fetch_oauth_profile", lambda _: None)
        pinned_machine.s._write_credentials(login("c", "new"))
        return profile_of(token)

    read = pinned_machine.s._read_capture_credentials
    reads = []

    def readable_twice():
        reads.append(None)
        if len(reads) > 2:
            raise OSError("the store cannot be read")
        return read()

    monkeypatch.setattr("claude_swap.oauth.fetch_oauth_profile", name_once)
    monkeypatch.setattr(pinned_machine.s, "_read_capture_credentials", readable_twice)
    before = pinned_machine.stored()

    with pytest.raises(ClaudeSwitchError, match="rotated"):
        pinned_machine.s.add_account(slot=slot, assume_yes=True)

    assert pinned_machine.stored() == before


@pytest.mark.parametrize("row", ["gone", "without a uuid"])
@pytest.mark.parametrize(
    "named, stripped",
    [(("b", None), True), (("a", None), False), (("b", "org-x"), False)],
    ids=["pinned", "another account", "another organization"],
)
def test_the_config_names_the_pinned_uuid_when_the_roster_cannot(
    temp_home, row, named, stripped
):
    machine = Machine()
    machine.pin()
    data = machine.s._get_sequence_data()
    if row == "gone":
        del data["accounts"]["2"]
        data["sequence"] = [1, 3]
    else:
        data["accounts"]["2"]["uuid"] = ""
    machine.s._write_json(machine.s.sequence_file, data)
    machine.name_in_config(*named)

    machine.s._write_account_credentials(
        "1", "a@example.com", login("a", "new", "b"), attributed=True
    )

    assert machine.backups()["1"].get("accountUuid") == (
        None if stripped else "uuid-b"
    )


def test_an_add_after_the_pinned_slot_is_taken_stores_none_of_its_ids(
    pinned_machine,
):
    pinned_machine.s.add_account(slot=2, assume_yes=True)
    pinned_machine.s._write_credentials(login("a", "new", "b"))

    pinned_machine.s.add_account()

    stored = pinned_machine.backups()["2"]
    assert stored["refreshToken"] == "rt-a-9"
    assert "accountUuid" not in stored


def test_a_login_without_ids_reads_no_settings(temp_home, monkeypatch):
    from claude_swap import pin

    machine = Machine()
    machine.pin()
    monkeypatch.setattr(
        "claude_swap.pin.pinned_identity",
        lambda _: pytest.fail("the settings were read"),
    )

    assert pin.without_pinned_ids(machine.s, login("a")) == login("a")


@pytest.mark.parametrize("stamps", [True, False], ids=["stamped", "no stamps"])
def test_the_active_pinned_slots_renewed_login_on_a_switch_away(
    temp_home, server, stamps
):
    """B's own ids count as none under the pin, so only the refresh token's
    expiry can say this renewal is slot 2's. Without it the login is set
    aside (``Machine.run`` fails if it is lost)."""
    server(False)
    machine = Machine(backup_ids=True)
    machine.pin()
    s = machine.s
    data = s._get_sequence_data()
    data["activeAccountNumber"] = 2
    s._write_json(s.sequence_file, data)

    def with_stamp(credentials: str, days: int) -> str:
        payload = json.loads(credentials)
        if stamps:
            payload["claudeAiOauth"]["refreshTokenExpiresAt"] += days * 86_400_000
        else:
            del payload["claudeAiOauth"]["refreshTokenExpiresAt"]
        return json.dumps(payload)

    for days, (who, num) in enumerate(SLOTS.items()):
        s._write_account_credentials(
            num, f"{who}@example.com", with_stamp(login(who, ids=who), days),
            attributed=True,
        )

    outcome = machine.run("switch_c", with_stamp(login("b", "renewed", "b"), 1))

    assert outcome == ("2" if stamps else "")
