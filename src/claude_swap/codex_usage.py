"""Codex (OpenAI) plan usage, read from Codex CLI's own session logs.

Every Codex session writes ``token_count`` events into
``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``, and each one carries the
plan's ``rate_limits`` as the server last reported them. Reading the newest
one gives the menu bar Codex's usage with no login and no network call.

The result uses the same shape as ``oauth.build_usage_result`` (``five_hour`` /
``seven_day`` windows with ``pct`` and an ISO ``resets_at``), so the menu bar's
existing summary, title and card helpers draw it unchanged.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

_TAIL_BYTES = 512 * 1024  # rate limits repeat on every turn; the last one is near the end
_MAX_FILES = 12  # newest session files to look through before giving up


def sessions_dir() -> Path:
    home = os.environ.get("CODEX_HOME")
    return (Path(home) if home else Path.home() / ".codex") / "sessions"


def _newest_files(root: Path, limit: int) -> list[Path]:
    """Newest session logs first, walking only the latest day folders."""
    files: list[Path] = []
    try:
        days = sorted(root.glob("*/*/*"), reverse=True)  # YYYY/MM/DD sorts by name
    except OSError:
        return files
    for day in days:
        try:
            files.extend(sorted(day.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True))
        except OSError:
            continue
        if len(files) >= limit:
            break
    return files[:limit]


def _last_rate_limits(path: Path) -> tuple[dict, str | None] | None:
    """The last ``rate_limits`` in a session log with its event timestamp."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if '"rate_limits"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue  # the first line of the tail is usually cut
        limits = (event.get("payload") or {}).get("rate_limits")
        if isinstance(limits, dict) and isinstance(limits.get("primary"), dict):
            return limits, event.get("timestamp")
    return None


def _window(raw: dict | None) -> tuple[str, dict] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("used_percent"), (int, float)):
        return None
    minutes = raw.get("window_minutes") or 0
    key = "five_hour" if minutes <= 24 * 60 else "seven_day"
    window: dict = {"pct": float(raw["used_percent"])}
    if isinstance(raw.get("resets_at"), (int, float)):
        window["resets_at"] = datetime.fromtimestamp(raw["resets_at"], tz=timezone.utc).isoformat()
    return key, window


def read_codex_usage(root: Path | None = None) -> dict | None:
    """Codex's latest plan usage, or None when Codex has never reported any.

    Keys: ``five_hour`` / ``seven_day`` (whichever windows the plan has),
    ``credits`` (balance as a float, when the plan has credits), ``plan``,
    and ``observed_at`` (POSIX time of the reading).
    """
    for path in _newest_files(root or sessions_dir(), _MAX_FILES):
        found = _last_rate_limits(path)
        if found is None:
            continue
        limits, stamp = found
        usage: dict = {}
        for raw in (limits.get("primary"), limits.get("secondary")):
            window = _window(raw)
            if window:
                usage[window[0]] = window[1]
        if not usage:
            continue
        credits = limits.get("credits") or {}
        if credits.get("has_credits") and not credits.get("unlimited"):
            try:
                usage["credits"] = float(credits.get("balance"))
            except (TypeError, ValueError):
                pass
        usage["plan"] = limits.get("plan_type")
        try:
            usage["observed_at"] = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (AttributeError, ValueError):
            usage["observed_at"] = path.stat().st_mtime
        return usage
    return None
