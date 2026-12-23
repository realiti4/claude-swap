"""``cswap agy``: Google Antigravity quota and auto-continue, from the CLI.

The engine is :mod:`claude_swap.antigravity_resume`; this module parses,
renders and runs the one-shot actions. ``arm`` and ``wait`` are internal
(run by the plugin's Stop hook, and the waiter it starts): they print
nothing and never fail loudly.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from claude_swap import antigravity as agy
from claude_swap import antigravity_resume as ar
from claude_swap.paths import get_backup_root
from claude_swap.printer import dimmed, muted, warning, yellowed

EPILOG = """
How auto-continue works here:
  install writes a small Antigravity plugin (~/.gemini/config/plugins/claude-swap)
  whose Stop hook notices a turn that ended on an error. If a model quota caused
  it, a background waiter sleeps until that quota resets and then sends the
  conversation a "continue" message through the Antigravity window it lives in.
  Open windows pick the plugin up without a restart.

Examples:
  cswap agy usage            # Antigravity quota: 5-hour and weekly, per model group
  cswap agy install          # enable auto-continue for Antigravity
  cswap agy status           # conversations waiting, continued, or left alone
  cswap agy now <id>         # continue a waiting conversation right away
  cswap agy cancel --all     # don't continue any of them
  cswap agy uninstall        # remove the plugin again

The resume.* settings (cswap config) apply here too; cswap resume off pauses both.
"""


def agy_command(argv: list[str]) -> None:
    if argv and argv[0] in ("arm", "wait"):
        _hook_entry(argv[0], argv[1:])
        return
    parser = argparse.ArgumentParser(
        prog="cswap agy",
        description="Google Antigravity: model quota, and auto-continue after a quota stop.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EPILOG,
    )
    sub = parser.add_subparsers(
        dest="action", metavar="{usage,status,install,uninstall,now,cancel}"
    )
    p_usage = sub.add_parser("usage", help="Show Antigravity quota (fresh)")
    p_usage.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_status = sub.add_parser("status", help="Plugin state and tracked conversations (the default)")
    p_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    sub.add_parser("install", help="Write and enable the Antigravity plugin")
    sub.add_parser("uninstall", help="Remove the Antigravity plugin")
    for name, help_text in (
        ("now", "Continue waiting conversations right away"),
        ("cancel", "Don't continue these conversations"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("ids", nargs="*", metavar="ID", help="Conversation id (or a prefix of it)")
        p.add_argument("--all", action="store_true", help="Every waiting conversation")
    args = parser.parse_args(argv)
    root = get_backup_root()
    from claude_swap.logging_config import setup_logging

    setup_logging(root)  # file only: waiter restarts and cancels are logged, stdout untouched
    action = args.action or "status"
    try:
        if action == "usage":
            show_usage(root, args.json)
        elif action == "status":
            show_status(root, args.json)
        elif action == "install":
            _print_notes(ar.install_plugin(root), "Already installed; nothing changed.")
            print(muted("Antigravity windows load it on their next turn; no restart needed."))
        elif action == "uninstall":
            _print_notes(ar.uninstall_plugin(root), "Not installed; nothing changed.")
        else:
            sys.exit(continue_or_cancel(root, action, args.ids, args.all))
    except (FileNotFoundError, ValueError, OSError, agy.AgyError) as exc:
        warning(f"cswap agy {action}: {exc}", file=sys.stderr)
        sys.exit(1)


def _hook_entry(action: str, argv: list[str]) -> None:
    from claude_swap.logging_config import setup_logging

    root = get_backup_root()
    logger = setup_logging(root)
    try:
        if action == "arm":
            raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw.strip() else {}
            except ValueError:
                payload = {}
            outcome = ar.arm(root, payload if isinstance(payload, dict) else {})
            logger.debug("antigravity: arm -> %s", outcome)
        elif argv and ar.valid_conversation_id(argv[0]):
            ar.AgyWaiter(root, argv[0]).run()
    except Exception:
        logger.exception("antigravity: %s failed", action)


def _print_notes(notes: list[str], none_text: str) -> None:
    for note in notes or [none_text]:
        print(note)


def _fmt_ts(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%a %d %b %H:%M") if ts else "-"


def show_usage(root: Path, as_json: bool) -> None:
    buckets = agy.usage(ar.state_dir(root), max_age_s=0)
    if as_json:
        print(json.dumps({"buckets": [b.to_json() for b in buckets]}, indent=2))
        return
    for group in dict.fromkeys(b.group for b in buckets):
        print(group)
        for b in (x for x in buckets if x.group == group):
            left = f"{b.remaining * 100:5.1f}% left"
            line = f"  {b.window:<7} {left}   resets {_fmt_ts(b.reset_at)}"
            print(yellowed(line) if b.exhausted else line)


def show_status(root: Path, as_json: bool) -> None:
    # A waiter that died (sign-out, reboot) is restarted, or its record finished.
    ar.reconcile_orphans(root, time.time())
    state = ar.plugin_state()
    records = sorted(ar.list_records(root), key=lambda r: r.armed_at, reverse=True)
    hubs = agy.live_hubs() if agy.is_installed() else []
    if as_json:
        print(
            json.dumps(
                {
                    "plugin": state,
                    "liveWindows": len(hubs),
                    "conversations": [r.to_json() for r in records],
                },
                indent=2,
            )
        )
        return
    if not agy.is_installed():
        print(muted("Antigravity is not installed here (no ~/.gemini/config)."))
        return
    installed = "installed" if state["installed"] else "not installed (cswap agy install)"
    switch = {True: "enabled", False: "disabled in Antigravity", None: "not registered"}[
        state["enabled"]
    ]
    print(f"Plugin: {installed}, {switch}")
    print(f"Open Antigravity windows: {len(hubs)}")
    if not records:
        print(muted("No conversations stopped on an error yet."))
        return
    for r in records:
        where = Path(r.workspaces[0]).name if r.workspaces else "-"
        model = r.model or "-"
        print(
            f"{r.conversation_id[:8]}  {r.state:<12} {where:<20} {model:<24} {_fmt_ts(r.armed_at)}"
        )
        if r.detail:
            print(dimmed(f"          {r.detail}"))


def _match(records: list[ar.AgyRecord], wanted: list[str], every: bool) -> list[ar.AgyRecord]:
    waiting = [r for r in records if r.state == ar.WAITING]
    if every:
        return waiting
    return [r for r in waiting if any(r.conversation_id.startswith(w) for w in wanted if w)]


def continue_or_cancel(root: Path, action: str, wanted: list[str], every: bool) -> int:
    targets = _match(ar.list_records(root), wanted, every)
    if not targets:
        print(muted("No waiting conversation matches."))
        return 1
    for record in targets:
        if action == "cancel":
            ar.mutate_record(
                root,
                record.conversation_id,
                lambda prev: (
                    None
                    if prev is None or prev.state != ar.WAITING  # it finished meanwhile
                    else replace(
                        prev,
                        state=ar.CANCELLED,
                        detail="cancelled (cswap agy cancel)",
                        updated_at=time.time(),
                    )
                ),
            )
            print(f"{record.conversation_id[:8]}: won't be continued")
            continue
        ar.force_flag(root, record.conversation_id).parent.mkdir(parents=True, exist_ok=True)
        ar.force_flag(root, record.conversation_id).touch()
        if not ar.waiter_alive(root, record.conversation_id):
            ar.spawn_waiter(record.conversation_id)
        print(f"{record.conversation_id[:8]}: continuing now")
    return 0
