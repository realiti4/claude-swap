"""Per-account egress proxies and a loopback CONNECT router.

Claude receives the loopback URL in ``HTTPS_PROXY``. A detached router keeps
that URL stable while its upstream follows the active account in sequence.json.
Changing accounts closes established tunnels, forcing new connections onto the
new route. Isolated session profiles instead stay pinned to their own account.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import contextvars
import functools
import json
import os
import select
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.fsutil import atomic_write_text


class ProxyError(ClaudeSwitchError):
    """A proxy setting or local router could not be used."""


_CURRENT_PROXY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "claude_swap_account_proxy", default=None
)
_LOCAL_SERVERS: dict[str, ProxyServer] = {}
_LOCAL_SERVERS_LOCK = threading.Lock()
_HEADER_LIMIT = 64 * 1024
_CONNECT_TIMEOUT_S = 15.0
_ROUTE_POLL_S = 0.25


def normalize_proxy_url(value: object) -> str:
    """Validate and normalize an HTTP or SOCKS5 upstream URL.

    Error messages deliberately exclude the input, which may carry a password.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("proxy must be an http://, socks5://, or socks5h:// URL")
    value = value.strip()
    if any(char.isspace() for char in value):
        raise ValueError("proxy URL must not contain whitespace")
    try:
        parsed = urllib.parse.urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "socks5", "socks5h"):
            raise ValueError("proxy scheme must be http, socks5, or socks5h")
        if parsed.hostname is None:
            raise ValueError("proxy URL must include a host")
        port = parsed.port
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("proxy URL must not include a path, query, or fragment")
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("proxy port must be between 1 and 65535")
        if scheme in ("socks5", "socks5h"):
            for credential in (parsed.username, parsed.password):
                if credential is not None and len(
                    urllib.parse.unquote(credential).encode("utf-8")
                ) > 255:
                    raise ValueError("SOCKS5 credentials must be at most 255 bytes")
    except ValueError as e:
        if str(e).startswith(("proxy", "SOCKS5")):
            raise
        raise ValueError("proxy URL has an invalid host or port") from None
    return urllib.parse.urlunsplit((scheme, parsed.netloc, "", "", ""))


def display_proxy_url(proxy_url: str) -> str:
    """Return a proxy URL safe to print, with any password replaced."""
    parsed = urllib.parse.urlsplit(proxy_url)
    if parsed.password is None:
        return proxy_url
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    userinfo = urllib.parse.quote(parsed.username or "", safe="")
    return urllib.parse.urlunsplit(
        (parsed.scheme, f"{userinfo}:***@{host}", "", "", "")
    )


@contextlib.contextmanager
def route_requests(proxy_url: str | None):
    """Route oauth.py's urllib requests through one account's upstream."""
    token = _CURRENT_PROXY.set(proxy_url or None)
    try:
        yield
    finally:
        _CURRENT_PROXY.reset(token)


def current_request_proxy() -> str | None:
    return _CURRENT_PROXY.get()


def account_request_proxy(func):
    """Bind a switcher method's account number to its configured upstream."""

    @functools.wraps(func)
    def routed(self, account_num, *args, **kwargs):
        with route_requests(self.account_proxy_url(str(account_num))):
            return func(self, account_num, *args, **kwargs)

    return routed


def local_proxy_url(proxy_url: str) -> str:
    """A process-lifetime loopback router for urllib and sign-in children."""
    normalized = normalize_proxy_url(proxy_url)
    with _LOCAL_SERVERS_LOCK:
        server = _LOCAL_SERVERS.get(normalized)
        if server is None:
            server = ProxyServer(proxy_url=normalized)
            server.start()
            _LOCAL_SERVERS[normalized] = server
        return server.url


def proxy_environment(env: dict[str, str], local_url: str) -> dict[str, str]:
    """Select the loopback router without letting a broader proxy override it."""
    env["HTTPS_PROXY"] = local_url
    env["https_proxy"] = local_url
    env.pop("ALL_PROXY", None)
    env.pop("all_proxy", None)
    for name in ("NO_PROXY", "no_proxy"):
        if name not in env:
            continue
        kept = []
        for entry in env[name].split(","):
            entry = entry.strip()
            normalized = entry.lstrip(".").lower()
            if entry == "*" or normalized in (
                "anthropic.com",
                "api.anthropic.com",
                "claude.ai",
            ):
                continue
            if entry:
                kept.append(entry)
        env[name] = ",".join(kept)
    return env


@dataclass(frozen=True)
class _Route:
    account: str
    proxy_url: str | None


class _RouteSource:
    def __init__(
        self,
        sequence_file: Path | None = None,
        account: str | None = None,
        proxy_url: str | None = None,
    ):
        self.sequence_file = sequence_file
        self.account = account
        self.proxy_url = proxy_url

    @property
    def follows_file(self) -> bool:
        return self.sequence_file is not None

    def read(self) -> _Route:
        if self.sequence_file is None:
            return _Route("fixed", self.proxy_url)
        data = json.loads(self.sequence_file.read_text(encoding="utf-8"))
        account = self.account
        if account is None:
            active = data.get("activeAccountNumber")
            account = str(active) if active is not None else ""
        record = data.get("accounts", {}).get(account, {})
        raw = record.get("proxy") if isinstance(record, dict) else None
        proxy_url = normalize_proxy_url(raw) if raw else None
        return _Route(account, proxy_url)


class ProxyServer:
    """A loopback-only HTTP CONNECT server with a replaceable upstream."""

    def __init__(
        self,
        sequence_file: Path | None = None,
        account: str | None = None,
        proxy_url: str | None = None,
        parent_pid: int | None = None,
    ):
        self.source = _RouteSource(sequence_file, account, proxy_url)
        self.parent_pid = parent_pid
        self._route = self.source.read()
        if sequence_file is not None and account is not None:
            # An isolated profile belongs to the account it launched with.
            # Later slot moves or proxy edits apply to its next launch, not to
            # live connections that still hold that account's credential.
            self.source = _RouteSource(proxy_url=self._route.proxy_url)
        self._route_lock = threading.Lock()
        self._connections: set[tuple[socket.socket, socket.socket]] = set()
        self._connections_lock = threading.Lock()
        self._server = _ConnectServer(("127.0.0.1", 0), _ConnectHandler, self)
        self._serve_thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stopped = threading.Event()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> None:
        self._serve_thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="cswap-proxy-listen",
            daemon=True,
        )
        self._serve_thread.start()
        if self.source.follows_file or self.parent_pid is not None:
            self._monitor_thread = threading.Thread(
                target=self._monitor,
                name="cswap-proxy-route",
                daemon=True,
            )
            self._monitor_thread.start()

    def route(self) -> _Route:
        with self._route_lock:
            return self._route

    def register(
        self, route: _Route, client: socket.socket, upstream: socket.socket
    ) -> bool:
        pair = (client, upstream)
        with self._connections_lock:
            if self._stopped.is_set() or route != self.route():
                _close_socket(client)
                _close_socket(upstream)
                return False
            self._connections.add(pair)
            return True

    def unregister(self, pair: tuple[socket.socket, socket.socket]) -> None:
        with self._connections_lock:
            self._connections.discard(pair)

    def _drop_connections(self) -> None:
        with self._connections_lock:
            pairs = list(self._connections)
            self._connections.clear()
        for client, upstream in pairs:
            _close_socket(client)
            _close_socket(upstream)

    def _monitor(self) -> None:
        while not self._stopped.wait(_ROUTE_POLL_S):
            if self.parent_pid is not None and not _pid_alive(self.parent_pid):
                self.stop()
                return
            if not self.source.follows_file:
                continue
            try:
                route = self.source.read()
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
            if route == self.route():
                continue
            with self._route_lock:
                self._route = route
            self._drop_connections()

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        self._drop_connections()
        self._server.shutdown()
        self._server.server_close()
        if self._serve_thread is not None and self._serve_thread is not threading.current_thread():
            self._serve_thread.join(timeout=2)


class _ConnectServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False

    def __init__(self, address, handler, owner: ProxyServer):
        self.owner = owner
        super().__init__(address, handler)


class _ConnectHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client: socket.socket = self.request
        upstream: socket.socket | None = None
        pair: tuple[socket.socket, socket.socket] | None = None
        established = False
        try:
            client.settimeout(_CONNECT_TIMEOUT_S)
            request = _read_headers(client)
            host, port = _connect_target(request)
            route = self.server.owner.route()
            upstream = _open_upstream(route.proxy_url, host, port)
            pair = (client, upstream)
            if not self.server.owner.register(route, client, upstream):
                raise ProxyError("account route changed while connecting")
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            established = True
            client.settimeout(None)
            upstream.settimeout(None)
            _tunnel(client, upstream)
        except (OSError, ValueError, ProxyError):
            if not established:
                with contextlib.suppress(OSError):
                    client.sendall(
                        b"HTTP/1.1 502 Bad Gateway\r\n"
                        b"Connection: close\r\nContent-Length: 0\r\n\r\n"
                    )
        finally:
            if pair is not None:
                self.server.owner.unregister(pair)
            _close_socket(client)
            if upstream is not None:
                _close_socket(upstream)


def _read_headers(sock: socket.socket) -> bytes:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise ValueError("connection closed during headers")
        data.extend(chunk)
        if len(data) > _HEADER_LIMIT:
            raise ValueError("headers too large")
    return bytes(data)


def _connect_target(request: bytes) -> tuple[str, int]:
    first_line = request.split(b"\r\n", 1)[0].decode("ascii")
    parts = first_line.split()
    if len(parts) != 3 or parts[0].upper() != "CONNECT":
        raise ValueError("only CONNECT is supported")
    parsed = urllib.parse.urlsplit(f"//{parts[1]}")
    if parsed.hostname is None or parsed.port is None:
        raise ValueError("CONNECT requires host:port")
    return parsed.hostname, parsed.port


def _open_upstream(proxy_url: str | None, host: str, port: int) -> socket.socket:
    if proxy_url is None:
        return socket.create_connection((host, port), timeout=_CONNECT_TIMEOUT_S)
    parsed = urllib.parse.urlsplit(proxy_url)
    proxy_port = parsed.port or (80 if parsed.scheme == "http" else 1080)
    upstream = socket.create_connection(
        (parsed.hostname, proxy_port), timeout=_CONNECT_TIMEOUT_S
    )
    try:
        if parsed.scheme == "http":
            _http_connect(upstream, parsed, host, port)
        else:
            _socks5_connect(upstream, parsed, host, port)
        return upstream
    except Exception:
        _close_socket(upstream)
        raise


def _http_connect(
    upstream: socket.socket,
    parsed: urllib.parse.SplitResult,
    host: str,
    port: int,
) -> None:
    authority = _authority(host, port)
    headers = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
    if parsed.username is not None:
        username = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        credentials = base64.b64encode(
            f"{username}:{password}".encode("utf-8")
        ).decode("ascii")
        headers.append(f"Proxy-Authorization: Basic {credentials}")
    upstream.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
    response = _read_headers(upstream)
    try:
        status = int(response.split(b"\r\n", 1)[0].split()[1])
    except (IndexError, ValueError):
        raise ProxyError("upstream proxy returned an invalid CONNECT response") from None
    if status != 200:
        raise ProxyError("upstream proxy refused the CONNECT request")


def _socks5_connect(
    upstream: socket.socket,
    parsed: urllib.parse.SplitResult,
    host: str,
    port: int,
) -> None:
    authenticated = parsed.username is not None
    methods = b"\x00\x02" if authenticated else b"\x00"
    upstream.sendall(b"\x05" + bytes([len(methods)]) + methods)
    response = _recv_exact(upstream, 2)
    if response[0] != 5 or response[1] == 255:
        raise ProxyError("SOCKS5 proxy refused authentication methods")
    if response[1] == 2:
        if not authenticated:
            raise ProxyError("SOCKS5 proxy requires authentication")
        username = urllib.parse.unquote(parsed.username or "").encode("utf-8")
        password = urllib.parse.unquote(parsed.password or "").encode("utf-8")
        upstream.sendall(
            b"\x01"
            + bytes([len(username)])
            + username
            + bytes([len(password)])
            + password
        )
        if _recv_exact(upstream, 2)[1] != 0:
            raise ProxyError("SOCKS5 proxy rejected its credentials")
    elif response[1] != 0:
        raise ProxyError("SOCKS5 proxy selected an unsupported authentication method")

    host_bytes = host.encode("idna")
    if len(host_bytes) > 255:
        raise ProxyError("destination hostname is too long")
    upstream.sendall(
        b"\x05\x01\x00\x03"
        + bytes([len(host_bytes)])
        + host_bytes
        + port.to_bytes(2, "big")
    )
    reply = _recv_exact(upstream, 4)
    if reply[0] != 5 or reply[1] != 0:
        raise ProxyError("SOCKS5 proxy refused the connection")
    if reply[3] == 1:
        _recv_exact(upstream, 4)
    elif reply[3] == 3:
        _recv_exact(upstream, _recv_exact(upstream, 1)[0])
    elif reply[3] == 4:
        _recv_exact(upstream, 16)
    else:
        raise ProxyError("SOCKS5 proxy returned an invalid address")
    _recv_exact(upstream, 2)


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise ProxyError("upstream proxy closed the connection")
        data.extend(chunk)
    return bytes(data)


def _authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _tunnel(client: socket.socket, upstream: socket.socket) -> None:
    sockets = [client, upstream]
    while True:
        readable, _, _ = select.select(sockets, [], [], 1.0)
        for source in readable:
            data = source.recv(64 * 1024)
            if not data:
                return
            (upstream if source is client else client).sendall(data)


def _close_socket(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def start_detached_proxy(
    sequence_file: Path,
    account: str | None,
    parent_pid: int,
) -> str:
    """Start a router that follows one slot, or the active slot when omitted."""
    sequence_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ready = sequence_file.parent / f".proxy-ready-{uuid.uuid4().hex}.json"
    command = [
        sys.executable,
        "-m",
        "claude_swap.proxy",
        "--serve",
        "--sequence",
        str(sequence_file),
        "--ready",
        str(ready),
        "--parent-pid",
        str(parent_pid),
    ]
    if account is not None:
        command += ["--account", str(account)]
    options = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        options["creationflags"] = 0x00000008 | 0x00000200
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(command, **options)
    except OSError as e:
        raise ProxyError(f"could not start the local account proxy: {e}") from e
    deadline = time.monotonic() + 10
    try:
        while time.monotonic() < deadline:
            if ready.exists():
                try:
                    result = json.loads(ready.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    result = None
                if isinstance(result, dict) and result.get("url"):
                    return str(result["url"])
                if isinstance(result, dict) and result.get("error"):
                    raise ProxyError("could not start the local account proxy")
            if process.poll() is not None:
                raise ProxyError("the local account proxy exited during startup")
            time.sleep(0.025)
        process.terminate()
        raise ProxyError("timed out starting the local account proxy")
    finally:
        ready.unlink(missing_ok=True)


def _serve(arguments: argparse.Namespace) -> None:
    ready = Path(arguments.ready)
    server: ProxyServer | None = None
    try:
        server = ProxyServer(
            sequence_file=Path(arguments.sequence),
            account=arguments.account,
            parent_pid=arguments.parent_pid,
        )
        server.start()
        atomic_write_text(ready, json.dumps({"url": server.url}))
        while not server._stopped.wait(0.5):
            pass
    except Exception:
        if server is not None:
            server.stop()
        with contextlib.suppress(OSError):
            atomic_write_text(ready, json.dumps({"error": "startup failed"}))


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--sequence", required=True)
    parser.add_argument("--account")
    parser.add_argument("--ready", required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    arguments = parser.parse_args()
    if arguments.serve:
        _serve(arguments)


if __name__ == "__main__":
    main()
