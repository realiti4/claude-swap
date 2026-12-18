"""Byte-for-byte goldens of the token figures in ``cswap list`` and ``cswap status``.

Each case renders one view end to end in the temporary home from made-up
accounts and compares it with its file under ``tests/goldens/display``:
``cswap list`` plain and with bars at the widths where one gives way to the
other, ``cswap status``, their ``--json`` and the list a switch prints. The
clocks, the time zone, the terminal width and the colour depth are pinned.

A ``.txt`` golden ends every line in ``|``, so trailing blanks stay visible,
and writes each ESC byte as the four characters ``\\x1b``. A ``.json``
golden holds the payload the CLI prints, or only its token part
(``_projection``).

To accept a change to the views, run::

    CSWAP_GOLDENS_UPDATE=1 uv run pytest tests/test_display_goldens.py -n 0

It rewrites each golden the run renders differently, or writes it for a new
case, and fails that case, so the run lists them for review.

The module is skipped where ``time.tzset`` is missing, that is on Windows.
"""

import difflib
import itertools
import json
import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from claude_swap import list_view, oauth, printer, switcher, tokens
from claude_swap.credentials import ActiveCredentials
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED
from claude_swap.process_detection import ClaudeSession
from claude_swap.settings import set_setting
from claude_swap.subscription import identity_key
from claude_swap.usage_store import UsageEntry, with_sentinel

pytestmark = pytest.mark.skipif(not hasattr(time, "tzset"), reason="the time zone needs time.tzset")

# A whole minute, so log stamps parse back exactly; no DST change falls
# inside a period whose bounds are local times.
NOW = datetime(2026, 12, 10, 8, 40, tzinfo=timezone.utc).timestamp()
# Europe/Paris as a POSIX rule, so no tz database is needed: UTC+1 in December.
ZONE = "CET-1CEST,M3.5.0,M10.5.0/3"
M, H, D = 60, 3600, 86400
MIL = 1_000_000
# A weekly window's time left in most readings: the six-character countdown "5d 12h".
WEEK = 5 * D + 12 * H
FABLE = "claude-fable-5-1"
OPUS_48 = "claude-opus-4-8"

GOLDENS = Path(__file__).parent / "goldens" / "display"


# -- Made-up accounts ---------------------------------------------------------


@dataclass(frozen=True)
class Req:
    """One request, sent ``at`` seconds from NOW (negative), with its usage."""

    at: float
    model: str = "claude-opus-5-5"
    inp: int = 0
    cache_read: int = 0
    cache_write: int = 0
    out: int = 0


@dataclass(frozen=True)
class Acct:
    """One managed slot and what the views read about it.

    ``entry`` is the usage reading ``build`` hands the views in place of
    ``ClaudeAccountSwitcher._collect_usage_entries``; ``api`` is the usage
    endpoint's answer for the real collector; ``login_in`` is when the
    stored login lapses, counted from NOW.
    """

    slot: str
    email: str
    org_uuid: str = ""
    org_name: str = ""
    alias: str = ""
    disabled: bool = False
    plan: dict | None = None
    creds: str | None = None
    login_in: float | None = None
    entry: UsageEntry | None = None
    api: dict | None = None


@dataclass(frozen=True)
class Scenario:
    """Accounts and their history.

    Each interval is ``(start, slot, requests)``: a switch line in the log
    opens it, and its requests go into one transcript.
    """

    accounts: tuple[Acct, ...]
    active: str
    intervals: tuple[tuple[float, str, tuple[Req, ...]], ...]
    cleanup_days: int | None = None
    settings: dict = field(default_factory=dict)
    instances: bool = False


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def window(pct, resets_in: float) -> dict:
    """A stored usage window that resets ``resets_in`` seconds from NOW.

    The shape ``oauth.build_usage_result`` keeps, its countdown and clock
    read from the frozen clock, so it is built inside a test.
    """
    resets_at = iso(NOW + resets_in)
    countdown, clock = oauth.format_reset(resets_at)
    return {"pct": pct, "resets_at": resets_at, "countdown": countdown, "clock": clock}


def scoped(name: str, pct, resets_in: float) -> dict:
    return {"name": name, **window(pct, resets_in)}


def reading(usage: dict, age: float = 0.0, **kw) -> UsageEntry:
    """A usage entry read ``age`` seconds before NOW."""
    return UsageEntry(last_good=usage, fetched_at=NOW - age, age_s=age, **kw)


def plan(
    tier: str,
    *,
    org_type: str | None = None,
    name: str | None = None,
    created: str | None = None,
    status: str = "active",
    billing: str = "stripe_subscription",
) -> dict:
    """A plan record as ``subscription.fetch_plan`` stores it.

    ``planDisplayName`` is always present, so the plan store does not fetch
    the record again.
    """
    record = {"tier": tier}
    if org_type is not None:
        record["organizationType"] = org_type
    record.update(billingType=billing, subscriptionStatus=status, planDisplayName=name)
    if created is not None:
        record["subscriptionCreatedAt"] = created
    return record


def oauth_creds(slot: str, login_in: float | None = None) -> str:
    """A slot's stored OAuth login, its access token valid three more days."""
    blob = {
        "accessToken": f"golden-access-{slot}",
        "refreshToken": f"golden-refresh-{slot}",
        "expiresAt": int((NOW + 3 * D) * 1000),
        "scopes": ["user:profile", "user:inference"],
    }
    if login_in is not None:
        blob["refreshTokenExpiresAt"] = int((NOW + login_in) * 1000)
    return json.dumps({"claudeAiOauth": blob})


def _max_plan(created: str | None = None) -> dict:
    return plan("default_claude_max_5x", org_type="claude_max", name="Max", created=created)


def _ultra_plan(created: str = "2026-03-14T07:30:00Z") -> dict:
    return plan("default_claude_max_20x", org_type="claude_max", name="Ultra", created=created)


def _max(usage: dict, *, age: float = 0.0, login_in: float | None = None,
         created: str = "2025-07-03T06:20:00Z") -> Acct:
    """Slot 1's Max 5x account, renewing on the 3rd."""
    return Acct("1", "max@example.com", "org-max", plan=_max_plan(created), login_in=login_in,
                entry=reading(usage, age))


def _ultra(slot: str, usage: dict, *, age: float = 0.0, created: str = "2026-03-14T07:30:00Z") -> Acct:
    """An Ultra account; renewing on the 14th, its period starts before a 20-day history."""
    return Acct(slot, "ultra@example.com", "org-ultra", plan=_ultra_plan(created),
                entry=reading(usage, age))


def fleet() -> Scenario:
    """Thirteen accounts: every plan shape, row kind and account state the list draws."""
    accounts = (
        # Max with 5h, 7d and two scoped rows, a login row under them, and both markers.
        _max({"five_hour": window(34, 3 * H + 20 * M), "seven_day": window(62, WEEK),
              "scoped": [scoped("Fable", 100, WEEK), scoped("Opus 4.8", 41, WEEK)]},
             login_in=2 * D),
        # Pro with spend; it shares its email with slot 3, so both carry an org tag.
        Acct("2", "dev@example.com", "org-dev",
             plan=plan("default_claude_ai", org_type="claude_pro", name="Pro",
                       created="2024-11-08T14:05:00Z"),
             entry=reading({"spend": {"used": 1.5, "limit": 10.0, "currency": "USD",
                                      **window(15, 21 * D + 15 * H + 20 * M)},
                            "five_hour": window(8, H + 50 * M), "seven_day": window(21, 3 * D)})),
        # Team with a null 7d, an alias and the calendar period.
        Acct("3", "dev@example.com", "org-acme", "Acme Corp", alias="acme",
             plan=plan("default_claude_max_5x", org_type="claude_team", name="Team"),
             entry=reading({"five_hour": window(12, 4 * H + 10 * M),
                            "scoped": [scoped("Fable", 55, 2 * D)]})),
        # Enterprise renewing an hour from UTC midnight; a null 5h with a reset; an age suffix.
        Acct("4", "ops@globex.example", "org-globex", "Globex",
             plan=plan("default_claude_zero", org_type="claude_enterprise",
                       created="2025-01-05T23:20:00Z"),
             entry=reading({"five_hour": window(None, 2 * H), "seven_day": window(18, 6 * D),
                            "scoped": [scoped("Fable", 9, 6 * D)]}, age=240)),
        # Ultra: no 5h row, and a period older than the history.
        _ultra("5", {"seven_day": window(60, 2 * D), "scoped": [scoped("Fable", 99, 2 * D)]}),
        Acct("6", "api-key-6@token.local", creds="golden-api-key-6",
             entry=with_sentinel(UsageEntry(), USAGE_API_KEY)),
        # Disabled, with a 7d window whose reset has passed.
        Acct("7", "old-max@example.com", "org-oldmax", disabled=True,
             plan=plan("default_claude_max_20x", org_type="claude_max", name="Max"),
             entry=reading({"five_hour": window(20, 30 * M), "seven_day": window(50, -H)}, age=120)),
        # Lapsed to Free on the calendar period; a 5h at 0 % read under five hours ago.
        Acct("8", "lapsed@example.com", "org-lapsed",
             plan=plan("default_claude_ai", status="canceled", billing="none",
                       created="2025-02-20T10:00:00Z"),
             entry=reading({"five_hour": {"pct": 0.0}, "seven_day": window(3, 6 * D)}, age=120)),
        Acct("9", "relogin@example.com", "org-relogin", plan=_max_plan("2025-08-22T05:10:00Z"),
             entry=with_sentinel(reading({"five_hour": window(41, H), "seven_day": window(41, 4 * D)},
                                         age=3 * H), USAGE_RELOGIN_REQUIRED)),
        # No reading, with a login row beside the error.
        Acct("10", "busy@example.com", "org-busy", plan=_max_plan("2025-09-01T12:00:00Z"),
             login_in=3 * D, entry=UsageEntry(last_error="http-429")),
        # An expired login and no requests.
        Acct("11", "expired@example.com", "org-expired", login_in=-H,
             entry=with_sentinel(reading({"five_hour": window(41, H), "seven_day": window(41, 4 * D)},
                                         age=20 * M), USAGE_TOKEN_EXPIRED)),
        # A reading six hours old; a 5h at 0 % read over five hours ago.
        Acct("12", "idle@example.com", "org-idle", plan=_max_plan("2025-04-06T09:00:00Z"),
             entry=reading({"five_hour": {"pct": 0.0}, "seven_day": window(5, 3 * D)}, age=6 * H)),
        # A setup token read from a refused header probe.
        Acct("13", "setup-token-13@token.local",
             entry=reading({"seven_day": window(100, D), "source": "headers",
                            "rejected": {"resets_at": iso(NOW + H), "retry_after_s": 3600}})),
    )
    intervals = (
        (-19 * D, "5", (Req(-19 * D + 10 * M, inp=2_000, cache_read=640 * MIL, out=1_900_000),)),
        (-17 * D, "9", (Req(-17 * D + 10 * M, inp=1_000, cache_read=88 * MIL, out=410_000),)),
        (-9 * D, "3", (Req(-9 * D + 10 * M, inp=700, cache_read=1_250 * MIL, out=3_100_000),)),
        (-8 * D - 12 * H, "6", (Req(-8 * D - 12 * H + 10 * M, inp=45_000, out=1_200),)),
        (-7 * D, "10", (Req(-7 * D + 10 * M, inp=900, cache_read=72 * MIL, out=330_000),)),
        (-6 * D - 12 * H, "1", (Req(-6 * D - 10 * H, inp=1_100, cache_read=2_400 * MIL, out=7_800_000),)),
        (-6 * D, "13", (Req(-6 * D + 10 * M, inp=812, out=96),)),
        (-5 * D, "5", (Req(-5 * D + 10 * M, inp=3_000, cache_read=820 * MIL, out=3 * MIL),
                       Req(-5 * D + 20 * M, FABLE, inp=1_000, cache_read=250 * MIL, out=MIL))),
        (-4 * D, "2", (Req(-4 * D + 10 * M, inp=1_500, cache_read=31 * MIL, out=120_000),)),
        (-3 * D, "12", (Req(-3 * D + 10 * M, inp=600, cache_read=4 * MIL, out=45_200),)),
        (-2 * D, "3", (Req(-2 * D + 10 * M, FABLE, inp=800, cache_read=300 * MIL, out=2 * MIL),
                       Req(-2 * D + 20 * M, inp=400, cache_read=5 * MIL, out=20_000))),
        (-20 * H, "4", (Req(-20 * H + 10 * M, FABLE, inp=500, cache_read=12 * MIL, out=64_000),
                        Req(-19 * H, inp=700, cache_read=26 * MIL, out=150_000))),
        (-18 * H, "8", (Req(-18 * H + 10 * M, inp=300, cache_read=2 * MIL, out=8_100),)),
        (-16 * H, "1", (Req(-16 * H + 10 * M, inp=1_200, cache_read=2_300 * MIL, cache_write=40_000,
                            out=8 * MIL),
                        Req(-15 * H, FABLE, inp=500, cache_read=310 * MIL, out=1_200_000),
                        Req(-14 * H, OPUS_48, inp=900, cache_read=45 * MIL, out=210_000))),
        (-4 * H - 20 * M, "7", (Req(-4 * H - 10 * M, inp=250, cache_read=900_000, out=7_000),)),
        (-3 * H, "4", (Req(-2 * H - 50 * M, inp=350, cache_read=3 * MIL, out=11_000),)),
        (-2 * H - 40 * M, "2", (Req(-2 * H - 30 * M, inp=420, cache_read=1_400_000, out=3_400),)),
        (-H - 50 * M, "1", (Req(-H - 30 * M, inp=2_000, cache_read=120 * MIL, out=640_000),
                            Req(-40 * M, FABLE, inp=600, cache_read=8_400_000, out=52_000))),
    )
    # Every request and file is inside the 20-day history.
    return Scenario(accounts, "1", intervals, cleanup_days=20)


def small(
    *,
    cleanup_days: int = 20,
    max_created: str = "2025-07-03T06:20:00Z",
    ultra_created: str = "2026-03-14T07:30:00Z",
    team_created: str | None = None,
    ultra_resets_in: float = 2 * D,
    ultra_age: float = 0.0,
) -> Scenario:
    """Three accounts for the notes, with a warning and a running session.

    Slot 3 reads exactly as slot 1, which raises the lockstep warning, so the
    order of the notes, the warnings and the running instances is pinned.
    """
    max_usage = {"five_hour": window(34, 3 * H + 20 * M), "seven_day": window(62, WEEK),
                 "scoped": [scoped("Fable", 100, WEEK)]}
    accounts = (
        _max(max_usage, created=max_created),
        _ultra("2", {"seven_day": window(60, ultra_resets_in),
                     "scoped": [scoped("Fable", 99, ultra_resets_in)]},
               age=ultra_age, created=ultra_created),
        Acct("3", "team@acme.example", "org-acme", "Acme Corp",
             plan=plan("default_claude_max_5x", org_type="claude_team", name="Team",
                       created=team_created),
             entry=reading(max_usage)),
    )
    intervals = (
        (-4 * D - 12 * H, "2", (Req(-4 * D - 11 * H, inp=1_000, cache_read=820 * MIL, out=3 * MIL),
                                Req(-4 * D - 10 * H, FABLE, inp=1_000, cache_read=250 * MIL, out=MIL))),
        (-3 * D, "1", (Req(-3 * D + 10 * M, inp=1_100, cache_read=2_400 * MIL, out=7_800_000),)),
        (-2 * D, "3", (Req(-2 * D + 10 * M, inp=400, cache_read=5 * MIL, out=20_000),)),
        (-15 * H, "1", (Req(-15 * H, FABLE, inp=500, cache_read=310 * MIL, out=1_200_000),
                        Req(-H, inp=2_000, cache_read=120 * MIL, out=640_000))),
    )
    return Scenario(accounts, "1", intervals, cleanup_days=cleanup_days, instances=True)


def worst(age: float = 0.0) -> Scenario:
    """The widest usual block: both weekly rows ahead of pace with a six-character countdown."""
    acct = _max({"five_hour": window(34, 4 * H + 50 * M), "seven_day": window(62, WEEK),
                 "scoped": [scoped("Fable", 62, WEEK)]}, age=age, login_in=2 * D)
    requests = (Req(-D, FABLE, inp=999, cache_read=99 * MIL, out=9_900_000),
                Req(-10 * M, inp=2_000, cache_read=999 * MIL, out=99_900_000))
    return Scenario((acct,), "1", ((-D, "1", requests),))


def edges() -> Scenario:
    """Figures at the unit boundaries of ``tokens.human``."""
    acct = _max({"five_hour": window(34, 3 * H), "seven_day": window(20, 6 * D),
                 "scoped": [scoped("Fable", 10, 6 * D)]})
    requests = (Req(-2 * D, inp=998_000_100_001, out=1),
                Req(-D, FABLE, inp=999_949_999, out=999),
                Req(-H, inp=999_950_000, out=999_950))
    return Scenario((acct,), "1", ((-2 * D, "1", requests),))


def anchors() -> Scenario:
    """Today's period rule at its edges.

    Slot 1's anniversary falls later in the current hour, slot 2's anchor
    lies in the future, slot 3's has no zone and slot 4's is on the 31st.
    """
    created = {"1": "2025-06-10T08:55:00Z", "2": "2026-12-20T12:00:00Z",
               "3": "2025-02-14T07:30:00", "4": "2025-01-31T10:00:00Z"}
    accounts = tuple(
        Acct(slot, f"anchor{slot}@example.com", f"org-a{slot}", plan=_max_plan(created[slot]),
             entry=reading({"seven_day": window(20, 6 * D)}))
        for slot in ("1", "2", "3", "4")
    )
    intervals = (
        (-26 * D - 3 * H, "3", (Req(-26 * D - 2 * H - 10 * M, inp=5_000, out=50),)),
        (-15 * D - H, "2", (Req(-15 * D, inp=7_000, out=70),)),
        (-10 * D - H, "1", (Req(-10 * D, inp=4_000, out=40),)),
        (-9 * D, "4", (Req(-9 * D + H, inp=6_000, out=60),)),
        (-H, "1", (Req(-20 * M, inp=3_000, out=30),)),
    )
    return Scenario(accounts, "1", intervals)


def billing_day() -> Scenario:
    """Fleet slots 1, 3 and 8 with ``tokens.billingDay`` set.

    The setting moves the two periods without a subscription date, and not
    the subscription's.
    """
    full = fleet()
    keep = {"1", "3", "8"}
    return replace(
        full,
        accounts=tuple(a for a in full.accounts if a.slot in keep),
        intervals=tuple(i for i in full.intervals if i[1] in keep),
        settings={"tokens.billingDay": "9"},
    )


def usable_first() -> Scenario:
    """The fleet over a 60-day history, with slot 1 at its 5h limit.

    The history holds every previous period, so each header ends in
    ``previous:``. Slot 1, the active account, is usable again in 3h 20m
    and slot 13 in a day, so under ``--usable-first`` both follow the
    usable accounts and read ``· usable in``.
    """
    full = fleet()
    first, *others = full.accounts
    usage = {**first.entry.last_good, "five_hour": window(100, 3 * H + 20 * M)}
    return replace(full, accounts=(replace(first, entry=reading(usage)), *others), cleanup_days=60)


def older() -> Scenario:
    """Previous billing periods against a 32-day history.

    Claude Code's cleanup period, 32 days, bounds the history. Slot 2's
    previous period begins after the history does; slot 1's lies 93.6 %
    inside it, slot 5's 90.0 %, slot 6's 89.9 %, slot 4's 75.4 % and slot
    3's 19.2 %. Slot 7 subscribed five days ago, inside the calendar month.
    Slot 1's first request is older than the history, so it is not counted.
    Slot 4's header is too long for 80 columns.
    """
    accounts = (
        _max({"five_hour": window(34, 3 * H + 20 * M), "seven_day": window(10, 6 * D)},
             created="2025-07-06T10:00:00Z"),
        Acct("2", "dev@example.com", "org-dev",
             plan=plan("default_claude_ai", org_type="claude_pro", name="Pro",
                       created="2024-11-08T14:05:00Z"),
             entry=reading({"five_hour": window(8, H + 50 * M), "seven_day": window(21, 3 * D)})),
        _ultra("3", {"seven_day": window(20, 2 * D)}),
        Acct("4", "platform-engineering@acme-corporation.example", "org-acme", "Acme Corp",
             alias="platform",
             plan=plan("default_claude_max_5x", org_type="claude_team", name="Team"),
             entry=reading({"five_hour": window(12, 4 * H + 10 * M)})),
        Acct("5", "exact@example.com", "org-exact", plan=_max_plan("2025-04-05T08:20:00Z"),
             entry=reading({"seven_day": window(15, 5 * D)})),
        Acct("6", "short@example.com", "org-short", plan=_max_plan("2025-03-05T07:20:00Z"),
             entry=reading({"seven_day": window(25, 5 * D)})),
        Acct("7", "new@example.com", "org-new", plan=_max_plan("2026-12-05T10:20:00Z"),
             entry=reading({"seven_day": window(5, 5 * D)})),
    )
    intervals = (
        (-33 * D, "1", (Req(-33 * D + 10 * M, inp=1_000, cache_read=700 * MIL, out=2 * MIL),
                        Req(-30 * D, inp=2_000, cache_read=1_400 * MIL, out=9 * MIL))),
        (-28 * D, "3", (Req(-28 * D + 10 * M, inp=3_000, cache_read=410 * MIL, out=1_600_000),
                        Req(-25 * D + 10 * M, inp=1_000, cache_read=520 * MIL, out=2 * MIL))),
        (-20 * D, "4", (Req(-20 * D + 10 * M, inp=900, cache_read=88 * MIL, out=400_000),)),
        (-18 * D, "5", (Req(-18 * D + 10 * M, inp=600, cache_read=61 * MIL, out=250_000),)),
        (-16 * D, "6", (Req(-16 * D + 10 * M, inp=400, cache_read=37 * MIL, out=120_000),)),
        (-15 * D, "2", (Req(-15 * D + 10 * M, inp=1_500, cache_read=23 * MIL, out=170_000),)),
        (-14 * D, "7", (Req(-14 * D + 10 * M, inp=500, cache_read=44 * MIL, out=210_000),)),
        (-12 * D, "1", (Req(-12 * D + 10 * M, inp=1_200, cache_read=930 * MIL, out=8 * MIL),)),
        (-7 * D, "7", (Req(-7 * D + 10 * M, inp=300, cache_read=12 * MIL, out=64_000),)),
        (-5 * D, "4", (Req(-5 * D + 10 * M, inp=700, cache_read=12 * MIL, out=80_000),)),
        (-4 * D, "5", (Req(-4 * D + 10 * M, inp=300, cache_read=9 * MIL, out=40_000),)),
        (-3 * D, "1", (Req(-3 * D + 10 * M, inp=1_100, cache_read=1_100 * MIL, out=5 * MIL),)),
        (-2 * D, "6", (Req(-2 * D + 10 * M, inp=200, cache_read=4 * MIL, out=30_000),)),
        (-H, "2", (Req(-50 * M, inp=420, cache_read=1_400_000, out=3_400),)),
    )
    return Scenario(accounts, "1", intervals, cleanup_days=32)


def wire() -> Scenario:
    """Two accounts read through the real usage collector."""
    accounts = (
        Acct("1", "test@example.com",
             plan=plan("default_claude_max_5x", org_type="claude_team", name="Team"),
             api={"five_hour": {"utilization": 10, "resets_at": iso(NOW + 3 * H + 30)},
                  "seven_day": {"utilization": 50, "resets_at": iso(NOW + 2 * D + 30)},
                  "limits": [{"kind": "weekly_scoped", "percent": 40, "resets_at": iso(NOW + 2 * D + 30),
                              "scope": {"model": {"display_name": "Fable"}}}]}),
        Acct("2", "account2@example.com", plan=_ultra_plan(),
             api={"seven_day": {"utilization": 23, "resets_at": iso(NOW + 4 * D + 30)},
                  "limits": [{"kind": "weekly_scoped", "percent": 12, "resets_at": iso(NOW + 4 * D + 30),
                              "scope": {"model": {"display_name": "Fable"}}}]}),
    )
    requests = (Req(-100, inp=1_000, cache_read=9 * MIL, out=10_000),
                Req(-50, FABLE, inp=500, cache_read=MIL, cache_write=500, out=2_000))
    return Scenario(accounts, "1", ((-H, "1", requests),))


def _off(scenario):
    return lambda: replace(scenario(), settings={"tokens.show": "false"})


SCENARIOS = {
    "fleet": fleet,
    "fleet-off": _off(fleet),
    "usable-first": usable_first,
    "worst": worst,
    "worst-aged": lambda: worst(age=240),
    "notes": small,
    # Every period starts inside a 5-day history; Ultra's 7d and Fable windows do not.
    "short-history": lambda: small(cleanup_days=5, max_created="2025-07-08T06:20:00Z",
                                   ultra_created="2026-03-07T07:30:00Z",
                                   team_created="2025-02-06T11:00:00Z", ultra_resets_in=D),
    # Ultra's reading is too old to act on: a "last read" head over dimmed bars and cells.
    "colour": lambda: small(ultra_age=40 * M),
    "billing-day": billing_day,
    "edges": edges,
    "anchors": anchors,
    "older": older,
    "wire": wire,
    "wire-off": _off(wire),
}


# -- Cases --------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One rendering: a view of a scenario in a state, and the golden it must match.

    ``columns`` None is piped output, rendered with ``COLUMNS`` set to
    ``piped_columns``; otherwise a terminal that wide. ``usable_first``
    orders a list as ``--usable-first`` does.
    """

    golden: str
    scenario: str
    view: str
    columns: int | None = None
    state: str = "complete"
    colour: bool = False
    piped_columns: int = 20
    usable_first: bool = False


# Cases that share a golden render the same bytes and must keep doing so. A
# terminal narrower than a view's widest plain row or header gets a golden of
# its own, so a change to how such lines wrap moves only those.
CASES = [
    # 'Opus 4.8' widens the fleet's label column: its bars need 102 columns, its plain rows 91.
    *(Case("fleet--list.txt", "fleet", "list", columns) for columns in (None, 101, 99, 98, 91)),
    Case("fleet--list--90.txt", "fleet", "list", 90),
    Case("fleet--list--80.txt", "fleet", "list", 80),
    Case("fleet--list--102.txt", "fleet", "list", 102),
    Case("fleet--list--140.txt", "fleet", "list", 140),
    Case("fleet--status.txt", "fleet", "status"),
    Case("fleet--status--140.txt", "fleet", "status", 140),
    # Narrower than the fleet's status rows, which need 88 columns.
    Case("fleet--status--84.txt", "fleet", "status", 84),
    Case("fleet--list.json", "fleet", "list-json"),
    Case("fleet--status.json", "fleet", "status-json"),
    Case("fleet--switch.txt", "fleet", "switch-2"),
    Case("fleet-off--list.txt", "fleet-off", "list"),
    Case("fleet-off--status.txt", "fleet-off", "status"),
    # Plain, slot 13's header with "· usable in" is 91 columns, as is slot 7's
    # without it, and slot 1's 102; with bars slot 1's is 107, wider than the
    # 102 the bars need, where it would fit without "· usable in" (87).
    *(
        Case(golden, "usable-first", view, columns, usable_first=True)
        for golden, view, columns in (
            ("usable-first--list.txt", "list", None),
            ("usable-first--list--91.txt", "list", 91),
            ("usable-first--list--90.txt", "list", 90),
            ("usable-first--list--102.txt", "list", 102),
            ("usable-first--list.json", "list-json", None),
        )
    ),
    # The widest usual block: its bars need 99 columns in list and 96 in status,
    # its plain rows 88 and 85, and each 9 more with an age suffix (worst-aged).
    *(
        case
        for name, (lbars, lplain, lfit, lnarrow), (sbars, splain, sfit, snarrow) in (
            ("worst", (99, 98, 88, 87), (96, 95, 85, 84)),
            ("worst-aged", (108, 107, 97, 96), (105, 104, 94, 93)),
        )
        for case in (
            Case(f"{name}--list--{lbars}.txt", name, "list", lbars),
            Case(f"{name}--list.txt", name, "list"),
            Case(f"{name}--list.txt", name, "list", lplain),
            Case(f"{name}--list.txt", name, "list", lfit),
            Case(f"{name}--list--{lnarrow}.txt", name, "list", lnarrow),
            Case(f"{name}--status--{sbars}.txt", name, "status", sbars),
            Case(f"{name}--status.txt", name, "status"),
            Case(f"{name}--status.txt", name, "status", splain),
            Case(f"{name}--status.txt", name, "status", sfit),
            Case(f"{name}--status--{snarrow}.txt", name, "status", snarrow),
        )
    ),
    # Narrower than the worst block's plain rows (88 and 85): 80, 60, and in
    # list 79 and 78, where its bars without token cells fit and no longer do.
    Case("worst--list--80.txt", "worst", "list", 80),
    Case("worst--list--79.txt", "worst", "list", 79),
    Case("worst--list--78.txt", "worst", "list", 78),
    Case("worst--list--60.txt", "worst", "list", 60),
    Case("worst--status--80.txt", "worst", "status", 80),
    Case("worst--status--60.txt", "worst", "status", 60),
    *(
        Case(f"notes-{state}--{golden}", "notes", view, state=state)
        for state in ("complete", "skipped", "failed", "reading", "cut-walk")
        for golden, view in (("list.txt", "list"), ("status.txt", "status"), ("list.json", "list-json"))
    ),
    Case("notes-skipped--status.json", "notes", "status-json", state="skipped"),
    Case("notes-failed--status.json", "notes", "status-json", state="failed"),
    Case("notes-reading--list--120.txt", "notes", "list", 120, state="reading"),
    Case("notes-long-lived--switch.txt", "notes", "switch-2", state="long-lived"),
    Case("short-history--list.txt", "short-history", "list"),
    Case("short-history--list.json", "short-history", "list-json"),
    Case("billing-day--list.txt", "billing-day", "list"),
    Case("billing-day--list.json", "billing-day", "list-json"),
    Case("edges--list.txt", "edges", "list"),
    Case("edges--list--140.txt", "edges", "list", 140),
    Case("anchors--list.txt", "anchors", "list"),
    Case("anchors--list.json", "anchors", "list-json"),
    # The older scenario piped, in colour, and at 140, where every line fits;
    # at 80 its bars fit but slot 4's header does not; at 72 its plain rows fit
    # but its bars do not; at 60 neither its rows nor slot 4's head alone fit.
    Case("older--list.txt", "older", "list"),
    Case("older--list--colour.txt", "older", "list", colour=True),
    Case("older--list--140.txt", "older", "list", 140, colour=True),
    Case("older--list--80.txt", "older", "list", 80, colour=True),
    Case("older--list--72.txt", "older", "list", 72),
    Case("older--list--60.txt", "older", "list", 60),
    # Its status at 80, where the bars fit, and at 60, narrower than its rows.
    Case("older--status.txt", "older", "status"),
    Case("older--status--80.txt", "older", "status", 80, colour=True),
    Case("older--status--60.txt", "older", "status", 60),
    Case("colour--list--100.txt", "colour", "list", 100, colour=True),
    Case("colour--list.txt", "colour", "list", colour=True),
    Case("colour--list.txt", "colour", "list", 88, colour=True),
    # In colour, narrower than the scenario's plain rows (88 columns).
    Case("colour--list--80.txt", "colour", "list", 80, colour=True),
    Case("colour--list--60.txt", "colour", "list", 60, colour=True),
    *(
        Case(f"{name}--{golden}", name, view, columns)
        for name in ("wire", "wire-off")
        for golden, view, columns in (
            ("list.txt", "list", None), ("list--140.txt", "list", 140), ("status.txt", "status", None),
            ("list.json", "list-json", None), ("status.json", "status-json", None),
            ("switch.txt", "switch-2", None),
        )
    ),
]

# Piped output reads no width, so each piped text case also renders at 10_000
# columns: a fit test that ran on piped output would move a golden at 20, where
# no row fits, or at 10_000, where every bar does.
CASES += [replace(case, piped_columns=10_000) for case in CASES
          if case.columns is None and case.golden.endswith(".txt")]

# The scenarios whose JSON goldens hold the whole payload; the others hold _projection.
_FULL_PAYLOADS = ("fleet", "usable-first", "wire", "wire-off")


# -- The home, the clocks and the view ----------------------------------------


class _FrozenDatetime(datetime):
    """``datetime`` whose ``now`` is NOW; parsing and conversion stay real."""

    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(NOW, tz)


@pytest.fixture
def frozen(monkeypatch):
    """Stop every clock the views read at NOW and set the time zone to ZONE.

    The render console, the colour and the running instances are pinned too.
    ``time.monotonic`` stays real: only lock waits and read budgets use it.
    """
    zone = pytest.MonkeyPatch()
    try:
        zone.setenv("TZ", ZONE)
        time.tzset()
        monkeypatch.setattr(time, "time", lambda: NOW)
        # Logging stamps records with time_ns from Python 3.13 on.
        monkeypatch.setattr(time, "time_ns", lambda: int(NOW) * 10**9)
        monkeypatch.setattr(oauth, "datetime", _FrozenDatetime)
        monkeypatch.setattr(tokens, "_LEDGERS", {})
        # The render Console is cached per process; truecolor also fixes the palette.
        monkeypatch.setattr(list_view, "_console", None)
        monkeypatch.setattr(list_view, "_COLOR_SYSTEM", "truecolor")
        monkeypatch.setattr(printer, "_colors_enabled", False)
        monkeypatch.setattr(switcher, "get_running_instances", lambda: ([], []))
        yield
    finally:
        # Undo the variable before tzset reads it again.
        zone.undo()
        time.tzset()


def _project(home: Path) -> Path:
    return home / ".claude" / "projects" / "-home-u-work"


def _config(acct: Acct) -> dict:
    return {"oauthAccount": {"emailAddress": acct.email, "accountUuid": f"uuid-{acct.slot}",
                             "organizationUuid": acct.org_uuid}}


def _slot_record(acct: Acct) -> dict:
    record = {"email": acct.email, "uuid": f"uuid-{acct.slot}", "organizationUuid": acct.org_uuid,
              "organizationName": acct.org_name, "added": iso(NOW - 30 * D)}
    if acct.alias:
        record["alias"] = acct.alias
    if acct.disabled:
        record["disabled"] = True
    return record


def _line(record: dict) -> str:
    # Compact, as Claude Code 2.1.287 writes it: the ledger finds prompts by '"type":"user"'.
    return json.dumps(record, separators=(",", ":")) + "\n"


def _reply(ts: float, msg_id: str, req: Req) -> dict:
    return {"type": "assistant", "timestamp": iso(ts), "message": {
        "id": msg_id, "model": req.model, "content": [],
        "usage": {"input_tokens": req.inp, "cache_read_input_tokens": req.cache_read,
                  "cache_creation_input_tokens": req.cache_write, "output_tokens": req.out}}}


def _prompt(ts: float) -> dict:
    return {"type": "user", "timestamp": iso(ts), "cwd": "/home/u/work",
            "message": {"role": "user", "content": "hello"}}


def _write_requests(path: Path, tag: str, requests: tuple[Req, ...]) -> None:
    """Write each request as a prompt at its time and a reply a second later.

    The file's mtime is the last request's time + 2 s, so no record is newer
    than its file and every pending time is a frozen one.
    """
    lines = []
    for j, req in enumerate(requests):
        lines.append(_line(_prompt(NOW + req.at)))
        lines.append(_line(_reply(NOW + req.at + 1, f"{tag}-{j}", req)))
    path.write_text("".join(lines), encoding="utf-8")
    mtime = NOW + max(req.at for req in requests) + 2
    os.utime(path, (mtime, mtime))


def _hold_credentials(sw, sc: Scenario, monkeypatch) -> None:
    """The live login and every slot's stored login and config, in memory."""
    creds = {a.slot: a.creds if a.creds is not None else oauth_creds(a.slot, a.login_in)
             for a in sc.accounts}
    configs = {a.slot: json.dumps(_config(a)) for a in sc.accounts}
    live = {"creds": creds[sc.active]}

    def write_live(credentials):
        live["creds"] = credentials
        # The line after a switch names the store written: the file store on every platform.
        sw._last_active_credentials_backend = "file"

    def write_backup(account_num, email, credentials):
        creds[str(account_num)] = credentials

    def write_config(account_num, email, config):
        configs[str(account_num)] = config

    monkeypatch.setattr(sw, "_read_active_credentials", lambda: ActiveCredentials(live["creds"], False))
    monkeypatch.setattr(sw, "_read_credentials", lambda: live["creds"])
    monkeypatch.setattr(sw, "_write_credentials", write_live)
    monkeypatch.setattr(sw, "_read_account_credentials",
                        lambda account_num, email, **_kw: creds.get(str(account_num), ""))
    monkeypatch.setattr(sw, "_read_account_credentials_ex",
                        lambda account_num, email, **_kw: (creds.get(str(account_num), ""), False))
    monkeypatch.setattr(sw, "_write_account_credentials", write_backup)
    monkeypatch.setattr(sw, "_read_account_config",
                        lambda account_num, email: configs.get(str(account_num), ""))
    monkeypatch.setattr(sw, "_write_account_config", write_config)


def build(
    home: Path, sc: Scenario, monkeypatch, *, prescan: bool = True, long_lived: bool = False
) -> switcher.ClaudeAccountSwitcher:
    """Write the scenario into the temporary home and build the switcher over it.

    With ``prescan`` the ledger reads every transcript first, so the view's
    own refresh is throttled and reads nothing. With ``long_lived`` the
    switcher is built as the menu bar's is, with no read budget origin.
    """
    active = next(a for a in sc.accounts if a.slot == sc.active)
    (home / ".claude.json").write_text(json.dumps(_config(active)), encoding="utf-8")
    if sc.cleanup_days is not None:
        (home / ".claude" / "settings.json").write_text(
            json.dumps({"cleanupPeriodDays": sc.cleanup_days}), encoding="utf-8"
        )

    # As cli.main builds one for a one-shot command, or for the menu bar.
    if long_lived:
        sw = switcher.ClaudeAccountSwitcher()
    else:
        sw = switcher.ClaudeAccountSwitcher(token_budget_from=time.monotonic())
    sw._setup_directories()
    sw._write_json(sw.sequence_file, {
        "activeAccountNumber": int(sc.active),
        "lastUpdated": iso(NOW - D),
        "sequence": [int(a.slot) for a in sc.accounts],
        "accounts": {a.slot: _slot_record(a) for a in sc.accounts},
    })
    # Bound to time.time as a default argument, which patching time.time does not reach.
    sw._usage_store.clock = lambda: NOW
    # The figures are off by default; a scenario that hides them sets tokens.show false.
    for key, value in {"tokens.show": "true", **sc.settings}.items():
        set_setting(sw.backup_dir, key, value)

    # Fresh records, so the plan store fetches none of them.
    plans = sw.backup_dir / "cache" / "subscription_plans.json"
    plans.parent.mkdir(parents=True, exist_ok=True)
    plans.write_text(json.dumps({
        identity_key(a.email, a.org_uuid): {"plan": a.plan, "fetchedAt": NOW - 600}
        for a in sc.accounts if a.plan is not None
    }), encoding="utf-8")

    _hold_credentials(sw, sc, monkeypatch)

    # The one input every view takes usage from.
    entries = {a.slot: a.entry for a in sc.accounts if a.entry is not None}
    if entries:
        monkeypatch.setattr(
            sw, "_collect_usage_entries",
            lambda info, fetch=None, *, scheduled=False: {
                str(i[0]): entries.get(str(i[0]), UsageEntry()) for i in info
            },
        )
    if sc.instances:
        session = ClaudeSession(pid=4242, session_id="golden", cwd="/home/u/work",
                                started_at=int((NOW - H) * 1000), kind="interactive", entrypoint="cli")
        monkeypatch.setattr(switcher, "get_running_instances", lambda: ([session], []))

    project = _project(home)
    project.mkdir(parents=True)
    for n, (_start, _slot, requests) in enumerate(sc.intervals):
        if requests:
            _write_requests(project / f"s{n:02d}.jsonl", f"m{n:02d}", requests)
    # Stamped in local time, as logging_config stamps it.
    with open(sw.backup_dir / "claude-swap.log", "a", encoding="utf-8") as log:
        for (_, before, _), (start, slot, _) in zip(sc.intervals, sc.intervals[1:]):
            stamp = datetime.fromtimestamp(NOW + start)
            log.write(f"{stamp:%Y-%m-%d %H:%M:%S},000 - INFO - Switched from account {before} to {slot}\n")

    ledger = tokens.ledger_for(sw.backup_dir)
    # Bound to time.time as a default argument too.
    ledger.clock = lambda: NOW
    if prescan:
        ledger.refresh(sw.token_roster(), force=True)
    return sw


class _NoRead:
    """A refresh that has finished without reading anything.

    The view then shows the ledger as the state left it. A real refresh
    would read the unread files, because a ledger with files pending is not
    throttled.
    """

    def __init__(self, ledger):
        self.ledger = ledger
        self.deadline = time.monotonic()
        self.failed = False

    def wait(self, timeout):
        return True

    def cancel(self):
        return None


def _complete(sw, monkeypatch, home):
    """The prescan read every transcript."""


def _skipped(sw, monkeypatch, home):
    """The view's refresh misses its deadline, so the view drops the figures."""
    late = MagicMock()
    late.deadline = time.monotonic()
    late.wait.return_value = False
    monkeypatch.setattr(tokens, "start_refresh", lambda *_a, **_kw: late)


def _failed(sw, monkeypatch, home):
    """The sums raise, which ``_token_counts`` swallows."""
    def fail(*_a, **_kw):
        raise RuntimeError("golden failure")

    monkeypatch.setattr(tokens.Ledger, "span_totals", fail)


def _reading(sw, monkeypatch, home):
    """A transcript left unread by a refresh whose deadline had passed."""
    _write_requests(_project(home) / "late.jsonl", "late", (Req(-2 * D, inp=9_000, out=900),))
    ledger = tokens.ledger_for(sw.backup_dir)
    with monkeypatch.context() as patched:
        patched.setattr(tokens, "MIN_SCAN_S", 0.0)
        # The walk lists fewer than 500 entries, so it is not cut; the read
        # stops before the file's first piece.
        ledger.refresh(sw.token_roster(), deadline=time.monotonic() - 10, force=True)
    monkeypatch.setattr(tokens, "start_refresh", lambda shared, *_a, **_kw: _NoRead(shared))


def _cut_walk(sw, monkeypatch, home):
    """A walk cut at its 500th entry, with new requests only in the files it never lists."""
    project = _project(home)
    line = _line(_reply(NOW - 100, "c000", Req(-100, inp=1)))
    assert 600 * (len(line) + 8) < 1_000_000
    for i in range(600):
        path = project / f"c{i:03d}.jsonl"
        path.write_text(_line(_reply(NOW - 100, f"c{i:03d}", Req(-100, inp=1))), encoding="utf-8")
        os.utime(path, (NOW - 99, NOW - 99))
    ledger = tokens.ledger_for(sw.backup_dir)
    roster = sw.token_roster()
    ledger.refresh(roster, force=True)
    with os.scandir(project) as entries:
        unlisted = [entry.name for entry in entries][-50:]
    for name in unlisted:
        with open(project / name, "a", encoding="utf-8") as fh:
            fh.write(_line(_reply(NOW - 1, f"{Path(name).stem}-late", Req(-1, inp=1_000))))
        os.utime(project / name, (NOW - 1, NOW - 1))
    with monkeypatch.context() as patched:
        for constant in ("MIN_SCAN_S", "SAVE_RESERVE_S", "SAVE_RESERVE_PER_REQUEST_S"):
            patched.setattr(tokens, constant, 0.0)
        # A clock that ticks a second per read is past the deadline at the walk's first check.
        ticks = itertools.count()
        patched.setattr(tokens.time, "monotonic", lambda: float(next(ticks)))
        ledger.refresh(roster, deadline=tokens.time.monotonic(), force=True)
    monkeypatch.setattr(tokens, "start_refresh", lambda shared, *_a, **_kw: _NoRead(shared))


def _long_lived(sw, monkeypatch, home):
    """The menu bar's switcher, which ``build`` makes with no read budget origin."""


STATES = {
    "complete": _complete,
    "skipped": _skipped,
    "failed": _failed,
    "reading": _reading,
    "cut-walk": _cut_walk,
    "long-lived": _long_lived,
}


def _usage_endpoint(sc: Scenario):
    """An ``urlopen`` that answers each account's usage request with its ``api`` dict.

    The account is told by the request's bearer token.
    """
    answers = {f"Bearer golden-access-{a.slot}": a.api for a in sc.accounts if a.api is not None}

    def urlopen(req, *_a, **_kw):
        response = MagicMock()
        response.read.return_value = json.dumps(answers[req.get_header("Authorization")]).encode()
        response.headers = {}
        response.__enter__ = lambda self: self
        response.__exit__ = MagicMock(return_value=False)
        return response

    return urlopen


def _projection(payload: dict) -> dict:
    """The token part of a payload: its keys, ``tokenScan`` and each row's ``tokens``."""
    rows = payload["accounts"] if "accounts" in payload else [payload["active"]]
    return {
        "keys": list(payload),
        "tokenScan": payload.get("tokenScan", "(absent)"),
        "rows": [{"number": row.get("number"), "tokens": row.get("tokens", "(absent)")} for row in rows],
    }


def render(case: Case, home: Path, monkeypatch, capsys) -> str:
    """The case's view, encoded as its golden holds it (module docstring)."""
    sc = SCENARIOS[case.scenario]()
    collector = case.scenario in ("wire", "wire-off")
    sw = build(
        home, sc, monkeypatch,
        prescan=not collector and sc.settings.get("tokens.show") != "false",
        long_lived=case.state == "long-lived",
    )
    if collector:
        monkeypatch.setattr(oauth.urllib.request, "urlopen", _usage_endpoint(sc))
        # The read budget counts from an hour ahead, so the cold read always
        # finishes however busy the machine: no golden depends on a time budget.
        sw._token_budget_from = time.monotonic() + 3600
    STATES[case.state](sw, monkeypatch, home)
    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: case.columns is not None)
    # shutil.get_terminal_size reads COLUMNS first.
    monkeypatch.setenv("COLUMNS", str(case.columns or case.piped_columns))
    monkeypatch.setattr(printer, "_colors_enabled", case.colour)
    capsys.readouterr()
    if case.view == "list":
        sw.list_accounts(usable_first=case.usable_first)
    elif case.view == "status":
        sw.status()
    elif case.view.endswith("-json"):
        if case.view == "list-json":
            payload = sw.list_accounts(json_output=True, usable_first=case.usable_first)
        else:
            payload = sw.status(json_output=True)
        if case.scenario not in _FULL_PAYLOADS:
            payload = _projection(payload)
        # As cli.main prints it.
        print(json.dumps(payload, indent=2))
        return capsys.readouterr().out
    else:
        sw.switch_to(case.view.removeprefix("switch-"))
    out = capsys.readouterr().out
    assert out.endswith("\n")
    return "".join(line.replace("\x1b", "\\x1b") + "|\n" for line in out[:-1].split("\n"))


# -- Goldens ------------------------------------------------------------------


# The case of this run that matched or wrote each golden: a later case that differs fails.
_SEEN: dict[str, Case] = {}


def _check_golden(case: Case, actual: str, update: bool) -> None:
    """Pass if ``actual`` is ``case``'s golden, else fail.

    With ``update`` a golden that differs, or is missing, is written first.
    Cases that share a golden must render the same bytes, so a case that
    differs from the golden another case of this run matched or wrote fails
    and writes nothing.
    """
    path = GOLDENS / case.golden
    expected = path.read_text(encoding="utf-8") if path.exists() else None
    if actual == expected:
        _SEEN[case.golden] = case
        return
    if update:
        if case.golden in _SEEN:
            pytest.fail(
                f"{case} renders other bytes than {_SEEN[case.golden]}, which this run matched or wrote;"
                " one of them needs a golden of its own",
                pytrace=False,
            )
        GOLDENS.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        _SEEN[case.golden] = case
        pytest.fail(f"{case.golden} written", pytrace=False)
    diff = "".join(difflib.unified_diff(
        (expected or "").splitlines(keepends=True), actual.splitlines(keepends=True),
        f"tests/goldens/display/{case.golden}", "rendered",
    ))
    pytest.fail(
        f"{case.golden} renders differently:\n{diff}\n"
        "CSWAP_GOLDENS_UPDATE=1 with -n 0 rewrites it (module docstring).",
        pytrace=False,
    )


def _case_id(case: Case) -> str:
    return f"{case.golden}@{case.columns or f'piped{case.piped_columns}'}"


@pytest.mark.parametrize("case", CASES, ids=_case_id)
def test_the_view_renders_its_golden(case, temp_home, frozen, monkeypatch, capsys):
    update = os.environ.get("CSWAP_GOLDENS_UPDATE") == "1"
    if update and os.environ.get("PYTEST_XDIST_WORKER"):
        # One process sees every case of a golden, so it can tell when two of them differ.
        pytest.fail("CSWAP_GOLDENS_UPDATE runs with -n 0", pytrace=False)
    _check_golden(case, render(case, temp_home, monkeypatch, capsys), update)


@pytest.mark.parametrize("case", [case for case in CASES if case.scenario == "wire"], ids=_case_id)
def test_a_wire_golden_holds_however_slowly_the_cold_read_runs(
    case, temp_home, frozen, monkeypatch, capsys
):
    """The cold read finishes on a clock that ticks a second per read.

    ``render`` counts the read budget from an hour ahead; counted from the
    switcher's start, it would stop the read within a few ticks and the
    figures would be lower bounds.
    """
    ticks = itertools.count()
    monkeypatch.setattr(time, "monotonic", lambda: float(next(ticks)))
    _check_golden(case, render(case, temp_home, monkeypatch, capsys), update=False)


def test_every_golden_belongs_to_a_case():
    assert {path.name for path in GOLDENS.iterdir()} == {case.golden for case in CASES}


def _rows_and_scan(payload: dict) -> tuple[list, dict]:
    """Each row's ``tokens`` and the ``tokenScan`` of a JSON golden, whole or projected."""
    if "rows" in payload:
        return [row["tokens"] for row in payload["rows"]], payload["tokenScan"]
    rows = payload["accounts"] if "accounts" in payload else [payload["active"] or {}]
    return [row.get("tokens") for row in rows], payload.get("tokenScan")


def test_each_previous_period_ends_where_its_period_begins():
    """In every JSON golden, a row with a period carries the one before it,
    which ends where the period starts and is incomplete where it starts
    before the history."""
    with_figures = set()
    for path in sorted(GOLDENS.glob("*.json")):
        rows, scan = _rows_and_scan(json.loads(path.read_text(encoding="utf-8")))
        for figures in rows:
            if not isinstance(figures, dict) or "period" not in figures:
                continue
            previous = figures["previousPeriod"]
            assert previous["start"] < previous["end"] == figures["period"]["start"], path.name
            if scan["historyFrom"] is None or previous["start"] < scan["historyFrom"]:
                assert previous["complete"] is False, path.name
            with_figures.add(path.name)
    # A skipped or failed count, or the figures turned off, leaves a golden without them.
    bare = {"notes-skipped--list.json", "notes-skipped--status.json", "notes-failed--list.json",
            "notes-failed--status.json", "wire-off--list.json", "wire-off--status.json"}
    assert with_figures == {path.name for path in GOLDENS.glob("*.json")} - bare


def _ts(iso_time: str) -> float:
    return datetime.fromisoformat(iso_time.replace("Z", "+00:00")).timestamp()


def test_older_previous_periods_against_the_history_start(temp_home, frozen, monkeypatch, capsys):
    """Slot 7's first period began Dec 5, so its previous period is the month
    before it by the same anniversary; slots 5 and 6 sit on either side of
    the 90 % the views need."""
    sw = build(temp_home, older(), monkeypatch)
    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: False)
    payload = sw.list_accounts(json_output=True)
    history = _ts(payload["tokenScan"]["historyFrom"])
    rows = {row["number"]: row["tokens"] for row in payload["accounts"]}

    def covered(slot):
        """Seconds of the slot's previous period at or after the history start, and its length."""
        previous = rows[slot]["previousPeriod"]
        start, end = _ts(previous["start"]), _ts(previous["end"])
        return end - max(start, history), end - start

    young = rows[7]["previousPeriod"]
    assert (young["start"], young["end"]) == ("2026-11-05T10:00:00Z", "2026-12-05T10:00:00Z")
    assert young["end"] == rows[7]["period"]["start"] and young["complete"] is False
    assert covered(7) == (650 * H, 720 * H)  # 90.28 %
    assert covered(5) == (648 * H, 720 * H)  # exactly 90 %
    assert covered(6) == (647 * H, 720 * H)  # 89.86 %
    assert rows[6]["previousPeriod"]["complete"] is False
    capsys.readouterr()
    sw.list_accounts()
    headers = {line.split(":")[0].strip(): line for line in capsys.readouterr().out.splitlines()
               if line[:5].strip().rstrip(":").isdigit()}
    assert headers["7"].endswith(" · previous: ↑≥56.0M ↓≥274.0k")
    assert headers["5"].endswith(" · previous: ↑≥61.0M ↓≥250.0k")
    assert "previous:" not in headers["6"]


def _view_lines(sw, view: str, columns: int, monkeypatch, capsys) -> list[str]:
    """The lines ``view`` prints on a terminal ``columns`` wide."""
    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: True)
    monkeypatch.setenv("COLUMNS", str(columns))
    capsys.readouterr()
    if view == "list":
        sw.list_accounts()
    else:
        sw.status()
    return capsys.readouterr().out.splitlines()


def _header_at(lines: list[str], slot: str) -> int:
    """The index of ``slot``'s header in a list's lines, plain or with bars."""
    return next(i for i, line in enumerate(lines) if line[:5].strip().rstrip(":") == slot)


def test_previous_stays_on_a_header_line_exactly_as_wide_as_the_terminal(
    temp_home, frozen, monkeypatch, capsys
):
    """A header line as wide as the terminal keeps ``previous:``.

    One column narrower the figure takes a line of its own: with bars, in the
    plain layout and under ``Status:``, above the account count.
    """
    sw = build(temp_home, older(), monkeypatch)
    # The older scenario draws bars from 79 columns up and the plain layout below.
    for view, slot, columns, head, figures in (
        ("list", "7", 81, "  7  ", "↑≥56.0M ↓≥274.0k"),
        ("list", "2", 82, "  2  ", "↑23.0M ↓170.0k"),
        ("list", "7", 78, "  7: ", "↑≥56.0M ↓≥274.0k"),
        ("status", "1", 88, "Status: ", "↑≥2.3G ↓≥17.0M"),
    ):
        indent = " " * (5 if view == "list" else 2)
        lines = _view_lines(sw, view, columns, monkeypatch, capsys)
        at = _header_at(lines, slot) if view == "list" else 0
        assert lines[at].startswith(head) and lines[at].endswith(f" · previous: {figures}")
        assert list_view.visible_width(lines[at]) == columns
        lines = _view_lines(sw, view, columns - 1, monkeypatch, capsys)
        assert lines[at].startswith(head) and "previous:" not in lines[at]
        assert lines[at + 1] == f"{indent}previous: {figures}"
        if view == "status":
            assert lines[at + 2] == "  Total managed accounts: 7"


def test_a_header_too_wide_on_its_own_wraps_and_previous_takes_the_next_line(
    temp_home, frozen, monkeypatch, capsys
):
    """A header too wide on its own keeps today's line, with ``previous:`` under it.

    Slot 4's header with bars is 97 columns without the figure; the terminal is 80.
    """
    # A 40-day history holds slot 4's previous period, so its figure shows.
    sw = build(temp_home, replace(older(), cleanup_days=40), monkeypatch)
    lines = _view_lines(sw, "list", 80, monkeypatch, capsys)
    at = _header_at(lines, "4")
    assert lines[at].startswith("  4  platform  ") and list_view.visible_width(lines[at]) == 97
    assert "previous:" not in lines[at] and lines[at + 1] == "     previous: ↑88.0M ↓400.0k"


def _goldens_in(tmp_path: Path, monkeypatch, *names: str) -> None:
    """Point the module at copies of ``names`` in ``tmp_path``, so nothing under tests/ is written."""
    for name in names:
        (tmp_path / name).write_bytes((GOLDENS / name).read_bytes())
    monkeypatch.setitem(globals(), "GOLDENS", tmp_path)
    monkeypatch.setitem(globals(), "_SEEN", {})


def _case(golden: str) -> Case:
    return next(case for case in CASES if case.golden == golden)


def test_an_update_rewrites_each_golden_the_run_renders_differently(tmp_path, monkeypatch):
    """Its case fails, so the run lists what it wrote; a golden that matches stays as it is."""
    _goldens_in(tmp_path, monkeypatch, "edges--list.txt", "older--list.txt")
    edges = _case("edges--list.txt")
    edges_text = (tmp_path / "edges--list.txt").read_text(encoding="utf-8")
    older_text = (tmp_path / "older--list.txt").read_text(encoding="utf-8")

    # Without an update the case fails with its diff and the golden stays.
    with pytest.raises(pytest.fail.Exception, match=r"(?s)edges--list\.txt renders differently.*\+moved\|"):
        _check_golden(edges, "moved|\n", update=False)
    assert (tmp_path / "edges--list.txt").read_text(encoding="utf-8") == edges_text

    _check_golden(_case("older--list.txt"), older_text, update=True)
    with pytest.raises(pytest.fail.Exception, match=r"^edges--list\.txt written$"):
        _check_golden(edges, "moved|\n", update=True)
    # A new case's golden is written the same way.
    with pytest.raises(pytest.fail.Exception, match=r"^edges--list--140\.txt written$"):
        _check_golden(_case("edges--list--140.txt"), "new|\n", update=True)

    assert (tmp_path / "older--list.txt").read_text(encoding="utf-8") == older_text
    assert (tmp_path / "edges--list.txt").read_text(encoding="utf-8") == "moved|\n"
    assert (tmp_path / "edges--list--140.txt").read_text(encoding="utf-8") == "new|\n"


def test_an_update_creates_the_goldens_directory(tmp_path, monkeypatch):
    """An update creates a missing goldens directory, so deleting it records every golden afresh."""
    _goldens_in(tmp_path / "display", monkeypatch)
    with pytest.raises(pytest.fail.Exception, match=r"^edges--list\.txt written$"):
        _check_golden(_case("edges--list.txt"), "new|\n", update=True)
    assert (tmp_path / "display" / "edges--list.txt").read_text(encoding="utf-8") == "new|\n"


def test_an_update_keeps_a_golden_another_case_of_the_run_rendered_otherwise(tmp_path, monkeypatch):
    """Cases that share a golden render the same bytes, so the later case fails and writes nothing."""
    _goldens_in(tmp_path, monkeypatch, "edges--list.txt", "older--list.txt")
    edges, older = _case("edges--list.txt"), _case("older--list.txt")
    older_text = (tmp_path / "older--list.txt").read_text(encoding="utf-8")

    _check_golden(older, older_text, update=True)
    with pytest.raises(pytest.fail.Exception, match="renders other bytes"):
        _check_golden(replace(older, columns=90), "other|\n", update=True)
    with pytest.raises(pytest.fail.Exception, match="written"):
        _check_golden(edges, "moved|\n", update=True)
    with pytest.raises(pytest.fail.Exception, match="renders other bytes"):
        _check_golden(replace(edges, columns=90), "other|\n", update=True)

    assert (tmp_path / "older--list.txt").read_text(encoding="utf-8") == older_text
    assert (tmp_path / "edges--list.txt").read_text(encoding="utf-8") == "moved|\n"


@pytest.mark.parametrize(
    ("value", "worker", "outcome"),
    [
        pytest.param(None, None, "renders differently", id="unset"),
        pytest.param("0", None, "renders differently", id="zero"),
        pytest.param("1", None, "written", id="update"),
        pytest.param("1", "gw0", "runs with -n 0", id="update-under-xdist"),
    ],
)
def test_only_an_update_in_one_process_rewrites_a_stale_golden(
    value, worker, outcome, tmp_path, temp_home, frozen, monkeypatch, capsys
):
    """A case whose golden is stale fails; ``CSWAP_GOLDENS_UPDATE=1`` without xdist rewrites it first."""
    case = _case("wire-off--list.txt")
    _goldens_in(tmp_path, monkeypatch, case.golden)
    golden = tmp_path / case.golden
    committed = golden.read_text(encoding="utf-8")
    golden.write_text("stale|\n", encoding="utf-8")
    for name, setting in (("CSWAP_GOLDENS_UPDATE", value), ("PYTEST_XDIST_WORKER", worker)):
        if setting is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, setting)

    with pytest.raises(pytest.fail.Exception, match=outcome):
        test_the_view_renders_its_golden(case, temp_home, frozen, monkeypatch, capsys)
    assert golden.read_text(encoding="utf-8") == (committed if outcome == "written" else "stale|\n")
