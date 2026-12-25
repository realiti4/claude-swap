"""The pin record: an account another tool keeps Claude Code's config on.

While it stands, ``.claude.json`` names that account whatever login is live.
That tool also answers Claude Code's profile requests as the pinned account,
so the ids Claude Code writes on a login (``oauth.login_account_ids``) can be
that account's too. Neither says whose login it is. cswap's own profile
requests are answered for the token they carry. Without the record nothing
here changes anything.
"""

from __future__ import annotations

import json
import logging

from claude_swap import oauth
from claude_swap import settings

# Beside settings.json. A settings file shared between machines keeps the
# record for the others, so one host opts out with this file.
PIN_CLEARED_FILENAME = "pin-cleared"

_logger = logging.getLogger("claude-swap")


def pinned_identity(switcher) -> tuple[str, str] | None:
    """The pinned account as ``(email, organizationUuid)``, or None.

    Read as every setting is, ``settings.local.json`` over ``settings.json``.
    Never raises: a hand-edited file must not break a command.
    """
    try:
        root = switcher.backup_dir
        if (root / PIN_CLEARED_FILENAME).exists():
            return None
        section = settings._read_raw(settings.settings_path(root)).get("remoteControl")
        if not isinstance(section, dict):
            return None
        email = section.get("pinnedEmail")
        if not isinstance(email, str) or not email:
            return None
        return email, section.get("pinnedOrganizationUuid") or ""
    except Exception:  # noqa: BLE001
        return None


def without_pinned_ids(switcher, credentials: str) -> str:
    """``credentials`` without the account ids, when they are the pinned one's.

    Another account's ids stay, and so do the pinned account's ids from its
    other organization. Returns the input on any failure.
    """
    try:
        ids = oauth.login_account_ids(credentials)
        if ids is None:
            return credentials
        pinned = pinned_identity(switcher)
        if pinned is None:
            return credentials
        data = switcher._get_sequence_data() or {}
        slot = switcher._find_account_slot(data, *pinned)
        uuid = data.get("accounts", {}).get(slot, {}).get("uuid")
        if not uuid:
            # The roster cannot say. The config still can, while it names
            # the pinned account.
            named = switcher._get_current_identity_triple()
            if named and named[:2] == pinned:
                uuid = named[2]
        if ids[0] != uuid or (ids[1] and pinned[1] and ids[1] != pinned[1]):
            return credentials
        payload = json.loads(credentials)
        payload["claudeAiOauth"] = {
            key: value
            for key, value in payload["claudeAiOauth"].items()
            if key not in ("accountUuid", "organizationUuid")
        }
        return json.dumps(payload)
    except Exception as e:  # noqa: BLE001 - never block a write
        _logger.warning("Pinned ids not stripped: %r", e)
        return credentials
