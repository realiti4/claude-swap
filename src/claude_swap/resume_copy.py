"""Carry a Claude Code session on, in a copy, when its own account can't.

Claude Code 2.1.353 ties a session to the account it started on: the
transcript's ``session-owner`` record. Once cswap switches the shared login,
every message to that session -- typed by hand, or cswap's own auto-continue --
is refused before anything is sent (``stored_login_refused`` /
``session_owner_profile``; VS Code shows "This session can't continue on your
current sign-in ... Continue in a copy"). ``--allow-account-switch`` gets past
that only in print mode, never in the VS Code tab (measured 2026-12-20).

Claude Code's own remedy is a copy: ``claude -p --resume <id> --fork-session``
starts a new session with the same history, owned by the account signed in
now, which later opens and continues in VS Code with no flag. This module does
that by itself, in the background:

* **After a usage-limit stop** (the auto-continue waiter): the continue was
  refused because the account the session started on is the one out of quota,
  so the copy goes on with the task on the account cswap switched to.
* **After a typed message is refused** (the ``UserPromptSubmit`` hook notes the
  prompt, a watcher waits for Claude Code's answer): the copy is sent the very
  message that could not be sent, unchanged. Messages typed into the original
  afterwards go to the same copy, once its run has finished.

Never across a team or enterprise organization, and never with an account
whose plan is unknown: a copy sends the conversation with the active sign-in,
whose organization's admins may be able to read it. Both accounts must be
personal (Pro or Max) accounts, the active one managed by cswap and enabled.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol

from claude_swap import subscription
from claude_swap import transcript as tx
from claude_swap.locking import FileLock
from claude_swap.process_detection import is_pid_alive
from claude_swap.resume import (
    COPIED,
    MARKER,
    RECORD_RETENTION_S,
    ResumeRecord,
    find_session,
    is_default_profile,
    mutate_record,
    read_identity,
    resume_dir,
    spawn_background,
    window_pct,
    windows_spawn_flags,
)
from claude_swap.settings import atomic_write_json, load_resume_settings

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher

COPIES_DIRNAME = "copies"
LEDGER_FILENAME = "copies.json"
PERSONAL_ORG_TYPES = frozenset({"claude_pro", "claude_max"})
NAME_SUFFIX = " (continued)"
# How long the copy gets to answer its first message before the launch counts
# as started anyway (a long first step), and how often to look.
CONFIRM_START_S = 180.0
POLL_S = 2.0
SKEW_S = 5.0
# How long a typed message gets to be answered (or refused) at all.
PROMPT_WATCH_S = 120.0
# A message typed into the original while its copy is still running waits for
# that run to finish, up to this long.
BUSY_WAIT_MAX_S = 2 * 3600.0
# ...and counts as still running while its transcript changed this recently.
RUN_IDLE_MAX_S = 30 * 60.0
MAX_MESSAGE_CHARS = 50_000
# The prompt's own record is looked for this far before the hook noted it,
# and waited for this long.
PROMPT_LOOKBACK_S = 120.0
PROMPT_RECORD_WAIT_S = 30.0
MAX_CHAIN = 20
# A typed message that can't go on yet (a copy being made, no usable account)
# is retried this often, for this long, before the user is told.
COPY_RETRY_S = 15.0
COPY_RETRY_MAX_S = 30 * 60.0
PERMISSION_MODES = frozenset(
    {"acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "manual", "plan"}
)
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{1,80}$")
_VERSION = re.compile(r"anthropic\.claude-code-(\d+(?:\.\d+)*)")
# Variables that tie a process to one running Claude Code session (its inbox,
# its parent, the host extension). A copy is its own session: with them it
# would record the session that spawned it as its parent.
_SESSION_ENV_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_")
_SESSION_ENV_NAMES = frozenset({"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CONFIG_DIR"})
# User configuration that happens to share the prefix, kept for the copy.
_USER_ENV_NAMES = frozenset(
    {
        "CLAUDE_CODE_GIT_BASH_PATH",
        "CLAUDE_CODE_SHELL",
        "CLAUDE_CODE_SHELL_PREFIX",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_AUTOUPDATER",
    }
)
_IDE_DIRS = (".vscode", ".vscode-insiders", ".cursor", ".windsurf", ".vscode-oss")

COPY_CONTINUE_MESSAGE = (
    MARKER + " A usage limit stopped this session, and the account it belongs to "
    "({owner}) can't continue it, so claude-swap carried it on in this copy as {live}. "
    "Continue the task you were working on, but first re-check the current state "
    "of the files you were changing: time has passed, and they may have been "
    "edited since. If the task is already finished, or no longer makes sense given "
    "what you find, say so in one line and stop without making further changes. "
    "If you were waiting for an answer from the user, ask again briefly instead of "
    "guessing."
)
COPY_MESSAGES_HEADER = (
    MARKER + " {what} in the original session could not be sent: that session "
    "belongs to {owner}, and Claude Code won't send its messages from the account "
    "signed in now ({live}). claude-swap carried it on here, in a copy, and here "
    "{verb}, unchanged:"
)

_logger = logging.getLogger("claude-swap")


# ---------------------------------------------------------------------------
# Who may be copied where
# ---------------------------------------------------------------------------


class Accounts(Protocol):
    def plan_type(self, org_uuid: str) -> str | None: ...
    def email_for(self, org_uuid: str) -> str | None: ...
    def slot_for(self, identity: tuple[str, str]) -> str | None: ...
    def is_disabled(self, slot: str) -> bool: ...
    def usage_pct(self, slot: str, now: float) -> float | None: ...


class SwitcherAccounts:
    """:class:`Accounts` from cswap's own files: the plan cache for plan
    types (it covers removed accounts too), the roster for everything else."""

    def __init__(self, backup_root: Path, switcher: ClaudeAccountSwitcher | None = None):
        self.backup_root = backup_root
        self._switcher = switcher
        self._plans: dict[str, list[tuple[str, str | None]]] | None = None

    def _by_org(self) -> dict[str, list[tuple[str, str | None]]]:
        if self._plans is None:
            store = subscription.PlanStore(
                self.backup_root / "cache" / subscription.PLAN_FILENAME
            ).load()
            plans: dict[str, list[tuple[str, str | None]]] = {}
            for key, record in store.items():
                email, _, org = key.partition("\n")
                plan = record.get("plan") if isinstance(record, dict) else None
                kind = plan.get("organizationType") if isinstance(plan, dict) else None
                plans.setdefault(org, []).append((email, kind if isinstance(kind, str) else None))
            self._plans = plans
        return self._plans

    def plan_type(self, org_uuid: str) -> str | None:
        kinds = {kind for _email, kind in self._by_org().get(org_uuid, [])}
        # One org seen with several types (or none) is not provably personal.
        return next(iter(kinds)) if len(kinds) == 1 else None

    def email_for(self, org_uuid: str) -> str | None:
        entries = self._by_org().get(org_uuid, [])
        return entries[0][0] if entries else None

    def _roster(self) -> ClaudeAccountSwitcher:
        if self._switcher is None:
            from claude_swap.switcher import ClaudeAccountSwitcher

            self._switcher = ClaudeAccountSwitcher()
        return self._switcher

    def slot_for(self, identity: tuple[str, str]) -> str | None:
        return self._roster().account_number_for_identity(*identity)

    def is_disabled(self, slot: str) -> bool:
        return self._roster().is_account_disabled(slot)

    def usage_pct(self, slot: str, now: float) -> float | None:
        entry = self._roster().cached_usage_entry(slot)
        return window_pct(entry.last_good, None, now) if entry is not None else None


@dataclass(frozen=True)
class Blocker:
    reason: str
    transient: bool  # worth trying again later (quota, a running copy)


def copy_blocker(
    accounts: Accounts,
    owner_org: str,
    live: tuple[str, str] | None,
    now: float,
    *,
    crosses_accounts: bool = True,
) -> Blocker | None:
    """Why the conversation can't go on with the live sign-in now, or ``None``."""
    if live is None:
        return Blocker("no account is signed in", True)
    if crosses_accounts:
        for who, org in (("the session's account", owner_org), ("the active account", live[1])):
            kind = accounts.plan_type(org)
            if kind not in PERSONAL_ORG_TYPES:
                what = f"a {kind.removeprefix('claude_')} plan" if kind else "an unknown plan"
                return Blocker(
                    f"{who} is on {what}; only personal Pro/Max accounts are copied", False
                )
    slot = accounts.slot_for(live)
    if crosses_accounts and slot is None:
        return Blocker("the active account isn't one of cswap's", False)
    if crosses_accounts and slot is not None and accounts.is_disabled(slot):
        return Blocker("the active account is disabled in cswap", True)
    pct = accounts.usage_pct(slot, now) if slot is not None else None
    if pct is not None and pct >= 100.0:
        return Blocker("the active account is out of quota too", True)
    return None


# ---------------------------------------------------------------------------
# Launching the copy
# ---------------------------------------------------------------------------


def child_env(env: Mapping[str, str]) -> dict[str, str]:
    """The environment for a copy: the caller's, minus what binds a process
    to the session that spawned it. ``CLAUDE_CONFIG_DIR`` goes too: only
    default-profile sessions are copied, and on macOS even an explicit
    ``~/.claude`` would change the keychain entry Claude Code reads."""
    return {
        key: value
        for key, value in env.items()
        if key in _USER_ENV_NAMES
        or (key not in _SESSION_ENV_NAMES and not key.startswith(_SESSION_ENV_PREFIXES))
    }


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def find_claude_binary(
    version: str | None, env: Mapping[str, str], home: Path | None = None
) -> str | None:
    """The Claude Code executable for a copy: the IDE-bundled build matching
    the session's own version first (VS Code sessions run one that is not on
    PATH), then ``claude`` on PATH, then the newest bundled build."""
    home = home or Path.home()
    names = ("claude.exe",) if sys.platform == "win32" else ("claude",)
    bundled: list[tuple[tuple[int, ...], Path]] = []
    for ide in _IDE_DIRS:
        try:
            extensions = list((home / ide / "extensions").glob("anthropic.claude-code-*"))
        except OSError:
            continue
        for ext in extensions:
            match = _VERSION.match(ext.name)
            for name in names:
                binary = ext / "resources" / "native-binary" / name
                if match and binary.is_file():
                    bundled.append((_version_key(match.group(1)), binary))
    if version and re.fullmatch(r"\d+(?:\.\d+)*", version):
        exact = [b for v, b in bundled if v == _version_key(version)]
        if exact:
            return str(exact[0])
    on_path = shutil.which("claude", path=env.get("PATH"))
    if on_path:
        return on_path
    local = home / ".local" / "bin" / names[0]
    if local.is_file():
        return str(local)
    return str(max(bundled)[1]) if bundled else None


@dataclass(frozen=True)
class CopyRequest:
    session_id: str  # the session to resume: forked, or continued in place
    fork: bool
    copy_id: str  # == session_id when not forking
    name: str | None  # display name for a new copy
    model: str | None
    permission_mode: str | None


def build_argv(binary: str, request: CopyRequest) -> list[str]:
    """``claude -p`` resuming the session: as a new copy (``--fork-session``
    with a chosen id, so its transcript is known before it exists) or in
    place. The message comes on stdin: no command-line length limit, no
    quoting of what the user typed."""
    argv = [binary, "-p", "--resume", request.session_id]
    if request.fork:
        argv += ["--fork-session", "--session-id", request.copy_id]
        if request.name:
            argv += ["--name", request.name]
    if request.model and _MODEL_ID.match(request.model):
        argv += ["--model", request.model]
    mode = request.permission_mode
    if mode in PERMISSION_MODES and mode != "default":
        argv += ["--permission-mode", mode]
        if mode == "bypassPermissions":
            argv.append("--allow-dangerously-skip-permissions")
    return argv


class Launched(Protocol):
    pid: int

    def poll(self) -> int | None: ...


Launcher = Callable[[list[str], str, dict[str, str], Path, Path], Launched]


def _open_prompt(path: Path) -> BinaryIO:
    """Open the prompt so it goes away by itself. The copy holds it open as
    stdin for as long as it runs, so on Windows it can't be deleted until
    then (WinError 32): open it delete-on-close, and it disappears when the
    copy exits, even if we don't outlive it. Elsewhere an open file stays
    readable after it's unlinked."""
    if sys.platform == "win32":
        flags = os.O_RDONLY | os.O_BINARY | os.O_TEMPORARY
        return os.fdopen(os.open(path, flags), "rb")
    handle = path.open("rb")
    path.unlink(missing_ok=True)
    return handle


def _discard(path: Path) -> None:
    """Remove a file the copy may still hold open; it then removes itself."""
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        _logger.debug("auto-continue: %s is still open; it goes when the copy exits", path.name)


def launch(argv: list[str], cwd: str, env: dict[str, str], stdin: Path, log: Path) -> Launched:
    """Start the copy detached: its own process group (out of the caller's
    job when allowed), never a window, output to ``log``. The prompt file
    is gone once the copy has read it and exited."""
    with _open_prompt(stdin) as fin, log.open("ab") as fout:
        kwargs: dict = {
            "cwd": cwd,
            "env": env,
            "stdin": fin,
            "stdout": fout,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if sys.platform != "win32":
            return subprocess.Popen(argv, start_new_session=True, **kwargs)
        try:
            return subprocess.Popen(argv, creationflags=windows_spawn_flags(), **kwargs)
        except OSError:  # the caller's job object doesn't allow breakaway
            return subprocess.Popen(
                argv, creationflags=windows_spawn_flags(breakaway=False), **kwargs
            )


# ---------------------------------------------------------------------------
# The ledger: which copy carries which session on
# ---------------------------------------------------------------------------


def copies_dir(backup_root: Path) -> Path:
    return resume_dir(backup_root) / COPIES_DIRNAME


def _ledger_path(backup_root: Path) -> Path:
    return resume_dir(backup_root) / LEDGER_FILENAME


def _ledger_lock(backup_root: Path) -> FileLock:
    return FileLock(resume_dir(backup_root) / ".copies.lock")


def load_ledger(backup_root: Path) -> dict:
    try:
        data = json.loads(_ledger_path(backup_root).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"copies": {}, "runs": {}}
    if not isinstance(data, dict):
        return {"copies": {}, "runs": {}}
    for key in ("copies", "runs"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _update_ledger(backup_root: Path, change: Callable[[dict], None]) -> None:
    resume_dir(backup_root).mkdir(parents=True, exist_ok=True)
    with _ledger_lock(backup_root):
        data = load_ledger(backup_root)
        change(data)
        atomic_write_json(_ledger_path(backup_root), data)


# A chain entry routes later messages typed into the original into its copy;
# a month after the copy was made, the original isn't being typed into.
CHAIN_RETENTION_S = 30 * 24 * 3600.0


def prune_copies(backup_root: Path, now: float) -> None:
    """Forget old copies: run logs and ``runs`` entries past the record
    retention, chain entries past ``CHAIN_RETENTION_S``. Lock files stay:
    removing one somebody holds would let two carriers in."""

    def stale(entry: object, keep: float) -> bool:
        at = entry.get("at") if isinstance(entry, dict) else None
        return not isinstance(at, (int, float)) or now - at > keep

    for log in copies_dir(backup_root).glob("*.log"):
        try:
            if now - log.stat().st_mtime > RECORD_RETENTION_S:
                log.unlink()
        except OSError as e:
            _logger.debug("auto-continue: couldn't prune %s: %s", log.name, e)

    def change(data: dict) -> None:
        for key, keep in (("runs", RECORD_RETENTION_S), ("copies", CHAIN_RETENTION_S)):
            for sid in [k for k, v in data[key].items() if stale(v, keep)]:
                del data[key][sid]

    ledger = load_ledger(backup_root)
    if any(stale(v, RECORD_RETENTION_S) for v in ledger["runs"].values()) or any(
        stale(v, CHAIN_RETENTION_S) for v in ledger["copies"].values()
    ):
        _update_ledger(backup_root, change)


def carry_lock(backup_root: Path, session_id: str) -> FileLock:
    """Held while a session is being carried on: one carrier at a time."""
    return FileLock(copies_dir(backup_root) / f"{session_id}.lock")


def watch_lock(backup_root: Path, session_id: str) -> FileLock:
    """Held by a session's prompt watcher for its whole run."""
    return FileLock(copies_dir(backup_root) / f"{session_id}.watch.lock")


# ---------------------------------------------------------------------------
# Carrying on
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CopyOutcome:
    ok: bool
    detail: str
    copy_id: str | None = None
    name: str | None = None
    transient: bool = False  # not done, but worth trying again later
    already: bool = False  # this point of the conversation was carried on before
    own_account: bool = False  # its own account is signed in again: no copy needed


@dataclass(frozen=True)
class _Target:
    session_id: str
    transcript: Path
    entry: dict | None  # the ledger entry that made it, when it is a copy


def base_name(name: str) -> str:
    while name.endswith(NAME_SUFFIX):
        name = name[: -len(NAME_SUFFIX)]
    return name.strip()


def _quote_messages(messages: Sequence[str]) -> str:
    parts, used = [], 0
    for text in messages:
        room = MAX_MESSAGE_CHARS - used
        if room <= 0:
            break
        clipped = text if len(text) <= room else text[:room] + "\n[...cut by claude-swap]"
        parts.append(clipped)
        used += len(clipped)
    return "\n\n---\n\n".join(parts)


class Carrier:
    """Make or continue the copy of one session. Dependencies injectable."""

    def __init__(
        self,
        backup_root: Path,
        *,
        config_home: Path,
        global_config: Path,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        launcher: Launcher = launch,
        accounts: Accounts | None = None,
        binary: str | None = None,
    ):
        self.backup_root = backup_root
        self.config_home = config_home
        self.global_config = global_config
        self.env = os.environ if env is None else env
        self.clock = clock
        self.sleep = sleep
        self.launcher = launcher
        self.accounts = accounts or SwitcherAccounts(backup_root)
        self.binary = binary

    # -- where the conversation is now -------------------------------------

    def _target(self, session_id: str, transcript: Path) -> _Target:
        """The newest copy still carrying this conversation on, following
        copies of copies; the session itself when none was made, or when the
        conversation went on there since (signed back in as its owner)."""
        copies = load_ledger(self.backup_root)["copies"]
        current = _Target(session_id, transcript, None)
        for _ in range(MAX_CHAIN):
            entry = copies.get(current.session_id)
            if not isinstance(entry, dict) or not isinstance(entry.get("copyId"), str):
                return current
            if entry.get("anchor") != tx.last_answer_uuid(current.transcript):
                return current  # it moved on after being copied
            path = current.transcript.parent / f"{entry['copyId']}.jsonl"
            if not path.exists():
                return current
            current = _Target(entry["copyId"], path, entry)
        return current

    def _run_pid(self, target: _Target) -> int | None:
        """The pid of our own run of this copy while it still runs. A pid
        alone can be reused: it also takes the copy's transcript having been
        written to lately."""
        run = load_ledger(self.backup_root)["runs"].get(target.session_id)
        pid = run.get("pid") if isinstance(run, dict) else None
        if not isinstance(pid, int) or pid <= 1 or not is_pid_alive(pid):
            return None
        try:
            idle = self.clock() - target.transcript.stat().st_mtime
        except OSError:
            return None
        return pid if idle < RUN_IDLE_MAX_S else None

    # -- the one entry point -------------------------------------------------

    def carry_on(
        self,
        session_id: str,
        transcript: Path | str,
        cwd: str,
        *,
        messages: Sequence[str] = (),
        label: str | None = None,
        version: str | None = None,
    ) -> CopyOutcome:
        """Carry the session on with the live sign-in. ``messages`` are typed
        messages that could not be sent; none means a usage-limit continue."""
        transcript = Path(transcript)
        lock = carry_lock(self.backup_root, session_id)
        copies_dir(self.backup_root).mkdir(parents=True, exist_ok=True)
        if not lock.acquire(timeout=0):
            return CopyOutcome(False, "another copy of it is being made", transient=True)
        try:
            return self._carry_on(session_id, transcript, cwd, list(messages), label, version)
        finally:
            lock.release()

    def _carry_on(
        self,
        session_id: str,
        transcript: Path,
        cwd: str,
        messages: list[str],
        label: str | None,
        version: str | None,
    ) -> CopyOutcome:
        now = self.clock()
        live = read_identity(self.global_config)
        target = self._target(session_id, transcript)
        if target.entry is not None and not messages:
            # A continue for a stop already carried on (a re-run waiter).
            return CopyOutcome(
                True,
                f"already carried on in a copy ({target.session_id[:8]})",
                copy_id=target.session_id,
                name=target.entry.get("name"),
                already=True,
            )
        if target.entry is not None:
            busy = self._wait_for_run(target)
            if busy is not None:
                return busy
        owner = tx.session_owner(target.transcript)
        if owner is None:
            return CopyOutcome(False, "its transcript names no owner account")
        crosses = live is None or owner.org_uuid != live[1]
        if target.entry is None and not crosses:
            # Never run the user's own session in the background: it is open
            # in a tab, and on its own account it continues there as usual.
            return CopyOutcome(
                False, "it is on its own account again", transient=True, own_account=True
            )
        blocker = copy_blocker(self.accounts, owner.org_uuid, live, now, crosses_accounts=crosses)
        if blocker is not None:
            return CopyOutcome(False, blocker.reason, transient=blocker.transient)
        assert live is not None
        binary = self.binary or find_claude_binary(version, self.env)
        if binary is None:
            return CopyOutcome(False, "Claude Code's executable wasn't found")
        if not Path(cwd).is_dir():
            return CopyOutcome(False, f"its folder is gone ({cwd})")

        fork = crosses
        copy_id = str(uuid.uuid4()) if fork else target.session_id
        name = None
        if fork:
            title = tx.session_title(target.transcript) or label or Path(cwd).name or "session"
            name = base_name(title) + NAME_SUFFIX
        request = CopyRequest(
            session_id=target.session_id,
            fork=fork,
            copy_id=copy_id,
            name=name,
            model=tx.last_model(target.transcript),
            permission_mode=tx.read_transcript_state(target.transcript).permission_mode,
        )
        source_owner = tx.session_owner(transcript) if target.entry is not None else owner
        owner_email = (
            self.accounts.email_for(source_owner.org_uuid) if source_owner else None
        ) or "another account"
        prompt = self._prompt(messages, owner_email, live[0])
        anchor = tx.last_answer_uuid(target.transcript)
        outcome = self._launch_and_confirm(request, binary, cwd, prompt, target)
        if not outcome.ok:
            return outcome

        def record(data: dict) -> None:
            if fork:
                data["copies"][target.session_id] = {
                    "copyId": copy_id,
                    "anchor": anchor,
                    "at": now,
                    "email": live[0],
                    "org": live[1],
                    "name": name,
                    "source": session_id,
                }

        _update_ledger(self.backup_root, record)
        shown = name or (target.entry or {}).get("name") or copy_id[:8]
        return CopyOutcome(True, outcome.detail, copy_id=copy_id, name=shown)

    def _wait_for_run(self, target: _Target) -> CopyOutcome | None:
        """A copy can take one run at a time: wait for the one in progress.
        ``None`` once it is free to take the next message."""
        deadline = self.clock() + BUSY_WAIT_MAX_S
        while True:
            open_tab = find_session(self.config_home, target.session_id)
            pid = self._run_pid(target)
            if open_tab is not None and open_tab.pid != pid:
                name = (target.entry or {}).get("name") or target.session_id[:8]
                return CopyOutcome(False, f"it goes on in “{name}”, which is open: type there")
            if pid is None:
                return None
            if self.clock() >= deadline:
                return CopyOutcome(False, "its copy is still busy", transient=True)
            self.sleep(POLL_S * 5)

    def _prompt(self, messages: list[str], owner: str, live: str) -> str:
        if not messages:
            return COPY_CONTINUE_MESSAGE.format(owner=owner, live=live)
        what, verb = (
            ("Your last message", "it is")
            if len(messages) == 1
            else (
                "Your last messages",
                "they are",
            )
        )
        header = COPY_MESSAGES_HEADER.format(owner=owner, live=live, what=what, verb=verb)
        return f"{header}\n\n{_quote_messages(messages)}"

    def _launch_and_confirm(
        self, request: CopyRequest, binary: str, cwd: str, prompt: str, target: _Target
    ) -> CopyOutcome:
        work = copies_dir(self.backup_root)
        prune_copies(self.backup_root, self.clock())
        prompt_file = work / f"{request.copy_id}.prompt.txt"
        log_file = work / f"{request.copy_id}.log"
        prompt_file.write_text(prompt, encoding="utf-8")
        argv = build_argv(binary, request)
        started = self.clock()
        try:
            process = self.launcher(argv, cwd, child_env(self.env), prompt_file, log_file)
        except OSError as e:
            _discard(prompt_file)
            return CopyOutcome(False, f"Claude Code didn't start ({e})")

        def note_run(data: dict) -> None:
            data["runs"][request.copy_id] = {"pid": process.pid, "at": started}

        _update_ledger(self.backup_root, note_run)
        copy_path = target.transcript.parent / f"{request.copy_id}.jsonl"
        try:
            return self._confirm(process, copy_path, started, log_file)
        finally:
            _discard(prompt_file)

    def _confirm(
        self, process: Launched, copy_path: Path, started: float, log_file: Path
    ) -> CopyOutcome:
        deadline = started + CONFIRM_START_S
        while True:
            reply = tx.reply_outcome(copy_path, MARKER, started - SKEW_S)
            if reply is not None:
                if reply.ok:
                    return CopyOutcome(True, "the copy took over")
                return CopyOutcome(False, f"the copy was refused too ({reply.error}: {reply.text})")
            exited = process.poll()
            if exited is not None:
                # One last look: it may have answered just before exiting.
                reply = tx.reply_outcome(copy_path, MARKER, started - SKEW_S)
                if reply is not None and reply.ok:
                    return CopyOutcome(True, "the copy took over")
                return CopyOutcome(False, f"Claude Code exited ({exited}): {_log_tail(log_file)}")
            if self.clock() >= deadline:
                return CopyOutcome(True, "the copy is working on it")
            self.sleep(POLL_S)


def _log_tail(path: Path, limit: int = 300) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "no output"
    return text[-limit:] or "no output"


def mark_copied(
    backup_root: Path,
    session_id: str,
    outcome: CopyOutcome,
    *,
    transcript: str,
    config_home: Path,
    global_config: Path,
    cwd: str | None,
    now: float,
) -> None:
    """Show the session as carried on (``cswap resume status``), and stop a
    waiter that was still waiting on it."""
    detail = f"carried on in a copy: “{outcome.name}” ({(outcome.copy_id or '')[:8]})"

    def mutator(prev: ResumeRecord | None) -> ResumeRecord | None:
        base = prev or ResumeRecord(
            session_id=session_id,
            transcript_path=transcript,
            config_home=str(config_home),
            global_config_path=str(global_config),
            default_profile=True,
            armed_at=now,
            cwd=cwd,
        )
        return replace(
            base, state=COPIED, detail=detail, copy_session_id=outcome.copy_id, updated_at=now
        )

    mutate_record(backup_root, session_id, mutator)


# ---------------------------------------------------------------------------
# Typed messages Claude Code refused (the UserPromptSubmit hook + its watcher)
# ---------------------------------------------------------------------------


def _pending_path(backup_root: Path, session_id: str) -> Path:
    return copies_dir(backup_root) / f"{session_id}.pending.json"


def _load_pending(backup_root: Path, session_id: str) -> dict:
    try:
        data = json.loads(_pending_path(backup_root, session_id).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def note_prompt(
    backup_root: Path,
    hook_input: Mapping,
    *,
    config_home: Path,
    global_config: Path,
    clock: Callable[[], float] = time.time,
    spawn: Callable[[str], None] | None = None,
) -> str:
    """The ``UserPromptSubmit`` hook: when the session belongs to another
    account than the one signed in, note the prompt and start a watcher.
    Returns an outcome word; never raises for bad input."""
    session_id = hook_input.get("session_id")
    transcript = hook_input.get("transcript_path")
    prompt = hook_input.get("prompt")
    if not isinstance(session_id, str) or not isinstance(transcript, str):
        return "bad-input"
    if not isinstance(prompt, str) or not prompt.strip():
        return "no-prompt"
    if MARKER in prompt:
        return "ours"  # the waiter's own continue: it handles that itself
    settings = load_resume_settings(backup_root)
    if not settings.enabled or not settings.auto_copy:
        return "off"
    if not is_default_profile(config_home, backup_root):
        return "profile"  # a `cswap run` session never changes account
    owner = tx.session_owner(transcript)
    live = read_identity(global_config)
    if owner is None or live is None or owner.org_uuid == live[1]:
        return "own-account"
    now = clock()
    cwd = hook_input.get("cwd") if isinstance(hook_input.get("cwd"), str) else None
    copies_dir(backup_root).mkdir(parents=True, exist_ok=True)
    with _ledger_lock(backup_root):
        pending = _load_pending(backup_root, session_id)
        noted = pending.get("prompts")
        prompts: list = noted if isinstance(noted, list) else []
        prompts.append({"text": prompt, "at": now})
        pending.update(transcript=transcript, cwd=cwd, prompts=prompts)
        atomic_write_json(_pending_path(backup_root, session_id), pending)
    lock = watch_lock(backup_root, session_id)
    if not lock.acquire(timeout=0):
        return "queued"  # a watcher is running; it picks this one up too
    lock.release()
    (spawn or (lambda sid: spawn_background(["resume", "carry", sid])))(session_id)
    return "watching"


def _take_pending(backup_root: Path, session_id: str, upto: float) -> list[str]:
    """Remove and return the noted prompts made at or before ``upto``."""
    return _pending_texts(backup_root, session_id, upto, take=True)


def _peek_pending(backup_root: Path, session_id: str, upto: float) -> list[str]:
    """The noted prompts made at or before ``upto``, left in place: they're
    only taken once they went on in a copy or can't."""
    return _pending_texts(backup_root, session_id, upto, take=False)


def _pending_texts(backup_root: Path, session_id: str, upto: float, *, take: bool) -> list[str]:
    taken: list[str] = []
    with _ledger_lock(backup_root):
        pending = _load_pending(backup_root, session_id)
        noted = pending.get("prompts")
        prompts: list = noted if isinstance(noted, list) else []
        keep = []
        for item in prompts:
            if isinstance(item, dict) and isinstance(item.get("at"), (int, float)):
                if item["at"] <= upto and isinstance(item.get("text"), str):
                    taken.append(item["text"])
                    continue
                keep.append(item)
        if not take:
            return taken
        path = _pending_path(backup_root, session_id)
        if keep:
            pending["prompts"] = keep
            atomic_write_json(path, pending)
        else:
            path.unlink(missing_ok=True)
    return taken


class PromptWatcher:
    """``cswap resume carry``: wait for Claude Code's answer to the noted
    prompts; if it refused them as the wrong account, carry them on."""

    def __init__(
        self,
        backup_root: Path,
        session_id: str,
        *,
        carrier: Carrier,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        on_copied: Callable[[str, str], None] | None = None,
        on_failed: Callable[[str, str], None] | None = None,
    ):
        self.backup_root = backup_root
        self.session_id = session_id
        self.carrier = carrier
        self.clock = clock
        self.sleep = sleep
        self.on_copied = on_copied
        self.on_failed = on_failed

    def run(self) -> str:
        outcome = "nothing-noted"
        for _ in range(MAX_CHAIN):
            lock = watch_lock(self.backup_root, self.session_id)
            if not lock.acquire(timeout=0):
                return "already-watching"
            try:
                outcome = self._drain(outcome)
            finally:
                lock.release()
            # A prompt noted while this watcher was finishing found the lock
            # held and started no watcher of its own: go round once more.
            if not self._pending()[0]:
                return outcome
        return outcome

    def _pending(self) -> tuple[list[dict], str | None, object]:
        pending = _load_pending(self.backup_root, self.session_id)
        prompts = [
            p
            for p in pending.get("prompts") or []
            if isinstance(p, dict) and isinstance(p.get("at"), (int, float))
        ]
        transcript = pending.get("transcript")
        if not prompts or not isinstance(transcript, str):
            return [], None, None
        return prompts, transcript, pending.get("cwd")

    def _drain(self, outcome: str) -> str:
        for _ in range(MAX_CHAIN):
            prompts, transcript, cwd = self._pending()
            if not prompts or transcript is None:
                return outcome
            outcome = self._handle(Path(transcript), cwd, prompts)
        return outcome

    def _handle(self, transcript: Path, cwd: object, prompts: list[dict]) -> str:
        first = min(p["at"] for p in prompts)
        last = max(p["at"] for p in prompts)
        text = next((p.get("text") for p in prompts if p["at"] == first), "")
        since = self._prompt_recorded_at(transcript, text if isinstance(text, str) else "", first)
        answer = self._await_answer(transcript, since)
        if answer is None or not answer.wrong_owner:
            _take_pending(self.backup_root, self.session_id, last)
            return "no-answer" if answer is None else "sent"
        settings = load_resume_settings(self.backup_root)
        standing_down = self._grace(transcript, answer, settings.copy_after_seconds)
        if standing_down is not None:
            _take_pending(self.backup_root, self.session_id, self.clock())
            return standing_down
        session = find_session(self.carrier.config_home, self.session_id)
        label = (session.name if session else None) or tx.session_title(transcript)
        folder = cwd if isinstance(cwd, str) and cwd else (session.cwd if session else "")
        shown = label or self.session_id[:8]
        give_up_at = self.clock() + COPY_RETRY_MAX_S
        while True:
            upto = self.clock()
            messages = _peek_pending(self.backup_root, self.session_id, upto)
            if not messages:
                return "nothing-left"
            result = self.carrier.carry_on(
                self.session_id,
                transcript,
                folder,
                messages=messages,
                label=label,
                version=session.version if session else None,
            )
            final = result.ok or not result.transient or result.own_account
            if final or self.clock() >= give_up_at:
                _take_pending(self.backup_root, self.session_id, upto)
                break
            # Busy (the waiter is carrying a continue right now), or no
            # usable account yet: what was typed stays noted for the retry.
            _logger.info(
                "auto-continue: carrying session %s on waits: %s",
                self.session_id[:8],
                result.detail,
            )
            self.sleep(COPY_RETRY_S)
            standing_down = self._stand_down(transcript, answer.at)
            if standing_down is not None:
                _take_pending(self.backup_root, self.session_id, self.clock())
                return standing_down
        if result.own_account:
            if self.on_failed:
                self.on_failed(
                    shown, "its own account is signed in again, so type your message there again"
                )
            return "own-account"
        if result.ok:
            mark_copied(
                self.backup_root,
                self.session_id,
                result,
                transcript=str(transcript),
                config_home=self.carrier.config_home,
                global_config=self.carrier.global_config,
                cwd=folder or None,
                now=self.clock(),
            )
            _logger.info(
                "auto-continue: session %s carried on in copy %s (%s)",
                self.session_id[:8],
                (result.copy_id or "")[:8],
                result.detail,
            )
            if self.on_copied:
                self.on_copied(shown, f"your message went on in “{result.name}”")
            return COPIED
        _logger.warning(
            "auto-continue: couldn't carry session %s on: %s", self.session_id[:8], result.detail
        )
        if self.on_failed:
            self.on_failed(shown, f"not carried on in a copy: {result.detail}")
        return "not-copied"

    def _prompt_recorded_at(self, transcript: Path, text: str, noted_at: float) -> float:
        """When Claude Code recorded the prompt. The hook runs async, so it
        may start only after the refusal is already written: the prompt's own
        record, not the hook's clock, marks where its answer begins."""
        deadline = self.clock() + PROMPT_RECORD_WAIT_S
        while True:
            at = tx.prompt_recorded_at(transcript, text, noted_at - PROMPT_LOOKBACK_S)
            if at is not None:
                return at + 0.0005
            if self.clock() >= deadline:
                return noted_at - SKEW_S
            self.sleep(POLL_S)

    def _await_answer(self, transcript: Path, since: float) -> tx.Answer | None:
        deadline = self.clock() + PROMPT_WATCH_S
        while True:
            answer = tx.answer_since(transcript, since)
            if answer is not None or self.clock() >= deadline:
                return answer
            self.sleep(POLL_S)

    def _grace(self, transcript: Path, refusal: tx.Answer, seconds: float) -> str | None:
        """Leave time to press "Continue in a copy" (or sign in) by hand; a
        reason to stand down, or ``None`` to go ahead."""
        until = refusal.at + max(0.0, seconds)
        while True:
            standing_down = self._stand_down(transcript, refusal.at)
            if standing_down is not None or self.clock() >= until:
                return standing_down
            self.sleep(min(POLL_S, max(0.0, until - self.clock())))

    def _stand_down(self, transcript: Path, refused_at: float) -> str | None:
        """The user dealt with it: copied the session by hand, or signed in
        and the session answered after all."""
        if self._copied_by_hand(transcript, refused_at):
            return "copied-by-hand"
        later = tx.answer_since(transcript, refused_at + 0.001)
        if later is not None and later.ok:
            return "went-through"
        return None

    def _copied_by_hand(self, transcript: Path, since: float) -> bool:
        ours = {
            entry.get("copyId")
            for entry in load_ledger(self.backup_root)["copies"].values()
            if isinstance(entry, dict)
        }
        try:
            siblings = list(transcript.parent.glob("*.jsonl"))
        except OSError:
            return False
        for path in siblings:
            if path == transcript or path.stem in ours:
                continue
            try:
                if path.stat().st_mtime < since - SKEW_S:
                    continue
            except OSError:
                continue
            if self.session_id in tx.copied_from(path):
                return True
        return False


def default_carrier(backup_root: Path, env: Mapping[str, str] | None = None) -> Carrier:
    from claude_swap.paths import get_claude_config_home, get_global_config_path

    return Carrier(
        backup_root,
        config_home=get_claude_config_home(),
        global_config=get_global_config_path(),
        env=env,
    )
