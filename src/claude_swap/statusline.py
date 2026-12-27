"""``cswap statusline``: keep the usage Claude Code hands its status line.

Claude Code runs a status-line command after each reply and pipes it a JSON
document on stdin. Since 2.1.322 (the example in #575) that document carries
the account's limits as of the latest reply::

    "rate_limits": {
      "five_hour": {"used_percentage": 12, "resets_at": 1794402000},
      "seven_day": {"used_percentage": 30, "resets_at": 1794895200}
    }

``resets_at`` is epoch seconds. The block is absent until a session's first
reply. Those figures come with every reply at no request cost, so they are
current while the usage endpoint may be throttled or polled minutes apart.

``cswap statusline -- <command...>`` sits in front of the user's own status
line: it hands the same stdin to ``<command>``, passes its output and exit
code through, and meanwhile stores the reading as the account's live usage
(:meth:`usage_store.UsageStore.record_live`). With no command it prints
nothing. It never fails the status line: anything it cannot read or decide is
skipped without a word.

The document names no account, so the reading is credited only when its
account is known:

- In a ``cswap run`` profile (``CLAUDE_CONFIG_DIR`` is the slot's session
  directory), to that slot, while the profile is still logged in as it.
- Under the default login (no ``CLAUDE_CONFIG_DIR``, or the default config
  home), to the live login's slot, unless cswap switched accounts later than
  :data:`tokens.UNCERTAIN_AFTER_SWITCH_S` before the reply's request was
  sent: the reply may have been paid by the account before the switch.
- Any other ``CLAUDE_CONFIG_DIR`` is not cswap's, and nothing is stored.

When the reading was taken is read from the session transcript
(``transcript_path``): the time of the latest reply, and the time its request
was sent, worked out as in :mod:`claude_swap.tokens`. A session that has had
no reply since it was opened or resumed still shows its old figures, and they
are then no newer than the reply in the transcript. Without a transcript
nothing is stored.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from claude_swap import oauth, paths, tokens

# The status line only needs the latest reply, so only the transcript's tail
# is read; a session file can run to many megabytes.
TRANSCRIPT_TAIL_BYTES = 1024 * 1024
# The status-line document is small; anything larger is not one.
MAX_STDIN_BYTES = 1024 * 1024


def usage_from_status(document: object) -> dict | None:
    """The ``five_hour``/``seven_day`` reading in a status-line document.

    Returned in the shape :func:`oauth.build_usage_result` builds, so the
    store and every surface read it like a fetched one. None when the
    document has no 7d window with a figure and a reset.
    """
    if not isinstance(document, dict):
        return None
    limits = document.get("rate_limits")
    if not isinstance(limits, dict):
        return None
    raw: dict = {}
    for key in ("five_hour", "seven_day"):
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        pct = window.get("used_percentage")
        resets_at = oauth._epoch_header_iso(window.get("resets_at"))
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or resets_at is None:
            continue
        raw[key] = {"utilization": pct, "resets_at": resets_at}
    if "seven_day" not in raw:
        return None
    try:
        usage = oauth.build_usage_result(raw)
    except ValueError:
        return None
    if not isinstance(usage, dict) or not isinstance(usage.get("seven_day"), dict):
        return None
    return {key: usage[key] for key in ("five_hour", "seven_day") if key in usage}


def latest_reply(transcript: Path) -> tuple[float, float] | None:
    """``(reply_ts, sent_ts)`` of the latest real reply in a transcript.

    ``reply_ts`` is when the reply's first record was written, ``sent_ts``
    when its request went out: the record before it, if that is within
    :data:`tokens._MAX_REQUEST_S`, else the reply itself (as
    ``tokens.Ledger._record_request`` decides). Synthetic replies made no
    request and are passed over.
    """
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - TRANSCRIPT_TAIL_BYTES)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return None
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]  # cut mid-line
    prev_ts: float | None = None
    seen: set[str] = set()
    latest: tuple[float, float] | None = None
    for raw_line in lines:
        if b'"timestamp"' not in raw_line:
            continue
        try:
            record = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        record_type = record.get("type")
        ts = tokens._parse_iso_timestamp(record.get("timestamp"))
        if record_type not in ("user", "assistant") or ts is None:
            continue
        if record_type == "assistant":
            message = record.get("message")
            message = message if isinstance(message, dict) else {}
            message_id = message.get("id")
            model = message.get("model")
            if (
                isinstance(message_id, str)
                and message_id
                and message_id not in seen
                and isinstance(model, str)
                and model != tokens._SYNTHETIC_MODEL
            ):
                seen.add(message_id)
                if prev_ts is not None and 0 <= ts - prev_ts <= tokens._MAX_REQUEST_S:
                    latest = (ts, prev_ts)
                else:
                    latest = (ts, ts)
        prev_ts = ts
    return latest


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _session_slot(switcher, data: dict, config_dir: Path) -> str | None:
    """The slot whose ``cswap run`` profile ``config_dir`` is, while the
    profile is logged in as that slot's account."""
    from claude_swap.session import read_session_identity, session_dir_for

    for num, account in (data.get("accounts") or {}).items():
        if not isinstance(account, dict):
            continue
        email = account.get("email") or ""
        if not email or not _same_dir(
            session_dir_for(switcher.backup_dir, str(num), email), config_dir
        ):
            continue
        identity = read_session_identity(config_dir)
        if identity is None:
            return None
        org = account.get("organizationUuid") or ""
        if identity[0] != email or (identity[1] and org and identity[1] != org):
            return None
        return str(num)
    return None


def _default_login_slot(switcher, sent_ts: float) -> str | None:
    """The live login's slot, if no switch came near ``sent_ts`` or after it."""
    switches, _ = tokens.read_switch_log(switcher.backup_dir / "claude-swap.log")
    if switches and switches[-1][0] > sent_ts - tokens.UNCERTAIN_AFTER_SWITCH_S:
        return None
    return switcher.current_account_number()


def ingest(document: object) -> str:
    """Store the reading in a status-line document; return what happened.

    The outcome (``"recorded"``, ``"unchanged"``, or why nothing was stored)
    goes to the debug log only (``--debug`` runs).
    """
    usage = usage_from_status(document)
    if usage is None:
        return "no-reading"
    assert isinstance(document, dict)
    transcript = document.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return "no-transcript"
    reply = latest_reply(Path(transcript))
    if reply is None:
        return "no-reply"
    observed_at, sent_ts = reply

    from claude_swap.switcher import ClaudeAccountSwitcher
    from claude_swap.usage_store import UsageStore

    # Most refreshes repeat the last reading; settle those before anything
    # reads the login.
    if UsageStore(paths.get_backup_root() / "cache").live_unchanged(usage, observed_at):
        return "unchanged"

    switcher = ClaudeAccountSwitcher()
    data = switcher._get_sequence_data() or {}
    config_env = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_env and not _same_dir(
        Path(config_env), paths.get_default_claude_config_home()
    ):
        num = _session_slot(switcher, data, Path(config_env))
    else:
        num = _default_login_slot(switcher, sent_ts)
    if num is None:
        return "no-account"
    account = (data.get("accounts") or {}).get(num)
    if not isinstance(account, dict) or not account.get("email"):
        return "no-account"
    identity = (account["email"], account.get("organizationUuid") or "")
    return switcher._usage_store.record_live(num, identity, usage, observed_at)


def run(argv: list[str]) -> int:
    """``cswap statusline [-- <command...>]``; returns the exit code."""
    if argv and argv[0] == "--":
        argv = argv[1:]
    try:
        stdin = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    except (OSError, ValueError):
        stdin = b""
    child = None
    if argv:
        try:
            child = subprocess.Popen(argv, stdin=subprocess.PIPE)
        except OSError as exc:
            print(f"cswap statusline: cannot run {argv[0]}: {exc.strerror}", file=sys.stderr)
            return 127
        try:
            assert child.stdin is not None
            child.stdin.write(stdin)
            child.stdin.close()
        except OSError:
            pass  # the command exited without reading its stdin
    if len(stdin) <= MAX_STDIN_BYTES:
        try:
            outcome = ingest(json.loads(stdin))
        except Exception as exc:  # the status line must never fail because of this
            outcome = f"error: {type(exc).__name__}"
        logging.getLogger("claude-swap").debug("statusline: %s", outcome)
    if child is None:
        return 0
    return child.wait()
