"""Tests for `cswap move` (ClaudeAccountSwitcher.move_account)."""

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
from tests.conftest import _write_slot_backup


class TestMoveAccount:
    """Test ClaudeAccountSwitcher.move_account()."""

    def _write(self, switcher, data):
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, data)

    # -- relocation to an empty slot (what swap cannot do) ----------------

    def test_move_to_empty_slot_relocates(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("2", "5")

        assert (num_src, num_target, swapped) == ("2", "5", False)
        data = switcher._get_sequence_data()
        # Account 2 now lives in slot 5; its old slot is freed.
        assert data["accounts"]["5"]["email"] == "account2@example.com"
        assert "2" not in data["accounts"]
        assert data["accounts"]["1"]["email"] == "account1@example.com"

    def test_move_to_empty_slot_updates_rotation_sequence(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        switcher.move_account("2", "5")

        data = switcher._get_sequence_data()
        assert data["sequence"] == [1, 5]

    def test_move_keeps_sequence_sorted(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Renumbering slot 1 past slot 2 must not leave sequence unsorted —
        rotation and list order follow the numbers."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        switcher.move_account("1", "5")

        data = switcher._get_sequence_data()
        assert data["sequence"] == [2, 5]

    def test_move_holds_account_lock(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """The relocate path runs under the same lock switch/persist take.
        The slot's refresh lock is only tried, never held."""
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
        switcher.move_account("2", "5")

        assert entered == [switcher.lock_file]
        assert tried == [(".consume-2.lock", 0)]

    def test_relocate_rechecks_target(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """_relocate_locked refuses an occupied target as an invariant, even
        though move_account dispatches under the same lock."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(ValidationError, match="already occupied"):
            switcher._relocate_locked("1", "2")

    def test_move_occupied_path_takes_single_lock(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """Resolution, dispatch, and the delegated swap all run inside one
        lock acquisition (FileLock is non-reentrant)."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        entered: list[object] = []

        class SpyLock:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                entered.append(self.path)
                return self

            def __exit__(self, *exc):
                return False

            def acquire(self, timeout=None):
                return True

            def release(self):
                pass

        monkeypatch.setattr("claude_swap.switcher.FileLock", SpyLock)
        num_src, num_target, swapped = switcher.move_account("1", "2")

        assert (num_src, num_target, swapped) == ("1", "2", True)
        assert entered == [switcher.lock_file]

    def test_move_unbacked_account_clears_stale_target_key(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """An account with no stored backup must not adopt stale material
        leaked under its target key by an earlier crash."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        # Account 2 has no backup; plant a stale foreign file under the key
        # it will occupy after the move: (slot 5, account2's email).
        switcher._write_account_credentials(
            "5", "account2@example.com", "stale-foreign"
        )

        switcher.move_account("2", "5")

        assert switcher._read_account_credentials("5", "account2@example.com") == ""
        data = switcher._get_sequence_data()
        assert data["accounts"]["5"]["email"] == "account2@example.com"

    def test_move_invalidates_a_stray_profile_the_rename_could_not_displace(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """CRITICAL: the target key's session-profile rename is best-effort
        and is skipped outright when a profile already sits at the target
        (the guard `not dst_dir.exists()`) — a leftover from an earlier
        crash, never this account's own. The commit still writes this
        account's real backup material under the target key, so a stray
        profile left uninvalidated there would go on serving whatever
        account the leftover belonged to under the reuse check, passing as
        this move's own account.
        """
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials(
            "2", "account2@example.com", "account-2-creds"
        )
        # A stray profile already at the target key/email pair, unrelated to
        # this move — the rename below must skip it (guard), never adopt it.
        stray = switcher._session_dir("5", "account2@example.com")
        stray.mkdir(parents=True, exist_ok=True)
        (stray / ".credentials.json").write_text("stray-material", encoding="utf-8")

        switcher.move_account("2", "5")

        assert not (stray / ".credentials.json").exists(), (
            "DEFECT: the stray profile at the target key was never "
            "invalidated, so it keeps serving material that predates this "
            "move's own backup write"
        )

    def test_move_stray_at_target_does_not_strip_the_source_profiles_stale_flag(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """CRITICAL: a stray profile already at the target key makes the
        rename-guard skip the move outright — the source profile is left
        exactly where it was, still needing its own re-bootstrap. The
        carry-the-flag step must gate on the rename having actually
        LANDED, not on `dst_dir.exists()` (true here only because of the
        unrelated stray), or the source's own genuinely-stale profile loses
        its flag for no reason connected to it.

        A commit that then SUCCEEDS prunes slot 2 outright (by design: an
        unmoved profile "costs at most that slot's history"), which would
        mask the bug — the flag only matters, and only shows the loss, when
        the commit then FAILS and the source profile is left in place.
        """
        from unittest.mock import patch

        from claude_swap.session import mark_session_stale, stale_marker_for

        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials(
            "2", "account2@example.com", "account-2-creds"
        )
        src = switcher._session_dir("2", "account2@example.com")
        src.mkdir(parents=True, exist_ok=True)
        (src / ".credentials.json").write_text("live-profile", encoding="utf-8")
        assert mark_session_stale(src)

        stray = switcher._session_dir("5", "account2@example.com")
        stray.mkdir(parents=True, exist_ok=True)

        real_json = ClaudeAccountSwitcher._write_json
        calls = {"n": 0}

        def failing_json(self, path, data):
            if path == self.sequence_file and "5" in data.get("accounts", {}):
                calls["n"] += 1
                raise OSError("disk full (injected)")
            return real_json(self, path, data)

        with patch.object(ClaudeAccountSwitcher, "_write_json", failing_json):
            with pytest.raises(Exception):
                switcher.move_account("2", "5")

        assert calls["n"] >= 1, "premise: the targeted commit write must have failed"
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com", (
            "premise: the commit failed, so the account is still at slot 2"
        )
        assert src.exists(), "premise: the stray blocked the rename, so the " \
            "source profile never left slot 2"

        assert stale_marker_for(src).exists(), (
            "DEFECT: the source profile's own stale flag was stripped even "
            "though it never moved (a stray at the target blocked the "
            "rename, not this profile's own re-bootstrap having landed)"
        )

    def test_move_failed_commit_restores_the_profiles_stale_flag_with_it(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """CRITICAL: the stale marker is a SIBLING of the profile dir, not a
        child, so restoring the profile dir on a failed commit does not
        restore the marker with it — that must be done explicitly, or an
        abort strips a stale flag the base never touched.
        """
        from unittest.mock import patch

        from claude_swap.session import mark_session_stale, stale_marker_for

        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials(
            "2", "account2@example.com", "account-2-creds"
        )
        src = switcher._session_dir("2", "account2@example.com")
        src.mkdir(parents=True, exist_ok=True)
        (src / ".credentials.json").write_text("live-profile", encoding="utf-8")
        assert mark_session_stale(src)

        real_json = ClaudeAccountSwitcher._write_json
        calls = {"n": 0}

        def failing_json(self, path, data):
            # Scoped to the write that actually names the target slot: an
            # earlier internal write (e.g. a migration touch inside
            # `_get_sequence_data_migrated`) also hits `sequence_file`, and
            # failing THAT one aborts before the rename/carry even run,
            # which would pass this test for the wrong reason.
            if path == self.sequence_file and "5" in data.get("accounts", {}):
                calls["n"] += 1
                raise OSError("disk full (injected)")
            return real_json(self, path, data)

        with patch.object(ClaudeAccountSwitcher, "_write_json", failing_json):
            with pytest.raises(Exception):
                switcher.move_account("2", "5")

        # PREMISES: the failing write really was the one naming the target,
        # so the rename and the marker carry really did run first.
        assert calls["n"] >= 1, "premise: the targeted commit write must have failed"
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"

        dst = switcher._session_dir("5", "account2@example.com")
        assert stale_marker_for(src).exists(), (
            "DEFECT: the aborted move's rename-back restored the profile "
            "dir but left it without the stale flag it carried before the "
            "move started"
        )
        assert not stale_marker_for(dst).exists(), (
            "the flag was left orphaned at the target's marker path"
        )

    def test_move_failed_required_clear_aborts_commit(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A required clear of the target key is strict: if the stale material
        cannot actually be removed, the move must abort before committing
        metadata — never commit an account onto a key still serving foreign
        material."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials(
            "5", "account2@example.com", "stale-foreign"
        )

        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path.name.startswith(".creds-5-"):
                raise OSError("permission denied (injected)")
            return real_unlink(path, *args, **kwargs)

        # Scoped context, not the fixture's shared `monkeypatch`: that
        # instance also carries the autouse colour/keychain/home scrubs, and
        # `.undo()` on it would unwind those too (H-1) — restoring whatever
        # FORCE_COLOR/NO_COLOR the developer's shell actually has exported
        # for the rest of this test.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(Path, "unlink", failing_unlink)
            with pytest.raises(CredentialError, match="aborting before commit"):
                switcher.move_account("2", "5")

        # Metadata was never committed: the account is intact under its
        # original number and the stale key stays unreferenced.
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert "5" not in data["accounts"]

    def test_move_strict_clear_fails_closed_on_unreadable_dir(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """`Path.exists()` raises on an inaccessible directory. A whole-dir
        permission fault makes every read through it fail, including the
        SOURCE account's own backup read at the top of `_relocate_locked` —
        `_read_backup_or_abort` now catches that first and aborts before any
        deletion is attempted (a C2 fix: the ``.exists()`` OSError arm used
        to swallow into "absent" without marking the read failed, so this
        exact scenario used to fall through and only abort later, by luck,
        when the target's strict clear also hit the same unreadable dir —
        a gap through which the source's own live refresh token could have
        been silently treated as absent and dropped).

        The slot's refresh lock lives in the same directory and is tried
        before that read, so it is the first thing that cannot be opened,
        and the move stops there."""
        if sys.platform == "win32" or os.geteuid() == 0:
            pytest.skip("needs POSIX permission semantics (non-root)")
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials(
            "5", "account2@example.com", "stale-foreign"
        )

        switcher.credentials_dir.chmod(0o000)
        try:
            with pytest.raises(ConfigError, match="could not be opened"):
                switcher.move_account("2", "5")
        finally:
            switcher.credentials_dir.chmod(0o700)

        # Nothing committed; with permissions restored, the stale credential
        # is still present but remains unreferenced.
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert "5" not in data["accounts"]
        assert (
            switcher._read_account_credentials("5", "account2@example.com")
            == "stale-foreign"
        )

    def test_move_strict_clear_fails_closed_on_locked_keychain(
        self,
        temp_home: Path,
        sample_sequence_data: dict,
        block_real_keychain,
    ):
        """macOS with a locked Keychain: deletion raises and the normal
        verification read reports "" (unreadable == absent in the best-effort
        reader). The strict clear must fail closed — abort the move rather
        than commit with a stale Keychain item set to resurface on unlock.

        With the source-side ``_read_account_credentials_ex`` guard (same
        defect family, see ``TestMoveUnreadableSourceIsNotAbsent``), a
        globally locked Keychain is now caught even earlier — at account 2's
        OWN pre-move backup read, before the destination's strict clear is
        ever reached — and raises ``ConfigError`` instead. The invariant
        this test exists to pin (nothing committed, the stale item
        survives) is unchanged; only which guard catches it first is."""
        from claude_swap.credentials import SECURITY_SERVICE

        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher.platform = Platform.MACOS
        # Stale item under the key account 2 will occupy after the move.
        stale_key = (SECURITY_SERVICE, "account-5-account2@example.com")
        block_real_keychain.data[stale_key] = "stale-keychain"

        def locked(*args, **kwargs):
            raise macos_keychain.KeychainError("keychain locked (injected)")

        # Scoped context: see the comment on the sibling test above (H-1) —
        # `monkeypatch.undo()` on the fixture's shared instance would also
        # unwind the autouse colour scrub.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(macos_keychain, "get_password", locked)
            mp.setattr(macos_keychain, "delete_password", locked)
            with pytest.raises(ConfigError, match="could not be read"):
                switcher.move_account("2", "5")

        # Nothing committed; the stale item survived but stays unreferenced.
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert "5" not in data["accounts"]
        assert block_real_keychain.data[stale_key] == "stale-keychain"

    def test_move_metadata_failure_leaves_account_intact(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """The sequence.json write is the commit point: if it fails, the
        account must remain fully usable under its original number — the old
        keys are only cleared after the commit, and strays under the target
        key are cleaned up."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials("2", "account2@example.com", "creds-two")

        real_write_json = ClaudeAccountSwitcher._write_json

        def failing_write_json(self, path, data):
            if path == self.sequence_file:
                raise OSError("disk full (injected)")
            return real_write_json(self, path, data)

        # Scoped context: see H-1 comment above.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ClaudeAccountSwitcher, "_write_json", failing_write_json)
            with pytest.raises(OSError):
                switcher.move_account("2", "5")

        assert (
            switcher._read_account_credentials("2", "account2@example.com")
            == "creds-two"
        )
        assert switcher._read_account_credentials("5", "account2@example.com") == ""
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert "5" not in data["accounts"]

    def test_move_active_account_to_empty_slot_follows_active(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        assert sample_sequence_data["activeAccountNumber"] == 1

        switcher.move_account("1", "9")

        data = switcher._get_sequence_data()
        assert data["activeAccountNumber"] == 9
        assert data["accounts"]["9"]["email"] == "account1@example.com"

    def test_move_by_email_and_alias(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        sample_sequence_data["accounts"]["2"]["alias"] = "dev"
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("dev", "7")

        assert (num_src, num_target, swapped) == ("2", "7", False)
        data = switcher._get_sequence_data()
        # The alias travels with its account into the new slot.
        assert data["accounts"]["7"].get("alias") == "dev"
        assert "2" not in data["accounts"]

    def test_move_relocates_credential_and_config_backups(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials("2", "account2@example.com", "creds-two")
        switcher._write_account_config("2", "account2@example.com", "config-two")

        switcher.move_account("2", "5")

        assert (
            switcher._read_account_credentials("5", "account2@example.com")
            == "creds-two"
        )
        assert (
            switcher._read_account_config("5", "account2@example.com") == "config-two"
        )
        # Old slot key is gone.
        assert switcher._read_account_credentials("2", "account2@example.com") == ""
        assert switcher._read_account_config("2", "account2@example.com") == ""

    def test_bare_renumber_still_finds_the_backup(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A renumber that only rewrites ``sequence.json`` (no ``move``) leaves
        the backup keyed under the OLD slot number. The read for the roster's
        NEW number must still find it, converge a copy under the new number,
        and never delete the old one."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        _write_slot_backup(switcher, "2", "account2@example.com", "creds-two")

        data = switcher._get_sequence_data()
        data["accounts"]["5"] = data["accounts"].pop("2")
        switcher._write_json(switcher.sequence_file, data)

        assert (
            switcher._read_account_credentials("5", "account2@example.com")
            == "creds-two"
        )
        # Converged: a DIRECT read (no fallback) now finds slot 5's own
        # copy, on whichever backend this platform actually writes to...
        assert (
            switcher._store._read_account_credentials_direct(
                "5", "account2@example.com"
            )
            == "creds-two"
        )
        # ...and the old slot's item was never touched.
        assert (
            switcher._store._read_account_credentials_direct(
                "2", "account2@example.com"
            )
            == "creds-two"
        )

    def test_move_relocates_session_profile(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        session = switcher._session_dir("2", "account2@example.com")
        session.mkdir(parents=True)
        (session / "marker.txt").write_text("history-of-account-two")

        switcher.move_account("2", "5")

        moved = switcher._session_dir("5", "account2@example.com")
        assert (moved / "marker.txt").read_text() == "history-of-account-two"
        assert not session.exists()

    def test_move_to_empty_slot_with_missing_backups(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A never-backed-up slot relocates cleanly and stays credential-less."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        switcher.move_account("2", "5")

        data = switcher._get_sequence_data()
        assert data["accounts"]["5"]["email"] == "account2@example.com"
        assert switcher._read_account_credentials("5", "account2@example.com") == ""

    # -- occupied target behaves exactly like swap -----------------------

    def test_move_to_occupied_slot_swaps(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("1", "2")

        assert (num_src, num_target, swapped) == ("1", "2", True)
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account1@example.com"
        assert data["accounts"]["1"]["email"] == "account2@example.com"

    def test_move_is_general_form_of_swap(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """`move a <b's slot>` lands the same state as `swap a b`."""
        move_switcher = ClaudeAccountSwitcher()
        self._write(move_switcher, sample_sequence_data)
        move_switcher.move_account("1", "2")
        moved = move_switcher._get_sequence_data()["accounts"]

        swap_switcher = ClaudeAccountSwitcher()
        self._write(swap_switcher, sample_sequence_data)
        swap_switcher.swap_accounts("1", "2")
        swapped = swap_switcher._get_sequence_data()["accounts"]

        assert moved["1"]["email"] == swapped["1"]["email"]
        assert moved["2"]["email"] == swapped["2"]["email"]

    # -- no-op and validation --------------------------------------------

    def test_move_to_same_slot_is_noop(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("1", "1")

        assert (num_src, num_target, swapped) == ("1", "1", False)
        data = switcher._get_sequence_data()
        assert data["accounts"]["1"]["email"] == "account1@example.com"
        assert data["accounts"]["2"]["email"] == "account2@example.com"

    def test_move_normalizes_padded_target(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("2", "05")

        assert num_target == "5"
        data = switcher._get_sequence_data()
        assert data["accounts"]["5"]["email"] == "account2@example.com"

    @pytest.mark.parametrize("bad", ["abc", "0", "-1", "1.5", ""])
    def test_move_invalid_target_rejected(
        self, temp_home: Path, sample_sequence_data: dict, bad: str
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(ValidationError):
            switcher.move_account("1", bad)

    def test_move_unknown_account_rejected(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(AccountNotFoundError):
            switcher.move_account("nosuch@example.com", "5")

    def test_move_target_above_cap_rejected(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """`add` numbers from the max slot, so a huge target is refused."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        with pytest.raises(ValidationError, match="out of range"):
            switcher.move_account("1", "100")

    def test_move_cap_stretches_to_existing_max_slot(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A table that already grew past 99 keeps its full range usable."""
        switcher = ClaudeAccountSwitcher()
        sample_sequence_data["accounts"]["150"] = {
            "email": "account150@example.com",
            "uuid": "uuid-150",
            "added": "2024-01-03T00:00:00Z",
        }
        sample_sequence_data["sequence"].append(150)
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("1", "120")

        assert (num_src, num_target, swapped) == ("1", "120", False)
        data = switcher._get_sequence_data()
        assert data["accounts"]["120"]["email"] == "account1@example.com"

        with pytest.raises(ValidationError, match="out of range"):
            switcher.move_account("2", "151")


class TestMoveUnreadableSourceIsNotAbsent:
    """Same defect family as C1/C2: the plain reader's ``""`` means both
    "no backup" and "the backup exists but could not be read right now".

    The pre-move read (:1495) used the plain reader — a locked Keychain or
    a permission glitch on the ``.enc`` read as "account 2 has no backup",
    and the move committed a slot key holding NOTHING while the source's
    live refresh token sat unread. Fixed with ``_read_account_credentials_ex``,
    aborting BEFORE anything moves (mirroring the strict-clear guards this
    same file already tests for the destination side).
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
    def test_unreadable_enc_aborts_the_move_before_anything_changes(
        self, temp_home: Path, sample_sequence_data: dict, as_platform
    ):
        switcher = ClaudeAccountSwitcher()
        if as_platform is not None:
            switcher.platform = as_platform
        self._write(switcher, sample_sequence_data)
        switcher._write_account_credentials("2", "account2@example.com", "live-rt")
        switcher._write_account_credentials("1", "account1@example.com", "rt-1")

        # CONTROL: a readable source moves cleanly (instrument says YES).
        num_src, num_target, swapped = switcher.move_account("1", "5")
        assert (num_src, num_target, swapped) == ("1", "5", False)
        assert (
            switcher._read_account_credentials("5", "account1@example.com")
            == "rt-1"
        )

        enc = switcher._backup_enc_path("2", "account2@example.com")
        enc.chmod(0o000)
        try:
            with pytest.raises(ConfigError, match="could not be read"):
                switcher.move_account("2", "6")
        finally:
            if enc.exists():
                enc.chmod(0o600)

        # Nothing committed: account 2 is intact under its original number,
        # holding its readable credential, and slot 6 was never claimed.
        data = switcher._get_sequence_data()
        assert data["accounts"]["2"]["email"] == "account2@example.com"
        assert "6" not in data["accounts"]
        assert (
            switcher._read_account_credentials("2", "account2@example.com")
            == "live-rt"
        )

    def test_absent_source_still_moves(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Control in the other direction: a genuinely unbacked slot (no
        .enc at all) is not mistaken for unreadable and still moves."""
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)

        num_src, num_target, swapped = switcher.move_account("2", "5")

        assert (num_src, num_target, swapped) == ("2", "5", False)
        data = switcher._get_sequence_data()
        assert data["accounts"]["5"]["email"] == "account2@example.com"


class TestMoveSessionProfileKeychain:
    """A relocated session profile must not strand its keychain entry.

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

    def test_move_deletes_the_old_paths_session_keychain_entry(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = ClaudeAccountSwitcher()
        self._write(switcher, sample_sequence_data)
        email = "account2@example.com"
        old_dir = switcher._session_dir("2", email)
        old_dir.mkdir(parents=True)
        (old_dir / ".credentials.json").write_text("plaintext-seed")
        old_service = keychain_service_name(old_dir)
        account = macos_keychain.keychain_account_name()
        # The rotated generation claude wrote back into the profile: the
        # newest tokens this account ever had, and what is left exposed.
        macos_keychain.set_password(old_service, account, "rotated-generation")

        switcher.move_account("2", "5")

        assert not old_dir.exists()
        assert switcher._session_dir("5", email).exists()
        assert macos_keychain.get_password(old_service, account) is None


_STORED = json.dumps(
    {
        "claudeAiOauth": {
            "accessToken": "stored-access",
            "refreshToken": "stored-refresh",
            "expiresAt": 1,
        }
    }
)
_ROTATED = json.dumps(
    {
        "claudeAiOauth": {
            "accessToken": "fresh-access",
            "refreshToken": "rotated-refresh",
            "expiresAt": 9999999999999,
        }
    }
)


class TestMoveAdoptsSessionCredential:
    """``move`` relocates the BACKUP; a profile's rotated credential must get
    into that backup first.

    Claude rotates the token family inside the session profile and nothing
    syncs it back, so after a session that refreshed, the backup is a consumed
    generation. The profile's Keychain item cannot follow the relocation (its
    service name hashes the old path) and is deleted with the old slot key, so
    without adoption the destination profile is seeded from a grant whose
    first refresh gets invalid_grant -- and the fresh generation is gone.
    """

    EMAIL = "account2@example.com"

    def _switcher(self, sample_sequence_data: dict) -> ClaudeAccountSwitcher:
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    def _seed(
        self,
        switcher: ClaudeAccountSwitcher,
        backup: str,
        profile: str,
        identity: str | None = None,
    ) -> Path:
        # The pure store write: the post-write hook invalidates the profile
        # written next, which a real backup write must do but is not what this
        # models (a session that rotated AFTER the backup was taken).
        switcher._store._write_account_credentials("2", self.EMAIL, backup)
        session_dir = switcher._session_dir("2", self.EMAIL)
        session_dir.mkdir(parents=True)
        (session_dir / ".credentials.json").write_text(profile)
        if identity is None:
            identity = json.dumps(
                {"oauthAccount": {"emailAddress": self.EMAIL, "organizationUuid": ""}}
            )
        (session_dir / ".claude.json").write_text(identity)
        return session_dir

    def test_move_carries_the_profiles_newer_generation(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = self._switcher(sample_sequence_data)
        self._seed(switcher, backup=_STORED, profile=_ROTATED)

        switcher.move_account("2", "5")

        assert switcher.read_account_credentials("5", self.EMAIL) == _ROTATED
        assert switcher._session_dir("5", self.EMAIL).exists()
        data = switcher._get_sequence_data()
        assert data["accounts"]["5"]["email"] == self.EMAIL

    def test_move_keeps_a_backup_that_is_ahead_of_the_profile(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """A re-login landed in the backup after the profile last ran: the
        backup is the later generation and must not be downgraded."""
        switcher = self._switcher(sample_sequence_data)
        self._seed(switcher, backup=_ROTATED, profile=_STORED)

        switcher.move_account("2", "5")

        assert switcher.read_account_credentials("5", self.EMAIL) == _ROTATED

    def test_move_refuses_when_the_ahead_profile_cannot_be_adopted(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """Profile ahead but its identity unreadable: adoption cannot tell
        whose credential that is, and the move must not carry the consumed
        backup silently. Nothing moves."""
        switcher = self._switcher(sample_sequence_data)
        session_dir = self._seed(
            switcher, backup=_STORED, profile=_ROTATED, identity="not json{{{"
        )

        with pytest.raises(SessionError, match="could not be adopted"):
            switcher.move_account("2", "5")

        data = switcher._get_sequence_data()
        assert "5" not in data["accounts"]
        assert data["accounts"]["2"]["email"] == self.EMAIL
        assert switcher.read_account_credentials("2", self.EMAIL) == _STORED
        assert session_dir.exists()
        assert (session_dir / ".credentials.json").read_text() == _ROTATED


class TestMoveKeepsARefreshedLoginWithItsAccount:
    """A stored login's refresh token works once, and the login that replaces
    it is saved under the slot number the refresh started with. ``move``
    changes that number, so it does not run under a refresh, and it takes
    along a refreshed login that an earlier refresh had to set aside."""

    EMAIL = "account2@example.com"

    def _switcher(self, sample_sequence_data: dict) -> ClaudeAccountSwitcher:
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        switcher._store._write_account_credentials("2", self.EMAIL, _STORED)
        return switcher

    def _set_aside(self, switcher: ClaudeAccountSwitcher) -> None:
        """What a refresh leaves when it could not save the login it got:
        slot 2 still stores the spent login, the new one waits for slot 2."""
        switcher._store._write_unclaimed_credential(
            _ROTATED,
            {
                "reason": "consume-gate-store-unreadable",
                "configSlot": "2",
                "consumedFp": oauth.credential_fingerprint(_STORED),
                "fingerprint": oauth.credential_fingerprint(_ROTATED),
            },
        )

    def test_move_refuses_while_the_login_is_being_refreshed(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        """`cswap move 2 5` in another terminal while a refresh of account 2
        waits for the server's reply. Moved then, the account would keep the
        spent login in slot 5 and the new one would be set aside for slot 2,
        where nothing looks for it."""
        switcher = self._switcher(sample_sequence_data)
        refused: list[str] = []

        def reply_during_a_move(credentials, **kwargs):
            try:
                switcher.move_account("2", "5")
            except LockError as e:
                refused.append(str(e))
            return oauth.RefreshOutcome(_ROTATED, None)

        with patch(
            "claude_swap.oauth.try_refresh_oauth_credentials",
            side_effect=reply_during_a_move,
        ):
            outcome = switcher.consume_backup_grant("2", self.EMAIL, _STORED)

        assert len(refused) == 1 and "being refreshed" in refused[0]
        assert outcome.error is None
        assert switcher.read_account_credentials("2", self.EMAIL) == _ROTATED
        assert switcher.list_unclaimed_credentials() == {}
        assert "5" not in switcher._get_sequence_data()["accounts"]

        # The refresh is over, so the retry the message asks for goes through.
        switcher.move_account("2", "5")

        assert switcher.read_account_credentials("5", self.EMAIL) == _ROTATED

    def test_move_takes_along_a_refreshed_login_that_was_set_aside(
        self, temp_home: Path, sample_sequence_data: dict
    ):
        switcher = self._switcher(sample_sequence_data)
        self._set_aside(switcher)

        switcher.move_account("2", "5")

        assert switcher.read_account_credentials("5", self.EMAIL) == _ROTATED
        assert switcher.list_unclaimed_credentials() == {}

    def test_move_refuses_when_the_set_aside_login_cannot_be_read(
        self, temp_home: Path, sample_sequence_data: dict, monkeypatch
    ):
        """Unreadable is not absent: a move now would carry the spent login
        and leave the new one filed under a slot number nothing reads."""
        switcher = self._switcher(sample_sequence_data)
        self._set_aside(switcher)
        monkeypatch.setattr(
            switcher._store, "_read_unclaimed_credential", lambda entry_id: ("", True)
        )

        with pytest.raises(ConfigError, match="Nothing was changed"):
            switcher.move_account("2", "5")

        data = switcher._get_sequence_data()
        assert "5" not in data["accounts"]
        assert data["accounts"]["2"]["email"] == self.EMAIL
        assert switcher.read_account_credentials("2", self.EMAIL) == _STORED
        assert len(switcher.list_unclaimed_credentials()) == 1
