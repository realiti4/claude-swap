"""The page ``cswap tokens --graph`` draws: each account's tokens per usage window.

Each account gets the header ``cswap list`` draws in its bar layout
(``list_view.account_header``) with the number, alias, email, organization
tag and plan, and without the rest of it: the ACTIVE badge, the
``(disabled)`` marker, the plan's age, ``usable in`` and the token suffix
(``· ↑… ↓… since``, ``previous:``), since the page shows history, not the
live slot, and its rows hold the tokens. It adds the stored reading's age
(``· last read 3h ago``) while a row shows its percentage and the reading
is older than :data:`AGE_SHOWN_S`. One row per measure of its
``token_series.AccountSeries`` follows: the billing period, the weekly
window, each per-model window and the 5-hour window. A row without a window
is not drawn. A row holds one cell per window, oldest first, then a ``│``
that runs down the page at one column, the running window right of it, and
the row's ``peak``, ``last`` and ``now`` (``token_series.Series``),
followed by the stored reading's percentage while its window still runs.

Cells
-----
``▁`` to ``█`` is the tokens a window sent in eighths of the row's peak,
rounded half up, and at least ``▁`` for anything sent (:func:`height`);
``_`` is a window that sent nothing; ``░`` is one ``Series.shown`` does not
draw with a height: it began before the history, unread transcripts could
add to it or move it (``token_series.complete``) or keep the rebuild
unchecked, or it is a 5-hour window rebuilt from requests that the recorded
readings have not confirmed. ``≈``
after a row's label says the row draws rebuilt windows. The peak and the
scale are the whole row's, so a cell reads the same at every width and
beside every other account. A figure takes at most four characters
(:func:`figure`), and ``≥`` marks a running window that is not counted in
full yet; a running window whose bounds do not stand
(``Series.now_confirmed``), such as one rebuilt from requests while a
transcript is unread, has no figure and no percentage.

Widths
------
The page is drawn ``columns`` wide, and :data:`MIN_COLUMNS` wide when that
is less. A row with more past windows than fit shows the newest of them
behind ``‹``. While fewer than :data:`MIN_WINDOWS` windows would fit, the
figures give way, ``last`` first, then ``peak``, then ``now``; the labels and
the percentage stay (:func:`page_layout`). The figures' titles go on the
account's header line when it leaves room for them, else on a line of
their own, and the cells start further right when that brings the titles
onto the header line. A header wider than the page loses the end of its
email first, then of its alias, then its own end.

Legend
------
Under the rows, wrapped to at most :data:`PROSE_COLUMNS`: what the columns
are, how a row is scaled, and only the marks a drawn cell shows (``_``,
``‹`` and each cause of a ``░``; with ``tokens.show`` off, that of a
rebuilt window names the setting, since no usage reading is then recorded
to confirm it); the still-reading line while transcripts are unread; and
last the sentence ``cswap tokens`` states the estimate in.

Tall
----
:func:`tall` draws the same rows three lines high, for ``--tall``: a
window's height is :data:`TALL_STEPS` steps of the row's peak, eight a
line, and ``░`` and ``_`` sit on the lowest line. The peak and 0 label an
axis left of the windows, and a line under them gives the start of some:
every billing period's, the first week's of each month, the first 5-hour
window's of each day, the newest first wherever a date fits before the
next one, and right of the rule the running window's (its time of day for
a 5-hour window whose bounds stand). A window takes two cells and a
billing period :data:`BILLING_CELLS`, so its date fits under it, while
that leaves room for three periods beside the ``‹`` of a cut row, or for
each where there are fewer. ``now`` and the percentage follow the running
window on the first line and ``last`` on the second while that leaves the
windows :data:`MIN_TALL_CELLS` cells, or all the longest row takes; else
the percentage alone stays. A row cut to its newest windows shows ``‹`` on
its lowest line.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from rich.cells import cell_len
from rich.text import Text

from claude_swap import list_view, token_series
from claude_swap.token_series import GraphAccount, Series, TokenGraph, Window
from claude_swap.tokens import ESTIMATE_NOTE
from claude_swap.usage_bars import Palette

# The narrowest page drawn; a narrower terminal wraps it.
MIN_COLUMNS = 40
# The widest the prose under the rows runs.
PROSE_COLUMNS = 80
# The fewest windows a row keeps before the figures give way to them.
MIN_WINDOWS = 16
# A longer row label ends in "…".
LABEL_MAX = 12
# A reading older than this shows its age on the account's header.
AGE_SHOWN_S = 3600.0

TITLE = "Tokens this computer sent per window (input + cache): the use, not the limit"
STILL_READING = "Still reading this computer's logs: ░ windows may fill in; run again."

_BLOCKS = "▁▂▃▄▅▆▇█"
# Cells before a row's label: the indent, the tree glyph and a space.
_LEAD = 7
_FIGURE_W = 7
_PCT_W = 5
# The figures a row shows, the fullest first (_layout).
_FIGURE_SETS = (("peak", "last", "now"), ("peak", "now"), ("now",), ())

# The causes of a ░ cell, in the order the legend names them.
_BEFORE, _UNREAD, _REBUILT = "before", "unread", "rebuilt"

# The steps of a window's height in the tall form, eight on each of its lines.
TALL_STEPS = 24
# The cells a billing period takes in the tall form, its date under it.
BILLING_CELLS = 7
# The fewest cells of windows the tall form keeps before its figures give way.
MIN_TALL_CELLS = 16
# Cells before a measure's label in the tall form, of its axis label, and of
# any other window.
_TALL_INDENT = 5
_AXIS_W = 5
_WINDOW_CELLS = 2

_ROW_SCALE = "Each row is scaled to its peak."
_TALL_SCALE = "Each measure is scaled to the peak on its axis."


def figure(n: int) -> str:
    """``n`` tokens in at most four characters: ``999``, ``1.0k``, ``10k``,
    ``910M``, ``3.6G``. One decimal while the value rounds below 10 of its
    unit, whole numbers above; rounded half up, the unit picked after
    rounding."""
    if n < 1000:
        return str(n)
    for power, suffix in enumerate("kMGTP", start=1):
        unit = 1000**power
        tenths = (n * 10 + unit // 2) // unit
        if tenths < 100:
            return f"{tenths // 10}.{tenths % 10}{suffix}"
        whole = (n + unit // 2) // unit
        if whole < 1000:
            return f"{whole}{suffix}"
    return f"{whole}P"


def height(value: int, peak: int, steps: int = 8) -> int:
    """How many of ``steps`` a ``value`` above 0 fills of ``peak``: rounded
    half up, so the top step starts at (2 steps - 1) / (2 steps) of the
    peak, and at least one."""
    return max(1, min(steps, (2 * steps * value + peak) // (2 * peak)))


@dataclass(frozen=True)
class Layout:
    """Where the cells of every row go: the width of the labels
    (``label_width``), the cells before the rule (``area``), the figures
    shown and whether a percentage column follows them."""

    label_width: int
    area: int
    figures: tuple[str, ...]
    percent: bool

    @property
    def rule(self) -> int:
        """The column of the ``│`` rule."""
        return _LEAD + self.label_width + 1 + self.area


@dataclass(frozen=True)
class _Row:
    """One drawn row: the series, what kind of measure it is (``billing``,
    ``7d``, ``scoped`` or ``5h``), its label as drawn, its closed windows,
    the tokens its peak sent (the scale of its cells), the text of each
    figure (blank when there is none) and the percentage it shows."""

    series: Series
    kind: str
    label: str
    past: tuple[Window, ...]
    scale: int
    peak: str
    last: str
    now: str
    pct: float | None


def shorten(text: str, width: int) -> str:
    """``text`` cut to ``width`` cells, ending in ``…`` when it was longer."""
    if cell_len(text) <= width:
        return text
    cut = Text(text)
    cut.truncate(width, overflow="ellipsis")
    return cut.plain


def _rows(account: GraphAccount, now: float) -> list[_Row]:
    """The rows of ``account`` that hold a window, in the order drawn."""
    series = account.series
    measures = [("billing", series.billing), ("7d", series.seven_day)]
    measures += [("scoped", row) for row in series.scoped]
    measures.append(("5h", series.five_hour))
    rows = []
    for kind, row in measures:
        if row is None or not row.windows:
            continue
        label = shorten(row.label, LABEL_MAX)
        if any(window.approximate and row.shown(window) for window in row.windows):
            label += " ≈"
        peak, last, running = row.peak, row.last, row.now_confirmed
        now_text = ""
        if running is not None:
            now_text = ("" if running.complete else "≥") + figure(running.sent)
        rows.append(_Row(
            row, kind, label, tuple(window for window in row.windows if not window.current),
            peak.sent if peak is not None else 0,
            figure(peak.sent) if peak is not None else "",
            figure(last.sent) if last is not None else "",
            now_text,
            row.pct_now(now) if now_text else None,
        ))
    return rows


def _layout(rows: Sequence[_Row], header_widths: Iterable[int], columns: int) -> Layout:
    """The layout of a page of ``rows`` under headers ``header_widths``
    cells wide, ``columns`` wide (module docstring, "Widths").

    The figures are the fullest set that leaves room for the longest row's
    past windows, or for :data:`MIN_WINDOWS` of them; the area holds the
    longest row, and more where that brings a header's titles onto its line.
    """
    label_width = max((cell_len(row.label) for row in rows), default=0)
    longest = max((len(row.past) for row in rows), default=0)
    percent = any(row.pct is not None for row in rows)

    def room(figures: tuple[str, ...]) -> int:
        return columns - (_LEAD + label_width + 1) - 2 - _FIGURE_W * len(figures) - _PCT_W * percent

    figures = next((f for f in _FIGURE_SETS if room(f) >= min(longest, MIN_WINDOWS)), ())
    space = room(figures)
    need = longest
    if figures:
        for width in header_widths:
            # The area at which the titles start two cells after the header.
            titles = width - _FIGURE_W + len(figures[0]) - (_LEAD + label_width + 1)
            if titles <= space:
                need = max(need, titles)
    return Layout(label_width, max(0, min(space, need)), figures, percent)


def _titles_at(page: Layout) -> int:
    """The column the figures' titles start at: the first one right-aligned over its figures."""
    return page.rule + 2 + _FIGURE_W - len(page.figures[0])


def _titles(page: Layout) -> str:
    """``peak   last    now``: the titles of the figures shown, each over its column."""
    first, *rest = page.figures
    return first + "".join(f"{title:>{_FIGURE_W}}" for title in rest)


def _age(seconds: float) -> str:
    """``3h ago`` under a day, ``2d ago`` after, as ``printer.format_age`` reads an age."""
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def _reading_age(account: GraphAccount, rows: Sequence[_Row], now: float) -> str | None:
    """How old the account's reading is, when it is over :data:`AGE_SHOWN_S`
    and one of its rows shows a percentage from it."""
    if not any(row.pct is not None for row in rows):
        return None
    fetched_at = next((row.fetched_at for row in account.series.rows() if row.fetched_at is not None), None)
    if fetched_at is None or now - fetched_at <= AGE_SHOWN_S:
        return None
    return _age(now - fetched_at)


def _header(account: GraphAccount, age: str | None, columns: int, palette: Palette) -> Text:
    """The account's header, with the reading's ``age`` when given, cut to
    ``columns`` (module docstring, "Widths")."""
    plan = account.plan.get("plan") if isinstance(account.plan, dict) else None

    def build(email: str, alias: str | None) -> Text:
        text = list_view.account_header(
            palette, account.number, email, alias=alias, tag=account.tag,
            active=False, disabled=False, plan=plan, plan_age=None,
        )
        if age is not None:
            text.append("  · ", style=palette.muted)
            text.append(f"last read {age}", style="dim")
        return text

    email, alias = account.email, account.alias
    text = build(email, alias)
    if text.cell_len > columns:
        email = shorten(email, max(4, cell_len(email) - (text.cell_len - columns)))
        text = build(email, alias)
    if text.cell_len > columns and alias:
        alias = shorten(alias, max(4, cell_len(alias) - (text.cell_len - columns)))
        text = build(email, alias)
    if text.cell_len > columns:
        text.truncate(columns, overflow="ellipsis")
    return text


def _glyph(row: _Row, window: Window) -> str:
    """The cell of ``window`` in ``row`` (module docstring, "Cells")."""
    series = row.series
    if not series.shown(window):
        return "░"
    if window.sent == 0:
        return "_"
    return _BLOCKS[height(window.sent, row.scale) - 1]


def append_runs(text: Text, cells: Iterable[tuple[str, str]]) -> None:
    """Append ``(glyph, style)`` cells, one span per run of a style."""
    run, style = "", ""
    for glyph, glyph_style in cells:
        if glyph_style != style and run:
            text.append(run, style=style)
            run = ""
        run += glyph
        style = glyph_style
    if run:
        text.append(run, style=style)


@dataclass
class _Marks:
    """What the drawn cells show, for the legend: a ``_``, a row cut behind
    ``‹``, the causes of the ``░`` cells, and whether a per-model row has
    one that began before its history."""

    nothing: bool = False
    cut: bool = False
    causes: set[str] = field(default_factory=set)
    per_model: bool = False


def _cause(row: _Row, window: Window, graph: TokenGraph) -> str:
    """Why ``window`` is drawn as ``░`` (module docstring, "Cells")."""
    coverage = graph.coverage
    if coverage is None or coverage.history_from is None:
        return _UNREAD
    if token_series.before_history(window.start, coverage, row.kind == "scoped"):
        return _BEFORE
    if not window.complete or not coverage.complete:
        # While a transcript is unread, the rebuild is not checked yet.
        return _UNREAD
    return _REBUILT


def _cell(row: _Row, window: Window, graph: TokenGraph, palette: Palette, marks: _Marks) -> tuple[str, str]:
    """The glyph of ``window`` in ``row`` and its style, noted in ``marks``."""
    glyph = _glyph(row, window)
    if glyph == "░":
        cause = _cause(row, window, graph)
        marks.causes.add(cause)
        marks.per_model = marks.per_model or (cause == _BEFORE and row.kind == "scoped")
        return glyph, "dim"
    if glyph == "_":
        marks.nothing = True
    return glyph, palette.foreground


def _row_line(row: _Row, page: Layout, graph: TokenGraph, palette: Palette, marks: _Marks) -> Text:
    """One row after its tree glyph: label, cells, rule, running window, figures, percentage."""
    text = Text()
    text.append(row.label + " " * (page.label_width - cell_len(row.label)), style=palette.muted)
    text.append(" ")
    past = row.past
    cells: list[tuple[str, str]] = []
    if len(past) > page.area:
        marks.cut = True
        past = past[len(past) - page.area + 1:] if page.area > 1 else ()
        cells.append(("‹", "dim"))
    else:
        cells.append((" " * (page.area - len(past)), ""))
    cells.extend(_cell(row, window, graph, palette, marks) for window in past)
    cells.append(("│", "dim"))
    running = row.series.now
    cells.append(_cell(row, running, graph, palette, marks) if running is not None else (" ", ""))
    append_runs(text, cells)
    for name in page.figures:
        text.append(f"{getattr(row, name):>{_FIGURE_W}}")
    if row.pct is not None:
        text.append(f"{row.pct:>{_PCT_W - 1}.0f}%", style=palette.severity(row.pct))
    return text


def local_day(ts: float) -> str:
    """``Nov 9``: the local day of ``ts``, as the list names a period's start."""
    day = datetime.fromtimestamp(ts)
    return f"{day:%b} {day.day}"


def _shares_weeks(accounts: Sequence[tuple[GraphAccount, list[_Row]]]) -> bool:
    """Whether every drawn per-model row runs on its account's 7d schedule."""
    for _account, rows in accounts:
        seven_day = next((row.series for row in rows if row.kind == "7d"), None)
        for row in rows:
            if row.kind == "scoped" and not token_series.same_schedule(row.series, seven_day):
                return False
    return True


def _legend(
    graph: TokenGraph,
    accounts: Sequence[tuple[GraphAccount, list[_Row]]],
    marks: _Marks,
    scale: str = _ROW_SCALE,
) -> list[str]:
    """The prose under the rows, one paragraph per string, ``scale`` saying
    how they are scaled (module docstring, "Legend")."""
    kinds = {row.kind for _account, rows in accounts for row in rows}
    columns = ["billing periods"]
    if "7d" in kinds and "scoped" in kinds:
        shared = _shares_weeks(accounts)
        columns.append(
            "weeks (7d and scoped windows share them)" if shared else "weeks (each row by its own reset)"
        )
    elif "7d" in kinds or "scoped" in kinds:
        columns.append("weeks")
    five_hour = [row for _account, rows in accounts for row in rows if row.kind == "5h"]
    if any(row.past for row in five_hour):
        rebuilt = any(row.label.endswith(" ≈") for row in five_hour)
        columns.append("5h windows (≈ marks rebuilt ones)" if rebuilt else "5h windows")
    elif five_hour:
        columns.append("the 5h row shows only the window still running")
    out = ["│ now: right of it the window still running. Columns: " + "; ".join(columns) + "."]
    if marks.nothing:
        scale += " _ nothing sent."
    if marks.cut:
        scale += " ‹ older windows left out."
    out.append(scale)
    causes = []
    coverage = graph.coverage
    if _BEFORE in marks.causes and coverage is not None and coverage.history_from is not None:
        since = local_day(coverage.history_from)
        models_from = coverage.models_from
        if marks.per_model and models_from is not None and models_from > coverage.history_from:
            since += f"; per model {local_day(models_from)}"
        causes.append(f"began before the history ({since})")
    if _UNREAD in marks.causes:
        causes.append("not fully read yet")
    if _REBUILT in marks.causes and graph.recording:
        causes.append("rebuilt from requests, not confirmed by the recorded readings")
    elif _REBUILT in marks.causes:
        causes.append(
            "rebuilt from requests, not confirmed: usage readings are recorded only while tokens.show is on"
        )
    if causes:
        out.append("░ " + ", or ".join(causes) + ".")
    if coverage is not None and not coverage.complete:
        out.append(STILL_READING)
    out.append(ESTIMATE_NOTE)
    return out


def _accounts(graph: TokenGraph, columns: int, palette: Palette) -> list[tuple[GraphAccount, list[_Row], Text]]:
    """Each account with its drawn rows and its header, ``columns`` wide at most."""
    accounts = []
    for account in graph.accounts:
        rows = _rows(account, graph.now)
        accounts.append((account, rows, _header(account, _reading_age(account, rows, graph.now), columns, palette)))
    return accounts


def _plan(
    graph: TokenGraph, columns: int, palette: Palette
) -> tuple[list[tuple[GraphAccount, list[_Row], Text]], Layout]:
    """Each account with its drawn rows and its header, and the page's layout."""
    accounts = _accounts(graph, columns, palette)
    page = _layout(
        [row for _account, rows, _head in accounts for row in rows],
        [head.cell_len for *_rest, head in accounts],
        columns,
    )
    return accounts, page


def page_layout(graph: TokenGraph, columns: int) -> Layout:
    """The layout :func:`compact` draws ``graph`` in, ``columns`` wide; only
    the tests call it, to measure a page."""
    return _plan(graph, max(columns, MIN_COLUMNS), Palette.DARK)[1]


def compact(graph: TokenGraph, columns: int, palette: Palette) -> list[Text]:
    """The page for ``graph``, ``columns`` wide (:data:`MIN_COLUMNS` at
    least), one ``Text`` per line, styled in ``palette`` (module docstring)."""
    columns = max(columns, MIN_COLUMNS)
    accounts, page = _plan(graph, columns, palette)
    prose = min(columns, PROSE_COLUMNS)
    lines = list_view.wrap(TITLE, prose)
    marks = _Marks()
    for _account, rows, head in accounts:
        if page.figures:
            at = _titles_at(page)
            titles = Text(_titles(page), style="dim")
            if head.cell_len + 2 <= at:
                head.append(" " * (at - head.cell_len))
                head.append_text(titles)
                lines.append(head)
            else:
                lines.extend([head, Text.assemble(" " * at, titles)])
        else:
            lines.append(head)
        drawn = [_row_line(row, page, graph, palette, marks) for row in rows]
        for line in list_view.tree(drawn):
            line = Text.assemble(" " * (_LEAD - 2), line)
            line.rstrip()
            lines.append(line)
    for paragraph in _legend(graph, [(account, rows) for account, rows, _head in accounts], marks):
        lines.extend(list_view.wrap(Text(paragraph, style="dim"), prose))
    return lines


# -- The tall form ----------------------------------------------------------


@dataclass(frozen=True)
class TallLayout:
    """Where the lines of every measure go in the tall form: the width of
    the labels, the cells before the rule (``area``), the cells a billing
    period takes, and whether ``now`` and ``last`` follow the running
    window (``figures``) or the percentage alone does."""

    label_width: int
    area: int
    billing_cells: int
    figures: bool

    @property
    def lead(self) -> int:
        """The column the windows start at, after the label and the axis."""
        return _TALL_INDENT + self.label_width + 1 + _AXIS_W + 2

    @property
    def rule(self) -> int:
        """The column of the ``│`` rule."""
        return self.lead + self.area

    def cells(self, row: _Row) -> int:
        """The cells each window of ``row`` takes."""
        return self.billing_cells if row.kind == "billing" else _WINDOW_CELLS


def _tails(row: _Row, figures: bool, palette: Palette) -> tuple[Text, Text]:
    """What follows the running window on the first two lines of ``row``:
    ``now`` and the percentage, and ``last``; the percentage alone without
    ``figures``."""
    first, second = Text(), Text()
    if figures and row.now:
        first.append("  ")
        first.append("now", style="dim")
        first.append(f" {row.now}")
    if row.pct is not None:
        first.append(f"{row.pct:>{_PCT_W - 1}.0f}%", style=palette.severity(row.pct))
    if figures and row.last:
        second.append("  ")
        second.append("last", style="dim")
        second.append(f" {row.last}")
    return first, second


def _running_start(row: _Row) -> str:
    """When the running window of ``row`` began, for the line under it: its
    day, or its time for a 5-hour window; nothing while it has no bounds
    that stand."""
    running = row.series.now_confirmed
    if running is None:
        return ""
    if row.kind == "5h":
        return f"{datetime.fromtimestamp(running.start):%H:%M}"
    return local_day(running.start)


def _dated(row: _Row) -> list[bool]:
    """Whether each closed window of ``row`` may carry its start date: every
    billing period, the first week of each local month, and the first
    5-hour window of each local day."""
    if row.kind == "billing":
        return [True] * len(row.past)
    fields = 3 if row.kind == "5h" else 2
    keys = [datetime.fromtimestamp(window.start).timetuple()[:fields] for window in row.past]
    return [i == 0 or key != keys[i - 1] for i, key in enumerate(keys)]


def _tall_layout(rows: Sequence[_Row], columns: int) -> TallLayout:
    """The tall layout of ``rows``, ``columns`` wide (module docstring, "Tall").

    The figures stay while the area keeps the longest row's windows, or
    :data:`MIN_TALL_CELLS` cells of them; a billing period takes
    :data:`BILLING_CELLS` while three periods fit so beside the ``‹`` of a
    cut row, or every period where there are fewer.
    """
    label_width = max((cell_len(row.label) for row in rows), default=0)
    room = columns - (_TALL_INDENT + label_width + 1 + _AXIS_W + 2) - 1
    starts = max((len(_running_start(row)) for row in rows), default=0)
    periods = max((len(row.past) for row in rows if row.kind == "billing"), default=0)
    for figures in (True, False):
        tail = max((text.cell_len for row in rows for text in _tails(row, figures, Palette.DARK)), default=0)
        space = room - max(1 + tail, starts)
        slots = space // BILLING_CELLS
        # A cut row gives one slot to its ‹.
        shown = slots if periods <= slots else slots - 1
        billing = BILLING_CELLS if shown >= min(periods, 3) else _WINDOW_CELLS
        need = max(
            (len(row.past) * (billing if row.kind == "billing" else _WINDOW_CELLS) for row in rows), default=0
        )
        page = TallLayout(label_width, max(0, min(space, need)), billing, figures)
        if space >= min(need, MIN_TALL_CELLS):
            break
    return page


def tall_layout(graph: TokenGraph, columns: int) -> TallLayout:
    """The layout :func:`tall` draws ``graph`` in, ``columns`` wide; only the
    tests call it, to measure a page."""
    accounts = _accounts(graph, max(columns, MIN_COLUMNS), Palette.DARK)
    return _tall_layout([row for _account, rows, _head in accounts for row in rows], max(columns, MIN_COLUMNS))


def _tall_cells(
    row: _Row, window: Window, graph: TokenGraph, palette: Palette, marks: _Marks
) -> tuple[tuple[str, str], ...]:
    """The cells of ``window`` on the three lines of ``row``, the top one
    first, each a glyph and its style, noted in ``marks`` (module
    docstring, "Tall")."""
    blank = (" ", "")
    glyph, style = _cell(row, window, graph, palette, marks)
    if glyph in ("░", "_"):
        return blank, blank, (glyph, style)
    steps = height(window.sent, row.scale, TALL_STEPS)
    eighths = (max(0, min(8, steps - 8 * line)) for line in (2, 1, 0))
    return tuple((_BLOCKS[n - 1], style) if n else blank for n in eighths)


def _tall_row(row: _Row, page: TallLayout, graph: TokenGraph, palette: Palette, marks: _Marks) -> list[Text]:
    """The four lines of ``row`` in the tall form: three of bars, then the
    dates under them."""
    width = page.cells(row)
    slots = page.area // width
    past, dated = row.past, _dated(row)
    bars = [[(" ", "")] * page.area for _line in range(3)]
    if len(past) > slots:
        marks.cut = True
        keep = max(0, slots - 1)
        past, dated = past[len(past) - keep:], dated[len(dated) - keep:]
        if slots:
            bars[2][page.area - slots * width] = ("‹", "dim")
    first = page.area - len(past) * width
    for i, window in enumerate(past):
        for line, cell in zip(bars, _tall_cells(row, window, graph, palette, marks)):
            line[first + i * width] = cell
    running = row.series.now
    ends = (
        _tall_cells(row, running, graph, palette, marks) if running is not None else ((" ", ""),) * 3
    )
    # Dates newest first, each where it ends a blank before the next one or the rule.
    dates, limit = [" "] * page.area, page.area
    for i in reversed(range(len(past))):
        at, label = first + i * width, local_day(past[i].start)
        if dated[i] and at + len(label) < limit:
            dates[at:at + len(label)] = label
            limit = at
    tails = _tails(row, page.figures, palette)
    lefts = (
        Text.assemble(
            " " * _TALL_INDENT,
            (row.label + " " * (page.label_width - cell_len(row.label)), palette.muted),
            " ",
            (f"{row.peak:>{_AXIS_W}} ┤", "dim"),
        ),
        Text.assemble(" " * (_TALL_INDENT + page.label_width + 1), (f"{'':>{_AXIS_W}} ┤", "dim")),
        Text.assemble(" " * (_TALL_INDENT + page.label_width + 1), (f"{'0':>{_AXIS_W}} ┤", "dim")),
    )
    lines = []
    for left, cells, end, tail in zip(lefts, bars, ends, (*tails, Text())):
        append_runs(left, [*cells, ("│", "dim"), end])
        left.append_text(tail)
        left.rstrip()
        lines.append(left)
    under = Text.assemble(" " * page.lead, ("".join(dates) + "│" + _running_start(row), "dim"))
    under.rstrip()
    lines.append(under)
    return lines


def tall(graph: TokenGraph, columns: int, palette: Palette) -> list[Text]:
    """The page for ``graph`` with each measure three lines high,
    ``columns`` wide (:data:`MIN_COLUMNS` at least), one ``Text`` per line,
    styled in ``palette`` (module docstring, "Tall")."""
    columns = max(columns, MIN_COLUMNS)
    accounts = _accounts(graph, columns, palette)
    page = _tall_layout([row for _account, rows, _head in accounts for row in rows], columns)
    prose = min(columns, PROSE_COLUMNS)
    lines = list_view.wrap(TITLE, prose)
    marks = _Marks()
    for _account, rows, head in accounts:
        lines.append(head)
        for row in rows:
            lines.extend(_tall_row(row, page, graph, palette, marks))
    for paragraph in _legend(graph, [(account, rows) for account, rows, _head in accounts], marks, _TALL_SCALE):
        lines.extend(list_view.wrap(Text(paragraph, style="dim"), prose))
    return lines
