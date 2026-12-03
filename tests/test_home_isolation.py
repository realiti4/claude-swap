"""The per-test isolation dirs must not come from a numbered ``mktemp``.

``tmp_path_factory.mktemp`` lists the whole worker basetemp on every call, so
an autouse fixture that calls it makes each test's setup grow with how many
tests its worker already ran. The dirs live under one fixed root instead.
"""

from __future__ import annotations

from pathlib import Path

from claude_swap import app_bundle, update_check


def test_isolation_dirs_share_one_unnumbered_root(tmp_path_factory):
    root = tmp_path_factory.getbasetemp() / "iso"
    assert Path.home().parent == root
    assert app_bundle.APPLICATIONS_DIR.parent == root
    assert update_check.CACHE_PATH.parent.parent == root
