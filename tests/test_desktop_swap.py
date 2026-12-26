"""Tests for ``claude_swap.desktop_swap``: the normal Desktop app follows the
active account.

Nothing here starts or quits an app: the process list, the quit and the start
are stand-ins, and every path is under ``tmp_path``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from claude_swap import desktop_swap as ds

APP = "/Applications/Claude.app/Contents/MacOS/Claude"
COPY = f"{APP} --user-data-dir=/x/desktop/other"
HELPER = (
    "/Applications/Claude.app/Contents/Frameworks/Claude Helper.app"
    "/Contents/MacOS/Claude Helper --type=renderer"
)

A_UUID, A_ORG = "uuid-a", "org-a"
B_UUID, B_ORG = "uuid-b", "org-b"


class FakeSwitcher:
    def __init__(self, backup_dir: Path, active: str = "2"):
        self.backup_dir = backup_dir
        self.active = active
        self.accounts = {
            "1": {"email": "a@example.com", "uuid": A_UUID, "organizationUuid": A_ORG},
            "2": {"email": "b@example.com", "uuid": B_UUID, "organizationUuid": B_ORG},
        }

    def current_account_number(self):
        return self.active

    def _get_sequence_data(self):
        return {"accounts": self.accounts}


def make_data_dir(root: Path, account: str, org: str, token: str) -> Path:
    data = root / "Claude"
    data.mkdir(exist_ok=True)
    (data / "config.json").write_text(json.dumps({
        "locale": "en-US",
        "oauth:tokenCache": token,
        "oauth:tokenCacheV2": token + "2",
        "lastKnownAccountUuid": account,
        "lastActiveOrgUuid": org,
        "nonHardwareKey": {account: "k-" + token},
        "windowControlsTitleRowCenter": 22,
    }))
    (data / "Cookies").write_bytes(b"cookies-" + token.encode())
    (data / "Cookies-journal").write_bytes(b"")
    return data


class FakeApp:
    """Process list plus quit and start, as a running or stopped app."""

    def __init__(self, monkeypatch, running: bool = True):
        self.running = running
        self.starts = 0
        self.kills: list[int] = []
        monkeypatch.setattr(ds, "_process_list", self.rows)
        monkeypatch.setattr(ds, "supported", lambda: True)
        monkeypatch.setattr(ds, "start_main_app", self.start)
        monkeypatch.setattr(ds, "quit_main_app", self.quit)

    def rows(self):
        base = [(7, COPY), (8, HELPER)]
        return base + ([(100, APP)] if self.running else [])

    def start(self):
        self.starts += 1
        self.running = True

    def quit(self, *a, **k):
        if self.running:
            self.kills.append(100)
        self.running = False
        return True


@pytest.fixture
def world(tmp_path, monkeypatch):
    backup = tmp_path / "backup"
    backup.mkdir()
    sw = FakeSwitcher(backup)
    data = make_data_dir(tmp_path, A_UUID, A_ORG, "tokA")
    app = FakeApp(monkeypatch)
    # Account 2's slot, as a capture would have saved it.
    other = make_data_dir(tmp_path / "other", B_UUID, B_ORG, "tokB") if False else None
    return sw, data, app, tmp_path


def seed_slot_b(sw, tmp_path):
    other_root = tmp_path / "otherroot"
    other_root.mkdir()
    other = make_data_dir(other_root, B_UUID, B_ORG, "tokB")
    ds.save_to_slot(other, ds._slot_for(sw, sw.accounts["2"]), B_UUID)


def test_main_app_found_without_copies_or_helpers():
    assert ds._main_app_pids([(7, COPY), (8, HELPER), (100, APP)]) == [100]
    assert ds._main_app_pids([(7, COPY), (8, HELPER)]) == []


def test_save_keeps_only_sign_in_keys(world):
    sw, data, app, tmp = world
    slot = ds._slot_for(sw, sw.accounts["1"])
    ds.save_to_slot(data, slot, A_UUID)
    saved = json.loads((slot / "state.json").read_text())["config"]
    assert set(saved) == {
        "oauth:tokenCache", "oauth:tokenCacheV2",
        "lastKnownAccountUuid", "lastActiveOrgUuid", "nonHardwareKey",
    }
    assert saved["nonHardwareKey"] == {A_UUID: "k-tokA"}
    assert (slot / "Cookies").read_bytes() == b"cookies-tokA"


def test_reconcile_swaps_and_writes_back_outgoing(world):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)
    result = ds.reconcile(sw, data, now=time.time())
    assert result.outcome == ds.SwapOutcome.DONE
    config = json.loads((data / "config.json").read_text())
    assert config["lastKnownAccountUuid"] == B_UUID
    assert config["oauth:tokenCache"] == "tokB"
    assert config["locale"] == "en-US"
    assert config["windowControlsTitleRowCenter"] == 22
    assert config["nonHardwareKey"][B_UUID] == "k-tokB"
    assert (data / "Cookies").read_bytes() == b"cookies-tokB"
    # The outgoing account's sign-in was written back to its slot.
    slot_a = ds._slot_for(sw, sw.accounts["1"])
    assert json.loads((slot_a / "state.json").read_text())["config"][
        "oauth:tokenCache"] == "tokA"
    assert app.kills and app.starts == 1


def test_round_trip_returns_to_first_account(world):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)
    assert ds.reconcile(sw, data, now=time.time()).outcome == ds.SwapOutcome.DONE
    sw.active = "1"
    assert ds.reconcile(sw, data, now=time.time()).outcome == ds.SwapOutcome.DONE
    config = json.loads((data / "config.json").read_text())
    assert config["lastKnownAccountUuid"] == A_UUID
    assert config["oauth:tokenCache"] == "tokA"
    assert (data / "Cookies").read_bytes() == b"cookies-tokA"


def test_same_account_does_nothing(world):
    sw, data, app, tmp = world
    sw.active = "1"
    assert ds.reconcile(sw, data).outcome == ds.SwapOutcome.SAME
    assert not app.kills and not app.starts


def test_no_slot_does_nothing(world):
    sw, data, app, tmp = world
    result = ds.reconcile(sw, data)
    assert result.outcome == ds.SwapOutcome.NO_SLOT
    assert not app.kills
    assert json.loads((data / "config.json").read_text())["oauth:tokenCache"] == "tokA"


def test_busy_when_a_conversation_is_active(world):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)
    folder = data / "claude-code-sessions" / "x" / "y"
    folder.mkdir(parents=True)
    now = time.time()
    (folder / "local_1.json").write_text(json.dumps({"lastActivityAt": now * 1000}))
    assert ds.reconcile(sw, data, now=now).outcome == ds.SwapOutcome.BUSY
    assert not app.kills
    assert ds.reconcile(sw, data, now=now + 3600).outcome == ds.SwapOutcome.DONE


def test_busy_when_input_is_awaited(world):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)
    folder = data / "claude-code-sessions" / "x" / "y"
    folder.mkdir(parents=True)
    (folder / "waiting-input").write_text("local_1")
    assert ds.reconcile(sw, data, now=time.time()).outcome == ds.SwapOutcome.BUSY


def test_failed_write_restores_files(world, monkeypatch):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ds, "sync_sessions", boom)
    result = ds.reconcile(sw, data, now=time.time())
    assert result.outcome == ds.SwapOutcome.FAILED
    config = json.loads((data / "config.json").read_text())
    assert config["oauth:tokenCache"] == "tokA"
    assert (data / "Cookies").read_bytes() == b"cookies-tokA"
    assert app.starts == 1  # the app is started again either way


def _rec(folder, name, at):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps({"lastActivityAt": at, "v": at}))


def test_sync_sessions_copies_both_ways_newest_wins(tmp_path):
    root = tmp_path / "claude-code-sessions"
    a, b = root / "acct-a" / "org-a", root / "acct-b" / "org-b"
    _rec(a, "local_1.json", 5)
    _rec(a, "local_2.json", 1)
    _rec(b, "local_2.json", 9)
    _rec(b, "local_3.json", 2)
    assert ds.sync_sessions(tmp_path, "acct-b", "org-b") is None
    for folder in (a, b):
        got = {p.name: json.loads(p.read_text())["v"] for p in folder.glob("local_*.json")}
        assert got == {"local_1.json": 5, "local_2.json": 9, "local_3.json": 2}
    assert not a.is_symlink() and not b.is_symlink()
    assert ds.sync_sessions(tmp_path, "acct-b", "org-b") is None  # idempotent


def test_sync_sessions_creates_real_folder_for_new_account(tmp_path):
    root = tmp_path / "claude-code-sessions"
    _rec(root / "acct-a" / "org-a", "local_1.json", 5)
    assert ds.sync_sessions(tmp_path, "acct-b", "org-b") is None
    mine = root / "acct-b" / "org-b"
    assert mine.is_dir() and not mine.is_symlink()
    assert (mine / "local_1.json").exists()


def test_sync_sessions_replaces_legacy_symlink_with_real_folder(tmp_path):
    root = tmp_path / "claude-code-sessions"
    real = root / "acct-a" / "org-a"
    _rec(real, "local_1.json", 5)
    mine = root / "acct-b" / "org-b"
    mine.parent.mkdir(parents=True)
    mine.symlink_to(real)
    assert ds.sync_sessions(tmp_path, "acct-b", "org-b") is None
    assert mine.is_dir() and not mine.is_symlink()
    assert (mine / "local_1.json").exists() and (real / "local_1.json").exists()


def test_sign_out_locally_keeps_slot_and_other_keys(world):
    sw, data, app, tmp = world
    slot = ds._slot_for(sw, sw.accounts["1"])
    ds.save_to_slot(data, slot, A_UUID)
    ds.sign_out_locally(data)
    config = json.loads((data / "config.json").read_text())
    assert not any(k.startswith("oauth:") for k in config)
    assert "lastKnownAccountUuid" not in config and config["locale"] == "en-US"
    assert not (data / "Cookies").exists()
    assert ds.has_slot(slot)


def test_unreadable_process_list_changes_nothing(world, monkeypatch):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)
    monkeypatch.setattr(ds, "_process_list", lambda: None)
    assert ds.reconcile(sw, data).outcome == ds.SwapOutcome.CANNOT_TELL
    assert not app.kills


def test_idle_seconds_is_adjustable(world):
    sw, data, app, tmp = world
    seed_slot_b(sw, tmp)
    now = time.time()
    folder = data / "claude-code-sessions" / "x" / "y"
    folder.mkdir(parents=True)
    (folder / "local_1.json").write_text(json.dumps({"lastActivityAt": (now - 90) * 1000}))
    assert not ds.is_idle(data, now=now, idle_seconds=120)
    assert ds.is_idle(data, now=now, idle_seconds=60)
    assert ds.is_idle(data, now=now)  # default is 60
    assert ds.reconcile(sw, data, now=now, idle_seconds=120).outcome == ds.SwapOutcome.BUSY
