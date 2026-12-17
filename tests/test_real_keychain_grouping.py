"""Tests marked ``no_keychain_fake`` all run on one xdist worker.

They drive the real ``security`` CLI against the one Keychain a machine has, so
tests/conftest.py puts them in a single ``xdist_group``. When pytest and
pytest-xdist disagree about how a group reaches the scheduler nothing fails:
the tests are spread over the workers as if the marker were not there, and
they race. This runs a child pytest with two workers on a scratch project and
reads which worker ran each test.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The marked tests never reach a Keychain: the marker is all the grouping
# reads. The unmarked ones show that the run had two workers to spread over.
SCRATCH = """
import pytest

@pytest.mark.no_keychain_fake
@pytest.mark.parametrize("i", range(8))
def test_marked(i):
    pass

@pytest.mark.parametrize("i", range(8))
def test_unmarked(i):
    pass
"""


def test_marked_tests_share_a_worker_while_the_run_uses_two(tmp_path):
    (tmp_path / "test_scratch.py").write_text(SCRATCH)
    # HOME below tmp_path keeps the child off the live credential store.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTEST_", "CLAUDE_", "XDG_"))
    }
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir()
    # The scratch rootdir has no ini file, so the distribution mode and the
    # loop scope pyproject sets are passed here.
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "--color=no", "-n", "2",
         "--dist", "loadgroup", "-p", "no:cacheprovider", "-p", "tests.conftest",
         "-o", "asyncio_default_fixture_loop_scope=function",
         f"--rootdir={tmp_path}", str(tmp_path)],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    ran = re.findall(r"\[(gw\d+)\].*PASSED\s+\S+::(test_\w+)\[", done.stdout)
    assert len(ran) == 16, out
    assert len({worker for worker, _ in ran}) == 2, out
    assert len({worker for worker, name in ran if name == "test_marked"}) == 1, out
