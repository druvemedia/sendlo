"""API-layer tests for `/api/v1/automation/*`, run against the real app
(real Postgres) with the FastAPI lifespan triggered. JWTs are minted
directly with `sendlo_shared.security` using automation-service's own
configured secret/issuer/audience, simulating tokens auth-service would
have actually issued (no dependency on auth-service being up).

Milestone 10: every route behind `/automation` is now gated by
`CapabilityService` — these tests aren't *about* the gate (that's
`test_capability_gate.py`), they're about CRUD/ownership/validation, so
`_auth_header` seeds a fully-satisfied capability + Instagram-status cache
for the minted user by default (a raw sync Redis client, same pattern
`test_auth_api.py` uses to flush rate limits, to avoid async-fixture/event-
loop complications in these sync `TestClient`-based tests).
"""

import uuid

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from sendlo_shared.cache import capability_cache_key, instagram_status_cache_key
from sendlo_shared.security import create_access_token


def _seed_fully_qualified(user_id: uuid.UUID) -> None:
    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.set(
        capability_cache_key(str(user_id)),
        '{"email_verified": true, "phone_verified": true, "has_credential": true}',
    )
    client.set(
        instagram_status_cache_key(str(user_id)),
        '{"connected": true, "token_expired": false}',
    )


def _auth_header(user_id: uuid.UUID | None = None) -> dict[str, str]:
    settings = get_settings()
    user_id = user_id or uuid.uuid4()
    _seed_fully_qualified(user_id)
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _create_payload(**overrides) -> dict:
    payload = {
        "instagram_account_id": str(uuid.uuid4()),
        "keyword": "link",
        "match_type": "CONTAINS",
        "message_template": "hi",
        "priority": 0,
    }
    payload.update(overrides)
    return payload


def test_create_requires_authentication(client):
    response = client.post("/api/v1/automation", json=_create_payload())
    assert response.status_code == 401


def test_create_and_get(client):
    headers = _auth_header()
    create_response = client.post("/api/v1/automation", json=_create_payload(), headers=headers)
    assert create_response.status_code == 201
    automation_id = create_response.json()["data"]["id"]

    get_response = client.get(f"/api/v1/automation/{automation_id}", headers=headers)
    assert get_response.status_code == 200
    assert get_response.json()["data"]["keyword"] == "link"
    assert get_response.json()["data"]["message_template"] == "hi"


def test_create_rejects_empty_keyword(client):
    response = client.post(
        "/api/v1/automation", json=_create_payload(keyword=""), headers=_auth_header()
    )
    assert response.status_code == 422


def test_create_rejects_invalid_regex(client):
    response = client.post(
        "/api/v1/automation",
        json=_create_payload(match_type="REGEX", keyword="(unclosed"),
        headers=_auth_header(),
    )
    assert response.status_code == 422


def test_create_any_comment_without_keyword_returns_201(client):
    payload = _create_payload(match_type="ANY_COMMENT")
    del payload["keyword"]  # omitted entirely, not just empty

    response = client.post("/api/v1/automation", json=payload, headers=_auth_header())

    assert response.status_code == 201
    assert response.json()["data"]["keyword"] == "Any comment"
    assert response.json()["data"]["match_type"] == "ANY_COMMENT"


def test_create_any_comment_with_custom_keyword_returns_201(client):
    response = client.post(
        "/api/v1/automation",
        json=_create_payload(match_type="ANY_COMMENT", keyword="Catch all comments"),
        headers=_auth_header(),
    )

    assert response.status_code == 201
    assert response.json()["data"]["keyword"] == "Catch all comments"


def test_create_contains_still_rejects_empty_keyword(client):
    """Regression: the ANY_COMMENT relaxation must not loosen the required-
    keyword rule for any other match type."""
    response = client.post(
        "/api/v1/automation", json=_create_payload(match_type="CONTAINS", keyword=""), headers=_auth_header()
    )
    assert response.status_code == 422


def test_list_only_returns_own_automations(client):
    user_a_headers = _auth_header()
    user_b_headers = _auth_header()

    client.post("/api/v1/automation", json=_create_payload(), headers=user_a_headers)
    client.post("/api/v1/automation", json=_create_payload(), headers=user_b_headers)

    list_response = client.get("/api/v1/automation", headers=user_a_headers)
    assert list_response.status_code == 200
    assert len(list_response.json()["data"]) == 1


def test_cannot_get_another_users_automation(client):
    owner_headers = _auth_header()
    create_response = client.post("/api/v1/automation", json=_create_payload(), headers=owner_headers)
    automation_id = create_response.json()["data"]["id"]

    other_headers = _auth_header()
    response = client.get(f"/api/v1/automation/{automation_id}", headers=other_headers)
    assert response.status_code == 404


def test_cannot_update_another_users_automation(client):
    owner_headers = _auth_header()
    create_response = client.post("/api/v1/automation", json=_create_payload(), headers=owner_headers)
    automation_id = create_response.json()["data"]["id"]

    other_headers = _auth_header()
    response = client.patch(
        f"/api/v1/automation/{automation_id}", json={"priority": 999}, headers=other_headers
    )
    assert response.status_code == 404


def test_update_partial_field(client):
    headers = _auth_header()
    create_response = client.post("/api/v1/automation", json=_create_payload(priority=1), headers=headers)
    automation_id = create_response.json()["data"]["id"]

    update_response = client.patch(
        f"/api/v1/automation/{automation_id}", json={"priority": 42}, headers=headers
    )
    assert update_response.status_code == 200
    assert update_response.json()["data"]["priority"] == 42
    assert update_response.json()["data"]["keyword"] == "link"  # untouched


def test_delete_is_soft_and_hides_from_get(client):
    headers = _auth_header()
    create_response = client.post("/api/v1/automation", json=_create_payload(), headers=headers)
    automation_id = create_response.json()["data"]["id"]

    delete_response = client.delete(f"/api/v1/automation/{automation_id}", headers=headers)
    assert delete_response.status_code == 200

    get_response = client.get(f"/api/v1/automation/{automation_id}", headers=headers)
    assert get_response.status_code == 404


def test_create_with_instagram_media_id_sets_specific_media_scope(client):
    headers = _auth_header()
    response = client.post(
        "/api/v1/automation", json=_create_payload(instagram_media_id="media-A"), headers=headers
    )
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["instagram_media_id"] == "media-A"
    assert data["media_scope"] == "SPECIFIC_MEDIA"


def test_create_without_instagram_media_id_defaults_to_all_media(client):
    headers = _auth_header()
    response = client.post("/api/v1/automation", json=_create_payload(), headers=headers)
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["instagram_media_id"] is None
    assert data["media_scope"] == "ALL_MEDIA"


def test_list_filters_by_instagram_media_id_query_param(client):
    headers = _auth_header()
    client.post("/api/v1/automation", json=_create_payload(keyword="all"), headers=headers)
    scoped_response = client.post(
        "/api/v1/automation",
        json=_create_payload(keyword="scoped", instagram_media_id="media-A"),
        headers=headers,
    )
    scoped_id = scoped_response.json()["data"]["id"]

    response = client.get("/api/v1/automation", params={"instagram_media_id": "media-A"}, headers=headers)
    assert response.status_code == 200
    assert [a["id"] for a in response.json()["data"]] == [scoped_id]


def test_media_status_bulk_endpoint(client):
    headers = _auth_header()
    create_response = client.post(
        "/api/v1/automation",
        json=_create_payload(keyword="scoped", instagram_media_id="media-A"),
        headers=headers,
    )
    automation_id = create_response.json()["data"]["id"]

    response = client.get(
        "/api/v1/automation/media-status",
        params={"instagram_media_id": ["media-A", "media-B"]},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data.keys()) == {"media-A"}
    assert data["media-A"]["id"] == automation_id


def test_media_status_bulk_endpoint_only_returns_own_automations(client):
    owner_headers = _auth_header()
    client.post(
        "/api/v1/automation",
        json=_create_payload(keyword="scoped", instagram_media_id="media-A"),
        headers=owner_headers,
    )

    other_headers = _auth_header()
    response = client.get(
        "/api/v1/automation/media-status", params={"instagram_media_id": ["media-A"]}, headers=other_headers
    )
    assert response.status_code == 200
    assert response.json()["data"] == {}
