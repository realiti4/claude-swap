"""Optional live limits for the current Codex login, via Codex CLI 0.179.0.

Only request account/rateLimits/read. Codex handles its own login; cswap does
not open its files, start a conversation or persist the response.
"""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path


def _stop_windows_tree(proc):
    # Target only this invocation, including the native child of the npm shim.
    try:
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run(
            [str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=True,
        )
    except (KeyError, OSError, subprocess.SubprocessError):
        proc.kill()


async def _request(binary: str, env: dict[str, str] | None = None) -> dict:
    proc = await asyncio.create_subprocess_exec(
        binary, "app-server", env=env, cwd=Path.home(), start_new_session=os.name == "posix",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async def send(message):
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            await proc.stdin.drain()

        async def receive(request_id):
            while line := await proc.stdout.readline():
                reply = json.loads(line)
                if reply.get("id") == request_id and "method" not in reply:
                    return reply["result"]
            raise EOFError

        client = {"name": "cswap", "version": "1"}
        await send({"method": "initialize", "id": 1, "params": {"clientInfo": client}})
        await receive(1)
        await send({"method": "initialized"})
        await send({"method": "account/rateLimits/read", "id": 2, "params": {}})
        return (await receive(2))["rateLimits"]
    finally:
        if proc.returncode is None:
            try:
                if os.name == "posix":  # The npm launcher may have a native child.
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    _stop_windows_tree(proc)
            except ProcessLookupError:
                pass
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), timeout=1)


def _normalize(raw: dict, now: float) -> dict | None:
    if raw.get("limitId") not in (None, "codex"):
        return None
    windows = {}
    for key in ("primary", "secondary"):
        window = raw.get(key)
        if not isinstance(window, dict):
            continue
        minutes = window.get("windowDurationMins")
        used = window.get("usedPercent")
        reset = window.get("resetsAt")
        if type(minutes) is not int or minutes not in (300, 10080):
            continue
        if type(used) is not int or not 0 <= used <= 100:
            continue
        if type(reset) is not int or not now < reset <= now + minutes * 60 + 60:
            continue
        name = "5h" if minutes == 300 else "7d"
        if name in windows:
            return None
        windows[name] = {"usedPercent": used, "resetsAt": reset}
    if not windows:
        return None
    credits = raw.get("credits")
    balance = credits.get("balance") if isinstance(credits, dict) else None
    if not isinstance(balance, str) or not re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,10})?", balance):
        balance = None
    return {"windows": windows, "creditBalance": balance}


def read(*, env: dict[str, str] | None = None) -> dict | None:
    """A failed optional lookup must not erase the Claude list or leak CLI errors."""
    try:
        binary = shutil.which("codex")
        if binary:
            raw = asyncio.run(asyncio.wait_for(_request(binary, env), timeout=5))
            return _normalize(raw, time.time())
    except Exception:
        return None
    return None


def format_usage(data: dict | None, *, profile: str | None = None) -> str:
    if profile and not data:
        return f"{profile}: usage unavailable. Check `cswap codex status {profile}`."
    if not data:
        return "Codex usage unavailable. Check `codex login status` and retry."
    lines = [f"{profile}:" if profile else "Codex (current login):"]
    for name in ("5h", "7d"):
        window = data["windows"].get(name)
        if window:
            pct = window["usedPercent"]
            reset = datetime.fromtimestamp(window["resetsAt"]).astimezone()
            lines.append(f"  {name}: {pct}% used, {100 - pct}% left, resets {reset:%b %d %I:%M %p %Z}")
    if data["creditBalance"] is not None:
        lines.append(f"  Extra credits: {data['creditBalance']}")
    return "\n".join(lines)
