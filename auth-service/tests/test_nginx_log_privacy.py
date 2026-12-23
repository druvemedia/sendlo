"""What Nginx writes to its access and error logs, with the repository's own
`infra/nginx` configuration.

Starts two disposable containers (Nginx, and a second one that plays every
service) on a network of their own, sends requests and reads the first one's
output. Skipped where Docker or the image isn't available (a failure instead
with NGINX_TESTS_REQUIRED=1, as in the `nginx-config` CI job); the static check
at the top always runs.
"""

import os
import re
import socket
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

INFRA = Path(__file__).resolve().parents[2] / "infra" / "nginx"
IMAGE = "nginx:1.27-alpine"
SERVICES = ("auth", "instagram", "automation", "webhook", "payment", "analytics", "admin", "usage", "notification",
            "gmb", "whatsapp", "review")
UPSTREAM = """
server {
    listen 8000;
    location / {
        add_header Location "https://app.example/cb" always;
        if ($http_x_test = "die") { return 444; }
        if ($http_x_test = "302") { return 302 https://app.example/cb; }
        if ($http_x_test = "400") { return 400 "bad"; }
        if ($http_x_test = "500") { return 500 "broken"; }
        return 200 "$request_uri";
    }
}
"""

LINE = re.compile(
    r'^(?P<addr>\S+) - (?P<user>\S+) \[[^]]+\] "(?P<method>[A-Z]*) (?P<uri>\S+) (?P<protocol>[^"]*)" '
    r'(?P<status>\d{3}) (?P<bytes>\d+) "(?P<referer>[^"]*)" "(?P<agent>[^"]*)" "(?P<forwarded>[^"]*)" '
    r'rt=(?P<rt>[\d.]+) uct="(?P<uct>[^"]*)" uht="(?P<uht>[^"]*)" urt="(?P<urt>[^"]*)"$'
)


def docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout + result.stderr


def test_no_log_format_uses_a_raw_url():
    text = "\n".join(
        line for path in (INFRA / "nginx.conf", *INFRA.glob("conf.d/*.conf"))
        for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")
    )
    formats = re.findall(r"log_format\s[^;]*;", text)
    assert len(formats) == 1
    raw = r"\$(request|request_uri|uri|document_uri|args|query_string|arg_\w+|http_referer|remote_user|is_args|" \
          r"request_body|http_authorization|http_cookie|cookie_\w+|sent_http_location|upstream_http_\w+)\b"
    assert re.findall(raw, formats[0]) == []
    logs = re.findall(r"access_log\s+([^;]+);", text)
    assert set(logs) == {"/var/log/nginx/access.log main", "off"}


def require_images(*images: str) -> None:
    try:
        docker("image", "inspect", *images)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        if os.environ.get("NGINX_TESTS_REQUIRED") == "1":
            pytest.fail(f"needs Docker and {', '.join(images)}")
        pytest.skip(f"needs Docker and {', '.join(images)}")


@pytest.fixture(scope="module")
def nginx(tmp_path_factory):
    require_images(IMAGE)
    name = f"sendlo-nginx-log-test-{uuid.uuid4().hex[:8]}"
    upstream = tmp_path_factory.mktemp("upstream") / "default.conf"
    upstream.write_text(UPSTREAM)
    try:
        docker("network", "create", name)
        aliases = [arg for service in SERVICES for arg in ("--network-alias", f"{service}-service")]
        docker("run", "-d", "--rm", "--name", f"{name}-up", "--network", name, *aliases,
               "-v", f"{upstream}:/etc/nginx/conf.d/default.conf:ro", IMAGE)
        docker("run", "-d", "--rm", "--name", name, "--network", name, "-p", "127.0.0.1::80",
               "-v", f"{INFRA / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
               "-v", f"{INFRA / 'conf.d'}:/etc/nginx/conf.d:ro", IMAGE)
        port = int(docker("port", name, "80").split()[0].rsplit(":", 1)[1])
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30
        while True:
            try:
                if httpx.get(f"{url}/auth/health", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            assert time.monotonic() < deadline, docker("logs", name)
            time.sleep(0.2)
        yield SimpleNamespace(name=name, url=url, port=port)
    finally:
        for container in (name, f"{name}-up"):
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
        subprocess.run(["docker", "network", "rm", name], capture_output=True, timeout=60)


@pytest.fixture
def log(nginx):
    """`log()` returns (access lines, error lines) written since the test started."""
    def read() -> tuple[list[str], list[str]]:
        result = subprocess.run(["docker", "logs", nginx.name], capture_output=True, text=True, encoding="utf-8",
                                timeout=60)
        return result.stdout.splitlines(), result.stderr.splitlines()

    before = [len(lines) for lines in read()]

    def since(count: int = 1) -> tuple[list[str], list[str]]:
        deadline = time.monotonic() + 5
        while True:
            access, errors = (lines[start:] for lines, start in zip(read(), before))
            if len(access) >= count or time.monotonic() > deadline:
                assert len(access) == count, access
                return access, errors
            time.sleep(0.05)

    return since


SECRET = "S3cr3tValue"
PHONE = "9876501234"
OTP = "481516"

# Every public location that receives a secret or a phone number in its query.
SENSITIVE = [
    f"/api/v1/oauth/callback?code={SECRET}&state={SECRET}",
    f"/api/v1/gmb/oauth/callback?state={SECRET}&code={SECRET}&scope=x",
    f"/api/v1/webhook?hub.mode=subscribe&hub.verify_token={SECRET}&hub.challenge=1",
    f"/api/v1/whatsapp/realtime/stream?ticket={SECRET}",
    f"/api/v1/notifications/realtime/stream?ticket={SECRET}",
    f"/api/v1/r/campaign-1/review?session_token={SECRET}",
    f"/api/v1/admin/users?search=%2B91{PHONE}",
    f"/api/v1/auth/login/otp/verify?phone={PHONE}&code={OTP}",
    f"/api/v1/auth/login/otp/request?otp={OTP}&mobile=91{PHONE}",
]


def assert_clean(*groups: list[str]) -> None:
    text = "\n".join(line for group in groups for line in group)
    for secret in (SECRET, SECRET.lower(), PHONE, OTP):
        assert secret not in text, text


@pytest.mark.parametrize("outcome", ["200", "302", "400", "500", "die"])
@pytest.mark.parametrize("host", ["api.sendlo.app", "sendlo.one"])
@pytest.mark.parametrize("target", SENSITIVE)
def test_secrets_in_a_query_reach_the_service_but_no_log(nginx, log, target, host, outcome):
    response = httpx.get(nginx.url + target, headers={"host": host, "x-test": outcome})

    (line,), errors = log()
    path = target.split("?")[0]
    entry = LINE.match(line)
    assert entry["uri"] == f"{path}?<redacted>" and entry["method"] == "GET" and entry["protocol"] == "HTTP/1.1"
    assert entry["status"] == str(response.status_code) and entry["agent"].startswith("python-httpx")
    if host == "api.sendlo.app" or path.startswith("/api/v1/r/"):
        assert response.status_code == (502 if outcome == "die" else int(outcome))
        assert entry["urt"] not in ("", "-")
        if outcome == "200":
            assert response.text == target  # the service still gets all of it
    else:
        assert response.status_code == 404  # not served on that host
    assert_clean([line], errors)


def test_an_unknown_path_is_not_quoted_in_the_error_log(nginx, log):
    """Such as the callback URL with a typo, or on the wrong host."""
    for path in ("/instagram/callback", "/oauth/callback", "/api/v2/oauth/callback/"):
        assert httpx.get(f"{nginx.url}{path}?code={SECRET}").status_code == 404
    access, errors = log(3)
    assert [LINE.match(line)["status"] for line in access] == ["404"] * 3
    assert "/instagram/callback?<redacted>" in access[0]
    assert_clean(access, errors)


@pytest.mark.parametrize("target, logged", [
    (f"/api/v1/oauth/callback%3Fcode%3D{SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback%253Fcode%253D{SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback&code={SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback;code={SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback?%63ode={SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback?{SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback?x=1#code={SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback?a=\"b\" code={SECRET}", None),
    (f"/api/v1/oauth/callback?code={SECRET} {SECRET}", None),
    (f"http://api.sendlo.app/api/v1/oauth/callback?code={SECRET}", "/api/v1/oauth/callback?<redacted>"),
    (f"/api/v1/oauth/callback?code={SECRET}&x={'a' * 40000}", None),  # longer than Nginx accepts
])
def test_unusual_request_lines(nginx, log, target, logged):
    with socket.create_connection(("127.0.0.1", nginx.port), timeout=5) as connection:
        connection.sendall(f"GET {target} HTTP/1.1\r\nhost: api.sendlo.app\r\nconnection: close\r\n\r\n".encode())
        try:
            while connection.recv(65536):
                pass
        except ConnectionError:
            pass
    (line,), errors = log()
    assert_clean([line], errors)
    if logged:
        assert LINE.match(line)["uri"] == logged


@pytest.mark.parametrize("referer, logged", [
    (None, "-"),
    ("https://app.sendlo.app/settings", "https://app.sendlo.app/settings"),
    ("https://app.sendlo.app", "https://app.sendlo.app"),
    ("http://localhost:3000/", "http://localhost:3000/"),
    (f"https://app.sendlo.app/instagram/callback?code={SECRET}", "https://app.sendlo.app/instagram/callback?<redacted>"),
    (f"https://app.sendlo.app/cb#access_token={SECRET}", "https://app.sendlo.app/cb?<redacted>"),
    (f"https://user:{SECRET}@app.sendlo.app/", "<redacted>"),
    (f"https://app.sendlo.app?code={SECRET}", "<redacted>"),
    (f"code={SECRET}", "<redacted>"),
])
def test_referrers_lose_their_query_too(nginx, log, referer, logged):
    httpx.get(f"{nginx.url}/api/v1/plans", headers={"referer": referer} if referer else {})
    (line,), errors = log()
    assert LINE.match(line)["referer"] == logged
    assert_clean([line], errors)


def test_credentials_in_the_authorization_header_are_not_logged(nginx, log):
    httpx.get(f"{nginx.url}/api/v1/plans", auth=(SECRET, OTP))
    (line,), errors = log()
    assert LINE.match(line)["user"] == "-"
    assert_clean([line], errors)


def test_ordinary_requests_are_logged_as_before(nginx, log):
    media = "/api/v1/media/0b5c1f3e-6a52-4c0e-9a3e-1f2d3c4b5a69"
    httpx.get(nginx.url + media, headers={"user-agent": "Sendlo/1.0 (iPhone)", "x-forwarded-for": "203.0.113.7"})
    httpx.post(f"{nginx.url}/api/v1/auth/login/otp/request", json={"phone": PHONE})
    httpx.get(f"{nginx.url}/nginx-health")  # not logged
    access, errors = log(2)
    first, second = map(LINE.match, access)
    assert first["uri"] == media and first["status"] == "200" and int(first["bytes"]) == len(media)
    assert first["addr"] == "203.0.113.7" and first["agent"] == "Sendlo/1.0 (iPhone)"
    assert float(first["rt"]) >= 0 and float(first["urt"]) >= 0 and float(first["uct"]) >= 0
    assert second["method"] == "POST" and second["uri"] == "/api/v1/auth/login/otp/request"
    assert errors == []
    assert_clean(access)


def test_the_error_log_still_explains_failures_elsewhere(nginx, log):
    assert httpx.get(f"{nginx.url}/api/v1/plans", headers={"x-test": "die"}).status_code == 502
    _, errors = log()
    assert any("upstream prematurely closed connection" in line and "/api/v1/plans" in line for line in errors)
