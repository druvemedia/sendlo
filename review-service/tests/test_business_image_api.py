"""End-to-end tests for `/api/v1/review/businesses/{id}/logo` and
`/welcome-image` — run against the real app + real Postgres/Redis/MinIO,
same posture as `test_public_collector_api.py` and auth-service's
`test_auth_api.py` avatar-upload tests (the real-MinIO integration test
for this pipeline; `test_business_image_service.py` covers the pipeline
itself against a fake in-memory storage, and
`test_business_service_images.py` covers service-layer ownership/
replacement semantics against the real DB).
"""

import io
import uuid

from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import get_settings
from app.main import app
from sendlo_shared.security import create_access_token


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


def _png_bytes(color=(255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (60, 60), color=color).save(buffer, format="PNG")
    return buffer.getvalue()


def _create_business(client: TestClient, headers: dict[str, str]) -> str:
    resp = client.post("/api/v1/review/businesses", json={"name": "Luxe Salon"}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


def test_owner_can_upload_and_replace_their_business_logo():
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)
    with TestClient(app) as client:
        business_id = _create_business(client, headers)

        first = client.post(
            f"/api/v1/review/businesses/{business_id}/logo",
            headers=headers,
            files={"file": ("logo.png", _png_bytes(), "image/png")},
        )
        assert first.status_code == 200, first.text
        first_url = first.json()["data"]["logo_url"]
        assert first_url is not None
        assert first_url.endswith(".webp")
        assert f"/{business_id}/logo/" in first_url

        get_resp = client.get(f"/api/v1/review/businesses/{business_id}", headers=headers)
        assert get_resp.json()["data"]["logo_url"] == first_url

        second = client.post(
            f"/api/v1/review/businesses/{business_id}/logo",
            headers=headers,
            files={"file": ("logo2.png", _png_bytes(color=(0, 255, 0)), "image/png")},
        )
        assert second.status_code == 200, second.text
        second_url = second.json()["data"]["logo_url"]
        # Every replacement is a brand-new object key — never overwritten.
        assert second_url != first_url


def test_owner_can_upload_their_business_welcome_image():
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)
    with TestClient(app) as client:
        business_id = _create_business(client, headers)

        resp = client.post(
            f"/api/v1/review/businesses/{business_id}/welcome-image",
            headers=headers,
            files={"file": ("banner.png", _png_bytes(), "image/png")},
        )
        assert resp.status_code == 200, resp.text
        url = resp.json()["data"]["welcome_image_url"]
        assert url is not None
        assert f"/{business_id}/welcome/" in url


def test_owner_cannot_upload_another_owners_business_logo():
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    with TestClient(app) as client:
        business_id = _create_business(client, _auth_header(owner_a))

        resp = client.post(
            f"/api/v1/review/businesses/{business_id}/logo",
            headers=_auth_header(owner_b),
            files={"file": ("logo.png", _png_bytes(), "image/png")},
        )
        assert resp.status_code == 404, resp.text


def test_owner_cannot_delete_another_owners_business_welcome_image():
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    with TestClient(app) as client:
        business_id = _create_business(client, _auth_header(owner_a))
        client.post(
            f"/api/v1/review/businesses/{business_id}/welcome-image",
            headers=_auth_header(owner_a),
            files={"file": ("banner.png", _png_bytes(), "image/png")},
        )

        resp = client.delete(
            f"/api/v1/review/businesses/{business_id}/welcome-image",
            headers=_auth_header(owner_b),
        )
        assert resp.status_code == 404, resp.text


def test_upload_requires_authentication():
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/review/businesses/{uuid.uuid4()}/logo",
            files={"file": ("logo.png", _png_bytes(), "image/png")},
        )
        assert resp.status_code == 401


def test_upload_rejects_non_image_content():
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)
    with TestClient(app) as client:
        business_id = _create_business(client, headers)

        resp = client.post(
            f"/api/v1/review/businesses/{business_id}/logo",
            headers=headers,
            files={"file": ("not-an-image.txt", b"hello world", "text/plain")},
        )
        assert resp.status_code == 422, resp.text


def test_upload_rejects_oversized_file():
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)
    with TestClient(app) as client:
        business_id = _create_business(client, headers)
        settings = get_settings()
        oversized = b"\x89PNG\r\n\x1a\n" + b"0" * (settings.business_image_max_bytes + 1)

        resp = client.post(
            f"/api/v1/review/businesses/{business_id}/welcome-image",
            headers=headers,
            files={"file": ("huge.png", oversized, "image/png")},
        )
        assert resp.status_code == 422, resp.text


def test_delete_logo_clears_the_url():
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)
    with TestClient(app) as client:
        business_id = _create_business(client, headers)
        client.post(
            f"/api/v1/review/businesses/{business_id}/logo",
            headers=headers,
            files={"file": ("logo.png", _png_bytes(), "image/png")},
        )

        resp = client.delete(f"/api/v1/review/businesses/{business_id}/logo", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["logo_url"] is None

        get_resp = client.get(f"/api/v1/review/businesses/{business_id}", headers=headers)
        assert get_resp.json()["data"]["logo_url"] is None


def test_business_response_includes_null_image_fields_when_unset():
    user_id = uuid.uuid4()
    headers = _auth_header(user_id)
    with TestClient(app) as client:
        business_id = _create_business(client, headers)
        resp = client.get(f"/api/v1/review/businesses/{business_id}", headers=headers)
        data = resp.json()["data"]
        assert data["logo_url"] is None
        assert data["welcome_image_url"] is None
