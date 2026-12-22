"""A 5h figure is shown only while the API reports a RUNNING 5h window.

Running means ``five_hour`` carries a utilization above 0; its ``resets_at``
may be withheld. An idle ``{0, null}``, a null or an absent key is "no running
5h window" and is not drawn. The ``live`` and ``idle`` bodies are real
captures trimmed to the keys the parser reads: a running-5h account
(10% / 29%) and a weekly-walled one (7d 100%) with an idle 5h.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from claude_swap import menubar, oauth
from claude_swap.autoswitch import PollEvent, _window_pcts
from claude_swap.models import AccountSnapshot
from claude_swap.switcher import _format_usage_lines
from claude_swap.tui import data as tui_data, widgets
from claude_swap.usage_store import UsageEntry

FIXTURES = Path(__file__).parent / "fixtures"
CAPTURED_AT = datetime(2026, 10, 31, 1, 8, 56, tzinfo=timezone.utc)
SHIFT = timedelta(0)
NOT_LIVE = ["idle", "null"]
LIVE = ["live", "withheld"]


def _iso(seconds: float) -> str:
    when = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


@pytest.fixture(autouse=True)
def _moved_on():
    """Fix, for one test, how far on from the capture the resets are moved."""
    global SHIFT
    SHIFT = datetime.now(timezone.utc) - CAPTURED_AT


def _capture(name: str) -> dict:
    """A captured body with every reset moved on by SHIFT, so its windows are
    as far ahead of now as they were then."""

    def moved(window: dict) -> dict:
        if window.get("resets_at"):
            window["resets_at"] = (datetime.fromisoformat(window["resets_at"]) + SHIFT).isoformat()
        return window

    return json.loads((FIXTURES / name).read_text(encoding="utf-8"), object_hook=moved)


def _api(shape: str) -> dict:
    """A raw usage-endpoint body with the named ``five_hour`` shape."""
    if shape in ("live", "withheld"):
        body = _capture("usage_running_5h.json")
        if shape == "withheld":
            body["five_hour"]["resets_at"] = None
        return body
    body = _capture("usage_weekly_walled_idle_5h.json")
    if shape == "null":
        body["five_hour"] = None
    return body


def _usage(shape: str) -> dict:
    usage = oauth.build_usage_result(_api(shape))
    assert usage is not None
    return usage


def _snapshot(usage: dict) -> AccountSnapshot:
    entry = UsageEntry(last_good=usage, fetched_at=time.time(), age_s=1.0)
    return AccountSnapshot(
        number="2", email="b@x.com", org_name="", org_uuid="", is_active=False,
        kind="oauth", switchable=True, usage=entry,
    )


def _describe(value: dict) -> str:
    event = PollEvent(
        active=None, headroom={}, threshold=90.0,
        windows={"1": _window_pcts(value, ("all",))},
    )
    return event._describe("1")


# -- the predicate -----------------------------------------------------------


@pytest.mark.parametrize("shape", LIVE + NOT_LIVE)
def test_only_a_running_window_is_live(shape):
    assert oauth.five_hour_live(_usage(shape)) is (shape in LIVE)


@pytest.mark.parametrize("usage", [None, "token expired", {}, {"five_hour": "x"}])
def test_a_reading_without_a_5h_window_is_not_live(usage):
    assert oauth.five_hour_live(usage) is False


# -- ranking and rendering ---------------------------------------------------


@pytest.mark.parametrize("shape", NOT_LIVE)
def test_non_live_shapes_rank_and_render_like_an_absent_window(shape):
    # The reference is the same body with its 5h key dropped: "removed" is a
    # different account from the walled one, so another shape's 7d is no match.
    ref_body = _api(shape)
    ref_body.pop("five_hour", None)
    ref, got, now = oauth.build_usage_result(ref_body), _usage(shape), time.time()
    assert _describe(got) == _describe(ref)  # the poll event's windows
    assert menubar.format_usage_log("a@x.com", got) == menubar.format_usage_log("a@x.com", ref)
    assert _format_usage_lines(got) == _format_usage_lines(ref)
    assert widgets.usage_rows(got, now) == widgets.usage_rows(ref, now)
    assert menubar.usage_summary(got, now) == menubar.usage_summary(ref, now)
    both = menubar.MenuBarSettings(title_pct="both")
    assert menubar.format_title("a@x.com", got, both, now) == menubar.format_title(
        "a@x.com", ref, both, now
    )
    assert (
        widgets.mini_account_text(_snapshot(got), now).plain
        == widgets.mini_account_text(_snapshot(ref), now).plain
    )
    assert "5h" not in widgets.account_card_text(_snapshot(got), 80, now=now).plain
    assert tui_data.window_pct(got, "five_hour") is None  # no Next-best chip


@pytest.mark.parametrize("shape", LIVE)
def test_a_running_window_still_renders(shape):
    got, now = _usage(shape), time.time()
    assert [label for label, *_ in widgets.usage_rows(got, now)] == ["5h", "7d", "Fable"]
    assert _format_usage_lines(got)[0].startswith("5h:")
    assert menubar.usage_summary(got, now).startswith("5h 10%")
    assert "5h 10%" in widgets.mini_account_text(_snapshot(got), now).plain
    assert tui_data.window_pct(got, "five_hour") == 10.0
    assert "5h 10% · 7d 29%" in menubar.format_title(
        "a@x.com", got, menubar.MenuBarSettings(title_pct="both"), now
    )


def test_the_weekly_walled_capture_renders_no_5h_and_its_7d_at_100():
    got, now = _usage("idle"), time.time()
    assert oauth.five_hour_live(got) is False
    assert [label for label, *_ in widgets.usage_rows(got, now)] == ["7d", "Fable"]


def test_the_both_title_labels_its_numbers():
    both = menubar.MenuBarSettings(title_pct="both", show_account_name=False)
    # A 7d figure must never sit where the 5h one used to.
    assert menubar.format_title("a@x.com", _usage("idle"), both) == f"{menubar.ICON} 7d 100%"


def test_an_idle_5h_header_reading_still_shows_its_7d_beside_the_switch():
    # relevant_windows reads a header reading as complete only with both
    # windows, so the idle 5h is left out of the display AFTER that check.
    usage = {
        "source": oauth.USAGE_SOURCE_HEADERS,
        "five_hour": {"pct": 0.0, "resets_at": None},
        "seven_day": {"pct": 5.0, "resets_at": _iso(3600)},
    }
    assert oauth.account_headroom(usage) == pytest.approx(95.0)
    assert _window_pcts(usage) == {"7d": 5.0}
