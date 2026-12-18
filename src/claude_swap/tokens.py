"""Token counts read from Claude Code's local session logs.

Claude Code writes every conversation to a JSON Lines transcript under
``<config home>/projects/<project>/<session id>.jsonl``. Subagent
conversations go to files below ``<session id>/`` next to it:
``subagents/<name>.jsonl`` and ``subagents/workflows/<run>/<name>.jsonl``.
Each assistant record carries the API ``usage`` block for the request that
produced it. This module reads those files incrementally, within a time
budget, and keeps a ledger of what each request cost, who paid for it, and how
much each account spent per hour and model over the last ``HISTORY_DAYS``. The
layout and field names described here are as read from Claude Code 2.1.287
transcripts, and the ``session-owner`` records as 2.1.331 and 2.1.332 write
them.

Privacy
-------
Only numbers, model ids, timestamps, opaque session and message ids and the
project *folder name* are kept. Prompt text, reply text and tool output are
never stored, returned or logged. A line is parsed only to read those fields.

Transcript paths are not stored either. They contain the home directory, and
Claude Code's project folder names spell out the full working directory
(``-Users-<name>-code-app``). The ledger file remembers each transcript under
a hash of its path instead (see :func:`_file_key`). Accounts are stored as
hashes of their identity (:func:`identity_tag`), never as an email, and the
login a session runs under as hashes of its account and organization ids
(:func:`_login_hash`), never as the ids.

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

One notion of time
------------------
A request's *send time* decides everything: which account paid, which usage
window it falls in, which hour it is rolled into, and whether ``--hours``
includes it. The transcript only stamps a reply with the time it was
*written*, which can be many seconds after the request left, so the send
time is taken from the record that triggered the request: the user's prompt
or the tool result just before the reply (:data:`_MAX_REQUEST_S` says when
that guess is not trusted). A ``system`` record of subtype ``api_error``
announces a retry ``retryInMs`` later; the retried request is the one that
counts, so its send time moves to then.

Which account paid
------------------
Each request is credited to the account that was active when it was sent.
Account changes are read from the lines cswap writes to ``claude-swap.log``:
a switch (``Switched from account A to B``), a forced or first activation
(``Activated account N (...)``), a plain ``Added account N: ...`` or
``Updated credentials for account N: ...`` (``cswap add`` stored the login
Claude Code is using and made N the active account), and the slot changes
that renumber accounts (``Swapped slots``, ``Moved slot``, ``Removed account``,
``Added account``). An add ``from`` a token or API key (``cswap add-token``)
or ``by sign-in`` only renumbers, and ``Updated credentials ... by sign-in``
changes no account (when it rewrites the live login, cswap also logs an
activation). Claude Code signs in before ``cswap add`` records the login, so
requests sent in between stay with the account that was active before. Every
line is kept in the ledger once seen, so log rotation cannot lose it.

Slots are numbers that ``swap``, ``move`` and ``remove`` reassign, so the
ledger credits *identities* (email and organization, hashed), not slots. The
caller passes today's slot-to-identity roster; the slot changes are replayed
backwards from it, so a switch logged a month ago resolves to the account that
held that slot at the time. A removed slot is resolved through the ``Added
account`` line that later put an account back; when none follows, its tokens
stay under a tag of the removed email.

Because crediting is per request, one prompt can be split between two
accounts when a switch lands while it is being answered. Its accounts
(:attr:`Prompt.accounts`) come in the order they first served it by send
time, as do a prompt's models (:attr:`Prompt.models`), whatever order the
transcripts were read in.

Sessions on their own login (``cswap run``)
-------------------------------------------
``cswap run N`` starts Claude Code in a profile of its own, signed in to
account N whatever the default login is, and with ``run.shareHistory`` (on
by default) it writes its transcripts into the same ``projects/`` folder.
Crediting such a session by the log would put its requests on whichever
account the *default* login had at the time.

Transcripts of Claude Code 2.1.331 and 2.1.332 carry ``session-owner``
records naming the ``accountUuid`` and ``organizationUuid`` the session runs
under; a session without one is credited by time. The owner is set when the
session starts and is not updated after a switch (in 289 local transcripts
it never changed within one), so it cannot be used per request. It does tell
the two kinds of session apart. A session's owner is the record in effect at
its start (below): the latest one its main transcript holds before that
request, else the first one after it. So a record copied ahead of a resumed
session's own would not name it, and a later record would move no request of
the session. A subagent transcript's record names the session only while its
main transcript holds none. The caller passes the stored logins with the
roster (:attr:`Roster.logins`), and an owner names the identity of the
stored login it matches. A session whose owner's identity was active neither
when its transcript begins nor when it starts is credited to that identity,
every request of it, and none of them is *uncertain*. Both times are checked
because each alone misleads: a resumed or forked transcript begins with
records copied from an older session, and a default-login session can be
opened just before a switch and send its first request after it. Identities
are compared, not slot numbers, so a renumbering changes nothing. Strictly
this finds a session whose owner differs from the account cswap had active,
which in practice is a ``cswap run`` one; for a default-login session after
a ``/login`` cswap did not see, the owner is still the better guess. An
owner no stored login matches is credited by time. Where the roster cannot
name the owner's identity (its account was removed since, or the roster
holds the live slot alone, as ``cswap status`` sums with), the session keeps
what the last refresh decided for that owner: credited to it, so its
requests show as ``?`` once that account is removed, or by time. A session
whose owner changed since, because a record was read or its start moved, is
decided again by the next roster that names the new owner, and goes by time
until then.

A session starts at its first request that no other session's transcript
also holds: a resumed or forked session copies earlier records with their
message ids and send times, so its copies never start it, whichever file is
read first. A session whose every request another also holds starts at its
first request. A request several sessions hold counts as sent in each of
them that had started by its send time, or in each of them when none had
(a fork whose original went on sending), and goes to their owner's
identity when all of those sessions are credited to the same one, else by
time. A session that holds nothing but copies reads the same whether it is
a resume that sent nothing or an original that stopped and was resumed;
taken as the latter, it decides its copies alone when the sessions holding
them besides it started later.

Known limitation: when a running Claude Code adopts a switch
-------------------------------------------------------------
Crediting by send time assumes a running Claude Code uses the new login from
its first request after cswap writes it. The transcripts do not record which
login a request used, so this cannot be checked from the logs. Claude Code
2.1.332 does compare ``.credentials.json``'s modification time with the last
one it saw, and drops its cached login when it changed; how often that check
runs was not traced. cswap's README says that on Linux and Windows Claude Code
re-reads the credentials file when it changes, and that on macOS it caches the
Keychain login for about 30 seconds. Requests sent within
:data:`UNCERTAIN_AFTER_SWITCH_S` after a switch are reported as *uncertain*.
Measured on one machine during an auto-switch rotation that changed accounts
every few minutes (reported on issue #612), an account whose fresh usage
reading showed no open 5-hour window was credited 89 requests from the last
five hours, so a running session (most of them from the VS Code extension) can
keep an old login far longer than that band. ``cswap list`` shows the server's
figures beside these counts; where they disagree, the server is right about
who paid. To test it by hand: start a long task, ``cswap switch`` part-way
through, and watch both accounts' usage (``cswap list``). The account whose
usage rises in the next minute is the one paying.

Not visible here: usage that never passed through this computer (claude.ai,
another machine on the same account), Claude Code processes whose
``projects/`` is not the one read here (a ``cswap run`` session with
``run.shareHistory`` off among them), requests Claude Code writes no usage
block for (compaction, title generation and away summaries may be among
them), transcripts Claude Code deleted before the first scan, and a login
changed outside cswap until ``cswap add`` records it.

Duplicate records
-----------------
One API response can appear more than once:

* inside one file, Claude Code writes one record per content block (text,
  tool call, ...), and each repeats the response's message id and usage;
* across files, a resumed or forked session, or a resumed subagent, starts a
  new transcript that copies earlier records, message ids included;
* when Claude Code 2.1.287 or 2.1.346 continues a compacted session in a new
  transcript, the summary there is followed by a copy of a reply from before
  the compaction, with that reply's time and message id and all four usage
  counts 0.

Every response is therefore counted once per *ledger*, by message id, however
many files it appears in. On a sample of 330 real transcripts, counting once
per file instead overstated "sent" by about 2%. A repeat keeps the earliest
send time, the largest output and the input sizes (input, cache read and
cache write as one) of the copy that sent the most, the one read first on a
tie. No two other copies of a reply in transcripts of 2.1.287 and 2.1.346
differ in their input sizes, so the result does not depend on the order files
are read.

A reply whose four usage counts are all 0 made no request; in those
transcripts the copies above are the only such replies. It is skipped where
it is read: it is not counted, does not merge with its reply, and is no
request of the session it sits in, so it neither starts that session nor
places its owner records ("Sessions on their own login"). Nor is its time
taken for when its transcript begins or when the next request was triggered
("One notion of time"): it is that of a reply that may be older than the
transcript. A record Claude Code made up locally (:data:`_SYNTHETIC_MODEL`)
is no reply: it is no request whatever its counts, and its time is taken as
any other record's.

Older history
-------------
Requests are kept one by one for :data:`RETENTION_S`. Older ones are folded
into hourly sums per account and model (``hours``: input, cache-read,
cache-write and output tokens) kept for :data:`HISTORY_DAYS`; a span that
starts before the fold line (``ingestFrom``) adds them
(:meth:`Ledger.span_totals`). Hourly sums count whole hours: a span adds the
hour that holds its start and leaves out the hour that holds its end, even
when that hour also holds its start, so spans that meet share no hour. The
fold runs only after a scan that read every transcript to its end, so a copy
of a response read later is still recognised; a request older than the fold
line is dropped at ingest as a copy of one already counted. A scan after a
pause longer than Claude Code's ``cleanupPeriodDays`` moves ``historyFrom``
up to the cleanup line: a transcript written during the pause may have been
deleted unread.

The hourly sums exist nowhere else once Claude Code has deleted the
transcripts behind them, so the ledger is kept in the backup root's
``history/`` (:data:`CACHE_FILENAME`), never in ``cache/``, which a
migration of the backup root may wipe. Each ``projects/`` folder read has a
ledger of its own (:func:`_ledger_names`), so the transcripts of another
``CLAUDE_CONFIG_DIR`` keep a history apart. Without a ledger file, the
first refreshes build it from the transcripts, back to Claude Code's
cleanup line. The ledger ``cswap tokens`` of releases 1.6.0 and 1.7.0 keeps in
``cache/tokens_ledger.json`` is neither read nor written. ``modelsFrom`` is
the time from which the sums per model are complete, the history start in a
ledger built from the transcripts; a sum restricted to a model that reaches
back before it is incomplete. A ledger file this build cannot read is renamed
aside (``.unusable-<mtime>``) rather than written over, and one a later build
wrote is left alone, its figures shown as failed.

Past 5-hour windows
-------------------
A 5-hour window "starts when you send your first message, and your limit
resets in full five hours later" (Anthropic help article 11647753), on a
ten-minute grid: resets read at 22:50:00 and 21:30:00, and one window whose
first request from here went out at 19:18:48Z reset at 00:09:59Z, so the
start is floored. Before requests are folded, every window that opened
before the new fold line is stored once per account (``windows``) with its
per-model totals, counted from the requests on both sides of the line. A
window is *observed* when a recorded usage reading gave its reset, else
*rebuilt*: it opens at the ten-minute floor of the first request after the
previous window reset. An observed window replaces a rebuilt one that would
overlap it, and the requests before it then belong to no stored window.
Where an account has no stored window yet, or ``historyFrom`` has moved past
its last one, its series starts again at the first request known to follow
five quiet hours inside the history. An account removed and never added
again is credited by its email alone (``removed:``), while its recorded
readings keep its whole identity, so its observed windows hold none of its
requests.

A view reads the windows opened since the last fold as the next folds
would store them, placed by the recorded readings alone
(:meth:`Ledger.five_hour_history`). The floor rule rests on the one window
above, so a view draws an account's rebuilt windows only once its readings
confirm the rule for it (:func:`rebuild_confirmed`): its requests kept one
by one, rebuilt into windows without the readings, end within a minute of
each reset they reach that a recorded reading or the stored usage reading
gives, at least three times, and the recorded readings go back a week. The
check is made only after a read of every transcript, since a request still
unread can move the windows rebuilt without it, and so confirm a rebuild
the full read refutes; until then the rebuilt windows are not confirmed.
It is made anew on each call and nothing of it is stored.

Reading within a time budget
----------------------------
A first read of a month of transcripts takes far longer than a command may
run (18 s for 3.3 GB measured, CPU-bound), so a refresh reads newest files
first in :data:`READ_CHUNK` pieces and stops at its deadline. Each file's
read offset is remembered, so the next refresh continues where this one
stopped; a figure whose span starts before the newest unread file's
modification time is reported as incomplete (a lower bound) until then, and
when the deadline cut the listing of the files itself, so is every figure
whose span began before the scan. A transcript that cannot be opened counts
as unread until it can be, so the fold waits for it. Once a scan has listed
and read every file, refreshes are throttled to one per
:data:`REFRESH_MIN_S` across processes, and a refresh that finds another
process scanning returns at once. A scan that ends with nothing read or
changed since the ledger file was loaded or last saved does not rewrite it,
which on a heavy ledger is tens of megabytes; it records only when it
started, in a stamp beside that file (``<ledger file>.scanned``), and a load
takes the stamp as the last scan while the ledger file is the one it names,
for the throttle and for the pause rule above.
"""

from __future__ import annotations

import bisect
import calendar
import functools
import hashlib
import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from operator import attrgetter, itemgetter
from pathlib import Path
from stat import S_ISREG
from typing import NamedTuple

from claude_swap.fsutil import atomic_write_bytes, make_private_dir
from claude_swap.locking import FileLock
from claude_swap.paths import (
    get_claude_config_home,
    get_default_claude_config_home,
    get_history_dir,
)

_logger = logging.getLogger("claude-swap")

# The ledger of the default profile's transcripts and its lock, in the backup
# root's history/ (paths.get_history_dir). Another projects/ folder has a
# ledger of its own (_ledger_names).
CACHE_FILENAME = "tokens.json"
LOCK_FILENAME = ".tokens.lock"
# The layout _save_cache writes; bump it when that changes. A file of another
# version is not read (_load_cache).
CACHE_VERSION = 1

# How long requests are kept one by one: a full weekly window plus a day of
# slack for a window that reset late.
RETENTION_S = 8 * 86400

# How long the hourly per-account sums are kept: a year of billing periods
# plus a month of slack. Claude Code deletes the transcripts behind them, so
# a dropped sum cannot be rebuilt.
HISTORY_DAYS = 400
HISTORY_S = HISTORY_DAYS * 86400

# Minimum seconds between two transcript scans, across processes (the last
# scan's start is in the ledger file, or in the stamp beside it). The watch
# screen redraws often, and a shell may run several cswap commands in a row.
REFRESH_MIN_S = 15.0

# Transcripts are read in pieces of this size, with the deadline checked in
# between. Measured over a 7 GB corpus, a piece of this size takes about
# 0.05 s at worst, which bounds how far a refresh can overrun its deadline.
READ_CHUNK = 2 * 1024 * 1024

# How long a command lets the refresh read, counted from the command's start
# (``deadline_for``), and the least it reads once started.
SCAN_BUDGET_S = 3.0
MIN_SCAN_S = 0.3
# Reserved at the end of the budget for folding and saving the ledger: a
# floor plus a share per raw request, since the save is a JSON dump whose
# time grows with the rows (measured 0.19 s for 88k rows, 0.7 s for 200k).
SAVE_RESERVE_S = 0.4
SAVE_RESERVE_PER_REQUEST_S = 3e-6

# The longest gap between a request's trigger and its reply that is trusted
# as "this is when the request was sent". A real request, long output
# included, finishes well inside this. A longer gap means the trigger record
# is not in the file (a session resumed hours later, a record format we do not
# read), and the reply's own time is used instead.
_MAX_REQUEST_S = 15 * 60

# Requests sent within this many seconds after a switch are reported as
# *uncertain*: their account rests on Claude Code having adopted the new
# login at once (see "Known limitation" above).
UNCERTAIN_AFTER_SWITCH_S = 60.0

# The sentence cswap tokens and its graph state the estimate in
# (docs/tokens.md, "Which account a request is charged to").
ESTIMATE_NOTE = (
    "Per-account figures are an estimate: each request is credited from cswap's "
    "switch log, and the server's usage reading wins where they disagree."
)

# The model id Claude Code writes on records it made up locally (for example
# an interruption notice). These made no API request, so none is counted for
# them; their time counts as any other record's.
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
# (RotatingFileHandler backupCount).
_LOG_BACKUPS = 3

_HOUR_S = 3600
# A 5-hour usage window and the ten-minute grid its start falls on (module
# docstring, "Past 5-hour windows").
FIVE_HOUR_S = 5 * 3600
_WINDOW_GRID_S = 600
# The rebuild check (rebuild_confirmed): how close a rebuilt window ends to a
# recorded reset, which is also the overlap with the reset's window it must
# exceed; how far back the readings reach; and the fewest resets checked.
REBUILD_MATCH_S = 60.0
REBUILD_RECORDED_S = 7 * 86400.0
REBUILD_MIN_CHECKS = 3

# A log line's prefix as logging_config stamps it: local time, no zone.
_STAMP = r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) - \w+ - "
# The account events switcher.py logs, as (kind, regex). Group 1 is always
# the stamp; the others are named per kind in ``_parse_event``.
_EVENT_LINES = (
    ("switch", re.compile(_STAMP + r"Switched from account (\S+) to (\d+)\s*$")),
    ("activate", re.compile(_STAMP + r"Activated account (\d+) \(")),
    ("update", re.compile(_STAMP + r"Updated credentials for account (\d+): ")),
    ("swap", re.compile(_STAMP + r"Swapped slots: (\d+) \(.*\) <-> (\d+) \(")),
    ("move", re.compile(_STAMP + r"Moved slot: (\d+) \(.*\) -> (\d+)\s*$")),
    ("remove", re.compile(_STAMP + r"Removed account (\d+): (\S+)\s*$")),
    ("addlive", re.compile(_STAMP + r"Added account (\d+): (\S+)(?: \(org: ([^)]*)\))?")),
    (
        "add",
        re.compile(
            _STAMP + r"Added account (\d+)(?: from [^:]*| by sign-in): (\S+)"
            r"(?: \(org: ([^)]*)\))?"
        ),
    ),
)
# Byte prefilter for the lines above: every one carries one of these words.
_EVENT_WORDS = (b"Switched from", b"Activated account", b"Updated credentials",
                b"Swapped slots", b"Moved slot", b"Removed account", b"Added account")


class _Request(NamedTuple):
    """One API request as kept in the ledger.

    Stored on disk as a plain JSON list in this field order, so the order is
    part of the ledger file's layout: change it only together with
    :data:`CACHE_VERSION`.
    """

    ts: float                # when the reply was written (Unix time)
    sent_ts: float           # when the request was sent (decides everything else)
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


class _Window(NamedTuple):
    """One past 5-hour window of one account (module docstring, "Past
    5-hour windows").

    Stored on disk as a plain JSON list in this field order, like
    :class:`_Request`.
    """

    start: int               # when it opened (Unix time)
    end: int                 # when it reset
    source: str              # "observed" (a recorded reset) or "rebuilt"
    # Observed only: the ten-minute floor of the first request sent from here
    # inside it, where the rebuild rule would have opened it (None otherwise).
    rule_start: int | None
    models: dict[str, list[int]]  # model id -> [input, cache read, cache write, output]


class _Event(NamedTuple):
    """One account change read from claude-swap.log.

    ``stamp`` is the line's own text ("2026-11-24 09:15:02,123"), the key a
    line is recognised by on every scan; ``ts`` is the epoch it was given the
    first time it was read, so a later read under another time zone cannot
    turn one line into two events. Per ``kind``:

    * ``switch``: from slot ``a`` to slot ``b`` (``a`` None for an activation);
    * ``update``: slot ``b``'s stored login was taken from the one Claude Code
      is using, which makes ``b`` the active slot;
    * ``swap``: slots ``a`` and ``b`` traded accounts; ``move``: the account in
      slot ``a`` moved to slot ``b``;
    * ``remove``: slot ``a``, with ``tag`` the removed email's tag;
    * ``addlive``: a plain add into slot ``a``, which also makes it the active
      slot; ``add``: one from a token or API key, or by sign-in, which does
      not. For both, ``b`` is the added identity's tag when the line carried
      its organization, and ``tag`` the email's tag.
    """

    stamp: str
    kind: str
    a: str | None
    b: str | None
    tag: str | None
    ts: float


@dataclass(frozen=True)
class Roster:
    """Today's slots, for crediting: ``slots`` maps a slot number to its
    identity key (``subscription.identity_key``), ``active`` is the live
    slot, and ``logins`` maps each stored login's ``(accountUuid,
    organizationUuid)``, ``""`` for no organization, to its slot (module
    docstring, "Sessions on their own login"). Built by
    ``ClaudeAccountSwitcher.token_roster``."""

    slots: dict[str, str]
    active: str | None = None
    logins: dict[tuple[str, str], str] = field(default_factory=dict)

    def tags(self) -> dict[str, str]:
        """Slot -> identity tag."""
        return {slot: tag_for_key(key) for slot, key in self.slots.items()}

    def slot_of(self) -> dict[str, str]:
        """Identity tag -> slot (the lowest slot when two hold one identity)."""
        out: dict[str, str] = {}
        for slot, tag in sorted(self.tags().items(), key=lambda item: int(item[0])):
            out.setdefault(tag, slot)
        return out


@dataclass(frozen=True)
class Span:
    """A per-account interval to sum.

    The span holds the requests of identity ``tag`` sent at or after
    ``start`` and, when ``end`` is given, before it, restricted to models
    whose id contains ``fragment`` when one is given. Hourly sums count
    whole hours (module docstring, "Older history").
    """

    tag: str
    start: float
    fragment: str | None = None
    end: float | None = None


@dataclass
class Count:
    """The sum over a :class:`Span`. ``complete`` is False while unread
    transcripts could still hold requests inside the span."""

    sent: int = 0
    received: int = 0
    complete: bool = True


@dataclass(frozen=True)
class Coverage:
    """How far the ledger has read. ``pending_until`` is the newest
    modification time among files with unread bytes, and at least the last
    scan's start when its walk was cut before listing every file (None when
    every file was listed and read to its end); ``history_from`` is the
    earliest time the ledger can account for (None until the first full
    walk; raised after a pause longer than Claude Code's cleanup period, or
    when a damaged ledger file lost a row); ``scanned_at`` is when the last
    scan started (None when there has been none); ``models_from`` is the
    earliest time from which the sums per model are complete (module
    docstring, "Older history"; None while ``history_from`` is)."""

    scanned_at: float | None
    pending_until: float | None
    pending_bytes: int
    history_from: float | None
    ingest_from: float
    models_from: float | None = None

    @property
    def complete(self) -> bool:
        return self.scanned_at is not None and self.pending_until is None

    def covers(self, start: float) -> bool:
        """Whether every request sent at or after ``start`` has been read.

        A record is never newer than its file's modification time, so a span
        that starts after every unread file's mtime cannot be missing one. A
        walk cut by the deadline leaves files unlisted, so ``pending_until`` is
        then at least the scan's start and no span that began before the scan
        counts as covered. On Windows, as a precaution, any unread file makes
        every span incomplete: nothing here checked that the modification
        time of a file still open for writing keeps up with its writes there.
        """
        if self.scanned_at is None or self.history_from is None:
            return False
        if start < self.history_from:
            return False
        if self.pending_until is None:
            return True
        if sys.platform == "win32":
            return False
        return start > self.pending_until


@dataclass
class Prompt:
    """One user prompt and the totals of every request it led to."""

    key: str                 # "<session id>:<n>", the n-th prompt of that session
    session: str
    ts: float                # when the user sent it
    project: str             # project folder name only (basename of the cwd)
    # The account that served the prompt's first request, by send time.
    # Usually the only one; see ``accounts`` for a prompt that a switch split.
    account: str | None = None
    calls: int = 0           # API requests made while answering it
    sent: int = 0            # sum of each request's ``sent``
    received: int = 0        # sum of output tokens
    cache_read: int = 0      # sum of cache-read tokens (part of ``sent``)
    peak_context: int = 0    # largest single request's ``sent``
    # Model id -> calls, in the order the models first served it by send time.
    models: dict[str, int] = field(default_factory=dict)
    # Account -> {"calls", "sent", "received"} for every account that served
    # at least one of this prompt's requests, in the order they first did by
    # send time. More than one entry means a switch landed while it was being
    # answered.
    accounts: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def split(self) -> bool:
        """Did more than one account pay for this prompt?"""
        return len(self.accounts) > 1


def tag_for_key(identity_key: str) -> str:
    """The ledger's name for an account: a hash of its identity key."""
    return hashlib.sha256(("cswap-identity\n" + identity_key).encode("utf-8")).hexdigest()[:16]


def identity_tag(email: str, org_uuid: str | None) -> str:
    """The tag of an (email, organization) pair, as ``subscription.identity_key``
    spells the key (asserted equal in the tests, since this module imports no
    network code)."""
    return tag_for_key(f"{email}\n{org_uuid or ''}")


def _email_tag(email: str) -> str:
    """The tag of a removed account known only by its email."""
    return hashlib.sha256(("cswap-email\n" + email.strip().lower()).encode("utf-8")).hexdigest()[:16]


def _login_hash(account: str, org: str = "") -> str:
    """The ledger's name for a login's account id, or for its account and
    organization ids together: a hash, never the ids."""
    text = f"cswap-login\n{account}\n{org}"
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]


class _Logins:
    """The stored logins of a :class:`Roster` by hash, for finding the slot
    a session's owner names (module docstring, "Sessions on their own
    login")."""

    def __init__(self, logins: dict[tuple[str, str], str]):
        self._exact: dict[str, str] = {}  # account and organization -> slot
        self._plain: dict[str, str] = {}  # account stored without an organization -> slot
        self._sole: dict[str, str | None] = {}  # account -> slot, None when it names two
        for (account, org), slot in logins.items():
            if not isinstance(account, str) or not account or not isinstance(org, str):
                continue
            hashed = _login_hash(account)
            if org:
                self._exact[_login_hash(account, org)] = slot
            else:
                self._plain[hashed] = slot
            self._sole[hashed] = slot if hashed not in self._sole else None

    def slot(self, account: str | None, login: str | None) -> str | None:
        """The slot of the stored login an owner names: by account and
        organization when the owner has one, where a login stored without an
        organization matches any, else by account when that names one slot."""
        if account is None:
            return None
        if login is not None:
            return self._exact.get(login) or self._plain.get(account)
        return self._sole.get(account)


def _parse_iso_timestamp(value) -> float | None:
    """Turn a transcript timestamp ("2026-11-24T14:15:02.123Z") into Unix time.

    None when it is no time the stored ledger can hold (:func:`_is_time`),
    one before 1970 among them, so the record is skipped as one without a
    timestamp is.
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


def _zero_usage_reply(record: dict) -> bool:
    """Whether a record is a reply whose four usage counts are all 0, which
    made no request (module docstring, "Duplicate records"). A record
    Claude Code made up locally (:data:`_SYNTHETIC_MODEL`) is no reply."""
    message = _dict_or_empty(record.get("message"))
    usage = message.get("usage")
    return (
        isinstance(usage, dict)
        and message.get("model") != _SYNTHETIC_MODEL
        and all(_token_count(usage.get(name)) == 0 for name in _USAGE_FIELDS)
    )


# What a stored ledger's entries may hold (Ledger._load_cache). The checks are
# exact type tests, so a bool is not a count, and they run once per row.
_EVENT_KINDS = frozenset({"switch", "update", "swap", "move", "remove", "addlive", "add"})
# "YYYY-MM-DDTHH" with a month, day and hour that can exist.
_HOUR_KEY = re.compile(r"\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3])")
_NUMBER_TYPES = (int, float)
_TEXT_OR_NONE = (str, type(None))
# The last second every platform's gmtime spells, 2999-12-31 23:59:59 UTC (Windows' stops after 3000).
_MAX_TIME = 32503679999.0


def _is_count_type(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_COUNT


def _is_time(value: object) -> bool:
    """Whether a stored value is a Unix time every platform can spell (no NaN)."""
    return type(value) in _NUMBER_TYPES and 0 <= value <= _MAX_TIME


def _valid_request(row: object) -> bool:
    """Whether a stored request row has the fields of :class:`_Request`.

    The checks of :func:`_is_time` and :func:`_is_count_type`, written out:
    a ledger holds hundreds of thousands of rows, and the calls cost more
    than the checks."""
    if type(row) is not list or len(row) != 10:
        return False
    ts, sent_ts, session, prompt_key, model, msg_id, inp, read, write, out = row
    return (
        type(ts) in _NUMBER_TYPES
        and type(sent_ts) in _NUMBER_TYPES
        and 0 <= ts <= _MAX_TIME
        and 0 <= sent_ts <= _MAX_TIME
        and type(session) is str
        and type(prompt_key) in _TEXT_OR_NONE
        and type(model) in _TEXT_OR_NONE
        and type(msg_id) in _TEXT_OR_NONE
        and type(inp) is int
        and type(read) is int
        and type(write) is int
        and type(out) is int
        and 0 <= inp <= _MAX_COUNT
        and 0 <= read <= _MAX_COUNT
        and 0 <= write <= _MAX_COUNT
        and 0 <= out <= _MAX_COUNT
    )


def _valid_event(row: object) -> bool:
    """Whether a stored account event has the fields of :class:`_Event`."""
    return (
        type(row) is list
        and len(row) == 6
        and type(row[0]) is str
        and type(row[1]) is str
        and row[1] in _EVENT_KINDS
        and all(type(value) in _TEXT_OR_NONE for value in row[2:5])
        and _is_time(row[5])
    )


def _valid_owner(owner: object) -> bool:
    """Whether a stored owner is None or ``[account hash, login hash]``."""
    return owner is None or (
        type(owner) is list
        and len(owner) == 2
        and type(owner[0]) is str
        and type(owner[1]) in _TEXT_OR_NONE
    )


def _valid_file(info: object) -> bool:
    """Whether a stored file entry can be read on from (``ino`` is only compared)."""
    return (
        type(info) is dict
        and _is_count_type(info.get("off"))
        and type(info.get("n", 0)) is int
        and type(info.get("last")) in _TEXT_OR_NONE
        and (info.get("prev") is None or _is_time(info["prev"]))
        and type(info.get("s")) is str
        and (info.get("first") is None or _is_time(info["first"]))
        and _valid_owner(info.get("owner"))
    )


# A stored session's fields (Ledger._sessions).
_OWNER_ACCOUNT, _OWNER_LOGIN, _PIN, _BEGINS, _FIRST, _OWN, _OWNERS = range(7)


def _valid_session(meta: object) -> bool:
    """Whether a stored session is ``[account hash, login hash, pin, begins,
    first request, first own request folded, owner records]``."""
    return (
        type(meta) is list
        and len(meta) == 7
        and all(type(value) in _TEXT_OR_NONE for value in meta[:3])
        and _is_time(meta[_BEGINS])
        and _is_time(meta[_FIRST])
        and (meta[_OWN] is None or _is_time(meta[_OWN]))
        and type(meta[_OWNERS]) is list
        and all(_valid_owner_record(record) for record in meta[_OWNERS])
    )


def _valid_owner_record(record: object) -> bool:
    """Whether a stored owner record is ``[send time or None, account hash,
    login hash]``."""
    return (
        type(record) is list
        and len(record) == 3
        and (record[0] is None or _is_time(record[0]))
        and type(record[1]) is str
        and type(record[2]) in _TEXT_OR_NONE
    )


def _owner_at(records: list[list], start: float) -> tuple[str | None, str | None]:
    """The owner record in effect at a session's ``start`` (module docstring,
    "Sessions on their own login"), as ``(account hash, login hash)``.

    ``records`` are ``[placed, account hash, login hash]`` in the order read,
    ``placed`` being the send time of the first request read after the
    record in its transcript (None while none is). Of the records placed at
    or before ``start`` the latest counts, else the first one after it.
    """
    in_effect: tuple[float, int] | None = None
    after: tuple[float, int] | None = None
    for i, (placed, _account, _login) in enumerate(records):
        if placed is not None and placed <= start:
            if in_effect is None or placed >= in_effect[0]:
                in_effect = (placed, i)
        else:
            key = math.inf if placed is None else placed
            if after is None or key < after[0]:
                after = (key, i)
    chosen = in_effect or after
    if chosen is None:
        return None, None
    _placed, account, login = records[chosen[1]]
    return account, login


def _valid_holders(holders: object) -> bool:
    """Whether a stored copy entry lists the other sessions holding a request."""
    return type(holders) is list and bool(holders) and all(type(s) is str for s in holders)


def _valid_prompt(meta: object) -> bool:
    """Whether a stored prompt is ``[time, session, project]``."""
    return (
        type(meta) is list
        and len(meta) == 3
        and _is_time(meta[0])
        and type(meta[1]) is str
        and type(meta[2]) is str
    )


def _valid_counts(value: object, length: int) -> bool:
    """Whether a stored value is a list of ``length`` token counts
    (:func:`_is_count_type`, written out for the same reason as in
    :func:`_valid_request`)."""
    if type(value) is not list or len(value) != length:
        return False
    for count in value:
        if type(count) is not int or not 0 <= count <= _MAX_COUNT:
            return False
    return True


def _model_hours(raw: object) -> tuple[dict[str, dict[str, dict[str, list[int]]]], bool]:
    """Stored hourly sums per model with every damaged entry left out, and
    whether one was."""
    hours: dict[str, dict[str, dict[str, list[int]]]] = {}
    lost = raw is not None and not isinstance(raw, dict)
    # Every identity has a cell for most hours, so each key is checked once.
    hour_keys: dict[str, bool] = {}
    for tag, cells in _dict_or_empty(raw).items():
        lost = lost or not isinstance(cells, dict)
        kept: dict[str, dict[str, list[int]]] = {}
        for key, models in _dict_or_empty(cells).items():
            hour = hour_keys.get(key) if type(key) is str else False
            if hour is None:
                hour = hour_keys[key] = _HOUR_KEY.fullmatch(key) is not None
            good = _dict_or_empty(models)
            for model, counts in good.items():
                if type(model) is not str or not _valid_counts(counts, 4):
                    good = {model: counts for model, counts in good.items()
                            if type(model) is str and _valid_counts(counts, 4)}
                    break
            lost = lost or not hour or not isinstance(models, dict) or len(good) < len(models)
            if hour and good:
                kept[key] = good
        if kept:
            hours[tag] = kept
    return hours, lost


def _add_request(models: dict[str, list[int]], request: _Request) -> None:
    """Add one request's four token counts to an hour's or a window's
    per-model sums."""
    model = request.model if isinstance(request.model, str) and request.model else "?"
    counts = models.get(model)
    if counts is None:
        models[model] = [
            request.input_tokens, request.cache_read, request.cache_write, request.output_tokens
        ]
    else:
        counts[0] += request.input_tokens
        counts[1] += request.cache_read
        counts[2] += request.cache_write
        counts[3] += request.output_tokens


_WINDOW_SOURCES = frozenset({"observed", "rebuilt"})


def _valid_window(row: object) -> bool:
    """Whether a stored 5-hour window has the fields of :class:`_Window`."""
    return (
        type(row) is list
        and len(row) == 5
        and _is_count_type(row[0])
        and _is_count_type(row[1])
        and row[0] < row[1] <= _MAX_TIME
        and type(row[2]) is str
        and row[2] in _WINDOW_SOURCES
        and (row[3] is None or _is_count_type(row[3]))
        and type(row[4]) is dict
        and all(_valid_counts(counts, 4) for counts in row[4].values())
    )


def _hours_since(sums: dict, floor_key: str) -> dict:
    """``sums`` without the hours before ``floor_key``, in new dicts."""
    kept = {}
    for tag, cells in sums.items():
        since = {key: cell for key, cell in cells.items() if key >= floor_key}
        if since:
            kept[tag] = since
    return kept


def _stored_windows(raw: object) -> dict[str, list[_Window]]:
    """Stored 5-hour windows per account, oldest first, leaving out every
    damaged one and every one that overlaps the window before it. Windows
    feed no sum, so a dropped one moves no history start."""
    windows: dict[str, list[_Window]] = {}
    for tag, rows in _dict_or_empty(raw).items():
        valid = sorted(
            (_Window(*row) for row in (rows if isinstance(rows, list) else []) if _valid_window(row)),
            key=lambda window: window.start,
        )
        kept: list[_Window] = []
        for window in valid:
            if not kept or window.start >= kept[-1].end:
                kept.append(window)
        if kept:
            windows[tag] = kept
    return windows


def _five_hour_windows(
    rows: Sequence[_Request],
    ends: Sequence[float],
    chain: float | None,
    first_quiet: bool,
    until: float,
) -> list[_Window]:
    """The 5-hour windows of one account that open before ``until`` (module
    docstring, "Past 5-hour windows").

    ``rows`` are its requests sent at or after ``chain``, by send time;
    ``ends`` the resets of its recorded readings. ``chain`` is where the
    last stored window reset, or None when the series starts here: then it
    starts at the first request known to follow five quiet hours
    (``first_quiet`` says whether the first row does).
    """
    observed: list[tuple[int, int]] = []
    for end in sorted({int(round(e)) for e in ends}):
        if observed and end - FIVE_HOUR_S < observed[-1][1]:
            continue  # overlaps the one before; a reset cannot move back
        observed.append((end - FIVE_HOUR_S, end))
    out: list[_Window] = []
    current: _Window | None = None
    orphan_until = float("-inf")  # rows before an observed window that replaced a rebuilt one
    prev: float | None = None
    k = 0
    for i in range(len(rows) + 1):
        ts = rows[i].sent_ts if i < len(rows) else float("inf")
        while True:
            if current is not None and current.end <= ts:
                out.append(current)
                chain, current = current.end, None
            if current is None and k < len(observed) and observed[k][0] <= ts:
                start, end = observed[k]
                k += 1
                if chain is not None and start < chain:
                    continue  # overlaps the window before it
                current = _Window(start, end, "observed", None, {})
                continue
            break
        if i == len(rows):
            break
        request = rows[i]
        if current is None and ts >= orphan_until:
            known = chain is not None or (first_quiet if prev is None else ts - prev >= FIVE_HOUR_S)
            if known:
                start = int(ts // _WINDOW_GRID_S * _WINDOW_GRID_S)
                if chain is not None:
                    start = max(start, int(chain))
                if k < len(observed) and observed[k][0] < start + FIVE_HOUR_S:
                    orphan_until = observed[k][0]
                else:
                    current = _Window(start, start + FIVE_HOUR_S, "rebuilt", None, {})
        if current is not None:
            if current.source == "observed" and current.rule_start is None:
                current = current._replace(rule_start=int(ts // _WINDOW_GRID_S * _WINDOW_GRID_S))
            _add_request(current.models, request)
        prev = ts
    return [window for window in out if window.start < until]


def rebuild_confirmed(
    rebuilt: Sequence[_Window], ends: Iterable[object], first_row_at: float | None, now: float
) -> bool:
    """Whether an account's usage readings confirm the 5-hour windows its
    requests open by themselves (module docstring, "Past 5-hour windows").

    ``rebuilt`` are those windows, oldest first; ``ends`` the resets they
    are checked against, as :meth:`Ledger.five_hour_history` gathers them:
    those of the account's recorded readings and its stored usage reading's;
    and ``first_row_at`` when the recorded readings of every account begin.
    Each reset whose window one of ``rebuilt`` overlaps by more than
    :data:`REBUILD_MATCH_S` is a check, passed when one of them ends within
    :data:`REBUILD_MATCH_S` of it. Windows open on a ten-minute grid, so a
    shorter overlap comes from a reset read a second off it. A reset that
    close to the one checked before is that one read again. The rebuild is
    confirmed when the readings reach back :data:`REBUILD_RECORDED_S` before
    ``now``, at least :data:`REBUILD_MIN_CHECKS` checks were made and each
    one passed. Use of the account that this computer never saw, or a
    request credited to it that another account paid for, moves a rebuilt
    window, which fails its check when one of ``ends`` covers it.
    """
    if first_row_at is None or first_row_at > now - REBUILD_RECORDED_S:
        return False
    starts = [window.start for window in rebuilt]
    resets = sorted({float(round(end)) for end in ends if _is_number(end) and math.isfinite(end)})
    checked: float | None = None
    checks = 0
    for end in resets:
        if checked is not None and end - checked <= REBUILD_MATCH_S:
            continue  # the reset checked before, read again
        i = bisect.bisect_left(starts, end)
        near = [
            window for window in rebuilt[max(0, i - 2):i]
            if window.start < end - REBUILD_MATCH_S and window.end > end - FIVE_HOUR_S + REBUILD_MATCH_S
        ]
        if not near:
            continue  # no request from here in its window
        checked = end
        checks += 1
        if min(abs(window.end - end) for window in near) > REBUILD_MATCH_S:
            return False
    return checks >= REBUILD_MIN_CHECKS


def _window_sums(window: _Window) -> tuple[int, int, int, int, int, int, bool]:
    """``(start, end, sent, received, cache read, cache write, rebuilt)`` of
    a 5-hour window, as ``token_series.account_series`` takes it."""
    counts = window.models.values()
    read = sum(count[1] for count in counts)
    write = sum(count[2] for count in counts)
    sent = sum(count[0] for count in counts) + read + write
    received = sum(count[3] for count in counts)
    return window.start, window.end, sent, received, read, write, window.source == "rebuilt"


def _file_key(path: Path) -> str:
    """The ledger's name for a transcript: a hash of its path, never the path.

    The path holds the user name twice (the home directory, and the project
    folder Claude Code names after the full working directory), and the
    ledger file should not. Only "have I read this file before, and how
    far" is needed, so a stable digest does the job. 16 hex digits (64 bits)
    cannot collide across the few thousand transcripts a machine keeps.
    """
    return hashlib.sha256(str(path).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def _ledger_names(projects_dir: Path) -> tuple[str, str]:
    """The ledger and lock file names for the transcripts under
    ``projects_dir``, a real path: :data:`CACHE_FILENAME` and
    :data:`LOCK_FILENAME` for the default profile's folder, else the same
    with a hash of the folder (as :func:`_file_key` names a transcript), so a
    refresh under another ``CLAUDE_CONFIG_DIR`` neither forgets this folder's
    files nor folds past a request it has not read yet."""
    if projects_dir == Path(os.path.realpath(get_default_claude_config_home() / "projects")):
        return CACHE_FILENAME, LOCK_FILENAME
    stem = CACHE_FILENAME.removesuffix(".json") + "." + _file_key(projects_dir)
    return f"{stem}.json", f".{stem}.lock"


def _floor_hour(ts: float) -> float:
    return float(int(ts // _HOUR_S) * _HOUR_S)


def _hour_key(ts: float) -> str:
    """The UTC hour a request falls in, as the ``hours`` key ("2026-11-14T07")."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H")


@functools.lru_cache(maxsize=16384)
def _hour_start(key: str) -> float | None:
    """When the hour an ``hours`` key names began, placed where
    :meth:`Ledger.span_totals`, which compares keys as text, orders it.

    The load checks a key's shape only (``_HOUR_KEY``), so a damaged file
    can hold a day its month lacks (February 30). Such a key sorts after
    the month's last hour and is placed half an hour into it; one of year 0
    sorts before every time and is None.
    """
    year, month, day, hour = int(key[0:4]), int(key[5:7]), int(key[8:10]), int(key[11:13])
    if year < 1:
        return None
    last = calendar.monthrange(year, month)[1]
    if day > last:
        return float(calendar.timegm((year, month, last, 23, 30, 0)))
    return float(calendar.timegm((year, month, day, hour, 0, 0)))


def _cleanup_period_s(config_home: Path) -> float:
    """How long Claude Code keeps a session: ``cleanupPeriodDays`` in its
    ``settings.json`` (30 days when unset, as Claude Code 2.1.287 defaults
    it). Transcripts older than this are deleted, so nothing older can be
    read on a first scan. Read by key only; the file holds other settings."""
    try:
        raw = json.loads((config_home / "settings.json").read_bytes())
        days = raw.get("cleanupPeriodDays") if isinstance(raw, dict) else None
    except (OSError, ValueError, RecursionError):
        days = None
    if isinstance(days, (int, float)) and not isinstance(days, bool) and days >= 0 and math.isfinite(days):
        return float(days) * 86400
    return 30 * 86400.0


def _history_floor(now: float, cleanup_s: float) -> float:
    """The earliest hour a scan at ``now`` can account for: the history
    floor, or Claude Code's cleanup line when that is later."""
    return max(_floor_hour(now - HISTORY_S), _floor_hour(now - cleanup_s))


def _parse_event(line: str) -> _Event | None:
    """The account event on one log line, with ``ts`` from its stamp, or None."""
    for kind, pattern in _EVENT_LINES:
        match = pattern.match(line)
        if not match:
            continue
        stamp = match.group(1)
        try:
            when = datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S")
            ts = when.timestamp() + int(stamp[20:]) / 1000
        except ValueError:
            return None
        if kind == "switch":
            frm = match.group(2)
            return _Event(stamp, "switch", None if frm == "None" else frm, match.group(3), None, ts)
        if kind == "activate":
            return _Event(stamp, "switch", None, match.group(2), None, ts)
        if kind == "update":
            return _Event(stamp, "update", None, match.group(2), None, ts)
        if kind in ("swap", "move"):
            return _Event(stamp, kind, match.group(2), match.group(3), None, ts)
        if kind == "remove":
            return _Event(stamp, "remove", match.group(2), None, _email_tag(match.group(3)), ts)
        email, org = match.group(3), match.group(4)
        tag = None
        if org is not None:
            tag = identity_tag(email, "" if org == "personal" else org)
        return _Event(stamp, kind, match.group(2), tag, _email_tag(email), ts)
    return None


class _Timeline:
    """Which identity was active when, from the replayed events (module
    docstring, "Which account paid")."""

    def __init__(self, switches: list[tuple[float, str]], before: str, band: list[float]):
        self._ts = [ts for ts, _tag in switches]
        self._tags = [tag for _ts, tag in switches]
        self._before = before
        self._band = band  # times of the switches that moved Claude Code's login

    def at(self, ts: float) -> str:
        """The identity tag active at ``ts``; a switch at exactly ``ts`` counts."""
        i = bisect.bisect_right(self._ts, ts)
        return self._tags[i - 1] if i else self._before

    def just_after_switch(self, ts: float) -> bool:
        """Was ``ts`` within :data:`UNCERTAIN_AFTER_SWITCH_S` after a switch?

        A plain add or update records the login Claude Code already uses, so
        it opens no such band.
        """
        i = bisect.bisect_right(self._band, ts)
        return i > 0 and ts - self._band[i - 1] < UNCERTAIN_AFTER_SWITCH_S


def _build_timeline(events: Sequence[_Event], roster: Roster) -> _Timeline:
    """Replay the slot changes backwards from today's roster (module docstring)."""
    today = roster.tags()
    owners = dict(today)
    later_adds: dict[str, str] = {}  # email tag -> identity tag of the nearest later add
    switches: list[tuple[float, str]] = []
    band: list[float] = []
    before: str | None = None
    saw_switch = False
    for ev in sorted(events, key=lambda e: e.ts, reverse=True):
        if ev.kind == "switch":
            saw_switch = True
            switches.append((ev.ts, owners.get(ev.b, "?") if ev.b else "?"))
            band.append(ev.ts)
            before = owners.get(ev.a) if ev.a else None
        elif ev.kind == "update":
            # Claude Code was already signed in to slot b's account, so b is
            # also the best guess for the time before the line.
            saw_switch = True
            before = owners.get(ev.b) if ev.b else None
            switches.append((ev.ts, before or "?"))
        elif ev.kind == "swap":
            oa, ob = owners.pop(ev.a, None), owners.pop(ev.b, None)
            if ob is not None:
                owners[ev.a] = ob
            if oa is not None:
                owners[ev.b] = oa
        elif ev.kind == "move":
            moved = owners.pop(ev.b, None)
            if moved is not None:
                owners[ev.a] = moved
        elif ev.kind == "remove":
            owners[ev.a] = later_adds.get(ev.tag or "", "removed:" + (ev.tag or ""))
        elif ev.kind in ("add", "addlive"):
            if ev.kind == "addlive":
                # As for an update: the account cswap stored is the live one.
                saw_switch = True
                before = ev.b or owners.get(ev.a)
                switches.append((ev.ts, before or "?"))
            if ev.b and ev.tag:
                later_adds[ev.tag] = ev.b
            owners.pop(ev.a, None)
    switches.reverse()
    band.reverse()
    if not saw_switch:
        # No account change is logged, so the account live today was live
        # throughout; renumbering lines move slot numbers, not the login.
        before = today.get(roster.active) if roster.active else None
    return _Timeline(switches, before or "?", band)


class Ledger:
    """Incremental, deadline-bounded reader of Claude Code transcripts.

    Use :func:`ledger_for` rather than constructing one directly, so that
    everything in one process shares one instance. ``config_dir`` is the
    Claude Code config home whose ``projects/`` is read and whose
    ``settings.json`` sets the cleanup period: by default
    ``CLAUDE_CONFIG_DIR`` when that is set, else ``~/.claude``, as Claude
    Code itself chooses (``paths.get_claude_config_home``). ``projects/`` is
    resolved to its real path, so a profile that links it, as ``cswap run``
    does, names each transcript as the default profile does and shares its
    ledger file; another folder has a file of its own. ``log_path`` is
    ``claude-swap.log``; ``clock`` is the wall clock, replaceable in tests.
    ``five_hour_resets(since, until)`` gives, per identity tag, the resets of
    the recorded 5-hour readings whose windows opened in ``[since, until)``
    (module docstring, "Past 5-hour windows"); without it every window is
    rebuilt.
    """

    def __init__(
        self,
        backup_root: Path,
        config_dir: Path | None = None,
        log_path: Path | None = None,
        clock=time.time,
        five_hour_resets: Callable[[float, float], dict[str, list[float]]] | None = None,
    ):
        self.log_path = log_path or (backup_root / "claude-swap.log")
        self.config_home = Path(config_dir) if config_dir is not None else get_claude_config_home()
        self.projects_dir = Path(os.path.realpath(self.config_home / "projects"))
        cache_name, lock_name = _ledger_names(self.projects_dir)
        self.cache_path = get_history_dir(backup_root) / cache_name
        self.lock_path = get_history_dir(backup_root) / lock_name
        self.stamp_path = self.cache_path.with_name(cache_name + ".scanned")
        self.clock = clock
        self._five_hour_resets = five_hour_resets

        # Held while scanning. Readers do not take it: they work on whatever
        # list is current, and a scan only ever appends or swaps in new lists.
        self._scan_lock = threading.Lock()

        # Scan state (persisted). ``_ingest_from``: requests sent before it
        # live in ``_hours``, not in ``_requests``. ``_history_from``: the
        # earliest time the ledger can account for (None until the first full
        # walk). ``_pending_until``/``_pending_bytes``: unread transcripts
        # after the last scan. ``_scanned_at``: when the last scan started.
        self._scanned_at: float | None = None
        self._ingest_from: float = 0.0
        self._history_from: float | None = None
        # From when the sums per model are complete (Coverage.models_from).
        self._models_from: float | None = None
        self._pending_until: float | None = None
        self._pending_bytes: int = 0
        self._cache_mtime_ns: int | None = None
        # The ledger's _shape at its last load or save, and whether a scan has
        # since added, reset or begun reading a transcript; when neither says the
        # file is behind, a scan only stamps its start (_scan_all).
        self._file_shape: tuple | None = None
        self._unsaved_read = False
        # A ledger file this build must neither read nor write over
        # (_load_cache): every refresh fails and nothing is saved.
        self._foreign = False
        # The roster of the last refresh: what queries credit by unless given one.
        self._roster: Roster | None = None

        # Per transcript, keyed by _file_key(path): how far it has been read
        # and what was last seen in it. Keys:
        #   "ino"   - inode, to notice a file replaced under the same name
        #   "off"   - byte offset of the next unread line
        #   "n"     - prompts counted so far in this session (numbers keys)
        #   "last"  - key of the latest prompt (requests that follow belong to it)
        #   "prev"  - time of the latest trigger: what the next new request
        #             was sent in answer to (its send time)
        #   "s"     - the session it belongs to, which keeps that session's
        #             entry while the file is tracked
        #   "first" - its first timestamp: when the transcript begins
        #   "owner" - its latest ``session-owner`` record, hashed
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
        # Account events from claude-swap.log, oldest first (module docstring).
        self._events: list[_Event] = []
        self._event_keys: set[tuple[str, str, str | None, str | None]] = set()
        # Identity tag -> {"YYYY-MM-DDTHH": {model: [input, cache read, cache
        # write, output]}} for requests older than ``_ingest_from``.
        self._hours: dict[str, dict[str, dict[str, list[int]]]] = {}
        # Identity tag -> its stored 5-hour windows, oldest first (module
        # docstring, "Past 5-hour windows").
        self._windows: dict[str, list[_Window]] = {}
        # Session id -> [account hash, login hash, pin, begins, first, own,
        # owners] (module docstring, "Sessions on their own login"): its
        # owner as last resolved (None until a record names one), the
        # identity the last refresh whose roster named that owner credited
        # it to (None for by time), the earliest time any of its transcripts
        # begins, its earliest request, its earliest request no other session
        # held among those folded, and the owner records of its main
        # transcript in the order read (_owner_at). Kept while any of its
        # transcripts or requests is.
        self._sessions: dict[str, list] = {}
        # Message id -> the other sessions whose transcripts hold that request
        # too, for the requests kept one by one; a resume or a fork copied it.
        self._copies: dict[str, list[str]] = {}

        self._load_cache()

    # -- the ledger file --------------------------------------------------

    def _load_cache(self) -> None:
        """Load the previous run's ledger, leaving out what is damaged.

        A file this build cannot read is set aside (:meth:`_set_aside`), and
        the ledger starts as without one, from the transcripts. One of a
        later build is neither read nor written. Within a readable file, an
        entry of the wrong shape is dropped. A file entry or prompt costs
        nothing to lose: the next scan reads the transcript again from byte 0,
        counted once by message id, and so rebuilds a lost session or copy
        entry (:meth:`_restore_sessions`). An account event is read again
        from the log while its line is there; once the line has rotated out,
        losing it re-credits the requests around it. A request row or hourly
        sum exists nowhere else, so when one is dropped ``historyFrom`` moves
        to the file's last save, and every figure whose span began before it
        is a lower bound instead of a silently low number. The scan-state
        numbers are all or nothing: if one is damaged, the ledger forgets how
        far it read, and while it holds rows or sums, nothing before the last
        save counts as complete either.
        """
        try:
            stat = self.cache_path.stat()
            raw = json.loads(self.cache_path.read_bytes())
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError):
            raw = None
        version = raw.get("version") if isinstance(raw, dict) else None
        if version != CACHE_VERSION:
            if _is_number(version) and version > CACHE_VERSION:
                self._foreign = True
                _logger.warning("token ledger written by a later build: not read, not replaced")
            else:
                self._set_aside()
            return
        self._cache_mtime_ns = stat.st_mtime_ns
        lost = self._restore(raw)
        self._restore_sessions(raw)
        self._hours, lost_hours = _model_hours(raw.get("hours"))
        self._windows = _stored_windows(raw.get("windows"))
        whole = self._restore_scan_state(raw)
        self._mark_losses(lost or lost_hours, whole, stat.st_mtime)
        self._take_stamp()
        self._reindex()
        self._file_shape, self._unsaved_read = self._shape(), False

    def _set_aside(self) -> None:
        """Rename the ledger file this build cannot read, so no save replaces
        it; when it cannot be moved, nothing is saved from then on."""
        name = self.cache_path.name
        try:
            stamp = self.cache_path.stat().st_mtime_ns
            os.rename(self.cache_path, self.cache_path.with_name(f"{name}.unusable-{stamp}"))
        except FileNotFoundError:
            return  # another process moved it first
        except OSError as e:
            self._foreign = True
            _logger.warning("token ledger unreadable and not moved aside: %s", type(e).__name__)
            return
        _logger.warning("token ledger unreadable, moved aside as %s.unusable-%s", name, stamp)

    def _mark_losses(self, lost: bool, whole: bool, saved_at: float) -> None:
        """Move ``historyFrom`` to the file's last save when a loaded row or
        sum was dropped, or a damaged scan state leaves rows or sums whose
        spans it no longer knows (:meth:`_load_cache`)."""
        if lost or (not whole and (self._requests or self._hours)):
            self._raise_history_from(saved_at)

    def _restore(self, raw: dict) -> bool:
        """The requests, files, prompts and account events of a loaded
        ledger, checked as :meth:`_load_cache` says; True when a request row
        was dropped."""
        rows = raw.get("requests") or []
        if not isinstance(rows, list):
            rows = [rows]
        self._requests = [_Request(*row) for row in rows if _valid_request(row)]
        self._files = {
            key: info for key, info in _dict_or_empty(raw.get("files")).items() if _valid_file(info)
        }
        self._prompts = {
            key: meta for key, meta in _dict_or_empty(raw.get("prompts")).items() if _valid_prompt(meta)
        }
        events = raw.get("events") or []
        events = [_Event(*row) for row in events if _valid_event(row)] if isinstance(events, list) else []
        self._events = sorted(events, key=lambda e: e.ts)
        self._event_keys = {(e.stamp, e.kind, e.a, e.b) for e in self._events}
        return len(self._requests) < len(rows)

    def _restore_sessions(self, raw: dict) -> None:
        """The sessions and copies of a loaded ledger, read after its files.

        A damaged session entry is dropped and its transcripts are read
        again, which finds its owner anew; damaged ``sessions`` or ``copies``
        as a whole, or a damaged copy entry, make every transcript read
        again. A request read again counts once, by message id; a start older
        than the fold line is lost with its entry.
        """
        stored, copies_raw = raw.get("sessions"), raw.get("copies")
        sessions: dict[str, list] = {}
        damaged: set[str] = set()
        for session, meta in _dict_or_empty(stored).items():
            if _valid_session(meta):
                sessions[session] = meta
            else:
                damaged.add(session)
        copies = {
            msg_id: holders for msg_id, holders in _dict_or_empty(copies_raw).items()
            if _valid_holders(holders)
        }
        if not isinstance(stored, dict) or not isinstance(copies_raw, dict) or len(copies) < len(copies_raw):
            self._files = {}
        elif damaged:
            self._files = {key: info for key, info in self._files.items() if info["s"] not in damaged}
        self._sessions, self._copies = sessions, copies

    def _restore_scan_state(self, raw: dict) -> bool:
        """The scan state of a loaded ledger, all or nothing, read after its
        hourly sums; False when it was damaged and forgotten. ``modelsFrom``
        is kept no earlier than the history start."""
        times = [raw.get(key) for key in ("scannedAt", "pendingUntil", "historyFrom", "ingestFrom")]
        models_from = raw.get("modelsFrom")
        pending = raw.get("pendingBytes") or 0
        whole = (
            all(t is None or _is_time(t) for t in (*times, models_from))
            and type(pending) is int
            and pending >= 0
        )
        if whole:
            self._scanned_at, self._pending_until, self._history_from, ingest = times
            self._ingest_from = float(ingest or 0.0)
            self._pending_bytes = pending
        else:
            self._scanned_at = self._pending_until = self._history_from = None
            self._ingest_from = self._after_newest_hour(self._hours)
            self._pending_bytes = 0
            models_from = None
        if self._history_from is None:
            self._models_from = None
        else:
            self._models_from = max(
                models_from if _is_number(models_from) else self._history_from, self._history_from
            )
        return whole

    @staticmethod
    def _after_newest_hour(*sums: dict) -> float:
        """The hour after the newest hourly sum in ``sums`` (0.0 when there is
        none): where the rows after those sums begin."""
        keys = {key for hours in sums for cells in hours.values() for key in cells}
        for key in sorted(keys, reverse=True):
            try:
                newest = datetime.strptime(key, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
            except ValueError:
                continue  # a date that does not exist, as February 30
            return newest.timestamp() + _HOUR_S
        return 0.0

    def _raise_history_from(self, ts: float) -> None:
        """Move ``historyFrom`` up to ``ts`` (or set it), and ``modelsFrom``
        with it: no hour before the history start counts by model."""
        self._history_from = ts if self._history_from is None else max(self._history_from, ts)
        self._models_from = max(self._models_from or 0.0, self._history_from)

    def _save_cache(self) -> bool:
        """Write the ledger atomically, readable by this user only.

        Returns False when the write failed, or the file is not this build's
        to write over.
        """
        if self._foreign:
            return False
        data = {
            "version": CACHE_VERSION,
            "scannedAt": self._scanned_at,
            "ingestFrom": self._ingest_from,
            "historyFrom": self._history_from,
            "modelsFrom": self._models_from,
            "pendingUntil": self._pending_until,
            "pendingBytes": self._pending_bytes,
            "files": self._files,
            "requests": self._requests,  # NamedTuples serialise as lists
            "prompts": self._prompts,
            "events": self._events,
            "hours": self._hours,
            "windows": self._windows,
            "sessions": self._sessions,
            "copies": self._copies,
        }
        try:
            make_private_dir(self.cache_path.parent)
            atomic_write_bytes(
                self.cache_path, json.dumps(data, separators=(",", ":")).encode("utf-8")
            )
            self._cache_mtime_ns = self.cache_path.stat().st_mtime_ns
        except OSError as e:
            # The last save stays as it was, and the next refresh reads on from it.
            _logger.debug("token ledger save failed: %s", e)
            return False
        self._file_shape, self._unsaved_read = self._shape(), False
        return True

    def _reload_if_changed(self) -> None:
        """Take another process's save before scanning on top of it, or the
        start of its later scan that changed nothing (:meth:`_take_stamp`)."""
        try:
            mtime_ns = self.cache_path.stat().st_mtime_ns
        except OSError:
            return
        if mtime_ns != self._cache_mtime_ns:
            self._load_cache()
        else:
            self._take_stamp()

    def _stamp_scan(self) -> bool:
        """Record this scan's start beside the ledger file, for a scan after
        which that file still holds all of the ledger (module docstring,
        "Reading within a time budget"). False when the ledger file is not
        the one this process holds, so the scan saves it, or the write failed."""
        if self._foreign or self._cache_mtime_ns is None or self._scanned_at is None:
            return False
        stamp = {"ledger": self._cache_mtime_ns, "scannedAt": self._scanned_at}
        try:
            if self.cache_path.stat().st_mtime_ns != self._cache_mtime_ns:
                return False
            atomic_write_bytes(self.stamp_path, json.dumps(stamp).encode("ascii"))
        except OSError as e:
            _logger.debug("token ledger stamp not written: %s", type(e).__name__)
            return False
        return True

    def _take_stamp(self) -> None:
        """Take the start of a later scan that changed nothing
        (:meth:`_stamp_scan`) as the last scan, when its stamp names the
        ledger file as loaded."""
        if self._scanned_at is None or self._cache_mtime_ns is None:
            return
        try:
            stamp = json.loads(self.stamp_path.read_bytes())
        except (OSError, ValueError, RecursionError):
            return
        if (
            isinstance(stamp, dict)
            and type(stamp.get("ledger")) is int
            and stamp["ledger"] == self._cache_mtime_ns
            and _is_time(stamp.get("scannedAt"))
        ):
            self._scanned_at = max(self._scanned_at, stamp["scannedAt"])

    def _shape(self) -> tuple:
        """What can change in the ledger without a transcript byte read, for
        telling whether its file still holds all of it: how many entries
        each part holds, which a log line raises and a fold or a forgotten
        file lowers, the scan-state numbers, and each session's owner and pin."""
        return (
            len(self._requests), len(self._files), len(self._prompts), len(self._events),
            len(self._sessions), len(self._copies),
            sum(map(len, self._hours.values())), sum(map(len, self._windows.values())),
            self._ingest_from, self._history_from, self._models_from, self._pending_until, self._pending_bytes,
            [meta[:_BEGINS] for meta in self._sessions.values()],
        )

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

    def refresh(
        self,
        roster: Roster,
        *,
        deadline: float | None = None,
        cancel: threading.Event | None = None,
        force: bool = False,
    ) -> bool:
        """Read transcript lines written since the last refresh, within budget.

        ``deadline`` is a ``time.monotonic`` instant; reading stops a save
        reserve before it (:data:`SAVE_RESERVE_S` plus a share per raw row,
        but runs at least :data:`MIN_SCAN_S`), and the ledger is saved, or
        only the scan's start is stamped beside its file when that file
        still holds all of it (module docstring, "Reading within a time
        budget"). ``cancel`` stops the read at the next piece and skips the
        save. Throttled to one scan per :data:`REFRESH_MIN_S` across
        processes unless ``force`` or the last scan left files unread or
        unlisted. If another thread or process is already scanning, returns
        at once. Without Claude Code's ``projects/`` folder it reads only the
        account changes logged, so what the ledger holds is credited as with
        the folder, and writes nothing. Never raises: the counts are
        informational, so an error is logged and False returned; what the
        scan read before it is not saved, and the figures are not to be
        shown.
        """
        self._roster = roster
        if self._foreign:
            return False
        if not self._scan_lock.acquire(blocking=False):
            return True
        try:
            if not self.projects_dir.is_dir():
                # Claude Code never ran here, or its folder is gone: no lock, no ledger file.
                self._ingest_events()
                return True
            self._reload_if_changed()
            now = self.clock()
            if (
                not force
                and self._scanned_at is not None
                and self._pending_bytes == 0
                and self._pending_until is None
                and 0 <= now - self._scanned_at < REFRESH_MIN_S
            ):
                self._ingest_events()
                return True
            # Before the lock, which would create the folder with the umask's mode.
            make_private_dir(self.lock_path.parent)
            lock = FileLock(self.lock_path, timeout=0)
            if not lock.acquire(timeout=0):
                return True
            try:
                # Another process may have saved between the reload above
                # and the lock; scanning on the older state would drop that.
                self._reload_if_changed()
                if self._foreign:
                    return False
                self._scan_all(now, roster, deadline, cancel)
            finally:
                lock.release()
        except Exception as e:  # noqa: BLE001 - see docstring
            _logger.warning("token ledger refresh failed: %s", type(e).__name__)
            _logger.debug("token ledger refresh failed", exc_info=True)
            # What the scan read stays in memory, unsaved, as after a cut walk:
            # nothing before its start counts as complete, and the next
            # refresh is not throttled.
            if self._scanned_at is not None:
                self._pending_until = max(self._pending_until or 0.0, self._scanned_at)
            return False
        finally:
            self._scan_lock.release()
        return True

    def _scan_all(
        self,
        now: float,
        roster: Roster,
        deadline: float | None,
        cancel: threading.Event | None,
    ) -> None:
        """One scan: events, walk, read in order until the deadline, fold, and
        save, or only stamp the scan's start when the ledger file still holds
        all of the ledger (module docstring, "Reading within a time budget")."""
        last_scan = self._scanned_at
        self._scanned_at = now
        # Only a run whose clock was ahead leaves the fold line or the history
        # start past now: requests sent after the newest folded hour still
        # count, and nothing from now back is called complete.
        if self._ingest_from > now:
            self._ingest_from = min(self._after_newest_hour(self._hours), _floor_hour(now))
        if self._history_from is not None and self._history_from > now:
            self._history_from = self._models_from = None
            self._raise_history_from(_floor_hour(now))
        self._ingest_events()
        cleanup_s = _cleanup_period_s(self.config_home)
        if self._history_from is not None and last_scan is not None and now - last_scan > cleanup_s:
            # Claude Code may have deleted transcripts this ledger never read.
            self._raise_history_from(_history_floor(now, cleanup_s))
        if self._history_from is None and not self._files and not self._requests:
            # A cold build: nothing older than Claude Code's cleanup is left to
            # read, and nothing an hourly sum already holds is read again.
            self._ingest_from = max(
                _history_floor(now, cleanup_s), self._after_newest_hour(self._hours)
            )
        stop_at = None
        if deadline is not None:
            stop_at = max(deadline - self._save_reserve_s(), time.monotonic() + MIN_SCAN_S)

        walked, cut = self._walk(stop_at)
        if self._history_from is None and not cut:
            # Everything older than the floor or Claude Code's own cleanup
            # was never here to read. Set once; the fold and a long pause move it.
            self._raise_history_from(_history_floor(now, cleanup_s))

        pending_until: float | None = None
        pending_bytes = 0
        stopped = cut
        for path, key, ino, size, mtime, session, is_subagent in self._scan_order(walked):
            info = self._files.get(key)
            replaced = info is not None and (
                info.get("ino") != ino or size < info.get("off", 0)
            )
            if info is None or replaced:
                # New file, or a different file now under this name (another
                # inode, or shorter than where we stopped): read it from the
                # start. Requests already counted from the old file stay
                # counted, and the message-id check stops them counting twice.
                self._unsaved_read = True
                info = {"ino": ino, "off": 0, "n": 0, "last": None, "prev": None,
                        "s": session, "first": None, "owner": None}
                self._files[key] = info
                meta = None if is_subagent else self._sessions.get(session)
                if meta is not None and meta[_OWNERS] and meta[_OWNERS][-1][0] is None:
                    # Its records not placed yet are read again with it.
                    meta[_OWNERS] = [record for record in meta[_OWNERS] if record[0] is not None]
            if size <= info["off"]:
                continue
            if stopped:
                pending_bytes += size - info["off"]
                pending_until = max(pending_until or 0.0, mtime)
                continue
            self._unsaved_read = True
            try:
                finished = self._scan_file(path, info, session, is_subagent, stop_at, cancel, mtime)
            except OSError as e:
                # Unread, as if the deadline had stopped there, until it can be
                # read: the figures its requests could touch stay lower bounds,
                # and nothing is folded past them.
                _logger.debug("token ledger skipped %s: %s", key, e)
                pending_bytes += max(0, size - info["off"])
                pending_until = max(pending_until or 0.0, mtime)
                continue
            if not finished:
                stopped = True
                pending_bytes += max(0, size - info["off"])
                pending_until = max(pending_until or 0.0, mtime)
        if cancel is not None and cancel.is_set():
            return  # the caller gave up on this slice: leave the file as it was

        if cut:
            # Files the walk never listed may hold anything, so no span that
            # began before this scan is complete.
            pending_until = max(pending_until or 0.0, now)
        else:
            # Forget files that were deleted or have aged out. Their requests
            # stay counted or folded.
            for gone in set(self._files) - {key for _p, key, *_rest in walked}:
                del self._files[gone]
        self._pending_until = pending_until
        self._pending_bytes = pending_bytes
        self._pins(roster, self._timeline(roster), self._sessions, record=True)
        if pending_until is None and not cut:
            self._fold(now, roster)
        if self._unsaved_read or self._shape() != self._file_shape or not self._stamp_scan():
            self._save_cache()

    def _save_reserve_s(self) -> float:
        """Seconds to keep for the fold and the save, by the rows to write."""
        return SAVE_RESERVE_S + SAVE_RESERVE_PER_REQUEST_S * len(self._requests)

    def _walk(self, stop_at: float | None):
        """Every transcript worth reading: ``(path, key, ino, size, mtime,
        session, is_subagent)`` for ``*.jsonl`` files modified since
        ``_ingest_from``, and whether the deadline cut the walk short.
        Each transcript costs one system call besides the listing: on
        Windows an ``os.scandir`` entry carries size and mtime and
        ``inode()`` makes the call, elsewhere ``stat()`` does. A link
        counts as what it leads to, so one that leads to no regular file,
        which could never be read, is left out like a folder."""
        walked = []
        cut = False
        count = 0
        root = self.projects_dir
        try:
            stack = [(root, 0, "")]
            while stack:
                directory, depth, session = stack.pop()
                try:
                    with os.scandir(directory) as it:
                        entries = list(it)
                except OSError:
                    continue
                for entry in entries:
                    count += 1
                    if stop_at is not None and count % 500 == 0 and time.monotonic() >= stop_at:
                        return walked, True
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            # depth 1 = project dirs; depth 2 = session dirs
                            stack.append((Path(entry.path), depth + 1, entry.name if depth == 1 else session))
                            continue
                        if depth < 1 or not entry.name.endswith(".jsonl"):
                            continue
                        if entry.is_symlink():
                            st = os.stat(entry.path)
                            ino = st.st_ino
                        else:
                            st = entry.stat(follow_symlinks=False)
                            ino = entry.inode()
                    except OSError:
                        continue
                    if not S_ISREG(st.st_mode):
                        continue
                    path = Path(entry.path)
                    is_subagent = depth >= 2
                    if st.st_mtime < self._ingest_from:
                        continue
                    key = _file_key(path)
                    file_session = session if is_subagent else path.stem
                    walked.append((path, key, ino, st.st_size, st.st_mtime, file_session, is_subagent))
        except OSError:
            pass
        return walked, cut

    def _scan_order(self, walked):
        """Files with unread bytes, newest session first; within a session
        the main transcript before its subagents, because a subagent's
        requests are charged to the parent's latest prompt at that time."""
        pending = []
        for item in walked:
            path, key, ino, size, mtime, session, is_subagent = item
            info = self._files.get(key)
            if info is not None and info.get("ino") == ino and size <= info.get("off", 0):
                continue
            pending.append(item)
        newest: dict[str, float] = {}
        for item in pending:
            newest[item[5]] = max(newest.get(item[5], 0.0), item[4])
        pending.sort(key=lambda item: (-newest[item[5]], item[6], -item[4]))
        return pending

    def _scan_file(
        self,
        path: Path,
        info: dict,
        session: str,
        is_subagent: bool,
        stop_at: float | None,
        cancel: threading.Event | None,
        mtime: float,
    ) -> bool:
        """Read one transcript from its offset in pieces. Returns True when
        the end of the file was reached, False when the deadline or
        ``cancel`` stopped the read at a line boundary."""
        with open(path, "rb") as fh:
            fh.seek(info["off"])
            while True:
                if cancel is not None and cancel.is_set():
                    return False
                if stop_at is not None and time.monotonic() >= stop_at:
                    return False
                data = fh.read(READ_CHUNK)
                if not data:
                    return True
                while b"\n" not in data:
                    more = fh.read(READ_CHUNK)  # a line longer than a piece
                    if not more:
                        break
                    data += more
                last_newline = data.rfind(b"\n")
                if last_newline < 0:
                    # An unterminated tail at the end of the file. Claude Code
                    # may be partway through writing it; one left behind by a
                    # crash would otherwise be re-read on every scan.
                    if self.clock() - mtime > _MAX_REQUEST_S:
                        info["off"] += len(data)
                    return True
                self._scan_lines(data[: last_newline + 1], info, session, is_subagent)
                info["off"] += last_newline + 1
                fh.seek(info["off"])

    def _scan_lines(self, data: bytes, info: dict, session: str, is_subagent: bool) -> None:
        for raw_line in data.splitlines():
            # A cheap byte test before parsing. Most lines are neither a
            # user record (a prompt or a tool result) nor a reply with usage,
            # and transcripts can be large. The parsed "type" below is what
            # really decides. Until the file's first timestamp is known (when
            # the transcript begins, whatever its record type but a reply
            # whose four usage counts are all 0), every line is parsed.
            if (
                info.get("first") is not None
                and b'"output_tokens"' not in raw_line
                and b'"type":"user"' not in raw_line
                and b'"api_error"' not in raw_line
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
                self._record_owner(record, session, info, is_subagent)
                continue
            if record_type == "assistant" and _zero_usage_reply(record):
                # No request, and its time may be an older reply's: it neither
                # begins the transcript nor triggers the next request.
                continue
            ts = _parse_iso_timestamp(record.get("timestamp"))
            if ts is None:
                continue
            if info.get("first") is None:
                info["first"] = ts
            if record_type == "system":
                # A retry notice: the request goes out again ``retryInMs``
                # later, and that attempt is the one the reply answers.
                retry_ms = record.get("retryInMs")
                if (
                    record.get("subtype") == "api_error"
                    and _is_number(retry_ms)
                    and 0 <= retry_ms <= _MAX_REQUEST_S * 1000
                ):
                    info["prev"] = ts + retry_ms / 1000
                continue
            if record_type not in ("user", "assistant"):
                continue
            if record_type == "user":
                self._record_prompt(record, ts, session, info, is_subagent)
            else:
                self._record_request(record, ts, session, info, is_subagent)
            # Whatever this record was, the next new request was triggered no
            # earlier than now: a prompt, a tool result, or the reply before.
            info["prev"] = ts

    def _record_owner(self, record: dict, session: str, info: dict, is_subagent: bool) -> None:
        """Note which login this transcript says it runs under, as hashes.

        The file remembers its latest owner record, for a session whose
        first request is read there to take (:meth:`_note_session`). A record
        of a session's main transcript joins the session's records unless it
        repeats the one before it, and is placed at the next request read
        there (:meth:`_place_owners`); a subagent's record names the session
        only while no other has.
        """
        account = record.get("accountUuid")
        if not isinstance(account, str) or not account:
            return
        org = record.get("organizationUuid")
        owner = [_login_hash(account), _login_hash(account, org) if isinstance(org, str) and org else None]
        info["owner"] = owner
        meta = self._sessions.get(session)
        if meta is None:
            return
        if is_subagent:
            if not meta[_OWNERS] and meta[_OWNER_ACCOUNT] is None:
                meta[_OWNER_ACCOUNT], meta[_OWNER_LOGIN] = owner
        elif not meta[_OWNERS] or meta[_OWNERS][-1][1:] != owner:
            meta[_OWNERS].append([None, *owner])

    def _place_owners(self, session: str, sent_ts: float) -> None:
        """Place the owner records a session's main transcript held since its
        last request read there at this request's send time, the first one
        they are in effect at. A record placed again, as when a transcript is
        read again, is kept once."""
        meta = self._sessions.get(session)
        if meta is None or not meta[_OWNERS] or meta[_OWNERS][-1][0] is not None:
            return
        placed: list[list] = []
        for record in meta[_OWNERS]:
            if record[0] is None:
                record = [sent_ts, *record[1:]]
            if record not in placed:
                placed.append(record)
        meta[_OWNERS] = placed

    def _note_session(self, session: str, info: dict, sent_ts: float, is_subagent: bool) -> None:
        """Make or update the entry of the session a request was read in: the
        owner its file had named by then, the earliest time any of its
        transcripts begins, and its earliest request, a copy or not (module
        docstring, "Sessions on their own login")."""
        begins = info.get("first")
        if begins is None:
            begins = sent_ts
        meta = self._sessions.get(session)
        if meta is None:
            owner = info.get("owner")
            records = [[sent_ts, *owner]] if owner is not None and not is_subagent else []
            owner = owner or [None, None]
            self._sessions[session] = [owner[0], owner[1], None, begins, sent_ts, None, records]
            return
        meta[_BEGINS] = min(meta[_BEGINS], begins)
        meta[_FIRST] = min(meta[_FIRST], sent_ts)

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

        # When was this request sent? See the module docstring and
        # _MAX_REQUEST_S. The send time decides which account paid.
        trigger_ts = info.get("prev")
        if trigger_ts is not None and 0 <= ts - trigger_ts <= _MAX_REQUEST_S:
            sent_ts = trigger_ts
        else:
            sent_ts = ts
        if not is_subagent:
            self._place_owners(session, sent_ts)
        if sent_ts < self._ingest_from:
            return  # already folded, or before the history floor
        self._note_session(session, info, sent_ts, is_subagent)

        if is_subagent:
            # A subagent's file has no prompts of its own. Charge its
            # requests to the parent session's latest prompt at that time.
            prompt_key = self._prompt_before(session, ts)
        else:
            prompt_key = info.get("last")

        if message_id and message_id in self._by_msg_id:
            # Seen before: a later content block of the same response, or a
            # copy in another session's file. Count it once, by the earliest
            # send time, the largest output and the input sizes of the copy
            # that sent the most (module docstring, "Duplicate records").
            index = self._by_msg_id[message_id]
            counted = self._requests[index]
            earlier = (sent_ts, session, prompt_key or "") < (counted.sent_ts, counted.session, counted.prompt_key or "")
            if session != counted.session:
                # The other sessions that hold it, besides the one it is kept under.
                holders = {counted.session, session, *self._copies.get(message_id, ())}
                holders.discard(session if earlier else counted.session)
                self._copies[message_id] = sorted(holders)
            sent_more = input_tokens + cache_read + cache_write > counted.sent
            self._requests[index] = counted._replace(
                ts=min(ts, counted.ts),
                sent_ts=min(sent_ts, counted.sent_ts),
                session=session if earlier else counted.session,
                prompt_key=prompt_key if earlier else counted.prompt_key,
                model=model if earlier else counted.model,
                input_tokens=input_tokens if sent_more else counted.input_tokens,
                cache_read=cache_read if sent_more else counted.cache_read,
                cache_write=cache_write if sent_more else counted.cache_write,
                output_tokens=max(output_tokens, counted.output_tokens),
            )
            return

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

    def _ingest_events(self) -> None:
        """Add every account event in claude-swap.log and its rotated copies
        that the ledger has not seen (module docstring, "Which account paid").

        ``logging_config`` stamps lines with logging's default ``%(asctime)s``:
        local time, no zone, parsed as local time to match. The log rotates at
        1 MB into ``claude-swap.log.1`` .. ``.3``; all are read, oldest first,
        and cost under 10 ms for a 500 KB file.
        """
        log_files = [
            self.log_path.with_name(f"{self.log_path.name}.{n}")
            for n in range(_LOG_BACKUPS, 0, -1)
        ] + [self.log_path]
        added = False
        for log_file in log_files:
            try:
                with open(log_file, "rb") as fh:
                    for raw in fh:
                        if not any(word in raw for word in _EVENT_WORDS):
                            continue
                        event = _parse_event(raw.decode("utf-8", "replace").rstrip("\r\n"))
                        if event is None:
                            continue
                        key = (event.stamp, event.kind, event.a, event.b)
                        if key in self._event_keys:
                            continue
                        self._event_keys.add(key)
                        self._events.append(event)
                        added = True
            except OSError:
                continue  # no such backup (or no log yet): nothing to add
        if added:
            self._events.sort(key=lambda e: e.ts)

    def _fold(self, now: float, roster: Roster) -> None:
        """Store the 5-hour windows that opened before the new fold line, move
        requests older than :data:`RETENTION_S` into the hourly sums per
        model, and drop what is older than :data:`HISTORY_DAYS` (module
        docstring, "Older history" and "Past 5-hour windows"). A request is
        folded into the identity it is credited to, its session's owner's
        included; the sessions keep their starts. Runs only after a complete
        scan."""
        raw_from = _floor_hour(now - RETENTION_S)
        # No hour is pruned that lies within HISTORY_DAYS of the newest data,
        # so a run whose clock was far ahead cannot drop the whole history.
        newest = max(
            max((r.sent_ts for r in self._requests), default=0.0),
            self._after_newest_hour(self._hours),
        )
        floor = max(0.0, min(_floor_hour(now - HISTORY_S), _floor_hour(newest - HISTORY_S)))
        requests, hours, windows, ingest_from = self._requests, self._hours, self._windows, self._ingest_from
        sessions = self._sessions
        if raw_from > ingest_from:
            credit = self._crediting(roster)[1]
            # Every request a window opening before the line can hold, with its account.
            horizon = raw_from + FIVE_HOUR_S
            credited = [(credit(r)[0], r) for r in requests if r.sent_ts < horizon]
            windows = self._store_windows(credited, raw_from)
            # A session's start outlives its requests (module docstring,
            # "Sessions on their own login").
            sessions = {session: list(meta) for session, meta in sessions.items()}
            for r in requests:
                if r.sent_ts >= raw_from or (r.msg_id is not None and r.msg_id in self._copies):
                    continue
                meta = sessions.get(r.session)
                if meta is not None and (meta[_OWN] is None or r.sent_ts < meta[_OWN]):
                    meta[_OWN] = r.sent_ts
            hours = {tag: dict(cells) for tag, cells in hours.items()}
            copied: set[tuple[str, str]] = set()  # hours copied before they are added to
            keys: dict[int, str] = {}  # hour number -> its key, formatted once
            for tag, request in credited:
                if request.sent_ts >= raw_from:
                    continue
                hour = int(request.sent_ts // _HOUR_S)
                key = keys.get(hour)
                if key is None:
                    key = keys[hour] = _hour_key(hour * _HOUR_S)
                cells = hours.setdefault(tag, {})
                if (tag, key) not in copied:
                    copied.add((tag, key))
                    cells[key] = {model: list(counts) for model, counts in cells.get(key, {}).items()}
                _add_request(cells[key], request)
            requests = [r for r in requests if r.sent_ts >= raw_from]
            ingest_from = raw_from
        floor_key = _hour_key(floor)
        hours = _hours_since(hours, floor_key)
        kept_windows = {}
        for tag, stored in windows.items():
            since = [window for window in stored if window.start >= floor]
            if since:
                kept_windows[tag] = since
        referenced = {r.prompt_key for r in requests}
        prompts = {
            key: meta
            for key, meta in self._prompts.items()
            if meta[0] >= ingest_from or key in referenced
        }
        # Keep the events the floor still needs: everything after the last
        # switch before it, which resolves the account active at the floor.
        events, event_keys = self._events, self._event_keys
        last_before = max(
            (i for i, e in enumerate(events) if e.kind == "switch" and e.ts < floor),
            default=None,
        )
        if last_before is not None:
            events = events[last_before:]
            event_keys = {(e.stamp, e.kind, e.a, e.b) for e in events}
        # Copies of folded requests, and sessions nothing refers to any more.
        kept_ids = {r.msg_id for r in requests if r.msg_id is not None}
        copies = {msg_id: holders for msg_id, holders in self._copies.items() if msg_id in kept_ids}
        live = {r.session for r in requests} | {info.get("s") for info in self._files.values()}
        live.update(session for holders in copies.values() for session in holders)
        sessions = {session: meta for session, meta in sessions.items() if session in live}
        # Swapped in together: an error above leaves the ledger as it was, and
        # a reader never sees it half folded.
        self._requests, self._hours, self._windows = requests, hours, kept_windows
        self._ingest_from, self._prompts = ingest_from, prompts
        self._events, self._event_keys = events, event_keys
        self._sessions, self._copies = sessions, copies
        if self._history_from is not None:
            self._raise_history_from(floor)
        self._reindex()

    def _store_windows(
        self, credited: list[tuple[str, _Request]], until: float
    ) -> dict[str, list[_Window]]:
        """The stored windows with every 5-hour window added that opened
        before ``until`` (module docstring, "Past 5-hour windows"), as a new
        dict. ``credited`` holds the raw requests sent up to five hours past
        ``until``, which complete the last window, each with its account."""
        horizon = until + FIVE_HOUR_S
        by_tag: dict[str, list[_Request]] = defaultdict(list)
        for tag, request in credited:
            by_tag[tag].append(request)
        resets: dict = {}
        if self._five_hour_resets is not None:
            try:
                resets = _dict_or_empty(self._five_hour_resets(self._ingest_from, horizon))
            except Exception as e:  # noqa: BLE001 - recorded readings only refine the rebuild
                _logger.debug("recorded 5-hour resets unreadable: %s", type(e).__name__)
        windows = dict(self._windows)
        for tag in set(by_tag) | set(resets):
            if tag == "?":
                continue  # no account known: its requests open no window
            ends = resets.get(tag)
            new = self._windows_after_stored(
                tag, by_tag.get(tag, ()), ends if isinstance(ends, list) else [], until, horizon
            )
            if new:
                windows[tag] = (self._windows.get(tag) or []) + new
        return windows

    def _windows_after_stored(
        self,
        tag: str,
        rows: Iterable[_Request],
        ends: Iterable[object],
        until: float,
        horizon: float,
    ) -> list[_Window]:
        """The 5-hour windows of ``tag`` that open after its stored ones and
        before ``until`` (module docstring, "Past 5-hour windows"). ``rows``
        are its raw requests, and ``ends`` the resets its recorded readings
        give, of which those of windows that open before ``horizon`` count."""
        stored = self._windows.get(tag) or []
        chain: float | None = stored[-1].end if stored else None
        if chain is not None and (self._history_from is None or chain < self._history_from):
            chain = None  # requests since may have been deleted unread
        # Rows and readings before this are in a stored window, folded, or
        # before the history start.
        since = max(self._ingest_from, chain if chain is not None else self._history_from or 0.0)
        rows = sorted((r for r in rows if r.sent_ts >= since), key=lambda r: r.sent_ts)
        ends = [end for end in ends if _is_number(end) and since <= end - FIVE_HOUR_S < horizon]
        quiet = chain is None and bool(rows) and self._quiet_before(tag, rows[0].sent_ts)
        return _five_hour_windows(rows, ends, chain, quiet, until)

    def _quiet_before(self, tag: str, ts: float) -> bool:
        """Whether ``tag`` is known to have sent nothing in the five hours
        before ``ts``, the first of its raw requests
        :meth:`_windows_after_stored` takes: the stretch lies inside the
        history, and no hour of it before the fold line holds a sum of the
        account."""
        since = ts - FIVE_HOUR_S
        if self._history_from is None or since < self._history_from:
            return False
        hours = self._hours.get(tag) or {}
        hour = _floor_hour(since)
        while hour < min(ts, self._ingest_from):
            key = _hour_key(hour)
            if key in hours:
                return False
            hour += _HOUR_S
        return True

    # -- queries ----------------------------------------------------------

    def _timeline(self, roster: Roster) -> _Timeline:
        return _build_timeline(self._events, roster)

    def _pins(
        self,
        roster: Roster,
        timeline: _Timeline,
        sessions: dict[str, list],
        record: bool = False,
    ) -> tuple[dict[str, str], dict[str, float]]:
        """Session id -> the identity a session on its own login is credited
        to, and the sessions' starts when any was needed (module docstring,
        "Sessions on their own login").

        A session's owner is the record in effect at its start
        (:func:`_owner_at`). A session whose owner names a stored login of an
        identity in ``roster`` is credited to it when that identity was
        active neither when the session's transcripts begin nor when it
        starts. Any other session keeps the decision recorded at the last
        refresh whose roster named its owner, unless its owner changed since.
        ``record`` records the owners and the decisions made here in the
        sessions' entries.
        """
        logins = _Logins(roster.logins)
        tags = roster.tags()
        starts: dict[str, float] | None = None
        owners: dict[str, str] = {}
        pinned: dict[str, str] = {}
        for session, meta in tuple(sessions.items()):
            records = meta[_OWNERS]
            if len(records) > 1:
                # Which record is in effect depends on where the session starts.
                if starts is None:
                    starts = self._session_starts(sessions)
                owner = _owner_at(records, starts[session])
            elif records:
                owner = (records[0][1], records[0][2])
            else:
                owner = (meta[_OWNER_ACCOUNT], meta[_OWNER_LOGIN])
            decided = meta[_PIN]
            if owner != (meta[_OWNER_ACCOUNT], meta[_OWNER_LOGIN]):
                decided = None  # made for another owner
                if record:
                    meta[_OWNER_ACCOUNT], meta[_OWNER_LOGIN], meta[_PIN] = owner[0], owner[1], None
            slot = logins.slot(*owner)
            tag = tags.get(slot) if slot is not None else None
            if tag is not None:
                owners[session] = tag
            elif decided is not None:
                pinned[session] = decided
        if starts is None:
            starts = self._session_starts(sessions) if owners or pinned else {}
        for session, tag in owners.items():
            meta = sessions[session]
            own_login = timeline.at(meta[_BEGINS]) != tag and timeline.at(starts[session]) != tag
            pin = tag if own_login else None
            if record:
                meta[_PIN] = pin
            if pin is not None:
                pinned[session] = pin
        return pinned, starts

    def _session_starts(self, sessions: dict[str, list] | None = None) -> dict[str, float]:
        """Session id -> its start: its earliest request no other session
        holds, or its earliest request when every one is held elsewhere too
        (module docstring, "Sessions on their own login"). ``sessions`` is the
        ledger's own unless a reader passes its copy."""
        sessions = self._sessions if sessions is None else sessions
        own: dict[str, float] = {}
        for request in self._requests:
            if request.msg_id is not None and request.msg_id in self._copies:
                continue
            if request.session not in own or request.sent_ts < own[request.session]:
                own[request.session] = request.sent_ts
        starts: dict[str, float] = {}
        for session, meta in tuple(sessions.items()):
            candidates = [t for t in (own.get(session), meta[_OWN]) if t is not None]
            starts[session] = min(candidates) if candidates else meta[_FIRST]
        return starts

    def _crediting(self, roster: Roster) -> tuple[_Timeline, Callable[[_Request], tuple[str, bool]]]:
        """The timeline, and a function that names the identity a request is
        credited to and whether a session's owner decided it (module
        docstring, "Which account paid" and "Sessions on their own login")."""
        timeline = self._timeline(roster)

        def by_time(request: _Request) -> tuple[str, bool]:
            return timeline.at(request.sent_ts), False

        # One copy for every lookup, as a refresh in another thread may add
        # sessions or swap in a folded set meanwhile.
        pinned, starts = self._pins(roster, timeline, dict(self._sessions))
        if not pinned:
            return timeline, by_time
        copies = self._copies

        def credit(request: _Request) -> tuple[str, bool]:
            holders = copies.get(request.msg_id) if request.msg_id is not None else None
            if holders is None:
                tag = pinned.get(request.session)
                return (tag, True) if tag is not None else by_time(request)
            # A copy: the sessions that had started by its send time could
            # have sent it, or all that hold it when none had.
            every = (request.session, *holders)
            started = [s for s in every if s in starts and starts[s] <= request.sent_ts]
            tags = {pinned.get(session) for session in started or every}
            if len(tags) == 1 and None not in tags:
                return tags.pop(), True
            return by_time(request)

        return timeline, credit

    def request_count(self) -> int:
        """How many requests the ledger holds one by one (:data:`RETENTION_S`):
        what the time of a save, or of sums over many windows, grows with."""
        return len(self._requests)

    def coverage(self) -> Coverage:
        """How far the ledger has read (see :class:`Coverage`)."""
        return Coverage(
            self._scanned_at, self._pending_until, self._pending_bytes,
            self._history_from, self._ingest_from, self._models_from,
        )

    def span_totals(self, spans: Sequence[Span], roster: Roster) -> list[Count]:
        """The sum over each span, in one pass over the ledger.

        A span that starts before ``ingestFrom`` adds the hourly sums of its
        identity from the hour that holds its start up to the hour that holds
        its end, of the models its filter selects; one with a filter that
        starts before ``modelsFrom`` is incomplete (module docstring, "Older
        history"). An end never makes a span complete: an unread file can
        hold requests from any time before it was last written.
        """
        counts = [Count() for _ in spans]
        by_tag: dict[str, list[int]] = defaultdict(list)
        for i, span in enumerate(spans):
            by_tag[span.tag].append(i)
        if by_tag:
            credit = self._crediting(roster)[1]
            for request in self._requests:
                indexes = by_tag.get(credit(request)[0])
                if not indexes:
                    continue
                for i in indexes:
                    span = spans[i]
                    if request.sent_ts < span.start:
                        continue
                    if span.end is not None and request.sent_ts >= span.end:
                        continue
                    if span.fragment is not None and span.fragment not in (request.model or ""):
                        continue
                    counts[i].sent += request.sent
                    counts[i].received += request.output_tokens
        coverage = self.coverage()
        for i, span in enumerate(spans):
            if span.start < self._ingest_from:
                start_key = _hour_key(span.start)
                end_key = _hour_key(span.end) if span.end is not None else None
                for key, models in (self._hours.get(span.tag) or {}).items():
                    if key < start_key or (end_key is not None and key >= end_key):
                        continue
                    for model, (inp, read, write, out) in models.items():
                        if span.fragment is None or span.fragment in model:
                            counts[i].sent += inp + read + write
                            counts[i].received += out
                if span.fragment is not None and (
                    self._models_from is None or span.start < self._models_from
                ):
                    counts[i].complete = False
            counts[i].complete = counts[i].complete and coverage.covers(span.start)
        return counts

    def history(
        self, roster: Roster, tags: Collection[str]
    ) -> dict[str, tuple[list[_Request], list[tuple[float, str, int, int, int, int]]]]:
        """Each of ``tags``' token history, for sums over many windows
        (``token_series.TokenIndex``).

        Per tag: its raw requests by send time, credited as
        :meth:`span_totals` credits them with ``roster`` (a ``cswap run``
        session's to its owner's identity), and its hourly sums by hour, each
        ``(hour start, model, input, cache read, cache write, output)`` with
        the hour placed as :func:`_hour_start` says. One pass credits every
        raw request once.
        """
        wanted = set(tags)
        requests: dict[str, list[_Request]] = {tag: [] for tag in wanted}
        if wanted:
            credit = self._crediting(roster)[1]
            for request in self._requests:
                kept = requests.get(credit(request)[0])
                if kept is not None:
                    kept.append(request)
        hours = self._hours
        out = {}
        for tag in wanted:
            cells = [
                (hour, model, *counts)
                for key, models in (hours.get(tag) or {}).items()
                if (hour := _hour_start(key)) is not None
                for model, counts in models.items()
            ]
            cells.sort(key=itemgetter(0))
            out[tag] = (sorted(requests[tag], key=attrgetter("sent_ts")), cells)
        return out

    def five_hour_history(
        self,
        requests: Mapping[str, Sequence[_Request]],
        ends: Mapping[str, Sequence[float]],
        first_row_at: float | None,
        now: float,
    ) -> dict[str, tuple[list[tuple[int, int, int, int, int, int, bool]], bool]]:
        """Each tag's 5-hour windows up to ``now``, and whether its rebuilt
        ones are confirmed (module docstring, "Past 5-hour windows").

        ``requests`` holds each tag's raw requests, as :meth:`history`
        credits them; ``ends`` resets that check the rebuild besides those
        the recorded readings give, such as a stored usage reading's, and
        place no window, since a fold reads only the recorded ones; and
        ``first_row_at`` when the recorded readings begin. Per tag: its
        stored windows, then those the next folds would store, oldest
        first, each ``(start, end, sent, received, cache read, cache write,
        rebuilt)``; and :func:`rebuild_confirmed` over the windows its raw
        requests open by themselves, checked against both kinds of reset
        once every transcript is read, else False (module docstring).
        """
        recorded: dict = {}
        if self._five_hour_resets is not None:
            try:
                recorded = _dict_or_empty(self._five_hour_resets(self._ingest_from, now))
            except Exception as e:  # noqa: BLE001 - recorded readings only refine the rebuild
                _logger.debug("recorded 5-hour resets unreadable: %s", type(e).__name__)
        # The rebuild needs a second pass only where it can be confirmed.
        check = (
            first_row_at is not None
            and first_row_at <= now - REBUILD_RECORDED_S
            and self.coverage().complete
        )
        out = {}
        for tag, rows in requests.items():
            resets = recorded.get(tag)
            resets = resets if isinstance(resets, list) else []
            windows = (self._windows.get(tag) or []) + self._windows_after_stored(
                tag, rows, resets, math.inf, math.inf
            )
            confirmed = check and rebuild_confirmed(
                self._windows_after_stored(tag, rows, (), math.inf, math.inf),
                [*resets, *ends.get(tag, ())], first_row_at, now,
            )
            out[tag] = ([_window_sums(window) for window in windows], confirmed)
        return out

    def prompts(self, since: float = 0.0, roster: Roster | None = None) -> list[Prompt]:
        """Every prompt with a request sent at or after ``since``, oldest
        first, with accounts named by today's slot (``"?"`` when the identity
        holds no slot today). A split prompt's accounts, and any prompt's
        models, come in the order they first served it by send time, whatever
        order the transcripts were read in. ``roster`` defaults to the last
        refresh's; its ``logins`` credit a ``cswap run`` session to its own
        account (module docstring, "Sessions on their own login")."""
        roster = roster or self._roster or Roster({})
        credit = self._crediting(roster)[1]
        slot_of = roster.slot_of()
        by_key: dict[str, Prompt] = {}
        # Prompt key -> account (first_sent) or model (model_sent) -> the send
        # time of its first request there.
        first_sent: dict[str, dict[str, float]] = {}
        model_sent: dict[str, dict[str, float]] = {}
        for request in self._requests:
            if request.sent_ts < since:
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

            account = slot_of.get(credit(request)[0], "?")
            sent_on = first_sent.setdefault(key, {})
            if request.sent_ts < sent_on.get(account, math.inf):
                sent_on[account] = request.sent_ts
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
            model_on = model_sent.setdefault(key, {})
            if request.sent_ts < model_on.get(model, math.inf):
                model_on[model] = request.sent_ts
        for prompt in by_key.values():
            # The ledger holds requests in the order they were read, so a copy
            # read first can come before requests sent ahead of it. A tie in
            # send time goes by name.
            sent_on = first_sent[prompt.key]
            order = sorted(prompt.accounts, key=lambda account: (sent_on[account], account))
            prompt.accounts = {account: prompt.accounts[account] for account in order}
            prompt.account = order[0]
            model_on = model_sent[prompt.key]
            models = sorted(prompt.models, key=lambda model: (model_on[model], model))
            prompt.models = {model: prompt.models[model] for model in models}
        return sorted(by_key.values(), key=lambda p: p.ts)

    def totals(self, since: float, roster: Roster | None = None) -> dict[str, dict]:
        """Per-slot totals of requests sent at or after ``since``.

        ``{slot: {sent, received, calls, prompts, cache_read, uncertain_calls,
        uncertain_sent}}``. Summed request by request, so a prompt that a
        switch split puts each request's tokens on the account that paid for
        it. ``prompts`` counts the prompts an account served at least one
        request of; a split prompt therefore counts once under each of its
        accounts. Requests whose identity holds no slot today are listed
        under ``"?"``. ``uncertain_*`` are the part sent within
        :data:`UNCERTAIN_AFTER_SWITCH_S` after a switch; requests of a session
        credited to its own login (``cswap run``) never are. ``roster`` is as
        for :meth:`prompts`.
        """
        def empty() -> dict:
            return {
                "sent": 0, "received": 0, "calls": 0, "prompts": 0, "cache_read": 0,
                "uncertain_calls": 0, "uncertain_sent": 0,
            }

        roster = roster or self._roster or Roster({})
        timeline, credit = self._crediting(roster)
        slot_of = roster.slot_of()
        by_account: dict[str, dict] = defaultdict(empty)
        prompts_seen: dict[str, set[str]] = defaultdict(set)
        for request in self._requests:
            if request.sent_ts < since:
                continue
            tag, pinned = credit(request)
            account = slot_of.get(tag, "?")
            row = by_account[account]
            row["sent"] += request.sent
            row["received"] += request.output_tokens
            row["calls"] += 1
            row["cache_read"] += request.cache_read
            if not pinned and timeline.just_after_switch(request.sent_ts):
                row["uncertain_calls"] += 1
                row["uncertain_sent"] += request.sent
            prompts_seen[account].add(request.prompt_key or f"{request.session}:0")
        for account, keys in prompts_seen.items():
            by_account[account]["prompts"] = len(keys)
        return dict(by_account)


# One Ledger per (backup root, config home), shared by everything in this process.
_LEDGERS: dict[tuple[str, str], Ledger] = {}
_LEDGERS_LOCK = threading.Lock()


def ledger_for(backup_root: Path, config_dir: Path | None = None) -> Ledger:
    """Return the shared :class:`Ledger` for ``backup_root`` and the config
    home (``config_dir``, by default as :class:`Ledger` takes it), creating
    it once.

    The ledger reads the 5-hour resets the usage recorder kept
    (:func:`usage_readings.five_hour_resets`).
    """
    from claude_swap import usage_readings  # it imports this module

    home = Path(config_dir) if config_dir is not None else get_claude_config_home()
    with _LEDGERS_LOCK:
        key = (str(backup_root), str(home))
        if key not in _LEDGERS:
            _LEDGERS[key] = Ledger(
                backup_root,
                home,
                five_hour_resets=functools.partial(usage_readings.five_hour_resets, backup_root),
            )
        return _LEDGERS[key]


def transcripts_present(config_dir: Path | None = None) -> bool:
    """Whether Claude Code has a ``projects/`` folder to read here, in the
    config home a :class:`Ledger` reads by default."""
    home = Path(config_dir) if config_dir is not None else get_claude_config_home()
    return (home / "projects").is_dir()


def deadline_for(started: float, budget: float = SCAN_BUDGET_S) -> float:
    """The ``time.monotonic`` instant a refresh begun for a command that
    started at ``started`` must stop reading by: ``budget`` seconds after
    the start, :data:`SCAN_BUDGET_S` unless the command keeps some of it for
    work of its own after the read, or :data:`MIN_SCAN_S` from now when that
    has passed."""
    return max(started + budget, time.monotonic() + MIN_SCAN_S)


class Refresh:
    """A refresh running in its own thread (``start_refresh``). ``failed``
    turns True when it stopped on an error (:meth:`Ledger.refresh`)."""

    def __init__(self, ledger: Ledger, roster: Roster, deadline: float | None, force: bool):
        self.ledger = ledger
        self.deadline = deadline
        self.failed = False
        self._cancel = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            args=(roster, force),
            name="cswap-tokens",
            daemon=True,
        )
        self._thread.start()

    def _run(self, roster: Roster, force: bool) -> None:
        ok = self.ledger.refresh(roster, deadline=self.deadline, cancel=self._cancel, force=force)
        self.failed = not ok

    def wait(self, timeout: float | None) -> bool:
        """Wait up to ``timeout`` seconds; True once the refresh has finished."""
        self._thread.join(max(0.0, timeout) if timeout is not None else None)
        return not self._thread.is_alive()

    def cancel(self) -> None:
        """Stop the read at its next piece and skip this slice's save."""
        self._cancel.set()


def start_refresh(
    ledger: Ledger, roster: Roster, deadline: float | None, *, force: bool = False
) -> Refresh:
    """Run ``ledger.refresh`` in a daemon thread, so a command can collect
    usage over the network meanwhile. The ledger holds its paths, so the
    thread takes none from the environment."""
    return Refresh(ledger, roster, deadline, force)


class Scan:
    """A ledger loaded in a daemon thread that then starts its
    :class:`Refresh` (``start_scan``). ``load_s`` is how many seconds the
    load took, once it is done."""

    def __init__(self, backup_root: Path, config_dir: Path, roster: Roster, started: float):
        self.load_s: float | None = None
        self._refresh: Refresh | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._load,
            args=(backup_root, config_dir, roster, started),
            name="cswap-tokens-load",
            daemon=True,
        )
        self._begun = time.monotonic()
        self._thread.start()

    def _load(self, backup_root: Path, config_dir: Path, roster: Roster, started: float) -> None:
        try:
            ledger = ledger_for(backup_root, config_dir)
            self.load_s = time.monotonic() - self._begun
            self._refresh = start_refresh(ledger, roster, deadline_for(started))
        except BaseException as e:  # noqa: BLE001 - raised again by loaded()
            self._error = e

    def loaded(self) -> Refresh:
        """Wait for the load and return the refresh it started, or raise,
        on the waiting thread, what stopped the load."""
        self._thread.join()
        if self._error is not None:
            raise self._error
        return self._refresh


def start_scan(backup_root: Path, roster: Roster, started: float) -> Scan:
    """Load the shared ledger of ``backup_root`` in a daemon thread, which
    then starts its refresh with ``roster`` (:func:`start_refresh`), so a
    command collects usage over the network while both run.

    The refresh reads until :func:`deadline_for` of ``started``, the
    command's start, taken once the ledger is loaded: the load counts
    against the budget, and a refresh that starts after the budget is spent
    still reads for :data:`MIN_SCAN_S`. The config home is resolved here, on
    the calling thread, so the thread takes no path from the environment.
    """
    return Scan(backup_root, get_claude_config_home(), roster, started)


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
