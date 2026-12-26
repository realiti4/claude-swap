"""The post-switch note says how many running sessions may need a restart."""
import json
import logging
import os

import pytest

from claude_swap.process_detection import ClaudeSession
from claude_swap.switcher import ClaudeAccountSwitcher


@pytest.mark.parametrize("backend", ["keychain", "file"])
@pytest.mark.parametrize("kinds,named", [
    ([], 0),
    (["bg", "daemon", "daemon-worker"], 0),
    (["interactive", "bg", "bg"], 1),
    (["interactive", ""], 2),
])
def test_switch_followup_names_only_the_sessions_that_can_read_it(
    backend, kinds, named, monkeypatch, capsys,
):
    """A bg or daemon session has no banner to show the symptom, so it is not
    counted. The filter excludes those rather than matching "interactive", so
    an unknown kind still counts."""
    s = ClaudeAccountSwitcher.__new__(ClaudeAccountSwitcher)
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_last_active_credentials_backend", backend,
    )
    sessions = [
        ClaudeSession(pid=0, session_id="", cwd="", started_at=0,
                      kind=k, entrypoint="cli")
        for k in kinds
    ]
    monkeypatch.setattr("claude_swap.switcher.list_sessions", lambda: sessions)

    s._print_switch_followup()
    out = capsys.readouterr().out

    plural = "" if named == 1 else "s"
    assert (f"{named} Claude session{plural}" in out) is bool(named), (
        f"backend={backend} kinds={kinds}: got {out!r}"
    )
    assert ("Not logged in" in out) is bool(named), (
        f"the caveat must name the symptom it clears: {out!r}"
    )


def test_a_failed_session_scan_does_not_undo_a_committed_switch(monkeypatch, capsys):
    """A raise here would report a finished switch as failed. Reachable:
    ``Path.home()`` raises with no HOME and no passwd entry."""
    s = ClaudeAccountSwitcher.__new__(ClaudeAccountSwitcher)
    s._logger = logging.getLogger("test-switch-followup")
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_last_active_credentials_backend", "file",
    )

    def boom():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr("claude_swap.switcher.list_sessions", boom)

    s._print_switch_followup()   # must not raise

    out = capsys.readouterr().out
    assert "no restart needed" in out and "already running" not in out, (
        f"a failed scan must leave the switch reported as done: {out!r}"
    )


def test_an_unreadable_session_record_is_not_counted(temp_home, monkeypatch, capsys):
    """Ended processes can leave empty records behind, which are not running
    sessions."""
    s = ClaudeAccountSwitcher.__new__(ClaudeAccountSwitcher)
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_last_active_credentials_backend", "file",
    )
    sessions_dir = temp_home / ".claude" / "sessions"
    sessions_dir.mkdir()
    (sessions_dir / "live.json").write_text(
        json.dumps({"pid": os.getpid(), "kind": "interactive"})
    )
    (sessions_dir / "empty.json").write_text("")

    s._print_switch_followup()
    out = capsys.readouterr().out

    assert "1 Claude session already running" in out, out
    assert "after your next message" in out, out
