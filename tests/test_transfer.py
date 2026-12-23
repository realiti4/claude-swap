"""Tests for the export/import (transfer) module."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import macos_keychain, oauth
from claude_swap.exceptions import TransferError
from claude_swap.locking import FileLock
from claude_swap.macos_keychain import KeychainError
from claude_swap.models import Platform
from claude_swap.paths import get_credentials_path
from claude_swap.oauth import credential_fingerprint
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.transfer import export_accounts, import_accounts
from claude_swap.usage_store import FetchRecord


def _raise_locked(*args, **kwargs):
    """Stand-in for a locked/unavailable Keychain operation."""
    raise KeychainError("locked")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


SAMPLE_CREDS = {"accessToken": "tok-1", "refreshToken": "rtok-1", "expiresAt": 9999}
SAMPLE_CONFIG = {
    "oauthAccount": {
        "emailAddress": "user@example.com",
        "accountUuid": "acct-uuid",
        "organizationUuid": "org-uuid",
        "organizationName": "Acme",
    }
}


def _linux_switcher(home: Path) -> ClaudeAccountSwitcher:
    """Create a switcher with file-based (Linux) credential storage."""
    s = ClaudeAccountSwitcher()
    s.platform = Platform.LINUX
    s._setup_directories()
    s._init_sequence_file()
    return s


def _seed_account(
    switcher: ClaudeAccountSwitcher,
    num: int,
    email: str,
    org_uuid: str = "",
    org_name: str = "",
    creds: dict | None = None,
    config: dict | None = None,
    alias: str | None = None,
) -> None:
    """Write an account to backup + sequence.json."""
    creds_obj = creds if creds is not None else {**SAMPLE_CREDS, "_marker": email}
    config_obj = config if config is not None else {
        "oauthAccount": {
            "emailAddress": email,
            "accountUuid": f"acct-{num}",
            "organizationUuid": org_uuid,
            "organizationName": org_name,
        }
    }
    switcher._write_account_credentials(str(num), email, json.dumps(creds_obj))
    switcher._write_account_config(str(num), email, json.dumps(config_obj))

    data = switcher._get_sequence_data() or {
        "activeAccountNumber": None,
        "lastUpdated": "",
        "sequence": [],
        "accounts": {},
    }
    data["accounts"][str(num)] = {
        "email": email,
        "uuid": f"acct-{num}",
        "organizationUuid": org_uuid,
        "organizationName": org_name,
        "added": "2024-01-01T00:00:00Z",
    }
    if alias:
        data["accounts"][str(num)]["alias"] = alias
    if num not in data["sequence"]:
        data["sequence"].append(num)
        data["sequence"].sort()
    if data["activeAccountNumber"] is None:
        data["activeAccountNumber"] = num
    switcher._write_json(switcher.sequence_file, data)


# ---------------------------------------------------------------------------
# Round-trip
# ---------------------------------------------------------------------------


class TestRoundTrip:
    def test_export_import_round_trip(self, temp_home: Path):
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com", "org-a", "Org A")
        _seed_account(src, 2, "bob@example.com")

        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))

        # Sanity-check the file
        assert out_file.exists()
        envelope = json.loads(out_file.read_text())
        assert envelope["version"] == 1
        assert envelope["encrypted"] is False
        assert len(envelope["accounts"]) == 2
        assert {a["email"] for a in envelope["accounts"]} == {
            "alice@example.com",
            "bob@example.com",
        }

        # Import into a fresh home
        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(out_file))

                seq = dst._get_sequence_data()
                assert seq is not None
                assert set(seq["accounts"].keys()) == {"1", "2"}
                assert seq["accounts"]["1"]["email"] == "alice@example.com"
                assert seq["accounts"]["1"]["organizationUuid"] == "org-a"

                # Credentials JSON parses and contains the marker
                creds_text = dst._read_account_credentials("1", "alice@example.com")
                assert json.loads(creds_text)["_marker"] == "alice@example.com"

    def test_active_state_carried_but_not_applied(self, temp_home: Path):
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "a@example.com")
        _seed_account(src, 2, "b@example.com")
        # Force active to slot 2
        data = src._get_sequence_data()
        data["activeAccountNumber"] = 2
        src._write_json(src.sequence_file, data)

        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))
        envelope = json.loads(out_file.read_text())
        assert envelope["activeAccountNumber"] == 2

        # Import into a destination with a different active account
        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                _seed_account(dst, 9, "local@example.com")
                data = dst._get_sequence_data()
                data["activeAccountNumber"] = 9
                dst._write_json(dst.sequence_file, data)

                import_accounts(dst, str(out_file))
                final = dst._get_sequence_data()
                assert final["activeAccountNumber"] == 9  # untouched


class TestAliasTransfer:
    """Alias round-trips through export/import, and collisions are handled."""

    def test_alias_round_trips(self, temp_home: Path):
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com", alias="dev")
        _seed_account(src, 2, "bob@example.com")

        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))
        envelope = json.loads(out_file.read_text())
        by_email = {a["email"]: a for a in envelope["accounts"]}
        assert by_email["alice@example.com"]["alias"] == "dev"
        assert "alias" not in by_email["bob@example.com"]

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(out_file))
                seq = dst._get_sequence_data()
                assert seq["accounts"]["1"]["alias"] == "dev"
                assert "alias" not in seq["accounts"]["2"]

    def test_import_alias_collision_with_local_drops_and_warns(self, temp_home: Path):
        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com", alias="dev")
        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))

        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                _seed_account(dst, 9, "existing@example.com", alias="dev")

                import_accounts(dst, str(out_file))

                seq = dst._get_sequence_data()
                assert seq["accounts"]["9"]["alias"] == "dev"  # local kept
                imported_num = next(
                    n for n, acc in seq["accounts"].items()
                    if acc["email"] == "alice@example.com"
                )
                assert "alias" not in seq["accounts"][imported_num]

    def test_import_reexport_of_same_account_keeps_own_alias(self, temp_home: Path):
        """Re-importing a backup of an account that already carries the same
        alias locally must not be treated as a collision with itself."""
        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com", alias="dev")
        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))

        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                _seed_account(dst, 1, "alice@example.com", alias="dev")

                import_accounts(dst, str(out_file), force=True)

                seq = dst._get_sequence_data()
                assert seq["accounts"]["1"]["alias"] == "dev"

    def test_import_duplicate_alias_within_export_rejected(self, temp_home: Path):
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com", alias="dev")
        _seed_account(src, 2, "bob@example.com", alias="dev")
        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))
        # Fabricate a duplicate alias in the exported envelope: export itself
        # can't produce this (uniqueness enforced at set-time), but a
        # hand-edited or foreign-tool-produced file could.
        envelope = json.loads(out_file.read_text())
        for acc in envelope["accounts"]:
            acc["alias"] = "dev"
        out_file.write_text(json.dumps(envelope))

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                with pytest.raises(TransferError):
                    import_accounts(dst, str(out_file))

    def test_import_invalid_alias_format_rejected(self, temp_home: Path):
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com")
        out_file = temp_home / "backup.cswap"
        export_accounts(src, str(out_file))
        envelope = json.loads(out_file.read_text())
        envelope["accounts"][0]["alias"] = "123"  # purely numeric — invalid
        out_file.write_text(json.dumps(envelope))

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                with pytest.raises(TransferError):
                    import_accounts(dst, str(out_file))


# ---------------------------------------------------------------------------
# Selective export
# ---------------------------------------------------------------------------


class TestImportUnderTheLock:
    """import reads, decides and writes each account in one locked step."""

    def test_an_account_added_while_an_entry_is_written_is_kept(
        self, temp_home: Path
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        out = temp_home / "both.cswap"
        export_accounts(s, str(out))
        for num in ("1", "2"):
            s.remove_account(num, assume_yes=True)

        write_creds, write_json = s._write_account_credentials, s._write_json
        held = []
        other = threading.Thread(
            target=lambda: _linux_switcher(temp_home).add_account_from_token(
                "tok-c", "carol@example.com"
            )
        )

        def is_held() -> bool:
            lock = FileLock(s.lock_file)
            free = lock.acquire(timeout=0)
            if free:
                lock.release()
            return not free

        def creds(*args):
            held.append(is_held())
            if other.ident is None:
                other.start()
                other.join(1)  # done by then, unless it waits for the lock
            write_creds(*args)

        def roster(path, data):
            if path == s.sequence_file:
                held.append(is_held())
            write_json(path, data)

        with patch.object(s, "_write_account_credentials", creds), \
             patch.object(s, "_write_json", roster):
            import_accounts(s, str(out))
        other.join()

        emails = [a["email"] for a in s._get_sequence_data()["accounts"].values()]
        assert sorted(emails) == [
            "alice@example.com", "bob@example.com", "carol@example.com",
        ]
        assert held and all(held)

    def test_an_alias_taken_after_the_file_was_checked_is_dropped(
        self, temp_home: Path, capsys
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", alias="work")
        out = temp_home / "alice.cswap"
        export_accounts(s, str(out))
        s.remove_account("1", assume_yes=True)
        _seed_account(s, 2, "bob@example.com")
        setup = s._setup_directories

        def take_the_alias():
            setup()
            _linux_switcher(temp_home).set_alias("2", "work")

        with patch.object(s, "_setup_directories", take_the_alias):
            import_accounts(s, str(out))

        aliases = [
            (a["email"], a.get("alias"))
            for a in s._get_sequence_data()["accounts"].values()
        ]
        assert sorted(aliases) == [
            ("alice@example.com", None), ("bob@example.com", "work"),
        ]
        assert "dropping the imported alias" in capsys.readouterr().err


class TestSelectiveExport:
    def test_export_single_by_number(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "a@example.com")
        _seed_account(s, 2, "b@example.com")

        out = temp_home / "one.cswap"
        export_accounts(s, str(out), account="2")
        envelope = json.loads(out.read_text())
        assert len(envelope["accounts"]) == 1
        assert envelope["accounts"][0]["email"] == "b@example.com"

    def test_export_single_by_email(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "a@example.com")
        _seed_account(s, 2, "b@example.com")

        out = temp_home / "one.cswap"
        export_accounts(s, str(out), account="a@example.com")
        envelope = json.loads(out.read_text())
        assert envelope["accounts"][0]["email"] == "a@example.com"

    def test_export_unknown_number_raises(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "a@example.com")

        with pytest.raises(TransferError, match="account not found"):
            export_accounts(s, str(temp_home / "x.cswap"), account="999")

    def test_export_no_accounts_raises(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        with pytest.raises(TransferError, match="no accounts to export"):
            export_accounts(s, str(temp_home / "x.cswap"))


# ---------------------------------------------------------------------------
# Conflict / force semantics
# ---------------------------------------------------------------------------


class TestConflictPolicy:
    def test_skip_when_account_exists_without_force(self, temp_home: Path, capsys):
        src = _linux_switcher(temp_home)
        _seed_account(src, 1, "alice@example.com", "org-a")
        out = temp_home / "b.cswap"
        export_accounts(src, str(out))

        # Re-import into the same home → should skip
        import_accounts(src, str(out), force=False)
        captured = capsys.readouterr()
        assert "Skipped alice@example.com" in captured.err
        # Sequence still has only slot 1
        seq = src._get_sequence_data()
        assert list(seq["accounts"].keys()) == ["1"]

    def test_force_overwrites_existing_slot_in_place(
        self, temp_home: Path, capsys
    ):
        """Critical: --force updates the local matching slot, NOT the exported slot.

        Setup: local slot 3 has alice@x.com. Local slot 1 has bob@x.com (different
        account). Exported file says alice's slot was 1. After --force import:
        - alice's data MUST be written to slot 3 (in place)
        - bob (slot 1) MUST be untouched
        """
        s = _linux_switcher(temp_home)
        _seed_account(s, 3, "alice@example.com", "org-a", "Org A")
        # Export alice while she's at slot 3 (so exported "number" = 3)
        out = temp_home / "alice.cswap"
        export_accounts(s, str(out), account="3")
        # Hand-edit envelope to claim slot 1 (simulates an export from another machine)
        env = json.loads(out.read_text())
        env["accounts"][0]["number"] = 1
        # Bump the credential so we can verify overwrite happened
        env["accounts"][0]["credentials"]["_marker"] = "ALICE_NEW"
        out.write_text(json.dumps(env))

        # Add bob to slot 1 locally
        _seed_account(s, 1, "bob@example.com")

        bob_creds_before = s._read_account_credentials("1", "bob@example.com")

        import_accounts(s, str(out), force=True)

        captured = capsys.readouterr()
        assert "Overwrote alice@example.com (slot 3)" in captured.err

        # Alice still at slot 3 with new marker
        alice_creds = s._read_account_credentials("3", "alice@example.com")
        assert json.loads(alice_creds)["_marker"] == "ALICE_NEW"

        # Bob untouched at slot 1
        bob_creds_after = s._read_account_credentials("1", "bob@example.com")
        assert bob_creds_after == bob_creds_before

        seq = s._get_sequence_data()
        assert seq["accounts"]["1"]["email"] == "bob@example.com"
        assert seq["accounts"]["3"]["email"] == "alice@example.com"

    def test_import_over_live_login_hints_force_activation(
        self, temp_home: Path, capsys
    ):
        """Overwriting the stored backup of the current live login prints the
        --switch-to --force activation hint (issue #79 follow-up): a plain
        switch would back the stale live creds up over the fresh import."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a", "Org A")
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "alice@example.com",
                "accountUuid": "acct-1",
                "organizationUuid": "org-a",
                "organizationName": "Org A",
            }
        }))
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-stale-live"}}
        ))
        out = temp_home / "alice.cswap"
        export_accounts(s, str(out))

        import_accounts(s, str(out), force=True)

        err = capsys.readouterr().err
        assert "alice@example.com is your current live login" in err
        assert "cswap --switch-to 1 --force" in err

    def test_import_without_matching_live_login_prints_no_hint(
        self, temp_home: Path, capsys
    ):
        """No activation hint when the live login isn't among the imported
        accounts (its stored backup was not rewritten)."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a", "Org A")
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "bob@example.com",
                "accountUuid": "acct-bob",
            }
        }))
        out = temp_home / "alice.cswap"
        export_accounts(s, str(out))

        import_accounts(s, str(out), force=True)

        assert "current live login" not in capsys.readouterr().err

    def test_slot_allocation_when_exported_slot_taken(self, temp_home: Path):
        """Imported account's exported slot is taken by a different account
        (no email match) → allocate next available slot (max+1, mirrors
        add_account semantics; gaps are not filled)."""
        # Source: alice at slot 1
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        with patch("pathlib.Path.home", return_value=src_home):
            with patch.dict(os.environ, {"HOME": str(src_home)}):
                src = _linux_switcher(src_home)
                _seed_account(src, 1, "alice@example.com")
                out = src_home / "a.cswap"
                export_accounts(src, str(out))

        # Destination already has bob at slot 1 (different account)
        dst = _linux_switcher(temp_home)
        _seed_account(dst, 1, "bob@example.com")

        import_accounts(dst, str(out))

        seq = dst._get_sequence_data()
        # Alice should land at slot 2 (next free)
        assert seq["accounts"]["1"]["email"] == "bob@example.com"
        assert seq["accounts"]["2"]["email"] == "alice@example.com"


# ---------------------------------------------------------------------------
# Cross-platform credential translation
# ---------------------------------------------------------------------------


class TestCrossPlatform:
    def test_export_macos_keychain_import_linux_files(self, temp_home: Path):
        """Export from a macOS switcher (Keychain-backed via the ``security``
        wrapper, faked in-memory by the autouse ``block_real_keychain`` guard),
        then import into a Linux switcher and verify the credential file appears."""
        mac_switcher = ClaudeAccountSwitcher()
        mac_switcher.platform = Platform.MACOS
        mac_switcher._setup_directories()
        mac_switcher._init_sequence_file()

        _seed_account(mac_switcher, 1, "alice@example.com", "org-a")

        out = temp_home / "x.cswap"
        export_accounts(mac_switcher, str(out))

        # Import into a Linux destination (file-based credentials)
        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(out))

                cred_file = (
                    dst.credentials_dir / ".creds-1-alice@example.com.enc"
                )
                assert cred_file.exists()


# ---------------------------------------------------------------------------
# Path traversal & validation
# ---------------------------------------------------------------------------


class TestValidation:
    def _make_envelope(self, email: str = "user@example.com", number=1) -> dict:
        return {
            "version": 1,
            "exportedAt": "2026-01-01T00:00:00Z",
            "exportedFrom": "linux",
            "swapVersion": "0.0.0",
            "encrypted": False,
            "activeAccountNumber": number if isinstance(number, int) else None,
            "accounts": [
                {
                    "number": number,
                    "email": email,
                    "uuid": "u",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                    "credentials": SAMPLE_CREDS,
                    "config": SAMPLE_CONFIG,
                }
            ],
        }

    def test_path_traversal_email_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope(email="../../evil")
        f = temp_home / "evil.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="invalid or missing email"):
            import_accounts(s, str(f))

        # Verify nothing escaped
        for parent in [temp_home.parent, temp_home.parent.parent]:
            assert not (parent / ".creds-1-..").exists()

    def test_negative_slot_number_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope(number=-1)
        f = temp_home / "neg.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="invalid slot number"):
            import_accounts(s, str(f))

    def test_zero_slot_number_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope(number=0)
        f = temp_home / "zero.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="invalid slot number"):
            import_accounts(s, str(f))

    def test_string_slot_number_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope(number="../")  # type: ignore[arg-type]
        f = temp_home / "str.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="invalid slot number"):
            import_accounts(s, str(f))

    def test_missing_version_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope()
        env.pop("version")
        f = temp_home / "v.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="unsupported export version"):
            import_accounts(s, str(f))

    def test_wrong_version_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope()
        env["version"] = 2
        f = temp_home / "v.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="unsupported export version"):
            import_accounts(s, str(f))

    def test_encrypted_flag_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = self._make_envelope()
        env["encrypted"] = True
        f = temp_home / "e.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="encrypted exports are not supported"):
            import_accounts(s, str(f))

    def test_malformed_top_level_json_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        f = temp_home / "bad.cswap"
        f.write_text("{not json")

        with pytest.raises(TransferError, match="not valid JSON"):
            import_accounts(s, str(f))

    def test_credentials_garbage_string_rejected(self, temp_home: Path):
        # A non-key string credential is interpreted as an API-key account and
        # rejected because it isn't a bare sk-ant-… key.
        s = _linux_switcher(temp_home)
        env = self._make_envelope()
        env["accounts"][0]["credentials"] = "a string"
        f = temp_home / "c.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="must be a raw sk-ant-"):
            import_accounts(s, str(f))

    def test_credentials_non_object_non_string_rejected(self, temp_home: Path):
        # A list/number credential is neither a raw key nor a JSON object.
        s = _linux_switcher(temp_home)
        env = self._make_envelope()
        env["accounts"][0]["credentials"] = [1, 2, 3]
        f = temp_home / "c.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="must be a JSON object"):
            import_accounts(s, str(f))

    @pytest.mark.parametrize(
        "field", ["organizationUuid", "organizationName", "uuid", "added"]
    )
    @pytest.mark.parametrize("bad_value", [["a", "b"], {"x": 1}, 42])
    def test_string_fields_reject_non_string_types(
        self, temp_home: Path, field: str, bad_value
    ):
        """Org/uuid/added fields must be strings — a list/dict/int would
        otherwise blow up downstream (unhashable in seen_keys, broken
        composite-key matching, garbage in sequence.json)."""
        s = _linux_switcher(temp_home)
        env = self._make_envelope()
        env["accounts"][0][field] = bad_value
        f = temp_home / "bad.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match=f"{field} for .* must be a string"):
            import_accounts(s, str(f))

        # Account 1 must NOT have leaked through
        seq = s._get_sequence_data()
        assert seq is None or seq.get("accounts", {}) == {}

    def test_missing_file_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        with pytest.raises(TransferError, match="not found"):
            import_accounts(s, str(temp_home / "nope.cswap"))

    def test_still_encrypted_file_rejected(self, temp_home: Path):
        """`cswap export - | gpg -c > backup.gpg` is documented, so importing
        the result without decrypting it first is the obvious slip. The
        undecrypted bytes must surface as a TransferError carrying the decrypt
        hint, not as a bare UnicodeDecodeError."""
        s = _linux_switcher(temp_home)
        blob = temp_home / "backup.cswap.gpg"
        # Head of a real `gpg -c` payload: the OpenPGP packet tag plus the
        # symmetric-key-encrypted session-key packet, invalid UTF-8 at byte 0.
        blob.write_bytes(b"\x8c\x0d\x04\x09\x03\x02\xff\xd8\xab\x12\x00\xff\xfe")

        with pytest.raises(TransferError, match="decrypt"):
            import_accounts(s, str(blob))

    def test_directory_source_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        src = temp_home / "backups"
        src.mkdir()

        with pytest.raises(TransferError, match="not a directory"):
            import_accounts(s, str(src))


# ---------------------------------------------------------------------------
# Stdin / stdout pipe support
# ---------------------------------------------------------------------------


class TestPipeMode:
    def test_export_to_stdout_writes_only_json(self, temp_home: Path, capsys):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        export_accounts(s, "-")
        captured = capsys.readouterr()

        # stdout is pure JSON
        env = json.loads(captured.out)
        assert env["version"] == 1
        assert env["accounts"][0]["email"] == "alice@example.com"
        # Summary suppressed in stdout mode (no "Exported" line on stderr either)
        assert "Exported" not in captured.err

    def test_import_from_stdin(self, temp_home: Path):
        # Build an envelope and feed it through stdin
        env = {
            "version": 1,
            "exportedAt": "2026-01-01T00:00:00Z",
            "exportedFrom": "linux",
            "swapVersion": "0.0.0",
            "encrypted": False,
            "activeAccountNumber": 1,
            "accounts": [
                {
                    "number": 1,
                    "email": "alice@example.com",
                    "uuid": "u",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                    "credentials": SAMPLE_CREDS,
                    "config": SAMPLE_CONFIG,
                }
            ],
        }
        s = _linux_switcher(temp_home)
        with patch.object(sys, "stdin", io.StringIO(json.dumps(env))):
            import_accounts(s, "-")

        seq = s._get_sequence_data()
        assert seq["accounts"]["1"]["email"] == "alice@example.com"

    def test_import_from_stdin_rejects_binary(self, temp_home: Path):
        """`cat backup.gpg | cswap import -` is the pipe-mode form of the same
        slip: a strict-UTF-8 stdin raises while reading, before any JSON is
        parsed, so the guard has to sit on the read itself."""
        s = _linux_switcher(temp_home)
        stdin = io.TextIOWrapper(
            io.BytesIO(b"\x8c\x0d\x04\x09\x03\x02\xff\xd8\xab\x12\x00\xff\xfe"),
            encoding="utf-8",
        )
        with patch.object(sys, "stdin", stdin):
            with pytest.raises(TransferError, match="decrypt"):
                import_accounts(s, "-")


# ---------------------------------------------------------------------------
# Empty home
# ---------------------------------------------------------------------------


class TestEmptyHome:
    def test_import_into_empty_home_initializes_sequence(self, temp_home: Path):
        # Source
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        with patch("pathlib.Path.home", return_value=src_home):
            with patch.dict(os.environ, {"HOME": str(src_home)}):
                src = _linux_switcher(src_home)
                _seed_account(src, 1, "alice@example.com")
                out = src_home / "x.cswap"
                export_accounts(src, str(out))

        # Destination has no backup directory at all
        dst_home = temp_home.parent / "empty"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = ClaudeAccountSwitcher()
                dst.platform = Platform.LINUX
                # Don't pre-init — verify import does it
                assert not dst.sequence_file.exists()

                import_accounts(dst, str(out))

                assert dst.sequence_file.exists()
                seq = dst._get_sequence_data()
                assert seq["accounts"]["1"]["email"] == "alice@example.com"


# ---------------------------------------------------------------------------
# File permissions
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only chmod check")
class TestFilePermissions:
    def test_export_file_is_0600(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        out = temp_home / "x.cswap"
        export_accounts(s, str(out))

        mode = os.stat(out).st_mode & 0o777
        assert mode == 0o600

    def test_export_onto_a_symlink_replaces_the_link_not_its_target(
        self, temp_home: Path
    ):
        """The destination is user-typed and may sit in a shared directory:
        a planted link must not redirect the export (refresh tokens) onto
        another file. The link is replaced; its old target is untouched."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        decoy = temp_home / "decoy.txt"
        decoy.write_text("decoy", encoding="utf-8")
        out = temp_home / "x.cswap"
        out.symlink_to(decoy)

        export_accounts(s, str(out))

        assert not out.is_symlink()
        assert '"accounts"' in out.read_text(encoding="utf-8")
        assert decoy.read_text(encoding="utf-8") == "decoy"

    def test_export_temp_file_never_created_world_readable(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The export payload carries a live OAuth refresh token, so the temp
        file backing it must be 0600 from the instant it is created — never a
        write-then-chmod sequence that leaves it at the umask-derived default
        (typically world-readable) for any window. Spies on tempfile.mkstemp
        (rather than just checking the final path) so this fails loudly if the
        implementation ever regresses to Path.write_text + a later chmod: a
        permissive umask that would produce 0o644 under that pattern must
        still yield 0o600 immediately at creation.
        """
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        out = temp_home / "x.cswap"

        real_mkstemp = tempfile.mkstemp
        modes_at_creation = []

        def spying_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            modes_at_creation.append(os.fstat(fd).st_mode & 0o777)
            return fd, path

        monkeypatch.setattr(tempfile, "mkstemp", spying_mkstemp)
        old_umask = os.umask(0o022)  # permissive: 0o644 if write_text created it
        try:
            export_accounts(s, str(out))
        finally:
            os.umask(old_umask)

        assert modes_at_creation == [0o600]


# ---------------------------------------------------------------------------
# Validate-all-before-write atomicity
# ---------------------------------------------------------------------------


class TestValidateAllBeforeWrite:
    def test_malformed_later_account_does_not_partial_write(self, temp_home: Path):
        """If account 2 fails validation, account 1 must NOT have been written."""
        s = _linux_switcher(temp_home)
        env = {
            "version": 1,
            "exportedAt": "2026-01-01T00:00:00Z",
            "exportedFrom": "linux",
            "swapVersion": "0.0.0",
            "encrypted": False,
            "activeAccountNumber": 1,
            "accounts": [
                {
                    "number": 1,
                    "email": "alice@example.com",
                    "uuid": "u1",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                    "credentials": SAMPLE_CREDS,
                    "config": SAMPLE_CONFIG,
                },
                {
                    "number": 2,
                    "email": "../../evil",  # path traversal -> validation fails
                    "uuid": "u2",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                    "credentials": SAMPLE_CREDS,
                    "config": SAMPLE_CONFIG,
                },
            ],
        }
        f = temp_home / "bad.cswap"
        f.write_text(json.dumps(env))

        with pytest.raises(TransferError, match="invalid or missing email"):
            import_accounts(s, str(f))

        # Account 1 must NOT have been written
        seq = s._get_sequence_data()
        assert seq is not None
        assert seq.get("accounts", {}) == {}, (
            "validation must complete for ALL accounts before any writes"
        )
        # No credential file leaked
        assert not list(s.credentials_dir.glob("*alice*"))
        assert not list(s.configs_dir.glob("*alice*"))

    def test_duplicate_account_in_export_rejected(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        env = {
            "version": 1,
            "exportedAt": "2026-01-01T00:00:00Z",
            "exportedFrom": "linux",
            "swapVersion": "0.0.0",
            "encrypted": False,
            "activeAccountNumber": 1,
            "accounts": [
                {
                    "number": 1,
                    "email": "alice@example.com",
                    "uuid": "u1",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                    "credentials": SAMPLE_CREDS,
                    "config": SAMPLE_CONFIG,
                },
                {
                    "number": 2,
                    "email": "alice@example.com",
                    "uuid": "u1",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                    "credentials": SAMPLE_CREDS,
                    "config": SAMPLE_CONFIG,
                },
            ],
        }
        f = temp_home / "dup.cswap"
        f.write_text(json.dumps(env))
        with pytest.raises(TransferError, match="duplicate account"):
            import_accounts(s, str(f))


# ---------------------------------------------------------------------------
# Clean-home activation (post-import on fresh machine)
# ---------------------------------------------------------------------------


class TestCleanHomeActivation:
    """After import on a fresh machine, switch_to / switch should activate
    the imported account into the live vault even though no Claude Code
    session has logged in yet."""

    def _seed_and_export(self, src_home: Path) -> Path:
        with patch("pathlib.Path.home", return_value=src_home):
            with patch.dict(os.environ, {"HOME": str(src_home)}):
                src = _linux_switcher(src_home)
                _seed_account(src, 1, "alice@example.com")
                _seed_account(src, 2, "bob@example.com")
                # Mark slot 2 as the active one in the export
                data = src._get_sequence_data()
                data["activeAccountNumber"] = 2
                src._write_json(src.sequence_file, data)
                out = src_home / "backup.cswap"
                export_accounts(src, str(out))
                return out

    def test_switch_to_after_import_activates_target(self, temp_home: Path):
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(export_path))

                # No live ~/.claude.json exists yet on the "fresh" machine
                config_path = dst._get_claude_config_path()
                assert not config_path.exists()

                # Stub list_accounts (post-switch network call) to keep test offline
                with patch.object(dst, "list_accounts"):
                    dst.switch_to("1")

                # Live config + live credentials now exist for alice
                assert config_path.exists()
                live_config = json.loads(config_path.read_text())
                assert live_config["oauthAccount"]["emailAddress"] == "alice@example.com"

                live_creds_path = dst_home / ".claude" / ".credentials.json"
                assert live_creds_path.exists()
                live_creds = json.loads(live_creds_path.read_text())
                assert live_creds["_marker"] == "alice@example.com"

                seq = dst._get_sequence_data()
                assert seq["activeAccountNumber"] == 1

    def test_switch_rotate_after_import_uses_active_from_envelope(
        self, temp_home: Path
    ):
        """Import on a clean home should preserve the envelope's
        activeAccountNumber (slot 2 = bob), so a subsequent --switch lands
        on bob without any manual setup."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(export_path))

                # Import alone must propagate the envelope's active slot.
                seq = dst._get_sequence_data()
                assert seq["activeAccountNumber"] == 2

                config_path = dst._get_claude_config_path()
                assert not config_path.exists()

                with patch.object(dst, "list_accounts"):
                    dst.switch()

                live_config = json.loads(config_path.read_text())
                assert live_config["oauthAccount"]["emailAddress"] == "bob@example.com"
                seq = dst._get_sequence_data()
                assert seq["activeAccountNumber"] == 2

    def test_import_preserves_existing_active_account(self, temp_home: Path):
        """If destination already has an active selection, import must NOT
        overwrite it with the envelope's value."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)  # envelope active = 2

        # Destination already has its own active account in slot 5
        dst = _linux_switcher(temp_home)
        _seed_account(dst, 5, "local@example.com")
        seq = dst._get_sequence_data()
        seq["activeAccountNumber"] = 5
        dst._write_json(dst.sequence_file, seq)

        import_accounts(dst, str(export_path))

        # User's existing active stays intact
        final = dst._get_sequence_data()
        assert final["activeAccountNumber"] == 5

    def test_active_seeded_to_resolved_slot_not_envelope_slot(
        self, temp_home: Path
    ):
        """Mixed-state: destination has unrelated account at the envelope's
        active slot number, but the envelope's active account itself was
        imported into a *different* slot. activeAccountNumber must point
        at the resolved slot, NOT at the unrelated local account."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)  # envelope active = 2 (bob)

        # Destination has unrelated `local@example.com` at slot 2 and no
        # activeAccountNumber set. Bob will be allocated to a different slot
        # because slot 2 is already taken by an unrelated account.
        dst = _linux_switcher(temp_home)
        _seed_account(dst, 2, "local@example.com")
        seq = dst._get_sequence_data()
        seq["activeAccountNumber"] = None
        dst._write_json(dst.sequence_file, seq)

        import_accounts(dst, str(export_path))

        final = dst._get_sequence_data()
        # local@example.com still owns slot 2
        assert final["accounts"]["2"]["email"] == "local@example.com"
        # bob was imported elsewhere
        bob_slot = next(
            num
            for num, acc in final["accounts"].items()
            if acc["email"] == "bob@example.com"
        )
        assert bob_slot != "2"
        # activeAccountNumber points at bob's resolved slot, NOT at slot 2 (local)
        assert final["activeAccountNumber"] == int(bob_slot)

    def test_clean_switch_preserves_existing_local_config(self, temp_home: Path):
        """Fresh-machine switch must preserve existing settings in ~/.claude.json
        when present, only overlaying oauthAccount — same merge semantics as
        the normal switch path. Common case: user logged out of Claude Code
        but kept their projects/MCP config in place."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                # Pre-existing local config: settings, projects, but no oauthAccount
                config_path = dst._get_claude_config_path()
                local_config = {
                    "tipsHistory": {"shown": ["welcome"]},
                    "projects": {
                        "/path/to/project": {
                            "mcpServers": {"memory": {"type": "stdio"}}
                        }
                    },
                    "userID": "local-user-id",
                    "numStartups": 42,
                }
                config_path.write_text(json.dumps(local_config))

                import_accounts(dst, str(export_path))

                with patch.object(dst, "list_accounts"):
                    dst.switch_to("1")

                merged = json.loads(config_path.read_text())
                # Local settings preserved
                assert merged["tipsHistory"] == {"shown": ["welcome"]}
                assert merged["projects"]["/path/to/project"]["mcpServers"] == {
                    "memory": {"type": "stdio"}
                }
                assert merged["userID"] == "local-user-id"
                assert merged["numStartups"] == 42
                # oauthAccount overlaid from imported config
                assert merged["oauthAccount"]["emailAddress"] == "alice@example.com"

    def test_clean_switch_fallback_when_local_config_malformed(self, temp_home: Path):
        """If ~/.claude.json exists but is malformed/empty, fall back to the
        imported config rather than crashing."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                config_path = dst._get_claude_config_path()
                config_path.write_text("{not valid json")

                import_accounts(dst, str(export_path))

                with patch.object(dst, "list_accounts"):
                    dst.switch_to("1")

                # Imported config wholesale (the malformed file is replaced)
                merged = json.loads(config_path.read_text())
                assert merged["oauthAccount"]["emailAddress"] == "alice@example.com"

    def test_a_valid_empty_config_is_spliced_not_called_unparseable(
        self, temp_home: Path
    ):
        """M-2: `is not None`, not truthiness.

        A valid but EMPTY `{}` config is readable and loses nothing by being
        spliced. Under a truthiness test it falls to the salvage branch, which
        copies the file aside and tells the user it "could not be parsed" —
        the same ""-vs-None conflation this whole PR exists to separate, one
        level up. The sibling malformed-config test cannot see it: `{not
        valid json` is genuinely unreadable, so both forms agree there.
        """
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                config_path = dst._get_claude_config_path()
                config_path.write_text("{}")

                import_accounts(dst, str(export_path))
                with patch.object(dst, "list_accounts"):
                    dst.switch_to("1")

                merged = json.loads(config_path.read_text())
                assert merged["oauthAccount"]["emailAddress"] == "alice@example.com"
                assert not list(config_path.parent.glob("*.unreadable-*")), (
                    "a valid empty config was salvaged and reported as "
                    "unparseable"
                )

    def test_active_seeded_when_envelope_active_was_skipped(
        self, temp_home: Path
    ):
        """If the envelope's active account already existed locally and was
        skipped (no --force), activeAccountNumber should still seed to the
        existing local slot — that's where the migration intends to land."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        export_path = self._seed_and_export(src_home)  # envelope active = 2 (bob)

        # Destination has bob at a different slot already, and alice not at all
        dst = _linux_switcher(temp_home)
        _seed_account(dst, 7, "bob@example.com")
        seq = dst._get_sequence_data()
        seq["activeAccountNumber"] = None
        dst._write_json(dst.sequence_file, seq)

        import_accounts(dst, str(export_path))  # no --force, so bob is skipped

        final = dst._get_sequence_data()
        assert final["accounts"]["7"]["email"] == "bob@example.com"
        # bob skipped → activeAccountNumber points at where bob lives (slot 7)
        assert final["activeAccountNumber"] == 7


# ---------------------------------------------------------------------------
# Slim vs full config payload
# ---------------------------------------------------------------------------


_BLOATED_CONFIG = {
    "oauthAccount": {
        "emailAddress": "alice@example.com",
        "accountUuid": "acct-uuid",
        "organizationUuid": "org-a",
        "organizationName": "Acme",
    },
    # Machine-local junk that must NOT cross machines by default
    "userID": "host-machine-identity",
    "anonymousId": "anon-host-id",
    "projects": {"/Users/host/repo": {}},
    "tipsHistory": {"welcome": 1, "shift-enter": 5},
    "cachedGrowthBookFeatures": {"flag-a": True, "flag-b": False},
    "appleTerminalBackupPath": "/Users/host/Library/Preferences/x.plist.bak",
    "numStartups": 42,
}


class TestSlimVsFullConfig:
    def test_default_export_strips_non_oauth_keys(self, temp_home: Path):
        """Default export must contain only oauthAccount in config — no
        machine identity (userID, anonymousId), local paths, or caches."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a", config=_BLOATED_CONFIG)

        out = temp_home / "slim.cswap"
        export_accounts(s, str(out))
        env = json.loads(out.read_text())

        cfg = env["accounts"][0]["config"]
        assert list(cfg.keys()) == ["oauthAccount"]
        assert cfg["oauthAccount"]["emailAddress"] == "alice@example.com"
        # Specifically verify the dangerous keys are gone
        for leaked in ("userID", "anonymousId", "projects", "appleTerminalBackupPath"):
            assert leaked not in cfg

    def test_full_export_preserves_all_keys(self, temp_home: Path):
        """`--full` opt-in keeps the entire ~/.claude.json — for same-PC
        backups where machine state is intentional."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a", config=_BLOATED_CONFIG)

        out = temp_home / "full.cswap"
        export_accounts(s, str(out), full=True)
        env = json.loads(out.read_text())

        cfg = env["accounts"][0]["config"]
        assert cfg == _BLOATED_CONFIG

    def test_export_missing_oauthAccount_raises(self, temp_home: Path):
        """If the source config somehow lacks oauthAccount, slim export
        must fail loudly — there's nothing to switch to without it."""
        s = _linux_switcher(temp_home)
        _seed_account(
            s, 1, "alice@example.com", config={"projects": {}, "userID": "x"}
        )

        with pytest.raises(TransferError, match="missing oauthAccount"):
            export_accounts(s, str(temp_home / "x.cswap"))

    def test_slim_export_round_trip_to_fresh_machine(self, temp_home: Path):
        """End-to-end: bloated source config → slim export → import on
        clean home → switch_to → live ~/.claude.json contains oauthAccount,
        and the source machine's userID/anonymousId did NOT cross over."""
        src_home = temp_home.parent / "src"
        src_home.mkdir()
        with patch("pathlib.Path.home", return_value=src_home):
            with patch.dict(os.environ, {"HOME": str(src_home)}):
                src = _linux_switcher(src_home)
                _seed_account(
                    src, 1, "alice@example.com", "org-a", config=_BLOATED_CONFIG
                )
                export_path = src_home / "x.cswap"
                export_accounts(src, str(export_path))

        dst_home = temp_home.parent / "dst"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(export_path))

                with patch.object(dst, "list_accounts"):
                    dst.switch_to("1")

                live = json.loads(dst._get_claude_config_path().read_text())
                assert live["oauthAccount"]["emailAddress"] == "alice@example.com"
                # Source machine identity must NOT have leaked over
                assert live.get("userID") != "host-machine-identity"
                assert live.get("anonymousId") != "anon-host-id"
                assert "appleTerminalBackupPath" not in live


class TestSlimVsFullCredentials:
    """#135 follow-up: default exports carry only the account's own login.
    Machine-shared MCP/plugin OAuth state is owned by whichever machine the
    export lands on, and the device-bound trustedDeviceToken is meaningless
    off-device — neither belongs in a cross-machine file."""

    _SIBLINGED_CREDS = {
        "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live"},
        "mcpOAuth": {"linear": {"refreshToken": "mcp-rt"}},
        "trustedDeviceToken": "device-token-a",
        "someFutureField": {"value": 1},
    }

    def test_default_export_keeps_only_claude_ai_oauth(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(
            s, 1, "alice@example.com", "org-a", creds=self._SIBLINGED_CREDS
        )

        out = temp_home / "slim.cswap"
        export_accounts(s, str(out))
        env = json.loads(out.read_text())

        assert env["accounts"][0]["credentials"] == {
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live"}
        }

    def test_full_export_keeps_entire_credential_object(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(
            s, 1, "alice@example.com", "org-a", creds=self._SIBLINGED_CREDS
        )

        out = temp_home / "full.cswap"
        export_accounts(s, str(out), full=True)
        env = json.loads(out.read_text())

        assert env["accounts"][0]["credentials"] == self._SIBLINGED_CREDS

    def test_legacy_shape_without_claude_ai_oauth_exports_verbatim(
        self, temp_home: Path
    ):
        # Pre-claudeAiOauth blobs (top-level tokens) have no sibling keys to
        # strip and must keep round-tripping untouched.
        legacy = {"accessToken": "tok-legacy", "refreshToken": "rt-legacy"}
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a", creds=legacy)

        out = temp_home / "legacy.cswap"
        export_accounts(s, str(out))
        env = json.loads(out.read_text())

        assert env["accounts"][0]["credentials"] == legacy


# ---------------------------------------------------------------------------
# Issue #41: tolerate broken slots in export
# ---------------------------------------------------------------------------


class TestExportUnderARelabelledConfig:
    """#489: the config names account 1 while the live login is account 2's,
    which is what another host's relabel leaves behind."""

    def test_live_login_is_exported_with_the_slot_it_belongs_to(
        self, temp_home: Path
    ):
        """Account 2 gets the live login and its own stored config. Account 1
        gets its own stored login, not the live one, and the live config that
        names it is not paired with account 2's login."""
        s = _linux_switcher(temp_home)
        for num, email in ((1, "a@example.com"), (2, "b@example.com")):
            _seed_account(s, num, email, creds={"claudeAiOauth": {
                "accessToken": f"at-{num}", "refreshToken": f"rt-{num}",
            }})
        # Raw, as Claude Code writes it: cswap's writer drops the ids.
        get_credentials_path().write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "at-2-live", "refreshToken": "rt-2-live",
            "accountUuid": "acct-2",
        }}))
        s._write_json(s._get_claude_config_path(), {"oauthAccount": {
            "emailAddress": "a@example.com", "accountUuid": "acct-1",
            "organizationUuid": "", "organizationName": "",
        }})

        out_file = temp_home / "backup.cswap"
        export_accounts(s, str(out_file))
        accounts = {
            a["number"]: a for a in json.loads(out_file.read_text())["accounts"]
        }
        assert accounts[2]["credentials"]["claudeAiOauth"]["refreshToken"] == "rt-2-live"
        assert accounts[2]["config"]["oauthAccount"]["emailAddress"] == "b@example.com"
        assert accounts[1]["credentials"]["claudeAiOauth"]["refreshToken"] == "rt-1"
        assert accounts[1]["config"]["oauthAccount"]["emailAddress"] == "a@example.com"

    def test_switch_landing_during_the_export_does_not_mix_accounts(
        self, temp_home: Path
    ):
        """Account 2 is live when the export starts and a switch to account 1
        lands while it runs. Account 2's entry keeps the login and the config
        that were read as account 2's, not what the live store holds later."""
        s = _linux_switcher(temp_home)
        for num, email in ((1, "a@example.com"), (2, "b@example.com")):
            _seed_account(s, num, email, creds={"claudeAiOauth": {
                "accessToken": f"at-{num}", "refreshToken": f"rt-{num}",
            }})
        s._store._write_active_credentials_file(json.dumps({"claudeAiOauth": {
            "accessToken": "at-2-live", "refreshToken": "rt-2-live",
            "accountUuid": "acct-2",
        }}))
        s._write_json(s._get_claude_config_path(), {"oauthAccount": {
            "emailAddress": "b@example.com", "accountUuid": "acct-2",
            "organizationUuid": "", "organizationName": "",
        }})

        read_backup = s._read_account_credentials
        switched: list[dict] = []

        def read_backup_then_switch(*args, **kwargs):
            """Runs the switch at the export's first backup read, which comes
            after it has read the live login."""
            if not switched:
                switched.append({})
                switched[0] = s.switch_to("1", json_output=True)
            return read_backup(*args, **kwargs)

        out_file = temp_home / "backup.cswap"
        with patch.object(
            s, "_read_account_credentials", side_effect=read_backup_then_switch
        ):
            export_accounts(s, str(out_file))

        assert switched[0]["switched"] is True
        accounts = {
            a["number"]: a for a in json.loads(out_file.read_text())["accounts"]
        }
        assert accounts[2]["credentials"]["claudeAiOauth"]["refreshToken"] == "rt-2-live"
        assert accounts[2]["config"]["oauthAccount"]["emailAddress"] == "b@example.com"
        assert accounts[1]["credentials"]["claudeAiOauth"]["refreshToken"] == "rt-1"
        assert accounts[1]["config"]["oauthAccount"]["emailAddress"] == "a@example.com"


class TestExportSkipsBrokenSlots:
    """Issue #41: --export (all accounts) should warn-and-skip slots whose
    backup credentials or config are missing, instead of aborting. --export
    with an explicit --account must keep failing for that one slot."""

    def _break_credentials(self, switcher: ClaudeAccountSwitcher, num: int, email: str) -> None:
        cred_file = (
            switcher.credentials_dir / f".creds-{num}-{email}.enc"
        )
        if cred_file.exists():
            cred_file.unlink()

    def _break_config(self, switcher: ClaudeAccountSwitcher, num: int, email: str) -> None:
        cfg_file = (
            switcher.configs_dir / f".claude-config-{num}-{email}.json"
        )
        if cfg_file.exists():
            cfg_file.unlink()

    def test_all_accounts_skips_missing_credentials_with_stderr_warning(
        self, temp_home: Path, capsys
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        self._break_credentials(s, 1, "alice@example.com")

        out = temp_home / "backup.cswap"
        export_accounts(s, str(out))

        envelope = json.loads(out.read_text())
        emails = [a["email"] for a in envelope["accounts"]]
        assert emails == ["bob@example.com"]

        captured = capsys.readouterr()
        # Warning must be on stderr, not stdout, so pipe mode stays JSON-clean.
        assert "Skipping Account-1" in captured.err
        assert "alice@example.com" in captured.err
        assert "Skipping Account-1" not in captured.out

    def test_all_accounts_skips_missing_config_with_stderr_warning(
        self, temp_home: Path, capsys
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        self._break_config(s, 1, "alice@example.com")

        out = temp_home / "backup.cswap"
        export_accounts(s, str(out))

        envelope = json.loads(out.read_text())
        assert [a["email"] for a in envelope["accounts"]] == ["bob@example.com"]
        assert "Skipping Account-1" in capsys.readouterr().err

    def test_explicit_account_with_missing_credentials_hard_fails(
        self, temp_home: Path
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        self._break_credentials(s, 1, "alice@example.com")

        from claude_swap.exceptions import CredentialReadError

        with pytest.raises(CredentialReadError, match="no backup credentials"):
            export_accounts(
                s, str(temp_home / "x.cswap"), account="1"
            )

    def test_explicit_account_with_missing_config_hard_fails(
        self, temp_home: Path
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        self._break_config(s, 1, "alice@example.com")

        from claude_swap.exceptions import ConfigError

        with pytest.raises(ConfigError, match="no backup config"):
            export_accounts(
                s, str(temp_home / "x.cswap"), account="1"
            )

    def test_all_slots_broken_raises_transfer_error(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        self._break_credentials(s, 1, "alice@example.com")
        self._break_credentials(s, 2, "bob@example.com")

        with pytest.raises(TransferError, match="no exportable accounts"):
            export_accounts(s, str(temp_home / "x.cswap"))

    def test_skipped_active_slot_clears_envelope_active(
        self, temp_home: Path, capsys
    ):
        """If the recorded activeAccountNumber's backup is missing and there's
        no live session to source it from, the slot is skipped — the envelope
        must not advertise that number as active or import would dangle."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")

        # Force active = 1, then break slot 1's credentials.
        data = s._get_sequence_data()
        data["activeAccountNumber"] = 1
        s._write_json(s.sequence_file, data)
        self._break_credentials(s, 1, "alice@example.com")

        # No live session — _get_current_account() returns None, so the
        # broken slot 1 is not rescued via live read.
        out = temp_home / "backup.cswap"
        export_accounts(s, str(out))

        envelope = json.loads(out.read_text())
        assert [a["email"] for a in envelope["accounts"]] == ["bob@example.com"]
        assert envelope["activeAccountNumber"] is None

    def test_stdout_pipe_mode_keeps_stdout_pure_json(
        self, temp_home: Path, capsys
    ):
        """cswap --export - must produce valid JSON on stdout even when one
        slot is broken — warning must go to stderr."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        self._break_credentials(s, 1, "alice@example.com")

        export_accounts(s, "-")
        captured = capsys.readouterr()

        # stdout must parse as JSON cleanly.
        envelope = json.loads(captured.out)
        assert [a["email"] for a in envelope["accounts"]] == ["bob@example.com"]
        # Warning is on stderr.
        assert "Skipping Account-1" in captured.err


# ---------------------------------------------------------------------------
# Session-mode interaction
# ---------------------------------------------------------------------------


class TestImportSessionInvalidation:
    def _reexport_with_marker(self, s, temp_home: Path) -> Path:
        out = temp_home / "alice.cswap"
        export_accounts(s, str(out), account="1")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "NEW"
        out.write_text(json.dumps(env))
        return out

    def test_force_overwrite_invalidates_session_credentials(
        self, temp_home: Path, capsys
    ):
        from claude_swap.session import session_dir_for

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a")
        out = self._reexport_with_marker(s, temp_home)

        session_dir = session_dir_for(s.backup_dir, "1", "alice@example.com")
        session_dir.mkdir(parents=True)
        (session_dir / ".credentials.json").write_text("pre-import creds")
        (session_dir / ".claude.json").write_text('{"projects": {}}')

        import_accounts(s, str(out), force=True)

        # Credential material dropped → next `cswap run` re-bootstraps from
        # the imported backup; profile history (.claude.json) survives.
        assert not (session_dir / ".credentials.json").exists()
        assert (session_dir / ".claude.json").exists()

    def test_force_overwrite_warns_but_keeps_live_session(
        self, temp_home: Path, capsys
    ):
        import os as _os

        from claude_swap.session import session_dir_for

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a")
        out = self._reexport_with_marker(s, temp_home)

        session_dir = session_dir_for(s.backup_dir, "1", "alice@example.com")
        pid_dir = session_dir / "sessions"
        pid_dir.mkdir(parents=True)
        (pid_dir / f"{_os.getpid()}.json").write_text(
            json.dumps({"pid": _os.getpid()})
        )
        (session_dir / ".credentials.json").write_text("pre-import creds")

        import_accounts(s, str(out), force=True)

        captured = capsys.readouterr()
        assert "live" in captured.err
        # Live session untouched; import itself still completed.
        assert (session_dir / ".credentials.json").read_text() == "pre-import creds"
        alice = s._read_account_credentials("1", "alice@example.com")
        assert json.loads(alice)["_marker"] == "NEW"


class TestImportClearsDeadTokenQuarantine:
    """import must lift the persisted dead-token quarantine so an imported
    credential can be re-tested — issues #136 / #138. Assertions are on the
    quarantine verdict (token_dead / auth_dead_strikes), never on immediate
    fetch-eligibility: clear_dead_token keeps lastAttemptAt, so a row can sit
    inside its claim window right after import and an eligibility check would
    be flaky."""

    def test_import_force_lifts_quarantine(self, temp_home: Path):
        """--force over an existing quarantined slot rewrites the creds and
        lifts the verdict (the reported #138 workflow)."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        s._usage_store.record({"2": FetchRecord(error="invalid_grant")}, ident)
        assert s._usage_store.entries(ident)["2"].token_dead()

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_NEW"
        out.write_text(json.dumps(env))

        import_accounts(s, str(out), force=True)

        entry = s._usage_store.entries(ident)["2"]
        assert not entry.token_dead()
        assert entry.auth_dead_strikes == 0
        # Credential was actually overwritten.
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds)["_marker"] == "BOB_NEW"

    def test_force_import_of_the_byte_identical_struck_generation_lifts_the_quarantine(
        self, temp_home: Path
    ):
        """Pins issue #218's reporter experiment: the strike is bound to the
        stored generation's fingerprint (#196 shape) and the forced import
        carries that exact generation back in, so fingerprint healing can
        never fire — only transfer.py's explicit clear_dead_token call lifts
        the verdict. Deleting that call (say, trusting usage_store.py's
        "heals … without a bespoke clear call" comment) leaves the fp-bound
        verdict True and fails this test. Pairs with
        test_import_force_lifts_quarantine, which pins the legacy
        struckFingerprint-less row shape."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        fp = credential_fingerprint(
            s._read_account_credentials("2", "bob@example.com")
        )
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant", struck_fp=fp)}, ident
        )
        entry = s._usage_store.entries(ident)["2"]
        assert entry.struck_fingerprint == fp, "premise: strike is fp-bound"
        assert entry.token_dead(stored_fp=fp), "premise: verdict holds"

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        # No envelope mutation: re-import exactly the condemned generation.
        import_accounts(s, str(out), force=True)

        entry = s._usage_store.entries(ident)["2"]
        assert entry.auth_dead_strikes == 0
        assert entry.struck_fingerprint is None
        assert not entry.token_dead(stored_fp=fp)

    def test_reimport_after_removal_lifts_orphan_quarantine(
        self, temp_home: Path, capsys
    ):
        """The case the overwrite-only fix would miss: `cswap remove` never
        prunes usage.json, so re-importing a removed identity into the same
        slot is classified `imported` yet inherits the orphan dead-token row.
        A plain import (no --force) must still clear it."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        s._usage_store.record({"2": FetchRecord(error="invalid_grant")}, ident)
        assert s._usage_store.entries(ident)["2"].token_dead()

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")

        # Simulate `cswap remove 2`: drop the sequence entry, leave the
        # usage.json row behind (removal doesn't prune the usage store).
        data = s._get_sequence_data()
        del data["accounts"]["2"]
        data["sequence"] = [n for n in data["sequence"] if n != 2]
        s._write_json(s.sequence_file, data)

        # Prove the orphan dead-token row is still present before re-import.
        assert s._usage_store.entries(ident)["2"].token_dead()

        import_accounts(s, str(out), force=False)

        # Re-imported as a fresh slot (not an overwrite), yet un-quarantined.
        assert "Imported bob@example.com" in capsys.readouterr().err
        entry = s._usage_store.entries(ident)["2"]
        assert not entry.token_dead()
        assert entry.auth_dead_strikes == 0

    def test_importing_a_removed_account_drops_its_removal_record(
        self, temp_home: Path
    ):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        s.remove_account("2", assume_yes=True)
        assert s._get_sequence_data()["removedAccounts"]

        import_accounts(s, str(out), force=False)

        assert s._get_sequence_data()["removedAccounts"] == []

    def test_plain_import_replaces_quarantined_slot(
        self, temp_home: Path, capsys
    ):
        """Narrow auto-heal (issue #136 follow-up): a plain import (no --force)
        replaces an existing slot iff its identity-matched row is quarantined
        as refresh-token-dead — the verdict normally postdates the last
        credential write, so the heal targets creds that failed after being
        stored."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        s._usage_store.record({"2": FetchRecord(error="invalid_grant")}, ident)
        assert s._usage_store.entries(ident)["2"].token_dead()

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_HEALED"
        out.write_text(json.dumps(env))

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "Replaced bob@example.com (slot 2 was quarantined: refresh token dead)" in err
        assert "1 replaced (dead token)" in err
        entry = s._usage_store.entries(ident)["2"]
        assert not entry.token_dead()
        assert entry.auth_dead_strikes == 0
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds)["_marker"] == "BOB_HEALED"

    def _spent_env(self, out: Path, refresh_expiry_ms: int) -> None:
        """Rewrite the exported credential to a WRAPPED payload dated
        ``refresh_expiry_ms``. `SAMPLE_CREDS` is unwrapped, which
        `extract_oauth_data` reads as None — no expiry, so never spent."""
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"] = {
            "claudeAiOauth": {
                "accessToken": "tok-x", "refreshToken": "rtok-x",
                "expiresAt": int(time.time() * 1000) + 86_400_000,
                "refreshTokenExpiresAt": refresh_expiry_ms,
            },
            "_marker": "FROM_BUNDLE",
        }
        out.write_text(json.dumps(env))

    def _quarantined_export(self, s, temp_home: Path) -> Path:
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        s._usage_store.record({"2": FetchRecord(error="invalid_grant")}, ident)
        assert s._usage_store.entries(ident)["2"].token_dead(), "premise"
        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        return out

    def test_a_plain_import_does_not_heal_with_a_spent_refresh_token(
        self, temp_home: Path, capsys
    ):
        """A bundle whose own refresh token expired before the import mints
        nothing, so writing it replaces spent bytes with spent bytes and
        clears an accurate quarantine. The slot re-strikes next pass, and the
        user was told the import fixed it."""
        s = _linux_switcher(temp_home)
        out = self._quarantined_export(s, temp_home)
        self._spent_env(out, int(time.time() * 1000) - 86_400_000)

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "already exists, use --force" in err, err
        assert "refresh token has expired" in err, (
            "the skip named the wrong objection and pointed at --force, "
            f"which stores the spent bytes and reproduces the defect: {err}")
        ident = {"2": ("bob@example.com", "")}
        assert s._usage_store.entries(ident)["2"].token_dead() is True, (
            "a credential that mints nothing lifted an accurate quarantine")
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds).get("_marker") != "FROM_BUNDLE", (
            "spent bundle bytes were written into the slot")

    def test_CONTROL_a_plain_import_heals_with_a_live_dated_token(
        self, temp_home: Path, capsys
    ):
        """Without this the refusal above passes for a build that never heals.
        Issue #136's auto-heal must still fire for a bundle that can mint."""
        s = _linux_switcher(temp_home)
        out = self._quarantined_export(s, temp_home)
        self._spent_env(out, int(time.time() * 1000) + 30 * 86_400_000)

        import_accounts(s, str(out), force=False)

        assert "was quarantined: refresh token dead" in capsys.readouterr().err
        ident = {"2": ("bob@example.com", "")}
        assert s._usage_store.entries(ident)["2"].token_dead() is False
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds)["_marker"] == "FROM_BUNDLE"

    def test_a_healed_strike_does_not_license_a_plain_import_to_replace(
        self, temp_home: Path, capsys
    ):
        """`import_accounts` must consult the helper, not `token_dead()` raw.

        The two new tests in this class both pass against the pre-PR inline
        expression: one asserts `_slot_token_dead` DIRECTLY without going
        through `import_accounts`, and in the other the old expression happens
        to return True as well. So reverting transfer.py's routing to
        `entries(...)[slot].token_dead()` leaves the suite green and nothing
        pins that the import asks the collectors' question at all.

        The verdicts differ exactly where the fingerprint binding does its
        work: a strike bound to a generation the slot no longer stores is
        HEALED. `entry.token_dead()` with no `stored_fp` still says dead — and
        a plain import then replaces a healthy slot's credential, which is the
        whole reason `--force` exists.
        """
        from claude_swap import oauth

        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        # Struck on a generation that is NOT what the slot stores now.
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant",
                              struck_fp="sha256:someothergeneration")},
            ident,
        )
        # The raw row is dead; the fingerprint-bound question says healed.
        assert s._usage_store.entries(ident)["2"].token_dead(), (
            "premise: the unbound verdict, which the pre-PR import used"
        )
        stored = s._read_account_credentials("2", "bob@example.com")
        assert not s._usage_store.entries(ident)["2"].token_dead(
            stored_fp=oauth.credential_fingerprint(stored)
        ), "premise: bound to the stored generation, the strike is healed"
        assert not s._slot_token_dead("2", "bob@example.com")

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_OVERWRITTEN"
        out.write_text(json.dumps(env))

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "already exists, use --force" in err, (
            "the import used the unbound verdict, so a slot whose strike the "
            "fingerprint already healed was replaced without --force"
        )
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds).get("_marker") != "BOB_OVERWRITTEN", (
            "a healthy slot's credential was overwritten by a plain import"
        )

    def test_a_slot_with_no_stored_source_at_all_answers_the_strike(
        self, temp_home: Path, capsys
    ):
        """Empty live bytes stop CONFIRMING; they must not start REFUSING.

        The guard that keeps an empty live credential from binding a strike no
        source matches also runs when the backup is empty, and there nothing
        else can answer -- so falling through reads as a CONFIRMED not-dead
        and a plain import demands --force on the one slot that holds nothing
        to protect. An IDLE slot with the same emptiness already answers the
        raw strike count; this is that parity.

        Activeness and the empty live read are both the REAL ones -- the
        identity in the live config, and a store nothing ever wrote -- because
        a mock for either would stand in for the absent-vs-unreadable
        distinction this verdict turns on.
        """
        s = _linux_switcher(temp_home)
        ORG = "org-uuid-1234"
        _seed_account(s, 1, "alice@example.com", org_uuid=ORG)
        _seed_account(s, 2, "bob@example.com", org_uuid=ORG)
        ident = {"2": ("bob@example.com", ORG)}
        # Struck on a generation the slot does NOT store, so the strike binds
        # only while some stored source still matches it.
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant",
                              struck_fp="sha256:someothergeneration")},
            ident,
        )
        # PREMISE: the row is struck on its raw count.
        assert s._usage_store.entries(ident)["2"].token_dead()

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_HEALED"
        out.write_text(json.dumps(env))

        # current_account_number() resolves the active slot from the LIVE
        # login's identity, so activeness is set the way the product sets it.
        def activate(email: str) -> None:
            # Splice, as the switch itself does: replacing the file would drop
            # every other key and fail this test for an unrelated reason.
            cfg = s._get_claude_config_path()
            data = (s._read_json(cfg) if cfg.exists() else None) or {}
            data["oauthAccount"] = {
                "emailAddress": email, "accountUuid": "acct",
                "organizationUuid": ORG, "organizationName": "",
            }
            s._write_json(cfg, data)

        activate("bob@example.com")
        assert s.current_account_number() == "2"
        live = s._store._read_active_credentials()
        assert (live.value, live.degraded, live.keychain_unavailable) == (
            "", False, False
        ), "premise: the live read is cleanly ABSENT, never a failed read"

        # CONTROL: the BACKUP is non-empty and does not match the strike, so
        # the slot still answers not-dead. Without this nothing pins the
        # SECOND half of the condition, and a guard keyed on the empty live
        # bytes alone -- the very mistake being fixed -- would pass.
        assert not s._slot_token_dead("2", "bob@example.com"), (
            "a stored source that disproves the strike was ignored"
        )

        s._delete_account_credentials("2", "bob@example.com")
        assert s._read_account_credentials("2", "bob@example.com") == ""
        assert s._slot_token_dead("2", "bob@example.com"), (
            "an ACTIVE slot with nothing stored refused the strike, so the "
            "import that exists to release this quarantine demands --force"
        )
        # The IDLE slot with the same emptiness already answered True, so this
        # is a parity restored rather than a new verdict invented.
        activate("alice@example.com")
        assert s.current_account_number() == "1"
        assert s._slot_token_dead("2", "bob@example.com")

        # ...and the verdict reaches the outcome it exists for. This is the
        # only production behaviour the fix changes, so nothing else pins it.
        activate("bob@example.com")
        import_accounts(s, str(out), force=False)
        assert "was quarantined: refresh token dead" in capsys.readouterr().err
        assert json.loads(
            s._read_account_credentials("2", "bob@example.com")
        )["_marker"] == "BOB_HEALED"

    def test_the_heal_finds_the_row_of_an_org_scoped_account(
        self, temp_home: Path, capsys
    ):
        """Every real account carries an organizationUuid.

        _slot_token_dead looked its usage row up with ident={num: (email, "")}.
        UsageStore._matches requires organizationUuid to be EQUAL, so for any
        account whose row carries a real org — which is all of them, checked on
        the live store: three slots, three non-empty uuids — the lookup returns
        nothing, token_dead() is False, and the import auto-heal it feeds never
        fires. The slot the user was told to fix with `cswap import` gets
        "already exists, use --force" instead.

        The previous shape passed entry["org_uuid"] straight through, so this
        was introduced by routing the check through the shared helper.
        """
        s = _linux_switcher(temp_home)
        ORG = "org-uuid-1234"
        _seed_account(s, 2, "bob@example.com", org_uuid=ORG)
        ident = {"2": ("bob@example.com", ORG)}
        s._usage_store.record({"2": FetchRecord(error="invalid_grant")}, ident)
        assert s._usage_store.entries(ident)["2"].token_dead()

        assert s._slot_token_dead("2", "bob@example.com"), (
            "the row lookup passes an empty organizationUuid, so an "
            "org-scoped account's quarantine is invisible to the import heal"
        )

    def test_import_heals_an_active_slot_struck_on_its_live_generation(
        self, temp_home: Path, capsys
    ):
        """The heal must ask the same question the collectors ask.

        _entry_token_dead treats an ACTIVE slot as having TWO stored sources:
        the live credential and the backup. A strike holds while EITHER still
        matches the struck generation, because _fetch_active_usage's recovery
        branch legitimately POSTs the backup while ordinary passes POST the
        live bytes.

        The import heal compares only against the backup. So when the strike is
        bound to the LIVE generation and the backup has since moved, the
        collectors correctly read the slot as quarantined while the import
        reads it as healthy and refuses to replace it — and `cswap import` is
        exactly what the "re-login needed" message tells the user to run.
        """
        from claude_swap import oauth

        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}

        live = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 9999999999000}})
        newer_backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-bk", "refreshToken": "rt-bk",
            "expiresAt": 9999999999000}})
        # Slot 2 is ACTIVE and its live bytes are what got struck; the backup
        # has since been rewritten to a different lineage.
        # current_account_number() resolves the active slot from the LIVE
        # login's identity in .claude.json, not from activeAccountNumber.
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, {"oauthAccount": {
            "emailAddress": "bob@example.com",
            "accountUuid": "acct-2",
            "organizationUuid": "",
            "organizationName": "",
        }})
        s._store._write_active_credentials_file(live)
        s._write_account_credentials("2", "bob@example.com", newer_backup)
        s._usage_store.record(
            {"2": FetchRecord(
                error="invalid_grant",
                struck_fp=oauth.credential_fingerprint(live),
            )},
            ident,
        )

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_HEALED"
        out.write_text(json.dumps(env))

        # Probe the verdict itself before the import, so a failure names
        # which half is wrong.
        assert s.current_account_number() == "2"
        assert s._slot_token_dead("2", "bob@example.com"), (
            "the strike is bound to the live generation and slot 2 is active, "
            "so the collectors' rule says dead"
        )

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "was quarantined: refresh token dead" in err, (
            "the import compared the strike only against the backup, so an "
            "active slot struck on its live generation is never healed"
        )

    def test_plain_import_skips_healthy_slot(self, temp_home: Path, capsys):
        """The heal is scoped to token_dead() only: a healthy existing account
        keeps skipping exactly as before, creds untouched, no replaced count."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_NEW"
        out.write_text(json.dumps(env))

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "Skipped bob@example.com" in err
        assert "Replaced" not in err
        assert "replaced (dead token)" not in err
        # Creds untouched — still the seeded original, not the export's.
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds)["_marker"] == "bob@example.com"

    def test_plain_import_ignores_foreign_dead_row_on_slot(
        self, temp_home: Path, capsys
    ):
        """The heal trigger is identity-guarded: a dead-token row left on the
        slot by a *different* prior occupant must not fire it. Bob's own view
        of the slot is clean, so a plain import skips and leaves his creds
        untouched."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        # Quarantine slot 2 under a prior occupant's identity.
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant")},
            {"2": ("alice@example.com", "")},
        )
        # Sanity: the foreign row is invisible through Bob's identity.
        assert not s._usage_store.entries(
            {"2": ("bob@example.com", "")}
        )["2"].token_dead()

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "BOB_NEW"
        out.write_text(json.dumps(env))

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "Skipped bob@example.com" in err
        assert "Replaced" not in err
        creds = s._read_account_credentials("2", "bob@example.com")
        assert json.loads(creds)["_marker"] == "bob@example.com"

    def test_plain_import_heal_warns_about_live_session(
        self, temp_home: Path, capsys
    ):
        """The heal path rewrites stored creds like --force does, so it must
        hit the same live-session warning: a running session-mode instance
        keeps its own credential copy until restarted via `cswap run`."""
        import os as _os

        from claude_swap.session import session_dir_for

        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        s._usage_store.record({"2": FetchRecord(error="invalid_grant")}, ident)

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")

        session_dir = session_dir_for(s.backup_dir, "2", "bob@example.com")
        pid_dir = session_dir / "sessions"
        pid_dir.mkdir(parents=True)
        (pid_dir / f"{_os.getpid()}.json").write_text(
            json.dumps({"pid": _os.getpid(), "name": "Fix the login page"})
        )
        (session_dir / ".credentials.json").write_text("pre-import creds")

        import_accounts(s, str(out), force=False)

        err = capsys.readouterr().err
        assert "live" in err
        assert "Fix the login page" in err
        assert "Replaced bob@example.com" in err
        # Live session untouched; the heal itself still completed.
        assert (session_dir / ".credentials.json").read_text() == "pre-import creds"
        assert not s._usage_store.entries(ident)["2"].token_dead()

    def test_fresh_slot_import_creates_no_quarantine(self, temp_home: Path):
        """Importing into a brand-new slot clears nothing real (no prior row);
        the clear call is harmless and never quarantines the newcomer."""
        src = _linux_switcher(temp_home)
        _seed_account(src, 2, "bob@example.com")
        out = temp_home / "bob.cswap"
        export_accounts(src, str(out), account="2")

        dst_home = temp_home.parent / "dst_fresh"
        dst_home.mkdir()
        with patch("pathlib.Path.home", return_value=dst_home):
            with patch.dict(os.environ, {"HOME": str(dst_home)}):
                dst = _linux_switcher(dst_home)
                import_accounts(dst, str(out))

                seq = dst._get_sequence_data()
                slot = next(
                    n for n, a in seq["accounts"].items()
                    if a["email"] == "bob@example.com"
                )
                entry = dst._usage_store.entries(
                    {slot: ("bob@example.com", "")}
                )[slot]
                assert not entry.token_dead()
                assert entry.auth_dead_strikes == 0

    def test_plain_import_does_not_overwrite_healed_active_slot_on_locked_keychain(
        self, temp_home: Path, mock_claude_config: Path, capsys,
        block_real_keychain,
    ):
        """The collapse the BACKUP read already guards against
        (`_entry_token_dead`'s unreadable branch answers `None`, not the
        raw strike count) can recur in the ACTIVE read one branch
        earlier, if `_slot_token_dead` builds `stored` via
        `self._store._read_active_credentials().value or ""` -- `.value`
        discards `keychain_unavailable`/`degraded` entirely, so a locked
        Keychain and a genuinely empty slot produce byte-identical input
        (`""`). `oauth.credential_fingerprint("")` is `None`, and
        `entry.token_dead(stored_fp=None)` at switcher.py:4292 skips the
        fingerprint compare and answers on the raw strike count alone --
        before any `None` machinery downstream can run.

        Driven end-to-end through the real `transfer.import_accounts` with
        `force=False` (not just the predicate, which is what let this hide):
        slot 2 is ACTIVE, already healed (the live credential was rewritten
        to a new generation after the strike was recorded, so the struck
        fingerprint matches nothing that exists anywhere), and the Keychain
        is locked. The only thing separating this from
        `test_plain_import_skips_healthy_slot` is that one fact -- whether
        the Keychain answers -- yet a locked read must not license
        `cswap import` to replace the slot's credentials without --force.

        The active credential is written while the Keychain is USABLE, via
        the normal `_write_credentials` path -- Keychain-only, no plaintext
        `.credentials.json` fallback ever created. That fallback is exactly
        what masks it: a readable fallback under a locked Keychain hides
        this bug (the read degrades but still returns bytes), so this test
        deliberately avoids it to exercise the true macOS Keychain-only
        shape (Shape A)."""
        from claude_swap.usage_store import FetchRecord as FR

        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._init_sequence_file()
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}

        old_gen = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-old", "refreshToken": "rt-old",
            "expiresAt": 1000}})
        new_gen = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "expiresAt": 9999999999000}})

        # Strike bound to the OLD generation.
        s._usage_store.record(
            {"2": FR(error="invalid_grant",
                     struck_fp=oauth.credential_fingerprint(old_gen))},
            ident,
        )
        # HEALED: a re-login rewrote the LIVE credential to the NEW
        # generation (Keychain-only write -- no plaintext fallback file),
        # bypassing clear_dead_token (mirrors a re-login through Claude
        # Code itself). The struck fingerprint now matches nothing --
        # neither the live bytes nor the backup.
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, {"oauthAccount": {
            "emailAddress": "bob@example.com", "accountUuid": "acct-2",
            "organizationUuid": "", "organizationName": "",
        }})
        s._write_credentials(new_gen)
        assert not get_credentials_path().exists(), (
            "setup error: a plaintext fallback file would mask the collapse"
        )
        assert s.current_account_number() == "2"

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "SHOULD_NOT_LAND"
        out.write_text(json.dumps(env))

        # CONTROL: readable Keychain, same healed slot -> skipped, untouched.
        import_accounts(s, str(out), force=False)
        err = capsys.readouterr().err
        assert "Skipped bob@example.com (already exists, use --force)" in err, (
            f"control: a readable, healed active slot must be skipped, got: {err!r}"
        )
        creds = s._read_credentials()
        assert json.loads(creds)["claudeAiOauth"]["accessToken"] == "sk-new", (
            "control: creds must be untouched by the skipped import"
        )

        # PROBE: identical state, only the Keychain read now fails -- and
        # there is no plaintext fallback to cover it (asserted above).
        with patch.object(macos_keychain, "get_password", side_effect=_raise_locked):
            import_accounts(s, str(out), force=False)
            err = capsys.readouterr().err
            assert "Skipped bob@example.com (already exists, use --force)" in err, (
                "Regression: a locked Keychain read let `cswap import` "
                f"overwrite an already-healed active slot without --force, got: {err!r}"
            )
            assert "Replaced" not in err
        # Read the creds back with a FRESH switcher (this process's
        # capability cache stays pinned to file mode after a real failure,
        # per _use_keychain's own contract -- a fresh instance re-probes
        # cleanly against the same in-memory Keychain store): the SKIPPED
        # import must have never written the imported payload underneath
        # the ambiguity.
        fresh = ClaudeAccountSwitcher()
        fresh.platform = Platform.MACOS
        creds = fresh._read_credentials()
        assert json.loads(creds)["claudeAiOauth"]["accessToken"] == "sk-new", (
            "Regression: the imported payload landed on disk without --force"
        )

    def test_plain_import_does_not_overwrite_healed_active_slot_degraded_fallback(
        self, temp_home: Path, mock_claude_config: Path, capsys,
        block_real_keychain,
    ):
        """Shape B: a lagging plaintext fallback covers a
        locked Keychain so the read RETURNS bytes (`keychain_unavailable`
        stays False) but flags `degraded=True` -- those bytes may be a
        stale generation Claude Code rotated past keychain-only. This shape
        needs the `or active.degraded` half of the guard specifically:
        Shape A (no fallback at all) sets `keychain_unavailable` and
        `degraded` together and can't tell `or` from `and` apart."""
        from claude_swap.usage_store import FetchRecord as FR

        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._init_sequence_file()
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}

        old_gen = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-old", "refreshToken": "rt-old",
            "expiresAt": 1000}})
        new_gen = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "expiresAt": 9999999999000}})

        s._usage_store.record(
            {"2": FR(error="invalid_grant",
                     struck_fp=oauth.credential_fingerprint(old_gen))},
            ident,
        )
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, {"oauthAccount": {
            "emailAddress": "bob@example.com", "accountUuid": "acct-2",
            "organizationUuid": "", "organizationName": "",
        }})
        # Healed via the Keychain (primary) while it's still usable.
        s._write_credentials(new_gen)
        # Now plant a STALE plaintext fallback file directly (simulates
        # Claude Code's own keychain-only rotation lagging on disk) so a
        # locked-Keychain read still returns bytes, just degraded ones.
        get_credentials_path().write_text(old_gen, encoding="utf-8")

        assert s.current_account_number() == "2"

class TestForceOverwriteNarratesTheStrikeClear:
    """A forced overwrite of a slot whose row holds a dead-token strike must
    say the strike was cleared — and, when the imported bytes carry the very
    refresh-token generation the strike condemned, say the re-test can
    honestly re-condemn it. Issue #218: the silent lift → poll → re-strike
    cycle read exactly like "the clear never happened"."""

    def test_force_overwrite_names_the_same_condemned_generation(
        self, temp_home: Path, capsys
    ):
        """Byte-identical re-import of the struck generation prints both the
        clear line and the same-generation candor note. Killed mutations:
        dropping the narration, and fingerprinting the wrong side of the
        comparison (the omits-test pins the other direction)."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        fp = credential_fingerprint(
            s._read_account_credentials("2", "bob@example.com")
        )
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant", struck_fp=fp)}, ident
        )

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        import_accounts(s, str(out), force=True)

        err = capsys.readouterr().err
        assert "Overwrote bob@example.com (slot 2)" in err
        assert "cleared this slot's stored dead-token strike" in err
        assert "same credential generation" in err

    def test_force_overwrite_with_a_newer_generation_omits_the_generation_note(
        self, temp_home: Path, capsys
    ):
        """A rotated refresh token in the envelope is a different generation:
        the clear line still prints, the candor note must not."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}
        fp = credential_fingerprint(
            s._read_account_credentials("2", "bob@example.com")
        )
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant", struck_fp=fp)}, ident
        )

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["refreshToken"] = "rtok-2-rotated"
        out.write_text(json.dumps(env))
        import_accounts(s, str(out), force=True)

        err = capsys.readouterr().err
        assert "cleared this slot's stored dead-token strike" in err
        assert "same credential generation" not in err

    def test_plain_import_does_not_overwrite_healed_idle_slot_on_locked_keychain(
        self, temp_home: Path, capsys, block_real_keychain,
    ):
        """Shape C: the IDLE slot has only one stored source --
        the Keychain-only backup -- and `_read_account_credentials` collapses
        both ABSENT and UNREADABLE to `""`. `_slot_token_dead` must ask
        `_read_account_credentials_ex` for the idle branch too (mirroring
        the active branch's guard), or a locked Keychain on an idle,
        already-healed slot authorizes the same unforced overwrite."""
        from claude_swap.usage_store import FetchRecord as FR

        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._init_sequence_file()
        # Slot 2 is IDLE: no live login recorded for it (current_account_number
        # resolves via .claude.json, which we never point at slot 2).
        _seed_account(s, 2, "bob@example.com")
        ident = {"2": ("bob@example.com", "")}

        old_gen = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-old", "refreshToken": "rt-old",
            "expiresAt": 1000}})
        new_gen = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "expiresAt": 9999999999000}})

        s._usage_store.record(
            {"2": FR(error="invalid_grant",
                     struck_fp=oauth.credential_fingerprint(old_gen))},
            ident,
        )
        # HEALED: the backup was rewritten to the new generation (Keychain
        # write, since the Keychain is currently usable) -- the struck
        # fingerprint now matches nothing.
        s._write_account_credentials("2", "bob@example.com", new_gen, attributed=True)
        assert s.current_account_number() != "2"  # genuinely idle

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        env = json.loads(out.read_text())
        env["accounts"][0]["credentials"]["_marker"] = "SHOULD_NOT_LAND"
        out.write_text(json.dumps(env))

        # CONTROL: readable Keychain, same healed slot -> skipped, untouched.
        import_accounts(s, str(out), force=False)
        err = capsys.readouterr().err
        assert "Skipped bob@example.com (already exists, use --force)" in err, (
            f"control: a readable, healed idle slot must be skipped, got: {err!r}"
        )

        # PROBE: identical state, only the Keychain read now fails.
        with patch.object(macos_keychain, "get_password", side_effect=_raise_locked):
            import_accounts(s, str(out), force=False)
            err = capsys.readouterr().err
            assert "Skipped bob@example.com (already exists, use --force)" in err, (
                "Shape C regression: a locked Keychain read let import "
                f"overwrite an already-healed idle slot without --force, got: {err!r}"
            )
            assert "Replaced" not in err
        env["accounts"][0]["credentials"]["refreshToken"] = "rtok-2-rotated"
        out.write_text(json.dumps(env))
        import_accounts(s, str(out), force=True)

        err = capsys.readouterr().err
        assert "cleared this slot's stored dead-token strike" in err
        assert "same credential generation" not in err

    def test_force_overwrite_narrates_only_the_struck_account(
        self, temp_home: Path, capsys
    ):
        """Two accounts forced in one run, only the first struck: exactly one
        clear line. Kills both an unconditional print and per-iteration state
        leaking from the struck account into the healthy one."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        _seed_account(s, 3, "carol@example.com")
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant")},
            {"2": ("bob@example.com", "")},
        )

        out = temp_home / "both.cswap"
        export_accounts(s, str(out))
        import_accounts(s, str(out), force=True)

        err = capsys.readouterr().err
        assert "Overwrote bob@example.com (slot 2)" in err
        assert "Overwrote carol@example.com (slot 3)" in err
        assert err.count("cleared this slot's stored dead-token strike") == 1

    def test_force_overwrite_narrates_a_condemned_generation_without_a_refresh_token(
        self, temp_home: Path, capsys
    ):
        """no_refresh_token strikes are fingerprint-bound too — by content
        hash, since the condemned blob has no refresh token — so the candor
        note must not claim a "refresh-token generation" or predict
        invalid_grant specifically. Pins the generic wording for the
        non-invalid_grant strike class."""
        s = _linux_switcher(temp_home)
        creds = {"accessToken": "tok-1", "expiresAt": 9999}
        _seed_account(s, 2, "bob@example.com", creds=creds)
        ident = {"2": ("bob@example.com", "")}
        fp = credential_fingerprint(
            s._read_account_credentials("2", "bob@example.com")
        )
        assert fp is not None and fp.startswith("sha256-full:"), (
            "premise: a refresh-token-less blob fingerprints by content"
        )
        s._usage_store.record(
            {"2": FetchRecord(error="no_refresh_token", struck_fp=fp)}, ident
        )

        out = temp_home / "bob.cswap"
        export_accounts(s, str(out), account="2")
        import_accounts(s, str(out), force=True)

        err = capsys.readouterr().err
        assert "cleared this slot's stored dead-token strike" in err
        assert "same credential generation" in err
        assert "invalid_grant" not in err
        assert "refresh-token generation" not in err


# ---------------------------------------------------------------------------
# import-usage
# ---------------------------------------------------------------------------

def _live_creds(tag: str) -> dict:
    """A backup whose token is valid (far-future expiry), so it goes straight
    to the usage request (patched), never through a refresh. Distinct per
    account: two slots holding one credential read as a duplicate login."""
    return {"claudeAiOauth": {
        "accessToken": f"tok-{tag}",
        "refreshToken": f"rtok-{tag}",
        "expiresAt": 4_102_444_800_000,
    }}


def _usage_row(email: str, org_uuid: str = "", pct: float = 42.0, age_s: float = 30.0) -> dict:
    """An account row as another machine's ``cswap list --json`` prints it.

    Slot 9 on purpose: rows are matched by identity, never by the producer's
    slot number."""
    import time

    from claude_swap.json_output import account_row

    return account_row(
        9, email, "", org_uuid, False,
        {"five_hour": {"pct": pct, "resets_at": "2099-01-01T00:00:00+00:00"}},
        usage_fetched_at=time.time() - age_s,
        usage_age_s=age_s,
    )


def _usage_document(*rows: dict) -> str:
    return json.dumps(
        {"schemaVersion": 1, "activeAccountNumber": None, "accounts": list(rows)}
    )


class TestImportUsage:
    def _import(self, switcher, home: Path, document: str, hold_s: float | None = None):
        from claude_swap.transfer import import_usage

        path = home / "usage.json"
        path.write_text(document, encoding="utf-8")
        import_usage(switcher, str(path), hold_s=hold_s)

    def test_rows_are_matched_by_identity(self, temp_home: Path, capsys):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", "org-a")
        _seed_account(s, 2, "bob@example.com")
        unavailable = {
            "email": "alice@example.com", "organizationUuid": "org-a",
            "usageStatus": "unavailable", "usage": None,
        }
        self._import(s, temp_home, _usage_document(
            _usage_row("bob@example.com", pct=42.0),
            _usage_row("stranger@example.com"),
            unavailable,
        ))

        entries = s._usage_store.entries({
            "1": ("alice@example.com", "org-a"), "2": ("bob@example.com", ""),
        })
        assert entries["2"].last_good["five_hour"]["pct"] == 42.0
        assert entries["2"].age_s == pytest.approx(30.0, abs=5)
        assert entries["1"].last_good is None
        err = capsys.readouterr().err
        assert "Adopted usage for bob@example.com → slot 2" in err
        assert "Done: 1 adopted, 0 kept, 2 skipped" in err

    def test_a_window_without_a_figure_is_adopted(self, temp_home: Path, capsys):
        # ``list --json`` prints ``"pct": null`` for a window reported without a
        # utilization figure; the document must still import, the window kept.
        s = _linux_switcher(temp_home)
        _seed_account(s, 2, "bob@example.com")
        self._import(
            s, temp_home, _usage_document(_usage_row("bob@example.com", pct=None)),
        )

        entry = s._usage_store.entries({"2": ("bob@example.com", "")})["2"]
        assert entry.last_good["five_hour"]["pct"] is None
        assert entry.last_good["five_hour"]["resets_at"] == "2099-01-01T00:00:00+00:00"
        assert "Adopted usage for bob@example.com → slot 2" in capsys.readouterr().err

    def test_a_held_account_is_not_fetched(self, temp_home: Path):
        """Through the real collector: after a hand-over with a hold,
        ``list --json`` serves the adopted reading and sends no request for
        that account, while an account nobody handed over is fetched as
        usual."""
        from claude_swap import oauth

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", creds=_live_creds("alice"))
        _seed_account(s, 2, "bob@example.com", creds=_live_creds("bob"))
        self._import(
            s, temp_home,
            _usage_document(_usage_row("bob@example.com", pct=42.0, age_s=400.0)),
            hold_s=600.0,
        )

        fetched: list[str] = []

        def fake_fetch(num, email, creds, **kwargs):
            fetched.append(email)
            return oauth.UsageOutcome({"five_hour": {"pct": 1.0}})

        with patch("claude_swap.oauth.try_fetch_usage_for_account", side_effect=fake_fetch):
            payload = s.list_accounts(json_output=True)

        assert fetched == ["alice@example.com"], payload
        bob = next(a for a in payload["accounts"] if a["email"] == "bob@example.com")
        # 400s is past STALE_OK_S: the hold is what keeps it decision-grade.
        assert bob["usageStatus"] == "ok"
        assert bob["usage"]["fiveHour"]["pct"] == 42.0

    def test_a_zero_hold_hands_the_account_back(self, temp_home: Path, capsys):
        """``--hold 0`` lifts the hold an earlier hand-over set, so the next
        collector fetches the account itself instead of waiting it out."""
        from claude_swap import oauth

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", creds=_live_creds("alice"))
        document = _usage_document(_usage_row("alice@example.com", age_s=400.0))
        self._import(s, temp_home, document, hold_s=600.0)
        self._import(s, temp_home, document, hold_s=0.0)
        assert "holds lifted" in capsys.readouterr().err

        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=oauth.UsageOutcome({"five_hour": {"pct": 1.0}}),
        ) as fetch:
            s.list_accounts(json_output=True)
        fetch.assert_called_once()

    def test_a_held_active_account_shows_its_reading_not_token_expired(
        self, temp_home: Path
    ):
        """An expired active token reads token_expired until the fetch path
        refreshes it. A held slot is not waiting on that fetch — the reading
        it was handed is current — so the row shows the reading."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        (temp_home / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"emailAddress": "alice@example.com", "accountUuid": "acct-1"}}
        ))
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "tok", "refreshToken": "rtok", "expiresAt": 1000}}
        ))
        self._import(
            s, temp_home, _usage_document(_usage_row("alice@example.com", pct=42.0)),
            hold_s=600.0,
        )

        with patch("claude_swap.oauth.try_fetch_usage_for_account") as fetch:
            payload = s.list_accounts(json_output=True)

        fetch.assert_not_called()
        (row,) = payload["accounts"]
        assert row["active"] is True
        assert row["usageStatus"] == "ok"
        assert row["usage"]["fiveHour"]["pct"] == 42.0

    def test_a_held_active_account_shows_its_reading_not_token_expired_read_only(
        self, temp_home: Path
    ):
        """The read-only twin: ``list --read-only`` skips the write-capable
        collect loop entirely, so a separate expired-check there
        with no held exemption would read a held active slot with an
        expired live token as ``token_expired`` while plain ``list``
        shows its reading. Both must agree."""
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        (temp_home / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"emailAddress": "alice@example.com", "accountUuid": "acct-1"}}
        ))
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "tok", "refreshToken": "rtok", "expiresAt": 1000}}
        ))
        self._import(
            s, temp_home, _usage_document(_usage_row("alice@example.com", pct=42.0)),
            hold_s=600.0,
        )

        with patch("claude_swap.oauth.try_fetch_usage_for_account") as fetch:
            payload = s.list_accounts(json_output=True, read_only=True)

        fetch.assert_not_called()
        (row,) = payload["accounts"]
        assert row["active"] is True
        assert row["usageStatus"] == "ok"
        assert row["usage"]["fiveHour"]["pct"] == 42.0

    def test_a_walled_row_with_no_reading_exports_unavailable_not_ok(
        self, temp_home: Path, tmp_path: Path
    ):
        """``_walled_decision_value``'s synthetic full reading is for the
        switch decision only (``UsageEntry.walled``'s own docstring: display
        reads ``last_good``/``age_s`` as measured). A slot marked at-limit
        before it was ever fetched has no measured reading to export -- the
        JSON export must say so with a non-"ok" status instead of handing
        ``import-usage`` an "ok" row with no ``usageAgeSeconds``, which
        raises ``TransferError`` and refuses the whole document."""
        from claude_swap.usage_store import UsageStore

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", creds=_live_creds("alice"))
        identity = {"1": ("alice@example.com", "")}
        s._usage_store.mark_at_limit("1", identity)
        premise = s._usage_store.entries(identity)["1"]
        assert premise.walled and premise.last_good is None  # premise

        payload = s.list_accounts(json_output=True, read_only=True)
        (row,) = payload["accounts"]
        assert row["usageStatus"] != "ok", row
        assert row["usage"] is None

        s._usage_store = UsageStore(tmp_path / "second-store")
        self._import(s, temp_home, json.dumps(payload))  # must not raise

        entries = s._usage_store.entries(identity)
        assert entries["1"].last_good is None

    def test_a_walled_row_with_a_reading_exports_the_reading_not_the_synthetic_full(
        self, temp_home: Path, tmp_path: Path
    ):
        """The counterpart: a walled slot that DOES hold a measured reading
        exports that reading (and its real age), not the wall's synthetic
        100% -- so a receiver's ``adopt()`` persists the measurement, not a
        fabricated one."""
        from claude_swap.usage_store import FetchRecord, UsageStore

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com", creds=_live_creds("alice"))
        identity = {"1": ("alice@example.com", "")}
        s._usage_store.record(
            {"1": FetchRecord(
                usage={"five_hour": {"pct": 37.0}, "seven_day": {"pct": 10.0}}
            )},
            identity,
        )
        s._usage_store.mark_at_limit("1", identity)
        premise = s._usage_store.entries(identity)["1"]
        assert premise.walled and premise.last_good is not None  # premise
        # The switch decision still sees the wall.
        assert premise.decision_value()["five_hour"]["pct"] == 100.0

        payload = s.list_accounts(json_output=True, read_only=True)
        (row,) = payload["accounts"]
        assert row["usageStatus"] == "ok", row
        assert row["usage"]["fiveHour"]["pct"] == 37.0, row
        assert "usageAgeSeconds" in row

        s._usage_store = UsageStore(tmp_path / "second-store")
        self._import(s, temp_home, json.dumps(payload))

        entries = s._usage_store.entries(identity)
        assert entries["1"].last_good["five_hour"]["pct"] == 37.0

    def test_reads_stdin(self, temp_home: Path, monkeypatch):
        from claude_swap.transfer import import_usage

        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        monkeypatch.setattr(
            sys, "stdin", io.StringIO(_usage_document(_usage_row("alice@example.com")))
        )
        import_usage(s, "-")
        entry = s._usage_store.entries({"1": ("alice@example.com", "")})["1"]
        assert entry.last_good is not None

    @pytest.mark.parametrize("document,message", [
        ('{"schemaVersion": 2, "accounts": []}', "unsupported usage document schemaVersion"),
        ('{"schemaVersion": 1}', "no accounts list"),
        ("[]", "must be a JSON object"),
    ])
    def test_malformed_document_is_refused(self, temp_home: Path, document, message):
        s = _linux_switcher(temp_home)
        with pytest.raises(TransferError, match=message):
            self._import(s, temp_home, document)

    def test_a_bad_row_writes_nothing(self, temp_home: Path):
        s = _linux_switcher(temp_home)
        _seed_account(s, 1, "alice@example.com")
        _seed_account(s, 2, "bob@example.com")
        bad = _usage_row("bob@example.com")
        bad["usageAgeSeconds"] = -5
        with pytest.raises(TransferError, match="usageAgeSeconds for bob@example.com"):
            self._import(
                s, temp_home, _usage_document(_usage_row("alice@example.com"), bad)
            )
        assert not s._usage_store.path.exists()
