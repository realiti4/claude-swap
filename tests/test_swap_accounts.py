"""Tests for `cswap swap` (ClaudeAccountSwitcher.swap_accounts)."""

import errno
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import macos_keychain, oauth
from claude_swap.credentials import CredentialStore
from claude_swap.exceptions import (
    AccountNotFoundError,
    ConfigError,
    CredentialError,
    LockError,
    SessionError,
    ValidationError,
)
from claude_swap.models import Platform
from claude_swap.session import keychain_service_name
from claude_swap.switcher import ClaudeAccountSwitcher


class TestSwapAccounts:
    """Test ClaudeAccountSwitcher.swap_accounts()."""

    def _write(self, switcher, data):
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, data)

    def test_swap_by_number(self, temp_home: Path, sample_sequence_data: dict):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_a, num_b = switcher.swap_accounts("1", "2")

        assert (num_a, num_b) == ("1", "2")
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "account2@example.com"
        assert data["accounts"]["2"]["email"] == "account1@example.com"

    def test_swap_moves_active_number_with_account(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        assert sample_sequence_data["activeAccountNumber"] == 1

        switcher.swap_accounts("1", "2")

        data = switcher._get_sequence_data()
        # account1 was active and now lives in slot 2
        assert data["activeAccountNumber"] == 2
        assert data["accounts"]["2"]["email"] == "account1@example.com"

    def test_swap_keeps_sequence_sorted(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Sequence stays sorted, so rotation and list order follow the new
        numbers — the accounts genuinely trade places in `cswap list`."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        switcher.swap_accounts("1", "2")

        data = switcher._get_sequence_data()
        assert data["sequence"] == [1, 2]

    def test_swap_by_email_and_alias(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        self._write(switcher, sample_sequence_data)

        num_a, num_b = switcher.swap_accounts("account1@example.com", "dev")

        assert (num_a, num_b) == ("1", "2")
        data = switcher._get_sequence_data()
        # The alias travels with its account into the new slot.
        assert data["accounts"]["1"].get("alias") == "dev"
        assert data["accounts"]["2"].get("alias") is None

    def test_swap_moves_credential_and_config_backups(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials("1", "account1@example.com", "creds-one")
        switcher._write_account_config("1", "account1@example.com", "config-one")
        switcher._write_account_credentials("2", "account2@example.com", "creds-two")
        switcher._write_account_config("2", "account2@example.com", "config-two")

        switcher.swap_accounts("1", "2")

        assert (
            switcher._read_account_credentials("2", "account1@example.com")
            == "creds-one"
        )
        assert (
            switcher._read_account_config("2", "account1@example.com") == "config-one"
        )
        assert (
            switcher._read_account_credentials("1", "account2@example.com")
            == "creds-two"
        )
        assert (
            switcher._read_account_config("1", "account2@example.com") == "config-two"
        )
        # Old keys are gone.
        assert switcher._read_account_credentials("1", "account1@example.com") == ""
        assert switcher._read_account_credentials("2", "account2@example.com") == ""

    def test_swap_with_one_slot_missing_backups(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A never-backed-up slot swaps cleanly and stays credential-less."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials("1", "account1@example.com", "creds-one")

        switcher.swap_accounts("1", "2")

        assert (
            switcher._read_account_credentials("2", "account1@example.com")
            == "creds-one"
        )
        assert switcher._read_account_credentials("1", "account2@example.com") == ""

    def test_swap_same_account_rejected(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(ValidationError):
            switcher.swap_accounts("1", "1")

    def test_swap_unknown_identifier_rejected(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(AccountNotFoundError):
            switcher.swap_accounts("1", "nosuch@example.com")

    def test_swap_same_email_accounts(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """Same email, different orgs: the backup keys fully overlap."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")
        switcher._write_account_credentials("2", email, "creds-personal")

        switcher.swap_accounts("1", "2")

        assert switcher._read_account_credentials("1", email) == "creds-personal"
        assert switcher._read_account_credentials("2", email) == "creds-org"
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["organizationUuid"] == "org-uuid-5678"
        # The durable staging copies are cleaned up after the commit.
        assert not list(switcher.credentials_dir.glob(".swap-staging-*"))

    def test_swap_same_email_partial_failure_rolls_back(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """A write failure mid-swap must not destroy an overlapping backup.

        With a shared email the destination key IS the other account's key,
        so without a rollback the second account's credential would exist
        nowhere but in memory after the first write.
        """
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")
        switcher._write_account_credentials("2", email, "creds-personal")

        real_write = ClaudeAccountSwitcher._write_account_credentials
        calls = {"n": 0}

        def failing_write(self, num, email, creds):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full (injected)")
            return real_write(self, num, email, creds)

        # Scoped context, not the fixture's shared `monkeypatch`: that
        # instance also carries the autouse colour/keychain/home scrubs, and
        # `.undo()` on it would unwind those too (H-1) — restoring whatever
        # FORCE_COLOR/NO_COLOR the developer's shell actually has exported
        # for the rest of this test.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                ClaudeAccountSwitcher, "_write_account_credentials", failing_write
            )
            with pytest.raises(OSError):
                switcher.swap_accounts("1", "2")

        # Both originals are back under their pre-swap keys, and the account
        # table was never renumbered.
        assert switcher._read_account_credentials("1", email) == "creds-org"
        assert switcher._read_account_credentials("2", email) == "creds-personal"
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["organizationUuid"] == "org-uuid-5678"
        assert data["activeAccountNumber"] == 1

    def test_swap_same_email_persistent_failure_keeps_staged_copy(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """When the restore writes fail too (persistent backend outage), the
        pre-swap material must survive on disk in the staged copies — not
        only in the dying process's memory."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")
        switcher._write_account_credentials("2", email, "creds-personal")

        real_write = ClaudeAccountSwitcher._write_account_credentials
        calls = {"n": 0}

        def failing_write(self, num, email, creds):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("disk full (injected, persistent)")
            return real_write(self, num, email, creds)

        # Scoped context: see H-1 comment above.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                ClaudeAccountSwitcher, "_write_account_credentials", failing_write
            )
            with pytest.raises(OSError):
                switcher.swap_accounts("1", "2")

        # Slot 1's stored copy was never touched; slot 2's store now holds
        # the wrong material (restore failed), but the staged copy has it.
        assert switcher._read_account_credentials("1", email) == "creds-org"
        staged = switcher.credentials_dir / ".swap-staging-creds-2.json"
        assert staged.read_text(encoding="utf-8") == "creds-personal"
        if sys.platform != "win32":
            assert staged.stat().st_mode & 0o777 == 0o600

    def test_swap_same_email_rollback_restores_empty_slot(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """Slot 2 was never backed up: after a failed swap, the shared key
        must read empty again — not keep account 1's credential under
        account 2's slot."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")

        def failing_write_json(self, path, data):
            raise OSError("disk full (injected)")

        # Scoped context: see H-1 comment above.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ClaudeAccountSwitcher, "_write_json", failing_write_json)
            with pytest.raises(OSError):
                switcher.swap_accounts("1", "2")

        assert switcher._read_account_credentials("1", email) == "creds-org"
        assert switcher._read_account_credentials("2", email) == ""
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["organizationUuid"] == "org-uuid-5678"
        # Clean rollback: no staged copies left behind either.
        assert not list(switcher.credentials_dir.glob(".swap-staging-*"))

    def _same_email_slots(self, switcher, data) -> str:
        """Two slots sharing one email, each with a marked session profile."""
        self._write(switcher, data)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")
        switcher._write_account_credentials("2", email, "creds-personal")
        for num in ("1", "2"):
            profile = switcher._session_dir(num, email)
            profile.mkdir(parents=True, exist_ok=True)
            (profile / "marker").write_text(f"SLOT-{num}-HISTORY")
        return email

    def _marker(self, switcher, num: str, email: str) -> str:
        return (switcher._session_dir(num, email) / "marker").read_text()

    def test_swap_aborted_in_staging_touches_neither_slot(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """An abort before anything is mutated must leave both slots alone.

        Staging is the last step that can fail with nothing yet written, so it
        runs outside the rollback's reach: no profile has moved and no key
        has been written, so there is nothing to reverse or restore, and
        both session profiles keep their credentials.
        """
        switcher = ClaudeAccountSwitcher()
        email = self._same_email_slots(switcher, sample_sequence_data_with_org)
        for num in ("1", "2"):
            (switcher._session_dir(num, email) / ".credentials.json").write_text("{}")

        # A leftover staging file is what makes staging refuse.
        (switcher.credentials_dir / ".swap-staging-creds-1.json").write_text("{}")

        with pytest.raises(ConfigError):
            switcher.swap_accounts("1", "2")

        assert self._marker(switcher, "1", email) == "SLOT-1-HISTORY"
        assert self._marker(switcher, "2", email) == "SLOT-2-HISTORY"
        for num in ("1", "2"):
            assert (
                switcher._session_dir(num, email) / ".credentials.json"
            ).exists(), f"slot {num}'s session credentials were invalidated"

    def test_write_json_publishes_only_after_chmod(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The mode goes on the temp's descriptor, making the rename the final
        commit — a mode failure must abort *without* publishing, otherwise
        callers would roll files back around already-committed metadata."""
        if sys.platform == "win32":
            pytest.skip("_write_json skips the mode call on Windows (no POSIX file modes)")
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        before = switcher.sequence_file.read_text(encoding="utf-8")

        def failing_fchmod(fd, mode):
            raise OSError("fchmod denied (injected)")

        # Scoped context: see H-1 comment above.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("claude_swap.fsutil.os.fchmod", failing_fchmod)
            with pytest.raises(OSError):
                switcher._write_json(switcher.sequence_file, {"x": 1})

        assert switcher.sequence_file.read_text(encoding="utf-8") == before

    def test_write_json_replaces_target_when_rename_cannot_overwrite(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """On Windows os.rename refuses an existing target and shutil.move
        falls back to copying into it in place, so readers can see a
        truncated file. The write must replace the target file instead."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        before_ino = switcher.sequence_file.stat().st_ino

        def windows_rename(src, dst, *args, **kwargs):
            raise FileExistsError(f"cannot rename onto existing {dst}")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("claude_swap.switcher.os.rename", windows_rename)
            switcher._write_json(switcher.sequence_file, {"x": 1})

        assert json.loads(switcher.sequence_file.read_text(encoding="utf-8")) == {"x": 1}
        assert switcher.sequence_file.stat().st_ino != before_ino
        assert not list(switcher.sequence_file.parent.glob("*.tmp"))

    def test_write_json_temp_file_is_private_from_creation(
        self, temp_home: Path
    ):
        """The temp file holds the whole payload (``~/.claude.json`` can carry
        ``primaryApiKey`` and MCP env secrets), so it has to be 0600 when it
        is created. With the mode call neutralised, the published file carries
        the mode the temp file was created with: a write-then-chmod writer
        shows up here as 0644 under the usual 022 umask."""
        if sys.platform == "win32":
            pytest.skip("POSIX file modes")
        switcher = ClaudeAccountSwitcher()
        target = temp_home / ".claude.json"

        old_umask = os.umask(0o022)
        try:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr("claude_swap.fsutil.os.fchmod", lambda *a, **k: None)
                switcher._write_json(target, {"primaryApiKey": "sk-test"})
        finally:
            os.umask(old_umask)

        assert target.stat().st_mode & 0o777 == 0o600
        assert not list(temp_home.glob(".claude.*.tmp"))

    def test_write_json_keeps_a_symlinked_config(self, temp_home: Path):
        """A dotfiles-managed ~/.claude.json is a symlink. The publish must
        land on its target and leave the link in place, as Claude Code's own
        writer does; renaming onto the link would detach it silently (#192)."""
        dotfiles = temp_home / "dotfiles"
        dotfiles.mkdir()
        tracked = dotfiles / "claude.json"
        tracked.write_text("{}", encoding="utf-8")
        link = temp_home / ".claude.json"
        link.unlink(missing_ok=True)
        link.symlink_to(tracked)

        ClaudeAccountSwitcher()._write_json(
            link, {"oauthAccount": {"emailAddress": "a@example.com"}}
        )

        assert link.is_symlink()
        written = json.loads(tracked.read_text(encoding="utf-8"))
        assert written["oauthAccount"]["emailAddress"] == "a@example.com"
        assert not list(dotfiles.glob("*.tmp"))
        assert not list(temp_home.glob("*.tmp"))

    def test_write_json_failed_publish_strands_nothing(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """A rename the destination refuses (a bind-mounted ~/.claude.json
        answers EBUSY) must leave the target as it was and no temp beside it:
        the temp holds the whole payload, credentials included."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        before = switcher.sequence_file.read_text(encoding="utf-8")

        def refuse(src, dst, **kwargs):
            raise OSError(errno.EBUSY, "Device or resource busy")

        monkeypatch.setattr("claude_swap.fsutil.replace_with_retry", refuse)
        with pytest.raises(OSError):
            switcher._write_json(switcher.sequence_file, {"x": 1})

        assert switcher.sequence_file.read_text(encoding="utf-8") == before
        assert not list(switcher.sequence_file.parent.glob("*.tmp"))

    def test_write_json_refuses_nan(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """``json.dumps`` would emit ``NaN``, which Claude Code's JSON.parse
        rejects — in ~/.claude.json that is a corrupted config. Refused at
        write time, file untouched, no temp."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        before = switcher.sequence_file.read_text(encoding="utf-8")

        with pytest.raises(ConfigError, match="invalid JSON"):
            switcher._write_json(switcher.sequence_file, {"x": float("nan")})

        assert switcher.sequence_file.read_text(encoding="utf-8") == before
        assert not list(switcher.sequence_file.parent.glob("*.tmp"))

    def test_swap_same_email_one_sided_clears_destination(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """Same email, only slot 1 backed up: after the swap, the unbacked
        account's new key must read empty — with fully overlapping keys the
        old key is never separately deleted, so it must be actively cleared,
        not skipped, or account 2 would serve account 1's credential."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")

        switcher.swap_accounts("1", "2")

        # Account 1 (backed) now lives in slot 2 with its credential;
        # account 2 (unbacked) now lives in slot 1 and must stay unbacked.
        assert switcher._read_account_credentials("2", email) == "creds-org"
        assert switcher._read_account_credentials("1", email) == ""
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["organizationUuid"] == "org-uuid-5678"

    def test_swap_clears_stale_destination_key(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Distinct emails, source unbacked: a stale file leaked under the
        destination key (e.g. by an earlier crash) must not be adopted."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        # Account 1 has no backup; plant a stale foreign file under the key
        # it will occupy after the swap: (slot 2, account1's email).
        switcher._write_account_credentials(
            "2", "account1@example.com", "stale-foreign"
        )

        switcher.swap_accounts("1", "2")

        assert switcher._read_account_credentials("2", "account1@example.com") == ""

    def test_swap_refuses_leftover_staging(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """Leftover staging from an interrupted swap may be the only copy of
        a credential: a retry must refuse loudly, never overwrite it."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")
        switcher._write_account_credentials("2", email, "creds-personal")
        leftover = switcher.credentials_dir / ".swap-staging-creds-1.json"
        leftover.write_text("only-surviving-copy", encoding="utf-8")

        with pytest.raises(ConfigError, match="interrupted swap"):
            switcher.swap_accounts("1", "2")

        # The leftover is untouched and nothing was swapped.
        assert leftover.read_text(encoding="utf-8") == "only-surviving-copy"
        assert switcher._read_account_credentials("1", email) == "creds-org"
        assert switcher._read_account_credentials("2", email) == "creds-personal"
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["organizationUuid"] == "org-uuid-5678"

    def test_swap_failed_required_clear_aborts_commit(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """Same-email one-sided swap where the required clear fails: the swap
        must abort pre-commit and roll back, instead of committing with
        account 1's credential still readable under the shared key."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")

        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path.name.startswith(".creds-1-"):
                raise OSError("permission denied (injected)")
            return real_unlink(path, *args, **kwargs)

        # Scoped context: see H-1 comment above.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Path, "unlink", failing_unlink)
            with pytest.raises(CredentialError, match="aborting before commit"):
                switcher.swap_accounts("1", "2")

        # Table unrenumbered, slot 1's credential intact, and the rollback
        # reverted the half-written copy under the shared key.
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["organizationUuid"] == "org-uuid-5678"
        assert switcher._read_account_credentials("1", email) == "creds-org"
        assert switcher._read_account_credentials("2", email) == ""

    def test_swap_same_email_clears_prev_generations(
        self, temp_home: Path, sample_sequence_data_with_org: dict
    ):
        """Writing through the overlapping keys retains the displaced
        account's credential as each key's .prev generation; after the commit
        those must be gone — recovery must never resurrect another account's
        token onto a slot."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data_with_org)
        email = "user@example.com"
        switcher._write_account_credentials("1", email, "creds-org")
        switcher._write_account_credentials("2", email, "creds-personal")

        switcher.swap_accounts("1", "2")

        assert not list(switcher.credentials_dir.glob("*.enc.prev"))

    def test_swap_holds_account_lock(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """The whole mutation runs under the same lock switch/persist take.
        Each slot's refresh lock is only tried, never held."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        entered: list[object] = []
        tried: list[object] = []

        class SpyLock:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                entered.append(self.path)
                return self

            def __exit__(self, *exc):
                return False

            def acquire(self, timeout=None):
                tried.append((self.path.name, timeout))
                return True

            def release(self):
                pass

        monkeypatch.setattr("claude_swap.switcher.FileLock", SpyLock)
        switcher.swap_accounts("1", "2")

        assert entered == [switcher.lock_file]
        assert tried == [(".consume-1.lock", 0), (".consume-2.lock", 0)]

    def test_swap_moves_session_profiles(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        session_a = switcher._session_dir("1", "account1@example.com")
        session_a.mkdir(parents=True)
        (session_a / "marker.txt").write_text("history-of-account-one")

        switcher.swap_accounts("1", "2")

        moved = switcher._session_dir("2", "account1@example.com")
        assert (moved / "marker.txt").read_text() == "history-of-account-one"
        assert not session_a.exists()


class TestSwapUnreadableSourceIsNotAbsent:
    """Same defect family as C1/C2/move: the plain reader's ``""`` means both
    "no backup" and "the backup exists but could not be read right now".

    The pre-swap read (:1063-1064) used the plain reader — a permission
    glitch on either slot's ``.enc`` read as "no backup", and the swap
    committed BOTH destination keys from that snapshot: the unreadable
    slot's live refresh token would be silently dropped and replaced with
    an empty credential at its new number. Fixed with
    ``_read_account_credentials_ex``, aborting BEFORE anything moves.
    """

    @pytest.fixture(autouse=True)
    def _file_mode(self, monkeypatch):
        """Force the FILE store: these cases read the file backend, and on
        macOS a usable Keychain takes the write instead -- no file to `chmod`,
        and the retained generation lands where `_prev_backup_path` cannot
        see it. Class-wide and autouse, so membership alone grants it.
        """
        monkeypatch.setattr(CredentialStore, "_use_keychain", lambda self: False)

    def _write(self, switcher, data):
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, data)

    @pytest.mark.skipif(
        sys.platform == "win32" or os.geteuid() == 0,
        reason="needs POSIX permission semantics (non-root)",
    )
    # THE MACOS ARM MAKES THE SHAPE REACHABLE ON THE UBUNTU JOB, which is
    # where it adds anything -- and the class fixture that forces the file
    # store is what makes it so. `_use_keychain` keys on the SWITCHER's
    # platform, not on the real OS, so this arm turns it True on Ubuntu too;
    # the `[None]` arm is already file-mode there and the fixture is inert,
    # but on this arm -- and on the whole macOS job -- the fixture is what
    # keeps the store on file so there is an `.enc` to chmod. Windows skips
    # this case entirely (the `skipif` above), and on macOS
    # `Platform.detect()` already answers MACOS, so the arm duplicates
    # `[None]` there.
    @pytest.mark.parametrize("as_platform", [None, Platform.MACOS])
    def test_unreadable_enc_aborts_the_swap_before_anything_changes(
        self, temp_home: Path, sample_sequence_data: dict, as_platform
    ):
        switcher = ClaudeAccountSwitcher()
        if as_platform is not None:
            switcher.platform = as_platform
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials("1", "account1@example.com", "rt-1")
        switcher._write_account_credentials("2", "account2@example.com", "rt-2")

        # CONTROL: both readable, the swap lands cleanly (instrument says YES).
        switcher.swap_accounts("1", "2")
        assert (
            switcher._read_account_credentials("2", "account1@example.com")
            == "rt-1"
        )
        assert (
            switcher._read_account_credentials("1", "account2@example.com")
            == "rt-2"
        )
        # Swap back to the original layout for the probe below.
        switcher.swap_accounts("1", "2")

        enc = switcher._backup_enc_path("2", "account2@example.com")
        enc.chmod(0o000)
        try:
            with pytest.raises(ConfigError, match="could not be read"):
                switcher.swap_accounts("1", "2")
        finally:
            if enc.exists():
                enc.chmod(0o600)

        # Nothing committed: both accounts intact under their original
        # numbers, account 2 still holding its readable credential.
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "account1@example.com"
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert (
            switcher._read_account_credentials("1", "account1@example.com")
            == "rt-1"
        )
        assert (
            switcher._read_account_credentials("2", "account2@example.com")
            == "rt-2"
        )

    def test_absent_source_still_swaps(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Control in the other direction: genuinely unbacked slots (no
        .enc at all) are not mistaken for unreadable and still swap."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_a, num_b = switcher.swap_accounts("1", "2")

        assert (num_a, num_b) == ("1", "2")
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "account2@example.com"
        assert data["accounts"]["2"]["email"] == "account1@example.com"


def test_staging_interrupted_mid_write_leaves_no_files(
    temp_home: Path, monkeypatch
):
    """A Ctrl-C while a staging copy is being written must remove what this
    call created: a leftover holds plaintext credentials and wedges the next
    same-email swap behind a "may be the only surviving copy" refusal. The
    interrupt lands inside ``os.fdopen``, before a file object owns the
    descriptor, so the production handler must close it as well (on Windows
    an open file cannot be unlinked) -- the injection deliberately does not."""
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    real_fdopen = os.fdopen
    real_close = os.close
    opened: list[int] = []
    closed: list[int] = []

    def fdopen_then_interrupt(fd, *args, **kwargs):
        opened.append(fd)
        if len(opened) == 2:  # first copy written in full, second just created
            raise KeyboardInterrupt
        return real_fdopen(fd, *args, **kwargs)

    def spying_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr("claude_swap.switcher.os.fdopen", fdopen_then_interrupt)
    monkeypatch.setattr("claude_swap.switcher.os.close", spying_close)
    with pytest.raises(KeyboardInterrupt):
        switcher._stage_overlap_material(
            {"1": ("creds-one", "config-one"), "2": ("creds-two", "")}
        )

    assert len(opened) == 2
    assert opened[1] in closed, "the descriptor fdopen never took over leaked"
    assert not list(switcher.credentials_dir.glob(".swap-staging-*"))


def test_staging_interrupted_after_fdopen_leaves_no_files(
    temp_home: Path, monkeypatch
):
    """The same interruption landing inside the write, once the file object
    owns the descriptor: the with block must have closed it before the
    discard runs (on Windows an open file cannot be unlinked)."""
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    real_fdopen = os.fdopen
    owned: list = []

    class InterruptingWriter:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()
            return False

        def write(self, text):
            raise KeyboardInterrupt

    def fdopen_interrupting_the_second(fd, *args, **kwargs):
        fh = real_fdopen(fd, *args, **kwargs)
        owned.append(fh)
        return InterruptingWriter(fh) if len(owned) == 2 else fh

    monkeypatch.setattr("claude_swap.switcher.os.fdopen", fdopen_interrupting_the_second)
    with pytest.raises(KeyboardInterrupt):
        switcher._stage_overlap_material(
            {"1": ("creds-one", "config-one"), "2": ("creds-two", "")}
        )

    assert len(owned) == 2
    assert all(fh.closed for fh in owned)
    assert not list(switcher.credentials_dir.glob(".swap-staging-*"))
class TestSwapSessionProfileKeychain:
    """A swapped session profile must not strand its keychain entry.

    On macOS the profile's credential lives in a keychain item whose service
    name is the hash of the profile DIR PATH
    (``session.keychain_service_name``), so ``os.replace`` on the dir leaves
    the item behind at the old name. Nothing in cswap ever names that service
    again -- ``purge`` enumerates the profile dirs that still exist -- so an
    entry missed here is permanent.
    """

    @pytest.fixture(autouse=True)
    def as_macos(self, monkeypatch):
        """Take the keychain arm of the session helpers on any host."""
        monkeypatch.setattr(
            Platform, "detect", classmethod(lambda cls: Platform.MACOS)
        )

    def _write(self, switcher, data):
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, data)

    def test_swap_deletes_both_old_paths_session_keychain_entries(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        account = macos_keychain.keychain_account_name()
        services = {}
        slots = (("1", "account1@example.com"), ("2", "account2@example.com"))
        for num, email in slots:
            old_dir = switcher._session_dir(num, email)
            old_dir.mkdir(parents=True)
            (old_dir / ".credentials.json").write_text("plaintext-seed")
            services[num] = keychain_service_name(old_dir)
            # The rotated generation claude wrote back into the profile: the
            # newest tokens this account ever had, and what is left exposed.
            macos_keychain.set_password(services[num], account, f"rotated-{num}")

        switcher.swap_accounts("1", "2")

        assert switcher._session_dir("2", "account1@example.com").exists()
        assert switcher._session_dir("1", "account2@example.com").exists()
        assert macos_keychain.get_password(services["1"], account) is None
        assert macos_keychain.get_password(services["2"], account) is None


def test_a_session_that_starts_before_the_cleanup_keeps_its_title_off_the_log(
    temp_home: Path, sample_sequence_data: dict, caplog
):
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    # Migrate now, so that the only roster write left is the swap's.
    switcher._get_sequence_data_migrated()
    records = switcher._session_dir("1", "account1@example.com") / "sessions"
    write_json = switcher._write_json

    def write_then_start(path, data):
        write_json(path, data)
        records.mkdir(parents=True, exist_ok=True)
        (records / f"{os.getpid()}.json").write_text(json.dumps(
            {"pid": os.getpid(), "name": "a private title", "cwd": "/a/private/dir"}
        ))

    with patch.object(switcher, "_write_json", write_then_start):
        switcher.swap_accounts("1", "2")

    (line,) = [
        r.getMessage() for r in caplog.records
        if r.getMessage().startswith("Stale backup left")
    ]
    assert "live session-mode Claude instance" in line
    assert "a private title" not in line
    assert "/a/private/dir" not in line


def _creds(token: str, expires_at: int) -> str:
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": token,
                "refreshToken": f"rt-{token}",
                "expiresAt": expires_at,
            }
        }
    )


class TestSwapAdoptsSessionCredentials:
    """``swap`` relocates both BACKUPS; each profile's rotated credential must
    get into its backup first.

    Same reasoning as the move counterpart: the profile's Keychain item cannot
    follow the relocation (its service name hashes the old path) and is
    deleted with the old slot key, so an unadopted rotation is lost and the
    destination is seeded from a consumed generation.
    """

    SLOTS = (("1", "account1@example.com"), ("2", "account2@example.com"))

    def _switcher(self, sample_sequence_data: dict) -> ClaudeAccountSwitcher:
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    def _seed(
        self,
        switcher: ClaudeAccountSwitcher,
        num: str,
        email: str,
        backup: str,
        profile: str,
        identity: str | None = None,
    ) -> Path:
        # The pure store write; see the move counterpart for why.
        switcher._store._write_account_credentials(num, email, backup)
        session_dir = switcher._session_dir(num, email)
        session_dir.mkdir(parents=True)
        (session_dir / ".credentials.json").write_text(profile)
        if identity is None:
            identity = json.dumps(
                {"oauthAccount": {"emailAddress": email, "organizationUuid": ""}}
            )
        (session_dir / ".claude.json").write_text(identity)
        return session_dir

    def test_swap_carries_both_profiles_newer_generations(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = self._switcher(sample_sequence_data)
        for num, email in self.SLOTS:
            self._seed(
                switcher, num, email,
                backup=_creds(f"stored-{num}", 1),
                profile=_creds(f"fresh-{num}", 9999999999999),
            )

        switcher.swap_accounts("1", "2")

        assert switcher.read_account_credentials(
            "2", "account1@example.com"
        ) == _creds("fresh-1", 9999999999999)
        assert switcher.read_account_credentials(
            "1", "account2@example.com"
        ) == _creds("fresh-2", 9999999999999)

    def test_swap_refuses_when_an_ahead_profile_cannot_be_adopted(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """One profile ahead with an unreadable identity: the swap refuses
        before anything moves, and the records and backups stay put."""
        switcher = self._switcher(sample_sequence_data)
        self._seed(
            switcher, "1", "account1@example.com",
            backup=_creds("stored-1", 1),
            profile=_creds("fresh-1", 9999999999999),
            identity="not json{{{",
        )
        self._seed(
            switcher, "2", "account2@example.com",
            backup=_creds("stored-2", 1),
            profile=_creds("fresh-2", 9999999999999),
        )

        with pytest.raises(SessionError, match="could not be adopted"):
            switcher.swap_accounts("1", "2")

        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "account1@example.com"
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert switcher.read_account_credentials(
            "1", "account1@example.com"
        ) == _creds("stored-1", 1)
        assert switcher._session_dir("1", "account1@example.com").exists()


class TestSwapKeepsARefreshedLoginWithItsAccount:
    """Same reasoning as the move counterpart, for both slots: a refreshed
    login is saved under the slot number its refresh started with, and
    ``swap`` changes both numbers."""

    SLOTS = {"1": "account1@example.com", "2": "account2@example.com"}

    def _switcher(self, sample_sequence_data: dict) -> ClaudeAccountSwitcher:
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        for num, email in self.SLOTS.items():
            switcher._store._write_account_credentials(
                num, email, _creds(f"stored-{num}", 1)
            )
        return switcher

    @pytest.mark.parametrize("refreshing", ["1", "2"])
    def test_swap_refuses_while_either_login_is_being_refreshed(
        self, temp_home: Path, sample_sequence_data: dict, refreshing: str
    ):
        """`cswap swap 1 2` in another terminal while a refresh of one of the
        two accounts waits for the server's reply."""
        switcher = self._switcher(sample_sequence_data)
        email = self.SLOTS[refreshing]
        fresh = _creds(f"fresh-{refreshing}", 9999999999999)
        refused: list[str] = []

        def reply_during_a_swap(credentials, **kwargs):
            try:
                switcher.swap_accounts("1", "2")
            except LockError as e:
                refused.append(str(e))
            return oauth.RefreshOutcome(fresh, None)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            side_effect=reply_during_a_swap,
        ):
            outcome = switcher.consume_backup_grant(
                refreshing, email, _creds(f"stored-{refreshing}", 1)
            )

        assert len(refused) == 1 and f"Account-{refreshing}" in refused[0]
        assert outcome.error is None
        assert switcher.read_account_credentials(refreshing, email) == fresh
        assert switcher.list_unclaimed_credentials() == {}
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == self.SLOTS["1"]
        assert data["accounts"]["2"]["email"] == self.SLOTS["2"]

    def test_swap_takes_along_a_refreshed_login_that_was_set_aside(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """An earlier refresh of account 1 got a new login and could not save
        it: slot 1 still stores the spent login, the new one waits for slot 1."""
        switcher = self._switcher(sample_sequence_data)
        stored, fresh = _creds("stored-1", 1), _creds("fresh-1", 9999999999999)
        switcher._store._write_unclaimed_credential(
            fresh,
            {
                "reason": "consume-gate-store-unreadable",
                "configSlot": "1",
                "consumedFp": oauth.credential_fingerprint(stored),
                "fingerprint": oauth.credential_fingerprint(fresh),
            },
        )

        switcher.swap_accounts("1", "2")

        assert switcher.read_account_credentials("2", self.SLOTS["1"]) == fresh
        assert switcher.read_account_credentials(
            "1", self.SLOTS["2"]
        ) == _creds("stored-2", 1)
        assert switcher.list_unclaimed_credentials() == {}
