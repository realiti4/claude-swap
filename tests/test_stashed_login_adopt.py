"""A foreign login parked while its own slot was still healthy.

``_adopt_into_dead_slot`` decides at STASH time, and a live slot takes only a
credential dated later than its own; the rest is refused, because a live
slot's own refresh token must not be overwritten. Without a second look at
the stash, when that slot's token dies hours later the login sitting in the
stash is never reached and the slot asks for a re-login it does not need.

Measured on a real machine: the login was stashed as ``foreign`` five minutes
after the slot's last good fetch, and the ``invalid_grant`` strike landed most
of a day later -- all of it time in which the remedy was already on disk.
"""

import json
import time
from contextlib import contextmanager

import pytest

from claude_swap import oauth
from claude_swap import switcher as switcher_module
from claude_swap.credentials import ActiveCredentials
from claude_swap.exceptions import ClaudeCodeLockTimeout, LockError
from claude_swap.locking import FileLock
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.json_output import USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED
from claude_swap.usage_store import AUTH_DEAD_STRIKES, FetchRecord as FR


def _creds(refresh: str) -> str:
    return json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-" + refresh,
            "refreshToken": refresh,
            "expiresAt": 9999999999000,
        }
    })


def _dated(refresh: str, expires_at_ms: int) -> str:
    blob = json.loads(_creds(refresh))
    blob["claudeAiOauth"]["refreshTokenExpiresAt"] = expires_at_ms
    return json.dumps(blob)


# OFFSETS FROM NOW. Epoch constants (1970, the year 5138) sit either side of
# every plausible bug, so a guard comparing ms against seconds still passes.
_DAY_MS = 86_400_000
_NOW_MS = int(time.time() * 1000)

DEAD = _creds("rt-dead")
FRESH = _creds("rt-fresh-login")           # no refreshTokenExpiresAt at all
EXPIRED = _dated("rt-expired", _NOW_MS - _DAY_MS)
LIVE_DATED = _dated("rt-live-dated", _NOW_MS + 30 * _DAY_MS)
NEARLY_SPENT = _dated("rt-nearly-spent", _NOW_MS + 60_000)


def _strike(sw, creds=DEAD, org=""):
    """Quarantine slot 2 against ``creds``' generation.

    ``org`` must match slot 2's OWN roster ``organizationUuid`` for the
    strike to be seen at all: ``_slot_token_dead`` builds its lookup key
    from the roster's org and ``UsageStore._matches`` compares it for
    EQUALITY, so a blank-org strike row silently misses a slot whose
    roster record carries a real org.
    """
    path = sw._usage_store.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schemaVersion": 2,
        "accounts": {
            "2": {
                "email": "owner@example.com",
                "organizationUuid": org,
                "authDeadStrikes": AUTH_DEAD_STRIKES,
                "struckFingerprint": oauth.credential_fingerprint(creds),
                "consecutiveFailures": 2,
                "lastError": "invalid_grant",
                "lastGood": {"five_hour": {"pct": 10.0}},
            }
        },
    }))


class TestAdoptStashedLoginForSlot:
    """The stash gets a LATER adopter, at the moment the slot becomes dead."""

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        return sw


    def _stash(self, sw, creds=FRESH, email="owner@example.com",
               uuid="uuid-owner", reason="foreign"):
        return sw._store._write_unclaimed_credential(creds, {
            "reason": reason,
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(creds),
            "resolvedIdentity": {"uuid": uuid, "email": email,
                                 "organizationUuid": None},
        })

    def _stash_displaced(self, sw, access_expiry_ms, uuid):
        """A login a switch set aside, its owner named by the lookup."""
        blob = json.loads(FRESH)
        blob["claudeAiOauth"]["expiresAt"] = access_expiry_ms
        return self._stash(
            sw, creds=json.dumps(blob), uuid=uuid, reason="displaced-live-login")

    @pytest.mark.parametrize("uuid", ["uuid-owner", ""],
                             ids=["by-uuid", "by-address"])
    def test_a_displaced_login_does_not_come_back_over_a_newer_backup(
            self, switcher, uuid):
        entry_id = self._stash_displaced(switcher, 8_000_000_000_000, uuid)
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert stored == DEAD
        ident = {"2": ("owner@example.com", "")}
        assert switcher._usage_store.entries(ident)["2"].token_dead() is True
        assert entry_id in switcher._store._list_unclaimed_credentials()

    @pytest.mark.parametrize("backup, row_expiry", [
        (DEAD, 9_999_999_999_999),
        (json.dumps({"claudeAiOauth": {"refreshToken": "rt-dead"}}),
         8_000_000_000_000),
    ], ids=["the-row-ends-later", "the-backup-has-no-expiry"])
    def test_a_displaced_login_is_still_adopted(
            self, switcher, backup, row_expiry):
        switcher._write_account_credentials("2", "owner@example.com", backup)
        entry_id = self._stash_displaced(switcher, row_expiry, "uuid-owner")
        _strike(switcher, creds=backup)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True
        assert entry_id not in switcher._store._list_unclaimed_credentials()

    @pytest.mark.parametrize("row_days, adopted", [
        (40, True), (5, True), (20, False),
    ], ids=["a-later-sign-in", "an-earlier-sign-in", "one-sign-in"])
    def test_an_access_expiry_orders_only_one_sign_ins_logins(
            self, switcher, row_days, adopted):
        stored = _dated("rt-dead", _NOW_MS + 20 * _DAY_MS)
        switcher._write_account_credentials("2", "owner@example.com", stored)
        blob = json.loads(_dated("rt-row", _NOW_MS + row_days * _DAY_MS))
        blob["claudeAiOauth"]["expiresAt"] = 8_000_000_000_000
        self._stash(switcher, creds=json.dumps(blob),
                    reason="displaced-live-login")
        _strike(switcher, creds=stored)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is adopted

    def test_a_dead_slot_adopts_the_login_stashed_for_it(self, switcher):
        """The whole point: the slot holds the stashed login afterwards."""
        entry_id = self._stash(switcher)
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True

        stored, unreadable = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert not unreadable
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)
        assert entry_id not in switcher._store._list_unclaimed_credentials()

    def test_a_removed_account_taken_back_by_token_takes_its_own_login(
            self, switcher):
        """A slot from ``add-token`` has no uuid, so the removal record of its
        account stays in the list."""
        switcher.remove_account("2", assume_yes=True)
        switcher.add_account_from_token(
            "sk-ant-oat01-fake", email="owner@example.com", slot=2)
        assert switcher._get_sequence_data()["removedAccounts"]
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        entry_id = self._stash(switcher)
        _strike(switcher, creds=stored)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True
        assert entry_id not in switcher._store._list_unclaimed_credentials()

    def test_the_adopt_lifts_the_quarantine_it_wrote_over(self, switcher):
        """A strike left standing keeps the healed slot out of every pass."""
        self._stash(switcher)
        _strike(switcher)

        switcher._adopt_stashed_login_for_slot("2", "owner@example.com")

        ident = {"2": ("owner@example.com", "")}
        entry = switcher._usage_store.entries(ident)["2"]
        assert entry.token_dead() is False

    def test_a_live_slot_keeps_its_own_credential(self, switcher):
        """No strike: the stored refresh token is the newer one to protect."""
        entry_id = self._stash(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_the_struck_generation_is_not_adopted_back_in(self, switcher):
        """A stash of the very bytes the endpoint condemned heals nothing, and
        adopting it would clear the strike that describes it."""
        entry_id = self._stash(switcher, creds=DEAD)
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_a_struck_live_login_does_not_condemn_a_healthy_backup(
            self, switcher, temp_home):
        """The live ids name slot 2 and its live login is the struck
        generation, but the adopt writes the slot's BACKUP. Judged on the
        live bytes the slot reads dead and a healthy backup is overwritten;
        judged on the backup it is healthy and the stash row stays."""
        live = json.loads(_creds("rt-live-struck"))
        live["claudeAiOauth"]["accountUuid"] = "uuid-owner"
        live = json.dumps(live)
        (temp_home / ".claude" / ".credentials.json").write_text(live)
        healthy = _creds("rt-backup-healthy")
        switcher._write_account_credentials("2", "owner@example.com", healthy)
        entry_id = self._stash(switcher)
        _strike(switcher, creds=live)
        assert switcher.current_account_number() == "2", "premise: slot 2 active"

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert stored == healthy
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_bytes_the_slot_already_holds_are_not_written_back(self, switcher):
        """`_adopt_login_into_slot` refuses this for its own reason — rewriting
        the identical credential only shifts `.prev`. Here it is worse: an
        UNBOUND strike (a row written before fingerprints were recorded) binds
        unconditionally, so the comparison against the struck generation
        cannot exclude these bytes, and adopting would clear a verdict that is
        accurate about what the slot still holds."""
        entry_id = self._stash(switcher, creds=DEAD)
        path = switcher._usage_store.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schemaVersion": 2,
            "accounts": {
                "2": {
                    "email": "owner@example.com",
                    "organizationUuid": "",
                    "authDeadStrikes": AUTH_DEAD_STRIKES,   # no struckFingerprint
                    "consecutiveFailures": 2,
                    "lastError": "invalid_grant",
                    "lastGood": {"five_hour": {"pct": 10.0}},
                }
            },
        }))

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials(), (
            "a stash entry was spent on bytes the slot already held")
        ident = {"2": ("owner@example.com", "")}
        assert switcher._usage_store.entries(ident)["2"].token_dead() is True, (
            "an accurate strike was cleared by rewriting the same credential")

    def test_a_slot_whose_own_credential_cannot_be_READ_is_left_alone(
            self, switcher, monkeypatch):
        """An unreadable stored credential is not an empty slot: on a Mac a
        locked Keychain reads as a failure, and adopting on that answer would
        overwrite a credential nobody could see.

        `_slot_token_dead` is what refuses — it returns False on an unreadable
        read for both the idle and the active slot, so the adopt stops at its
        pre-check. This pins the BEHAVIOUR, not that check: a later refactor
        that moves the refusal must keep the answer."""
        entry_id = self._stash(switcher)
        _strike(switcher)
        monkeypatch.setattr(switcher, "_read_account_credentials_ex",
                            lambda num, email: ("", True))

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_a_write_that_landed_is_an_adopt_even_if_the_strike_cannot_lift(
            self, switcher, monkeypatch):
        """The write ADVANCES the slot. Reporting "could not adopt" after it
        lands makes the caller announce a re-login for a slot that now holds a
        working credential, and leaves a stash row pointing at bytes the slot
        already has — which the identical-bytes guard then refuses forever.
        The sibling adopt gets this right: it logs the unlifted quarantine and
        carries on."""
        entry_id = self._stash(switcher)
        _strike(switcher)

        def boom(*a, **k):
            raise OSError("usage store is unwritable")

        monkeypatch.setattr(switcher._usage_store, "clear_dead_token", boom)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH), "the write did not land"
        assert entry_id not in switcher._store._list_unclaimed_credentials(), (
            "the adopted entry stayed in the stash")

    def test_a_write_that_FAILED_is_not_an_adopt(self, switcher, monkeypatch):
        """THE CONTROL. Without it the assertion above passes for a build that
        calls every failure an adopt."""
        entry_id = self._stash(switcher)
        _strike(switcher)

        def boom(*a, **k):
            raise OSError("backup is unwritable")

        monkeypatch.setattr(switcher, "_write_account_credentials", boom)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_EXPIRED_stash_is_not_adopted(self, switcher):
        """A refresh token already past its own expiry mints nothing, so
        adopting it writes a dead credential into a dead slot AND lifts the
        quarantine that was accurate about the slot."""
        entry_id = self._stash(switcher, creds=EXPIRED)
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD), "a spent grant was written in"
        ident = {"2": ("owner@example.com", "")}
        assert switcher._usage_store.entries(ident)["2"].token_dead() is True, (
            "a credential that mints nothing lifted an accurate quarantine")
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_UNREADABLE_stash_entry_is_not_adopted(
            self, switcher, monkeypatch):
        """Unreadable WITH BYTES. `("", True)` is caught by `not creds`, so
        the flag itself never runs and deleting it leaves such a test green;
        this returns a payload that would otherwise adopt, so only the flag
        can refuse it."""
        entry_id = self._stash(switcher, creds=FRESH)
        _strike(switcher)
        monkeypatch.setattr(switcher._store, "_read_unclaimed_credential",
                            lambda *a, **k: (FRESH, True))

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)

    def test_a_refresh_token_inside_the_expiry_buffer_is_refused(
            self, switcher):
        """`_sweep_unclaimed_stash` asks `oauth.is_oauth_token_expired`, which
        subtracts a 5-minute buffer, so it would DROP this row. Adopting it
        lifts the quarantine for bytes the sweep is about to delete and the
        slot re-strikes next pass. Both sides ask the same predicate."""
        entry_id = self._stash(switcher, creds=NEARLY_SPENT)
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_CONTROL_an_unexpired_refreshTokenExpiresAt_is_adopted(
            self, switcher):
        """Without this the refusal above passes for a build that refuses
        every entry carrying the field. The no-field case is what `FRESH` is,
        so every other test in this class already covers it."""
        entry_id = self._stash(switcher, creds=LIVE_DATED)
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True
        assert entry_id not in switcher._store._list_unclaimed_credentials()

    def test_another_account_s_login_is_left_alone(self, switcher):
        """Identity is what authorizes the write; a dead slot is not a
        licence to absorb whatever is in the stash."""
        entry_id = self._stash(switcher, email="someone@else.example",
                               uuid="uuid-else")
        _strike(switcher)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def _sibling_org_setup(self, sample_sequence_data, stash_org):
        """Two slots share ONE account uuid under two different orgs — the
        same person's account, in two organizations. Slot
        1 owns org-A, slot 2 (dead, the adopt target) owns org-B; the
        stashed login resolves to `stash_org`."""
        sample_sequence_data["accounts"]["1"]["uuid"] = "uuid-owner"
        sample_sequence_data["accounts"]["1"]["organizationUuid"] = "org-A"
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sample_sequence_data["accounts"]["2"]["organizationUuid"] = "org-B"
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        entry_id = sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(FRESH),
            "resolvedIdentity": {"uuid": "uuid-owner",
                                 "email": "owner@example.com",
                                 "organizationUuid": stash_org},
        })
        # org="org-B": slot 2's roster record carries a real org, and
        # `_slot_token_dead` matches it for EQUALITY (`UsageStore._matches`)
        # — the default blank-org strike would silently miss it.
        _strike(sw, org="org-B")
        return sw, entry_id

    def test_a_sibling_org_s_login_under_a_shared_uuid_is_left_alone(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """ONE UUID CAN NAME TWO SLOTS: the same account uuid, in two
        different orgs, is two roster records (`_slot_owning_resolved_
        identity`'s own docstring). Matching on uuid alone, the naive
        check, would adopt the OTHER org's login into this
        slot, planting the same refresh token behind two slots at once and
        burning it twice as fast."""
        sw, entry_id = self._sibling_org_setup(sample_sequence_data,
                                               stash_org="org-A")

        assert sw._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)
        assert entry_id in sw._store._list_unclaimed_credentials()

    def test_this_slot_s_own_org_under_a_shared_uuid_still_adopts(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """CONTROL for the refusal above: the same shared-uuid roster, but
        the stashed login's org matches THIS slot's own (org-B) — the org
        check must not turn into a blanket refusal whenever a uuid is
        shared, only when the login belongs to the sibling."""
        sw, entry_id = self._sibling_org_setup(sample_sequence_data,
                                               stash_org="org-B")

        assert sw._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True

        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)
        assert entry_id not in sw._store._list_unclaimed_credentials()

    def test_a_blank_org_login_under_a_shared_uuid_is_left_alone(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """The stash entry predates org capture (blank org) but the uuid is
        shared by two slots with distinct, non-blank orgs: neither slot
        corroborates it, so `_slot_owning_resolved_identity`'s blank-org
        tolerance matches BOTH and the whole-roster resolver reports
        ambiguous (None) — same refusal as an outright org mismatch, not a
        different code path from the two tests above."""
        sw, entry_id = self._sibling_org_setup(sample_sequence_data,
                                               stash_org=None)

        assert sw._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)
        assert entry_id in sw._store._list_unclaimed_credentials()

    def _uuidless_slot_setup(self, sample_sequence_data, resolved_uuid):
        """This slot (2) has NO uuid recorded at all — an add-token
        placeholder — so the uuid branch above never runs and the match
        falls to the email-only `elif`. Slot 1 shares the same email under
        its own uuid+org (the email-only arm
        must check the org too, or it adopts the sibling's login)."""
        sample_sequence_data["accounts"]["1"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["1"]["uuid"] = "uuid-owner"
        sample_sequence_data["accounts"]["1"]["organizationUuid"] = "org-A"
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"].pop("uuid", None)
        sample_sequence_data["accounts"]["2"]["organizationUuid"] = "org-B"
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        entry_id = sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(FRESH),
            "resolvedIdentity": {"uuid": resolved_uuid,
                                 "email": "owner@example.com",
                                 "organizationUuid": "org-A" if resolved_uuid
                                 else None},
        })
        _strike(sw, org="org-B")
        return sw, entry_id

    def test_a_sibling_s_uuid_owned_login_is_not_adopted_on_email_alone(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """This slot has no uuid on file, so the uuid branch is skipped —
        but the STASH entry names a uuid the roster resolves unambiguously
        to slot 1. Matching this slot on the shared email alone would plant
        slot 1's refresh token into slot 2 too; the roster positively says
        the login is slot 1's, so it must be refused here even though this
        slot's own record carries no uuid to compare against."""
        sw, entry_id = self._uuidless_slot_setup(
            sample_sequence_data, resolved_uuid="uuid-owner")

        assert sw._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)
        assert entry_id in sw._store._list_unclaimed_credentials()

    def test_a_truly_uuid_less_login_still_heals_on_address(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """CONTROL: the stash entry carries no uuid AT ALL (not even a
        sibling's) — the roster resolver can name nobody, so heal-on-address
        must still work. The org check on the email-only arm must refuse
        only a POSITIVE claim on a different slot, never turn into a
        blanket refusal for the uuid-less case this arm exists for."""
        sw, entry_id = self._uuidless_slot_setup(
            sample_sequence_data, resolved_uuid="")

        assert sw._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True

        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)
        assert entry_id not in sw._store._list_unclaimed_credentials()


class TestTheAdoptIsASlotMutation:
    """Every other path that writes a slot credential holds the slot lock, and
    `_adopt_login_into_slot` says why in its own words: identity, verdict and
    write must be one transaction, or a switch persisting a rotated refresh
    token in the gap is overwritten by a guard that had already passed.

    This adopt is reached from `_collect_usage_entries`, a READ path that holds
    no lock — so it has to take one itself.
    """

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        sw._usage_store.record(
            {"2": FR(error="invalid_grant",
                     struck_fp=oauth.credential_fingerprint(DEAD))},
            {"2": ("owner@example.com", "")},
        )
        sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(FRESH),
            "resolvedIdentity": {"uuid": "uuid-owner",
                                 "email": "owner@example.com",
                                 "organizationUuid": None},
        })
        return sw

    def test_it_does_not_write_while_another_holder_has_the_slot_lock(
            self, switcher, monkeypatch):
        """A held lock means a slot mutation is in flight. The adopt must
        stand down for this pass, not write beside it, and not raise into a
        display refresh.

        AND IT MUST STAND DOWN QUICKLY. `_collect_usage_entries` runs on every
        list, status and TUI refresh and calls this once per dead slot, so the
        lock's default 10s wait would freeze the display for 10s PER SLOT
        against any concurrent switch. Measured on a held lock: the default
        acquire returns False after 10.01s."""
        # The shipped constant is bounded here; the run waits a shorter one
        # so the case does not spend the real half second on a held lock.
        assert switcher_module._ADOPT_LOCK_WAIT_S < 2.0
        monkeypatch.setattr(switcher_module, "_ADOPT_LOCK_WAIT_S", 0.05)
        held = FileLock(switcher.lock_file)
        assert held.acquire(timeout=5), "premise: the test could take the lock"
        try:
            start = time.monotonic()
            assert switcher._adopt_stashed_login_for_slot(
                "2", "owner@example.com") is False
            waited = time.monotonic() - start
            assert waited < 2.0, (
                "a display refresh waited %.1fs on a held lock" % waited)
            stored, _ = switcher._read_account_credentials_ex(
                "2", "owner@example.com")
            assert oauth.credential_fingerprint(stored) == \
                oauth.credential_fingerprint(DEAD), "wrote past a held lock"
        finally:
            held.release()

    def test_it_stands_down_when_the_slot_lock_cannot_be_taken(
            self, switcher, monkeypatch):
        """`acquire` raises `LockError` for a lock that cannot be taken at
        all (not contention); a display refresh must stand down, not fail."""
        from claude_swap.exceptions import LockError

        def broken(self, *a, **kw):
            raise LockError("Could not lock: no locks available")

        monkeypatch.setattr(FileLock, "acquire", broken)
        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False

    def test_it_adopts_once_the_lock_is_free(self, switcher):
        """THE CONTROL. Without it the assertion above passes for a build whose
        adopt never writes at all."""
        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)


    def test_a_slot_that_heals_while_the_lock_is_waited_out_is_left_alone(
            self, switcher, monkeypatch):
        """The pre-check is lock-free, so its answer can be stale by the time
        the lock is granted. A slot that healed in the gap must not be written
        over: the credential it now holds is newer than anything in the stash.
        """
        calls = []

        def dead(num, email, **_):
            calls.append(num)
            return len(calls) == 1        # true for the pre-check, false under the lock

        monkeypatch.setattr(switcher, "_slot_token_dead", dead)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert len(calls) == 2, (
            "the verdict was not re-derived under the lock", calls)
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)

    def test_a_slot_the_roster_moved_under_is_left_alone(
            self, switcher, monkeypatch):
        """`remove_account` holds no lock and the swap/move paths hold this
        one, so the roster can change while the lock is waited out. A stale
        (slot, address) pair would write a live credential into a slot that is
        now somebody else's."""
        real = switcher._get_sequence_data
        seen = {"n": 0}

        def moved():
            seen["n"] += 1
            data = real()
            if seen["n"] > 1:             # the read under the lock
                data["accounts"]["2"]["email"] = "someone@else.example"
            return data

        monkeypatch.setattr(switcher, "_get_sequence_data", moved)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)



class TestTheCollectPassReachesTheStash:
    """A method nobody calls heals nothing. The pass that decides to SAY
    "re-login needed" is the one that must look in the stash first."""

    def _switcher(self, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        sw._usage_store.record(
            {"2": FR(error="invalid_grant",
                     struck_fp=oauth.credential_fingerprint(DEAD))},
            {"2": ("owner@example.com", "")},
        )
        return sw

    def test_a_stashed_login_is_adopted_instead_of_asking_for_a_re_login(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        sw = self._switcher(sample_sequence_data)
        sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(FRESH),
            "resolvedIdentity": {"uuid": "uuid-owner",
                                 "email": "owner@example.com",
                                 "organizationUuid": None},
        })

        entries = sw._collect_usage_entries(sw._build_accounts_info(),
                                            fetch=set())

        assert entries["2"].sentinel != USAGE_RELOGIN_REQUIRED
        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)

    def test_a_row_that_cannot_be_dropped_does_not_fail_the_pass(
        self, temp_home, mock_claude_config, sample_sequence_data, monkeypatch
    ):
        sw = self._switcher(sample_sequence_data)
        entry_id = sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "resolvedIdentity": {"uuid": "uuid-owner",
                                 "email": "owner@example.com",
                                 "organizationUuid": None},
        })

        def locked(_entry_id):
            raise LockError("the manifest lock is held")

        monkeypatch.setattr(sw._store, "_remove_unclaimed_credential", locked)

        entries = sw._collect_usage_entries(sw._build_accounts_info(),
                                            fetch=set())

        assert entries["2"].sentinel != USAGE_RELOGIN_REQUIRED
        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)
        assert entry_id in sw._store._list_unclaimed_credentials()

    def test_a_read_only_pass_leaves_the_stashed_login_where_it_is(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """The control above proves the ordinary pass adopts. A read-only
        pass must skip that write entirely: the stashed login stays
        unclaimed and slot 2 keeps its DEAD fingerprint. The quarantine
        sentinel itself is a pure read, so it still surfaces -- read-only
        skips the write, not the "re-login needed" signal."""
        sw = self._switcher(sample_sequence_data)
        entry_id = sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(FRESH),
            "resolvedIdentity": {"uuid": "uuid-owner",
                                 "email": "owner@example.com",
                                 "organizationUuid": None},
        })

        entries = sw._collect_usage_entries(
            sw._build_accounts_info(), fetch=set(), read_only=True)

        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD)
        assert entry_id in sw._store._list_unclaimed_credentials()
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED

    def test_a_read_only_pass_surfaces_an_expired_active_token(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """The active slot's own expired-credential sentinel is also a pure
        read (``oauth.extract_oauth_data`` + ``is_oauth_token_expired``), so
        read-only must still surface ``USAGE_TOKEN_EXPIRED`` for it rather
        than silently serving stale last-good usage."""
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["1"]["email"] = "owner@example.com"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        past_ms = int((time.time() - 3600) * 1000)
        expired_creds = json.dumps({"claudeAiOauth": {
            "accessToken": "old-access", "refreshToken": "old-refresh",
            "expiresAt": past_ms,
        }})
        info = (1, "owner@example.com", "", "", True, expired_creds, "")

        entries = sw._collect_usage_entries([info], fetch=set(), read_only=True)

        assert entries["1"].sentinel == USAGE_TOKEN_EXPIRED

    def test_the_adopt_runs_before_the_sweep_that_follows_it(
        self, temp_home, mock_claude_config, sample_sequence_data, monkeypatch
    ):
        """Consumer: `_adopt_stashed_login_for_slot`, ordered against arm A
        of the same pass. A dead slot's stashed login is adopted (and its
        stash row removed) inside the per-slot loop, BEFORE
        `_sweep_unclaimed_stash` runs once at the end — so the row is
        already gone by the time the sweep looks, and nothing is left for
        arm A to have to drop."""
        sw = self._switcher(sample_sequence_data)
        entry_id = sw._store._write_unclaimed_credential(FRESH, {
            "reason": "foreign",
            "configSlot": "1",
            "fingerprint": oauth.credential_fingerprint(FRESH),
            "resolvedIdentity": {"uuid": "uuid-owner",
                                 "email": "owner@example.com",
                                 "organizationUuid": None},
        })
        seen_at_sweep_time = {}
        real_sweep = sw._sweep_unclaimed_stash

        def _spy(*args, **kwargs):
            seen_at_sweep_time["ids"] = set(sw.list_unclaimed_credentials())
            return real_sweep(*args, **kwargs)

        monkeypatch.setattr(sw, "_sweep_unclaimed_stash", _spy)

        sw._collect_usage_entries(sw._build_accounts_info(), fetch=set())

        assert "ids" in seen_at_sweep_time, "the sweep must still run"
        assert entry_id not in seen_at_sweep_time["ids"], (
            "the adopt must remove the row before the sweep is even called"
        )

    def test_with_nothing_stashed_the_slot_still_asks(
        self, temp_home, mock_claude_config, sample_sequence_data
    ):
        """THE CONTROL. Without it the assertion above passes for a pass that
        never reached the dead branch at all."""
        sw = self._switcher(sample_sequence_data)

        entries = sw._collect_usage_entries(sw._build_accounts_info(),
                                            fetch=set())

        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED


class TestTheWriteSideTwinRefusesTheSameBytes:
    """`_adopt_into_dead_slot` gets the SAME string `_stash_live_credential`
    parked one line earlier, and decides alone: that stash sweeps its own
    expired row, so no reader ever reaches those bytes."""

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        _strike(sw)
        return sw

    def _dead(self, sw):
        ident = {"2": ("owner@example.com", "")}
        return sw._usage_store.entries(ident)["2"].token_dead()

    def test_an_EXPIRED_foreign_credential_does_not_heal_a_dead_slot(
            self, switcher):
        """Spent bytes written into the slot AND the accurate quarantine
        lifted — the exact pair the reader-side guard forbids."""
        assert switcher._adopt_into_dead_slot(
            "2", EXPIRED, switcher._get_sequence_data() or {}) is False

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(DEAD), "a spent grant was written in"
        assert self._dead(switcher) is True, (
            "a credential that mints nothing lifted an accurate quarantine")

    def test_CONTROL_an_unexpired_foreign_credential_still_heals(
            self, switcher):
        """Without this the refusal passes for a build that heals nothing.
        This is issue #136's whole point: a dead slot has no freshness left to
        protect, so resolved bytes that can still mint are strictly better."""
        assert switcher._adopt_into_dead_slot(
            "2", LIVE_DATED, switcher._get_sequence_data() or {}) is True

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(LIVE_DATED)
        assert self._dead(switcher) is False, "the quarantine was not lifted"


class TestALaterLoginDoesNotWaitForTheSlotToDie:
    """A login is never older than what the slot already holds.

    `refreshTokenExpiresAt` moves ONLY on a login, so a credential dated later
    than the slot's is proof of a later login. Waiting for the slot to die
    before accepting it is what lets that login rot until it is dead too.
    """

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        return sw

    def _stored(self, sw):
        stored, _ = sw._read_account_credentials_ex("2", "owner@example.com")
        return oauth.credential_fingerprint(stored)

    def test_CONTROL_an_undated_credential_never_displaces_a_live_slot(
            self, switcher):
        """No date is no evidence. `FRESH` carries no
        `refreshTokenExpiresAt`, so nothing proves it is the later login and
        the healthy slot keeps what it has."""
        switcher._write_account_credentials("2", "owner@example.com",
                                            LIVE_DATED)
        assert switcher._adopt_into_dead_slot(
            "2", FRESH, switcher._get_sequence_data() or {}) is False
        assert self._stored(switcher) == \
            oauth.credential_fingerprint(LIVE_DATED)

    def test_CONTROL_an_older_but_UNEXPIRED_credential_is_still_refused(
            self, switcher):
        """THE CONTROL THAT ACTUALLY TESTS THE COMPARISON. With `EXPIRED`
        here the spent guard already refuses, so the case would
        pass a build with the recency check deleted. Both sides must be
        live-dated for the comparison to be the only thing deciding."""
        older = _dated("rt-older-live", _NOW_MS + 10 * _DAY_MS)
        newer = _dated("rt-newer-live", _NOW_MS + 40 * _DAY_MS)
        switcher._write_account_credentials("2", "owner@example.com", newer)
        assert switcher._adopt_into_dead_slot(
            "2", older, switcher._get_sequence_data() or {}) is False
        assert self._stored(switcher) == oauth.credential_fingerprint(newer)

    def test_CONTROL_the_SAME_login_does_not_overwrite_its_own_slot(
            self, switcher):
        """`<=`, not `<`. One login mints one `refreshTokenExpiresAt`, so
        equal dates are the same login and prove nothing about which of its
        two credentials is the newer rotation."""
        same_login = _NOW_MS + 20 * _DAY_MS
        held = _dated("rt-held", same_login)
        other = _dated("rt-other-rotation", same_login)
        switcher._write_account_credentials("2", "owner@example.com", held)
        assert switcher._adopt_into_dead_slot(
            "2", other, switcher._get_sequence_data() or {}) is False
        assert self._stored(switcher) == oauth.credential_fingerprint(held)

    def test_CONTROL_a_SPENT_incoming_credential_is_refused_by_a_live_slot(
            self, switcher):
        """The spent guard's LIVE-door half, which nothing else reaches.

        A refresh token can be spent with no strike against the slot, so a
        healthy slot can be offered later-dated bytes that mint nothing."""
        stored = _dated("rt-stored-spent", _NOW_MS - 2 * _DAY_MS)
        incoming = _dated("rt-incoming-spent", _NOW_MS - _DAY_MS)
        switcher._write_account_credentials("2", "owner@example.com", stored)
        assert not switcher._slot_token_dead("2", "owner@example.com"), (
            "premise: no strike -- spent is not the same as quarantined"
        )
        assert switcher._adopt_into_dead_slot(
            "2", incoming, switcher._get_sequence_data() or {}) is False
        assert self._stored(switcher) == oauth.credential_fingerprint(stored)

    def test_CONTROL_an_empty_slot_email_is_never_written_to(self, switcher):
        """No address, no slot to write into. `_slot_token_dead` answers True
        for a struck row whose identity is the empty pair, so the door would
        otherwise write a live credential into a backup keyed on no email."""
        data = switcher._get_sequence_data() or {}
        data["accounts"]["2"]["email"] = ""
        switcher._write_json(switcher.sequence_file, data)
        path = switcher._usage_store.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schemaVersion": 2,
            "accounts": {"2": {
                "email": "", "organizationUuid": "",
                "authDeadStrikes": AUTH_DEAD_STRIKES,
                "struckFingerprint": None,
            }},
        }))
        assert switcher._slot_token_dead("2", "") is True, (
            "premise: the struck empty-identity row does read as dead, so "
            "only the email guard stands between it and a write"
        )
        assert switcher._adopt_into_dead_slot(
            "2", LIVE_DATED, switcher._get_sequence_data() or {}) is False
        stored, _ = switcher._read_account_credentials_ex("2", "")
        assert stored == "", "a credential was written to an empty-email slot"

    def test_CONTROL_an_unreadable_slot_is_never_overwritten(
            self, switcher, monkeypatch):
        """A read that FAILED is not a read that found older bytes. The
        keychain on a Mac loses individual reads to contention -- measured, 12
        failures inside 300ms with successful fetches one second later. The
        plain reader answers "" for that too, so the refusal holds either way;
        what this pins is that a failed read stays a refusal rather than
        becoming evidence of an older slot. Staged through `_ex` because that
        is the seam the door reads."""
        switcher._write_account_credentials("2", "owner@example.com",
                                            _dated("rt-held", _NOW_MS + _DAY_MS))
        monkeypatch.setattr(
            switcher, "_read_account_credentials_ex",
            lambda *a, **k: ("", True))
        assert switcher._adopt_into_dead_slot(
            "2", LIVE_DATED, switcher._get_sequence_data() or {}) is False

    def test_a_LATER_login_lands_in_its_slot_while_that_slot_is_healthy(
            self, switcher):
        """THE CASE. The slot is alive and its credential is older; the
        incoming one is dated later, which only a login can do. It must land
        now rather than wait in the stash for the slot to die."""
        switcher._write_account_credentials(
            "2", "owner@example.com",
            _dated("rt-older-live", _NOW_MS + 10 * _DAY_MS))
        assert not switcher._slot_token_dead("2", "owner@example.com"), (
            "premise: the slot is HEALTHY, so this is the later-login door "
            "and not the quarantine one"
        )
        assert switcher._adopt_into_dead_slot(
            "2", LIVE_DATED, switcher._get_sequence_data() or {}) is True
        assert self._stored(switcher) == \
            oauth.credential_fingerprint(LIVE_DATED)


class TestTheResyncAdoptDeliberatelyHasNoSpentGuard:
    """The fifth writer into a dead slot, and the one that must NOT refuse a
    spent refresh token.

    IT RESTS ON ONE LEG. Its caller reaches it only past `outcome.usage is
    not None`, so the usage endpoint served from these exact bytes on this
    pass; refusing would forfeit that access token's remaining life to avoid a
    quarantine that re-forms by itself. That leg is pinned below, separately
    from this conclusion, because widening the gate would quietly turn the
    exception into the defect the four guarded paths were fixed for.

    NOT the `_refresh_expiry` recency compare, which was given as the reason
    here and is false. It orders two LOGINS: it short-circuits whenever the
    stored side is undated, and with both sides dated and the STORED one more
    spent it still adopts. Measured both ways -- it never asks whether either
    credential can mint, so it cannot be doing the spent guard's work.

    What `_adopt_into_dead_slot` has that this does not is a decision already
    taken in the same call: `_stash_live_credential` parks those bytes and its
    sweep deletes the row when they are spent, so adopting them there would
    write what that very call discarded. Nothing here discards anything.
    """

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials("2", "owner@example.com", DEAD)
        _strike(sw)
        return sw

    def test_a_spent_refresh_token_with_a_live_access_token_is_adopted(
            self, switcher):
        """`EXPIRED` is exactly that shape: `expiresAt` far future,
        `refreshTokenExpiresAt` a day past."""
        assert switcher._adopt_login_into_slot(
            "1", EXPIRED,
            {"uuid": "uuid-owner", "email": "owner@example.com",
             "organizationUuid": ""},
        ) is True

        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(EXPIRED), (
                "the resync adopt grew a spent-token guard. Its caller has "
                "already served usage from these bytes, so this forfeits a "
                "working access token; see the class docstring for why the "
                "recency compare is NOT a reason either way")

    def _resync_reached(self, sw, monkeypatch, usage):
        """Drive `_fetch_active_usage`'s fast path; report whether the resync
        (and so the adopt below it) was reached."""
        reached = []
        monkeypatch.setattr(
            oauth, "try_fetch_usage_for_account",
            lambda *a, **k: oauth.UsageOutcome(usage=usage, error=None))
        monkeypatch.setattr(oauth, "build_usage_result", lambda *a, **k: None)
        monkeypatch.setattr(sw, "_resync_rotated_backup",
                            lambda *a, **k: reached.append(1))
        sw._fetch_active_usage("2", "owner@example.com", LIVE_DATED)
        return bool(reached)

    def test_the_server_accepted_these_bytes_is_what_gates_the_resync(
            self, switcher, monkeypatch):
        """THE PREMISE, PINNED SEPARATELY FROM THE CONCLUSION. Widen this gate
        and a credential the endpoint never accepted reaches the adopt, and
        the exception above quietly becomes the defect the other four paths
        were fixed for — while its own test goes on passing and defending it.
        Without this test, changing `if outcome.usage is not None` to
        `if True` leaves the whole suite green."""
        assert self._resync_reached(
            switcher, monkeypatch, usage=None) is False

    def test_CONTROL_a_usage_dict_does_reach_the_resync(
            self, switcher, monkeypatch):
        """Without this the assertion above passes for a build where the
        resync is unreachable altogether."""
        assert self._resync_reached(
            switcher, monkeypatch, usage={"five_hour": {"pct": 1.0}}) is True


class TestAnUnresolvedStashRowHealsOnLineage:
    """The switch-time profile probe (`_probe_target_credential` ->
    `consume_backup_grant`) can answer a real 401 without the escalation
    ever confirming an identity, so the row it parks carries no
    `resolvedIdentity` at all -- only `liveOauthAccount` and the credential
    bytes themselves. The uuid/email match above never reaches such a row,
    so a slot struck on its stored generation stayed quarantined with its
    own unconsumed successor sitting unresolved in the stash.

    A lineage-stamp match -- `refreshTokenExpiresAt` within
    `LINEAGE_STAMP_JITTER_MS` of the slot's own stored backup, via this
    file's existing `newer_login` -- stands in for the oracle verdict, and
    must win over the failed probe. It heals only THIS slot's own rotation,
    never a stranger's: the email must match, a known uuid must never be
    contradicted, and no OTHER slot's backup may share the same stamp.
    """

    _BASE_STAMP = _NOW_MS + 20 * _DAY_MS

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        return sw

    @staticmethod
    def _stamped(refresh, refresh_expiry_ms, access_expiry_ms=None):
        """A credential dated on BOTH axes: ``refreshTokenExpiresAt`` (the
        lineage stamp, jitter-tolerant) and the access token's own
        ``expiresAt`` (advances on every real refresh -- a later one is what
        proves "minted after" within the same lineage). Defaults the second
        to the first so a caller that only cares about the lineage stamp
        still gets a monotonic access-token ordering for free."""
        blob = json.loads(_creds(refresh))
        blob["claudeAiOauth"]["refreshTokenExpiresAt"] = refresh_expiry_ms
        blob["claudeAiOauth"]["expiresAt"] = (
            refresh_expiry_ms if access_expiry_ms is None else access_expiry_ms
        )
        return json.dumps(blob)

    def _g1(self):
        """The struck generation the dead slot's own backup still holds."""
        return self._stamped("rt-g1", self._BASE_STAMP)

    def _g2(self, jitter_ms=3_000):
        """G1's own successor: same lineage, jittered by less than
        `LINEAGE_STAMP_JITTER_MS` (5s) -- a rotation, not a different
        login -- and minted later, so it is the SUCCESSOR, not merely a
        same-lineage sibling."""
        return self._stamped("rt-g2", self._BASE_STAMP + jitter_ms)

    def _stash_unresolved(self, sw, creds, email="owner@example.com",
                           uuid="uuid-owner", reason="displaced-live-login"):
        """Through the real writer, not a hand-spelled stash dict: a rename
        of `liveOauthAccount`'s shape must break this test too."""
        sw._write_json(sw._get_claude_config_path(), {
            "oauthAccount": {"emailAddress": email, "accountUuid": uuid},
        })
        return sw._stash_live_credential(creds, reason, "2", None)

    def test_todays_shape_a_struck_slots_own_unresolved_successor_heals(
            self, switcher):
        """THE CASE. G1 struck, G2 -- the unconsumed successor of the same
        lineage -- parked unresolved. The heal adopts G2, and the stash row
        is retired only after the slot write lands."""
        g1, g2 = self._g1(), self._g2()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        entry_id = self._stash_unresolved(switcher, g2)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is True

        stored, unreadable = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert not unreadable
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g2)
        assert entry_id not in switcher._store._list_unclaimed_credentials()

    @pytest.mark.parametrize("stripped_already", [False, True],
                             ids=["its-own-ids", "ids-cswap-removed"])
    def test_ids_of_another_account_in_the_login_refuse_it(
            self, switcher, stripped_already):
        """The stamp fits this slot, but the login names slot 1's account.
        Ids the strip removed from this login before are not its own."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        blob = json.loads(self._g2())
        blob["claudeAiOauth"]["accountUuid"] = "uuid-1"
        g2 = json.dumps(blob)
        entry_id = self._stash_unresolved(switcher, g2)
        if stripped_already:
            switcher._store._stripped_ids_marker().write_text(
                oauth.credential_fingerprint(g2), encoding="utf-8")

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is stripped_already
        assert (entry_id in switcher._store._list_unclaimed_credentials()) \
            is not stripped_already

    def test_a_different_lineage_stamp_is_refused(self, switcher):
        """CONTROL (a): 8s past the 5s jitter is a DIFFERENT login, not a
        rotation of G1 -- the stash row is not proven to be this slot's."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        far = _dated("rt-far", self._BASE_STAMP + 8_000)
        entry_id = self._stash_unresolved(switcher, far)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_email_mismatch_is_refused(self, switcher):
        """CONTROL (b): the row's own `liveOauthAccount` names somebody
        else -- the lineage stamp alone is never a licence."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        # A reason whose row still takes the label test.
        entry_id = self._stash_unresolved(
            switcher, self._g2(), email="someone@else.example",
            reason="api-key-mismatch")

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_another_slots_backup_sharing_the_stamp_is_refused(
            self, switcher):
        """CONTROL (c): AMBIGUITY. Slot 1's own stored backup carries the
        exact SAME lineage stamp as the row -- different bytes, not the
        same refresh token, so this is the stamp alone doing the work, not
        a fingerprint coincidence -- and the row could just as well be
        slot 1's own rotation, so refuse rather than guess."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        switcher._write_account_credentials(
            "1", "account1@example.com",
            self._stamped("rt-someone-elses-login", self._BASE_STAMP + 3_000))
        entry_id = self._stash_unresolved(switcher, self._g2())

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_the_struck_fingerprint_itself_is_refused(self, switcher):
        """CONTROL (d): the row holds the exact bytes the endpoint
        condemned -- the same generation, not a successor. Idle slot: G1 is
        both struck AND stored, so this alone cannot say which of the two
        fingerprint guards (struck-fp, stored-fp) is doing the refusing --
        see the active-slot variant below for that.

        Stashed BEFORE the backup write: the real writer's own sweep drops
        an entry byte-identical to what a slot already stores, which this
        row deliberately is -- stashing it first, while the backup is still
        empty, is what lets it survive to reach the adopt path at all.

        The row's access ``expiresAt`` is LATER than the stored backup's, so
        the lineage successor check (~6162) does not also refuse this on its
        own tie -- only a fingerprint guard can. And the slot is made
        genuinely idle AFTER the stash (pointing ``~/.claude.json`` at
        another slot): the stash above still captures this slot's own
        ``liveOauthAccount``, but ``current_account_number()`` is re-read
        live by the adopt, so leaving it named to this slot would run the
        active-slot's two-source rule instead of the idle path this test is
        for."""
        g1 = self._g1()
        row = self._stamped(
            "rt-g1", self._BASE_STAMP, access_expiry_ms=self._BASE_STAMP + 1_000)
        entry_id = self._stash_unresolved(switcher, row)
        switcher._write_json(switcher._get_claude_config_path(), {
            "oauthAccount": {"emailAddress": "account1@example.com",
                              "accountUuid": "uuid-1"},
        })
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_the_struck_fingerprint_is_refused_on_an_active_slot_too(
            self, switcher, monkeypatch):
        """CONTROL (d), ACTIVE-SLOT VARIANT: the strike binds to the LIVE
        store (`_slot_token_dead`'s two-source rule for an active slot), and
        the BACKUP -- what `_adopt_stashed_login_for_slot`'s own `stored_fp`
        always reads -- holds a DIFFERENT generation entirely. Only the
        struck-fp guard (not the stored-fp one, which cannot even see a
        match here) can be refusing this row.

        ``g0`` sits inside the jitter of ``g1``'s lineage stamp (1s, not
        9s), with an EARLIER access ``expiresAt`` than the row -- so the
        lineage successor check (~6162) would let the row through on its
        own, and only the struck-fp guard is left to refuse it."""
        g0 = self._stamped("rt-g0", self._BASE_STAMP - 1_000)
        g1 = self._stamped(
            "rt-g1", self._BASE_STAMP,
            access_expiry_ms=self._BASE_STAMP + 1_000)
        switcher._write_account_credentials("2", "owner@example.com", g0)
        _strike(switcher, creds=g1)
        entry_id = self._stash_unresolved(switcher, g1)

        monkeypatch.setattr(switcher, "current_account_number", lambda: "2")
        monkeypatch.setattr(
            switcher._store, "_read_active_credentials",
            lambda: ActiveCredentials(g1, False, False),
        )

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g0), "the backup was overwritten"
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_unreadable_other_slots_backup_refuses_the_lineage_arm(
            self, switcher, monkeypatch):
        """UNKNOWN is not "does not share the lineage": an unreadable
        other-slot backup must refuse the whole lineage arm, the same
        direction `_slot_token_dead` takes on its own unreadable read --
        never fall through to "no conflict found"."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        entry_id = self._stash_unresolved(switcher, self._g2())
        real_read = switcher._read_account_credentials_ex

        def _fake_read(num, email):
            if str(num) == "1":
                return "", True
            return real_read(num, email)

        monkeypatch.setattr(switcher, "_read_account_credentials_ex", _fake_read)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_undated_stash_row_is_refused(self, switcher):
        """(b)'s undated arm, ROW side: `row_at is None` is no evidence
        of a rotation -- never a licence to adopt."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        entry_id = self._stash_unresolved(switcher, FRESH)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_undated_stored_backup_is_refused(self, switcher):
        """(b)'s undated arm, STORED side: the slot's own backup
        carries no `refreshTokenExpiresAt` -- `stored_at is None` is
        likewise no evidence.

        The row's access `expiresAt` is later than `FRESH`'s (9999999999000),
        so the successor check alone would let it through -- only the
        `stored_at is None` guard is left to refuse it."""
        switcher._write_account_credentials("2", "owner@example.com", FRESH)
        _strike(switcher, creds=FRESH)
        row = self._stamped(
            "rt-g2", self._BASE_STAMP + 3_000,
            access_expiry_ms=9_999_999_999_000 + 60_000)
        entry_id = self._stash_unresolved(switcher, row)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(FRESH)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_a_lineage_stamp_earlier_than_jitter_is_refused(self, switcher):
        """(b)'s other directional arm: the row is EARLIER than the
        stored backup by more than the jitter -- the backup already moved
        past it, so this is not this slot's rotation either.

        The row's access `expiresAt` is later than the stored backup's, so
        the successor check alone would let it through -- only the
        `newer_login(stored_at, row_at)` guard is left to refuse it."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        earlier = self._stamped(
            "rt-earlier", self._BASE_STAMP - 8_000,
            access_expiry_ms=self._BASE_STAMP + 5_000)
        entry_id = self._stash_unresolved(switcher, earlier)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_a_same_lineage_row_older_than_the_backup_is_refused(
            self, switcher):
        """SAME lineage (within jitter) is not enough -- the row must
        be the SUCCESSOR. An older sibling within that lineage, minted
        before the backup's own generation, must not overwrite it even
        though the two share a lineage stamp within jitter."""
        newer = self._stamped("rt-newer", self._BASE_STAMP + 3_000)
        switcher._write_account_credentials("2", "owner@example.com", newer)
        _strike(switcher, creds=newer)
        older_sibling = self._stamped("rt-older", self._BASE_STAMP + 1_000)
        entry_id = self._stash_unresolved(switcher, older_sibling)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(newer), "an older sibling was adopted"
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_an_ownership_verdict_reason_is_refused(self, switcher):
        """The "foreign"/"alien"/"known-foreign" values are POSITIVE ownership
        verdicts -- 'this slot does NOT own these bytes' -- and a
        lineage-stamp coincidence must never override one, an
        oracle-failure retry (`known-foreign`) included."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        for reason in ("foreign", "alien", "known-foreign"):
            entry_id = self._stash_unresolved(
                switcher, self._g2(), reason=reason)
            assert switcher._adopt_stashed_login_for_slot(
                "2", "owner@example.com") is False, reason
            assert entry_id in switcher._store._list_unclaimed_credentials()
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)

    def test_a_live_uuid_resolving_to_another_slot_is_refused(
            self, switcher):
        """The row's own uuid can still resolve unambiguously to a
        DIFFERENT slot even when THIS slot carries none on file to
        contradict it with directly -- the same gap the r_email branch
        above already closes via `_slot_owning_resolved_identity`."""
        data = switcher._get_sequence_data()
        data["accounts"]["2"]["uuid"] = ""      # nothing on file to contradict
        switcher._write_json(switcher.sequence_file, data)
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        _strike(switcher, creds=g1)
        # Slot 1's own uuid ("uuid-1", from the base fixture) is what the
        # row names -- it belongs to account 1, not this one.
        entry_id = self._stash_unresolved(
            switcher, self._g2(), uuid="uuid-1", reason="api-key-mismatch")

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()

    def test_a_healthy_not_dead_slot_is_refused(self, switcher):
        """CONTROL (e): no strike at all -- the pre-check refuses before
        the lineage match is ever consulted."""
        g1 = self._g1()
        switcher._write_account_credentials("2", "owner@example.com", g1)
        entry_id = self._stash_unresolved(switcher, self._g2())

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        stored, _ = switcher._read_account_credentials_ex(
            "2", "owner@example.com")
        assert oauth.credential_fingerprint(stored) == \
            oauth.credential_fingerprint(g1)
        assert entry_id in switcher._store._list_unclaimed_credentials()


class TestWhatAnAdoptRefuses:
    _STAMP = _NOW_MS + 20 * _DAY_MS

    @pytest.fixture
    def switcher(self, temp_home, mock_claude_config, sample_sequence_data):
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        sample_sequence_data["accounts"]["2"]["email"] = "owner@example.com"
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-owner"
        sw._write_json(sw.sequence_file, sample_sequence_data)
        sw._write_account_credentials(
            "2", "owner@example.com", _dated("rt-g1", self._STAMP))
        _strike(sw, creds=_dated("rt-g1", self._STAMP))
        return sw

    def _row(self, sw, creds, uuid="uuid-owner", org=""):
        return sw._store._write_unclaimed_credential(creds, {
            "reason": "foreign",
            "configSlot": "1",
            "resolvedIdentity": {
                "uuid": uuid, "email": "owner@example.com",
                "organizationUuid": org,
            },
        })

    @pytest.mark.parametrize("door", ["stash", "switch"])
    def test_a_backup_that_cannot_be_read_is_not_written_over(
        self, switcher, monkeypatch, door,
    ):
        """The dead verdict read the backup; the adopt's own read fails."""
        monkeypatch.setattr(switcher, "_slot_token_dead", lambda *a, **k: True)
        monkeypatch.setattr(
            switcher, "_read_account_credentials_ex", lambda *a, **k: ("", True))
        written = []
        monkeypatch.setattr(
            switcher, "_write_account_credentials",
            lambda *a, **k: written.append(a))
        incoming = _dated("rt-g2", self._STAMP)

        if door == "switch":
            adopted = switcher._adopt_into_dead_slot(
                "2", incoming, switcher._get_sequence_data())
        else:
            self._row(switcher, incoming)
            adopted = switcher._adopt_stashed_login_for_slot(
                "2", "owner@example.com")

        assert adopted is False
        assert written == []

    def test_a_removed_accounts_login_is_not_taken_on_the_address(self, switcher):
        data = switcher._get_sequence_data()
        data["accounts"]["2"]["uuid"] = ""
        data["removedAccounts"] = [
            {"uuid": "uuid-gone", "organizationUuid": "org-gone"}]
        switcher._write_json(switcher.sequence_file, data)
        entry_id = self._row(
            switcher, _dated("rt-gone", self._STAMP),
            uuid="uuid-gone", org="org-gone")

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    @pytest.mark.parametrize(
        "looked_up_org, ids_org, adopted, ids_stored",
        [("", "org-y", False, False), ("org-x", "org-y", True, False),
         ("org-x", "org-x", True, True)],
        ids=["lookup-without-organization", "lookup-against-the-ids",
             "lookup-with-the-ids"],
    )
    def test_the_logins_own_ids_bound_a_match_on_the_uuid(
        self, switcher, looked_up_org, ids_org, adopted, ids_stored,
    ):
        """A lookup that names no organization leaves the login's ids standing.
        One that disproves them adopts the login without them."""
        data = switcher._get_sequence_data()
        data["accounts"]["2"]["organizationUuid"] = "org-x"
        switcher._write_json(switcher.sequence_file, data)
        held = _dated("rt-g1", self._STAMP)
        _strike(switcher, creds=held, org="org-x")
        bare = _dated("rt-g2", self._STAMP)
        blob = json.loads(bare)
        blob["claudeAiOauth"].update(
            accountUuid="uuid-owner", organizationUuid=ids_org)
        stamped = json.dumps(blob)
        entry_id = self._row(switcher, stamped, org=looked_up_org)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is adopted
        assert (entry_id in switcher._store._list_unclaimed_credentials()) \
            is not adopted
        assert switcher._read_account_credentials("2", "owner@example.com") == (
            (stamped if ids_stored else bare) if adopted else held)

    def test_the_logins_own_ids_bound_a_match_on_the_address(self, switcher):
        """A lookup that gave an address and no uuid cannot disprove them."""
        blob = json.loads(_dated("rt-g2", self._STAMP))
        blob["claudeAiOauth"]["accountUuid"] = "uuid-other"
        entry_id = self._row(switcher, json.dumps(blob), uuid="")

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert entry_id in switcher._store._list_unclaimed_credentials()

    @pytest.mark.parametrize("moved", ["roster", "backup", "lock"])
    def test_what_changes_during_the_wait_for_claude_codes_lock_stops_the_adopt(
        self, switcher, monkeypatch, moved,
    ):
        entry_id = self._row(switcher, _dated("rt-g2", self._STAMP))
        written = _dated("rt-signed-in-meanwhile", self._STAMP)

        @contextmanager
        def during_the_wait(**_kw):
            if moved == "lock":
                raise ClaudeCodeLockTimeout("held")
            if moved == "roster":  # a writer that takes no slot lock
                data = switcher._get_sequence_data()
                data["accounts"]["2"]["alias"] = "other"
                switcher._write_json(switcher.sequence_file, data)
            else:
                switcher._write_account_credentials(
                    "2", "owner@example.com", written)
            yield

        monkeypatch.setattr(
            switcher_module, "claude_credentials_lock", during_the_wait)

        assert switcher._adopt_stashed_login_for_slot(
            "2", "owner@example.com") is False
        assert switcher._read_account_credentials("2", "owner@example.com") == (
            written if moved == "backup" else _dated("rt-g1", self._STAMP))
        assert entry_id in switcher._store._list_unclaimed_credentials()
