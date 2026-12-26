"""The pin: another tool keeps Claude Code's config on one account.

While it stands, ``.claude.json`` names that account whatever login is live,
and Claude Code copies that account's ids onto a login when it refreshes it.
Neither says whose login is live; only the login itself can. Without the
pin's folder nothing here changes anything.
"""

from __future__ import annotations

import json
import os

from claude_swap import oauth
from claude_swap import settings

# In the backup folder. The pin makes it, and only `cswap purge` removes it.
PIN_DIRNAME = "pin-proxy"
# In that folder: the identity the pin keeps the config on.
PIN_IDENTITY_FILENAME = "pin-identity.json"
# Beside settings.json. A settings file shared between machines keeps the
# record for the others, so one host opts out with this file.
PIN_CLEARED_FILENAME = "pin-cleared"

# The live login fits no slot that can be proven.
UNKNOWN = ("unknown", "", "")


def has_run(switcher) -> bool:
    """Whether a pin was ever set on this machine. One ``stat``."""
    return os.path.isdir(switcher.backup_dir / PIN_DIRNAME)


def stands(switcher) -> bool:
    """Whether the config's account name may be the pin's. Never raises.

    Either source alone counts: a failed re-pin can drop the identity file,
    and another machine can drop the record.
    """
    if not has_run(switcher):
        return False
    try:
        root = switcher.backup_dir
        if (root / PIN_DIRNAME / PIN_IDENTITY_FILENAME).exists():
            return True
        if (root / PIN_CLEARED_FILENAME).exists():
            return False
        section = settings._read_raw(settings.settings_path(root))["remoteControl"]
        return bool(section["pinnedEmail"])
    except Exception:  # noqa: BLE001 - a hand-edited file must not break a command
        return False


def login_ids(switcher, credentials: str) -> tuple[str, str] | None:
    """``oauth.login_account_ids``, but none once a pin has run here: the ids
    can be the pinned account's on any login, also after a clear."""
    return None if has_run(switcher) else oauth.login_account_ids(credentials)


def without_ids(switcher, credentials: str) -> str:
    """``credentials`` as stored or exported: without the account ids once a
    pin has run. Returns the input on any failure."""
    try:
        if not has_run(switcher) or oauth.login_account_ids(credentials) is None:
            return credentials
        payload = json.loads(credentials)
        for key in ("accountUuid", "organizationUuid"):
            payload["claudeAiOauth"].pop(key, None)
        return json.dumps(payload)
    except Exception:  # noqa: BLE001 - never block a write
        return credentials
