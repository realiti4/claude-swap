"""The pin, set by the optional ``cswap_pin`` package: Claude Code's config,
and the ids on a login it refreshes, name one account whoever is logged in.
Without the pin's folder, record or wiring nothing here changes anything.

The package takes some names from here and wires its proxy into the ``env``
block of ``.claude.json``. The undo of that wiring asks it for nothing, since
it may be broken or gone.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import logging
import os
import re
import socket
import sys
import time

from claude_swap import oauth
from claude_swap import settings
from claude_swap.claude_locks import proper_lockfile
from claude_swap.locking import FileLock
from claude_swap.paths import get_default_global_config_path, get_global_config_path

_logger = logging.getLogger("claude-swap")

# In the backup folder. The pin makes it, and only `cswap purge` removes it.
PIN_DIRNAME = "pin-proxy"
PIN_IDENTITY_FILENAME = "pin-identity.json"
# Beside settings.json: one host's opt-out of a record shared between machines.
PIN_CLEARED_FILENAME = "pin-cleared"

# The live login fits no slot that can be proven.
UNKNOWN = ("an unknown account", "", "")

# The receipt's keys: the env keys the package wrote, and what they displaced.
_WIRE_MARK = "_cswapPinWiredKeys"


def has_run(switcher) -> bool:
    """Whether a pin was ever set on this machine. One ``stat``."""
    return os.path.isdir(switcher.backup_dir / PIN_DIRNAME)


def _identity_file(switcher):
    """Where the package remembers the pinned ``oauthAccount``."""
    return switcher.backup_dir / PIN_DIRNAME / PIN_IDENTITY_FILENAME


def stands(switcher) -> bool:
    """Whether the config's account name may be the pin's. Never raises. Either
    source alone counts: a failed re-pin drops the identity file, another
    machine drops the record."""
    if not has_run(switcher):
        return False
    return (os.path.exists(_identity_file(switcher))
            or pinned_identity(switcher) is not None)


def installed() -> bool:
    """Whether there is a ``cswap_pin`` to ask, broken or not."""
    return importlib.util.find_spec("cswap_pin") is not None


def ask(name: str, *args, **kwargs):
    """``cswap_pin.proxy.<name>(...)``; None with no package or on failure."""
    try:
        from cswap_pin import proxy

        return getattr(proxy, name)(*args, **kwargs)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:
        # A panic in a Rust binding is not an Exception, and must not break a
        # command.
        _logger.debug("cswap_pin.%s failed: %r", name, e)
        return None


def pinned_account(switcher) -> dict | None:
    """The ``oauthAccount`` the package remembers for a standing pin."""
    if not stands(switcher):
        return None
    account = ask("remembered_pin_identity", switcher.backup_dir / PIN_DIRNAME)
    if isinstance(account, dict) and account.get("emailAddress"):
        return account
    return None


def launch_env(switcher, env: dict) -> dict:
    """``env``, or the environment the package wants claude started with. A
    wiring whose proxy is gone still applies when claude starts, so one the
    package did not route around is undone."""
    # A session profile is not routed or touched: its own name says whose login
    # it holds, and through the pin Claude Code would write the pinned one's.
    if "CLAUDE_CONFIG_DIR" in env or not has_run(switcher):
        return env
    if stands(switcher):
        # A copy: a package that fails half way must leave claude's env alone.
        answer = ask("launch_env", switcher, dict(env))
        if answer and isinstance(answer, dict) and answer != env and all(
            isinstance(part, str) for item in answer.items() for part in item
        ):
            return answer
    undo_before_launch(switcher)
    return env


def login_ids(switcher, credentials: str) -> tuple[str, str] | None:
    """``oauth.login_account_ids``, but none once a pin has run here: the ids
    can be the pinned account's on any login, also after a clear."""
    return None if has_run(switcher) else oauth.login_account_ids(credentials)


def without_ids(switcher, credentials: str) -> str:
    """``credentials`` as stored or exported: without the account ids once a
    pin has run. Anything that carries none is returned as it came."""
    if not has_run(switcher) or oauth.login_account_ids(credentials) is None:
        return credentials
    payload = json.loads(credentials)
    for key in ("accountUuid", "organizationUuid"):
        payload["claudeAiOauth"].pop(key, None)
    return json.dumps(payload)


def without_wiring(switcher, config: str) -> str:
    """``config`` as stored or exported: with its env from before the pin, so
    that writing it whole cannot bring back a wiring cleared since. Only now is
    the receipt with the displaced values sure to be there. Anything without a
    wiring is returned as it came."""
    if not has_run(switcher):
        return config
    # Text that is no JSON object with a port in its env raises here and holds
    # no wiring. A switch must not stop on any other failure either.
    with contextlib.suppress(Exception):
        raw = json.loads(config)
        port = raw["env"]["CSWAP_PIN_PORT"]
        wiring = _wiring(switcher, get_global_config_path(), raw)
        # Not the receipt's keys alone: a text stored under an older wiring
        # holds entries that this receipt does not list.
        keys = [k for k, v in raw["env"].items() if _pins_own(k, v, port)]
        saved = wiring[1] if wiring else {}
        return json.dumps(_unwired(raw, keys, saved), indent=2)
    return config


# -- the names the package takes from here -----------------------------------


def _raw_pin_record(switcher) -> tuple[str, str] | None:
    """The record, cleared on this host or not, the local overlay applied."""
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
    """The pinned account as ``(email, organizationUuid)``, or None. Never
    raises: a hand-edited file must not break a command."""
    try:
        return _pinned_email_now(switcher)
    except Exception:  # noqa: BLE001
        return None


def _config_address(account) -> str:
    """An ``oauthAccount``'s address, casefolded; "" when it has none."""
    value = account.get("emailAddress")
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
    """The ``oauthAccount`` naming ``email`` in slot ``num``: the slot's stored
    config, else the roster. None on any doubt, as without a slot: the address
    alone can name another organization's."""
    if num is None:
        return None
    try:
        num = str(num)
        named = json.loads(switcher._config_naming_slot(
            '{"oauthAccount": null}', num, email))["oauthAccount"]
        # A slot added from a token has no account uuid in its stored config.
        uuid = switcher._get_sequence_data()["accounts"][num].get("uuid")
        if named and uuid and not named.get("accountUuid"):
            named["accountUuid"] = uuid
        return named
    except Exception:  # noqa: BLE001
        return None


def _proven_name(switcher, path) -> dict | None:
    """The ``oauthAccount`` of the slot whose login the profile of ``path`` is
    proven to hold, by a stored backup or the sign-in's stamp; else None."""
    # Defined, the variable can make this read another profile's store.
    if (path != get_default_global_config_path()
            and os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR") is not None):
        return None
    preset = None
    if path != get_global_config_path():
        preset = os.environ.pop("CLAUDE_CONFIG_DIR", None)
    try:
        data = switcher._get_sequence_data() or {}
        slot, _ = switcher._active_slot(data, ("", ""), cached=False, proof=True)
        if slot is None:
            return None
        return identity_for_config(switcher, data["accounts"][slot]["email"], slot)
    except Exception:  # noqa: BLE001 - unproven
        return None
    finally:
        if preset is not None:
            os.environ["CLAUDE_CONFIG_DIR"] = preset


def _live_login_for_config(switcher) -> dict | None:
    """For the package's clear and rollback: this terminal's proven name."""
    return _proven_name(switcher, get_global_config_path())


def _pinned_accounts(switcher, record: tuple[str, str] | None) -> list:
    """The ``oauthAccount``s a pin writes: the record's account, and what the
    package's identity file holds."""
    accounts = []
    if record:
        email, org = record
        rows = (switcher._get_sequence_data() or {}).get("accounts", {})
        uuid = rows.get(_slot_for(switcher, email, org), {}).get("uuid")
        accounts.append(
            {"emailAddress": email, "organizationUuid": org, "accountUuid": uuid})
    if remembered := _read(_identity_file(switcher)):
        accounts.append(remembered)
    return accounts


def _is_one_of(account, pinned: list) -> bool:
    """Whether an ``oauthAccount`` names one of ``pinned``: by address or
    account uuid, and in no other organization."""
    if not isinstance(account, dict):
        return False
    address, uuid = _config_address(account), account.get("accountUuid")
    org = account.get("organizationUuid")
    return any(
        (address and address == _config_address(other)
         or uuid and uuid == other.get("accountUuid"))
        and not (org and other.get("organizationUuid")
                 and org != other["organizationUuid"])
        for other in pinned)


def _config_names_the_pin(switcher, current, pinned: tuple[str, str]) -> bool:
    """Whether ``current`` names the pin of record ``pinned``."""
    return _is_one_of(current, _pinned_accounts(switcher, pinned))


# -- the undo of the wiring --------------------------------------------------


def _configs() -> dict:
    """Both global configs: this terminal's and the default profile's."""
    return dict.fromkeys((get_global_config_path(), get_default_global_config_path()))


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
    """One per config, so that neither gets the other's displaced values."""
    key = hashlib.sha256(str(config_path).encode("utf-8")).hexdigest()[:16]
    return switcher.backup_dir / "pin-wiring" / f"{key}.json"


def _pins_own(key: str, value, port) -> bool:
    """Whether an env entry is that of the pin on ``port``: the port itself, its
    address, or a file of its folder."""
    return (key == "CSWAP_PIN_PORT"
            or os.path.basename(os.path.dirname(f"{value}")) == PIN_DIRNAME
            or bool(re.search(
                rf"127\.0\.0\.1:{re.escape(f'{port}')}(?!\d)", f"{value}")))


def _wiring(switcher, path, raw: dict) -> tuple[list[str], dict] | None:
    """``(env keys to remove, values to put back)``, by the receipt or, from an
    older package, the config. None without ``CSWAP_PIN_PORT``: a receipt can
    outlive its wiring. The values can hold a proxy password: never log them."""
    env = raw.get("env")
    if not isinstance(env, dict) or "CSWAP_PIN_PORT" not in env:
        return None
    for source in (_read(_receipt(switcher, path)), raw):
        source = source or {}
        keys = source.get(_WIRE_MARK)
        if isinstance(keys, list) and keys:
            saved = source.get(f"{_WIRE_MARK}Saved")
            saved = saved if isinstance(saved, dict) else {}
            # An older pin's wiring was displaced: its own is not the user's.
            if "CSWAP_PIN_PORT" in saved:
                old = saved["CSWAP_PIN_PORT"]
                saved = {k: v for k, v in saved.items()
                         if not _pins_own(k, v, old)}
            # A value pointed elsewhere since is the user's: it stays.
            ours = [k for k in keys if isinstance(k, str) and k in env
                    and _pins_own(k, env[k], env["CSWAP_PIN_PORT"])]
            return ours, {k: v for k, v in saved.items()
                          if k in ours or k not in keys and k not in env}
    return None


def _unwired(raw: dict, keys: list[str], saved: dict) -> dict:
    """``raw`` without the wiring: ``keys`` out of its env, ``saved`` back in."""
    env = {k: v for k, v in raw["env"].items() if k not in keys}
    new = {k: v for k, v in raw.items()
           if k not in (_WIRE_MARK, f"{_WIRE_MARK}Saved")}
    new["env"] = env | saved
    if not new["env"]:
        del new["env"]
    return new


def _port_keys() -> dict:
    """``{config path: env keys that are the pin's}`` for each config whose env
    block names its port, receipt or none, and ``[]`` for one that cannot be
    read: nothing says it is unwired."""
    left = {}
    for path in _configs():
        raw = _read(path)
        env = (raw or {}).get("env")
        if raw is None:
            left[path] = []
        elif isinstance(env, dict) and "CSWAP_PIN_PORT" in env:
            left[path] = [k for k, v in env.items()
                          if _pins_own(k, v, env["CSWAP_PIN_PORT"])]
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
) -> bool:
    """Put back each config's env from before its wiring; True if one was.

    ``dead_only`` leaves a wiring whose port answers, or cannot be read.
    ``lock_timeout`` is the wait for each config's lock."""
    found = [path for path in _configs()
             if _wiring(switcher, path, _read(path) or {})]
    ports: dict = {}
    if dead_only:
        ports = {path: _port(path) for path in found}
        dead = _dead_ports({p for p in ports.values() if p}, connect_timeout)
        found = [path for path in found if ports[path] in dead]
    undone = False
    for path in found:
        try:
            with proper_lockfile(
                    path.parent / (path.name + ".lock"), timeout=lock_timeout):
                raw = _read(path)
                # Re-wired since it was probed: left to the next run.
                if raw is None or (dead_only and _port(path) != ports[path]):
                    continue
                wiring = _wiring(switcher, path, raw)
                if not wiring:
                    continue
                switcher._write_json(path, _unwired(raw, *wiring))
                undone = True
                # Only after the config. Emptied, not deleted: the package
                # reads a missing receipt as "look in the config".
                receipt = _receipt(switcher, path)
                receipt.parent.mkdir(parents=True, exist_ok=True)
                switcher._write_json(receipt, {_WIRE_MARK: []})
        except Exception as e:  # noqa: BLE001 - never skip the other config
            _logger.warning("%s could not be unwired: %s", path, _safe(e))
    return undone


def undo_before_launch(switcher) -> None:
    """Undo a dead wiring on a launch's budget. A launch never fails on it."""
    with contextlib.suppress(Exception):
        undo_wiring(switcher, dead_only=True, connect_timeout=0.2,
                    lock_timeout=0.5)


# -- a clear -----------------------------------------------------------------


def _renamed(switcher, path, pinned: list) -> dict | None:
    """``path``'s config with the pin's name replaced by its own login's, or
    removed where nothing proves that one: Claude Code then writes it. None
    where it stays as it is."""
    raw = _read(path) or {}
    current = raw.get("oauthAccount")
    if not _is_one_of(current, pinned):
        return None
    name = _proven_name(switcher, path)
    if not name:
        return {k: v for k, v in raw.items() if k != "oauthAccount"}
    # The same account keeps the fields Claude Code added.
    same = (
        _config_address(current) == _config_address(name)
        and (current.get("organizationUuid") or "")
        == (name.get("organizationUuid") or ""))
    return None if same else raw | {"oauthAccount": name}


def _name_configs(switcher, pinned: list) -> list:
    """Take the pin's name out of both configs. Returns those that may still
    carry it: unreadable, or not written."""
    left = []
    for path in _configs():
        if _read(path) is None:
            left.append(path)
            continue
        try:
            # A name that stays needs no lock.
            if _renamed(switcher, path, pinned) is None:
                continue
            with proper_lockfile(path.parent / (path.name + ".lock")):
                # Read again: it can have changed while this waited.
                if (new := _renamed(switcher, path, pinned)) is not None:
                    switcher._write_json(path, new)
        except Exception as e:  # noqa: BLE001 - never skip the other config
            _logger.warning("%s could not be renamed: %s", path, _safe(e))
            left.append(path)
    return left


def _may_name(left: list) -> str:
    return (f"{' and '.join(map(str, left))} may still name the pinned account "
            "as logged in: in a terminal that uses that config, switch to "
            "another account and back")


def _drop_record(switcher, everywhere: bool) -> None:
    """Remove the two pin keys. A symlinked settings.json is every linking
    host's record, so unless ``everywhere`` this host only opts out of it."""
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
    """Remove the pin and its wiring. ``(ok, message)``, by what is read back.

    Under the roster lock, so that no switch comes between a login read and the
    name written for it."""
    with FileLock(switcher.lock_file):
        return _clear_pin_locked(switcher, everywhere)


def _clear_pin_locked(switcher, everywhere: bool = False) -> tuple[bool, str]:
    """:func:`clear_pin`'s body; the caller holds ``switcher.lock_file``."""
    record = _raw_pin_record if everywhere else _pinned_email_now
    pinned = _pinned_accounts(switcher, record(switcher))
    if left := _name_configs(switcher, pinned):
        return False, (
            f"Could not read or lock {' and '.join(map(str, left))}, so a "
            "pin may still stand. Repair the file if it is damaged, then run "
            "`cswap pin --clear` again")
    before = _port_keys()
    if ask("clear_pin", switcher, everywhere) is None:
        undo_wiring(switcher)
    if wired := _port_keys():
        # The package can be past its record and identity file by now.
        named = [] if stands(switcher) else _name_configs(switcher, pinned)
        todo = []
        for path, keys in wired.items():
            if not keys:
                todo.append(
                    f"{path} could not be read and may still lead to the pin, "
                    "repair it and run `cswap pin --clear` again")
                continue
            how = (
                "run `cswap pin --clear` again"
                if _wiring(switcher, path, _read(path) or {}) else
                "and nothing says how to undo it: delete those entries from "
                "its \"env\" block")
            todo.append(f"{path} still leads to the pin (wiring: "
                        f"{', '.join(keys)}), {how}")
        if named:
            todo.append(_may_name(named))
        return False, f"The pin was not cleared: {'; '.join(todo)}"
    try:
        _drop_record(switcher, everywhere)
        if everywhere:
            (switcher.backup_dir / PIN_CLEARED_FILENAME).unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 - the record is read again below
        _logger.warning("The pin record could not be removed: %s", e)
    if record(switcher):
        return False, (
            "Could not remove the pin record from "
            f"{settings.settings_path(switcher.backup_dir)}; run "
            "`cswap pin --clear` again")
    # A switch writes the file's name for as long as the file is there.
    identity = _identity_file(switcher)
    with contextlib.suppress(OSError):
        identity.unlink(missing_ok=True)
    if os.path.lexists(identity):
        return False, (
            f"Could not remove {identity}, which brings the pinned name back "
            "at the next switch. Delete it")
    # Again: a daemon that runs writes the name back while that file is there.
    if left := _name_configs(switcher, pinned):
        return False, _may_name(left)
    if pinned or before:
        return True, "Unpinned the cloud account"
    return True, "No cloud account pinned"


# -- `cswap pin` without the package's answer --------------------------------


def _heal(switcher, **budget):
    """The package's ``heal_pin``. The folder is made first for a pin taken over
    from shared settings: it writes the pinned name before making the folder."""
    if installed() and pinned_identity(switcher):
        with contextlib.suppress(OSError):
            (switcher.backup_dir / PIN_DIRNAME).mkdir(parents=True, exist_ok=True)
    return ask("heal_pin", switcher, **budget)


def run(
    switcher, account: str | None, *, clear: bool = False,
    heal_only: bool = False, get_certdir: bool = False, ensure: bool = False,
    state: bool = False, everywhere: bool = False,
) -> int:
    """The verbs of ``cswap pin`` that must work when the package cannot, called
    by its ``command`` and by the CLI without it. Pinning is the package's, so
    ``account`` is unused."""
    if get_certdir:
        print(switcher.backup_dir / PIN_DIRNAME)
    elif ensure:
        # Run before every launch: silent, and nothing to do without a pin.
        with contextlib.suppress(Exception):
            if _port_keys() or _pinned_email_now(switcher):
                answer = _heal(switcher, connect_timeout=0.2, lock_timeout=0.5)
                # A False is final: the package knows more than a connect tells.
                if answer is None or answer[0]:
                    undo_before_launch(switcher)
    elif state:
        answer = ask("pin_state", switcher)
        if answer is None:
            left = _port_keys() or pinned_identity(switcher)
            # A package that is there and said nothing has judged nothing.
            word = "UNKNOWN" if installed() else "NOT-OK"
            answer = (word, "a pin may be left that cannot be checked") if left \
                else ("OK", "nothing wired, nothing recorded")
        print(answer[0])
        print(answer[1], file=sys.stderr)
    elif heal_only:
        answer = _heal(switcher)
        if answer:
            print(answer[1])
        else:
            undone = undo_wiring(switcher, dead_only=True)
            print(
                "A cloud pin wiring is left: its proxy still answers, or it "
                "could not be undone. `cswap pin --clear` removes it or says "
                "how" if _port_keys() else
                "Removed a cloud pin wiring whose proxy was gone"
                if undone else "Nothing to heal")
    elif clear:
        ok, message = clear_pin(switcher, everywhere)
        print(message)
        return 0 if ok else 1
    return 0
