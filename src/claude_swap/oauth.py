"""OAuth token management and usage API for Claude Code accounts."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import math
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from claude_swap.printer import warning as print_warning

OAUTH_BETA_HEADER = "oauth-2025-04-20"
OAUTH_EXPIRY_BUFFER_MS = 5 * 60 * 1000
OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
# Claude Code's own organization_type -> subscriptionType mapping.
_SUBSCRIPTION_BY_ORG_TYPE = {
    "claude_max": "max",
    "claude_pro": "pro",
    "claude_team": "team",
    "claude_enterprise": "enterprise",
}

# What ``claude setup-token`` grants (and what ``cswap add-token`` stores).
# Such a token can run inference but cannot read the usage endpoint.
SETUP_TOKEN_SCOPES = ("user:inference",)

# The header probe: a 1-output-token Haiku request whose response headers
# carry the account's unified 5h/7d utilization. The undated id names the
# current Haiku generation rather than a dated snapshot, which retires
# sooner; once a model is gone the probe fails with http-404 and the account
# shows its usage as unavailable until the id is updated.
USAGE_PROBE_URL = "https://api.anthropic.com/v1/messages"
USAGE_PROBE_MODEL = "claude-haiku-5-5"
USAGE_PROBE_API_VERSION = "2023-06-01"
# OAuth inference requests are only accepted with Claude Code's system prompt.
USAGE_PROBE_SYSTEM = "You are Claude Code, Anthropic's official CLI for Claude."
# The unified headers carry a per-model weekly bucket only on responses to
# that model's own requests: a Haiku probe never sees Fable's ``7d_oi``. So,
# with ``usage.fableProbe`` on, a second, best-effort 1-token probe per scoped
# model reads just that bucket (see ``_add_scoped_limits``).
# Model id -> the unified header prefix of the bucket its responses carry.
# Sonnet and Opus probes carry no per-model bucket (checked 2026-11), so they
# are not probed; a new bucket needs its model and prefix here and its display
# name and claim in ``_UNIFIED_SCOPED_WINDOWS``.
USAGE_PROBE_SCOPED_MODELS = {"claude-fable-5-1": "7d_oi"}

# How long the consume gate lets each step of a refresh request take. A grant
# is single-use: once the request is out, giving up on a slow reply loses the
# successor while the server retires the token cswap still holds. 30 s is what
# Claude Code gives the same request (`30000` around the token POST, read in
# the 2.1.333 binary).
GATE_REFRESH_TIMEOUT_S = 30.0

_logger = logging.getLogger("claude-swap")

# Refresh failures that happen before any byte of the request is written: the
# name did not resolve, the connection was refused, or the TLS handshake
# rejected the certificate.
_NEVER_SENT = (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)

# The token endpoint's error codes (RFC 6749 section 5.2). A refresh failure
# is logged with one of these or as unrecognised, never with the reply text.
_OAUTH_ERROR_CODES = frozenset({
    "invalid_request", "invalid_client", "invalid_grant",
    "unauthorized_client", "unsupported_grant_type", "invalid_scope",
})


def bearer_request(
    url: str,
    access_token: str,
    headers: dict[str, str],
    *,
    data: bytes | None = None,
    method: str | None = None,
) -> urllib.request.Request:
    """A request that carries ``access_token`` to ``url`` and nowhere else.

    urllib follows a redirect by copying the request's headers to the new
    address, a different host included, so a token passed in ``headers`` would
    travel with it. A header added as unredirected goes out with the first
    request only. Measured on Python 3.13.5 and 3.15.3 against two local
    servers: a redirected GET, and a POST redirected with a 302, delivered a
    plain ``Authorization`` header to the second server.

    Send it with :func:`open_no_redirect`, which does not follow a redirect at
    all.
    """
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    req.add_unredirected_header("Authorization", f"Bearer {access_token}")
    return req


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Leaves every redirect unanswered, so urllib raises the 3xx reply as
    the ``HTTPError`` it is."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@functools.cache
def _no_redirect_opener() -> urllib.request.OpenerDirector:
    """urllib's default opener without the redirect step. Built once, at the
    first request, as urllib builds its own."""
    return urllib.request.build_opener(_NoRedirect)


def open_no_redirect(req: urllib.request.Request, timeout: float):
    """``urlopen`` for a request that carries a token: a redirect is an
    ``HTTPError`` with the 3xx status, and no second request is made.

    What the address in a redirect answers is not this endpoint's answer, and
    urllib's own opener hands it back as if it were. A 401 from there would be
    taken for a refused access token, and on that the usage path spends an
    idle account's refresh token and marks a live session's login expired. A
    refresh request answered with a 302 is repeated there as a GET without
    its body: an ``invalid_grant`` in the reply would mark a working login
    dead, and a token in it would be stored as the account's. Refused, the
    redirect is one more failed request, an ``http-3xx`` kind for a usage
    request and ``transient`` for a refresh.

    Measured on Python 3.15.3 against two local servers: with this opener the
    caller gets the 302 and the second server gets no request; with urllib's
    own, the refresh came back as ``invalid_grant`` or with the second
    server's token, as that server answered.
    """
    return _no_redirect_opener().open(req, timeout=timeout)


def extract_access_token(credentials: str) -> str | None:
    """Extract the OAuth access token from a credentials JSON string."""
    try:
        data = json.loads(credentials)
        return data.get("claudeAiOauth", {}).get("accessToken")
    except (json.JSONDecodeError, AttributeError):
        return None


def extract_oauth_data(credentials: str) -> dict | None:
    """Extract the Claude AI OAuth payload from a credentials JSON string."""
    try:
        data = json.loads(credentials)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    oauth = data.get("claudeAiOauth")
    return oauth if isinstance(oauth, dict) else None


def credential_fingerprint(credentials: str) -> str | None:
    """Stable identity fingerprint for a stored credential.

    Refresh-token hash when one exists (survives access-token rotation, so two
    generations of the same OAuth lineage compare equal); full-content hash
    otherwise (API keys and setup-tokens rotate never, so content identity is
    lineage identity). None only for empty input — a caller comparing "did the
    credential change?" must never get None for real bytes, or every
    comparison against it would degenerate to "changed".
    """
    if not credentials:
        return None
    data = extract_oauth_data(credentials)
    token = data.get("refreshToken") if data else None
    if isinstance(token, str) and token:
        return "sha256:" + hashlib.sha256(token.encode()).hexdigest()
    return "sha256-full:" + hashlib.sha256(credentials.encode()).hexdigest()


def access_token_fingerprint(credentials: str) -> str | None:
    """Hash of the access token alone: the part that rotates within a
    lineage, so a refused token and its replacement compare unequal."""
    data = extract_oauth_data(credentials)
    token = data.get("accessToken") if data else None
    if not isinstance(token, str) or not token:
        return None
    return "sha256-at:" + hashlib.sha256(token.encode()).hexdigest()


def login_account_ids(credentials: str) -> tuple[str, str] | None:
    """``(accountUuid, organizationUuid)`` a stored login carries, or ``None``
    when it carries no account uuid.

    Claude Code (read in 2.1.329 to 2.1.333) writes both into
    ``claudeAiOauth`` at sign-in, from the profile of the account that signed
    in, and a refresh copies them from the login it renews. So they say whose
    login this is without asking the network, and they still say it once the
    access token has expired. Seen on a login made under 2.1.333; the copy on
    refresh is read, not seen. A login from before those versions has neither
    until its next sign-in, and a setup token never has them. The
    organisation is ``""`` when only the account is recorded.
    """
    data = extract_oauth_data(credentials)
    account = data.get("accountUuid") if data else None
    if not isinstance(account, str) or not account.strip():
        return None
    org = data.get("organizationUuid")
    return account.strip(), org.strip() if isinstance(org, str) else ""


# Outside these a number is not epoch milliseconds: the floor is 1973 (epoch
# seconds fall below it), the ceiling keeps the date printable.
_EPOCH_MS_FLOOR = 1e11
_EPOCH_MS_CEILING = 1e14


def _refresh_token_expires_at_ms(credentials: str) -> float | None:
    """Raw ``refreshTokenExpiresAt`` (epoch milliseconds), or ``None`` when
    absent or unusable. The one reader of the field."""
    data = extract_oauth_data(credentials)
    value = data.get("refreshTokenExpiresAt") if data else None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not _EPOCH_MS_FLOOR <= value < _EPOCH_MS_CEILING
    ):
        return None
    return float(value)


def login_expires_at_iso(credentials: str) -> str | None:
    """When the stored *login* itself lapses, as ISO-8601 UTC, or ``None``.

    Claude Code stores ``refreshTokenExpiresAt`` (epoch milliseconds) next to the
    access token's ``expiresAt``. The two age differently: the access token is
    renewed from the refresh token on its own, while the refresh token is only
    ever replaced by a fresh ``/login``. Once it lapses the slot reports
    ``relogin_required`` and nothing short of logging in again fixes it, so this
    is the date worth showing *before* that happens. Logins issued before Claude
    Code recorded the field carry nothing, which means "unknown", never "now".
    """
    value = _refresh_token_expires_at_ms(credentials)
    if value is None:
        return None
    return (
        datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def login_expires_at_epoch(credentials: str) -> float | None:
    """Epoch-seconds twin of :func:`login_expires_at_iso`: what
    ``AccountSnapshot.login_expires_at`` and :func:`format_login_expiry` want,
    without an ISO round-trip."""
    value = _refresh_token_expires_at_ms(credentials)
    return value / 1000 if value is not None else None


# How far ahead a stored login's expiry is worth showing. Claude Code's own
# notice fires inside the last three days; a week leaves time to plan the
# re-logins of several accounts without every view nagging for a month.
LOGIN_DUE_WITHIN_S = 7 * 86400


def login_time_left(
    expires_at: float | None, quarantined: bool, now: float | None = None
) -> float | None:
    """Seconds until a stored login must be redone, when that is worth saying.

    ``None`` means "nothing to say": the stamp is unknown (logins older than
    the field, API-key slots), the expiry is further out than
    ``LOGIN_DUE_WITHIN_S``, or the slot is quarantined, whose usage sentinel
    already reads "re-login needed". Otherwise the seconds left, ``0.0`` once
    the stamp is past.
    """
    if quarantined or expires_at is None:
        return None
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    remaining = expires_at - now
    if remaining > LOGIN_DUE_WITHIN_S:
        return None
    return max(0.0, remaining)


def format_login_expiry(
    expires_at: float | None,
    quarantined: bool,
    now: float | None = None,
    short: bool = False,
) -> str | None:
    """``"re-login in 5d 12h"`` while a stored login is due (see
    :func:`login_time_left`), ``"re-login needed"`` once its stamp is past,
    ``None`` when there is nothing to say. The countdown is the reset
    counters' (:func:`format_countdown`); ``short`` keeps its first unit
    (``"re-login in 5d"``) for rows with little room.
    """
    left = login_time_left(expires_at, quarantined, now)
    if left is None:
        return None
    if left <= 0:
        return "re-login needed"
    countdown = format_countdown(left)
    return f"re-login in {countdown.split(' ')[0] if short else countdown}"


def login_expiry_clock(expires_at: float, now: float | None = None) -> str:
    """The stamp as the local clock string the reset columns use."""
    now_utc = (
        datetime.fromtimestamp(now, tz=timezone.utc) if now is not None
        else datetime.now(timezone.utc)
    )
    return reset_clock_string(datetime.fromtimestamp(expires_at, tz=timezone.utc), now_utc)


def is_oauth_token_expired(expires_at: object, *, buffer_ms: int = OAUTH_EXPIRY_BUFFER_MS) -> bool:
    """Return whether an OAuth token is expired or about to expire."""
    if not isinstance(expires_at, (int, float)) or (
        isinstance(expires_at, float) and not math.isfinite(expires_at)
    ):
        return False

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return now_ms + buffer_ms >= int(expires_at)


def refresh_token_spent(credentials: str, *, buffer_ms: int = OAUTH_EXPIRY_BUFFER_MS) -> bool:
    """Has this credential's own refresh token expired?

    Unknown is not expired: non-JSON, JSON with no ``claudeAiOauth`` object,
    and a missing or unusable stamp all answer False. ``None`` raises
    ``TypeError``.
    """
    return is_oauth_token_expired(
        _refresh_token_expires_at_ms(credentials), buffer_ms=buffer_ms
    )


@dataclass(frozen=True)
class RefreshOutcome:
    """Result of a refresh-token grant attempt.

    ``credentials`` is the full rotated credentials JSON on success, else None.
    ``error`` classifies failures so callers can distinguish a dead refresh-token
    lineage (permanent: quarantine, stop retrying) from a network blip
    (transient: retry later):

    - ``None`` — success (``credentials`` is set)
    - ``"invalid_grant"`` — the token endpoint rejected the grant; this refresh
      token is dead and re-login is required
    - ``"no_refresh_token"`` — the stored credential carries no usable refresh
      token (also permanent for retry purposes)
    - ``"transient"`` — network/server error; the token may still be valid

    ``token_account`` is the account identity the token endpoint optionally
    includes alongside a successful grant (``{"uuid", "email",
    "organizationUuid"}``, fields possibly None) — a zero-request identity
    source for the credential that was just refreshed. None when the server
    omitted it or on failure; callers must treat it as opportunistic.
    """

    credentials: str | None
    error: str | None
    token_account: dict | None = None
    # Fingerprint of the generation actually consumed (POSTed). Set by the
    # consume gate, which may substitute a fresher re-read or a session
    # profile for the caller's snapshot — strike binding must follow the
    # POSTed bytes, not the snapshot.
    consumed_fp: str | None = None
    # Did the consumed successor actually reach the stash? Only meaningful on
    # a demoted (`transient` WITH credentials) outcome from the consume gate.
    # False there means the `consume-gate-unpersisted` corner: BOTH the
    # persist and the stash write failed, so the successor survives only in
    # `credentials` and retrying POSTs the spent predecessor. Callers that
    # tell the user what to do next must not promise a stash that never
    # happened.
    stashed: bool = False
    # A ``transient`` that is a network-layer failure with no HTTP answer, so
    # it says nothing about the token. The same rule as the usage path's
    # ``"network"`` kind: a timeout or a TLS refusal is not marked.
    offline: bool = False


def try_refresh_oauth_credentials(
    credentials: str, timeout_s: float = 10.0, slot: str | None = None
) -> RefreshOutcome:
    """Refresh an OAuth access token via direct token endpoint POST.

    ``timeout_s`` bounds the network exchange. Callers that hold locks other
    processes contend for should pass a budget comfortably inside the
    contenders' acquire timeout (see ``_fetch_active_usage``).

    A redirect from the token address is not followed (:func:`open_no_redirect`)
    and comes back as ``transient``.

    ``slot`` is logging only (an account number, when the caller has one) —
    without it the "Refresh POST for account" line reads None, and the log
    cannot tell which slot's grant was posted.
    """
    # ``no_refresh_token`` is a PERMANENT verdict (it strikes at
    # AUTH_DEAD_STRIKES=1), so it demands a structurally complete OAuth dict
    # genuinely missing the field. An unparseable or non-dict blob is more
    # likely a torn/partial read than a real credential shape — transient:
    # the next pass re-reads and either succeeds or sees the true shape.
    try:
        data = json.loads(credentials)
    except json.JSONDecodeError:
        return RefreshOutcome(None, "transient")
    if not isinstance(data, dict):
        return RefreshOutcome(None, "transient")
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict) or not oauth.get("refreshToken"):
        return RefreshOutcome(None, "no_refresh_token")

    started = time.monotonic()
    try:
        body = json.dumps({
            "grant_type": "refresh_token",
            "refresh_token": oauth["refreshToken"],
            "client_id": OAUTH_CLIENT_ID,
        }).encode()

        req = urllib.request.Request(
            OAUTH_TOKEN_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "claude-swap/1.0",
            },
            method="POST",
        )
        with open_no_redirect(req, timeout=timeout_s) as resp:
            resp_data = json.loads(resp.read().decode())

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        if not isinstance(resp_data, dict):
            resp_data = {}
        # The grant is consumed the instant the server answers 200, whatever
        # the body's shape — read `refresh_token` FIRST and apply it
        # unconditionally, so a malformed `access_token`/`expires_in` below
        # can never discard a rotation the server already committed. A
        # caller that got "transient" here would retry with the refresh
        # token the server just spent, and the very next response
        # invalid_grants a live account.
        new_rt = resp_data.get("refresh_token")
        access_token = resp_data.get("access_token")
        got_rt = isinstance(new_rt, str) and bool(new_rt)
        got_at = isinstance(access_token, str) and bool(access_token)
        if not (got_rt or got_at):
            # Nothing to save: a failure to retry, not a success.
            _warn_grant_fate_unknown(credentials, "200 with no token")
            _logger.info(
                "Refresh POST for account %s: failed (transient): "
                "200 with no token in %.1f s",
                slot, time.monotonic() - started,
            )
            return RefreshOutcome(None, "transient")
        if got_rt:
            oauth["refreshToken"] = new_rt
        expires_in = resp_data.get("expires_in")
        # A valid access_token is kept even when expires_in is missing or
        # bad: the server DID issue it, and discarding a good token because
        # a sibling field is malformed loses it for nothing (the caller
        # would keep serving the OLD, possibly-revoked access token).
        if got_at:
            oauth["accessToken"] = access_token
        if (
            got_at
            and isinstance(expires_in, (int, float))
            and not isinstance(expires_in, bool)
            # False for Infinity and NaN, and makes no float of a huge int:
            # a raise here would lose the successor.
            and abs(expires_in) < 1e12
        ):
            oauth["expiresAt"] = now_ms + int(expires_in) * 1000
        else:
            # No usable access token or lifetime: the grant is spent, so
            # store it as expired and the next use refreshes with the token
            # captured above.
            # ``now``, not 0: the higher ``expiresAt`` marks the newer login.
            oauth["expiresAt"] = now_ms
        scope = resp_data.get("scope")
        if isinstance(scope, str) and scope:
            oauth["scopes"] = scope.split()

        # Keep the tier: CC refills it only in its own refresh, which this one pre-empts.
        data["claudeAiOauth"] = oauth
        _logger.info(
            "Refresh POST for account %s: ok in %.1f s",
            slot, time.monotonic() - started,
        )
        return RefreshOutcome(
            json.dumps(data), None, _parse_token_account(resp_data)
        )
    except urllib.error.HTTPError as e:
        # Reading the error body can fail too, when a gateway drops the
        # connection part-way. That is a reply without a verdict.
        unread = ""
        try:
            body = e.read().decode(errors="replace") if hasattr(e, "read") else ""
        except Exception as read_error:
            body = ""
            unread = f", body unread ({type(read_error).__name__})"
        err = None
        # Permanent only when the server itself rejected the grant: a 4xx AND
        # an explicit marker in the body. Anything ambiguous stays transient —
        # a misclassified transient costs one retry, a misclassified permanent
        # would wrongly quarantine a live token.
        if e.code in (400, 401, 403):
            # RFC 6749 §5.2: the verdict is the top-level ``error`` member of
            # the JSON body. A substring scan misclassifies — the marker can
            # appear inside another envelope's detail text, and a dead-token
            # verdict at AUTH_DEAD_STRIKES=1 quarantines the slot on the
            # spot. Unparseable bodies stay transient (a misclassified
            # transient costs one retry; a misclassified permanent wrongly
            # quarantines a live token).
            try:
                err = json.loads(body).get("error")
            except (ValueError, AttributeError):
                err = None
        # The status and a known OAuth error code only: the body is whatever
        # a server or a proxy chose to send.
        known = isinstance(err, str) and err in _OAUTH_ERROR_CODES
        _logger.debug(
            "OAuth refresh failed: HTTP %s, error %s%s",
            e.code, err if known else "unrecognised", unread,
        )
        # invalid_grant: this slot's refresh lineage is dead.
        # invalid_client: OUR client credential was rejected — systemic
        # (client_id rotated/blocked), no evidence about any slot, so it
        # keeps its own kind and lands no strike.
        if err in ("invalid_grant", "invalid_client"):
            _logger.info(
                "Refresh POST for account %s: failed (%s) in %.1f s",
                slot, err, time.monotonic() - started,
            )
            return RefreshOutcome(None, err)
        if e.code >= 500:
            # Not a verdict on the grant either: a gateway can report an error
            # for a request the origin already acted on.
            _warn_grant_fate_unknown(credentials, f"HTTP {e.code}")
        _logger.info(
            "Refresh POST for account %s: failed (transient): %s in %.1f s",
            slot, _transient_cause(e), time.monotonic() - started,
        )
        return RefreshOutcome(None, "transient")
    except urllib.error.URLError as e:
        # urllib wraps every failure before the reply is read in URLError:
        # name lookup, connect, TLS and writing the request. A failure while
        # reading the reply arrives unwrapped, below.
        reason = e.reason
        what = "URLError" if isinstance(reason, str) else type(reason).__name__
        offline = _classify_usage_error(e)[0] == "network"
        if isinstance(reason, (str, *_NEVER_SENT)):
            # Nothing reached the server, so no grant can have been spent.
            # The ordinary offline case; it stays quiet.
            _logger.debug("OAuth refresh not sent: %s", what)
            return RefreshOutcome(None, "transient", offline=offline)
        else:
            # A timeout or a reset here can be the connect or the write, and
            # the exception does not say which. INFO, because the default log
            # keeps it and it is not a reason for alarm.
            _logger.info(
                "OAuth refresh for %s failed while connecting or sending "
                "(%s); whether the request reached the server is unknown.",
                credential_fingerprint(credentials)[:19],
                what,
            )
        return RefreshOutcome(None, "transient", offline=offline)
    except Exception as e:
        # The request went out and no usable reply came back: a timeout or
        # reset while waiting, or a reply that could not be read. The type
        # name only: a decode error's repr holds the reply bytes.
        _logger.debug("OAuth refresh failed: %s", type(e).__name__)
        _warn_grant_fate_unknown(credentials, type(e).__name__)
        _logger.info(
            "Refresh POST for account %s: failed (transient): %s in %.1f s",
            slot, _transient_cause(e), time.monotonic() - started,
        )
        return RefreshOutcome(None, "transient")


def _transient_cause(e: Exception) -> str:
    """Log-safe cause of a transient refresh failure: never the body or ``str(e)``.

    Header values are server-controlled, so only a safe character set is kept
    (a folded header can carry CR/LF and would forge a log line) and capped.
    """
    if not isinstance(e, urllib.error.HTTPError):
        return type(e).__name__
    parts = [f"HTTP {e.code}"]
    headers = e.headers or {}  # None when the error was built without hdrs
    for name in ("retry-after", "x-request-id"):
        raw = str(headers.get(name) or "")
        value = "".join(c for c in raw if c.isascii() and (c.isalnum() or c in " ._:-"))[:64].strip()
        if value:
            parts.append(f"{name}={value}")
    return ", ".join(parts)


def _warn_grant_fate_unknown(credentials: str, what: str) -> None:
    """Log a refresh that went out and came back without a verdict on the grant.

    The outcome stays ``transient``: a retry is the only move either way. But
    a timeout, a reset or a server error is not proof that nothing was spent,
    and if the server did rotate the grant, the next refresh of these same
    bytes gets invalid_grant. WARNING is a level the default log keeps, so
    that later strike can be traced back to this exchange.

    This module is not told which account it serves, so the line carries the
    head of the credential fingerprint ("sha256:" and 12 hex digits): the
    value the usage store writes as ``struckFingerprint``. ``what`` is a
    status or an exception type name, never a repr: a decode error's repr is
    the reply body, and a reply body can hold tokens.
    """
    _logger.warning(
        "OAuth refresh for %s got no usable reply (%s). The refresh token "
        "on disk may now be spent; if the next refresh fails with "
        "invalid_grant, re-run `cswap --add-account` after logging in.",
        credential_fingerprint(credentials)[:19],
        what,
    )


def _parse_token_account(resp_data: dict) -> dict | None:
    """Extract the optional account identity from a token-endpoint response.

    The refresh grant's response body may carry ``account`` / ``organization``
    objects naming who the rotated token belongs to (Claude Code surfaces the
    same fields as ``tokenAccount``). Absent in some responses — never rely on
    it, but never discard it either. Same strict boundary as
    ``fetch_oauth_profile``: usable identity requires a non-empty string
    ``account.uuid`` (consumers backfill and compare by uuid), optional
    fields are normalized to str-or-None, and anything malformed is None —
    this identity is opportunistic and must never break the refresh that
    carried it.
    """
    account = resp_data.get("account")
    if not isinstance(account, dict):
        return None
    uuid = account.get("uuid")
    if not isinstance(uuid, str) or not uuid.strip():
        return None
    email = account.get("email_address")
    organization = resp_data.get("organization")
    org_uuid = organization.get("uuid") if isinstance(organization, dict) else None
    return {
        "uuid": uuid.strip(),
        "email": email if isinstance(email, str) else None,
        "organizationUuid": org_uuid if isinstance(org_uuid, str) else None,
    }


TIER_KEYS = ("subscriptionType", "rateLimitTier", "subscriptionTypeSource", "subscriptionTypeVerifiedAt")


def equal_but_tier(a: str, b: str) -> bool:
    """Whether two blobs are byte-equal or differ only in the tier keys under ``claudeAiOauth``.

    Unparseable content (or no ``claudeAiOauth`` object) is equal only byte for byte.
    """
    if a == b:
        return True
    try:
        pair = [json.loads(x) for x in (a, b)]
        for data in pair:
            data["claudeAiOauth"] = {k: v for k, v in data["claudeAiOauth"].items() if k not in TIER_KEYS}
        return pair[0] == pair[1]
    except Exception:
        return False


def carry_tier(credentials: str, *donors: str) -> str:
    """Give a blob with no ``subscriptionType`` the tier of the first donor blob that has one.

    The donor's source and verifiedAt travel with its tier, so a Claude Code sourced donor keeps its source.
    Pure, no request, never raises: it runs under the credential locks and
    right after a grant POST, where a failure must not cost the successor.
    """
    try:
        data = json.loads(credentials)
        blob = data["claudeAiOauth"]
        if blob.get("subscriptionType") is None:
            for donor in donors:
                tier = extract_oauth_data(donor) or {}
                if tier.get("subscriptionType") is not None:
                    blob.update({k: tier[k] for k in TIER_KEYS if k in tier})
                    return json.dumps(data)
    except Exception as e:
        _logger.debug("Tier carry skipped: %r", e)
    return credentials


def fill_missing_tier(credentials: str) -> str:
    """Fill a blob's tier from the slot's own profile and stamp it ``sign_in``.

    Claude Code fills the tier only from ``GET /api/oauth/profile`` inside its
    own token refresh, which cswap's refreshes pre-empt; without it it shows
    "Claude API" and can hide /remote-control. It also fetches that profile for
    a blob with a ``subscriptionType`` and no source, and through the pin the
    profile is the PINNED account's: the stamp keeps that tier off the slot.
    So does source ``profile``, CC's own writer (cswap never writes it): a login
    CC completed under a pin saved the pinned account's tier. A blob with any
    other source and a ``rateLimitTier`` is returned as is, with no
    request, and so is any failure or an organization type with no
    ``subscriptionType`` mapping. One network request: never call it between
    a grant POST and the successor's persist, or under a lock.
    """
    try:
        data = json.loads(credentials)
        blob = data["claudeAiOauth"]
        source = blob.get("subscriptionTypeSource")
        if source and source != "profile" and blob.get("rateLimitTier") is not None:
            return credentials
        profile = fetch_oauth_profile(blob["accessToken"]) or {}
        if "subscriptionType" not in profile:
            return credentials
        blob.pop("rateLimitTier", None)  # the old tier is not this profile's
        blob.update({k: profile[k] for k in ("subscriptionType", "rateLimitTier") if k in profile})
        # No verifiedAt: CC's own sign_in writer stores none and its save helpers drop it.
        blob["subscriptionTypeSource"] = "sign_in"
        return json.dumps(data)
    except Exception as e:
        _logger.debug("Tier fill skipped: %r", e)
        return credentials


def refresh_oauth_credentials(
    credentials: str, slot: str | None = None
) -> str | None:
    """Refresh an OAuth access token; None on any failure (see RefreshOutcome)."""
    return try_refresh_oauth_credentials(credentials, slot=slot).credentials


def fetch_oauth_profile(access_token: str) -> dict | None:
    """Resolve an OAuth access token to its account identity, or None.

    ``GET /api/oauth/profile`` answers the one question the credential bytes
    can't: *whose* token is this. Returns ``{"uuid", "email",
    "organizationUuid"}`` (plus ``"subscriptionType"`` / ``"rateLimitTier"``
    when the response names them) or None on any failure — callers treat None as
    "unresolvable", never as an error. The identity oracle is strictly
    advisory (a switch proceeds pre-fix on None), so the boundary is strict
    the other way: a response counts as resolved only when it carries a
    non-empty string ``account.uuid`` — a response without a usable uuid,
    including a schema change that renames it, is None, keeping that drift
    on the fail-open path rather than silently degrading switches.
    ``email``/``organizationUuid`` are optional (str-or-None); a uuid-only
    response *does* resolve, and classification decides whether such partial
    evidence is sufficient for each decision. Must not be called while any
    credential/config lock is held (network under locks is forbidden).
    """
    url = "https://api.anthropic.com/api/oauth/profile"
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "claude-swap/1.0",
    }
    req = bearer_request(url, access_token, headers)
    try:
        with open_no_redirect(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            # Evidence, not proof: the live access token can't authenticate.
            # A freshly rotated own-credential would carry a fresh token, but
            # this also fires benignly (family rotated, then the access token
            # expired on an idle machine). Log-file only — the caller falls
            # back to pre-fix behavior and the user sees nothing.
            _logger.warning(
                "OAuth profile returned 401; the caller proceeds without it "
                "(pre-fix behavior)."
            )
        else:
            _logger.debug("OAuth profile fetch failed: %r", e)
        return None
    except Exception as e:
        _logger.debug("OAuth profile fetch failed: %r", e)
        return None
    account = data.get("account") if isinstance(data, dict) else None
    if not isinstance(account, dict):
        _logger.debug("OAuth profile response missing account object")
        return None
    uuid = account.get("uuid")
    if not isinstance(uuid, str) or not uuid.strip():
        _logger.debug("OAuth profile response missing account.uuid")
        return None
    email = account.get("email")
    organization = data.get("organization")
    org_uuid = organization.get("uuid") if isinstance(organization, dict) else None
    profile = {
        "uuid": uuid.strip(),
        "email": email if isinstance(email, str) else None,
        "organizationUuid": org_uuid if isinstance(org_uuid, str) else None,
    }
    # Optional, present only when the response names them: the blob's tier fields.
    if isinstance(organization, dict):
        subscription = _SUBSCRIPTION_BY_ORG_TYPE.get(str(organization.get("organization_type")))
        if subscription:
            profile["subscriptionType"] = subscription
        tier = organization.get("rate_limit_tier")
        if isinstance(tier, str) and tier:
            profile["rateLimitTier"] = tier
    return profile


def probe_oauth_profile_live(access_token: str, timeout_s: float = 5.0) -> bool | None:
    """Is this access token still accepted by the API, right now?

    Same endpoint as ``fetch_oauth_profile``, but that oracle deliberately
    collapses every failure to ``None`` ("unresolvable, proceed as before") —
    exactly wrong for a caller who needs to tell "this credential is dead"
    (401: the server itself rejected it) from "no answer either way"
    (timeout, connection error, 5xx). Returns ``True`` (live), ``False``
    (dead — a 401), or ``None`` (transport failure — no verdict). Must not be
    called while any credential/config lock is held (network under locks is
    forbidden).
    """
    url = "https://api.anthropic.com/api/oauth/profile"
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "claude-swap/1.0",
    }
    req = bearer_request(url, access_token, headers)
    try:
        with open_no_redirect(req, timeout=timeout_s) as resp:
            resp.read()
        return True
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return False
        _logger.debug("OAuth profile liveness probe failed: %r", e)
        return None
    except Exception as e:
        _logger.debug("OAuth profile liveness probe failed: %r", e)
        return None


def build_token_status(credentials: str) -> str | None:
    """Return a short debug summary of stored OAuth token state."""
    oauth = extract_oauth_data(credentials)
    if not oauth:
        return None

    has_refresh_token = bool(oauth.get("refreshToken"))
    expires_at = oauth.get("expiresAt")
    refresh_str = "yes" if has_refresh_token else "no"

    if not isinstance(expires_at, (int, float)):
        return f"oauth: unknown expiry, refresh token {refresh_str}"

    expires_utc = datetime.fromtimestamp(expires_at / 1000, tz=timezone.utc)
    state = "expired" if is_oauth_token_expired(expires_at) else "fresh"
    countdown, clock = format_reset(expires_utc.isoformat())
    return f"oauth: {state}, refresh token {refresh_str}, expires {clock} in {countdown}"


def format_reset(resets_at: str) -> tuple[str, str]:
    """Return (countdown, clock) for a reset time in local time."""
    reset_utc = datetime.fromisoformat(resets_at)
    now = datetime.now(timezone.utc)
    return format_countdown((reset_utc - now).total_seconds()), reset_clock_string(reset_utc, now)


def format_countdown(seconds: float) -> str:
    """``"5d 12h"`` / ``"1h 59m"`` / ``"45m"``: the grammar of every countdown shown."""
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def reset_clock_string(reset_utc: datetime, now_utc: datetime) -> str:
    """Absolute reset time in local time: "20:39" same-day, else "Jul 5 08:59"."""
    reset_local = reset_utc.astimezone()
    now_local = now_utc.astimezone()
    if reset_local.date() == now_local.date():
        return reset_local.strftime("%H:%M")
    day = str(reset_local.day)
    return reset_local.strftime(f"%b {day} %H:%M")


def fresh_reset_strings(window: dict) -> tuple[str, str] | None:
    """``(countdown, clock)`` for one usage window, or None when unknown.

    Recomputed from ``resets_at`` at render time: the strings cached at fetch
    time drift as the measurement ages (a countdown frozen 2h ago overstates
    the remaining wait by those 2h, and a same-day "15:30" clock silently
    starts meaning yesterday). Entries persisted without ``resets_at`` fall
    back to the fetch-time strings — stale beats blank.
    """
    resets_at = window.get("resets_at")
    if resets_at:
        try:
            return format_reset(resets_at)
        except (ValueError, TypeError):
            pass  # unparseable cached value — fall back below
    if "clock" in window:
        return window.get("countdown", "?"), window["clock"]
    return None


def window_reset_passed(window: dict | None, now: float | None = None) -> bool:
    """Whether a usage window's recorded reset has come.

    From then on the stored percentage describes a window that has ended, so
    the human views print no figure for it. Claude Code 2.1.332 applies the
    same test to the windows it holds: one is kept only while ``resets_at``
    lies ahead. A window whose ``resets_at`` is missing or unreadable has not
    passed one; ``format_reset`` reads exactly the values this accepts, so a
    passed window always has a clock to print.
    """
    if not isinstance(window, dict) or not window.get("resets_at"):
        return False
    now_utc = (
        datetime.now(timezone.utc)
        if now is None
        else datetime.fromtimestamp(now, tz=timezone.utc)
    )
    try:
        return datetime.fromisoformat(window["resets_at"]) <= now_utc
    except (ValueError, TypeError):
        return False


def request_usage_data(
    access_token: str, *, request_log: bool = False, slot: str | None = None
) -> dict:
    """Request raw utilization data from the Anthropic usage API.

    ``request_log`` logs one INFO line for the request (see
    :func:`_log_usage_request`); ``slot`` is the account number it names."""
    url = "https://api.anthropic.com/api/oauth/usage"
    headers = {
        "anthropic-beta": OAUTH_BETA_HEADER,
        "User-Agent": "claude-swap/1.0",
    }
    req = bearer_request(url, access_token, headers)
    outcome, resp_headers = "?", None
    try:
        with open_no_redirect(req, timeout=5) as resp:
            resp_headers = resp.headers
            data = json.loads(resp.read().decode())
        outcome = "http-200"
        return data
    except Exception as e:
        resp_headers = getattr(e, "headers", resp_headers)
        outcome = f"http-{e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
        raise
    finally:
        if request_log:
            try:
                _log_usage_request(access_token, outcome, resp_headers, slot)
            except Exception:  # a log line must never replace the result or the HTTPError
                pass


def _log_safe(value) -> str:
    """A server-controlled header value made safe for one log line: ASCII only
    (a folded header can carry CR/LF and would forge a line), what an id or a
    number needs, capped."""
    keep = (c for c in str(value or "") if c.isascii() and (c.isalnum() or c in " ._:-"))
    return "".join(keep)[:64].strip()


def _log_usage_request(
    access_token: str, outcome: str, headers, slot: str | None
) -> None:
    """One INFO line per usage request, success or not, so a block can be
    traced to the token, slot and process that spent the budget. The token
    appears only as a 12-hex sha256 prefix of the access token; no email, so
    the line is paste-safe. No body is read: a 429 adds its Retry-After only."""
    headers = headers or {}
    tag = hashlib.sha256(access_token.encode()).hexdigest()[:12]
    argv0 = os.path.basename(sys.argv[0]) if sys.argv else ""
    at = f" slot {slot}" if slot is not None else ""
    parts = [f"Usage request: {outcome} token {tag}{at} pid {os.getpid()} ({argv0 or '?'})"]
    for name in ("request-id", "x-request-id", "cf-ray"):
        if value := _log_safe(headers.get(name)):
            parts.append(f"{name} {value}")
    if outcome == "http-429":
        if value := _log_safe(headers.get("Retry-After")):
            parts.append(f"retry-after {value}")
    _logger.info(" ".join(parts))


def is_setup_token(oauth: dict | None) -> bool:
    """Whether an OAuth payload is an inference-only setup-token.

    ``claude setup-token`` issues a long-lived access token with no refresh
    token and only the ``user:inference`` scope. The usage endpoint needs
    ``user:profile``, so it never answers such a token: its usage is read
    from response headers instead (see :func:`request_usage_via_probe`), or
    not at all.
    """
    if not isinstance(oauth, dict) or oauth.get("refreshToken"):
        return False
    scopes = oauth.get("scopes")
    return isinstance(scopes, list) and set(scopes) == set(SETUP_TOKEN_SCOPES)


# Marks a usage dict read from rate-limit headers (``usage["source"]``). The
# headers can omit a window the endpoint reports, so such a reading gates
# decisions only when it is complete (see :func:`relevant_windows`).
USAGE_SOURCE_HEADERS = "headers"

# Unified rate-limit header prefix → usage API window key.
_UNIFIED_WINDOWS = (("5h", "five_hour"), ("7d", "seven_day"))
# Per-model weekly buckets in the unified headers, by header prefix: the model
# display name the usage API's ``weekly_scoped`` limits use, so
# ``autoswitch.model`` matches them the same way, and the representative claim
# the headers give when that bucket is the limit their status is about.
# ``7d_oi`` is Fable's weekly window; Claude Code 2.1.322 labels its claim the
# "Fable limit".
_UNIFIED_SCOPED_WINDOWS = {"7d_oi": ("Fable", "seven_day_overage_included")}


def _unified_window(headers, prefix: str) -> tuple[float, str | None] | None:
    """``(utilization %, resets_at ISO)`` of one unified header window, or None
    when its utilization is missing or unusable (a missing reset only drops
    ``resets_at``)."""
    base = f"anthropic-ratelimit-unified-{prefix}"
    try:
        fraction = float(headers.get(f"{base}-utilization"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fraction) or fraction < 0:
        return None
    return round(fraction * 100, 2), _epoch_header_iso(headers.get(f"{base}-reset"))


def _unified_window_present(headers, prefix: str) -> bool:
    """Whether any ``anthropic-ratelimit-unified-<prefix>-*`` header is sent."""
    start = f"anthropic-ratelimit-unified-{prefix}-"
    return any(k.lower().startswith(start) for k in headers.keys())


def _epoch_header_iso(raw) -> str | None:
    """An epoch-seconds header value as ISO 8601, or None when unusable."""
    try:
        ts = float(raw)
        if math.isfinite(ts) and ts > 0:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def parse_unified_ratelimit_headers(headers) -> dict:
    """Map ``anthropic-ratelimit-unified-*`` response headers to the raw usage
    API shape, so :func:`build_usage_result` normalizes them unchanged.

    ``-utilization`` is a 0-1 fraction (the API's ``utilization`` is a
    percentage) and ``-reset`` is epoch seconds (the API's ``resets_at`` is
    ISO 8601). A 5h or 7d window with no header at all is left out; one whose
    headers are present without a usable utilization is kept so
    :func:`build_usage_result` rejects it.
    Fable's ``7d_oi`` bucket becomes a ``weekly_scoped`` limit named "Fable";
    the headers carry no other per-model window and no ``extra_usage``.
    A ``rejected`` unified status adds a ``rejected`` entry (see
    :func:`request_usage_via_probe`).
    """
    data: dict = {}
    for prefix, key in _UNIFIED_WINDOWS:
        window = _unified_window(headers, prefix)
        if window is None:
            if _unified_window_present(headers, prefix):
                data[key] = {"utilization": math.nan}  # unusable: fail the reading
            continue
        pct, resets_at = window
        data[key] = {"utilization": pct}
        if resets_at:
            data[key]["resets_at"] = resets_at
    limits = [
        _scoped_limit(name, *window)
        for prefix, (name, _claim) in _UNIFIED_SCOPED_WINDOWS.items()
        if (window := _unified_window(headers, prefix)) is not None
    ]
    if limits:
        data["limits"] = limits
    if headers.get("anthropic-ratelimit-unified-status") == "rejected":
        data["rejected"] = {
            "resets_at": _epoch_header_iso(
                headers.get("anthropic-ratelimit-unified-reset")
            ),
        }
    return data


def _scoped_limit(
    name: str,
    pct: float,
    resets_at: str | None = None,
    probe_after: str | None = None,
) -> dict:
    """One per-model weekly limit in the usage API's ``limits`` shape.

    ``probe_after`` is the header probe's own addition, for a bucket it read
    as spent (see :func:`_scoped_limit_from_headers`).
    """
    limit: dict = {
        "kind": "weekly_scoped",
        "scope": {"model": {"display_name": name}},
        "percent": pct,
    }
    if resets_at:
        limit["resets_at"] = resets_at
    if probe_after:
        limit["probe_after"] = probe_after
    return limit


def request_usage_via_probe(access_token: str) -> dict:
    """Read utilization from the rate-limit headers of a minimal model request.

    Every ``/v1/messages`` response carries the account's unified 5h/7d
    utilization, and inference is the one thing a setup-token may do. The
    request asks for a single Haiku output token. Returns the raw usage API
    shape (possibly empty) from :func:`parse_unified_ratelimit_headers`.
    Per-model weekly buckets (Fable's) are not in it: they are only reported
    on that model's own responses, see :func:`_add_scoped_limits`.

    A 429 carrying ``anthropic-ratelimit-unified-status: rejected`` is the
    account confirming its quota refuses inference, whatever the utilization
    numbers say (a per-model or overage limit can bind below 100% on 5h/7d),
    so it is returned as a reading with a ``rejected`` entry rather than
    raised: ``{"retry_after_s": Retry-After or None, "resets_at": when the
    refusal ends — now + Retry-After, else the unified reset header, else
    None}``. A bare 429 (no rejected status) proves no exhaustion and
    re-raises like any other error, so it stays an ``http-429`` failure
    with its Retry-After.
    """
    try:
        with open_no_redirect(
            _probe_request(access_token, USAGE_PROBE_MODEL), timeout=10
        ) as resp:
            return parse_unified_ratelimit_headers(resp.headers)
    except urllib.error.HTTPError as e:
        data = parse_unified_ratelimit_headers(e.headers) if e.headers else {}
        if e.code != 429 or "rejected" not in data:
            raise
        _kind, retry_after = _classify_usage_error(e)
        rejected = data["rejected"]
        if retry_after is not None:
            rejected["resets_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=retry_after)
            ).isoformat()
        rejected["retry_after_s"] = retry_after
        data["rejected"] = rejected
        return data


def _probe_request(access_token: str, model: str) -> urllib.request.Request:
    """A 1-output-token ``/v1/messages`` request to ``model``."""
    body = json.dumps({
        "model": model,
        "max_tokens": 1,
        "system": USAGE_PROBE_SYSTEM,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    headers = {
        "anthropic-beta": OAUTH_BETA_HEADER,
        "anthropic-version": USAGE_PROBE_API_VERSION,
        "Content-Type": "application/json",
        "User-Agent": "claude-swap/1.0",
    }
    return bearer_request(
        USAGE_PROBE_URL, access_token, headers, data=body, method="POST"
    )


def _add_scoped_limits(
    data: dict, access_token: str, last_usage: dict | None
) -> None:
    """Add to ``data`` each per-model weekly bucket the main probe lacks.

    The unified headers report such a bucket (Fable's) only on that model's
    own responses, so each of :data:`USAGE_PROBE_SCOPED_MODELS` costs one
    more 1-token request per poll (:func:`_probe_scoped_limit`). Only the
    per-model ``limits`` are taken from it: the 5h/7d windows and any
    account-level rejection stay the main probe's, since one model's limit
    refusing says nothing about the others.

    No request is sent for a bucket:

    - the main response already carries;
    - whose row in ``last_usage`` (the stored reading) is still paused
      (``poll_policy.scoped_probe_paused``): it was read as spent, and that
      row is carried into this reading as it is;
    - when the main probe says ``rejected``, refused or served: the account
      is past a limit of its own, and a second request only adds load or
      spends usage credits.
    """
    limits = list(data.get("limits") or [])
    have = {
        ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        for lim in limits if isinstance(lim, dict)
    }
    now = datetime.now(timezone.utc)
    for model, prefix in USAGE_PROBE_SCOPED_MODELS.items():
        name, _claim = _UNIFIED_SCOPED_WINDOWS[prefix]
        if name in have:
            continue
        limit = _paused_scoped_limit(last_usage, name, now)
        if limit is not None:
            _logger.debug(
                "Scoped usage probe (%s) paused until %s: keeping the stored row",
                model, limit["probe_after"],
            )
        elif "rejected" not in data:
            limit = _probe_scoped_limit(access_token, model, prefix, now)
        if limit is not None:
            have.add(name)
            limits.append(limit)
    if limits:
        data["limits"] = limits


def _paused_scoped_limit(
    last_usage: dict | None, name: str, now: datetime
) -> dict | None:
    """The stored row for bucket ``name`` as a raw limit while its probe is
    paused, else None. A row whose reset cannot be read is not kept."""
    from claude_swap import poll_policy  # it imports this module

    rows = last_usage.get("scoped") if isinstance(last_usage, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not (
            isinstance(row, dict)
            and row.get("name") == name
            and isinstance(row.get("pct"), (int, float))
            and poll_policy.scoped_probe_paused(row, now.timestamp())
        ):
            continue
        resets_at = row.get("resets_at")
        try:
            if resets_at:
                format_reset(resets_at)
        except (ValueError, TypeError):
            return None
        return _scoped_limit(name, float(row["pct"]), resets_at, row["probe_after"])
    return None


def _probe_scoped_limit(
    access_token: str, model: str, prefix: str, now: datetime
) -> dict | None:
    """One 1-token request to ``model``, read as its weekly bucket.

    A served response, and a 429 with ``anthropic-ratelimit-unified-status:
    rejected``, both describe the bucket
    (:func:`_scoped_limit_from_headers`). Anything else (a bare 429, no
    access to the model, a network error) says nothing about it: None.
    """
    try:
        with open_no_redirect(
            _probe_request(access_token, model), timeout=10
        ) as resp:
            return _scoped_limit_from_headers(resp.headers, prefix, None, now)
    except urllib.error.HTTPError as e:
        refused = (
            e.code == 429 and e.headers
            and e.headers.get("anthropic-ratelimit-unified-status") == "rejected"
        )
        if not refused:
            _logger.debug("Scoped usage probe (%s) failed: HTTP %s", model, e.code)
            return None
        _kind, retry_after = _classify_usage_error(e)
        return _scoped_limit_from_headers(e.headers, prefix, retry_after, now)
    except Exception as e:
        _logger.debug("Scoped usage probe (%s) failed: %r", model, e)
        return None


def _scoped_limit_from_headers(
    headers, prefix: str, retry_after_s: float | None, now: datetime
) -> dict | None:
    """The per-model bucket a scoped probe's response reports, or None when
    it reports none.

    The bucket is spent when the response's unified status is ``rejected``
    for it, when the bucket's own ``-status`` is, or when its utilization is
    at 100%. As Claude Code 2.1.322 reads these headers: a served response
    whose unified status is ``rejected`` (with an overage status of
    ``allowed`` or ``allowed_warning``) ran on usage credits, and a bucket
    status of ``rejected`` means "at or past its limit", which alone does
    not say requests are refused. So whichever way the next request would
    go, refused or billed to credits, a spent bucket:

    - reads as at least 100%, whatever its utilization header says (a
      refusal can bind below it, or arrive without one);
    - resets at the bucket's own reset, else at the unified reset when the
      unified status is what marked it;
    - carries ``probe_after``, before which no request is sent for it again
      (``poll_policy.scoped_probe_after``). A refusal's Retry-After moves
      only that deadline: as the row's reset it would end before the bucket
      does, and a display that rolls a passed weekly reset forward would
      then show a spent bucket as empty.

    The unified status is for this bucket only when its representative
    claim names it, or when the response carries no claim. One that names
    another limit (the 5h window filling after the main probe was served,
    the usage credits running out) is not this bucket's, which is then read
    from its own headers alone. The two mistakes are not equal: a bucket
    wrongly read as spent stays so until ``probe_after``, while one wrongly
    read as having room costs a request that the next poll corrects.
    """
    from claude_swap import poll_policy  # it imports this module

    name, claim = _UNIFIED_SCOPED_WINDOWS[prefix]
    base = f"anthropic-ratelimit-unified-{prefix}"
    window = _unified_window(headers, prefix)
    pct = window[0] if window else None
    resets_at = _epoch_header_iso(headers.get(f"{base}-reset"))
    past_limit = (
        headers.get("anthropic-ratelimit-unified-status") == "rejected"
        and headers.get("anthropic-ratelimit-unified-representative-claim")
        in (None, claim)
    )
    spent = (
        past_limit
        or headers.get(f"{base}-status") == "rejected"
        or (pct is not None and pct >= 100.0)
    )
    if not spent:
        return None if pct is None else _scoped_limit(name, pct, resets_at)
    if not past_limit:
        retry_after_s = None  # the Retry-After of another limit's refusal
    elif not resets_at:
        resets_at = _epoch_header_iso(
            headers.get("anthropic-ratelimit-unified-reset")
        )
    until = poll_policy.scoped_probe_after(now.timestamp(), resets_at, retry_after_s)
    return _scoped_limit(
        name,
        max(pct or 0.0, 100.0),
        resets_at,
        datetime.fromtimestamp(until, tz=timezone.utc).isoformat(),
    )


def _usage_from_probe(
    access_token: str,
    context: str,
    scoped_probe: bool = False,
    last_usage: dict | None = None,
) -> "UsageOutcome":
    """Usage from the header probe, classified like an endpoint fetch.

    ``scoped_probe`` (``usage.fableProbe``) adds the per-model weekly
    buckets, each from a request of its own unless ``last_usage``, the
    account's stored reading, shows that bucket as spent (see
    :func:`_add_scoped_limits`).

    The result is marked ``source: headers`` and keeps the probe's
    ``rejected`` entry, so a refused probe is stored (and decided on) as an
    account at its limit until the refusal ends, never as a healthy reading.
    That rejection outranks a window that fails to normalise: instead of
    failing as ``bad-response``, the reading then keeps ``rejected`` and
    drops the account's windows, readable ones included. Per-model rows are
    not among those and stay.
    """
    try:
        data = request_usage_via_probe(access_token)
        if scoped_probe:
            _add_scoped_limits(data, access_token, last_usage)
    except Exception as e:
        kind, retry_after = _classify_usage_error(e)
        cause = kind if retry_after is None else f"{kind}, retry-after {retry_after:.0f}s"
        _logger.warning("Usage header probe failed %s: %s", context, cause)
        _logger.debug("Usage header probe failure detail %s: %r", context, e)
        return UsageOutcome(None, error=kind, retry_after_s=retry_after)
    try:
        usage = build_usage_result(data) or {}
    except Exception as e:
        kind, _ = _classify_usage_error(e)
        _logger.debug("Usage header probe failure detail %s: %r", context, e)
        if not (isinstance(e, _InvalidUsageResponse) and "rejected" in data):
            _logger.warning("Usage header probe failed %s: %s", context, kind)
            return UsageOutcome(None, error=kind)
        # A rejection outranks its unreadable windows: the refusal and its
        # Retry-After are kept, so the account stays at its limit. So are
        # the per-model rows: a paused one dropped here would be asked about
        # again as soon as the refusal ends.
        _logger.warning(
            "Usage header probe %s: %s, keeping the rejection", context, kind
        )
        usage = build_usage_result({"limits": data.get("limits")}) or {}
    if "rejected" in data:
        usage["rejected"] = data["rejected"]
        _logger.warning(
            "Usage header probe %s: request rejected (retry-after %s)",
            context, data["rejected"].get("retry_after_s"),
        )
    if not usage:
        _logger.warning(
            "Usage header probe %s: response carried no rate-limit headers",
            context,
        )
        return UsageOutcome(None, error="bad-response")
    usage["source"] = USAGE_SOURCE_HEADERS
    return UsageOutcome(usage)


class _InvalidUsageResponse(ValueError):
    """A reported window that cannot be read as a measurement (``bad-response``)."""


def _reported_window(data: dict, key: str) -> dict | None:
    """The raw ``five_hour``/``seven_day`` window, or None when absent.

    Absent means missing or ``null``: from the usage endpoint, a limit the
    account does not have (a verified Ultra account reports ``five_hour:
    null``); from the header probe, a window it did not carry. ``{}`` counts
    as absent too, a compatibility exception for the falsy check this
    replaces. Any other non-object value is a malformed response.
    """
    if key not in data or data[key] is None:
        return None
    window = data[key]
    if isinstance(window, dict):
        return window if window else None
    raise _InvalidUsageResponse(f"{key} must be an object or null")


def _window_entry(key: str, window: dict) -> dict:
    """Normalise one reported window to ``{"pct", "resets_at", ...}``.

    ``utilization: null`` (allowed by Claude Code's usage schema) keeps the
    window with ``pct`` None, unavailable rather than zero, and any
    ``resets_at``. A missing, boolean, string, non-finite or negative
    ``utilization`` raises ``_InvalidUsageResponse``: dropping the window
    would let the other one pass as a complete reading.
    """
    if "utilization" not in window:
        raise _InvalidUsageResponse(f"{key}.utilization is missing")
    pct = window["utilization"]
    if pct is not None:
        try:
            valid = (
                isinstance(pct, (int, float))
                and not isinstance(pct, bool)
                and math.isfinite(pct)
                and pct >= 0
            )
        except OverflowError:
            valid = False
        if not valid:
            raise _InvalidUsageResponse(
                f"{key}.utilization must be null or a finite non-negative number"
            )
    entry: dict = {"pct": pct}
    if window.get("resets_at"):
        entry["resets_at"] = window["resets_at"]
        entry["countdown"], entry["clock"] = format_reset(window["resets_at"])
    return entry


def _classify_usage_error(e: Exception) -> tuple[str, float | None]:
    """Map a usage-fetch exception to ``(kind, retry_after_s)``.

    ``kind`` is a short stable token for logs and backoff decisions
    (``"http-429"``, ``"timeout"``, ``"tls-cert"``, ``"network"``,
    ``"bad-response"``, ``"oauth_not_allowed_for_organization"`` (a 403 whose
    body says so), or the exception type name as a fallback).
    ``retry_after_s`` is the parsed ``Retry-After`` header when the server sent
    one (seconds form only — the HTTP-date form is rare enough to ignore).
    """
    if isinstance(e, urllib.error.HTTPError):
        retry_after = None
        raw = e.headers.get("Retry-After") if e.headers else None
        if raw:
            try:
                retry_after = max(0.0, float(raw.strip()))
            except ValueError:
                pass
        if e.code == 403:
            # The org-policy 403 (a lapsed plan) names its cause only in the
            # body, so it is the one status whose body is read. This runs
            # inside `except` handlers: it must never raise.
            try:
                code = json.loads(e.read(4096))["error"]["details"]["error_code"]
            except Exception:
                code = None
            if code == "oauth_not_allowed_for_organization":
                return code, retry_after
        return f"http-{e.code}", retry_after
    if isinstance(e, TimeoutError):  # socket.timeout is an alias since 3.10
        return "timeout", None
    if isinstance(e, urllib.error.URLError):
        if isinstance(e.reason, TimeoutError):
            return "timeout", None
        # A certificate the client refused (an untrusted chain, a name that
        # does not match, an expired one) is not an unreachable host: the
        # repair is trust or the clock, so it gets its own kind. Measured on
        # macOS against a local server, with truststore 0.10.4 and with stdlib
        # ssl: all three raise this class, SSL_CERT_FILE adds a CA on both
        # paths, and NODE_EXTRA_CA_CERTS, which Claude Code 2.1.322 honours,
        # does not. Other TLS failures (a plaintext port) stay "network".
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            return "tls-cert", None
        return "network", None
    if isinstance(e, (json.JSONDecodeError, _InvalidUsageResponse)):
        return "bad-response", None
    return type(e).__name__, None


def _log_usage_failure(
    context: str, e: Exception, kind: str, retry_after_s: float | None = None
) -> None:
    """One WARNING line with the cause so it lands in the default log file
    (issue #85 was undiagnosable with failures swallowed at DEBUG); the full
    exception repr stays at DEBUG. The line is what users paste into public
    issues, so ``context`` must not carry the email, and the server's
    Retry-After rides along when present (it answers the backoff-tuning
    question without a second ask)."""
    where = f" {context}" if context else ""
    cause = kind if retry_after_s is None else f"{kind}, retry-after {retry_after_s:.0f}s"
    if kind == "http-429":
        # Whether the budget counts per access token or per account depends
        # on the org's 429 regime (both measured; see poll_policy), so the
        # message stays scope-neutral. Under the account-scoped regime
        # re-authenticating does not clear a block, and two machines holding
        # different tokens for one account still compete for one budget —
        # cumulative polling across surfaces and machines can saturate it,
        # and backoff plus the adaptive cadence are the recovery.
        cause += " (usage-endpoint budget reached; backing off)"
    _logger.warning("Usage fetch failed%s: %s", where, cause)
    _logger.debug("Usage fetch failure detail%s: %r", where, e)



def build_usage_result(data: dict) -> dict | None:
    """Normalize raw usage API data into the structure used by the CLI.

    ``five_hour``/``seven_day`` go through :func:`_reported_window` and
    :func:`_window_entry`: an absent window stays absent, ``utilization:
    null`` keeps the window with ``pct`` None, and a malformed one fails
    the whole fetch as ``bad-response`` (a refused header probe keeps its
    rejection instead, see :func:`_usage_from_probe`).
    """
    _logger.debug("Usage API response: %s", json.dumps(data, indent=2))

    result = {}

    for key in ("five_hour", "seven_day"):
        window = _reported_window(data, key)
        if window is not None:
            result[key] = _window_entry(key, window)

    eu = data.get("extra_usage")
    if eu and eu.get("is_enabled"):
        # Claude Code returns nullable used_credits, monthly_limit, and utilization
        # (monthly_limit=None = unlimited). All three are needed to render the spend
        # line, so when any is null skip just the spend entry; five_hour/seven_day
        # go through unchanged.
        used_credits = eu.get("used_credits")
        monthly_limit = eu.get("monthly_limit")
        utilization = eu.get("utilization")
        if used_credits is not None and monthly_limit is not None and utilization is not None:
            try:
                spend_entry: dict = {
                    "used": float(used_credits) / 100,
                    "limit": float(monthly_limit) / 100,
                    "pct": float(utilization),
                    "currency": eu.get("currency", "USD"),
                }
                if eu.get("resets_at"):
                    spend_entry["resets_at"] = eu["resets_at"]
                    spend_entry["countdown"], spend_entry["clock"] = format_reset(eu["resets_at"])
                result["spend"] = spend_entry
            except (TypeError, ValueError) as e:
                _logger.debug("extra_usage parse failed: %r", e)

    # Per-model weekly limits live in the newer ``limits`` array as
    # ``weekly_scoped`` entries carrying a ``scope.model.display_name`` (e.g.
    # "Fable"). The legacy five_hour/seven_day keys above never expose these, so
    # surface each scoped window separately. Absent/older responses (no
    # ``limits``) simply yield no ``scoped`` key.
    limits = data.get("limits")
    if isinstance(limits, list):
        scoped: list[dict] = []
        for lim in limits:
            if not isinstance(lim, dict):
                continue
            scope = lim.get("scope")
            model = scope.get("model") if isinstance(scope, dict) else None
            name = model.get("display_name") if isinstance(model, dict) else None
            pct = lim.get("percent")
            if not name or not isinstance(pct, (int, float)):
                continue
            scoped_entry: dict = {"name": name, "pct": float(pct)}
            if lim.get("resets_at"):
                scoped_entry["resets_at"] = lim["resets_at"]
                scoped_entry["countdown"], scoped_entry["clock"] = format_reset(lim["resets_at"])
            if isinstance(lim.get("probe_after"), str):
                # Only the header probe sets it (see _scoped_limit_from_headers).
                scoped_entry["probe_after"] = lim["probe_after"]
            scoped.append(scoped_entry)
        if scoped:
            result["scoped"] = scoped

    return result if result else None


# Label of the 5-hour window as ``relevant_windows`` reports it. The only
# window that is NOT weekly: every consumer that treats the 5h window
# differently (``lines.window_line``, the TUI's per-row switch-line tick) keys
# on this constant, so the label is spelled in one place.
FIVE_HOUR_LABEL = "5h"


def five_hour_live(usage: dict | str | None) -> bool:
    """Whether the reading carries a RUNNING 5-hour window: a utilization above 0.

    An absent or null ``five_hour`` and the idle ``{0, resets_at: null}`` are
    "no running 5h window", and so is a ``{0, rolling resets_at}``. A reset
    time is not required: a running window whose reset the API withholds is
    still running. The plan name never decides this: the 5h window is being
    removed account by account.

    shortcut: a window that rounds to 0% on its first poll draws no 5h chip for
    one poll, upgrade when the API names a removed window.
    """
    window = usage.get("five_hour") if isinstance(usage, dict) else None
    pct = window.get("pct") if isinstance(window, dict) else None
    return isinstance(pct, (int, float)) and pct > 0


def display_usage(usage: dict | str | None) -> dict | str | None:
    """``usage`` with a 5h window that is not running left out, for the screens:
    no bar, chip or "resets" text is drawn for a window that is not running.
    A window reported without a figure (``pct`` None) is unknown, not idle: it stays."""
    if isinstance(usage, dict) and "five_hour" in usage and not five_hour_live(usage):
        window = usage["five_hour"]
        if not (isinstance(window, dict) and "pct" in window and window["pct"] is None):
            return {k: v for k, v in usage.items() if k != "five_hour"}
    return usage


_PLAN_BY_SUBSCRIPTION = {
    "pro": "Pro", "team": "Team", "enterprise": "Enterprise", "max": "Max",
}


def plan_label(subscription_type: object, rate_limit_tier: object) -> str:
    """The plan a stored credential names, for display only.

    Read from the blob's own ``subscriptionType`` / ``rateLimitTier`` and never
    a decision input. A tier naming max_20x or ultra reads "Ultra" (the 20x
    plan was renamed), max_5x reads "Max 5x"; else the subscription type's name;
    else whatever the blob says, as given; else "".
    """
    tier = rate_limit_tier.strip() if isinstance(rate_limit_tier, str) else ""
    sub = subscription_type.strip() if isinstance(subscription_type, str) else ""
    lowered = tier.lower()
    if "max_20x" in lowered or "ultra" in lowered:
        return "Ultra"
    if "max_5x" in lowered:
        return "Max 5x"
    return _PLAN_BY_SUBSCRIPTION.get(sub.lower()) or tier or sub


# Label of the window a refused header probe adds (see relevant_windows).
REJECTED_LABEL = "rejected"


def _header_reading_complete(usage: dict, models: Sequence[str]) -> bool:
    """Whether a header-probe reading carries every window a decision needs.

    The 7d window always, plus each configured per-model window; the headers
    only carry Fable's, and only with ``usage.fableProbe`` on, so ``all``
    (every per-model window the account has) can never be shown complete.
    A missing 5h window is not a gap: an Ultra account has none (a 5h header
    without a usable utilization fails the reading instead, see
    :func:`parse_unified_ratelimit_headers`).
    """
    if not isinstance(usage.get("seven_day"), dict):
        return False
    if not models:
        return True
    wanted = {m.lower() for m in models}
    if "all" in wanted:
        return False
    have = {
        s["name"].lower()
        for s in usage.get("scoped") or []
        if isinstance(s, dict) and isinstance(s.get("name"), str)
    }
    return wanted <= have


def relevant_windows(
    usage: dict | None, models: Sequence[str] = ()
) -> list[tuple[str, float, str | None]]:
    """Every ``(label, pct, resets_at)`` window that gates this account.

    The reported 5-hour ("5h") and 7-day ("7d") windows: an Ultra account
    has no 5-hour one, and a window without a figure (``pct`` None) is
    skipped. When ``models`` is non-empty, each named per-model weekly
    ``scoped`` window is included too
    (matched case-insensitively on display name, e.g. "Fable"; the sentinel
    ``all`` matches every scoped window the account reports). The single
    canonical window source for decisions, scheduling, and reset math — so a
    window that binds a decision can never be invisible to the scheduler.
    ``spend`` (pay-as-you-go extra-usage credits) is a separate axis and is
    deliberately excluded. ``resets_at`` is the ISO string as fetched, or
    ``None`` when the API sent none.

    A header-probe reading (``source: headers``) missing any window the
    decision needs (:func:`_header_reading_complete`) yields none of its
    windows, so it reads as unknown — still shown, never ranked: one 5h
    window at 5% must not pass for 95% headroom. A reading without a 5h
    window is complete unless a per-model window is needed. A refused probe
    (``rejected``) adds a 100% ``"rejected"`` window resetting when the
    refusal ends, so the account reads as at its limit until then.
    """
    if not isinstance(usage, dict):
        return []
    windows: list[tuple[str, float, str | None]] = []
    if usage.get("source") != USAGE_SOURCE_HEADERS or _header_reading_complete(
        usage, models
    ):
        for key, label in (("five_hour", FIVE_HOUR_LABEL), ("seven_day", "7d")):
            window = usage.get(key)
            if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
                windows.append((label, float(window["pct"]), window.get("resets_at")))
        if models:
            wanted = {m.lower() for m in models}
            match_all = "all" in wanted
            scoped = usage.get("scoped")
            if isinstance(scoped, list):
                for s in scoped:
                    if (
                        isinstance(s, dict)
                        and isinstance(s.get("pct"), (int, float))
                        and isinstance(s.get("name"), str)
                        and (match_all or s["name"].lower() in wanted)
                    ):
                        windows.append((s["name"], float(s["pct"]), s.get("resets_at")))
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        windows.append((REJECTED_LABEL, 100.0, rejected.get("resets_at")))
    return windows


def account_headroom(
    usage: dict | None, models: Sequence[str] = ()
) -> float | None:
    """Remaining percentage before this account hits a rate-limit window.

    Considers the 5-hour and 7-day windows the account reports (Ultra has
    no 5-hour one; a window without a figure does not count). When
    ``models`` is non-empty, each named per-model weekly
    ``scoped`` window (see :func:`relevant_windows`) is folded in too: a model
    maxed at 100% blocks that model's work even with 5h/7d headroom, so for
    someone pinned to that model it binds just as hard. Returns the headroom
    of the *binding* window (``100 - max(pct)``), so ``<= 0`` means the
    account is at or over a limit. Returns ``None`` when usage is unavailable
    or carries no window data, which callers treat as "unknown" (never
    auto-skipped).
    """
    pcts = [pct for _, pct, _ in relevant_windows(usage, models)]
    if not pcts:
        return None
    return 100.0 - max(pcts)


def binding_window_label(
    usage: dict | None, models: Sequence[str] = ()
) -> str | None:
    """Label of the window this account is closest to hitting, or ``None``.

    The companion to :func:`account_headroom`, which returns the binding
    window's headroom and throws away WHICH window it was. An escape needs the
    label: a 5-hour limit and a weekly limit want different targets, and a
    ranking that cannot tell them apart optimises the wrong axis for one of
    them. A tie goes to a scoped window: a wall on one forces 7d to 100 beside
    it, and the scoped window is the one that walled us.
    """
    windows = relevant_windows(usage, models)
    if not windows:
        return None
    return max(
        windows, key=lambda w: (w[1], w[0] not in (FIVE_HOUR_LABEL, "7d"))
    )[0]


def headroom_on_window(
    usage: dict | None, label: str, models: Sequence[str] = ()
) -> float | None:
    """Headroom on ONE named window, or ``None`` when it is not reported.

    Deliberately NOT a floor on the others, and NOT a usability test: a high
    number here says only that one window is clear. An account can score 50
    on it and hold a single point overall. Callers must therefore rank with
    it and decide usability with :func:`account_headroom` — the engine's
    escape key tiers on that first, because ordering by this number alone
    lands on an account that stops answering on the next request.
    """
    for name, pct, _ in relevant_windows(usage, models):
        if name == label:
            return 100.0 - pct
    return None


@dataclass(frozen=True)
class Availability:
    """Whether a usage reading lets its account serve requests, and from when.

    ``state`` is ``"unknown"`` when the reading has no window to judge,
    ``"blocked"`` while a window is at its limit, else ``"usable"``. For a
    blocked account ``resets_at`` is the moment it can serve requests again,
    as the reading stores it, and ``resets_ts`` the same moment as an epoch. Both
    are None when that moment cannot be told.
    """

    state: Literal["usable", "blocked", "unknown"]
    resets_at: str | None = None
    resets_ts: float | None = None


def account_availability(
    usage: dict | None, now: float, models: Sequence[str] = ()
) -> Availability:
    """When the account behind ``usage`` can serve requests again.

    Judged over the windows :func:`relevant_windows` yields, so it agrees
    with :func:`account_headroom` on which windows count. A window at 100%
    blocks until its reset, and an account with several of them is usable
    again only once the last one resets. A window whose reset has already
    passed blocks nothing: the reading predates the reset, and the figure
    describes the window that ended (:func:`window_reset_passed`). A full
    window with no readable reset keeps the account blocked with no known
    end. A refused probe's window that has ended is left out: it says when
    to ask again, nothing about the limits. A reading left with no windows
    is unknown, never usable: an incomplete header-probe reading proves
    nothing about the limits.
    """
    windows: list[tuple[float, str | None, float | None]] = []
    for label, pct, resets_at in relevant_windows(usage, models):
        ts = _reset_epoch(resets_at)
        if label == REJECTED_LABEL and ts is not None and ts <= now:
            continue
        windows.append((pct, resets_at, ts))
    if not windows:
        return Availability("unknown")
    blocked = False
    end_known = True
    latest: tuple[float, str] | None = None
    for pct, resets_at, ts in windows:
        if pct < 100.0:
            continue
        if ts is None:
            blocked, end_known = True, False
        elif ts > now:
            blocked = True
            if latest is None or ts > latest[0]:
                latest = (ts, resets_at)
    if not blocked:
        return Availability("usable")
    if not end_known or latest is None:
        return Availability("blocked")
    return Availability("blocked", resets_at=latest[1], resets_ts=latest[0])


def _reset_epoch(resets_at: str | None) -> float | None:
    """``resets_at`` as an epoch, or None when it is missing or unreadable."""
    if not resets_at:
        return None
    try:
        return datetime.fromisoformat(resets_at).timestamp()
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class UsageOutcome:
    """Result of a usage-API fetch attempt.

    ``usage`` is the normalized usage dict on success (it can also be ``None``
    on a successful round trip whose response carried no window data).
    ``error`` is ``None`` on success, else a ``_classify_usage_error`` kind
    (plus ``"no-access-token"`` / ``"refresh-failed"`` for pre-request
    failures). ``retry_after_s`` carries the server's Retry-After when sent.
    """

    usage: dict | None
    error: str | None = None
    retry_after_s: float | None = None
    # Fingerprint of the credential whose rt was POSTed when error is a
    # permanent auth kind — lets the store bind the strike to that
    # generation (see usage_store.FetchRecord.struck_fp).
    struck_fp: str | None = None


def fetch_usage(access_token: str) -> dict | None:
    """Fetch 5-hour and 7-day utilization from the Anthropic usage API."""
    try:
        data = request_usage_data(access_token)
        return build_usage_result(data)
    except Exception as e:
        kind, _ = _classify_usage_error(e)
        _log_usage_failure("", e, kind)
        return None


# Refresh refusals that keep their own kind in the outcome instead of the
# generic "refresh-failed": each has its own note (``ERROR_NOTES``) and none
# is a verdict on the token. `consume-busy` is another gate holding the slot;
# `live-login` is the gate declining a grant the live login also holds.
_DETERMINISTIC_REFRESH_ERRORS = (
    "store-unmirrored", "invalid_client", "consume-busy", "stash-unreadable",
    "stash-write-failed", "identity-unreadable", "lineage-condemned",
    "live-store-unreadable", "live-store-current", "live-login",
    "profile-unreadable",
)


def try_fetch_usage_for_account(
    account_num: str,
    email: str,
    credentials: str,
    is_active: bool,
    persist_credentials: Callable[[str, str, str], None] | None = None,
    refresh_via: Callable[[str, str, str], RefreshOutcome] | None = None,
    header_probe: bool = False,
    scoped_probe: bool = False,
    last_usage: dict | None = None,
    request_log: bool = False,
) -> UsageOutcome:
    """Fetch usage for an account, refreshing an inactive account's token
    when the usage endpoint answers 401.

    The usage request goes first even when the stored expiry has passed. A
    refresh token is spent once it is sent, so it is not sent on a connection
    that has just failed a cheaper request: a timeout or a network error here
    ends the call with nothing spent, and the store's backoff paces the next
    try. The endpoint answers 401 to an expired access token (issue #596's
    log on cswap 1.1.0: ``Usage fetch failed for account 2: http-401`` for a
    token past its expiry). One refresh attempt per call.

    Active accounts are never refreshed — Claude Code owns those credentials.
    ``refresh_via(account_num, email, snapshot)`` supersedes the direct POST
    when given: the switcher passes its consume gate, which re-reads the
    freshest copy under the slot lock, persists via fingerprint CAS, and
    never consumes a superseded snapshot. ``persist_credentials`` is then
    unused for the refresh (the gate persists internally).

    A setup-token credential (see :func:`is_setup_token`) never reaches the
    usage endpoint, which cannot answer its inference-only scope. With
    ``header_probe`` its usage comes from :func:`request_usage_via_probe`
    instead, in place of the endpoint request, so the caller's poll plan and
    backoff pace it exactly like an endpoint fetch; without it the outcome is
    the ``"setup-token"`` error and no request is sent. ``scoped_probe`` and
    ``last_usage`` (the account's stored reading) only shape that probe, see
    :func:`_usage_from_probe`. ``request_log`` logs a line for each usage
    endpoint request (see :func:`request_usage_data`).
    """
    context = f"for account {account_num}"  # no email: paste-safe for public issues
    oauth = extract_oauth_data(credentials)
    access_token = oauth.get("accessToken") if oauth else None
    if not access_token:
        return UsageOutcome(None, error="no-access-token")

    if is_setup_token(oauth):
        if header_probe:
            return _usage_from_probe(
                access_token, context, scoped_probe, last_usage
            )
        return UsageOutcome(None, error="setup-token")

    working_credentials = credentials

    try:
        data = request_usage_data(access_token, request_log=request_log, slot=account_num)
        return UsageOutcome(build_usage_result(data))
    except urllib.error.HTTPError as e:
        kind, retry_after = _classify_usage_error(e)
        if (
            e.code != 401
            or is_active
            or not oauth
            or not oauth.get("refreshToken")
        ):
            _log_usage_failure(context, e, kind, retry_after)
            return UsageOutcome(None, error=kind, retry_after_s=retry_after)

        # The server refused the access token and the request came back, so
        # the network works: refresh once and ask again (inactive accounts
        # only). A server-rejected grant (invalid_grant) means this
        # refresh-token lineage is permanently dead — surface it distinctly
        # (not the generic "refresh-failed") so the store can quarantine
        # instead of retrying a dead token forever.
        if refresh_token_spent(working_credentials, buffer_ms=0):
            _log_usage_failure(context, e, kind)
            _logger.info(
                "Account %s: refresh-token grant already past its own "
                "expiry — decided locally from the stored expiry, no "
                "retry request made. Reporting invalid_grant without a "
                "POST.",
                account_num,
            )
            return UsageOutcome(
                None, error="invalid_grant",
                struck_fp=credential_fingerprint(working_credentials),
            )
        if refresh_via is not None:
            refresh = refresh_via(account_num, email, working_credentials)
        else:
            refresh = try_refresh_oauth_credentials(
                working_credentials, slot=account_num,
            )
        if not refresh.credentials:
            _log_usage_failure(context, e, kind)
            dead = refresh.error in ("invalid_grant", "no_refresh_token")
            # Deterministic kinds keep their identity here too — collapsing
            # them to "refresh-failed" would hide the ERROR_NOTES remedy
            # exactly on the 401 path (a not-yet-locally-expired token the
            # server already rotated past).
            distinct = dead or refresh.error in _DETERMINISTIC_REFRESH_ERRORS
            return UsageOutcome(
                None,
                error=refresh.error if distinct else "refresh-failed",
                struck_fp=(
                    (refresh.consumed_fp
                     or credential_fingerprint(working_credentials))
                    if dead else None
                ),
            )

        working_credentials = refresh.credentials
        if refresh_via is None:
            _persist(persist_credentials, account_num, email, working_credentials)
        refreshed_oauth = extract_oauth_data(working_credentials)
        new_token = refreshed_oauth.get("accessToken") if refreshed_oauth else None
        if not new_token:
            return UsageOutcome(None, error="refresh-failed")

        try:
            data = request_usage_data(new_token, request_log=request_log, slot=account_num)
            return UsageOutcome(build_usage_result(data))
        except Exception as retry_error:
            kind, retry_after = _classify_usage_error(retry_error)
            _log_usage_failure(context + " after refresh", retry_error, kind, retry_after)
            return UsageOutcome(None, error=kind, retry_after_s=retry_after)
    except Exception as e:
        kind, retry_after = _classify_usage_error(e)
        _log_usage_failure(context, e, kind, retry_after)
        return UsageOutcome(None, error=kind, retry_after_s=retry_after)


def fetch_usage_for_account(
    account_num: str,
    email: str,
    credentials: str,
    is_active: bool,
    persist_credentials: Callable[[str, str, str], None] | None = None,
) -> dict | None:
    """Usage dict or None (see try_fetch_usage_for_account for the cause)."""
    return try_fetch_usage_for_account(
        account_num, email, credentials, is_active, persist_credentials
    ).usage


def _persist(
    callback: Callable[[str, str, str], None] | None,
    account_num: str,
    email: str,
    credentials: str,
) -> None:
    """Call the persist callback, warning loudly on failure."""
    if not callback:
        return
    try:
        callback(account_num, email, credentials)
    except Exception as e:
        _logger.warning(
            "Refreshed OAuth token for account %s (%s) but failed to persist it: %r. "
            "The refresh token on disk may now be stale; if the next refresh fails "
            "with invalid_grant, re-run `cswap --add-account` after logging in.",
            account_num,
            email,
            e,
        )
        # stderr, not stdout: this runs inside ``cswap list --json`` and the
        # other ``--json`` commands, whose stdout is one machine-readable object.
        print_warning(
            f"Warning: failed to save refreshed token for account {account_num} ({email}). "
            f"If the next refresh fails, re-run `cswap --add-account` after logging in.",
            file=sys.stderr,
        )
