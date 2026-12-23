"""Tests for the oauth module."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import socket
import ssl
import urllib.error
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import oauth


class TestExtractAccessToken:
    """Test extract_access_token."""

    def test_valid_credentials(self):
        creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-test-token"}})
        assert oauth.extract_access_token(creds) == "sk-test-token"

    def test_missing_key(self):
        creds = json.dumps({"claudeAiOauth": {}})
        assert oauth.extract_access_token(creds) is None

    def test_invalid_json(self):
        assert oauth.extract_access_token("not-json") is None

    def test_empty_string(self):
        assert oauth.extract_access_token("") is None


class TestIsOauthTokenExpired:
    """A non-finite numeric stamp must answer like a missing one, not raise."""

    def test_infinity_is_not_expired(self):
        assert oauth.is_oauth_token_expired(float("inf")) is False

    def test_negative_infinity_is_not_expired(self):
        assert oauth.is_oauth_token_expired(float("-inf")) is False

    def test_nan_is_not_expired(self):
        assert oauth.is_oauth_token_expired(float("nan")) is False

    def test_oversized_int_is_not_expired(self):
        assert oauth.is_oauth_token_expired(10**400) is False


class TestBearerRequest:
    """The access token goes to the address asked for and to no other."""

    def test_token_is_set_as_an_unredirected_header(self):
        req = oauth.bearer_request(
            "https://api.anthropic.com/x", "tok", {"User-Agent": "claude-swap/1.0"}
        )
        assert req.get_header("Authorization") == "Bearer tok"
        assert req.unredirected_hdrs == {"Authorization": "Bearer tok"}
        assert "Authorization" not in req.headers
        assert req.get_header("User-agent") == "claude-swap/1.0"
        assert req.get_method() == "GET"

    def test_body_and_method_are_passed_through(self):
        req = oauth.bearer_request("https://api.anthropic.com/x", "tok", {}, data=b"{}", method="POST")
        assert (req.get_method(), req.data) == ("POST", b"{}")

    @pytest.mark.parametrize("method,status", [("GET", 302), ("GET", 307), ("POST", 302)])
    def test_the_stock_opener_follows_a_redirect_without_the_token(self, method, status):
        """The unredirected header on its own, under the opener urllib ships."""
        import urllib.request

        with _redirecting_pair(status) as (url, received):
            req = oauth.bearer_request(
                url, "tok", {}, data=b"{}" if method == "POST" else None, method=method
            )
            # The suite replaces urlopen with a guard; this is the opener it
            # stands in for, minus any proxy the environment names.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5) as resp:
                assert resp.read() == b"{}"
        assert received == {"first": ["Bearer tok"], "elsewhere": [None]}


class TestOpenNoRedirect:
    """A redirect is the caller's error to see; no second request is made."""

    @pytest.mark.parametrize("method,status", [
        ("GET", 301), ("GET", 302), ("GET", 303), ("GET", 307), ("GET", 308),
        ("POST", 302), ("POST", 307),
    ])
    def test_a_redirect_is_raised_and_not_followed(self, real_open_no_redirect, method, status):
        with _redirecting_pair(status) as (url, received):
            req = oauth.bearer_request(
                url, "tok", {}, data=b"{}" if method == "POST" else None, method=method
            )
            with pytest.raises(urllib.error.HTTPError) as raised:
                oauth.open_no_redirect(req, timeout=5)
            raised.value.close()
        assert raised.value.code == status
        assert received == {"first": ["Bearer tok"], "elsewhere": []}

    def test_an_answer_that_is_no_redirect_comes_back(self, real_open_no_redirect):
        with _redirecting_pair(200) as (url, received):
            with oauth.open_no_redirect(oauth.bearer_request(url, "tok", {}), timeout=5) as resp:
                assert (resp.status, resp.read()) == (200, b"{}")
        assert received == {"first": ["Bearer tok"], "elsewhere": []}

    def test_a_redirected_usage_request_spends_no_refresh_token(self):
        """What the refusal buys: the 3xx is a failed request, where a 401
        from the address it names would have set a refresh off."""
        creds = json.dumps({"claudeAiOauth": {"accessToken": "at", "refreshToken": "rt"}})
        redirect = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 302, "Found", None, None
        )
        refresh_via = MagicMock()
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=redirect):
            outcome = oauth.try_fetch_usage_for_account(
                "2", "a@example.com", creds, is_active=False, refresh_via=refresh_via
            )
        assert (outcome.usage, outcome.error) == (None, "http-302")
        refresh_via.assert_not_called()


@contextlib.contextmanager
def _redirecting_pair(status: int, elsewhere_answer: tuple[int, bytes] = (200, b"{}")):
    """Two loopback servers. The first answers every request with ``status``
    and a ``Location`` naming the second (a plain ``{}`` when ``status`` is
    200); the second answers with the status and body in ``elsewhere_answer``.
    Yields the first one's URL and the ``Authorization`` header of each
    request either one received."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    received: dict[str, list] = {"first": [], "elsewhere": []}

    class _Quiet(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _take(self, name):
            received[name].append(self.headers.get("Authorization"))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _answer(self, code, body=b"{}", location=None):
            self.send_response(code)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Elsewhere(_Quiet):
        def do_GET(self):
            self._take("elsewhere")
            self._answer(*elsewhere_answer)

    class First(_Quiet):
        def do_GET(self):
            self._take("first")
            if status == 200:
                self._answer(200)
            else:
                self._answer(status, b"", f"http://localhost:{elsewhere.server_port}/")

        do_POST = do_GET

    elsewhere = HTTPServer(("127.0.0.1", 0), Elsewhere)
    first = HTTPServer(("127.0.0.1", 0), First)
    for server in (elsewhere, first):
        # The default half-second poll is how long each shutdown() would wait.
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
    try:
        yield f"http://127.0.0.1:{first.server_port}/", received
    finally:
        for server in (elsewhere, first):
            server.shutdown()
            server.server_close()


class TestAccountHeadroom:
    """Test account_headroom."""

    def test_binding_window_is_the_higher_utilization(self):
        usage = {"five_hour": {"pct": 80.0}, "seven_day": {"pct": 20.0}}
        assert oauth.account_headroom(usage) == 20.0  # 100 - max(80, 20)

    def test_seven_day_can_be_the_binding_window(self):
        usage = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 95.0}}
        assert oauth.account_headroom(usage) == 5.0

    def test_single_window(self):
        assert oauth.account_headroom({"five_hour": {"pct": 40.0}}) == 60.0

    def test_at_limit_is_zero_headroom(self):
        assert oauth.account_headroom({"five_hour": {"pct": 100.0}}) == 0.0

    def test_spend_is_ignored(self):
        # Pay-as-you-go credits must not drive rate-limit headroom.
        usage = {"spend": {"pct": 99.0}, "five_hour": {"pct": 10.0}}
        assert oauth.account_headroom(usage) == 90.0

    def test_no_window_data_is_unknown(self):
        assert oauth.account_headroom({"spend": {"pct": 50.0}}) is None
        assert oauth.account_headroom({}) is None

    def test_none_and_non_dict_are_unknown(self):
        assert oauth.account_headroom(None) is None
        assert oauth.account_headroom("no credentials") is None

    def test_malformed_pct_is_ignored(self):
        assert oauth.account_headroom({"five_hour": {"pct": None}}) is None

    def test_scoped_ignored_without_models_arg(self):
        # Default behavior is unchanged: per-model windows never bind.
        usage = {"five_hour": {"pct": 10.0}, "scoped": [{"name": "Fable", "pct": 100.0}]}
        assert oauth.account_headroom(usage) == 90.0

    def test_named_model_folds_into_binding_window(self):
        usage = {"five_hour": {"pct": 10.0}, "scoped": [{"name": "Fable", "pct": 95.0}]}
        assert oauth.account_headroom(usage, ["Fable"]) == 5.0

    def test_maxed_model_is_at_limit_despite_session_headroom(self):
        # The exact motivating case: 5h/7d fine, but the model is exhausted.
        usage = {
            "five_hour": {"pct": 1.0},
            "seven_day": {"pct": 40.0},
            "scoped": [{"name": "Fable", "pct": 100.0}],
        }
        assert oauth.account_headroom(usage, ["Fable"]) == 0.0

    def test_model_match_is_case_insensitive(self):
        usage = {"scoped": [{"name": "Fable", "pct": 70.0}]}
        assert oauth.account_headroom(usage, ["fable"]) == 30.0

    def test_unlisted_model_does_not_bind(self):
        usage = {"five_hour": {"pct": 10.0}, "scoped": [{"name": "Opus", "pct": 100.0}]}
        assert oauth.account_headroom(usage, ["Fable"]) == 90.0

    def test_multiple_models_take_the_worst(self):
        usage = {
            "five_hour": {"pct": 10.0},
            "scoped": [
                {"name": "Fable", "pct": 30.0},
                {"name": "Opus", "pct": 95.0},
                {"name": "Haiku", "pct": 50.0},
            ],
        }
        # Opus binds (95%); Sonnet is absent and simply contributes nothing.
        assert oauth.account_headroom(usage, ["Fable", "Opus", "Sonnet"]) == 5.0

    def test_works_for_any_model_name(self):
        for name in ("Opus", "Sonnet", "Haiku"):
            usage = {"scoped": [{"name": name, "pct": 100.0}]}
            assert oauth.account_headroom(usage, [name]) == 0.0

    def test_only_scoped_and_named_yields_headroom(self):
        # No 5h/7d at all (the live shape when the API returns only limits).
        assert oauth.account_headroom({"scoped": [{"name": "Fable", "pct": 100.0}]}, ["Fable"]) == 0.0

    def test_scoped_without_5h7d_and_unlisted_model_is_unknown(self):
        usage = {"scoped": [{"name": "Opus", "pct": 100.0}]}
        assert oauth.account_headroom(usage, ["Fable"]) is None

    def test_all_sentinel_matches_every_scoped_window(self):
        usage = {
            "five_hour": {"pct": 10.0},
            "scoped": [
                {"name": "Fable", "pct": 30.0},
                {"name": "Sonnet", "pct": 97.0},
            ],
        }
        assert oauth.account_headroom(usage, ["all"]) == 3.0
        assert oauth.account_headroom(usage, ["ALL"]) == 3.0


class TestAccountAvailability:
    """account_availability: whether an account can serve requests now, and
    when one at its limit can again."""

    NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc).timestamp()

    def _at(self, seconds: float) -> str:
        return datetime.fromtimestamp(self.NOW + seconds, tz=timezone.utc).isoformat()

    def _availability(self, usage, models=()):
        return oauth.account_availability(usage, self.NOW, models)

    def test_under_every_limit_is_usable(self):
        usage = {
            "five_hour": {"pct": 99.0, "resets_at": self._at(600)},
            "seven_day": {"pct": 50.0, "resets_at": self._at(86400)},
        }
        assert self._availability(usage) == oauth.Availability("usable")

    @pytest.mark.parametrize("window", ["five_hour", "seven_day"])
    def test_the_full_window_decides_when(self, window):
        # The other window resets sooner, but it is not what holds the account.
        other = "seven_day" if window == "five_hour" else "five_hour"
        usage = {
            window: {"pct": 100.0, "resets_at": self._at(7200)},
            other: {"pct": 40.0, "resets_at": self._at(600)},
        }
        avail = self._availability(usage)
        assert avail.state == "blocked"
        assert avail.resets_at == self._at(7200)
        assert avail.resets_ts == self.NOW + 7200

    def test_two_full_windows_wait_for_the_later_reset(self):
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": self._at(1800)},
            "seven_day": {"pct": 100.0, "resets_at": self._at(3 * 86400)},
        }
        assert self._availability(usage).resets_at == self._at(3 * 86400)

    def test_a_reset_that_has_passed_no_longer_blocks(self):
        # Read before the reset: the 100% describes the window that ended.
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": self._at(-60)},
            "seven_day": {"pct": 30.0, "resets_at": self._at(86400)},
        }
        assert self._availability(usage) == oauth.Availability("usable")

    def test_a_passed_reset_leaves_the_other_full_window_deciding(self):
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": self._at(-60)},
            "seven_day": {"pct": 100.0, "resets_at": self._at(86400)},
        }
        assert self._availability(usage).resets_at == self._at(86400)

    @pytest.mark.parametrize("resets_at", [None, "", "not-a-date"])
    def test_full_window_without_a_readable_reset_has_no_known_end(self, resets_at):
        usage = {
            "five_hour": {"pct": 100.0, "resets_at": resets_at},
            "seven_day": {"pct": 100.0, "resets_at": self._at(86400)},
        }
        assert self._availability(usage) == oauth.Availability("blocked")

    @pytest.mark.parametrize(
        "usage",
        [
            None,
            {},
            {"spend": {"pct": 100.0}},
            {"five_hour": {"pct": None}},
            # An incomplete header-probe reading proves nothing.
            {"five_hour": {"pct": 5.0}, "source": oauth.USAGE_SOURCE_HEADERS},
        ],
    )
    def test_a_reading_without_windows_is_unknown_never_usable(self, usage):
        assert self._availability(usage) == oauth.Availability("unknown")

    def test_a_named_model_window_counts_like_any_other(self):
        usage = {
            "five_hour": {"pct": 10.0, "resets_at": self._at(600)},
            "scoped": [{"name": "Fable", "pct": 100.0, "resets_at": self._at(5 * 86400)}],
        }
        assert self._availability(usage).state == "usable"
        assert self._availability(usage, ("Fable",)).resets_at == self._at(5 * 86400)

    def test_a_refused_probe_blocks_until_the_refusal_ends(self):
        usage = {
            "seven_day": {"pct": 20.0},
            "source": oauth.USAGE_SOURCE_HEADERS,
            "rejected": {"retry_after_s": 300, "resets_at": self._at(300)},
        }
        assert self._availability(usage).resets_at == self._at(300)

    def test_an_ended_refusal_without_limits_is_unknown_not_usable(self):
        # The refusal only said when to ask again; the reading has no 7d window.
        usage = {
            "five_hour": {"pct": 5.0},
            "source": oauth.USAGE_SOURCE_HEADERS,
            "rejected": {"retry_after_s": 300, "resets_at": self._at(-60)},
        }
        assert self._availability(usage) == oauth.Availability("unknown")

    def test_an_ended_refusal_leaves_the_limits_deciding(self):
        usage = {
            "seven_day": {"pct": 20.0},
            "source": oauth.USAGE_SOURCE_HEADERS,
            "rejected": {"retry_after_s": 300, "resets_at": self._at(-60)},
        }
        assert self._availability(usage) == oauth.Availability("usable")


class TestRelevantWindows:
    """Test relevant_windows — the canonical window source."""

    def test_carries_labels_pcts_and_resets(self):
        usage = {
            "five_hour": {"pct": 80.0, "resets_at": "2026-07-10T12:00:00Z"},
            "seven_day": {"pct": 20.0},
            "scoped": [
                {"name": "Fable", "pct": 95.0, "resets_at": "2026-07-12T09:00:00Z"},
            ],
        }
        assert oauth.relevant_windows(usage, ["Fable"]) == [
            ("5h", 80.0, "2026-07-10T12:00:00Z"),
            ("7d", 20.0, None),
            ("Fable", 95.0, "2026-07-12T09:00:00Z"),
        ]

    def test_scoped_excluded_without_models(self):
        usage = {"five_hour": {"pct": 10.0}, "scoped": [{"name": "Fable", "pct": 99.0}]}
        assert oauth.relevant_windows(usage) == [("5h", 10.0, None)]

    def test_non_dict_usage_is_empty(self):
        assert oauth.relevant_windows(None) == []
        assert oauth.relevant_windows("no credentials") == []


class TestFormatReset:
    """Test format_reset."""

    def test_same_day_shows_time_only(self):
        from datetime import timedelta
        fixed_now = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)
        future = fixed_now + timedelta(hours=2, minutes=15)
        with patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.now.return_value = fixed_now
            countdown, clock = oauth.format_reset(future.isoformat())
        assert countdown == "2h 15m"
        assert clock.count(":") == 1

    def test_different_day_shows_date(self):
        from datetime import timedelta
        fixed_now = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)
        future = fixed_now + timedelta(days=2)
        with patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.now.return_value = fixed_now
            countdown, clock = oauth.format_reset(future.isoformat())
        import calendar
        months = list(calendar.month_abbr)[1:]
        assert any(m in clock for m in months)

    def test_minutes_only_when_under_one_hour(self):
        from datetime import timedelta
        fixed_now = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)
        future = fixed_now + timedelta(minutes=45)
        with patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.now.return_value = fixed_now
            countdown, clock = oauth.format_reset(future.isoformat())
        assert countdown == "45m"
        assert "h" not in countdown


class TestWindowResetPassed:
    """Test window_reset_passed."""

    NOW = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)

    def _passed(self, seconds: float) -> bool:
        from datetime import timedelta
        resets_at = (self.NOW + timedelta(seconds=seconds)).isoformat()
        return oauth.window_reset_passed({"resets_at": resets_at}, self.NOW.timestamp())

    def test_passed_from_the_reset_instant_on(self):
        # The boundary Claude Code 2.1.332 uses: a window is current only
        # while its reset lies ahead.
        assert self._passed(-43 * 3600)
        assert self._passed(0)
        assert not self._passed(1)
        assert not self._passed(3 * 86400)

    def test_reads_the_api_spelling_and_the_clock_by_default(self):
        assert oauth.window_reset_passed({"resets_at": "2020-01-01T00:00:00Z"})
        assert not oauth.window_reset_passed({"resets_at": "2999-01-01T00:00:00Z"})

    @pytest.mark.parametrize(
        "window",
        [
            None,
            {},
            {"pct": 5.0},
            {"resets_at": None},
            {"resets_at": "not-a-date"},
            {"resets_at": 1774267200},
            # No UTC offset: ``format_reset`` cannot place it either.
            {"resets_at": "2020-01-01T00:00:00"},
            # The fetch-time strings alone say nothing about now.
            {"pct": 5.0, "clock": "15:59", "countdown": "0m"},
        ],
    )
    def test_no_readable_reset_has_not_passed(self, window):
        assert not oauth.window_reset_passed(window)


class TestFetchUsage:
    """Test fetch_usage."""

    def test_success(self):
        from datetime import timedelta
        fixed_now = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)
        future = fixed_now + timedelta(hours=1)
        response_data = {
            "five_hour": {"utilization": 22.0, "resets_at": future.isoformat()},
            "seven_day": {"utilization": 61.0, "resets_at": future.isoformat()},
        }
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(response_data).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response), \
             patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.now.return_value = fixed_now
            result = oauth.fetch_usage("sk-test-token")

        assert result["five_hour"]["pct"] == 22.0
        assert result["seven_day"]["pct"] == 61.0
        assert result["five_hour"]["countdown"] == "1h 0m"

    def test_network_error(self):
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=Exception("timeout")):
            result = oauth.fetch_usage("sk-test-token")
        assert result is None

    def test_http_error_logs_in_debug_mode(self, capsys):
        import logging
        logger = logging.getLogger("claude-swap")
        logger.setLevel(logging.DEBUG)
        handler = logging.StreamHandler()
        logger.addHandler(handler)
        try:
            http_error = urllib.error.HTTPError(
                url="https://api.anthropic.com/api/oauth/usage",
                code=429,
                msg="Too Many Requests",
                hdrs=None,
                fp=None,
            )

            with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=http_error):
                result = oauth.fetch_usage("sk-test-token")

            assert result is None
            debug_output = capsys.readouterr().err
            assert "Usage fetch failed" in debug_output
            assert "<HTTPError 429: 'Too Many Requests'>" in debug_output
        finally:
            logger.removeHandler(handler)
            logger.setLevel(logging.WARNING)

    def test_bad_response(self):
        mock_response = MagicMock()
        mock_response.read.return_value = b"{}"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response):
            result = oauth.fetch_usage("sk-test-token")
        assert result is None

    def test_null_resets_at(self):
        """When resets_at is null, still return pct without clock/countdown."""
        from datetime import timedelta
        fixed_now = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)
        future = fixed_now + timedelta(hours=22)
        response_data = {
            "five_hour": {"utilization": 0.0, "resets_at": None},
            "seven_day": {"utilization": 100.0, "resets_at": future.isoformat()},
        }
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(response_data).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response), \
             patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.now.return_value = fixed_now
            result = oauth.fetch_usage("sk-test-token")

        assert result is not None
        assert result["five_hour"]["pct"] == 0.0
        assert "clock" not in result["five_hour"]
        assert "countdown" not in result["five_hour"]
        assert result["seven_day"]["pct"] == 100.0
        assert "clock" in result["seven_day"]
        assert "countdown" in result["seven_day"]

    @staticmethod
    def _fetch_with_response(response_data):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(response_data).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response):
            return oauth.fetch_usage("sk-test-token")

    def test_extra_usage_complete(self):
        """All extra_usage fields populated — spend, five_hour, and seven_day all present."""
        result = self._fetch_with_response({
            "five_hour": {"utilization": 22.0, "resets_at": None},
            "seven_day": {"utilization": 61.0, "resets_at": None},
            "extra_usage": {
                "is_enabled": True,
                "used_credits": 72900,
                "monthly_limit": 500000,
                "utilization": 14.58,
                "currency": "USD",
            },
        })
        assert result is not None
        assert result["five_hour"]["pct"] == 22.0
        assert result["seven_day"]["pct"] == 61.0
        assert result["spend"]["used"] == 729.0
        assert result["spend"]["limit"] == 5000.0
        assert result["spend"]["pct"] == 14.58
        assert result["spend"]["currency"] == "USD"

    def test_extra_usage_unlimited_keeps_other_rows(self):
        """Unlimited (monthly_limit=None) drops the spend entry without losing five_hour/seven_day."""
        result = self._fetch_with_response({
            "five_hour": {"utilization": 22.0, "resets_at": None},
            "seven_day": {"utilization": 61.0, "resets_at": None},
            "extra_usage": {
                "is_enabled": True,
                "used_credits": 72900,
                "monthly_limit": None,
                "utilization": None,
                "currency": "USD",
            },
        })
        assert result is not None
        assert result["five_hour"]["pct"] == 22.0
        assert result["seven_day"]["pct"] == 61.0
        assert "spend" not in result

    def test_extra_usage_partial_keeps_other_rows(self):
        """A null in used_credits leaves the rest of the response untouched."""
        result = self._fetch_with_response({
            "five_hour": {"utilization": 22.0, "resets_at": None},
            "seven_day": {"utilization": 61.0, "resets_at": None},
            "extra_usage": {
                "is_enabled": True,
                "used_credits": None,
                "monthly_limit": 500000,
                "utilization": 14.58,
            },
        })
        assert result is not None
        assert result["five_hour"]["pct"] == 22.0
        assert result["seven_day"]["pct"] == 61.0
        assert "spend" not in result

    def test_extra_usage_disabled_keeps_other_rows(self):
        """is_enabled=False suppresses spend even with valid numeric fields."""
        result = self._fetch_with_response({
            "five_hour": {"utilization": 22.0, "resets_at": None},
            "seven_day": {"utilization": 61.0, "resets_at": None},
            "extra_usage": {
                "is_enabled": False,
                "used_credits": 72900,
                "monthly_limit": 500000,
                "utilization": 14.58,
            },
        })
        assert result is not None
        assert result["five_hour"]["pct"] == 22.0
        assert result["seven_day"]["pct"] == 61.0
        assert "spend" not in result

    def test_scoped_per_model_limits(self):
        """weekly_scoped entries in limits[] surface as result['scoped'] by model name."""
        from datetime import timedelta
        fixed_now = datetime(2026, 3, 23, 12, 0, 0, tzinfo=timezone.utc)
        future = fixed_now + timedelta(hours=3)
        response_data = {
            "five_hour": {"utilization": 7.0, "resets_at": None},
            "seven_day": {"utilization": 72.0, "resets_at": None},
            "seven_day_opus": None,
            "limits": [
                {"kind": "session", "group": "session", "percent": 7,
                 "resets_at": None, "scope": None, "is_active": False},
                {"kind": "weekly_all", "group": "weekly", "percent": 72,
                 "resets_at": None, "scope": None, "is_active": False},
                {"kind": "weekly_scoped", "group": "weekly", "percent": 100,
                 "severity": "critical", "resets_at": future.isoformat(),
                 "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
                 "is_active": True},
            ],
        }
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(response_data).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=mock_response), \
             patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.now.return_value = fixed_now
            result = oauth.fetch_usage("sk-test-token")

        assert result is not None
        # Only the model-scoped entry is surfaced; session/weekly_all (scope=None) are not.
        assert len(result["scoped"]) == 1
        fable = result["scoped"][0]
        assert fable["name"] == "Fable"
        assert fable["pct"] == 100.0
        assert fable["resets_at"] == future.isoformat()
        assert fable["countdown"] == "3h 0m"
        assert "clock" in fable

    def test_no_limits_no_scoped_key(self):
        """A response without a limits array yields no 'scoped' key (backward compat)."""
        result = self._fetch_with_response({
            "five_hour": {"utilization": 22.0, "resets_at": None},
            "seven_day": {"utilization": 61.0, "resets_at": None},
        })
        assert result is not None
        assert "scoped" not in result


class TestRefreshOAuthCredentials:
    """Test direct OAuth refresh requests."""

    @staticmethod
    def _make_credentials(scopes=None):
        if scopes is None:
            scopes = ["user:profile", "user:inference", "user:sessions:claude_code"]
        return json.dumps({
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": 0,
                "scopes": scopes,
            }
        })

    def test_refresh_sends_correct_body(self):
        seen_body = {}
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        def mock_urlopen(req, timeout=0):
            seen_body.update(json.loads(req.data.decode()))
            return mock_response

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            refreshed = oauth.refresh_oauth_credentials(self._make_credentials())

        assert refreshed is not None
        assert seen_body["grant_type"] == "refresh_token"
        assert seen_body["refresh_token"] == "old-refresh"
        assert seen_body["client_id"] == oauth.OAUTH_CLIENT_ID
        assert "scope" not in seen_body

    def test_wrapper_attributes_its_post_to_the_caller_slot(self, caplog):
        """The wrapper must pass `slot` to `try_refresh_oauth_credentials`, or
        this refresh POST logs "for account
        None", and the log cannot tell
        which slot's grant was posted."""
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("claude_swap.oauth.urllib.request.urlopen",
                   return_value=mock_response), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            oauth.refresh_oauth_credentials(self._make_credentials(), slot="7")

        messages = [r.getMessage() for r in caplog.records]
        assert any(
            re.fullmatch(r"Refresh POST for account 7: ok in \d+\.\d s", m)
            for m in messages
        ), messages


class TestTryRefreshOAuthCredentials:
    """Typed refresh outcomes: permanent vs transient failure classification."""

    _make_credentials = staticmethod(TestRefreshOAuthCredentials._make_credentials)

    @staticmethod
    def _http_error(code, body: bytes, msg="err", headers=None):
        import email.message
        import io

        hdrs = None
        if headers is not None:
            hdrs = email.message.Message()
            for k, v in headers.items():
                hdrs[k] = v
        return urllib.error.HTTPError(
            oauth.OAUTH_TOKEN_URL, code, msg, hdrs=hdrs, fp=io.BytesIO(body)
        )

    def test_success_rotates_and_has_no_error(self):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())

        assert outcome.error is None
        rotated = json.loads(outcome.credentials)["claudeAiOauth"]
        assert rotated["accessToken"] == "new-access"
        assert rotated["refreshToken"] == "new-refresh"

    @pytest.mark.no_oauth_profile_fake
    def test_refresh_keeps_the_previous_blobs_tier(self):
        credentials = json.dumps({
            "organizationUuid": "org-1",
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": 0,
                "subscriptionType": "pro",
                "rateLimitTier": "default_claude_ai",
            },
        })
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "scope": "user:profile user:inference",
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ) as urlopen:
            outcome = oauth.try_refresh_oauth_credentials(credentials)

        assert urlopen.call_count == 1  # a blob that has its tier asks the profile nothing
        rotated = json.loads(outcome.credentials)
        oauth_blob = rotated["claudeAiOauth"]
        assert oauth_blob["subscriptionType"] == "pro"
        assert oauth_blob["rateLimitTier"] == "default_claude_ai"
        assert rotated["organizationUuid"] == "org-1"
        assert oauth_blob["accessToken"] == "new-access"
        assert oauth_blob["refreshToken"] == "new-refresh"
        assert oauth_blob["scopes"] == ["user:profile", "user:inference"]

    @pytest.mark.no_oauth_profile_fake
    def test_refresh_of_a_tierless_blob_makes_only_the_grant_post(self):
        """The profile GET never runs between the grant POST and the successor's persist."""
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600,
        }).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ) as urlopen:
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())

        assert urlopen.call_count == 1
        assert "subscriptionType" not in json.loads(outcome.credentials)["claudeAiOauth"]

    @pytest.mark.no_oauth_profile_fake
    @pytest.mark.parametrize("extra, profile, filled", [
        ({}, {"account": {"uuid": "u"}, "organization": {
            "organization_type": "claude_max", "rate_limit_tier": "default_claude_max_20x"}},
         {"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x",
          "subscriptionTypeSource": "sign_in"}),
        ({}, {"account": {"uuid": "u"}, "organization": {
            "organization_type": "claude_free", "rate_limit_tier": "default"}}, {}),
        ({}, urllib.error.URLError("down"), {}),
        # cswap wrote this one itself, so it has no source: CC would fetch the
        # PINNED account's profile for it. The slot's own profile corrects and stamps it.
        ({"subscriptionType": "pro", "rateLimitTier": "default_claude_ai"},
         {"account": {"uuid": "u"}, "organization": {
             "organization_type": "claude_max", "rate_limit_tier": "default_claude_max_20x"}},
         {"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x",
          "subscriptionTypeSource": "sign_in"}),
        ({"subscriptionType": "pro", "rateLimitTier": None, "subscriptionTypeSource": "profile"},
         {"account": {"uuid": "u"}, "organization": {
             "organization_type": "claude_max", "rate_limit_tier": "default_claude_max_20x"}},
         {"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x",
          "subscriptionTypeSource": "sign_in"}),
        # CC's own profile writer under a pin saves the PINNED account's tier
        # "profile" is never trusted as the slot's own, tier or not.
        ({"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x",
          "subscriptionTypeSource": "profile"},
         {"account": {"uuid": "u"}, "organization": {
             "organization_type": "claude_enterprise", "rate_limit_tier": "default_claude_zero"}},
         {"subscriptionType": "enterprise", "rateLimitTier": "default_claude_zero",
          "subscriptionTypeSource": "sign_in"}),
        # A profile that names the type and no tier must not leave the pinned
        # account's tier under the slot's own stamp.
        ({"subscriptionType": "max", "rateLimitTier": "default_claude_max_20x",
          "subscriptionTypeSource": "profile"},
         {"account": {"uuid": "u"}, "organization": {"organization_type": "claude_enterprise"}},
         {"subscriptionType": "enterprise", "rateLimitTier": None,
          "subscriptionTypeSource": "sign_in"}),
    ], ids=["max", "unmapped-type", "network", "unsourced-pro", "pro-without-tier",
            "profile-written-max", "profile-without-tier"])
    def test_fill_missing_tier_from_the_profile(self, extra, profile, filled):
        resp = MagicMock()
        resp.read.return_value = json.dumps(profile).encode() if isinstance(profile, dict) else b""
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        credentials = json.loads(self._make_credentials())
        credentials["claudeAiOauth"].update(extra)
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=profile if isinstance(profile, Exception) else None,
            return_value=resp,
        ) as urlopen:
            result = oauth.fill_missing_tier(json.dumps(credentials))

        blob = json.loads(result)["claudeAiOauth"]
        assert blob["refreshToken"] == "old-refresh"
        keys = ("subscriptionType", "rateLimitTier", "subscriptionTypeSource")
        if filled:
            assert {k: blob.get(k) for k in keys} == filled
            # CC's own sign_in writer stores no verifiedAt, and its save helpers drop it
            # from a sign_in blob: a written one would be ignored and then stripped.
            assert "subscriptionTypeVerifiedAt" not in blob
        else:
            assert result == json.dumps(credentials)
        assert urlopen.call_count == 1  # one own-profile GET, whatever it answered
        assert urlopen.call_args[0][0].get_header("Authorization") == "Bearer old-access"

    @pytest.mark.no_oauth_profile_fake
    @pytest.mark.parametrize("credentials", [
        "not json",
        '{"claudeAiOauth": {"accessToken": "t", "subscriptionType": "pro",'
        ' "subscriptionTypeSource": "sign_in", "rateLimitTier": "default_claude_ai"}}',
    ])
    def test_fill_missing_tier_leaves_other_input_alone(self, credentials):
        with patch("claude_swap.oauth.urllib.request.urlopen") as urlopen:
            assert oauth.fill_missing_tier(credentials) == credentials
        urlopen.assert_not_called()

    def test_carry_tier_copies_the_donors_source_and_verified_at_as_they_are(self):
        keys = ("subscriptionType", "rateLimitTier", "subscriptionTypeSource",
                "subscriptionTypeVerifiedAt")
        sourced = {"subscriptionType": "max", "rateLimitTier": "t20",
                   "subscriptionTypeSource": "profile", "subscriptionTypeVerifiedAt": 1700000000000}
        for donor, carried in ((sourced, sourced), (
                {"subscriptionType": "max", "rateLimitTier": "t20"},
                {"subscriptionType": "max", "rateLimitTier": "t20"})):  # nothing invented
            result = oauth.carry_tier(
                self._make_credentials(), json.dumps({"claudeAiOauth": {"accessToken": "d", **donor}})
            )
            blob = json.loads(result)["claudeAiOauth"]
            assert {k: blob[k] for k in keys if k in blob} == carried

    def test_equal_but_tier_ignores_only_the_tier_keys(self):
        def blob(**kw):
            return json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r", **kw}})

        assert oauth.equal_but_tier(blob(), blob())
        assert oauth.equal_but_tier(blob(), blob(**dict.fromkeys(oauth.TIER_KEYS, "x")))
        for other in (blob(accessToken="b"), blob(expiresAt=1), blob(scopes=["s"])):
            assert not oauth.equal_but_tier(blob(subscriptionType="max"), other)
        assert not oauth.equal_but_tier(blob(), json.dumps({"claudeAiOauth": {}, "other": 1}))
        assert oauth.equal_but_tier("not json", "not json")
        assert not oauth.equal_but_tier("not json", '{"apiKey": "k"}')
        assert not oauth.equal_but_tier('{"apiKey": "k"}', '{"apiKey": "j"}')

    def test_invalid_grant_body_on_400_is_permanent(self, caplog):
        err = self._http_error(400, b'{"error": "invalid_grant"}')
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(
                self._make_credentials(), slot="3"
            )
        assert outcome.credentials is None
        assert outcome.error == "invalid_grant"
        assert any(
            re.fullmatch(
                r"Refresh POST for account 3: failed \(invalid_grant\) in \d+\.\d s",
                r.getMessage(),
            )
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

    def test_a_redirect_from_the_token_address_is_transient_and_not_followed(
        self, real_open_no_redirect, monkeypatch
    ):
        """urllib's own opener repeats a 302'd POST as a GET to the address
        named, and that address's answer here would mark the login dead."""
        dead = (400, b'{"error": "invalid_grant"}')
        with _redirecting_pair(302, elsewhere_answer=dead) as (url, received):
            monkeypatch.setattr(oauth, "OAUTH_TOKEN_URL", url)
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())
        assert outcome == oauth.RefreshOutcome(None, "transient")
        assert received == {"first": [None], "elsewhere": []}

    def test_400_without_marker_is_transient(self):
        err = self._http_error(400, b'{"error": "temporarily_unavailable"}')
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())
        assert outcome.error == "transient"

    def test_5xx_is_transient_even_with_marker(self):
        err = self._http_error(500, b'{"error": "invalid_grant"}')
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())
        assert outcome.error == "transient"

    def test_network_error_is_transient(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=urllib.error.URLError("dns"),
        ):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())
        assert outcome.error == "transient"

    @pytest.mark.parametrize(
        "failure, not_sent",
        [
            (urllib.error.URLError("dns"), True),
            (urllib.error.URLError(socket.gaierror()), True),
            (urllib.error.URLError(ConnectionRefusedError()), True),
            (urllib.error.URLError(ssl.SSLCertVerificationError()), False),
            (urllib.error.URLError(TimeoutError()), False),
            (urllib.error.URLError(socket.timeout()), False),
            (urllib.error.URLError(OSError(errno.ENETUNREACH, "x")), True),
            (urllib.error.URLError(OSError(errno.EHOSTUNREACH, "x")), True),
            (urllib.error.URLError(OSError(errno.ENETDOWN, "x")), True),
            (urllib.error.URLError(OSError(errno.EADDRNOTAVAIL, "x")), True),
            (TimeoutError("timed out"), False),
        ],
    )
    def test_a_network_layer_failure_is_marked_offline(
        self, failure, not_sent
    ):
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=failure):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())
        assert outcome.error == "transient"
        assert outcome.offline is not_sent

    def _transient_info(self, caplog, exc):
        """The INFO lines of one refresh POST that raised ``exc``."""
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=exc), \
             caplog.at_level(logging.INFO, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(
                self._make_credentials(), slot="3"
            )
        assert outcome.error == "transient"
        return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]

    @pytest.mark.parametrize(
        "code,headers,cause",
        [
            (429, {"Retry-After": "30", "X-Request-Id": "req_abc"},
             "HTTP 429, retry-after=30, x-request-id=req_abc"),
            (500, None, "HTTP 500"),
            (429, {}, "HTTP 429"),
            # CR/LF dropped (no forged line), an emptied value omitted.
            (429, {"Retry-After": "\r\n ", "X-Request-Id": "req_a\r\nForged: x"},
             "HTTP 429, x-request-id=req_aForged: x"),
            # An RFC 9110 HTTP-date keeps its spaces.
            (429, {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},
             "HTTP 429, retry-after=Wed 21 Oct 2015 07:28:00 GMT"),
            (429, {"X-Request-Id": "A" * 200}, "HTTP 429, x-request-id=" + "A" * 64),
            # str.isalnum() is True for non-ASCII letters and digits; they are dropped.
            (429, {"X-Request-Id": "réq٣"}, "HTTP 429, x-request-id=rq"),
        ],
    )
    def test_transient_http_failure_log_names_status_and_headers(
        self, caplog, code, headers, cause
    ):
        body = b'{"detail": "BODYTEXT old-access old-refresh"}'
        err = self._http_error(code, body, headers=headers)
        messages = self._transient_info(caplog, err)
        assert len(messages) == 1
        assert re.fullmatch(
            rf"Refresh POST for account 3: failed \(transient\): {re.escape(cause)} in \d+\.\d s",
            messages[0],
        ), messages

    def test_transient_exception_log_names_the_class_only(self, caplog):
        messages = self._transient_info(caplog, TimeoutError("old-refresh BODYTEXT"))
        assert len(messages) == 1
        assert re.fullmatch(
            r"Refresh POST for account 3: failed \(transient\): TimeoutError in \d+\.\d s",
            messages[0],
        ), messages

    @pytest.mark.parametrize(
        "reason,line",
        [
            ("old-access BODYTEXT", "OAuth refresh not sent: URLError"),
            # urllib wraps a connect-phase OSError: the wrapped class tells them apart.
            (ConnectionRefusedError("old-refresh BODYTEXT"),
             "OAuth refresh not sent: ConnectionRefusedError"),
            (TimeoutError("old-access BODYTEXT"), "(TimeoutError)"),
        ],
    )
    def test_a_wrapped_failure_log_names_the_class_only(self, caplog, reason, line):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=urllib.error.URLError(reason),
        ), caplog.at_level(logging.DEBUG, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(
                self._make_credentials(), slot="3"
            )
        assert outcome.error == "transient"
        [message] = [r.getMessage() for r in caplog.records]
        assert line in message
        assert "BODYTEXT" not in message and "old-" not in message

    def test_no_reply_is_logged_with_the_generation(self, caplog):
        """A refresh that got no reply may still have been consumed server-side,
        so it must leave a trace the default log level keeps."""
        import logging

        creds = self._make_credentials()
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ), caplog.at_level(logging.WARNING, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(creds)

        assert outcome.error == "transient"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        # "sha256:" and 12 hex digits, as the store's struckFingerprint begins.
        assert oauth.credential_fingerprint(creds)[:19] in warnings[0].getMessage()
        assert "TimeoutError" in warnings[0].getMessage()

    def test_server_error_reply_is_logged_as_no_reply(self, caplog):
        """A 5xx is no verdict on the grant: a gateway can report an error for
        a request the origin already acted on."""
        import logging

        for code in (502, 503, 504):
            caplog.clear()
            with patch(
                "claude_swap.oauth.urllib.request.urlopen",
                side_effect=self._http_error(code, b"upstream error"),
            ), caplog.at_level(logging.WARNING, logger="claude-swap"):
                outcome = oauth.try_refresh_oauth_credentials(
                    self._make_credentials()
                )
            assert outcome.error == "transient"
            warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(warnings) == 1
            assert f"HTTP {code}" in warnings[0].getMessage()

    def test_unreadable_reply_keeps_its_bytes_out_of_the_log(self, caplog):
        """A decode error's repr is the reply body, and a reply body can hold
        tokens: every line names the exception type and nothing more."""
        import logging

        mock_response = MagicMock()
        mock_response.read.return_value = b'\xff{"refresh_token": "leak-me"}'
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ), caplog.at_level(logging.DEBUG, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())

        assert outcome.error == "transient"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "UnicodeDecodeError" in warnings[0].getMessage()
        # The debug line too: with --debug it reaches the console and the file.
        assert caplog.records
        assert not [r for r in caplog.records if "leak-me" in r.getMessage()]

    def test_a_request_that_never_left_is_not_logged(self, caplog):
        """A failed name lookup, a refused connection or a rejected
        certificate happens before any byte is written: no grant can have been
        spent, and an offline machine must not fill the log."""
        import logging
        import socket

        for cause in (
            socket.gaierror(11001, "getaddrinfo failed"),
            ConnectionRefusedError(10061, "refused"),
            ssl.SSLCertVerificationError("self-signed certificate"),
            "no host given",
        ):
            with patch(
                "claude_swap.oauth.urllib.request.urlopen",
                side_effect=urllib.error.URLError(cause),
            ), caplog.at_level(logging.INFO, logger="claude-swap"):
                outcome = oauth.try_refresh_oauth_credentials(
                    self._make_credentials()
                )
            assert outcome.error == "transient"
        assert not caplog.records

    def test_a_failure_while_connecting_or_sending_leaves_delivery_open(
        self, caplog
    ):
        """urllib reports a failed connect and a failed write the same way, so
        a timeout or a reset there says what was seen and no more. INFO: the
        default log keeps it, and it is not the no-reply warning."""
        import logging

        creds = self._make_credentials()
        for cause in (TimeoutError("timed out"), ConnectionResetError(54, "reset")):
            caplog.clear()
            with patch(
                "claude_swap.oauth.urllib.request.urlopen",
                side_effect=urllib.error.URLError(cause),
            ), caplog.at_level(logging.INFO, logger="claude-swap"):
                outcome = oauth.try_refresh_oauth_credentials(creds)
            assert outcome.error == "transient"
            [record] = caplog.records
            assert record.levelno == logging.INFO
            message = record.getMessage()
            assert oauth.credential_fingerprint(creds)[:19] in message
            assert type(cause).__name__ in message
            assert "unknown" in message
            assert "spent" not in message

    @pytest.mark.parametrize("code, warned", [(502, True), (400, False)])
    def test_an_error_reply_that_stops_mid_read_is_transient(
        self, caplog, code, warned
    ):
        """A gateway can drop the connection while the error body is read.
        That must come back as an outcome, not raise through the caller."""
        import http.client
        import logging

        err = self._http_error(code, b"")
        err.read = MagicMock(side_effect=http.client.IncompleteRead(b"par"))

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", side_effect=err
        ), caplog.at_level(logging.DEBUG, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())

        assert outcome.error == "transient"
        assert outcome.credentials is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert bool(warnings) is warned
        assert "IncompleteRead" in caplog.text

    def test_reply_text_stays_out_of_the_log_at_every_level(self, caplog):
        """The error body is whatever a server or a proxy chose to send, and
        --debug output gets pasted into issues: only the status, a known
        OAuth error code and exception types are logged."""
        import logging

        failures = (
            self._http_error(
                400, b'{"error": "invalid_request", "error_description": "MARKER"}'
            ),
            self._http_error(400, b'{"error": "MARKER"}'),
            self._http_error(400, b'{"error": {"nested": "MARKER"}}'),
            self._http_error(503, b"<html>MARKER</html>"),
            urllib.error.URLError("MARKER"),
        )
        with caplog.at_level(logging.DEBUG, logger="claude-swap"):
            for failure in failures:
                with patch(
                    "claude_swap.oauth.urllib.request.urlopen", side_effect=failure
                ):
                    outcome = oauth.try_refresh_oauth_credentials(
                        self._make_credentials()
                    )
                assert outcome.error == "transient"

        assert "MARKER" not in caplog.text
        assert "HTTP 400, error invalid_request" in caplog.text
        assert "HTTP 400, error unrecognised" in caplog.text

    def test_answered_refresh_is_not_logged_as_no_reply(self, caplog):
        """A 4xx is the server's answer to the request, whatever it says."""
        import logging

        for err in (
            self._http_error(400, b'{"error": "invalid_grant"}'),
            self._http_error(400, b'{"error": "temporarily_unavailable"}'),
            self._http_error(429, b"slow down"),
        ):
            with patch(
                "claude_swap.oauth.urllib.request.urlopen", side_effect=err
            ), caplog.at_level(logging.WARNING, logger="claude-swap"):
                oauth.try_refresh_oauth_credentials(self._make_credentials())
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]

    def test_missing_refresh_token_is_permanent(self):
        creds = json.dumps({"claudeAiOauth": {"accessToken": "a", "expiresAt": 0}})
        outcome = oauth.try_refresh_oauth_credentials(creds)
        assert outcome.error == "no_refresh_token"

    def test_invalid_json_is_transient(self):
        # Changed contract (stale-credential robustness): an unparseable blob
        # is more likely a torn read than a credential shape — it must not
        # produce a permanent strike-advancing verdict.
        outcome = oauth.try_refresh_oauth_credentials("not json")
        assert outcome.error == "transient"

    def test_wrapper_returns_none_on_failure(self):
        err = self._http_error(400, b'{"error": "invalid_grant"}')
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err):
            assert oauth.refresh_oauth_credentials(self._make_credentials()) is None

    @pytest.mark.parametrize(
        "bad_body,check",
        [
            (
                {"refresh_token": "new-refresh"},
                lambda rotated: oauth.is_oauth_token_expired(rotated["expiresAt"]),
            ),
            # No access token: the old one must not get the new lifetime.
            (
                {"refresh_token": "new-refresh", "expires_in": 3600},
                lambda rotated: oauth.is_oauth_token_expired(rotated["expiresAt"]),
            ),
            (
                {
                    "access_token": "new-access", "expires_in": "not-a-number",
                    "refresh_token": "new-refresh",
                },
                lambda rotated: (
                    oauth.is_oauth_token_expired(rotated["expiresAt"])
                    and rotated["accessToken"] == "new-access"
                ),
            ),
            (
                {
                    "access_token": "new-access", "expires_in": float("inf"),
                    "refresh_token": "new-refresh",
                },
                lambda rotated: (
                    oauth.is_oauth_token_expired(rotated["expiresAt"])
                    and rotated["accessToken"] == "new-access"
                ),
            ),
            (
                {
                    "access_token": "new-access", "expires_in": float("nan"),
                    "refresh_token": "new-refresh",
                },
                lambda rotated: (
                    oauth.is_oauth_token_expired(rotated["expiresAt"])
                    and rotated["accessToken"] == "new-access"
                ),
            ),
            # An int too large for a float must not raise past the save.
            (
                {
                    "access_token": "new-access", "expires_in": 10**400,
                    "refresh_token": "new-refresh",
                },
                lambda rotated: (
                    oauth.is_oauth_token_expired(rotated["expiresAt"])
                    and rotated["accessToken"] == "new-access"
                ),
            ),
            (
                {
                    "access_token": "new-access", "expires_in": 3600,
                    "refresh_token": "new-refresh", "scope": ["user:profile"],
                },
                lambda rotated: (
                    rotated["scopes"]
                    == ["user:profile", "user:inference", "user:sessions:claude_code"]
                    and rotated["expiresAt"] > 0
                ),
            ),
        ],
        ids=[
            "missing-access-token", "lifetime-without-access-token",
            "non-numeric-expires-in",
            "infinite-expires-in", "nan-expires-in", "huge-int-expires-in",
            "non-string-scope",
        ],
    )
    def test_malformed_200_body_still_keeps_the_new_refresh_token(
        self, bad_body, check
    ):
        """The token endpoint already answered 200 -- the grant is consumed
        whatever the body's shape. A missing/mistyped `access_token` or
        `expires_in` must not raise into the generic `except Exception`
        (which reports `transient` and makes the caller re-POST the very
        refresh token the server just spent); it must still capture a new
        `refresh_token` when the body carries one, stored as expired so the
        next reader refreshes again instead."""
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(bad_body).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ):
            outcome = oauth.try_refresh_oauth_credentials(self._make_credentials())

        assert outcome.error is None
        rotated = json.loads(outcome.credentials)["claudeAiOauth"]
        assert rotated["refreshToken"] == "new-refresh"
        assert check(rotated)

    def test_a_kept_refresh_token_is_stored_expired_but_newer(self):
        """The higher ``expiresAt`` marks the newer login, so the stored value
        must sort after the one it replaces."""
        old_ms = int(datetime.now(timezone.utc).timestamp() * 1000) - 60_000
        creds = json.loads(self._make_credentials())
        creds["claudeAiOauth"]["expiresAt"] = old_ms
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(
            {"refresh_token": "new-refresh"}
        ).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ):
            outcome = oauth.try_refresh_oauth_credentials(json.dumps(creds))

        rotated = json.loads(outcome.credentials)["claudeAiOauth"]
        assert rotated["expiresAt"] > old_ms
        assert oauth.is_oauth_token_expired(rotated["expiresAt"])

    @pytest.mark.parametrize(
        "body",
        [{}, [], {"expires_in": 3600}, {"access_token": "", "refresh_token": ""}],
    )
    def test_a_200_with_no_token_is_a_failure(self, body, caplog):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(body).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ), caplog.at_level(logging.INFO, logger="claude-swap"):
            outcome = oauth.try_refresh_oauth_credentials(
                self._make_credentials(), slot="3"
            )

        assert (outcome.error, outcome.credentials) == ("transient", None)
        said = " ".join(r.getMessage() for r in caplog.records)
        assert "got no usable reply (200 with no token)" in said, said
        assert ": ok in" not in said, said


class TestBuildTokenStatus:
    """Test token status formatting."""

    def test_builds_fresh_token_status(self):
        fixed_now = datetime(2026, 4, 2, 18, 0, 0, tzinfo=timezone.utc)
        expires_at = int(datetime(2026, 4, 2, 19, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)
        credentials = json.dumps({
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": expires_at,
            }
        })

        with patch("claude_swap.oauth.datetime") as mock_dt:
            mock_dt.fromisoformat = datetime.fromisoformat
            mock_dt.fromtimestamp = datetime.fromtimestamp
            mock_dt.now.return_value = fixed_now
            status = oauth.build_token_status(credentials)

        assert status is not None
        assert "oauth: fresh, refresh token yes" in status
        assert "in 1h 30m" in status

    def test_builds_unknown_expiry_status(self):
        credentials = json.dumps({
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
            }
        })

        status = oauth.build_token_status(credentials)

        assert status == "oauth: unknown expiry, refresh token yes"


class TestFetchUsageForAccount:
    """Test refresh-aware usage fetches for managed accounts."""

    @staticmethod
    def _make_credentials(access="old-access", refresh="old-refresh",
                          expires_at=None, org_uuid="org-1", scopes=None):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        if scopes is None:
            scopes = ["user:profile", "user:inference", "user:sessions:claude_code"]
        return json.dumps({
            "claudeAiOauth": {
                "accessToken": access,
                "refreshToken": refresh,
                "expiresAt": expires_at if expires_at is not None else now_ms + 3_600_000,
                "scopes": scopes,
                "subscriptionType": "pro",
                "rateLimitTier": "default_claude_ai",
            },
            "organizationUuid": org_uuid,
        })

    @staticmethod
    def _make_token_response(access="new-access", refresh="new-refresh",
                             expires_in=3600):
        return json.dumps({
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": expires_in,
            "scope": "user:profile user:inference user:sessions:claude_code",
        }).encode()

    @staticmethod
    def _make_usage_response(h5_pct=12.0, d7_pct=34.0):
        resp = MagicMock()
        resp.read.return_value = json.dumps({
            "five_hour": {"utilization": h5_pct, "resets_at": None},
            "seven_day": {"utilization": d7_pct, "resets_at": None},
        }).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def test_expired_token_is_refreshed_after_the_usage_endpoint_refuses_it(self):
        """The usage request goes first even when the stored expiry has
        passed; the refresh follows the server's 401."""
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        credentials = self._make_credentials(expires_at=now_ms - 1_000)

        token_resp = MagicMock()
        token_resp.read.return_value = self._make_token_response()
        token_resp.__enter__ = lambda s: s
        token_resp.__exit__ = MagicMock(return_value=False)

        usage_resp = self._make_usage_response()
        persist_mock = MagicMock()
        order = []

        def mock_urlopen(req, timeout=0):
            if "oauth/token" in req.full_url:
                order.append("token")
                return token_resp
            if "oauth/usage" in req.full_url:
                bearer = req.get_header("Authorization")
                order.append(bearer)
                if bearer == "Bearer old-access":
                    raise urllib.error.HTTPError(
                        req.full_url, 401, "Unauthorized", hdrs=None, fp=None,
                    )
                return usage_resp
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_usage_for_account(
                "1", "test@example.com", credentials,
                is_active=False,
                persist_credentials=persist_mock,
            )

        assert order == ["Bearer old-access", "token", "Bearer new-access"]
        assert result is not None
        assert result["five_hour"]["pct"] == 12.0
        persist_mock.assert_called_once()
        persisted_creds = persist_mock.call_args[0][2]
        merged = json.loads(persisted_creds)
        assert merged["organizationUuid"] == "org-1"
        assert merged["claudeAiOauth"]["accessToken"] == "new-access"
        assert merged["claudeAiOauth"]["refreshToken"] == "new-refresh"

    def test_retries_401_with_token_refresh(self):
        """Account gets 401, refreshes, retries successfully."""
        credentials = self._make_credentials()

        token_resp = MagicMock()
        token_resp.read.return_value = self._make_token_response()
        token_resp.__enter__ = lambda s: s
        token_resp.__exit__ = MagicMock(return_value=False)

        usage_resp = self._make_usage_response(h5_pct=56.0, d7_pct=78.0)
        usage_calls = 0
        persist_mock = MagicMock()

        def mock_urlopen(req, timeout=0):
            nonlocal usage_calls
            if "oauth/token" in req.full_url:
                return token_resp
            if "oauth/usage" in req.full_url:
                usage_calls += 1
                if usage_calls == 1:
                    assert req.get_header("Authorization") == "Bearer old-access"
                    raise urllib.error.HTTPError(
                        req.full_url, 401, "Unauthorized", hdrs=None, fp=None,
                    )
                assert req.get_header("Authorization") == "Bearer new-access"
                return usage_resp
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_usage_for_account(
                "2", "test@example.com", credentials,
                is_active=False,
                persist_credentials=persist_mock,
            )

        assert result is not None
        assert result["seven_day"]["pct"] == 78.0
        assert usage_calls == 2
        persist_mock.assert_called_once()
        refreshed_oauth = json.loads(persist_mock.call_args[0][2])["claudeAiOauth"]
        assert refreshed_oauth["accessToken"] == "new-access"

    def test_valid_token_fetches_usage_without_refresh(self):
        """Account with valid token fetches usage without refresh."""
        credentials = self._make_credentials()

        usage_resp = self._make_usage_response(h5_pct=10.0, d7_pct=20.0)

        def mock_urlopen(req, timeout=0):
            if "oauth/usage" in req.full_url:
                assert req.get_header("Authorization") == "Bearer old-access"
                return usage_resp
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen), \
             patch("claude_swap.oauth.refresh_oauth_credentials") as refresh_mock:
            result = oauth.fetch_usage_for_account(
                "1", "test@example.com", credentials,
                is_active=False,
            )

        refresh_mock.assert_not_called()
        assert result is not None
        assert result["five_hour"]["pct"] == 10.0

    def test_refresh_failure_returns_none_gracefully(self):
        """If token refresh fails (e.g. revoked), usage returns None."""
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        credentials = self._make_credentials(expires_at=now_ms - 1_000)

        def mock_urlopen(req, timeout=0):
            if "oauth/token" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", hdrs=None, fp=None,
                )
            if "oauth/usage" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", hdrs=None, fp=None,
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_usage_for_account(
                "1", "test@example.com", credentials,
                is_active=False,
            )

        assert result is None

    def test_refreshes_when_scopes_are_missing(self):
        """Refresh should work even when stored credentials have no scopes."""
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        credentials = self._make_credentials(
            expires_at=now_ms - 1_000,
            scopes=None,
        )
        parsed = json.loads(credentials)
        del parsed["claudeAiOauth"]["scopes"]
        credentials = json.dumps(parsed)

        token_resp = MagicMock()
        token_resp.read.return_value = self._make_token_response()
        token_resp.__enter__ = lambda s: s
        token_resp.__exit__ = MagicMock(return_value=False)

        usage_resp = self._make_usage_response()
        persist_mock = MagicMock()

        def mock_urlopen(req, timeout=0):
            if "oauth/token" in req.full_url:
                body = json.loads(req.data.decode())
                assert "scope" not in body
                return token_resp
            if "oauth/usage" in req.full_url:
                if req.get_header("Authorization") == "Bearer old-access":
                    raise urllib.error.HTTPError(
                        req.full_url, 401, "Unauthorized", hdrs=None, fp=None,
                    )
                return usage_resp
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_usage_for_account(
                "1", "test@example.com", credentials,
                is_active=False,
                persist_credentials=persist_mock,
            )

        assert result is not None
        persist_mock.assert_called_once()

    def test_active_account_skips_refresh_even_when_expired(self):
        """Active account with expired token must NOT trigger a refresh POST.

        Claude Code owns the active account's credentials and coordinates its
        own refresh via a lockfile on ~/.claude/ that cswap doesn't honor, so
        cswap must never touch the active account's tokens.
        """
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        credentials = self._make_credentials(expires_at=now_ms - 1_000)

        persist_mock = MagicMock()
        refresh_calls = 0

        def mock_urlopen(req, timeout=0):
            nonlocal refresh_calls
            if "oauth/token" in req.full_url:
                refresh_calls += 1
                raise AssertionError(
                    "Active account must not trigger a refresh POST"
                )
            if "oauth/usage" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", hdrs=None, fp=None,
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_usage_for_account(
                "1", "test@example.com", credentials,
                is_active=True,
                persist_credentials=persist_mock,
            )

        assert refresh_calls == 0
        persist_mock.assert_not_called()
        # Usage call 401'd and there's no retry-with-refresh for active, so None.
        assert result is None

    def test_active_account_401_does_not_retry_with_refresh(self):
        """Active account that 401s returns None without attempting a refresh."""
        credentials = self._make_credentials()

        def mock_urlopen(req, timeout=0):
            if "oauth/token" in req.full_url:
                raise AssertionError(
                    "Active account must not trigger a refresh POST on 401"
                )
            if "oauth/usage" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", hdrs=None, fp=None,
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        persist_mock = MagicMock()
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_usage_for_account(
                "1", "test@example.com", credentials,
                is_active=True,
                persist_credentials=persist_mock,
            )

        assert result is None
        persist_mock.assert_not_called()

    def test_persist_failure_logs_warning_with_recovery_hint(self, caplog, capsys):
        """If the persist callback raises, _persist logs at WARNING level with
        a recovery hint (re-run `cswap --add-account`), not debug, AND prints
        a user-visible warning to stderr, so a ``--json`` payload on stdout
        stays one parseable object.
        """
        import logging

        def boom(acct_num, acct_email, creds):
            raise RuntimeError("disk exploded")

        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            oauth._persist(boom, "1", "test@example.com", "{}")

        warning_records = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "claude-swap"
        ]
        assert len(warning_records) == 1
        msg = warning_records[0].getMessage()
        assert "failed to persist" in msg
        assert "cswap --add-account" in msg
        assert "1" in msg
        assert "test@example.com" in msg

        # Also verify the user-visible printed warning, and that stdout stays clean
        captured = capsys.readouterr()
        assert "failed to save refreshed token" in captured.err
        assert "cswap --add-account" in captured.err
        assert captured.out == ""


class TestClassifyUsageError:
    """Test _classify_usage_error kinds and Retry-After parsing."""

    @staticmethod
    def _http_error(code: int, headers: dict | None = None, body: bytes | None = None):
        import email.message
        import io
        hdrs = None
        if headers is not None:
            hdrs = email.message.Message()
            for k, v in headers.items():
                hdrs[k] = v
        return urllib.error.HTTPError(
            url="https://api.anthropic.com/api/oauth/usage",
            code=code, msg="err", hdrs=hdrs,
            fp=None if body is None else io.BytesIO(body),
        )

    def test_http_codes(self):
        assert oauth._classify_usage_error(self._http_error(429))[0] == "http-429"
        assert oauth._classify_usage_error(self._http_error(500))[0] == "http-500"
        assert oauth._classify_usage_error(self._http_error(401))[0] == "http-401"

    ORG = "oauth_not_allowed_for_organization"
    ORG_BODY = json.dumps({"error": {"details": {"error_code": ORG}}}).encode()

    @pytest.mark.parametrize("code, body, kind", [
        (403, ORG_BODY, ORG),
        (401, ORG_BODY, "http-401"),
        (403, None, "http-403"),
        (403, b"<html>forbidden</html>", "http-403"),
        (403, b'{"error": "x"}', "http-403"),
    ])
    def test_403_org_oauth_policy_names_itself(self, code, body, kind):
        """A 403 whose body carries the server's org-policy code is told apart
        from every other 403; an unreadable or differently shaped body, and any
        other status, keep ``http-<code>``. Retry-After rides along either way."""
        err = self._http_error(code, {"Retry-After": "7"}, body)
        assert oauth._classify_usage_error(err) == (kind, 7.0)

    def test_retry_after_seconds(self):
        kind, retry = oauth._classify_usage_error(
            self._http_error(429, {"Retry-After": "30"})
        )
        assert kind == "http-429"
        assert retry == 30.0

    def test_retry_after_date_form_ignored(self):
        _, retry = oauth._classify_usage_error(
            self._http_error(429, {"Retry-After": "Fri, 04 Jul 2026 12:00:00 GMT"})
        )
        assert retry is None

    def test_retry_after_negative_clamped(self):
        _, retry = oauth._classify_usage_error(
            self._http_error(429, {"Retry-After": "-5"})
        )
        assert retry == 0.0

    def test_no_headers(self):
        kind, retry = oauth._classify_usage_error(self._http_error(429))
        assert (kind, retry) == ("http-429", None)

    def test_timeout(self):
        import socket
        assert oauth._classify_usage_error(TimeoutError())[0] == "timeout"
        assert oauth._classify_usage_error(socket.timeout())[0] == "timeout"
        assert oauth._classify_usage_error(
            urllib.error.URLError(TimeoutError())
        )[0] == "timeout"

    def test_network(self):
        assert oauth._classify_usage_error(
            urllib.error.URLError(ConnectionRefusedError())
        )[0] == "network"

    @pytest.mark.parametrize("reason, kind", [
        (ssl.SSLCertVerificationError(1, "certificate verify failed"), "tls-cert"),
        (ssl.SSLEOFError("EOF occurred in violation of protocol"), "network"),
        (ssl.SSLError("wrong version number"), "network"),
    ])
    def test_refused_certificate_is_told_apart(self, reason, kind):
        """Only a certificate the client refused is ``tls-cert``; a TLS failure
        of any other class stays ``network``, since no CA repairs it."""
        err = urllib.error.URLError(reason)
        assert oauth._classify_usage_error(err) == (kind, None)

    def test_refused_certificate_shows_its_remedy(self):
        """The unavailable line names the fix, not the bare kind."""
        from claude_swap.switcher import _usage_entry_lines
        from claude_swap.usage_store import UsageEntry

        (line,) = _usage_entry_lines(UsageEntry(last_error="tls-cert"))
        assert "SSL_CERT_FILE" in line and "tls-cert" not in line

    def test_bad_response(self):
        try:
            json.loads("not json")
        except json.JSONDecodeError as e:
            assert oauth._classify_usage_error(e)[0] == "bad-response"

    def test_fallback_type_name(self):
        assert oauth._classify_usage_error(ValueError("x"))[0] == "ValueError"


class TestUsageRequestLog:
    """``request_usage_data`` logs one INFO line per request when asked
    (outcome, token tag, slot, process, request and cf-ray ids), never reads a
    body for it, and changes nothing it returns or raises."""

    TOKEN = "sk-ant-oat01-secret"
    TAG = hashlib.sha256(TOKEN.encode()).hexdigest()[:12]
    RATE = json.dumps({"type": "error", "error": {
        "type": "rate_limit_error", "message": "Slow down",
    }}).encode()
    HTTP = staticmethod(TestClassifyUsageError._http_error)

    def _request(self, caplog, **urlopen):
        """Run one request: its INFO lines and what it raised."""
        raised = None
        with patch("claude_swap.oauth.urllib.request.urlopen", **urlopen), \
                caplog.at_level(logging.INFO, logger="claude-swap"):
            try:
                oauth.request_usage_data(self.TOKEN, request_log=True, slot="7")
            except Exception as e:
                raised = e
        return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO], raised

    @staticmethod
    def _ok(headers=None):
        resp = MagicMock(status=200, headers=headers or {})
        resp.read.return_value = b'{"ok": 1}'
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_success_logs_one_line(self, caplog):
        (line,), raised = self._request(
            caplog, return_value=self._ok({"request-id": "req_ok", "cf-ray": "9a8b7c6d-xy"}),
        )
        assert raised is None
        for part in ("http-200", self.TAG, "slot 7", f"pid {os.getpid()}", "request-id req_ok",
                     "cf-ray 9a8b7c6d-xy"):
            assert part in line
        assert self.TOKEN not in line

    @pytest.mark.parametrize("err, present, absent", [
        (HTTP(429, {"request-id": "req_abc\nforged", "X-Request-Id": "xr_1", "Retry-After": "3600"}, RATE),
         ["http-429", "request-id req_abc", "x-request-id xr_1", "retry-after 3600"],
         ["rate_limit_error", "Slow down"]),
        (HTTP(500, {"request-id": "req_5"}, RATE), ["http-500", "request-id req_5"],
         ["rate_limit_error", "retry-after"]),
        (TimeoutError(), ["TimeoutError"], []),
        (urllib.error.URLError(TimeoutError()), ["URLError"], []),
    ])
    def test_failure_logs_one_line_and_reraises(self, caplog, err, present, absent):
        """No body is read, and a log line never carries a newline."""
        (line,), raised = self._request(caplog, side_effect=err)
        assert raised is err
        assert not isinstance(err, urllib.error.HTTPError) or err.fp.tell() == 0
        assert self.TAG in line and self.TOKEN not in line and "\n" not in line
        assert all(p in line for p in present)
        assert not any(a in line for a in absent)

    def test_default_logs_nothing(self, caplog):
        """The trace is opt-in: a plain call sends one request and logs nothing."""
        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=self._ok()), \
                caplog.at_level(logging.DEBUG, logger="claude-swap"):
            assert oauth.request_usage_data(self.TOKEN) == {"ok": 1}
        assert caplog.records == []

    @pytest.mark.parametrize("urlopen", [{"side_effect": HTTP(401)}, {"return_value": _ok()}])
    def test_a_failing_log_line_changes_nothing(self, urlopen):
        with patch.object(oauth._logger, "info", side_effect=RuntimeError("boom")), \
                patch("claude_swap.oauth.urllib.request.urlopen", **urlopen):
            if "side_effect" in urlopen:
                with pytest.raises(urllib.error.HTTPError) as raised:
                    oauth.request_usage_data(self.TOKEN, request_log=True)
                assert raised.value is urlopen["side_effect"]
            else:
                assert oauth.request_usage_data(self.TOKEN, request_log=True) == {"ok": 1}

    @pytest.mark.parametrize("code, headers, body, error, retry_after", [
        (429, {"Retry-After": "3600"}, RATE, "http-429", 3600.0),
        (403, {}, TestClassifyUsageError.ORG_BODY, TestClassifyUsageError.ORG, None),
    ])
    def test_outcome_is_unchanged(self, caplog, code, headers, body, error, retry_after):
        """The log line leaves the 403 body for ``_classify_usage_error``, and
        ``try_fetch_usage_for_account`` passes the option and its slot on."""
        with patch("claude_swap.oauth.urllib.request.urlopen",
                   side_effect=self.HTTP(code, headers, body)), \
                caplog.at_level(logging.INFO, logger="claude-swap"):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", TestTryFetchUsageOutcome._make_credentials(), is_active=False,
                request_log=True,
            )
        assert (outcome.error, outcome.retry_after_s) == (error, retry_after)
        assert "slot 1" in caplog.text


class TestTryFetchUsageOutcome:
    """Test try_fetch_usage_for_account outcome classification."""

    @staticmethod
    def _make_credentials() -> str:
        from datetime import timedelta
        future_ms = int(
            (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000
        )
        return json.dumps({
            "claudeAiOauth": {
                "accessToken": "old-access",
                "refreshToken": "old-refresh",
                "expiresAt": future_ms,
            }
        })

    def test_success_outcome(self):
        resp = MagicMock()
        resp.read.return_value = json.dumps(
            {"five_hour": {"utilization": 12.0, "resets_at": None}}
        ).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)

        with patch("claude_swap.oauth.urllib.request.urlopen", return_value=resp):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._make_credentials(), is_active=False,
            )
        assert outcome.error is None
        assert outcome.usage["five_hour"]["pct"] == 12.0

    def test_429_outcome_carries_retry_after(self, caplog):
        import email.message
        import logging
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "42"
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 429, "Too Many",
            hdrs=hdrs, fp=None,
        )
        with (
            patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err),
            caplog.at_level(logging.WARNING, logger="claude-swap"),
        ):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._make_credentials(), is_active=False,
            )
        assert outcome.usage is None
        assert outcome.error == "http-429"
        assert outcome.retry_after_s == 42.0
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        line = next(m for m in warnings if "http-429" in m)
        # The line users paste into public issues: account number and the
        # server's Retry-After, never the email.
        assert "account 1" in line
        assert "retry-after 42s" in line
        assert "a@b.c" not in line
        # Any 429 = the usage endpoint's own budget, which cumulative polling
        # across cswap surfaces can drain — the log says what is happening.
        # Deliberately not scoped to the token in the wording: the budget is
        # account/org-scoped (see poll_policy), so a re-login does not clear it.
        assert "usage-endpoint budget" in line

    def test_edge_429_warning_names_the_budget(self, caplog):
        import email.message
        import logging
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "0"
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 429, "Too Many",
            hdrs=hdrs, fp=None,
        )
        with (
            patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err),
            caplog.at_level(logging.WARNING, logger="claude-swap"),
        ):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._make_credentials(), is_active=False,
            )
        assert outcome.retry_after_s == 0.0
        line = next(
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and "http-429" in r.getMessage()
        )
        # "Retry-After: 0" is the saturated-budget edge — same hint.
        assert "retry-after 0s" in line
        assert "usage-endpoint budget" in line

    def test_timeout_outcome(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=urllib.error.URLError(TimeoutError()),
        ):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._make_credentials(), is_active=False,
            )
        assert outcome.error == "timeout"

    def test_no_access_token_outcome(self):
        outcome = oauth.try_fetch_usage_for_account(
            "1", "a@b.c", json.dumps({"claudeAiOauth": {}}), is_active=False,
        )
        assert outcome.error == "no-access-token"


def _headers(values: dict):
    import email.message
    hdrs = email.message.Message()
    for key, value in values.items():
        hdrs[key] = value
    return hdrs


# Shape measured on a live setup-token account (values illustrative).
_UNIFIED_HEADERS = {
    "anthropic-ratelimit-unified-status": "allowed",
    "anthropic-ratelimit-unified-5h-status": "allowed",
    "anthropic-ratelimit-unified-5h-utilization": "0.34",
    "anthropic-ratelimit-unified-5h-reset": "1790766000",
    "anthropic-ratelimit-unified-7d-status": "allowed",
    "anthropic-ratelimit-unified-7d-utilization": "0.6",
    "anthropic-ratelimit-unified-7d-reset": "1791154800",
    "anthropic-ratelimit-unified-representative-claim": "five_hour",
}


class TestIsSetupToken:
    def test_add_token_shape(self):
        assert oauth.is_setup_token(
            {"accessToken": "t", "scopes": ["user:inference"]}
        )

    def test_login_with_refresh_token_is_not(self):
        assert not oauth.is_setup_token({
            "accessToken": "t",
            "refreshToken": "r",
            "scopes": ["user:inference"],
        })

    def test_profile_scope_is_not(self):
        assert not oauth.is_setup_token({
            "accessToken": "t",
            "scopes": ["user:inference", "user:profile"],
        })

    def test_missing_scopes_is_not(self):
        # Unknown provenance: keep the endpoint's answer, don't spend quota.
        assert not oauth.is_setup_token({"accessToken": "t"})
        assert not oauth.is_setup_token(None)


class TestParseUnifiedRatelimitHeaders:
    def test_maps_fractions_and_epochs_to_usage_api_shape(self):
        data = oauth.parse_unified_ratelimit_headers(_headers(_UNIFIED_HEADERS))
        assert data["five_hour"]["utilization"] == 34.0
        assert data["seven_day"]["utilization"] == 60.0
        assert datetime.fromisoformat(
            data["five_hour"]["resets_at"]
        ).timestamp() == 1790766000
        # Feeds build_usage_result unchanged.
        usage = oauth.build_usage_result(data)
        assert usage["five_hour"]["pct"] == 34.0
        assert usage["seven_day"]["pct"] == 60.0
        assert "clock" in usage["seven_day"]
        assert "scoped" not in usage

    def test_missing_window_is_left_out(self):
        values = {
            k: v for k, v in _UNIFIED_HEADERS.items() if "-7d-" not in k
        }
        data = oauth.parse_unified_ratelimit_headers(_headers(values))
        assert set(data) == {"five_hour"}

    def test_unusable_reset_keeps_utilization(self):
        values = dict(_UNIFIED_HEADERS)
        values["anthropic-ratelimit-unified-5h-reset"] = "soon"
        data = oauth.parse_unified_ratelimit_headers(_headers(values))
        assert data["five_hour"] == {"utilization": 34.0}

    def test_no_headers(self):
        assert oauth.parse_unified_ratelimit_headers(_headers({})) == {}

    def test_fable_7d_oi_becomes_the_fable_scoped_window(self):
        values = dict(_UNIFIED_HEADERS)
        values["anthropic-ratelimit-unified-7d_oi-utilization"] = "0.82"
        values["anthropic-ratelimit-unified-7d_oi-reset"] = "1791154800"
        usage = oauth.build_usage_result(
            oauth.parse_unified_ratelimit_headers(_headers(values))
        )
        [fable] = usage["scoped"]
        assert fable["name"] == "Fable"
        assert fable["pct"] == 82.0
        assert datetime.fromisoformat(fable["resets_at"]).timestamp() == 1791154800

    def test_rejected_status_is_kept(self):
        values = dict(_UNIFIED_HEADERS)
        values["anthropic-ratelimit-unified-status"] = "rejected"
        values["anthropic-ratelimit-unified-reset"] = "1790766000"
        data = oauth.parse_unified_ratelimit_headers(_headers(values))
        assert datetime.fromisoformat(
            data["rejected"]["resets_at"]
        ).timestamp() == 1790766000


class TestSetupTokenHeaderProbe:
    """Setup-token accounts: the usage endpoint cannot read them, so usage is
    read from the rate-limit headers of a 1-token model request (opt-in)."""

    TOKEN = "sk-ant-oat01-secret-token"
    USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

    def _creds(self) -> str:
        return json.dumps({"claudeAiOauth": {
            "accessToken": self.TOKEN, "scopes": ["user:inference"],
        }})

    def _endpoint_error(self, code: int = 429):
        return urllib.error.HTTPError(
            self.USAGE_URL, code, "Too Many",
            hdrs=_headers({"Retry-After": "318"}), fp=None,
        )

    @staticmethod
    def _ok(headers: dict):
        resp = MagicMock()
        resp.headers = _headers(headers)
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp

    def _route(self, endpoint, probe):
        """urlopen fake: ``endpoint``/``probe`` are a response or an
        exception for the usage GET and the messages POST respectively."""
        calls: list = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            result = probe if req.full_url == oauth.USAGE_PROBE_URL else endpoint
            if isinstance(result, Exception):
                raise result
            return result

        return fake_urlopen, calls

    def _fetch(self, fake_urlopen, creds=None, header_probe=True, **kw):
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=fake_urlopen):
            return oauth.try_fetch_usage_for_account(
                "3", "a@b.c", creds or self._creds(),
                is_active=kw.pop("is_active", False),
                header_probe=header_probe, **kw,
            )

    def _probe_429(self, values: dict):
        return urllib.error.HTTPError(
            oauth.USAGE_PROBE_URL, 429, "Too Many",
            hdrs=_headers(values), fp=None,
        )

    def test_setup_token_skips_the_endpoint_and_probes(self, caplog):
        import logging
        fake, calls = self._route(
            self._endpoint_error(), self._ok(_UNIFIED_HEADERS)
        )
        with caplog.at_level(logging.DEBUG, logger="claude-swap"):
            outcome = self._fetch(fake)

        assert outcome.error is None
        assert outcome.retry_after_s is None
        assert outcome.usage["five_hour"]["pct"] == 34.0
        assert outcome.usage["seven_day"]["pct"] == 60.0
        assert outcome.usage["source"] == oauth.USAGE_SOURCE_HEADERS
        assert "rejected" not in outcome.usage
        # Never the usage endpoint: its inference-only scope cannot read it.
        # One request: the Fable probe is an opt-in of its own.
        assert [c.full_url for c in calls] == [oauth.USAGE_PROBE_URL]
        assert "scoped" not in outcome.usage
        probe = calls[0]
        assert probe.get_method() == "POST"
        assert probe.get_header("Authorization") == f"Bearer {self.TOKEN}"
        assert probe.get_header("Anthropic-beta") == oauth.OAUTH_BETA_HEADER
        assert probe.get_header("Anthropic-version") == "2023-06-01"
        body = json.loads(probe.data)
        assert body["model"] == oauth.USAGE_PROBE_MODEL
        assert body["max_tokens"] == 1
        messages = [r.getMessage() for r in caplog.records]
        assert not any(
            r.levelno >= logging.WARNING for r in caplog.records
        )
        assert not any(self.TOKEN in m for m in messages)

    def _route_by_model(self, by_model: dict):
        """urlopen fake answering each probe by its request's model."""
        calls: list = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            assert req.full_url == oauth.USAGE_PROBE_URL
            result = by_model[json.loads(req.data)["model"]]
            if isinstance(result, Exception):
                raise result
            return result

        return fake_urlopen, calls

    FABLE = "claude-fable-5-1"

    @staticmethod
    def _now() -> float:
        return datetime.now(timezone.utc).timestamp()

    def _fable_headers(self, reset_in_s: int = 3 * 86400, **overrides) -> dict:
        """A Fable response's unified headers: the main ones plus its
        ``7d_oi`` bucket, resetting ``reset_in_s`` from now. ``overrides``
        are header-name suffixes; None removes one."""
        values = {
            **_UNIFIED_HEADERS,
            "anthropic-ratelimit-unified-7d_oi-status": "allowed_warning",
            "anthropic-ratelimit-unified-7d_oi-utilization": "0.97",
            "anthropic-ratelimit-unified-7d_oi-reset": str(
                int(self._now()) + reset_in_s
            ),
        }
        for suffix, value in overrides.items():
            key = f"anthropic-ratelimit-unified-{suffix.replace('__', '-')}"
            if value is None:
                values.pop(key, None)
            else:
                values[key] = value
        return values

    FABLE_CLAIM = "seven_day_overage_included"  # Claude Code's "Fable limit"

    def _fable_refused(self, values: dict, claim: str | None = FABLE_CLAIM):
        """A 429 whose unified status is ``rejected``, naming ``claim`` as
        the limit that refused (None: no claim header)."""
        values = {**values, "anthropic-ratelimit-unified-status": "rejected"}
        key = "anthropic-ratelimit-unified-representative-claim"
        if claim is None:
            values.pop(key, None)
        else:
            values[key] = claim
        return self._probe_429(values)

    def _fable_fetch(self, fable, main=None, **kw):
        """A fetch with ``usage.fableProbe`` on. Returns ``(outcome, models
        asked)``; ``fable``/``main`` are a response or an exception."""
        fake, calls = self._route_by_model({
            oauth.USAGE_PROBE_MODEL: main or self._ok(_UNIFIED_HEADERS),
            self.FABLE: fable,
        })
        outcome = self._fetch(fake, scoped_probe=True, **kw)
        return outcome, [json.loads(c.data)["model"] for c in calls]

    @staticmethod
    def _ts(iso: str) -> float:
        return datetime.fromisoformat(iso).timestamp()

    def test_fable_bucket_is_read_from_a_fable_probe(self):
        """The Haiku probe never carries ``7d_oi``; the Fable probe does."""
        outcome, asked = self._fable_fetch(self._ok(self._fable_headers()))
        usage = outcome.usage
        assert asked == [oauth.USAGE_PROBE_MODEL, self.FABLE]
        assert usage["seven_day"]["pct"] == 60.0
        [fable] = usage["scoped"]
        assert (fable["name"], fable["pct"]) == ("Fable", 97.0)
        assert fable["resets_at"]
        # A bucket with room is asked about again on the next poll.
        assert "probe_after" not in fable

    def test_refused_fable_reads_at_its_limit_whatever_its_pct(self):
        """A rejected Fable probe at 97% is Fable unavailable until its
        bucket resets; 5h/7d stay the main probe's and the account is not
        rejected. Retry-After sets when to ask again, not the row's reset."""
        values = self._fable_headers(**{"7d_oi__status": "rejected"})
        values["Retry-After"] = "600"
        before = self._now()
        outcome, _ = self._fable_fetch(self._fable_refused(values))
        usage = outcome.usage
        assert usage["five_hour"]["pct"] == 34.0
        assert usage["seven_day"]["pct"] == 60.0
        assert "rejected" not in usage
        [fable] = usage["scoped"]
        assert (fable["name"], fable["pct"]) == ("Fable", 100.0)
        assert self._ts(fable["resets_at"]) == int(
            values["anthropic-ratelimit-unified-7d_oi-reset"]
        )
        assert before + 600 <= self._ts(fable["probe_after"]) <= before + 660
        assert oauth.account_headroom(usage) == 40.0
        assert oauth.account_headroom(usage, ["Fable"]) == 0.0

    def test_refused_fable_without_a_utilization_still_shows_its_row(self):
        """No utilization header: the row stays, at 100%, resetting at the
        bucket's own reset, which is also when it is asked about again."""
        reset = int(self._now()) + 2 * 86400
        outcome, _ = self._fable_fetch(self._fable_refused({
            "anthropic-ratelimit-unified-7d_oi-reset": str(reset),
            "anthropic-ratelimit-unified-reset": str(reset - 3600),
        }))
        [fable] = outcome.usage["scoped"]
        assert fable["pct"] == 100.0
        assert self._ts(fable["resets_at"]) == reset
        assert self._ts(fable["probe_after"]) == reset

    @pytest.mark.parametrize("claim", [FABLE_CLAIM, None])
    def test_refused_fable_falls_back_to_the_unified_reset(self, claim):
        reset = int(self._now()) + 86400
        outcome, _ = self._fable_fetch(self._fable_refused({
            "anthropic-ratelimit-unified-reset": str(reset),
        }, claim))
        [fable] = outcome.usage["scoped"]
        assert fable["pct"] == 100.0
        assert self._ts(fable["resets_at"]) == reset
        assert self._ts(fable["probe_after"]) == reset

    def test_refused_fable_naming_no_deadline_is_asked_again_later(self):
        """Neither a reset nor a Retry-After: the row has no reset to show,
        and the next request waits the fallback interval."""
        from claude_swap.poll_policy import SCOPED_PROBE_RETRY_S

        before = self._now()
        outcome, _ = self._fable_fetch(self._fable_refused({}))
        [fable] = outcome.usage["scoped"]
        assert fable["pct"] == 100.0
        assert "resets_at" not in fable
        after = self._ts(fable["probe_after"])
        assert before + SCOPED_PROBE_RETRY_S <= after <= before + SCOPED_PROBE_RETRY_S + 60

    @pytest.mark.parametrize("overrides, pct", [
        # Served past the limit: Claude Code 2.1.322 reads this pair as the
        # request running on usage credits.
        pytest.param(
            {"status": "rejected", "overage__status": "allowed",
             "representative__claim": FABLE_CLAIM}, 100.0,
            id="served-on-credits",
        ),
        pytest.param({"7d_oi__status": "rejected"}, 100.0, id="bucket-status"),
        pytest.param({"7d_oi__utilization": "1.0"}, 100.0, id="at-100"),
        pytest.param({"7d_oi__utilization": "1.2"}, 120.0, id="past-100"),
    ])
    def test_a_served_fable_response_can_say_the_bucket_is_spent(
        self, overrides, pct
    ):
        headers = self._fable_headers(**overrides)
        outcome, _ = self._fable_fetch(self._ok(headers))
        usage = outcome.usage
        [fable] = usage["scoped"]
        assert fable["pct"] == pct
        reset = int(headers["anthropic-ratelimit-unified-7d_oi-reset"])
        assert self._ts(fable["resets_at"]) == reset
        assert self._ts(fable["probe_after"]) == reset
        # One model's bucket says nothing about the account's own windows.
        assert "rejected" not in usage
        assert oauth.account_headroom(usage) == 40.0

    @pytest.mark.parametrize("claim", [
        # The account's own window filled between the two probes.
        "five_hour", "seven_day",
        # The usage credits ran out, as Claude Code 2.1.322 names that limit.
        "overage",
        "seven_day_opus", "a_limit_added_later",
    ])
    @pytest.mark.parametrize("served", [False, True])
    def test_a_rejection_naming_another_limit_is_not_fables(self, claim, served):
        """Only Fable's own claim, or none, makes the unified status speak
        for Fable's bucket. Under any other the row keeps its own figure
        and is asked about again: a bucket wrongly paused stays wrong for
        days, one wrongly asked about is corrected by the next poll."""
        headers = self._fable_headers(
            status="rejected", representative__claim=claim,
            **{"7d_oi__utilization": "0.4", "7d_oi__status": "allowed"},
        )
        headers["Retry-After"] = "600"
        fable = self._ok(headers) if served else self._probe_429(headers)
        outcome, _ = self._fable_fetch(fable)
        [row] = outcome.usage["scoped"]
        assert row["pct"] == 40.0
        assert "probe_after" not in row
        assert "rejected" not in outcome.usage

    def test_another_limits_retry_after_is_not_fables_deadline(self):
        """Spent by its own status, under a refusal the 5h window caused."""
        headers = self._fable_headers(
            status="rejected", **{"7d_oi__status": "rejected"},
        )
        headers["Retry-After"] = "600"
        outcome, _ = self._fable_fetch(self._probe_429(headers))
        [row] = outcome.usage["scoped"]
        assert row["pct"] == 100.0
        assert self._ts(row["probe_after"]) == self._ts(row["resets_at"])

    def _spent_reading(self, **refusal) -> dict:
        """The stored reading after a refused Fable probe."""
        values = self._fable_headers(**{"7d_oi__status": "rejected"})
        values.update(refusal)
        outcome, _ = self._fable_fetch(self._fable_refused(values))
        return outcome.usage

    def test_no_fable_request_while_the_stored_row_is_spent(self):
        """The spent row is carried into the next reading as it is, and
        only the main probe is sent."""
        stored = self._spent_reading()
        outcome, asked = self._fable_fetch(
            self._ok(self._fable_headers()), last_usage=stored
        )
        assert asked == [oauth.USAGE_PROBE_MODEL]
        [kept], [fable] = stored["scoped"], outcome.usage["scoped"]
        for key in ("name", "pct", "resets_at", "probe_after"):
            assert fable[key] == kept[key]
        assert outcome.usage["seven_day"]["pct"] == 60.0
        assert oauth.account_headroom(outcome.usage, ["Fable"]) == 0.0

    def _stored_row(self, **changes) -> dict:
        row = dict(self._spent_reading()["scoped"][0])
        row.update(changes)
        return {"scoped": [row], "source": oauth.USAGE_SOURCE_HEADERS}

    @staticmethod
    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()

    def test_fable_is_asked_again_once_the_pause_ends(self):
        stored = self._stored_row(probe_after=self._iso(self._now() - 1))
        outcome, asked = self._fable_fetch(
            self._ok(self._fable_headers(**{"7d_oi__utilization": "0.02"})),
            last_usage=stored,
        )
        assert asked == [oauth.USAGE_PROBE_MODEL, self.FABLE]
        [fable] = outcome.usage["scoped"]
        assert fable["pct"] == 2.0
        assert "probe_after" not in fable

    @pytest.mark.parametrize("changes", [
        pytest.param(
            lambda now, iso: {"resets_at": iso(now - 1)}, id="its-reset-passed",
        ),
        pytest.param(
            lambda now, iso: {"probe_after": iso(now + 30 * 86400)},
            id="deadline-past-a-week",
        ),
        pytest.param(lambda now, iso: {"probe_after": "soon"}, id="unreadable-deadline"),
        pytest.param(lambda now, iso: {"resets_at": "2026-13-45"}, id="unreadable-reset"),
        pytest.param(lambda now, iso: {"pct": None}, id="no-figure"),
    ])
    def test_a_stored_row_that_cannot_be_trusted_is_not_kept(self, changes):
        """Such a row pauses nothing: Fable is asked and the answer replaces
        it (a reading imported from another machine can carry anything)."""
        stored = self._stored_row(**changes(self._now(), self._iso))
        outcome, asked = self._fable_fetch(
            self._ok(self._fable_headers()), last_usage=stored
        )
        assert asked == [oauth.USAGE_PROBE_MODEL, self.FABLE]
        assert [w["pct"] for w in outcome.usage["scoped"]] == [97.0]

    def test_turning_the_fable_probe_off_drops_a_kept_row(self):
        fake, calls = self._route_by_model({
            oauth.USAGE_PROBE_MODEL: self._ok(_UNIFIED_HEADERS),
        })
        outcome = self._fetch(fake, last_usage=self._spent_reading())
        assert len(calls) == 1
        assert "scoped" not in outcome.usage

    def test_bare_429_on_the_fable_probe_adds_no_row(self):
        """No rejected status proves nothing about Fable, even with a
        utilization header: the main reading stands alone."""
        outcome, _ = self._fable_fetch(
            self._probe_429({**self._fable_headers(), "Retry-After": "30"})
        )
        assert outcome.error is None
        assert outcome.usage["seven_day"]["pct"] == 60.0
        assert "scoped" not in outcome.usage

    def _refused_main(self):
        return self._probe_429({
            **_UNIFIED_HEADERS,
            "anthropic-ratelimit-unified-status": "rejected",
            "Retry-After": "600",
        })

    def test_no_fable_probe_after_a_refused_main_probe(self):
        outcome, asked = self._fable_fetch(
            self._ok(self._fable_headers()), main=self._refused_main()
        )
        assert outcome.usage["rejected"]["retry_after_s"] == 600.0
        assert "scoped" not in outcome.usage
        assert asked == [oauth.USAGE_PROBE_MODEL]

    def test_no_fable_probe_after_a_main_probe_served_past_its_limit(self):
        """A served response can say ``rejected`` too (the account is on
        usage credits): a Fable request would be the same."""
        served = self._ok({
            **_UNIFIED_HEADERS,
            "anthropic-ratelimit-unified-status": "rejected",
            "anthropic-ratelimit-unified-overage-status": "allowed",
        })
        outcome, asked = self._fable_fetch(
            self._ok(self._fable_headers()), main=served
        )
        assert asked == [oauth.USAGE_PROBE_MODEL]
        assert "rejected" in outcome.usage
        assert "scoped" not in outcome.usage

    @pytest.mark.parametrize("main", [
        pytest.param(
            {**_UNIFIED_HEADERS, "Retry-After": "600"}, id="readable-windows",
        ),
        # The reading then drops the account's windows and keeps the refusal.
        pytest.param(
            {"anthropic-ratelimit-unified-5h-status": "rejected",
             "anthropic-ratelimit-unified-7d-utilization": "0.6"},
            id="a-window-without-a-figure",
        ),
    ])
    def test_a_spent_fable_row_survives_a_refused_main_probe(self, main):
        """Otherwise the first reading after the refusal ends would ask
        Fable again, inside its pause."""
        stored = self._spent_reading()
        refused = self._probe_429({
            **main, "anthropic-ratelimit-unified-status": "rejected",
        })
        outcome, asked = self._fable_fetch(
            self._ok(self._fable_headers()), main=refused, last_usage=stored,
        )
        usage = outcome.usage
        assert asked == [oauth.USAGE_PROBE_MODEL]
        [fable] = usage["scoped"]
        assert fable["probe_after"] == stored["scoped"][0]["probe_after"]
        # The kept row does not make a refused account look usable.
        assert "rejected" in usage
        assert oauth.account_headroom(usage) == 0.0
        # The refusal has ended: Fable is still not asked.
        _, asked = self._fable_fetch(
            self._ok(self._fable_headers()), last_usage=usage
        )
        assert asked == [oauth.USAGE_PROBE_MODEL]

    @pytest.mark.parametrize("failure", [
        pytest.param(
            urllib.error.HTTPError(oauth.USAGE_PROBE_URL, 404, "nf", hdrs=None, fp=None),
            id="no-access-to-model",
        ),
        pytest.param(urllib.error.URLError("down"), id="network"),
    ])
    def test_a_failed_fable_probe_keeps_the_main_reading(self, failure):
        outcome, _ = self._fable_fetch(failure)
        assert outcome.error is None
        assert outcome.usage["seven_day"]["pct"] == 60.0
        assert "scoped" not in outcome.usage

    def test_active_account_probes_too(self):
        fake, _ = self._route(self._endpoint_error(), self._ok(_UNIFIED_HEADERS))
        outcome = self._fetch(fake, is_active=True)
        assert outcome.usage["seven_day"]["pct"] == 60.0

    @pytest.mark.parametrize("is_active", [False, True])
    def test_disabled_sends_no_request(self, is_active):
        fake, calls = self._route(self._endpoint_error(), self._ok(_UNIFIED_HEADERS))
        outcome = self._fetch(fake, header_probe=False, is_active=is_active)
        assert outcome.usage is None
        assert outcome.error == "setup-token"
        assert calls == []

    def test_exhausted_account_reads_headers_off_the_429(self):
        values = dict(_UNIFIED_HEADERS)
        values["anthropic-ratelimit-unified-status"] = "rejected"
        values["anthropic-ratelimit-unified-5h-utilization"] = "1.0"
        fake, _ = self._route(self._endpoint_error(), self._probe_429(values))
        outcome = self._fetch(fake)
        assert outcome.error is None
        assert outcome.usage["five_hour"]["pct"] == 100.0
        assert oauth.account_headroom(outcome.usage) == 0.0

    def test_rejected_probe_below_100_is_still_at_its_limit(self, caplog):
        """A 429 whose 5h/7d numbers look healthy (another limit binds) keeps
        the rejection and its Retry-After: never a healthy switch target."""
        import logging
        values = dict(_UNIFIED_HEADERS)  # 5h 34%, 7d 60%
        values["anthropic-ratelimit-unified-status"] = "rejected"
        values["Retry-After"] = "600"
        fake, _ = self._route(self._endpoint_error(), self._probe_429(values))
        before = datetime.now(timezone.utc).timestamp()
        with caplog.at_level(logging.WARNING, logger="claude-swap"):
            outcome = self._fetch(fake)
        usage = outcome.usage
        # Shown as measured...
        assert usage["five_hour"]["pct"] == 34.0
        assert usage["seven_day"]["pct"] == 60.0
        # ...but decided on as at its limit until Retry-After passes.
        assert usage["rejected"]["retry_after_s"] == 600.0
        until = datetime.fromisoformat(usage["rejected"]["resets_at"]).timestamp()
        assert before + 600 <= until <= before + 660
        assert oauth.account_headroom(usage) == 0.0
        assert ("rejected", 100.0, usage["rejected"]["resets_at"]) in (
            oauth.relevant_windows(usage)
        )
        line = next(r.getMessage() for r in caplog.records)
        assert "rejected" in line and "account 3" in line
        assert "a@b.c" not in line and self.TOKEN not in line

    @pytest.mark.parametrize("values", [
        {"Retry-After": "30"},
        # Unified headers but no rejected status: still not a quota refusal.
        {**_UNIFIED_HEADERS, "Retry-After": "30"},
    ])
    def test_bare_429_stays_an_http_429_failure(self, values):
        """Only ``unified-status: rejected`` proves the quota refuses; a bare
        429 is a failure with its Retry-After, never zero headroom."""
        fake, _ = self._route(self._endpoint_error(), self._probe_429(values))
        outcome = self._fetch(fake)
        assert outcome.usage is None
        assert outcome.error == "http-429"
        assert outcome.retry_after_s == 30.0

    def test_revoked_token_surfaces_the_probe_401(self):
        revoked = urllib.error.HTTPError(
            oauth.USAGE_PROBE_URL, 401, "Unauthorized", hdrs=_headers({}), fp=None,
        )
        fake, _ = self._route(self._endpoint_error(), revoked)
        outcome = self._fetch(fake)
        assert outcome.error == "http-401"

    def test_response_without_headers_is_bad_response(self):
        fake, _ = self._route(self._endpoint_error(), self._ok({}))
        outcome = self._fetch(fake)
        assert outcome.usage is None
        assert outcome.error == "bad-response"

    def test_probe_network_error_is_classified(self):
        fake, _ = self._route(
            self._endpoint_error(), urllib.error.URLError(TimeoutError())
        )
        assert self._fetch(fake).error == "timeout"

    def test_login_credentials_never_probe(self):
        """A normal login's 429 is the endpoint budget: back off, don't
        spend the account's quota."""
        from datetime import timedelta
        future_ms = int(
            (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000
        )
        creds = json.dumps({"claudeAiOauth": {
            "accessToken": "a", "refreshToken": "r", "expiresAt": future_ms,
            "scopes": ["user:inference", "user:profile"],
        }})
        fake, calls = self._route(self._endpoint_error(), self._ok(_UNIFIED_HEADERS))
        outcome = self._fetch(fake, creds=creds)
        assert outcome.error == "http-429"
        assert [c.full_url for c in calls] == [self.USAGE_URL]


class TestHeaderReadingDecisions:
    """A header-probe reading gates decisions only when it carries every
    window the decision needs; partial readings read as unknown."""

    H = oauth.USAGE_SOURCE_HEADERS

    def test_partial_reading_is_unknown_not_95_headroom(self):
        # 5h at 5% with no 7d header must not become 95% headroom.
        usage = {"five_hour": {"pct": 5.0}, "source": self.H}
        assert oauth.relevant_windows(usage) == []
        assert oauth.account_headroom(usage) is None

    def test_weekly_only_reading_decides(self):
        # An Ultra account has no 5h window, and its probe carries no 5h header.
        usage = {"seven_day": {"pct": 88.0}, "source": self.H}
        assert oauth.relevant_windows(usage) == [("7d", 88.0, None)]
        assert oauth.account_headroom(usage) == 12.0
        assert oauth.account_headroom(usage, ("Fable",)) is None
        assert oauth.account_headroom(usage, ("all",)) is None
        with_fable = {
            "seven_day": {"pct": 10.0},
            "scoped": [{"name": "Fable", "pct": 70.0}],
            "source": self.H,
        }
        assert oauth.account_headroom(with_fable, ("Fable",)) == 30.0

    def test_endpoint_reading_is_unchanged(self):
        # The endpoint's own partial answers keep today's meaning.
        assert oauth.account_headroom({"five_hour": {"pct": 5.0}}) == 95.0

    def test_complete_reading_decides(self):
        usage = {
            "five_hour": {"pct": 5.0}, "seven_day": {"pct": 60.0}, "source": self.H,
        }
        assert oauth.account_headroom(usage) == 40.0

    def test_fable_switching_needs_the_fable_window(self):
        base = {
            "five_hour": {"pct": 5.0}, "seven_day": {"pct": 10.0}, "source": self.H,
        }
        assert oauth.account_headroom(base, ("Fable",)) is None
        with_fable = {**base, "scoped": [{"name": "Fable", "pct": 70.0}]}
        assert oauth.account_headroom(with_fable, ("fable",)) == 30.0
        # Only Fable's bucket is in the headers: other models and "all" stay
        # unknown rather than passing on the account-wide windows alone.
        assert oauth.account_headroom(with_fable, ("Fable", "Opus")) is None
        assert oauth.account_headroom(with_fable, ("all",)) is None
        # Account-wide switching is unaffected by the per-model window.
        assert oauth.account_headroom(with_fable) == 90.0

    def test_rejection_binds_even_on_a_partial_reading(self):
        from claude_swap import poll_policy
        resets_at = "2030-01-01T00:00:00+00:00"
        usage = {
            "five_hour": {"pct": 5.0},
            "rejected": {"retry_after_s": 60.0, "resets_at": resets_at},
            "source": self.H,
        }
        assert oauth.relevant_windows(usage) == [("rejected", 100.0, resets_at)]
        assert oauth.account_headroom(usage, ("Fable",)) == 0.0
        # Reset scheduling waits for the refusal to end.
        assert poll_policy.limiting_reset_ts(usage) == datetime.fromisoformat(
            resets_at
        ).timestamp()


class TestInvalidGrantPropagation:
    """A dead refresh-token lineage surfaces as error='invalid_grant', distinct
    from a transient 'refresh-failed', so the store can quarantine the account."""

    @staticmethod
    def _expired_credentials(refresh_token_expires_at=None) -> str:
        from datetime import timedelta
        past_ms = int(
            (datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000
        )
        blob = {"claudeAiOauth": {
            "accessToken": "old-access", "refreshToken": "dead-refresh",
            "expiresAt": past_ms,
        }}
        if refresh_token_expires_at is not None:
            blob["claudeAiOauth"]["refreshTokenExpiresAt"] = refresh_token_expires_at
        return json.dumps(blob)

    @staticmethod
    def _valid_credentials(refresh_token_expires_at=None) -> str:
        from datetime import timedelta
        future_ms = int(
            (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000
        )
        blob = {"claudeAiOauth": {
            "accessToken": "good-access", "refreshToken": "dead-refresh",
            "expiresAt": future_ms,
        }}
        if refresh_token_expires_at is not None:
            blob["claudeAiOauth"]["refreshTokenExpiresAt"] = refresh_token_expires_at
        return json.dumps(blob)

    def test_expired_token_with_a_dead_refresh_is_permanent(self):
        """Expired token, server 401, dead refresh: invalid_grant, and the
        usage endpoint is not asked a second time."""
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 401, "Unauthorized",
            hdrs=None, fp=None,
        )
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")) as refresh, \
             patch("claude_swap.oauth.request_usage_data",
                   side_effect=err) as usage:
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._expired_credentials(), is_active=False,
            )
        refresh.assert_called_once()
        assert outcome.error == "invalid_grant"
        assert outcome.struck_fp == oauth.credential_fingerprint(
            self._expired_credentials()
        )
        usage.assert_called_once()

    def test_a_refusal_still_posts_inside_the_grants_expiry_buffer(self):
        """Grant expiring in 60s, inside the 5-minute buffer: after the 401
        the refresh is still attempted: it can still mint an access token
        good for hours."""
        from datetime import timedelta
        soon_ms = int(
            (datetime.now(timezone.utc) + timedelta(seconds=60)).timestamp() * 1000
        )
        creds = self._expired_credentials(refresh_token_expires_at=soon_ms)
        with patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")) as refresh, \
             patch("claude_swap.oauth.request_usage_data",
                   side_effect=_usage_refused()):
            oauth.try_fetch_usage_for_account(
                "1", "a@b.c", creds, is_active=False,
            )
        refresh.assert_called_once()

    def test_401_retry_invalid_grant_is_permanent(self):
        """Valid-looking token, server 401, dead refresh → invalid_grant."""
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 401, "Unauthorized",
            hdrs=None, fp=None,
        )
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._valid_credentials(), is_active=False,
            )
        assert outcome.error == "invalid_grant"

    def test_401_retry_skips_post_when_grant_genuinely_expired(self):
        """Valid-looking access token, server 401, but the refresh grant is
        already past expiry: the 401-retry refresh must not POST either."""
        creds = self._valid_credentials(refresh_token_expires_at=1_600_000_000_000)
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 401, "Unauthorized",
            hdrs=None, fp=None,
        )
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "invalid_grant")) as refresh:
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", creds, is_active=False,
            )
        refresh.assert_not_called()
        assert outcome.error == "invalid_grant"
        assert outcome.struck_fp == oauth.credential_fingerprint(creds)

    def test_transient_refresh_failure_is_not_permanent(self):
        """A transient refresh failure stays 'refresh-failed', not invalid_grant."""
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/usage", 401, "Unauthorized",
            hdrs=None, fp=None,
        )
        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=err), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials",
                   return_value=oauth.RefreshOutcome(None, "transient")):
            outcome = oauth.try_fetch_usage_for_account(
                "1", "a@b.c", self._valid_credentials(), is_active=False,
            )
        assert outcome.error == "refresh-failed"


class TestCredentialFingerprint:
    """Identity fingerprints for stored credentials (issue #117 guard)."""

    def test_stable_across_access_token_rotation(self):
        a = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-old", "refreshToken": "rt-1"}})
        b = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-new", "refreshToken": "rt-1", "expiresAt": 5}})
        assert oauth.credential_fingerprint(a) == oauth.credential_fingerprint(b)

    def test_differs_across_refresh_token_rotation(self):
        a = json.dumps({"claudeAiOauth": {"refreshToken": "rt-1"}})
        b = json.dumps({"claudeAiOauth": {"refreshToken": "rt-2"}})
        assert oauth.credential_fingerprint(a) != oauth.credential_fingerprint(b)

    def test_full_content_fallback_for_api_keys_and_setup_tokens(self):
        api_key = "sk-ant-api03-xyz"
        setup = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-abc"}})
        assert oauth.credential_fingerprint(api_key) is not None
        assert oauth.credential_fingerprint(setup) is not None
        # Never None for real bytes: a None would make every "did it change?"
        # comparison degenerate to "changed".
        assert oauth.credential_fingerprint(api_key) != oauth.credential_fingerprint(setup)

    def test_full_hash_never_collides_with_refresh_hash(self):
        with_rt = json.dumps({"claudeAiOauth": {"refreshToken": "rt-1"}})
        assert oauth.credential_fingerprint(with_rt).startswith("sha256:")
        assert oauth.credential_fingerprint("raw-token").startswith("sha256-full:")

    def test_empty_input_is_none(self):
        assert oauth.credential_fingerprint("") is None


class TestLoginAccountIds:
    """The account ids Claude Code stores inside a login at sign-in."""

    @staticmethod
    def _login(**fields) -> str:
        return json.dumps({"claudeAiOauth": {
            "accessToken": "sk-a", "refreshToken": "rt-a", **fields,
        }})

    def test_both_ids(self):
        login = self._login(accountUuid="acct-1", organizationUuid="org-1")
        assert oauth.login_account_ids(login) == ("acct-1", "org-1")

    def test_account_without_an_organisation(self):
        assert oauth.login_account_ids(self._login(accountUuid="acct-1")) == (
            "acct-1", "",
        )
        login = self._login(accountUuid="acct-1", organizationUuid=None)
        assert oauth.login_account_ids(login) == ("acct-1", "")

    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {"organizationUuid": "org-1"},
            {"accountUuid": ""},
            {"accountUuid": "   "},
            {"accountUuid": None},
            {"accountUuid": 7},
        ],
        ids=["none", "organisation-only", "empty", "blank", "null", "number"],
    )
    def test_no_account_uuid_is_none(self, fields):
        assert oauth.login_account_ids(self._login(**fields)) is None

    @pytest.mark.parametrize(
        "credentials",
        ["", "sk-ant-api03-xyz", "[]", json.dumps({"mcpOAuth": {}})],
        ids=["empty", "api-key", "not-an-object", "no-login"],
    )
    def test_not_a_login_is_none(self, credentials):
        assert oauth.login_account_ids(credentials) is None


class TestTokenAccountParsing:
    """The token endpoint's optional account identity must not be discarded."""

    _make_credentials = staticmethod(TestRefreshOAuthCredentials._make_credentials)

    def _refresh_with_response(self, payload: dict) -> oauth.RefreshOutcome:
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(payload).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response
        ):
            return oauth.try_refresh_oauth_credentials(self._make_credentials())

    def test_token_account_surfaced_when_present(self):
        outcome = self._refresh_with_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "account": {"uuid": "acc-uuid", "email_address": "a@b.c"},
            "organization": {"uuid": "org-uuid"},
        })
        assert outcome.error is None
        assert outcome.token_account == {
            "uuid": "acc-uuid", "email": "a@b.c", "organizationUuid": "org-uuid",
        }

    def test_token_account_absent_is_none(self):
        outcome = self._refresh_with_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
        })
        assert outcome.error is None
        assert outcome.token_account is None

    # Same strict boundary as fetch_oauth_profile: identity is opportunistic
    # and must never break the refresh that carried it — malformed or
    # uuid-less data is None, optional fields normalize to str-or-None.

    def test_token_account_without_uuid_is_none(self):
        outcome = self._refresh_with_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "account": {"email_address": "a@b.c"},
        })
        assert outcome.error is None
        assert outcome.token_account is None

    def test_token_account_non_string_uuid_is_none(self):
        outcome = self._refresh_with_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "account": {"uuid": 12345, "email_address": "a@b.c"},
        })
        assert outcome.error is None
        assert outcome.token_account is None

    def test_token_account_uuid_whitespace_normalized(self):
        """Normalization happens at the boundary so padded uuids never reach
        comparisons or sequence.json backfills."""
        outcome = self._refresh_with_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "account": {"uuid": "  acc-uuid  ", "email_address": "a@b.c"},
        })
        assert outcome.token_account["uuid"] == "acc-uuid"

    def test_token_account_non_string_optionals_normalized(self):
        outcome = self._refresh_with_response({
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "account": {"uuid": "acc-uuid", "email_address": {"weird": 1}},
            "organization": {"uuid": 99},
        })
        assert outcome.error is None
        assert outcome.token_account == {
            "uuid": "acc-uuid", "email": None, "organizationUuid": None,
        }


@pytest.mark.no_oauth_profile_fake
class TestFetchOauthProfile:
    """Access-token → account-identity resolution (/api/oauth/profile)."""

    def _profile_response(self, payload: dict):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(payload).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        return mock_response

    def test_resolves_identity(self):
        seen = {}

        def mock_urlopen(req, timeout=0):
            seen["url"] = req.full_url
            seen["auth"] = req.get_header("Authorization")
            return self._profile_response({
                "account": {"uuid": "acc-uuid", "email": "a@b.c"},
                "organization": {"uuid": "org-uuid"},
            })

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_oauth_profile("sk-live")
        assert result == {
            "uuid": "acc-uuid", "email": "a@b.c", "organizationUuid": "org-uuid",
        }
        assert seen["url"].endswith("/api/oauth/profile")
        assert seen["auth"] == "Bearer sk-live"

    def test_uses_bounded_timeout(self):
        """One bounded call: the profile lookup may only ever add latency,
        never hang a switch."""
        seen = {}

        def mock_urlopen(req, timeout=0):
            seen["timeout"] = timeout
            return self._profile_response({
                "account": {"uuid": "acc-uuid", "email": "a@b.c"},
            })

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            oauth.fetch_oauth_profile("sk-live")
        assert seen["timeout"] == 5

    def test_network_failure_is_unresolvable_not_error(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=urllib.error.URLError("down"),
        ):
            assert oauth.fetch_oauth_profile("sk-live") is None

    def test_missing_account_object_is_unresolvable(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({"unexpected": True}),
        ):
            assert oauth.fetch_oauth_profile("sk-live") is None

    # Strict resolution boundary: the oracle is advisory (None keeps the
    # switch on the fail-open path), so a response only counts as resolved
    # with a non-empty string account.uuid — a schema change must degrade to
    # pre-fix behavior, not to preserve-and-skip.

    def test_missing_uuid_is_unresolvable(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({
                "account": {"email": "a@b.c"},
                "organization": {"uuid": "org-uuid"},
            }),
        ):
            assert oauth.fetch_oauth_profile("sk-live") is None

    def test_non_string_uuid_is_unresolvable(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({
                "account": {"uuid": 12345, "email": "a@b.c"},
            }),
        ):
            assert oauth.fetch_oauth_profile("sk-live") is None

    def test_blank_uuid_is_unresolvable(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({
                "account": {"uuid": "   ", "email": "a@b.c"},
            }),
        ):
            assert oauth.fetch_oauth_profile("sk-live") is None

    def test_malformed_json_is_unresolvable(self):
        mock_response = MagicMock()
        mock_response.read.return_value = b"<!doctype html><html>gateway error"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        with patch(
            "claude_swap.oauth.urllib.request.urlopen", return_value=mock_response,
        ):
            assert oauth.fetch_oauth_profile("sk-live") is None

    def test_uuid_whitespace_normalized_at_boundary(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({
                "account": {"uuid": "  acc-uuid  ", "email": "a@b.c"},
            }),
        ):
            result = oauth.fetch_oauth_profile("sk-live")
        assert result["uuid"] == "acc-uuid"

    def test_valid_uuid_with_missing_email_still_resolves(self):
        """email/organization are optional; uuid is the identity."""
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({
                "account": {"uuid": "acc-uuid"},
            }),
        ):
            result = oauth.fetch_oauth_profile("sk-live")
        assert result == {"uuid": "acc-uuid", "email": None, "organizationUuid": None}

    def test_non_string_optional_fields_are_dropped_not_fatal(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._profile_response({
                "account": {"uuid": "acc-uuid", "email": {"weird": True}},
                "organization": {"uuid": 99},
            }),
        ):
            result = oauth.fetch_oauth_profile("sk-live")
        assert result == {"uuid": "acc-uuid", "email": None, "organizationUuid": None}

    def test_401_is_unresolvable_with_log_file_warning(self, caplog):
        """401 is evidence (the live token can't authenticate) but not proof —
        fail open, and record it at warning level in the log only (the
        console handler exists only under --debug)."""
        import logging

        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/profile", 401,
            "Unauthorized", {}, None,
        )
        with patch(
            "claude_swap.oauth.urllib.request.urlopen", side_effect=err,
        ), caplog.at_level(logging.WARNING, logger="claude-swap"):
            assert oauth.fetch_oauth_profile("sk-live") is None
        assert any(
            "401" in r.message and "pre-fix" in r.message
            for r in caplog.records
        )


@pytest.mark.no_probe_oauth_profile_live_fake
class TestProbeOauthProfileLive:
    """``probe_oauth_profile_live`` is the switch-time liveness oracle:
    unlike ``fetch_oauth_profile`` it must tell a proven 401 apart
    from an unresolvable failure, since only a proven 401 may ever escalate
    to spending a refresh token. Tested directly here: the autouse
    ``block_real_switch_target_probe`` stub replaces it in
    every other test, so a change to its 401/other-4xx/5xx split would
    pass the whole suite silently."""

    def _response(self):
        mock_response = MagicMock()
        mock_response.read.return_value = b"{}"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        return mock_response

    def test_200_is_live(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            return_value=self._response(),
        ):
            assert oauth.probe_oauth_profile_live("sk-live") is True

    @pytest.mark.parametrize(
        "code, reason, verdict",
        [
            (401, "Unauthorized", False),
            # a 403 is not a 401: the credential may be alive with a scope problem,
            # and calling it dead would strike a live account
            (403, "Forbidden", None),
            (500, "Internal Server Error", None),
        ],
    )
    def test_only_a_proven_401_is_dead(self, code, reason, verdict):
        err = urllib.error.HTTPError(
            "https://api.anthropic.com/api/oauth/profile", code, reason, {}, None,
        )
        with patch(
            "claude_swap.oauth.urllib.request.urlopen", side_effect=err,
        ):
            assert oauth.probe_oauth_profile_live("sk-live") is verdict

    def test_timeout_is_no_verdict(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            assert oauth.probe_oauth_profile_live("sk-live") is None

    def test_url_error_is_no_verdict(self):
        with patch(
            "claude_swap.oauth.urllib.request.urlopen",
            side_effect=urllib.error.URLError("down"),
        ):
            assert oauth.probe_oauth_profile_live("sk-live") is None

    def test_a_redirect_is_no_verdict_and_not_followed(self, real_open_no_redirect, monkeypatch):
        """Another address's 401 must not call a live credential dead."""
        with _redirecting_pair(302, elsewhere_answer=(401, b"{}")) as (url, received):
            real_bearer_request = oauth.bearer_request
            monkeypatch.setattr(
                oauth, "bearer_request",
                lambda _url, token, headers: real_bearer_request(url, token, headers),
            )
            assert oauth.probe_oauth_profile_live("sk-live") is None
        assert received == {"first": ["Bearer sk-live"], "elsewhere": []}


class TestInvalidGrantTaxonomy:
    """M3: the permanent invalid_grant verdict requires an RFC 6749 §5.2
    parse — top-level error == "invalid_grant" in the JSON body. Substring
    hits inside other envelopes stay transient; invalid_client is a distinct
    systemic kind, never a dead-token verdict."""

    def _refresh_with_body(self, monkeypatch, code, body):
        import urllib.error, io
        creds = json.dumps({
            "claudeAiOauth": {"refreshToken": "rt-x", "accessToken": "a"}
        })

        def raise_http(*a, **k):
            raise urllib.error.HTTPError(
                "url", code, "err", {}, io.BytesIO(body.encode())
            )

        monkeypatch.setattr(
            "claude_swap.oauth.urllib.request.urlopen", raise_http
        )
        return oauth.try_refresh_oauth_credentials(creds)

    def test_rfc_invalid_grant_is_permanent(self, monkeypatch):
        out = self._refresh_with_body(
            monkeypatch, 400, '{"error": "invalid_grant"}'
        )
        assert out.error == "invalid_grant"

    def test_substring_in_other_envelope_is_transient(self, monkeypatch):
        # the marker appears only inside a nested message — not a §5.2 error
        out = self._refresh_with_body(
            monkeypatch, 400,
            '{"error": "server_error", "detail": "log mentions invalid_grant"}'
        )
        assert out.error == "transient"

    def test_invalid_client_is_systemic_not_dead_token(self, monkeypatch):
        out = self._refresh_with_body(
            monkeypatch, 401, '{"error": "invalid_client"}'
        )
        assert out.error == "invalid_client"

    def test_unparseable_body_is_transient(self, monkeypatch):
        out = self._refresh_with_body(monkeypatch, 400, "<html>oops</html>")
        assert out.error == "transient"

    def test_error_description_variant_still_permanent(self, monkeypatch):
        out = self._refresh_with_body(
            monkeypatch, 400,
            '{"error": "invalid_grant", "error_description": "revoked"}'
        )
        assert out.error == "invalid_grant"


class TestNoRefreshTokenStructuralGuard:
    """M3: ``no_refresh_token`` is permanent only for a structurally complete
    OAuth dict genuinely missing the field — an unparseable/partial blob is
    transient (a torn read must not condemn the slot)."""

    def test_complete_dict_without_rt_is_permanent(self):
        creds = json.dumps({"claudeAiOauth": {"accessToken": "a"}})
        out = oauth.try_refresh_oauth_credentials(creds)
        assert out.error == "no_refresh_token"

    def test_unparseable_blob_is_transient(self):
        out = oauth.try_refresh_oauth_credentials('{"claudeAiOa')  # torn read
        assert out.error == "transient"

    def test_non_dict_payload_is_transient(self):
        out = oauth.try_refresh_oauth_credentials('"just-a-string"')
        assert out.error == "transient"


def _usage_refused() -> urllib.error.HTTPError:
    """The usage endpoint's answer to an expired access token."""
    return urllib.error.HTTPError(
        "https://api.anthropic.com/api/oauth/usage", 401, "Unauthorized",
        hdrs=None, fp=None,
    )


_EXPIRED = json.dumps({
    "claudeAiOauth": {
        "accessToken": "expired",
        "refreshToken": "r",
        "expiresAt": 1,  # long past
    }
})


class TestUsageRequestGoesBeforeTheRefresh:
    """A refresh token is spent once it is sent, so an inactive account's
    token is refreshed only after the usage endpoint has answered 401. A
    request that fails on the way is the sign of a network that would lose
    the refresh's reply too (issue #596)."""

    @pytest.mark.parametrize(
        "failure, kind",
        [
            (TimeoutError("timed out"), "timeout"),
            (urllib.error.URLError("unreachable"), "network"),
            (urllib.error.HTTPError(
                "https://api.anthropic.com/api/oauth/usage", 429, "Too Many",
                hdrs=None, fp=None,
            ), "http-429"),
            (urllib.error.HTTPError(
                "https://api.anthropic.com/api/oauth/usage", 503, "Unavailable",
                hdrs=None, fp=None,
            ), "http-503"),
        ],
        ids=["timeout", "unreachable", "rate-limited", "server-error"],
    )
    def test_no_refresh_when_the_usage_request_gets_no_401(self, failure, kind):
        gate = MagicMock()
        with patch("claude_swap.oauth.request_usage_data", side_effect=failure), \
             patch("claude_swap.oauth.try_refresh_oauth_credentials") as post:
            out = oauth.try_fetch_usage_for_account(
                "1", "a@example.com", _EXPIRED, is_active=False,
                refresh_via=gate,
            )
        gate.assert_not_called()
        post.assert_not_called()
        assert out.usage is None
        assert out.error == kind
        assert out.struck_fp is None

    def test_a_token_the_server_still_takes_is_not_refreshed(self):
        """The stored expiry has passed, but the answer is what counts."""
        gate = MagicMock()
        with patch("claude_swap.oauth.request_usage_data",
                   return_value={"five_hour": {"utilization": 7}}):
            out = oauth.try_fetch_usage_for_account(
                "1", "a@example.com", _EXPIRED, is_active=False,
                refresh_via=gate,
            )
        gate.assert_not_called()
        assert out.error is None
        assert out.usage is not None

    def test_one_refresh_attempt_per_call(self):
        """A refresh that ends without an answer is not tried again in the
        same pass: the store's backoff paces the next one."""
        gate = MagicMock(return_value=oauth.RefreshOutcome(None, "transient"))
        with patch("claude_swap.oauth.request_usage_data",
                   side_effect=_usage_refused()) as usage:
            out = oauth.try_fetch_usage_for_account(
                "1", "a@example.com", _EXPIRED, is_active=False,
                refresh_via=gate,
            )
        gate.assert_called_once()
        usage.assert_called_once()
        assert out.error == "refresh-failed"
        assert out.struck_fp is None


class TestConsumeBusyIsDeterministic:
    """A gate refusal keeps its own kind instead of "refresh-failed".

    `consume-busy` means another process holds the gate; `live-login` means
    the live login holds the same grant; `identity-unreadable` means a corrupt
    session `.claude.json` kept the gate from judging. None is a verdict on
    the token, each has its own note, and the usage endpoint is not asked again.
    """

    @pytest.mark.parametrize(
        "kind", [
            "consume-busy", "live-login", "identity-unreadable",
            "profile-unreadable",
        ]
    )
    def test_a_gate_refusal_keeps_its_kind_and_asks_once(self, kind):
        with patch("claude_swap.oauth.request_usage_data",
                   side_effect=_usage_refused()) as usage:
            out = oauth.try_fetch_usage_for_account(
                "1", "a@example.com", _EXPIRED, is_active=False,
                refresh_via=lambda *_: oauth.RefreshOutcome(None, kind),
            )
        assert out.error == kind, out.error
        assert out.struck_fp is None
        usage.assert_called_once()

    def test_every_deterministic_kind_has_a_note(self):
        """The reason these kinds stay distinct is the note they carry.

        ``try_fetch_usage_for_account`` keeps a deterministic kind rather than
        collapsing it to "refresh-failed" because "ERROR_NOTES renders the
        remedy for each" — a kind with no note renders the bare identifier,
        which is strictly worse than the generic string it displaced.
        """
        from claude_swap.switcher import ERROR_NOTES

        missing = [
            k for k in oauth._DETERMINISTIC_REFRESH_ERRORS if k not in ERROR_NOTES
        ]
        assert not missing, missing

    def test_every_gate_kind_is_registered_or_transient(self):
        """The subset check above is blind to a kind in NEITHER table: it
        only asks whether every registered kind has a note, never whether
        every kind the gate can actually RETURN is registered at all. Such a
        kind falls through ``try_fetch_usage_for_account`` to the usage
        endpoint with a known-expired token — a guaranteed 401 every pass,
        landing as generic "refresh-failed" ("(network?)") — the exact
        misattribution this module's own kinds exist to avoid.

        Derive the population from the source (every literal
        ``RefreshOutcome(None, "<kind>")`` inside the consume gate) rather
        than hand-listing it, so a kind added next month fails this check on
        its own instead of silently joining the blind spot.
        """
        import ast
        import inspect

        from claude_swap import switcher as switcher_mod

        tree = ast.parse(inspect.getsource(switcher_mod))
        gate_names = {"consume_backup_grant", "_consume_backup_grant_locked"}
        kinds = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in gate_names:
                for call in ast.walk(node):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "RefreshOutcome"
                        and len(call.args) >= 2
                        and isinstance(call.args[0], ast.Constant)
                        and call.args[0].value is None
                        and isinstance(call.args[1], ast.Constant)
                        and isinstance(call.args[1].value, str)
                    ):
                        kinds.add(call.args[1].value)

        assert kinds, "derivation found nothing -- the gate's shape moved"
        unregistered = {
            k for k in kinds
            if k != "transient" and k not in oauth._DETERMINISTIC_REFRESH_ERRORS
        }
        assert not unregistered, unregistered


class TestLoginExpiresAtIso:
    def test_refresh_token_expiry_is_reported_as_iso_utc(self):
        creds = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-x", "refreshTokenExpiresAt": 1791421596865,
        }})
        assert oauth.login_expires_at_iso(creds) == "2026-10-08T01:06:36Z"

    @pytest.mark.parametrize("creds", [
        "",
        "not json",
        json.dumps({"claudeAiOauth": {"accessToken": "sk-x"}}),
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": "soon"}}),
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": True}}),
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": 0}}),
        # Epoch seconds, not milliseconds.
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": 1_791_421_596}}),
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": float("nan")}}),
        json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": float("inf")}}),
        json.dumps({"other": {}}),
    ])
    def test_anything_but_a_positive_epoch_is_unknown(self, creds):
        assert oauth.login_expires_at_iso(creds) is None


class TestRefreshTokenSpent:
    """A login is past its end only on a readable millisecond stamp."""

    @pytest.mark.parametrize("stamp", [0, -1, True, 1_600_000_000])
    def test_an_unusable_stamp_is_not_spent(self, stamp):
        creds = json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": stamp}})
        assert oauth.refresh_token_spent(creds) is False

    def test_a_past_millisecond_stamp_is_spent(self):
        creds = json.dumps(
            {"claudeAiOauth": {"refreshTokenExpiresAt": 1_600_000_000_000}}
        )
        assert oauth.refresh_token_spent(creds) is True
