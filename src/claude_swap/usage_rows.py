"""The rows of one usage measurement, as the CLI views show them.

``build_usage_rows`` walks a measurement once and yields one ``UsageRow`` per
window it reports, in display order: spend, 5h, 7d, the per-model windows
(e.g. Fable), and a refused header probe. Each row keeps its figures (the
percentage, the reset strings, the seconds left), so the plain text layout
(``row_body``) and the bar layout of ``cswap list`` on a terminal render the
same walk instead of re-deriving it.

A view that shows token figures (``tokens.show``) gives every row a
``TokenCell`` (``with_token_cells``): the tokens sent and received in that
window from this computer, or a blank cell of the same width for a row that
has none, so the reset clocks stay in one column. ``token_cell_text`` is the
cell both layouts print.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from claude_swap import oauth, pace

RowKind = Literal["spend", "window", "passed", "rejected"]

# Columns a token cell takes: "↑" and "↓", each with a mark and a figure of
# up to six characters ("999.9M"), and the space between.
TOKEN_CELL_WIDTH = 17
# The mark before a figure that unread transcripts could still add to.
LOWER_BOUND_MARK = "≥"


@dataclass(frozen=True)
class TokenCell:
    """The token figure of one row: tokens sent and received since the
    window began, from this computer's Claude Code logs. ``sent`` None is
    a row without a figure, drawn blank. ``complete`` False marks a lower
    bound (:data:`LOWER_BOUND_MARK`)."""

    sent: int | None = None
    received: int | None = None
    complete: bool = True


BLANK_CELL = TokenCell()


@dataclass(frozen=True)
class UsageRow:
    """One window of a measurement.

    ``kind`` is ``"passed"`` for a window whose reset has come
    (``oauth.window_reset_passed``): its stored figure describes the window
    that ended, so ``pct`` is None and ``reset`` holds when it ended.
    ``pct`` is also None for a 5h/7d window reported without a figure.
    ``reset`` is ``(countdown, clock)`` from ``oauth.fresh_reset_strings``,
    ``resets_in_s`` the seconds until that reset when ``resets_at`` is
    readable. ``marker`` is the trailing ``"  (ahead of pace)"`` or
    ``"  (!)"``, and ``amounts`` the spend row's ``"$used / $limit"``.
    """

    label: str
    kind: RowKind
    pct: float | None
    reset: tuple[str, str] | None
    resets_in_s: float | None = None
    marker: str = ""
    amounts: str | None = None
    # The token figure of a view that shows them; None in a view that does not.
    tokens: TokenCell | None = None


def _pace_marker(window: dict, fetched_at: float | None) -> str:
    """ "  (ahead of pace)" when a weekly window is meaningfully ahead of pace, else ""."""
    result = pace.compute_pace(window, fetched_at=fetched_at)
    return "  (ahead of pace)" if result and result.ahead else ""


def _resets_in_s(window: dict, now: float) -> float | None:
    """Seconds until ``window`` resets, or None when ``resets_at`` is unreadable."""
    try:
        return datetime.fromisoformat(window["resets_at"]).timestamp() - now
    except (KeyError, TypeError, ValueError):
        return None


def _window_row(
    label: str, window: dict, pct: float | None, marker: str, now: float
) -> UsageRow:
    return UsageRow(
        label=label,
        kind="window",
        pct=pct,
        reset=oauth.fresh_reset_strings(window),
        resets_in_s=_resets_in_s(window, now),
        marker=marker,
    )


def _passed_row(label: str, window: dict) -> UsageRow:
    return UsageRow(
        label=label, kind="passed", pct=None, reset=oauth.fresh_reset_strings(window)
    )


def build_usage_rows(usage: dict, fetched_at: float | None = None) -> list[UsageRow]:
    """The rows of one measurement, in display order (module docstring)."""
    now = time.time()
    rows: list[UsageRow] = []
    spend = usage.get("spend")
    if spend:
        rows.append(
            UsageRow(
                label="$$",
                kind="spend",
                pct=spend["pct"],
                reset=oauth.fresh_reset_strings(spend),
                resets_in_s=_resets_in_s(spend, now),
                amounts=f"${spend['used']:,.2f} / ${spend['limit']:,.2f}",
            )
        )
    for label, w in (("5h", usage.get("five_hour")), ("7d", usage.get("seven_day"))):
        if not w:
            continue
        if oauth.window_reset_passed(w):
            rows.append(_passed_row(label, w))
            continue
        # Pace only applies to the weekly (7d) window, never 5h (issue #125).
        marker = _pace_marker(w, fetched_at) if label == "7d" else ""
        pct = w.get("pct")
        rows.append(
            _window_row(
                label, w, pct if isinstance(pct, (int, float)) else None, marker, now
            )
        )
    for w in usage.get("scoped") or []:
        if oauth.window_reset_passed(w):
            rows.append(_passed_row(w["name"], w))
            continue
        # Per-model weekly limits (e.g. Fable). Flag ones at/over the limit so a
        # maxed model, the usual reason to switch, stands out.
        marker = "  (!)" if w["pct"] >= 100 else _pace_marker(w, fetched_at)
        rows.append(_window_row(w["name"], w, w["pct"], marker, now))
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        # A refused header probe (setup-tokens): at its limit until it ends.
        rows.append(
            UsageRow(
                label="probe",
                kind="rejected",
                pct=100.0,
                reset=oauth.fresh_reset_strings(rejected),
                resets_in_s=_resets_in_s(rejected, now),
            )
        )
    return rows


def with_token_cells(rows: list[UsageRow], cells: dict[str, TokenCell]) -> list[UsageRow]:
    """The rows with their token cells, by label; a row without one gets a
    blank cell so the view keeps its columns."""
    return [replace(row, tokens=cells.get(row.label, BLANK_CELL)) for row in rows]


def shows_cell(row: UsageRow) -> bool:
    """Return whether the row prints its token cell.

    A blank cell only keeps a clock, marker or amount in its column, so a
    window row with no figure and nothing after its percentage prints none,
    and an age suffix on that row follows the percentage.
    """
    if row.tokens is None:
        return False
    return not (
        row.tokens.sent is None and row.kind == "window" and row.reset is None and not row.marker
    )


def token_cell_text(cell: TokenCell) -> str:
    """``↑  1.2M ↓  3.4k`` in :data:`TOKEN_CELL_WIDTH` columns; ``↑≥ 1.2M
    ↓≥ 3.4k`` for a lower bound; blanks for a row without a figure."""
    if cell.sent is None or cell.received is None:
        return " " * TOKEN_CELL_WIDTH
    # Imported here, so a view without the figures (tokens.show off) never loads tokens.py.
    from claude_swap.tokens import human

    mark = " " if cell.complete else LOWER_BOUND_MARK
    return f"↑{mark}{human(cell.sent):>6} ↓{mark}{human(cell.received):>6}"


def pct_text(row: UsageRow) -> str:
    """The row's figure, right-aligned in four columns: ``" 38%"``, ``"   ?"``."""
    return "   ?" if row.pct is None else f"{row.pct:>3.0f}%"


def row_body(row: UsageRow) -> str:
    """The plain-text body of a row, after its ``label:``::

         38%   resets Dec 7 03:59   in 6d 1h  (ahead of pace)
           ?   reset  Nov 26 03:20
        rejected   until Dec 2 06:00   in 1d 3h

    A passed window is laid out like a current row, so the clocks share a
    column. With a token cell the figure follows the percentage and the
    clocks move right by the cell::

         38%   ↑  2.9G ↓ 11.4M  resets Dec 7 03:59   in 6d 1h
    """
    cell = f"   {token_cell_text(row.tokens)}" if shows_cell(row) else ""
    if row.kind == "rejected":
        if row.reset is None:
            return "rejected"
        return f"rejected   until {row.reset[1]:<12}  in {row.reset[0]}"
    if row.kind == "passed":
        return f"   ?{cell}   {'reset':<6} {row.reset[1] if row.reset else ''}"
    if row.kind == "spend":
        if row.reset is None:
            return f"{pct_text(row)}{cell}   {row.amounts}"
        return f"{pct_text(row)}{cell}   resets {row.reset[1]:<12}  {row.amounts}"
    if row.reset is None:
        return f"{pct_text(row)}{cell}{row.marker}"
    countdown, clock = row.reset
    return f"{pct_text(row)}{cell}   resets {clock:<12}  in {countdown}{row.marker}"
