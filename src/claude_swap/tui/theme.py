"""The "cswap-dark" and "cswap-light" Textual themes.

A subtle modern dark theme: neutral charcoal backgrounds in the VS Code
register, one warm terracotta accent (the same xterm-173 tone printer.py has
always used for the CLI — a deliberate nod to Claude Code's orange, used
sparingly), and desaturated severity colors so usage bars read calmly on a
dark background. Deliberately *not* a wholesale copy of any other tool's
palette.
"""

from __future__ import annotations

from textual.theme import Theme

# The colours live in ``claude_swap.usage_bars`` (single source of truth,
# shared with the plain CLI, which must not import Textual). They are
# re-exported here because the Theme objects below are built from them.
from claude_swap.usage_bars import (  # noqa: F401  (re-exported)
    ACCENT,
    ACCENT_LIGHT,
    BACKGROUND,
    BACKGROUND_LIGHT,
    CRIT_PCT,
    FOREGROUND,
    FOREGROUND_LIGHT,
    MUTED,
    MUTED_LIGHT,
    PANEL,
    PANEL_LIGHT,
    SEV_CRIT,
    SEV_CRIT_LIGHT,
    SEV_OK,
    SEV_OK_LIGHT,
    SEV_WARN,
    SEV_WARN_LIGHT,
    SURFACE,
    SURFACE_LIGHT,
    TRACK,
    TRACK_LIGHT,
    WARN_PCT,
    Palette,
)


CSWAP_DARK = Theme(
    name="cswap-dark",
    primary=ACCENT,
    secondary=MUTED,
    accent=ACCENT,
    foreground=FOREGROUND,
    background=BACKGROUND,
    surface=SURFACE,
    panel=PANEL,
    success=SEV_OK,
    warning=SEV_WARN,
    error=SEV_CRIT,
    dark=True,
    variables={
        # Footer keys pick up the accent instead of the default blue.
        "footer-key-foreground": ACCENT,
        "block-cursor-background": PANEL,
        "block-cursor-foreground": FOREGROUND,
        "block-cursor-text-style": "none",
        "track": TRACK,
    },
)

CSWAP_LIGHT = Theme(
    name="cswap-light",
    primary=ACCENT_LIGHT,
    secondary=MUTED_LIGHT,
    accent=ACCENT_LIGHT,
    foreground=FOREGROUND_LIGHT,
    background=BACKGROUND_LIGHT,
    surface=SURFACE_LIGHT,
    panel=PANEL_LIGHT,
    success=SEV_OK_LIGHT,
    warning=SEV_WARN_LIGHT,
    error=SEV_CRIT_LIGHT,
    dark=False,
    variables={
        "footer-key-foreground": ACCENT_LIGHT,
        "block-cursor-background": PANEL_LIGHT,
        "block-cursor-foreground": FOREGROUND_LIGHT,
        "block-cursor-text-style": "none",
        "track": TRACK_LIGHT,
    },
)
