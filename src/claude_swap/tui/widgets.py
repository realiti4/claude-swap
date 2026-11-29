"""Shared render widgets: usage bars, account cards, and the accounts panel.

``bar_cells``/``usage_bar`` are custom renderers rather than Textual's
``ProgressBar`` because the design needs three things the stock widget
doesn't do: a severity color ramp, an optional threshold tick mark (the
auto-switch trigger line), and stale-measurement dimming.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable

from rich.cells import cell_len
from rich.text import Text
from textual.widgets import ListItem, Static

from claude_swap import oauth, pace, pin, subscription
from claude_swap.json_output import (
    USAGE_API_KEY,
    USAGE_FOREIGN_CREDENTIAL,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
)
from claude_swap.models import AccountSnapshot
from claude_swap.oauth import FIVE_HOUR_LABEL
from claude_swap.printer import format_age
from claude_swap.switcher import ERROR_NOTES
from claude_swap.usage_store import STALE_OK_S
from claude_swap.tui import data
from claude_swap.tui.theme import Palette

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

_BAR_FILLED = "━"
_BAR_HALF = "╸"
_BAR_EMPTY = "─"
_BAR_TICK = "┃"


def bar_cells(
    pct: float | None,
    width: int,
    *,
    stale: bool = False,
    threshold: float | None = None,
    palette: Palette = Palette.DARK,
) -> Text:
    """Just the bar glyphs: severity-colored fill, track, optional tick."""
    text = Text()
    if pct is None:
        text.append(_BAR_EMPTY * width, style=palette.track)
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
        if tick_at is not None and i == tick_at:
            text.append(_BAR_TICK, style=palette.sev_warn)
        elif i < full:
            text.append(_BAR_FILLED, style=fill_style)
        elif i == full and half:
            text.append(_BAR_HALF, style=fill_style)
        else:
            text.append(_BAR_EMPTY, style=palette.track)
    return text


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


def pin_is_broken(acc: AccountSnapshot) -> bool:
    """Whether pinning to ``acc`` currently cannot produce a bearer.

    Only the states where the pinned account genuinely has no usable
    credential count. ``token expired`` deliberately does not: the proxy
    refreshes that itself, and flagging it would cry wolf on the normal case.
    ``keychain unavailable`` is a read problem on THIS process, not evidence
    about the credential, so it is left alone too — a warning that fires on
    "I could not look" teaches people to ignore warnings.
    """
    # An API-key account can never produce one: `sk-ant-api…` is not OAuth
    # JSON, so the provider returns None for every request and each one fails
    # open. `kind` rather than the sentinel — the sentinel is derived and reads
    # something else entirely for an unreadable backup blob or a locked macOS
    # keychain, while `kind` is the same fact set_pin refuses on.
    if getattr(acc, "kind", None) == "api_key":
        return True
    return acc.usage.sentinel in (
        USAGE_NO_CREDENTIALS,      # nothing stored for the slot
        USAGE_RELOGIN_REQUIRED,    # refresh lineage dead; only a human fixes it
        USAGE_FOREIGN_CREDENTIAL,  # the stored credential is another account's
    )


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
    cloud_pinned: bool = False,
    show_tag: bool = True,
    login: str | None = "full",
) -> Text:
    """The full account card: header line + per-window bar rows. Each row's
    tick is the switch line that row is judged against: ``threshold`` on the
    5h (and spend) rows, ``weekly_threshold`` — when set — on the 7d and
    per-model rows, which reset weekly. ``login`` is the form of the re-login
    note that ends the header while the login is due (see ``LOGIN_FORMS``).

    ``cloud_pinned`` marks the account that owns the claude.ai-side assets
    (Remote Control sessions, Artifacts). It is independent of ``is_active``
    — inference follows the active account while those stay pinned — so both
    badges can appear, on different accounts or the same one.
    """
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
    if cloud_pinned:
        # Same marker shape as "● active" — the two are sibling states of one
        # account, and a lone glyph read as decoration next to the usage
        # figures rather than as a label.
        text.append("   ○ cloud", style=f"bold {palette.sev_warn}")
        if pin_is_broken(acc):
            # The pin is FAIL-OPEN: an account that cannot mint a bearer sends
            # RC and Artifacts back to whichever account is active, silently.
            # The account's own row already says "re-login needed", but the
            # cloud marker looked healthy right next to it — so the one place
            # that claims "your claude.ai side lives here" was the one place
            # not admitting it no longer does.
            text.append(" (not applying)", style=f"bold {palette.sev_crit}")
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
    bar_width = max(12, min(30, width - 42 - label_width))
    for label, pct, suffix, suffix_full in rows:
        # everything on a row except the suffix: indent, label, bar, " NNN%"
        # (or "  usage unknown" on a row without a figure), gap
        row_overhead = 4 + label_width + 1 + bar_width + (15 if pct is None else 5) + 2
        # per-row: show the absolute clock only where it fits, so a long
        # spend row degrading doesn't cost the 5h/7d rows their clocks
        if suffix_full != suffix and row_overhead + len(suffix_full) <= width:
            suffix = suffix_full
        row_line = (
            weekly_threshold
            if weekly_threshold is not None and label not in ("$$", FIVE_HOUR_LABEL)
            else threshold
        )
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


def mini_account_text(
    acc: AccountSnapshot,
    now: float,
    *,
    palette: Palette = Palette.DARK,
    login: str | None = "full",
    cloud_pinned: bool = False,
    show_tag: bool = True,
) -> Text:
    """One minimized line for an inactive account.

    ``2  work@acme.dev [personal]   5h 92% · 7d 63%`` — pcts only, severity
    colored; a window at/over 100% brings its reset countdown along, and a
    maxed per-model window shows as ``Fable (!)``. Sentinel states show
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
    if cloud_pinned:
        # Labelled, like the full card: a bare glyph sitting between the
        # org tag and the usage figures read as decoration, not as a state.
        text.append("  ○ cloud", style=f"bold {palette.sev_warn}")
        if pin_is_broken(acc):
            text.append(" (not applying)", style=f"bold {palette.sev_crit}")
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
    if not parts:
        text.append("usage unknown", style=palette.muted)
    return _end_mini(text, acc, login, now, palette)


class AccountsPanel(Static):
    """Static account overview: the active account full-size, others as
    one-line minis (in slot order, expanded in place). The dashboard's — and
    with ``show_minis=False`` the auto screen's — always-visible monitor."""

    def __init__(self, *, show_minis: bool = True, id: str | None = None) -> None:
        super().__init__(id=id)
        self._show_minis = show_minis
        self._pinned_identity: "tuple[str, str] | None" = None

    def on_mount(self) -> None:
        self.watch(self.app, "snapshot", lambda _snap: self._resolve_and_refresh())
        # THEME ONLY REPAINTS. The pin did not move, so re-resolving it here
        # would put the package lookup back on a path that is not a snapshot.
        self.watch(self.app, "theme", lambda _t: self.refresh(layout=True))

    def _resolve_and_refresh(self) -> None:
        """Ask the pin ONCE per snapshot, like AccountCard's owner does.

        `render()` used to ask it. That is one call per repaint rather than
        the N `AccountCard` was making, so the arithmetic is milder — but the
        argument in that class's docstring is about WHEN `render()` fires, not
        how many widgets fire it: resize and reflow, not the 3s poll. This
        widget already watched `snapshot`, so the answer had a place to live
        and simply was not put there.
        """
        self._pinned_identity = pin.pinned_identity(self.app.switcher)
        self.refresh(layout=True)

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
        def is_pinned(acc: AccountSnapshot) -> bool:
            return pin.account_is_pinned(self._pinned_identity, acc.email, acc.org_uuid)

        # One login-note form for all the minis, so the rows that carry one
        # read alike; the card's header also carries the plan and age, so it
        # fits its own.
        inactive = [acc for acc in snap.accounts if not acc.is_active and self._show_minis]
        minis = iter(
            fit_login(
                lambda login: [
                    mini_account_text(
                        acc, now, palette=palette, login=login,
                        cloud_pinned=is_pinned(acc), show_tag=app.tag_shown(acc),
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
                        acc, width, panel_width, threshold=app.threshold_pct,
                        weekly_threshold=app.weekly_threshold_pct, now=now,
                        palette=palette, cloud_pinned=is_pinned(acc),
                        show_tag=app.tag_shown(acc),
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
    """One account rendered full-size (used by the switch screen's list).

    ``cloud_pinned`` IS HANDED IN, not asked for. This used to call
    ``pin.pinned_identity`` from ``render()``, which is per-widget and not on the
    poll: it fires on every repaint, resize and reflow, so N accounts cost N
    package resolutions per frame (measured 450us each with the extra absent,
    the majority case). Steady state that is 0.15% of a 3s tick and would not
    be worth a line, but a held arrow key repaints at key-repeat rate and the
    same work becomes ~13% of a core. The panel beside this already resolves
    it once per render and passes it down; this is the same fact, resolved
    once per SNAPSHOT one frame further up.
    """

    def __init__(
        self, acc: AccountSnapshot, *, threshold: float | None = None,
        cloud_pinned: bool = False,
    ) -> None:
        super().__init__()
        self._acc = acc
        self._threshold = threshold
        self._cloud_pinned = cloud_pinned

    def set_account(self, acc: AccountSnapshot, *, cloud_pinned: bool = False) -> None:
        self._acc = acc
        self._cloud_pinned = cloud_pinned
        self.refresh(layout=True)

    def render(self) -> Text:
        width = self.size.width or 80
        return fitted_card_text(
            self._acc, width, width, threshold=self._threshold,
            palette=Palette.from_theme(self.app.current_theme),
            cloud_pinned=self._cloud_pinned,
            show_tag=self.app.tag_shown(self._acc),
        )


class AccountItem(ListItem):
    """ListView row wrapping an :class:`AccountCard`; remembers its slot."""

    def __init__(self, acc: AccountSnapshot, *, cloud_pinned: bool = False) -> None:
        super().__init__(AccountCard(acc, cloud_pinned=cloud_pinned))
        self.number = acc.number
        self.email = acc.email

    def set_account(self, acc: AccountSnapshot, *, cloud_pinned: bool = False) -> None:
        self.number = acc.number
        self.email = acc.email
        self.query_one(AccountCard).set_account(acc, cloud_pinned=cloud_pinned)


class MenuItem(ListItem):
    """One menu row: a label plus an action id the screen dispatches on."""

    def __init__(self, label: str, action_id: str, *, muted: bool = False) -> None:
        item = Static(label, markup=False)
        if muted:
            item.add_class("menu-item-muted")
        super().__init__(item)
        self.action_id = action_id
