"""The terminal layout of ``cswap list`` and ``cswap status``: usage bars.

When stdout is a terminal (``printer.stdout_is_terminal``), the account views draw
each usage window as a bar in the style of ``cswap watch``, colour the
figures by severity, and set the account header and the running instances
in columns. Output that is piped or captured keeps the plain text layout,
byte for byte, because scripts and the TUI's captured actions read it. So
does a window too narrow for the widest row with the shortest bar
(``BarLayout.fits``), which would otherwise wrap. On a terminal, a header
too wide with its ``previous:`` figure prints that figure on a line of its
own, in either layout; piped output keeps it on the header line.

The pieces here are built as Rich ``Text`` and turned into a string by
``to_ansi``, which goes through ``printer.colors_enabled`` like every other
line: with colour off (``NO_COLOR``, ``TERM=dumb``) the layout stays and the
colour goes. Rich picks the colour depth the terminal supports (truecolor,
256 or 16 colours): from ``COLORTERM`` and ``TERM`` on macOS and Linux,
from the console's features on Windows.
"""

from __future__ import annotations

import io
import shutil
from collections.abc import Iterable
from dataclasses import dataclass

from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from claude_swap import printer, subscription
from claude_swap.oauth import FIVE_HOUR_LABEL
from claude_swap.usage_bars import (
    BAR_MAX,
    WARN_PCT,
    Palette,
    bar_cells,
    switch_line,
)
from claude_swap.usage_rows import UsageRow, pct_text, shows_cell, token_cell_text

# How close a reset must be before its countdown reads as relief in sight
# (``countdown_style``): an hour for the 5h window, a day for the others.
_RELIEF_5H_S = 3600.0
_RELIEF_S = 86400.0

# Instance labels that name a Claude Code entrypoint rather than an IDE
# (``printer._ENTRYPOINT_LABELS``). Any other label is an IDE's name.
_ENTRYPOINT_TINTS = {
    "CLI": "accent",
    "Desktop": "info",
    "SDK": "muted",
    "MCP": "muted",
    "Agent": "muted",
    "Remote": "muted",
}

# The shortest bar of this layout. Two cells under ``usage_bars.BAR_MIN``,
# the floor of the TUI card, so that the widest usual block (a five-letter
# label, a countdown in days and "(ahead of pace)") needs 79 columns and
# keeps its bars on a window of 80.
ROW_BAR_MIN = 10

_console: Console | None = None

# The colour depth the Console renders at. "auto" lets Rich detect it (see
# the module docstring). Tests pin it, since Windows ignores the variables.
_COLOR_SYSTEM = "auto"


@dataclass(frozen=True)
class BarLayout:
    """What the bar rows of one view need: the palette, the terminal width,
    the columns before each row's tree glyph, the auto-switch lines, and the
    widest label and widest tail (everything after the bar) of all the rows
    the view shows, so every account's bars share one column and one width."""

    palette: Palette
    columns: int
    indent: int
    threshold: float | None
    weekly_threshold: float | None
    label_width: int
    tail_width: int

    @property
    def bar_width(self) -> int:
        """Bar cells: as many as the terminal leaves beside the widest label
        and tail, within ``ROW_BAR_MIN``..``BAR_MAX``."""
        return max(ROW_BAR_MIN, min(BAR_MAX, self._room))

    @property
    def fits(self) -> bool:
        """Whether the widest row fits the terminal with a bar of at least
        ``ROW_BAR_MIN`` cells. When it doesn't, the view prints its plain layout
        instead of rows that wrap."""
        return self._room >= ROW_BAR_MIN

    @property
    def _room(self) -> int:
        """Columns left for the bar beside the widest label and tail."""
        # tree glyph and space, "label:", space, bar, space, tail
        return self.columns - self.indent - 2 - (self.label_width + 1) - 1 - 1 - self.tail_width


def palette() -> Palette:
    """The palette of the current terminal and CLI theme: ``Palette.BASIC``
    on a terminal of 16 colours, else the light or the dark one."""
    if _get_console().color_system == "standard":
        return Palette.BASIC
    if printer.current_theme() == "light":
        return Palette.LIGHT
    return Palette.DARK


def make_layout(
    indent: int,
    threshold: float | None,
    weekly_threshold: float | None,
    labels: Iterable[str],
    tails: Iterable[int],
) -> BarLayout:
    """A ``BarLayout`` in the current :func:`palette`, fitted to the
    terminal and to the labels and tail widths (``tail_width``) of the rows
    the view shows."""
    return BarLayout(
        palette=palette(),
        columns=shutil.get_terminal_size((100, 24)).columns,
        indent=indent,
        threshold=threshold,
        weekly_threshold=weekly_threshold,
        label_width=max((len(label) for label in labels), default=0),
        tail_width=max(tails, default=0),
    )


def _get_console() -> Console:
    """The Console that renders every line, created once. It writes to a
    buffer, but detects the colour depth of the real terminal
    (``_COLOR_SYSTEM``)."""
    global _console
    if _console is None:
        _console = Console(
            file=io.StringIO(),
            color_system=_COLOR_SYSTEM,
            force_terminal=True,
            legacy_windows=False,
            width=10_000,
            highlight=False,
            markup=False,
            emoji=False,
            soft_wrap=True,
        )
    return _console


def to_ansi(text: Text) -> str:
    """``text`` as a string for ``print``: styled when colour is on, plain
    otherwise. No wrapping and no trailing newline."""
    if not printer.colors_enabled():
        return text.plain
    console = _get_console()
    with console.capture() as capture:
        console.print(text, end="")
    return capture.get()


def wrap(text: Text | str, columns: int) -> list[Text]:
    """``text`` word-wrapped into lines of at most ``columns`` cells, each
    without trailing blanks; a word longer than a line is folded. A width
    under one cell is taken as one, and one under the widest character of
    ``text`` as that character's width, so no character is lost. The
    layout settings ``text`` carries (``justify``, ``overflow``,
    ``no_wrap``) are not passed on: they change no line, here or where a
    line is drawn."""
    source = Text(text) if isinstance(text, str) else text.copy()
    source.justify = source.overflow = source.no_wrap = None
    widest = max(map(cell_len, set(source.plain)), default=1)
    lines = list(source.wrap(
        _get_console(), max(1, columns, widest), justify="left", overflow="fold", no_wrap=False
    ))
    for line in lines:
        line.rstrip()
    return lines


def countdown_style(row: UsageRow, palette: Palette) -> str:
    """The countdown's colour: the ok colour when a window at or over the
    warn band resets soon (relief is in sight), dim otherwise."""
    if row.pct is None or row.resets_in_s is None or row.pct < WARN_PCT:
        return "dim"
    limit = _RELIEF_5H_S if row.label == FIVE_HOUR_LABEL else _RELIEF_S
    return palette.sev_ok if row.resets_in_s <= limit else "dim"


def _marker_style(marker: str, palette: Palette) -> str:
    return palette.sev_crit if "(!)" in marker else palette.sev_warn


def _append_tail(text: Text, row: UsageRow, palette: Palette, stale: bool) -> None:
    """Everything after the bar: figure, reset, countdown, marker."""
    pct_style = palette.severity(row.pct)
    if stale:
        pct_style = f"{pct_style} dim"
    if row.kind == "rejected":
        text.append("rejected", style=palette.sev_crit)
        if row.reset is not None:
            countdown, clock = row.reset
            text.append(f"   until {clock:<12}  ", style=palette.muted)
            text.append(f"in {countdown}", style="dim")
        return
    text.append(
        pct_text(row), style=pct_style if row.pct is not None else palette.muted
    )
    if shows_cell(row):
        text.append("   ")
        text.append(token_cell_text(row.tokens), style="dim" if stale else "")
    if row.kind == "passed":
        clock = row.reset[1] if row.reset else ""
        text.append(f"   {'reset':<6} {clock}", style=palette.muted)
        return
    if row.reset is not None:
        countdown, clock = row.reset
        text.append(f"   resets {clock:<12}  ", style=palette.muted)
        if row.kind == "spend":
            text.append(row.amounts or "", style=palette.muted)
            return
        text.append(f"in {countdown}", style=countdown_style(row, palette))
    elif row.kind == "spend":
        text.append(f"   {row.amounts}", style=palette.muted)
        return
    if row.marker:
        text.append(row.marker, style=_marker_style(row.marker, palette))


def tail_width(row: UsageRow) -> int:
    """Columns the row takes after its bar (``_append_tail``)."""
    text = Text()
    _append_tail(text, row, Palette.DARK, False)
    return cell_len(text.plain)


def usage_row_text(row: UsageRow, layout: BarLayout, *, stale: bool = False) -> Text:
    """One bar row, sans tree glyph:
    ``7d:     ━━━━━━━━━╸──────────┃──   38%   resets Dec 7 03:59   in 6d 1h``."""
    palette = layout.palette
    text = Text()
    text.append(f"{row.label + ':':<{layout.label_width + 1}} ", style=palette.muted)
    text.append(
        bar_cells(
            row.pct,
            layout.bar_width,
            stale=stale,
            threshold=switch_line(row.label, layout.threshold, layout.weekly_threshold),
            palette=palette,
        )
    )
    text.append(" ")
    _append_tail(text, row, palette, stale)
    return text


def login_row_text(label: str, body: str, expired: bool, layout: BarLayout) -> Text:
    """The login-expiry row, its body under the figures of the bar rows
    above it, in the critical colour once the login has expired."""
    palette = layout.palette
    pad = " " * (layout.bar_width + 1)
    text = Text()
    text.append(f"{label + ':':<{layout.label_width + 1}} ", style=palette.muted)
    text.append(pad + body, style=palette.sev_crit if expired else palette.muted)
    return text


def tree(lines: list[Text]) -> list[Text]:
    """Prefix each line with ``├`` and the last with ``└``, dimmed."""
    out = []
    for j, line in enumerate(lines):
        glyph = "└" if j == len(lines) - 1 else "├"
        out.append(Text.assemble((glyph, "dim"), " ", line))
    return out


def plan_style(plan: dict, palette: Palette) -> str:
    """The plan badge's colour: Pro muted, Max the accent, Ultra bold accent,
    Team and Enterprise the info tint, a lapsed subscription the warn colour."""
    if subscription.is_expired(plan):
        return palette.sev_warn
    label = subscription.plan_label(plan) or ""
    if label.startswith("Ultra"):
        return f"bold {palette.accent}"
    if label.startswith("Max"):
        return palette.accent
    if label in ("Team", "Enterprise"):
        return palette.info
    return palette.muted


def account_header(
    palette: Palette,
    num: int | str,
    email: str,
    *,
    alias: str | None,
    tag: str | None,
    active: bool,
    disabled: bool,
    plan: dict | None,
    plan_age: str | None,
    usable_in: str | None = None,
    tokens: tuple[str, str] | None = None,
    previous: str | None = None,
) -> Text:
    """Return one account's header in the bar layout.

    `` 1  mujo  mujo@example.com  [Org]   ACTIVE   · Ultra  · ↑9.8G ↓41.2M since Nov 14``:
    the number dim, the alias bold in the accent, the email muted (bold when
    there is no alias), the ACTIVE badge on the accent (``[ACTIVE]`` without
    colour), then the plan, ``· usable in 40m`` for an account at its limit
    when ``usable_in`` is given (``cswap list --usable-first``) and, when the
    view shows them, the tokens of the billing period as ``(figures, since)``
    and those of the period before it as ``  · previous: ↑2.3G ↓17.0M``.
    """
    text = Text()
    text.append(f"{num:>3}  ", style="dim")
    if alias:
        text.append(alias, style=f"bold {palette.accent}")
        text.append(f"  {email}", style=palette.muted)
    else:
        text.append(email, style="bold")
    if tag:
        text.append(f"  [{tag}]", style="dim")
    if active:
        text.append("  ")
        if printer.colors_enabled():
            text.append(
                " ACTIVE ", style=f"bold {palette.background} on {palette.accent}"
            )
        else:
            text.append("[ACTIVE]")
    if disabled:
        text.append("  (disabled)", style=palette.muted)
    if plan:
        text.append("  · ", style=palette.muted)
        text.append(subscription.plan_label(plan) or "", style=plan_style(plan, palette))
        if plan_age:
            text.append(f" ({plan_age})", style="dim")
    if usable_in:
        text.append(f"  · usable in {usable_in}", style=palette.muted)
    if tokens:
        figures, since = tokens
        text.append("  · ", style=palette.muted)
        text.append(figures)
        text.append(f" since {since}", style="dim")
    if previous:
        text.append("  · ", style=palette.muted)
        _append_previous(text, previous)
    return text


def previous_line(previous: str, indent: int) -> Text:
    """A header's ``previous:`` figure on a line of its own, ``indent`` columns in."""
    return _append_previous(Text(" " * indent), previous)


def _append_previous(text: Text, previous: str) -> Text:
    """Append ``previous: ↑2.3G ↓17.0M`` to ``text``: the label dim, the figures unstyled."""
    text.append("previous: ", style="dim")
    text.append(previous)
    return text


def visible_width(line: str) -> int:
    """The columns ``line`` takes on a terminal: its colour codes take none."""
    return cell_len(Text.from_ansi(line).plain)


def _instance_tint(label: str, palette: Palette) -> str:
    return getattr(palette, _ENTRYPOINT_TINTS.get(label, "violet"))


def _count_text(counts: dict[str, int], palette: Palette) -> Text:
    """``(2 sessions, IDE)`` with the number in the accent."""
    text = Text()
    text.append("(", style="dim")
    sessions = counts["sessions"]
    if sessions:
        text.append(str(sessions), style=palette.accent)
        text.append(f" session{'s' if sessions > 1 else ''}", style="dim")
    if counts["ide"]:
        text.append(", IDE" if sessions else "IDE", style="dim")
    text.append(")", style="dim")
    return text


def instance_lines(
    groups: Iterable[tuple[tuple[str, str], dict[str, int]]],
    palette: Palette,
    columns: int,
) -> list[Text]:
    """The running-instances rows, busiest first, each label in its
    entrypoint's tint: ``  ● CLI      ~/workspace/x   (2 sessions)``. The
    counts line up after the longest path while every row fits ``columns``,
    and follow their own path otherwise, so one long path doesn't make every
    row wrap."""
    items = sorted(groups, key=lambda item: -(item[1]["sessions"] + item[1]["ide"]))
    if not items:
        return []
    label_w = max(cell_len(label) for (label, _cwd), _c in items)
    aligned = _instance_rows(items, palette, label_w, max(cell_len(cwd) for (_l, cwd), _c in items))
    if all(cell_len(row.plain) <= columns for row in aligned):
        return aligned
    return _instance_rows(items, palette, label_w, 0)


def _instance_rows(
    items: list[tuple[tuple[str, str], dict[str, int]]],
    palette: Palette,
    label_w: int,
    path_w: int,
) -> list[Text]:
    """One row per instance group, labels padded to ``label_w`` and paths to
    ``path_w`` (0: no padding)."""
    out = []
    for (label, cwd), counts in items:
        tint = _instance_tint(label, palette)
        text = Text("  ")
        text.append("●", style=tint)
        text.append(" ")
        text.append(label + " " * (label_w - cell_len(label)), style=tint)
        text.append("  ")
        text.append(cwd + " " * max(0, path_w - cell_len(cwd)))
        text.append("  ")
        text.append(_count_text(counts, palette))
        out.append(text)
    return out
