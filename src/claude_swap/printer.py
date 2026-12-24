"""Console output formatting for Claude Swap.

Provides subtle, modern terminal styling with a single warm accent color,
dim secondary text, and bold for structure. Inspired by Claude Code's
restrained aesthetic. Falls back to plain text when colors aren't supported.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from claude_swap.process_detection import ClaudeSession, SessionHost

# ANSI escape codes -- structural, theme-independent
_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"

_PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "accent": "\033[38;5;173m",  # warm salmon/terracotta (xterm 173)
        "muted": "\033[38;5;250m",  # soft gray -- readable, but quieter than normal
        "red": "\033[31m",
        "yellow": "\033[33m",
    },
    "light": {
        "accent": "\033[38;2;149;76;42m",  # #954c2a burnt sienna
        "muted": "\033[38;2;99;93;85m",  # #635d55
        "red": "\033[38;2;173;49;40m",  # #ad3128
        "yellow": "\033[38;2;121;89;17m",  # #795911 deep ochre
    },
}

_colors_enabled: bool | None = None  # lazy-initialized
_theme: str = "dark"


def set_theme(name: str) -> None:
    """Select the CLI color palette. Unknown names fall back to dark."""
    global _theme
    _theme = name if name in _PALETTES else "dark"


def current_theme() -> str:
    """The CLI palette in use: ``"dark"`` or ``"light"``."""
    return _theme


def _pal(key: str) -> str:
    return _PALETTES[_theme][key]


def _enable_windows_vt() -> bool:
    """Enable VT processing on Windows console."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return True
    except Exception:
        return False


def force_utf8_output() -> None:
    """Make stdout/stderr encode UTF-8 so ● → ├ ─ └ don't crash on a legacy
    console (cp1252 on Windows, or an ASCII/C locale). errors="replace" keeps
    output flowing on any stream that still can't render a glyph. No-op where
    the stream can't be reconfigured (replaced/captured streams in tests)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _detect_color_support() -> bool:
    """Detect whether the terminal supports ANSI colors."""
    # Respect NO_COLOR convention (https://no-color.org/)
    if os.environ.get("NO_COLOR") is not None:
        return False
    # Respect FORCE_COLOR for CI/testing
    if os.environ.get("FORCE_COLOR") is not None:
        return True
    # Not a TTY (piped output) -> no color
    if not hasattr(sys.stdout, "isatty") or not sys.stdout.isatty():
        return False
    # Windows: try to enable VT processing
    if sys.platform == "win32":
        return _enable_windows_vt()
    # POSIX: check TERM
    if os.environ.get("TERM", "") == "dumb":
        return False
    return True


def stdout_is_terminal() -> bool:
    """Whether stdout is a terminal: the condition for the bar layout of
    ``cswap list`` and ``cswap status`` (``list_view``).

    Not ``colors_enabled()``: ``FORCE_COLOR`` and ``force_color`` turn colour
    on for output that is piped or captured, and that output keeps the plain
    layout.
    """
    isatty = getattr(sys.stdout, "isatty", None)
    try:
        return bool(isatty and isatty())
    except (ValueError, OSError):
        return False


def terminal_columns() -> int | None:
    """Return the terminal's width in columns, or None when stdout is not a terminal.

    The same source as the bar layout's width (``list_view.make_layout``):
    ``COLUMNS`` first, then the terminal, else 100. Output that is piped or
    captured is never fitted to a width, whatever ``COLUMNS`` says.
    """
    if not stdout_is_terminal():
        return None
    return shutil.get_terminal_size((100, 24)).columns


def colors_enabled() -> bool:
    """Return whether color output is active. Caches on first call."""
    global _colors_enabled
    if _colors_enabled is None:
        _colors_enabled = _detect_color_support()
    return _colors_enabled


@contextlib.contextmanager
def force_color():
    """Temporarily force colored output on, restoring the prior cache after.

    Used by the TUI when capturing CLI output into a buffer: capture redirects
    stdout to a non-tty StringIO, which would otherwise disable color — but the
    TUI re-renders the ANSI itself, so it wants the codes emitted.
    """
    global _colors_enabled
    saved = _colors_enabled
    _colors_enabled = True
    try:
        yield
    finally:
        _colors_enabled = saved


def _style(text: str, *codes: str) -> str:
    """Apply ANSI codes to text if colors are enabled."""
    if not colors_enabled():
        return text
    prefix = "".join(codes)
    return f"{prefix}{text}{_RESET}"


# --- Inline stylers (return styled strings for composing lines) ---


def accent(text: str) -> str:
    """Warm accent color for important elements."""
    return _style(text, _pal("accent"))


def muted(text: str) -> str:
    """Slightly dimmer than normal -- for usage stats, org tags."""
    return _style(text, _pal("muted"))


def dimmed(text: str) -> str:
    """Dim for tertiary info -- tree connectors, hints."""
    return _style(text, _DIM)


def bolded(text: str) -> str:
    """Bold (no color) for structure."""
    return _style(text, _BOLD)


def bold_accent(text: str) -> str:
    """Bold + accent for key markers like (active)."""
    return _style(text, _BOLD, _pal("accent"))


def yellowed(text: str) -> str:
    """Yellow for warning-toned text (string form; ``warning()`` prints)."""
    return _style(text, _pal("yellow"))


# --- Line printers (call print() internally) ---


def error(msg: str) -> None:
    """Print an error message (red) to stderr."""
    print(_style(msg, _pal("red")), file=sys.stderr)


def warning(msg: str, *, file=None) -> None:
    """Print a warning message (yellow).

    ``file`` routes it elsewhere than stdout — stderr for anything a
    long-running process emits, since stderr stays line-buffered when it is
    redirected to a file and stdout does not.
    """
    print(_style(msg, _pal("yellow")), file=file)


# --- Display helpers for process detection ---

_ENTRYPOINT_LABELS: dict[str, str] = {
    "cli": "CLI",
    "claude-vscode": "VS Code",
    "claude-desktop": "Desktop",
    "sdk-cli": "SDK",
    "sdk-ts": "SDK",
    "sdk-py": "SDK",
    "mcp": "MCP",
    "local-agent": "Agent",
    "remote": "Remote",
}

_IDE_SHORT_NAMES: dict[str, str] = {
    "Visual Studio Code": "VS Code",
}


def entrypoint_label(entrypoint: str) -> str:
    """Return a human-readable label for a Claude Code entrypoint."""
    return _ENTRYPOINT_LABELS.get(entrypoint, entrypoint)


def ide_short_name(ide_name: str) -> str:
    """Return a short display name for an IDE."""
    return _IDE_SHORT_NAMES.get(ide_name, ide_name)


def abbreviate_path(path: str) -> str:
    """Replace the user's home directory prefix with ~.

    Only the home directory itself or a path inside it: ``/home/ann`` must
    not turn ``/home/annex`` into ``~ex``. Case-insensitive where the
    platform's paths are.
    """
    home = str(Path.home())
    if os.path.normcase(path[: len(home)]) != os.path.normcase(home):
        return path
    rest = path[len(home):]
    if rest and rest[0] not in ("/", os.sep):
        return path
    return "~" + rest


def format_age(started_at_ms: int) -> str:
    """Format a millisecond epoch timestamp as a human-readable age."""
    elapsed = int(time.time()) - (started_at_ms // 1000)
    if elapsed < 60:
        return "just now"
    if elapsed < 3600:
        return f"{elapsed // 60}m ago"
    if elapsed < 86400:
        return f"{elapsed // 3600}h ago"
    return f"{elapsed // 86400}d ago"


_SESSION_NAME_MAX = 60


def _record_text(value: object) -> str:
    """A session record's free-text field as one printable line, or "" when
    it is not text: escape sequences and line breaks become spaces, and runs
    of spaces become one."""
    if not isinstance(value, str):
        return ""
    return " ".join(
        "".join(c if c.isprintable() else " " for c in value).split()
    )


def _record_path(value: object) -> str:
    """A session record's directory, printable, or "" when it is not text.
    Spaces are kept as they are, so the path stays one that exists, and a
    character that cannot be printed shows as ``?``."""
    if not isinstance(value, str):
        return ""
    return abbreviate_path("".join(c if c.isprintable() else "?" for c in value))


def describe_session(session: ClaudeSession, host: SessionHost) -> str:
    """One line that lets the user find a running session: its PID, name and
    directory, then what kind it is, its status, its age and, from ``host``,
    where it runs. Whatever the record or ``ps`` does not give is left out."""
    name = _record_text(session.name)
    if len(name) > _SESSION_NAME_MAX:
        name = name[: _SESSION_NAME_MAX - 3].rstrip() + "..."
    started = session.started_at
    facts = [
        entrypoint_label(_record_text(session.entrypoint)),
        _record_text(session.status),
        # type(), not isinstance(): JSON's true is an int to isinstance.
        f"started {format_age(started)}" if type(started) is int and started > 0 else "",
        host.tty or "",
        f"under claude remote-control, PID {host.remote_control_pid}"
        if host.remote_control_pid
        else "",
    ]
    known = ", ".join(fact for fact in facts if fact)
    parts = [
        f"PID {session.pid}",
        f'"{name}"' if name else "",
        _record_path(session.cwd),
        f"({known})" if known else "",
    ]
    return "  ".join(part for part in parts if part)
