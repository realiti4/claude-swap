"""Read the tail of a Claude Code session transcript to tell whether the
session is stopped on a usage limit, and when that limit resets.

Claude Code appends one JSON record per line to
``<config_home>/projects/<project>/<sessionId>.jsonl``. A usage-limit stop is
a synthetic assistant record (``isApiErrorMessage: true``, ``apiError:
"usage_limit_reached"``) whose ``apiErrorParams.rate_limit_info`` carries the
reset epoch and the limit type. The user-facing text changes between
versions ("You've hit your session limit · resets 2am", later "...5-hour
limit..."), so only the structured fields are trusted, with the older
``"...limit reached|<epoch>"`` text format as a fallback.

Only main-chain turn records count (``type`` user/assistant, not sidechain,
not meta); bookkeeping records (queue operations, titles, attachments) are
skipped. Reading is tail-only and never raises: an unreadable transcript is
``UNKNOWN``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Plenty for the last few turns even with large tool results; a tail that
# doesn't reach back far enough only ever hides older history, never the end.
TAIL_BYTES = 512 * 1024

STALLED = "stalled"  # the last turn record is a usage-limit stop
PROGRESSED = "progressed"  # Claude produced real output after the last stop
PENDING = "pending"  # a prompt is in flight: a user turn after the stop, no reply yet
UNKNOWN = "unknown"  # no readable turn records

_LEGACY_LIMIT_TEXT = re.compile(r"limit reached\|(\d{9,11})")


@dataclass(frozen=True)
class Stall:
    """One usage-limit stop as recorded in the transcript."""

    uuid: str
    at: float  # epoch seconds of the stop
    resets_at: float | None  # epoch seconds the limit lifts, when recorded
    limit_type: str | None  # "five_hour", "seven_day", ...
    text: str  # what the user saw


@dataclass(frozen=True)
class TranscriptState:
    status: str
    stall: Stall | None = None
    permission_mode: str | None = None  # last permissionMode recorded in the tail
    # Timestamps within the tail, oldest first: real assistant output, and
    # prompts a human typed (peer messages and task notifications excluded).
    progress_times: tuple[float, ...] = ()
    human_prompt_times: tuple[float, ...] = ()

    def progressed_since(self, ts: float) -> bool:
        return any(t > ts for t in self.progress_times)

    def prompted_since(self, ts: float) -> bool:
        return any(t > ts for t in self.human_prompt_times)


def _epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text_of(record: dict) -> str:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return ""


def _limit_info(record: dict) -> dict:
    params = record.get("apiErrorParams")
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    if isinstance(info, dict):
        return info
    quota = record.get("quotaLimits")
    return quota if isinstance(quota, dict) else {}


def usage_limit_stall(record: dict) -> Stall | None:
    """The :class:`Stall` a record represents, or ``None`` if it isn't one."""
    if record.get("type") != "assistant" or not record.get("isApiErrorMessage"):
        return None
    info = _limit_info(record)
    text = _text_of(record)
    legacy = _LEGACY_LIMIT_TEXT.search(text)
    is_limit = (
        record.get("apiError") == "usage_limit_reached"
        or info.get("status") == "rejected"
        or legacy is not None
    )
    if not is_limit:
        return None
    resets_at = info.get("resetsAt")
    if not isinstance(resets_at, (int, float)) or isinstance(resets_at, bool):
        resets_at = float(legacy.group(1)) if legacy else None
    limit_type = info.get("rateLimitType")
    return Stall(
        uuid=str(record.get("uuid") or ""),
        at=_epoch(record.get("timestamp")) or 0.0,
        resets_at=float(resets_at) if resets_at is not None else None,
        limit_type=limit_type if isinstance(limit_type, str) else None,
        text=text.strip(),
    )


def _tail_records(path: Path, tail_bytes: int) -> list[dict]:
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - tail_bytes)
        fh.seek(start)
        data = fh.read()
    lines = data.split(b"\n")
    if start > 0:
        lines = lines[1:]  # the first line is a partial record
    records = []
    for raw in lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _origin_kind(record: dict) -> str | None:
    origin = record.get("origin")
    return origin.get("kind") if isinstance(origin, dict) else None


def _is_turn_record(record: dict) -> bool:
    # Peer (cross-session) messages are recorded as meta user turns, so they
    # are skipped here; only the reply they provoke moves the state. The same
    # goes for a background task's completion notice: one usually lands right
    # after a limit stop (the stop ends the turn its task was running under)
    # and sits there unanswered, so counting it as a prompt hid 7 of 17 real
    # stops (2026-11-04 to 11-09) and their waiters stood down.
    return (
        record.get("type") in ("user", "assistant")
        and not record.get("isSidechain")
        and not record.get("isMeta")
        and _origin_kind(record) != "task-notification"
    )


def _is_human_prompt(record: dict) -> bool:
    return _origin_kind(record) == "human" or record.get("turnOrigin") == "human"


def _inbound_text(record: dict) -> str:
    """Text of a record that can carry an inbound message, else ``""``: a
    user turn's own text (never tool results or assistant output, which may
    merely quote it), or a queued-command attachment's prompt."""
    if record.get("type") == "user":
        return _text_of(record)
    attachment = record.get("attachment")
    if record.get("type") == "attachment" and isinstance(attachment, dict):
        prompt = attachment.get("prompt")
        if isinstance(prompt, str):
            return prompt
        if isinstance(prompt, list):  # content blocks, as typed prompts are queued
            return " ".join(
                b.get("text", "")
                for b in prompt
                if isinstance(b, dict) and isinstance(b.get("text"), str)
            )
    return ""


def recorded_since(
    path: Path | str, needle: str, since: float, tail_bytes: int = TAIL_BYTES
) -> bool:
    """Whether an inbound message containing ``needle`` was recorded at or
    after ``since``.

    Used to confirm a delivered cross-session message: Claude Code records it
    as a queued-command attachment (mid-turn) or a meta user turn (idle), and
    records nothing at all for a message its inbound controls held or refused.
    """
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return False
    for record in records:
        if needle not in _inbound_text(record):
            continue
        ts = _epoch(record.get("timestamp"))
        if ts is not None and ts >= since:
            return True
    return False


@dataclass(frozen=True)
class ReplyOutcome:
    """How the session answered a delivered message: the first main-chain
    assistant record after it."""

    ok: bool  # real output (or a new usage-limit stop, which re-arms itself)
    error: str = ""  # the API error that answered it instead, when not ok
    text: str = ""
    # The account itself was refused (401/403: lapsed subscription, revoked
    # login), as opposed to a transient error such as an overload.
    account_refused: bool = False
    # The organization the refused request ran under, from the
    # ``credential_org`` attachment Claude Code records before a request;
    # "" when none was recorded.
    org_uuid: str = ""
    # The live sign-in isn't this session's owner: a synthetic, never-sent
    # record (``apiError: "stored_login_refused"``, ``apiErrorParams.refusal:
    # "session_owner_profile"``), the client-side counterpart of the
    # VS Code "Nothing was sent: This session can't continue on your current
    # sign-in" dialog (measured Claude Code 2.1.353, 2026-12-20). Unlike
    # ``account_refused``, the fix is never "try a different account" -- it
    # is "land back on the one that owns this session" (``record.identity``).
    wrong_owner: bool = False


def reply_outcome(
    path: Path | str, needle: str, since: float, tail_bytes: int = TAIL_BYTES
) -> ReplyOutcome | None:
    """The answer to the latest inbound message containing ``needle``
    recorded at or after ``since``; ``None`` while there is none yet.

    A continue that lands on an account Claude Code can't use (a lapsed
    subscription answers 403 ``oauth_org_not_allowed``) ends in an API error
    that is no usage-limit stop, so no hook re-arms it: the session just sits
    there. Telling that apart from real output is what keeps a failed
    continue from being reported as "resumed". The same is true, for a
    different reason, when the live sign-in is simply not who this session
    belongs to: Claude Code never sends the request and records a synthetic
    ``stored_login_refused`` / ``session_owner_profile`` refusal instead.
    """
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    start = None
    for index, record in enumerate(records):
        ts = _epoch(record.get("timestamp"))
        if needle in _inbound_text(record) and ts is not None and ts >= since:
            start = index
    if start is None:
        return None
    org_uuid = ""
    for record in records[start + 1 :]:
        attachment = record.get("attachment")
        if (
            record.get("type") == "attachment"
            and isinstance(attachment, dict)
            and attachment.get("type") == "credential_org"
            and isinstance(attachment.get("organizationUuid"), str)
        ):
            org_uuid = attachment["organizationUuid"]
            continue
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        if not record.get("isApiErrorMessage") or usage_limit_stall(record) is not None:
            return ReplyOutcome(ok=True)
        error = record.get("error") or record.get("apiError") or "api-error"
        return ReplyOutcome(
            ok=False,
            error=str(error),
            text=_text_of(record).strip(),
            account_refused=record.get("apiErrorStatus") in (401, 403),
            org_uuid=org_uuid,
            wrong_owner=_is_wrong_owner(record),
        )
    return None


@dataclass(frozen=True)
class SessionOwner:
    """The account a session belongs to: the last ``session-owner`` record.

    Claude Code 2.1.353 re-appends it with the session's metadata before each
    request. A record carrying ``via`` (``"login"``) is enforced: another
    sign-in can't continue the session in place (measured 2026-12-20; one
    without ``via`` from an older session still continued).
    """

    org_uuid: str
    account_uuid: str = ""
    via: str | None = None


def _is_wrong_owner(record: dict) -> bool:
    params = record.get("apiErrorParams")
    refusal = params.get("refusal") if isinstance(params, dict) else None
    return record.get("apiError") == "stored_login_refused" and refusal == "session_owner_profile"


def session_owner(path: Path | str, tail_bytes: int = TAIL_BYTES) -> SessionOwner | None:
    """The session's owner, from the transcript's last ``session-owner``
    record; ``None`` when none is recorded (or the file can't be read)."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    for record in reversed(records):
        org = record.get("organizationUuid")
        if record.get("type") == "session-owner" and isinstance(org, str) and org:
            account = record.get("accountUuid")
            via = record.get("via")
            return SessionOwner(
                org_uuid=org,
                account_uuid=account if isinstance(account, str) else "",
                via=via if isinstance(via, str) else None,
            )
    return None


def last_model(path: Path | str, tail_bytes: int = TAIL_BYTES) -> str | None:
    """The model of the session's last real (non-synthetic) answer."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    for record in reversed(records):
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        message = record.get("message")
        model = message.get("model") if isinstance(message, dict) else None
        if isinstance(model, str) and model and model != "<synthetic>":
            return model
    return None


def session_title(path: Path | str, tail_bytes: int = TAIL_BYTES) -> str | None:
    """The session's name: its last custom title (``/rename``), else the
    title Claude Code generated for it."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    generated = None
    for record in reversed(records):
        if record.get("type") == "custom-title" and isinstance(record.get("customTitle"), str):
            return record["customTitle"].strip() or None
        if generated is None and record.get("type") == "ai-title":
            title = record.get("aiTitle")
            generated = title.strip() if isinstance(title, str) and title.strip() else None
    return generated


def last_answer_uuid(path: Path | str, tail_bytes: int = TAIL_BYTES) -> str | None:
    """The uuid of the session's last real answer: where its conversation
    stands. Refusals and other synthetic records don't move it, so a session
    refused several times at one point keeps one anchor."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    for record in reversed(records):
        if (
            _is_turn_record(record)
            and record.get("type") == "assistant"
            and not record.get("isApiErrorMessage")
            and isinstance(record.get("uuid"), str)
        ):
            return record["uuid"]
    return None


def copied_from(path: Path | str, head_bytes: int = 256 * 1024) -> set[str]:
    """Session ids this transcript was copied from: ``derived-from`` entries
    with ``via: "fork"`` (Claude Code 2.1.353), or ``forkedFrom`` on its
    records (earlier copies, and the extension's "Continue in a copy")."""
    found: set[str] = set()
    try:
        with Path(path).open("rb") as fh:
            data = fh.read(head_bytes)
    except OSError:
        return found
    for raw in data.split(b"\n"):
        if b"derived-from" not in raw and b"forkedFrom" not in raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        sessions = record.get("sessions") if record.get("type") == "derived-from" else None
        for entry in sessions if isinstance(sessions, list) else ():
            if isinstance(entry, dict) and entry.get("via") == "fork":
                if isinstance(entry.get("id"), str):
                    found.add(entry["id"])
        forked = record.get("forkedFrom")
        if isinstance(forked, dict) and isinstance(forked.get("sessionId"), str):
            found.add(forked["sessionId"])
    return found


def prompt_recorded_at(
    path: Path | str, text: str, since: float, tail_bytes: int = TAIL_BYTES
) -> float | None:
    """When the session recorded a typed prompt: the last main-chain user
    turn at or after ``since`` whose text is ``text``. Falls back to the last
    turn a human typed when no text matches (Claude Code may store a prompt
    with its pasted blocks expanded). ``None`` while neither is there."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    wanted = text.strip()
    exact = human = None
    for record in records:
        if record.get("type") != "user" or not _is_turn_record(record):
            continue
        ts = _epoch(record.get("timestamp"))
        if ts is None or ts < since:
            continue
        if wanted and _text_of(record).strip() == wanted:
            exact = ts
        if _is_human_prompt(record):
            human = ts
    return exact if exact is not None else human


@dataclass(frozen=True)
class Answer:
    """The first main-chain answer recorded after a moment."""

    uuid: str
    at: float
    wrong_owner: bool  # refused: the live sign-in isn't the session's owner
    error: str = ""  # another API error, when not ok and not wrong_owner

    @property
    def ok(self) -> bool:
        return not self.wrong_owner and not self.error


def answer_since(path: Path | str, since: float, tail_bytes: int = TAIL_BYTES) -> Answer | None:
    """The first main-chain assistant record at or after ``since``; ``None``
    while there is none. Tells a prompt that went through from one Claude
    Code refused to send (the hook that saw the prompt can't know yet)."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return None
    for record in records:
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        ts = _epoch(record.get("timestamp"))
        if ts is None or ts < since:
            continue
        uuid = str(record.get("uuid") or "")
        if not record.get("isApiErrorMessage") or usage_limit_stall(record) is not None:
            return Answer(uuid=uuid, at=ts, wrong_owner=False)
        if _is_wrong_owner(record):
            return Answer(uuid=uuid, at=ts, wrong_owner=True)
        error = record.get("error") or record.get("apiError") or "api-error"
        return Answer(uuid=uuid, at=ts, wrong_owner=False, error=str(error))
    return None


def read_transcript_state(path: Path | str, tail_bytes: int = TAIL_BYTES) -> TranscriptState:
    """Classify the session's position relative to its last usage-limit stop."""
    try:
        records = _tail_records(Path(path), tail_bytes)
    except OSError:
        return TranscriptState(UNKNOWN)

    permission_mode = None
    progress: list[float] = []
    prompts: list[float] = []
    status, stall = UNKNOWN, None
    for record in records:
        mode = record.get("permissionMode")
        if isinstance(mode, str) and mode:
            permission_mode = mode
        if not _is_turn_record(record):
            continue
        found = usage_limit_stall(record)
        if found is not None:
            status, stall = STALLED, found
        elif record.get("type") == "assistant":
            if record.get("isApiErrorMessage"):
                # Another API error (overload, ...) is not progress, and it
                # doesn't lift an earlier limit stop either.
                continue
            status, stall = PROGRESSED, None
            ts = _epoch(record.get("timestamp"))
            if ts is not None:
                progress.append(ts)
        else:
            status, stall = PENDING, None
            ts = _epoch(record.get("timestamp"))
            if ts is not None and _is_human_prompt(record):
                prompts.append(ts)
    return TranscriptState(
        status=status,
        stall=stall,
        permission_mode=permission_mode,
        progress_times=tuple(progress),
        human_prompt_times=tuple(prompts),
    )
