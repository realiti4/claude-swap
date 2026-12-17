"""Per-prompt token counts read from Claude Code's local session logs.

Claude Code writes every conversation to a JSON Lines transcript under
``<config home>/projects/<project>/<session id>.jsonl``. Subagent
conversations go to ``<session id>/subagents/*.jsonl`` next to it. Each
assistant record carries the API ``usage`` block for the request that
produced it. This module reads those files incrementally and keeps a small
ledger of what each request cost. The layout and field names described here
are as read from Claude Code 2.1.331 and 2.1.332 transcripts.

Privacy
-------
Only numbers, model ids, timestamps, opaque session and message ids, each
session's account and organisation ids (never an email) and the project
*folder name* are kept. Prompt text, reply text and tool output are
never stored, returned or logged. A line is parsed only to read those fields.

Transcript paths are not stored either. They contain the home directory, and
Claude Code's project folder names spell out the full working directory
(``-Users-<name>-code-app``). The on-disk cache remembers each file under a
hash of its path instead (see :func:`_file_key`).

What the counts mean
--------------------
For each API request::

    sent     = input tokens + cache-read tokens + cache-write tokens
               (everything the request carried to the model)
    received = output tokens
    context  = "sent" of a single request (how big the conversation was
               at that moment)

Requests are grouped under the user prompt that started them, so one prompt
that ran twenty tool calls shows as one row with twenty calls.

Which account paid
------------------
Each *request* (not each prompt) is credited to whichever cswap account was
active when the request was **sent**. Switches are read from the
``Switched from account A to B`` lines cswap writes to ``claude-swap.log``.

The transcript only stamps a reply with the time it was *written*, which can
be many seconds after the request left. A request in flight keeps the login
it was sent with, so a request that starts on account A and finishes after a
switch to B was paid by A. To get that right, a request's send time is taken
from the record that triggered it: the user's prompt or the tool result just
before the reply (see :data:`_MAX_REQUEST_S` for when that guess is not
trusted).

Because crediting is per request, one prompt can be split between two
accounts when a switch lands while it is being answered. Its requests before
the switch go to the old account, the rest to the new one, and the prompt
lists both (:attr:`Prompt.accounts`).

Two sessions running side by side on the default login share that login, so
they are credited the same way: by time, each request on its own.

Sessions on their own login (``cswap run``)
-------------------------------------------
``cswap run N`` starts Claude Code in a profile of its own, signed in to
account N whatever the default login is, and with ``run.shareHistory`` (on
by default) it writes its transcripts into the same ``projects/`` folder.
Crediting such a session by the switch log would put its requests on
whichever account the *default* login was on at the time.

Each transcript carries ``session-owner`` records naming the
``accountUuid`` and ``organizationUuid`` it runs under. The owner is set when
the session starts and is not updated after a switch (in 289 local
transcripts it never changed within one), so it cannot be used per request.
It does tell the two kinds of session apart. A session whose owner is a
stored cswap account other than the one active (by the switch log, or the
current account when nothing is logged) both when its transcript begins and
when its first request is sent did not start on the default login: it is
credited to its owner, every request of it. Both times are checked because
each alone misleads: a resumed or forked transcript begins with records
copied from an older session, and a default-login session can be opened
just before a switch and send its first request after it. Those requests involve no
switch, so they are never *uncertain*.

Strictly this finds "the owner differs from the account cswap had active",
which is a ``cswap run`` session in practice. It is also a default-login
session that started after a ``/login`` cswap did not see, or after a switch
that has rotated out of the log; for those, the owner is still the better
guess for the requests near the start.

Everything else is credited by time as before:

* a session whose owner cswap does not know (an account never added, a
  stored account without an account id, or a login from before Claude Code
  wrote account ids);
* a session whose start the switch log describes in older slot numbers: a
  ``move``, ``swap`` or ``remove`` was logged after the switch that says
  which account was active then. The switch log speaks in the slot numbers
  of its day and the stored accounts in today's, so the two cannot be
  compared across a renumbering (see "Known limitation: slot numbers
  change").

Edge case: a ``cswap run`` session for the account that was then the default
login cannot be told apart, but ``cswap run`` launches plain ``claude`` on the
default login in that case anyway.

Known limitation: when a running Claude Code adopts a switch
-------------------------------------------------------------
Crediting by send time assumes a running Claude Code uses the new login from
its first request after cswap writes it. Nothing in the transcripts records
which login a request used, so this cannot be checked from the logs. What is
known:

* cswap's README says that on Linux and Windows Claude Code re-reads the
  credentials file when it changes ("takes effect on your next message"),
  and that on macOS it caches the Keychain login for about 30 seconds.
* Claude Code 2.1.332 does compare ``.credentials.json``'s modification time
  with the last one it saw, and drops its cached login when it changed.
  This supports the README for file-based logins. How often that check
  runs was not traced.
* It does not always hold. Measured on one machine during a fast
  auto-switch rotation (reported on issue #612), a running VS Code extension
  kept the login it started with for hours: requests were credited to an
  account whose own usage reading showed no open window. Where the server's
  usage percentage and these figures disagree, the server is right about who
  paid.
* The ``session-owner`` records in transcripts carry an account id, but it is
  not per request: Claude Code sets it once and keeps it (in 26 local
  transcripts that ran across a switch it never changed). It is therefore
  not used per request, only to recognise a session that ran on its own
  login (see "Sessions on their own login" above).

If Claude Code kept the old login for a while (the macOS Keychain cache, or
a version that only re-reads on restart), requests in that gap are credited
to the new account although the old one paid. The report does not hide
this: every request sent within :data:`UNCERTAIN_AFTER_SWITCH_S` after a
switch is counted as *uncertain* in :meth:`Ledger.totals`, so the size of
the assumption is visible. A gap longer than that window, such as a session
that ignored the switch until restarted, would go unnoticed.

To test it by hand: start a long task, ``cswap switch`` part-way through, and
watch both accounts' usage (``cswap list``). The account whose usage rises
in the next minute is the one paying.

Known limitation: slot numbers change
-------------------------------------
Switches are logged with slot numbers, and a request is credited to the slot
number active when it was sent. ``cswap move``, ``cswap swap`` and
``cswap remove`` renumber slots later, so a request sent before one of them
is shown under whichever account holds that number today. Moving or swapping
the active account logs no switch, so its requests stay under its old number
until the next switch. Crediting by account identity instead, replaying the
logged renumberings, is planned as a follow-up (see issue #612).

Not visible here: usage that never passed through this computer (claude.ai,
another machine on the same account), and Claude Code processes that run with
their own ``CLAUDE_CONFIG_DIR``.

Duplicate records
-----------------
One API response can appear more than once:

* inside one file, Claude Code writes one record per content block (text,
  tool call, ...), and each repeats the response's message id and usage;
* across files, a resumed or forked session, or a resumed subagent, starts a
  new transcript that copies earlier records, message ids included.

Every response is therefore counted once per *ledger*, by message id, however
many files it appears in. On a sample of 330 real transcripts, counting once
per file instead overstated "sent" by about 2%.

Cost
----
Each file's read offset is remembered, so a refresh reads only lines
appended since the last one. The ledger is cached on disk between runs and
keeps :data:`RETENTION_S` of history. Refreshes are throttled to one per
:data:`REFRESH_MIN_S`.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from claude_swap.paths import get_claude_config_home

_logger = logging.getLogger("claude-swap")

# The on-disk ledger, inside cswap's own cache directory.
CACHE_FILENAME = "tokens_ledger.json"
# Bump when the cached layout changes. A cache with another version is
# ignored and rebuilt from the transcripts.
#   1 - first release
#   2 - requests gained ``sent_ts`` and ``msg_id`` (per-request crediting and
#       dedupe across files); per-file "ids" replaced by per-file "prev";
#       files keyed by a hash of their path instead of the path
#   3 - "sessions": each session's owner login and start, for telling
#       ``cswap run`` sessions apart (rescan to fill it in)
#   4 - sessions gained the time their transcript begins
CACHE_VERSION = 4

# How much history to keep: eight days covers a full weekly window plus a day
# of slack for a window that reset late.
RETENTION_S = 8 * 86400

# Minimum seconds between two transcript scans. The watch screen redraws
# often. Without this it would walk the projects tree on every frame.
REFRESH_MIN_S = 15.0

# The longest gap between a request's trigger and its reply that is trusted
# as "this is when the request was sent". A real request, long output
# included, finishes well inside this. A longer gap means the trigger record
# is not in the file (a session resumed hours later, a record format we do not
# read), and the reply's own time is used instead.
_MAX_REQUEST_S = 15 * 60

# Requests sent within this many seconds after a switch are reported as
# *uncertain*: their account rests on Claude Code having adopted the new
# login at once (see "Known limitation" above). It covers the ~30 s macOS
# Keychain cache with room to spare, and a request or two on Linux/Windows.
UNCERTAIN_AFTER_SWITCH_S = 60.0

# The model id Claude Code writes on records it made up locally (for example
# an interruption notice). These made no API request, so they are skipped.
_SYNTHETIC_MODEL = "<synthetic>"

# The ``usage`` fields read from a reply, in the order _Request stores them:
# uncached input, cache read, cache write, output.
_USAGE_FIELDS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)

# How many rotated copies of claude-swap.log logging_config keeps
# (RotatingFileHandler backupCount). Older switches than these are gone.
_LOG_BACKUPS = 3

# A switch line in claude-swap.log, e.g.
#   2026-11-24 09:15:02,123 - INFO - Switched from account 1 to 2
# Groups: timestamp to the second, milliseconds, from-slot, to-slot.
# switcher.py writes it once the new login is on disk, so it can trail the
# real switch by a few milliseconds. Nothing here is that precise.
_SWITCH_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d+) - \w+ - "
    r"Switched from account (\d+) to (\d+)"
)


# A line that renumbers slots, logged by ``cswap move``, ``swap`` and
# ``remove``. Only its time is used: it decides whether the slot the switch
# log names for a session's start can be compared with today's slot numbers
# (see Ledger._in_todays_slot_numbers).
_RENUMBER_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d+) - \w+ - "
    r"(?:Moved slot: |Swapped slots: |Removed account )"
)


class _Request(NamedTuple):
    """One API request as kept in the ledger.

    Stored on disk as a plain JSON list in this field order, so the order is
    part of the cache format: change it only together with
    :data:`CACHE_VERSION`.
    """

    ts: float                # when the reply was written (Unix time)
    sent_ts: float           # best guess of when the request was sent (decides the account)
    session: str             # Claude Code session id
    prompt_key: str | None   # the Prompt this request belongs to, if known
    model: str | None        # model id, e.g. "claude-opus-5-5"
    msg_id: str | None       # API message id, for counting each response once
    input_tokens: int        # uncached input
    cache_read: int          # input served from the prompt cache
    cache_write: int         # input written into the prompt cache
    output_tokens: int       # tokens the model generated

    @property
    def sent(self) -> int:
        """Everything this request carried to the model (its context size)."""
        return self.input_tokens + self.cache_read + self.cache_write


@dataclass
class Prompt:
    """One user prompt and the totals of every request it led to."""

    key: str                 # "<session id>:<n>", the n-th prompt of that session
    session: str
    ts: float                # when the user sent it
    project: str             # project folder name only (basename of the cwd)
    # The account that served the prompt's first request. Usually the only
    # one; see ``accounts`` for a prompt that a switch split.
    account: str | None = None
    calls: int = 0           # API requests made while answering it
    sent: int = 0            # sum of each request's ``sent``
    received: int = 0        # sum of output tokens
    cache_read: int = 0      # sum of cache-read tokens (part of ``sent``)
    peak_context: int = 0    # largest single request's ``sent``
    models: dict[str, int] = field(default_factory=dict)  # model id -> calls
    # Account -> {"calls", "sent", "received"} for every account that served
    # at least one of this prompt's requests, in the order they first did.
    # More than one entry means a switch landed while it was being answered.
    accounts: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def split(self) -> bool:
        """Did more than one account pay for this prompt?"""
        return len(self.accounts) > 1


def _parse_iso_timestamp(value) -> float | None:
    """Turn a transcript timestamp ("2026-11-24T14:15:02.123Z") into Unix time.

    None when the platform cannot convert it, or when it is before 1970 or
    past the last second a datetime spells (:func:`_is_time`), so the record
    is skipped as one without a timestamp is.
    """
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return ts if _is_time(ts) else None


def _is_user_prompt(record: dict) -> bool:
    """Is this ``"type": "user"`` record something a person typed?

    Claude Code also writes ``"user"`` records for things that are not
    prompts. These are skipped:

    * ``isMeta`` records, which Claude Code injects itself (command output,
      reminders);
    * ``isSidechain`` records, which are a subagent's turns, not the person's;
    * records whose content is a ``tool_result``, which carry a tool's output
      back to the model.

    What is left is a prompt if it has any text or image in it.
    """
    if record.get("isMeta") or record.get("isSidechain"):
        return False
    content = _dict_or_empty(record.get("message")).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        block_types = {
            block["type"] for block in content
            if isinstance(block, dict) and isinstance(block.get("type"), str)
        }
        if "tool_result" in block_types:
            return False
        return bool(block_types & {"text", "image"})
    return False


def _project_name(cwd: object) -> str:
    """What to show as a prompt's project: the working directory's folder name.

    Never the full path, which contains the user name. A session started in
    the home directory itself would show the user name as its "folder", so
    that one is shown as ``~``.
    """
    if not isinstance(cwd, str) or not cwd:
        return ""
    cwd = cwd.rstrip("/\\") or cwd
    if os.path.normcase(os.path.normpath(cwd)) == os.path.normcase(
        os.path.normpath(os.path.expanduser("~"))
    ):
        return "~"
    return os.path.basename(cwd)


def _dict_or_empty(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# The largest count a float holds exactly; a larger one is not a token count.
_MAX_COUNT = 2**53


def _token_count(value: object) -> int | None:
    """A ``usage`` field as a token count, or None when it is not one.

    A missing or null field counts as zero. Anything else has to be a whole
    number that is not negative and not past :data:`_MAX_COUNT`.
    """
    if value is None:
        return 0
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_COUNT:
        return value
    return None


_NUMBER_TYPES = (int, float)
# The last second a datetime spells, 9999-12-31 23:59:59 UTC.
_MAX_TIME = 253402300799.0


def _is_time(value: object) -> bool:
    """Whether a value is a Unix time from 1970 up to :data:`_MAX_TIME`."""
    return type(value) in _NUMBER_TYPES and 0 <= value <= _MAX_TIME


def _transcript_order(path: Path) -> tuple[int, float, str]:
    """Sort key: main transcripts before subagent transcripts, oldest first.

    A subagent's requests are charged to the parent session's latest prompt
    (see :meth:`Ledger._record_request`). That prompt is read from the main
    transcript, so on a fresh scan the main file must be read first.
    Directory listing order alone gives no such promise.

    Oldest first (by last change) so that a resumed or forked session's file,
    which copies an older session's records, is normally read after that
    session's own: the copies are then recognised by message id and neither
    counted again nor taken as the new session's start. An original still
    being written after its fork is read after it, which only matters on a
    cold scan.
    """
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0  # gone; the scan skips it
    return (1 if path.parent.name == "subagents" else 0, mtime, str(path))


def _session_of(path: Path) -> str:
    """Session id of a transcript.

    Main transcript: ``<session>.jsonl``. Subagent: ``<session>/subagents/x.jsonl``.
    """
    return path.parent.parent.name if path.parent.name == "subagents" else path.stem


def _file_key(path: Path) -> str:
    """The cache's name for a transcript: a hash of its path, never the path.

    The path holds the user name twice (the home directory, and the project
    folder Claude Code names after the full working directory), and the cache
    should not. Only "have I read this file before, and how far" is needed,
    so a stable digest does the job. 16 hex digits (64 bits) cannot collide
    across the few thousand transcripts a machine keeps.
    """
    return hashlib.sha256(str(path).encode("utf-8", "surrogateescape")).hexdigest()[:16]


class Ledger:
    """Incremental, thread-safe reader of Claude Code transcripts.

    Use :func:`ledger_for` rather than constructing one directly, so that
    everything in one process shares one instance and one scan.
    """

    def __init__(self, backup_root: Path, config_dir: Path | None = None):
        self.cache_path = backup_root / "cache" / CACHE_FILENAME
        self.log_path = backup_root / "claude-swap.log"
        self.projects_dir = (config_dir or get_claude_config_home()) / "projects"

        # Held while scanning. Readers do not take it: they work on whatever
        # list is current, and a scan only ever appends or swaps in new lists.
        self._scan_lock = threading.Lock()
        self._last_refresh = 0.0

        # Per transcript, keyed by _file_key(path): how far it has been read
        # and what was last seen in it. Keys:
        #   "ino"  - inode, to notice a file replaced under the same name
        #   "off"  - byte offset of the next unread line
        #   "n"    - prompts counted so far in this session (numbers keys)
        #   "last" - key of the latest prompt (requests that follow belong to it)
        #   "prev" - time of the latest user or assistant record: what the
        #            next new request was triggered by (its send time)
        self._files: dict[str, dict] = {}
        self._requests: list[_Request] = []
        # Message id -> index in self._requests, so a response seen again (a
        # later content block, or a copy in another file) is not counted
        # twice. Rebuilt whenever self._requests is rebuilt.
        self._by_msg_id: dict[str, int] = {}
        # Prompt key -> [ts, session, project]. A list, not a tuple, because
        # it round-trips through JSON.
        self._prompts: dict[str, list] = {}
        # Session id -> [(prompt ts, prompt key), ...] sorted by time, for
        # finding a subagent's parent prompt without a scan of every prompt.
        # Derived from self._prompts, never saved.
        self._session_prompts: dict[str, list[tuple[float, str]]] = {}
        # Session id -> [accountUuid, organizationUuid, first request sent,
        # transcript begins]. Made at the session's first newly counted
        # request: its send time, the first timestamp of the file it was read
        # from, and the latest ``session-owner`` record that file had shown by
        # then (None until one is read). Decides whether a session
        # ran on its own login (``cswap run``). Kept while any of the
        # session's transcripts is, so a quiet spell cannot reset the start.
        self._sessions: dict[str, list] = {}
        # (ts, from slot, to slot) for every switch in claude-swap.log, oldest first.
        self._switches: list[tuple[float, str, str]] = []
        # Times of every logged slot renumbering (move, swap, remove), sorted.
        self._renumbers: list[float] = []

        self._load_cache()

    # -- on-disk cache ----------------------------------------------------

    def _load_cache(self) -> None:
        """Load the previous run's ledger. Anything unreadable starts empty."""
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
            return
        # The cache is only ever written by us, but a damaged one must not
        # break every later run (refresh() swallows errors, so a bad entry
        # would never be rewritten): anything of the wrong shape is dropped,
        # and a file or session dropped here is simply read again.
        self._files = {
            key: info for key, info in _dict_or_empty(raw.get("files")).items()
            if isinstance(info, dict) and isinstance(info.get("off"), int)
        }
        self._prompts = {
            key: meta for key, meta in _dict_or_empty(raw.get("prompts")).items()
            if isinstance(meta, list) and len(meta) == 3 and _is_number(meta[0])
        }
        self._sessions = {
            key: meta for key, meta in _dict_or_empty(raw.get("sessions")).items()
            if isinstance(meta, list) and len(meta) == 4
            and all(v is None or isinstance(v, str) for v in meta[:2])
            and _is_number(meta[2]) and _is_number(meta[3])
        }
        requests = []
        for row in raw.get("requests") or []:
            try:
                requests.append(_Request(*row))
            except TypeError:
                continue  # wrong length: a damaged row, skip it
            if not (_is_number(requests[-1].ts) and _is_number(requests[-1].sent_ts)):
                requests.pop()
        self._requests = requests
        self._reindex()

    def _save_cache(self) -> None:
        """Write the ledger atomically, readable by this user only."""
        data = {
            "version": CACHE_VERSION,
            "files": self._files,
            "requests": self._requests,  # NamedTuples serialise as lists
            "prompts": self._prompts,
            "sessions": self._sessions,
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.cache_path.with_name(f".{CACHE_FILENAME}.{os.getpid()}.tmp")
        old_umask = os.umask(0o077)
        try:
            tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.cache_path)
        except OSError as e:
            # The ledger is a cache. Losing it means a rescan next time.
            _logger.debug("token ledger save failed: %s", e)
        finally:
            os.umask(old_umask)

    def _reindex(self) -> None:
        """Rebuild the lookups derived from ``_requests`` and ``_prompts``."""
        self._by_msg_id = {
            request.msg_id: i for i, request in enumerate(self._requests) if request.msg_id
        }
        by_session: dict[str, list[tuple[float, str]]] = defaultdict(list)
        for key, (prompt_ts, session, _project) in self._prompts.items():
            by_session[session].append((prompt_ts, key))
        for entries in by_session.values():
            entries.sort()
        self._session_prompts = dict(by_session)

    # -- scanning ---------------------------------------------------------

    def refresh(self, *, force: bool = False) -> None:
        """Read any transcript lines written since the last refresh.

        Throttled to one scan per :data:`REFRESH_MIN_S` unless ``force``.
        If another thread is already scanning, returns at once rather than
        waiting. Never raises: the counts are informational, so a failure is
        logged and the previous data is kept rather than breaking the caller.
        """
        now = time.time()
        if not force and now - self._last_refresh < REFRESH_MIN_S:
            return
        if not self._scan_lock.acquire(blocking=False):
            return
        try:
            self._last_refresh = now
            self._scan_all(now)
        except Exception as e:  # noqa: BLE001 - see docstring
            _logger.warning("token ledger refresh failed: %s", e)
        finally:
            self._scan_lock.release()

    def _scan_all(self, now: float) -> None:
        """Walk every transcript, read new lines, prune old data, save."""
        cutoff = now - RETENTION_S
        self._load_switches()
        if not self.projects_dir.is_dir():
            return  # Claude Code never ran here, or a custom config home

        changed = False
        paths_seen: set[str] = set()

        for path in sorted(self.projects_dir.rglob("*.jsonl"), key=_transcript_order):
            try:
                stat = path.stat()
            except OSError:
                continue  # deleted between listing and stat
            if stat.st_mtime < cutoff:
                continue  # untouched for longer than we keep history

            key = _file_key(path)
            paths_seen.add(key)
            info = self._files.get(key)
            file_was_replaced = info is not None and (
                info.get("ino") != stat.st_ino or stat.st_size < info.get("off", 0)
            )
            if info is None or file_was_replaced:
                # New file, or a different file now under this name (another
                # inode, or shorter than where we stopped): read it from the
                # start. Requests already counted from the old file stay
                # counted, and the message-id check stops them counting twice.
                info = {"ino": stat.st_ino, "off": 0, "n": 0, "last": None, "prev": None}
                self._files[key] = info
            # Which session the file belongs to, so the session's entry is
            # kept while the file is (see _prune).
            info["s"] = _session_of(path)
            if stat.st_size == info["off"]:
                continue  # nothing new
            try:
                self._scan_file(path, info)
            except OSError:
                continue  # cannot be opened: the rest is still read, this one next time
            changed = True

        # Forget files that were deleted or have aged out.
        for gone in set(self._files) - paths_seen:
            del self._files[gone]
            changed = True

        if changed:
            self._prune(cutoff)
            self._save_cache()

    def _prune(self, cutoff: float) -> None:
        """Drop requests older than ``cutoff``, and prompts nothing refers to."""
        self._requests = [r for r in self._requests if r.ts >= cutoff]
        referenced = {r.prompt_key for r in self._requests}
        self._prompts = {
            key: meta
            for key, meta in self._prompts.items()
            if meta[0] >= cutoff or key in referenced
        }
        live_sessions = {r.session for r in self._requests} | {
            info.get("s") for info in self._files.values()
        }
        self._sessions = {
            session: meta for session, meta in self._sessions.items()
            if session in live_sessions
        }
        self._reindex()

    def _scan_file(self, path: Path, info: dict) -> None:
        """Read new complete lines of one transcript and record what they cost."""
        is_subagent = path.parent.name == "subagents"
        session = _session_of(path)

        with open(path, "rb") as fh:
            fh.seek(info["off"])
            data = fh.read()

        # Only whole lines. Claude Code may be partway through writing the
        # last one, and that one is read on the next refresh.
        last_newline = data.rfind(b"\n")
        if last_newline < 0:
            return
        info["off"] += last_newline + 1

        for raw_line in data[: last_newline + 1].splitlines():
            # A cheap byte test before parsing. Most lines are neither a
            # user record (a prompt or a tool result) nor a reply with usage,
            # and transcripts can be large. The parsed "type" below is what
            # really decides.
            # Until the file's first timestamp is known (when the transcript
            # begins, whatever its record type), every line is parsed.
            if (
                info.get("first") is not None
                and b'"output_tokens"' not in raw_line
                and b'"type":"user"' not in raw_line
                and b'"session-owner"' not in raw_line
            ):
                continue
            try:
                record = json.loads(raw_line)
            except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
                continue
            if not isinstance(record, dict):
                continue
            record_type = record.get("type")
            if record_type == "session-owner":
                # Carries no timestamp, and triggers no request.
                self._record_owner(record, session, info)
                continue
            ts = _parse_iso_timestamp(record.get("timestamp"))
            if ts is not None and info.get("first") is None:
                info["first"] = ts  # when this transcript begins
            if record_type not in ("user", "assistant") or ts is None:
                continue

            if record_type == "user":
                self._record_prompt(record, ts, session, info, is_subagent)
            else:
                self._record_request(record, ts, session, info, is_subagent)
            # Whatever this record was, the next new request was triggered no
            # earlier than now: a prompt, a tool result, or the reply before.
            info["prev"] = ts

    def _record_owner(self, record: dict, session: str, info: dict) -> None:
        """Note which login this transcript says it runs under.

        The file remembers its latest owner record, for the session's first
        request to take (see _record_request). A session whose entry was made
        before any owner record was read takes this one.
        Only the account and organisation ids are kept, never an email.
        """
        account = record.get("accountUuid")
        if not isinstance(account, str) or not account:
            return
        org = record.get("organizationUuid")
        owner = [account, org if isinstance(org, str) else ""]
        info["owner"] = owner
        meta = self._sessions.get(session)
        if meta is not None and meta[0] is None:
            meta[0], meta[1] = owner

    def _record_prompt(
        self, record: dict, ts: float, session: str, info: dict, is_subagent: bool
    ) -> None:
        """Start a new Prompt if this user record is something a person typed.

        In a subagent transcript, "user" records are the parent agent's
        instructions, not a person's, so they never start a prompt.
        """
        if is_subagent or not _is_user_prompt(record):
            return
        info["n"] = info.get("n", 0) + 1
        prompt_key = f"{session}:{info['n']}"
        info["last"] = prompt_key
        self._prompts[prompt_key] = [ts, session, _project_name(record.get("cwd"))]
        bisect.insort(self._session_prompts.setdefault(session, []), (ts, prompt_key))

    def _record_request(
        self,
        record: dict,
        ts: float,
        session: str,
        info: dict,
        is_subagent: bool,
    ) -> None:
        """Add the API request behind this assistant record to the ledger.

        A record whose model, message id or token counts are not of the type
        read here is left out, so one odd record cannot stop the scan.
        """
        message = _dict_or_empty(record.get("message"))
        usage = message.get("usage")
        model = message.get("model")
        message_id = message.get("id")
        if (
            not isinstance(usage, dict)
            or not isinstance(model, str)
            or model == _SYNTHETIC_MODEL
            or not (message_id is None or isinstance(message_id, str))
        ):
            return

        counts = [_token_count(usage.get(name)) for name in _USAGE_FIELDS]
        if None in counts:
            return
        input_tokens, cache_read, cache_write, output_tokens = counts

        if message_id and message_id in self._by_msg_id:
            # Seen before: a later content block of the same response, or a
            # copy in a resumed or forked session's file. Count it once. The
            # blocks normally repeat the same usage, but if a later one
            # reports more output, keep that (the response was still growing
            # when the earlier block was written).
            index = self._by_msg_id[message_id]
            counted = self._requests[index]
            if output_tokens > counted.output_tokens:
                self._requests[index] = counted._replace(output_tokens=output_tokens)
            return

        # When was this request sent? See the module docstring and
        # _MAX_REQUEST_S. The send time decides which account paid.
        trigger_ts = info.get("prev")
        if trigger_ts is not None and 0 <= ts - trigger_ts <= _MAX_REQUEST_S:
            sent_ts = trigger_ts
        else:
            sent_ts = ts

        if is_subagent:
            # A subagent's file has no prompts of its own. Charge its
            # requests to the parent session's latest prompt at that time.
            prompt_key = self._prompt_before(session, ts)
        else:
            prompt_key = info.get("last")

        if session not in self._sessions:
            # The session's first request counted here: its start, and the
            # login its file had named by then. Copies of an older session's
            # records were caught by the message-id check above, so they do
            # not move the start back.
            owner = info.get("owner") or [None, None]
            begins = info.get("first")
            self._sessions[session] = [
                owner[0], owner[1], sent_ts, begins if begins is not None else sent_ts
            ]

        if message_id:
            self._by_msg_id[message_id] = len(self._requests)
        self._requests.append(_Request(
            ts=ts,
            sent_ts=sent_ts,
            session=session,
            prompt_key=prompt_key,
            model=model,
            msg_id=message_id,
            input_tokens=input_tokens,
            cache_read=cache_read,
            cache_write=cache_write,
            output_tokens=output_tokens,
        ))

    def _prompt_before(self, session: str, ts: float) -> str | None:
        """Key of the latest prompt in ``session`` sent at or before ``ts``."""
        entries = self._session_prompts.get(session) or []
        # The first entry later than (ts, anything) sits at index i, so the
        # one before it is the latest at or before ts. chr(0x10FFFF) sorts
        # after every real key, so a prompt at exactly ts counts as "before".
        i = bisect.bisect_right(entries, (ts, chr(0x10FFFF)))
        return entries[i - 1][1] if i else None

    def _load_switches(self) -> None:
        """Re-read every account switch from claude-swap.log and its backups.

        ``switcher.py`` logs these lines, and ``logging_config`` stamps them
        with logging's default ``%(asctime)s``: local time, no zone. They are
        parsed as local time to match.

        The log rotates at 1 MB into ``claude-swap.log.1`` .. ``.3`` (``.3``
        oldest). Those are read oldest first, so switches older than the
        current file still credit requests from that time correctly.
        """
        log_files = [
            self.log_path.with_name(f"{self.log_path.name}.{n}")
            for n in range(_LOG_BACKUPS, 0, -1)
        ] + [self.log_path]

        switches: list[tuple[float, str, str]] = []
        renumbers: list[float] = []
        for log_file in log_files:
            try:
                with open(log_file, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        renumber = _RENUMBER_LINE.match(line)
                        if renumber:
                            when = datetime.strptime(renumber.group(1), "%Y-%m-%d %H:%M:%S")
                            renumbers.append(when.timestamp() + int(renumber.group(2)) / 1000)
                            continue
                        match = _SWITCH_LINE.match(line)
                        if not match:
                            continue
                        when = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
                        switch_ts = when.timestamp() + int(match.group(2)) / 1000
                        switches.append((switch_ts, match.group(3), match.group(4)))
            except OSError:
                continue  # no such backup (or no log yet): nothing to add
        # Normally already in order. Sorting guards against a clock change.
        switches.sort()
        renumbers.sort()
        self._switches = switches
        self._renumbers = renumbers

    # -- queries ----------------------------------------------------------

    def account_at(self, ts: float, current: str | None = None) -> str | None:
        """Which cswap slot was active at ``ts``?

        Before the first logged switch, the answer is that switch's *from*
        account. With no switches logged at all, it is ``current``.
        """
        if not self._switches:
            return current
        # Index of the first switch later than ts; the one before it is the
        # latest switch at or before ts.
        i = bisect.bisect_right(self._switches, (ts, chr(0x10FFFF), chr(0x10FFFF)))
        return self._switches[i - 1][2] if i else self._switches[0][1]

    def _in_todays_slot_numbers(self, ts: float) -> bool:
        """Is :meth:`account_at`'s answer for ``ts`` in today's slot numbers?

        A switch line speaks in the slot numbers of its day. The answer for
        ``ts`` is taken from one switch, the latest at or before ``ts`` or
        else the first, so it is in today's numbers only if no ``move``,
        ``swap`` or ``remove`` was logged since that switch. With no switch
        logged the answer is the current account, which always is.
        """
        if not self._switches or not self._renumbers:
            return True
        i = bisect.bisect_right(self._switches, (ts, chr(0x10FFFF), chr(0x10FFFF)))
        answered_by = self._switches[max(i - 1, 0)][0]
        return self._renumbers[-1] < answered_by

    def _own_login_sessions(
        self, current: str | None, logins: dict[tuple[str, str], str] | None
    ) -> dict[str, str]:
        """Session id -> slot, for every session that ran on its own login.

        ``logins`` maps a stored account's ``(accountUuid, organizationUuid)``
        to its slot. A session whose owner is one of those accounts, but not
        the one active when the session started, ran in a ``cswap run``
        profile (see "Sessions on their own login" above).
        """
        if not logins:
            return {}
        by_account: dict[str, str | None] = {}
        for (account, _org), slot in logins.items():
            # The same account in two organisations is two slots, so the
            # account id alone names a slot only when it names one.
            by_account[account] = slot if account not in by_account else None
        pinned: dict[str, str] = {}
        for session, (account, org, first_sent, begins) in self._sessions.items():
            if not account:
                continue
            if not self._in_todays_slot_numbers(min(first_sent, begins)):
                # The log names the account active at the session's start by
                # an older number, which cannot be compared with the owner's
                # slot of today: credited by time.
                continue
            if org:
                # An organisation on both sides must match: another org is
                # another plan. A stored login without one matches any.
                owner_slot = logins.get((account, org)) or logins.get((account, ""))
            else:
                owner_slot = by_account.get(account)
            if owner_slot is None:
                continue  # not a stored account: credited by time
            if (
                self.account_at(begins, current) != owner_slot
                and self.account_at(first_sent, current) != owner_slot
            ):
                pinned[session] = owner_slot
        return pinned

    def _account_for(
        self, request: _Request, current: str | None, pinned: dict[str, str]
    ) -> str:
        """The account that paid for ``request``, ``"?"`` when unknown."""
        if request.session in pinned:
            return pinned[request.session]
        return self.account_at(request.sent_ts, current) or "?"

    def _just_after_switch(self, ts: float) -> bool:
        """Was ``ts`` within :data:`UNCERTAIN_AFTER_SWITCH_S` after a switch?

        A request sent then may still have used the old login, if Claude Code
        had not picked up the new one yet. See "Known limitation" above.
        """
        # Index of the first switch later than ts; the one before it is the
        # latest switch at or before ts.
        i = bisect.bisect_right(self._switches, (ts, chr(0x10FFFF), chr(0x10FFFF)))
        return i > 0 and ts - self._switches[i - 1][0] < UNCERTAIN_AFTER_SWITCH_S

    def prompts(
        self,
        since: float = 0.0,
        current: str | None = None,
        logins: dict[tuple[str, str], str] | None = None,
    ) -> list[Prompt]:
        """Every prompt with a request at or after ``since``, oldest first.

        ``current`` is the active slot. It is used to credit requests when
        claude-swap.log has no switches (see :meth:`account_at`). ``logins``
        maps each stored account's ``(accountUuid, organizationUuid)`` to its
        slot, so that ``cswap run`` sessions are credited to their own
        account (see :meth:`_own_login_sessions`).
        """
        pinned = self._own_login_sessions(current, logins)
        by_key: dict[str, Prompt] = {}
        for request in self._requests:
            if request.ts < since:
                continue
            # A request before the session's first recognised prompt (e.g. a
            # transcript first read mid-session) collects under "<session>:0".
            key = request.prompt_key or f"{request.session}:0"
            prompt = by_key.get(key)
            if prompt is None:
                prompt_ts, session, project = self._prompts.get(key) or [
                    request.ts, request.session, ""
                ]
                prompt = by_key[key] = Prompt(
                    key=key, session=session, ts=prompt_ts, project=project
                )

            account = self._account_for(request, current, pinned)
            if prompt.account is None:
                prompt.account = account  # whoever served the first request
            share = prompt.accounts.setdefault(
                account, {"calls": 0, "sent": 0, "received": 0}
            )
            share["calls"] += 1
            share["sent"] += request.sent
            share["received"] += request.output_tokens

            prompt.calls += 1
            prompt.sent += request.sent
            prompt.received += request.output_tokens
            prompt.cache_read += request.cache_read
            prompt.peak_context = max(prompt.peak_context, request.sent)
            model = request.model or "?"
            prompt.models[model] = prompt.models.get(model, 0) + 1
        return sorted(by_key.values(), key=lambda p: p.ts)

    def totals(
        self,
        since: float,
        current: str | None = None,
        logins: dict[tuple[str, str], str] | None = None,
    ) -> dict[str, dict]:
        """Per-slot totals since ``since``.

        ``{slot: {sent, received, calls, prompts, cache_read, uncertain_calls,
        uncertain_sent}}``.

        Summed request by request, so a prompt that a switch split puts each
        request's tokens on the account that paid for it. ``prompts`` counts
        the prompts an account served at least one request of; a split prompt
        therefore counts once under each of its accounts. Requests with no
        known account are listed under ``"?"``.

        ``uncertain_calls`` / ``uncertain_sent`` are the part of ``calls`` /
        ``sent`` that was sent within :data:`UNCERTAIN_AFTER_SWITCH_S` after a
        switch. They are credited to the new account, which is right only if
        Claude Code adopted the new login at once (see the module docstring).
        Requests of a session on its own login (``cswap run``) never are.
        ``current`` and ``logins`` are as for :meth:`prompts`.
        """
        pinned = self._own_login_sessions(current, logins)

        def empty() -> dict:
            return {
                "sent": 0, "received": 0, "calls": 0, "prompts": 0, "cache_read": 0,
                "uncertain_calls": 0, "uncertain_sent": 0,
            }

        by_account: dict[str, dict] = defaultdict(empty)
        prompts_seen: dict[str, set[str]] = defaultdict(set)
        for request in self._requests:
            if request.ts < since:
                continue
            account = self._account_for(request, current, pinned)
            row = by_account[account]
            row["sent"] += request.sent
            row["received"] += request.output_tokens
            row["calls"] += 1
            row["cache_read"] += request.cache_read
            if request.session not in pinned and self._just_after_switch(request.sent_ts):
                row["uncertain_calls"] += 1
                row["uncertain_sent"] += request.sent
            prompts_seen[account].add(request.prompt_key or f"{request.session}:0")
        for account, keys in prompts_seen.items():
            by_account[account]["prompts"] = len(keys)
        return dict(by_account)


# One Ledger per backup root, shared by everything in this process.
_LEDGERS: dict[str, Ledger] = {}
_LEDGERS_LOCK = threading.Lock()


def ledger_for(backup_root: Path) -> Ledger:
    """Return the shared :class:`Ledger` for ``backup_root``, creating it once."""
    with _LEDGERS_LOCK:
        key = str(backup_root)
        if key not in _LEDGERS:
            _LEDGERS[key] = Ledger(backup_root)
        return _LEDGERS[key]


def human(n: int | float) -> str:
    """Return a short token count: 2900000000 -> "2.9G", 812 -> "812".

    1234567 reads "1.2M" and 45200 "45.2k". The unit is picked after
    rounding, so 999950 reads "1.0M", not "1000.0k", and a figure stays
    within six characters below 999.95G.
    """
    n = float(n)
    if round(n) < 1000:
        return f"{n:.0f}"
    for suffix, divisor in (("k", 1e3), ("M", 1e6)):
        scaled = round(n / divisor, 1)
        if scaled < 1000:
            return f"{scaled:.1f}{suffix}"
    return f"{n / 1e9:.1f}G"


def short_model(model: str | None) -> str:
    """Short model name for tables: "claude-opus-5-5" -> "opus 5.5"."""
    if not model:
        return "?"
    name = model.removeprefix("claude-")
    return re.sub(r"-(\d+)-(\d+)$", r" \1.\2", name)
