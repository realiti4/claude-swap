"""The dialogs of ``cswap gui``: forms that collect input, nothing more.

Each returns what was entered as ``result`` (None when cancelled); the
window runs the action that follows on its worker thread. Validation that
needs no I/O happens here so a dialog can stay open on a typo; everything
else is checked again where it is written (``gui.model``, the switcher).
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, scrolledtext, simpledialog, ttk

from claude_swap import usage_bars
from claude_swap.exceptions import ValidationError
from claude_swap.gui import model


class TokenDialog(simpledialog.Dialog):
    """Asks for a setup token or API key, an email label, an alias and a slot."""

    FIELDS = (
        ("Setup token or API key", True),
        ("Email label (optional)", False),
        ("Alias (optional)", False),
        ("Slot (optional; empty is the next free one)", False),
    )

    def body(self, master):
        self.entries = []
        for row, (label, secret) in enumerate(self.FIELDS):
            ttk.Label(master, text=label).grid(
                row=row, column=0, sticky="w", padx=4, pady=4
            )
            entry = ttk.Entry(master, width=44, show="•" if secret else "")
            entry.grid(row=row, column=1, padx=4, pady=4)
            self.entries.append(entry)
        return self.entries[0]

    def validate(self):
        if not self.entries[0].get().strip():
            message = "Paste a setup token (sk-ant-oat…) or an API key."
        else:
            try:
                model.parse_slot(self.entries[3].get())
                return True
            except ValidationError as e:
                message = str(e)
        messagebox.showwarning("Add setup token", message, parent=self)
        return False

    def apply(self):
        self.result = tuple(entry.get() for entry in self.entries)


class PolicyDialog(simpledialog.Dialog):
    """Asks for one account's switch-away threshold and priority tier."""

    def __init__(self, parent, card: model.Card, default: float | None) -> None:
        self.card = card
        self.default = default
        super().__init__(parent, title=f"Auto-switch settings: account {card.number}")

    def body(self, master):
        default = f"{self.default:g}%" if self.default is not None else "the default"
        ttk.Label(
            master,
            text=f"Switch away at this usage, 40 to 99.9 %.\nEmpty uses the global {default}.",
            justify="left",
        ).grid(row=0, column=0, sticky="w", padx=4, pady=4)
        self.threshold = ttk.Entry(master, width=8)
        self.threshold.insert(0, f"{self.card.threshold:g}" if self.card.threshold else "")
        self.threshold.grid(row=0, column=1, padx=4, pady=4)
        ttk.Label(
            master,
            text="Priority tier, 0 to 1000. Higher tiers are used first\n"
            "by the priority-consume-first strategy. Empty is 0.",
            justify="left",
        ).grid(row=1, column=0, sticky="w", padx=4, pady=4)
        self.priority = ttk.Entry(master, width=8)
        self.priority.insert(0, str(self.card.priority) if self.card.priority else "")
        self.priority.grid(row=1, column=1, padx=4, pady=4)
        return self.threshold

    def apply(self):
        self.result = (self.threshold.get(), self.priority.get())


class SettingsDialog(simpledialog.Dialog):
    """Edits every ``cswap config`` key. An empty field is the default."""

    def __init__(self, parent, fields: list[model.SettingField]) -> None:
        self.fields = fields
        super().__init__(parent, title="Settings")

    def body(self, master):
        ttk.Label(
            master,
            text="The settings `cswap config` edits. An empty field means the default.",
            foreground=usage_bars.MUTED_LIGHT,
        ).grid(row=0, column=0, columnspan=3, sticky="w", padx=4, pady=(0, 6))
        self.inputs = {}
        for row, field in enumerate(self.fields, start=1):
            spec = field.spec
            ttk.Label(master, text=spec.dotted).grid(
                row=row, column=0, sticky="w", padx=4, pady=2
            )
            if spec.kind in ("bool", "choice"):
                values = ("true", "false") if spec.kind == "bool" else spec.choices
                widget = ttk.Combobox(
                    master, values=("", *values), width=22, state="readonly"
                )
                widget.set(field.text)
            else:
                widget = ttk.Entry(master, width=24)
                widget.insert(0, field.text)
            widget.grid(row=row, column=1, padx=4, pady=2)
            ttk.Label(
                master,
                text=f"default {field.default}. {spec.help}",
                foreground=usage_bars.MUTED_LIGHT,
                wraplength=320,
                justify="left",
            ).grid(row=row, column=2, sticky="w", padx=4, pady=2)
            self.inputs[spec.dotted] = widget
        return None

    def apply(self):
        self.result = {key: widget.get() for key, widget in self.inputs.items()}


class TextDialog(simpledialog.Dialog):
    """Shows a block of text, such as a command's output, with a Close button."""

    def __init__(self, parent, title: str, text: str) -> None:
        self.text = text
        super().__init__(parent, title=title)

    def body(self, master):
        box = scrolledtext.ScrolledText(master, width=90, height=24, wrap="none")
        box.insert("1.0", self.text or "(nothing to show)")
        box.configure(state="disabled")
        box.pack(fill="both", expand=True)
        return None

    def buttonbox(self):
        box = ttk.Frame(self)
        ttk.Button(box, text="Close", command=self.ok, default="active").pack(pady=6)
        self.bind("<Escape>", self.ok)
        box.pack()


class ListDialog(simpledialog.Dialog):
    """Lists ``(key, line)`` rows; ``result`` is the key the action button
    was pressed on, None when closed."""

    def __init__(
        self, parent, title: str, intro: str, rows: list[tuple[str, str]], action: str
    ) -> None:
        self.intro = intro
        self.rows = rows
        self.action = action
        super().__init__(parent, title=title)

    def body(self, master):
        ttk.Label(master, text=self.intro, wraplength=560, justify="left").pack(
            anchor="w", pady=(0, 6)
        )
        self.listbox = tk.Listbox(master, width=90, height=10, activestyle="dotbox")
        for _key, line in self.rows:
            self.listbox.insert("end", line)
        if not self.rows:
            self.listbox.insert("end", "(none)")
        self.listbox.pack(fill="both", expand=True)
        return self.listbox

    def buttonbox(self):
        box = ttk.Frame(self)
        ttk.Button(
            box, text=self.action, command=self.ok,
            state="normal" if self.rows else "disabled",
        ).pack(side="left", padx=4, pady=6)
        ttk.Button(box, text="Close", command=self.cancel).pack(side="left", padx=4, pady=6)
        self.bind("<Escape>", self.cancel)
        box.pack()

    def validate(self):
        if self.listbox.curselection():
            return True
        messagebox.showwarning(self.action, "Select a line first.", parent=self)
        return False

    def apply(self):
        self.result = self.rows[self.listbox.curselection()[0]][0]
