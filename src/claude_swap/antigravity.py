"""Google Antigravity, read and driven from outside: quota, windows, delivery.

Antigravity (the ``google.google-antigravity`` VS Code extension and the
``agy`` CLI it ships) keeps its state under ``~/.gemini``. This module holds
the host primitives the auto-continue engine (:mod:`antigravity_resume`) is
built on. Each was measured on a real install (agy 1.5.30, extension 1.14.0,
2026-12-15) before it was written down here:

- **Quota.** ``agy usage --json`` lists model groups ("Gemini Models",
  "Claude and GPT models"), each with a 5-hour and a weekly bucket:
  ``remaining_fraction`` and ``reset_time``. A full bucket has no
  ``reset_time``. Models in one group share both buckets.
- **Windows.** Every VS Code window runs its own backend, ``agy --hub``, and
  describes it in ``~/.gemini/<app>/daemon/hub_<port>.json`` (pid, HTTP port,
  CSRF token). The file outlives its process, so a hub counts only while its
  pid is alive.
- **Delivery.** ``agy agentapi send-message <conversation> <text>`` with
  ``ANTIGRAVITY_LS_ADDRESS`` and ``ANTIGRAVITY_CSRF_TOKEN`` pointing at a hub
  puts a system message into the conversation, and an idle conversation runs
  a new turn on it. ``--as-user`` is refused outside an Antigravity sidecar.
  A hub other than the one hosting the conversation *takes it over* (the
  agent gets a "server restart" notice and the turn runs in that window),
  so delivery goes through the hub that ran the conversation's hook, or one
  whose workspace folders contain the conversation's.
- **Transcript.** ``brain/<conversation>/.system_generated/logs/transcript.jsonl``
  holds one JSON step per line, in order: ``step_index``, ``type``
  (``USER_INPUT``, ``PLANNER_RESPONSE``, ``SYSTEM_MESSAGE``, ``ERROR_MESSAGE``,
  ...), ``status`` (``DONE``, ``ERROR``, ...), ``error``, ``content``.

Nothing here decides anything; it reads, parses and sends.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PureWindowsPath

from claude_swap.locking import FileLock
from claude_swap.process_detection import is_pid_alive
from claude_swap.settings import atomic_write_json

logger = logging.getLogger("claude-swap")

AGY_HOME_ENV = "CSWAP_AGY_HOME"  # tests and unusual installs: the ~/.gemini to use
DEFAULT_APP_DIR = "antigravity"  # the VS Code extension's data dir (`--app_data_dir`)
AGY_TIMEOUT_S = 45.0
USAGE_CACHE_MAX_AGE_S = 60.0
# A running hub accepts in under 60 ms (measured); a closed port runs to the cap.
HUB_CONNECT_TIMEOUT_S = 1.0
# A bucket at or below this fraction is spent. The usage endpoint reports
# fractions like 0.3655, never exactly 0 while anything is left.
EXHAUSTED_AT = 0.005
TRANSCRIPT_TAIL_BYTES = 512 * 1024
# A Windows command line quotes a whole argument that holds a space
# ("--add-dir=C:\My Projects"), or only its value.
_ADD_DIR = re.compile(r'"--add-dir=([^"]*)"|--add-dir=("[^"]*"|[^\s"]+)')


class AgyError(Exception):
    """An ``agy`` call failed or answered something unusable."""


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def gemini_home() -> Path:
    override = os.environ.get(AGY_HOME_ENV)
    return Path(override) if override else Path.home() / ".gemini"


def is_installed() -> bool:
    return (gemini_home() / "config").is_dir()


def agy_binary() -> str | None:
    name = "agy.exe" if sys.platform == "win32" else "agy"
    bundled = gemini_home() / "bin" / name
    if bundled.is_file():
        return str(bundled)
    return shutil.which("agy")


def app_dir_of(transcript_path: str | None) -> str:
    """The data dir name (``antigravity``, ``antigravity-cli``, ...) a
    transcript lives under: ``~/.gemini/<app>/brain/<id>/...``."""
    if transcript_path:
        # Splits on both separators, so the answer doesn't depend on this machine's.
        parts = PureWindowsPath(transcript_path).parts
        for i, part in enumerate(parts):
            if part == "brain" and i > 0:
                return parts[i - 1]
    return DEFAULT_APP_DIR


def transcript_path(conversation_id: str, app_dir: str = DEFAULT_APP_DIR) -> Path:
    return (
        gemini_home()
        / app_dir
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )


def _no_window_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _run_agy(args: list[str], env: dict | None = None, timeout: float = AGY_TIMEOUT_S) -> dict:
    """Run ``agy <args>`` and return its JSON answer; raise AgyError."""
    binary = agy_binary()
    if binary is None:
        raise AgyError("agy not found (is Antigravity installed?)")
    try:
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
            **_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgyError(f"agy {args[0]} did not run: {exc}") from exc
    text = (proc.stdout or "").strip()
    try:
        answer = json.loads(text) if text else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        detail = (proc.stderr or text or f"exit {proc.returncode}").strip()[:300]
        raise AgyError(f"agy {args[0]}: {detail}")
    if answer.get("error"):
        raise AgyError(f"agy {args[0]}: {str(answer['error'])[:300]}")
    return answer


# ---------------------------------------------------------------------------
# Quota
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Bucket:
    group: str  # "Gemini Models", "Claude and GPT models"
    window: str  # "5h" | "weekly"
    remaining: float  # 0.0 - 1.0
    reset_at: float | None  # epoch seconds; None when the bucket is full

    @property
    def exhausted(self) -> bool:
        return self.remaining <= EXHAUSTED_AT

    def to_json(self) -> dict:
        return {
            "group": self.group,
            "window": self.window,
            "remaining": self.remaining,
            "resetAt": self.reset_at,
        }

    @classmethod
    def from_json(cls, data: dict) -> Bucket | None:
        try:
            return cls(
                group=str(data["group"]),
                window=str(data["window"]),
                remaining=float(data["remaining"]),
                reset_at=float(data["resetAt"]) if data.get("resetAt") is not None else None,
            )
        except (KeyError, TypeError, ValueError):
            return None


def _parse_time(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_usage(answer: dict) -> list[Bucket]:
    """Buckets from ``agy usage --json``; malformed entries are skipped."""
    groups = ((answer.get("command") or {}).get("data") or {}).get("groups")
    buckets: list[Bucket] = []
    if not isinstance(groups, list):
        return buckets
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "")
        for raw in group.get("buckets") or []:
            if not isinstance(raw, dict):
                continue
            value = raw.get("remaining_fraction")
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                continue
            try:
                remaining = float(value)
            except ValueError:
                continue
            buckets.append(
                Bucket(
                    group=name,
                    window=str(raw.get("window") or raw.get("id") or "?"),
                    remaining=max(0.0, min(1.0, remaining)),
                    reset_at=_parse_time(raw.get("reset_time")),
                )
            )
    return buckets


def fetch_usage() -> list[Bucket]:
    buckets = parse_usage(_run_agy(["usage", "--json"]))
    if not buckets:
        raise AgyError("agy usage: no quota buckets in the answer")
    return buckets


def _usage_cache_path(state_dir: Path) -> Path:
    return state_dir / "usage.json"


def read_cached_usage(state_dir: Path) -> tuple[float, list[Bucket]] | None:
    try:
        data = json.loads(_usage_cache_path(state_dir).read_text(encoding="utf-8"))
        fetched_at = float(data["fetchedAt"])
        buckets = [b for b in (Bucket.from_json(x) for x in data["buckets"]) if b is not None]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return fetched_at, buckets


def usage(state_dir: Path, max_age_s: float = USAGE_CACHE_MAX_AGE_S, now=time.time) -> list[Bucket]:
    """Quota buckets, fetched at most once per ``max_age_s`` across every
    process: several waiters that wake at one reset share one ``agy usage``
    call (the burst rule the Claude waiters follow too). The lock is held
    across the call on purpose, as that single flight; only Antigravity
    waiters and ``cswap agy usage`` take it, never a switch."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with FileLock(state_dir / ".usage.lock", timeout=AGY_TIMEOUT_S + 15):
        cached = read_cached_usage(state_dir)
        if cached is not None and now() - cached[0] < max_age_s:
            return cached[1]
        buckets = fetch_usage()
        atomic_write_json(
            _usage_cache_path(state_dir),
            {"fetchedAt": now(), "buckets": [b.to_json() for b in buckets]},
        )
        return buckets


def group_for_model(model: str | None, groups: list[str]) -> str | None:
    """The quota group a model id draws on (``gemini-3.5-flash-lite`` ->
    "Gemini Models", ``claude-sonnet-...`` -> "Claude and GPT models")."""
    name = (model or "").lower()
    if not name:
        return None
    wanted: tuple[str, ...]
    if name.startswith(("claude", "gpt", "o1", "o3", "o4")) or "claude" in name or "gpt" in name:
        wanted = ("claude", "gpt")
    elif name.startswith("gemini") or "gemini" in name or "orchestrator" in name:
        wanted = ("gemini",)
    else:
        return None
    for group in groups:
        if any(w in group.lower() for w in wanted):
            return group
    return None


# ---------------------------------------------------------------------------
# Windows (hubs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hub:
    pid: int
    http_port: int
    csrf_token: str = field(repr=False)  # a secret: kept out of reprs and logs
    descriptor: str  # path of hub_<port>.json

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{self.http_port}"
        env["ANTIGRAVITY_CSRF_TOKEN"] = self.csrf_token
        return env


def read_hubs(app_dir: str = DEFAULT_APP_DIR) -> list[Hub]:
    """Every hub descriptor on disk, running or not: the files outlive the
    windows that wrote them."""
    hubs = []
    for path in sorted((gemini_home() / app_dir / "daemon").glob("hub_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            hub = Hub(
                pid=int(data["pid"]),
                http_port=int(data["httpPort"]),
                csrf_token=str(data["csrfToken"]),
                descriptor=str(path),
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if hub.csrf_token:
            hubs.append(hub)
    return hubs


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=HUB_CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def live_hubs(app_dir: str = DEFAULT_APP_DIR, alive=is_pid_alive, listening=port_open) -> list[Hub]:
    """Hubs whose process runs and whose port answers. A pid alone is not
    enough: a closed window's pid stayed openable while another process
    held its handle (Windows 11, 2026-12-15), and a pid can be reused. The
    port is tried only for pids that look alive, because Windows takes
    about a second to refuse a closed loopback port."""
    return [h for h in read_hubs(app_dir) if alive(h.pid) and listening(h.http_port)]


def _process_table_windows() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, exe name), from one Toolhelp snapshot."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    # getattr: windll exists on Windows only, and type checkers run on every platform
    kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return {}
    table: dict[int, tuple[int, str]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def _parent_pid_posix(pid: int) -> int | None:
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        return int(out) if out else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def ancestor_pids(pid: int | None = None, depth: int = 8) -> list[int]:
    """The parent chain of ``pid`` (default: this process), nearest first."""
    pid = os.getpid() if pid is None else pid
    chain: list[int] = []
    if sys.platform == "win32":
        try:
            table = _process_table_windows()
        except (OSError, AttributeError):
            return chain
        while len(chain) < depth and pid in table:
            parent = table[pid][0]
            if parent <= 0 or parent in chain or parent == pid:
                break
            chain.append(parent)
            pid = parent
        return chain
    while len(chain) < depth:
        parent = _parent_pid_posix(pid)
        if not parent or parent <= 1 or parent in chain:
            break
        chain.append(parent)
        pid = parent
    return chain


def hosting_hub_pid(hubs: list[Hub], ancestors: list[int]) -> int | None:
    """The hub that started this hook: the nearest ancestor that is a hub."""
    by_pid = {hub.pid for hub in hubs}
    return next((pid for pid in ancestors if pid in by_pid), None)


def hub_add_dirs(pid: int) -> list[str]:
    """The workspace folders a hub was started with (``--add-dir=...``)."""
    if sys.platform.startswith("linux"):
        # Exact arguments, unlike ``ps``, which joins them with spaces.
        try:
            raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
        except OSError:
            return []
        args = raw.decode("utf-8", "replace").split("\0")
        return [a.split("=", 1)[1] for a in args if a.startswith("--add-dir=")]
    if sys.platform == "win32":
        cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
        ]
    else:
        cmd = ["ps", "-o", "args=", "-p", str(int(pid))]
    try:
        line = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=20,
            stdin=subprocess.DEVNULL,
            **_no_window_kwargs(),
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_add_dirs(line or "")


def parse_add_dirs(command_line: str) -> list[str]:
    return [
        (m.group(1) if m.group(1) is not None else m.group(2)).strip('"')
        for m in _ADD_DIR.finditer(command_line)
    ]


def _norm(path: str) -> str:
    text = path.replace("\\", "/").rstrip("/")
    return text.casefold() if sys.platform == "win32" else text


def covers(folders: list[str], workspace: str) -> bool:
    """Whether ``workspace`` is one of ``folders`` or inside one."""
    target = _norm(workspace)
    return any(target == _norm(f) or target.startswith(_norm(f) + "/") for f in folders if f)


def choose_hub(
    app_dir: str,
    hub_pid: int | None,
    workspaces: list[str],
    *,
    hubs: list[Hub] | None = None,
    add_dirs=hub_add_dirs,
) -> Hub | None:
    """The live hub to deliver through: the one that ran the conversation's
    hook if it still runs, else one whose folders contain the conversation's
    workspace. None rather than a guess: a wrong hub takes the conversation
    over into another window."""
    hubs = live_hubs(app_dir) if hubs is None else hubs
    for hub in hubs:
        if hub_pid is not None and hub.pid == hub_pid:
            return hub
    if workspaces:
        for hub in hubs:
            folders = add_dirs(hub.pid)
            if any(covers(folders, ws) for ws in workspaces):
                return hub
    return None


def send_message(hub: Hub, conversation_id: str, text: str) -> None:
    _run_agy(["agentapi", "send-message", conversation_id, text], env=hub.env())


# ---------------------------------------------------------------------------
# Transcript
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    index: int
    type: str
    status: str
    error: str
    content: str
    created_at: float | None


def tail_steps(path: Path | str, max_bytes: int = TRANSCRIPT_TAIL_BYTES) -> list[Step]:
    """The last steps of a transcript (a partial first line is dropped)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            blob = fh.read()
    except OSError:
        return []
    lines = blob.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]
    steps = []
    for line in lines:
        if not line.strip():
            continue
        try:
            raw = json.loads(line.decode("utf-8", errors="replace"))
            steps.append(
                Step(
                    index=int(raw.get("step_index", -1)),
                    type=str(raw.get("type") or ""),
                    status=str(raw.get("status") or ""),
                    error=str(raw.get("error") or ""),
                    content=str(raw.get("content") or ""),
                    created_at=_parse_time(raw.get("created_at")),
                )
            )
        except (ValueError, TypeError, AttributeError):
            continue
    return steps


def last_index(steps: list[Step]) -> int:
    return max((s.index for s in steps), default=-1)
