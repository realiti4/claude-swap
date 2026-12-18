"""The rows of a usage measurement and their token cells (usage_rows.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from claude_swap.usage_rows import (
    BLANK_CELL,
    LOWER_BOUND_MARK,
    TOKEN_CELL_WIDTH,
    TokenCell,
    build_usage_rows,
    row_body,
    token_cell_text,
    with_token_cells,
)


def _iso_in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")


def _usage() -> dict:
    return {
        "spend": {"pct": 12.0, "used": 1.5, "limit": 10.0, "resets_at": _iso_in(86400)},
        "five_hour": {"pct": 34.0, "resets_at": _iso_in(3 * 3600)},
        "seven_day": {"pct": 62.0, "resets_at": _iso_in(4 * 86400)},
        "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso_in(4 * 86400)}],
    }


class TestTokenCellText:
    def test_is_always_the_cell_width(self):
        for cell in (TokenCell(1_200_000, 3400), TokenCell(4_100_000_000, 18_900_000, False),
                     TokenCell(999_950_000, 999_950), BLANK_CELL):
            assert len(token_cell_text(cell)) == TOKEN_CELL_WIDTH

    def test_arrows_and_figures(self):
        assert token_cell_text(TokenCell(1_200_000, 3400)) == "↑   1.2M ↓   3.4k"

    def test_a_lower_bound_is_marked(self):
        assert token_cell_text(TokenCell(4_100_000_000, 18_900_000, False)) == f"↑{LOWER_BOUND_MARK}  4.1G ↓{LOWER_BOUND_MARK} 18.9M"

    def test_no_figure_is_blank(self):
        assert token_cell_text(BLANK_CELL).strip() == ""


def test_with_token_cells_gives_every_row_a_cell():
    rows = build_usage_rows(_usage(), None)
    cells = {"7d": TokenCell(10, 1), "Fable": TokenCell(5, 1, False)}
    with_cells = with_token_cells(rows, cells)
    assert [row.tokens for row in with_cells] == [BLANK_CELL, BLANK_CELL, TokenCell(10, 1), TokenCell(5, 1, False)]
    assert all(row.tokens is None for row in rows)  # the originals are untouched


def test_bodies_without_cells_are_unchanged():
    rows = build_usage_rows(_usage(), None)
    assert row_body(rows[1]).startswith(" 34%   resets ")
    assert "↑" not in "".join(row_body(r) for r in rows)


def test_the_clocks_share_a_column_with_and_without_cells():
    usage = dict(_usage(), seven_day={"pct": 50.0, "resets_at": _iso_in(-60)})  # passed
    rows = build_usage_rows(usage, None)
    bodies = [row_body(r) for r in rows]
    clock_columns = {_clock_column(body) for body in bodies}
    assert clock_columns == {14}
    with_cells = [row_body(r) for r in with_token_cells(rows, {"5h": TokenCell(1, 1)})]
    assert {_clock_column(body) for body in with_cells} == {14 + TOKEN_CELL_WIDTH + 3}
    assert with_cells[1].startswith(f" 34%   {token_cell_text(TokenCell(1, 1))}   resets ")


def _clock_column(body: str) -> int:
    for word in ("resets ", "reset  "):
        if word in body:
            return body.index(word) + len(word)
    raise AssertionError(body)


class TestTrailingBlanks:
    def test_a_row_with_neither_clock_nor_figure_ends_at_its_percentage(self):
        five_hour, seven_day = with_token_cells(
            build_usage_rows({"five_hour": {"pct": 0.0}, "seven_day": {"pct": 5.0}}), {"7d": TokenCell(0, 0)}
        )
        assert row_body(five_hour) == "  0%"
        assert row_body(seven_day) == "  5%   " + token_cell_text(TokenCell(0, 0))

    def test_a_blank_cell_still_keeps_a_marker_or_an_amount_in_its_column(self):
        usage = {"spend": {"pct": 12.0, "used": 1.5, "limit": 10.0},
                 "scoped": [{"name": "Fable", "pct": 100.0}]}
        rows = {row.label: row for row in with_token_cells(build_usage_rows(usage), {})}
        spend = next(row for row in rows.values() if row.kind == "spend")
        assert row_body(spend) == " 12%   " + " " * TOKEN_CELL_WIDTH + "   $1.50 / $10.00"
        assert row_body(rows["Fable"]) == "100%   " + " " * TOKEN_CELL_WIDTH + "  (!)"
