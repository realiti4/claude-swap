"""The pin, set by the optional ``cswap_pin`` package: Claude Code's config,
and the ids on a login it refreshes, name one account whoever is logged in.
Without the pin's folder nothing here changes anything.
"""

from __future__ import annotations

import json
import logging
import os

from claude_swap import oauth
from claude_swap import settings

_logger = logging.getLogger("claude-swap")

# In the backup folder. The pin makes it, and only `cswap purge` removes it.
PIN_DIRNAME = "pin-proxy"
PIN_IDENTITY_FILENAME = "pin-identity.json"
# Beside settings.json: one host's opt-out of a record shared between machines.
PIN_CLEARED_FILENAME = "pin-cleared"

# The live login fits no slot that can be proven.
UNKNOWN = ("an unknown account", "", "")


def has_run(switcher) -> bool:
    """Whether a pin was ever set on this machine. One ``stat``."""
    return os.path.isdir(switcher.backup_dir / PIN_DIRNAME)


def stands(switcher) -> bool:
    """Whether the config's account name may be the pin's. Never raises. Either
    source alone counts: a failed re-pin drops the identity file, another
    machine drops the record."""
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


def ask(name: str, *args):
    """``cswap_pin.proxy.<name>(...)``; None with no package or on failure."""
    try:
        from cswap_pin import proxy

        return getattr(proxy, name)(*args)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:
        # A panic in a Rust binding is not an Exception, and one escaping
        # here would leave a switch half written.
        _logger.debug("cswap_pin.%s failed: %r", name, e)
        return None


def pinned_account(switcher) -> dict | None:
    """The ``oauthAccount`` the package remembers for a standing pin."""
    if not stands(switcher):
        return None
    account = ask("remembered_pin_identity", switcher.backup_dir / PIN_DIRNAME)
    if isinstance(account, dict) and account.get("emailAddress"):
        return account
    return None


def launch_env(switcher, env: dict) -> dict:
    """``env``, or the environment the package wants claude started with."""
    # A session profile is not routed: its own name says whose login it holds,
    # and through the pin Claude Code would write the pinned account's there.
    if "CLAUDE_CONFIG_DIR" in env or not stands(switcher):
        return env
    # A copy: a package that fails half way must leave claude's env alone.
    answer = ask("launch_env", switcher, dict(env))
    if answer and isinstance(answer, dict) and all(
        isinstance(part, str) for item in answer.items() for part in item
    ):
        return answer
    return env


def login_ids(switcher, credentials: str) -> tuple[str, str] | None:
    """``oauth.login_account_ids``, but none once a pin has run here: the ids
    can be the pinned account's on any login, also after a clear."""
    return None if has_run(switcher) else oauth.login_account_ids(credentials)


def without_ids(switcher, credentials: str) -> str:
    """``credentials`` as stored or exported: without the account ids once a
    pin has run. Anything that carries none is returned as it came."""
    if not has_run(switcher) or oauth.login_account_ids(credentials) is None:
        return credentials
    payload = json.loads(credentials)
    for key in ("accountUuid", "organizationUuid"):
        payload["claudeAiOauth"].pop(key, None)
    return json.dumps(payload)
