"""The terminal layout of ``cswap list`` and ``cswap status``: usage bars.

When stdout is a terminal (``printer.stdout_is_terminal``), the account views draw
each usage window as a bar in the style of ``cswap watch``, colour the
figures by severity, and set the account header and the running instances
in columns. Output that is piped or captured keeps the plain text layout,
byte for byte, because scripts and the TUI's captured actions read it. So
does a window too narrow for the widest row with the shortest bar
(``BarLayout.fits``), which would otherwise wrap.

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
import time
from datetime import datetime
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
from claude_swap.usage_rows import UsageRow, pct_text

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
# label, a countdown in days and "(ahead of pace)") needs 77 columns in
# ``cswap list`` and keeps its bars on a window of 80.
ROW_BAR_MIN = 10

# The countdown column, so the pace mark after it lines up: "(in 6d 17h)".
_COUNTDOWN_W = 11

_console: Console | None = None

# The colour depth the Console renders at. "auto" lets Rich detect it (see
# the module docstring). Tests pin it, since Windows ignores the variables.
_COLOR_SYSTEM = "auto"


@dataclass(frozen=True)
class BarLayout:
    """What the bar rows of one view need: the palette, the terminal width,
    the columns before each row's tree glyph, the auto-switch lines, and the
    widest label and widest tail (everything after the bar) of all the rows
    the view shows, so every account's bars share one column and one width.
    With ``reset_header`` the view names the reset column once, in its heading
    (``list_heading``), and the rows leave the word out."""

    palette: Palette
    columns: int
    indent: int
    threshold: float | None
    weekly_threshold: float | None
    label_width: int
    tail_width: int
    reset_header: bool = False

    @property
    def bar_width(self) -> int:
        """Bar cells: as many as the terminal leaves beside the widest label
        and tail, within ``ROW_BAR_MIN``..``BAR_MAX``."""
        return max(ROW_BAR_MIN, min(BAR_MAX, self._room))

    @property
    def plan_end(self) -> int:
        """The column the figures of a bar row end at: where the account
        header right-aligns its Active badge and plan."""
        return self.indent + 2 + (self.label_width + 1) + 1 + self.bar_width + 1 + 4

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


def make_layout(
    indent: int,
    threshold: float | None,
    weekly_threshold: float | None,
    labels: Iterable[str],
    tails: Iterable[int],
    *,
    reset_header: bool = False,
) -> BarLayout:
    """A ``BarLayout`` for the current terminal and CLI theme, fitted to the
    labels and tail widths (``tail_width``) of the rows the view shows.
    A terminal of 16 colours gets ``Palette.BASIC``."""
    if _get_console().color_system == "standard":
        palette = Palette.BASIC
    elif printer.current_theme() == "light":
        palette = Palette.LIGHT
    else:
        palette = Palette.DARK
    return BarLayout(
        palette=palette,
        columns=shutil.get_terminal_size((100, 24)).columns,
        indent=indent,
        threshold=threshold,
        weekly_threshold=weekly_threshold,
        label_width=max((len(label) for label in labels), default=0),
        tail_width=max(tails, default=0),
        reset_header=reset_header,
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


def countdown_style(row: UsageRow, palette: Palette) -> str:
    """The countdown's colour: the ok colour when a window at or over the
    warn band resets soon (relief is in sight), dim otherwise."""
    if row.pct is None or row.resets_in_s is None or row.pct < WARN_PCT:
        return "dim"
    limit = _RELIEF_5H_S if row.label == FIVE_HOUR_LABEL else _RELIEF_S
    return palette.sev_ok if row.resets_in_s <= limit else "dim"


def _tz_name(at: float) -> str:
    """The local time zone's name at the epoch time ``at``: ``EST``, or
    ``UTC+05:30`` where the system gives a long name."""
    local = datetime.fromtimestamp(at).astimezone()
    name = local.strftime("%Z")
    if name.isascii() and 0 < len(name) <= 5:
        return name
    offset = local.strftime("%z")
    return f"UTC{offset[:3]}:{offset[3:]}" if offset else "UTC"


def _sentence(text: str) -> str:
    """``text`` with its first letter capitalised, for the notes whose wording
    the other views print in lower case."""
    return text[:1].upper() + text[1:]


def _reset_text(row: UsageRow, palette: Palette, prefix: str) -> Text:
    """``Resets Dec 17 13:29 EST (in 1d 14h)``: the clock and zone, then the
    countdown in brackets. An empty ``prefix`` leaves the word out."""
    countdown, clock = row.reset
    zone = _tz_name(time.time() + row.resets_in_s) if row.resets_in_s is not None else _tz_name(time.time())
    text = Text(f"{prefix} {clock:<12} {zone}".lstrip(), style=palette.muted)
    if row.kind != "passed":
        text.append(" (in ", style="dim")
        text.append(countdown, style=countdown_style(row, palette))
        text.append(")", style="dim")
        text.append(" " * (_COUNTDOWN_W - len(countdown) - 5))
    return text


def _marker_style(marker: str, palette: Palette) -> str:
    return palette.sev_crit if "(!)" in marker else palette.sev_warn


def _append_tail(
    text: Text, row: UsageRow, palette: Palette, stale: bool, reset_header: bool
) -> None:
    """Everything after the bar: figure, reset, spend, the pace mark. Under a
    ``reset_header`` an upcoming reset drops its word. A passed reset and a
    rejection's end keep theirs, since the heading does not describe them."""
    pct_style = palette.severity(row.pct)
    if stale:
        pct_style = f"{pct_style} dim"
    if row.kind == "rejected":
        text.append("Rejected", style=palette.sev_crit)
        if row.reset is not None:
            text.append("   ")
            text.append(_reset_text(row, palette, "Until"))
        return
    text.append(
        pct_text(row), style=pct_style if row.pct is not None else palette.muted
    )
    if row.kind == "passed":
        if row.reset:
            text.append("   ")
            text.append(_reset_text(row, palette, "Reset"))
        return
    if row.reset is not None:
        text.append("   ")
        text.append(_reset_text(row, palette, "" if reset_header else "Resets"))
    if row.kind == "spend" and row.amounts:
        text.append(f"   {row.amounts}", style=palette.muted)
    if row.marker:
        text.append(f"  ({_sentence(row.marker.strip(' ()'))})", style=_marker_style(row.marker, palette))


def tail_width(row: UsageRow, *, reset_header: bool = False) -> int:
    """Columns the row takes after its bar (``_append_tail``)."""
    text = Text()
    _append_tail(text, row, Palette.DARK, False, reset_header)
    return cell_len(text.plain)


def usage_row_text(row: UsageRow, layout: BarLayout, *, stale: bool = False) -> Text:
    """One bar row, sans tree glyph:
    ``7d:     ━━━━━━━━━╸──────────╴ ──   38%   Resets Dec 7 03:59 EST (in 6d 1h)``."""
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
            gap=True,
        )
    )
    text.append(" ")
    _append_tail(text, row, palette, stale, layout.reset_header)
    return text


def list_heading(title: str, layout: BarLayout) -> Text:
    """The first line of ``cswap list``: the title, and with ``reset_header``
    the name of the reset column over the clocks."""
    text = Text(title, style="bold")
    if layout.reset_header:
        # The clocks start three columns after the figures.
        text.append(" " * (layout.plan_end + 3 - cell_len(title)))
        text.append("Resets", style=f"not bold {layout.palette.muted}")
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
    plan_end: int | None = None,
) -> Text:
    """`` 1  mujo  mujo@example.com  [Org]   ACTIVE   · Ultra``: the number
    dim, the alias bold in the accent, the email muted (bold when there is
    no alias), the ACTIVE badge on the accent (``[ACTIVE]`` without colour).
    ``usable_in`` (``cswap list --usable-first``) ends the line with
    ``· Usable in 40m`` for an account at its limit.

    With ``plan_end`` (the column the bar rows' figures end at) the badge and
    the plan sit right-aligned there, over the figures, and the name is cut
    with an ellipsis to the room left of them."""
    name = Text()
    if alias:
        name.append(alias, style=f"bold {palette.accent}")
        name.append(f"  {email}", style=palette.muted)
    else:
        name.append(email, style="bold")
    if tag:
        name.append(f"  [{tag}]", style="dim")
    if disabled:
        name.append("  (Disabled)", style=palette.muted)
    badge = Text()
    if active:
        if printer.colors_enabled():
            badge.append(" ACTIVE ", style=f"bold {palette.background} on {palette.accent}")
        else:
            badge.append("[ACTIVE]")
    plan_text = Text()
    if plan:
        plan_text.append(subscription.plan_label(plan) or "", style=plan_style(plan, palette))
        if plan_age:
            plan_text.append(f" ({plan_age})", style="dim")
    usable = Text(f"  · Usable in {usable_in}" if usable_in else "", style=palette.muted)

    text = Text()
    text.append(f"{num:>3}  ", style="dim")
    if plan_end is None:
        text.append(name)
        if active:
            text.append("  ")
            text.append(badge)
        if plan:
            text.append("  · ", style=palette.muted)
            text.append(plan_text)
        text.append(usable)
        return text
    right = Text()
    for part in (badge, plan_text):
        if part.plain:
            right.append("  " if right.plain else "")
            right.append(part)
    room = plan_end - cell_len(right.plain) - 5 - 2
    if cell_len(name.plain) > room >= 8:
        name.truncate(room, overflow="ellipsis")
    text.append(name)
    if right.plain:
        text.append(" " * max(2, plan_end - cell_len(text.plain) - cell_len(right.plain)))
        text.append(right)
    text.append(usable)
    return text


def rule(columns: int) -> Text:
    """A dim line across the whole window that separates the sections."""
    return Text("─" * columns, style="dim")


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


def _split_worktree(cwd: str) -> tuple[str, str | None]:
    """``(repository, worktree)`` of a Claude Code worktree path, else
    ``(cwd, None)``."""
    repo, found, name = cwd.partition("/.claude/worktrees/")
    return (repo, name) if found else (cwd, None)


def _folder(path: str) -> str:
    return path.rstrip("/").rpartition("/")[2] or path


def _wrap_names(names: list[str], width: int) -> list[str]:
    """``names`` joined by commas on as few lines as fit ``width``."""
    lines: list[str] = []
    for i, name in enumerate(names):
        piece = name + ("," if i < len(names) - 1 else "")
        if lines and cell_len(f"{lines[-1]} {piece}") <= width:
            lines[-1] += f" {piece}"
        else:
            lines.append(piece)
    return lines


def session_lines(
    sections: list[tuple[Text, dict[tuple[str, str], dict[str, int]]]],
    palette: Palette,
    columns: int,
) -> list[Text]:
    """The running sessions under their accounts: a heading per account, then
    one row per entrypoint and repository, the worktrees (or the session
    count) after the name; the full path is left out::

          2  alex@example.com
             ├ ● Desktop  webapp  fix-login-form, dark-mode
             └ ● CLI      api     (2 sessions)
    """
    out: list[Text] = []
    for heading, groups in sections:
        rows: dict[tuple[str, str], dict] = {}
        for (label, cwd), counts in groups.items():
            repo, worktree = _split_worktree(cwd)
            row = rows.setdefault(
                (label, repo), {"name": _folder(repo), "trees": [], "sessions": 0, "ide": 0}
            )
            if worktree:
                n = counts["sessions"]
                row["trees"].append(worktree + (f" ×{n}" if n > 1 else ""))
            else:
                row["sessions"] += counts["sessions"]
            row["ide"] += counts["ide"]
        label_w = max(cell_len(label) for label, _repo in rows)
        name_w = max(cell_len(row["name"]) for row in rows.values())
        out.append(heading)
        for index, ((label, _repo), row) in enumerate(rows.items()):
            last = index == len(rows) - 1
            lead = 5 + 2 + 2 + label_w + 2 + name_w + 2
            names = _wrap_names(row["trees"], max(columns - lead, 20))
            extra = _count_text({"sessions": row["sessions"], "ide": row["ide"]}, palette)
            show_count = (row["sessions"] > 1 and not row["trees"]) or row["ide"]
            tint = _instance_tint(label, palette)
            for j in range(max(len(names), 1)):
                text = Text(" " * 5)
                text.append(("└" if last else "├") if j == 0 else ("" if last else "│"), style="dim")
                text.append(" ")
                if j == 0:
                    text.append("● ", style=tint)
                    text.append(f"{label:<{label_w}}  ", style=tint)
                    text.append(f"{row['name']:<{name_w}}  ")
                else:
                    text.append(" " * (2 + label_w + 2 + name_w + 2))
                if j < len(names):
                    text.append(names[j], style=palette.muted)
                if j == max(len(names), 1) - 1 and show_count:
                    text.append(" " if names else "")
                    text.append(extra)
                text.rstrip()
                out.append(text)
    return out
