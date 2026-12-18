"""Tests for ``--json`` structured output (issue #63)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import json_output
from claude_swap import oauth
from claude_swap.exceptions import ConfigError, SwitchError
from claude_swap.json_output import (
    SCHEMA_VERSION,
    USAGE_NO_CREDENTIALS,
    USAGE_TOKEN_EXPIRED,
    account_row,
    error_envelope,
    usage_fields,
    usage_to_json,
)
from claude_swap.credentials import ActiveCredentials
from claude_swap.models import Platform
from claude_swap.switcher import ClaudeAccountSwitcher


# --------------------------------------------------------------------------- #
# Serialization helpers
# --------------------------------------------------------------------------- #
class TestJsonHelpers:
    def test_usage_to_json_maps_keys_and_preserves_raw_reset(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=4, seconds=30)).isoformat()
        countdown, clock = oauth.format_reset(resets_at)
        usage = {
            "five_hour": {"pct": 25.0, "resets_at": resets_at,
                          "countdown": "4h", "clock": "02:00"},
            "seven_day": {"pct": 16.0},
            "spend": {"used": 12.5, "limit": 300.0, "pct": 4.0, "currency": "USD",
                      "resets_at": resets_at},
        }
        out = usage_to_json(usage)
        assert out["fiveHour"] == {
            "pct": 25.0, "resetsAt": resets_at,
            "countdown": countdown, "clock": clock,
        }
        # seven_day had no reset → only pct, camelCased key
        assert out["sevenDay"] == {"pct": 16.0}
        assert out["spend"]["used"] == 12.5
        assert out["spend"]["resetsAt"] == resets_at

    def test_usage_to_json_projects_scoped_windows(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=3, seconds=30)).isoformat()
        countdown, clock = oauth.format_reset(resets_at)
        usage = {
            "five_hour": {"pct": 7.0},
            "scoped": [
                {"name": "Fable", "pct": 100.0, "resets_at": resets_at,
                 "countdown": "3h", "clock": "21:59"},
            ],
        }
        out = usage_to_json(usage)
        assert out["scoped"] == [
            {"name": "Fable", "pct": 100.0, "resetsAt": resets_at,
             "countdown": countdown, "clock": clock},
        ]

    def test_usage_to_json_recomputes_countdown_from_resets_at(self):
        # A measurement served from the store hours after its fetch still
        # carries the countdown frozen at fetch time; the JSON projection must
        # derive the live value from resets_at, same as the human view.
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=2, minutes=30)).isoformat()
        usage = {"seven_day": {"pct": 62.0, "resets_at": resets_at,
                               "countdown": "17h 0m", "clock": "stale-clock"}}
        out = usage_to_json(usage)
        assert out["sevenDay"]["countdown"].startswith("2h")
        assert out["sevenDay"]["clock"] != "stale-clock"

    def test_usage_to_json_falls_back_to_cached_strings_without_resets_at(self):
        # Entries persisted by older versions have no resets_at — the
        # fetch-time strings are the best available then.
        usage = {"seven_day": {"pct": 62.0, "countdown": "17h 0m", "clock": "15:59"}}
        out = usage_to_json(usage)
        assert out["sevenDay"] == {"pct": 62.0, "countdown": "17h 0m", "clock": "15:59"}

    def test_usage_to_json_falls_back_on_unparseable_resets_at(self):
        usage = {"seven_day": {"pct": 62.0, "resets_at": "not-a-date",
                               "countdown": "17h 0m", "clock": "15:59"}}
        out = usage_to_json(usage)
        assert out["sevenDay"]["countdown"] == "17h 0m"
        assert out["sevenDay"]["clock"] == "15:59"

    def test_usage_to_json_recomputes_spend_strings(self):
        resets_at = (datetime.now(timezone.utc) + timedelta(hours=2, seconds=30)).isoformat()
        countdown, clock = oauth.format_reset(resets_at)
        usage = {"spend": {"used": 1.0, "limit": 10.0, "pct": 10.0, "currency": "USD",
                           "resets_at": resets_at,
                           "countdown": "stale", "clock": "stale-clock"}}
        out = usage_to_json(usage)
        assert out["spend"]["countdown"] == countdown
        assert out["spend"]["clock"] == clock

    def test_usage_to_json_adds_pace_fields_when_fetched_at_given(self):
        # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=6)).isoformat()
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert out["sevenDay"]["aheadOfPace"] is True
        assert out["sevenDay"]["expectedPct"] == pytest.approx(14.3, abs=0.1)
        assert "projectedExhaustionAt" in out["sevenDay"]
        assert out["sevenDay"]["willLastToReset"] is False  # 50% after 1/7 of the week won't last

    def test_usage_to_json_pace_fields_on_scoped_windows(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=6)).isoformat()
        usage = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": resets_at}]}
        out = usage_to_json(usage, fetched_at=now)
        assert out["scoped"][0]["aheadOfPace"] is True

    def test_usage_to_json_five_hour_never_gets_pace_fields(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(hours=4)).isoformat()
        usage = {"five_hour": {"pct": 90.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert "aheadOfPace" not in out["fiveHour"]
        assert "expectedPct" not in out["fiveHour"]

    def test_usage_to_json_no_pace_fields_without_fetched_at(self):
        usage = {"seven_day": {"pct": 50.0, "resets_at":
                                (datetime.now(timezone.utc) + timedelta(days=6)).isoformat()}}
        out = usage_to_json(usage)
        assert "aheadOfPace" not in out["sevenDay"]

    def test_usage_to_json_no_pace_fields_within_suppression_window(self):
        now = 1_700_000_000.0
        resets_at = (datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(days=7, hours=-1)).isoformat()
        usage = {"seven_day": {"pct": 50.0, "resets_at": resets_at}}
        out = usage_to_json(usage, fetched_at=now)
        assert "aheadOfPace" not in out["sevenDay"]

    def test_usage_fields_variants(self):
        from claude_swap.json_output import (
            USAGE_KEYCHAIN_UNAVAILABLE,
            USAGE_NO_CREDENTIALS,
            USAGE_RELOGIN_REQUIRED,
            USAGE_TOKEN_EXPIRED,
        )

        assert usage_fields({"five_hour": {"pct": 1.0}})[0] == "ok"
        assert usage_fields({"five_hour": {"pct": 1.0}})[1] == {"fiveHour": {"pct": 1.0}}
        assert usage_fields(USAGE_NO_CREDENTIALS) == ("no_credentials", None)
        assert usage_fields("no credentials") == ("no_credentials", None)
        assert usage_fields(USAGE_TOKEN_EXPIRED) == ("token_expired", None)
        assert usage_fields(USAGE_KEYCHAIN_UNAVAILABLE) == ("keychain_unavailable", None)
        assert usage_fields(USAGE_RELOGIN_REQUIRED) == ("relogin_required", None)
        assert usage_fields(None) == ("unavailable", None)

    def test_error_envelope_shape(self):
        env = error_envelope(SwitchError("boom"))
        assert env == {
            "schemaVersion": SCHEMA_VERSION,
            "error": {"type": "SwitchError", "message": "boom"},
        }

    def test_account_row_includes_alias_when_set(self):
        from claude_swap.json_output import account_row

        row = account_row(1, "a@x.com", "", "", True, None, alias="dev")
        assert row["alias"] == "dev"

    def test_account_row_omits_alias_when_unset(self):
        from claude_swap.json_output import account_row

        row = account_row(1, "a@x.com", "", "", True, None)
        assert "alias" not in row

    def test_account_row_includes_login_expiry_when_known(self):
        from claude_swap.json_output import account_row

        row = account_row(
            1, "a@x.com", "", "", True, None, login_expires_at="2026-10-08T01:06:36Z"
        )
        assert row["loginExpiresAt"] == "2026-10-08T01:06:36Z"

    def test_account_row_omits_login_expiry_when_unknown(self):
        from claude_swap.json_output import account_row

        assert "loginExpiresAt" not in account_row(1, "a@x.com", "", "", True, None)

    def test_account_row_carries_usable_at_only_when_given(self):
        row = account_row(1, "a@x.com", "", "", True, None, usable_at="2026-12-07T15:12:00Z")
        assert row["usableAt"] == "2026-12-07T15:12:00Z"
        assert "usableAt" not in account_row(1, "a@x.com", "", "", True, None)


# --------------------------------------------------------------------------- #
# --list --json
# --------------------------------------------------------------------------- #
class TestListJson:
    def test_empty_list_no_prompt(self, temp_home: Path):
        """No accounts in JSON mode returns an empty payload — never prompts."""
        switcher = ClaudeAccountSwitcher()
        with patch.object(switcher, "_first_run_setup") as first_run, \
             patch("builtins.input") as fake_input:
            payload = switcher.list_accounts(json_output=True)
        first_run.assert_not_called()
        fake_input.assert_not_called()
        assert payload == {
            "schemaVersion": SCHEMA_VERSION,
            "activeAccountNumber": None,
            "accounts": [],
        }

    def test_list_payload(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-backup"}})
        usage = {
            "five_hour": {"pct": 10.0, "resets_at": "2026-01-01T00:00:00Z",
                          "countdown": "1h", "clock": "01:00"},
        }

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(usage)):
            payload = switcher.list_accounts(json_output=True)

        # Method itself prints nothing — the CLI serializes.
        assert capsys.readouterr().out == ""
        assert payload["schemaVersion"] == SCHEMA_VERSION
        assert payload["activeAccountNumber"] == 1  # live-resolved active slot
        acct1 = next(a for a in payload["accounts"] if a["number"] == 1)
        assert acct1["active"] is True
        assert acct1["usageStatus"] == "ok"
        assert acct1["usage"]["fiveHour"]["resetsAt"] == "2026-01-01T00:00:00Z"

    def test_list_payload_includes_alias(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        sample_sequence_data["accounts"]["1"]["alias"] = "dev"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=""), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.list_accounts(json_output=True)

        by_num = {a["number"]: a for a in payload["accounts"]}
        assert by_num[1]["alias"] == "dev"
        assert "alias" not in by_num[2]

    def test_list_payload_reports_login_expiry_from_the_stored_credential(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """``loginExpiresAt`` comes from ``refreshTokenExpiresAt`` on each slot's own
        credential, and is absent for a login that never recorded one."""
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        backup_creds = json.dumps({"claudeAiOauth": {
            "accessToken": "sk-backup", "refreshTokenExpiresAt": 1791421596865,
        }})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=backup_creds), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.list_accounts(json_output=True)

        by_num = {a["number"]: a for a in payload["accounts"]}
        assert "loginExpiresAt" not in by_num[1]
        assert by_num[2]["loginExpiresAt"] == "2026-10-08T01:06:36Z"

    def test_usage_status_no_credentials_and_unavailable(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        # Account 1 active with creds but the fetch fails (None → unavailable);
        # account 2 has no backup creds (→ no_credentials).
        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=""), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.list_accounts(json_output=True)

        by_num = {a["number"]: a for a in payload["accounts"]}
        assert by_num[1]["usageStatus"] == "unavailable"
        assert by_num[1]["usage"] is None
        assert by_num[2]["usageStatus"] == "no_credentials"

    @pytest.mark.parametrize(
        "age_s,expected_status", [(100.0, "ok"), (400.0, "ok"), (4000.0, "unavailable")]
    )
    def test_stale_usage_is_decision_gated_in_json(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, age_s: float, expected_status: str,
    ):
        """JSON serves last-good only while decision-grade.

        With the refetch failing, staleness past STALE_OK_S is deliberate
        (stale-on-error) and stays decision-grade — but a script keying on
        usageStatus == "ok" must never act on arbitrarily old data: past
        TRUST_MAX_AGE_S the row reports unavailable even though the human
        view still shows the last-seen numbers with age.
        """
        import time as time_mod

        from claude_swap.usage_store import FetchRecord, UsageStore

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        backdated = UsageStore(
            switcher.backup_dir / "cache", clock=lambda: time_mod.time() - age_s
        )
        backdated.record(
            {"1": FetchRecord(usage={"five_hour": {"pct": 25.0}})},
            {"1": ("test@example.com", "")},
        )

        # The stale entry is due for a refetch, but the fetch fails — the
        # store keeps serving the old measurement.
        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_read_account_credentials", return_value=""), \
             patch("claude_swap.oauth.try_fetch_usage_for_account",
                   return_value=oauth.UsageOutcome(None, error="timeout")):
            payload = switcher.list_accounts(json_output=True)

        row = next(a for a in payload["accounts"] if a["number"] == 1)
        assert row["usageStatus"] == expected_status
        if expected_status == "ok":
            assert row["usage"]["fiveHour"]["pct"] == 25.0
            assert row["usageAgeSeconds"] >= age_s
            assert "lastGoodUsage" not in row
        else:
            assert row["usage"] is None
            assert "usageFetchedAt" not in row
            assert row["lastGoodUsage"]["fiveHour"]["pct"] == 25.0
            assert row["lastGoodAgeSeconds"] >= age_s
            assert row["lastGoodFetchedAt"].endswith("Z")
            # The failed refetch is why the row is unavailable, so it says so.
            assert row["usageError"] == "timeout"
            assert row["usageRetryAt"].endswith("Z")


def _iso_in(seconds: float) -> str:
    return (
        (datetime.now(timezone.utc) + timedelta(seconds=seconds))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


class TestListJsonUsableAt:
    """``usableAt`` on every ``list --json``, and ``--usable-first`` ordering."""

    @pytest.fixture
    def switcher(self, temp_home: Path, mock_claude_config: Path, sample_sequence_data: dict):
        accounts = sample_sequence_data["accounts"]
        accounts["1"]["email"] = "test@example.com"
        for num in (3, 4):
            accounts[str(num)] = {"email": f"account{num}@example.com", "uuid": f"uuid-{num}"}
        sample_sequence_data["sequence"] = [1, 2, 3, 4]
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        return switcher

    def _entries(self, *, age_3: float = 0.0) -> dict:
        """Slot 1 waits on its weekly limit, slot 2 has no reading, slot 3
        waits on its 5h limit, slot 4 is usable."""
        from claude_swap.usage_store import UsageEntry

        def measured(usage: dict, age_s: float = 0.0) -> UsageEntry:
            return UsageEntry(last_good=usage, fetched_at=time.time() - age_s, age_s=age_s)

        return {
            "1": measured({
                "five_hour": {"pct": 20.0, "resets_at": _iso_in(600)},
                "seven_day": {"pct": 100.0, "resets_at": _iso_in(86400 + 1800)},
            }),
            "2": UsageEntry(sentinel=USAGE_TOKEN_EXPIRED),
            "3": measured(
                {
                    "five_hour": {"pct": 100.0, "resets_at": _iso_in(40 * 60)},
                    "seven_day": {"pct": 60.0, "resets_at": _iso_in(4 * 86400)},
                },
                age_s=age_3,
            ),
            "4": measured({"five_hour": {"pct": 30.0, "resets_at": _iso_in(3600)}}),
        }

    def _payload(self, switcher, entries, **kwargs) -> dict:
        creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-test"}})
        with patch.object(switcher, "_read_credentials", return_value=creds), \
             patch.object(switcher, "_read_account_credentials", return_value=creds), \
             patch.object(switcher, "_collect_usage_entries", return_value=entries):
            return switcher.list_accounts(json_output=True, **kwargs)

    def test_usable_at_marks_accounts_at_a_limit_in_the_usual_order(self, switcher):
        payload = self._payload(switcher, self._entries())
        assert [a["number"] for a in payload["accounts"]] == [1, 2, 3, 4]
        by_num = {a["number"]: a for a in payload["accounts"]}
        # The resetsAt of the window holding the account, as the API sent it.
        assert by_num[1]["usableAt"] == by_num[1]["usage"]["sevenDay"]["resetsAt"]
        assert by_num[3]["usableAt"] == by_num[3]["usage"]["fiveHour"]["resetsAt"]
        assert "usableAt" not in by_num[2]
        assert "usableAt" not in by_num[4]

    def test_usable_first_orders_the_accounts(self, switcher):
        payload = self._payload(switcher, self._entries(), usable_first=True)
        assert [a["number"] for a in payload["accounts"]] == [4, 3, 1, 2]
        assert payload["activeAccountNumber"] == 1

    def test_a_reading_too_old_to_act_on_counts_as_unknown(self, switcher):
        # The JSON judges the decision-grade reading, as its ``usage`` does.
        payload = self._payload(switcher, self._entries(age_3=4000.0), usable_first=True)
        assert [a["number"] for a in payload["accounts"]] == [4, 1, 2, 3]
        row = payload["accounts"][-1]
        assert row["usageStatus"] == "unavailable"
        assert "usableAt" not in row


# --------------------------------------------------------------------------- #
# --status --json
# --------------------------------------------------------------------------- #
class TestStatusJson:
    def test_status_no_active(self, temp_home: Path):
        switcher = ClaudeAccountSwitcher()
        assert switcher.status(json_output=True) == {
            "schemaVersion": SCHEMA_VERSION,
            "active": None,
        }

    def test_status_unmanaged(self, temp_home: Path, mock_claude_config: Path):
        switcher = ClaudeAccountSwitcher()
        payload = switcher.status(json_output=True)
        assert payload["active"] == {"email": "test@example.com", "managed": False}

    def test_status_managed(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        usage = {"five_hour": {"pct": 25.0, "resets_at": "2026-01-01T00:00:00Z",
                               "countdown": "1h", "clock": "01:00"}}

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(usage)):
            payload = switcher.status(json_output=True)

        assert capsys.readouterr().out == ""
        active = payload["active"]
        assert active["number"] == 1
        assert active["managed"] is True
        assert active["usageStatus"] == "ok"
        assert active["usage"]["fiveHour"]["resetsAt"] == "2026-01-01T00:00:00Z"
        assert payload["totalManagedAccounts"] == 2

    def test_status_managed_includes_display_grade_last_good(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        import time as time_mod

        from claude_swap.usage_store import UsageEntry

        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        fetched_at = time_mod.time() - 4000
        entry = UsageEntry(
            last_good={"five_hour": {"pct": 25.0}},
            fetched_at=fetched_at,
            age_s=4000.0,
            last_error="http-429",
            backoff_until=time_mod.time() + 3600,
        )

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch.object(switcher, "_active_account_usage", return_value=(entry, None)):
            payload = switcher.status(json_output=True)

        active = payload["active"]
        assert active["usageStatus"] == "unavailable"
        assert active["usage"] is None
        assert active["lastGoodUsage"]["fiveHour"]["pct"] == 25.0
        assert active["lastGoodAgeSeconds"] == 4000.0
        assert active["usageError"] == "http-429"
        assert active["usageRetryAt"].endswith("Z")

    def test_status_managed_includes_alias(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
        sample_sequence_data["accounts"]["1"]["alias"] = "dev"
        active_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-active"}})

        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)

        with patch.object(switcher, "_read_active_credentials",
                          return_value=ActiveCredentials(active_creds, False)), \
             patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)):
            payload = switcher.status(json_output=True)

        assert payload["active"]["alias"] == "dev"


# --------------------------------------------------------------------------- #
# --switch / --switch-to --json
# --------------------------------------------------------------------------- #
def _two_account_stores(temp_home: Path, sample_sequence_data: dict):
    """Switcher with accounts 1 (active) & 2, backed by in-memory cred/config stores."""
    sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher.platform = Platform.LINUX
    switcher._write_json(switcher.sequence_file, sample_sequence_data)

    live_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-1", "refreshToken": "rt-1"}})
    (temp_home / ".claude" / ".credentials.json").write_text(live_creds)

    creds_store = {
        ("1", "test@example.com"): live_creds,
        ("2", "account2@example.com"): json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-2", "refreshToken": "rt-2"}}
        ),
    }
    configs_store = {
        ("1", "test@example.com"): json.dumps(
            {"oauthAccount": {"emailAddress": "test@example.com", "accountUuid": "test-uuid-1234"}}
        ),
        ("2", "account2@example.com"): json.dumps(
            {"oauthAccount": {"emailAddress": "account2@example.com", "accountUuid": "uuid-2"}}
        ),
    }
    return switcher, creds_store, configs_store, {"creds": live_creds}


def _install_patches(switcher, creds_store, configs_store, live_state):
    patches = [
        patch.object(switcher, "_read_account_credentials",
                     side_effect=lambda n, e, **_kw: creds_store.get((str(n), e), "")),
        # The strict reader must answer from the same double: a caller that
        # asks absent-vs-unreadable would otherwise bypass it entirely and
        # read the real (empty) store.
        patch.object(switcher, "_read_account_credentials_ex",
                     side_effect=lambda n, e, **_kw: (creds_store.get((str(n), e), ""), False)),
        patch.object(switcher, "_write_account_credentials",
                     side_effect=lambda n, e, c: creds_store.__setitem__((str(n), e), c)),
        patch.object(switcher, "_read_account_config",
                     side_effect=lambda n, e: configs_store.get((str(n), e), "")),
        patch.object(switcher, "_write_account_config",
                     side_effect=lambda n, e, c: configs_store.__setitem__((str(n), e), c)),
        patch.object(switcher, "_read_credentials",
                     side_effect=lambda: live_state.get("creds", "")),
        patch.object(switcher, "_write_credentials",
                     side_effect=lambda c: live_state.__setitem__("creds", c)),
        # Don't make network calls from the (suppressed) post-switch usage path.
        patch("claude_swap.oauth.try_fetch_usage_for_account", return_value=oauth.UsageOutcome(None)),
    ]
    for p in patches:
        p.start()
    return patches


class TestSwitchJson:
    def test_switch_to_result_no_leakage(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        patches = _install_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("2", json_output=True)
        finally:
            for p in patches:
                p.stop()

        # No human output leaked onto stdout — the method only returns the dict.
        assert capsys.readouterr().out == ""
        assert result["switched"] is True
        assert result["strategy"] == "direct"
        assert result["reason"] == "switched"
        assert result["from"] == {"number": 1, "email": "test@example.com"}
        assert result["to"] == {"number": 2, "email": "account2@example.com"}
        assert result["warnings"] == []

    def test_switch_to_already_active_short_circuits(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """--switch-to onto the active account is a no-op: no mutation at all."""
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        patches = _install_patches(switcher, creds, configs, live)
        try:
            with patch.object(switcher, "_perform_switch") as perform:
                result = switcher.switch_to("1", json_output=True)
        finally:
            for p in patches:
                p.stop()
        perform.assert_not_called()  # short-circuited before any write
        assert result["switched"] is False
        assert result["reason"] == "already-active"
        assert result["from"] == result["to"] == {"number": 1, "email": "test@example.com"}

    def test_switch_to_force_self_activation_reports_activated(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        """--switch-to <current> --force rewrites creds from the stored backup:
        switched stays identity-based (false) but reason says 'activated'."""
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        creds[("1", "test@example.com")] = json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-imported-1", "refreshToken": "rt-imported-1"}}
        )
        patches = _install_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("1", json_output=True, force=True)
        finally:
            for p in patches:
                p.stop()

        assert capsys.readouterr().out == ""
        assert result["switched"] is False
        assert result["reason"] == "activated"
        assert result["from"] == result["to"] == {"number": 1, "email": "test@example.com"}
        assert result["message"].startswith("Activated Account-1")
        # The live login was really rewritten from the stored backup.
        assert json.loads(live["creds"])["claudeAiOauth"]["accessToken"] == "sk-imported-1"

    def test_switch_to_force_cross_slot_reports_switched(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict, capsys,
    ):
        """A cross-slot force is a real switch; reason reports the outcome,
        not the skipped-backup mechanism."""
        switcher, creds, configs, live = _two_account_stores(temp_home, sample_sequence_data)
        slot1_before = creds[("1", "test@example.com")]
        patches = _install_patches(switcher, creds, configs, live)
        try:
            result = switcher.switch_to("2", json_output=True, force=True)
        finally:
            for p in patches:
                p.stop()

        assert capsys.readouterr().out == ""
        assert result["switched"] is True
        assert result["reason"] == "switched"
        assert result["from"] == {"number": 1, "email": "test@example.com"}
        assert result["to"] == {"number": 2, "email": "account2@example.com"}
        # Backup-current was skipped: slot 1's stored creds are untouched.
        assert creds[("1", "test@example.com")] == slot1_before

    def test_noop_from_equals_to(
        self, temp_home: Path, mock_claude_config: Path,
    ):
        """Every switched:false payload reports from == to (the current account)."""
        single = {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {"1": {"email": "test@example.com", "uuid": "u1",
                               "added": "2024-01-01T00:00:00Z"}},
        }
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, single)
        result = switcher.switch(json_output=True)
        assert result["switched"] is False
        assert result["from"] == result["to"] == {"number": 1, "email": "test@example.com"}

    def test_switch_to_from_unmanaged_account(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """Current live account unmanaged → --switch-to proceeds, from.number is null."""
        # Managed accounts use other emails; the live account (test@example.com)
        # is not among them.
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher.platform = Platform.LINUX
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        live_creds = json.dumps({"claudeAiOauth": {"accessToken": "sk-x"}})
        (temp_home / ".claude" / ".credentials.json").write_text(live_creds)
        creds = {("2", "account2@example.com"): json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-2"}})}
        configs = {("2", "account2@example.com"): json.dumps(
            {"oauthAccount": {"emailAddress": "account2@example.com", "accountUuid": "uuid-2"}})}
        patches = _install_patches(switcher, creds, configs, {"creds": live_creds})
        try:
            result = switcher.switch_to("2", json_output=True)
        finally:
            for p in patches:
                p.stop()
        assert result["switched"] is True
        assert result["from"] == {"number": None, "email": "test@example.com"}
        assert result["to"]["number"] == 2

    def test_switch_to_ambiguous_email_raises(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data_with_org: dict,
    ):
        """Ambiguous email in JSON mode raises (no interactive prompt)."""
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data_with_org)
        with patch("builtins.input") as fake_input:
            with pytest.raises(ConfigError, match="ambiguous"):
                switcher.switch_to("user@example.com", json_output=True)
        fake_input.assert_not_called()

    def test_switch_only_one_account(
        self, temp_home: Path, mock_claude_config: Path,
    ):
        single = {
            "activeAccountNumber": 1,
            "lastUpdated": "2024-01-01T00:00:00Z",
            "sequence": [1],
            "accounts": {"1": {"email": "test@example.com", "uuid": "u1",
                               "added": "2024-01-01T00:00:00Z"}},
        }
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, single)
        result = switcher.switch(json_output=True)
        assert result["switched"] is False
        assert result["reason"] == "only-one-account"

    def test_switch_unmanaged_account_is_noop_without_add(
        self, temp_home: Path, mock_claude_config: Path,
        sample_sequence_data: dict,
    ):
        """Plain --switch from an unmanaged account: structured no-op, no auto-add."""
        # Live account (test@example.com) not in the managed set.
        switcher = ClaudeAccountSwitcher()
        switcher._setup_directories()
        switcher._write_json(switcher.sequence_file, sample_sequence_data)
        with patch.object(switcher, "add_account") as add:
            result = switcher.switch(json_output=True)
        add.assert_not_called()
        assert result["switched"] is False
        assert result["reason"] == "unmanaged-account"
        assert result["from"] == {"number": None, "email": "test@example.com"}


class TestAccountRowFailure:
    """The additive ``usageError``/``usageRetryAt`` fields on --list rows."""

    def test_unavailable_row_names_its_failure_and_retry(self):
        row = account_row(
            2, "b@example.com", "", "", False, None,
            last_error="http-429", backoff_until=1_800_000_000.0,
        )
        assert row["usageStatus"] == "unavailable"
        assert row["usageError"] == "http-429"
        assert row["usageRetryAt"] == "2027-01-15T08:00:00Z"

    def test_lapsed_backoff_leaves_only_the_error(self):
        row = account_row(2, "b@example.com", "", "", False, None, last_error="timeout")
        assert row["usageError"] == "timeout"
        assert "usageRetryAt" not in row

    def test_no_failure_adds_nothing(self):
        row = account_row(2, "b@example.com", "", "", False, None)
        assert "usageError" not in row
        assert "usageRetryAt" not in row

    @pytest.mark.parametrize(
        "entry", [{"five_hour": {"pct": 5.0}}, USAGE_TOKEN_EXPIRED, USAGE_NO_CREDENTIALS]
    )
    def test_explained_rows_do_not_repeat_an_old_failure(self, entry):
        """A served measurement or a sentinel already says what the row is;
        a failure left over from an earlier pass would only contradict it."""
        row = account_row(
            2, "b@example.com", "", "", False, entry,
            usage_fetched_at=1_800_000_000.0,
            last_error="http-429", backoff_until=1_800_000_000.0,
        )
        assert "usageError" not in row
        assert "usageRetryAt" not in row


class TestAccountRowDisabled:
    """The additive ``disabled`` field on --list rows."""

    def test_disabled_true_included(self):
        row = account_row(2, "b@example.com", "", "", False, None, disabled=True)
        assert row["disabled"] is True

    def test_disabled_absent_by_default(self):
        row = account_row(1, "a@example.com", "", "", False, None)
        assert "disabled" not in row


class TestUsageFromJson:
    """``list --json`` usage read back into the internal dict (import-usage)."""

    INTERNAL = {
        "five_hour": {"pct": 12.0, "resets_at": "2099-01-01T05:00:00+00:00"},
        "seven_day": {"pct": 40.0, "resets_at": "2099-01-07T00:00:00+00:00"},
        "spend": {"used": 5.0, "limit": 50.0, "pct": 10.0, "currency": "USD",
                  "resets_at": "2099-02-01T00:00:00+00:00"},
        "scoped": [{"name": "Fable", "pct": 30.0,
                    "resets_at": "2099-01-07T00:00:00+00:00"}],
    }

    def test_round_trips_what_the_api_measured(self):
        import time

        from claude_swap.json_output import usage_from_json, usage_to_json

        back = usage_from_json(usage_to_json(self.INTERNAL, fetched_at=time.time()))
        # Pace fields are dropped; countdown/clock are rebuilt from resets_at,
        # the way a fresh fetch writes them.
        windows = (back["five_hour"], back["seven_day"], back["spend"], back["scoped"][0])
        for window in windows:
            assert window.pop("countdown") and window.pop("clock")
        assert back == self.INTERNAL

    def test_header_probe_reading_keeps_its_source_and_rejection(self):
        """An imported setup-token reading must still read as partial or
        refused on the other machine, not as a healthy endpoint reading."""
        from claude_swap.json_output import usage_from_json, usage_to_json

        internal = {
            "five_hour": {"pct": 5.0},
            "rejected": {"retry_after_s": 60.0,
                         "resets_at": "2099-01-01T05:00:00+00:00"},
            "source": oauth.USAGE_SOURCE_HEADERS,
        }
        exported = usage_to_json(internal)
        assert exported["source"] == "headers"
        assert exported["rejected"] == {
            "retryAfterS": 60.0, "resetsAt": "2099-01-01T05:00:00+00:00",
        }
        back = usage_from_json(exported)
        back["five_hour"].pop("countdown", None)
        back["five_hour"].pop("clock", None)
        assert back == internal
        assert oauth.account_headroom(back) == 0.0
        partial = usage_from_json({"fiveHour": {"pct": 5}, "source": "headers"})
        assert oauth.account_headroom(partial) is None

    def test_a_spent_fable_row_keeps_its_probe_pause(self):
        """Without it the importing machine would ask Fable again on its
        next poll, where the reading's own machine does not."""
        from claude_swap.json_output import usage_from_json, usage_to_json

        internal = {
            "seven_day": {"pct": 40.0},
            "scoped": [{
                "name": "Fable", "pct": 100.0,
                "resets_at": "2099-01-01T05:00:00+00:00",
                "probe_after": "2099-01-01T04:00:00+00:00",
            }],
            "source": oauth.USAGE_SOURCE_HEADERS,
        }
        exported = usage_to_json(internal)
        assert exported["scoped"][0]["probeAfter"] == "2099-01-01T04:00:00+00:00"
        back = usage_from_json(exported)
        assert back["scoped"][0]["probe_after"] == "2099-01-01T04:00:00+00:00"
        # A row with room carries no such field.
        assert "probeAfter" not in usage_to_json(
            {"scoped": [{"name": "Fable", "pct": 40.0}]}
        )["scoped"][0]

    @pytest.mark.parametrize("bad", [5, "soon", ""])
    def test_an_unreadable_probe_pause_is_refused(self, bad):
        from claude_swap.json_output import usage_from_json

        with pytest.raises(ValueError, match="probeAfter"):
            usage_from_json(
                {"scoped": [{"name": "Fable", "pct": 100, "probeAfter": bad}]}
            )

    def test_a_window_without_a_reset_keeps_its_pct(self):
        from claude_swap.json_output import usage_from_json

        assert usage_from_json({"fiveHour": {"pct": 3}}) == {"five_hour": {"pct": 3.0}}

    @pytest.mark.parametrize("window, key, other", [
        ("five_hour", "fiveHour", "seven_day"), ("seven_day", "sevenDay", "five_hour"),
    ])
    @pytest.mark.parametrize("resets_at", [None, "2099-01-01T05:00:00+00:00"])
    def test_a_window_without_a_figure_round_trips(self, window, key, other, resets_at):
        # ``list --json`` emits ``"pct": null`` for a window reported without a
        # utilization figure; ``cswap import-usage`` must read that document back.
        import time

        from claude_swap.json_output import usage_from_json, usage_to_json

        internal = {
            window: {"pct": None},
            other: {"pct": 40.0, "resets_at": "2099-01-07T00:00:00+00:00"},
        }
        if resets_at:
            internal[window]["resets_at"] = resets_at
        exported = usage_to_json(internal, fetched_at=time.time())
        assert exported[key]["pct"] is None
        back = usage_from_json(exported)
        for entry in back.values():
            entry.pop("countdown", None)
            entry.pop("clock", None)
        assert back == internal

    @pytest.mark.parametrize("usage", [
        None,
        {},
        {"fiveHour": {"pct": "12"}},
        {"fiveHour": {"pct": -1}},
        {"fiveHour": {"pct": float("nan")}},
        {"fiveHour": {"pct": True}},
        {"fiveHour": {}},
        {"fiveHour": {"pct": None, "resetsAt": "next tuesday"}},
        {"spend": {"pct": None, "used": 1, "limit": 2, "currency": "USD"}},
        {"scoped": [{"name": "Fable", "pct": None}]},
        # a header probe never reports a window without a figure
        {"fiveHour": {"pct": None}, "sevenDay": {"pct": 5}, "source": "headers"},
        {"sevenDay": {"pct": 1, "resetsAt": "next tuesday"}},
        {"spend": {"pct": 1, "used": 1, "currency": "USD"}},
        {"scoped": [{"pct": 1}]},
        {"scoped": {"name": "Fable", "pct": 1}},
        {"source": "headers"},
        {"rejected": "yes"},
        {"rejected": {"retryAfterS": "30"}},
    ])
    def test_malformed_usage_is_refused(self, usage):
        from claude_swap.json_output import usage_from_json

        with pytest.raises(ValueError):
            usage_from_json(usage)


class TestTokenFields:
    def _account_tokens(self):
        from claude_swap.token_windows import AccountTokens, Figure

        return AccountTokens(
            period=Figure(1_764_000_000.0, 10, 1, True),
            anchor="subscription",
            five_hour=None,
            seven_day=Figure(1_764_100_000.0, 5, 2, False),
            scoped={"Fable": Figure(1_764_100_000.0, 3, 1, True)},
        )

    def test_tokens_to_json_omits_windows_without_a_figure(self):
        out = json_output.tokens_to_json(self._account_tokens())
        assert out == {
            "anchor": "subscription",
            "period": {"start": "2025-11-24T16:00:00Z", "sent": 10, "received": 1, "complete": True},
            "sevenDay": {"start": "2025-11-25T19:46:40Z", "sent": 5, "received": 2, "complete": False},
            "scoped": [{"name": "Fable", "start": "2025-11-25T19:46:40Z", "sent": 3, "received": 1, "complete": True}],
        }

    def test_tokens_to_json_carries_the_previous_period_after_the_period(self):
        from dataclasses import replace

        from claude_swap.token_windows import AccountTokens, Figure

        def at(*args):
            return datetime(*args, tzinfo=timezone.utc).timestamp()

        account_tokens = AccountTokens(
            period=Figure(at(2026, 12, 3, 6), 10, 1, True),
            anchor="subscription",
            five_hour=None,
            seven_day=Figure(at(2026, 12, 5, 6), 5, 2, False),
            scoped={},
            previous=Figure(at(2026, 11, 3, 6), 0, 0, False, at(2026, 12, 3, 6)),
        )
        out = json_output.tokens_to_json(account_tokens)
        assert list(out) == ["anchor", "period", "previousPeriod", "sevenDay"]
        assert out["previousPeriod"] == {
            "start": "2026-11-03T06:00:00Z", "end": "2026-12-03T06:00:00Z", "sent": 0, "received": 0,
            "complete": False,
        }
        assert list(out["previousPeriod"]) == ["start", "end", "sent", "received", "complete"]
        # Only a period that has closed has an end.
        assert list(out["period"]) == ["start", "sent", "received", "complete"]
        assert "previousPeriod" not in json_output.tokens_to_json(replace(account_tokens, previous=None))

    def test_account_row_carries_tokens_only_when_given(self):
        base = dict(number=1, email="a@x", org_name="", org_uuid="", active=False, usage_entry=None)
        assert "tokens" not in json_output.account_row(**base)
        row = json_output.account_row(**base, tokens=self._account_tokens())
        assert row["tokens"]["anchor"] == "subscription"
        assert "usage" in row  # the usage object is untouched

    def test_token_payload_fields_go_with_the_figures(self):
        from claude_swap.tokens import Coverage

        assert json_output.token_payload_fields(None) == {}
        fields = json_output.token_payload_fields(Coverage(1_764_000_000.0, None, 0, 1_761_000_000.0, 0.0))
        assert list(fields) == ["tokenScan", "accountsEstimated"]
        assert fields["accountsEstimated"] is True
        assert "skipped" not in fields["tokenScan"] and "failed" not in fields["tokenScan"]
        # A skipped or failed count is stated, with no figures to estimate.
        assert json_output.token_payload_fields(None, failed=True) == {
            "tokenScan": json_output.token_scan_to_json(None, failed=True)}

    def test_token_scan_to_json(self):
        from claude_swap.tokens import Coverage

        done = json_output.token_scan_to_json(Coverage(1_764_000_000.0, None, 0, 1_761_000_000.0, 0.0))
        assert done == {
            "scannedAt": "2025-11-24T16:00:00Z", "complete": True,
            "pendingUntil": None, "historyFrom": "2025-10-20T22:40:00Z",
        }
        never = json_output.token_scan_to_json(Coverage(None, None, 0, None, 0.0))
        assert never == {"scannedAt": None, "complete": False, "pendingUntil": None, "historyFrom": None}
        assert json_output.token_scan_to_json(None, skipped=True) == {**never, "skipped": True}
        assert json_output.token_scan_to_json(None, failed=True) == {**never, "failed": True}


class TestTokenGraphJson:
    """The ``cswap tokens --graph --json`` document (token_graph_to_json)."""

    @staticmethod
    def at(*args) -> float:
        return datetime(*args, tzinfo=timezone.utc).timestamp()

    def _window(self, start, end, sent=300, *, complete=True, approximate=False, current=False):
        from claude_swap.token_series import Window

        return Window(start, end, sent, 7, 200, 50, complete, approximate, current)

    def _coverage(self, **kw):
        from claude_swap.tokens import Coverage

        fields = dict(scanned_at=self.at(2026, 12, 20, 8, 40), pending_until=None, pending_bytes=0,
                      history_from=self.at(2026, 11, 9, 6), ingest_from=self.at(2026, 12, 12, 8),
                      models_from=self.at(2026, 11, 11, 13))
        fields.update(kw)
        return Coverage(**fields)

    def _account(self, **kw):
        from claude_swap.token_series import AccountSeries, GraphAccount, Series

        at = self.at
        billing = Series("billing", (
            self._window(at(2026, 11, 10, 6), at(2026, 12, 10, 6), complete=False),
            self._window(at(2026, 12, 10, 6), at(2027, 1, 10, 6), current=True),
        ))
        reading = dict(pct=73.0, resets_at="2026-12-22T14:00:00.512000Z", fetched_at=at(2026, 12, 20, 8, 30))
        seven_day = Series("7d", (
            self._window(at(2026, 12, 8, 14), at(2026, 12, 15, 14)),
            self._window(at(2026, 12, 15, 14), at(2026, 12, 22, 14), current=True),
        ), **reading)
        fable = Series("Fable", (self._window(at(2026, 12, 15, 14), at(2026, 12, 22, 14), current=True),),
                       **{**reading, "pct": 99.0})
        five_hour = Series("5h", (
            self._window(at(2026, 12, 19, 21, 10), at(2026, 12, 20, 2, 10), approximate=True),
            self._window(at(2026, 12, 20, 6, 20), at(2026, 12, 20, 11, 20), current=True),
        ), 61.0, "2026-12-20T11:20:00.310000Z", at(2026, 12, 20, 8, 30), True)
        series = dict(billing=billing, anchor="subscription", seven_day=seven_day, scoped=(fable,),
                      five_hour=five_hour)
        series.update(kw)
        return GraphAccount(8, "team@example.com", "dev", "Acme", {"plan": {}}, AccountSeries(**series))

    def _graph(self, *accounts, coverage=None, failed=False):
        from claude_swap.token_series import TokenGraph

        return TokenGraph(tuple(accounts), coverage, self.at(2026, 12, 20, 8, 40), failed=failed)

    def _fields(self, start, end, *, cache=True, complete=True, approximate=False, current=False):
        return {"start": start, "end": end, "sent": 300, "received": 7,
                "cacheRead": 200 if cache else None, "cacheWrite": 50 if cache else None,
                "complete": complete, "approximate": approximate, "current": current}

    def test_every_window_of_each_row_with_the_reading_it_was_placed_by(self):
        doc = json_output.token_graph_to_json(self._graph(self._account(), coverage=self._coverage()))
        reading = {"pct": 73.0, "usageFetchedAt": "2026-12-20T08:30:00Z",
                   "resetsAt": "2026-12-22T14:00:00.512000Z"}
        assert doc == {
            "schemaVersion": 1,
            "accountsEstimated": True,
            "graph": {"accounts": [{
                "number": 8,
                "email": "team@example.com",
                "alias": "dev",
                "billing": {"anchor": "subscription", "windows": [
                    # It starts before modelsFrom, which the cache counts need.
                    self._fields("2026-11-10T06:00:00Z", "2026-12-10T06:00:00Z", cache=False, complete=False),
                    self._fields("2026-12-10T06:00:00Z", "2027-01-10T06:00:00Z", current=True),
                ]},
                "sevenDay": {**reading, "windows": [
                    self._fields("2026-12-08T14:00:00Z", "2026-12-15T14:00:00Z"),
                    self._fields("2026-12-15T14:00:00Z", "2026-12-22T14:00:00Z", current=True),
                ]},
                "scoped": [{"name": "Fable", **reading, "pct": 99.0, "windows": [
                    self._fields("2026-12-15T14:00:00Z", "2026-12-22T14:00:00Z", current=True),
                ]}],
                "fiveHour": {"pct": 61.0, "usageFetchedAt": "2026-12-20T08:30:00Z",
                             "resetsAt": "2026-12-20T11:20:00.310000Z", "rebuildConfirmed": True, "windows": [
                                 self._fields("2026-12-19T21:10:00Z", "2026-12-20T02:10:00Z", approximate=True),
                                 self._fields("2026-12-20T06:20:00Z", "2026-12-20T11:20:00Z", current=True),
                             ]},
            }]},
            "tokenScan": {"scannedAt": "2026-12-20T08:40:00Z", "complete": True, "pendingUntil": None,
                          "historyFrom": "2026-11-09T06:00:00Z", "modelsFrom": "2026-11-11T13:00:00Z"},
        }

    def test_the_keys_come_in_a_fixed_order(self):
        doc = json_output.token_graph_to_json(self._graph(self._account(), coverage=self._coverage()))
        assert list(doc) == ["schemaVersion", "accountsEstimated", "graph", "tokenScan"]
        [account] = doc["graph"]["accounts"]
        assert list(account) == ["number", "email", "alias", "billing", "sevenDay", "scoped", "fiveHour"]
        assert list(account["billing"]) == ["anchor", "windows"]
        assert list(account["sevenDay"]) == ["pct", "usageFetchedAt", "resetsAt", "windows"]
        assert list(account["scoped"][0]) == ["name", "pct", "usageFetchedAt", "resetsAt", "windows"]
        assert list(account["fiveHour"]) == ["pct", "usageFetchedAt", "resetsAt", "rebuildConfirmed", "windows"]
        assert list(account["fiveHour"]["windows"][0]) == [
            "start", "end", "sent", "received", "cacheRead", "cacheWrite", "complete", "approximate", "current"]
        assert list(doc["tokenScan"]) == ["scannedAt", "complete", "pendingUntil", "historyFrom", "modelsFrom"]
        # The document is plain JSON.
        assert json.loads(json.dumps(doc)) == doc

    def test_what_the_account_or_its_reading_lacks_is_left_out(self):
        from claude_swap.token_series import Series

        idle = Series("5h", (), 0.0, None, None, False)
        account = self._account(seven_day=None, scoped=(), five_hour=idle)
        account = type(account)(3, "x@example.com", None, None, None, account.series)
        [row] = json_output.token_graph_to_json(self._graph(account, coverage=self._coverage()))["graph"]["accounts"]
        assert list(row) == ["number", "email", "billing", "fiveHour"]
        # A reading kept without its fetch time, of an idle window with no reset.
        assert row["fiveHour"] == {"pct": 0.0, "rebuildConfirmed": False, "windows": []}
        # A window the usage API reported without a figure keeps its null.
        series = self._account().series
        null = type(series.seven_day)("7d", series.seven_day.windows, None, None, None)
        [row] = json_output.token_graph_to_json(
            self._graph(self._account(seven_day=null), coverage=self._coverage()))["graph"]["accounts"]
        assert list(row["sevenDay"]) == ["pct", "windows"] and row["sevenDay"]["pct"] is None

    def test_a_row_whose_reading_places_no_window_keeps_an_empty_list(self):
        from claude_swap.token_series import Series

        # Weekly readings that name no reset, with none recorded: no window to place.
        fetched = self.at(2026, 12, 20, 8, 30)
        account = self._account(seven_day=Series("7d", (), 0.0, None, fetched),
                                scoped=(Series("Fable", (), 0.0, None, fetched),))
        [row] = json_output.token_graph_to_json(self._graph(account, coverage=self._coverage()))["graph"]["accounts"]
        reading = {"pct": 0.0, "usageFetchedAt": "2026-12-20T08:30:00Z", "windows": []}
        assert row["sevenDay"] == reading
        assert row["scoped"] == [{"name": "Fable", **reading}]

    def test_each_window_keeps_its_flags_and_the_account_its_confirmation(self):
        from dataclasses import replace

        five_hour = self._account().series.five_hour

        def five_hour_row(approximate: bool) -> dict:
            windows = tuple(replace(window, approximate=approximate) for window in five_hour.windows)
            account = self._account(five_hour=replace(five_hour, windows=windows))
            return json_output.token_graph_to_json(
                self._graph(account, coverage=self._coverage()))["graph"]["accounts"][0]["fiveHour"]

        # Every window shown was placed by a reading: the account's rebuilds stay confirmed.
        placed = five_hour_row(False)
        assert placed["rebuildConfirmed"] is True
        assert [window["approximate"] for window in placed["windows"]] == [False, False]
        # Every window rebuilt, the running one too.
        rebuilt = five_hour_row(True)
        assert [(window["approximate"], window["current"]) for window in rebuilt["windows"]] == [
            (True, False), (True, True)]

    @pytest.mark.parametrize("offset, known", [(-3600, False), (-1, False), (0, True), (3600, True)])
    def test_cache_counts_are_null_for_a_window_that_starts_before_models_from(self, offset, known):
        models_from = self.at(2026, 11, 11, 13)
        window = self._window(models_from + offset, models_from + offset + 7 * 86400)
        account = self._account(billing=type(self._account().series.billing)("billing", (window,)))
        [row] = json_output.token_graph_to_json(
            self._graph(account, coverage=self._coverage(models_from=models_from)))["graph"]["accounts"]
        [fields] = row["billing"]["windows"]
        assert (fields["cacheRead"], fields["cacheWrite"]) == ((200, 50) if known else (None, None))
        assert fields["sent"] == 300

    def test_without_a_history_start_no_window_has_cache_counts(self):
        coverage = self._coverage(history_from=None, models_from=None, pending_until=self.at(2026, 12, 20, 8))
        doc = json_output.token_graph_to_json(self._graph(self._account(), coverage=coverage))
        account = doc["graph"]["accounts"][0]
        rows = [account["billing"], account["sevenDay"], *account["scoped"], account["fiveHour"]]
        assert {(w["cacheRead"], w["cacheWrite"]) for row in rows for w in row["windows"]} == {(None, None)}
        assert doc["tokenScan"] == {"scannedAt": "2026-12-20T08:40:00Z", "complete": False,
                                    "pendingUntil": "2026-12-20T08:00:00Z", "historyFrom": None, "modelsFrom": None}

    def test_with_nothing_to_draw_the_document_says_why(self):
        empty = {"schemaVersion": 1, "graph": {"accounts": []}}
        # No account managed, or no transcripts and no ledger here.
        assert json_output.token_graph_to_json(None) == empty
        assert json_output.token_graph_to_json(self._graph()) == empty
        # An error stopped the read: no figures to estimate.
        assert json_output.token_graph_to_json(self._graph(failed=True)) == {
            "schemaVersion": 1, "graph": {"accounts": []},
            "tokenScan": {"scannedAt": None, "complete": False, "pendingUntil": None, "historyFrom": None,
                          "modelsFrom": None, "failed": True},
        }
