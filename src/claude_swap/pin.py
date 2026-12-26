"""The pin record: an account another tool keeps Claude Code's config on.

While it stands, ``.claude.json`` names that account whatever login is live.
That tool also answers Claude Code's profile requests as the pinned account,
so the ids Claude Code writes on a login (``oauth.login_account_ids``) can be
that account's too. Neither says whose login it is. cswap's own profile
requests are answered for the token they carry. Claude Code copies those ids
on at each refresh, so the roster lists each account cswap pins or unpins here,
and each name a clear leaves. A listed account's ids say nothing from then on.
Without the record, the wiring
and that list nothing here changes anything.

The tool is the optional ``cswap_pin`` package: it takes some names from here and
wires its proxy into the ``env`` block of ``.claude.json``. The undo of that
wiring asks it for nothing, since it may be broken or gone.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import sys
import time

from claude_swap import oauth, pin_package, settings
from claude_swap.claude_locks import proper_lockfile
from claude_swap.locking import FileLock
from claude_swap.models import get_timestamp
from claude_swap.paths import get_default_global_config_path, get_global_config_path
from claude_swap.printer import warning

# Beside settings.json. A settings file shared between machines keeps the
# record for the others, so one host opts out with this file.
PIN_CLEARED_FILENAME = "pin-cleared"

_logger = logging.getLogger("claude-swap")

# The receipt's keys: the env keys the package wrote, and what they displaced.
_WIRE_MARK = "_cswapPinWiredKeys"

# The roster's list of [accountUuid, organizationUuid], one per account pinned
# or name left, with the address where no account id is known.
_EVER_PINNED = "everPinned"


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
    """The ``oauthAccount`` naming ``email``, by default the pinned account: the
    slot's stored config, else the roster, since a slot added from a token has
    no account uuid in its config. None on any doubt, which changes nothing."""
    try:
        if email is None:
            email, org_uuid = pinned_identity(switcher)
            num = num or _slot_for(switcher, email, org_uuid)
        num = str(num or switcher._resolve_account_identifier(email))
        row = switcher._get_sequence_data()["accounts"][num]
        config = switcher._read_account_config(num, email)
        stored = json.loads(config).get("oauthAccount") if config else None
        # A stored config can name another account, the pinned one too.
        if not isinstance(stored, dict) or (
                stored.get("emailAddress"), stored.get("organizationUuid") or ""
        ) != (row.get("email"), row.get("organizationUuid") or ""):
            stored = None
        if stored and stored.get("accountUuid"):
            return stored
        if not row.get("uuid"):
            return stored
        named = {"emailAddress": email, "accountUuid": row["uuid"],
                 "organizationUuid": row.get("organizationUuid") or ""}
        # Left out when unknown, so that Claude Code fills it in.
        if row.get("organizationName"):
            named["organizationName"] = row["organizationName"]
        return named
    except Exception:  # noqa: BLE001
        return None


def _store_elsewhere(path) -> bool:
    """Whether a login read for the profile of ``path`` can be another
    profile's. Claude Code exports the variable to the shells it starts:
    non-empty it names a store of its own, empty the default profile's."""
    store = os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    return store is not None and (
        store != "" or path != get_default_global_config_path())


def _login_names(switcher, *, here_only: bool = False) -> dict:
    """``{config path: the oauthAccount of the login its own profile holds}``,
    None where that login does not say whose it is. ``here_only`` leaves the
    default profile unread from another, which changes the environment."""
    from claude_swap.session import SessionManager  # which imports this module

    here, default = get_global_config_path(), get_default_global_config_path()
    reads = {here: switcher.live_login_account}
    if default != here and not here_only:
        reads[default] = SessionManager(switcher)._default_login_account
    names = dict.fromkeys(reads)
    for path, read in reads.items():
        if _store_elsewhere(path):
            continue
        with contextlib.suppress(Exception):
            # No label, so only the login's ids, a matching backup or its stamp
            # answer: the recorded active slot can be another account's (`cswap
            # add` under a second profile moves it, a freed number is taken
            # again).
            data = switcher._get_sequence_data()
            found = read(("", ""))
            num = _slot_for(switcher, *found) if found else _stamp_slot(
                switcher, data, _own_login(switcher, path) or "")
            if num:
                email = data["accounts"][num]["email"]
                names[path] = identity_for_config(switcher, email, num)
    return names


def _live_login_for_config(switcher) -> dict | None:
    """The one ``oauthAccount`` the package may write. It writes it over this
    terminal's name without looking, and into the other config where that names
    the pin, so None unless both are right: `clear_pin` then names each itself."""
    pinned = _raw_pin_record(switcher)
    if pinned is None:
        return None
    names, logins = _names(switcher, pinned), _login_names(switcher)
    here = get_global_config_path()
    named = [p for p in logins if names((_read(p) or {}).get("oauthAccount"))]
    if here not in named or any(logins[p] != logins[here] for p in named):
        return None
    return logins[here]


def _stamp_slot(switcher, data: dict, login: str) -> str | None:
    """The slot ``login``'s stamp names (``_login_stamp_slot``), unless ids it
    carries rule that slot out."""
    slot = switcher._login_stamp_slot(oauth.extract_oauth_data(login), data)
    ids = switcher._login_ids_without_pin_stamp(login)
    if slot and ids and (
            switcher._login_ids_fit_slot(data["accounts"][slot], *ids) is False):
        return None
    return slot


def _own_login(switcher, path) -> str | None:
    """The login of the profile ``path`` belongs to, from the store
    `_login_names` reads for it; None where that read cannot be trusted."""
    if _store_elsewhere(path):
        return None
    preset = None
    if path != get_global_config_path():
        preset = os.environ.pop("CLAUDE_CONFIG_DIR", None)
    try:
        active = switcher._read_active_credentials()
    except Exception:  # noqa: BLE001
        return None
    finally:
        if preset is not None:
            os.environ["CLAUDE_CONFIG_DIR"] = preset
    if active.keychain_unavailable or active.degraded:
        return None
    return active.value


def _own_token(switcher, path) -> str | None:
    login = _own_login(switcher, path)
    return oauth.extract_access_token(login) if login else None


def _server_name(switcher, token: str) -> dict | None:
    """The ``oauthAccount`` of the account the server says ``token`` is for.
    None without an answer that has an address and an organization (it always
    has an account uuid). Sends a request, so never called under a lock."""
    said = oauth.fetch_oauth_profile(token)
    if not said or not said["email"] or said["organizationUuid"] is None:
        return None
    email, org = said["email"], said["organizationUuid"]
    slot = _slot_for(switcher, email, org)
    stored = identity_for_config(switcher, email, slot) if slot else None
    if stored and stored.get("accountUuid") == said["uuid"]:
        return stored
    return {"emailAddress": email, "accountUuid": said["uuid"],
            "organizationUuid": org}


def _names(switcher, pinned: tuple[str, str]):
    """A test of whether an ``oauthAccount`` names ``pinned``, as a write of it
    would. Never, when the record fits no slot and several hold its address: it
    cannot say which of them it means."""
    slot = _slot_for(switcher, *pinned)
    rows = (switcher._get_sequence_data() or {}).get("accounts", {}).values()
    if slot is None and sum(r.get("email") == pinned[0] for r in rows) > 1:
        return lambda _account: False
    own = identity_for_config(switcher, pinned[0], slot)
    own = own or {"emailAddress": pinned[0], "organizationUuid": pinned[1]}

    def names(account) -> bool:
        if not isinstance(account, dict) or (
                _config_address(account) != _config_address(own)):
            return False
        here, there = (a.get("organizationUuid") or "" for a in (account, own))
        ids = account.get("accountUuid"), own.get("accountUuid")
        if not all(ids):
            return here == there
        # One person's accounts in two organizations share a uuid, so a blank
        # organization settles nothing where a second slot has it.
        return ids[0] == ids[1] and (here == there or not (here and there)
                and sum(r.get("uuid") == ids[0] for r in rows) == 1)

    return names


def _same_account(one, other) -> bool:
    """Whether two ``oauthAccount`` are one account. One person's accounts can
    share an address and an account uuid, so an organization that only one of
    the two has tells them apart."""
    if not isinstance(one, dict) or not isinstance(other, dict):
        return False
    ids = one.get("accountUuid"), other.get("accountUuid")
    if not all(ids):
        ids = _config_address(one), _config_address(other)
    return ids[0] == ids[1] and (
        one.get("organizationUuid") or "") == (other.get("organizationUuid") or "")


def _name_keys(account: dict) -> list:
    """The entries `everPinned` may hold for an ``oauthAccount``: by its
    account id, which it is listed under where it has one, and by address."""
    org = account.get("organizationUuid") or ""
    return [(key, org) for key in
            (account.get("accountUuid"), _config_address(account)) if key]


def _once_pinned(switcher):
    """A test of whether an ``oauthAccount`` names an account once pinned here."""
    listed = _ever_pinned(switcher)
    return lambda account: isinstance(account, dict) and any(
        key in listed for key in _name_keys(account))


def was_pinned_here(switcher, account: dict) -> bool:
    """Whether an ``oauthAccount`` names an account once pinned here."""
    return _once_pinned(switcher)(account)


def names_once_pinned(switcher, identity: tuple[str, str, str]) -> bool:
    """Whether ``identity``, what this terminal's config names, is an account
    once pinned here that nothing on this machine shows the live login to be.
    A clear can leave such a name."""
    email, org, uuid = identity
    named = {"emailAddress": email, "organizationUuid": org, "accountUuid": uuid}
    return _once_pinned(switcher)(named) and not _same_account(
        named, _login_names(switcher, here_only=True)[get_global_config_path()])


def _config_names_the_pin(switcher, current, pinned: tuple[str, str]) -> bool:
    """`_names`, in the call the package makes."""
    return _names(switcher, pinned)(current)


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


def _on_port(value, port) -> bool:
    """Whether an env value leads to ``port`` on this machine."""
    return bool(re.search(rf"127\.0\.0\.1:{re.escape(f'{port}')}(?!\d)", f"{value}"))


def _wiring(switcher, path, raw: dict) -> tuple[list[str], dict] | None:
    """``(env keys the package wrote, what they displaced)``, from the receipt
    or, from an older package, the config. None without ``CSWAP_PIN_PORT``: a
    receipt can outlive its wiring, and its keys may hold the user's proxy."""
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
            # A proxy pointed elsewhere since is the user's: it stays, and
            # what the wiring displaced does not come back over it.
            theirs = {k for k in ("HTTPS_PROXY", "https_proxy",
                                  "ALL_PROXY", "all_proxy")
                      if not _on_port(env.get(k, ""), env["CSWAP_PIN_PORT"])}
            return ([k for k in keys if isinstance(k, str) and k not in theirs],
                    {k: v for k, v in saved.items() if k not in theirs})
    return None


def _port_keys() -> dict:
    """``{config path: env keys that lead to the pin}`` for each config whose env
    block names its port, receipt or none."""
    envs = {path: (_read(path) or {}).get("env") for path in _configs()}
    return {
        path: [k for k, v in env.items()
               if k == "CSWAP_PIN_PORT" or _on_port(v, env["CSWAP_PIN_PORT"])
               or (k == "NODE_EXTRA_CA_CERTS" and "pin-proxy" in str(v))]
        for path, env in envs.items()
        if isinstance(env, dict) and "CSWAP_PIN_PORT" in env}


def left_wiring(before: dict) -> dict:
    """``before``'s survivors, and each config still naming the pin's port."""
    return _port_keys() | env_keys_survive(before)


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
    lock_timeout: float | None = None, names=None,
    logins: dict | None = None, asked: dict | None = None,
) -> dict | None:
    """Put each wired config back as it was before the package wired it, and
    give a config that names the pinned account its own login's name again.

    ``dead_only`` leaves a wiring whose port answers, or cannot be read.
    ``lock_timeout`` is the total wait for the config locks. ``names`` tests
    whether a config names the pinned account, by default as the record says.
    ``logins`` (`_login_names`) is what to name such a config; `names_kept`
    passes its own, where ``{}`` removes the name. ``asked`` is
    ``{config path: access token}`` for the names the server gave: where the
    login has changed since, nothing is named and ``logins`` gets None. None
    when there was nothing to do, else what `env_keys_survive` says."""
    found = wired_env_keys(switcher)
    ports: dict = {}
    if dead_only:
        ports = {path: _port(path) for path in found}
        dead = _dead_ports({p for p in ports.values() if p}, connect_timeout)
        found = {path: w for path, w in found.items() if ports[path] in dead}
        if not found:
            return None
    if names is None and (pinned := _raw_pin_record(switcher)):
        names = _names(switcher, pinned)
    if not found and names is None:
        return None
    if logins is None:
        logins = _login_names(switcher) if names else {}
    deadline = None if lock_timeout is None else time.monotonic() + lock_timeout
    for path in found if dead_only else _configs():
        try:
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            with proper_lockfile(path.parent / (path.name + ".lock"), timeout=wait):
                raw = _read(path)
                # Re-wired since it was probed: left to the next run.
                if raw is None or (dead_only and _port(path) != ports[path]):
                    continue
                wiring = _wiring(switcher, path, raw)
                new = dict(raw)
                login = logins.get(path)
                if asked and path in asked and (
                        _own_token(switcher, path) != asked[path]):
                    login = logins[path] = None
                # A name that is already the login's account keeps its fields.
                if login is not None and names(current := new.get("oauthAccount")) and (
                        not _same_account(current, login)):
                    if login:
                        new["oauthAccount"] = login
                    else:
                        del new["oauthAccount"]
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
                receipt = _receipt(switcher, path)
                # One over a config without a wiring is left of a write cut
                # short, and is emptied like a used one.
                if wiring or (_read(receipt) or {}).get(_WIRE_MARK):
                    # Emptied, not deleted: the package reads a missing
                    # receipt as "look in the config".
                    receipt.parent.mkdir(parents=True, exist_ok=True)
                    switcher._write_json(receipt, {_WIRE_MARK: []})
        except Exception as e:  # noqa: BLE001 - never skip the other config
            _logger.warning("%s could not be unwired: %s", path, e)
    return env_keys_survive(found)


def undo_before_launch(switcher) -> None:
    """Undo a dead wiring on a launch's budget. A launch never fails on it."""
    with contextlib.suppress(Exception):
        undo_wiring(switcher, dead_only=True, connect_timeout=0.2,
                    lock_timeout=0.5)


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


def _still_named(names, logins: dict) -> list:
    """The configs that name the pin while their login is not shown to be that
    account. One that cannot be read counts."""
    return [
        path for path, login in logins.items()
        if (raw := _read(path)) is None
        or (names(current := raw.get("oauthAccount"))
            and not _same_account(current, login))]


def clear_pin(
    switcher, everywhere: bool = False, *, purging: bool = False,
) -> tuple[bool, str]:
    """Remove the pin and its wiring. ``(ok, message)``.

    It always takes effect. A config under the pin's name takes its own login's
    only on proof: what the login says, else the server. Without a record the
    accounts once pinned here say which names are a pin's, so a second clear can
    correct one the first left. ``ok`` is False while a config may still lead to
    the pin. ``purging``: the backup directory goes next, so no second clear
    follows."""
    record = _raw_pin_record if everywhere else _pinned_email_now
    pinned = record(switcher)
    names = _names(switcher, pinned) if pinned else _once_pinned(switcher)
    # A record can come from elsewhere than `cswap pin` here, and its account's
    # ids stay on logins after it: list it while the record still says which.
    # A config's name can have what the roster's row lacks, an account id or an
    # organization, and the undo may correct it: list what the configs say now,
    # for the add guard and a second clear.
    named = [current for path in _configs()
             if names(current := (_read(path) or {}).get("oauthAccount"))]
    if (pinned or named) and not purging:
        _list_at_clear(switcher, lambda: [_row_name(
            switcher, pinned and switcher._find_account_slot(
                switcher._get_sequence_data() or {}, *pinned)), *named])
    before = wired_env_keys(switcher)
    logins = _login_names(switcher)
    asked = {}
    for path, login in logins.items():
        if (login is None and (raw := _read(path))
                and names(raw.get("oauthAccount"))
                and (token := _own_token(switcher, path))
                and (name := _server_name(switcher, token))):
            logins[path], asked[path] = name, token
    undo_wiring(switcher, names=names, logins=logins, asked=asked)
    held = [path for path in _configs()
            if (_read(_receipt(switcher, path)) or {}).get(_WIRE_MARK)]
    # For what else the package keeps. Not over what the undo left: its own
    # goes by the receipt, and can take a proxy set since.
    if not env_keys_survive(before) and not held:
        pin_package.ask("clear_pin", switcher, everywhere)
    try:
        _drop_record(switcher, everywhere)
        if everywhere:
            (switcher.backup_dir / PIN_CLEARED_FILENAME).unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 - the record is read again below
        _logger.warning("The pin record could not be removed: %s", e)
    by_hand = left_wiring(before)
    # One that cannot be read may hold the wiring and the name.
    for path in _configs() if pinned else held:
        if _read(path) is None:
            by_hand.setdefault(path, [])
    if purging:
        # No second clear can follow. Purge prints the env keys itself.
        left = []
        if by_hand:
            left.append("Could not remove the pin's wiring")
        if files := _still_named(names, logins):
            left.append(
                f"The pinned account is still named in "
                f"{' and '.join(map(str, files))}; signing in again in Claude "
                "Code (`/login`) corrects it")
        return not left, ". ".join(left) or "Unpinned the cloud account"
    todo, again = [], []
    for path, keys in by_hand.items():
        raw = _read(path)
        said = f"{path} still leads to the pin (wiring: {', '.join(keys)})"
        if raw is None:
            said = f"{path} cannot be read: repair it, then"
        elif not _wiring(switcher, path, raw):
            todo.append(f"{said} and nothing says how to undo it: delete those "
                        "entries from its \"env\" block")
            continue
        else:
            said += ":"
        again.append(path)
        todo.append(f"{said} run `cswap pin --clear` again")
    # Whatever else failed, a config that still leads to the pin is named.
    if record(switcher):
        return False, "; ".join([
            "Could not remove the pin record; run `cswap pin --clear` again", *todo])
    if failed := _forget_name(switcher):
        return False, "; ".join([failed[1], *todo])
    if files := [path for path in _still_named(names, logins)
                 if path not in again and _read(path) is not None]:
        # A login that says whose a config is says it to a second clear too.
        ways = ("a switch, `/login` in Claude Code, or another `cswap pin --clear`,"
                if all(map(logins.get, files))
                else "a switch, or `/login` in Claude Code,")
        todo.append(
            f"{' and '.join(map(str, files))} still names the pinned account as "
            f"logged in: it stays until {ways} corrects it")
    if by_hand:
        said = "Removed the pin record" if pinned else "No cloud account pinned"
    else:
        said = ("Unpinned the cloud account" if pinned or before
                else "No cloud account pinned")
    return not by_hand, f"{said}, but {'; '.join(todo)}" if todo else said


def _forget_name(switcher) -> tuple[bool, str] | None:
    """Remove the package's memo of the pinned name: a switch writes that name
    into the config for as long as the file is there, whatever the record says.
    The clear's answer when it cannot be removed, else None."""
    memo = switcher.backup_dir / "pin-proxy" / "pin-identity.json"
    try:
        memo.unlink(missing_ok=True)
    except OSError as e:
        _logger.warning("%s could not be removed: %s", memo, e)
        return False, (
            f"Could not remove {memo}, which brings the pinned name back at "
            "the next switch. Delete it")
    return None


def _ever_pinned(switcher) -> list:
    """The roster's list, empty when unreadable or not what is written here."""
    try:
        rows = switcher._get_sequence_data()[_EVER_PINNED]
        return [(uuid, org) for uuid, org in rows
                if isinstance(uuid, str) and isinstance(org, str)]
    except Exception:  # noqa: BLE001
        return []


def _row_name(switcher, num: str | None) -> dict:
    """Slot ``num``'s row, under the keys of an ``oauthAccount``."""
    row = (switcher._get_sequence_data() or {}).get("accounts", {}).get(num, {})
    return {"accountUuid": row.get("uuid"), "emailAddress": row.get("email"),
            "organizationUuid": row.get("organizationUuid")}


def _list_as_pinned(switcher, *accounts: dict) -> None:
    """Put each ``oauthAccount`` on the roster's list of accounts pinned here,
    under the roster lock the caller holds."""
    listed = _ever_pinned(switcher)
    entries = dict.fromkeys(
        keys[0] for account in accounts if (keys := _name_keys(account)))
    new = [entry for entry in entries if entry not in listed]
    # Into a roster that is there only: the list alone is not one.
    if new and (data := switcher._get_sequence_data()):
        switcher._write_json(switcher.sequence_file, data | {
            _EVER_PINNED: [*listed, *new], "lastUpdated": get_timestamp()})


def _list_at_clear(switcher, accounts) -> None:
    """`_list_as_pinned` of what ``accounts()`` reads under the roster lock. A
    clear goes on without it."""
    try:
        with FileLock(switcher.lock_file):
            _list_as_pinned(switcher, *accounts())
    except Exception as e:  # noqa: BLE001 - the clear goes on
        _logger.warning("The pinned account was not listed: %s", e)


def _slot_in_use(switcher, sessions, once) -> str | None:
    """The slot of the login the default profile holds, None when nothing says.

    Proof names it (the login's ids, a stored backup, its stamp), else the
    config's name from a clean read, unless the login's ids or an earlier pin
    (``once``, `_once_pinned`) speak against that name. No request: the caller
    holds the roster lock.
    """
    data = switcher._get_sequence_data() or {}
    preset = os.environ.pop("CLAUDE_CONFIG_DIR", None)
    try:
        # ("", "") names no slot, so only the ids and the backups answer.
        slot, active = switcher._active_slot(data, ("", ""), cached=False)
        if sessions._default_login_signed_out(active):
            return None
    finally:
        if preset is not None:
            os.environ["CLAUDE_CONFIG_DIR"] = preset
    trusted = active and not (active.keychain_unavailable or active.degraded)
    login = (active.value if trusted else None) or ""
    if slot := slot or _stamp_slot(switcher, data, login):
        return slot
    named = switcher._account_behind(
        sessions._default_login_identity(), lambda: login)
    slot = switcher._find_account_slot(data, *named) if named and login else None
    if slot is None:
        return None
    row, ids = data["accounts"][slot], oauth.login_account_ids(login)
    if ids and switcher._login_ids_fit_slot(row, *ids) is False or once(
            _row_name(switcher, slot)):
        return None
    return slot


def settle_active_slot(switcher, account: str) -> None:
    """Before the package pins ``account``: list it as pinned here. Then, over
    no standing pin, record as active the slot whose login the default profile
    holds, where something says which: once the pin's name is in the config,
    the record stands in for it. It refuses no pin.
    """
    from claude_swap.session import SessionManager  # which imports this module

    with FileLock(switcher.lock_file):
        once = _once_pinned(switcher)  # before this pin's own listing
        # An account that cannot be resolved is the package's to refuse.
        num = None
        with contextlib.suppress(Exception):
            num = switcher.resolve_account(account)[0]
        # Listed before the login is judged, which can carry this account's ids.
        _list_as_pinned(switcher, _row_name(switcher, num))
        # Over a standing pin the config's name is not the login's.
        if pinned_identity(switcher) is None:
            slot = _slot_in_use(switcher, SessionManager(switcher), once)
            data = switcher._get_sequence_data()
            if slot and data.get("activeAccountNumber") != int(slot):
                switcher._write_json(switcher.sequence_file, data | {
                    "activeAccountNumber": int(slot),
                    "lastUpdated": get_timestamp()})


@contextlib.contextmanager
def names_kept(switcher, account: str):
    """Around the package's pin of ``account``. It names the account in the
    config before it starts its proxy, and a first pin that fails drops the
    record with that name left there. While no pin stands, keep what the configs
    name, and put it back if none stands afterwards. A switch can bring in
    another login meanwhile, and a clear can leave an old pin's name, so a login
    that says whose it is comes before the name kept."""
    kept = None
    if pinned_identity(switcher) is None:
        # An account that cannot be resolved is not pinned: the command says so.
        with contextlib.suppress(Exception):
            asked = switcher.resolve_account(account)[1:]
            # {} for a config without a name, None for one that cannot be read.
            kept = {path: None if (raw := _read(path)) is None
                    else raw.get("oauthAccount") or {} for path in _configs()}
    try:
        yield
    finally:
        if kept and pinned_identity(switcher) is None:
            try:
                logins = _login_names(switcher)
                owed = {path: logins.get(path) or name
                        for path, name in kept.items()}
                names = _names(switcher, asked)
                undo_wiring(switcher, names=names, logins=owed)
                if files := _still_named(names, owed):
                    # `switch` without --force leaves the name where the slot
                    # is the current one, and refuses on a signed-out machine.
                    warning(
                        f"{' and '.join(map(str, files))} may still name the "
                        "account that was not pinned. Sign in again in Claude "
                        "Code (`/login`), or run `cswap switch <num> --force`, "
                        "which replaces the current login with that account's "
                        "stored one (which may be older than the one in use), "
                        "before another `cswap pin`",
                        file=sys.stderr)
            except Exception as e:  # noqa: BLE001 - the command's own end stands
                _logger.warning("The config's name was not put back: %s", e)
            if failed := _forget_name(switcher):
                warning(failed[1], file=sys.stderr)


def run(
    switcher, account: str | None, *, clear: bool = False,
    heal_only: bool = False, get_certdir: bool = False, ensure: bool = False,
    state: bool = False, everywhere: bool = False,
) -> int:
    """The verbs of ``cswap pin`` that must work when the package cannot, called
    by its ``command`` and by the CLI without it. Pinning is the package's, so
    ``account`` is unused."""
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
            left = _port_keys() or pinned_identity(switcher)
            # A package that is there and said nothing has judged nothing.
            word = "UNKNOWN" if pin_package.installed() else "NOT-OK"
            answer = (word, "a pin is left that cannot be checked") if left \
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
    """``credentials`` without the account ids, when they are the pinned
    account's or those of an account pinned here before.

    Another account's ids stay, and so do such an account's ids from its
    other organization. Returns the input on any failure.
    """
    try:
        ids = oauth.login_account_ids(credentials)
        if ids is None:
            return credentials
        theirs = _ever_pinned(switcher)
        if pinned := pinned_identity(switcher):
            data = switcher._get_sequence_data() or {}
            slot = switcher._find_account_slot(data, *pinned)
            uuid = data.get("accounts", {}).get(slot, {}).get("uuid")
            if not uuid:
                # The roster cannot say. The config still can, while it names
                # the pinned account.
                named = switcher._get_current_identity_triple()
                if named and named[:2] == pinned:
                    uuid = named[2]
            theirs.append((uuid, pinned[1]))
        if not any(ids[0] == uuid and not (ids[1] and org and ids[1] != org)
                   for uuid, org in theirs):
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
