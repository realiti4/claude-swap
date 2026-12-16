import json
from pathlib import Path

from claude_swap import menubar
from claude_swap.codex_usage import read_codex_usage


def _event(pct, resets_at=1_900_000_000, minutes=10080, balance="120.5", ts="2026-12-15T10:00:00Z"):
    return json.dumps({
        "timestamp": ts,
        "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": {
            "limit_id": "codex",
            "primary": {"used_percent": pct, "window_minutes": minutes, "resets_at": resets_at},
            "secondary": None,
            "credits": {"has_credits": True, "unlimited": False, "balance": balance},
            "plan_type": "prolite",
        }},
    })


def _session(root: Path, day: str, name: str, lines: list[str]) -> Path:
    folder = root / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("\n".join(lines) + "\n")
    return path


def test_reads_the_last_reading_of_the_newest_session(tmp_path: Path):
    _session(tmp_path, "2026/12/14", "old.jsonl", [_event(40.0)])
    _session(tmp_path, "2026/12/15", "new.jsonl", [_event(70.0), '{"type":"other"}', _event(89.0)])
    usage = read_codex_usage(tmp_path)
    assert usage["seven_day"]["pct"] == 89.0
    assert usage["seven_day"]["resets_at"].startswith("2030-03-17")
    assert usage["credits"] == 120.5
    assert "five_hour" not in usage


def test_a_short_window_fills_the_session_slot(tmp_path: Path):
    _session(tmp_path, "2026/12/15", "a.jsonl", [_event(12.0, minutes=300)])
    assert read_codex_usage(tmp_path)["five_hour"]["pct"] == 12.0


def test_no_sessions_means_no_card(tmp_path: Path):
    assert read_codex_usage(tmp_path) is None
    assert menubar.codex_card(None, 90) is None
    assert menubar.codex_label(None) is None


def test_codex_card_shows_credits_beside_its_name(tmp_path: Path):
    _session(tmp_path, "2026/12/15", "a.jsonl", [_event(95.0, balance="55695.44")])
    card = menubar.codex_card(read_codex_usage(tmp_path), 90, now=1_800_000_000)
    assert card.name == "Codex"
    assert card.email == "55,695 credits"
    assert not card.active
    assert [(w.label, w.pct, w.level) for w in card.windows] == [("Weekly", 95.0, "high")]


def test_codex_joins_the_all_accounts_title(tmp_path: Path):
    _session(tmp_path, "2026/12/15", "a.jsonl", [_event(89.0)])
    [cell] = menubar.title_cells([menubar.codex_row(read_codex_usage(tmp_path))], now=1_800_000_000)
    assert (cell.label, cell.five_hour, cell.seven_day, cell.active) == ("Codex", None, 89.0, False)
