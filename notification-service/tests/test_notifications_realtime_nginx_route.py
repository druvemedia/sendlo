"""R2: the repository's Nginx config sends the notification stream to this service's WebSocket route.

Static, no Docker: the location Nginx matches, the upstream it proxies to, that the path reaches the service
unchanged, that the ticket in its query is kept out of the error log, and that the read timeout outlasts both
the heartbeat and the longest connection the settings allow. The same config is run by a real Nginx in
auth-service/tests/test_nginx_websocket_routing.py (the `nginx-config` CI job).
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.v1.notifications_realtime import CLOSE_DISABLED
from app.core.config import Settings, get_settings
from app.main import app

CONF = Path(__file__).resolve().parents[2] / "infra" / "nginx" / "conf.d" / "sendlo.conf"
STREAM = "/api/v1/notifications/realtime/stream"


def _main_server() -> str:
    text = "\n".join(line for line in CONF.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    return text.split("server_name _;", 1)[1].split("server_name sendlo.one;", 1)[0]


def _block(server: str, header: str) -> str:
    match = re.search(re.escape(header) + r"\s*\{([^}]*)\}", server)
    assert match, header
    return match.group(1)


def test_the_stream_location_is_an_exact_match_proxied_unchanged_to_notification_service():
    block = _block(_main_server(), f"location = {STREAM}")
    directives = sorted(line.strip() for line in block.strip().splitlines())
    assert directives == [
        "error_log /var/log/nginx/error.log emerg;",  # the ticket is in the query
        "proxy_pass http://notification_service;",  # no URI part: the request path is passed as it came
        "proxy_read_timeout 3600s;",
    ]
    upstream = _block(CONF.read_text(encoding="utf-8"), "upstream notification_service")
    assert "server notification-service:8000 resolve;" in upstream


def test_the_rest_of_the_realtime_namespace_keeps_its_tickets_out_of_the_error_log():
    # A mistyped stream URL (`/stream/`, `/stream/x`, `/Realtime/...`) carries its ticket here instead.
    block = _block(_main_server(), "location ~ ^/api/v1/notifications/(?i)realtime")
    assert sorted(line.strip() for line in block.strip().splitlines()) == [
        "error_log /var/log/nginx/error.log emerg;",
        "proxy_pass http://notification_service;",
    ]


def test_the_service_serves_that_path_as_a_websocket():
    # Switched off (the default), the route refuses with its own code; a path no route serves would close with 1000.
    assert get_settings().notifications_realtime_enabled is False
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(app).websocket_connect(f"{STREAM}?ticket=x"):
            pass
    assert refused.value.code == CLOSE_DISABLED


def test_the_ticket_route_is_served_by_the_notifications_prefix_location():
    assert "post" in app.openapi()["paths"]["/api/v1/notifications/realtime/ticket"]
    assert _block(_main_server(), "location /api/v1/notifications").strip() == "proxy_pass http://notification_service;"


def test_the_read_timeout_outlasts_the_heartbeat_and_the_longest_allowed_connection():
    block = _block(_main_server(), f"location = {STREAM}")
    timeout = int(re.search(r"proxy_read_timeout (\d+)s;", block).group(1))
    for name in ("notifications_realtime_max_connection_seconds", "notifications_realtime_heartbeat_seconds"):
        upper = next(rule.le for rule in Settings.model_fields[name].metadata if hasattr(rule, "le"))
        assert timeout > upper, name
