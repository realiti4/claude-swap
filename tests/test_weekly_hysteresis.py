"""Regression tests for #619: per-window weeklyHysteresisPct room margin."""

from __future__ import annotations

import pytest

from claude_swap.autoswitch import AutoSwitchEngine
from claude_swap.lines import has_line_room, window_room_margin
from claude_swap.settings import (
    AutoSwitchSettings,
    load_settings,
    set_setting,
    unset_setting,
)


class _DummySwitcher:
    """Minimal switcher stub for exercising AutoSwitchEngine._rank_candidates."""

    def __init__(self, backup_root):
        self.backup_root = backup_root
        self.backup_dir = backup_root

    def set_poll_policy_inputs(self, *_args, **_kwargs):
        pass

    def _get_sequence_data(self):
        return {}

    def account_policies(self):
        return {}

    def switchable_account_numbers(self):
        return []


def _usage(
    *,
    h5: float,
    d7: float,
    d7_reset: str,
    h5_reset: str = "2026-12-06T16:00:00Z",
    scoped: list[dict] | None = None,
) -> dict:
    payload: dict = {
        "five_hour": {"pct": h5, "resets_at": h5_reset},
        "seven_day": {"pct": d7, "resets_at": d7_reset},
    }
    if scoped:
        payload["scoped"] = scoped
    return payload


class TestLinesWeeklyRoomMargin:
    def test_window_room_margin_defaults_to_hysteresis_when_unset(self):
        assert window_room_margin("5h", 10.0, None) == 10.0
        assert window_room_margin("7d", 10.0, None) == 10.0
        assert window_room_margin("Opus", 10.0, None) == 10.0

    def test_window_room_margin_applies_only_to_weekly_and_model_windows(self):
        assert window_room_margin("5h", 10.0, 5.0) == 10.0
        assert window_room_margin("7d", 10.0, 5.0) == 5.0
        assert window_room_margin("Opus", 10.0, 5.0) == 5.0

    def test_has_line_room_exact_issue_619_scenario(self):
        windows = [("5h", 0.0, None), ("7d", 93.0, None)]
        # Unset: room is 99 - 93 = 6 < 10 -> rejected.
        assert has_line_room(windows, 90.0, 10.0, weekly_threshold=99.0) is False
        # Separate weekly margin 5: 5h room 90 >= 10, 7d room 6 >= 5 -> accepted.
        assert (
            has_line_room(
                windows, 90.0, 10.0, weekly_threshold=99.0, weekly_hysteresis_pct=5.0
            )
            is True
        )

    def test_has_line_room_keeps_5h_strict_and_enforces_weekly_floor(self):
        # 5h has only 5 points under 90 -> still rejected even when weekly margin is 5.
        assert (
            has_line_room(
                [("5h", 85.0, None), ("7d", 20.0, None)],
                90.0,
                10.0,
                weekly_threshold=99.0,
                weekly_hysteresis_pct=5.0,
            )
            is False
        )
        # 7d has only 3 points under 99 -> rejected under weekly margin 5.
        assert (
            has_line_room(
                [("5h", 0.0, None), ("7d", 96.0, None)],
                90.0,
                10.0,
                weekly_threshold=99.0,
                weekly_hysteresis_pct=5.0,
            )
            is False
        )
        # No windows reported -> None.
        assert has_line_room([], 90.0, 10.0, weekly_threshold=99.0, weekly_hysteresis_pct=5.0) is None


class TestSettingsWeeklyHysteresis:
    def test_config_set_load_clamp_and_unset(self, tmp_path):
        assert load_settings(tmp_path).weekly_hysteresis_pct is None

        val = set_setting(tmp_path, "autoswitch.weeklyHysteresisPct", "5")
        assert val == 5.0
        assert load_settings(tmp_path).weekly_hysteresis_pct == 5.0

        assert unset_setting(tmp_path, "autoswitch.weeklyHysteresisPct") is True
        assert load_settings(tmp_path).weekly_hysteresis_pct is None

    def test_config_rejects_out_of_range_weekly_hysteresis(self, tmp_path):
        from claude_swap.settings import ConfigError

        with pytest.raises(ConfigError):
            set_setting(tmp_path, "autoswitch.weeklyHysteresisPct", "60")
        with pytest.raises(ConfigError):
            set_setting(tmp_path, "autoswitch.weeklyHysteresisPct", "-1")


class TestConsumeFirstWeeklyHysteresisRanking:
    def test_consume_first_uses_near_line_weekly_account_without_loosening_5h(self, tmp_path):
        now = 1796558400.0  # 2026-12-06T12:00:00Z
        # Active resets in 4 days; candidate 2 resets in 6h at 7d 93% (5h 0%);
        # candidate 3 resets in 5h at 5h 85% (7d 20%).
        usage = {
            "1": _usage(h5=10.0, d7=20.0, d7_reset="2026-12-10T12:00:00Z"),
            "2": _usage(h5=0.0, d7=93.0, d7_reset="2026-12-06T18:00:00Z"),
            "3": _usage(h5=85.0, d7=20.0, d7_reset="2026-12-06T17:00:00Z"),
        }
        headroom = {"1": 80.0, "2": 7.0, "3": 15.0}

        # Default (weekly_hysteresis_pct=None): neither candidate has 10 pts of room.
        default_settings = AutoSwitchSettings(
            threshold=90.0,
            weekly_threshold=99.0,
            hysteresis_pct=10.0,
            strategy="consume-first",
        )
        engine = AutoSwitchEngine(
            _DummySwitcher(tmp_path), on_event=lambda _e: None, settings=default_settings
        )
        ordered, _, _ = engine._rank_candidates(
            trigger="consume-first",
            consume_first=True,
            oauth_candidates=["2", "3"],
            no_return=None,
            usage=usage,
            headroom=headroom,
            current="1",
            active_headroom=80.0,
            settings=default_settings,
            now=now,
        )
        assert ordered == []

        # With weekly_hysteresis_pct=5.0: candidate 2 (7d 93%, room 6 >= 5) qualifies,
        # while candidate 3 (5h 85%, room 5 < 10) stays blocked.
        tuned = AutoSwitchSettings(
            threshold=90.0,
            weekly_threshold=99.0,
            hysteresis_pct=10.0,
            weekly_hysteresis_pct=5.0,
            strategy="consume-first",
        )
        engine_tuned = AutoSwitchEngine(
            _DummySwitcher(tmp_path), on_event=lambda _e: None, settings=tuned
        )
        ordered_tuned, _, _ = engine_tuned._rank_candidates(
            trigger="consume-first",
            consume_first=True,
            oauth_candidates=["2", "3"],
            no_return=None,
            usage=usage,
            headroom=headroom,
            current="1",
            active_headroom=80.0,
            settings=tuned,
            now=now,
        )
        assert ordered_tuned == ["2"]

    def test_consume_first_applies_weekly_hysteresis_to_per_model_windows(self, tmp_path):
        now = 1796558400.0
        usage = {
            "1": _usage(
                h5=10.0,
                d7=20.0,
                d7_reset="2026-12-10T12:00:00Z",
                scoped=[{"name": "Opus", "pct": 10.0, "resets_at": "2026-12-10T12:00:00Z"}],
            ),
            "2": _usage(
                h5=0.0,
                d7=50.0,
                d7_reset="2026-12-06T18:00:00Z",
                scoped=[{"name": "Opus", "pct": 93.0, "resets_at": "2026-12-06T18:00:00Z"}],
            ),
            "3": _usage(
                h5=0.0,
                d7=50.0,
                d7_reset="2026-12-06T17:00:00Z",
                scoped=[{"name": "Opus", "pct": 96.0, "resets_at": "2026-12-06T17:00:00Z"}],
            ),
        }
        headroom = {"1": 80.0, "2": 7.0, "3": 4.0}
        settings = AutoSwitchSettings(
            threshold=90.0,
            weekly_threshold=99.0,
            hysteresis_pct=10.0,
            weekly_hysteresis_pct=5.0,
            strategy="consume-first",
            model="Opus",
        )
        engine = AutoSwitchEngine(
            _DummySwitcher(tmp_path), on_event=lambda _e: None, settings=settings
        )
        ordered, _, _ = engine._rank_candidates(
            trigger="consume-first",
            consume_first=True,
            oauth_candidates=["2", "3"],
            no_return=None,
            usage=usage,
            headroom=headroom,
            current="1",
            active_headroom=80.0,
            settings=settings,
            now=now,
        )
        # Candidate 2 has Opus room 6 >= 5; candidate 3 has Opus room 3 < 5.
        assert ordered == ["2"]
