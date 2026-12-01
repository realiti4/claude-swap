"""Tests for the terminal (bar) layout of `cswap list` and `cswap status`."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import list_view, printer
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED
from claude_swap.switcher import (
    ClaudeAccountSwitcher,
    _bar_row_widths,
    _usage_entry_lines,
)
from claude_swap.usage_bars import (
    BAR_FILLED,
    BAR_MAX,
    BAR_MIN,
    BAR_TICK,
    SEV_OK_LIGHT,
    Palette,
)
from claude_swap.usage_rows import UsageRow
from claude_swap.usage_store import UsageEntry

_ESC = re.compile(r"\x1b\[[0-9;]*m")
DAY = 86400


def _iso_in(seconds: float) -> str:
    return (
        (datetime.now(UTC) + timedelta(seconds=seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@pytest.fixture(autouse=True)
def _fresh_console(monkeypatch):
    """The render Console is cached per process, so each test starts without
    one, pinned to truecolor: Rich detects the depth from the environment on
    POSIX and from the console handle on Windows, which CI cannot steer."""
    monkeypatch.setattr(list_view, "_console", None)
    monkeypatch.setattr(list_view, "_COLOR_SYSTEM", "truecolor")
    monkeypatch.setenv("COLUMNS", "110")


def _layout(**kwargs) -> list_view.BarLayout:
    base = {
        "palette": Palette.DARK,
        "columns": 110,
        "indent": 5,
        "threshold": 90.0,
        "weekly_threshold": None,
    }
    base.update(kwargs)
    return list_view.BarLayout(**base)


def _measured(five: float = 34.0, seven: float = 62.0) -> dict:
    return {
        "five_hour": {"pct": five, "resets_at": _iso_in(3 * 3600)},
        "seven_day": {"pct": seven, "resets_at": _iso_in(4 * DAY)},
    }


# ---------------------------------------------------------------------------
# Layout widths
# ---------------------------------------------------------------------------


class TestBarWidth:
    def test_wide_terminal_caps_the_bar(self):
        assert _layout(columns=200).bar_width == BAR_MAX

    def test_narrow_terminal_floors_the_bar(self):
        assert _layout(columns=50).bar_width == BAR_MIN

    def test_bar_shrinks_before_the_tail_wraps(self):
        layout = _layout(columns=80).fitted(["Fable"], [44])
        line = 5 + 2 + len("Fable:") + 1 + layout.bar_width + 1 + 44
        assert BAR_MIN < layout.bar_width < BAR_MAX
        assert line == 80

    def test_fitted_takes_the_widest_label_and_tail(self):
        layout = _layout().fitted(["5h", "Fable", "7d"], [30, 52, 41])
        assert (layout.label_width, layout.tail_width) == (5, 52)

    def test_fitted_without_rows_keeps_the_defaults(self):
        base = _layout()
        assert base.fitted([], []) == base

    def test_row_widths_count_the_age_suffix_and_login_row(self):
        now = time.time()
        entry = UsageEntry(last_good=_measured(), fetched_at=now, age_s=0)
        labels, tails = _bar_row_widths(entry, now + 2 * DAY)
        assert labels == ["5h", "7d", "login"]
        assert len(tails) == 3

    def test_sentinel_draws_no_bar_rows(self):
        entry = UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)
        assert _bar_row_widths(entry, None) == ([], [])


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


class TestRows:
    def test_all_rows_of_a_view_share_the_bar_column(self):
        printer._colors_enabled = False
        layout = _layout().fitted(["5h", "7d", "Fable"], [40, 40, 40])
        short = _usage_entry_lines(
            UsageEntry(last_good=_measured(), fetched_at=time.time()), None, 1, layout
        )
        scoped = dict(
            _measured(),
            scoped=[{"name": "Fable", "pct": 20.0, "resets_at": _iso_in(DAY * 3)}],
        )
        long = _usage_entry_lines(
            UsageEntry(last_good=scoped, fetched_at=time.time()), None, 2, layout
        )
        starts = {line.index(BAR_FILLED) for line in short + long}
        assert len(starts) == 1

    def test_tick_on_the_weekly_line(self):
        printer._colors_enabled = False
        layout = _layout(threshold=80.0, weekly_threshold=95.0)
        five, seven = _usage_entry_lines(
            UsageEntry(last_good=_measured(10.0, 10.0), fetched_at=time.time()),
            None,
            1,
            layout,
        )
        assert five.index(BAR_TICK) < seven.index(BAR_TICK)

    def test_passed_window_draws_an_empty_bar(self):
        printer._colors_enabled = False
        usage = {"five_hour": {"pct": 50.0, "resets_at": _iso_in(-60)}}
        (line,) = _usage_entry_lines(
            UsageEntry(last_good=usage, fetched_at=time.time()), None, 1, _layout()
        )
        assert BAR_FILLED not in line
        assert "   ?   reset " in line

    def test_stale_reading_is_headed_in_the_warn_colour(self):
        printer._colors_enabled = True
        old = time.time() - 2 * DAY
        entry = UsageEntry(
            last_good=_measured(), fetched_at=old, age_s=2 * DAY, last_error="http-429"
        )
        head, *_rows = _usage_entry_lines(entry, None, 1, _layout())
        assert "last read" in head
        assert "38;2;215;175;95" in head  # SEV_WARN

    def test_relogin_note_is_critical_and_api_key_is_neutral(self):
        printer._colors_enabled = True
        (relogin,) = _usage_entry_lines(
            UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED), None, 3, _layout()
        )
        (api_key,) = _usage_entry_lines(
            UsageEntry(sentinel=USAGE_API_KEY), None, 3, _layout()
        )
        assert "38;2;215;95;95" in relogin  # SEV_CRIT
        assert "cswap login 3" in _ESC.sub("", relogin)
        assert "38;2;138;138;138" in api_key  # MUTED

    def test_expired_login_row_is_critical(self):
        printer._colors_enabled = True
        now = time.time()
        lines = _usage_entry_lines(
            UsageEntry(last_good=_measured(), fetched_at=now), now - 60, 1, _layout()
        )
        assert "expired" in _ESC.sub("", lines[-1])
        assert "38;2;215;95;95" in lines[-1]


class TestCountdownStyle:
    def _row(self, label: str, pct: float, resets_in_s: float) -> UsageRow:
        return UsageRow(
            label=label,
            kind="window",
            pct=pct,
            reset=("x", "y"),
            resets_in_s=resets_in_s,
        )

    def test_high_weekly_window_resetting_within_a_day_reads_as_relief(self):
        assert (
            list_view.countdown_style(self._row("7d", 93.0, 10 * 3600), Palette.DARK)
            == Palette.DARK.sev_ok
        )

    def test_high_five_hour_window_needs_the_reset_within_an_hour(self):
        assert (
            list_view.countdown_style(self._row("5h", 88.0, 2 * 3600), Palette.DARK)
            == "dim"
        )
        assert (
            list_view.countdown_style(self._row("5h", 88.0, 1800), Palette.DARK)
            == Palette.DARK.sev_ok
        )

    def test_low_window_stays_dim(self):
        assert (
            list_view.countdown_style(self._row("7d", 40.0, 600), Palette.DARK) == "dim"
        )


# ---------------------------------------------------------------------------
# Header, plan ladder, instances
# ---------------------------------------------------------------------------


def _header(**kwargs) -> str:
    parts = {
        "num": 1,
        "email": "alice@example.com",
        "alias": "work",
        "tag": "Example Corp",
        "active": True,
        "disabled": False,
        "plan_record": None,
        "plan_age": None,
    }
    parts.update(kwargs)
    return list_view.to_ansi(
        list_view.account_header(list_view.HeaderParts(**parts), Palette.DARK)
    )


class TestHeader:
    def test_plain_header_marks_active_in_brackets(self):
        printer._colors_enabled = False
        assert _header() == "  1  work  alice@example.com  [Example Corp]  [ACTIVE]"

    def test_coloured_header_draws_an_active_badge(self):
        printer._colors_enabled = True
        header = _header()
        assert " ACTIVE " in _ESC.sub("", header)
        assert "48;2;215;135;95" in header  # accent background

    def test_header_without_alias_shows_the_email_alone(self):
        printer._colors_enabled = False
        assert _header(alias=None, tag=None, active=False) == "  1  alice@example.com"


class TestPlanLadder:
    @pytest.mark.parametrize(
        ("plan", "style"),
        [
            ({"organizationType": "claude_pro"}, Palette.DARK.muted),
            ({"tier": "default_claude_max_5x"}, Palette.DARK.accent),
            (
                {"tier": "default_claude_max_20x", "planDisplayName": "Ultra"},
                f"bold {Palette.DARK.accent}",
            ),
            ({"organizationType": "claude_team"}, Palette.DARK.info),
            ({"organizationType": "claude_enterprise"}, Palette.DARK.info),
            (
                {"tier": "default_claude_ai", "subscriptionStatus": "canceled"},
                Palette.DARK.sev_warn,
            ),
        ],
    )
    def test_plan_colour(self, plan, style):
        assert list_view.plan_style(plan, Palette.DARK) == style


class TestInstances:
    def test_busiest_first_in_columns(self):
        printer._colors_enabled = False
        groups = {
            ("CLI", "~/a"): {"sessions": 1, "ide": 0},
            ("VS Code", "~/longer/path"): {"sessions": 0, "ide": 1},
            ("Desktop", "~/b"): {"sessions": 3, "ide": 0},
        }
        lines = [
            list_view.to_ansi(t)
            for t in list_view.instance_lines(groups.items(), Palette.DARK)
        ]
        assert lines == [
            "  ● Desktop  ~/b            (3 sessions)",
            "  ● CLI      ~/a            (1 session)",
            "  ● VS Code  ~/longer/path  (IDE)",
        ]

    def test_entrypoints_and_ides_get_their_tints(self):
        printer._colors_enabled = True
        groups = {
            ("CLI", "~/a"): {"sessions": 1, "ide": 0},
            ("Cursor", "~/b"): {"sessions": 0, "ide": 1},
        }
        cli, ide = (
            list_view.to_ansi(t)
            for t in list_view.instance_lines(groups.items(), Palette.DARK)
        )
        assert "38;2;215;135;95" in cli  # accent
        assert "38;2;175;135;215" in ide  # violet


# ---------------------------------------------------------------------------
# Terminal handling
# ---------------------------------------------------------------------------


class TestTerminal:
    def test_light_theme_uses_the_light_palette(self):
        printer.set_theme("light")
        try:
            layout = list_view.make_layout(5, 90.0, None)
        finally:
            printer.set_theme("dark")
        assert layout.palette == Palette.LIGHT
        printer._colors_enabled = True
        (five, _seven) = _usage_entry_lines(
            UsageEntry(last_good=_measured(10.0, 10.0), fetched_at=time.time()),
            None,
            1,
            layout,
        )
        r, g, b = (int(SEV_OK_LIGHT[i : i + 2], 16) for i in (1, 3, 5))
        assert f"38;2;{r};{g};{b}" in five

    def test_sixteen_colour_terminal_gets_named_colours(self, monkeypatch):
        monkeypatch.setattr(list_view, "_COLOR_SYSTEM", "standard")
        layout = list_view.make_layout(5, 90.0, None)
        assert layout.palette == Palette.BASIC
        printer._colors_enabled = True
        (five, _seven) = _usage_entry_lines(
            UsageEntry(last_good=_measured(10.0, 10.0), fetched_at=time.time()),
            None,
            1,
            layout,
        )
        assert "\x1b[32m" in five  # green, not a hex colour flattened to white

    def test_import_cost_stays_on_the_terminal_path(self):
        code = (
            "import sys, claude_swap.switcher; r1 = 'rich' in sys.modules; "
            "import claude_swap.list_view; "
            "print(r1, 'textual' in sys.modules)"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        assert out.stdout.split() == ["False", "False"]


# ---------------------------------------------------------------------------
# list_accounts / status end to end
# ---------------------------------------------------------------------------


def _run_list(switcher: ClaudeAccountSwitcher) -> None:
    active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
    backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})
    usage_response = {
        "five_hour": {"utilization": 34.0, "resets_at": _iso_in(7200)},
        "seven_day": {"utilization": 93.0, "resets_at": _iso_in(10 * 3600)},
    }
    response = MagicMock()
    response.read.return_value = json.dumps(usage_response).encode()
    response.__enter__ = lambda s: s
    response.__exit__ = MagicMock(return_value=False)
    with (
        patch.object(switcher, "_read_credentials", return_value=active_creds),
        patch.object(switcher, "_read_account_credentials", return_value=backup_creds),
        patch("claude_swap.oauth.urllib.request.urlopen", return_value=response),
        patch("claude_swap.switcher.get_running_instances", return_value=([], [])),
    ):
        switcher.list_accounts()


@pytest.fixture
def seeded(temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict):
    sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    return switcher


class TestListAccounts:
    def test_piped_output_has_no_bars(self, seeded, capsys):
        _run_list(seeded)
        out = capsys.readouterr().out
        assert BAR_FILLED not in out
        assert "  1: test@example.com" in out

    def test_forced_colour_on_a_pipe_keeps_the_plain_layout(self, seeded, capsys):
        with printer.force_color():
            _run_list(seeded)
        out = capsys.readouterr().out
        assert "\x1b[" in out  # colour is on
        assert BAR_FILLED not in out
        assert "  1: " in _ESC.sub("", out)

    def test_terminal_without_colour_draws_bars_and_no_escapes(
        self, seeded, capsys, monkeypatch
    ):
        monkeypatch.setattr(printer, "stdout_is_terminal", lambda: True)
        printer._colors_enabled = False
        _run_list(seeded)
        out = capsys.readouterr().out
        assert "\x1b[" not in out
        assert "  1  test@example.com  [ACTIVE]" in out
        assert BAR_FILLED in out
        assert BAR_TICK in out

    def test_terminal_with_colour_paints_the_severity(
        self, seeded, capsys, monkeypatch
    ):
        monkeypatch.setattr(printer, "stdout_is_terminal", lambda: True)
        printer._colors_enabled = True
        _run_list(seeded)
        out = capsys.readouterr().out
        seven = next(line for line in out.splitlines() if "7d:" in line)
        assert "38;2;215;95;95" in seven  # 93% is critical
        assert "38;2;135;175;135m" in seven  # resets within a day: relief colour


class TestStatus:
    def test_status_on_a_terminal_draws_bars(self, seeded, capsys, monkeypatch):
        monkeypatch.setattr(printer, "stdout_is_terminal", lambda: True)
        printer._colors_enabled = False
        entry = UsageEntry(last_good=_measured(), fetched_at=time.time())
        with patch.object(seeded, "_active_account_usage", return_value=(entry, None)):
            seeded.status()
        out = capsys.readouterr().out
        assert "Status:" in out
        assert any(
            line.startswith("  ├ 5h:") and BAR_FILLED in line
            for line in out.splitlines()
        )
