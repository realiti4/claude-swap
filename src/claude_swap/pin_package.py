"""What claude-swap asks of the optional ``cswap_pin`` package.

Without the package every answer is None and nothing changes.
"""

from __future__ import annotations

import importlib.util
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher

_logger = logging.getLogger("claude-swap")


def ask(name: str, *args, **kwargs):
    """``cswap_pin.proxy.<name>(*args, **kwargs)``; None with no package or on failure."""
    try:
        if importlib.util.find_spec("cswap_pin") is None:
            return None
        from cswap_pin import proxy

        return getattr(proxy, name)(*args, **kwargs)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:
        # A panic in a Rust binding is not an Exception, and one escaping
        # here would leave a switch half written.
        _logger.debug("cswap_pin.%s failed: %r", name, e)
        return None


def pinned_identity(switcher: ClaudeAccountSwitcher) -> dict | None:
    """The ``oauthAccount`` of the account the package has pinned, or None."""
    identity = ask("remembered_pin_identity", switcher.backup_dir / "pin-proxy")
    if isinstance(identity, dict) and identity.get("emailAddress"):
        return identity
    return None
