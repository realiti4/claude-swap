"""The post-switch "no restart needed" note names the sessions already running."""
import logging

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
    """Every live session predates a switch that has just committed, so the
    caveat needs no timestamp, only which of them a human could act on. A
    bg/daemon session has no banner to show the symptom, so counting one
    names a population the remedy does not reach.
    The last row is the reason the filter EXCLUDES rather than matches
    "interactive": an unknown kind must still count."""
    s = ClaudeAccountSwitcher.__new__(ClaudeAccountSwitcher)
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_last_active_credentials_backend", backend,
    )
    sessions = [
        ClaudeSession(pid=0, session_id="", cwd="", started_at=0,
                      kind=k, entrypoint="cli")
        for k in kinds
    ]
    monkeypatch.setattr("claude_swap.switcher.scan_sessions",
                        lambda: (sessions, 0))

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
    """A raise here would report work that already succeeded as failed.
    Reachable: `Path.home()` with no HOME, and a lazy glob past the per-file
    handlers."""
    s = ClaudeAccountSwitcher.__new__(ClaudeAccountSwitcher)
    s._logger = logging.getLogger("test-switch-followup")
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_last_active_credentials_backend", "file",
    )

    def boom():
        raise OSError("sessions directory vanished mid-scan")

    monkeypatch.setattr("claude_swap.switcher.scan_sessions", boom)

    s._print_switch_followup()   # must not raise

    out = capsys.readouterr().out
    assert "no restart needed" in out and "already running" not in out, (
        f"a failed scan must leave the switch reported as done: {out!r}"
    )


def test_an_unreadable_session_record_still_counts(monkeypatch, capsys):
    """`list_sessions` says of itself that it cannot tell "no live sessions"
    from "no readable records", and the caveat's own comment rejects a silent
    zero. A record that could not be parsed is a session that may be showing
    the symptom, so it counts."""
    s = ClaudeAccountSwitcher.__new__(ClaudeAccountSwitcher)
    monkeypatch.setattr(
        ClaudeAccountSwitcher, "_last_active_credentials_backend", "file",
    )
    monkeypatch.setattr("claude_swap.switcher.scan_sessions", lambda: ([], 2))

    s._print_switch_followup()
    out = capsys.readouterr().out

    assert "2 Claude sessions" in out, (
        f"two unreadable session records rendered as nobody running: {out!r}"
    )
