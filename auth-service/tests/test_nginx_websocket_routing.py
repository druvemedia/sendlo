"""WebSocket routing through the repository's own `infra/nginx` configuration (R2).

Runs the exact config in a real Nginx (`nginx:1.27-alpine`, as in docker-compose) on a disposable network of its
own. notification-service and whatsapp-service are each played by a small stand-in (stdlib Python): it answers a
WebSocket handshake with 101 and then echoes bytes, answers anything else with 200, and reports in response
headers what it received (service, request target, HTTP version, Upgrade, Connection, Host). Every other
service is the plain echo of test_nginx_log_privacy.py. Skipped where Docker or the images aren't available,
a failure instead with NGINX_TESTS_REQUIRED=1 (the `nginx-config` CI job).

Checked: `nginx -t` on the files in this repository; an upgrade on each stream location reaches its own service
with the path and ticket intact and the upgrade headers forwarded, and the tunnel carries bytes both ways; an
idle stream outlives the global 30 s `proxy_read_timeout` that still closes an upgraded connection elsewhere;
a refused handshake (the service switched off) and a dead service; the ticket in no access or error log line;
REST notification and WhatsApp requests routed as before.
"""

import base64
import hashlib
import os
import socket
import subprocess
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest

from tests.test_nginx_log_privacy import (  # noqa: F401 - `log` is a fixture, used through `nginx` below
    IMAGE,
    INFRA,
    LINE,
    SECRET,
    SERVICES,
    UPSTREAM,
    assert_clean,
    docker,
    log,
    require_images,
)

PYTHON_IMAGE = "python:3.13-slim"  # the services' own base image
STREAMS = {
    "notification": "/api/v1/notifications/realtime/stream",
    "whatsapp": "/api/v1/whatsapp/realtime/stream",
}
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

STAND_IN = r'''
import asyncio, base64, hashlib, os

SERVICE = os.environ["SERVICE"]
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


async def handle(reader, writer):
    try:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        method, target, version = head[0].split(" ")
        headers = {}
        for line in head[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        seen = (f"x-service: {SERVICE}\r\nx-seen-method: {method}\r\nx-seen-target: {target}\r\n"
                f"x-seen-version: {version}\r\nx-seen-upgrade: {headers.get('upgrade', '-')}\r\n"
                f"x-seen-connection: {headers.get('connection', '-')}\r\nx-seen-host: {headers.get('host', '-')}\r\n")
        test = headers.get("x-test", "")
        if test == "die":
            return
        if test == "refuse":  # a handshake the service refuses before accepting (switched off): plain 403
            writer.write(f"HTTP/1.1 403 Forbidden\r\n{seen}content-length: 0\r\nconnection: close\r\n\r\n".encode())
        elif headers.get("upgrade", "").lower() == "websocket":
            accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + GUID).encode()).digest()).decode()
            writer.write(f"HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: Upgrade\r\n"
                         f"sec-websocket-accept: {accept}\r\n{seen}\r\n".encode())
            await writer.drain()
            while data := await reader.read(65536):  # after the handshake Nginx only relays bytes
                writer.write(data)
                await writer.drain()
        else:
            body = target.encode()
            writer.write(f"HTTP/1.1 200 OK\r\n{seen}content-type: text/plain\r\ncontent-length: {len(body)}\r\n"
                         f"connection: close\r\n\r\n".encode() + body)
        await writer.drain()
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, KeyError, ValueError):
        pass
    finally:
        writer.close()


async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 8000)
    async with server:
        await server.serve_forever()


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def nginx(tmp_path_factory):
    require_images(IMAGE, PYTHON_IMAGE)
    name = f"sendlo-nginx-ws-test-{uuid.uuid4().hex[:8]}"
    folder = tmp_path_factory.mktemp("upstreams")
    (folder / "echo.conf").write_text(UPSTREAM)
    (folder / "stand_in.py").write_text(STAND_IN)
    containers = [name, f"{name}-up", *(f"{name}-{service}" for service in STREAMS)]
    try:
        docker("network", "create", name)
        others = [arg for service in SERVICES if service not in STREAMS for arg in ("--network-alias", f"{service}-service")]
        docker("run", "-d", "--rm", "--name", f"{name}-up", "--network", name, *others,
               "-v", f"{folder / 'echo.conf'}:/etc/nginx/conf.d/default.conf:ro", IMAGE)
        for service in STREAMS:
            docker("run", "-d", "--rm", "--name", f"{name}-{service}", "--network", name,
                   "--network-alias", f"{service}-service", "-e", f"SERVICE={service}",
                   "-v", f"{folder / 'stand_in.py'}:/srv/stand_in.py:ro", PYTHON_IMAGE, "python", "-I", "-u",
                   "/srv/stand_in.py")
        docker("run", "-d", "--rm", "--name", name, "--network", name, "-p", "127.0.0.1::80",
               "-v", f"{INFRA / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
               "-v", f"{INFRA / 'conf.d'}:/etc/nginx/conf.d:ro", IMAGE)
        port = int(docker("port", name, "80").split()[0].rsplit(":", 1)[1])
        url = f"http://127.0.0.1:{port}"
        ready = {"/auth/health": None, "/api/v1/notifications/unread-count": "notification",
                 "/api/v1/whatsapp/accounts": "whatsapp"}
        deadline = time.monotonic() + 60
        while ready:
            for path, service in list(ready.items()):
                try:
                    response = httpx.get(url + path, timeout=2)
                    if response.status_code == 200 and response.headers.get("x-service") == service:
                        del ready[path]
                except httpx.HTTPError:
                    pass
            assert time.monotonic() < deadline, docker("logs", name)
            time.sleep(0.2)
        yield SimpleNamespace(name=name, url=url, port=port)
    finally:
        for container in containers:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", name], capture_output=True, timeout=60)


def upgrade(port: int, target: str, *, host: str = "api.sendlo.app", test: str | None = None) -> SimpleNamespace:
    """Sends a WebSocket handshake; returns the response status and headers, and the open socket."""
    key = base64.b64encode(os.urandom(16)).decode()
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    extra = f"x-test: {test}\r\n" if test else ""
    sock.sendall(f"GET {target} HTTP/1.1\r\nhost: {host}\r\nupgrade: websocket\r\nconnection: Upgrade\r\n"
                 f"sec-websocket-key: {key}\r\nsec-websocket-version: 13\r\n{extra}\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head and (chunk := sock.recv(4096)):
        head += chunk
    lines = head.partition(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
    headers = dict((name.strip().lower(), value.strip()) for name, value in
                   (line.split(":", 1) for line in lines[1:] if ":" in line))
    status = int(lines[0].split(" ")[1]) if lines[0] else 0
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    return SimpleNamespace(sock=sock, status=status, headers=headers, accept=accept)


def echo(sock: socket.socket, payload: bytes) -> bytes:
    sock.sendall(payload)
    received = b""
    while len(received) < len(payload) and (chunk := sock.recv(65536)):
        received += chunk
    return received


def test_nginx_t_accepts_the_repository_config(nginx):
    checked = docker("exec", nginx.name, "nginx", "-t")
    print(docker("exec", nginx.name, "nginx", "-v"), checked)
    assert "syntax is ok" in checked and "test is successful" in checked and "[emerg]" not in checked
    loaded = docker("exec", nginx.name, "nginx", "-T")
    for path in (INFRA / "nginx.conf", *INFRA.glob("conf.d/*")):
        assert path.read_text(encoding="utf-8").replace("\r\n", "\n") in loaded, path  # these files, unchanged


@pytest.mark.parametrize("service", STREAMS)
def test_an_upgrade_reaches_its_own_service_and_the_ticket_no_log(nginx, log, service):
    target = f"{STREAMS[service]}?ticket={SECRET}"
    ws = upgrade(nginx.port, target)
    try:
        assert ws.status == 101, ws.headers
        assert ws.headers["upgrade"].lower() == "websocket" and ws.headers["connection"].lower() == "upgrade"
        assert ws.headers["sec-websocket-accept"] == ws.accept
        assert ws.headers["x-service"] == service
        assert ws.headers["x-seen-method"] == "GET" and ws.headers["x-seen-version"] == "HTTP/1.1"
        assert ws.headers["x-seen-target"] == target  # path and ticket reach the service unchanged
        assert ws.headers["x-seen-upgrade"] == "websocket" and ws.headers["x-seen-connection"] == "upgrade"
        assert ws.headers["x-seen-host"] == "api.sendlo.app"
        for size in (1, 125, 20_000):
            payload = os.urandom(size)
            assert echo(ws.sock, payload) == payload  # the tunnel carries bytes both ways
    finally:
        ws.sock.close()

    (line,), errors = log()
    entry = LINE.match(line)
    assert entry["uri"] == f"{STREAMS[service]}?<redacted>" and entry["status"] == "101"
    assert_clean([line], errors)


@pytest.mark.parametrize("service", STREAMS)
@pytest.mark.parametrize("outcome, status", [("refuse", 403), ("die", 502)])
def test_a_refused_handshake_or_a_dead_service_logs_no_ticket(nginx, log, service, outcome, status):
    ws = upgrade(nginx.port, f"{STREAMS[service]}?ticket={SECRET}", test=outcome)
    ws.sock.close()
    assert ws.status == status and "upgrade" not in ws.headers
    (line,), errors = log()
    entry = LINE.match(line)
    assert entry["uri"] == f"{STREAMS[service]}?<redacted>" and entry["status"] == str(status)
    assert errors == []  # the failure shows as the 502 above, not as an error line quoting the URL
    assert_clean([line], errors)


@pytest.mark.parametrize("service", STREAMS)
def test_the_streams_are_not_served_on_the_customer_host(nginx, log, service):
    ws = upgrade(nginx.port, f"{STREAMS[service]}?ticket={SECRET}", host="sendlo.one")
    ws.sock.close()
    assert ws.status == 404
    (line,), errors = log()
    assert LINE.match(line)["status"] == "404"
    assert_clean([line], errors)


def test_an_idle_stream_outlives_the_global_read_timeout(nginx, log):
    """30 s without a byte either way: the streams stay open (3600 s), an upgrade elsewhere is closed (30 s)."""
    streams = {service: upgrade(nginx.port, f"{path}?ticket={SECRET}") for service, path in STREAMS.items()}
    control = upgrade(nginx.port, "/api/v1/notifications/idle-control")
    try:
        assert {ws.status for ws in (*streams.values(), control)} == {101}
        time.sleep(35)
        control.sock.settimeout(5)
        try:
            assert control.sock.recv(1) == b""
        except ConnectionResetError:
            pass
        for ws in streams.values():
            assert echo(ws.sock, b"still here") == b"still here"
    finally:
        for ws in (*streams.values(), control):
            ws.sock.close()
    access, errors = log(3)
    assert sorted(LINE.match(line)["uri"] for line in access) == sorted(
        ["/api/v1/notifications/idle-control", *(f"{path}?<redacted>" for path in STREAMS.values())])
    assert_clean(access, errors)


@pytest.mark.parametrize("method, path, service", [
    ("GET", "/api/v1/notifications?limit=10&offset=0&unread_only=true&category=billing", "notification"),
    ("GET", "/api/v1/notifications/unread-count", "notification"),
    ("POST", "/api/v1/notifications/realtime/ticket", "notification"),
    ("POST", "/api/v1/notifications/read-all", "notification"),
    ("POST", "/api/v1/notifications/0b5c1f3e-6a52-4c0e-9a3e-1f2d3c4b5a69/read", "notification"),
    ("PATCH", "/api/v1/notifications/preferences", "notification"),
    ("GET", "/api/v1/notifications/realtime/stream/extra", "notification"),  # not the exact match: the prefix
    ("GET", "/api/v1/whatsapp/accounts", "whatsapp"),
    ("GET", "/api/v1/whatsapp/conversations?limit=20", "whatsapp"),
])
def test_rest_requests_are_routed_as_before(nginx, log, method, path, service):
    response = httpx.request(method, nginx.url + path, headers={"host": "api.sendlo.app"})
    assert response.status_code == 200 and response.text == path
    assert response.headers["x-service"] == service and response.headers["x-seen-method"] == method
    assert response.headers["x-seen-upgrade"] == "-" and response.headers["x-seen-connection"] == "close"
    (line,), errors = log()
    entry = LINE.match(line)
    assert entry["uri"] == path.split("?")[0] + ("?<redacted>" if "?" in path else "") and entry["status"] == "200"
    assert errors == []
