"""A client must not be able to choose the IP address its rate limits are
counted under (WA-2, audit S-3). Uses the trust list each Dockerfile really
passes to uvicorn, and uvicorn's own middleware."""

import re
from pathlib import Path

import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILES = sorted(REPO_ROOT.glob("*-service/Dockerfile"))
FORGED = "6.6.6.6"
REAL_CLIENT = "198.51.100.7"


def _trust_list(dockerfile: Path) -> str:
    match = re.search(r"--forwarded-allow-ips=([^\"\s]+)", dockerfile.read_text(encoding="utf-8"))
    assert match, f"{dockerfile} does not set --forwarded-allow-ips"
    return match.group(1)


async def _client_seen_by_app(trusted: str, *, peer: str, forwarded_for: str) -> str:
    seen = {}

    async def app(scope, receive, send):
        seen["client"] = scope["client"][0]

    scope = {
        "type": "http",
        "scheme": "http",
        "client": (peer, 1234),
        "headers": [(b"x-forwarded-for", forwarded_for.encode())],
    }
    await ProxyHeadersMiddleware(app, trusted_hosts=trusted)(scope, None, None)
    return seen["client"]


def test_every_service_is_checked():
    names = {dockerfile.parent.name for dockerfile in DOCKERFILES}
    assert {"whatsapp-service", "webhook-service", "gmb-service", "instagram-service"} <= names


@pytest.mark.asyncio
@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda path: path.parent.name)
async def test_header_from_an_untrusted_peer_is_ignored(dockerfile):
    trusted = _trust_list(dockerfile)
    assert "*" not in trusted
    assert await _client_seen_by_app(trusted, peer=REAL_CLIENT, forwarded_for=FORGED) == REAL_CLIENT


@pytest.mark.asyncio
@pytest.mark.parametrize("dockerfile", DOCKERFILES, ids=lambda path: path.parent.name)
async def test_header_from_the_proxy_is_used_but_a_forged_prefix_is_not(dockerfile):
    trusted = _trust_list(dockerfile)
    assert await _client_seen_by_app(trusted, peer="172.18.0.5", forwarded_for=REAL_CLIENT) == REAL_CLIENT
    assert (
        await _client_seen_by_app(trusted, peer="172.18.0.5", forwarded_for=f"{FORGED}, {REAL_CLIENT}") == REAL_CLIENT
    )


def test_nginx_replaces_the_header_instead_of_appending():
    config = (REPO_ROOT / "infra/nginx/conf.d/sendlo.conf").read_text(encoding="utf-8")
    active = "\n".join(line for line in config.splitlines() if not line.lstrip().startswith("#"))
    values = re.findall(r"proxy_set_header\s+X-Forwarded-For\s+([^;]+);", active)
    assert values and set(values) == {"$remote_addr"}
    assert "$proxy_add_x_forwarded_for" not in active
    assert re.search(r"real_ip_recursive\s+on;", active)
    trusted = re.findall(r"set_real_ip_from\s+([^;]+);", active)
    assert "0.0.0.0/0" not in trusted and "::/0" not in trusted
