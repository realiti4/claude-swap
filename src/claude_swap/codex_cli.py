"""Manage named Codex homes. Only the official CLI signs in, runs or signs out."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from claude_swap import codex_profiles as profiles, codex_usage
from claude_swap.exceptions import LockError


def _environment(profile: profiles.Profile) -> dict[str, str]:
    # Never let a parent session select another home, login, endpoint or database.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CODEX_", "OPENAI_"))}
    env["CODEX_HOME"] = str(profile.home)
    return env


def _usage(profile):
    if profile.archived or not profile.enabled:
        return None
    return codex_usage.read(env=_environment(profile))


def snapshot(*, archived=False, offline=False):
    roster = profiles.profiles(include_archived=archived)
    if offline or not roster:
        return [(profile, None) for profile in roster]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(zip(roster, pool.map(_usage, roster)))


def _show(rows, *, as_json=False, offline=False):
    if as_json:
        print(json.dumps({"schemaVersion": 1, "profiles": [
            {"name": p.name, "active": p.active, "enabled": p.enabled,
             "archived": p.archived, "usage": usage} for p, usage in rows
        ]}))
        return
    if not rows:
        print("No Codex profiles. Run `cswap codex add NAME` to sign in.")
    for p, usage in rows:
        prefix = "* " if p.active else "  "
        if p.archived or not p.enabled:
            print(prefix + p.name + (" (archived)" if p.archived else " (disabled)"))
        elif offline:
            print(prefix + p.name)
        else:
            print(prefix + codex_usage.format_usage(usage, profile=p.name))


def _binary() -> str:
    binary = shutil.which("codex")
    if not binary:
        raise profiles.ProfileError("Install the Codex CLI first (codex was not found on PATH).")
    return str(Path(binary).absolute())


def _invoke(profile, command, *, interactive=False):
    binary = _binary()
    env = _environment(profile)
    if interactive and os.name == "posix":
        os.execve(binary, [binary, *command], env)
    result = subprocess.run([binary, *command], env=env, cwd=None if interactive else Path.home())
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


def _parser():
    parser = argparse.ArgumentParser(prog="cswap codex", description=__doc__)
    commands = parser.add_subparsers(dest="verb", required=True)
    for verb, help_text in (
        ("add", "Create a profile and sign in with Codex"),
        ("login", "Sign in again in an existing profile"),
    ):
        cmd = commands.add_parser(verb, help=help_text)
        cmd.add_argument("name")
        cmd.add_argument("--device-auth", action="store_true", help="Use Codex device sign-in")
        if verb == "add":
            cmd.add_argument("--no-login", action="store_true", help="Create the home without signing in")
    cmd = commands.add_parser("list", aliases=["ls"], help="Show profile limits (* marks the default)")
    cmd.add_argument("--all", action="store_true", help="Include archived profiles")
    cmd.add_argument("--offline", action="store_true", help="Do not start Codex or fetch usage")
    cmd.add_argument("--json", action="store_true")
    for verb, help_text in (
        ("switch", "Set the default for future cswap codex run commands"),
        ("rename", "Change the local profile label"),
        ("enable", "Allow this profile to be selected"),
        ("disable", "Stop using this profile without signing out"),
        ("remove", "Archive a profile without deleting its home or signing out"),
        ("restore", "Recover an archived profile in the disabled state"),
        ("logout", "Sign out this profile with Codex (requires --yes)"),
    ):
        cmd = commands.add_parser(verb, help=help_text)
        cmd.add_argument("name")
        if verb == "rename":
            cmd.add_argument("new_name")
        if verb == "logout":
            cmd.add_argument("--yes", action="store_true", required=True)
    for verb, help_text in (
        ("run", "Launch [NAME] or the default; put Codex arguments after --"),
        ("status", "Ask Codex for the login status of [NAME] or the default"),
        ("usage", "Fetch plan limits for [NAME] or the default"),
    ):
        cmd = commands.add_parser(verb, help=help_text)
        cmd.add_argument("name", nargs="?")
        if verb == "usage":
            cmd.add_argument("--json", action="store_true")
    commands.add_parser("tui", help="Open the keyboard profile picker")
    commands.add_parser("menubar", help="Open the macOS profile menu")
    return parser


def main(argv: list[str]) -> int:
    parser = _parser()
    tail = []
    if argv[:1] == ["run"] and "--" in argv:
        pos = argv.index("--")
        argv, tail = argv[:pos], argv[pos + 1:]
    args = parser.parse_args(argv)
    verb = args.verb
    try:
        if verb in ("tui", "menubar"):
            from claude_swap import codex_views

            return codex_views.tui() if verb == "tui" else codex_views.menubar()
        if verb in ("list", "ls"):
            _show(snapshot(archived=args.all, offline=args.offline), as_json=args.json, offline=args.offline)
            return 0
        if verb == "add":
            if args.no_login and args.device_auth:
                parser.error("--no-login cannot be used with --device-auth")
            if not args.no_login:
                _binary()
            profile = profiles.create(args.name)
            if args.no_login:
                print(f"Created {profile.name}. Run `cswap codex login {profile.name}` to sign in.")
                return 0
        elif verb == "rename":
            profile = profiles.rename(args.name, args.new_name)
        elif verb in ("enable", "disable"):
            profile = profiles.set_enabled(args.name, verb == "enable")
        elif verb in ("switch", "remove", "restore"):
            action = {"switch": profiles.switch, "remove": profiles.archive, "restore": profiles.restore}[verb]
            profile = action(args.name)
        else:
            profile = profiles.resolve(args.name)
        if verb in ("add", "login"):
            code = _invoke(profile, ["login"] + (["--device-auth"] if args.device_auth else []))
            if code:
                print(f"Sign-in failed. Retry with `cswap codex login {profile.name}`.", file=sys.stderr)
            return code
        if verb == "run":
            if any(arg in ("login", "logout") for arg in tail):
                parser.error("Use the dedicated login or logout command to change sign-in.")
            return _invoke(profile, tail, interactive=True)
        if verb == "status":
            return _invoke(profile, ["login", "status"])
        if verb == "logout":
            return _invoke(profile, ["logout"])
        if verb == "usage":
            usage = _usage(profile)
            _show([(profile, usage)], as_json=args.json)
            return 0 if usage else 1
        if verb == "remove":
            print(f"Archived {profile.name}. Its login and files are retained.")
        elif verb == "restore":
            print(f"Restored {profile.name}. Run `cswap codex enable {profile.name}` before use.")
        else:
            _show([(profile, None)], offline=True)
        return 0
    except (profiles.ProfileError, LockError) as exc:
        print(f"cswap codex: {exc}", file=sys.stderr)
    except OSError:
        print("cswap codex: check the profile directory permissions and Codex installation.", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1
