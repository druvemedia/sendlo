"""GMB-10D.3: `GET|PUT /api/v1/admin/review/ai/image-providers` — the Super
Admin proxy to review-service's separate IMAGE provider chain. Same
integration posture as `test_review_admin_api.py` (real admin users in the
`admin` schema, a real review-service upstream). Permission gating for both
routes is also covered by that file's parametrized 401/403 matrix."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests._helpers import auth_header, create_real_admin
from tests.test_review_admin_api import _admin_audit_entries_for

_URL = "/api/v1/admin/review/ai/image-providers"
_TEXT_URL = "/api/v1/admin/review/ai/providers"
OPENAI_MODEL, GEMINI_MODEL = "gpt-image-2.5-flare", "gemini-3.1-flash-image"


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _put(client, token, providers):
    return client.put(_URL, headers=auth_header(token), json={"providers": providers})


def _e(provider, model, priority, enabled=True):
    return {"provider": provider, "model": model, "enabled": enabled, "priority": priority}


@pytest.mark.asyncio
async def test_super_admin_reads_config_and_the_supported_catalog(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    resp = client.get(_URL, headers=auth_header(token))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert isinstance(data["providers"], list)
    assert [c["provider"] for c in data["catalog"]] == ["OPENAI", "GEMINI"]
    assert any(m["model"] == OPENAI_MODEL for m in data["catalog"][0]["models"])


@pytest.mark.asyncio
async def test_put_roundtrips_persists_and_is_audited_without_secrets(client):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])

    put = _put(client, token, [_e("GEMINI", GEMINI_MODEL, 2), _e("OPENAI", OPENAI_MODEL, 1)])
    assert put.status_code == 200, put.text
    body = put.json()
    assert body["message"] == "AI image provider configuration updated"
    assert [(p["provider"], p["model"], p["priority"]) for p in body["data"]["providers"]] == [
        ("OPENAI", OPENAI_MODEL, 1), ("GEMINI", GEMINI_MODEL, 2)]
    assert "id" not in body["data"]["providers"][0]  # no row ids on the wire

    again = client.get(_URL, headers=auth_header(token)).json()["data"]["providers"]
    assert [p["provider"] for p in again] == ["OPENAI", "GEMINI"]  # persisted

    entries = await _admin_audit_entries_for(admin_user.id)
    audit = [e for e in entries if e.action == "review.ai_image_providers.replaced" and e.payload["success"]]
    assert audit
    payload = audit[-1].payload
    assert payload["requested"][0] == _e("GEMINI", GEMINI_MODEL, 2)
    assert [(p["provider"], p["priority"]) for p in payload["after"]] == [("OPENAI", 1), ("GEMINI", 2)]
    blob = str(payload).lower()
    for banned in ("api_key", "secret", "token", "credential", "sk-"):
        assert banned not in blob


@pytest.mark.asyncio
async def test_image_and_text_chains_are_independent_through_the_admin_api(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    client.put(_TEXT_URL, headers=auth_header(token), json={"providers": [
        {"provider": "OPENAI", "model": "gpt-4o-mini", "enabled": True, "priority": 0}]})
    text_before = client.get(_TEXT_URL, headers=auth_header(token)).json()["data"]["providers"]

    assert _put(client, token, [_e("OPENAI", OPENAI_MODEL, 1)]).status_code == 200

    assert client.get(_TEXT_URL, headers=auth_header(token)).json()["data"]["providers"] == text_before
    assert client.get(_URL, headers=auth_header(token)).json()["data"]["providers"][0]["model"] == OPENAI_MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "providers",
    [
        [_e("XAI", "grok-2-image", 1)],  # text-only provider
        [_e("OPENAI", "gpt-4o", 1)],  # text model
        [_e("OPENAI", "gpt-image-1", 1)],  # retired/not in catalog
        [_e("OPENAI", GEMINI_MODEL, 1)],  # another provider's model
        [_e("OPENAI", OPENAI_MODEL, 1), _e("OPENAI", "gpt-image-2.5-sunburst", 2)],  # duplicate provider
        [_e("OPENAI", OPENAI_MODEL, 1), _e("GEMINI", GEMINI_MODEL, 1)],  # duplicate priority
    ],
)
async def test_upstream_validation_errors_reach_the_caller_unchanged_and_are_audited_as_failures(client, providers):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    resp = _put(client, token, providers)
    assert resp.status_code == 422
    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "review.ai_image_providers.replaced" and e.payload["success"] is False for e in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["api_key", "key", "secret", "token"])
async def test_secret_fields_are_rejected_before_any_upstream_call(client, field):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    resp = client.put(_URL, headers=auth_header(token),
                      json={"providers": [{**_e("OPENAI", OPENAI_MODEL, 1), field: "sk-secret-value"}]})
    assert resp.status_code == 422 and "sk-secret-value" not in resp.text
    entries = await _admin_audit_entries_for(admin_user.id)
    assert not any(e.action == "review.ai_image_providers.replaced" for e in entries)  # never reached the service


@pytest.mark.asyncio
async def test_loose_typed_values_are_rejected_not_coerced(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    assert client.put(_URL, headers=auth_header(token),
                      json={"providers": [{**_e("OPENAI", OPENAI_MODEL, 1), "enabled": "yes"}]}).status_code == 422
    assert client.put(_URL, headers=auth_header(token),
                      json={"providers": [{**_e("OPENAI", OPENAI_MODEL, 1), "priority": True}]}).status_code == 422


@pytest.mark.asyncio
async def test_read_permission_alone_cannot_write(client):
    """ANALYST holds neither review_ai code (see the matrix in test_review_admin_api.py);
    a role with only `.read` is proven forbidden on PUT by the same matrix entry."""
    _, token = await create_real_admin(roles=["ANALYST"])
    assert client.get(_URL, headers=auth_header(token)).status_code == 403
    assert client.put(_URL, headers=auth_header(token), json={"providers": []}).status_code == 403
