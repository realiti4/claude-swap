"""Shared render widgets: usage bar rows, account cards, and the accounts panel.

The bar glyphs themselves come from ``claude_swap.usage_bars``, which the
plain CLI draws its bars with too.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, NamedTuple

from rich.cells import cell_len
from rich.text import Text
from textual.widgets import ListItem, Static

from claude_swap import oauth, pace, subscription
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountSnapshot
from claude_swap.oauth import FIVE_HOUR_LABEL
from claude_swap.poll_policy import NO_PLAN_ERROR
from claude_swap.printer import format_age
from claude_swap.switcher import ERROR_NOTES
from claude_swap.usage_store import STALE_OK_S
from claude_swap.tui import data
from claude_swap.usage_bars import BAR_MAX, BAR_MIN, Palette, bar_cells, switch_line

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

def usage_bar(
    label: str,
    pct: float | None,
    suffix: str | None,
    width: int,
    *,
    stale: bool = False,
    threshold: float | None = None,
    palette: Palette = Palette.DARK,
) -> Text:
    """One full bar line: ``5h ━━━━╸────┃──  47%  resets 2h 13m · 20:39``."""
    text = Text()
    text.append(f"{label} ", style=palette.muted)
    text.append(bar_cells(pct, width, stale=stale, threshold=threshold, palette=palette))
    if pct is None:
        text.append("  usage unknown", style=palette.muted)
    else:
        color = palette.severity(pct)
        text.append(f" {pct:3.0f}%", style=f"{color} dim" if stale else color)
    if suffix:
        text.append(f"  {suffix}", style=palette.muted)
    return text


def _reset_parts(window: dict, now: float) -> tuple[str | None, str | None]:
    """Countdown suffix and its clock-extended variant for one window.

    ``("resets 2h 13m", "resets 2h 13m · 20:39")`` — the second form is what
    a row shows when it has the width for it. Equal when no clock is known.
    """
    reset = data.reset_text(window, now)
    if not reset:
        return None, None
    clock = data.reset_clock(window, now)
    return reset, f"{reset} · {clock}" if clock else reset


def _passed_reset_parts(window: dict, now: float) -> tuple[str, str]:
    """``_reset_parts`` for a window whose reset has passed
    (``oauth.window_reset_passed``): how long ago, then when.

    ``("reset 3h 5m ago", "reset 3h 5m ago · Nov 26 03:42")``.
    """
    reset_utc = datetime.fromisoformat(window["resets_at"])
    ago = f"reset {data.format_duration(now - reset_utc.timestamp())} ago"
    clock = oauth.reset_clock_string(
        reset_utc, datetime.fromtimestamp(now, tz=timezone.utc)
    )
    return ago, f"{ago} · {clock}"


def _pace_suffix(window: dict, fetched_at: float | None) -> str:
    """"(ahead of pace)" when a weekly window is meaningfully ahead, else ""."""
    result = pace.compute_pace(window, fetched_at=fetched_at)
    return "(ahead of pace)" if result and result.ahead else ""


def usage_rows(
    last_good: dict | None, now: float, fetched_at: float | None = None
) -> list[tuple[str, float | None, str, str]]:
    """(label, pct, suffix, suffix_full) rows mirroring the CLI's
    ``_format_usage_lines``. ``pct`` is None for a 5h/7d window reported
    without a figure and for a 5h, 7d or per-model window whose reset has
    passed (``oauth.window_reset_passed``), which then carries no marker and
    says when it ended instead; ``usage_bar`` draws that row as ``usage
    unknown``.

    ``suffix_full`` extends the reset countdown with the absolute clock time
    (``resets 2h 13m · 20:39``) for rows that have room; otherwise it equals
    ``suffix``. Only windows the account actually has produce a row — an
    annual plan without a 7-day window simply has no 7d line. Order matches
    the CLI: spend, 5h, 7d, then per-model scoped windows (e.g. "Fable"),
    the latter marked ``(!)`` at/over their limit. The weekly (7d) and scoped
    rows also carry a "(ahead of pace)" marker when meaningfully ahead of the
    week's expected usage (issue #125) — never the 5h row.
    """
    if not isinstance(last_good, dict):
        return []
    rows: list[tuple[str, float | None, str, str]] = []
    spend = last_good.get("spend")
    if spend:
        amounts = f"${spend['used']:,.2f} / ${spend['limit']:,.2f}"
        reset, reset_full = _reset_parts(spend, now)
        suffix = f"{reset}  {amounts}" if reset else amounts
        suffix_full = f"{reset_full}  {amounts}" if reset_full else amounts
        rows.append(("$$", float(spend["pct"]), suffix, suffix_full))
    for key, label in (("five_hour", FIVE_HOUR_LABEL), ("seven_day", "7d")):
        window = last_good.get(key)
        if window:
            if oauth.window_reset_passed(window, now):
                rows.append((label, None, *_passed_reset_parts(window, now)))
                continue
            reset, reset_full = _reset_parts(window, now)
            suffix, suffix_full = reset or "", reset_full or ""
            if key == "seven_day":
                marker = _pace_suffix(window, fetched_at)
                if marker:
                    suffix = f"{suffix}  {marker}" if suffix else marker
                    suffix_full = f"{suffix_full}  {marker}" if suffix_full else marker
            pct = window.get("pct")
            rows.append((
                label,
                float(pct) if isinstance(pct, (int, float)) else None,
                suffix,
                suffix_full,
            ))
    for window in last_good.get("scoped") or []:
        if oauth.window_reset_passed(window, now):
            rows.append((window["name"], None, *_passed_reset_parts(window, now)))
            continue
        pct = float(window["pct"])
        suffix, suffix_full = _reset_parts(window, now)
        suffix, suffix_full = suffix or "", suffix_full or ""
        if pct >= 100:
            suffix = f"{suffix}  (!)" if suffix else "(!)"
            suffix_full = f"{suffix_full}  (!)" if suffix_full else "(!)"
        else:
            marker = _pace_suffix(window, fetched_at)
            if marker:
                suffix = f"{suffix}  {marker}" if suffix else marker
                suffix_full = f"{suffix_full}  {marker}" if suffix_full else marker
        rows.append((window["name"], pct, suffix, suffix_full))
    rejected = last_good.get("rejected")
    if isinstance(rejected, dict):
        # A refused setup-token probe: at its limit until the refusal ends,
        # whatever the windows above say (auto-switching excludes it).
        reset, reset_full = _reset_parts(rejected, now)
        suffix = f"rejected (!)  {reset}" if reset else "rejected (!)"
        suffix_full = f"rejected (!)  {reset_full}" if reset_full else "rejected (!)"
        rows.append(("probe", 100.0, suffix, suffix_full))
    return rows


# Login-note forms, fullest first: "re-login in 5d 12h", "re-login in 5d",
# nothing. A row carries one only while its login is due
# (``oauth.login_time_left``), so most rows read as if there were no note.
LOGIN_FORMS = ("full", "short", None)


def login_segment(
    acc: AccountSnapshot, form: str | None, now: float | None = None, gap: str = "  "
) -> str:
    """The row's ``re-login in …`` note led by ``gap``, or ``""`` when
    ``form`` is None or the slot's login is not due."""
    if form is None:
        return ""
    quarantined = acc.usage.sentinel == USAGE_RELOGIN_REQUIRED
    note = oauth.format_login_expiry(
        acc.login_expires_at, quarantined, now, short=form == "short"
    )
    return f"{gap}{note}" if note else ""


def fit_login(build: Callable[[str | None], list[Text]], budget: int) -> list[Text]:
    """``build(form)`` for the fullest login form in which every row's first
    line fits ``budget`` columns; usage figures are never cut, so with no
    fitting form the login goes."""
    for form in LOGIN_FORMS:
        rows = build(form)
        if all(cell_len(row.plain.strip("\n").partition("\n")[0]) <= budget for row in rows):
            break
    return rows


def _append_plan(text: Text, acc: AccountSnapshot, gap: str, palette) -> None:
    """``· Ultra`` after the header — the same marker ``cswap list`` prints:
    a lapsed subscription is a highlighted ``Free`` rather than an appended
    "expired", and the age follows once the plan has gone two TTLs without
    refreshing."""
    record = acc.subscription_plan
    if not record:
        return
    plan = record["plan"]
    text.append(f"{gap}· ", style=palette.muted)
    text.append(
        subscription.plan_label(plan),
        style=palette.sev_warn if subscription.is_expired(plan) else palette.muted,
    )
    if time.time() - record["fetchedAt"] >= 2 * subscription.PLAN_TTL_S:
        age = format_age(int(record["fetchedAt"] * 1000))
        text.append(f" ({age})", style=palette.muted)


def _policy_badges(acc: AccountSnapshot, gap: str) -> list[str]:
    """Badge strings for the account's per-account policy, in display order.

    Returns an empty list for an account carrying no policy, which is every
    account in a store that has never used the feature — that is what keeps
    those rows byte-identical to their pre-policy render.

    ``gap`` is the leading separator each render path already uses for its own
    badges (three spaces on the card, two on the minimized row).
    """
    badges: list[str] = []
    if acc.policy.threshold is not None:
        # ``:g`` so 75.0 reads as "75%" and 82.5 keeps its fraction — the store
        # accepts one decimal place and the row shows back exactly what was set.
        badges.append(f"{gap}th {acc.policy.threshold:g}%")
    return badges


def account_card_text(
    acc: AccountSnapshot,
    width: int,
    *,
    threshold: float | None = None,
    weekly_threshold: float | None = None,
    now: float | None = None,
    palette: Palette = Palette.DARK,
    show_tag: bool = True,
    login: str | None = "full",
) -> Text:
    """The full account card: header line + per-window bar rows. Each row's
    tick is the switch line that row is judged against: ``threshold`` on the
    5h (and spend) rows, ``weekly_threshold`` — when set — on the 7d and
    per-model rows, which reset weekly. ``login`` is the form of the re-login
    note that ends the header while the login is due (see ``LOGIN_FORMS``)."""
    now = now if now is not None else time.time()

    text = Text()
    text.append(f"{acc.number:>2}  ", style=f"bold {palette.foreground}")
    if acc.alias:
        text.append(acc.alias, style=f"bold {palette.accent}")
        text.append(f" ({acc.email})", style=palette.foreground)
    else:
        text.append(acc.email, style=palette.foreground)
    if show_tag:
        text.append(f"  [{acc.display_tag}]", style=palette.muted)
    if acc.is_active:
        text.append("   ● active", style=f"bold {palette.accent}")
    if acc.cloud_pinned:
        text.append("   ○ cloud", style=palette.muted)
    if acc.disabled:
        text.append("   (disabled)", style=palette.muted)
    for badge in _policy_badges(acc, "   "):
        text.append(badge, style=palette.muted)
    _append_plan(text, acc, "   ", palette)
    age = data.format_age(acc.usage.age_s)
    if age:
        text.append(f"   {age}", style=palette.muted)
    text.append(login_segment(acc, login, now, "   "), style=palette.muted)

    sentinel = acc.usage.sentinel
    if sentinel is not None:
        text.append("\n    ")
        style = palette.muted if sentinel == USAGE_API_KEY else palette.sev_warn
        marker = "·" if sentinel == USAGE_API_KEY else "⚠"
        text.append(
            f"{marker} {data.sentinel_label(sentinel, acc.number)}", style=style
        )
        # Same supplementary line `cswap list` prints: the last good
        # measurement behind the sentinel (API-key accounts have no quota to
        # have "seen").
        if sentinel != USAGE_API_KEY:
            last_seen = data.last_seen_note(acc.usage)
            if last_seen is not None:
                text.append("\n    ")
                text.append(f"└ {last_seen}", style=palette.muted)
        return text

    rows = usage_rows(acc.usage.last_good, now, acc.usage.fetched_at)
    if not rows:
        text.append("\n    ")
        text.append("usage unavailable", style=palette.muted)
        if acc.usage.last_error:
            # Same wording as the CLI detail line: error KINDS with a
            # friendly note render it, so both surfaces describe the state
            # identically.
            note = ERROR_NOTES.get(acc.usage.last_error, acc.usage.last_error)
            text.append(f" · {note}", style=palette.muted)
        return text

    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S
    label_width = max(len(label) for label, _pct, _suffix, _full in rows)
    bar_width = max(BAR_MIN, min(BAR_MAX, width - 42 - label_width))
    for label, pct, suffix, suffix_full in rows:
        # everything on a row except the suffix: indent, label, bar, " NNN%"
        # (or "  usage unknown" on a row without a figure), gap
        row_overhead = 4 + label_width + 1 + bar_width + (15 if pct is None else 5) + 2
        # per-row: show the absolute clock only where it fits, so a long
        # spend row degrading doesn't cost the 5h/7d rows their clocks
        if suffix_full != suffix and row_overhead + len(suffix_full) <= width:
            suffix = suffix_full
        row_line = switch_line(label, threshold, weekly_threshold)
        text.append("\n    ")
        text.append(
            usage_bar(
                f"{label:<{label_width}}",
                pct,
                suffix or None,
                bar_width,
                stale=stale,
                threshold=row_line,
                palette=palette,
            )
        )
    return text


def fitted_card_text(acc: AccountSnapshot, width: int, budget: int, **kwargs) -> Text:
    """``account_card_text`` with the login-note form its header has room for in ``budget`` columns."""
    (card,) = fit_login(
        lambda login: [account_card_text(acc, width, login=login, **kwargs)], budget
    )
    return card


def _end_mini(text: Text, acc: AccountSnapshot, form: str | None, now: float, palette: Palette) -> Text:
    """Close a mini row with its ``re-login in …`` note, while the login is due."""
    note = login_segment(acc, form, now, gap="")
    if note:
        text.append(" · ", style=palette.track)
        text.append(note, style=palette.muted)
    return text


def spend_mini(acc: AccountSnapshot, palette: Palette) -> Text | None:
    """The mini ``$$ 95%`` of an account's spend, or None when it reports none."""
    last_good = acc.usage.last_good
    spend = last_good.get("spend") if isinstance(last_good, dict) else None
    if not spend:
        return None
    pct = float(spend["pct"])
    color = palette.severity(pct)
    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S
    return Text.assemble(
        ("$$ ", palette.muted), (f"{pct:.0f}%", f"{color} dim" if stale else color)
    )


def mini_account_text(
    acc: AccountSnapshot,
    now: float,
    *,
    palette: Palette = Palette.DARK,
    login: str | None = "full",
    show_tag: bool = True,
) -> Text:
    """One minimized line for an inactive account.

    ``2  work@acme.dev [personal]   5h 92% · 7d 63%`` — pcts only, severity
    colored; a window at/over 100% brings its reset countdown along, a
    maxed per-model window shows as ``Fable (!)``, and spend ends the usage
    as its percentage alone (``$$ 95%``). Sentinel states show
    their label instead. ``login`` is the form of the ``· re-login in …``
    note that ends the row while the login is due (see ``LOGIN_FORMS``).
    """
    text = Text(no_wrap=True, overflow="ellipsis")
    text.append(f"{acc.number:>2}  ", style=f"bold {palette.muted}")
    if acc.alias:
        text.append(acc.alias, style=f"bold {palette.accent}")
        text.append(f" ({acc.email})", style=palette.foreground)
    else:
        text.append(acc.email, style=palette.foreground)
    if show_tag:
        text.append(f"  [{acc.display_tag}]", style=palette.muted)
    if acc.cloud_pinned:
        text.append("  ○ cloud", style=palette.muted)
    if acc.disabled:
        text.append("  (disabled)", style=palette.muted)
    for badge in _policy_badges(acc, "  "):
        text.append(badge, style=palette.muted)
    _append_plan(text, acc, "  ", palette)
    text.append("   ")

    sentinel = acc.usage.sentinel
    if sentinel is not None:
        style = palette.muted if sentinel == USAGE_API_KEY else palette.sev_warn
        text.append(data.sentinel_label(sentinel, acc.number), style=style)
        return _end_mini(text, acc, login, now, palette)

    last_good = acc.usage.last_good
    fetched_at = acc.usage.fetched_at
    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S
    parts = 0
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = last_good.get(key) if isinstance(last_good, dict) else None
        if not window:
            continue
        if parts:
            text.append(" · ", style=palette.track)
        if not isinstance(
            window.get("pct"), (int, float)
        ) or oauth.window_reset_passed(window, now):
            # No figure, or one for a window that has ended: unknown, not 0%.
            text.append(f"{label} ", style=palette.muted)
            text.append("?", style=palette.muted)
            parts += 1
            continue
        pct = float(window["pct"])
        color = palette.severity(pct)
        text.append(f"{label} ", style=palette.muted)
        text.append(f"{pct:.0f}%", style=f"{color} dim" if stale else color)
        if pct >= 100:
            reset = data.reset_text(window, now)
            if reset:
                text.append(f" ({reset})", style=palette.muted)
        elif key == "seven_day":
            result = pace.compute_pace(window, fetched_at=fetched_at)
            if result and result.ahead:
                text.append(" (ahead)", style=palette.sev_warn)
        parts += 1
    maxed = [
        w["name"]
        for w in (last_good.get("scoped") or [] if isinstance(last_good, dict) else [])
        if float(w["pct"]) >= 100 and not oauth.window_reset_passed(w, now)
    ]
    if isinstance(last_good, dict) and isinstance(last_good.get("rejected"), dict):
        maxed.append("rejected")  # a refused setup-token probe
    for name in maxed:
        if parts:
            text.append(" · ", style=palette.track)
        text.append(f"{name} (!)", style=palette.sev_crit)
        parts += 1
    spend = spend_mini(acc, palette)
    if spend:
        if parts:
            text.append(" · ", style=palette.track)
        text.append_text(spend)
        parts += 1
    if not parts:
        text.append("usage unknown", style=palette.muted)
    return _end_mini(text, acc, login, now, palette)


# -- the full form of the one-line rows (``ui.rows``) ---------------------------

NAME_FLOOR = 12  # the narrowest the address column is cut to
NOTE_CAP = 30  # the widest free-text note that widens the figures' column
SPEND_LABEL = "$$"


class Chip(NamedTuple):
    """``7d(⟳3d04h):``, its figure and ``tail``; a one-word reading has no figure."""

    reading: Text
    figure: Text | None = None
    tail: Text | None = None


class FullRow(NamedTuple):
    acc: AccountSnapshot
    number: Text
    name: Text
    body: Text  # the figures, or what stands in for them
    marks: Text
    free: bool = False  # ``body`` is free text, cut where its row has no room
    tag: Text | None = None


def _padded(text: Text, width: int) -> Text:
    text = text.copy()
    if text.cell_len < width:
        text.pad_right(width - text.cell_len)
    return text


def _chip_cells(rows: list[dict[str, Chip]], sep: Text) -> list[Text]:
    """Each row's chips as one cell, every window in a column of its own across
    the rows and blank where a row lacks it: 5h, 7d, the others, ``$$`` last."""
    rank = {FIVE_HOUR_LABEL: 0, "7d": 1, SPEND_LABEL: 3}
    labels = sorted(
        dict.fromkeys(label for row in rows for label in row),
        key=lambda label: rank.get(label, 2),
    )
    columns: dict[str, tuple[int, list[Text]]] = {}
    for label in labels:
        figured = [row[label] for row in rows if label in row and row[label].figure]
        reading_w = max((chip.reading.cell_len for chip in figured), default=0)
        figure_w = max((chip.figure.cell_len for chip in figured), default=0)
        cells = []
        for row in rows:
            chip = row.get(label)
            cell = Text()
            if chip is not None and chip.figure is None:
                cell.append_text(chip.reading)
            elif chip is not None:
                cell.append_text(_padded(chip.reading, reading_w))
                cell.append(" " * (figure_w - chip.figure.cell_len))
                cell.append_text(chip.figure)
                if chip.tail:
                    cell.append_text(chip.tail)
            cells.append(cell)
        columns[label] = (max(cell.cell_len for cell in cells), cells)
    out = []
    for i, row in enumerate(rows):
        line, shown = Text(), False
        for column, (label, (width, cells)) in enumerate(columns.items()):
            if column:
                if shown and label in row:
                    line.append_text(sep)
                else:
                    line.append(" " * sep.cell_len)
            line.append_text(_padded(cells[i], width))
            shown = shown or label in row
        out.append(line)
    return out


def full_bodies(rows: list[tuple[dict[str, Chip], Text | None]], sep: Text) -> list[Text]:
    """Each row's figures cell; a note, or spend alone, stands in its place."""
    alone = [set(chips) == {SPEND_LABEL} for chips, _note in rows]
    cells = _chip_cells(
        [{} if note or only else chips for (chips, note), only in zip(rows, alone)],
        sep,
    )
    return [
        note or (chips[SPEND_LABEL].reading if only else cell)
        for (chips, note), only, cell in zip(rows, alone, cells)
    ]


def full_rows(
    rows: list[FullRow], width: int, *, now: float, palette: Palette,
    login_sep: Text, indent: str = "", cut_notes: bool = False,
) -> list[Text] | None:
    """``rows`` as one grid, the login note and then the address cut until it
    fits ``width``, else None. A free-text body never widens the grid: it is cut
    to its row's room, or with ``cut_notes`` to the figures' column."""
    number_w = max([2, *(row.number.cell_len for row in rows)])
    name_w = max((row.name.cell_len for row in rows), default=0)
    tag_w = max((row.tag.cell_len for row in rows if row.tag), default=0)
    body_w = max(
        (row.body.cell_len for row in rows if not row.free or row.body.cell_len <= NOTE_CAP),
        default=0,
    )
    marks_w = max((row.marks.cell_len for row in rows), default=0)

    def line(row: FullRow, form: str | None, name_width: int) -> Text:
        text = Text(indent + " " * (number_w - row.number.cell_len))
        text.append_text(row.number)
        text.append("  ")
        name = row.name.copy()
        name.truncate(name_width, overflow="ellipsis")
        text.append_text(_padded(name, name_width))
        if tag_w:
            text.append("  ")
            text.append_text(_padded(row.tag or Text(), tag_w))
        text.append("  ")
        tail = Text()
        if marks_w:
            tail.append("  ")
            tail.append_text(_padded(row.marks, marks_w))
        if note := login_segment(row.acc, form, now, gap=""):
            tail.append_text(login_sep)
            tail.append(note, style=palette.muted)
        else:
            tail.rstrip()
        body = row.body.copy()
        if row.free:
            limit = width - text.cell_len - tail.cell_len
            if cut_notes:
                limit = min(limit, max(body_w, NOTE_CAP))
            body.truncate(max(limit, body_w, NAME_FLOOR), overflow="ellipsis")
        text.append_text(_padded(body, body_w))
        text.append_text(tail)
        text.rstrip()
        return text

    def over(lines: list[Text]) -> int:
        return max((text.cell_len for text in lines), default=0) - width

    for form, cut in (("full", False), ("short", False), ("short", True), (None, True)):
        lines = [line(row, form, name_w) for row in rows]
        if cut and (excess := over(lines)) > 0:
            narrow = max(min(name_w, NAME_FLOOR), name_w - excess)
            lines = [line(row, form, narrow) for row in rows]
        if over(lines) <= 0:
            return lines
    return None


def spend_chip(acc: AccountSnapshot, now: float, palette: Palette) -> Chip | None:
    """``$$ 95% · resets 9d  $19.00 / $20.00``, or None without spend."""
    text = spend_mini(acc, palette)
    if text is None:
        return None
    # ``usage_rows`` lists spend first.
    text.append(f" · {usage_rows(acc.usage.last_good, now)[0][2]}", style=palette.muted)
    return Chip(text)


def _full_usage(
    acc: AccountSnapshot, now: float, palette: Palette
) -> tuple[dict[str, Chip], Text | None, bool]:
    """A dashboard row's ``(chips, note, ahead of pace and not yet full)``."""
    sentinel = acc.usage.sentinel
    if sentinel is not None:
        style = palette.muted if sentinel == USAGE_API_KEY else palette.sev_warn
        return {}, Text(data.sentinel_label(sentinel, acc.number), style=style), False
    if acc.usage.last_error == NO_PLAN_ERROR:
        return {}, Text("no plan", style=palette.sev_warn), False
    last_good = acc.usage.last_good if isinstance(acc.usage.last_good, dict) else {}
    stale = acc.usage.age_s is not None and acc.usage.age_s > STALE_OK_S

    def unknown(label: str) -> Chip:
        return Chip(Text(f"{label}    ?", style=palette.muted))

    def figured(label: str, window: dict, pct: float) -> Chip:
        reading = data.chip_label(label, data.reset_text(window, now), pct)
        color = palette.severity(pct)
        return Chip(
            Text(reading, style=palette.muted),
            Text(f"{pct:3.0f}%", style=f"{color} dim" if stale else color),
        )

    chips: dict[str, Chip] = {}
    ahead = False
    for key, label in (("five_hour", FIVE_HOUR_LABEL), ("seven_day", "7d")):
        window = last_good.get(key)
        if not window:
            continue
        pct = window.get("pct")
        if not isinstance(pct, (int, float)) or oauth.window_reset_passed(window, now):
            # No figure, or one for a window that has ended: unknown, not 0%.
            chips[label] = unknown(label)
            continue
        chips[label] = figured(label, window, float(pct))
        if key == "seven_day":
            result = pace.compute_pace(window, fetched_at=acc.usage.fetched_at)
            ahead = pct < 100 and bool(result and result.ahead)
    for window in last_good.get("scoped") or []:
        name = window["name"]
        if oauth.window_reset_passed(window, now):
            chips[name] = unknown(name)
            continue
        chips[name] = figured(name, window, float(window["pct"]))
        if float(window["pct"]) >= 100:
            chips[name] = chips[name]._replace(tail=Text(" (!)", style=palette.sev_crit))
    rejected = last_good.get("rejected")
    if isinstance(rejected, dict):  # a refused setup-token probe
        reading = data.chip_label("rejected", data.reset_text(rejected, now))
        chips["rejected"] = Chip(
            Text(f"{reading.removesuffix(':')} (!)", style=palette.sev_crit)
        )
    if spend := spend_chip(acc, now, palette):
        chips[SPEND_LABEL] = spend
    if not chips:
        return {}, Text("usage unknown", style=palette.muted), False
    return chips, None, ahead


def _full_marks(acc: AccountSnapshot, ahead: bool, palette: Palette) -> Text:
    """A dashboard row's marks: ``(ahead) ○ cloud (disabled) th 75% · Ultra``."""
    marks = [Text("(ahead)", style=palette.sev_warn)] if ahead else []
    if acc.cloud_pinned:
        marks.append(Text("○ cloud", style=f"bold {palette.sev_warn}"))
    if acc.disabled:
        marks.append(Text("(disabled)", style=palette.muted))
    if acc.policy.threshold is not None:
        marks.append(Text(f"th {acc.policy.threshold:g}%", style=palette.muted))
    plan = Text()
    _append_plan(plan, acc, "", palette)
    if plan:
        marks.append(plan)
    return Text(" ").join(marks)


def full_minis(
    accs: list[AccountSnapshot], now: float, width: int, *,
    palette: Palette, tag_shown: Callable[[AccountSnapshot], bool],
) -> list[Text] | None:
    """The dashboard's rows in the full form, None where ``width`` has no room."""
    usage = [_full_usage(acc, now, palette) for acc in accs]
    bodies = full_bodies([(chips, note) for chips, note, _ahead in usage], Text("  "))
    rows = []
    for acc, body, (_chips, note, ahead) in zip(accs, bodies, usage):
        name = Text()
        if acc.alias:
            name.append(acc.alias, style=f"bold {palette.accent}")
            name.append(f" ({acc.email})", style=palette.foreground)
        else:
            name.append(acc.email, style=palette.foreground)
        tag = None
        if tag_shown(acc):
            org = Text(acc.display_tag)
            org.truncate(22, overflow="ellipsis")
            tag = Text.assemble("[", org, "]", style=palette.muted)
        rows.append(FullRow(
            acc, Text(acc.number, style=f"bold {palette.muted}"), name, body,
            _full_marks(acc, ahead, palette), free=note is not None, tag=tag,
        ))
    return full_rows(
        rows, width, now=now, palette=palette,
        login_sep=Text(" · ", style=palette.track), cut_notes=True,
    )


class AccountsPanel(Static):
    """Static account overview: the active account full-size, others as
    one-line minis (in slot order, expanded in place). The dashboard's — and
    with ``show_minis=False`` the auto screen's — always-visible monitor."""

    def __init__(self, *, show_minis: bool = True, id: str | None = None) -> None:
        super().__init__(id=id)
        self._show_minis = show_minis

    def on_mount(self) -> None:
        self.watch(self.app, "snapshot", lambda _snap: self.refresh(layout=True))
        self.watch(self.app, "theme", lambda _t: self.refresh(layout=True))
        self.watch(self.app, "rows_form", lambda _form: self.refresh(layout=True))

    def render(self) -> Text:
        app: "CswapApp" = self.app  # type: ignore[assignment]
        palette = Palette.from_theme(app.current_theme)
        snap = app.snapshot
        if snap is None:
            return Text("loading…", style=palette.muted)
        if not snap.accounts:
            return Text(
                "No managed accounts yet.\n"
                "Use the menu below: Add account — sign in to one, save your "
                "current Claude Code login, or use a setup-token / API key.",
                style=palette.muted,
            )
        now = time.time()
        panel_width = self.size.width or 80
        width = panel_width - 2
        # One login-note form for all the minis, so the rows that carry one
        # read alike; the card's header also carries the plan and age, so it
        # fits its own.
        inactive = [acc for acc in snap.accounts if not acc.is_active and self._show_minis]
        full = app.rows_form == "full" and full_minis(
            inactive, now, panel_width, palette=palette, tag_shown=app.tag_shown
        )
        minis = iter(
            full
            or fit_login(
                lambda login: [
                    mini_account_text(
                        acc, now, palette=palette, login=login,
                        show_tag=app.tag_shown(acc),
                    )
                    for acc in inactive
                ],
                panel_width,
            )
        )
        blocks: list[Text] = []
        for acc in snap.accounts:
            if acc.is_active:
                blocks.append(
                    fitted_card_text(
                        acc, width, panel_width,
                        threshold=(
                            app.threshold_pct
                            if acc.policy.threshold is None
                            else acc.policy.threshold
                        ),
                        weekly_threshold=app.weekly_threshold_pct, now=now,
                        palette=palette, show_tag=app.tag_shown(acc),
                    )
                )
            elif self._show_minis:
                blocks.append(next(minis))
        if not blocks:
            return Text("no active managed login", style=palette.muted)
        text = Text()
        previous_multiline = False
        for i, block in enumerate(blocks):
            multiline = "\n" in block.plain
            if i:
                # breathe around the expanded active card
                text.append("\n\n" if (multiline or previous_multiline) else "\n")
            text.append(block)
            previous_multiline = multiline
        return text


class AccountCard(Static):
    """One account rendered full-size (used by the switch screen's list)."""

    def __init__(self, acc: AccountSnapshot, *, threshold: float | None = None) -> None:
        super().__init__()
        self._acc = acc
        self._threshold = threshold

    def set_account(self, acc: AccountSnapshot) -> None:
        self._acc = acc
        self.refresh(layout=True)

    def render(self) -> Text:
        width = self.size.width or 80
        return fitted_card_text(
            self._acc, width, width, threshold=self._threshold,
            palette=Palette.from_theme(self.app.current_theme),
            show_tag=self.app.tag_shown(self._acc),
        )


class AccountItem(ListItem):
    """ListView row wrapping an :class:`AccountCard`; remembers its slot."""

    def __init__(self, acc: AccountSnapshot) -> None:
        super().__init__(AccountCard(acc))
        self.number = acc.number
        self.email = acc.email

    def set_account(self, acc: AccountSnapshot) -> None:
        self.number = acc.number
        self.email = acc.email
        self.query_one(AccountCard).set_account(acc)


class MenuItem(ListItem):
    """One menu row: a label plus an action id the screen dispatches on.

    ``account`` is the account a line was drawn from, where it names one.
    """

    def __init__(
        self,
        label: str,
        action_id: str,
        account: AccountSnapshot | None = None,
        *,
        muted: bool = False,
    ) -> None:
        item = Static(label, markup=False)
        if muted:
            item.add_class("menu-item-muted")
        super().__init__(item)
        self.action_id = action_id
        self.account = account
