"""Made-up accounts and their history, written into the temporary home.

``build`` writes a scenario's accounts, switch log and transcripts there
and returns the switcher over it; ``frozen`` stops the clocks at ``NOW``
in ``ZONE``. ``tests/test_graph_goldens.py`` runs ``cswap tokens`` over
these scenarios, ``fleet`` among them.
"""

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pytest

from claude_swap import list_view, oauth, printer, switcher, tokens
from claude_swap.credentials import ActiveCredentials
from claude_swap.json_output import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED
from claude_swap.process_detection import ClaudeSession
from claude_swap.settings import set_setting
from claude_swap.subscription import identity_key
from claude_swap.usage_store import UsageEntry, with_sentinel

# A whole minute, so log stamps parse back exactly; no DST change falls
# inside any period the views render.
NOW = datetime(2026, 12, 10, 8, 40, tzinfo=timezone.utc).timestamp()
# Europe/Paris as a POSIX rule, so no tz database is needed: UTC+1 in December.
ZONE = "CET-1CEST,M3.5.0,M10.5.0/3"
M, H, D = 60, 3600, 86400
MIL = 1_000_000
# A weekly window's time left in most readings: the six-character countdown "5d 12h".
WEEK = 5 * D + 12 * H
FABLE = "claude-fable-5-1"
OPUS_48 = "claude-opus-4-8"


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


# -- The home and the clocks --------------------------------------------------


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

    With ``prescan`` the ledger reads every transcript first, so the
    command's own read finds nothing new. With ``long_lived`` the switcher
    is built as the menu bar's is, with no read budget origin.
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
    for key, value in sc.settings.items():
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
