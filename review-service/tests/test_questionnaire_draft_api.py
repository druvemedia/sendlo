"""HTTP tests for the RC-2 AI questionnaire-draft surface (console +
internal) and the guarantee that the AI generator is NEVER invoked in the
public customer flow.
"""

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.repositories.business_context_repository import BusinessContextRepository
from app.repositories.business_repository import BusinessRepository
from app.repositories.review_session_repository import ReviewSessionRepository
from app.services.ai.providers import template_generator
from app.services.business_context_service import BusinessContextService
from app.services.tokens import new_session_token
from sendlo_shared.security import create_access_token
from sendlo_shared.utils import utcnow
from tests._rc2_helpers import seed_beauty_salon, seed_business_ready


def _auth(user_id: uuid.UUID) -> dict:
    s = get_settings()
    return {
        "Authorization": "Bearer "
        + create_access_token(
            subject=str(user_id),
            secret_key=s.jwt_secret_key,
            algorithm=s.jwt_algorithm,
            session_id=str(uuid.uuid4()),
            issuer=s.jwt_issuer,
            audience=s.jwt_audience,
        )
    }


def _admin() -> dict:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "admin-1",
    }


def _seed() -> dict:
    async def _impl() -> dict:
        from datetime import timedelta

        from app.models.enums import ReviewRoute

        async with database.session_scope() as session:
            niche, services = await seed_beauty_salon(session)
            biz, loc, campaign = await seed_business_ready(
                session, niche_id=niche.id, enabled_service_ids=[services["haircut"].id]
            )
            await BusinessContextService(
                business_repo=BusinessRepository(session),
                context_repo=BusinessContextRepository(session),
            ).create_owner_version(
                user_id=biz.user_id,
                business_id=biz.id,
                content={"brand_tone": "warm", "emphasize": ["precision", "the stylist"]},
            )
            repo = ReviewSessionRepository(session)
            rs = await repo.create(
                campaign_id=campaign.id,
                session_token=new_session_token(),
                expires_at=utcnow() + timedelta(hours=24),
                device=None,
                referrer=None,
                ip_hash=None,
            )
            await repo.apply_rating(rs, rating=5, route=ReviewRoute.GOOGLE, rated_at=utcnow())
            out = {
                "user_id": str(biz.user_id),
                "business_id": str(biz.id),
                "haircut_id": str(services["haircut"].id),
                "nails_id": str(services["nails"].id),
                "public_token": campaign.public_token,
                "session_token": rs.session_token,
            }
        await database.dispose()
        return out

    return asyncio.run(_impl())


def test_owner_generate_review_publish_flow():
    seed = _seed()
    uid = uuid.UUID(seed["user_id"])
    base = f"/api/v1/review/businesses/{seed['business_id']}/services/{seed['haircut_id']}/questionnaire-drafts"
    with TestClient(app) as client:
        assert client.post(base, json={}).status_code == 401  # needs JWT

        gen = client.post(base, json={"objective": "capture the styling experience"}, headers=_auth(uid))
        assert gen.status_code == 200, gen.text
        d = gen.json()["data"]
        assert d["status"] == "DRAFT" and d["generated_by"] == "AI"
        assert d["generation_provider"] == "template"
        assert d["questions"], "draft should have questions"
        version_id = d["id"]

        listing = client.get(base, headers=_auth(uid))
        assert [x["id"] for x in listing.json()["data"]["drafts"]] == [version_id]

        got = client.get(f"{base}/{version_id}", headers=_auth(uid))
        assert got.status_code == 200
        assert any("Haircut" in q["prompt"] for q in got.json()["data"]["questions"])

        # An intruder can't see or publish it.
        assert client.get(f"{base}/{version_id}", headers=_auth(uuid.uuid4())).status_code == 404
        assert (
            client.post(f"{base}/{version_id}/publish", headers=_auth(uuid.uuid4())).status_code == 404
        )

        pub = client.post(f"{base}/{version_id}/publish", headers=_auth(uid))
        assert pub.status_code == 200, pub.text
        assert pub.json()["data"]["status"] == "PUBLISHED"

    # After publish, this campaign's questionnaire is the AI-drafted one.
    with TestClient(app) as client:
        client.post(
            f"/api/v1/r/{seed['public_token']}/services",
            json={"session_token": seed["session_token"], "service_ids": [seed["haircut_id"]]},
        )
        q = client.get(
            f"/api/v1/r/{seed['public_token']}/questionnaire",
            params={"session_token": seed["session_token"]},
        )
        prompts = [x["prompt"] for x in q.json()["data"]["questions"]]
        assert any("How would you rate your Haircut experience?" == p for p in prompts)


def test_internal_global_draft_requires_credential():
    seed = _seed()
    base = f"/api/v1/internal/review/catalog/services/{seed['nails_id']}/questionnaire-drafts"
    with TestClient(app) as client:
        assert client.post(base, json={"context": {}}).status_code == 401
        gen = client.post(base, json={"objective": "nails", "context": {"brand_tone": "precise"}}, headers=_admin())
        assert gen.status_code == 200, gen.text
        vid = gen.json()["data"]["id"]
        assert gen.json()["data"]["generated_by"] == "AI"
        pub = client.post(f"{base}/{vid}/publish", headers=_admin())
        assert pub.status_code == 200, pub.text


def test_ai_generator_is_never_called_during_the_public_flow(monkeypatch):
    seed = _seed()
    calls = {"n": 0}
    real = template_generator.TemplateQuestionnaireGenerator.generate

    async def _counting(self, inputs):
        calls["n"] += 1
        return await real(self, inputs)

    monkeypatch.setattr(
        template_generator.TemplateQuestionnaireGenerator, "generate", _counting
    )

    with TestClient(app) as client:
        t, st = seed["public_token"], seed["session_token"]
        assert client.get(f"/api/v1/r/{t}/services").status_code == 200
        assert (
            client.post(
                f"/api/v1/r/{t}/services",
                json={"session_token": st, "service_ids": [seed["haircut_id"]]},
            ).status_code
            == 200
        )
        q = client.get(f"/api/v1/r/{t}/questionnaire", params={"session_token": st})
        answers = [
            {"question_id": item["id"], "option_ids": [item["options"][0]["id"]]}
            if item["kind"] != "TEXT"
            else {"question_id": item["id"], "text": "great"}
            for item in q.json()["data"]["questions"]
            if item["is_required"]
        ]
        assert (
            client.post(
                f"/api/v1/r/{t}/answers", json={"session_token": st, "answers": answers}
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/r/{t}/questionnaire/complete", json={"session_token": st}
            ).status_code
            == 200
        )

    assert calls["n"] == 0, "the questionnaire generator must never run in the customer flow"
