"""A 5h figure is shown only while the API reports a RUNNING 5h window.

Running means ``five_hour`` carries a utilization above 0; its ``resets_at``
may be withheld. An idle ``{0, null}``, a null or an absent key is "no running
5h window" and is not drawn, unless it is the only limit a view has to show.
The ``live`` and ``idle`` bodies are real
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
from claude_swap.tui import widgets
from claude_swap.usage_store import UsageEntry

FIXTURES = Path(__file__).parent / "fixtures"
CAPTURED_AT = datetime(2026, 10, 31, 1, 8, 56, tzinfo=timezone.utc)
SHIFT = timedelta(0)
NOT_LIVE = ["idle", "null"]
LIVE = ["live", "withheld"]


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


# -- rendering ---------------------------------------------------------------


@pytest.mark.parametrize("shape", NOT_LIVE)
def test_non_live_shapes_render_like_an_absent_window(shape):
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


@pytest.mark.parametrize("shape", LIVE)
def test_a_running_window_still_renders(shape):
    got, now = _usage(shape), time.time()
    assert [label for label, *_ in widgets.usage_rows(got, now)] == ["5h", "7d", "Fable"]
    assert _format_usage_lines(got)[0].startswith("5h:")
    assert menubar.usage_summary(got, now).startswith("5h 10%")
    assert "5h 10%" in widgets.mini_account_text(_snapshot(got), now).plain
    assert "5h 10% · 7d 29%" in menubar.format_title(
        "a@x.com", got, menubar.MenuBarSettings(title_pct="both"), now
    )


def test_an_idle_5h_that_is_the_only_limit_is_still_drawn():
    got = oauth.build_usage_result({"five_hour": {"utilization": 0.0, "resets_at": None}})
    now = time.time()
    assert _format_usage_lines(got) == ["5h:   0%"]
    card = widgets.account_card_text(_snapshot(got), 80, now=now).plain
    assert "5h" in card and "usage unavailable" not in card


def test_an_idle_5h_stays_beside_a_7d_that_has_no_figure():
    got = {"five_hour": {"pct": 0.0}, "seven_day": {"pct": None}}
    assert menubar.usage_summary(got) == "5h 0%"


_FABLE = [{"name": "Fable", "pct": 20.0}]
_SPEND = {"used": 1.0, "limit": 10.0, "pct": 10.0}
_REFUSED = {"retry_after_s": None, "resets_at": None}


@pytest.mark.parametrize(
    "title_pct, others, title",
    [
        ("both", {"spend": _SPEND}, "⇄ 5h 0%"),
        ("both", {"seven_day": {"pct": None}, "scoped": _FABLE}, "⇄ 5h 0%"),
        ("5h", {"seven_day": {"pct": 12.0}}, "⇄ 0%"),
        ("both", {"rejected": _REFUSED}, "⇄ rejected (!)"),
        ("5h", {"rejected": _REFUSED, "seven_day": {"pct": 100.0}}, "⇄ rejected (!)"),
    ],
)
def test_the_title_draws_an_idle_5h_only_with_nothing_else_to_show(title_pct, others, title):
    settings = menubar.MenuBarSettings(show_account_name=False, title_pct=title_pct)
    got = {"five_hour": {"pct": 0.0}, **others}
    assert menubar.format_title("a@x.com", got, settings) == title


@pytest.mark.parametrize("others", [{"scoped": _FABLE}, {"spend": _SPEND}])
def test_the_log_line_keeps_an_idle_5h_when_it_names_no_other_window(others):
    got = {"five_hour": {"pct": 0.0}, **others}
    assert menubar.format_usage_log("a@x.com", got) == "usage a@x.com: 5h 0%"


def test_poll_json_keeps_an_idle_5h_that_the_printed_line_leaves_out():
    idle = _window_pcts(_usage("idle"), ("all",))
    event = PollEvent(
        active={"number": 1, "email": "a@x.com"},
        headroom={"1": 0.0, "2": 0.0, "3": 100.0},
        threshold=90.0,
        windows={"1": idle, "2": idle, "3": {"5h": 0.0}},
    )
    assert event.to_json()["windowsPct"]["2"] == {"5h": 0.0, "7d": 100.0, "Fable": 0.0}
    line = event.human()
    assert "#2: 7d 100% · Fable 0%" in line
    assert "#3: 5h 0%" in line
    assert line.count("5h") == 1
