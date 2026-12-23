"""`signin.run`: Claude Code's own sign-in, run in a scratch profile.

`claude auth login` is replaced by a fake that records how it was called and
leaves behind what a real sign-in leaves: an `oauthAccount` in the scratch
`.claude.json` and a credential in the scratch store.
"""
import errno
import io
import json
import os
import re
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_swap import locking, macos_keychain, signin
from claude_swap.exceptions import LockError, SignInError
from claude_swap.locking import FileLock
from claude_swap.models import Platform
from claude_swap.session import keychain_service_name

CREDS = json.dumps({"claudeAiOauth": {
    "accessToken": "sk-ant-oat01-NEW", "refreshToken": "rt-new",
    "expiresAt": 99999999999000}})
ACCOUNT = {
    "emailAddress": "b@example.com", "accountUuid": "u-b",
    "organizationUuid": "org-b", "organizationName": "B Org",
}


class FakeClaude:
    """Stands in for ``subprocess.run`` on ``claude auth login``."""

    def __init__(self, *, returncode=0, account=ACCOUNT, credentials=CREDS,
                 raises=None, keychain=None):
        self.returncode = returncode
        self.account = account
        self.credentials = credentials
        self.raises = raises
        self.keychain = keychain
        self.calls = 0

    def __call__(self, command, *, env, cwd):
        self.calls += 1
        self.command, self.env, self.cwd = command, env, cwd
        scratch = Path(env["CLAUDE_CONFIG_DIR"])
        self.leftover_seen = (scratch / "leftover").exists()
        if self.raises is not None:
            raise self.raises
        if self.account is not None:
            (scratch / ".claude.json").write_text(
                json.dumps({"oauthAccount": self.account, "userID": "x"}),
                encoding="utf-8",
            )
        if self.keychain is not None:
            self.keychain.set_password(
                keychain_service_name(env["CLAUDE_CONFIG_DIR"]),
                macos_keychain.keychain_account_name(),
                self.credentials,
            )
        elif self.credentials is not None:
            (scratch / ".credentials.json").write_text(
                self.credentials, encoding="utf-8"
            )
        return SimpleNamespace(returncode=self.returncode)


@pytest.fixture
def backup(tmp_path: Path) -> Path:
    root = tmp_path / "backup"
    root.mkdir()
    return root


def _run(monkeypatch, backup, claude, **kwargs):
    monkeypatch.setattr(signin.shutil, "which", lambda name: "/opt/bin/claude")
    monkeypatch.setattr(signin.subprocess, "run", claude)
    return signin.run(backup, **kwargs)


def test_returns_what_claude_code_stored_and_removes_the_scratch_dir(
    monkeypatch, backup
):
    claude = FakeClaude()

    result = _run(monkeypatch, backup, claude)

    assert result.email == "b@example.com"
    assert result.account_uuid == "u-b"
    assert result.organization_uuid == "org-b"
    assert result.organization_name == "B Org"
    assert result.credentials == CREDS
    # Only the account section is kept: a switch splices that and nothing else.
    assert json.loads(result.config) == {"oauthAccount": ACCOUNT}
    assert claude.command == ["/opt/bin/claude", "auth", "login"]
    assert Path(claude.cwd) == signin.scratch_dir(backup)
    assert not signin.scratch_dir(backup).exists()


def test_a_personal_account_reads_as_an_empty_organization(monkeypatch, backup):
    account = {"emailAddress": "p@example.com", "accountUuid": "u-p",
               "organizationUuid": None}

    result = _run(monkeypatch, backup, FakeClaude(account=account))

    assert (result.organization_uuid, result.organization_name) == ("", "")


def test_the_email_hint_and_sso_flag_are_passed_to_claude_code(monkeypatch, backup):
    claude = FakeClaude()

    _run(monkeypatch, backup, claude, email="b@example.com", sso=True)

    assert claude.command == [
        "/opt/bin/claude", "auth", "login", "--email", "b@example.com", "--sso",
    ]


def test_the_child_environment_points_only_at_the_scratch_dir(monkeypatch, backup):
    """Every variable that would send the login elsewhere, or replace the
    browser sign-in, is gone; unrelated ones (a proxy) are kept."""
    for name in (
        "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_OAUTH_SCOPES", "CLAUDE_CODE_FORCE_WINDOWS_CREDMAN",
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        monkeypatch.setenv(name, "set-by-the-caller")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/somewhere/else")
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", "/somewhere/else")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    claude = FakeClaude()

    _run(monkeypatch, backup, claude)

    scratch = signin.scratch_dir(backup)
    assert claude.env["CLAUDE_CONFIG_DIR"] == str(scratch)
    # Claude Code reads this value as "there is no browser to open".
    assert claude.env["BROWSER"] == "true"
    assert Path(claude.env["ANTHROPIC_CONFIG_DIR"]).parent == scratch
    assert claude.env["HTTPS_PROXY"] == "http://proxy:3128"
    for name in (
        "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_OAUTH_SCOPES", "CLAUDE_CODE_FORCE_WINDOWS_CREDMAN",
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        assert name not in claude.env


@pytest.mark.parametrize("callers_browser", [None, "/opt/bin/my-private-browser"])
def test_asking_for_the_browser_leaves_the_callers_opener_in_charge(
    monkeypatch, backup, callers_browser
):
    if callers_browser is None:
        monkeypatch.delenv("BROWSER", raising=False)
    else:
        monkeypatch.setenv("BROWSER", callers_browser)
    claude = FakeClaude()

    _run(monkeypatch, backup, claude, open_browser=True)

    assert claude.env.get("BROWSER") == callers_browser


def test_a_failed_sign_in_is_an_error_and_leaves_nothing_behind(monkeypatch, backup):
    with pytest.raises(SignInError, match="exit 1"):
        _run(monkeypatch, backup, FakeClaude(returncode=1))

    assert not signin.scratch_dir(backup).exists()


def test_ctrl_c_is_a_cancellation_not_an_error(monkeypatch, backup):
    result = _run(monkeypatch, backup, FakeClaude(raises=KeyboardInterrupt()))

    assert result is None
    assert not signin.scratch_dir(backup).exists()


def test_what_was_printed_comes_out_before_claude_code_writes(monkeypatch, backup):
    """Claude Code writes to the same output, where Python holds what was
    printed in a buffer when the output is not a terminal."""
    order = []

    class Output(io.StringIO):
        def flush(self):
            order.append("flush")

    def claude(command, **kwargs):
        order.append("claude")
        return FakeClaude()(command, **kwargs)

    monkeypatch.setattr(sys, "stdout", Output())
    _run(monkeypatch, backup, claude)

    assert order[:2] == ["flush", "claude"]


def test_a_closed_output_does_not_stop_the_sign_in(monkeypatch, backup):
    """Python sets ``sys.stdout`` to None when it starts with its output
    closed; Claude Code is started all the same."""
    monkeypatch.setattr(sys, "stdout", None)

    result = _run(monkeypatch, backup, FakeClaude())

    assert result.email == "b@example.com"


def test_success_without_a_stored_credential_is_an_error(monkeypatch, backup):
    """Exit 0 is not proof: the credential is read back."""
    with pytest.raises(SignInError, match="stored no subscription login"):
        _run(monkeypatch, backup, FakeClaude(credentials=None))


def test_success_without_a_recorded_account_is_an_error(monkeypatch, backup):
    with pytest.raises(SignInError, match="without recording an account"):
        _run(monkeypatch, backup, FakeClaude(account=None))


def test_a_login_with_no_refresh_token_is_not_accepted(monkeypatch, backup):
    """An inference-only token cannot be refreshed, so it is not a login a
    slot can hold."""
    inference_only = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-X"}})

    with pytest.raises(SignInError, match="stored no subscription login"):
        _run(monkeypatch, backup, FakeClaude(credentials=inference_only))


def test_claude_code_missing_is_reported_before_anything_runs(monkeypatch, backup):
    claude = FakeClaude()
    monkeypatch.setattr(signin.shutil, "which", lambda name: None)
    monkeypatch.setattr(signin.subprocess, "run", claude)

    with pytest.raises(SignInError, match="not found on PATH"):
        signin.run(backup)

    assert claude.calls == 0


@pytest.mark.parametrize(
    "platform, names_menu_bar, names_lsof",
    [
        (Platform.MACOS, True, True),
        (Platform.LINUX, False, True),
        (Platform.WINDOWS, False, False),
    ],
)
def test_a_second_sign_in_is_refused_and_told_where_the_first_one_runs(
    monkeypatch, backup, platform, names_menu_bar, names_lsof
):
    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: platform))
    claude = FakeClaude()
    lock_path = backup / ".signin.lock"
    held = FileLock(lock_path)
    assert held.acquire(timeout=0)
    try:
        with pytest.raises(SignInError, match="in progress") as refused:
            _run(monkeypatch, backup, claude)
    finally:
        held.release()

    message = str(refused.value)
    assert "Ctrl+C" in message
    assert ("menu bar" in message) is names_menu_bar
    assert (f"lsof {shlex.quote(str(lock_path))}" in message) is names_lsof
    assert claude.calls == 0


def test_a_lock_that_cannot_be_taken_is_not_reported_as_another_sign_in(
    monkeypatch, backup
):
    reason = os.strerror(errno.ENOLCK)

    def no_locks(fd):
        raise OSError(errno.ENOLCK, reason)

    monkeypatch.setattr(locking, "_lock_nowait", no_locks)
    claude = FakeClaude()
    with pytest.raises(LockError, match=re.escape(reason)) as raised:
        _run(monkeypatch, backup, claude)

    assert "in progress" not in str(raised.value)
    assert claude.calls == 0


def test_what_a_dead_run_left_behind_is_cleared_before_the_next_one(
    monkeypatch, backup
):
    scratch = signin.scratch_dir(backup)
    scratch.mkdir()
    (scratch / "leftover").write_text("x", encoding="utf-8")
    (scratch / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": "old@example.com"}}),
        encoding="utf-8",
    )
    claude = FakeClaude()

    result = _run(monkeypatch, backup, claude)

    assert claude.leftover_seen is False
    assert result.email == "b@example.com"


def test_a_keychain_item_that_cannot_be_cleared_stops_the_sign_in(
    monkeypatch, backup
):
    claude = FakeClaude()
    monkeypatch.setattr(signin, "delete_macos_keychain_entry", lambda d: False)

    with pytest.raises(SignInError, match="earlier sign-in"):
        _run(monkeypatch, backup, claude)

    assert claude.calls == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="the Keychain is macOS-only")
def test_the_scratch_keychain_item_is_read_and_then_deleted(
    monkeypatch, backup, block_real_keychain
):
    """On macOS the login lands in the Keychain item named after the scratch
    directory. It is what gets read, and it does not outlive the directory."""
    service = keychain_service_name(signin.scratch_dir(backup))
    account = macos_keychain.keychain_account_name()
    block_real_keychain.set_password(service, account, "left by a dead run")
    claude = FakeClaude(keychain=block_real_keychain)

    result = _run(monkeypatch, backup, claude)

    assert result.credentials == CREDS
    assert not block_real_keychain.item_exists(service, account)


@pytest.mark.skipif(sys.platform != "darwin", reason="the Keychain is macOS-only")
def test_an_earlier_sign_ins_keychain_item_is_never_read_back(
    monkeypatch, backup, block_real_keychain
):
    """The item an earlier sign-in left cannot be deleted. The read-back
    takes the item before the credential file, so the sign-in does not
    start."""
    service = keychain_service_name(signin.scratch_dir(backup))
    account = macos_keychain.keychain_account_name()
    block_real_keychain.set_password(service, account, "another account's login")

    def busy(*args, **kwargs):
        raise macos_keychain.KeychainError("busy")

    monkeypatch.setattr(macos_keychain, "delete_password", busy)
    claude = FakeClaude()

    with pytest.raises(SignInError, match="earlier sign-in"):
        _run(monkeypatch, backup, claude)

    assert claude.calls == 0


# -- where the code comes from ----------------------------------------------


def test_a_pipe_can_carry_the_code():
    """A program at the other end can write the code once the link is out."""
    read, write = os.pipe()
    try:
        signin.require_code_input(read)
    finally:
        os.close(read)
        os.close(write)


@pytest.mark.skipif(sys.platform == "win32", reason="no pseudo-terminals on Windows")
def test_a_terminal_can_carry_the_code():
    primary, secondary = os.openpty()
    try:
        signin.require_code_input(secondary)
    finally:
        os.close(primary)
        os.close(secondary)


def test_the_null_device_cannot_carry_the_code():
    """What a coding agent's shell tool gives. On Windows it is ``NUL``,
    which ``isatty`` there reports as a terminal."""
    fd = os.open(os.devnull, os.O_RDONLY)
    try:
        with pytest.raises(SignInError, match="nowhere to paste"):
            signin.require_code_input(fd)
    finally:
        os.close(fd)


def test_a_file_cannot_carry_the_code(tmp_path):
    """The code exists only once the sign-in has started."""
    path = tmp_path / "code.txt"
    path.write_text("code#state\n", encoding="utf-8")
    fd = os.open(path, os.O_RDONLY)
    try:
        with pytest.raises(SignInError, match="--browser"):
            signin.require_code_input(fd)
    finally:
        os.close(fd)


def test_a_closed_input_cannot_carry_the_code():
    read, write = os.pipe()
    os.close(read)
    os.close(write)

    with pytest.raises(SignInError, match="nowhere to paste"):
        signin.require_code_input(read)
