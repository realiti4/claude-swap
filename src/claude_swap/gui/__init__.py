"""Graphical window for claude-swap (``cswap gui``), built on Python's tkinter.

tkinter ships with Python, so the window adds no dependency, but some
Python builds leave it out (Debian and Ubuntu split it into ``python3-tk``,
Homebrew into ``python-tk``), and it needs a display. Both cases end in a
message that names the fix and the terminal dashboard, never a traceback.
The tkinter imports stay inside :func:`run`, so the plain CLI never pays for
them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from claude_swap.printer import error

if TYPE_CHECKING:
    from claude_swap.switcher import ClaudeAccountSwitcher


def run(switcher: ClaudeAccountSwitcher) -> int:
    """Open the window and return the exit code once it is closed."""
    try:
        import tkinter
    except ImportError:
        error(
            "cswap gui needs Python's tkinter, which this Python was installed "
            "without. Install it (Debian/Ubuntu: python3-tk, Fedora: "
            "python3-tkinter, Homebrew: python-tk), or use the terminal "
            "dashboard: cswap tui"
        )
        return 1
    try:
        root = tkinter.Tk()
    except tkinter.TclError as e:
        error(
            f"cswap gui could not open a window ({e}). Without a desktop, "
            "use the terminal dashboard: cswap tui"
        )
        return 1
    from claude_swap.gui.window import GuiApp

    GuiApp(root, switcher)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        return 130
    return 0
