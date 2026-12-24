"""The page ``cswap tokens --graph --quota`` draws: each per-model weekly limit in this computer's tokens.

One block per per-model window (``token_quota.Block``): a title naming the
window, the titles of the figures, and a row per account, grouped by plan.
A row is its plan's label on the first row of its group, its slot number,
``?`` when it is marked, one cell per closed week, oldest first, a ``│``
that runs down the page at one column, the week still running right of it,
and the row's ``median``, ``last``, ``now`` (the stored reading's
percentage, in its severity colour) and ``change`` (``token_quota.Row``).

Cells
-----
``▁`` to ``█`` is a week's figure in eighths of its plan's scale, rounded
half up and at least ``▁`` (``graph_view.height``); a marked row's figure
above the scale stays at ``█``. ``_`` is a week counted at 0, nothing sent
from this computer; ``░`` a week not counted in full
(``token_quota.Week.cause``); a blank cell a week with no reading from
``token_quota.MIN_PCT`` to ``token_quota.MAX_PCT`` %. A figure takes at most
five characters, three significant digits (:func:`figure`), and a change at
most six (:func:`change_text`).

Widths
------
The page is drawn ``columns`` wide, and :data:`MIN_COLUMNS` wide when that
is less. A row with more closed weeks than fit shows the newest behind
``‹``. While fewer than :data:`MIN_WEEKS` weeks would fit, the figures give
way: ``last`` first, then ``now``, then ``median``, then ``change``.

Legend
------
Under the blocks, wrapped to at most :data:`PROSE_COLUMNS`: what a week's
figure is, the marks a drawn cell or row shows, a line while no closed week
counts yet, while usage readings are not recorded, and while transcripts
are unread, how a figure errs and since when readings are recorded, and
last the sentence ``cswap tokens`` states the estimate in.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from rich.cells import cell_len
from rich.text import Text

from claude_swap import graph_view, list_view
from claude_swap.token_quota import (
    BEFORE, LATE, MAX_PCT, MIN_PCT, OUTLIER_FACTOR, UNCUT, UNREAD, WEIGHTS, Block, QuotaGraph, Row, Week,
)
from claude_swap.tokens import ESTIMATE_NOTE
from claude_swap.usage_bars import Palette

# The narrowest page drawn; a narrower terminal wraps it.
MIN_COLUMNS = graph_view.MIN_COLUMNS
# The widest the prose under the blocks runs.
PROSE_COLUMNS = graph_view.PROSE_COLUMNS
# The fewest weeks a row keeps before the figures give way to them.
MIN_WEEKS = 8
# A longer plan label ends in "…".
LABEL_MAX = 12
# What the label of the accounts without a plan record reads.
UNKNOWN_LABEL = "unknown"
# The largest change, in percent, shown as it is: past it, as after weeks
# used mostly elsewhere, the text would fill its column.
CHANGE_MAX = 999

STILL_READING = "Still reading this computer's logs: ░ weeks may fill in; run again."

_BLOCKS = "▁▂▃▄▅▆▇█"
# Cells before a row's weeks besides its label: a space, two after the
# label, the slot number, the mark and a space.
_LEAD = 1 + 2 + 3 + 1 + 1
_FIGURE_WIDTHS = {"median": 7, "last": 7, "now": 6, "change": 7}
# The figures a row shows, the fullest first (_layout).
_FIGURE_SETS = (("median", "last", "now", "change"), ("median", "now", "change"), ("median", "change"), ("change",), ())


def figure(value: float) -> str:
    """``value`` tokens in at most five characters, three significant
    digits: ``999``, ``1.00k``, ``31.2M``, ``310M``, ``1.00G``; rounded half
    up, the unit picked after rounding."""
    n = math.floor(value + 0.5)
    if n < 1000:
        return str(max(n, 0))
    for power, suffix in enumerate("kMGTP", start=1):
        unit = 1000**power
        for decimals in (2, 1, 0):
            scaled = (2 * n * 10**decimals + unit) // (2 * unit)
            if scaled < 1000:
                whole, part = divmod(scaled, 10**decimals)
                return f"{whole}.{part:0{decimals}d}{suffix}" if decimals else f"{whole}{suffix}"
    return f"{scaled}P"


def change_text(change: float) -> str:
    """A row's change as a whole percent, signed: ``-20%``, ``+5%``, ``0%``,
    and ``>+999%`` above :data:`CHANGE_MAX`, so it leaves its column a blank."""
    whole = math.floor(change * 100 + 0.5)
    if whole > CHANGE_MAX:
        return f">+{CHANGE_MAX}%"
    return f"{whole:+d}%" if whole else "0%"


@dataclass(frozen=True)
class Layout:
    """Where the cells of every row go: the width of the plan labels, the
    cells of closed weeks before the rule (``area``), and the figures
    shown."""

    label_width: int
    area: int
    figures: tuple[str, ...]

    @property
    def rule(self) -> int:
        """The column of the ``│`` rule."""
        return _LEAD + self.label_width + self.area


@dataclass
class _Marks:
    """What the drawn cells and rows show, for the legend: a ``_``, a row cut
    behind ``‹``, the causes of the ``░`` cells and a ``?``."""

    nothing: bool = False
    cut: bool = False
    causes: set[str] = field(default_factory=set)
    marked: bool = False


def _label(row: Row) -> str:
    return graph_view.shorten(row.plan if row.plan is not None else UNKNOWN_LABEL, LABEL_MAX)


def _closed(row: Row) -> tuple[Week, ...]:
    return tuple(week for week in row.weeks if not week.current)


def _layout(rows: Sequence[Row], columns: int) -> Layout:
    """The layout of ``rows``, ``columns`` wide (module docstring, "Widths"):
    the fullest set of figures that leaves room for the longest row's closed
    weeks, or for :data:`MIN_WEEKS` of them."""
    label_width = max((cell_len(_label(row)) for row in rows), default=0)
    longest = max((len(_closed(row)) for row in rows), default=0)

    def room(figures: tuple[str, ...]) -> int:
        return columns - (_LEAD + label_width) - 2 - sum(_FIGURE_WIDTHS[name] for name in figures)

    figures = next((f for f in _FIGURE_SETS if room(f) >= min(longest, MIN_WEEKS)), ())
    return Layout(label_width, max(0, min(room(figures), longest)), figures)


def page_layout(graph: QuotaGraph, columns: int) -> Layout:
    """The layout :func:`draw` draws ``graph``'s blocks in, ``columns`` wide."""
    return _layout([row for block in graph.blocks for row in block.rows], max(columns, MIN_COLUMNS))


def _cell(week: Week, scale: float, palette: Palette, marks: _Marks) -> tuple[str, str]:
    """The glyph of ``week`` on a row of ``scale`` and its style, noted in ``marks``."""
    if week.value is not None:
        if week.value <= 0:
            marks.nothing = True
            return "_", palette.foreground
        return _BLOCKS[graph_view.height(max(1, round(week.value)), max(1, round(scale))) - 1], palette.foreground
    if week.cause is not None:
        marks.causes.add(week.cause)
        return "░", "dim"
    return " ", ""


def _figures(row: Row, page: Layout, palette: Palette) -> Text:
    """The figures of ``row`` the page shows, each right-aligned in its column."""
    text = Text()
    for name in page.figures:
        width = _FIGURE_WIDTHS[name]
        if name == "now":
            if row.now is None:
                text.append(" " * width)
            else:
                text.append(f"{row.now:>{width - 1}.0f}%", style=palette.severity(row.now))
            continue
        value = {"median": row.median, "last": row.last, "change": row.change}[name]
        shown = "" if value is None else change_text(value) if name == "change" else figure(value)
        text.append(f"{shown:>{width}}")
    return text


def _row_line(row: Row, first: bool, scale: float, page: Layout, palette: Palette, marks: _Marks) -> Text:
    """One row: label on its group's first row, slot, mark, weeks, rule, the running week and figures."""
    label = _label(row) if first else ""
    text = Text(" ")
    if label:
        plan = row.record.get("plan") if isinstance(row.record, dict) else None
        style = list_view.plan_style(plan, palette) if isinstance(plan, dict) else palette.muted
        text.append(label, style=style)
    text.append(" " * (page.label_width - cell_len(label) + 2))
    text.append(f"{row.number:>3}", style="dim")
    if row.marked:
        marks.marked = True
        text.append("?", style=palette.sev_warn)
    else:
        text.append(" ")
    text.append(" ")
    past = _closed(row)
    cells: list[tuple[str, str]] = []
    if len(past) > page.area:
        marks.cut = True
        past = past[len(past) - page.area + 1:] if page.area > 1 else ()
        cells.append(("‹", "dim"))
    else:
        cells.append((" " * (page.area - len(past)), ""))
    cells.extend(_cell(week, scale, palette, marks) for week in past)
    cells.append(("│", "dim"))
    running = next((week for week in row.weeks if week.current), None)
    cells.append(_cell(running, scale, palette, marks) if running is not None else (" ", ""))
    graph_view.append_runs(text, cells)
    text.append_text(_figures(row, page, palette))
    text.rstrip()
    return text


def _reached(ts: float) -> str:
    """When the read of the readings reached back to, local: ``Dec 1``, with
    its time where that is not a local midnight (``Dec 1 01:00``), since
    the readings are read by UTC month (``usage_readings.scoped_points``)."""
    moment = datetime.fromtimestamp(ts)
    day = graph_view.local_day(ts)
    return day if moment.time() == datetime.min.time() else f"{day} {moment:%H:%M}"


def _title(block: Block) -> str:
    return f"{block.name}: weighted tokens this computer sent per 100 % of the weekly limit"


def _empty(graph: QuotaGraph) -> str:
    """What the page says while no usage reading is recorded."""
    if graph.recording:
        return (
            "Weekly limits in this computer's tokens: no usage reading is recorded yet. cswap records "
            "the usage readings it fetches while tokens.show is on (cswap list, cswap status, cswap "
            f"auto, the dashboard); a week counts once it has a reading from {MIN_PCT} to {MAX_PCT} %."
        )
    return (
        "Weekly limits in this computer's tokens: no usage reading is recorded. cswap records the "
        "usage readings it fetches only while tokens.show is on, and it is off: cswap config set "
        "tokens.show true turns it on."
    )


def _legend(graph: QuotaGraph, marks: _Marks) -> list[str]:
    """The prose under the blocks, one paragraph per string (module docstring, "Legend")."""
    weights = (
        f"input {WEIGHTS.input:g}, cache write {WEIGHTS.cache_write:g}, cache read {WEIGHTS.cache_read:g}, "
        f"output {WEIGHTS.output:g}"
    )
    out = [
        "│ now: right of it the week still running. A week is the weighted tokens this computer sent "
        "from its start until its usage reading stood at its highest whole percent from "
        f"{MIN_PCT} to {MAX_PCT} (in a closed week, at a whole hour), × 100 ÷ that percent; weights: "
        f"{weights}. Blank: no such reading. change: the last week against the median of the weeks "
        "before it."
    ]
    scale = "Each plan has a scale of its own."
    if marks.nothing:
        scale += " _ nothing sent from this computer."
    if marks.cut:
        scale += " ‹ older weeks left out."
    out.append(scale)
    causes = []
    coverage = graph.coverage
    if BEFORE in marks.causes and coverage is not None and coverage.history_from is not None:
        since = graph_view.local_day(coverage.history_from)
        models_from = coverage.models_from
        if models_from is not None and models_from > coverage.history_from:
            since += f"; per model {graph_view.local_day(models_from)}"
        causes.append(f"began before the history ({since})")
    if UNREAD in marks.causes or (BEFORE in marks.causes and (coverage is None or coverage.history_from is None)):
        causes.append("not fully read yet")
    if UNCUT in marks.causes:
        causes.append(f"no percent from {MIN_PCT} to {MAX_PCT} stood at a whole hour")
    if LATE in marks.causes:
        before = f" before {_reached(graph.complete_from)}" if graph.complete_from is not None else ""
        causes.append(f"the readings{before} were not read in time (--weeks N reads fewer)")
    if causes:
        out.append("░ not counted in full: " + ", or ".join(causes) + ".")
    if marks.marked:
        out.append(
            f"? over {OUTLIER_FACTOR:g}× from its plan's median: tokens credited to the wrong account, "
            "or use this computer cannot see."
        )
    if all(row.median is None for block in graph.blocks for row in block.rows):
        out.append(
            "No closed week counts yet: median, last and change fill in as weeks close with a reading "
            f"from {MIN_PCT} to {MAX_PCT} %."
        )
    if not graph.recording:
        out.append("Usage readings are recorded only while tokens.show is on.")
    if coverage is not None and not coverage.complete:
        out.append(STILL_READING)
    readings = f" Readings recorded since {graph_view.local_day(graph.readings_from)}." if graph.readings_from else ""
    out.append(
        f"Whole percents put a figure up to 1/pct off (5 % at {MIN_PCT} %); use elsewhere makes it low."
        + readings
    )
    out.append(ESTIMATE_NOTE)
    return out


def draw(graph: QuotaGraph, columns: int, palette: Palette) -> list[Text]:
    """The page for ``graph``, ``columns`` wide (:data:`MIN_COLUMNS` at
    least), one ``Text`` per line, styled in ``palette`` (module
    docstring)."""
    columns = max(columns, MIN_COLUMNS)
    prose = min(columns, PROSE_COLUMNS)
    if graph.readings_from is None:
        return list_view.wrap(Text(_empty(graph), style="dim"), prose)
    if not graph.blocks:
        return list_view.wrap(
            Text("No per-model weekly window, such as Fable, is in these accounts' usage readings.", style="dim"),
            prose,
        )
    page = page_layout(graph, columns)
    marks = _Marks()
    lines: list[Text] = []
    for block in graph.blocks:
        lines.extend(list_view.wrap(_title(block), prose))
        if page.figures:
            titles = "".join(f"{name:>{_FIGURE_WIDTHS[name]}}" for name in page.figures)
            lines.append(Text.assemble(" " * (page.rule + 2), (titles, "dim")))
        for i, row in enumerate(block.rows):
            first = i == 0 or row.plan != block.rows[i - 1].plan
            lines.append(_row_line(row, first, block.scales.get(row.plan, 0.0), page, palette, marks))
    for paragraph in _legend(graph, marks):
        lines.extend(list_view.wrap(Text(paragraph, style="dim"), prose))
    return lines
