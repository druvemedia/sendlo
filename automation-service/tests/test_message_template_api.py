"""API-layer tests for `/api/v1/message-templates/*`, run against the real
app (real Postgres) with the FastAPI lifespan triggered. Unlike `/automation`,
these routes are NOT capability-gated (see `app/api/router.py`) — a plain
JWT is enough, no Redis capability-cache seeding needed.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from sendlo_shared.security import create_access_token


def _auth_header(user_id: uuid.UUID | None = None) -> dict[str, str]:
    settings = get_settings()
    user_id = user_id or uuid.uuid4()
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
    payload = {"name": "Free PDF", "content": "Here's your {{keyword}} link: {{link}}"}
    payload.update(overrides)
    return payload


def test_create_requires_authentication(client):
    response = client.post("/api/v1/message-templates", json=_create_payload())
    assert response.status_code == 401


def test_create_and_get(client):
    headers = _auth_header()
    create_response = client.post(
        "/api/v1/message-templates", json=_create_payload(), headers=headers
    )
    assert create_response.status_code == 201
    data = create_response.json()["data"]
    assert data["name"] == "Free PDF"
    assert data["variables"] == ["keyword", "link"]
    template_id = data["id"]

    get_response = client.get(f"/api/v1/message-templates/{template_id}", headers=headers)
    assert get_response.status_code == 200
    assert get_response.json()["data"]["content"] == "Here's your {{keyword}} link: {{link}}"


def test_create_rejects_unknown_variable(client):
    response = client.post(
        "/api/v1/message-templates",
        json=_create_payload(content="Hi {{first_name}}"),
        headers=_auth_header(),
    )
    assert response.status_code == 422


def test_create_rejects_empty_name(client):
    response = client.post(
        "/api/v1/message-templates", json=_create_payload(name=""), headers=_auth_header()
    )
    assert response.status_code == 422


def test_list_only_returns_own_templates(client):
    user_a_headers = _auth_header()
    user_b_headers = _auth_header()

    client.post("/api/v1/message-templates", json=_create_payload(), headers=user_a_headers)
    client.post("/api/v1/message-templates", json=_create_payload(), headers=user_b_headers)

    list_response = client.get("/api/v1/message-templates", headers=user_a_headers)
    assert list_response.status_code == 200
    assert len(list_response.json()["data"]) == 1


def test_cannot_get_another_users_template(client):
    owner_headers = _auth_header()
    create_response = client.post(
        "/api/v1/message-templates", json=_create_payload(), headers=owner_headers
    )
    template_id = create_response.json()["data"]["id"]

    other_headers = _auth_header()
    response = client.get(f"/api/v1/message-templates/{template_id}", headers=other_headers)
    assert response.status_code == 404


def test_update_partial_field(client):
    headers = _auth_header()
    create_response = client.post(
        "/api/v1/message-templates", json=_create_payload(), headers=headers
    )
    template_id = create_response.json()["data"]["id"]

    update_response = client.patch(
        f"/api/v1/message-templates/{template_id}", json={"name": "Renamed"}, headers=headers
    )
    assert update_response.status_code == 200
    assert update_response.json()["data"]["name"] == "Renamed"
    assert update_response.json()["data"]["content"] == "Here's your {{keyword}} link: {{link}}"


def test_delete_is_soft_and_hides_from_get(client):
    headers = _auth_header()
    create_response = client.post(
        "/api/v1/message-templates", json=_create_payload(), headers=headers
    )
    template_id = create_response.json()["data"]["id"]

    delete_response = client.delete(f"/api/v1/message-templates/{template_id}", headers=headers)
    assert delete_response.status_code == 200

    get_response = client.get(f"/api/v1/message-templates/{template_id}", headers=headers)
    assert get_response.status_code == 404
