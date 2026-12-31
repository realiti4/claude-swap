"""Tests for the menu bar module.

These tests never import or run rumps/AppKit. They exercise the pure helpers
(settings store, title/label formatting, usage/snapshot adapters, log parsing)
only — the auto-switch engine itself lives in ``claude_swap.autoswitch`` and is
tested there.
"""

from __future__ import annotations

import datetime as _dt
import json
import plistlib
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

from claude_swap import app_bundle, menubar, oauth
from claude_swap.autoswitch import ErrorEvent
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.menubar import ENGINE_ERROR_REPEAT_S, should_surface_engine_error
from claude_swap.switcher import (
    USAGE_API_KEY,
    USAGE_RELOGIN_REQUIRED,
    ClaudeAccountSwitcher,
)
from tests.test_switcher import _TWO_ORGS, _managing, _rows


# --- notification identity -----------------------------------------------------

def test_notification_identity_creates_and_preserves_info_plist(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    executable.parent.mkdir()
    info = executable.parent / "Info.plist"
    info.write_bytes(plistlib.dumps({"ExistingKey": "kept"}))

    result = menubar.ensure_notification_identity(executable, platform="darwin")

    assert result == info
    data = plistlib.loads(info.read_bytes())
    assert data["CFBundleIdentifier"] == "com.claude-swap.menubar"
    assert data["CFBundleName"] == "claude-swap"
    assert data["ExistingKey"] == "kept"


def test_notification_identity_heals_corrupt_info_plist(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    executable.parent.mkdir()
    info = executable.parent / "Info.plist"
    # truncated XML plist: plistlib raises ExpatError, not InvalidFileException
    info.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict><key>CFBundle'
    )

    result = menubar.ensure_notification_identity(executable, platform="darwin")

    assert result == info
    data = plistlib.loads(info.read_bytes())
    assert data["CFBundleIdentifier"] == "com.claude-swap.menubar"
    assert data["CFBundleName"] == "claude-swap"
    assert not (executable.parent / "Info.plist.tmp").exists()


def test_notification_identity_is_noop_off_macos(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    assert menubar.ensure_notification_identity(
        executable, platform="linux"
    ) is None
    assert not (executable.parent / "Info.plist").exists()


# --- settings ------------------------------------------------------------------

def test_settings_defaults_when_file_missing(tmp_path: Path):
    s = menubar.MenuBarSettings.load(tmp_path / "nope.json")
    assert s.show_account_name is True
    assert s.title_pct == "both"
    assert s.refresh_interval == 60
    assert s.auto_switch_enabled is False


def test_settings_round_trip(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    original = menubar.MenuBarSettings(
        show_account_name=False,
        title_pct="5h",
        refresh_interval=300,
        auto_switch_enabled=True,
    )
    original.save(path)
    loaded = menubar.MenuBarSettings.load(path)
    assert loaded == original


def test_settings_save_is_atomic(tmp_path: Path, monkeypatch):
    # The CLI and the running menu bar share this file, and load() reads a
    # torn write as defaults (auto-switch off), so save() must not truncate
    # in place.
    calls = []
    monkeypatch.setattr(
        menubar, "atomic_write_text", lambda path, text, **kw: calls.append((path, kw))
    )
    path = tmp_path / "menubar_settings.json"
    menubar.MenuBarSettings(auto_switch_enabled=True).save(path)
    assert calls == [(path, {"mode": 0o600})]


def test_settings_corrupt_file_falls_back_to_defaults(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text("{ this is not json", encoding="utf-8")
    s = menubar.MenuBarSettings.load(path)
    assert s == menubar.MenuBarSettings()


def test_settings_ignores_unknown_and_bad_types(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text(
        json.dumps(
            {"refresh_interval": "fast", "bogus": 1, "show_account_name": False}
        ),
        encoding="utf-8",
    )
    s = menubar.MenuBarSettings.load(path)
    # bad-typed refresh_interval falls back to default; valid bool is kept
    assert s.refresh_interval == 60
    assert s.show_account_name is False


_USAGE = {
    "five_hour": {"pct": 42.0},
    "seven_day": {"pct": 18.0},
    "spend": {"pct": 30.0, "used": 3.0, "limit": 10.0},
}


# --- usage display helpers -----------------------------------------------------

def test_tightest_pct_uses_max_window():
    assert menubar.tightest_pct(_USAGE) == 42.0


def test_tightest_pct_none_for_non_dict_or_empty():
    assert menubar.tightest_pct("no credentials") is None
    assert menubar.tightest_pct(None) is None
    assert menubar.tightest_pct({"spend": {"pct": 90.0}}) is None  # no 5h/7d


def test_usage_summary_dict():
    assert menubar.usage_summary(_USAGE) == "5h 42% · 7d 18% · $ 30%"


def test_usage_summary_partial_windows():
    assert menubar.usage_summary({"five_hour": {"pct": 5.0}}) == "5h 5%"


def test_usage_summary_includes_scoped_model_limits():
    # Per-model weekly limits (e.g. Fable) come through as usage["scoped"], after
    # 5h/7d and before spend.
    usage = {
        "five_hour": {"pct": 82.0},
        "seven_day": {"pct": 12.0},
        "scoped": [{"name": "Fable", "pct": 4.0}],
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage) == "5h 82% · 7d 12% · Fable 4% · $ 30%"


def test_usage_summary_leads_with_a_probe_rejection():
    usage = {
        "five_hour": {"pct": 20.0},
        "seven_day": {"pct": 30.0},
        "rejected": {
            "retry_after_s": 3600.0,
            "resets_at": _dt.datetime.fromtimestamp(
                _NOW + 3600, tz=_dt.timezone.utc
            ).isoformat(),
        },
    }
    assert menubar.usage_summary(usage, _NOW) == "rejected (!) (1h 0m) · 5h 20% · 7d 30%"


def test_usage_summary_scoped_over_limit_marker():
    usage = {"scoped": [{"name": "Fable", "pct": 100.0}]}
    assert menubar.usage_summary(usage) == "Fable 100% (!)"


def test_usage_summary_scoped_multiple_and_countdown():
    usage = {
        "scoped": [
            {"name": "Fable", "pct": 4.0, "resets_at": _iso(2 * 3600)},
            {"name": "Opus", "pct": 55.0},
        ],
    }
    assert menubar.usage_summary(usage, _NOW) == "Fable 4% (2h 0m) · Opus 55%"


def test_usage_summary_string_sentinel_passthrough():
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_usage_summary_none():
    assert menubar.usage_summary(None) == "usage unavailable"


def test_usage_summary_seven_day_ahead_of_pace_marker():
    # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
    usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(6 * 86400)}}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert out == "7d 50% (ahead) (6d 0h)"


def test_usage_summary_five_hour_never_shows_pace_marker():
    usage = {"five_hour": {"pct": 90.0, "resets_at": _iso(4 * 3600)}}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert "ahead" not in out


def test_usage_summary_scoped_ahead_of_pace_marker():
    usage = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": _iso(6 * 86400)}]}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert out == "Fable 50% (ahead) (6d 0h)"


def test_usage_summary_maxed_scoped_marker_wins_over_pace():
    # At/over the limit shows "(!)" — the more urgent signal — not "(ahead)".
    usage = {"scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso(6 * 86400)}]}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert "(!)" in out
    assert "ahead" not in out


def test_usage_summary_no_pace_marker_without_fetched_at():
    usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(6 * 86400)}}
    out = menubar.usage_summary(usage, _NOW)
    assert "ahead" not in out


def test_usage_summary_no_pace_marker_on_a_window_past_its_reset():
    # The stored 95% describes the week that ended (stale cache, not refetched
    # since the reset): no figure, so nothing to call ahead of pace.
    usage = {"seven_day": {"pct": 95.0, "resets_at": _iso(-3 * 86400)}}
    assert menubar.usage_summary(usage, _NOW, fetched_at=_NOW - 4 * 86400) == "7d ?"


def test_usage_summary_scoped_no_marker_on_a_window_past_its_reset():
    # Neither "(ahead)" nor the at-limit "(!)" outlives the window it was read in.
    for pct in (95.0, 100.0):
        usage = {"scoped": [{"name": "Fable", "pct": pct, "resets_at": _iso(-3 * 86400)}]}
        assert menubar.usage_summary(usage, _NOW, fetched_at=_NOW - 4 * 86400) == "Fable ?"


def test_format_account_label():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_with_alias():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, alias="dev")
    assert label == "2  dev  (loc@papaya.asia)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_disabled_marker():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, disabled=True)
    assert label == "2  loc@papaya.asia  (disabled)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_due():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now + 5 * 86400 + 12 * 3600
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · re-login in 5d 12h"


def test_format_account_label_login_not_due_yet_says_nothing():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now + 23 * 86400
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_unknown_says_nothing():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, login_expires_at=None)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_past():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now - 60
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · re-login needed"


def test_format_account_label_quarantined_row_already_says_it():
    # The sentinel text is the row's usage summary; no second "re-login".
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED],
        now=now, login_expires_at=now - 60, quarantined=True,
    )
    assert label == "2  loc@papaya.asia  re-login needed"


def test_format_account_label_usage_unavailable_still_carries_the_note():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", None, now=now, login_expires_at=now + 5 * 3600 + 7 * 60
    )
    assert label == "2  loc@papaya.asia  usage unavailable · re-login in 5h 7m"


# --- usage logging -------------------------------------------------------------

def test_format_usage_log_full():
    usage = {
        "five_hour": {"pct": 35.0, "clock": "06:59"},
        "seven_day": {"pct": 55.0, "clock": "Jun 29 21:59"},
    }
    assert menubar.format_usage_log("a@x.com", usage) == (
        "usage a@x.com: 5h 35% (resets 06:59) · 7d 55% (resets Jun 29 21:59)"
    )


def test_format_usage_log_without_clock():
    usage = {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 12.0}}
    assert menubar.format_usage_log("a@x.com", usage) == "usage a@x.com: 5h 0% · 7d 12%"


def test_format_usage_log_partial_window():
    usage = {"seven_day": {"pct": 12.0, "clock": "Jul 3"}}
    assert menubar.format_usage_log("a@x.com", usage) == "usage a@x.com: 7d 12% (resets Jul 3)"


def test_format_usage_log_none_when_no_numeric_window():
    assert menubar.format_usage_log("a@x.com", None) is None
    assert menubar.format_usage_log("a@x.com", "rate limited") is None
    assert menubar.format_usage_log("a@x.com", {"spend": {"pct": 5.0}}) is None


def test_usage_log_key_ignores_clock_tracks_pct():
    u1 = {"five_hour": {"pct": 35.0, "clock": "06:59"}, "seven_day": {"pct": 55.0}}
    u2 = {"five_hour": {"pct": 35.0, "clock": "07:59"}, "seven_day": {"pct": 55.0}}
    u3 = {"five_hour": {"pct": 36.0}, "seven_day": {"pct": 55.0}}
    assert menubar._usage_log_key(u1) == menubar._usage_log_key(u2)  # clock-only change
    assert menubar._usage_log_key(u1) != menubar._usage_log_key(u3)  # pct change
    assert menubar._usage_log_key(None) == (None, None)


# --- title ---------------------------------------------------------------------

def test_format_title_flags_a_rejected_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    usage = {**_USAGE, "rejected": {"retry_after_s": None, "resets_at": None}}
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ loc · rejected (!) · 42%"


def test_format_title_name_and_5h():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42%"


def test_format_title_prefers_alias_over_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s, alias="dev") == "⇄ dev"


def test_format_title_name_only_when_pct_off():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc"


def test_format_title_5h_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42%"


def test_format_title_7d_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 18%"


def test_format_title_both_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42% · 18%"


def test_format_title_both_windows_with_name():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42% · 18%"


def test_format_title_icon_only_when_off():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄"


def test_format_title_scoped_appends_model_limits():
    # title_pct="off" + title_scoped gives a title tracking only the scoped model
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off", title_scoped=True)
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ loc · Fable 55%"


def test_format_title_scoped_after_windows_multiple_models():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both", title_scoped=True)
    usage = {
        **_USAGE,
        "scoped": [{"name": "Fable", "pct": 55.0}, {"name": "Opus", "pct": 7.0}],
    }
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ 42% · 18% · Fable 55% · Opus 7%"


def test_format_title_scoped_off_by_default():
    # default settings ignore scoped windows entirely
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    assert not s.title_scoped
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄"


def test_format_title_icon_only_when_no_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title(None, None, s) == "⇄"


def test_format_title_truncates_long_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    title = menubar.format_title("averylonglocalpart@example.com", None, s)
    assert title == "⇄ averylonglo*"  # 12 chars: 11 letters + asterisk marker


def test_format_title_both_drops_unavailable_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", "no credentials", s) == "⇄"


def test_format_title_both_keeps_available_window():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    # only 5h present -> 7d dropped, no trailing separator
    assert menubar.format_title("loc@x.com", {"five_hour": {"pct": 9.0}}, s) == "⇄ 9%"


def test_format_title_and_summary_with_a_null_five_hour_window():
    # Ultra accounts have no 5-hour limit; the usage API reports the window as null.
    usage = oauth.build_usage_result({"five_hour": None, "seven_day": {"utilization": 25.0}})
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", usage, s) == "⇄ 25%"
    assert menubar.usage_summary(usage) == "7d 25%"


# --- reset-time helpers --------------------------------------------------------

def test_resets_at_ts_orders_and_handles_missing():
    early = {"resets_at": "2026-06-24T07:00:00+00:00"}
    late = {"resets_at": "2026-06-26T07:00:00+00:00"}
    assert menubar._resets_at_ts(early) < menubar._resets_at_ts(late)
    assert menubar._resets_at_ts({"pct": 5.0}) == float("inf")   # no resets_at
    assert menubar._resets_at_ts({"resets_at": "garbage"}) == float("inf")
    assert menubar._resets_at_ts(None) == float("inf")


_NOW = 1_000_000.0


def _iso(delta_s):  # ISO-8601 for _NOW + delta_s, UTC
    return _dt.datetime.fromtimestamp(_NOW + delta_s, _dt.timezone.utc).isoformat()


def test_live_countdown_formats_from_resets_at():
    assert menubar._live_countdown({"resets_at": _iso(9 * 3600 + 5 * 60)}, _NOW) == "9h 5m"
    assert menubar._live_countdown({"resets_at": _iso(86400 + 19 * 3600)}, _NOW) == "1d 19h"
    assert menubar._live_countdown({"resets_at": _iso(34 * 60)}, _NOW) == "34m"


def test_live_countdown_none_when_passed_or_missing():
    assert menubar._live_countdown({"resets_at": _iso(-60)}, _NOW) is None   # already reset
    assert menubar._live_countdown({"pct": 5.0}, _NOW) is None               # no resets_at
    assert menubar._live_countdown("no credentials", _NOW) is None


def test_usage_summary_live_countdown_from_resets_at():
    usage = {
        "five_hour": {"pct": 42.0, "resets_at": _iso(2 * 3600 + 33 * 60)},
        "seven_day": {"pct": 18.0, "resets_at": _iso(86400 + 19 * 3600)},
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 42% (2h 33m) · 7d 18% (1d 19h) · $ 30%"


def test_usage_summary_omits_countdown_when_missing():
    usage = {"five_hour": {"pct": 53.0}, "seven_day": {"pct": 8.0}}
    assert menubar.usage_summary(usage, _NOW) == "5h 53% · 7d 8%"


# --- switch-history log parsing ------------------------------------------------

_SWITCH_LOG = (
    "2026-06-27 00:57:50,178 - INFO - Switched from account 1 to 3\n"
    "2026-06-27 02:06:21,302 - INFO - usage a@x.com: 5h 10%\n"
    "2026-06-27 02:10:00,000 - INFO - Switched from account 3 to 1\n"
)


def test_parse_switch_history_most_recent_first():
    assert menubar.parse_switch_history(_SWITCH_LOG) == [
        "3 → 1   2026-06-27 02:10",
        "1 → 3   2026-06-27 00:57",
    ]


def test_parse_switch_history_respects_limit():
    lines = "\n".join(
        f"2026-06-27 0{i}:00:00,000 - INFO - Switched from account 1 to 2"
        for i in range(1, 6)
    )
    out = menubar.parse_switch_history(lines, limit=2)
    assert len(out) == 2
    assert out[0] == "1 → 2   2026-06-27 05:00"  # newest first


def test_parse_switch_history_empty_or_no_matches():
    assert menubar.parse_switch_history("") == []
    assert menubar.parse_switch_history("nothing relevant here") == []


# --- snapshot adapter (fakes for AccountsSnapshot / UsageEntry) -----------------

class _FakeEntry:
    def __init__(self, sentinel=None, last_good=None, fetched_at=None):
        self.sentinel = sentinel
        self.last_good = last_good
        self.fetched_at = fetched_at


def test_menu_account_session_cap():
    from tests.test_tui import make_account, make_entry
    from tests.test_tui_policy_display import with_policy

    account = with_policy(make_account(2, entry=make_entry(81)), session_cap=80)
    snapshot = menubar._adapt_snapshot(_FakeSnap([account]))
    label = menubar.format_account_label(
        2, account.email, None, cap_badge=snapshot["cap_badges"]["2"]
    )
    assert "at 5h cap 80%" in label


class _FakeAcct:
    def __init__(
        self, number, email, is_active, usage, alias="", disabled=False, login_expires_at=None
    ):
        self.number = number
        self.email = email
        self.is_active = is_active
        self.usage = usage
        self.alias = alias
        self.disabled = disabled
        self.login_expires_at = login_expires_at
        from claude_swap.models import AccountPolicy

        self.policy = AccountPolicy()
        self.row = {"email": email}


class _FakeSnap:
    def __init__(self, accounts):
        self.accounts = accounts


@pytest.mark.parametrize("moved", [True, False], ids=["moved", "unchanged"])
def test_remove_acts_on_the_row_of_its_menu_item(temp_home, monkeypatch, moved):
    """The snapshot is replaced under a drawn menu: the slot holds another
    account by the pick, and a third while the dialog is open."""
    switcher = _managing(_TWO_ORGS)
    apps, alerts = [], []

    class App:
        def __init__(self, *_args, **_kwargs):
            self.menu = MagicMock()

        def run(self):
            apps.append(self)

    def redraw():
        apps[0].snapshot = menubar._adapt_snapshot(
            switcher.accounts_snapshot(fetch=set())
        )

    def alert(title=None, message="", **_kwargs):
        alerts.append(message)
        if moved and title == "Remove account":
            ClaudeAccountSwitcher().add_account_from_token(
                "tok-c", "c@x.com", slot=2, assume_yes=True
            )
            redraw()
        return 1

    rumps = MagicMock(App=App, alert=alert)
    rumps.rumps.NSApp = object()
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setitem(sys.modules, "AppKit", MagicMock())
    monkeypatch.setattr(app_bundle, "maybe_reexec", lambda _dir: None)
    monkeypatch.setattr(app_bundle, "in_bundle", lambda: True)
    monkeypatch.setattr(menubar, "threading", MagicMock())  # no refresh worker
    menubar.run(switcher)
    redraw()
    rumps.MenuItem.reset_mock()
    apps[0]._remove_menu(rumps)
    pick = next(
        item.kwargs["callback"]
        for item in rumps.MenuItem.call_args_list
        if item.args[0].startswith("2  ")
    )
    if moved:
        ClaudeAccountSwitcher().swap_accounts("1", "2")
        redraw()
    apps[0].refresh_async = MagicMock()

    pick(None)

    # After a refusal too.
    apps[0].refresh_async.assert_called_once_with()
    assert alerts[0].startswith("Remove account 2 (me@x.com [org-two])?")
    if moved:
        assert (
            "Slot 2 now holds c@x.com [personal]; it held me@x.com [org-two]"
            in alerts[-1]
        )
        assert sorted(_rows(switcher)) == ["1", "2"]
    else:
        assert len(alerts) == 1
        assert sorted(_rows(switcher)) == ["1"]


def test_account_display_usage_sentinel_note_last_good_or_none():
    assert menubar._account_display_usage(
        _FakeEntry(sentinel=USAGE_API_KEY)
    ) == menubar.SENTINEL_NOTES[USAGE_API_KEY]
    lg = {"five_hour": {"pct": 5.0}}
    assert menubar._account_display_usage(_FakeEntry(last_good=lg)) == lg
    assert menubar._account_display_usage(_FakeEntry()) is None


def test_adapt_snapshot_shape_and_active_selection():
    # _adapt_snapshot is a pure transform of an AccountsSnapshot (the fetch
    # pacing now lives in SnapshotSource, tested separately).
    lg = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 20.0}}
    accts = [
        _FakeAcct(
            "1", "a@x.com", True, _FakeEntry(last_good=lg, fetched_at=123.0), login_expires_at=456.0
        ),
        _FakeAcct(
            "2", "b@x.com", False, _FakeEntry(sentinel=USAGE_API_KEY), disabled=True
        ),
        _FakeAcct(
            "3", "c@x.com", False, _FakeEntry(sentinel=USAGE_RELOGIN_REQUIRED)
        ),
    ]
    snap = menubar._adapt_snapshot(_FakeSnap(accts))
    assert snap["active_email"] == "a@x.com"
    assert snap["active_usage"] == lg
    assert snap["active_alias"] == ""
    # (num, email, is_active, display_usage, last_good, alias, disabled, fetched_at, login_expires_at, quarantined)
    assert snap["accounts"][0] == ("1", "a@x.com", True, lg, lg, "", False, 123.0, 456.0, False)
    # sentinel account: display is the human note, last_good/fetched_at are None; disabled carried through
    assert snap["accounts"][1] == (
        "2", "b@x.com", False, menubar.SENTINEL_NOTES[USAGE_API_KEY], None, "", True, None, None, False,
    )
    # the re-login sentinel is the one that marks the account quarantined
    assert snap["accounts"][2][9] is True


def test_adapt_snapshot_empty():
    assert menubar._adapt_snapshot(_FakeSnap([])) == menubar.EMPTY_SNAPSHOT


def test_a_newly_named_account_invalidates_the_snapshot_before_the_refresh(
    tmp_path, monkeypatch
):
    """The config file naming another account is not among the stamps the
    snapshot source watches, so the refresh it starts has to say so."""
    apps = []

    class App:
        def __init__(self, *args, **kwargs):
            self.menu = MagicMock()

        def run(self):
            apps.append(self)

    rumps = MagicMock()
    rumps.App = App
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setitem(sys.modules, "AppKit", MagicMock())
    monkeypatch.setattr("claude_swap.app_bundle.maybe_reexec", lambda _dir: None)
    monkeypatch.setattr("claude_swap.app_bundle.in_bundle", lambda: True)
    monkeypatch.setattr(menubar.launch_agent, "write_worker_stamp", lambda _dir: None)
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: None)
    source = MagicMock()
    monkeypatch.setattr(
        "claude_swap.snapshot_source.SnapshotSource", lambda _switcher: source
    )
    monkeypatch.setattr(menubar.threading, "Thread", MagicMock())  # no worker
    config = tmp_path / ".claude.json"
    config.write_text("{}")
    switcher = MagicMock()
    switcher.backup_dir = tmp_path
    switcher._get_claude_config_path.return_value = config
    switcher._get_current_account.return_value = ("b@example.com", "")

    menubar.run(switcher)
    app = apps[0]
    order = MagicMock()
    order.attach_mock(source.invalidate, "invalidate")
    app.refresh_async = order.refresh
    app._refreshing = False
    app._detect_active_change()
    assert [c[0] for c in order.mock_calls] == ["invalidate", "refresh"]


def test_take_worker_snapshot_bypasses_store_only_on_explicit_refresh():
    calls = []

    class _FakeSource:
        def take(self, *, full=False, store_only=False):
            calls.append((full, store_only))
            return _FakeSnap([])

    source = _FakeSource()
    _, store_only = menubar._take_worker_snapshot(
        source, full=False, has_engine=True
    )
    assert store_only is True
    assert calls[-1] == (False, True)

    _, store_only = menubar._take_worker_snapshot(
        source, full=True, has_engine=True
    )
    assert store_only is False
    assert calls[-1] == (True, False)

    _, store_only = menubar._take_worker_snapshot(
        source, full=False, has_engine=False
    )
    assert store_only is False
    assert calls[-1] == (False, False)


# --- quit waits for the background threads -------------------------------------

class _HeldEngine:
    """An engine whose thread ends only when the test says so, stopped or not."""

    built: list = []

    def __init__(self, *_args, **_kwargs):
        self.release = threading.Event()
        self.ended = False
        self.built.append(self)

    def run_loop(self):
        self.release.wait(10)
        self.ended = True

    def stop(self):
        pass


def _app_with_real_threads(tmp_path, monkeypatch):
    """The app ``menubar.run`` builds over a stand-in rumps, its worker idle."""
    apps = []

    class App:
        def __init__(self, *_args, **_kwargs):
            self.menu = MagicMock()

        def run(self):
            apps.append(self)

    monkeypatch.setitem(sys.modules, "rumps", MagicMock(App=App))
    monkeypatch.setitem(sys.modules, "AppKit", MagicMock())
    monkeypatch.setattr(app_bundle, "maybe_reexec", lambda _dir: None)
    monkeypatch.setattr(app_bundle, "in_bundle", lambda: True)
    monkeypatch.setattr(menubar, "launch_agent", MagicMock())
    monkeypatch.setattr(menubar, "framework_build_warning", lambda: None)
    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", _HeldEngine)
    _HeldEngine.built = []
    switcher = MagicMock()
    switcher.backup_dir = tmp_path
    with monkeypatch.context() as m:
        m.setattr(menubar.threading, "Thread", MagicMock())  # no first refresh
        menubar.run(switcher)
    app = apps[0]
    app._worker = lambda *_args: None
    app._refreshing = False
    app.refresh_async()
    return app


@pytest.mark.parametrize("restarts", [0, 1], ids=["running", "replaced"])
def test_quit_waits_for_every_engine_thread(tmp_path, monkeypatch, restarts):
    """A tick can hold a posted refresh grant, and the threads are daemons."""
    app = _app_with_real_threads(tmp_path, monkeypatch)
    app._start_engine()
    for _ in range(restarts):
        app._restart_engine()
    engines = list(_HeldEngine.built)
    at_quit = []
    sys.modules["rumps"].quit_application.side_effect = (
        lambda: at_quit.append([e.ended for e in engines])
    )
    # The replaced engine's tick is the last to end.
    timers = [
        threading.Timer(0.3 - 0.2 * i, e.release.set) for i, e in enumerate(engines)
    ]
    for timer in timers:
        timer.start()

    app.on_quit(None)

    assert at_quit == [[True] * (restarts + 1)]
    app.switcher._logger.warning.assert_not_called()


def test_quit_waits_for_the_refresh_worker(tmp_path, monkeypatch):
    app = _app_with_real_threads(tmp_path, monkeypatch)
    release, ended = threading.Event(), []
    app._worker = lambda *_args: (release.wait(10), ended.append(True))
    app._refreshing = False
    app.refresh_async()
    at_quit = []
    sys.modules["rumps"].quit_application.side_effect = (
        lambda: at_quit.append(list(ended))
    )
    threading.Timer(0.2, release.set).start()

    app.on_quit(None)

    assert at_quit == [[True]]


def test_quit_gives_up_on_a_thread_that_never_ends(tmp_path, monkeypatch):
    wait = 0.5
    monkeypatch.setattr(menubar, "QUIT_WAIT_S", wait, raising=False)
    app = _app_with_real_threads(tmp_path, monkeypatch)
    app._start_engine()
    for _ in range(9):
        app._restart_engine()
    engines = list(_HeldEngine.built)
    try:
        started = time.monotonic()
        app.on_quit(None)
        elapsed = time.monotonic() - started
        # One wait for all the threads together, not one for each.
        assert elapsed < len(engines) * wait / 2
        assert not any(e.ended for e in engines)
        sys.modules["rumps"].quit_application.assert_called_once_with()
        app.switcher._logger.warning.assert_called_once()
    finally:
        for engine in engines:
            engine.release.set()


# --- a window whose recorded reset has passed (issue #376) ---------------------

def test_usage_summary_shows_no_figure_for_a_window_past_its_reset():
    # The report's reading: the 5h window is over, the weekly one still open.
    usage = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(-43 * 3600)},
        "seven_day": {"pct": 22.0, "resets_at": _iso(3 * 86400)},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h ? · 7d 22% (3d 0h)"


def test_usage_summary_does_not_project_a_passed_weekly_reset():
    # No 0% and no next reset worked out from a 7-day cadence: nothing has
    # been read since the reset, so nothing is claimed about the new week.
    usage = {
        "five_hour": {"pct": 10.0},
        "seven_day": {"pct": 95.0, "resets_at": _iso(-86400)},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 10% · 7d ?"
    weeks_ago = {"seven_day": {"pct": 80.0, "resets_at": _iso(-10 * 86400)}}
    assert menubar.usage_summary(weeks_ago, _NOW) == "7d ?"


def test_usage_summary_passed_from_the_reset_instant_on():
    at_reset = {"five_hour": {"pct": 53.0, "resets_at": _iso(0)}}
    assert menubar.usage_summary(at_reset, _NOW) == "5h ?"
    a_minute_left = {"five_hour": {"pct": 53.0, "resets_at": _iso(60)}}
    assert menubar.usage_summary(a_minute_left, _NOW) == "5h 53% (1m)"


def test_measured_zero_and_missing_window_are_not_a_passed_reset():
    # A measured 0% is a figure, and a window the account lacks has no row;
    # neither is the "?" of a window whose reset has passed.
    usage = {"seven_day": {"pct": 0.0, "resets_at": _iso(6 * 86400)}}
    assert menubar.usage_summary(usage, _NOW) == "7d 0% (6d 0h)"
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ 0%"


def test_format_title_keeps_each_figure_in_place_past_a_reset():
    # The title tells 5h from 7d by position alone, so a window past its
    # reset leaves a placeholder instead of closing the gap.
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    five_passed = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(-43 * 3600)},
        "seven_day": {"pct": 22.0, "resets_at": _iso(3 * 86400)},
    }
    assert menubar.format_title("a@x.com", five_passed, s, _NOW) == "⇄ ? · 22%"
    weekly_passed = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(3600)},
        "seven_day": {"pct": 95.0, "resets_at": _iso(-86400)},
    }
    assert menubar.format_title("a@x.com", weekly_passed, s, _NOW) == "⇄ 19% · ?"


def test_format_title_scoped_past_its_reset():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off", title_scoped=True)
    usage = {"scoped": [
        {"name": "Fable", "pct": 100.0, "resets_at": _iso(-86400)},
        {"name": "Opus", "pct": 7.0, "resets_at": _iso(86400)},
    ]}
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ Fable ? · Opus 7%"


def test_format_title_fills_the_7d_slot_from_a_scoped_window_without_seven_day():
    # Team/Enterprise seats: seven_day is null, the only weekly limit is scoped (#476).
    usage = oauth.build_usage_result({
        "five_hour": {"utilization": 39.0},
        "seven_day": None,
        "limits": [{
            "kind": "weekly_scoped", "group": "weekly", "percent": 4,
            "scope": {"model": {"display_name": "Fable"}},
        }],
    })
    both = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title("office@x.com", usage, both) == "⇄ office · 39% · Fable 4%"
    weekly = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("office@x.com", usage, weekly) == "⇄ Fable 4%"


def test_format_title_scoped_stand_in_picks_the_fullest_window_still_running():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    usage = {"scoped": [
        {"name": "Fable", "pct": 100.0, "resets_at": _iso(-86400)},
        {"name": "Opus", "pct": 30.0, "resets_at": _iso(86400)},
        {"name": "Sonnet", "pct": 12.0, "resets_at": _iso(86400)},
    ]}
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ Opus 30%"


def test_format_title_scoped_stand_in_not_used_when_seven_day_exists_or_scoped_shown():
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("a@x.com", usage, s) == "⇄ 18%"
    no_weekly = {"five_hour": {"pct": 9.0}, "scoped": [{"name": "Fable", "pct": 55.0}]}
    shown = menubar.MenuBarSettings(show_account_name=False, title_pct="both", title_scoped=True)
    assert menubar.format_title("a@x.com", no_weekly, shown) == "⇄ 9% · Fable 55%"


# --- run() app glue ------------------------------------------------------------

def test_run_without_rumps_raises_clean_error(monkeypatch):
    """A missing menubar extra surfaces as ClaudeSwitchError, not a traceback.

    The module is import-safe without rumps, so the CLI's ImportError guard
    around ``from claude_swap.menubar import run`` can never fire — the import
    failure happens inside ``run()``. Blocking the import (a ``None`` entry in
    ``sys.modules`` makes ``import rumps`` raise) checks that ``run()`` turns
    it into the error type the CLI renders with the install hint.
    """
    monkeypatch.setitem(sys.modules, "rumps", None)
    with pytest.raises(ClaudeSwitchError, match=r"claude-swap\[menubar\]"):
        menubar.run(switcher=None)


class TestFrameworkBuildWarning:
    """The menu bar draws nothing from a framework build on macOS 26.

    See #310. The interpreter *version* is not the variable — measured with the
    same bare rumps app, Homebrew 3.14.6 and 3.10.21 (both framework) draw
    nothing while uv-managed 3.14.7 and 3.13.15 (neither framework) draw.
    Nothing here can fix that; these tests are about the warning, not the icon.
    """

    def test_silent_on_a_build_that_draws(self):
        assert menubar.framework_build_warning("", "uv", "26.6.2") is None

    def test_silent_on_macos_where_framework_builds_still_draw(self):
        # The evidence is a framework build *on macOS 26*. Warning on 14 or 15
        # would nag every Homebrew user on every launch, and in the service log
        # on every restart, about something that works there.
        assert menubar.framework_build_warning("Python", "uv", "15.7") is None
        assert menubar.framework_build_warning("Python", "uv", "14.2") is None

    def test_warns_from_macos_26_onwards(self):
        assert menubar.framework_build_warning("Python", "uv", "26.0") is not None
        assert menubar.framework_build_warning("Python", "uv", "27.1") is not None

    def test_unreadable_macos_version_stays_quiet(self):
        assert menubar.framework_build_warning("Python", "uv", "") is None

    def test_the_wording_does_not_overclaim(self):
        # An observation on one machine that has also been seen to behave
        # otherwise; "observed" is what the evidence supports.
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "observed" in msg

    def test_warns_on_a_framework_build(self):
        assert menubar.framework_build_warning("Python", "uv", "26.6.2") is not None

    def test_the_version_is_not_the_gate(self):
        # A framework build warns whatever the version; a non-framework one
        # never does. Keying on version_info was the original mistake here.
        assert menubar.framework_build_warning("Python", None, "26.6.2") is not None
        assert menubar.framework_build_warning("", None, "26.6.2") is None

    def test_uv_gets_a_uv_remedy(self):
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "--managed-python" in msg

    def test_pipx_is_not_handed_a_uv_command(self):
        # `uv tool install --force` would overwrite pipx's own executable.
        msg = menubar.framework_build_warning("Python", "pipx", "26.6.2")
        assert "uv tool install" not in msg
        assert "pipx install" in msg

    def test_unknown_install_method_still_says_what_to_aim_for(self):
        msg = menubar.framework_build_warning("Python", None, "26.6.2")
        assert "non-framework" in msg

    def test_the_warning_names_the_silence(self):
        # The symptom is that everything looks healthy, so say so.
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "logs nothing" in msg


# --- engine errors must not vanish -------------------------------------------
#
# The hosted auto-switch engine reports a failed tick as an ErrorEvent. The
# menu bar dropped those: nothing in the log, nothing on screen. Field case —
# every tick's switch raised "Current account credential is empty" for two
# days while the icon sat there looking healthy.


def test_engine_error_is_surfaced_the_first_time():
    ev = ErrorEvent(message="Current account credential is empty")
    assert should_surface_engine_error(ev, {}, now=1000.0) is True


def test_engine_error_repeating_every_tick_is_not_a_notification_storm():
    ev = ErrorEvent(message="Current account credential is empty")
    seen: dict = {}
    assert should_surface_engine_error(ev, seen, now=1000.0) is True
    assert should_surface_engine_error(ev, seen, now=1060.0) is False


def test_engine_error_resurfaces_after_the_quiet_period():
    ev = ErrorEvent(message="Current account credential is empty")
    seen: dict = {}
    should_surface_engine_error(ev, seen, now=1000.0)
    assert should_surface_engine_error(ev, seen, now=1000.0 + ENGINE_ERROR_REPEAT_S) is True


def test_two_alternating_engine_errors_are_each_limited():
    a = ErrorEvent(message="Current account credential is empty")
    b = ErrorEvent(message="Claude config file not found")
    seen: dict = {}
    surfaced = [
        should_surface_engine_error(ev, seen, now=1000.0 + 60 * i)
        for i, ev in enumerate([a, b, a, b, a, b])
    ]
    assert surfaced == [True, True, False, False, False, False]


def test_engine_errors_differing_only_in_numbers_are_one_error():
    seen: dict = {}
    first = ErrorEvent(message="LockError: lock held by pid 4242 for 31s")
    later = ErrorEvent(message="LockError: lock held by pid 4243 for 92s")
    assert should_surface_engine_error(first, seen, now=1000.0) is True
    assert should_surface_engine_error(later, seen, now=1060.0) is False


def test_engine_errors_differing_only_in_their_session_lines_are_one_error():
    """The lines after the first describe running sessions, whose status and
    age change between ticks."""
    seen: dict = {}
    first = ErrorEvent(message="Refused.\n  PID 4242  ~/app  (CLI, idle, started 5m ago)")
    later = ErrorEvent(message="Refused.\n  PID 4242  ~/app  (CLI, busy, started 1h ago)")
    assert should_surface_engine_error(first, seen, now=1000.0) is True
    assert should_surface_engine_error(later, seen, now=1060.0) is False


def test_engine_error_table_is_pruned():
    seen: dict = {}
    for i in range(50):
        should_surface_engine_error(
            ErrorEvent(message=f"error kind {chr(65 + i % 26)}{i}"), seen, now=0.0
        )
    should_surface_engine_error(ErrorEvent(message="x"), seen, now=ENGINE_ERROR_REPEAT_S)
    assert list(seen) == ["x"]



# --- sentinel rows: the state, not the remedy ---------------------------------


def test_menu_note_keeps_the_state_and_drops_the_remedy():
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED

    note = menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED]
    assert "cswap login" in note, "premise: the note carries a remedy"
    assert menubar.menu_note(note) == "re-login needed"


def test_the_relogin_tooltip_names_the_account_to_sign_in_again():
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED
    from claude_swap.usage_store import UsageEntry

    note = menubar._account_display_usage(
        UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED), 4
    )
    assert note.endswith("run: cswap login 4")
    assert menubar.menu_note(note) == "re-login needed"


def test_the_login_command_runs_cswap_login_and_only_that(tmp_path):
    """The script a terminal opens for the menu bar's sign-in entry: the
    resolved program, quoted, with ``login``."""
    path = menubar.write_login_command(
        tmp_path, ["/Users/some one/.local/bin/cswap"]
    )

    assert path == tmp_path / "login.command"
    assert path.read_text(encoding="utf-8") == (
        "#!/bin/sh\nexec '/Users/some one/.local/bin/cswap' login\n"
    )
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o700


def test_every_sentinel_note_fits_a_menu_row():
    # A menu is as wide as its widest row; one expired account must not
    # double it (the 614pt row #171 measured against 314pt for the others).
    for note in menubar.SENTINEL_NOTES.values():
        short = menubar.menu_note(note)
        assert " — " not in short
        assert len(short) <= menubar.MENU_NOTE_LIMIT


def test_menu_note_truncates_an_unknown_long_state_with_an_ellipsis():
    short = menubar.menu_note("x" * 60)
    assert short.endswith("…")
    assert len(short) == menubar.MENU_NOTE_LIMIT


def test_menu_note_leaves_a_short_note_alone():
    assert menubar.menu_note("API key (no quota)") == "API key (no quota)"
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_account_row_shows_the_sentinel_state_not_the_remedy():
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED

    label = menubar.format_account_label(
        2, "b@x.com", menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED]
    )
    assert label.endswith("re-login needed")
    assert "cswap login" not in label


def test_set_tooltip_reaches_the_native_item_and_tolerates_its_absence():
    class _NSMenuItem:
        tip = None

        def setToolTip_(self, text):
            self.tip = text

    class _Item:
        def __init__(self):
            self._menuitem = _NSMenuItem()

    item = _Item()
    menubar._set_tooltip(item, "re-login needed — the full remedy")
    assert item._menuitem.tip == "re-login needed — the full remedy"
    menubar._set_tooltip(object(), "ignored")  # no native item behind it: no error


# --- health row: auto-switch state + refresh age -------------------------------


def test_health_label_off():
    label, attention = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=90, refresh_interval=60
    )
    assert label == "Auto-switch off · usage read 1m ago"
    assert attention is False


def test_health_label_running():
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=30, refresh_interval=60
    )
    assert label == "Auto-switch running · usage read just now"
    assert attention is False


def test_health_label_enabled_but_not_running_needs_attention():
    # The state that used to look healthy: the toggle on, no engine behind it.
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=False, usage_age=30, refresh_interval=60
    )
    assert label.startswith("⚠ Auto-switch stopped, click to restart")
    assert attention is True


def test_health_label_dates_a_stale_reading_and_a_missing_one():
    label, _ = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=2 * 3600, refresh_interval=60
    )
    assert "usage stale, read 2h 0m ago" in label
    label, _ = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=None, refresh_interval=60
    )
    assert label.endswith("no usage reading yet")


def test_health_label_stale_threshold_has_a_floor():
    # Three 30 s display intervals is not stale while the engine polls the
    # active account every few minutes; the floor is fifteen minutes.
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=600, refresh_interval=30
    )
    assert "stale" not in label
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=16 * 60, refresh_interval=30
    )
    assert "stale" in label
    # With a long interval the multiple wins: 3 x 600 s = 30 min.
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=20 * 60, refresh_interval=600
    )
    assert "stale" not in label


def _row(num, is_active, fetched_at):
    return (num, f"a{num}@x.com", is_active, {}, {}, None, False, fetched_at)


def test_active_usage_age_dates_the_active_accounts_reading_not_the_snapshot():
    # A store-only refresh is new; the reading it serves can be hours old.
    snapshot = {"accounts": [_row(1, False, 1000.0), _row(2, True, 1000.0 - 2.5 * 3600)]}
    assert menubar.active_usage_age(snapshot, now=1000.0) == 2.5 * 3600


def test_active_usage_age_is_none_without_an_active_reading():
    assert menubar.active_usage_age({"accounts": [_row(1, False, 10.0)]}, now=20.0) is None
    assert menubar.active_usage_age({"accounts": [_row(1, True, None)]}, now=20.0) is None
    assert menubar.active_usage_age(dict(menubar.EMPTY_SNAPSHOT), now=20.0) is None


@pytest.mark.parametrize(
    "seconds, text",
    [(5, "just now"), (120, "2m ago"), (3900, "1h 5m ago"), (90000, "1d 1h ago")],
)
def test_age_text(seconds, text):
    assert menubar._age_text(seconds) == text


def test_engine_exit_applies_only_to_the_hosted_engine():
    old, new = object(), object()
    assert menubar.engine_exit_applies(old, old) is True
    # Restart race: the predecessor's thread finishes after the replacement
    # started; its exit must not clear the replacement.
    assert menubar.engine_exit_applies(new, old) is False
    # Already let go through the app's own stop.
    assert menubar.engine_exit_applies(None, old) is False


def test_engine_stopped_event_names_the_error_or_the_plain_end():
    engine = object()
    assert menubar.EngineStoppedEvent(engine, "RuntimeError: boom").human() == "RuntimeError: boom"
    assert menubar.EngineStoppedEvent(engine).human() == "the engine loop ended on its own"
    assert menubar.EngineStoppedEvent.kind == "engine-stopped"


def test_format_title_attention_prefix():
    settings = menubar.MenuBarSettings()
    assert menubar.format_title(None, None, settings, attention=True) == "⚠ ⇄"
    assert menubar.format_title("loc@papaya.asia", _USAGE, settings, attention=True).startswith("⚠ ⇄ ")
    assert not menubar.format_title("loc@papaya.asia", _USAGE, settings).startswith("⚠")


def test_auto_switch_item_shows_a_demoted_engine_as_standby():
    class Engine:
        demoted_from_live = False

    engine = Engine()
    assert menubar.auto_switch_item(False, engine) == ("Auto-switch accounts", 0)
    assert menubar.auto_switch_item(True, None) == ("Auto-switch accounts", 1)
    assert menubar.auto_switch_item(True, engine) == ("Auto-switch accounts", 1)
    # The flag clears on a later promotion, so the item follows it live.
    engine.demoted_from_live = True
    assert menubar.auto_switch_item(True, engine) == ("Auto-switch accounts (standby)", -1)


def test_engine_stop_error_is_left_to_the_engine_stopped_notice():
    # run_loop's final non-transient error and the menu bar's own
    # EngineStoppedEvent describe one stop; only the second is surfaced.
    ev = ErrorEvent(message="engine stopped: unhandled error", transient=False)
    assert should_surface_engine_error(ev, {}, now=1000.0) is False


def test_health_label_demoted_engine_is_standby_not_running():
    # "Stopped" would offer a restart that returns early while an engine is
    # hosted, and "running" would claim switches it will not make.
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=True, standby=True, usage_age=30,
        refresh_interval=60,
    )
    assert label == "Auto-switch standby · usage read just now"
    assert attention is False


@pytest.mark.parametrize(
    "item, arg, method, expected",
    [
        ("_make_switch_to", 2, "switch_to", call("2", json_output=True)),
        ("_switch", "best", "switch", call(strategy="best", json_output=True)),
    ],
)
def test_the_menu_does_not_say_it_switched_when_nothing_was_activated(
    monkeypatch, tmp_path, item, arg, method, expected
):
    rumps = MagicMock()
    apps = []

    class App:
        def __init__(self, *args, **kwargs):
            self.menu = MagicMock()

        def run(self):
            apps.append(self)

    rumps.App = App
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setitem(sys.modules, "AppKit", MagicMock())
    monkeypatch.setattr("claude_swap.app_bundle.maybe_reexec", lambda _dir: None)
    monkeypatch.setattr("claude_swap.app_bundle.in_bundle", lambda: True)
    monkeypatch.setattr(menubar, "launch_agent", MagicMock())
    monkeypatch.setattr(menubar.threading, "Thread", MagicMock())
    switcher = MagicMock()
    switcher.backup_dir = tmp_path
    switcher._get_claude_config_path.return_value = tmp_path / ".claude.json"
    getattr(switcher, method).return_value = {
        "switched": False, "reason": "already-active",
        "message": "Already on Account-2 (b@example.com)", "warnings": [],
    }

    menubar.run(switcher)
    callback = getattr(apps[0], item)(arg)
    callback(None)

    assert getattr(switcher, method).call_args_list == [expected]
    rumps.notification.assert_not_called()
    rumps.alert.assert_called_once_with(
        title="claude-swap", message="Already on Account-2 (b@example.com)"
    )

    # An unmanaged login is answered with the menu's own entry, not a command.
    getattr(switcher, method).return_value = {
        "switched": False, "reason": "unmanaged-account",
        "message": "Active account is not managed; run cswap --add-account",
        "warnings": [],
    }
    callback(None)
    rumps.alert.assert_called_with(
        title="claude-swap",
        message=(
            "Active account is not managed; use "
            "Add account > From current login"
        ),
    )

    # The warnings hold the reason the message alone does not give.
    getattr(switcher, method).return_value = {
        "switched": False, "reason": "no-valid-target",
        "message": "No other accounts have valid stored credentials/config.",
        "warnings": ["Skipped Account-2 (disabled)"],
    }
    callback(None)
    rumps.alert.assert_called_with(
        title="claude-swap",
        message=(
            "No other accounts have valid stored credentials/config.\n"
            "Skipped Account-2 (disabled)"
        ),
    )

    rumps.alert.reset_mock()
    getattr(switcher, method).return_value = {"switched": True}
    callback(None)
    rumps.notification.assert_called_once()
    rumps.alert.assert_not_called()

    rumps.notification.reset_mock()
    getattr(switcher, method).side_effect = ClaudeSwitchError("No accounts")
    callback(None)
    rumps.alert.assert_called_once_with(title="claude-swap", message="No accounts")
    rumps.notification.assert_not_called()
