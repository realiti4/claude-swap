"""Tool settings persisted at ``<backup_root>/settings.json``.

One versioned JSON file for user-tunable claude-swap preferences, written
atomically with the backup dir's 0600/0700 modes. v1 carries the
``autoswitch``, ``claude``, ``ui``, ``run``, ``updates``, ``usage`` and ``resume``
sections; other sections can be added additively.
Unknown keys (future fields, other tools' experiments) survive a round trip.
One key reaches outside the backup root: ``claude.disableAccountDialog`` is
also carried into Claude Code's own settings file when the user sets it (see
``apply_disable_account_dialog``).

``settings.local.json`` beside it is opt-in: once someone creates it, it
overrides ``settings.json`` (a section present in both merges key by key, local
wins; any other value is replaced) and takes every write, so a version-controlled
``settings.json`` is left alone. ``settings_write_path`` names the file a write
lands in.

Reading is forgiving — a missing or corrupt file yields defaults with a logged
warning, never a crash — so a bad hand edit degrades to default behavior.
A key nothing reads (a typo, or a key from another version) is kept in the
file but changes nothing. ``unrecognized_keys`` finds those: `cswap config`
lists them and the auto-switch loop logs them as it starts.
"""

from __future__ import annotations

import dataclasses
import difflib
import json
import logging
import math
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from claude_swap.exceptions import ConfigError
from claude_swap.fsutil import atomic_write_text, publish_target

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"
LOCAL_SETTINGS_FILENAME = "settings.local.json"
CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
AUTOSWITCH_STRATEGIES = (
    "best", "weekly-first", "consume-first", "priority-consume-first",
)

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class AutoSwitchSettings:
    """Policy knobs for the auto-switch engine (``cswap auto``).

    ``threshold`` is the switch line for the 5-hour window and, while
    ``weekly_threshold`` is unset, for every window: each of an account's
    usage windows (5h, 7d, and any per-model window named by ``model``) is
    judged against its own line, and the engine looks for a better account
    once any of them is at or over it. 90 rather than 95 leaves margin for the
    macOS ~30s Keychain pickup tail and for heavy subagent turns burning past
    the mark before a swap lands. ``weekly_threshold`` gives the 7-day window
    and the per-model windows (they all reset weekly) their own line: the
    weekly window is the budget, so it is worth running closer to its ceiling
    than the 5-hour window, which recycles in hours. A proactive candidate
    must itself sit below each of its lines (never land somewhere that
    re-triggers next tick) and beat the active account by at least
    ``hysteresis_pct`` points of headroom measured against those lines, so two
    accounts hovering at the line never ping-pong while a strictly better
    account is always taken. Under the ``consume-first`` strategy
    ``hysteresis_pct`` is instead the room a landing needs: that many points
    left under each of the target's own lines (``lines.line_room``).
    """

    threshold: float = 90.0
    # Switch line for the 7-day window and every per-model scoped window.
    # None = ``threshold`` governs every window (the default, today's policy).
    weekly_threshold: float | None = None
    interval_seconds: float = 60.0
    cooldown_seconds: float = 300.0
    hysteresis_pct: float = 10.0
    strategy: str = "best"  # Opt-in alternatives are in AUTOSWITCH_STRATEGIES.
    include_api_key_accounts: bool = False
    unhealthy_ticks: int = 3
    # Comma-separated model display name(s) (e.g. "Fable" or "Fable,Opus"),
    # or "all" for every scoped window an account reports. Each named model's
    # per-model weekly limit is folded into the binding window, so the engine
    # switches off an account whose model quota is exhausted even while its
    # 5h/7d windows still have headroom. None = account-wide 5h/7d only
    # (default).
    model: str | None = None
    # Ping idle accounts (no 5h window running) with one 1-token request so
    # their window starts early and resets sooner: reserves, and the live
    # account (read-only on Claude Code's credential).
    pre_warm_reserves: bool = False
    pre_warm_active: bool = False


@dataclass(frozen=True)
class UiSettings:
    """Appearance preferences (``ui`` section). ``theme`` selects the TUI/CLI
    color theme; ``auto`` follows terminal-background detection. ``org_tag``
    picks when listings draw the ``[org]`` tag: ``on``, ``off``, or ``auto``
    (only on accounts sharing an email with another managed account)."""

    theme: str = "auto"
    org_tag: str = "auto"


@dataclass(frozen=True)
class RunSettings:
    """Defaults for ``cswap run`` (``run`` section); its flags override them.

    ``share_history``: sessions of every account read and write the one chat
    history in ``~/.claude``, so the account only decides whose quota is
    used. Off gives each account a history of its own.
    """

    share_history: bool = True


@dataclass(frozen=True)
class UpdateSettings:
    """Update notification (``updates`` section). ``check`` turns the daily
    PyPI lookup behind the "newer version available" hint on or off;
    ``cswap upgrade`` works either way."""

    check: bool = True


@dataclass(frozen=True)
class UsageSettings:
    """Usage collection preferences (``usage`` section).

    ``header_probe``: the usage endpoint never answers a setup-token account
    (``cswap add-token``), so read its 5h/7d utilization from the rate-limit
    headers of a 1-output-token Haiku request instead. Each probe is a real,
    if tiny, request against that account's quota, sent at the normal poll
    cadence, so it is opt-in; off leaves such accounts at "usage unavailable".

    ``fable_probe``: those headers report Fable's weekly limit only on a
    Fable response, so also send a 1-output-token Fable request per poll and
    show its row. A second opt-in because it spends Fable quota, which
    agreeing to a Haiku token did not cover. It acts only with
    ``header_probe`` on.

    ``request_log``: log one INFO line per usage endpoint request (outcome,
    slot, a token tag, process, request and cf-ray ids) so a 429 can be traced
    to what sent it. Off by default; it adds no request.
    """

    header_probe: bool = False
    fable_probe: bool = False
    request_log: bool = False


@dataclass(frozen=True)
class ClaudeSettings:
    """What cswap sets up in Claude Code itself (``claude`` section).

    ``disable_account_dialog``: whether open Claude Code sessions carry on
    after a switch without asking. `cswap config set` applies the choice to
    Claude Code's own settings file as it stores it (see
    ``apply_disable_account_dialog``); nothing else acts on the value. Off by
    default, and an unset key leaves Claude Code's file alone.
    """

    disable_account_dialog: bool = False


@dataclass(frozen=True)
class ResumeSettings:
    """Auto-continue (``resume`` section, ``cswap resume``): how a Claude Code
    session that a usage limit stopped is told to carry on once capacity is
    back.

    ``slack_seconds`` waits past the limit's own reset before resuming (clock
    skew; room for Claude Code's built-in auto-continue to act first).
    ``on_switch`` resumes as soon as the session's account changed instead of
    waiting for the reset. ``max_consecutive`` stops after that many resumes
    in a row that ran straight back into the limit without doing any work.
    """

    slack_seconds: float = 90.0
    on_switch: bool = True
    max_consecutive: int = 3
    notify: bool = True
    # Master switch for automatic continues (`cswap resume off|on`). Off,
    # stops are still tracked and `cswap resume now` still works.
    enabled: bool = True
    # A session stopped longer ago than this is held, not continued
    # automatically: the plan may have changed (the same 24h line Claude
    # Code's built-in auto-continue draws). 0 = no cap.
    max_wait_hours: float = 24.0
    # `cswap auto` leaves the active account as soon as a session reports it
    # stopped on that account's limit, without waiting for the usage endpoint
    # to confirm (it is often what's failing when this matters).
    switch_on_stop: bool = True
    # Claude Code (2.1.353+) won't continue a session on any account but the
    # one it started on. On: when it refuses to, carry the session on in a
    # copy owned by the active account (personal Pro/Max accounts only).
    auto_copy: bool = False
    # How long after such a refusal of a typed message to wait before
    # copying: time to press "Continue in a copy" by hand instead.
    copy_after_seconds: float = 20.0


_SECTION_DEFAULT_SOURCES = {
    "autoswitch": AutoSwitchSettings,
    "claude": ClaudeSettings,
    "ui": UiSettings,
    "run": RunSettings,
    "updates": UpdateSettings,
    "usage": UsageSettings,
    "resume": ResumeSettings,
}


@dataclass(frozen=True)
class SettingSpec:
    """Metadata for one user-tunable settings.json key.

    Single source of truth for bounds/choices: both the lenient clamp on load
    (`_clamped`) and the strict validation in `cswap config set`
    (`parse_setting_value`) read from here, so the two can't drift.
    """

    section: str  # top-level JSON section ("autoswitch", "ui", "updates", "usage", ...)
    json_key: str  # camelCase key inside the section
    field: str  # snake_case field of the section's settings dataclass
    kind: str  # "float" | "int" | "bool" | "choice"
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.json_key}"

    @property
    def default(self):
        return getattr(_SECTION_DEFAULT_SOURCES[self.section](), self.field)


# settings.json uses camelCase (matching the repo's other JSON artifacts);
# dataclass fields stay snake_case.
SETTING_SPECS: dict[str, SettingSpec] = {
    spec.dotted: spec
    for spec in (
        SettingSpec(
            "autoswitch", "threshold", "threshold", "float", 40.0, 99.9,
            help="Switch when the 5h window (or any window, if no weekly line) reaches this pct",
        ),
        SettingSpec(
            "autoswitch", "weeklyThreshold", "weekly_threshold", "float", 50.0, 99.9,
            help="Switch line for the 7d and per-model windows (unset: threshold)",
        ),
        SettingSpec(
            "autoswitch", "intervalSeconds", "interval_seconds", "float", 15.0, 3600.0,
            help="Poll interval for the cswap auto loop, in seconds",
        ),
        SettingSpec(
            "autoswitch", "cooldownSeconds", "cooldown_seconds", "float", 0.0, 86400.0,
            help="Minimum seconds between proactive switches",
        ),
        SettingSpec(
            "autoswitch", "hysteresisPct", "hysteresis_pct", "float", 0.0, 50.0,
            help="A target must beat the active account by this many pct of headroom",
        ),
        SettingSpec(
            "autoswitch", "strategy", "strategy", "choice",
            choices=AUTOSWITCH_STRATEGIES,
            help="How auto-switch picks the target account",
        ),
        SettingSpec(
            "autoswitch", "includeApiKeyAccounts", "include_api_key_accounts", "bool",
            help="Allow rotating onto managed API-key accounts (bill per token)",
        ),
        SettingSpec(
            "autoswitch", "unhealthyTicks", "unhealthy_ticks", "int", 1, 100,
            help="Consecutive failed polls before an account is unhealthy",
        ),
        SettingSpec(
            "autoswitch", "model", "model", "string",
            help="Also switch on these models' weekly limits (e.g. Fable, Fable,Opus, or all)",
        ),
        SettingSpec(
            "autoswitch", "preWarmReserves", "pre_warm_reserves", "bool",
            help="Ping idle reserve accounts to start their 5h window early",
        ),
        SettingSpec(
            "autoswitch", "preWarmActive", "pre_warm_active", "bool",
            help="Also ping the active account when it has no 5h window running",
        ),
        SettingSpec(
            "claude", "disableAccountDialog", "disable_account_dialog", "bool",
            help="Open Claude Code sessions continue after a switch without asking (sets a variable in Claude Code's settings.json)",
        ),
        SettingSpec(
            "ui", "theme", "theme", "choice", choices=("dark", "light", "auto"),
            help="Color theme; auto follows the terminal background",
        ),
        SettingSpec(
            "ui", "orgTag", "org_tag", "choice", choices=("auto", "on", "off"),
            help="Show the [org] tag beside accounts; auto only where accounts share an email",
        ),
        SettingSpec(
            "run", "shareHistory", "share_history", "bool",
            help="cswap run shares one chat history across accounts",
        ),
        SettingSpec(
            "updates", "check", "check", "bool",
            help="Check PyPI once a day and print a hint when a newer release exists",
        ),
        SettingSpec(
            "usage", "headerProbe", "header_probe", "bool",
            help="Read setup-token usage from a 1-token Haiku request's rate-limit headers (opt-in: uses quota)",
        ),
        SettingSpec(
            "usage", "fableProbe", "fable_probe", "bool",
            help="With usage.headerProbe, also read Fable's weekly limit from a 1-token Fable request (opt-in: uses Fable quota)",
        ),
        SettingSpec(
            "usage", "requestLog", "request_log", "bool",
            help="Log one line per usage request (slot, token tag, request id, cf-ray) to trace a 429 (opt-in)",
        ),
        SettingSpec(
            "resume", "slackSeconds", "slack_seconds", "float", 0.0, 3600.0,
            help="Wait this long past a limit's reset before auto-continuing",
        ),
        SettingSpec(
            "resume", "onSwitch", "on_switch", "bool",
            help="Auto-continue as soon as an account switch lands (no reset wait)",
        ),
        SettingSpec(
            "resume", "maxConsecutive", "max_consecutive", "int", 1, 20,
            help="Stop after this many resumes in a row that hit the limit again",
        ),
        SettingSpec(
            "resume", "notify", "notify", "bool",
            help="Desktop notification when a session is auto-continued",
        ),
        SettingSpec(
            "resume", "enabled", "enabled", "bool",
            help="Continue stopped sessions automatically (cswap resume off|on)",
        ),
        SettingSpec(
            "resume", "maxWaitHours", "max_wait_hours", "float", 0.0, 720.0,
            help="Hold (don't auto-continue) sessions stopped longer ago than this; 0 = no cap",
        ),
        SettingSpec(
            "resume", "switchOnStop", "switch_on_stop", "bool",
            help="cswap auto leaves an account the moment a session stops on its limit",
        ),
        SettingSpec(
            "resume", "autoCopy", "auto_copy", "bool",
            help="Carry on, in a copy on the active account, a session Claude Code won't "
            "continue on it (personal accounts only)",
        ),
        SettingSpec(
            "resume", "copyAfterSeconds", "copy_after_seconds", "float", 0.0, 3600.0,
            help="Wait this long after a typed message is refused before copying the session",
        ),
    )
}

# Bundles of settings for `cswap config apply-preset NAME`, single source of
# truth for the values docs/SETUP.md and docs/WINDOWS.md walk users through.
PRESETS: dict[str, dict[str, str]] = {
    "max-drain": {
        "autoswitch.threshold": "99.9",
        "autoswitch.hysteresisPct": "0",
        "autoswitch.cooldownSeconds": "60",
        "autoswitch.intervalSeconds": "30",
        "autoswitch.strategy": "best",
    },
}

_AUTOSWITCH_KEYS: dict[str, str] = {
    spec.field: spec.json_key
    for spec in SETTING_SPECS.values()
    if spec.section == "autoswitch"
}

# Every key the loaders read, per section. Anything else in the file is read
# by nothing.
_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    section: tuple(
        spec.json_key for spec in SETTING_SPECS.values() if spec.section == section
    )
    for section in _SECTION_DEFAULT_SOURCES
}

# How alike two names must be (difflib ratio, compared without case) before
# one is offered as the spelling the other meant. 0.9 admits one wrong,
# missing or extra character in all but the shortest names, and another word
# separator ("weekly_threshold"). A name that only shares a word with a real
# key ("maxThreshold", "holdSeconds") scores below it.
_TYPO_CUTOFF = 0.9

# A shortened name scores too low for that and is matched as a prefix:
# "interval" and "cooldown", which are `cswap auto` flag names, for
# intervalSeconds and cooldownSeconds. Shorter than this is not a name.
_PREFIX_MIN_LENGTH = 3


@dataclass(frozen=True)
class UnrecognizedKey:
    """A key in settings.json that nothing reads, so it changes nothing.

    ``dotted`` is ``section.key`` for a key inside a known section and the
    bare name for a top-level key that is not a section. ``suggestion`` is
    the valid name it most resembles, when one is close enough to be a typo.
    The two are equal for a setting written flat at the top level
    (``"autoswitch.threshold": 80``): the right name in the wrong place.
    """

    dotted: str
    suggestion: str | None = None

    def describe(self) -> str:
        # The key is the file's own text, so it is quoted: a stray space or a
        # newline in it stays visible and on one line.
        if self.suggestion is None:
            hint = ""
        elif self.suggestion == self.dotted:
            section, _, key = self.dotted.partition(".")
            hint = f"; it belongs inside {section!r} as {key!r}"
        else:
            hint = f"; did you mean {self.suggestion}?"
        return (
            f"{self.dotted!r} is not a key this version reads, "
            f"so it has no effect{hint}"
        )


def settings_path(backup_root: Path) -> Path:
    return backup_root / SETTINGS_FILENAME


def settings_stamp(backup_root: Path) -> tuple[float | None, float | None]:
    """Change token for the effective settings: both files' mtimes."""
    stamp = []
    for path in (settings_path(backup_root), backup_root / LOCAL_SETTINGS_FILENAME):
        try:
            stamp.append(path.stat().st_mtime)
        except OSError:
            stamp.append(None)
    return tuple(stamp)


def settings_write_path(backup_root: Path) -> Path:
    """The file a settings write lands in: ``settings.local.json`` once someone
    has created it, else ``settings.json``. ``lexists``: a dangling link counts,
    as it does for ``atomic_write_json``."""
    local = backup_root / LOCAL_SETTINGS_FILENAME
    return local if os.path.lexists(local) else settings_path(backup_root)


def _overlay(base: dict, local: dict) -> dict:
    """``base`` with ``local`` laid over it, one level under each section."""
    out = dict(base)
    for key, value in local.items():
        old = out.get(key)
        out[key] = {**old, **value} if isinstance(value, dict) and isinstance(old, dict) else value
    return out


def parse_model_names(value: str | None) -> tuple[str, ...]:
    """Split a comma-separated model list, trimmed and case-insensitively
    deduped (first spelling wins). Shared by the auto engine and the manual
    switch strategies so both read ``autoswitch.model`` identically."""
    if not value:
        return ()
    seen: dict[str, str] = {}
    for part in value.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return tuple(seen.values())


def _clamped(settings):
    """Clamp a section's values into the SETTING_SPECS ranges; bad types →
    the default. Takes any section dataclass and returns the same type."""

    def num(value, default: float | None, lo: float, hi: float) -> float | None:
        # json.loads accepts NaN/Infinity literals and min/max pass NaN
        # through unclamped, so a non-finite float is garbage too (a NaN line
        # would silently never be crossed). Floats only: an int is always
        # finite, and isfinite() would overflow on one too large for a float
        # — the clamp below handles that without ever converting it.
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            return default
        return float(min(max(value, lo), hi))

    section = next(
        name for name, cls in _SECTION_DEFAULT_SOURCES.items() if isinstance(settings, cls)
    )
    kwargs = {}
    for spec in SETTING_SPECS.values():
        if spec.section != section:
            continue
        value = getattr(settings, spec.field)
        if spec.kind in ("float", "int"):
            clamped = num(value, spec.default, spec.lo, spec.hi)
            kwargs[spec.field] = int(clamped) if spec.kind == "int" else clamped
        elif spec.kind == "bool":
            if isinstance(value, str):
                # Never bool(str): bool("false") is True, so a hand-edited
                # quoted "false" would switch the flag on rather than off. A
                # quoted boolean is read by the same words `cswap config set`
                # accepts; anything else is a bad type and reverts to the
                # default like the other kinds do.
                parsed = _BOOL_WORDS.get(value.strip().lower())
                if parsed is None:
                    _logger.warning(
                        "settings.json: %s expects a boolean, got %r; using %r",
                        spec.dotted, value, spec.default,
                    )
                    parsed = spec.default
                kwargs[spec.field] = parsed
            else:
                kwargs[spec.field] = bool(value)
        elif spec.kind == "string":
            # A non-empty string keeps as-is; anything else reverts to default
            # (None) so a null/garbage settings.json value disables the filter.
            kwargs[spec.field] = value if isinstance(value, str) and value else spec.default
        else:  # choice
            if value not in spec.choices:
                _logger.warning(
                    "settings.json: unsupported %s %r; using %r",
                    spec.dotted, value, spec.default,
                )
                value = spec.default
            kwargs[spec.field] = value
    return type(settings)(**kwargs)


def _read_raw(path: Path) -> dict:
    """``settings.json`` with the ``settings.local.json`` beside it laid over it."""
    return _overlay(_read_file(path), _read_file(path.with_name(LOCAL_SETTINGS_FILENAME)))


def _read_file(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8").strip() or "{}")
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        _logger.warning("Could not read %s (%s); using defaults", path, e)
        return {}
    if not isinstance(raw, dict):
        _logger.warning("%s is not a JSON object; using defaults", path)
        return {}
    return raw


def _nearest(name: str, valid: tuple[str, ...]) -> str | None:
    """The valid name ``name`` most resembles, or None when none is close:
    the only one it is a prefix of, else the nearest spelling."""
    by_lower = {v.lower(): v for v in valid}
    lowered = name.lower()
    if len(lowered) >= _PREFIX_MIN_LENGTH:
        longer = [v for low, v in by_lower.items() if low.startswith(lowered)]
        if len(longer) == 1:
            return longer[0]
    close = difflib.get_close_matches(lowered, by_lower, n=1, cutoff=_TYPO_CUTOFF)
    return by_lower[close[0]] if close else None


def _unrecognized(raw: dict) -> list[UnrecognizedKey]:
    """Keys in a parsed settings file that no loader reads, in file order."""
    found = []
    for name, value in raw.items():
        if name == "schemaVersion":
            continue
        known = _SECTION_KEYS.get(name)
        if known is None:
            # A dotted setting name here is the spelling `cswap config`
            # prints, written as one flat key.
            flat = name if name in SETTING_SPECS else None
            found.append(
                UnrecognizedKey(name, flat or _nearest(name, tuple(_SECTION_KEYS)))
            )
        elif isinstance(value, dict):
            for key in value:
                if key not in known:
                    near = _nearest(key, known)
                    found.append(
                        UnrecognizedKey(
                            f"{name}.{key}", f"{name}.{near}" if near else None
                        )
                    )
    return found


def unrecognized_keys(backup_root: Path) -> list[UnrecognizedKey]:
    """Keys in settings.json that nothing reads: a typo'd or misplaced key,
    or one written by another version. They survive every write; they just
    do nothing, which the file alone does not show."""
    return _unrecognized(_read_raw(settings_path(backup_root)))


def log_unrecognized_keys(backup_root: Path) -> None:
    """Log one warning per key ``unrecognized_keys`` finds.

    For a process that keeps running to call once as it starts, not for the
    loaders: they run on every command, so a key left in the file would add
    a line to the log each time, and the first of them runs before the log
    file is attached, where a warning lands on stderr instead.
    """
    for item in unrecognized_keys(backup_root):
        _logger.warning("settings.json: %s", item.describe())


def load_settings(backup_root: Path) -> AutoSwitchSettings:
    """Load the autoswitch section; missing/corrupt file or fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        return AutoSwitchSettings()
    kwargs = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        if json_key in section:
            kwargs[field] = section[json_key]
    try:
        settings = AutoSwitchSettings(**kwargs)
    except TypeError:
        settings = AutoSwitchSettings()
    return _clamped(settings)


def load_resume_settings(backup_root: Path) -> ResumeSettings:
    """Load the resume section; missing/corrupt file or fields → defaults."""
    section = _read_raw(settings_path(backup_root)).get("resume")
    if not isinstance(section, dict):
        return ResumeSettings()
    kwargs = {
        spec.field: section[spec.json_key]
        for spec in SETTING_SPECS.values()
        if spec.section == "resume" and spec.json_key in section
    }
    try:
        settings = ResumeSettings(**kwargs)
    except TypeError:
        settings = ResumeSettings()
    return _clamped(settings)


def load_claude_settings(backup_root: Path) -> ClaudeSettings:
    """Load the claude section; missing/corrupt file or non-bool value → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("claude")
    default = ClaudeSettings()
    if not isinstance(section, dict):
        return default
    value = section.get("disableAccountDialog", default.disable_account_dialog)
    if not isinstance(value, bool):
        _logger.warning(
            "settings.json: claude.disableAccountDialog %r is not true or false; using %r",
            value, default.disable_account_dialog,
        )
        return default
    return ClaudeSettings(disable_account_dialog=value)


def explicit_disable_account_dialog(backup_root: Path) -> bool | None:
    """``claude.disableAccountDialog`` as the user set it; None when unset.

    The `cswap auto` reminder needs the difference: someone who never chose
    is told about the setting, someone who answered ``false`` is not.
    """
    section = _read_raw(settings_path(backup_root)).get("claude")
    value = (
        section.get("disableAccountDialog") if isinstance(section, dict) else None
    )
    return value if isinstance(value, bool) else None


def stored_disable_account_dialog(backup_root: Path) -> bool | None:
    """``claude.disableAccountDialog`` in the file writes land in; None when absent.

    What `cswap config` puts back when it has to undo its own write. Not the
    effective value: with ``settings.local.json`` in play the key may be set
    in ``settings.json`` only, and writing that value into the local file
    would hide later changes to it.
    """
    section = _read_file(settings_write_path(backup_root)).get("claude")
    value = (
        section.get("disableAccountDialog") if isinstance(section, dict) else None
    )
    return value if isinstance(value, bool) else None


def apply_disable_account_dialog(claude_settings: Path, disable: bool) -> bool:
    """Set or remove ``CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG`` in Claude Code's settings.

    Claude Code ties an open session to the account that started it. When the
    login changes under it, every request of that session is refused until
    someone answers "This session belongs to another account"; a background
    agent cannot answer and is ended instead. The variable turns that check
    off. In Claude Code 2.1.337, the last version whose code could be read,
    any non-empty value counts, it is taken from the process environment or
    from the ``env`` block of the user's ``settings.json`` (a project's
    cannot set it), a session started without it keeps asking, and a session
    owned by an organization with restricted retention is asked regardless.
    Claude Code's changelog names the variable from 2.1.339.

    ``claude_settings`` is that user file (``paths.get_claude_settings_path``).
    ``disable`` true stores the documented value ``"1"``; false removes the
    entry whatever it holds, and an ``env`` block left empty with it. Every
    other key is kept, text outside ASCII stays as typed, the file keeps its
    mode, and a symlinked file is written through. Returns whether the file
    changed. A file that cannot be read, parsed or written raises
    ``ConfigError`` and stays as it was.

    Called only for `cswap config set|unset claude.disableAccountDialog`. The
    file is Claude Code's and nothing locks it, so cswap edits it when the
    user asks and at no other time.
    """
    remedy = "fix it and run this again"
    raw = _read_raw_for_write(claude_settings, remedy=remedy)
    env = raw.get("env")
    if env is not None and not isinstance(env, dict):
        raise ConfigError(f'{claude_settings}: "env" is not a JSON object; {remedy}')
    if disable:
        if env is not None and env.get(CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV) == "1":
            return False
        raw["env"] = {**(env or {}), CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV: "1"}
    else:
        if not env or CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV not in env:
            return False
        del env[CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV]
        if not env:
            del raw["env"]
    try:
        mode = stat.S_IMODE(claude_settings.stat().st_mode)
    except OSError:
        mode = 0o644
    try:
        claude_settings.parent.mkdir(parents=True, exist_ok=True)
        # ensure_ascii off: Claude Code writes this file as plain UTF-8, and
        # people edit it by hand.
        text = json.dumps(raw, indent=2, ensure_ascii=False) + "\n"
        atomic_write_text(claude_settings, text, mode=mode)
    except (OSError, UnicodeEncodeError) as e:
        raise ConfigError(f"could not write {claude_settings}: {e}") from e
    return True


def account_dialog_disabled(claude_settings: Path) -> bool:
    """Whether a Claude Code started now would find the variable set.

    True for a non-empty value in this process's environment, which a Claude
    Code started from the same shell shares, or in the ``env`` block of
    ``claude_settings``. A file that cannot be read counts as not set.
    """
    if os.environ.get(CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV):
        return True
    try:
        env = json.loads(claude_settings.read_text(encoding="utf-8")).get("env")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(env, dict) and bool(env.get(CLAUDE_DISABLE_ACCOUNT_DIALOG_ENV))


def account_dialog_hint_due(backup_root: Path, claude_settings: Path) -> bool:
    """Whether `cswap auto` should mention ``claude.disableAccountDialog``.

    Yes while the variable is not set and the user has not answered with an
    explicit ``false``, which is how someone who wants Claude Code to keep
    asking turns the reminder off.
    """
    return (
        explicit_disable_account_dialog(backup_root) is not False
        and not account_dialog_disabled(claude_settings)
    )


def load_ui_settings(backup_root: Path) -> UiSettings:
    """Load the ui section; missing/corrupt file or a bad value → its default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("ui")
    default = UiSettings()
    if not isinstance(section, dict):
        return default
    fields = {}
    for spec in (SETTING_SPECS["ui.theme"], SETTING_SPECS["ui.orgTag"]):
        value = section.get(spec.json_key, spec.default)
        if value not in spec.choices:
            _logger.warning(
                "settings.json: unsupported %s %r; using %r",
                spec.dotted, value, spec.default,
            )
            value = spec.default
        fields[spec.field] = value
    return UiSettings(**fields)


def load_run_settings(backup_root: Path) -> RunSettings:
    """Load the run section; missing/corrupt file or non-bool value → default."""
    chosen = explicit_share_history(backup_root)
    return RunSettings() if chosen is None else RunSettings(share_history=chosen)


def explicit_share_history(backup_root: Path) -> bool | None:
    """``run.shareHistory`` as the user set it; None when they never did.

    ``load_run_settings`` answers "what applies"; this answers "who decided".
    The two differ where it matters: a default that cannot be honored (history
    sharing on Windows) is dropped silently while a setting someone wrote
    earns a warning, and only a user who never chose is told that sharing is
    the default. A value that is not a boolean counts as never set.
    """
    section = _read_raw(settings_path(backup_root)).get("run")
    value = section.get("shareHistory") if isinstance(section, dict) else None
    return value if isinstance(value, bool) else None


def load_update_settings(backup_root: Path) -> UpdateSettings:
    """Load the updates section; missing/corrupt file or non-boolean → default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("updates")
    default = UpdateSettings()
    if not isinstance(section, dict):
        return default
    check = section.get("check", default.check)
    if not isinstance(check, bool):
        _logger.warning(
            "settings.json: updates.check %r is not true or false; using %r",
            check, default.check,
        )
        return default
    return UpdateSettings(check=check)


def load_usage_settings(backup_root: Path) -> UsageSettings:
    """Load the usage section; missing/corrupt file → defaults, and a
    non-bool value → that key's default."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("usage")
    default = UsageSettings()
    if not isinstance(section, dict):
        return default
    values: dict[str, bool] = {}
    for spec in SETTING_SPECS.values():  # every usage key is a boolean
        if spec.section != "usage":
            continue
        field, json_key = spec.field, spec.json_key
        fallback = getattr(default, field)
        value = section.get(json_key, fallback)
        if not isinstance(value, bool):
            _logger.warning(
                "settings.json: usage.%s must be true or false, got %r; "
                "using %r", json_key, value, fallback,
            )
            value = fallback
        values[field] = value
    return UsageSettings(**values)


def save_settings(backup_root: Path, settings: AutoSwitchSettings) -> None:
    """Write the autoswitch section, preserving unknown keys and sections."""
    path = settings_write_path(backup_root)
    raw = _read_file(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        section = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        section[json_key] = getattr(settings, field)
    raw["autoswitch"] = section
    atomic_write_json(path, raw)


def setting_spec(dotted_key: str) -> SettingSpec:
    """Look up a spec by dotted key; unknown keys raise with the valid list."""
    spec = SETTING_SPECS.get(dotted_key)
    if spec is None:
        raise ConfigError(
            f"unknown setting '{dotted_key}'\n"
            f"Valid keys: {', '.join(SETTING_SPECS)}"
        )
    return spec


_BOOL_WORDS = {
    "true": True, "1": True, "yes": True,
    "false": False, "0": False, "no": False,
}


def parse_setting_value(spec: SettingSpec, raw_value: str):
    """Strictly parse a CLI-provided string for `cswap config set`.

    Unlike the forgiving clamp on load, out-of-range or mistyped values raise
    ConfigError so the user learns about the problem when setting the value,
    not by silently degraded behavior at `cswap auto` time.
    """
    if spec.kind == "bool":
        # Never bool(str): bool("false") is True.
        parsed = _BOOL_WORDS.get(raw_value.strip().lower())
        if parsed is None:
            raise ConfigError(
                f"{spec.dotted} expects true or false (or 1/0, yes/no), "
                f"got '{raw_value}'"
            )
        return parsed
    if spec.kind == "choice":
        if raw_value not in spec.choices:
            raise ConfigError(
                f"{spec.dotted} must be one of: {', '.join(spec.choices)}"
            )
        return raw_value
    if spec.kind == "string":
        value = raw_value.strip()
        if not value:
            raise ConfigError(
                f"{spec.dotted} expects a non-empty value; use "
                f"'cswap config unset {spec.dotted}' to clear it"
            )
        return value
    try:
        value = int(raw_value) if spec.kind == "int" else float(raw_value)
    except ValueError:
        noun = "an integer" if spec.kind == "int" else "a number"
        # An optional number has no spelling for "unset" here; point at the
        # command that clears it instead of leaving "none" as a dead end.
        hint = (
            f"; use 'cswap config unset {spec.dotted}' to clear it"
            if spec.default is None
            else ""
        )
        raise ConfigError(
            f"{spec.dotted} expects {noun}, got '{raw_value}'{hint}"
        ) from None
    if not spec.lo <= value <= spec.hi:
        raise ConfigError(
            f"{spec.dotted} must be between {format_setting_value(spec.lo)} "
            f"and {format_setting_value(spec.hi)}"
        )
    return value


def format_setting_value(value) -> str:
    """Render a settings value the way settings.json writes it."""
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _read_raw_for_write(
    path: Path, *, remedy: str = "fix or delete it before changing settings"
) -> dict:
    """Raw read for the config write path: a corrupt file errors, never {}.

    ``_read_raw``'s degrade-to-defaults is right for reads, but a
    read-modify-write starting from ``{}`` would replace a malformed (and
    maybe hand-recoverable) file with a near-empty one. ``remedy`` ends the
    error; the default suits cswap's own file, which is safe to delete.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"could not read {path}: {e}") from e
    try:
        raw = json.loads(text.strip() or "{}")  # a touched, empty file is {}
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e}); {remedy}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} is not a JSON object; {remedy}")
    return raw


def set_setting(backup_root: Path, dotted_key: str, raw_value: str):
    """Validate and persist one key for `cswap config set`; returns the value.

    Writes only the given key (plus schemaVersion) — deliberately not
    ``save_settings``, which writes every known key and would freeze the
    current defaults into the file, pinning users to them if a later version
    changes a default. Unknown keys and sections in the file survive.
    """
    spec = setting_spec(dotted_key)
    value = parse_setting_value(spec, raw_value)
    path = settings_write_path(backup_root)
    raw = _read_raw_for_write(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get(spec.section)
    if not isinstance(section, dict):
        section = {}
    section[spec.json_key] = value
    raw[spec.section] = section
    atomic_write_json(path, raw)
    return value


def apply_preset(backup_root: Path, name: str) -> list[tuple[str, object]]:
    """Validate and persist every key in a named preset; returns (key, value)
    pairs. An unknown name raises ConfigError before anything is written."""
    if name not in PRESETS:
        raise ConfigError(f"unknown preset '{name}'\nValid presets: {', '.join(PRESETS)}")
    return [
        (dotted_key, set_setting(backup_root, dotted_key, raw_value))
        for dotted_key, raw_value in PRESETS[name].items()
    ]


def unset_setting(backup_root: Path, dotted_key: str) -> bool:
    """Remove one key from the file writes land in; False if not set there (no write)."""
    spec = setting_spec(dotted_key)
    path = settings_write_path(backup_root)
    raw = _read_raw_for_write(path)
    section = raw.get(spec.section)
    if not isinstance(section, dict) or spec.json_key not in section:
        return False
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    del section[spec.json_key]
    if not section:
        del raw[spec.section]
    atomic_write_json(path, raw)
    return True


def effective_settings(backup_root: Path) -> list[tuple[SettingSpec, object, bool]]:
    """(spec, effective value, explicitly set?) per key, in registry order.

    "Set" means the key is present in the merged settings.json plus
    settings.local.json — an explicit value equal to the default still counts
    — so `cswap config`'s "(default)" marker reflects the files, not value
    equality.
    """
    raw = _read_raw(settings_path(backup_root))
    loaded = {
        "autoswitch": load_settings(backup_root),
        "claude": load_claude_settings(backup_root),
        "ui": load_ui_settings(backup_root),
        "run": load_run_settings(backup_root),
        "updates": load_update_settings(backup_root),
        "usage": load_usage_settings(backup_root),
        "resume": load_resume_settings(backup_root),
    }
    rows = []
    for spec in SETTING_SPECS.values():
        section = raw.get(spec.section)
        is_set = isinstance(section, dict) and spec.json_key in section
        rows.append((spec, getattr(loaded[spec.section], spec.field), is_set))
    return rows


def merged_with_cli(settings: AutoSwitchSettings, args) -> AutoSwitchSettings:
    """Overlay non-None CLI overrides (argparse Namespace) onto settings."""
    overrides = {}
    for attr, field in (
        ("threshold", "threshold"),
        ("weekly_threshold", "weekly_threshold"),
        ("interval", "interval_seconds"),
        ("cooldown", "cooldown_seconds"),
        ("include_api_key_accounts", "include_api_key_accounts"),
        ("model", "model"),
        ("strategy", "strategy"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            overrides[field] = value
    if not overrides:
        return settings
    return _clamped(dataclasses.replace(settings, **overrides))


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomically write JSON with the backup dir's 0600/0700 modes.

    Shared by settings.json and the autoswitch state file (and any future
    machine-local state files beside them).

    **Writes THROUGH a symlink, never over it.** A rename swaps a directory
    ENTRY and does not follow links, so renaming onto a symlinked path
    DETACHES the link: the write succeeds, the content is right, and the
    link target silently stops receiving updates — until something restores
    the link (a dotfiles deploy), taking every change written since with
    it. Same shape as #192/#193, which fixed ``session.py``'s own writer;
    this is the shared JSON writer. Three consequences, each deliberate:

    - A DANGLING link still writes where it points; linking a path is a
      request to write there.
    - The temp file is created beside the RESOLVED target, so the rename
      stays on one filesystem and remains atomic (beside the LINK it would
      hit EXDEV whenever the target lives on another mount).
    - The 0700 hardening stays on the directory cswap owns. Applying it to
      the resolved parent would narrow a directory belonging to something
      else, and raise ``PermissionError`` outright when that parent is not
      ours to chmod. The written file still gets 0600, and ``mkstemp``
      creates it 0600 to begin with, so the secret is never exposed.
    """
    target = publish_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        # `path.parent`, NOT the target's: see the docstring.
        os.chmod(path.parent, 0o700)
    atomic_write_text(target, json.dumps(data, indent=2))
