"""API-level tests for Milestone 10's capability gate on `/api/v1/automation/*`,
run against the real app (real Postgres/Redis) with the FastAPI lifespan
triggered. Seeds Redis directly with controlled `CapabilityCacheEntry`/
`InstagramStatusCacheEntry` values (fast, deterministic) rather than driving
the full auth event pipeline for every gating-logic case — that pipeline is
covered separately by `test_capability_cache_consumer.py`.
"""

import uuid

import pytest
import redis as sync_redis
from fastapi.testclient import TestClient

from app.api.deps import get_current_user_id, require_capability
from app.core.config import get_settings
from app.core.redis import redis_client
from app.main import app
from sendlo_shared.cache import capability_cache_key, instagram_status_cache_key
from sendlo_shared.capabilities import build_capability_dependency
from sendlo_shared.security import create_access_token


@pytest.fixture(autouse=True)
def _flush_redis():
    sync_redis.Redis.from_url(get_settings().redis_url).flushdb()
    yield


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


def _seed_capability(user_id: uuid.UUID, *, email_verified=True, phone_verified=True, has_credential=True) -> None:
    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.set(
        capability_cache_key(str(user_id)),
        f'{{"email_verified": {str(email_verified).lower()}, '
        f'"phone_verified": {str(phone_verified).lower()}, '
        f'"has_credential": {str(has_credential).lower()}}}',
    )


def _seed_instagram(user_id: uuid.UUID, *, connected=True, token_expired=False) -> None:
    client = sync_redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
    client.set(
        instagram_status_cache_key(str(user_id)),
        f'{{"connected": {str(connected).lower()}, "token_expired": {str(token_expired).lower()}}}',
    )


def _payload() -> dict:
    return {
        "instagram_account_id": str(uuid.uuid4()),
        "keyword": "link",
        "match_type": "CONTAINS",
        "message_template": "hi",
        "priority": 0,
    }


def test_no_capability_cache_at_all_denies_email_not_verified(client):
    user_id = uuid.uuid4()
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "EMAIL_NOT_VERIFIED"


def test_email_verified_only_denies_phone_not_verified(client):
    user_id = uuid.uuid4()
    _seed_capability(user_id, email_verified=True, phone_verified=False, has_credential=False)
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "PHONE_NOT_VERIFIED"


def test_email_and_phone_verified_denies_password_not_set(client):
    user_id = uuid.uuid4()
    _seed_capability(user_id, email_verified=True, phone_verified=True, has_credential=False)
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "PASSWORD_NOT_SET"


def test_fully_verified_but_no_instagram_cache_denies_instagram_not_connected(client):
    user_id = uuid.uuid4()
    _seed_capability(user_id)
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "INSTAGRAM_NOT_CONNECTED"


def test_instagram_disconnected_denies_instagram_not_connected(client):
    user_id = uuid.uuid4()
    _seed_capability(user_id)
    _seed_instagram(user_id, connected=False)
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "INSTAGRAM_NOT_CONNECTED"


def test_instagram_token_expired_denies_reconnect_required(client):
    user_id = uuid.uuid4()
    _seed_capability(user_id)
    _seed_instagram(user_id, connected=True, token_expired=True)
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 403
    assert response.json()["errors"][0]["code"] == "INSTAGRAM_RECONNECT_REQUIRED"


def test_fully_satisfied_allows_request(client):
    user_id = uuid.uuid4()
    _seed_capability(user_id)
    _seed_instagram(user_id)
    response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
    assert response.status_code == 201


def test_require_instagram_connection_false_skips_instagram_check(client):
    """Verifies the `REQUIRE_INSTAGRAM_CONNECTION` wiring itself (not just
    `build_capability_dependency`'s logic, already covered at the shared-lib
    unit level) — `require_capability` is built once, at import time, with
    the setting baked in, so exercising the toggle here means substituting
    a differently-configured instance via `app.dependency_overrides` rather
    than mutating settings after the fact.
    """
    user_id = uuid.uuid4()
    _seed_capability(user_id)  # account-level facts satisfied, no Instagram cache entry at all

    permissive_capability = build_capability_dependency(
        get_current_user_id=get_current_user_id, redis_client=redis_client, require_instagram=False
    )
    app.dependency_overrides[require_capability] = permissive_capability
    try:
        response = client.post("/api/v1/automation", json=_payload(), headers=_auth_header(user_id))
        assert response.status_code == 201
    finally:
        app.dependency_overrides.pop(require_capability, None)


def test_all_five_automation_endpoints_are_gated(client):
    """The gate is applied once at the router-include level — confirm it
    actually covers create/list/get/update/delete, not just create.
    """
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)

    assert client.post("/api/v1/automation", json=_payload(), headers=headers).status_code == 403
    assert client.get("/api/v1/automation", headers=headers).status_code == 403
    assert client.get(f"/api/v1/automation/{uuid.uuid4()}", headers=headers).status_code == 403
    assert client.patch(f"/api/v1/automation/{uuid.uuid4()}", json={"priority": 1}, headers=headers).status_code == 403
    assert client.delete(f"/api/v1/automation/{uuid.uuid4()}", headers=headers).status_code == 403
