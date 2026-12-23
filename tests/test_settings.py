"""Tests for settings.json load/save/merge (settings.py)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import sys
from pathlib import Path

import pytest

from claude_swap.exceptions import ConfigError
from claude_swap.settings import (
    CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV,
    SETTING_SPECS,
    atomic_write_json,
    AutoSwitchSettings,
    ClaudeSettings,
    RunSettings,
    UiSettings,
    UnrecognizedKey,
    UpdateSettings,
    UsageSettings,
    _read_raw,
    account_dialog_disabled,
    account_dialog_hint_due,
    apply_disable_account_dialog,
    effective_settings,
    explicit_disable_account_dialog,
    explicit_share_history,
    load_claude_settings,
    load_run_settings,
    load_settings,
    load_ui_settings,
    load_update_settings,
    load_usage_settings,
    log_unrecognized_keys,
    merged_with_cli,
    save_settings,
    set_setting,
    settings_path,
    settings_write_path,
    unrecognized_keys,
    unset_setting,
)


def _args(**kwargs) -> argparse.Namespace:
    defaults = {
        "threshold": None,
        "weekly_threshold": None,
        "interval": None,
        "cooldown": None,
        "include_api_key_accounts": None,
        "strategy": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


class TestLoadSettings:
    def test_missing_file_gives_defaults(self, tmp_path: Path):
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_corrupt_file_gives_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text("{not json")
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_non_object_gives_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text("[1, 2]")
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_partial_section_fills_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"schemaVersion": 1, "autoswitch": {"threshold": 80}})
        )
        loaded = load_settings(tmp_path)
        assert loaded.threshold == 80.0
        assert loaded.interval_seconds == AutoSwitchSettings().interval_seconds

    def test_values_are_clamped(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {
                "threshold": 200,
                "intervalSeconds": 1,
                "hysteresisPct": -5,
                "unhealthyTicks": 0,
            }
        }))
        loaded = load_settings(tmp_path)
        assert loaded.threshold == 99.9
        assert loaded.interval_seconds == 15.0  # usage-cache TTL floor
        assert loaded.hysteresis_pct == 0.0
        assert loaded.unhealthy_ticks == 1

    def test_bad_types_fall_back_to_defaults(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {"threshold": "high", "includeApiKeyAccounts": 1}
        }))
        loaded = load_settings(tmp_path)
        assert loaded.threshold == AutoSwitchSettings().threshold
        assert loaded.include_api_key_accounts is True

    def test_quoted_false_does_not_enable_api_key_accounts(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"includeApiKeyAccounts": "false"}})
        )
        assert load_settings(tmp_path).include_api_key_accounts is False

    def test_quoted_bool_words_are_read_by_their_word(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"includeApiKeyAccounts": "TRUE"}})
        )
        assert load_settings(tmp_path).include_api_key_accounts is True

    def test_unparseable_bool_falls_back_to_the_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"includeApiKeyAccounts": "maybe"}})
        )
        assert load_settings(tmp_path).include_api_key_accounts is False

    def test_unsupported_strategy_falls_back_to_the_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"strategy": "chaos"}})
        )
        assert load_settings(tmp_path).strategy == "consume-first"

    def test_consume_first_is_a_valid_strategy(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"strategy": "consume-first"}})
        )
        assert load_settings(tmp_path).strategy == "consume-first"

    def test_set_strategy_consume_first(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.strategy", "consume-first")
        assert load_settings(tmp_path).strategy == "consume-first"

    def test_cache_aware_is_off_by_default_and_round_trips(self, tmp_path: Path):
        assert load_settings(tmp_path).cache_aware is False
        set_setting(tmp_path, "autoswitch.cacheAware", "true")
        assert json.loads(settings_path(tmp_path).read_text())["autoswitch"] == {
            "cacheAware": True
        }
        assert load_settings(tmp_path).cache_aware is True


class TestSaveSettings:
    def test_roundtrip(self, tmp_path: Path):
        custom = AutoSwitchSettings(threshold=85.0, cooldown_seconds=60.0)
        save_settings(tmp_path, custom)
        assert load_settings(tmp_path) == custom

    def test_unknown_keys_survive(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "schemaVersion": 1,
            "futureSection": {"x": 1},
            "autoswitch": {"threshold": 80, "futureKnob": True},
        }))
        save_settings(tmp_path, AutoSwitchSettings(threshold=70.0))
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["futureSection"] == {"x": 1}
        assert raw["autoswitch"]["futureKnob"] is True
        assert raw["autoswitch"]["threshold"] == 70.0

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_file_mode_is_0600(self, tmp_path: Path):
        save_settings(tmp_path, AutoSwitchSettings())
        mode = stat.S_IMODE(settings_path(tmp_path).stat().st_mode)
        assert mode == 0o600

    def test_overwrite_backs_up_the_old_file_to_prev(self, tmp_path: Path):
        save_settings(tmp_path, AutoSwitchSettings(threshold=70.0))
        old_bytes = settings_path(tmp_path).read_bytes()

        save_settings(tmp_path, AutoSwitchSettings(threshold=85.0))

        prev = settings_path(tmp_path).with_name("settings.json.prev")
        assert prev.read_bytes() == old_bytes
        assert load_settings(tmp_path).threshold == 85.0

    def test_first_save_writes_no_backup(self, tmp_path: Path):
        save_settings(tmp_path, AutoSwitchSettings())
        prev = settings_path(tmp_path).with_name("settings.json.prev")
        assert not prev.exists()

    def test_identical_second_save_leaves_prev_unchanged(self, tmp_path: Path):
        # A repeated identical save must not overwrite a real `.prev` with
        # a duplicate of the bytes already on disk.
        save_settings(tmp_path, AutoSwitchSettings(threshold=70.0))
        save_settings(tmp_path, AutoSwitchSettings(threshold=85.0))
        prev = settings_path(tmp_path).with_name("settings.json.prev")
        first_prev_bytes = prev.read_bytes()

        save_settings(tmp_path, AutoSwitchSettings(threshold=85.0))

        assert prev.read_bytes() == first_prev_bytes

    def test_backup_failure_does_not_block_the_save(self, tmp_path: Path, monkeypatch, caplog):
        save_settings(tmp_path, AutoSwitchSettings(threshold=70.0))
        real_replace = os.replace

        def _raise_for_prev(src, dst):
            if str(dst).endswith(".prev"):
                raise OSError("disk full")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", _raise_for_prev)
        with caplog.at_level(logging.WARNING):
            save_settings(tmp_path, AutoSwitchSettings(threshold=85.0))

        assert "back up" in caplog.text.lower()
        prev = settings_path(tmp_path).with_name("settings.json.prev")
        assert not prev.exists()
        assert load_settings(tmp_path).threshold == 85.0

    def test_a_short_write_leaves_the_old_prev_whole(
        self, tmp_path: Path, monkeypatch
    ):
        """A full disk takes part of the copy, then nothing."""
        set_setting(tmp_path, "autoswitch.threshold", "80")
        set_setting(tmp_path, "autoswitch.threshold", "81")
        prev = settings_path(tmp_path).with_name("settings.json.prev")
        older = prev.read_bytes()
        current = settings_path(tmp_path).read_bytes()
        half = len(current) // 2
        real = os.write

        def full_disk(fd, data):
            if bytes(data) == current:
                return real(fd, data[:half])
            if bytes(data) == current[half:]:
                raise OSError(28, "No space left on device")
            return real(fd, data)

        monkeypatch.setattr(os, "write", full_disk)

        set_setting(tmp_path, "autoswitch.threshold", "82")

        assert prev.read_bytes() == older
        assert load_settings(tmp_path).threshold == 82

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_prev_mode_is_0600(self, tmp_path: Path):
        save_settings(tmp_path, AutoSwitchSettings(threshold=70.0))
        save_settings(tmp_path, AutoSwitchSettings(threshold=85.0))
        prev = settings_path(tmp_path).with_name("settings.json.prev")
        assert stat.S_IMODE(prev.stat().st_mode) == 0o600

    def test_non_settings_file_gets_no_prev_backup(self, tmp_path: Path):
        other = tmp_path / "state.json"
        atomic_write_json(other, {"a": 1})
        atomic_write_json(other, {"a": 2})
        assert not other.with_name("state.json.prev").exists()

    def test_symlinked_settings_prev_sits_beside_the_link(self, tmp_path: Path):
        repo = tmp_path / "repo"; repo.mkdir()
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"
        tracked.write_text(json.dumps({"autoswitch": {"threshold": 70.0}}))
        old_bytes = tracked.read_bytes()
        link = live / "settings.json"
        link.symlink_to(tracked)

        atomic_write_json(link, {"autoswitch": {"threshold": 85.0}})

        prev = live / "settings.json.prev"
        assert prev.exists()
        assert prev.read_bytes() == old_bytes
        assert not (repo / "settings.json.prev").exists()


class TestReadRawReturnsDict:
    """Regression: callers outside this module expect a dict back."""

    def test_read_raw_returns_a_dict(self, tmp_path: Path):
        from claude_swap.settings import _read_raw

        settings_path(tmp_path).write_text(
            json.dumps({"remoteControl": {"pinned": True}})
        )
        raw = _read_raw(settings_path(tmp_path))
        assert isinstance(raw, dict)
        assert raw["remoteControl"]["pinned"] is True

    def test_read_raw_for_write_returns_a_dict(self, tmp_path: Path):
        from claude_swap.settings import _read_raw_for_write

        settings_path(tmp_path).write_text(
            json.dumps({"remoteControl": {"pinned": True}})
        )
        raw = _read_raw_for_write(settings_path(tmp_path))
        assert isinstance(raw, dict)
        assert raw["remoteControl"]["pinned"] is True


class TestUiSettings:
    def test_missing_file_defaults_to_auto(self, tmp_path: Path):
        assert load_ui_settings(tmp_path) == UiSettings(theme="auto")

    def test_reads_auto(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"theme": "auto"}}))
        assert load_ui_settings(tmp_path).theme == "auto"

    def test_reads_light(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"theme": "light"}}))
        assert load_ui_settings(tmp_path).theme == "light"

    def test_unknown_theme_clamps_to_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"ui": {"theme": "purple"}}))
        assert load_ui_settings(tmp_path).theme == "auto"

    def test_set_and_unset_ui_theme(self, tmp_path: Path):
        assert set_setting(tmp_path, "ui.theme", "light") == "light"
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "ui": {"theme": "light"}}
        assert unset_setting(tmp_path, "ui.theme") is True
        assert "ui" not in json.loads(settings_path(tmp_path).read_text())

    def test_set_rejects_bad_choice(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="dark, light"):
            set_setting(tmp_path, "ui.theme", "purple")

    def test_org_tag_defaults_auto_round_trips_and_ignores_bad_values(
        self, tmp_path: Path
    ):
        assert load_ui_settings(tmp_path).org_tag == "auto"
        assert set_setting(tmp_path, "ui.orgTag", "off") == "off"
        assert load_ui_settings(tmp_path).org_tag == "off"
        with pytest.raises(ConfigError, match="auto, on, off"):
            set_setting(tmp_path, "ui.orgTag", "sometimes")
        raw = {"ui": {"orgTag": "no", "theme": "light"}}
        settings_path(tmp_path).write_text(json.dumps(raw))
        assert load_ui_settings(tmp_path) == UiSettings(theme="light")
        raw = {"ui": {"orgTag": "on", "theme": "purple"}}
        settings_path(tmp_path).write_text(json.dumps(raw))
        assert load_ui_settings(tmp_path) == UiSettings(org_tag="on")


class TestRunSettings:
    def test_missing_file_defaults_to_shared_history(self, tmp_path: Path):
        assert load_run_settings(tmp_path) == RunSettings(share_history=True)

    def test_reads_share_history(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"run": {"shareHistory": False}}))
        assert load_run_settings(tmp_path).share_history is False

    def test_non_bool_falls_back_to_default(self, tmp_path: Path):
        # "no" is truthy as a string and falsy in intent: neither reading is
        # taken, the default is.
        settings_path(tmp_path).write_text(json.dumps({"run": {"shareHistory": "no"}}))
        assert load_run_settings(tmp_path).share_history is True

    def test_explicit_value_is_none_until_the_user_sets_one(self, tmp_path: Path):
        """The loader answers "what applies"; this one, "who decided"."""
        assert explicit_share_history(tmp_path) is None
        settings_path(tmp_path).write_text(json.dumps({"run": {"shareHistory": "no"}}))
        assert explicit_share_history(tmp_path) is None  # not a choice either

    @pytest.mark.parametrize("chosen", [True, False])
    def test_explicit_value_is_the_one_in_the_file(self, tmp_path: Path, chosen):
        # True included: equal to the default, and still the user's own.
        set_setting(tmp_path, "run.shareHistory", str(chosen).lower())
        assert explicit_share_history(tmp_path) is chosen
        assert load_run_settings(tmp_path).share_history is chosen

    def test_unset_goes_back_to_the_default(self, tmp_path: Path):
        set_setting(tmp_path, "run.shareHistory", "false")
        assert unset_setting(tmp_path, "run.shareHistory") is True
        assert explicit_share_history(tmp_path) is None
        assert load_run_settings(tmp_path).share_history is True

    def test_set_share_history(self, tmp_path: Path):
        assert set_setting(tmp_path, "run.shareHistory", "true") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "run": {"shareHistory": True}}


class TestUpdateSettings:
    def test_missing_file_checks(self, tmp_path: Path):
        assert load_update_settings(tmp_path) == UpdateSettings(check=True)

    def test_reads_false(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"updates": {"check": False}}))
        assert load_update_settings(tmp_path).check is False

    def test_non_boolean_falls_back_to_default(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"updates": {"check": "false"}}))
        assert load_update_settings(tmp_path).check is True

    def test_set_and_unset_updates_check(self, tmp_path: Path):
        assert set_setting(tmp_path, "updates.check", "false") is False
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "updates": {"check": False}}
        assert load_update_settings(tmp_path).check is False
        assert unset_setting(tmp_path, "updates.check") is True
        assert "updates" not in json.loads(settings_path(tmp_path).read_text())


class TestUsageSettings:
    def test_missing_file_leaves_header_probe_off(self, tmp_path: Path):
        # Opt-in: each probe is a real inference request on the subscription.
        assert load_usage_settings(tmp_path) == UsageSettings(header_probe=False)

    def test_reads_true(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"usage": {"headerProbe": True}})
        )
        assert load_usage_settings(tmp_path).header_probe is True

    def test_non_bool_falls_back_to_default(self, tmp_path: Path):
        # A string "true" is not True: never bool(str).
        settings_path(tmp_path).write_text(
            json.dumps({"usage": {"headerProbe": "true"}})
        )
        assert load_usage_settings(tmp_path).header_probe is False

    def test_set_and_unset_header_probe(self, tmp_path: Path):
        assert set_setting(tmp_path, "usage.headerProbe", "true") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "usage": {"headerProbe": True}}
        assert load_usage_settings(tmp_path).header_probe is True
        assert unset_setting(tmp_path, "usage.headerProbe") is True
        assert load_usage_settings(tmp_path).header_probe is False

    def test_fable_probe_is_an_opt_in_of_its_own(self, tmp_path: Path):
        # Agreeing to a Haiku token is not agreeing to spend Fable quota.
        assert set_setting(tmp_path, "usage.headerProbe", "true") is True
        assert load_usage_settings(tmp_path) == UsageSettings(
            header_probe=True, fable_probe=False
        )
        assert set_setting(tmp_path, "usage.fableProbe", "true") is True
        assert load_usage_settings(tmp_path) == UsageSettings(
            header_probe=True, fable_probe=True
        )
        assert unset_setting(tmp_path, "usage.fableProbe") is True
        assert load_usage_settings(tmp_path).fable_probe is False

    def test_request_log_is_off_until_set(self, tmp_path: Path):
        assert load_usage_settings(tmp_path).request_log is False
        assert set_setting(tmp_path, "usage.requestLog", "true") is True
        assert load_usage_settings(tmp_path) == UsageSettings(request_log=True)
        assert unset_setting(tmp_path, "usage.requestLog") is True
        assert load_usage_settings(tmp_path).request_log is False

    def test_a_non_bool_key_does_not_take_the_other_one_down(
        self, tmp_path: Path, caplog
    ):
        settings_path(tmp_path).write_text(
            json.dumps({"usage": {"headerProbe": True, "fableProbe": "yes"}})
        )
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            loaded = load_usage_settings(tmp_path)
        assert loaded == UsageSettings(header_probe=True, fable_probe=False)
        assert "usage.fableProbe must be true or false" in caplog.text


class TestSettingSpecs:
    def test_registry_covers_every_dataclass_field(self):
        by_section: dict[str, set[str]] = {}
        for spec in SETTING_SPECS.values():
            by_section.setdefault(spec.section, set()).add(spec.field)
        assert by_section["autoswitch"] == {
            f.name for f in AutoSwitchSettings.__dataclass_fields__.values()
        }
        assert by_section["claude"] == {
            f.name for f in ClaudeSettings.__dataclass_fields__.values()
        }
        assert by_section["ui"] == {
            f.name for f in UiSettings.__dataclass_fields__.values()
        }
        assert by_section["run"] == {
            f.name for f in RunSettings.__dataclass_fields__.values()
        }
        assert by_section["updates"] == {
            f.name for f in UpdateSettings.__dataclass_fields__.values()
        }
        assert by_section["usage"] == {
            f.name for f in UsageSettings.__dataclass_fields__.values()
        }

    def test_defaults_match_dataclass(self):
        sources = {
            "autoswitch": AutoSwitchSettings(),
            "claude": ClaudeSettings(),
            "ui": UiSettings(),
            "run": RunSettings(),
            "updates": UpdateSettings(),
            "usage": UsageSettings(),
        }
        for spec in SETTING_SPECS.values():
            assert spec.default == getattr(sources[spec.section], spec.field)


class TestSetUnsetSetting:
    def test_set_writes_minimal_file(self, tmp_path: Path):
        value = set_setting(tmp_path, "autoswitch.threshold", "80")
        assert value == 80.0
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw == {"schemaVersion": 1, "autoswitch": {"threshold": 80.0}}

    def test_set_int_kind_coerces_and_rejects_floats(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.unhealthyTicks", "5") == 5
        with pytest.raises(ConfigError, match="integer"):
            set_setting(tmp_path, "autoswitch.unhealthyTicks", "3.5")

    def test_set_rejects_out_of_range_without_writing(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="between 40 and 99.9"):
            set_setting(tmp_path, "autoswitch.threshold", "200")
        with pytest.raises(ConfigError, match="between 40 and 99.9"):
            set_setting(tmp_path, "autoswitch.threshold", "39.9")
        assert not settings_path(tmp_path).exists()

    def test_set_accepts_the_lower_bound(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.threshold", "40") == 40.0
        assert load_settings(tmp_path).threshold == 40.0

    def test_set_rejects_unknown_key(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="unknown setting"):
            set_setting(tmp_path, "autoswitch.bogus", "1")

    def test_set_string_kind_round_trips(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.model", "Fable") == "Fable"
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["autoswitch"]["model"] == "Fable"
        assert load_settings(tmp_path).model == "Fable"

    def test_set_string_kind_rejects_empty(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="unset"):
            set_setting(tmp_path, "autoswitch.model", "   ")
        assert not settings_path(tmp_path).exists()

    def test_garbage_model_value_falls_back_to_none(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"model": 123}})
        )
        assert load_settings(tmp_path).model is None

    def test_set_rejects_bool_words_strictly(self, tmp_path: Path):
        assert set_setting(tmp_path, "autoswitch.includeApiKeyAccounts", "FALSE") is False
        with pytest.raises(ConfigError, match="true or false"):
            set_setting(tmp_path, "autoswitch.includeApiKeyAccounts", "falsy")

    def test_set_on_corrupt_file_raises_and_preserves_it(self, tmp_path: Path):
        settings_path(tmp_path).write_text("{not json")
        with pytest.raises(ConfigError, match="not valid JSON"):
            set_setting(tmp_path, "autoswitch.threshold", "80")
        assert settings_path(tmp_path).read_text() == "{not json"

    def test_unset_removes_key_and_empty_section(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.threshold", "80")
        assert unset_setting(tmp_path, "autoswitch.threshold") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert "autoswitch" not in raw

    def test_unset_stamps_schema_version_on_unversioned_file(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"threshold": 80}})
        )
        assert unset_setting(tmp_path, "autoswitch.threshold") is True
        raw = json.loads(settings_path(tmp_path).read_text())
        assert raw["schemaVersion"] == 1

    def test_unset_absent_key_is_noop(self, tmp_path: Path):
        assert unset_setting(tmp_path, "autoswitch.threshold") is False
        assert not settings_path(tmp_path).exists()

    def test_set_setting_backs_up_existing_file_to_prev(self, tmp_path: Path):
        # set_setting is a live writer (cli.py, tui/app.py, menubar.py); it
        # must leave a `.prev` recovery copy like save_settings does.
        set_setting(tmp_path, "autoswitch.threshold", "70")
        old_bytes = settings_path(tmp_path).read_bytes()

        set_setting(tmp_path, "autoswitch.threshold", "85")

        prev = settings_path(tmp_path).with_name("settings.json.prev")
        assert prev.read_bytes() == old_bytes

    def test_unset_setting_backs_up_existing_file_to_prev(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.threshold", "70")
        set_setting(tmp_path, "autoswitch.cooldownSeconds", "60")
        old_bytes = settings_path(tmp_path).read_bytes()

        unset_setting(tmp_path, "autoswitch.cooldownSeconds")

        prev = settings_path(tmp_path).with_name("settings.json.prev")
        assert prev.read_bytes() == old_bytes


class TestEffectiveSettings:
    def test_missing_file_reports_all_defaults(self, tmp_path: Path):
        rows = effective_settings(tmp_path)
        assert len(rows) == len(SETTING_SPECS)
        assert all(not is_set for _, _, is_set in rows)

    def test_presence_not_value_equality_marks_set(self, tmp_path: Path):
        set_setting(tmp_path, "autoswitch.threshold", "90")  # equals default
        by_key = {spec.dotted: is_set for spec, _, is_set in effective_settings(tmp_path)}
        assert by_key["autoswitch.threshold"] is True
        assert by_key["autoswitch.intervalSeconds"] is False


def _settings_warnings(caplog) -> list[str]:
    """The settings.json lines in the captured log, and no one else's."""
    return [
        message
        for message in (r.getMessage() for r in caplog.records)
        if message.startswith("settings.json:")
    ]


class TestUnrecognizedKeys:
    """A key nothing reads stays in the file and changes nothing;
    `unrecognized_keys` is what names it."""

    def test_typoed_keys_are_named_with_the_key_they_resemble(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "schemaVersion": 1,
            "autoswitch": {
                "threshold": 98.0, "hysteresisPCT": 5, "cooldownSecond": 600,
            },
        }))
        assert unrecognized_keys(tmp_path) == [
            UnrecognizedKey("autoswitch.hysteresisPCT", "autoswitch.hysteresisPct"),
            UnrecognizedKey("autoswitch.cooldownSecond", "autoswitch.cooldownSeconds"),
        ]
        # The file is still read as before: the correct key applies and the
        # mistyped ones leave their settings at the default.
        loaded = load_settings(tmp_path)
        assert loaded.threshold == 98.0
        assert loaded.hysteresis_pct == AutoSwitchSettings().hysteresis_pct
        assert loaded.cooldown_seconds == AutoSwitchSettings().cooldown_seconds

    def test_mistyped_section_is_named(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoSwitch": {"threshold": 70}})
        )
        assert unrecognized_keys(tmp_path) == [
            UnrecognizedKey("autoSwitch", "autoswitch")
        ]
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_unrelated_key_gets_no_suggestion(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({
            "futureSection": {"x": 1},
            "autoswitch": {"graceSeconds": 30},
            "ui": {"font": "mono"},
        }))
        assert unrecognized_keys(tmp_path) == [
            UnrecognizedKey("futureSection"),
            UnrecognizedKey("autoswitch.graceSeconds"),
            UnrecognizedKey("ui.font"),
        ]

    @pytest.mark.parametrize(
        "written, meant",
        [
            ("Strategy", "strategy"),
            ("treshold", "threshold"),
            ("models", "model"),
            ("weekly_threshold", "weeklyThreshold"),
            # A shortened name, as the `cswap auto` flags spell these two.
            ("interval", "intervalSeconds"),
            ("cooldown", "cooldownSeconds"),
            ("hysteresis", "hysteresisPct"),
            # Shares a word with a real key, or is too short to mean one.
            ("graceSeconds", None),
            ("holdSeconds", None),
            ("maxThreshold", None),
            ("order", None),
            ("th", None),
        ],
    )
    def test_suggestion_only_for_a_near_miss(self, tmp_path: Path, written, meant):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {written: 1}})
        )
        (item,) = unrecognized_keys(tmp_path)
        assert item.dotted == f"autoswitch.{written}"
        assert item.suggestion == (f"autoswitch.{meant}" if meant else None)

    def test_setting_written_flat_at_the_top_level_is_told_where_it_belongs(
        self, tmp_path: Path
    ):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch.threshold": 80}))
        (item,) = unrecognized_keys(tmp_path)
        assert item == UnrecognizedKey("autoswitch.threshold", "autoswitch.threshold")
        assert item.describe() == (
            "'autoswitch.threshold' is not a key this version reads, so it has "
            "no effect; it belongs inside 'autoswitch' as 'threshold'"
        )
        assert load_settings(tmp_path) == AutoSwitchSettings()

    def test_key_is_quoted_so_stray_whitespace_shows(self, tmp_path: Path):
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"threshold ": 80, "a\nb": 1}})
        )
        spaced, broken = (item.describe() for item in unrecognized_keys(tmp_path))
        assert spaced.startswith("'autoswitch.threshold ' is not a key")
        assert spaced.endswith("did you mean autoswitch.threshold?")
        assert "\n" not in broken

    def test_every_registered_key_is_recognized(self, tmp_path: Path):
        raw: dict = {"schemaVersion": 1}
        for spec in SETTING_SPECS.values():
            raw.setdefault(spec.section, {})[spec.json_key] = spec.default
        settings_path(tmp_path).write_text(json.dumps(raw))
        assert unrecognized_keys(tmp_path) == []

    @pytest.mark.parametrize("content", [None, "{not json", "[1, 2]", "{}"])
    def test_missing_corrupt_or_empty_file_reports_nothing(
        self, tmp_path: Path, content
    ):
        if content is not None:
            settings_path(tmp_path).write_text(content)
        assert unrecognized_keys(tmp_path) == []

    def test_section_that_is_not_an_object_is_not_searched(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": "best"}))
        assert unrecognized_keys(tmp_path) == []

    def test_log_names_each_ignored_key(self, tmp_path: Path, caplog):
        settings_path(tmp_path).write_text(json.dumps({
            "autoswitch": {"hysteresisPCT": 5, "futureKnob": True},
        }))
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            log_unrecognized_keys(tmp_path)
        assert _settings_warnings(caplog) == [
            "settings.json: 'autoswitch.hysteresisPCT' is not a key this version "
            "reads, so it has no effect; did you mean autoswitch.hysteresisPct?",
            "settings.json: 'autoswitch.futureKnob' is not a key this version "
            "reads, so it has no effect",
        ]

    def test_loading_does_not_log_ignored_keys(self, tmp_path: Path, caplog):
        """The loaders run on every command; only a starting loop logs."""
        settings_path(tmp_path).write_text(
            json.dumps({"autoswitch": {"hysteresisPCT": 5}, "ui": {"them": "dark"}})
        )
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            load_settings(tmp_path)
            load_ui_settings(tmp_path)
            load_run_settings(tmp_path)
            load_update_settings(tmp_path)
            load_usage_settings(tmp_path)
            effective_settings(tmp_path)
        assert _settings_warnings(caplog) == []


class TestMergedWithCli:
    def test_no_flags_returns_settings_unchanged(self):
        base = AutoSwitchSettings(threshold=80.0)
        assert merged_with_cli(base, _args()) is base

    def test_cli_beats_settings(self):
        base = AutoSwitchSettings(threshold=80.0, cooldown_seconds=10.0)
        merged = merged_with_cli(base, _args(threshold=60.0, interval=30.0))
        assert merged.threshold == 60.0
        assert merged.interval_seconds == 30.0
        assert merged.cooldown_seconds == 10.0  # untouched

    def test_cli_values_are_clamped(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(interval=1.0))
        assert merged.interval_seconds == 15.0

    def test_boolean_override(self):
        merged = merged_with_cli(
            AutoSwitchSettings(), _args(include_api_key_accounts=True)
        )
        assert merged.include_api_key_accounts is True

    def test_model_override(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(model="Fable"))
        assert merged.model == "Fable"

    def test_strategy_override(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(strategy="consume-first"))
        assert merged.strategy == "consume-first"


class TestAtomicWriteThroughSymlink:
    """A rename does not follow links, so renaming onto a symlinked path
    detaches it and the target silently stops updating. Covers the write
    itself plus the two placement decisions it forces: the temp file goes
    beside the RESOLVED target (else EXDEV across mounts), the 0700 chmod
    stays on the directory cswap owns (else it narrows — or cannot touch —
    a foreign one)."""

    def test_write_preserves_the_link_and_updates_the_target(self, tmp_path):
        repo = tmp_path / "repo"; repo.mkdir()
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"
        tracked.write_text(json.dumps({"tracked": True}))
        link = live / "settings.json"
        link.symlink_to(tracked)

        atomic_write_json(link, {"written": "through"})

        assert link.is_symlink(), "the dotfiles link must survive the write"
        assert json.loads(tracked.read_text()) == {"written": "through"}

    @pytest.mark.skipif(
        not hasattr(os.path, "ALLOW_MISSING"),
        reason="pre-3.12.11 resolver refuses a dangling link",
    )
    def test_dangling_link_writes_where_it_points(self, tmp_path):
        target = tmp_path / "gone" / "settings.json"
        link = tmp_path / "settings.json"
        link.symlink_to(target)

        atomic_write_json(link, {"dangling": "ok"})

        assert link.is_symlink()
        assert json.loads(target.read_text()) == {"dangling": "ok"}

    def test_plain_file_write_unchanged(self, tmp_path):
        p = tmp_path / "settings.json"
        atomic_write_json(p, {"plain": 1})
        assert not p.is_symlink()
        assert json.loads(p.read_text()) == {"plain": 1}

    def test_temp_file_is_created_beside_the_target(self, tmp_path, monkeypatch):
        """Beside the LINK, the rename hits EXDEV whenever the target is on
        another mount — the write fails outright. Assert the placement
        directly; staging two filesystems in a unit test is not portable."""
        import tempfile
        repo = tmp_path / "repo"; repo.mkdir()
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"; tracked.write_text("{}")
        link = live / "settings.json"; link.symlink_to(tracked)
        seen = []
        real_mkstemp = tempfile.mkstemp
        monkeypatch.setattr(
            tempfile, "mkstemp",
            lambda *a, **kw: (seen.append(kw.get("dir")), real_mkstemp(*a, **kw))[1],
        )

        atomic_write_json(link, {"x": 1})

        # First the `.prev` copy's temp, beside the link like `.prev` itself.
        assert seen == [str(live), str(repo)], (
            f"tmp must land beside the target, got {seen}"
        )

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
    def test_hardening_stays_on_the_directory_cswap_owns(self, tmp_path):
        """The 0700 belongs to cswap's own dir. On the target's parent it
        would narrow a foreign directory, and raise PermissionError when
        that parent cannot be chmod'ed at all."""
        repo = tmp_path / "repo"; repo.mkdir(mode=0o755)
        live = tmp_path / "live"; live.mkdir()
        tracked = repo / "settings.json"; tracked.write_text("{}")
        link = live / "settings.json"; link.symlink_to(tracked)

        atomic_write_json(link, {"x": 1})

        assert (repo.stat().st_mode & 0o777) == 0o755, "foreign dir untouched"
        assert (live.stat().st_mode & 0o777) == 0o700, "our dir hardened"
        assert (tracked.stat().st_mode & 0o777) == 0o600, "file still 0600"


class TestWeeklyThreshold:
    """`weekly_threshold`: optional, same bounds as `threshold`, forgiving on
    load and loud on `set` — the registry's first optional float."""

    def test_defaults_to_none(self, tmp_path: Path):
        assert AutoSwitchSettings().weekly_threshold is None
        assert load_settings(tmp_path).weekly_threshold is None

    @pytest.mark.parametrize(
        "raw,expected",
        [("97", 97.0), ("970", 99.9), ("10", 50.0), ('"banana"', None), ("null", None)],
    )
    def test_load_clamps_numbers_and_drops_garbage(self, tmp_path: Path, raw, expected):
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"weeklyThreshold": %s}}' % raw
        )
        assert load_settings(tmp_path).weekly_threshold == expected

    @pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
    def test_non_finite_numbers_fall_back_to_defaults(self, tmp_path: Path, literal):
        # json.loads accepts these literals and min/max pass NaN through, so
        # the clamp must treat non-finite as garbage for both lines — a NaN
        # line would never be crossed.
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"threshold": %s, "weeklyThreshold": %s}}'
            % (literal, literal)
        )
        loaded = load_settings(tmp_path)
        assert loaded.threshold == AutoSwitchSettings().threshold
        assert loaded.weekly_threshold is None

    def test_an_integer_too_large_for_a_float_still_clamps(self, tmp_path: Path):
        # Python ints are unbounded; isfinite() on one past float range raises
        # OverflowError. The clamp must keep answering 99.9 for both lines.
        huge = "1" + "0" * 400
        settings_path(tmp_path).write_text(
            '{"autoswitch": {"threshold": %s, "weeklyThreshold": %s}}' % (huge, huge)
        )
        loaded = load_settings(tmp_path)
        assert (loaded.threshold, loaded.weekly_threshold) == (99.9, 99.9)

    def test_set_validates_loudly_and_unset_clears(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="between 50 and 99.9"):
            set_setting(tmp_path, "autoswitch.weeklyThreshold", "970")
        with pytest.raises(ConfigError, match="expects a number.*config unset"):
            set_setting(tmp_path, "autoswitch.weeklyThreshold", "banana")
        assert not settings_path(tmp_path).exists()
        assert set_setting(tmp_path, "autoswitch.weeklyThreshold", "97") == 97.0
        assert load_settings(tmp_path).weekly_threshold == 97.0
        assert unset_setting(tmp_path, "autoswitch.weeklyThreshold") is True
        assert load_settings(tmp_path).weekly_threshold is None

    def test_a_weekly_line_below_the_5h_line_is_accepted(self, tmp_path: Path):
        # "Keep a weekly reserve" is a legitimate policy; no cross-field rule.
        set_setting(tmp_path, "autoswitch.threshold", "90")
        assert set_setting(tmp_path, "autoswitch.weeklyThreshold", "80") == 80.0
        loaded = load_settings(tmp_path)
        assert (loaded.threshold, loaded.weekly_threshold) == (90.0, 80.0)

    def test_cli_override_and_anchor(self):
        merged = merged_with_cli(
            AutoSwitchSettings(weekly_threshold=95.0), _args(weekly_threshold=97.0)
        )
        assert merged.weekly_threshold == 97.0
        # --threshold alone leaves a configured weekly line in force (the
        # #355 anchor bug class: both lines come from the one settings object).
        merged = merged_with_cli(
            AutoSwitchSettings(threshold=90.0, weekly_threshold=97.0),
            _args(threshold=85.0),
        )
        assert (merged.threshold, merged.weekly_threshold) == (85.0, 97.0)

    def test_cli_value_is_clamped(self):
        merged = merged_with_cli(AutoSwitchSettings(), _args(weekly_threshold=970.0))
        assert merged.weekly_threshold == 99.9


def _local(root: Path) -> Path:
    return root / "settings.local.json"


class TestLocalOverlay:
    """``settings.local.json`` is opt-in: until someone creates it,
    settings.json is the only file; once it exists it overrides settings.json
    and takes every write."""

    def test_without_an_overlay_nothing_creates_one(self, tmp_path: Path):
        assert settings_write_path(tmp_path) == settings_path(tmp_path)
        set_setting(tmp_path, "autoswitch.threshold", "80")
        assert not _local(tmp_path).exists()
        assert json.loads(settings_path(tmp_path).read_text())["autoswitch"] == {
            "threshold": 80.0
        }

    @pytest.mark.parametrize(
        "base, local, merged",
        [
            ({"a": {"k": 1, "j": 2}}, {"a": {"k": 3}}, {"a": {"k": 3, "j": 2}}),
            ({"x": [1], "y": 1}, {"x": [2]}, {"x": [2], "y": 1}),
            ({"a": {"k": 1}}, {"a": 5}, {"a": 5}),
            ({}, {"a": {"k": 1}}, {"a": {"k": 1}}),
        ],
    )
    def test_reads_see_local_over_base(self, tmp_path: Path, base, local, merged):
        settings_path(tmp_path).write_text(json.dumps(base))
        _local(tmp_path).write_text(json.dumps(local))
        assert _read_raw(settings_path(tmp_path)) == merged

    @pytest.mark.parametrize(
        "write",
        [
            lambda root: set_setting(root, "autoswitch.threshold", "70"),
            lambda root: save_settings(root, AutoSwitchSettings(threshold=70.0)),
        ],
        ids=["set", "save"],
    )
    def test_with_an_overlay_writes_go_to_it_alone(self, tmp_path: Path, write):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        before = settings_path(tmp_path).read_bytes()
        _local(tmp_path).write_text("{}")
        assert settings_write_path(tmp_path) == _local(tmp_path)
        write(tmp_path)
        assert settings_path(tmp_path).read_bytes() == before
        assert json.loads(_local(tmp_path).read_text())["autoswitch"]["threshold"] == 70.0
        assert load_settings(tmp_path).threshold == 70.0

    def test_a_write_into_the_overlay_keeps_its_previous_bytes_as_prev(self, tmp_path: Path):
        # The `.prev` backup is of the file a write overwrites, which is the overlay once it exists.
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        _local(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 70}}))
        before = _local(tmp_path).read_bytes()
        set_setting(tmp_path, "autoswitch.threshold", "75")
        assert _local(tmp_path).with_name("settings.local.json.prev").read_bytes() == before
        assert not settings_path(tmp_path).with_name("settings.json.prev").exists()

    def test_unset_with_an_overlay_shows_the_base_value(self, tmp_path: Path):
        before = json.dumps({"autoswitch": {"threshold": 80}})
        settings_path(tmp_path).write_text(before)
        _local(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 70}}))
        assert unset_setting(tmp_path, "autoswitch.threshold") is True
        assert "autoswitch" not in json.loads(_local(tmp_path).read_text())
        assert settings_path(tmp_path).read_text() == before
        _, value, is_set = next(
            row for row in effective_settings(tmp_path) if row[0].dotted == "autoswitch.threshold"
        )
        assert (value, is_set) == (80.0, True)

    def test_unset_of_a_key_only_the_base_sets_writes_nothing(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        _local(tmp_path).write_text("{}")
        assert unset_setting(tmp_path, "autoswitch.threshold") is False
        assert _local(tmp_path).read_text() == "{}"

    def test_a_bool_equal_to_the_base_literal_still_lands(self, tmp_path: Path):
        """Python reads ``1 == True``; a write must not compare values."""
        settings_path(tmp_path).write_text(json.dumps({"usage": {"headerProbe": 1}}))
        _local(tmp_path).write_text("{}")
        value = set_setting(tmp_path, "usage.headerProbe", "true")
        assert json.loads(_local(tmp_path).read_text())["usage"]["headerProbe"] is value
        assert next(
            v for s, v, _ in effective_settings(tmp_path) if s.dotted == "usage.headerProbe"
        ) is value

    @pytest.mark.parametrize("body", ["", " \n"], ids=["touched", "whitespace"])
    def test_an_empty_local_file_is_an_empty_overlay(
        self, tmp_path: Path, caplog, body
    ):
        """``touch settings.local.json`` is the natural way to opt in."""
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        before = settings_path(tmp_path).read_bytes()
        _local(tmp_path).write_text(body)
        with caplog.at_level(logging.WARNING):
            assert load_settings(tmp_path).threshold == 80.0
        assert not caplog.records
        set_setting(tmp_path, "autoswitch.threshold", "70")
        assert json.loads(_local(tmp_path).read_text())["autoswitch"]["threshold"] == 70.0
        assert settings_path(tmp_path).read_bytes() == before

    def test_a_dangling_local_link_still_takes_the_write(self, tmp_path: Path):
        _local(tmp_path).symlink_to(tmp_path / "gone" / "settings.local.json")
        assert settings_write_path(tmp_path) == _local(tmp_path)

    def test_corrupt_local_degrades_reads_and_refuses_writes(self, tmp_path: Path):
        settings_path(tmp_path).write_text(json.dumps({"autoswitch": {"threshold": 80}}))
        _local(tmp_path).write_text("{not json")
        assert load_settings(tmp_path).threshold == 80.0
        with pytest.raises(ConfigError, match="not valid JSON"):
            set_setting(tmp_path, "autoswitch.cooldownSeconds", "600")
        assert _local(tmp_path).read_text() == "{not json"


class TestClaudeSettings:
    def test_off_and_unset_by_default(self, tmp_path: Path):
        assert load_claude_settings(tmp_path) == ClaudeSettings(disable_account_dialog=False)
        assert explicit_disable_account_dialog(tmp_path) is None

    @pytest.mark.parametrize("word, chosen", [("true", True), ("false", False)])
    def test_loads_what_the_user_chose(self, tmp_path: Path, word: str, chosen: bool):
        set_setting(tmp_path, "claude.disableAccountDialog", word)
        assert load_claude_settings(tmp_path) == ClaudeSettings(disable_account_dialog=chosen)
        assert explicit_disable_account_dialog(tmp_path) is chosen

    def test_non_bool_warns_and_uses_default(self, tmp_path: Path, caplog):
        settings_path(tmp_path).write_text(
            json.dumps({"claude": {"disableAccountDialog": "nope"}})
        )
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            loaded = load_claude_settings(tmp_path)
        assert loaded == ClaudeSettings(disable_account_dialog=False)
        assert explicit_disable_account_dialog(tmp_path) is None
        assert "claude.disableAccountDialog" in caplog.text


@pytest.fixture
def claude_settings(tmp_path: Path) -> Path:
    """Where Claude Code's user settings file would be; not created."""
    return tmp_path / "claude" / "settings.json"


def _write(path: Path, body) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = body if isinstance(body, str) else json.dumps(body)
    path.write_text(text, encoding="utf-8")
    return text


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class TestApplyDisableAccountDialog:
    def test_creates_the_file_when_missing(self, claude_settings: Path):
        assert apply_disable_account_dialog(claude_settings, True) is True
        assert _read(claude_settings) == {"env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"}}

    def test_keeps_other_keys_and_env_entries(self, claude_settings: Path):
        _write(claude_settings, {"model": "opus", "env": {"FOO": "bar"}})
        assert apply_disable_account_dialog(claude_settings, True) is True
        assert _read(claude_settings) == {
            "model": "opus",
            "env": {"FOO": "bar", CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"},
        }

    def test_text_outside_ascii_stays_as_typed(self, claude_settings: Path):
        _write(claude_settings, '{"env": {"GREETING": "günaydın"}}')
        assert apply_disable_account_dialog(claude_settings, True) is True
        assert '"günaydın"' in claude_settings.read_text(encoding="utf-8")

    def test_text_that_cannot_be_encoded_is_refused(self, claude_settings: Path):
        body = _write(claude_settings, '{"note": "\\ud83d"}')  # half of a surrogate pair
        with pytest.raises(ConfigError, match="could not write"):
            apply_disable_account_dialog(claude_settings, True)
        assert claude_settings.read_text(encoding="utf-8") == body

    def test_no_write_when_already_1(self, claude_settings: Path):
        before = _write(claude_settings, {"env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"}})
        assert apply_disable_account_dialog(claude_settings, True) is False
        assert claude_settings.read_text(encoding="utf-8") == before

    def test_another_value_becomes_the_documented_1(self, claude_settings: Path):
        _write(claude_settings, {"env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "0"}})
        assert apply_disable_account_dialog(claude_settings, True) is True
        assert _read(claude_settings) == {"env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"}}

    def test_false_removes_the_entry_and_an_emptied_env(self, claude_settings: Path):
        _write(claude_settings, {"model": "opus", "env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"}})
        assert apply_disable_account_dialog(claude_settings, False) is True
        assert _read(claude_settings) == {"model": "opus"}

    def test_false_keeps_other_env_entries(self, claude_settings: Path):
        _write(claude_settings, {"env": {"FOO": "bar", CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"}})
        assert apply_disable_account_dialog(claude_settings, False) is True
        assert _read(claude_settings) == {"env": {"FOO": "bar"}}

    def test_false_removes_the_entry_whatever_it_holds(self, claude_settings: Path):
        # Claude Code 2.1.337 reads any non-empty value as "do not ask".
        _write(claude_settings, {"env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "0"}})
        assert apply_disable_account_dialog(claude_settings, False) is True
        assert _read(claude_settings) == {}

    def test_false_does_not_create_a_missing_file(self, claude_settings: Path):
        assert apply_disable_account_dialog(claude_settings, False) is False
        assert not claude_settings.exists()
        assert not claude_settings.parent.exists()

    def test_false_leaves_a_file_without_the_entry_alone(self, claude_settings: Path):
        before = _write(claude_settings, '{"model":"opus","env":{"FOO":"bar"}}')
        assert apply_disable_account_dialog(claude_settings, False) is False
        assert claude_settings.read_text(encoding="utf-8") == before

    @pytest.mark.parametrize("disable", [True, False])
    @pytest.mark.parametrize(
        "body",
        ["{not json", '{"model": "opus",}', '["list"]', '{"env": "not-an-object"}'],
        ids=["corrupt-json", "trailing-comma", "non-object", "non-object-env"],
    )
    def test_a_file_it_cannot_parse_is_refused_and_left_as_it_was(
        self, claude_settings: Path, body: str, disable: bool
    ):
        _write(claude_settings, body)
        with pytest.raises(ConfigError, match="settings.json"):
            apply_disable_account_dialog(claude_settings, disable)
        assert claude_settings.read_text(encoding="utf-8") == body

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink and mode check")
    def test_writes_through_symlink_and_keeps_mode(self, tmp_path: Path, claude_settings: Path):
        real_target = tmp_path / "dotfiles" / "settings.json"
        _write(real_target, '{"model": "opus"}\n')
        os.chmod(real_target, 0o640)
        claude_settings.parent.mkdir()
        claude_settings.symlink_to(real_target)

        assert apply_disable_account_dialog(claude_settings, True) is True
        assert claude_settings.is_symlink()
        assert _read(real_target) == {
            "model": "opus",
            "env": {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"},
        }
        assert stat.S_IMODE(real_target.stat().st_mode) == 0o640


class TestAccountDialogHint:
    """When `cswap auto` mentions claude.disableAccountDialog."""

    @pytest.fixture(autouse=True)
    def _variable_not_in_environment(self, monkeypatch):
        # A developer who opted in has it in every shell Claude Code starts.
        monkeypatch.delenv(CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV, raising=False)

    def test_due_while_nothing_is_set(self, tmp_path: Path, claude_settings: Path):
        assert account_dialog_disabled(claude_settings) is False
        assert account_dialog_hint_due(tmp_path, claude_settings) is True

    def test_not_due_once_claude_code_settings_hold_the_variable(
        self, tmp_path: Path, claude_settings: Path
    ):
        apply_disable_account_dialog(claude_settings, True)
        assert account_dialog_disabled(claude_settings) is True
        assert account_dialog_hint_due(tmp_path, claude_settings) is False

    def test_not_due_when_the_environment_holds_it(
        self, tmp_path: Path, claude_settings: Path, monkeypatch
    ):
        monkeypatch.setenv(CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV, "1")
        assert account_dialog_hint_due(tmp_path, claude_settings) is False

    def test_an_explicit_false_turns_it_off(self, tmp_path: Path, claude_settings: Path):
        set_setting(tmp_path, "claude.disableAccountDialog", "false")
        assert account_dialog_hint_due(tmp_path, claude_settings) is False

    def test_due_again_when_true_is_stored_but_the_variable_is_gone(
        self, tmp_path: Path, claude_settings: Path
    ):
        set_setting(tmp_path, "claude.disableAccountDialog", "true")
        assert account_dialog_hint_due(tmp_path, claude_settings) is True

    @pytest.mark.parametrize(
        "body",
        [
            "{not json",
            '["list"]',
            '{"env": "not-an-object"}',
            '{"env": {"CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": ""}}',
        ],
        ids=["corrupt-json", "non-object", "non-object-env", "empty-value"],
    )
    def test_a_file_that_does_not_set_it_counts_as_not_set(
        self, claude_settings: Path, body: str
    ):
        _write(claude_settings, body)
        assert account_dialog_disabled(claude_settings) is False
