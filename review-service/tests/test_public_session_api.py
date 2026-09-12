"""End-to-end HTTP tests for GAP-6, the universal collector session-state
read (`GET /api/v1/r/{public_token}/session`), against the real app + real
Postgres/Redis. Same seeding posture as the other public-surface test
files (own `asyncio.run` loop, dispose the shared `database` engine before
opening a `TestClient`).

Exercises the ACTUAL state machine end to end — every session state below
is reached through the real service layer (`CollectorService`,
`QuestionnaireService`, `CompletionService`, `ReviewGenerationService`),
never fabricated — then read back through the new public HTTP endpoint.
"""

import asyncio
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.business_repository import BusinessRepository
from app.repositories.campaign_repository import CampaignRepository
from app.repositories.location_repository import LocationRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.business_service import BusinessService
from app.services.campaign_service import CampaignService
from app.services.location_service import LocationService
from app.services.tokens import new_session_token
from sendlo_shared.utils import utcnow
from tests._gap345_helpers import drive_to_private_feedback
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready, seed_google_session
from tests._rc3_helpers import drive_to_questionnaire_completed
from tests._rc4_helpers import drive_to_review_collected
from tests._rc5_helpers import drive_to_review_generated

SESSION = "/api/v1/r/{token}/session"


def _seed_active_campaign() -> str:
    async def _impl() -> str:
        user_id = uuid.uuid4()
        async with database.session_scope() as session:
            biz = await BusinessService(business_repo=BusinessRepository(session)).create(
                user_id=user_id, name=f"Skyra {uuid.uuid4().hex[:6]}", niche="Salon"
            )
            loc = await LocationService(
                business_repo=BusinessRepository(session),
                location_repo=LocationRepository(session),
            ).create(
                user_id=user_id, business_id=biz.id, name="Vashi", google_review_url="https://g.page/skyra"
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


def _seed_full_flow(*, rating: int, stop_after: str) -> dict:
    """Seeds a beauty-salon business with a real published questionnaire
    and drives a real session to `stop_after` via the actual service
    layer. Returns public_token/session_token."""

    async def _impl() -> dict:
        async with database.session_scope() as session:
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
            )
            service_ids = [services["haircut"].id]
            if stop_after == "started":
                rs = await ReviewSessionRepository(session).create(
                    campaign_id=campaign.id,
                    session_token=new_session_token(),
                    expires_at=utcnow() + timedelta(hours=24),
                    device=None,
                    referrer=None,
                    ip_hash=None,
                )
            elif stop_after == "rated":
                rs = await seed_google_session(session, campaign, rating=rating)
            elif stop_after == "questionnaire_completed":
                rs = await drive_to_questionnaire_completed(session, campaign, service_ids=service_ids, rating=rating)
            elif stop_after == "review_collected":
                rs = await drive_to_review_collected(session, campaign, service_ids=service_ids, rating=rating)
            elif stop_after == "review_generated":
                rs = await drive_to_review_generated(session, campaign, service_ids=service_ids)
            elif stop_after == "private_feedback":
                rs = await drive_to_private_feedback(session, campaign, rating=rating)
            else:
                raise ValueError(stop_after)
            out = {"public_token": campaign.public_token, "session_token": rs.session_token}
        await database.dispose()
        return out

    return asyncio.run(_impl())


# ----------------------------------------------------------------------
# 1. Before rating
# ----------------------------------------------------------------------
def test_session_before_rating():
    seed = _seed_full_flow(rating=5, stop_after="started")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["state"] == "STARTED"
        assert data["rating"] is None
        assert data["route"] is None
        assert data["google_review_url"] is None


# ----------------------------------------------------------------------
# 2. After GOOGLE-branch rating
# ----------------------------------------------------------------------
def test_session_after_google_rating():
    seed = _seed_full_flow(rating=5, stop_after="rated")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["state"] == "RATED"
        assert data["rating"] == 5
        assert data["route"] == "GOOGLE"
        assert data["google_review_url"] == "https://g.page/skyra"


def test_session_after_questionnaire_completed():
    seed = _seed_full_flow(rating=5, stop_after="questionnaire_completed")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        data = r.json()["data"]
        assert data["state"] == "QUESTIONNAIRE_COMPLETED"
        assert data["route"] == "GOOGLE"


def test_session_after_review_collected():
    seed = _seed_full_flow(rating=5, stop_after="review_collected")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        data = r.json()["data"]
        assert data["state"] == "REVIEW_COLLECTED"
        assert data["google_review_url"] == "https://g.page/skyra"


def test_session_after_review_generated_is_still_review_collected_state():
    """Generation (RC-4) does not move `review_sessions.state` — it's a
    property of a `generated_reviews` row, not the session (verified
    against `GeneratedReviewStatus`'s own module docstring)."""
    seed = _seed_full_flow(rating=5, stop_after="review_generated")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        data = r.json()["data"]
        assert data["state"] == "REVIEW_COLLECTED"
        # No generated/edited text, no provider/model — GAP-6 is a routing
        # signal only; that detail belongs to `GET .../review`.
        assert set(data.keys()) == {"state", "rating", "route", "google_review_url"}


# ----------------------------------------------------------------------
# 3. After PRIVATE-branch rating
# ----------------------------------------------------------------------
def test_session_after_private_rating():
    seed = _seed_full_flow(rating=2, stop_after="rated")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["state"] == "RATED"
        assert data["rating"] == 2
        assert data["route"] == "PRIVATE"
        # No Google URL on the private branch, even though the campaign has one.
        assert data["google_review_url"] is None


# ----------------------------------------------------------------------
# 4. After private feedback — the exact case the PRIVATE-branch workaround
#    exists for (this is the one GAP-6 is closing).
# ----------------------------------------------------------------------
def test_session_after_private_feedback_submitted():
    seed = _seed_full_flow(rating=1, stop_after="private_feedback")
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        assert data["state"] == "PRIVATE_FEEDBACK_SUBMITTED"
        assert data["route"] == "PRIVATE"
        assert data["rating"] == 1
        # The customer's own words are never echoed back here.
        assert "feedback_text" not in data
        assert "text" not in data


# ----------------------------------------------------------------------
# 5. Terminal / already-submitted (both branches)
# ----------------------------------------------------------------------
def test_session_terminal_states_are_stable_across_repeated_reads():
    seed = _seed_full_flow(rating=1, stop_after="private_feedback")
    with TestClient(app) as client:
        first = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]}).json()["data"]
        second = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]}).json()["data"]
        third = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]}).json()["data"]
        assert first == second == third == {
            "state": "PRIVATE_FEEDBACK_SUBMITTED",
            "rating": 1,
            "route": "PRIVATE",
            "google_review_url": None,
        }


# ----------------------------------------------------------------------
# 6. Expired session
# ----------------------------------------------------------------------
def test_session_expired_is_410():
    seed = _seed_full_flow(rating=5, stop_after="rated")

    async def _expire():
        async with database.session_scope() as session:
            row = await ReviewSessionRepository(session).get_by_token(seed["session_token"])
            row.expires_at = utcnow() - timedelta(minutes=1)
        await database.dispose()

    asyncio.run(_expire())
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        assert r.status_code == 410, r.text


# ----------------------------------------------------------------------
# 7. Inactive campaign
# ----------------------------------------------------------------------
def test_session_inactive_campaign_is_410():
    seed = _seed_full_flow(rating=5, stop_after="rated")

    async def _deactivate():
        async with database.session_scope() as session:
            campaign = await CampaignRepository(session).get_by_public_token(seed["public_token"])
            campaign.is_active = False
        await database.dispose()

    asyncio.run(_deactivate())
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
        assert r.status_code == 410, r.text


# ----------------------------------------------------------------------
# 8. Invalid token
# ----------------------------------------------------------------------
def test_session_unknown_public_token_is_404():
    with TestClient(app) as client:
        r = client.get(SESSION.format(token="definitely-not-a-real-token"), params={"session_token": "x"})
        assert r.status_code == 404


def test_session_unknown_session_token_is_404():
    token = _seed_active_campaign()
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=token), params={"session_token": "not-a-real-session"})
        assert r.status_code == 404


def test_session_missing_query_param_is_422():
    token = _seed_active_campaign()
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=token))
        assert r.status_code == 422


# ----------------------------------------------------------------------
# 9. GET /session never mutates state
# ----------------------------------------------------------------------
def test_session_get_does_not_mutate_state_or_advance_it():
    seed = _seed_full_flow(rating=5, stop_after="rated")
    with TestClient(app) as client:
        for _ in range(5):
            r = client.get(SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]})
            assert r.json()["data"]["state"] == "RATED"

        # A real rating attempt after repeated GETs is still correctly
        # refused (409) — proving GET never silently advanced past RATED
        # nor consumed anything a real transition would need.
        again = client.post(
            f"/api/v1/r/{seed['public_token']}/rating",
            json={"session_token": seed["session_token"], "rating": 3},
        )
        assert again.status_code == 409


# ----------------------------------------------------------------------
# 10. Tenant / cross-campaign isolation
# ----------------------------------------------------------------------
def test_session_token_from_another_campaign_is_404():
    """A session bound to campaign A must not be readable through
    campaign B's public token — same guard `load_flow_session` already
    enforces for every other flow endpoint."""
    seed_a = _seed_full_flow(rating=5, stop_after="rated")
    token_b = _seed_active_campaign()
    with TestClient(app) as client:
        r = client.get(SESSION.format(token=token_b), params={"session_token": seed_a["session_token"]})
        assert r.status_code == 404


# ----------------------------------------------------------------------
# Rate limiting (same convention as the other public routes)
# ----------------------------------------------------------------------
def test_session_read_is_ip_rate_limited():
    from app.api.deps import session_read_rate_limit
    from sendlo_shared.redis import RedisClient, build_rate_limit_dependency
    from tests.redis_test_utils import isolated_redis_url

    seed = _seed_full_flow(rating=5, stop_after="rated")
    strict = build_rate_limit_dependency(
        RedisClient(isolated_redis_url()),
        limit=2,
        window_seconds=60,
        scope=f"rl-session-{uuid.uuid4().hex}",
    )
    app.dependency_overrides[session_read_rate_limit] = strict
    try:
        with TestClient(app) as client:
            codes = [
                client.get(
                    SESSION.format(token=seed["public_token"]), params={"session_token": seed["session_token"]}
                ).status_code
                for _ in range(3)
            ]
    finally:
        app.dependency_overrides.pop(session_read_rate_limit, None)
    assert codes[:2] == [200, 200]
    assert codes[2] == 429
