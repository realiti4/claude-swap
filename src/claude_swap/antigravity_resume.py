"""Auto-continue for Google Antigravity: carry on a conversation that a model
quota stopped, once the quota is back. The Claude Code version is
:mod:`claude_swap.resume`; this one follows the same three steps on
Antigravity's own primitives (see :mod:`claude_swap.antigravity`).

1. **Arm.** ``cswap agy install`` writes a small Antigravity plugin whose
   ``Stop`` hook (``hooks/stop.py``) runs after every turn. Antigravity waits
   for hooks, so the script returns ``{}`` at once unless the turn ended with
   ``terminationReason == "ERROR"``; then it runs ``cswap agy arm``, which
   records the stop under ``<backup_root>/antigravity/resume/<id>.json`` and
   starts one detached waiter for the conversation.

2. **Wait.** The waiter decides whether a quota caused the stop with one
   ``agy usage`` call (shared through a 60-second cache, so waiters that wake
   at the same reset make one call between them): the model's group has a
   spent bucket, or the error text names a quota. Anything else (a safety
   block, a tool or network error) is left alone. It then sleeps until the
   spent buckets' reset, reading only local files meanwhile, and confirms
   with one more ``agy usage`` call before it delivers.

3. **Deliver.** ``agy agentapi send-message`` through the hub that ran the
   conversation's hook, or one whose workspace contains the conversation's
   (never another window's: that would take the conversation over). Delivery
   counts once the message is in the transcript.

It gives up when the user carried on in the conversation, after
``resume.maxConsecutive`` continues in a row that ran into the quota again
without a single completed model response, or once ``resume.maxWaitHours``
have passed since the stop. The ``resume`` settings are shared with the
Claude Code version and re-read on every round, so ``cswap resume off``
pauses both, waiters included. A waiter that died (sign-out, reboot) is
restarted by the next ERROR stop or ``cswap agy status``.

A real quota stop (``agy`` 1.5.30, 2026-12-15) ended with
``terminationReason: ERROR`` and the error "transport error
(ResourceExhausted, HTTP 429): Individual quota reached ... Resets in
48m6s", while ``agy usage`` read that group's 5-hour bucket spent.
:data:`QUOTA_TEXT` matches such text for when no bucket reads spent.
"""

from __future__ import annotations

import json
import logging
import random
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from pathlib import Path

from claude_swap import antigravity as agy
from claude_swap.exceptions import LockError
from claude_swap.locking import FileLock
from claude_swap.notifications import notify
from claude_swap.resume import windows_spawn_flags
from claude_swap.settings import ResumeSettings, atomic_write_json, load_resume_settings

logger = logging.getLogger("claude-swap")

STATE_DIRNAME = "antigravity"
PLUGIN_NAME = "claude-swap"
HOOK_TIMEOUT_S = 20
ARM_TIMEOUT_S = 15
SETTLE_S = 5.0  # after the stop, before the first look: the transcript is still being written
SLICE_S = 5.0  # local checks while sleeping toward a reset
JITTER_S = 30.0
QUOTA_TEXT_BACKOFF_S = 120.0  # error names a quota but no bucket reads spent: try again after this
RECHECK_MIN_S = 5 * 60.0  # still spent after its reset: next look, doubling
RECHECK_MAX_S = 30 * 60.0
NO_WINDOW_POLL_S = 60.0
PAUSED_POLL_S = 120.0
CONFIRM_TIMEOUT_S = 90.0
WAITER_LOCK_WAIT_S = 2.0
CONFIRM_POLL_S = 3.0
MAX_WAIT_S = 8 * 24 * 3600.0  # resume.maxWaitHours = 0: a weekly bucket plus margin
RECORD_RETENTION_S = 7 * 24 * 3600.0

WAITING = "waiting"
RESUMED = "resumed"
NOT_A_LIMIT = "not-a-limit"
MOVED_ON = "moved-on"
GAVE_UP = "gave-up"
TIMED_OUT = "timed-out"
CANCELLED = "cancelled"
UNDELIVERED = "undelivered"
UNSUPPORTED = "unsupported"

MARKER = "[claude-swap auto-continue]"
MESSAGE = (
    MARKER + " The model quota that stopped this conversation is back ({why}). "
    "Continue the task you were working on, but first re-check the current state "
    "of the files you were changing: time has passed, and they may have been "
    "edited since. If the task is already finished, or no longer makes sense given "
    "what you find, say so in one line and stop without making further changes. "
    "If you were waiting for an answer from the user, ask again briefly instead of "
    "guessing."
)
QUOTA_TEXT = re.compile(
    r"quota|resource[ _-]?exhausted|rate[ _-]?limit|usage limit|limit (?:reached|exceeded)"
    r"|exhausted|\b429\b",
    re.IGNORECASE,
)
_CONVERSATION_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,63}$")


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgyRecord:
    """Everything known about one conversation's latest quota stop."""

    conversation_id: str
    app_dir: str
    transcript_path: str
    armed_at: float
    stop_step: int = -1  # last transcript step at the stop; later work means "moved on"
    model: str | None = None
    group: str | None = None
    error: str = ""
    workspaces: tuple[str, ...] = ()
    hub_pid: int | None = None
    resets_at: float | None = None
    state: str = WAITING
    detail: str = ""
    consecutive: int = 0
    delivered_step: int | None = None
    last_resume_at: float | None = None
    updated_at: float = 0.0

    def to_json(self) -> dict:
        data = {_camel(f.name): getattr(self, f.name) for f in fields(self)}
        data["workspaces"] = list(self.workspaces)
        return data

    @classmethod
    def from_json(cls, data: dict) -> AgyRecord | None:
        kwargs = {f.name: data[_camel(f.name)] for f in fields(cls) if _camel(f.name) in data}
        kwargs["workspaces"] = tuple(str(w) for w in kwargs.get("workspaces") or ())
        try:
            return cls(**kwargs)
        except TypeError:
            return None


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def valid_conversation_id(value: object) -> bool:
    return isinstance(value, str) and bool(_CONVERSATION_ID.match(value))


def state_dir(backup_root: Path) -> Path:
    return backup_root / STATE_DIRNAME


def records_dir(backup_root: Path) -> Path:
    return state_dir(backup_root) / "resume"


def _record_path(backup_root: Path, conversation_id: str) -> Path:
    return records_dir(backup_root) / f"{conversation_id}.json"


def force_flag(backup_root: Path, conversation_id: str) -> Path:
    return records_dir(backup_root) / f"{conversation_id}.force"


def load_record(backup_root: Path, conversation_id: str) -> AgyRecord | None:
    try:
        data = json.loads(_record_path(backup_root, conversation_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return AgyRecord.from_json(data) if isinstance(data, dict) else None


def list_records(backup_root: Path) -> list[AgyRecord]:
    try:
        paths = sorted(records_dir(backup_root).glob("*.json"))
    except OSError:
        return []
    return [r for r in (load_record(backup_root, p.stem) for p in paths) if r is not None]


def mutate_record(
    backup_root: Path,
    conversation_id: str,
    mutator: Callable[[AgyRecord | None], AgyRecord | None],
) -> AgyRecord | None:
    """Read-modify-write one record under the records lock."""
    records_dir(backup_root).mkdir(parents=True, exist_ok=True)
    with FileLock(records_dir(backup_root) / ".records.lock"):
        updated = mutator(load_record(backup_root, conversation_id))
        if updated is not None:
            atomic_write_json(_record_path(backup_root, conversation_id), updated.to_json())
        return updated


def _waiter_lock(backup_root: Path, conversation_id: str) -> FileLock:
    return FileLock(records_dir(backup_root) / f"{conversation_id}.waiter.lock")


def waiter_alive(backup_root: Path, conversation_id: str) -> bool:
    lock = _waiter_lock(backup_root, conversation_id)
    if lock.acquire(timeout=0):
        lock.release()
        return False
    return True


def prune_records(backup_root: Path, now: float) -> None:
    for record in list_records(backup_root):
        if record.state == WAITING or now - (record.updated_at or 0) < RECORD_RETENTION_S:
            continue
        for suffix in (".json", ".force", ".waiter.lock"):
            try:
                (records_dir(backup_root) / f"{record.conversation_id}{suffix}").unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Arm (the Stop hook)
# ---------------------------------------------------------------------------


def light_transcript(path: str | None, conversation_id: str, app_dir: str) -> str:
    """``transcript.jsonl`` (long fields truncated: cheaper to tail) next to
    the ``transcript_full.jsonl`` the hook names, or the default location."""
    if path:
        sibling = Path(path).with_name("transcript.jsonl")
        return str(sibling if sibling.exists() else Path(path))
    return str(agy.transcript_path(conversation_id, app_dir))


def made_progress(steps: list[agy.Step], after: int | None) -> bool:
    """A completed model response after step ``after``: real work happened."""
    if after is None:
        return True
    return any(
        s.type == "PLANNER_RESPONSE" and s.status == "DONE" and s.index > after for s in steps
    )


def arm(
    backup_root: Path,
    payload: dict,
    *,
    now: float | None = None,
    ancestors: list[int] | None = None,
    settings: ResumeSettings | None = None,
    spawn: Callable[[str], None] | None = None,
) -> str:
    """Record an ERROR stop and start its waiter. Returns an outcome word."""
    now = time.time() if now is None else now
    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not valid_conversation_id(conversation_id):
        return "invalid"
    if payload.get("terminationReason") != "ERROR":
        return "not-an-error"
    settings = settings or load_resume_settings(backup_root)
    model = str(payload.get("modelName") or "") or None
    error = str(payload.get("error") or "")[:600]
    logger.info(
        "antigravity: conversation %s stopped on ERROR (model %s): %s",
        conversation_id[:8],
        model,
        error[:300] or "(no error text)",
    )
    app_dir = agy.app_dir_of(payload.get("transcriptPath"))
    transcript = light_transcript(payload.get("transcriptPath"), conversation_id, app_dir)
    steps = agy.tail_steps(transcript)
    # The hub that ran this hook is an ancestor, so it runs: no need to probe ports.
    hubs = agy.read_hubs(app_dir)
    hub_pid = agy.hosting_hub_pid(hubs, agy.ancestor_pids() if ancestors is None else ancestors)
    workspaces = tuple(str(w) for w in payload.get("workspacePaths") or () if w)
    supported = (agy.gemini_home() / app_dir / "daemon").is_dir()

    def mutator(prev: AgyRecord | None) -> AgyRecord:
        consecutive = 0
        if prev is not None and _continued(prev):
            consecutive = 0 if made_progress(steps, prev.delivered_step) else prev.consecutive + 1
        elif prev is not None and prev.state == WAITING:
            consecutive = prev.consecutive
        record = AgyRecord(
            conversation_id=conversation_id,
            app_dir=app_dir,
            transcript_path=transcript,
            armed_at=now,
            stop_step=agy.last_index(steps),
            model=model,
            error=error,
            workspaces=workspaces or (prev.workspaces if prev else ()),
            hub_pid=hub_pid if hub_pid is not None else (prev.hub_pid if prev else None),
            consecutive=consecutive,
            updated_at=now,
        )
        if not supported:
            return replace(
                record, state=UNSUPPORTED, detail=f"no Antigravity windows under {app_dir}"
            )
        if consecutive >= settings.max_consecutive:
            return replace(
                record,
                state=GAVE_UP,
                detail=f"{consecutive} continues in a row ran straight into the limit again",
            )
        if not settings.enabled:
            return replace(record, detail="auto-continue is off (cswap resume on)")
        return record

    record = mutate_record(backup_root, conversation_id, mutator)
    if record is None:  # the mutator always returns one; keeps the type checker honest
        return "invalid"
    reconcile_orphans(backup_root, now, spawn=spawn, skip=conversation_id)
    prune_records(backup_root, now)
    if record.state == GAVE_UP and settings.notify:
        notify(
            "Antigravity auto-continue stopped",
            f"{_label(record)}: {record.detail}.",
            urgency="critical",
        )
    if record.state != WAITING:
        return record.state
    if waiter_alive(backup_root, conversation_id):
        return "updated"
    # Spawned while paused too: the waiter holds until `cswap resume on`.
    (spawn or spawn_waiter)(conversation_id)
    return "armed" if settings.enabled else "paused"


def _continued(record: AgyRecord) -> bool:
    """A continue went out for this stop: confirmed (``resumed``), or sent
    and still being confirmed, when the conversation can already have run
    into the quota again and stopped."""
    return record.state == RESUMED or (
        record.state == WAITING and record.last_resume_at is not None
    )


def _cap_s(settings: ResumeSettings) -> float:
    return settings.max_wait_hours * 3600.0 or MAX_WAIT_S


def reconcile_orphans(
    backup_root: Path,
    now: float,
    *,
    spawn: Callable[[str], None] | None = None,
    skip: str | None = None,
) -> None:
    """Finish or restart ``waiting`` records whose waiter died.

    Waiters live in the user's session, so a sign-out or reboot ends them
    mid-wait and their records would stay ``waiting`` for good. A
    conversation that carried on is finished ``moved-on``; any other gets a
    new waiter, which resumes from the record (stop, reset, readiness). A
    live waiter keeps its record. A waiter that is still starting may get a
    twin; the twin finds the waiter lock held and exits.
    """
    for record in list_records(backup_root):
        if record.state != WAITING or record.conversation_id == skip:
            continue
        if waiter_alive(backup_root, record.conversation_id):
            continue
        if made_progress_since_stop(record):

            def finish(
                prev: AgyRecord | None, armed_at: float = record.armed_at
            ) -> AgyRecord | None:
                if prev is None or prev.state != WAITING or prev.armed_at != armed_at:
                    return None
                detail = "the conversation carried on without us"
                return replace(prev, state=MOVED_ON, detail=detail, updated_at=now)

            if mutate_record(backup_root, record.conversation_id, finish) is not None:
                logger.info(
                    "antigravity: %s -> moved-on (its waiter had stopped)",
                    record.conversation_id[:8],
                )
            continue
        logger.info("antigravity: restarting the stopped waiter of %s", record.conversation_id[:8])
        (spawn or spawn_waiter)(record.conversation_id)


def spawn_waiter(conversation_id: str) -> None:
    """``cswap agy wait <id>`` in the background, outliving the hook (same
    process rules as :func:`claude_swap.resume.spawn_waiter`)."""
    cmd = [sys.executable, "-m", "claude_swap", "agy", "wait", conversation_id]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform != "win32":
        subprocess.Popen(cmd, start_new_session=True, **kwargs)
        return
    try:
        subprocess.Popen(cmd, creationflags=windows_spawn_flags(), **kwargs)
    except OSError:  # the hook's job object refuses breakaway
        subprocess.Popen(cmd, creationflags=windows_spawn_flags(breakaway=False), **kwargs)


def _label(record: AgyRecord) -> str:
    where = Path(record.workspaces[0]).name if record.workspaces else "conversation"
    return f"{where} ({record.conversation_id[:8]})"


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    kind: str  # "ready" | "wait" | "not-a-limit"
    until: float | None = None
    detail: str = ""
    group: str | None = None


def _fmt(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%a %H:%M") if ts else "unknown"


def evaluate(record: AgyRecord, buckets: list[agy.Bucket], now: float) -> Verdict:
    """Whether the conversation can carry on, given fresh quota buckets."""
    groups = sorted({b.group for b in buckets})
    group = record.group or agy.group_for_model(record.model, groups)
    relevant = [b for b in buckets if group is None or b.group == group]
    spent = [b for b in relevant if b.exhausted]
    if spent:
        resets = [b.reset_at for b in spent if b.reset_at]
        until = max(resets) if resets else None
        names = ", ".join(f"{b.group} {b.window}" for b in spent)
        return Verdict("wait", until, f"{names} spent, resets {_fmt(until)}", group)
    if record.resets_at is None and not QUOTA_TEXT.search(record.error):
        return Verdict(
            "not-a-limit", None, "no quota bucket is spent and the error names none", group
        )
    if record.resets_at is None:
        return Verdict(
            "wait",
            now + QUOTA_TEXT_BACKOFF_S,
            "the error names a quota but no bucket reads spent; trying again shortly",
            group,
        )
    return Verdict("ready", None, f"{group or 'model'} quota available", group)


# ---------------------------------------------------------------------------
# The waiter
# ---------------------------------------------------------------------------


class AgyWaiter:
    """One conversation's waiter (``cswap agy wait <id>``)."""

    def __init__(
        self,
        backup_root: Path,
        conversation_id: str,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        usage_fn: Callable[[], list[agy.Bucket]] | None = None,
        choose_hub_fn: Callable[[AgyRecord], agy.Hub | None] | None = None,
        send_fn: Callable[[agy.Hub, str, str], None] = agy.send_message,
        notify_fn: Callable[..., None] = notify,
        settings: ResumeSettings | None = None,
    ) -> None:
        self.root = backup_root
        self.conversation_id = conversation_id
        self.clock = clock
        self.sleep = sleep
        self.usage_fn = usage_fn or (lambda: agy.usage(state_dir(backup_root)))
        self.choose_hub_fn = choose_hub_fn or (
            lambda r: agy.choose_hub(r.app_dir, r.hub_pid, list(r.workspaces))
        )
        self.send_fn = send_fn
        self.notify_fn = notify_fn
        self._fixed_settings = settings  # tests pin them; otherwise re-read every round
        self.settings = settings or load_resume_settings(backup_root)
        self.recheck_s = RECHECK_MIN_S

    def run(self) -> str:
        lock = _waiter_lock(self.root, self.conversation_id)
        records_dir(self.root).mkdir(parents=True, exist_ok=True)
        # A short wait, not 0: a status probe can hold the lock for an instant.
        if not lock.acquire(timeout=WAITER_LOCK_WAIT_S):
            return "already-waiting"
        try:
            return self._loop()
        finally:
            lock.release()

    def _loop(self) -> str:
        self.sleep(SETTLE_S)
        ready_for: float | None = None  # armed_at of the stop found ready: no more quota checks
        while True:
            self.settings = self._fixed_settings or load_resume_settings(self.root)
            record = load_record(self.root, self.conversation_id)
            if record is None or record.state != WAITING:
                return record.state if record else "no-record"
            outcome = self._advance(record, ready=ready_for == record.armed_at)
            if outcome == "ready":
                ready_for = record.armed_at
            elif outcome == "paused":
                ready_for = None  # check the quota again once it's back on
            elif outcome in ("slept", "retry"):
                pass
            elif self._superseded(record):
                # The conversation stopped again while this stop was being
                # finished (typically: the continue ran into the quota at
                # once). That newer stop is this waiter's now.
                self.recheck_s = RECHECK_MIN_S
            else:
                return outcome

    def _advance(self, record: AgyRecord, ready: bool) -> str:
        """One step for the current stop: ``ready``, ``paused``, ``slept`` or
        ``retry`` (go round again), or a final state."""
        if force_flag(self.root, record.conversation_id).exists():
            return self._deliver(record, forced=True)
        if made_progress_since_stop(record):
            return self._finish(record, MOVED_ON, "the conversation carried on without us")
        if self.clock() - record.armed_at > _cap_s(self.settings):
            detail = f"still waiting resume.maxWaitHours after the stop ({record.detail or '-'})"
            return self._finish(
                record, TIMED_OUT, detail, notify_title="Antigravity auto-continue held"
            )
        if not self.settings.enabled:
            self._note(record, detail="auto-continue is off (cswap resume on)")
            self._sleep_watching(PAUSED_POLL_S, record)
            return "paused"
        if not ready:
            return self._wait_step(record)
        return self._deliver(record, forced=False)

    def _superseded(self, record: AgyRecord) -> bool:
        current = load_record(self.root, record.conversation_id)
        return (
            current is not None and current.state == WAITING and current.armed_at != record.armed_at
        )

    def _wait_step(self, record: AgyRecord) -> str:
        """One round of waiting. ``ready``, ``slept`` (loop again) or a final state."""
        now = self.clock()
        if record.resets_at is not None and now < record.resets_at + self.settings.slack_seconds:
            self._sleep_watching(record.resets_at + self.settings.slack_seconds - now, record)
            return "slept"
        try:
            verdict = evaluate(record, self.usage_fn(), now)
        except (agy.AgyError, LockError, OSError) as exc:
            self._note(record, detail=f"quota unreadable: {exc}")
            self._sleep_watching(RECHECK_MIN_S, record)
            return "slept"
        if verdict.kind == "not-a-limit":
            return self._finish(record, NOT_A_LIMIT, verdict.detail)
        if verdict.kind == "ready":
            return "ready"
        return self._schedule(record, verdict, now)

    def _schedule(self, record: AgyRecord, verdict: Verdict, now: float) -> str:
        until = verdict.until
        if until is None or until <= now:
            until = now + self.recheck_s
            self.recheck_s = min(self.recheck_s * 2, RECHECK_MAX_S)
        if until - record.armed_at > _cap_s(self.settings):
            detail = f"{verdict.detail}; later than resume.maxWaitHours after the stop"
            return self._finish(
                record, TIMED_OUT, detail, notify_title="Antigravity auto-continue held"
            )
        until += random.uniform(0, JITTER_S)
        self._note(record, resets_at=until, group=verdict.group, detail=verdict.detail)
        return "slept"

    def _deliver(self, record: AgyRecord, forced: bool) -> str:
        if record.last_resume_at is not None and not forced:
            # A waiter sent it, then stopped before recording the outcome.
            after = record.stop_step if record.delivered_step is None else record.delivered_step
            step = self._find_marker(record, after)
            if step is not None:
                return self._resumed(record, step, "sent before its waiter stopped")
        hub = self.choose_hub_fn(record)
        if hub is None:
            if self.clock() - record.armed_at > _cap_s(self.settings):
                return self._finish(record, TIMED_OUT, "no Antigravity window for it was open")
            self._note(
                record,
                detail="waiting for an Antigravity window with this conversation's workspace",
            )
            self._sleep_watching(NO_WINDOW_POLL_S, record)
            return "retry"
        before = agy.last_index(agy.tail_steps(record.transcript_path))
        why = "cswap agy now" if forced else (record.group or "quota") + " refilled"
        # Recorded before sending: a stop that lands from here on, even before
        # send-message returns, is a continue that ran into the quota again
        # (see _continued). A failed send ends `undelivered`, which doesn't count.
        self._note(record, last_resume_at=self.clock(), delivered_step=before)
        try:
            self.send_fn(hub, record.conversation_id, MESSAGE.format(why=why))
        except agy.AgyError as exc:
            return self._finish(record, UNDELIVERED, f"send failed: {exc}")
        finally:
            try:
                force_flag(self.root, record.conversation_id).unlink()
            except OSError:
                pass
        step = self._confirm(record, before)
        if step is None:
            return self._finish(
                record, UNDELIVERED, "sent, but it never showed up in the conversation"
            )
        return self._resumed(record, step, why)

    def _resumed(self, record: AgyRecord, step: int, why: str) -> str:
        self._note(
            record, state=RESUMED, delivered_step=step, last_resume_at=self.clock(), detail=why
        )
        if self.settings.notify:
            self.notify_fn("Antigravity conversation continued", f"{_label(record)}\n{why}")
        logger.info("antigravity: continued %s (%s)", record.conversation_id[:8], why)
        return RESUMED

    def _confirm(self, record: AgyRecord, before: int) -> int | None:
        deadline = self.clock() + CONFIRM_TIMEOUT_S
        while self.clock() < deadline:
            step = self._find_marker(record, before)
            if step is not None:
                return step
            self.sleep(CONFIRM_POLL_S)
        return None

    def _find_marker(self, record: AgyRecord, after: int) -> int | None:
        """The step index of our message after step ``after``, if it's there."""
        full = Path(record.transcript_path).with_name("transcript_full.jsonl")
        for path in (record.transcript_path, full):
            for step in agy.tail_steps(path):
                if step.index > after and step.type == "SYSTEM_MESSAGE" and MARKER in step.content:
                    return step.index
        return None

    def _sleep_watching(self, seconds: float, record: AgyRecord) -> None:
        """Sleep in slices; wake early for ``cswap agy now``, a cancel, or
        the user carrying on."""
        end = self.clock() + max(0.0, seconds)
        while self.clock() < end:
            self.sleep(min(SLICE_S, max(0.0, end - self.clock())))
            if force_flag(self.root, record.conversation_id).exists():
                return
            current = load_record(self.root, record.conversation_id)
            if current is None or current.state != WAITING or current.armed_at != record.armed_at:
                return
            if made_progress_since_stop(current):
                return

    def _note(self, record: AgyRecord, **changes) -> None:
        def mutator(prev: AgyRecord | None) -> AgyRecord | None:
            if prev is None or prev.armed_at != record.armed_at:
                return None
            return replace(prev, updated_at=self.clock(), **changes)

        mutate_record(self.root, record.conversation_id, mutator)

    def _finish(
        self, record: AgyRecord, state: str, detail: str, notify_title: str | None = None
    ) -> str:
        self._note(record, state=state, detail=detail)
        logger.info("antigravity: %s -> %s (%s)", record.conversation_id[:8], state, detail)
        title = notify_title or (
            "Antigravity auto-continue failed" if state == UNDELIVERED else None
        )
        if title and self.settings.notify:
            self.notify_fn(title, f"{_label(record)}: {detail}.", urgency="critical")
        return state


def made_progress_since_stop(record: AgyRecord) -> bool:
    """The user typed something, or a model response completed, after the stop."""
    for step in agy.tail_steps(record.transcript_path):
        if step.index <= record.stop_step:
            continue
        if step.type == "USER_INPUT" or (step.type == "PLANNER_RESPONSE" and step.status == "DONE"):
            return True
    return False


# ---------------------------------------------------------------------------
# The Antigravity plugin
# ---------------------------------------------------------------------------

STOP_SCRIPT = '''"""claude-swap's Antigravity Stop hook. Written by `cswap agy install`, which
rewrites it; `cswap agy uninstall` removes this plugin.

Antigravity runs this after every turn and waits for it, so a normal stop costs
only Python's start-up: anything but an ERROR stop returns at once. An ERROR
stop goes to `cswap agy arm`, which checks whether a model quota caused it and,
if so, starts a background waiter that continues the conversation once the
quota is back. Always prints {} ("no change" to Antigravity).
"""
import json
import subprocess
import sys


def main():
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get("terminationReason") == "ERROR":
        try:
            subprocess.run(
                [sys.executable, "-m", "claude_swap", "agy", "arm"],
                input=raw,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=%(arm_timeout)d,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    sys.stdout.write("{}")
    sys.stdout.flush()


main()
'''


def plugin_dir() -> Path:
    return agy.gemini_home() / "config" / "plugins" / PLUGIN_NAME


def _config_path() -> Path:
    return agy.gemini_home() / "config" / "config.json"


def hook_command(python: str | None = None) -> str:
    """Double quotes parse the same under ``cmd /c`` (Windows) and ``sh -c``."""
    return f'"{python or sys.executable}" hooks/stop.py'


def plugin_files(python: str | None = None) -> dict[str, str]:
    manifest = {
        "name": PLUGIN_NAME,
        "displayName": "claude-swap",
        "version": "1.0.0",
        "description": (
            "Auto-continue: when a model quota stops a conversation, claude-swap continues "
            "it once the quota is back. Installed by `cswap agy install`."
        ),
    }
    hooks = {
        PLUGIN_NAME: {
            "Stop": [
                {"type": "command", "command": hook_command(python), "timeout": HOOK_TIMEOUT_S}
            ]
        }
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2) + "\n",
        "hooks.json": json.dumps(hooks, indent=2) + "\n",
        "hooks/stop.py": STOP_SCRIPT % {"arm_timeout": ARM_TIMEOUT_S},
    }


def _snapshot_config(backup_root: Path) -> Path | None:
    source = _config_path()
    if not source.exists():
        return None
    snaps = state_dir(backup_root) / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    dest = snaps / f"config.{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json"
    shutil.copy2(source, dest)
    return dest


def _read_config() -> dict:
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8-sig") or "{}")
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("config.json is not a JSON object")
    return data


def _write_config(data: dict) -> None:
    tmp = _config_path().with_suffix(".json.cswap-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(_config_path())


def plugin_state() -> dict:
    """``installed`` (files present), ``enabled`` (config.json switch, None if absent)."""
    try:
        entry = (_read_config().get("plugins") or {}).get(PLUGIN_NAME)
    except (OSError, ValueError):
        entry = None
    enabled = bool(entry.get("enabled")) if isinstance(entry, dict) else None
    return {
        "installed": (plugin_dir() / "hooks.json").exists(),
        "enabled": enabled,
        "dir": str(plugin_dir()),
    }


def install_plugin(backup_root: Path, python: str | None = None) -> list[str]:
    """Write the plugin (whole, every time) and switch it on in config.json,
    unless the user switched it off there. Written in place, like Antigravity's
    own installs of global customizations: ``agy plugin install`` fails on
    Windows while a window is open (its folder rename is refused)."""
    if not agy.is_installed():
        raise FileNotFoundError(f"Antigravity is not installed (no {agy.gemini_home() / 'config'})")
    notes = []
    for rel, content in plugin_files(python).items():
        path = plugin_dir() / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            path.write_text(content, encoding="utf-8")
            notes.append(f"wrote {path}")
    config = _read_config()
    found = config.get("plugins")
    plugins: dict = found if isinstance(found, dict) else {}
    if PLUGIN_NAME not in plugins:
        snap = _snapshot_config(backup_root)
        config["plugins"] = {**plugins, PLUGIN_NAME: {"enabled": True}}
        _write_config(config)
        notes.append(f"enabled in {_config_path()}" + (f" (snapshot {snap})" if snap else ""))
    elif not (plugins.get(PLUGIN_NAME) or {}).get("enabled"):
        notes.append("left disabled: it is switched off in Antigravity's plugin settings")
    return notes


def uninstall_plugin(backup_root: Path) -> list[str]:
    notes = []
    config = _read_config()
    plugins = config.get("plugins")
    if isinstance(plugins, dict) and PLUGIN_NAME in plugins:
        snap = _snapshot_config(backup_root)
        config["plugins"] = {k: v for k, v in plugins.items() if k != PLUGIN_NAME}
        _write_config(config)
        notes.append(f"removed from {_config_path()}" + (f" (snapshot {snap})" if snap else ""))
    if plugin_dir().exists():
        shutil.rmtree(plugin_dir())
        notes.append(f"deleted {plugin_dir()}")
    return notes
