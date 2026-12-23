"""A named test gets at most 1 worker, a named file 8, a filtered directory 8."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    ("args", "filters", "auto", "workers"),
    [
        (["tests/test_a.py::TestA::test_one[x::y]"], {}, 20, 0),
        (["tests/test_a.py::test_one"], {"keyword": "one"}, 20, 0),
        (["tests/test_a.py::test_one", "tests/test_b.py::test_two"], {}, 20, 2),
        (["tests/test_a.py"], {}, 20, 8),
        (["tests/test_a.py", "tests/test_b.py::test_one"], {}, 20, 9),
        ([f"tests/test_{i}.py" for i in range(3)], {}, 20, 20),
        (["tests/test_a.py"], {}, 4, 4),
        (["tests"], {}, 20, 20),
        (["tests"], {"keyword": "one"}, 20, 8),
        (["tests"], {"markexpr": "slow"}, 20, 8),
        (["tests"], {"keyword": "one"}, 4, 4),
        (["tests/test_a.py", "tests"], {}, 20, 20),
    ],
)
def test_auto_worker_count(request, monkeypatch, args, filters, auto, workers):
    if not request.config.pluginmanager.hasplugin("xdist"):
        pytest.skip("xdist is off")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", str(auto))
    option = {"numprocesses": "auto", "keyword": "", "markexpr": "", **filters}
    config = SimpleNamespace(args=args, option=SimpleNamespace(**option))
    hook = request.config.hook.pytest_xdist_auto_num_workers
    assert hook(config=config) == workers
