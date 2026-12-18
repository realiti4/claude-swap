"""Sign in to an account through Claude Code, in a scratch profile.

``cswap login`` adds or renews an account without touching the login Claude
Code is using. cswap does not speak OAuth for this: it runs the installed
``claude auth login`` with ``CLAUDE_CONFIG_DIR`` pointing at a scratch
directory, the person finishes the sign-in in Claude Code's own prompt, and
this module reads back what Claude Code stored there and removes the
directory. Which slot the login belongs in is the switcher's decision
(``ClaudeAccountSwitcher.login_account``).

What the scratch directory does and does not isolate, read from the Claude
Code 2.1.332 binary:

- The config file (``<dir>/.claude.json``), the plaintext credential file
  (``<dir>/.credentials.json``) and, on macOS, the Keychain item
  (``Claude Code-credentials-<hash of the directory>``) follow
  ``CLAUDE_CONFIG_DIR``. Session mode relies on the same thing.
- ``CLAUDE_SECURESTORAGE_CONFIG_DIR``, when defined, replaces the directory
  for the credential store alone, and Claude Code exports it to the shells it
  starts. Left in place it would send the new login to the live store, so it
  is removed from the child's environment.
- The sign-in's logout step deletes a credential Claude Code created in the
  Anthropic profile store (``ANTHROPIC_CONFIG_DIR``, else
  ``$XDG_CONFIG_HOME/anthropic``, else ``~/.config/anthropic``), which the
  config directory does not move. That variable is pointed into the scratch
  directory.
- ``claude auth login`` does not revoke the login it replaces; ``claude auth
  logout`` and ``/logout`` do. Cleanup therefore deletes the directory and its
  Keychain item and never logs out, which would revoke the login just read.
- With ``CLAUDE_CODE_OAUTH_REFRESH_TOKEN`` set, ``claude auth login`` spends
  that token instead of opening the browser. It is removed, together with the
  variables that bypass account sign-in altogether.
- On Windows, ``CLAUDE_CODE_FORCE_WINDOWS_CREDMAN=1`` stores the login in the
  Credential Manager instead of ``.credentials.json``, which is where it is
  read back from. It is removed; the cached feature flag that turns the same
  storage on lives in the config file, and a new directory has none.

``claude auth login`` prints a link, opens the browser and accepts the code
pasted back, so the child inherits the terminal. It runs from inside the
scratch directory so that no project settings apply. Its exit status is not
proof of a stored login: the credential is read back, and a missing one is an
error.

The browser is not opened unless the caller asks for it. A browser that
already holds a claude.ai session completes the sign-in as that account
without asking, and ``--email`` does not change which account that is
(observed with Claude Code 2.1.332 and Safari, 2026-11-29), so opening it
unasked returns the wrong account whenever another one was wanted. The person
opens the printed link where the right account can sign in, a private window
for instance, and pastes back the code the page shows. Claude Code 2.1.332
starts the browser with the ``browser`` setting, else ``$BROWSER``, else
``open``, and reads ``BROWSER=true`` as there being no browser; that value is
what keeps it from opening one. Only the macOS build was read for this.

Without the browser, the pasted code is the only way the sign-in can finish.
The printed link is the one whose page shows a code; the link that hands the
sign-in back to Claude Code by itself goes to the browser, which is not
opened. Claude Code reads the code as a line from standard input whether or
not that is a terminal, and when it is not a terminal it goes on waiting
after the input has ended, for the browser to answer (read from the Linux
build of Claude Code 2.1.337, and observed with it). Standard input that is
closed, the null device or a file would therefore leave the sign-in waiting
forever, so ``require_code_input`` refuses it before anything starts. A pipe
is let through: a program at its other end can write the code.

One sign-in runs at a time. The scratch directory has a fixed path, which
fixes the name of its Keychain item, so a run that died half-way is cleaned
up by the next one. A sign-in does not start until both are gone: the
read-back takes the Keychain item before the credential file, so an item
left by an earlier sign-in could be returned as this one's login.

This module must not import ``switcher``.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from claude_swap import oauth
from claude_swap import proxy as network_proxy
from claude_swap.exceptions import SignInError
from claude_swap.locking import FileLock
from claude_swap.models import Platform
from claude_swap.session import (
    AUTH_OVERRIDE_ENV_VARS,
    delete_macos_keychain_entry,
    read_config_dir_credentials,
)

SCRATCH_DIR_NAME = "signin"

# Removed from the child's environment on top of AUTH_OVERRIDE_ENV_VARS; the
# module docstring says why for each.
_SIGN_IN_ENV_DROPPED = (
    "CLAUDE_SECURESTORAGE_CONFIG_DIR",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_OAUTH_SCOPES",
    "CLAUDE_CODE_FORCE_WINDOWS_CREDMAN",
)


@dataclass(frozen=True)
class SignIn:
    """What Claude Code stored for one completed sign-in."""

    email: str
    organization_uuid: str
    organization_name: str
    account_uuid: str
    #: The credential JSON exactly as Claude Code wrote it.
    credentials: str
    #: ``{"oauthAccount": ...}`` as JSON: the part of ``.claude.json`` a slot
    #: keeps and a switch splices back.
    config: str


def scratch_dir(backup_dir: Path) -> Path:
    """The directory a sign-in runs in. It exists only while one is running."""
    return backup_dir / SCRATCH_DIR_NAME


def sign_in_env(
    scratch: Path,
    open_browser: bool = False,
    proxy_url: str | None = None,
) -> dict[str, str]:
    """The environment ``claude auth login`` gets for a scratch sign-in.

    With ``open_browser`` the caller's own ``BROWSER``, if any, is left to
    choose what opens the link.
    """
    dropped = set(AUTH_OVERRIDE_ENV_VARS) | set(_SIGN_IN_ENV_DROPPED)
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env["CLAUDE_CONFIG_DIR"] = str(scratch)
    env["ANTHROPIC_CONFIG_DIR"] = str(scratch / "anthropic")
    if not open_browser:
        env["BROWSER"] = "true"
    if proxy_url:
        network_proxy.proxy_environment(
            env, network_proxy.local_proxy_url(proxy_url)
        )
    return env


def sign_in_command(claude_bin: str, email: str | None, sso: bool) -> list[str]:
    """``claude auth login`` with the account hint and SSO flag passed on.

    ``--email`` only pre-fills the address on the sign-in page; the account
    that comes back is whatever the browser signs in.
    """
    command = [claude_bin, "auth", "login"]
    if email:
        command += ["--email", email]
    if sso:
        command.append("--sso")
    return command


def require_code_input(fd: int = 0) -> None:
    """Refuse a sign-in whose code has no way in.

    Call it for a sign-in without the browser: the code pasted on standard
    input is then the only way it can finish (see the module docstring).
    ``fd`` is the descriptor Claude Code inherits, not ``sys.stdin``, which a
    caller may have swapped: the TUI does.

    Raises:
        SignInError: ``fd`` is not a terminal, a pipe or a socket, so
            nothing can write the code into it.
    """
    if not _can_carry_code(fd):
        raise SignInError(
            "There is nowhere to paste the sign-in code: standard input is "
            "not a terminal or a pipe. Run cswap login in a terminal, or add "
            "--browser to finish in the default browser (one already logged "
            "in to claude.ai signs in that account)."
        )


def run(
    backup_dir: Path,
    *,
    email: str | None = None,
    sso: bool = False,
    open_browser: bool = False,
    proxy_url: str | None = None,
) -> SignIn | None:
    """Run one sign-in and return what it stored; ``None`` when cancelled.

    ``open_browser`` lets Claude Code open the sign-in link itself. Without
    it the person opens the printed link.

    Raises:
        SignInError: Claude Code is missing, another sign-in is running, the
            sign-in failed, or it left no usable login behind.
        LockError: The sign-in lock could not be taken for another reason;
            it names the file and the reason.
    """
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise SignInError(
            "'claude' was not found on PATH. Install Claude Code first."
        )
    lock_path = backup_dir / ".signin.lock"
    lock = FileLock(lock_path)
    if not lock.acquire(timeout=0):
        raise SignInError(_in_progress_message(lock_path))
    scratch = scratch_dir(backup_dir)
    try:
        if not _remove_scratch(scratch):
            raise SignInError(
                "Could not clear what an earlier sign-in left behind: the "
                f"directory {scratch} or, on macOS, its Keychain item. A "
                "locked or busy Keychain is the usual cause. Retry, and "
                "remove the directory if it is still there."
            )
        scratch.mkdir(mode=0o700, parents=True)
        # Claude Code writes to the same output. When that is not a terminal,
        # Python holds what the caller printed in a buffer, which would come
        # out after Claude Code's lines, or not at all if the run is killed.
        # A process started with its output closed has no sys.stdout.
        if sys.stdout is not None:
            sys.stdout.flush()
        try:
            returncode = subprocess.run(
                sign_in_command(claude_bin, email, sso),
                env=sign_in_env(scratch, open_browser, proxy_url),
                cwd=scratch,
            ).returncode
        except KeyboardInterrupt:
            return None
        if returncode != 0:
            raise SignInError(
                f"Claude Code's sign-in did not complete (exit {returncode}). "
                "Nothing was changed."
            )
        return _read_sign_in(scratch)
    finally:
        _remove_scratch(scratch)
        lock.release()


def _in_progress_message(lock_path: Path) -> str:
    """Where the sign-in that holds the lock can be finished or cancelled.

    The lock is released when the process holding it ends, so a held lock is
    a ``cswap login`` still waiting for its code in some terminal: on macOS
    the menu bar's sign-in item opens one, and the TUI's runs in its own.
    Ctrl+C there stops cswap and Claude Code's sign-in together. ``lsof``
    names the process that has the lock file open; Windows has no
    equivalent to point to.
    """
    platform = Platform.detect()
    where = "the terminal it runs in"
    if platform == Platform.MACOS:
        where += " (one started from the menu bar runs in the window it opened)"
    message = (
        f"Another cswap login is in progress. Finish it, or press Ctrl+C in "
        f"{where}."
    )
    if platform != Platform.WINDOWS:
        message += f" To find it: lsof {shlex.quote(str(lock_path))}"
    return message


def _read_sign_in(scratch: Path) -> SignIn:
    """The identity and credential Claude Code left in the scratch directory."""
    try:
        config = json.loads((scratch / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = None
    account = config.get("oauthAccount") if isinstance(config, dict) else None
    email = account.get("emailAddress") if isinstance(account, dict) else None
    if not email:
        raise SignInError(
            "Claude Code finished the sign-in without recording an account. "
            "Nothing was changed."
        )
    # The exact string exported as CLAUDE_CONFIG_DIR: the Keychain item's name
    # is a hash of it.
    credentials = read_config_dir_credentials(str(scratch), strict_keychain=True)
    tokens = oauth.extract_oauth_data(credentials) if credentials else None
    if not tokens or not tokens.get("accessToken") or not tokens.get("refreshToken"):
        raise SignInError(
            f"Claude Code finished the sign-in for {email} but stored no "
            "subscription login (a Console sign-in stores an API key instead). "
            "Nothing was changed."
        )
    return SignIn(
        email=email,
        organization_uuid=account.get("organizationUuid") or "",
        organization_name=account.get("organizationName") or "",
        account_uuid=account.get("accountUuid") or "",
        credentials=credentials,
        config=json.dumps({"oauthAccount": account}),
    )


def _remove_scratch(scratch: Path) -> bool:
    """Delete the scratch directory and its Keychain item, if either exists.

    ``False`` when one of them may still be there.
    """
    item_gone = delete_macos_keychain_entry(scratch)
    shutil.rmtree(scratch, ignore_errors=True)
    return item_gone and not scratch.exists()


def _can_carry_code(fd: int) -> bool:
    """Whether a person or a program can still write into ``fd``.

    A terminal, a pipe or a socket can. A closed descriptor, the null device
    and a file cannot: the code exists only once the sign-in has started.
    """
    try:
        if _is_terminal(fd):
            return True
        mode = os.fstat(fd).st_mode
    except (OSError, ValueError):
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)


def _is_terminal(fd: int) -> bool:
    """Whether ``fd`` is a terminal.

    On Windows ``isatty`` is true for every character device, the null
    device ``NUL`` included, so the console is asked instead.
    """
    if os.name != "nt":
        return os.isatty(fd)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleMode.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    mode = wintypes.DWORD()
    return bool(
        kernel32.GetConsoleMode(msvcrt.get_osfhandle(fd), ctypes.byref(mode))
    )
