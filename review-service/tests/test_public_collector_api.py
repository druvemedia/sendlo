"""End-to-end tests for the public collector surface (`/api/v1/r/*`) and a
console happy-path, run against the real app + real Postgres/Redis with the
FastAPI lifespan triggered — same posture as whatsapp-service's
`test_conversations_api.py`.

Seeding uses its own `asyncio.run` loop and disposes the shared `database`
engine before that loop closes; only then is a `TestClient` opened (an
engine connection opened on one loop and checked out again on TestClient's
own loop is rejected outright by asyncpg).
"""

import asyncio
import uuid

from fastapi.testclient import TestClient

from app.api.deps import session_create_rate_limit
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from sendlo_shared.redis import RedisClient, build_rate_limit_dependency
from tests.redis_test_utils import isolated_redis_url
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.services.business_service import BusinessService
from app.services.campaign_service import CampaignService
from app.services.location_service import LocationService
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


def _seed_active_campaign(
    *,
    google_review_url: str = "https://g.page/skyra",
    logo_url: str | None = None,
    welcome_image_url: str | None = None,
) -> str:
    """Returns the campaign's public_token. Real committed rows, unique ids
    per call so concurrent runs don't collide."""

    async def _impl() -> str:
        user_id = uuid.uuid4()
        async with database.session_scope() as session:
            biz_repo = BusinessRepository(session)
            biz = await BusinessService(business_repo=biz_repo).create(
                user_id=user_id, name=f"Skyra {uuid.uuid4().hex[:6]}", niche="Salon"
            )
            if logo_url is not None:
                await biz_repo.update_logo(biz, url=logo_url)
            if welcome_image_url is not None:
                await biz_repo.update_welcome_image(biz, url=welcome_image_url)
            loc = await LocationService(
                business_repo=BusinessRepository(session),
                location_repo=LocationRepository(session),
            ).create(
                user_id=user_id,
                business_id=biz.id,
                name="Vashi",
                google_review_url=google_review_url,
            )
            campaign = await CampaignService(
                settings=get_settings(),
                business_repo=BusinessRepository(session),
                location_repo=LocationRepository(session),
                campaign_repo=CampaignRepository(session),
            ).create(user_id=user_id, location_id=loc.id, name="Reception QR")
            token = campaign.public_token
        await database.dispose()
        return token

    return asyncio.run(_impl())


def test_public_flow_happy_path_high_rating():
    token = _seed_active_campaign()
    with TestClient(app) as client:
        landing = client.get(f"/api/v1/r/{token}")
        assert landing.status_code == 200, landing.text
        body = landing.json()["data"]
        assert body["public_token"] == token
        assert body["campaign_name"] == "Reception QR"
        assert body["business"]["niche"] == "Salon"
        # No branding image uploaded for this seeded business — the field
        # is present (not omitted) and null, never fabricated.
        assert body["business"]["logo_url"] is None
        assert body["business"]["welcome_image_url"] is None


def test_public_landing_surfaces_business_branding_images_when_set():
    logo = "http://localhost/business-images/some-id/logo/abc.webp"
    welcome = "http://localhost/business-images/some-id/welcome/def.webp"
    token = _seed_active_campaign(logo_url=logo, welcome_image_url=welcome)
    with TestClient(app) as client:
        landing = client.get(f"/api/v1/r/{token}")
        assert landing.status_code == 200, landing.text
        business = landing.json()["data"]["business"]
        assert business["logo_url"] == logo
        assert business["welcome_image_url"] == welcome

        started = client.post(f"/api/v1/r/{token}/session")
        assert started.status_code == 200, started.text
        session_token = started.json()["data"]["session_token"]
        assert started.json()["data"]["state"] == "STARTED"

        rated = client.post(
            f"/api/v1/r/{token}/rating",
            json={"session_token": session_token, "rating": 5},
        )
        assert rated.status_code == 200, rated.text
        data = rated.json()["data"]
        assert data["state"] == "RATED"
        assert data["route"] == "GOOGLE"
        assert data["google_review_url"] == "https://g.page/skyra"

        # A second rating for the same session is refused.
        again = client.post(
            f"/api/v1/r/{token}/rating",
            json={"session_token": session_token, "rating": 2},
        )
        assert again.status_code == 409, again.text


def test_low_rating_withholds_google_url():
    token = _seed_active_campaign()
    with TestClient(app) as client:
        session_token = client.post(f"/api/v1/r/{token}/session").json()["data"]["session_token"]
        rated = client.post(
            f"/api/v1/r/{token}/rating", json={"session_token": session_token, "rating": 2}
        )
        data = rated.json()["data"]
        assert data["route"] == "PRIVATE"
        assert data["google_review_url"] is None


def test_unknown_public_token_is_404():
    with TestClient(app) as client:
        assert client.get("/api/v1/r/definitely-not-a-real-token").status_code == 404


def test_rating_requires_a_valid_star_range():
    token = _seed_active_campaign()
    with TestClient(app) as client:
        session_token = client.post(f"/api/v1/r/{token}/session").json()["data"]["session_token"]
        bad = client.post(
            f"/api/v1/r/{token}/rating", json={"session_token": session_token, "rating": 9}
        )
        assert bad.status_code == 422, bad.text


def test_public_session_endpoint_is_ip_rate_limited():
    """Behavioural: the unauthenticated session-create route enforces its
    IP rate limit. Overrides the dependency with a tiny limit against an
    isolated Redis DB and a unique scope, so this neither depends on the
    production limit nor pollutes any other test's counter."""
    token = _seed_active_campaign()
    strict = build_rate_limit_dependency(
        RedisClient(isolated_redis_url()),
        limit=2,
        window_seconds=60,
        scope=f"rl-test-{uuid.uuid4().hex}",
    )
    app.dependency_overrides[session_create_rate_limit] = strict
    try:
        with TestClient(app) as client:
            codes = [client.post(f"/api/v1/r/{token}/session").status_code for _ in range(3)]
    finally:
        app.dependency_overrides.pop(session_create_rate_limit, None)

    assert codes[:2] == [200, 200]
    assert codes[2] == 429


def test_console_business_crud_happy_path():
    user_id = uuid.uuid4()
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/review/businesses",
            json={"name": "Console Co", "niche": "Cafe"},
            headers=_auth_header(user_id),
        )
        assert created.status_code == 200, created.text
        business_id = created.json()["data"]["id"]

        listed = client.get("/api/v1/review/businesses", headers=_auth_header(user_id))
        assert any(b["id"] == business_id for b in listed.json()["data"])

        # A different user cannot see it.
        other = client.get("/api/v1/review/businesses", headers=_auth_header(uuid.uuid4()))
        assert all(b["id"] != business_id for b in other.json()["data"])

        got_by_intruder = client.get(
            f"/api/v1/review/businesses/{business_id}", headers=_auth_header(uuid.uuid4())
        )
        assert got_by_intruder.status_code == 404


def test_console_requires_auth():
    with TestClient(app) as client:
        assert client.get("/api/v1/review/businesses").status_code == 401
