"""macOS Keychain access via the ``security`` CLI.

A small wrapper around the system ``security`` tool for storing generic
passwords, used instead of the third-party ``keyring`` library. Two reasons:

- The macOS hot path no longer needs the ``keyring`` dependency.
- Keychain items are created and read by the same stable ``security`` binary, so
  reads stay silent across upgrades. ``keyring`` (and any in-process
  Security.framework call) anchors the item's access to the *Python interpreter*,
  which ``uv tool upgrade`` rebuilds — at which point macOS can show the "wants to
  use your keychain" prompt. ``security`` never changes, so creator == reader and
  there is no prompt.

The read/write/delete shapes mirror Claude Code's own implementation
(``utils/secureStorage/macOsKeychainStorage.ts``):

- ``set_password`` hex-encodes the value (``-X``) and pipes the command through
  ``security -i`` (stdin) so the secret never appears in process argv, which
  other users of the machine and process monitors can read. A command that
  would overflow ``security -i``'s 4096-byte stdin line buffer cannot go that
  way: the line would be cut mid-argument and the entry corrupted. Such a value
  (a credential of about 2 KB or more, typically one carrying MCP sign-ins) is
  passed in argv. Claude Code's own write has the same fallback: the 2.1.345
  binary carries the message "the credentials exceed the security -i stdin
  limit; using argv". ``fits_stdin`` tells a caller beforehand which way a
  value would go, so one that has another place for it can keep it off the
  command line; the backup store does (see
  ``CredentialStore._backup_fits_keychain``).

  One in-process alternative was tried and dropped. Measured on macOS 27.2.1
  with ad-hoc signed CPython 3.13.5 and 3.15.3:
  ``SecKeychainItemModifyAttributesAndData`` on an item ``security`` created
  returns success, and moves the item into the calling interpreter's own
  partition. The next ``security find-generic-password -w`` then waits on a
  permission dialog (securityd logs ``ACL partition mismatch: client
  apple-tool: ACL ("cdhash:...")``), and Claude Code reads its login the same
  way. Other Security.framework calls were not measured.
- ``get_password`` uses ``find-generic-password ... -w`` and treats exit code 44
  as "not found" (returns ``None``); any *other* non-zero exit raises so callers
  can tell a genuine miss apart from a locked/denied/unavailable Keychain. Exit
  code 44 raises too when the session searches no keychain of the user's, see
  ``_searches_user_keychain``.

Caveat: values must be printable text. ``find-generic-password -w`` prints the
stored data raw only when it is printable; data with non-printable bytes comes
back *hex-encoded*, so a write/read round-trip would not be identity. Fine for
this codebase (credentials are ASCII JSON), but don't reuse this wrapper for
arbitrary binary data. Claude Code's ``-w`` reads share the same constraint.

This module is import-safe on every platform (it only shells out at call time);
its functions are only meaningful on macOS.
"""

from __future__ import annotations

import os
import subprocess

from claude_swap import spawn

# ``security -i`` reads stdin with a 4096-byte fgets() buffer (BUFSIZ on darwin).
# A command line longer than this is truncated mid-argument: it fails to write
# while leaving any previous entry intact (Claude Code #30337). 64 bytes of
# headroom guards against line-terminator accounting differences.
SECURITY_STDIN_LINE_LIMIT = 4096 - 64

_NOT_FOUND_RC = 44  # errSecItemNotFound surfaced by find/delete-generic-password

# Where macOS keeps the keychains that belong to the machine, not to a user.
_SYSTEM_KEYCHAIN_DIRS = ("/Library/Keychains/", "/System/Library/Keychains/")

# Set once the search list was seen to name a user keychain, so a process asks
# at most once in the normal case. The opposite answer is not kept: the caller
# backs off and asks again.
_user_keychain_seen = False

# Bound every ``security`` spawn so a wedged Keychain (a locked login keychain
# prompting for an unlock that never comes on a headless/SSH host) can't hang the
# CLI. 5s, deliberately short: a credential op that has to fall back to the file
# may be followed by a best-effort cleanup spawn, so the per-op budget doubles in
# the worst case. A healthy Keychain answers in well under 100ms.
_TIMEOUT = 5.0

# Pin the absolute path to Apple's system binary rather than resolving via PATH:
# this is a credential tool, so an attacker-controlled ``security`` earlier on
# PATH must not be able to intercept secrets. ``/usr/bin/security`` is present on
# every macOS.
_SECURITY = "/usr/bin/security"


class KeychainError(Exception):
    """A ``security`` invocation failed for a reason other than "not found"."""


class KeychainTimeout(KeychainError):
    """A ``security`` invocation did not finish within its time limit."""


# The exceptions a Keychain operation may raise that callers should treat as
# "Keychain unusable" (→ fall back to file storage) rather than a programming
# bug: a wrapper failure (KeychainError, incl. a converted timeout), a raw
# subprocess timeout, or a missing ``security`` binary (OSError). Catching this
# tuple — never bare ``Exception`` — keeps a real bug loud instead of silently
# routing to the file backend mid-invocation.
KEYCHAIN_ERRORS = (KeychainError, subprocess.TimeoutExpired, OSError)


def keychain_account_name() -> str:
    """Account name for the active-credential Keychain item, mirroring Claude
    Code's ``getUsername()`` (``utils/secureStorage/macOsKeychainHelpers.ts``).

    ``$USER`` first, then the OS username, then a stable final fallback. Matching
    this exactly matters on headless/launchd/cron hosts where ``$USER`` is unset:
    a divergent default (e.g. ``"user"``) would key a *different* Keychain item
    than Claude Code, so the two could not see each other's active credential.
    """
    user = os.environ.get("USER")
    if user:
        return user
    try:
        import pwd  # POSIX-only; the account-name call sites are macOS-only

        return pwd.getpwuid(os.geteuid()).pw_name
    except Exception:
        return "claude-code-user"


def _quote(value: str) -> str:
    """Quote a value for a ``security -i`` stdin command line.

    ``security -i`` re-parses each line shell-style, so wrap the value in double
    quotes and backslash-escape any embedded ``"``/``\\`` (e.g. the active-
    credential service name contains a space).
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _searches_user_keychain() -> bool:
    """Whether this session's keychain search list names a user keychain.

    ``security`` looks only in the keychains on that list. A process that runs
    as the user but outside their login session, such as a job that a root
    LaunchDaemon starts under the user's uid, has only the System keychain on
    it. Every item in the login keychain then answers rc 44, though it exists.

    Any keychain outside the system directories counts, because the login
    keychain can be renamed or replaced. A list that cannot be read is no
    evidence that the keychain is missing, so it counts as well.
    """
    global _user_keychain_seen
    if _user_keychain_seen:
        return True
    try:
        result = spawn.run(
            [_SECURITY, "list-keychains"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return True
    if result.returncode != 0:
        return True
    paths = [line.strip().strip('"') for line in result.stdout.splitlines()]
    _user_keychain_seen = any(
        path and not path.startswith(_SYSTEM_KEYCHAIN_DIRS) for path in paths
    )
    return _user_keychain_seen


def _require_user_keychain() -> None:
    """Raise unless a "not found" answer covers the user's own keychain."""
    if not _searches_user_keychain():
        raise KeychainError(
            "the login keychain is not in this session's keychain search list"
        )


def get_password(
    service: str, account: str, timeout: float | None = None
) -> str | None:
    """Return the stored password, or ``None`` if no such item exists (rc 44).

    Raises :class:`KeychainError` on any other non-zero exit (locked / denied /
    unavailable), or when the session searches no user keychain, and
    :class:`KeychainTimeout` on a timeout, so a genuine miss is not confused
    with a Keychain that could not be asked.

    ``timeout`` replaces the default bound for a read that waits on a person
    (see :func:`claude_swap.migrations.migrate_macos_keyring_to_security`).
    """
    limit = _TIMEOUT if timeout is None else timeout
    try:
        result = spawn.run(
            [_SECURITY, "find-generic-password", "-a", account, "-w", "-s", service],
            capture_output=True,
            text=True,
            timeout=limit,
            rerun_if_signalled=True,
        )
    except subprocess.TimeoutExpired as e:
        raise KeychainTimeout(
            f"security find-generic-password timed out after {limit}s"
        ) from e
    if result.returncode == 0:
        # `-w` prints the value followed by one newline; strip exactly that so
        # values with meaningful leading/trailing whitespace survive intact.
        return result.stdout.removesuffix("\n")
    if result.returncode == _NOT_FOUND_RC:
        _require_user_keychain()
        return None
    raise KeychainError(
        f"security find-generic-password failed (rc={result.returncode}): "
        f"{result.stderr.strip()}"
    )


def item_exists(service: str, account: str) -> bool:
    """Whether a generic-password item exists, without touching its secret.

    Attribute-only lookup (no ``-w``): nothing is decrypted, so this can never
    trigger a Keychain prompt, even for items owned by another app. Returns
    ``True`` only on rc 0; "not found" (rc 44), error exits, a timeout, and a
    missing binary all return ``False``. Deliberately **non-raising**: callers use
    it for cleanup verification, not access decisions, so it must never feed the
    capability cache (a timeout here means "couldn't tell", not "Keychain works").
    """
    try:
        result = spawn.run(
            [_SECURITY, "find-generic-password", "-a", account, "-s", service],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            rerun_if_signalled=True,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


def _stdin_command(service: str, account: str, password: str) -> str | None:
    """The line that hands this value to ``security -i``, or ``None`` when it
    is longer than the tool's line buffer."""
    # `-X` passes the value as hex, avoiding any escaping issues for the secret.
    command = (
        f"add-generic-password -U -a {_quote(account)} -s {_quote(service)} "
        f"-X {password.encode('utf-8').hex()}\n"
    )
    if len(command.encode("utf-8")) > SECURITY_STDIN_LINE_LIMIT:
        return None
    return command


def fits_stdin(service: str, account: str, password: str) -> bool:
    """Whether :func:`set_password` sends this value through ``security -i``
    stdin. ``False`` means it would be passed in argv, which other users of
    the machine can read while the command runs."""
    return _stdin_command(service, account, password) is not None


def set_password(service: str, account: str, password: str) -> None:
    """Create or update a generic-password item (``-U``).

    Sends the value through ``security -i`` stdin when the command fits its
    line buffer (:func:`fits_stdin`) and through argv otherwise. Raises
    :class:`KeychainError` on a non-zero exit and :class:`KeychainTimeout` on a
    timeout.
    """
    command = _stdin_command(service, account, password)
    try:
        if command is not None:
            result = spawn.run(
                [_SECURITY, "-i"],
                input=command,
                capture_output=True,
                text=True,
                timeout=_TIMEOUT,
                rerun_if_signalled=True,
            )
        else:
            # Overflows the stdin line buffer; fall back to argv. Hex in argv is
            # recoverable by a determined observer but defeats naive plaintext-grep
            # rules, and the alternative — silent corruption — is strictly worse.
            result = spawn.run(
                [
                    _SECURITY, "add-generic-password", "-U",
                    "-a", account, "-s", service,
                    "-X", password.encode("utf-8").hex(),
                ],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT,
                rerun_if_signalled=True,
            )
    except subprocess.TimeoutExpired:
        # Not chained: the timeout's own text is the command line, which in
        # the argv branch holds the secret, and a logged traceback prints a
        # chained exception in full.
        raise KeychainTimeout(
            f"security add-generic-password timed out after {_TIMEOUT}s"
        ) from None
    if result.returncode != 0:
        raise KeychainError(
            f"security add-generic-password failed (rc={result.returncode}): "
            f"{result.stderr.strip()}"
        )


def delete_password(service: str, account: str) -> None:
    """Delete a generic-password item. rc 44 (already absent) counts as success.

    Raises :class:`KeychainError` on any other non-zero exit, or when the
    session searches no user keychain, where rc 44 does not show that the item
    is gone. Raises :class:`KeychainTimeout` on a timeout.
    """
    try:
        result = spawn.run(
            [_SECURITY, "delete-generic-password", "-a", account, "-s", service],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            rerun_if_signalled=True,
        )
    except subprocess.TimeoutExpired as e:
        raise KeychainTimeout(
            f"security delete-generic-password timed out after {_TIMEOUT}s"
        ) from e
    if result.returncode == 0:
        return
    if result.returncode == _NOT_FOUND_RC:
        _require_user_keychain()
        return
    raise KeychainError(
        f"security delete-generic-password failed (rc={result.returncode}): "
        f"{result.stderr.strip()}"
    )
