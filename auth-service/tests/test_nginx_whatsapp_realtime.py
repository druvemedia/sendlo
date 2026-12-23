"""The WhatsApp realtime namespace through the repository's own `infra/nginx` configuration.

Runs the exact config in a real Nginx (`nginx:1.27-alpine`, as in docker-compose) on a disposable network of its
own. whatsapp-service is played by a small stand-in (stdlib Python): it answers a valid WebSocket handshake with
101 and then echoes bytes, an invalid one with 400, anything else with 200 (or the status the test asks for), and
reports in response headers what it received. Every other service is the plain echo of
test_nginx_log_privacy.py. Skipped where Docker or the images aren't available, a failure instead with
NGINX_TESTS_REQUIRED=1 (the `nginx-whatsapp-realtime` CI job).

Checked, for the exact stream URL and mistyped ones (trailing slash, extra segments, other case, %-encoded,
`//` and dot segments): accepted, refused, failed and invalid upgrades and an unavailable service; the ticket
reaches the service but no access or error log line. The exact location still wins (its 3600 s read timeout);
ordinary WhatsApp REST failures are still explained in the error log; notification routing is unchanged.
"""

import base64
import hashlib
import os
import re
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
)

PYTHON_IMAGE = "python:3.13-slim"  # the services' own base image
STREAM = "/api/v1/whatsapp/realtime/stream"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

STAND_IN = r'''
import asyncio, base64, hashlib, os, signal

SERVICE = os.environ["SERVICE"]
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DOWN_SECONDS = 8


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
        upgrade = headers.get("upgrade")  # Nginx leaves the header out when the client sent none
        if test == "die":
            return
        if test in ("400", "403", "500"):  # 403: a handshake refused before accepting (switched off)
            writer.write(f"HTTP/1.1 {test} Test\r\n{seen}content-length: 0\r\nconnection: close\r\n\r\n".encode())
        elif upgrade is not None and not (
            method == "GET" and upgrade.lower() == "websocket" and headers.get("sec-websocket-key")
            and headers.get("sec-websocket-version") == "13"
        ):  # an upgrade no WebSocket server accepts
            writer.write(f"HTTP/1.1 400 Bad Request\r\n{seen}content-length: 0\r\nconnection: close\r\n\r\n".encode())
        elif upgrade is not None:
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
    # SIGUSR1: stop listening for DOWN_SECONDS (connections are refused: the service is unavailable), then resume.
    down = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, down.set)
    while True:
        server = await asyncio.start_server(handle, "0.0.0.0", 8000)
        await down.wait()
        server.close()  # closes the listening socket at once; open connections carry on
        await asyncio.sleep(DOWN_SECONDS)
        down.clear()


asyncio.run(main())
'''


@pytest.fixture(scope="module")
def nginx(tmp_path_factory):
    try:
        docker("image", "inspect", IMAGE, PYTHON_IMAGE)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        if os.environ.get("NGINX_TESTS_REQUIRED") == "1":
            pytest.fail(f"needs Docker, {IMAGE} and {PYTHON_IMAGE}")
        pytest.skip(f"needs Docker, {IMAGE} and {PYTHON_IMAGE}")
    name = f"sendlo-nginx-wa-test-{uuid.uuid4().hex[:8]}"
    folder = tmp_path_factory.mktemp("upstreams")
    (folder / "echo.conf").write_text(UPSTREAM)
    (folder / "stand_in.py").write_text(STAND_IN)
    containers = [name, f"{name}-up", f"{name}-whatsapp"]
    try:
        docker("network", "create", name)
        others = [arg for service in SERVICES if service != "whatsapp" for arg in ("--network-alias", f"{service}-service")]
        docker("run", "-d", "--rm", "--name", f"{name}-up", "--network", name, *others,
               "-v", f"{folder / 'echo.conf'}:/etc/nginx/conf.d/default.conf:ro", IMAGE)
        docker("run", "-d", "--rm", "--name", f"{name}-whatsapp", "--network", name,
               "--network-alias", "whatsapp-service", "-e", "SERVICE=whatsapp",
               "-v", f"{folder / 'stand_in.py'}:/srv/stand_in.py:ro", PYTHON_IMAGE, "python", "-I", "-u",
               "/srv/stand_in.py")
        docker("run", "-d", "--rm", "--name", name, "--network", name, "-p", "127.0.0.1::80",
               "-v", f"{INFRA / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
               "-v", f"{INFRA / 'conf.d'}:/etc/nginx/conf.d:ro", IMAGE)
        port = int(docker("port", name, "80").split()[0].rsplit(":", 1)[1])
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        while not _whatsapp_is_up(url):
            assert time.monotonic() < deadline, docker("logs", name)
            time.sleep(0.2)
        yield SimpleNamespace(name=name, url=url, port=port)
    finally:
        for container in containers:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", name], capture_output=True, timeout=60)


def _whatsapp_is_up(url: str) -> bool:
    try:
        return (httpx.get(f"{url}/api/v1/whatsapp/accounts", timeout=2).headers.get("x-service") == "whatsapp"
                and httpx.get(f"{url}/auth/health", timeout=2).status_code == 200)
    except httpx.HTTPError:
        return False


def upgrade(port: int, target: str, *, test: str | None = None, method: str = "GET",
            **changes: str | None) -> SimpleNamespace:
    """Sends a WebSocket handshake; returns the response status and headers, and the open socket.

    `changes` replace handshake headers (`sec_websocket_key=None` leaves that header out)."""
    key = base64.b64encode(os.urandom(16)).decode()
    fields = {"host": "api.sendlo.app", "upgrade": "websocket", "connection": "Upgrade", "sec-websocket-key": key,
              "sec-websocket-version": "13", "x-test": test}
    fields.update({name.replace("_", "-"): value for name, value in changes.items()})
    if method != "GET":
        fields["content-length"] = "0"
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    head = "".join(f"{name}: {value}\r\n" for name, value in fields.items() if value is not None)
    sock.sendall(f"{method} {target} HTTP/1.1\r\n{head}\r\n".encode())
    received = b""
    while b"\r\n\r\n" not in received and (chunk := sock.recv(4096)):
        received += chunk
    lines = received.partition(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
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


def logged(target: str) -> str:
    """What the access log shows for `target` (nginx.conf's $logged_uri)."""
    head = re.match(r"/[A-Za-z0-9/._~-]*", target).group(0)
    return head if head == target else f"{head}?<redacted>"


# Every way a ticket can arrive inside the WhatsApp realtime namespace, the stream URL right or slightly wrong.
# Nginx matches each after decoding and normalising the path; the service gets it as sent.
NAMESPACE = [
    STREAM,  # exact
    f"{STREAM}/",  # trailing slash
    f"{STREAM}/extra",  # extra segment
    f"{STREAM}/a/b/",
    f"{STREAM};v=1",
    f"{STREAM}s",
    "/api/v1/whatsapp/realtime",
    "/api/v1/whatsapp/realtime/",
    "/api/v1/whatsapp/realtime/ticket",
    "/api/v1/whatsapp/Realtime/Stream",
    "/api/v1/whatsapp/REALTIME/stream/",
    "/api/v1/whatsapp/%72ealtime/stream/",
    "/api/v1/whatsapp/realtime%2Fstream/",
    "/api/v1/whatsapp//realtime/stream/",
    "/api/v1/whatsapp/./realtime/stream/",
    "/api/v1/whatsapp/x/../realtime/stream/",
]


def test_nginx_t_accepts_the_repository_config(nginx):
    checked = docker("exec", nginx.name, "nginx", "-t")
    print(docker("exec", nginx.name, "nginx", "-v"), checked)
    assert "syntax is ok" in checked and "test is successful" in checked and "[emerg]" not in checked
    loaded = docker("exec", nginx.name, "nginx", "-T")
    for path in (INFRA / "nginx.conf", *INFRA.glob("conf.d/*")):
        assert path.read_text(encoding="utf-8").replace("\r\n", "\n") in loaded, path  # these files, unchanged


def test_the_exact_stream_upgrades_with_its_headers_and_ticket_intact(nginx, log):
    target = f"{STREAM}?ticket={SECRET}"
    ws = upgrade(nginx.port, target)
    try:
        assert ws.status == 101, ws.headers
        assert ws.headers["upgrade"].lower() == "websocket" and ws.headers["connection"].lower() == "upgrade"
        assert ws.headers["sec-websocket-accept"] == ws.accept
        assert ws.headers["x-service"] == "whatsapp" and ws.headers["x-seen-target"] == target
        assert ws.headers["x-seen-version"] == "HTTP/1.1" and ws.headers["x-seen-host"] == "api.sendlo.app"
        assert ws.headers["x-seen-upgrade"] == "websocket" and ws.headers["x-seen-connection"] == "upgrade"
        for size in (1, 125, 20_000):
            payload = os.urandom(size)
            assert echo(ws.sock, payload) == payload  # the tunnel carries bytes both ways
    finally:
        ws.sock.close()
    (line,), errors = log()
    assert LINE.match(line)["uri"] == f"{STREAM}?<redacted>" and LINE.match(line)["status"] == "101"
    assert_clean([line], errors)


@pytest.mark.parametrize("outcome, status", [
    (None, 101), ("400", 400), ("403", 403), ("500", 500), ("die", 502),
], ids=["101", "400", "403", "500", "502"])
@pytest.mark.parametrize("path", NAMESPACE)
def test_a_ticket_anywhere_in_the_realtime_namespace_reaches_no_log(nginx, log, path, outcome, status):
    """Accepted, refused (403: the service's answer before accepting), a service error, or the service closing
    the connection without an answer (502)."""
    target = f"{path}?ticket={SECRET}"
    ws = upgrade(nginx.port, target, test=outcome)
    ws.sock.close()
    assert ws.status == status, ws.headers
    if outcome != "die":
        assert ws.headers["x-service"] == "whatsapp" and ws.headers["x-seen-target"] == target
    (line,), errors = log()
    entry = LINE.match(line)
    assert entry["uri"] == logged(target) and entry["status"] == str(status)
    assert errors == []  # a failure shows in the access line, not as an error line quoting the request
    assert_clean([line], errors)


@pytest.mark.parametrize("method, changes", [
    ("GET", {"sec_websocket_key": None}),
    ("GET", {"sec_websocket_version": "8"}),
    ("GET", {"upgrade": "h2c", "connection": "Upgrade, HTTP2-Settings"}),
    ("POST", {}),
    ("GET", {"upgrade": None, "connection": None}),  # no upgrade at all: an ordinary request
], ids=["no key", "old version", "h2c", "post", "plain get"])
@pytest.mark.parametrize("path", [STREAM, f"{STREAM}/", "/api/v1/whatsapp/Realtime/stream"])
def test_an_invalid_upgrade_reaches_the_service_and_no_log(nginx, log, path, method, changes):
    target = f"{path}?ticket={SECRET}"
    ws = upgrade(nginx.port, target, method=method, **changes)
    ws.sock.close()
    expected = 200 if "upgrade" in changes and changes["upgrade"] is None else 400
    assert ws.status == expected and "sec-websocket-accept" not in ws.headers
    assert ws.headers["x-service"] == "whatsapp" and ws.headers["x-seen-target"] == target
    assert ws.headers["x-seen-method"] == method
    (line,), errors = log()
    entry = LINE.match(line)
    assert entry["uri"] == logged(target) and entry["method"] == method and entry["status"] == str(expected)
    assert errors == []
    assert_clean([line], errors)


def test_an_unavailable_service_logs_no_ticket_while_rest_failures_are_still_explained(nginx, log):
    """whatsapp-service refuses connections: every namespace request fails with 502 and leaves no error line;
    an ordinary REST request failing the same way is still explained in the error log."""
    docker("kill", "--signal", "USR1", f"{nginx.name}-whatsapp")
    time.sleep(1)
    try:
        statuses = []
        for path in NAMESPACE:
            ws = upgrade(nginx.port, f"{path}?ticket={SECRET}")
            ws.sock.close()
            statuses.append(ws.status)
        rest = httpx.get(f"{nginx.url}/api/v1/whatsapp/accounts").status_code
        access, errors = log(len(NAMESPACE) + 1)
    finally:  # the stand-in listens again after DOWN_SECONDS; wait until Nginx uses it again
        deadline = time.monotonic() + 40
        while not _whatsapp_is_up(nginx.url):
            assert time.monotonic() < deadline
            time.sleep(0.5)
    assert statuses == [502] * len(NAMESPACE) and rest == 502
    assert [LINE.match(line)["uri"] for line in access] == [
        *(logged(f"{path}?ticket={SECRET}") for path in NAMESPACE), "/api/v1/whatsapp/accounts"]
    assert errors and all("/api/v1/whatsapp/accounts" in line for line in errors), errors
    assert_clean(access, errors)


def test_the_exact_stream_location_still_wins(nginx, log):
    """Its 3600 s read timeout: after 35 s without a byte the exact stream is open, while a mistyped stream URL
    (the namespace location, global 30 s) has been closed."""
    exact = upgrade(nginx.port, f"{STREAM}?ticket={SECRET}")
    mistyped = upgrade(nginx.port, f"{STREAM}/?ticket={SECRET}")
    try:
        assert exact.status == mistyped.status == 101
        time.sleep(35)
        mistyped.sock.settimeout(5)
        try:
            assert mistyped.sock.recv(1) == b""
        except ConnectionResetError:
            pass
        assert echo(exact.sock, b"still here") == b"still here"
    finally:
        exact.sock.close()
        mistyped.sock.close()
    access, errors = log(2)
    assert sorted(LINE.match(line)["uri"] for line in access) == sorted([f"{STREAM}?<redacted>", f"{STREAM}/?<redacted>"])
    # Over 35 s the resolver re-resolves every upstream and reports the ones this network lacks (`minio could not
    # be resolved`): lines about no request. None may be about a request.
    assert [error for error in errors if "request:" in error] == [], errors
    assert_clean(access, errors)


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/v1/whatsapp/accounts"),
    ("POST", "/api/v1/whatsapp/accounts/connect"),
    ("GET", "/api/v1/whatsapp/conversations?limit=20"),
    ("GET", "/api/v1/whatsapp/conversations/0b5c1f3e-6a52-4c0e-9a3e-1f2d3c4b5a69/messages"),
    ("POST", "/api/v1/whatsapp/conversations/0b5c1f3e-6a52-4c0e-9a3e-1f2d3c4b5a69/read"),
])
def test_whatsapp_rest_is_routed_and_logged_as_before(nginx, log, method, path):
    response = httpx.request(method, nginx.url + path)
    assert response.status_code == 200 and response.text == path
    assert response.headers["x-service"] == "whatsapp" and response.headers["x-seen-method"] == method
    assert response.headers["x-seen-upgrade"] == "-" and response.headers["x-seen-connection"] == "close"
    failed = httpx.request(method, nginx.url + path, headers={"x-test": "die"})
    assert failed.status_code == 502
    access, errors = log(2)
    assert [LINE.match(line)["status"] for line in access] == ["200", "502"]
    assert all(LINE.match(line)["uri"] == logged(path) for line in access)
    # Still explained in the error log, request line and all: only the realtime namespace is silenced.
    assert any("upstream prematurely closed connection" in error and path in error for error in errors), errors


@pytest.mark.parametrize("path", [
    "/api/v1/notifications?limit=10&category=billing",
    "/api/v1/notifications/unread-count",
    "/api/v1/notifications/preferences",
])
def test_notification_routing_is_unchanged(nginx, log, path):
    """notification-service is the plain echo here: 200 with the request URI, and 502 when it dies, explained
    in the error log as before."""
    response = httpx.get(nginx.url + path)
    assert response.status_code == 200 and response.text == path
    assert httpx.get(nginx.url + path, headers={"x-test": "die"}).status_code == 502
    access, errors = log(2)
    assert [LINE.match(line)["status"] for line in access] == ["200", "502"]
    assert any("upstream prematurely closed connection" in error and path in error for error in errors), errors
