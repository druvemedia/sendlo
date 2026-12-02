"""GMB-AUTOFIX M2.5: `/api/v1/admin/gmb/*` — the admin-service side of the two-person manual resolution of GMB fixes
whose Google write may have been applied but can no longer be checked.

gmb-service is replaced by an in-memory fake client (dependency override): these tests pin admin-service's own
behaviour — the dedicated permissions, the acting administrator forwarded from admin-service's JWT only, the body
never carrying an identity, the audit trail, and gmb-service's conflict codes reaching the caller. gmb-service's own
enforcement (eligibility, a different approver, write-once storage) is tested in gmb-service
(`tests/test_gmb_fix_manual_resolution.py`).
"""

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_gmb_service_client
from app.clients.service_client import ServiceClient
from app.core.config import get_settings
from app.main import app
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.exceptions import ConflictException
from tests._helpers import auth_header, create_real_admin

FIX = str(uuid.uuid4())
REQUEST = {"action": "request", "outcome": "not_applied", "evidence_method": "google_support_case",
           "evidence_ref": "GCASE-4821.7", "observed_at": "2026-12-01T10:00:00+00:00",
           "reason": "google_support_confirmed"}


class FakeGmb:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.raise_next: Exception | None = None
        self.created = True

    def _maybe_raise(self) -> None:
        if self.raise_next is not None:
            exc, self.raise_next = self.raise_next, None
            raise exc

    async def list_fix_resolutions(self, **kw):
        self.calls.append(("list", kw))
        self._maybe_raise()
        return {"data": {"items": [], "key_versions_in_use": []},
                "metadata": {"page": kw["page"], "page_size": kw["page_size"], "total": 0}}

    async def get_fix_resolution(self, **kw):
        self.calls.append(("get", kw))
        self._maybe_raise()
        return {"data": {"fix_id": kw["fix_id"], "history": []}}

    async def act_on_fix_resolution(self, **kw):
        self.calls.append(("act", kw))
        self._maybe_raise()
        return {"data": {"fix": {"fix_id": kw["fix_id"]}, "created": self.created}}


@pytest.fixture
def gmb():
    fake = FakeGmb()
    app.dependency_overrides[get_gmb_service_client] = lambda: fake
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_gmb_service_client, None)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _audit_for(admin_user_id: uuid.UUID) -> list:
    engine = create_async_engine(get_settings().database_url)
    async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=200)
    await engine.dispose()
    return [e for e in entries if e.admin_user_id == admin_user_id]


ROUTES = [
    ("GET", "/api/v1/admin/gmb/fix-resolutions", None),
    ("GET", f"/api/v1/admin/gmb/fixes/{FIX}/resolution", None),
    ("POST", f"/api/v1/admin/gmb/fixes/{FIX}/resolution", REQUEST),
]


@pytest.mark.parametrize("method,url,body", ROUTES)
def test_every_route_needs_an_admin_token(client, gmb, method, url, body):
    assert client.request(method, url, json=body).status_code == 401
    assert gmb.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["ADMIN", "SUPPORT", "OPERATIONS", "ANALYST", "FINANCE"])
async def test_only_holders_of_the_dedicated_permissions_get_through(client, gmb, role):
    _, token = await create_real_admin(roles=[role])
    for method, url, body in ROUTES:
        assert client.request(method, url, json=body, headers=auth_header(token)).status_code == 403
    assert gmb.calls == []


@pytest.mark.asyncio
async def test_the_acting_administrator_comes_from_the_token_only(client, gmb):
    super_admin, token = await create_real_admin(roles=["SUPER_ADMIN"])
    for extra in ({"requested_by": str(uuid.uuid4())}, {"approved_by": str(uuid.uuid4())},
                  {"admin_user_id": str(uuid.uuid4())}):
        refused = client.post(f"/api/v1/admin/gmb/fixes/{FIX}/resolution", json={**REQUEST, **extra},
                              headers=auth_header(token))
        assert refused.status_code == 422
    assert gmb.calls == []
    done = client.post(f"/api/v1/admin/gmb/fixes/{FIX}/resolution", json=REQUEST, headers=auth_header(token))
    assert done.status_code == 201, done.text
    (kind, call), = gmb.calls
    assert kind == "act" and call["admin_user_id"] == str(super_admin.id) and call["fix_id"] == FIX
    assert call["body"] == REQUEST and call["action_id"]  # forwarded unchanged; identity only as the header


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {**REQUEST, "outcome": "maybe"}, {**REQUEST, "evidence_method": "phone_call"},
    {**REQUEST, "evidence_ref": "free text, not a reference"}, {**REQUEST, "reason": "Owner said so"},
    {**REQUEST, "observed_at": "2026-12-01T10:00:00"}, {"action": "approve", "outcome": "applied"},
    {"action": "delete"},
])
async def test_malformed_bodies_never_reach_gmb_service(client, gmb, body):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.post(f"/api/v1/admin/gmb/fixes/{FIX}/resolution", json=body, headers=auth_header(token))
    assert response.status_code == 422 and gmb.calls == []


@pytest.mark.asyncio
async def test_each_step_is_audited_and_a_repeat_answers_200(client, gmb):
    super_admin, token = await create_real_admin(roles=["SUPER_ADMIN"])
    request_id = str(uuid.uuid4())
    approve = {"action": "approve", "request_id": request_id, "outcome": "not_applied"}
    reject = {"action": "reject", "request_id": request_id, "reason": "wrong_outcome"}
    url = f"/api/v1/admin/gmb/fixes/{FIX}/resolution"
    assert client.post(url, json=REQUEST, headers=auth_header(token)).status_code == 201
    gmb.created = False
    assert client.post(url, json=approve, headers=auth_header(token)).status_code == 200
    gmb.created = True
    assert client.post(url, json=reject, headers=auth_header(token)).status_code == 201
    entries = await _audit_for(super_admin.id)
    actions = sorted(e.action for e in entries)
    assert actions == ["gmb.fix_resolution.approved", "gmb.fix_resolution.rejected", "gmb.fix_resolution.requested"]
    for entry in entries:
        assert entry.target_type == "gmb_fix" and entry.target_id == FIX and entry.payload["success"] is True
        assert "GCASE-4821.7" not in str(entry.payload)  # the evidence lives in gmb-service's history only


@pytest.mark.asyncio
async def test_gmb_services_conflict_code_reaches_the_caller_and_the_failure_is_audited(client, gmb):
    super_admin, token = await create_real_admin(roles=["SUPER_ADMIN"])
    gmb.raise_next = ConflictException("A second administrator must approve this request.",
                                       errors=[{"code": "SAME_ADMINISTRATOR"}])
    body = {"action": "approve", "request_id": str(uuid.uuid4()), "outcome": "applied"}
    refused = client.post(f"/api/v1/admin/gmb/fixes/{FIX}/resolution", json=body, headers=auth_header(token))
    assert refused.status_code == 409 and "SAME_ADMINISTRATOR" in refused.text
    (entry,) = await _audit_for(super_admin.id)
    assert entry.payload["success"] is False and entry.payload["error_code"] == "SAME_ADMINISTRATOR"


@pytest.mark.asyncio
async def test_reads_are_not_audited_and_pass_their_filters(client, gmb):
    super_admin, token = await create_real_admin(roles=["SUPER_ADMIN"])
    listed = client.get("/api/v1/admin/gmb/fix-resolutions", params={"state": "awaiting_approval", "page_size": 5},
                        headers=auth_header(token))
    assert listed.status_code == 200 and listed.json()["metadata"]["page_size"] == 5
    assert client.get("/api/v1/admin/gmb/fix-resolutions", params={"state": "bogus"},
                      headers=auth_header(token)).status_code == 422
    assert client.get(f"/api/v1/admin/gmb/fixes/{FIX}/resolution", headers=auth_header(token)).status_code == 200
    assert [k for k, _ in gmb.calls] == ["list", "get"]
    assert gmb.calls[0][1]["state"] == "awaiting_approval" and gmb.calls[0][1]["admin_user_id"] == str(super_admin.id)
    assert await _audit_for(super_admin.id) == []


# ------------------------------------------------------------------ ServiceClient: opt-in conflict codes
@pytest.mark.asyncio
@pytest.mark.parametrize("opt_in", [False, True])
async def test_conflict_codes_are_passed_on_only_when_asked_for(monkeypatch, opt_in):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"success": False, "message": "conflict",
                                         "errors": [{"code": "RESOLUTION_REQUEST_PENDING"}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    client = ServiceClient(base_url="http://gmb.invalid", settings=get_settings())
    with pytest.raises(ConflictException) as caught:
        await client.request("POST", "/x", admin_user_id=str(uuid.uuid4()), conflict_errors=opt_in)
    assert caught.value.errors == ([{"code": "RESOLUTION_REQUEST_PENDING"}] if opt_in else [])
