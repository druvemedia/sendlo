"""The repository's Nginx config and this service's realtime routes, kept in step.

Static, no Docker: the exact stream location proxies the path unchanged to this service with the ticket kept out
of the error log, and so does every other URL in the realtime namespace (a mistyped stream URL included). The
same config is run by a real Nginx in auth-service/tests/test_nginx_whatsapp_realtime.py (the
`nginx-whatsapp-realtime` CI job).
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app

CONF = Path(__file__).resolve().parents[2] / "infra" / "nginx" / "conf.d" / "sendlo.conf"
STREAM = "/api/v1/whatsapp/realtime/stream"


def _main_server() -> str:
    text = "\n".join(line for line in CONF.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    return text.split("server_name _;", 1)[1].split("server_name sendlo.one;", 1)[0]


def _directives(header: str) -> list[str]:
    match = re.search(re.escape(header) + r"\s*\{([^}]*)\}", _main_server())
    assert match, header
    return sorted(line.strip() for line in match.group(1).strip().splitlines())


def test_the_exact_stream_location_is_unchanged():
    assert _directives(f"location = {STREAM}") == [
        "error_log /var/log/nginx/error.log emerg;",
        "proxy_pass http://whatsapp_service;",
        "proxy_read_timeout 3600s;",
    ]


def test_the_rest_of_the_realtime_namespace_keeps_its_tickets_out_of_the_error_log():
    assert _directives("location ~ ^/api/v1/whatsapp/(?i)realtime") == [
        "error_log /var/log/nginx/error.log emerg;",
        "proxy_pass http://whatsapp_service;",  # no URI part: the request path is passed as it came
    ]


def test_ordinary_whatsapp_rest_keeps_its_error_log():
    assert _directives("location /api/v1/whatsapp") == ["proxy_pass http://whatsapp_service;"]


def test_the_service_serves_the_stream_path_as_a_websocket():
    # No ticket: the route refuses with its own code; a path no route serves would close with 1000.
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(app).websocket_connect(STREAM):
            pass
    assert refused.value.code == 4401


def test_the_ticket_route_is_inside_the_realtime_namespace():
    assert "post" in app.openapi()["paths"]["/api/v1/whatsapp/realtime/ticket"]
