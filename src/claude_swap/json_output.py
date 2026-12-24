"""Serialization helpers for ``--json`` structured output.

Centralizes the schema-v1 shapes so ``--list``/``--status``/``--switch`` agree on
field names (camelCase, matching the export envelope in transfer.py) and on how the
internal usage dict is projected to JSON. Callers build payloads here; the CLI does
the single ``json.dumps`` (see cli.py).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

from claude_swap import oauth, pace, subscription
from claude_swap.models import AccountPolicy
from claude_swap.poll_policy import parse_reset_ts

# Bump only on a breaking change to any payload shape. Scripts key off this.
SCHEMA_VERSION = 1

# Sentinel entries that ``_collect_usage`` / ``_fetch_active_usage`` yield in place
# of a usage dict. Kept here (the serialization hub) so the human renderer and the
# JSON projection agree instead of scattering raw strings.
USAGE_NO_CREDENTIALS = "no credentials"
USAGE_TOKEN_EXPIRED = "token expired"
# API-key (``/login`` managed key) accounts have no subscription quota; usage is
# reported as this sentinel instead of being fetched from the OAuth usage API.
USAGE_API_KEY = "api key"
# The active account's macOS Keychain was unreadable (locked / denied / timeout)
# with no plaintext fallback — distinct from a genuinely empty slot, so the user
# isn't misled into an unnecessary re-login.
USAGE_KEYCHAIN_UNAVAILABLE = "keychain unavailable"
# The stored refresh-token lineage is dead (repeated ``invalid_grant``). The
# account is quarantined from fetching until a re-login (``cswap login`` / ``add``)
# replaces the credential; distinct from "token expired" (which Claude Code can
# refresh on its own) because only the user can fix it.
USAGE_RELOGIN_REQUIRED = "re-login needed"
# The profile oracle proved the live credential belongs to a DIFFERENT account
# than the slot's identity (foreign credential under a stale config — partial
# cross-machine sync or a mid-``/login`` poll). Its quota is not this slot's, so
# recording it would poison history and autoswitch decisions; distinct from
# "token expired" because holding is wrong here — a switch repairs the drift
# (stash the foreign credential, restore the slot's backup), so autoswitch
# should treat the active as unknown-headroom and fail over.
USAGE_FOREIGN_CREDENTIAL = "foreign credential"


def _window_to_json(entry: dict) -> dict:
    """Project a 5h/7d usage window to JSON, preserving raw ``resetsAt``.

    ``countdown``/``clock`` are recomputed from ``resets_at`` at serialization
    time (the store may serve a measurement hours after its fetch); entries
    without ``resets_at`` fall back to the fetch-time strings.
    """
    out: dict = {"pct": entry["pct"]}
    if "resets_at" in entry:
        out["resetsAt"] = entry["resets_at"]
    cell = oauth.fresh_reset_strings(entry)
    if cell:
        out["countdown"], out["clock"] = cell
    return out


def _pace_fields(entry: dict, fetched_at: float | None) -> dict:
    """Weekly-window pace fields (issue #125): additive, JSON-only.

    Emitted only when pace is computable and not suppressed (see
    ``claude_swap.pace.compute_pace``). ``projectedExhaustionAt`` is a linear
    ETA — wide error bars against real, bursty usage — so it's kept out of
    every human-facing surface and only ever appears here.
    """
    if fetched_at is None:
        return {}
    result = pace.compute_pace(entry, fetched_at=fetched_at)
    if result is None:
        return {}
    out: dict = {
        "expectedPct": round(result.expected_pct, 1),
        "aheadOfPace": result.ahead,
    }
    eta = pace.projected_exhaustion_ts(result, fetched_at=fetched_at)
    if eta is not None:
        out["projectedExhaustionAt"] = (
            datetime.fromtimestamp(eta, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
    will_last = pace.will_last_to_reset(result)
    if will_last is not None:
        out["willLastToReset"] = will_last
    return out


def _weekly_window_to_json(entry: dict, fetched_at: float | None) -> dict:
    """A 7d/scoped window's JSON projection, with pace fields layered in."""
    out = _window_to_json(entry)
    out.update(_pace_fields(entry, fetched_at))
    return out


def _scoped_window_to_json(entry: dict, fetched_at: float | None) -> dict:
    """Project a per-model scoped weekly window, carrying its model name.

    ``probeAfter`` marks a row the header probe read as spent and keeps
    until then instead of asking again (``oauth._add_scoped_limits``). It
    survives export so a machine importing the reading keeps it too.
    """
    out = _weekly_window_to_json(entry, fetched_at)
    out["name"] = entry["name"]
    if "probe_after" in entry:
        out["probeAfter"] = entry["probe_after"]
    return out


def usage_to_json(usage: dict, fetched_at: float | None = None) -> dict:
    """Convert the internal usage dict to its camelCase JSON projection.

    Sub-keys are emitted only when present in the source (the API does not always
    return every window or pay-as-you-go spend). ``fetched_at`` is the
    measurement's fetch time; passing it adds pace fields to the weekly
    windows (``seven_day``, ``scoped``) only — never ``five_hour`` (issue #125).
    """
    out: dict = {}
    if "five_hour" in usage:
        out["fiveHour"] = _window_to_json(usage["five_hour"])
    if "seven_day" in usage:
        out["sevenDay"] = _weekly_window_to_json(usage["seven_day"], fetched_at)
    if "spend" in usage:
        spend = usage["spend"]
        spend_out: dict = {
            "used": spend["used"],
            "limit": spend["limit"],
            "pct": spend["pct"],
            "currency": spend["currency"],
        }
        if "resets_at" in spend:
            spend_out["resetsAt"] = spend["resets_at"]
        cell = oauth.fresh_reset_strings(spend)
        if cell:
            spend_out["countdown"], spend_out["clock"] = cell
        out["spend"] = spend_out
    if "scoped" in usage:
        out["scoped"] = [_scoped_window_to_json(w, fetched_at) for w in usage["scoped"]]
    # A setup-token header-probe reading: its completeness and any refusal
    # decide whether it may gate auto-switching, so both survive export.
    if usage.get("source") == oauth.USAGE_SOURCE_HEADERS:
        out["source"] = oauth.USAGE_SOURCE_HEADERS
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        out["rejected"] = {
            "retryAfterS": rejected.get("retry_after_s"),
            "resetsAt": rejected.get("resets_at"),
        }
    return out


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _window_from_json(window: object, label: str, nullable: bool = False) -> dict:
    """One JSON window back to the internal shape, fetch-time strings rebuilt.

    ``nullable`` admits ``"pct": null``, which :func:`usage_to_json` emits for
    a 5h/7d window the API reported without a utilization figure.
    """
    if not isinstance(window, dict):
        raise ValueError(f"{label} must be an object")
    pct = window.get("pct")
    if nullable and "pct" in window and pct is None:
        pct_value = None
    elif _is_number(pct) and pct >= 0:
        pct_value = float(pct)
    else:
        raise ValueError(
            f"{label}.pct must be a non-negative number{' or null' if nullable else ''}"
        )
    out: dict = {"pct": pct_value}
    resets_at = window.get("resetsAt")
    if resets_at is not None:
        if not isinstance(resets_at, str):
            raise ValueError(f"{label}.resetsAt must be an ISO-8601 string")
        try:
            out["countdown"], out["clock"] = oauth.format_reset(resets_at)
        except (ValueError, TypeError):
            raise ValueError(f"{label}.resetsAt is not an ISO-8601 time: {resets_at!r}")
        out["resets_at"] = resets_at
    return out


def usage_from_json(usage: object) -> dict:
    """Read a ``usage`` object from ``list --json`` back into the internal dict.

    The inverse of :func:`usage_to_json` for what the API measured: ``pct``,
    ``resetsAt``, the spend amounts and the scoped model names. Everything
    derived at serialization (countdown, clock, pace fields) is dropped, and
    the fetch-time strings are rebuilt from ``resets_at``, which gives the
    shape :func:`oauth.build_usage_result` stores. A 5h/7d window's ``pct``
    may be ``null`` (reported without a figure), except in a ``source:
    headers`` document, which the probe never produces that way. Raises
    ``ValueError`` on anything malformed, so an importer can refuse a
    document before writing any of it.
    """
    if not isinstance(usage, dict):
        raise ValueError("usage must be an object")
    out: dict = {}
    if "fiveHour" in usage:
        out["five_hour"] = _window_from_json(
            usage["fiveHour"], "fiveHour", nullable=True
        )
    if "sevenDay" in usage:
        out["seven_day"] = _window_from_json(
            usage["sevenDay"], "sevenDay", nullable=True
        )
    if "spend" in usage:
        spend = usage["spend"]
        out_spend = _window_from_json(spend, "spend")
        for key in ("used", "limit"):
            if not _is_number(spend.get(key)):
                raise ValueError(f"spend.{key} must be a number")
            out_spend[key] = float(spend[key])
        if not isinstance(spend.get("currency"), str):
            raise ValueError("spend.currency must be a string")
        out_spend["currency"] = spend["currency"]
        out["spend"] = out_spend
    if "scoped" in usage:
        if not isinstance(usage["scoped"], list):
            raise ValueError("scoped must be a list")
        scoped = []
        for i, window in enumerate(usage["scoped"]):
            label = f"scoped[{i}]"
            entry = _window_from_json(window, label)
            name = window.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError(f"{label}.name must be a non-empty string")
            probe_after = window.get("probeAfter")
            if probe_after is not None:
                if not isinstance(probe_after, str) or parse_reset_ts(probe_after) is None:
                    raise ValueError(f"{label}.probeAfter must be an ISO-8601 time")
                entry["probe_after"] = probe_after
            scoped.append({"name": name, **entry})
        out["scoped"] = scoped
    if "rejected" in usage:
        rejected = usage["rejected"]
        if not isinstance(rejected, dict):
            raise ValueError("rejected must be an object")
        retry_after = rejected.get("retryAfterS")
        if retry_after is not None and not _is_number(retry_after):
            raise ValueError("rejected.retryAfterS must be a number or null")
        resets_at = rejected.get("resetsAt")
        if resets_at is not None and not isinstance(resets_at, str):
            raise ValueError("rejected.resetsAt must be an ISO-8601 string or null")
        out["rejected"] = {"retry_after_s": retry_after, "resets_at": resets_at}
    if not out:
        raise ValueError("usage carries no windows")
    if usage.get("source") == oauth.USAGE_SOURCE_HEADERS:
        # The header probe never reports a window without a figure, and one
        # would pass the completeness check while contributing no window.
        for key, label in (("five_hour", "fiveHour"), ("seven_day", "sevenDay")):
            if key in out and out[key]["pct"] is None:
                raise ValueError(f"{label}.pct cannot be null in a headers reading")
        out["source"] = oauth.USAGE_SOURCE_HEADERS
    return out


def usage_fields(
    entry: dict | str | None, fetched_at: float | None = None
) -> tuple[str, dict | None]:
    """Map a collected usage entry to ``(usageStatus, usage|None)``.

    A collected entry is one of: a usage dict, the ``USAGE_TOKEN_EXPIRED`` sentinel
    (active token expired and the refresh was deferred this pass — lock
    contention, unattributable lineage, or a failed persist; retried
    automatically — or a live session's credential refused, which only that
    session may renew), the ``USAGE_API_KEY`` sentinel
    (managed API-key account, no subscription quota), the
    ``USAGE_KEYCHAIN_UNAVAILABLE`` sentinel (active Keychain unreadable), the
    ``USAGE_FOREIGN_CREDENTIAL`` sentinel (live credential proven to belong to
    another account; usage suppressed, a switch repairs the drift), the
    ``USAGE_NO_CREDENTIALS`` sentinel, or ``None`` (fetch failed). ``fetched_at``
    is forwarded to ``usage_to_json`` for the weekly pace fields (issue #125).
    """
    if isinstance(entry, dict):
        return "ok", usage_to_json(entry, fetched_at)
    if entry == USAGE_TOKEN_EXPIRED:
        return "token_expired", None
    if entry == USAGE_API_KEY:
        return "api_key", None
    if entry == USAGE_KEYCHAIN_UNAVAILABLE:
        return "keychain_unavailable", None
    if entry == USAGE_RELOGIN_REQUIRED:
        return "relogin_required", None
    if entry == USAGE_FOREIGN_CREDENTIAL:
        return "foreign_credential", None
    if isinstance(entry, str):
        return "no_credentials", None
    return "unavailable", None


def account_ref(number: int | None, email: str) -> dict:
    """A minimal account reference, used for switch ``from``/``to``."""
    return {"number": number, "email": email}


def usage_freshness_fields(
    fetched_at: float | None, age_s: float | None
) -> dict:
    """Additive ``usageFetchedAt``/``usageAgeSeconds`` fields describing how
    old the served ``usage`` measurement is (the store may serve last-good
    data on fetch failure). Emitted under these names only alongside a
    non-null ``usage``; ``last_good_usage_fields`` reuses them renamed to
    ``lastGoodFetchedAt``/``lastGoodAgeSeconds`` for null-``usage`` rows."""
    if fetched_at is None:
        return {}
    fields: dict = {"usageFetchedAt": _timestamp(fetched_at)}
    if age_s is not None:
        fields["usageAgeSeconds"] = round(age_s, 1)
    return fields


def _timestamp(epoch_s: float) -> str:
    return (
        datetime.fromtimestamp(epoch_s, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def usage_failure_fields(
    status: str, last_error: str | None, backoff_until: float | None
) -> dict:
    """Additive ``usageError``/``usageRetryAt`` fields for a row that is
    ``unavailable`` with nothing else to say for itself: the last fetch
    failure by kind (``http-429``, ``timeout``, ...) and, while the store is
    backing off from it, when the next attempt is due. Every other status
    already explains the null ``usage``, so nothing is added to it."""
    if status != "unavailable" or not last_error:
        return {}
    out = {"usageError": last_error}
    if backoff_until is not None:
        out["usageRetryAt"] = _timestamp(backoff_until)
    return out


def last_good_usage_fields(
    usage: dict | None, fetched_at: float | None, age_s: float | None
) -> dict:
    """Display-grade last-good usage, separate from decision-grade ``usage``."""
    if not isinstance(usage, dict) or fetched_at is None:
        return {}
    freshness = usage_freshness_fields(fetched_at, age_s)
    out = {
        "lastGoodUsage": usage_to_json(usage, fetched_at),
        "lastGoodFetchedAt": freshness["usageFetchedAt"],
    }
    if "usageAgeSeconds" in freshness:
        out["lastGoodAgeSeconds"] = freshness["usageAgeSeconds"]
    return out


def subscription_plan_fields(record: dict) -> dict:
    """JSON for a stored plan record: label, raw fields, expiry, and age.

    ``fetchedAt`` is always present, so a script can tell a plan fetched this
    morning from one that has not refreshed in days and decide for itself how
    far to trust ``expired``.
    """
    plan = record["plan"]
    fields = {
        "label": subscription.plan_label(plan),
        "tier": plan["tier"],
    }
    for key in ("organizationType", "billingType", "subscriptionStatus"):
        if key in plan:
            fields[key] = plan[key]
    name = plan.get("planDisplayName")
    if isinstance(name, str) and name:
        fields["planDisplayName"] = name
    created = plan.get("subscriptionCreatedAt")
    if isinstance(created, str) and created:
        fields["subscriptionCreatedAt"] = created
    fields["expired"] = subscription.is_expired(plan)
    fields["fetchedAt"] = _timestamp(record["fetchedAt"])
    return fields


def _token_figure_fields(figure) -> dict:
    """One token figure (``token_windows.Figure``) as JSON.

    Only a period that has closed has an ``end``.
    """
    fields = {"start": _timestamp(figure.start)}
    if figure.end is not None:
        fields["end"] = _timestamp(figure.end)
    fields.update(sent=figure.sent, received=figure.received, complete=figure.complete)
    return fields


def tokens_to_json(account_tokens) -> dict:
    """Return the additive ``tokens`` field of a list or status row.

    From ``token_windows.AccountTokens``: tokens sent and received from this
    computer since each window began, since the billing period began
    (``period``, with the ``anchor`` that decided its start: ``subscription``,
    ``setting`` or ``calendar``), and in the billing period before it
    (``previousPeriod``, with an exclusive ``end`` where ``period`` starts),
    which the views may leave out when too little of it was read. A window
    with no figure omits its key. Documented in docs/json-output.md.
    """
    out: dict = {"anchor": account_tokens.anchor}
    if account_tokens.period is not None:
        out["period"] = _token_figure_fields(account_tokens.period)
    if account_tokens.previous is not None:
        out["previousPeriod"] = _token_figure_fields(account_tokens.previous)
    if account_tokens.five_hour is not None:
        out["fiveHour"] = _token_figure_fields(account_tokens.five_hour)
    if account_tokens.seven_day is not None:
        out["sevenDay"] = _token_figure_fields(account_tokens.seven_day)
    scoped = [
        {"name": name, **_token_figure_fields(figure)}
        for name, figure in account_tokens.scoped.items()
    ]
    if scoped:
        out["scoped"] = scoped
    return out


def token_scan_to_json(coverage, *, skipped: bool = False, failed: bool = False) -> dict:
    """Return the additive payload field ``tokenScan`` (``tokens.Coverage``).

    It says how far the transcripts have been read. ``complete`` False means
    figures whose span starts before ``pendingUntil`` are lower bounds;
    ``historyFrom`` is the earliest time the ledger accounts for.
    ``coverage`` is None when this run shows no figures: ``skipped`` (the
    read did not finish in time) or ``failed`` (an error stopped them) is
    then true and the other fields are null or false. Each of the two keys
    is present only when true.
    """
    if coverage is None:
        out: dict = {"scannedAt": None, "complete": False, "pendingUntil": None, "historyFrom": None}
    else:
        out = {
            "scannedAt": _timestamp(coverage.scanned_at) if coverage.scanned_at is not None else None,
            "complete": coverage.complete,
            "pendingUntil": (
                _timestamp(coverage.pending_until) if coverage.pending_until is not None else None
            ),
            "historyFrom": (
                _timestamp(coverage.history_from) if coverage.history_from is not None else None
            ),
        }
    if skipped:
        out["skipped"] = True
    if failed:
        out["failed"] = True
    return out


def _graph_window_fields(window, models_from: float | None) -> dict:
    """One window of the graph (``token_series.Window``) as JSON.

    Its cache counts are null when it starts before ``models_from``, whose
    hourly sums may not split them out (``tokens.Coverage.models_from``), and
    for every window while that is None.
    """
    split = models_from is not None and window.start >= models_from
    return {
        "start": _timestamp(window.start),
        "end": _timestamp(window.end),
        "sent": window.sent,
        "received": window.received,
        "cacheRead": window.cache_read if split else None,
        "cacheWrite": window.cache_write if split else None,
        "complete": window.complete,
        "approximate": window.approximate,
        "current": window.current,
    }


def _graph_reading_fields(series) -> dict:
    """The stored reading a row of the graph was placed by (``token_series.Series``), as read."""
    out: dict = {"pct": series.pct}
    if series.fetched_at is not None:
        out["usageFetchedAt"] = _timestamp(series.fetched_at)
    if series.resets_at is not None:
        out["resetsAt"] = series.resets_at
    return out


def token_graph_to_json(graph) -> dict:
    """Return the ``cswap tokens --graph --json`` document.

    ``graph`` is a ``token_series.TokenGraph``, or None when no account is
    managed. Each of its accounts, in list order, has its windows per
    billing period (``billing``, with the ``anchor`` that started the
    periods), per week of its weekly window (``sevenDay``) and of each
    per-model window (``scoped``), and per 5-hour window (``fiveHour``,
    with ``rebuildConfirmed``); a row its stored reading does not name is
    left out. ``tokenScan`` is :func:`token_scan_to_json` with
    ``modelsFrom`` after ``historyFrom``. Documented in docs/json-output.md.
    """
    out: dict = {"schemaVersion": SCHEMA_VERSION}
    if graph is None:
        out["graph"] = {"accounts": []}
        return out
    coverage = graph.coverage
    models_from = coverage.models_from if coverage is not None else None
    if coverage is not None:
        out["accountsEstimated"] = True

    def windows(series) -> list[dict]:
        return [_graph_window_fields(window, models_from) for window in series.windows]

    accounts = []
    for account in graph.accounts:
        series = account.series
        row: dict = {"number": account.number, "email": account.email}
        if account.alias:
            row["alias"] = account.alias
        row["billing"] = {"anchor": series.anchor, "windows": windows(series.billing)}
        if series.seven_day is not None:
            row["sevenDay"] = {**_graph_reading_fields(series.seven_day), "windows": windows(series.seven_day)}
        if series.scoped:
            row["scoped"] = [
                {"name": scoped.label, **_graph_reading_fields(scoped), "windows": windows(scoped)}
                for scoped in series.scoped
            ]
        five_hour = series.five_hour
        if five_hour is not None:
            row["fiveHour"] = {
                **_graph_reading_fields(five_hour),
                "rebuildConfirmed": five_hour.rebuild_confirmed,
                "windows": windows(five_hour),
            }
        accounts.append(row)
    out["graph"] = {"accounts": accounts}
    if coverage is not None or graph.failed:
        scan = token_scan_to_json(coverage, failed=graph.failed)
        failed = scan.pop("failed", False)
        scan["modelsFrom"] = _timestamp(models_from) if models_from is not None else None
        if failed:
            scan["failed"] = True
        out["tokenScan"] = scan
    return out


def token_payload_fields(coverage, *, skipped: bool = False, failed: bool = False) -> dict:
    """Return the additive payload fields of the token figures.

    ``tokenScan`` (:func:`token_scan_to_json`) comes also for a run whose
    count was skipped or failed; ``accountsEstimated`` comes with the
    figures, true because which account paid for each request is estimated
    from cswap's switch log and, for a ``cswap run`` session, the login it
    runs under (docs/tokens.md). Empty when no figures were asked for.
    """
    if coverage is None and not (skipped or failed):
        return {}
    out = {"tokenScan": token_scan_to_json(coverage, skipped=skipped, failed=failed)}
    if coverage is not None:
        out["accountsEstimated"] = True
    return out


def account_row(
    number: int,
    email: str,
    org_name: str,
    org_uuid: str,
    active: bool,
    usage_entry: dict | str | None,
    *,
    usage_fetched_at: float | None = None,
    usage_age_s: float | None = None,
    last_good_usage: dict | None = None,
    last_error: str | None = None,
    backoff_until: float | None = None,
    alias: str = "",
    disabled: bool = False,
    policy: AccountPolicy = AccountPolicy(),
    login_expires_at: str | None = None,
    subscription_plan: dict | None = None,
    usable_at: str | None = None,
    tokens=None,
) -> dict:
    """A full account row for ``--list``. ``backoff_until`` is the live
    backoff only; a lapsed one is the caller's to withhold. ``usable_at`` is
    ``oauth.Availability.resets_at`` for an account at its limit. ``tokens``
    is the row's ``token_windows.AccountTokens`` when the view shows them."""
    status, usage = usage_fields(usage_entry, usage_fetched_at)
    row = {
        "number": number,
        "email": email,
        "organizationName": org_name,
        "organizationUuid": org_uuid,
        "isOrganization": bool(org_uuid),
        "active": active,
        "usageStatus": status,
        "usage": usage,
    }
    if alias:
        row["alias"] = alias
    # Additive field: present only when the slot is held out of rotation, so
    # existing consumers keying on the base schema are unaffected.
    if disabled:
        row["disabled"] = True
    # Same convention for the per-account policy: a slot on the global default
    # emits neither key, so a fleet that never sets a policy produces rows
    # byte-identical to those from before this feature existed.
    if policy.threshold is not None:
        row["threshold"] = policy.threshold
    # Additive field: when the stored login records the expiry of its refresh
    # token (see ``oauth.login_expires_at_iso``), scripts can warn ahead of the
    # ``relogin_required`` that follows; absent when the login carries none.
    if login_expires_at:
        row["loginExpiresAt"] = login_expires_at
    # Additive field: the slot's subscription plan once one has been fetched
    # (see ``subscription``); a slot never fetched emits no key at all.
    if subscription_plan:
        row["plan"] = subscription_plan_fields(subscription_plan)
    # Additive field: when an account at its limit can serve requests again,
    # the ``resetsAt`` of the last full window to reset; absent otherwise.
    if usable_at:
        row["usableAt"] = usable_at
    # Additive field: the tokens this computer sent and received on the
    # account, per window and billing period (``tokens_to_json``).
    if tokens is not None:
        row["tokens"] = tokens_to_json(tokens)
    if usage is not None:
        row.update(usage_freshness_fields(usage_fetched_at, usage_age_s))
    else:
        row.update(
            last_good_usage_fields(
                last_good_usage, usage_fetched_at, usage_age_s
            )
        )
        row.update(usage_failure_fields(status, last_error, backoff_until))
    return row


def error_envelope(exc: Exception) -> dict:
    """The structured error payload emitted on a handled ClaudeSwitchError."""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "error": {"type": type(exc).__name__, "message": str(exc)},
    }
