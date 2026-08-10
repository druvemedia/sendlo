"""API-layer tests for `/api/v1/accounts/{id}/media*` and `/api/v1/media/{id}`,
run against the real app. The Meta Graph API boundary is swapped for
`FakeInstagramGraphClient` via `app.dependency_overrides` — same pattern as
`test_oauth_api.py`.
"""

import uuid

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_media_sync_service, get_oauth_service
from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.media_sync_service import MediaSyncService
from app.services.oauth_service import InstagramOAuthService
from sendlo_shared.security import create_access_token
from tests.fake_graph_client import FakeInstagramGraphClient


def _auth_header() -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(uuid.uuid4()),
        secret_key=settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()),
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _override_graph_client():
    # `platform_media_id` has a real, table-wide unique constraint
    # (mirroring Meta's actual globally unique media ids) — this test uses
    # a real, committed DB (TestClient -> real app -> real DB, not the
    # rollback-isolated `db_session` fixture), so a flat literal like
    # "media-1" here would collide with any other test file using the same
    # literal (confirmed: this happened the first time this fixture used one).
    media_id = f"media-{uuid.uuid4().hex[:10]}"
    # `FakeInstagramGraphClient()`'s default `instagram_user_id` is a fixed
    # literal shared by every other test file's default construction — since
    # OAuth connect is correctly idempotent (upserts the same account row
    # for a given instagram_user_id), reusing that default here would mean
    # every test run's synced media accumulates under the exact same
    # long-lived account, making `total ==` count assertions flaky across
    # runs. A fresh random id gives this fixture its own isolated account.
    fake_graph_client = FakeInstagramGraphClient(instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}")
    fake_graph_client.media_pages = [
        {
            "data": [
                {
                    "id": media_id,
                    "caption": "hello",
                    "media_type": "IMAGE",
                    "media_product_type": "FEED",
                    "media_url": f"https://example.com/{media_id}.jpg",
                    "permalink": f"https://instagram.com/p/{media_id}",
                    "timestamp": "2026-07-29T14:54:45+0000",
                    "like_count": 5,
                    "comments_count": 1,
                }
            ],
            "paging": {},
        }
    ]
    fake_graph_client.expected_media_id = media_id

    def override_oauth(db: AsyncSession = Depends(get_db)) -> InstagramOAuthService:
        return InstagramOAuthService(
            settings=get_settings(),
            oauth_state_repo=OAuthStateRepository(db),
            instagram_account_repo=InstagramAccountRepository(db),
            graph_client=fake_graph_client,
            event_publisher=None,
        )

    def override_media(db: AsyncSession = Depends(get_db)) -> MediaSyncService:
        return MediaSyncService(
            account_repo=InstagramAccountRepository(db),
            media_repo=CreatorMediaRepository(db),
            graph_client=fake_graph_client,
        )

    app.dependency_overrides[get_oauth_service] = override_oauth
    app.dependency_overrides[get_media_sync_service] = override_media
    yield fake_graph_client
    app.dependency_overrides.pop(get_oauth_service, None)
    app.dependency_overrides.pop(get_media_sync_service, None)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _connect_account(client, headers) -> str:
    """/oauth/callback now redirects (302) instead of returning the account
    JSON directly — fetch the connected account back via GET /accounts,
    same as the frontend would after seeing the redirect land."""
    connect_response = client.post("/api/v1/oauth/connect", headers=headers)
    state = connect_response.json()["data"]["authorization_url"].split("state=")[1]
    client.get(
        "/api/v1/oauth/callback",
        params={"code": "test-code", "state": state},
        follow_redirects=False,
    )
    accounts = client.get("/api/v1/accounts", headers=headers).json()["data"]
    return accounts[-1]["id"]


def test_sync_media_requires_authentication(client):
    response = client.post(f"/api/v1/accounts/{uuid.uuid4()}/media/sync")
    assert response.status_code == 401


def test_sync_then_list_then_get_media(client, _override_graph_client):
    headers = _auth_header()
    account_id = _connect_account(client, headers)

    sync_response = client.post(f"/api/v1/accounts/{account_id}/media/sync", headers=headers)
    assert sync_response.status_code == 200
    assert sync_response.json()["data"]["synced_count"] == 1

    list_response = client.get(f"/api/v1/accounts/{account_id}/media", headers=headers)
    assert list_response.status_code == 200
    list_data = list_response.json()["data"]
    assert list_data["total"] == 1
    media_id = list_data["items"][0]["id"]

    get_response = client.get(f"/api/v1/media/{media_id}", headers=headers)
    assert get_response.status_code == 200
    assert get_response.json()["data"]["platform_media_id"] == _override_graph_client.expected_media_id
    assert get_response.json()["data"]["caption"] == "hello"


def test_sync_media_rejects_other_users_account(client):
    owner_headers = _auth_header()
    account_id = _connect_account(client, owner_headers)

    other_headers = _auth_header()
    response = client.post(f"/api/v1/accounts/{account_id}/media/sync", headers=other_headers)

    assert response.status_code == 404
