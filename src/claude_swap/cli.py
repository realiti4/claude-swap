"""Command-line interface for Claude Swap."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import sys
from datetime import datetime, timezone

from claude_swap import __version__, paths, printer
from claude_swap.exceptions import ClaudeSwitchError, ConfigError, SessionError
from claude_swap.json_output import error_envelope
from claude_swap.models import (
    ACCOUNT_PRIORITY_MAX,
    ACCOUNT_THRESHOLD_MAX,
    ACCOUNT_THRESHOLD_MIN,
)
from claude_swap.printer import (
    abbreviate_path,
    accent,
    bolded,
    dimmed,
    error,
    force_utf8_output,
    muted,
    warning,
)
from claude_swap.settings import (
    AUTOSWITCH_STRATEGIES,
    load_ui_settings,
    load_update_settings,
)
from claude_swap.switcher import ClaudeAccountSwitcher


def _prog_name() -> str:
    """The command name to show in usage/help.

    argparse otherwise defaults to ``os.path.basename(sys.argv[0])``, which for
    an installed entry-point shim renders as an ugly absolute path (e.g.
    ``python.exe C:\\Users\\me\\.local\\bin\\cswap``). We strip that down to the
    bare command the user typed (``cswap`` / ``claude-swap``), falling back to
    ``cswap`` for ``python -m claude_swap`` and odd launchers.
    """
    name = os.path.basename(sys.argv[0] or "")
    for ext in (".exe", ".pyw", ".py"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
            break
    if not name or name in {"__main__", "python", "python3", "py"}:
        return "cswap"
    return name


# Memorable subcommand aliases → the long-standing flags they expand to. Lets
# users type `cswap list`, `cswap status`, `cswap add`, etc. instead of `--list`
# / `--status` / `--add-account`, which all still work. `switch` is special-cased
# below (a bare `switch` rotates; `switch <target>` jumps to one account) and
# `run`/`rc`/`auto` keep their own pre-dispatch parsers, so none of those are listed here.
_SUBCOMMAND_FLAGS = {
    "help": "--help",
    "list": "--list",
    "ls": "--list",
    "status": "--status",
    "add": "--add-account",
    "login": "--login",
    "add-token": "--add-token",
    "remove": "--remove-account",
    "rm": "--remove-account",
    "disable": "--disable-account",
    "enable": "--enable-account",
    "export": "--export",
    "import": "--import",
    "import-usage": "--import-usage",
    "purge": "--purge",
    "upgrade": "--upgrade",
    "update": "--upgrade",
    "tui": "--tui",
    "watch": "--watch",
    "menubar": "--menubar",
}


def _translate_subcommand(argv: list[str]) -> list[str]:
    """Rewrite a leading memorable subcommand into the equivalent flag argv.

    ``argv`` is the args after the program name. The rewrite only fires when the
    first token is a recognized verb (which never starts with '-'), so the
    established ``--flag`` interface — and every existing test that drives it —
    is left untouched. Tokens after the verb pass through verbatim, so flags
    like ``--json``, ``--strategy``, ``--slot``, and ``--force`` keep combining
    exactly as before (e.g. ``cswap switch --strategy best``, ``cswap list --json``).
    """
    if not argv:
        return argv

    verb, rest = argv[0], argv[1:]

    if verb == "switch":
        # Bare `switch` rotates; `switch <num|email>` jumps to that account.
        if rest and not rest[0].startswith("-"):
            return ["--switch-to", *rest]
        return ["--switch", *rest]

    flag = _SUBCOMMAND_FLAGS.get(verb)
    if flag is not None:
        return [flag, *rest]

    return argv


def _pin_command(argv: list[str]) -> None:
    """Handle `cswap pin [NUM|EMAIL] [--clear]`.

    Pre-dispatched like `run`/`auto`: a positional subcommand cannot coexist
    with main()'s mutually-exclusive flag group, and `--clear` needs a parser
    of its own. The work lives in claude_swap.pin, which is import-safe
    without the extra — a missing 'cswap-pin' surfaces from run() as a
    ClaudeSwitchError with the install hint, the same way menubar does.
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} pin",
        description=(
            "Keep Remote Control and Artifacts on one account while inference "
            "follows the account swap. Needs the 'pin' extra."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap pin 2          pin Remote Control / artifacts to account 2
  cswap pin            show the current pin
  cswap pin --clear    remove the pin (on a settings.json symlinked from a
                       repository shared across machines: this host only)
  cswap pin --clear --everywhere  also drop the shared pin record
  cswap pin --heal     restart a pin proxy that died, or unwire it
  cswap pin --get_port print the serving port (for scripts), or exit 1
  cswap pin --get_certdir  print the cert directory (for scripts)
  cswap pin --set_port N   serve on port N from the next start (0 = dynamic)
  cswap pin --desktop on|off  let the Claude Desktop app's inference follow
                       the account swap (cswap config: pin.desktopFollows)
  cswap pin --connectors on|off  let claude.ai MCP connectors follow the pinned
                       account (cswap config: pin.connectorsFollowPin)
  cswap pin --ensure   repair a stale wiring before a launch (rc hooks)
  cswap pin --state    print OK/NOT-OK/UNKNOWN and exit 0, for a monitor
  cswap pin --print-shell-prefix-path  write the opt-in CLAUDE_CODE_SHELL_PREFIX
                       script if missing and print its absolute path
        """,
    )
    # EXACTLY ONE OF THESE. `--debug` stays outside the group; everything else
    # is an action or a query, and a discarded one reads as a performed one.
    one_of = parser.add_mutually_exclusive_group()
    one_of.add_argument(
        "account", nargs="?", metavar="NUM|EMAIL", help="Account to pin to"
    )
    one_of.add_argument("--clear", action="store_true", help="Remove the pin")
    one_of.add_argument(
        "--heal",
        action="store_true",
        help=(
            "Restart the pin proxy if it died; if it cannot be restarted, "
            "remove the wiring so sessions fall back instead of failing"
        ),
    )
    # A query, so consumers stop reading our files: a pinned session's
    # HTTPS_PROXY names the pin's own dynamic port, and with no way to ask for
    # it the on-disk layout and schema become a compatibility surface.
    one_of.add_argument(
        "--get_port",
        action="store_true",
        help=(
            "Print the port a live pin proxy is serving, and nothing else "
            "(exit 1 if none). For scripts: PORT=$(cswap pin --get_port)"
        ),
    )
    # The same argument, for the path: the state directory is not at the same
    # location on every platform, and what cannot be asked for gets searched
    # for -- an unbounded `find` over a home directory in one measured case.
    one_of.add_argument(
        "--get_certdir",
        action="store_true",
        help=(
            "Print this host's pin state directory, and nothing else. For "
            "scripts: D=$(cswap pin --get_certdir). Answers whether or not a "
            "daemon is running; diagnosing a dead pin is when it is asked."
        ),
    )
    # The WRITE side. Persisted in the pin's own settings file, not in
    # ~/.claude.json — that file is for what Claude Code reads.
    one_of.add_argument(
        "--set_port",
        type=int,
        metavar="N",
        help=(
            "Serve on port N from the next daemon start. 0 means dynamic: "
            "the kernel picks the port, which is the default."
        ),
    )
    # The same setting as `cswap config set pin.desktopFollows`, in cswap's own
    # settings.json, so it also works with the cswap-pin package absent.
    one_of.add_argument(
        "--desktop",
        choices=("on", "off"),
        help=(
            "Let the Claude Desktop app's inference follow the account swap "
            "(on) or not (off), and print the new state"
        ),
    )
    one_of.add_argument(
        "--connectors",
        choices=("on", "off"),
        help=(
            "Let claude.ai MCP connectors follow the pinned account (on) or "
            "not (off), and print the new state"
        ),
    )
    # The launch hook: `--heal` prints its verdict for a human, while this is
    # called by an rc hook before every hand-launched `claude`. Silent, always
    # exit 0, free when nothing is wired.
    one_of.add_argument(
        "--ensure",
        action="store_true",
        help=(
            "Repair a stale pin wiring before a launch. Silent, never fails, "
            "and does nothing when no pin is set. For rc hooks."
        ),
    )
    # A monitor's `grep -c OK` collapses a broken pin and an unreachable host
    # into one number, so this reads with a third word rather than a nonzero
    # exit: UNKNOWN must stay distinguishable from NOT-OK. Exits 0 always.
    one_of.add_argument(
        "--state",
        action="store_true",
        help=(
            "Print the pin's health as one word (OK/NOT-OK/UNKNOWN) on "
            "stdout, detail on stderr, and always exit 0."
        ),
    )
    # Opt-in: only writes the script and prints where it is. Nothing here sets
    # CLAUDE_CODE_SHELL_PREFIX; that stays the user's own line.
    one_of.add_argument(
        "--print-shell-prefix-path",
        action="store_true",
        help=(
            "Write the script a user may point CLAUDE_CODE_SHELL_PREFIX at to "
            "keep the programs Claude Code starts off the pin, if it is "
            "missing, and print its absolute path and nothing else. Needs "
            "cswap-pin 0.1.340 or newer."
        ),
    )
    # A MODIFIER OF `--clear`, so outside the group. Alone it would be a
    # discarded flag, and a discarded flag reads as a performed action.
    parser.add_argument(
        "--everywhere",
        action="store_true",
        help=(
            "With --clear: when settings.json is a symlink shared across "
            "machines, also drop the shared pin record. Without it --clear "
            "unpins this host only and leaves the record for the others"
        ),
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)
    if args.everywhere and not args.clear:
        parser.error("--everywhere only applies to --clear")

    from claude_swap.pin import run as pin_run

    # `--ensure` promises silence and exit 0, and the promise has to cover
    # everything it runs, not only `pin_run`. Both lines below sit outside that
    # function: `_guard_root` raises SystemExit, which passes through every
    # handler here, and a switcher that cannot be constructed raises
    # ClaudeSwitchError into the printing handler. In a bare-metal root shell
    # that meant an error line on every launch, and under `set -e` it aborted
    # the rc file. The promise is about FAILURE, not output.
    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        # And the print, not only the exit: `_guard_root` calls `error()`
        # BEFORE `sys.exit(1)` and a handler can only catch the second half.
        # Ask the same question instead of running the printing guard.
        if args.ensure and _is_refused_root(switcher):
            sys.exit(0)
        _guard_root(switcher)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — SystemExit is the point
        # NOT BaseException: a Ctrl-C during construction must still reach the
        # user as one, even under a flag that promises never to fail.
        if args.ensure:
            sys.exit(0)
        # Render what the siblings render: the `except ClaudeSwitchError` that
        # prints `Error: ...` wraps only `pin_run`, so the faults above left
        # `cswap pin` as a traceback while `cswap run` printed one line for the
        # same cause. SystemExit passes through untouched -- it carries its own
        # exit code and was raised by a guard that already printed.
        if isinstance(exc, ClaudeSwitchError):
            error(f"Error: {exc}")
            sys.exit(1)
        raise
    try:
        sys.exit(
            pin_run(
                switcher,
                args.account,
                clear=args.clear,
                everywhere=args.everywhere,
                heal_only=args.heal,
                get_port=args.get_port,
                get_certdir=args.get_certdir,
                set_port=args.set_port,
                ensure=args.ensure,
                state=args.state,
                print_shell_prefix_path=args.print_shell_prefix_path,
                desktop=args.desktop,
                connectors=args.connectors,
            )
        )
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)
    except Exception as e:  # noqa: BLE001
        # A broken package root is not a ClaudeSwitchError: `_impl` re-raises
        # the underlying ImportError so "installed but unusable" stays distinct
        # from "not installed", and unrendered it reaches the user as a
        # traceback. Through `_safe`, because the proxy's own URL carries
        # userinfo and would otherwise print verbatim.
        from claude_swap.pin import _safe

        error(f"Error: the cloud pin is installed but not usable: {_safe(e)}")
        # NOT an unconditional promise: `cswap pin --clear` works without the
        # package, but a contended config lock can still make it skip a
        # config it never got to try (see clear_wiring's budget) — reword
        # rather than promise an outcome the code cannot guarantee.
        error("  `cswap pin --clear` still works, and removes the wiring unless the config is locked.")
        sys.exit(1)


def _run_command(argv: list[str]) -> None:
    """Handle `cswap run NUM|EMAIL [--no-share] [-- <claude args>]`.

    Pre-dispatched before the main parser is built: a positional subcommand
    can't coexist with main()'s mutually-exclusive flag group, and this keeps
    the existing parser untouched. Limitation: `run` must be the
    first argument (`cswap --debug run 2` is not supported; use
    `cswap run 2 --debug`).

    On POSIX this execs claude and never returns; on Windows it exits with
    claude's return code. Either way the post-dispatch update check in
    main() is unreachable, which is intended.
    """
    # Everything after the first `--` is forwarded to claude verbatim.
    if "--" in argv:
        split = argv.index("--")
        head, tail = argv[:split], argv[split + 1 :]
    else:
        head, tail = argv, []

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} run",
        description=(
            "[EXPERIMENTAL] Launch Claude Code as a stored account in this "
            "terminal only (the default login and other terminals are "
            "unaffected)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap run 2
  cswap run user@example.com
  cswap run 2 --no-share
  cswap run 2 --no-share-history
  cswap run 2 --require-session
  cswap run 2 -- --resume
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account to run (number or email). Omit to use the current "
        "directory's mapping (see `cswap map`).",
    )
    _add_session_options(parser)
    args = parser.parse_args(head)

    # The parser's --help belongs on stdout. Nothing printed after it does:
    # see _run_launch.
    with contextlib.redirect_stdout(sys.stderr):
        _run_launch(args, tail)


def _add_session_options(parser: argparse.ArgumentParser) -> None:
    """Add the options `cswap run` and `cswap rc` share."""
    parser.add_argument(
        "--no-share",
        action="store_true",
        help=(
            "Don't share settings/keybindings/CLAUDE.md/skills/commands/agents/rules "
            "from ~/.claude into the session profile (and remove previously "
            "shared items). Chat history is not affected: see "
            "--no-share-history"
        ),
    )
    parser.add_argument(
        "--share-history",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Share conversation history (projects/ and history.jsonl) from "
            "~/.claude into the session profile, so every account sees one "
            "unified history. This is the default; history the profile "
            "already accumulated is merged into ~/.claude first. "
            "--no-share-history keeps this account's history separate for "
            "this launch, `cswap config set run.shareHistory false` for "
            "every launch. On Windows, projects/ is shared either way and "
            "history.jsonl only when symlinks are allowed (Developer Mode, "
            "or an elevated terminal)."
        ),
    )
    parser.add_argument(
        "--require-session",
        action="store_true",
        help=(
            "Refuse to launch when the launch would run plain claude on the "
            "default login (which a later switch could pull out from under "
            "the session) instead of in a session profile: the account is "
            "already the active default login, or no account is given and "
            "the current directory has no mapped account"
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )


_RC_DESCRIPTION = """\
[EXPERIMENTAL] Start Claude Code Remote Control as a stored account: short
for `cswap run NUM|EMAIL -- remote-control`, with the launch rules of
`cswap run`. `rc` and `remote-control` are one command.

  NUM|EMAIL   Account (number or email). Omit to use the current directory's
              mapping (see `cswap map`).
  NAME        Session name, as claude.ai/code shows it. A single argument is
              always the account: with the mapping, use -n.

An option not listed below goes to `claude remote-control` as typed, with the
arguments after it, so the account and the name come first. `--debug` is
cswap's own: claude's is `-d`, or goes after `--`.

Examples:
  cswap rc 2 laptop
  cswap rc -n laptop -w -c
  cswap rc 2 --capacity 4
"""


def _rc_command(verb: str, argv: list[str]) -> None:
    """Handle `cswap rc [NUM|EMAIL] [NAME] [options] [-- <claude args>]`.

    `cswap run` with ``remote-control`` in front of the forwarded arguments,
    under either spelling (``verb``). `claude rc` is the short form of that
    subcommand, and the shortcuts stand for options its help lists (Claude
    Code 2.1.333).

    The parser has no positional and no abbreviation, on purpose. What it
    does not know is forwarded, so a positional would take the value of a
    claude option (``--spawn worktree``) for the account or the name, and an
    abbreviation would take a claude option that starts like one of ours. An
    option claude does not know is claude's to refuse: it prints ``Error:
    Unknown argument`` and exits 1.
    """
    split = argv.index("--") if "--" in argv else len(argv)
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} {verb}",
        usage="%(prog)s [NUM|EMAIL] [NAME] [options] [claude options] [-- claude args]",
        description=_RC_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("-n", "--name", metavar="NAME", help="Same as NAME")
    parser.add_argument(
        "-c",
        "--continue",
        dest="continue_last",
        action="store_true",
        help="Reattach to the session last recorded for this directory",
    )
    parser.add_argument(
        "-w",
        "--worktree",
        action="store_true",
        help="A git worktree per session started on demand (`--spawn worktree`)",
    )
    _add_session_options(parser)
    args, rest = parser.parse_known_args(argv[:split])

    # In front of the first forwarded option: the account, then the name.
    first_option = next(
        (index for index, arg in enumerate(rest) if arg.startswith("-")), len(rest)
    )
    positionals, forwarded = rest[:first_option], rest[first_option:]
    if len(positionals) > 2:
        parser.error(f"unexpected argument: {positionals[2]}")
    if len(positionals) == 2 and args.name is not None:
        parser.error("the name is given twice: as NAME and with -n/--name")
    args.account = positionals[0] if positionals else None
    name = positionals[1] if len(positionals) == 2 else args.name

    claude_args = ["remote-control"]
    if name is not None:
        claude_args += ["--name", name]
    if args.continue_last:
        claude_args.append("--continue")
    if args.worktree:
        claude_args += ["--spawn", "worktree"]
    # Stdout is claude's here as well: see _run_launch.
    with contextlib.redirect_stdout(sys.stderr):
        _run_launch(args, [*claude_args, *forwarded, *argv[split + 1 :]])


def _run_launch(args: argparse.Namespace, tail: list[str]) -> None:
    """Resolve the account for `cswap run` or `cswap rc` and hand the terminal to claude.

    With no account given, the current directory's mapping names it. When
    that resolves to no account, what is left to launch is plain claude on
    the default login, which ``--require-session`` refuses here, as
    ``SessionManager.run`` refuses its same-account fast path.

    Runs with stdout redirected to stderr. Stdout belongs to claude, and a
    caller may be reading it as data (`cswap run 2 -- -p ... --output-format
    stream-json`), so a notice printed there lands in that stream: ahead of
    claude's output when stdout is unbuffered, after it on Windows, where
    cswap stays resident and flushes its buffer at exit. On a POSIX pipe it
    is lost instead, because the exec discards what is still buffered.

    The redirect covers every print on the way to the launch, the session
    bootstrap's included, and rebinds only Python's ``sys.stdout``: claude
    inherits the real stream.
    """
    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        from claude_swap.session import SessionManager

        manager = SessionManager(switcher)

        # share_history goes through as given: None (neither flag) leaves it
        # to run.shareHistory, which SessionManager.run resolves.
        if args.account is not None:
            manager.run(
                args.account,
                tail,
                share=not args.no_share,
                share_history=args.share_history,
                require_session=args.require_session,
            )
            return  # only reachable in tests where exec/exit is mocked

        # No account given: resolve from the current directory's mapping.
        # The mapping names an account and the slot is only where that
        # account sat a moment ago, so the identity goes along: run refuses
        # to launch when the slot holds another account by then.
        slot, email, org_uuid = switcher.account_for_directory(os.getcwd())
        if slot is not None and email is not None:
            manager.run(
                slot,
                tail,
                share=not args.no_share,
                share_history=args.share_history,
                require_session=args.require_session,
                expected_identity=(email, org_uuid),
            )
            return  # only reachable in tests
        if args.require_session:
            reason = (
                f"Mapped account {email} no longer exists"
                if email is not None
                else f"No account is mapped for {os.getcwd()}"
            )
            raise SessionError(
                f"{reason}, so this launch would run plain claude on the "
                "default login rather than in a session profile, which "
                "--require-session refuses. Pass an account (number or "
                "email), or map this directory with `cswap map <NUM|EMAIL>`."
            )
        if email is not None:
            warning(
                f"Mapped account {email} no longer exists — "
                "launching the default account."
            )
        else:
            print(
                dimmed(
                    f"No account mapped for {os.getcwd()} — "
                    "launching the default account."
                )
            )
        manager.exec_default(tail)
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _is_refused_root(switcher: ClaudeAccountSwitcher) -> bool:
    """The state :func:`_guard_root` refuses, as a question rather than an act.

    One rule, two reactions: `--ensure` also has to know about root and its
    contract is to say nothing, so it cannot call the printing guard, and
    re-deriving the rule at its call site would be a second copy of it.
    """
    if sys.platform == "win32":  # no euid; the guard does not apply
        return False
    return os.geteuid() == 0 and not switcher._is_running_in_container()


def _guard_root(switcher: ClaudeAccountSwitcher) -> None:
    """Refuse to run as root outside a container (shared by run/map/unmap)."""
    if _is_refused_root(switcher):
        error("Error: Do not run this script as root (unless running in a container)")
        sys.exit(1)


def _person_at_terminal(args: argparse.Namespace) -> bool:
    """Whether a person is running this command and can answer a system prompt.

    The switcher's ``interactive`` flag: it lets the macOS Keychain migration
    wait for the permission window. False for ``--json`` (a program reads the
    result, even from a terminal) and for the menu bar app (launchd runs it),
    and otherwise true only when stdin and stderr are both terminals: stderr
    carries the notice that says what the window is for.
    """
    if args.json or args.menubar:
        return False
    try:
        return sys.stdin.isatty() and sys.stderr.isatty()
    except (AttributeError, ValueError):  # a closed or replaced stream
        return False


def _map_command(argv: list[str]) -> None:
    """Handle `cswap map [NUM|EMAIL] [PATH]`.

    With no NUM|EMAIL, lists all mappings. Otherwise maps PATH (default: the
    current directory) to the given account. Pre-dispatched before the main
    parser for the same reason as `run` (the main parser's required
    mutually-exclusive group can't hold a positional subcommand).
    """
    parser = argparse.ArgumentParser(
        prog="cswap map",
        description=(
            "Map a stored account to a directory so `cswap run` (with no "
            "account) auto-launches it there. With no arguments, lists all "
            "mappings."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap map 2 ~/work/client-app
  cswap map user@example.com          # map the current directory
  cswap map                           # list all mappings
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account to map (number or email). Omit to list mappings.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="Directory to map (default: current directory)",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        if args.account is None:
            switcher.list_mappings()
            return

        from claude_swap.mappings import MappingStore, normalize_path

        store = MappingStore(switcher.backup_dir)
        account_num, email, org_uuid = switcher.resolve_account(args.account)
        target = args.path or os.getcwd()
        if not os.path.isdir(target):
            warning(f"Warning: {target} is not an existing directory (mapping it anyway)")
        previous = store.get(target)
        store.set(target, email, org_uuid)

        shown = normalize_path(target)
        if previous and previous.get("email") != email:
            prev_email = previous.get("email")
            print(
                f"{accent('Mapped')} {shown} → Account-{account_num} ({email}) "
                f"{muted(f'(was {prev_email})')}"
            )
        else:
            print(f"{accent('Mapped')} {shown} → Account-{account_num} ({email})")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _unmap_command(argv: list[str]) -> None:
    """Handle `cswap unmap [PATH]` — remove a directory→account mapping."""
    parser = argparse.ArgumentParser(
        prog="cswap unmap",
        description="Remove a directory → account mapping (default: current directory).",
    )
    parser.add_argument(
        "path",
        nargs="?",
        metavar="PATH",
        help="Directory to unmap (default: current directory)",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        from claude_swap.mappings import MappingStore, normalize_path

        store = MappingStore(switcher.backup_dir)
        target = args.path or os.getcwd()
        shown = normalize_path(target)
        if store.remove(target):
            print(f"{accent('Unmapped')} {shown}")
        else:
            print(dimmed(f"No mapping for {shown}"))
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


# Longest look-back `cswap tokens --hours` accepts: the ledger keeps eight
# days of history (tokens.RETENTION_S), so asking for more would only
# return the same eight days.
_TOKENS_MAX_HOURS = 192.0


def _tokens_command(argv: list[str]) -> None:
    """Handle `cswap tokens [--hours N] [--limit N] [--json]`.

    Shows how many tokens Claude Code on this computer sent and received,
    totalled per cswap account and listed per prompt. Counts are read from
    Claude Code's local session logs (see tokens.py). Only numbers, model
    names, times and project folder names are shown, never prompt or reply
    text.
    """
    import time

    from claude_swap import tokens

    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} tokens",
        description="Tokens sent and received per prompt, from this computer's Claude Code logs.",
    )
    parser.add_argument(
        "--hours", type=float, default=24.0,
        help=f"look back this many hours (default 24, max {_TOKENS_MAX_HOURS:g})",
    )
    parser.add_argument(
        "--limit", type=int, default=25,
        help="how many recent prompts to list (default 25; 0 shows totals only)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    # Clamp rather than reject: a too-large window just means "everything".
    hours = min(max(args.hours, 0.1), _TOKENS_MAX_HOURS)
    since = time.time() - hours * 3600

    switcher = ClaudeAccountSwitcher()
    ledger = tokens.ledger_for(switcher.backup_dir)
    ledger.refresh(force=True)  # a one-off command: always read the latest
    current = switcher.current_account_number()
    logins = _stored_logins(switcher)

    prompts = ledger.prompts(since, current, logins)
    totals = ledger.totals(since, current, logins)
    # `prompts[-0:]` would be the whole list, so 0 must be handled explicitly.
    listed = prompts[-args.limit:] if args.limit > 0 else []

    if args.json:
        print(json.dumps(_tokens_json(hours, totals, listed), indent=2))
    else:
        _print_tokens_report(hours, totals, listed)


def _stored_logins(switcher: ClaudeAccountSwitcher) -> dict[tuple[str, str], str]:
    """``(accountUuid, organizationUuid)`` -> slot for every stored account.

    Lets the token ledger credit a `cswap run` session to the account it ran
    as (tokens.Ledger._own_login_sessions). Accounts stored without an
    account id are left out; their sessions are credited by the switch log.
    """
    data = switcher._get_sequence_data() or {}
    logins: dict[tuple[str, str], str] = {}
    for slot, record in (data.get("accounts") or {}).items():
        if not isinstance(record, dict):
            continue
        account_uuid = record.get("uuid") or ""
        if account_uuid:
            logins[(account_uuid, record.get("organizationUuid") or "")] = str(slot)
    return logins


def _tokens_json(hours: float, totals: dict, prompts: list) -> dict:
    """The `cswap tokens --json` document. Field names are a contract: add, never rename."""
    return {
        "schemaVersion": 1,
        "hours": hours,
        # The token counts are read from the transcripts. Which account each
        # request is credited to is estimated from cswap's switch log (and,
        # for `cswap run` sessions, the login the session ran under), so it
        # may not match the server's usage figures.
        "accountsEstimated": True,
        # One entry per slot; "?" = unknown. "uncertain*" = sent within a
        # minute after a switch (see tokens.UNCERTAIN_AFTER_SWITCH_S).
        "totals": {
            slot: {
                "sent": row["sent"],
                "received": row["received"],
                "calls": row["calls"],
                "prompts": row["prompts"],
                "cacheRead": row["cache_read"],
                "uncertainCalls": row["uncertain_calls"],
                "uncertainSent": row["uncertain_sent"],
            }
            for slot, row in totals.items()
        },
        "prompts": [
            {
                # When the prompt was sent, in UTC, written like the "ts" of
                # `cswap auto --json`.
                "ts": datetime.fromtimestamp(p.ts, tz=timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
                # The account that served the first request. A switch while
                # the prompt was being answered splits it: see "accounts".
                "account": p.account,
                # {slot: {calls, sent, received}}, one entry per account that
                # paid for any of this prompt's requests (added in schema 1).
                "accounts": p.accounts,
                "project": p.project,
                "calls": p.calls,
                "sent": p.sent,
                "received": p.received,
                "cacheRead": p.cache_read,
                "peakContext": p.peak_context,
                "models": p.models,
            }
            for p in prompts
        ],
    }


def _print_tokens_report(hours: float, totals: dict, prompts: list) -> None:
    """Print `cswap tokens` as two tables: totals per account, then recent prompts."""
    import time

    from claude_swap.tokens import UNCERTAIN_AFTER_SWITCH_S, human, short_model

    print(
        f"Tokens from this computer's Claude Code logs, last {hours:g}h "
        "(sent = input + cache read + cache write; received = output)"
    )

    print(dimmed(
        "Per-account figures are an estimate: each request is credited from cswap's "
        "switch log, and the server's usage reading wins where they disagree."
    ))

    # Totals per account. "cache hit" is the share of sent tokens served from
    # the prompt cache: high is cheap, and a drop after a switch is the cost
    # of starting cold on another account.
    print(f"  {'account':<8} {'sent':>9} {'received':>9} {'prompts':>8} {'calls':>6} {'cache hit':>9}")
    for slot, row in sorted(totals.items()):
        cache_hit_pct = row["cache_read"] / row["sent"] * 100 if row["sent"] else 0.0
        print(
            f"  #{slot:<7} {human(row['sent']):>9} {human(row['received']):>9} "
            f"{row['prompts']:>8} {row['calls']:>6} {cache_hit_pct:>8.0f}%"
        )

    if prompts:
        # One row per prompt, oldest first. "peak ctx" is the largest single
        # request: how big the conversation got while answering it.
        print()
        print(
            f"  {'time':<11} {'acct':<6} {'project':<16} {'model':<10} "
            f"{'calls':>5} {'sent':>8} {'recv':>7} {'peak ctx':>8}"
        )
        for p in prompts:
            when = time.strftime("%m-%d %H:%M", time.localtime(p.ts))
            models = ",".join(short_model(m) for m in p.models)
            # A prompt that a switch split shows every account that paid for
            # it, in order, e.g. "1>2". The totals above already put each
            # request on the right account.
            acct = ">".join(p.accounts) if p.accounts else (p.account or "?")
            print(
                f"  {when:<11} #{acct:<5} {p.project[:16]:<16} "
                f"{models[:10]:<10} {p.calls:>5} {human(p.sent):>8} "
                f"{human(p.received):>7} {human(p.peak_context):>8}"
            )

    # How much of the above rests on Claude Code adopting a switch at once.
    # Requests sent just after a switch may still have used the old login.
    uncertain_calls = sum(row.get("uncertain_calls", 0) for row in totals.values())
    if uncertain_calls:
        uncertain_sent = sum(row.get("uncertain_sent", 0) for row in totals.values())
        print(dimmed(
            f"{uncertain_calls} calls ({human(uncertain_sent)} sent) left within "
            f"{UNCERTAIN_AFTER_SWITCH_S:g}s after a switch. They are credited to the new "
            "account, assuming Claude Code picked up the new login at once."
        ))
    if any(p.split for p in prompts):
        print(dimmed(
            "acct \"1>2\": a switch happened while that prompt was being answered; "
            "each request is credited to the account it was sent on."
        ))
    print(dimmed(
        "Only this computer is visible; claude.ai or other machines on the "
        "same accounts are not."
    ))


def _unclaimed_command(argv: list[str]) -> None:
    """Handle `cswap unclaimed [--purge ID]` — inspect or drop a stash row.

    The stash holds credential bytes a switch or a consume gate could not
    attribute to a slot. Rows normally clear themselves (the next gate pass
    adopts or retires them), but two states need a human: a row whose bytes
    are unreadable until a keychain is unlocked or a mode is fixed, and one
    whose metadata was lost, which no pass can ever adopt. ``--json`` lists
    only bare ids, so without this there is nothing to look at and nothing to
    drop short of hand-editing the manifest.
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} unclaimed",
        description=(
            "List stashed credential entries, or purge one by id. "
            "Purging deletes the bytes — recovery is `cswap login`."
        ),
    )
    parser.add_argument(
        "--purge",
        metavar="ID",
        help="Delete this entry's bytes and manifest row",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        entries = switcher.list_unclaimed_credentials()

        if args.purge:
            if args.purge not in entries:
                error(f"Error: no unclaimed entry {args.purge}")
                sys.exit(1)
            switcher._store._remove_unclaimed_credential(args.purge)
            print(f"{accent('Purged')} {args.purge}")
            return

        if not entries:
            print(dimmed("No unclaimed credential entries"))
            return
        for entry_id, meta in sorted(entries.items()):
            slot = meta.get("configSlot") or "?"
            reason = meta.get("reason") or "orphaned (no manifest row)"
            print(f"{entry_id}  slot {slot}  {reason}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _desktop_command(argv: list[str]) -> None:
    """Handle `cswap desktop [NUM|EMAIL] [--delete]`.

    With an account, opens that account's Claude Desktop window or brings
    it forward; with ``--delete``, deletes the window's data folder instead.
    With none, lists the windows. How a window is started and told apart
    from the others is in ``desktop.py``.
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} desktop",
        description=(
            "[EXPERIMENTAL, macOS and Windows] Open a Claude Desktop window "
            "for a stored account, beside the normal app and the other "
            "accounts' windows. Each window keeps its own sign-in: you sign "
            "in there once. With no account, lists the windows."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap desktop 2                 # open account 2's window, or bring it forward
  cswap desktop user@example.com
  cswap desktop                   # list the windows
  cswap desktop 2 --delete        # delete account 2's desktop folder
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account whose window to open (number, email or alias). Omit "
        "to list the windows.",
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="Delete the account's desktop folder (that window's sign-in and "
        "its list of conversations) instead of opening the window",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)
    if args.delete and args.account is None:
        parser.error("--delete needs an account")

    try:
        from claude_swap import desktop

        if not desktop.supported():
            raise desktop.DesktopError(desktop.UNSUPPORTED)
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        if args.account is None:
            _print_desktop_windows(switcher)
            return

        account_num, email, org_uuid = switcher.resolve_account(args.account)
        folder = desktop.profile_dir(switcher.backup_dir, email, org_uuid)
        label = f"Account-{account_num} ({email})"

        if args.delete:
            if not folder.exists():
                print(dimmed(f"{label} has no Claude Desktop folder"))
                return
            desktop.ensure_closed(folder)
            size_mb = desktop.folder_size(folder) / 1_000_000
            confirm = input(
                f"Delete the Claude Desktop folder of {label} ({size_mb:.0f} "
                "MB)? Its window's sign-in and its list of conversations go "
                "with it. [y/N] "
            )
            if confirm.lower() != "y":
                print(dimmed("Cancelled"))
                return
            try:
                desktop.remove_profile(folder)
            except OSError as e:
                raise desktop.DesktopError(f"Could not delete {folder}: {e}") from e
            print(f"{accent('Deleted')} {folder}")
            return

        result = desktop.open_window(folder)
        if not result.started:
            print(f"The Claude Desktop window of {label} is already open.")
        elif result.folder_unused:
            warning(
                f"Claude Desktop started, but it left {folder} empty: this "
                "version of the app did not use the folder cswap gave it, so "
                "the window is not a separate one. `cswap desktop` does not "
                "work with it."
            )
            sys.exit(1)
        elif result.first_use:
            print(f"{accent('Opened')} a Claude Desktop window for {label}.")
            print(
                f"Sign in there as {email}. cswap does not check which "
                "account a window is signed in to."
            )
            print(muted(
                "If the browser offers to open the app after the sign-in "
                "link, cancel and choose \"Log in with code\": the code "
                "signs in the window you typed your email in."
            ))
        else:
            print(f"{accent('Opened')} the Claude Desktop window of {label}.")
        if result.started and not result.first_use:
            last = switcher.desktop_last_account(account_num)
            if last:
                warning(_desktop_other_account_note(switcher, email, last))
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _desktop_other_account_note(
    switcher: ClaudeAccountSwitcher, email: str, last_account: str
) -> str:
    """The sentence for a window whose last sign-in was another account
    (``last_account`` as ``desktop_last_account`` gives it)."""
    who = (
        "an account cswap does not manage" if last_account == "other"
        else f"Account-{last_account} "
        f"({switcher.account_identity(last_account)['email']})"
    )
    return (
        f"Last signed in as {who}, not {email}. Sign out in that window "
        "and sign in again to change it."
    )


def _print_desktop_windows(switcher: ClaudeAccountSwitcher) -> None:
    """Print the list `cswap desktop` shows with no account."""
    from claude_swap import desktop

    rows, strays = switcher.desktop_windows()
    if not rows:
        print(dimmed("No accounts are managed yet."))
        return
    print(bolded("Claude Desktop windows:"))
    width = max(len(r["email"]) for r in rows)
    for row in rows:
        if not row["used"]:
            state = muted("never opened")
        else:
            state = (
                "unknown" if row["open"] is None
                else "open" if row["open"] else "closed"
            )
            state = f"{state:<8}{row['size'] / 1_000_000:>6.0f} MB"
        print(f"  {row['number']}: {row['email']:<{width}}  {state}")
        if row["last_account"]:
            note = _desktop_other_account_note(
                switcher, row["email"], row["last_account"]
            )
            print(f"     {muted(note)}")
    if any(r["open"] is None for r in rows if r["used"]):
        warning(f"{desktop.cannot_tell()}, so open windows are not marked.")
    if strays:
        root = rows[0]["folder"].parent
        print(muted(
            f"Folders in {root} that are no account's: {', '.join(strays)}"
        ))
    print(muted("Open one with: cswap desktop <NUM|EMAIL>"))


def _swap_command(argv: list[str]) -> None:
    """Handle `cswap swap NUM|EMAIL|ALIAS NUM|EMAIL|ALIAS`.

    Exchanges the two accounts' slot numbers (list order and numeric
    targets). Pre-dispatched before the main parser for the same reason as
    `alias` (the main parser's required mutually-exclusive group can't hold
    a positional subcommand).
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} swap",
        description=(
            "Exchange two accounts' slot numbers, so they trade places in "
            "`cswap list` and as numeric targets. Aliases, backups, and "
            "session history move with their account."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap swap 1 2
  cswap swap dev user@example.com
        """,
    )
    parser.add_argument("first", metavar="NUM|EMAIL|ALIAS", help="One account")
    parser.add_argument("second", metavar="NUM|EMAIL|ALIAS", help="The other account")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        num_a, num_b = switcher.swap_accounts(args.first, args.second)
        print(f"{accent('Swapped')} Account {num_a} and Account {num_b}:")
        data = switcher._get_sequence_data() or {}
        accounts = data.get("accounts", {})
        for num in sorted((num_a, num_b), key=int):
            email = accounts.get(num, {}).get("email", "")
            print(f"  {num}: {email}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _move_command(argv: list[str]) -> None:
    """Handle `cswap move NUM|EMAIL|ALIAS SLOT`.

    Assigns an account to a specific slot number. If the slot is empty the
    account is relocated there (its old slot is freed); if it is occupied the
    two accounts trade places. `swap a b` is exactly `move a <b's slot>`.
    Pre-dispatched before the main parser for the same reason as `alias`.
    """
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} move",
        description=(
            "Assign an account to a slot number. An empty slot relocates the "
            "account there and frees its old slot; an occupied slot swaps the "
            "two. Aliases, backups, and session history move with the account."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap move user@example.com 1   move an account onto shortcut 1
  cswap move dev 1                by alias
  cswap move 2 1                  by number (swaps if slot 1 is taken)
        """,
    )
    parser.add_argument("account", metavar="NUM|EMAIL|ALIAS", help="Account to move")
    parser.add_argument("slot", metavar="SLOT", help="Destination slot number")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        num_src, num_target, swapped = switcher.move_account(args.account, args.slot)
        data = switcher._get_sequence_data() or {}
        accounts = data.get("accounts", {})
        if num_src == num_target:
            email = accounts.get(num_target, {}).get("email", "")
            print(f"{dimmed('Already in')} slot {num_target}: {email}")
        elif swapped:
            print(f"{accent('Swapped')} Account {num_src} and Account {num_target}:")
            for num in sorted((num_src, num_target), key=int):
                email = accounts.get(num, {}).get("email", "")
                print(f"  {num}: {email}")
        else:
            email = accounts.get(num_target, {}).get("email", "")
            print(f"{accent('Moved')} {email} to slot {num_target}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _alias_command(argv: list[str]) -> None:
    """Handle `cswap alias [NUM|EMAIL] [NAME] [--unset]`.

    With no arguments, lists all aliases. Otherwise sets (or, with --unset,
    removes) the alias for the given account. Pre-dispatched before the main
    parser for the same reason as `map` (the main parser's required
    mutually-exclusive group can't hold a positional subcommand).
    """
    parser = argparse.ArgumentParser(
        prog="cswap alias",
        description=(
            "Set, remove, or list a short display alias for an account. "
            "Once set, the alias can be used anywhere an account number or "
            "email is accepted (switch, remove, run, map)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cswap alias 2 dev
  cswap alias user@example.com dev
  cswap alias 2 --unset
  cswap alias                         # list all aliases
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account to alias (number or email). Omit to list aliases.",
    )
    parser.add_argument(
        "alias_name",
        nargs="?",
        metavar="NAME",
        help="Alias to set (letters, digits, ., -, _; not purely numeric).",
    )
    parser.add_argument("--unset", action="store_true", help="Remove the account's alias")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    if args.unset and args.alias_name:
        parser.error("--unset does not take a NAME argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    if args.account is not None and not args.unset and not args.alias_name:
        parser.error("NAME is required (or pass --unset to remove the alias)")

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        if args.account is None:
            rows = switcher.list_aliases()
            if not rows:
                print(dimmed("No aliases set"))
                return
            print(bolded("Aliases:"))
            for num, alias_name, email in rows:
                print(f"  {num}: {alias_name} {muted(f'({email})')}")
            return

        if args.unset:
            account_num = switcher.unset_alias(args.account)
            print(f"{accent('Removed alias')} for Account {account_num}")
        else:
            account_num, normalized = switcher.set_alias(args.account, args.alias_name)
            print(f"{accent('Set alias')} '{normalized}' for Account {account_num}")
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _threshold_command(argv: list[str]) -> None:
    """Handle `cswap threshold [NUM|EMAIL|ALIAS] [PCT] [--unset]`.

    With no arguments, prints the global `autoswitch.threshold` and every
    per-account override. Otherwise sets (or, with --unset, removes) one
    account's own switch-away threshold. Pre-dispatched before the main parser
    for the same reason as `alias`: the main parser's required
    mutually-exclusive group cannot hold a positional subcommand.

    The value is validated inside `set_account_threshold`, before any file is
    touched, so a rejected value leaves `sequence.json` byte-identical.
    """
    parser = argparse.ArgumentParser(
        prog="cswap threshold",
        description=(
            "Set, remove, or list a per-account switch-away threshold. The "
            "per-account value replaces autoswitch.threshold for that account "
            "only, so one shared account can reserve headroom without capping "
            "the whole fleet."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  cswap threshold 2 85
  cswap threshold user@example.com 99.9
  cswap threshold 2 --unset           # back to the global default
  cswap threshold                     # list the global default and overrides

Valid range: {ACCOUNT_THRESHOLD_MIN:g}-{ACCOUNT_THRESHOLD_MAX:g} (percent used).
        """,
    )
    parser.add_argument(
        "account",
        nargs="?",
        metavar="NUM|EMAIL",
        help="Account to set (number, email, or alias). Omit to list.",
    )
    parser.add_argument(
        "threshold",
        nargs="?",
        metavar="PCT",
        help=(
            f"Percent used at which to switch away "
            f"({ACCOUNT_THRESHOLD_MIN:g}-{ACCOUNT_THRESHOLD_MAX:g})."
        ),
    )
    parser.add_argument(
        "--unset", action="store_true", help="Remove the account's override"
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    if args.unset and args.threshold:
        parser.error("--unset does not take a PCT argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL is required with --unset")
    if args.account is not None and not args.unset and args.threshold is None:
        parser.error("PCT is required (or pass --unset to remove the override)")

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)

        if args.account is None:
            _print_threshold_table(switcher)
            return

        switcher.set_account_threshold(
            args.account, None if args.unset else args.threshold
        )
    except ValueError as e:
        # normalize_account_threshold's message; it always names the range.
        error(f"Error: {e}")
        sys.exit(1)
    except ClaudeSwitchError as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(f"\n{dimmed('Operation cancelled')}")
        sys.exit(130)


def _print_threshold_table(switcher: ClaudeAccountSwitcher) -> None:
    """Print the global switch-away threshold and every per-account override.

    The global line is printed unconditionally: an operator reading a list of
    overrides needs to know what the accounts *without* one are using.
    """
    from claude_swap.settings import load_settings

    default = load_settings(switcher.backup_dir).threshold
    print(bolded("Switch-away thresholds:"))
    print(f"  {dimmed('global default')}  {default:g}%")

    rows = sorted(
        (
            (num, policy.threshold)
            for num, policy in switcher.account_policies().items()
            if policy.threshold is not None
        ),
        key=lambda row: (not row[0].isdigit(), int(row[0]) if row[0].isdigit() else 0),
    )
    if not rows:
        print(dimmed("  No per-account overrides set"))
        return
    for num, value in rows:
        print(f"  Account-{num}  {value:g}%")


def _priority_command(argv: list[str]) -> None:
    """Set, clear, or inspect tiers without enabling the strategy implicitly."""
    parser = argparse.ArgumentParser(
        prog="cswap priority",
        description=(
            "Set or list account priority tiers for the optional "
            "priority-consume-first strategy. Higher numbers are used first; "
            "accounts in the same tier are ordered by soonest weekly reset."
        ),
    )
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL|ALIAS")
    parser.add_argument(
        "priority", nargs="?", metavar="TIER",
        help=f"Integer from 0 to {ACCOUNT_PRIORITY_MAX} (default 0)",
    )
    parser.add_argument("--unset", action="store_true", help="Return to priority 0")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    if args.unset and args.priority is not None:
        parser.error("--unset does not take a TIER argument")
    if args.unset and args.account is None:
        parser.error("NUM|EMAIL|ALIAS is required with --unset")
    if args.account is not None and args.priority is None and not args.unset:
        parser.error("TIER is required (or pass --unset)")
    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        _guard_root(switcher)
        if args.account is None:
            print(bolded("Account priorities (higher first; default 0):"))
            for num, policy in switcher.account_policies().items():
                print(f"  Account-{num}  {switcher.account_email(num)}  {policy.priority}")
            print(dimmed("Used only by: cswap auto --strategy priority-consume-first"))
            return
        switcher.set_account_priority(args.account, None if args.unset else args.priority)
    except (ValueError, ClaudeSwitchError) as e:
        error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


def _auto_command(argv: list[str]) -> None:
    """Handle `cswap auto [--once] [--json] [...]`.

    Pre-dispatched before the main parser is built, like `run` (and with the
    same limitation: `auto` must be the first argument). Runs the auto-switch
    engine — a foreground loop by default, or a single evaluate-and-maybe-
    switch tick with --once whose exit code reports the outcome (for cron/
    systemd timers): 0 switched, 1 error, 2 no action needed, 3 blocked
    (no viable target / all accounts exhausted).
    """
    import signal
    import time as _time

    parser = argparse.ArgumentParser(
        prog="cswap auto",
        description=(
            "Automatically switch accounts when the active one nears its "
            "5h/7d rate limit. Runs a foreground polling loop; use --once "
            "for a single tick (cron-friendly)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exit codes with --once:
  0  switched to another account
  1  error (network trouble, lock contention, ...)
  2  no action needed
  3  blocked: wanted to switch but no viable target / all exhausted

Examples:
  cswap auto                       # foreground loop, switch at 90% used
  cswap auto --threshold 80        # switch earlier
  cswap auto --weekly-threshold 97 # let the weekly window run higher before switching
  cswap auto --model Fable         # also switch when the Fable weekly limit is hit
  cswap auto --json                # one JSON event per line (for scripts)
  cswap auto --once; echo $?       # single tick, outcome in exit code
  cswap auto --dry-run             # log decisions, never actually switch

Defaults live in settings.json in the backup root; flags override them.
        """,
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Evaluate once, maybe switch, and exit (exit code = outcome)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit one machine-readable JSON event per line on stdout",
    )
    parser.add_argument(
        "--interval",
        type=float,
        metavar="SECONDS",
        help="Poll interval in loop mode (min 15; default 60)",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        metavar="PCT",
        help=(
            "Switch when the active account's 5h window (or any window, "
            "without a weekly line) reaches this utilization (40-99.9; "
            "default 90)"
        ),
    )
    parser.add_argument(
        "--weekly-threshold",
        type=float,
        metavar="PCT",
        help=(
            "Separate switch line for the 7-day and per-model weekly windows "
            "(50-99.9; default: the threshold). A flag cannot unset a "
            "configured value; use 'cswap config unset'"
        ),
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        metavar="SECONDS",
        help="Minimum time between proactive switches (default 300)",
    )
    parser.add_argument(
        "--model",
        metavar="NAMES",
        help=(
            "Also switch when a per-model weekly limit is hit, not just the "
            "account-wide 5h/7d windows. One name or a comma-separated list "
            "(e.g. Fable, Opus, Sonnet, Haiku, or 'Fable,Opus'), or 'all' "
            "for every per-model window an account reports"
        ),
    )
    parser.add_argument(
        "--include-api-key-accounts",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Allow switching onto managed API-key accounts as a last resort "
            "(they bill per token; default: excluded)"
        ),
    )
    parser.add_argument(
        "--strategy",
        choices=AUTOSWITCH_STRATEGIES,
        default=None,
        help=(
            "Target selection: 'best' (most quota left; default), "
            "'weekly-first' (switch at the threshold like best, onto the "
            "account whose weekly window resets soonest), "
            "'consume-first' (proactively use the account whose weekly window "
            "resets soonest), or 'priority-consume-first' (highest account "
            "priority, then soonest weekly reset; only targets below all switch lines)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and report, but never switch or write state",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args(argv)

    from claude_swap.autoswitch import AutoSwitchEngine, AutoSwitchEvent, pct_label
    from claude_swap.paths import get_claude_settings_path
    from claude_swap.printer import accent, yellowed
    from claude_swap.settings import (
        account_dialog_hint_due,
        load_settings,
        merged_with_cli,
    )

    def jsonl_emit(event: AutoSwitchEvent) -> None:
        print(json.dumps(event.to_json()), flush=True)

    def human_emit(event: AutoSwitchEvent) -> None:
        stamp = _time.strftime("%H:%M:%S")
        line = event.human()
        if event.kind == "switch":
            line = accent(line)
        elif event.kind in ("error", "account-quarantined"):
            line = yellowed(line)
        elif event.kind in ("poll", "no-switch", "sleep"):
            line = dimmed(line)
        print(f"{stamp}  {line}", flush=True)

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        if sys.platform != "win32":
            if os.geteuid() == 0 and not switcher._is_running_in_container():
                error("Error: Do not run this script as root (unless running in a container)")
                sys.exit(1)

        settings = merged_with_cli(load_settings(switcher.backup_dir), args)
        engine = AutoSwitchEngine(
            switcher,
            settings,
            jsonl_emit if args.json else human_emit,
            dry_run=args.dry_run,
        )

        if args.once:
            sys.exit(engine.tick().value)

        # Loop mode: SIGTERM (systemd stop) exits the loop cleanly.
        signal.signal(signal.SIGTERM, lambda *_: engine.stop())
        if not args.json:
            weekly = (
                f", weekly {pct_label(settings.weekly_threshold)}%"
                if settings.weekly_threshold is not None
                else ""
            )
            print(
                dimmed(
                    f"Auto-switch running: threshold {pct_label(settings.threshold)}%"
                    f"{weekly}, every {settings.interval_seconds:.0f}s"
                    f"{' (dry-run)' if args.dry_run else ''} — Ctrl-C to stop"
                )
            )
            # Only here: --json and --once feed scripts and cron logs, and a
            # dry run never changes the login.
            if not args.dry_run and account_dialog_hint_due(
                switcher.backup_dir, get_claude_settings_path()
            ):
                print(
                    muted(
                        "Claude Code may pause open sessions after an account "
                        "switch. For unattended use, run `cswap config set "
                        "claude.disableAccountDialog true` before starting "
                        "Claude Code, or set it to false to hide this note."
                    ),
                    file=sys.stderr,
                )
        sys.exit(engine.run_loop())
    except ClaudeSwitchError as e:
        if args.json:
            print(json.dumps(error_envelope(e)))
        else:
            error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(
            f"\n{dimmed('Auto-switch stopped')}",
            file=sys.stderr if args.json else sys.stdout,
        )
        sys.exit(130)


def _config_command(argv: list[str]) -> None:
    """Handle `cswap config [list|get KEY|set KEY VALUE|unset KEY|path]`.

    Pre-dispatched before the main parser is built, like `run` and `auto`
    (same limitation: `config` must be the first argument). Edits
    settings.json in the backup root (or settings.local.json once someone has
    created it) with strict validation — unlike loading,
    which forgivingly clamps — so a typo'd key or out-of-range value errors
    loudly here instead of silently degrading at `cswap auto` time. `list`
    also names the keys a hand edit left in the file that nothing reads.
    """
    from claude_swap.paths import get_claude_settings_path
    from claude_swap.settings import (
        CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV,
        SETTING_SPECS,
        apply_disable_account_dialog,
        effective_settings,
        format_setting_value,
        load_claude_settings,
        load_usage_settings,
        set_setting,
        setting_spec,
        settings_write_path,
        stored_disable_account_dialog,
        unrecognized_keys,
        unset_setting,
    )

    dialog_key = "claude.disableAccountDialog"

    def apply_account_dialog(root, disable: bool, *, stored_before: bool | None) -> None:
        """Carry claude.disableAccountDialog into Claude Code's settings file.

        Called after cswap's own file has taken the new choice. Claude Code's
        file is written last, and when that fails the key goes back to
        ``stored_before``, what the file cswap writes held (None: nothing).
        So a command that ends in an error changes neither choice, and
        Claude Code's check is never off behind an error message.
        """
        claude_settings = get_claude_settings_path()
        try:
            changed = apply_disable_account_dialog(claude_settings, disable)
        except ConfigError:
            if stored_before is None:
                unset_setting(root, dialog_key)
            else:
                set_setting(root, dialog_key, format_setting_value(stored_before))
            raise
        if not changed:
            return
        where = abbreviate_path(str(claude_settings))
        print(
            muted(
                f"Set {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV}=1 in {where}. Claude "
                "Code sessions started from now on continue after a switch "
                "without asking, which shares the conversation's history "
                "with the account switched to."
                if disable
                else f"Removed {CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV} from {where}. "
                "Claude Code sessions started from now on ask again."
            ),
            file=sys.stderr,
        )

    key_lines = "\n".join(
        f"  {spec.dotted:<34}{spec.help} (default {format_setting_value(spec.default)})"
        for spec in SETTING_SPECS.values()
    )
    parser = argparse.ArgumentParser(
        prog="cswap config",
        description=(
            "Read and edit claude-swap settings (settings.json in the "
            "backup root)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Keys:
{key_lines}

Examples:
  cswap config                              # list effective settings
  cswap config get autoswitch.threshold
  cswap config set autoswitch.threshold 80
  cswap config set autoswitch.weeklyThreshold 97  # own line for the 7d/per-model windows
  cswap config unset autoswitch.threshold   # back to the default
  cswap config path                         # the file `set` writes
        """,
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON to stdout (with list or get)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    sub = parser.add_subparsers(dest="action", metavar="{list,get,set,unset,path}")

    p_list = sub.add_parser("list", help="Show all effective settings (the default)")
    p_get = sub.add_parser("get", help="Print one setting's effective value")
    p_get.add_argument("key", metavar="KEY", help="Dotted key, e.g. autoswitch.threshold")
    for p in (p_list, p_get):
        # SUPPRESS: without it the subparser's False default would clobber a
        # pre-verb `cswap config --json` in the shared namespace.
        p.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit machine-readable JSON to stdout",
        )
    p_set = sub.add_parser("set", help="Validate and persist one setting")
    p_set.add_argument("key", metavar="KEY")
    p_set.add_argument("value", metavar="VALUE")
    p_unset = sub.add_parser("unset", help="Remove one setting (revert to the default)")
    p_unset.add_argument("key", metavar="KEY")
    sub.add_parser(
        "path",
        help="Print the file `set` writes (settings.json, or "
        "settings.local.json once it exists)",
    )

    args = parser.parse_args(argv)
    json_mode = bool(getattr(args, "json", False))
    action = args.action or "list"
    if json_mode and action not in ("list", "get"):
        parser.error("--json can only be used with list or get")

    try:
        switcher = ClaudeAccountSwitcher(debug=args.debug)
        if sys.platform != "win32":
            if os.geteuid() == 0 and not switcher._is_running_in_container():
                error("Error: Do not run this script as root (unless running in a container)")
                sys.exit(1)
        root = switcher.backup_dir

        if action == "path":
            print(settings_write_path(root))
        elif action == "list":
            rows = effective_settings(root)
            ignored = unrecognized_keys(root)
            if json_mode:
                payload = {
                    "schemaVersion": 1,
                    "path": str(settings_write_path(root)),
                    "settings": [
                        {"key": spec.dotted, "value": value, "isSet": is_set}
                        for spec, value, is_set in rows
                    ],
                    "unrecognized": [
                        {"key": item.dotted, "suggestion": item.suggestion}
                        for item in ignored
                    ],
                }
                print(json.dumps(payload, indent=2))
            else:
                key_w = max(len(spec.dotted) for spec, _, _ in rows)
                val_w = max(len(format_setting_value(v)) for _, v, _ in rows)
                for spec, value, is_set in rows:
                    line = f"{spec.dotted:<{key_w}}  {format_setting_value(value):<{val_w}}"
                    print(line if is_set else f"{line}  {dimmed('(default)')}")
                for item in ignored:
                    warning(
                        f"Warning: settings.json: {item.describe()}",
                        file=sys.stderr,
                    )
        elif action == "get":
            spec = setting_spec(args.key)
            value, is_set = next(
                (v, s) for sp, v, s in effective_settings(root) if sp is spec
            )
            if json_mode:
                payload = {
                    "schemaVersion": 1,
                    "key": spec.dotted,
                    "value": value,
                    "isSet": is_set,
                }
                print(json.dumps(payload, indent=2))
            else:
                print(format_setting_value(value))
        elif action == "set":
            dialog_stored = stored_disable_account_dialog(root)
            value = set_setting(root, args.key, args.value)
            if args.key == dialog_key:
                apply_account_dialog(root, value, stored_before=dialog_stored)
            print(f"{args.key} = {format_setting_value(value)}")
            usage = load_usage_settings(root)
            if (
                args.key.startswith("usage.")
                and usage.fable_probe
                and not usage.header_probe
            ):
                # The Fable probe rides on the header probe's request cycle.
                print(
                    muted(
                        "usage.fableProbe does nothing until "
                        "usage.headerProbe is true"
                    ),
                    file=sys.stderr,
                )
        elif action == "unset":
            dialog_before = load_claude_settings(root).disable_account_dialog
            dialog_stored = stored_disable_account_dialog(root)
            if unset_setting(root, args.key):
                spec = setting_spec(args.key)
                value, is_set = next(
                    (v, s) for sp, v, s in effective_settings(root) if sp is spec
                )
                # Only a changed choice reaches Claude Code's file, so an
                # entry someone added by hand is not removed by clearing a
                # key that never asked for it.
                if args.key == dialog_key and value != dialog_before:
                    apply_account_dialog(root, value, stored_before=dialog_stored)
                # With settings.local.json in play, settings.json may still set it.
                now = (
                    f"now {format_setting_value(value)}, from settings.json"
                    if is_set
                    else f"default: {format_setting_value(spec.default)}"
                )
                print(f"{args.key} unset ({now})")
            else:
                spec = setting_spec(args.key)
                from_base = any(s for sp, _, s in effective_settings(root) if sp is spec)
                why = (
                    "is set in settings.json, which this command does not write"
                    if from_base
                    else "is not set"
                )
                print(muted(f"{args.key} {why}; nothing to do"), file=sys.stderr)
    except ClaudeSwitchError as e:
        if json_mode:
            print(json.dumps(error_envelope(e), indent=2))
        else:
            error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print(
            f"\n{dimmed('Operation cancelled')}",
            file=sys.stderr if json_mode else sys.stdout,
        )
        sys.exit(130)


_logger = logging.getLogger("claude-swap")


def _use_native_tls(quiet: bool = False) -> None:
    """Route TLS trust decisions through the OS-native verifier.

    Claude's token endpoint (``platform.claude.com``) serves a Let's Encrypt
    chain. Python's stdlib ``ssl`` uses OpenSSL, which on Windows loads the
    system cert store as a flat set and matches CA certs by *subject name*, so a
    stale, expired duplicate of an intermediate (e.g. an old ``ISRG Root X2``
    left in the user's store) can shadow the valid path and fail verification
    with "certificate has expired" even though the served chain is valid — which
    silently breaks inactive-account token refresh. The OS-native verifiers
    (SChannel on Windows, SecureTransport on macOS) build the chain correctly
    and don't trip on the expired duplicate — the same reason Claude Code (Node,
    with its own bundled roots) is unaffected. ``truststore`` delegates to them.

    Best-effort: on any failure fall back to stdlib ``ssl`` rather than block
    the CLI over a TLS-trust nicety -- but SAY SO, because the fallback is not
    trust-neutral. Measured on macOS, the OS keychains carry 173 unique roots
    against stdlib's 128, and 67 are trusted by the OS and not by stdlib, four
    of them in the system keychain where an administrator installs a corporate
    MITM CA. A swallowed failure can withdraw the exact root the machine was
    configured with, and ``ERROR_NOTES["tls-cert"]`` then sends the user to a
    store nothing is reading.
    """
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception as e:
        if quiet:
            # See `main`: an rc-hook invocation whose contract is silence. The
            # fallback still happened and is still worth knowing about, so it
            # goes to debug rather than nowhere.
            _logger.debug("native TLS trust unavailable (%s: %s)",
                          type(e).__name__, e)
            return
        _logger.warning(
            "native TLS trust unavailable (%s: %s); falling back to stdlib "
            "ssl, which does not read the OS certificate store; a CA trusted "
            "only there will not verify",
            type(e).__name__,
            e,
        )


def _menubar_settings_path():
    from claude_swap.paths import get_backup_root

    return get_backup_root() / "menubar_settings.json"


def _set_menubar_auto_switch(enabled: bool) -> bool:
    """Set the menu bar's auto-switch toggle and return its previous value."""
    from claude_swap.menubar import MenuBarSettings

    path = _menubar_settings_path()
    settings = MenuBarSettings.load(path)
    previous = settings.auto_switch_enabled
    settings.auto_switch_enabled = enabled
    settings.save(path)
    return previous


def _print_menubar_auto_switch(*, suggest_flag: bool) -> None:
    """Say whether the menu bar will switch accounts or only show usage.

    The toggle defaults to off and lives only in the menu, so a service
    installed from a terminal can run for weeks as a display while its owner
    believes it is switching (it only shows when an account hits its limit).
    """
    from claude_swap.menubar import MenuBarSettings

    if MenuBarSettings.load(_menubar_settings_path()).auto_switch_enabled:
        print("  auto-switch: on")
        return
    hint = (
        "turn it on from the menu, or re-run with --auto-switch"
        if suggest_flag
        else "turn it on from the menu, or run `cswap menubar --auto-switch`"
    )
    warning(
        f"  auto-switch: off -- the menu bar shows usage but will not switch "
        f"accounts; {hint}",
        file=sys.stderr,
    )


def _menubar_extra_missing() -> str | None:
    """Why the menu bar cannot run here: the optional extra is not installed.

    Checked before anything touches launchd. A worker that exits on ``import
    rumps`` would give launchd a service that crash-loops at every login, which
    is strictly worse than the import error a foreground run shows.
    """
    import importlib.util

    if importlib.util.find_spec("rumps") is not None:
        return None
    from claude_swap.update_check import _detect_install_method

    method = _detect_install_method()
    if method == "uv":
        remedy = "uv tool install --force 'claude-swap[menubar]'"
    elif method == "pipx":
        remedy = "pipx install --force 'claude-swap[menubar]'"
    else:
        remedy = "pip install 'claude-swap[menubar]'"
    return f"The menu bar needs the 'menubar' extra. Install it with: {remedy}"


def _menubar_foreground(switcher, service_pid: int | None, *, worker: bool) -> int:
    """Run the menu bar in this process: launchd's job, or ``--foreground`` from a shell.

    A second instance beside the service would draw a second icon over the same
    accounts, so a shell run refuses while the service has a pid. launchd's own
    job is that pid, which is what ``worker`` says.
    """
    if not worker and service_pid is not None:
        error(
            f"The menu bar is already running as a service (pid {service_pid}). "
            "Quit it from the menu, or run 'cswap menubar --uninstall-service', "
            "before running it in the foreground."
        )
        return 1
    # menubar is import-safe without the extra; a missing rumps surfaces from
    # run() as a ClaudeSwitchError with the install hint.
    from claude_swap.menubar import run as menubar_run

    return menubar_run(switcher)


def _menubar_start(args) -> int:
    """Handle plain ``cswap menubar``: make the service run, say what happened, return.

    First setup registers the menu bar at login and says so, since a command
    that quietly arranged to run at every login would be a surprise. Later runs
    only make sure the service is up: a quit job is kickstarted, a plist pinning
    an old program is repaired, a running one is left alone and reported.
    """
    from claude_swap import launch_agent
    from claude_swap.menubar import framework_build_warning

    missing = _menubar_extra_missing()
    if missing:
        error(missing)
        return 1
    unsupported = framework_build_warning()
    # Before ensure(): the menu bar reads its toggle once at launch, so a
    # changed value needs the write first and a running service restarted.
    previous = None
    if args.auto_switch is not None:
        previous = _set_menubar_auto_switch(args.auto_switch)
    toggled = previous is not None and previous != args.auto_switch
    try:
        result = launch_agent.ensure(restart=toggled)
    except BaseException:
        # Don't leave the toggle changed with no service behind it.
        if toggled:
            _set_menubar_auto_switch(previous)
        raise

    pid = f" (pid {result['pid']})" if result["pid"] else ""
    action = result["action"]
    if action == "already-running":
        print(f"Menu bar is already running{pid}.")
    elif action == "first-setup":
        print(f"Menu bar started{pid}.")
        print(
            dimmed(
                "  It keeps running after you close this terminal and starts at "
                "login. Settings → Start at login in the menu turns that off; "
                "cswap menubar --uninstall-service removes it."
            )
        )
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stderr_log']}")
    elif action == "restarted":
        why = (
            "to apply the auto-switch setting"
            if toggled
            else "so the service runs the current build"
        )
        print(f"Menu bar restarted{pid} {why}.")
    else:
        print(f"Menu bar started{pid}.")
        if not result["start_at_login"]:
            print(dimmed("  Start at login is off, so this lasts until you log out."))
    if result["switched_off"]:
        # macOS allowed this start; the switch only governs the start at login.
        warning(
            f"  Switched off under {launch_agent.SYSTEM_SETTINGS_HINT}: it runs "
            "now because you asked, but macOS will not start it at login until "
            "you turn that back on.",
            file=sys.stderr,
        )
    _print_menubar_auto_switch(suggest_flag=True)
    if unsupported:
        # Said here too, not only at launch: the service survives reboots and
        # shows nothing, which is the worst version of the bug.
        warning(unsupported, file=sys.stderr)
    return 0


def _menubar_service(args) -> int:
    """Handle ``menubar --install-service|--uninstall-service|--service-status``.

    Split out of the dispatch chain because these three share one import and
    one output shape, and because the menu bar branch below them is a
    non-returning call — folding the service paths inline would leave the
    reader tracing which branches fall through to launching the app.
    """
    from claude_swap import launch_agent

    if args.install_service:
        # Installing a service for a menu bar that this interpreter cannot draw
        # is the worst version of the bug: it survives reboots and shows
        # nothing. Say so here too, not only when the menu bar is launched.
        from claude_swap.menubar import framework_build_warning

        missing = _menubar_extra_missing()
        if missing:
            error(missing)
            return 1
        unsupported = framework_build_warning()
        # Before install(): it restarts a running service, and the menu bar
        # reads its toggle once at launch.
        previous = None
        if args.auto_switch is not None:
            previous = _set_menubar_auto_switch(args.auto_switch)
        try:
            result = launch_agent.install()
        except BaseException:
            # Don't leave the toggle changed with no service behind it.
            if previous is not None and previous != args.auto_switch:
                _set_menubar_auto_switch(previous)
            raise
        print(f"Menu bar service installed ({result['label']}).")
        print(f"  plist: {result['plist']}")
        print(f"  logs:  {result['stderr_log']}")
        _print_menubar_auto_switch(suggest_flag=True)
        for key, old, new in result["profile_changes"]:
            warning(
                f"  now follows {key}={new or '(unset)'} (was {old or '(unset)'}); "
                "the service manages that profile from now on",
                file=sys.stderr,
            )
        print(
            dimmed(
                "It starts at login from now on; plain `cswap menubar` is enough "
                "to start it again. Re-run this after a cswap upgrade to point "
                "launchd at the new build."
            )
        )
        if unsupported:
            # The hint printed above is about upgrades. A reinstall does not
            # restart the service that is already running, so say that here.
            warning(
                unsupported + "\n  Then run: cswap menubar --install-service",
                file=sys.stderr,
            )
        return 0

    if args.uninstall_service:
        result = launch_agent.uninstall()
        if result["was_loaded"] or result["removed"]:
            print("Menu bar service removed.")
            for path in result["removed"]:
                print(dimmed(f"  removed {path}"))
            if result["cleared_override"]:
                print(dimmed("  cleared its switch under Login Items & Extensions"))
        else:
            print("Menu bar service was not installed.")
        if result["bundle_error"]:
            warning(
                f"  the wrapper app could not be removed: {result['bundle_error']}",
                file=sys.stderr,
            )
        return 0

    result = launch_agent.status()
    if not result["configured"] and not result["loaded"]:
        print("Menu bar service is not installed.")
        print(dimmed("Start it with: cswap menubar"))
        return 0
    state = result["state"] or ("loaded" if result["loaded"] else "stopped")
    pid = f" (pid {result['pid']})" if result["pid"] else ""
    print(f"Menu bar service: {state}{pid}")
    print(f"  starts at login: {'yes' if result['start_at_login'] else 'no'}")
    plist = result["plist"] if result["start_at_login"] else result["session_plist"]
    print(f"  plist: {plist or result['plist']}")
    if result["running_build"]:
        print(f"  build: {result['running_build']}")
    if result["stale_build"]:
        warning(
            f"  installed build is {result['installed_build']}; plain "
            "`cswap menubar` restarts it onto that",
            file=sys.stderr,
        )
    _print_menubar_auto_switch(suggest_flag=False)
    if result["switched_off"]:
        warning(
            f"  switched off under {launch_agent.SYSTEM_SETTINGS_HINT}; "
            "macOS will not start it at login until you turn that back on",
            file=sys.stderr,
        )
    if not result["configured"]:
        print(dimmed("launchd still has it loaded, but the plist is gone."))
    return 0


def main() -> None:
    """Main entry point for the CLI."""
    force_utf8_output()
    argv = sys.argv[1:]
    # Quiet for the invocations that promise silence. The failure branch logs
    # a WARNING with no handler configured, so `logging.lastResort` puts it on
    # stderr -- and `pin --ensure` runs from an rc hook before EVERY
    # hand-launched `claude` while `--get_port`/`--get_certdir` print a bare
    # value into `$(...)`. Suppressed, not moved: running it after the dispatch
    # would leave the pin commands themselves on stdlib trust.
    from claude_swap.appearance import pin_invocation_is_script_consumed

    _use_native_tls(quiet=pin_invocation_is_script_consumed(argv))
    try:
        from claude_swap.appearance import cli_should_probe, cli_theme
        # `run` execs a child that takes over the terminal, and `--json`
        # must stay machine-readable — never probe (and emit the OSC query)
        # in either case.
        probe = cli_should_probe(argv, colors_enabled=printer.colors_enabled())
        name = cli_theme(load_ui_settings(paths.get_backup_root()).theme, colors=probe)
        printer.set_theme(name)
    except Exception:
        pass  # theme is cosmetic; never block the CLI on it

    # `run`, `rc` and `auto` keep their dedicated pre-dispatch parsers.
    if argv and argv[0] == "pin":
        _pin_command(argv[1:])
        return
    if argv and argv[0] == "run":
        _run_command(argv[1:])
        return  # only reachable in tests where exec/exit is mocked
    if argv and argv[0] in ("rc", "remote-control"):
        _rc_command(argv[0], argv[1:])
        return  # only reachable in tests where exec/exit is mocked
    if argv and argv[0] == "auto":
        _auto_command(argv[1:])
        return  # only reachable in tests where sys.exit is mocked
    if len(sys.argv) > 1 and sys.argv[1] == "config":
        _config_command(sys.argv[2:])
        return
    if argv and argv[0] == "map":
        _map_command(argv[1:])
        return
    if argv and argv[0] == "unmap":
        _unmap_command(argv[1:])
        return
    if argv and argv[0] == "unclaimed":
        _unclaimed_command(argv[1:])
        return
    if argv and argv[0] == "tokens":
        _tokens_command(argv[1:])
        return
    if argv and argv[0] == "desktop":
        _desktop_command(argv[1:])
        return
    if argv and argv[0] == "alias":
        _alias_command(argv[1:])
        return
    if argv and argv[0] == "threshold":
        _threshold_command(argv[1:])
        return
    if argv and argv[0] == "priority":
        _priority_command(argv[1:])
        return
    if argv and argv[0] == "swap":
        _swap_command(argv[1:])
        return
    if argv and argv[0] == "move":
        _move_command(argv[1:])
        return

    # Bare `cswap` in an interactive terminal opens the TUI dashboard (like
    # lazygit/k9s). TTY-gated on both ends so scripts and pipes keep getting
    # the usage error, and `cswap tui` stays the explicit spelling.
    if not argv and sys.stdout.isatty() and sys.stdin.isatty():
        argv = ["--tui"]

    # Memorable subcommands (`cswap switch <email>`, `cswap list`, `cswap help`, ...)
    # are rewritten to the equivalent flags so the original `--flag` interface
    # keeps working unchanged.
    argv = _translate_subcommand(argv)

    parser = argparse.ArgumentParser(
        prog=_prog_name(),
        usage="%(prog)s <command> [args] [options]",
        description="""Multi-Account Switcher for Claude Code

Commands:
  %(prog)s help                       show this help
  %(prog)s list                       list managed accounts
  %(prog)s status                     show current account
  %(prog)s switch                     rotate to the next account
  %(prog)s switch <num|email>         switch to a specific account
  %(prog)s add                        add the account Claude Code is signed in as
  %(prog)s login                      sign in to another account and add it; the active one stays
  %(prog)s login <num|email>          sign in again as a stored account
  %(prog)s add-token [TOKEN|-]        register a setup-token or API key
  %(prog)s remove <num|email>         remove an account
  %(prog)s disable <num|email>        hold an account out of auto-rotation
  %(prog)s enable <num|email>         return a disabled account to rotation
  %(prog)s threshold <num|email> <pct>  set one account's switch-away point
  %(prog)s threshold <num|email> --unset  clear it (use the global default)
  %(prog)s threshold                  list the global default and overrides
  %(prog)s priority <num|email> <tier>  set priority (higher first; default 0)
  %(prog)s priority                   list account priorities
  %(prog)s run <num|email> [-- ...]   run as an account, this terminal only
  %(prog)s run                        run the current dir's mapped account
  %(prog)s rc <num|email> [name]      Remote Control as an account
  %(prog)s desktop <num|email>        Claude Desktop window for an account (macOS, Windows)
  %(prog)s desktop                    list the Claude Desktop windows
  %(prog)s map <num|email> [path]     map a directory to an account
  %(prog)s map                        list directory mappings
  %(prog)s unmap [path]               remove a directory mapping
  %(prog)s alias <num|email> <name>   set a short alias for an account
  %(prog)s alias <num|email> --unset  remove an account's alias
  %(prog)s alias                      list all aliases
  %(prog)s swap <a> <b>               exchange two accounts' slot numbers
  %(prog)s move <a> <slot>            assign an account to a slot (swaps if taken)
  %(prog)s auto                       auto-switch when nearing rate limits
  %(prog)s config [set KEY VALUE]     show or change settings (settings.json)
  %(prog)s unclaimed [--purge ID]     list or drop stashed credential entries
  %(prog)s tokens [--hours N]         tokens sent/received per prompt (this computer)
  %(prog)s export <path>              export accounts
  %(prog)s import <path>              import accounts
  %(prog)s import-usage <path>        adopt usage another machine read (list --json)
  %(prog)s tui                        interactive dashboard (also: bare %(prog)s)
  %(prog)s watch                      dashboard, opened on the live watch page
  %(prog)s menubar                    macOS menu bar app, kept running by launchd
  %(prog)s menubar --service-status   is it running? does it start at login?
  %(prog)s pin [num|email]            pin Remote Control/artifacts to one account
  %(prog)s pin --clear                unpin
  %(prog)s upgrade                    self-upgrade to latest
  %(prog)s purge                      remove all claude-swap data

Aliases: ls=list  rm=remove  update=upgrade""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Flags combine with subcommands:
  %(prog)s switch --strategy best           # pick the account with most quota left
  %(prog)s switch --strategy next-available # rotate, skipping rate-limited accounts
  %(prog)s switch user@example.com
  %(prog)s list --token-status
  %(prog)s list --usable-first               # who can be used now, then who frees up next
  %(prog)s list --json
  %(prog)s import-usage usage.json --hold 600  # adopt another machine's list --json
  %(prog)s add --slot 3                      # add to a specific slot
  %(prog)s login --email me@example.com      # pre-fill the address on the sign-in page
  %(prog)s login 2 --browser                 # the default browser already holds account 2
  %(prog)s add-token sk-ant-oat01-... --email me@example.com
  %(prog)s run 2 -- --resume                 # forward args after '--' to claude
  %(prog)s auto --once                       # single auto-switch tick (cron-friendly)
  %(prog)s watch --no-mouse                  # clicks stay with the terminal or multiplexer
  %(prog)s config set autoswitch.threshold 80

The original flag spellings (%(prog)s --switch, %(prog)s --list, ...) keep working.
        """,
    )

    # Version and debug flags (outside mutually exclusive group)
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--token-status",
        action="store_true",
        help="Show source-labelled OAuth token diagnostics (use with 'list')",
    )
    parser.add_argument(
        "--usable-first",
        action="store_true",
        help=(
            "Order accounts by when they can be used: usable now first, then "
            "those at a limit by when it resets (use with 'list')"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit machine-readable JSON to stdout (use with 'list', 'status', "
            "or 'switch'). See README 'JSON output for scripting'."
        ),
    )
    parser.add_argument(
        "--strategy",
        choices=["best", "next-available"],
        metavar="{best,next-available}",
        help=(
            "With bare 'switch': pick the target by remaining 5h/7d quota. "
            "'best' jumps to the account with the most headroom; "
            "'next-available' rotates to the next account, skipping any at their limit"
        ),
    )
    parser.add_argument(
        "--model",
        metavar="NAMES",
        help=(
            "With 'switch --strategy': also count these models' per-model "
            "weekly limits when comparing accounts (comma-separated display "
            "names, or 'all'). Defaults to the autoswitch.model setting"
        ),
    )
    parser.add_argument(
        "--slot",
        type=int,
        metavar="NUM",
        help="Specify slot number when adding account (use with 'add' or 'add-token')",
    )
    parser.add_argument(
        "--email",
        metavar="EMAIL",
        help=(
            "Email address for the account. Optional with 'add-token'; "
            "defaults to setup-token-{slot}@token.local (or "
            "api-key-{slot}@token.local for API keys) since these tokens "
            "carry no real email metadata. With 'login', the address to "
            "pre-fill on the sign-in page."
        ),
    )
    parser.add_argument(
        "--sso",
        action="store_true",
        help="Ask Claude Code for an SSO sign-in (use with 'login')",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help=(
            "Let Claude Code open the sign-in in your default browser, which "
            "signs in the account that browser already holds, instead of "
            "printing a link to open yourself (use with 'login')"
        ),
    )
    parser.add_argument(
        "--account",
        metavar="NUM|EMAIL",
        help="Limit export to one account (use with 'export')",
    )
    parser.add_argument(
        "--alias",
        metavar="NAME",
        help="Set a short display alias for the account (use with 'add' or 'login')",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Overwrite existing accounts during import; with 'switch <num|email>', "
            "activate the stored credentials without backing up the current "
            "login first"
        ),
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="With 'remove': remove without asking for confirmation",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Include full ~/.claude.json in export (default: oauthAccount only)",
    )
    parser.add_argument(
        "--hold",
        type=float,
        metavar="SECONDS",
        help=(
            "With 'import-usage': keep this machine from fetching the "
            "imported accounts for this many seconds (0 lifts an earlier hold)"
        ),
    )
    # `cswap menubar` runs the menu bar as a launchd service (launch_agent.py);
    # these pick another operation on that service, so at most one applies.
    service = parser.add_mutually_exclusive_group()
    service.add_argument(
        "--install-service",
        action="store_true",
        help=(
            "With 'menubar': register the menu bar to start at login and "
            "(re)start it now; plain 'cswap menubar' does this on first use (macOS)"
        ),
    )
    service.add_argument(
        "--uninstall-service",
        action="store_true",
        help="With 'menubar': stop the menu bar and remove its LaunchAgent (macOS)",
    )
    service.add_argument(
        "--service-status",
        action="store_true",
        help=(
            "With 'menubar': report whether the menu bar service is installed, "
            "running and set to start at login"
        ),
    )
    service.add_argument(
        "--foreground",
        action="store_true",
        help=(
            "With 'menubar': run the menu bar attached to this terminal instead "
            "of as the background service"
        ),
    )
    parser.add_argument(
        "--auto-switch",
        dest="auto_switch",
        action="store_const",
        const=True,
        default=None,
        help=(
            "With 'menubar' or 'menubar --install-service': turn the menu bar's "
            "auto-switch on (it defaults to off)"
        ),
    )
    parser.add_argument(
        "--no-auto-switch",
        dest="auto_switch",
        action="store_const",
        const=False,
        help=(
            "With 'menubar' or 'menubar --install-service': turn the menu bar's "
            "auto-switch off"
        ),
    )

    parser.add_argument(
        "--no-mouse",
        action="store_true",
        help=(
            "Leave the mouse to the terminal or multiplexer; the dashboard is "
            "keyboard-only (use with 'tui' or 'watch')"
        ),
    )

    # Legacy `--flag` interface. Still fully supported (bare subcommands rewrite
    # into these, see _translate_subcommand), but hidden from --help so the
    # subcommands shown in the description are the one documented interface.
    # The group is not `required` because the "no command" case is handled
    # explicitly below (a required group with every member suppressed prints a
    # broken empty-list error).
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument(
        "--add-account",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--remove-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--disable-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--enable-account",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--list",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--switch",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--switch-to",
        metavar="NUM|EMAIL",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--status",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--purge",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--export",
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--import",
        dest="import_",
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--import-usage",
        metavar="PATH",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--tui",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--watch",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--menubar",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--upgrade",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--add-token",
        metavar="TOKEN|-",
        nargs="?",
        const="",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--login",
        metavar="NUM|EMAIL",
        nargs="?",
        const="",
        help=argparse.SUPPRESS,
    )

    args = parser.parse_args(argv)

    # No action selected: emit a clean, subcommand-oriented message rather than
    # the raw argparse "one of the arguments ... is required" (which would list
    # the now-hidden legacy flags). Value actions can be falsy-but-set
    # (--add-token and --login use const=""), so test those with `is not None`.
    if not (
        args.add_account
        or args.list
        or args.switch
        or args.status
        or args.purge
        or args.tui
        or args.watch
        or args.menubar
        or args.upgrade
        or args.remove_account is not None
        or args.disable_account is not None
        or args.enable_account is not None
        or args.switch_to is not None
        or args.export is not None
        or args.import_ is not None
        or args.import_usage is not None
        or args.add_token is not None
        or args.login is not None
    ):
        parser.error("no command given — try '%(prog)s help'" % {"prog": _prog_name()})

    # An empty value satisfies the guard above (the option *is* set) but matches
    # no truthiness-tested branch of the dispatch chain below, so cswap would
    # fall out of it and exit 0 having done nothing: `cswap export "$DEST"` with
    # an unset DEST must not look like a completed backup. Rejected here, ahead
    # of the modifier guards, so the error names the empty value instead of
    # blaming an --account/--force/--full that was used correctly. --add-token is
    # exempt: its const="" means "prompt me for the token".
    for subcommand, metavar, value in (
        ("remove", "NUM|EMAIL", args.remove_account),
        ("disable", "NUM|EMAIL", args.disable_account),
        ("enable", "NUM|EMAIL", args.enable_account),
        ("switch", "NUM|EMAIL", args.switch_to),
        ("export", "PATH", args.export),
        ("import", "PATH", args.import_),
        ("import-usage", "PATH", args.import_usage),
    ):
        if value is not None and not value:
            parser.error(f"'{subcommand}' requires a non-empty {metavar}")

    if args.token_status and not args.list:
        parser.error("--token-status can only be used with 'list'")

    if args.usable_first and not args.list:
        parser.error("--usable-first can only be used with 'list'")

    if args.json and not (args.list or args.status or args.switch or args.switch_to):
        parser.error("--json can only be used with 'list', 'status', or 'switch'")

    if args.json and args.token_status:
        # Token status is not part of the JSON v1 schema; reject rather than
        # silently ignore it (a future additive field can add it).
        parser.error("--token-status cannot be combined with --json")

    if args.strategy is not None and not args.switch:
        parser.error("--strategy can only be used with bare 'switch'")

    if args.model is not None and args.strategy is None:
        # Meaningless on a direct-target switch or plain rotation — nothing
        # usage-aware reads it there, so reject loudly rather than ignore.
        parser.error(
            "--model can only be used with 'switch --strategy best' or "
            "'switch --strategy next-available'"
        )

    if args.slot is not None and not (args.add_account or args.add_token is not None):
        parser.error("--slot can only be used with 'add' or 'add-token'")

    if args.email is not None and args.add_token is None and args.login is None:
        parser.error("--email can only be used with 'add-token' or 'login'")

    if args.sso and args.login is None:
        parser.error("--sso can only be used with 'login'")

    if args.browser and args.login is None:
        parser.error("--browser can only be used with 'login'")

    if args.account is not None and not args.export:
        parser.error("--account can only be used with 'export'")

    if args.alias is not None and not (args.add_account or args.login is not None):
        parser.error("--alias can only be used with 'add' or 'login'")

    if args.force and not (args.import_ or args.switch_to):
        parser.error("--force can only be used with 'import' or 'switch <num|email>'")

    if args.yes and not args.remove_account:
        parser.error("--yes can only be used with 'remove'")

    if args.full and not args.export:
        parser.error("--full can only be used with 'export'")

    if args.no_mouse and not (args.tui or args.watch):
        parser.error("--no-mouse can only be used with 'tui' or 'watch'")

    if args.hold is not None and args.import_usage is None:
        parser.error("--hold can only be used with 'import-usage'")

    if args.hold is not None and not (math.isfinite(args.hold) and args.hold >= 0):
        parser.error("--hold must be a non-negative number of seconds")

    if (
        args.install_service
        or args.uninstall_service
        or args.service_status
        or args.foreground
    ) and not args.menubar:
        parser.error(
            "--install-service, --uninstall-service, --service-status and "
            "--foreground can only be used with 'menubar'"
        )

    if args.auto_switch is not None and (
        not args.menubar
        or args.uninstall_service
        or args.service_status
        or args.foreground
    ):
        parser.error(
            "--auto-switch/--no-auto-switch can only be used with "
            "'menubar' or 'menubar --install-service'"
        )

    # Self-upgrade runs before switcher init so we don't touch config/keychain
    # just to upgrade the tool itself.
    if args.upgrade:
        from claude_swap.update_check import run_self_upgrade

        try:
            sys.exit(run_self_upgrade())
        except KeyboardInterrupt:
            print(f"\n{dimmed('Upgrade cancelled')}")
            sys.exit(130)

    # Initialize switcher and dispatch under a single error handler so
    # init-time failures (e.g. MigrationError on a backup-dir collision)
    # are presented like every other ClaudeSwitchError: clean stderr line,
    # exit 1, no traceback.
    # JSON-capable commands return a payload; the CLI is the single point that
    # serializes it (so no command writes JSON to stdout itself).
    payload: dict | None = None
    try:
        switcher = ClaudeAccountSwitcher(
            debug=args.debug, interactive=_person_at_terminal(args)
        )

        # Check for root (unless in container) - POSIX only
        if sys.platform != "win32":
            if os.geteuid() == 0 and not switcher._is_running_in_container():
                error("Error: Do not run this script as root (unless running in a container)")
                sys.exit(1)

        if args.add_account:
            switcher.add_account(slot=args.slot, alias=args.alias)
        elif args.add_token is not None:
            switcher.add_account_from_token(
                token=args.add_token,
                email=args.email,
                slot=args.slot,
            )
        elif args.login is not None:
            # A bare `login` carries const="": sign in to another account.
            switcher.login_account(
                args.login or None,
                email=args.email,
                sso=args.sso,
                alias=args.alias,
                open_browser=args.browser,
            )
        elif args.remove_account:
            switcher.remove_account(args.remove_account, assume_yes=args.yes)
        elif args.disable_account is not None:
            switcher.set_account_disabled(args.disable_account, True)
        elif args.enable_account is not None:
            switcher.set_account_disabled(args.enable_account, False)
        elif args.list:
            payload = switcher.list_accounts(
                show_token_status=args.token_status,
                json_output=args.json,
                usable_first=args.usable_first,
            )
        elif args.switch:
            from claude_swap.settings import load_settings, parse_model_names

            # Only the usage-aware strategies read model limits: --model wins;
            # otherwise the persistent autoswitch.model setting applies
            # (announced by switch(), never silently).
            if args.strategy is None:
                models, model_source = (), None
            elif args.model is not None:
                models, model_source = parse_model_names(args.model), "cli"
            else:
                models = parse_model_names(load_settings(switcher.backup_dir).model)
                model_source = "autoswitch.model" if models else None
            payload = switcher.switch(
                strategy=args.strategy,
                json_output=args.json,
                models=models,
                model_source=model_source,
            )
            if payload is not None and models:
                payload["models"] = list(models)
                payload["modelSource"] = model_source
        elif args.switch_to:
            payload = switcher.switch_to(
                args.switch_to, json_output=args.json, force=args.force
            )
        elif args.status:
            payload = switcher.status(json_output=args.json)
        elif args.purge:
            switcher.purge()
            if sys.platform == "darwin":
                # The menu bar's LaunchAgent, wrapper app and logs live outside
                # the directory purge just removed; "all traces" means them too.
                # After purge() so a refused purge leaves the menu bar alone.
                from claude_swap import launch_agent

                try:
                    gone = launch_agent.uninstall(backup_dir=switcher.backup_dir)
                except ClaudeSwitchError as e:
                    warning(f"Menu bar service not removed: {e}", file=sys.stderr)
                else:
                    if gone["was_loaded"] or gone["removed"]:
                        print("Removed the menu bar service, its app bundle and logs.")
        elif args.export:
            from claude_swap.transfer import export_accounts

            export_accounts(switcher, args.export, account=args.account, full=args.full)
        elif args.import_:
            from claude_swap.transfer import import_accounts

            import_accounts(switcher, args.import_, force=args.force)
        elif args.import_usage:
            from claude_swap.transfer import import_usage

            import_usage(switcher, args.import_usage, hold_s=args.hold)
        elif args.tui:
            from claude_swap.tui import run as tui_run

            sys.exit(tui_run(switcher, mouse=not args.no_mouse))
        elif args.watch:
            from claude_swap.tui import run as tui_run

            sys.exit(tui_run(switcher, start="watch", mouse=not args.no_mouse))
        elif args.menubar:
            if sys.platform != "darwin":
                error("The menu bar is only available on macOS.")
                sys.exit(1)
            if args.install_service or args.uninstall_service or args.service_status:
                sys.exit(_menubar_service(args))
            from claude_swap import launch_agent

            # launchd's own job runs the menu bar here (recognised by pid, so a
            # plist from before the --foreground flag still works); everything
            # else asks launchd to run it and returns.
            service_pid = launch_agent.service_pid()
            worker = service_pid is not None and service_pid == os.getpid()
            if args.foreground or worker:
                sys.exit(_menubar_foreground(switcher, service_pid, worker=worker))
            sys.exit(_menubar_start(args))
    except ClaudeSwitchError as e:
        # In JSON mode keep stdout pure JSON: emit the structured error envelope
        # there (exit 1) instead of a red stderr line.
        if args.json:
            print(json.dumps(error_envelope(e), indent=2))
        else:
            error(f"Error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        # Route the cancellation note to stderr in JSON mode so stdout stays
        # parseable (the guarantee covers completion / handled errors, not Ctrl-C).
        print(
            f"\n{dimmed('Operation cancelled')}",
            file=sys.stderr if args.json else sys.stdout,
        )
        sys.exit(130)

    if args.json and payload is not None:
        print(json.dumps(payload, indent=2))

    # Passive update notification (never fails). Skipped after --purge so we
    # don't immediately recreate <backup_root>/cache/update_check.json inside
    # the directory we just deleted. Skipped after --upgrade as a safety guard
    # in case the dispatch is later refactored to fall through. Skipped when
    # `updates.check` is false, so no request goes to PyPI at all.
    if (
        not args.purge
        and not args.upgrade
        and not args.json
        and load_update_settings(paths.get_backup_root()).check
    ):
        from claude_swap.update_check import check_for_update

        msg = check_for_update(__version__)
        if msg:
            print(f"\n{muted(msg)}", file=sys.stderr)


if __name__ == "__main__":
    main()
