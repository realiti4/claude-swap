"""Per-account policy CLI verbs (cli.py): setting, clearing and listing a
per-account threshold, and refusing a bad value.

`cswap threshold` mirrors `_alias_command` (pre-dispatched before the main
parser, because the main parser's required mutually-exclusive group cannot hold
a positional subcommand).

The validation contract: an out-of-range or non-numeric value is rejected
**at the write boundary**, before any file is touched, so a rejected write
leaves `sequence.json` byte-identical. `TestValidationAtTheWriteBoundary`
asserts exactly that with a byte comparison, not a field comparison.

Synthetic fixtures only. The real store at the user home is never read or
written; `tests/test_real_store_guard.py` enforces that boundary and a failure
there is a P0 stop.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import cli
from claude_swap.switcher import ClaudeAccountSwitcher

from tests.test_account_policy_store import PolicyStoreBase


class PolicyCliBase(PolicyStoreBase):
    """`PolicyStoreBase`'s synthetic fleet, driven through the CLI surface."""

    @staticmethod
    def _bytes(s: ClaudeAccountSwitcher) -> bytes:
        """`sequence.json` verbatim - the byte-identity oracle for a rejected write."""
        return Path(s.sequence_file).read_bytes()

    @staticmethod
    def _threshold(argv: list[str]) -> None:
        """Drive `cswap threshold ...` at its pre-dispatch entry point."""
        with patch("os.geteuid", return_value=1000, create=True):
            cli._threshold_command(argv)

    @staticmethod
    def _main(argv: list[str]) -> None:
        """Drive a full `cswap ...` argv through `main()`'s dispatch."""
        with patch.object(sys, "argv", ["claude-swap", *argv]), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch("claude_swap.update_check.check_for_update", return_value=None):
            cli.main()

    @staticmethod
    def _alias(s: ClaudeAccountSwitcher, num: str, name: str) -> None:
        data = s._get_sequence_data() or {}
        data["accounts"][num]["alias"] = name
        s._write_json(s.sequence_file, data)


class TestThresholdSet(PolicyCliBase):
    """`cswap threshold 2 85` writes the override and confirms it."""

    def test_it_writes_the_override_and_prints_a_confirmation(
        self, temp_home: Path, capsys
    ):
        self._fleet(temp_home)
        self._threshold(["2", "85"])

        assert self._record(ClaudeAccountSwitcher(), "2")["threshold"] == 85.0
        out = capsys.readouterr().out
        assert "Account-2" in out
        assert "85" in out

    def test_it_stores_a_float_not_the_raw_string(self, temp_home: Path, capsys):
        """The store's contract is a number; a string would survive JSON and
        then fail every numeric comparison in the engine."""
        self._fleet(temp_home)
        self._threshold(["2", "85"])
        assert isinstance(self._record(ClaudeAccountSwitcher(), "2")["threshold"], float)

    def test_a_nonexistent_slot_exits_nonzero_and_writes_nothing(
        self, temp_home: Path, capsys
    ):
        s = self._fleet(temp_home)
        before = self._bytes(s)

        with pytest.raises(SystemExit) as exc:
            self._threshold(["9", "85"])

        assert exc.value.code != 0
        assert self._bytes(s) == before

    def test_the_verb_is_reachable_through_main_dispatch(self, temp_home: Path, capsys):
        """`cswap threshold ...` must be pre-dispatched like `alias`, not fall
        through to the main parser (which would reject the positional)."""
        self._fleet(temp_home)
        self._main(["threshold", "2", "85"])
        assert self._record(ClaudeAccountSwitcher(), "2")["threshold"] == 85.0


class TestThresholdUnset(PolicyCliBase):
    """`--unset` removes the key and returns the account to the global."""

    def test_it_removes_the_key(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "85"])
        self._threshold(["2", "--unset"])

        assert "threshold" not in self._record(ClaudeAccountSwitcher(), "2")

    def test_the_account_returns_to_the_global_default(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "85"])
        self._threshold(["2", "--unset"])

        assert ClaudeAccountSwitcher().account_policies()["2"].threshold is None

    def test_unset_without_an_override_is_a_benign_no_op_not_an_error(
        self, temp_home: Path, capsys
    ):
        """Negative half: it must NOT raise SystemExit. An account with no
        override is already in the requested state, so the verb is idempotent."""
        s = self._fleet(temp_home)
        before = self._bytes(s)

        self._threshold(["2", "--unset"])

        assert self._bytes(s) == before
        assert capsys.readouterr().out.strip() != ""

    def test_unset_with_a_value_is_rejected(self, temp_home: Path, capsys):
        """Mirrors `alias --unset`, which refuses to take a NAME."""
        self._fleet(temp_home)
        with pytest.raises(SystemExit) as exc:
            self._threshold(["2", "85", "--unset"])
        assert exc.value.code != 0


class TestThresholdListing(PolicyCliBase):
    """Bare `cswap threshold` lists the global default and every override."""

    def test_it_names_the_global_default(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "85"])
        capsys.readouterr()

        self._threshold([])
        out = capsys.readouterr().out
        assert "90" in out, "the global default must be shown, not only overrides"

    def test_it_lists_every_override(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["1", "85"])
        self._threshold(["3", "99.9"])
        capsys.readouterr()

        self._threshold([])
        out = capsys.readouterr().out
        assert "85" in out
        assert "99.9" in out

    def test_with_no_overrides_it_says_so_rather_than_printing_an_empty_table(
        self, temp_home: Path, capsys
    ):
        self._fleet(temp_home)
        capsys.readouterr()

        self._threshold([])
        out = capsys.readouterr().out.strip()
        assert out != ""
        assert "90" in out, "the global default is still worth printing"


class TestIdentifierResolution(PolicyCliBase):
    """`cswap threshold` accepts a number, an email, or an alias."""

    def test_threshold_accepts_an_email(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["account-2@example.test", "85"])
        assert self._record(ClaudeAccountSwitcher(), "2")["threshold"] == 85.0

    def test_threshold_accepts_an_alias(self, temp_home: Path, capsys):
        s = self._fleet(temp_home)
        self._alias(s, "2", "dev")
        self._threshold(["dev", "85"])
        assert self._record(ClaudeAccountSwitcher(), "2")["threshold"] == 85.0

    def test_an_unresolvable_identifier_exits_nonzero(self, temp_home: Path, capsys):
        s = self._fleet(temp_home)
        before = self._bytes(s)
        with pytest.raises(SystemExit) as exc:
            self._threshold(["nobody@example.test", "85"])
        assert exc.value.code != 0
        assert self._bytes(s) == before


class TestValidationAtTheWriteBoundary(PolicyCliBase):
    """A rejected value names the range and leaves the store untouched.

    Byte-identity, not field-identity: a write that rejected the value but still
    restamped `lastUpdated` would pass a field check and fail this one, and it
    is the one that matters - `sequence.json` is the user's live account store.
    """

    @pytest.mark.parametrize("bad", ["20", "39.9", "0", "100", "abc", "", "9e9"])
    def test_a_rejected_value_exits_nonzero_and_writes_nothing(
        self, temp_home: Path, capsys, bad: str
    ):
        s = self._fleet(temp_home)
        before = self._bytes(s)

        with pytest.raises(SystemExit) as exc:
            self._threshold(["2", bad])

        assert exc.value.code != 0
        assert self._bytes(s) == before

    def test_the_message_names_the_permitted_range(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        with pytest.raises(SystemExit):
            self._threshold(["2", "20"])
        captured = capsys.readouterr()
        text = captured.out + captured.err
        assert "40" in text
        assert "99.9" in text

    @pytest.mark.parametrize("good", ["40", "50", "99.9", "85.5"])
    def test_the_boundaries_themselves_are_accepted(
        self, temp_home: Path, capsys, good: str
    ):
        """The negative half. A validator that rejected its own endpoints would
        pass every test above."""
        self._fleet(temp_home)
        self._threshold(["2", good])
        assert self._record(ClaudeAccountSwitcher(), "2")["threshold"] == float(good)


class TestWeeklyThresholdCli(PolicyCliBase):
    """`cswap threshold <account> --weekly <pct>` and clearing/listing it."""

    def test_sets_weekly_only(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "--weekly", "50"])
        rec = self._record(ClaudeAccountSwitcher(), "2")
        assert rec["weeklyThreshold"] == pytest.approx(50.0)
        assert "threshold" not in rec
        out = capsys.readouterr().out
        assert "Account-2" in out and "50%" in out

    def test_sets_both_threshold_and_weekly_together(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "50", "--weekly", "85"])
        rec = self._record(ClaudeAccountSwitcher(), "2")
        assert rec["threshold"] == pytest.approx(50.0)
        assert rec["weeklyThreshold"] == pytest.approx(85.0)

    def test_bad_weekly_with_good_threshold_writes_neither(
        self, temp_home: Path, capsys
    ):
        s = self._fleet(temp_home)
        before = self._bytes(s)
        with pytest.raises(SystemExit) as exc:
            self._threshold(["2", "60", "--weekly", "45"])
        assert exc.value.code != 0
        assert self._bytes(s) == before
        captured = capsys.readouterr()
        assert "50" in (captured.out + captured.err)
        assert "99.9" in (captured.out + captured.err)

    def test_bad_threshold_with_good_weekly_writes_neither(
        self, temp_home: Path, capsys
    ):
        s = self._fleet(temp_home)
        before = self._bytes(s)
        with pytest.raises(SystemExit) as exc:
            self._threshold(["2", "30", "--weekly", "85"])
        assert exc.value.code != 0
        assert self._bytes(s) == before

    @pytest.mark.parametrize(
        "unset_argv",
        [
            ["2", "--weekly", "--unset"],
            ["2", "--unset", "--weekly"],
            ["2", "--unset-weekly"],
        ],
    )
    def test_unsets_only_weekly_leaving_threshold_intact(
        self, temp_home: Path, capsys, unset_argv
    ):
        self._fleet(temp_home)
        self._threshold(["2", "60", "--weekly", "85"])
        self._threshold(unset_argv)
        rec = self._record(ClaudeAccountSwitcher(), "2")
        assert "weeklyThreshold" not in rec
        assert rec["threshold"] == pytest.approx(60.0)

    def test_plain_unset_clears_only_threshold_leaving_weekly_intact(
        self, temp_home: Path, capsys
    ):
        self._fleet(temp_home)
        self._threshold(["2", "60", "--weekly", "85"])
        self._threshold(["2", "--unset"])
        rec = self._record(ClaudeAccountSwitcher(), "2")
        assert "threshold" not in rec
        assert rec["weeklyThreshold"] == pytest.approx(85.0)

    def test_unset_and_unset_weekly_clears_both(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "60", "--weekly", "85"])
        self._threshold(["2", "--unset", "--unset-weekly"])
        rec = self._record(ClaudeAccountSwitcher(), "2")
        assert "threshold" not in rec
        assert "weeklyThreshold" not in rec

    def test_set_threshold_and_unset_weekly_together(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._threshold(["2", "--weekly", "85"])
        self._threshold(["2", "60", "--unset-weekly"])
        rec = self._record(ClaudeAccountSwitcher(), "2")
        assert rec["threshold"] == pytest.approx(60.0)
        assert "weeklyThreshold" not in rec

    @pytest.mark.parametrize(
        "bad_argv",
        [
            ["2", "--weekly"],
            ["--weekly", "85"],
            ["--unset-weekly"],
            ["2", "--weekly", "85", "--unset"],
            ["2", "--weekly", "85", "--unset-weekly"],
            ["2", "60", "--weekly", "--unset"],
        ],
    )
    def test_contradictory_or_incomplete_calls_exit_nonzero(
        self, temp_home: Path, capsys, bad_argv
    ):
        s = self._fleet(temp_home)
        before = self._bytes(s)
        with pytest.raises(SystemExit) as exc:
            self._threshold(bad_argv)
        assert exc.value.code != 0
        assert self._bytes(s) == before

    def test_listing_shows_global_and_per_account_weekly_lines(
        self, temp_home: Path, capsys
    ):
        from claude_swap.settings import set_setting

        s = self._fleet(temp_home)
        set_setting(s.backup_dir, "autoswitch.weeklyThreshold", "97")
        self._threshold(["1", "60"])
        self._threshold(["2", "--weekly", "50"])
        self._threshold(["3", "70", "--weekly", "85"])
        capsys.readouterr()

        self._threshold([])
        out = capsys.readouterr().out
        assert "90%" in out and "weekly 97%" in out
        lines = out.splitlines()
        row1 = next(line for line in lines if "Account-1" in line)
        row2 = next(line for line in lines if "Account-2" in line)
        row3 = next(line for line in lines if "Account-3" in line)
        assert "60%" in row1 and "weekly" not in row1
        assert "weekly 50%" in row2
        assert "70%" in row3 and "weekly 85%" in row3

    def test_setting_threshold_notes_global_weekly_line_when_active(
        self, temp_home: Path, capsys
    ):
        from claude_swap.settings import set_setting

        s = self._fleet(temp_home)
        # Silent when no global weeklyThreshold is set.
        self._threshold(["1", "60"])
        assert "--weekly" not in capsys.readouterr().out

        # Prints note when global weeklyThreshold is set and account has no own weekly.
        set_setting(s.backup_dir, "autoswitch.weeklyThreshold", "98")
        self._threshold(["2", "60"])
        note_out = capsys.readouterr().out
        assert "98%" in note_out and "--weekly" in note_out

        # Silent once account already has its own weekly override.
        self._threshold(["2", "--weekly", "80"])
        capsys.readouterr()
        self._threshold(["2", "65"])
        assert "--weekly" not in capsys.readouterr().out

    def test_reachable_through_main_dispatch(self, temp_home: Path, capsys):
        self._fleet(temp_home)
        self._main(["threshold", "2", "--weekly", "50"])
        assert self._record(ClaudeAccountSwitcher(), "2")["weeklyThreshold"] == pytest.approx(50.0)
