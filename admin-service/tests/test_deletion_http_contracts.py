"""H1 (L-3, 2026-11-24): the exact HTTP contracts the manual hard delete relies
on — method, URL, credential headers and the response it understands — for the
calls added by H1. No network: `httpx.AsyncClient` is given an in-process
`MockTransport`, so a request that would leave the process can't be made.

The matching server side is covered in each owning service:
- auth-service `test_account_deletion_api.py` (`POST /internal/users/{id}/deletion-lock`);
- gmb-service `test_gmb_oauth_deletion_restriction.py` (`GET /internal/account-restrictions/status`,
  served by every gated service from `sendlo_shared.account_restriction_status`).
"""

import uuid

import httpx
import pytest

import app.clients.service_client as service_client_module
from app.clients.auth_service_client import AuthServiceClient
from app.clients.whatsapp_service_client import WhatsAppServiceClient
from app.core.config import get_settings
from app.services.deletion_plan import (
    RESTRICTION_GATED_SERVICES,
    RestrictionEnforcementUnavailableException,
    RestrictionGuard,
    http_status_fetcher,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def transport(monkeypatch):
    """Records every request and answers from `replies[(method, path)]`, else 404."""
    recorded: list[httpx.Request] = []
    replies: dict[tuple[str, str], httpx.Response] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return replies.get((request.method, request.url.path), httpx.Response(404, json={"success": False}))

    real = httpx.AsyncClient

    def client_with_mock_transport(*args, **kwargs):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(service_client_module.httpx, "AsyncClient", client_with_mock_transport)
    return recorded, replies


def _assert_admin_headers(request: httpx.Request, *, admin: str, action: str) -> None:
    settings = get_settings()
    assert request.headers["Authorization"] == f"Bearer {settings.admin_service_credential}"
    assert request.headers["X-Admin-Service-Identity"] == "admin-service"
    assert request.headers["X-Admin-User-ID"] == admin
    assert request.headers["X-Admin-Action-ID"] == action


async def test_the_lock_step_posts_to_auth_service_deletion_lock(transport):
    recorded, replies = transport
    user_id = str(uuid.uuid4())
    settings = get_settings()
    path = f"/api/v1/internal/users/{user_id}/deletion-lock"
    replies[("POST", path)] = httpx.Response(200, json={
        "success": True, "message": "ok", "data": {"user_found": True, "locked": True, "already_locked": False},
        "errors": [], "metadata": None})

    result = await AuthServiceClient(settings).lock_user_for_deletion(
        admin_user_id="super-admin", action_id="act-1", user_id=user_id)

    assert result["data"] == {"user_found": True, "locked": True, "already_locked": False}
    (request,) = recorded
    assert request.method == "POST" and request.url.path == path
    assert str(request.url).startswith(settings.auth_service_url.rstrip("/"))
    _assert_admin_headers(request, admin="super-admin", action="act-1")
    assert request.content == b""  # the lock carries no body: nothing about the user leaves admin-service


async def test_the_whatsapp_purge_may_outlast_the_default_timeout(transport):
    """whatsapp-service asks Meta to unsubscribe the user's WABAs (up to 30 s) before it deletes anything."""
    recorded, replies = transport
    user_id = str(uuid.uuid4())
    path = f"/api/v1/internal/users/{user_id}/purge"
    replies[("DELETE", path)] = httpx.Response(200, json={"success": True, "data": {}})

    await WhatsAppServiceClient(get_settings()).purge_user(admin_user_id="super-admin", action_id="act-1", user_id=user_id)

    (request,) = recorded
    assert request.extensions["timeout"]["read"] == 120.0
    assert get_settings().service_call_timeout_seconds < 30 < 120 < get_settings().account_deletion_worker_lease_seconds


async def test_the_status_probe_calls_each_gated_service_with_the_user_as_a_query_parameter(transport):
    recorded, replies = transport
    settings = get_settings()
    data = {"service": "x", "enabled": True, "ready": True, "refresh_after_seconds": 15.0,
            "max_staleness_seconds": 60.0, "user_state": "RESTRICTED"}
    replies[("GET", "/api/v1/internal/account-restrictions/status")] = httpx.Response(
        200, json={"success": True, "message": "", "data": data, "errors": [], "metadata": None})
    fetch = http_status_fetcher(settings)
    user_id = str(uuid.uuid4())

    for service, attr in RESTRICTION_GATED_SERVICES.items():
        assert await fetch(service=service, admin_user_id="super-admin", action_id="act-2", user_id=user_id) == data
        request = recorded[-1]
        assert request.method == "GET" and request.url.path == "/api/v1/internal/account-restrictions/status"
        assert request.url.params["user_id"] == user_id
        assert str(request.url).startswith(getattr(settings, attr).rstrip("/"))
        _assert_admin_headers(request, admin="super-admin", action="act-2")

    await fetch(service="gmb-service", admin_user_id="super-admin", action_id="act-3", user_id=None)
    assert "user_id" not in recorded[-1].url.params  # the preflight asks about the gate only


async def test_a_service_without_the_probe_route_stops_the_hard_delete(transport):
    """An old deployment (route missing -> 404) must read as 'cannot confirm', never as 'enabled'."""
    guard = RestrictionGuard.from_settings(get_settings())
    with pytest.raises(RestrictionEnforcementUnavailableException):
        await guard.preflight(admin_user_id="super-admin", action_id="act-4")
