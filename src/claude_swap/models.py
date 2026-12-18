"""Data models for Claude Swap."""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from claude_swap.fsutil import atomic_write_text
from claude_swap.usage_store import UsageEntry

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher


#: Alias validation: letters/digits/-/_/., non-empty, not purely digits (so an
#: alias can never collide with a slot number in _resolve_account_identifier),
#: and not leading with '-' (argparse would treat it as an option, making the
#: alias impossible to pass back into any command once set).
_ALIAS_RE = re.compile(r"^[a-z0-9_.-]+$")


def normalize_alias(name: str) -> str:
    """Lowercase and validate a proposed alias; raise ValueError if invalid.

    Shared by the CLI (``cswap alias``), ``cswap add --alias``, and import
    validation so every path enforces identical rules.
    """
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("alias cannot be empty")
    if normalized.isdigit():
        raise ValueError(f"alias '{name}' cannot be purely numeric (reserved for slot numbers)")
    if normalized.startswith("-"):
        raise ValueError(
            f"alias '{name}' cannot start with '-' (would be read as a command flag)"
        )
    if not _ALIAS_RE.match(normalized):
        raise ValueError(
            f"alias '{name}' may only contain letters, digits, '-', '_', and '.'"
        )
    return normalized


#: Per-account switch-away threshold bounds, in binding-window utilization
#: percent. Mirrors ``SETTING_SPECS["autoswitch.threshold"]``, written as
#: literals rather than imported: ``models`` is a leaf and must not import
#: ``settings``. The two are asserted equal in
#: ``tests/test_account_policy_values.py`` so they cannot drift apart.
ACCOUNT_THRESHOLD_MIN = 40.0
ACCOUNT_THRESHOLD_MAX = 99.9


def normalize_account_threshold(value: object) -> float:
    """Validate a per-account switch-away threshold; raise ValueError if invalid.

    Strict, in the manner of ``settings.parse_setting_value`` and unlike the
    forgiving clamp applied when *reading* a record: a user who types 150 learns
    about it at set time rather than by watching the account never switch away.
    This is the single write-boundary validator for the value — the CLI verb,
    the store setter, and any future UI all route through it.

    Accepts ``int``, ``float``, and numeric ``str`` (the CLI hands over argv
    strings). Rejects ``bool`` explicitly: ``True`` is an ``int`` in Python and
    would otherwise normalize to 1.0, failing the range test for the wrong
    reason.

    Args:
        value: The proposed threshold.

    Returns:
        The threshold as a ``float`` in ``[ACCOUNT_THRESHOLD_MIN,
        ACCOUNT_THRESHOLD_MAX]``.

    Raises:
        ValueError: If the value is not numeric, is NaN or infinite, or falls
            outside the valid range. The message always names the range.
    """
    range_text = (
        f"must be between {ACCOUNT_THRESHOLD_MIN:g} and {ACCOUNT_THRESHOLD_MAX:g}"
    )
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"threshold {range_text}, got {value!r}")
    if isinstance(value, str):
        try:
            pct = float(value.strip())
        except ValueError:
            raise ValueError(f"threshold {range_text}, got {value!r}") from None
    else:
        pct = float(value)
    # NaN fails every comparison and infinity passes the lower bound, so both
    # are rejected by name rather than left to the range test to catch by luck.
    if math.isnan(pct) or math.isinf(pct):
        raise ValueError(f"threshold {range_text}, got {value!r}")
    if not ACCOUNT_THRESHOLD_MIN <= pct <= ACCOUNT_THRESHOLD_MAX:
        raise ValueError(f"threshold {range_text}, got {pct:g}")
    return pct


ACCOUNT_PRIORITY_MAX = 1000


def normalize_account_priority(value: object) -> int:
    """Validate a priority tier. Higher numbers are preferred; zero is default."""
    message = f"priority must be an integer between 0 and {ACCOUNT_PRIORITY_MAX}"
    if isinstance(value, str):
        value = value.strip()
        if not value.isascii() or not value.isdecimal():
            raise ValueError(message)
        # Avoid converting an arbitrarily long hand-edited integer.
        value = value.lstrip("0") or "0"
        if len(value) > len(str(ACCOUNT_PRIORITY_MAX)):
            raise ValueError(message)
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(message)
    if not 0 <= value <= ACCOUNT_PRIORITY_MAX:
        raise ValueError(message)
    return value


@dataclass(frozen=True)
class AccountPolicy:
    """Per-account auto-switch overrides, stored in the sequence record.

    Defaults preserve existing behavior. Priority is read only by the
    opt-in ``priority-consume-first`` strategy.

    ``threshold``
        This account's own switch-away line, in binding-window utilization
        percent. ``None`` inherits ``autoswitch.threshold``. Reserving headroom
        on one shared account no longer means taxing the whole fleet with a
        global line set to the strictest member's.

    Frozen because ``AccountSnapshot`` is frozen — a mutable member would
    silently break that guarantee for the whole row.
    """

    threshold: float | None = None
    priority: int = 0


class Platform(Enum):
    """Supported platforms."""

    MACOS = auto()
    LINUX = auto()
    WSL = auto()
    WINDOWS = auto()
    UNKNOWN = auto()

    @classmethod
    def detect(cls) -> Platform:
        """Detect current platform.

        Uses sys.platform rather than platform.system() because the latter
        calls platform.uname() on Windows, which runs a WMI query that can
        hang indefinitely when the WMI service is slow or unresponsive.
        """
        if sys.platform == "darwin":
            return cls.MACOS
        elif sys.platform == "win32":
            return cls.WINDOWS
        elif sys.platform.startswith("linux"):
            if os.environ.get("WSL_DISTRO_NAME"):
                return cls.WSL
            return cls.LINUX
        return cls.UNKNOWN


@dataclass
class AccountInfo:
    """Information about a managed account."""

    email: str
    uuid: str
    organization_uuid: str
    organization_name: str
    added: str
    number: int

    @property
    def is_organization(self) -> bool:
        """Whether this is an organization account."""
        return bool(self.organization_uuid)

    @property
    def display_label(self) -> str:
        """Display label: 'email [OrgName]' or 'email [personal]'."""
        tag = self.organization_name if self.organization_name else "personal"
        return f"{self.email} [{tag}]"

    @classmethod
    def from_dict(cls, number: int, data: dict) -> AccountInfo:
        """Create AccountInfo from dictionary."""
        return cls(
            email=data.get("email", ""),
            uuid=data.get("uuid", ""),
            organization_uuid=data.get("organizationUuid", "") or "",
            organization_name=data.get("organizationName", "") or "",
            added=data.get("added", ""),
            number=number,
        )

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        return {
            "email": self.email,
            "uuid": self.uuid,
            "organizationUuid": self.organization_uuid,
            "organizationName": self.organization_name,
            "added": self.added,
        }


def org_tag_shown(mode: str, email: str, emails: Sequence[str]) -> bool:
    """Whether a per-account listing draws ``email``'s org tag under ``ui.orgTag``.

    ``on`` always, ``off`` never, ``auto`` only when another managed account
    (``emails`` lists every one, ``email`` included) has the same email.
    """
    return mode == "on" or (mode == "auto" and emails.count(email) > 1)


@dataclass(frozen=True)
class AccountSnapshot:
    """One managed account as seen by interactive UIs (the TUI).

    ``usage`` is the store-backed :class:`UsageEntry` read model; display
    code reads ``usage.last_good``/``age_s`` directly (may show old data,
    annotated with its age), while ``usage.sentinel`` carries derived states
    ("api key", "token expired", ...) that replace the bars entirely.
    """

    number: str
    email: str
    org_name: str
    org_uuid: str
    is_active: bool
    kind: str  # "oauth" | "api_key"
    switchable: bool
    usage: UsageEntry
    alias: str = ""
    disabled: bool = False  # held out of auto-rotation (still a valid explicit target)
    #: Per-account auto-switch overrides. Appended last and defaulted, so every
    #: pre-existing construction site keeps working and yields the default.
    policy: AccountPolicy = AccountPolicy()
    #: Stored subscription plan record (``subscription.PlanStore`` shape), or
    #: None for a slot whose plan has never been fetched. Defaulted for the
    #: same reason as ``policy``.
    subscription_plan: dict | None = None
    # Stored refresh token's expiry (epoch seconds), or None when missing/
    # unreadable; see oauth.login_expires_at_epoch. Feeds the "re-login in
    # 5d 12h" note every account view shows while the login is due.
    login_expires_at: float | None = None

    @property
    def display_tag(self) -> str:
        """Org tag for display: the org name, or 'personal'."""
        return self.org_name if self.org_name else "personal"


@dataclass(frozen=True)
class AccountsSnapshot:
    """Coherent one-pass view of every managed account.

    Produced by ``ClaudeAccountSwitcher.accounts_snapshot``: metadata, active
    detection, and usage entries all come from the same collect pass, so a
    consumer never sees an account list and usage table that disagree.
    """

    active_number: str | None
    accounts: tuple[AccountSnapshot, ...]
    taken_at: float


@dataclass(frozen=True)
class Departure:
    """The login a switch left, as the switch itself decided it.

    ``named`` is the slot ``.claude.json`` named. ``source`` says what
    identified the login left, and ``left`` is its slot when there is one:

    - ``config``: the slot ``.claude.json`` named, which the switch found
      the live credential to be; ``left`` is ``named``.
    - ``unverified``: the slot ``.claude.json`` named, left as that slot's
      without the switch establishing that the live credential was its
      (``unresolved``, ``wiped``, ``oauth-absent``, ``api-key-mismatch``,
      or a forced activation); ``left`` is ``named``.
    - ``foreign-slot``: the live credential belongs to slot ``left``, not to
      the one ``.claude.json`` named.
    - ``unidentified``: the live credential is not the named slot's, and the
      switch tied it to no slot (``alien``, or ``known-foreign`` from an
      earlier probe).
    - ``unmatched``: ``.claude.json`` named an account no slot holds.
    - ``none``: ``.claude.json`` named no account.

    The last two activate without classifying the live credential, so they
    say nothing about whether a live login was there.
    """

    source: Literal[
        "config", "unverified", "foreign-slot", "unidentified", "unmatched",
        "none",
    ]
    left: str | None = None
    named: str | None = None

    @property
    def label(self) -> str:
        """The slot left, or the source when no slot was."""
        return self.left or self.source


@dataclass
class SwitchTransaction:
    """Represents a switch operation that can be rolled back."""

    original_credentials: str
    original_config: str
    original_account_num: str
    original_email: str
    config_path: Path
    completed_steps: list[str] = field(default_factory=list)

    def record_step(self, step: str) -> None:
        """Record a completed step."""
        self.completed_steps.append(step)

    def rollback(self, switcher: ClaudeAccountSwitcher) -> bool:
        """Rollback all completed steps in reverse order.

        Returns:
            True if rollback successful, False if any step failed.
        """
        success = True
        for step in reversed(self.completed_steps):
            try:
                if step == "credentials_written":
                    switcher._write_credentials(self.original_credentials)
                elif step == "config_written":
                    # By rename, never in place (#419): see atomic_write_text.
                    atomic_write_text(self.config_path, self.original_config)
                elif step == "sequence_updated":
                    data = switcher._get_sequence_data()
                    if data:
                        data["activeAccountNumber"] = int(self.original_account_num)
                        data["lastUpdated"] = get_timestamp()
                        switcher._write_json(switcher.sequence_file, data)
                switcher._logger.info(f"Rolled back step: {step}")
            except Exception as e:
                switcher._logger.error(f"Failed to rollback step {step}: {e}")
                success = False
        return success


def get_timestamp() -> str:
    """Get current UTC timestamp in ISO format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
