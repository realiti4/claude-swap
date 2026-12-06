"""Tests for ``cswap resets`` (``claude_swap.resets`` and CLI wiring)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from claude_swap import cli, resets
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.usage_store import UsageEntry

BASE_NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def _iso_offset(seconds: float) -> str:
    return datetime.fromtimestamp(BASE_NOW + seconds, tz=timezone.utc).isoformat()


def _acct(
    num: int,
    email: str,
    *,
    active: bool = False,
    alias: str = "",
) -> tuple[int, str, str, str, bool, str, str]:
    return (num, email, "", "", active, "", alias)


def _entry(
    *,
    h5_s: float | None = None,
    d7_s: float | None = None,
    h5_pct: float = 50.0,
    d7_pct: float = 40.0,
    sentinel: str | None = None,
    age_s: float = 10.0,
) -> UsageEntry:
    if sentinel is not None:
        return UsageEntry(sentinel=sentinel)
    usage: dict = {}
    if h5_s is not None:
        usage["five_hour"] = {"pct": h5_pct, "resets_at": _iso_offset(h5_s)}
    if d7_s is not None:
        usage["seven_day"] = {"pct": d7_pct, "resets_at": _iso_offset(d7_s)}
    if not usage:
        return UsageEntry()
    return UsageEntry(last_good=usage, fetched_at=BASE_NOW - age_s, age_s=age_s)


class TestBuildResetRows:
    def test_default_sorts_by_soonest_reset_across_hourly_and_weekly(self):
        accounts = [
            _acct(1, "slow@example.com", alias="slow"),
            _acct(2, "weekly-soon@example.com", alias="weekly-soon"),
            _acct(3, "hourly-soon@example.com", active=True, alias="hourly-soon"),
        ]
        entries = {
            "1": _entry(h5_s=3 * 3600, d7_s=4 * 86400),
            # Weekly reset in 30m beats account 3's 45m hourly reset.
            "2": _entry(h5_s=4 * 3600, d7_s=30 * 60),
            "3": _entry(h5_s=45 * 60, d7_s=2 * 86400),
        }

        rows = resets.build_reset_rows(
            accounts, entries, {}, sort_by="next", now=BASE_NOW
        )
        assert [r.alias for r in rows] == ["weekly-soon", "hourly-soon", "slow"]
        assert rows[0].next_reset_at == _iso_offset(30 * 60)

    def test_hourly_and_weekly_sort_modes(self):
        accounts = [
            _acct(1, "a@example.com", alias="a"),
            _acct(2, "b@example.com", alias="b"),
            _acct(3, "c@example.com", alias="c"),
        ]
        entries = {
            "1": _entry(h5_s=3 * 3600, d7_s=1 * 86400),
            "2": _entry(h5_s=1 * 3600, d7_s=5 * 86400),
            "3": _entry(h5_s=2 * 3600, d7_s=2 * 86400),
        }

        hourly = resets.build_reset_rows(
            accounts, entries, {}, sort_by="hourly", now=BASE_NOW
        )
        weekly = resets.build_reset_rows(
            accounts, entries, {}, sort_by="weekly", now=BASE_NOW
        )

        assert [r.alias for r in hourly] == ["b", "c", "a"]
        assert [r.alias for r in weekly] == ["a", "c", "b"]

    def test_missing_passed_and_sentinel_windows_sort_last_in_slot_order(self):
        accounts = [
            _acct(1, "expired@example.com", alias="expired"),
            _acct(2, "passed@example.com", alias="passed"),
            _acct(3, "ultra@example.com", alias="ultra"),
            _acct(4, "normal@example.com", alias="normal"),
        ]
        entries = {
            "1": _entry(sentinel="token expired"),
            # Both resets already passed in the past -> treated as not upcoming.
            "2": _entry(h5_s=-600, d7_s=-3600),
            # Ultra account: no 5h window, only 7d window.
            "3": _entry(h5_s=None, d7_s=2 * 86400),
            "4": _entry(h5_s=2520, d7_s=3 * 86400),
        }

        by_next = resets.build_reset_rows(
            accounts, entries, {}, sort_by="next", now=BASE_NOW
        )
        assert [r.alias for r in by_next] == ["normal", "ultra", "expired", "passed"]
        assert by_next[3].hourly is not None and by_next[3].hourly.passed is True

        by_hourly = resets.build_reset_rows(
            accounts, entries, {}, sort_by="hourly", now=BASE_NOW
        )
        # Ultra lacks an hourly window, so it trails normal (ordered before expired/passed by weekly tie-break).
        assert [r.alias for r in by_hourly] == ["normal", "ultra", "expired", "passed"]

    def test_decision_grade_hides_overly_stale_readings_in_json(self):
        accounts = [_acct(1, "stale@example.com", alias="stale")]
        # 10 hours old -> older than STALE_OK_S without trust_extended.
        entries = {"1": _entry(h5_s=1800, d7_s=86400, age_s=10 * 3600)}

        human = resets.build_reset_rows(
            accounts, entries, {}, sort_by="next", now=BASE_NOW, decision_grade=False
        )
        machine = resets.build_reset_rows(
            accounts, entries, {}, sort_by="next", now=BASE_NOW, decision_grade=True
        )

        assert human[0].usage_status == "ok"
        assert human[0].hourly is not None
        assert machine[0].usage_status == "unavailable"
        assert machine[0].hourly is None


class TestRenderAndPayload:
    def test_render_table_aligns_columns_and_formats_states(self):
        accounts = [
            _acct(1, "work1@example.com", active=True, alias="work-1"),
            _acct(2, "user2@example.com"),
            _acct(3, "apikey@example.com", alias="key-slot"),
            _acct(4, "old@example.com", alias="old"),
        ]
        entries = {
            "1": _entry(h5_s=42 * 60, d7_s=2 * 86400 + 19 * 3600),
            "2": _entry(h5_s=None, d7_s=22 * 3600),
            "3": _entry(sentinel="api key"),
            "4": _entry(h5_s=-120, d7_s=-3600),
        }
        rows = resets.build_reset_rows(
            accounts,
            entries,
            {"2": True},
            sort_by="next",
            now=BASE_NOW,
        )
        lines = resets.render_resets_table(rows)

        assert len(lines) == 5
        assert "ACCOUNT" in lines[0]
        assert "HOURLY RESET" in lines[0]
        assert "WEEKLY RESET" in lines[0]
        assert "work-1 (active)" in lines[1]
        assert "(in 42m)" in lines[1]
        assert "(in 2d 19h)" in lines[1]
        assert "user2@example.com (disabled)" in lines[2]
        assert "(in 22h 0m)" in lines[2]
        assert "(api key)" in lines[3]
        assert "reset (" in lines[4]

    def test_resets_payload_schema(self):
        accounts = [
            _acct(1, "a@example.com", active=True, alias="work-1"),
            _acct(2, "b@example.com"),
        ]
        entries = {
            "1": _entry(h5_s=3600, d7_s=3 * 86400),
            "2": _entry(h5_s=1800, d7_s=2 * 86400),
        }
        rows = resets.build_reset_rows(
            accounts, entries, {"2": True}, sort_by="hourly", now=BASE_NOW, decision_grade=True
        )
        payload = resets.resets_payload(rows, sort_by="hourly", active_account_number=1)

        assert payload["schemaVersion"] == 1
        assert payload["sortBy"] == "hourly"
        assert payload["activeAccountNumber"] == 1
        assert [a["number"] for a in payload["accounts"]] == [2, 1]
        assert payload["accounts"][0]["disabled"] is True
        assert "alias" not in payload["accounts"][0]
        assert payload["accounts"][1]["alias"] == "work-1"
        assert "disabled" not in payload["accounts"][1]
        assert payload["accounts"][0]["hourly"]["countdown"] == "30m"
        assert payload["accounts"][0]["hourly"]["passed"] is False


class TestResetsCLI:
    def test_empty_store_human_and_json(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.argv", ["cswap", "resets"])
        cli.main()
        assert "No accounts are managed yet." in capsys.readouterr().out

        monkeypatch.setattr("sys.argv", ["cswap", "resets", "--weekly", "--json"])
        cli.main()
        data = json.loads(capsys.readouterr().out)
        assert data == {
            "schemaVersion": 1,
            "sortBy": "weekly",
            "activeAccountNumber": None,
            "accounts": [],
        }

    def test_hourly_and_weekly_are_mutually_exclusive(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["cswap", "resets", "--hourly", "--weekly"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2

    def test_cli_resets_end_to_end_sorting_and_json(self, capsys, monkeypatch):
        switcher = ClaudeAccountSwitcher()
        switcher.sequence_file.parent.mkdir(parents=True, exist_ok=True)
        switcher.sequence_file.write_text(
            json.dumps(
                {
                    "activeAccountNumber": 1,
                    "sequence": [1, 2],
                    "accounts": {
                        "1": {"email": "one@example.com", "alias": "work-1"},
                        "2": {"email": "two@example.com", "alias": "personal"},
                    },
                }
            ),
            encoding="utf-8",
        )

        mock_entries = {
            "1": _entry(h5_s=7200, d7_s=1 * 86400),
            "2": _entry(h5_s=1800, d7_s=4 * 86400),
        }

        real_usage_store = switcher._usage_store.__class__

        with (
            patch.object(
                ClaudeAccountSwitcher,
                "_build_accounts_info",
                return_value=[
                    _acct(1, "one@example.com", active=True, alias="work-1"),
                    _acct(2, "two@example.com", active=False, alias="personal"),
                ],
            ),
            patch.object(
                ClaudeAccountSwitcher,
                "_collect_usage_entries",
                return_value=mock_entries,
            ),
            patch(
                "claude_swap.switcher.UsageStore",
                side_effect=lambda *a, **kw: real_usage_store(
                    *a, **{**kw, "clock": lambda: BASE_NOW}
                ),
            ),
        ):
            # Default / --hourly -> personal (30m) before work-1 (2h)
            monkeypatch.setattr("sys.argv", ["cswap", "resets", "--hourly"])
            cli.main()
            out = capsys.readouterr().out
            assert out.index("personal") < out.index("work-1")

            # --weekly --json -> work-1 (1d) before personal (4d)
            monkeypatch.setattr("sys.argv", ["cswap", "resets", "--weekly", "--json"])
            cli.main()
            data = json.loads(capsys.readouterr().out)
            assert data["sortBy"] == "weekly"
            assert [a["alias"] for a in data["accounts"]] == ["work-1", "personal"]

    def test_help_lists_resets_command(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.argv", ["cswap", "help"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert "resets" in capsys.readouterr().out
