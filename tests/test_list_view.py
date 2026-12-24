"""Tests for the terminal (bar) layout of `cswap list` and `cswap status`."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console, Group
from rich.text import Span, Text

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
        "label_width": 5,
        "tail_width": 38,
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
        assert _layout(columns=50).bar_width == list_view.ROW_BAR_MIN

    def test_bar_shrinks_before_the_tail_wraps(self):
        layout = _layout(columns=80, tail_width=44)
        line = 5 + 2 + len("Fable:") + 1 + layout.bar_width + 1 + 44
        assert list_view.ROW_BAR_MIN < layout.bar_width < BAR_MAX
        assert line == 80

    def test_layout_takes_the_widest_label_and_tail(self):
        layout = list_view.make_layout(5, 90.0, None, ["5h", "Fable", "7d"], [30, 52, 41])
        assert (layout.label_width, layout.tail_width) == (5, 52)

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
        layout = _layout(tail_width=40)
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
        "alias": "work",
        "tag": "Example Corp",
        "active": True,
        "disabled": False,
        "plan": None,
        "plan_age": None,
    }
    parts.update(kwargs)
    header = list_view.account_header(Palette.DARK, 1, "alice@example.com", **parts)
    return list_view.to_ansi(header)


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
            for t in list_view.instance_lines(groups.items(), Palette.DARK, 110)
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
            for t in list_view.instance_lines(groups.items(), Palette.DARK, 110)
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
            layout = list_view.make_layout(5, 90.0, None, ["5h", "7d"], [38])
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
        layout = list_view.make_layout(5, 90.0, None, ["5h", "7d"], [38])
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


class TestPalette:
    @pytest.mark.parametrize("color_system, dark, light", [
        ("truecolor", Palette.DARK, Palette.LIGHT),
        ("256", Palette.DARK, Palette.LIGHT),
        ("standard", Palette.BASIC, Palette.BASIC),
    ])
    def test_the_terminal_and_theme_choose_the_palette(self, monkeypatch, color_system, dark, light):
        monkeypatch.setattr(list_view, "_COLOR_SYSTEM", color_system)
        assert list_view.palette() == dark
        printer.set_theme("light")
        try:
            assert list_view.palette() == light
        finally:
            printer.set_theme("dark")

    def test_the_bar_layout_takes_its_palette_from_it(self, monkeypatch):
        monkeypatch.setattr(list_view, "palette", lambda: Palette.LIGHT)
        assert list_view.make_layout(5, 90.0, None, ["5h", "7d"], [38]).palette == Palette.LIGHT


class TestWrap:
    TITLE = "Tokens this computer sent per window (input + cache): the use, not the limit"

    @pytest.mark.parametrize("columns, lines", [
        (40, ["Tokens this computer sent per window", "(input + cache): the use, not the limit"]),
        (60, ["Tokens this computer sent per window (input + cache): the", "use, not the limit"]),
        (80, [TITLE]),
    ])
    def test_prose_wraps_at_words_within_the_width_and_keeps_no_trailing_blank(self, columns, lines):
        wrapped = list_view.wrap(self.TITLE, columns)
        assert [line.plain for line in wrapped] == lines
        assert all(line.cell_len <= columns for line in wrapped)

    def test_a_word_longer_than_the_width_is_folded(self):
        assert [line.plain for line in list_view.wrap("a" * 25 + " b", 10)] == ["a" * 10, "a" * 10, "aaaaa b"]

    def test_styles_carry_to_the_lines_they_fall_on_and_the_text_is_left_as_it_was(self):
        text = Text.assemble(("│ now:", "dim"), " right of it the window still running.", style="bold")
        wrapped = list_view.wrap(text, 12)
        assert [line.plain for line in wrapped] == ["│ now: right", "of it the", "window still", "running."]
        assert wrapped[0].spans == [Span(0, 6, "dim")] and not any(line.spans for line in wrapped[1:])
        assert {line.style for line in wrapped} == {"bold"}
        assert text.plain == "│ now: right of it the window still running."

    def test_a_line_break_starts_a_new_line(self):
        assert [line.plain for line in list_view.wrap("two\nlines here", 40)] == ["two", "lines here"]

    @pytest.mark.parametrize("settings", [
        {"overflow": "ellipsis"}, {"overflow": "crop"}, {"no_wrap": True},
        {"justify": "right"}, {"justify": "center"}, {"justify": "full"},
    ], ids=["ellipsis", "crop", "no-wrap", "right", "center", "full"])
    def test_the_text_s_own_alignment_and_overflow_change_no_line(self, settings):
        prose = "Tokens this computer sent per window " + "x" * 45 + " end"
        lines = ["Tokens this computer sent per window", "x" * 40, "xxxxx end"]
        assert [line.plain for line in list_view.wrap(prose, 40)] == lines
        assert [line.plain for line in list_view.wrap(Text(prose, **settings), 40)] == lines

    @pytest.mark.parametrize("columns", [0, -1])
    def test_a_width_under_one_cell_is_taken_as_one(self, columns):
        assert [line.plain for line in list_view.wrap("ab", columns)] == ["a", "b"]

    @pytest.mark.parametrize("settings", [
        {"overflow": "ellipsis"}, {"overflow": "crop"}, {"overflow": "ignore"}, {"no_wrap": True},
        {"justify": "right"}, {"justify": "center"}, {"justify": "full"},
        {"justify": "right", "overflow": "ellipsis", "no_wrap": True},
    ], ids=["ellipsis", "crop", "ignore", "no-wrap", "right", "center", "full", "all-three"])
    def test_the_lines_carry_none_of_the_text_s_layout_to_where_they_are_drawn(self, settings):
        # Drawn on its own, as a Group draws each line, a line would apply what it carries.
        prose = "Tokens this computer sent per window " + "x" * 45 + " end"

        def drawn(lines, width):
            out = io.StringIO()
            Console(file=out, width=width, color_system=None).print(Group(*lines))
            return out.getvalue()

        text = Text(prose, **settings)
        lines = list_view.wrap(text, 40)
        assert {(line.justify, line.overflow, line.no_wrap) for line in lines} == {(None, None, None)}
        # The Text given keeps its own.
        assert (text.justify, text.overflow, text.no_wrap) == (
            settings.get("justify"), settings.get("overflow"), settings.get("no_wrap"))
        for width in (30, 60):
            assert drawn(lines, width) == drawn(list_view.wrap(prose, 40), width)

    @pytest.mark.parametrize("columns", [1, 0])
    def test_a_character_wider_than_the_width_keeps_a_line_of_its_own(self, columns):
        assert [line.plain for line in list_view.wrap("中文字", columns)] == ["中", "文", "字"]
        assert [line.plain for line in list_view.wrap("a中b", columns)] == ["a", "中", "b"]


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


# ---------------------------------------------------------------------------
# Narrow windows: the plain layout instead of rows that wrap
# ---------------------------------------------------------------------------


def _ahead_of_pace() -> dict:
    """The widest usual block: a long countdown and "(ahead of pace)" on the
    7d and Fable rows, which needs 79 columns with the shortest bar."""
    week = 5 * DAY + 23 * 3600
    return {
        "five_hour": {"pct": 34.0, "resets_at": _iso_in(7200)},
        "seven_day": {"pct": 60.0, "resets_at": _iso_in(week)},
        "scoped": [{"name": "Fable", "pct": 60.0, "resets_at": _iso_in(week)}],
    }


def _list_output(
    switcher, entries, monkeypatch, capsys, *, terminal: bool, usable_first: bool = False
) -> str:
    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: terminal)
    creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-test"}})
    with patch.object(switcher, "_read_credentials", return_value=creds), \
         patch.object(switcher, "_read_account_credentials", return_value=creds), \
         patch.object(switcher, "_collect_usage_entries", return_value=entries), \
         patch("claude_swap.switcher.get_running_instances", return_value=([], [])):
        switcher.list_accounts(usable_first=usable_first)
    return capsys.readouterr().out


class TestNarrowWindow:
    def test_the_widest_block_needs_79_columns(self, monkeypatch):
        entry = UsageEntry(last_good=_ahead_of_pace(), fetched_at=time.time(), age_s=0)
        labels, tails = _bar_row_widths(entry, None)
        monkeypatch.setenv("COLUMNS", "79")
        assert list_view.make_layout(5, 90.0, None, labels, tails).fits
        monkeypatch.setenv("COLUMNS", "78")
        assert not list_view.make_layout(5, 90.0, None, labels, tails).fits

    @pytest.mark.parametrize("columns", [78, 60])
    def test_list_prints_the_plain_layout_when_a_row_would_wrap(
        self, seeded, capsys, monkeypatch, columns
    ):
        printer._colors_enabled = False
        entries = {
            "1": UsageEntry(last_good=_ahead_of_pace(), fetched_at=time.time(), age_s=0),
            "2": UsageEntry(last_good=_measured(), fetched_at=time.time(), age_s=0),
        }
        plain = _list_output(seeded, entries, monkeypatch, capsys, terminal=False)
        monkeypatch.setenv("COLUMNS", str(columns))
        narrow = _list_output(seeded, entries, monkeypatch, capsys, terminal=True)
        assert "(ahead of pace)" in plain
        assert narrow == plain

    def test_list_keeps_the_bars_at_80_columns_with_the_widest_block(
        self, seeded, capsys, monkeypatch
    ):
        printer._colors_enabled = False
        monkeypatch.setenv("COLUMNS", "80")
        entries = {
            "1": UsageEntry(last_good=_ahead_of_pace(), fetched_at=time.time(), age_s=0),
            "2": UsageEntry(last_good=_measured(80.0, 20.0), fetched_at=time.time(), age_s=0),
        }
        out = _list_output(seeded, entries, monkeypatch, capsys, terminal=True)
        assert BAR_FILLED in out
        assert "(ahead of pace)" in out
        assert [line for line in out.splitlines() if len(line) > 80] == []

    def _status(self, seeded, capsys, monkeypatch, columns: int, terminal: bool) -> str:
        monkeypatch.setattr(printer, "stdout_is_terminal", lambda: terminal)
        monkeypatch.setenv("COLUMNS", str(columns))
        entry = UsageEntry(last_good=_ahead_of_pace(), fetched_at=time.time(), age_s=0)
        with patch.object(seeded, "_active_account_usage", return_value=(entry, None)):
            seeded.status()
        return capsys.readouterr().out

    def test_status_prints_the_plain_layout_at_60_columns(self, seeded, capsys, monkeypatch):
        printer._colors_enabled = False
        plain = self._status(seeded, capsys, monkeypatch, 60, terminal=False)
        assert self._status(seeded, capsys, monkeypatch, 60, terminal=True) == plain

    def test_status_keeps_the_bars_at_80_columns(self, seeded, capsys, monkeypatch):
        # Its rows start two columns in, three fewer than in cswap list, so
        # the widest block still fits.
        printer._colors_enabled = False
        out = self._status(seeded, capsys, monkeypatch, 80, terminal=True)
        rows = [line for line in out.splitlines() if BAR_TICK in line]
        assert len(rows) == 3
        assert all(len(line) <= 80 for line in rows)


# ---------------------------------------------------------------------------
# cswap list --usable-first
# ---------------------------------------------------------------------------


def _measured_entry(usage: dict, age_s: float = 0.0) -> UsageEntry:
    return UsageEntry(last_good=usage, fetched_at=time.time() - age_s, age_s=age_s)


def _usable_first_entries() -> dict[str, UsageEntry]:
    """Slot 1 waits a day on its weekly limit (its 5h window resets sooner),
    slot 2 is an API-key account with no reading, slot 3 waits 40 minutes on
    its 5h limit, and slot 4 is usable."""
    return {
        "1": _measured_entry({
            "five_hour": {"pct": 20.0, "resets_at": _iso_in(600)},
            "seven_day": {"pct": 100.0, "resets_at": _iso_in(DAY + 1800)},
        }),
        "2": UsageEntry(sentinel=USAGE_API_KEY),
        "3": _measured_entry({
            "five_hour": {"pct": 100.0, "resets_at": _iso_in(40 * 60 + 30)},
            "seven_day": {"pct": 60.0, "resets_at": _iso_in(4 * DAY)},
        }),
        "4": _measured_entry(_measured()),
    }


@pytest.fixture
def four_accounts(temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict):
    accounts = sample_sequence_data["accounts"]
    accounts["1"]["email"] = "test@example.com"
    for num in (3, 4):
        accounts[str(num)] = {"email": f"account{num}@example.com", "uuid": f"uuid-{num}"}
    sample_sequence_data["sequence"] = [1, 2, 3, 4]
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._write_json(switcher.sequence_file, sample_sequence_data)
    return switcher


def _emails(out: str) -> list[str]:
    """The accounts in the order their headers print."""
    return re.findall(r"(?m)^ +\d+:? +([\w.]+@example\.com)", _ESC.sub("", out))


def _header_line(out: str, email: str) -> str:
    return next(line for line in _ESC.sub("", out).splitlines() if email in line)


class TestUsableFirst:
    def test_without_the_flag_the_list_is_unchanged(self, four_accounts, capsys, monkeypatch):
        out = _list_output(
            four_accounts, _usable_first_entries(), monkeypatch, capsys, terminal=False
        )
        assert _emails(out) == [
            "test@example.com", "account2@example.com",
            "account3@example.com", "account4@example.com",
        ]
        assert "usable in" not in out

    @pytest.mark.parametrize("terminal", [False, True])
    def test_usable_now_first_then_soonest_usable_again_then_unknown(
        self, four_accounts, capsys, monkeypatch, terminal
    ):
        printer._colors_enabled = False
        out = _list_output(
            four_accounts, _usable_first_entries(), monkeypatch, capsys,
            terminal=terminal, usable_first=True,
        )
        if terminal:
            assert BAR_FILLED in out
        assert _emails(out) == [
            "account4@example.com", "account3@example.com",
            "test@example.com", "account2@example.com",
        ]

    @pytest.mark.parametrize("terminal", [False, True])
    def test_an_account_at_its_limit_says_when_it_is_usable_again(
        self, four_accounts, capsys, monkeypatch, terminal
    ):
        out = _list_output(
            four_accounts, _usable_first_entries(), monkeypatch, capsys,
            terminal=terminal, usable_first=True,
        )
        assert _header_line(out, "account3@example.com").endswith("· usable in 40m")
        # The weekly limit decides, not the 5h window that resets in 10m.
        assert _header_line(out, "test@example.com").endswith("· usable in 1d 0h")
        assert "usable in" not in _header_line(out, "account4@example.com")
        assert "usable in" not in _header_line(out, "account2@example.com")

    def test_a_limit_that_reset_since_the_reading_no_longer_holds_the_account(
        self, four_accounts, capsys, monkeypatch
    ):
        entries = _usable_first_entries()
        entries["3"] = _measured_entry(
            {
                "five_hour": {"pct": 100.0, "resets_at": _iso_in(-30)},
                "seven_day": {"pct": 60.0, "resets_at": _iso_in(4 * DAY)},
            },
            age_s=120,
        )
        out = _list_output(
            four_accounts, entries, monkeypatch, capsys, terminal=False, usable_first=True
        )
        # Usable accounts keep their usual order.
        assert _emails(out) == [
            "account3@example.com", "account4@example.com",
            "test@example.com", "account2@example.com",
        ]
        assert "usable in" not in _header_line(out, "account3@example.com")

    def test_a_reading_too_old_to_act_on_sorts_with_the_unknown(
        self, four_accounts, capsys, monkeypatch
    ):
        # The same judgement as list --json and switch --strategy next-available:
        # an old 5% says nothing about the account now. Its figures still print.
        entries = _usable_first_entries()
        entries["4"] = _measured_entry(_measured(5.0, 10.0), age_s=2 * 3600)
        out = _list_output(
            four_accounts, entries, monkeypatch, capsys, terminal=False, usable_first=True
        )
        assert _emails(out) == [
            "account3@example.com", "test@example.com",
            "account2@example.com", "account4@example.com",
        ]
        assert "last read 2h ago" in out
        assert "  5%" in out


class TestInstanceAlignment:
    _GROUPS = {
        ("CLI", "~/a"): {"sessions": 2, "ide": 0},
        ("Desktop", "~/workspace/a-rather-long-project-name/with/a/deep/sub/dir"): {"sessions": 1, "ide": 0},
    }

    def _lines(self, groups, columns: int) -> list[str]:
        printer._colors_enabled = False
        return [
            list_view.to_ansi(t)
            for t in list_view.instance_lines(groups.items(), Palette.DARK, columns)
        ]

    @pytest.mark.parametrize("columns", [80, 60])
    def test_a_long_path_does_not_pad_every_row(self, columns):
        short, long = self._lines(self._GROUPS, columns)
        assert short == "  ● CLI      ~/a  (2 sessions)"
        assert long.endswith("/sub/dir  (1 session)")

    @pytest.mark.parametrize("columns", [80, 60])
    def test_counts_line_up_while_every_row_fits(self, columns):
        groups = {("CLI", "~/a"): {"sessions": 2, "ide": 0}, ("Desktop", "~/bcd"): {"sessions": 1, "ide": 0}}
        assert self._lines(groups, columns) == [
            "  ● CLI      ~/a    (2 sessions)",
            "  ● Desktop  ~/bcd  (1 session)",
        ]


# ---------------------------------------------------------------------------
# Token cells
# ---------------------------------------------------------------------------


class TestTokenCells:
    def _tokens(self):
        from claude_swap.token_windows import AccountTokens, Figure

        return AccountTokens(
            period=Figure(0.0, 9_800_000_000, 41_200_000, True),
            anchor="calendar",
            five_hour=Figure(0.0, 1_200_000, 3400, True),
            seven_day=Figure(0.0, 2_900_000_000, 11_400_000, False),
            scoped={},
        )

    def test_rows_with_cells_keep_the_clock_column(self):
        printer._colors_enabled = False
        now = time.time()
        layout = _layout(tail_width=60)
        lines = _usage_entry_lines(
            UsageEntry(last_good=_measured(), fetched_at=now), now + 2 * DAY, 1, layout, self._tokens()
        )
        assert "↑   1.2M ↓   3.4k" in lines[0]
        assert "↑≥  2.9G ↓≥ 11.4M" in lines[1]
        clocks = {_clock_column(line) for line in lines}
        assert len(clocks) == 1, lines

    def test_a_bar_row_with_neither_clock_nor_figure_ends_at_its_percentage(self):
        from claude_swap.usage_rows import build_usage_rows, with_token_cells

        printer._colors_enabled = False
        [row] = with_token_cells(build_usage_rows({"five_hour": {"pct": 0.0}}), {})
        assert list_view.tail_width(row) == 4
        assert list_view.to_ansi(list_view.usage_row_text(row, _layout())).endswith(" 0%")

    def test_an_age_suffix_follows_a_bare_last_row_directly(self):
        printer._colors_enabled = False
        usage = {**_measured(), "scoped": [{"name": "Fable", "pct": 5.0}]}
        entry = UsageEntry(last_good=usage, fetched_at=time.time() - 240, age_s=240.0)
        for layout in (None, _layout(tail_width=60)):
            last = _usage_entry_lines(entry, None, 1, layout, self._tokens())[-1]
            assert last.endswith(" 5% · 4m ago"), last

    def test_without_cells_the_rows_are_unchanged(self):
        printer._colors_enabled = False
        now = time.time()
        entry = UsageEntry(last_good=_measured(), fetched_at=now)
        assert _usage_entry_lines(entry, None, 1, _layout()) == _usage_entry_lines(
            entry, None, 1, _layout(), None
        )

    def test_tail_width_grows_by_the_cell(self):
        from claude_swap.usage_rows import TOKEN_CELL_WIDTH, TokenCell, with_token_cells
        from claude_swap.usage_rows import build_usage_rows

        [row] = build_usage_rows({"five_hour": {"pct": 34.0, "resets_at": _iso_in(3600)}}, None)
        [with_cell] = with_token_cells([row], {"5h": TokenCell(1, 1)})
        assert list_view.tail_width(with_cell) == list_view.tail_width(row) + TOKEN_CELL_WIDTH + 3

    def test_the_header_carries_the_period_figures(self):
        printer._colors_enabled = False
        header = list_view.to_ansi(
            list_view.account_header(
                Palette.DARK, 8, "a@example.com", alias=None, tag=None, active=False,
                disabled=False, plan=None, plan_age=None, tokens=("↑9.8G ↓41.2M", "Nov 14"),
            )
        )
        assert header.endswith("· ↑9.8G ↓41.2M since Nov 14")

    def test_the_bar_header_ends_with_the_previous_period(self):
        parts = dict(alias=None, tag=None, active=False, disabled=False, plan=None, plan_age=None,
                     tokens=("↑9.8G ↓41.2M", "Nov 14"))
        header = list_view.account_header(Palette.DARK, 8, "name@example.com", **parts, previous="↑≥3.1G ↓≥22.6M")
        line = list_view.previous_line("↑2.3G ↓17.0M", 5)
        printer._colors_enabled = False
        assert list_view.to_ansi(header) == (
            "  8  name@example.com  · ↑9.8G ↓41.2M since Nov 14  · previous: ↑≥3.1G ↓≥22.6M"
        )
        assert list_view.to_ansi(line) == "     previous: ↑2.3G ↓17.0M"
        printer._colors_enabled = True
        assert list_view.to_ansi(header).endswith(
            "\x1b[2m since Nov 14\x1b[0m\x1b[38;2;138;138;138m  · \x1b[0m\x1b[2mprevious: \x1b[0m↑≥3.1G ↓≥22.6M"
        )
        assert list_view.to_ansi(line) == "     \x1b[2mprevious: \x1b[0m↑2.3G ↓17.0M"
        assert list_view.visible_width(list_view.to_ansi(line)) == 27
        # Without the figure the header is what it was.
        assert list_view.account_header(Palette.DARK, 8, "name@example.com", **parts, previous=None) == (
            list_view.account_header(Palette.DARK, 8, "name@example.com", **parts)
        )


def _clock_column(line: str) -> int:
    """Where the reset or expiry clock starts on a line, whether it shows a
    time of day or a date."""
    for word in ("resets ", "expires ", "reset  "):
        if word in line:
            return line.index(word) + len(word)
    raise AssertionError(line)
