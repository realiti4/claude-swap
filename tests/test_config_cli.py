"""Tests for the `cswap config` subcommand (get/set/unset/list/path)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import cli
from claude_swap.switcher import ClaudeAccountSwitcher


def _run(argv: list[str], capsys) -> tuple[int, str, str]:
    """Run `cswap config <argv>`; returns (exit_code, stdout, stderr).

    Success returns normally from main() (no sys.exit), errors raise
    SystemExit — normalize both to an exit code.
    """
    with patch("os.geteuid", return_value=1000, create=True), \
         patch.object(sys, "argv", ["claude-swap", "config", *argv]):
        code = 0
        try:
            cli.main()
        except SystemExit as e:
            code = e.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _settings_file(capsys) -> Path:
    code, out, _ = _run(["path"], capsys)
    assert code == 0
    return Path(out.strip())


class TestConfigList:
    def test_lists_all_keys_as_defaults(self, temp_home, capsys):
        code, out, _ = _run([], capsys)
        assert code == 0
        for key in (
            "autoswitch.threshold",
            "autoswitch.weeklyThreshold",
            "autoswitch.intervalSeconds",
            "autoswitch.cooldownSeconds",
            "autoswitch.hysteresisPct",
            "autoswitch.strategy",
            "autoswitch.includeApiKeyAccounts",
            "autoswitch.unhealthyTicks",
            "autoswitch.model",
            "claude.disableAccountDialog",
            "ui.theme",
            "ui.orgTag",
            "run.shareHistory",
            "updates.check",
            "usage.headerProbe",
            "usage.fableProbe",
            "usage.requestLog",
        ):
            assert key in out
        assert out.count("(default)") == 17

    def test_set_key_not_marked_default(self, temp_home, capsys):
        _run(["set", "autoswitch.cooldownSeconds", "600"], capsys)
        code, out, _ = _run([], capsys)
        assert code == 0
        cooldown_line = next(
            ln for ln in out.splitlines() if "cooldownSeconds" in ln
        )
        assert "600" in cooldown_line
        assert "(default)" not in cooldown_line

    def test_set_equal_to_default_still_counts_as_set(self, temp_home, capsys):
        _run(["set", "autoswitch.threshold", "90"], capsys)
        _, out, _ = _run([], capsys)
        threshold_line = next(
            ln for ln in out.splitlines() if "threshold" in ln
        )
        assert "(default)" not in threshold_line

    def test_json_list(self, temp_home, capsys):
        code, out, _ = _run(["--json"], capsys)
        assert code == 0
        payload = json.loads(out)
        assert payload["schemaVersion"] == 1
        assert payload["path"].endswith("settings.json")
        by_key = {entry["key"]: entry for entry in payload["settings"]}
        assert len(by_key) == 17
        assert by_key["claude.disableAccountDialog"]["value"] is True
        assert by_key["claude.disableAccountDialog"]["isSet"] is False
        assert by_key["autoswitch.threshold"]["value"] == 90.0
        assert by_key["autoswitch.threshold"]["isSet"] is False
        # An unset weekly line reports null, not the threshold it falls back
        # to: a JSON consumer must be able to see that the user never set one.
        assert by_key["autoswitch.weeklyThreshold"]["value"] is None
        assert by_key["autoswitch.weeklyThreshold"]["isSet"] is False
        assert by_key["autoswitch.includeApiKeyAccounts"]["value"] is False
        assert by_key["updates.check"]["value"] is True
        assert payload["unrecognized"] == []

    def test_list_warns_about_keys_nothing_reads(self, temp_home, capsys):
        path = _settings_file(capsys)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {"threshold": 98.0, "hysteresisPCT": 5, "futureKnob": True},
        }))
        code, out, err = _run([], capsys)
        assert code == 0
        # The table is unchanged: the setting the typo was meant for still
        # shows its default, and the warning is what explains why.
        hysteresis_line = next(
            ln for ln in out.splitlines() if "hysteresisPct" in ln
        )
        assert "(default)" in hysteresis_line
        assert "hysteresisPCT" not in out
        assert (
            "settings.json: 'autoswitch.hysteresisPCT' is not a key this version "
            "reads, so it has no effect; did you mean autoswitch.hysteresisPct?"
        ) in err
        assert (
            "settings.json: 'autoswitch.futureKnob' is not a key this version "
            "reads, so it has no effect"
        ) in err
        assert "did you mean autoswitch.futureKnob" not in err

    def test_list_is_quiet_when_every_key_is_read(self, temp_home, capsys):
        _run(["set", "autoswitch.threshold", "80"], capsys)
        code, _, err = _run([], capsys)
        assert code == 0
        assert "settings.json" not in err

    def test_json_list_names_keys_nothing_reads(self, temp_home, capsys):
        path = _settings_file(capsys)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "autoSwitch": {"threshold": 70},
            "autoswitch": {"cooldownSecond": 600, "futureKnob": True},
        }))
        code, out, err = _run(["--json"], capsys)
        assert code == 0
        # The payload carries them; a second copy on stderr would be noise.
        assert "settings.json" not in err
        payload = json.loads(out)
        assert payload["unrecognized"] == [
            {"key": "autoSwitch", "suggestion": "autoswitch"},
            {
                "key": "autoswitch.cooldownSecond",
                "suggestion": "autoswitch.cooldownSeconds",
            },
            {"key": "autoswitch.futureKnob", "suggestion": None},
        ]
        # Reported beside the settings, never as one of them.
        assert "autoswitch.cooldownSecond" not in {
            entry["key"] for entry in payload["settings"]
        }


class TestConfigSetGet:
    def test_set_then_get(self, temp_home, capsys):
        code, out, _ = _run(["set", "autoswitch.threshold", "80"], capsys)
        assert code == 0
        assert "autoswitch.threshold = 80" in out
        code, out, _ = _run(["get", "autoswitch.threshold"], capsys)
        assert code == 0
        assert out.strip() == "80"

    def test_set_writes_only_that_key(self, temp_home, capsys):
        """The trap guard: no other defaults get materialized into the file."""
        _run(["set", "autoswitch.threshold", "80"], capsys)
        raw = json.loads(_settings_file(capsys).read_text())
        assert set(raw) == {"schemaVersion", "autoswitch"}
        assert set(raw["autoswitch"]) == {"threshold"}
        assert raw["autoswitch"]["threshold"] == 80.0

    def test_set_bool_words(self, temp_home, capsys):
        code, out, _ = _run(
            ["set", "autoswitch.includeApiKeyAccounts", "no"], capsys
        )
        assert code == 0
        assert "= false" in out
        raw = json.loads(_settings_file(capsys).read_text())
        assert raw["autoswitch"]["includeApiKeyAccounts"] is False

    def test_fable_probe_alone_says_it_needs_the_header_probe(
        self, temp_home, capsys
    ):
        code, out, err = _run(["set", "usage.fableProbe", "true"], capsys)
        assert code == 0
        assert "usage.fableProbe = true" in out
        assert "does nothing until usage.headerProbe is true" in err
        code, _, err = _run(["set", "usage.headerProbe", "true"], capsys)
        assert code == 0
        assert err == ""

    def test_set_preserves_unknown_keys(self, temp_home, capsys):
        path = _settings_file(capsys)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schemaVersion": 1,
            "futureSection": {"x": 1},
            "autoswitch": {"threshold": 80, "futureKnob": True},
        }))
        code, _, _ = _run(["set", "autoswitch.threshold", "70"], capsys)
        assert code == 0
        raw = json.loads(path.read_text())
        assert raw["futureSection"] == {"x": 1}
        assert raw["autoswitch"]["futureKnob"] is True
        assert raw["autoswitch"]["threshold"] == 70.0

    def test_get_json_trailing_and_leading_flag(self, temp_home, capsys):
        _run(["set", "autoswitch.threshold", "80"], capsys)
        for argv in (
            ["get", "autoswitch.threshold", "--json"],
            ["--json", "get", "autoswitch.threshold"],
        ):
            code, out, _ = _run(argv, capsys)
            assert code == 0
            payload = json.loads(out)
            assert payload == {
                "schemaVersion": 1,
                "key": "autoswitch.threshold",
                "value": 80.0,
                "isSet": True,
            }


class TestConfigValidation:
    def test_out_of_range_exits_1(self, temp_home, capsys):
        code, _, err = _run(["set", "autoswitch.threshold", "30"], capsys)
        assert code == 1
        assert "between 40 and 99.9" in err
        code, _, err = _run(["set", "autoswitch.threshold", "39.9"], capsys)
        assert code == 1
        assert "between 40 and 99.9" in err

    def test_lower_bound_is_accepted(self, temp_home, capsys):
        code, _, _ = _run(["set", "autoswitch.threshold", "40"], capsys)
        assert code == 0

    def test_unknown_key_exits_1_and_lists_valid_keys(self, temp_home, capsys):
        code, _, err = _run(["set", "autoswitch.bogus", "1"], capsys)
        assert code == 1
        assert "unknown setting" in err
        assert "autoswitch.threshold" in err

    def test_bad_bool_exits_1(self, temp_home, capsys):
        code, _, err = _run(
            ["set", "autoswitch.includeApiKeyAccounts", "falsy"], capsys
        )
        assert code == 1
        assert "true or false" in err

    def test_bad_number_exits_1(self, temp_home, capsys):
        code, _, err = _run(["set", "autoswitch.threshold", "high"], capsys)
        assert code == 1
        assert "expects a number" in err

    def test_int_key_rejects_float(self, temp_home, capsys):
        code, _, err = _run(["set", "autoswitch.unhealthyTicks", "3.5"], capsys)
        assert code == 1
        assert "expects an integer" in err

    def test_bad_strategy_exits_1(self, temp_home, capsys):
        code, _, err = _run(["set", "autoswitch.strategy", "chaos"], capsys)
        assert code == 1
        assert "must be one of: best" in err

    def test_unknown_key_json_error_envelope(self, temp_home, capsys):
        code, out, _ = _run(["--json", "get", "autoswitch.bogus"], capsys)
        assert code == 1
        payload = json.loads(out)
        assert payload["schemaVersion"] == 1
        assert "unknown setting" in payload["error"]["message"]

    def test_corrupt_file_set_exits_1_and_leaves_file_untouched(
        self, temp_home, capsys
    ):
        path = _settings_file(capsys)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        code, _, err = _run(["set", "autoswitch.threshold", "80"], capsys)
        assert code == 1
        assert "not valid JSON" in err
        assert path.read_text() == "{not json"

    def test_missing_value_usage_error_exits_2(self, temp_home, capsys):
        code, _, _ = _run(["set", "autoswitch.threshold"], capsys)
        assert code == 2

    def test_unknown_action_exits_2(self, temp_home, capsys):
        code, _, _ = _run(["frobnicate"], capsys)
        assert code == 2

    def test_json_with_set_rejected(self, temp_home, capsys):
        code, _, _ = _run(
            ["--json", "set", "autoswitch.threshold", "80"], capsys
        )
        assert code == 2


class TestConfigUnset:
    def test_unset_restores_default(self, temp_home, capsys):
        _run(["set", "autoswitch.threshold", "80"], capsys)
        code, out, _ = _run(["unset", "autoswitch.threshold"], capsys)
        assert code == 0
        assert "default: 90" in out
        code, out, _ = _run(["get", "autoswitch.threshold"], capsys)
        assert out.strip() == "90"
        # The emptied autoswitch section is removed entirely.
        raw = json.loads(_settings_file(capsys).read_text())
        assert "autoswitch" not in raw

    def test_unset_with_an_overlay_reports_the_base_value(self, temp_home, capsys):
        path = _settings_file(capsys)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        path.with_name("settings.local.json").write_text(
            json.dumps({"autoswitch": {"threshold": 70}})
        )
        code, out, _ = _run(["unset", "autoswitch.threshold"], capsys)
        assert code == 0
        assert "80" in out and "default" not in out
        assert _run(["get", "autoswitch.threshold"], capsys)[1].strip() == "80"
        # Now only settings.json sets it: say so, not "not set".
        code, _, err = _run(["unset", "autoswitch.threshold"], capsys)
        assert code == 0
        assert "set in settings.json" in err and "does not write" in err

    def test_unset_when_not_set_is_a_noop(self, temp_home, capsys):
        code, _, err = _run(["unset", "autoswitch.threshold"], capsys)
        assert code == 0
        assert "not set" in err


class TestConfigMisc:
    def test_path_prints_settings_location(self, temp_home, capsys):
        code, out, _ = _run(["path"], capsys)
        assert code == 0
        assert out.strip().endswith("settings.json")

    def test_path_names_the_file_a_write_lands_in(self, temp_home, capsys):
        path = _settings_file(capsys)
        assert path.name == "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_name("settings.local.json").write_text("{}")
        assert _settings_file(capsys).name == "settings.local.json"
        _, out, _ = _run(["--json"], capsys)
        assert json.loads(out)["path"].endswith("settings.local.json")

    def test_set_false_over_a_base_zero_reads_false(self, temp_home, capsys):
        path = _settings_file(capsys)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"updates": {"check": 0}}))
        path.with_name("settings.local.json").write_text("{}")
        assert _run(["set", "updates.check", "false"], capsys)[0] == 0
        assert _run(["get", "updates.check"], capsys)[1].strip() == "false"

    def test_config_help(self, temp_home, capsys):
        code, out, _ = _run(["--help"], capsys)
        assert code == 0
        assert "autoswitch.threshold" in out
        assert "unset" in out

    def test_main_help_mentions_config(self, temp_home, capsys):
        with patch.object(sys, "argv", ["claude-swap", "--help"]):
            with pytest.raises(SystemExit) as excinfo:
                cli.main()
        assert excinfo.value.code == 0
        assert "config" in capsys.readouterr().out

    def test_auto_picks_up_configured_threshold(self, temp_home, capsys):
        """End-to-end: a value set via config drives `cswap auto`."""
        _run(["set", "autoswitch.threshold", "77"], capsys)

        captured = {}

        class FakeEngine:
            def __init__(self, switcher, settings, on_event, *, dry_run=False,
                         state_path=None, clock=None):
                captured["settings"] = settings

            def tick(self):
                from claude_swap.autoswitch import TickOutcome

                return TickOutcome.NO_ACTION

        with patch("claude_swap.autoswitch.AutoSwitchEngine", FakeEngine), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto", "--once"]):
            with pytest.raises(SystemExit):
                cli.main()
        assert captured["settings"].threshold == 77.0


class TestWeeklyThresholdConfig:
    """`autoswitch.weeklyThreshold`: an optional float with the threshold's
    bounds — loud on `set`, clearable with `unset`, null in JSON."""

    def test_out_of_range_and_garbage_exit_1(self, temp_home, capsys):
        code, _, err = _run(["set", "autoswitch.weeklyThreshold", "970"], capsys)
        assert code == 1
        assert "between 50 and 99.9" in err
        code, _, err = _run(["set", "autoswitch.weeklyThreshold", "banana"], capsys)
        assert code == 1
        assert "expects a number" in err
        # No number spells "unset"; the error names the command that does.
        assert "cswap config unset autoswitch.weeklyThreshold" in err
        assert not _settings_file(capsys).exists()

    def test_set_get_unset_round_trip(self, temp_home, capsys):
        code, _, _ = _run(["set", "autoswitch.weeklyThreshold", "97"], capsys)
        assert code == 0
        code, out, _ = _run(["get", "autoswitch.weeklyThreshold"], capsys)
        assert code == 0 and "97" in out
        code, out, _ = _run(["get", "--json", "autoswitch.weeklyThreshold"], capsys)
        assert json.loads(out)["value"] == 97.0
        code, out, _ = _run(["unset", "autoswitch.weeklyThreshold"], capsys)
        assert code == 0
        assert "(none)" in out
        code, out, _ = _run(["get", "--json", "autoswitch.weeklyThreshold"], capsys)
        assert json.loads(out)["value"] is None

    def test_auto_picks_up_configured_weekly_threshold(self, temp_home, capsys):
        """End-to-end: the configured weekly line reaches the engine's settings
        object, alongside the threshold."""
        _run(["set", "autoswitch.threshold", "85"], capsys)
        _run(["set", "autoswitch.weeklyThreshold", "97"], capsys)

        captured = {}

        class FakeEngine:
            def __init__(self, switcher, settings, on_event, *, dry_run=False,
                         state_path=None, clock=None):
                captured["settings"] = settings

            def tick(self):
                from claude_swap.autoswitch import TickOutcome

                return TickOutcome.NO_ACTION

        with patch("claude_swap.autoswitch.AutoSwitchEngine", FakeEngine), \
             patch("os.geteuid", return_value=1000, create=True), \
             patch.object(sys, "argv", ["claude-swap", "auto", "--once"]):
            with pytest.raises(SystemExit):
                cli.main()
        assert captured["settings"].threshold == 85.0
        assert captured["settings"].weekly_threshold == 97.0


class TestSettingsCache:
    def test_cached_policy_sees_an_overlay_created_later(self, temp_home):
        """The cached poll policy and usage settings key on both files."""
        sw = ClaudeAccountSwitcher()
        sw._setup_directories()
        assert sw._poll_policy_inputs()[0] == 90.0
        assert sw._usage_settings().header_probe is False
        sw.backup_dir.joinpath("settings.local.json").write_text(
            json.dumps({"autoswitch": {"threshold": 70}, "usage": {"headerProbe": True}})
        )
        assert sw._poll_policy_inputs()[0] == 70.0
        assert sw._usage_settings().header_probe is True


class TestDisableAccountDialogCli:
    def test_config_set_and_unset_syncs_claude_settings(self, temp_home, capsys):
        claude_settings = temp_home / ".claude" / "settings.json"
        code, out, err = _run(["set", "claude.disableAccountDialog", "true"], capsys)
        assert code == 0
        assert "claude.disableAccountDialog = true" in out
        assert "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1" in err
        assert json.loads(claude_settings.read_text()) == {
            "env": {"CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"}
        }

        code, out, err = _run(["set", "claude.disableAccountDialog", "false"], capsys)
        assert code == 0
        assert "claude.disableAccountDialog = false" in out
        assert "removed CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG" in err
        assert json.loads(claude_settings.read_text()) == {}

        code, out, err = _run(["unset", "claude.disableAccountDialog"], capsys)
        assert code == 0
        assert "default: true" in out
        assert "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1" in err
        assert json.loads(claude_settings.read_text()) == {
            "env": {"CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"}
        }
