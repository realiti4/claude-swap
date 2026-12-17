"""Tests for the shared usage bar and its palette (``claude_swap.usage_bars``)."""

from __future__ import annotations

import subprocess
import sys

from claude_swap import usage_bars
from claude_swap.tui.theme import CSWAP_DARK, CSWAP_LIGHT
from claude_swap.usage_bars import (
    BAR_EMPTY,
    BAR_FILLED,
    BAR_HALF,
    BAR_TICK,
    Palette,
    bar_cells,
    switch_line,
)


def test_light_palette_matches_the_light_theme():
    light = Palette.from_theme(CSWAP_LIGHT)
    assert (light.accent, light.sev_ok, light.sev_warn, light.sev_crit, light.track) == (
        Palette.LIGHT.accent,
        Palette.LIGHT.sev_ok,
        Palette.LIGHT.sev_warn,
        Palette.LIGHT.sev_crit,
        Palette.LIGHT.track,
    )
    assert Palette.from_theme(CSWAP_DARK) == Palette.DARK


def test_bar_fill_half_cell_and_track():
    text = bar_cells(25.0, 10)
    assert text.plain == BAR_FILLED * 2 + BAR_HALF + BAR_EMPTY * 7


def test_bar_without_a_figure_is_all_track():
    assert bar_cells(None, 8).plain == BAR_EMPTY * 8


def test_bar_clamps_over_one_hundred():
    assert bar_cells(140.0, 6).plain == BAR_FILLED * 6


def test_tick_marks_the_threshold_cell():
    plain = bar_cells(10.0, 20, threshold=90.0).plain
    assert plain.index(BAR_TICK) == 18


def test_stale_fill_is_dimmed():
    fresh = bar_cells(50.0, 10)
    stale = bar_cells(50.0, 10, stale=True)
    assert fresh.spans[0].style == Palette.DARK.sev_ok
    assert stale.spans[0].style == f"{Palette.DARK.sev_ok} dim"


def test_switch_line_follows_the_weekly_line_on_weekly_rows():
    assert switch_line("5h", 90.0, 97.0) == 90.0
    assert switch_line("$$", 90.0, 97.0) == 90.0
    assert switch_line("7d", 90.0, 97.0) == 97.0
    assert switch_line("Fable", 90.0, 97.0) == 97.0
    assert switch_line("7d", 90.0, None) == 90.0


def _contrast(hex_a: str, hex_b: str) -> float:
    def lum(h: str) -> float:
        r, g, b = (int(h[i : i + 2], 16) / 255 for i in (1, 3, 5))

        def f(c: float) -> float:
            return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)

    la, lb = sorted((lum(hex_a), lum(hex_b)))
    return (lb + 0.05) / (la + 0.05)


def test_light_tints_meet_AA_on_the_light_background():
    for color in (usage_bars.INFO_LIGHT, usage_bars.VIOLET_LIGHT):
        assert _contrast(color, usage_bars.BACKGROUND_LIGHT) >= 4.5, color


def test_importing_the_bar_module_does_not_import_textual():
    code = (
        "import sys, claude_swap.usage_bars, claude_swap.usage_rows; "
        "print('textual' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"
