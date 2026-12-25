"""Tests for claude_swap.logging_config."""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from claude_swap.logging_config import decision_logger, setup_logging

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _close(logger: logging.Logger) -> None:
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)


def test_setup_does_not_create_dir(tmp_path: Path):
    """Calling setup_logging must not materialize the log directory.

    The log dir lives under the cswap backup root; pre-creating it laid down
    cache/log artifacts that later tripped the legacy → XDG migration
    collision check (see paths.migrate_legacy_backup_dir).
    """
    log_dir = tmp_path / "should-not-exist"
    logger = setup_logging(log_dir)
    try:
        assert not log_dir.exists()
        # File handler is registered but stays unopened until first emit.
        assert logger.handlers
    finally:
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)


def test_dir_is_created_on_first_log(tmp_path: Path):
    log_dir = tmp_path / "lazy"
    logger = setup_logging(log_dir)
    try:
        assert not log_dir.exists()
        logger.warning("trigger")
        for handler in logger.handlers:
            handler.flush()
        assert log_dir.is_dir()
        assert (log_dir / "claude-swap.log").exists()
    finally:
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)


def test_debug_adds_console_handler(tmp_path: Path):
    log_dir = tmp_path / "dbg"
    logger = setup_logging(log_dir, debug=True)
    try:
        assert logger.level == logging.DEBUG
        assert any(
            isinstance(h, logging.StreamHandler)
            and not isinstance(h, logging.FileHandler)
            for h in logger.handlers
        )
    finally:
        for handler in logger.handlers[:]:
            handler.close()
            logger.removeHandler(handler)


@posix_only
def test_log_and_its_dir_are_created_owner_only(tmp_path: Path):
    log_dir = tmp_path / "data"
    old_umask = os.umask(0o022)
    logger = setup_logging(log_dir)
    try:
        logger.warning("trigger")
        assert _mode(log_dir) == 0o700
        assert _mode(log_dir / "claude-swap.log") == 0o600
    finally:
        os.umask(old_umask)
        _close(logger)


@posix_only
def test_an_existing_log_is_tightened_and_its_dir_left_alone(tmp_path: Path):
    log_dir = tmp_path / "data"
    log_dir.mkdir(mode=0o755)
    log_file = log_dir / "claude-swap.log"
    log_file.write_text("earlier line\n")
    log_file.chmod(0o644)
    logger = setup_logging(log_dir)
    try:
        logger.warning("trigger")
        assert _mode(log_file) == 0o600
        assert _mode(log_dir) == 0o755
        assert log_file.read_text().startswith("earlier line\n")
    finally:
        _close(logger)


@posix_only
def test_a_rollover_keeps_both_files_owner_only(tmp_path: Path):
    log_dir = tmp_path / "data"
    old_umask = os.umask(0o022)
    logger = setup_logging(log_dir)
    try:
        (handler,) = logger.handlers
        handler.maxBytes = 200
        for _ in range(8):
            logger.warning("x" * 80)
        rotated = log_dir / "claude-swap.log.1"
        assert rotated.exists()
        assert _mode(rotated) == 0o600
        assert _mode(log_dir / "claude-swap.log") == 0o600
    finally:
        os.umask(old_umask)
        _close(logger)


def test_the_decisions_log_keeps_only_the_first_line_of_a_message(tmp_path: Path):
    """A refusal names the sessions in the way on lines of their own, titles
    included, and this log holds one line per decision."""
    logger = decision_logger(tmp_path)
    old_umask = os.umask(0o022)
    try:
        logger.info("%s %s", "ts", 'a live session.\n  PID 7  "a private title"')
        log = (tmp_path / "autoswitch-decisions.log").read_text()
        assert log.splitlines() == ["ts a live session."]
        if os.name == "posix":
            assert _mode(tmp_path / "autoswitch-decisions.log") == 0o600
    finally:
        os.umask(old_umask)
        _close(logger)


def test_the_decisions_log_is_utf8_under_an_ascii_locale(tmp_path: Path):
    """A poll line separates its windows with a non-ASCII dot."""
    code = (
        "import sys; from pathlib import Path\n"
        "from claude_swap.logging_config import decision_logger\n"
        "decision_logger(Path(sys.argv[1])).info('5h 1% \\u00b7 7d 2%')\n"
    )
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], env=env, check=True)

    log = (tmp_path / "autoswitch-decisions.log").read_text(encoding="utf-8")
    assert log.splitlines() == ["5h 1% \u00b7 7d 2%"]
