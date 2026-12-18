"""Per-account proxy validation, storage, launch wiring and CONNECT routing."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from claude_swap import oauth
from claude_swap import proxy
from claude_swap import signin
from claude_swap.cli import _proxy_command
from claude_swap.fsutil import atomic_write_text
from claude_swap.session import SessionManager
from claude_swap.switcher import ClaudeAccountSwitcher

from tests.test_account_policy_store import PolicyStoreBase


class _TcpServer:
    def __init__(self):
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(client,), daemon=True).start()

    def close(self):
        self.listener.close()


class _Target(_TcpServer):
    def __init__(self, name: str):
        self.name = name
        super().__init__()

    def handle(self, client: socket.socket):
        try:
            client.settimeout(3)
            request = client.recv(4096)
            if request:
                body = self.name.encode()
                client.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + body
                )
        finally:
            client.close()


class _HttpUpstream(_TcpServer):
    def __init__(self, target: _Target):
        self.target = target
        self.targets = []
        self.authorizations = []
        super().__init__()

    def handle(self, client: socket.socket):
        upstream = None
        try:
            client.settimeout(3)
            request = proxy._read_headers(client)
            lines = request.decode("ascii").split("\r\n")
            self.targets.append(lines[0].split()[1])
            for line in lines:
                if line.lower().startswith("proxy-authorization:"):
                    self.authorizations.append(line.split(" ", 1)[1])
            upstream = socket.create_connection(("127.0.0.1", self.target.port), timeout=3)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            client.settimeout(None)
            upstream.settimeout(None)
            proxy._tunnel(client, upstream)
        except OSError:
            pass
        finally:
            client.close()
            if upstream is not None:
                upstream.close()


class _SocksUpstream(_TcpServer):
    def __init__(self, target: _Target):
        self.target = target
        self.usernames = []
        self.destinations = []
        super().__init__()

    def handle(self, client: socket.socket):
        upstream = None
        try:
            client.settimeout(3)
            greeting = proxy._recv_exact(client, 2)
            methods = proxy._recv_exact(client, greeting[1])
            if 2 in methods:
                client.sendall(b"\x05\x02")
                version = proxy._recv_exact(client, 2)
                username = proxy._recv_exact(client, version[1])
                password_length = proxy._recv_exact(client, 1)[0]
                proxy._recv_exact(client, password_length)
                self.usernames.append(username)
                client.sendall(b"\x01\x00")
            else:
                client.sendall(b"\x05\x00")
            request = proxy._recv_exact(client, 4)
            assert request[:3] == b"\x05\x01\x00" and request[3] == 3
            length = proxy._recv_exact(client, 1)[0]
            hostname = proxy._recv_exact(client, length)
            port = int.from_bytes(proxy._recv_exact(client, 2), "big")
            self.destinations.append((hostname, port))
            upstream = socket.create_connection(("127.0.0.1", self.target.port), timeout=3)
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            client.settimeout(None)
            upstream.settimeout(None)
            proxy._tunnel(client, upstream)
        except OSError:
            pass
        finally:
            client.close()
            if upstream is not None:
                upstream.close()


def _open_tunnel(router_url: str, port: int, hostname: str = "127.0.0.1"):
    parsed = proxy.urllib.parse.urlsplit(router_url)
    client = socket.create_connection((parsed.hostname, parsed.port), timeout=3)
    client.sendall(
        f"CONNECT {hostname}:{port} HTTP/1.1\r\nHost: {hostname}:{port}\r\n\r\n".encode()
    )
    response = proxy._read_headers(client)
    assert b" 200 " in response.split(b"\r\n", 1)[0]
    return client


def _request(client: socket.socket, port: int) -> bytes:
    client.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    response = bytearray()
    while True:
        chunk = client.recv(4096)
        if not chunk:
            return bytes(response)
        response.extend(chunk)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("HTTP://proxy.test:3128/", "http://proxy.test:3128"),
        ("socks5://proxy.test", "socks5://proxy.test"),
        ("socks5h://user:pass@proxy.test:1080", "socks5h://user:pass@proxy.test:1080"),
    ],
)
def test_normalize_proxy_url(value, expected):
    assert proxy.normalize_proxy_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [None, "", "https://proxy.test", "proxy.test:3128", "http:///x", "http://x:bad"],
)
def test_normalize_proxy_url_rejects_bad_values(value):
    with pytest.raises(ValueError):
        proxy.normalize_proxy_url(value)


def test_proxy_validation_and_display_never_reveal_a_password():
    secret = "very-secret"
    with pytest.raises(ValueError) as caught:
        proxy.normalize_proxy_url(f"http://user:{secret}@proxy.test:bad")
    assert secret not in str(caught.value)

    shown = proxy.display_proxy_url(f"http://user:{secret}@proxy.test:3128")
    assert shown == "http://user:***@proxy.test:3128"
    assert secret not in shown


def test_proxy_environment_pins_https_and_removes_anthropic_bypasses():
    env = {
        "HTTPS_PROXY": "http://old:3128",
        "ALL_PROXY": "socks5://old:1080",
        "NO_PROXY": "*,localhost",
        "no_proxy": "api.anthropic.com,127.0.0.1",
    }
    result = proxy.proxy_environment(env, "http://127.0.0.1:9999")
    assert result["HTTPS_PROXY"] == result["https_proxy"] == "http://127.0.0.1:9999"
    assert "ALL_PROXY" not in result
    assert result["NO_PROXY"] == "localhost"
    assert result["no_proxy"] == "127.0.0.1"


class TestProxyStore(PolicyStoreBase):
    def test_set_list_and_unset(self, temp_home, capsys, monkeypatch):
        switcher = self._fleet(temp_home)
        num, email, url = switcher.set_account_proxy(
            "2", "http://user:secret@proxy.test:3128"
        )
        assert (num, email, url) == (
            "2", "account-2@example.test", "http://user:secret@proxy.test:3128"
        )
        assert switcher.has_account_proxies()
        assert switcher.account_proxy_url("1") is None

        monkeypatch.setattr("os.geteuid", lambda: 1000, raising=False)
        _proxy_command([])
        output = capsys.readouterr().out
        assert "http://user:***@proxy.test:3128" in output
        assert "secret" not in output

        switcher.set_account_proxy("2", None)
        assert switcher.account_proxy_url("2") is None
        assert not switcher.has_account_proxies()

    def test_invalid_value_leaves_sequence_byte_identical(self, temp_home):
        switcher = self._fleet(temp_home)
        before = switcher.sequence_file.read_bytes()
        with pytest.raises(ValueError):
            switcher.set_account_proxy("2", "https://proxy.test")
        assert switcher.sequence_file.read_bytes() == before

    def test_setting_survives_relogin_record_rebuild(self, temp_home):
        switcher = self._fleet(temp_home)
        switcher.set_account_proxy("2", "socks5://proxy.test:1080")
        record = self._record(switcher, "2")
        assert switcher._carried_settings(record)["proxy"] == "socks5://proxy.test:1080"


def test_oauth_open_uses_the_context_accounts_opener(
    monkeypatch, real_open_no_redirect
):
    calls = []

    class _Opener:
        def open(self, request, timeout):
            calls.append((request.full_url, timeout))
            return "response"

    monkeypatch.setattr(oauth, "_proxied_no_redirect_opener", lambda url: _Opener())
    with proxy.route_requests("socks5://proxy.test:1080"):
        result = oauth.open_no_redirect(
            urllib.request.Request("https://api.anthropic.com/api/oauth/usage"), 4
        )
    assert result == "response"
    assert calls == [("https://api.anthropic.com/api/oauth/usage", 4)]


def test_usage_fetch_binds_the_account_proxy(monkeypatch, temp_home):
    switcher = PolicyStoreBase()._fleet(temp_home)
    switcher.set_account_proxy("2", "http://proxy.test:3128")
    monkeypatch.setattr(
        switcher,
        "_fetch_account_usage_routed",
        lambda info, rejected_fp=None, last_usage=None: proxy.current_request_proxy(),
    )
    info = (2, "account-2@example.test", "", "", False, "credentials", "")
    assert switcher._fetch_account_usage(info) == "http://proxy.test:3128"


def test_signin_env_uses_a_stored_accounts_proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(proxy, "local_proxy_url", lambda url: "http://127.0.0.1:9999")
    env = signin.sign_in_env(tmp_path, proxy_url="socks5://proxy.test:1080")
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:9999"


def test_session_proxy_env_is_fixed_or_follows_active(monkeypatch, temp_home):
    switcher = PolicyStoreBase()._fleet(temp_home)
    manager = SessionManager(switcher)
    monkeypatch.setattr(
        proxy,
        "start_detached_proxy",
        lambda sequence, account, parent: f"http://127.0.0.1:9{account or '0'}",
    )
    switcher.set_account_proxy("2", "http://proxy.test:3128")

    fixed = manager._managed_proxy_env({}, account_num="2")
    assert fixed["HTTPS_PROXY"] == "http://127.0.0.1:92"
    assert manager._managed_proxy_env({}, account_num="1") == {}
    following = manager._managed_proxy_env({}, follow_active=True)
    assert following["HTTPS_PROXY"] == "http://127.0.0.1:90"


def test_http_upstream_connect_and_authentication():
    target = _Target("through-http")
    upstream = _HttpUpstream(target)
    router = proxy.ProxyServer(
        proxy_url=f"http://user:secret@127.0.0.1:{upstream.port}"
    )
    router.start()
    try:
        client = _open_tunnel(router.url, target.port)
        assert _request(client, target.port).endswith(b"through-http")
        client.close()
        assert upstream.targets == [f"127.0.0.1:{target.port}"]
        encoded = base64.b64encode(b"user:secret").decode()
        assert upstream.authorizations == [f"Basic {encoded}"]
    finally:
        router.stop()
        upstream.close()
        target.close()


def test_socks5_upstream_authentication_and_remote_dns():
    target = _Target("through-socks")
    upstream = _SocksUpstream(target)
    router = proxy.ProxyServer(
        proxy_url=f"socks5://user:secret@127.0.0.1:{upstream.port}"
    )
    router.start()
    try:
        client = _open_tunnel(router.url, target.port, "localhost")
        assert _request(client, target.port).endswith(b"through-socks")
        client.close()
        assert upstream.usernames == [b"user"]
        assert upstream.destinations == [(b"localhost", target.port)]
    finally:
        router.stop()
        upstream.close()
        target.close()


def test_active_account_change_drops_tunnels_and_uses_the_new_proxy(tmp_path):
    target = _Target("target")
    first = _HttpUpstream(target)
    second = _HttpUpstream(target)
    sequence = tmp_path / "sequence.json"
    sequence.write_text(json.dumps({
        "activeAccountNumber": 1,
        "accounts": {
            "1": {"proxy": f"http://127.0.0.1:{first.port}"},
            "2": {"proxy": f"http://127.0.0.1:{second.port}"},
        },
    }))
    router = proxy.ProxyServer(sequence_file=sequence)
    router.start()
    try:
        old_client = _open_tunnel(router.url, target.port)
        data = json.loads(sequence.read_text())
        data["activeAccountNumber"] = 2
        atomic_write_text(sequence, json.dumps(data))

        old_client.settimeout(3)
        try:
            closed = old_client.recv(4096) == b""
        except (ConnectionResetError, BrokenPipeError, OSError):
            closed = True
        assert closed
        new_client = _open_tunnel(router.url, target.port)
        assert _request(new_client, target.port).endswith(b"target")
        new_client.close()
        old_client.close()
        assert second.targets == [f"127.0.0.1:{target.port}"]
    finally:
        router.stop()
        first.close()
        second.close()
        target.close()


def test_detached_router_uses_sequence_and_stops_with_its_owner(tmp_path):
    target = _Target("detached")
    sequence = tmp_path / "sequence.json"
    sequence.write_text(json.dumps({
        "activeAccountNumber": 1,
        "accounts": {"1": {}},
    }))
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    router_url = None
    try:
        router_url = proxy.start_detached_proxy(sequence, None, owner.pid)
        client = _open_tunnel(router_url, target.port)
        assert _request(client, target.port).endswith(b"detached")
        client.close()
    finally:
        owner.terminate()
        owner.wait(timeout=5)
        target.close()
    assert router_url is not None
    parsed = proxy.urllib.parse.urlsplit(router_url)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            probe = socket.create_connection((parsed.hostname, parsed.port), timeout=0.2)
        except OSError:
            break
        probe.close()
        time.sleep(0.05)
    else:
        pytest.fail("detached router outlived its owner")


def test_fixed_session_keeps_its_launch_route_after_slot_edits(tmp_path):
    target = _Target("fixed")
    first = _HttpUpstream(target)
    second = _HttpUpstream(target)
    sequence = tmp_path / "sequence.json"
    sequence.write_text(json.dumps({
        "activeAccountNumber": 1,
        "accounts": {"1": {"proxy": f"http://127.0.0.1:{first.port}"}},
    }))
    router = proxy.ProxyServer(sequence_file=sequence, account="1")
    router.start()
    try:
        sequence.write_text(json.dumps({
            "activeAccountNumber": 1,
            "accounts": {"1": {"proxy": f"http://127.0.0.1:{second.port}"}},
        }))
        time.sleep(2 * proxy._ROUTE_POLL_S)
        client = _open_tunnel(router.url, target.port)
        assert _request(client, target.port).endswith(b"fixed")
        client.close()
        assert first.targets == [f"127.0.0.1:{target.port}"]
        assert second.targets == []
    finally:
        router.stop()
        first.close()
        second.close()
        target.close()
