"""A run that names files or tests gets at most 1 worker per test, 8 per file."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    ("args", "auto", "workers"),
    [
        (["tests/test_a.py::TestA::test_one[x::y]"], 20, 0),
        (["tests/test_a.py::test_one", "tests/test_b.py::test_two"], 20, 2),
        (["tests/test_a.py"], 20, 8),
        (["tests/test_a.py", "tests/test_b.py::test_one"], 20, 9),
        ([f"tests/test_{i}.py" for i in range(3)], 20, 20),
        (["tests/test_a.py"], 4, 4),
        (["tests"], 20, 20),
        (["tests/test_a.py", "tests"], 20, 20),
    ],
)
def test_auto_worker_count(request, monkeypatch, args, auto, workers):
    if not request.config.pluginmanager.hasplugin("xdist"):
        pytest.skip("xdist is off")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", str(auto))
    config = SimpleNamespace(args=args, option=SimpleNamespace(numprocesses="auto"))
    hook = request.config.hook.pytest_xdist_auto_num_workers
    assert hook(config=config) == workers
