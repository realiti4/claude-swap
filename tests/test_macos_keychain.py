"""Unit tests for the macOS ``security``-CLI wrapper (claude_swap.macos_keychain).

These mock ``subprocess.run`` so they exercise the wrapper's argv/stdin shaping,
hex encoding, and return-code handling without ever invoking the real
``security`` binary. (The autouse ``block_real_keychain`` guard replaces the
module's functions for *other* tests; here we patch ``subprocess`` so the real
function bodies run against a fake process.)
"""

from __future__ import annotations

import subprocess
import traceback
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import macos_keychain

# Every test here drives the *real* wrapper bodies (mocking subprocess) or runs
# against a temp keychain on CI, so opt the whole module out of the in-memory
# Keychain guard that replaces these functions for other tests.
pytestmark = pytest.mark.no_keychain_fake


SYSTEM_KEYCHAIN = '    "/Library/Keychains/System.keychain"\n'
LOGIN_KEYCHAIN = '    "/Users/someone/Library/Keychains/login.keychain-db"\n'


@pytest.fixture(autouse=True)
def _forget_search_list(monkeypatch):
    monkeypatch.setattr(macos_keychain, "_user_keychain_seen", False)


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["security"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _not_found_with_search_list(search_list):
    """A fake ``security`` that finds no item and answers ``list-keychains``
    with ``search_list`` (a completed process, or an exception to raise)."""

    def run(cmd, **_kwargs):
        if cmd[1] != "list-keychains":
            return _completed(44)
        if isinstance(search_list, BaseException):
            raise search_list
        return search_list

    return run


# ---------------------------------------------------------------------------
# get_password
# ---------------------------------------------------------------------------


def test_get_password_returns_value_on_rc0():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0, stdout="the-secret\n")
        assert macos_keychain.get_password("svc", "acct") == "the-secret"
        args = run.call_args.args[0]
        assert args[:2] == ["/usr/bin/security", "find-generic-password"]
        assert "-a" in args and "acct" in args and "svc" in args


def test_get_password_returns_none_only_on_rc44():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(44)
        assert macos_keychain.get_password("svc", "acct") is None


@pytest.mark.parametrize(
    "call",
    [
        lambda: macos_keychain.get_password("svc", "acct"),
        lambda: macos_keychain.delete_password("svc", "acct"),
    ],
    ids=["get", "delete"],
)
class TestNotFoundNeedsAUserKeychain:
    """rc 44 only means "no such item" in a session that searches the user's
    keychain. A job outside the login session searches the System one alone."""

    def test_raises_when_only_the_system_keychain_is_searched(self, call):
        run = _not_found_with_search_list(_completed(0, stdout=SYSTEM_KEYCHAIN))
        with patch("claude_swap.macos_keychain.subprocess.run", side_effect=run):
            with pytest.raises(macos_keychain.KeychainError, match="search list"):
                call()

    @pytest.mark.parametrize(
        "listed",
        [
            LOGIN_KEYCHAIN + SYSTEM_KEYCHAIN,
            '    "/Volumes/Keys/work.keychain-db"\n' + SYSTEM_KEYCHAIN,
        ],
        ids=["login", "custom"],
    )
    def test_is_a_plain_miss_when_a_user_keychain_is_searched(self, call, listed):
        run = _not_found_with_search_list(_completed(0, stdout=listed))
        with patch("claude_swap.macos_keychain.subprocess.run", side_effect=run):
            assert call() is None

    @pytest.mark.parametrize(
        "answer",
        [
            _completed(1, stderr="boom"),
            subprocess.TimeoutExpired(cmd="security", timeout=5),
            OSError("no security"),
        ],
        ids=["error", "timeout", "missing-binary"],
    )
    def test_is_a_plain_miss_when_the_list_cannot_be_read(self, call, answer):
        run = _not_found_with_search_list(answer)
        with patch("claude_swap.macos_keychain.subprocess.run", side_effect=run):
            assert call() is None

    def test_asks_for_the_list_once_while_a_user_keychain_is_there(self, call):
        run = _not_found_with_search_list(_completed(0, stdout=LOGIN_KEYCHAIN))
        with patch("claude_swap.macos_keychain.subprocess.run", side_effect=run) as m:
            call()
            call()
        asked = [c for c in m.call_args_list if c.args[0][1] == "list-keychains"]
        assert len(asked) == 1


def test_get_password_raises_on_other_nonzero():
    # e.g. locked / denied / unavailable — must NOT be masked as "not found".
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(51, stderr="boom")
        with pytest.raises(macos_keychain.KeychainError):
            macos_keychain.get_password("svc", "acct")


def test_get_password_bounds_the_read_with_the_default_timeout():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0, stdout="the-secret\n")
        macos_keychain.get_password("svc", "acct")
        assert run.call_args.kwargs["timeout"] == macos_keychain._TIMEOUT


def test_get_password_timeout_argument_replaces_the_default():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0, stdout="the-secret\n")
        macos_keychain.get_password("svc", "acct", timeout=60.0)
        assert run.call_args.kwargs["timeout"] == 60.0

    expired = subprocess.TimeoutExpired(cmd="security", timeout=60)
    with patch("claude_swap.macos_keychain.subprocess.run", side_effect=expired):
        with pytest.raises(macos_keychain.KeychainTimeout, match="after 60.0s"):
            macos_keychain.get_password("svc", "acct", timeout=60.0)


# ---------------------------------------------------------------------------
# item_exists
# ---------------------------------------------------------------------------


def test_item_exists_true_on_rc0_and_never_requests_secret():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0)
        assert macos_keychain.item_exists("svc", "acct") is True
        args = run.call_args.args[0]
        # Attribute-only lookup: must never pass -w (decrypting could prompt).
        assert "-w" not in args


def test_item_exists_false_on_rc44_and_errors():
    for rc in (44, 51):
        with patch("claude_swap.macos_keychain.subprocess.run") as run:
            run.return_value = _completed(rc)
            assert macos_keychain.item_exists("svc", "acct") is False


# ---------------------------------------------------------------------------
# set_password — stdin (security -i) vs argv fallback
# ---------------------------------------------------------------------------


def test_set_password_small_payload_uses_security_i_stdin():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0)
        macos_keychain.set_password("svc", "acct", "short-secret")

        args = run.call_args.args[0]
        kwargs = run.call_args.kwargs
        assert args == ["/usr/bin/security", "-i"]  # stdin path
        # Secret is NOT in argv; it rides in on stdin as a hex `-X` value.
        assert "short-secret" not in args
        stdin = kwargs["input"]
        assert stdin.startswith("add-generic-password -U")
        assert "-X " + "short-secret".encode().hex() in stdin
        # -a/-s are quoted in the stdin command line.
        assert '-a "acct"' in stdin and '-s "svc"' in stdin


def test_set_password_large_payload_falls_back_to_argv():
    big = "x" * macos_keychain.SECURITY_STDIN_LINE_LIMIT  # hex doubles the length
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0)
        macos_keychain.set_password("svc", "acct", big)

        args = run.call_args.args[0]
        assert args[:3] == ["/usr/bin/security", "add-generic-password", "-U"]  # argv path
        assert "input" not in run.call_args.kwargs  # not via stdin
        # Hex value passed as a raw list element (no shell, no quoting).
        assert big.encode().hex() in args
        assert "acct" in args and "svc" in args


def _longest_stdin_value(service: str, account: str) -> str:
    """The longest value whose command still fits ``security -i``'s line buffer."""
    frame = f'add-generic-password -U -a "{account}" -s "{service}" -X \n'
    return "x" * ((macos_keychain.SECURITY_STDIN_LINE_LIMIT - len(frame)) // 2)


def test_fits_stdin_ends_exactly_where_set_password_turns_to_argv():
    service, account = "claude-swap", "account-1-a@example.com"
    longest = _longest_stdin_value(service, account)
    assert macos_keychain.fits_stdin(service, account, longest)
    assert not macos_keychain.fits_stdin(service, account, longest + "x")

    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0)
        macos_keychain.set_password(service, account, longest)
        assert run.call_args.args[0] == ["/usr/bin/security", "-i"]
        macos_keychain.set_password(service, account, longest + "x")
        assert run.call_args.args[0][:2] == ["/usr/bin/security", "add-generic-password"]


def test_fits_stdin_counts_the_account_and_the_encoded_bytes():
    service, account = "claude-swap", "account-1-a@example.com"
    longest = _longest_stdin_value(service, account)
    # A longer account name leaves less room on the line.
    assert not macos_keychain.fits_stdin(service, account + "-longer", longest)
    # One character, two UTF-8 bytes, four hex digits.
    assert not macos_keychain.fits_stdin(service, account, longest[:-1] + "é")


def test_set_password_raises_on_nonzero():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(45, stderr="nope")
        with pytest.raises(macos_keychain.KeychainError):
            macos_keychain.set_password("svc", "acct", "secret")


def test_set_get_roundtrip_hex_is_decodable():
    # The hex written on set must decode back to the original UTF-8 secret.
    secret = 'token-with "quotes" and \\ backslash and é'
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _completed(0)

    with patch("claude_swap.macos_keychain.subprocess.run", side_effect=fake_run):
        macos_keychain.set_password("svc", "acct", secret)
    stdin = captured["kwargs"]["input"]
    hex_token = stdin.split("-X ", 1)[1].strip()
    assert bytes.fromhex(hex_token).decode("utf-8") == secret


# ---------------------------------------------------------------------------
# delete_password
# ---------------------------------------------------------------------------


def test_delete_password_rc0_and_rc44_are_success():
    for rc in (0, 44):
        with patch("claude_swap.macos_keychain.subprocess.run") as run:
            run.return_value = _completed(rc)
            macos_keychain.delete_password("svc", "acct")  # no raise


def test_delete_password_raises_on_other_nonzero():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(51, stderr="locked")
        with pytest.raises(macos_keychain.KeychainError):
            macos_keychain.delete_password("svc", "acct")


# ---------------------------------------------------------------------------
# timeouts — a wedged Keychain must surface as KeychainError, never a hang
# ---------------------------------------------------------------------------


def test_calls_pass_timeout_to_subprocess():
    with patch("claude_swap.macos_keychain.subprocess.run") as run:
        run.return_value = _completed(0, stdout="x\n")
        macos_keychain.get_password("svc", "acct")
        assert run.call_args.kwargs.get("timeout") == macos_keychain._TIMEOUT


@pytest.mark.parametrize("fn,args", [
    ("get_password", ("svc", "acct")),
    ("set_password", ("svc", "acct", "secret")),
    ("delete_password", ("svc", "acct")),
])
def test_timeout_becomes_keychain_error(fn, args):
    timeout = subprocess.TimeoutExpired(cmd="security", timeout=5)
    with patch("claude_swap.macos_keychain.subprocess.run", side_effect=timeout):
        # KeychainTimeout is a KeychainError, so the file-fallback handlers that
        # catch KEYCHAIN_ERRORS keep treating a timeout as "Keychain unusable".
        with pytest.raises(macos_keychain.KeychainTimeout) as raised:
            getattr(macos_keychain, fn)(*args)
    assert isinstance(raised.value, macos_keychain.KeychainError)


def test_set_password_timeout_keeps_the_command_line_out_of_a_traceback():
    # The argv branch: the command line that timed out holds the secret as hex.
    big = "x" * macos_keychain.SECURITY_STDIN_LINE_LIMIT

    def timed_out(args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args, timeout=5)

    with patch("claude_swap.macos_keychain.subprocess.run", side_effect=timed_out):
        with pytest.raises(macos_keychain.KeychainTimeout) as raised:
            macos_keychain.set_password("svc", "acct", big)
    rendered = "".join(traceback.format_exception(raised.value))
    assert "timed out after" in rendered
    assert big.encode().hex() not in rendered


def test_item_exists_stays_false_on_timeout_and_missing_binary():
    # item_exists must never raise (it feeds cleanup, not the capability cache).
    timeout = subprocess.TimeoutExpired(cmd="security", timeout=5)
    with patch("claude_swap.macos_keychain.subprocess.run", side_effect=timeout):
        assert macos_keychain.item_exists("svc", "acct") is False
    with patch("claude_swap.macos_keychain.subprocess.run", side_effect=FileNotFoundError):
        assert macos_keychain.item_exists("svc", "acct") is False


# ---------------------------------------------------------------------------
# keychain_account_name — mirror Claude Code's getUsername()
# ---------------------------------------------------------------------------


def test_keychain_account_name_prefers_user_env(monkeypatch):
    monkeypatch.setenv("USER", "alice")
    assert macos_keychain.keychain_account_name() == "alice"


def test_keychain_account_name_no_user_env_avoids_legacy_default(monkeypatch):
    # The old active-store default was the bare string "user", which mismatches
    # Claude Code's OS-username on headless hosts ($USER unset). The shared helper
    # must fall back to the OS username / "claude-code-user", never "user".
    monkeypatch.delenv("USER", raising=False)
    name = macos_keychain.keychain_account_name()
    assert name and name != "user"


# The real-Keychain round-trip test lives in test_macos_keychain_contract.py,
# next to the `tmp_keychain` fixture it depends on.
