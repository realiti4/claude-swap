"""Core account switcher logic for Claude Code."""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import re
import shutil
import threading
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from claude_swap import macos_keychain

from claude_swap.exceptions import (
    AccountNotFoundError,
    ClaudeSwitchError,
    ConfigError,
    CredentialReadError,
    CredentialWriteError,
    LockError,
    SessionError,
    SignInError,
    SwitchError,
    ValidationError,
)
from claude_swap import oauth, subscription
from claude_swap.claude_locks import claude_config_lock, claude_credentials_lock
from claude_swap.json_output import (
    SCHEMA_VERSION,
    USAGE_API_KEY,
    USAGE_FOREIGN_CREDENTIAL,
    USAGE_KEYCHAIN_UNAVAILABLE,
    USAGE_NO_CREDENTIALS,
    USAGE_RELOGIN_REQUIRED,
    USAGE_TOKEN_EXPIRED,
    account_ref,
    account_row,
    last_good_usage_fields,
    usage_failure_fields,
    usage_fields,
    usage_freshness_fields,
)
from claude_swap.credentials import (  # noqa: F401  (constants re-exported for migrations/tests)
    CLAUDE_CODE_KEYCHAIN_SERVICE,
    SECURITY_SERVICE,
    ActiveCredentials,
    CredentialStore,
    looks_like_api_key,
    looks_like_session_key,
    merge_shared_credential_fields,
    shared_credential_fields,
)
from claude_swap.fsutil import (
    atomic_write_bytes,
    atomic_write_text,
    read_text_with_retry,
)
from claude_swap.locking import FileLock
from claude_swap.logging_config import setup_logging
from claude_swap.models import (
    AccountPolicy,
    AccountSnapshot,
    AccountsSnapshot,
    Platform,
    SwitchTransaction,
    get_timestamp,
    normalize_account_priority,
    normalize_account_threshold,
    normalize_alias,
    org_tag_shown,
)
from claude_swap.printer import (
    abbreviate_path,
    accent,
    bold_accent,
    bolded,
    dimmed,
    entrypoint_label,
    error,
    format_age,
    ide_short_name,
    muted,
    warning,
    yellowed,
)
from claude_swap.usage_rows import build_usage_rows, row_body
from claude_swap.paths import (
    get_backup_root,
    get_claude_config_home,
    get_credentials_path,
    get_default_claude_config_home,
    get_default_global_config_path,
    get_global_config_path,
    get_legacy_backup_root,
    migrate_legacy_backup_dir,
)
from claude_swap.process_detection import get_running_instances
from claude_swap import poll_policy
from claude_swap.settings import (
    UsageSettings,
    load_settings,
    load_ui_settings,
    load_usage_settings,
    parse_model_names,
    settings_stamp,
)
if TYPE_CHECKING:
    from claude_swap.list_view import BarLayout

from claude_swap.usage_store import (
    STALE_OK_S,
    FetchRecord,
    UsageEntry,
    UsageStore,
    with_sentinel,
)

# Service name under which the legacy ``keyring`` library stored per-account
# backup credentials on macOS (kept for the one-time keyring → security migration
# and purge's sweep of items it left behind).
KEYRING_SERVICE = "claude-code"

# SECURITY_SERVICE and CLAUDE_CODE_KEYCHAIN_SERVICE now live in credentials.py
# (storage concerns); re-exported above for migrations.py and the test suite.

# Setup-tokens are inference-only server-side; wider scopes trigger 403s
# on profile endpoints. Matches Claude Code's CLAUDE_CODE_OAUTH_TOKEN path.
SETUP_TOKEN_SCOPES = oauth.SETUP_TOKEN_SCOPES

# Delay between successive usage-request launches in one collect pass, so N
# accounts never burst the shared usage endpoint from one IP in the same
# instant (request hygiene; see issue #85).
_FETCH_STAGGER_S = 0.25

# How long the answer to "is a renewed login waiting in this quarantined
# slot's session profile" is reused (``_session_login_replaced``). Finding it
# out reads the profile's Keychain item and the slot's backup on macOS, and
# the scan that asks runs on every collect pass, which a dashboard repeats
# every few seconds. A one-shot command starts with nothing remembered, so
# it always looks.
_SESSION_LOGIN_RECHECK_S = 60.0

# Slack allowed between two slots' reset instants before the lockstep
# heuristic stops calling them the same window. The two slots are read by two
# separate usage requests (see _FETCH_STAGGER_S), and the endpoint serialises
# one shared boundary with sub-second jitter across them — issue #161 saw the
# same 5h reset come back as ...:00.129393 and ...:00.340384, so an exact
# comparison never fires. A few seconds covers the stagger and the latency
# spread of a whole collect pass; it cannot merge two real accounts, whose
# windows open when their own first request lands and would have to coincide
# on the 5h *and* the 7d boundary to within that same slack.
_LOCKSTEP_RESET_TOLERANCE_S = 5.0

# Show a "· Xm ago" age note on displayed usage older than this. Inside the
# serve TTL the data is current by design (that is the polling cadence), so
# an age note there would be permanent noise.
_USAGE_AGE_NOTE_S = poll_policy.SERVE_TTL_S


def _usage_rows(usage: dict, fetched_at: float | None = None) -> list[tuple[str, str]]:
    """(label, body) rows for one usage measurement, unpadded.

    Shared by ``_format_usage_lines`` (pads and joins these alone) and
    ``_usage_entry_lines`` (pads them together with the login-expiry row so
    both share one label column). The walk itself is
    ``usage_rows.build_usage_rows``.
    """
    return [(row.label, row_body(row)) for row in build_usage_rows(usage, fetched_at)]


def _pad_row(label: str, body: str, width: int) -> str:
    """One "label: body" line, label padded to ``width`` (label + ':')."""
    return f"{label + ':':<{width}} {body}"


def _format_usage_lines(
    usage: dict,
    fetched_at: float | None = None,
    extra_rows: tuple[tuple[str, str], ...] = (),
) -> list[str]:
    """Padded "label: body" lines for one usage measurement.

    ``extra_rows`` (the caller's login-expiry row, in ``_usage_entry_lines``)
    join the width computation and the output, appended after the usage
    rows, so a wider label there still lines every column up.
    """
    rows = [*_usage_rows(usage, fetched_at), *extra_rows]
    width = max((len(label) for label, _ in rows), default=0) + 1  # label + ':'
    return [_pad_row(label, body, width) for label, body in rows]


def _login_row(login_expires_at: float | None, quarantined: bool) -> tuple[str, str] | None:
    """(label, body) for the login-expiry row, or None while there is nothing
    to say (``oauth.login_time_left``). Shaped like a window row, with the
    stamp where their reset clock is and the countdown in the same column::

        ├ 7d:     18%   resets Nov 10 16:26  in 2d 23h
        └ login:        expires Nov 14 03:00  in 5d 12h
    """
    left = oauth.login_time_left(login_expires_at, quarantined)
    if left is None:
        return None
    clock = oauth.login_expiry_clock(login_expires_at)
    if left <= 0:
        return ("login", f"{'':4}  expired {clock:<12}  re-login needed")
    return ("login", f"{'':4}  expires {clock:<12}  in {oauth.format_countdown(left)}")


# Human notes for sentinel usage states (fallback: the raw sentinel string).
# Public: the TUI renders the same wording so both surfaces describe a state
# identically (e.g. owned-and-expired means Claude Code will refresh, not that
# the user must re-login).
# Friendly text for error KINDS that deserve an explanation beyond their
# identifier (rendered in the "usage unavailable (…)" detail line).
# Stash reasons that mean the slot was NOT freshened, so `error is None`
# would lie to the caller. The other two are excluded deliberately: a REMOVED
# slot has nothing left to activate, and a CAS CONFLICT left the slot holding
# a racing writer's newer valid lineage — freshened, which is the opposite of
# what this demotion denies. An UNREADABLE store is neither: the CAS could not
# be evaluated at all, so the slot may still hold the spent generation.
_DEMOTING_STASH_REASONS = (
    "consume-gate-persist-failed",
    "consume-gate-persist-lock-failed",
    "consume-gate-unpersisted",
    "consume-gate-store-unreadable",
)

ERROR_NOTES = {
    "store-unmirrored": (
        "CLAUDE_SECURESTORAGE_CONFIG_DIR set — unset it or run from a "
        "normal shell"
    ),
    "invalid_client": (
        "cswap's OAuth client was rejected — systemic, not this account"
    ),
    "consume-busy": (
        "another cswap surface holds the slot — retries next pass"
    ),
    "stash-unreadable": (
        "this slot's stashed successor is unreadable — unlock the keychain "
        "or fix the file, then retry; `cswap unclaimed` inspects it"
    ),
    "foreign-lineage": (
        "this slot's stored grant is confirmed another account's — a switch "
        "restores the slot's own backup"
    ),
    "live-login": (
        "the live login is this account's, so Claude Code renews it — "
        "switch to this account to realign"
    ),
    "oauth_not_allowed_for_organization": (
        "this account's organization does not allow OAuth sign-in (a lapsed "
        "plan or an org policy), so its usage cannot be read — renewing the "
        "plan restores it"
    ),
    "tls-cert": (
        "the TLS certificate was refused — if a proxy re-signs traffic, "
        "trust its CA in the OS certificate store or via SSL_CERT_FILE "
        "(NODE_EXTRA_CA_CERTS is not read); otherwise check for a captive "
        "portal or a wrong system clock"
    ),
    "setup-token": (
        "setup-tokens cannot read the usage endpoint — "
        "`cswap config set usage.headerProbe true` reads it from a 1-token request"
    ),
}

#: Domain of the placeholder address ``add_account_from_token`` gives a token
#: that carries no account of its own.
TOKEN_PLACEHOLDER_DOMAIN = "@token.local"

SENTINEL_NOTES = {
    USAGE_TOKEN_EXPIRED: "token expired — refresh deferred this pass; retries automatically",
    USAGE_FOREIGN_CREDENTIAL: "live credential belongs to another account — a switch repairs it",
    USAGE_API_KEY: "API key (no quota)",
    USAGE_KEYCHAIN_UNAVAILABLE: "keychain unavailable — locked or in use; try again",
    USAGE_RELOGIN_REQUIRED: "re-login needed — refresh token dead; run: cswap login",
}


def sentinel_note(sentinel: str, account_num: str | int | None = None) -> str:
    """The note shown under an account in a sentinel state.

    The re-login note ends in the command that repairs it. That command takes
    the account's number when the caller has one, which pre-fills the
    account's address on the sign-in page; without a number it still repairs
    the account once the browser signs that account in.
    """
    note = SENTINEL_NOTES.get(sentinel, sentinel)
    if sentinel == USAGE_RELOGIN_REQUIRED and account_num is not None:
        return f"{note} {account_num}"
    return note


def last_seen_note(entry: UsageEntry) -> str | None:
    """"last seen 53% used · 12m ago" from an entry's last-good measurement.

    Public: the TUI renders the same note under sentinel states (see
    ``SENTINEL_NOTES``), so both surfaces stay word-for-word identical.
    """
    if entry.last_good is None or entry.fetched_at is None:
        return None
    headroom = oauth.account_headroom(entry.last_good)
    if headroom is None:
        return None
    return (
        f"last seen {100 - headroom:.0f}% used · "
        f"{format_age(int(entry.fetched_at * 1000))}"
    )


def _plan_marker(record: dict | None, now: float) -> str:
    """`` · Ultra`` after a slot's header; a lapsed subscription is a
    highlighted ``Free``. No words: a bare "expired" beside an account reads
    as the OAuth token, which this tool also calls expired, the row is long
    already, and ``--json`` carries ``expired``/``subscriptionStatus``.

    A plan that has not refreshed in two TTLs carries its age, so a label kept
    alive by a slot whose profile calls keep failing reads as old rather than
    current — the stuck-label case the independent pacing exists to avoid.
    """
    if not record:
        return ""
    plan = record["plan"]
    paint = yellowed if subscription.is_expired(plan) else muted
    marker = f" {muted('·')} {paint(subscription.plan_label(plan))}"
    if now - record["fetchedAt"] >= 2 * subscription.PLAN_TTL_S:
        marker += f" {dimmed('(' + format_age(int(record['fetchedAt'] * 1000)) + ')')}"
    return marker


_AVAILABILITY_RANK = {"usable": 0, "blocked": 1, "unknown": 2}


def _usable_first(
    accounts_info: list[tuple[int, str, str, str, bool, str, str]],
    availability: dict[str, oauth.Availability],
) -> list[tuple[int, str, str, str, bool, str, str]]:
    """``accounts_info`` in the order of ``cswap list --usable-first``.

    Accounts that can serve requests now come first, then those at a limit,
    soonest usable again first, then those at a limit with no known end, then
    those whose usage is unknown. The sort is stable, so accounts that tie
    keep their usual list order.
    """

    def key(info: tuple[int, str, str, str, bool, str, str]) -> tuple[int, bool, float]:
        avail = availability[str(info[0])]
        ts = avail.resets_ts
        return (_AVAILABILITY_RANK[avail.state], ts is None, ts or 0.0)

    return sorted(accounts_info, key=key)


def _usable_in(avail: oauth.Availability | None, now: float) -> str | None:
    """The countdown (``"40m"``) a ``--usable-first`` header shows for an
    account at its limit, or None when there is no known end to wait for."""
    if avail is None or avail.resets_ts is None:
        return None
    return oauth.format_countdown(avail.resets_ts - now)


def _usage_entry_lines(
    entry: UsageEntry,
    login_expires_at: float | None = None,
    account_num: str | int | None = None,
    layout: BarLayout | None = None,
) -> list[str]:
    """Styled usage lines (sans indent) for one account's entry.

    Sentinel states render their note first, with a supplementary "last seen"
    line when an older measurement exists. Measurements render as usual, with
    their age once older than ``_USAGE_AGE_NOTE_S``. A reading that is only
    waiting for its next scheduled poll carries the age on its last row. One
    whose latest fetch failed, or that is too old to drive a switch decision
    (``UsageEntry.decision_value``), is headed by it instead, with the
    failure, so no row below reads as current::

        last read 1d ago (http-429)
        ├ 5h:    ?   reset  Nov 26 03:20
        └ 7d:  22%   resets Nov 30 22:20  in 2d 23h

    Claude Code 2.1.332's usage screen heads a reading it could not refresh
    the same way ("Showing last-known usage as of ... (couldn't refresh)").
    An account with no measurement at all shows "usage unavailable" plus the
    last fetch error, so a failing endpoint is visible instead of a silent
    blank. A "login" row (``_login_row``) ends the block while the slot's
    stored login is due for renewal, whichever branch, so it shows under a
    sentinel or a missing measurement too.

    With a ``layout`` (stdout is a terminal) the same block is drawn with
    usage bars by ``_bar_entry_lines``.
    """
    if layout is not None:
        return _bar_entry_lines(entry, login_expires_at, account_num, layout)
    login_row = _login_row(login_expires_at, entry.sentinel == USAGE_RELOGIN_REQUIRED)
    login_line = muted(_pad_row(*login_row, len(login_row[0]) + 1)) if login_row else None
    if entry.sentinel is not None:
        out = [dimmed(sentinel_note(entry.sentinel, account_num))]
        last_seen = last_seen_note(entry)
        children = []
        if last_seen is not None and entry.sentinel != USAGE_API_KEY:
            children.append(muted(last_seen))
        if login_line is not None:
            children.append(login_line)
        out.extend(
            f"{dimmed('└' if j == len(children) - 1 else '├')} {line}"
            for j, line in enumerate(children)
        )
        return out
    if entry.last_good is not None:
        extra = (login_row,) if login_row is not None else ()
        lines = _format_usage_lines(entry.last_good, entry.fetched_at, extra_rows=extra)
        usage_count = len(lines) - len(extra)
        head, suffix = _usage_age_head(entry, bool(usage_count))
        out = [dimmed(head)] if head else []
        if suffix is not None:
            lines[usage_count - 1] += suffix
        out.extend(
            f"{dimmed('└' if j == len(lines) - 1 else '├')} {muted(line)}"
            for j, line in enumerate(lines)
        )
        return out
    detail = "usage unavailable"
    if entry.last_error:
        detail += f" ({ERROR_NOTES.get(entry.last_error, entry.last_error)})"
    out = [dimmed(detail)]
    if login_line is not None:
        out.append(f"{dimmed('└')} {login_line}")
    return out


def _usage_age_head(entry: UsageEntry, has_rows: bool) -> tuple[str | None, str | None]:
    """``(head, suffix)`` for a measurement old enough to show its age
    (``_usage_entry_lines``): a "last read" head when the reading failed or
    is too old to drive a decision, else an age suffix for the last row.
    Both None while the reading is current."""
    if (
        not has_rows
        or entry.age_s is None
        or entry.age_s <= _USAGE_AGE_NOTE_S
        or entry.fetched_at is None
    ):
        return None, None
    age = format_age(int(entry.fetched_at * 1000))
    if entry.last_error:
        note = ERROR_NOTES.get(entry.last_error, entry.last_error)
        return f"last read {age} ({note})", None
    if entry.decision_value() is None:
        return f"last read {age}", None
    return None, f" · {age}"


def _bar_entry_lines(
    entry: UsageEntry,
    login_expires_at: float | None,
    account_num: str | int | None,
    layout: BarLayout,
) -> list[str]:
    """``_usage_entry_lines`` in the bar layout (``list_view``): the same
    branches and wording, with a bar per window and the states coloured:
    re-login and an expired login critical, an unavailable or old reading
    in the warn colour, an API key neutral, a stale reading's bars dimmed.

    Rich and ``list_view`` load here, on the terminal path only, so every
    other command keeps its import time."""
    from rich.text import Text

    from claude_swap import list_view

    pal = layout.palette
    quarantined = entry.sentinel == USAGE_RELOGIN_REQUIRED
    login_row = _login_row(login_expires_at, quarantined)
    left = oauth.login_time_left(login_expires_at, quarantined)
    login_expired = left is not None and left <= 0
    login_style = pal.sev_crit if login_expired else pal.muted
    compact_login = (
        Text(_pad_row(*login_row, len(login_row[0]) + 1), style=login_style)
        if login_row
        else None
    )

    if entry.sentinel is not None:
        if quarantined:
            style = pal.sev_crit
        elif entry.sentinel == USAGE_API_KEY:
            style = pal.muted
        else:
            style = pal.sev_warn
        head = Text(sentinel_note(entry.sentinel, account_num), style=style)
        children = []
        last_seen = last_seen_note(entry)
        if last_seen is not None and entry.sentinel != USAGE_API_KEY:
            children.append(Text(last_seen, style=pal.muted))
        if compact_login is not None:
            children.append(compact_login)
        return [list_view.to_ansi(t) for t in (head, *list_view.tree(children))]

    if entry.last_good is not None:
        rows = build_usage_rows(entry.last_good, entry.fetched_at)
        stale = entry.age_s is not None and entry.age_s > STALE_OK_S
        lines = [list_view.usage_row_text(r, layout, stale=stale) for r in rows]
        head, suffix = _usage_age_head(entry, bool(rows))
        if suffix is not None:
            lines[-1].append(suffix, style="dim")
        if login_row is not None:
            lines.append(list_view.login_row_text(*login_row, login_expired, layout))
        out = [Text(head, style=pal.sev_warn)] if head else []
        out.extend(list_view.tree(lines))
        return [list_view.to_ansi(t) for t in out]

    detail = "usage unavailable"
    if entry.last_error:
        detail += f" ({ERROR_NOTES.get(entry.last_error, entry.last_error)})"
    out = [Text(detail, style=pal.sev_warn)]
    if compact_login is not None:
        out.extend(list_view.tree([compact_login]))
    return [list_view.to_ansi(t) for t in out]


def _bar_row_widths(
    entry: UsageEntry, login_expires_at: float | None
) -> tuple[list[str], list[int]]:
    """Labels and tail widths of the bar rows ``_bar_entry_lines`` draws for
    one entry, for ``list_view.make_layout``. A sentinel or a missing measurement
    draws no bar row."""
    from claude_swap import list_view

    if entry.sentinel is not None or entry.last_good is None:
        return [], []
    rows = build_usage_rows(entry.last_good, entry.fetched_at)
    labels = [row.label for row in rows]
    tails = [list_view.tail_width(row) for row in rows]
    _head, suffix = _usage_age_head(entry, bool(rows))
    if suffix is not None:
        tails[-1] += len(suffix)
    login_row = _login_row(login_expires_at, False)
    if login_row is not None:
        labels.append(login_row[0])
        tails.append(len(login_row[1]))
    return labels, tails


def _label_token_status(source: str, credentials: str) -> str | None:
    """Return ``oauth.build_token_status`` relabelled by credential source."""
    status = oauth.build_token_status(credentials)
    if status is None:
        return None
    prefix = "oauth: "
    if status.startswith(prefix):
        return f"{source}: {status.removeprefix(prefix)}"
    return f"{source}: {status}"


def _fingerprint_head(fingerprint: str | None) -> str:
    """The part of a credential fingerprint that goes in a log line: "sha256:"
    and 12 hex digits, as ``oauth``'s refresh lines print it and as a row's
    ``struckFingerprint`` begins."""
    return (fingerprint or "")[:19]


def _same_directory(left: Path, right: Path) -> bool:
    """Whether two paths name the same directory, symlinks and ``..`` included.

    Resolved rather than compared as strings: a ``$HOME`` reached through a
    symlink spells the same directory two ways, and the caller is deciding
    which profile a path belongs to — not deriving a keychain service name,
    where claude hashes the raw value and resolving would be wrong.
    """
    try:
        return left.resolve() == right.resolve()
    except OSError:  # unreadable mount / permission — compare as written
        return left == right


#: How long a switch may spend asking the policy question.
#:
#: The one caller is `_perform_switch`, AFTER its body has released the locks,
#: so this narrows no credentials-vs-roster window: the call is outside
#: the locked body. What it bounds is the tail of `cswap switch`
#: itself, on the path the autoswitch engine drives right before a lockout.
#: NOT A WALL-CLOCK BOUND: urlopen applies this per blocking socket operation,
#: so connect, handshake and each read get it separately. The fetch's own
#: default is 10s.
_POLICY_FETCH_BUDGET_S = 2.0


def fetch_policy_limits(
    timeout_s: float = _POLICY_FETCH_BUDGET_S, switcher: "object | None" = None
) -> "dict | None":
    """The active credential's org-policy document, or None if unaskable.

    A module-level seam so the switch path has ONE thing to stub, and so the
    credential read lives beside the call that needs it rather than inside a
    method that also writes files.

    THROUGH THE STORE WHEN THERE IS ONE. `get_credentials_path().read_text`
    alone sees the plaintext file and nothing else, and on macOS the active
    credential may live in the Keychain with no such file at all. A file-only
    read there returns None on every call, so the policy refresh never asks.
    The plaintext read is the fallback for a caller with no switcher, or when
    the store read yields nothing.
    """
    raw = None
    if switcher is not None:
        try:
            live = switcher._read_active_credentials()
            if live.value:
                raw = json.loads(live.value)
        except Exception:  # noqa: BLE001 — fall through to the file
            raw = None
    try:
        if raw is None:
            raw = json.loads(get_credentials_path().read_text(encoding="utf-8"))
        token = (raw.get("claudeAiOauth") or {}).get("accessToken")
    except Exception:  # noqa: BLE001 — no credential, nothing to ask with
        return None
    if not token:
        return None
    return oauth.fetch_policy_limits(token, timeout_s=timeout_s)


#: How far apart two `refreshTokenExpiresAt` values may sit and still be one
#: login. See `_live_credential_is`.
_LINEAGE_STAMP_JITTER_MS = 5_000


class ClaudeAccountSwitcher:
    """Multi-account switcher for Claude Code."""

    def __init__(self, debug: bool = False, interactive: bool = False):
        self.home = Path.home()
        self.platform = Platform.detect()
        self.backup_dir = get_backup_root()
        # A person is running this command at a terminal and can answer a system
        # prompt. Only the macOS Keychain migration reads it, to wait for the
        # permission window instead of timing out under it.
        self.interactive = interactive

        # Migrate legacy ~/.claude-swap-backup to the new XDG path on Linux/WSL
        # before any logger or directory setup writes to the new location.
        # Migration is a no-op on macOS/Windows where backup_dir already
        # equals the legacy path. MigrationError on a genuine collision
        # propagates as a ClaudeSwitchError and is caught by the CLI.
        if migrate_legacy_backup_dir(self.backup_dir):
            legacy = get_legacy_backup_root()
            print(
                f"claude-swap: migrated data from {legacy} to {self.backup_dir}",
                file=sys.stderr,
            )

        self.sequence_file = self.backup_dir / "sequence.json"
        self.configs_dir = self.backup_dir / "configs"
        self.credentials_dir = self.backup_dir / "credentials"
        self.lock_file = self.backup_dir / ".lock"
        self._logger = setup_logging(self.backup_dir, debug=debug)
        self._usage_store = UsageStore(self.backup_dir / "cache")
        # (settings mtimes, (threshold, weekly_threshold, models)) — see
        # _poll_policy_inputs.
        self._poll_inputs_cache: tuple[
            tuple[float | None, float | None],
            tuple[float, float | None, tuple[str, ...]],
        ] | None = None
        self._poll_inputs_override: tuple[float, float | None, tuple[str, ...]] | None = None
        # (settings mtimes, the usage section), see _usage_settings.
        self._usage_settings_cache: tuple[
            tuple[float | None, float | None], UsageSettings
        ] | None = None

        # The credential storage layer (active + per-account backup stores, macOS
        # Keychain-vs-file routing, the per-process capability cache). Reads its
        # live config (platform, _logger, credentials_dir) back off this switcher.
        # Constructed BEFORE run_migrations(), which performs storage ops on macOS.
        # One store per switcher: the capability cache is per-process.
        self._store = CredentialStore(self)

        # The active read's verdict, PER THREAD. Set by _build_accounts_info
        # from the active slot's own read; consumed later by the usage
        # sentinel, the rotation resync and the consume gate.
        #
        # Thread-local: a fact about one READ, and the TUI runs two lanes on
        # one switcher (`tui/app.py` starts a store refresh while a normal one
        # is in flight). A build's unconditional reset erased the other lane's
        # verdict — measured against a 4ms window, 60 of 60 lost, after which
        # the consume gate POSTs a possibly-spent grant.
        self._active_verdict_tls = threading.local()

        # Accounts already warned about a provenance problem with the active
        # credential — each condition persists across collect passes and
        # would otherwise log every tick. Cleared when its condition clears.
        # Keyed by (slot, email, reason) so a slot reused for a different
        # account in a long-lived process warns afresh and distinct
        # conditions don't suppress each other's warning.
        self._provenance_warned: set[tuple[str, str, str]] = set()

        # Definitive ownership verdicts for credential lineages, keyed by
        # _lineage_key (slot, caller email, stored email, org, uuid,
        # refresh-lineage fingerprint — the full slot identity, so a slot
        # re-created for a different account never inherits its
        # predecessor's verdicts):
        # True when the profile oracle resolved the lineage to the slot's
        # identity (or we produced it ourselves with a refresh POST), False
        # when it resolved to a foreign identity. Probe failures and
        # unverifiable results are never cached — a False on partial
        # evidence would permanently block a legitimate resync in a
        # long-lived process. In-memory only; the locked refresh paths
        # consult it because network under locks is forbidden, and it keeps
        # a persistent drift state from re-probing the profile endpoint
        # every collect pass.
        self._probe_verdicts: dict[
            tuple[str, str, str, str, str, str], bool
        ] = {}

        # When each quarantined slot's session profile was last looked at for
        # a renewed login, and what was found, keyed by (slot, email). See
        # _SESSION_LOGIN_RECHECK_S. In-memory only.
        self._session_login_checks: dict[tuple[str, str], tuple[float, bool]] = {}

        # Run any pending one-time data migrations (e.g. relocating Windows
        # backup credentials out of Credential Manager into files). Imported
        # lazily to avoid a circular import, and self-contained so it never
        # aborts construction. No-op on fresh installs / once recorded.
        from claude_swap.migrations import run_migrations

        run_migrations(self)

    def _is_running_in_container(self) -> bool:
        """Check if running inside a container."""
        # Check environment variables (works on all platforms)
        if os.environ.get("CONTAINER") or os.environ.get("container"):
            return True

        # Windows doesn't have the same container indicators
        if self.platform == Platform.WINDOWS:
            return False

        # Check for Docker environment file (Linux/macOS)
        if Path("/.dockerenv").exists():
            return True

        # Check cgroup for container indicators (Linux)
        cgroup_path = Path("/proc/1/cgroup")
        if cgroup_path.exists():
            try:
                content = cgroup_path.read_text()
                if any(
                    x in content
                    for x in ["docker", "lxc", "containerd", "kubepods"]
                ):
                    return True
            except PermissionError:
                pass

        # Check mount info (Linux)
        mountinfo_path = Path("/proc/self/mountinfo")
        if mountinfo_path.exists():
            try:
                content = mountinfo_path.read_text()
                if any(x in content for x in ["docker", "overlay"]):
                    return True
            except PermissionError:
                pass

        return False

    def _get_claude_config_path(self) -> Path:
        """Get the Claude configuration file path, mirroring claude-code."""
        return get_global_config_path()

    def _validate_email(self, email: str) -> bool:
        """Validate email format."""
        pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
        return bool(re.match(pattern, email))

    def _setup_directories(self) -> None:
        """Create backup directories with proper permissions."""
        for directory in [self.backup_dir, self.configs_dir, self.credentials_dir]:
            directory.mkdir(parents=True, exist_ok=True)
            if sys.platform != "win32":
                os.chmod(directory, 0o700)

    def _read_json(self, path: Path, *, strict: bool = False) -> dict | None:
        """Read and parse a JSON file. None when the file is ABSENT.

        With ``strict=True``, raises ``ConfigError`` when the file is THERE
        but unreadable — the distinction ``_read_global_config``'s callers
        keep having to make, and the one ~25 ``or {}`` call sites here were
        silently collapsing. Default False so the reader stays a reader:
        upstream's import path DELIBERATELY replaces a malformed config it is
        about to seed (`test_clean_switch_fallback_when_local_config_malformed`),
        and a blanket refusal would flip that intent.

        Measured on the plain switch path: a torn ``~/.claude.json`` read as
        None, fell to the `else` branch at :5954, and the 1-key backup config
        was written over the user's whole file — `projects`, `mcpServers`,
        `userID` gone, `switched: True` returned. Absent is a genuine empty
        start; unreadable is a file we must not overwrite unread.

        Also rejects a non-dict payload. ``json.loads`` happily returns a str
        or an int for a file holding `"hello"` or `123`, and every caller then
        fails on `.get` with a raw AttributeError that escapes
        ``ClaudeSwitchError``. ``_read_global_config`` already ends with the
        same isinstance check; the two readers of the same file disagreed.
        """
        if not path.exists():
            return None
        try:
            data = json.loads(read_text_with_retry(path))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self._logger.warning(f"Invalid JSON in {path}")
            if strict:
                raise ConfigError(
                    f"{path} exists but could not be parsed ({e}). Repair or "
                    "move it, then retry — refusing to overwrite it unread."
                ) from e
            return None
        except OSError as e:
            self._logger.warning(f"Could not read {path}: {e}")
            if strict:
                raise ConfigError(
                    f"{path} exists but could not be read ({e}). Fix what is "
                    "blocking the read, then retry."
                ) from e
            return None
        if not isinstance(data, dict):
            self._logger.warning(
                f"{path} holds {type(data).__name__}, not a JSON object"
            )
            if strict:
                raise ConfigError(
                    f"{path} holds {type(data).__name__}, not a JSON object. "
                    "Repair or move it, then retry."
                )
            return None
        return data

    def _refresh_policy_cache(self) -> None:
        """Re-ask the org-policy question as the account that is now active.

        Claude Code caches `GET /api/claude_code/policy_limits` in
        `<config home>/policy-limits.json`, and every org-policy gate reads it
        -- `/remote-control` among them. The fetch carries whatever account is
        ACTIVE, the file is machine-wide, and the account change itself does
        not rewrite it, so one account's restrictions can gate every session on
        the machine, including accounts the server places no restriction on.

        DELETING IT IS NOT THE FIX.
        **Absent means DENIED for the gates in that set** -- observed: with the
        file removed, `/remote-control` refuses. So dropping it would turn a
        stale-answer bug into a guaranteed outage for every session started
        after a switch.

        A FAILED FETCH LEAVES THE OLD ANSWER. It may be wrong for this account;
        absent is wrong for every account. Never raises, for the same reason:
        a switch must not fail over a cache file, and the worst case of doing
        nothing is the state we already had.
        """
        # THE PIN DAEMON OWNS THIS FILE when a pin is set: `sweep_policy_once`
        # runs on its sweep beat, asks as the PIN -- the account every pinned
        # session's requests go out as -- and skips the write when the document
        # already agrees. Fetching here reaches the same answer anyway, because
        # the proxy swaps the bearer on this exact route (traced live:
        # `GET /api/claude_code/policy_limits pinned=True swapped=True`). What
        # it can do is HARM: a cswap started outside the wiring is not swapped,
        # so it writes the ACTIVE account's restrictions into a machine-wide
        # file, which is the measured outage the daemon's version exists to
        # prevent.
        try:
            from claude_swap import pin as _pin

            if _pin.is_available() and _pin.pinned_email(self):
                return
        except Exception:  # noqa: BLE001 — a switch must not fail on this
            pass
        # `switcher` is passed because the seam cannot reach a keychain-aware
        # read without it: where the live credential is Keychain-only the
        # plaintext fallback finds nothing and the refresh returns before it
        # asks. The budget stays the seam's own `_POLICY_FETCH_BUDGET_S`.
        try:
            doc = fetch_policy_limits(switcher=self)
        except Exception as exc:  # noqa: BLE001 — see the docstring
            self._logger.debug("policy refresh failed, keeping the old answer:"
                               " %r", exc)
            return
        if not isinstance(doc, dict):
            return
        path = get_claude_config_home() / "policy-limits.json"
        # THROUGH A SYMLINK, NEVER OVER IT -- the rule `_write_json` states
        # above. `os.replace` swaps a directory entry and does not follow
        # links, so a dotfiles-managed cache would be detached from its target.
        if path.is_symlink():
            path = Path(os.path.realpath(path))
        # THE PID IS IN THE NAME, like every other writer in this store. A
        # fixed temp name is shared by every process writing this file, so two
        # concurrent switches interleave their write and replace and the
        # survivor can be one document's bytes under the other's rename --
        # which an atomic rename cannot protect against, because the tearing
        # happened before it.
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            # CARRY THE MODE OVER, do not mint one. This is Claude Code's file,
            # not ours; `os.replace` publishes the TEMP file's mode, so a fresh
            # temp under an 022 umask would silently widen a 0600 document to 0644.
            # Preserving what is there invents no policy for another program's
            # file, and a file that does not exist yet has no mode to keep.
            try:
                os.chmod(tmp, path.stat().st_mode & 0o777)
            except OSError:
                # First creation: nothing to carry over. The umask-derived mode
                # is a mint as well, just a looser one (0644 under 022), so
                # pick the tighter default rather than inherit an accident.
                os.chmod(tmp, 0o600)
            tmp.replace(path)          # atomic: no reader sees half a document
        except OSError as exc:
            self._logger.debug("could not write the policy cache: %r", exc)
            try:
                tmp.unlink()
            except OSError:
                pass

    def _salvage_unreadable(
        self, path: Path, emit_output: bool, warnings_out: list[str]
    ) -> Path:
        """Copy an unreadable file aside before it is replaced. Returns the copy.

        Three things the first cut got wrong, all of them the same promise —
        THE BYTES SURVIVE AND THE USER KNOWS:

        MODE. `shutil.copy2` preserves the source mode. Measured on a 0644
        `~/.claude.json` holding `primaryApiKey`: the replacement got 0600 from
        `_write_json` and the salvage stayed 0644, so the secret ended up
        world-readable in a file cswap created. Written through
        ``atomic_write_bytes``: 0600 from creation, never at the umask mode.

        COLLISION. The stamp is second-resolution and `copy2` onto an existing
        name overwrites. Two failed switches inside one second left ONE file —
        measured, the first user's data unrecoverable. The retry is exactly
        what a user does next, so the guard lost the bytes precisely when it
        was needed. A counter suffix makes each copy its own file.

        NAME. The first cut stamped with `get_timestamp()`, whose ISO form
        carries `:` — forbidden in a Windows filename. Measured on CI (run
        30774451162): five tests died with `[Errno 22] Invalid argument`, the
        copy raised, and the switch ABORTED, which is worse than the data loss
        this guard exists to prevent. `int(time.time())` is what
        `credentials.py`'s sibling `.corrupt-` aside already uses; reusing it
        keeps one convention rather than inventing a third.

        VISIBILITY. `warnings_out` is only rendered by the JSON envelope. In
        human mode the user saw "Activated Account-1" and nothing else while
        their `projects`/`mcpServers` were gone from the live config — every
        other `warnings_out.append` in `_perform_switch` is paired with an
        `if emit_output: warning(msg)`; this one was not.
        """
        stem = f"{path.name}.unreadable-{int(time.time())}"
        salvage = path.with_name(stem)
        n = 1
        while salvage.exists():
            salvage = path.with_name(f"{stem}.{n}")
            n += 1
        try:
            atomic_write_bytes(salvage, path.read_bytes())
        except OSError as e:
            raise SwitchError(
                f"{path} could not be parsed and the salvage copy failed "
                f"({e}); aborting rather than destroying it"
            )
        msg = (
            f"{path.name} could not be parsed — a copy was kept at "
            f"{salvage.name}"
        )
        self._logger.warning(f"{path} could not be parsed; a copy was kept at "
                             f"{salvage} before it was replaced")
        warnings_out.append(msg)
        if emit_output:
            warning(msg)
        return salvage

    def _write_json(self, path: Path, data: dict) -> None:
        """Write a JSON file atomically: 0600 temp beside the target, rename.

        The mode goes on the temp, so the rename is the final commit and
        nothing can fail after the file is published (a chmod on the final
        path could raise with the write already live, making callers roll
        back around committed metadata); a publish that fails removes the
        temp instead of stranding it beside the target. ``allow_nan=False``:
        ``json.dumps`` would happily emit ``NaN`` or ``Infinity``, which
        Claude Code's ``JSON.parse`` rejects -- in ``~/.claude.json`` that is
        a corrupted config, so it is refused here, before anything is written.
        """
        try:
            content = json.dumps(data, indent=2, allow_nan=False)
        except ValueError as e:
            raise ConfigError(f"Generated invalid JSON: {e}")
        atomic_write_text(path, content)

    # -- credential storage (delegates to CredentialStore) ----------------
    #
    # The active and per-account backup credential stores live in
    # ``CredentialStore`` (credentials.py). The methods below are thin delegators
    # kept so existing call sites (migrations, transfer, models, session, tests)
    # keep working unchanged. The store reads platform / _logger / credentials_dir
    # back off this switcher, but its sticky capability cache and last-active
    # backend live on the store — exposed here as proxy properties so callers that
    # poke them on the switcher (chiefly the test suite) still reach the real state.

    @property
    def _keychain_usable_cache(self) -> bool | None:
        return self._store._keychain_usable_cache

    @_keychain_usable_cache.setter
    def _keychain_usable_cache(self, value: bool | None) -> None:
        self._store._keychain_usable_cache = value

    @property
    def _keychain_disabled_until(self) -> float:
        return self._store._keychain_disabled_until

    @_keychain_disabled_until.setter
    def _keychain_disabled_until(self, value: float) -> None:
        self._store._keychain_disabled_until = value

    @property
    def _last_active_credentials_backend(self) -> str | None:
        return self._store._last_active_credentials_backend

    @_last_active_credentials_backend.setter
    def _last_active_credentials_backend(self, value: str | None) -> None:
        self._store._last_active_credentials_backend = value

    def _kc_call(self, fn, *args):
        return self._store._kc_call(fn, *args)

    def _use_keychain(self) -> bool:
        return self._store._use_keychain()

    def _read_credentials(self) -> str | None:
        return self._store._read_credentials()

    def _read_active_credentials(self) -> ActiveCredentials:
        return self._store._read_active_credentials()

    def _refuse_degraded_capture(self) -> str | None:
        """Refuse to CAPTURE bytes a degraded read produced.

        Both env-var branches of :meth:`_read_capture_credentials` pass
        ``strict_keychain=True`` — an unreadable (not absent) Keychain raises
        rather than silently capturing the plaintext seed, which on macOS may
        be the consumed predecessor because Claude Code rotates keychain-only.

        The DEFAULT path is the most-used one and had no such guard: it reads
        through ``_read_credentials``, which is ``_read_active_credentials()``
        with ``degraded`` discarded. So a locked-keychain ``cswap add``
        captured the possibly-spent fallback into the slot backup, and
        ``add_account`` then cleared the dead-token strike — re-creating on the
        common path exactly the stale-consume this PR exists to prevent.

        Returns the value THIS read produced, so the caller captures those
        exact bytes rather than reading again. A check-read and a separate
        use-read are two independent Keychain reads, and one that answers the
        first and fails the second passes the guard and then captures the
        possibly-stale plaintext fallback anyway.
        """
        active = self._read_active_credentials()
        # A MANAGED API KEY IS NOT OURS TO REFUSE. It has no generation to
        # supersede, and its real door is `--add-token`, which
        # `_reject_live_api_key_capture` names when `add_account` runs it right
        # after this read. Raising here reaches the user with a remedy for a
        # different cause AND hides the one that would work: on a session with
        # no GUI the Keychain does not become readable inside this process, so
        # the correct message is never printed at all.
        if active.degraded and not looks_like_api_key(active.value or ""):
            # SAYS WHAT IS KNOWN IN EVERY ARM. Two of the reachable ones have
            # nothing readable at all, so a message about a readable fallback
            # would be vacuous there. What holds throughout is that a capture
            # taken from a degraded read is either empty or possibly already
            # superseded: with no GUI Claude Code writes the plaintext file
            # itself, and then the fallback IS the live generation.
            raise CredentialReadError(
                "The OAuth Keychain read failed, so a capture now would "
                "either store nothing or store a possibly superseded "
                "generation against this slot. A locked Keychain or a "
                "session with no GUI is the usual cause, and retrying from "
                "a GUI terminal is what clears that one."
            )
        return active.value

    def _read_capture_credentials(self) -> str | None:
        """Read the credential of the profile the environment points at.

        ``add_account`` fills one slot from two reads: the identity out of
        ``.claude.json`` and the credential out of the active store. The active
        store's file backend follows ``CLAUDE_CONFIG_DIR`` (through
        ``get_claude_config_home``), but its macOS Keychain backend is pinned to
        the unsuffixed ``CLAUDE_CODE_KEYCHAIN_SERVICE``. So on macOS the two
        reads land in different profiles and the slot ends up holding one
        account's email against another account's token.

        Read the OAuth credential the way claude resolves it for the same
        environment, so the slot's email and token come from one profile.
        Claude (2.1.220 ``getMacOsKeychainStorageServiceName``/storage-path
        resolution) sources secure storage from ``CLAUDE_SECURESTORAGE_CONFIG_DIR``
        when that is *defined*, else ``CLAUDE_CONFIG_DIR`` — with defined-but-empty
        meaning the *default secure store* (unsuffixed Keychain item,
        ``~/.claude/.credentials.json``). Not the active store: its file backend
        follows ``CLAUDE_CONFIG_DIR``, which may point elsewhere. Identity stays
        on ``CLAUDE_CONFIG_DIR`` either way; only the credential read moves.

        Two fallbacks stay inside that profile. An env var naming the default
        profile means the active store, since a user exporting
        ``CLAUDE_CONFIG_DIR=~/.claude`` may only have the unsuffixed item.
        A managed API key sits outside any OAuth store, and
        :meth:`_reject_live_api_key_capture` still has to answer for one.

        Strict on the keychain: an unreadable (not absent) entry raises
        :class:`CredentialReadError` rather than silently capturing the
        profile's possibly-stale plaintext seed — and rather than reaching the
        fallbacks below, which belong to other stores entirely.

        Read-only. cswap does not write claude's hashed keychain entry — see
        the ``session`` module docstring for why.
        """
        from claude_swap.session import read_config_dir_credentials

        secure_env = os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
        config_dir = os.environ.get("CLAUDE_CONFIG_DIR")

        if secure_env is not None:
            # A defined override names the *only* store claude will read for
            # this environment — defined-but-empty pins the default profile
            # (unsuffixed keychain item, ``~/.claude/.credentials.json``). On
            # a miss claude sees a logged-out environment, so no falling back
            # into the active store: its file backend follows
            # ``CLAUDE_CONFIG_DIR``, and with the two vars diverged that would
            # capture a profile claude is not reading (cross-profile leak).
            creds = read_config_dir_credentials(
                secure_env or str(get_default_claude_config_home()),
                strict_keychain=True,
                keychain_service=CLAUDE_CODE_KEYCHAIN_SERVICE if not secure_env else None,
            )
            if creds:
                return creds
            # The tail below is not a continuation of this branch: it reads
            # ``primaryApiKey`` through ``get_global_config_path()``, which
            # follows ``CLAUDE_CONFIG_DIR``. With the two vars diverged that
            # is the cross-profile capture this branch just refused — and it
            # cannot be reached by the secure profile's OWN key either, since
            # ``read_config_dir_credentials`` is OAuth-only and never looks at
            # ``primaryApiKey``. A miss here is what claude sees: logged out.
            return ""
        elif not config_dir:
            return self._refuse_degraded_capture()
        else:
            creds = read_config_dir_credentials(config_dir, strict_keychain=True)
            if creds:
                return creds
            if _same_directory(Path(config_dir), get_default_claude_config_home()):
                # Safe only on this legacy path: the active store's env-following
                # file backend and the default profile coincide here.
                return self._refuse_degraded_capture()
        # Only this profile's own ``primaryApiKey`` — never the unsuffixed
        # "Claude Code" Keychain item, which belongs to the default profile
        # and would answer for a login that is not the one being added.
        key = (self._read_json(get_global_config_path()) or {}).get("primaryApiKey")
        return key if isinstance(key, str) else ""

    def _write_credentials(self, credentials: str) -> None:
        # The one live writer: a team/enterprise tier would seat every session.
        from claude_swap import pin as _pin

        self._store._write_credentials(_pin.splice_live_tier(self, credentials))

    def _prepare_credentials_for_activation(
        self, target_credentials: str, live_credentials: str | None
    ) -> str:
        """Compose the credential to activate from its two owners.

        The machine-shared OAuth integrations (the ``SHARED_CREDENTIAL_KEYS``
        allowlist, notably ``mcpOAuth``) are frozen in the slot at backup
        time and may hold rotated-out refresh tokens, while the live
        credential's copies are by definition the current generation — so
        for those keys the live credential wins, absence included. Every
        other field the destination slot stored travels with the slot:
        account-bound state such as ``trustedDeviceToken`` — and any field
        cswap does not recognize — must not leak across an account switch.

        When there is no live JSON credential object to take shared fields
        from (fresh machine, or a managed API key is active), the stored
        blob activates unchanged, exactly as before.
        """
        live_shared = shared_credential_fields(live_credentials)
        if live_shared is None:
            return target_credentials
        return merge_shared_credential_fields(target_credentials, live_shared)

    def _uses_file_backup_backend(self) -> bool:
        return self._store._uses_file_backup_backend()

    def _backup_enc_path(self, account_num: str, email: str) -> Path:
        return self._store._backup_enc_path(account_num, email)

    def _write_backup_enc(
        self, account_num: str, email: str, credentials: str,
        *, attributed: bool = False,
    ) -> None:
        """Backend-only write (no session invalidation, no dispatch): used
        to seed a slot's ``.enc`` directly and by the macOS-keyring-to-
        security migration, which must not fall through to a different
        backend. Routes through the same attribution guard as
        ``_write_account_credentials`` so a caller here cannot bypass it —
        pass ``attributed=True`` only with the same independent proof that
        method requires.
        """
        self._refuse_if_peer_shares_grant(account_num, email, credentials, attributed)
        self._store._check_attribution(account_num, email, credentials, attributed)
        self._store._write_backup_enc(account_num, email, credentials)

    def _kc_read_backup(self, account_num: str, email: str) -> str:
        return self._store._kc_read_backup(account_num, email)

    def _kc_write_backup(
        self, account_num: str, email: str, credentials: str,
        *, attributed: bool = False,
    ) -> None:
        """Backend-only write (no session invalidation, no dispatch): see
        ``_write_backup_enc``, same guard and same reason it exists."""
        self._refuse_if_peer_shares_grant(account_num, email, credentials, attributed)
        self._store._check_attribution(account_num, email, credentials, attributed)
        self._store._kc_write_backup(account_num, email, credentials)

    def _refuse_if_peer_shares_grant(
        self, account_num: str, email: str, credentials: str, attributed: bool,
    ) -> None:
        """Refuse a write that would leave two slots holding the same
        single-use refresh grant -- the precondition for the fan-out
        double-spend: two slots each POST the same grant, one wins, the
        other's lineage dies and forces a re-login inside its own grant's
        window. Closes the write-time path that CREATES a new
        duplicate; it does not by itself retire the consume gate's lock (an
        attributed=True write -- the same login added under a second org,
        for one -- can still leave a peer holding matching bytes, since
        ``attributed`` attests IDENTITY, never NON-DUPLICATION).

        Scoped to the ``sha256:`` fingerprint arm only. ``sha256-full:`` is
        a raw setup-token with no ``refreshToken``, and one pasted into two
        slots on purpose is a SUPPORTED shape, not this defect --
        ``add_account_from_token`` itself always writes ``attributed=True``
        and never reaches this arm either way; what it exempts is the two
        unattributed writers below that could otherwise re-refuse an
        already-duplicated setup-token account.

        Skipped whenever ``attributed`` is True: every ``attributed=True``
        call site already independently verified this write's identity, and
        several of them (a slot swap, a relocate) legitimately hold the same
        bytes in two slots for the instant between the two halves of a move.
        By the same token every write on the consume gate's fan-out
        (``_consume_backup_grant_locked``, ``_fetch_active_usage``) is
        always attributed=True, so this guard costs it nothing -- the only
        payers are the rare unattributed writes (a switch's own-family
        resync, the pin's session-bootstrap seam), each an O(other slots)
        read, never a network call.

        Reads each peer with ``_read_account_credentials_direct`` -- this
        slot's own key, never a renumber-fallback sweep for
        the same email under a different slot (see
        ``_check_attribution``'s docstring) -- and refuses on a peer whose
        backup could not be read at all, the same fail-closed rule
        ``_check_attribution`` already applies to THIS slot's own prior
        state: unreadable is "cannot verify", which refuses like a
        mismatch, never "empty", which would permit like an absent slot.
        """
        # ponytail: refuses the write that would CREATE a new duplicate, not
        # a backfill scan for one already on disk before this guard existed
        # -- a census finding no existing duplicate across the managed
        # accounts is what makes that ceiling acceptable today.
        if attributed:
            return
        fp = oauth.credential_fingerprint(credentials)
        if not fp or not fp.startswith("sha256:"):
            return
        own_failed: list = []
        own_creds = self._store._read_account_credentials_direct(
            account_num, email, own_failed
        )
        if own_creds and oauth.credential_fingerprint(own_creds) == fp:
            # This slot's own stored backup already carries this exact
            # fingerprint -- an own-family resync writing back what the
            # slot already held creates no NEW duplicate, even if a peer
            # also shares it from before this guard existed.
            return
        data = self._get_sequence_data() or {}
        for num in data.get("sequence", []):
            peer_num = str(num)
            if peer_num == str(account_num):
                continue
            peer_email = data.get("accounts", {}).get(peer_num, {}).get(
                "email", "unknown"
            )
            failed: list = []
            peer_creds = self._store._read_account_credentials_direct(
                peer_num, peer_email, failed
            )
            if bool(failed) and not peer_creds:
                self._logger.error(
                    "Refusing to write Account-%s-%s's backup: Account-%s's "
                    "own backup could not be read to verify it does not "
                    "already hold this grant. Retry once it is readable.",
                    account_num, email, peer_num,
                )
                raise CredentialWriteError(
                    f"Refusing write into Account-{account_num} ({email}): "
                    f"Account-{peer_num}'s backup is unreadable, so it "
                    "cannot be ruled out as already holding this grant"
                )
            if peer_creds and oauth.credential_fingerprint(peer_creds) == fp:
                self._logger.error(
                    "Refusing to write Account-%s-%s's backup: Account-%s "
                    "already holds this exact refresh grant, and writing it "
                    "here too would let both slots race to spend it once. "
                    "Log in fresh for one of them: cswap add --slot %s",
                    account_num, email, peer_num, account_num,
                )
                raise CredentialWriteError(
                    f"Refusing write into Account-{account_num} ({email}): "
                    f"Account-{peer_num} already holds this refresh grant"
                )

    def _delete_backup_keychain_quiet(self, account_num: str, email: str) -> None:
        self._store._delete_backup_keychain_quiet(account_num, email)

    def _post_backup_write(self, account_num: str, email: str) -> None:
        """Invalidate the slot's session profile after backup credentials change.

        Called only for a write that left the profile behind (see
        ``_write_account_credentials``).

        Backup credentials changed (re-login via --add-account, --add-token,
        import, switch backing up, or a usage-refresh rotation): a session profile
        seeded from the old credentials may now hold a stale or rotated-out token
        that still passes the local reuse check. Drop the profile's credential
        material so the next `cswap run` re-bootstraps from this fresh backup
        (history is preserved). A LIVE session keeps its own copy untouched — claude
        manages it; pulling credentials out from under a running process would be
        worse than the drift caveat — but gets a stale marker so setup_session
        re-bootstraps it once it is no longer live.
        """
        if self._live_session_pids(account_num, email):
            from claude_swap.session import mark_session_stale

            if not mark_session_stale(self._session_dir(account_num, email)):
                self._logger.error(
                    "Account %s's backup credentials changed but its live "
                    "session profile could not be marked stale; it may keep "
                    "serving the superseded generation once it exits.",
                    account_num,
                )
        else:
            self._invalidate_session_credentials(account_num, email)

    def _read_account_credentials(
        self, account_num: str, email: str, *, cached: bool = False
    ) -> str:
        return self._store._read_account_credentials(account_num, email, cached=cached)

    def _roster_lists(self, account_num: str | int) -> bool:
        """Whether the roster lists the slot. A slot it lacks is fresh: bytes at
        its key are an orphan's. True when it cannot be read: the write must land."""
        try:
            data = self._get_sequence_data()
        except (ConfigError, OSError):
            return True
        accounts = (data or {}).get("accounts", {})
        return not isinstance(accounts, dict) or str(account_num) in accounts

    def _keep_slot_tier(
        self, account_num: str, previous: str, credentials: str
    ) -> str:
        """``credentials`` keeping the team or enterprise tier of ``previous``,
        the slot's stored backup. The roster is asked only when that changes the
        bytes, and a slot it does not list keeps nothing."""
        from claude_swap import pin as _pin

        carried = _pin.keep_slot_tier(previous, credentials)
        if carried != credentials and self._roster_lists(account_num):
            return carried
        return credentials

    def _write_account_credentials(
        self, account_num: str, email: str, credentials: str,
        *, attributed: bool = False, keep_tier: bool = True,
    ) -> None:
        """Write account credentials to backup, then invalidate the slot's
        session profile when the write left it behind.

        The profile is behind only when the backup now holds a refresh token
        the profile does not: a new sign-in was stored, or the stored login
        was refreshed. Two writes therefore leave the profile's login alone:

        - One that keeps the backup's refresh token: the same bytes again, or
          a new access token for the same login. The profile is no further
          behind than it was, and a stale marker it already has stays.
        - One that gives the backup the refresh token the profile holds. The
          backup caught up with the profile, so a stale marker an earlier
          write left is cleared.

        Invalidating on either would discard a profile that is level with the
        backup or ahead of it. A running claude refreshes inside its profile,
        so once it has, a profile marked stale by such a write holds the only
        valid generation of the login, and the next ``cswap run`` would drop
        it and seed the profile from a spent refresh token.

        Neither case is assumed from a failed read. A previous backup that
        cannot be read counts as changed. The profile's login is read
        strictly: with its Keychain item unreadable, the plaintext seed beside
        it may be older than the login claude holds, so it is no evidence
        that the profile is level with the backup.

        ``attributed`` is passed straight through to the store's own
        attribution guard (``CredentialStore._write_account_credentials``):
        pass it only when THIS call site has independently established that
        ``credentials`` belongs to ``(account_num, email)`` (a uuid-verified
        identity resolution, or a structural move/rotation of that same
        account's own record) — never as a blanket default. See the store
        method's docstring for what the guard refuses without it.

        ``keep_tier`` lets the key's stored team/enterprise tier stand against a
        non-seat one. Pass False when ``credentials`` is not that key's own login
        read back (a swap, a move, a swap's rollback, a fresh sign-in, an import):
        the key may hold another account's backup (two slots can share an email),
        whose tier says nothing about it.

        The store performs the pure write and raises on failure *before* returning,
        so ``_post_backup_write`` (the session-invalidation chokepoint) runs at
        most once and only after a successful write.

        PAST THE STORE WRITE, NOTHING MAY RAISE. The write ADVANCES the slot,
        and every caller reads an exception from this method as "the persist
        failed" — so a raise here reports a failure for a slot that holds the
        new credential. At the post-POST call site that is worse than losing
        the invalidation: the grant is already spent, the handler stashes a
        "successor" byte-identical to what the store now holds, and a
        successful refresh is demoted to ``transient`` (measured: the tick then
        emits "could not freshen any candidate (network?)" forever over a
        healthy slot, and ``cswap run`` prints "Could not refresh the token").

        So the invalidation is contained, and its failure LEAVES THE MARKER
        instead. That is not a downgrade: a profile whose access token is still
        unexpired passes the local reuse check, so simply skipping the
        invalidation would let it keep serving a superseded generation until it
        expires. ``STALE_MARKER`` is what forces the re-bootstrap regardless,
        and it is the same mechanism the live-session branch already relies on.

        ``OSError``, not ``Exception``. EACCES on the session dir and a
        read-only mount is the whole fault list above, and both are
        ``OSError``; the suite's own real-store guard is deliberately NOT an
        ``OSError`` subclass (``tests/conftest.py``) so that no containment in
        this codebase can hide a write into the REAL store. Widening this to
        ``Exception`` disarmed exactly that guard for every write routing
        through here.
        """
        self._refuse_if_peer_shares_grant(account_num, email, credentials, attributed)
        from claude_swap import pin as _pin

        credentials = _pin.without_pinned_ids(self, credentials)
        previous, previous_unreadable = self._read_account_credentials_ex(
            account_num, email
        )
        if keep_tier:
            credentials = self._keep_slot_tier(account_num, previous, credentials)
        written = oauth.credential_fingerprint(credentials)
        keeps_refresh_token = (
            bool(previous)
            and not previous_unreadable
            and oauth.credential_fingerprint(previous) == written
        )
        self._store._write_account_credentials(
            account_num, email, credentials, attributed=attributed
        )
        if keeps_refresh_token:
            return
        try:
            from claude_swap.session import (
                clear_session_stale,
                read_config_dir_credentials,
            )

            session_dir = self._session_dir(account_num, email)
            try:
                profile = read_config_dir_credentials(
                    str(session_dir), strict_keychain=True
                )
            except CredentialReadError:
                profile = None
            if profile and oauth.credential_fingerprint(profile) == written:
                clear_session_stale(session_dir)
                return
            self._post_backup_write(account_num, email)
        except OSError:
            from claude_swap.session import mark_session_stale

            if mark_session_stale(self._session_dir(account_num, email)):
                self._logger.warning(
                    "Stored account %s's credential but could not invalidate "
                    "its session profile; marked it stale so the next run "
                    "re-bootstraps.", account_num, exc_info=True,
                )
            else:
                # Nothing recorded the superseded profile: the marker is what
                # forces the re-bootstrap, and the local reuse check cannot
                # see a revoked-but-unexpired token. Say so at ERROR rather
                # than let a silent warning imply the fallback worked.
                self._logger.error(
                    "Stored account %s's credential but could NOT invalidate "
                    "its session profile OR mark it stale; the profile may "
                    "keep serving the superseded generation until its token "
                    "expires.", account_num, exc_info=True,
                )

    def _delete_account_credentials(self, account_num: str, email: str) -> None:
        self._store._delete_account_credentials(account_num, email)

    def _delete_account_credentials_strict(self, account_num: str, email: str) -> None:
        """Pre-commit clear that raises when the key still reads non-empty."""
        self._store.delete_account_credentials_strict(account_num, email)

    def _delete_account_files(self, account_num: str, email: str) -> None:
        """Delete all backup files for an account (credentials + config).

        Single chokepoint for every path that removes or displaces a slot
        (remove_account, add_account/add_token slot overwrite & migration):
        refuses while a session-mode claude is live against the slot, and
        removes the slot's session profile alongside the backups so a stale
        profile can never outlive its account.

        Raises:
            SessionError: a live session-mode instance is using this account.
        """
        self._ensure_no_live_session(account_num, email, "the operation")
        self._delete_account_credentials(account_num, email)
        config_file = self.configs_dir / f".claude-config-{account_num}-{email}.json"
        if config_file.exists():
            config_file.unlink()
        self._delete_session_profile(account_num, email)

    def _prune_mappings(self, email: str, org_uuid: str) -> None:
        """Drop directory mappings for an identity that no longer has a slot.

        Called wherever an identity leaves the account table for good
        (remove_account, add_account/add_token slot overwrite). Slot
        *migration* and --import --force keep the (email, org) identity that
        mappings are keyed by, so they need no pruning.
        """
        from claude_swap.mappings import MappingStore

        pruned = MappingStore(self.backup_dir).prune_account(email, org_uuid or "")
        if pruned:
            print(dimmed(f"Removed {pruned} directory mapping(s) for this account"))

    def _read_account_config(self, account_num: str, email: str) -> str:
        """Read account config from backup."""
        config_file = self.configs_dir / f".claude-config-{account_num}-{email}.json"
        if config_file.exists():
            return config_file.read_text(encoding="utf-8")
        return ""

    def _account_is_switchable(self, account_num: str) -> bool:
        """Whether a slot has both stored credentials and config backups.

        Used by switch() and switch_to() to decide whether a target slot can
        be activated without re-adding the account. Tolerates stale sequence
        entries that reference a removed account record.
        """
        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(str(account_num))
        if not record:
            return False
        email = record.get("email", "")
        # Eligibility only (the snapshot's `switchable` flag, rotation
        # candidates): served from the display read cache. Every activation
        # path re-reads the backup fresh before using it.
        if not self._read_account_credentials(str(account_num), email, cached=True):
            return False
        if not self._read_account_config(str(account_num), email):
            return False
        return True

    def _config_naming_slot(
        self, config: str, account_num: str, email: str
    ) -> str:
        """`config` with its `oauthAccount` set to the slot's own identity.

        The inverse of the pin splice, for the moment a live config is
        archived as a slot's backup. Returns the input unchanged on any
        doubt — a backup that is merely stale beats one this could not parse.
        """
        try:
            data = json.loads(config)
            if not isinstance(data, dict) or "oauthAccount" not in data:
                return config
            # THE ROSTER FIRST, and this order is the whole correctness of
            # the repair. Asking the slot's STORED config who it belongs to
            # trusts a file that may already carry the pin: measured on a real
            # backup, the lookup returned the pin, decided it already matched,
            # and changed nothing. The roster is the index of which slot is
            # whose; the stored config is only a fallback for a slot the
            # roster has not caught up with.
            row = (self._get_sequence_data() or {}).get(
                "accounts", {}).get(str(account_num)) or {}
            slot_email = row.get("email")
            here = data["oauthAccount"]
            # ALREADY OURS — LEAVE EVERY FIELD ALONE. Anything built from the
            # roster is still a PARTIAL identity — it carries the uuid, the org
            # and a name, while a real one also carries
            # `organizationName`, `organizationRole` and `displayName`, and
            # Claude Code identifies an account by the uuid. Comparing the
            # whole dict to the synthesis can never be equal, so without this
            # the rewrite fired on EVERY switch, pin or no pin, and the loss
            # outlives the pin: nothing rewrites a backup afterwards.
            slot_org = row.get("organizationUuid", "") or ""
            if isinstance(here, dict) and slot_email and \
                    here.get("emailAddress") == slot_email and \
                    (here.get("organizationUuid") or "") == slot_org:
                return config
            own = None
            if slot_email:
                # It names someone else. The stored backup is the only place a
                # FULL identity for this slot exists; the roster is the
                # fallback when there is none.
                stored = self._read_account_config(account_num, email)
                if stored:
                    # ITS OWN GUARD. This parse sits inside the function-wide
                    # try, so a torn backup raised and the bare except handed
                    # the config back UNCHANGED — under a pin, archiving the
                    # pin. A bad backup must cost the full identity, not the
                    # repair.
                    try:
                        _parsed = json.loads(stored)
                    except (ValueError, TypeError):
                        _parsed = None
                    kept = (_parsed.get("oauthAccount")
                            if isinstance(_parsed, dict) else None)
                    # THE COMPOSITE. A backup that names the right address in
                    # the wrong org is another slot's, or the pin's.
                    if isinstance(kept, dict) and \
                            kept.get("emailAddress") == slot_email and \
                            (kept.get("organizationUuid") or "") == slot_org:
                        own = kept
                if own is None:
                    # THE UUID IS IN THE ROSTER ROW, so do not synthesise an
                    # identity without it. Claude Code identifies an account by
                    # `accountUuid` and compares a stored bridge pointer
                    # against it; a backup written with only the two keys hands
                    # a later switch a config CC cannot compare, and nothing
                    # rewrites a backup afterwards. `pin.identity_for_config`
                    # already reads `row["uuid"]` for exactly this reason.
                    own = {"emailAddress": slot_email,
                           "organizationUuid": slot_org}
                    if row.get("uuid"):
                        own["accountUuid"] = row["uuid"]
                    if row.get("organizationName"):
                        own["organizationName"] = row["organizationName"]
            else:
                stored = self._read_account_config(account_num, email)
                if stored:
                    try:
                        _parsed = json.loads(stored)
                    except (ValueError, TypeError):
                        _parsed = None
                    own = (_parsed.get("oauthAccount")
                           if isinstance(_parsed, dict) else None)
            if not isinstance(own, dict) or not own:
                return config
            if here == own:
                return config
            data["oauthAccount"] = own
            return json.dumps(data)
        except Exception:  # noqa: BLE001 — never block a switch
            return config

    def _write_account_config(
        self, account_num: str, email: str, config: str
    ) -> None:
        """Write account config to backup."""
        config_file = self.configs_dir / f".claude-config-{account_num}-{email}.json"
        # Atomic: a torn backup config is a broken future restore.
        atomic_write_text(config_file, config)

    # -- public accessors for session mode (claude_swap.session) ---------

    def resolve_account(self, identifier: str) -> tuple[str, str, str]:
        """Resolve NUM|EMAIL to (account_num, email, organizationUuid).

        Unlike switch_to/remove_account, ambiguity is a hard error rather
        than an interactive prompt: session mode ends in an exec, so callers
        need a deterministic resolution.

        The slot number and the record come from one read of the account
        list. Read separately, a swap or move in another process between the
        two reads would pair one account's slot number with another
        account's email and organisation.

        Raises:
            AccountNotFoundError: identifier doesn't match any account.
            ConfigError: email matches multiple accounts.
        """
        data = self._get_sequence_data_migrated() or {}
        account_num = self._resolve_account_identifier(identifier, data)
        if not account_num:
            raise AccountNotFoundError(
                f"No account found with identifier: {identifier}"
            )
        record = data.get("accounts", {}).get(account_num)
        if not record:
            raise AccountNotFoundError(f"Account-{account_num} does not exist")
        return (
            account_num,
            record.get("email", ""),
            record.get("organizationUuid", "") or "",
        )

    def set_alias(self, identifier: str, alias: str) -> tuple[str, str]:
        """Set (or rename) the alias for the account matching identifier.

        ``identifier`` is a slot number, email, or existing alias (so a
        typo'd alias can be corrected with ``cswap alias <old> <new>`` as
        well as by number/email). Returns ``(account_num, normalized_alias)``.

        Raises:
            AccountNotFoundError: identifier doesn't match any account.
            ValidationError: alias format is invalid.
            ConfigError: the normalized alias is already used by another account.
        """
        self._refuse_session_shell()
        try:
            normalized = normalize_alias(alias)
        except ValueError as e:
            raise ValidationError(str(e)) from e

        self._get_sequence_data_migrated()
        account_num = self._resolve_account_identifier(identifier)
        if not account_num:
            raise AccountNotFoundError(
                f"No account found with identifier: {identifier}"
            )
        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(account_num)
        if not record:
            raise AccountNotFoundError(f"Account-{account_num} does not exist")

        conflict = self._alias_in_use(normalized, exclude_num=account_num)
        if conflict is not None:
            raise ConfigError(f"Alias '{normalized}' is already used by account {conflict}")

        record["alias"] = normalized
        data["lastUpdated"] = get_timestamp()
        self._write_json(self.sequence_file, data)
        return account_num, normalized

    def unset_alias(self, identifier: str) -> str:
        """Clear the alias for the account matching identifier.

        Returns the account number. Idempotent: clearing an already-unset
        alias succeeds silently (no error), matching ``cswap config unset``'s
        posture of "the end state is what you asked for".

        Raises:
            AccountNotFoundError: identifier doesn't match any account.
        """
        self._refuse_session_shell()
        self._get_sequence_data_migrated()
        account_num = self._resolve_account_identifier(identifier)
        if not account_num:
            raise AccountNotFoundError(
                f"No account found with identifier: {identifier}"
            )
        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(account_num)
        if not record:
            raise AccountNotFoundError(f"Account-{account_num} does not exist")

        if "alias" in record:
            del record["alias"]
            data["lastUpdated"] = get_timestamp()
            self._write_json(self.sequence_file, data)
        return account_num

    def list_aliases(self) -> list[tuple[str, str, str]]:
        """Every set alias as ``(account_num, alias, email)``, slot-number order."""
        data = self._get_sequence_data_migrated()
        accounts = (data or {}).get("accounts", {})
        rows = [
            (num, acc.get("alias"), acc.get("email", ""))
            for num, acc in accounts.items()
            if acc.get("alias")
        ]
        return sorted(rows, key=lambda r: int(r[0]))

    def swap_accounts(self, first: str, second: str) -> tuple[str, str]:
        """Exchange two accounts' slot numbers (list order / numeric targets).

        Everything keyed by the slot number moves with the swap: the
        sequence records (including aliases, which belong to the account),
        the per-slot credential and config backups, membership in
        ``sequence`` (kept sorted, so rotation and ``cswap list`` order
        follow the new numbers), ``activeAccountNumber``, and each slot's
        session profile directory (history preserved). Directory mappings key on
        (email, org) and are unaffected. Usage-cache rows key on the slot
        number but carry the account identity, so a swapped row fails the
        identity check and self-heals on the next poll. Auto-switch
        quarantine entries also key on the slot number and are not moved,
        but self-heal on the next pass: the stale entry fails its
        email/fingerprint check and is released, and a dead account under
        its new number is re-caught by freshen-before-activate.

        The whole resolve-validate-mutate span runs under the account lock
        (like switch and the usage-refresh persist). The ``sequence.json``
        write is the commit point: a failure before it rolls both slots back
        (via durable staged copies when the backup keys overlap), and after
        it only best-effort cleanup of stale keys remains.

        Returns the two resolved slot numbers ``(first_num, second_num)``.
        """
        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        # Local I/O only from here on, so the account lock can span the whole
        # resolve-validate-mutate sequence — a concurrent switch or usage-
        # refresh persist (which take the same lock) can never interleave
        # with the relocation.
        self._refuse_session_shell()
        with FileLock(self.lock_file):
            return self._swap_accounts_locked(first, second)

    def _read_backup_or_abort(self, account_num: str, email: str) -> str:
        """Backup read for swap/move's pre-mutation snapshot; raises on an
        unreadable (not absent) backup.

        Nothing has moved yet at the call sites, so an unreadable verdict
        aborts here rather than committing a swap/move that silently drops
        the slot's live refresh token in favor of an empty destination.

        A login that an earlier refresh got and could not save is adopted
        into the backup first (``_adopt_stashed_successor``). It is set aside
        under the slot number, which the caller is about to change, and the
        backup it replaces holds a refresh token that is already spent. When
        the set-aside logins cannot be read, that aborts as well.
        """
        creds, unreadable = self._read_account_credentials_ex(account_num, email)
        if unreadable:
            raise ConfigError(
                f"Account-{account_num}'s stored credential could not be "
                "read (keychain unavailable?); nothing was changed. Retry "
                "once it is readable again."
            )
        try:
            adopted = self._adopt_stashed_successor(account_num, email, creds)
        except CredentialReadError as e:
            raise ConfigError(
                "The logins set aside by earlier refreshes could not be read, "
                f"so whether Account-{account_num} has a newer login waiting "
                "cannot be told. Nothing was changed. Retry once they are "
                "readable again, or see `cswap unclaimed`."
            ) from e
        return adopted or creds

    def _ensure_no_refresh_in_flight(self, account_num: str, action: str) -> None:
        """Refuse a swap or move while the slot's stored login is being
        refreshed. The caller holds ``self.lock_file``.

        A refresh saves the login it gets back under the slot number it
        started with, and only while that slot still stores the login it
        sent (``consume_backup_grant``). After a swap or move in between,
        the slot is empty or stores another account's login. The new login
        is then set aside for the old number, where no later pass adopts
        it, and the account's new slot keeps a refresh token that is
        already spent.

        A refresh holds the slot's consume lock from before it reads the
        stored login until it has dealt with the reply, and it reads under
        ``self.lock_file``. With ``self.lock_file`` held here, a free consume
        lock therefore means no refresh has read the login it will send: one
        that starts now reads the slot only after the relocation. The lock
        is tried once and released, never waited for, because a refresh that
        holds it needs ``self.lock_file`` to finish.

        A lock file that cannot be opened refuses too: it says nothing about
        whether a refresh holds the lock.
        """
        consume_lock = FileLock(self.credentials_dir / f".consume-{account_num}.lock")
        try:
            free = consume_lock.acquire(timeout=0)
        except OSError as e:
            raise ConfigError(
                f"Account-{account_num}'s refresh lock could not be opened "
                f"({e.strerror or e}), so whether its stored login is being "
                "refreshed cannot be told. Nothing was changed."
            ) from e
        if not free:
            raise LockError(
                f"Account-{account_num}'s stored login is being refreshed "
                f"right now. Nothing was changed; retry {action} in a moment."
            )
        consume_lock.release()

    def _swap_accounts_locked(self, first: str, second: str) -> tuple[str, str]:
        """Body of :meth:`swap_accounts`; the caller holds ``self.lock_file``.

        Split out so ``move_account`` can resolve identifiers and dispatch
        inside one lock acquisition (FileLock is non-reentrant): a slot
        number resolved outside the lock could be renumbered by a concurrent
        swap/move and target the wrong account.
        """
        self._get_sequence_data_migrated()

        num_a = self._resolve_account_identifier(first)
        if not num_a:
            raise AccountNotFoundError(f"No account found with identifier: {first}")
        num_b = self._resolve_account_identifier(second)
        if not num_b:
            raise AccountNotFoundError(f"No account found with identifier: {second}")
        if num_a == num_b:
            raise ValidationError("Cannot swap an account with itself")

        data = self._get_sequence_data() or {}
        record_a = data.get("accounts", {}).get(num_a)
        record_b = data.get("accounts", {}).get(num_b)
        if not record_a:
            raise AccountNotFoundError(f"Account-{num_a} does not exist")
        if not record_b:
            raise AccountNotFoundError(f"Account-{num_b} does not exist")

        email_a = record_a.get("email", "")
        email_b = record_b.get("email", "")

        # Backups and session profiles are keyed by (slot, email); relocating
        # them under a live session-mode claude would pull state out from
        # under a running process.
        self._ensure_no_live_session(num_a, email_a, "--swap-accounts")
        self._ensure_no_live_session(num_b, email_b, "--swap-accounts")
        self._ensure_no_refresh_in_flight(num_a, "--swap-accounts")
        self._ensure_no_refresh_in_flight(num_b, "--swap-accounts")

        # A profile that rotated past its backup advances the backup first:
        # the backup is what moves, and the profile's Keychain item is deleted
        # with the old slot key (see _adopt_before_relocation).
        org_a = record_a.get("organizationUuid", "") or ""
        org_b = record_b.get("organizationUuid", "") or ""
        self._adopt_before_relocation(num_a, email_a, org_a, "--swap-accounts")
        self._adopt_before_relocation(num_b, email_b, org_b, "--swap-accounts")

        # Read both slots' backup material up front so a read failure aborts
        # before anything has been moved. Missing material reads as "" (an
        # api-key or never-backed-up slot) and stays missing after the swap
        # — but the plain reader answers that same "" for a backup that
        # EXISTS and simply could not be read right now (locked Keychain,
        # a permission glitch). See _read_backup_or_abort.
        creds_a = self._read_backup_or_abort(num_a, email_a)
        creds_b = self._read_backup_or_abort(num_b, email_b)
        config_a = self._read_account_config(num_a, email_a)
        config_b = self._read_account_config(num_b, email_b)

        staging: dict[str, Path] = {}
        try:
            if email_a == email_b:
                # Same email: the two slots' backup keys fully overlap, so
                # every write below overwrites the other account's material.
                # Park durable copies first — a failure mid-write can then
                # never leave a credential existing only in this process's
                # memory. (Staging fails -> abort before anything changed.)
                staging = self._stage_overlap_material(
                    {num_a: (creds_a, config_a), num_b: (creds_b, config_b)}
                )

            # Move each session profile to its owner's new slot key. When both
            # accounts share an email the two paths swap directly, so stage the
            # first through a temporary name.
            self._swap_session_dirs(num_a, email_a, num_b, email_b)

            # Set each destination key to its owner's exact state: write
            # material that exists, actively clear what doesn't. An empty
            # source must never leave the destination serving leftover
            # material — the other account's (same-email overlap, where no
            # separate old-key cleanup runs) or a stale file leaked by an
            # earlier crash. The old keys are cleared only after the commit
            # below, so the records never point at missing material.
            # attributed=True: `creds_a`/`creds_b` were each just read from
            # their OWN account's current slot (`num_a, email_a` /
            # `num_b, email_b`) a few lines up under this same lock — a
            # renumber of an account's own material, never another
            # account's bytes.
            if creds_a:
                self._write_account_credentials(
                    num_b, email_a, creds_a, attributed=True, keep_tier=False
                )
            else:
                self._delete_account_credentials_strict(num_b, email_a)
            if config_a:
                self._write_account_config(num_b, email_a, config_a)
            else:
                self._delete_config_backup(num_b, email_a)
            if creds_b:
                self._write_account_credentials(
                    num_a, email_b, creds_b, attributed=True, keep_tier=False
                )
            else:
                self._delete_account_credentials_strict(num_a, email_b)
            if config_b:
                self._write_account_config(num_a, email_b, config_b)
            else:
                self._delete_config_backup(num_a, email_b)

            data["accounts"][num_a], data["accounts"][num_b] = record_b, record_a
            int_a, int_b = int(num_a), int(num_b)
            # Renumber, then sort: sequence is kept sorted everywhere (add
            # sorts on insert), so rotation and list order follow the new
            # slot numbers instead of preserving the old visual positions.
            data["sequence"] = [
                int_b if n == int_a else int_a if n == int_b else n
                for n in data.get("sequence", [])
            ]
            data["sequence"].sort()
            active = data.get("activeAccountNumber")
            if active == int_a:
                data["activeAccountNumber"] = int_b
            elif active == int_b:
                data["activeAccountNumber"] = int_a
            data["lastUpdated"] = get_timestamp()
            # The commit point: _write_json's rename publishes the swap.
            self._write_json(self.sequence_file, data)
        except BaseException:
            self._rollback_swap(
                num_a, email_a, creds_a, config_a,
                num_b, email_b, creds_b, config_b,
                staging,
            )
            raise

        # Post-commit cleanup, all best-effort: the records already reference
        # the new keys only. A failure here leaks a stale file, never a wrong
        # read — logged loudly because a stale key under a freed slot would
        # poison a future same-email account landing on that number.
        if email_a != email_b:
            for num, email in ((num_a, email_a), (num_b, email_b)):
                try:
                    self._delete_account_files(num, email)
                except Exception as e:
                    self._logger.error(
                        f"Stale backup left under old key {num} ({email}): {e}"
                    )
        # The .prev generations retained while writing the destination keys
        # hold the displaced material — another account's credential (or a
        # stale one) that recovery must never resurrect onto the key's new
        # owner. Cleared destinations already dropped theirs.
        if creds_a:
            self._store.delete_previous_backup(num_b, email_a)
        if creds_b:
            self._store.delete_previous_backup(num_a, email_b)
        self._discard_staging(staging)

        self._logger.info(
            f"Swapped slots: {num_a} ({email_a}) <-> {num_b} ({email_b})"
        )
        return num_a, num_b

    def _delete_config_backup(self, account_num: str, email: str) -> None:
        """Delete one slot key's config backup file, if present.

        Unconditional unlink: ``exists()`` returns False on an inaccessible
        directory, which would fail open in the required-clear paths.
        Missing is fine (``missing_ok``); permission/I/O errors propagate —
        every caller either needs the abort (write-or-clear) or already
        wraps and counts the failure (rollback, stray cleanup).
        """
        config_file = self.configs_dir / f".claude-config-{account_num}-{email}.json"
        config_file.unlink(missing_ok=True)

    def _discard_staging(self, staging: dict[str, Path]) -> None:
        """Remove staged pre-swap copies, telling the user about survivors.

        A staging file that cannot be removed holds plaintext credentials, so
        a silent leak is not acceptable — and a leftover also blocks the next
        same-email swap (staging refuses to overwrite existing files).
        """
        for path in staging.values():
            try:
                # missing_ok: a claim the create never reached holds nothing.
                path.unlink(missing_ok=True)
            except OSError as e:
                self._logger.error(f"Could not remove swap staging copy: {e}")
                warning(
                    f"Could not remove swap staging file {path} — it holds "
                    f"pre-swap credentials; please delete it manually."
                )

    def _stage_overlap_material(
        self, material: dict[str, tuple[str, str]]
    ) -> dict[str, Path]:
        """Park slots' backup material in temp files before overlapping writes.

        Used by same-email swaps, where each slot's write destroys the other
        slot's stored material. File-based on every platform — durability
        across a process death is the point, so the files (0600 from
        creation, in the credentials directory, normally alive for
        milliseconds) are created with ``O_EXCL`` and never overwrite an
        existing staging file: a leftover from an interrupted swap may be
        the only surviving copy of a credential, so the swap refuses and
        points at it instead of retrying over it. A failure *here* aborts
        the swap before anything has been overwritten.

        Deliberately NOT built: a manifest-based auto-recovery (a leftover
        cannot cheaply be told apart from post-commit cleanup residue, and
        restoring credentials on a wrong guess is worse than stopping), and
        Keychain-backed staging on macOS (the Keychain is the very backend
        whose mid-write failures this protects against).
        """
        staged: dict[str, Path] = {}
        fd = -1

        def abort() -> None:
            # Remove only what THIS call created -- after closing a descriptor
            # no file object took over: on Windows an open file cannot be
            # unlinked, so the discard would otherwise fail exactly then.
            nonlocal fd
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = -1
            self._discard_staging(staged)

        try:
            for num, (creds, config) in material.items():
                for kind, content in (("creds", creds), ("config", config)):
                    if not content:
                        continue
                    path = self.credentials_dir / f".swap-staging-{kind}-{num}.json"
                    # Claimed BEFORE the create: a signal delivered inside
                    # os.open raises once the file already exists, so a record
                    # made afterwards can miss a file that is there (#268).
                    key = f"{kind}-{num}"
                    staged[key] = path
                    try:
                        fd = os.open(
                            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                        )
                    except FileExistsError:
                        del staged[key]  # not ours: never remove it
                        raise ConfigError(
                            f"Found leftover staging from an interrupted swap: "
                            f"{path}. It holds that slot's pre-swap credentials "
                            f"and may be the only surviving copy. Verify both "
                            f"accounts still work (`cswap list`), then delete "
                            f"the file and retry."
                        )
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fd = -1  # the file object owns the descriptor now
                        fh.write(content)
        except ConfigError:
            # Leftover found.
            abort()
            raise
        except OSError as e:
            abort()
            raise ConfigError(
                f"Could not stage swap material, nothing was changed: {e}"
            )
        except BaseException:
            # A Ctrl-C reaches neither handler above, and the caller never
            # receives the dict to clean up: same policy. A leftover would
            # hold plaintext credentials and wedge the next same-email swap
            # behind the refusal above.
            abort()
            raise
        return staged

    def _swap_session_dirs(
        self, num_a: str, email_a: str, num_b: str, email_b: str
    ) -> None:
        """Exchange two slots' session profile directories, best effort.

        A profile that cannot be moved is not rescued: the caller prunes the
        old slot keys afterwards (``_delete_account_files``, which removes
        session profiles too), and setup_session re-bootstraps a missing
        profile from the relocated backups, so a skipped move costs at most
        that slot's session history.
        """
        dir_a = self._session_dir(num_a, email_a)
        dir_b = self._session_dir(num_b, email_b)
        new_a = self._session_dir(num_b, email_a)  # account A's new home
        new_b = self._session_dir(num_a, email_b)  # account B's new home

        staging = None
        try:
            if dir_a.exists():
                staging = dir_a.with_name(dir_a.name + ".swapping")
                os.replace(dir_a, staging)
            if dir_b.exists() and not new_b.exists():
                os.replace(dir_b, new_b)
            if staging is not None and not new_a.exists():
                os.replace(staging, new_a)
                staging = None
        except OSError as e:
            self._logger.warning(f"Session profile move skipped during swap: {e}")
        finally:
            if staging is not None:
                # Never strand a profile under the staging name.
                try:
                    if not dir_a.exists():
                        os.replace(staging, dir_a)
                except OSError:
                    pass

    def _rollback_swap(
        self,
        num_a: str,
        email_a: str,
        creds_a: str,
        config_a: str,
        num_b: str,
        email_b: str,
        creds_b: str,
        config_b: str,
        staging: dict[str, "Path"],
    ) -> None:
        """Best-effort restore of both slots after a failed swap mutation.

        Runs only before the metadata commit, so restoring means putting the
        *old* keys back. Matters most when the two accounts share an email:
        their backup keys fully overlap, so a half-written swap has already
        overwritten one account's material — and a key whose original was
        empty must go back to empty rather than keep the other account's
        credential. Every step is attempted independently; if any fails, the
        staged pre-swap copies are kept on disk for manual recovery instead
        of being deleted.
        """
        self._logger.error(
            f"Swap {num_a} <-> {num_b} failed mid-write; restoring both slots"
        )
        failures = 0
        # Undo the session-profile exchange (same staging trick, reversed).
        self._swap_session_dirs(num_b, email_a, num_a, email_b)
        overlap = email_a == email_b
        for kind, num, email, original in (
            ("creds", num_a, email_a, creds_a),
            ("config", num_a, email_a, config_a),
            ("creds", num_b, email_b, creds_b),
            ("config", num_b, email_b, config_b),
        ):
            try:
                if original:
                    if kind == "creds":
                        # attributed=True: `original` is exactly this same
                        # (num, email) key's own pre-swap snapshot, read
                        # earlier under this same lock — a restore, not a
                        # cross-account write.
                        self._write_account_credentials(
                            num, email, original, attributed=True, keep_tier=False
                        )
                    else:
                        self._write_account_config(num, email, original)
                elif overlap:
                    # The overlapping key may now hold the *other* account's
                    # material — an originally-empty slot must read empty
                    # again, not serve someone else's credential. Strict: a
                    # suppressed failure here must count as a failure, so
                    # the staged copies are kept and reported.
                    if kind == "creds":
                        self._delete_account_credentials_strict(num, email)
                    else:
                        self._delete_config_backup(num, email)
            except Exception as e:
                failures += 1
                self._logger.error(
                    f"Rollback {kind} restore failed for slot {num}: {e}"
                )
        if email_a != email_b:
            # Drop half-written copies under the new keys; the records still
            # point at the old slots. (When the emails match, the "new" keys
            # are the keys just restored — nothing stale exists.)
            for num, email in ((num_b, email_a), (num_a, email_b)):
                try:
                    self._delete_account_credentials(num, email)
                    self._delete_config_backup(num, email)
                except Exception as e:
                    failures += 1
                    self._logger.error(f"Rollback cleanup failed for slot {num}: {e}")
        if not failures:
            # The restore writes above pushed the half-written material into
            # the keys' retained .prev generations; both keys now hold their
            # exact originals, so those generations are pure contamination.
            # (On a partial rollback everything is left in place — maximum
            # material preserved for manual recovery.)
            for num, email, original in (
                (num_a, email_a, creds_a),
                (num_b, email_b, creds_b),
            ):
                if original:
                    self._store.delete_previous_backup(num, email)
        if staging:
            if failures:
                kept = ", ".join(str(p) for p in staging.values())
                self._logger.error(
                    f"Rollback incomplete — staged pre-swap copies kept for "
                    f"manual recovery: {kept}"
                )
                warning(
                    f"Swap rollback was incomplete; your pre-swap credentials "
                    f"are preserved in: {kept}"
                )
            else:
                self._discard_staging(staging)

    def move_account(self, account: str, target: str) -> tuple[str, str, bool]:
        """Assign ``account`` to slot number ``target`` (the general form of swap).

        ``account`` is any ``NUM|EMAIL|ALIAS``; ``target`` is the destination
        slot number. Three cases:

        - target is the account's current slot -> no-op.
        - target slot is empty -> the account is relocated there and its old
          slot is freed. ``swap`` cannot express this (it needs two accounts).
        - target slot is occupied -> the two accounts trade places, exactly
          like ``swap account <occupant>``; the displaced account takes the
          vacated slot, so nothing is ever lost.

        Slot numbers may be sparse (``remove`` leaves gaps, ``add`` grows from
        the max), so any positive number up to 99 — or the current highest
        slot, if a table already grew past that — is a legal target. The cap
        exists because ``add`` numbers from the max: a stray huge target would
        inflate every future account number.

        Returns ``(source_num, target_num, swapped)`` where ``swapped`` is True
        when an occupant was displaced.
        """
        self._refuse_session_shell()
        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        target = target.strip()
        if not target.isdigit() or int(target) < 1:
            raise ValidationError(
                f"Target slot must be a positive slot number, got: {target!r} "
                f"(use `swap` to trade two accounts by identifier)"
            )
        target = str(int(target))  # normalize "01" -> "1"

        # Resolution and dispatch happen inside the same lock acquisition as
        # the mutation (via the *_locked helpers — FileLock is non-reentrant):
        # a slot number resolved outside the lock could be renumbered by a
        # concurrent swap/move and end up moving the wrong account.
        with FileLock(self.lock_file):
            self._get_sequence_data_migrated()

            num_src = self._resolve_account_identifier(account)
            if not num_src:
                raise AccountNotFoundError(
                    f"No account found with identifier: {account}"
                )

            data = self._get_sequence_data() or {}
            if not data.get("accounts", {}).get(num_src):
                raise AccountNotFoundError(f"Account-{num_src} does not exist")

            # `add` numbers new accounts from the highest slot, so a stray huge
            # target would inflate every future account number.
            max_slot = max(
                (int(n) for n in data.get("accounts", {}) if n.isdigit()), default=0
            )
            cap = max(99, max_slot)
            if int(target) > cap:
                raise ValidationError(
                    f"Target slot {target} is out of range (1-{cap}): new accounts "
                    f"are numbered from the highest slot, so a large target would "
                    f"inflate future account numbers"
                )

            if num_src == target:
                return num_src, target, False

            if data.get("accounts", {}).get(target):
                # Occupied target: trade places, exactly `swap num_src target`.
                self._swap_accounts_locked(num_src, target)
                return num_src, target, True

            self._relocate_locked(num_src, target)
            return num_src, target, False

    def _relocate_locked(self, num_src: str, target: str) -> None:
        """Move one account from ``num_src`` to the empty slot ``target``.

        The caller holds ``self.lock_file``. The one-way counterpart of
        :meth:`_swap_accounts_locked`: everything keyed by the slot number
        (credential and config backups, session profile, membership in
        ``sequence`` — kept sorted — and ``activeAccountNumber``) follows the
        account to its new number, and ``num_src`` is left empty. The caller
        checks ``target`` is unoccupied; it is re-checked here as an
        invariant. No rollback is needed: the ``sequence.json`` write is the
        commit point — before it the old keys are untouched (strays under
        the target key are cleaned on failure), after it only best-effort
        cleanup of the old keys remains.
        """
        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(num_src)
        if not record:
            raise AccountNotFoundError(f"Account-{num_src} does not exist")
        if data.get("accounts", {}).get(target):
            raise ValidationError(
                f"Slot {target} is already occupied — retry the move"
            )
        email = record.get("email", "")

        # Relocating backups/session under a live session-mode claude would
        # pull state out from under a running process.
        self._ensure_no_live_session(num_src, email, "--move-account")
        self._ensure_no_refresh_in_flight(num_src, "--move-account")

        # Same as swap: the backup is what moves, and the profile's Keychain
        # item is deleted with the old slot key, so a profile that rotated
        # past its backup advances the backup first.
        org_uuid = record.get("organizationUuid", "") or ""
        self._adopt_before_relocation(num_src, email, org_uuid, "--move-account")

        # Read backup material up front so a read failure aborts before any
        # move. Missing material reads as "" (api-key or never-backed-up
        # slot) — but the plain reader answers that same "" for a backup
        # that EXISTS and simply could not be read right now. See
        # _read_backup_or_abort.
        creds = self._read_backup_or_abort(num_src, email)
        config = self._read_account_config(num_src, email)

        src_dir = self._session_dir(num_src, email)
        dst_dir = self._session_dir(target, email)
        try:
            # Move the session profile to the account's new slot key, best
            # effort: a profile that cannot be moved is pruned below with the
            # old slot's backups, and setup_session re-bootstraps a missing
            # one from the relocated backups — a skipped move costs at most
            # this slot's history.
            if src_dir.exists() and not dst_dir.exists():
                try:
                    os.replace(src_dir, dst_dir)
                except OSError as e:
                    self._logger.warning(
                        f"Session profile move skipped during move: {e}"
                    )

            # Set the target key to the account's exact state: write material
            # that exists, actively clear what doesn't — an unbacked account
            # must not adopt stale material leaked under the target key by an
            # earlier crash. The old key is cleared only after the commit
            # below, so the records never point at missing material.
            if creds:
                # attributed=True: `creds` is `num_src`'s own material, read
                # a few lines up under this same lock, moving to its new
                # (empty, just-checked) slot number — not another account's.
                self._write_account_credentials(
                    target, email, creds, attributed=True, keep_tier=False
                )
            else:
                self._delete_account_credentials_strict(target, email)
            if config:
                self._write_account_config(target, email, config)
            else:
                self._delete_config_backup(target, email)

            data["accounts"][target] = record
            del data["accounts"][num_src]
            int_src, int_target = int(num_src), int(target)
            # Renumber, then sort: sequence is kept sorted everywhere (add
            # sorts on insert), so rotation and list order follow the new
            # slot number.
            data["sequence"] = [
                int_target if n == int_src else n for n in data.get("sequence", [])
            ]
            data["sequence"].sort()
            if data.get("activeAccountNumber") == int_src:
                data["activeAccountNumber"] = int_target
            data["lastUpdated"] = get_timestamp()
            # The commit point: _write_json's rename publishes the move.
            self._write_json(self.sequence_file, data)
        except BaseException:
            # Pre-commit failure: the records still point at num_src and its
            # keys are untouched — drop any strays written under the target
            # key and put the session profile back, best effort.
            try:
                self._delete_account_credentials(target, email)
                self._delete_config_backup(target, email)
                if dst_dir.exists() and not src_dir.exists():
                    os.replace(dst_dir, src_dir)
            except Exception as e:
                self._logger.error(f"Cleanup after failed move incomplete: {e}")
            raise

        # Post-commit: clear the old keys, best effort — the records now
        # reference the target slot only. _delete_account_files drops the
        # stale (num_src, email) backups and whatever session profile is
        # still under the old key (nothing, unless the move above was
        # skipped). A failure leaks a stale backup under the freed number
        # (logged loudly: it would poison a future same-email account
        # landing on that slot).
        try:
            self._delete_account_files(num_src, email)
        except Exception as e:
            self._logger.error(
                f"Stale backup left under old key {num_src} ({email}): {e}"
            )
        if creds:
            # Any .prev retained while overwriting a stale target key holds
            # that stale material, not this account's history.
            self._store.delete_previous_backup(target, email)

        self._logger.info(f"Moved slot: {num_src} ({email}) -> {target}")

    def slot_for_directory(self, directory: str | Path) -> tuple[str | None, str | None]:
        """Resolve a directory to its mapped account slot.

        Returns (slot, email): (None, None) when no mapping covers the
        directory, (None, email) when a mapping exists but its account was
        removed, and (slot, email) when the mapping resolves.
        """
        slot, email, _ = self.account_for_directory(directory)
        return slot, email

    def account_for_directory(
        self, directory: str | Path
    ) -> tuple[str | None, str | None, str]:
        """Resolve a directory to its mapped account, for `cswap run`.

        Returns (slot, email, organizationUuid): (None, None, "") when no
        mapping covers the directory, (None, email, organizationUuid) when a
        mapping exists but its account was removed, and all three when the
        mapping resolves.

        The email and organisation UUID are what the mapping names. The slot
        is only where that account sat when this was read: a later swap or
        move renumbers it, so a caller that acts on the slot hands the
        identity along with it.
        """
        from claude_swap.mappings import MappingStore

        match = MappingStore(self.backup_dir).resolve(directory)
        if match is None:
            return None, None, ""
        _, entry = match
        email = entry.get("email", "")
        org_uuid = entry.get("organizationUuid", "") or ""
        seq = self._get_sequence_data_migrated() or {}
        slot = self._find_account_slot(seq, email, org_uuid)
        return slot, email, org_uuid

    def list_mappings(self) -> None:
        """Print all directory → account mappings (for `cswap map`)."""
        from claude_swap.mappings import MappingStore

        mappings = MappingStore(self.backup_dir).all()
        if not mappings:
            print(dimmed("No directory mappings yet."))
            print(muted("Map one with: cswap map <NUM|EMAIL> [PATH]"))
            return
        seq = self._get_sequence_data_migrated() or {}
        tag_mode = load_ui_settings(self.backup_dir).org_tag
        emails = [a.get("email", "") for a in seq.get("accounts", {}).values()]
        print(bolded("Directory mappings:"))
        for path in sorted(mappings):
            entry = mappings[path]
            email = entry.get("email", "")
            org_uuid = entry.get("organizationUuid", "") or ""
            slot = self._find_account_slot(seq, email, org_uuid)
            if slot:
                account = seq.get("accounts", {}).get(slot, {})
                tag = self._tag_suffix(
                    tag_mode, emails, email, account.get("organizationName", ""), org_uuid
                )
                print(f"  {path} {dimmed('→')} {slot}: {email}{tag}")
            else:
                print(f"  {path} {dimmed('→')} {email} {muted('(account removed)')}")

    def read_account_credentials(self, account_num: str, email: str) -> str:
        """Public wrapper for session bootstrap. Empty string when missing."""
        return self._read_account_credentials(account_num, email)

    def write_account_credentials(
        self, account_num: str, email: str, credentials: str
    ) -> None:
        """Public wrapper for session bootstrap.

        Takes NO lock: the caller is expected to hold ``self.lock_file``
        already. Never combine with the locking persist callback in
        list_accounts() — FileLock is not re-entrant across instances in one
        process (see the v0.7.3 deadlock history).
        """
        self._write_account_credentials(account_num, email, credentials)

    def read_account_config(self, account_num: str, email: str) -> str:
        """Public wrapper for session bootstrap. Empty string when missing."""
        return self._read_account_config(account_num, email)

    # -- public accessors for the auto-switch engine -----------------------

    def usage_by_account(self) -> dict[str, dict | str | None]:
        """Public wrapper: account number → decision-grade usage value.

        Each value is a usage dict (last-good, trusted while ≤
        ``usage_store.STALE_OK_S`` old), a sentinel string, or ``None``
        (unknown).
        """
        return self._usage_by_account()

    def usage_entries_by_account(
        self, fetch: set[str] | None = None, *, scheduled: bool = False
    ) -> dict[str, UsageEntry]:
        """Store-backed usage entries (ages, errors, poll state) per account.

        ``fetch`` restricts which accounts *may* be fetched this pass (the
        auto engine's scheduler); ``None`` means every stale account is
        eligible (on-demand callers). ``scheduled=True`` preserves valid
        future plans while still allowing due plans to beat the serve TTL.
        """
        accounts_info = self._build_accounts_info()
        return self._collect_usage_entries(
            accounts_info, fetch=fetch, scheduled=scheduled
        )

    def _subscription_store(self) -> subscription.PlanStore:
        return subscription.PlanStore(
            self.backup_dir / "cache" / subscription.PLAN_FILENAME,
            clock=self._usage_store.clock,
        )

    def _stored_subscription_plans(
        self, accounts_info: list[tuple[int, str, str, str, bool, str, str]]
    ) -> dict[str, dict]:
        """Per-slot plan records as stored. Touches no credential or network."""
        records = self._subscription_store().load()
        plans: dict[str, dict] = {}
        for num, email, _org_name, org_uuid, _active, _creds, _alias in accounts_info:
            record = records.get(subscription.identity_key(email, org_uuid))
            if subscription.valid_record(record):
                plans[str(num)] = record
        return plans

    def _plans_for_pass(
        self,
        accounts_info: list[tuple[int, str, str, str, bool, str, str]],
        fetch: set[str] | None,
    ) -> dict[str, dict]:
        """An empty ``fetch`` set means no network eligibility, for plans too."""
        if fetch is not None and not fetch:
            return self._stored_subscription_plans(accounts_info)
        return self._collect_subscription_plans(accounts_info)

    def refresh_subscription_plans(self) -> None:
        """Refresh due plans for surfaces whose snapshots are store-only."""
        self._collect_subscription_plans(self._build_accounts_info())

    def _collect_subscription_plans(
        self, accounts_info: list[tuple[int, str, str, str, bool, str, str]]
    ) -> dict[str, dict]:
        """Per-slot subscription plan record, refreshed on its own clock (#350).

        Independent of the usage collector by construction: its own file, its
        own TTL, and attempted whether or not that slot's usage call just
        succeeded — a slot in usage backoff is exactly the slot whose plan may
        have changed. Only an already-valid access token is used; a due slot
        without one keeps its last record and is retried on the next pass.

        A read that fails, or that belongs to some other account, records when
        it may be repeated and changes nothing else. Network happens here with
        no lock held. Returns only slots that have a usable record, so a slot
        never fetched is simply absent.
        """
        store = self._subscription_store()
        records = store.load()
        accounts = (self._get_sequence_data() or {}).get("accounts", {})
        updates: dict[str, dict] = {}
        for num, email, _org_name, org_uuid, is_active, creds, _alias in accounts_info:
            key = subscription.identity_key(email, org_uuid)
            if not subscription.is_due(records.get(key), store.clock()):
                continue
            token = subscription.usable_access_token(creds)
            if token is None and not is_active:
                # accounts_info was read before the usage pass, which may have
                # refreshed this slot since; its backup write invalidates the
                # display cache, so the cached read still sees that token.
                token = subscription.usable_access_token(
                    self._read_account_credentials(str(num), email, cached=True)
                )
            if token is None:
                continue
            started_at = store.clock()
            fetched = subscription.fetch_plan(token)
            slot_uuid = (accounts.get(str(num), {}).get("uuid") or "").strip()
            if fetched.plan is not None and subscription.matches_slot(
                fetched, slot_uuid, org_uuid
            ):
                updates[key] = {"plan": fetched.plan, "fetchedAt": started_at}
            else:
                updates[key] = {
                    "retryAt": subscription.next_retry_at(
                        started_at, fetched.retry_after_s
                    ),
                    "attemptedAt": started_at,
                }
        if updates:
            try:
                store.save(updates)
            except (OSError, LockError) as e:
                self._logger.debug("Could not save subscription plans: %r", e)
        return self._stored_subscription_plans(accounts_info)

    def accounts_snapshot(self, fetch: set[str] | None = None) -> AccountsSnapshot:
        """One-pass structured snapshot of every managed account, for the TUI.

        Metadata, active-slot detection, and usage entries all come from a
        single ``_build_accounts_info`` + ``_collect_usage_entries`` pass, so
        the view is coherent — two separate calls could interleave with other
        collectors and disagree about the active slot or freshness. ``fetch``
        has ``_collect_usage_entries`` semantics: ``None`` makes every stale
        account eligible; a set restricts which accounts *may* be fetched
        this pass.
        """
        accounts_info = self._build_accounts_info()
        entries = self._collect_usage_entries(accounts_info, fetch=fetch)
        plans = self._plans_for_pass(accounts_info, fetch)
        seq_data = self._get_sequence_data() or {}
        active_number: str | None = None
        accounts: list[AccountSnapshot] = []
        for num, email, org_name, org_uuid, is_active, creds, alias in accounts_info:
            n = str(num)
            if is_active:
                active_number = n
            accounts.append(
                AccountSnapshot(
                    number=n,
                    email=email,
                    org_name=org_name,
                    org_uuid=org_uuid,
                    is_active=is_active,
                    kind=self._account_kind(n),
                    switchable=self._account_is_switchable(n),
                    usage=entries[n],
                    alias=alias,
                    disabled=self._disabled_from_data(seq_data, n),
                    login_expires_at=oauth.login_expires_at_epoch(creds),
                    policy=self._policy_from_data(seq_data, n),
                    subscription_plan=plans.get(n),
                )
            )
        return AccountsSnapshot(
            active_number=active_number,
            accounts=tuple(accounts),
            taken_at=self._usage_store.clock(),
        )

    def usage_fetch_stamps(self) -> dict[str, float | None]:
        """Per-slot ``fetchedAt`` snapshot from the usage store — a pure file
        read (no fetching, no credential access). The TUI watch view diffs
        consecutive snapshots to flash rows whose usage just refreshed.
        """
        data = self._get_sequence_data() or {}
        identities = {
            num: (info.get("email", ""), info.get("organizationUuid", "") or "")
            for num, info in data.get("accounts", {}).items()
        }
        # No models needed: only fetched_at is read, never scoped-window trust.
        return {
            num: entry.fetched_at
            for num, entry in self._usage_store.entries(identities).items()
        }

    def set_poll_policy_inputs(
        self,
        threshold: float,
        weekly_threshold: float | None,
        models: tuple[str, ...],
    ) -> None:
        """Pin the switch lines/models poll planning keys on (set by a hosted
        auto engine so cadence follows its effective, CLI-merged settings
        instead of the settings file)."""
        self._poll_inputs_override = (threshold, weekly_threshold, models)

    def clear_poll_policy_inputs(self) -> None:
        """Drop the hosted engine's pin so poll planning falls back to the
        settings file — called when the engine's screen closes, or a TUI
        session threshold override would keep steering cadence after the
        engine it belonged to is gone."""
        self._poll_inputs_override = None

    def _poll_policy_inputs(self) -> tuple[float, float | None, tuple[str, ...]]:
        """Switch lines (threshold, weekly threshold or None) + configured
        model names for poll planning: the hosting engine's pinned values when
        present, else the settings file (reloaded only when it changes — one
        stat per pass)."""
        if self._poll_inputs_override is not None:
            return self._poll_inputs_override
        mtime = settings_stamp(self.backup_dir)
        if self._poll_inputs_cache is not None and self._poll_inputs_cache[0] == mtime:
            return self._poll_inputs_cache[1]
        loaded = load_settings(self.backup_dir)
        inputs = (
            loaded.threshold,
            loaded.weekly_threshold,
            parse_model_names(loaded.model),
        )
        self._poll_inputs_cache = (mtime, inputs)
        return inputs

    def _usage_settings(self) -> UsageSettings:
        """The ``usage`` section of the settings files (reloaded only when
        either changes; two stats per fetch)."""
        mtime = settings_stamp(self.backup_dir)
        cache = getattr(self, "_usage_settings_cache", None)
        if cache is not None and cache[0] == mtime:
            return cache[1]
        loaded = load_usage_settings(self.backup_dir)
        self._usage_settings_cache = (mtime, loaded)
        return loaded

    def _probe_options(self, last_usage: dict | None) -> dict:
        """The usage-setting arguments of ``oauth.try_fetch_usage_for_account``:
        ``usage.requestLog``, and for a setup-token account ``usage.headerProbe``,
        ``usage.fableProbe`` and the account's stored reading, which tells the
        probe that a per-model bucket is spent and not to be asked about again
        yet."""
        usage = self._usage_settings()
        return {
            "header_probe": usage.header_probe,
            "scoped_probe": usage.fable_probe,
            "last_usage": last_usage,
            "request_log": usage.request_log,
        }

    def switchable_account_numbers(self) -> list[str]:
        """Account numbers in rotation order eligible for automatic selection.

        Excludes slots without usable stored backups and slots the user has
        disabled (``cswap disable``). Disabled slots stay managed and remain
        valid explicit ``cswap switch <num|email>`` targets — they are only
        held out of automatic rotation and the usage-aware strategies.
        """
        data = self._get_sequence_data() or {}
        return [
            str(num)
            for num in data.get("sequence", [])
            if self._account_is_switchable(str(num))
            and not self._disabled_from_data(data, str(num))
        ]

    @staticmethod
    def _disabled_from_data(data: dict, account_num: str) -> bool:
        """Whether a slot is flagged out of rotation in already-loaded data."""
        record = data.get("accounts", {}).get(str(account_num))
        return bool(record and record.get("disabled"))

    #: The fields a user puts on a managed slot, as opposed to the identity
    #: and provenance fields (email, uuid, org, added, kind) that a re-login
    #: rewrites from the new credential. ``add_account`` and
    #: ``add_account_from_token`` rebuild a ``--slot`` record wholesale and
    #: carry exactly these across; a new per-account setting belongs here.
    USER_ACCOUNT_SETTINGS: tuple[str, ...] = ("alias", "disabled", "threshold", "priority")

    @classmethod
    def _carried_settings(cls, record: dict | None) -> dict:
        """The user-set fields of ``record``, to reattach to a rebuilt one.

        Absent keys stay absent: every writer (``set_alias``,
        ``set_account_disabled``, ``set_account_threshold``,
        ``set_account_priority``) pops a cleared setting rather than storing a
        default, and a copy must not reintroduce one.
        """
        if not record:
            return {}
        return {
            key: record[key]
            for key in cls.USER_ACCOUNT_SETTINGS
            if record.get(key) is not None
        }

    @staticmethod
    def _policy_from_data(data: dict, account_num: str) -> AccountPolicy:
        """Per-account auto-switch overrides from already-loaded data.

        A staticmethod for the same reason ``_disabled_from_data`` is one: the
        engine reads every slot's policy inside a single pass over one
        ``_get_sequence_data()`` result, and a method that re-entered the store
        per slot would turn one file read into N.

        **Degrades, never raises.** The strict validator runs at the write
        boundary (``set_account_threshold``); by the time a value is in the
        file it may have been hand-edited, and a corrupt record must leave the
        account on the global default rather than crash the auto-switch loop.
        An unusable threshold reads as ``None``, which is exactly "inherit".

        Args:
            data: An already-loaded ``sequence.json`` mapping.
            account_num: Slot number, as ``str`` or ``int``.

        Returns:
            The slot's :class:`AccountPolicy`, or the default if the record or
            its keys are missing or unusable.
        """
        record = data.get("accounts", {}).get(str(account_num))
        if not record:
            return AccountPolicy()
        raw = record.get("threshold")
        threshold: float | None
        if raw is None:
            threshold = None
        else:
            try:
                threshold = normalize_account_threshold(raw)
            except ValueError:
                # Hand-edited garbage, out-of-range, NaN/inf: inherit the
                # global default rather than propagate an unusable number.
                threshold = None
        try:
            priority = normalize_account_priority(record.get("priority", 0))
        except ValueError:
            priority = 0
        return AccountPolicy(threshold=threshold, priority=priority)

    def account_policies(self) -> dict[str, AccountPolicy]:
        """Every managed slot's auto-switch policy, from one sequence read.

        Keyed by slot number in sequence order. The auto-switch engine calls
        this once per tick and resolves effective thresholds from the result,
        so it must not re-enter the store per account.
        """
        data = self._get_sequence_data() or {}
        return {
            str(num): self._policy_from_data(data, str(num))
            for num in data.get("sequence", [])
        }

    def is_account_disabled(self, account_num: str) -> bool:
        """Whether a slot is currently held out of rotation."""
        data = self._get_sequence_data() or {}
        return self._disabled_from_data(data, str(account_num))

    def disabled_account_numbers(self) -> list[str]:
        """Managed slots the user has disabled, in sequence order."""
        data = self._get_sequence_data() or {}
        return [
            str(num)
            for num in data.get("sequence", [])
            if self._disabled_from_data(data, str(num))
        ]

    def _resolve_for_policy_write(self, identifier: str) -> tuple[str, str, dict, dict]:
        """Resolve an identifier and fetch its record, ready for a policy write.

        Called by :meth:`set_account_threshold`. Every
        raising path here happens **before** any write, so a rejected call
        leaves ``sequence.json`` byte-identical.

        Returns:
            ``(account_num, email, data, record)``.

        Raises:
            ConfigError: No accounts are managed yet, or the email is ambiguous.
            AccountNotFoundError: The identifier matches no managed account.
        """
        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        # resolve_account migrates org fields and hard-errors on ambiguity.
        account_num, email, _ = self.resolve_account(identifier)

        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(account_num)
        if not record:
            raise AccountNotFoundError(f"Account-{account_num} does not exist")
        return account_num, email, data, record

    def set_account_threshold(self, identifier: str, threshold: object | None) -> None:
        """Set or clear one account's own switch-away threshold.

        The per-account value replaces ``autoswitch.threshold`` for this
        account only, in both directions: the departure gate uses the *active*
        account's value to decide when to leave, and the landing gate uses each
        *candidate's* own value to decide whether it is an acceptable target.
        Reserving headroom on one shared account therefore no longer means
        taxing the whole fleet with a global cap set to the strictest member's.

        ``threshold=None`` removes the override and returns the account to the
        global default. The key is popped rather than written as ``null``, so a
        fleet that has never set a policy keeps a ``sequence.json`` byte-identical
        to one from before this feature existed.

        Args:
            identifier: Slot number, email, or alias.
            threshold: Percentage in ``[ACCOUNT_THRESHOLD_MIN,
                ACCOUNT_THRESHOLD_MAX]``, or ``None`` to clear.

        Raises:
            ConfigError: No accounts are managed yet, or the email is ambiguous.
            AccountNotFoundError: The identifier matches no managed account.
            ValueError: The value is not a number in range. Raised *before* any
                write, so a rejected value leaves the store untouched.
        """
        # Validate first: a bad value must never reach the file. Resolution
        # order matters only in that both checks precede the single write.
        normalized = None if threshold is None else normalize_account_threshold(threshold)

        account_num, email, data, record = self._resolve_for_policy_write(identifier)

        current = record.get("threshold")
        if normalized is None and "threshold" not in record:
            print(dimmed(
                f"Account-{account_num} ({email}) has no threshold override "
                f"— already using the global default."
            ))
            return
        if normalized is not None and current == normalized:
            print(dimmed(
                f"Account-{account_num} ({email}) is already at {normalized:g}%."
            ))
            return

        if normalized is None:
            record.pop("threshold", None)
        else:
            record["threshold"] = normalized
        data["lastUpdated"] = get_timestamp()
        self._write_json(self.sequence_file, data)

        if normalized is None:
            self._logger.info(f"Cleared threshold for account {account_num}: {email}")
            print(f"{accent('Cleared')} threshold for Account-{account_num} ({email}) "
                  f"— now using the global default.")
        else:
            self._logger.info(
                f"Set threshold {normalized:g} for account {account_num}: {email}"
            )
            print(f"{accent('Set')} Account-{account_num} ({email}) "
                  f"threshold to {normalized:g}%.")

    def set_account_priority(self, identifier: str, priority: object | None) -> None:
        """Set a priority tier, or remove it with None/0. Validate before writing."""
        normalized = 0 if priority is None else normalize_account_priority(priority)
        account_num, email, data, record = self._resolve_for_policy_write(identifier)
        if normalized:
            changed = record.get("priority") != normalized
            record["priority"] = normalized
        else:
            changed = "priority" in record
            record.pop("priority", None)
        if changed:
            data["lastUpdated"] = get_timestamp()
            self._write_json(self.sequence_file, data)
        print(f"Account-{account_num} ({email}) priority: {normalized} "
              "(used by priority-consume-first).")

    def set_account_disabled(self, identifier: str, disabled: bool) -> None:
        """Hold an account out of rotation (``disabled=True``) or return it.

        Disabling only affects automatic selection — the auto-switch engine,
        bare ``cswap switch`` rotation, and the ``best`` / ``next-available``
        strategies all skip disabled slots. The account stays managed and is
        still a valid explicit ``cswap switch <num|email>`` target, so you can
        park an account without losing its stored login. Re-enabling restores
        it to rotation in its original sequence position.

        Raises:
            ConfigError: no accounts are managed yet, or the email is ambiguous.
            AccountNotFoundError: identifier doesn't match any account.
        """
        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        # resolve_account migrates org fields and hard-errors on ambiguity.
        account_num, email, _ = self.resolve_account(identifier)

        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(account_num)
        if not record:
            raise AccountNotFoundError(f"Account-{account_num} does not exist")

        verb = "disabled" if disabled else "enabled"
        if bool(record.get("disabled")) == disabled:
            print(dimmed(f"Account-{account_num} ({email}) is already {verb}."))
            return

        if disabled:
            record["disabled"] = True
        else:
            record.pop("disabled", None)
        data["lastUpdated"] = get_timestamp()
        self._write_json(self.sequence_file, data)
        self._logger.info(f"{verb.capitalize()} account {account_num}: {email}")

        print(f"{accent(verb.capitalize())} Account-{account_num} ({email}).")

        if disabled:
            active = data.get("activeAccountNumber")
            if str(active) == account_num:
                print(dimmed(
                    "  It is the active account — it stays live until you switch "
                    "away; it just won't be an automatic switch target."
                ))
            if not self.switchable_account_numbers():
                warning(
                    "  No accounts remain in rotation — auto-switch and bare "
                    "switch have nothing to pick. Re-enable one with "
                    "cswap enable <num|email>."
                )
        else:
            print(dimmed("  It is back in the rotation."))

    def account_kind_for(self, account_num: str) -> str:
        """Public wrapper: ``"api_key"`` or ``"oauth"`` (setup-tokens read as oauth)."""
        return self._account_kind(account_num)

    def account_email(self, account_num: str) -> str:
        """Stored email for a slot; empty string when unknown."""
        data = self._get_sequence_data() or {}
        return data.get("accounts", {}).get(str(account_num), {}).get("email", "")

    def current_account_number(self) -> str | None:
        """Slot of the live login; ``None`` when there is none or it's unmanaged.

        Decided from the login itself, with the account ``~/.claude.json``
        names as the fallback (:meth:`_active_slot`).

        Deliberately no fallback to the recorded ``activeAccountNumber``: an
        unmanaged live login must return ``None`` — never a guessed slot — so
        the auto-switch engine can't evaluate the wrong account's usage and
        overwrite a login cswap doesn't own (``_perform_switch`` would take
        the no-backup direct-activation path). Use :meth:`has_live_login` to
        tell the two ``None`` cases apart.
        """
        identity = self._live_login_identity()
        if identity is None:
            return None
        data = self._get_sequence_data() or {}
        return self._active_slot(data, identity)[0]

    def live_login_account(
        self, identity: tuple[str, str] | None
    ) -> tuple[str, str] | None:
        """``(email, organizationUuid)`` of the slot whose login the live
        store holds, given the account ``identity`` the config names
        (:meth:`_active_slot`); ``None`` when there is no live login or it
        is not a managed account's.

        For `cswap run`, which holds an account's identity and must not
        compare slot numbers taken from two reads: a swap or move in between
        renumbers them. Backups are read fresh, because the answer decides
        whether the account's stored login is copied into a profile.
        """
        if identity is None:
            return None
        data = self._get_sequence_data() or {}
        slot, _ = self._active_slot(data, identity, cached=False)
        if slot is None:
            return None
        account = data.get("accounts", {}).get(slot, {})
        return account.get("email", ""), account.get("organizationUuid", "") or ""

    def has_live_login(self) -> bool:
        """Whether ``~/.claude.json`` carries any live account identity."""
        return self._get_current_account() is not None

    def live_session_pids_for(self, account_num: str, email: str) -> list[int]:
        """Public wrapper: PIDs of live ``cswap run`` sessions for a slot."""
        return self._live_session_pids(account_num, email)

    def persist_backup_credentials(
        self, account_num: str, email: str, credentials: str
    ) -> None:
        """Persist rotated credentials to a slot's backup store, under the lock.

        For inactive accounts only — never routes to the active store. Mirrors
        the persist callback ``_fetch_account_usage`` uses. The caller must NOT
        hold ``self.lock_file`` (FileLock is non-reentrant).

        attributed=True: this is the cswap-pin compat path for a pin running
        against a cswap that predates ``consume_backup_grant`` — the caller
        already POSTed the refresh for THIS slot's own grant and is
        persisting the successor it got back, the same shape as
        ``_fetch_active_usage``'s attributed resync. Every genuine rotation
        changes the refresh token (and so the fingerprint), so leaving this
        unattested would refuse the routine call this method exists for.
        """
        with FileLock(self.lock_file):
            self._write_account_credentials(
                account_num, email, credentials, attributed=True,
            )

    def account_identity(self, account_num: str) -> dict:
        """Stored identity for a slot: ``{"email", "organizationUuid", "uuid"}``."""
        data = self._get_sequence_data() or {}
        acct = data.get("accounts", {}).get(str(account_num), {})
        return {
            "email": acct.get("email", ""),
            "organizationUuid": acct.get("organizationUuid", "") or "",
            "uuid": (acct.get("uuid") or "").strip(),
        }

    def backfill_account_uuid(
        self,
        account_num: str,
        uuid: str,
        expected_email: str | None = None,
        expected_org: str | None = None,
    ) -> None:
        """Record a resolved account uuid on a slot that lacks one.

        Only ever fills an empty uuid (add-token placeholders) — an existing
        uuid is identity and is never rewritten here. When ``expected_email``
        / ``expected_org`` are given, the fill additionally requires the slot
        to still hold that identity under the lock (a remove/re-add landing
        in the gap — even one keeping the email but changing the org — must
        not get the predecessor's uuid stamped on it). Caller must NOT hold
        ``self.lock_file``.
        """
        if not uuid:
            return
        with FileLock(self.lock_file):
            data = self._get_sequence_data() or {}
            acct = data.get("accounts", {}).get(str(account_num))
            if (
                acct is not None
                and not (acct.get("uuid") or "").strip()
                and (
                    expected_email is None
                    or acct.get("email") == expected_email
                )
                and (
                    expected_org is None
                    or (acct.get("organizationUuid", "") or "") == expected_org
                )
            ):
                acct["uuid"] = uuid
                data["lastUpdated"] = get_timestamp()
                self._write_json(self.sequence_file, data)

    def consume_backup_grant(
        self, account_num: str, email: str, snapshot: str
    ) -> "oauth.RefreshOutcome":
        """The gate through which a backup refresh token is consumed.

        Not the only site that POSTs one: ``_fetch_active_usage``'s recovery
        branch can POST the slot's backup grant too, when the live bytes moved
        or were cleared. It is not an escape — it takes this same per-slot
        *consume lock*, in this same order, and its own comment at that site
        records why. What is single here is the SERIALIZATION, not the call
        site, and saying "the single place" instead sends the next reader
        looking for a violation rather than for the second lock holder.

        A refresh token is one-time-use, so the POST must consume the
        provably-freshest copy of the slot's grant — never a caller's
        snapshot, which may be a superseded generation. The whole sequence
        runs under that consume lock (re-read → POST → CAS) so two consumers
        can never POST the same grant; the slot ``FileLock`` itself never
        covers the network call.

        The body below is the sequence: adopt a stashed successor and re-read
        under the slot lock, POST outside it, then CAS on the refresh-token
        fingerprint and either persist or stash. A grant the live login also
        holds is not POSTed (``live-login``): its successor would reach the
        backup only. A consumed generation is
        never discarded — a stash is adopted by the next pass — and the gate
        never raises after the grant is consumed, since callers run in the
        never-raises collect pass.

        Returns a ``RefreshOutcome``: ``credentials`` is the slot's
        now-current credential on success (ours, or a racing writer's adopted
        newer lineage); ``error`` carries the refresh failure unchanged. Every
        outcome carries ``consumed_fp`` — strike binding must follow the bytes
        the gate actually POSTed, which may differ from the caller's snapshot.

        The caller must NOT hold ``self.lock_file`` (non-reentrant).
        """
        # Store-resolution parity: CC ≥2.1.220 honors
        # CLAUDE_SECURESTORAGE_CONFIG_DIR for its credential store. cswap
        # mirrors that resolution on the CAPTURE path (#205 —
        # `_read_capture_credentials` reads the store CC would read), but
        # the consume and switch paths still resolve the DEFAULT store.
        # Consuming a grant read from the default store while CC
        # reads/writes the redirected one is the stale-copy failure class by
        # construction — refuse (transient, so nothing strikes) rather than
        # operate on a store CC left behind.
        if os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR"):
            self._logger.warning(
                "CLAUDE_SECURESTORAGE_CONFIG_DIR is set; cswap mirrors it "
                "when capturing a credential but not when consuming one, "
                "so refusing to consume account %s's refresh token "
                "(unset the variable or run from a normal shell).",
                account_num,
            )
            # Distinct kind: deterministic and self-inflicted (an env var),
            # so it must SURFACE — a transient would fall through to a
            # guaranteed-401 usage call every pass and read as generic
            # network trouble forever.
            return oauth.RefreshOutcome(None, "store-unmirrored")

        # Consume serialization: one in-flight consume per slot, held across
        # re-read → POST → CAS. The slot FileLock cannot cover the POST
        # (network never runs under a lock others contend on), which left a
        # window where a second gate re-read the unchanged backup and POSTed
        # the same one-time-use grant (freshen vs collector). This dedicated
        # lock is contended ONLY by other gates — waiting on it is exactly
        # the serialization wanted. The POST is bounded
        # (``oauth.GATE_REFRESH_TIMEOUT_S`` per step) and can outlast a
        # loser's acquire; that loser defers (``consume-busy``) instead of
        # POSTing a grant that is still on the wire.
        consume_lock = FileLock(
            self.credentials_dir / f".consume-{account_num}.lock"
        )
        try:
            free = consume_lock.acquire()
        except LockError as e:
            # The lock cannot be taken at all, not held by another gate.
            # Nothing is consumed yet, and callers run in the never-raises
            # collect pass: defer as the slot lock's LockError below does.
            self._logger.warning(
                "Deferring account %s's backup refresh: %s", account_num, e
            )
            return oauth.RefreshOutcome(None, "transient")
        if not free:
            self._logger.info(
                "Another consume is in flight for account %s; deferring to "
                "the next pass.", account_num,
            )
            # Distinct from "transient": nothing failed and nothing is remote.
            # Another gate holds the slot and will finish; this pass simply
            # yields. Reported as its own kind so the tick error does not
            # blame the network for local serialization working as designed.
            return oauth.RefreshOutcome(None, "consume-busy")
        try:
            return self._consume_backup_grant_locked(
                account_num, email, snapshot
            )
        finally:
            consume_lock.release()

    def _consume_backup_grant_locked(
        self, account_num: str, email: str, snapshot: str
    ) -> "oauth.RefreshOutcome":
        """Body of ``consume_backup_grant``; caller holds the consume lock."""
        from claude_swap.session import (
            is_session_stale,
            read_session_credentials,
            session_dir_for,
            session_identity_drifted,
        )

        try:
            with FileLock(self.lock_file):
                current, unreadable = self._read_account_credentials_ex(
                    account_num, email
                )
                if unreadable:
                    # The backup may exist but cannot be seen (macOS
                    # keychain locked/denied): the snapshot is exactly the
                    # possibly-superseded copy this gate exists to never
                    # consume. Defer; nothing consumed.
                    self._logger.info(
                        "Backup for account %s unreadable (keychain); "
                        "deferring the refresh.", account_num,
                    )
                    return oauth.RefreshOutcome(None, "transient")
                # Adopt a stashed successor from a prior gate whose persist
                # failed: if the store still holds the generation that
                # successor superseded, writing it back IS the pending
                # persist — and saves consuming a grant at all.
                try:
                    adopted_creds = self._adopt_stashed_successor(
                        account_num, email, current
                    )
                except CredentialReadError:
                    # The slot's only successor is unreadable. Deferring is
                    # right -- the bytes are the SOLE copy of a generation
                    # this slot already consumed, and nothing on disk tells
                    # "locked for a minute" from "locked forever", so
                    # retiring on a strike count or an age bound would
                    # destroy a live refresh token every time the cause was
                    # merely slow. What must not stay is the LABEL: the
                    # generic handler below degrades this to "transient",
                    # which the tick renders as "could not freshen any
                    # candidate (network?)" -- sending the operator to check
                    # a connection that is fine, forever, on a condition
                    # only they can clear (unlock the Keychain, fix the
                    # mode, remount the volume) or drop
                    # (`cswap unclaimed --purge`).
                    self._logger.info(
                        "Account %s's stashed successor is unreadable; "
                        "deferring the refresh.", account_num, exc_info=True,
                    )
                    return oauth.RefreshOutcome(None, "stash-unreadable")
                if adopted_creds is not None:
                    current = adopted_creds
                if not current:
                    # ABSENT, not unreadable (that branch returned above): the
                    # slot was removed between the caller's read and this
                    # locked re-read. Falling back to the caller's snapshot
                    # spends a grant for an account the user just deleted and
                    # stashes a successor keyed to a generation no slot holds
                    # — `_adopt_stashed_successor` returns early on an empty
                    # store fingerprint, so nothing can ever adopt it. The CAS
                    # branch below already refuses to WRITE that successor
                    # (`consume-gate-slot-removed`); this is the same rule one
                    # step earlier, before the grant is spent rather than
                    # after. Every production caller reads its snapshot from
                    # the backup store, so absent here really does mean gone.
                    self._logger.info(
                        "Account %s's stored credential is gone; deferring "
                        "the refresh rather than consuming a grant for a "
                        "slot that no longer exists.", account_num,
                    )
                    return oauth.RefreshOutcome(None, "transient")
                refresh_input = current
                input_oauth = oauth.extract_oauth_data(refresh_input)
                # Session-profile precedence: only when no live session owns
                # the profile (a live claude rotates its own tokens — #97's
                # rule) and the profile identity — org included: two slots
                # may share an email across orgs — still matches the slot.
                org_uuid = (
                    (self._get_sequence_data() or {})
                    .get("accounts", {})
                    .get(account_num, {})
                    .get("organizationUuid", "")
                    or ""
                )
                if not self._live_session_pids(account_num, email):
                    sdir = session_dir_for(self.backup_dir, account_num, email)
                    profile = read_session_credentials(sdir)
                    if (
                        profile
                        # A marked profile's credentials are presumed stale
                        # (backup changed under the live session — e.g. a
                        # deliberate re-add/import): never let it supersede
                        # the backup it is presumed stale against.
                        and not is_session_stale(sdir)
                        and not session_identity_drifted(sdir, email, org_uuid)
                    ):
                        prof_oauth = oauth.extract_oauth_data(profile)
                        cur_exp = (input_oauth or {}).get("expiresAt") or 0
                        prof_exp = (prof_oauth or {}).get("expiresAt") or 0
                        if (
                            prof_oauth
                            and prof_oauth.get("accessToken")
                            and prof_oauth.get("refreshToken")
                            and oauth.credential_fingerprint(profile)
                            != oauth.credential_fingerprint(refresh_input)
                            and prof_exp > cur_exp
                        ):
                            # The profile holds the newer generation: the
                            # backup rt is already consumed. Resync so the
                            # slot's stored credential is the live lineage,
                            # then consume THAT.
                            #
                            # attributed=True: `profile` came from THIS
                            # slot's own session directory and just passed
                            # `session_identity_drifted`'s check against
                            # `email`/`org_uuid` above — a verified identity,
                            # not a bare claim.
                            self._write_account_credentials(
                                account_num, email, profile, attributed=True
                            )
                            refresh_input = profile
                            input_oauth = prof_oauth
                consumed_fp = oauth.credential_fingerprint(refresh_input)
        except LockError:
            # Nothing consumed yet — a holder (switch, collector, CC) owns
            # the slot; defer cleanly rather than raise through callers
            # that promise never to (the collect pass thread-pools us).
            # "Nothing consumed" is about the POST, not the store -- see
            # the generic handler below.
            self._logger.info(
                "Slot lock held elsewhere; deferring account %s's backup "
                "refresh to the next pass.", account_num,
            )
            return oauth.RefreshOutcome(None, "transient")
        except Exception:
            # No POST has been issued yet, so no grant of ours is
            # outstanding — degrade to transient instead of raising through
            # the never-raises collect pass.
            #
            # "Nothing consumed" is about the POST, NOT about the store. The
            # resync and the adoption both WRITE before this point, and an
            # earlier version of this comment claimed they raise first; they
            # do not.
            #
            # So this handler IS reachable with the slot already advanced:
            # `_adopt_stashed_successor` makes everything past its own store
            # write non-fatal, but the adopt is not the last thing in this
            # `try` — `_get_sequence_data` reads with `strict=True` and comes
            # AFTER it, so a torn `sequence.json` raises to here over a slot
            # that adoption already freshened.
            #
            # `transient` is still the right answer there, and for the reason
            # the first line gives rather than an unadvanced slot: no grant of
            # ours is outstanding, so deferring costs a pass and spends
            # nothing. The cost of the advanced case is only that the next
            # pass re-reads a slot that is already fresh.
            self._logger.warning(
                "Pre-consume window failed for account %s; deferring.",
                account_num, exc_info=True,
            )
            return oauth.RefreshOutcome(None, "transient")

        input_oauth = input_oauth or {}
        snap_at = (oauth.extract_oauth_data(snapshot) or {}).get("accessToken")
        if (
            input_oauth.get("accessToken")
            and snap_at
            and input_oauth.get("accessToken") != snap_at
            and not oauth.is_oauth_token_expired(input_oauth.get("expiresAt"))
        ):
            # The world already moved past the caller's snapshot AND the
            # current generation is fresh: the refresh the caller wanted
            # has effectively happened (a racing gate's rotation, an
            # adopted stash, a live profile's newer family). Adopt it —
            # consuming another grant on top burns a generation for
            # nothing. When the re-read equals the snapshot (the 401-retry
            # shape: the server just rejected these exact bytes), this
            # never fires and the POST proceeds.
            return oauth.RefreshOutcome(refresh_input, None, None, consumed_fp)

        live_holds = self._live_login_holds(refresh_input)
        if live_holds is None:
            # Whether the live login holds this grant cannot be told. Same
            # rule as an unreadable backup above: defer, nothing consumed.
            self._logger.info(
                "Live credential unreadable; deferring account %s's backup "
                "refresh to the next pass.", account_num,
            )
            return oauth.RefreshOutcome(None, "transient")
        if live_holds:
            # A grant the live login also holds is Claude Code's to renew.
            # This gate saves the successor to the slot's backup only, so
            # POSTing it leaves the live store on a spent refresh token, which
            # the token endpoint rejects on re-presentation (see
            # ``_fetch_active_usage``). A slot arrives here as inactive with
            # the live login's grant when ``~/.claude.json`` names another
            # account than the one the live credential belongs to, or when a
            # switch activated it after this pass decided it was inactive.
            #
            # Its own kind, not ``transient``: a caller that carries on with
            # the stored credential after a failed refresh (``cswap run``
            # seeding a profile) would hand a second Claude Code the same
            # grant.
            self._logger.info(
                "Account %s's stored login is the live login; leaving its "
                "renewal to Claude Code.", account_num,
            )
            return oauth.RefreshOutcome(None, "live-login", None, consumed_fp)

        def _condemned(fp: str) -> bool:
            # This runs OUTSIDE any handler here (between the pre-consume
            # window's own `except` above and the next `try` below), and
            # `_lineage_key` -> `account_identity` -> `_get_sequence_data()`
            # reads `sequence.json` with `strict=True` — a torn/unreadable
            # file at this exact instant raises `ConfigError` straight
            # through `try_refresh_oauth_credentials` (whose own `condemned`
            # call is likewise unguarded) and `consume_backup_grant`
            # (try/finally, no except), killing the whole collect pass.
            # Unreadable is absence of evidence, never a refusal — caught
            # here and reported as "no evidence" rather than left to raise.
            try:
                return self._probe_verdicts.get(
                    self._lineage_key(account_num, email, fp)
                ) is False
            except Exception:
                return False

        # Every POST is bracketed in the log: this line, then one line for how
        # it ended (saved, stashed, or no successor). A start with no line
        # after it means the process stopped in between, which is the one
        # case where the grant may be spent with nothing to show for it.
        self._logger.info(
            "Refresh starting for account %s (%s).",
            account_num, _fingerprint_head(consumed_fp),
        )
        result = oauth.try_refresh_oauth_credentials(
            refresh_input, timeout_s=oauth.GATE_REFRESH_TIMEOUT_S,
            condemned=_condemned,
        )
        if result.error is not None or not result.credentials:
            self._logger.info(
                "Refresh for account %s ended without a successor (%s).",
                account_num, result.error or "empty reply",
            )
            # Strike binding must follow the POSTed bytes: the gate may have
            # substituted a locked re-read or the session profile for the
            # caller's snapshot, and failures are the only outcomes that
            # strike.
            return dataclasses.replace(result, consumed_fp=consumed_fp)

        stashed_reason = ""

        def stash_successor(reason: str, note: str) -> None:
            # A consumed generation is never discarded: park the successor
            # where the next gate pass adopts it (see
            # ``_adopt_stashed_successor``; ``consumedFp`` is the adoption
            # key — the generation this successor superseded).
            self._store._write_unclaimed_credential(
                result.credentials,
                {
                    "reason": reason,
                    "configSlot": account_num,
                    "consumedFp": consumed_fp,
                    "fingerprint": oauth.credential_fingerprint(
                        result.credentials
                    ),
                },
            )
            nonlocal stashed_reason
            stashed_reason = reason
            self._logger.warning(note, account_num)

        outcome_creds = result.credentials
        try:
            try:
                with FileLock(self.lock_file):
                    store_now, store_unreadable = (
                        self._read_account_credentials_ex(account_num, email)
                    )
                    if store_unreadable:
                        # The Keychain locked during the POST (macOS screen
                        # lock is ~1s away at any moment). The CAS cannot be
                        # evaluated: writing back could clobber a racing
                        # writer, and the plain reader's `""` would otherwise
                        # be read as "the slot was emptied", whose reason is
                        # deliberately NOT demoting. The grant IS spent and
                        # the slot may still hold the generation that spent
                        # it, so this must stash AND demote.
                        stash_successor(
                            "consume-gate-store-unreadable",
                            "Account %s's stored credential was unreadable "
                            "(keychain) after a refresh POST; successor "
                            "stashed, nothing rewritten.",
                        )
                    elif not store_now:
                        # The slot was emptied mid-POST (remove-account):
                        # writing the successor back would resurrect
                        # credentials the user just deleted. Park it
                        # instead.
                        stash_successor(
                            "consume-gate-slot-removed",
                            "Account %s's stored credential disappeared "
                            "during a refresh POST; successor stashed, "
                            "nothing rewritten.",
                        )
                    elif (
                        oauth.credential_fingerprint(store_now) != consumed_fp
                    ):
                        # A writer replaced the lineage while our POST was in
                        # flight: stash our successor, adopt the store's
                        # newer credential.
                        stash_successor(
                            "consume-gate-cas-conflict",
                            "Backup lineage for account %s moved during a "
                            "refresh POST; successor stashed, adopting the "
                            "newer store credential.",
                        )
                        outcome_creds = store_now
                    else:
                        # attributed=True: the CAS just above proved
                        # `store_now`'s fingerprint still equals
                        # `consumed_fp` — the exact lineage this refresh
                        # grant was requested against — so the rotated
                        # result belongs to this slot even though its
                        # fingerprint necessarily differs after rotation.
                        self._write_account_credentials(
                            account_num, email, result.credentials,
                            attributed=True,
                        )
                        self._logger.info(
                            "Refresh for account %s saved its successor (%s).",
                            account_num,
                            _fingerprint_head(
                                oauth.credential_fingerprint(result.credentials)
                            ),
                        )
            except LockError:
                # The grant IS consumed — the successor must survive even
                # though the persist lock is unavailable. The token works;
                # the next gate pass adopts from the stash.
                stash_successor(
                    "consume-gate-persist-lock-failed",
                    "Slot lock unavailable after consuming account %s's "
                    "grant; successor stashed for the next pass.",
                )
        except Exception:
            # The grant IS consumed and callers (the thread-pooled collect
            # pass) promise never to raise: a persist OR stash failure must
            # not escape. Last resort is the stash; if that also fails
            # (same-dir I/O error, e.g. disk full), the successor survives
            # only in this return value — say so loudly.
            self._logger.warning(
                "Persisting account %s's refreshed credential failed; "
                "stashing instead.", account_num, exc_info=True,
            )
            try:
                stash_successor(
                    "consume-gate-persist-failed",
                    "Persist failed after consuming account %s's grant; "
                    "successor stashed for the next pass.",
                )
            except Exception:
                # Both the persist and the stash failed. stash_successor sets
                # stashed_reason after its write, so a raising write left it
                # empty and the guard below reported success on a spent grant
                # with nothing stashed.
                stashed_reason = "consume-gate-unpersisted"
                self._logger.error(
                    "Account %s's consumed successor could not be persisted "
                    "or stashed — it survives only for this pass. Fix the "
                    "storage failure, then `cswap login %s` if the slot "
                    "strikes.", account_num, account_num, exc_info=True,
                )
        if stashed_reason in _DEMOTING_STASH_REASONS:
            # The successor is parked, not persisted: the slot still holds the
            # generation whose grant we just spent. Callers read `error is
            # None` as "the slot is freshened and safe to activate" — after a
            # failed persist it is the opposite, and activating it installs an
            # expired access token that can never refresh, so Claude Code logs
            # the account out. Report transient so the caller defers; the next
            # pass adopts the stash and succeeds normally. The credentials
            # still ride along, so a caller that only needs a live token for
            # THIS request keeps working.
            #
            # Two stash reasons are excluded, for opposite reasons.
            #
            # A REMOVED slot: there is nothing left to activate or retry, so
            # deferring would only turn a completed user action into a
            # recurring error.
            #
            # A CAS CONFLICT: the slot is FRESHENED, which is the condition
            # this demotion exists to deny. A racing writer won and wrote a
            # newer valid lineage; we adopted it and it is what the caller
            # asked for. Reporting it as an error made `_freshen_target` skip
            # a healthy candidate and the tick emit "could not freshen any
            # candidate (network?)" on every multi-surface race — the exact
            # contention this gate was built for, turned into a false alarm.
            return oauth.RefreshOutcome(
                outcome_creds, "transient", result.token_account, consumed_fp,
                # `consume-gate-unpersisted` is set precisely WHEN the stash
                # write raised, so it is the one demoting reason that did not
                # park anything. Every other one wrote the entry first.
                stashed=stashed_reason != "consume-gate-unpersisted",
            )
        return oauth.RefreshOutcome(
            outcome_creds, None, result.token_account, consumed_fp
        )

    def _live_login_holds(self, credentials: str) -> bool | None:
        """Whether the live store holds the refresh token in ``credentials``.

        True on an exact match. False when ``credentials`` carry no refresh
        token, or the live store was read and holds another credential or
        none. None when the live store could not be read for certain: a read
        error, an unreadable Keychain, or a Keychain failure that a fallback
        file covered, whose bytes may be an older generation than the one
        Claude Code holds. Never raises.
        """
        if not (oauth.extract_oauth_data(credentials) or {}).get("refreshToken"):
            return False
        try:
            live = self._read_active_credentials()
        except Exception:
            self._logger.debug("live credential read failed", exc_info=True)
            return None
        if live.value is None or live.keychain_unavailable or live.degraded:
            return None
        return bool(live.value) and oauth.credential_fingerprint(
            live.value
        ) == oauth.credential_fingerprint(credentials)

    def _retire_stash_entry(self, entry_id: str, account_num: str) -> None:
        """Drop one stash entry as housekeeping. Never fatal.

        Every call site is inside the adopt scan, and the one that matters
        runs AFTER ``_write_account_credentials`` has already advanced the
        slot. ``_remove_unclaimed_credential`` can raise there -- its manifest
        rewrite ends in ``atomic_write_json`` (``OSError`` on a full disk or a
        read-only mount) under a lock that can time out (``LockError``) -- and
        a raise escaping a COMPLETED adoption is read by
        ``_consume_backup_grant_locked`` as a failed refresh, so the caller
        re-POSTs a generation this pass already consumed.

        The two costs differ by an order of magnitude. Losing a retire leaves
        one stale row, which the next pass retries and `cswap unclaimed
        --purge` drops by hand. Losing the adoption discards a live credential
        already written to the store. So: log and continue.
        """
        try:
            self._store._remove_unclaimed_credential(entry_id)
        except Exception:
            self._logger.warning(
                "Could not retire account %s's stash entry %s; leaving it for "
                "the next pass (`cswap unclaimed --purge` drops it by hand).",
                account_num, entry_id, exc_info=True,
            )

    def _adopt_stashed_successor(
        self, account_num: str, email: str, current: str
    ) -> str | None:
        """Complete a prior gate's failed persist from the unclaimed stash.

        A stash entry records ``consumedFp`` — the generation its credential
        superseded. When the slot still stores exactly that generation, the
        stored rt is already consumed and the stash holds its live
        successor: write it back (the pending persist) and drop the entry.
        Returns the adopted credentials, or None when nothing applies.
        Caller holds the slot FileLock.
        """
        cur_fp = oauth.credential_fingerprint(current)
        if not cur_fp:
            return None
        # A row that is merely unreadable THIS instant (locked keychain,
        # transient EIO) must not abort the scan before a later, readable
        # sibling on the same generation is tried (repeated persist-failures
        # can stash more than one row against the same consumedFp). Remember
        # it and keep scanning; only defer via CredentialReadError once no
        # row adopted.
        deferred_entry_id: str | None = None
        manifest, manifest_verdict = self._store._read_stash_manifest_ex()
        if manifest_verdict == "unreadable" or (
            manifest_verdict == "corrupt"
            and self._store._stash_entry_files_exist()
        ):
            # Not "nothing stashed": the rows cannot be established, and entry
            # bytes are at risk. Every row this scan would have read is the
            # sole record of a generation some pass already consumed, so an
            # empty scan makes the caller POST the slot's spent generation.
            #
            # That POST does not cost "one retry". The generation is spent by
            # construction, so it returns invalid_grant, and the gate returns
            # before any manifest write — nothing is set aside, nothing
            # self-heals, and at AUTH_DEAD_STRIKES=1 a live account is
            # quarantined while its successor sits orphaned on disk.
            #
            # CORRUPT with no entry files falls through instead: `{}` is then
            # not a guess about a pending successor, there provably is none,
            # and proceeding lets ``_write_stash_manifest`` set the bad file
            # aside — the only repair, and it only runs on a write.
            #
            # Fail-closed still has an exit: ``_list_unclaimed_credentials``
            # globs the entry files, so `cswap unclaimed` lists the orphans by
            # id and `--purge` drops them even with the manifest unreadable.
            raise CredentialReadError(
                f"the unclaimed manifest is {manifest_verdict} and stashed "
                f"entry files exist; deferring account {account_num}'s "
                "adoption rather than POSTing a generation a stashed "
                "successor may already have superseded (`cswap unclaimed` "
                "lists them, `--purge` drops one)"
            )
        for entry_id, meta in manifest.items():
            if meta.get("configSlot") != account_num:
                continue
            if meta.get("consumedFp") != cur_fp:
                if meta.get("reason") == "consume-gate-cas-conflict":
                    # A CAS-conflict entry can NEVER match: the conflict is by
                    # definition "the store moved off the generation we
                    # consumed", and the store only moves forward, so it never
                    # returns. Left alone these accumulate one file per
                    # conflict — the common outcome on a busy multi-surface
                    # setup — each indistinguishable from an entry still
                    # awaiting adoption. Retire it here, where the slot lock is
                    # already held and the current generation is in hand.
                    #
                    # Retiring is safe: the gate adopted the store's newer
                    # lineage in the same breath, so this successor branches
                    # off a generation that lineage already superseded. It is
                    # not the pending persist it looks like.
                    self._retire_stash_entry(entry_id, account_num)
                    self._logger.info(
                        "Retired account %s's CAS-conflict stash entry: its "
                        "generation was superseded by the writer that won the "
                        "race, so no pass can ever adopt it.", account_num,
                    )
                elif not any(self._store._read_unclaimed_credential(entry_id)):
                    # No bytes and no matching generation: nothing can ever
                    # adopt this row, and no other reason retires it. This is
                    # the state a FAILED retire leaves -- the bytes are
                    # unlinked before the manifest rewrite, so an OSError
                    # there orphans the row while the adoption that preceded
                    # it moved the slot off the generation it keys against.
                    #
                    # The READER, not `exists()`: `Path.exists()` swallows
                    # only ENOENT-shaped errors, so an EACCES/EIO would raise
                    # straight out of the scan and strand an adoptable sibling
                    # behind this row. `any(...)` is false only for
                    # ("", False) -- absent or corrupt. A merely UNREADABLE
                    # row is ("", True) and survives: its bytes may hold a
                    # real superseded token, so dropping it stays the
                    # operator's call (`cswap unclaimed --purge`).
                    self._retire_stash_entry(entry_id, account_num)
                    self._logger.info(
                        "Retired account %s's byte-less stash entry: its "
                        "credential is gone and its generation has passed, "
                        "so no pass could ever adopt it.", account_num,
                    )
                continue
            creds, unreadable = self._store._read_unclaimed_credential(entry_id)
            if unreadable:
                # This entry is the SOLE copy of a generation a prior gate
                # pass already consumed and could not persist. Falling
                # through here would make the caller POST the slot's
                # spent generation -- an unrecoverable invalid_grant on an
                # account whose live credential is sitting right here,
                # merely unreadable this instant. Remember it and keep
                # looking for a readable sibling on the same generation
                # before giving up.
                if deferred_entry_id is None:
                    deferred_entry_id = entry_id
                continue
            if not creds:
                # ABSENT (unlinked bytes, matching manifest row) or CORRUPT
                # (undecodable) -- either way the bytes are permanently gone,
                # not merely inaccessible right now, so nothing can ever
                # adopt this row. Retire it now: left alone it is rescanned
                # on every gate pass and leaks in --json's
                # unclaimedCredentials forever, the same accumulation the
                # CAS-conflict branch above already retires on sight.
                self._retire_stash_entry(entry_id, account_num)
                self._logger.info(
                    "Retired account %s's unreadable-bytes stash entry: its "
                    "generation is gone, so no pass could ever adopt it.",
                    account_num,
                )
                continue
            # The WRAPPER, not the store method plus a private repeat of its
            # tail: `_write_account_credentials` already contains the
            # invalidation and leaves STALE_MARKER when it cannot run, so it
            # cannot raise past its own store write. Open-coding the split
            # here made this one call site safe and left the other two — the
            # resync and the post-POST persist — carrying the defect.
            #
            # attributed=True: this row's `consumedFp` (checked above)
            # matches the slot's CURRENT stored fingerprint — a CAS proving
            # `creds` is this slot's own pending successor, not another
            # account's stash entry.
            self._write_account_credentials(
                account_num, email, creds, attributed=True
            )
            # Housekeeping, and non-fatal for the same reason: the slot is
            # advanced, so a raise would report a failed refresh for a
            # credential the store holds. A stale row is retried next pass or
            # dropped with `cswap unclaimed --purge`.
            self._retire_stash_entry(entry_id, account_num)
            self._logger.info(
                "Adopted account %s's stashed successor (%s): the stored "
                "generation was already consumed by the gate pass that "
                "stashed it.", account_num, meta.get("reason", "unknown"),
            )
            return creds
        if deferred_entry_id is not None:
            # No row on this generation adopted; the deferred one is the
            # only copy of a generation this slot already consumed. Raise
            # into the caller's existing pre-consume exception handling,
            # which already degrades to "transient" and defers to the next
            # pass rather than discarding that generation.
            raise CredentialReadError(
                f"stash entry {deferred_entry_id} for account {account_num} "
                "is unreadable; deferring adoption rather than discarding "
                "its generation"
            )
        return None

    def _record_active_verdict(self, active) -> None:
        """Record THIS thread's active-read verdict (see `_active_verdict_tls`)."""
        self._active_verdict_tls.value = active

    def _with_active_verdict(self, fn):
        """Wrap `fn` so a worker thread inherits THIS thread's verdict.

        Thread-local keeps two TUI lanes from erasing each other's, but
        `_fetch_active_usage` always runs on a pool worker that never read —
        measured 30/30 verdicts lost, and the consume gate never fired.
        """
        verdict = self._active_verdict()

        def _inherit(*args, **kwargs):
            self._record_active_verdict(verdict)
            return fn(*args, **kwargs)

        return _inherit

    def _active_verdict(self):
        """This thread's active-read verdict; a clean one if it never read."""
        from claude_swap.credentials import ActiveCredentials

        return getattr(self._active_verdict_tls, "value", None) or ActiveCredentials(
            "", False, False
        )

    @property
    def _active_keychain_unavailable(self) -> bool:
        return self._active_verdict().keychain_unavailable

    @property
    def _active_read_unreadable(self) -> bool:
        """Whether THIS thread's active-credential read outright FAILED
        (plaintext-file OSError), as opposed to a genuinely absent slot.

        ``keychain_unavailable`` alone misses this off macOS:
        ``_read_active_credentials``'s file-read-error arm returns
        ``ActiveCredentials(None, keychain_failed, keychain_failed)``, and
        ``keychain_failed`` stays False on Linux/WSL/Windows (there is no
        Keychain to fail there) — ``value is None`` is the only surviving
        signal of the three states (readable / genuinely absent / could not
        be read). Mirrors the ``is None`` guard ``_slot_token_dead`` already
        uses for the same tri-state on the backup side.
        """
        return self._active_verdict().value is None

    @property
    def _active_read_degraded(self) -> bool:
        return self._active_verdict().degraded

    def _read_account_credentials_ex(
        self, account_num: str, email: str, *, cached: bool = False
    ) -> tuple[str, bool]:
        return self._store._read_account_credentials_ex(
            account_num, email, cached=cached
        )

    def list_unclaimed_credentials(self) -> dict[str, dict]:
        """Internal safety copies preserved at switch time (diagnostics only).

        Write-only storage: entries are created when a switch displaces live
        credential bytes it could not attribute to the outgoing slot, and are
        never consumed automatically — recovery from any such state is the
        documented ``cswap login N``.
        """
        return self._store._list_unclaimed_credentials()

    # -- session profile lifecycle ----------------------------------------

    def _session_dir(self, account_num: str, email: str) -> Path:
        from claude_swap.session import session_dir_for

        return session_dir_for(self.backup_dir, account_num, email)

    def _token_status_lines(
        self, account_info: tuple[int, str, str, str, bool, str, str]
    ) -> list[str]:
        """Source-labelled token-status lines for one account's display row."""
        num, email, _org_name, org_uuid, is_active, creds, _alias = account_info
        if looks_like_api_key(creds):
            return []
        if is_active:
            line = _label_token_status("active profile", creds)
            return [line] if line is not None else []

        from claude_swap.session import (
            read_session_credentials,
            session_identity_drifted,
        )

        lines: list[str] = []
        session_dir = self._session_dir(str(num), email)
        session_creds = read_session_credentials(session_dir)
        if session_creds:
            if session_identity_drifted(session_dir, email, org_uuid):
                lines.append("session profile: ignored (different account)")
            else:
                line = _label_token_status("session profile", session_creds)
                if line is not None:
                    lines.append(line)
        backup_line = _label_token_status("stored backup", creds)
        if backup_line is not None:
            lines.append(backup_line)
        return lines

    def _live_session_pids(self, account_num: str, email: str) -> list[int]:
        """PIDs of Claude instances running against an account's session profile.

        Scan-shaped: an unreadable record contributes no PID. Fine for the
        usage heuristics that read this; a destructive guard must use
        ``_ensure_no_live_session``, which asks the readability question too.
        """
        from claude_swap.session import scan_live_sessions

        sessions, _ = scan_live_sessions(self._session_dir(account_num, email))
        return [s.pid for s in sessions]

    def _ensure_no_live_session(self, account_num: str, email: str, action: str) -> None:
        """Refuse a destructive operation while a session-mode claude is live.

        "We could not read the records" refuses too, and says so in its own
        words. This gates ``_bootstrap`` (Keychain entry deleted,
        ``.credentials.json`` overwritten) and slot removal, so treating an
        unreadable record as an absent one runs them under a live instance.
        """
        from claude_swap.session import scan_live_sessions

        pids = self._live_session_pids(account_num, email)
        if pids:
            raise SessionError(
                f"Account-{account_num} ({email}) has a live session-mode Claude "
                f"instance (PID {', '.join(map(str, pids))}). "
                f"Exit it first, then retry {action}."
            )
        session_dir = self._session_dir(account_num, email)
        _, unreadable = scan_live_sessions(session_dir)
        if unreadable:
            raise SessionError(
                f"Account-{account_num} ({email}) has {unreadable} session "
                f"record(s) that could not be read, so whether a Claude "
                f"instance is live cannot be determined. Inspect "
                f"{session_dir / 'sessions'} and remove or repair them, then "
                f"retry {action}."
            )

    def _invalidate_session_credentials(self, account_num: str, email: str) -> None:
        """Drop a session profile's credential material, keeping its history.

        The next `cswap run` fails the reuse check and re-bootstraps from
        backup; the bootstrap merges .claude.json, so the profile's own
        projects/history survive. Used when backup credentials change under
        an existing profile (e.g. --import --force).
        """
        from claude_swap.session import (
            clear_session_stale,
            delete_macos_keychain_entry,
        )

        session_dir = self._session_dir(account_num, email)
        if not session_dir.exists():
            return
        delete_macos_keychain_entry(session_dir)
        (session_dir / ".credentials.json").unlink(missing_ok=True)
        clear_session_stale(session_dir)
        self._logger.info(
            f"Invalidated session credentials for account {account_num}"
        )

    @staticmethod
    def _has_oauth_token_pair(credentials: str) -> bool:
        """Whether *credentials* carries non-empty access and refresh tokens."""
        data = oauth.extract_oauth_data(credentials)
        if not data:
            return False
        at = data.get("accessToken")
        rt = data.get("refreshToken")
        return isinstance(at, str) and bool(at) and isinstance(rt, str) and bool(rt)

    def _session_profile_ahead(
        self, account_num: str, email: str, org_uuid: str
    ) -> str | None:
        """The session profile's credential when it is a newer generation of
        this slot's family than the stored backup, else None.

        Claude rotates the token family inside a session profile and the
        backup never follows, so after any session that refreshed, the backup
        holds a consumed generation: activated, its first refresh gets
        invalid_grant. Generations are told apart by fingerprint and ordered
        by access-token issue time (``expiresAt``: every refresh, and every
        login, issues a token that expires later than the last), which also
        keeps a fresh re-login in the backup from reading as drift -- there
        the backup is the later one.

        Three shapes answer None outright: a profile that an in-session
        /login re-pointed at another account (a different family, not a
        newer generation of this one); a profile flagged stale (the backup
        moved under it while it was live, and cswap has already decided it
        re-bootstraps); and anything unreadable, because a read error is not
        evidence of drift. An unreadable identity file is the one exception:
        like ``session_identity_drifted`` it reads as "not drift" here, so
        the switch guard stays on its safe side; the adopting write, which
        needs positive evidence, checks the identity itself.
        """
        from claude_swap.session import (
            is_session_stale,
            read_session_credentials,
            session_identity_drifted,
        )

        session_dir = self._session_dir(account_num, email)
        if is_session_stale(session_dir):
            return None
        profile = read_session_credentials(session_dir)
        if (
            not profile
            or not self._has_oauth_token_pair(profile)
            or session_identity_drifted(session_dir, email, org_uuid)
        ):
            return None
        backup, unreadable = self._read_account_credentials_ex(account_num, email)
        if unreadable:
            return None
        if oauth.credential_fingerprint(profile) == oauth.credential_fingerprint(
            backup
        ):
            return None
        issued = oauth.extract_oauth_data(profile) or {}
        stored = oauth.extract_oauth_data(backup) or {}
        try:
            newer = float(issued.get("expiresAt") or 0) > float(
                stored.get("expiresAt") or 0
            )
        except (TypeError, ValueError):
            return None
        return profile if newer else None

    def _adopt_session_credential(
        self, account_num: str, email: str, org_uuid: str
    ) -> bool | None:
        """Capture a quiescent session profile's credential into the slot backup.

        The complement of ``_post_backup_write``: that direction invalidates
        a profile when the backup moves, this one advances the backup when
        the profile did. Without it a drifted backup is a landmine -- a
        switch activates a consumed generation whose first refresh gets
        invalid_grant, and the collector's backup path POSTs that dead grant
        and strikes a healthy slot -- and nothing ever defuses it, because
        the profile keeps passing the local reuse check and is never
        re-bootstrapped.

        Only while the profile is quiescent: a live claude is rotating that
        family and owns it. Decided and written under cswap's own lock, since
        ``_bootstrap`` and the consume gate's persist move the same two
        copies. The store write is deliberately the pure one:
        ``_post_backup_write`` would invalidate the very profile just
        captured, and the two now hold the same generation.

        Tri-state, because the usage fetch treats the two refusals
        differently:

        - True: the backup was advanced.
        - False: the profile is not ahead of the backup (same generation,
          behind a re-login, stale-marked, gone, or another account's), so
          the backup is the slot's credential truth and safe to refresh.
        - None: undecidable, and nothing was written. A claude is live
          against the profile, a session record could not be read (that
          family may still be rotating), the profile's identity could
          not be read, or the backup could not be read for the tier it
          keeps. ``session_identity_drifted`` reads an unreadable
          ``.claude.json`` as "not drift" -- the right degradation for a
          read-only fetch and for the switch guard, where refusing is the
          safe side -- but this is a WRITE: a profile that an in-session
          /login re-pointed at another account, and whose identity file
          then broke, would land a foreign credential in the slot's backup.
          Checked after the generation test, so a profile provably on the
          backup's generation still answers False with its identity gone.
        """
        with FileLock(self.lock_file):
            return self._adopt_session_credential_locked(account_num, email, org_uuid)

    def _adopt_session_credential_locked(
        self,
        account_num: str,
        email: str,
        org_uuid: str,
        *,
        entry: UsageEntry | None = None,
    ) -> bool | None:
        """Body of :meth:`_adopt_session_credential`; the caller holds
        ``self.lock_file``.

        Split out so swap and move, which hold the lock across their whole
        resolve-validate-mutate span (FileLock is non-reentrant), can adopt a
        slot's rotated session credential before relocating its backup.
        """
        from claude_swap.session import profile_is_quiescent, read_session_identity

        session_dir = self._session_dir(account_num, email)
        if not profile_is_quiescent(session_dir):
            return None
        profile = self._session_profile_ahead(account_num, email, org_uuid)
        if profile is None or not self._has_oauth_token_pair(profile):
            return False
        if entry is not None and entry.token_dead(
            stored_fp=oauth.credential_fingerprint(profile)
        ):
            return False
        if read_session_identity(session_dir) is None:
            return None
        # The profile's claude may hold another account's tier (a pin answers
        # its profile fetch with the pinned account's): the slot keeps its own.
        # An unreadable backup has no tier to keep: nothing is adopted.
        backup, unreadable = self._read_account_credentials_ex(account_num, email)
        if unreadable:
            return None
        from claude_swap import pin as _pin

        profile = self._keep_slot_tier(account_num, backup, profile)
        profile = _pin.without_pinned_ids(self, profile)
        # attributed=True: `profile` came from THIS slot's own session
        # directory (`_session_dir(account_num, email)`), never another
        # slot's — a rotation of this account's own lineage, not a
        # cross-slot write.
        self._store._write_account_credentials(
            account_num, email, profile, attributed=True
        )
        self._logger.info(
            f"Adopted account {account_num}'s session profile credential "
            "into its backup"
        )
        return True

    def _adopt_before_relocation(
        self, account_num: str, email: str, org_uuid: str, action: str
    ) -> None:
        """Advance a slot's backup to its session profile's generation before
        swap or move relocates that backup. The caller holds ``self.lock_file``
        and has passed ``_ensure_no_live_session`` for the slot.

        Swap and move carry the BACKUP to the new slot key. The profile's
        hashed Keychain item cannot follow (its service name hashes the old
        path) and is deleted with the old key. After a session that refreshed,
        that item holds the family's newest generation and the backup a
        consumed one, so relocating without adopting seeds the destination
        profile from a grant whose first refresh gets invalid_grant -- and the
        fresh generation is gone with the old item. Same contract as the switch
        guard: adopt when the profile is ahead and nothing runs against it;
        refuse only when adoption is undecidable while the profile is provably
        ahead, since proceeding would carry the consumed generation silently.
        """
        adopted = self._adopt_session_credential_locked(account_num, email, org_uuid)
        if adopted is None and self._session_profile_ahead(
            account_num, email, org_uuid
        ):
            raise SessionError(
                f"Account-{account_num} ({email}) has a session profile whose "
                "credential has rotated past the stored backup, and it could "
                "not be adopted into the backup: the profile's identity file "
                "(.claude.json) could not be read, or a Claude instance started "
                "against it just now. Relocating the backup would carry a "
                "consumed generation and lose the fresh one. Re-login inside "
                f"the profile ('cswap run {account_num}', then /login) so its "
                f"identity is rewritten, then retry {action}."
            )

    def _delete_session_profile(self, account_num: str, email: str) -> None:
        """Remove an account's session profile dir and its keychain entry.

        Keychain first, and unconditionally: the hashed service name is
        derived from the dir PATH, which this call always has, so the entry
        is deletable whether or not the dir is still there.

        The stale marker is a SIBLING of the dir, so ``rmtree`` does not take
        it: clear it explicitly, or the next profile created for this same
        slot+email inherits a re-bootstrap flag nothing set for it.
        """
        from claude_swap.session import (
            clear_session_stale,
            delete_macos_keychain_entry,
        )

        session_dir = self._session_dir(account_num, email)
        # NOT under an `exists()` guard. swap and move relocate the profile
        # with `os.replace` and only then prune the old slot key, so by the
        # time this runs the old dir is exactly what no longer exists -- and
        # the keychain entry does not follow a relocated dir, because its
        # service name hashes the path. Guarding the delete on the dir left
        # that entry, holding the account's rotated tokens, at a name no
        # command names again: `purge` builds its list from the profile dirs
        # that still exist, so it never reaches it either.
        delete_macos_keychain_entry(session_dir)
        if session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)
        # NOT under that `if`. The marker lives OUTSIDE the dir, so it
        # outlives it: `purge` removes profile dirs (`iterdir()` + `is_dir()`)
        # and leaves the dot-file beside them by design. Early-returning on
        # the missing dir left that marker for the next profile in this slot,
        # which then re-bootstraps on a flag nothing set for it.
        cleared = clear_session_stale(session_dir)
        if session_dir.exists() or not cleared:
            # Both removals tolerate a denied dir, which is right -- the
            # caller has already deleted the credentials and must reach the
            # roster write. But it arrives there with the profile still on
            # disk, so an INFO saying it was removed is the only record, and
            # it is wrong. The surviving stale marker also makes the next
            # run's stale arm re-fire on this slot forever.
            self._logger.warning(
                "Could not fully remove account %s's session profile at %s; "
                "credentials are gone but the profile dir and/or its stale "
                "marker survive (check permissions on it and its parent).",
                account_num, session_dir,
            )
            return
        self._logger.info(
            f"Removed session profile for account {account_num} at {session_dir}"
        )

    def _init_sequence_file(self) -> None:
        """Initialize sequence.json if it doesn't exist."""
        if not self.sequence_file.exists():
            init_data = {
                "activeAccountNumber": None,
                "lastUpdated": get_timestamp(),
                "sequence": [],
                "accounts": {},
            }
            self._write_json(self.sequence_file, init_data)

    def _get_sequence_data(self) -> dict | None:
        """Get sequence data. None ONLY when the roster does not exist yet.

        `strict=True` because ~59 call sites read this and 27 of them write
        the result back through `or {}` — so a torn or unreadable
        `sequence.json` read as "no accounts" and the next write rebuilt the
        roster from nothing. Measured on a torn file with a resident slot 1:
        `add_account` collapsed `_get_next_account_number` to 1, overwrote the
        live credential backup at :2934, and THEN died at :2941 with a raw
        TypeError that `cli.py`'s `except ClaudeSwitchError` does not catch —
        so `--json` emitted no envelope at all.

            before  sha256:296e3
            raised  TypeError    is_ClaudeSwitchError=False
            after   sha256:6aabc    DESTROYED
            with strict: ConfigError, backup unchanged

        Guarding each caller was the alternative and it is 27 edits that the
        28th forgets. This is the reader; the distinction belongs here."""
        return self._read_json(self.sequence_file, strict=True)

    def _get_next_account_number(self) -> int:
        """Get next account number."""
        data = self._get_sequence_data()
        if not data or not data.get("accounts"):
            return 1

        account_nums = [int(k) for k in data["accounts"].keys()]
        return max(account_nums, default=0) + 1

    def _get_current_account(self) -> tuple[str, str] | None:
        """Current ``(email, organization_uuid)`` from ``.claude.json``.

        Delegates so there is ONE reader: two copies of this drifted apart
        once already, over whether a null ``accountUuid`` normalises to "".
        """
        triple = self._get_current_identity_triple()
        return None if triple is None else triple[:2]

    def _get_current_identity_triple(self) -> tuple[str, str, str] | None:
        """``(email, org_uuid, account_uuid)`` from ONE read of ``.claude.json``.

        ``add_account`` used to read the config for its identity and again
        near the write. A ``/login`` landing in between pairs one account's
        token with another's metadata -- the exact class
        ``_reject_foreign_credential_capture`` exists to close, so the guard
        must not widen it.
        """
        config_path = self._get_claude_config_path()
        if not config_path.exists():
            return None
        return self._identity_triple_of(self._read_json(config_path))

    @staticmethod
    def _identity_triple_of(data: dict | None) -> tuple[str, str, str] | None:
        """``(email, org_uuid, account_uuid)`` a parsed ``.claude.json`` names,
        for a caller that also needs the text it read."""
        if not data:
            return None
        oauth_account = data.get("oauthAccount", {})
        email = oauth_account.get("emailAddress", "")
        if not email:
            return None
        return (
            email,
            oauth_account.get("organizationUuid", "") or "",
            oauth_account.get("accountUuid", "") or "",
        )

    def _unattributed_live_login(
        self, *, ask_server: bool, reason: str
    ) -> "tuple[str, str] | None":
        """Last resort when a witness `_live_login_identity` needs is missing.

        Never the raw config identity: under a splice that value is the
        pin's, and a witness gap has not established it is anything else.
        Asks the oracle, the one independent read left; answers ``None``
        when it too cannot say, matching `current_account_number`'s
        "no guessed slot" guarantee.

        Logged once per reason per process — the witness gap is a
        persistent state, not an event, and every scheduled caller
        (`_tick_inner`, the sleep shortener, a per-slot token check) would
        otherwise re-log it every poll for as long as it stays there.
        """
        key = (reason, "", "live-login-unattributed")
        warned = getattr(self, "_provenance_warned", None)
        if warned is not None and key not in warned:
            warned.add(key)
            self._logger.warning(
                "live login identity unattributed (%s); asking the oracle",
                reason,
            )
        resolved = self._login_identity_from_the_oracle(ask_server=ask_server)
        return (resolved[0], resolved[1]) if resolved is not None else None

    def _forget_live_login_warnings(self) -> None:
        """Clear the witness-gap dedupe keys on a clean resolution.

        The gap is a persistent state; a discard's absence is a no-op, so
        calling this on every attributed exit costs nothing and lets the
        NEXT gap log again instead of staying silent forever once one has
        fired (the same shape as `_fetch_active_usage` and
        `_resync_rotated_backup`'s own discard on their clean exits).

        ``getattr``, not `self._provenance_warned` directly: this runs on
        `_live_login_identity`'s ordinary, most-taken exit, which many
        tests reach through a bare `ClaudeAccountSwitcher.__new__` double
        that skips `__init__` (and so never sets the attribute) because
        the scenario under test has nothing to do with this dedupe.
        """
        warned = getattr(self, "_provenance_warned", None)
        if warned is None:
            return
        for reason in ("no recorded active slot", "recorded slot has no email"):
            warned.discard((reason, "", "live-login-unattributed"))

    def _live_login_identity(
        self, *, ask_server: bool = True
    ) -> "tuple[str, str] | None":
        """(email, org) of the LIVE LOGIN, which is not always what the file says.

        `~/.claude.json`'s oauthAccount carries two facts now. Claude Code
        reads it as the owner of any bridge it creates, and `_perform_switch`
        writes the PINNED account there so a live Remote Control session
        survives a rotation. cswap reads the same field to answer "who is
        logged in", and after a rotation that answer is the pin.

        This function answers who is logged in. `_get_current_account()`
        plus `_find_account_slot()` answers from the config alone, which
        after a rotation is the pin, so a caller asks here instead.

        `_get_current_account` KEEPS its literal meaning — what the config
        holds — because `_live_identity_matches` is a TOCTOU re-check that
        must compare against the literal live value, and a caller re-reading
        the config under a lock is asking a different question from a caller
        asking who is logged in.

        When the config names the pin, the roster is the other witness: the
        switch updates `activeAccountNumber` in the SAME transaction that
        writes the config, so it cannot lag. Anything else is returned
        unchanged, so an UNMANAGED login still resolves to nothing — which is
        the guarantee `current_account_number`'s docstring exists to keep.

        `ask_server=False` for a caller inside the locks: the memo when it is
        warm, the recorded slot when it is not. See the resolver it forwards to.
        """
        identity = self._get_current_account()
        if identity is None:
            return None
        email, org_uuid = identity
        try:
            # THE RECORD IS NOT THE ONLY WITNESS THAT A PIN IS WIRED. A torn
            # or absent record reads identically to "nothing pinned" here;
            # `apply_pin(None, ...)`'s clear ordering is a second way to
            # reach the same state (it removes the record before it
            # un-splices the config, and that un-splice can fail and never
            # run). Either way, the wiring outliving the record means
            # `identity` may still be a pin's forged value even though the
            # record reads nothing pinned. `_config_names_the_pin` covers
            # both witnesses and is shared with `add_account`, which must
            # never disagree with this resolver over what counts as spliced.
            spliced = self._config_names_the_pin(email, org_uuid)
        except Exception:  # noqa: BLE001 — an optional extra cannot break this
            return identity
        # THE COMPOSITE. Comparing the email alone cannot tell a splice from a
        # genuine `claude /login` into a SAME-EMAIL sibling — a personal
        # account at the address of an org one, which this codebase states is
        # legitimate. That login rewrites `oauthAccount` without moving
        # `activeAccountNumber`, so an email-only test read it as a splice and
        # handed back the roster's slot: the refresh path then wrote the
        # personal credential over the org account's stored backup.
        # SPLICED, PINNED IDENTITY UNKNOWN falls through to the recorded-slot
        # / local-credential resolution below rather than the oracle-or-None
        # helper: that answers from local bytes with no network, and `None`
        # here would send `_perform_switch_locked` down the no-backup
        # direct-activation path, leaving the outgoing slot's stored backup
        # stale (its rotation unrecorded) instead of updated.
        if not spliced:
            self._forget_live_login_warnings()
            return identity
        data = self._get_sequence_data() or {}
        recorded = data.get("activeAccountNumber")
        if recorded is None:
            return self._unattributed_live_login(
                ask_server=ask_server, reason="no recorded active slot"
            )
        slot = (data.get("accounts") or {}).get(str(recorded))
        if not isinstance(slot, dict) or not slot.get("email"):
            return self._unattributed_live_login(
                ask_server=ask_server, reason="recorded slot has no email"
            )
        # A SPLICE MOVES THE CONFIG AND NOTHING ELSE. Logging in AS the pinned
        # account writes the same value into `oauthAccount` -- and that login
        # is the documented repair for a dead pin credential -- so the two
        # states are identical in the config and have to be told apart
        # somewhere else. The credential is where they differ: after a splice
        # the roster's active account is still the one authenticated, after a
        # login it is not. Without this, the repair path reaches `add_account`
        # naming the ACTIVE slot, stores the pin's fresh credential there, and
        # leaves the pin's own slot holding the dead one.
        self._forget_live_login_warnings()
        if self._live_credential_is(str(recorded), slot["email"]) is False:
            # Not the recorded slot's credential, and not thereby the pin's:
            # a newer generation of the same account and a login as any other
            # account look identical from here. The server says whose it is.
            # When it cannot, the recorded slot stands: resolving to the pin
            # sends the usage path to restore the pin's grant over a login it
            # never attributed, which is a switch nobody asked for.
            resolved = self._login_identity_from_the_oracle(
                ask_server=ask_server
            )
            if resolved is not None:
                return (resolved[0], resolved[1])
        return (slot["email"], slot.get("organizationUuid", "") or "")

    def _live_credential_is(self, num: str, email: str) -> "bool | None":
        """Whether the credential in the live store is this slot's stored one.

        THREE ANSWERS, and the third is the point. ``False`` means both stores
        were read and neither token matched — positive evidence of a different
        credential. ``None`` means one of them could not be read, which is an
        ordinary state and not a mismatch: a Mac keychain that declines this
        process reads as absent while the daemon above it reads the same slot
        fine. Folding those two together would switch the un-splice off on
        exactly the machines it was written for.

        Compared on EITHER token, so rotating one of them does not read as a
        different account. Measured against a seven-slot roster: the live pair
        matched the roster's active slot on both tokens, and no other slot on
        either.

        NEVER RAISES: it runs on the path that answers "who is logged in".
        """
        def _oauth(blob):
            if isinstance(blob, str):
                blob = json.loads(blob)
            return ((blob or {}).get("claudeAiOauth") or {})

        # THE STORE FIRST, the plaintext file second. On macOS the live
        # credential may be in the Keychain with no file at all, and the file
        # read then raises -- so this answered None on every call, and the
        # tri-state's two consumers went quiet in OPPOSITE directions
        # (`is True` never fires, `is False` never fires).
        #
        # `degraded`, NOT `keychain_unavailable`. The latter is hard-coded
        # False on the one arm that matters here -- a failed Keychain read
        # COVERED by the plaintext file -- so it is absent exactly when there
        # is a value to compare, and those bytes are a stale generation
        # because Claude Code rotates keychain-only. Comparing them answers
        # `False`, a mismatch, about the account that IS logged in. `degraded`
        # is set on every arm the other flag is, so nothing is lost by it.
        #
        # The file stays as the fallback because not every caller holds a
        # fully built switcher: the seam is reached from `pin.py` with an
        # instance that has a config reader and no credential store.
        raw = None
        try:
            active = self._read_active_credentials()
            if active.degraded:
                return None
            raw = active.value or None
        except Exception:  # noqa: BLE001 — no store here; try the file
            raw = None
        try:
            if raw is None:
                raw = get_credentials_path().read_text(encoding="utf-8")
            live = _oauth(json.loads(raw))
        except Exception:  # noqa: BLE001 — unreadable is not a mismatch
            return None
        try:
            mine = _oauth(self.read_account_credentials(num, email))
        except Exception:  # noqa: BLE001 — unreadable is not a mismatch
            return None
        if not live or not mine:
            return None
        for key in ("refreshToken", "accessToken"):
            if live.get(key) and live.get(key) == mine.get(key):
                return True
        # A refresh rotates BOTH tokens; the lineage stamp survives it, to
        # within a second: Claude Code writes it back as now + the server's
        # refresh_token_expires_in, so it jitters by the seconds the server
        # truncated and the milliseconds the client added. Measured on one
        # host, three slots' backups against their previous generation: 105,
        # 377 and 819 ms apart; equality read all three as a different login
        # and flipped the resolver. A fresh login is minutes to weeks away.
        try:
            live_at = float(live.get("refreshTokenExpiresAt") or 0)
            mine_at = float(mine.get("refreshTokenExpiresAt") or 0)
        except (TypeError, ValueError):
            return False
        if live_at and mine_at and abs(live_at - mine_at) <= _LINEAGE_STAMP_JITTER_MS:
            return True
        return False

    def _live_identity_matches(self, email: str, org_uuid: str) -> bool:
        """Whether the live config identity is (email, org_uuid) right now.

        The under-lock TOCTOU identity re-check of the rotated-backup resync,
        and of the locked refresh for a login that does not say whose it is
        (``_live_login_is_slots``): a switch or /login landing between a
        caller's pre-lock read and its lock acquisition changes this identity,
        and a mismatch means the live store is no longer the caller's account
        — nothing there is its to adopt, consume, or overwrite. Compares the
        organization too: two managed slots may share an email across orgs.

        Asks `_live_login_identity`, not the config field directly. The splice
        writes the pin there and it STAYS, so a literal read answers False for
        the account that is logged in on every pass, not for a race window —
        which silently disabled the rotated-backup resync and deferred the
        usage fetch to USAGE_TOKEN_EXPIRED. It still detects a switch or a
        /login landing in the gap, because both move the roster inside the
        same critical section.

        NO NETWORK: every caller holds Claude Code's credential lock, so the
        resolver is asked memo-only.
        """
        identity = self._live_login_identity(ask_server=False)
        return identity is not None and identity == (email, org_uuid or "")

    def _login_ids_without_pin_stamp(self, creds: str):
        """The account ids a login carries, minus the pinned account's stamp.

        Under a pin Claude Code stamps the pinned account's ids on whatever
        login is live, so they say nothing about whose login it is. Without a
        pin the ids are read as they are.
        """
        from claude_swap import pin

        return oauth.login_account_ids(pin.without_pinned_ids(self, creds))

    def _live_login_is_slots(
        self, live: str, account_num: str, email: str, org_uuid: str
    ) -> bool:
        """Whether the live store, as just read under the lock, is still slot
        ``account_num``'s: the locked refresh's check that no switch or
        sign-in replaced the login since its pre-lock read.

        The account ids the login carries (``oauth.login_account_ids``)
        decide, as they do in ``_active_slot``: the slot they name is the
        owner, and a slot they rule out is not, whatever the config names.
        Under a pin the pinned account's stamp is not counted as ids.
        The config cannot decide for such a login. Another host can relabel
        it while the login stays (see ``_active_slot``), and going by it
        would leave an expired login that never moved unrefreshed for as long
        as the label is wrong.

        The config decides (``_live_identity_matches``) when the ids settle
        nothing: a login without them, an empty or non-OAuth store, a slot
        with no recorded uuid.
        """
        ids = self._login_ids_without_pin_stamp(live)
        if ids:
            data = self._get_sequence_data() or {}
            owner = self._slot_for_login_ids(data, *ids)
            if owner is not None:
                return owner == str(account_num)
            account = data.get("accounts", {}).get(str(account_num), {})
            if self._login_ids_fit_slot(account, *ids) is False:
                return False
        return self._live_identity_matches(email, org_uuid)

    def _is_default_login_from_another_profile(
        self, email: str, org_uuid: str
    ) -> bool:
        """Whether this slot is the default profile's login while this process
        reads another profile (``CLAUDE_CONFIG_DIR``, a session shell).

        Read from the default profile's config on purpose: the identity this
        process resolves as current is the other profile's.
        """
        default_config = get_default_global_config_path()
        if self._get_claude_config_path() == default_config:
            return False
        if not default_config.exists():
            return False
        account = (self._read_json(default_config) or {}).get("oauthAccount") or {}
        return (
            account.get("emailAddress", ""),
            account.get("organizationUuid", "") or "",
        ) == (email, org_uuid or "")

    def _resolved_matches_slot_identity(
        self, account_num: str, resolved: dict
    ) -> bool | None:
        """Whether an oracle-resolved identity is this slot's account.

        ``resolved`` is a ``fetch_oauth_profile`` result (non-empty
        ``uuid``; ``email``/``organizationUuid`` possibly None). Uuid-first,
        like ``_classify_outgoing_credential``: uuids are stable where an
        email can be recycled across accounts. Tri-state:

        - True: same account (uuid match with a compatible org, or —
          when the slot has no stored uuid — an exact (email, org) match
          with the resolved org structurally present).
        - False: definitively another account (uuid conflict, a matching
          email under a different org — sibling accounts share emails
          across orgs — or a structurally complete resolved identity
          that matches neither field). Safe to cache.
        - None: unverifiable (slot has no uuid and the resolved identity
          is too partial to condemn or affirm). Must be treated like a
          probe failure — never cached.
        """
        own = self.account_identity(account_num)
        r_uuid = (resolved.get("uuid") or "").strip()
        r_email = resolved.get("email")
        r_org = resolved.get("organizationUuid")
        if r_uuid and own["uuid"]:
            # uuid is globally unique; the org only corroborates, so a
            # missing org on either side is tolerated (mirrors
            # _classify_outgoing_credential's own-rotated check).
            return r_uuid == own["uuid"] and (
                not r_org or not own["organizationUuid"]
                or r_org == own["organizationUuid"]
            )
        # Slot predates uuid tracking (add-token placeholder). Email alone
        # cannot affirm ownership — the same email legitimately exists
        # across personal/org accounts (the reason _live_identity_matches
        # compares the org too). Affirm only an exact (email, org) match
        # with the resolved org structurally present; a missing resolved
        # org is indistinguishable from a personal account, so it is
        # unverifiable — never affirmative, never condemning. On a match,
        # record the resolved uuid so future verdicts are uuid-positive.
        if r_email and r_email == own["email"]:
            if r_org is None:
                return None
            if (r_org or "") == own["organizationUuid"]:
                self.backfill_account_uuid(
                    account_num, r_uuid,
                    expected_email=r_email, expected_org=r_org or "",
                )
                return True
            return False
        if r_email and r_org is not None:
            return False
        return None

    def _lineage_key(
        self, account_num: str, email: str, fingerprint: str
    ) -> tuple[str, str, str, str, str, str]:
        """``_probe_verdicts`` key for a credential lineage, bound to the
        caller's account email AND the slot's full stored identity (email,
        org, uuid): a slot re-created for a different account — same
        number, same email across orgs, even an add-token record whose
        stored email changed while org and uuid stayed blank — must not
        inherit verdicts issued for its predecessor. Any mismatch on any
        component makes the lookup MISS (conservative: re-probe). Built
        fresh at every consult; slot mutations hold the account FileLock,
        so a consult under that lock also revalidates the identity the
        verdict was issued against.

        Accepted identity-model limit, not closed here: a uuid-less,
        org-less record removed and re-added with the SAME email is
        indistinguishable from its predecessor — the (email, org)
        composite IS identity for such records throughout the codebase
        (the switch-path classifier shares the property), so a slot
        generation counter would add state without adding evidence."""
        own = self.account_identity(account_num)
        return (
            account_num, email, own["email"], own["organizationUuid"],
            own["uuid"], fingerprint,
        )

    @staticmethod
    def _find_account_slot(
        data: dict, email: str, organization_uuid: str
    ) -> str | None:
        """Return the slot key for the account matching (email, organizationUuid), else None."""
        for num, account in data.get("accounts", {}).items():
            if (account.get("email") == email and
                    account.get("organizationUuid", "") == organization_uuid):
                return num
        return None

    @staticmethod
    def _login_ids_fit_slot(
        account: dict, account_uuid: str, organization_uuid: str
    ) -> bool | None:
        """Whether a login carrying these ids (``oauth.login_account_ids``)
        is this slot's account.

        True when the slot's recorded uuid is the login's and the
        organisations agree, or one side records none. False when the uuid
        differs, or is the same under another organisation: one person's
        accounts in two organisations share a uuid. None when the slot
        records no uuid, which neither confirms it nor rules it out.
        """
        own_uuid = (account.get("uuid") or "").strip()
        if not own_uuid:
            return None
        if own_uuid != account_uuid:
            return False
        own_org = account.get("organizationUuid", "") or ""
        return (
            not organization_uuid or not own_org or organization_uuid == own_org
        )

    @classmethod
    def _slot_for_login_ids(
        cls, data: dict, account_uuid: str, organization_uuid: str
    ) -> str | None:
        """The one slot a login carrying these ids belongs to, else None.

        When the uuid fits several slots, only a slot that records the
        login's own organisation is named.
        """
        accounts = data.get("accounts", {})
        fits = [
            num for num, account in accounts.items()
            if cls._login_ids_fit_slot(account, account_uuid, organization_uuid)
        ]
        if len(fits) > 1:
            fits = [
                num for num in fits
                if organization_uuid
                and (accounts[num].get("organizationUuid", "") or "")
                == organization_uuid
            ]
        return fits[0] if len(fits) == 1 else None

    def _active_slot(
        self, data: dict, identity: tuple[str, str], *, cached: bool = True
    ) -> tuple[str | None, ActiveCredentials | None]:
        """The slot whose login the live store holds, and the read of the
        live store that decided it (None when no read was made).

        ``identity`` is the account ``.claude.json`` names
        (``_get_current_account``). That label and the live login have
        separate writers. At startup Claude Code (read in 2.1.322 and
        2.1.332) can rewrite ``oauthAccount`` from the token that process
        holds, so a host signed in to another account, such as Claude
        Desktop's Code tab, relabels the config it shares with the command
        line while the command line's login stays (#489). The login is the
        account in use, so it decides, in this order:

        1. the account ids the login carries (``oauth.login_account_ids``),
           when they fit one slot; under a pin the pinned account's stamp is
           not counted as ids;
        2. the stored backup that holds the login's lineage: the labelled
           slot's if it does, else another slot's if exactly one does;
        3. the label.

        A slot the ids rule out is never the answer, whatever its backup or
        the label says. The answer is None when that leaves no slot: the
        login is then not a managed account's.

        The label alone answers when the live store cannot be read for
        certain (a read error, nothing stored, or a Keychain failure that a
        fallback file covered), and with ``CLAUDE_SECURESTORAGE_CONFIG_DIR``
        set, when Claude Code reads its login from another store than this
        read does. A backup that is absent or unreadable holds nothing.

        ``cached`` picks the backup reads: the display cache for views and
        the engine, fresh reads for a caller that acts on the answer. The
        answer itself licenses no write. The checks made under a lock before
        a credential is written (``_live_login_is_slots``,
        ``_live_identity_matches``, ``_classify_outgoing_credential``) are
        separate from it.
        """
        label_slot = self._find_account_slot(data, *identity)
        accounts = data.get("accounts", {})
        if not accounts or os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR"):
            return label_slot, None
        try:
            active = self._read_active_credentials()
        except Exception:
            self._logger.debug("live credential read failed", exc_info=True)
            return label_slot, None
        live = active.value
        if not live or active.keychain_unavailable or active.degraded:
            return label_slot, active
        ruled_out: set[str] = set()
        ids = self._login_ids_without_pin_stamp(live)
        if ids:
            owner = self._slot_for_login_ids(data, *ids)
            if owner is not None:
                return owner, active
            ruled_out = {
                num for num, account in accounts.items()
                if self._login_ids_fit_slot(account, *ids) is False
            }
        fingerprint = oauth.credential_fingerprint(live)

        def holds(num: str) -> bool:
            backup = self._read_account_credentials(
                num, accounts[num].get("email", ""), cached=cached
            )
            return bool(backup) and (
                backup == live
                or oauth.credential_fingerprint(backup) == fingerprint
            )

        if (
            label_slot is not None
            and label_slot not in ruled_out
            and holds(label_slot)
        ):
            return label_slot, active
        holders = [
            num for num in accounts
            if num != label_slot and num not in ruled_out and holds(num)
        ]
        if len(holders) == 1:
            return holders[0], active
        return (None if label_slot in ruled_out else label_slot), active

    def _account_exists(self, email: str, organization_uuid: str) -> bool:
        """Check if account exists by (email, organizationUuid) composite key."""
        data = self._get_sequence_data()
        if not data:
            return False
        return self._find_account_slot(data, email, organization_uuid) is not None

    def _account_kind(self, account_num: str | None) -> str:
        """Stored kind for a managed slot: ``"api_key"`` or ``"oauth"`` (default).

        Slots added before this field existed have no ``kind`` and read as
        ``"oauth"`` (back-compat).
        """
        if account_num is None:
            return "oauth"
        data = self._get_sequence_data() or {}
        record = data.get("accounts", {}).get(str(account_num), {})
        return "api_key" if record.get("kind") == "api_key" else "oauth"

    def _reject_identity_drift_since_verify(
        self, verified: tuple[str, str, str]
    ) -> None:
        """Refuse when the active identity moved during the ownership check.

        ``add_account`` verifies a credential over the network and then reads
        ``.claude.json`` again for the bytes it stores. A ``/login`` landing in
        that window puts one account's identity on another's credential -- the
        same LABELLED-one/CONTAINS-another shape
        ``_reject_foreign_credential_capture`` exists to close, by a different
        door. BOTH write paths need this: ``slot=None`` on a registered account
        is the branch the menu bar, the TUI and a bare ``--add-account`` take.
        """
        now = self._get_current_identity_triple()
        if now == verified:
            return
        # A PIN GIVES THIS FIELD A SECOND WRITER. The switch splices the pinned
        # identity in and the daemon's carry writes the account now signed in,
        # so it swings between the two with nobody logging in -- and a guard
        # that refuses on any difference refuses on the swing, advising a re-run
        # that has the same odds because nothing is in flight.
        #
        # ASKED THROUGH THE SEAM, and False whenever it cannot tell: this answer
        # only ever SUPPRESSES a refusal, and a refusal writes nothing. A
        # machine without the extra keeps the strict guard, which is the right
        # default when there is no second writer to explain the move.
        try:
            from claude_swap import pin as _pin

            if _pin.identity_move_is_not_a_login(self, verified, now):
                return
        except Exception:  # noqa: BLE001 — an optional extra cannot add a refusal
            pass
        raise ConfigError(
            f"The active account changed while {verified[0]} was being "
            f"verified (now {(now[0] if now else '') or 'unknown'}). Nothing "
            f"was changed. Re-run when no other login is in flight."
        )


    def _reject_credential_drift_since_verify(self, verified: str) -> None:
        """Refuse when the credential store rotated during the ownership check.

        The identity guard sees a ``/login`` because that moves
        ``oauthAccount``. A plain refresh of the SAME account does not: the
        identity is unchanged and only the credential moved. Storing the
        pre-refresh bytes hands the slot a generation the server has already
        retired, so the slot's next refresh gets ``invalid_grant``.

        ``credential_fingerprint`` is LINEAGE identity -- it hashes the refresh
        token, so an access-token-only rotation compares equal on purpose. A
        difference therefore means the lineage advanced, not merely that bytes
        changed.

        Unreadable is UNVERIFIABLE, not a refusal: this can only ever add a
        refusal, and a store that cannot be re-read is the fail-open case the
        ownership guard already treats that way.
        """
        try:
            now = self._read_capture_credentials()
        except Exception:  # noqa: BLE001 -- unreadable is unverifiable
            return
        if not now:
            return
        before = oauth.credential_fingerprint(verified)
        after = oauth.credential_fingerprint(now)
        if before is None or after is None or before == after:
            return
        raise ConfigError(
            "The stored credential rotated while it was being verified. "
            "Nothing was changed. Registering the pre-rotation generation "
            "would hand the slot a credential the server has already "
            "retired. Re-run when no refresh is in flight."
        )

    def _reject_foreign_credential_capture(
        self, creds: str, email: str, org_uuid: str, account_uuid: str
    ) -> str:
        """Guard for ``add_account``: the stored token must be THIS account's.

        ``add_account`` reads the IDENTITY from ``.claude.json``'s
        ``oauthAccount`` and the CREDENTIAL from the keychain/file store.
        Those are two different sources and nothing made them agree.

        Measured in the field: a session registered one account's address
        and the slot received a different account's token — an ssh session had
        ``.claude.json`` renamed to the new profile while the live keychain
        item still held the original account's credential. The slot ends up
        LABELLED one account and CONTAINING another, so every later switch to
        it logs the wrong user in and ``--status`` shows a name that is not
        whose token is stored. Nothing surfaces the disagreement.

        ``fetch_oauth_profile`` already answers exactly this ("whose token is
        this") and the autoswitch identity oracle already uses it. Compared
        UUID-FIRST, like ``_resolved_matches_slot_identity``: uuids are stable
        where an email can be recycled across accounts, so the EMAIL decides
        only when the slot carries no uuid to compare. The org is corroborated
        either way -- a uuid match under a disagreeing org is another account.

        An expired ACCESS token is UNRESOLVABLE here, not refreshed. A live
        refresh token would revive it, but spending that grant is a
        coordinated transition everywhere else in this class -- under the
        account FileLock and CC's credential locks, with the successor
        persisted to BOTH stores, because an accepted rotation retires its
        predecessor server-side. Refreshing here would strand the active store
        on the spent generation, and on the refusal path would discard the
        only live copy of that lineage. Detecting an expired FOREIGN
        credential is real and belongs on that machinery, not here; the field
        incident's shape is a live token, which this still catches.

        ADVISORY, in the same direction the oracle is everywhere else: a
        ``None`` answer means UNRESOLVABLE (offline, 401, schema drift), never
        "wrong", and must not block a registration that worked before this
        guard existed. Only a resolved identity that DISAGREES refuses. One
        level down, ``organizationUuid: None`` means the profile response
        carried no organization block at all — structurally ABSENT, not
        "personal". That is unverifiable ONLY about the org, exactly like the
        class's own ``_resolved_matches_slot_identity``: its
        ``if r_org is None: return None`` sits inside the branch where the
        email already matches, so it never excuses a disagreeing email --
        only a matching email gets the benefit of an absent org.
        """
        def unverified(why: str) -> str:
            # Fail-open, but never silently: registering with the ownership
            # question unanswered is the state the field incident was in.
            print(
                f"{accent('Notice:')} could not verify that the stored "
                f"credential belongs to {email} ({why}). Registering anyway; "
                f"re-run where the check can complete to confirm."
            )
            return creds

        oauth_data = oauth.extract_oauth_data(creds)
        if oauth_data is not None and not (
            oauth_data.get("accessToken") or oauth_data.get("refreshToken")
        ):
            # Claude Code empties both tokens in place after ``invalid_grant``.
            # That is provably unusable, not unverifiable: registering it
            # would overwrite a working backup (same shape as the switch
            # path's ``"wiped"`` classification).
            raise ConfigError(
                f"The stored credential for {email} has no access or refresh "
                f"token (Claude Code clears both after a rejected refresh). "
                f"Nothing was changed. Log in as {email} again, then re-run."
            )
        token = oauth.extract_access_token(creds)
        if not token:
            return unverified("no access token to resolve")
        if oauth_data and oauth.is_oauth_token_expired(oauth_data.get("expiresAt")):
            # Unresolvable, exactly like an offline profile fetch. NOT a
            # refresh: consuming a grant retires its predecessor server-side,
            # and every other caller that does it holds the account FileLock
            # and CC's credential locks and persists the successor to BOTH
            # stores. A bare refresh here would leave the active store on the
            # spent generation, and on the refusal path would discard the only
            # live copy of that lineage.
            return unverified("the access token is expired")
        profile = oauth.fetch_oauth_profile(token)
        if not profile:
            return unverified("the identity lookup did not resolve")
        # Uuid first, like ``_resolved_matches_slot_identity``: uuids are
        # stable where an email can be recycled across accounts. The EMAIL is
        # consulted only without a stored uuid; the org block below runs on
        # both arms.
        seen_uuid = (profile.get("uuid") or "").strip()
        if account_uuid:
            # Falls THROUGH to the org corroboration below on a match. Returning
            # here would accept a uuid match under a disagreeing org, which
            # ``_resolved_matches_slot_identity`` calls another account
            # whenever BOTH orgs are present -- and it would make the org
            # message below unreachable for every config Claude Code writes,
            # since those all carry a uuid. This guard is stricter than the
            # sibling when one side's org is absent, deliberately: a capture
            # is a one-time write, not a per-switch check.
            if seen_uuid != account_uuid:
                raise ConfigError(
                    f"The stored credential does not belong to {email}: the "
                    f"token resolves to account {seen_uuid}, not {account_uuid}. "
                    f"Nothing was changed. This happens when the config names "
                    f"one account while the credential store still holds "
                    f"another's token (e.g. a renamed .claude.json over a live "
                    f"keychain item). Log in as {email} in THIS environment, "
                    f"then re-run."
                )
        else:
            seen = (profile.get("email") or "").strip()
            if not seen:
                return unverified("the resolved identity carries no address")
            if seen.lower() != email.lower():
                raise ConfigError(
                    f"The stored credential does not belong to {email}: the "
                    f"token resolves to {seen}. Nothing was changed. This "
                    f"happens when the config names one account while the "
                    f"credential store still holds another's token (e.g. a "
                    f"renamed .claude.json over a live keychain item). Log in "
                    f"as {email} in THIS environment, then re-run."
                )
        resolved_org = profile.get("organizationUuid")
        if resolved_org is None:
            return creds                      # structurally absent -- unverifiable
        seen_org = resolved_org.strip()
        if seen_org == (org_uuid or ""):
            return creds
        # Same address, different org: naming the address twice says
        # nothing (it's the address that agrees) -- name the two
        # organizations that disagree instead. Either side can be the stale
        # one: the credential store may hold another organization's token,
        # or the config may name the organization of an earlier login. A
        # new login repairs either, so the message gives that one way out
        # without picking a side: Claude Code 2.1.332 stores ``oauthAccount``
        # from the new token's profile on sign-in, then saves the token.
        seen_label = f"organization {seen_org}" if seen_org else "your personal account"
        config_label = f"organization {org_uuid}" if org_uuid else "your personal account"
        raise ConfigError(
            f"The stored credential for {email} belongs to {seen_label}, "
            f"but the config names {config_label}. Nothing was changed. "
            f"Two accounts can share an email across organizations, and "
            f"either the credential or the config is out of date. Log in "
            f"again in THIS environment to the account you want to add, "
            f"then re-run."
        )

    def _reject_live_api_key_capture(self, creds: str) -> None:
        """Guard for ``add_account``: never capture a live managed key as OAuth.

        ``add_account`` snapshots the *live* active credential under an
        ``oauthAccount`` identity. Now that ``_read_credentials`` can return a raw
        ``sk-ant-…`` key, a live ``/login`` key could be backed up as a kindless
        account, corrupting the session-guard / export / collision logic that keys
        off ``kind``. Reject with guidance toward the supported path instead.
        """
        if looks_like_api_key(creds):
            raise ValidationError(
                "Active login is an API-key account. Add it with "
                "'cswap add-token sk-ant-...' instead of 'cswap add'."
            )

    def _reject_cross_kind_collision(self, email: str, is_api_key: bool) -> None:
        """Reject registering a token whose (email, personal-org) already exists as
        the *other* kind.

        Identity is matched on ``(email, organizationUuid)`` only, so two slots
        sharing an email across kinds (one OAuth, one API key) could not be told
        apart at switch time. Rather than thread ``kind`` through the whole identity
        system, refuse the collision and point the user at a distinct ``--email``.
        The default ``…@token.local`` labels never collide; this only guards a forced
        ``--email``.
        """
        data = self._get_sequence_data()
        if not data:
            return
        slot = self._find_account_slot(data, email, "")
        if slot is None:
            return
        existing_kind = self._account_kind(slot)
        new_kind = "api_key" if is_api_key else "oauth"
        if existing_kind != new_kind:
            existing_label = "API-key" if existing_kind == "api_key" else "OAuth"
            new_label = "API-key" if is_api_key else "OAuth"
            raise ValidationError(
                f"'{email}' already exists as an {existing_label} account "
                f"(slot {slot}); cannot add it as an {new_label} account. "
                f"Pass a distinct --email."
            )

    @staticmethod
    def _get_display_tag(email: str, org_name: str, org_uuid: str) -> str:
        """Return display tag for an account's org context."""
        return org_name if org_name else "personal"

    def _tag_suffix(
        self, mode: str, emails: list[str], email: str, org_name: str, org_uuid: str
    ) -> str:
        """`` [org]`` for a per-account listing row, or ``""`` when ``ui.orgTag``
        (``mode``) hides it; ``emails`` lists every managed account's email."""
        tag = self._tag_text(mode, emails, email, org_name, org_uuid)
        return "" if tag is None else f" {muted(f'[{tag}]')}"

    def _tag_text(
        self, mode: str, emails: list[str], email: str, org_name: str, org_uuid: str
    ) -> str | None:
        """The org tag itself, unstyled, or None when ``ui.orgTag`` hides it."""
        if not org_tag_shown(mode, email, emails):
            return None
        return self._get_display_tag(email, org_name, org_uuid)

    def _find_account_by_alias(
        self, alias: str, data: dict | None = None
    ) -> str | None:
        """Return the account number whose alias matches (case-insensitive), if any.

        An empty ``alias`` never matches: accounts without one store no
        ``alias`` key, and comparing against an empty string would otherwise
        match the first aliasless account.

        ``data`` is the account list to look in. It is read here when the
        caller does not hand one over.
        """
        if not alias:
            return None
        if data is None:
            data = self._get_sequence_data()
        if not data:
            return None
        alias_key = alias.lower()
        for num, account in data.get("accounts", {}).items():
            if (account.get("alias") or "").lower() == alias_key:
                return num
        return None

    def _alias_in_use(self, alias: str, *, exclude_num: str | None = None) -> str | None:
        """Return the account number already using ``alias`` (other than ``exclude_num``), if any."""
        num = self._find_account_by_alias(alias)
        if num is not None and num == exclude_num:
            return None
        return num

    def _resolve_account_identifier(
        self, identifier: str, data: dict | None = None
    ) -> str | None:
        """Resolve account identifier (number, alias, or email) to account number.

        Resolution precedence: number -> alias -> email.

        ``data`` is the account list to resolve against. It is read here when
        the caller does not hand one over. A caller that goes on to use the
        slot's record passes the list it will take that record from, so both
        answers describe the same moment.

        Raises:
            ConfigError: if the email matches multiple accounts (ambiguous).
        """
        if identifier.isdigit():
            return identifier

        if data is None:
            data = self._get_sequence_data()
        if not data:
            return None

        alias_match = self._find_account_by_alias(identifier, data)
        if alias_match is not None:
            return alias_match

        matches = [
            num for num, account in data.get("accounts", {}).items()
            if account.get("email") == identifier
        ]

        if len(matches) == 0:
            return None
        if len(matches) == 1:
            return matches[0]

        details = ", ".join(
            f"{num} [{data['accounts'][num].get('organizationName') or 'personal'}]"
            for num in matches
        )
        raise ConfigError(
            f"Email '{identifier}' is ambiguous — matches accounts: {details}. "
            f"Use account number instead (e.g., cswap --switch-to 1)."
        )

    def _get_sequence_data_migrated(self) -> dict | None:
        """Get sequence data, ensuring org-field migration has run."""
        data = self._get_sequence_data()
        if not data:
            return data
        needs_migration = any(
            "organizationUuid" not in acc
            for acc in data.get("accounts", {}).values()
        )
        if needs_migration:
            self._migrate_org_fields()
            data = self._get_sequence_data()  # Re-read after migration
        return data

    def _migrate_org_fields(self) -> None:
        """Backfill organizationUuid/Name for accounts added before org support.

        For the currently active account, reads org info from the live config
        (which is authoritative). For inactive accounts, falls back to backup
        configs. Writes updated fields back to sequence.json.
        """
        data = self._get_sequence_data()
        if not data:
            return

        # Read live config for the currently active account
        live_email = ""
        live_org_uuid = ""
        live_org_name = ""
        config_path = self._get_claude_config_path()
        if config_path.exists():
            try:
                config_data = self._read_json(config_path)
                if config_data:
                    oauth = config_data.get("oauthAccount", {})
                    live_email = oauth.get("emailAddress", "")
                    live_org_uuid = oauth.get("organizationUuid", "") or ""
                    live_org_name = oauth.get("organizationName", "") or ""
            except Exception:
                pass

        updated = False
        for num, account in data.get("accounts", {}).items():
            if "organizationUuid" in account:
                continue  # Already migrated

            email = account.get("email", "")

            # For the active account, prefer live config (backup may lack org fields)
            if email == live_email and live_email:
                account["organizationUuid"] = live_org_uuid
                account["organizationName"] = live_org_name
                updated = True
                continue

            # For inactive accounts, fall back to backup config
            config_text = self._read_account_config(num, email)
            if config_text:
                try:
                    config_data = json.loads(config_text)
                    oauth = config_data.get("oauthAccount", {})
                    account["organizationUuid"] = oauth.get("organizationUuid", "") or ""
                    account["organizationName"] = oauth.get("organizationName", "") or ""
                except (json.JSONDecodeError, AttributeError):
                    account["organizationUuid"] = ""
                    account["organizationName"] = ""
            else:
                account["organizationUuid"] = ""
                account["organizationName"] = ""
            updated = True

        if updated:
            data["lastUpdated"] = get_timestamp()
            self._write_json(self.sequence_file, data)

    def _config_names_the_pin(self, email: str, org_uuid: str) -> bool:
        """Whether ``.claude.json``'s identity is a pin splice right now.

        Two witnesses, not one: the record itself, or -- when it is silent --
        the wiring outliving it (a witness gap resolves the same way a
        genuine splice does). Shared with `_live_login_identity`, which
        calls this instead of duplicating it: `add_account`'s own splice
        guards must never disagree with the resolver over what counts as
        spliced, or a witness gap sends one down the honest oracle-or-refuse
        path while the other still reads the raw config and finds a
        mismatch it blames on the pin.
        """
        try:
            from claude_swap import pin as _pin
            pinned = _pin.pinned_identity(self)
            if pinned is None:
                return _pin._wiring_present(self)
            return (email, org_uuid or "") == pinned
        except Exception:  # noqa: BLE001 -- an optional extra cannot decide this
            return False

    def _login_identity_from_the_oracle(
        self, *, ask_server: bool = True
    ) -> "tuple[str, str, str] | None":
        """``(email, org_uuid, account_uuid)`` of the account that owns the
        live credential, from the server, or ``None`` when it cannot be read
        or resolved. Asked when the config names the pin, which is the one
        state where the config cannot answer for a /login.

        ``ask_server=False`` answers from the memo and never from the network:
        `fetch_oauth_profile` may not be called while a credential or config
        lock is held, and both under-lock callers reach here through
        `_live_login_identity`. A cold memo then falls back to the recorded
        slot, which is what those callers read before this fetch existed.
        """
        try:
            creds = self._read_capture_credentials()
            token = oauth.extract_access_token(creds) if creds else None
        except Exception:  # noqa: BLE001 -- unreadable resolves nothing
            return None
        if not token:
            return None
        # One answer per credential: the resolver asks on every call and the
        # same bytes always have the same owner. A failure is not remembered.
        answers = self.__dict__.setdefault("_oracle_answers", {})
        key = oauth.credential_fingerprint(creds)
        if key in answers:
            return answers[key]
        if not ask_server:
            return None
        try:
            resolved = oauth.fetch_oauth_profile(token)
        except Exception:  # noqa: BLE001 -- unreachable resolves nothing
            return None
        if not resolved or not resolved.get("uuid") or not resolved.get("email"):
            return None
        answer = (
            resolved["email"],
            resolved.get("organizationUuid") or "",
            resolved["uuid"],
        )
        if key:
            if len(answers) > 32:
                answers.clear()
            answers[key] = answer
        return answer

    def add_account(
        self,
        slot: int | None = None,
        assume_yes: bool = False,
        alias: str | None = None,
    ) -> None:
        """Add current account to managed accounts.

        Args:
            slot: Specify the slot number to store the account in.
                  When None, auto-assigns the next available number.
                  When specified, prompts for confirmation if the slot
                  is already occupied by a different account. Re-adding
                  the account that already holds the slot (or moving it
                  there from another) refreshes the login and keeps the
                  settings the user put on it: alias, disabled flag,
                  threshold and priority.
            assume_yes: Skip that overwrite prompt (callers with their own
                  confirmation UI, e.g. the TUI, confirm before calling).
            alias: Optional short display alias to set on this account.
                  When omitted, an existing alias on the slot is preserved.
        """
        self._refuse_session_shell()
        self._setup_directories()
        self._init_sequence_file()
        self._migrate_org_fields()

        if alias is not None:
            try:
                alias = normalize_alias(alias)
            except ValueError as e:
                raise ValidationError(str(e)) from e

        identity = self._get_current_identity_triple()
        if identity is None:
            raise ConfigError("No active Claude account found. Please log in first.")
        current_email, current_org_uuid, current_account_uuid = identity
        # THE CONFIG MAY NAME THE PIN RATHER THAN THE LOGIN, and every name
        # below is taken from it. Under a splice the row would be written as the
        # pin's, `_find_account_slot` would then match nothing, and the live
        # login would be left unmanaged.
        #
        # ASKED BESIDE THE TRIPLE, NEVER INSTEAD OF IT. The triple is what
        # `_reject_identity_drift_since_verify` compares against, and its own
        # comment forbids rebuilding it out of unpacked names — an un-spliced
        # email and org beside a literal uuid describe no real account. So the
        # read stays literal and single, and the pin question is a separate
        # refusal over it.
        #
        # AND HERE, NOT AT THE UUID. Placed at the `oauthAccount` read further
        # down it guarded only the create path, while the refresh-in-place path
        # above returns long before reaching it — carrying the same forged
        # names into `_write_account_credentials`.
        #
        # REFUSING WHEN NOBODY CAN NAME THE LOGIN: the roster records the email
        # and the org, but on this machine `accountUuid` is only in the config
        # the pin overwrote. The server is asked for it first, below; a row
        # nobody can find is worse than a command that stops and says why.
        spliced = False
        # THE CONFIG CANNOT NAME A /login WHILE IT NAMES THE PIN. The splice
        # writes the pinned account there and the daemon's carry keeps it
        # there, so after a bare /login the file still says the pin and the
        # roster still says the slot the last switch chose; every name below
        # would then be the pin's, and the live credential another account's.
        # The server knows whose the credential is, and the profile the token
        # resolves to carries the email, the org and the uuid the roster keys
        # on -- the same uuid `_reject_foreign_credential_capture` checks the
        # token against below. Without this, after a /login as another slot
        # under the pin, `cswap add` refuses as "does not belong to
        # <pin>", and the login reaches its slot only through a failover.
        if self._config_names_the_pin(current_email, current_org_uuid):
            self._refuse_degraded_capture()
            resolved = self._login_identity_from_the_oracle()
            if resolved is None:
                raise ConfigError(
                    "The cloud pin is rewriting this machine's account "
                    "identity, and the server could not say whose the live "
                    "credential is, so the account you are adding cannot be "
                    "read correctly. Run `cswap pin --clear`, add the "
                    "account, then re-pin."
                )
            if resolved != identity:
                identity = resolved
                current_email, current_org_uuid, current_account_uuid = identity
                spliced = True
        # Resolved above, the triple IS the live login; the guard below then
        # compares it with itself and stays quiet, as it must.
        live_login = (current_email, current_org_uuid) if spliced \
            else self._live_login_identity()
        if live_login is not None and live_login != (current_email, current_org_uuid):
            self._refuse_degraded_capture()
            raise ConfigError(
                "The cloud pin is rewriting this machine's account identity, "
                "so the account you are adding cannot be read correctly "
                "(its accountUuid is not recoverable while the pin is set). "
                "Run `cswap pin --clear`, add the account, then re-pin."
            )

        # When no slot specified and account already exists, refresh credentials in place
        if slot is None and self._account_exists(current_email, current_org_uuid):
            seq = self._get_sequence_data()
            account_num = self._find_account_slot(seq, current_email, current_org_uuid)
            matched_org_name = seq["accounts"][account_num].get("organizationName", "") if account_num else ""

            if alias is not None:
                conflict = self._alias_in_use(alias, exclude_num=account_num)
                if conflict is not None:
                    raise ValidationError(
                        f"Alias '{alias}' is already used by account {conflict}"
                    )

            current_creds = self._read_capture_credentials()
            if current_creds is None:
                raise CredentialReadError("Failed to read credentials for current account")
            if not current_creds:
                raise CredentialReadError("No credentials found for current account")
            self._reject_live_api_key_capture(current_creds)
            current_creds = self._reject_foreign_credential_capture(
                current_creds, current_email, current_org_uuid,
                current_account_uuid,
            )
            self._reject_credential_drift_since_verify(current_creds)

            config_path = self._get_claude_config_path()
            try:
                current_config = config_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise ConfigError("Claude config file not found")
            except PermissionError:
                raise ConfigError("Permission denied reading Claude config")

            # AFTER the read, because it licenses those bytes. Ahead of it, a
            # `/login` landing between the check and the read stores a config
            # the check never saw. The create path below has always had this
            # order.
            #
            # THE TRIPLE THAT WAS READ, never a rebuild from the unpacked
            # names. A sibling change overwrites two of them with an un-spliced
            # email and org while leaving the third literal, and the mix
            # describes no real account -- so the guard would compare it against
            # a fresh read, never match, and refuse every time instead of only
            # on a race.
            if not spliced:
                self._reject_identity_drift_since_verify(identity)

            # attributed=True: `current_creds` already passed
            # `_reject_foreign_credential_capture` (an oracle-verified uuid
            # check) above, and `account_num` was found FROM that same
            # verified identity — not an external claim.
            self._write_account_credentials(
                account_num, current_email, current_creds, attributed=True
            )
            # UN-SPLICE IT, like the archive in `_perform_switch`. This
            # is the same kind of write — a live config kept as a slot's
            # backup — and under a pin the raw blob names the pin, which
            # outlives it because nothing rewrites a backup afterwards.
            self._write_account_config(
                account_num, current_email,
                self._config_naming_slot(
                    current_config, account_num, current_email),
            )
            self._usage_store.clear_dead_token(
                [account_num], {account_num: (current_email, current_org_uuid)}
            )

            if alias is not None:
                seq["accounts"][account_num]["alias"] = alias

            seq["activeAccountNumber"] = int(account_num)
            seq["lastUpdated"] = get_timestamp()
            self._write_json(self.sequence_file, seq)

            tag = self._get_display_tag(current_email, matched_org_name, current_org_uuid)
            self._logger.info(f"Updated credentials for account {account_num}: {current_email}")
            print(
                f"{accent('Updated credentials')} for Account {account_num} "
                f"({current_email} {muted(f'[{tag}]')})."
            )
            print(dimmed("To add a different account, run: cswap login"))
            return

        # Determine slot number and collect confirmation decisions
        # (no destructive operations until new account is verified readable)
        displace_slot = None  # slot to clean up (occupied by different account)
        migrate_from = None   # old slot to clean up (same account, different slot)

        if slot is not None:
            if slot < 1:
                raise ConfigError("Slot number must be >= 1")
            account_num = str(slot)
            data = self._get_sequence_data()

            # Find if current account already exists in a different slot
            if self._account_exists(current_email, current_org_uuid):
                old_num = self._find_account_slot(
                    data, current_email, current_org_uuid
                )
                if old_num and old_num != account_num:
                    migrate_from = old_num

            # Check if target slot is occupied by a different account
            if account_num in data.get("accounts", {}):
                existing = data["accounts"][account_num]
                existing_email = existing.get("email", "unknown")
                is_same = (existing_email == current_email
                           and existing.get("organizationUuid", "") == current_org_uuid)
                if not is_same:
                    existing_tag = self._get_display_tag(
                        existing_email,
                        existing.get("organizationName", ""),
                        existing.get("organizationUuid", ""),
                    )
                    warning(f"Slot {slot} already occupied")
                    print(
                        f"{existing_email} {muted(f'[{existing_tag}]')}"
                    )
                    if not assume_yes:
                        try:
                            answer = input(f"Overwrite slot {slot}? [y/N] ").strip().lower()
                        except (EOFError, KeyboardInterrupt):
                            print(f"\n{dimmed('Cancelled')}")
                            return
                        if answer not in ("y", "yes"):
                            print(dimmed("Cancelled"))
                            return
                    displace_slot = (
                        account_num,
                        existing_email,
                        existing.get("organizationUuid", "") or "",
                    )
        else:
            account_num = str(self._get_next_account_number())

        # Capture the settings the user put on the slot before the destructive
        # cleanup below deletes the old record (same account moving slots, or
        # refreshing in place). The alias, the disabled flag and the per-account
        # threshold and priority belong to the account, not to the login being
        # refreshed, so losing them here would silently return a parked account
        # to automatic rotation or drop it back onto the global policy. Only a
        # record belonging to the SAME account is read: a displaced occupant's
        # lineage ends with it, and the newcomer must not inherit its state.
        carried: dict = {}
        if slot is not None:
            prior = data.get("accounts", {}).get(account_num) or {}
            if (
                prior.get("email") == current_email
                and prior.get("organizationUuid", "") == current_org_uuid
            ):
                carried = self._carried_settings(prior)
            if migrate_from:
                carried.update(self._carried_settings(data["accounts"][migrate_from]))

        if alias is not None:
            conflict = self._alias_in_use(alias, exclude_num=account_num)
            if conflict is not None:
                raise ValidationError(
                    f"Alias '{alias}' is already used by account {conflict}"
                )

        # Read new account credentials BEFORE any destructive operations
        current_creds = self._read_capture_credentials()
        if current_creds is None:
            raise CredentialReadError("Failed to read credentials for current account")
        if not current_creds:
            raise CredentialReadError("No credentials found for current account")
        self._reject_live_api_key_capture(current_creds)
        current_creds = self._reject_foreign_credential_capture(
            current_creds, current_email, current_org_uuid, current_account_uuid
        )
        self._reject_credential_drift_since_verify(current_creds)

        config_path = self._get_claude_config_path()
        try:
            current_config = config_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ConfigError("Claude config file not found")
        except PermissionError:
            raise ConfigError("Permission denied reading Claude config")

        # Get account UUID and org fields. Read strictly, because the ownership
        # probe's network round-trip sits between the identity read this add was
        # verified against and this one: a `.claude.json` caught mid-rewrite came
        # back as None and the `.get` below died with a raw AttributeError, which
        # `cli.py`'s `except ClaudeSwitchError` does not catch -- so `--json`
        # emitted no envelope at all. Falling back to `{}` is not the answer
        # either; it would blank the uuid and org fields of a slot whose live
        # config carries real ones. `strict` speaks for a file that is THERE but
        # unreadable, so None now means only that it was deleted in that same
        # window, which is the refusal the read above already makes.
        config_data = self._read_json(config_path, strict=True)
        if config_data is None:
            raise ConfigError("Claude config file not found")
        oauth_data = config_data.get("oauthAccount", {})
        account_uuid = oauth_data.get("accountUuid", "") or ""
        organization_uuid = oauth_data.get("organizationUuid", "") or ""
        organization_name = oauth_data.get("organizationName", "") or ""
        if spliced:
            # Under a splice those three name the pin; the login is the triple.
            account_uuid, organization_uuid = current_account_uuid, current_org_uuid
            organization_name = ""

        if not spliced:
            self._reject_identity_drift_since_verify(identity)

        # Now safe to perform destructive cleanup (new account data is in memory)
        if displace_slot:
            d_num, d_email, d_org = displace_slot
            self._delete_account_files(d_num, d_email)
            data = self._get_sequence_data()
            if int(d_num) in data["sequence"]:
                data["sequence"].remove(int(d_num))
            del data["accounts"][d_num]
            self._write_json(self.sequence_file, data)
            self._prune_mappings(d_email, d_org)
            # `--slot N` reaches `_delete_account_files` through a different
            # door than `remove_account`, and the pin can be naming what it
            # destroys. A migration is NOT this: the account survives at
            # another slot, and the pin is matched on the identity, not the
            # number, so it stays valid.
            self._clear_pin_if_removed(d_email, d_org)

        if migrate_from:
            data = self._get_sequence_data()
            old_email = data["accounts"][migrate_from].get("email", "")
            self._delete_account_files(migrate_from, old_email)
            if int(migrate_from) in data["sequence"]:
                data["sequence"].remove(int(migrate_from))
            del data["accounts"][migrate_from]
            self._write_json(self.sequence_file, data)

        # Store backups
        #
        # attributed=True: `current_creds` already passed
        # `_reject_foreign_credential_capture` (an oracle-verified uuid
        # check) above — the same attestation as the refresh-in-place path.
        self._write_account_credentials(
            account_num, current_email, current_creds, attributed=True
        )
        self._usage_store.clear_dead_token(
            [account_num], {account_num: (current_email, organization_uuid)}
        )

        # Update sequence.json
        data = self._get_sequence_data()
        data["accounts"][account_num] = {
            "email": current_email,
            "uuid": account_uuid,
            "organizationUuid": organization_uuid,
            "organizationName": organization_name,
            "added": get_timestamp(),
        }
        if alias is not None:
            carried["alias"] = alias  # an explicit --alias wins over the carried one
        data["accounts"][account_num].update(carried)
        if int(account_num) not in data["sequence"]:
            data["sequence"].append(int(account_num))
            data["sequence"].sort()
        data["activeAccountNumber"] = int(account_num)
        data["lastUpdated"] = get_timestamp()

        self._write_json(self.sequence_file, data)
        # AFTER THE ROSTER ROW, which is what `_config_naming_slot` names the
        # slot from. Under a splice the live config names the pin, and a /login
        # of another account is no longer refused but resolved by the server.
        self._write_account_config(
            account_num, current_email,
            self._config_naming_slot(current_config, account_num, current_email),
        )
        tag = self._get_display_tag(current_email, organization_name, organization_uuid)
        self._logger.info(f"Added account {account_num}: {current_email} (org: {organization_uuid or 'personal'})")
        if migrate_from:
            print(f"{dimmed(f'Moved from slot {migrate_from} → {slot}')}")
        print(f"{accent('Added')} Account {account_num}: {current_email} {muted(f'[{tag}]')}")

    def add_account_from_token(
        self,
        token: str,
        email: str | None = None,
        slot: int | None = None,
        assume_yes: bool = False,
    ) -> None:
        """Register a raw OAuth setup-token or managed API key as a new account.

        Useful for headless servers or when the token is received from another
        machine, without needing a prior Claude Code login on this machine. The
        token type is auto-detected: a bare ``sk-ant-…`` value of any Console key
        family (``sk-ant-api03-…``, ``sk-ant-usr-…``, …) is a managed API key
        (stored raw, activated on Claude Code's API-key auth axis); an OAuth-prefixed
        ``sk-ant-oat…`` token — or anything else — is treated as an OAuth
        setup-token. A claude.ai session key (``sk-ant-sid…``) is refused:
        Claude Code cannot sign in with one, and it would otherwise be stored
        and activated as an API key. No Anthropic API calls are made.

        Args:
            token: Raw OAuth setup-token or ``sk-ant-…`` API key, or ``"-"`` to read
                   one line from stdin, or ``""`` to prompt securely via getpass.
            email: Email address to associate with the account. When omitted,
                   defaults to ``setup-token-{slot}@token.local`` (or
                   ``api-key-{slot}@token.local`` for API keys) since these tokens
                   carry no real email metadata.
            slot:  Slot number to use; auto-assigned when ``None``. Re-adding
                   to the slot the same account already holds refreshes the
                   token and keeps its alias, disabled flag, threshold and
                   priority.
            assume_yes: Skip the occupied-slot overwrite prompt (callers with
                   their own confirmation UI, e.g. the TUI, confirm first).
        """
        self._refuse_session_shell()
        import getpass

        if token == "-":
            token = sys.stdin.readline().rstrip("\n")
        elif not token:
            token = getpass.getpass("Token: ")

        token = token.strip()
        if not token:
            raise ValidationError("Token cannot be empty")
        if looks_like_session_key(token):
            raise ValidationError(
                "This is a claude.ai session key (sk-ant-sid...), the browser's "
                "login cookie, and Claude Code cannot sign in with it. Use "
                "'cswap login' to add the account through the browser, or "
                "'claude setup-token' for a token add-token accepts."
            )

        is_api_key = looks_like_api_key(token)

        if email and not self._validate_email(email):
            raise ValidationError(f"Invalid email format: {email}")

        self._setup_directories()
        self._init_sequence_file()
        self._migrate_org_fields()

        # Synthesize a placeholder email when one isn't provided. These tokens
        # have no real email metadata, so requiring users to invent one is
        # noise; the slot number gives every default account a unique key.
        if not email:
            if slot is None:
                slot = self._get_next_account_number()
            label = "api-key" if is_api_key else "setup-token"
            email = f"{label}-{slot}{TOKEN_PLACEHOLDER_DOMAIN}"

        # Don't silently overwrite/convert an existing account of the other kind:
        # identity is matched on (email, org) only, so an api-key and an OAuth
        # account sharing an email would be indistinguishable at switch time.
        self._reject_cross_kind_collision(email, is_api_key)

        # Build the credential payload by kind: a managed key is stored raw; an
        # OAuth setup-token is wrapped in Claude Code's credential JSON. The
        # synthesized config is identical for both (no real org metadata).
        if is_api_key:
            credentials = token
        else:
            credentials = json.dumps({
                "claudeAiOauth": {
                    "accessToken": token,
                    "scopes": list(SETUP_TOKEN_SCOPES),
                }
            })
        config = json.dumps({
            "oauthAccount": {
                "emailAddress": email,
                "accountUuid": "",
                "organizationUuid": None,
                "organizationName": None,
            }
        })

        # If the account already exists (same email, personal), refresh in place.
        if slot is None and self._account_exists(email, ""):
            seq = self._get_sequence_data()
            account_num = self._find_account_slot(seq, email, "")
            if account_num is None:
                raise ConfigError(
                    f"Existing account metadata for {email} is inconsistent"
                )
            # attributed=True: a raw token carries no identity to verify
            # against (no oracle call is made for it); `account_num` was
            # found FROM this same `email`, and this is the refresh-in-place
            # branch for that exact account.
            self._write_account_credentials(
                account_num, email, credentials, attributed=True
            )
            self._write_account_config(account_num, email, config)
            # A refreshed credential invalidates any dead-token quarantine on this
            # slot (mirrors ``add_account``); otherwise the stale strike row keeps
            # the account stuck at "re-login needed" and it never fetches the new
            # token. Token accounts are always personal, so org is "".
            self._usage_store.clear_dead_token(
                [account_num], {account_num: (email, "")}
            )
            seq["lastUpdated"] = get_timestamp()
            self._write_json(self.sequence_file, seq)
            kind_label = "API key" if is_api_key else "token"
            self._logger.info(f"Updated {kind_label} for account {account_num}: {email}")
            print(
                f"{accent(f'Updated {kind_label}')} for Account {account_num} "
                f"({email} {muted('[personal]')})."
            )
            return

        displace_slot = None
        migrate_from = None

        if slot is not None:
            if slot < 1:
                raise ConfigError("Slot number must be >= 1")
            account_num = str(slot)
            data = self._get_sequence_data()

            if self._account_exists(email, ""):
                old_num = self._find_account_slot(data, email, "")
                if old_num and old_num != account_num:
                    migrate_from = old_num

            if account_num in data.get("accounts", {}):
                existing = data["accounts"][account_num]
                existing_email = existing.get("email", "unknown")
                is_same = (
                    existing_email == email
                    and existing.get("organizationUuid", "") == ""
                )
                if not is_same:
                    existing_tag = self._get_display_tag(
                        existing_email,
                        existing.get("organizationName", ""),
                        existing.get("organizationUuid", ""),
                    )
                    warning(f"Slot {slot} already occupied")
                    print(f"{existing_email} {muted(f'[{existing_tag}]')}")
                    if not assume_yes:
                        try:
                            answer = input(f"Overwrite slot {slot}? [y/N] ").strip().lower()
                        except (EOFError, KeyboardInterrupt):
                            print(f"\n{dimmed('Cancelled')}")
                            return
                        if answer not in ("y", "yes"):
                            print(dimmed("Cancelled"))
                            return
                    displace_slot = (
                        account_num,
                        existing_email,
                        existing.get("organizationUuid", "") or "",
                    )
        else:
            account_num = str(self._get_next_account_number())

        # Same carry-forward as ``add_account``, and for the same reason: a
        # slot-pinned token account is refreshed by re-running this with --slot,
        # which rebuilds the record wholesale, and the user's settings on it
        # belong to the account rather than to the token being replaced.
        carried: dict = {}
        if slot is not None:
            prior = data.get("accounts", {}).get(account_num) or {}
            if (
                prior.get("email") == email
                and prior.get("organizationUuid", "") == ""
            ):
                carried = self._carried_settings(prior)
            if migrate_from:
                carried.update(self._carried_settings(data["accounts"][migrate_from]))

        if displace_slot:
            d_num, d_email, d_org = displace_slot
            self._delete_account_files(d_num, d_email)
            data = self._get_sequence_data()
            if int(d_num) in data["sequence"]:
                data["sequence"].remove(int(d_num))
            del data["accounts"][d_num]
            self._write_json(self.sequence_file, data)
            self._prune_mappings(d_email, d_org)
            # `--slot N` reaches `_delete_account_files` through a different
            # door than `remove_account`, and the pin can be naming what it
            # destroys. A migration is NOT this: the account survives at
            # another slot, and the pin is matched on the identity, not the
            # number, so it stays valid.
            self._clear_pin_if_removed(d_email, d_org)

        if migrate_from:
            data = self._get_sequence_data()
            old_email = data["accounts"][migrate_from].get("email", "")
            self._delete_account_files(migrate_from, old_email)
            if int(migrate_from) in data["sequence"]:
                data["sequence"].remove(int(migrate_from))
            del data["accounts"][migrate_from]
            self._write_json(self.sequence_file, data)

        # attributed=True: `account_num` is either auto-assigned (a fresh
        # slot) or the exact slot the caller named via ``--slot`` (displaced/
        # migrated above, with an explicit overwrite confirmation when
        # occupied); a raw token has no identity to verify against.
        self._write_account_credentials(
            account_num, email, credentials, attributed=True
        )
        self._write_account_config(account_num, email, config)
        # Reusing/overwriting a slot with a fresh credential lifts any dead-token
        # quarantine carried by that slot's prior lineage (mirrors ``add_account``).
        self._usage_store.clear_dead_token(
            [account_num], {account_num: (email, "")}
        )

        data = self._get_sequence_data()
        record = {
            "email": email,
            "uuid": "",
            "organizationUuid": "",
            "organizationName": "",
            "added": get_timestamp(),
        }
        if is_api_key:
            record["kind"] = "api_key"
        record.update(carried)
        data["accounts"][account_num] = record
        if int(account_num) not in data["sequence"]:
            data["sequence"].append(int(account_num))
            data["sequence"].sort()
        data["lastUpdated"] = get_timestamp()

        self._write_json(self.sequence_file, data)
        source_label = "API key" if is_api_key else "token"
        self._logger.info(f"Added account {account_num} from {source_label}: {email}")
        if migrate_from:
            print(f"{dimmed(f'Moved from slot {migrate_from} → {slot}')}")
        print(
            f"{accent('Added')} Account {account_num}: {email} "
            f"{muted('[personal]')} {muted(f'(from {source_label})')}"
        )

    def _clear_pin_if_removed(self, email: str, org_uuid: str) -> None:
        """Clear the cloud pin when the account it names is the one going away.

        A pin that outlives its account is silent: `ensure_proxy` resolves the
        slot, finds nothing and starts no proxy, while `settings.json` still
        says pinned and the TUI still draws the Cloud row. Removal is the one
        moment cswap knows the pin's subject just ceased to exist.

        MATCHED ON THE COMPOSITE. Two slots may share one address across
        organizations, and `remove_account` already holds the org when it
        calls this -- so address-only was not a safe direction, it was a
        discarded fact that unpinned a live account whenever its same-email
        sibling was removed.

        NOT GATED ON THE PACKAGE. `_pinned_email_now` reads cswap's OWN
        settings.json and `clear_pin` works with `cswap_pin` absent, so an
        availability check turned this off on exactly the machine where a
        leftover record has nothing else to remove it.
        """
        try:
            from claude_swap import pin as _pin

            pinned = _pin._pinned_email_now(self)
            if not pinned:
                return
            if (pinned[0] or "") != email or (pinned[1] or "") != (org_uuid or ""):
                # THE COLLISION SPEAKS, the rest stays quiet. Two slots sharing
                # one address across organizations is the whole reason this
                # matches on the composite, and it is also the one case where
                # the silence reads as "the clear did not run": the user
                # removed the account they can see and the pin still names that
                # address. A different address needs no word.
                if (pinned[0] or "") == email:
                    warning(
                        f"Cloud pin: still on {email}, which is a different "
                        f"organization from the slot just removed — that pin "
                        f"is live, not a leftover"
                    )
                return
            ok, msg = _pin.clear_pin(self)
            warning(f"Cloud pin: {msg}")
        except Exception as exc:  # noqa: BLE001 — removal already succeeded
            # The account IS gone; failing here would report a removal that
            # happened as an error. Say what was left behind instead.
            warning(
                f"the cloud pin still names {email}, which was just removed "
                f"({exc}); run `cswap pin --clear`"
            )

    #: Printed whenever a sign-in came back as an account other than the one
    #: wanted.
    _OTHER_ACCOUNT_HINT = (
        "A browser signs in the claude.ai account it already holds. To "
        "choose another, open the sign-in link in a private window or a "
        "different browser profile."
    )

    def login_account(
        self,
        identifier: str | None = None,
        *,
        email: str | None = None,
        sso: bool = False,
        alias: str | None = None,
        open_browser: bool = False,
    ) -> None:
        """Sign in to an account through Claude Code and store the login.

        The sign-in runs in a scratch profile (see the ``signin`` module), so
        it does not touch the login Claude Code is using. The slot follows
        from the account that came back:

        - An account with no slot gets the next one. It is stored, not
          activated.
        - An account that has a slot gets the new login there. A stored
          login that is not in use can be dead without cswap knowing: its
          refresh token is tried only once its access token is refused.
        - The account Claude Code is using keeps its login, unless that
          login is marked dead or the slot was named with ``identifier``.
          Replacing it rewrites the login running sessions use, and the
          usual cause of signing it in unasked is the browser holding it
          while another account was wanted.
        - With ``identifier`` the account that came back must be the one
          that slot held when the command started, and still hold it. With
          ``email`` it must have that address. Otherwise nothing is stored.
        - The account Claude Code is using, when it has no slot, is left to
          ``cswap add``, which stores the login Claude Code holds.

        When the replaced login is the one Claude Code is using, the live
        login is rewritten from the slot (``_activate_stored_login``) before
        the locks are released. A switch backs the live login up into its
        slot, so one that found the slot holding a newer login than the live
        store would replace the new login with the old one.

        The ownership check, and under a pin the server's answer for the live
        login, run before the locks are taken; under them there is only local
        I/O.

        Without ``open_browser`` the sign-in finishes only when the code is
        pasted on standard input. Input that cannot carry it is refused
        before anything is printed (``signin.require_code_input``).

        Args:
            identifier: NUM|EMAIL|ALIAS of a stored account to sign in again.
            email: Address to pre-fill on the sign-in page.
            sso: Ask Claude Code for an SSO sign-in.
            alias: Short display alias to set on the stored account.
            open_browser: Let Claude Code open the link in the default
                browser, which signs in the account that browser already
                holds. Without it the person opens the printed link.
        """
        from claude_swap import signin

        self._refuse_session_shell()
        self._setup_directories()
        self._init_sequence_file()
        self._migrate_org_fields()

        if alias is not None:
            try:
                alias = normalize_alias(alias)
            except ValueError as e:
                raise ValidationError(str(e)) from e

        target: str | None = None
        target_org = target_tag = ""
        hint = email
        if identifier is not None:
            if email is not None:
                raise ValidationError(
                    "--email cannot be combined with an account: the "
                    "account's stored address is used"
                )
            target, hint, target_org = self.resolve_account(identifier)
            target_tag = self._get_display_tag(
                hint,
                (self._get_sequence_data() or {})
                .get("accounts", {}).get(target, {}).get("organizationName", ""),
                target_org,
            )
            if self._account_kind(target) == "api_key":
                raise ValidationError(
                    f"Account {target} is an API key, which has no sign-in. "
                    f"Replace the key with: cswap add-token --slot {target}"
                )
            if hint.endswith(TOKEN_PLACEHOLDER_DOMAIN):
                raise ValidationError(
                    f"Account {target} was added from a token and records no "
                    "account to sign in as. Add the account itself with: "
                    "cswap login"
                )
        elif email is not None and not self._validate_email(email):
            raise ValidationError(f"Invalid email format: {email}")

        if not open_browser:
            signin.require_code_input()
            wanted = hint if target is not None else "the account to add"
            print(
                f"Open the link below in a browser window where you can sign "
                f"in as {wanted}, then paste the code it shows here."
            )
            print(dimmed(
                "A window already signed in to claude.ai uses that account "
                "without asking. Use a private window for a different one."
            ))
        result = signin.run(
            self.backup_dir, email=hint, sso=sso, open_browser=open_browser
        )
        if result is None:
            print(dimmed("Sign-in cancelled. Nothing was changed."))
            return

        tag = self._get_display_tag(
            result.email, result.organization_name, result.organization_uuid
        )
        who = f"{result.email} {muted(f'[{tag}]')}"
        if email is not None and result.email.lower() != email.lower():
            raise SignInError(
                f"You signed in as {result.email} [{tag}], not {email}. "
                f"Nothing was changed. {self._OTHER_ACCOUNT_HINT}"
            )
        identity = (result.email, result.organization_uuid)
        if target is not None and identity != (hint, target_org):
            raise SignInError(
                f"You signed in as {result.email} [{tag}], but Account "
                f"{target} is {hint} [{target_tag}]. Nothing was changed. "
                f"{self._OTHER_ACCOUNT_HINT}"
            )
        credentials = self._reject_foreign_credential_capture(
            result.credentials,
            result.email,
            result.organization_uuid,
            result.account_uuid,
        )

        # Memoizes whose the live login is, for `_store_sign_in` under the locks.
        self._live_login_identity()
        activation_error: Exception | None = None
        activation_warnings: list[str] = []
        with FileLock(self.lock_file), claude_credentials_lock(), claude_config_lock():
            outcome, account_num, is_live = self._store_sign_in(
                result, credentials, target, alias
            )
            if outcome == "updated" and is_live:
                try:
                    self._activate_stored_login(
                        self._get_sequence_data(), account_num, identity,
                        account_num, force_activate=True, emit_output=False,
                        warnings_out=activation_warnings,
                    )
                except (ClaudeSwitchError, OSError) as e:
                    # A failed write included: the slot holds the new login
                    # either way, and the message below says how to finish.
                    activation_error = e

        if outcome == "unmanaged":
            print(
                f"{who} is the account Claude Code is signed in as now. "
                "Nothing was changed. Save it with: cswap add"
            )
            print(dimmed(self._OTHER_ACCOUNT_HINT))
            return
        if outcome == "kept":
            print(
                f"{who} is Account {account_num}, the account Claude Code is "
                "using. Its login was kept and the new sign-in was not saved."
            )
            print(dimmed(self._OTHER_ACCOUNT_HINT))
            print(dimmed(
                "To replace its login with a new sign-in: "
                f"cswap login {account_num}"
            ))
            return

        self._usage_store.clear_dead_token([account_num], {account_num: identity})
        if outcome == "added":
            self._logger.info(
                f"Added account {account_num} by sign-in: {result.email} "
                f"(org: {result.organization_uuid or 'personal'})"
            )
            print(f"{accent('Added')} Account {account_num}: {who}")
            live = self._live_login_identity()
            state = (
                f"Claude Code is still signed in as {live[0]}."
                if live
                else "Claude Code is not signed in."
            )
            print(dimmed(f"{state} To use this account: cswap switch {account_num}"))
            return

        self._logger.info(
            f"Updated credentials for account {account_num} by sign-in: "
            f"{result.email}"
        )
        if activation_error is not None:
            raise SwitchError(
                f"Account {account_num}'s stored login was updated, but the "
                f"login Claude Code is using was not rewritten: "
                f"{activation_error} Once that is resolved, run: cswap switch "
                f"{account_num} --force"
            ) from activation_error
        for message in activation_warnings:
            warning(message)
        print(f"{accent('Updated credentials')} for Account {account_num} ({who}).")
        if is_live:
            print(dimmed("Claude Code now uses the new login."))
        if target is None:
            print(dimmed(self._OTHER_ACCOUNT_HINT))

    def _store_sign_in(
        self,
        result,
        credentials: str,
        target: str | None,
        alias: str | None,
    ) -> tuple[str, str | None, bool]:
        """Decide where a completed sign-in belongs and store it there.

        The caller holds the locks a switch takes. The roster, the live
        identity and the dead-login mark are read under them, so a slot
        removed, moved or repaired and a switch made while the browser was
        open are seen as they are now. ``target`` is the slot named on the
        command line, which the caller has checked the sign-in against as
        that slot was when the command started.

        A slot is the account's when the address and the organization match,
        and so is the live login. When both sides also carry an account id,
        the ids must agree: an address can pass to a new account, and the
        switch's backup treats that one as a different account
        (``_attribute_live_credential`` compares the id first), so its login
        belongs neither in the slot nor over that live login. A slot without
        an id gets the one that came back.

        An existing slot's credential is its last write: a write that fails
        before it leaves the slot with the login it had, and nothing can fail
        between it and the live rewrite that follows. A new slot is listed
        last, so no slot is listed without a login.

        Returns ``(outcome, slot, is_live)``. ``outcome`` is ``"added"`` or
        ``"updated"`` for a stored login, ``"kept"`` when the account is the
        one Claude Code is using and its login, not marked dead and not
        named, was left alone, and ``"unmanaged"`` when the
        account is the one Claude Code is using and has no slot. ``is_live``
        says whether the account is the one Claude Code is using.

        Raises:
            SignInError: ``target`` no longer holds this account, or the
                account's slot records another account id.
            ValidationError: ``alias`` belongs to another account.
        """
        data = self._get_sequence_data()
        accounts = data.setdefault("accounts", {})
        slot = self._find_account_slot(data, result.email, result.organization_uuid)
        tag = self._get_display_tag(
            result.email, result.organization_name, result.organization_uuid
        )
        if target is not None and slot != target:
            raise SignInError(
                f"Account {target} was removed or moved while the sign-in "
                "was open. Nothing was changed."
            )
        stored_uuid = (
            (accounts[slot].get("uuid") or "").strip() if slot is not None else ""
        )
        if stored_uuid and result.account_uuid and stored_uuid != result.account_uuid:
            raise SignInError(
                f"You signed in as {result.email} [{tag}], but Account {slot} "
                "stores a different account under the same address and "
                "organization (the account ids differ). Nothing was changed. "
                f"If that account no longer exists, run: cswap remove {slot}, "
                "then cswap login"
            )
        live = self._get_current_identity_triple()
        # WHILE A PIN IS SET the config names the PIN, not the login. Read raw
        # it makes the pinned slot "live" (renewing it would switch to it)
        # and the live slot not (its renewal would leave the live login old).
        # `is_live` rewrites the live credential, so here only evidence counts,
        # not the resolver's fallback to the recorded slot: the live credential
        # is that slot's, or the server (memo: none under these locks) names
        # its account. Otherwise nothing is live and the live login is left.
        if live is not None and self._config_names_the_pin(*live[:2]):
            recorded = data.get("activeAccountNumber")
            mine = accounts.get(str(recorded)) or {}
            if mine.get("email") and self._live_credential_is(
                str(recorded), mine["email"]
            ) is True:
                live = (
                    mine["email"],
                    mine.get("organizationUuid") or "",
                    mine.get("uuid") or "",
                )
            else:
                live = self._login_identity_from_the_oracle(ask_server=False)
        is_live = (
            live is not None
            and live[:2] == (result.email, result.organization_uuid)
            and (not live[2] or not result.account_uuid
                 or live[2] == result.account_uuid)
        )
        if slot is None and is_live:
            return "unmanaged", None, True
        if (
            slot is not None
            and target is None
            and is_live
            and not self._slot_token_dead(slot, result.email)
        ):
            return "kept", slot, True

        account_num = slot or str(self._get_next_account_number())
        if alias is not None:
            conflict = self._alias_in_use(alias, exclude_num=account_num)
            if conflict is not None:
                raise ValidationError(
                    f"Alias '{alias}' is already used by account {conflict}"
                )
        self._write_account_config(account_num, result.email, result.config)
        # attributed=True on both credential writes below: `credentials`
        # passed `_reject_foreign_credential_capture` in `login_account`, and
        # the slot was found from the same signed-in identity. A renewal's new
        # grant has no lineage in common with the old one, so the write-time
        # guard would refuse every re-login of a stored account.
        if slot is None:
            self._write_account_credentials(
                account_num, result.email, credentials, attributed=True,
                keep_tier=False,
            )
            accounts[account_num] = {
                "email": result.email,
                "uuid": result.account_uuid,
                "organizationUuid": result.organization_uuid,
                "organizationName": result.organization_name,
                "added": get_timestamp(),
            }
            sequence = data.setdefault("sequence", [])
            if int(account_num) not in sequence:
                sequence.append(int(account_num))
                sequence.sort()
        elif not stored_uuid and result.account_uuid:
            accounts[account_num]["uuid"] = result.account_uuid
        if alias is not None:
            accounts[account_num]["alias"] = alias
        data["lastUpdated"] = get_timestamp()
        self._write_json(self.sequence_file, data)
        if slot is not None:
            self._write_account_credentials(
                account_num, result.email, credentials, attributed=True,
                keep_tier=False,
            )
        return ("added" if slot is None else "updated"), account_num, is_live

    def remove_account(self, identifier: str, assume_yes: bool = False) -> None:
        """Remove account from managed accounts.

        When ``assume_yes`` is True nothing is asked (``cswap remove --yes``,
        and the TUI, which collects confirmation before calling): the
        confirmation prompt is skipped, and an address that names several
        accounts is refused instead of asking which one.
        """
        self._refuse_session_shell()
        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        # Ensure org fields are migrated before resolving accounts
        self._get_sequence_data_migrated()

        # Resolve identifier
        if not identifier.isdigit():
            is_alias = self._find_account_by_alias(identifier) is not None
            if not is_alias and not self._validate_email(identifier):
                raise ValidationError(f"Invalid account identifier: {identifier}")

            # For email identifiers, handle ambiguous matches interactively.
            # Aliases are unique by construction, so they never hit this.
            if not is_alias:
                data = self._get_sequence_data()
                matches = [
                    num for num, acc in (data or {}).get("accounts", {}).items()
                    if acc.get("email") == identifier
                ]
                if len(matches) > 1 and assume_yes:
                    raise ValidationError(
                        f"'{identifier}' names {len(matches)} accounts "
                        f"({', '.join(matches)}): remove one by its number"
                    )
                if len(matches) > 1:
                    print(f"Multiple accounts found for '{identifier}':")
                    for num in matches:
                        acc = data["accounts"][num]
                        tag = self._get_display_tag(
                            acc.get("email", ""),
                            acc.get("organizationName", ""),
                            acc.get("organizationUuid", ""),
                        )
                        print(f"  {num}: {identifier} {muted(f'[{tag}]')}")
                    choice = input("Enter account number to remove: ").strip()
                    if not choice.isdigit() or choice not in matches:
                        print(dimmed("Cancelled"))
                        return
                    identifier = choice

        account_num = self._resolve_account_identifier(identifier)
        if not account_num:
            raise AccountNotFoundError(
                f"No account found with identifier: {identifier}"
            )

        data = self._get_sequence_data()
        account_info = data.get("accounts", {}).get(account_num)

        if not account_info:
            raise AccountNotFoundError(f"Account-{account_num} does not exist")

        email = account_info.get("email")
        active_account = data.get("activeAccountNumber")

        # Check before the confirmation prompt (better UX); the chokepoint in
        # _delete_account_files re-checks as a safety net for all paths.
        self._ensure_no_live_session(account_num, email, "--remove-account")
        from claude_swap import desktop

        desktop_dir = self._desktop_dir(account_info)
        desktop.ensure_closed(desktop_dir)

        if str(active_account) == account_num:
            warning(f"Warning: Account-{account_num} ({email}) is currently active")

        if not assume_yes:
            note = self.desktop_removal_note(account_num)
            if note:
                print(note)
            confirm = input(
                f"Are you sure you want to permanently remove "
                f"Account-{account_num} ({email})? [y/N] "
            )
            if confirm.lower() != "y":
                print(dimmed("Cancelled"))
                return

        # The desktop folder goes first: a window opened since the check
        # above stops the removal here, before anything else is deleted.
        try:
            desktop.remove_profile(desktop_dir)
        except OSError as e:
            raise desktop.DesktopError(
                f"Could not delete {desktop_dir}: {e}. "
                f"Account-{account_num} was not removed."
            ) from e

        # Remove backup files
        self._delete_account_files(account_num, email)

        # Update sequence.json
        del data["accounts"][account_num]
        data["sequence"] = [n for n in data["sequence"] if n != int(account_num)]
        data["lastUpdated"] = get_timestamp()

        self._write_json(self.sequence_file, data)
        self._logger.info(f"Removed account {account_num}: {email}")
        print(f"{accent('Removed')} Account-{account_num} ({email})")

        self._prune_mappings(email, account_info.get("organizationUuid", ""))
        # AFTER the roster write, not before: the pin's own clear re-reads the
        # roster, and clearing first would have it resolve a slot that is still
        # there.
        self._clear_pin_if_removed(email, account_info.get("organizationUuid", ""))

    def _desktop_dir(self, account: dict) -> Path:
        """The data folder of this account's Claude Desktop window
        (``desktop.py``), whether or not one was ever opened."""
        from claude_swap import desktop

        return desktop.profile_dir(
            self.backup_dir,
            account.get("email", ""),
            account.get("organizationUuid", "") or "",
        )

    def desktop_removal_note(self, account_num: str) -> str | None:
        """The sentence a confirmation shows before an account is removed,
        when the account has a Claude Desktop folder that goes with it."""
        from claude_swap import desktop

        data = self._get_sequence_data() or {}
        account = data.get("accounts", {}).get(str(account_num))
        if not account:
            return None
        folder = self._desktop_dir(account)
        if not folder.exists():
            return None
        size_mb = desktop.folder_size(folder) / 1_000_000
        return (
            f"Its Claude Desktop folder ({size_mb:.0f} MB) is deleted too: "
            "that window's sign-in and its list of conversations."
        )

    def desktop_last_account(self, account_num: str) -> str | None:
        """Who the app's own record says was signed in last in this
        account's desktop window, when that is someone else: the slot number
        of another managed account, or ``"other"`` for an account that is no
        slot's. None when it was this account, or nothing says.
        """
        from claude_swap import desktop

        accounts = (self._get_sequence_data() or {}).get("accounts", {})
        account = accounts.get(str(account_num), {})
        own_uuid = (account.get("uuid") or "").strip()
        seen = desktop.last_account_uuid(self._desktop_dir(account))
        if not seen or not own_uuid or seen == own_uuid:
            return None
        return next(
            (
                num for num, other in accounts.items()
                if (other.get("uuid") or "").strip() == seen
            ),
            "other",
        )

    def desktop_windows(self) -> tuple[list[dict], list[str]]:
        """What ``cswap desktop`` lists: one row per account, in slot order,
        and the names of folders under the desktop root that are no
        account's.

        A row holds ``number``, ``email``, ``folder``, ``used`` (a window
        ever ran on it), ``open`` (None when the process list cannot be
        read), ``size`` in bytes, and ``last_account``
        (:meth:`desktop_last_account`).
        """
        from claude_swap import desktop

        data = self._get_sequence_data_migrated() or {}
        accounts = data.get("accounts", {})
        open_now = (
            desktop.open_folders(self.backup_dir) if desktop.supported() else set()
        )
        rows: list[dict] = []
        owned: set[str] = set()
        for num in data.get("sequence", []):
            account = accounts.get(str(num), {})
            folder = self._desktop_dir(account)
            owned.add(folder.name)
            used = desktop.has_profile(folder)
            rows.append({
                "number": str(num),
                "email": account.get("email", ""),
                "folder": folder,
                "used": used,
                "open": None if open_now is None else folder.name in open_now,
                "size": desktop.folder_size(folder) if used else 0,
                "last_account": (
                    self.desktop_last_account(str(num)) if used else None
                ),
            })
        root = desktop.desktop_root(self.backup_dir)
        try:
            strays = sorted(
                d.name for d in root.iterdir()
                if d.is_dir() and d.name not in owned
            )
        except OSError:
            strays = []
        return rows, strays

    def _build_accounts_info(self) -> list[tuple[int, str, str, str, bool, str, str]]:
        """Build per-account (num, email, org_name, org_uuid, is_active, creds, alias).

        Shared by list_accounts and the usage-aware switch helpers so the active
        slot is detected and credentials are read in exactly one place. The
        active slot is the one whose login the live store holds
        (:meth:`_active_slot`), and its credentials are that read of the live
        store; every other slot reads its backup copy.
        """
        data = self._get_sequence_data_migrated() or {}
        # THE LIVE LOGIN, not what the file literally says: this drives
        # `is_active`, which is the `(active)` marker in `cswap list` and
        # the `active` flag in `list --json`. Reading the config alone
        # tells the user the PIN is their active account while another
        # slot serves every request.
        current_identity = self._live_login_identity()

        active_num = None
        active: ActiveCredentials | None = None
        if current_identity is not None:
            active_num, active = self._active_slot(data, current_identity)

        accounts_info: list[tuple[int, str, str, str, bool, str, str]] = []
        # Reset each build; set below only when the active slot's OAuth Keychain
        # read failed with no fallback. Read by _static_usage_sentinel (main
        # thread writes it here before the fetch pool starts → no data race).
        self._record_active_verdict(None)
        for num in data.get("sequence", []):
            account = data.get("accounts", {}).get(str(num), {})
            email = account.get("email", "unknown")
            org_name = account.get("organizationName", "") or ""
            org_uuid = account.get("organizationUuid", "") or ""
            alias = account.get("alias", "") or ""
            is_active = str(num) == active_num

            if is_active:
                if active is None:
                    active = self._read_active_credentials()
                creds = active.value or ""
                self._record_active_verdict(active)
            else:
                # Display read cache: this value feeds sentinels, token-status
                # lines and the usage GET. Nothing writes or POSTs it — the
                # consume gate re-reads under its lock and adopts a moved
                # generation instead of consuming a stale snapshot, and
                # strike binding re-reads before any heal (_entry_token_dead).
                creds = self._read_account_credentials(str(num), email, cached=True)

            accounts_info.append((num, email, org_name, org_uuid, is_active, creds, alias))
        return accounts_info

    def _recovery_may_write_live(
        self, account_num: str, refresh_input: str, live: str
    ) -> bool:
        """The live store is the roster's active slot's. A grant refreshed
        from the live credential goes back where it came from; another
        slot's backup may not, or the machine changes login with no switch
        recorded and the roster still naming the old slot."""
        if refresh_input == live:
            return True
        data = self._get_sequence_data() or {}
        recorded = data.get("activeAccountNumber")
        if recorded is None or str(recorded) == str(account_num):
            return True
        key = (account_num, "", "not-the-active-slot")
        if key not in self._provenance_warned:
            self._provenance_warned.add(key)
            self._logger.warning(
                "Account-%s's credential was refreshed for its backup only: "
                "the roster's active slot is %s, and the live store is that "
                "slot's to keep.", account_num, recorded,
            )
        return False

    def _fetch_active_usage(
        self,
        account_num: str,
        email: str,
        creds: str,
        org_uuid: str = "",
        last_usage: dict | None = None,
    ) -> FetchRecord:
        """Usage fetch for the active/default account, refreshing an expired
        token under Claude Code's own lock protocol.

        Claude Code 2.1.218 is built to *adopt* an externally rotated
        credential rather than collide with it: its refresh takes the
        ``.oauth_refresh.lock`` + legacy ``.claude.lock`` pair, re-reads the
        store under the lock, and skips the network call when the token
        already changed (race-resolved); its 401 path re-reads the store
        before forcing re-auth. So a rotation performed under those same
        locks — re-check, POST, persist, release, all inside — is serialized
        against a live Claude Code and then adopted by it. An owner being
        present is therefore no longer a reason to leave an expired token
        dead (the old behavior stranded idle machines: the owner never
        refreshed, and the dead token 401'd the identity probe, cascading
        into ``unresolved`` switch bounces).

        Two invariants:

        - **Provenance (issue #117)**: a live credential is only CONSUMED
          (its grant POSTed) or WRITTEN into the slot backup when its
          lineage is attributed to the slot — backup-lineage match, a
          profile-oracle verdict from the fresh pass (see
          ``_resync_rotated_backup``), or a refresh POST of our own (memoed
          in ``_probe_verdicts``). Unattributable live bytes are never
          consumed or persisted — but when they are *dead* (expired) and
          the slot's own backup still holds a usable credential, the backup
          is restored to the live store: the backup is by definition the
          slot's credential, so no foreign lineage can be poisoned by it
          (measured field case: a stale cross-machine sync landing an
          already-superseded credential).
        - **Never discard a consumed generation**: once the refresh grant is
          POSTed, the successor is persisted unconditionally (active store +
          slot backup; backup even survives a failing live write). A consumed
          generation left as the live credential is the account-death shape —
          the token endpoint rejects its reuse (verified: invalid_grant on
          re-presentation, siblings unaffected). The active store is left
          unwritten when the backup holds the successor and a second read
          does not show the login that was renewed: a sign-in was saved while
          the request was out, or the store cannot be read. A new login
          stays; after a failed read the next pass restores the successor
          from the backup.
        """
        oauth_data = oauth.extract_oauth_data(creds)
        if not oauth_data or not oauth_data.get("accessToken"):
            return FetchRecord(sentinel=USAGE_NO_CREDENTIALS)

        # Every defer before the grant is consumed routes through this: a
        # genuinely expired token earns the sentinel, but a locally-valid
        # server-401'd one (force_refresh set) must surface its 401 record —
        # the store then paces retries with backoff/strike accounting instead
        # of "token expired" mislabeling an unexpired token.
        def _defer(record: "FetchRecord | None") -> "FetchRecord":
            return record or FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)

        # The CONSUME LOCK, taken in the gate's own order (consume -> global).
        # This path can POST the slot's BACKUP refresh token — refresh_input
        # becomes `backup` when the live bytes moved or were cleared — so it
        # is a second backup-token POST outside consume_backup_grant, and the
        # gate's mutual exclusion was not total. Measured: with
        # .consume-N.lock held by another process, this still POSTed.
        #
        # The interleaving it closes: is_active is decided once per collect
        # pass, so a pass that started before a `cswap switch` routes slot N
        # through the gate while a later pass treats N as active and arrives
        # here. The gate releases the global lock across its POST by design,
        # so this path could take it, read the same lineage and POST it too —
        # one wins, the loser gets invalid_grant and strikes a live account.
        force_refresh: FetchRecord | None = None
        if not oauth.is_oauth_token_expired(oauth_data.get("expiresAt")):
            outcome = oauth.try_fetch_usage_for_account(
                account_num, email, creds, is_active=True,
                **self._probe_options(last_usage),
            )
            if outcome.error != "http-401":
                if outcome.usage is not None:
                    # The server just accepted this credential. If its
                    # lineage differs from the slot backup, CC rotated during
                    # normal use and nothing resynced the backup
                    # (rotation-before-collection): the backup holds the
                    # consumed predecessor, and at the next expiry the
                    # recovery branch would POST that dead grant —
                    # invalid_grant, and a healthy slot quarantined. Resync
                    # now, under the same guards as the adopt branch — but
                    # never from a DEGRADED read: the keychain-fallback
                    # plaintext may itself be the consumed predecessor
                    # (still server-valid for its access-token tail), and
                    # writing it would clobber a fresher backup. Serving is
                    # fine; writing waits for a non-degraded pass.
                    if not self._active_read_degraded:
                        self._resync_rotated_backup(
                            account_num, email, org_uuid, creds
                        )

                    def _confirmed_foreign() -> bool:
                        # Same shape as `_consume_backup_grant_locked`'s
                        # `_condemned`: this runs outside the locked `try`
                        # below, and `_lineage_key` reads `sequence.json`
                        # with `strict=True`, raising `ConfigError` on a
                        # torn/unreadable file. Unreadable is absence of
                        # evidence, never a refusal — caught here instead of
                        # escaping uncaught through `_fetch_active_usage`
                        # (whose caller, `_fetch_account_usage`, promises
                        # never to raise) and killing the whole collect pass.
                        try:
                            return self._probe_verdicts.get(
                                self._lineage_key(
                                    account_num, email,
                                    oauth.credential_fingerprint(creds) or "",
                                )
                            ) is False
                        except Exception:
                            return False

                    if self._probe_verdicts and _confirmed_foreign():
                        # The probe just proved the served credential is
                        # another account's: its quota is not this slot's,
                        # and recording it would poison history and switch
                        # decisions (#117's mis-keying shape). The sentinel
                        # reads as unknown headroom to autoswitch, whose
                        # failover switch stashes the foreign credential
                        # and restores the slot's backup — the repair.
                        return FetchRecord(
                            sentinel=USAGE_FOREIGN_CREDENTIAL
                        )
                return FetchRecord(
                    usage=outcome.usage,
                    error=outcome.error,
                    retry_after_s=outcome.retry_after_s,
                )
            # A locally-valid token the server rejects: revoked out-of-band
            # (measured: a sibling machine rotating a synced lineage kills
            # the predecessor access token before its expiresAt) or clock
            # skew. Mirror CC's own 401 reaction — refresh — instead of
            # letting the store's failure backoff loop a dead token for
            # hours until it expires locally. Kept as the fallback record:
            # when no recovery path exists the 401 must reach the store as
            # an ERROR (backoff, strike accounting), not a "token expired"
            # sentinel mislabeling an unexpired token.
            force_refresh = FetchRecord(
                error=outcome.error, retry_after_s=outcome.retry_after_s,
            )

        # Expired (or server-rejected). Before any recovery that would
        # CONSUME a refresh token: a degraded read (the OAuth Keychain
        # failed and a fallback covered it) may be serving a stale
        # generation — on macOS Claude Code rotates keychain-only, so the
        # plaintext file and the slot backup can both hold the consumed
        # predecessor and AGREE with each other. POSTing that rt would
        # yield invalid_grant and a false dead-token strike on a live
        # account (measured field incident). Adopt/serve stays allowed
        # above; consumption is refused until the keychain reads again —
        # CC refreshes on its own next use, exactly the pre-#167 shape.
        if self._active_read_degraded:
            return _defer(
                force_refresh
                or FetchRecord(sentinel=USAGE_KEYCHAIN_UNAVAILABLE)
            )

        # Store-resolution parity (M4), same refusal as the consume gate:
        # with CLAUDE_SECURESTORAGE_CONFIG_DIR set, CC reads/writes a
        # redirected store while this path resolves the default one (capture
        # mirrors it since #205; this one does not) — the copy about to be
        # consumed is the stale predecessor by construction.
        # Serving usage on a still-valid token (above) is fine; consuming
        # or persisting against the left-behind store is not. The distinct
        # kind surfaces the remedy (ERROR_NOTES) instead of striking a
        # healthy account.
        if os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR"):
            self._logger.warning(
                "CLAUDE_SECURESTORAGE_CONFIG_DIR is set; cswap mirrors it "
                "when capturing a credential but not when refreshing one, "
                "so refusing to refresh account %s's active credential "
                "(unset the variable or run from a normal shell).",
                account_num,
            )
            return FetchRecord(error="store-unmirrored")

        # Attribution against the slot's
        # stored backup decides HOW to recover, never whether to give up
        # outright: attributable live → refresh it; unattributable live but
        # usable backup → restore the backup (the slot's own credential —
        # the stranded-live and stale-sync shapes both heal here).
        backup = self._read_account_credentials(account_num, email)
        backup_fp = oauth.credential_fingerprint(backup)
        backup_oauth = oauth.extract_oauth_data(backup)
        backup_usable = bool(
            backup_oauth
            and backup_oauth.get("accessToken")
            and backup_oauth.get("refreshToken")
        )
        attributable = creds == backup or (
            oauth.credential_fingerprint(creds) == backup_fp
        )
        if not attributable and not backup_usable:
            # Nothing safe to consume and nothing to restore from. Warn once
            # per condition, not per collect pass.
            if (account_num, email, "unattributable") not in self._provenance_warned:
                self._provenance_warned.add((account_num, email, "unattributable"))
                self._logger.warning(
                    "Active credential does not match Account-%s's stored "
                    "backup and the backup is unusable; cannot refresh "
                    "(provenance unknown).",
                    account_num,
                )
            return _defer(force_refresh)
        self._provenance_warned.discard((account_num, email, "unattributable"))

        # Claude Code's own sequence: locks → re-read → decide → POST →
        # persist unconditionally → release. A concurrently refreshing CC is
        # serialized here and adopts our rotation on its next locked re-read.
        try:
            # Lock order matches the switch path (switch_to): cswap's own
            # account lock first, then Claude Code's. FileLock excludes
            # concurrent swap/move relocations (their docstring relies on
            # usage-refresh persists taking this lock); the CC pair excludes
            # a concurrently refreshing Claude Code. Nothing inside
            # re-acquires FileLock, so the a07c767 non-reentrancy hazard
            # does not apply.
            # The config lock is NOT taken here: CC holds only the
            # credential locks across its POST, and the config lock guards a
            # local ~/.claude.json RMW with a ~10s retry budget on CC's side
            # — holding it through a slow POST could exhaust a concurrent CC
            # config save's retries. It is narrowed to the live-store write
            # below (the one step that can touch ~/.claude.json).
            with (
                FileLock(self.credentials_dir / f".consume-{account_num}.lock"),
                FileLock(self.lock_file),
                claude_credentials_lock(),
            ):
                seen = self._read_active_credentials()
                if seen.keychain_unavailable or seen.degraded:
                    # The Keychain read failed, whether or not the fallback
                    # file answered. That file can hold the consumed
                    # predecessor and agree with the slot's backup, and the
                    # account ids in it would pass the identity check below,
                    # so nothing here may be consumed: the same refusal as
                    # the one made on the collector's read above.
                    return _defer(
                        force_refresh
                        or FetchRecord(sentinel=USAGE_KEYCHAIN_UNAVAILABLE)
                    )
                live = seen.value
                if live is None:
                    # Read ERROR (unreadable store) — not absence. The store
                    # may hold a newer credential we cannot see; guessing
                    # here could consume a superseded grant. Defer to the
                    # next pass.
                    return _defer(force_refresh)
                live_oauth = oauth.extract_oauth_data(live) if live else None
                # Under-lock TOCTOU guards. A `cswap switch` or `/login`
                # completing between the pre-lock attribution and lock
                # acquisition replaces the live credential (and the config
                # identity). Two independent checks, because rotation and
                # switching move different markers:
                # - identity (``_live_login_is_slots``): the account ids in
                #   the login just re-read, else the config's oauthAccount
                #   (email AND organization — two managed slots may share an
                #   email across orgs). A switch/login changes it; a CC token
                #   rotation does not. Mismatch → the live store now belongs
                #   to another account — nothing here is ours to adopt,
                #   consume, or overwrite. Runs even when the live blob is
                #   empty or non-OAuth (live_oauth None): a switch to an
                #   API-key account landing in the gap leaves exactly that
                #   shape, and the config decides it. An empty live WITH our
                #   identity (CC cleared the credential) still passes — that
                #   is a recovery case.
                # - lineage (refresh-token fingerprint): decides whether the
                #   live bytes may be CONSUMED or must be replaced from the
                #   backup.
                if not self._live_login_is_slots(
                    live, account_num, email, org_uuid
                ):
                    return _defer(force_refresh)
                if (
                    live_oauth
                    and live != creds
                    # A CC invalid_grant wipe empties the token fields in
                    # place but keeps metadata (observed on 2.1.181), and an
                    # external writer can land an accessToken-only blob —
                    # either way a "non-expired" look without a full token
                    # pair must not be adopted (the resync would replace the
                    # backup's only refresh token).
                    and live_oauth.get("accessToken")
                    and live_oauth.get("refreshToken")
                    and not oauth.is_oauth_token_expired(
                        live_oauth.get("expiresAt")
                    )
                ):
                    # Someone (a live CC) already rotated it — adopt, consume
                    # nothing. Mirrors CC's race-resolved path. Resync the
                    # slot backup so the rotated lineage stays attributable
                    # at the NEXT expiry — but only when the lineage is
                    # attributable NOW (backup lineage, or an oracle/memo
                    # verdict): a foreign fresh credential under a stale
                    # config satisfies every local condition here, and
                    # writing it would destroy the slot's refresh token. An
                    # unverified lineage is adopted for usage only (network
                    # is forbidden under these locks); the next collect pass
                    # reads it fresh and the oracle-checked resync heals the
                    # backup one pass late.
                    live_verdict = self._probe_verdicts.get(
                        self._lineage_key(
                            account_num, email,
                            oauth.credential_fingerprint(live) or "",
                        )
                    )
                    if live_verdict is False:
                        # Known-foreign: don't adopt, don't serve usage
                        # mislabeled as this slot's. The foreign sentinel
                        # (not a defer) so autoswitch fails over instead of
                        # idle-holding — the switch is what repairs the
                        # drift.
                        return FetchRecord(
                            sentinel=USAGE_FOREIGN_CREDENTIAL
                        )
                    working = live
                    if live_verdict or (
                        oauth.credential_fingerprint(live) == backup_fp
                    ):
                        try:
                            # attributed=True: the condition just above IS
                            # the guard's own rule (an oracle-verified
                            # `live_verdict`, or a fingerprint match against
                            # the slot's own backup).
                            self._write_account_credentials(
                                account_num, email, live, attributed=True
                            )
                        except Exception:
                            self._logger.warning(
                                "Backup resync after adopting a rotated "
                                "credential failed for account %s; the next "
                                "expiry may refuse to refresh until a "
                                "switch resyncs it.", account_num,
                            )
                    else:
                        self._logger.debug(
                            "Adopted a rotated live credential for account "
                            "%s without a lineage verdict; backup resync "
                            "deferred to the next fresh pass's oracle "
                            "check.", account_num,
                        )
                else:
                    # Pick the credential whose grant may be consumed:
                    # - live, when its lineage matches the backup (rotated /
                    #   drifted bytes of this slot);
                    # - the backup itself, when the live bytes moved to a
                    #   foreign-but-dead lineage or were cleared (restore);
                    # - what the collector read, as the last resort.
                    # Foreign live bytes that appeared only mid-flight (live
                    # differs from what the collector read AND from the
                    # backup lineage) mean an actor is mutating the store
                    # right now — defer rather than fight it.
                    restore_source = None
                    posted = False
                    if live_oauth is not None and (
                        oauth.credential_fingerprint(live) == backup_fp
                    ):
                        # Live is the slot's own lineage (possibly drifted) —
                        # its bytes are the freshest copy of the grant.
                        refresh_input = (
                            live if live_oauth.get("refreshToken") else
                            (backup if backup_usable else creds)
                        )
                    elif not live:
                        # CC cleared the live store — recover from the
                        # backup's grant.
                        refresh_input = backup if backup_usable else creds
                    elif live == creds:
                        # Nothing moved since the collector read, but the
                        # bytes don't match the backup's lineage. The
                        # generation ordering (expiresAt moves forward on
                        # every rotation) SELECTS a candidate, but only an
                        # ownership verdict LICENSES consuming it:
                        # - backup newer → live is a stranded consumed
                        #   generation or a stale external sync; the backup
                        #   is the slot's real credential — restore or
                        #   refresh from it, never POST the dead live grant.
                        # - live newer AND this process attributed the
                        #   lineage (own refresh POST, or a fresh-pass
                        #   oracle match whose backup write failed) — POST
                        #   live, the valid successor.
                        # - live newer but unattributed → could equally be a
                        #   foreign credential under a stale config; POSTing
                        #   would consume another machine's grant. Defer to
                        #   CC's next use (pre-#167 behavior for this shape
                        #   — the slept-through-rotation and cross-process
                        #   drift subcases give up auto-heal by design).
                        live_exp = (live_oauth or {}).get("expiresAt") or 0
                        backup_exp = (
                            backup_oauth.get("expiresAt") or 0
                            if backup_oauth else 0
                        )
                        if (
                            live_oauth
                            and live_oauth.get("refreshToken")
                            and live_exp > backup_exp
                        ):
                            if self._probe_verdicts.get(
                                self._lineage_key(
                                    account_num, email,
                                    oauth.credential_fingerprint(live) or "",
                                )
                            ):
                                refresh_input = live
                            else:
                                key = (account_num, email,
                                       "expiry-unattributed")
                                if key not in self._provenance_warned:
                                    self._provenance_warned.add(key)
                                    self._logger.warning(
                                        "Live credential is newer than "
                                        "Account-%s's backup but its "
                                        "ownership is unverified; refresh "
                                        "deferred to Claude Code's next "
                                        "use.", account_num,
                                    )
                                return _defer(force_refresh)
                        else:
                            refresh_input = backup if backup_usable else creds
                    else:
                        # Live moved mid-flight to bytes that are neither
                        # what the collector read nor the backup's lineage —
                        # another actor is mutating the store; defer.
                        return _defer(force_refresh)
                    input_oauth = oauth.extract_oauth_data(refresh_input)
                    if (
                        refresh_input == backup
                        and backup_usable
                        and not force_refresh
                        and input_oauth
                        and not oauth.is_oauth_token_expired(
                            input_oauth.get("expiresAt")
                        )
                    ):
                        # The backup already holds a live, non-expired
                        # credential (a prior locked refresh persisted it but
                        # the live write failed, stranding the live store on
                        # the consumed generation). Restore it — no POST, no
                        # generation consumed.
                        restore_source = backup
                        working = backup
                    else:
                        # The POST runs while holding the account FileLock
                        # (contended by `cswap switch` with a 10s acquire
                        # budget) and CC's credential locks. Bound it well
                        # inside that budget so a slow network can't make a
                        # concurrent switch's acquire expire — the switch
                        # then waits out the tail instead of erroring.
                        def _condemned(fp: str) -> bool:
                            # Same shape as `_consume_backup_grant_locked`'s
                            # `_condemned`: `_lineage_key` reads
                            # `sequence.json` with `strict=True` and raises
                            # `ConfigError` on a torn/unreadable file.
                            # Unreadable is absence of evidence, never a
                            # refusal — caught here instead of escaping to
                            # this call's own blanket `except Exception`
                            # (below), which would otherwise defer a live
                            # refresh for one pass on no evidence at all.
                            try:
                                return self._probe_verdicts.get(
                                    self._lineage_key(account_num, email, fp)
                                ) is False
                            except Exception:
                                return False

                        # Bracketed in the log like the gate's POST (see
                        # ``_consume_backup_grant_locked``).
                        self._logger.info(
                            "Refresh starting for account %s (%s).",
                            account_num,
                            _fingerprint_head(
                                oauth.credential_fingerprint(refresh_input)
                            ),
                        )
                        result = oauth.try_refresh_oauth_credentials(
                            refresh_input, timeout_s=6.0,
                            condemned=_condemned,
                        )
                        if result.error is not None or not result.credentials:
                            self._logger.info(
                                "Refresh for account %s ended without a "
                                "successor (%s).",
                                account_num, result.error or "empty reply",
                            )
                        if result.error in (
                            "invalid_grant", "no_refresh_token"
                        ) or (
                            result.error is None and not result.credentials
                        ):
                            # Permanently unrefreshable: dead lineage or a
                            # credential with no refresh token at all.
                            # Demotion check before condemning: re-read the
                            # SOURCE the POSTed bytes came from — a lineage
                            # that moved while our POST was in flight means
                            # we consumed a superseded copy (a writer raced
                            # us), which is evidence about OUR bytes, not
                            # the slot. Compare like with like: live-sourced
                            # input against the live store, backup-sourced
                            # input against the backup (comparing a backup
                            # input to the live store reads "moved" on every
                            # pass by construction — a permanent false
                            # negative that would keep a dead lineage out
                            # of quarantine forever). Record transient; the
                            # next pass consumes the newer lineage. (#121
                            # discipline: local reads only, no network,
                            # failure degrades to today.)
                            try:
                                if refresh_input == backup:
                                    source_now = (
                                        self._read_account_credentials(
                                            account_num, email
                                        )
                                    )
                                else:
                                    source_now = (
                                        self._read_credentials() or ""
                                    )
                                moved = (
                                    bool(source_now)
                                    and oauth.credential_fingerprint(
                                        source_now
                                    )
                                    != oauth.credential_fingerprint(
                                        refresh_input
                                    )
                                )
                            except Exception:
                                moved = False
                            if moved:
                                return FetchRecord(error="refresh-failed")
                            # Surface as an ERROR so the store advances auth
                            # strikes, applies backoff, and the quarantine
                            # scan flips the account to "re-login needed" —
                            # a bare sentinel is a no-op to the store and
                            # would re-POST every pass. The strike binds to
                            # the consumed generation's fingerprint.
                            return FetchRecord(
                                error=result.error or "invalid_grant",
                                struck_fp=oauth.credential_fingerprint(
                                    refresh_input
                                ),
                            )
                        if result.error is not None:
                            # Transient failure: backoff via store. A network
                            # failure keeps its kind so callers can tell it
                            # from a dead token, and "foreign-lineage" keeps
                            # its own identity too (mirrors
                            # try_fetch_usage_for_account's own retry-branch
                            # treatment): collapsing it to the generic
                            # "refresh-failed" hides the one signal this branch
                            # exists to produce. No strike either way: struck_fp
                            # is only set in the branch above.
                            if result.error == "foreign-lineage":
                                return FetchRecord(error=result.error)
                            return FetchRecord(
                                error=(
                                    "network" if result.offline
                                    else "refresh-failed"
                                )
                            )
                        working = result.credentials
                        posted = True
                        # Our own POST produced this lineage — self-attributed,
                        # no oracle needed. The verdict is what lets the next
                        # expiry consume it if the backup write below fails.
                        self._probe_verdicts[
                            self._lineage_key(
                                account_num, email,
                                oauth.credential_fingerprint(working or "")
                                or "",
                            )
                        ] = True
                        self._provenance_warned.discard(
                            (account_num, email, "expiry-unattributed")
                        )
                    # The credential must reach the stores — after a POST the
                    # grant is consumed and the successor MUST survive in at
                    # least one of them. Attempt both; tolerate either
                    # failing alone. (For a restore, the backup already holds
                    # it; only the live store needs the write.)
                    backup_ok = live_ok = True
                    if restore_source is None:
                        try:
                            # attributed=True: `working` is either our own
                            # POST's result (self-attributed, see above) or
                            # `restore_source`'s exact bytes for this same
                            # slot — never another account's.
                            self._write_account_credentials(
                                account_num, email, working, attributed=True
                            )
                        except Exception:
                            backup_ok = False
                            self._logger.warning(
                                "Backup write failed after a consumed "
                                "refresh for account %s; attempting the "
                                "active store.",
                                account_num,
                            )
                    # The live store is written only when a second read shows
                    # it still holds the login read under these locks. Claude
                    # Code saves a sign-in under its storage write lock
                    # (``.storage-write`` in the config directory, read in
                    # 2.1.337), which this path does not take, so one can
                    # land while the request above is out. That login is
                    # newer than anything here and stays; the slot's backup
                    # then keeps the successor alone. A second read that
                    # fails is treated the same way, since the store may hold
                    # a login this pass cannot see: the next pass writes the
                    # backup's copy through the restore branch above. Without
                    # a backup copy the write goes ahead unseen: a consumed
                    # grant's successor must exist somewhere.
                    replaced = unseen = False
                    try:
                        # _write_credentials can touch ~/.claude.json (via
                        # _clear_managed_key) — the config lock covers the
                        # second read and this write, nothing else. A timeout
                        # here is a live-write failure (the grant is already
                        # consumed), not a defer.
                        with claude_config_lock():
                            current = live
                            if backup_ok:
                                # The rule of ``_live_login_holds``: a read
                                # error, an unreadable Keychain, and a
                                # Keychain failure that the fallback file
                                # covered all leave what Claude Code holds
                                # unseen.
                                try:
                                    seen = self._read_active_credentials()
                                except Exception:
                                    seen = None
                                unseen = (
                                    seen is None
                                    or seen.value is None
                                    or seen.keychain_unavailable
                                    or seen.degraded
                                )
                                if not unseen:
                                    current = seen.value
                                    replaced = (
                                        oauth.credential_fingerprint(current)
                                        != oauth.credential_fingerprint(live)
                                    )
                            if not (replaced or unseen):
                                # A REFUSAL IS A DEFERRAL: it leaves the
                                # live store on bytes this pass judged
                                # unusable, which is the state the guard
                                # below reports.
                                live_ok = self._recovery_may_write_live(
                                    account_num, refresh_input, live
                                )
                                if live_ok:
                                    # The shared fields (mcpOAuth, ...) are
                                    # the live store's, as of the second
                                    # read: a successor built from the backup
                                    # or the collector's read carries that
                                    # snapshot's, and Claude Code can save
                                    # one while the request is out.
                                    live_write = working
                                    if refresh_input != current:
                                        live_write = self._prepare_credentials_for_activation(
                                            working, current
                                        )
                                    self._write_credentials(live_write)  # active store — CC reads this
                    except Exception:
                        live_ok = False
                        self._logger.warning(
                            "Active-store write failed after a %s for "
                            "account %s.",
                            "backup restore" if restore_source is not None
                            else "consumed refresh",
                            account_num,
                        )
                    if replaced:
                        self._logger.info(
                            "The live login changed while account %s's was "
                            "being renewed; it was left alone and the renewed "
                            "login is in the slot's backup.",
                            account_num,
                        )
                    elif unseen:
                        live_ok = False
                        self._logger.warning(
                            "The live store could not be read again before "
                            "account %s's renewed login was written to it; "
                            "it was left alone and the renewed login is in "
                            "the slot's backup.",
                            account_num,
                        )
                    if not backup_ok and not live_ok:
                        # The grant is consumed and neither store holds the
                        # successor (a refused live write is a return value,
                        # not an exception, so the handler above never sees
                        # it): stash it in the consume gate's shape, keyed
                        # on the generation it superseded, so the next gate
                        # pass adopts it.
                        try:
                            self._store._write_unclaimed_credential(
                                working,
                                {
                                    "reason": "recovery-write-refused",
                                    "configSlot": account_num,
                                    "consumedFp": oauth.credential_fingerprint(
                                        refresh_input
                                    ),
                                },
                            )
                        except Exception:
                            self._logger.warning(
                                "Backup and active-store writes failed after "
                                "a consumed refresh for account %s; the "
                                "rotated credential was NOT persisted "
                                "anywhere — re-login may be required.",
                                account_num,
                            )
                        else:
                            # Closes the start line: neither store was
                            # written, so the saved line below cannot fire.
                            self._logger.info(
                                "Refresh for account %s stashed its "
                                "successor (%s).",
                                account_num,
                                _fingerprint_head(
                                    oauth.credential_fingerprint(working)
                                ),
                            )
                    if posted and (backup_ok or live_ok):
                        # A failed write of either store has its own warning
                        # above; this line says the successor exists on disk.
                        self._logger.info(
                            "Refresh for account %s saved its successor (%s).",
                            account_num,
                            _fingerprint_head(
                                oauth.credential_fingerprint(working)
                            ),
                        )
                    if not live_ok:
                        # Live still holds the dead token — don't serve
                        # usage for a credential CC can't currently use.
                        return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
        except LockError:
            # A live holder — Claude Code mid-refresh (ClaudeCodeLockTimeout)
            # or another cswap operation holding the account FileLock. Either
            # way the credential is being handled; try again next tick rather
            # than steal, wait unboundedly, or raise through the never-raises
            # fetch contract.
            self._logger.info(
                "Credential locks held elsewhere; deferring the "
                "active-token refresh for account %s to the next pass.",
                account_num,
            )
            return _defer(force_refresh)
        except Exception:
            # _fetch_account_usage promises never to raise into the collect
            # pass (a raising worker would kill the whole pass for every
            # account). Config/lock-file I/O errors land here.
            self._logger.warning(
                "Active-token refresh for account %s failed unexpectedly; "
                "deferring to the next pass.", account_num, exc_info=True,
            )
            return _defer(force_refresh)

        outcome = oauth.try_fetch_usage_for_account(
            account_num, email, working, is_active=True,
            **self._probe_options(last_usage),
        )
        return FetchRecord(
            usage=outcome.usage,
            error=outcome.error,
            retry_after_s=outcome.retry_after_s,
        )

    def _resync_rotated_backup(
        self, account_num: str, email: str, org_uuid: str, creds: str
    ) -> None:
        """Resync the slot backup after a rotation that completed elsewhere.

        The fresh-token fast path serves usage off a credential the server
        just accepted. When that credential's lineage differs from the slot
        backup, Claude Code rotated during normal use and nothing resynced
        the backup (rotation-before-collection): the backup still holds the
        consumed predecessor, and the next expiry's recovery branch would
        POST that dead grant — invalid_grant on a healthy slot. This is the
        adopt-branch resync extended to a rotation that already completed:
        same identity re-check, same full-token-pair guard, same locks.

        The config identity alone cannot attribute the drifted bytes: a
        foreign credential can occupy the live store while ``~/.claude.json``
        still names this slot (partial cross-machine sync of the credential
        store; a poll landing inside ``/login``'s non-atomic write), and
        writing those bytes would destroy the slot's only surviving refresh
        token. So the drifted lineage — including the empty-backup *seeding*
        case — must be attributed by the profile oracle before it is
        persisted: probed here, before any lock (network under locks is
        forbidden), while the access token is known-fresh (the usage
        endpoint just accepted it). Definitive verdicts are memoized per
        lineage so a persistent drift state doesn't re-probe every pass.

        :meth:`_save_active_login` calls this before any usage request, for a
        quarantined slot's new login. The probe is then that token's first
        request, and a refused one leaves the backup alone like any other
        unresolved probe.

        Best-effort: any failure (lock contention, read error, identity
        moved, oracle unreachable) just leaves the backup stale — the
        recovery branch consumes nothing it cannot attribute. Never raises.
        """
        try:
            creds_oauth = oauth.extract_oauth_data(creds)
            if not (
                creds_oauth
                and creds_oauth.get("accessToken")
                and creds_oauth.get("refreshToken")
            ):
                return  # never seed a backup with a partial token pair
            backup = self._read_account_credentials(account_num, email)
            if backup and (
                oauth.credential_fingerprint(creds)
                == oauth.credential_fingerprint(backup)
            ):
                return  # same lineage — nothing drifted
            fp = oauth.credential_fingerprint(creds) or ""
            verdict = self._probe_verdicts.get(
                self._lineage_key(account_num, email, fp)
            )
            if verdict is False:
                return  # known-foreign lineage; already warned
            if verdict is not True:
                resolved = oauth.fetch_oauth_profile(
                    oauth.extract_access_token(creds) or ""
                )
                if resolved is None:
                    self._logger.debug(
                        "Ownership probe for account %s's drifted live "
                        "credential failed; resync skipped this pass.",
                        account_num,
                    )
                    return
                match = self._resolved_matches_slot_identity(
                    account_num, resolved
                )
                if match is None:
                    self._logger.debug(
                        "Ownership of account %s's drifted live credential "
                        "is unverifiable (no stored uuid, partial profile); "
                        "resync skipped this pass.",
                        account_num,
                    )
                    return
                # Key built AFTER the match: an email-path affirmation just
                # backfilled the slot uuid, and the verdict must live under
                # the identity consults will rebuild from now on.
                self._probe_verdicts[
                    self._lineage_key(account_num, email, fp)
                ] = match
                if not match:
                    key = (account_num, email, "resync")
                    if key not in self._provenance_warned:
                        self._provenance_warned.add(key)
                        self._logger.warning(
                            "Live credential resolves to a different "
                            "account than Account-%s's identity; backup "
                            "left untouched (foreign credential under a "
                            "stale config).",
                            account_num,
                        )
                    return
                self._provenance_warned.discard((account_num, email, "resync"))
            with (
                FileLock(self.lock_file),
                claude_credentials_lock(),
            ):
                # Identity re-check under the lock: a switch/login landing in
                # the gap means the live store is no longer this account's.
                # By the config alone, also for a login that carries account
                # ids: a skipped resync only leaves the backup stale, which
                # the locked refresh allows for, and nothing here can tell
                # an older live login from a newer stored one.
                if not self._live_identity_matches(email, org_uuid):
                    return
                # Verdict re-check under the lock: slot mutations hold this
                # FileLock, so rebuilding the key revalidates that the slot
                # still IS the account the oracle affirmed.
                if not self._probe_verdicts.get(
                    self._lineage_key(account_num, email, fp)
                ):
                    return
                # Re-read live under the lock and require it to still carry
                # the served (and oracle-attributed) credential's lineage
                # with a full pair — the fingerprint covers the refresh
                # token, so the bytes written share the probed lineage even
                # if the access token moved since the probe.
                live = self._read_credentials()
                if not live:
                    return
                live_oauth = oauth.extract_oauth_data(live)
                if not (
                    live_oauth
                    and live_oauth.get("accessToken")
                    and live_oauth.get("refreshToken")
                    and oauth.credential_fingerprint(live)
                    == oauth.credential_fingerprint(creds)
                ):
                    return
                # attributed=True: the oracle above (`_resolved_matches_slot_identity`)
                # already positively verified this lineage belongs to
                # `account_num`'s identity, re-checked under this lock.
                self._write_account_credentials(
                    account_num, email, live, attributed=True
                )
                self._logger.info(
                    "Resynced account %s's backup to the rotated live "
                    "credential (rotation completed outside a collect pass).",
                    account_num,
                )
        except LockError:
            return  # holder is mid-operation; the next pass retries
        except Exception:
            self._logger.warning(
                "Backup resync for account %s failed; the recovery branch's "
                "newer-generation check still guards the next expiry.",
                account_num, exc_info=True,
            )

    def _static_usage_sentinel(
        self, account_info: tuple[int, str, str, str, bool, str, str]
    ) -> str | None:
        """Sentinel state derivable without any network call, or ``None``.

        Re-derived on every collect pass (never persisted), so it can't
        outlive the condition that produced it.
        """
        num, email, _, _, is_active, creds, _alias = account_info
        if looks_like_api_key(creds):
            # Managed API-key account: no subscription quota to fetch.
            return USAGE_API_KEY
        if not creds or not oauth.extract_access_token(creds):
            if is_active and (
                self._active_keychain_unavailable or self._active_read_unreadable
            ):
                return USAGE_KEYCHAIN_UNAVAILABLE
            # Display read cache (a verdict, never bytes): a hit is the read
            # `_build_accounts_info` just made; after a failure the cooldown
            # makes this re-read free of spawns.
            if not is_active and self._read_account_credentials_ex(
                str(num), email, cached=True
            )[1]:
                # THIS slot's own read, not the process flag — which one
                # slot's clean read erased for every other slot. Measured with
                # every read denied and a real backup on slot 2:
                #
                #     before   slot2='no credentials'   slot9='no credentials'
                #     after    slot2='keychain unavailable'
                #
                # "no credentials" sends the user to re-add a slot that has one
                # — the dead end 41313b9 removed from three other sites.
                return USAGE_KEYCHAIN_UNAVAILABLE
            return USAGE_NO_CREDENTIALS
        # An expired active token is no longer a static state: the fetch path
        # refreshes it under Claude Code's own lock protocol (owner or not),
        # so the collect pass must reach it rather than short-circuit here.
        # USAGE_TOKEN_EXPIRED now only surfaces from the fetch path itself
        # (unattributable lineage, dead lineage, lock contention, failed
        # persist) — states that genuinely need the autoswitch ladder.
        return None

    def _fetch_account_usage(
        self,
        account_info: tuple[int, str, str, str, bool, str, str],
        rejected_fp: str | None = None,
        last_usage: dict | None = None,
    ) -> FetchRecord:
        """One network fetch for one account. Never raises. ``rejected_fp``
        is the row's refused-credential stamp, if any, and ``last_usage`` its
        stored reading (see ``_probe_options``)."""
        num, email, _, org_uuid, is_active, creds, _alias = account_info

        # The active/default account owns the live credential — route it
        # through the locked-refresh path (refreshes an expired token under
        # Claude Code's own lock protocol, owner or not).
        if is_active:
            return self._fetch_active_usage(
                str(num), email, creds, org_uuid, last_usage
            )

        from claude_swap.session import (
            read_session_credentials,
            session_identity_drifted,
        )

        has_live_session = bool(self._live_session_pids(str(num), email))

        # A session profile supersedes the backup copy as this account's
        # credential truth: claude rotates the token family inside the profile
        # and the backup only catches up once the session exits (adopted
        # below), so while one is live the backup's refresh token is a
        # consumed generation the server 401s forever — usage would silently
        # freeze at the last pre-session measurement. Fetch with the profile's
        # newest credential, strictly read-only (is_active=True: no refresh,
        # no persist): rotating the profile's family here would log the live
        # claude out the same way.
        session_dir = self._session_dir(str(num), email)
        session_creds = read_session_credentials(session_dir)
        if session_creds and session_identity_drifted(session_dir, email, org_uuid):
            # An in-session /login re-pointed the profile at a different
            # account; fetching with its credential would record THAT
            # account's usage under this slot's label. The profile no longer
            # holds this slot's token family, so the backup below is both the
            # right identity and safe to refresh — treat the slot as not
            # session-owned for this fetch.
            self._logger.debug(
                f"Session profile for account {num} is logged in as a "
                f"different account; fetching usage from the backup credential"
            )
            session_creds = None
            has_live_session = False
        if session_creds and not has_live_session:
            # The session has exited, so its family is nobody's to rotate but
            # the store's: adopt the profile head into the backup (which is a
            # consumed generation until then) and take the idle path below,
            # refresh included, on that credential. A profile already on the
            # backup's generation, or behind a fresh re-login in the backup,
            # needs no adoption and takes the same path on the backup. An
            # adoption that could not be decided -- a session record that
            # could not be read, lock contention, an unreadable profile
            # identity, a failed write -- leaves both copies as they were
            # AND keeps the profile's credential for the read-only fetch
            # below, as before adoption existed: the backup path would POST
            # a grant the profile may already have consumed (invalid_grant,
            # and a healthy slot struck), or rotate a family that a claude
            # behind the unreadable record still owns.
            try:
                adopted = self._adopt_session_credential(str(num), email, org_uuid)
            except LockError:
                adopted = None
            except Exception as e:
                # Never raises: this runs one worker per slot under
                # ``_run_usage_fetches``'s executor.map, where a raise
                # discards every slot's result for the pass (and the auto
                # engine's whole tick). The store write re-raises a failed
                # file write, and the lock file's own open can fail likewise.
                self._logger.warning(
                    f"Could not adopt account {num}'s session profile "
                    f"credential into its backup: {e}"
                )
                adopted = None
            if adopted:
                creds = session_creds
            if adopted is not None:
                session_creds = None
        if session_creds:
            session_oauth = oauth.extract_oauth_data(session_creds)
            if session_oauth and session_oauth.get("accessToken"):
                # The live claude refreshes lazily on its next API call;
                # requesting now would just 401 (same rule as the owned
                # active account in _fetch_active_usage).
                if oauth.is_oauth_token_expired(session_oauth.get("expiresAt")):
                    return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
                return self._read_only_fetch(
                    str(num), email, session_creds, rejected_fp, last_usage
                )

        if has_live_session or self._is_default_login_from_another_profile(
            email, org_uuid
        ):
            # No profile credential to read (wiped under the session, or
            # unreadable): the backup copy serves read-only, and once the
            # live claude has rotated past it the server refuses it for
            # good. An expired copy is known refused without asking.
            #
            # The default login polled from another profile's shell is owned
            # the same way. _build_accounts_info resolves the active slot
            # through CLAUDE_CONFIG_DIR, so this slot arrives here as idle
            # while the default profile's claude still rotates its family in
            # the default store. Refreshing the backup would consume the
            # generation that store holds and log that claude out.
            backup_oauth = oauth.extract_oauth_data(creds) or {}
            if oauth.is_oauth_token_expired(backup_oauth.get("expiresAt")):
                return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
            return self._read_only_fetch(
                str(num), email, creds, rejected_fp, last_usage
            )

        outcome = oauth.try_fetch_usage_for_account(
            str(num), email, creds,
            is_active=False,
            refresh_via=self.consume_backup_grant,
            **self._probe_options(last_usage),
        )
        return FetchRecord(
            usage=outcome.usage,
            error=outcome.error,
            retry_after_s=outcome.retry_after_s,
            struck_fp=outcome.struck_fp,
        )

    def _read_only_fetch(
        self,
        num: str,
        email: str,
        creds: str,
        rejected_fp: str | None,
        last_usage: dict | None = None,
    ) -> FetchRecord:
        """A fetch with a live session's credential, which cswap must never
        refresh. A 401 is the live claude having rotated past the copy we
        hold, and it renews on its own next call, so the slot is expired
        rather than failing; the refused token is stamped on the row so no
        pass asks again until the credential has changed. Every other error
        keeps its identity, a 429 above all, since that budget is the
        account's."""
        stamp = oauth.access_token_fingerprint(creds)
        if stamp is not None and stamp == rejected_fp:
            return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED)
        outcome = oauth.try_fetch_usage_for_account(
            num, email, creds, is_active=True,
            **self._probe_options(last_usage),
        )
        if outcome.error == "http-401":
            return FetchRecord(sentinel=USAGE_TOKEN_EXPIRED, rejected_fp=stamp)
        return FetchRecord(
            usage=outcome.usage,
            error=outcome.error,
            retry_after_s=outcome.retry_after_s,
        )

    def _run_usage_fetches(
        self,
        infos: list[tuple[int, str, str, str, bool, str, str]],
        entries: dict[str, UsageEntry] | None = None,
        relogged: dict[str, str] | None = None,
        session_relogged: dict[str, str] | None = None,
    ) -> dict[str, FetchRecord]:
        """Fetch the given accounts in parallel, staggering request starts so
        N accounts never hit the endpoint in the same instant. ``entries``
        is the pre-fetch snapshot, for each row's refused-credential stamp
        and stored reading. A slot in ``relogged`` or ``session_relogged``
        (slot -> the lease this collector holds on its row) is fetched only
        once its new login is saved as its backup
        (:meth:`_save_active_login`, :meth:`_save_session_login`)."""
        relogged = relogged or {}
        session_relogged = session_relogged or {}

        def fetch_one(
            idx_info: tuple[int, tuple[int, str, str, str, bool, str, str]]
        ) -> tuple[str, FetchRecord]:
            idx, info = idx_info
            if idx and _FETCH_STAGGER_S:
                time.sleep(idx * _FETCH_STAGGER_S)
            num = str(info[0])
            entry = entries.get(num) if entries else None
            if num in relogged and not self._save_active_login(
                info, relogged[num]
            ):
                # An error, not a sentinel: the store's failure backoff then
                # paces the next attempt.
                self._logger.info(
                    "Account %s's new login was not taken up this pass "
                    "(ownership unverified, a store busy, or the row taken "
                    "over by another collector); the next attempt waits for "
                    "the backoff.",
                    num,
                )
                return num, FetchRecord(error="login-unverified")
            if num in session_relogged:
                if entry is None:
                    return num, FetchRecord(error="login-unverified")
                saved_info = self._save_session_login(
                    info, session_relogged[num], entry
                )
                if saved_info is None:
                    self._logger.info(
                        "Account %s's renewed session profile was not taken "
                        "up this pass (incomplete or struck credential, live "
                        "session, store busy, or lease lost); the next "
                        "attempt waits for the backoff.",
                        num,
                    )
                    return num, FetchRecord(error="login-unverified")
                info = saved_info
            return num, self._fetch_account_usage(
                info,
                entry.rejected_fingerprint if entry else None,
                entry.last_good if entry else None,
            )

        with ThreadPoolExecutor() as executor:
            return dict(
                executor.map(self._with_active_verdict(fetch_one), enumerate(infos))
            )

    def _collect_usage_entries(
        self,
        accounts_info: list[tuple[int, str, str, str, bool, str, str]],
        fetch: set[str] | None = None,
        *,
        scheduled: bool = False,
    ) -> dict[str, UsageEntry]:
        """Store-backed usage collection: one :class:`UsageEntry` per account.

        ``fetch=None`` (on-demand callers: ``--list``/``--status``/switch
        strategies, dashboards) makes every account a candidate but respects
        the persisted poll plans; the auto engine passes an explicit set whose
        members may beat the serve TTL when their plan says so (urgent
        cadence) or, unless ``scheduled`` is set, when escalation needs them
        fresh. Final eligibility —
        freshness, backoff, claims, plans — is decided atomically by
        ``UsageStore.reserve``, so concurrent collectors can never
        double-fetch a slot. After each successful fetch the adapted cadence
        is persisted (``_persist_poll_plans``), making every surface inherit
        the same plan. A failed fetch only updates the entry's error/backoff
        fields, so the last-good measurement keeps being served
        (stale-on-error).
        """
        store = self._usage_store
        identities = {
            str(num): (email, org_uuid or "")
            for num, email, _org_name, org_uuid, _active, _creds, _alias in accounts_info
        }
        info_by_num = {str(info[0]): info for info in accounts_info}
        # Scoped-window models so the 429-stale trust bound honors per-model
        # (e.g. Fable) resets, matching the poll planner's window view.
        _threshold, _weekly_threshold, models = self._poll_policy_inputs()
        sentinels: dict[str, str] = {}
        for num, info in info_by_num.items():
            static = self._static_usage_sentinel(info)
            if static is not None:
                sentinels[num] = static

        entries = store.entries(identities, models)
        # Dead refresh-token lineage: quarantine. Surfacing the sentinel here both
        # drives the "re-login needed" display and (via ``num not in sentinels``
        # below) stops the endless fetch loop that would otherwise 401/429 forever.
        # ``relogged`` holds the quarantined slots that get an attempt all the
        # same, because a new login is waiting to be saved for them
        # (_active_login_replaced).
        relogged: set[str] = set()
        session_relogged: set[str] = set()
        for num in info_by_num:
            if num in sentinels:
                continue
            entry = entries[num]
            _i = info_by_num[num]
            if self._entry_token_dead(entry, num, _i[1], _i[5], _i[4]):
                if self._active_login_replaced(entry, _i):
                    relogged.add(num)
                elif (
                    (fetch is None or num in fetch)
                    and self._session_login_replaced(entry, _i)
                ):
                    session_relogged.add(num)
                else:
                    sentinels[num] = USAGE_RELOGIN_REQUIRED
            elif entry.auth_dead_strikes and entry.token_dead():
                # Struck, but no stored source still matches the condemned
                # generation — the fingerprint healed the verdict.
                # Clear the stale strike ROW too: display and fetch
                # eligibility (_row_eligible gates on the raw count) must
                # agree, or the slot silently freezes at last-good. A row
                # under another collector's lease is left to it (``claims``):
                # that collector has just saved a new login and its fetch is
                # in flight.
                self._usage_store.clear_dead_token(
                    [num], {num: identities[num]}, claims={}
                )
                entries = store.entries(identities, models)
        requested = [
            num
            for num in info_by_num
            if num not in sentinels and (fetch is None or num in fetch)
        ]
        struck_ok = relogged | session_relogged
        if fetch is None:
            # Repair reset-parked plans written by releases that stopped
            # polling exhausted accounts until their advertised reset. The
            # store recognizes that impossible deadline shape under the same
            # lock that installs the claim, so a concurrent valid replan is
            # never bypassed.
            claims = store.reserve(
                requested,
                identities,
                respect_plans=True,
                repair_overslept=True,
                struck_ok=struck_ok,
            )
        else:
            claims = store.reserve(
                requested,
                identities,
                respect_plans=False,
                repair_overslept=scheduled,
                struck_ok=struck_ok,
            )
        # An expired ACTIVE credential that cannot reach the fetch path (and
        # its locked refresh) this tick — failure backoff, a concurrent
        # collector's claim, poll-plan gate — must still surface the expired
        # state so the auto engine idle-holds instead of counting the gap
        # toward a spurious failover (Finding 2). When the gate lifts, the
        # fetch path refreshes the token and the sentinel clears itself.
        now = store.clock()
        for num, info in info_by_num.items():
            if num in sentinels or not info[4]:  # info[4] = is_active
                continue
            if num in claims:
                continue  # the fetch path will handle (or sentinel) it now
            if entries[num].held(now):
                # Held for another machine's reading (``cswap import-usage``):
                # that reading, not this token's refresh, is what the row is
                # waiting on, and it stays decision-trusted, so there is no
                # gap to idle-hold over. The fetch path refreshes the token
                # once the hold lapses.
                continue
            active_oauth = oauth.extract_oauth_data(info[5])
            if active_oauth and oauth.is_oauth_token_expired(
                active_oauth.get("expiresAt")
            ):
                sentinels[num] = USAGE_TOKEN_EXPIRED

        accepted: set[str] = set()
        if claims:
            pre = entries
            records = self._run_usage_fetches(
                [info_by_num[num] for num in claims],
                pre,
                {num: claims[num] for num in relogged if num in claims},
                {num: claims[num] for num in session_relogged if num in claims},
            )
            plans = self._plans_after_fetch(records, pre, info_by_num)
            accepted = store.record(records, identities, claims, plans)
            accepted_records = {
                num: record for num, record in records.items() if num in accepted
            }
            for num, record in accepted_records.items():
                if record.sentinel is not None:
                    sentinels[num] = record.sentinel
            entries = store.entries(identities, models)
            # A fetch that just returned invalid_grant advances the strike to the
            # dead threshold. The pre-fetch quarantine scan above couldn't see it,
            # so surface "re-login needed" in *this* pass instead of leaving the
            # slot looking merely refresh-failed until the next refresh notices.
            for num in accepted:
                _i = info_by_num[num]
                creds = _i[5]
                if num in session_relogged:
                    fresh, unreadable = self._read_account_credentials_ex(num, _i[1])
                    if not unreadable:
                        creds = fresh
                if self._entry_token_dead(
                    entries[num], num, _i[1], creds, _i[4]
                ):
                    sentinels[num] = USAGE_RELOGIN_REQUIRED
        # A re-logged slot with no recorded attempt this pass (not due, in
        # backoff, another collector's lease) is still quarantined.
        for num in struck_ok - accepted:
            sentinels[num] = USAGE_RELOGIN_REQUIRED

        return {
            num: with_sentinel(entries[num], sentinels.get(num))
            for num in info_by_num
        }

    def _active_login_replaced(
        self,
        entry: UsageEntry,
        account_info: tuple[int, str, str, str, bool, str, str],
    ) -> bool:
        """Whether a quarantined active slot's live login is a usable
        credential of another generation than the struck one.

        Logging in again with Claude Code writes the live store only. The slot
        backup is cswap's own copy and keeps the struck generation, so
        :meth:`_entry_token_dead` keeps holding, and the fetch that would
        bring the backup up to date is the one the quarantine withholds.
        Such a slot is offered to ``UsageStore.reserve`` despite its strike,
        and the fetch that wins the claim saves the new login first
        (:meth:`_save_active_login`).

        False for an incomplete live credential, and for one that is expired
        or carries no finite expiry time, which has nothing to verify with;
        for a degraded read, whose bytes may be a stale copy; and for a strike
        recorded without a fingerprint, which cannot be told apart from the
        live generation.
        """
        _num, _email, _org_name, _org_uuid, is_active, creds, _alias = account_info
        if not is_active or self._active_read_degraded:
            return False
        live = oauth.extract_oauth_data(creds)
        if not (live and live.get("accessToken") and live.get("refreshToken")):
            return False
        expires_at = live.get("expiresAt")
        if not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at):
            return False
        if oauth.is_oauth_token_expired(expires_at):
            return False
        return not entry.token_dead(stored_fp=oauth.credential_fingerprint(creds))

    def _save_active_login(
        self,
        account_info: tuple[int, str, str, str, bool, str, str],
        claim_id: str,
    ) -> bool:
        """Save a quarantined active slot's new live login as its backup and
        lift the quarantine. True once the backup holds that login and the
        strike is cleared under ``claim_id``, the caller's lease on the row.

        The write is :meth:`_resync_rotated_backup`'s: the profile endpoint
        must name this slot's account, and the live store is re-read under
        the locks. Nothing is sent to the token endpoint. The strike is
        cleared here, with the lease kept, so that the fetch that follows
        records as any other: its failure sets the row's backoff, and no
        later pass has a stale strike left to clear.

        On False the caller does not fetch. Either the backup and the strike
        are untouched, or some other writer replaced the backup meanwhile
        (the struck grant is gone, but this login was not the one saved), or
        the lease is no longer this collector's and its outcome would not be
        recorded. The next pass treats the slot by the ordinary rules.
        """
        num, email, _org_name, org_uuid, _active, creds, _alias = account_info
        slot = str(num)
        self._resync_rotated_backup(slot, email, org_uuid, creds)
        backup, unreadable = self._read_account_credentials_ex(slot, email)
        if (
            unreadable
            or not backup
            or oauth.credential_fingerprint(backup)
            != oauth.credential_fingerprint(creds)
        ):
            return False
        cleared = self._usage_store.clear_dead_token(
            [slot], {slot: (email, org_uuid or "")}, claims={slot: claim_id}
        )
        return slot in cleared

    def _slot_token_dead(self, num: str, email: str) -> bool:
        """Is this slot quarantined as refresh-token-dead, right now?

        The same question :meth:`_entry_token_dead` answers for the collectors,
        reachable from a caller that has only a slot number — `cswap import`'s
        auto-heal, which must agree with them: the heal exists to release a
        quarantine the collectors imposed, so a different verdict means the
        remedy the "re-login needed" message names silently does nothing.

        In particular the ACTIVE slot has two stored sources, and a strike may
        be bound to either (see :meth:`_entry_token_dead`). Comparing only the
        backup — as the import used to — leaves an active slot struck on its
        live generation unhealable, and that is the slot most likely to be
        quarantined in the first place.
        """
        # The org uuid is part of the row identity (UsageStore._matches
        # compares it for EQUALITY), so an empty one silently matches nothing:
        # every real account carries a non-empty org, and the lookup would
        # return a blank entry whose token_dead() is always False.
        data = self._get_sequence_data() or {}
        org = (
            (data.get("accounts", {}).get(num) or {})
            .get("organizationUuid", "") or ""
        )
        ident = {num: (email, org)}
        entry = self._usage_store.entries(ident).get(num)
        if entry is None:
            return False
        is_active = num == self.current_account_number()
        # The backup is a stored source on BOTH paths — directly when idle,
        # and as _entry_token_dead's second source when active — and each
        # turns an unreadable one into "dead" by a different route: an empty
        # fingerprint skips token_dead's binding check, and the active path
        # deliberately HOLDS a strike it cannot disprove (right for the
        # collectors, wrong here). Both end in `import_accounts` replacing a
        # healthy slot without --force. We cannot see it, so we cannot
        # condemn it.
        backup, unreadable = self._read_account_credentials_ex(num, email)
        if unreadable:
            return False
        # The stored source, as _build_accounts_info reports it: the LIVE
        # credential for the active slot, the backup otherwise. `.value` is
        # tri-state (`""` genuinely absent, `None` a read ERROR) — collapsing
        # it with `or ""` fed `credential_fingerprint("")` (None) into
        # `token_dead`, which treats a None stored_fp as "binds
        # unconditionally" and condemned a slot whose live credential simply
        # could not be read this instant. Same "we cannot see it, we cannot
        # condemn it" rule as the backup guard above.
        if is_active:
            active_value = self._store._read_active_credentials().value
            if active_value is None:
                return False
            stored = active_value
        else:
            stored = backup
        return self._entry_token_dead(entry, num, email, stored, is_active)

    def _session_login_replaced(
        self,
        entry: UsageEntry,
        account_info: tuple[int, str, str, str, bool, str, str],
    ) -> bool:
        """Whether a quarantined non-active slot has a quiescent session
        profile carrying a complete, non-struck credential newer than its
        backup. Nomination only — the worker that wins the usage lease
        validates and saves it under the lock (:meth:`_save_session_login`).

        The answer is reused for ``_SESSION_LOGIN_RECHECK_S``, whichever way
        it went: the scan asks on every collect pass, and looking costs
        Keychain reads. A long-running process therefore notices a login
        renewed in the profile within that time, and a slot once nominated
        stays nominated without another look until its worker has run.
        """
        num, email, _org_name, org_uuid, is_active, _creds, _alias = account_info
        if is_active:
            return False
        slot = str(num)
        now = time.monotonic()
        checked = self._session_login_checks.get((slot, email))
        if checked is not None and now - checked[0] < _SESSION_LOGIN_RECHECK_S:
            return checked[1]
        waiting = self._session_login_waiting(entry, slot, email, org_uuid or "")
        self._session_login_checks[(slot, email)] = (now, waiting)
        return waiting

    def _session_login_waiting(
        self, entry: UsageEntry, slot: str, email: str, org_uuid: str
    ) -> bool:
        """The look behind :meth:`_session_login_replaced`: reads the session
        profile and the slot's backup."""
        from claude_swap.session import profile_is_quiescent, read_session_identity

        session_dir = self._session_dir(slot, email)
        if not profile_is_quiescent(session_dir):
            return False
        profile = self._session_profile_ahead(slot, email, org_uuid)
        if not profile or not self._has_oauth_token_pair(profile):
            return False
        if read_session_identity(session_dir) is None:
            return False
        return not entry.token_dead(stored_fp=oauth.credential_fingerprint(profile))

    def _save_session_login(
        self,
        account_info: tuple[int, str, str, str, bool, str, str],
        claim_id: str,
        entry: UsageEntry,
    ) -> tuple[int, str, str, str, bool, str, str] | None:
        """Adopt a quarantined non-active slot's renewed session profile under
        its usage lease and lift the quarantine. Returns refreshed
        ``account_info`` once the backup holds the complete non-struck login
        and the strike is cleared under ``claim_id``, else None.
        """
        acc_num, email, org_name, org_uuid, is_active, _creds, alias = account_info
        if is_active:
            return None
        slot = str(acc_num)
        # Whatever this attempt finds, the next scan looks at the profile
        # again instead of reusing the answer that led here.
        self._session_login_checks.pop((slot, email), None)
        try:
            with FileLock(self.lock_file):
                adopted = self._adopt_session_credential_locked(
                    slot, email, org_uuid or "", entry=entry
                )
        except LockError:
            adopted = None
        except (ClaudeSwitchError, OSError) as e:
            self._logger.warning(
                f"Could not adopt account {slot}'s session profile "
                f"credential into its backup: {e}"
            )
            adopted = None
        if not adopted:
            return None
        fresh_backup, unreadable = self._read_account_credentials_ex(slot, email)
        if (
            unreadable
            or not fresh_backup
            or not self._has_oauth_token_pair(fresh_backup)
            or entry.token_dead(stored_fp=oauth.credential_fingerprint(fresh_backup))
        ):
            return None
        cleared = self._usage_store.clear_dead_token(
            [slot], {slot: (email, org_uuid or "")}, claims={slot: claim_id}
        )
        if slot not in cleared:
            return None
        return (acc_num, email, org_name, org_uuid, is_active, fresh_backup, alias)

    def _entry_token_dead(
        self,
        entry: UsageEntry,
        num: str,
        email: str,
        stored: str,
        is_active: bool,
    ) -> bool:
        """Fingerprint-bound dead verdict against EVERY stored source.

        For an idle slot ``info[5]`` is the backup, the only source a strike
        can bind to. The ACTIVE slot has two stored sources — ``info[5]`` is
        the LIVE credential, but ``_fetch_active_usage``'s recovery branch
        legitimately POSTs (and binds the strike to) the slot BACKUP.
        Comparing the strike only against the live bytes mis-heals it on
        every pass whenever the two lineages differ — the strike/heal/re-POST
        loop that keeps a dead backup out of quarantine forever. The strike
        holds while ANY stored source still matches the struck generation.

        Holding needs no read beyond the caller's ``stored``; HEALING always
        re-reads the backup fresh, for idle slots too. ``stored`` may be a
        display-cached backup (``_build_accounts_info`` reads with
        ``cached=True``) and the caller spends a "healed" answer on
        ``clear_dead_token`` — a persisted write that also lifts the backoff.
        With the cache holding generation A while another process rotated
        the slot to B and B was struck, a cached fingerprint "heals" B's
        strike on every pass and each pass POSTs B's dead grant again. A
        stale fingerprint may only ever over-hold; it must never heal. With
        no strike at threshold there is nothing to bind, so nothing is read
        at all (the active slot's backup used to be read on every pass for
        this). ``is_active`` no longer changes the procedure; it stays for
        the callers.
        """
        if not entry.token_dead():
            return False
        if entry.token_dead(stored_fp=oauth.credential_fingerprint(stored)):
            return True
        backup, unreadable = self._read_account_credentials_ex(num, email)
        if unreadable:
            # The source that could still carry the struck generation cannot
            # be seen, so "no stored source matches" is unproven — and the
            # caller's `elif` spends that answer on `clear_dead_token`, which
            # zeroes authDeadStrikes AND struckFingerprint in the PERSISTED
            # store. One momentary lock would un-quarantine a genuinely dead
            # account permanently and resume POSTing its dead grant. Holding
            # the strike costs one pass of "re-login needed" on a row that
            # already took AUTH_DEAD_STRIKES invalid_grants; erasing it costs
            # the quarantine itself.
            return True
        return bool(backup) and entry.token_dead(
            stored_fp=oauth.credential_fingerprint(backup)
        )

    def _plans_after_fetch(
        self,
        records: dict[str, FetchRecord],
        pre: dict[str, UsageEntry],
        info_by_num: dict[str, tuple],
    ) -> dict[str, tuple[float | None, float | None]]:
        """Build successful-fetch cadence updates for atomic outcome commit.

        Failures are paced by the store's backoff and keep their past-due plan
        for when the backoff lifts.
        """
        now = self._usage_store.clock()
        threshold, weekly_threshold, models = self._poll_policy_inputs()
        plans: dict[str, tuple[float | None, float | None]] = {}
        for num, rec in records.items():
            if rec.sentinel is not None or rec.error is not None:
                continue
            before = pre.get(num)
            recent_429 = before is not None and before.recent_429(now)
            plans[num] = poll_policy.plan_after_fetch(
                prev_interval_s=before.poll_interval_s if before else None,
                prev_usage=before.last_good if before else None,
                new_usage=rec.usage,
                is_active=bool(info_by_num[num][4]),
                threshold=threshold,
                weekly_threshold=weekly_threshold,
                models=models,
                recent_429=recent_429,
                now=now,
            )
        return plans

    def _replan_new_active(self, number: str, email: str, org_uuid: str) -> None:
        """Pull the just-activated account's poll plan to the active floor.

        Its stored plan was computed while it was an idle candidate and may
        wait up to CANDIDATE_MAX_INTERVAL_S — too slow for the account whose
        usage is about to move. The deadline anchors on the last measurement
        (an already-old one comes due immediately, a never-measured account
        is left plan-less so nothing blocks its first fetch), and the next
        poll is only ever pulled earlier, never pushed later. Best-effort by
        contract: the switch this rides on has already committed, so a cache
        hiccup here must not surface as a switch failure."""
        try:
            identities = {number: (email, org_uuid or "")}
            now = self._usage_store.clock()
            # No models needed: only fetched_at/next_poll_at is read here.
            entry = self._usage_store.entries(identities).get(number)
            if entry is None or entry.fetched_at is None:
                return
            next_poll = max(now, entry.fetched_at + poll_policy.MIN_INTERVAL_S)
            if entry.next_poll_at is not None and entry.next_poll_at <= next_poll:
                return
            self._usage_store.set_poll_plan(
                {number: (next_poll, poll_policy.MIN_INTERVAL_S)}, identities
            )
        except Exception as e:
            self._logger.warning(
                f"Post-switch poll re-plan failed (switch itself succeeded): {e}"
            )

    def _usage_by_account(self) -> dict[str, dict | str | None]:
        """Map account number → decision-grade usage value for managed accounts."""
        accounts_info = self._build_accounts_info()
        entries = self._collect_usage_entries(accounts_info)
        return {num: entry.decision_value() for num, entry in entries.items()}

    def _warn_inert_models(
        self,
        usage: dict,
        models: tuple[str, ...],
        json_output: bool,
        warnings: list[str],
    ) -> None:
        """One-shot typo guard for --model on the manual strategies.

        A configured name that no account reports gates nothing while looking
        active. Only claimed when every account's usage is readable (an
        unreadable account could be the one carrying the window)."""
        wanted = {m.lower(): m for m in models if m.lower() != "all"}
        if not wanted or not usage:
            return
        if any(not isinstance(v, dict) for v in usage.values()):
            return
        seen = {
            s["name"].lower()
            for v in usage.values()
            for s in (v.get("scoped") or [])
            if isinstance(s, dict) and isinstance(s.get("name"), str)
        }
        missing = [name for low, name in wanted.items() if low not in seen]
        if not missing:
            return
        msg = (
            f"model(s) {', '.join(missing)} match no account's usage windows "
            "(typo?)"
        )
        if json_output:
            warnings.append(msg)
        else:
            warning(msg)

    def _select_best_switchable(
        self,
        current_num: str | None,
        models: tuple[str, ...] = (),
        usage: dict | None = None,
    ) -> tuple[str | None, str]:
        """Decide the ``best`` strategy target relative to the current account.

        Compares the rate-limit headroom of every *other* switchable account
        against the current one and only recommends a switch it can *prove*
        lands on strictly more headroom — never onto an account worse than (or
        merely unverifiable against) where the user already is. When a switch
        can't be proven beneficial, it stays put; bare ``cswap --switch``
        remains the way to force a plain rotation. ``models`` folds the named
        per-model weekly windows into every headroom comparison (see
        ``oauth.account_headroom``). Returns ``(target, note)``:

        - ``(num, "")`` — switch to ``num`` (strictly more headroom than current)
        - ``(None, "current-unavailable")`` — current account's usage is unknown,
          so no comparison is possible → stay
        - ``(None, "no-comparison")`` — no other account has known usage → stay
        - ``(None, "incomplete-comparison")`` — current is best among the
          accounts we can measure, but some candidate's usage is unknown, so we
          can't claim it's the best or that everything is exhausted → stay
        - ``(None, "stay")`` — current account provably has the most headroom
        - ``(None, "exhausted")`` — current is the best and every account is at
          its limit (switching would not help) → stay
        - ``(None, "none")`` — no other switchable account exists

        Ties (including current-vs-other) resolve in favour of staying put.
        Never raises on network failure.
        """
        data = self._get_sequence_data() or {}
        others = [
            str(n) for n in data.get("sequence", [])
            if str(n) != str(current_num)
            and self._account_is_switchable(str(n))
            and not self._disabled_from_data(data, str(n))
        ]
        if not others:
            return None, "none"

        if usage is None:
            usage = self._usage_by_account()
        current_headroom = oauth.account_headroom(usage.get(str(current_num)), models)
        if current_headroom is None:
            # Can't measure where the user is → can't prove any target is
            # better. Stay rather than risk moving onto a worse account.
            return None, "current-unavailable"

        scored = [
            (oauth.account_headroom(usage.get(num), models), num) for num in others
        ]
        known = [(h, num) for h, num in scored if h is not None]
        if not known:
            return None, "no-comparison"

        # max() keeps the first maximal element; `known` preserves rotation
        # order, so ties resolve to the earliest slot.
        best_headroom, best_num = max(known, key=lambda t: t[0])
        if best_headroom > current_headroom:
            return best_num, ""

        # Current is at least as good as every account we can measure. Stay —
        # but only claim "all exhausted" when every candidate's usage is known.
        if any(h is None for h, _ in scored):
            return None, "incomplete-comparison"
        if current_headroom <= 0:
            return None, "exhausted"
        return None, "stay"

    def _duplicate_account_warnings(
        self, accounts_info: list[tuple[int, str, str, str, bool, str, str]]
    ) -> list[str]:
        """Slots that provably authenticate as the same account.

        Impossible by construction, so a collision means one slot's credential
        was overwritten with another's (issue #117's end state) or the same
        account was registered twice. Two offline signals:

        - identical credential fingerprint (same refresh-token lineage or
          identical raw token) across two slots;
        - the same non-empty ``uuid`` + org recorded for two slots (empty
          uuids — add-token placeholders — never match each other).

        Limitation: two *different generations* of the same account (the
        poisoned end state a pre-guard switch could produce) carry different
        fingerprints and untouched sequence.json identities, so they are not
        offline-detectable here — ``_lockstep_usage_warnings`` covers that
        case heuristically. The switch-time guard prevents new occurrences
        whenever the identity oracle answers.
        """
        data = self._get_sequence_data() or {}
        by_fp: dict[str, str] = {}
        by_identity: dict[tuple[str, str], str] = {}
        out: list[str] = []
        for num, email, _org_name, org_uuid, _is_active, creds, _alias in accounts_info:
            snum = str(num)
            fp = oauth.credential_fingerprint(creds) if creds else None
            if fp:
                other = by_fp.get(fp)
                if other:
                    out.append(
                        f"Account-{other} and Account-{snum} hold the same "
                        f"credential ({email}) — one slot's backup was "
                        "overwritten. Sign the missing account in again: "
                        "cswap login N"
                    )
                else:
                    by_fp[fp] = snum
            uuid = (data.get("accounts", {}).get(snum, {}).get("uuid") or "").strip()
            if uuid:
                key = (uuid, org_uuid or "")
                other = by_identity.get(key)
                if other and other != snum:
                    out.append(
                        f"Account-{other} and Account-{snum} both authenticate "
                        f"as {email} — remove or re-login one of them."
                    )
                elif not other:
                    by_identity[key] = snum
        return out

    def _lockstep_usage_warnings(
        self,
        accounts_info: list[tuple[int, str, str, str, bool, str, str]],
        entries: dict[str, UsageEntry],
    ) -> list[str]:
        """Heuristic: slots whose usage moves in perfect lockstep.

        Two different *generations* of the same account (the poisoned end
        state a pre-guard switch could produce — issue #117) carry different
        fingerprints and untouched sequence.json identities, so
        ``_duplicate_account_warnings`` cannot see them. But both tokens
        report the same account's usage: identical 5h *and* 7d percentages
        with reset instants that agree to within
        ``_LOCKSTEP_RESET_TOLERANCE_S`` — the exact signal the issue's
        reporter had to reverse-engineer by hand, automated here from data
        ``list``/watch already fetched.

        Heuristic, not proof: it goes quiet once the older generation dies
        and stops producing comparable usage, and only rows where both
        windows carry a parseable ``resets_at`` are compared (two idle
        accounts at 0% with nothing scheduled are indistinguishable, never
        flagged; API-key slots have sentinel usage and never reach the
        comparison). Known benign false-positive source until PR #119 lands:
        a session profile that drifted to another account makes its slot
        report that account's usage — same lockstep signature, different
        cause.
        """
        rows: list[tuple[str, object, float, object, float]] = []
        out: list[str] = []
        for num, _email, _org_name, _org_uuid, _is_active, _creds, _alias in accounts_info:
            snum = str(num)
            entry = entries.get(snum)
            usage = entry.decision_value() if entry else None
            if not isinstance(usage, dict):
                continue
            h5 = usage.get("five_hour")
            d7 = usage.get("seven_day")
            if not isinstance(h5, dict) or not isinstance(d7, dict):
                continue
            h5_pct, d7_pct = h5.get("pct"), d7.get("pct")
            h5_ts = poll_policy.parse_reset_ts(h5.get("resets_at"))
            d7_ts = poll_policy.parse_reset_ts(d7.get("resets_at"))
            if h5_pct is None or d7_pct is None or h5_ts is None or d7_ts is None:
                continue
            rows.append((snum, h5_pct, h5_ts, d7_pct, d7_ts))
        # A tolerance is not an equality, so there is no key to hash on; the
        # comparison is pairwise over the managed slots, of which there are
        # single digits. The break keeps a slot to a single warning when
        # several earlier slots match it, as the keyed lookup it replaces did.
        for i, (snum, h5_pct, h5_ts, d7_pct, d7_ts) in enumerate(rows):
            for other, o_h5_pct, o_h5_ts, o_d7_pct, o_d7_ts in rows[:i]:
                if (
                    h5_pct == o_h5_pct
                    and d7_pct == o_d7_pct
                    and abs(h5_ts - o_h5_ts) <= _LOCKSTEP_RESET_TOLERANCE_S
                    and abs(d7_ts - o_d7_ts) <= _LOCKSTEP_RESET_TOLERANCE_S
                ):
                    out.append(
                        f"Account-{other} and Account-{snum} report identical "
                        "usage and matching reset times — they may be the "
                        "same account (issue #117). If it persists, sign "
                        "the missing account in again: cswap login N"
                    )
                    break
        return out

    def _availability_by_slot(
        self,
        accounts_info: list[tuple[int, str, str, str, bool, str, str]],
        entries: dict[str, UsageEntry],
    ) -> dict[str, oauth.Availability]:
        """Each slot's ``oauth.Availability``, judged as the usage-aware switch
        strategies judge it: on the decision-grade value
        (``UsageEntry.decision_value``) and the windows ``autoswitch.model``
        names. A sentinel such as "token expired", or a reading too old to act
        on, leaves the account unknown."""
        models = self._poll_policy_inputs()[2]
        now = self._usage_store.clock()
        out: dict[str, oauth.Availability] = {}
        for info in accounts_info:
            value = entries[str(info[0])].decision_value()
            usage = value if isinstance(value, dict) else None
            out[str(info[0])] = oauth.account_availability(usage, now, models)
        return out

    def _build_list_payload(
        self,
        accounts_info: list[tuple[int, str, str, str, bool, str, str]],
        entries: dict[str, UsageEntry],
        plans: dict[str, dict] | None = None,
        usable_first: bool = False,
    ) -> dict:
        """Build the ``--list --json`` payload from gathered account + usage data."""
        active_num: int | None = None
        accounts = []
        seq_data = self._get_sequence_data() or {}
        now = self._usage_store.clock()
        availability = self._availability_by_slot(accounts_info, entries)
        if usable_first:
            accounts_info = _usable_first(accounts_info, availability)
        for num, email, org_name, org_uuid, is_active, creds, alias in accounts_info:
            if is_active:
                active_num = num
            entry = entries[str(num)]
            # JSON carries the decision-grade value: last-good only while it is
            # recent enough to act on (≤ STALE_OK_S), else unavailable. Showing
            # older measurements is a human-display affordance only — scripts
            # keying on usageStatus == "ok" must not act on arbitrarily old data.
            accounts.append(
                account_row(
                    num, email, org_name, org_uuid, is_active,
                    entry.decision_value(),
                    usage_fetched_at=entry.fetched_at,
                    usage_age_s=entry.age_s,
                    last_good_usage=entry.last_good,
                    last_error=entry.last_error,
                    backoff_until=(
                        entry.backoff_until if entry.in_backoff(now) else None
                    ),
                    alias=alias,
                    disabled=self._disabled_from_data(seq_data, str(num)),
                    policy=self._policy_from_data(seq_data, str(num)),
                    login_expires_at=oauth.login_expires_at_iso(creds),
                    subscription_plan=(plans or {}).get(str(num)),
                    usable_at=availability[str(num)].resets_at,
                )
            )
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "activeAccountNumber": active_num,
            "accounts": accounts,
        }
        # Additive fields (absent when clean) — never printed warnings; the
        # JSON contract keeps stdout a single machine-readable object.
        dup_warnings = self._duplicate_account_warnings(accounts_info)
        if dup_warnings:
            payload["duplicateAccountWarnings"] = dup_warnings
        lockstep_warnings = self._lockstep_usage_warnings(accounts_info, entries)
        if lockstep_warnings:
            payload["lockstepUsageWarnings"] = lockstep_warnings
        unclaimed = self._store._list_unclaimed_credentials()
        if unclaimed:
            payload["unclaimedCredentials"] = sorted(unclaimed)
        return payload

    def list_accounts(
        self,
        show_token_status: bool = False,
        json_output: bool = False,
        fetch: set[str] | None = None,
        usable_first: bool = False,
    ) -> dict | None:
        """List all managed accounts.

        In ``json_output`` mode, returns the schema-v1 payload (printing nothing)
        for the CLI to serialize; otherwise prints the human view and returns None.

        ``fetch`` restricts which accounts *may* be fetched this pass (the TUI
        watch view's adaptive set); ``None`` — the CLI default — leaves every
        stale account eligible.

        ``usable_first`` orders the accounts by when they can serve requests
        (``_usable_first``) and heads each account at a limit with when it is
        usable again. Both views judge the decision-grade value, so they agree
        with each other and with the usage-aware switch strategies; the human
        view still prints an older reading, headed "last read ... ago".
        """
        if not self.sequence_file.exists():
            # JSON mode must never prompt — emit an empty list instead of the
            # interactive first-run setup.
            if json_output:
                return {
                    "schemaVersion": SCHEMA_VERSION,
                    "activeAccountNumber": None,
                    "accounts": [],
                }
            print(dimmed("No accounts are managed yet."))
            self._first_run_setup()
            return None

        accounts_info = self._build_accounts_info()
        entries = self._collect_usage_entries(accounts_info, fetch=fetch)
        plans = self._plans_for_pass(accounts_info, fetch)

        if json_output:
            return self._build_list_payload(
                accounts_info, entries, plans, usable_first=usable_first
            )

        availability: dict[str, oauth.Availability] = {}
        if usable_first:
            availability = self._availability_by_slot(accounts_info, entries)
            accounts_info = _usable_first(accounts_info, availability)

        seq_data = self._get_sequence_data() or {}
        tag_mode = load_ui_settings(self.backup_dir).org_tag
        emails = [info[1] for info in accounts_info]
        layout = self._bar_layout(
            indent=5,
            blocks=[
                (entries[str(info[0])], oauth.login_expires_at_epoch(info[5]))
                for info in accounts_info
            ],
        )
        print(bolded("Accounts:"))
        for i, (num, email, org_name, org_uuid, is_active, creds, alias) in enumerate(accounts_info):
            disabled = self._disabled_from_data(seq_data, str(num))
            plan = plans.get(str(num))
            usable_in = _usable_in(availability.get(str(num)), self._usage_store.clock())
            if layout is not None:
                from claude_swap import list_view

                plan_age = None
                if plan and self._usage_store.clock() - plan["fetchedAt"] >= 2 * subscription.PLAN_TTL_S:
                    plan_age = format_age(int(plan["fetchedAt"] * 1000))
                header = list_view.account_header(
                    layout.palette,
                    num,
                    email,
                    alias=alias,
                    tag=self._tag_text(tag_mode, emails, email, org_name, org_uuid),
                    active=is_active,
                    disabled=disabled,
                    plan=plan["plan"] if plan else None,
                    plan_age=plan_age,
                    usable_in=usable_in,
                )
                print(list_view.to_ansi(header))
            else:
                tag = self._tag_suffix(tag_mode, emails, email, org_name, org_uuid)
                label = f"{accent(alias)} ({email})" if alias else email
                markers = ""
                if is_active:
                    markers += f" {bold_accent('(active)')}"
                if disabled:
                    markers += f" {muted('(disabled)')}"
                markers += _plan_marker(plan, self._usage_store.clock())
                if usable_in is not None:
                    markers += f" {muted(f'· usable in {usable_in}')}"
                print(f"  {num}: {label}{tag}{markers}")
            login_expires_at = oauth.login_expires_at_epoch(creds)
            for line in _usage_entry_lines(entries[str(num)], login_expires_at, num, layout):
                print(f"     {line}")

            if show_token_status:
                for line in self._token_status_lines(accounts_info[i]):
                    print(f"     {dimmed('•')} {muted(line)}")
            if i < len(accounts_info) - 1:
                print()

        # Safety copies (unclaimed credentials) are deliberately NOT surfaced
        # here: users can't act on them (recovery is always /login + cswap
        # add), and with no GC a one-time event would nag forever. They stay
        # in the JSON payload and logs for diagnostics.
        dup_warnings = self._duplicate_account_warnings(accounts_info)
        lockstep_warnings = self._lockstep_usage_warnings(accounts_info, entries)
        if dup_warnings or lockstep_warnings:
            print()
            for msg in dup_warnings:
                warning(msg)
            for msg in lockstep_warnings:
                warning(msg)

        # Running instances
        try:
            sessions, ide_instances = get_running_instances()

            if sessions or ide_instances:
                # Group by (label, folder) to avoid repetitive lines
                groups: dict[tuple[str, str], dict[str, int]] = {}
                for session in sessions:
                    label = entrypoint_label(session.entrypoint)
                    cwd = abbreviate_path(session.cwd)
                    key = (label, cwd)
                    counts = groups.setdefault(key, {"sessions": 0, "ide": 0})
                    counts["sessions"] += 1
                for ide in ide_instances:
                    name = ide_short_name(ide.ide_name)
                    for folder in ide.workspace_folders:
                        key = (name, abbreviate_path(folder))
                        counts = groups.setdefault(key, {"sessions": 0, "ide": 0})
                        counts["ide"] += 1

                print()
                print(bolded("Running instances:"))
                if layout is not None:
                    from claude_swap import list_view

                    for line in list_view.instance_lines(
                        groups.items(), layout.palette, layout.columns
                    ):
                        print(list_view.to_ansi(line))
                else:
                    for (label, cwd), counts in groups.items():
                        parts = []
                        s = counts["sessions"]
                        if s:
                            parts.append(f"{s} session{'s' if s > 1 else ''}")
                        if counts["ide"]:
                            parts.append("IDE")
                        print(f"  {dimmed('●')} {muted(label)}   {muted(cwd)}  {dimmed(f'({", ".join(parts)})')}")
        except Exception:
            self._logger.debug("Failed to detect running instances", exc_info=True)

    def _bar_layout(
        self, indent: int, blocks: list[tuple[UsageEntry, float | None]]
    ) -> BarLayout | None:
        """The bar layout for an account view whose rows start ``indent``
        columns in, fitted to the rows of ``blocks`` (each account's entry and
        login expiry). None, for the plain layout, when stdout is not a
        terminal (``list_view``) or when the widest row would not fit the
        window even with the shortest bar. The ticks mark the switch lines
        poll planning uses."""
        from claude_swap import printer

        if not printer.stdout_is_terminal():
            return None
        from claude_swap import list_view

        try:
            threshold, weekly_threshold, _models = self._poll_policy_inputs()
        except Exception:
            self._logger.debug("Failed to read the switch lines", exc_info=True)
            threshold, weekly_threshold = None, None
        labels: list[str] = []
        tails: list[int] = []
        for entry, login_expires_at in blocks:
            block_labels, block_tails = _bar_row_widths(entry, login_expires_at)
            labels.extend(block_labels)
            tails.extend(block_tails)
        layout = list_view.make_layout(indent, threshold, weekly_threshold, labels, tails)
        return layout if layout.fits else None

    def _active_account_usage(
        self,
        account_num: str,
        current_email: str,
        org_uuid: str,
        active: ActiveCredentials | None = None,
    ) -> tuple[UsageEntry, float | None]:
        """Store-backed usage entry (+ login expiry) for just the active account.

        Builds a single-account info row instead of the full accounts list
        (``--status`` touches one slot) and runs it through the shared
        collector, so freshness/backoff/claim gating and the shared
        ``cache/usage.json`` table behave exactly as in ``--list``.

        ``active`` is the read of the live store the caller already made
        while finding the active slot, if it made one.
        """
        if active is None:
            active = self._read_active_credentials()
        creds = active.value or ""
        self._record_active_verdict(active)
        info = (int(account_num), current_email, "", org_uuid or "", True, creds, "")
        entry = self._collect_usage_entries([info])[str(account_num)]
        return entry, oauth.login_expires_at_epoch(creds)

    def _build_status_payload(self) -> dict:
        """Build the ``--status --json`` payload (no active / unmanaged / managed)."""
        # THE LIVE LOGIN — this payload reports who is active.
        identity = self._live_login_identity()
        if identity is None:
            return {"schemaVersion": SCHEMA_VERSION, "active": None}
        current_email = identity[0]

        data = self._get_sequence_data_migrated()
        if not data:
            return {
                "schemaVersion": SCHEMA_VERSION,
                "active": {"email": current_email, "managed": False},
            }

        account_num, live = self._active_slot(data, identity)
        if not account_num:
            return {
                "schemaVersion": SCHEMA_VERSION,
                "active": {"email": current_email, "managed": False},
            }

        # The slot's own record, not the config's: the two name different
        # accounts when the config was relabelled under the live login.
        acct = data["accounts"][account_num]
        email = acct.get("email", "")
        org_name = acct.get("organizationName", "") or ""
        org_uuid = acct.get("organizationUuid", "") or ""
        alias = acct.get("alias", "") or ""
        entry, _login_expires_at = self._active_account_usage(
            account_num, email, org_uuid, live
        )
        # Decision-grade projection, same rule as the --list payload: stale
        # beyond STALE_OK_S reports unavailable, not "ok" with old numbers.
        status, usage = usage_fields(entry.decision_value(), entry.fetched_at)
        active: dict = {
            "number": int(account_num),
            "email": email,
            "organizationName": org_name,
            "organizationUuid": org_uuid,
            "isOrganization": bool(org_uuid),
            "managed": True,
            "usageStatus": status,
            "usage": usage,
        }
        if alias:
            active["alias"] = alias
        if usage is not None:
            active.update(usage_freshness_fields(entry.fetched_at, entry.age_s))
        else:
            active.update(
                last_good_usage_fields(
                    entry.last_good, entry.fetched_at, entry.age_s
                )
            )
            now = self._usage_store.clock()
            active.update(usage_failure_fields(
                status, entry.last_error,
                entry.backoff_until if entry.in_backoff(now) else None,
            ))
        return {
            "schemaVersion": SCHEMA_VERSION,
            "active": active,
            "totalManagedAccounts": len(data.get("accounts", {})),
        }

    def status(self, json_output: bool = False) -> dict | None:
        """Display current account status (or return the schema-v1 payload)."""
        if json_output:
            return self._build_status_payload()

        # THE LIVE LOGIN — this prints who is active, and the identity file
        # names the PIN after a rotation. See `_live_login_identity`.
        identity = self._live_login_identity()
        if identity is None:
            print(f"{bolded('Status:')} {dimmed('No active Claude account')}")
            return None
        current_email, current_org_uuid = identity

        data = self._get_sequence_data_migrated()
        if not data:
            print(f"{bolded('Status:')} {current_email} {dimmed('(not managed)')}")
            return None

        account_num, live = self._active_slot(data, identity)
        if account_num:
            # The slot's own record, not the config's: the two name different
            # accounts when the config was relabelled under the live login.
            acct = data["accounts"][account_num]
            email = acct.get("email", "")
            org_name = acct.get("organizationName", "") or ""
            org_uuid = acct.get("organizationUuid", "") or ""
            emails = [a.get("email", "") for a in data.get("accounts", {}).values()]
            tag = self._tag_suffix(
                load_ui_settings(self.backup_dir).org_tag,
                emails, email, org_name, org_uuid,
            )
            total = len(data.get("accounts", {}))
            print(
                f"{bolded('Status:')} {accent(f'Account-{account_num}')} "
                f"({email}{tag})"
            )
            print(f"  {dimmed(f'Total managed accounts: {total}')}")
            entry, login_expires_at = self._active_account_usage(
                account_num, email, org_uuid, live
            )
            layout = self._bar_layout(indent=2, blocks=[(entry, login_expires_at)])
            for line in _usage_entry_lines(entry, login_expires_at, account_num, layout):
                print(f"  {line}")
        elif self._find_account_slot(data, current_email, current_org_uuid):
            # The config names a managed account, and the login is not its.
            print(
                f"{bolded('Status:')} "
                f"{dimmed('the live login is not a managed account')} "
                f"{muted(f'(.claude.json names {current_email})')}"
            )
        else:
            print(f"{bolded('Status:')} {current_email} {dimmed('(not managed)')}")
        return None

    def _first_run_setup(self) -> None:
        """First-run setup workflow."""
        identity = self._get_current_account()

        if identity is None:
            print(dimmed("No active Claude account found. Please log in first."))
            return
        current_email, _ = identity

        response = input(
            f"No managed accounts found. Add current account "
            f"({current_email}) to managed list? [Y/n] "
        )
        if response.lower() == "n":
            print(dimmed("Setup cancelled. You can run 'cswap --add-account' later."))
            return

        self.add_account()

    def _switch_result_from_op(
        self, op: dict, strategy: str, extra_warnings: list[str] | None = None
    ) -> dict:
        """Build a switch result from a ``_perform_switch`` return value.

        ``switched`` is derived from whether the live identity actually changed
        (``from != to``) — covering recorded/live drift in plain rotation, not just
        ``switch_to`` onto the already-active account.
        """
        from_ref = op["from"]
        to_ref = op["to"]
        switched = from_ref != to_ref
        if switched:
            reason = "switched"
            message = f"Switched to Account-{to_ref['number']} ({to_ref['email']})"
        else:
            reason = "already-active"
            message = f"Already on Account-{to_ref['number']} ({to_ref['email']})"
        return {
            "schemaVersion": SCHEMA_VERSION,
            "switched": switched,
            "from": from_ref,
            "to": to_ref,
            "strategy": strategy,
            "reason": reason,
            "message": message,
            "warnings": (extra_warnings or []) + op["warnings"],
        }

    def _switch_noop(
        self,
        *,
        strategy: str,
        reason: str,
        message: str,
        from_ref: dict | None = None,
        to_ref: dict | None = None,
        warnings: list[str] | None = None,
    ) -> dict:
        """Build a no-op switch result (``switched: false``).

        For a no-op the user neither left nor arrived anywhere — ``from`` and
        ``to`` are both the current account. Callers pass ``to_ref`` (where they
        stayed); ``from_ref`` defaults to it so every ``switched: false`` payload
        reports ``from == to``.
        """
        if from_ref is None:
            from_ref = to_ref
        return {
            "schemaVersion": SCHEMA_VERSION,
            "switched": False,
            "from": from_ref,
            "to": to_ref,
            "strategy": strategy,
            "reason": reason,
            "message": message,
            "warnings": warnings or [],
        }

    def switch(
        self,
        strategy: str | None = None,
        json_output: bool = False,
        models: tuple[str, ...] = (),
        model_source: str | None = None,
    ) -> dict | None:
        """Switch to next account in sequence.

        Args:
            strategy: Usage-aware target selection. ``"best"`` jumps to the
                  switchable account with the most remaining 5h/7d quota instead
                  of advancing the rotation; ``"next-available"`` rotates to the
                  next account, skipping any currently at its 5h/7d limit. ``None``
                  (the default) performs a plain rotation.
            models: Per-model weekly windows folded into every usage
                  comparison of the usage-aware strategies (parsed display
                  names, or the ``all`` sentinel — see
                  ``oauth.relevant_windows``). Empty = 5h/7d only.
            model_source: Where ``models`` came from (``"cli"`` or
                  ``"autoswitch.model"``) — announced up front so a config
                  fallback silently steering the pick is impossible.

        ``"best"`` only switches when it can prove another account has more
        remaining quota; if usage can't be fetched or no candidate is provably
        better, it stays put (run a plain ``cswap --switch`` to rotate anyway).
        ``"next-available"`` rotates and skips accounts at their limit, falling
        back to plain rotation when usage is unavailable. Both apply only to the
        normal path (a live Claude login present); the fresh-machine path (no
        live login, e.g. right after --import) ignores them.
        """
        strategy_label = strategy if strategy in ("best", "next-available") else "rotation"
        warnings: list[str] = []
        if strategy_label == "rotation":
            models = ()  # model limits only steer the usage-aware strategies
        if models and not json_output:
            source = "--model" if model_source == "cli" else model_source
            print(dimmed(
                f"Using configured model limits: {', '.join(models)}"
                + (f" (from {source})" if source else "")
            ))

        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        # THE LIVE LOGIN. This decides which slot is being switched AWAY
        # from; the identity file names the PIN after a rotation, so reading
        # it directly would treat the pinned slot as the outgoing one.
        identity = self._live_login_identity()

        # Ensure org fields are migrated before checking composite key
        self._get_sequence_data_migrated()

        # Fresh-machine path: no live Claude session, but we have managed accounts
        # (e.g. right after cswap --import). Activate the recorded
        # activeAccountNumber, or fall back to the first slot in sequence.
        # With no live state to capture, the target must have valid backups —
        # walk the sequence if the preferred target is broken.
        if identity is None:
            data = self._get_sequence_data() or {}
            sequence = data.get("sequence", [])
            preferred = data.get("activeAccountNumber")
            if not preferred and sequence:
                preferred = sequence[0]
            if not preferred:
                raise ConfigError("No accounts are managed yet")

            target = str(preferred)
            target_disabled = self._disabled_from_data(data, target)
            if target_disabled or not self._account_is_switchable(target):
                if target_disabled:
                    reason = console_reason = "(disabled)"
                else:
                    reason = "(no stored credentials/config)"
                    console_reason = (
                        "(no stored credentials/config, re-add with "
                        f"cswap --add-account --slot {target})"
                    )
                if json_output:
                    warnings.append(f"Skipped Account-{target} {reason}")
                else:
                    print(f"{accent('Skipping')} Account-{target} {console_reason}")
                fallback = next(
                    (str(num) for num in sequence
                     if str(num) != target
                     and not self._disabled_from_data(data, str(num))
                     and self._account_is_switchable(str(num))),
                    None,
                )
                if not fallback:
                    if any(
                        self._account_is_switchable(str(num)) for num in sequence
                    ):
                        raise ConfigError(
                            "No accounts remain in rotation. Re-enable one with: "
                            "cswap enable <num|email>"
                        )
                    raise ConfigError(
                        "No managed accounts have valid stored credentials/config. "
                        "Re-add a slot with: cswap --add-account --slot <number>"
                    )
                target = fallback
            op = self._perform_switch(target, emit_output=not json_output)
            return (
                self._switch_result_from_op(op, strategy_label, warnings)
                if json_output else None
            )

        current_email, current_org_uuid = identity

        # Check if current account is managed
        if not self._account_exists(current_email, current_org_uuid):
            # In JSON mode, don't silently auto-add (a surprising side effect in
            # automation) — report it as a structured no-op instead.
            if json_output:
                ref = account_ref(None, current_email)
                return self._switch_noop(
                    strategy=strategy_label,
                    reason="unmanaged-account",
                    from_ref=ref,
                    to_ref=ref,
                    message="Active account is not managed; run cswap --add-account",
                )
            print(f"{accent('Notice:')} Active account '{current_email}' was not managed.")
            self.add_account()
            data = self._get_sequence_data()
            account_num = data.get("activeAccountNumber")
            print(f"It has been automatically added as Account-{account_num}.")
            print(dimmed("Please run the switch command again to switch to the next account."))
            return None

        data = self._get_sequence_data()
        sequence = data.get("sequence", [])

        active_account = data.get("activeAccountNumber")
        # Where the user actually is right now: the slot whose login is live
        # (_active_slot), falling back to the recorded active slot. Used so
        # usage-aware switching never moves them onto an account worse than
        # their current one. From here on the email is that slot's own, which
        # the config does not name when it was relabelled under the login.
        current_num = self._active_slot(data, identity, cached=False)[0]
        if current_num is None:
            current_num = str(active_account) if active_account is not None else None
        if current_num:
            current_email = (
                data.get("accounts", {}).get(current_num, {}).get("email")
                or current_email
            )

        if len(sequence) < 2:
            if json_output:
                return self._switch_noop(
                    strategy=strategy_label,
                    reason="only-one-account",
                    to_ref=(
                        account_ref(int(current_num), current_email)
                        if current_num else None
                    ),
                    message="Only one account is managed. Add more accounts to switch between.",
                )
            print(dimmed("Only one account is managed. Add more accounts to switch between."))
            return None

        current_ref = (
            account_ref(int(current_num), current_email) if current_num else None
        )

        # Usage-aware "jump to most headroom". Only switches when another
        # account is provably better; otherwise stays put (never moves onto a
        # worse or unverifiable account). Bare `cswap --switch` rotates anyway.
        if strategy == "best":
            best_usage = self._usage_by_account()
            self._warn_inert_models(best_usage, models, json_output, warnings)
            target, note = self._select_best_switchable(
                current_num, models, best_usage
            )
            if target is not None:
                op = self._perform_switch(target, emit_output=not json_output)
                return (
                    self._switch_result_from_op(op, strategy_label, warnings)
                    if json_output else None
                )
            if note == "current-unavailable":
                if json_output:
                    return self._switch_noop(
                        strategy=strategy_label, reason="usage-unavailable",
                        to_ref=current_ref, warnings=warnings,
                        message=(
                            f"Current account usage is unavailable — staying on "
                            f"Account-{current_num}."
                        ),
                    )
                print(dimmed(
                    f"Current account usage is unavailable — staying on "
                    f"Account-{current_num}. Run cswap --switch to rotate."
                ))
                return None
            if note == "no-comparison":
                if json_output:
                    return self._switch_noop(
                        strategy=strategy_label, reason="usage-unavailable",
                        to_ref=current_ref, warnings=warnings,
                        message=(
                            f"No other account has usage data to compare — staying "
                            f"on Account-{current_num}."
                        ),
                    )
                print(dimmed(
                    f"No other account has usage data to compare — staying on "
                    f"Account-{current_num}. Run cswap --switch to rotate."
                ))
                return None
            if note == "incomplete-comparison":
                if json_output:
                    return self._switch_noop(
                        strategy=strategy_label, reason="usage-unavailable",
                        to_ref=current_ref, warnings=warnings,
                        message=(
                            f"No account with known usage has more remaining quota; "
                            f"some usage is unavailable — staying on Account-{current_num}."
                        ),
                    )
                print(dimmed(
                    f"No account with known usage has more remaining quota; some "
                    f"usage is unavailable — staying on Account-{current_num}."
                ))
                return None
            if note == "stay":
                if json_output:
                    return self._switch_noop(
                        strategy=strategy_label, reason="already-best",
                        to_ref=current_ref, warnings=warnings,
                        message=(
                            f"Already on the account with the most remaining quota "
                            f"(Account-{current_num})."
                        ),
                    )
                print(
                    f"{accent('Already on the account with the most remaining quota')} "
                    f"(Account-{current_num})."
                )
                return None
            if note == "exhausted":
                # With model limits in play the binding window may be scoped.
                limits_label = "usage limits" if models else "5h/7d limit"
                if json_output:
                    return self._switch_noop(
                        strategy=strategy_label, reason="candidates-exhausted",
                        to_ref=current_ref, warnings=warnings,
                        message=(
                            f"All accounts are at their {limits_label} — staying on "
                            f"Account-{current_num}."
                        ),
                    )
                warning(
                    f"All accounts are at their {limits_label} — staying on "
                    f"Account-{current_num}."
                )
                return None
            # note == "none": fall through; rotation reports the lack of targets.

        # Find current index and get next, skipping broken candidates.
        # The active slot is never checked here — _perform_switch captures
        # live state into a fresh backup before swapping, so the active
        # slot's stored backup may be stale or absent without blocking us.
        #
        # The rotation starts from the live account (current_num), so it never
        # lands a no-op on the slot you're already on when the live login has
        # drifted from the recorded activeAccountNumber.
        try:
            current_index = sequence.index(int(current_num))
        except (TypeError, ValueError):
            try:
                current_index = sequence.index(active_account)
            except (TypeError, ValueError):
                current_index = 0

        # Only fetch usage when needed; an empty map means the headroom check
        # below is always None (skipped), preserving the non-usage-aware path.
        usage = self._usage_by_account() if strategy == "next-available" else {}
        if strategy == "next-available":
            self._warn_inert_models(usage, models, json_output, warnings)

        next_account: str | None = None
        skipped_exhausted: list[str] = []
        for offset in range(1, len(sequence)):
            candidate = str(sequence[(current_index + offset) % len(sequence)])
            if self._disabled_from_data(data, candidate):
                if json_output:
                    warnings.append(f"Skipped Account-{candidate} (disabled)")
                else:
                    print(f"{accent('Skipping')} Account-{candidate} (disabled)")
                continue
            if not self._account_is_switchable(candidate):
                if json_output:
                    warnings.append(
                        f"Skipped Account-{candidate} (no stored credentials/config)"
                    )
                else:
                    print(
                        f"{accent('Skipping')} Account-{candidate} "
                        f"(no stored credentials/config, re-add with "
                        f"cswap --add-account --slot {candidate})"
                    )
                continue
            if strategy == "next-available":
                headroom = oauth.account_headroom(usage.get(candidate), models)
                if headroom is not None and headroom <= 0:
                    skipped_exhausted.append(candidate)
                    label = "5h/7d"
                    if models:
                        # Name what actually binds ("Fable", "5h/Fable", ...)
                        # so a config-driven skip is never mysterious.
                        at = [
                            name
                            for name, pct, _ in oauth.relevant_windows(
                                usage.get(candidate), models
                            )
                            if pct >= 100.0
                        ]
                        if at:
                            label = "/".join(at)
                    if json_output:
                        warnings.append(
                            f"Skipped Account-{candidate} (at {label} limit)"
                        )
                    else:
                        print(f"{accent('Skipping')} Account-{candidate} (at {label} limit)")
                    continue
            next_account = candidate
            break

        # Every rotation target is at its limit. Switching onto an exhausted
        # account would not help, so stay on the current one instead.
        if next_account is None and skipped_exhausted:
            # With model limits in play the binding window may be a scoped
            # one (the per-skip lines name it), so don't claim "5h/7d".
            limits_label = "usage limits" if models else "5h/7d limit"
            if json_output:
                return self._switch_noop(
                    strategy=strategy_label, reason="candidates-exhausted",
                    to_ref=current_ref, warnings=warnings,
                    message=(
                        f"All other accounts are at their {limits_label} — staying on "
                        f"Account-{current_num}."
                    ),
                )
            warning(
                f"All other accounts are at their {limits_label} — staying on "
                f"Account-{current_num}."
            )
            return None

        if next_account is None:
            if json_output:
                return self._switch_noop(
                    strategy=strategy_label, reason="no-valid-target",
                    to_ref=current_ref, warnings=warnings,
                    message="No other accounts have valid stored credentials/config.",
                )
            print(dimmed(
                "No other accounts have valid stored credentials/config.\n"
                "Re-add a skipped slot with: cswap --add-account --slot <number>"
            ))
            return None

        # A rotation does not pick the slot it starts from, so this guards only
        # a sequence that lists that slot twice — a self-switch would pointlessly
        # rewrite the live credentials (issue #79's hazard, on the strategy path).
        # Provenance-aware: only a no-op when the live credential matches the
        # slot's backup (or the divergence can't be classified — pre-fix
        # behavior, silent); a resolved divergence falls through so
        # _perform_switch can reconcile it.
        provenance: dict | None = None
        if next_account == current_num:
            action, provenance = self._self_switch_action(
                next_account, current_email
            )
            if action != "reconcile":
                if json_output:
                    return self._switch_noop(
                        strategy=strategy_label,
                        reason="already-active",
                        from_ref=current_ref,
                        to_ref=current_ref,
                        warnings=warnings,
                        message=f"Already on Account-{next_account} ({current_email})",
                    )
                print(
                    f"{accent('Already on')} Account-{next_account} ({current_email})"
                )
                return None

        op = self._perform_switch(
            next_account, emit_output=not json_output, provenance=provenance
        )
        return (
            self._switch_result_from_op(op, strategy_label, warnings)
            if json_output else None
        )

    def switch_to(
        self, identifier: str, json_output: bool = False, force: bool = False
    ) -> dict | None:
        """Switch to specific account.

        ``force`` activates the target's stored credentials directly, skipping
        both the already-active no-op guard and the backup-current step —
        the recovery path for a live login gone stale (e.g. after --import).
        """
        if not self.sequence_file.exists():
            raise ConfigError("No accounts are managed yet")

        # Ensure org fields are migrated before resolving accounts
        self._get_sequence_data_migrated()

        # Resolve identifier
        if not identifier.isdigit():
            is_alias = self._find_account_by_alias(identifier) is not None
            if not is_alias and not self._validate_email(identifier):
                raise ValidationError(f"Invalid account identifier: {identifier}")

            # For email identifiers, handle ambiguous matches interactively —
            # except in JSON mode, where we never prompt. There we fall through
            # to _resolve_account_identifier, which raises a ConfigError listing
            # the matching slots (+ org labels) → structured error envelope.
            # Aliases are unique by construction, so they never hit this.
            if not json_output and not is_alias:
                data = self._get_sequence_data()
                matches = [
                    num for num, acc in (data or {}).get("accounts", {}).items()
                    if acc.get("email") == identifier
                ]
                if len(matches) > 1:
                    print(f"Multiple accounts found for '{identifier}':")
                    for num in matches:
                        acc = data["accounts"][num]
                        tag = self._get_display_tag(
                            acc.get("email", ""),
                            acc.get("organizationName", ""),
                            acc.get("organizationUuid", ""),
                        )
                        print(f"  {num}: {identifier} {muted(f'[{tag}]')}")
                    choice = input("Enter account number to switch to: ").strip()
                    if not choice.isdigit() or choice not in matches:
                        print(dimmed("Cancelled"))
                        return None
                    identifier = choice

        target_account = self._resolve_account_identifier(identifier)
        if not target_account:
            raise AccountNotFoundError(
                f"No account found with identifier: {identifier}"
            )

        data = self._get_sequence_data()
        if target_account not in data.get("accounts", {}):
            raise AccountNotFoundError(f"Account-{target_account} does not exist")

        # Short-circuit a no-op before mutating (issue #79). A self-switch
        # would first back up the live credentials into the target slot —
        # destroying a freshly imported backup with a possibly stale login —
        # then read them straight back. It also re-writes credentials, takes
        # the lock, and (on macOS) touches the Keychain for nothing. --force
        # skips this guard on purpose: its job is to rewrite the live login
        # from the stored backup. Provenance-aware (issue #117): the no-op is
        # only taken when the live credential matches the slot's backup or
        # the divergence can't be classified — pre-fix behavior, silent — and
        # a *resolved* divergence falls through so _perform_switch can
        # reconcile it.
        #
        # "Already on" is asked of the login, not of the config's label
        # (_active_slot): a target the config names while another slot's
        # login is live is a real switch, and the classifier keeps that login
        # out of the target's backup.
        provenance: dict | None = None
        if not force and data:
            identity = self._live_login_identity()
            if identity is not None:
                cur_slot = self._active_slot(data, identity, cached=False)[0]
                email = (
                    data.get("accounts", {}).get(target_account, {}).get("email", "")
                )
                if cur_slot == target_account:
                    action, provenance = self._self_switch_action(
                        target_account, email
                    )
                if cur_slot == target_account and action != "reconcile":
                    ref = account_ref(int(target_account), email)
                    if not json_output:
                        print(
                            f"{accent('Already on')} Account-{target_account} ({email})"
                        )
                        print(dimmed(
                            "To rewrite the live login from the stored backup "
                            "(e.g. after --import), run: "
                            f"cswap --switch-to {target_account} --force"
                        ))
                        return None
                    return self._switch_noop(
                        strategy="direct",
                        reason="already-active",
                        from_ref=ref,
                        to_ref=ref,
                        message=f"Already on Account-{target_account} ({email})",
                    )

        op = self._perform_switch(
            target_account,
            emit_output=not json_output,
            force_activate=force,
            provenance=provenance,
        )
        result = self._switch_result_from_op(op, "direct") if json_output else None
        # A forced self-activation really rewrote the live credentials from the
        # stored backup — "already-active" would misdescribe that mutation.
        # A cross-slot force stays "switched": reason reports the outcome, not
        # the skipped-backup mechanism.
        if result is not None and force and not result["switched"]:
            to = result["to"]
            result["reason"] = "activated"
            result["message"] = (
                f"Activated Account-{to['number']} ({to['email']}) from stored backup"
            )
        return result

    def _live_matches_slot_backup(self, slot: str, email: str) -> bool:
        """Whether the live credential is provably the slot's stored lineage.

        Byte or refresh-token-fingerprint equality against the slot's backup.
        Used to make self-switch short-circuits provenance-aware: a no-op is
        only safe when live state matches what the slot holds — when they
        have diverged, the switch should run so ``_perform_switch`` can
        classify the live bytes (re-sync or preserve) instead of silently
        leaving the divergence in place. Unreadable/empty live credentials
        return True (keep the no-op: forcing a switch on missing evidence
        would fail later anyway).
        """
        try:
            live = self._read_credentials()
        except Exception:
            return True
        if not live:
            return True
        backup = self._read_account_credentials(slot, email)
        if not backup:
            return False
        return live == backup or (
            oauth.credential_fingerprint(live)
            == oauth.credential_fingerprint(backup)
        )

    def _self_switch_action(self, slot: str, email: str) -> tuple[str, dict | None]:
        """How to treat a switch that targets the already-active slot.

        Returns ``(action, provenance)``:

        - ``("noop", None)`` — live matches the slot's backup; nothing to do
          (issue #79's short-circuit).
        - ``("reconcile", provenance)`` — live diverged and its owner was
          resolved: run the full switch so ``_perform_switch`` can classify
          (re-sync a legitimate rotation, or preserve foreign bytes and
          restore the slot's stored credential).
        - ``("noop-diverged", None)`` — live diverged but cannot be
          classified (offline / endpoint failure / no profile access). Exact
          pre-fix behavior: an ordinary already-active no-op, silent to the
          user — endpoint trouble must never surface on the self-switch path
          either. Leaving everything untouched is also the safe write:
          activating the stored backup over an unverified live credential
          could replace a freshly rotated token with its consumed ancestor.
        """
        if self._live_matches_slot_backup(slot, email):
            return "noop", None
        provenance = self._prefetch_live_identity()
        if provenance.get("resolved") is None:
            self._logger.info(
                "Live credential diverges from Account-%s's stored backup "
                "and ownership could not be verified; self-switch left "
                "everything untouched (pre-fix no-op).",
                slot,
            )
            return "noop-diverged", None
        return "reconcile", provenance

    def _prefetch_live_identity(self) -> dict:
        """Resolve the live credential's owner BEFORE the locks are taken.

        The switch-time backup copies live credential bytes into the slot named
        by ``~/.claude.json`` — two files with independent writers. When they
        agree (bytes or refresh-token lineage match the slot's stored backup)
        no network is needed. When they diverge, only the API can say whose
        token the live bytes are (the credential blob carries no identity), and
        "no network while locks are held" forces that call to happen here.

        Returns ``{"live": str|None, "resolved": dict|None}``. ``resolved`` is
        only trustworthy while the live bytes haven't moved — the under-lock
        classifier re-checks byte equality before using it.
        """
        result: dict = {"live": None, "resolved": None}
        try:
            live = self._read_credentials()
        except Exception as e:
            self._logger.debug(f"Pre-lock live credential read failed: {e!r}")
            return result
        result["live"] = live
        if not live:
            return result
        # THE LIVE LOGIN: the slot read below is the one whose stored
        # credential should match what is live.
        identity = self._live_login_identity()
        if identity is None:
            return result
        data = self._get_sequence_data() or {}
        slot = self._find_account_slot(data, identity[0], identity[1])
        if slot is None:
            return result
        backup = self._read_account_credentials(slot, identity[0])
        if backup == live or (
            oauth.credential_fingerprint(backup)
            == oauth.credential_fingerprint(live)
        ):
            return result  # provenance already established locally
        access_token = oauth.extract_access_token(live)
        if not access_token:
            return result  # raw API key / garbled JSON — nothing to resolve
        try:
            result["resolved"] = oauth.fetch_oauth_profile(access_token)
        except Exception as e:
            # fetch_oauth_profile swallows its own failures; this belt keeps
            # the invariant structural — the oracle is advisory and must
            # never fail a switch.
            self._logger.debug(f"Profile resolution raised: {e!r}")
        return result

    def _classify_outgoing_credential(
        self,
        current_account: str,
        current_email: str,
        original_creds: str,
        provenance: dict,
        data: dict,
    ) -> tuple[str, str | None]:
        """Decide what the switch-time backup may do with the live credential.

        Returns ``(kind, foreign_slot)``:

        - ``"own-bytes"``      — byte-identical to the slot's stored backup;
          nothing changed, nothing to capture.
        - ``"own-family"``     — same refresh-token lineage (access token
          rotated); back up normally.
        - ``"own-rotated"``    — full rotation, but the profile endpoint
          resolved the live token to this slot's identity, or it gave no
          answer and the account ids the login carries are this slot's
          (:meth:`_verdict_without_lookup`); back up normally (the
          live→backup re-sync that keeps slots alive across Claude Code's
          routine refresh-token rotations). Also a rotated API key
          live in an API-key slot, which has no OAuth lineage to resolve,
          when no other slot stores it.
        - ``"foreign"``        — uuid-positively *another* managed slot's
          (``foreign_slot``), which holds a different lineage: resolved by
          the profile endpoint, or named by the login's own account ids when
          the endpoint gave no answer. Backing it up here would destroy this
          slot's only refresh token (issue #117's poisoning). Preserved in a
          safety copy, never written into any slot: identity proves
          ownership, not generation freshness.
        - ``"foreign-synced"`` — another slot's stored backup already holds
          this exact lineage (for a bare API key, these exact bytes): either
          the identity resolved to that slot, or it could not be resolved
          and the backups were compared instead
          (:meth:`_verdict_without_identity`). Nothing needs preserving,
          nothing may be written.
        - ``"wiped"``          — an OAuth blob whose token fields are all
          empty: Claude Code's ``invalid_grant`` reaction empties
          ``accessToken``/``refreshToken`` in place, keeping the wrapper and
          metadata (observed live on 2.1.181). No token → the identity
          oracle is structurally silent, so this used to fall to
          ``"unresolved"`` and the fail-open backup copied the empty tokens
          over the slot's only surviving refresh token. Never written into
          any slot; nothing worth preserving either.
        - ``"oauth-absent"``   — the live store carries no ``claudeAiOauth``
          section at all while the slot's backup does: an API key in the
          live position, or a credentials item left holding only
          ``mcpOAuth`` after one (issue #383). Structurally the same loss
          as ``"wiped"`` one step earlier — ``extract_oauth_data`` answers
          ``None`` rather than an empty-token dict, so the ``"wiped"``
          check misses it and the fail-open backup destroys the slot's
          refresh token. Never written into any slot.
        - ``"api-key-mismatch"`` — the outgoing slot is an API-key slot, the
          live bytes are not a key, and the verdict would have copied them
          into it (``"own-family"``, ``"own-rotated"``, ``"unresolved"``).
          Claude Code keeps MCP sign-ins in the OAuth credentials item while
          a key is active, and a login can survive the best-effort clear, so
          the live read is then that item rather than the key. Never written
          into the slot — bytes that are not a key cannot be a rotated key —
          and a login among them is preserved in a safety copy. Verdicts
          that already leave the slot untouched (``"foreign"``,
          ``"alien"``, …) stand, safety copy included.
        - ``"alien"``          — a *structurally complete* identity (uuid +
          email + organization) that matches no managed slot (unmanaged
          login, recycled email wearing a managed address, or an email+org
          match without uuid confirmation). Also, when the endpoint gave no
          answer, a login whose own account ids rule this slot out and name
          no other. Preserved in a safety copy.
        - ``"known-foreign"``  — the switch-time oracle failed, but a
          collect-pass probe in this process already condemned this exact
          lineage (a cached definitive verdict, revalidated against the
          slot's current identity). Routed like ``"alien"``: preserved,
          never written — a transient probe failure must not let the
          fail-open backup poison the slot with bytes we have already
          proven foreign (this switch may BE the repair that verdict
          triggered).
        - ``"unresolved"``     — mismatch and identity could not be
          established (offline, endpoint failure, malformed response, no
          access token in the blob, bytes moved since the pre-lock read) —
          or was only *partially* established: a response missing email or
          organization matching nothing is indistinguishable from schema
          drift. Routed like ``"foreign"``/``"alien"``: preserved in a
          safety stash, never written into any slot. Not fail-open
          (a wrong active slot can resolve to slot 1 while the live bytes
          are slot 6's, and an unverified backup here would write
          slot 6's refresh token into slot 1's backup):
          the identity oracle is advisory only in the sense that its
          failure never widens what gets written, only narrows it.
          Returned only when no other slot's stored backup holds the
          lineage either, and the login carries no account ids that
          say otherwise.
        """
        kind, foreign_slot = self._attribute_live_credential(
            current_account, current_email, original_creds, provenance, data,
        )
        if (
            kind in ("own-family", "own-rotated", "unresolved")
            and data.get("accounts", {}).get(current_account, {}).get("kind")
            == "api_key"
        ):
            if not looks_like_api_key(original_creds):
                return ("api-key-mismatch", None)
            if kind == "unresolved":
                # A key has no lineage for the oracle to verify, so the
                # roster's record of the slot attributes it, unless another
                # slot stores these bytes or cannot be read to say it does not.
                for num, acct in data.get("accounts", {}).items():
                    if num == current_account:
                        continue
                    other, unreadable = self._read_account_credentials_ex(
                        num, acct.get("email", "")
                    )
                    if unreadable:
                        return ("unresolved", None)
                    if other == original_creds:
                        return ("foreign-synced", num)
                return ("own-rotated", None)
        return (kind, foreign_slot)

    def _attribute_live_credential(
        self,
        current_account: str,
        current_email: str,
        original_creds: str,
        provenance: dict,
        data: dict,
    ) -> tuple[str, str | None]:
        """The ownership half of :meth:`_classify_outgoing_credential`: whose
        bytes the live credential holds, before the outgoing slot's kind has
        its say."""
        backup = self._read_account_credentials(current_account, current_email)
        if backup and backup == original_creds:
            return ("own-bytes", None)
        if backup and (
            oauth.credential_fingerprint(backup)
            == oauth.credential_fingerprint(original_creds)
        ):
            return ("own-family", None)
        live_oauth = oauth.extract_oauth_data(original_creds)
        if live_oauth is not None and not (
            live_oauth.get("accessToken") or live_oauth.get("refreshToken")
        ):
            return ("wiped", None)
        if live_oauth is None and backup and oauth.extract_oauth_data(backup):
            # Only the asymmetry — nothing to preserve on the live side, a
            # refresh token to lose on the slot's — is the
            # destruction case.
            return ("oauth-absent", None)
        resolved = provenance.get("resolved")
        if resolved is None or provenance.get("live") != original_creds:
            return self._verdict_without_lookup(
                current_account, current_email, original_creds, data,
                live_oauth=live_oauth, backup=backup,
            )
        r_email = resolved.get("email") or ""
        r_org = resolved.get("organizationUuid") or ""
        r_uuid = (resolved.get("uuid") or "").strip()
        # Outgoing-slot uuid match first: robust to partial responses (a
        # drifted schema may drop email/organization) and to an account
        # whose email changed. Organization must agree only when both sides
        # record one — the codebase's usual leniency for org matching.
        own = data.get("accounts", {}).get(current_account, {})
        own_uuid = (own.get("uuid") or "").strip()
        own_org = own.get("organizationUuid", "") or ""
        if r_uuid and own_uuid and r_uuid == own_uuid and (
            not r_org or not own_org or r_org == own_org
        ):
            return ("own-rotated", None)
        slot = self._find_account_slot(data, r_email, r_org) if r_email else None
        if slot is not None and r_uuid:
            # When both sides carry a uuid it must agree: an email+org match
            # with a conflicting uuid is a *different* account wearing a
            # recycled email (e.g. deleted/recreated claude.ai account), and
            # treating it as the slot would poison the slot's backup.
            stored_uuid = (
                data.get("accounts", {}).get(slot, {}).get("uuid") or ""
            ).strip()
            if stored_uuid and stored_uuid != r_uuid:
                slot = None
        if slot is None and r_uuid:
            # Fall back to the account uuid (org-scoped) in case the slot's
            # stored email is stale or synthesized (add-token placeholder).
            for num, acct in data.get("accounts", {}).items():
                if (
                    acct.get("uuid")
                    and acct.get("uuid") == r_uuid
                    and (acct.get("organizationUuid", "") or "") == r_org
                ):
                    slot = num
                    break
        if slot == current_account:
            return ("own-rotated", None)
        if slot is None:
            # A positive "alien" needs a structurally complete identity —
            # email plus organization — matching nothing. A partial one is
            # indistinguishable from schema drift and must fail open like
            # any other oracle degradation, not preserve-and-skip.
            if r_email and resolved.get("organizationUuid") is not None:
                return ("alien", None)
            return self._verdict_without_identity(
                current_account, original_creds, data
            )
        # A cross-slot attribution must be uuid-positive: an email+org match
        # against a slot with no recorded uuid (add-token placeholder) is not
        # evidence enough to name that slot in user output — treat as alien.
        stored_uuid = (
            data.get("accounts", {}).get(slot, {}).get("uuid") or ""
        ).strip()
        if not r_uuid or stored_uuid != r_uuid:
            return ("alien", None)
        return self._foreign_verdict(slot, original_creds, data)

    def _foreign_verdict(
        self, slot: str, original_creds: str, data: dict
    ) -> tuple[str, str | None]:
        """``"foreign-synced"`` when ``slot``, the owner of the live
        credential, already stores this lineage in its backup, else
        ``"foreign"``."""
        email = data.get("accounts", {}).get(slot, {}).get("email", "")
        backup = self._read_account_credentials(slot, email)
        if backup and (
            backup == original_creds
            or oauth.credential_fingerprint(backup)
            == oauth.credential_fingerprint(original_creds)
        ):
            return ("foreign-synced", slot)
        return ("foreign", slot)

    def _live_is_own_newer_generation(
        self,
        current_account: str,
        live_oauth: dict | None,
        backup: str,
        data: dict,
    ) -> bool:
        """Stamp-only rescue for an oracle-unresolved live credential.

        True when the live bytes and this slot's own stored backup carry
        ``refreshTokenExpiresAt`` within ``_LINEAGE_STAMP_JITTER_MS`` of each
        other (same lineage — refresh never moves that stamp, so this is
        proof of ancestry, not of order) AND the live credential's access
        token ``expiresAt`` is later than the backup's (the newer
        generation, the way the codebase already orders generations), and no
        OTHER slot's backup stamp sits within that same jitter of the live
        value. Guards against this: a 401 on the ownership probe
        (body never read) leaves the profile oracle silent on a genuine
        same-lineage rotation, so the fail-narrow "unresolved" path would stash
        the slot's own next generation as unadoptable while the backup keeps
        the generation the rotation has already consumed: invalid_grant on
        the next refresh. Works from the bytes alone; no probe body is read
        here.
        """
        if not backup or not live_oauth:
            return False
        own_oauth = oauth.extract_oauth_data(backup) or {}
        try:
            live_at = float(live_oauth.get("refreshTokenExpiresAt") or 0)
            own_at = float(own_oauth.get("refreshTokenExpiresAt") or 0)
        except (TypeError, ValueError):
            return False
        if not live_at or not own_at:
            return False
        if abs(live_at - own_at) > _LINEAGE_STAMP_JITTER_MS:
            return False
        live_exp = live_oauth.get("expiresAt") or 0
        own_exp = own_oauth.get("expiresAt") or 0
        if not (live_exp > own_exp):
            return False
        for num, acct in data.get("accounts", {}).items():
            if num == current_account:
                continue
            other_backup, unreadable = self._read_account_credentials_ex(
                num, acct.get("email", "")
            )
            if unreadable:
                # Cannot verify a peer's backup does not also share this
                # stamp — fail closed, the same rule
                # `_refuse_if_peer_shares_grant`/`_check_attribution` apply
                # to an unreadable peer: "cannot verify" refuses like a
                # collision, never "empty" like an absent slot.
                return False
            if not other_backup:
                continue
            other_oauth = oauth.extract_oauth_data(other_backup) or {}
            try:
                other_at = float(other_oauth.get("refreshTokenExpiresAt") or 0)
            except (TypeError, ValueError):
                continue
            if other_at and abs(live_at - other_at) <= _LINEAGE_STAMP_JITTER_MS:
                return False
        return True

    def _verdict_without_lookup(
        self,
        current_account: str,
        current_email: str,
        original_creds: str,
        data: dict,
        *,
        live_oauth: dict | None,
        backup: str,
    ) -> tuple[str, str | None]:
        """The verdict when the identity lookup gave no answer for these
        bytes: it failed, or the live store changed after it ran.

        The account ids the login itself carries
        (``oauth.login_account_ids``, less the pinned account's stamp under
        a pin) are asked first. They are stored with
        the tokens, so they still answer once the access token has expired,
        which is when the lookup cannot (a 401, as reported in #565):

        - another slot's ids: ``"foreign"`` or ``"foreign-synced"``, as when
          the lookup names that slot;
        - this slot's ids: ``"own-rotated"``;
        - ids that rule this slot out and name no other, while no slot
          stores the login: ``"alien"``.

        A lineage that a collect pass in this process already found not to
        be this slot's stays ``"known-foreign"``, unless the ids name its
        owner. Then a login the ids do not rule this slot out for, that
        :meth:`_live_is_own_newer_generation` shows to be this slot's newer
        generation, is ``"own-rotated"``. A login without ids, or one whose
        ids settle nothing because this slot records no uuid, gets
        :meth:`_verdict_without_identity`.
        """
        ids = self._login_ids_without_pin_stamp(original_creds)
        owner = self._slot_for_login_ids(data, *ids) if ids else None
        if owner is not None and owner != current_account:
            return self._foreign_verdict(owner, original_creds, data)
        if self._probe_verdicts.get(
            self._lineage_key(
                current_account, current_email,
                oauth.credential_fingerprint(original_creds) or "",
            )
        ) is False:
            return ("known-foreign", None)
        if owner is not None:
            return ("own-rotated", None)
        own = data.get("accounts", {}).get(current_account, {})
        # The stamp rescue reads bytes only, so it never overrides a
        # definite answer: ids that rule this slot out stay "alien" below.
        if (
            not ids or self._login_ids_fit_slot(own, *ids) is not False
        ) and self._live_is_own_newer_generation(
            current_account, live_oauth, backup, data
        ):
            return ("own-rotated", None)
        kind, slot = self._verdict_without_identity(
            current_account, original_creds, data
        )
        if (
            kind == "unresolved"
            and ids
            and self._login_ids_fit_slot(own, *ids) is False
        ):
            return ("alien", None)
        return (kind, slot)

    def _verdict_without_identity(
        self, current_account: str, original_creds: str, data: dict
    ) -> tuple[str, str | None]:
        """The verdict when the live credential's owner could not be
        resolved: ``"foreign-synced"`` when another slot's stored backup
        already holds it, else ``"unresolved"``.

        ``~/.claude.json`` can name one slot while the live store holds
        another's login. At startup Claude Code (read in 2.1.322 and
        2.1.332) can rewrite ``oauthAccount`` from the token that process
        holds, so a host signed in to a different account relabels the
        shared config. The identity lookup has no answer once the live
        access token has expired (a 401, as reported in #565), which is the
        usual state after the command line sat idle. Backing the login up
        into the labelled slot would then replace that slot's own login with
        a second copy of one another slot already stores.

        Reached only after the outgoing slot's own backup was compared and
        differs, so a match here is on another slot alone. Compared by bytes
        or by refresh-token lineage, read fresh inside the switch's locks.
        A match says where the login is already stored, not whose it is, so
        it is consulted only when the lookup gave no answer. A backup that
        is absent or cannot be read is no match.
        """
        fingerprint = oauth.credential_fingerprint(original_creds)
        for num, account in data.get("accounts", {}).items():
            if num == current_account:
                continue
            backup = self._read_account_credentials(
                num, account.get("email", "")
            )
            if backup and (
                backup == original_creds
                or oauth.credential_fingerprint(backup) == fingerprint
            ):
                return ("foreign-synced", num)
        return ("unresolved", None)

    def _stash_live_credential(
        self,
        original_creds: str,
        reason: str,
        current_account: str,
        resolved: dict | None,
        consumed_fp: str | None = None,
    ) -> str:
        """Preserve an unowned live credential before it is overwritten.

        Raises on failure — a successful stash is the license to overwrite the
        live store (the bytes may be the only live copy of some account's
        refresh token). The logged evidence doubles as the instrumentation for
        identifying what wrote the credential (#117's writer is unidentified).

        ``consumed_fp``, when given, is the fingerprint of the SLOT'S OWN
        stored backup at stash time — the generation this stash supersedes.
        It lets `_adopt_stashed_successor` install the stash back into that
        slot once its own backup grant is next consumed, the way an ordinary
        `own-rotated` resync would have.

        No call site passes it today, including the "unresolved" arm: a CAS
        match on `configSlot`+`consumedFp` only proves the slot has not moved
        since the stash, never that the bytes belong to it, and `unresolved`
        means ownership was never verified in the first place. Passing it
        there made an unresolved stash adoptable by construction the instant
        it was written — the exact incident this stash exists to prevent,
        one step later. An unresolved stash must never be made adoptable; it
        is left stranded until a manual `cswap add` confirms it. A future
        caller must independently re-verify ownership at ADOPTION time
        (inside `_adopt_stashed_successor`, under the slot's lock, against a
        fresh oracle call or a fresh CAS against the ACTIVE store) before
        this parameter is used for anything.
        """
        creds_mtime: str | None = None
        try:
            mtime = get_credentials_path().stat().st_mtime
            from datetime import datetime, timezone

            creds_mtime = datetime.fromtimestamp(
                mtime, tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        except OSError:
            pass  # Keychain backend or file absent
        live_oauth_account: dict | None = None
        try:
            config = self._read_json(self._get_claude_config_path())
            if isinstance(config, dict):
                live_oauth_account = config.get("oauthAccount")
        except Exception:
            pass
        entry_id = self._store._write_unclaimed_credential(
            original_creds,
            {
                "reason": reason,
                "configSlot": current_account,
                "consumedFp": consumed_fp,
                "fingerprint": oauth.credential_fingerprint(original_creds),
                "liveOauthAccount": live_oauth_account,
                "resolvedIdentity": resolved,
                "credentialsMtime": creds_mtime,
            },
        )
        self._logger.warning(
            "Live credential does not belong to Account-%s (%s): stashed as %s "
            "(credentials mtime %s). Something outside cswap rewrote the live "
            "login after the last switch.",
            current_account,
            reason,
            entry_id,
            creds_mtime or "unknown",
        )
        return entry_id

    def _rescue_foreign_successor(
        self, foreign_slot: str, data: dict, original_creds: str
    ) -> bool:
        """Advance the owning slot's backup when the displaced live credential
        is its newer generation. Returns whether the backup was written.

        The ``"foreign"`` verdict is uuid-positive ownership by
        ``foreign_slot``, and that slot's stored lineage differs (otherwise it
        would be ``"foreign-synced"``). Ownership alone never licenses a
        write — the live bytes could be an older generation, or another
        machine's (#117). The generation ordering used elsewhere
        (``expiresAt`` moves forward on every refresh and every login)
        supplies the missing half: when the live access token was issued
        after the stored one, the stored refresh token is the consumed
        predecessor, and keeping it strands the slot (``invalid_grant`` on its
        next refresh) while its only valid successor sits in the safety copy.
        That is the shape a rotation under a stale ``~/.claude.json`` label
        produces (#489): Claude Code rotated the slot's token while the config
        named another slot, so no collect pass could attribute it.

        Strictly newer and a full token pair only; equal, older, unreadable or
        partial leaves the backup as it was, and so does a stored login with
        no expiry to compare (a setup token). The caller has already written
        the safety copy, so this never removes the only copy of anything.
        Called inside the switch's locks. Store and lock faults return
        False; a refusal from the write propagates.
        """
        try:
            live = oauth.extract_oauth_data(original_creds) or {}
            if not (live.get("accessToken") and live.get("refreshToken")):
                return False
            email = data.get("accounts", {}).get(foreign_slot, {}).get("email", "")
            backup, unreadable = self._read_account_credentials_ex(
                foreign_slot, email
            )
            if unreadable:
                return False
            stored = oauth.extract_oauth_data(backup) or {}
            stored_exp = stored.get("expiresAt")
            if (stored.get("accessToken") or stored.get("refreshToken")) and (
                isinstance(stored_exp, bool)
                or not isinstance(stored_exp, (int, float))
            ):
                # A stored login with no expiry to compare against (a setup
                # token carries none) cannot be shown to be the older
                # generation, so it stays. A backup holding no login at all
                # has nothing to lose and is still advanced below.
                return False
            if not all(
                isinstance(e, (int, float)) and not isinstance(e, bool)
                and abs(e) <= sys.float_info.max
                for e in (live.get("expiresAt") or 0, stored_exp or 0)
            ):
                # An expiry float() cannot read (text, a list, a bool, a
                # number past float range) is no ordering to write on.
                return False
            if float(live.get("expiresAt") or 0) <= float(stored_exp or 0):
                return False
            # attributed=True: the "foreign" verdict is uuid-positive: the
            # lookup named `foreign_slot`, or the login's own account ids did
            # (`_verdict_without_lookup`). The newer-generation check above
            # is the ordering half.
            self._write_account_credentials(
                foreign_slot, email, original_creds, attributed=True
            )
            self._logger.info(
                "Resynced account %s's backup to its newer live credential "
                "(found under another account's config label; the safety "
                "copy is kept).",
                foreign_slot,
            )
            return True
        except (OSError, LockError):
            self._logger.warning(
                "Could not advance account %s's backup to its newer live "
                "credential; the safety copy keeps it.",
                foreign_slot, exc_info=True,
            )
            return False

    def _read_target_credentials(self, account_num: str, email: str) -> str:
        """The switch target's stored credential, or a SwitchError naming why.

        One helper because `_perform_switch` reads the target twice — the
        direct-activation branch (fresh machine, post-import, --force) and
        the normal branch (every ordinary switch on a working install) — and
        only the first carried the unreadable check. The normal branch sent
        every ordinary `cswap switch` to "Re-add with: cswap --add-account",
        which burns the stored grant of a slot whose backup is merely behind
        a locked Keychain. `session.py`'s `_bootstrap` carried a third copy.
        """
        creds, unreadable = self._read_account_credentials_ex(
            account_num, email
        )
        if creds:
            return creds
        if unreadable:
            # The backup may exist but the Keychain cannot be read right now
            # (locked / non-GUI session) — a re-add would needlessly burn the
            # stored grant.
            raise SwitchError(
                f"Account-{account_num}'s backup is in the macOS Keychain "
                f"but it is unreadable right now (locked or no GUI "
                f"session). Retry from a GUI terminal; do not re-add."
            )
        raise SwitchError(
            f"Account-{account_num} has no stored credentials. "
            f"Re-add with: cswap --add-account --slot {account_num}"
        )

    def _refuse_session_shell(self) -> None:
        """Refuse live-store mutation from inside a ``cswap run`` shell.

        A ``CLAUDE_CONFIG_DIR`` pointing inside a session profile means this
        shell IS a session — its "live store" is the profile, not the
        default login; a switch/add here would splice the default sequence
        against the wrong live store (mirrors SessionManager's own guard).
        Called by every entry point that mutates the live store or the
        roster. There is no single chokepoint to hang this on: the one it
        used to claim was `_perform_switch`, which covers the switch family
        only, so `remove_account`, `swap_accounts`, `move_account`, `purge`
        and the alias setters all ran happily inside a session shell —
        `remove_account` deleting the session profile of the very shell it
        was running in. Nine call sites is the honest cost of that.
        """
        cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
        if not cfg_dir:
            return
        try:
            Path(cfg_dir).resolve().relative_to(
                (self.backup_dir / "sessions").resolve()
            )
        except ValueError:
            return
        raise SwitchError(
            "This shell is inside a cswap run session profile "
            "(CLAUDE_CONFIG_DIR points at it). Mutating accounts here would "
            "operate on the wrong live store — unset CLAUDE_CONFIG_DIR "
            "or run from a normal shell."
        )

    def _perform_switch(
        self,
        target_account: str,
        emit_output: bool = True,
        force_activate: bool = False,
        provenance: dict | None = None,
    ) -> dict:
        """Switch, then re-ask the org-policy question. See the body below.

        THE REFRESH IS NETWORK I/O AND THE BODY HOLDS THREE LOCKS -- two of
        them Claude Code's own, which it blocks on during a credential
        refresh -- so it cannot live inside. It cannot live at the end of the
        body either: that body has TWO exits, and the direct-activation branch
        (`force_activate`, a fresh machine, post-import, an unmanaged live
        login) returns from inside the lock scope. A tail call reaches the
        ordinary rotation only. A test that drives a roster-matching live
        login takes that exit, so it cannot see the difference.

        Deliberately NOT `try`/`finally`: a switch that raised has rolled back,
        and refreshing then writes a policy answer for an account the machine
        is no longer on.
        """
        result = self._perform_switch_locked(
            target_account,
            emit_output=emit_output,
            force_activate=force_activate,
            provenance=provenance,
        )
        self._refresh_policy_cache()
        return result

    def _perform_switch_locked(
        self,
        target_account: str,
        emit_output: bool = True,
        force_activate: bool = False,
        provenance: dict | None = None,
    ) -> dict:
        """Perform the actual account switch with transaction support.

        Returns ``{"from": ref|None, "to": ref, "warnings": [...]}``, capturing the
        left/landed identities under the lock so callers don't reconstruct ``from``
        after the mutation. When ``emit_output`` is False (JSON mode) all human
        output is suppressed — the live-session warning, the "Switched"/"Activated"
        lines, the nested list_accounts() summary and the followup — and the
        live-session warning rides back in ``warnings`` instead.

        ``force_activate`` routes through the direct activation path even when a
        managed live login exists: the stored backup is written over the live
        credentials without backing the live ones up first (post-import recovery
        when the live login is stale).

        The post-switch display runs after the lock releases so that persist
        callbacks inside list_accounts() can re-acquire it.
        """
        from claude_swap.session import scan_live_sessions

        self._refuse_session_shell()
        warnings_out: list[str] = []
        # Session-mode drift. Switching the default login to an account that
        # also has a live session profile puts the same refresh token in two
        # config dirs — if the server rotates it, one copy goes stale — which
        # is a warning. But once the profile has already rotated past the
        # backup, the backup is a consumed generation and activating it is
        # certain to fail: refuse. With nothing running against the profile
        # the fix is simpler still — adopt its credential into the backup
        # first, and the switch activates the live generation. An adoption
        # that cannot be decided while the profile is ahead refuses likewise:
        # the backup is a consumed generation either way.
        pre_data = self._get_sequence_data() or {}
        pre_account = pre_data.get("accounts", {}).get(target_account, {})
        pre_email = pre_account.get("email", "")
        if pre_email:
            pre_org = pre_account.get("organizationUuid", "") or ""
            sessions, unreadable = scan_live_sessions(
                self._session_dir(target_account, pre_email)
            )
            pids = [s.pid for s in sessions]
            if pids or unreadable:
                if self._session_profile_ahead(target_account, pre_email, pre_org):
                    who = (
                        "a live session-mode Claude instance "
                        f"(PID {', '.join(map(str, pids))})"
                        if pids
                        else f"{unreadable} session record(s) that could not be read"
                    )
                    raise SwitchError(
                        f"Account-{target_account} ({pre_email}) has {who}, and "
                        "its session profile's credential has rotated past the "
                        "stored backup: the backup is a consumed generation, and "
                        "activating it would fail with invalid_grant on its first "
                        "refresh. Exit the session (its credential is adopted into "
                        "the backup once nothing runs against it), or switch to "
                        "another account."
                    )
                if pids:
                    msg = (
                        f"Account-{target_account} ({pre_email}) has a live "
                        "session-mode Claude instance "
                        f"(PID {', '.join(map(str, pids))}). Running the same "
                        "account as both the default login and a session can make "
                        "one copy's token go stale if the server rotates it. If the "
                        "session later fails to authenticate, exit it and re-run "
                        f"'cswap run {target_account}'."
                    )
                    if emit_output:
                        warning(msg)
                    else:
                        warnings_out.append(msg)
            else:
                adopted = self._adopt_session_credential(
                    target_account, pre_email, pre_org
                )
                if adopted is None and self._session_profile_ahead(
                    target_account, pre_email, pre_org
                ):
                    # Undecidable with the profile provably ahead: the
                    # identity check inside the adoption refused the write
                    # (or a claude started against the profile since the
                    # scan above). Either way the backup is a consumed
                    # generation, and proceeding would activate it silently
                    # -- the very landmine adoption exists to defuse.
                    raise SwitchError(
                        f"Account-{target_account} ({pre_email}) has a session "
                        "profile whose credential has rotated past the stored "
                        "backup, and it could not be adopted into the backup: "
                        "the profile's identity file (.claude.json) could not "
                        "be read, or a Claude instance started against it just "
                        "now. The backup is a consumed generation, and "
                        "activating it would fail with invalid_grant on its "
                        "first refresh. Re-login inside the profile "
                        f"('cswap run {target_account}', then /login) so its "
                        "identity is rewritten, or switch to another account."
                    )

        # Pre-lock identity resolution (may hit the network — must happen
        # before the locks). Callers that already resolved (self-switch
        # reconciliation) pass it in; force activation never backs up the
        # live credential so it skips the lookup.
        if provenance is None:
            provenance = (
                {"live": None, "resolved": None}
                if force_activate
                else self._prefetch_live_identity()
            )

        # Beyond cswap's own lock, hold Claude Code's advisory locks for the
        # whole mutation (including rollback paths): its token refresh runs
        # under ~/.claude.lock and re-reads credentials there — holding it
        # means a mid-refresh Claude Code either finishes before our swap
        # (backup captures the rotated token) or re-checks after it and aborts.
        # ~/.claude.json.lock likewise keeps the oauthAccount splice from
        # interleaving with Claude Code's own config writes. Everything under
        # here is local I/O — no network while locks are held.
        with FileLock(self.lock_file), claude_credentials_lock(), claude_config_lock():
            data = self._get_sequence_data()
            active_account = data.get("activeAccountNumber")
            current_account = str(active_account) if active_account is not None else None
            target_email = data["accounts"][target_account]["email"]
            to_ref = account_ref(int(target_account), target_email)
            # The outgoing credential lives in `.credentials.json`, which
            # the pin never touches, so it belongs to the roster's active
            # account — not to whoever the identity file names.
            #
            # Memo-only, per the no-network rule above: the prefetch resolved
            # this outside the locks, and `force_activate` skips that prefetch.
            current_identity = self._live_login_identity(ask_server=False)
            if current_identity is not None:
                current_email, current_org_uuid = current_identity
                candidate_slot = self._find_account_slot(
                    data, current_email, current_org_uuid
                )
                # AN IDENTITY FILE CLAIM IS NOT A VERIFICATION. Trusted
                # alone here, it can force a re-login by wiping a credential:
                # the config's oauthAccount can name slot 1
                # while the roster's real active slot (6) still holds the
                # live credential, and this override would take slot 1's word for
                # it uncontested. Only trust the override when either the
                # pre-lock oracle actually resolved the live bytes' owner
                # (`provenance["resolved"]`), or the candidate slot's own
                # stored backup already matches the live bytes (byte or
                # refresh-token lineage) — an unmanaged/unresolved candidate
                # is left as `None` unchanged, which already routes to the
                # direct-activation path's own stash.
                if candidate_slot is None or provenance.get("resolved") is not None or (
                    self._live_matches_slot_backup(candidate_slot, current_email)
                ):
                    current_account = candidate_slot

            config_path = self._get_claude_config_path()

            # Direct activation path: there is no live Claude session yet
            # (e.g. right after import), claude-swap has no tracked active
            # account yet (e.g. purge -> add-token -> switch-to while a live
            # Claude credential still exists), or --force asked to rewrite the
            # live login from the stored backup. In all cases, skip the
            # back-up-current step: it would either write account-None-*
            # backups or (force) poison the stored backup with stale creds.
            if force_activate or current_identity is None or current_account is None:
                return self._activate_stored_login(
                    data, target_account, current_identity, current_account,
                    force_activate=force_activate, emit_output=emit_output,
                    warnings_out=warnings_out,
                )

            # NOT `current_identity[0]`: when the override above was
            # rejected, that email is the identity file's unverified claim
            # (e.g. slot 1's), while `current_account` correctly stayed the
            # roster's real active slot (e.g. 6) -- pairing the two would
            # feed `_classify_outgoing_credential` a (slot, email) pair
            # assembled from two different sources, so its backup lookup
            # for the REAL slot misses (keyed on the wrong email) and a
            # genuine own-rotation falls through to "unresolved" and is
            # stashed as unclaimed instead of landing in its slot. The
            # account's own stored email is right either way: when the
            # override WAS accepted, `current_account` is the slot
            # `_find_account_slot` matched on this exact email, so the two
            # already agree.
            try:
                current_email = data["accounts"][current_account]["email"]
                from_ref = account_ref(int(current_account), current_email)
            except (KeyError, ValueError, TypeError):
                raise AccountNotFoundError(
                    f"Account-{current_account} does not exist"
                ) from None

            # Create transaction for rollback capability
            try:
                original_creds = self._read_credentials()
                if original_creds is None:
                    raise CredentialReadError("Failed to read current credentials")
                if not original_creds:
                    # An empty read (e.g. a macOS Keychain `security` timeout,
                    # which returns "" rather than raising) must NOT be written
                    # over the departing account's backup — that would destroy
                    # its stored credential. Fail the switch; the backup stays
                    # intact and the caller can retry once the Keychain settles.
                    raise CredentialReadError(
                        "Current account credential is empty (Keychain unreadable?); "
                        "refusing to overwrite its backup"
                    )
                original_config = config_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                raise ConfigError("Claude config file not found")
            except PermissionError:
                raise ConfigError("Permission denied reading Claude config")

            transaction = SwitchTransaction(
                original_credentials=original_creds,
                original_config=original_config,
                original_account_num=current_account,
                original_email=current_email,
                config_path=config_path,
            )

            # UN-SPLICE BEFORE IT IS ARCHIVED. The backup writes below store
            # this blob as the OUTGOING slot's config, and under a pin its
            # `oauthAccount` is the pin's — stored that way it outlives the
            # pin. Done here rather than in `_write_account_config`, which
            # also moves configs between slots during a renumber.
            #
            # AFTER THE TRANSACTION, DELIBERATELY. `rollback` restores
            # `original_config` to the LIVE `~/.claude.json`, so un-splicing
            # above it would hand the error path a config naming the outgoing
            # slot — dropping the pin and killing the bridge on a failed
            # switch. Strings are immutable: the transaction keeps the live
            # bytes and the archive writes below take the un-spliced value.
            if current_account and current_email:
                original_config = self._config_naming_slot(
                    original_config, current_account, current_email
                )

            try:
                # Step 1: Backup current account. ~/.claude.json names the
                # outgoing slot; only the classification says who
                # owns the live bytes (issue #117: an external write here
                # used to destroy the outgoing slot's refresh token). The
                # identity oracle is strictly advisory — "unresolved" is
                # preserved in a safety stash and never written into any
                # slot (see the classifier's docstring), so endpoint state
                # never decides whether a switch completes, only whether
                # the outgoing bytes get backed up or stashed aside.
                kind, foreign_slot = self._classify_outgoing_credential(
                    current_account, current_email, original_creds,
                    provenance, data,
                )
                if foreign_slot is not None:
                    # The login being left is that slot's, whichever account
                    # the config names.
                    from_ref = account_ref(
                        int(foreign_slot),
                        data["accounts"][foreign_slot].get("email", ""),
                    )
                if kind in ("foreign", "alien", "known-foreign"):
                    # Positively not this slot's bytes: never into this slot;
                    # never silently destroyed. The safety copy (which raises
                    # on failure, aborting before the live store is
                    # overwritten) is the license to proceed.
                    self._stash_live_credential(
                        original_creds, kind, current_account,
                        provenance.get("resolved"),
                    )
                    if kind == "foreign" and self._rescue_foreign_successor(
                        foreign_slot, data, original_creds
                    ):
                        msg = (
                            "Credential ownership mismatch detected. The live "
                            f"credential belongs to Account-{foreign_slot} "
                            "and is newer than its stored backup, so Account-"
                            f"{foreign_slot}'s backup was updated to it (a "
                            "safety copy is kept). Nothing was written into "
                            f"Account-{current_account}."
                        )
                    elif kind == "foreign":
                        msg = (
                            "Credential ownership mismatch detected. The live "
                            "credential was preserved and was not written "
                            f"into Account-{current_account}. If Account-"
                            f"{foreign_slot} later cannot authenticate, "
                            f"run: cswap login {foreign_slot}"
                        )
                    elif kind == "known-foreign":
                        msg = (
                            "The live credential was previously identified "
                            "as another account's. It was preserved and not "
                            f"written into Account-{current_account}. If the "
                            "owning account later cannot authenticate, sign "
                            "it in again with: cswap login"
                        )
                    else:
                        msg = (
                            "The live login does not match a managed "
                            "account. It was preserved and not written into "
                            f"Account-{current_account}. If you need that "
                            "account, add it with: cswap login"
                        )
                    if emit_output:
                        warning(msg)
                    else:
                        warnings_out.append(msg)
                elif kind == "foreign-synced":
                    # Another slot's stored backup already holds this
                    # lineage — nothing needs preserving, nothing may be
                    # written.
                    msg = (
                        "Credential ownership mismatch detected. The live "
                        f"credential already matches Account-{foreign_slot}'s "
                        "stored backup, so nothing was written into "
                        f"Account-{current_account}."
                    )
                    if emit_output:
                        warning(msg)
                    else:
                        warnings_out.append(msg)
                elif kind == "api-key-mismatch":
                    # The slot stores a Console key and the live bytes are
                    # not one, so they are never its backup. An item holding
                    # only MCP sign-ins is the ordinary state while a key is
                    # active and carries nothing to keep: log only. A login
                    # (one can survive the best-effort clear, and it then
                    # shadows the key in Claude Code too) is preserved like
                    # any other displaced login before the switch replaces it.
                    live_login = oauth.extract_oauth_data(original_creds) or {}
                    if live_login.get("accessToken") or live_login.get(
                        "refreshToken"
                    ):
                        self._stash_live_credential(
                            original_creds, kind, current_account,
                            provenance.get("resolved"),
                        )
                        msg = (
                            "The live store holds a Claude login instead of "
                            f"Account-{current_account}'s API key. The stored "
                            "key was kept and the login was preserved, not "
                            f"written into Account-{current_account}. If you "
                            "need that account, add it with: cswap login"
                        )
                        if emit_output:
                            warning(msg)
                        else:
                            warnings_out.append(msg)
                    self._write_account_config(
                        current_account, current_email, original_config
                    )
                    self._logger.info(
                        f"Backed up account {current_account} (config only; "
                        "the live credentials are not an API key)"
                    )
                elif kind in ("wiped", "oauth-absent"):
                    # Nothing to preserve on the live side, and writing it
                    # would replace the slot's only surviving refresh token:
                    # "wiped" is Claude Code emptying the token fields in
                    # place (its invalid_grant reaction), "oauth-absent" an
                    # API key or mcpOAuth-only leftover in the live position.
                    # Config backup only; the slot's credential backup is the
                    # recovery path.
                    self._write_account_config(
                        current_account, current_email, original_config
                    )
                    cause = {
                        "wiped": "The live credential's tokens were wiped "
                        "(Claude Code clears them when a refresh is "
                        "rejected).",
                        "oauth-absent": "The live credential holds no Claude "
                        "login (an API key, or an emptied credentials store).",
                    }[kind]
                    msg = (
                        f"{cause} Account-{current_account}'s stored backup "
                        "was kept. If the account cannot authenticate after "
                        f"switching back, run: cswap login {current_account}"
                    )
                    if emit_output:
                        warning(msg)
                    else:
                        warnings_out.append(msg)
                elif kind == "unresolved":
                    # Ownership could not be established (offline, endpoint
                    # failure, malformed response, non-OAuth blob). Not
                    # fail-open: a wrong active slot can resolve
                    # to slot 1 while the live bytes
                    # are slot 6's, so a backup here would write slot
                    # 6's refresh token into slot 1's backup, and the pin
                    # would later consume slot 6's grant under slot 1, forcing a
                    # re-login. Same as the sibling foreign/alien arms:
                    # never into a slot, always preserved.
                    #
                    # `unresolved` means ownership could not be verified (the
                    # oracle was offline or failing) — never confirmed. No
                    # `consumed_fp`: setting it here made the row match
                    # `_adopt_stashed_successor`'s gate by construction the
                    # instant it was written (nothing else need happen to the
                    # slot in between), so a later grant-consume would
                    # silently adopt these unverified bytes — a cross-wire
                    # one step later. Left stranded until a manual
                    # `cswap add` confirms it.
                    self._stash_live_credential(
                        original_creds, "unresolved", current_account,
                        provenance.get("resolved"),
                    )
                    msg = (
                        "The live credential diverges from Account-"
                        f"{current_account}'s stored backup and its "
                        "ownership could not be verified (offline or "
                        "endpoint failure). It was preserved and not "
                        f"written into Account-{current_account}. If "
                        f"Account-{current_account} later cannot "
                        "authenticate, log in as it and run: cswap add"
                    )
                    if emit_output:
                        warning(msg)
                    else:
                        warnings_out.append(msg)
                elif kind == "own-bytes":
                    # Untouched since cswap wrote it — the slot already holds
                    # these bytes. Refresh only the config backup. (Rare since
                    # #145: activation composes live shared MCP state into the
                    # written credential, so live bytes match the slot's only
                    # when nothing was composed in.)
                    self._write_account_config(
                        current_account, current_email, original_config
                    )
                    self._logger.info(
                        f"Backed up account {current_account} (config only; "
                        "credentials unchanged)"
                    )
                else:  # own-family / own-rotated
                    # attributed only for "own-rotated": that kind is
                    # established by `_classify_outgoing_credential`'s
                    # uuid-verified lookup match, by the login's own account
                    # ids when the lookup is silent, by its stamp-only rescue
                    # (`_live_is_own_newer_generation`, for a lookup-silent
                    # rotation) or by a key live in an API-key slot, so its
                    # fingerprint legitimately differs from the stored
                    # backup and needs the attestation.
                    # "own-family" is a stored-backup
                    # fingerprint match already, which the store's own
                    # attribution guard re-derives independently below — left
                    # unattributed on purpose, as a second, redundant check
                    # against exactly the incident this guard exists for (an
                    # unverified switch-time claim once let a mismatched
                    # `kind` reach this branch).
                    self._write_account_credentials(
                        current_account, current_email, original_creds,
                        attributed=(kind == "own-rotated"),
                    )
                    self._write_account_config(
                        current_account, current_email, original_config
                    )
                    if kind == "own-rotated" and provenance.get("live") == original_creds:
                        # The profile call proved the identity for THESE
                        # bytes; backfill a missing slot uuid (add-token
                        # placeholder) while the sequence file is being
                        # rewritten anyway. Gated on live-bytes equality:
                        # `resolved` is "only trustworthy while the live
                        # bytes haven't moved" (`_prefetch_live_identity`'s
                        # docstring) — the stamp-only rescue can return
                        # "own-rotated" from bytes alone even when `resolved`
                        # holds a stale identity for different bytes, and
                        # backfilling that uuid would poison the roster.
                        resolved = provenance.get("resolved") or {}
                        acct = data.get("accounts", {}).get(current_account, {})
                        if not acct.get("uuid") and resolved.get("uuid"):
                            acct["uuid"] = resolved["uuid"]
                    self._logger.info(f"Backed up account {current_account}")

                # Step 2: Retrieve target account
                target_creds = self._read_target_credentials(
                    target_account, target_email
                )
                target_config = self._read_account_config(target_account, target_email)

                if not target_config:
                    raise SwitchError(
                        f"Account-{target_account} has no stored config backup. "
                        f"Re-add with: cswap --add-account --slot {target_account}"
                    )

                # Step 3: Activate target account - credentials
                self._write_credentials(
                    self._prepare_credentials_for_activation(
                        target_creds, original_creds
                    )
                )
                transaction.record_step("credentials_written")
                self._logger.info("Wrote target credentials")

                # Step 4: Update config with target oauthAccount
                target_config_data = json.loads(target_config)
                oauth_section = target_config_data.get("oauthAccount")

                if not oauth_section:
                    raise SwitchError("Invalid oauthAccount in backup")

                # `is not None`, not truthiness — same conflation the direct-
                # activation branch above (:6148-6165) already guards
                # against. A torn ~/.claude.json reads as None here too;
                # `current_config_data["oauthAccount"] = ...` on that None
                # raised `'NoneType' object does not support item
                # assignment` with no salvage copy, losing the user's torn
                # config for good. Absent/unreadable both fall to the same
                # salvage-then-replace the direct-activation branch uses.
                # The ordinary rotation path, and it splices on the same
                # contract as the direct-activation branch above: the pin's
                # identity when one resolves, unchanged when it does not.
                from claude_swap import pin as _pin

                pin_oauth_ord = _pin.identity_for_config(self)
                identity_section = pin_oauth_ord or oauth_section
                current_config_data = self._read_json(config_path)
                if current_config_data is not None:
                    current_config_data["oauthAccount"] = identity_section
                    self._write_json(config_path, current_config_data)
                else:
                    if config_path.exists():
                        self._salvage_unreadable(
                            config_path, emit_output, warnings_out
                        )
                    if pin_oauth_ord:
                        target_config_data = dict(target_config_data)
                        target_config_data["oauthAccount"] = identity_section
                    self._write_json(config_path, target_config_data)
                transaction.record_step("config_written")
                self._logger.info("Updated config file")

                # Step 5: Update sequence state
                data["activeAccountNumber"] = int(target_account)
                data["lastUpdated"] = get_timestamp()
                self._write_json(self.sequence_file, data)
                transaction.record_step("sequence_updated")

                self._logger.info(
                    f"Switched from account {current_account} to {target_account}"
                )

            except Exception as e:
                self._logger.error(f"Switch failed: {e}, attempting rollback")
                if transaction.completed_steps:
                    success = transaction.rollback(self)
                    if success:
                        self._logger.info("Rollback successful")
                        raise SwitchError(
                            f"Switch failed and was rolled back: {e}"
                        )
                    else:
                        self._logger.error("Rollback failed!")
                        raise SwitchError(
                            f"Switch failed and rollback also failed: {e}. "
                            f"Manual recovery may be needed."
                        )
                raise

            # AFTER the rollback block, so a carry can never undo a switch
            # that succeeded -- same contract as the direct-activation
            # branch above (:8186). This is the far more common path (every
            # plain switch and every auto rotation), so leaving it out here
            # left every live session vetoed until the daemon noticed the
            # config move on its own.
            _pin.carry_live_pointers(self)

        # Lock released. Safe to do network I/O and let persist callbacks
        # re-acquire the lock from inside list_accounts(). All of this is
        # display only — suppressed in JSON mode (the nested list_accounts()
        # would otherwise leak human output onto the JSON stdout).
        #
        # The policy refresh is network I/O and does NOT belong here: this is
        # one of two exits, and the other returns from inside the lock scope
        # above. `_perform_switch` wraps this function and covers both.
        if emit_output:
            print(f"{accent('Switched to')} Account-{target_account} ({target_email})")
            try:
                self.list_accounts()
            except Exception as e:
                self._logger.warning(f"Post-switch usage display failed: {e!r}")
                print(dimmed("  (usage display unavailable — run `cswap --list` to retry)"))
            print()
            self._print_switch_followup()
            print()
        self._replan_new_active(
            target_account,
            target_email,
            data["accounts"][target_account].get("organizationUuid", ""),
        )
        return {"from": from_ref, "to": to_ref, "warnings": warnings_out}

    def _activate_stored_login(
        self,
        data: dict,
        target_account: str,
        current_identity: tuple[str, str] | None,
        current_account: str | None,
        *,
        force_activate: bool,
        emit_output: bool,
        warnings_out: list[str],
    ) -> dict:
        """Write a slot's stored login over the live one, without first
        backing the live one up into a slot.

        The direct activation of ``_perform_switch``, which says when it is
        taken. The caller holds cswap's lock and Claude Code's credential and
        config locks, and passes what it read under them: the roster, the
        live identity and the slot that identity has, if any. The live
        credential this replaces is kept in a safety copy, and a failure
        part-way restores the live store.

        Returns what ``_perform_switch`` returns.
        """
        target_email = data["accounts"][target_account]["email"]
        to_ref = account_ref(int(target_account), target_email)
        config_path = self._get_claude_config_path()
        # Account left: None on a fresh machine (no live account at
        # all); an unnumbered ref for an unmanaged live account (slot
        # unknown to cswap); a numbered ref when --force ran with a
        # managed live login.
        if current_identity is None:
            from_ref = None
        elif current_account is None:
            from_ref = account_ref(None, current_identity[0])
        else:
            from_ref = account_ref(int(current_account), current_identity[0])
        target_creds = self._read_target_credentials(
            target_account, target_email
        )
        target_config = self._read_account_config(target_account, target_email)
        if not target_config:
            raise SwitchError(
                f"Account-{target_account} has no stored config backup. "
                f"Re-add with: cswap --add-account --slot {target_account}"
            )
        try:
            target_config_data = json.loads(target_config)
        except json.JSONDecodeError as exc:
            raise SwitchError(f"Invalid backup config: {exc}")
        target_oauth = target_config_data.get("oauthAccount")
        if not target_oauth:
            raise SwitchError("Invalid oauthAccount in backup")
        # THE IDENTITY FILE NAMES THE PIN WHILE ONE IS SET, and that
        # is what keeps Remote Control alive across this switch.
        # Claude Code takes a live bridge's OWNER from this field at
        # creation and compares it on every rotation against what
        # `/api/oauth/validate` answers — which the pin swaps — so an
        # owner frozen as whichever account happened to be active
        # tears the bridge down.
        #
        # Inference is NOT affected: it authenticates from
        # `.credentials.json`, which still follows the switch. This
        # field is identity, not authority. Anything that needs the
        # ACTIVE account reads `activeAccountNumber` from
        # sequence.json, which no pin touches.
        #
        # ASK THE SEAM, DO NOT COMPUTE IT: resolving the pinned slot
        # and reading its stored identity is pin policy, and doing it
        # here also meant reaching a PRIVATE of pin.py.
        from claude_swap import pin as _pin

        pin_oauth = _pin.identity_for_config(self)
        identity_oauth = pin_oauth or target_oauth

        # Snapshot live state so a mid-operation failure can be
        # undone, config identity or not: a wiped or half-written
        # ~/.claude.json can orphan a live credential whose
        # machine-shared MCP state must still reach the composer
        # below (#135) — and the rollback, should activation fail
        # partway. Fail fast when the snapshot is unreadable (None:
        # the credentials file exists but could not be read) rather
        # than overwrite state that has no safety copy; "" means
        # absent in every backend and composes/restores nothing.
        rollback_config_text: str | None = None
        rollback_creds: str | None = self._read_credentials()
        if rollback_creds is None:
            raise CredentialReadError(
                "Cannot snapshot live credentials before activation"
            )
        if current_identity is None:
            # Fresh machine: normalize "" so the stash, composer, and
            # rollback all see "nothing to preserve".
            rollback_creds = rollback_creds or None
        if config_path.exists():
            try:
                rollback_config_text = config_path.read_text(
                    encoding="utf-8"
                )
            except OSError as e:
                raise ConfigError(
                    f"Cannot snapshot live config before activation: {e}"
                )

        # Invariant II (issue #117): this path skips the backup step,
        # so the live credential it replaces would otherwise have no
        # surviving copy — stash it first. For an unmanaged or
        # config-orphaned live login the stash is the only copy
        # anywhere; for --force it guards against the "stale" live
        # login actually being the fresher generation. A failed stash
        # aborts, except under --force where the user explicitly
        # asked for the overwrite.
        if rollback_creds and rollback_creds != target_creds:
            try:
                self._stash_live_credential(
                    rollback_creds,
                    "displaced-live-login",
                    current_account or "unmanaged",
                    None,
                )
            except Exception as e:
                if not force_activate:
                    raise SwitchError(
                        "Could not preserve the live credential before "
                        f"activation (safety-copy write failed: {e}); "
                        "aborting rather than destroying it"
                    )
                msg = (
                    "Could not preserve the replaced live credential "
                    f"(safety-copy write failed: {e}) — proceeding "
                    "because --force explicitly rewrites the live login."
                )
                if emit_output:
                    warning(msg)
                else:
                    warnings_out.append(msg)

        creds_written = False
        config_written = False
        try:
            self._write_credentials(
                self._prepare_credentials_for_activation(
                    target_creds, rollback_creds
                )
            )
            creds_written = True

            # Mirror the normal switch path: preserve existing local
            # settings/projects when ~/.claude.json already exists, only
            # swapping in oauthAccount. Fall back to the full imported
            # config when no usable local config exists.
            # `_read_json` answers None for ABSENT and for TORN alike,
            # so a torn ~/.claude.json fell to the else branch and the
            # 1-key backup config was written over the user's whole
            # file — measured through the public `switch_to`:
            # `switched: True` returned with `projects`, `mcpServers`
            # and `userID` gone.
            #
            # Back it up before replacing it, rather than refusing.
            # Upstream REPLACES a malformed config here on purpose
            # (`test_clean_switch_fallback_when_local_config_malformed`
            # — a machine being seeded by import, where the leftover
            # file is noise), and nothing in scope separates that from
            # a working install whose config just tore: measured, both
            # reach this line with `current_account` set and
            # `_get_current_account()` None. So keep upstream's
            # behaviour and stop it being LOSSY: the bytes survive next
            # to the config, named, and the switch still lands.
            existing_config = (
                self._read_json(config_path) if config_path.exists() else None
            )
            if existing_config is not None:
                # `is not None`, not truthiness. A VALID but empty `{}`
                # is readable and loses nothing by being spliced; the
                # falsy form sent it down the salvage branch and told
                # the user it "could not be parsed", which is the same
                # ""-vs-None conflation this branch exists to separate.
                existing_config["oauthAccount"] = identity_oauth
                self._write_json(config_path, existing_config)
            else:
                if config_path.exists():
                    salvage = self._salvage_unreadable(
                        config_path, emit_output, warnings_out
                    )
                    del salvage
                # THE OTHER WRITE, which carries the pin too. This
                # branch writes the target's WHOLE stored config —
                # `oauthAccount` included, and runs whenever the
                # live config is absent or unreadable, so the pinned
                # identity is spliced in here as it is in the
                # sibling branch. The two branches
                # are alternatives of one call and both carry it.
                if pin_oauth:
                    target_config_data = dict(target_config_data)
                    target_config_data["oauthAccount"] = identity_oauth
                self._write_json(config_path, target_config_data)
            config_written = True

            data["activeAccountNumber"] = int(target_account)
            data["lastUpdated"] = get_timestamp()
            self._write_json(self.sequence_file, data)
        except Exception:
            if config_written and rollback_config_text is not None:
                try:
                    # By rename, never in place: a running Claude Code
                    # watches ~/.claude.json, and a truncate-then-write
                    # shows it an empty file (#419).
                    atomic_write_text(config_path, rollback_config_text)
                except Exception as e:
                    self._logger.error(
                        f"Failed to rollback config: {e}"
                    )
            if creds_written and rollback_creds is not None:
                try:
                    self._write_credentials(rollback_creds)
                except Exception as e:
                    self._logger.error(
                        f"Failed to rollback credentials: {e}"
                    )
            raise

        # AFTER the rollback block, so a carry can never undo a
        # switch that succeeded. Claude Code refuses to reattach a
        # session whose persisted bridge owner no longer matches the
        # config just written; the package's daemon carries those
        # pointers on noticing the move, but only while it is running.
        _pin.carry_live_pointers(self)

        if force_activate and current_identity is not None:
            self._logger.info(
                f"Activated account {target_account} "
                "(forced, backup of current login skipped)"
            )
        else:
            self._logger.info(
                f"Activated account {target_account} (no prior live account)"
            )
        if emit_output:
            print(
                f"{accent('Activated')} Account-{target_account} ({target_email})"
            )
            print()
            self._print_switch_followup()
            print()
        self._replan_new_active(
            target_account,
            target_email,
            data["accounts"][target_account].get("organizationUuid", ""),
        )
        return {"from": from_ref, "to": to_ref, "warnings": warnings_out}

    def _print_switch_followup(self) -> None:
        """Print the note after a successful switch, keyed to where the active
        credential write actually landed.

        A restart is never required: Claude Code clears its cached OAuth token when
        ``.credentials.json`` changes (file storage — effective on the next message)
        or when the macOS Keychain cache TTL (~30s) expires. Both lines are dim
        hints, not warnings; the Keychain line adds that a restart skips the wait.
        The file line also covers macOS when the Keychain was unavailable and the
        switch fell back to the file.
        """
        backend = self._last_active_credentials_backend
        if backend is None:
            # No write happened this run; fall back to the routing hint.
            backend = "keychain" if self._use_keychain() else "file"
        if backend == "keychain":
            print(dimmed(
                "Restart Claude Code to apply immediately — otherwise the "
                "session can take up to ~30 seconds to pick up the new account."
            ))
        else:
            print(dimmed("New account is active on your next message — no restart needed."))

    def _quarantined_history_files(self) -> int:
        """How many collided transcripts are parked under the backup dir.

        Only counted for purge's confirm prompt, so a full walk is fine: the
        tree holds one file per collision a migration hit, not a profile's
        worth of transcripts.
        """
        from claude_swap.session import QUARANTINE_DIRNAME

        root = self.backup_dir / QUARANTINE_DIRNAME
        if not root.is_dir():
            return 0
        try:
            return sum(1 for p in root.rglob("*") if p.is_file())
        except OSError:
            return 0

    def purge(self) -> None:
        """Remove all traces of claude-swap from the system.

        This removes:
        - All stored account credentials (``.enc`` files on Linux/WSL/Windows; on
          macOS both the Keychain items via ``security`` and any fallback ``.enc``
          files, plus a best-effort sweep of items the legacy ``keyring`` library
          left behind)
        - The active backup directory (XDG path on Linux/WSL, ~/.claude-swap-backup elsewhere)
        - Any stale legacy ~/.claude-swap-backup directory left around from
          before the XDG migration

        Two files are left on purpose, both empty lock files in ``~/.claude``:
        ``session.MIGRATION_LOCK``, and where ``cswap desktop`` works
        ``desktop.LAUNCH_LOCK``, which this holds while it deletes. Deleting
        a lock another launch may be holding lets a third one take a fresh
        copy of it at the same time.
        """
        self._refuse_session_shell()
        legacy = get_legacy_backup_root()
        legacy_distinct = legacy != self.backup_dir

        # Refuse while any session-mode claude is running: purging would pull
        # its profile (and keychain entry) out from under a live process.
        sessions_root = self.backup_dir / "sessions"
        session_dirs = (
            [d for d in sessions_root.iterdir() if d.is_dir()]
            if sessions_root.is_dir()
            else []
        )
        from claude_swap.session import scan_live_sessions

        live = {}
        unreadable = {}
        for d in session_dirs:
            sessions, bad = scan_live_sessions(d)
            if sessions:
                live[d.name] = [s.pid for s in sessions]
            elif bad:
                unreadable[d.name] = bad
        if live:
            details = "; ".join(
                f"{name} (PID {', '.join(map(str, pids))})"
                for name, pids in live.items()
            )
            raise SessionError(
                f"Live session-mode Claude instance(s) found: {details}. "
                "Exit them first, then retry --purge."
            )
        if unreadable:
            details = "; ".join(
                f"{name} ({n} record(s))" for name, n in unreadable.items()
            )
            raise SessionError(
                f"Session records that could not be read: {details}. Whether a "
                "Claude instance is live cannot be determined, and purging "
                "would pull a live profile out from under it. Repair or remove "
                "them, then retry --purge."
            )

        # The same for Claude Desktop windows opened with `cswap desktop`:
        # their data folders sit in the backup directory.
        from claude_swap import desktop

        desktop.ensure_none_open(self.backup_dir)
        desktop_root = desktop.desktop_root(self.backup_dir)
        desktop_dirs = sorted(
            d.name for d in desktop_root.iterdir() if d.is_dir()
        ) if desktop_root.is_dir() else []

        warning("This will remove ALL claude-swap data from your system:")
        print(f"  - Backup directory: {self.backup_dir}")
        if legacy_distinct and legacy.exists():
            print(f"  - Legacy backup directory: {legacy}")
        if self.platform == Platform.MACOS:
            print("  - All stored account credentials (macOS Keychain and/or files)")
        else:
            print("  - All stored account credential files")
        if session_dirs:
            print("  - All session profiles and their Keychain entries")
        if desktop_dirs:
            print(
                "  - Claude Desktop folders (each window's sign-in and its "
                f"list of conversations): {', '.join(desktop_dirs)}"
            )
        # The quarantine tree sits inside the backup dir, so rmtree below takes
        # it with everything else. Every file in it is the losing half of a
        # transcript collision that history migration deliberately refused to
        # delete — nothing anywhere else holds a copy, so this bullet gets its
        # own count and its own warning colour.
        from claude_swap.session import QUARANTINE_DIRNAME

        quarantined = self._quarantined_history_files()
        if quarantined:
            warning(
                f"  - {quarantined} quarantined conversation transcript(s) in "
                f"{self.backup_dir / QUARANTINE_DIRNAME}"
            )
            print(
                dimmed(
                    "    These are the ONLY remaining copy of the losing half "
                    "of each collided"
                )
            )
            print(
                dimmed(
                    "    session — history migration parked them here rather "
                    "than deleting them."
                )
            )
            print(dimmed("    Copy them somewhere else first if you want them."))
        print()
        print(dimmed("Note: This does NOT affect your current Claude Code login."))
        print()

        confirm = input("Are you sure you want to purge all data? [y/N] ")
        if confirm.lower() != "y":
            print(dimmed("Cancelled"))
            return

        removed_items = []

        # Window starts wait from this last look for an open window until
        # the backup directory is gone: one started in between would have
        # its folder deleted under it. A window opened while the question
        # waited stops the purge here, before anything is deleted.
        with desktop.starts_held():
            desktop.ensure_none_open(self.backup_dir)

            # TEAR THE PIN DOWN FIRST — both halves, before the rmtree.
            #
            # THE WIRING, because purge deletes backup_dir while `.claude.json`'s
            # env block is not in there and Claude Code applies it at boot. Left
            # behind it points every hand-launched `claude` at a port nothing
            # serves, with nothing left that knows how to remove it.
            #
            # AND THE DAEMON, which unwiring does not touch: the proxy is a
            # SEPARATE PROCESS holding OAuth bearers, and the rmtree takes the
            # cert dir and `proxy.json` with it, leaving nothing on the machine
            # that names its port. `clear_pin` does both and already tolerates a
            # missing or broken package, which is why it needs no guard here.
            #
            # RE-READ AROUND IT, DO NOT TRUST A RETURN: neither bool separates
            # "nothing to remove" from "the lock was contended", so only reading
            # the configs tells ABSENT from FAILED. A survivor warns and the purge
            # continues, and the message names the file and the keys because after
            # this the user is the only one who can remove it.
            from claude_swap import pin as _pin

            # CAPTURED BEFORE THE CLEAR, because the receipt is one of the things
            # the clear removes and it is the only record of WHICH env keys were
            # cswap's. `wired_config_paths` afterwards returned empty for two
            # opposite reasons — the wiring went, or the RECEIPT went and left the
            # wiring behind — and on a sidecar-era wiring with an unwritable
            # config dir it is always the second: `clear_pin` clears the writable
            # sidecar, the config then reads as unwired, and this printed
            # "Removed: Cloud pin wiring" with NO warning while HTTPS_PROXY and
            # CSWAP_PIN_PORT still named a dead port. Measured, not reasoned.
            before = _pin.wired_env_keys(self)
            # GUARDED LIKE EVERY OTHER STEP IN THIS FUNCTION. `clear_pin` is not
            # documented never-raising and several of its steps are not guarded —
            # `_pinned_email_now`, `clear_wiring` (whose `_write_json` catches only
            # OSError and ConfigError), and `_ledger_path`, which calls
            # `get_backup_root()`. This is the FIRST destructive step and it runs
            # after the user has already confirmed, so a raise here leaves the
            # credentials, the session profiles and `backup_dir` in place and exits
            # with a traceback — the one partial failure in `purge` that does not
            # `warning()` and continue.
            try:
                _pin.clear_pin(self)
            except Exception as exc:  # noqa: BLE001 — purge continues, always
                warning(
                    f"Could not clear the cloud pin ({type(exc).__name__}: {exc}). "
                    "Continuing the purge; the wiring check below still reports "
                    "what survived."
                )
            # NAME THE FILE THAT ACTUALLY SURVIVED. This printed
            # `get_global_config_path()` after asking a check that reads BOTH
            # configs, so when the survivor was the other one the user was sent to
            # a file that was already clean — while the wiring that strands them
            # sat in a file they were never told about. By this point the record,
            # cert dir and daemon state are gone, so hand editing is the only cure
            # and naming the wrong file is the whole failure.
            survivors = _pin.env_keys_survive(before)
            if before and not survivors:
                removed_items.append("Cloud pin wiring in .claude.json")
            for path, names in survivors.items():
                # NAMES THE KEYS, not the marker. A config whose receipt is in
                # the sidecar never carries `"_cswapPinWiredKeys"`, and that
                # sidecar, which lists the real keys, is about to be
                # rmtree'd, so after this nothing can reconstruct them.
                warning(
                    f"Could not remove the cloud pin wiring; edit {path} by hand "
                    f"and delete these entries from its \"env\" block: "
                    + ", ".join(names)
                )

            # Remove credentials. On macOS backups may be in the Keychain and/or .enc
            # files (auto-fallback), so clean both; Linux/WSL/Windows are file-only.
            data = self._get_sequence_data()
            if data:
                for account_num, account_info in data.get("accounts", {}).items():
                    email = account_info.get("email", "")
                    nums = [account_num]
                    if str(account_num) != "None":
                        nums.append("None")
                    usernames = [f"account-{num}-{email}" for num in nums]

                    # .enc files (Linux/WSL/Windows always; macOS fallback copies).
                    for num in nums:
                        cred_file = self.credentials_dir / f".creds-{num}-{email}.enc"
                        try:
                            if cred_file.exists():
                                cred_file.unlink()
                                removed_items.append(f"Credential file: {cred_file.name}")
                        except Exception:
                            pass  # Ignore errors during purge

                    # macOS Keychain items via `security` (current macOS backend).
                    if self.platform == Platform.MACOS:
                        for username in usernames:
                            try:
                                macos_keychain.delete_password(SECURITY_SERVICE, username)
                                removed_items.append(f"Credential: {username}")
                            except Exception:
                                pass  # Ignore errors during purge

                    # Items the legacy ``keyring`` library stored (service
                    # ``claude-code``) that the keyring → security migration left
                    # behind: its keyring-less fallback in 0.23–0.30 copied without
                    # deleting, a delete can fail, and an ambiguous account-None is
                    # never attributed. Best-effort through ``security`` (deleting
                    # another app's item never prompts). Checked attribute-only first
                    # so the summary lists only items that were there. Windows
                    # Credential Manager entries from before 0.11 are out of reach
                    # without the keyring library; Linux/WSL never used one.
                    if self.platform == Platform.MACOS:
                        for username in usernames:
                            try:
                                if macos_keychain.item_exists(KEYRING_SERVICE, username):
                                    macos_keychain.delete_password(KEYRING_SERVICE, username)
                                    removed_items.append(
                                        f"Legacy keyring credential: {username}"
                                    )
                            except Exception:
                                pass  # Ignore errors during purge

            # Session-profile keychain entries must go BEFORE the backup dir:
            # the hashed service names are derived from the dir paths and can't
            # be recomputed once the directories are deleted.
            if session_dirs:
                from claude_swap.session import delete_macos_keychain_entry

                for d in session_dirs:
                    delete_macos_keychain_entry(d)
                removed_items.append(
                    f"Session profiles: {', '.join(d.name for d in session_dirs)}"
                )

            # Remove backup directory
            if self.backup_dir.exists():
                # Close log handlers before deleting (required on Windows)
                for handler in self._logger.handlers[:]:
                    handler.close()
                    self._logger.removeHandler(handler)

                shutil.rmtree(self.backup_dir)
                removed_items.append(f"Directory: {self.backup_dir}")

        # Also clean a stale legacy directory if it somehow still exists
        # (e.g. a partial pre-migration state, or files re-created after init).
        if legacy_distinct and legacy.exists():
            try:
                shutil.rmtree(legacy)
                removed_items.append(f"Legacy directory: {legacy}")
            except OSError:
                pass

        if removed_items:
            print(f"\n{accent('Removed:')}")
            for item in removed_items:
                print(f"  {dimmed('-')} {item}")
        else:
            print(f"\n{dimmed('No claude-swap data found to remove.')}")

        print(f"\n{accent('Purge complete.')}")
