"""Per-account policy persistence and accessors (switcher.py).

Mirrors the `disabled` machinery exactly: `_policy_from_data` reads from
already-loaded data the way `_disabled_from_data` does, the setters mirror
`set_account_disabled`, and both honour the omit-when-default record
convention so an untouched `sequence.json` stays byte-identical.

Synthetic fixtures only. The real store at the user home is never read or
written; `tests/test_real_store_guard.py` enforces that boundary and a failure
there is a P0 stop.
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_swap.exceptions import AccountNotFoundError, ConfigError, LockError
from claude_swap.locking import FileLock, held_by_current_thread
from claude_swap.models import AccountPolicy, Platform
from claude_swap.switcher import ClaudeAccountSwitcher


class PolicyStoreBase:
    """Shared synthetic-store scaffolding, modelled on `TestDisableEnableAccount`."""

    def _setup(self, temp_home: Path) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        s._init_sequence_file()
        return s

    def _seed(self, s: ClaudeAccountSwitcher, num: int, email: str) -> None:
        """Add a fully switchable slot (credential + config backups present)."""
        s._write_account_credentials(
            str(num),
            email,
            json.dumps({"claudeAiOauth": {
                "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}"}}),
        )
        s._write_account_config(
            str(num),
            email,
            json.dumps({"oauthAccount": {
                "emailAddress": email, "accountUuid": f"uuid-{num}"}}),
        )
        data = s._get_sequence_data() or {
            "activeAccountNumber": None, "lastUpdated": "",
            "sequence": [], "accounts": {},
        }
        data["accounts"][str(num)] = {
            "email": email, "uuid": f"uuid-{num}",
            "organizationUuid": "", "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
            data["sequence"].sort()
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        # Fixture-only: `get_timestamp()` has one-second resolution, so a seed
        # written in the same second as the call under test would make a
        # correct restamp indistinguishable from no restamp at all. Backdating
        # the seed makes the "did it stamp `lastUpdated`?" oracle real.
        data["lastUpdated"] = "2024-01-01T00:00:00Z"
        s._write_json(s.sequence_file, data)

    def _fleet(self, temp_home: Path, count: int = 3) -> ClaudeAccountSwitcher:
        s = self._setup(temp_home)
        for n in range(1, count + 1):
            self._seed(s, n, f"account-{n}@example.test")
        return s

    @staticmethod
    def _record(s: ClaudeAccountSwitcher, num: str) -> dict:
        return (s._get_sequence_data() or {})["accounts"][num]


class TestPolicyFromData(PolicyStoreBase):
    """Reading a policy out of already-loaded sequence data."""

    def test_missing_record_yields_the_default(self, temp_home: Path):
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        assert s._policy_from_data(data, "99") == AccountPolicy()

    def test_record_without_policy_keys_yields_the_default(self, temp_home: Path):
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        assert s._policy_from_data(data, "1") == AccountPolicy()

    def test_reads_threshold(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("1", 85.0)
        data = s._get_sequence_data() or {}
        assert s._policy_from_data(data, "1") == AccountPolicy(threshold=85.0)

    def test_is_a_staticmethod_like_disabled_from_data(self):
        """Mirrors `_disabled_from_data`: no instance state, so it is safe to
        call inside a single-read loop without re-entering the store."""
        assert isinstance(
            ClaudeAccountSwitcher.__dict__["_policy_from_data"], staticmethod
        )

    @pytest.mark.parametrize(
        "garbage", ["garbage", "", None, [], {}, True, float("nan"), float("inf"), 20, 100]
    )
    def test_unreadable_threshold_degrades_to_none_and_does_not_raise(
        self, temp_home: Path, garbage
    ):
        """A corrupt record must degrade, not explode.

        This is the *read* path. The strict validator runs at the *write*
        boundary (`set_account_threshold`); by the time a value is in the file
        it may have been hand-edited, and the engine must keep running on the
        global default rather than crash the auto-switch loop.
        """
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        data["accounts"]["1"]["threshold"] = garbage
        # Written as a hand edit would be: `_write_json` refuses NaN/Infinity
        # (`allow_nan=False`), but a hand-edited file can still carry them.
        s.sequence_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

        reloaded = s._get_sequence_data() or {}
        assert s._policy_from_data(reloaded, "1") == AccountPolicy(threshold=None)

    def test_numeric_string_threshold_is_read(self, temp_home: Path):
        """JSON hand-edited to a string should still be usable, not discarded."""
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        data["accounts"]["1"]["threshold"] = "85"
        s._write_json(s.sequence_file, data)
        reloaded = s._get_sequence_data() or {}
        assert s._policy_from_data(reloaded, "1").threshold == pytest.approx(85.0)


class TestSetAccountThreshold(PolicyStoreBase):
    """The threshold setter, mirroring `set_account_disabled`."""

    def test_writes_the_value_and_stamps_last_updated(self, temp_home: Path):
        s = self._fleet(temp_home)
        before = (s._get_sequence_data() or {})["lastUpdated"]
        s.set_account_threshold("2", 85.0)
        data = s._get_sequence_data() or {}
        assert data["accounts"]["2"]["threshold"] == pytest.approx(85.0)
        assert data["lastUpdated"] != before

    def test_resolves_an_alias_or_email(self, temp_home: Path):
        """Number/email/alias lookup, via `resolve_account` at the store layer."""
        s = self._fleet(temp_home)
        s.set_account_threshold("account-3@example.test", 90.0)
        assert self._record(s, "3")["threshold"] == pytest.approx(90.0)

    def test_unknown_identifier_on_a_migrated_roster_raises_and_writes_nothing(self, temp_home: Path):
        s = self._fleet(temp_home)
        before = s.sequence_file.read_bytes()
        with pytest.raises(AccountNotFoundError):
            s.set_account_threshold("nope@example.test", 85.0)
        assert s.sequence_file.read_bytes() == before, (
            "a failed resolve must leave sequence.json byte-identical"
        )

    def test_unknown_identifier_on_a_pre_org_roster_keeps_only_the_backfill(
        self, temp_home: Path
    ):
        """Resolving the identifier backfills the organisation fields first,
        as any read does, and that write stays when the identifier is then
        rejected. Nothing else in the file changes."""
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        for record in data["accounts"].values():
            record.pop("organizationUuid")
            record.pop("organizationName")
        s._write_json(s.sequence_file, data)

        with pytest.raises(AccountNotFoundError):
            s.set_account_threshold("nope@example.test", 85.0)

        after = s._get_sequence_data() or {}
        for record in after["accounts"].values():
            assert record.pop("organizationUuid") == ""
            assert record.pop("organizationName") == ""
        after.pop("lastUpdated")
        data.pop("lastUpdated")
        assert after == data

    def test_no_managed_accounts_raises_config_error(self, temp_home: Path):
        s = self._setup(temp_home)
        s.sequence_file.unlink()
        with pytest.raises(ConfigError):
            s.set_account_threshold("1", 85.0)

    @pytest.mark.parametrize("bad", [20, 100, "abc", float("nan"), float("inf")])
    def test_invalid_value_raises_and_writes_nothing(self, temp_home: Path, bad):
        """Refused at the store boundary: validation happens before any write.

        Python `assert` and type hints are not runtime validation (`assert` is
        stripped under `python -O`); this setter must call the normalizer.
        """
        s = self._fleet(temp_home)
        before = s.sequence_file.read_bytes()
        with pytest.raises(ValueError):
            s.set_account_threshold("1", bad)
        assert s.sequence_file.read_bytes() == before

    def test_value_is_normalized_to_float(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("1", "85")
        stored = self._record(s, "1")["threshold"]
        assert isinstance(stored, float) and stored == pytest.approx(85.0)

    def test_none_pops_the_key(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("1", 85.0)
        assert "threshold" in self._record(s, "1")
        s.set_account_threshold("1", None)
        assert "threshold" not in self._record(s, "1"), (
            "unset must remove the key, not write null - omit-when-default"
        )

    def test_popping_an_absent_key_is_a_no_op_not_a_keyerror(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("1", None)
        assert "threshold" not in self._record(s, "1")

    def test_overwrite_replaces_rather_than_accumulates(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("1", 85.0)
        s.set_account_threshold("1", 90.0)
        assert self._record(s, "1")["threshold"] == pytest.approx(90.0)


class TestOmitWhenDefault(PolicyStoreBase):
    """An untouched record is unchanged by a write to a different one."""

    def test_untouched_record_is_byte_identical(self, temp_home: Path):
        s = self._fleet(temp_home)
        before = json.loads(s.sequence_file.read_text(encoding="utf-8"))["accounts"]["2"]
        s.set_account_threshold("1", 85.0)
        after = json.loads(s.sequence_file.read_text(encoding="utf-8"))["accounts"]["2"]
        assert after == before

    def test_no_policy_keys_appear_anywhere_in_an_untouched_store(self, temp_home: Path):
        """`sequence.json` stays clean for a fleet that never sets a policy."""
        s = self._fleet(temp_home)
        raw = s.sequence_file.read_text(encoding="utf-8")
        assert "threshold" not in raw

    def test_setting_then_unsetting_restores_the_record_exactly(self, temp_home: Path):
        s = self._fleet(temp_home)
        before = json.loads(s.sequence_file.read_text(encoding="utf-8"))["accounts"]["1"]
        s.set_account_threshold("1", 85.0)
        s.set_account_threshold("1", None)
        after = json.loads(s.sequence_file.read_text(encoding="utf-8"))["accounts"]["1"]
        assert after == before, "round-tripping a policy must leave no residue"


class TestAccountPolicies(PolicyStoreBase):
    """The bulk read the engine uses once per tick."""

    def test_covers_every_slot_in_sequence(self, temp_home: Path):
        s = self._fleet(temp_home, count=3)
        policies = s.account_policies()
        assert set(policies) == {"1", "2", "3"}
        assert all(isinstance(p, AccountPolicy) for p in policies.values())

    def test_reflects_written_values(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("2", 85.0)
        policies = s.account_policies()
        assert policies["1"] == AccountPolicy()
        assert policies["2"] == AccountPolicy(threshold=85.0)

    def test_reads_the_sequence_once(self, temp_home: Path, monkeypatch):
        """Single-read pattern, as `switchable_account_numbers` uses.

        The engine calls this on every tick of the auto-switch loop; one read
        per call is the difference between a poll and a file-system hammer.
        """
        s = self._fleet(temp_home, count=5)
        calls = []
        original = s._get_sequence_data
        monkeypatch.setattr(
            s, "_get_sequence_data", lambda *a, **k: (calls.append(1), original(*a, **k))[1]
        )
        s.account_policies()
        assert len(calls) == 1, f"expected exactly one sequence read, got {len(calls)}"

    def test_empty_store_yields_an_empty_mapping(self, temp_home: Path):
        assert self._setup(temp_home).account_policies() == {}


class TestSnapshotCarriesPolicy(PolicyStoreBase):
    """Every surface that already carries `disabled` also carries policy.

    There are two: the `AccountSnapshot(...)` row `accounts_snapshot` builds
    (the one place in the package that constructs one), and the `--json`
    `account_row(...)` call in `_build_list_payload`. Both already pass
    `disabled=`; both are covered.
    """

    def test_snapshot_row_carries_a_written_policy(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("2", 85.0)
        snapshot = s.accounts_snapshot()
        row = next(a for a in snapshot.accounts if a.number == "2")
        assert row.policy == AccountPolicy(threshold=85.0)

    def test_plain_account_row_carries_the_default(self, temp_home: Path):
        s = self._fleet(temp_home)
        snapshot = s.accounts_snapshot()
        assert next(a for a in snapshot.accounts if a.number == "1").policy == AccountPolicy()

    def test_json_row_omits_policy_when_unset(self, temp_home: Path):
        """Additive-field convention, exactly as `disabled` uses it.

        Existing consumers keying on the base schema must be unaffected, so an
        untouched account's row is byte-identical to today's.
        """
        from claude_swap.json_output import account_row

        row = account_row(1, "a@example.test", "", "", True, None)
        assert "threshold" not in row

    def test_json_row_emits_policy_when_set(self, temp_home: Path):
        from claude_swap.json_output import account_row

        row = account_row(
            1, "a@example.test", "", "", True, None,
            policy=AccountPolicy(threshold=85.0),
        )
        assert row["threshold"] == pytest.approx(85.0)


class TestExportImportIgnorePolicy(PolicyStoreBase):
    """Policy is machine-local, like `disabled`, and does not travel.

    `export_accounts` builds each export entry from an explicit field list
    and adds `alias` deliberately; `disabled` is just as deliberately absent.
    A threshold tuned to one machine's usage pattern is not a property of the
    *account*, so it must not ride along on an export.
    """

    def test_export_omits_policy_keys(self, temp_home: Path):
        from claude_swap.transfer import export_accounts

        s = self._fleet(temp_home)
        s.set_account_threshold("1", 85.0)

        out_file = temp_home / "backup.cswap"
        export_accounts(s, str(out_file))
        envelope = json.loads(out_file.read_text(encoding="utf-8"))

        for entry in envelope["accounts"]:
            assert "threshold" not in entry, f"export leaked a threshold: {entry['email']}"

    def test_import_ignores_foreign_policy_keys(self, temp_home: Path, monkeypatch):
        """A hand-edited or future-version export must not inject policy.

        `_validate_imported_account` copies a fixed field list; anything else
        in the payload is data the importer does not know about and must drop,
        not persist.
        """
        import os
        from unittest.mock import patch as _patch

        from claude_swap.transfer import export_accounts, import_accounts

        s = self._fleet(temp_home, count=2)
        out_file = temp_home / "backup.cswap"
        export_accounts(s, str(out_file))

        envelope = json.loads(out_file.read_text(encoding="utf-8"))
        for entry in envelope["accounts"]:
            entry["threshold"] = 85.0
        out_file.write_text(json.dumps(envelope), encoding="utf-8")

        dst_home = temp_home.parent / "policy-import-dst"
        dst_home.mkdir()
        with _patch("pathlib.Path.home", return_value=dst_home):
            with _patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = ClaudeAccountSwitcher()
                dst.platform = Platform.LINUX
                dst._setup_directories()
                dst._init_sequence_file()
                import_accounts(dst, str(out_file))

                seq = dst._get_sequence_data() or {}
                assert seq["accounts"], "import produced no accounts - fixture is degenerate"
                for num, record in seq["accounts"].items():
                    assert "threshold" not in record, f"import injected a threshold at {num}"
                    assert dst._policy_from_data(seq, num) == AccountPolicy()


class TestPolicySurvivesRenumber(PolicyStoreBase):
    """`swap` and `move` carry policy with the account record.

    This is the decisive argument for storing policy *in the account record*
    rather than in a parallel settings map keyed by slot number: a map keyed by
    slot silently reassigns every policy the moment a user renumbers.
    """

    def test_swap_carries_threshold(self, temp_home: Path):
        s = self._fleet(temp_home, count=3)
        s.set_account_threshold("1", 85.0)

        s.swap_accounts("1", "3")

        assert self._record(s, "3")["threshold"] == pytest.approx(85.0)
        assert "threshold" not in self._record(s, "1"), "policy was left behind on slot 1"

    def test_swap_does_not_invent_policy_on_the_other_slot(self, temp_home: Path):
        s = self._fleet(temp_home, count=3)
        s.set_account_threshold("1", 85.0)
        s.swap_accounts("1", "2")
        assert s.account_policies()["2"] == AccountPolicy(threshold=85.0)
        assert s.account_policies()["1"] == AccountPolicy()

    def test_move_carries_policy(self, temp_home: Path):
        s = self._fleet(temp_home, count=3)
        s.set_account_threshold("2", 90.0)

        s.move_account("2", "5")

        assert self._record(s, "5")["threshold"] == pytest.approx(90.0)
        assert "2" not in (s._get_sequence_data() or {})["accounts"]


class TestCarriedSettings:
    """`_carried_settings` is the one list of what a `--slot` rebuild keeps."""

    def test_copies_only_the_user_set_fields(self):
        record = {
            "email": "a@example.test", "uuid": "u", "organizationUuid": "",
            "organizationName": "", "added": "2024-01-01T00:00:00Z",
            "kind": "api_key",
            "alias": "work", "disabled": True, "threshold": 85.0, "priority": 2,
        }
        assert ClaudeAccountSwitcher._carried_settings(record) == {
            "alias": "work", "disabled": True, "threshold": 85.0, "priority": 2,
        }

    def test_absent_keys_stay_absent(self):
        """The setters pop a cleared setting; a copy must not reintroduce one."""
        assert ClaudeAccountSwitcher._carried_settings({"email": "a@example.test"}) == {}
        assert ClaudeAccountSwitcher._carried_settings({"threshold": None}) == {}
        assert ClaudeAccountSwitcher._carried_settings(None) == {}


class TestPolicySurvivesSlotReadd(PolicyStoreBase):
    """`add --slot N` / `add-token --slot N` on the account already in N (or
    moving it there) rebuild the record wholesale; the user's settings on it
    ride along, the same way #358 made the alias and the disabled flag do.

    Only a same-identity prior record is read. Overwriting a slot with a
    different account ends that slot's lineage and the newcomer starts on the
    global policy.
    """

    @staticmethod
    def _make_live(temp_home: Path, email: str, num: int) -> None:
        """Point the live login at a seeded account."""
        (temp_home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {
                "accessToken": f"sk-live-{num}", "refreshToken": f"rt-live-{num}"}})
        )
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"}
        }))

    def _park_with_policy(self, s: ClaudeAccountSwitcher, num: str) -> None:
        s.set_alias(num, "work")
        s.set_account_disabled(num, True)
        s.set_account_threshold(num, 85.0)
        s.set_account_priority(num, 2)

    def test_every_setter_written_key_is_carried(self, temp_home: Path):
        """Whatever the four setters put on a record is exactly what a rebuild
        keeps, so a new per-account setting cannot be added to one side only."""
        s = self._fleet(temp_home, count=1)
        before = dict(self._record(s, "1"))
        self._park_with_policy(s, "1")
        record = self._record(s, "1")
        written = {k: v for k, v in record.items() if k not in before}
        assert written, "the setters wrote nothing"
        assert ClaudeAccountSwitcher._carried_settings(record) == written

    def test_slot_refresh_keeps_threshold_and_priority(self, temp_home: Path):
        s = self._fleet(temp_home, count=2)
        self._park_with_policy(s, "2")
        self._make_live(temp_home, "account-2@example.test", 2)

        s.add_account(slot=2)

        record = self._record(s, "2")
        assert record["threshold"] == pytest.approx(85.0)
        assert record["priority"] == 2
        assert record["alias"] == "work" and record["disabled"] is True
        assert s.account_policies()["2"] == AccountPolicy(threshold=85.0, priority=2)

    def test_slot_migration_keeps_threshold_and_priority(self, temp_home: Path):
        s = self._fleet(temp_home, count=2)
        self._park_with_policy(s, "2")
        self._make_live(temp_home, "account-2@example.test", 2)

        s.add_account(slot=5)

        assert "2" not in (s._get_sequence_data() or {})["accounts"]
        assert s.account_policies()["5"] == AccountPolicy(threshold=85.0, priority=2)
        assert self._record(s, "5")["alias"] == "work"

    def test_explicit_alias_still_wins_over_the_carried_one(self, temp_home: Path):
        s = self._fleet(temp_home, count=2)
        self._park_with_policy(s, "2")
        self._make_live(temp_home, "account-2@example.test", 2)

        s.add_account(slot=2, alias="renamed")

        record = self._record(s, "2")
        assert record["alias"] == "renamed"
        assert record["threshold"] == pytest.approx(85.0)

    def test_displacing_a_different_account_does_not_inherit_policy(
        self, temp_home: Path,
    ):
        s = self._fleet(temp_home, count=2)
        self._park_with_policy(s, "2")
        self._make_live(temp_home, "account-1@example.test", 1)

        s.add_account(slot=2, assume_yes=True)

        record = self._record(s, "2")
        assert record["email"] == "account-1@example.test"
        assert not (set(record) & set(ClaudeAccountSwitcher.USER_ACCOUNT_SETTINGS))
        assert s.account_policies()["2"] == AccountPolicy()

    def test_token_slot_refresh_keeps_threshold_and_priority(self, temp_home: Path):
        s = self._setup(temp_home)
        s.add_account_from_token("token-v1", slot=3)
        self._park_with_policy(s, "3")

        s.add_account_from_token("token-v2", slot=3)

        assert s.account_policies()["3"] == AccountPolicy(threshold=85.0, priority=2)
        record = self._record(s, "3")
        assert record["alias"] == "work" and record["disabled"] is True

    def test_token_slot_migration_keeps_threshold_and_priority(self, temp_home: Path):
        s = self._setup(temp_home)
        s.add_account_from_token("token-v1", slot=3)
        email = self._record(s, "3")["email"]
        self._park_with_policy(s, "3")

        s.add_account_from_token("token-v1", email, slot=6)

        assert "3" not in (s._get_sequence_data() or {})["accounts"]
        assert s.account_policies()["6"] == AccountPolicy(threshold=85.0, priority=2)

    def test_token_displacement_does_not_inherit_policy(self, temp_home: Path):
        s = self._setup(temp_home)
        s.add_account_from_token("token-v1", "old@example.test", slot=4)
        self._park_with_policy(s, "4")

        s.add_account_from_token("token-v2", "new@example.test", slot=4, assume_yes=True)

        record = self._record(s, "4")
        assert record["email"] == "new@example.test"
        assert not (set(record) & set(ClaudeAccountSwitcher.USER_ACCOUNT_SETTINGS))


class TestTheJsonListPayloadCarriesPolicy(PolicyStoreBase):
    """The `--json` half of `TestSnapshotCarriesPolicy`, asserted at the caller
    instead of the helper.

    `TestSnapshotCarriesPolicy::test_json_row_emits_policy_when_set` passes
    `policy=` to `account_row()` by hand. That proves the *helper* honours the
    argument; it says nothing about whether the one production caller actually
    supplies it. Validation reproduced the gap: deleting
    `policy=self._policy_from_data(...)` from `_build_list_payload` left the
    entire suite green while the real `--list --json` output silently lost
    both fields.

    So this drives `list_accounts(json_output=True)` - the actual runtime entry
    point - and asserts on the row it returns.

    `fetch=set()` is load-bearing, not decoration. The CLI default `fetch=None`
    means "every stale account is eligible" (`_collect_usage_entries`), so an
    unqualified call here would issue real usage-endpoint requests with the
    fixture's synthetic tokens - slow, flaky, and a charge against a shared
    budget. An empty set satisfies `fetch is None or num in fetch` for nobody
    (the candidate filter in `_collect_usage_entries`), so nothing is
    collected and this stays a pure payload-assembly oracle.
    """

    @staticmethod
    def _payload(s: ClaudeAccountSwitcher) -> dict:
        """`--list --json`, offline. See the class docstring on `fetch`."""
        return s.list_accounts(json_output=True, fetch=set())

    def _policy_fleet(self, temp_home: Path) -> ClaudeAccountSwitcher:
        s = self._fleet(temp_home)
        s.set_account_threshold("2", 85.0)
        return s

    @staticmethod
    def _row(payload: dict, num: int) -> dict:
        return next(r for r in payload["accounts"] if r["number"] == num)

    def test_the_policied_row_carries_both_fields(self, temp_home: Path):
        payload = self._payload(self._policy_fleet(temp_home))
        row = self._row(payload, 2)
        assert row["threshold"] == pytest.approx(85.0)

    def test_a_threshold_only_account_carries_only_the_threshold(self, temp_home: Path):
        s = self._fleet(temp_home)
        s.set_account_threshold("1", 60.0)
        row = self._row(self._payload(s), 1)
        assert row["threshold"] == pytest.approx(60.0)

    def test_an_untouched_row_in_a_policied_fleet_stays_bare(self, temp_home: Path):
        """The negative half, and the one that makes the pair discriminating.

        A caller that hard-coded a policy instead of reading each account's own
        would pass every positive above and fail here.
        """
        row = self._row(self._payload(self._policy_fleet(temp_home)), 1)
        assert "threshold" not in row

    def test_a_fleet_with_no_policy_emits_rows_identical_to_before(self, temp_home: Path):
        """The omit-when-default contract at the caller, not the helper."""
        payload = self._payload(self._fleet(temp_home))
        for row in payload["accounts"]:
            assert "threshold" not in row


def _set_priority(s: ClaudeAccountSwitcher) -> None:
    s.set_account_priority("2", 3)


def _set_threshold(s: ClaudeAccountSwitcher) -> None:
    s.set_account_threshold("2", 85.0)


def _disable(s: ClaudeAccountSwitcher) -> None:
    s.set_account_disabled("2", True)


def _set_alias(s: ClaudeAccountSwitcher) -> None:
    s.set_alias("2", "work")


def _unset_alias(s: ClaudeAccountSwitcher) -> None:
    s.unset_alias("2")


class TestPolicyWritesHoldTheAccountLock(PolicyStoreBase):
    """Every policy setter rewrites the whole `sequence.json`, so it must hold
    the account lock a switch holds while it rewrites the same file.

    The lock here is a real `FileLock` on `switcher.lock_file`, held by the
    test the way `_perform_switch` holds it: read the file, change
    `activeAccountNumber`, write it back. The setter runs in a thread while
    the lock is held, and the test waits until that thread reaches the
    contested point: its attempt to take the lock, or, without the lock, its
    write. Without the lock the setter has written by then, and the switch's
    write drops the new setting; with it, the setter waits and writes on top
    of the switch.
    """

    @staticmethod
    def _signal_contested_point(
        monkeypatch: pytest.MonkeyPatch,
        s: ClaudeAccountSwitcher,
        worker: threading.Thread,
        reached: threading.Event,
        go: threading.Event | None = None,
    ) -> None:
        """Set ``reached`` when ``worker`` tries to take ``s.lock_file`` or
        has written ``sequence.json``. With ``go``, the worker signals before
        its write and holds the write until ``go``, so a write that read before
        the lock holder lands after the holder has written."""
        acquire = FileLock.acquire

        def watched_acquire(lock: FileLock, timeout: float | None = None) -> bool:
            if threading.current_thread() is worker and lock.lock_path == s.lock_file:
                reached.set()
            return acquire(lock, timeout)

        write = s._write_json

        def watched_write(path, data) -> None:
            ours = threading.current_thread() is worker and path == s.sequence_file
            if ours and go is not None:
                reached.set()
                assert go.wait(timeout=10)
            write(path, data)
            if ours:
                reached.set()

        monkeypatch.setattr(FileLock, "acquire", watched_acquire)
        monkeypatch.setattr(s, "_write_json", watched_write)

    @pytest.mark.parametrize(
        ("setter", "applied"),
        [
            (_set_priority, lambda r: r.get("priority") == 3),
            (_set_threshold, lambda r: r.get("threshold") == 85.0),
            (_disable, lambda r: r.get("disabled") is True),
            (_set_alias, lambda r: r.get("alias") == "work"),
            (_unset_alias, lambda r: "alias" not in r),
        ],
        ids=["priority", "threshold", "disable", "alias", "unalias"],
    )
    def test_a_switch_and_a_policy_write_both_survive(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch, setter, applied
    ):
        s = self._fleet(temp_home)
        s.set_alias("2", "old")
        errors: list[BaseException] = []

        def run() -> None:
            try:
                setter(s)
            except BaseException as e:  # surfaced on the main thread below
                errors.append(e)

        worker = threading.Thread(target=run)
        reached = threading.Event()
        self._signal_contested_point(monkeypatch, s, worker, reached)
        with FileLock(s.lock_file):
            data = s._get_sequence_data() or {}
            worker.start()
            assert reached.wait(timeout=10)
            data["activeAccountNumber"] = 2
            s._write_json(s.sequence_file, data)
        worker.join(timeout=10)

        assert not worker.is_alive()
        assert errors == []
        after = s._get_sequence_data() or {}
        assert after["activeAccountNumber"] == 2
        assert applied(after["accounts"]["2"])

    def test_an_unlocked_org_field_migration_keeps_a_locked_policy_write(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """`cswap list` backfills org fields on a pre-org roster. A migration
        that read the roster before `cswap priority` wrote a tier under the
        lock must not write that stale copy back afterwards."""
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        for record in data["accounts"].values():
            record.pop("organizationUuid")
        s._write_json(s.sequence_file, data)
        errors: list[BaseException] = []

        def run() -> None:
            try:
                s._get_sequence_data_migrated()
            except BaseException as e:  # surfaced on the main thread below
                errors.append(e)

        worker = threading.Thread(target=run)
        reached = threading.Event()
        go = threading.Event()
        self._signal_contested_point(monkeypatch, s, worker, reached, go)
        with FileLock(s.lock_file):
            worker.start()
            assert reached.wait(timeout=10)
            data = s._get_sequence_data() or {}
            data["accounts"]["2"]["priority"] = 3
            s._write_json(s.sequence_file, data)
        go.set()
        worker.join(timeout=10)

        assert not worker.is_alive()
        assert errors == []
        record = self._record(s, "2")
        assert record.get("priority") == 3
        assert "organizationUuid" in record

    @pytest.mark.parametrize(
        ("before", "noop"),
        [
            (lambda s: s.set_account_threshold("2", 85.0),
             lambda s: s.set_account_threshold("2", 85.0)),
            (lambda s: None, lambda s: s.set_account_threshold("2", None)),
            (lambda s: s.set_account_disabled("2", True),
             lambda s: s.set_account_disabled("2", True)),
            (lambda s: None, lambda s: s.set_account_disabled("2", False)),
        ],
        ids=["same-threshold", "clear-absent-threshold", "already-disabled",
             "already-enabled"],
    )
    def test_an_unchanged_setting_prints_after_releasing_the_lock(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch, before, noop
    ):
        """A print can block on a stalled terminal, and a switch waiting on
        the lock would time out behind it."""
        s = self._fleet(temp_home)
        before(s)
        held_while_printing: list[bool] = []
        monkeypatch.setattr(
            "builtins.print",
            lambda *a, **k: held_while_printing.append(
                held_by_current_thread(s.lock_file)
            ),
        )

        noop(s)

        assert held_while_printing == [False]

    def test_the_org_field_migration_inside_the_lock_does_not_deadlock(
        self, temp_home: Path
    ):
        """Resolving the identifier backfills org fields and writes
        `sequence.json` while the setter holds the lock. FileLock is not
        reentrant, so a migration that took the lock itself would time out
        here with a LockError."""
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        for record in data["accounts"].values():
            record.pop("organizationUuid")
        s._write_json(s.sequence_file, data)

        s.set_account_priority("2", 3)

        record = self._record(s, "2")
        assert record["priority"] == 3
        assert "organizationUuid" in record

    @staticmethod
    @contextlib.contextmanager
    def _lock_held_elsewhere(
        monkeypatch: pytest.MonkeyPatch, s: ClaudeAccountSwitcher
    ) -> Iterator[None]:
        """Another thread holds the account lock, as `cswap auto` does through
        a token refresh, and every FileLock gives up after 0.2 s instead of 10."""
        init = FileLock.__init__
        monkeypatch.setattr(
            FileLock, "__init__",
            lambda lock, path, timeout=10.0: init(lock, path, timeout=0.2),
        )
        taken, done = threading.Event(), threading.Event()

        def hold() -> None:
            with FileLock(s.lock_file):
                taken.set()
                done.wait(timeout=10)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert taken.wait(timeout=10)
            yield
        finally:
            done.set()
            holder.join(timeout=10)

    _ADDS = pytest.mark.parametrize(
        "add",
        [
            lambda s, home: s.add_account_from_token(
                "token-new", "new@example.test", slot=4
            ),
            lambda s, home: (
                TestPolicySurvivesSlotReadd._make_live(home, "new@example.test", 4),
                s.add_account(slot=4),
            ),
        ],
        ids=["add-token", "add"],
    )

    @_ADDS
    def test_an_add_with_nothing_to_migrate_does_not_wait_for_the_lock(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch, add
    ):
        """`cswap add` and `add-token` run the org-field migration first. On a
        roster that has nothing to migrate it writes nothing, so it must not
        wait out a lock held through a token refresh, or fail behind one."""
        s = self._fleet(temp_home)
        with self._lock_held_elsewhere(monkeypatch, s):
            add(s, temp_home)
        assert self._record(s, "4")["email"] == "new@example.test"

    @_ADDS
    def test_an_add_on_a_pre_org_roster_still_migrates_under_the_lock(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch, add
    ):
        """The other half: a migration that writes still waits for the lock."""
        s = self._fleet(temp_home)
        data = s._get_sequence_data() or {}
        for record in data["accounts"].values():
            record.pop("organizationUuid")
        s._write_json(s.sequence_file, data)
        with self._lock_held_elsewhere(monkeypatch, s), pytest.raises(LockError):
            add(s, temp_home)
        assert "organizationUuid" not in self._record(s, "1")
