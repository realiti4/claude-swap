"""The pin record: an account another tool keeps Claude Code's config on.

While it stands, ``.claude.json`` names that account whatever login is live.
That tool also answers Claude Code's profile requests as the pinned account,
so the ids Claude Code writes on a login (``oauth.login_account_ids``) can be
that account's too. Neither says whose login it is. cswap's own profile
requests are answered for the token they carry. Without the record and the
wiring nothing here changes anything.

The tool is the optional ``cswap_pin`` package. It takes some of the names here
from claude-swap, and it wires its proxy into the ``env`` block of
``.claude.json``. The undo of that wiring asks the package for nothing: the case
to undo it in is the package being broken or gone.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import socket
import sys
import time

from claude_swap import oauth, pin_package, settings
from claude_swap.claude_locks import proper_lockfile
from claude_swap.paths import get_default_global_config_path, get_global_config_path

# Beside settings.json. A settings file shared between machines keeps the
# record for the others, so one host opts out with this file.
PIN_CLEARED_FILENAME = "pin-cleared"

_logger = logging.getLogger("claude-swap")

# The receipt's keys: the env keys the package wrote, and what they displaced.
_WIRE_MARK = "_cswapPinWiredKeys"


def _raw_pin_record(switcher) -> tuple[str, str] | None:
    """The record, whether or not this host cleared it. Read as every setting
    is, ``settings.local.json`` over ``settings.json``."""
    path = settings.settings_path(switcher.backup_dir)
    section = settings._read_raw(path).get("remoteControl")
    if not isinstance(section, dict):
        return None
    email = section.get("pinnedEmail")
    if not isinstance(email, str) or not email:
        return None
    return email, section.get("pinnedOrganizationUuid") or ""


def _pinned_email_now(switcher) -> tuple[str, str] | None:
    """The record, None while this host's clear marker stands."""
    if (switcher.backup_dir / PIN_CLEARED_FILENAME).exists():
        return None
    return _raw_pin_record(switcher)


def pinned_identity(switcher) -> tuple[str, str] | None:
    """The pinned account as ``(email, organizationUuid)``, or None.

    Never raises: a hand-edited file must not break a command.
    """
    try:
        return _pinned_email_now(switcher)
    except Exception:  # noqa: BLE001
        return None


def _config_address(oauth_account) -> str:
    """``oauthAccount``'s address, casefolded; "" when it has none."""
    value = oauth_account.get("emailAddress")
    return value.casefold() if isinstance(value, str) else ""


def _safe(exc: object) -> str:
    """``exc`` as text, without the userinfo of a proxy URL."""
    return re.sub(r"(?<=://)[^/\s@]+@", "***@", str(exc))


def _slot_for(switcher, email: str | None, org_uuid: str | None) -> str | None:
    """The slot of ``(email, org_uuid)``: two slots may share an address."""
    try:
        data = switcher._get_sequence_data() or {}
        return switcher._find_account_slot(data, email, org_uuid or "")
    except Exception:  # noqa: BLE001
        return None


def identity_for_config(
    switcher, email: str | None = None, num: str | None = None
) -> dict | None:
    """The ``oauthAccount`` that names ``email``, by default the pinned
    account. None on any doubt, which leaves the config's field alone.

    From the slot's stored config, else from the roster: a slot added from a
    token has no account uuid in its config.
    """
    try:
        if email is None:
            email, org_uuid = pinned_identity(switcher)
            num = num or _slot_for(switcher, email, org_uuid)
        num = str(num or switcher._resolve_account_identifier(email))
        config = switcher._read_account_config(num, email)
        stored = json.loads(config).get("oauthAccount") if config else None
        if isinstance(stored, dict) and stored.get("accountUuid"):
            return stored
        row = switcher._get_sequence_data()["accounts"][num]
        if not row.get("uuid"):
            return stored or None
        named = {
            "emailAddress": email,
            "organizationUuid": row.get("organizationUuid") or "",
            "accountUuid": row["uuid"],
        }
        # Left out when unknown, so that Claude Code fills it in.
        if row.get("organizationName"):
            named["organizationName"] = row["organizationName"]
        return named
    except Exception:  # noqa: BLE001
        return None


def _live_login_for_config(switcher) -> dict | None:
    """The ``oauthAccount`` of the login that is live, for a config that stops
    naming the pinned account. The recorded active slot stands in where the
    login cannot say, as the config's name is the pin's."""
    try:
        data = switcher._get_sequence_data() or {}
        recorded = data["accounts"][str(data.get("activeAccountNumber"))]
        identity = recorded["email"], recorded.get("organizationUuid") or ""
        slot = switcher._active_slot(data, identity, cached=False)[0]
        return identity_for_config(switcher, data["accounts"][slot]["email"], slot)
    except Exception:  # noqa: BLE001
        return None


def _names(switcher, pinned: tuple[str, str]):
    """A test of whether an ``oauthAccount`` names ``pinned``, in the words a
    write of it uses: a stored config's organization can differ from the
    record's. False for every account when the record fits no slot and several
    hold its address: it cannot say which of them it means."""
    slot = _slot_for(switcher, *pinned)
    rows = (switcher._get_sequence_data() or {}).get("accounts", {}).values()
    if slot is None and sum(r.get("email") == pinned[0] for r in rows) > 1:
        return lambda _account: False
    own = identity_for_config(switcher, pinned[0], slot)
    own = own or {"emailAddress": pinned[0], "organizationUuid": pinned[1]}

    def key(account) -> tuple[str, str]:
        return _config_address(account), account.get("organizationUuid") or ""

    return lambda account: isinstance(account, dict) and key(account) == key(own)


# -- the wiring, and its undo -------------------------------------------------


def _configs() -> dict:
    """Both global configs: this terminal's and the default profile's."""
    return dict.fromkeys(
        (get_global_config_path(), get_default_global_config_path()))


def _read(path) -> dict | None:
    """A JSON object file: ``{}`` when absent, None when it cannot be read."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        # An unreadable receipt hides a wiring that may be live.
        _logger.warning("Could not read %s: %s", path, e)
        return None
    return raw if isinstance(raw, dict) else None


def _receipt(switcher, config_path):
    """One per config: a shared one would put one config's displaced values
    into the other."""
    key = hashlib.sha256(str(config_path).encode("utf-8")).hexdigest()[:16]
    return switcher.backup_dir / "pin-wiring" / f"{key}.json"


def _wiring(switcher, path, raw: dict) -> tuple[list[str], dict] | None:
    """``(env keys the package wrote, what they displaced)``, from the config's
    receipt or, from an older package, from the config itself.

    None without ``CSWAP_PIN_PORT`` in the env block: a receipt can outlive its
    wiring, and the keys it names may since hold the user's own proxy.
    """
    env = raw.get("env")
    if not isinstance(env, dict) or "CSWAP_PIN_PORT" not in env:
        return None
    for source in (_read(_receipt(switcher, path)), raw):
        source = source or {}
        keys = source.get(_WIRE_MARK)
        if isinstance(keys, list) and keys:
            saved = source.get(f"{_WIRE_MARK}Saved")
            # A displaced block with the pin's own port is not the user's.
            if not isinstance(saved, dict) or "CSWAP_PIN_PORT" in saved:
                saved = {}
            return [k for k in keys if isinstance(k, str)], saved
    return None


def wired_env_keys(switcher) -> dict:
    """``{config path: (keys, displaced)}`` for each wired config. The values
    can hold a proxy password: they never go into a message or a log."""
    found = {path: _wiring(switcher, path, _read(path) or {}) for path in _configs()}
    return {path: wiring for path, wiring in found.items() if wiring}


def env_keys_survive(before: dict) -> dict:
    """``{config path: keys}`` of ``before`` still in that config's env block.
    A config that cannot be read counts as left."""
    left = {}
    for path, (keys, saved) in before.items():
        raw = _read(path)
        env = (raw or {}).get("env")
        env = env if isinstance(env, dict) else {}
        still = keys if raw is None else [
            k for k in keys if k in env and env[k] != saved.get(k)]
        if still:
            left[path] = still
    return left


def _port(path) -> int | None:
    """The port a config's env block names."""
    try:
        port = int((_read(path) or {})["env"]["CSWAP_PIN_PORT"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return port if 0 < port <= 65535 else None


def _dead_ports(ports: set, timeout: float) -> set:
    """Those of ``ports`` that refuse three connects a second apart: unwiring a
    proxy that is only busy would unpin the machine."""
    for attempt in range(3):
        if attempt and ports:
            time.sleep(1.0)
        for port in list(ports):
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), timeout).close()
                ports.discard(port)
    return ports


def undo_wiring(
    switcher, *, dead_only: bool = False, connect_timeout: float = 2.0,
    lock_timeout: float | None = None,
) -> dict | None:
    """Put each wired config back as it was before the package wired it, and
    give a config that names the pinned account the live login's name again.

    ``dead_only`` leaves a wiring whose port answers, or cannot be read.
    ``lock_timeout`` is the total wait for the config locks. Returns None when
    there was nothing to do, else what `env_keys_survive` says.
    """
    found = wired_env_keys(switcher)
    ports: dict = {}
    if dead_only:
        ports = {path: _port(path) for path in found}
        dead = _dead_ports({p for p in ports.values() if p}, connect_timeout)
        found = {path: w for path, w in found.items() if ports[path] in dead}
        if not found:
            return None
    pinned = _raw_pin_record(switcher)
    if not found and pinned is None:
        return None
    live = names = None
    if pinned:
        names, live = _names(switcher, pinned), _live_login_for_config(switcher)
    deadline = None if lock_timeout is None else time.monotonic() + lock_timeout
    for path in found if dead_only else _configs():
        try:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            with proper_lockfile(path.parent / (path.name + ".lock"), timeout=wait):
                raw = _read(path)
                # Re-wired since it was probed: left to the next run.
                if not raw or (dead_only and _port(path) != ports[path]):
                    continue
                wiring = _wiring(switcher, path, raw)
                new = dict(raw)
                if live and names(new.get("oauthAccount")):
                    new["oauthAccount"] = live
                if wiring:
                    keys, saved = wiring
                    env = {k: v for k, v in raw["env"].items() if k not in keys}
                    new.pop(_WIRE_MARK, None)
                    new.pop(f"{_WIRE_MARK}Saved", None)
                    new["env"] = env | saved
                    if not new["env"]:
                        del new["env"]
                if new != raw:
                    switcher._write_json(path, new)
                if wiring:
                    # Emptied, not deleted: the package reads a missing
                    # receipt as "look in the config".
                    receipt = _receipt(switcher, path)
                    receipt.parent.mkdir(parents=True, exist_ok=True)
                    switcher._write_json(receipt, {_WIRE_MARK: []})
        except Exception as e:  # noqa: BLE001 - never skip the other config
            _logger.warning("%s could not be unwired: %s", path, e)
    return env_keys_survive(found)


def undo_before_launch(switcher) -> None:
    """Undo a wiring whose proxy is gone, on a launch's budget. Never raises:
    a launch must not fail on the pin."""
    with contextlib.suppress(Exception):
        undo_wiring(switcher, dead_only=True, connect_timeout=0.2,
                    lock_timeout=0.5)


def _drop_record(switcher, everywhere: bool) -> None:
    """Remove the two pin keys. A symlinked settings.json is one record for
    every host linking it, so unless ``everywhere`` it stays and this host
    opts out with the marker."""
    if _raw_pin_record(switcher) is None:
        return
    path = settings.settings_path(switcher.backup_dir)
    if path.is_symlink() and not everywhere:
        (switcher.backup_dir / PIN_CLEARED_FILENAME).touch()
        return
    for file in (path, path.with_name(settings.LOCAL_SETTINGS_FILENAME)):
        raw = settings._read_raw_for_write(file)
        section = raw.get("remoteControl")
        if isinstance(section, dict) and "pinnedEmail" in section:
            del section["pinnedEmail"]
            section.pop("pinnedOrganizationUuid", None)
            if not section:
                del raw["remoteControl"]
            settings.atomic_write_json(file, raw)


def clear_pin(switcher, everywhere: bool = False) -> tuple[bool, str]:
    """Remove the pin and its wiring. ``(ok, message)``.

    The package's ``clear_pin`` does it. Its answer stands when it reports a
    failure, or when the files show the record and the wired keys gone.
    """
    record = _raw_pin_record if everywhere else _pinned_email_now
    pinned = record(switcher)
    before = wired_env_keys(switcher)
    names = _names(switcher, pinned) if pinned else None
    answer = pin_package.ask("clear_pin", switcher, everywhere)
    if answer and (not answer[0] or (
            record(switcher) is None and not env_keys_survive(before))):
        return answer
    undo_wiring(switcher)
    survivors = env_keys_survive(before)
    # The record goes last: with it kept, a second clear can finish the first.
    if not survivors:
        try:
            _drop_record(switcher, everywhere)
            if everywhere:
                (switcher.backup_dir / PIN_CLEARED_FILENAME).unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001 - the record is read again below
            _logger.warning("The pin record could not be removed: %s", e)
    if survivors or record(switcher):
        return False, (
            "Could not remove the pin and its wiring; run `cswap pin --clear` "
            "again")
    if names and not names(_live_login_for_config(switcher)) and any(
            names((_read(p) or {}).get("oauthAccount")) for p in _configs()):
        return True, (
            "Unpinned the cloud account, but a config still names it as the "
            "logged-in account. Switch to the account you want")
    if pinned is None and not before:
        return True, "No cloud account pinned"
    return True, "Unpinned the cloud account"


def run(
    switcher, account: str | None, *, clear: bool = False,
    heal_only: bool = False, get_certdir: bool = False, ensure: bool = False,
    state: bool = False, everywhere: bool = False,
) -> int:
    """The verbs of ``cswap pin`` that must work when the package cannot. Its
    ``command`` calls this, and so does the CLI without it; ``account`` is
    unused, pinning being the package's.
    """
    if get_certdir:
        print(switcher.backup_dir / "pin-proxy")
    elif ensure:
        # Run before every launch: silent, and nothing to do without a pin.
        with contextlib.suppress(Exception):
            if wired_env_keys(switcher) or _pinned_email_now(switcher):
                answer = pin_package.ask(
                    "heal_pin", switcher, connect_timeout=0.2, lock_timeout=0.5)
                # A False is final: the package knows more than a connect tells.
                if answer is None or answer[0]:
                    undo_before_launch(switcher)
    elif state:
        answer = pin_package.ask("pin_state", switcher)
        if answer is None:
            left = wired_env_keys(switcher) or pinned_identity(switcher)
            answer = ("NOT-OK", "a pin is left that cannot be checked") if left \
                else ("OK", "nothing wired, nothing recorded")
        print(answer[0])
        print(answer[1], file=sys.stderr)
    elif heal_only:
        answer = pin_package.ask("heal_pin", switcher)
        if answer:
            print(answer[1])
        else:
            left = undo_wiring(switcher, dead_only=True)
            print(
                "Nothing to heal" if left is None else
                "A cloud pin wiring whose proxy is gone could not be removed; "
                "run `cswap pin --heal --debug` for the reason" if left else
                "Removed a cloud pin wiring whose proxy was gone")
    elif clear:
        ok, message = clear_pin(switcher, everywhere)
        print(message)
        return 0 if ok else 1
    return 0


def without_pinned_ids(switcher, credentials: str) -> str:
    """``credentials`` without the account ids, when they are the pinned one's.

    Another account's ids stay, and so do the pinned account's ids from its
    other organization. Returns the input on any failure.
    """
    try:
        ids = oauth.login_account_ids(credentials)
        if ids is None:
            return credentials
        pinned = pinned_identity(switcher)
        if pinned is None:
            return credentials
        data = switcher._get_sequence_data() or {}
        slot = switcher._find_account_slot(data, *pinned)
        uuid = data.get("accounts", {}).get(slot, {}).get("uuid")
        if not uuid:
            # The roster cannot say. The config still can, while it names
            # the pinned account.
            named = switcher._get_current_identity_triple()
            if named and named[:2] == pinned:
                uuid = named[2]
        if ids[0] != uuid or (ids[1] and pinned[1] and ids[1] != pinned[1]):
            return credentials
        payload = json.loads(credentials)
        payload["claudeAiOauth"] = {
            key: value
            for key, value in payload["claudeAiOauth"].items()
            if key not in ("accountUuid", "organizationUuid")
        }
        return json.dumps(payload)
    except Exception as e:  # noqa: BLE001 - never block a write
        _logger.warning("Pinned ids not stripped: %r", e)
        return credentials
