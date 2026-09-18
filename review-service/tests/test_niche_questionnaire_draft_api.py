"""HTTP tests for the RC-8/RC-9/RC-10 niche-level COMBINED questionnaire
surface (internal admin only — RC-9 removed the owner/console variant) —
the API wiring on top of the already-tested `QuestionnaireDraftService`
niche methods (see `test_niche_questionnaire_draft_service.py`).

Also doubles as the end-to-end acceptance proof for the product's locked
invariant: a Super Admin creates a brand-new, unrelated niche purely
through this generic API (no code change), publishes a combined
questionnaire of EXACTLY 3 questions (RC-10: no 4th "Anything you'd like
to add?" question — the Collector's separate final "your words" step
already covers that), a business owner enables it via the ordinary
console API (no questionnaire action of any kind), a customer selects 3
experience options, and gets exactly 3 questions while all 3 selections
still reach the session record.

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


def test_admin_generic_niche_end_to_end_multi_selection_stays_three_questions():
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
        assert d["questions"] and len(d["questions"]) == 3
        # RC-10: no 4th question — the Collector's separate final "your
        # words" step covers "anything you'd like to add" instead.
        assert not any(q["prompt"] == "Anything you'd like to add?" for q in d["questions"])
        version_id = d["id"]

        pub = client.post(f"{base}/{version_id}/publish", headers=_admin())
        assert pub.status_code == 200, pub.text

        detail_after = client.get(f"/api/v1/internal/review/catalog/niches/{niche_id}", headers=_admin())
        combined = detail_after.json()["data"]["combined_questionnaire"]
        assert combined is not None
        assert combined["status"] == "PUBLISHED"
        assert len(combined["questions"]) == 3

        # Business owner side: pick the niche, enable all 3 experience
        # options, go live — the ordinary console flow, no questionnaire
        # configuration required (RC-9: owners cannot generate/publish a
        # niche questionnaire at all, see `test_owner_cannot_reach_the_removed_niche_questionnaire_endpoints`).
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
        # Invariant: N selected = N stored, but exactly 3 questions.
        assert len(summary["services"]) == 3
        assert {s["id"] for s in summary["services"]} == set(service_ids.values())
        assert summary["question_count"] == 3
        assert len(summary["questions"]) == 3
        assert not any(q["prompt"] == "Anything you'd like to add?" for q in summary["questions"])

        q = client.get(
            f"/api/v1/r/{public_token}/questionnaire", params={"session_token": session_token}
        )
        assert len(q.json()["data"]["questions"]) == 3
        assert len(q.json()["data"]["services"]) == 3  # all 3 selections still visible here


def test_owner_cannot_reach_the_removed_niche_questionnaire_endpoints():
    """RC-9: business owners have no niche-questionnaire generation surface
    at all — the RC-8 owner endpoints are gone, not merely gated. This is
    the "no remaining frontend/backend references are broken" check: the
    route must 404 (no route), never 401/403 (a route that exists but is
    denied) and never 500."""
    niche_slug = _unique_slug("bespoke-tailoring")
    owner_id = uuid.uuid4()

    with TestClient(app) as client:
        upsert = client.put(
            "/api/v1/internal/review/catalog",
            json={
                "niche": {"slug": niche_slug, "name": "Bespoke Tailoring"},
                "services": [{"slug": "fitting", "name": "Fitting"}],
            },
            headers=_admin(),
        )
        assert upsert.status_code == 200, upsert.text
        niche_id = upsert.json()["data"]["niche"]["id"]
        business_id = _create_business_with_niche(
            client, user_id=owner_id, name="Savile & Co", niche_id=niche_id
        )

        removed_base = f"/api/v1/review/businesses/{business_id}/questionnaire-drafts"
        assert client.post(removed_base, json={}, headers=_auth(owner_id)).status_code == 404
        assert client.get(removed_base, headers=_auth(owner_id)).status_code == 404
        assert (
            client.get(f"/api/v1/review/businesses/{business_id}/questionnaire", headers=_auth(owner_id)).status_code
            == 404
        )

        # The legacy PER-SERVICE owner override route is a different path
        # and must be completely unaffected by the niche-route removal.
        service_id = upsert.json()["data"]["services"][0]["id"]
        legacy_base = f"/api/v1/review/businesses/{business_id}/services/{service_id}/questionnaire-drafts"
        legacy = client.get(legacy_base, headers=_auth(owner_id))
        assert legacy.status_code == 200, legacy.text
