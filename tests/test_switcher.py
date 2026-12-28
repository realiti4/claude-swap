"""Tests for the ClaudeAccountSwitcher class."""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import shutil
import socket
import sys
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from claude_swap import macos_keychain
from claude_swap import oauth
from claude_swap.claude_locks import claude_config_lock
from claude_swap.json_output import USAGE_FOREIGN_CREDENTIAL, USAGE_TOKEN_EXPIRED
from claude_swap.exceptions import (
    AccountNotFoundError,
    ClaudeSwitchError,
    ConfigError,
    CredentialReadError,
    CredentialWriteError,
    LockError,
    SessionError,
    SwitchError,
    ValidationError,
)
from claude_swap.locking import FileLock
from claude_swap.usage_store import FetchRecord, UsageEntry, UsageStore
from claude_swap.macos_keychain import KeychainError
from claude_swap.models import Platform, normalize_alias
from claude_swap.paths import (
    get_backup_root,
    get_credentials_path,
    get_global_config_path,
)
from claude_swap.pin import PIN_DIRNAME, PIN_IDENTITY_FILENAME
from claude_swap.session import SessionManager, keychain_service_name, mark_session_stale
from claude_swap.settings import set_setting, settings_path
from claude_swap.credentials import ActiveCredentials, CredentialStore
from claude_swap.process_detection import ClaudeSession
from claude_swap.switcher import (
    CLAUDE_CODE_KEYCHAIN_SERVICE,
    ClaudeAccountSwitcher,
    SECURITY_SERVICE,
    SETUP_TOKEN_SCOPES,
    _format_usage_lines,
    _usage_entry_lines,
)


def _usage_refused() -> urllib.error.HTTPError:
    """The usage endpoint's answer to an expired access token."""
    return urllib.error.HTTPError(
        "https://api.anthropic.com/api/oauth/usage", 401, "Unauthorized",
        hdrs=None, fp=None,
    )


def _raise_locked(*args, **kwargs):
    """Stand-in for a locked/unavailable Keychain operation."""
    raise KeychainError("locked")


class TestEmailValidation:
    """Test email validation."""

    def test_valid_emails(self, temp_home: Path):
        """Test that valid emails pass validation."""
        switcher = ClaudeAccountSwitcher()
        valid_emails = [
            "user@example.com",
            "user.name@example.co.uk",
            "user+tag@example.org",
            "user123@test.io",
        ]
        for email in valid_emails:
            assert switcher._validate_email(email), f"Expected {email} to be valid"

    def test_invalid_emails(self, temp_home: Path):
        """Test that invalid emails fail validation."""
        switcher = ClaudeAccountSwitcher()
        invalid_emails = [
            "not-an-email",
            "@example.com",
            "user@",
            "user@.com",
            "",
            "user@com",
        ]
        for email in invalid_emails:
            assert not switcher._validate_email(email), f"Expected {email} to be invalid"


class TestFindAccountSlot:
    """Test the (email, organizationUuid) -> slot composite-key lookup."""

    DATA = {
        "accounts": {
            "1": {"email": "user@example.com", "organizationUuid": ""},
            "2": {"email": "user@example.com", "organizationUuid": "org-123"},
            "3": {"email": "other@example.com"},  # legacy record, no org field
        }
    }

    def test_matches_composite_identity(self):
        assert (
            ClaudeAccountSwitcher._find_account_slot(
                self.DATA, "user@example.com", "org-123"
            )
            == "2"
        )

    def test_same_email_wrong_org_is_no_match(self):
        assert (
            ClaudeAccountSwitcher._find_account_slot(
                self.DATA, "user@example.com", "org-999"
            )
            is None
        )

    def test_absent_email_is_no_match(self):
        assert (
            ClaudeAccountSwitcher._find_account_slot(
                self.DATA, "nobody@example.com", ""
            )
            is None
        )

    def test_empty_org_matches_missing_or_empty_org_field(self):
        # Slot 1 has organizationUuid "", slot 3 omits the field entirely; both
        # are personal accounts and must match an empty org_uuid query.
        assert (
            ClaudeAccountSwitcher._find_account_slot(self.DATA, "user@example.com", "")
            == "1"
        )
        assert (
            ClaudeAccountSwitcher._find_account_slot(self.DATA, "other@example.com", "")
            == "3"
        )


class TestSlotForLoginIds:
    """Which slot the account ids inside a login name."""

    DATA = {
        "accounts": {
            # One person's account in a team and with no organisation recorded.
            "1": {"uuid": "acct-a", "organizationUuid": "org-team"},
            "2": {"uuid": "acct-a", "organizationUuid": ""},
            "3": {"uuid": "acct-b", "organizationUuid": "org-b"},
            "4": {"email": "token@example.com"},  # no recorded uuid
        }
    }

    @pytest.mark.parametrize(
        ("account_uuid", "org_uuid", "expected"),
        [
            ("acct-a", "org-team", "1"),
            ("acct-a", "org-personal", "2"),
            ("acct-a", "", None),
            ("acct-b", "org-b", "3"),
            ("acct-b", "", "3"),
            ("acct-b", "org-other", None),
            ("acct-z", "org-b", None),
        ],
        ids=[
            "same-organisation-wins",
            "other-organisation-leaves-the-unrecorded-one",
            "no-organisation-fits-two",
            "exact",
            "login-without-organisation",
            "same-account-other-organisation",
            "unknown-account",
        ],
    )
    def test_names_one_slot_or_none(self, account_uuid, org_uuid, expected):
        assert (
            ClaudeAccountSwitcher._slot_for_login_ids(
                self.DATA, account_uuid, org_uuid
            )
            == expected
        )

    def test_a_slot_without_a_uuid_is_neither_confirmed_nor_ruled_out(self):
        fit = ClaudeAccountSwitcher._login_ids_fit_slot
        accounts = self.DATA["accounts"]
        assert fit(accounts["4"], "acct-a", "org-team") is None
        assert fit(accounts["3"], "acct-a", "org-b") is False
        assert fit(accounts["1"], "acct-a", "org-personal") is False
        assert fit(accounts["1"], "acct-a", "org-team") is True


class TestDesktopFolders:
    """What removing accounts does with the folders ``cswap desktop`` made.
    The process list is a stand-in."""

    _APP = "/Applications/Claude.app/Contents/MacOS/Claude"

    @pytest.fixture(autouse=True)
    def _mac(self, temp_home, monkeypatch, sample_sequence_data):
        from claude_swap import desktop

        self.rows: list | None = []
        monkeypatch.setattr(desktop, "supported", lambda: True)
        monkeypatch.setattr(desktop, "_windows", lambda: False)
        monkeypatch.setattr(desktop, "_process_list", lambda: self.rows)
        self.s = ClaudeAccountSwitcher()
        self.s._setup_directories()
        self.s._write_json(self.s.sequence_file, sample_sequence_data)
        self.folder = desktop.profile_dir(
            self.s.backup_dir, "account2@example.com", ""
        )
        self.folder.mkdir(parents=True)
        (self.folder / "Cookies").write_text("x" * 3_000_000)

    def _open_window(self) -> None:
        self.rows = [(5, f"{self._APP} --user-data-dir={self.folder}")]

    def test_remove_names_the_folder_and_deletes_it(self, capsys):
        with patch("builtins.input", return_value="y"):
            self.s.remove_account("2")
        out = capsys.readouterr().out
        assert "Its Claude Desktop folder (3 MB) is deleted too" in out
        assert not self.folder.exists()
        assert "2" not in self.s._get_sequence_data()["accounts"]

    def test_declined_removal_keeps_the_folder(self):
        with patch("builtins.input", return_value="n"):
            self.s.remove_account("2")
        assert self.folder.exists()
        assert "2" in self.s._get_sequence_data()["accounts"]

    def test_removal_confirmed_elsewhere_deletes_the_folder(self):
        """The TUI and the menu bar confirm with ``desktop_removal_note`` and
        pass ``assume_yes``."""
        assert "3 MB" in self.s.desktop_removal_note("2")
        assert self.s.desktop_removal_note("1") is None
        self.s.remove_account("2", assume_yes=True)
        assert not self.folder.exists()

    @pytest.mark.parametrize("state", ["open", "unknown"])
    def test_remove_refuses_unless_the_window_is_known_closed(self, state):
        from claude_swap.desktop import DesktopError

        if state == "open":
            self._open_window()
        else:
            self.rows = None
        with patch("builtins.input") as asked, pytest.raises(DesktopError):
            self.s.remove_account("2")
        asked.assert_not_called()
        assert (self.folder / "Cookies").exists()
        assert "2" in self.s._get_sequence_data()["accounts"]

    def test_window_opened_after_the_question_stops_the_removal(self):
        from claude_swap.desktop import DesktopError

        def answer(_prompt):
            self._open_window()
            return "y"

        with patch("builtins.input", side_effect=answer), \
             patch.object(self.s, "_delete_account_files") as deleted, \
             pytest.raises(DesktopError):
            self.s.remove_account("2")
        deleted.assert_not_called()
        assert "2" in self.s._get_sequence_data()["accounts"]

    def test_swap_leaves_the_folder_with_its_account(self):
        before = self.s.desktop_windows()[0]
        assert [r["used"] for r in before] == [False, True]
        self.s.swap_accounts("1", "2")
        after = {r["email"]: r for r in self.s.desktop_windows()[0]}
        row = after["account2@example.com"]
        assert row["number"] == "1"
        assert row["folder"] == self.folder and row["used"]

    def test_window_opened_while_purge_asks_stops_the_purge(self):
        from claude_swap.desktop import DesktopError

        def answer(_prompt):
            self._open_window()
            return "y"

        with patch("builtins.input", side_effect=answer), \
             pytest.raises(DesktopError):
            self.s.purge()
        assert (self.folder / "Cookies").exists()
        assert self.s.sequence_file.exists()

    def test_purge_holds_window_starts_until_the_backup_directory_is_gone(self):
        """A window started between purge's last look and the deletion would
        have its folder deleted under it."""
        import shutil

        from claude_swap import desktop
        from claude_swap.locking import FileLock

        held = {}
        delete = shutil.rmtree

        def rmtree(path, *args, **kwargs):
            other = FileLock(desktop.launch_lock_path())
            held[Path(path)] = not other.acquire(timeout=0)
            other.release()
            return delete(path, *args, **kwargs)

        with patch("builtins.input", return_value="y"), \
             patch("claude_swap.switcher.shutil.rmtree", side_effect=rmtree):
            self.s.purge()

        assert held[self.s.backup_dir] is True
        assert not self.s.backup_dir.exists()
        with FileLock(desktop.launch_lock_path(), timeout=0):
            pass  # left behind, and free again

    def test_start_that_waited_through_a_purge_starts_nothing(self, monkeypatch):
        """The start had its account and folder before purge took the lock."""
        from claude_swap import desktop

        starts = []
        monkeypatch.setattr(desktop, "_start", starts.append)
        with patch("builtins.input", return_value="y"):
            self.s.purge()

        with pytest.raises(desktop.DesktopError, match="Nothing was started"):
            desktop.open_window(self.folder)
        assert starts == []
        assert not self.s.backup_dir.exists()

    def test_purge_names_the_folders_and_removes_them(self, capsys):
        with patch("builtins.input", return_value="y"):
            self.s.purge()
        assert "Claude Desktop folders" in capsys.readouterr().out
        assert not self.folder.exists()

    @pytest.mark.parametrize("state", ["open", "unknown"])
    def test_purge_refuses_unless_every_window_is_known_closed(self, state):
        from claude_swap.desktop import DesktopError

        if state == "open":
            self._open_window()
        else:
            self.rows = None
        with patch("builtins.input") as asked, pytest.raises(DesktopError):
            self.s.purge()
        asked.assert_not_called()
        assert self.folder.exists()


class TestActiveSlotFromLogin:
    """#489: the active slot is the one whose login the live store holds.

    Unless a test says otherwise the config names slot 1, which is what a
    relabel by another host leaves behind while the login is slot 2's."""

    _EMAILS = {
        "1": "account1@example.com",
        "2": "account2@example.com",
        "3": "account3@example.com",
    }
    #: Login stamps (``refreshTokenExpiresAt``) of two sign-ins, far apart.
    _LINE_1 = 9_000_000_000_000
    _LINE_2 = _LINE_1 - 86_400_000

    @staticmethod
    def _login(
        refresh: str,
        account_uuid: str | None = None,
        expires_at: int = 9_999_999_999_000,
        access: str | None = None,
        stamp: int | None = None,
    ) -> str:
        blob: dict = {
            "accessToken": access or f"at-{refresh}",
            "refreshToken": refresh,
            "expiresAt": expires_at,
        }
        if account_uuid is not None:
            blob["accountUuid"] = account_uuid
        if stamp is not None:
            blob["refreshTokenExpiresAt"] = stamp
        return json.dumps({"claudeAiOauth": blob})

    def _config(self, num: str) -> dict:
        return {"oauthAccount": {
            "emailAddress": self._EMAILS[num],
            "accountUuid": f"uuid-{num}",
            "organizationUuid": "",
            "organizationName": "",
        }}

    def _switcher(
        self,
        sample_sequence_data: dict,
        live: str,
        *,
        label: str | dict = "1",
        backups: dict[str, str] | None = None,
        slots: tuple[str, ...] = ("1", "2"),
    ) -> ClaudeAccountSwitcher:
        """A switcher whose slots each store a login of their own (or the one
        in ``backups``), with ``live`` in the live store and the config naming
        slot ``label`` (or carrying the ``label`` dict)."""
        if "3" in slots:
            sample_sequence_data["accounts"]["3"] = {
                "email": self._EMAILS["3"],
                "uuid": "uuid-3",
                "added": "2024-01-03T00:00:00Z",
            }
            sample_sequence_data["sequence"] = [1, 2, 3]
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        for num in slots:
            s._write_account_credentials(
                num, self._EMAILS[num],
                (backups or {}).get(num) or self._login(f"rt-stored-{num}"),
            )
            s._write_account_config(
                num, self._EMAILS[num], json.dumps(self._config(num))
            )
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, label if isinstance(label, dict) else self._config(label))
        s._store._write_active_credentials_file(live)
        return s

    def _backup(self, s: ClaudeAccountSwitcher, num: str) -> str:
        return s._read_account_credentials(num, self._EMAILS[num])

    # -- which slot is active --------------------------------------------

    def test_ids_in_the_login_name_the_slot(self, temp_home, sample_sequence_data):
        """A login renewed since slot 2's backup was taken sits in no backup;
        its own ids still say it is slot 2's."""
        s = self._switcher(sample_sequence_data, self._login("rt-renewed", "uuid-2"))
        assert s.current_account_number() == "2"

    def test_stored_backup_names_the_slot_for_a_login_without_ids(
        self, temp_home, sample_sequence_data
    ):
        s = self._switcher(
            sample_sequence_data,
            self._login("rt-2", access="at-newer"),
            backups={"2": self._login("rt-2")},
        )
        assert s.current_account_number() == "2"

    def test_config_decides_when_the_login_says_nothing(
        self, temp_home, sample_sequence_data
    ):
        """No ids, and no backup holds it: the usual state after Claude Code
        renewed the labelled slot's own login."""
        s = self._switcher(sample_sequence_data, self._login("rt-renewed"))
        assert s.current_account_number() == "1"

    def test_labelled_slot_that_stores_the_login_stays_active(
        self, temp_home, sample_sequence_data
    ):
        """Two slots store the login. The config and one of the backups
        agree, so that slot is the answer."""
        stored = self._login("rt-shared")
        s = self._switcher(
            sample_sequence_data, stored, backups={"1": stored, "2": stored},
        )
        assert s.current_account_number() == "1"

    def test_ids_outrank_a_stored_copy_and_the_config(
        self, temp_home, sample_sequence_data
    ):
        """The config names slot 2 and slot 2's backup holds the lineage, but
        the login's ids are slot 1's."""
        s = self._switcher(
            sample_sequence_data,
            self._login("rt-2", "uuid-1"),
            label="2",
            backups={"2": self._login("rt-2")},
        )
        assert s.current_account_number() == "1"

    def test_ids_that_fit_no_slot_are_no_managed_account(
        self, temp_home, sample_sequence_data
    ):
        s = self._switcher(
            sample_sequence_data, self._login("rt-x", "uuid-elsewhere"),
        )
        assert s.current_account_number() is None
        assert s.has_live_login() is True

    @pytest.mark.parametrize("slot_2_stores_it", [True, False])
    def test_ids_rule_the_labelled_slot_out_beside_a_slot_without_a_uuid(
        self, temp_home, sample_sequence_data, slot_2_stores_it
    ):
        """The ids are not slot 1's, and slot 2 records no uuid to compare.
        Slot 2 is the answer only when its backup holds the login."""
        sample_sequence_data["accounts"]["2"]["uuid"] = ""
        live = self._login("rt-2", "uuid-2-real")
        s = self._switcher(
            sample_sequence_data, live,
            backups={"2": self._login("rt-2")} if slot_2_stores_it else None,
        )
        assert s.current_account_number() == ("2" if slot_2_stores_it else None)

    def test_login_two_other_slots_store_leaves_the_config_in_charge(
        self, temp_home, sample_sequence_data
    ):
        stored = self._login("rt-shared")
        s = self._switcher(
            sample_sequence_data, stored,
            backups={"2": stored, "3": stored}, slots=("1", "2", "3"),
        )
        assert s.current_account_number() == "1"

    @pytest.mark.parametrize("slot_2_stores_it", [True, False])
    def test_config_naming_an_unmanaged_account(
        self, temp_home, sample_sequence_data, slot_2_stores_it
    ):
        """Relabelled to an account cswap does not manage: the login is still
        slot 2's when slot 2's backup holds it."""
        s = self._switcher(
            sample_sequence_data,
            self._login("rt-2"),
            label={"oauthAccount": {
                "emailAddress": "stranger@example.com",
                "accountUuid": "uuid-stranger",
            }},
            backups={"2": self._login("rt-2")} if slot_2_stores_it else None,
        )
        assert s.current_account_number() == ("2" if slot_2_stores_it else None)

    @pytest.mark.parametrize(
        "read",
        [
            lambda live: ActiveCredentials(live, False, True),
            lambda live: ActiveCredentials("", True, True),
            lambda live: ActiveCredentials(None, False),
            lambda live: ActiveCredentials("", False),
        ],
        ids=["fallback-file", "keychain-unavailable", "read-error", "nothing-stored"],
    )
    def test_live_store_not_read_for_certain_leaves_the_config_in_charge(
        self, temp_home, sample_sequence_data, read
    ):
        """Bytes a fallback file served may be an older login than the one
        Claude Code holds, so even ids in them decide nothing."""
        live = self._login("rt-renewed", "uuid-2")
        s = self._switcher(sample_sequence_data, live)
        with patch.object(s, "_read_active_credentials", return_value=read(live)):
            assert s.current_account_number() == "1"

    def test_another_credential_store_leaves_the_config_in_charge(
        self, temp_home, sample_sequence_data, monkeypatch
    ):
        """With CLAUDE_SECURESTORAGE_CONFIG_DIR set, Claude Code reads its
        login from a store this read does not follow, so it is not made."""
        s = self._switcher(sample_sequence_data, self._login("rt-renewed", "uuid-2"))
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "/elsewhere")
        with patch.object(s, "_read_active_credentials") as live_read:
            assert s.current_account_number() == "1"
        live_read.assert_not_called()

    # -- what the answer costs ---------------------------------------------

    def test_login_with_ids_costs_one_live_read_and_no_backup_read(
        self, temp_home, sample_sequence_data
    ):
        s = self._switcher(sample_sequence_data, self._login("rt-renewed", "uuid-2"))
        with patch.object(
            s, "_read_active_credentials", wraps=s._read_active_credentials
        ) as live_read, patch.object(
            s, "_read_account_credentials", wraps=s._read_account_credentials
        ) as backup_read:
            assert s.current_account_number() == "2"
        assert live_read.call_count == 1
        assert backup_read.call_count == 0

    def test_login_the_labelled_slot_stores_costs_one_backup_read(
        self, temp_home, sample_sequence_data
    ):
        stored = self._login("rt-1")
        s = self._switcher(sample_sequence_data, stored, backups={"1": stored})
        with patch.object(
            s, "_read_active_credentials", wraps=s._read_active_credentials
        ) as live_read, patch.object(
            s, "_read_account_credentials", wraps=s._read_account_credentials
        ) as backup_read:
            assert s.current_account_number() == "1"
        assert live_read.call_count == 1
        assert [c.args[0] for c in backup_read.call_args_list] == ["1"]

    def test_account_list_reads_the_live_store_once(
        self, temp_home, sample_sequence_data
    ):
        """The read that finds the active slot is the one its row is built
        from, and the other slot's row is its own backup."""
        live = self._login("rt-renewed", "uuid-2")
        s = self._switcher(sample_sequence_data, live)
        with patch.object(
            s, "_read_active_credentials", wraps=s._read_active_credentials
        ) as live_read:
            rows = {str(row[0]): row for row in s._build_accounts_info()}
        assert live_read.call_count == 1
        assert (rows["2"][4], rows["2"][5]) == (True, live)
        assert (rows["1"][4], rows["1"][5]) == (False, self._backup(s, "1"))

    # -- status and usage --------------------------------------------------

    def test_status_reports_the_logins_slot(self, temp_home, sample_sequence_data):
        live = self._login("rt-renewed", "uuid-2")
        s = self._switcher(sample_sequence_data, live)
        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=oauth.UsageOutcome(None),
        ) as fetch:
            payload = s.status(json_output=True)
        assert payload["active"]["number"] == 2
        assert payload["active"]["email"] == self._EMAILS["2"]
        assert payload["active"]["managed"] is True
        assert fetch.call_args.args[:3] == ("2", self._EMAILS["2"], live)

    def test_status_of_a_login_that_is_no_managed_account(
        self, temp_home, sample_sequence_data, capsys
    ):
        s = self._switcher(
            sample_sequence_data, self._login("rt-x", "uuid-elsewhere"),
        )
        assert s.status(json_output=True)["active"] == {
            "email": self._EMAILS["1"], "managed": False,
        }
        s.status()
        out = capsys.readouterr().out
        assert "not a managed account" in out
        assert "Account-1" not in out

    def test_usage_goes_to_the_logins_slot_and_no_backup_is_written(
        self, temp_home, sample_sequence_data
    ):
        """Slot 2 gets the reading taken with the live login and slot 1 the
        one taken with its own backup. Slot 2's backup is newer than the live
        login here and stays, even though the lookup says the login is slot
        2's: nothing is written while the config names another account."""
        stored = {
            "1": self._login("rt-1"),
            "2": self._login("rt-2-newer", expires_at=9_999_999_999_999),
        }
        live = self._login("rt-2-older", "uuid-2", expires_at=9_999_999_990_000)
        s = self._switcher(sample_sequence_data, live, backups=stored)
        asked: dict[str, tuple] = {}

        def fetch(account_num, email, creds, **kwargs):
            asked[account_num] = (creds, kwargs.get("is_active"))
            pct = {"1": 11, "2": 22}[account_num]
            return oauth.UsageOutcome(
                {"five_hour": {"pct": pct}, "seven_day": {"pct": pct}}
            )

        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account", side_effect=fetch
        ), patch(
            "claude_swap.oauth.fetch_oauth_profile",
            return_value={
                "uuid": "uuid-2", "email": self._EMAILS["2"],
                "organizationUuid": "",
            },
        ):
            entries = s.usage_entries_by_account()
        assert asked == {"1": (stored["1"], False), "2": (live, True)}
        assert entries["2"].decision_value()["five_hour"]["pct"] == 22
        assert entries["1"].decision_value()["five_hour"]["pct"] == 11
        assert self._backup(s, "1") == stored["1"]
        assert self._backup(s, "2") == stored["2"]
        assert s._read_credentials() == live

    def test_expired_login_is_renewed_under_a_relabelled_config(
        self, temp_home, sample_sequence_data
    ):
        """The expired login says it is slot 2's while the config names slot
        1: it is renewed and saved as slot 2's, and slot 1's backup stays."""
        live = self._login("rt-2", "uuid-2", expires_at=1_000)
        renewed = self._login("rt-2-renewed", "uuid-2")
        s = self._switcher(sample_sequence_data, live, backups={"2": live})
        asked: dict[str, str] = {}

        def fetch(account_num, email, creds, **kwargs):
            asked[account_num] = creds
            return oauth.UsageOutcome({"five_hour": {"pct": 22}})

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(renewed, None),
        ) as refresh, patch(
            "claude_swap.oauth.try_fetch_usage_for_account", side_effect=fetch
        ):
            entries = s.usage_entries_by_account()
        assert refresh.call_args.args[0] == live
        assert asked == {"1": self._login("rt-stored-1"), "2": renewed}
        assert entries["2"].decision_value()["five_hour"]["pct"] == 22
        assert self._backup(s, "2") == renewed
        assert s._read_credentials() == renewed
        assert self._backup(s, "1") == self._login("rt-stored-1")

    def test_login_replaced_before_the_lock_is_not_read_as_the_slots(
        self, temp_home, sample_sequence_data
    ):
        """The usage pass read slot 2's expired login. By the time it holds
        the lock the store holds slot 1's, and the config still names slot 2:
        slot 1's login gives no reading for slot 2."""
        read = self._login("rt-2", "uuid-2", expires_at=1_000)
        s = self._switcher(
            sample_sequence_data, self._login("rt-1", "uuid-1"),
            label="2", backups={"2": read},
        )
        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials"
        ) as refresh, patch(
            "claude_swap.oauth.try_fetch_usage_for_account"
        ) as fetch:
            record = s._fetch_active_usage("2", self._EMAILS["2"], read)
        assert record.sentinel == USAGE_TOKEN_EXPIRED
        refresh.assert_not_called()
        fetch.assert_not_called()
        assert self._backup(s, "2") == read

    @pytest.mark.parametrize("case", ["login-without-ids", "slot-without-uuid"])
    def test_config_decides_the_refresh_when_the_ids_settle_nothing(
        self, temp_home, sample_sequence_data, case
    ):
        """Slot 2's expired login under a config that names slot 1 is left to
        Claude Code when the login carries no ids, or slot 2 records no uuid
        to hold them against."""
        if case == "slot-without-uuid":
            del sample_sequence_data["accounts"]["2"]["uuid"]
        live = self._login(
            "rt-2", None if case == "login-without-ids" else "uuid-2",
            expires_at=1_000,
        )
        s = self._switcher(sample_sequence_data, live, backups={"2": live})
        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials"
        ) as refresh:
            record = s._fetch_active_usage("2", self._EMAILS["2"], live)
        assert record.sentinel == USAGE_TOKEN_EXPIRED
        refresh.assert_not_called()
        assert s._read_credentials() == live

    def test_no_false_duplicate_warning_under_a_relabelled_config(
        self, temp_home, sample_sequence_data
    ):
        """The live login is the one slot 2 stores. Slot 1's row is built
        from slot 1's own backup, so no two rows hold one credential."""
        stored = self._login("rt-2")
        s = self._switcher(sample_sequence_data, stored, backups={"2": stored})
        assert s._duplicate_account_warnings(s._build_accounts_info()) == []

    # -- switching ----------------------------------------------------------

    @pytest.mark.parametrize("evidence", ["ids", "stored-copy", "stamps"])
    def test_switch_to_the_labelled_slot_is_a_real_switch(
        self, temp_home, sample_sequence_data, evidence
    ):
        """The config already names slot 1, but the login is slot 2's: slot
        1's stored login is activated, and slot 1's backup is not touched on
        the way."""
        stored = {
            "1": self._login("rt-1", expires_at=1_000, stamp=self._LINE_1),
            "2": self._login("rt-2", expires_at=1_000, stamp=self._LINE_2),
        }
        live = {
            "ids": self._login("rt-2-renewed", "uuid-2", expires_at=2_000),
            "stored-copy": self._login("rt-2", expires_at=2_000, access="at-newer"),
            "stamps": self._login(
                "rt-2-renewed", expires_at=2_000, stamp=self._LINE_2 + 300
            ),
        }[evidence]
        s = self._switcher(sample_sequence_data, live, backups=stored)
        result = s.switch_to("1", json_output=True)
        assert result["switched"] is True
        assert (result["from"]["number"], result["to"]["number"]) == (2, 1)
        assert self._backup(s, "1") == stored["1"]
        # Slot 2's backup moves on to the newer login only when it holds an
        # older one; a backup of the same lineage is left as it is.
        assert self._backup(s, "2") == (
            stored["2"] if evidence == "stored-copy" else live
        )
        assert oauth.credential_fingerprint(
            s._read_credentials()
        ) == oauth.credential_fingerprint(stored["1"])
        assert s.current_account_number() == "1"

    @pytest.mark.parametrize("evidence", ["ids", "stored-copy", "stamps"])
    def test_switch_to_the_logins_own_slot_is_already_there(
        self, temp_home, sample_sequence_data, evidence
    ):
        stored = {
            "1": self._login("rt-1", stamp=self._LINE_1),
            "2": self._login("rt-2", expires_at=500, stamp=self._LINE_2),
        }
        live = {
            "ids": self._login("rt-2-renewed", "uuid-2"),
            "stored-copy": self._login("rt-2", access="at-newer"),
            "stamps": self._login("rt-2-renewed", stamp=self._LINE_2 + 300),
        }[evidence]
        s = self._switcher(sample_sequence_data, live, backups=stored)
        result = s.switch_to("2", json_output=True)
        assert result["switched"] is False
        assert result["reason"] == "already-active"
        assert result["to"]["number"] == 2
        assert self._backup(s, "1") == stored["1"]
        assert self._backup(s, "2") == stored["2"]
        assert s._read_credentials() == live

    def test_best_measures_the_logins_slot_against_the_others(
        self, temp_home, sample_sequence_data
    ):
        """The login is slot 2's and slot 2 is nearly used up, so `best`
        moves to slot 1, the slot the config already names."""
        stored = {"1": self._login("rt-1"), "2": self._login("rt-2")}
        s = self._switcher(
            sample_sequence_data, self._login("rt-2", access="at-newer"),
            backups=stored,
        )
        usage = {
            "1": {"five_hour": {"pct": 10}, "seven_day": {"pct": 10}},
            "2": {"five_hour": {"pct": 95}, "seven_day": {"pct": 10}},
        }
        with patch.object(s, "_usage_by_account", return_value=usage):
            result = s.switch(strategy="best", json_output=True)
        assert result["switched"] is True
        assert (result["from"]["number"], result["to"]["number"]) == (2, 1)
        assert self._backup(s, "1") == stored["1"]

    @pytest.mark.parametrize("recorded", [1, 2])
    def test_plain_switch_rotates_from_the_logins_slot(
        self, temp_home, sample_sequence_data, recorded
    ):
        """The rotation starts at slot 2, whose login is live, whichever slot
        sequence.json recorded as active."""
        sample_sequence_data["activeAccountNumber"] = recorded
        stored = {num: self._login(f"rt-{num}") for num in ("1", "2", "3")}
        s = self._switcher(
            sample_sequence_data, self._login("rt-2", access="at-newer"),
            backups=stored, slots=("1", "2", "3"),
        )
        result = s.switch(json_output=True)
        assert result["switched"] is True
        assert (result["from"]["number"], result["to"]["number"]) == (2, 3)
        assert self._backup(s, "1") == stored["1"]

    # -- a stored login newer than the live one -----------------------------

    _SIGN_IN = 9_000_000_000_000  # one sign-in's refreshTokenExpiresAt

    def _stash_rows(self, s):
        return [
            (m["reason"], m["configSlot"], s._store._read_unclaimed_credential(i)[0])
            for i, m in s._store._list_unclaimed_credentials().items()
        ]

    @contextlib.contextmanager
    def _lookup(self, answer: bool):
        """The server during a switch: it names slot 1's account, or says
        nothing."""
        named = {
            "uuid": "uuid-1", "email": self._EMAILS["1"], "organizationUuid": "",
        }
        with patch(
            "claude_swap.oauth.fetch_oauth_profile",
            return_value=named if answer else None,
        ):
            yield

    @contextlib.contextmanager
    def _unreadable(self, s, num):
        """The store reports that slot ``num``'s backup cannot be read."""
        read = s._store._read_account_credentials

        def failing(account_num, email, failed=None, **kwargs):
            if account_num != num:
                return read(account_num, email, failed, **kwargs)
            if failed is not None:
                failed.append(True)
            return ""

        with patch.object(s._store, "_read_account_credentials", failing):
            yield

    def _renewed_in_the_backup_only(
        self, sample_sequence_data, account_uuid=None,
        live_ends=8_000_000_000_000, stored_ends=9_999_999_999_000,
        live_sign_in=_SIGN_IN, stored_sign_in=_SIGN_IN + 300,
    ):
        """A refresh that saved the successor to slot 1's backup and did not
        reach the live store."""
        live = self._login(
            "rt-spent", account_uuid, expires_at=live_ends, stamp=live_sign_in
        )
        successor = self._login(
            "rt-successor", account_uuid, expires_at=stored_ends,
            stamp=stored_sign_in,
        )
        s = self._switcher(sample_sequence_data, live, backups={"1": successor})
        return s, live, successor

    @pytest.mark.parametrize("answer, renewed", [
        (True, {}),
        (False, {"account_uuid": "uuid-1", "live_ends": 1_000}),
        (True, {"live_sign_in": _SIGN_IN + 600}),
        (True, {"live_sign_in": None, "stored_sign_in": None}),
        (True, {"live_sign_in": None}),
        (True, {"stored_sign_in": None}),
        (True, {"stored_sign_in": float("nan")}),
        (True, {"stored_sign_in": _SIGN_IN + 86_400_000}),
    ], ids=[
        "the-lookup-names-it", "only-its-ids-and-expired",
        "a-live-date-later-within-the-jitter", "no-sign-in-dates",
        "a-sign-in-date-on-the-stored-login-only",
        "a-sign-in-date-on-the-live-login-only", "a-nan-sign-in-date",
        "a-later-stored-sign-in-that-ends-later",
    ])
    def test_a_switch_away_keeps_the_successor_only_the_backup_holds(
        self, temp_home, sample_sequence_data, answer, renewed
    ):
        if answer:
            del sample_sequence_data["accounts"]["1"]["uuid"]
        s, live, successor = self._renewed_in_the_backup_only(
            sample_sequence_data, **renewed
        )
        with self._lookup(answer):
            s.switch_to("2", json_output=True)

        assert self._backup(s, "1") == successor
        assert self._stash_rows(s) == [("displaced-live-login", "1", live)]
        assert s._get_sequence_data()["accounts"]["1"]["uuid"] == "uuid-1"

    def test_switching_to_the_same_slot_restores_the_successor(
        self, temp_home, sample_sequence_data, caplog
    ):
        caplog.set_level(logging.INFO)
        s, live, successor = self._renewed_in_the_backup_only(sample_sequence_data)
        with self._lookup(True):
            s.switch_to("1", json_output=True)

        assert self._backup(s, "1") == successor
        assert "rt-successor" in s._read_credentials()
        assert self._stash_rows(s) == [("displaced-live-login", "1", live)]
        assert "does not belong to" not in caplog.text
        assert "Backed up account 1 (config only;" in caplog.text

    def test_a_switch_away_that_cannot_keep_the_older_login_does_not_move(
        self, temp_home, sample_sequence_data
    ):
        s, live, successor = self._renewed_in_the_backup_only(sample_sequence_data)
        with self._lookup(True), patch.object(
            s._store, "_write_unclaimed_credential",
            side_effect=OSError("disk full"),
        ), pytest.raises(OSError):
            s.switch_to("2", json_output=True)

        assert (s._read_credentials(), self._backup(s, "1")) == (live, successor)

    @pytest.mark.parametrize("usage_pass", [False, True], ids=[
        "switch", "usage-pass",
    ])
    def test_a_stored_login_that_cannot_be_read_is_not_written_over(
        self, temp_home, sample_sequence_data, usage_pass, caplog
    ):
        s, live, successor = self._renewed_in_the_backup_only(sample_sequence_data)
        refused = contextlib.nullcontext() if usage_pass else pytest.raises(
            CredentialReadError, match="Account-1 .*nothing was changed"
        )
        with self._lookup(True), self._unreadable(s, "1"), patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=oauth.UsageOutcome({"five_hour": {"pct": 1}}),
        ), refused:
            if usage_pass:
                s.usage_entries_by_account()
            else:
                s.switch_to("2", json_output=True)

        assert (s._read_credentials(), self._backup(s, "1")) == (live, successor)
        assert s._get_sequence_data()["activeAccountNumber"] == 1
        assert self._stash_rows(s) == []
        assert not [r for r in caplog.records if r.exc_info]

    def test_an_api_key_is_stored_over_one_that_cannot_be_read(
        self, temp_home, sample_sequence_data
    ):
        """A key has no date to order, so the unreadable backup refuses
        nothing."""
        sample_sequence_data["accounts"]["1"]["kind"] = "api_key"
        live = "sk-ant-api03-new"
        s = self._switcher(
            sample_sequence_data, live, backups={"1": "sk-ant-api03-old"}
        )
        with self._lookup(False), self._unreadable(s, "1"):
            s.switch_to("2", json_output=True)

        assert self._backup(s, "1") == live

    _TEXT_END = {"stamp": _SIGN_IN + 300, "expires_at": "9999999999000"}

    @pytest.mark.parametrize("live, stored, foreign_by_lookup, usage_pass", [
        ({"stamp": _SIGN_IN + 86_400_000}, {"stamp": _SIGN_IN}, False, False),
        ({"expires_at": 9_999_999_999_500}, {}, False, False),
        ({"expires_at": 9_999_999_999_500}, {"stamp": _SIGN_IN}, False, False),
        ({"stamp": _SIGN_IN},
         {"stamp": _SIGN_IN + 300, "account_uuid": "uuid-2"}, False, False),
        ({"stamp": _SIGN_IN}, {"stamp": _SIGN_IN + 300}, True, False),
        ({"stamp": _SIGN_IN}, _TEXT_END, False, False),
        ({"stamp": _SIGN_IN}, _TEXT_END, False, True),
        ({"stamp": _SIGN_IN}, {"stamp": "9000000000300"}, False, False),
        ({"expires_at": None}, {}, False, False),
        ({"stamp": _SIGN_IN},
         {"stamp": _SIGN_IN + 86_400_000, "expires_at": 7_000_000_000_000},
         False, False),
        ({"stamp": _SIGN_IN - 60_000, "expires_at": 9_999_999_999_500},
         {"stamp": _SIGN_IN}, False, False),
        ({"stamp": _SIGN_IN - 60_000, "expires_at": 9_999_999_999_500},
         {"stamp": _SIGN_IN}, False, True),
    ], ids=[
        "a-later-sign-in-that-ends-sooner", "the-live-login-ends-later",
        "one-sign-in-date-and-the-live-login-ends-later",
        "another-accounts-ids", "another-accounts-by-the-lookup",
        "text-expiry-switch", "text-expiry-usage-pass",
        "a-text-sign-in-date", "a-live-login-without-an-expiry",
        "a-later-stored-sign-in-that-ends-sooner",
        "a-lowered-sign-in-date-switch", "a-lowered-sign-in-date-usage-pass",
    ])
    def test_the_live_login_is_still_stored(
        self, temp_home, sample_sequence_data, live, stored, foreign_by_lookup,
        usage_pass,
    ):
        """The live login ends sooner than the stored one unless it says."""
        live = self._login("rt-live", **{"expires_at": 8_000_000_000_000} | live)
        stored = self._login("rt-stored", **stored)
        s = self._switcher(sample_sequence_data, live, backups={"1": stored})
        if foreign_by_lookup:
            s._probe_verdicts[s._lineage_key(
                "1", self._EMAILS["1"], oauth.credential_fingerprint(stored)
            )] = False
        with self._lookup(True), patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=oauth.UsageOutcome({"five_hour": {"pct": 1}}),
        ):
            if usage_pass:
                s.usage_entries_by_account()
            else:
                s.switch_to("2", json_output=True)

        assert self._backup(s, "1") == live
        assert self._stash_rows(s) == []

    def test_a_damaged_usage_cache_does_not_stop_a_switch_from_a_newer_login(
        self, temp_home, sample_sequence_data
    ):
        live = self._login("rt-live")
        stored = self._login("rt-stored", expires_at=8_000_000_000_000)
        s = self._switcher(sample_sequence_data, live, backups={"1": stored})
        with self._lookup(True), patch.object(
            s._usage_store, "entries", side_effect=ValueError("damaged cache"),
        ):
            s.switch_to("2", json_output=True)

        assert self._backup(s, "1") == live
        assert s._get_sequence_data()["activeAccountNumber"] == 2

    def test_a_usage_pass_leaves_the_newer_stored_login(
        self, temp_home, sample_sequence_data
    ):
        """The successor reaches the backup while the pass is asking whose the
        live login is."""
        s, live, successor = self._renewed_in_the_backup_only(sample_sequence_data)
        s._write_account_credentials("1", self._EMAILS["1"], live.replace(
            "rt-spent", "rt-before"
        ))

        def renewed_meanwhile(token):
            s._write_account_credentials("1", self._EMAILS["1"], successor)
            return {
                "uuid": "uuid-1", "email": self._EMAILS["1"],
                "organizationUuid": "",
            }

        with patch(
            "claude_swap.oauth.fetch_oauth_profile",
            side_effect=renewed_meanwhile,
        ) as lookup, patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=oauth.UsageOutcome({"five_hour": {"pct": 1}}),
        ):
            s.usage_entries_by_account()

        lookup.assert_called_once()
        assert self._backup(s, "1") == successor
        assert s._read_credentials() == live

    def test_empty_data_is_no_match(self):
        assert ClaudeAccountSwitcher._find_account_slot({}, "user@example.com", "") is None

    # -- a renewed login without ids --------------------------------------

    def test_renewed_idless_login_is_its_own_slots_not_the_labelled_one(
        self, temp_home, sample_sequence_data
    ):
        """Claude Code's renewal is a new refresh token with the same login
        stamp, held by no backup. Under a config naming slot 1 it is still
        read as slot 2's."""
        live = self._login("rt-2-renewed", stamp=self._LINE_2 + 300)
        s = self._switcher(sample_sequence_data, live, backups={
            "1": self._login("rt-1", stamp=self._LINE_1),
            "2": self._login("rt-2", expires_at=500, stamp=self._LINE_2),
        })

        assert s.current_account_number() == "2"

    def test_a_view_asks_the_stamps_from_the_cached_reads(
        self, temp_home, sample_sequence_data, monkeypatch
    ):
        live = self._login("rt-2-renewed", stamp=self._LINE_2 + 300)
        s = self._switcher(sample_sequence_data, live, backups={
            "1": self._login("rt-1", stamp=self._LINE_1),
            "2": self._login("rt-2", expires_at=500, stamp=self._LINE_2),
        })
        read = MagicMock(side_effect=s._store._read_account_credentials)
        monkeypatch.setattr(s._store, "_read_account_credentials", read)

        assert s.current_account_number() == "2"
        assert all(call.kwargs["cached"] for call in read.call_args_list)

    def test_one_stamp_question_reads_each_stored_login_once(
        self, temp_home, sample_sequence_data, monkeypatch
    ):
        live = self._login("rt-3-renewed", stamp=self._LINE_2 + 300)
        s = self._switcher(sample_sequence_data, live, backups={
            "1": self._login("rt-1", stamp=self._LINE_1),
            "3": self._login("rt-3", expires_at=500, stamp=self._LINE_2),
        }, slots=("1", "2", "3"))
        read = MagicMock(side_effect=s._store._read_account_credentials)
        monkeypatch.setattr(s._store, "_read_account_credentials", read)

        named = s._login_stamp_slot(
            live, s._get_sequence_data(), cached=False, skip="1", strict=True,
        )

        assert named == "3"
        assert sorted(c.args[0] for c in read.call_args_list) == ["1", "2", "3"]

    def test_the_stamps_name_no_slot_beside_an_unreadable_one(
        self, temp_home, sample_sequence_data
    ):
        live = self._login("rt-3-renewed", stamp=self._LINE_2 + 300)
        s = self._switcher(sample_sequence_data, live, backups={
            "3": self._login("rt-3", expires_at=500, stamp=self._LINE_2),
        }, slots=("1", "2", "3"))

        with self._unreadable(s, "2"):
            named = s._login_stamp_slot(
                live, s._get_sequence_data(), cached=False, skip="1",
                strict=True,
            )

        assert named is None

    @pytest.mark.parametrize("live", [
        _login("rt-renewed"),
        json.dumps({"claudeAiOauth": {"accessToken": "at-setup"}}),
    ], ids=["pair", "setup-token"])
    def test_a_login_without_a_stamp_costs_no_read_for_the_stamps(
        self, temp_home, sample_sequence_data, monkeypatch, live
    ):
        s = self._switcher(sample_sequence_data, live)
        read = MagicMock(side_effect=s._store._read_account_credentials)
        monkeypatch.setattr(s._store, "_read_account_credentials", read)

        assert s.current_account_number() == "1"
        # One each to compare the lineage.
        assert [call.args[0] for call in read.call_args_list] == ["1", "2"]

    def test_stamps_do_not_name_a_slot_a_lookup_ruled_out(
        self, temp_home, sample_sequence_data
    ):
        """An earlier pass found this lineage not to be slot 2's, and the
        switch gets no lookup answer: slot 2's backup stays."""
        live = self._login("rt-x", stamp=self._LINE_2 + 300)
        stored = self._login("rt-2", expires_at=500, stamp=self._LINE_2)
        s = self._switcher(sample_sequence_data, live, backups={
            "1": self._login("rt-1", stamp=self._LINE_1),
            "2": stored,
        }, slots=("1", "2", "3"))
        s._probe_verdicts[s._lineage_key(
            "2", self._EMAILS["2"], oauth.credential_fingerprint(live)
        )] = False

        assert s.current_account_number() == "1"
        assert s.switch_to("3", json_output=True)["switched"] is True
        assert self._backup(s, "2") == stored

    @pytest.mark.parametrize(
        "stamp, expires_at, slot_1_stamp, slot_2_stamp",
        [
            (_LINE_2 + 300, 9_999_999_999_000, _LINE_2 + 100, _LINE_2),
            (_LINE_2 + 300, 500, _LINE_1, _LINE_2),
            (None, 9_999_999_999_000, _LINE_1, None),
        ],
        ids=["stamp-shared", "not-a-later-generation", "no-stamp"],
    )
    def test_stamps_that_name_no_slot_leave_the_config_in_charge(
        self, temp_home, sample_sequence_data,
        stamp, expires_at, slot_1_stamp, slot_2_stamp,
    ):
        live = self._login("rt-2-renewed", expires_at=expires_at, stamp=stamp)
        s = self._switcher(sample_sequence_data, live, backups={
            "1": self._login("rt-1", expires_at=500, stamp=slot_1_stamp),
            "2": self._login("rt-2", expires_at=500, stamp=slot_2_stamp),
        })

        assert s.current_account_number() == "1"

    def test_ids_outrank_the_stamps(self, temp_home, sample_sequence_data):
        """Slot 2's stamp and a later expiry, but the ids are of an account no
        slot has."""
        live = self._login("rt-x", "uuid-elsewhere", stamp=self._LINE_2 + 300)
        s = self._switcher(sample_sequence_data, live, backups={
            "2": self._login("rt-2", expires_at=500, stamp=self._LINE_2),
        })

        assert s.current_account_number() is None

    def test_switch_does_not_ask_the_stamps_about_a_login_with_ids(
        self, temp_home, sample_sequence_data
    ):
        """Slot 1 records no uuid to hold the ids against, so they rule out
        slot 2 alone. Its stamp does not bring it back."""
        del sample_sequence_data["accounts"]["1"]["uuid"]
        live = self._login("rt-x", "uuid-elsewhere", stamp=self._LINE_2 + 300)
        stored = self._login("rt-2", expires_at=500, stamp=self._LINE_2)
        s = self._switcher(sample_sequence_data, live, backups={"2": stored})

        assert s.switch_to("2", json_output=True)["switched"] is True
        assert self._backup(s, "2") == stored


class TestPlatformDetection:
    """Test platform detection."""

    @patch("sys.platform", "darwin")
    def test_macos_detection(self, temp_home: Path):
        """Test macOS platform detection."""
        assert Platform.detect() == Platform.MACOS

    @patch("sys.platform", "linux")
    def test_linux_detection(self, temp_home: Path):
        """Test Linux platform detection."""
        # Ensure WSL_DISTRO_NAME is not set
        env = os.environ.copy()
        env.pop("WSL_DISTRO_NAME", None)
        with patch.dict(os.environ, env, clear=True):
            assert Platform.detect() == Platform.LINUX

    @patch("sys.platform", "linux")
    @patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"})
    def test_wsl_detection(self, temp_home: Path):
        """Test WSL platform detection."""
        assert Platform.detect() == Platform.WSL

    @patch("sys.platform", "win32")
    def test_windows_detection(self, temp_home: Path):
        """Test Windows platform detection."""
        assert Platform.detect() == Platform.WINDOWS

    @patch("sys.platform", "freebsd")
    def test_unknown_platform(self, temp_home: Path):
        """Test unknown platform detection."""
        assert Platform.detect() == Platform.UNKNOWN


class TestJsonOperations:
    """Test JSON read/write operations."""

    def test_write_and_read_json(self, temp_home: Path):
        """Test writing and reading JSON files."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()

        test_path = switcher.backup_dir / "test.json"
        test_data = {"key": "value", "number": 42, "nested": {"a": 1}}

        switcher._write_json(test_path, test_data)
        result = switcher._read_json(test_path)

        assert result == test_data

    def test_read_nonexistent_json(self, temp_home: Path):
        """Test reading non-existent JSON file returns None."""
        switcher = ClaudeAccountSwitcher()
        result = switcher._read_json(Path("/nonexistent/path.json"))
        assert result is None

    def test_read_invalid_json(self, temp_home: Path):
        """Test reading invalid JSON file returns None."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()

        test_path = switcher.backup_dir / "invalid.json"
        test_path.write_text("not valid json {{{")

        result = switcher._read_json(test_path)
        assert result is None

    @pytest.mark.skipif(sys.platform == "win32", reason="File permissions work differently on Windows")
    def test_json_file_permissions(self, temp_home: Path):
        """Test that JSON files are written with correct permissions."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()

        test_path = switcher.backup_dir / "secure.json"
        switcher._write_json(test_path, {"secret": "data"})

        # Check file permissions (0o600 = owner read/write only)
        stat = test_path.stat()
        assert stat.st_mode & 0o777 == 0o600


class TestGetCurrentAccount:
    """Test getting current account."""

    def test_no_config_file(self, temp_home: Path):
        """Test when no config file exists."""
        switcher = ClaudeAccountSwitcher()
        assert switcher._get_current_account() is None

    def test_with_valid_config(self, temp_home: Path, mock_claude_config: Path):
        """Test reading email from valid config."""
        switcher = ClaudeAccountSwitcher()
        assert switcher._get_current_account() == ("test@example.com", "")

    def test_config_without_oauth(self, temp_home: Path):
        """Test config file without oauthAccount."""
        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({"other": "data"}))

        switcher = ClaudeAccountSwitcher()
        assert switcher._get_current_account() is None

    def test_config_with_empty_email(self, temp_home: Path):
        """Test config with empty email address."""
        config_path = temp_home / ".claude.json"
        config_path.write_text(
            json.dumps({"oauthAccount": {"emailAddress": "", "accountUuid": "uuid"}})
        )

        switcher = ClaudeAccountSwitcher()
        assert switcher._get_current_account() is None


class TestGetClaudeConfigPathUtf8:
    """Regression: Windows default encoding must not break UTF-8 Claude configs."""

    def test_fallback_config_with_unicode_punctuation(self, temp_home: Path):
        """~/.claude.json with non-ASCII (e.g. smart quotes) must be readable."""
        config = {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "uuid-1",
                "displayName": "Name with \u201csmart\u201d quotes",
            }
        }
        fallback = temp_home / ".claude.json"
        fallback.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

        switcher = ClaudeAccountSwitcher()
        resolved = switcher._get_claude_config_path()
        assert resolved == fallback


class TestAccountExists:
    """Test account existence checking."""

    def test_account_exists(self, temp_home: Path, sample_sequence_data: dict):
        """Test checking if account exists."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        assert switcher._account_exists("account1@example.com", "") is True
        assert switcher._account_exists("nonexistent@example.com", "") is False

    def test_no_sequence_file(self, temp_home: Path):
        """Test account exists when no sequence file."""
        switcher = ClaudeAccountSwitcher()
        assert switcher._account_exists("any@example.com", "") is False


class TestResolveAccountIdentifier:
    """Test resolving account identifiers."""

    def test_resolve_by_number(self, temp_home: Path, sample_sequence_data: dict):
        """Test resolving account by number."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        assert switcher._resolve_account_identifier("1") == "1"
        assert switcher._resolve_account_identifier("2") == "2"

    def test_resolve_by_email(self, temp_home: Path, sample_sequence_data: dict):
        """Test resolving account by email."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        assert switcher._resolve_account_identifier("account1@example.com") == "1"
        assert switcher._resolve_account_identifier("account2@example.com") == "2"

    def test_resolve_nonexistent(self, temp_home: Path, sample_sequence_data: dict):
        """Test resolving non-existent account."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        assert switcher._resolve_account_identifier("nonexistent@example.com") is None
        assert switcher._resolve_account_identifier("999") == "999"  # Numbers pass through


class TestAliasValidation:
    """Test alias format validation (models.normalize_alias)."""

    def test_valid_aliases(self, temp_home: Path):
        for alias in ["dev", "work-1", "client_a", "team.b", "DEV"]:
            normalize_alias(alias)  # must not raise

    def test_invalid_aliases(self, temp_home: Path):
        for alias in ["123", "dev@work", "dev work", "", "dev/work", "-dev"]:
            with pytest.raises(ValueError):
                normalize_alias(alias)


class TestResolveByAlias:
    """Test resolving account identifiers via alias, and precedence."""

    def _write(self, switcher, data):
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, data)

    def test_empty_identifier_never_matches_aliasless_account(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """An empty identifier must not silently resolve to whichever account
        happens to have no alias set — it should just never match."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher._find_account_by_alias("") is None
        assert switcher._resolve_account_identifier("") is None

    def test_resolve_by_alias(self, temp_home: Path, sample_sequence_data: dict):
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher._resolve_account_identifier("dev") == "2"

    def test_resolve_by_alias_case_insensitive(self, temp_home: Path, sample_sequence_data: dict):
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher._resolve_account_identifier("DEV") == "2"

    def test_number_takes_precedence_over_alias(self, temp_home: Path, sample_sequence_data: dict):
        # An alias that happens to be numeric-looking can't occur (validation
        # rejects it), but a plain numeric identifier must always resolve as
        # a slot number, never fall through to alias matching.
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher._resolve_account_identifier("1") == "1"

    def test_alias_takes_precedence_over_unrelated_email(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        # Alias resolution happens before the email-match branch.
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher._resolve_account_identifier("account1@example.com") == "1"
        assert switcher._resolve_account_identifier("dev") == "2"

    def test_resolve_account_public_wrapper_supports_alias(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """resolve_account (used by map/run) has no email-format gate, so it
        already supports aliases once _resolve_account_identifier does."""
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num, email, org_uuid = switcher.resolve_account("dev")
        assert num == "2"
        assert email == "account2@example.com"

    @pytest.mark.parametrize("identifier", ["account2@example.com", "dev"])
    @pytest.mark.parametrize("reads_before_swap", [1, 2, 3])
    def test_resolve_account_answers_from_one_read(
        self,
        temp_home: Path,
        sample_sequence_data: dict,
        monkeypatch,
        identifier: str,
        reads_before_swap: int,
    ):
        """`cswap swap 1 2` in another terminal lands right after one read of
        the account list. Whichever read that is, the email and organisation
        returned are those of the account that was asked for, never the ones
        of the account the swap put in its old slot."""
        sample_sequence_data["accounts"]["1"]["organizationUuid"] = "org-1"
        sample_sequence_data["accounts"]["2"]["organizationUuid"] = "org-2"
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        read = switcher._get_sequence_data
        reads: list[int] = []

        def read_then_swap():
            data = read()
            reads.append(1)
            if len(reads) == reads_before_swap:
                switcher.swap_accounts("1", "2")
            return data

        monkeypatch.setattr(switcher, "_get_sequence_data", read_then_swap)

        _, email, org_uuid = switcher.resolve_account(identifier)

        assert (email, org_uuid) == ("account2@example.com", "org-2")


class TestAliasCommand:
    """Test ClaudeAccountSwitcher.set_alias()/unset_alias()/list_aliases()."""

    def _write(self, switcher, data):
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, data)

    def test_set_alias_by_number(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num, normalized = switcher.set_alias("2", "dev")

        assert num == "2"
        assert normalized == "dev"
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["alias"] == "dev"

    def test_set_alias_normalizes_to_lowercase(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        _, normalized = switcher.set_alias("2", "DEV")

        assert normalized == "dev"
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["alias"] == "dev"

    def test_set_alias_by_email(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num, _ = switcher.set_alias("account2@example.com", "dev")

        assert num == "2"
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["alias"] == "dev"

    def test_rename_via_existing_alias_identifier(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """cswap alias <old> <new> — identifier can itself be an alias."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher.set_alias("1", "dev")

        num, normalized = switcher.set_alias("dev", "prod")

        assert num == "1"
        assert normalized == "prod"
        assert switcher._resolve_account_identifier("prod") == "1"
        assert switcher._resolve_account_identifier("dev") is None

    def test_set_invalid_alias_raises(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(ValidationError):
            switcher.set_alias("2", "123")

    def test_set_duplicate_alias_raises(self, temp_home: Path, sample_sequence_data: dict):
        sample_sequence_data["accounts"]["1"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(ConfigError):
            switcher.set_alias("2", "dev")

    def test_unset_alias(self, temp_home: Path, sample_sequence_data: dict):
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num = switcher.unset_alias("2")

        assert num == "2"
        data = switcher._get_sequence_data()
        assert "alias" not in data["accounts"]["2"]

    def test_unset_alias_idempotent(self, temp_home: Path, sample_sequence_data: dict):
        """Clearing an already-unset alias must not raise."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        switcher.unset_alias("2")  # never set — should be a silent no-op
        switcher.unset_alias("2")

    def test_alias_unknown_account_raises(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(AccountNotFoundError):
            switcher.set_alias("999", "dev")

    def test_list_aliases(self, temp_home: Path, sample_sequence_data: dict):
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher.list_aliases() == [("2", "dev", "account2@example.com")]

    def test_list_aliases_sequence_order(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher.set_alias("2", "content")
        switcher.set_alias("1", "dev")

        assert switcher.list_aliases() == [
            ("1", "dev", "account1@example.com"),
            ("2", "content", "account2@example.com"),
        ]

    def test_list_aliases_empty(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        assert switcher.list_aliases() == []


@pytest.mark.parametrize(
    "setter, args, field, expected",
    [
        ("set_alias", ("2", "dev"), "alias", "dev"),
        ("unset_alias", ("2",), "alias", None),
        ("set_account_threshold", ("2", 85), "threshold", 85),
        ("set_account_priority", ("2", 5), "priority", 5),
        ("set_account_disabled", ("2", True), "disabled", True),
    ],
)
def test_a_setting_keeps_a_change_written_under_the_lock(
    temp_home: Path, sample_sequence_data: dict, setter, args, field, expected
):
    """The setter reads and writes under the account lock, so it does not undo
    what the lock's holder writes after its own read."""
    import threading

    from claude_swap.locking import FileLock

    sample_sequence_data["accounts"]["2"]["alias"] = "old"
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    errors = []

    def run():
        try:
            getattr(switcher, setter)(*args)
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=run, daemon=True)
    with FileLock(switcher.lock_file):
        data = switcher._get_sequence_data()
        thread.start()
        thread.join(0.5)
        data["accounts"]["1"]["alias"] = "other"
        switcher._write_json(switcher.sequence_file, data)
    thread.join(20)

    assert not thread.is_alive()
    assert errors == []
    accounts = switcher._get_sequence_data()["accounts"]
    assert accounts["1"].get("alias") == "other"
    assert accounts["2"].get(field) == expected


class TestDirectorySetup:
    """Test directory setup."""

    def test_creates_directories(self, temp_home: Path):
        """Test that setup creates required directories."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()

        assert switcher.backup_dir.exists()
        assert switcher.configs_dir.exists()
        assert switcher.credentials_dir.exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="File permissions work differently on Windows")
    def test_directory_permissions(self, temp_home: Path):
        """Test that directories have correct permissions."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()

        for directory in [switcher.backup_dir, switcher.configs_dir, switcher.credentials_dir]:
            stat = directory.stat()
            assert stat.st_mode & 0o777 == 0o700


class TestAddAccountRefresh:
    """Test refreshing credentials for an existing account."""

    def test_readd_existing_account_updates_credentials(
        self, temp_home: Path, mock_claude_config: Path, capsys
    ):
        """Re-adding an existing account should update its credentials, not duplicate it."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()

        old_creds = json.dumps({"claudeAiOauth": {"accessToken": "old-token"}})
        new_creds = json.dumps({"claudeAiOauth": {"accessToken": "new-token"}})

        # Track what was written to credential storage
        stored = {}

        def mock_write_creds(num, email, creds):
            stored["creds"] = creds

        def mock_read_creds(num, email):
            return stored.get("creds", "")

        # First add
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(old_creds, False)), \
             patch.object(switcher, "_write_account_credentials", side_effect=mock_write_creds):
            switcher.add_account()

        # Verify first add
        data = switcher._get_sequence_data()
        assert len(data["accounts"]) == 1
        assert data["accounts"]["1"]["email"] == "test@example.com"
        assert "old-token" in stored["creds"]

        # Re-add same account with new credentials
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(new_creds, False)), \
             patch.object(switcher, "_write_account_credentials", side_effect=mock_write_creds):
            switcher.add_account()

        # Should still have only 1 account
        data = switcher._get_sequence_data()
        assert len(data["accounts"]) == 1
        assert len(data["sequence"]) == 1

        # Should have printed update message
        output = capsys.readouterr().out
        assert "Updated credentials" in output

        # Verify credentials were actually updated
        assert "new-token" in stored["creds"]


class TestGetNextAccountNumber:
    """Test getting next account number."""

    def test_first_account(self, temp_home: Path):
        """Test first account number is 1."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()

        assert switcher._get_next_account_number() == 1

    def test_with_existing_accounts(self, temp_home: Path, sample_sequence_data: dict):
        """Test next number after existing accounts."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        assert switcher._get_next_account_number() == 3


class TestStatus:
    """Test status command."""

    def test_status_no_account(self, temp_home: Path):
        """Test status when no account is logged in."""
        switcher = ClaudeAccountSwitcher()
        # Should not raise, just print
        switcher.status()

    def test_status_unmanaged_account(
        self, temp_home: Path, mock_claude_config: Path
    ):
        """Test status with unmanaged account."""
        switcher = ClaudeAccountSwitcher()
        switcher.status()

    def test_status_managed_account(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Test status with managed account."""
        # Update sequence data to match mock config email
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        switcher.status()

    @pytest.mark.parametrize(
        "mode, other_email, tagged",
        [
            ("auto", "other@example.com", False),
            ("auto", "test@example.com", True),
            ("on", "other@example.com", True),
            ("off", "test@example.com", False),
        ],
    )
    def test_status_org_tag_follows_ui_org_tag(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict,
        capsys, mode, other_email, tagged,
    ):
        accounts = sample_sequence_data["accounts"]
        accounts["1"].update(
            email="test@example.com", organizationUuid="", organizationName="orgA"
        )
        accounts["2"].update(
            email=other_email, organizationUuid="org-2", organizationName="orgB"
        )
        creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        settings_path(switcher.backup_dir).write_text(json.dumps({"ui": {"orgTag": mode}}))

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(creds, False)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None)):
            switcher.status()

        output = capsys.readouterr().out
        assert ("[orgA]" in output) is tagged
        assert ("(test@example.com)" in output) is not tagged


class TestStatusCache:
    """status() shares the usage.json cache with list_accounts."""

    def test_status_uses_cached_usage(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """A fresh store entry for the active account skips the API call."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        UsageStore(switcher.backup_dir / "cache").record(
            {"1": FetchRecord(usage={
                "five_hour": {"pct": 25, "clock": "Jan 1 03:00", "countdown": "1h"},
                "seven_day": {"pct": 60, "clock": "Jan 2 03:00", "countdown": "2d"},
            })},
            {"1": ("test@example.com", "")},
        )

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            switcher.status()

        mock_fetch.assert_not_called()
        output = capsys.readouterr().out
        assert "25%" in output
        assert "60%" in output

    def test_status_fetches_with_is_active_true_when_cc_running(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """When Claude Code is running, fetch with is_active=True (never refresh live creds)."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        usage_result = {
            "five_hour": {"pct": 10, "clock": "Jan 1 03:00", "countdown": "0m"},
            "seven_day": {"pct": 50, "clock": "Jan 2 03:00", "countdown": "0m"},
        }

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)) as mock_fetch:
            switcher.status()

        mock_fetch.assert_called_once()
        assert mock_fetch.call_args.kwargs.get("is_active") is True

        output = capsys.readouterr().out
        assert "10%" in output

        entry = UsageStore(switcher.backup_dir / "cache").entries(
            {"1": ("test@example.com", "")}
        )["1"]
        assert entry.last_good == usage_result

    def test_status_preserves_other_accounts_in_cache(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Fetching the active account merges into the store without clobbering others."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        # Store has only account "2"; status() runs for account "1"
        store = UsageStore(switcher.backup_dir / "cache")
        store.record(
            {"2": FetchRecord(usage={"five_hour": {"pct": 80}})},
            {"2": ("account2@example.com", "")},
        )

        usage_result = {"five_hour": {"pct": 10, "clock": "Jan 1 03:00", "countdown": "0m"}}

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)):
            switcher.status()

        entries = store.entries(
            {"1": ("test@example.com", ""), "2": ("account2@example.com", "")}
        )
        assert entries["1"].last_good == usage_result
        assert entries["2"].last_good == {"five_hour": {"pct": 80}}


def _oauth_creds(token: str, expires_in_s: float) -> str:
    """Credential JSON with an access token expiring ``expires_in_s`` from now."""
    return json.dumps({"claudeAiOauth": {
        "accessToken": token,
        "refreshToken": f"rt-{token}",
        "expiresAt": int((time.time() + expires_in_s) * 1000),
    }})


class TestFetchAccountUsageSessionProfile:
    """Inactive-account fetches source credentials from the session profile.

    Claude rotates the token family inside a session profile and nothing
    syncs it back, so the backup copy's refresh token is a consumed
    generation once a session has run — fetching with it 401s forever and
    usage silently freezes at the last pre-session measurement.
    """

    def _info(self, backup_creds: str) -> tuple:
        return (2, "test@example.com", "Org", "org-uuid", False, backup_creds, "")

    def test_fresh_session_credentials_fetch_read_only(self, temp_home: Path):
        """Profile creds are used with is_active=True (no refresh, no persist)."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 5}}
        mock_fetch.assert_called_once()
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True
        assert "persist_credentials" not in kwargs

    def test_expired_session_credentials_with_live_session_is_sentinel(
        self, temp_home: Path
    ):
        """Live claude refreshes lazily — don't burn a request that would 401."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", -60)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.sentinel == USAGE_TOKEN_EXPIRED
        assert record.sent is False
        mock_fetch.assert_not_called()

    def test_rejected_session_credentials_with_live_session_is_sentinel(
        self, temp_home: Path
    ):
        """A 401 on a live session's credential is the claude having rotated
        past the copy we read; it renews on its own next call. Recording the
        401 would back the slot off and probe the endpoint into a 429."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._write_account_credentials("2", "test@example.com", backup)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="http-401")):
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.sentinel == USAGE_TOKEN_EXPIRED
        assert record.sent is True
        assert record.error is None
        assert record.rejected_fp == oauth.access_token_fingerprint(session)
        assert switcher.read_account_credentials("2", "test@example.com") == backup

    def test_stamped_session_credential_is_not_requested_again(self, temp_home: Path):
        """Once refused, the same credential draws no request: the live
        claude renews it, and only a rotated token is worth asking about."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        stamp = oauth.access_token_fingerprint(session)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup), stamp)

        assert record.sentinel == USAGE_TOKEN_EXPIRED
        assert record.sent is False
        mock_fetch.assert_not_called()

    def test_rotated_session_credential_after_a_stamp_is_requested(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session-2", 7200)
        stamp = oauth.access_token_fingerprint(_oauth_creds("sk-session", 7200))

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 3}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup), stamp)

        assert record.usage == {"five_hour": {"pct": 3}}
        mock_fetch.assert_called_once()

    def test_live_session_without_profile_credentials_serves_backup_read_only(
        self, temp_home: Path
    ):
        """No profile credential to read: the backup copy serves, but the live
        claude owns the family, so no refresh is offered."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 7}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 7}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == backup
        assert kwargs.get("is_active") is True
        assert "refresh_via" not in kwargs

    def test_live_session_without_profile_credentials_and_expired_backup_is_sentinel(
        self, temp_home: Path
    ):
        """An expired backup copy under a live session is known refused."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -60)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.sentinel == USAGE_TOKEN_EXPIRED
        mock_fetch.assert_not_called()

    def test_live_session_rejected_backup_is_sentinel(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="http-401")):
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.sentinel == USAGE_TOKEN_EXPIRED
        assert record.error is None
        assert record.rejected_fp == oauth.access_token_fingerprint(backup)

    def test_stamped_backup_under_live_session_is_not_requested_again(
        self, temp_home: Path
    ):
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            record = switcher._fetch_account_usage(
                self._info(backup), oauth.access_token_fingerprint(backup)
            )

        assert record.sentinel == USAGE_TOKEN_EXPIRED
        mock_fetch.assert_not_called()

    def test_refused_credential_is_requested_once_across_passes(self, temp_home: Path):
        """The collect pass carries the stamp: a live session whose
        credential the server refuses costs one request, not one per pass."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        info = self._info(backup)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="http-401")) as mock_fetch:
            first = switcher._collect_usage_entries([info])["2"]
            second = switcher._collect_usage_entries([info])["2"]

        assert first.sentinel == USAGE_TOKEN_EXPIRED
        assert second.sentinel == USAGE_TOKEN_EXPIRED
        mock_fetch.assert_called_once()

    def test_live_session_other_errors_keep_their_identity(self, temp_home: Path):
        """A 429 is the account's budget, not the credential: it must keep
        pacing the slot exactly as before."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(
                       None, error="http-429", retry_after_s=3600.0
                   )):
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.sentinel is None
        assert record.error == "http-429"
        assert record.retry_after_s == 3600.0

    def test_expired_session_credentials_without_live_session_falls_back(
        self, temp_home: Path
    ):
        """No live session, and the backup is the FRESHER credential (a
        re-login after the profile last ran): the backup path runs, refresh
        machinery included, and the older profile is not adopted over it."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", 7200)
        session = _oauth_creds("sk-session", -60)
        switcher._write_account_credentials("2", "test@example.com", backup)

        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 9}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 9}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == backup
        assert kwargs.get("is_active") is False
        assert kwargs.get("refresh_via") is not None  # consume gate replaces persist
        assert switcher.read_account_credentials("2", "test@example.com") == backup

    def test_exited_session_ahead_of_backup_is_adopted(self, temp_home: Path):
        """No live session and the profile is the newer generation: its
        credential becomes the backup, and the fetch runs on it through the
        idle path (refresh allowed — nothing else rotates that family now)
        instead of POSTing the backup's dead grant."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._write_account_credentials("2", "test@example.com", backup)
        self._write_profile_identity(switcher, "test@example.com", "org-uuid")

        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 9}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 9}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is False
        assert kwargs.get("refresh_via") is not None
        assert switcher.read_account_credentials("2", "test@example.com") == session

    def test_live_session_ahead_of_backup_is_not_adopted(self, temp_home: Path):
        """A live claude owns its profile's family: read-only fetch, backup untouched."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._write_account_credentials("2", "test@example.com", backup)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            switcher._fetch_account_usage(self._info(backup))

        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True
        assert switcher.read_account_credentials("2", "test@example.com") == backup

    def _seed_exited_profile(self, switcher, session: str) -> Path:
        """An exited session's profile on disk: its credential, plus the
        identity ``_bootstrap`` writes into every profile's ``.claude.json``
        (adoption refuses to write without one)."""
        self._write_profile_identity(switcher, "test@example.com", "org-uuid")
        session_dir = switcher._session_dir("2", "test@example.com")
        (session_dir / ".credentials.json").write_text(session)
        return session_dir

    def test_unreadable_session_record_keeps_the_profile_read_only(
        self, temp_home: Path
    ):
        """A record that could not be read is not "nobody there" (a claude
        behind it may still be rotating the family): adoption is refused as
        undecidable, and the fetch reads the profile's credential read-only,
        as before adoption existed, rather than dropping to a backup that may
        be a consumed generation and refreshing it."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._write_account_credentials("2", "test@example.com", backup)
        session_dir = self._seed_exited_profile(switcher, session)
        (session_dir / "sessions").mkdir()
        (session_dir / "sessions" / "9999.json").write_text("not json{{{")

        with patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 5}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True
        assert kwargs.get("refresh_via") is None
        assert switcher.read_account_credentials("2", "test@example.com") == backup

    def test_lock_contention_keeps_the_profile_read_only(self, temp_home: Path):
        """cswap's lock held elsewhere: adoption cannot be decided this pass,
        and the fetch reads the profile's credential read-only instead of
        refreshing the backup underneath whatever holds the lock."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._write_account_credentials("2", "test@example.com", backup)
        self._seed_exited_profile(switcher, session)

        with patch("claude_swap.switcher.FileLock", side_effect=LockError("busy")), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 5}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True
        assert switcher.read_account_credentials("2", "test@example.com") == backup

    def test_failed_adoption_write_never_raises(self, temp_home: Path):
        """``_fetch_account_usage`` never raises: it runs one worker per slot
        under executor.map, where one slot's raise discards every slot's
        result for the pass. A backup write that fails leaves the profile
        ahead of a backup it could not advance, so the fetch reads the
        profile's credential read-only and the backup is left alone."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._write_account_credentials("2", "test@example.com", backup)
        self._seed_exited_profile(switcher, session)

        with patch.object(switcher._store, "_write_account_credentials",
                          side_effect=OSError("disk full")) as mock_write, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        mock_write.assert_called_once()  # the write was reached, and failed
        assert record.usage == {"five_hour": {"pct": 5}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True
        assert switcher.read_account_credentials("2", "test@example.com") == backup

    def test_no_session_profile_uses_backup_path(self, temp_home: Path):
        """Accounts without a session profile behave exactly as before."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 9}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 9}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == backup
        assert kwargs.get("is_active") is False
        assert kwargs.get("refresh_via") is not None  # consume gate replaces persist

    def test_exited_session_rejected_backup_still_refreshes(self, temp_home: Path):
        """With nobody live the backup is cswap's to refresh: a 401 stays an
        error for the store's own retry-and-strike accounting."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)

        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=None), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="http-401")) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.sentinel is None
        assert record.error == "http-401"
        kwargs = mock_fetch.call_args.kwargs
        assert kwargs.get("is_active") is False
        assert kwargs.get("refresh_via") is not None

    def _write_profile_identity(self, switcher, email: str, org_uuid) -> None:
        session_dir = switcher._session_dir("2", "test@example.com")
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "organizationUuid": org_uuid}
        }))

    def test_drifted_profile_email_falls_back_to_backup(self, temp_home: Path):
        """An in-session /login as another account must not feed that account's
        usage into this slot: the fetch ignores the drifted profile credential
        and uses the backup — refreshable, since the live session no longer
        holds this slot's token family."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)
        session = _oauth_creds("sk-session", 7200)
        self._write_profile_identity(switcher, "other@example.com", "org-other")

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 9}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 9}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == backup
        assert kwargs.get("is_active") is False
        assert kwargs.get("refresh_via") is not None  # consume gate replaces persist

    def test_drifted_profile_org_same_email_falls_back(self, temp_home: Path):
        """Same email, different org (the j@ck.gg merge-artifact shape) is a
        different subscription — still drift."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", 7200)
        session = _oauth_creds("sk-session", 7200)
        self._write_profile_identity(switcher, "test@example.com", "org-uuid-other")

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 9}})) as mock_fetch:
            switcher._fetch_account_usage(self._info(backup))

        args, _kwargs = mock_fetch.call_args
        assert args[2] == backup

    def test_matching_profile_identity_uses_session_credentials(self, temp_home: Path):
        """The guard must not regress the normal case: matching identity keeps
        the profile-credential fast path (read-only)."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        self._write_profile_identity(switcher, "test@example.com", "org-uuid")

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 5}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True

    def test_unreadable_profile_identity_trusts_session_credentials(
        self, temp_home: Path
    ):
        """A profile dir without a readable .claude.json is not treated as
        drift — the profile's token family stays the credential truth."""
        switcher = ClaudeAccountSwitcher()
        backup = _oauth_creds("sk-backup", -3600)
        session = _oauth_creds("sk-session", 7200)
        switcher._session_dir("2", "test@example.com").mkdir(parents=True)

        with patch.object(switcher, "_live_session_pids", return_value=[123]), \
             patch("claude_swap.session.read_session_credentials",
                   return_value=session), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(self._info(backup))

        assert record.usage == {"five_hour": {"pct": 5}}
        args, kwargs = mock_fetch.call_args
        assert args[2] == session
        assert kwargs.get("is_active") is True

    def test_a_sentinel_after_saving_a_new_login_still_counts(
        self, temp_home: Path
    ):
        """Saving a new active login asks the profile endpoint, so the pass
        sent a request even when the fetch behind it sends none."""
        switcher = ClaudeAccountSwitcher()
        info = self._info(json.dumps({"claudeAiOauth": {"accessToken": "sk"}}))
        with patch.object(switcher, "_save_active_login", return_value=True), \
             patch.object(
                 switcher, "_fetch_account_usage",
                 return_value=FetchRecord(sentinel=USAGE_TOKEN_EXPIRED),
             ):
            saved = switcher._run_usage_fetches([info], relogged={"2": "claim"})
            plain = switcher._run_usage_fetches([info])

        assert saved["2"].sent is True
        assert plain["2"].sent is False


class TestSetupTokenHeaderProbeWiring:
    """``usage.headerProbe`` reaches every fetch, and a probed setup-token
    account is paced by the store like any other fetch."""

    CREDS = json.dumps({"claudeAiOauth": {
        "accessToken": "sk-ant-oat01-x", "scopes": ["user:inference"],
    }})

    def _info(self) -> tuple:
        return (3, "setup-token-3@token.local", "", "", False, self.CREDS, "")

    def test_setting_reaches_the_fetch_and_reloads_on_change(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="http-429")) as mock_fetch:
            switcher._fetch_account_usage(self._info())
            # Opt-in: each probe is a real request on the subscription.
            assert mock_fetch.call_args.kwargs["header_probe"] is False
            assert mock_fetch.call_args.kwargs["scoped_probe"] is False
            assert mock_fetch.call_args.kwargs["request_log"] is False
            set_setting(switcher.backup_dir, "usage.headerProbe", "true")
            # A same-second rewrite can keep the mtime; force a visible change.
            path = settings_path(switcher.backup_dir)
            os.utime(path, (time.time() + 5, time.time() + 5))
            switcher._fetch_account_usage(self._info())
            assert mock_fetch.call_args.kwargs["header_probe"] is True
            # The Fable probe is a second opt-in.
            assert mock_fetch.call_args.kwargs["scoped_probe"] is False
            set_setting(switcher.backup_dir, "usage.fableProbe", "true")
            set_setting(switcher.backup_dir, "usage.requestLog", "true")
            os.utime(path, (time.time() + 10, time.time() + 10))
            stored = {"seven_day": {"pct": 1.0}}
            switcher._fetch_account_usage(self._info(), None, stored)
            assert mock_fetch.call_args.kwargs["scoped_probe"] is True
            assert mock_fetch.call_args.kwargs["request_log"] is True
            # The stored reading rides along: it can pause the Fable probe.
            assert mock_fetch.call_args.kwargs["last_usage"] is stored

    def test_probe_is_paced_by_the_store(self, temp_home: Path):
        """One collect pass sends one probe; a second pass inside the serve
        TTL re-serves the stored reading without any request."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        set_setting(switcher.backup_dir, "usage.headerProbe", "true")
        endpoint = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 429, "Too Many",
            hdrs=None, fp=None,
        )
        probe = MagicMock()
        probe.headers = {
            "anthropic-ratelimit-unified-5h-utilization": "0.25",
            "anthropic-ratelimit-unified-5h-reset": str(int(time.time()) + 3600),
            "anthropic-ratelimit-unified-7d-utilization": "0.5",
            "anthropic-ratelimit-unified-7d-reset": str(int(time.time()) + 86400),
        }
        probe.__enter__ = lambda s: s
        probe.__exit__ = MagicMock(return_value=False)
        urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            urls.append(req.full_url)
            if req.full_url == oauth.USAGE_PROBE_URL:
                return probe
            raise endpoint

        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.urllib.request.urlopen", side_effect=fake_urlopen):
            first = switcher._collect_usage_entries([self._info()])["3"]
            second = switcher._collect_usage_entries([self._info()])["3"]

        # The usage endpoint is never asked: it cannot read a setup-token.
        # One pass = one probe; Fable's is off unless usage.fableProbe is set.
        assert urls == [oauth.USAGE_PROBE_URL]
        assert first.last_error is None
        assert first.last_good["five_hour"]["pct"] == 25.0
        assert first.last_good["seven_day"]["pct"] == 50.0
        assert first.next_poll_at is not None
        assert oauth.account_headroom(second.decision_value()) == 50.0

    @pytest.mark.parametrize("active", [False, True])
    def test_a_spent_fable_bucket_is_not_asked_about_again(
        self, temp_home: Path, active
    ):
        """With ``usage.fableProbe`` on, the pass that finds Fable refused
        stores the row; later passes send the main probe only and keep that
        row, for an idle account and for the active one."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        set_setting(switcher.backup_dir, "usage.headerProbe", "true")
        set_setting(switcher.backup_dir, "usage.fableProbe", "true")
        clock = {"now": time.time()}
        switcher._usage_store.clock = lambda: clock["now"]
        now = int(time.time())
        main = {
            "anthropic-ratelimit-unified-status": "allowed",
            "anthropic-ratelimit-unified-5h-utilization": "0.25",
            "anthropic-ratelimit-unified-5h-reset": str(now + 3 * 3600),
            "anthropic-ratelimit-unified-7d-utilization": "0.5",
            "anthropic-ratelimit-unified-7d-reset": str(now + 4 * 86400),
        }
        ok = MagicMock()
        ok.headers = main
        ok.__enter__ = lambda s: s
        ok.__exit__ = MagicMock(return_value=False)
        refused = self._probe_429({
            **main,
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-7d_oi-utilization": "1.0",
            "anthropic-ratelimit-unified-7d_oi-reset": str(now + 2 * 86400),
        })
        asked: list[str] = []

        def fake_urlopen(req, timeout=None):
            model = json.loads(req.data)["model"]
            asked.append(model)
            if model == oauth.USAGE_PROBE_MODEL:
                return ok
            raise refused

        info = (3, "setup-token-3@token.local", "", "", active, self.CREDS, "")
        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.urllib.request.urlopen", side_effect=fake_urlopen):
            first = switcher._collect_usage_entries([info])["3"]
            assert asked == [oauth.USAGE_PROBE_MODEL, "claude-fable-5-1"]
            [row] = first.last_good["scoped"]
            assert (row["name"], row["pct"]) == ("Fable", 100.0)
            for elapsed in (900, 1800, 2700):
                clock["now"] += 900
                entry = switcher._collect_usage_entries([info], {"3"})["3"]
        assert asked == [oauth.USAGE_PROBE_MODEL, "claude-fable-5-1"] + [
            oauth.USAGE_PROBE_MODEL
        ] * 3
        assert entry.last_error is None
        assert entry.last_good["five_hour"]["pct"] == 25.0
        [kept] = entry.last_good["scoped"]
        for key in ("name", "pct", "resets_at", "probe_after"):
            assert kept[key] == row[key]
        assert oauth.account_headroom(entry.last_good, ["Fable"]) == 0.0

    def _probe_switcher(self, probe_result):
        """A switcher with the probe on, its store on a fake clock, and a
        urlopen fake answering every probe with ``probe_result``."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        set_setting(switcher.backup_dir, "usage.headerProbe", "true")
        clock = {"now": time.time()}
        switcher._usage_store.clock = lambda: clock["now"]
        urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            urls.append(req.full_url)
            if isinstance(probe_result, Exception):
                raise probe_result
            return probe_result

        return switcher, clock, urls, fake_urlopen

    @staticmethod
    def _probe_429(headers: dict):
        import email.message
        hdrs = email.message.Message()
        for key, value in headers.items():
            hdrs[key] = value
        return urllib.error.HTTPError(
            oauth.USAGE_PROBE_URL, 429, "Too Many", hdrs=hdrs, fp=None,
        )

    def test_bare_429_is_a_failure_not_an_exhausted_reading(self, temp_home: Path):
        switcher, clock, urls, fake = self._probe_switcher(
            self._probe_429({"Retry-After": "30"})
        )
        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.urllib.request.urlopen", side_effect=fake):
            entry = switcher._collect_usage_entries([self._info()])["3"]
        assert urls == [oauth.USAGE_PROBE_URL]
        assert entry.last_good is None
        assert entry.last_error == "http-429"
        assert entry.backoff_until >= clock["now"] + 30
        # Unknown, not at its limit: nothing for an at-limit switch to read.
        assert oauth.account_headroom(entry.decision_value()) is None

    @pytest.mark.parametrize("fetch", [None, {"3"}])
    def test_no_probe_before_a_rejection_retry_deadline(
        self, temp_home: Path, fetch
    ):
        """A confirmed rejection with Retry-After: 3600 blocks every collect,
        plan-respecting or not, until the deadline passes."""
        now = int(time.time())
        rejected = self._probe_429({
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-5h-utilization": "0.2",
            "anthropic-ratelimit-unified-5h-reset": str(now + 3600),
            "anthropic-ratelimit-unified-7d-utilization": "0.3",
            "anthropic-ratelimit-unified-7d-reset": str(now + 86400),
            "Retry-After": "3600",
        })
        switcher, clock, urls, fake = self._probe_switcher(rejected)
        start = clock["now"]
        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.urllib.request.urlopen", side_effect=fake):
            first = switcher._collect_usage_entries([self._info()], fetch)["3"]
            assert urls == [oauth.USAGE_PROBE_URL]
            assert first.last_good["rejected"]["retry_after_s"] == 3600.0
            assert first.backoff_until == start + 3600
            for elapsed in (601, 1800, 3599):
                clock["now"] = start + elapsed
                switcher._collect_usage_entries([self._info()], fetch)
            assert len(urls) == 1
            clock["now"] = start + 3601
            switcher._collect_usage_entries([self._info()], fetch)
        assert len(urls) == 2

    def test_probe_off_sends_no_request_and_says_why(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        with patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.urllib.request.urlopen") as urlopen:
            entry = switcher._collect_usage_entries([self._info()])["3"]
        urlopen.assert_not_called()
        assert entry.last_good is None
        assert entry.last_error == "setup-token"
        lines = _usage_entry_lines(entry)
        assert "usage.headerProbe true" in lines[0]

    def test_partial_and_rejected_readings_stay_visible(self):
        partial = {"five_hour": {"pct": 5.0}, "source": oauth.USAGE_SOURCE_HEADERS}
        assert _format_usage_lines(partial) == ["5h:   5%"]
        rejected = {
            "five_hour": {"pct": 34.0},
            "seven_day": {"pct": 60.0},
            "rejected": {"retry_after_s": None, "resets_at": None},
            "source": oauth.USAGE_SOURCE_HEADERS,
        }
        assert _format_usage_lines(rejected)[-1] == "probe: rejected"


class TestFetchAccountUsageFromAnotherProfile:
    """From a session shell the active slot is resolved through
    ``CLAUDE_CONFIG_DIR``, so the default login's slot is polled as an idle
    one. Its token family still belongs to the default profile's claude."""

    def _switcher_in_session_shell(self, monkeypatch) -> ClaudeAccountSwitcher:
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        profile = switcher.backup_dir / "sessions" / "2-account2_example.com"
        profile.mkdir(parents=True)
        (profile / ".claude.json").write_text(json.dumps(
            {"oauthAccount": {"emailAddress": "account2@example.com"}}
        ))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
        return switcher

    def test_default_login_is_not_refreshed(
        self, temp_home: Path, mock_claude_config: Path, monkeypatch
    ):
        """Consuming the backup's grant would leave the default store on the
        consumed generation and log the default profile's claude out."""
        switcher = self._switcher_in_session_shell(monkeypatch)
        expired = _oauth_creds("sk-default", -3600)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            record = switcher._fetch_account_usage(
                (1, "test@example.com", "", "", False, expired, "")
            )

        refresh.assert_not_called()
        mock_fetch.assert_not_called()
        assert record.sentinel == USAGE_TOKEN_EXPIRED

    def test_a_slot_nobody_is_logged_into_still_refreshes(
        self, temp_home: Path, mock_claude_config: Path, monkeypatch
    ):
        switcher = self._switcher_in_session_shell(monkeypatch)
        expired = _oauth_creds("sk-idle", -3600)

        with patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            record = switcher._fetch_account_usage(
                (3, "idle@example.com", "", "", False, expired, "")
            )

        assert record.usage == {"five_hour": {"pct": 5}}
        assert mock_fetch.call_args.kwargs["refresh_via"] == switcher.consume_backup_grant


class TestAdoptSessionCredential:
    """An exited session's profile holds the slot's newest generation; the
    backup only learns about it through adoption."""

    EMAIL = "test@example.com"

    def _switcher(self, backup: str) -> ClaudeAccountSwitcher:
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_account_credentials("2", self.EMAIL, backup)
        return switcher

    def _seed_profile(
        self, switcher, creds: str, email: str = EMAIL, org: str = "org-uuid"
    ) -> Path:
        session_dir = switcher._session_dir("2", self.EMAIL)
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / ".credentials.json").write_text(creds)
        (session_dir / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "organizationUuid": org}
        }))
        return session_dir

    def test_quiescent_profile_ahead_is_adopted(self, temp_home: Path):
        backup = _oauth_creds("sk-backup", -3600)
        profile = _oauth_creds("sk-session", 7200)
        switcher = self._switcher(backup)
        session_dir = self._seed_profile(switcher, profile)

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is True
        assert switcher.read_account_credentials("2", self.EMAIL) == profile
        # The profile is the source of that generation, not a stale seed.
        assert (session_dir / ".credentials.json").read_text() == profile

    def test_live_profile_is_not_adopted(self, temp_home: Path):
        backup = _oauth_creds("sk-backup", -3600)
        profile = _oauth_creds("sk-session", 7200)
        switcher = self._switcher(backup)
        session_dir = self._seed_profile(switcher, profile)
        records = session_dir / "sessions"
        records.mkdir()
        (records / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid()}))

        # None, not False: a live claude owns the family, so the profile's
        # credential is still the one to read -- nothing is decided about it.
        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is None
        assert switcher.read_account_credentials("2", self.EMAIL) == backup

    def test_stale_marked_profile_is_not_adopted(self, temp_home: Path):
        """The backup moved under this profile while it was live; cswap has
        already decided the profile re-bootstraps, and the marker stays."""
        backup = _oauth_creds("sk-backup", -3600)
        profile = _oauth_creds("sk-session", 7200)
        switcher = self._switcher(backup)
        session_dir = self._seed_profile(switcher, profile)
        mark_session_stale(session_dir)

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is False
        assert switcher.read_account_credentials("2", self.EMAIL) == backup

    def test_profile_behind_a_fresh_relogin_is_not_adopted(self, temp_home: Path):
        backup = _oauth_creds("sk-backup", 7200)
        profile = _oauth_creds("sk-session", -60)
        switcher = self._switcher(backup)
        self._seed_profile(switcher, profile)

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is False
        assert switcher.read_account_credentials("2", self.EMAIL) == backup

    def test_profile_on_the_backup_generation_is_not_adopted(self, temp_home: Path):
        creds = _oauth_creds("sk-same", 7200)
        switcher = self._switcher(creds)
        self._seed_profile(switcher, creds)

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is False

    def test_profile_logged_in_as_another_account_is_not_adopted(
        self, temp_home: Path
    ):
        backup = _oauth_creds("sk-backup", -3600)
        profile = _oauth_creds("sk-session", 7200)
        switcher = self._switcher(backup)
        self._seed_profile(switcher, profile, email="other@example.com")

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is False
        assert switcher.read_account_credentials("2", self.EMAIL) == backup

    def test_unreadable_session_record_is_undecidable(self, temp_home: Path):
        """A record we could not read is not "nobody there": a claude behind
        it may still own the family, so nothing is written or decided."""
        backup = _oauth_creds("sk-backup", -3600)
        profile = _oauth_creds("sk-session", 7200)
        switcher = self._switcher(backup)
        session_dir = self._seed_profile(switcher, profile)
        records = session_dir / "sessions"
        records.mkdir()
        (records / "9999.json").write_text("not json{{{", encoding="utf-8")

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is None
        assert switcher.read_account_credentials("2", self.EMAIL) == backup

    @pytest.mark.parametrize("broken", ["corrupt", "missing", "no-email"])
    def test_profile_with_an_unreadable_identity_is_not_adopted(
        self, temp_home: Path, broken: str
    ):
        """A WRITE needs the identity positively read. With ``.claude.json``
        broken, a profile that an in-session /login re-pointed at another
        account is indistinguishable from this slot's own newer generation,
        and adopting it would land a foreign credential in the backup."""
        backup = _oauth_creds("sk-backup", -3600)
        profile = _oauth_creds("sk-session", 7200)
        switcher = self._switcher(backup)
        session_dir = self._seed_profile(switcher, profile)
        identity = session_dir / ".claude.json"
        if broken == "corrupt":
            identity.write_text("not json{{{")
        elif broken == "missing":
            identity.unlink()
        else:
            identity.write_text(json.dumps({"oauthAccount": {}}))

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is None
        assert switcher.read_account_credentials("2", self.EMAIL) == backup

    def test_same_generation_with_an_unreadable_identity_is_not_ahead(
        self, temp_home: Path
    ):
        """The control for the ordering: a profile on the backup's own
        generation is the slot's by construction, so it answers False (the
        backup is the truth and may be refreshed) even with its identity
        gone -- None there would freeze the slot on a read-only fetch of an
        expired credential."""
        creds = _oauth_creds("sk-same", 7200)
        switcher = self._switcher(creds)
        session_dir = self._seed_profile(switcher, creds)
        (session_dir / ".claude.json").unlink()

        assert switcher._adopt_session_credential("2", self.EMAIL, "org-uuid") is False


class TestLiveSessionGuardOnAnUnreadableRecord:
    """A session record we could not READ must not answer "nobody there".

    ``list_sessions`` skips an unparseable record, which is right for a SCAN:
    one bad file must not kill a listing. ``_ensure_no_live_session`` is a
    GUARD on the same data, and it gates destruction — ``_bootstrap`` deletes
    the profile's Keychain entry and overwrites ``.credentials.json``, and
    ``remove_account`` deletes the slot. A shorter list reads there as "no
    live claude", so one unreadable record opens that gate underneath a
    running instance.

    Every other test of this guard patches ``_live_session_pids``, so none of
    them exercises the read that produces the collapse.
    """

    def _sessions_dir(self, switcher) -> Path:
        d = switcher._session_dir("2", "test@example.com") / "sessions"
        d.mkdir(parents=True)
        return d

    def test_unreadable_record_refuses_like_a_live_one(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        d = self._sessions_dir(switcher)
        (d / "9999.json").write_text("not json{{{", encoding="utf-8")

        with pytest.raises(SessionError, match="could not be read"):
            switcher._ensure_no_live_session("2", "test@example.com", "the operation")

    def test_readable_and_empty_still_permits(self, temp_home: Path):
        """The control. Without it the test above passes on a guard that
        refuses unconditionally, which is not the contract."""
        switcher = ClaudeAccountSwitcher()
        self._sessions_dir(switcher)

        switcher._ensure_no_live_session("2", "test@example.com", "the operation")


class TestOrgTagShown:
    @pytest.mark.parametrize(
        "mode, email, shown",
        [
            ("on", "solo@x.com", True),
            ("off", "dup@x.com", False),
            ("auto", "dup@x.com", True),
            ("auto", "solo@x.com", False),
        ],
    )
    def test_modes(self, mode, email, shown):
        from claude_swap.models import org_tag_shown

        emails = ["dup@x.com", "dup@x.com", "solo@x.com"]
        assert org_tag_shown(mode, email, emails) is shown


def _iso_ahead(**delta) -> str:
    """A reset time still ahead of the clock, as the usage API writes one."""
    ahead = datetime.now(timezone.utc) + timedelta(**delta)
    return ahead.isoformat(timespec="seconds").replace("+00:00", "Z")


class TestListAccountsUsage:
    """Test list_accounts shows usage info."""

    def test_list_shows_usage(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        usage_response = {
            "five_hour": {"utilization": 10.0, "resets_at": _iso_ahead(hours=3)},
            "seven_day": {"utilization": 50.0, "resets_at": _iso_ahead(days=3)},
        }
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(usage_response).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=active_creds), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response):
            switcher.list_accounts()

        output = capsys.readouterr().out
        assert "test@example.com (active)" in output
        assert "account2@example.com" in output
        assert "├ 5h:" in output
        assert "└ 7d:" in output
        assert "10%" in output
        assert "50%" in output

    @pytest.mark.parametrize(
        "mode, tagged",
        [
            ("auto", {"orgA", "orgB"}),
            ("on", {"orgA", "orgB", "solo"}),
            ("off", set()),
        ],
    )
    def test_list_org_tag_follows_ui_org_tag(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict,
        capsys, mode, tagged,
    ):
        """Two accounts share an email and one does not: ``auto`` tags the pair only."""
        for num, email, org in (
            ("1", "dup@example.com", "orgA"),
            ("2", "dup@example.com", "orgB"),
            ("3", "solo@example.com", "solo"),
        ):
            sample_sequence_data["accounts"][num] = {
                "email": email, "uuid": f"uuid-{num}", "added": "2024-01-01T00:00:00Z",
                "organizationUuid": f"org-{num}", "organizationName": org,
            }
        sample_sequence_data["sequence"] = [1, 2, 3]
        creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-x"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        settings_path(switcher.backup_dir).write_text(json.dumps({"ui": {"orgTag": mode}}))

        with patch.object(switcher, "_read_credentials", return_value=creds), \
             patch.object(switcher, "_read_account_credentials", return_value=creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            switcher.list_accounts()

        output = capsys.readouterr().out
        assert {o for o in ("orgA", "orgB", "solo") if f"[{o}]" in output} == tagged
        # A hidden tag leaves no stray space behind.
        assert ("  3: solo@example.com\n" in output) is (mode != "on")

    def test_list_shows_alias_before_email(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """An aliased account renders 'alias (email)', leading with the alias
        — the whole point is not having to read full addresses to tell
        similar-looking accounts apart."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        sample_sequence_data["accounts"]["1"]["alias"] = "dev"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=active_creds), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            switcher.list_accounts()

        output = capsys.readouterr().out
        assert "  1: dev (test@example.com) (active)" in output
        # unaliased account keeps rendering plain email, no spurious parens
        assert "  2: account2@example.com" in output
        assert "(account2@example.com)" not in output

    def test_list_shows_usage_null_reset(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """When five_hour.resets_at is null and seven_day is at 100%, display both correctly."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        usage_response = {
            "five_hour": {"utilization": 0.0, "resets_at": None},
            "seven_day": {"utilization": 100.0, "resets_at": _iso_ahead(days=3)},
        }
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(usage_response).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=active_creds), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response):
            switcher.list_accounts()

        output = capsys.readouterr().out
        assert "5h:   0%" in output
        assert "7d: 100%" in output
        assert "usage unavailable" not in output

    def test_list_no_credentials(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=""), \
             patch.object(switcher, "_read_account_credentials", return_value=""):
            switcher.list_accounts()

        output = capsys.readouterr().out
        assert "no credentials" in output

    def test_list_never_writes_live_while_claude_code_running(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """While Claude Code owns the active account, list never writes live creds.

        Refreshing the live credential in parallel would race with Claude Code's own
        refresh (which coordinates via a ~/.claude/ lockfile cswap doesn't honor) and
        could trip refresh-token reuse detection. The active row stays hands-off
        (is_active=True) whenever an owner is detected; only inactive backups refresh.
        """
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-backup", "refreshToken": "rt-orig"},
        })
        refreshed_creds = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new"},
        })

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        def mock_fetch(account_num, email, credentials, is_active,
                       persist_credentials=None, refresh_via=None, **kwargs):
            # Simulate a refresh on the inactive account only — through the
            # consume gate (the persist seam was replaced by refresh_via).
            if not is_active and refresh_via is not None:
                refresh_via(account_num, email, credentials)
            return oauth.UsageOutcome(None)

        def mock_gate(account_num, email, snapshot):
            switcher._write_account_credentials(
                account_num, email, refreshed_creds
            )
            return oauth.RefreshOutcome(refreshed_creds, None)

        with patch.object(switcher, "_read_credentials", return_value=active_creds), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch.object(switcher, "consume_backup_grant", side_effect=mock_gate), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", side_effect=mock_fetch):
            switcher.list_accounts()

        # Live creds must never be written while Claude Code is running.
        write_live.assert_not_called()
        # Backup was written for the inactive account (2) only.
        write_backup.assert_called_once_with("2", "account2@example.com", refreshed_creds)

    def test_list_shows_token_status_when_requested(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=active_creds), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)), \
             patch("claude_swap.session.read_session_credentials", return_value=None), \
             patch("claude_swap.oauth.build_token_status", return_value="oauth: fresh, refresh token yes"):
            switcher.list_accounts(show_token_status=True)

        output = capsys.readouterr().out
        assert "active profile: fresh, refresh token yes" in output
        assert "stored backup: fresh, refresh token yes" in output

    def test_token_status_lines_for_active_account_use_active_profile(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()

        with patch("claude_swap.oauth.build_token_status", return_value="oauth: fresh, refresh token yes") as build:
            lines = switcher._token_status_lines(
                (1, "active@example.com", "", "", True, "active-creds", "")
            )

        assert lines == ["active profile: fresh, refresh token yes"]
        build.assert_called_once_with("active-creds")

    def test_token_status_lines_preserve_api_key_silence(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()

        with patch("claude_swap.session.read_session_credentials") as read_session, \
             patch("claude_swap.oauth.build_token_status") as build:
            lines = switcher._token_status_lines(
                (2, "key@example.com", "", "", False, "sk-ant-api03-test", "")
            )

        assert lines == []
        read_session.assert_not_called()
        build.assert_not_called()

    def test_token_status_lines_prefer_matching_session_profile_then_backup(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()

        def build_status(credentials: str) -> str | None:
            return {
                "session-creds": "oauth: fresh, refresh token yes",
                "backup-creds": "oauth: expired, refresh token yes",
            }.get(credentials)

        with patch("claude_swap.session.read_session_credentials", return_value="session-creds") as read_session, \
             patch("claude_swap.session.session_identity_drifted", return_value=False) as drifted, \
             patch("claude_swap.oauth.build_token_status", side_effect=build_status) as build:
            lines = switcher._token_status_lines(
                (2, "inactive@example.com", "", "org-2", False, "backup-creds", "")
            )

        assert lines == [
            "session profile: fresh, refresh token yes",
            "stored backup: expired, refresh token yes",
        ]
        read_session.assert_called_once()
        drifted.assert_called_once()
        assert build.call_args_list == [call("session-creds"), call("backup-creds")]

    def test_token_status_lines_ignore_drifted_session_profile(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()

        with patch("claude_swap.session.read_session_credentials", return_value="session-creds") as read_session, \
             patch("claude_swap.session.session_identity_drifted", return_value=True) as drifted, \
             patch(
                 "claude_swap.oauth.build_token_status",
                 return_value="oauth: expired, refresh token yes",
             ) as build:
            lines = switcher._token_status_lines(
                (2, "inactive@example.com", "", "org-2", False, "backup-creds", "")
            )

        assert lines == [
            "session profile: ignored (different account)",
            "stored backup: expired, refresh token yes",
        ]
        read_session.assert_called_once()
        drifted.assert_called_once()
        build.assert_called_once_with("backup-creds")

    def test_token_status_lines_without_session_show_only_backup(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()

        with patch("claude_swap.session.read_session_credentials", return_value=None) as read_session, \
             patch("claude_swap.session.session_identity_drifted") as drifted, \
             patch(
                 "claude_swap.oauth.build_token_status",
                 return_value="oauth: fresh, refresh token yes",
             ) as build:
            lines = switcher._token_status_lines(
                (2, "inactive@example.com", "", "org-2", False, "backup-creds", "")
            )

        assert lines == ["stored backup: fresh, refresh token yes"]
        read_session.assert_called_once()
        drifted.assert_not_called()
        build.assert_called_once_with("backup-creds")

    def test_token_status_lines_are_read_only(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()

        with patch("claude_swap.session.read_session_credentials", return_value="session-creds"), \
             patch("claude_swap.session.session_identity_drifted", return_value=False), \
             patch(
                 "claude_swap.oauth.build_token_status",
                 side_effect=["oauth: fresh, refresh token yes", "oauth: expired, refresh token yes"],
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as fetch, \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup:
            switcher._token_status_lines(
                (2, "inactive@example.com", "", "org-2", False, "backup-creds", "")
            )

        refresh.assert_not_called()
        fetch.assert_not_called()
        write_live.assert_not_called()
        write_backup.assert_not_called()

    def test_list_uses_cached_usage(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """When fresh store entries exist, list_accounts skips API calls."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        # Pre-populate the store with fresh usage data for both accounts
        UsageStore(switcher.backup_dir / "cache").record(
            {
                "1": FetchRecord(usage={
                    "five_hour": {"pct": 25, "clock": "Jan 1 03:00", "countdown": "1h"},
                    "seven_day": {"pct": 60, "clock": "Jan 2 03:00", "countdown": "2d"},
                }),
                "2": FetchRecord(usage={
                    "five_hour": {"pct": 80, "clock": "Jan 1 04:00", "countdown": "30m"},
                    "seven_day": {"pct": 90, "clock": "Jan 3 03:00", "countdown": "3d"},
                }),
            },
            {"1": ("test@example.com", ""), "2": ("account2@example.com", "")},
        )

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            switcher.list_accounts()

        # API should NOT have been called — data came from the store
        mock_fetch.assert_not_called()
        output = capsys.readouterr().out
        assert "25%" in output
        assert "80%" in output

    def test_list_refetches_stale_entries(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """Entries older than the serve TTL are refetched, not served."""
        import time as time_mod

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        # Store has a 400s-old entry for account "1" (past SERVE_TTL_S) and
        # nothing for "2" — both must be fetched live.
        backdated = UsageStore(
            switcher.backup_dir / "cache", clock=lambda: time_mod.time() - 400
        )
        backdated.record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 25}})},
            {"1": ("test@example.com", "")},
        )

        usage_result = {
            "five_hour": {"pct": 10, "clock": "Jan 1 03:00", "countdown": "0m"},
            "seven_day": {"pct": 50, "clock": "Jan 2 03:00", "countdown": "0m"},
        }

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)) as mock_fetch:
            switcher.list_accounts()

        assert mock_fetch.call_count == 2
        output = capsys.readouterr().out
        # Should show live data (10%), not the stale 25%
        assert "10%" in output
        assert "25%" not in output

    def test_on_demand_pass_persists_poll_plans(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """Every collector — not just auto — writes the adapted cadence, so
        all surfaces inherit one plan."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        usage_result = {
            "five_hour": {"pct": 10, "clock": "Jan 1 03:00", "countdown": "0m"},
            "seven_day": {"pct": 50, "clock": "Jan 2 03:00", "countdown": "0m"},
        }
        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)):
            switcher.list_accounts()
        capsys.readouterr()

        entries = switcher._usage_store.entries(
            {"1": ("test@example.com", ""), "2": ("account2@example.com", "")}
        )
        for num in ("1", "2"):
            assert entries[num].next_poll_at is not None
            assert entries[num].poll_interval_s is not None

    def test_on_demand_pass_respects_poll_plans(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """A stale entry whose ``nextPollAt`` is in the future is served, not
        refetched — on-demand callers cannot out-poll the planned cadence."""
        import time as time_mod

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        ident1 = {"1": ("test@example.com", "")}
        backdated = UsageStore(
            switcher.backup_dir / "cache", clock=lambda: time_mod.time() - 400
        )
        backdated.record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 25}})}, ident1
        )
        switcher._usage_store.set_poll_plan(
            {"1": (time_mod.time() + 600.0, 600.0)}, ident1
        )

        usage_result = {
            "five_hour": {"pct": 10, "clock": "Jan 1 03:00", "countdown": "0m"},
            "seven_day": {"pct": 50, "clock": "Jan 2 03:00", "countdown": "0m"},
        }
        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)) as mock_fetch:
            switcher.list_accounts()

        # Only account "2" (no stored row, no plan) was fetch-eligible.
        assert mock_fetch.call_count == 1
        output = capsys.readouterr().out
        assert "25%" in output  # account 1 served from the store

    def test_on_demand_pass_repairs_reset_parked_exhausted_plan(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """An exhausted plan from an older release must not suppress polling
        until a distant reset or let decision-grade status age unavailable."""
        import time as time_mod

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        ident1 = {"1": ("test@example.com", "")}
        backdated = UsageStore(
            switcher.backup_dir / "cache", clock=lambda: time_mod.time() - 400
        )
        exhausted = {
            "five_hour": {"pct": 25},
            "seven_day": {"pct": 100, "resets_at": "2099-01-01T00:00:00Z"},
        }
        backdated.record({"1": FetchRecord(usage=exhausted)}, ident1)
        switcher._usage_store.set_poll_plan(
            {"1": (time_mod.time() + 86_400.0, 300.0)}, ident1
        )

        refreshed = {
            "five_hour": {"pct": 5},
            "seven_day": {"pct": 10},
        }
        with patch.object(
            switcher,
            "_read_active_credentials",
            return_value=ActiveCredentials(active_creds, False),
        ), patch.object(
            switcher, "_read_account_credentials", return_value=backup_creds
        ), patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=oauth.UsageOutcome(refreshed),
        ) as mock_fetch:
            switcher.list_accounts()

        assert mock_fetch.call_count == 2  # repaired account 1 plus empty account 2
        output = capsys.readouterr().out
        assert "10%" in output
        entry = switcher._usage_store.entries(ident1)["1"]
        assert entry.next_poll_at is not None
        assert entry.next_poll_at < time_mod.time() + 86_400.0

    def test_replan_new_active_pulls_candidate_plan_to_floor(
        self, temp_home: Path, mock_claude_config: Path
    ):
        """A plan learned while the account idled as a candidate (up to 600s)
        must not gate it once it becomes active."""
        import time as time_mod

        from claude_swap import poll_policy

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        ident = {"1": ("a@x.com", "")}
        store = switcher._usage_store
        store.record({"1": FetchRecord(usage={"five_hour": {"pct": 10}})}, ident)
        store.set_poll_plan({"1": (time_mod.time() + 600.0, 600.0)}, ident)

        switcher._replan_new_active("1", "a@x.com", "")
        entry = store.entries(ident)["1"]
        assert entry.poll_interval_s == poll_policy.MIN_INTERVAL_S
        assert entry.next_poll_at <= time_mod.time() + poll_policy.MIN_INTERVAL_S + 1

        # An already-eager plan (urgent cadence) is never pushed later.
        store.set_poll_plan({"1": (time_mod.time() + 60.0, 60.0)}, ident)
        switcher._replan_new_active("1", "a@x.com", "")
        entry = store.entries(ident)["1"]
        assert entry.poll_interval_s == 60.0

        # A never-measured account gets no plan — a plan without a
        # measurement would block on-demand callers from the first fetch.
        ident2 = {"2": ("b@x.com", "")}
        switcher._replan_new_active("2", "b@x.com", "")
        assert store.entries(ident2)["2"].next_poll_at is None

        # An already-old measurement comes due immediately, not 180s from now.
        old_store = UsageStore(
            switcher.backup_dir / "cache", clock=lambda: time_mod.time() - 400
        )
        old_store.record(
            {"2": FetchRecord(usage={"five_hour": {"pct": 10}})}, ident2
        )
        store.set_poll_plan({"2": (time_mod.time() + 600.0, 600.0)}, ident2)
        switcher._replan_new_active("2", "b@x.com", "")
        entry = store.entries(ident2)["2"]
        assert entry.next_poll_at <= time_mod.time() + 1

    def test_replan_new_active_failure_is_logged_not_raised(
        self, temp_home: Path, mock_claude_config: Path, caplog
    ):
        """The switch this rides on has already committed — a cache failure
        here must never surface as a switch failure."""
        import logging

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        ident = {"1": ("a@x.com", "")}
        switcher._usage_store.record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 10}})}, ident
        )
        with patch.object(
            switcher._usage_store, "set_poll_plan", side_effect=OSError("disk full")
        ), caplog.at_level(logging.WARNING, logger="claude-swap"):
            switcher._replan_new_active("1", "a@x.com", "")
        assert any(
            "switch itself succeeded" in r.getMessage() for r in caplog.records
        )

    def test_list_fetch_set_restricts_fetches(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """``fetch`` caps which accounts may be fetched (the TUI watch view's
        adaptive set); the default ``None`` keeps every stale account eligible
        (covered by test_list_refetches_stale_entries)."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        usage_result = {
            "five_hour": {"pct": 10, "clock": "Jan 1 03:00", "countdown": "0m"},
            "seven_day": {"pct": 50, "clock": "Jan 2 03:00", "countdown": "0m"},
        }

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)) as mock_fetch:
            switcher.list_accounts(fetch=set())
        # Both accounts are stale (nothing stored) yet nobody may be fetched.
        mock_fetch.assert_not_called()

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(usage_result)) as mock_fetch:
            switcher.list_accounts(fetch={"2"})
        # Only the allowed slot is fetched.
        assert mock_fetch.call_count == 1
        assert mock_fetch.call_args.args[0] == "2"


class TestUsageFetchStamps:
    def test_stamps_reflect_store_without_fetching(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        assert switcher.usage_fetch_stamps() == {"1": None, "2": None}

        UsageStore(switcher.backup_dir / "cache").record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 25}})},
            {"1": ("account1@example.com", "")},
        )
        stamps = switcher.usage_fetch_stamps()
        assert stamps["1"] is not None
        assert stamps["2"] is None


@pytest.fixture
def locked_reads_follow_the_stand_in():
    """Under its locks the active refresh reads the live store twice, before
    the request and before the live write, and asks how each read went
    (``_read_active_credentials``). The tests that use this stand in for the
    store through ``_read_credentials``; here both reads answer from that
    stand-in, as reads with nothing wrong. A test about a read that went
    wrong patches ``_read_active_credentials`` on its own switcher."""

    real = CredentialStore._read_active_credentials

    def read(switcher):
        return ActiveCredentials(switcher._read_credentials(), False)

    def from_store(switcher):
        return real(switcher._store).value

    def store_read(store):
        return store._host._read_active_credentials()

    with patch.object(ClaudeAccountSwitcher, "_read_active_credentials", read), \
         patch.object(ClaudeAccountSwitcher, "_read_credentials", from_store), \
         patch.object(CredentialStore, "_read_active_credentials", store_read):
        yield


@pytest.mark.usefixtures("locked_reads_follow_the_stand_in")
class TestActiveAccountRefresh:
    """`_fetch_active_usage`: an expired active token is refreshed under
    Claude Code's own lock protocol — owner or no owner. CC 2.1.218 adopts an
    externally rotated credential (race-resolved re-read, 401 store recovery),
    so the locks make the rotation safe; what is never safe is discarding a
    consumed generation, so a successful grant persists unconditionally."""

    # Active credential with an already-expired access token (expiresAt in 1970).
    _EXPIRED = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-active",
            "refreshToken": "rt-orig",
            "expiresAt": 1000,
        }
    })
    _REFRESHED = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-new",
            "refreshToken": "rt-new",
            "expiresAt": 9999999999000,
        }
    })

    # What the profile oracle resolves for slot 1's own credential
    # (sequence uuid "uuid-1", no org).
    _PROFILE_SELF = {
        "uuid": "uuid-1", "email": "test@example.com", "organizationUuid": None
    }

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    def _refresh_ok(self, credentials, **kw):
        return oauth.RefreshOutcome(self._REFRESHED, None)

    @pytest.fixture(autouse=True)
    def _no_profile_probe(self):
        """The oracle-checked resync probes ``fetch_oauth_profile`` on any
        backup-lineage mismatch — unpatched, that is a real HTTP call.
        Default to "probe failed" (resync skipped); tests exercising the
        oracle install their own patch inside this one's scope."""
        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=None
        ):
            yield

    def test_expired_refreshes_under_locks_and_persists_both_stores(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Expired + attributable → refresh under CC's locks, persist to live
        + backup, then fetch usage with the rotated token."""
        from claude_swap.claude_locks import credentials_lock_dir, oauth_refresh_lock_dir

        switcher = self._switcher(sample_sequence_data)
        usage_result = {"five_hour": {"pct": 10}}
        locks_held_during_post = {}

        def mock_refresh(credentials, **kw):
            from claude_swap.claude_locks import config_lock_dir
            locks_held_during_post["primary"] = oauth_refresh_lock_dir().is_dir()
            locks_held_during_post["legacy"] = credentials_lock_dir().is_dir()
            # CC holds only the CREDENTIAL locks across its POST; the config
            # lock guards a local RMW with a ~10s retry budget on CC's side —
            # holding it through a slow POST could exhaust a concurrent CC
            # config save's retries.
            locks_held_during_post["config"] = config_lock_dir().is_dir()
            return oauth.RefreshOutcome(self._REFRESHED, None)

        def mock_fetch(account_num, email, credentials, is_active, **_kw):
            from claude_swap.claude_locks import config_lock_dir
            assert is_active is True
            assert credentials == self._REFRESHED  # rotated token used for usage
            # All locks must be RELEASED before the usage fetch — only the
            # refresh exchange runs under them.
            assert not oauth_refresh_lock_dir().is_dir()
            assert not credentials_lock_dir().is_dir()
            assert not config_lock_dir().is_dir()
            return oauth.UsageOutcome(usage_result)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   side_effect=mock_fetch):
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.usage == usage_result
        assert result.sentinel is None
        # The token POST ran while both CREDENTIAL locks were held and the
        # config lock was NOT (it is narrowed to the persist step).
        assert locks_held_during_post == {
            "primary": True, "legacy": True, "config": False,
        }
        write_live.assert_called_once_with(self._REFRESHED)
        write_backup.assert_called_once_with("1", "test@example.com", self._REFRESHED)

    def test_a_grant_confirmed_foreign_is_not_posted(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        switcher = self._switcher(sample_sequence_data)
        switcher._probe_verdicts[switcher._lineage_key(
            "1", "test@example.com",
            oauth.credential_fingerprint(self._EXPIRED),
        )] = False
        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.open_no_redirect",
                   side_effect=OSError("no network")) as post:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )

        post.assert_not_called()
        assert result.error == "foreign-lineage"

    def test_an_unreadable_roster_confirms_nothing_foreign(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = self._switcher(sample_sequence_data)
        switcher._probe_verdicts[
            switcher._lineage_key("1", "test@example.com", "fp")
        ] = False
        assert switcher._confirmed_foreign("1", "test@example.com", "fp")
        with patch.object(
            switcher, "_lineage_key", side_effect=ConfigError("unreadable")
        ):
            assert not switcher._confirmed_foreign("1", "test@example.com", "fp")

    _SIGNED_IN = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-signed-in",
            "refreshToken": "rt-signed-in",
            "expiresAt": 9999999999000,
        }
    })

    def _refresh_while_the_store_changes(
        self, switcher, live_after, *, backup_write=None, second_read=None
    ):
        """Run the refresh with a live store that holds ``_EXPIRED`` until
        the request is out and ``live_after`` from then on. ``second_read``
        stands in for the read made before the live write and returns an
        ``ActiveCredentials``. Returns the result and the two write mocks."""
        store = {"live": self._EXPIRED, "requested": False}

        def refresh(credentials, **kw):
            store["live"], store["requested"] = live_after, True
            return oauth.RefreshOutcome(self._REFRESHED, None)

        def read():
            if store["requested"] and second_read is not None:
                return second_read()
            return ActiveCredentials(store["live"], False)

        with patch.object(
                 switcher, "_read_credentials", side_effect=lambda: store["live"]
             ), \
             patch.object(
                 switcher, "_read_active_credentials", side_effect=read
             ), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(
                 switcher, "_write_account_credentials", side_effect=backup_write
             ) as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refresh), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 10}})):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )
        return result, write_live, write_backup

    def test_sign_in_saved_during_the_request_is_not_overwritten(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Claude Code saves a sign-in without these locks. One that lands
        while the refresh request is out stays in the live store; the
        renewed login is kept in the slot's backup."""
        switcher = self._switcher(sample_sequence_data)
        result, write_live, write_backup = self._refresh_while_the_store_changes(
            switcher, self._SIGNED_IN
        )
        write_live.assert_not_called()
        write_backup.assert_called_once_with("1", "test@example.com", self._REFRESHED)
        assert result.usage == {"five_hour": {"pct": 10}}

    def test_mcp_sign_in_saved_during_the_request_is_kept(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """An MCP sign-in saved during the request changes the stored item,
        not the login in it: the login is renewed in place and the MCP entry
        stays."""
        switcher = self._switcher(sample_sequence_data)
        mcp = {"server": {"token": "t"}}
        with_mcp = json.dumps({**json.loads(self._EXPIRED), "mcpOAuth": mcp})
        _, write_live, _ = self._refresh_while_the_store_changes(switcher, with_mcp)
        write_live.assert_called_once()
        assert json.loads(write_live.call_args.args[0]) == {
            **json.loads(self._REFRESHED), "mcpOAuth": mcp,
        }

    def test_second_read_and_write_share_one_hold_of_the_config_lock(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A wait for the config lock between the two would be time in which
        a sign-in can land unseen."""
        from claude_swap.claude_locks import config_lock_dir

        switcher = self._switcher(sample_sequence_data)
        held = []

        def second_read():
            held.append(config_lock_dir().is_dir())
            return ActiveCredentials(self._EXPIRED, False)

        _, write_live, _ = self._refresh_while_the_store_changes(
            switcher, self._EXPIRED, second_read=second_read
        )
        assert held == [True]
        write_live.assert_called_once_with(self._REFRESHED)

    def test_successor_without_a_backup_copy_is_written_over_a_new_sign_in(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The grant is consumed and the backup write failed, so the live
        store is the only place left for the successor."""
        switcher = self._switcher(sample_sequence_data)
        _, write_live, _ = self._refresh_while_the_store_changes(
            switcher, self._SIGNED_IN, backup_write=OSError("disk full")
        )
        write_live.assert_called_once_with(self._REFRESHED)

    @pytest.mark.parametrize(
        "failure",
        ["read-error", "raises", "keychain-unreadable", "fallback-file-answered"],
    )
    def test_store_that_cannot_be_read_again_is_left_alone(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, failure: str,
    ):
        """The store may hold a login this pass cannot see. The successor is
        in the backup, and the pass reports the live token as still expired;
        the next one restores it
        (``test_stranded_live_store_is_restored_from_the_backup``).

        In the last case the Keychain read failed and the fallback file
        answered with the login that was renewed: what the file holds says
        nothing about what the Keychain holds."""
        switcher = self._switcher(sample_sequence_data)

        def second_read():
            if failure == "raises":
                raise OSError("keychain")
            return {
                "read-error": ActiveCredentials(None, False),
                "keychain-unreadable": ActiveCredentials("", True, True),
                "fallback-file-answered": ActiveCredentials(
                    self._EXPIRED, False, True
                ),
            }[failure]

        result, write_live, write_backup = self._refresh_while_the_store_changes(
            switcher, self._SIGNED_IN, second_read=second_read
        )
        write_live.assert_not_called()
        write_backup.assert_called_once_with("1", "test@example.com", self._REFRESHED)
        assert result.sentinel == USAGE_TOKEN_EXPIRED

    @pytest.mark.parametrize(
        "failure", ["read-error", "keychain-unreadable", "fallback-file-answered"]
    )
    def test_first_locked_read_that_did_not_see_the_store_consumes_nothing(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, failure: str,
    ):
        """In the last case the Keychain read failed and the fallback file
        answered with an expired login that matches the slot's backup. Both
        can be the predecessor of what the Keychain holds, so its refresh
        token is not sent."""
        from claude_swap.json_output import USAGE_KEYCHAIN_UNAVAILABLE

        switcher = self._switcher(sample_sequence_data)
        first_read, sentinel = {
            "read-error": (ActiveCredentials(None, False), USAGE_TOKEN_EXPIRED),
            "keychain-unreadable": (
                ActiveCredentials("", True, True), USAGE_KEYCHAIN_UNAVAILABLE,
            ),
            "fallback-file-answered": (
                ActiveCredentials(self._EXPIRED, False, True),
                USAGE_KEYCHAIN_UNAVAILABLE,
            ),
        }[failure]

        with patch.object(
                 switcher, "_read_active_credentials", return_value=first_read
             ), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as refresh:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )

        refresh.assert_not_called()
        write_live.assert_not_called()
        write_backup.assert_not_called()
        assert result.sentinel == sentinel

    def test_the_active_refresh_keeps_its_short_wait(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """This POST runs under the locks a `cswap switch` waits 10 s for, so
        it does not take the gate's longer wait."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._REFRESHED, None)) as post, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 10}})):
            switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert post.call_args.kwargs["timeout_s"] == 6.0

    def test_the_active_refresh_names_the_slot_it_posts_for(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "transient")) as post:
            switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert post.call_args.kwargs["slot"] == "1"

    @pytest.mark.parametrize(
        "failure, expected",
        [
            (urllib.error.URLError(ConnectionRefusedError()), "network"),
            (urllib.error.URLError(socket.gaierror()), "network"),
            (urllib.error.URLError(TimeoutError()), "refresh-failed"),
            (TimeoutError(), "refresh-failed"),
        ],
    )
    def test_the_active_refresh_keeps_a_never_sent_failure_as_network(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, failure, expected,
    ):
        """A POST that never left the machine says the network is down, not
        that the token is dead; a failure that may have reached the server
        stays the generic refresh failure."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.urllib.request.urlopen", side_effect=failure):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )

        assert result.error == expected

    @pytest.mark.parametrize(
        "outcome, ending",
        [
            ("refreshed", "saved its successor ({new})."),
            ("transient", "ended without a successor (transient)."),
        ],
    )
    def test_the_active_refresh_is_bracketed_in_the_log(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, caplog, outcome, ending,
    ):
        """The active account's refresh writes the same pair of lines as the
        gate's: one before the POST, one for how it ended."""
        import logging

        switcher = self._switcher(sample_sequence_data)
        result = (
            oauth.RefreshOutcome(self._REFRESHED, None)
            if outcome == "refreshed"
            else oauth.RefreshOutcome(None, "transient")
        )

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=result), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 10}})), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        old = oauth.credential_fingerprint(self._EXPIRED)[:19]
        new = oauth.credential_fingerprint(self._REFRESHED)[:19]
        lines = [
            r.getMessage() for r in caplog.records
            if r.getMessage().startswith("Refresh ")
        ]
        assert lines == [
            f"Refresh starting for account 1 ({old}).",
            "Refresh for account 1 " + ending.format(new=new),
        ]

    def test_owner_present_no_longer_blocks_the_refresh(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A running Claude Code does not veto the refresh — the locks
        serialize against it and it adopts the rotation (race_resolved)."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_live_session_pids", return_value=[4242]), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})):
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel is None
        write_live.assert_called_once_with(self._REFRESHED)

    def test_lock_reread_adopts_a_fresher_live_credential(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """If the under-lock re-read finds a non-expired credential (CC beat us
        to the refresh), adopt it — no token POST, no generation consumed."""
        switcher = self._switcher(sample_sequence_data)
        cc_rotated = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-cc",
                "refreshToken": "rt-cc",
                "expiresAt": 9999999999000,
            }
        })

        def mock_fetch(account_num, email, credentials, is_active, **_kw):
            assert credentials == cc_rotated
            return oauth.UsageOutcome({"five_hour": {"pct": 7}})

        with patch.object(switcher, "_read_credentials", return_value=cc_rotated), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   side_effect=mock_fetch):
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel is None
        mock_refresh.assert_not_called()   # adopted, not consumed
        write_live.assert_not_called()     # nothing to persist

    def test_lock_reread_never_adopts_a_wiped_live_credential(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A CC ``invalid_grant`` wipe (tokens emptied, metadata kept) can land
        between the pre-lock read and the under-lock re-read. A wiped blob
        with a future ``expiresAt`` must not take the adopt branch — resyncing
        it would copy the empty tokens over the slot's backup. It is also not
        ours to consume (fingerprint can't match the backup) → defer."""
        switcher = self._switcher(sample_sequence_data)
        wiped_future = json.dumps({
            "claudeAiOauth": {
                "accessToken": "",
                "refreshToken": "",
                "expiresAt": 9999999999000,
            }
        })

        with patch.object(switcher, "_read_credentials", return_value=wiped_future), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()   # nothing consumed
        write_backup.assert_not_called()   # the wipe never reaches the backup
        mock_fetch.assert_not_called()

    def test_non_oauth_live_with_moved_identity_is_never_clobbered(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A switch to an API-key account landing between the pre-lock check
        and lock acquisition leaves a non-OAuth live blob (live_oauth None) —
        the identity guard must still run, or the consume path would POST our
        grant and clobber the other account's live store."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(
                 switcher, "_read_credentials",
                 return_value="sk-ant-api03-somekey",
             ), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(
                 switcher, "_get_current_account",
                 return_value=("console-api@token.local", ""),
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        write_live.assert_not_called()
        mock_fetch.assert_not_called()

    def test_empty_live_with_matching_identity_still_recovers(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """An empty live store whose config identity is still ours (CC fully
        cleared the credential) is the recovery case: consume the backup's
        grant and restore the live store."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=""), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})):
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel is None
        write_live.assert_called_once_with(self._REFRESHED)

    def test_a_held_consume_lock_defers_the_active_refresh(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The active path may POST the slot's BACKUP grant, so it owes the
        consume lock.

        refresh_input becomes `backup` when the live bytes moved or were
        cleared, which makes this a second backup-token POST outside
        consume_backup_grant. Measured before the fix: with .consume-N.lock
        held by another process, this path still POSTed the shared grant —
        one of the two POSTs wins, the loser gets invalid_grant, and the
        strike lands on a live account.
        """
        from claude_swap.locking import FileLock

        switcher = self._switcher(sample_sequence_data)
        holder = FileLock(switcher.credentials_dir / ".consume-1.lock")
        assert holder.acquire(), "could not seed the contended lock"
        started = time.monotonic()
        try:
            with patch.object(
                switcher, "_read_credentials", return_value=self._EXPIRED
            ), patch.object(
                switcher, "_read_account_credentials", return_value=self._EXPIRED
            ), patch(
                "claude_swap.oauth.try_refresh_oauth_credentials"
            ) as mock_refresh, patch(
                "claude_swap.oauth.try_fetch_usage_for_account"
            ), patch(
                "claude_swap.switcher.FileLock",
                lambda path: FileLock(path, timeout=0.2),
            ):
                result = switcher._fetch_active_usage(
                    "1", "test@example.com", self._EXPIRED
                )
        finally:
            holder.release()

        mock_refresh.assert_not_called(), (
            "POSTed a backup grant while another consume held its lock"
        )
        assert result.sentinel == USAGE_TOKEN_EXPIRED
        # The default 10s wait made this one case the longest pole of the
        # parallel run; the deferral needs only that the wait ends.
        assert time.monotonic() - started < 5

    def test_filelock_contention_defers_instead_of_raising(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """cswap's own account FileLock contending (another cswap operation in
        flight) must defer like a CC lock timeout — _fetch_account_usage's
        never-raises contract is what keeps the collect pass alive."""
        from claude_swap.exceptions import LockError

        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch("claude_swap.switcher.FileLock",
                   side_effect=LockError("held elsewhere")), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        mock_fetch.assert_not_called()

    def test_unattributed_live_recovers_from_the_slots_backup(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Provenance guard (issue #117), refined: an expired live credential
        whose lineage doesn't match the slot's backup is never itself
        consumed — but the slot's own backup grant IS consumable (it is the
        slot's credential by definition), healing the stale-sync and
        stranded-live shapes instead of stalling forever."""
        switcher = self._switcher(sample_sequence_data)
        slot_backup = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-b", "refreshToken": "rt-slot",
                "expiresAt": 1000,
            },
        })
        consumed = []

        def mock_refresh(credentials, **kw):
            consumed.append(credentials)
            return oauth.RefreshOutcome(self._REFRESHED, None)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=slot_backup
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})):
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel is None
        assert consumed == [slot_backup]  # backup's grant, never the live one
        write_live.assert_called_once_with(self._REFRESHED)

    def test_unattributed_live_with_unusable_backup_never_consumes(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """When the live lineage is unattributable AND the backup holds no
        usable grant, nothing may be consumed — bail with the sentinel."""
        switcher = self._switcher(sample_sequence_data)
        dead_backup = json.dumps({
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
        })
        foreign_live = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-x", "refreshToken": "rt-foreign",
                "expiresAt": 1000,
            },
        })

        with patch.object(switcher, "_read_credentials", return_value=foreign_live), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=dead_backup
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", foreign_live)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        mock_fetch.assert_not_called()

    def test_live_read_error_defers_instead_of_consuming(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """_read_credentials None means read ERROR (locked keychain), not
        absence — the store may hold a newer credential we cannot see, so
        nothing may be consumed; defer to the next pass."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=None), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        mock_fetch.assert_not_called()

    def test_stranded_live_store_is_restored_from_the_backup(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A prior refresh that persisted the successor to the backup but
        failed the live write leaves live = consumed generation, backup =
        healthy successor. The next pass must restore the backup to the live
        store — no POST, no generation consumed — instead of stalling on
        'provenance unknown' until CC POSTs the dead grant and wipes."""
        switcher = self._switcher(sample_sequence_data)
        successor = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-successor", "refreshToken": "rt-successor",
                "expiresAt": 9999999999000,
            },
        })

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=successor
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel is None
        mock_refresh.assert_not_called()          # restore, not a refresh
        write_live.assert_called_once_with(successor)
        write_backup.assert_not_called()          # backup already holds it
        assert mock_fetch.call_args[0][2] == successor

    def test_identity_check_compares_organization_too(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Accounts are keyed on (email, organizationUuid) — a switch to a
        same-email different-org slot in the lock gap must be caught."""
        switcher = self._switcher(sample_sequence_data)
        cc_rotated = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-cc", "refreshToken": "rt-cc",
                "expiresAt": 9999999999000,
            }
        })

        with patch.object(switcher, "_read_credentials", return_value=cc_rotated), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(
                 switcher, "_get_current_account",
                 return_value=("test@example.com", "org-OTHER"),
             ), \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED, org_uuid=""
            )

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        write_backup.assert_not_called()   # the other org's rotation is not adopted
        mock_fetch.assert_not_called()

    def test_locally_valid_but_server_rejected_token_refreshes(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A non-expired token the usage endpoint 401s (revoked out-of-band —
        measured: a sibling machine rotating a synced lineage) must trigger
        the locked refresh instead of hours of backoff until local expiry."""
        switcher = self._switcher(sample_sequence_data)
        valid_but_revoked = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-revoked", "refreshToken": "rt-orig",
                "expiresAt": 9999999999000,
            }
        })
        fetch_calls = []

        def mock_fetch(account_num, email, credentials, is_active, **_kw):
            fetch_calls.append(credentials)
            if credentials == valid_but_revoked:
                return oauth.UsageOutcome(None, error="http-401")
            return oauth.UsageOutcome({"five_hour": {"pct": 5}})

        with patch.object(
                 switcher, "_read_credentials", return_value=valid_but_revoked
             ), \
             patch.object(
                 switcher, "_read_account_credentials",
                 return_value=valid_but_revoked,
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   side_effect=mock_fetch):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", valid_but_revoked
            )

        assert result.sentinel is None
        assert result.usage == {"five_hour": {"pct": 5}}
        write_live.assert_called_once_with(self._REFRESHED)
        assert fetch_calls == [valid_but_revoked, self._REFRESHED]

    def test_server_rejected_token_with_no_recovery_surfaces_the_401(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A locally-valid token the server 401s, with an unattributable live
        credential AND an unusable backup, has no recovery path — the 401
        must reach the store as an ERROR (backoff, strike accounting), not a
        'token expired' sentinel that mislabels an unexpired token and
        re-fetches every pass forever."""
        switcher = self._switcher(sample_sequence_data)
        valid_but_revoked = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-revoked", "refreshToken": "rt-foreign",
                "expiresAt": 9999999999000,
            }
        })
        dead_backup = json.dumps({
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
        })

        with patch.object(
                 switcher, "_read_credentials", return_value=valid_but_revoked
             ), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=dead_backup
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="http-401")):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", valid_but_revoked
            )

        assert result.error == "http-401"
        assert result.sentinel is None
        mock_refresh.assert_not_called()

    def test_server_rejected_token_lock_contention_still_surfaces_the_401(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Every pre-consumption defer (lock contention here) of a 401'd but
        locally-valid token must surface the 401 record, not the 'token
        expired' sentinel — same contract as the no-recovery bail-out."""
        from claude_swap.claude_locks import oauth_refresh_lock_dir

        switcher = self._switcher(sample_sequence_data)
        valid_but_revoked = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-revoked", "refreshToken": "rt-orig",
                "expiresAt": 9999999999000,
            }
        })
        lock = oauth_refresh_lock_dir()
        lock.mkdir(parents=True)  # fresh mtime = live holder
        try:
            with patch.object(
                     switcher, "_read_credentials",
                     return_value=valid_but_revoked,
                 ), \
                 patch.object(
                     switcher, "_read_account_credentials",
                     return_value=valid_but_revoked,
                 ), \
                 patch("claude_swap.claude_locks.DEFAULT_TIMEOUT_S", 0.3), \
                 patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
                 patch("claude_swap.oauth.try_fetch_usage_for_account",
                       return_value=oauth.UsageOutcome(None, error="http-401")):
                result = switcher._fetch_active_usage(
                    "1", "test@example.com", valid_but_revoked
                )
        finally:
            lock.rmdir()

        assert result.error == "http-401"
        assert result.sentinel is None
        mock_refresh.assert_not_called()

    def test_no_refresh_token_is_permanent_not_transient(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """An expired credential with no refresh token can never be healed by
        retrying — surface a permanent auth error (strikes → quarantine), not
        the transient 'refresh-failed' backoff loop."""
        switcher = self._switcher(sample_sequence_data)
        no_rt = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-only", "expiresAt": 1000},
        })

        with patch.object(switcher, "_read_credentials", return_value=no_rt), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=no_rt
             ), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", no_rt)

        assert result.error == "no_refresh_token"
        assert result.sentinel is None
        mock_fetch.assert_not_called()

    def test_unexpected_exception_defers_never_raises(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """_fetch_account_usage promises never to raise — an OSError from
        config/lock I/O inside the refresh must degrade to the sentinel, not
        kill the whole collect pass."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials",
                          side_effect=PermissionError("config unreadable")), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_fetch.assert_not_called()

    def test_transient_refresh_failure_backs_off_via_the_store(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A transient refresh failure surfaces as an ERROR (store-driven
        backoff), not a silent sentinel that would re-POST every pass."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "transient")), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.error == "refresh-failed"
        assert result.sentinel is None
        mock_fetch.assert_not_called()
        write_live.assert_not_called()

    def test_lock_timeout_defers_to_the_holder(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A held CC lock (live refresh in flight) → clean sentinel, no POST,
        no takeover; the holder's rotation lands on its own."""
        from claude_swap.claude_locks import oauth_refresh_lock_dir

        switcher = self._switcher(sample_sequence_data)
        lock = oauth_refresh_lock_dir()
        lock.mkdir(parents=True)  # fresh mtime = live holder
        try:
            with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
                 patch.object(
                     switcher, "_read_account_credentials", return_value=self._EXPIRED
                 ), \
                 patch("claude_swap.claude_locks.DEFAULT_TIMEOUT_S", 0.3), \
                 patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
                 patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
                result = switcher._fetch_active_usage(
                    "1", "test@example.com", self._EXPIRED
                )
        finally:
            lock.rmdir()

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        mock_fetch.assert_not_called()

    def test_consumed_generation_survives_a_live_write_failure(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Once the grant is consumed the successor must not be lost: a failing
        live-store write still persists the rotated credential to the slot
        backup (the lineage survives; never leave a consumed generation as the
        only copy in memory)."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials",
                          side_effect=OSError("disk full")), \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        write_backup.assert_called_once_with(
            "1", "test@example.com", self._REFRESHED
        )
        # Live store still holds the consumed token → report expired, not usage.
        assert result.sentinel == USAGE_TOKEN_EXPIRED
        assert result.sent is True  # the grant POST went out
        mock_fetch.assert_not_called()

    def test_non_expired_fetches_without_refreshing(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A live, non-expired token is fetched as-is (is_active=True) — no
        refresh machinery touched."""
        switcher = self._switcher(sample_sequence_data)
        fresh = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live",
                "refreshToken": "rt-live",
                "expiresAt": 9999999999000,
            }
        })

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 3}})) as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", fresh)

        assert result.usage == {"five_hour": {"pct": 3}}
        mock_refresh.assert_not_called()
        assert mock_fetch.call_args.kwargs.get("is_active") is True

    def test_fresh_fetch_resyncs_backup_after_external_rotation(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Rotation-before-collection, phase 1: CC rotated A→B during normal
        use; the fresh-token fast path serves usage off B while the slot
        backup still holds A (consumed). The fast path must resync the backup
        to B — otherwise at B's expiry the recovery branch POSTs A's dead
        grant and quarantines a healthy slot. The drifted lineage must first
        be attributed by the profile oracle (a foreign credential under a
        stale config looks identical locally); a matching probe licenses the
        write and is memoized, so a second pass never re-probes."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(
                 switcher, "_read_credentials", return_value=self._REFRESHED
             ), \
             patch.object(
                 switcher, "_read_account_credentials",
                 return_value=self._EXPIRED,   # stale lineage A
             ), \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.fetch_oauth_profile",
                   return_value=self._PROFILE_SELF) as mock_probe, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 3}})):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._REFRESHED
            )
            # Second pass with the backup still stale (mock never updates):
            # the memoized verdict must answer instead of a second probe.
            switcher._fetch_active_usage(
                "1", "test@example.com", self._REFRESHED
            )

        assert result.usage == {"five_hour": {"pct": 3}}
        mock_refresh.assert_not_called()   # nothing consumed — pure resync
        mock_probe.assert_called_once()
        assert write_backup.call_args_list == [
            call("1", "test@example.com", self._REFRESHED),
            call("1", "test@example.com", self._REFRESHED),
        ]

    def test_fresh_fetch_same_lineage_skips_the_resync(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The steady state — backup already on the served lineage — takes no
        locks and writes nothing."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(
                 switcher, "_read_account_credentials",
                 return_value=self._REFRESHED,
             ), \
             patch.object(switcher, "_read_credentials") as read_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 3}})):
            switcher._fetch_active_usage(
                "1", "test@example.com", self._REFRESHED
            )

        write_backup.assert_not_called()
        read_live.assert_not_called()   # early fingerprint check short-circuits

    def _fresh_drift_pass(self, switcher, probe):
        """Drive the fresh fast path with a backup-lineage mismatch, with the
        oracle answering ``probe`` (a return_value or side_effect list)."""
        kwargs = (
            {"side_effect": probe} if isinstance(probe, list)
            else {"return_value": probe}
        )
        with patch.object(
                 switcher, "_read_credentials", return_value=self._REFRESHED
             ), \
             patch.object(
                 switcher, "_read_account_credentials",
                 return_value=self._EXPIRED,
             ), \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.fetch_oauth_profile", **kwargs) as mock_probe, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 3}})):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._REFRESHED
            )
        return result, write_backup, mock_probe

    def test_fresh_foreign_probe_mismatch_skips_resync_warns_once_and_caches(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict,
        caplog,
    ):
        """A drifted lineage the oracle resolves to a DIFFERENT account is
        never written into the slot backup (foreign credential under a stale
        config — the write would destroy the slot's only refresh token), and
        its usage is suppressed with the foreign sentinel instead of being
        recorded as this slot's (#117's mis-keying shape). The verdict is
        cached so the same foreign bytes neither re-probe nor re-warn."""
        import logging

        switcher = self._switcher(sample_sequence_data)
        foreign = {
            "uuid": "uuid-foreign", "email": "other@example.com",
            "organizationUuid": None,
        }

        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            first, write_backup, mock_probe = self._fresh_drift_pass(
                switcher, foreign
            )
            second, write_backup2, mock_probe2 = self._fresh_drift_pass(
                switcher, foreign
            )

        assert first.sentinel == USAGE_FOREIGN_CREDENTIAL
        assert first.sent is True
        assert first.usage is None
        assert second.sentinel == USAGE_FOREIGN_CREDENTIAL
        write_backup.assert_not_called()
        write_backup2.assert_not_called()
        mock_probe.assert_called_once()
        mock_probe2.assert_not_called()   # verdict cached, no re-probe
        warnings = [
            r for r in caplog.records
            if "resolves to a different account" in r.getMessage()
        ]
        assert len(warnings) == 1

    def test_fresh_probe_failure_skips_resync_and_retries_next_pass(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """An unreachable oracle is transient evidence-free failure: the
        resync is skipped (backup untouched) but nothing is cached — the next
        pass probes again and heals once the oracle answers."""
        switcher = self._switcher(sample_sequence_data)

        first, write_backup, mock_probe = self._fresh_drift_pass(
            switcher, None
        )
        second, write_backup2, mock_probe2 = self._fresh_drift_pass(
            switcher, self._PROFILE_SELF
        )

        assert first.usage == {"five_hour": {"pct": 3}}
        write_backup.assert_not_called()
        mock_probe.assert_called_once()
        # Next pass re-probes; a matching answer licenses the resync.
        mock_probe2.assert_called_once()
        write_backup2.assert_called_once_with(
            "1", "test@example.com", self._REFRESHED
        )

    def test_fresh_probe_unverifiable_not_cached(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A slot with no stored uuid and a partial resolved identity cannot
        be condemned OR confirmed: skip the resync, cache nothing (a cached
        False on partial evidence would block a legitimate resync for the
        process lifetime), re-probe next pass."""
        sample_sequence_data["accounts"]["1"].pop("uuid")
        switcher = self._switcher(sample_sequence_data)
        partial = {"uuid": "uuid-x", "email": None, "organizationUuid": None}

        first, write_backup, mock_probe = self._fresh_drift_pass(
            switcher, partial
        )
        second, write_backup2, mock_probe2 = self._fresh_drift_pass(
            switcher, partial
        )

        write_backup.assert_not_called()
        write_backup2.assert_not_called()
        mock_probe.assert_called_once()
        mock_probe2.assert_called_once()   # nothing cached — probed again
        assert switcher._probe_verdicts == {}

    def test_uuid_less_slot_email_match_with_missing_org_is_unverifiable(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Email match alone must not affirm ownership when the resolved org
        is absent: the same email legitimately exists across personal/org
        accounts, and a missing org is indistinguishable from a personal
        account. Unverifiable — no write, no backfill, nothing cached."""
        sample_sequence_data["accounts"]["1"].pop("uuid")
        switcher = self._switcher(sample_sequence_data)
        orgless = {
            "uuid": "uuid-x", "email": "test@example.com",
            "organizationUuid": None,
        }

        first, write_backup, mock_probe = self._fresh_drift_pass(
            switcher, orgless
        )

        write_backup.assert_not_called()
        assert switcher._probe_verdicts == {}
        assert switcher.account_identity("1")["uuid"] == ""   # no backfill
        assert first.usage == {"five_hour": {"pct": 3}}   # not condemned

    def test_uuid_less_personal_slot_rejects_same_email_under_foreign_org(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The same email under a DIFFERENT org is a sibling account, not
        this slot: definitive foreign — no write, no backfill, verdict
        cached, usage suppressed."""
        sample_sequence_data["accounts"]["1"].pop("uuid")
        switcher = self._switcher(sample_sequence_data)
        sibling = {
            "uuid": "uuid-org-sibling", "email": "test@example.com",
            "organizationUuid": "org-B",
        }

        first, write_backup, mock_probe = self._fresh_drift_pass(
            switcher, sibling
        )
        second, write_backup2, mock_probe2 = self._fresh_drift_pass(
            switcher, sibling
        )

        write_backup.assert_not_called()
        write_backup2.assert_not_called()
        assert first.sentinel == USAGE_FOREIGN_CREDENTIAL
        mock_probe2.assert_not_called()   # False cached
        assert switcher.account_identity("1")["uuid"] == ""   # no backfill

    def test_uuid_less_slot_exact_email_org_match_resyncs_and_backfills(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A structurally complete (email, org) match on a uuid-less slot is
        affirmative: resync fires and the resolved uuid is recorded so
        future verdicts go uuid-positive."""
        sample_sequence_data["accounts"]["1"].pop("uuid")
        switcher = self._switcher(sample_sequence_data)
        complete = {
            "uuid": "uuid-resolved", "email": "test@example.com",
            "organizationUuid": "",
        }

        first, write_backup, mock_probe = self._fresh_drift_pass(
            switcher, complete
        )

        assert first.usage == {"five_hour": {"pct": 3}}
        write_backup.assert_called_once_with(
            "1", "test@example.com", self._REFRESHED
        )
        assert switcher.account_identity("1")["uuid"] == "uuid-resolved"

    def test_lineage_key_binds_the_stored_email_too(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Add-token records keep org and uuid blank, so a stored-email
        change is the only identity marker a re-creation moves there — the
        key must move with it, or a stale caller email could resurrect the
        predecessor's verdict."""
        sample_sequence_data["accounts"]["1"].pop("uuid")
        switcher = self._switcher(sample_sequence_data)
        before = switcher._lineage_key("1", "test@example.com", "fp")

        data = switcher._get_sequence_data()
        data["accounts"]["1"]["email"] = "new@example.com"
        switcher._write_json(switcher.sequence_file, data)

        assert switcher._lineage_key("1", "test@example.com", "fp") != before

    def test_verdict_does_not_survive_a_slot_identity_change(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A verdict is bound to the slot's stored identity: a slot
        re-created for a different account (same number, same email — e.g.
        across orgs) must not inherit its predecessor's license to consume
        a lineage at expiry."""
        switcher = self._switcher(sample_sequence_data)
        live_b = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-B", "refreshToken": "rt-B",
                "expiresAt": 2000,
            }
        })
        backup_a = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-A", "refreshToken": "rt-A",
                "expiresAt": 1000,
            }
        })
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com", oauth.credential_fingerprint(live_b)
            )
        ] = True
        # The slot is re-created for a different account: same number and
        # email, new uuid.
        data = switcher._get_sequence_data()
        data["accounts"]["1"]["uuid"] = "uuid-recreated"
        switcher._write_json(switcher.sequence_file, data)

        with patch.object(switcher, "_read_credentials", return_value=live_b), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=backup_a
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", live_b
            )

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()   # stale verdict did not license B
        write_live.assert_not_called()
        mock_fetch.assert_not_called()

    def test_expiry_after_unresynced_rotation_defers_without_verified_lineage(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Rotation-before-collection, phase 2, cold process: B reached its
        expiry with the backup still on A and no ownership verdict for B's
        lineage. Generation ordering alone cannot tell an unresynced own
        rotation from a foreign credential under a stale config — POSTing B
        could consume another machine's grant. Defer; never POST A either."""
        switcher = self._switcher(sample_sequence_data)
        live_b = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-B", "refreshToken": "rt-B",
                "expiresAt": 2000,        # expired, but newer than A
            }
        })
        backup_a = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-A", "refreshToken": "rt-A-consumed",
                "expiresAt": 1000,        # the older, consumed generation
            }
        })

        with patch.object(switcher, "_read_credentials", return_value=live_b), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=backup_a
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", live_b
            )

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        mock_refresh.assert_not_called()
        write_backup.assert_not_called()
        write_live.assert_not_called()
        mock_fetch.assert_not_called()

    def test_expiry_after_unresynced_rotation_consumes_live_when_verified(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Same drift shape, but this process attributed B's lineage (a
        fresh-pass oracle match whose backup write failed): live B is NEWER
        than backup A and verified ours, so B's refresh token is the valid
        successor and A's grant is the consumed one. POST B; never POST A."""
        switcher = self._switcher(sample_sequence_data)
        live_b = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-B", "refreshToken": "rt-B",
                "expiresAt": 2000,        # expired, but newer than A
            }
        })
        backup_a = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-A", "refreshToken": "rt-A-consumed",
                "expiresAt": 1000,        # the older, consumed generation
            }
        })
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com", oauth.credential_fingerprint(live_b)
            )
        ] = True

        with patch.object(switcher, "_read_credentials", return_value=live_b), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=backup_a
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok) as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})) as mock_fetch:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", live_b
            )

        assert result.sentinel is None
        mock_refresh.assert_called_once()
        assert mock_refresh.call_args[0][0] == live_b   # B, never A
        write_backup.assert_called_once_with(
            "1", "test@example.com", self._REFRESHED
        )
        write_live.assert_called_once_with(self._REFRESHED)
        assert mock_fetch.call_args[0][2] == self._REFRESHED

    def test_expiry_after_tolerated_backup_write_failure_consumes_live(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The tolerated 'backup write failed, live write succeeded' case,
        end-to-end in one process: pass 1 refreshes and self-attributes the
        successor S even though the backup write fails; at S's expiry the
        memoized verdict licenses consuming S — no oracle probe, and never a
        re-POST of the old backup grant."""
        switcher = self._switcher(sample_sequence_data)
        # Pass 2's live store: successor lineage rt-new (from _REFRESHED),
        # its access token now expired.
        live_s = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-S", "refreshToken": "rt-new",
                "expiresAt": 3000,        # the successor, now expired
            }
        })
        successor2 = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-newer", "refreshToken": "rt-newer",
                "expiresAt": 9999999999000,
            }
        })
        refresh_results = [
            oauth.RefreshOutcome(self._REFRESHED, None),
            oauth.RefreshOutcome(successor2, None),
        ]

        with patch.object(switcher, "_read_credentials",
                          side_effect=[self._EXPIRED, live_s]), \
             patch.object(
                 switcher, "_read_account_credentials",
                 return_value=self._EXPIRED,   # backup never advances
             ), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials",
                          side_effect=Exception("disk full")), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refresh_results) as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})), \
             patch("claude_swap.oauth.fetch_oauth_profile") as mock_probe:
            first = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )
            second = switcher._fetch_active_usage(
                "1", "test@example.com", live_s
            )

        assert first.sentinel is None
        assert second.sentinel is None
        assert mock_refresh.call_count == 2
        assert mock_refresh.call_args_list[1][0][0] == live_s
        mock_probe.assert_not_called()   # self-attribution needs no oracle

    def test_stranded_backup_newer_still_restores_not_consumes_live(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The discriminator's other arm is unchanged: when the BACKUP is the
        newer generation (a prior refresh persisted the successor to the
        backup but the live write failed), the live bytes are the consumed
        grant — restore the backup, POST nothing."""
        switcher = self._switcher(sample_sequence_data)
        # backup successor: newer AND non-expired → restore path
        successor = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-successor", "refreshToken": "rt-successor",
                "expiresAt": 9999999999000,
            },
        })

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=successor
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )

        assert result.sentinel is None
        mock_refresh.assert_not_called()
        write_live.assert_called_once_with(successor)

    def test_backup_restore_keeps_the_live_shared_fields(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Restoring the backup into the live store takes the machine-shared
        fields (mcpOAuth) from the live store, not from the backup snapshot."""
        switcher = self._switcher(sample_sequence_data)
        live = json.dumps({
            **json.loads(self._EXPIRED), "mcpOAuth": {"srv": "current"},
        })
        successor = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-successor", "refreshToken": "rt-successor",
                "expiresAt": 9999999999000,
            },
            "mcpOAuth": {"srv": "stale"},
        })

        with patch.object(switcher, "_read_credentials", return_value=live), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=successor
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 5}})):
            result = switcher._fetch_active_usage("1", "test@example.com", live)

        assert result.sentinel is None
        mock_refresh.assert_not_called()
        written = json.loads(write_live.call_args[0][0])
        assert written["claudeAiOauth"]["refreshToken"] == "rt-successor"
        assert written["mcpOAuth"] == {"srv": "current"}

    def test_no_token_returns_no_credentials(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """Missing access token short-circuits before any fetch."""
        from claude_swap.json_output import USAGE_NO_CREDENTIALS

        switcher = self._switcher(sample_sequence_data)
        with patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", "")
        assert result.sentinel == USAGE_NO_CREDENTIALS
        mock_fetch.assert_not_called()

    def test_list_renders_token_expired_line_on_lock_contention(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict, capsys
    ):
        """End-to-end: --list shows the intentional line when the refresh was
        deferred (CC holds the lock) — the case the sentinel still covers."""
        from claude_swap.claude_locks import oauth_refresh_lock_dir

        switcher = self._switcher(sample_sequence_data)
        lock = oauth_refresh_lock_dir()
        lock.mkdir(parents=True)  # fresh mtime = live holder
        try:
            with patch.object(switcher, "_read_active_credentials",
                              return_value=ActiveCredentials(self._EXPIRED, False)), \
                 patch.object(switcher, "_read_account_credentials",
                              return_value=self._EXPIRED), \
                 patch.object(switcher, "_read_credentials",
                              return_value=self._EXPIRED), \
                 patch("claude_swap.claude_locks.DEFAULT_TIMEOUT_S", 0.3), \
                 patch("claude_swap.oauth.try_fetch_usage_for_account",
                       return_value=oauth.UsageOutcome(None)):
                switcher.list_accounts()
        finally:
            lock.rmdir()

        output = capsys.readouterr().out
        assert "token expired" in output

    def test_expired_active_is_no_longer_statically_gated(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """The owned+expired static sentinel is gone: the collect pass reaches
        the fetch path, which refreshes and returns usage."""
        switcher = self._switcher(sample_sequence_data)
        info = (1, "test@example.com", "", "", True, self._EXPIRED, "")

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 25.0}})):
            entry = switcher._collect_usage_entries([info])["1"]

        assert entry.sentinel is None
        assert entry.last_good == {"five_hour": {"pct": 25.0}}

    def test_foreign_live_credential_under_the_lock_is_never_consumed(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """TOCTOU guard: a `cswap switch` completing between the pre-lock
        provenance check and lock acquisition replaces the live credential
        with another slot's. The under-lock re-read must re-verify lineage —
        POSTing the foreign grant would rotate the other slot's lineage and
        write its successor into THIS slot's backup (#117 poisoning)."""
        switcher = self._switcher(sample_sequence_data)
        foreign_live = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-other",
                "refreshToken": "rt-other-slot",
                "expiresAt": 1000,   # expired too — refresh path would trigger
            }
        })

        with patch.object(switcher, "_read_credentials", return_value=foreign_live), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        assert result.sent is False
        mock_refresh.assert_not_called()   # the foreign grant must not be consumed
        mock_fetch.assert_not_called()
        write_live.assert_not_called()
        write_backup.assert_not_called()

    def test_backup_write_failure_still_persists_live_and_never_raises(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A raising backup write must not lose the consumed successor: the
        live write still runs (preserving the lineage where CC reads it), and
        the fetch path keeps its never-raises contract."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_write_account_credentials",
                          side_effect=OSError("disk full")), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._refresh_ok), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 4}})):
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        write_live.assert_called_once_with(self._REFRESHED)  # successor survives
        assert result.usage == {"five_hour": {"pct": 4}}     # and serves usage

    def test_dead_lineage_surfaces_invalid_grant_not_a_silent_sentinel(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """invalid_grant must reach the usage store as an ERROR so strikes /
        backoff / the relogin-required quarantine engage — a bare sentinel is
        a no-op to the store and re-POSTs the dead grant every pass."""
        switcher = self._switcher(sample_sequence_data)

        with patch.object(switcher, "_read_credentials", return_value=self._EXPIRED), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")), \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert result.error == "invalid_grant"
        assert result.sentinel is None
        mock_fetch.assert_not_called()

    _CC_ROTATED = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-cc",
            "refreshToken": "rt-cc-new",
            "expiresAt": 9999999999000,
        }
    })

    def _adopt_pass(self, switcher):
        """Drive the adopt branch: expired creds, fresh unrelated live."""
        with patch.object(
                 switcher, "_read_credentials", return_value=self._CC_ROTATED
             ), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(switcher, "_get_current_account",
                          return_value=("test@example.com", "")), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 7}})) as mock_fetch:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )
        return result, write_live, write_backup, mock_refresh, mock_fetch

    def test_adopting_a_cc_rotation_skips_the_resync_without_a_verdict(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A fresh live credential of unknown lineage is adopted for usage
        (pre-existing behavior) but NOT written into the slot backup: a
        foreign credential under a stale config satisfies every local
        condition here, and network is forbidden under these locks. The next
        fresh pass attributes it via the oracle and heals the backup."""
        switcher = self._switcher(sample_sequence_data)
        result, write_live, write_backup, mock_refresh, _ = (
            self._adopt_pass(switcher)
        )

        assert result.sentinel is None
        mock_refresh.assert_not_called()          # adopted, not consumed
        write_live.assert_not_called()            # live already correct
        write_backup.assert_not_called()          # lineage unverified

    def test_adopting_a_cc_rotation_resyncs_the_slot_backup_when_verified(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """With an ownership verdict for the rotated lineage (fresh-pass
        oracle match earlier in this process), adoption must persist the
        adopted credential into the slot backup — otherwise the NEXT expiry's
        provenance guard would refuse every future refresh."""
        switcher = self._switcher(sample_sequence_data)
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com",
                oauth.credential_fingerprint(self._CC_ROTATED),
            )
        ] = True
        result, write_live, write_backup, mock_refresh, _ = (
            self._adopt_pass(switcher)
        )

        assert result.sentinel is None
        mock_refresh.assert_not_called()          # adopted, not consumed
        write_live.assert_not_called()            # live already correct
        write_backup.assert_called_once_with(     # lineage continuity restored
            "1", "test@example.com", self._CC_ROTATED
        )

    def test_adopting_a_known_foreign_credential_defers(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict
    ):
        """A lineage the oracle already condemned is neither adopted nor
        served: usage fetched with it would be another account's, mislabeled
        as this slot's."""
        switcher = self._switcher(sample_sequence_data)
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com",
                oauth.credential_fingerprint(self._CC_ROTATED),
            )
        ] = False
        result, write_live, write_backup, mock_refresh, mock_fetch = (
            self._adopt_pass(switcher)
        )

        assert result.sentinel == USAGE_FOREIGN_CREDENTIAL
        mock_refresh.assert_not_called()
        write_live.assert_not_called()
        write_backup.assert_not_called()
        mock_fetch.assert_not_called()


@pytest.mark.usefixtures("locked_reads_follow_the_stand_in")
class TestRecoveryStashWhenNeitherStoreTakesTheSuccessor:
    """A consumed grant may not end up nowhere: when both the backup write and
    the live write raise, the successor goes to the unclaimed stash."""

    _EXPIRED = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-1-old", "refreshToken": "rt-1-orig",
            "expiresAt": 1000,
        }
    })
    _REFRESHED = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-1-new", "refreshToken": "rt-1-new",
            "expiresAt": 9999999999000,
        }
    })

    def _collect(
        self, temp_home, sample_sequence_data, caplog,
        *, backup_error=Exception("backup write failed"), stash_error=None,
    ):
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "test@example.com", "accountUuid": "u",
            },
        }))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        stash = patch.object(
            switcher._store, "_write_unclaimed_credential",
            side_effect=stash_error,
        ) if stash_error else contextlib.nullcontext()
        with patch.object(switcher, "_read_credentials", return_value=""), \
             patch.object(
                 switcher, "_read_account_credentials", return_value=self._EXPIRED
             ), \
             patch.object(
                 switcher, "_write_credentials",
                 side_effect=Exception("live write failed"),
             ), \
             patch.object(
                 switcher, "_write_account_credentials", side_effect=backup_error,
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._REFRESHED, None)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account"), \
             stash, caplog.at_level(logging.INFO, logger="claude-swap"):
            result = switcher._fetch_active_usage(
                "1", "test@example.com", self._EXPIRED
            )
        lines = [
            r.getMessage() for r in caplog.records
            if r.getMessage().startswith("Refresh ")
        ]
        return switcher, result, lines

    def test_successor_is_stashed_and_the_start_line_closed(
        self, temp_home: Path, sample_sequence_data: dict, caplog,
    ):
        switcher, result, lines = self._collect(
            temp_home, sample_sequence_data, caplog,
        )

        assert result.sentinel == USAGE_TOKEN_EXPIRED
        ((entry_id, entry),) = switcher.list_unclaimed_credentials().items()
        assert entry["reason"] == "recovery-persist-failed"
        assert entry["configSlot"] == "1"
        assert entry["consumedFp"] == oauth.credential_fingerprint(self._EXPIRED)
        assert _read_safety_copy(switcher, entry_id) == self._REFRESHED
        old = oauth.credential_fingerprint(self._EXPIRED)[:19]
        new = oauth.credential_fingerprint(self._REFRESHED)[:19]
        assert lines == [
            f"Refresh starting for account 1 ({old}).",
            f"Refresh for account 1 stashed its successor ({new}).",
        ]

    def test_the_gate_adopts_the_successor_of_a_grant_ahead_of_the_backup(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """The live login is one generation ahead of the backup (an earlier
        backup write failed), and its refresh reaches neither store. The slot
        still holds the older generation, so the stash is keyed on that."""
        ahead = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1-mid", "refreshToken": "rt-1-mid",
            "expiresAt": 2000,
        }})
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "test@example.com", "accountUuid": "u",
            },
        }))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        switcher._write_account_credentials(
            "1", "test@example.com", self._EXPIRED
        )
        switcher._probe_verdicts[switcher._lineage_key(
            "1", "test@example.com", oauth.credential_fingerprint(ahead),
        )] = True
        failed = Exception("write failed")
        with patch.object(switcher, "_read_credentials", return_value=ahead), \
             patch.object(switcher, "_write_credentials", side_effect=failed), \
             patch.object(
                 switcher, "_write_account_credentials", side_effect=failed,
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._REFRESHED, None)
                   ) as active_post:
            switcher._fetch_active_usage("1", "test@example.com", ahead)
        assert active_post.call_args.args[0] == ahead

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ) as gate_post:
            out = switcher.consume_backup_grant(
                "1", "test@example.com", self._EXPIRED
            )

        gate_post.assert_not_called()
        assert out.credentials == self._REFRESHED
        assert switcher._read_account_credentials(
            "1", "test@example.com"
        ) == self._REFRESHED

    def test_the_gate_adopts_the_successor_when_the_backup_moves_before_the_locks(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """Another process brings the backup up to the live generation after
        this pass read it and before it holds the locks."""
        ahead = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1-mid", "refreshToken": "rt-1-mid",
            "expiresAt": 2000,
        }})
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "test@example.com", "accountUuid": "u",
            },
        }))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        switcher._write_account_credentials(
            "1", "test@example.com", self._EXPIRED
        )
        switcher._probe_verdicts[switcher._lineage_key(
            "1", "test@example.com", oauth.credential_fingerprint(ahead),
        )] = True
        read = switcher._read_account_credentials
        write = switcher._write_account_credentials
        reads = []

        def read_then_other_process_resyncs(*args, **kwargs):
            value = read(*args, **kwargs)
            if not reads:
                write("1", "test@example.com", ahead)
            reads.append(value)
            return value

        failed = Exception("write failed")
        with patch.object(switcher, "_read_credentials", return_value=ahead), \
             patch.object(
                 switcher, "_read_account_credentials",
                 side_effect=read_then_other_process_resyncs,
             ), \
             patch.object(switcher, "_write_credentials", side_effect=failed), \
             patch.object(
                 switcher, "_write_account_credentials", side_effect=failed,
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._REFRESHED, None)
                   ) as active_post:
            switcher._fetch_active_usage("1", "test@example.com", ahead)
        assert active_post.call_args.args[0] == ahead

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ) as gate_post:
            out = switcher.consume_backup_grant("1", "test@example.com", ahead)

        gate_post.assert_not_called()
        assert out.credentials == self._REFRESHED

    def test_a_new_login_stored_during_the_lock_wait_keeps_the_slot(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """Another process stores a new login in the slot after this pass read
        the backup and before it holds the locks, so the stashed successor of
        the old login is not adopted over it."""
        ahead = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1-mid", "refreshToken": "rt-1-mid",
            "expiresAt": 2000,
        }})
        relogin = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1-relogin", "refreshToken": "rt-1-relogin",
            "expiresAt": 3000,
        }})
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "test@example.com", "accountUuid": "u",
            },
        }))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        switcher._write_account_credentials(
            "1", "test@example.com", self._EXPIRED
        )
        switcher._probe_verdicts[switcher._lineage_key(
            "1", "test@example.com", oauth.credential_fingerprint(ahead),
        )] = True
        read = switcher._read_account_credentials
        write = switcher._write_account_credentials
        reads = []

        def read_then_other_process_logs_in(*args, **kwargs):
            value = read(*args, **kwargs)
            if not reads:
                write("1", "test@example.com", relogin)
            reads.append(value)
            return value

        failed = Exception("write failed")
        with patch.object(switcher, "_read_credentials", return_value=ahead), \
             patch.object(
                 switcher, "_read_account_credentials",
                 side_effect=read_then_other_process_logs_in,
             ), \
             patch.object(switcher, "_write_credentials", side_effect=failed), \
             patch.object(
                 switcher, "_write_account_credentials", side_effect=failed,
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._REFRESHED, None)):
            switcher._fetch_active_usage("1", "test@example.com", ahead)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            return_value=oauth.RefreshOutcome(None, "invalid_grant"),
        ) as gate_post:
            switcher.consume_backup_grant("1", "test@example.com", relogin)

        assert gate_post.call_args.args[0] == relogin
        assert switcher._read_account_credentials(
            "1", "test@example.com"
        ) == relogin

    def test_a_failed_stash_writes_no_stashed_line(
        self, temp_home: Path, sample_sequence_data: dict, caplog,
    ):
        _, _, lines = self._collect(
            temp_home, sample_sequence_data, caplog,
            stash_error=OSError("disk full"),
        )

        assert not any("stashed its successor" in line for line in lines)
        assert any(
            "NOT persisted anywhere" in r.getMessage() for r in caplog.records
        )

    def test_CONTROL_a_successful_backup_write_needs_no_stash(
        self, temp_home: Path, sample_sequence_data: dict, caplog,
    ):
        switcher, _, _ = self._collect(
            temp_home, sample_sequence_data, caplog, backup_error=None,
        )

        assert switcher.list_unclaimed_credentials() == {}


class TestPerformSwitchPostDisplay:
    """Regression tests for the post-switch display running outside the lock."""

    def _setup_two_accounts(
        self,
        temp_home: Path,
        sample_sequence_data: dict,
    ) -> tuple[ClaudeAccountSwitcher, dict, dict]:
        """Set up a switcher with two managed accounts using in-memory
        credential and config stores.

        This bypasses the real macOS Keychain / Windows Credential Manager
        completely so tests never prompt the user for "restore to defaults"
        on macOS and never leak credentials into the developer's keyring.

        Returns (switcher, creds_store, configs_store). Live credentials for
        the active account are written to the temp-home credentials file
        (safe — that file lives in the test's tmp_path).
        """
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        # Live credentials for active account 1 (file under temp_home).
        live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-live-1",
            },
        })
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)

        # Expired backup credentials for account 2 — forces refresh in
        # list_accounts() proactive path.
        expired_2 = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-stale-2",
                "refreshToken": "rt-orig-2",
                "expiresAt": 0,
                "scopes": ["user:profile"],
            },
        })

        # In-memory stores keyed by (num, email).
        creds_store: dict[tuple[str, str], str] = {
            ("2", "account2@example.com"): expired_2,
        }
        configs_store: dict[tuple[str, str], str] = {
            ("2", "account2@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "account2@example.com",
                    "accountUuid": "uuid-2",
                },
            }),
        }
        return switcher, creds_store, configs_store

    @staticmethod
    def _install_store_patches(
        switcher: ClaudeAccountSwitcher,
        creds_store: dict[tuple[str, str], str],
        configs_store: dict[tuple[str, str], str],
        live_state: dict,
    ) -> list:
        """Patch credential/config read/write to use in-memory stores.

        Critically, this also stubs _read_credentials/_write_credentials so
        nothing touches the real macOS Keychain (which would prompt the user
        with "Claude wants to use the confidential information stored in your
        keychain" during the test run).
        """
        def read_creds(num, email, **_kw):
            return creds_store.get((str(num), email), "")

        def read_creds_ex(num, email, **_kw):
            # The in-memory store IS the backup here, so it is never
            # "unreadable" — but it must answer the strict reader too, or
            # every caller that asks absent-vs-unreadable bypasses the
            # double and reads the real (empty) store instead.
            return creds_store.get((str(num), email), ""), False

        def write_creds(num, email, creds):
            creds_store[(str(num), email)] = creds

        def read_cfg(num, email):
            return configs_store.get((str(num), email), "")

        def write_cfg(num, email, cfg):
            configs_store[(str(num), email)] = cfg

        def read_live():
            return live_state.get("creds", "")

        def read_active():
            # The same live login for the reader that also reports how the
            # read went, which is the one that decides the active slot.
            return ActiveCredentials(live_state.get("creds", ""), False)

        def write_live(creds):
            live_state["creds"] = creds

        patches = [
            patch.object(
                switcher, "_read_active_credentials", side_effect=read_active
            ),
            patch.object(switcher, "_read_account_credentials", side_effect=read_creds),
            patch.object(
                switcher, "_read_account_credentials_ex", side_effect=read_creds_ex
            ),
            patch.object(switcher, "_write_account_credentials", side_effect=write_creds),
            patch.object(switcher, "_read_account_config", side_effect=read_cfg),
            patch.object(switcher, "_write_account_config", side_effect=write_cfg),
            patch.object(switcher, "_read_credentials", side_effect=read_live),
            patch.object(switcher, "_write_credentials", side_effect=write_live),
            # The double is one live store: no login stands beside it.
            patch.object(switcher, "_keep_unserved_login", return_value=False),
        ]
        for p in patches:
            p.start()
        return patches

    def test_switch_persists_rotated_refresh_token_to_backup(
        self,
        temp_home: Path,
        mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """Regression: _perform_switch must persist refreshed credentials to backup.

        Prior to the fix, _perform_switch held the outer FileLock around
        list_accounts(). Inside list_accounts(), the persist closure tried to
        re-acquire the same file lock (different FD, so fcntl.flock is NOT
        re-entrant), spun to the 10s timeout, raised LockError, and the
        refreshed credentials were silently dropped at debug level. If
        Anthropic rotated the refresh token on that request, the backup
        retained the old (now-invalid) refresh token and the only recovery
        was a re-login.

        This test exercises the full _perform_switch path with account 2
        needing a refresh, and verifies the rotated refresh token actually
        landed on disk. Against main this fails; against the fix it passes.
        """
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        # The currently-active account 1's creds carry an expired expiresAt.
        # After the swap, account 1 becomes *inactive* and its just-backed-up
        # credentials are eligible for proactive refresh inside the
        # post-switch list_accounts() call. This is the scenario that
        # triggers the original deadlock bug.
        live_state = {"creds": json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-orig-1",
                "expiresAt": 0,
                "scopes": ["user:profile"],
            },
        })}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        # Monkeypatch refresh_oauth_credentials to simulate a server-side
        # refresh-token rotation (rt-orig-1 -> rt-rotated-1).
        rotated_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-rotated-1",
                "refreshToken": "rt-rotated-1",
                "expiresAt": 9_999_999_999_000,
                "scopes": ["user:profile"],
            },
        })

        def usage_after_refresh(access_token, **_kw):
            if access_token == "sk-live-1":
                raise _usage_refused()
            return {
                "five_hour": {"utilization": 12.0, "resets_at": None},
                "seven_day": {"utilization": 34.0, "resets_at": None},
            }

        try:
            with patch(
                # Patch the classifying base (refresh_oauth_credentials delegates
                # to it), so the refresh after the 401 sees the rotation
                # regardless of which wrapper it calls.
                "claude_swap.oauth.try_refresh_oauth_credentials",
                return_value=oauth.RefreshOutcome(rotated_creds, None),
            ), patch(
                # The expired token is refused first; the refresh follows.
                "claude_swap.oauth.request_usage_data",
                side_effect=usage_after_refresh,
            ), patch(
                # Account 1 has no stored backup, so the provenance guard
                # (issue #117) resolves the live credential's owner before
                # backing it into slot 1 — answer with slot 1's identity so
                # the capture proceeds as a legitimate own-credential backup.
                "claude_swap.oauth.fetch_oauth_profile",
                return_value={
                    "uuid": "uuid-1",
                    "email": "test@example.com",
                    "organizationUuid": "",
                },
            ):
                switcher._perform_switch("2")
        finally:
            for p in patches:
                p.stop()

        # After switch, backup for account 1 (now inactive) must contain the
        # rotated refresh token — confirming the persist inside list_accounts()
        # actually fired and didn't hit the lock deadlock.
        backup_after = creds_store.get(("1", "test@example.com"), "")
        assert backup_after, "backup credentials for account 1 are missing"
        backup_oauth = json.loads(backup_after)["claudeAiOauth"]
        assert backup_oauth["refreshToken"] == "rt-rotated-1", (
            f"Expected rotated refresh token on disk, got "
            f"{backup_oauth.get('refreshToken')!r} — lock deadlock regression"
        )
        assert backup_oauth["accessToken"] == "sk-rotated-1"

    def test_switch_refuses_to_overwrite_backup_with_empty_current_creds(
        self,
        temp_home: Path,
        mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """A Keychain read that times out returns "" (not None); the switch must
        refuse to back up that empty credential over the departing account's
        good backup and fail instead — otherwise a transient Keychain hiccup
        destroys the stored credential. Regression for empty-backup cred loss."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        good_backup = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-good-1", "refreshToken": "rt-good-1"},
        })
        creds_store[("1", "test@example.com")] = good_backup
        # Live read returns empty, exactly as a `security find-generic-password`
        # timeout does (Keychain fail → falls through to an absent file → "").
        live_state = {"creds": ""}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with pytest.raises(CredentialReadError):
                switcher._perform_switch("2")
        finally:
            for p in patches:
                p.stop()
        # The departing account's good backup is untouched (not wiped to empty).
        assert creds_store[("1", "test@example.com")] == good_backup

    def test_switch_survives_post_display_failure(
        self,
        temp_home: Path,
        mock_claude_config: Path,
        sample_sequence_data: dict,
        capsys,
    ):
        """Regression: a failure inside post-switch list_accounts() must not
        propagate as a switch failure. The swap already committed; the display
        is best-effort.
        """
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        live_state = {"creds": json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-live-1",
            },
        })}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        # Pin platform so the post-switch followup message is deterministic
        # across hosts (macOS prints a different note).
        switcher.platform = Platform.LINUX

        try:
            with patch.object(
                switcher,
                "list_accounts",
                side_effect=RuntimeError("boom"),
            ):
                # Must not raise
                switcher._perform_switch("2")
        finally:
            for p in patches:
                p.stop()

        # Switch actually committed: sequence now points at account 2.
        data = switcher._get_sequence_data()
        assert data is not None
        assert data["activeAccountNumber"] == 2

        output = capsys.readouterr().out
        assert "Switched to" in output
        assert "usage display unavailable" in output
        assert "no restart needed" in output

    def test_switch_followup_macos(self, temp_home: Path, capsys):
        """macOS shows the ~30s cache note; a restart applies it instantly."""
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.MACOS

        switcher._print_switch_followup()

        out = capsys.readouterr().out
        assert "apply immediately" in out
        assert "30 seconds" in out
        assert "no restart needed" not in out

    def test_switch_followup_non_macos(self, temp_home: Path, capsys):
        """Linux/WSL/Windows show the immediate, no-restart note."""
        for plat in (Platform.LINUX, Platform.WSL, Platform.WINDOWS):
            switcher = ClaudeAccountSwitcher()
            switcher.platform = plat

            switcher._print_switch_followup()

            out = capsys.readouterr().out
            assert "no restart needed" in out, plat
            assert "30 seconds" not in out, plat

    def test_switch_with_unset_active_account_does_not_write_none_backup(
        self,
        temp_home: Path,
        mock_claude_config: Path,
    ):
        """purge -> add-token -> switch-to must not back up live creds as None."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "target@example.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                }
            },
        })
        creds_store = {
            ("1", "target@example.com"): json.dumps({
                "claudeAiOauth": {
                    "accessToken": "target-token",
                    "refreshToken": None,
                    "expiresAt": None,
                    "scopes": ["user:inference"],
                    "subscriptionType": None,
                    "rateLimitTier": None,
                }
            }),
        }
        configs_store = {
            ("1", "target@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "target@example.com",
                    "accountUuid": "",
                    "organizationUuid": None,
                    "organizationName": None,
                }
            }),
        }
        live_state = {"creds": json.dumps({
            "claudeAiOauth": {
                "accessToken": "existing-live-token",
                "refreshToken": "existing-refresh",
            },
        })}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        try:
            switcher._perform_switch("1")
        finally:
            for p in patches:
                p.stop()

        assert not any(num == "None" for num, _ in creds_store)
        assert not any(num == "None" for num, _ in configs_store)
        assert json.loads(live_state["creds"])["claudeAiOauth"]["accessToken"] == (
            "target-token"
        )
        data = switcher._get_sequence_data()
        assert data["activeAccountNumber"] == 1

    def test_switch_uses_live_identity_for_current_backup_slot(
        self,
        temp_home: Path,
    ):
        """Do not trust stale activeAccountNumber when backing up live creds."""
        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "realiti44@gmail.com",
                "accountUuid": "",
                "organizationUuid": None,
                "organizationName": None,
            }
        }))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": 3,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [3, 4],
            "accounts": {
                "3": {
                    "email": "onurcetinkol@gmail.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                },
                "4": {
                    "email": "realiti44@gmail.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                },
            },
        })
        target_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "target-token",
                "refreshToken": "target-refresh",
            }
        })
        live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "realiti-live-token",
                "refreshToken": "realiti-live-refresh",
            }
        })
        creds_store = {
            ("3", "onurcetinkol@gmail.com"): target_creds,
            ("4", "realiti44@gmail.com"): "old-realiti-backup",
        }
        configs_store = {
            ("3", "onurcetinkol@gmail.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "onurcetinkol@gmail.com",
                    "accountUuid": "",
                    "organizationUuid": None,
                    "organizationName": None,
                }
            }),
            ("4", "realiti44@gmail.com"): "old-realiti-config",
        }
        live_state = {"creds": live_creds}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        try:
            with patch.object(switcher, "list_accounts"), patch(
                # Slot 4's stored backup doesn't match the live bytes, so the
                # provenance guard resolves the live credential's owner —
                # answer with slot 4's identity so the backup is written as a
                # legitimate rotation of the live-identity slot.
                "claude_swap.oauth.fetch_oauth_profile",
                return_value={
                    "uuid": "",
                    "email": "realiti44@gmail.com",
                    "organizationUuid": "",
                },
            ):
                switcher._perform_switch("3")
        finally:
            for p in patches:
                p.stop()

        assert creds_store[("4", "realiti44@gmail.com")] == live_creds
        assert ("3", "realiti44@gmail.com") not in creds_store
        assert json.loads(live_state["creds"])["claudeAiOauth"]["accessToken"] == (
            "target-token"
        )

    def test_direct_activation_rolls_back_live_creds_on_sequence_write_failure(
        self,
        temp_home: Path,
    ):
        """Live creds must be restored if a write fails after they were swapped."""
        config_path = temp_home / ".claude.json"
        original_config_text = json.dumps({
            "oauthAccount": {
                "emailAddress": "untracked@example.com",
                "accountUuid": "",
                "organizationUuid": None,
                "organizationName": None,
            }
        })
        config_path.write_text(original_config_text)
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "target@example.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                }
            },
        })
        original_live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "live-untracked-token",
                "refreshToken": "live-untracked-refresh",
            }
        })
        creds_store = {
            ("1", "target@example.com"): json.dumps({
                "claudeAiOauth": {
                    "accessToken": "target-token",
                    "refreshToken": "target-refresh",
                }
            }),
        }
        configs_store = {
            ("1", "target@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "target@example.com",
                    "accountUuid": "",
                    "organizationUuid": None,
                    "organizationName": None,
                }
            }),
        }
        live_state = {"creds": original_live_creds}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        original_write_json = switcher._write_json

        def failing_write_json(path, data):
            if path == switcher.sequence_file and data.get(
                "activeAccountNumber"
            ) == 1:
                raise OSError("disk full")
            return original_write_json(path, data)

        try:
            with patch.object(
                switcher, "_write_json", side_effect=failing_write_json,
            ), pytest.raises(OSError, match="disk full"):
                switcher._perform_switch("1")
        finally:
            for p in patches:
                p.stop()

        assert live_state["creds"] == original_live_creds
        assert config_path.read_text() == original_config_text

    def _direct_activation_with_failing_sequence_write(
        self, temp_home: Path, on_sequence_write,
    ):
        """Seed an untracked login + one managed slot, then switch to it with
        the sequence write failing after ~/.claude.json was already replaced.
        ``on_sequence_write`` runs right before the injected failure. Returns
        (config_path, original_config_text)."""
        config_path = temp_home / ".claude.json"
        original_config_text = json.dumps({
            "oauthAccount": {
                "emailAddress": "untracked@example.com",
                "accountUuid": "",
                "organizationUuid": None,
                "organizationName": None,
            }
        })
        config_path.write_text(original_config_text)
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "target@example.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                }
            },
        })
        creds_store = {
            ("1", "target@example.com"): json.dumps({
                "claudeAiOauth": {
                    "accessToken": "target-token",
                    "refreshToken": "target-refresh",
                }
            }),
        }
        configs_store = {
            ("1", "target@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "target@example.com",
                    "accountUuid": "",
                    "organizationUuid": None,
                    "organizationName": None,
                }
            }),
        }
        live_state = {"creds": json.dumps({
            "claudeAiOauth": {
                "accessToken": "live-untracked-token",
                "refreshToken": "live-untracked-refresh",
            }
        })}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        original_write_json = switcher._write_json

        def failing_write_json(path, data):
            if path == switcher.sequence_file and data.get(
                "activeAccountNumber"
            ) == 1:
                on_sequence_write()
                raise OSError("disk full")
            return original_write_json(path, data)

        try:
            with patch.object(
                switcher, "_write_json", side_effect=failing_write_json,
            ), pytest.raises(OSError, match="disk full"):
                switcher._perform_switch("1")
        finally:
            for p in patches:
                p.stop()
        return config_path, original_config_text

    def test_direct_activation_rollback_publishes_config_by_rename(
        self, temp_home: Path,
    ):
        """The config restore must not rewrite ~/.claude.json in place: a
        running Claude Code watches the file, and a truncate-then-write shows
        it an empty file (#419). Published by rename, the inode changes."""
        seen = {}
        config_path, original_config_text = (
            self._direct_activation_with_failing_sequence_write(
                temp_home,
                lambda: seen.setdefault(
                    "ino", (temp_home / ".claude.json").stat().st_ino
                ),
            )
        )
        assert config_path.read_text() == original_config_text
        if sys.platform != "win32":
            assert config_path.stat().st_ino != seen["ino"]
            assert config_path.stat().st_mode & 0o777 == 0o600
        assert not list(temp_home.glob(".claude.*.tmp"))

    def test_direct_activation_rollback_failure_leaves_config_intact(
        self, temp_home: Path, monkeypatch,
    ):
        """A restore that cannot publish leaves the file as it was -- still
        the complete post-switch config, never a truncated one (#419)."""
        def refuse(src, dst, **kwargs):
            raise OSError(28, "No space left on device")

        config_path, _ = self._direct_activation_with_failing_sequence_write(
            temp_home,
            lambda: monkeypatch.setattr(
                "claude_swap.fsutil.replace_with_retry", refuse
            ),
        )
        written = json.loads(config_path.read_text())
        assert written["oauthAccount"]["emailAddress"] == "target@example.com"
        assert not list(temp_home.glob(".claude.*.tmp"))

    def test_direct_activation_fails_fast_when_live_creds_unreadable(
        self,
        temp_home: Path,
    ):
        """Refuse to overwrite live creds we couldn't snapshot for rollback."""
        config_path = temp_home / ".claude.json"
        original_config_text = json.dumps({
            "oauthAccount": {
                "emailAddress": "untracked@example.com",
                "accountUuid": "",
                "organizationUuid": None,
                "organizationName": None,
            }
        })
        config_path.write_text(original_config_text)
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "target@example.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                }
            },
        })
        creds_store = {
            ("1", "target@example.com"): json.dumps({
                "claudeAiOauth": {
                    "accessToken": "target-token",
                    "refreshToken": "target-refresh",
                }
            }),
        }
        configs_store = {
            ("1", "target@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "target@example.com",
                    "accountUuid": "",
                    "organizationUuid": None,
                    "organizationName": None,
                }
            }),
        }
        live_state = {"creds": "live-creds-that-we-cannot-read"}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        try:
            with patch.object(
                switcher, "_read_credentials", return_value=None,
            ), pytest.raises(CredentialReadError, match="snapshot"):
                switcher._perform_switch("1")
        finally:
            for p in patches:
                p.stop()

        assert live_state["creds"] == "live-creds-that-we-cannot-read"
        assert config_path.read_text() == original_config_text


class TestSwitchToSelfSlotAndForce:
    """Issue #79: --switch-to onto the active account must not back up the
    live credentials into the target slot (destroying a freshly imported
    backup); --force is the explicit stored-backup → live recovery path."""

    _install_store_patches = staticmethod(
        TestPerformSwitchPostDisplay._install_store_patches
    )

    IMPORTED_1 = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-imported-1",
            "refreshToken": "rt-imported-1",
        },
    })
    LIVE_1 = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-live-1",
            "refreshToken": "rt-live-1",
        },
    })

    def _post_import_state(self, temp_home, sample_sequence_data):
        """Accounts 1 (active, live) & 2, with slot 1's stored backup holding
        freshly imported credentials that differ from the (stale) live ones."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher.platform = Platform.LINUX
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        (temp_home / ".claude" / ".credentials.json").write_text(self.LIVE_1)

        creds_store = {
            ("1", "test@example.com"): self.IMPORTED_1,
            ("2", "account2@example.com"): json.dumps({
                "claudeAiOauth": {
                    "accessToken": "sk-2",
                    "refreshToken": "rt-2",
                },
            }),
        }
        configs_store = {
            ("1", "test@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "test@example.com",
                    "accountUuid": "test-uuid-1234",
                },
            }),
            ("2", "account2@example.com"): json.dumps({
                "oauthAccount": {
                    "emailAddress": "account2@example.com",
                    "accountUuid": "uuid-2",
                },
            }),
        }
        live_state = {"creds": self.LIVE_1}
        return switcher, creds_store, configs_store, live_state

    def test_switch_to_current_slot_is_noop_preserving_backup(
        self,
        temp_home: Path,
        mock_claude_config: Path,
        sample_sequence_data: dict,
        capsys,
    ):
        """Human-mode self-switch neither poisons the stored backup nor
        rewrites the live credentials. Against main this fails: the switch
        backed up the live creds into slot 1 before reading them back."""
        switcher, creds, configs, live = self._post_import_state(
            temp_home, sample_sequence_data,
        )
        patches = self._install_store_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("1")
        finally:
            for p in patches:
                p.stop()

        assert result is None
        assert creds[("1", "test@example.com")] == self.IMPORTED_1
        assert live["creds"] == self.LIVE_1
        out = capsys.readouterr().out
        assert "Already on" in out and "Account-1" in out
        assert "cswap --switch-to 1 --force" in out

    def test_force_self_activation_restores_imported_creds(
        self,
        temp_home: Path,
        mock_claude_config: Path,
        sample_sequence_data: dict,
        capsys,
    ):
        """--switch-to 1 --force rewrites the live login from the stored
        backup without backing up the stale live creds first."""
        switcher, creds, configs, live = self._post_import_state(
            temp_home, sample_sequence_data,
        )
        patches = self._install_store_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("1", force=True)
        finally:
            for p in patches:
                p.stop()

        assert result is None
        assert live["creds"] == self.IMPORTED_1
        assert creds[("1", "test@example.com")] == self.IMPORTED_1
        data = switcher._get_sequence_data()
        assert data["activeAccountNumber"] == 1
        assert "Activated" in capsys.readouterr().out

    def test_force_cross_slot_skips_backup_of_current(
        self,
        temp_home: Path,
        mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """--switch-to 2 --force lands on account 2 without writing the stale
        live creds into slot 1's freshly imported backup."""
        switcher, creds, configs, live = self._post_import_state(
            temp_home, sample_sequence_data,
        )
        patches = self._install_store_patches(switcher, creds, configs, live)
        try:
            switcher.switch_to("2", force=True)
        finally:
            for p in patches:
                p.stop()

        assert creds[("1", "test@example.com")] == self.IMPORTED_1
        assert json.loads(live["creds"])["claudeAiOauth"]["accessToken"] == "sk-2"
        data = switcher._get_sequence_data()
        assert data["activeAccountNumber"] == 2


# ── Task 1: AccountInfo org fields ───────────────────────────────────────────

class TestAccountInfoOrgFields:
    def test_account_info_includes_org_fields(self):
        """AccountInfo should store organization UUID and name."""
        from claude_swap.models import AccountInfo
        info = AccountInfo(
            email="user@example.com",
            uuid="user-uuid",
            organization_uuid="org-uuid-123",
            organization_name="Acme Corp",
            added="2024-01-01T00:00:00Z",
            number=1,
        )
        assert info.organization_uuid == "org-uuid-123"
        assert info.organization_name == "Acme Corp"

    def test_account_info_personal_account_has_empty_org(self):
        """Personal accounts should have empty string for organization fields."""
        from claude_swap.models import AccountInfo
        info = AccountInfo.from_dict(1, {
            "email": "user@example.com",
            "uuid": "user-uuid",
            "added": "2024-01-01T00:00:00Z",
        })
        assert info.organization_uuid == ""
        assert info.organization_name == ""

    def test_account_info_to_dict_includes_org_fields(self):
        """to_dict() should include organization fields."""
        from claude_swap.models import AccountInfo
        info = AccountInfo(
            email="user@example.com",
            uuid="user-uuid",
            organization_uuid="org-uuid",
            organization_name="Acme",
            added="2024-01-01T00:00:00Z",
            number=1,
        )
        d = info.to_dict()
        assert d["organizationUuid"] == "org-uuid"
        assert d["organizationName"] == "Acme"

    def test_account_info_is_organization_property(self):
        """is_organization should be determined by organizationUuid presence."""
        from claude_swap.models import AccountInfo
        org = AccountInfo.from_dict(1, {"email": "u@e.com", "uuid": "u", "added": "", "organizationUuid": "o"})
        personal = AccountInfo.from_dict(2, {"email": "u@e.com", "uuid": "u", "added": ""})
        assert org.is_organization is True
        assert personal.is_organization is False

    def test_account_info_display_label(self):
        """display_label should include org name or personal tag."""
        from claude_swap.models import AccountInfo
        org = AccountInfo(email="u@e.com", uuid="u", organization_uuid="o",
                          organization_name="Acme", added="", number=1)
        personal = AccountInfo(email="u@e.com", uuid="u", organization_uuid="",
                               organization_name="", added="", number=2)
        assert org.display_label == "u@e.com [Acme]"
        assert personal.display_label == "u@e.com [personal]"


# ── Task 3: _account_exists composite key ────────────────────────────────────

class TestAccountExistsCompositeKey:
    def test_distinguishes_org_and_personal(self, temp_home, mock_credentials_file):
        """Accounts with same email but different organizationUuid should be treated as distinct."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps({
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "user@example.com",
                    "uuid": "user-uuid",
                    "organizationUuid": "org-uuid-A",
                    "organizationName": "Acme",
                    "added": "2024-01-01T00:00:00Z",
                }
            },
        }))
        switcher = ClaudeAccountSwitcher()
        assert switcher._account_exists("user@example.com", "org-uuid-A") is True
        assert switcher._account_exists("user@example.com", "") is False
        assert switcher._account_exists("user@example.com", "org-uuid-B") is False


# ── Task 4: _get_current_account returns tuple ───────────────────────────────

class TestGetCurrentAccountOrgSupport:
    def test_returns_org_info(self, temp_home, mock_org_claude_config):
        """_get_current_account should return (email, organization_uuid) tuple."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        switcher = ClaudeAccountSwitcher()
        result = switcher._get_current_account()
        assert result == ("user@example.com", "org-uuid-5678")

    def test_returns_empty_org_for_personal(self, temp_home, mock_personal_claude_config):
        """Personal account should return tuple with empty string for organization_uuid."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        switcher = ClaudeAccountSwitcher()
        result = switcher._get_current_account()
        assert result == ("user@example.com", "")

    def test_returns_none_when_no_config(self, temp_home):
        """Should return None when config file does not exist."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        switcher = ClaudeAccountSwitcher()
        result = switcher._get_current_account()
        assert result is None


# ── Task 5: add_account with org fields ──────────────────────────────────────

class TestDeadTokenQuarantine:
    """A dead refresh-token account is surfaced as re-login-needed and not fetched."""

    def _dead_creds(self):
        return json.dumps({"claudeAiOauth": {
            "accessToken": "at", "refreshToken": "rt", "expiresAt": 1,
        }})

    def _make_dead(self, switcher, num="2", identity=("test@example.com", "")):
        store = switcher._usage_store
        from claude_swap.usage_store import FetchRecord
        store.record({num: FetchRecord(error="invalid_grant")}, {num: identity})

    def test_collector_surfaces_relogin_sentinel_and_skips_fetch(self, temp_home):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        self._make_dead(switcher)
        info = [(2, "test@example.com", "Org", "", False, self._dead_creds(), "")]

        with patch("claude_swap.oauth.try_fetch_usage_for_account") as fetch:
            entries = switcher._collect_usage_entries(info)

        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        fetch.assert_not_called()  # quarantined: no endless 401/429 loop

    def test_relogin_surfaces_same_pass_on_invalid_grant(self, temp_home):
        # A fetch that returns invalid_grant crosses the dead threshold this pass;
        # the pre-fetch quarantine scan couldn't see it, so the collector must
        # still render "re-login needed" now, not only on the next refresh.
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        from claude_swap.usage_store import FetchRecord
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        info = [(2, "test@example.com", "Org", "", False, self._dead_creds(), "")]

        with patch.object(
            switcher, "_run_usage_fetches",
            return_value={"2": FetchRecord(error="invalid_grant")},
        ) as run:
            entries = switcher._collect_usage_entries(info)

        run.assert_called_once()  # it was fetch-eligible, not pre-quarantined
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED

    def test_the_collector_hands_the_trust_bound_its_configured_models(
        self, temp_home
    ):
        """`models=models` at the record call site, not the default `()`.

        `entries()` honours the configured per-model windows when it bounds
        429 trust, so a scoped window that ENDS the trust must be visible
        wherever that trust is computed. Defaulted to `()` the window is
        invisible and the row keeps serving data its own reset already killed.

        Store-level tests pass `models=` themselves, so they hold with the
        wiring cut. Measured: mutating this call site to `models=()` left the
        whole suite green. This drives `_collect_usage_entries`, the only path
        production reaches.

        Unscoped windows sit far out; the Fable window resets in 30 minutes.
        Asserted on what the row SERVES, not on the wait: the wait is the
        server's deadline plus the margin either way. An earlier revision
        trimmed it back to the deadline when the trust expired first, which was
        measured wrong — see `test_the_trust_bound_never_shortens_a_429_wait`.
        """
        from datetime import datetime, timezone

        from claude_swap.usage_store import SERVE_TTL_S, FetchRecord

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._poll_inputs_override = (90.0, None, ("Fable",))
        store = switcher._usage_store
        now = time.time()

        def iso(ahead):
            return (
                datetime.fromtimestamp(now + ahead, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )

        live = json.dumps({"claudeAiOauth": {
            "accessToken": "at", "refreshToken": "rt",
            "expiresAt": (now + 86400) * 1000,
        }})
        info = [(2, "test@example.com", "Org", "", False, live, "")]
        ident = {"2": ("test@example.com", "")}
        store.record({"2": FetchRecord(usage={
            "five_hour": {"pct": 25.0, "resets_at": iso(100 * 3600.0)},
            "seven_day": {"pct": 10.0, "resets_at": iso(100 * 3600.0)},
            "scoped": [{"name": "Fable", "pct": 90.0, "resets_at": iso(1800.0)}],
        })}, ident)
        # Age the row past the serve TTL so it is fetch-eligible, without
        # advancing the clock (which would move the scoped reset with it).
        with store.path.open() as fh:
            table = json.load(fh)
        table["accounts"]["2"]["fetchedAt"] -= SERVE_TTL_S * 4
        store.path.write_text(json.dumps(table))

        with patch.object(
            switcher, "_run_usage_fetches",
            return_value={"2": FetchRecord(error="http-429", retry_after_s=3600.0)},
        ) as run:
            switcher._collect_usage_entries(info, fetch={"2"})
        run.assert_called_once()   # premise: the 429 actually went through record()

        assert store.entries(ident, ("Fable",))["2"].backoff_until is not None, (
            "premise: a backoff was recorded"
        )
        # Move the scoped window's reset into the PAST — the state a real
        # clock reaches 30 minutes later — while the unscoped windows stay far
        # ahead. Only a bound that sees the configured models ends the trust.
        with store.path.open() as fh:
            table = json.load(fh)
        row = table["accounts"]["2"]
        row["lastGood"]["scoped"][0]["resets_at"] = iso(-60.0 / 3600.0)
        row["fetchedAt"] -= 1860.0
        store.path.write_text(json.dumps(table))

        # BOTH RETURN PATHS, and the FETCHING one first. `_collect_usage_entries`
        # has two `store.entries(identities, models)` sites: :3520 on the
        # no-fetch path and :3581 on the post-fetch re-read. On a tick that
        # actually fetched — every 429 tick, which is this one — :3520's value
        # is discarded and :3581 is what comes back. Asserting only on a
        # follow-up `fetch=set()` call covered the line that does NOT run:
        # measured, mutating :3581 alone left the whole suite green.
        #
        # `record()` is what makes this hard to reach. `models` only changes an
        # answer while `lastError == "http-429"`, and any second fetch rewrites
        # that row — a usage payload clears it, a fresh 429 resets `fetchedAt`
        # so the window is no longer past. Four earlier revisions of this
        # assertion each passed with the wiring cut, each for a different one
        # of those reasons.
        #
        # BACKOFF MUST BE PAST, or `reserve` refuses and `if claims:` never
        # opens — measured, `claims={}` on the second call and :3581 was
        # unreachable through six earlier shapes of this assertion. The row's
        # own backoff is cleared here rather than by advancing a clock the
        # store does not share with the test.
        with store.path.open() as fh:
            table = json.load(fh)
        table["accounts"]["2"]["backoffUntil"] = None
        store.path.write_text(json.dumps(table))

        # And the fetch answers with NOTHING: the slot is claimed so the block
        # opens and :3581 runs, but `record()` gets an empty `records`, touches
        # no row, and the re-read sees exactly the state staged above.
        with patch.object(
            switcher, "_run_usage_fetches", return_value={},
        ):
            fetched = switcher._collect_usage_entries(info, fetch={"2"})["2"]
        assert fetched.decision_value() is None, (
            f"the FETCHING path returned a row still serving last_good "
            f"(trust_extended={fetched.trust_extended}) although its scoped "
            "window has reset — :3581 never got the configured models"
        )

        returned = switcher._collect_usage_entries(info, fetch=set())["2"]
        assert returned.decision_value() is None, (
            f"the collector RETURNED a row still serving last_good "
            f"(trust_extended={returned.trust_extended}) although its scoped "
            "window has reset — it never handed its configured models to the "
            "bound"
        )

    def test_readd_clears_quarantine(self, temp_home):
        # Re-adding an account (fresh credential) must lift the quarantine, so
        # the disabled fetches don't leave it stuck at "re-login needed" forever.
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        identity = ("user@example.com", "org-A")
        self._make_dead(switcher, num="1", identity=identity)
        assert switcher._usage_store.entries({"1": identity})["1"].token_dead()

        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "fresh"}})
        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "user@example.com", "accountUuid": "u",
            "organizationUuid": "org-A", "organizationName": "Acme",
        }}))
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()

        assert not switcher._usage_store.entries({"1": identity})["1"].token_dead()


class TestAddAccountOrgFields:
    def test_allows_same_email_different_org(self, temp_home):
        """Should allow adding same-email account if organizationUuid differs."""
        from claude_swap.switcher import ClaudeAccountSwitcher

        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "test-token"}})
        config_path = temp_home / ".claude.json"

        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid",
                "organizationUuid": "org-uuid-A",
                "organizationName": "Acme",
            }
        }))
        switcher = ClaudeAccountSwitcher()
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()

        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid",
            }
        }))
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()

        seq = json.loads((get_backup_root() / "sequence.json").read_text())
        assert len(seq["accounts"]) == 2
        assert seq["accounts"]["1"]["organizationUuid"] == "org-uuid-A"
        assert seq["accounts"]["2"]["organizationUuid"] == ""

    def test_blocks_true_duplicate(self, temp_home):
        """Should block adding an account with identical (email, organizationUuid) combination."""
        from claude_swap.switcher import ClaudeAccountSwitcher

        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "test-token"}})
        config_path = temp_home / ".claude.json"
        org_config = {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid",
                "organizationUuid": "org-uuid-A",
                "organizationName": "Acme",
            }
        }
        config_path.write_text(json.dumps(org_config))
        switcher = ClaudeAccountSwitcher()
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()

        import io
        from contextlib import redirect_stdout
        f = io.StringIO()
        config_path.write_text(json.dumps(org_config))
        with redirect_stdout(f), \
             patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()
        assert "Updated credentials" in f.getvalue()

        seq = json.loads((get_backup_root() / "sequence.json").read_text())
        assert len(seq["accounts"]) == 1

    def test_stores_org_name_in_sequence(self, temp_home):
        """add_account should store organizationName in sequence.json."""
        from claude_swap.switcher import ClaudeAccountSwitcher

        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "test-token"}})
        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid",
                "organizationUuid": "org-uuid",
                "organizationName": "My Org",
            }
        }))
        switcher = ClaudeAccountSwitcher()
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()

        seq = json.loads((get_backup_root() / "sequence.json").read_text())
        assert seq["accounts"]["1"]["organizationName"] == "My Org"
        assert seq["accounts"]["1"]["organizationUuid"] == "org-uuid"


# ── Task 6: _resolve_account_identifier ambiguity ────────────────────────────

class TestResolveIdentifierAmbiguity:
    def test_by_number_always_works(self, temp_home, sample_sequence_data_with_org):
        """Account number identifier should always resolve correctly."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data_with_org))
        switcher = ClaudeAccountSwitcher()
        assert switcher._resolve_account_identifier("1") == "1"
        assert switcher._resolve_account_identifier("2") == "2"

    def test_raises_on_ambiguous_email(self, temp_home, sample_sequence_data_with_org):
        """Should raise ConfigError when email matches multiple accounts."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        from claude_swap.exceptions import ConfigError
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data_with_org))
        switcher = ClaudeAccountSwitcher()
        with pytest.raises(ConfigError, match="ambiguous"):
            switcher._resolve_account_identifier("user@example.com")

    def test_unique_email_still_works(self, temp_home, sample_sequence_data):
        """Unique email should still resolve to the correct account number."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data))
        switcher = ClaudeAccountSwitcher()
        assert switcher._resolve_account_identifier("account1@example.com") == "1"


# ── Task 7: list_accounts org display ────────────────────────────────────────

class TestListAccountsOrgDisplay:
    def test_shows_org_name_and_personal(self, temp_home, mock_credentials_file,
                                         sample_sequence_data_with_org, capsys):
        """list_accounts should display org name and personal tag."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        from unittest.mock import patch

        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data_with_org))

        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid",
                "organizationUuid": "org-uuid-5678",
                "organizationName": "Acme Corp",
            }
        }))

        switcher = ClaudeAccountSwitcher()
        with patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            switcher.list_accounts()

        out = capsys.readouterr().out
        assert "Acme Corp" in out
        assert "personal" in out
        assert "(active)" in out

    def test_active_account_detected_by_org_uuid(self, temp_home, mock_credentials_file,
                                                   sample_sequence_data_with_org, capsys):
        """Only the account matching current org_uuid should be marked (active)."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        from unittest.mock import patch

        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data_with_org))

        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid",
            }
        }))

        switcher = ClaudeAccountSwitcher()
        with patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            switcher.list_accounts()

        out = capsys.readouterr().out
        lines = [ln for ln in out.splitlines() if "(active)" in ln]
        assert len(lines) == 1
        assert "personal" in lines[0]


# ── Task 8: backward compatibility ───────────────────────────────────────────

class TestBackwardCompatibility:
    def test_old_sequence_json_without_org_fields(self, temp_home, sample_sequence_data, capsys):
        """Old sequence.json without organizationUuid should work correctly."""
        from claude_swap.switcher import ClaudeAccountSwitcher
        from unittest.mock import patch

        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data))
        settings_path(backup_dir).write_text(json.dumps({"ui": {"orgTag": "on"}}))

        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "account1@example.com",
                "accountUuid": "uuid-1",
            }
        }))
        (temp_home / ".claude" / ".credentials.json").write_text('{"accessToken": "tok"}')

        switcher = ClaudeAccountSwitcher()
        with patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            switcher.list_accounts()

        out = capsys.readouterr().out
        assert "account1@example.com" in out
        assert "personal" in out

    def test_status_with_old_sequence_json(self, temp_home, sample_sequence_data, capsys):
        """status should display personal for old sequence.json entries."""
        from claude_swap.switcher import ClaudeAccountSwitcher

        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sample_sequence_data))
        settings_path(backup_dir).write_text(json.dumps({"ui": {"orgTag": "on"}}))

        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "account1@example.com",
                "accountUuid": "uuid-1",
            }
        }))

        switcher = ClaudeAccountSwitcher()
        switcher.status()

        out = capsys.readouterr().out
        assert "account1@example.com" in out
        assert "personal" in out


class TestUpgradeMigration:
    """Test upgrade path from pre-v0.6.0 (no org fields) to v0.6.0+."""

    def _setup_pre_v06(self, temp_home, sequence_data, live_config):
        """Helper to set up pre-v0.6.0 state with a live config."""
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        (backup_dir / "sequence.json").write_text(json.dumps(sequence_data))

        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps(live_config))

    def test_status_after_upgrade_with_org_uuid(
        self, temp_home, sample_sequence_data_pre_v06, capsys
    ):
        """status() should detect managed account after auto-migration."""
        self._setup_pre_v06(temp_home, sample_sequence_data_pre_v06, {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid-1234",
                "organizationUuid": "org-uuid-live",
                "organizationName": "Live Org",
            }
        })

        switcher = ClaudeAccountSwitcher()
        switcher.status()

        out = capsys.readouterr().out
        assert "Account-1" in out
        assert "not managed" not in out

    def test_list_after_upgrade_marks_active(
        self, temp_home, sample_sequence_data_pre_v06, capsys
    ):
        """list_accounts() should mark the active account after auto-migration."""
        self._setup_pre_v06(temp_home, sample_sequence_data_pre_v06, {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid-1234",
                "organizationUuid": "org-uuid-live",
                "organizationName": "Live Org",
            }
        })
        (temp_home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "test-token"}})
        )

        switcher = ClaudeAccountSwitcher()
        with patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            switcher.list_accounts()

        out = capsys.readouterr().out
        assert "(active)" in out

    def test_migration_uses_live_config_over_backup(
        self, temp_home, sample_sequence_data_pre_v06
    ):
        """Migration should prefer live config org fields for the active account."""
        self._setup_pre_v06(temp_home, sample_sequence_data_pre_v06, {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid-1234",
                "organizationUuid": "org-uuid-live",
                "organizationName": "Live Org",
            }
        })

        switcher = ClaudeAccountSwitcher()
        data = switcher._get_sequence_data_migrated()

        assert data["accounts"]["1"]["organizationUuid"] == "org-uuid-live"
        assert data["accounts"]["1"]["organizationName"] == "Live Org"

    def test_migration_idempotent(
        self, temp_home, sample_sequence_data_pre_v06
    ):
        """Running migration twice should not change the result."""
        self._setup_pre_v06(temp_home, sample_sequence_data_pre_v06, {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid-1234",
                "organizationUuid": "org-uuid-live",
                "organizationName": "Live Org",
            }
        })

        switcher = ClaudeAccountSwitcher()
        data1 = switcher._get_sequence_data_migrated()
        data2 = switcher._get_sequence_data_migrated()

        assert data1["accounts"]["1"]["organizationUuid"] == data2["accounts"]["1"]["organizationUuid"]
        assert data1["accounts"]["2"]["organizationUuid"] == data2["accounts"]["2"]["organizationUuid"]

    def test_migration_skips_already_migrated(
        self, temp_home, sample_sequence_data_pre_v06
    ):
        """Accounts that already have org fields should not be changed."""
        sample_sequence_data_pre_v06["accounts"]["1"]["organizationUuid"] = "existing-org"
        sample_sequence_data_pre_v06["accounts"]["1"]["organizationName"] = "Existing Org"

        self._setup_pre_v06(temp_home, sample_sequence_data_pre_v06, {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid-1234",
                "organizationUuid": "different-org",
                "organizationName": "Different Org",
            }
        })

        switcher = ClaudeAccountSwitcher()
        data = switcher._get_sequence_data_migrated()

        assert data["accounts"]["1"]["organizationUuid"] == "existing-org"
        assert data["accounts"]["1"]["organizationName"] == "Existing Org"
        assert data["accounts"]["2"]["organizationUuid"] == ""

    def test_switch_after_upgrade_no_duplicate(
        self, temp_home, sample_sequence_data_pre_v06, capsys
    ):
        """switch() on pre-v0.6.0 data should not auto-add a duplicate account."""
        self._setup_pre_v06(temp_home, sample_sequence_data_pre_v06, {
            "oauthAccount": {
                "emailAddress": "user@example.com",
                "accountUuid": "user-uuid-1234",
                "organizationUuid": "org-uuid-live",
                "organizationName": "Live Org",
            }
        })
        (temp_home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "test-token"}})
        )

        switcher = ClaudeAccountSwitcher()
        backup_dir = get_backup_root()
        creds_dir = backup_dir / "credentials"
        creds_dir.mkdir(exist_ok=True)
        import base64
        encoded = base64.b64encode(
            json.dumps({"claudeAiOauth": {"accessToken": "token-2"}}).encode()
        ).decode()
        (creds_dir / ".creds-2-other@example.com.enc").write_text(encoded)

        configs_dir = backup_dir / "configs"
        configs_dir.mkdir(exist_ok=True)
        (configs_dir / ".claude-config-2-other@example.com.json").write_text(
            json.dumps({"oauthAccount": {
                "emailAddress": "other@example.com",
                "accountUuid": "other-uuid-5678",
            }})
        )

        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "token-2"}})
        with patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch.object(switcher, "_read_account_config", return_value=json.dumps({
                 "oauthAccount": {
                     "emailAddress": "other@example.com",
                     "accountUuid": "other-uuid-5678",
                 }
             })):
            switcher.switch()

        data = switcher._get_sequence_data()
        assert len(data["accounts"]) == 2
        assert "auto" not in capsys.readouterr().out.lower()


# ── --slot option for add_account ──────────────────────────────────────────────

class TestAddAccountSlot:
    """Test add_account with --slot option."""

    def _make_switcher(self, temp_home, email="test@example.com", org_uuid="", org_name=""):
        """Helper: write a claude config and return a switcher instance."""
        config = {
            "oauthAccount": {
                "emailAddress": email,
                "accountUuid": "uuid-" + email,
                "organizationUuid": org_uuid,
                "organizationName": org_name,
            }
        }
        config_path = temp_home / ".claude.json"
        config_path.write_text(json.dumps(config))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        return switcher

    def test_add_to_specific_empty_slot(self, temp_home, capsys):
        """Adding to an empty slot should place the account there."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._make_switcher(temp_home)

        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=5)

        data = switcher._get_sequence_data()
        assert "5" in data["accounts"]
        assert data["accounts"]["5"]["email"] == "test@example.com"
        assert data["activeAccountNumber"] == 5
        assert 5 in data["sequence"]
        assert "Added" in capsys.readouterr().out

    def test_add_without_slot_auto_assigns(self, temp_home):
        """Without --slot, should auto-assign next number (original behavior)."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._make_switcher(temp_home)

        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account()

        data = switcher._get_sequence_data()
        assert "1" in data["accounts"]

    def test_slot_occupied_cancel(self, temp_home, capsys):
        """When slot is occupied and user cancels, nothing should change."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        # Add account A to slot 3
        switcher = self._make_switcher(temp_home, email="a@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=3)

        # Try to add account B to slot 3, answer "n"
        switcher = self._make_switcher(temp_home, email="b@example.com", org_name="Beta")
        ask = MagicMock(return_value="n")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("builtins.input", ask):
            switcher.add_account(slot=3)

        # Slot 3 should still be account A
        data = switcher._get_sequence_data()
        assert data["accounts"]["3"]["email"] == "a@example.com"
        assert "Cancelled" in capsys.readouterr().out
        # The prompt names the account being added and the one it removes.
        prompt = ask.call_args.args[0]
        assert "b@example.com [Beta]" in prompt
        assert "slot 3" in prompt and "a@example.com" in prompt

    def test_slot_occupied_overwrite(self, temp_home, capsys):
        """When slot is occupied and user confirms, should overwrite."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        # Add account A to slot 3
        switcher = self._make_switcher(temp_home, email="a@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account(slot=3)

        # Add account B to slot 3, answer "y"
        switcher = self._make_switcher(temp_home, email="b@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"), \
             patch("builtins.input", return_value="y"):
            switcher.add_account(slot=3)

        data = switcher._get_sequence_data()
        assert data["accounts"]["3"]["email"] == "b@example.com"
        assert len(data["accounts"]) == 1
        assert "Added" in capsys.readouterr().out

    def test_migrate_account_to_different_slot(self, temp_home, capsys):
        """Moving an existing account to a new slot should clean up the old slot."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        # Add account to slot 1 (auto)
        switcher = self._make_switcher(temp_home, email="user@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account()

        data = switcher._get_sequence_data()
        assert "1" in data["accounts"]

        # Move to slot 5
        ask = MagicMock(return_value="y")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"), \
             patch("builtins.input", ask):
            switcher.add_account(slot=5)

        ask.assert_called_once()  # a move empties slot 1, so it is asked

        data = switcher._get_sequence_data()
        assert "1" not in data["accounts"]
        assert "5" in data["accounts"]
        assert data["accounts"]["5"]["email"] == "user@example.com"
        assert 1 not in data["sequence"]
        assert 5 in data["sequence"]
        out = capsys.readouterr().out
        assert "Moved from slot 1" in out

    def test_migrate_with_occupied_target_cancel_preserves_old_slot(self, temp_home, capsys):
        """If migration target is occupied and user cancels, old slot must survive."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        # Add account A to slot 1
        switcher = self._make_switcher(temp_home, email="a@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=1)

        # Add account B to slot 3
        switcher = self._make_switcher(temp_home, email="b@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=3)

        # Try to move A from slot 1 → slot 3, cancel
        switcher = self._make_switcher(temp_home, email="a@example.com")
        ask = MagicMock(return_value="n")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("builtins.input", ask):
            switcher.add_account(slot=3)

        # Both slots should be untouched
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "a@example.com"
        assert data["accounts"]["3"]["email"] == "b@example.com"
        assert "Cancelled" in capsys.readouterr().out
        # One prompt names the incoming account with its slot, and the occupant.
        ask.assert_called_once()
        prompt = ask.call_args.args[0]
        assert "a@example.com [personal]" in prompt and "b@example.com" in prompt
        assert "slot 1" in prompt and "slot 3" in prompt

    @pytest.mark.parametrize("answer", ["n", KeyboardInterrupt()], ids=["no", "ctrl-c"])
    def test_a_no_to_moving_an_account_into_an_empty_slot_writes_nothing(
        self, temp_home, capsys, answer
    ):
        """A move into a free slot empties the old one, so it is asked too."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._make_switcher(temp_home, email="a@example.com", org_name="Acme")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=2)
        before = switcher._get_sequence_data()

        ask = MagicMock(side_effect=[answer])
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials") as write, \
             patch("builtins.input", ask):
            switcher.add_account(slot=5)

        assert switcher._get_sequence_data() == before
        write.assert_not_called()
        assert "Cancelled" in capsys.readouterr().out
        prompt = ask.call_args.args[0]
        assert "a@example.com [Acme]" in prompt
        assert "slot 2" in prompt and "slot 5" in prompt and "emptied" in prompt

    def _add(self, temp_home, email, slot, **input_kwargs):
        """One ``add --slot`` of ``email`` as the live login."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._make_switcher(temp_home, email=email)
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("builtins.input", **input_kwargs):
            switcher.add_account(slot=slot)
        return switcher

    def test_a_live_session_on_the_old_slot_deletes_nothing(self, temp_home):
        self._add(temp_home, "b@example.com", 3)
        switcher = self._add(temp_home, "a@example.com", 1)
        switcher._write_account_credentials("3", "b@example.com", "login-of-b")
        config = switcher._read_account_config("3", "b@example.com")
        before = switcher._get_sequence_data()
        records = switcher._session_dir("1", "a@example.com") / "sessions"
        records.mkdir(parents=True)
        (records / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid()}))

        with pytest.raises(SessionError, match="retry the add"):
            self._add(temp_home, "a@example.com", 3, return_value="y")

        assert switcher._read_account_credentials("3", "b@example.com") == "login-of-b"
        assert switcher._read_account_config("3", "b@example.com") == config
        assert switcher._get_sequence_data() == before

    @pytest.mark.parametrize(
        "slot, taken, named, unread",
        [
            (5, False, True, EOFError),
            (5, True, False, EOFError),
            (99, False, True, EOFError),
            (100, False, False, EOFError),
            (5, False, True, RuntimeError),
        ],
        ids=[
            "free-slot",
            "taken-slot",
            "last-movable-slot",
            "beyond-move",
            "stdin-closed",
        ],
    )
    def test_a_move_nobody_can_answer_fails_and_writes_nothing(
        self, temp_home, slot, taken, named, unread
    ):
        if taken:
            self._add(temp_home, "b@example.com", slot)
        switcher = self._add(temp_home, "a@example.com", 2)
        before = switcher._get_sequence_data()

        with pytest.raises(ClaudeSwitchError, match="no answer could be read") as refused:
            self._add(temp_home, "a@example.com", slot, side_effect=unread)

        assert switcher._get_sequence_data() == before
        assert (f"cswap move 2 {slot}" in str(refused.value)) is named
        if named:  # the route the message names asks nothing
            switcher.move_account("2", str(slot))
            self._add(temp_home, "a@example.com", slot, side_effect=AssertionError)
            assert list(switcher._get_sequence_data()["accounts"]) == [str(slot)]

    @pytest.mark.parametrize(
        "target, changed, field, value",
        [
            (3, "1", "email", "c@example.com"),
            (3, "3", "email", "c@example.com"),
            (3, "3", "organizationUuid", "org-other"),
            (5, "5", "email", "c@example.com"),
            (3, "1", "uuid", "uuid-other"),
        ],
        ids=[
            "emptied-slot",
            "target-slot",
            "other-org",
            "free-slot-filled",
            "other-account-id",
        ],
    )
    def test_a_slot_reassigned_while_the_question_is_open_deletes_nothing(
        self, temp_home, target, changed, field, value
    ):
        self._add(temp_home, "b@example.com", 3)
        switcher = self._add(temp_home, "a@example.com", 1)
        edited = {}

        def reassign_then_yes(_prompt):
            data = switcher._get_sequence_data()
            if field == "uuid":
                assert data["accounts"][changed]["uuid"]  # else no difference
            data["accounts"].setdefault(changed, {})[field] = value
            switcher._write_json(switcher.sequence_file, data)
            edited.update(data)
            return "y"

        with patch.object(ClaudeAccountSwitcher, "_delete_account_files") as delete, \
             pytest.raises(ClaudeSwitchError, match=f"Slot {changed} now holds"):
            self._add(temp_home, "a@example.com", target, side_effect=reassign_then_yes)

        delete.assert_not_called()
        assert switcher._get_sequence_data() == edited

    @pytest.mark.parametrize("profile", [True, False], ids=["profile", "none"])
    def test_the_question_names_the_run_profile_a_move_removes(
        self, temp_home, profile
    ):
        switcher = self._add(temp_home, "a@example.com", 2)
        if profile:
            switcher._session_dir("2", "a@example.com").mkdir(parents=True)
        ask = MagicMock(return_value="n")

        self._add(temp_home, "a@example.com", 5, side_effect=ask)

        removed = " and its `cswap run` profile removed" if profile else ""
        assert f"slot 2 will be emptied{removed}. [y/N]" in ask.call_args.args[0]

    def test_a_login_made_while_the_question_is_open_deletes_nothing(
        self, temp_home
    ):
        switcher = self._add(temp_home, "a@example.com", 1)
        before = switcher._get_sequence_data()

        def log_in_then_yes(_prompt):
            self._make_switcher(temp_home, email="d@example.com")
            return "y"

        with patch.object(ClaudeAccountSwitcher, "_delete_account_files") as delete, \
             pytest.raises(ConfigError, match="active account changed"):
            self._add(temp_home, "a@example.com", 5, side_effect=log_in_then_yes)

        delete.assert_not_called()
        assert switcher._get_sequence_data() == before

    def test_a_config_torn_before_the_question_is_refused_unasked(
        self, temp_home
    ):
        switcher = self._add(temp_home, "a@example.com", 1)
        before = switcher._get_sequence_data()
        read = ClaudeAccountSwitcher._get_current_identity_triple

        def read_then_tear(self):
            identity = read(self)
            self._get_claude_config_path().write_text("{", encoding="utf-8")
            return identity

        ask = MagicMock(return_value="y")
        with patch.object(ClaudeAccountSwitcher, "_get_current_identity_triple", read_then_tear), \
             patch.object(ClaudeAccountSwitcher, "_delete_account_files") as delete, \
             pytest.raises(ClaudeSwitchError, match="could not be read"):
            self._add(temp_home, "a@example.com", 5, side_effect=ask)

        ask.assert_not_called()
        delete.assert_not_called()
        assert switcher._get_sequence_data() == before

    def test_a_disable_made_while_the_question_is_open_is_kept(self, temp_home):
        switcher = self._add(temp_home, "a@example.com", 1)

        def disable_then_yes(_prompt):
            switcher.set_account_disabled("1", True)
            return "y"

        with patch.object(ClaudeAccountSwitcher, "_delete_account_files"):
            self._add(temp_home, "a@example.com", 5, side_effect=disable_then_yes)

        assert switcher._get_sequence_data()["accounts"]["5"]["disabled"] is True

    def test_slot_must_be_positive(self, temp_home):
        """Slot number must be >= 1."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._make_switcher(temp_home)

        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             pytest.raises(ConfigError, match="must be >= 1"):
            switcher.add_account(slot=0)

    def test_sequence_stays_sorted(self, temp_home):
        """Sequence list should remain sorted when using --slot."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        # Add to slot 5
        switcher = self._make_switcher(temp_home, email="a@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=5)

        # Add to slot 2
        switcher = self._make_switcher(temp_home, email="b@example.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"):
            switcher.add_account(slot=2)

        data = switcher._get_sequence_data()
        assert data["sequence"] == [2, 5]


def _login_blob(tag: str) -> str:
    return json.dumps(
        {"claudeAiOauth": {"accessToken": f"at-{tag}", "refreshToken": f"rt-{tag}"}}
    )


def _login_config(email: str, org: str = "") -> str:
    return json.dumps({"oauthAccount": {
        "emailAddress": email,
        "accountUuid": f"uuid-{email}",
        "organizationUuid": org,
        "organizationName": org,
    }})


def _sign_in(temp_home, tag: str, email: str, org: str = "") -> None:
    """Make ``tag``'s login the one Claude Code holds."""
    (temp_home / ".claude.json").write_text(_login_config(email, org))
    ClaudeAccountSwitcher()._write_credentials(_login_blob(tag))


def _managing(slots: dict) -> ClaudeAccountSwitcher:
    """A switcher that manages ``slots``, ``{num: (tag, email, org)}``."""
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._init_sequence_file()
    data = switcher._get_sequence_data()
    for num, (tag, email, org) in slots.items():
        switcher._write_account_credentials(num, email, _login_blob(tag))
        switcher._write_account_config(num, email, _login_config(email, org))
        data["accounts"][num] = {
            "email": email, "uuid": f"uuid-{email}",
            "organizationUuid": org, "organizationName": org,
        }
    data["sequence"] = sorted(int(n) for n in slots)
    data["activeAccountNumber"] = min(data["sequence"])
    switcher._write_json(switcher.sequence_file, data)
    return switcher


def _rows(switcher) -> dict:
    return {
        num: (row["email"], row["organizationUuid"])
        for num, row in switcher._get_sequence_data()["accounts"].items()
    }


def _tokens(switcher) -> dict:
    """The access token each slot's backup holds, "" for none."""
    return {
        num: oauth.extract_access_token(
            switcher._read_account_credentials(num, email)
        ) or ""
        for num, (email, _org) in _rows(switcher).items()
    }


def _set_uuid(switcher, num: str, uuid: str) -> None:
    data = switcher._get_sequence_data()
    data["accounts"][num]["uuid"] = uuid
    switcher._write_json(switcher.sequence_file, data)


def _owner(email: str, org: str = "") -> dict:
    """A profile lookup's answer."""
    return {"uuid": f"uuid-{email}", "email": email, "organizationUuid": org}


def _lock_is_free(switcher) -> bool:
    lock = FileLock(switcher.lock_file)
    free = lock.acquire(timeout=0)
    if free:
        lock.release()
    return free


_TWO_ORGS = {"1": ("a", "me@x.com", "org-one"), "2": ("b", "me@x.com", "org-two")}
_TWO = {"1": ("a", "a@x.com", ""), "2": ("b", "b@x.com", "")}


class TestAccountListUnderTheLock:
    """remove and add-token decide and write from one read, made under the lock."""

    def test_remove_keeps_what_changed_during_the_question(self, temp_home):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")

        def add_then_yes(_prompt):
            ClaudeAccountSwitcher().add_account()  # slot 3, and active
            return "y"

        with patch("builtins.input", add_then_yes):
            switcher.remove_account("2")

        data = switcher._get_sequence_data()
        assert sorted(data["accounts"]) == ["1", "3"]
        assert data["sequence"] == [1, 3]
        assert data["activeAccountNumber"] == 3

    def test_remove_refuses_a_slot_swapped_during_the_question(self, temp_home):
        switcher = _managing(_TWO_ORGS)

        def swap_then_yes(_prompt):
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            return "y"

        with patch("builtins.input", swap_then_yes), \
             pytest.raises(ClaudeSwitchError, match="Slot 1 now holds"):
            switcher.remove_account("1")

        assert _rows(switcher) == {
            "1": ("me@x.com", "org-two"), "2": ("me@x.com", "org-one"),
        }
        assert _tokens(switcher) == {"1": "at-b", "2": "at-a"}

    def test_remove_refuses_a_slot_swapped_while_asking_which_number(
        self, temp_home
    ):
        switcher = _managing(_TWO_ORGS)

        def swap_then_pick(prompt):
            if "number" not in prompt:
                return "y"
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            return "1"

        with patch("builtins.input", swap_then_pick), \
             pytest.raises(ClaudeSwitchError, match="Slot 1 now holds"):
            switcher.remove_account("me@x.com")

        assert _tokens(switcher) == {"1": "at-b", "2": "at-a"}

    def test_remove_refuses_a_slot_swapped_once_an_alias_resolved(self, temp_home):
        switcher = _managing(_TWO_ORGS)
        switcher.set_alias("1", "dev")
        resolve = switcher._resolve_account_identifier

        def resolve_then_swap(*args):
            num = resolve(*args)
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            return num

        with patch.object(
                 switcher, "_resolve_account_identifier", resolve_then_swap
             ), \
             pytest.raises(ClaudeSwitchError, match="Slot 1 now holds"):
            switcher.remove_account("dev", assume_yes=True)

        assert _tokens(switcher) == {"1": "at-b", "2": "at-a"}

    def test_a_refusal_tells_two_organizations_of_one_name_apart(self, temp_home):
        switcher = _managing(_TWO_ORGS)
        data = switcher._get_sequence_data()
        for row in data["accounts"].values():
            row["organizationName"] = "Acme"
        switcher._write_json(switcher.sequence_file, data)

        def swap_then_yes(_prompt):
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            return "y"

        with patch("builtins.input", swap_then_yes), \
             pytest.raises(ClaudeSwitchError) as refused:
            switcher.remove_account("1")

        assert (
            "Slot 1 now holds me@x.com [Acme] (organization id org-two); "
            "it held me@x.com [Acme] (organization id org-one)"
        ) in str(refused.value)

    def test_remove_refuses_a_slot_emptied_during_the_question(self, temp_home):
        switcher = _managing(_TWO)

        def remove_then_yes(_prompt):
            ClaudeAccountSwitcher().remove_account("2", assume_yes=True)
            return "y"

        with patch("builtins.input", remove_then_yes), \
             pytest.raises(ClaudeSwitchError, match="Slot 2 now holds no account"):
            switcher.remove_account("2")

    @pytest.mark.parametrize("command", ["remove", "remove-by-email"])
    def test_the_lock_is_free_while_asking_and_held_while_writing(
        self, temp_home, command
    ):
        switcher = _managing(_TWO_ORGS)
        free_while_asking, held_while_writing = [], []
        write_json = switcher._write_json

        def answer(prompt):
            free_while_asking.append(_lock_is_free(switcher))
            return "1" if "number" in prompt else "y"

        def write(path, data):
            if path == switcher.sequence_file:
                held_while_writing.append(not _lock_is_free(switcher))
            write_json(path, data)

        with patch("builtins.input", answer), \
             patch.object(switcher, "_write_json", write):
            {
                "remove": lambda: switcher.remove_account("1"),
                "remove-by-email": lambda: switcher.remove_account("me@x.com"),
            }[command]()

        assert all(free_while_asking)
        assert held_while_writing and all(held_while_writing)

    def test_a_new_list_is_not_written_over_one_made_meanwhile(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        first_run = threading.Thread(target=switcher._init_sequence_file)
        listed = {"accounts": {"1": {}}, "sequence": [1]}

        with FileLock(switcher.lock_file):
            first_run.start()
            first_run.join(0.5)
            assert not switcher.sequence_file.exists()
            switcher._write_json(switcher.sequence_file, listed)
        first_run.join(10)

        assert switcher._get_sequence_data() == listed

    def test_add_token_slot_refuses_a_slot_changed_during_the_question(
        self, temp_home
    ):
        switcher = _managing({"2": ("c", "c@x.com", ""), "3": ("b", "b@x.com", "")})

        def swap_then_yes(_prompt):
            ClaudeAccountSwitcher().swap_accounts("2", "3")
            return "y"

        with patch("builtins.input", swap_then_yes), \
             pytest.raises(ClaudeSwitchError, match="Slot 3 now holds c@x.com"):
            switcher.add_account_from_token("tok-a", "a@x.com", slot=3)

        assert _rows(switcher) == {"2": ("b@x.com", ""), "3": ("c@x.com", "")}
        assert _tokens(switcher) == {"2": "at-b", "3": "at-c"}

    def test_add_token_refuses_an_account_added_during_the_question(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        def add(target, slot):
            target.add_account_from_token("at-c", "c@x.com", slot=slot)

        meanwhile = {}

        def add_elsewhere_then_yes(_prompt):
            add(ClaudeAccountSwitcher(), 4)
            meanwhile.update(switcher._get_sequence_data())
            return "y"

        refusal = ""
        with patch("builtins.input", add_elsewhere_then_yes):
            try:
                add(switcher, 2)  # taken by b@x.com, so it asks
            except ClaudeSwitchError as refused:
                refusal = str(refused)

        assert _rows(switcher) == {
            "1": ("a@x.com", ""), "2": ("b@x.com", ""), "4": ("c@x.com", ""),
        }
        assert _tokens(switcher) == {"1": "at-a", "2": "at-b", "4": "at-c"}
        assert switcher._get_sequence_data() == meanwhile
        assert "Slot 4 now holds c@x.com" in refusal

    @pytest.mark.parametrize("slot", [None, 2])
    def test_add_token_holds_the_lock_to_write_and_not_to_ask(
        self, temp_home, slot
    ):
        switcher = _managing(_TWO_ORGS)
        data = switcher._get_sequence_data()
        del data["accounts"]["1"]["organizationUuid"]  # so add-token backfills it
        switcher._write_json(switcher.sequence_file, data)
        free_while_asking, held_while_writing = [], []
        write_json = switcher._write_json

        def answer(_prompt):
            free_while_asking.append(_lock_is_free(switcher))
            return "y"

        def write(path, data):
            if path == switcher.sequence_file:
                held_while_writing.append(not _lock_is_free(switcher))
            write_json(path, data)

        with patch("builtins.input", answer), \
             patch.object(switcher, "_write_json", write):
            switcher.add_account_from_token("tok-d", "d@x.com", slot=slot)

        # Slot 2 is taken, so only naming it asks.
        assert free_while_asking == ([] if slot is None else [True])
        assert held_while_writing and all(held_while_writing)
        assert _rows(switcher)["1"] == ("me@x.com", "org-one")

    def test_add_token_takes_its_slot_from_the_list_as_it_is_under_the_lock(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        taken = []

        class LandsFirst(FileLock):
            def __enter__(self):
                taken.append(True)
                if len(taken) == 2:  # the write's lock; the backfill's is first
                    ClaudeAccountSwitcher().add_account_from_token("tok-d")
                return super().__enter__()

        with patch("claude_swap.switcher.FileLock", LandsFirst):
            switcher.add_account_from_token("tok-c")

        assert _tokens(switcher) == {
            "1": "at-a", "2": "at-b", "3": "tok-d", "4": "tok-c",
        }

    def test_add_token_refuses_the_other_kind_added_before_the_lock(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        taken = []

        class LandsFirst(FileLock):
            def __enter__(self):
                taken.append(True)
                if len(taken) == 2:  # the write's lock; the backfill's is first
                    ClaudeAccountSwitcher().add_account_from_token(
                        "sk-ant-api03-d", "c@x.com"
                    )
                return super().__enter__()

        with patch("claude_swap.switcher.FileLock", LandsFirst), \
             pytest.raises(ValidationError, match="already exists as an API-key"):
            switcher.add_account_from_token("tok-c", "c@x.com")

        assert switcher._read_account_credentials("3", "c@x.com") == "sk-ant-api03-d"

    def test_add_refreshes_each_login_where_a_swap_put_it(self, temp_home):
        switcher = _managing(_TWO_ORGS)
        _sign_in(temp_home, "a2", "me@x.com", "org-one")

        def swap_during_lookup(_token):
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            return _owner("me@x.com", "org-one")

        with patch("claude_swap.oauth.fetch_oauth_profile", swap_during_lookup):
            switcher.add_account()

        assert _tokens(switcher) == {"1": "at-b", "2": "at-a2"}

    @pytest.mark.parametrize(
        "meanwhile, rows",
        [
            ("same-account", {"1": "a@x.com", "2": "b@x.com", "4": "c@x.com"}),
            ("other-account",
             {"1": "a@x.com", "2": "b@x.com", "3": "d@x.com", "4": "c@x.com"}),
        ],
    )
    def test_add_takes_its_slot_from_the_list_as_it_is_after_the_lookup(
        self, temp_home, meanwhile, rows
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")
        looked_up = []

        def add_during_lookup(_token):
            if not looked_up:
                looked_up.append(True)
                other = ClaudeAccountSwitcher()
                if meanwhile == "same-account":
                    other.add_account(slot=4)
                else:
                    other.add_account_from_token("tok-d", "d@x.com")
            return _owner("c@x.com")

        with patch("claude_swap.oauth.fetch_oauth_profile", add_during_lookup):
            switcher.add_account()

        assert {num: row[0] for num, row in _rows(switcher).items()} == rows
        assert _tokens(switcher)["4"] == "at-c"

    def test_add_slot_refuses_when_the_account_got_a_slot_meanwhile(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")
        looked_up = []

        def add_during_lookup(_token):
            if not looked_up:
                looked_up.append(True)
                ClaudeAccountSwitcher().add_account(slot=4)
            return _owner("c@x.com")

        with patch("claude_swap.oauth.fetch_oauth_profile", add_during_lookup), \
             pytest.raises(ClaudeSwitchError, match="Slot 4 now holds c@x.com"):
            switcher.add_account(slot=5)

        assert sorted(_rows(switcher)) == ["1", "2", "4"]

    @pytest.mark.parametrize(
        "tag, email, refusal",
        [
            ("c", "z@x.com", "active account changed"),
            ("c2", "c@x.com", "credential rotated"),
        ],
        ids=["relabelled", "rotated"],
    )
    def test_add_checks_the_live_login_again_under_the_lock(
        self, temp_home, tag, email, refusal
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")
        taken = []

        class LandsFirst(FileLock):
            def __enter__(self):
                taken.append(True)
                if len(taken) == 2:  # the write's lock; the backfill's is first
                    _sign_in(temp_home, tag, email)
                return super().__enter__()

        with patch("claude_swap.switcher.FileLock", LandsFirst), \
             pytest.raises(ConfigError, match=refusal):
            switcher.add_account()

        assert sorted(_rows(switcher)) == ["1", "2"]

    def test_add_slot_refuses_an_account_added_during_the_question(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")
        meanwhile = {}

        def add_elsewhere_then_yes(_prompt):
            ClaudeAccountSwitcher().add_account(slot=4)
            meanwhile.update(switcher._get_sequence_data())
            return "y"

        refusal = ""
        with patch("builtins.input", add_elsewhere_then_yes):
            try:
                switcher.add_account(slot=2)  # taken by b@x.com, so it asks
            except ClaudeSwitchError as refused:
                refusal = str(refused)

        assert _rows(switcher) == {
            "1": ("a@x.com", ""), "2": ("b@x.com", ""), "4": ("c@x.com", ""),
        }
        assert _tokens(switcher) == {"1": "at-a", "2": "at-b", "4": "at-c"}
        assert switcher._get_sequence_data() == meanwhile
        assert "Slot 4 now holds c@x.com" in refusal

    def test_add_refuses_an_alias_taken_during_the_lookup(self, temp_home):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "a2", "a@x.com")
        meanwhile = {}

        def alias_during_lookup(_token):
            ClaudeAccountSwitcher().set_alias("2", "dev")
            meanwhile.update(switcher._get_sequence_data())
            return _owner("a@x.com")

        with patch("claude_swap.oauth.fetch_oauth_profile", alias_during_lookup), \
             pytest.raises(ValidationError, match="already used by account 2"):
            switcher.add_account(alias="dev")

        assert switcher._get_sequence_data() == meanwhile
        assert _tokens(switcher) == {"1": "at-a", "2": "at-b"}

    @pytest.mark.parametrize("slot", [None, 2])
    def test_add_holds_the_lock_to_write_and_not_to_ask(self, temp_home, slot):
        switcher = _managing(_TWO_ORGS)
        data = switcher._get_sequence_data()
        del data["accounts"]["1"]["organizationUuid"]  # so add backfills it
        switcher._write_json(switcher.sequence_file, data)
        _sign_in(temp_home, "c", "c@x.com")
        free_while_asking, held_while_writing = [], []
        write_json = switcher._write_json

        def answer(_prompt):
            free_while_asking.append(_lock_is_free(switcher))
            return "y"

        def look_up(_token):
            free_while_asking.append(_lock_is_free(switcher))
            return _owner("c@x.com")

        def write(path, data):
            if path == switcher.sequence_file:
                held_while_writing.append(not _lock_is_free(switcher))
            write_json(path, data)

        with patch("builtins.input", answer), \
             patch("claude_swap.oauth.fetch_oauth_profile", look_up), \
             patch.object(switcher, "_write_json", write):
            switcher.add_account(slot=slot)

        # The server is asked either way; naming the taken slot 2 also asks.
        assert free_while_asking == [True] * (1 if slot is None else 2)
        assert held_while_writing and all(held_while_writing)
        assert _rows(switcher)["1"] == ("me@x.com", "org-one")


def _state(switcher) -> tuple:
    rows = _rows(switcher)
    return (
        switcher._get_sequence_data(),
        _tokens(switcher),
        {num: switcher._read_account_config(num, rows[num][0]) for num in rows},
    )


_OCCUPANTS = {"another-email": ("b@x.com", ""), "same-email": ("a@x.com", "org-two")}


def _move_onto(temp_home, occupant: str) -> ClaudeAccountSwitcher:
    """a@x.com in slot 1, signed in again, about to move onto slot 2."""
    switcher = _managing(
        {"1": ("a", "a@x.com", ""), "2": ("b", *_OCCUPANTS[occupant])}
    )
    _sign_in(temp_home, "a2", "a@x.com")
    return switcher


def _running(slot: str, pids: list[int]):
    """Find ``pids`` running in slot ``slot``'s session profile, and nothing in
    any other."""

    def scan(session_dir):
        found = pids if session_dir.name.startswith(f"{slot}-") else []
        return [
            ClaudeSession(pid, "", "", 0, "interactive", "cli") for pid in found
        ], 0

    return patch("claude_swap.session.scan_live_sessions", scan)


def _spoil_config(switcher, num: str, email: str) -> Path:
    """Leave a config backup that cannot be decoded under the slot key."""
    path = switcher.configs_dir / f".claude-config-{num}-{email}.json"
    path.write_bytes(b"\xff")
    return path


class TestAddSlotDeletesNothingEarly:
    """Both add commands remove what was there only once the new slot stands."""

    def test_a_refused_cleanup_logs_only_the_first_line_of_the_refusal(
        self, temp_home, caplog
    ):
        switcher = _move_onto(temp_home, "same-email")
        published = []
        write_json = switcher._write_json

        def write(path, data):
            write_json(path, data)
            published.append(True)

        def refuse_after_publishing(num, email, action):
            if published:
                raise SessionError("A session is live.\nPID 1: a private title")

        with patch.object(switcher, "_write_json", write), patch.object(
            switcher, "_ensure_no_live_session", refuse_after_publishing
        ):
            switcher.add_account(slot=2, assume_yes=True)

        lines = [
            r.getMessage() for r in caplog.records
            if r.getMessage().startswith("Stale backup left")
        ]
        assert lines
        assert all(line.endswith("): A session is live.") for line in lines)

    @pytest.mark.parametrize("occupant", list(_OCCUPANTS))
    def test_a_failed_list_write_leaves_both_slots_as_they_were(
        self, temp_home, occupant
    ):
        switcher = _move_onto(temp_home, occupant)
        before = _state(switcher)

        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError):
            switcher.add_account(slot=2, assume_yes=True)

        assert _state(switcher) == before

    def test_a_failed_add_into_a_free_slot_leaves_no_files(self, temp_home):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")

        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError):
            switcher.add_account(slot=5)

        assert switcher._read_account_credentials("5", "c@x.com") == ""
        assert switcher._read_account_config("5", "c@x.com") == ""

    def test_a_failed_add_token_keeps_the_occupant(self, temp_home):
        switcher = _managing(_TWO)
        before = _state(switcher)

        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError):
            switcher.add_account_from_token(
                "tok-c", "c@x.com", slot=2, assume_yes=True
            )

        assert _state(switcher) == before

    def test_a_failed_add_token_keeps_the_old_slot(self, temp_home):
        switcher = _managing(_TWO)
        before = _state(switcher)

        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError):
            switcher.add_account_from_token("tok-a", "a@x.com", slot=5)

        assert _state(switcher) == before

    def test_nothing_of_a_same_email_occupant_stays_under_the_new_login(
        self, temp_home
    ):
        switcher = _move_onto(temp_home, "same-email")
        profile = switcher._session_dir("2", "a@x.com")
        profile.mkdir(parents=True)

        switcher.add_account(slot=2, assume_yes=True)

        assert _rows(switcher) == {"2": ("a@x.com", "")}
        assert _tokens(switcher) == {"2": "at-a2"}
        assert switcher._store._read_previous_backup("2", "a@x.com") == ""
        assert not profile.exists()
        assert switcher._read_account_config("1", "a@x.com") == ""

    def test_an_occupant_whose_login_cannot_be_kept_aside_is_not_overwritten(
        self, temp_home
    ):
        switcher = _move_onto(temp_home, "same-email")
        before = _state(switcher)
        read = switcher._read_account_credentials_ex

        def locked(num, email, **kwargs):
            return ("", True) if num == "2" else read(num, email, **kwargs)

        with patch.object(switcher, "_read_account_credentials_ex", locked), \
             pytest.raises(ConfigError, match="could not be read"):
            switcher.add_account(slot=2, assume_yes=True)

        assert _state(switcher) == before

    @pytest.mark.parametrize(
        "held, added",
        [
            ("a@x.com", "a@x.com"),
            ("me+work@x.com", "me_work@x.com"),
            # One directory where the file system ignores case.
            ("Me+work@x.com", "me_work@x.com"),
        ],
        ids=["same-email", "same-profile-name", "profile-name-but-for-case"],
    )
    def test_an_occupant_sharing_the_profile_keeps_the_login_its_session_rotated(
        self, temp_home, held, added
    ):
        switcher = _managing(
            {"1": ("a", "a@x.com", ""), "2": ("b", held, "org-two")}
        )
        _sign_in(temp_home, "a2", added)
        profile = switcher._session_dir("2", held)
        profile.mkdir(parents=True)
        (profile / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "at-b2", "refreshToken": "rt-b2",
            "expiresAt": int(time.time() * 1000) + 3_600_000,
        }}))
        (profile / ".claude.json").write_text(_login_config(held, "org-two"))

        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError):
            switcher.add_account(slot=2, assume_yes=True)

        assert _tokens(switcher) == {"1": "at-a", "2": "at-b2"}

    def test_a_failed_refresh_of_its_own_slot_keeps_the_new_login(
        self, temp_home
    ):
        switcher = _move_onto(temp_home, "same-email")  # a@x.com holds slot 1

        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError):
            switcher.add_account(slot=1)

        assert _tokens(switcher) == {"1": "at-a2", "2": "at-b"}

    def test_a_restore_that_fails_too_keeps_the_occupant_aside_and_says_so(
        self, temp_home, capsys
    ):
        switcher = _move_onto(temp_home, "same-email")
        write, writes = switcher._write_account_credentials, []

        def only_the_first(*args):
            writes.append(True)
            if len(writes) > 1:
                raise OSError("still full")
            write(*args)

        with patch.object(switcher, "_write_account_credentials", only_the_first), \
             patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError, match="^full$"):
            switcher.add_account(slot=2, assume_yes=True)

        kept = switcher._store._read_previous_backup("2", "a@x.com")
        assert oauth.extract_access_token(kept) == "at-b"
        assert "cswap login 2" in capsys.readouterr().out

    def test_an_occupant_that_differs_only_in_letter_case_is_refused(
        self, temp_home
    ):
        # Their backup file names are one file where the file system ignores case.
        switcher = _managing({"1": ("a", "a@x.com", ""), "2": ("b", "B@x.com", "")})
        before = _state(switcher)

        with pytest.raises(ConfigError, match="only in letter case"):
            switcher.add_account_from_token(
                "tok-c", "b@x.com", slot=2, assume_yes=True
            )

        assert _state(switcher) == before

    def test_a_refresh_of_its_own_slot_replaces_an_undecodable_config(
        self, temp_home
    ):
        switcher = _move_onto(temp_home, "another-email")  # a@x.com holds slot 1
        _spoil_config(switcher, "1", "a@x.com")

        switcher.add_account(slot=1)

        assert _tokens(switcher) == {"1": "at-a2", "2": "at-b"}

    def test_a_same_email_occupant_with_an_undecodable_config_is_refused(
        self, temp_home
    ):
        switcher = _move_onto(temp_home, "same-email")
        config = _spoil_config(switcher, "2", "a@x.com")
        before = switcher._get_sequence_data(), _tokens(switcher)

        with pytest.raises(ConfigError, match="could not be read"):
            switcher.add_account(slot=2, assume_yes=True)

        assert (switcher._get_sequence_data(), _tokens(switcher)) == before
        assert config.read_bytes() == b"\xff"

    def test_an_undecodable_leftover_config_does_not_stop_an_add(self, temp_home):
        switcher = _managing(_TWO)
        _spoil_config(switcher, "5", "c@x.com")  # no account names it
        _sign_in(temp_home, "c", "c@x.com")

        switcher.add_account(slot=5)

        assert _tokens(switcher)["5"] == "at-c"

    def test_a_failed_add_over_an_unread_key_says_a_backup_stayed(
        self, temp_home, capsys
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")
        read = switcher._read_account_credentials_ex

        def locked(num, email, **kwargs):
            return ("", True) if num == "5" else read(num, email, **kwargs)

        with patch.object(switcher, "_read_account_credentials_ex", locked), \
             patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError, match="^full$"):
            switcher.add_account(slot=5)

        assert "backup of slot 5 could not be removed" in capsys.readouterr().out
        assert switcher._read_account_credentials("5", "c@x.com")
        assert switcher._read_account_config("5", "c@x.com") == ""

    def test_a_failed_add_whose_login_cannot_be_deleted_says_so(
        self, temp_home, capsys
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")
        unlink = Path.unlink

        def stuck(path, *args, **kwargs):
            if path.name == ".creds-5-c@x.com.enc":
                raise PermissionError("stuck")
            unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", stuck), \
             patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             pytest.raises(OSError, match="^full$"):
            switcher.add_account(slot=5)

        assert "backup of slot 5 could not be removed" in capsys.readouterr().out
        assert switcher._read_account_config("5", "c@x.com") == ""


class TestAddAfterTheListIsWritten:
    """A failure past the point where the account list names the new slot."""

    @pytest.mark.parametrize("readable", [True, False], ids=["read", "unreadable"])
    def test_an_interrupted_list_write_keeps_the_new_login(
        self, temp_home, capsys, readable
    ):
        switcher = _move_onto(temp_home, "same-email")
        write, read = switcher._write_json, switcher._get_sequence_data
        written = []

        def write_then_interrupt(path, data):
            write(path, data)
            if path == switcher.sequence_file:
                written.append(True)
                raise KeyboardInterrupt

        def read_back():
            if written and not readable:
                raise ConfigError("unreadable")
            return read()

        with patch.object(switcher, "_write_json", write_then_interrupt), \
             patch.object(switcher, "_get_sequence_data", read_back), \
             patch.object(switcher._logger, "error") as logged, \
             pytest.raises(KeyboardInterrupt):
            switcher.add_account(slot=2, assume_yes=True)

        out = capsys.readouterr().out
        assert _rows(switcher) == {"2": ("a@x.com", "")}
        assert _tokens(switcher) == {"2": "at-a2"}
        assert logged.called is not readable
        assert ("check which account slot 2 names" in out) is not readable

    def test_a_failure_before_the_list_write_restores_without_reading_it(
        self, temp_home
    ):
        switcher = _move_onto(temp_home, "same-email")
        before = _state(switcher)
        write, read = switcher._write_account_config, switcher._get_sequence_data
        failed = []

        def full_once(*args):
            if not failed:
                failed.append(True)
                raise OSError("full")
            write(*args)

        def read_back():
            if failed:
                raise ConfigError("unreadable")
            return read()

        with patch.object(switcher, "_write_account_config", full_once), \
             patch.object(switcher, "_get_sequence_data", read_back), \
             pytest.raises(OSError, match="^full$"):
            switcher.add_account(slot=2, assume_yes=True)

        assert _state(switcher) == before

    def test_a_session_started_during_the_add_keeps_its_profile(self, temp_home):
        switcher = _move_onto(temp_home, "same-email")
        profile = switcher._session_dir("2", "a@x.com")
        profile.mkdir(parents=True)
        write, live = switcher._write_json, []

        def write_then_start(path, data):
            write(path, data)
            live.append(4242)

        with patch.object(switcher, "_write_json", write_then_start), \
             _running("2", live):
            switcher.add_account(slot=2, assume_yes=True)

        assert profile.exists()
        assert _tokens(switcher) == {"2": "at-a2"}

    @pytest.mark.parametrize("failing", ["_prune_mappings", "clear_dead_token"])
    def test_a_cleanup_that_fails_does_not_fail_the_add(
        self, temp_home, capsys, failing
    ):
        switcher = _move_onto(temp_home, "another-email")
        switcher._usage_store.record(
            {"2": FetchRecord(error="invalid_grant")}, {"2": ("a@x.com", "")}
        )
        owner = switcher if failing == "_prune_mappings" else switcher._usage_store

        with patch.object(owner, failing, side_effect=LockError("busy")):
            switcher.add_account(slot=2, assume_yes=True)

        out = capsys.readouterr().out
        assert "Added" in out
        assert out.count("re-login needed") == (failing == "clear_dead_token")

    def test_a_slot_listed_for_another_email_gets_no_sign_in_advice(
        self, temp_home, capsys
    ):
        switcher = _move_onto(temp_home, "another-email")
        with patch.object(switcher, "_write_json", side_effect=OSError("full")), \
             patch.object(
                 switcher, "_delete_account_credentials_strict",
                 side_effect=OSError("still full"),
             ), \
             pytest.raises(OSError, match="^full$"):
            switcher.add_account(slot=2, assume_yes=True)

        out = capsys.readouterr().out
        assert "cswap login 2" not in out
        assert "backup of slot 2 could not be removed" in out


class TestQuestionGoneStale:
    """What a question showed is checked against the list read under the lock."""

    def test_a_slot_that_is_not_what_the_caller_showed_is_refused(self, temp_home):
        switcher = _managing(_TWO)
        before = switcher._get_sequence_data(), _tokens(switcher)

        with pytest.raises(ClaudeSwitchError, match="Slot 2 now holds b@x.com"):
            switcher.remove_account(
                "2", assume_yes=True,
                shown={"email": "a@x.com", "organizationUuid": ""},
            )

        assert (switcher._get_sequence_data(), _tokens(switcher)) == before

    def test_a_slot_that_is_still_what_the_caller_showed_is_removed(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        switcher.remove_account(
            "2", assume_yes=True,
            shown={"email": "b@x.com", "organizationUuid": ""},
        )

        assert sorted(_rows(switcher)) == ["1"]

    def test_an_account_id_filled_during_the_question_changes_nothing(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        _set_uuid(switcher, "2", "")

        def fill_then_yes(_prompt):
            ClaudeAccountSwitcher().backfill_account_uuid("2", "uuid-late")
            return "y"

        with patch("builtins.input", fill_then_yes):
            switcher.remove_account("2")

        assert sorted(_rows(switcher)) == ["1"]

    def test_another_account_id_in_the_slot_is_refused_naming_both(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        def reassign_then_yes(_prompt):
            _set_uuid(ClaudeAccountSwitcher(), "2", "uuid-new")
            return "y"

        with patch("builtins.input", reassign_then_yes), \
             pytest.raises(ClaudeSwitchError) as refused:
            switcher.remove_account("2")

        assert "account id uuid-new" in str(refused.value)
        assert "account id uuid-b@x.com" in str(refused.value)
        assert sorted(_rows(switcher)) == ["1", "2"]

    def test_the_row_a_dialog_shows_carries_the_account_id(self, temp_home):
        """The TUI and the menu bar hand over the snapshot's row."""
        switcher = _managing(_TWO)
        shown = next(
            acc.row
            for acc in switcher.accounts_snapshot(fetch=set()).accounts
            if acc.number == "2"
        )
        _set_uuid(ClaudeAccountSwitcher(), "2", "uuid-new")

        with pytest.raises(ClaudeSwitchError, match="account id uuid-new"):
            switcher.remove_account("2", assume_yes=True, shown=shown)

        assert sorted(_rows(switcher)) == ["1", "2"]

    def test_add_token_refuses_a_slot_that_is_not_what_the_caller_showed(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        before = _state(switcher)

        with pytest.raises(ClaudeSwitchError, match="Slot 2 now holds b@x.com"):
            switcher.add_account_from_token(
                "tok-d", "d@x.com", slot=2, assume_yes=True, shown={}
            )

        assert _state(switcher) == before

    def test_a_slot_that_is_still_what_the_caller_showed_is_written(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        switcher.add_account_from_token(
            "tok-d", "d@x.com", slot=2, assume_yes=True,
            shown={"email": "b@x.com", "organizationUuid": ""},
        )

        assert _tokens(switcher) == {"1": "at-a", "2": "tok-d"}

    def test_an_account_list_removed_during_the_question_is_refused(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        def purge_then_yes(_prompt):
            shutil.rmtree(switcher.backup_dir)
            return "y"

        with patch("builtins.input", purge_then_yes), \
             pytest.raises(ConfigError, match="account list was removed"):
            switcher.add_account_from_token("tok-d", "d@x.com", slot=2)

    def test_add_token_refuses_an_account_list_removed_before_the_question(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        migrate = switcher._migrate_org_fields

        def migrate_then_remove():
            migrate()
            switcher.sequence_file.unlink()

        with patch.object(switcher, "_migrate_org_fields", migrate_then_remove), \
             pytest.raises(ConfigError, match="account list was removed"):
            switcher.add_account_from_token("tok-d", "d@x.com", slot=2)

    def test_add_token_refuses_when_its_own_slot_was_emptied_meanwhile(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        def remove_then_yes(_prompt):
            ClaudeAccountSwitcher().remove_account("1", assume_yes=True)
            return "y"

        with patch("builtins.input", remove_then_yes), \
             pytest.raises(ClaudeSwitchError, match="Slot 1 now holds no account"):
            switcher.add_account_from_token("tok-a", "a@x.com", slot=2)

        assert _rows(switcher) == {"2": ("b@x.com", "")}
        assert _tokens(switcher) == {"2": "at-b"}

    def test_add_token_refuses_another_account_id_in_the_slot_naming_both(
        self, temp_home
    ):
        switcher = _managing(_TWO)

        def reassign_then_yes(_prompt):
            _set_uuid(ClaudeAccountSwitcher(), "2", "uuid-new")
            return "y"

        with patch("builtins.input", reassign_then_yes), \
             pytest.raises(ClaudeSwitchError) as refused:
            switcher.add_account_from_token("tok-c", "c@x.com", slot=2)

        assert "account id uuid-new" in str(refused.value)
        assert "account id uuid-b@x.com" in str(refused.value)
        assert _tokens(switcher) == {"1": "at-a", "2": "at-b"}

    def test_add_token_refusal_tells_two_organizations_of_one_name_apart(
        self, temp_home
    ):
        switcher = _managing(_TWO_ORGS)
        data = switcher._get_sequence_data()
        for row in data["accounts"].values():
            row["organizationName"] = "Acme"
        switcher._write_json(switcher.sequence_file, data)

        def swap_then_yes(_prompt):
            ClaudeAccountSwitcher().swap_accounts("1", "2")
            return "y"

        with patch("builtins.input", swap_then_yes), \
             pytest.raises(ClaudeSwitchError) as refused:
            switcher.add_account_from_token("tok-c", "c@x.com", slot=1)

        assert (
            "Slot 1 now holds me@x.com [Acme] (organization id org-two); "
            "it held me@x.com [Acme] (organization id org-one)"
        ) in str(refused.value)

    def test_add_refuses_an_account_list_removed_during_the_question(
        self, temp_home
    ):
        switcher = _managing(_TWO)
        _sign_in(temp_home, "c", "c@x.com")

        def purge_then_yes(_prompt):
            shutil.rmtree(switcher.backup_dir)
            return "y"

        with patch("builtins.input", purge_then_yes), \
             pytest.raises(ConfigError, match="account list was removed"):
            switcher.add_account(slot=2)


class TestPurgeLegacyCleanup:
    """``purge`` must remove a stale legacy directory if it ever reappears.

    Migration normally consumes the legacy path on init, but a partial
    pre-migration state or external recreation could leave it behind.
    Purge is the user's last-resort "remove everything" hammer, so it must
    cover that case explicitly.
    """

    def _ensure_linux_layout(self, monkeypatch):
        # Tests must observe the post-migration two-path world. On macOS in
        # CI the backup root and the legacy root are the same directory, so
        # there's nothing distinct to clean — pin to LINUX semantics.
        monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))

    def _make_switcher_then_recreate_legacy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[ClaudeAccountSwitcher, Path, Path]:
        """Construct a switcher with no legacy present, then recreate it.

        Mirrors the realistic state where migration completed (or never had
        anything to migrate) and a stale legacy directory subsequently
        reappeared — e.g. a user manually backing up to the old path, or a
        third-party tool restoring a snapshot.
        """
        from claude_swap.paths import get_backup_root, get_legacy_backup_root

        self._ensure_linux_layout(monkeypatch)
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)

        # Instantiate while legacy is absent → init succeeds.
        switcher = ClaudeAccountSwitcher()

        # Now legacy reappears after init.
        legacy = get_legacy_backup_root()
        legacy.mkdir(parents=True, exist_ok=True)
        return switcher, backup_dir, legacy

    def test_purge_removes_stale_legacy_directory(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        switcher, backup_dir, legacy = self._make_switcher_then_recreate_legacy(monkeypatch)
        (legacy / "ghost.txt").write_text("should be removed")

        with patch("builtins.input", return_value="y"):
            switcher.purge()

        assert not legacy.exists()
        assert not backup_dir.exists()

    def test_purge_prompt_lists_legacy_when_present(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        switcher, backup_dir, legacy = self._make_switcher_then_recreate_legacy(monkeypatch)

        with patch("builtins.input", return_value="n"):
            switcher.purge()

        out = capsys.readouterr().out
        assert str(backup_dir) in out
        assert str(legacy) in out

    def test_purge_prompt_omits_legacy_when_absent(
        self, temp_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        from claude_swap.paths import get_backup_root, get_legacy_backup_root

        self._ensure_linux_layout(monkeypatch)
        backup_dir = get_backup_root()
        backup_dir.mkdir(parents=True, exist_ok=True)
        legacy = get_legacy_backup_root()
        assert not legacy.exists()

        switcher = ClaudeAccountSwitcher()
        with patch("builtins.input", return_value="n"):
            switcher.purge()

        out = capsys.readouterr().out
        assert "Legacy backup directory" not in out


class TestPurgeQuarantineWarning:
    """``purge`` removes the whole backup directory, and the history-migration
    quarantine tree lives inside it.

    Those files are the losing half of a collided transcript -- the only copy
    left of it anywhere, since the merge that produced them deliberately
    refuses to delete. The confirm prompt lists credentials and profiles and
    reassures the user that their Claude Code login is safe; it must not stay
    silent about the one thing purge destroys that nothing can recreate.
    """

    def _quarantine(self, switcher: ClaudeAccountSwitcher, count: int) -> Path:
        run_dir = (
            switcher.backup_dir / "history-conflicts" / "2026-07-27T12-00-00"
        )
        losers = run_dir / "profile" / "-home-user-app"
        losers.mkdir(parents=True)
        for i in range(count):
            (losers / f"{i}.jsonl").write_text("the other half\n")
        return run_dir

    def test_prompt_names_the_quarantined_transcripts(
        self, temp_home: Path, capsys
    ):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        run_dir = self._quarantine(switcher, 3)

        with patch("builtins.input", return_value="n"):
            switcher.purge()

        out = capsys.readouterr().out
        assert "history-conflicts" in out
        assert "3" in out
        assert "only" in out.lower()  # "the only remaining copy"
        assert run_dir.exists()  # declined, so nothing was removed

    def test_prompt_omits_the_bullet_when_the_tree_is_empty(
        self, temp_home: Path, capsys
    ):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        # A migration that ran without collisions leaves the dir behind with
        # nothing in it -- no warning to give.
        (switcher.backup_dir / "history-conflicts" / "2026-07-27T12-00-00").mkdir(
            parents=True
        )

        with patch("builtins.input", return_value="n"):
            switcher.purge()

        assert "history-conflicts" not in capsys.readouterr().out

    def test_purge_still_removes_the_quarantine_tree(self, temp_home: Path):
        """The warning is the fix, not a behavior change: purge is the user's
        "remove everything" hammer and still removes everything."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        run_dir = self._quarantine(switcher, 1)

        with patch("builtins.input", return_value="y"):
            switcher.purge()

        assert not run_dir.exists()

    def test_purge_leaves_the_shared_history_lock(self, temp_home: Path):
        """The lock in ``~/.claude`` is shared with every cswap store using
        this home. Unlinking it under a launch that holds it lets the next
        one take a fresh copy at the same time, so purge must not tidy it
        away with the rest."""
        from claude_swap.session import MIGRATION_LOCK

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        lock = temp_home / ".claude" / MIGRATION_LOCK
        lock.touch()

        with patch("builtins.input", return_value="y"):
            switcher.purge()

        assert not switcher.backup_dir.exists()  # purge did run
        assert lock.exists()


class TestAddAccountFromToken:
    """Tests for add_account_from_token (--add-token flow)."""

    def _make_switcher(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        return switcher

    @pytest.mark.parametrize("stdin", ["closed", "ended"])
    def test_an_overwrite_question_with_no_answer_is_an_error(
        self, temp_home, monkeypatch, stdin
    ):
        switcher = _managing(_TWO)
        before = _state(switcher)
        if stdin == "closed":
            monkeypatch.setattr(sys, "stdin", None)  # input() raises RuntimeError
        else:
            monkeypatch.setattr("builtins.input", MagicMock(side_effect=EOFError))

        with pytest.raises(ClaudeSwitchError) as refused:
            switcher.add_account_from_token("tok-d", "d@x.com", slot=2)

        assert str(refused.value) == (
            "Nothing was changed: this add needs a yes, and no answer could be read."
        )
        assert _state(switcher) == before

    def test_ctrl_c_at_the_overwrite_question_cancels(self, temp_home, capsys):
        switcher = _managing(_TWO)
        before = _state(switcher)

        with patch("builtins.input", side_effect=KeyboardInterrupt):
            switcher.add_account_from_token("tok-d", "d@x.com", slot=2)

        assert "Cancelled" in capsys.readouterr().out
        assert _state(switcher) == before

    def test_basic_add_stores_account(self, temp_home, capsys):
        """A valid token + email should store the account and print 'Added'."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials") as mock_creds, \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("sk-ant-oat01-abc", "user@example.com")

        data = switcher._get_sequence_data()
        assert "1" in data["accounts"]
        assert data["accounts"]["1"]["email"] == "user@example.com"
        assert 1 in data["sequence"]
        out = capsys.readouterr().out
        assert "Added" in out
        assert "user@example.com" in out

    def test_credentials_blob_format(self, temp_home):
        """Stored credentials must wrap the token in claudeAiOauth and seed default scopes."""
        switcher = self._make_switcher(temp_home)
        stored_creds = None

        def capture_creds(num, email, creds):
            nonlocal stored_creds
            stored_creds = creds

        with patch.object(switcher, "_write_account_credentials", side_effect=capture_creds), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("mytoken", "user@example.com")

        oauth_blob = json.loads(stored_creds)["claudeAiOauth"]
        assert oauth_blob["accessToken"] == "mytoken"
        assert oauth_blob["scopes"] == list(SETUP_TOKEN_SCOPES)

    def test_config_blob_contains_email(self, temp_home):
        """Stored config must contain oauthAccount.emailAddress."""
        switcher = self._make_switcher(temp_home)
        stored_config = None

        def capture_config(num, email, cfg):
            nonlocal stored_config
            stored_config = cfg

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config", side_effect=capture_config):
            switcher.add_account_from_token("mytoken", "user@example.com")

        cfg = json.loads(stored_config)
        assert cfg["oauthAccount"]["emailAddress"] == "user@example.com"

    def test_explicit_slot(self, temp_home):
        """--slot should place the account in the specified slot."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok", "user@example.com", slot=7)

        data = switcher._get_sequence_data()
        assert "7" in data["accounts"]
        assert "1" not in data["accounts"]
        assert 7 in data["sequence"]

    def test_slot_refresh_preserves_alias_and_disabled(self, temp_home):
        """Re-running `add-token --slot N` when that slot's token expires is a
        refresh of the same account, so the alias and the park the user set on
        the slot must outlive the old token."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v1", slot=3)

        switcher.set_alias("3", "ci")
        switcher.set_account_disabled("3", True)

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v2", slot=3)

        record = switcher._get_sequence_data()["accounts"]["3"]
        assert record.get("alias") == "ci"
        assert record.get("disabled") is True

    def test_slot_migration_preserves_alias_and_disabled(self, temp_home):
        """Moving a token account to another slot with --slot carries its
        alias and its disabled flag along with it."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v1", slot=3)

        email = switcher._get_sequence_data()["accounts"]["3"]["email"]
        switcher.set_alias("3", "ci")
        switcher.set_account_disabled("3", True)

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"), \
             patch.object(switcher, "_delete_account_files"):
            switcher.add_account_from_token("token-v1", email, slot=6)

        data = switcher._get_sequence_data()
        assert "3" not in data["accounts"]
        assert data["accounts"]["6"].get("alias") == "ci"
        assert data["accounts"]["6"].get("disabled") is True

    def test_displacing_a_different_account_does_not_inherit_its_state(
        self, temp_home,
    ):
        """Overwriting an occupied slot ends that slot's lineage; the new
        account must not pick up the displaced one's alias or park."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v1", "old@example.com", slot=4)

        switcher.set_alias("4", "ci")
        switcher.set_account_disabled("4", True)

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"), \
             patch.object(switcher, "_delete_account_files"):
            switcher.add_account_from_token(
                "token-v2", "new@example.com", slot=4, assume_yes=True,
            )

        record = switcher._get_sequence_data()["accounts"]["4"]
        assert record["email"] == "new@example.com"
        assert "alias" not in record
        assert "disabled" not in record

    def test_update_in_place_same_email(self, temp_home, capsys):
        """Calling add_account_from_token again for the same email refreshes in place."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v1", "user@example.com")
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v2", "user@example.com")

        data = switcher._get_sequence_data()
        assert len(data["accounts"]) == 1
        out = capsys.readouterr().out
        assert "Updated token" in out

    def test_update_in_place_writes_scopes(self, temp_home):
        """Refreshing an existing account in place must also seed default scopes."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v1", "user@example.com")

        stored_creds = None

        def capture_creds(num, email, creds):
            nonlocal stored_creds
            stored_creds = creds

        with patch.object(switcher, "_write_account_credentials", side_effect=capture_creds), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v2", "user@example.com")

        oauth_blob = json.loads(stored_creds)["claudeAiOauth"]
        assert oauth_blob["accessToken"] == "token-v2"
        assert oauth_blob["scopes"] == list(SETUP_TOKEN_SCOPES)

    def test_update_in_place_clears_quarantine(self, temp_home):
        """Refreshing a token in place must lift the dead-token quarantine, so a
        stale strike doesn't leave the account stuck at 're-login needed' and
        never fetching the new token (mirrors add_account)."""
        from claude_swap.usage_store import FetchRecord
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v1", "user@example.com")

        identity = ("user@example.com", "")
        switcher._usage_store.record(
            {"1": FetchRecord(error="invalid_grant")}, {"1": identity}
        )
        assert switcher._usage_store.entries({"1": identity})["1"].token_dead()

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("token-v2", "user@example.com")

        assert not switcher._usage_store.entries({"1": identity})["1"].token_dead()

    def test_new_write_clears_stale_quarantine(self, temp_home):
        """Writing a fresh credential into a slot whose lingering usage row still
        carries a dead-token strike (same identity) must start it clean."""
        from claude_swap.usage_store import FetchRecord
        switcher = self._make_switcher(temp_home)
        identity = ("user@example.com", "")
        switcher._usage_store.record(
            {"5": FetchRecord(error="invalid_grant")}, {"5": identity}
        )
        assert switcher._usage_store.entries({"5": identity})["5"].token_dead()

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok", "user@example.com", slot=5)

        assert not switcher._usage_store.entries({"5": identity})["5"].token_dead()

    def test_update_in_place_rejects_inconsistent_metadata(self, temp_home):
        """Never write account-None-* credentials if sequence lookup is corrupt."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_account_exists", return_value=True), \
             patch.object(switcher, "_write_account_credentials") as write_creds, \
             pytest.raises(ConfigError, match="metadata.*inconsistent"):
            switcher.add_account_from_token("token-v2", "user@example.com")

        write_creds.assert_not_called()

    def test_invalid_email_raises(self, temp_home):
        """A malformed email should raise ValidationError."""
        switcher = self._make_switcher(temp_home)
        with pytest.raises(ValidationError, match="Invalid email"):
            switcher.add_account_from_token("tok", "not-an-email")

    def test_empty_token_raises(self, temp_home):
        """An empty token string should raise ValidationError."""
        switcher = self._make_switcher(temp_home)
        with pytest.raises(ValidationError, match="empty"):
            switcher.add_account_from_token("   ", "user@example.com")

    def test_stdin_token(self, temp_home, capsys):
        """Token='-' should read from stdin."""
        switcher = self._make_switcher(temp_home)
        import io
        fake_stdin = io.StringIO("stdin-token\n")
        with patch("sys.stdin", fake_stdin), \
             patch.object(switcher, "_write_account_credentials") as mock_creds, \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("-", "user@example.com")

        stored = mock_creds.call_args[0][2]
        oauth_blob = json.loads(stored)["claudeAiOauth"]
        assert oauth_blob["accessToken"] == "stdin-token"
        assert oauth_blob["scopes"] == list(SETUP_TOKEN_SCOPES)

    def test_slot_zero_raises(self, temp_home):
        """Slot 0 should raise ConfigError."""
        switcher = self._make_switcher(temp_home)
        with pytest.raises(ConfigError, match=">= 1"):
            switcher.add_account_from_token("tok", "user@example.com", slot=0)

    def test_sequence_sorted_after_add(self, temp_home):
        """Sequence must remain sorted when using an explicit slot."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok", "a@example.com", slot=5)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok", "b@example.com", slot=2)

        data = switcher._get_sequence_data()
        assert data["sequence"] == [2, 5]

    def test_default_email_when_omitted(self, temp_home, capsys):
        """Omitting email should synthesize setup-token-{slot}@token.local."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok")

        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "setup-token-1@token.local"
        out = capsys.readouterr().out
        assert "setup-token-1@token.local" in out

    def test_default_email_with_explicit_slot(self, temp_home):
        """Default email should derive from explicit --slot when one is given."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok", slot=7)

        data = switcher._get_sequence_data()
        assert data["accounts"]["7"]["email"] == "setup-token-7@token.local"

    def test_default_email_writes_to_config_blob(self, temp_home):
        """Defaulted email must propagate into the oauthAccount.emailAddress field."""
        switcher = self._make_switcher(temp_home)
        stored_config = None

        def capture_config(num, email, cfg):
            nonlocal stored_config
            stored_config = cfg

        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config", side_effect=capture_config):
            switcher.add_account_from_token("tok", slot=3)

        cfg = json.loads(stored_config)
        assert cfg["oauthAccount"]["emailAddress"] == "setup-token-3@token.local"

    def test_default_email_unique_per_slot(self, temp_home):
        """Two default-email registrations to different slots must coexist."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok-a", slot=4)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok-b", slot=8)

        data = switcher._get_sequence_data()
        emails = {data["accounts"][n]["email"] for n in ("4", "8")}
        assert emails == {
            "setup-token-4@token.local",
            "setup-token-8@token.local",
        }

    def test_explicit_email_not_overridden_by_default(self, temp_home):
        """Explicit --email must win over the auto-default."""
        switcher = self._make_switcher(temp_home)
        with patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_write_account_config"):
            switcher.add_account_from_token("tok", email="me@example.com", slot=2)

        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "me@example.com"

    @staticmethod
    def _held(switcher) -> dict:
        """Each slot's address and the credential its backup holds."""
        return {
            num: (row["email"], switcher._read_account_credentials(num, row["email"]))
            for num, row in switcher._get_sequence_data()["accounts"].items()
        }

    def test_add_token_without_a_slot_moves_and_replaces_nothing(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher.add_account_from_token("tok-3", slot=3)
        switcher.add_account_from_token("tok-4", slot=4)
        switcher.move_account("3", "1")
        switcher.move_account("4", "2")

        switcher.add_account_from_token("tok-new")

        assert {
            num: (email, oauth.extract_access_token(creds))
            for num, (email, creds) in self._held(switcher).items()
        } == {
            "1": ("setup-token-3@token.local", "tok-3"),
            "2": ("setup-token-4@token.local", "tok-4"),
            "5": ("setup-token-5@token.local", "tok-new"),
        }

    @pytest.mark.parametrize(
        "token, label",
        [("sk-ant-oat01-{}", "setup-token"), ("sk-ant-api03-{}", "api-key")],
    )
    def test_add_token_refuses_a_made_up_address_another_slot_uses(
        self, temp_home, token, label
    ):
        switcher = ClaudeAccountSwitcher()
        switcher.add_account_from_token(token.format("old"))
        switcher.add_account_from_token("tok-a", "a@x.com")
        switcher.swap_accounts("1", "2")
        before = switcher._get_sequence_data(), self._held(switcher)

        with patch("builtins.input", side_effect=AssertionError("asked")), \
             pytest.raises(ClaudeSwitchError) as refused:
            switcher.add_account_from_token(token.format("new"), slot=1)

        assert str(refused.value) == (
            f"Slot 2 already uses the address {label}-1@token.local; "
            "give an email (--email) to name this token."
        )
        assert (switcher._get_sequence_data(), self._held(switcher)) == before


class TestPurge:
    """Tests for purge cleanup."""

    def test_purge_removes_legacy_none_keychain_entry(self, temp_home):
        """Purge should clean account-None-* entries from older buggy runs — from
        the new security service and, best-effort, from the service the legacy
        keyring library used, both through ``security``."""
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.MACOS
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "user@example.com",
                    "uuid": "",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                }
            },
        })

        with patch("builtins.input", return_value="y"), \
             patch("claude_swap.switcher.macos_keychain") as mock_kc:
            switcher.purge()

        # New security service: account + legacy account-None both cleaned, then
        # the old claude-code service swept the same way (item_exists is truthy
        # on the mock, so every legacy item counts as present).
        mock_kc.delete_password.assert_has_calls([
            call("claude-swap", "account-1-user@example.com"),
            call("claude-swap", "account-None-user@example.com"),
            call("claude-code", "account-1-user@example.com"),
            call("claude-code", "account-None-user@example.com"),
        ])


# ---------------------------------------------------------------------------
# Issue #41: tolerate broken slots in switch/switch_to
# ---------------------------------------------------------------------------


class TestSwitchSkipsBrokenSlots:
    """Issue #41: --switch must skip slots whose stored creds or config are
    missing rather than aborting. --switch-to N must keep failing but with an
    actionable, accurate message."""

    def _setup(self, temp_home: Path) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        s._init_sequence_file()
        return s

    def _seed(
        self,
        s: ClaudeAccountSwitcher,
        num: int,
        email: str,
        creds: bool = True,
        config: bool = True,
    ) -> None:
        if creds:
            s._write_account_credentials(
                str(num),
                email,
                json.dumps({
                    "claudeAiOauth": {
                        "accessToken": f"sk-{num}",
                        "refreshToken": f"rt-{num}",
                    },
                }),
            )
        if config:
            s._write_account_config(
                str(num),
                email,
                json.dumps({
                    "oauthAccount": {
                        "emailAddress": email,
                        "accountUuid": f"uuid-{num}",
                    },
                }),
            )

        data = s._get_sequence_data() or {
            "activeAccountNumber": None,
            "lastUpdated": "",
            "sequence": [],
            "accounts": {},
        }
        data["accounts"][str(num)] = {
            "email": email,
            "uuid": f"uuid-{num}",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
            data["sequence"].sort()
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        s._write_json(s.sequence_file, data)

    def test_a_switch_onto_the_current_slot_rewrites_its_torn_config(
        self, temp_home: Path,
    ):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        get_credentials_path().write_text(
            s._read_account_credentials("1", "a@example.com")
        )
        get_global_config_path().write_text(json.dumps({"oauthAccount": {
            "emailAddress": "a@example.com", "accountUuid": "uuid-1",
        }}))
        s._write_account_config("1", "a@example.com", "{torn")

        s._perform_switch("1", emit_output=False)

        assert json.loads(s._read_account_config("1", "a@example.com"))

    def test_a_missing_login_is_named_before_a_torn_config(
        self, temp_home: Path,
    ):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com", creds=False)
        get_credentials_path().write_text(
            s._read_account_credentials("1", "a@example.com")
        )
        get_global_config_path().write_text(json.dumps({"oauthAccount": {
            "emailAddress": "a@example.com", "accountUuid": "uuid-1",
        }}))
        s._write_account_config("2", "b@example.com", "{torn")

        with pytest.raises(SwitchError, match="has no stored credentials"):
            s._perform_switch("2", emit_output=False)

    def test_account_is_switchable_helper(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com", creds=False)
        self._seed(s, 3, "c@example.com", config=False)

        assert s._account_is_switchable("1") is True
        assert s._account_is_switchable("2") is False
        assert s._account_is_switchable("3") is False
        # Stale sequence reference to a missing account record.
        assert s._account_is_switchable("99") is False

    def test_rotation_skips_broken_next_slot(self, temp_home: Path, capsys):
        """Three accounts, active=1, slot 2 broken — rotation must land on 3."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com", creds=False)
        self._seed(s, 3, "c@example.com")

        # Active account 1 is the live identity.
        live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-live-1",
            },
        })
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "a@example.com",
                "accountUuid": "uuid-1",
            },
        }))

        with patch.object(s, "list_accounts"):
            s.switch()

        out = capsys.readouterr().out
        assert "Skipping Account-2" in out

        data = s._get_sequence_data()
        assert data["activeAccountNumber"] == 3

    def test_rotation_no_valid_targets_returns_without_error(
        self, temp_home: Path, capsys
    ):
        """All non-active slots are broken — print a message, no exception."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com", creds=False)

        live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-live-1",
            },
        })
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "a@example.com",
                "accountUuid": "uuid-1",
            },
        }))

        s.switch()  # must not raise

        out = capsys.readouterr().out
        assert "Skipping Account-2" in out
        assert "No other accounts have valid" in out

        # Active account unchanged.
        data = s._get_sequence_data()
        assert data["activeAccountNumber"] == 1

    def test_switch_to_missing_credentials_actionable_error(self, temp_home: Path):
        """switch_to a broken target raises with the new credentials message."""
        from claude_swap.exceptions import SwitchError

        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com", creds=False)

        live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-live-1",
            },
        })
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "a@example.com",
                "accountUuid": "uuid-1",
            },
        }))

        with pytest.raises(
            SwitchError,
            match=r"has no stored credentials\. Sign in again with: cswap login 2",
        ):
            s.switch_to("2")

    def test_switch_to_missing_config_actionable_error(self, temp_home: Path):
        """switch_to a target with creds but no config raises a distinct error."""
        from claude_swap.exceptions import SwitchError

        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com", config=False)

        live_creds = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1",
                "refreshToken": "rt-live-1",
            },
        })
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "a@example.com",
                "accountUuid": "uuid-1",
            },
        }))

        with pytest.raises(
            SwitchError,
            match=r"has no stored config backup\. Sign in again with: cswap login 2",
        ):
            s.switch_to("2")

    def test_fresh_machine_skips_broken_preferred_target(self, temp_home: Path, capsys):
        """No live session — picks first switchable slot if the recorded
        activeAccountNumber is broken (e.g., right after import)."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com", creds=False)
        self._seed(s, 2, "b@example.com")
        # Mark account 1 as the recorded active (broken) — simulates a stale
        # state after import + later corruption.
        data = s._get_sequence_data()
        data["activeAccountNumber"] = 1
        s._write_json(s.sequence_file, data)

        # No live config — fresh-machine branch.
        with patch.object(s, "list_accounts"):
            s.switch()

        out = capsys.readouterr().out
        assert "Skipping Account-1" in out

        data = s._get_sequence_data()
        assert data["activeAccountNumber"] == 2

    def test_fresh_machine_skips_disabled_preferred_target(
        self, temp_home: Path, capsys
    ):
        """No live session — a disabled recorded active slot stays out of rotation."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("1", True)
        capsys.readouterr()

        with patch.object(s, "list_accounts"):
            s.switch()

        assert "Skipping Account-1 (disabled)" in capsys.readouterr().out
        assert s._get_sequence_data()["activeAccountNumber"] == 2

    def test_fresh_machine_all_broken_raises(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com", creds=False)
        self._seed(s, 2, "b@example.com", config=False)

        with pytest.raises(ConfigError, match="No managed accounts have valid"):
            s.switch()

    def test_fresh_machine_all_disabled_raises(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("1", True)
        s.set_account_disabled("2", True)

        with pytest.raises(ConfigError, match="No accounts remain in rotation"):
            s.switch()


class TestUsageAwareSwitch:
    """--switch --strategy best / next-available pick targets by remaining 5h/7d
    quota. `best` only switches when another account is provably better and
    otherwise stays put; `next-available` rotates, skipping accounts at their
    limit (and anchors on the live account)."""

    def _setup(self, temp_home: Path) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        s._init_sequence_file()
        return s

    def _seed(self, s: ClaudeAccountSwitcher, num: int, email: str) -> None:
        s._write_account_credentials(
            str(num),
            email,
            json.dumps({
                "claudeAiOauth": {
                    "accessToken": f"sk-{num}",
                    "refreshToken": f"rt-{num}",
                },
            }),
        )
        s._write_account_config(
            str(num),
            email,
            json.dumps({
                "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"},
            }),
        )
        data = s._get_sequence_data()
        data["accounts"][str(num)] = {
            "email": email,
            "uuid": f"uuid-{num}",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
            data["sequence"].sort()
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        s._write_json(s.sequence_file, data)

    def _make_live(self, temp_home: Path, email: str, num: int) -> None:
        """Make account `num` the live (active) Claude login."""
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live"},
        }))
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"},
        }))

    @staticmethod
    def _usage(pct: float) -> dict:
        return {"five_hour": {"pct": pct}, "seven_day": {"pct": 0.0}}

    def test_best_switches_to_more_headroom(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Current (1) has 50% headroom; 3 has 80% (best), 2 has 10%.
        usage = {"1": self._usage(50), "2": self._usage(90), "3": self._usage(20)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="best")

        assert s._get_sequence_data()["activeAccountNumber"] == 3

    def test_best_stays_when_current_is_already_best(self, temp_home: Path, capsys):
        """Regression: strategy "best" must NOT move you onto a worse account when you
        already hold the most headroom (real-world bug: 89% current vs 100% other)."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Current (1) has 11% headroom; the only other (2) is maxed out.
        usage = {"1": self._usage(89), "2": self._usage(100)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts") as mock_list:
            s.switch(strategy="best")

        assert "Already on the account with the most remaining quota" in capsys.readouterr().out
        assert s._get_sequence_data()["activeAccountNumber"] == 1  # unchanged
        mock_list.assert_not_called()  # no switch happened

    def test_best_all_exhausted_stays_put(self, temp_home: Path, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {"1": self._usage(100), "2": self._usage(100), "3": self._usage(100)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="best")

        out = capsys.readouterr().out
        assert "All accounts are at their 5h/7d limit" in out
        assert "staying on Account-1" in out
        assert s._get_sequence_data()["activeAccountNumber"] == 1  # unchanged

    def test_best_current_usage_unavailable_stays(self, temp_home: Path, capsys):
        """Current account's usage is unknown → can't prove any target is better,
        so stay even if a candidate has known headroom (never auto-rotate)."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Current (1) usage unknown; candidate 2 looks good (90% headroom).
        usage = {"1": None, "2": self._usage(10)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts") as mock_list:
            s.switch(strategy="best")

        assert "Current account usage is unavailable" in capsys.readouterr().out
        assert s._get_sequence_data()["activeAccountNumber"] == 1  # unchanged
        mock_list.assert_not_called()

    def test_best_no_candidate_usage_stays(self, temp_home: Path, capsys):
        """Current known but no other account has usage data → no comparison is
        possible → stay (not rotation, not 'all exhausted')."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {"1": self._usage(50), "2": None}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts") as mock_list:
            s.switch(strategy="best")

        out = capsys.readouterr().out
        assert "No other account has usage data to compare" in out
        assert "All accounts are at their 5h/7d limit" not in out
        assert s._get_sequence_data()["activeAccountNumber"] == 1
        mock_list.assert_not_called()

    def test_best_incomplete_comparison_stays(self, temp_home: Path, capsys):
        """Current known + a known *worse* candidate + an unknown candidate →
        stay, without claiming 'most remaining quota' or 'all exhausted' (the
        unknown one can't be ruled better)."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Current (1) 50% headroom; 2 worse (10%); 3 unknown.
        usage = {"1": self._usage(50), "2": self._usage(90), "3": None}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts") as mock_list:
            s.switch(strategy="best")

        out = capsys.readouterr().out
        assert "some usage is unavailable" in out
        assert "most remaining quota" not in out
        assert "All accounts are at their 5h/7d limit" not in out
        assert s._get_sequence_data()["activeAccountNumber"] == 1
        mock_list.assert_not_called()

    def test_best_current_exhausted_with_unknown_candidate_stays(
        self, temp_home: Path, capsys
    ):
        """Current known & exhausted + a known (also-exhausted) candidate + an
        unknown candidate → stay, but must NOT claim 'all exhausted' since the
        unknown account might have room."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Current (1) exhausted; 2 also exhausted (known, not better); 3 unknown.
        usage = {"1": self._usage(100), "2": self._usage(100), "3": None}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts") as mock_list:
            s.switch(strategy="best")

        out = capsys.readouterr().out
        assert "some usage is unavailable" in out
        assert "All accounts are at their 5h/7d limit" not in out
        assert s._get_sequence_data()["activeAccountNumber"] == 1
        mock_list.assert_not_called()

    def test_skip_exhausted_skips_limited_account(self, temp_home: Path, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {"1": self._usage(0), "2": self._usage(100), "3": self._usage(20)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="next-available")

        out = capsys.readouterr().out
        assert "Skipping Account-2 (at 5h/7d limit)" in out
        assert s._get_sequence_data()["activeAccountNumber"] == 3

    @staticmethod
    def _model_usage(five_h: float, fable: float) -> dict:
        return {
            "five_hour": {"pct": five_h},
            "seven_day": {"pct": 0.0},
            "scoped": [{"name": "Fable", "pct": fable}],
        }

    def test_next_available_with_models_skips_and_names_the_window(
        self, temp_home: Path, capsys
    ):
        """A Fable-exhausted candidate is skipped, the skip names the binding
        window, and the config source is announced up front."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {
            "1": self._model_usage(0, 10),
            "2": self._model_usage(5, 100),
            "3": self._model_usage(20, 20),
        }
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(
                strategy="next-available",
                models=("Fable",),
                model_source="autoswitch.model",
            )

        out = capsys.readouterr().out
        assert "Using configured model limits: Fable (from autoswitch.model)" in out
        assert "Skipping Account-2 (at Fable limit)" in out
        assert s._get_sequence_data()["activeAccountNumber"] == 3

    def test_next_available_without_models_ignores_scoped(
        self, temp_home: Path, capsys
    ):
        """Default behavior unchanged: scoped windows are invisible."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {
            "1": self._model_usage(0, 10),
            "2": self._model_usage(5, 100),
            "3": self._model_usage(20, 20),
        }
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="next-available")

        out = capsys.readouterr().out
        assert "Using configured model limits" not in out
        assert "Skipping" not in out
        assert s._get_sequence_data()["activeAccountNumber"] == 2

    def test_switch_given_no_models_uses_the_configured_limits(
        self, temp_home: Path, capsys
    ):
        """The TUI and the menu bar pass no models."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)
        set_setting(s.backup_dir, "autoswitch.model", "Fable")

        usage = {
            "1": self._model_usage(0, 10),
            "2": self._model_usage(5, 100),
            "3": self._model_usage(20, 20),
        }
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="next-available")

        out = capsys.readouterr().out
        assert "Using configured model limits: Fable (from autoswitch.model)" in out
        assert s._get_sequence_data()["activeAccountNumber"] == 3

    def test_best_noop_json_keeps_inert_model_warning(self, temp_home: Path):
        """The typo warning must survive into the JSON payload even when
        `best` decides to stay (already-best / exhausted no-ops)."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Current already best → already-best no-op.
        usage = {"1": self._model_usage(0, 10), "2": self._model_usage(50, 10)}
        with patch.object(s, "_usage_by_account", return_value=usage):
            payload = s.switch(
                strategy="best", json_output=True,
                models=("Fabel",), model_source="cli",
            )
        assert payload["switched"] is False
        assert payload["reason"] == "already-best"
        assert any("Fabel" in w for w in payload["warnings"])

        # Everything exhausted → candidates-exhausted no-op.
        usage = {"1": self._model_usage(100, 10), "2": self._model_usage(100, 10)}
        with patch.object(s, "_usage_by_account", return_value=usage):
            payload = s.switch(
                strategy="best", json_output=True,
                models=("Fabel",), model_source="cli",
            )
        assert payload["reason"] == "candidates-exhausted"
        assert any("Fabel" in w for w in payload["warnings"])

    def test_manual_strategies_warn_on_inert_model_name(
        self, temp_home: Path, capsys
    ):
        """A --model name no account reports must not fail silently."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {"1": self._model_usage(0, 10), "2": self._model_usage(5, 10)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="next-available", models=("Fabel",),
                     model_source="cli")
        assert "Fabel" in capsys.readouterr().out
        # ...but a matching name stays quiet.
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="best", models=("Fable",), model_source="cli")
        assert "typo" not in capsys.readouterr().out

    def test_best_with_models_folds_scoped_into_the_comparison(
        self, temp_home: Path, capsys
    ):
        """Fable binding flips the pick: on 5h alone nothing beats current,
        with Fable folded in account 2 provably has the most headroom."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {
            "1": self._model_usage(5, 90),
            "2": self._model_usage(5, 20),
            "3": self._model_usage(50, 80),
        }
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="best", models=("Fable",), model_source="cli")

        out = capsys.readouterr().out
        assert "Using configured model limits: Fable (from --model)" in out
        assert s._get_sequence_data()["activeAccountNumber"] == 2

    def test_skip_exhausted_all_limited_stays_put(self, temp_home: Path, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        usage = {"1": self._usage(0), "2": self._usage(100), "3": self._usage(100)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts") as mock_list:
            s.switch(strategy="next-available")

        out = capsys.readouterr().out
        assert "staying on Account-1" in out
        # No switch onto an exhausted account; stays on the current one.
        assert s._get_sequence_data()["activeAccountNumber"] == 1
        mock_list.assert_not_called()

    def test_skip_exhausted_unknown_usage_is_not_skipped(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        # Usage unknown for account 2 → must NOT be skipped (give it a chance).
        with patch.object(s, "_usage_by_account", return_value={"1": None, "2": None}), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="next-available")

        assert s._get_sequence_data()["activeAccountNumber"] == 2

    def test_next_available_anchors_on_live_account_under_drift(
        self, temp_home: Path
    ):
        """Item 3: when the live login has drifted from activeAccountNumber,
        next-available rotates relative to the LIVE account (current_num), not
        the stale record — so it never no-ops onto the account you're already
        on."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        # Recorded active is 1, but the user is actually live on account 2.
        data = s._get_sequence_data()
        data["activeAccountNumber"] = 1
        s._write_json(s.sequence_file, data)
        self._make_live(temp_home, "b@example.com", 2)

        # All healthy, so nothing is skipped for being at its limit.
        usage = {"1": self._usage(0), "2": self._usage(0), "3": self._usage(0)}
        with patch.object(s, "_usage_by_account", return_value=usage), \
             patch.object(s, "list_accounts"):
            s.switch(strategy="next-available")

        # Anchored on the live account (2) → next is 3, not 2 (a no-op).
        assert s._get_sequence_data()["activeAccountNumber"] == 3

    def test_plain_rotation_anchors_on_live_account_under_drift(
        self, temp_home: Path
    ):
        """A plain switch rotates from the live account too. Anchored on a
        stale activeAccountNumber it would pick the account already in use
        and answer "Already on"."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        data = s._get_sequence_data()
        data["activeAccountNumber"] = 1
        s._write_json(s.sequence_file, data)
        self._make_live(temp_home, "b@example.com", 2)

        with patch.object(s, "list_accounts"):
            s.switch()

        assert s._get_sequence_data()["activeAccountNumber"] == 3


class TestClaudeCodeLockCooperation:
    """_perform_switch must hold Claude Code's own advisory locks
    (~/.claude.lock and ~/.claude.json.lock) while mutating credentials/config,
    and fail cleanly — before any mutation — when Claude Code holds them."""

    _setup = TestUsageAwareSwitch._setup
    _seed = TestUsageAwareSwitch._seed
    _make_live = TestUsageAwareSwitch._make_live

    def test_switch_holds_both_cc_locks_at_write_time(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        creds_lock = temp_home / ".claude.lock"
        config_lock = temp_home / ".claude.json.lock"
        seen: list[tuple[bool, bool]] = []
        original_write = s._write_credentials

        def spying_write(credentials: str) -> None:
            seen.append((creds_lock.is_dir(), config_lock.is_dir()))
            original_write(credentials)

        with patch.object(s, "_write_credentials", side_effect=spying_write), \
             patch.object(s, "list_accounts"):
            s.switch_to("2")

        assert s._get_sequence_data()["activeAccountNumber"] == 2
        assert seen and all(pair == (True, True) for pair in seen)
        # Released after the switch.
        assert not creds_lock.exists()
        assert not config_lock.exists()

    def test_preheld_cc_lock_fails_cleanly_without_mutation(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap import claude_locks
        from claude_swap.exceptions import ClaudeCodeLockTimeout

        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._make_live(temp_home, "a@example.com", 1)

        monkeypatch.setattr(claude_locks, "DEFAULT_TIMEOUT_S", 0.3)
        (temp_home / ".claude.lock").mkdir()  # fresh mtime = live CC refresh

        live_creds_before = (
            temp_home / ".claude" / ".credentials.json"
        ).read_text()
        with pytest.raises(ClaudeCodeLockTimeout):
            s.switch_to("2")

        # Nothing was mutated: locks acquire before any write.
        assert s._get_sequence_data()["activeAccountNumber"] == 1
        live_creds_after = (
            temp_home / ".claude" / ".credentials.json"
        ).read_text()
        assert live_creds_after == live_creds_before
        # The holder's lock was left alone.
        assert (temp_home / ".claude.lock").is_dir()


class TestMacosKeychainFallback:
    """macOS auto-fallback to file storage when the Keychain is unusable, plus the
    ``.enc``-wins backup reconciliation.

    The autouse ``block_real_keychain`` fixture fakes a *working* in-memory
    Keychain; individual tests force failures by patching the ``macos_keychain``
    wrapper to raise ``KeychainError`` (``_raise_locked``).
    """

    def _macos_switcher(self) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        return s

    # -- capability cache -------------------------------------------------

    def test_non_macos_never_uses_keychain(self, temp_home: Path):
        for plat in (Platform.LINUX, Platform.WSL, Platform.WINDOWS):
            s = ClaudeAccountSwitcher()
            s.platform = plat
            assert s._use_keychain() is False
            assert s._uses_file_backup_backend() is True

    def test_capability_cache_sticky_false(self, temp_home: Path, monkeypatch):
        s = self._macos_switcher()
        assert s._use_keychain() is True  # optimistic before any op

        # A failing op flips routing to unusable for the rest of the process...
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        with pytest.raises(KeychainError):
            s._kc_call(macos_keychain.get_password, "svc", "acct")
        assert s._use_keychain() is False

        # ...and a later *success* must NOT flip it back (no split-brain).
        monkeypatch.setattr(macos_keychain, "get_password", lambda *a, **k: "ok")
        s._kc_call(macos_keychain.get_password, "svc", "acct")
        assert s._use_keychain() is False

    def test_kc_call_failure_schedules_a_recheck(self, temp_home: Path, monkeypatch):
        s = self._macos_switcher()
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        before = time.monotonic()
        with pytest.raises(KeychainError):
            s._kc_call(macos_keychain.get_password, "svc", "acct")
        assert s._keychain_disabled_until > before  # a re-probe is scheduled

    def test_keychain_recovers_after_cooldown(self, temp_home: Path):
        # A long-running daemon (menu bar / TUI) must re-probe after the cooldown
        # so a transient `security` timeout doesn't disable the Keychain for the
        # whole process — the stuck-in-file-mode "no credentials" display bug.
        s = self._macos_switcher()
        s._keychain_usable_cache = False
        s._keychain_disabled_until = time.monotonic() - 1  # cooldown already elapsed
        assert s._use_keychain() is True             # re-probes
        assert s._keychain_usable_cache is None       # re-armed for a fresh op
        assert s._keychain_disabled_until == 0.0

    def test_keychain_stays_file_mode_during_cooldown(self, temp_home: Path):
        s = self._macos_switcher()
        s._keychain_usable_cache = False
        s._keychain_disabled_until = time.monotonic() + 100  # still within cooldown
        assert s._use_keychain() is False

    def test_write_keychain_failure_pins_file_mode(self, temp_home: Path, monkeypatch):
        # An active write whose Keychain attempt fails falls back to the file; the
        # stale-item delete is best-effort. Even though the failed op scheduled a
        # re-probe, the write must pin file mode so a later cooldown can't re-probe
        # onto the residual Keychain item and resurrect the wrong account.
        s = self._macos_switcher()
        store = s._store
        monkeypatch.setattr(macos_keychain, "set_password", _raise_locked)
        monkeypatch.setattr(macos_keychain, "delete_password", _raise_locked)
        monkeypatch.setattr(store, "_write_active_credentials_file", lambda creds: None)
        store._write_oauth_credentials('{"claudeAiOauth": {"accessToken": "x"}}')
        assert store._last_active_credentials_backend == "file"
        assert s._keychain_disabled_until == 0.0   # no re-probe scheduled
        assert s._use_keychain() is False          # pinned, stays file mode

    def test_write_fallback_clears_pending_read_reprobe(self, temp_home: Path, monkeypatch):
        # The owner's edge: already in file mode from a read timeout with a
        # re-probe still pending, then a write leaves a stale item behind. The
        # write must clear that pending re-probe (pin) so it never resurrects.
        s = self._macos_switcher()
        store = s._store
        s._keychain_usable_cache = False
        s._keychain_disabled_until = time.monotonic() + 100  # pending read re-probe
        monkeypatch.setattr(macos_keychain, "delete_password", _raise_locked)
        monkeypatch.setattr(store, "_write_active_credentials_file", lambda creds: None)
        store._write_oauth_credentials('{"claudeAiOauth": {"accessToken": "x"}}')
        assert store._last_active_credentials_backend == "file"
        assert s._keychain_disabled_until == 0.0   # pending re-probe cleared
        assert s._use_keychain() is False

    def test_managed_key_write_fallback_pins_file_mode(self, temp_home: Path, monkeypatch):
        # Managed API-key variant of the same guard: a failed Keychain write
        # falls back to plaintext primaryApiKey, and managed-key reads check the
        # Keychain first — so the fallback must pin file mode too, or a cooldown
        # re-probe could read a stale "Claude Code" Keychain item over the key.
        s = self._macos_switcher()
        store = s._store
        monkeypatch.setattr(macos_keychain, "set_password", _raise_locked)
        monkeypatch.setattr(store, "_update_global_config", lambda mutate: None)
        monkeypatch.setattr(store, "_clear_oauth_credential", lambda: None)
        store._write_managed_credentials("sk-ant-api03-" + "x" * 40)
        assert store._last_active_credentials_backend == "file"
        assert s._keychain_disabled_until == 0.0   # pinned, no re-probe
        assert s._use_keychain() is False

    def test_item_exists_is_capability_neutral(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        s._keychain_usable_cache = False  # already in file mode this run
        block_real_keychain.data[("svc", "acct")] = "x"
        # item_exists is NOT routed through _kc_call, so a True result must not
        # resurrect the keychain routing.
        assert macos_keychain.item_exists("svc", "acct") is True
        assert s._use_keychain() is False

    def test_capability_cache_is_process_local(self, temp_home: Path):
        s1 = self._macos_switcher()
        s1._keychain_usable_cache = False
        assert s1._use_keychain() is False
        # A fresh instance starts unknown and is optimistic again.
        s2 = self._macos_switcher()
        assert s2._keychain_usable_cache is None
        assert s2._use_keychain() is True

    def test_kc_call_propagates_programming_errors(self, temp_home: Path):
        # A bug (not a keychain failure) must propagate and leave the cache
        # untouched — it is not evidence the Keychain is unusable.
        s = self._macos_switcher()

        def boom(*a, **k):
            raise TypeError("bug")

        with pytest.raises(TypeError):
            s._kc_call(boom)
        assert s._keychain_usable_cache is None

    def test_active_write_does_not_swallow_programming_errors(
        self, temp_home: Path, monkeypatch
    ):
        # The narrowed fallback catch must let a real bug surface, not silently
        # route to file storage with the cache still claiming "usable".
        s = self._macos_switcher()

        def boom(*a, **k):
            raise TypeError("bug")

        monkeypatch.setattr(macos_keychain, "set_password", boom)
        with pytest.raises(TypeError):
            s._write_credentials('{"x":1}')

    # -- active store -----------------------------------------------------

    def test_active_write_keys_keychain_by_account_name(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        monkeypatch.delenv("USER", raising=False)
        s = self._macos_switcher()
        s._write_credentials('{"x":1}')
        acct = macos_keychain.keychain_account_name()
        assert (CLAUDE_CODE_KEYCHAIN_SERVICE, acct) in block_real_keychain.data
        # Never the legacy "user" default that mismatches Claude Code headless.
        assert (CLAUDE_CODE_KEYCHAIN_SERVICE, "user") not in block_real_keychain.data
        assert s._last_active_credentials_backend == "keychain"

    def test_active_read_prefers_keychain_then_file(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        acct = macos_keychain.keychain_account_name()
        block_real_keychain.data[(CLAUDE_CODE_KEYCHAIN_SERVICE, acct)] = "FROM-KC"
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("FROM-FILE")
        # Keychain has data → wins (matches Claude Code's keychain-first read).
        assert s._read_credentials() == "FROM-KC"
        # Keychain empty → falls through to the plaintext file.
        del block_real_keychain.data[(CLAUDE_CODE_KEYCHAIN_SERVICE, acct)]
        assert s._read_credentials() == "FROM-FILE"

    def test_active_read_retries_transient_keychain_failure(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        # A single transient Keychain failure is retried; the second attempt
        # succeeds, so the read returns the credential rather than falling back.
        s = self._macos_switcher()
        acct = macos_keychain.keychain_account_name()
        block_real_keychain.data[(CLAUDE_CODE_KEYCHAIN_SERVICE, acct)] = "FROM-KC"
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)

        calls = {"n": 0}
        real_get = macos_keychain.get_password

        def flaky_get(service, account):
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeychainError("transient lock")
            return real_get(service, account)

        monkeypatch.setattr(macos_keychain, "get_password", flaky_get)

        result = s._read_active_credentials()
        assert result.value == "FROM-KC"
        assert result.keychain_unavailable is False
        assert calls["n"] == 2  # failed once, retried once, succeeded

    def test_active_read_keychain_unavailable_no_fallback(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        # OAuth Keychain unreadable on every attempt AND no file / managed-key
        # fallback → report keychain_unavailable, distinct from an empty slot.
        s = self._macos_switcher()
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)
        assert not get_credentials_path().exists()

        result = s._read_active_credentials()
        assert result.value == ""
        assert result.keychain_unavailable is True
        # The legacy value-only contract still reads as empty.
        assert s._read_credentials() == ""

    def test_active_read_keychain_failure_covered_by_file(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        # A failed OAuth Keychain read covered by a plaintext file is NOT
        # "unavailable".
        s = self._macos_switcher()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("FROM-FILE")
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)

        result = s._read_active_credentials()
        assert result.value == "FROM-FILE"
        assert result.keychain_unavailable is False

    def test_active_read_absent_item_is_not_keychain_unavailable(
        self, temp_home: Path, block_real_keychain
    ):
        # rc-44 "not found" (item genuinely absent, no raise) with no fallback is a
        # real empty slot → "no credentials", never "keychain unavailable". No
        # retry happens because nothing was raised.
        s = self._macos_switcher()
        assert not get_credentials_path().exists()

        result = s._read_active_credentials()
        assert result.value == ""
        assert result.keychain_unavailable is False

    def test_list_active_shows_keychain_unavailable(
        self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict,
        monkeypatch, block_real_keychain, capsys
    ):
        # Regression: the active account rendered "no credentials" when the
        # Keychain was merely locked, nudging the user into an unnecessary
        # re-login. It must now read "keychain unavailable" instead.
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = self._macos_switcher()
        s._write_json(s.sequence_file, sample_sequence_data)
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)
        assert not get_credentials_path().exists()

        s.list_accounts()
        out = capsys.readouterr().out
        assert "test@example.com" in out and "(active)" in out
        # The active row shows the intentional, actionable line — not the
        # misleading "no credentials" that prompted the re-login.
        assert "keychain unavailable — locked or in use; try again" in out

    def test_active_write_falls_back_to_file_and_clears_stale_keychain(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        s = self._macos_switcher()
        acct = macos_keychain.keychain_account_name()
        # A stale keychain entry that Claude Code's keychain-first read would
        # otherwise resurrect (#30337).
        block_real_keychain.data[(CLAUDE_CODE_KEYCHAIN_SERVICE, acct)] = "STALE"
        monkeypatch.setattr(macos_keychain, "set_password", _raise_locked)

        s._write_credentials('{"fresh":1}')

        assert s._last_active_credentials_backend == "file"
        assert get_credentials_path().read_text() == '{"fresh":1}'
        assert (CLAUDE_CODE_KEYCHAIN_SERVICE, acct) not in block_real_keychain.data

    def test_keychain_write_refreshes_existing_file(
        self, temp_home: Path, block_real_keychain
    ):
        # #86: an already-present shadow file must be rewritten (mtime bumped) so a
        # running Claude Code session invalidates its memoized token and hot-reloads.
        # #1414: it is rewritten, never deleted — a file-reading consumer stays valid.
        s = self._macos_switcher()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("OLD-CREDS")
        os.utime(cred, (1_000_000_000, 1_000_000_000))  # force an old mtime
        old_mtime_ns = cred.stat().st_mtime_ns

        s._write_credentials('{"fresh":1}')  # keychain usable → writes keychain

        assert s._last_active_credentials_backend == "keychain"
        assert cred.exists()  # never deleted (#1414)
        assert cred.read_text() == '{"fresh":1}'  # rewritten to the fresh account
        assert cred.stat().st_mtime_ns > old_mtime_ns  # the actual invalidation trigger

    def test_keychain_write_bumps_mtime_even_when_content_unchanged(
        self, temp_home: Path, block_real_keychain
    ):
        # The fix bumps mtime via atomic os.replace, so it fires even when the new
        # creds are byte-identical to the old — the purest test of the mechanism
        # (a content-only assertion would silently miss this).
        s = self._macos_switcher()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text('{"same":1}')
        os.utime(cred, (1_000_000_000, 1_000_000_000))
        old_mtime_ns = cred.stat().st_mtime_ns

        s._write_credentials('{"same":1}')  # identical content

        assert cred.stat().st_mtime_ns > old_mtime_ns

    def test_keychain_write_does_not_create_absent_file(
        self, temp_home: Path, block_real_keychain
    ):
        # Keychain-only users keep their fileless posture: no .credentials.json is
        # created, so no plaintext credential lands on their disk (#86).
        s = self._macos_switcher()
        cred = get_credentials_path()
        assert not cred.exists()

        s._write_credentials('{"fresh":1}')  # keychain usable → writes keychain

        assert s._last_active_credentials_backend == "keychain"
        assert not cred.exists()

    def test_refresh_stale_file_is_best_effort(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        # The Keychain write is authoritative and already succeeded; a failure to
        # refresh the shadow file must warn, not fail the switch.
        s = self._macos_switcher()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("OLD-CREDS")

        def boom(_credentials):
            raise OSError("disk full")

        monkeypatch.setattr(s._store, "_write_active_credentials_file", boom)

        s._write_credentials('{"fresh":1}')  # must not raise

        assert s._last_active_credentials_backend == "keychain"

    # -- backup store: .enc-wins -----------------------------------------

    def _no_session(self, s):
        return (
            patch.object(s, "_live_session_pids", return_value=[]),
            patch.object(s, "_invalidate_session_credentials"),
        )

    def test_backup_read_enc_wins_over_stale_keychain(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "STALE-KC")
        s._write_backup_enc("1", "a@example.com", "FRESH-FILE")
        assert s._read_account_credentials("1", "a@example.com") == "FRESH-FILE"

    def test_backup_keychain_write_deletes_enc(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        s._write_backup_enc("1", "a@example.com", "OLD-FILE")
        p1, p2 = self._no_session(s)
        with p1, p2:
            s._write_account_credentials("1", "a@example.com", "NEW-KC")
        assert not s._backup_enc_path("1", "a@example.com").exists()
        assert s._read_account_credentials("1", "a@example.com") == "NEW-KC"

    def test_backup_enc_unlink_failure_rewrites_fresh(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        s = self._macos_switcher()
        s._write_backup_enc("1", "a@example.com", "OLD-FILE")
        enc = s._backup_enc_path("1", "a@example.com")

        orig_unlink = Path.unlink

        def flaky_unlink(self_path, *a, **k):
            if self_path == enc:
                raise OSError("cannot unlink")
            return orig_unlink(self_path, *a, **k)

        monkeypatch.setattr(Path, "unlink", flaky_unlink)
        p1, p2 = self._no_session(s)
        with p1, p2:
            s._write_account_credentials("1", "a@example.com", "NEW-KC")
        monkeypatch.setattr(Path, "unlink", orig_unlink)

        # Could not delete the .enc → it was rewritten fresh, so .enc-wins reads
        # still return the new creds (no stale shadow).
        assert base64.b64decode(enc.read_text()).decode() == "NEW-KC"
        assert s._read_account_credentials("1", "a@example.com") == "NEW-KC"

    def test_backup_file_mode_writes_enc_and_clears_keychain(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "STALE-KC")  # seed keychain
        monkeypatch.setattr(macos_keychain, "set_password", _raise_locked)
        p1, p2 = self._no_session(s)
        with p1, p2:
            s._write_account_credentials("1", "a@example.com", "FILE-CREDS")
        assert s._read_account_credentials("1", "a@example.com") == "FILE-CREDS"
        # Stale keychain copy cleared (best-effort) so it can't resurface.
        assert (SECURITY_SERVICE, "account-1-a@example.com") not in block_real_keychain.data

    @pytest.mark.parametrize("bad", ["corrupt", "", "!!!!", "   ", "\n"])
    def test_backup_bad_enc_falls_back_to_keychain(
        self, temp_home: Path, block_real_keychain, bad
    ):
        # A corrupt / empty / whitespace .enc must not shadow a valid Keychain
        # backup. Permissive base64 would decode "!!!!"/"" to empty bytes and let
        # the junk file "win"; validate=True + a non-empty guard prevents that.
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "FROM-KC")
        s._backup_enc_path("1", "a@example.com").write_text(bad)
        assert s._read_account_credentials("1", "a@example.com") == "FROM-KC"

    def test_backup_non_utf8_enc_falls_back_to_keychain(
        self, temp_home: Path, block_real_keychain
    ):
        """A garbled .enc is garbled whatever its bytes decode to."""
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "FROM-KC")
        s._backup_enc_path("1", "a@example.com").write_bytes(b"\xff\xfegarbled")
        assert s._read_account_credentials("1", "a@example.com") == "FROM-KC"

    def test_backup_delete_removes_both_backends(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "KC")
        s._write_backup_enc("1", "a@example.com", "FILE")
        s._delete_account_credentials("1", "a@example.com")
        assert not s._backup_enc_path("1", "a@example.com").exists()
        assert (SECURITY_SERVICE, "account-1-a@example.com") not in block_real_keychain.data

    # -- .prev retention on an unreadable current generation --------------

    def test_prev_keychain_item_retained_readable_control(
        self, temp_home: Path, block_real_keychain
    ):
        """CONTROL: a normal overwrite (current generation readable) must
        retain the outgoing bytes as a ``.prev`` Keychain item — the
        baseline against which the unreadable-path probe below is judged."""
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "gen-1")
        s._write_account_credentials("1", "a@example.com", "gen-2")
        assert (SECURITY_SERVICE, "account-1-a@example.com.prev") in block_real_keychain.data
        assert s._store._read_previous_backup("1", "a@example.com") == "gen-1"



    # -- healthy-Mac no-op guard & follow-up ------------------------------

    def test_healthy_mac_reads_create_no_files(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        s._kc_write_backup("1", "a@example.com", "KC")
        # Reading a backup must not materialize an .enc on a healthy keychain.
        assert s._read_account_credentials("1", "a@example.com") == "KC"
        assert not s._backup_enc_path("1", "a@example.com").exists()
        # Reading the (absent) active credential must not create the file.
        assert s._read_credentials() == ""
        assert not get_credentials_path().exists()

    def test_switch_followup_reflects_recorded_backend(
        self, temp_home: Path, capsys
    ):
        s = self._macos_switcher()
        s._last_active_credentials_backend = "file"
        s._print_switch_followup()
        assert "next message" in capsys.readouterr().out
        s._last_active_credentials_backend = "keychain"
        s._print_switch_followup()
        assert "30 seconds" in capsys.readouterr().out


class TestFormatUsageLines:
    """Test _format_usage_lines rendering, including per-model scoped windows."""

    def test_scoped_lines_render_per_model_with_at_limit_marker(self):
        usage = {
            "five_hour": {"pct": 7.0, "clock": "20:39", "countdown": "1h 30m"},
            "seven_day": {"pct": 72.0, "clock": "21:59", "countdown": "3h"},
            "scoped": [
                {"name": "Fable", "pct": 100.0, "clock": "21:59", "countdown": "3h"},
            ],
        }
        lines = _format_usage_lines(usage)
        assert lines[0].startswith("5h:")
        assert lines[1].startswith("7d:")
        fable = lines[2]
        assert fable.startswith("Fable:")
        assert "100%" in fable
        assert fable.rstrip().endswith("(!)")  # at/over limit marker

    def test_scoped_under_limit_has_no_marker(self):
        usage = {"scoped": [{"name": "Fable", "pct": 40.0, "clock": "21:59", "countdown": "3h"}]}
        lines = _format_usage_lines(usage)
        assert len(lines) == 1
        assert lines[0].startswith("Fable:")
        assert "40%" in lines[0]
        assert "resets 21:59" in lines[0]
        assert "in 3h" in lines[0]
        assert not lines[0].rstrip().endswith("(!)")

    def test_scoped_without_clock_renders_pct_only(self):
        usage = {"scoped": [{"name": "Fable", "pct": 100.0}]}
        lines = _format_usage_lines(usage)
        assert lines == ["Fable: 100%  (!)"]

    def test_window_without_a_figure_renders_as_unknown_not_zero(self):
        # ``utilization: null`` keeps its row and reset, with ``?`` in the number's
        # column.
        usage = {
            "five_hour": {"pct": None, "clock": "20:39", "countdown": "1h 30m"},
            "seven_day": {"pct": 72.0},
        }
        lines = _format_usage_lines(usage)
        assert lines[0] == "5h:    ?   resets 20:39         in 1h 30m"
        assert lines[1] == "7d:  72%"
        assert _format_usage_lines({"seven_day": {"pct": None}}) == ["7d:    ?"]
        # No figure, no pace: a week-old unknown 7d window gets no marker.
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        weekly = {"pct": None, "resets_at": (now + timedelta(days=1)).isoformat()}
        line = _format_usage_lines({"seven_day": weekly}, fetched_at=now.timestamp())[0]
        assert line.startswith("7d:    ?") and "pace" not in line

    def test_countdown_recomputed_from_resets_at_not_cached_strings(self):
        # A measurement served from the store hours after its fetch still
        # carries the countdown frozen at fetch time; rendering must derive
        # the live value from resets_at instead (issue: "resets 15:59 in 17h"
        # printed when the reset was 15h away).
        from datetime import datetime, timedelta, timezone

        resets_at = (datetime.now(timezone.utc) + timedelta(hours=2, minutes=30)).isoformat()
        usage = {
            "seven_day": {
                "pct": 62.0,
                "resets_at": resets_at,
                "clock": "15:59",
                "countdown": "17h 0m",
            }
        }
        line = _format_usage_lines(usage)[0]
        assert "in 2h" in line
        assert "17h" not in line

    def test_reset_falls_back_to_cached_strings_without_resets_at(self):
        # Entries persisted by older versions have no resets_at — the
        # fetch-time strings are the best available then.
        usage = {"seven_day": {"pct": 62.0, "clock": "15:59", "countdown": "17h 0m"}}
        line = _format_usage_lines(usage)[0]
        assert "resets 15:59" in line
        assert "in 17h 0m" in line

    def test_reset_falls_back_on_unparseable_resets_at(self):
        usage = {
            "seven_day": {
                "pct": 62.0,
                "resets_at": "not-a-date",
                "clock": "15:59",
                "countdown": "17h 0m",
            }
        }
        line = _format_usage_lines(usage)[0]
        assert "resets 15:59" in line
        assert "in 17h 0m" in line

    def test_spend_clock_recomputed_from_resets_at(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        resets_at = (now + timedelta(hours=2)).isoformat()
        expected_clock = oauth.format_reset(resets_at)[1]
        usage = {
            "spend": {
                "used": 1.0,
                "limit": 10.0,
                "pct": 10.0,
                "currency": "USD",
                "resets_at": resets_at,
                "clock": "stale-clock",
            }
        }
        line = _format_usage_lines(usage)[0]
        assert f"resets {expected_clock}" in line
        assert "stale-clock" not in line

    def test_no_scoped_key_renders_only_standard_windows(self):
        usage = {"five_hour": {"pct": 7.0}, "seven_day": {"pct": 72.0}}
        lines = _format_usage_lines(usage)
        assert all(not line.startswith("Fable:") for line in lines)

    def test_scoped_labels_align_columns_with_standard_windows(self):
        usage = {
            "five_hour": {"pct": 0.0},
            "seven_day": {"pct": 62.0, "clock": "Jul 5 08:59", "countdown": "1d 19h"},
            "scoped": [
                {"name": "Fable", "pct": 100.0, "clock": "Jul 5 08:59", "countdown": "1d 19h"},
            ],
        }
        lines = _format_usage_lines(usage)
        # Labels are padded to the widest ("Fable:"), so the % column lines up.
        assert lines[0] == "5h:      0%"
        assert lines[1].startswith("7d:     62%   resets Jul 5 08:59")
        assert lines[2].startswith("Fable: 100%   resets Jul 5 08:59")
        assert len({line.index("%") for line in lines}) == 1

    def test_standard_windows_alone_keep_legacy_layout(self):
        usage = {"five_hour": {"pct": 7.0, "clock": "20:39", "countdown": "1h 30m"}}
        lines = _format_usage_lines(usage)
        assert lines == ["5h:   7%   resets 20:39         in 1h 30m"]

    def test_seven_day_ahead_of_pace_marker(self):
        # 2 days elapsed of the week (resets_at 5 days out), 50% used -> far
        # ahead of the ~29% expected at that point (issue #125), and a day
        # clear of the 24 h suppression after a reset.
        from datetime import datetime, timedelta, timezone

        now = time.time()
        resets_at = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=5)
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at.isoformat()}}
        line = _format_usage_lines(usage, now)[0]
        assert "(ahead of pace)" in line

    def test_five_hour_never_shows_pace_marker(self):
        # Pace applies only to weekly windows, never the 5h one (issue #125).
        from datetime import datetime, timedelta, timezone

        now = time.time()
        resets_at = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(hours=4)
        usage = {"five_hour": {"pct": 90.0, "resets_at": resets_at.isoformat()}}
        line = _format_usage_lines(usage, now)[0]
        assert "pace" not in line

    def test_scoped_ahead_of_pace_marker_when_under_limit(self):
        from datetime import datetime, timedelta, timezone

        now = time.time()
        resets_at = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=5)
        usage = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": resets_at.isoformat()}]}
        line = _format_usage_lines(usage, now)[0]
        assert "(ahead of pace)" in line
        assert "(!)" not in line

    def test_no_pace_marker_without_fetched_at(self):
        # No fetched_at passed -> pace isn't computable, no marker (backward
        # compatible with callers that don't supply it).
        from datetime import datetime, timedelta, timezone

        resets_at = datetime.now(timezone.utc) + timedelta(days=6)
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at.isoformat()}}
        line = _format_usage_lines(usage)[0]
        assert "pace" not in line

    def test_no_pace_marker_within_suppression_window_after_reset(self):
        # Just reset (elapsed ~0) -> suppressed even though pct looks "ahead".
        from datetime import datetime, timedelta, timezone

        now = time.time()
        resets_at = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=7, hours=-1)
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at.isoformat()}}
        line = _format_usage_lines(usage, now)[0]
        assert "pace" not in line

    def test_window_past_its_reset_has_no_figure_and_no_marker(self):
        # The stored percentage describes the window that ended (issue #376):
        # no figure, no "in 0m", no pace or at-limit marker, and the clock in
        # the same column as a current row's.
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        passed = (now - timedelta(hours=43)).isoformat()
        ahead = (now + timedelta(days=3, minutes=30)).isoformat()
        usage = {
            "five_hour": {"pct": 19.0, "resets_at": passed},
            "seven_day": {"pct": 22.0, "resets_at": ahead},
            "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": passed}],
        }
        five, seven, fable = _format_usage_lines(usage, now.timestamp())
        clock = oauth.format_reset(passed)[1]
        assert five == f"5h:       ?   reset  {clock}"
        assert fable == f"Fable:    ?   reset  {clock}"
        assert seven.startswith("7d:     22%   resets ") and "in 3d 0h" in seven
        assert five.index(clock) == seven.index(oauth.format_reset(ahead)[1])

    def test_weekly_window_past_its_reset_is_not_measured_against_pace(self):
        from datetime import datetime, timedelta, timezone

        fetched = datetime.now(timezone.utc) - timedelta(days=2)
        resets_at = (fetched + timedelta(days=1)).isoformat()  # passed a day ago
        usage = {"seven_day": {"pct": 90.0, "resets_at": resets_at}}
        line = _format_usage_lines(usage, fetched.timestamp())[0]
        assert line.startswith("7d:    ?   reset ") and "pace" not in line


class TestUsageEntryLinesAge:
    """Where ``_usage_entry_lines`` puts a reading's age (issue #376)."""

    @staticmethod
    def _entry(age_s: float, five_hour_resets_in_s: float = 3 * 3600, **fields) -> UsageEntry:
        now = datetime.now(timezone.utc)

        def at(seconds: float) -> str:
            return (now + timedelta(seconds=seconds)).isoformat()

        usage = {
            "five_hour": {"pct": 19.0, "resets_at": at(five_hour_resets_in_s)},
            "seven_day": {"pct": 22.0, "resets_at": at(3 * 86400)},
            "scoped": [{"name": "Fable", "pct": 0.0, "resets_at": at(3 * 86400)}],
        }
        return UsageEntry(
            last_good=usage, fetched_at=now.timestamp() - age_s, age_s=age_s, **fields
        )

    def test_reading_frozen_by_a_429_is_headed_and_its_passed_window_has_no_figure(self):
        # The report: 45 hours of 429s, the 5h window long over, the weekly
        # one still open. No row may read as current.
        entry = self._entry(
            45 * 3600, five_hour_resets_in_s=-43 * 3600,
            last_error="http-429", consecutive_failures=40,
        )
        head, five, seven, fable = _usage_entry_lines(entry)
        assert head == "last read 1d ago (http-429)"
        assert five.startswith("├ 5h:       ?   reset  ") and "19%" not in five
        assert seven.startswith("├ 7d:     22%   resets ")
        assert fable.startswith("└ Fable:   0%   resets ")
        assert "in 0m" not in five and not any("ago" in row for row in (five, seven, fable))

    def test_failed_fetch_heads_a_reading_the_engine_still_trusts(self):
        # A 429-frozen reading stays decision-trusted until its window resets;
        # a person reading the list is told at once.
        entry = self._entry(
            90 * 60, last_error="http-429", consecutive_failures=3, trust_extended=True
        )
        assert entry.decision_value() is not None
        assert _usage_entry_lines(entry)[0] == "last read 1h ago (http-429)"

    def test_failure_is_worded_as_the_unavailable_line_words_it(self):
        entry = self._entry(600, last_error="tls-cert", consecutive_failures=1)
        head = _usage_entry_lines(entry)[0]
        assert head.startswith("last read 10m ago (the TLS certificate was refused")

    def test_reading_too_old_to_decide_on_is_headed_without_a_failure(self):
        entry = self._entry(3 * 3600)
        assert entry.decision_value() is None
        head, *rows = _usage_entry_lines(entry)
        assert head == "last read 3h ago"
        assert not any("ago" in row for row in rows)

    def test_reading_waiting_for_its_scheduled_poll_keeps_the_note_on_its_last_row(self):
        entry = self._entry(8 * 60, trust_extended=True)
        lines = _usage_entry_lines(entry)
        assert [line[:4] for line in lines] == ["├ 5h", "├ 7d", "└ Fa"]
        assert lines[-1].endswith(" · 8m ago")
        assert not any("ago" in line for line in lines[:-1])

    def test_fresh_reading_has_no_age(self):
        lines = _usage_entry_lines(self._entry(30))
        assert len(lines) == 3 and not any("ago" in line for line in lines)


def _read_safety_copy(switcher, entry_id: str) -> str:
    """Decode a preserved credential entry straight from its file (the store
    is write-only by design — no read helper exists in production code)."""
    path = switcher._store._stash_entry_path(entry_id)
    return base64.b64decode(path.read_text().strip(), validate=True).decode()


class TestProvenanceGuard:
    """Issue #117, fail-open hybrid: the identity oracle is advisory.

    Positively-foreign bytes are preserved and never written into a slot;
    an *unverifiable* divergence falls back to the exact pre-fix backup, so
    endpoint state never changes whether or how a switch completes.

    Two timelines, kept explicitly separate:

    - *normal operation* — Claude Code legitimately rotated the active
      account's token (same lineage, or resolved to the outgoing slot);
    - *fault injection* — the live store holds a foreign or unattributable
      credential (the poisoning precondition).
    """

    _setup_two_accounts = TestPerformSwitchPostDisplay._setup_two_accounts
    _install_store_patches = staticmethod(
        TestPerformSwitchPostDisplay._install_store_patches
    )

    _A1_BACKUP = json.dumps({"claudeAiOauth": {
        "accessToken": "sk-stored-1", "refreshToken": "rt-1",
    }})

    def _run_switch(self, switcher, resolver=None, quiet=True):
        with patch.object(switcher, "list_accounts"), patch(
            "claude_swap.oauth.fetch_oauth_profile",
            side_effect=(lambda token: resolver) if resolver is not None
            else (lambda token: None),
        ):
            return switcher._perform_switch("2", emit_output=not quiet)

    # -- normal-operation timeline ---------------------------------------

    def test_byte_identical_live_skips_credential_backup(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Nothing rotated since cswap's own write → nothing to capture."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        live_state = {"creds": self._A1_BACKUP}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        writes: list = []
        try:
            switcher._write_account_credentials = (
                lambda n, e, c: writes.append((n, e))
            )
            op = self._run_switch(switcher)
        finally:
            for p in patches:
                p.stop()
        assert writes == []  # credential backup skipped entirely
        assert op["warnings"] == []
        # Config backup still refreshed.
        assert configs_store.get(("1", "test@example.com"))

    def test_access_token_rotation_same_lineage_backs_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Same refresh token, new access token → provenance is local, no
        network needed, backup captures the rotation."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-fresh-1", "refreshToken": "rt-1", "expiresAt": 9,
        }})
        live_state = {"creds": rotated}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch(
                "claude_swap.oauth.fetch_oauth_profile",
            ) as profile:
                with patch.object(switcher, "list_accounts"):
                    op = switcher._perform_switch("2")
        finally:
            for p in patches:
                p.stop()
        profile.assert_not_called()
        assert creds_store[("1", "test@example.com")] == rotated
        assert op["warnings"] == []

    def test_switch_with_config_and_record_agreeing_reads_the_live_store_twice(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """An ordinary switch reads the live login before and under the lock,
        the outgoing backup before and under it, and the target's once: the
        override check reads nothing when the config names the recorded
        slot."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": self._A1_BACKUP},
        )
        try:
            with patch.object(switcher, "_replan_new_active"):
                self._run_switch(switcher)
            live_reads = (
                switcher._read_credentials.call_count
                + switcher._read_active_credentials.call_count
            )
            backup_reads = [
                call.args[0] for call in (
                    switcher._read_account_credentials.call_args_list
                    + switcher._read_account_credentials_ex.call_args_list
                )
            ]
        finally:
            for p in patches:
                p.stop()
        assert live_reads == 2
        assert sorted(backup_reads) == ["1", "1", "2"]

    def test_full_rotation_resolved_to_outgoing_slot_backs_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Refresh-token rotation of the *same* account (the routine case a
        long-lived Claude Code session produces) re-syncs into the slot."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-fresh-1", "refreshToken": "rt-1-rotated",
        }})
        live_state = {"creds": rotated}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-1", "email": "test@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == rotated
        assert op["warnings"] == []
        assert switcher.list_unclaimed_credentials() == {}

    def test_resolution_backfills_empty_slot_uuid(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        sample_sequence_data["accounts"]["1"]["uuid"] = ""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        live_state = {"creds": json.dumps({"claudeAiOauth": {
            "accessToken": "sk-f", "refreshToken": "rt-1-rotated",
        }})}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._run_switch(switcher, resolver={
                "uuid": "uuid-resolved", "email": "test@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["uuid"] == "uuid-resolved"

    # -- fault-injection timeline -----------------------------------------

    def test_foreign_credential_preserved_never_backed_into_any_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The poisoning precondition: live bytes belong to another managed
        slot (uuid-positive). They must be preserved as a safety copy — not
        written into the outgoing slot, and not routed into the resolved slot
        either (identity proves ownership, not generation freshness). Here the
        foreign slot is also the switch target: the switch still activates the
        target's *stored* backup, never the displaced live bytes."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        foreign = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2-rotated", "refreshToken": "rt-2-rotated",
        }})
        live_state = {"creds": foreign}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        # Outgoing slot untouched; resolved slot untouched.
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        # Foreign bytes preserved byte-exactly.
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == foreign
        assert entries[entry_id]["resolvedIdentity"]["uuid"] == "uuid-2"
        assert any(
            "ownership mismatch" in w and "Account-2" in w
            for w in op["warnings"]
        )
        # The switch itself proceeded, onto the stored backup.
        assert json.loads(live_state["creds"])["claudeAiOauth"]["accessToken"] == "sk-stale-2"

    def test_foreign_synced_lineage_warns_without_any_write(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Foreign bytes whose lineage already sits in that slot's backup:
        nothing needs preserving, nothing may be written — warn only."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        live_state = {"creds": a2_backup}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert switcher.list_unclaimed_credentials() == {}
        assert any("already matches Account-2" in w for w in op["warnings"])

    # -- #565: owner unresolved, another slot's backup already holds the login

    def _switch_to(self, switcher, target, resolver=None):
        """``switch_to(target)`` through the public entry point, with the
        identity lookup answering ``resolver`` (nothing by default)."""
        with patch.object(switcher, "list_accounts"), patch(
            "claude_swap.oauth.fetch_oauth_profile",
            side_effect=lambda token: resolver,
        ):
            return switcher.switch_to(target, json_output=True)

    def _switch_to_two(self, switcher, resolver=None):
        return self._switch_to(switcher, "2", resolver)

    def _store_third_slot(self, creds_store, configs_store) -> tuple[str, str]:
        """Give slot 3 (``_add_third_slot``) a stored login and config, and
        return them."""
        backup = self._oauth("sk-3", "rt-3", 1_000)
        config = json.dumps({"oauthAccount": {
            "emailAddress": "account3@example.com", "accountUuid": "uuid-3",
        }})
        creds_store[("3", "account3@example.com")] = backup
        configs_store[("3", "account3@example.com")] = config
        return backup, config

    @pytest.mark.parametrize(
        "live_access_token",
        ["sk-stale-2", "sk-fresher-2"],
        ids=["same-bytes", "same-refresh-token"],
    )
    def test_unresolved_login_another_slot_holds_is_not_backed_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
        live_access_token,
    ):
        """The config names slot 1, the live login is the one slot 2 stores,
        and the identity lookup answers nothing. A switch to slot 3 leaves
        slot 1 its own login: backing the live one up there would replace it
        with a second copy of slot 2's."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        a2_config = configs_store[("2", "account2@example.com")]
        a3_backup, a3_config = self._store_third_slot(creds_store, configs_store)
        live = json.loads(a2_backup)
        live["claudeAiOauth"]["accessToken"] = live_access_token
        live_state = {"creds": json.dumps(live)}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to(switcher, "3")
            assert switcher.current_account_number() == "3"
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is True
        assert result["from"]["number"] == 2
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert creds_store[("3", "account3@example.com")] == a3_backup
        # No config backup was written: the config that names slot 1 was not
        # stored anywhere.
        assert configs_store == {
            ("2", "account2@example.com"): a2_config,
            ("3", "account3@example.com"): a3_config,
        }
        assert switcher.list_unclaimed_credentials() == {}
        assert any(
            "already matches Account-2" in w and "Account-1" in w
            for w in result["warnings"]
        )
        activated = json.loads(live_state["creds"])["claudeAiOauth"]
        assert activated["refreshToken"] == "rt-3"

    def test_partial_identity_login_another_slot_holds_is_not_backed_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A lookup answer too partial to name an owner is no answer either:
        the stored backups still settle it."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        self._store_third_slot(creds_store, configs_store)
        live_state = {"creds": a2_backup}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to(switcher, "3", resolver={
                "uuid": "uuid-nobody", "email": None,
                "organizationUuid": None,
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert switcher.list_unclaimed_credentials() == {}
        assert any("already matches Account-2" in w for w in result["warnings"])

    def test_resolved_owner_outranks_another_slots_stored_copy(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The stored backups are compared only when the lookup gave no
        answer. A login it resolves to the outgoing slot is backed up there,
        even when another slot's backup holds the same lineage."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        self._store_third_slot(creds_store, configs_store)
        live = creds_store[("2", "account2@example.com")]
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to(switcher, "3", resolver={
                "uuid": "uuid-1", "email": "test@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == live
        assert result["warnings"] == []

    # -- #489: a foreign credential that is the owning slot's newer generation

    @staticmethod
    def _oauth(access: str, refresh: str | None, expires_at: int) -> str:
        blob = {"accessToken": access, "expiresAt": expires_at}
        if refresh is not None:
            blob["refreshToken"] = refresh
        return json.dumps({"claudeAiOauth": blob})

    def _add_third_slot(self, sample_sequence_data: dict) -> None:
        sample_sequence_data["accounts"]["3"] = {
            "email": "account3@example.com",
            "uuid": "uuid-3",
            "added": "2024-01-03T00:00:00Z",
        }
        sample_sequence_data["sequence"] = [1, 2, 3]

    def test_rotation_under_a_stale_label_advances_the_owning_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """#489's field case: Claude Code rotated slot 3's token while
        ``~/.claude.json`` named slot 1, so slot 3's backup holds the consumed
        predecessor. A switch from 1 to 2 resolves the live bytes to slot 3
        (uuid-positive) and finds them a strictly newer generation: slot 3's
        backup advances to them, the safety copy is still written, and
        neither slot 1 nor the switch target is touched by the rescue."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        consumed = self._oauth("sk-3-old", "rt-3-old", 1_000)
        creds_store[("3", "account3@example.com")] = consumed
        successor = self._oauth("sk-3-new", "rt-3-new", 2_000)
        live_state = {"creds": successor}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-3", "email": "account3@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("3", "account3@example.com")] == successor
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == successor
        assert any(
            "Account-3's backup was updated" in w for w in op["warnings"]
        )

    def test_newer_foreign_generation_of_the_target_is_what_activates(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """When the owning slot is also the switch target, the target is read
        after the rescue, so the switch activates the newer generation rather
        than the consumed one."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        creds_store[("2", "account2@example.com")] = self._oauth(
            "sk-2-old", "rt-2-old", 1_000,
        )
        successor = self._oauth("sk-2-new", "rt-2-new", 2_000)
        live_state = {"creds": successor}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("2", "account2@example.com")] == successor
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert json.loads(live_state["creds"])["claudeAiOauth"][
            "accessToken"] == "sk-2-new"

    @pytest.mark.parametrize(
        ("live_refresh", "live_exp", "why"),
        [
            ("rt-2-other", 1_000, "same issue time"),
            ("rt-2-other", 500, "older generation"),
            (None, 2_000, "no refresh token"),
        ],
    )
    def test_foreign_bytes_that_are_not_a_newer_full_pair_are_never_written(
        self, temp_home, mock_claude_config, sample_sequence_data,
        live_refresh, live_exp, why,
    ):
        """Ownership alone never licenses a write: an equal or older
        generation, or a partial token pair, keeps the pre-#489 behavior —
        preserved in a safety copy, the owning slot's backup untouched."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        stored = self._oauth("sk-2-stored", "rt-2-stored", 1_000)
        creds_store[("2", "account2@example.com")] = stored
        live = self._oauth("sk-2-live", live_refresh, live_exp)
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("2", "account2@example.com")] == stored, why
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        assert any(
            "ownership mismatch" in w and "cswap login 2" in w
            for w in op["warnings"]
        )

    @pytest.mark.parametrize(
        "stored_login, why",
        [
            ({"accessToken": "sk-ant-oat01-setup",
              "scopes": ["user:inference"]}, "setup token"),
            ({"accessToken": "sk-2-stored", "refreshToken": "rt-2-stored"},
             "token pair without an expiry"),
            ({"accessToken": "sk-2-stored", "refreshToken": "rt-2-stored",
              "expiresAt": "soon"}, "unreadable expiry"),
        ],
    )
    def test_stored_login_without_a_comparable_expiry_is_never_replaced(
        self, temp_home, mock_claude_config, sample_sequence_data,
        stored_login, why,
    ):
        """Newer can only be shown against a stored expiry. A setup token has
        none, and `add-token` by email saves one into a slot that keeps its
        uuid, so the rescue must not trade it for a rotating login."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        stored = json.dumps({"claudeAiOauth": stored_login})
        creds_store[("2", "account2@example.com")] = stored
        live = self._oauth("sk-2-live", "rt-2-live", 2_000)
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("2", "account2@example.com")] == stored, why
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == live
        assert any(
            "ownership mismatch" in w and "cswap login 2" in w
            for w in op["warnings"]
        )

    @pytest.mark.parametrize("stored", [
        json.dumps({
            "mcpOAuth": {"some-server|abc123": {"serverName": "some-server"}},
        }),
        "",
    ], ids=["mcp-only", "empty"])
    def test_backup_holding_no_login_is_still_advanced(
        self, temp_home, mock_claude_config, sample_sequence_data, stored,
    ):
        """The other side of that rule: a backup with no login in it (the
        MCP-only blob #383's overwrite leaves behind, or nothing at all) has
        nothing to lose."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        creds_store[("2", "account2@example.com")] = stored
        live = self._oauth("sk-2-live", "rt-2-live", 2_000)
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("2", "account2@example.com")] == live

    # -- #565: the lookup is silent and the login carries its account ids

    @staticmethod
    def _login_with_ids(
        access: str, refresh: str, expires_at: int, account_uuid: str,
    ) -> str:
        """A login as Claude Code stores it after a sign-in: the tokens and
        the account's uuid beside them."""
        return json.dumps({"claudeAiOauth": {
            "accessToken": access, "refreshToken": refresh,
            "expiresAt": expires_at, "accountUuid": account_uuid,
        }})

    def test_login_ids_keep_another_slots_login_out_of_the_labelled_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The config names slot 1, the live login is slot 3's and newer than
        slot 3's backup, so no stored backup holds it, and the identity
        lookup answers nothing. The login's own ids name slot 3: slot 1 keeps
        its login, and slot 3's backup moves on to the newer one."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        a2_config = configs_store[("2", "account2@example.com")]
        creds_store[("3", "account3@example.com")] = self._oauth(
            "sk-3-old", "rt-3-old", 1_000,
        )
        live = self._login_with_ids("sk-3-new", "rt-3-new", 2_000, "uuid-3")
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is True
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("3", "account3@example.com")] == live
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert configs_store == {("2", "account2@example.com"): a2_config}
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == live
        assert any(
            "Account-3's backup was updated" in w and "Account-1" in w
            for w in result["warnings"]
        )
        activated = json.loads(live_state["creds"])["claudeAiOauth"]
        assert activated["refreshToken"] == "rt-orig-2"

    def test_login_ids_alone_never_replace_the_owners_stored_login(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The ids say whose login it is, not which copy is newer. A live
        login that is not newer than its owner's backup is kept in a safety
        copy and written into no slot."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        stored = self._oauth("sk-3-stored", "rt-3-stored", 1_000)
        creds_store[("3", "account3@example.com")] = stored
        live = self._login_with_ids("sk-3-live", "rt-3-live", 500, "uuid-3")
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("3", "account3@example.com")] == stored
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == live
        assert any(
            "ownership mismatch" in w and "cswap login 3" in w
            for w in result["warnings"]
        )

    def test_login_ids_of_the_labelled_slot_outrank_another_slots_stored_copy(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Ids that name the labelled slot back the login up there, even when
        another slot's backup holds the same lineage: a stored copy says
        where a login sits, the ids say whose it is."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        live = self._login_with_ids("sk-fresh", "rt-orig-2", 2_000, "uuid-1")
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == live
        assert switcher.list_unclaimed_credentials() == {}
        assert result["warnings"] == []

    def test_login_ids_that_name_no_slot_keep_the_login_out_of_the_labelled_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Ids that are not the labelled slot's, and no other slot's either:
        the login is kept in a safety copy and slot 1 keeps its own."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        live = self._login_with_ids("sk-x", "rt-x", 2_000, "uuid-elsewhere")
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == live
        assert any(
            "does not match a managed account" in w for w in result["warnings"]
        )

    def test_stored_copy_is_named_when_the_login_ids_name_no_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Slot 2 records no uuid, so the ids cannot name it, but its backup
        holds the login: that settles it before the login is set aside as
        nobody's."""
        sample_sequence_data["accounts"]["2"]["uuid"] = ""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        self._store_third_slot(creds_store, configs_store)
        live = json.loads(a2_backup)
        live["claudeAiOauth"]["accountUuid"] = "uuid-2-real"
        live_state = {"creds": json.dumps(live)}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to(switcher, "3")
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert switcher.list_unclaimed_credentials() == {}
        assert any("already matches Account-2" in w for w in result["warnings"])

    def test_login_ids_settle_nothing_for_a_slot_without_a_recorded_uuid(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The labelled slot records no uuid, so ids that name no slot do not
        rule it out, and settle nothing: the login is stashed as unresolved
        (not alien), as it is for a login without ids."""
        sample_sequence_data["accounts"]["1"]["uuid"] = ""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        live = self._login_with_ids("sk-x", "rt-x", 2_000, "uuid-elsewhere")
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == live
        assert entries[entry_id]["reason"] == "unresolved"
        assert any("could not be verified" in w for w in result["warnings"])

    def test_login_ids_name_the_owner_of_a_lineage_already_found_foreign(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """An earlier pass found this lineage not to be slot 1's. With ids
        that name slot 3 it is handled as slot 3's, which lets slot 3's
        backup move on to it."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        creds_store[("3", "account3@example.com")] = self._oauth(
            "sk-3-old", "rt-3-old", 1_000,
        )
        live = self._login_with_ids("sk-3-new", "rt-3-new", 2_000, "uuid-3")
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com", oauth.credential_fingerprint(live),
            )
        ] = False
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("3", "account3@example.com")] == live
        (entry,) = switcher.list_unclaimed_credentials().values()
        assert entry["reason"] == "foreign"

    def test_lineage_already_found_foreign_outranks_the_labelled_slots_ids(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The other way round: ids that name slot 1 do not undo an earlier
        finding that the lineage is not slot 1's. Nothing is written."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        live = self._login_with_ids("sk-x", "rt-x", 2_000, "uuid-1")
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com", oauth.credential_fingerprint(live),
            )
        ] = False
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        (entry,) = switcher.list_unclaimed_credentials().values()
        assert entry["reason"] == "known-foreign"

    def test_login_ids_answer_for_bytes_the_lookup_never_saw(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The lookup ran on bytes the live store no longer holds, so its
        answer is not used. The ids are read from the bytes being replaced
        and name slot 3."""
        self._add_third_slot(sample_sequence_data)
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        stored = self._oauth("sk-3-stored", "rt-3-stored", 1_000)
        creds_store[("3", "account3@example.com")] = stored
        live = self._login_with_ids("sk-3-live", "rt-3-live", 500, "uuid-3")
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch.object(switcher, "list_accounts"):
                op = switcher._perform_switch(
                    "2",
                    emit_output=False,
                    provenance={
                        "live": self._oauth("sk-1-earlier", "rt-1-earlier", 400),
                        "resolved": {
                            "uuid": "uuid-1", "email": "test@example.com",
                            "organizationUuid": "",
                        },
                    },
                )
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("3", "account3@example.com")] == stored
        assert len(switcher.list_unclaimed_credentials()) == 1
        assert any("Account-3" in w for w in op["warnings"])


    # -- Attribution order: the account ids in a login, and a known-foreign
    # verdict, rank above the stamp rescue

    @staticmethod
    def _stamped(access, refresh, expires_at, stamp_ms, account_uuid=None):
        blob = {"accessToken": access, "refreshToken": refresh,
                "expiresAt": expires_at, "refreshTokenExpiresAt": stamp_ms}
        if account_uuid:
            blob["accountUuid"] = account_uuid
        return json.dumps({"claudeAiOauth": blob})

    def _real_store_with_own_lineage(self, temp_home, sample_sequence_data):
        """Real store; slot 1 holds generation 1 of a lineage, slot 3 an
        older login of its own with a far stamp."""
        self._add_third_slot(sample_sequence_data)
        switcher, _, _ = self._setup_two_accounts(temp_home, sample_sequence_data)
        switcher.platform = Platform.LINUX
        switcher._write_account_credentials(
            "1", "test@example.com",
            self._stamped("sk-1-g1", "rt-1-g1", 1_000, 1_700_000_000_000),
        )
        switcher._write_account_credentials(
            "3", "account3@example.com",
            self._stamped("sk-3-old", "rt-3-old", 1_000, 1_600_000_000_000),
        )
        return switcher

    def test_ids_naming_another_slot_outrank_the_stamp_rescue(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher = self._real_store_with_own_lineage(temp_home, sample_sequence_data)
        live = self._stamped(
            "sk-1-g2", "rt-1-g2", 2_000, 1_700_000_000_700, "uuid-3",
        )
        assert switcher._attribute_live_credential(
            "1", "test@example.com", live, {}, sample_sequence_data,
        ) == ("foreign", "3")

    def test_known_foreign_outranks_the_stamp_rescue(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher = self._real_store_with_own_lineage(temp_home, sample_sequence_data)
        live = self._stamped("sk-1-g2", "rt-1-g2", 2_000, 1_700_000_000_700)
        switcher._probe_verdicts[switcher._lineage_key(
            "1", "test@example.com", oauth.credential_fingerprint(live),
        )] = False
        assert switcher._attribute_live_credential(
            "1", "test@example.com", live, {}, sample_sequence_data,
        ) == ("known-foreign", None)

    def test_ids_ruling_the_slot_out_outrank_the_stamp_rescue(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher = self._real_store_with_own_lineage(temp_home, sample_sequence_data)
        live = self._stamped(
            "sk-1-g2", "rt-1-g2", 2_000, 1_700_000_000_700, "uuid-elsewhere",
        )
        assert switcher._attribute_live_credential(
            "1", "test@example.com", live, {}, sample_sequence_data,
        ) == ("alien", None)

    def test_a_stored_copy_of_the_live_token_outranks_the_stamp_rescue(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Slot 2 stores the live refresh token and carries no stamp, so the
        stamps alone would take the login as slot 1's next generation and
        leave two slots sharing one single-use token."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        g1 = self._stamped("sk-1-g1", "rt-1-g1", 1_000, 1_700_000_000_000)
        creds_store[("1", "test@example.com")] = g1
        creds_store[("2", "account2@example.com")] = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2", "refreshToken": "rt-shared",
        }})
        live = self._stamped("sk-new", "rt-shared", 2_000, 1_700_000_000_700)
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": live},
        )
        try:
            verdict = switcher._attribute_live_credential(
                "1", "test@example.com", live, {}, sample_sequence_data,
            )
            self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert verdict == ("foreign-synced", "2")
        assert creds_store[("1", "test@example.com")] == g1

    @staticmethod
    def _setup_token(mcp: str | None = None, refresh: str | None = None) -> str:
        blob: dict = {"claudeAiOauth": {"accessToken": "sk-ant-oat01-one"}}
        if refresh:
            blob["claudeAiOauth"]["refreshToken"] = refresh
        if mcp:
            blob["mcpOAuth"] = {"server": {"refreshToken": mcp}}
        return json.dumps(blob)

    def test_setup_token_with_changed_shared_fields_is_the_slots_own(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A setup token has no refresh token, so its fingerprint covers the
        shared fields that activation merges into the live login."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._setup_token()
        configs_store[("1", "test@example.com")] = mock_claude_config.read_text()
        live_state = {"creds": self._setup_token(mcp="gen-1")}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        warnings = []
        try:
            warnings += self._run_switch(switcher)["warnings"]
            with patch.object(switcher, "list_accounts"), patch(
                "claude_swap.oauth.fetch_oauth_profile", return_value=None
            ):
                switcher._perform_switch("1", emit_output=False)
            live = json.loads(live_state["creds"])
            live["mcpOAuth"] = {"server": {"refreshToken": "gen-2"}}
            live_state["creds"] = json.dumps(live)
            warnings += self._run_switch(switcher)["warnings"]
        finally:
            for p in patches:
                p.stop()
        assert warnings == []
        assert switcher.list_unclaimed_credentials() == {}
        backup = json.loads(creds_store[("1", "test@example.com")])
        assert backup["mcpOAuth"] == {"server": {"refreshToken": "gen-2"}}

    def test_setup_token_shared_fields_survive_a_trip_through_an_api_key_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """An API key replaces the whole live login, so the slot's backup is
        the only place its shared fields last until the switch back."""
        sample_sequence_data["accounts"]["2"]["kind"] = "api_key"
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._setup_token(mcp="gen-1")
        creds_store[("2", "account2@example.com")] = "sk-ant-api03-two"
        live_state = {"creds": self._setup_token(mcp="gen-2")}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            away = self._run_switch(switcher)
            assert live_state["creds"] == "sk-ant-api03-two"
            with patch.object(switcher, "list_accounts"), patch(
                "claude_swap.oauth.fetch_oauth_profile", return_value=None
            ):
                back = switcher._perform_switch("1", emit_output=False)
        finally:
            for p in patches:
                p.stop()
        live = json.loads(live_state["creds"])
        assert live["mcpOAuth"] == {"server": {"refreshToken": "gen-2"}}
        assert away["warnings"] + back["warnings"] == []
        assert switcher.list_unclaimed_credentials() == {}

    def test_a_text_expiry_does_not_abort_the_switch(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        g1 = self._stamped("sk-1-g1", "rt-1-g1", 1_000, 1_700_000_000_000)
        creds_store[("1", "test@example.com")] = g1
        live = self._stamped("sk-1-g2", "rt-1-g2", "soon", 1_700_000_000_700)
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": live},
        )
        try:
            self._run_switch(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == g1
        assert len(switcher.list_unclaimed_credentials()) == 1

    def test_a_live_blob_without_a_refresh_token_is_not_a_full_logins_bytes(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._setup_token(refresh="rt-1")
        live = self._setup_token(mcp="gen-1")
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": live},
        )
        try:
            verdict = switcher._attribute_live_credential(
                "1", "test@example.com", live, {}, sample_sequence_data,
            )
        finally:
            for p in patches:
                p.stop()
        assert verdict == ("unresolved", None)

    def test_stamp_rescue_answers_a_login_without_ids(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher = self._real_store_with_own_lineage(temp_home, sample_sequence_data)
        live = self._stamped("sk-1-g2", "rt-1-g2", 2_000, 1_700_000_000_700)
        assert switcher._attribute_live_credential(
            "1", "test@example.com", live, {}, sample_sequence_data,
        ) == ("own-rotated", None)

    def test_alien_credential_preserved_and_skipped(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Resolved to no managed slot: preserve, warn, proceed — the message
        can't name a slot, so it recommends a plain `cswap add`."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        alien = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": alien}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-unmanaged", "email": "elsewhere@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == alien
        assert any(
            "does not match a managed account" in w for w in op["warnings"]
        )

    def test_blank_stored_uuid_email_match_is_alien_not_foreign(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A cross-slot attribution must be uuid-positive: an email+org match
        against a slot with no recorded uuid is preserved as alien, and that
        slot is never named or touched."""
        sample_sequence_data["accounts"]["2"]["uuid"] = ""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        drifted = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-d", "refreshToken": "rt-d",
        }})
        live_state = {"creds": drifted}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2-real", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert len(switcher.list_unclaimed_credentials()) == 1
        assert any(
            "does not match a managed account" in w for w in op["warnings"]
        )

    def test_partial_identity_uuid_only_matching_outgoing_slot_backs_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A response that dropped email/organization but whose uuid equals
        the outgoing slot's must classify own-rotated: partial data must
        never turn a legitimate rotation into preserve-and-skip (that would
        recreate the fail-closed stale-slot behavior on schema drift)."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-f", "refreshToken": "rt-1-rotated",
        }})
        live_state = {"creds": rotated}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-1", "email": None, "organizationUuid": None,
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == rotated
        assert switcher.list_unclaimed_credentials() == {}
        assert op["warnings"] == []

    def test_partial_identity_uuid_match_with_slot_org_recorded(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Same, with the outgoing slot recording an organization: org must
        agree only when *both* sides carry one, so a uuid-only response
        still resolves to the outgoing slot."""
        sample_sequence_data["accounts"]["1"]["organizationUuid"] = "org-1"
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        data = switcher._get_sequence_data()
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-f", "refreshToken": "rt-1-rotated",
        }})
        with patch.object(
            switcher, "_read_account_credentials",
            return_value=self._A1_BACKUP,
        ):
            kind, foreign_slot = switcher._classify_outgoing_credential(
                "1", "test@example.com", rotated,
                {"live": rotated,
                 "resolved": {"uuid": "uuid-1", "email": None,
                              "organizationUuid": None}},
                data,
            )
        assert (kind, foreign_slot) == ("own-rotated", None)

    def test_partial_identity_matching_nothing_is_unresolved(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A response missing email/organization that matches no slot is
        indistinguishable from schema drift → unresolved, never alien
        (preserve-and-skip stays unavailable to a partial response), but
        unresolved is itself preserve-and-skip now, never a slot write."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        mystery = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": mystery}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-nobody", "email": None,
                "organizationUuid": None,
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        assert next(iter(entries.values()))["reason"] == "unresolved"
        assert any("could not be verified" in w for w in op["warnings"])

    def test_foreign_attribution_survives_missing_email(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """uuid+org is a positive cross-slot match even without an email —
        preserve-and-skip stays available where the evidence is complete
        enough to be positive."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        foreign = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2-rotated", "refreshToken": "rt-2-rotated",
        }})
        live_state = {"creds": foreign}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": None, "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        assert len(switcher.list_unclaimed_credentials()) == 1
        assert any("Account-2" in w for w in op["warnings"])

    def test_unresolvable_mismatch_is_stashed_not_backed_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """With the lookup silent the bytes can be another slot's refresh
        token, so they are stashed and no slot is written."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        mystery = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": mystery}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        # Outgoing slot's backup is untouched; the mystery bytes are stashed.
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == mystery
        assert entries[entry_id]["reason"] == "unresolved"
        assert any("could not be verified" in w for w in op["warnings"])
        # Config and record agree, so there is no second account to name.
        assert not any("config names" in w for w in op["warnings"])
        # The switch itself proceeded, onto the target's stored backup.
        assert json.loads(live_state["creds"])["claudeAiOauth"]["accessToken"] == "sk-stale-2"

    def test_unresolved_probe_with_own_newer_generation_backs_up(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """With the lookup silent, a matching lineage stamp, a later access
        expiry and no other slot near the stamp back up like a resolved
        `own-rotated`."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        g1 = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-stored-1", "refreshToken": "rt-1",
            "refreshTokenExpiresAt": 1_700_000_000_000, "expiresAt": 1000,
        }})
        creds_store[("1", "test@example.com")] = g1
        g2 = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-fresh-1", "refreshToken": "rt-1-rotated",
            "refreshTokenExpiresAt": 1_700_000_000_700, "expiresAt": 2000,
        }})
        live_state = {"creds": g2}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == g2
        assert switcher.list_unclaimed_credentials() == {}
        assert op["warnings"] == []

    def test_unresolved_probe_with_older_access_expiry_stays_unresolved(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Same lineage stamp (within jitter) is only half the proof: a
        live `expiresAt` EARLIER than the backup's is a consumed
        predecessor, not the successor, and must not be written over the
        slot's real (newer) backup."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        g1 = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-stored-1", "refreshToken": "rt-1",
            "refreshTokenExpiresAt": 4_000_000_000_000,
            "expiresAt": 2_300_000_002_000,
        }})
        creds_store[("1", "test@example.com")] = g1
        g2 = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-stale-1", "refreshToken": "rt-1-stale",
            "refreshTokenExpiresAt": 4_000_000_000_700,
            "expiresAt": 2_300_000_001_000,
        }})
        live_state = {"creds": g2}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == g1
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert entries[entry_id]["reason"] == "unresolved"
        assert any("could not be verified" in w for w in op["warnings"])

    def test_unresolved_probe_with_cross_slot_stamp_stays_unresolved(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The stamp rescue must not fire when another slot's own backup
        stamp also sits inside the jitter of the live value -- a foreign
        login must never be adopted this way."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        g1 = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-stored-1", "refreshToken": "rt-1",
            "refreshTokenExpiresAt": 4_000_000_000_000,
            "expiresAt": 2_300_000_001_000,
        }})
        creds_store[("1", "test@example.com")] = g1
        g2 = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-fresh-1", "refreshToken": "rt-1-rotated",
            "refreshTokenExpiresAt": 4_000_000_000_700,
            "expiresAt": 2_300_000_002_000,
        }})
        live_state = {"creds": g2}
        creds_store[("2", "account2@example.com")] = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-stale-2", "refreshToken": "rt-orig-2",
            "refreshTokenExpiresAt": 4_000_000_000_900,
        }})
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == g1
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert entries[entry_id]["reason"] == "unresolved"
        assert any("could not be verified" in w for w in op["warnings"])

    @pytest.mark.parametrize(
        "tokens",
        [
            {"accessToken": "sk-new"},
            {"accessToken": "sk-new", "refreshToken": ""},
            {"refreshToken": "rt-new"},
        ],
        ids=["no-refresh-token", "empty-refresh-token", "no-access-token"],
    )
    def test_stamp_rescue_refuses_a_login_without_a_full_token_pair(
        self, temp_home, mock_claude_config, sample_sequence_data, tokens,
    ):
        """Matching stamps must not let half a login replace a stored pair."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        backup = self._stamped("sk-1", "rt-1", 1_000, 1_700_000_000_000)
        creds_store[("1", "test@example.com")] = backup
        live = json.dumps({"claudeAiOauth": {
            **tokens,
            "expiresAt": 2_000,
            "refreshTokenExpiresAt": 1_700_000_000_700,
        }})
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": live},
        )
        try:
            self._run_switch(switcher)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == backup
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == live

    def test_stamp_rescue_refuses_on_an_unreadable_peer_backup(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """An unreadable peer (a locked Mac Keychain) must not read as
        'no collision'."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        data = switcher._get_sequence_data()
        live_oauth = {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "refreshTokenExpiresAt": 1_700_000_000_700, "expiresAt": 2000,
        }
        backup = json.dumps({"claudeAiOauth": {
            "refreshTokenExpiresAt": 1_700_000_000_000, "expiresAt": 1000,
        }})
        with patch.object(
            switcher, "_read_account_credentials_ex", return_value=("", True),
        ):
            assert switcher._live_is_own_newer_generation(
                "1", live_oauth, backup, data,
            ) is False

    @pytest.mark.parametrize("live_at,own_at,peer_at", [
        (float("nan"), 1_700_000_000_000, 1),
        (1_700_000_000_000, float("nan"), 1),
        (float("inf"), float("inf"), 1),
        (1_700_000_000_700, 1_700_000_000_000, float("nan")),
        (1_700_000_000_700, 1_700_000_000_000, 10**400),
        (1_700_000_000_700, 1_700_000_000_000, "soon"),
    ])
    def test_stamp_rescue_refuses_a_stamp_it_cannot_compare(
        self, temp_home, mock_claude_config, sample_sequence_data,
        live_at, own_at, peer_at,
    ):
        switcher, _, _ = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        data = switcher._get_sequence_data()
        live_oauth = {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "refreshTokenExpiresAt": live_at, "expiresAt": 2000,
        }
        backup = json.dumps({"claudeAiOauth": {
            "refreshTokenExpiresAt": own_at, "expiresAt": 1000,
        }})
        peer = json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": peer_at}})
        with patch.object(
            switcher, "_read_account_credentials_ex", return_value=(peer, False),
        ):
            assert switcher._live_is_own_newer_generation(
                "1", live_oauth, backup, data,
            ) is False

    def test_unresolved_stash_is_not_adoptable_back_into_its_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Ownership of an unresolved stash is unknown, so no later
        grant-consume may adopt it into the slot."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        mystery = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": mystery}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        adopted = switcher._adopt_stashed_successor(
            "1", "test@example.com", creds_store[("1", "test@example.com")],
        )
        assert adopted is None, (
            "an unresolved stash was adoptable back into its own slot; "
            "ownership was never verified, so a later grant-consume could "
            "adopt genuinely foreign bytes into this slot"
        )

    def test_unresolvable_mismatch_with_wrong_active_slot_never_poisons_it(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The roster's active slot is 2 and the config names slot 1: the
        unverified name does not override the roster, and an unresolved login
        is written into neither slot."""
        sample_sequence_data["activeAccountNumber"] = 2
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = creds_store[("2", "account2@example.com")]
        # The live bytes are account 2's.
        live_bytes = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live-2", "refreshToken": "rt-live-2",
        }})
        live_state = {"creds": live_bytes}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == a2_backup
        # No orphan key either: the arm writes no slot at all, so
        # there is nothing under the identity file's claimed email for
        # slot 2 to have landed on.
        assert ("2", "test@example.com") not in creds_store
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id, entry) = next(iter(entries.items()))
        assert _read_safety_copy(switcher, entry_id) == live_bytes
        # The outgoing slot is the roster's active one, not the config's.
        assert entry["configSlot"] == "2", (
            f"outgoing slot misattributed to {entry['configSlot']!r} instead "
            "of the roster's real active slot 2"
        )
        assert any(
            "could not be verified" in w and "Account-2" in w
            for w in op["warnings"]
        )

    def test_own_rotation_with_wrong_active_slot_lands_in_the_right_backup(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """As above, but the live bytes are slot 2's own rotation: the
        backup is read under slot 2's stored email, not the config's."""
        sample_sequence_data["activeAccountNumber"] = 2
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        a2_backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2-orig", "refreshToken": "rt-2",
        }})
        creds_store[("2", "account2@example.com")] = a2_backup
        # Same refresh-token lineage as the stored backup: a routine
        # access-token rotation, not a foreign credential.
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-2-rotated", "refreshToken": "rt-2",
        }})
        live_state = {"creds": rotated}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert creds_store[("2", "account2@example.com")] == rotated, (
            "slot 2's own rotation was not recognised as its own lineage: "
            "current_email leaked slot 1's identity into the classifier"
        )
        assert switcher.list_unclaimed_credentials() == {}
        assert op["warnings"] == []

    def test_cached_foreign_verdict_survives_a_failed_switch_time_probe(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A collect-pass probe already condemned this lineage (the verdict
        that routed autoswitch to this very switch). When the switch-time
        probe then fails transiently, the fail-open pre-fix backup must NOT
        run — that write is the poisoning the verdict proved. Instead the
        credential is stashed, the outgoing backup stays untouched, and the
        switch still completes onto the target."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        foreign = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-foreign", "refreshToken": "rt-foreign",
        }})
        switcher._probe_verdicts[
            switcher._lineage_key(
                "1", "test@example.com",
                oauth.credential_fingerprint(foreign),
            )
        ] = False
        live_state = {"creds": foreign}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        # Backup untouched, credential preserved, switch completed.
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        stash = switcher.list_unclaimed_credentials()
        assert len(stash) == 1
        assert next(iter(stash.values()))["reason"] == "known-foreign"
        assert any("previously identified" in w for w in op["warnings"])
        assert json.loads(live_state["creds"])["claudeAiOauth"]["accessToken"] == "sk-stale-2"

    def test_profile_exception_stashes_the_live_login(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A raising profile call must be indistinguishable from None: the
        switch completes, and the divergent bytes are stashed rather than
        backed into the outgoing slot."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        mystery = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": mystery}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch.object(switcher, "list_accounts"), patch(
                "claude_swap.oauth.fetch_oauth_profile",
                side_effect=OSError("network down"),
            ):
                op = switcher._perform_switch("2", emit_output=False)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        assert next(iter(entries.values()))["reason"] == "unresolved"
        assert any("could not be verified" in w for w in op["warnings"])

    def test_safety_copy_failure_aborts_before_live_overwrite(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Preservation is the safety boundary for positively-foreign bytes
        (and, since the unresolved arm now stashes too, for those as well):
        no safety copy, no switch."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        mystery = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": mystery}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch.object(
                switcher._store, "_write_unclaimed_credential",
                side_effect=OSError("disk full"),
            ):
                with pytest.raises(Exception):
                    self._run_switch(switcher, resolver={
                        "uuid": "uuid-unmanaged",
                        "email": "elsewhere@example.com",
                        "organizationUuid": "",
                    })
        finally:
            for p in patches:
                p.stop()
        # Nothing moved: live store, outgoing backup both untouched.
        assert live_state["creds"] == mystery
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP

    def test_wiped_live_credential_never_overwrites_a_token_bearing_backup(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Claude Code reacts to ``invalid_grant`` by emptying the live
        store's token fields in place (observed on 2.1.181: wrapper and
        metadata kept, ``accessToken``/``refreshToken`` → ``""``). Such a
        blob resolves to nobody (no access token → oracle silent), so the
        unresolved fail-open used to copy it over the slot's backup —
        destroying the only surviving refresh token. A wiped live credential
        must never be written into a slot."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        wiped = json.dumps({"claudeAiOauth": {
            "accessToken": "", "refreshToken": "",
            "expiresAt": 1000, "scopes": ["user:profile"],
            "subscriptionType": "max",
        }})
        live_state = {"creds": wiped}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        # The backup survived; the switch itself completed onto account 2.
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert json.loads(live_state["creds"])["claudeAiOauth"][
            "accessToken"] == "sk-stale-2"
        # Nothing worth stashing in an empty blob.
        assert switcher.list_unclaimed_credentials() == {}
        # The user is told how to sign the slot's account in again.
        assert any("cswap login 1" in w for w in op["warnings"])

    def test_wiped_live_matching_wiped_backup_stays_quiet(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Byte-identical wiped live and backup: the slot already lost its
        tokens before this switch — nothing left to protect, no new warning
        (the damage predates the switch and re-login surfaces elsewhere)."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        wiped = json.dumps({"claudeAiOauth": {
            "accessToken": "", "refreshToken": "", "expiresAt": 1000,
        }})
        creds_store[("1", "test@example.com")] = wiped
        live_state = {"creds": wiped}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == wiped
        assert op["warnings"] == []

    def test_oauth_absent_live_never_overwrites_a_token_bearing_backup(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Issue #383: after a failover into an API-key slot the live
        credentials store is left holding only ``mcpOAuth`` entries — no
        ``claudeAiOauth`` key at all. ``extract_oauth_data`` answers ``None``
        there, so the ``wiped`` check misses it and the unresolved fail-open
        wrote it over the slot's backup, destroying the only refresh token
        (measured in the field: eight such switches emptied two slots)."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        mcp_only = json.dumps({"mcpOAuth": {
            "some-server|abc123": {"serverName": "some-server",
                                   "accessToken": ""},
        }})
        live_state = {"creds": mcp_only}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        # The slot keeps its refresh token; the switch still completed.
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        assert json.loads(live_state["creds"])["claudeAiOauth"][
            "accessToken"] == "sk-stale-2"
        # An OAuth-less blob holds nothing worth stashing.
        assert switcher.list_unclaimed_credentials() == {}
        assert any("cswap login 1" in w for w in op["warnings"])

    def test_api_key_slot_still_backs_up_its_rotated_key(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """An API-key slot still captures a legitimately rotated API key."""
        sample_sequence_data["accounts"]["1"]["kind"] = "api_key"
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = "sk-ant-api03-old"
        live_state = {"creds": "sk-ant-api03-new"}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == "sk-ant-api03-new"

    _STALE_LOGIN = json.dumps({"claudeAiOauth": {
        "accessToken": "sk-other", "refreshToken": "rt-other",
    }})
    _MCP_ONLY = json.dumps({"mcpOAuth": {
        "some-server|abc123": {"serverName": "some-server",
                               "accessToken": "mcp-token"},
    }})

    def _api_key_slot_one(self, temp_home, sample_sequence_data, live):
        """Slot 1 is an API-key slot holding its key; ``live`` is what the
        active store reads as when the switch away from it starts."""
        sample_sequence_data["accounts"]["1"]["kind"] = "api_key"
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = "sk-ant-api03-key"
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        return switcher, creds_store, live_state, patches

    def test_mcp_only_live_never_overwrites_an_api_key_backup(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Claude Code keeps MCP sign-ins in the OAuth credentials item while
        a key is active, so an API-key slot's live read is that item, not
        the key. It is never the slot's backup, which is the only copy of
        the key. It is the ordinary state, so nothing is preserved and
        nothing warns."""
        switcher, creds_store, live_state, patches = self._api_key_slot_one(
            temp_home, sample_sequence_data, self._MCP_ONLY,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == "sk-ant-api03-key"
        assert switcher.list_unclaimed_credentials() == {}
        assert op["warnings"] == []
        # The MCP sign-ins still travel to the account being activated.
        live = json.loads(live_state["creds"])
        assert live["claudeAiOauth"]["accessToken"] == "sk-stale-2"
        assert "some-server|abc123" in live["mcpOAuth"]

    def test_api_key_slot_never_captures_an_unresolved_login(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The OAuth clear is best effort, so a login can outlive the switch
        onto the key. Unresolved (offline), it is still never written over
        the key: the key is kept and the login is preserved, since it may be
        the only copy of its account's current generation."""
        switcher, creds_store, live_state, patches = self._api_key_slot_one(
            temp_home, sample_sequence_data, self._STALE_LOGIN,
        )
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == "sk-ant-api03-key"
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == self._STALE_LOGIN
        assert any("instead of Account-1's API key" in w for w in op["warnings"])
        assert json.loads(live_state["creds"])["claudeAiOauth"][
            "accessToken"] == "sk-stale-2"

    def test_api_key_slot_never_captures_another_slots_key(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The label names key slot 1 while the live store holds slot 2's key
        (the two have separate writers, or a switch died between them). A key
        has no lineage to verify, but slot 2 already stores these exact bytes,
        so they are not slot 1's rotation: slot 1 keeps its own key and
        nothing is written or stashed."""
        sample_sequence_data["accounts"]["2"]["kind"] = "api_key"
        switcher, creds_store, live_state, patches = self._api_key_slot_one(
            temp_home, sample_sequence_data, "sk-ant-api03-two",
        )
        creds_store[("2", "account2@example.com")] = "sk-ant-api03-two"
        try:
            op = self._run_switch(switcher, resolver=None)
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == "sk-ant-api03-key"
        assert switcher.list_unclaimed_credentials() == {}
        assert any(
            "already matches Account-2's stored backup" in w
            for w in op["warnings"]
        )

    @pytest.mark.parametrize(
        "kind_1,kind_2",
        [("api_key", "api_key"), ("api_key", "oauth"), ("oauth", "api_key")],
        ids=["key-key", "key-oauth", "oauth-key"],
    )
    def test_disputed_api_key_is_stashed_not_written(
        self, temp_home, mock_claude_config, sample_sequence_data,
        kind_1, kind_2,
    ):
        """The config names slot 2, the record says slot 1, and no slot stores
        the live key: it may be either account's new one, so neither slot is
        written."""
        slots = {}
        for num, kind, key in (
            ("1", kind_1, "sk-ant-api03-one"), ("2", kind_2, "sk-ant-api03-two"),
        ):
            sample_sequence_data["accounts"][num]["kind"] = kind
            slots[num] = key if kind == "api_key" else self._oauth(
                f"sk-{num}", f"rt-{num}", 1_000,
            )
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = slots["1"]
        creds_store[("2", "account2@example.com")] = slots["2"]
        configs_store[("1", "test@example.com")] = mock_claude_config.read_text()
        mock_claude_config.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "account2@example.com", "accountUuid": "uuid-2",
        }}))
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": "sk-ant-api03-new"},
        )
        try:
            result = self._switch_to(switcher, "1")
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == slots["1"]
        assert creds_store[("2", "account2@example.com")] == slots["2"]
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == "sk-ant-api03-new"
        assert result["switched"] is True
        assert result["from"]["number"] == 2
        (warning_text,) = result["warnings"]
        assert "could not be verified" in warning_text
        assert "new key or login of Account-2, which the config names" in warning_text
        # No lookup exists for a key, and the repair named is the recorded
        # slot's own: `cswap add` refuses a live API key.
        assert "offline" not in warning_text
        # --email keeps the slot's identity: without it add-token makes one up.
        repair = (
            "add-token --slot 1 --email test@example.com"
            if kind_1 == "api_key" else "run: cswap add"
        )
        assert warning_text.endswith(repair)

    def test_disputed_api_key_another_slot_stores_is_not_stashed(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A key some slot already stores needs no safety copy, also when the
        recorded slot is an OAuth one."""
        sample_sequence_data["accounts"]["2"]["kind"] = "api_key"
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        creds_store[("2", "account2@example.com")] = "sk-ant-api03-two"
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {},
        )
        try:
            verdict = switcher._classify_outgoing_credential(
                "1", "test@example.com", "sk-ant-api03-two", {},
                switcher._get_sequence_data(), disputed=True,
            )
        finally:
            for p in patches:
                p.stop()
        assert verdict == ("foreign-synced", "2")

    @pytest.mark.parametrize(
        "kind_1,live,stashed",
        [
            ("oauth", _STALE_LOGIN, 1),
            ("api_key", _STALE_LOGIN, 1),
            ("oauth", json.dumps({"claudeAiOauth": {
                "accessToken": "", "refreshToken": "",
            }}), 0),
        ],
        ids=["unresolved", "api-key-mismatch", "wiped"],
    )
    def test_disputed_unverified_login_is_reported_as_left_from_the_named_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
        kind_1, live, stashed,
    ):
        """The config names slot 2, the record says slot 1, and the live login
        is not shown to be slot 1's: the switch to slot 1 is a real one, from
        the account the config names. Slot 1's config backup keeps slot 1's
        identity."""
        sample_sequence_data["accounts"]["1"]["kind"] = kind_1
        backup = "sk-ant-api03-one" if kind_1 == "api_key" else self._A1_BACKUP
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = backup
        configs_store[("1", "test@example.com")] = mock_claude_config.read_text()
        mock_claude_config.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "account2@example.com", "accountUuid": "uuid-2",
        }}))
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": live},
        )
        try:
            result = self._switch_to(switcher, "1")
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == backup
        assert len(switcher.list_unclaimed_credentials()) == stashed
        assert result["switched"] is True
        assert result["from"]["number"] == 2
        stored_config = json.loads(configs_store[("1", "test@example.com")])
        assert stored_config["oauthAccount"]["emailAddress"] == "test@example.com"

    @pytest.mark.parametrize(
        "kind_1,backup,live",
        [
            ("api_key", "sk-ant-api03-one", "sk-ant-api03-one"),
            ("oauth", _A1_BACKUP, json.dumps({"claudeAiOauth": {
                "accessToken": "sk-newer-1", "refreshToken": "rt-1",
            }})),
            ("oauth", _A1_BACKUP, json.dumps({"claudeAiOauth": {
                "accessToken": "sk-x", "refreshToken": "rt-x",
                "accountUuid": "uuid-nobody",
            }})),
        ],
        ids=["own-bytes", "own-family", "alien"],
    )
    def test_disputed_switch_to_the_named_slot_is_reported_as_left_from_slot_1(
        self, temp_home, mock_claude_config, sample_sequence_data,
        kind_1, backup, live,
    ):
        """The config names slot 2 and the record says slot 1. A switch to
        slot 2 leaves slot 1: the live login is slot 1's own, or it is not
        shown to be and naming slot 2 would report no switch."""
        sample_sequence_data["accounts"]["1"]["kind"] = kind_1
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = backup
        mock_claude_config.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "account2@example.com", "accountUuid": "uuid-2",
        }}))
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, {"creds": live},
        )
        try:
            result = self._switch_to_two(switcher)
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is True
        assert result["from"]["number"] == 1

    # Pairs the already-on check answers, so no verdict is ever reached: the
    # login, or else the config, already says the target is in use.
    _ANSWERED_AS_ALREADY_ON = {
        ("own-bytes", "1"), ("own-family", "1"), ("own-rotated", "1"),
        ("foreign", "3"), ("foreign-synced", "3"), ("oauth-absent", "2"),
    }

    @pytest.mark.parametrize("target", ["1", "2", "3"])
    @pytest.mark.parametrize("verdict", [
        "unresolved", "alien", "known-foreign", "api-key-mismatch", "wiped",
        "oauth-absent", "own-bytes", "own-family", "own-rotated", "foreign",
        "foreign-synced",
    ])
    def test_disputed_switch_is_reported_exactly_when_the_live_login_changes(
        self, temp_home, mock_claude_config, sample_sequence_data,
        verdict, target,
    ):
        """The record says slot 1, the config names slot 2 and the identity
        lookup gives no answer. Whatever is live, ``switched`` is true exactly
        when the live store changed, and the account then reported as left is
        not the target."""
        self._add_third_slot(sample_sequence_data)
        slot_one = sample_sequence_data["accounts"]["1"]
        backup = self._A1_BACKUP
        if verdict in ("unresolved", "api-key-mismatch"):
            # No recorded uuid, so a login's ids cannot rule slot 1 out.
            slot_one["uuid"] = ""
        if verdict == "api-key-mismatch":
            slot_one["kind"] = "api_key"
            backup = "sk-ant-api03-one"
        unknown = self._login_with_ids("sk-x", "rt-x", 500, "uuid-nobody")
        live = {
            "unresolved": unknown,
            "alien": unknown,
            "known-foreign": unknown,
            "api-key-mismatch": unknown,
            "wiped": self._login_with_ids("", "", 500, "uuid-nobody"),
            "oauth-absent": self._MCP_ONLY,
            "own-bytes": self._A1_BACKUP,
            "own-family": self._oauth("sk-newer-1", "rt-1", 2_000),
            "own-rotated": self._login_with_ids("sk-r", "rt-r", 2_000, "uuid-1"),
            # Older than slot 3's backup, so it is not moved into that slot.
            "foreign": self._login_with_ids("sk-f", "rt-f", 500, "uuid-3"),
            "foreign-synced": self._oauth("sk-newer-3", "rt-3", 2_000),
        }[verdict]
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = backup
        configs_store[("1", "test@example.com")] = mock_claude_config.read_text()
        self._store_third_slot(creds_store, configs_store)
        mock_claude_config.write_text(json.dumps({"oauthAccount": {
            "emailAddress": "account2@example.com", "accountUuid": "uuid-2",
        }}))
        if verdict == "known-foreign":
            switcher._probe_verdicts[switcher._lineage_key(
                "1", "test@example.com", oauth.credential_fingerprint(live),
            )] = False
        classify = switcher._classify_outgoing_credential
        reached: list[str] = []

        def recording(*args, **kwargs):
            outcome = classify(*args, **kwargs)
            reached.append(outcome[0])
            return outcome

        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch.object(
                switcher, "_classify_outgoing_credential",
                side_effect=recording,
            ):
                result = self._switch_to(switcher, target)
        finally:
            for p in patches:
                p.stop()
        answered = (verdict, target) in self._ANSWERED_AS_ALREADY_ON
        assert reached == ([] if answered else [verdict])
        changed = live_state["creds"] != live
        assert result["switched"] is changed
        assert (result["from"]["number"] != int(target)) is changed

    def test_api_key_slot_does_not_capture_a_key_while_a_peer_is_unreadable(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A peer whose backup cannot be read cannot be shown not to hold the
        live key, so the key stays unresolved (stashed), as under an OAuth
        slot, rather than being captured into slot 1."""
        switcher, creds_store, live_state, patches = self._api_key_slot_one(
            temp_home, sample_sequence_data, "sk-ant-api03-new",
        )
        try:
            with patch.object(
                switcher, "_read_account_credentials_ex",
                side_effect=lambda num, email, **_kw: (
                    ("", True) if str(num) == "2"
                    else (creds_store.get((str(num), email), ""), False)
                ),
            ):
                verdict = switcher._classify_outgoing_credential(
                    "1", "test@example.com", "sk-ant-api03-new", {},
                    switcher._get_sequence_data(),
                )
        finally:
            for p in patches:
                p.stop()
        assert verdict == ("unresolved", None)

    def test_api_key_slot_keeps_the_ownership_verdict_for_a_resolved_login(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The slot's kind only vetoes a write into it. A login resolved to
        another managed account is still handled as foreign: preserved, and
        named in the warning, exactly as under an OAuth slot."""
        switcher, creds_store, live_state, patches = self._api_key_slot_one(
            temp_home, sample_sequence_data, self._STALE_LOGIN,
        )
        try:
            op = self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == "sk-ant-api03-key"
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == self._STALE_LOGIN
        assert any("ownership mismatch" in w for w in op["warnings"])

    def test_api_key_slot_still_lets_a_newer_foreign_login_reach_its_owner(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The same holds for the repair that follows a foreign verdict: a
        login that is the owning slot's newer generation still advances that
        slot's backup when the slot being left stores a key."""
        successor = self._oauth("sk-2-new", "rt-2-new", 2_000)
        switcher, creds_store, live_state, patches = self._api_key_slot_one(
            temp_home, sample_sequence_data, successor,
        )
        creds_store[("2", "account2@example.com")] = self._oauth(
            "sk-2-old", "rt-2-old", 1_000,
        )
        try:
            self._run_switch(switcher, resolver={
                "uuid": "uuid-2", "email": "account2@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == "sk-ant-api03-key"
        assert creds_store[("2", "account2@example.com")] == successor
        (entry_id,) = switcher.list_unclaimed_credentials()
        assert _read_safety_copy(switcher, entry_id) == successor

    def test_oauth_slot_holding_a_key_still_captures_its_own_login(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """What a slot stores is decided by its recorded kind, not by its
        bytes: an OAuth slot whose backup holds a bare key (the damage issue
        #383 describes) still takes its own fresh login on the next switch."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = "sk-ant-api03-key"
        relogin = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new-1", "refreshToken": "rt-new-1",
        }})
        live_state = {"creds": relogin}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            self._run_switch(switcher, resolver={
                "uuid": "uuid-1", "email": "test@example.com",
                "organizationUuid": "",
            })
        finally:
            for p in patches:
                p.stop()
        assert creds_store[("1", "test@example.com")] == relogin

    def test_moved_bytes_between_prefetch_and_lock_fall_to_unresolved(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A pre-lock resolution only binds to the bytes it resolved: when
        the live store moved in between, the stale answer is discarded and
        the switch falls back to unresolved: stashed, never backed into
        the outgoing slot."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        creds_store[("1", "test@example.com")] = self._A1_BACKUP
        provenance = {
            "live": "something-else-entirely",
            "resolved": {"uuid": "uuid-2", "email": "account2@example.com",
                         "organizationUuid": ""},
        }
        moved = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-m", "refreshToken": "rt-m",
        }})
        live_state = {"creds": moved}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch.object(switcher, "list_accounts"):
                op = switcher._perform_switch(
                    "2", emit_output=False, provenance=provenance
                )
        finally:
            for p in patches:
                p.stop()
        # Stale resolution rejected → unresolved → stashed, slot untouched.
        assert creds_store[("1", "test@example.com")] == self._A1_BACKUP
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        assert next(iter(entries.values()))["reason"] == "unresolved"
        assert any("could not be verified" in w for w in op["warnings"])


class TestSelfSwitchProvenance:
    """The already-active short-circuits must not hide a diverged live login."""

    _setup_two_accounts = TestPerformSwitchPostDisplay._setup_two_accounts
    _install_store_patches = staticmethod(
        TestPerformSwitchPostDisplay._install_store_patches
    )

    def test_matching_self_switch_is_noop(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1", "refreshToken": "rt-1",
        }})
        creds_store[("1", "test@example.com")] = backup
        live_state = {"creds": backup}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            result = switcher.switch_to("1", json_output=True)
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is False
        assert result["reason"] == "already-active"

    def test_diverged_unresolvable_self_switch_noops_silently(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Endpoint trouble must be invisible on the self-switch path too:
        an unclassifiable divergence is an ordinary already-active no-op
        (exact pre-fix behavior — no mutation, no user-facing warning; the
        diagnostic goes to the log). Leaving everything untouched is also the
        safe write: activating the stored backup over an unverified live
        credential could replace a fresh rotated token with its consumed
        ancestor."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1", "refreshToken": "rt-1",
        }})
        diverged = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1-new", "refreshToken": "rt-1-rotated",
        }})
        creds_store[("1", "test@example.com")] = backup
        live_state = {"creds": diverged}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch("claude_swap.oauth.fetch_oauth_profile", return_value=None):
                result = switcher.switch_to("1", json_output=True)
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is False
        assert result["reason"] == "already-active"
        assert result.get("warnings", []) == []
        assert live_state["creds"] == diverged  # left untouched
        assert creds_store[("1", "test@example.com")] == backup

    def test_diverged_resolved_self_switch_reconciles(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """A rotation proven to be the slot's own gets re-synced to backup."""
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1", "refreshToken": "rt-1",
        }})
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1-new", "refreshToken": "rt-1-rotated",
        }})
        creds_store[("1", "test@example.com")] = backup
        configs_store[("1", "test@example.com")] = json.dumps({
            "oauthAccount": {"emailAddress": "test@example.com", "accountUuid": "uuid-1"},
        })
        live_state = {"creds": rotated}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch(
                "claude_swap.oauth.fetch_oauth_profile",
                return_value={"uuid": "uuid-1", "email": "test@example.com",
                              "organizationUuid": ""},
            ), patch.object(switcher, "list_accounts"):
                result = switcher.switch_to("1", json_output=True)
        finally:
            for p in patches:
                p.stop()
        # The rotation was captured into the slot's backup.
        assert creds_store[("1", "test@example.com")] == rotated
        assert result["switched"] is False or result["to"]["number"] == 1


class TestDuplicateAccountDetection:
    def _switcher(self, temp_home, sample_sequence_data):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    def test_same_fingerprint_across_slots_flagged(
        self, temp_home, sample_sequence_data,
    ):
        switcher = self._switcher(temp_home, sample_sequence_data)
        same = json.dumps({"claudeAiOauth": {
            "accessToken": "sk", "refreshToken": "rt-shared",
        }})
        info = [
            (1, "account1@example.com", "", "", True, same, ""),
            (2, "account2@example.com", "", "", False, same, ""),
        ]
        warnings = switcher._duplicate_account_warnings(info)
        assert len(warnings) == 1
        assert "Account-1 and Account-2" in warnings[0]

    def test_same_uuid_across_slots_flagged(
        self, temp_home, sample_sequence_data,
    ):
        sample_sequence_data["accounts"]["2"]["uuid"] = "uuid-1"
        switcher = self._switcher(temp_home, sample_sequence_data)
        info = [
            (1, "account1@example.com", "", "", True, "creds-a", ""),
            (2, "account2@example.com", "", "", False, "creds-b", ""),
        ]
        warnings = switcher._duplicate_account_warnings(info)
        assert len(warnings) == 1
        assert "both authenticate" in warnings[0]

    def test_empty_uuids_never_match_each_other(
        self, temp_home, sample_sequence_data,
    ):
        """add-token placeholders (uuid "") must not false-positive."""
        sample_sequence_data["accounts"]["1"]["uuid"] = ""
        sample_sequence_data["accounts"]["2"]["uuid"] = ""
        switcher = self._switcher(temp_home, sample_sequence_data)
        info = [
            (1, "setup-token-1@token.local", "", "", True, "creds-a", ""),
            (2, "setup-token-2@token.local", "", "", False, "creds-b", ""),
        ]
        assert switcher._duplicate_account_warnings(info) == []

    def test_clean_accounts_produce_no_warnings(
        self, temp_home, sample_sequence_data,
    ):
        switcher = self._switcher(temp_home, sample_sequence_data)
        info = [
            (1, "account1@example.com", "", "", True,
             json.dumps({"claudeAiOauth": {"refreshToken": "rt-1"}}), ""),
            (2, "account2@example.com", "", "", False,
             json.dumps({"claudeAiOauth": {"refreshToken": "rt-2"}}), ""),
        ]
        assert switcher._duplicate_account_warnings(info) == []


class TestLockstepUsageDetection:
    """Heuristic detector for the different-generation collapse (issue #117):
    fingerprints and sequence identities look distinct, but both slots report
    the same account's usage — identical percentages and reset instants."""

    def _switcher(self, temp_home, sample_sequence_data):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    @staticmethod
    def _info(n=2):
        return [
            (i, f"account{i}@example.com", "", "", i == 1, f"creds-{i}", "")
            for i in range(1, n + 1)
        ]

    @staticmethod
    def _entry(h5_pct, h5_reset, d7_pct, d7_reset):
        usage = {}
        if h5_pct is not None:
            usage["five_hour"] = {"pct": h5_pct}
            if h5_reset is not None:
                usage["five_hour"]["resets_at"] = h5_reset
        if d7_pct is not None:
            usage["seven_day"] = {"pct": d7_pct}
            if d7_reset is not None:
                usage["seven_day"]["resets_at"] = d7_reset
        return UsageEntry(last_good=usage, fetched_at=time.time(), age_s=0.0)

    def test_identical_usage_and_resets_flagged(
        self, temp_home, sample_sequence_data,
    ):
        switcher = self._switcher(temp_home, sample_sequence_data)
        entries = {
            "1": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
            "2": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
        }
        warnings = switcher._lockstep_usage_warnings(self._info(), entries)
        assert len(warnings) == 1
        assert "Account-1 and Account-2" in warnings[0]
        assert "may be the same account" in warnings[0]

    def test_subsecond_reset_jitter_still_flagged(
        self, temp_home, sample_sequence_data,
    ):
        """Issue #161: the two slots are fetched a fraction of a second
        apart, so the API hands back the same window boundary with a
        different sub-second component. The timestamps below are the pair
        the reporter observed."""
        switcher = self._switcher(temp_home, sample_sequence_data)
        entries = {
            "1": self._entry(
                25.0, "2026-07-25T09:00:00.129393+00:00",
                60.0, "2026-07-28T00:00:00.101000+00:00",
            ),
            "2": self._entry(
                25.0, "2026-07-25T09:00:00.340384+00:00",
                60.0, "2026-07-28T00:00:00.902000+00:00",
            ),
        }
        warnings = switcher._lockstep_usage_warnings(self._info(), entries)
        assert len(warnings) == 1
        assert "Account-1 and Account-2" in warnings[0]

    def test_differing_resets_not_flagged(self, temp_home, sample_sequence_data):
        switcher = self._switcher(temp_home, sample_sequence_data)
        entries = {
            "1": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
            "2": self._entry(25.0, "2026-07-10T13:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
        }
        assert switcher._lockstep_usage_warnings(self._info(), entries) == []

    def test_resets_a_minute_apart_not_flagged(
        self, temp_home, sample_sequence_data,
    ):
        """The tolerance absorbs fetch skew, nothing more: two accounts whose
        5h windows opened a minute apart are still two accounts."""
        switcher = self._switcher(temp_home, sample_sequence_data)
        entries = {
            "1": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
            "2": self._entry(25.0, "2026-07-10T12:01:00Z", 60.0, "2026-07-14T00:00:00Z"),
        }
        assert switcher._lockstep_usage_warnings(self._info(), entries) == []

    def test_idle_accounts_without_resets_not_flagged(
        self, temp_home, sample_sequence_data,
    ):
        """Two fresh accounts at 0% with no reset scheduled are
        indistinguishable — never flag them."""
        switcher = self._switcher(temp_home, sample_sequence_data)
        entries = {
            "1": self._entry(0.0, None, 0.0, None),
            "2": self._entry(0.0, None, 0.0, None),
        }
        assert switcher._lockstep_usage_warnings(self._info(), entries) == []

    def test_sentinel_usage_never_compared(self, temp_home, sample_sequence_data):
        """API-key slots (and other sentinel states) carry no comparable
        usage."""
        switcher = self._switcher(temp_home, sample_sequence_data)
        entries = {
            "1": UsageEntry(sentinel="api-key"),
            "2": UsageEntry(sentinel="api-key"),
        }
        assert switcher._lockstep_usage_warnings(self._info(), entries) == []

    def test_payload_carries_lockstep_warnings_additively(
        self, temp_home, sample_sequence_data,
    ):
        switcher = self._switcher(temp_home, sample_sequence_data)
        lockstep = {
            "1": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
            "2": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
        }
        payload = switcher._build_list_payload(self._info(), lockstep)
        assert len(payload["lockstepUsageWarnings"]) == 1
        clean = {
            "1": self._entry(25.0, "2026-07-10T12:00:00Z", 60.0, "2026-07-14T00:00:00Z"),
            "2": self._entry(30.0, "2026-07-10T13:00:00Z", 10.0, "2026-07-15T00:00:00Z"),
        }
        payload = switcher._build_list_payload(self._info(), clean)
        assert "lockstepUsageWarnings" not in payload


class TestStashAndRetentionStore:
    """CredentialStore: unclaimed stash + previous-generation retention."""

    def _switcher(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._setup_directories()
        switcher._init_sequence_file()
        return switcher

    def test_safety_copy_write_and_list(self, temp_home):
        """The store is write-only in production; bytes land as base64."""
        switcher = self._switcher(temp_home)
        store = switcher._store
        entry_id = store._write_unclaimed_credential(
            "secret-bytes", {"reason": "alien"},
        )
        assert _read_safety_copy(switcher, entry_id) == "secret-bytes"
        entries = store._list_unclaimed_credentials()
        assert entries[entry_id]["reason"] == "alien"
        assert entries[entry_id]["createdAt"]

    @pytest.mark.skipif(sys.platform == "win32", reason="File permissions work differently on Windows")
    def test_safety_copy_file_is_owner_only(self, temp_home):
        switcher = self._switcher(temp_home)
        store = switcher._store
        entry_id = store._write_unclaimed_credential("secret-bytes", {})
        mode = store._stash_entry_path(entry_id).stat().st_mode & 0o777
        assert mode == 0o600

    def test_two_snapshots_same_refresh_token_never_collide(self, temp_home):
        switcher = self._switcher(temp_home)
        store = switcher._store
        a = json.dumps({"claudeAiOauth": {"accessToken": "sk-a", "refreshToken": "rt"}})
        b = json.dumps({"claudeAiOauth": {"accessToken": "sk-b", "refreshToken": "rt"}})
        id_a = store._write_unclaimed_credential(a, {})
        id_b = store._write_unclaimed_credential(b, {})
        assert id_a != id_b
        assert _read_safety_copy(switcher, id_a) == a
        assert _read_safety_copy(switcher, id_b) == b

    def test_orphaned_entry_file_still_listed(self, temp_home):
        """Bytes without manifest metadata must stay visible, not vanish."""
        switcher = self._switcher(temp_home)
        store = switcher._store
        entry_id = store._write_unclaimed_credential("bytes", {})
        store._stash_manifest_path().unlink()
        entries = store._list_unclaimed_credentials()
        assert entry_id in entries

    def test_prev_generation_retained_on_overwrite(self, temp_home):
        switcher = self._switcher(temp_home)
        store = switcher._store
        store._write_account_credentials("1", "a@b.c", "gen-1")
        store._write_account_credentials("1", "a@b.c", "gen-2")
        assert store._read_account_credentials("1", "a@b.c") == "gen-2"
        assert store._read_previous_backup("1", "a@b.c") == "gen-1"
        # Same-value rewrite doesn't clobber the retained generation.
        store._write_account_credentials("1", "a@b.c", "gen-2")
        assert store._read_previous_backup("1", "a@b.c") == "gen-1"

    def test_prev_removed_with_account(self, temp_home):
        switcher = self._switcher(temp_home)
        store = switcher._store
        store._write_account_credentials("1", "a@b.c", "gen-1")
        store._write_account_credentials("1", "a@b.c", "gen-2")
        store._delete_account_credentials("1", "a@b.c")
        assert store._read_previous_backup("1", "a@b.c") == ""

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_unreadable_current_backup_is_logged_distinguishably_at_info(
        self, temp_home, caplog,
    ):
        """I-2: an UNREADABLE current backup (``.enc`` exists but cannot be
        read) must not look identical in the logs to a genuinely ABSENT one.

        The retention line is INFO: the reader already warned about the read
        failure, so the underlying event is still reported once at WARNING.
        Rounds 8-9 checkpointed the incoming bytes as a ``.prev``; round 10
        withdrew that (it shadowed a real Keychain ``.prev``).
        """
        import logging

        switcher = self._switcher(temp_home)
        store = switcher._store
        store._write_account_credentials("1", "a@b.c", "gen-1")
        enc = store._backup_enc_path("1", "a@b.c")

        caplog.clear()
        enc.chmod(0o000)
        try:
            with caplog.at_level(logging.INFO, logger="claude-swap"):
                store._retain_previous_backup("1", "a@b.c", "gen-2")
        finally:
            enc.chmod(0o600)

        retention = [
            r for r in caplog.records
            if "could not retain previous credential generation" in r.message.lower()
        ]
        assert retention, (
            "DEFECT: an unreadable current backup at retention time produced "
            "no line distinguishing it from a genuinely absent one"
        )
        assert all(r.levelno == logging.INFO for r in retention)
        assert any(
            r.levelno == logging.WARNING
            and "Failed to read credentials file" in r.message
            for r in caplog.records
        ), "the read failure itself must still be reported once at WARNING"

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_strict_clear_final_belt_fails_closed_on_unreadable_enc(
        self, temp_home,
    ):
        """I-3: ``delete_account_credentials_strict``'s docstring says a
        read-back "cannot provide" the fail-closed guarantee because "the
        normal reader converts [read] errors to ``\"\"``, which conflates
        'absent' with 'unreadable'". The final belt then called exactly
        that normal reader. An unlink that appears to succeed (e.g. a stale
        fd, a filesystem quirk) but leaves an unreadable ``.enc`` behind
        must abort the commit, not report success.
        """
        from claude_swap.exceptions import CredentialError

        switcher = self._switcher(temp_home)
        store = switcher._store
        store._write_account_credentials("1", "a@b.c", "live-material")
        enc = store._backup_enc_path("1", "a@b.c")

        with patch.object(type(enc), "unlink", return_value=None):
            enc.chmod(0o000)
            try:
                with pytest.raises(CredentialError):
                    store.delete_account_credentials_strict("1", "a@b.c")
            finally:
                enc.chmod(0o600)

        assert enc.exists() and enc.stat().st_size > 0, (
            "premise: the no-op'd unlink left material behind"
        )


@pytest.mark.usefixtures("locked_reads_follow_the_stand_in")
class TestActiveRefreshProvenance:
    """_fetch_active_usage must not rotate-and-persist an unattributed
    credential — same hazard class as the switch-time blind backup."""

    _LIVE = json.dumps({"claudeAiOauth": {
        "accessToken": "sk-live", "refreshToken": "rt-live", "expiresAt": 1000,
    }})

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    def test_unattributed_live_grant_is_never_consumed(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """The live bytes' own grant must never be POSTed when its lineage
        can't be attributed to the slot — recovery goes through the slot's
        stored backup instead (whose grant IS the slot's by definition)."""
        switcher = self._switcher(sample_sequence_data)
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-stored", "refreshToken": "rt-stored",
            "expiresAt": 1000,
        }})
        refreshed = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "expiresAt": 9_999_999_999_000,
        }})
        consumed = []

        def mock_refresh(credentials, **kw):
            consumed.append(credentials)
            return oauth.RefreshOutcome(refreshed, None)

        with patch.object(switcher, "_read_credentials", return_value=self._LIVE), \
             patch.object(switcher, "_read_account_credentials", return_value=backup), \
             patch.object(switcher, "_live_session_pids", return_value=[]), \
             patch.object(switcher, "_write_credentials"), \
             patch.object(switcher, "_write_account_credentials"), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome({"five_hour": {"pct": 1}})):
            switcher._fetch_active_usage("1", "test@example.com", self._LIVE)

        # Only the backup's grant may be consumed — never the live bytes'.
        assert consumed == [backup]

    def test_same_lineage_live_credential_still_refreshes(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        """Access-token-only drift from the backup is same-lineage → the
        normal no-owner refresh path stays available."""
        switcher = self._switcher(sample_sequence_data)
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-older", "refreshToken": "rt-live",
        }})
        refreshed = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "expiresAt": 9_999_999_999_000,
        }})

        def mock_fetch(account_num, email, credentials, is_active, **_kw):
            assert is_active is True
            assert credentials == refreshed  # rotated under the locks
            return oauth.UsageOutcome({"five_hour": {"pct": 10}})

        with patch.object(switcher, "_read_credentials", return_value=self._LIVE), \
             patch.object(switcher, "_read_account_credentials", return_value=backup), \
             patch.object(switcher, "_write_credentials") as write_live, \
             patch.object(switcher, "_write_account_credentials") as write_backup, \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(refreshed, None)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", side_effect=mock_fetch):
            result = switcher._fetch_active_usage("1", "test@example.com", self._LIVE)

        assert result.usage == {"five_hour": {"pct": 10}}
        write_live.assert_called_once_with(refreshed)
        write_backup.assert_called_once_with("1", "test@example.com", refreshed)


class TestDanglingActiveAccountRaisesNamedError:
    """With the config's claim refused, the outgoing slot is whatever
    `activeAccountNumber` says, which is hand-editable: a value that names no
    slot raises `AccountNotFoundError`, not a bare `KeyError`."""

    def test_dangling_current_account_raises_account_not_found(
        self, temp_home, sample_sequence_data,
    ):
        sample_sequence_data["activeAccountNumber"] = 99  # not in "accounts"
        sample_sequence_data["accounts"]["1"]["email"] = "live@example.com"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live"},
        }))

        with patch.object(
            switcher, "_get_current_account",
            return_value=("live@example.com", ""),
        ):
            with pytest.raises(AccountNotFoundError):
                switcher._perform_switch(
                    "2", emit_output=False,
                    provenance={"live": None, "resolved": None},
                )

    def test_non_numeric_active_account_raises_account_not_found(
        self, temp_home, sample_sequence_data,
    ):
        """A non-numeric key that is in "accounts" passes the lookup and
        fails `int()` instead."""
        sample_sequence_data["activeAccountNumber"] = "abc"
        sample_sequence_data["accounts"]["1"]["email"] = "live@example.com"
        sample_sequence_data["accounts"]["abc"] = {
            "email": "other@example.com", "uuid": "uuid-abc",
            "added": "2024-01-01T00:00:00Z",
        }
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        (temp_home / ".claude" / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live"},
        }))

        with patch.object(
            switcher, "_get_current_account",
            return_value=("live@example.com", ""),
        ):
            with pytest.raises(AccountNotFoundError):
                switcher._perform_switch(
                    "2", emit_output=False,
                    provenance={"live": None, "resolved": None},
                )


class TestDirectActivationPreservation:
    """Direct activation replaces the live credential without a backup step —
    invariant II requires the displaced credential to be stashed first."""

    def _setup(self, temp_home, live_identity_email="untracked@example.com"):
        # live_identity_email=None leaves ~/.claude.json absent entirely: a
        # live credential without any config identity (wiped/crashed login).
        config_path = temp_home / ".claude.json"
        if live_identity_email is not None:
            config_path.write_text(json.dumps({
                "oauthAccount": {
                    "emailAddress": live_identity_email,
                    "accountUuid": "",
                    "organizationUuid": None,
                    "organizationName": None,
                }
            }))
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "one@example.com",
                    "uuid": "uuid-one",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                },
            },
        })
        target_creds = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-one", "refreshToken": "rt-one",
        }})
        switcher._write_account_credentials("1", "one@example.com", target_creds)
        switcher._write_account_config("1", "one@example.com", json.dumps({
            "oauthAccount": {"emailAddress": "one@example.com", "accountUuid": "uuid-one"},
        }))
        # Unmanaged live credential in the (temp-home) live store.
        unmanaged = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-unmanaged", "refreshToken": "rt-unmanaged",
        }})
        (temp_home / ".claude" / ".credentials.json").write_text(unmanaged)
        return switcher, unmanaged

    def test_unmanaged_live_login_stashed_before_activation(self, temp_home):
        switcher, unmanaged = self._setup(temp_home)
        with patch.object(switcher, "list_accounts"):
            switcher._perform_switch("1", emit_output=False)
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == unmanaged
        assert entries[entry_id]["reason"] == "displaced-live-login"

    def test_stash_failure_aborts_direct_activation(self, temp_home):
        switcher, unmanaged = self._setup(temp_home)
        with patch.object(
            switcher._store, "_write_unclaimed_credential",
            side_effect=OSError("disk full"),
        ):
            with pytest.raises(SwitchError, match="preserve the live credential"):
                switcher._perform_switch("1", emit_output=False)
        # Live store untouched.
        live = (temp_home / ".claude" / ".credentials.json").read_text()
        assert live == unmanaged

    def test_force_proceeds_with_warning_when_stash_fails(self, temp_home):
        switcher, unmanaged = self._setup(temp_home)
        with patch.object(
            switcher._store, "_write_unclaimed_credential",
            side_effect=OSError("disk full"),
        ), patch.object(switcher, "list_accounts"):
            op = switcher._perform_switch(
                "1", emit_output=False, force_activate=True
            )
        assert any("--force" in w for w in op["warnings"])
        live = (temp_home / ".claude" / ".credentials.json").read_text()
        assert json.loads(live)["claudeAiOauth"]["accessToken"] == "sk-one"

    def test_orphaned_live_login_without_config_identity_is_stashed(
        self, temp_home
    ):
        # ~/.claude.json is gone but a live login remains: there is no
        # config identity, yet the displaced credential still needs its
        # safety copy — previously the missing identity skipped both the
        # stash and the rollback snapshot.
        switcher, orphaned = self._setup(temp_home, live_identity_email=None)
        with patch.object(switcher, "list_accounts"):
            switcher._perform_switch("1", emit_output=False)
        entries = switcher.list_unclaimed_credentials()
        assert len(entries) == 1
        (entry_id,) = entries
        assert _read_safety_copy(switcher, entry_id) == orphaned
        assert entries[entry_id]["reason"] == "displaced-live-login"
        live = (temp_home / ".claude" / ".credentials.json").read_text()
        assert json.loads(live)["claudeAiOauth"]["accessToken"] == "sk-one"

    def test_unreadable_live_credentials_without_config_identity_abort(
        self, temp_home
    ):
        # None from _read_credentials means the credentials file exists but
        # could not be read — activation must not blind-overwrite state it
        # could not snapshot, config identity or not.
        switcher, orphaned = self._setup(temp_home, live_identity_email=None)
        with patch.object(switcher, "_read_credentials", return_value=None):
            with pytest.raises(CredentialReadError, match="snapshot"):
                switcher._perform_switch("1", emit_output=False)
        # Live store untouched.
        live = (temp_home / ".claude" / ".credentials.json").read_text()
        assert live == orphaned

    def test_mid_failure_restores_identityless_config(self, temp_home):
        # A settings-bearing ~/.claude.json without oauthAccount (the normal
        # post-logout state) must be restored when activation fails partway —
        # previously only an identity-bearing config was snapshotted, so the
        # credential rollback could leave mismatched halves behind.
        switcher, orphaned = self._setup(temp_home, live_identity_email=None)
        config_path = temp_home / ".claude.json"
        original_config = json.dumps({"projects": {"/home/x": {"history": []}}})
        config_path.write_text(original_config)

        real_write_json = switcher._write_json

        def fail_sequence_write(path, data):
            if path == switcher.sequence_file:
                raise OSError("disk full")
            return real_write_json(path, data)

        with patch.object(
            switcher, "_write_json", side_effect=fail_sequence_write
        ), pytest.raises(OSError, match="disk full"):
            switcher._perform_switch("1", emit_output=False)

        # Both halves rolled back: the settings config and the orphaned login.
        assert config_path.read_text() == original_config
        live = (temp_home / ".claude" / ".credentials.json").read_text()
        assert live == orphaned


class TestSharedOAuthCredentialPreservation:
    """Activation must not overwrite live machine-shared OAuth state
    (mcpOAuth et al.) with the destination slot's stale snapshot (#135)."""

    API_KEY = "sk-ant-api03-" + "a1b2c3d4e5" * 4
    _setup_two_accounts = TestPerformSwitchPostDisplay._setup_two_accounts
    _install_store_patches = staticmethod(
        TestPerformSwitchPostDisplay._install_store_patches
    )

    def test_live_shared_keys_win_over_stale_target_copies(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        target = json.dumps({
            "claudeAiOauth": {"accessToken": "target"},
            "mcpOAuth": {"server": {"refreshToken": "stale"}},
            "mcpOAuthClientConfig": {"server": {"clientId": "stale"}},
        })
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
            "mcpOAuthClientConfig": {"server": {"clientId": "current"}},
        })

        composed = json.loads(
            switcher._prepare_credentials_for_activation(target, live)
        )

        assert composed == {
            "claudeAiOauth": {"accessToken": "target"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
            "mcpOAuthClientConfig": {"server": {"clientId": "current"}},
        }

    @staticmethod
    def _cred(token, pointer=None):
        data = {"claudeAiOauth": {"accessToken": token}}
        if pointer is not None:
            data["keychainOverflow"] = pointer
        return json.dumps(data)

    @pytest.mark.parametrize("target_pointer", [{"slot": "a", "key": "stale"}, None])
    def test_shared_only_keychain_overflow_pointer_follows_the_switch(
        self, temp_home, target_pointer
    ):
        switcher = ClaudeAccountSwitcher()
        live_pointer = {"slot": "b", "key": "current"}

        composed = json.loads(switcher._prepare_credentials_for_activation(
            self._cred("target", target_pointer), self._cred("live", live_pointer)
        ))

        assert composed["keychainOverflow"] == live_pointer

    @pytest.mark.parametrize(
        "a_pointer, b_pointer",
        [
            pytest.param({"slot": "a", "key": "k", "login": "h"}, None, id="b-has-none"),
            pytest.param(
                {"slot": "a", "key": "k", "login": "h"},
                {"slot": "b", "key": "k", "member": "m"},
                id="b-mixed",
            ),
            pytest.param(None, {"slot": "b", "key": "k", "member": "m"}, id="a-has-none"),
            pytest.param("opaque", None, id="a-non-dict"),
        ],
    )
    def test_mixed_keychain_overflow_pointer_returns_as_stored_after_a_b_a(
        self, temp_home, a_pointer, b_pointer
    ):
        switcher = ClaudeAccountSwitcher()
        a_saved = self._cred("a", a_pointer)

        on_b = switcher._prepare_credentials_for_activation(
            self._cred("b", b_pointer), a_saved
        )
        back_on_a = switcher._prepare_credentials_for_activation(a_saved, on_b)

        assert json.loads(back_on_a) == json.loads(a_saved)
        assert json.loads(on_b).get("keychainOverflow") == b_pointer

    def test_account_bound_and_unknown_siblings_stay_target_owned(
        self, temp_home
    ):
        # trustedDeviceToken is enrolled per-account, and a field cswap does
        # not recognize could be too — neither may cross an account switch.
        # Only the SHARED_CREDENTIAL_KEYS allowlist is taken from live.
        switcher = ClaudeAccountSwitcher()
        target = json.dumps({
            "claudeAiOauth": {"accessToken": "target"},
            "trustedDeviceToken": "device-token-b",
            "someFutureField": {"value": "target-owned"},
        })
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
            "trustedDeviceToken": "device-token-a",
            "someFutureField": {"value": "live"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        })

        composed = json.loads(
            switcher._prepare_credentials_for_activation(target, live)
        )

        assert composed == {
            "claudeAiOauth": {"accessToken": "target"},
            "trustedDeviceToken": "device-token-b",
            "someFutureField": {"value": "target-owned"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        }

    def test_shared_key_absent_from_live_is_not_resurrected(self, temp_home):
        # Shared keys are live-owned in absence too: if the machine no
        # longer holds an MCP session, the slot's stale copy must not
        # reintroduce it.
        switcher = ClaudeAccountSwitcher()
        target = json.dumps({
            "claudeAiOauth": {"accessToken": "target"},
            "mcpOAuth": {"server": {"refreshToken": "stale"}},
        })
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
        })

        composed = json.loads(
            switcher._prepare_credentials_for_activation(target, live)
        )

        assert composed == {"claudeAiOauth": {"accessToken": "target"}}

    def test_direct_activation_without_config_identity_composes_live_state(
        self, temp_home
    ):
        # A wiped or half-written ~/.claude.json orphans the live credential:
        # no config identity, but the live item still holds the machine's
        # MCP state — direct activation must compose it in, not clobber it.
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": None,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {
                "1": {
                    "email": "one@example.com",
                    "uuid": "uuid-one",
                    "organizationUuid": "",
                    "organizationName": "",
                    "added": "2024-01-01T00:00:00Z",
                },
            },
        })
        switcher._write_account_credentials("1", "one@example.com", json.dumps({
            "claudeAiOauth": {"accessToken": "sk-one", "refreshToken": "rt-one"},
            "mcpOAuth": {"server": {"refreshToken": "stale"}},
        }))
        switcher._write_account_config("1", "one@example.com", json.dumps({
            "oauthAccount": {
                "emailAddress": "one@example.com", "accountUuid": "uuid-one",
            },
        }))
        live_path = temp_home / ".claude" / ".credentials.json"
        live_path.write_text(json.dumps({
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        }))

        with patch.object(switcher, "list_accounts"):
            switcher._perform_switch("1", emit_output=False)

        assert json.loads(live_path.read_text()) == {
            "claudeAiOauth": {"accessToken": "sk-one", "refreshToken": "rt-one"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        }

    def test_api_key_live_state_activates_target_verbatim(self, temp_home):
        # While a managed API key is active there is no live OAuth object to
        # take siblings from; the stored blob activates unchanged (the
        # pre-existing behavior — the API-key round trip is out of scope).
        switcher = ClaudeAccountSwitcher()
        target = json.dumps({
            "claudeAiOauth": {"accessToken": "target"},
            "mcpOAuth": {"server": {"refreshToken": "stale"}},
        })

        assert (
            switcher._prepare_credentials_for_activation(target, self.API_KEY)
            == target
        )

    def test_absent_live_state_activates_target_verbatim(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        target = json.dumps({
            "claudeAiOauth": {"accessToken": "target"},
            "mcpOAuth": {"server": {"refreshToken": "old"}},
        })

        assert (
            switcher._prepare_credentials_for_activation(target, "") == target
        )
        assert (
            switcher._prepare_credentials_for_activation(target, None)
            == target
        )

    def test_api_key_target_is_never_composed(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        })

        assert (
            switcher._prepare_credentials_for_activation(self.API_KEY, live)
            == self.API_KEY
        )

    def test_opaque_target_credential_activates_verbatim(self, temp_home):
        # Opaque/legacy JSON shapes without a claudeAiOauth login are
        # activated byte-for-byte, as before.
        switcher = ClaudeAccountSwitcher()
        target = json.dumps({
            "accessToken": "legacy", "refreshToken": "legacy-rt",
        })
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        })

        assert (
            switcher._prepare_credentials_for_activation(target, live)
            == target
        )

    def test_normal_switch_preserves_live_shared_state(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        live = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live-1", "refreshToken": "rt-live-1",
            },
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        })
        target = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-target-2", "refreshToken": "rt-target-2",
            },
            "mcpOAuth": {"server": {"refreshToken": "stale"}},
        })
        creds_store[("1", "test@example.com")] = live
        creds_store[("2", "account2@example.com")] = target
        live_state = {"creds": live}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )

        try:
            with patch.object(switcher, "list_accounts"):
                switcher._perform_switch("2", emit_output=False)
        finally:
            for p in patches:
                p.stop()

        activated = json.loads(live_state["creds"])
        assert activated["claudeAiOauth"]["accessToken"] == "sk-target-2"
        assert activated["mcpOAuth"] == {
            "server": {"refreshToken": "current"}
        }

    def test_direct_activation_preserves_live_shared_state(self, temp_home):
        switcher, _ = TestDirectActivationPreservation()._setup(temp_home)
        live_path = temp_home / ".claude" / ".credentials.json"
        live = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-unmanaged", "refreshToken": "rt-unmanaged",
            },
            "mcpOAuth": {"server": {"refreshToken": "current"}},
        })
        live_path.write_text(live)
        target = json.loads(
            switcher._read_account_credentials("1", "one@example.com")
        )
        target["mcpOAuth"] = {"server": {"refreshToken": "stale"}}
        switcher._write_account_credentials(
            "1", "one@example.com", json.dumps(target)
        )

        with patch.object(switcher, "list_accounts"):
            switcher._perform_switch("1", emit_output=False)

        activated = json.loads(live_path.read_text())
        assert activated["claudeAiOauth"]["accessToken"] == "sk-one"
        assert activated["mcpOAuth"] == {
            "server": {"refreshToken": "current"}
        }


class TestUuidConflictClassification:
    """An email+org match with a conflicting uuid is a different account
    wearing a recycled email — never the slot."""

    _setup_two_accounts = TestPerformSwitchPostDisplay._setup_two_accounts
    _install_store_patches = staticmethod(
        TestPerformSwitchPostDisplay._install_store_patches
    )

    def test_email_match_with_conflicting_uuid_is_not_the_slot(
        self, temp_home, mock_claude_config, sample_sequence_data,
    ):
        switcher, creds_store, configs_store = self._setup_two_accounts(
            temp_home, sample_sequence_data,
        )
        a1_backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-1", "refreshToken": "rt-1",
        }})
        creds_store[("1", "test@example.com")] = a1_backup
        rotated = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshToken": "rt-x",
        }})
        live_state = {"creds": rotated}
        patches = self._install_store_patches(
            switcher, creds_store, configs_store, live_state,
        )
        try:
            with patch.object(switcher, "list_accounts"), patch(
                # Same email/org as slot 1 — but a different, non-empty uuid
                # (slot 1 stores uuid-1). Must NOT classify as own-rotated.
                "claude_swap.oauth.fetch_oauth_profile",
                return_value={
                    "uuid": "uuid-recycled-email",
                    "email": "test@example.com",
                    "organizationUuid": "",
                },
            ):
                op = switcher._perform_switch("2", emit_output=False)
        finally:
            for p in patches:
                p.stop()
        # Slot 1 untouched; the conflicted credential was preserved as alien
        # (a positively-different account, so this is NOT the fail-open
        # path — a recycled email must never be backed into the slot).
        assert creds_store[("1", "test@example.com")] == a1_backup
        assert len(switcher.list_unclaimed_credentials()) == 1
        assert any(
            "does not match a managed account" in w for w in op["warnings"]
        )


class TestStashStorageHardening:
    """Round-2 review: append-only ids and manifest corruption handling."""

    def _store(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._setup_directories()
        switcher._init_sequence_file()
        return switcher._store

    def test_identical_bytes_same_second_get_distinct_ids(self, temp_home):
        store = self._store(temp_home)
        id_a = store._write_unclaimed_credential("same-bytes", {})
        id_b = store._write_unclaimed_credential("same-bytes", {})
        assert id_a != id_b
        for entry_id in (id_a, id_b):
            raw = store._stash_entry_path(entry_id).read_text().strip()
            assert base64.b64decode(raw, validate=True).decode() == "same-bytes"

    def test_corrupt_manifest_is_preserved_not_clobbered(self, temp_home):
        store = self._store(temp_home)
        entry_id = store._write_unclaimed_credential("bytes-1", {"reason": "x"})
        # Corrupt the manifest out-of-band.
        store._stash_manifest_path().write_text("{ not json !!!")
        new_id = store._write_unclaimed_credential("bytes-2", {"reason": "y"})
        # The corrupt file was set aside, not destroyed…
        corrupt = list(store._host.credentials_dir.glob(
            ".unclaimed-manifest.json.corrupt-*"
        ))
        assert len(corrupt) == 1
        assert "not json" in corrupt[0].read_text()
        # …the new manifest is valid, and the older entry's *bytes* are still
        # listed (as an orphan) even though its metadata row was lost.
        entries = store._list_unclaimed_credentials()
        assert new_id in entries and entries[new_id]["reason"] == "y"
        assert entry_id in entries
        raw = store._stash_entry_path(entry_id).read_text().strip()
        assert base64.b64decode(raw, validate=True).decode() == "bytes-1"


class TestStashManifestConcurrentMutation:
    """I-1: both manifest mutators are read-modify-write over ONE file.

    ``_write_unclaimed_credential`` (reached from the ``except LockError``
    stash path, which runs WITHOUT the slot lock by construction -- it is
    reached precisely because that lock was unavailable) and
    ``_remove_unclaimed_credential`` (reached from the retire, which runs
    UNDER it) both read the whole manifest, mutate their own snapshot, and
    rewrite the whole file. Run concurrently, each rewrite drops whatever the
    other wrote after its read.

    Driven with real concurrency, not a mocked interleaving. The CONTROL runs
    the identical workload with every mutation serialized on a lock the
    *test* holds: if the control also loses rows, the harness is measuring
    itself rather than the code.
    """

    ROWS = 40

    def _store(self, temp_home):
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._setup_directories()
        return switcher._store

    def _run(self, store, gate):
        """2 stashers + 1 stash-then-retire churner, concurrent.

        ``gate()`` wraps each mutation: a real lock for the control, a no-op
        for the arm under test. Returns the probe tags whose manifest rows
        did not survive.
        """
        import threading

        errors: list[Exception] = []

        def stash(tag):
            try:
                for i in range(self.ROWS):
                    with gate():
                        store._write_unclaimed_credential(
                            f"creds-{tag}{i}",
                            {
                                "reason": "consume-gate-persist-lock-failed",
                                "configSlot": "1",
                                "consumedFp": "fp",
                                "probe": f"{tag}{i}",
                            },
                        )
            except Exception as e:  # pragma: no cover - asserted below
                errors.append(e)

        def churn():
            try:
                for i in range(self.ROWS):
                    with gate():
                        entry_id = store._write_unclaimed_credential(
                            f"retire-{i}",
                            {"configSlot": "1", "consumedFp": "other"},
                        )
                    with gate():
                        store._remove_unclaimed_credential(entry_id)
            except Exception as e:  # pragma: no cover - asserted below
                errors.append(e)

        threads = [
            threading.Thread(target=stash, args=("a",)),
            threading.Thread(target=churn),
            threading.Thread(target=stash, args=("b",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        assert not any(t.is_alive() for t in threads), "worker deadlocked"
        assert not errors, errors
        probes = {
            meta.get("probe") for meta in store._read_stash_manifest().values()
        }
        expected = {f"{tag}{i}" for tag in ("a", "b") for i in range(self.ROWS)}
        return sorted(expected - probes)

    def test_concurrent_stash_and_retire_lose_no_manifest_row(self, temp_home):
        import contextlib

        store = self._store(temp_home)
        lost = self._run(store, contextlib.nullcontext)
        assert not lost, (
            f"{len(lost)}/{2 * self.ROWS} stash rows lost to a concurrent "
            "manifest rewrite. The entry BYTES survive (they are written "
            "first), but the row carrying consumedFp/configSlot does not -- "
            "and _adopt_stashed_successor iterates manifest rows only, so a "
            "row-less successor can never be adopted while "
            "_list_unclaimed_credentials' glob keeps listing it forever"
        )

    def test_control_serialized_mutation_loses_no_row(self, temp_home):
        """CONTROL: the same workload, externally serialized, loses nothing.

        Proves the loss above is the unsynchronized read-modify-write and not
        the harness.
        """
        import threading

        store = self._store(temp_home)
        lock = threading.Lock()
        lost = self._run(store, lambda: lock)
        assert not lost, (
            "control broken: the harness loses rows even when every mutation "
            "is serialized, so it cannot attribute the loss"
        )


class TestRemoveAccountPrunesMappings:
    """Removing an account drops any directory mappings pointing at it."""

    def test_remove_account_prunes_mappings(self, temp_home, monkeypatch):
        from claude_swap.mappings import MappingStore

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        data = switcher._get_sequence_data()
        data["accounts"]["1"] = {
            "email": "a@x.com",
            "uuid": "u1",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"] = [1]
        switcher._write_json(switcher.sequence_file, data)

        store = MappingStore(switcher.backup_dir)
        store.set(temp_home, "a@x.com", "")
        assert store.get(temp_home) is not None

        monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
        switcher.remove_account("1")

        assert store.get(temp_home) is None

    def _config_switcher(self, temp_home, email):
        """Write a live claude config for ``email`` and return a switcher."""
        config = {
            "oauthAccount": {
                "emailAddress": email,
                "accountUuid": "uuid-" + email,
                "organizationUuid": "",
                "organizationName": "",
            }
        }
        (temp_home / ".claude.json").write_text(json.dumps(config))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        return switcher

    def test_slot_overwrite_prunes_displaced_mappings(self, temp_home):
        """Overwriting a slot with a different account drops the old one's mappings."""
        from claude_swap.mappings import MappingStore

        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        switcher = self._config_switcher(temp_home, "a@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account(slot=3)

        store = MappingStore(switcher.backup_dir)
        store.set(temp_home, "a@x.com", "")

        switcher = self._config_switcher(temp_home, "b@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"), \
             patch("builtins.input", return_value="y"):
            switcher.add_account(slot=3)

        assert store.get(temp_home) is None

    def test_slot_migration_keeps_mappings(self, temp_home):
        """Moving an account to another slot keeps its identity-keyed mappings."""
        from claude_swap.mappings import MappingStore

        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})

        switcher = self._config_switcher(temp_home, "a@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account()  # lands in slot 1

        store = MappingStore(switcher.backup_dir)
        store.set(temp_home, "a@x.com", "")

        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"), \
             patch("builtins.input", return_value="y"):
            switcher.add_account(slot=5)  # same identity, new slot

        assert store.get(temp_home) is not None
        assert switcher.slot_for_directory(str(temp_home)) == ("5", "a@x.com")
        assert switcher.account_for_directory(str(temp_home)) == ("5", "a@x.com", "")


class TestSwitchRemoveGatesAcceptAlias:
    """Regression: switch_to/remove_account must accept an alias identifier
    instead of rejecting it with 'Invalid email format' before resolution."""

    def test_switch_to_by_alias_reaches_resolution(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_perform_switch", return_value={
            "from": None, "to": {"number": 2}, "warnings": [],
        }) as perform:
            switcher.switch_to("dev")
        perform.assert_called_once_with(
            "2", emit_output=True, force_activate=False, provenance=None,
        )

    def test_switch_to_unknown_alias_raises_account_not_found_not_validation(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """An identifier that isn't a digit, alias, or valid email must still
        raise ValidationError (format gate), but a well-formed alias that
        just doesn't match anything must fall through to resolution and
        raise AccountNotFoundError, not ValidationError."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with pytest.raises(ValidationError):
            switcher.switch_to("not an email or alias!")

    def test_remove_account_by_alias(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
    ):
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
        with patch.object(switcher, "_delete_account_files"):
            switcher.remove_account("dev")

        data = switcher._get_sequence_data()
        assert "2" not in data["accounts"]
        assert "1" in data["accounts"]

    def test_remove_account_assume_yes_refuses_an_ambiguous_address(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
    ):
        accounts = sample_sequence_data["accounts"]
        accounts["2"]["email"] = accounts["1"]["email"]
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        monkeypatch.setattr(
            "builtins.input", lambda *a, **k: pytest.fail("prompt must not be reached")
        )
        with pytest.raises(ValidationError, match="remove one by its number"):
            switcher.remove_account(accounts["1"]["email"], assume_yes=True)

        data = switcher._get_sequence_data()
        assert set(data["accounts"]) == {"1", "2"}

    def test_remove_account_invalid_identifier_still_raises_validation(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with pytest.raises(ValidationError):
            switcher.remove_account("not an email or alias!")


class TestAddAccountAlias:
    """Test the --alias convenience at add time, and preservation on re-add."""

    def _config_switcher(self, temp_home, email):
        config = {
            "oauthAccount": {
                "emailAddress": email,
                "accountUuid": "uuid-" + email,
                "organizationUuid": "",
                "organizationName": "",
            }
        }
        (temp_home / ".claude.json").write_text(json.dumps(config))
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._init_sequence_file()
        return switcher

    def test_add_account_sets_alias(self, temp_home: Path):
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._config_switcher(temp_home, "a@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account(alias="dev")

        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["alias"] == "dev"

    def test_readd_without_alias_preserves_existing(self, temp_home: Path):
        """Re-running `cswap add` (refresh-in-place) without --alias must not
        wipe a previously set alias."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._config_switcher(temp_home, "a@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account(alias="dev")
            switcher.add_account()  # refresh-in-place, no alias passed

        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["alias"] == "dev"

    def test_readd_refresh_in_place_applies_new_alias(self, temp_home: Path):
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._config_switcher(temp_home, "a@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            switcher.add_account()
            switcher.add_account(alias="work")

        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["alias"] == "work"

    def test_explicit_slot_migration_preserves_alias(self, temp_home: Path):
        """Moving an account to another slot (explicit --slot) carries its
        alias forward instead of dropping it."""
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._config_switcher(temp_home, "a@x.com")
        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"), \
             patch("builtins.input", return_value="y"):
            switcher.add_account(alias="dev")  # lands in slot 1
            switcher.add_account(slot=5)  # same identity, new slot, no alias passed

        data = switcher._get_sequence_data()
        assert "1" not in data["accounts"]
        assert data["accounts"]["5"]["alias"] == "dev"

    def test_add_account_duplicate_alias_raises(self, temp_home: Path):
        fake_creds = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        switcher = self._config_switcher(temp_home, "a@x.com")
        data = switcher._get_sequence_data()
        data["accounts"]["9"] = {
            "email": "other@x.com", "uuid": "u9", "alias": "dev",
            "added": "2024-01-01T00:00:00Z",
        }
        data["sequence"] = [9]
        switcher._write_json(switcher.sequence_file, data)

        with patch.object(switcher, "_read_active_credentials", return_value=ActiveCredentials(fake_creds, False)), \
             patch.object(switcher, "_write_account_credentials"), \
             patch.object(switcher, "_delete_account_credentials"):
            with pytest.raises(ValidationError):
                switcher.add_account(alias="dev")


# ---------------------------------------------------------------------------
# Disable / enable an account (hold it out of auto-rotation)
# ---------------------------------------------------------------------------


class TestDisableEnableAccount:
    """`cswap disable`/`cswap enable`: park a managed account out of automatic
    rotation without removing it. Disabled slots are skipped by the auto-switch
    engine, bare `switch` rotation, and the usage-aware strategies, but stay
    valid explicit `switch <num|email>` targets."""

    def _setup(self, temp_home: Path) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        s._init_sequence_file()
        return s

    def _seed(self, s: ClaudeAccountSwitcher, num: int, email: str) -> None:
        """Add a fully switchable slot (creds + config backups present)."""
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
        s._write_json(s.sequence_file, data)

    def _make_live(self, temp_home: Path, email: str, num: int) -> None:
        """Point the live login at a seeded account."""
        (temp_home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {
                "accessToken": f"sk-live-{num}", "refreshToken": f"rt-live-{num}"}})
        )
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"}
        }))

    # -- flag storage + accessors ------------------------------------------

    def test_disable_sets_flag_and_excludes_from_rotation(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")

        s.set_account_disabled("2", True)

        assert s.is_account_disabled("2") is True
        assert s.disabled_account_numbers() == ["2"]
        assert s.switchable_account_numbers() == ["1", "3"]
        data = s._get_sequence_data()
        assert data["accounts"]["2"]["disabled"] is True
        assert "Disabled Account-2" in capsys.readouterr().out

    def test_enable_clears_flag_and_restores_position(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")

        s.set_account_disabled("2", True)
        capsys.readouterr()
        s.set_account_disabled("2", False)

        assert s.is_account_disabled("2") is False
        assert s.disabled_account_numbers() == []
        # Restored in original sequence position, not appended at the end.
        assert s.switchable_account_numbers() == ["1", "2", "3"]
        data = s._get_sequence_data()
        assert "disabled" not in data["accounts"]["2"]
        assert "Enabled Account-2" in capsys.readouterr().out

    def test_disable_by_email(self, temp_home):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")

        s.set_account_disabled("b@example.com", True)

        assert s.is_account_disabled("2") is True

    def test_disable_and_enable_by_alias(self, temp_home):
        """An alias resolves the same as a number/email (issue: disable/enable
        must accept aliases now that the alias feature has landed)."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_alias("2", "dev")

        s.set_account_disabled("dev", True)
        assert s.is_account_disabled("2") is True
        assert s.switchable_account_numbers() == ["1"]

        s.set_account_disabled("dev", False)
        assert s.is_account_disabled("2") is False
        assert s.switchable_account_numbers() == ["1", "2"]

    def test_repeated_disable_is_noop(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")

        s.set_account_disabled("2", True)
        capsys.readouterr()
        s.set_account_disabled("2", True)  # already disabled

        assert "already disabled" in capsys.readouterr().out
        assert s.is_account_disabled("2") is True

    def test_enable_when_not_disabled_is_noop(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")

        s.set_account_disabled("1", False)

        assert "already enabled" in capsys.readouterr().out

    def test_disable_unknown_account_raises(self, temp_home):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")

        with pytest.raises(AccountNotFoundError):
            s.set_account_disabled("99", True)

    # -- effect on rotation / strategies -----------------------------------

    def test_rotation_skips_disabled_slot(self, temp_home, capsys):
        """active=1, slot 2 disabled — bare switch must land on 3."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._seed(s, 3, "c@example.com")
        s.set_account_disabled("2", True)
        capsys.readouterr()
        self._make_live(temp_home, "a@example.com", 1)

        with patch.object(s, "list_accounts"):
            s.switch()

        out = capsys.readouterr().out
        assert "Skipping Account-2 (disabled)" in out
        assert s._get_sequence_data()["activeAccountNumber"] == 3

    def test_best_strategy_ignores_disabled_candidate(self, temp_home):
        """The only other switchable account is disabled → no candidate."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)

        target, note = s._select_best_switchable("1")

        assert target is None
        assert note == "none"

    def test_explicit_switch_to_disabled_still_works(self, temp_home):
        """Disabling only holds an account out of *automatic* selection;
        an explicit `switch <num>` must still activate it."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)
        self._make_live(temp_home, "a@example.com", 1)

        with patch.object(s, "list_accounts"):
            s.switch_to("2")

        assert s._get_sequence_data()["activeAccountNumber"] == 2

    def test_remove_then_readd_clears_disabled(self, temp_home):
        """A disabled slot re-added later must not inherit the stale flag."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)

        data = s._get_sequence_data()
        del data["accounts"]["2"]
        data["sequence"] = [n for n in data["sequence"] if n != 2]
        s._write_json(s.sequence_file, data)
        self._seed(s, 2, "b@example.com")  # re-add

        assert s.is_account_disabled("2") is False

    def test_slot_refresh_keeps_account_parked(self, temp_home):
        """`cswap add --slot N` on the account already in slot N is the
        documented way to recover a dead login; it refreshes the credential
        rather than re-registering the account, so the park must survive it.
        Bare `cswap add` (refresh in place) already keeps the flag."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)
        self._make_live(temp_home, "b@example.com", 2)

        s.add_account(slot=2)

        assert s.is_account_disabled("2") is True
        assert s.switchable_account_numbers() == ["1"]

    def test_slot_migration_keeps_account_parked(self, temp_home):
        """Moving a parked account to another slot carries the flag along,
        the same way it carries the alias."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)
        self._make_live(temp_home, "b@example.com", 2)

        s.add_account(slot=5, assume_yes=True)

        assert "2" not in s._get_sequence_data()["accounts"]
        assert s.is_account_disabled("5") is True

    def test_displacing_a_parked_account_does_not_inherit_its_flag(
        self, temp_home,
    ):
        """Overwriting slot N with a different account ends that slot's
        lineage, so the newcomer starts in rotation."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)
        self._make_live(temp_home, "a@example.com", 1)

        s.add_account(slot=2, assume_yes=True)

        assert s._get_sequence_data()["accounts"]["2"]["email"] == "a@example.com"
        assert s.is_account_disabled("2") is False

    # -- warnings ----------------------------------------------------------

    def test_disable_active_account_warns_but_sets_flag(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")  # becomes active
        self._seed(s, 2, "b@example.com")

        s.set_account_disabled("1", True)

        out = capsys.readouterr().out
        assert "active account" in out
        assert s.is_account_disabled("1") is True

    def test_disable_last_rotation_account_warns(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")

        s.set_account_disabled("1", True)
        capsys.readouterr()
        s.set_account_disabled("2", True)  # now nothing left in rotation

        assert "No accounts remain in rotation" in capsys.readouterr().out

    def test_disable_checks_the_rotation_with_the_lock_released(self, temp_home):
        """The check reads every account's stored login."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        check, free = s.switchable_account_numbers, []

        def checked():
            free.append(_lock_is_free(s))
            return check()

        with patch.object(s, "switchable_account_numbers", checked):
            s.set_account_disabled("2", True)

        assert free == [True]

    # -- display -----------------------------------------------------------

    def test_list_shows_disabled_marker(self, temp_home, capsys):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)
        capsys.readouterr()

        with patch.object(s, "_read_credentials", return_value=""), \
             patch.object(s, "_read_account_credentials", return_value=""):
            s.list_accounts()

        out = capsys.readouterr().out
        assert "(disabled)" in out
        # Marker attaches to the disabled row, not the enabled one.
        disabled_line = next(ln for ln in out.splitlines() if ln.strip().startswith("2:"))
        assert "(disabled)" in disabled_line

    def test_json_list_carries_disabled_field(self, temp_home):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        s.set_account_disabled("2", True)

        with patch.object(s, "_read_credentials", return_value=""), \
             patch.object(s, "_read_account_credentials", return_value=""):
            payload = s.list_accounts(json_output=True)

        rows = {r["number"]: r for r in payload["accounts"]}
        assert rows[2].get("disabled") is True
        # Additive: absent (not False) on enabled rows.
        assert "disabled" not in rows[1]


class TestDegradedReadProvenance:
    """M1 (stale-credential robustness): a credential read that fell back
    after a Keychain failure carries ``degraded=True`` — the bytes may be a
    stale generation (CC rotates keychain-only on macOS), so they may be
    ADOPTED/served but never CONSUMED (their rt POSTed)."""

    def test_an_empty_slot_under_pinned_file_mode_reads_as_empty(
        self, temp_home: Path
    ):
        """"Nothing stored" and "could not look" must stay distinguishable.

        ``keychain_unavailable`` exists so the UI can tell a slot whose
        credential could not be READ from one that genuinely has none — the
        first says "try again", the second says "re-add". Deriving it from
        ``_use_keychain()`` alone collapsed them under a pinned file mode: the
        empty slot reported keychain-unavailable, so the user was told not to
        re-add the credential that was in fact missing, which is the one action
        that fixes it.

        Fixed by the same provenance split as the degraded flag; pinned
        separately because it is a different consumer and a different remedy.
        """
        from claude_swap.credentials import Platform

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher.platform = Platform.MACOS
        store = switcher._store
        # we chose file mode; nothing failed, and the delete confirmed no
        # residual can shadow the file.
        store._pin_file_mode(residual_cleared=True)

        got = store._read_active_credentials()
        assert got.value == ""          # the premise: nothing stored
        assert got.keychain_unavailable is False, (
            "an empty slot reads as 'keychain unavailable', so the UI steers "
            "the user away from the re-add that would fix it"
        )

    def test_pinned_file_mode_is_not_a_degraded_read(self, temp_home: Path):
        """We wrote the file ourselves; it is the authority, not a stale copy.

        ``degraded`` means "this file may be behind — Claude Code writes
        rotations keychain-only, so a FAILED keychain read leaves us stale", and
        consume paths refuse those bytes. After ``_pin_file_mode`` that premise
        is inverted: nothing failed, we deliberately wrote the credential to the
        file and deleted the keychain item, and the file is what CC reads too.

        Deriving degraded from ``_use_keychain()`` conflates the two. Since
        ``_pin_file_mode`` is permanent by design (a best-effort keychain delete
        may have left a residual, so re-probing could resurrect the wrong
        account), the conflation disables active-token refresh for the whole
        process: one file-mode write and every later collect pass defers.
        """
        from claude_swap.credentials import Platform

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher.platform = Platform.MACOS      # the store reads this live
        store = switcher._store
        # Claude Code's own plaintext fallback, which is what we pinned onto.
        creds = temp_home / ".claude" / ".credentials.json"
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live", "refreshToken": "rt-live",
                "expiresAt": 9_999_999_999_000,
            }
        }))
        store._pin_file_mode(residual_cleared=True)
        assert store._read_active_credentials().degraded is False, (
            "a self-pinned file mode reads as a degraded keychain read, so "
            "cswap stops refreshing the active token for this process"
        )

    def _macos_switcher(self) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        return s

    def test_file_covered_keychain_failure_is_degraded(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        s = self._macos_switcher()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("FROM-FILE")
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)
        result = s._read_active_credentials()
        assert result.value == "FROM-FILE"
        assert result.keychain_unavailable is False  # display contract intact
        assert result.degraded is True               # consume ban signal

    def test_healthy_keychain_read_is_not_degraded(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        acct = macos_keychain.keychain_account_name()
        block_real_keychain.data[(CLAUDE_CODE_KEYCHAIN_SERVICE, acct)] = "FROM-KC"
        result = s._read_active_credentials()
        assert result.value == "FROM-KC"
        assert result.degraded is False

    def test_linux_file_read_is_not_degraded(self, temp_home: Path):
        s = ClaudeAccountSwitcher()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("FROM-FILE")
        result = s._read_active_credentials()
        assert result.value == "FROM-FILE"
        assert result.degraded is False

    def test_degraded_active_read_never_consumes(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        """The field incident: keychain unreadable, stale file+backup agree,
        token expired → the fetch path must NOT POST the (possibly superseded)
        rt. It defers with the keychain-unavailable sentinel; no strike."""
        from claude_swap.credentials import ActiveCredentials
        from claude_swap.json_output import USAGE_KEYCHAIN_UNAVAILABLE

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        stale = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-stale", "refreshToken": "rt-stale",
                "expiresAt": 1000,
            }
        })
        monkeypatch.setattr(
            switcher._store, "_read_active_credentials",
            lambda: ActiveCredentials(stale, False, True),
        )
        # as _build_accounts_info would, through the per-thread seam
        switcher._record_active_verdict(ActiveCredentials("", False, True))
        with patch.object(
                 switcher, "_read_account_credentials", return_value=stale
             ), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_refresh, \
             patch("claude_swap.oauth.try_fetch_usage_for_account") as mock_fetch:
            result = switcher._fetch_active_usage(
                "1", "test@example.com", stale
            )
        mock_refresh.assert_not_called()   # the rt is never consumed
        assert result.sentinel == USAGE_KEYCHAIN_UNAVAILABLE
        assert result.error is None        # no strike-advancing error



    def test_status_path_sets_the_degraded_flag_too(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        """`cswap --status` must arm the same guard the collect pass does.

        _build_accounts_info copies BOTH active.keychain_unavailable and
        active.degraded onto the switcher; _active_account_usage copies only
        the first. The guard in _fetch_active_usage reads _active_read_degraded,
        so on the status path it never fires and the stale rt is POSTed — the
        exact field incident this branch exists to prevent, reachable from a
        read-only command. Every test above sets the flag by hand ("as
        _build_accounts_info would"), so none of them notices it is not set.
        """
        from claude_swap.credentials import ActiveCredentials

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        stale = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-stale", "refreshToken": "rt-stale",
                "expiresAt": 1000,
            }
        })
        monkeypatch.setattr(
            s._store, "_read_active_credentials",
            lambda: ActiveCredentials(stale, False, True),   # degraded=True
        )
        assert s._active_read_degraded is False              # default

        with patch.object(s, "_read_account_credentials", return_value=stale), \
             patch("claude_swap.oauth.try_fetch_usage_for_account"):
            s._active_account_usage("1", "test@example.com", "")

        assert s._active_read_degraded is True, (
            "the status path leaves the degraded guard disarmed, so a stale "
            "refresh token is POSTed and a live account can be quarantined"
        )

class TestBackupReadTriState:
    """M1: a backup read that failed at the Keychain (not rc-44 absent) must
    be distinguishable from a genuinely absent backup — 'unreadable' shows
    keychain-unavailable, never 'no credentials / re-add'."""

    def _macos_switcher(self) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        return s

    def test_keychain_error_reports_unreadable(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        s = self._macos_switcher()
        monkeypatch.setattr(
            macos_keychain, "get_password",
            lambda *a, **k: (_ for _ in ()).throw(KeychainError("locked")),
        )
        value, unreadable = s._store._read_account_credentials_ex(
            "1", "test@example.com"
        )
        assert value == ""
        assert unreadable is True

    def test_absent_backup_is_not_unreadable(
        self, temp_home: Path, block_real_keychain
    ):
        s = self._macos_switcher()
        value, unreadable = s._store._read_account_credentials_ex(
            "1", "test@example.com"
        )
        assert value == ""
        assert unreadable is False

    def test_enc_file_read_is_not_unreadable(self, temp_home: Path):
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._store._write_account_credentials("1", "test@example.com", "CREDS")
        value, unreadable = s._store._read_account_credentials_ex(
            "1", "test@example.com"
        )
        assert value == "CREDS"
        assert unreadable is False

    def test_non_utf8_enc_is_corrupt_not_a_crash(self, temp_home: Path):
        # The .enc is the only backend here, so undecodable bytes have to reach
        # the same content-level verdict as bad base64 rather than raising out
        # of a reader every caller expects to answer with a value.
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        s._store._write_account_credentials("1", "test@example.com", "CREDS")
        s._store._backup_enc_path("1", "test@example.com").write_bytes(
            b"\xff\xfegarbled"
        )
        value, unreadable = s._store._read_account_credentials_ex(
            "1", "test@example.com"
        )
        assert value == ""
        assert unreadable is False


class TestEncPermissionDeniedIsUnreadable:
    """C1: a ``.enc`` that EXISTS but cannot be READ (mode 000) must not
    report the same ``("", False)`` as a genuinely absent one.

    The ``.enc`` is the ONLY backend on Linux/WSL/Windows, and it wins over
    the Keychain on macOS. ``_read_account_credentials`` already logs the
    ``OSError`` and swallows it; before the fix nothing propagated that
    swallow to ``_read_account_credentials_ex``'s verdict, so a slot holding
    a live refresh token but momentarily unreadable (permissions, a
    mid-unmount) read as "there is no backup" on every platform.
    """

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_unreadable_enc_is_not_absent_on_linux(self, temp_home: Path):
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        num, email = "3", "c@example.com"
        s._write_account_credentials(num, email, '{"access_token":"live"}')
        enc = s._backup_enc_path(num, email)
        assert enc.exists(), "premise: the backup landed in the .enc"

        # CONTROL A: readable -> value, not unreadable (instrument says YES)
        v_a, unread_a = s._store._read_account_credentials_ex(num, email)
        assert v_a and unread_a is False, f"control A broken: {(bool(v_a), unread_a)}"

        # CONTROL B: genuinely absent -> ("", False) (instrument says NO)
        v_b, unread_b = s._store._read_account_credentials_ex(
            "9", "nobody@example.com"
        )
        assert (v_b, unread_b) == ("", False), f"control B broken: {(v_b, unread_b)}"

        # THE PROBE: present but unreadable
        enc.chmod(0o000)
        try:
            v_c, unread_c = s._store._read_account_credentials_ex(num, email)
        finally:
            enc.chmod(0o600)

        assert unread_c is True, (
            f"({v_c!r}, {unread_c}) is byte-identical to the ABSENT control "
            f"({v_b!r}, {unread_b}). A backup that exists and holds a live "
            "refresh token read as 'there is no backup' on the only backend "
            "this platform has."
        )

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_unreadable_enc_is_not_absent_on_macos(
        self, temp_home: Path, block_real_keychain
    ):
        """Same probe on macOS, where the ``.enc`` wins over the Keychain:
        the Keychain has nothing for this slot, so a masked ``.enc`` read
        failure must not fall through to a clean Keychain miss."""
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        num, email = "3", "c@example.com"
        s._write_backup_enc(num, email, '{"access_token":"live"}')
        enc = s._backup_enc_path(num, email)

        v_a, unread_a = s._store._read_account_credentials_ex(num, email)
        assert v_a and unread_a is False, f"control A broken: {(bool(v_a), unread_a)}"

        v_b, unread_b = s._store._read_account_credentials_ex(
            "9", "nobody@example.com"
        )
        assert (v_b, unread_b) == ("", False), f"control B broken: {(v_b, unread_b)}"

        enc.chmod(0o000)
        try:
            v_c, unread_c = s._store._read_account_credentials_ex(num, email)
        finally:
            enc.chmod(0o600)

        assert unread_c is True, (
            f"({v_c!r}, {unread_c}) is byte-identical to the ABSENT control "
            f"({v_b!r}, {unread_b}) — the .enc-wins ordering let a masked "
            "read failure fall through to a clean Keychain miss."
        )


    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_unsearchable_credentials_dir_is_not_absent(self, temp_home: Path):
        """C2: the third instance, six lines above C1's fix. The
        ``enc_file.exists()`` probe's own ``OSError`` arm (an unsearchable
        ``credentials/`` dir — permissions, an NFS/SMB blip, a mid-unmount)
        swallowed into ``enc_present = False`` without ever touching
        ``failed``, so it produced the byte-identical ``("", False)`` C1 just
        fixed for the file itself.
        """
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        num, email = "3", "c@example.com"
        s._write_account_credentials(num, email, '{"access_token":"live"}')
        cred_dir = s._store._host.credentials_dir

        # CONTROL A: readable -> value, not unreadable (instrument says YES)
        v_a, unread_a = s._store._read_account_credentials_ex(num, email)
        assert v_a and unread_a is False, f"control A broken: {(bool(v_a), unread_a)}"

        # CONTROL B (C1's fixed arm): .enc unreadable -> unread=True, proves
        # the instrument CAN say unreadable.
        enc = s._backup_enc_path(num, email)
        enc.chmod(0o000)
        try:
            v_b, unread_b = s._store._read_account_credentials_ex(num, email)
        finally:
            enc.chmod(0o600)
        assert unread_b is True, f"control B broken: {(v_b, unread_b)}"

        # THE PROBE: the dir itself is unsearchable.
        cred_dir.chmod(0o000)
        try:
            v_c, unread_c = s._store._read_account_credentials_ex(num, email)
        finally:
            cred_dir.chmod(0o700)

        assert unread_c is True, (
            f"({v_c!r}, {unread_c}) is byte-identical to a genuinely ABSENT "
            "backup — an unsearchable credentials/ dir must not be condemned "
            "as 'there is no backup'"
        )


class TestBackupUnreadableDisplay:
    """M1: an idle slot whose backup is keychain-unreadable shows
    'keychain unavailable', never 'no credentials' (which nudges re-add)."""

    def test_idle_slot_unreadable_backup_shows_keychain_unavailable(
        self, temp_home: Path, monkeypatch, block_real_keychain,
        sample_sequence_data: dict,
    ):
        from claude_swap.json_output import (
            USAGE_KEYCHAIN_UNAVAILABLE, USAGE_NO_CREDENTIALS,
        )
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        monkeypatch.setattr(
            macos_keychain, "get_password",
            lambda *a, **k: (_ for _ in ()).throw(KeychainError("locked")),
        )
        # idle slot (is_active=False), empty creds, keychain pinned unusable
        s._store._read_account_credentials_ex("2", "b@example.com")  # pins cache
        info = (2, "b@example.com", "", "", False, "", "")
        assert s._static_usage_sentinel(info) == USAGE_KEYCHAIN_UNAVAILABLE

    def test_idle_slot_absent_backup_still_no_credentials(
        self, temp_home: Path, block_real_keychain,
    ):
        from claude_swap.json_output import USAGE_NO_CREDENTIALS
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        info = (2, "b@example.com", "", "", False, "", "")
        assert s._static_usage_sentinel(info) == USAGE_NO_CREDENTIALS

    # -- I-1: the active-slot branch collapses the same tri-state on Linux --

    def test_active_slot_unreadable_credential_shows_keychain_unavailable_on_linux(
        self, temp_home: Path,
    ):
        """``_static_usage_sentinel``'s active branch used
        ``self._active_keychain_unavailable`` alone, which is False on
        Linux/WSL/Windows even when the plaintext ``.credentials.json`` read
        outright FAILED (``credentials.py:527`` sets
        ``keychain_failed = keychain_failed`` — always False off macOS).
        ``ActiveCredentials.value is None`` is the only surviving signal
        there; ``.value or ""`` at the call site discards it before it ever
        reaches here, so the info row's ``creds`` looks genuinely empty.
        Platform-independent reproduction: the read error comes from the
        plaintext file, not the Keychain.
        """
        from claude_swap.json_output import USAGE_KEYCHAIN_UNAVAILABLE

        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()

        live = json.dumps({"claudeAiOauth": {"accessToken": "sk-live"}})
        cred_path = temp_home / ".claude" / ".credentials.json"
        cred_path.write_text(live, encoding="utf-8")

        # CONTROL: readable -> no sentinel (a real credential to fetch).
        active = s._store._read_active_credentials()
        s._record_active_verdict(active)
        info_ok = (1, "a@example.com", "", "", True, active.value or "", "")
        assert s._static_usage_sentinel(info_ok) is None, "control broken"

        # PROBE: the read FAILS -> keychain unavailable, not "no credentials"
        # (which would nudge the user into an unneeded re-add).
        #
        # The failure is injected at `read_text`, not via `chmod(0o000)`:
        # POSIX mode bits do not deny the owner a read on Windows, so the
        # chmod version READ THE FILE BACK there and the probe asserted
        # against a healthy value (measured: CI test-windows, `assert
        # '{"claudeAiOauth": ...}' is None`). The defect under test is
        # platform-independent — `credentials.py`'s file-read-error arm
        # returns `value=None` on every platform — so skipping Windows would
        # drop real coverage for a fault that exists there. Injecting the
        # OSError reproduces the same arm everywhere.
        real_read_text = Path.read_text

        def failing_read_text(self_path, *a, **kw):
            if self_path == cred_path:
                raise PermissionError(13, "Permission denied")
            return real_read_text(self_path, *a, **kw)

        with patch.object(Path, "read_text", failing_read_text):
            active_bad = s._store._read_active_credentials()
        assert active_bad.value is None, "premise: unreadable file gives value=None"
        assert active_bad.keychain_unavailable is False, (
            "premise: Linux never sets this True"
        )
        s._record_active_verdict(active_bad)
        info_bad = (1, "a@example.com", "", "", True, active_bad.value or "", "")
        assert s._static_usage_sentinel(info_bad) == USAGE_KEYCHAIN_UNAVAILABLE


class TestSwitchUnreadableBackup:
    """M1: switching to a slot whose backup is keychain-unreadable errors
    with 'keychain locked/unavailable', never the re-add instruction."""

    def test_switch_to_unreadable_backup_says_keychain(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch, block_real_keychain,
    ):
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        monkeypatch.setattr(
            macos_keychain, "get_password",
            lambda *a, **k: (_ for _ in ()).throw(KeychainError("locked")),
        )
        with pytest.raises(SwitchError) as exc:
            s.switch_to("2")
        msg = str(exc.value).lower()
        assert "keychain" in msg
        assert "add-account" not in msg   # the remedy must not be a re-add

    def test_normal_path_switch_to_unreadable_backup_says_keychain(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
        block_real_keychain,
    ):
        """The SAME promise on the ordinary `cswap switch`.

        _perform_switch has two target-read sites. The M1 test above lands on
        the DIRECT-ACTIVATION branch, because its fixture's live identity
        (test@example.com) matches no slot, so `current_account is None`. That
        is the fresh-machine / post-import / --force path. Every ordinary
        switch on a working install — a live login that DOES resolve to a slot
        — takes the NORMAL branch, which still sends the user to a re-add.
        """
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        # A live login that resolves to slot 1, so the switch takes the
        # normal (back-up-current-then-activate) branch.
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, {"oauthAccount": {
            "emailAddress": "account1@example.com",
            "accountUuid": "uuid-1",
            "organizationUuid": "", "organizationName": "",
        }})
        # Readable from the plaintext fallback, so slot 1 resolves even with
        # every Keychain read denied.
        live = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 9999999999000}})
        s._store._write_active_credentials_file(live)
        # Slot 2 stores a login of its own: one that held the live login
        # would make slot 2 the active slot.
        s._write_account_credentials("2", "account2@example.com", json.dumps(
            {"claudeAiOauth": {
                "accessToken": "sk-2", "refreshToken": "rt-2",
                "expiresAt": 9999999999000}}))
        s._write_account_config("2", "account2@example.com", json.dumps(
            {"oauthAccount": {"emailAddress": "account2@example.com",
                              "accountUuid": "uuid-2",
                              "organizationUuid": "",
                              "organizationName": ""}}))
        assert s.current_account_number() == "1"

        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        with pytest.raises(SwitchError) as exc:
            s.switch_to("2")
        msg = str(exc.value).lower()
        assert "keychain" in msg
        assert "add-account" not in msg   # the remedy must not be a re-add


class TestConsumeGate:
    """M2: every backup-refresh-token POST is serialized by the consume lock —
    locked re-read → unlocked POST → reacquire-and-CAS persist. Two call sites
    take that lock (this gate and `_fetch_active_usage`'s recovery branch), so
    what is single is the serialization, not the call site."""

    _OLD = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-old", "refreshToken": "rt-old",
            "expiresAt": 1000,
        }
    })
    _NEW = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-new",
            "expiresAt": 9999999999000,
        }
    })

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    def test_gate_rereads_under_lock_and_posts_rereread_bytes(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The POST must consume the bytes RE-READ under the lock, not the
        caller's snapshot — a fresher backup written since the caller read
        means the caller's rt is the consumed predecessor."""
        s = self._switcher(sample_sequence_data)
        fresher = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-fresher", "refreshToken": "rt-fresher",
                "expiresAt": 2000,
            }
        })
        s._write_account_credentials("1", "test@example.com", fresher)
        posted = {}

        def mock_refresh(credentials, **kw):
            posted["creds"] = credentials
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            # caller holds a STALE snapshot (_OLD); gate must ignore it
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted["creds"] == fresher      # re-read bytes, not snapshot
        assert result.credentials == self._NEW
        assert s._read_account_credentials("1", "test@example.com") == self._NEW

    def test_gate_cas_persist_detects_racing_writer(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """If the backup's lineage moved while our POST was in flight,
        a writer won the race: the successor is stashed (never discarded),
        the store's newer lineage is adopted, nothing overwritten."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        racer = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-racer", "refreshToken": "rt-racer",
                "expiresAt": 8888888888000,
            }
        })

        def mock_refresh(credentials, **kw):
            # while the POST is in flight, another writer replaces the backup
            s._store._write_account_credentials(
                "1", "test@example.com", racer
            )
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        # racer's write survives; our successor was stashed, not written over it
        assert s._read_account_credentials("1", "test@example.com") == racer
        assert result.credentials == racer      # adopt the store's newer lineage
        unclaimed = s.list_unclaimed_credentials()
        assert unclaimed, "consumed successor must be stashed, never discarded"

    @staticmethod
    def _refresh_lines(caplog):
        return [
            r.getMessage() for r in caplog.records
            if r.getMessage().startswith("Refresh ")
        ]

    def test_a_refresh_is_bracketed_in_the_log(
        self, temp_home: Path, sample_sequence_data: dict, caplog
    ):
        """One line before the POST with the grant about to be sent, one after
        the write with its successor: the default log shows the whole chain."""
        import logging

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        old = oauth.credential_fingerprint(self._OLD)[:19]
        new = oauth.credential_fingerprint(self._NEW)[:19]
        assert self._refresh_lines(caplog) == [
            f"Refresh starting for account 1 ({old}).",
            f"Refresh for account 1 saved its successor ({new}).",
        ]
        assert "rt-old" not in caplog.text and "rt-new" not in caplog.text

    def test_the_gate_names_the_slot_it_posts_for(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)) as post:
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert post.call_args.kwargs["slot"] == "1"

    def test_the_gate_waits_as_long_as_claude_code_does(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Once the request is out, giving up on a slow reply loses the
        successor (issue #596: a reply that outlasted a 10 s wait)."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)) as post:
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert oauth.GATE_REFRESH_TIMEOUT_S == 30.0
        assert post.call_args.kwargs["timeout_s"] == oauth.GATE_REFRESH_TIMEOUT_S

    def test_a_refresh_without_a_successor_says_how_it_ended(
        self, temp_home: Path, sample_sequence_data: dict, caplog
    ):
        import logging

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        old = oauth.credential_fingerprint(self._OLD)[:19]
        assert self._refresh_lines(caplog) == [
            f"Refresh starting for account 1 ({old}).",
            "Refresh for account 1 ended without a successor (invalid_grant).",
        ]

    @staticmethod
    def _row(s: ClaudeAccountSwitcher) -> UsageEntry:
        return s._usage_store.entries({"1": ("test@example.com", "")})["1"]

    def test_a_refused_login_strikes_the_slot(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        row = self._row(s)
        assert row.auth_dead_strikes == 1
        assert row.token_dead(stored_fp=oauth.credential_fingerprint(self._OLD))
        assert not row.token_dead(stored_fp=oauth.credential_fingerprint(self._NEW))

    @pytest.mark.parametrize("error", ["transient", "invalid_client"])
    def test_a_failure_that_is_no_verdict_on_the_login_does_not_strike(
        self, temp_home: Path, sample_sequence_data: dict, error: str
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, error)):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert self._row(s) == UsageEntry()

    def test_a_refusal_of_a_login_replaced_meanwhile_does_not_strike(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A new login reaches the slot while the old one is being refused."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        def refuse(credentials, **kw):
            s._store._write_account_credentials(
                "1", "test@example.com", self._NEW
            )
            return oauth.RefreshOutcome(None, "invalid_grant")

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refuse):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert self._row(s) == UsageEntry()

    def test_a_refused_backup_does_not_strike_under_a_live_session(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The running claude refreshed its own copy, which spent the
        backup's refresh token: the account itself is signed in."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        records = s._session_dir("1", "test@example.com") / "sessions"
        records.mkdir(parents=True)
        (records / f"{os.getpid()}.json").write_text(
            json.dumps({"pid": os.getpid()})
        )

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert self._row(s) == UsageEntry()

    def test_a_refusal_met_by_a_usage_check_counts_once(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The collector holds the row's lease and records the outcome of the
        refresh it asked the gate for."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        refused = urllib.error.HTTPError("u", 401, "no", {}, None)

        with patch("claude_swap.oauth.request_usage_data", side_effect=refused), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")) as post:
            s._collect_usage_entries(s._build_accounts_info(), fetch={"1"})

        post.assert_called_once()
        row = self._row(s)
        assert (row.auth_dead_strikes, row.consecutive_failures) == (1, 1)

    def test_a_refusal_that_cannot_be_recorded_does_not_raise(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")), \
             patch.object(s._usage_store, "record", side_effect=OSError("full")):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert result.error == "invalid_grant"

    def test_an_interrupted_refresh_leaves_only_its_start_line(
        self, temp_home: Path, sample_sequence_data: dict, caplog
    ):
        """What the pair is for: a process stopped between the POST and the
        reply writes nothing more, and the start line alone shows it."""
        import logging

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=KeyboardInterrupt), \
             caplog.at_level(logging.INFO, logger="claude-swap"), \
             pytest.raises(KeyboardInterrupt):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        old = oauth.credential_fingerprint(self._OLD)[:19]
        assert self._refresh_lines(caplog) == [
            f"Refresh starting for account 1 ({old}).",
        ]

    def test_a_declined_refresh_writes_no_start_line(
        self, temp_home: Path, sample_sequence_data: dict, caplog
    ):
        """The start line means a POST is about to go out, so a gate that
        declines before the POST must not write it."""
        import logging

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._write_credentials(self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post, \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        post.assert_not_called()
        assert self._refresh_lines(caplog) == []

    def test_gate_leaves_a_grant_the_live_login_holds(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The live login holding the same refresh token means Claude Code
        renews it. The gate saves a successor to the backup only, so a POST
        here would leave the live store on a spent grant (#590)."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._write_credentials(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live", "refreshToken": "rt-old",
                "expiresAt": 1000,
            }
        }))

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        post.assert_not_called()
        assert result.error == "live-login"
        assert result.credentials is None
        assert result.consumed_fp == oauth.credential_fingerprint(self._OLD)
        assert s._read_account_credentials("1", "test@example.com") == self._OLD

    def test_gate_refreshes_when_the_live_login_is_another_grant(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Another account's live login is no reason to hold back."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._write_credentials(json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-live", "refreshToken": "rt-other",
                "expiresAt": 1000,
            }
        }))

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)) as post:
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        post.assert_called_once()
        assert result.error is None
        assert s._read_account_credentials("1", "test@example.com") == self._NEW

    def test_gate_refreshes_when_there_is_no_live_login(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A live store that was read and is empty holds nobody's grant."""
        from claude_swap.credentials import ActiveCredentials

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch.object(s, "_read_active_credentials",
                          return_value=ActiveCredentials("", False)), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)) as post:
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        post.assert_called_once()
        assert result.error is None

    @pytest.mark.parametrize(
        "value, keychain_unavailable, degraded",
        [
            (None, False, False),
            ("", True, True),
            # The Keychain read failed and the fallback file answered with
            # another account's login: the Keychain may still hold this grant.
            ('{"claudeAiOauth": {"accessToken": "a", "refreshToken": '
             '"rt-other", "expiresAt": 1000}}', False, True),
        ],
        ids=["read-error", "keychain-unavailable", "fallback-served"],
    )
    def test_gate_defers_when_the_live_login_cannot_be_read_for_certain(
        self, temp_home: Path, sample_sequence_data: dict,
        value, keychain_unavailable, degraded,
    ):
        """Whether the live login holds the grant is unknown, so nothing is
        POSTed and nothing strikes: the next pass reads again."""
        from claude_swap.credentials import ActiveCredentials

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch.object(
            s, "_read_active_credentials",
            return_value=ActiveCredentials(value, keychain_unavailable, degraded),
        ), patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        post.assert_not_called()
        assert result.error == "transient"
        assert result.credentials is None
        assert s._read_account_credentials("1", "test@example.com") == self._OLD

    def test_gate_prefers_newer_session_profile_lineage(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A dead session profile holding a NEWER lineage than the backup
        (claude rotated inside the profile — #96's shape) means the backup rt
        is the consumed predecessor: the gate must resync profile→backup and
        POST the profile's rt, never the backup's."""
        from claude_swap.session import session_dir_for
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        profile_newer = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-prof", "refreshToken": "rt-prof",
                "expiresAt": 5000,   # newer generation than backup's 1000
            }
        })
        sdir = session_dir_for(s.backup_dir, "1", "test@example.com")
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / ".credentials.json").write_text(profile_newer)
        posted = {}

        def mock_refresh(credentials, **kw):
            posted["creds"] = credentials
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch.object(s, "_live_session_pids", return_value=[]):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted["creds"] == profile_newer

    def test_gate_invalid_grant_returns_error_without_persist(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert result.error == "invalid_grant"
        # the dead bytes stay put — no destructive write
        assert s._read_account_credentials("1", "test@example.com") == self._OLD

    def _stash_successor_of(self, s, credentials: str, consumed: str) -> None:
        """A prior gate consumed `consumed`'s grant and could not persist
        `credentials`; the store still holds `consumed`."""
        s._store._write_unclaimed_credential(credentials, {
            "reason": "consume-gate-persist-failed",
            "configSlot": "1",
            "consumedFp": oauth.credential_fingerprint(consumed),
            "fingerprint": oauth.credential_fingerprint(credentials),
        })

    def test_an_unreadable_stash_manifest_defers_instead_of_posting(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """A manifest that cannot be READ is not a manifest with no rows.

        `_read_stash_manifest` collapses every failure to `{}`, and
        `_adopt_stashed_successor` iterates manifest rows only — so with a
        stash pending (store = the spent generation) and the manifest
        momentarily unreadable, the gate is blind to the successor and POSTs
        the generation whose grant is already spent. That POST is the one
        this whole gate exists to prevent, and the failure is CORRELATED: the
        stash exists because storage I/O already failed once.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        self._stash_successor_of(s, self._NEW, self._OLD)

        # Both readers, so the simulation does not depend on WHICH one the
        # manifest reader happens to use — a patch that misses the real call
        # stops simulating anything, and the gate then reads a healthy
        # manifest while the test still claims to be testing an unreadable one.
        def _deny(real):
            def denied(self_path, *a, **kw):
                if self_path.name == ".unclaimed-manifest.json":
                    raise PermissionError(13, "Permission denied")
                return real(self_path, *a, **kw)
            return denied

        monkeypatch.setattr(Path, "read_bytes", _deny(Path.read_bytes))
        monkeypatch.setattr(Path, "read_text", _deny(Path.read_text))
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [], (
            "POSTed the spent generation while its successor sat in a stash "
            "the gate could not see"
        )
        assert result.error == "stash-unreadable"

    def test_a_stash_write_refuses_an_unreadable_manifest(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """The mutator read the plain wrapper, which discards the verdict.

        A stash writer that reads an unreadable-but-VALID manifest as `{}`
        does not merely miss rows: `_write_stash_manifest` then finds the file
        unparseable too, renames the good manifest aside, and writes a fresh
        one holding only the new row. Every previously mapped successor is
        orphaned in one step — and this runs in exactly the correlated setting
        where a stash is being written because storage already misbehaved.

        `_write_unclaimed_credential`'s own contract is that a failed stash
        must be LOUD, because callers treat a successful one as the licence to
        overwrite the live store.
        """
        s = self._switcher(sample_sequence_data)
        self._stash_successor_of(s, self._NEW, self._OLD)
        path = s._store._stash_manifest_path()
        before = path.read_bytes()

        deny = [True]

        def _deny(real):
            def denied(self_path, *a, **kw):
                if deny[0] and self_path.name == ".unclaimed-manifest.json":
                    raise PermissionError(13, "Permission denied")
                return real(self_path, *a, **kw)
            return denied

        monkeypatch.setattr(Path, "read_bytes", _deny(Path.read_bytes))
        monkeypatch.setattr(Path, "read_text", _deny(Path.read_text))

        with pytest.raises(CredentialReadError):
            s._store._write_unclaimed_credential(self._OLD, {
                "reason": "consume-gate-persist-failed", "configSlot": "1",
            })

        deny[0] = False
        assert path.read_bytes() == before, (
            "renamed a healthy manifest aside and replaced it with one row — "
            "every other slot's stashed successor is now unmappable"
        )
        assert not list(
            s.credentials_dir.glob(".unclaimed-manifest.json.corrupt-*")
        ), "set a READABLE manifest aside as corrupt"

    def test_the_purge_exit_the_fail_closed_message_names_actually_works(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A remedy named in an error message has to be a remedy.

        Failing closed on corrupt+orphans is only defensible because the
        operator has a way out, and the message names one: `cswap unclaimed`
        to see them, `--purge` to drop one. Both run against a CORRUPT
        manifest, so the mutator must NOT refuse there — which is why its
        refusal is scoped to `unreadable`. Walk the whole exit rather than
        asserting the sentence.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        self._stash_successor_of(s, self._NEW, self._OLD)
        s._store._stash_manifest_path().write_text("{not json at all")

        # 1. the operator can SEE the orphan, by glob, with no readable rows
        listed = s.list_unclaimed_credentials()
        assert listed, "corrupt manifest hid the orphan from `cswap unclaimed`"

        # 2. and can DROP it — the mutator does not refuse on corrupt
        for entry_id in list(listed):
            s._store._remove_unclaimed_credential(entry_id)

        # 3. after which nothing is at risk and the slot moves again
        assert s._store._stash_entry_files_exist() is False
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [self._OLD], "the documented exit did not unblock it"
        assert result.error is None

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_an_unlistable_dir_counts_as_entries_at_risk(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The corrupt policy asks "is anything at risk"; not knowing is YES.

        `_stash_entry_files_exist` is what lets a corrupt manifest proceed, so
        a scan that FAILS must not read as "nothing on disk" — that is the
        empty-means-safe conflation this whole PR removes, one level down. The
        caller spends a grant on this answer.

        The REAL state, not a monkeypatched scan. The first version of this
        test patched `Path.glob` to raise — and passed against a detector
        whose except arm was dead code, because `glob` SUPPRESSES scan
        OSErrors (3.14: a searchable-but-unlistable dir answers `[]`, no
        raise, with the orphan sitting right there). A test that fakes the
        raise cannot see that the raise never happens; only the state itself
        can.
        """
        s = self._switcher(sample_sequence_data)
        self._stash_successor_of(s, self._NEW, self._OLD)
        assert s._store._stash_entry_files_exist() is True, "test premise"

        cred_dir = s._store._host.credentials_dir
        os.chmod(cred_dir, 0o311)  # searchable (files reachable), unlistable
        try:
            assert s._store._stash_entry_files_exist() is True
        finally:
            os.chmod(cred_dir, 0o700)

    def test_a_missing_credentials_dir_is_provably_nothing_stashed(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The one scan failure that answers False: no dir, nothing ever
        stashed. Folding it into the at-risk arm would fail a corrupt-manifest
        slot closed on a machine that never stashed anything — permanently,
        since with no entries there is no purge exit to walk."""
        s = self._switcher(sample_sequence_data)
        cred_dir = s._store._host.credentials_dir
        if cred_dir.is_dir():
            import shutil as _shutil

            _shutil.rmtree(cred_dir)

        assert s._store._stash_entry_files_exist() is False

    def test_a_manifest_without_a_dict_entries_member_is_corrupt(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Parseable-but-structurally-wrong is corrupt, not ok-with-no-rows.

        `{"entries": "bogus"}` decodes and parses, so it reaches neither the
        unreadable nor the unparseable arm — and reading it as `"ok"` with no
        rows bypasses the corrupt+orphans fail-closed condition exactly the
        way unparseable bytes used to. The rows are equally unestablishable in
        both shapes, so both get the corrupt verdict.
        """
        s = self._switcher(sample_sequence_data)
        for payload in ('{"schemaVersion": 1, "entries": "bogus"}',
                        '{"schemaVersion": 1}'):
            s._store._stash_manifest_path().write_text(payload)
            entries, verdict = s._store._read_stash_manifest_ex()
            assert (entries, verdict) == ({}, "corrupt"), payload

    def test_a_corrupt_manifest_with_orphan_entries_fails_closed(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Corrupt + orphan bytes on disk: a successor may be pending.

        The `{}` reading costs a POST of the slot's spent generation, which
        does not "self-heal at the cost of one POST" — it returns
        invalid_grant, and the gate returns before any manifest write, so
        nothing is ever set aside. The exit is the operator's
        (`cswap unclaimed --purge`, which still lists orphans by glob), not a
        POST that strikes a live account.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        self._stash_successor_of(s, self._NEW, self._OLD)
        s._store._stash_manifest_path().write_text("{not json at all")
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(None, "invalid_grant")

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [], "POSTed a spent grant with a successor on disk"
        assert result.error == "stash-unreadable"

    def test_a_corrupt_manifest_still_posts_rather_than_deadlocking(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """CORRUPT with NOTHING to protect: set aside and proceed.

        No orphan entry files exist, so `{}` is not a guess about whether a
        successor is pending — there are provably no bytes on disk to lose.
        Failing closed here would deadlock for nothing: the repair is
        ``_write_stash_manifest`` renaming the bad file aside, and that runs
        only on a manifest WRITE, which deferring is precisely what prevents.

        The sibling test covers corrupt WITH orphan entries, where a pending
        successor may exist and the answer flips to fail-closed. The earlier
        version of THIS test stashed a successor and mocked the POST of the
        spent generation to succeed — a world that cannot happen, which is
        what made "self-heal at the cost of one POST" look true.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._store._stash_manifest_path().write_text("{not json at all")
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [self._OLD], "a corrupt manifest froze the slot"
        assert result.error is None

    def test_a_manifest_of_invalid_utf8_is_corrupt_not_unreadable(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Undecodable BYTES are corrupt, not inaccessible.

        `read_text` raises UnicodeDecodeError — a ValueError, not an OSError —
        so a verdict that splits on OSError alone lets it escape the reader
        entirely. The old single `except Exception` swallowed it to `{}`;
        losing that is a regression the unreadable/corrupt split can introduce
        silently, because the two named failure modes both still pass.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        self._stash_successor_of(s, self._NEW, self._OLD)
        s._store._stash_manifest_path().write_bytes(b"\xff\xfe\x00not utf8")

        entries, verdict = s._store._read_stash_manifest_ex()

        assert (entries, verdict) == ({}, "corrupt")

    def test_a_readable_empty_manifest_still_posts(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The control. Nothing stashed really does mean nothing to adopt —
        without this, the test above passes on a gate that never POSTs."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [self._OLD]
        assert result.error is None

    def test_a_removed_slot_defers_instead_of_posting_the_snapshot(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """`refresh_input = current or snapshot` resurrects a deleted account.

        A slot removed between the caller's read and this gate's locked
        re-read comes back ABSENT (not unreadable), and the `or` falls back to
        the caller's snapshot: the gate spends a grant and stashes the
        successor of an account the user just deleted. The CAS branch twenty
        lines later already refuses to write that successor back
        (`consume-gate-slot-removed`) — this is the same rule, one step
        earlier, before the grant is spent rather than after.

        All three production callers source their snapshot from the backup
        store, so an absent re-read really does mean removed.
        """
        s = self._switcher(sample_sequence_data)
        # No stored credential for slot 1: `cswap remove` landed first.
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [], "spent a grant for a slot that no longer exists"
        assert result.error == "transient"
        assert not s.list_unclaimed_credentials(), (
            "stashed a successor for an account the user deleted"
        )


    def test_an_absent_slot_defers_even_when_a_newer_profile_exists(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The defer must not quietly regress into a heal.

        With `or snapshot` gone, the session-profile precedence block below is
        no longer reachable for an ABSENT slot — it used to resync that
        profile into the empty slot and POST it. That is the resurrect class
        this PR forbids everywhere else, and the same verdict the CAS branch
        reaches for a slot emptied mid-POST: a half-finished delete must not
        be undone by a background poll. The wiped-keychain case keeps its
        documented remedy (re-add).

        Pinned because it is defined behaviour on a path no test covered
        before, which is exactly the kind that gets "fixed" back.
        """
        from claude_swap.session import session_dir_for
        s = self._switcher(sample_sequence_data)
        # No stored credential for slot 1 — but a profile that outlived it.
        profile_newer = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-prof", "refreshToken": "rt-prof",
                "expiresAt": 9999999999000,
            }
        })
        sdir = session_dir_for(s.backup_dir, "1", "test@example.com")
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / ".credentials.json").write_text(profile_newer)
        posted = []

        def mock_refresh(credentials, **kw):
            posted.append(credentials)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch.object(s, "_live_session_pids", return_value=[]):
            result = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert posted == [], "healed a removed slot from its surviving profile"
        assert result.error == "transient"
        assert not s._read_account_credentials("1", "test@example.com"), (
            "resurrected the slot's stored credential from the profile"
        )

    _AHEAD = json.dumps({
        "claudeAiOauth": {
            "accessToken": "sk-prof", "refreshToken": "rt-prof",
            "expiresAt": 5000,
        }
    })

    def _profile_holding(self, s, creds: str):
        from claude_swap.session import session_dir_for
        sdir = session_dir_for(s.backup_dir, "1", "test@example.com")
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / ".credentials.json").write_text(creds)
        return sdir

    def _gate_once(self, s, post=None):
        """One gate pass whose POST spends ``_OLD``'s grant; ``post`` runs
        once the server has answered."""
        def refresh(credentials, **kw):
            if post:
                post()
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refresh), \
             patch.object(s, "_live_session_pids", return_value=[]):
            return s.consume_backup_grant("1", "test@example.com", self._OLD)

    @pytest.mark.parametrize(
        "at", ["slot-write", "slot-lock", "stash-after-a-failed-write"]
    )
    def test_an_interrupted_save_sets_the_login_aside(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch, at: str,
    ):
        from claude_swap.session import is_session_stale
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        sdir = self._profile_holding(s, self._OLD)
        interrupt = KeyboardInterrupt(at)
        real_stash = s._store._write_unclaimed_credential
        stashes = []

        def interrupted_first_stash(*args):
            stashes.append(args)
            if len(stashes) == 1:
                raise interrupt
            return real_stash(*args)

        def arm():
            if at == "slot-write":
                monkeypatch.setattr(s, "_write_account_credentials",
                                    MagicMock(side_effect=interrupt))
            elif at == "slot-lock":
                lock = MagicMock()
                lock.return_value.__enter__.side_effect = interrupt
                monkeypatch.setattr("claude_swap.switcher.FileLock", lock)
            else:
                monkeypatch.setattr(s, "_write_account_credentials",
                                    MagicMock(side_effect=OSError("disk full")))
                monkeypatch.setattr(s._store, "_write_unclaimed_credential",
                                    interrupted_first_stash)

        with pytest.raises(KeyboardInterrupt) as raised:
            self._gate_once(s, arm)

        assert raised.value is interrupt
        (entry,) = s.list_unclaimed_credentials().values()
        assert entry["reason"] == "consume-gate-interrupted"
        assert entry["consumedFp"] == oauth.credential_fingerprint(self._OLD)
        assert is_session_stale(sdir), "the profile holds the spent grant"

    @pytest.mark.parametrize(
        "second", [KeyboardInterrupt("second"), OSError("disk full")],
        ids=["second-ctrl-c", "failed-write"],
    )
    def test_the_first_interrupt_survives_a_stash_that_does_not_land(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch, caplog,
        second: BaseException,
    ):
        from claude_swap.session import is_session_stale
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        sdir = self._profile_holding(s, self._OLD)
        first = KeyboardInterrupt("first")

        def arm():
            monkeypatch.setattr(s, "_write_account_credentials",
                                MagicMock(side_effect=first))
            monkeypatch.setattr(s._store, "_write_unclaimed_credential",
                                MagicMock(side_effect=second))

        with pytest.raises(KeyboardInterrupt) as raised:
            self._gate_once(s, arm)

        assert raised.value is first
        assert "could not be stashed" in caplog.text
        assert is_session_stale(sdir)

    def test_a_normal_refresh_writes_no_unclaimed_file(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        stash = MagicMock()
        monkeypatch.setattr(s._store, "_write_unclaimed_credential", stash)

        out = self._gate_once(s)

        assert out.error is None
        stash.assert_not_called()

    @pytest.mark.parametrize("profile", [_AHEAD, _OLD], ids=["resynced", "level"])
    def test_a_profile_holding_the_spent_grant_is_not_left_reusable(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
        profile: str,
    ):
        """The gate POSTs the grant a quiescent profile holds when the profile
        is ahead of the backup (the resync copies it in first) AND when it is
        level with it already (a plain bootstrap, or an adopt). #638 keeps a
        profile that a write leaves level with the backup, so only the gate
        can say that grant was spent: when the persist after the
        POST fails, a profile left unmarked passes `setup_session`'s reuse
        check (checked before the gate that would adopt the stash) and
        launches claude on the spent refresh token."""
        from claude_swap.session import is_session_stale
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        sdir = self._profile_holding(s, profile)

        def arm():
            monkeypatch.setattr(s, "_write_account_credentials",
                                MagicMock(side_effect=OSError("disk full")))

        out = self._gate_once(s, arm)

        assert out.error == "transient" and out.credentials == self._NEW
        assert s.list_unclaimed_credentials(), "successor must be stashed"
        assert is_session_stale(sdir), (
            "the profile's refresh token was spent by the POST, and "
            "nothing keeps `cswap run` from reusing it"
        )

    @pytest.mark.parametrize("mark, interrupted", [
        (MagicMock(return_value=False), False),
        (MagicMock(side_effect=OSError("read-only")), False),
        (MagicMock(side_effect=OSError("read-only")), True),
    ], ids=["not-written", "raises", "raises-during-an-interrupt"])
    def test_a_mark_that_cannot_be_written_is_logged(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch, caplog,
        mark: MagicMock, interrupted: bool,
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        self._profile_holding(s, self._OLD)
        monkeypatch.setattr("claude_swap.session.mark_session_stale", mark)
        fault = KeyboardInterrupt() if interrupted else OSError("disk full")

        def arm():
            monkeypatch.setattr(s, "_write_account_credentials",
                                MagicMock(side_effect=fault))

        if interrupted:
            with pytest.raises(KeyboardInterrupt) as raised:
                self._gate_once(s, arm)
            assert raised.value is fault
        else:
            assert self._gate_once(s, arm).stashed

        assert "could not be marked stale" in caplog.text

    def test_a_swap_that_cannot_save_a_set_aside_login_says_nothing_changed(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._write_account_credentials("2", "account2@example.com", self._NEW)
        s._store._write_unclaimed_credential(self._NEW, {
            "reason": "consume-gate-persist-failed",
            "configSlot": "1",
            "consumedFp": oauth.credential_fingerprint(self._OLD),
            "fingerprint": oauth.credential_fingerprint(self._NEW),
        })

        def full_disk(*args, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(s._store, "_write_account_credentials", full_disk)

        with pytest.raises(ConfigError, match="Nothing was changed. Fix the storage"):
            s.swap_accounts("1", "2")


class TestInactiveRefreshRoutesThroughGate:
    """M2: the collector's inactive-account refresh consumes via the gate,
    not via a direct POST of its own snapshot."""

    def test_expired_inactive_fetch_uses_gate(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        sample_sequence_data["accounts"]["2"] = {
            "email": "b@example.com", "uuid": "u2",
            "organizationUuid": "", "organizationName": "",
        }
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        expired = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-old", "refreshToken": "rt-old",
                "expiresAt": 1000,
            }
        })
        s._write_account_credentials("2", "b@example.com", expired)
        fresh = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-new", "refreshToken": "rt-new",
                "expiresAt": 9999999999000,
            }
        })
        gate = {}

        def mock_gate(num, email, snapshot):
            gate["args"] = (num, email)
            s._store._write_account_credentials(num, email, fresh)
            return oauth.RefreshOutcome(fresh, None)

        monkeypatch.setattr(s, "consume_backup_grant", mock_gate)
        direct = {}

        def direct_post(*a, **k):
            direct["called"] = True
            return oauth.RefreshOutcome(None, "transient")

        asked = []

        def usage(access_token, **_kw):
            asked.append(access_token)
            if access_token == "sk-old":
                raise _usage_refused()
            return {"five_hour": {"utilization": 5}}

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=direct_post), \
             patch.object(s, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.request_usage_data", side_effect=usage):
            info = (2, "b@example.com", "", "", False, expired, "")
            record = s._fetch_account_usage(info)

        assert gate["args"] == ("2", "b@example.com")
        assert "called" not in direct
        assert record.error is None
        # Asked with the stored token first; the gate ran after its 401.
        assert asked == ["sk-old", "sk-new"]

    def test_idle_slot_holding_the_live_grant_is_not_refreshed(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """#590: the config names another account while the live login is this
        slot's, so the slot is polled as idle. After the usage endpoint
        refuses its expired token, the gate must still not refresh it from
        the backup, and the request is not repeated."""
        sample_sequence_data["accounts"]["2"] = {
            "email": "b@example.com", "uuid": "u2",
            "organizationUuid": "", "organizationName": "",
        }
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        expired = json.dumps({
            "claudeAiOauth": {
                "accessToken": "sk-old", "refreshToken": "rt-shared",
                "expiresAt": 1000,
            }
        })
        s._write_account_credentials("2", "b@example.com", expired)
        s._write_credentials(expired)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post, \
             patch.object(s, "_live_session_pids", return_value=[]), \
             patch("claude_swap.oauth.request_usage_data",
                   side_effect=_usage_refused()) as usage:
            info = (2, "b@example.com", "", "", False, expired, "")
            record = s._fetch_account_usage(info)

        post.assert_not_called()
        usage.assert_called_once()
        assert record.error == "live-login"
        assert record.struck_fp is None
        assert s._read_account_credentials("2", "b@example.com") == expired


class TestStrikeUnbindsInCollector:
    """M3: the collector's quarantine scan passes the stored credential's
    fingerprint — a replaced credential lifts 're-login needed' without a
    clear call."""

    def test_relogin_lifts_after_credential_replaced(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        from claude_swap.usage_store import FetchRecord as StoreRecord
        sample_sequence_data["accounts"]["2"] = {
            "email": "b@example.com", "uuid": "u2",
            "organizationUuid": "", "organizationName": "",
        }
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        dead = json.dumps({
            "claudeAiOauth": {"accessToken": "a", "refreshToken": "rt-dead",
                              "expiresAt": 1000}})
        s._write_account_credentials("2", "b@example.com", dead)
        # strike the dead generation (fp recorded)
        identities = {"2": ("b@example.com", "")}
        store = s._usage_store
        claims = store.reserve(["2"], identities, respect_plans=False)
        store.record(
            {"2": StoreRecord(error="invalid_grant",
                              struck_fp=oauth.credential_fingerprint(dead))},
            identities, claims,
        )
        info = [(2, "b@example.com", "", "", False, dead, "")]
        entries = s._collect_usage_entries(info, fetch=set())
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        # replace the credential (fresh lineage) — quarantine must lift
        fresh = json.dumps({
            "claudeAiOauth": {"accessToken": "b", "refreshToken": "rt-new",
                              "expiresAt": 1000}})
        s._write_account_credentials("2", "b@example.com", fresh)
        info = [(2, "b@example.com", "", "", False, fresh, "")]
        entries = s._collect_usage_entries(info, fetch=set())
        assert entries["2"].sentinel != USAGE_RELOGIN_REQUIRED


class TestStoreResolutionParity:
    """M4: when CC resolves its credential store somewhere cswap does not
    mirror, consuming/mutating operations refuse instead of operating on a
    store CC no longer uses."""

    def test_securestorage_env_refuses_consume(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "/tmp/other")
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        creds = json.dumps({
            "claudeAiOauth": {"accessToken": "a", "refreshToken": "rt",
                              "expiresAt": 1000}})
        s._write_account_credentials("1", "test@example.com", creds)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as mock_post:
            result = s.consume_backup_grant("1", "test@example.com", creds)
        mock_post.assert_not_called()
        assert result.error == "store-unmirrored"

    def test_session_shell_config_dir_refuses_switch(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        inside = s.backup_dir / "sessions" / "1-test-example-com"
        inside.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(inside))
        with pytest.raises(SwitchError) as exc:
            s.switch_to("2")
        assert "session" in str(exc.value).lower()

    def test_normal_env_unaffected(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        monkeypatch.delenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", raising=False)
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        creds = json.dumps({
            "claudeAiOauth": {"accessToken": "a", "refreshToken": "rt",
                              "expiresAt": 1000}})
        s._write_account_credentials("1", "test@example.com", creds)
        fresh = json.dumps({
            "claudeAiOauth": {"accessToken": "b", "refreshToken": "rt2",
                              "expiresAt": 9999999999000}})
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(fresh, None)):
            result = s.consume_backup_grant("1", "test@example.com", creds)
        assert result.credentials == fresh

    def test_a_secure_store_miss_does_not_capture_the_other_profiles_key(
        self, temp_home: Path, monkeypatch
    ):
        """The API-key tail must stay inside the profile claude is reading.

        The secure-store branch refuses to fall back into the active store,
        because with the two vars diverged that captures a profile claude is
        not reading. The shared tail below it does exactly that: it reads
        ``primaryApiKey`` through ``get_global_config_path()``, which follows
        ``CLAUDE_CONFIG_DIR``. So a miss in the secure store — which claude
        sees as a logged-out environment — captures the OTHER profile's key.

        The tail cannot be reached by the secure profile's own key either:
        ``read_config_dir_credentials`` is OAuth-only (keychain +
        ``.credentials.json``) and never looks at ``primaryApiKey``.
        """
        active = temp_home / "profileA"
        secure = temp_home / "profileB"
        active.mkdir()
        secure.mkdir()
        (active / ".claude.json").write_text(
            json.dumps({"primaryApiKey": "sk-ant-api-PROFILE-A"})
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(active))
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(secure))

        s = ClaudeAccountSwitcher()
        s._setup_directories()

        assert s._read_capture_credentials() != "sk-ant-api-PROFILE-A"

    def test_refuse_degraded_capture_is_not_a_toctou(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        """I-1: ``_refuse_degraded_capture`` reads the active credential to
        CHECK it, then the plain default path (``CLAUDE_CONFIG_DIR`` unset)
        reads it AGAIN via ``_read_credentials()`` to CAPTURE it. Those are
        two separate Keychain reads. A Keychain that answers on the guard's
        read and fails on the capture's read passes the guard and still
        captures the possibly-stale plaintext fallback -- exactly what the
        guard's docstring says it prevents.

        Driven without patching the seam itself: only
        ``macos_keychain.get_password`` is made flaky (healthy once, then
        locked), the wrapper's own documented failure mode.
        """
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("STALE-FALLBACK-PLAINTEXT")
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.delenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", raising=False)

        calls = {"n": 0}
        healthy_value = '{"claudeAiOauth":{"refreshToken":"HEALTHY-RT"}}'

        def flaky_get_password(service, account):
            calls["n"] += 1
            if calls["n"] == 1:
                # first Keychain read: healthy, answers with a real
                # credential -- ActiveCredentials.degraded is False.
                return healthy_value
            raise KeychainError("locked")  # any SECOND read: now locked

        monkeypatch.setattr(macos_keychain, "get_password", flaky_get_password)

        captured = s._read_capture_credentials()
        assert captured == healthy_value, (
            "DEFECT: the guard-check and the capture-use must be the SAME "
            "read. A second, independent Keychain read that can fail after "
            "a healthy first read is a TOCTOU -- the captured value must be "
            f"the bytes the guard itself verified, not {captured!r} (a stale "
            "fallback file reached only because a SECOND read failed)"
        )
        assert calls["n"] == 1, (
            "premise: exactly ONE Keychain read backs both the guard's "
            "verdict and the captured value -- a second call means the "
            "TOCTOU window is still open"
        )

    def test_refuse_degraded_capture_control_persistently_locked(
        self, temp_home: Path, monkeypatch, block_real_keychain
    ):
        """CONTROL (opposite direction): a Keychain locked on EVERY read must
        still be refused -- the guard is armed on this construction, so I-1's
        finding is about the TOCTOU window, not a guard that never fires."""
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        cred = get_credentials_path()
        cred.parent.mkdir(parents=True, exist_ok=True)
        cred.write_text("STALE-FALLBACK-PLAINTEXT")
        monkeypatch.setattr("claude_swap.credentials._ACTIVE_READ_RETRY_DELAY", 0)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.delenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", raising=False)
        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)

        with pytest.raises(CredentialReadError):
            s._read_capture_credentials()


class TestConsumeGateLockFailures:
    """Review findings 1+2: LockError before the POST is a clean transient;
    LockError AFTER the POST must stash the consumed successor, never
    destroy it — and never raise out of the gate."""

    _OLD = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-old", "refreshToken": "rt-old",
                          "expiresAt": 1000}})
    _NEW = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new",
                          "expiresAt": 9999999999000}})

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    def test_lock_failure_before_post_is_transient(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        from claude_swap.exceptions import LockError as LE
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        from claude_swap.locking import FileLock as real_lock

        class FailingLock:
            def __init__(self, *a, **k): pass
            # The per-slot consume lock acquires cleanly; the SLOT lock
            # (window 1) is the one held elsewhere.
            def acquire(self, *a, **k): return True
            def release(self): pass
            def __enter__(self): raise LE("held elsewhere")
            def __exit__(self, *a): return False

        monkeypatch.setattr("claude_swap.switcher.FileLock", FailingLock)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        post.assert_not_called()          # nothing consumed
        assert out.error == "transient"   # clean defer, no raise

    def test_a_consume_lock_that_cannot_be_taken_is_transient(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """The consume lock failing outright, not held by another gate.

        Not `consume-busy` then, and no raise either: nothing is consumed and
        the gate's callers run in the never-raises collect pass.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        from claude_swap.locking import FileLock as real_lock

        class ConsumeLockBroken(real_lock):
            def acquire(self, timeout=None):
                if ".consume-" in str(self.lock_path):
                    raise LockError(f"Could not lock {self.lock_path}: broken")
                return super().acquire(timeout)

        monkeypatch.setattr("claude_swap.switcher.FileLock", ConsumeLockBroken)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        post.assert_not_called()
        assert out.error == "transient"

    def test_lock_failure_after_post_stashes_successor(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        from claude_swap.exceptions import LockError as LE
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        from claude_swap.locking import FileLock as real_lock
        calls = {"n": 0}

        class SecondLockFails:
            def __init__(self, *a, **k):
                self._inner = real_lock(*a, **k)
            # consume lock (acquire/release) works; the second SLOT lock
            # window (the CAS persist) is the one that fails.
            def acquire(self, *a, **k):
                return self._inner.acquire(*a, **k)
            def release(self):
                self._inner.release()
            def __enter__(self):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise LE("held elsewhere")
                return self._inner.__enter__()
            def __exit__(self, *a):
                return self._inner.__exit__(*a)

        monkeypatch.setattr("claude_swap.switcher.FileLock", SecondLockFails)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        # successor survives: returned to the caller AND stashed
        assert out.credentials == self._NEW
        assert s.list_unclaimed_credentials(), "successor must be stashed"

    def test_a_stashed_successor_is_not_reported_as_freshened(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """The stash leaves the CONSUMED grant in the store, so the slot is not
        safe to activate — and the gate must say so.

        autoswitch reads ``error is None`` as "the gate already persisted the
        successor" and switches to the slot. After a stash it has not: the
        backup still holds the generation whose refresh token was just spent,
        so activating it puts the user on an expired access token that can
        never refresh, and Claude Code logs the account out. Upstream raised
        LockError here, which aborted the tick — safe by accident. Stashing is
        the better behaviour; reporting it as success is not.
        """
        from claude_swap.exceptions import LockError as LE
        from claude_swap.locking import FileLock as real_lock

        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        calls = {"n": 0}

        class SecondLockFails:
            def __init__(self, *a, **k):
                self._inner = real_lock(*a, **k)
            def acquire(self, *a, **k):
                return self._inner.acquire(*a, **k)
            def release(self):
                self._inner.release()
            def __enter__(self):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise LE("held elsewhere")
                return self._inner.__enter__()
            def __exit__(self, *a):
                return self._inner.__exit__(*a)

        monkeypatch.setattr("claude_swap.switcher.FileLock", SecondLockFails)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        # The store still holds the spent generation — the premise of the bug.
        assert s.read_account_credentials("1", "test@example.com") == self._OLD
        # So the outcome must not read as a completed refresh.
        assert out.error is not None, (
            "a stashed successor reads as freshened; autoswitch will switch "
            "onto the consumed generation still in the store"
        )
        # The successor is still preserved for the next pass to adopt.
        assert s.list_unclaimed_credentials(), "successor must still be stashed"


class TestPermanentlyUnreadableStashRow:
    """Minor 1: a row that is unreadable on EVERY pass is never retired and
    the gate defers on it forever -- reported as ``transient``, i.e. the
    "(network?)" false alarm this branch fixes elsewhere.

    The deferral itself is correct and stays: the bytes are the sole copy of
    a generation the slot already consumed, and nothing on disk distinguishes
    "locked for a minute" from "locked forever", so retiring on a strike
    count would destroy a live refresh token whenever the cause was slow
    rather than permanent. What must change is the LABEL -- the condition is
    deterministic, local, and needs a human, so it must not be reported as
    network trouble.
    """

    _OLD = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-old", "refreshToken": "rt-old",
                          "expiresAt": 1000}})
    _NEW = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new",
                          "expiresAt": 9999999999000}})

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_ten_passes_name_the_condition_instead_of_network(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        entry_id = s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )
        entry_path = s._store._stash_entry_path(entry_id)
        entry_path.chmod(0o000)
        try:
            with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
                errors = {
                    s.consume_backup_grant(
                        "1", "test@example.com", self._OLD
                    ).error
                    for _ in range(10)
                }
        finally:
            entry_path.chmod(0o600)

        assert not post.called, "the spent generation must never be POSTed"
        assert errors == {"stash-unreadable"}, (
            f"10 passes on a permanently unreadable row reported {errors}; "
            "'transient' routes the tick to 'could not freshen any candidate "
            "(network?)' and sends the operator to check a connection that "
            "is fine, on a condition only they can clear"
        )
        assert entry_id in s.list_unclaimed_credentials(), (
            "the row must survive: it is the sole copy of a generation the "
            "slot already consumed, and nothing distinguishes a lock that "
            "clears in a minute from one that never does"
        )

    def test_the_kind_carries_its_remedy_and_skips_the_doomed_fetch(self):
        """Two seams collapse an unknown kind back onto the generic path.

        ``ERROR_NOTES`` falls back to printing the bare kind, so the remedy
        the operator needs never renders; ``_DETERMINISTIC_REFRESH_ERRORS``
        decides whether to spend a guaranteed 401 per pass on a token already
        known to be expired. (The third seam, the tick's own message, has a
        behavioural test in ``tests/test_autoswitch.py``.)
        """
        from claude_swap.oauth import _DETERMINISTIC_REFRESH_ERRORS
        from claude_swap.switcher import ERROR_NOTES

        assert "cswap unclaimed" in ERROR_NOTES["stash-unreadable"]
        assert "stash-unreadable" in _DETERMINISTIC_REFRESH_ERRORS


class TestHealedStrikeUnblocksFetching:
    """Review finding 5: a fingerprint-healed strike must also unblock
    fetch eligibility, not just the display — the collector clears the
    stale strike when it observes the replacement credential."""

    def test_collector_clears_stale_strike_row(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        from claude_swap.usage_store import FetchRecord as StoreRecord
        sample_sequence_data["accounts"]["2"] = {
            "email": "b@example.com", "uuid": "u2",
            "organizationUuid": "", "organizationName": "",
        }
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        dead = json.dumps({
            "claudeAiOauth": {"accessToken": "a", "refreshToken": "rt-dead",
                              "expiresAt": 1000}})
        identities = {"2": ("b@example.com", "")}
        store = s._usage_store
        claims = store.reserve(["2"], identities, respect_plans=False)
        store.record(
            {"2": StoreRecord(error="invalid_grant",
                              struck_fp=oauth.credential_fingerprint(dead))},
            identities, claims,
        )
        fresh = json.dumps({
            "claudeAiOauth": {"accessToken": "b", "refreshToken": "rt-new",
                              "expiresAt": 1000}})
        info = [(2, "b@example.com", "", "", False, fresh, "")]
        s._collect_usage_entries(info, fetch=set())
        # strike row cleared → account fetch-eligible again
        entry = store.entries(identities, [])["2"]
        assert entry.auth_dead_strikes == 0


class TestGateUltraReviewFixes:
    """Ultra-review hardening of the consume gate: exception containment
    after a consumed grant, consumed_fp on failure outcomes, per-slot
    consume serialization, stash adoption, empty-store CAS, STALE_MARKER
    precedence, and the unreadable-backup defer."""

    _OLD = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-old", "refreshToken": "rt-old",
                          "expiresAt": 1000}})
    _NEW = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new",
                          "expiresAt": 9999999999000}})

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    def test_a_cas_conflict_is_not_reported_as_a_failed_freshen(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A racing writer's win leaves the slot FRESHENED, not broken.

        The transient demotion exists for the failed-persist case, where the
        slot still holds the generation whose grant was spent. A CAS conflict
        is the opposite: the winner already wrote a newer valid credential, so
        the slot is exactly what the caller wanted. Reporting it as an error
        makes ``_freshen_target`` skip a perfectly fresh candidate and the tick
        emit "could not freshen any candidate (network?)" — on every
        multi-surface race, which is the contention this gate exists for.
        """
        racer = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-rac", "refreshToken": "rt-rac",
                              "expiresAt": 8888888888000}})
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        def refresh_then_lose_the_race(credentials, **kw):
            s._store._write_account_credentials("1", "test@example.com", racer)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refresh_then_lose_the_race):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert s._read_account_credentials("1", "test@example.com") == racer, (
            "premise: the store holds the racer's newer lineage"
        )
        assert out.credentials == racer
        assert out.error is None, (
            "a freshened slot reported as a failure: the caller skips it"
        )

    def test_a_cas_conflict_stash_does_not_accumulate_forever(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A CAS-conflict entry can never satisfy the adoption condition.

        _adopt_stashed_successor adopts when ``consumedFp`` equals the
        generation the slot currently stores. A CAS conflict is by definition
        the case where they differ — another writer replaced the lineage while
        our POST was in flight — and the store only moves forward, so it never
        returns to the generation we consumed. Every conflict therefore leaves
        a file that no path can consume or expire, and a busy multi-surface
        setup produces exactly these.

        The entry itself is worth keeping (it holds a real consumed successor
        and `--json` surfaces it as unclaimedCredentials for hand recovery);
        what must not happen is unbounded growth of entries indistinguishable
        from ones still pending adoption.
        """
        THIRD = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-3rd", "refreshToken": "rt-3rd",
                              "expiresAt": 9999999999000}})
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        # Both gate store reads ask the strict reader (absent must stay
        # distinguishable from unreadable). The pre-POST read sees the
        # generation we consume; a third party replaces the lineage while we
        # are in flight, so the post-POST CAS re-read sees THIRD.
        reads = iter([(self._OLD, False)])

        def read_ex(num, email):
            return next(reads, (THIRD, False))

        with patch.object(s, "_read_account_credentials", return_value=THIRD), \
             patch.object(s, "_read_account_credentials_ex",
                          side_effect=read_ex), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        # The gate adopts the newer store lineage, as designed.
        assert out.credentials == THIRD
        stashed = s.list_unclaimed_credentials()
        assert stashed, "the consumed successor must be preserved"

        # Now the defect: a later pass must be able to retire it. Adoption
        # runs against the store's CURRENT generation, which is THIRD.
        adopted = s._adopt_stashed_successor("1", "test@example.com", THIRD)
        assert adopted is None      # correctly not adopted (dead branch)
        assert not [
            e for e in s.list_unclaimed_credentials()
            if s._store._read_stash_manifest().get(e, {}).get("reason")
            == "consume-gate-cas-conflict"
        ], (
            "a CAS-conflict entry stays pending forever: it can never match "
            "the adoption condition, so every conflict leaks one file"
        )

    def test_no_store_read_happens_before_the_consume_lock(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """Serialization is only real if nothing is read before the lock.

        A review claimed the gate bootstraps by reading the store before
        acquiring the per-slot consume lock, which would let two gates pick the
        same one-time-use grant. It does not — but that ordering is exactly the
        kind of thing a later refactor reintroduces without noticing, and the
        symptom (a burned generation, invalid_grant on the loser) surfaces far
        from the cause. Pin it.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        order: list[str] = []
        real_lock = s._read_account_credentials

        def watched_read(*a, **k):
            order.append("read")
            return real_lock(*a, **k)

        from claude_swap.locking import FileLock as real_filelock

        class WatchedLock:
            def __init__(self, path, *a, **k):
                self._name = str(path)
                self._inner = real_filelock(path, *a, **k)
            def acquire(self, *a, **k):
                if ".consume-" in self._name:
                    order.append("consume-lock")
                return self._inner.acquire(*a, **k)
            def release(self):
                self._inner.release()
            def __enter__(self):
                return self._inner.__enter__()
            def __exit__(self, *a):
                return self._inner.__exit__(*a)

        monkeypatch.setattr("claude_swap.switcher.FileLock", WatchedLock)
        with patch.object(s, "_read_account_credentials", side_effect=watched_read), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert "consume-lock" in order, "the consume lock must be taken"
        assert order.index("consume-lock") == 0, (
            f"order was {order}: the store is read before the consume lock, so "
            "two gates can select the same one-time-use grant"
        )

    def test_contention_reports_its_own_kind_not_transient(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """Losing the consume lock is local serialization, not a failure.

        The loser used to return "transient", which autoswitch renders as
        "could not freshen any candidate (network?)" — sending the user to
        check a connection that is fine, for a condition no network change can
        affect. On a machine where the collector and a manual `cswap switch`
        overlap this is routine, not an edge.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        from claude_swap.locking import FileLock as real_filelock

        class ConsumeLockBusy:
            def __init__(self, path, *a, **k):
                self._busy = ".consume-" in str(path)
                self._inner = real_filelock(path, *a, **k)
            def acquire(self, *a, **k):
                return False if self._busy else self._inner.acquire(*a, **k)
            def release(self):
                if not self._busy:
                    self._inner.release()
            def __enter__(self):
                return self._inner.__enter__()
            def __exit__(self, *a):
                return self._inner.__exit__(*a)

        monkeypatch.setattr("claude_swap.switcher.FileLock", ConsumeLockBusy)
        out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert out.error == "consume-busy", (
            f"got {out.error!r}: contention reads as a transient failure and "
            "surfaces as (network?)"
        )

    # -- exception containment (findings: window-3 persist raise) --------

    def test_persist_oserror_after_post_stashes_and_never_raises(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """An OSError from the CAS persist (disk full) after the POST must
        neither raise out of the gate nor discard the consumed successor."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        real_write = ClaudeAccountSwitcher._write_account_credentials
        state = {"post_done": False}

        def failing_write(self_s, num, email, creds):
            if state["post_done"]:
                raise OSError(28, "No space left on device")
            return real_write(self_s, num, email, creds)

        def mock_refresh(credentials, **kw):
            state["post_done"] = True
            return oauth.RefreshOutcome(self._NEW, None)

        monkeypatch.setattr(
            ClaudeAccountSwitcher, "_write_account_credentials", failing_write
        )
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        # Never raises, never discards the successor — the two things this
        # test exists for. It does NOT report success: the persist failed, so
        # the slot still holds the consumed generation and activating it would
        # install a token that can never refresh.
        assert out.error == "transient"
        assert out.credentials == self._NEW      # survives in the outcome
        assert s.list_unclaimed_credentials(), "successor must be stashed"

    def test_persist_and_stash_both_failing_still_never_raises(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """Worst case — persist AND stash writes fail (same-dir I/O error).

        No exception may reach the never-raises collect pass, AND the gate
        must not report success: the grant is spent, the store still holds
        the spent generation, and nothing was stashed. Reporting error=None
        made `_freshen_target` answer "ok" and the engine switched onto a
        slot whose credential can never refresh — the human-at-the-keyboard
        failure this gate exists to prevent. The successor still rides along
        so a caller that only needs a live token for THIS request works.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        state = {"post_done": False}
        real_write = ClaudeAccountSwitcher._write_account_credentials

        def failing_write(self_s, num, email, creds):
            if state["post_done"]:
                raise OSError(28, "No space left on device")
            return real_write(self_s, num, email, creds)

        def failing_stash(creds, ctx):
            raise OSError(28, "No space left on device")

        def mock_refresh(credentials, **kw):
            state["post_done"] = True
            return oauth.RefreshOutcome(self._NEW, None)

        monkeypatch.setattr(
            ClaudeAccountSwitcher, "_write_account_credentials", failing_write
        )
        monkeypatch.setattr(
            s._store, "_write_unclaimed_credential", failing_stash
        )
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        assert out.error == "transient", (
            "reported success on a spent grant with nothing stashed"
        )
        assert out.credentials == self._NEW

    # -- consumed_fp on failure outcomes ---------------------------------

    def test_failure_outcome_carries_consumed_fp_of_posted_bytes(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """invalid_grant after the gate substituted a fresher re-read must
        bind the strike to the POSTed bytes, not the caller's snapshot."""
        s = self._switcher(sample_sequence_data)
        fresher = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-fresher",
                              "refreshToken": "rt-fresher",
                              "expiresAt": 2000}})
        s._write_account_credentials("1", "test@example.com", fresher)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert out.error == "invalid_grant"
        assert out.consumed_fp == oauth.credential_fingerprint(fresher)
        assert out.consumed_fp != oauth.credential_fingerprint(self._OLD)

    # -- per-slot consume serialization (TOCTOU) -------------------------

    def test_concurrent_gates_consume_only_one_grant(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Two gates racing on one slot must POST exactly once: the loser
        serializes behind the consume lock and adopts the winner's fresh
        successor instead of re-consuming."""
        import threading
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        posted = []
        in_post = threading.Event()
        release_post = threading.Event()

        def slow_refresh(credentials, **kw):
            posted.append(json.loads(credentials)["claudeAiOauth"]["refreshToken"])
            in_post.set()
            release_post.wait(timeout=5)
            return oauth.RefreshOutcome(self._NEW, None)

        results = {}

        def gate(tag):
            # each thread gets its own switcher (cross-process shape)
            s2 = ClaudeAccountSwitcher()
            results[tag] = s2.consume_backup_grant(
                "1", "test@example.com", self._OLD
            )

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=slow_refresh):
            t1 = threading.Thread(target=gate, args=("a",))
            t1.start()
            assert in_post.wait(timeout=5)
            t2 = threading.Thread(target=gate, args=("b",))
            t2.start()
            import time as _time
            _time.sleep(0.3)          # b must be parked on the consume lock
            release_post.set()
            t1.join(timeout=10)
            t2.join(timeout=10)

        assert posted == ["rt-old"], "one grant consumed exactly once"
        for tag in ("a", "b"):
            assert results[tag].error is None
            assert results[tag].credentials == self._NEW

    # -- stash adoption ---------------------------------------------------

    def test_next_gate_pass_adopts_stashed_successor(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """A successor stranded in the stash by a failed persist is adopted
        by the next gate pass (the pending persist completes) without
        consuming another grant."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        # simulate the strand: stash holds the successor of _OLD
        s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        post.assert_not_called()               # no second grant consumed
        assert out.error is None
        assert out.credentials == self._NEW
        assert (
            s._read_account_credentials("1", "test@example.com") == self._NEW
        )
        assert not s.list_unclaimed_credentials(), "stash entry consumed"

    # -- empty-store CAS (remove-account race) ---------------------------

    def test_slot_removed_mid_post_stashes_instead_of_resurrecting(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A slot emptied while the POST was in flight must not get its
        credential re-created; the successor parks in the stash."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        def refresh_and_remove(credentials, **kw):
            s._store._delete_account_credentials("1", "test@example.com")
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refresh_and_remove):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert out.error is None               # grant did rotate
        assert s._read_account_credentials("1", "test@example.com") == "", (
            "removed slot must stay empty"
        )
        assert s.list_unclaimed_credentials(), "successor parked in stash"

    # -- STALE_MARKER precedence ------------------------------------------

    def test_stale_marked_profile_never_supersedes_backup(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A profile marked stale (backup changed under a live session —
        e.g. a deliberate re-add) must not clobber the backup even when its
        expiresAt is newer."""
        from claude_swap.session import STALE_MARKER, session_dir_for
        s = self._switcher(sample_sequence_data)
        reimported = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-readd",
                              "refreshToken": "rt-readd",
                              "expiresAt": 1000}})
        s._write_account_credentials("1", "test@example.com", reimported)
        stale_profile = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-stale",
                              "refreshToken": "rt-stale",
                              "expiresAt": 999999}})
        sdir = session_dir_for(s.backup_dir, "1", "test@example.com")
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / ".credentials.json").write_text(stale_profile)
        (sdir / STALE_MARKER).touch()
        posted = {}

        def mock_refresh(credentials, **kw):
            posted["creds"] = credentials
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch.object(s, "_live_session_pids", return_value=[]):
            s.consume_backup_grant("1", "test@example.com", reimported)

        assert posted["creds"] == reimported, (
            "the re-added backup, not the presumed-stale profile"
        )

    # -- the consume lock must not leak (M-8) ----------------------------

    def test_the_consume_lock_is_released_even_when_the_post_raises(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A leaked consume lock wedges the slot: every later gate pass
        returns `consume-busy` for the rest of the process, so the collector
        silently stops refreshing that account.

        Deliberately the RAISING path, not the happy one. A happy-path
        version of this test passes with the `finally` removed — the
        `consume_lock` local goes out of scope, refcounting closes the fd,
        and flock releases on close. The raised exception keeps the frame
        (and the lock) alive, which is both the case that actually leaks and
        the only one that can see the guard.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError):
                s.consume_backup_grant("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(self._NEW, None)):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        assert out.error != "consume-busy"

    # -- session-profile precedence: the other three conjuncts -----------

    def test_a_foreign_profile_never_supersedes_the_backup(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """#117 credential poisoning through the gate's resync.

        The precedence block writes the session profile INTO the slot
        (`_write_account_credentials`) before POSTing it. Only the
        STALE_MARKER conjunct was covered; drop the identity check and a
        profile whose own .claude.json names SOMEONE ELSE is written into
        this slot and its grant consumed — so the slot ends up holding a
        foreign lineage's successor.

        Measured with the guard off:
            POSTed rt       = rt-foreign   (baseline: rt-bk)
            backup rt after = rt-n         (the foreign lineage's successor)
        """
        from claude_swap.session import session_dir_for
        s = self._switcher(sample_sequence_data)
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-bk", "refreshToken": "rt-bk",
            "expiresAt": 1000}})
        s._write_account_credentials("1", "test@example.com", backup)
        # A profile on a NEWER generation, but logged in as another account.
        foreign = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-foreign", "refreshToken": "rt-foreign",
            "expiresAt": 999999}})
        sdir = session_dir_for(s.backup_dir, "1", "test@example.com")
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / ".credentials.json").write_text(foreign)
        s._write_json(sdir / ".claude.json", {"oauthAccount": {
            "emailAddress": "SOMEONE-ELSE@example.com",
            "accountUuid": "other-uuid",
            "organizationUuid": "", "organizationName": "",
        }})
        posted = {}

        def mock_refresh(credentials, **kw):
            posted["creds"] = credentials
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch.object(s, "_live_session_pids", return_value=[]):
            s.consume_backup_grant("1", "test@example.com", backup)

        assert posted["creds"] == backup, (
            "the gate POSTed a profile logged in as another account"
        )
        assert "rt-foreign" not in s._read_account_credentials(
            "1", "test@example.com"
        ), "a foreign lineage was written into the slot"

    def test_an_older_profile_never_supersedes_the_backup(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The precedence exists for a profile holding the NEWER generation.

        An older one (lower expiresAt) is the spent predecessor: adopting it
        POSTs a generation the backup already superseded, which is the
        invalid_grant this gate exists to avoid.

        Measured with `prof_exp > cur_exp` off:
            POSTed rt = rt-pf-SPENT   (baseline: rt-bk)
        """
        from claude_swap.session import session_dir_for
        s = self._switcher(sample_sequence_data)
        backup = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-bk", "refreshToken": "rt-bk",
            "expiresAt": 5000}})
        s._write_account_credentials("1", "test@example.com", backup)
        older = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-pf", "refreshToken": "rt-pf-SPENT",
            "expiresAt": 1000}})
        sdir = session_dir_for(s.backup_dir, "1", "test@example.com")
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / ".credentials.json").write_text(older)
        posted = {}

        def mock_refresh(credentials, **kw):
            posted["creds"] = credentials
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=mock_refresh), \
             patch.object(s, "_live_session_pids", return_value=[]):
            s.consume_backup_grant("1", "test@example.com", backup)

        assert posted["creds"] == backup, (
            "the gate POSTed the profile's older, already-superseded "
            "generation instead of the backup"
        )

    # -- unreadable backup defers ----------------------------------------

    def test_unreadable_backup_defers_instead_of_posting_snapshot(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """When the backup read is unreadable (keychain locked) — not
        absent — the gate must defer, never POST the caller's snapshot."""
        s = self._switcher(sample_sequence_data)
        monkeypatch.setattr(
            ClaudeAccountSwitcher, "_read_account_credentials_ex",
            lambda self_s, num, email: ("", True),
        )
        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        post.assert_not_called()
        assert out.error == "transient"

    # -- fresh re-read short-circuit -------------------------------------

    def test_fresh_rotated_reread_adopted_without_second_consume(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The store already holds a FRESH different generation (a racing
        gate rotated it): adopt it instead of consuming another grant."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._NEW)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        post.assert_not_called()
        assert out.error is None
        assert out.credentials == self._NEW

    # -- a failed retire must not unwind a completed adoption -------------

    @pytest.mark.parametrize("retire_fails", [False, True])
    def test_a_failed_retire_does_not_unwind_a_completed_adoption(
        self, temp_home: Path, sample_sequence_data: dict, retire_fails: bool
    ):
        """The retire is housekeeping; the adoption is the credential.

        ``_adopt_stashed_successor`` writes the backup and only THEN retires
        the stash row. The row's bytes are already unlinked at that point, so
        a raise out of the retire escapes a slot that has ALREADY been
        advanced: the caller is told the adoption failed while the store says
        it succeeded, and re-POSTs a generation this pass just consumed.

        Any ``OSError`` from the manifest's ``atomic_write_json`` triggers it
        (full disk, read-only mount) — no lock contention required.

        Parametrized so the succeeding-retire CONTROL runs beside the probe:
        if the control also lost the adoption, the probe would prove nothing.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )

        real_retire = s._store._remove_unclaimed_credential

        def retire(entry_id):
            if retire_fails:
                raise OSError(28, "No space left on device")
            real_retire(entry_id)

        with patch.object(s._store, "_remove_unclaimed_credential", retire):
            adopted = s._adopt_stashed_successor(
                "1", "test@example.com", self._OLD
            )

        assert s._read_account_credentials("1", "test@example.com") == self._NEW, (
            "premise: the adoption write lands in both arms"
        )
        assert adopted == self._NEW, (
            "the adoption completed but its credentials were not returned: "
            "the caller re-POSTs a generation this pass already consumed"
        )

    @pytest.mark.parametrize("dead_row_is_byteless", [False, True])
    def test_a_failed_housekeeping_retire_does_not_abort_the_scan(
        self, temp_home: Path, sample_sequence_data: dict,
        dead_row_is_byteless: bool
    ):
        """Housekeeping retires run mid-scan; a raise skips later rows.

        The scan retires two kinds of dead row as it iterates — CAS-conflict
        rows and rows whose bytes are gone. Both run BEFORE the adoptable row
        may be reached, so a raise there aborts the loop and the successor
        sitting right behind it is never adopted.

        Both dead-row shapes are covered; each case is its own control, since
        the same manifest with a working retire must adopt row B.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        # Row A: dead, retired as housekeeping, written FIRST so the scan
        # reaches it before the adoptable row.
        if dead_row_is_byteless:
            # matching generation, bytes unlinked -> the `not creds` retire
            dead_meta = {"reason": "consume-gate-persist-failed",
                         "consumedFp": oauth.credential_fingerprint(self._OLD)}
        else:
            # non-matching generation -> the CAS-conflict retire
            dead_meta = {"reason": "consume-gate-cas-conflict",
                         "consumedFp": "sha256:gone"}
        dead_id = s._store._write_unclaimed_credential(
            self._NEW, {"configSlot": "1", **dead_meta})
        if dead_row_is_byteless:
            s._store._stash_entry_path(dead_id).unlink()

        # Row B: the adoptable successor, behind A in the manifest.
        live_id = s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )
        assert list(s._store._read_stash_manifest()) == [dead_id, live_id], (
            "premise: the dead row is scanned before the adoptable one"
        )

        real_retire = s._store._remove_unclaimed_credential

        def retire(entry_id):
            if entry_id == dead_id:
                raise OSError(28, "No space left on device")
            real_retire(entry_id)

        with patch.object(s._store, "_remove_unclaimed_credential", retire):
            adopted = s._adopt_stashed_successor(
                "1", "test@example.com", self._OLD
            )

        assert adopted == self._NEW, (
            "a failed housekeeping retire aborted the scan before the "
            "adoptable row behind it was reached"
        )
        assert s._read_account_credentials("1", "test@example.com") == self._NEW


    @pytest.mark.parametrize("bytes_survive", [True, False])
    def test_a_byteless_non_matching_row_is_retired(
        self, temp_home: Path, sample_sequence_data: dict, bytes_survive: bool
    ):
        """A row whose bytes are gone can never be adopted by anyone.

        This is the state a failed retire leaves behind:
        ``_remove_unclaimed_credential`` unlinks the bytes BEFORE rewriting
        the manifest, so an ``OSError`` from that rewrite orphans a row whose
        credential no longer exists. The adoption also moved the slot off the
        generation the row keys against, so it never matches ``consumedFp``
        again and the only non-match retire (CAS-conflict) does not apply —
        it is immortal junk in ``--json``'s unclaimedCredentials.

        The control is the whole point of drawing the line at the BYTES: a
        non-matching row that still HAS its bytes holds a real, superseded
        refresh token, and retiring that would destroy a credential an
        operator may still want. Only the byte-less ones are free to drop.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._NEW)
        entry_id = s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             # keys against a generation the slot has already moved past
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )
        if not bytes_survive:
            s._store._stash_entry_path(entry_id).unlink()

        adopted = s._adopt_stashed_successor("1", "test@example.com", self._NEW)

        assert adopted is None, "premise: a non-matching row is never adopted"
        listed = entry_id in s._store._read_stash_manifest()
        if bytes_survive:
            assert listed, (
                "a superseded row that still holds its bytes is a real "
                "credential; dropping it is the operator's call (--purge)"
            )
        else:
            assert not listed, (
                "a row whose bytes are gone can never be adopted by any "
                "pass, yet nothing retires it: permanent junk in --json"
            )

    @pytest.mark.parametrize("store_write_lands", [True, False])
    def test_a_failed_session_invalidation_does_not_discard_the_adoption(
        self, temp_home: Path, sample_sequence_data: dict,
        store_write_lands: bool
    ):
        """``_write_account_credentials`` is two steps, and the second can raise.

        It writes the store (which ADVANCES the slot) and only then runs
        ``_post_backup_write`` to invalidate the slot's session profile. The
        live-session arm of that already swallows ``OSError``; the other arm
        unlinks profile files and does not, so an EACCES/EIO on the session
        dir raises out of an adoption whose credential is already stored —
        the same shape as a failed retire, and the caller likewise re-POSTs a
        spent generation.

        The control is what keeps this from swallowing real failures: when the
        STORE write is what failed, nothing was advanced and the exception
        must still propagate, because returning credentials the store does not
        hold would be a lie.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )

        def boom(*a, **kw):
            raise OSError(13, "Permission denied")

        if store_write_lands:
            # only the post-write session invalidation fails
            ctx = patch.object(type(s), "_post_backup_write", boom)
        else:
            # the store write itself fails: the slot never advances
            ctx = patch.object(type(s._store), "_write_account_credentials", boom)

        raised = None
        with ctx:
            try:
                adopted = s._adopt_stashed_successor(
                    "1", "test@example.com", self._OLD
                )
            except Exception as e:
                adopted, raised = None, e

        stored = s._read_account_credentials("1", "test@example.com")
        if store_write_lands:
            assert stored == self._NEW, "premise: the store took the write"
            assert raised is None and adopted == self._NEW, (
                "a completed adoption was discarded because the session "
                "profile could not be invalidated"
            )
        else:
            assert stored == self._OLD, "premise: the store rejected the write"
            assert isinstance(raised, CredentialWriteError), (
                "the store never advanced; claiming an adoption would "
                "return credentials the slot does not hold"
            )

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    @pytest.mark.parametrize(
        "denied", [None, "session_dir", "session_dir_and_parent"]
    )
    def test_a_denied_session_dir_still_leaves_the_stale_marker(
        self, temp_home: Path, sample_sequence_data: dict, denied: str | None,
        caplog,
    ):
        """C-1: the fallback must not write into the directory whose EACCES
        caused the raise.

        `_write_account_credentials` is two steps: the store write ADVANCES
        the slot, then `_post_backup_write` invalidates the slot's session
        profile and can fail on exactly the faults the wrapper's docstring
        names — EACCES on the session dir, a read-only mount. A raise escaping
        the wrapper is read by every caller as "the persist failed" for a slot
        that HOLDS the new credential, so the write is contained and the
        STALE_MARKER is what forces the re-bootstrap instead.

        But the marker was a CHILD of the session dir, so the very fault that
        denied the unlink also denied the marker's create, and
        `mark_session_stale` swallows the OSError. `_is_session_valid` is a
        LOCAL check (its own docstring), so a revoked-but-unexpired token
        still passes it: without the marker `setup_session` returns early and
        launches claude on the spent generation, with nothing recording it.

        A REAL kernel fault (`chmod 0500`), not an injected raise — the
        coupling between the failing unlink and the fallback's write target
        IS the defect, and an injected raise cannot see it.

        `denied=None` is the CONTROL: on a healthy dir the invalidation really
        happens (old `.credentials.json` gone) and no marker is needed.

        `session_dir_and_parent` is the CEILING of any marker location: the
        whole `<backup>/sessions/` root is read-only, so the sibling cannot
        land either (that is the docstring's "read-only mount"). No path fixes
        the launch there, so what is required is that it is not SILENT — an
        ERROR naming the account, never a warning implying the fallback worked.
        """
        import logging

        from claude_swap.session import is_session_stale

        s = self._switcher(sample_sequence_data)
        sess = s._session_dir("1", "test@example.com")
        sess.mkdir(parents=True, exist_ok=True)
        (sess / ".credentials.json").write_text(self._OLD)

        chmodded = []
        if denied in ("session_dir", "session_dir_and_parent"):
            chmodded.append(sess)
        if denied == "session_dir_and_parent":
            chmodded.append(sess.parent)
        caplog.clear()
        try:
            for d in chmodded:
                d.chmod(0o500)
            with caplog.at_level(logging.WARNING, logger="claude-swap"):
                s._write_account_credentials("1", "test@example.com", self._NEW)
        finally:
            for d in reversed(chmodded):
                d.chmod(0o700)

        assert s._read_account_credentials("1", "test@example.com") == self._NEW, (
            "premise: the store write ADVANCED the slot"
        )
        if denied is None:
            assert not (sess / ".credentials.json").exists(), (
                "CONTROL: the invalidation really ran on a healthy dir"
            )
            assert not is_session_stale(sess), (
                "CONTROL: nothing failed, so nothing to mark"
            )
            return

        assert (sess / ".credentials.json").exists(), (
            f"premise ({denied}): the unlink was denied, so the profile "
            "still holds the superseded credential"
        )
        if denied == "session_dir":
            assert is_session_stale(sess), (
                "DEFECT: the invalidation was denied and NO stale marker "
                "landed — the marker's own write target was the directory "
                "that denied it. The profile's token is unexpired, so the "
                "local reuse check passes and `cswap run` launches claude on "
                "the spent generation, silently"
            )
        else:
            # Ceiling: nothing under a read-only `sessions/` can be written.
            assert not is_session_stale(sess), (
                "premise: the whole sessions root is denied, so no marker "
                "location under it can land"
            )
            assert any(
                r.levelno >= logging.ERROR and "1" in r.getMessage()
                for r in caplog.records
            ), (
                "DEFECT: the profile keeps serving the superseded generation "
                "and nothing says so above WARNING — the fallback did not "
                "work, so a warning claiming it did is worse than silence"
            )

    @pytest.mark.parametrize("exc_name", ["RuntimeError", "RealStoreWriteBlocked"])
    def test_the_suites_real_store_guard_is_not_absorbed_by_the_wrapper(
        self, temp_home: Path, sample_sequence_data: dict, exc_name: str
    ):
        """I-1: the containment must be `except OSError`, not `except Exception`.

        The wrapper's whole documented fault list is EACCES on the session dir
        and a read-only mount, both `OSError`. Anything else raised by
        `_post_backup_write` must escape `_write_account_credentials`:

        * `RuntimeError` (a plain `Exception`) is what pins the width: it
          escapes `except OSError` and is absorbed by `except Exception`, so
          this case goes red if the handler is widened.
        * `RealStoreWriteBlocked` (`tests/conftest.py`, a `BaseException`) is
          the suite's real-store refusal. It escapes either handler, so this
          case pins only that nothing catches it on the credential-persist
          path (an `except BaseException` would disarm the guard).
        """
        from tests import conftest

        exc = (
            RuntimeError if exc_name == "RuntimeError"
            else conftest.RealStoreWriteBlocked
        )
        s = self._switcher(sample_sequence_data)

        with patch.object(
            type(s), "_post_backup_write", side_effect=exc("refused")
        ):
            with pytest.raises(exc):
                s._write_account_credentials("1", "test@example.com", self._NEW)

    @staticmethod
    def _rescue(live_exp, stored_exp=1_000, **write):
        """Run the foreign-successor rescue on a live token pair against a
        stored one, with the backup write patched by ``write``. Returns the
        verdict and the write mock."""
        def pair(exp):
            return json.dumps({"claudeAiOauth": {
                "accessToken": "sk", "refreshToken": "rt", "expiresAt": exp,
            }})

        s = ClaudeAccountSwitcher()
        data = {"accounts": {"2": {"email": "account2@example.com"}}}
        with patch.object(
            s, "_read_account_credentials_ex",
            return_value=(pair(stored_exp), False),
        ), patch.object(s, "_write_account_credentials", **write) as wrote:
            return s._rescue_foreign_successor("2", data, pair(live_exp)), wrote

    def test_the_rescue_writes_a_strictly_newer_live_credential(self, temp_home):
        verdict, wrote = self._rescue(2_000)
        assert verdict is True
        wrote.assert_called_once()

    @pytest.mark.parametrize("refusal", ["blocked", ValueError, TypeError])
    def test_the_rescue_does_not_absorb_a_refused_backup_write(
        self, temp_home, refusal
    ):
        """`RealStoreWriteBlocked` is deliberately not an `OSError`, so the
        rescue's containment must not be `except Exception`; a ValueError or
        TypeError raised by the write is a refusal too."""
        from tests import conftest

        if refusal == "blocked":
            refusal = conftest.RealStoreWriteBlocked
        with pytest.raises(refusal):
            self._rescue(2_000, side_effect=refusal("refused"))

    @pytest.mark.parametrize("fault", [OSError("disk full"), LockError("busy")])
    def test_the_rescue_contains_a_store_or_lock_fault_on_its_write(
        self, temp_home, fault
    ):
        verdict, _ = self._rescue(2_000, side_effect=fault)
        assert verdict is False

    @pytest.mark.parametrize(
        "live_exp, stored_exp",
        [
            ("2026-11-10T00:00:00Z", 1_000), ([2_000], 1_000), (True, 1_000),
            (10**400, 1_000), (2_000, 10**400), (2_000, "soon"),
        ],
    )
    def test_the_rescue_leaves_the_backup_when_an_expiry_cannot_be_compared(
        self, temp_home, live_exp, stored_exp
    ):
        verdict, wrote = self._rescue(live_exp, stored_exp)
        assert verdict is False
        wrote.assert_not_called()

    @pytest.mark.parametrize("row_a_readable", [True, False])
    def test_an_unreadable_non_matching_row_does_not_abort_the_scan(
        self, temp_home: Path, sample_sequence_data: dict, row_a_readable: bool
    ):
        """Classifying a dead row must not raise on a row it cannot read.

        The byte-less retire has to decide whether a non-matching row still
        holds a credential. ``Path.exists()`` is the obvious way and the wrong
        one: it only swallows ENOENT-shaped errors, so an EACCES/EIO on the
        entry file RAISES out of the scan — aborting it before an adoptable
        sibling behind it is reached, which is exactly the failure this round
        exists to remove.

        ``_read_unclaimed_credential`` is the reader that already draws this
        distinction (absent/corrupt vs merely unreadable) and never raises for
        either. An unreadable row must also SURVIVE: its bytes are still there
        and may hold a real superseded token.
        """
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        # Row A: non-matching (hits the dead-row classifier), bytes present.
        row_a = s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-failed", "configSlot": "1",
             "consumedFp": "sha256:some-other-generation"},
        )
        # Row B: the adoptable successor, behind A.
        row_b = s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )
        assert list(s._store._read_stash_manifest()) == [row_a, row_b], (
            "premise: the dead row is classified before the adoptable one"
        )

        path_a = s._store._stash_entry_path(row_a)
        real_stat, real_read = Path.stat, Path.read_text

        def deny(self, *a, **kw):
            if not row_a_readable and self.name == path_a.name:
                raise PermissionError(13, "Permission denied")
            return real_stat(self, *a, **kw)

        def deny_read(self, *a, **kw):
            if not row_a_readable and self.name == path_a.name:
                raise PermissionError(13, "Permission denied")
            return real_read(self, *a, **kw)

        with patch.object(Path, "stat", deny), \
             patch.object(Path, "read_text", deny_read):
            adopted = s._adopt_stashed_successor(
                "1", "test@example.com", self._OLD
            )

        assert adopted == self._NEW, (
            "an unreadable dead row aborted the scan before the adoptable "
            "row behind it was reached"
        )
        assert row_a in s._store._read_stash_manifest(), (
            "a row whose bytes are merely unreadable still holds a real "
            "credential; only a byte-less one is free to retire"
        )

class TestActiveSlotStrikeParity:
    """Ultra-review: the active slot has TWO stored sources (live + backup).
    Strike heal/quarantine verdicts must consider both, and the active
    consume path honors the same M4 parity guard as the gate."""

    def test_active_strike_bound_to_backup_not_healed_by_live_fp(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        """A strike bound to the backup lineage must quarantine even though
        the LIVE credential's fingerprint differs (the strike/heal/re-POST
        loop the review demonstrated)."""
        from claude_swap.usage_store import FetchRecord as FR
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        dead_backup = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-dead",
                              "refreshToken": "rt-dead", "expiresAt": 1000}})
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live",
                              "refreshToken": "rt-live", "expiresAt": 2000}})
        s._write_account_credentials("2", "b@example.com", dead_backup)
        identities = {"2": ("b@example.com", "")}
        s._usage_store.record(
            {"2": FR(error="invalid_grant",
                     struck_fp=oauth.credential_fingerprint(dead_backup))},
            identities,
        )
        # active slot: the stored source is the LIVE credential (different
        # lineage from the backup the strike is bound to)
        entry = s._usage_store.entries(identities, [])["2"]
        assert s._entry_token_dead(entry, "2", "b@example.com", live, True), (
            "backup-bound strike must hold while the backup still stores "
            "the condemned generation"
        )

    def test_idle_slot_keeps_live_fp_heal_semantics(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict
    ):
        """Idle slots (info[5] = backup) keep the original heal rule: a
        replaced stored credential heals the strike."""
        from claude_swap.usage_store import FetchRecord as FR
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        replaced = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-re",
                              "refreshToken": "rt-re", "expiresAt": 2000}})
        s._write_account_credentials("2", "b@example.com", replaced)
        identities = {"2": ("b@example.com", "")}
        s._usage_store.record(
            {"2": FR(error="invalid_grant", struck_fp="sha256:deadbeef")},
            identities,
        )
        entry = s._usage_store.entries(identities, [])["2"]
        assert not s._entry_token_dead(
            entry, "2", "b@example.com", replaced, False
        )

    def test_active_path_refuses_consume_under_securestorage_env(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        """M4 parity on the ACTIVE path: with the env var set, an expired
        active credential is not consumed; the distinct kind surfaces."""
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        expired = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-exp",
                              "refreshToken": "rt-exp", "expiresAt": 1000}})
        s._write_account_credentials("2", "b@example.com", expired)
        monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "/tmp/redir")
        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            rec = s._fetch_active_usage("2", "b@example.com", expired)
        post.assert_not_called()
        assert rec.error == "store-unmirrored"

    def test_degraded_read_never_feeds_resync_write(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        """M1 extension: a degraded active read (keychain fallback) must not
        drive _resync_rotated_backup's write — the plaintext bytes may be
        the consumed predecessor."""
        from claude_swap.oauth import UsageOutcome
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        fresh = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-a", "refreshToken": "rt-a",
                              "expiresAt": 9999999999000}})
        s._record_active_verdict(ActiveCredentials("", False, True))
        resync = MagicMock()
        monkeypatch.setattr(s, "_resync_rotated_backup", resync)
        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=UsageOutcome({"five_hour": {"utilization": 10}}),
        ):
            s._fetch_active_usage("2", "b@example.com", fresh)
        resync.assert_not_called()

    @pytest.mark.parametrize("differs_from_backup", [True, False])
    def test_degraded_read_logs_ignored_only_when_it_differs_from_the_backup(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, caplog, differs_from_backup: bool,
    ):
        """The "not saved: degraded read" line must not fire every
        pass, only when the live credential actually differs from the
        slot's own backup; the steady state (live already matches it) is
        not a detected login and must produce no line."""
        import logging
        from claude_swap.oauth import UsageOutcome
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live",
                              "expiresAt": 9999999999000}})
        backup = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-backup", "refreshToken": "rt-backup",
                              "expiresAt": 9999999999000}}) if differs_from_backup else live
        s._write_account_credentials("2", "b@example.com", backup)
        s._record_active_verdict(ActiveCredentials("", False, True))
        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=UsageOutcome({"five_hour": {"utilization": 10}}),
        ), caplog.at_level(logging.INFO, logger="claude-swap"):
            s._fetch_active_usage("2", "b@example.com", live)
        lines = [
            r.getMessage() for r in caplog.records
            if "not saved: degraded read" in r.getMessage()
        ]
        if differs_from_backup:
            assert len(lines) == 1, f"expected one line, got {lines}"
            assert "could not be compared" not in lines[0]
        else:
            assert lines == [], f"expected no line in the steady state, got {lines}"

    @pytest.mark.parametrize("state", ["cooldown", "unverified_pin"])
    def test_degraded_read_says_when_the_backup_could_not_be_compared(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, block_real_keychain, monkeypatch, caplog,
        state: str,
    ):
        """A Keychain-only backup equal to the live login cannot be read while
        the Keychain is backed off or file mode is pinned unverified. The line
        says so, and no `security` call is made for it."""
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        live = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-live", "refreshToken": "rt-live",
            "expiresAt": 9999999999000}})
        block_real_keychain.data[
            (SECURITY_SERVICE, s._store._backup_username("2", "b@example.com"))
        ] = live
        if state == "cooldown":
            s._keychain_usable_cache = False
            s._keychain_disabled_until = time.monotonic() + 100
        else:
            s._store._pin_file_mode(residual_cleared=False)
        s._record_active_verdict(ActiveCredentials("", False, True))
        get_password = MagicMock(side_effect=KeychainError("locked"))
        monkeypatch.setattr(macos_keychain, "get_password", get_password)

        with caplog.at_level(logging.INFO, logger="claude-swap"):
            s._log_ignored_degraded_login("2", "b@example.com", live)

        lines = [
            r.getMessage() for r in caplog.records
            if "not saved: degraded read" in r.getMessage()
        ]
        assert len(lines) == 1, lines
        assert "could not be compared" in lines[0]
        get_password.assert_not_called()

    @pytest.mark.parametrize("degraded", [True, False])
    def test_an_expired_login_held_off_the_fetch_is_logged_only_when_degraded(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, caplog, degraded: bool,
    ):
        """A pass that does not fetch the active slot reports its expired
        login. It was ignored only if the read was degraded, and then one line
        says so, however many passes see it."""
        import logging
        sample_sequence_data["accounts"]["2"]["email"] = "b@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        live, backup = (json.dumps({"claudeAiOauth": {
            "accessToken": f"sk-{n}", "refreshToken": f"rt-{n}",
            "expiresAt": 1000}}) for n in ("live", "backup"))
        s._write_account_credentials("2", "b@example.com", backup)
        s._record_active_verdict(ActiveCredentials(live, False, degraded))
        info = [(2, "b@example.com", "", "", True, live, "")]

        with patch.object(s, "current_account_number", return_value="2"), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            s._collect_usage_entries(info, fetch=set())
            s._collect_usage_entries(info, fetch=set())

        lines = [
            r.getMessage() for r in caplog.records
            if "not saved: degraded read" in r.getMessage()
        ]
        assert len(lines) == (1 if degraded else 0), lines
        assert not any("sk-live" in line or "rt-live" in line for line in lines)


class TestActiveReloginRecovery:
    """Issue #456: logging in again with Claude Code replaces the live login
    only, so a quarantined active slot's backup keeps the struck generation.
    The collector gives such a slot a paced attempt that saves the new login
    before it fetches."""

    EMAIL, UUID, ORG = "owner@example.com", "owner-uuid", "owner-org"
    IDENT = {"1": (EMAIL, ORG)}
    USAGE = {"five_hour": {"pct": 25.0}, "seven_day": {"pct": 10.0}}

    @staticmethod
    def _cred(name: str, expires_in_s: int = 3600, refresh: bool = True) -> str:
        data = {
            "accessToken": f"at-{name}",
            "expiresAt": int((time.time() + expires_in_s) * 1000),
        }
        if refresh:
            data["refreshToken"] = f"rt-{name}"
        return json.dumps({"claudeAiOauth": data})

    def _quarantined(self, temp_home, monkeypatch, old, *, fingerprint=True):
        """Slot 1 is the active account and ``old`` (live and backup) was
        refused. Returns the switcher and one mock per endpoint."""
        (temp_home / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "emailAddress": self.EMAIL, "accountUuid": self.UUID,
            "organizationUuid": self.ORG,
        }}))
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, {
            "activeAccountNumber": 1, "sequence": [1],
            "accounts": {"1": {
                "email": self.EMAIL, "uuid": self.UUID,
                "organizationUuid": self.ORG,
            }},
        })
        s._write_account_credentials("1", self.EMAIL, old)
        s._write_credentials(old)
        claims = s._usage_store.reserve(["1"], self.IDENT, respect_plans=False)
        s._usage_store.record(
            {"1": FetchRecord(
                error="invalid_grant",
                struck_fp=oauth.credential_fingerprint(old) if fingerprint else None,
            )},
            self.IDENT, claims,
        )
        net = MagicMock()
        net.usage.return_value = oauth.UsageOutcome(usage=self.USAGE)
        net.profile.return_value = {
            "uuid": self.UUID, "email": self.EMAIL, "organizationUuid": self.ORG,
        }
        net.refresh.return_value = oauth.RefreshOutcome(
            credentials=None, error="invalid_grant"
        )
        monkeypatch.setattr(oauth, "try_fetch_usage_for_account", net.usage)
        monkeypatch.setattr(oauth, "fetch_oauth_profile", net.profile)
        monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", net.refresh)
        # Past the strike's failure backoff, and frozen there: a failed
        # attempt's backoff then covers the next pass.
        after_backoff = s._usage_store.clock() + 600
        s._usage_store.clock = lambda: after_backoff
        return s, net

    @staticmethod
    def _collect(s, **kwargs) -> UsageEntry:
        return s._collect_usage_entries(s._build_accounts_info(), **kwargs)["1"]

    def _row(self, s) -> UsageEntry:
        return s._usage_store.entries(self.IDENT)["1"]

    # A refused login stored with a later expiry than the new one's is still
    # replaced by it.
    @pytest.mark.parametrize("old_ends_in_s", [-3600, 7200])
    def test_new_login_is_saved_then_fetched(
        self, temp_home: Path, monkeypatch, old_ends_in_s
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        old = self._cred("old", old_ends_in_s)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        assert self._collect(s).sentinel == USAGE_RELOGIN_REQUIRED
        assert net.mock_calls == []

        new = self._cred("new")
        s._write_credentials(new)  # Claude Code's /login
        entry = self._collect(s)

        assert entry.sentinel is None and entry.last_good == self.USAGE
        assert s._read_account_credentials("1", self.EMAIL) == new
        assert not self._row(s).token_dead()
        # Ownership is settled and the backup saved before the usage request.
        assert [c[0] for c in net.mock_calls] == ["profile", "usage"]
        net.profile.assert_called_once_with("at-new")

    def test_no_attempt_inside_the_backoff(self, temp_home: Path, monkeypatch):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        strike_time = s._usage_store.clock() - 600
        s._usage_store.clock = lambda: strike_time
        assert self._collect(s).sentinel == USAGE_RELOGIN_REQUIRED
        assert net.mock_calls == []

    def test_cache_only_pass_makes_no_attempt(self, temp_home: Path, monkeypatch):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        assert self._collect(s, fetch=set()).sentinel == USAGE_RELOGIN_REQUIRED
        assert net.mock_calls == []

    @pytest.mark.parametrize("profile", [
        None,
        {"uuid": "other-uuid", "email": "other@example.com",
         "organizationUuid": "owner-org"},
    ], ids=["lookup-unavailable", "another-account"])
    def test_unverified_login_is_not_fetched_and_the_retry_is_paced(
        self, temp_home: Path, monkeypatch, profile
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        net.profile.return_value = profile

        for _ in range(3):
            assert self._collect(s).sentinel == USAGE_RELOGIN_REQUIRED

        # One lookup, then the failure backoff holds the next attempt; no
        # usage is read with a login nobody attributed to this slot.
        assert [c[0] for c in net.mock_calls] == ["profile"]
        assert s._read_account_credentials("1", self.EMAIL) == old
        assert self._row(s).token_dead() and self._row(s).last_good is None

    def test_the_refused_grant_is_never_posted_again(
        self, temp_home: Path, monkeypatch
    ):
        """The shape in which the active fetch falls back to the backup's
        grant: the new token is refused and the backup expires later."""
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        old = self._cred("old", 7200)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        new = self._cred("new", 3600)
        s._write_credentials(new)
        net.usage.return_value = oauth.UsageOutcome(usage=None, error="http-401")

        entry = self._collect(s)

        posted = [
            oauth.credential_fingerprint(c.args[0])
            for c in net.refresh.call_args_list
        ]
        assert posted == [oauth.credential_fingerprint(new)]
        # The new login was refused in its own right, and says so.
        assert entry.sentinel == USAGE_RELOGIN_REQUIRED
        assert self._row(s).struck_fingerprint == oauth.credential_fingerprint(new)

    def test_a_429_after_the_save_keeps_its_deadline(
        self, temp_home: Path, monkeypatch
    ):
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        new = self._cred("new")
        s._write_credentials(new)
        net.usage.return_value = oauth.UsageOutcome(
            usage=None, error="http-429", retry_after_s=900.0
        )

        assert self._collect(s).sentinel is None
        row = self._row(s)
        assert s._read_account_credentials("1", self.EMAIL) == new
        assert not row.token_dead() and row.last_error == "http-429"
        assert row.backoff_until is not None
        assert row.backoff_until >= s._usage_store.clock() + 900

        # The strike went with the save, so no later pass clears the row and
        # the server's deadline with it.
        assert self._collect(s).sentinel is None
        assert net.usage.call_count == 1
        assert self._row(s).backoff_until == row.backoff_until
        net.refresh.assert_not_called()

    def test_another_collector_during_the_request_leaves_its_outcome_to_land(
        self, temp_home: Path, monkeypatch
    ):
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        info = s._build_accounts_info()

        def during_the_request(*_args, **_kwargs):
            # A second surface's cache-only pass while the first is waiting.
            s._collect_usage_entries(info, fetch=set())
            return oauth.UsageOutcome(
                usage=None, error="http-429", retry_after_s=900.0
            )

        net.usage.side_effect = during_the_request
        s._collect_usage_entries(info)

        row = self._row(s)
        assert row.last_error == "http-429"
        assert row.backoff_until is not None

    def test_another_collector_right_after_the_save_leaves_the_lease_alone(
        self, temp_home: Path, monkeypatch
    ):
        """The moment the backup holds the new login and the strike is still
        on the row is when a second collector's own stale-strike clear would
        fire. The row is under the first collector's lease, so it waits."""
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        info = s._build_accounts_info()
        save = s._resync_rotated_backup

        def save_then_second_collector(*args):
            save(*args)
            s._collect_usage_entries(info, fetch=set())

        monkeypatch.setattr(s, "_resync_rotated_backup", save_then_second_collector)
        net.usage.return_value = oauth.UsageOutcome(
            usage=None, error="http-429", retry_after_s=900.0
        )
        s._collect_usage_entries(info)

        row = self._row(s)
        assert row.last_error == "http-429" and not row.token_dead()
        assert row.backoff_until is not None
        assert row.backoff_until >= s._usage_store.clock() + 900
        monkeypatch.setattr(s, "_resync_rotated_backup", save)
        self._collect(s)
        assert net.usage.call_count == 1

    def test_a_collector_that_saw_the_strike_earlier_clears_nothing_once_it_is_gone(
        self, temp_home: Path, monkeypatch
    ):
        """A second collector reads the stale strike right after the save but
        reaches the store only after the first has cleared it and recorded a
        429. Its clear finds no strike and leaves that deadline alone."""
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        info = s._build_accounts_info()
        save = s._resync_rotated_backup
        clear = s._usage_store.clear_dead_token
        arriving_late: list = []

        def hold_back_the_scans_clear(nums, identities, **kwargs):
            if kwargs.get("claims") == {}:
                arriving_late.append(lambda: clear(nums, identities, **kwargs))
                return set()
            return clear(nums, identities, **kwargs)

        def save_then_second_collector(*args):
            save(*args)
            monkeypatch.setattr(
                s._usage_store, "clear_dead_token", hold_back_the_scans_clear
            )
            s._collect_usage_entries(info, fetch=set())
            monkeypatch.setattr(s._usage_store, "clear_dead_token", clear)

        monkeypatch.setattr(s, "_resync_rotated_backup", save_then_second_collector)
        net.usage.return_value = oauth.UsageOutcome(
            usage=None, error="http-429", retry_after_s=900.0
        )
        s._collect_usage_entries(info)
        deadline = self._row(s).backoff_until
        assert deadline is not None and len(arriving_late) == 1

        assert arriving_late[0]() == set()
        assert self._row(s).backoff_until == deadline
        monkeypatch.setattr(s, "_resync_rotated_backup", save)
        self._collect(s)
        assert net.usage.call_count == 1

    def test_a_lost_lease_stops_the_attempt_before_the_fetch(
        self, temp_home: Path, monkeypatch
    ):
        """A `cswap add` elsewhere clears the row and takes the lease with
        it. An outcome under the old lease would not be recorded, so the
        request is not sent."""
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        new = self._cred("new")
        s._write_credentials(new)
        verified = net.profile.return_value

        def lookup_while_the_row_is_cleared(_token):
            s._usage_store.clear_dead_token(["1"], self.IDENT)
            return verified

        net.profile.side_effect = lookup_while_the_row_is_cleared
        self._collect(s)

        net.usage.assert_not_called()
        assert s._read_account_credentials("1", self.EMAIL) == new
        assert self._row(s).last_error is None

    def test_a_backup_another_writer_replaced_is_not_taken_for_the_save(
        self, temp_home: Path, monkeypatch
    ):
        """The struck grant is gone from the backup, but not because this
        login was verified and saved."""
        old = self._cred("old", -3600)
        s, net = self._quarantined(temp_home, monkeypatch, old)
        s._write_credentials(self._cred("new"))
        third = self._cred("third")

        def failed_lookup(_token):
            s._write_account_credentials("1", self.EMAIL, third)
            return None

        net.profile.side_effect = failed_lookup
        self._collect(s)

        net.usage.assert_not_called()
        assert self._row(s).last_error == "login-unverified"
        assert self._row(s).last_good is None
        assert s._read_account_credentials("1", self.EMAIL) == third

    @pytest.mark.parametrize("case", [
        "same-generation", "expired", "no-expiry", "infinite-expiry",
        "no-refresh-token", "degraded-read", "strike-without-fingerprint",
    ])
    def test_anything_short_of_a_usable_new_login_stays_quarantined(
        self, temp_home: Path, monkeypatch, case
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        old = self._cred("old", 3600 if case == "same-generation" else -3600)
        s, net = self._quarantined(
            temp_home, monkeypatch, old,
            fingerprint=case != "strike-without-fingerprint",
        )
        if case == "expired":
            s._write_credentials(self._cred("new", -3600))
        elif case in ("no-expiry", "infinite-expiry"):
            login = json.loads(self._cred("new"))
            if case == "no-expiry":
                del login["claudeAiOauth"]["expiresAt"]
            else:
                login["claudeAiOauth"]["expiresAt"] = float("inf")
            s._write_credentials(json.dumps(login))
        elif case == "no-refresh-token":
            s._write_credentials(self._cred("new", refresh=False))
        elif case != "same-generation":
            s._write_credentials(self._cred("new"))
        info = s._build_accounts_info()
        if case == "degraded-read":
            s._record_active_verdict(ActiveCredentials(info[0][5], False, True))

        assert s._collect_usage_entries(info)["1"].sentinel == USAGE_RELOGIN_REQUIRED
        assert net.mock_calls == []
        assert s._read_account_credentials("1", self.EMAIL) == old
        # No attempt was claimed either: the row still carries the strike's
        # own failure, not a failed save.
        assert self._row(s).last_error == "invalid_grant"


class TestUltraReviewCoverageGaps:
    """Ultra-review test-coverage findings: demotion re-read branch,
    degraded+force_refresh, active-path struck_fp stamping, add-path
    session-shell guards, gate-writes-live regression guard."""

    _EXPIRED = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-active",
                          "refreshToken": "rt-orig", "expiresAt": 1000}})

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    # -- demotion re-read branch (finding: entirely untested) -------------

    def test_demotion_downgrades_invalid_grant_when_source_moved(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict
    ):
        """A lineage that MOVED mid-POST means we consumed a superseded
        copy — evidence about our bytes, not the slot: invalid_grant
        demotes to transient refresh-failed."""
        s = self._switcher(sample_sequence_data)
        moved = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-moved",
                              "refreshToken": "rt-moved",
                              "expiresAt": 5000}})
        reads = {"n": 0}

        def read_backup(num, email):
            reads["n"] += 1
            # first read (recovery input): the expired copy;
            # demotion re-read: the store moved to a different lineage
            return self._EXPIRED if reads["n"] <= 1 else moved

        with patch.object(s, "_read_credentials",
                          return_value=self._EXPIRED), \
             patch.object(s, "_read_account_credentials",
                          side_effect=read_backup), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")), \
             patch("claude_swap.oauth.try_fetch_usage_for_account"):
            rec = s._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert rec.error == "refresh-failed"     # demoted, no strike
        assert rec.struck_fp is None

    def test_demotion_reread_error_still_strikes(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict
    ):
        """The except-Exception fallback (re-read failed → moved=False)
        keeps the permanent verdict: a dead lineage must not escape
        quarantine because a local read glitched."""
        s = self._switcher(sample_sequence_data)
        reads = {"n": 0}

        def read_backup(num, email):
            reads["n"] += 1
            if reads["n"] <= 1:
                return self._EXPIRED
            raise OSError("transient read failure")

        with patch.object(s, "_read_credentials",
                          return_value=self._EXPIRED), \
             patch.object(s, "_read_account_credentials",
                          side_effect=read_backup), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")), \
             patch("claude_swap.oauth.try_fetch_usage_for_account"):
            rec = s._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert rec.error == "invalid_grant"

    # -- active-path struck_fp stamping (finding: never asserted) ---------

    def test_active_invalid_grant_binds_strike_to_posted_input(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict
    ):
        s = self._switcher(sample_sequence_data)
        with patch.object(s, "_read_credentials",
                          return_value=self._EXPIRED), \
             patch.object(s, "_read_account_credentials",
                          return_value=self._EXPIRED), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")), \
             patch("claude_swap.oauth.try_fetch_usage_for_account"):
            rec = s._fetch_active_usage("1", "test@example.com", self._EXPIRED)

        assert rec.error == "invalid_grant"
        assert rec.struck_fp == oauth.credential_fingerprint(self._EXPIRED)

    # -- degraded + force_refresh (finding: only expired arm tested) ------

    def test_degraded_plus_server_401_defers_with_the_401_record(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict
    ):
        """Locally-valid token, server 401s, degraded read: no consume, and
        the 401 ERROR record (not the keychain sentinel) reaches the store
        so backoff paces retries."""
        from claude_swap.oauth import UsageOutcome
        s = self._switcher(sample_sequence_data)
        fresh = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-f", "refreshToken": "rt-f",
                              "expiresAt": 9999999999000}})
        s._record_active_verdict(ActiveCredentials("", False, True))
        with patch(
            "claude_swap.oauth.try_fetch_usage_for_account",
            return_value=UsageOutcome(None, error="http-401"),
        ), patch(
            "claude_swap.oauth.try_refresh_oauth_credentials"
        ) as post:
            rec = s._fetch_active_usage("1", "test@example.com", fresh)
        post.assert_not_called()
        assert rec.error == "http-401"
        assert rec.sentinel is None

    # -- add-path session-shell guards (finding: unexercised) -------------

    def test_add_account_refuses_inside_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        s = self._switcher(sample_sequence_data)
        inside = s.backup_dir / "sessions" / "1-test-example-com"
        inside.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(inside))
        with pytest.raises(SwitchError):
            s.add_account()

    def test_add_token_refuses_inside_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch
    ):
        s = self._switcher(sample_sequence_data)
        inside = s.backup_dir / "sessions" / "1-test-example-com"
        inside.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(inside))
        with pytest.raises(SwitchError):
            s.add_account_from_token("sk-ant-oat01-xyz")

    # -- gate never writes the live store (finding: vacuous mock test) ----

    def test_gate_success_never_touches_live_store(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The REAL gate's persist path writes the slot backup only — a
        regression that wrote the live store would race a running CC."""
        s = self._switcher(sample_sequence_data)
        old = json.dumps({
            "claudeAiOauth": {"accessToken": "a", "refreshToken": "rt",
                              "expiresAt": 1000}})
        new = json.dumps({
            "claudeAiOauth": {"accessToken": "b", "refreshToken": "rt2",
                              "expiresAt": 9999999999000}})
        s._write_account_credentials("1", "test@example.com", old)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(new, None)), \
             patch.object(s, "_write_credentials") as write_live:
            out = s.consume_backup_grant("1", "test@example.com", old)
        assert out.credentials == new
        write_live.assert_not_called()
        assert s._read_account_credentials("1", "test@example.com") == new


class TestUnreadableBackupIsNotAbsent:
    """The three sites this PR added or modified that still read the PLAIN
    reader's ``""`` as ABSENT.

    ``_read_account_credentials`` answers ``""`` for both "this slot has no
    credential" and "the Keychain would not let me read it". Every decision
    below is destructive in one direction or the other, so an unreadable
    backup must license neither.
    """

    _OLD = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-old", "refreshToken": "rt-old",
                          "expiresAt": 1000}})
    _NEW = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new",
                          "expiresAt": 9999999999000}})

    def _macos_switcher(self, sample_sequence_data, email="test@example.com"):
        sample_sequence_data["accounts"]["1"]["email"] = email
        s = ClaudeAccountSwitcher()
        s.platform = Platform.MACOS
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    # -- C-1: the consume gate's POST-POST CAS re-read -------------------

    def test_backup_unreadable_after_post_is_not_a_removed_slot(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
        block_real_keychain,
    ):
        """A Keychain that locks during the ~1s refresh POST must not be
        reported as "freshened, safe to activate".

        The PRE-POST read at the top of the gate uses ``_ex`` and defers on
        unreadable. The POST-POST CAS re-read uses the plain reader, so the
        same lock reads as "the slot was emptied mid-POST (remove-account)"
        — a reason deliberately excluded from ``_DEMOTING_STASH_REASONS``
        because a REMOVED slot has nothing left to activate. The grant IS
        spent and the slot still holds the generation that spent it, so
        ``error=None`` sends ``autoswitch._freshen_target`` and
        ``session.setup_session`` onto a credential whose first refresh gets
        ``invalid_grant``.
        """
        s = self._macos_switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        assert s._read_account_credentials("1", "test@example.com") == self._OLD

        def refresh_then_lock(credentials, **kw):
            # The screen locks while the POST is in flight.
            monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
            return oauth.RefreshOutcome(self._NEW, None)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=refresh_then_lock):
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        reasons = [
            m.get("reason") for m in s.list_unclaimed_credentials().values()
        ]
        assert reasons, "the consumed successor must still be stashed"
        assert "consume-gate-slot-removed" not in reasons, (
            "an unreadable Keychain is not a removed slot"
        )
        assert out.error is not None, (
            "the slot still holds the generation whose grant was just spent, "
            "so `error is None` tells every caller it is safe to activate"
        )

    # -- C-2: the dead-token second-source check -------------------------

    def test_unreadable_backup_never_erases_a_live_dead_token_strike(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
        block_real_keychain,
    ):
        """One transient lock must not zero a persisted quarantine.

        ``_entry_token_dead``'s second-source check reads the active slot's
        backup with the plain reader, so an unreadable backup is
        ``bool("") is False`` and the strike is dropped.
        ``_collect_usage_entries`` then takes its
        ``elif entry.auth_dead_strikes and entry.token_dead():`` branch and
        calls ``clear_dead_token``, which zeroes ``authDeadStrikes`` AND
        ``struckFingerprint`` in the PERSISTED store. A genuinely dead
        account is un-quarantined by one momentary lock and never says
        "re-login needed" again.
        """
        s = self._macos_switcher(sample_sequence_data, email="b@example.com")
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live",
                              "refreshToken": "rt-live",
                              "expiresAt": 9999999999000}})
        dead_backup = self._OLD
        s._write_account_credentials("1", "b@example.com", dead_backup)
        identities = {"1": ("b@example.com", "")}
        # The strike is bound to the BACKUP generation; the live credential
        # has since rotated onto a different one.
        s._usage_store.record(
            {"1": FetchRecord(
                error="invalid_grant",
                struck_fp=oauth.credential_fingerprint(dead_backup))},
            identities,
        )
        for _ in range(5):
            s._usage_store.record(
                {"1": FetchRecord(
                    error="invalid_grant",
                    struck_fp=oauth.credential_fingerprint(dead_backup))},
                identities,
            )
        entry = s._usage_store.entries(identities, [])["1"]
        assert entry.token_dead(), "the row must be struck to begin with"

        info = [(1, "b@example.com", "", "", True, live, "")]
        assert s._entry_token_dead(entry, "1", "b@example.com", live, True), (
            "with a readable backup the backup-bound strike holds"
        )

        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        s._collect_usage_entries(info, fetch=set())

        after = s._usage_store.entries(identities, [])["1"]
        assert after.auth_dead_strikes > 0, (
            "one unreadable pass erased the persisted strike count"
        )
        assert after.struck_fingerprint is not None, (
            "one unreadable pass erased the persisted struck fingerprint"
        )

    # -- C-2b: the dead-token second-source check with NO strike to hold -

    def test_active_slot_with_zero_strikes_and_unreadable_backup_is_not_dead(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
        block_real_keychain,
    ):
        """A transient Keychain read must not manufacture a dead verdict
        for a row that was never struck.

        The ``unreadable`` branch's own comment justifies holding a strike
        because the row "already took AUTH_DEAD_STRIKES invalid_grants" —
        but the code returns ``True`` unconditionally, with no check that
        any strike actually exists. A healthy active account (zero
        ``auth_dead_strikes``) whose backup read merely times out must not
        be reported as "re-login needed".
        """
        s = self._macos_switcher(sample_sequence_data, email="b@example.com")
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live",
                              "refreshToken": "rt-live",
                              "expiresAt": 9999999999000}})
        identities = {"1": ("b@example.com", "")}
        entry = s._usage_store.entries(identities, [])["1"]
        assert entry.auth_dead_strikes == 0, "the row must never have been struck"

        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        assert not s._entry_token_dead(entry, "1", "b@example.com", live, True), (
            "zero strikes plus an unreadable backup must not report dead"
        )

    # -- C-3: the import auto-heal's verdict -----------------------------

    def test_unreadable_backup_is_not_a_dead_slot_for_import(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch,
        block_real_keychain,
    ):
        """``cswap import`` must not overwrite a healthy slot it cannot read.

        ``_slot_token_dead``'s ``stored`` read is plain. Unreadable → ``""``
        → ``credential_fingerprint("")`` is None → ``token_dead`` skips the
        binding check entirely (``stored_fp is not None and …``) → True.
        ``import_accounts`` then takes the "quarantined: refresh token dead"
        branch and REPLACES the slot's credential without ``--force``.
        """
        s = self._macos_switcher(sample_sequence_data, email="b@example.com")
        # The strike is bound to a generation the slot no longer stores, so
        # the correct verdict is "healed / not dead".
        s._write_account_credentials("1", "b@example.com", self._NEW)
        identities = {"1": ("b@example.com", "")}
        for _ in range(6):
            s._usage_store.record(
                {"1": FetchRecord(error="invalid_grant",
                                  struck_fp="sha256:condemnedgen")},
                identities,
            )
        assert s._usage_store.entries(identities, [])["1"].token_dead()
        assert not s._slot_token_dead("1", "b@example.com"), (
            "with a readable backup the strike is healed by the fingerprint"
        )

        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        assert not s._slot_token_dead("1", "b@example.com"), (
            "an unreadable backup skips the fingerprint binding entirely, so "
            "a healthy slot reads as dead and a plain import replaces it"
        )

    def test_an_active_slot_with_an_unreadable_backup_is_not_dead_for_import(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch, block_real_keychain,
    ):
        """The ACTIVE half of the same question, which has the opposite
        safe default from the collectors'.

        On an active slot ``_slot_token_dead`` delegates to
        ``_entry_token_dead``, whose backup read is the SECOND source. There,
        an unreadable backup must HOLD the strike (C-2: erasing it zeroes the
        persisted quarantine). Here the same True means "replace this slot's
        credential without --force". So the import's own read has to answer
        before the delegation, or fixing C-2 re-opens C-3 on the active path.
        """
        s = self._macos_switcher(sample_sequence_data, email="b@example.com")
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live",
                              "refreshToken": "rt-live",
                              "expiresAt": 9999999999000}})
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, {"oauthAccount": {
            "emailAddress": "b@example.com", "accountUuid": "uuid-1",
            "organizationUuid": "", "organizationName": "",
        }})
        s._store._write_active_credentials_file(live)
        s._write_account_credentials("1", "b@example.com", self._NEW)
        assert s.current_account_number() == "1"

        identities = {"1": ("b@example.com", "")}
        # Struck on a generation NEITHER stored source holds — healed.
        for _ in range(6):
            s._usage_store.record(
                {"1": FetchRecord(error="invalid_grant",
                                  struck_fp="sha256:condemnedgen")},
                identities,
            )
        assert s._usage_store.entries(identities, [])["1"].token_dead()
        assert not s._slot_token_dead("1", "b@example.com")

        monkeypatch.setattr(macos_keychain, "get_password", _raise_locked)
        assert not s._slot_token_dead("1", "b@example.com"), (
            "the active path delegates to the collectors' rule, which holds "
            "an unprovable strike — correct there, destructive here"
        )

    # -- C-2: `.value or ""` collapses a read ERROR into ABSENT -----------

    def test_active_read_error_is_not_condemned_as_dead(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        """``ActiveCredentials.value`` is tri-state: ``""`` is genuinely
        absent in every backend, ``None`` is a plaintext-file read ERROR.
        ``_slot_token_dead``'s active branch used ``.value or ""``, which
        collapses ``None`` into ``""``. ``credential_fingerprint("")`` is
        None, and ``token_dead(stored_fp=None)`` skips the binding check
        and binds UNCONDITIONALLY — so a live slot whose credential
        momentarily could not be read was condemned as refresh-token-dead,
        and ``import_accounts`` replaces it without ``--force``. Platform-
        independent: the read error comes from the plaintext credentials
        file, not the Keychain, so this is provable on Linux.
        """
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        sample_sequence_data["accounts"]["1"]["email"] = "b@example.com"
        s._write_json(s.sequence_file, sample_sequence_data)
        dead = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-dead", "refreshToken": "rt-dead",
                              "expiresAt": 1000}})
        live = json.dumps({
            "claudeAiOauth": {"accessToken": "sk-live", "refreshToken": "rt-live",
                              "expiresAt": 9999999999000}})
        cfg = s._get_claude_config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        s._write_json(cfg, {"oauthAccount": {
            "emailAddress": "b@example.com", "accountUuid": "uuid-1",
            "organizationUuid": "", "organizationName": "",
        }})
        identities = {"1": ("b@example.com", "")}
        for _ in range(6):
            s._usage_store.record(
                {"1": FetchRecord(error="invalid_grant",
                                  struck_fp=oauth.credential_fingerprint(dead))},
                identities,
            )
        assert s._usage_store.entries(identities, [])["1"].token_dead(), (
            "premise: the row must be struck to begin with"
        )

        def verdict(active_value):
            monkeypatch.setattr(
                s._store, "_read_active_credentials",
                lambda: ActiveCredentials(active_value, False, False),
            )
            return s._slot_token_dead("1", "b@example.com")

        monkeypatch.setattr(s, "current_account_number", lambda: "1")

        assert verdict(dead) is True, (
            "control A broken: the instrument never says yes (matches struck)"
        )
        assert verdict(live) is False, (
            "control B broken: the instrument never says no (replaced since)"
        )
        assert verdict(None) is False, (
            "an active credential that could not be READ (plaintext-file "
            "error) was condemned as refresh-token-dead; "
            "credential_fingerprint('') is None, which token_dead() treats "
            "as 'binds unconditionally', and import_accounts replaces the "
            "slot's credential without --force"
        )


class TestStashReaderUnreadableVsAbsent:
    """I-1: ``_read_unclaimed_credential`` collapses UNREADABLE onto ABSENT
    (its own docstring says so), so ``_adopt_stashed_successor`` silently
    declines and the gate falls through to POSTing the store's spent
    generation instead of adopting the live successor sitting right there.

    Rows A/B/C mirror the review's measured table exactly. The corrupt-entry
    row is a fourth, distinct state: its bytes are genuinely unrecoverable
    (not merely inaccessible right now), so it must keep its CURRENT
    behaviour byte-identical before and after the fix.
    """

    _OLD = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-old", "refreshToken": "rt-old",
                          "expiresAt": 1000}})
    _NEW = json.dumps({
        "claudeAiOauth": {"accessToken": "sk-new", "refreshToken": "rt-new",
                          "expiresAt": 9999999999000}})

    def _switcher(self, sample_sequence_data):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        return s

    def _stash_successor(self, s):
        return s._store._write_unclaimed_credential(
            self._NEW,
            {"reason": "consume-gate-persist-lock-failed",
             "configSlot": "1",
             "consumedFp": oauth.credential_fingerprint(self._OLD),
             "fingerprint": oauth.credential_fingerprint(self._NEW)},
        )

    def _post_rejects_spent(self, credentials, **kw):
        # The gate is only ever exercised here with the spent snapshot as
        # input; the adopted-successor path short-circuits before any POST.
        assert credentials == self._OLD, (
            f"posted something other than the spent snapshot: {credentials!r}"
        )
        return oauth.RefreshOutcome(None, "invalid_grant")

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_row_a_unreadable_entry_does_not_post_the_spent_generation(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """ROW A: the stash entry exists but is momentarily unreadable
        (locked Keychain, mid-unmount, transient EIO). Adoption must DEFER,
        not fall through to POSTing the store's already-spent generation."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        entry_path = s._store._stash_entry_path(self._stash_successor(s))
        entry_path.chmod(0o000)
        try:
            with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                       side_effect=self._post_rejects_spent) as post:
                out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        finally:
            entry_path.chmod(0o600)

        assert not post.called, (
            "DEFECT: an unreadable stash entry made adoption fall through "
            "and POST the spent generation it was supposed to replace"
        )
        assert out.error == "stash-unreadable", (
            f"unreadable stash entry -> error={out.error!r}; the entry is "
            "the only copy of the live credential, so the gate must defer, "
            "never report the spent-generation POST's invalid_grant"
        )
        assert s.list_unclaimed_credentials(), (
            "the entry must survive for the next pass to adopt"
        )

    def test_row_b_control_readable_entry_adopts(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """ROW B (control): a readable entry adopts normally. Must stay
        true before and after the fix -- the fix only touches the unreadable
        branch."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        self._stash_successor(s)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert not post.called, "adopted successor must short-circuit the POST"
        assert out.error is None
        assert out.credentials == self._NEW
        assert not s.list_unclaimed_credentials(), "stash entry consumed"

    def test_row_c_control_nothing_stashed_posts_the_snapshot(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """ROW C (control): nothing stashed, so the gate has no successor to
        adopt and must POST the snapshot. Must stay true before and after
        the fix."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._post_rejects_spent) as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert post.called
        assert out.error == "invalid_grant"

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_corrupt_entry_keeps_its_current_behaviour(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """A CORRUPT (undecodable) stash entry is a different defect from an
        unreadable one: its bytes are genuinely gone, not just momentarily
        inaccessible. It must keep POSTing the spent snapshot exactly as it
        does today -- the fix must not change this row at all."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        entry_path = s._store._stash_entry_path(self._stash_successor(s))
        entry_path.write_text("not-valid-base64!!!", encoding="utf-8")

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._post_rejects_spent) as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert post.called, (
            "a corrupt (undecodable) entry must behave like ABSENT, not "
            "like unreadable -- its bytes are unrecoverable, not just "
            "temporarily inaccessible"
        )
        assert out.error == "invalid_grant"
        assert s._read_account_credentials("1", "test@example.com") == self._OLD, (
            "an unreadable/undecodable stash entry must never be written into "
            "the slot: an empty adopt destroys the slot's credential, and "
            "`refresh_input = current or snapshot` hides it from every "
            "POST-side assertion"
        )

    def test_undecodable_entry_bytes_are_corrupt_not_a_crash(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """Bytes that are not UTF-8 at all are the same corrupt entry as bad
        base64, and must reach the same terminal verdict instead of raising
        out of the reader on the caller's behalf."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        entry_path = s._store._stash_entry_path(self._stash_successor(s))
        entry_path.write_bytes(b"\xff\xfegarbled")

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._post_rejects_spent) as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert post.called
        assert out.error == "invalid_grant"
        assert s._read_account_credentials("1", "test@example.com") == self._OLD

    def test_row_d_absent_entry_bytes_terminate_instead_of_deferring(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """ROW D: the manifest row survives (a crash between the unlink and
        the manifest rewrite in ``_remove_unclaimed_credential``), but the
        bytes are GONE. Unlike row A's momentarily-unreadable entry, no
        retry can ever adopt them -- the gate must reach a terminal verdict
        (POST the spent snapshot and report invalid_grant), not defer
        forever the way an UNREADABLE entry correctly does."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._store._stash_entry_path(self._stash_successor(s)).unlink()

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._post_rejects_spent) as post:
            out = s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert post.called, (
            "an absent entry must not defer -- nothing can ever adopt bytes "
            "that are already gone"
        )
        assert out.error == "invalid_grant"

    def test_absent_entry_is_retired_not_rescanned_forever(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """Minor 5: an ABSENT-bytes row has the same never-adoptable
        property as a CAS-conflict entry, which is already retired at the
        point of discovery (see the ``consume-gate-cas-conflict`` branch
        above). Left un-retired, it is re-scanned on every gate pass and
        leaks in ``--json``'s ``unclaimedCredentials`` forever,
        indistinguishable from an entry still pending adoption."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        s._store._stash_entry_path(self._stash_successor(s)).unlink()

        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   side_effect=self._post_rejects_spent):
            s.consume_backup_grant("1", "test@example.com", self._OLD)

        assert not s.list_unclaimed_credentials(), (
            "an absent-bytes stash entry must be retired once the gate "
            "confirms it can never be adopted, the same way a CAS-conflict "
            "entry already is"
        )

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    def test_unreadable_row_does_not_starve_a_readable_sibling(
        self, temp_home: Path, sample_sequence_data: dict,
    ):
        """Minor 2: two stash rows can share a ``consumedFp`` (repeated
        persist-failures on the same generation stash more than once). An
        unreadable row must not abort the whole manifest scan before a
        later, readable, adoptable sibling on the same generation is
        tried."""
        s = self._switcher(sample_sequence_data)
        s._write_account_credentials("1", "test@example.com", self._OLD)
        unreadable_id = self._stash_successor(s)
        entry_path = s._store._stash_entry_path(unreadable_id)
        entry_path.chmod(0o000)
        try:
            # A second row on the SAME generation, readable, must still be
            # reached and adopted despite the first row being unreadable.
            second_id = s._store._write_unclaimed_credential(
                self._NEW,
                {"reason": "consume-gate-persist-lock-failed",
                 "configSlot": "1",
                 "consumedFp": oauth.credential_fingerprint(self._OLD),
                 "fingerprint": oauth.credential_fingerprint(self._NEW)},
            )
            with patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
                out = s.consume_backup_grant("1", "test@example.com", self._OLD)
        finally:
            entry_path.chmod(0o600)

        assert not post.called, (
            "a readable sibling on the same generation must be adopted "
            "instead of POSTing the spent snapshot"
        )
        assert out.credentials == self._NEW, (
            f"expected the readable sibling's credentials to be adopted, "
            f"got {out.credentials!r} (error={out.error!r}) -- the "
            "unreadable row starved the scan before the readable one was "
            "reached"
        )
        assert second_id not in s.list_unclaimed_credentials()


class TestSessionShellGuardCoversEveryMutator:
    """H-4: `_refuse_session_shell`'s docstring claims "a shared chokepoint
    so every entry point is covered once", but the chokepoint it sits on is
    `_perform_switch`, not the store. Measured with CLAUDE_CONFIG_DIR pointed
    at a session profile dir:

        switch_to:        refused, correct
        remove_account:   SUCCEEDED inside a session shell   (seq now: [1])
        swap_accounts:    SUCCEEDED inside a session shell
        purge:            reached the confirmation prompt, not the guard

    `remove_account` additionally deletes the session profile of the very
    shell it is running in, via `_delete_account_files`.
    """

    def _switcher(self, sample_sequence_data, monkeypatch):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, sample_sequence_data)
        inside = s.backup_dir / "sessions" / "1-test-example-com"
        inside.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(inside))
        return s

    def test_remove_account_refuses_inside_a_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        s = self._switcher(sample_sequence_data, monkeypatch)
        with pytest.raises(SwitchError):
            s.remove_account("2", assume_yes=True)
        assert s._get_sequence_data()["sequence"] == [1, 2], (
            "the roster was mutated from inside a session shell"
        )

    def test_swap_accounts_refuses_inside_a_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        s = self._switcher(sample_sequence_data, monkeypatch)
        with pytest.raises(SwitchError):
            s.swap_accounts("1", "2")

    def test_move_account_refuses_inside_a_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        s = self._switcher(sample_sequence_data, monkeypatch)
        with pytest.raises(SwitchError):
            s.move_account("2", "5")

    def test_purge_refuses_inside_a_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        """Must refuse at the guard, BEFORE the confirmation prompt — a
        prompt is not a guard, and purge deletes everything."""
        s = self._switcher(sample_sequence_data, monkeypatch)
        with pytest.raises(SwitchError):
            s.purge()

    def test_set_alias_refuses_inside_a_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        s = self._switcher(sample_sequence_data, monkeypatch)
        with pytest.raises(SwitchError):
            s.set_alias("2", "work")

    def test_unset_alias_refuses_inside_a_session_shell(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, monkeypatch,
    ):
        s = self._switcher(sample_sequence_data, monkeypatch)
        with pytest.raises(SwitchError):
            s.unset_alias("2")


class TestPollPolicyInputsCarryTheWeeklyLine:
    """The poll planner must see the same two switch lines the engine decides
    with: pinned by a hosted engine, else read from the settings file through
    the existing mtime memo."""

    def test_inputs_come_from_the_file_then_the_pin_then_the_file_again(
        self, temp_home
    ):
        import os

        from claude_swap.settings import set_setting, settings_path

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        set_setting(switcher.backup_dir, "autoswitch.threshold", "85")
        set_setting(switcher.backup_dir, "autoswitch.weeklyThreshold", "97")
        set_setting(switcher.backup_dir, "autoswitch.model", "Fable")
        assert switcher._poll_policy_inputs() == (85.0, 97.0, ("Fable",))

        # A later edit is picked up through the mtime key (bumped explicitly
        # so a same-second rewrite cannot hide behind filesystem granularity).
        set_setting(switcher.backup_dir, "autoswitch.weeklyThreshold", "99")
        path = settings_path(switcher.backup_dir)
        later = path.stat().st_mtime + 5
        os.utime(path, (later, later))
        assert switcher._poll_policy_inputs() == (85.0, 99.0, ("Fable",))

        switcher.set_poll_policy_inputs(80.0, None, ())
        assert switcher._poll_policy_inputs() == (80.0, None, ())
        switcher.clear_poll_policy_inputs()
        assert switcher._poll_policy_inputs() == (85.0, 99.0, ("Fable",))

    def test_plans_after_fetch_hands_the_planner_both_lines(self, temp_home):
        from claude_swap import poll_policy
        from claude_swap.usage_store import FetchRecord

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._poll_inputs_override = (85.0, 97.0, ("Fable",))
        info = {"2": (2, "test@example.com", "Org", "", True, "", "")}
        record = FetchRecord(usage={"five_hour": {"pct": 5.0}, "seven_day": {"pct": 93.0}})
        with patch.object(
            poll_policy, "plan_after_fetch", return_value=(1.0, 2.0)
        ) as plan:
            plans = switcher._plans_after_fetch({"2": record}, {}, info)
        assert plans == {"2": (1.0, 2.0)}
        kwargs = plan.call_args.kwargs
        assert kwargs["threshold"] == 85.0
        assert kwargs["weekly_threshold"] == 97.0
        assert kwargs["models"] == ("Fable",)
        assert kwargs["is_active"] is True


class TestSwitchTransactionRollback:
    """``SwitchTransaction.rollback`` restores ``~/.claude.json`` by rename,
    never by truncating the live file in place (#419)."""

    def _transaction(self, tmp_path: Path, original: str):
        from claude_swap.models import SwitchTransaction

        config_path = tmp_path / ".claude.json"
        config_path.write_text(original)
        tx = SwitchTransaction(
            original_credentials="",
            original_config=original,
            original_account_num="1",
            original_email="a@example.com",
            config_path=config_path,
        )
        tx.record_step("config_written")
        return tx, config_path

    def test_config_restore_is_published_by_rename(self, tmp_path: Path):
        from unittest.mock import MagicMock

        original = json.dumps({"oauthAccount": {"emailAddress": "a@example.com"}})
        tx, config_path = self._transaction(tmp_path, original)
        config_path.write_text("{}")  # the half-finished switch's write
        ino = config_path.stat().st_ino
        assert tx.rollback(MagicMock()) is True
        assert config_path.read_text() == original
        if sys.platform != "win32":
            assert config_path.stat().st_ino != ino
            assert config_path.stat().st_mode & 0o777 == 0o600
        assert list(tmp_path.iterdir()) == [config_path]

    def test_failed_config_restore_leaves_the_file_as_it_was(
        self, tmp_path: Path, monkeypatch,
    ):
        from unittest.mock import MagicMock

        original = json.dumps({"oauthAccount": {"emailAddress": "a@example.com"}})
        tx, config_path = self._transaction(tmp_path, original)
        config_path.write_text('{"half": "written"}')

        def refuse(src, dst, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("claude_swap.fsutil.replace_with_retry", refuse)
        assert tx.rollback(MagicMock()) is False
        assert config_path.read_text() == '{"half": "written"}'
        assert list(tmp_path.iterdir()) == [config_path]


class TestSalvageCopyMode:
    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_salvage_copy_is_private_from_creation(
        self, temp_home: Path, monkeypatch,
    ):
        """The aside copy of an unparseable ~/.claude.json can hold
        primaryApiKey: it must be 0600 from the instant it exists, not
        world-readable until a later chmod. With the mode call neutralised,
        the published mode is the one the file was created with."""
        config_path = temp_home / ".claude.json"
        config_path.write_text('{"primaryApiKey": "sk-test", "torn":')
        switcher = ClaudeAccountSwitcher()
        monkeypatch.setattr("claude_swap.fsutil.os.fchmod", lambda *a, **k: None)
        old_umask = os.umask(0o022)
        try:
            salvage = switcher._salvage_unreadable(config_path, False, [])
        finally:
            os.umask(old_umask)
        assert salvage.read_bytes() == config_path.read_bytes()
        assert salvage.stat().st_mode & 0o777 == 0o600
        assert not list(temp_home.glob("*.tmp"))


class TestSessionProfileQuarantineRecovery:
    """Issue #599: a fresh /login inside a quarantined slot's session profile
    must be adopted before the quarantine scan condemns the slot."""

    EMAIL, UUID, ORG = "slot2@example.com", "slot2-uuid", "slot2-org"

    @classmethod
    def _ident(cls) -> dict[str, tuple[str, str]]:
        return {"2": (cls.EMAIL, cls.ORG)}

    @staticmethod
    def _usage() -> dict[str, dict[str, float]]:
        return {"five_hour": {"pct": 12.0}, "seven_day": {"pct": 5.0}}

    @staticmethod
    def _cred(name: str, expires_in_s: int = 3600) -> str:
        return json.dumps({
            "claudeAiOauth": {
                "accessToken": f"at-{name}",
                "refreshToken": f"rt-{name}",
                "expiresAt": int((time.time() + expires_in_s) * 1000),
            }
        })

    def _quarantined_idle_slot(self, temp_home: Path, monkeypatch, old: str):
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": "active@example.com",
                "accountUuid": "active-uuid",
                "organizationUuid": "active-org",
            }
        }))
        s = ClaudeAccountSwitcher()
        s._setup_directories()
        s._write_json(s.sequence_file, {
            "activeAccountNumber": 1,
            "sequence": [1, 2],
            "accounts": {
                "1": {
                    "email": "active@example.com",
                    "uuid": "active-uuid",
                    "organizationUuid": "active-org",
                },
                "2": {
                    "email": self.EMAIL,
                    "uuid": self.UUID,
                    "organizationUuid": self.ORG,
                },
            },
        })
        s._write_account_credentials("1", "active@example.com", self._cred("active", 3600))
        s._write_credentials(self._cred("active", 3600))
        s._write_account_credentials("2", self.EMAIL, old)
        claims = s._usage_store.reserve(["2"], self._ident(), respect_plans=False)
        s._usage_store.record(
            {"2": FetchRecord(
                error="invalid_grant",
                struck_fp=oauth.credential_fingerprint(old),
            )},
            self._ident(),
            claims,
        )
        net = MagicMock()
        net.usage.return_value = oauth.UsageOutcome(usage=self._usage())
        net.refresh.return_value = oauth.RefreshOutcome(
            credentials=None, error="invalid_grant"
        )
        monkeypatch.setattr(oauth, "try_fetch_usage_for_account", net.usage)
        monkeypatch.setattr(oauth, "try_refresh_oauth_credentials", net.refresh)
        after_backoff = s._usage_store.clock() + 600
        s._usage_store.clock = lambda: after_backoff
        # Every pass looks at the profile, as a one-shot command does. The
        # tests of the reuse set the window themselves.
        monkeypatch.setattr("claude_swap.switcher._SESSION_LOGIN_RECHECK_S", 0.0)
        return s, net

    @staticmethod
    def _count_looks(s: ClaudeAccountSwitcher, monkeypatch) -> list[str]:
        """Record the slot of every look at a profile for a renewed login."""
        looks: list[str] = []
        look = s._session_login_waiting

        def counting(entry, slot, email, org_uuid):
            looks.append(slot)
            return look(entry, slot, email, org_uuid)

        monkeypatch.setattr(s, "_session_login_waiting", counting)
        return looks

    @staticmethod
    def _seed_session(
        s: ClaudeAccountSwitcher, creds: str, *, email: str = EMAIL, org: str = ORG
    ) -> Path:
        session_dir = s._session_dir("2", TestSessionProfileQuarantineRecovery.EMAIL)
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / ".credentials.json").write_text(creds)
        (session_dir / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "organizationUuid": org}
        }))
        return session_dir

    def test_renewed_session_profile_heals_quarantined_slot(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert net.mock_calls == []

        new = self._cred("new", 7200)
        self._seed_session(s, new)

        healed = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert healed["2"].sentinel is None
        assert healed["2"].last_good == self._usage()
        assert s._read_account_credentials("2", self.EMAIL) == new
        assert not s._usage_store.entries(self._ident())["2"].token_dead()
        net.refresh.assert_not_called()
        net.usage.assert_called_once()

    def test_live_session_is_not_adopted_or_unquarantined(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        new = self._cred("new", 7200)
        session_dir = self._seed_session(s, new)
        records = session_dir / "sessions"
        records.mkdir()
        (records / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid()}))

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert s._usage_store.entries(self._ident())["2"].token_dead()
        assert net.mock_calls == []

    def test_drifted_session_identity_stays_quarantined(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        self._seed_session(s, self._cred("foreign", 7200), email="other@example.com")

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert net.mock_calls == []

    def test_stale_profile_stays_quarantined(self, temp_home: Path, monkeypatch):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
        from claude_swap.session import mark_session_stale

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        session_dir = self._seed_session(s, self._cred("new", 7200))
        mark_session_stale(session_dir)

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert net.mock_calls == []

    def test_unfingerprinted_strike_does_not_adopt_or_unquarantine(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        s._usage_store.clear_dead_token(["2"], self._ident(), claims={})
        claims = s._usage_store.reserve(["2"], self._ident(), respect_plans=False)
        s._usage_store.record(
            {"2": FetchRecord(error="invalid_grant", struck_fp=None)},
            self._ident(),
            claims,
        )
        after_backoff = s._usage_store.clock() + 600
        s._usage_store.clock = lambda: after_backoff
        self._seed_session(s, self._cred("new", 7200))

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert net.mock_calls == []

    @pytest.mark.parametrize("fetch_arg", [set(), {"1"}], ids=["empty-fetch", "other-slot"])
    def test_unrequested_pass_does_not_adopt_or_rewrite_backup(
        self, temp_home: Path, monkeypatch, fetch_arg: set[str]
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        self._seed_session(s, self._cred("new", 7200))

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch=fetch_arg)
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert s._usage_store.entries(self._ident())["2"].token_dead()
        if not fetch_arg:
            assert net.mock_calls == []

    def test_active_slot_quarantined_session_not_adopted(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        seq = s._get_sequence_data()
        seq["activeAccountNumber"] = 2
        s._write_json(s.sequence_file, seq)
        (temp_home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {
                "emailAddress": self.EMAIL,
                "accountUuid": self.UUID,
                "organizationUuid": self.ORG,
            }
        }))
        s._write_credentials(old)
        self._seed_session(s, self._cred("new", 7200))

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert net.mock_calls == []

    def test_another_collectors_lease_defers_session_adoption(
        self, temp_home: Path, monkeypatch
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        # Simulate another collector holding a live claim while the slot recovers.
        held_claim = s._usage_store.reserve(
            ["2"], self._ident(), respect_plans=False, struck_ok={"2"}
        )
        assert "2" in held_claim
        self._seed_session(s, self._cred("new", 7200))

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert s._usage_store.entries(self._ident())["2"].token_dead()
        assert net.mock_calls == []

    def test_the_look_for_a_renewed_login_is_reused_between_passes(
        self, temp_home: Path, monkeypatch
    ):
        """The scan asks on every pass whether a renewed login waits in the
        profile, and looking reads the Keychain on macOS. One look serves
        every pass inside the recheck window, and the next one after it."""
        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        monkeypatch.setattr("claude_swap.switcher._SESSION_LOGIN_RECHECK_S", 60.0)
        self._seed_session(s, old)  # a profile with nothing newer in it
        looks = self._count_looks(s, monkeypatch)

        for _ in range(3):
            s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert looks == ["2"]

        checked_at, found = s._session_login_checks[("2", self.EMAIL)]
        assert found is False
        s._session_login_checks[("2", self.EMAIL)] = (checked_at - 61.0, found)
        s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert looks == ["2", "2"]
        assert net.mock_calls == []

    def test_a_renewed_login_found_once_is_saved_without_a_second_look(
        self, temp_home: Path, monkeypatch
    ):
        """A slot nominated while another collector held its row stays
        nominated from the remembered answer. The worker that then wins the
        lease reads the profile itself, and its attempt ends the reuse."""
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        monkeypatch.setattr("claude_swap.switcher._SESSION_LOGIN_RECHECK_S", 60.0)
        held_claim = s._usage_store.reserve(
            ["2"], self._ident(), respect_plans=False, struck_ok={"2"}
        )
        new = self._cred("new", 7200)
        self._seed_session(s, new)
        looks = self._count_looks(s, monkeypatch)

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._session_login_checks[("2", self.EMAIL)][1] is True
        # The other collector finishes and gives the row back.
        s._usage_store.record(
            {"2": FetchRecord(sentinel=USAGE_RELOGIN_REQUIRED)},
            self._ident(),
            held_claim,
        )

        healed = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert healed["2"].sentinel is None
        assert s._read_account_credentials("2", self.EMAIL) == new
        assert looks == ["2"]
        assert ("2", self.EMAIL) not in s._session_login_checks

    @pytest.mark.parametrize(
        "payload",
        [
            {"expiresAt": int((time.time() + 7200) * 1000)},
            {"accessToken": "at-only", "expiresAt": int((time.time() + 7200) * 1000)},
            {"refreshToken": "rt-only", "expiresAt": int((time.time() + 7200) * 1000)},
        ],
        ids=["expiry-only", "missing-refresh-token", "missing-access-token"],
    )
    def test_tokenless_or_partial_profile_stays_quarantined(
        self, temp_home: Path, monkeypatch, payload: dict
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        self._seed_session(s, json.dumps({"claudeAiOauth": payload}))

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert s._usage_store.entries(self._ident())["2"].token_dead()
        assert net.mock_calls == []

    @pytest.mark.parametrize("bad_kind", ["tokenless", "struck"])
    def test_under_lock_reread_rejects_tokenless_or_struck_profile(
        self, temp_home: Path, monkeypatch, bad_kind: str
    ):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        old = self._cred("old", -3600)
        s, net = self._quarantined_idle_slot(temp_home, monkeypatch, old)
        session_dir = self._seed_session(s, self._cred("new", 7200))

        orig_locked = s._adopt_session_credential_locked

        def swap_before_lock(account_num, email, org_uuid, **kwargs):
            if bad_kind == "tokenless":
                (session_dir / ".credentials.json").write_text(
                    json.dumps({"claudeAiOauth": {"expiresAt": int((time.time() + 7200) * 1000)}})
                )
            else:
                struck_again = json.loads(old)
                struck_again["claudeAiOauth"]["expiresAt"] = int((time.time() + 7200) * 1000)
                (session_dir / ".credentials.json").write_text(json.dumps(struck_again))
            return orig_locked(account_num, email, org_uuid, **kwargs)

        monkeypatch.setattr(s, "_adopt_session_credential_locked", swap_before_lock)

        entries = s._collect_usage_entries(s._build_accounts_info(), fetch={"2"})
        assert entries["2"].sentinel == USAGE_RELOGIN_REQUIRED
        assert s._read_account_credentials("2", self.EMAIL) == old
        assert s._usage_store.entries(self._ident())["2"].token_dead()
        net.usage.assert_not_called()
        net.refresh.assert_not_called()


class TestStoredConfigNamesItsOwnSlot:
    """A slot's stored config names the slot's own account.

    The live ``~/.claude.json`` is stored as a slot's config, and a program
    other than cswap can rewrite its ``oauthAccount`` to another account.
    Nothing rewrites a stored config afterwards.
    """

    OWN = {
        "emailAddress": "one@example.com",
        "accountUuid": "uuid-1",
        "organizationUuid": "org-1",
        "organizationName": "Org One",
        "organizationRole": "admin",
        "displayName": "Person One",
    }
    OTHER = {
        "emailAddress": "two@example.com",
        "accountUuid": "uuid-2",
        "organizationUuid": "org-2",
    }
    # What the roster row alone says about slot 1.
    OWN_FROM_ROSTER = {
        "emailAddress": "one@example.com",
        "accountUuid": "uuid-1",
        "organizationUuid": "org-1",
        "organizationName": "Org One",
    }

    def _switcher(self, temp_home: Path, live_identity: dict):
        """Slot 1's login is live; ``~/.claude.json`` names ``live_identity``."""
        switcher = ClaudeAccountSwitcher()
        switcher.platform = Platform.LINUX
        switcher._setup_directories()
        accounts = {}
        for num, identity in (("1", self.OWN), ("2", self.OTHER)):
            email = identity["emailAddress"]
            accounts[num] = {
                "email": email,
                "uuid": identity["accountUuid"],
                "organizationUuid": identity["organizationUuid"],
                "organizationName": identity.get("organizationName", ""),
                "added": "2024-01-01T00:00:00Z",
            }
            creds = json.dumps({"claudeAiOauth": {
                "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}",
            }})
            switcher._write_account_credentials(num, email, creds)
            switcher._write_account_config(
                num, email, json.dumps({"oauthAccount": identity})
            )
            if num == "1":
                get_credentials_path().write_text(creds)
        switcher._write_json(switcher.sequence_file, {
            "activeAccountNumber": 1,
            "lastUpdated": "",
            "sequence": [1, 2],
            "accounts": accounts,
        })
        switcher._get_claude_config_path().write_text(json.dumps(
            {"oauthAccount": live_identity, "projects": {"kept": 1}}
        ))
        return switcher

    @staticmethod
    def _switch(switcher):
        with patch.object(switcher, "list_accounts"), patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=None
        ):
            switcher.switch_to("2")

    def _stored_for_slot_1(self, switcher, live_identity: dict) -> dict:
        config = json.dumps({"oauthAccount": live_identity})
        return json.loads(switcher._config_naming_slot(
            config, "1", "one@example.com"
        ))["oauthAccount"]

    def test_switch_stores_the_outgoing_config_under_its_own_account(
        self, temp_home: Path
    ):
        switcher = self._switcher(temp_home, self.OTHER)

        self._switch(switcher)

        stored = json.loads(
            switcher._read_account_config("1", "one@example.com")
        )
        assert stored["oauthAccount"] == self.OWN
        assert stored["projects"] == {"kept": 1}
        assert switcher._get_sequence_data()["activeAccountNumber"] == 2

    def test_failed_switch_restores_the_live_config_as_it_was(
        self, temp_home: Path
    ):
        """Only the stored copy is corrected: a rollback puts back the bytes
        that were live."""
        switcher = self._switcher(temp_home, self.OTHER)
        config_path = switcher._get_claude_config_path()
        before = config_path.read_text()
        write_json = switcher._write_json

        def fail_the_roster_commit(path, data):
            if data.get("activeAccountNumber") == 2:
                raise OSError("disk full")
            write_json(path, data)

        with patch.object(
            switcher, "_write_json", side_effect=fail_the_roster_commit
        ), pytest.raises(ClaudeSwitchError):
            self._switch(switcher)

        assert config_path.read_text() == before

    def test_identity_already_the_slots_is_left_whole(self, temp_home: Path):
        switcher = self._switcher(temp_home, self.OWN)
        switcher._write_account_config(
            "1", "one@example.com",
            json.dumps({"oauthAccount": self.OWN_FROM_ROSTER}),
        )

        assert self._stored_for_slot_1(switcher, self.OWN) == self.OWN

    def test_same_address_in_another_organization_is_not_the_slots(
        self, temp_home: Path
    ):
        switcher = self._switcher(temp_home, self.OWN)
        elsewhere = dict(
            self.OWN, organizationUuid="org-9", accountUuid="uuid-9"
        )

        assert self._stored_for_slot_1(switcher, elsewhere) == self.OWN

    def test_switch_after_add_in_place_keeps_the_new_account_uuid(
        self, temp_home: Path
    ):
        """An add in place leaves the row's uuid as it was, so the address
        recreated in the same organization must still count as the slot's."""
        recreated = dict(
            self.OWN, accountUuid="uuid-9", displayName="Person Nine"
        )
        switcher = self._switcher(temp_home, recreated)
        profile = {
            "uuid": "uuid-9",
            "email": "one@example.com",
            "organizationUuid": "org-1",
        }
        with patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=profile
        ):
            switcher.add_account()

        self._switch(switcher)

        stored = json.loads(
            switcher._read_account_config("1", "one@example.com")
        )
        assert stored["oauthAccount"] == recreated

    def test_row_without_an_address_leaves_the_config_as_it_was(
        self, temp_home: Path
    ):
        switcher = self._switcher(temp_home, self.OWN)
        data = switcher._get_sequence_data()
        del data["accounts"]["1"]["email"]
        switcher._write_json(switcher.sequence_file, data)
        config = json.dumps({"oauthAccount": self.OTHER})

        assert switcher._config_naming_slot(
            config, "1", "one@example.com"
        ) == config

    @pytest.mark.parametrize(
        "backup",
        ["{torn", "null", "[]", json.dumps({"oauthAccount": OTHER})],
    )
    def test_unusable_stored_config_falls_back_to_the_roster(
        self, temp_home: Path, backup: str
    ):
        switcher = self._switcher(temp_home, self.OTHER)
        switcher._write_account_config("1", "one@example.com", backup)

        assert (
            self._stored_for_slot_1(switcher, self.OTHER)
            == self.OWN_FROM_ROSTER
        )

    def test_live_config_that_does_not_parse_is_stored_as_it_is(
        self, temp_home: Path
    ):
        switcher = self._switcher(temp_home, self.OWN)

        assert switcher._config_naming_slot(
            "{torn", "1", "one@example.com"
        ) == "{torn"


class TestSwitchSkipsRejectedLogins:
    """A rotation, and a first switch on a new machine, pass over a login
    already recorded as rejected. Nothing is asked of the API."""

    _setup = TestUsageAwareSwitch._setup
    _seed = TestUsageAwareSwitch._seed
    _make_live = TestUsageAwareSwitch._make_live

    def _two(self, temp_home: Path, slots: int = 2) -> ClaudeAccountSwitcher:
        s = self._setup(temp_home)
        for num, c in enumerate("abc"[:slots], 1):
            self._seed(s, num, f"{c}@example.com")
        self._make_live(temp_home, "a@example.com", 1)
        return s

    @staticmethod
    def _strike(s: ClaudeAccountSwitcher, num: str, email: str) -> None:
        s._usage_store.record(
            {num: FetchRecord(error="invalid_grant")}, {num: (email, "")}
        )

    @pytest.mark.parametrize("json_output", [True, False], ids=["json", "text"])
    def test_a_rotation_skips_a_struck_slot(
        self, temp_home: Path, capsys, json_output: bool
    ):
        s = self._two(temp_home, slots=3)
        self._strike(s, "2", "b@example.com")

        with patch.object(s, "list_accounts"), patch(
            "claude_swap.oauth.try_refresh_oauth_credentials"
        ) as refresh, patch(
            "claude_swap.oauth.fetch_oauth_profile", return_value=None
        ) as profile:
            result = s.switch(json_output=json_output)

        # The struck slot's tokens reach neither call.
        asked = str(refresh.call_args_list + profile.call_args_list)
        assert "sk-2" not in asked and "rt-2" not in asked
        assert s._get_sequence_data()["activeAccountNumber"] == 3
        said = (
            " ".join(result["warnings"]) if json_output else capsys.readouterr().out
        )
        assert "Account-2 (credential rejected by the API)" in said

    def test_with_no_recorded_rejection_no_credential_is_read(
        self, temp_home: Path
    ):
        """Slot 1 is the active one and slot 2 is idle. Both have a usage row."""
        s = self._two(temp_home)
        slots = {"1": "a@example.com", "2": "b@example.com"}
        for num, email in slots.items():
            s._usage_store.record(
                {num: FetchRecord(usage={})}, {num: (email, "")}
            )

        with patch.object(
            s, "_read_account_credentials_ex",
            wraps=s._read_account_credentials_ex,
        ) as backup, patch.object(
            s._store, "_read_active_credentials",
            wraps=s._store._read_active_credentials,
        ) as live:
            for num, email in slots.items():
                assert not s._slot_token_dead(num, email)

        assert (backup.call_count, live.call_count) == (0, 0)

    def test_a_fresh_machine_skips_a_struck_preferred_slot(self, temp_home: Path):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._strike(s, "1", "a@example.com")

        result = s.switch(json_output=True)

        assert result["to"]["number"] == 2
        assert result["warnings"] == [
            "Skipped Account-1 (credential rejected by the API)"
        ]

    def test_a_fresh_machine_with_only_struck_slots_asks_for_a_login(
        self, temp_home: Path
    ):
        """Not "re-enable one": nothing is disabled."""
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._strike(s, "1", "a@example.com")
        self._strike(s, "2", "b@example.com")

        with pytest.raises(ConfigError, match="Sign in to a slot again"):
            s.switch(json_output=True)


class TestLoginOnlyInTheCredentialsFile:
    """macOS: a refresh can land only in ``.credentials.json`` while the
    Keychain item keeps the spent pair, or has both tokens blanked."""

    _FUTURE = 9999999999000
    _E1, _E2 = "a@example.com", "b@example.com"
    _KEY = ("Claude Code-credentials", macos_keychain.keychain_account_name())

    @staticmethod
    def _login(rt, at, exp, signed_in=_FUTURE, uuid="uuid-1", ids=True, **siblings):
        body = {"accessToken": at, "refreshToken": rt, "expiresAt": exp,
                "refreshTokenExpiresAt": signed_in}
        if ids:
            body["accountUuid"] = uuid
        return json.dumps({"claudeAiOauth": body, **siblings})

    _PAST = 1_000_000_000_000
    _SPENT = ("rt-old", "sk-old", _PAST)
    _LIVE = ("rt-new", "sk-new", _FUTURE)
    _EMPTIED = ("", "", 0)
    _ME = {"uuid": "uuid-1", "email": _E1, "organizationUuid": None}
    _old = property(lambda self: self._login(*self._SPENT))
    _new = property(lambda self: self._login(*self._LIVE))
    _blank = property(lambda self: self._login(*self._EMPTIED))

    @pytest.fixture(autouse=True)
    def _machine(self, temp_home, block_real_keychain):
        self.home, self.kc = temp_home, block_real_keychain

    def _config(self, email, uuid):
        return json.dumps({"oauthAccount": {"emailAddress": email, "accountUuid": uuid}})

    def _world(self, *, item, file, backup, pin=None, platform=Platform.MACOS):
        """Two slots, slot 1 active. ``pin``: None, "standing", or "cleared"
        (a pin has run here and none stands)."""
        s = ClaudeAccountSwitcher()
        s.platform = platform
        s._setup_directories()
        at, emails = "2024-01-01T00:00:00Z", {"1": self._E1, "2": self._E2}
        s._write_json(s.sequence_file, {
            "activeAccountNumber": 1, "lastUpdated": at, "sequence": [1, 2],
            "accounts": {n: {"email": e, "uuid": f"uuid-{n}", "added": at}
                         for n, e in emails.items()},
        })
        (self.home / ".claude.json").write_text(self._config(self._E1, "uuid-1"))
        two = self._login("rt-two", "sk-two", self._FUTURE, uuid="uuid-2")
        for num, login in (("1", backup), ("2", two)):
            s._write_account_credentials(num, emails[num], login)
            config = self._config(emails[num], f"uuid-{num}")
            s._write_account_config(num, emails[num], config)
        self.kc.data[self._KEY] = item
        (self.home / ".claude" / ".credentials.json").write_bytes(
            file if isinstance(file, bytes) else file.encode()
        )
        if pin:
            memo = s.backup_dir / PIN_DIRNAME / PIN_IDENTITY_FILENAME
            memo.parent.mkdir()
            if pin == "standing":
                memo.write_text("{}")
        return s

    def _held(self):
        """The refresh token in the item Claude Code reads first."""
        return json.loads(self.kc.data[self._KEY])["claudeAiOauth"]["refreshToken"]

    def _stored(self, s):
        backup = s._read_account_credentials("1", self._E1)
        return json.loads(backup)["claudeAiOauth"]["refreshToken"]

    def _pass(self, s):
        """The active slot's fetch, as a collect pass makes it."""
        active = s._read_active_credentials()
        s._record_active_verdict(active)
        return s._fetch_active_usage("1", self._E1, active.value)

    @contextlib.contextmanager
    def _server(self, usage=None, during=None, profile=None):
        """The endpoints: usage accepts, the token endpoint records the POST."""
        def fetch(*args, **kwargs):
            if during is not None:
                during()
            return usage or oauth.UsageOutcome({"five_hour": {"pct": 10}})

        refused = oauth.RefreshOutcome(None, "invalid_grant")
        with patch("claude_swap.oauth.try_fetch_usage_for_account",
                   side_effect=fetch), \
             patch("claude_swap.oauth.fetch_oauth_profile",
                   return_value=profile), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=refused) as post:
            yield post

    @pytest.mark.parametrize("path", ["pass", "switch"])
    @pytest.mark.parametrize("backup", ["_old", "_new"])
    def test_claude_code_is_given_the_login_of_the_file(self, backup, path):
        item = self._login("", "", 0, mcpOAuth={"server": "live"})
        file = self._login(*self._LIVE, mcpOAuth={"server": "stale"})
        s = self._world(item=item, file=file, backup=getattr(self, backup))
        with self._server(profile=self._ME) as post:
            if path == "pass":
                s.usage_entries_by_account()
            else:
                s.switch_to("2", json_output=True)
                assert self._stored(s) == "rt-new"
                s.switch_to("1", json_output=True)
        assert self._held() == "rt-new"
        assert json.loads(self.kc.data[self._KEY])["mcpOAuth"] == {"server": "live"}
        post.assert_not_called()

    @pytest.mark.parametrize(("rt", "ends", "backup", "usage", "held"), [
        pytest.param("rt-new", _PAST, None, None, "rt-next", id="expired"),
        pytest.param("rt-new", _FUTURE, None,
                     oauth.UsageOutcome(None, error="http-401"), "rt-next",
                     id="refused"),
        pytest.param("rt-old", _PAST, "_new", None, "rt-new", id="expired-and-older"),
    ])
    def test_a_dead_login_of_the_file_is_renewed_or_restored(
        self, rt, ends, backup, usage, held
    ):
        file = self._login(rt, "sk-file", ends)
        s = self._world(item=self._blank, file=file,
                        backup=getattr(self, backup) if backup else file)
        with self._server(usage=usage) as post:
            post.return_value = oauth.RefreshOutcome(
                self._login("rt-next", "sk-next", self._FUTURE + 3_600_000), None
            )
            self._pass(s)
        assert post.call_count == (held == "rt-next")
        assert self._held() == self._stored(s) == held

    def test_an_older_item_of_the_same_sign_in_is_not_refreshed(self):
        # The two dates are within the jitter.
        file = self._login(*self._LIVE, signed_in=self._FUTURE - 3000)
        s = self._world(item=self._old, file=file, backup=self._old)
        assert s._read_active_credentials().item_behind == self._old
        with self._server() as post:
            entries = s.usage_entries_by_account()
        post.assert_not_called()
        assert entries["1"].last_good == {"five_hour": {"pct": 10}}

    @pytest.mark.parametrize(("item", "file"), [
        pytest.param(_SPENT, (*_LIVE, _FUTURE - 60_000), id="another-sign-in"),
        pytest.param((*_EMPTIED, None), ("rt-new", "sk-new", _PAST), id="expired"),
        pytest.param(_EMPTIED, ("rt-new", "sk-new", None), id="unknown-expiry"),
        pytest.param(_EMPTIED, ("", "sk-new", _FUTURE), id="file-without-a-pair"),
        pytest.param((*_SPENT, 0), (*_LIVE, 0), id="date-of-0"),
        pytest.param((*_SPENT, 10**9), (*_LIVE, 10**9), id="date-in-seconds"),
        pytest.param(("rt-old", "sk-old", _FUTURE), ("rt-new", "sk-new", _PAST),
                     id="older-file"),
        pytest.param('{"mcpOAuth": {}}', _LIVE, id="item-without-a-login-object"),
    ])
    def test_the_item_stays(self, item, file):
        item = item if isinstance(item, str) else self._login(*item)
        s = self._world(item=item, file=self._login(*file), backup=self._old)
        assert s._read_active_credentials() == ActiveCredentials(item, False)

    @pytest.mark.parametrize("file", [b'{"sk-torn', b"\xff", b"[]", None])
    def test_an_unreadable_file_keeps_the_item(self, caplog, file):
        s = self._world(item=self._blank, file=file or b"", backup=self._old)
        if file is None:
            (self.home / ".claude" / ".credentials.json").unlink()
        caplog.set_level(logging.DEBUG, logger="claude-swap")
        assert s._read_active_credentials().value == self._blank
        assert ("check .credentials.json" in caplog.text) == (file is not None)
        assert "sk-torn" not in caplog.text

    @pytest.mark.parametrize("path", ["switch", "pass", "add"])
    @pytest.mark.parametrize("ends", [_FUTURE - 3_600_000, 1_000_000_000_000])
    def test_a_later_backup_is_not_replaced_by_the_file(self, path, ends):
        file = self._login("rt-old", "sk-old", ends)
        s = self._world(item=self._blank, file=file, backup=self._new)
        with self._server(profile=self._ME) as post:
            if path == "switch":
                s.switch_to("2", json_output=True)
            elif path == "add":
                with pytest.raises(ConfigError):
                    s.add_account()
            else:
                s.usage_entries_by_account()
        assert self._stored(s) == "rt-new"
        assert not any("rt-old" in str(call) for call in post.call_args_list)

    @pytest.mark.parametrize(("pin", "path", "signed_in", "ends"), [
        (None, "pass", None, _FUTURE), ("standing", "pass", None, _FUTURE),
        ("cleared", "pass", None, _FUTURE),
        ("cleared", "add", _FUTURE, _PAST + 1),  # expired: stored with no lookup
    ])
    def test_another_accounts_file_does_not_stand_in_for_a_blank_item(
        self, pin, path, signed_in, ends
    ):
        item = self._login("", "", 0, signed_in=signed_in)
        two = self._login("rt-two", "sk-two", ends, uuid="uuid-2")
        s = self._world(item=item, file=two, backup=self._old, pin=pin)
        with self._server():  # the profile lookup gives no answer
            if path == "add":
                with contextlib.suppress(ConfigError):
                    s.add_account()
            else:
                s.usage_entries_by_account()
                assert self.kc.data[self._KEY] == item
                assert self._stored(s) == "rt-old"
                s.switch_to("2", json_output=True)
        assert self._stored(s) == "rt-old"

    @pytest.mark.parametrize("signed_in", [None, _FUTURE])
    def test_add_does_not_take_the_file_beside_a_blank_item(self, signed_in):
        item = self._login("", "", 0, signed_in=signed_in)
        s = self._world(item=item, file=self._new, backup=self._old)
        with self._server(profile=self._ME), pytest.raises(ConfigError):
            s.add_account()
        assert self._stored(s) == "rt-old"

    @pytest.mark.parametrize(("pin", "signed_in", "login", "stored", "served"), [
        (None, None, ("rt-file", "sk", _FUTURE), "_old", True),
        (None, None, ("rt-file", "sk", _FUTURE - 3_600_000), "_new", False),
        # Once a pin has run the ids prove nothing: only the token does.
        ("standing", None, ("rt-old", "sk", _FUTURE, _FUTURE, "uuid-2"), "_old", True),
        ("standing", None, ("rt-file", "sk", _FUTURE), "_old", False),
        ("standing", None, ("rt-file", "sk", _FUTURE - 3_600_000), "_new", False),
        ("cleared", None, ("rt-file", "sk", _FUTURE), "_old", False),
        # A dated pair is one sign-in, pin or not.
        ("standing", _FUTURE, ("rt-file", "sk", _FUTURE), "_old", True),
        ("unreadable", None, ("rt-file", "sk", _FUTURE), "_new", False),
    ])
    def test_the_roster_judges_a_blank_item(
        self, pin, signed_in, login, stored, served
    ):
        item = self._login("", "", 0, signed_in=signed_in)
        file = self._login(*login)
        s = self._world(item=item, file=file, backup=getattr(self, stored),
                        pin=None if pin == "unreadable" else pin)
        if pin == "unreadable":
            s._read_account_credentials_ex = MagicMock(return_value=("", True))
        read = s._store._read_active_credentials
        with patch.object(s._store, "_read_active_credentials", wraps=read) as reads:
            active = s._read_active_credentials()
        assert reads.call_count == 1
        assert active.value == (file if served else item)

    def test_a_custom_profile_is_written_and_the_default_item_is_not(
        self, monkeypatch
    ):
        s = self._world(item=self._blank, file=self._new, backup=self._new)
        profile = self.home / ".claude"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
        (profile / ".claude.json").write_text(self._config(self._E1, "uuid-1"))
        own = (keychain_service_name(str(profile)), self._KEY[1])
        self.kc.data[own] = self._blank
        with self._server():
            self._pass(s)
        assert own not in self.kc.data  # the profile's write goes to its file
        assert self.kc.data[self._KEY] == self._blank

    @pytest.mark.parametrize("case", [
        "usage-refused", "backup-of-another-lineage", "file-moved",
        "another-account",
    ])
    def test_the_item_is_not_written(self, case):
        login = self._login(*self._LIVE, ids=False)
        s = self._world(
            item=self._blank, file=login,
            backup=self._old if case == "backup-of-another-lineage" else login,
        )
        usage = during = None
        if case == "usage-refused":
            usage = oauth.UsageOutcome(None, error="http-500")
        elif case == "file-moved":
            moved = self._login("rt-new", "sk-moved", self._FUTURE, ids=False)
            path = self.home / ".claude" / ".credentials.json"
            during = lambda: path.write_text(moved)
        elif case == "another-account":
            # Slot 2's stored login is older, so the read alone takes the file.
            s._write_account_credentials("2", self._E2, self._old)
            during = lambda: (self.home / ".claude.json").write_text(
                self._config(self._E2, "uuid-2")
            )
        name = "claude_swap.switcher.claude_config_lock"
        with self._server(usage=usage, during=during), \
             patch(name, wraps=claude_config_lock) as lock:
            self._pass(s)
        assert self.kc.data[self._KEY] == self._blank
        if case == "backup-of-another-lineage":
            lock.assert_not_called()

    def test_one_write_that_worked_is_made_for_a_login(self):
        s = self._world(item=self._blank, file=self._new, backup=self._new)
        failures = [KeychainError("locked")]
        # `cswap run` reads the item Claude Code reads, not the file's login.
        assert SessionManager(s)._default_login_signed_out()

        def write(service, account, password):
            if (service, account) == self._KEY and failures:
                raise failures.pop()
            self.kc.set_password(service, account, password)

        with self._server(), patch(
            "claude_swap.macos_keychain.set_password", side_effect=write
        ):
            record = self._pass(s)
            assert self.kc.data.get(self._KEY) == self._blank
            self._pass(s)  # tried again after the failure
            assert self._held() == "rt-new"
            self.kc.data[self._KEY] = self._blank
            (self.home / ".claude" / ".credentials.json").write_text(self._new)
            self._pass(s)
        assert record.usage == {"five_hour": {"pct": 10}}
        assert self.kc.data[self._KEY] == self._blank  # not rewritten

    def test_a_rotated_login_older_than_the_stored_one_is_not_stored(self):
        file = self._login("rt-old", "sk-old", self._FUTURE - 3_600_000)
        s = self._world(item=self._blank, file=file, backup=self._new)

        def saves_mcp():
            # Claude Code saves another key of the item, the request still out.
            if self._held() == "":
                self.kc.data[self._KEY] = self._login("", "", 0, mcpOAuth={"a": 1})

        with self._server(profile=self._ME):
            self._pass(s)  # accepted, so its lineage has a verdict
        refused = oauth.UsageOutcome(None, error="http-401")
        with self._server(usage=refused, during=saves_mcp) as post:
            self._pass(s)
            post.assert_not_called()
            assert self._stored(s) == "rt-new"
            post.return_value = oauth.RefreshOutcome(
                self._login("rt-next", "sk-next", self._FUTURE + 1), None
            )
            self._pass(s)
        assert "rt-new" in post.call_args.args[0]
        assert self._held() == self._stored(s) == "rt-next"

    def test_a_login_the_file_gets_during_a_renewal_stays(self):
        path = self.home / ".claude" / ".credentials.json"
        s = self._world(item=self._old, file=self._old, backup=self._old)

        def lands(*args, **kwargs):
            path.write_text(self._new)
            return oauth.RefreshOutcome(
                self._login("rt-next", "sk-next", self._FUTURE + 1), None
            )

        with self._server() as post:
            post.side_effect = lands
            self._pass(s)
        post.assert_called_once()
        assert path.read_text() == self._new

    # A live write replaces or deletes both stores, and a read serves one.

    def _places(self, s, rt):
        """Where refresh token ``rt`` is kept: slot numbers, then "stash" once
        per entry holding it."""
        needle = f'"{rt}"'
        return [
            num for num, email in (("1", self._E1), ("2", self._E2))
            if needle in s._read_account_credentials(num, email)
        ] + [
            "stash" for entry in s._store._list_unclaimed_credentials()
            if needle in s._store._read_unclaimed_credential(entry)[0]
        ]

    def _live_write(self, s, path, renewed_ends=_FUTURE):
        """A switch, a forced one, or a renewal of slot 1."""
        with self._server() as post:
            post.return_value = oauth.RefreshOutcome(
                self._login("rt-next", "sk-next", renewed_ends), None
            )
            if path == "renewal":
                self._pass(s)
                return None
            return s.switch_to("2", json_output=True, force=path == "force")

    def _unserved(self, *, path="switch", uuid="uuid-9", newer=True, **world):
        """Slot 1's login in the item; one of another sign-in, ending later, in
        the file alone, which no read serves. ``newer``: the file's sign-in is
        the later of the two."""
        ends = self._PAST if path == "renewal" else self._FUTURE - 3_600_000
        item = self._login("rt-old", "sk-old", ends)
        day = 86_400_000 if newer else -86_400_000
        file = self._login("rt-file", "sk-file", self._FUTURE + 1,
                           signed_in=self._FUTURE + day, uuid=uuid)
        return self._world(item=item, file=file, backup=item, **world)

    @pytest.mark.parametrize("path", ["switch", "force", "renewal"])
    @pytest.mark.parametrize("uuid", ["uuid-1", "uuid-2", "uuid-9"])
    def test_a_login_the_file_alone_holds_is_kept(self, uuid, path):
        s = self._unserved(path=path, uuid=uuid)
        self._live_write(s, path)
        slot = {"uuid-1": ["1"], "uuid-2": ["2"], "uuid-9": []}[uuid]
        assert self._places(s, "rt-file") == slot + ["stash"]
        if slot:
            was = "rt-next" if path == "renewal" else "rt-old"
            own = "rt-two" if uuid == "uuid-2" else was
            assert "replaced-stored-login" in [
                row.get("reason")
                for entry, row in s._store._list_unclaimed_credentials().items()
                if own in s._store._read_unclaimed_credential(entry)[0]
            ]
        if uuid == "uuid-2" and path != "renewal":
            assert self._held() == "rt-file"  # the target's newer login goes live

    @pytest.mark.parametrize("path", ["switch", "force", "renewal"])
    @pytest.mark.parametrize("uuid", ["uuid-1", "uuid-2"])
    def test_a_login_of_an_earlier_sign_in_does_not_take_the_slot(self, uuid, path):
        s = self._unserved(path=path, uuid=uuid, newer=False)
        self._live_write(s, path)
        assert self._places(s, "rt-file") == ["stash"]
        assert self._held() == ("rt-next" if path == "renewal" else "rt-two")

    def test_a_slot_without_a_login_takes_the_one_of_the_file(self):
        s = self._unserved(uuid="uuid-2")
        s._write_account_credentials("2", self._E2, self._blank)
        self._live_write(s, "switch")
        assert self._places(s, "rt-file") == ["2", "stash"]
        assert self._held() == "rt-file"

    def test_a_slot_whose_read_failed_keeps_its_login(self):
        s = self._unserved(uuid="uuid-2")
        real, failed = s._read_account_credentials_ex, [("", True)]
        with patch.object(
            s, "_read_account_credentials_ex",
            side_effect=lambda *a: failed.pop() if failed else real(*a),
        ):
            s._keep_unserved_login("1")
        assert self._places(s, "rt-file") == ["stash"]

    @pytest.mark.parametrize("live_fails", [False, True])
    @pytest.mark.parametrize(("renewed_ends", "slot"), [
        pytest.param(_FUTURE + 3_600_000, [], id="file-ends-first"),
        pytest.param(_FUTURE, ["1"], id="file-ends-last"),
    ])
    def test_a_renewal_keeps_its_successor(self, renewed_ends, slot, live_fails):
        s = self._unserved(path="renewal", uuid="uuid-1")
        failing = patch.object(s, "_write_credentials",
                               side_effect=OSError("disk full"))
        with failing if live_fails else contextlib.nullcontext():
            self._live_write(s, "renewal", renewed_ends)
        assert self._places(s, "rt-file") == slot + ["stash"]
        assert self._places(s, "rt-next") == (["stash"] if slot else ["1"])
        assert self._held() == ("rt-old" if live_fails else "rt-next")

    @pytest.mark.parametrize(("uuid", "slot"), [("uuid-2", ["2"]), ("uuid-9", [])])
    def test_an_undated_login_beside_a_blank_item_is_kept(self, uuid, slot):
        item = self._login("", "", 0, signed_in=None)
        file = self._login("rt-file", "sk-file", self._FUTURE + 1,
                           signed_in=None, uuid=uuid)
        s = self._world(item=item, file=file, backup=self._old)
        self._live_write(s, "switch")
        assert self._places(s, "rt-file") == slot + ["stash"]

    @pytest.mark.parametrize("cleared", [True, False])
    def test_the_item_passed_over_after_a_failed_write_is_kept(self, cleared):
        mine = self._login("rt-old", "sk-old", self._FUTURE - 3_600_000)
        s = self._world(item=mine, file=mine, backup=mine)
        delete = self.kc.delete_password if cleared else KeychainError("locked")
        with patch("claude_swap.macos_keychain.set_password",
                   side_effect=KeychainError("locked")), \
             patch("claude_swap.macos_keychain.delete_password",
                   side_effect=delete):
            s._write_credentials(mine)
        # Claude Code renews into the item, which this process now passes over.
        self.kc.data[self._KEY] = self._new
        self._live_write(s, "switch")
        assert self._places(s, "rt-new") == ["1", "stash"]

    @pytest.mark.parametrize("signed_in", [_FUTURE, None])
    @pytest.mark.parametrize("ids", [True, False])
    def test_the_login_of_an_earlier_write_is_not_set_aside(self, ids, signed_in):
        file = self._login("rt-old", "sk-old", self._FUTURE - 3_600_000,
                           signed_in=signed_in, ids=ids)
        new = self._login(*self._LIVE, signed_in=signed_in, ids=ids)
        s = self._world(item=new, file=file, backup=new)
        self._live_write(s, "switch")
        assert self._places(s, "rt-old") == []

    def test_one_login_is_set_aside_once(self):
        s = self._unserved()
        file = self.home / ".claude" / ".credentials.json"
        login = file.read_text()
        self._live_write(s, "switch")
        file.write_text(login)
        with self._server():
            s.switch_to("1", json_output=True)
        assert self._places(s, "rt-file") == ["stash"]

    def test_the_file_is_the_one_store_off_macos(self):
        file = self._login("rt-old", "sk-old", self._FUTURE)
        s = self._world(item=self._new, file=file, backup=file,
                        platform=Platform.LINUX)
        self._live_write(s, "switch")
        assert self._places(s, "rt-new") == []

    @pytest.mark.parametrize("force", [False, True])
    def test_a_failed_safety_copy_stops_a_switch_that_is_not_forced(self, force):
        s = self._unserved()
        file = self.home / ".claude" / ".credentials.json"
        before = self.kc.data[self._KEY], file.read_text()
        with patch.object(s._store, "_write_unclaimed_credential",
                          side_effect=OSError("disk full")):
            if force:
                assert self._live_write(s, "force")["warnings"]
                assert self._held() == "rt-two"
            else:
                with pytest.raises(OSError):
                    self._live_write(s, "switch")
                assert (self.kc.data[self._KEY], file.read_text()) == before

    def test_forcing_the_login_already_live_keeps_the_files(self):
        s = self._unserved()
        with self._server():
            s.switch_to("1", json_output=True, force=True)
        assert self._places(s, "rt-file") == ["stash"]

    @pytest.mark.parametrize(("backup_fails", "held"), [
        (False, "rt-old"), (True, "rt-next"),
    ])
    def test_a_renewal_without_a_safety_copy(self, backup_fails, held):
        """It leaves the live store alone, unless that is the only place left
        for the successor."""
        s = self._unserved(path="renewal")
        failing = patch.object(s._store, "_write_unclaimed_credential",
                               side_effect=OSError("disk full"))
        backup = patch.object(s, "_write_account_credentials",
                              side_effect=OSError("disk full"))
        with failing, backup if backup_fails else contextlib.nullcontext():
            self._live_write(s, "renewal")
        assert self._held() == held

    def test_a_keychain_that_cannot_be_read_does_not_stop_the_write(self):
        s = self._unserved()
        with patch("claude_swap.macos_keychain.get_password",
                   side_effect=KeychainError("locked")):
            s._keep_unserved_login("1")
        assert "stash" in self._places(s, "rt-file")

    def test_a_keychain_in_its_cooldown_is_not_asked(self):
        s = self._unserved()
        s._keychain_disabled_until = time.monotonic() + 60
        with patch("claude_swap.macos_keychain.get_password",
                   wraps=self.kc.get_password) as asked:
            s._keep_unserved_login("1")
        assert self._KEY not in [call.args for call in asked.call_args_list]
