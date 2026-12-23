"""A run that names test files asks xdist for at most one worker per name."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    ("args", "workers"),
    [
        (["tests/test_a.py::TestA::test_one[x::y]"], 0),
        (["tests/test_a.py"], 0),
        (["tests/test_a.py", "tests/test_b.py::test_one"], 2),
        ([f"tests/test_{i}.py" for i in range(6)], 4),
        (["tests"], 4),
        (["tests/test_a.py", "tests"], 4),
    ],
)
def test_auto_worker_count(request, monkeypatch, args, workers):
    if not request.config.pluginmanager.hasplugin("xdist"):
        pytest.skip("xdist is off")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "4")
    config = SimpleNamespace(args=args, option=SimpleNamespace(numprocesses="auto"))
    hook = request.config.hook.pytest_xdist_auto_num_workers
    assert hook(config=config) == workers
