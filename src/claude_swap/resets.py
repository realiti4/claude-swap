"""Account reset-time sorting and rendering for ``cswap resets``.

Builds sorted reset rows from the usage entries ``ClaudeAccountSwitcher``
collects, renders the human-readable table, and projects the ``--json``
schema-v1 payload. Holds no account-store or network logic.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from claude_swap import oauth
from claude_swap.json_output import SCHEMA_VERSION
from claude_swap.poll_policy import parse_reset_ts
from claude_swap.printer import accent, bolded, dimmed, muted
from claude_swap.usage_store import UsageEntry

SortBy = Literal["next", "hourly", "weekly"]

_SENTINEL_STATUS = {
    "no credentials": "no_credentials",
    "token expired": "token_expired",
    "api key": "api_key",
    "keychain unavailable": "keychain_unavailable",
    "re-login needed": "relogin_required",
    "foreign credential": "foreign_credential",
}


@dataclass(frozen=True)
class ResetWindow:
    """Normalized reset information for one usage window (5h or 7d)."""

    resets_at: str | None
    resets_ts: float | None
    pct: float | None
    countdown: str | None
    clock: str | None
    passed: bool

    @property
    def future_ts(self) -> float | None:
        """POSIX timestamp when this window resets in the future, else None."""
        if self.passed or self.resets_ts is None:
            return None
        return self.resets_ts

    def to_json(self) -> dict:
        out: dict = {}
        if self.pct is not None:
            out["pct"] = self.pct
        if self.resets_at is not None:
            out["resetsAt"] = self.resets_at
        if self.countdown is not None:
            out["countdown"] = self.countdown
        if self.clock is not None:
            out["clock"] = self.clock
        out["passed"] = self.passed
        return out


@dataclass(frozen=True)
class AccountResetRow:
    """One managed account's hourly and weekly reset windows."""

    number: int
    email: str
    alias: str
    active: bool
    disabled: bool
    usage_status: str
    sentinel: str | None
    hourly: ResetWindow | None
    weekly: ResetWindow | None

    @property
    def display_name(self) -> str:
        return self.alias or self.email

    @property
    def next_reset_ts(self) -> float | None:
        """Earliest upcoming reset timestamp across hourly and weekly windows."""
        candidates = [
            ts
            for w in (self.hourly, self.weekly)
            if w is not None and (ts := w.future_ts) is not None
        ]
        return min(candidates) if candidates else None

    @property
    def next_reset_at(self) -> str | None:
        """ISO-8601 timestamp of the earliest upcoming reset, or None."""
        candidates = [
            (w.future_ts, w.resets_at)
            for w in (self.hourly, self.weekly)
            if w is not None and w.future_ts is not None and w.resets_at is not None
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda item: item[0])[1]

    def sort_key(self, sort_by: SortBy) -> tuple[float, float, float, int]:
        """Deterministic sort key: soonest upcoming reset first, unknown last."""
        h_ts = (
            self.hourly.future_ts
            if self.hourly is not None and self.hourly.future_ts is not None
            else math.inf
        )
        w_ts = (
            self.weekly.future_ts
            if self.weekly is not None and self.weekly.future_ts is not None
            else math.inf
        )
        if sort_by == "hourly":
            return (h_ts, w_ts, math.inf, self.number)
        if sort_by == "weekly":
            return (w_ts, h_ts, math.inf, self.number)
        next_ts = self.next_reset_ts if self.next_reset_ts is not None else math.inf
        return (next_ts, h_ts, w_ts, self.number)


def _extract_window(window: object, now: float) -> ResetWindow | None:
    if not isinstance(window, dict):
        return None
    resets_at_raw = window.get("resets_at")
    resets_at = resets_at_raw if isinstance(resets_at_raw, str) and resets_at_raw else None
    ts = parse_reset_ts(resets_at) if resets_at else None
    passed = oauth.window_reset_passed(window, now=now)

    countdown: str | None = None
    clock: str | None = None
    if ts is not None:
        now_utc = datetime.fromtimestamp(now, tz=timezone.utc)
        reset_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        countdown = oauth.format_countdown(ts - now)
        clock = oauth.reset_clock_string(reset_utc, now_utc)
    elif "clock" in window:
        countdown = str(window.get("countdown", "?"))
        clock = str(window["clock"])

    raw_pct = window.get("pct")
    pct = float(raw_pct) if isinstance(raw_pct, (int, float)) else None
    if resets_at is None and clock is None:
        return None
    return ResetWindow(
        resets_at=resets_at,
        resets_ts=ts,
        pct=pct,
        countdown=countdown,
        clock=clock,
        passed=passed,
    )


def _usage_for_row(entry: UsageEntry, *, decision_grade: bool) -> tuple[dict | None, str, str | None]:
    """Return ``(usage_dict, usage_status, sentinel)`` for one entry."""
    if decision_grade:
        val = entry.decision_value()
    else:
        val = entry.sentinel if entry.sentinel is not None else entry.last_good

    if isinstance(val, dict):
        return val, "ok", None
    if isinstance(val, str):
        return None, _SENTINEL_STATUS.get(val, "unavailable"), val
    return None, "unavailable", None


def build_reset_rows(
    accounts_info: list[tuple[int, str, str, str, bool, str, str]],
    entries: dict[str, UsageEntry],
    disabled_by_slot: dict[str, bool],
    *,
    sort_by: SortBy = "next",
    now: float,
    decision_grade: bool = False,
) -> list[AccountResetRow]:
    """Build and sort account reset rows for human display or JSON output."""
    rows: list[AccountResetRow] = []
    for num, email, _org_name, _org_uuid, is_active, _creds, alias in accounts_info:
        entry = entries.get(str(num), UsageEntry())
        usage, status, sentinel = _usage_for_row(entry, decision_grade=decision_grade)
        hourly = _extract_window(usage.get("five_hour"), now) if usage else None
        weekly = _extract_window(usage.get("seven_day"), now) if usage else None
        rows.append(
            AccountResetRow(
                number=num,
                email=email,
                alias=alias,
                active=is_active,
                disabled=disabled_by_slot.get(str(num), False),
                usage_status=status,
                sentinel=sentinel,
                hourly=hourly,
                weekly=weekly,
            )
        )
    rows.sort(key=lambda row: row.sort_key(sort_by))
    return rows


def format_reset_cell(window: ResetWindow | None) -> str:
    """Plain-text rendering of a single reset cell."""
    if window is None:
        return "-"
    if window.passed:
        return f"reset ({window.clock})" if window.clock else "reset"
    if window.clock and window.countdown is not None:
        return f"{window.clock} (in {window.countdown})"
    if window.clock:
        return window.clock
    return "-"


def _account_label_parts(row: AccountResetRow) -> tuple[str, str]:
    """Return ``(plain_label, styled_label)`` so column padding stays aligned."""
    base = row.display_name
    markers_plain = ""
    markers_styled = ""
    if row.active:
        markers_plain += " (active)"
        markers_styled += f" {accent('(active)')}"
    if row.disabled:
        markers_plain += " (disabled)"
        markers_styled += f" {muted('(disabled)')}"
    styled_base = accent(base) if row.alias else base
    return f"{base}{markers_plain}", f"{styled_base}{markers_styled}"


def render_resets_table(rows: list[AccountResetRow]) -> list[str]:
    """Render the aligned ``cswap resets`` table lines."""
    headers = ("ACCOUNT", "HOURLY RESET", "WEEKLY RESET")
    rendered: list[tuple[tuple[str, str], tuple[str, str], tuple[str, str]]] = []
    for row in rows:
        acct_plain, acct_styled = _account_label_parts(row)
        if row.sentinel is not None:
            h_plain = f"({row.sentinel})"
            h_styled = muted(h_plain)
            w_plain = "-"
            w_styled = dimmed("-")
        else:
            h_plain = format_reset_cell(row.hourly)
            w_plain = format_reset_cell(row.weekly)
            h_styled = dimmed(h_plain) if h_plain == "-" or h_plain.startswith("reset") else h_plain
            w_styled = dimmed(w_plain) if w_plain == "-" or w_plain.startswith("reset") else w_plain
        rendered.append(((acct_plain, acct_styled), (h_plain, h_styled), (w_plain, w_styled)))

    col1_w = max([len(headers[0]), *(len(r[0][0]) for r in rendered)])
    col2_w = max([len(headers[1]), *(len(r[1][0]) for r in rendered)])

    lines = [
        bolded(f"{headers[0]:<{col1_w}}   {headers[1]:<{col2_w}}   {headers[2]}")
    ]
    for (a_plain, a_styled), (h_plain, h_styled), (_w_plain, w_styled) in rendered:
        pad1 = " " * (col1_w - len(a_plain))
        pad2 = " " * (col2_w - len(h_plain))
        lines.append(f"{a_styled}{pad1}   {h_styled}{pad2}   {w_styled}")
    return lines


def resets_payload(
    rows: list[AccountResetRow],
    *,
    sort_by: SortBy,
    active_account_number: int | None,
) -> dict:
    """Build the schema-v1 ``cswap resets --json`` payload."""
    accounts = []
    for row in rows:
        item: dict = {
            "number": row.number,
            "email": row.email,
            "active": row.active,
            "usageStatus": row.usage_status,
            "nextResetAt": row.next_reset_at,
            "hourly": row.hourly.to_json() if row.hourly is not None else None,
            "weekly": row.weekly.to_json() if row.weekly is not None else None,
        }
        if row.alias:
            item["alias"] = row.alias
        if row.disabled:
            item["disabled"] = True
        accounts.append(item)
    return {
        "schemaVersion": SCHEMA_VERSION,
        "sortBy": sort_by,
        "activeAccountNumber": active_account_number,
        "accounts": accounts,
    }
