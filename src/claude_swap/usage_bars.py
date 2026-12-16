"""Usage bars and the palette that paints them, for every surface.

``cswap watch`` (Textual) and ``cswap list``/``cswap status`` on a terminal
draw a usage window the same way: a severity-coloured fill on a dim track,
with a tick on the auto-switch line that window is judged against. This
module holds that bar and its colours without importing Textual, so the plain
CLI pays only for Rich (measured: ~5 ms on top of the ~33 ms CLI import), not
for the TUI framework. ``tui/theme.py`` maps these colours onto Textual's
design tokens.

``bar_cells`` is a custom renderer rather than Textual's ``ProgressBar``
because the design needs three things the stock widget doesn't do: a
severity colour ramp, an optional threshold tick mark, and stale-measurement
dimming.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from rich.text import Text

from claude_swap.oauth import FIVE_HOUR_LABEL

if TYPE_CHECKING:
    from textual.theme import Theme

# Dark palette: neutral charcoal backgrounds, one warm terracotta accent (the
# xterm-173 tone printer.py uses for the CLI accent), desaturated severity
# colours so usage bars read calmly.
ACCENT = "#d7875f"  # warm terracotta (xterm 173)
FOREGROUND = "#e8e4de"  # soft, slightly warm off-white
MUTED = "#8a8a8a"  # secondary text
BACKGROUND = "#141414"
SURFACE = "#1e1e1e"
PANEL = "#262626"
SEV_OK = "#87af87"  # calm green: plenty of headroom
SEV_WARN = "#d7af5f"  # amber: climbing (>= 70%)
SEV_CRIT = "#d75f5f"  # soft red: near the limit (>= 90%)
TRACK = "#3a3a3a"  # unfilled bar track
INFO = "#87afd7"  # cool blue: Team/Enterprise plans, Desktop instances
VIOLET = "#af87d7"  # IDE instances

# Light companion palette (same intent, tuned for a warm near-white base).
ACCENT_LIGHT = "#954c2a"  # burnt sienna, deepened for AA on panel (worst-case row bg)
FOREGROUND_LIGHT = "#2b2723"
MUTED_LIGHT = "#635d55"
BACKGROUND_LIGHT = "#faf7f2"
SURFACE_LIGHT = "#efeae1"
PANEL_LIGHT = "#e2dbcf"  # most-elevated = darkest (inverted from dark)
SEV_OK_LIGHT = "#3d6b3d"  # forest green, deepened for AA on panel
SEV_WARN_LIGHT = "#795911"  # deep ochre, deepened for AA on panel
SEV_CRIT_LIGHT = "#ad3128"  # brick red, deepened for AA on panel
TRACK_LIGHT = "#cec7ba"
INFO_LIGHT = "#2f5f8f"
VIOLET_LIGHT = "#6b4c9a"

# Severity band edges. WARN mirrors where a user starts caring; CRIT mirrors
# the auto-switch default threshold so bar colour and switch behaviour agree.
WARN_PCT = 70.0
CRIT_PCT = 90.0

BAR_FILLED = "━"
BAR_HALF = "╸"
BAR_EMPTY = "─"
BAR_TICK = "┃"

# Bar width bounds of the TUI card. The CLI rows share the upper one and
# have a floor of their own (``list_view.ROW_BAR_MIN``).
BAR_MIN = 12
BAR_MAX = 30


@dataclass(frozen=True)
class Palette:
    """Resolved colours for Rich renderables.

    Rich renderables bake colour into styles at render time, so they can't
    read Textual's ``$variables`` the way the .tcss layer does. A Palette
    carries one theme's colours so the same render code paints correctly in
    either theme. In the TUI, resolve it from the Theme object (never
    App.theme_variables, which lags the deferred CSS refresh)."""

    accent: str
    foreground: str
    muted: str
    sev_ok: str
    sev_warn: str
    sev_crit: str
    track: str
    # Only the CLI bar layout (``list_view``) paints these.
    background: str = BACKGROUND
    info: str = INFO
    violet: str = VIOLET

    DARK: ClassVar[Palette]
    LIGHT: ClassVar[Palette]
    BASIC: ClassVar[Palette]

    def severity(self, pct: float | None) -> str:
        if pct is None:
            return self.muted
        if pct >= CRIT_PCT:
            return self.sev_crit
        if pct >= WARN_PCT:
            return self.sev_warn
        return self.sev_ok

    @classmethod
    def from_theme(cls, theme: Theme) -> Palette:
        return cls(
            accent=theme.primary,
            foreground=theme.foreground,
            muted=theme.secondary,
            sev_ok=theme.success,
            sev_warn=theme.warning,
            sev_crit=theme.error,
            track=theme.variables.get("track", TRACK),
        )


Palette.DARK = Palette(
    accent=ACCENT,
    foreground=FOREGROUND,
    muted=MUTED,
    sev_ok=SEV_OK,
    sev_warn=SEV_WARN,
    sev_crit=SEV_CRIT,
    track=TRACK,
    background=BACKGROUND,
    info=INFO,
    violet=VIOLET,
)
Palette.LIGHT = Palette(
    accent=ACCENT_LIGHT,
    foreground=FOREGROUND_LIGHT,
    muted=MUTED_LIGHT,
    sev_ok=SEV_OK_LIGHT,
    sev_warn=SEV_WARN_LIGHT,
    sev_crit=SEV_CRIT_LIGHT,
    track=TRACK_LIGHT,
    background=BACKGROUND_LIGHT,
    info=INFO_LIGHT,
    violet=VIOLET_LIGHT,
)
# For terminals with only the 16 standard colours. Rich maps a hex colour to
# the nearest of those, and the desaturated severity colours above all land
# on white, so this palette names the ANSI colours instead and keeps the
# severity readable.
Palette.BASIC = Palette(
    accent="magenta",
    foreground="default",
    muted="default",
    sev_ok="green",
    sev_warn="yellow",
    sev_crit="red",
    track="bright_black",
    background="black",
    info="cyan",
    violet="blue",
)


def switch_line(
    label: str, threshold: float | None, weekly_threshold: float | None
) -> float | None:
    """The auto-switch line a bar row's tick marks: ``weekly_threshold``,
    when set, on the 7d and per-model rows, which reset weekly, and
    ``threshold`` on the 5h and spend (``$$``) rows and on every row while no
    weekly line is set."""
    if weekly_threshold is not None and label not in ("$$", FIVE_HOUR_LABEL):
        return weekly_threshold
    return threshold


def bar_cells(
    pct: float | None,
    width: int,
    *,
    stale: bool = False,
    threshold: float | None = None,
    palette: Palette = Palette.DARK,
    tick: str = BAR_TICK,
    gap: bool = False,
) -> Text:
    """Just the bar glyphs: severity-coloured fill, track, optional ``tick``.
    With ``gap`` the switch line is a half-cell break instead: the cell there
    keeps only its left half."""
    text = Text()
    if pct is None:
        text.append(BAR_EMPTY * width, style=palette.track)
        return text
    frac = min(max(pct, 0.0), 100.0) / 100.0
    cells = frac * width
    full = int(cells)
    half = (cells - full) >= 0.5 and full < width
    tick_at: int | None = None
    if threshold is not None:
        tick_at = min(width - 1, max(0, round(threshold / 100.0 * width)))
    color = palette.severity(pct)
    fill_style = f"{color} dim" if stale else color
    for i in range(width):
        if tick_at is not None and i == tick_at and gap:
            filled = i < full
            text.append(BAR_HALF if filled else "╴", style=fill_style if filled else palette.track)
        elif tick_at is not None and i == tick_at:
            text.append(tick, style=palette.sev_warn)
        elif i < full:
            text.append(BAR_FILLED, style=fill_style)
        elif i == full and half:
            text.append(BAR_HALF, style=fill_style)
        else:
            text.append(BAR_EMPTY, style=palette.track)
    return text
