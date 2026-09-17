"""HTTP tests for the RC-8 niche-level COMBINED questionnaire surface
(internal admin + console owner) — the new API wiring this phase adds on
top of the already-tested `QuestionnaireDraftService` niche methods
(see `test_niche_questionnaire_draft_service.py`).

Also doubles as the end-to-end acceptance proof for the product's locked
invariant: a Super Admin creates a brand-new, unrelated niche purely
through this generic API (no code change), publishes ONE combined
question, a business owner enables it via the ordinary console API, a
customer selects 3 experience options, and gets exactly 1 question while
all 3 selections still reach the session record.

Everything here goes through the actual HTTP surface end to end (catalog
upsert, business/location/campaign creation, service adoption, the public
collector flow) inside a single `TestClient` context per phase — mixing
raw `asyncio.run()` DB access with an open `TestClient` binds two
different event loops to the same DB engine and breaks, so this
deliberately drives setup through the console API instead of reusing the
`_rc2_helpers` (those are for the `db_session`-fixture-based service-layer
tests, a different execution model).
"""

import uuid

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from sendlo_shared.security import create_access_token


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


def _unique_slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _create_business_with_niche(client: TestClient, *, user_id: uuid.UUID, name: str, niche_id: str) -> str:
    resp = client.post(
        "/api/v1/review/businesses",
        json={"name": name, "niche_id": niche_id},
        headers=_auth(user_id),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


def _create_active_campaign(client: TestClient, *, user_id: uuid.UUID, business_id: str) -> str:
    loc = client.post(
        f"/api/v1/review/businesses/{business_id}/locations",
        json={"name": "HQ", "google_review_url": "https://g.page/test-business"},
        headers=_auth(user_id),
    )
    assert loc.status_code == 200, loc.text
    location_id = loc.json()["data"]["id"]

    camp = client.post(
        f"/api/v1/review/locations/{location_id}/campaigns",
        json={"name": "Front desk"},
        headers=_auth(user_id),
    )
    assert camp.status_code == 200, camp.text
    return camp.json()["data"]["public_token"]


def _enable_services(client: TestClient, *, user_id: uuid.UUID, business_id: str, service_ids: list[str]) -> None:
    resp = client.put(
        f"/api/v1/review/businesses/{business_id}/services",
        json={"enabled_service_ids": service_ids},
        headers=_auth(user_id),
    )
    assert resp.status_code == 200, resp.text


def _start_session_and_rate(client: TestClient, *, public_token: str, rating: int = 5) -> str:
    started = client.post(f"/api/v1/r/{public_token}/session", json={})
    assert started.status_code == 200, started.text
    session_token = started.json()["data"]["session_token"]
    rated = client.post(
        f"/api/v1/r/{public_token}/rating", json={"session_token": session_token, "rating": rating}
    )
    assert rated.status_code == 200, rated.text
    return session_token


def test_admin_generic_niche_end_to_end_multi_selection_stays_one_question():
    """Solar Panel Installation: a completely unseen niche, created purely
    through the generic catalog + niche-questionnaire-draft API. No code
    anywhere branches on this niche's name."""
    niche_slug = _unique_slug("solar-installation")
    owner_id = uuid.uuid4()

    with TestClient(app) as client:
        upsert = client.put(
            "/api/v1/internal/review/catalog",
            json={
                "niche": {"slug": niche_slug, "name": "Solar Panel Installation"},
                "services": [
                    {"slug": "installation", "name": "Installation"},
                    {"slug": "consultation", "name": "Consultation"},
                    {"slug": "support", "name": "Support"},
                ],
            },
            headers=_admin(),
        )
        assert upsert.status_code == 200, upsert.text
        niche_id = upsert.json()["data"]["niche"]["id"]
        service_ids = {s["slug"]: s["id"] for s in upsert.json()["data"]["services"]}

        # Super Admin catalog read (closes the "always starts blank" gap).
        listing = client.get("/api/v1/internal/review/catalog/niches", headers=_admin())
        assert listing.status_code == 200
        row = next(n for n in listing.json()["data"]["niches"] if n["id"] == niche_id)
        assert row["service_count"] == 3
        assert row["has_combined_questionnaire"] is False

        detail = client.get(f"/api/v1/internal/review/catalog/niches/{niche_id}", headers=_admin())
        assert detail.status_code == 200
        assert detail.json()["data"]["combined_questionnaire"] is None

        base = f"/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts"
        gen = client.post(base, json={"objective": "keep it upbeat"}, headers=_admin())
        assert gen.status_code == 200, gen.text
        d = gen.json()["data"]
        assert d["questions"] and len(d["questions"]) == 1
        version_id = d["id"]

        pub = client.post(f"{base}/{version_id}/publish", headers=_admin())
        assert pub.status_code == 200, pub.text

        detail_after = client.get(f"/api/v1/internal/review/catalog/niches/{niche_id}", headers=_admin())
        combined = detail_after.json()["data"]["combined_questionnaire"]
        assert combined is not None
        assert combined["status"] == "PUBLISHED"
        assert len(combined["questions"]) == 1

        # Business owner side: pick the niche, enable all 3 experience
        # options, go live — the ordinary console flow, no questionnaire
        # configuration required.
        business_id = _create_business_with_niche(
            client, user_id=owner_id, name="Sunrise Solar", niche_id=niche_id
        )
        public_token = _create_active_campaign(client, user_id=owner_id, business_id=business_id)
        _enable_services(client, user_id=owner_id, business_id=business_id, service_ids=list(service_ids.values()))

        # Customer flow: select all 3.
        session_token = _start_session_and_rate(client, public_token=public_token)
        select = client.post(
            f"/api/v1/r/{public_token}/services",
            json={"session_token": session_token, "service_ids": list(service_ids.values())},
        )
        assert select.status_code == 200, select.text
        summary = select.json()["data"]
        # Invariant: N selected = N stored, but exactly 1 question.
        assert len(summary["services"]) == 3
        assert {s["id"] for s in summary["services"]} == set(service_ids.values())
        assert summary["question_count"] == 1
        assert len(summary["questions"]) == 1

        q = client.get(
            f"/api/v1/r/{public_token}/questionnaire", params={"session_token": session_token}
        )
        assert len(q.json()["data"]["questions"]) == 1
        assert len(q.json()["data"]["services"]) == 3  # all 3 selections still visible here


def test_console_owner_can_override_the_niche_combined_questionnaire():
    """The 'coexistence' path: an owner overrides their niche's combined
    question for their business only, without touching the niche global."""
    niche_slug = _unique_slug("bespoke-tailoring")
    owner_id = uuid.uuid4()

    with TestClient(app) as client:
        upsert = client.put(
            "/api/v1/internal/review/catalog",
            json={
                "niche": {"slug": niche_slug, "name": "Bespoke Tailoring"},
                "services": [{"slug": "fitting", "name": "Fitting"}, {"slug": "alterations", "name": "Alterations"}],
            },
            headers=_admin(),
        )
        assert upsert.status_code == 200, upsert.text
        niche_id = upsert.json()["data"]["niche"]["id"]
        base_admin = f"/api/v1/internal/review/catalog/niches/{niche_id}/questionnaire-drafts"
        gen = client.post(base_admin, json={}, headers=_admin())
        assert gen.status_code == 200, gen.text
        pub = client.post(f"{base_admin}/{gen.json()['data']['id']}/publish", headers=_admin())
        assert pub.status_code == 200, pub.text

        business_id = _create_business_with_niche(
            client, user_id=owner_id, name="Savile & Co", niche_id=niche_id
        )

        base = f"/api/v1/review/businesses/{business_id}/questionnaire-drafts"
        assert client.post(base, json={}).status_code == 401  # needs JWT

        # Before any override: the owner's "live questionnaire" preview
        # reports the niche's global template, honestly.
        before = client.get(
            f"/api/v1/review/businesses/{business_id}/questionnaire", headers=_auth(owner_id)
        )
        assert before.status_code == 200
        assert before.json()["data"]["is_business_override"] is False

        gen_owner = client.post(base, json={"objective": "very formal tone"}, headers=_auth(owner_id))
        assert gen_owner.status_code == 200, gen_owner.text
        version_id = gen_owner.json()["data"]["id"]

        pub_owner = client.post(f"{base}/{version_id}/publish", headers=_auth(owner_id))
        assert pub_owner.status_code == 200, pub_owner.text

        after = client.get(
            f"/api/v1/review/businesses/{business_id}/questionnaire", headers=_auth(owner_id)
        )
        assert after.status_code == 200
        assert after.json()["data"]["is_business_override"] is True

        # The niche's own global template is untouched by the override.
        niche_detail = client.get(f"/api/v1/internal/review/catalog/niches/{niche_id}", headers=_admin())
        assert niche_detail.json()["data"]["combined_questionnaire"]["version_id"] == gen.json()["data"]["id"]
