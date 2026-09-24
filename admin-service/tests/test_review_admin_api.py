"""API-layer tests for `/api/v1/admin/review/*` — proxies to review-service's
real `/api/v1/internal/review/*` over the Docker network (or `localhost` in
CI/local dev — see README), same integration-test pattern as
`test_features_api.py`/`test_plans_api.py`. GAP-1 + GAP-2.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.main import app
from app.repositories.audit_log_repository import AuditLogRepository
from sendlo_shared.security import create_access_token
from tests._helpers import auth_header, create_real_admin


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _admin_audit_entries_for(admin_user_id: uuid.UUID) -> list:
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with session_factory() as session:
        entries, _ = await AuditLogRepository(session).list_page(offset=0, limit=200)
    await engine.dispose()
    return [e for e in entries if e.admin_user_id == admin_user_id]


async def _create_review_business(*, name: str) -> str:
    """Inserts a row directly into review-service's real `review.businesses`
    table — same accepted pattern as `_helpers.create_real_admin` (no public
    endpoint exists to do this without a full creator-JWT signup flow, and
    the model has no FK to auth.users to violate). Never cleaned up
    afterward, same tradeoff as every other test in this codebase."""
    # review-service lives in a different Postgres *schema* than
    # admin-service's own (`review` vs `admin`) but the same instance/database
    # — `settings.database_url` already points at the right host/db, a
    # `SET search_path` picks the right schema for this connection only.
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    business_id = uuid.uuid4()
    async with engine.connect() as conn:
        await conn.execute(text("SET search_path TO review, public"))
        await conn.execute(
            text(
                "INSERT INTO review.businesses (id, user_id, name, is_active, created_at, updated_at) "
                "VALUES (:id, :user_id, :name, true, now(), now())"
            ),
            {"id": business_id, "user_id": uuid.uuid4(), "name": name},
        )
        await conn.commit()
    await engine.dispose()
    return str(business_id)


def _creator_token() -> str:
    """A creator-facing (auth-service-domain) JWT — must never authenticate
    against admin-service's own, separate JWT trust domain. Same construction
    as `test_admin_auth_api.py::test_creator_jwt_is_rejected_by_admin_auth`."""
    return create_access_token(
        subject=str(uuid.uuid4()),
        secret_key="change-me-in-production",
        algorithm="HS256",
        issuer="sendlo",
        audience="sendlo-api",
    )


REVIEW_ROUTES_AND_PERMISSIONS = [
    ("GET", "/api/v1/admin/review/ai/providers", "review_ai.read"),
    ("PUT", "/api/v1/admin/review/ai/providers", "review_ai.manage"),
    # GMB-10D.3: the separate IMAGE provider chain, same permissions.
    ("GET", "/api/v1/admin/review/ai/image-providers", "review_ai.read"),
    ("PUT", "/api/v1/admin/review/ai/image-providers", "review_ai.manage"),
    ("PUT", "/api/v1/admin/review/catalog", "review_catalog.manage"),
    (
        "GET",
        f"/api/v1/admin/review/catalog/services/{uuid.uuid4()}/questionnaire-drafts",
        "review_catalog.read",
    ),
    (
        "POST",
        f"/api/v1/admin/review/catalog/services/{uuid.uuid4()}/questionnaire-drafts",
        "review_catalog.manage",
    ),
    ("GET", "/api/v1/admin/review/catalog/niches", "review_catalog.read"),
    ("GET", f"/api/v1/admin/review/catalog/niches/{uuid.uuid4()}", "review_catalog.read"),
    (
        "GET",
        f"/api/v1/admin/review/catalog/niches/{uuid.uuid4()}/questionnaire-drafts",
        "review_catalog.read",
    ),
    (
        "POST",
        f"/api/v1/admin/review/catalog/niches/{uuid.uuid4()}/questionnaire-drafts",
        "review_catalog.manage",
    ),
    (
        "PUT",
        f"/api/v1/admin/review/businesses/{uuid.uuid4()}/context",
        "review_context.manage",
    ),
]


# --------------------------------------------------------------- Authentication
def test_business_lookup_has_no_route_at_all(client):
    """GAP-1: review-service has no business-list/search endpoint anywhere —
    this admin route is deliberately NOT implemented, not merely gated."""
    _, token = None, _creator_token()  # any auth state — must 404 regardless
    response = client.get("/api/v1/admin/review/businesses", headers=auth_header(token))
    assert response.status_code == 404


@pytest.mark.parametrize("method,path,_perm", REVIEW_ROUTES_AND_PERMISSIONS)
def test_unauthenticated_request_is_rejected(client, method, path, _perm):
    response = client.request(method, path, json={} if method in ("PUT", "POST") else None)
    assert response.status_code == 401


@pytest.mark.parametrize("method,path,_perm", REVIEW_ROUTES_AND_PERMISSIONS)
def test_malformed_token_is_rejected(client, method, path, _perm):
    response = client.request(
        method, path, headers=auth_header("not-a-real-jwt"), json={} if method in ("PUT", "POST") else None
    )
    assert response.status_code == 401


@pytest.mark.parametrize("method,path,_perm", REVIEW_ROUTES_AND_PERMISSIONS)
def test_creator_jwt_is_rejected(client, method, path, _perm):
    """A real business-owner/creator JWT (auth-service domain) must never
    authenticate any Review Collector admin route — a completely separate
    trust domain, verified independently of RBAC."""
    response = client.request(
        method, path, headers=auth_header(_creator_token()), json={} if method in ("PUT", "POST") else None
    )
    assert response.status_code == 401


# ----------------------------------------------------------------- Authorization
@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,required_permission", REVIEW_ROUTES_AND_PERMISSIONS)
async def test_missing_permission_is_forbidden(client, method, path, required_permission):
    # ANALYST holds none of the five review_* codes (see test_rbac_permission_matrix.py).
    _, token = await create_real_admin(roles=["ANALYST"])
    response = client.request(method, path, headers=auth_header(token), json={} if method in ("PUT", "POST") else None)
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_generate_and_list_both_reachable_with_super_admin(client):
    """The read (`review_catalog.read`) and manage (`review_catalog.manage`)
    codes are asserted as independently-enforced, distinct permissions by
    `test_missing_permission_is_forbidden` above (parametrized per route) and
    by `test_rbac_permission_matrix.py` (no role holds one without the
    other except via SUPER_ADMIN's blanket grant). This exercises both
    routes end to end with an admin who legitimately holds both."""
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    service_id = uuid.uuid4()
    list_response = client.get(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts", headers=auth_header(token)
    )
    generate_response = client.post(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts",
        headers=auth_header(token),
        json={},
    )
    # SUPER_ADMIN holds both — both succeed or reach review-service (404 for
    # a random service id is still a pass-through, not a permission failure).
    assert list_response.status_code in (200, 404)
    assert generate_response.status_code in (200, 404, 409)


# -------------------------------------------------------------------- AI providers
@pytest.mark.asyncio
async def test_ai_providers_roundtrip_and_is_audited(client):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])

    get_response = client.get("/api/v1/admin/review/ai/providers", headers=auth_header(token))
    assert get_response.status_code == 200
    assert "providers" in get_response.json()["data"]

    # CONTRACT NOTE (discovered by this test, not visible in the Pydantic
    # request schema alone): `provider` looks like a free 1-16 char string in
    # `AIProviderConfigEntry`, but review-service's service layer further
    # constrains it to the `AIProvider` StrEnum (`OPENAI`/`GEMINI`/`XAI`,
    # `app/models/ai_provider_config.py`) — an arbitrary string 422s with
    # "must be one of [...]". Confirmed live rather than assumed from the
    # schema; admin-service does not re-validate this, it just forwards
    # review-service's own 422 unchanged (see `test_ai_providers_put_rejects_
    # api_key_field` for the analogous extra-field case).
    put_response = client.put(
        "/api/v1/admin/review/ai/providers",
        headers=auth_header(token),
        json={"providers": [{"provider": "OPENAI", "model": "gpt-4o-mini", "enabled": True, "priority": 0}]},
    )
    assert put_response.status_code == 200, put_response.text
    providers = put_response.json()["data"]["providers"]
    assert providers == [{"id": providers[0]["id"], "provider": "OPENAI", "model": "gpt-4o-mini", "enabled": True, "priority": 0}]

    # Persisted — a follow-up GET sees the same chain.
    get_again = client.get("/api/v1/admin/review/ai/providers", headers=auth_header(token))
    assert get_again.json()["data"]["providers"][0]["provider"] == "OPENAI"

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "review.ai_providers.replaced" and e.payload["success"] for e in entries)


@pytest.mark.asyncio
async def test_ai_providers_put_rejects_api_key_field(client):
    """`extra="forbid"` at the admin-service schema layer — an api_key field
    422s before any network call to review-service is even attempted."""
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.put(
        "/api/v1/admin/review/ai/providers",
        headers=auth_header(token),
        json={"providers": [{"provider": "x", "model": "y", "enabled": True, "priority": 0, "api_key": "sk-secret"}]},
    )
    assert response.status_code == 422
    body = response.text
    assert "sk-secret" not in body


# -------------------------------------------------------------------------- Catalog
@pytest.mark.asyncio
async def test_catalog_upsert_creates_niche_and_service_and_is_audited(client):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    slug = f"test-niche-{uuid.uuid4().hex[:8]}"

    response = client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={
            "niche": {"slug": slug, "name": "Test Niche"},
            "services": [{"slug": "consult", "name": "Consultation", "position": 0}],
        },
    )
    assert response.status_code == 200, response.text

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "review.catalog.upserted" and e.target_id == slug and e.payload["success"] for e in entries)


@pytest.mark.asyncio
async def test_catalog_upsert_missing_required_field_is_422(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={"niche": {"slug": "x"}, "services": []},  # niche.name missing, services empty (min_length=1)
    )
    assert response.status_code == 422


# ---------------------------------------------------------- Questionnaire drafts
@pytest.mark.asyncio
async def test_questionnaire_draft_lifecycle_generate_publish(client):
    """Full real lifecycle against review-service's template generator
    (REVIEW_QUESTIONNAIRE_AI_PROVIDER defaults to "template", no external AI
    dependency needed) — generate -> list -> get -> publish, each step
    audited except the two reads."""
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    slug = f"test-niche-{uuid.uuid4().hex[:8]}"
    catalog_response = client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={
            "niche": {"slug": slug, "name": "Test Niche"},
            "services": [{"slug": "consult", "name": "Consultation", "position": 0}],
        },
    )
    # The upsert response shape is a pass-through of review-service's own
    # (unpinned) result — locate the created service id via a second catalog
    # write that reuses the same slug is unnecessary; instead read it back
    # is impossible (no catalog GET — documented gap), so this test instead
    # queries the DB directly for the id, same accepted pattern as
    # `_create_review_business`.
    assert catalog_response.status_code == 200, catalog_response.text

    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn:
        await conn.execute(text("SET search_path TO review, public"))
        row = (
            await conn.execute(
                text("SELECT id FROM review.services WHERE slug = :slug"), {"slug": "consult"}
            )
        ).first()
    await engine.dispose()
    assert row is not None, "catalog upsert should have created the service row"
    service_id = str(row[0])

    generate_response = client.post(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts",
        headers=auth_header(token),
        json={"objective": "keep it short"},
    )
    assert generate_response.status_code == 200, generate_response.text
    draft = generate_response.json()["data"]
    assert draft["status"] == "DRAFT"
    assert draft["generated_by"] == "AI"
    assert draft["business_id"] is None  # global template, not owner-scoped
    version_id = draft["id"]

    list_response = client.get(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts", headers=auth_header(token)
    )
    assert list_response.status_code == 200
    assert any(d["id"] == version_id for d in list_response.json()["data"]["drafts"])

    get_response = client.get(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}",
        headers=auth_header(token),
    )
    assert get_response.status_code == 200
    assert get_response.json()["data"]["question_count"] >= 1

    publish_response = client.post(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/publish",
        headers=auth_header(token),
    )
    assert publish_response.status_code == 200, publish_response.text
    assert publish_response.json()["data"]["status"] == "PUBLISHED"

    # Once published, it drops out of the DRAFT-only list (verified backend
    # contract — same rule the owner console relies on).
    list_after = client.get(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts", headers=auth_header(token)
    )
    assert not any(d["id"] == version_id for d in list_after.json()["data"]["drafts"])

    # Publishing a non-DRAFT version again is a real 409, not a generic 500/502.
    republish_response = client.post(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/publish",
        headers=auth_header(token),
    )
    assert republish_response.status_code == 409

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "review.questionnaire.generated" and e.payload["success"] for e in entries)
    assert any(
        e.action == "review.questionnaire.published" and e.target_id == version_id and e.payload["success"]
        for e in entries
    )
    # The failed republish is captured too — audit trail survives rejection.
    assert any(
        e.action == "review.questionnaire.published" and e.target_id == version_id and not e.payload["success"]
        for e in entries
    )


@pytest.mark.asyncio
async def test_discard_a_draft(client):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    slug = f"test-niche-{uuid.uuid4().hex[:8]}"
    client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={"niche": {"slug": slug, "name": "Test Niche"}, "services": [{"slug": "svc2", "name": "Service Two"}]},
    )
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn:
        await conn.execute(text("SET search_path TO review, public"))
        row = (await conn.execute(text("SELECT id FROM review.services WHERE slug = 'svc2'"))).first()
    await engine.dispose()
    service_id = str(row[0])

    generate_response = client.post(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts",
        headers=auth_header(token),
        json={},
    )
    version_id = generate_response.json()["data"]["id"]

    discard_response = client.post(
        f"/api/v1/admin/review/catalog/services/{service_id}/questionnaire-drafts/{version_id}/discard",
        headers=auth_header(token),
    )
    assert discard_response.status_code == 200
    assert discard_response.json()["data"]["status"] == "ARCHIVED"

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(e.action == "review.questionnaire.discarded" and e.payload["success"] for e in entries)


@pytest.mark.asyncio
async def test_questionnaire_draft_not_found_is_404_not_502(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.get(
        f"/api/v1/admin/review/catalog/services/{uuid.uuid4()}/questionnaire-drafts/{uuid.uuid4()}",
        headers=auth_header(token),
    )
    assert response.status_code == 404


# --------------------------------------------------------- RC-8: niche catalog read
@pytest.mark.asyncio
async def test_list_niches_includes_a_freshly_upserted_one(client):
    """RC-8 closes the 'this screen always starts blank' gap: unlike the
    catalog PUT, this round-trips through a real GET."""
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    slug = f"test-niche-{uuid.uuid4().hex[:8]}"
    upsert = client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={
            "niche": {"slug": slug, "name": "Test Niche"},
            "services": [{"slug": "a", "name": "A"}, {"slug": "b", "name": "B"}],
        },
    )
    assert upsert.status_code == 200, upsert.text
    niche_id = upsert.json()["data"]["niche"]["id"]

    listing = client.get("/api/v1/admin/review/catalog/niches", headers=auth_header(token))
    assert listing.status_code == 200
    row = next(n for n in listing.json()["data"]["niches"] if n["id"] == niche_id)
    assert row["slug"] == slug
    assert row["service_count"] == 2
    assert row["has_combined_questionnaire"] is False

    detail = client.get(f"/api/v1/admin/review/catalog/niches/{niche_id}", headers=auth_header(token))
    assert detail.status_code == 200
    assert {s["slug"] for s in detail.json()["data"]["services"]} == {"a", "b"}
    assert detail.json()["data"]["combined_questionnaire"] is None


@pytest.mark.asyncio
async def test_get_unknown_niche_is_404_not_502(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.get(f"/api/v1/admin/review/catalog/niches/{uuid.uuid4()}", headers=auth_header(token))
    assert response.status_code == 404


# --------------------------------------------------- RC-8: niche combined drafts
@pytest.mark.asyncio
async def test_niche_questionnaire_draft_lifecycle_generate_publish(client):
    """The niche-level sibling of `test_questionnaire_draft_lifecycle_generate_publish`
    — same audit + lifecycle contract, addressed by `niche_id` (readily
    available from the upsert response, unlike a service id) instead of
    `service_id`. Also confirms the published combined questionnaire is
    exactly THREE questions with no 4th "Anything you'd like to add?"
    question, per the locked product decision (RC-10)."""
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    slug = f"test-niche-{uuid.uuid4().hex[:8]}"
    catalog_response = client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={
            "niche": {"slug": slug, "name": "Test Niche"},
            "services": [{"slug": "consult", "name": "Consultation"}, {"slug": "install", "name": "Installation"}],
        },
    )
    assert catalog_response.status_code == 200, catalog_response.text
    niche_id = catalog_response.json()["data"]["niche"]["id"]

    generate_response = client.post(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts",
        headers=auth_header(token),
        json={"objective": "keep it short"},
    )
    assert generate_response.status_code == 200, generate_response.text
    draft = generate_response.json()["data"]
    assert draft["status"] == "DRAFT"
    assert draft["generated_by"] == "AI"
    assert draft["business_id"] is None  # the niche's global template
    assert draft["question_count"] == 3  # RC-10: combined questionnaire is exactly 3 questions
    # RC-10: no 4th "Anything you'd like to add?" question — the
    # Collector's separate final "your words" step covers that instead.
    assert not any(q["prompt"] == "Anything you'd like to add?" for q in draft["questions"])
    version_id = draft["id"]

    list_response = client.get(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts", headers=auth_header(token)
    )
    assert list_response.status_code == 200
    assert any(d["id"] == version_id for d in list_response.json()["data"]["drafts"])

    get_response = client.get(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}",
        headers=auth_header(token),
    )
    assert get_response.status_code == 200
    assert get_response.json()["data"]["question_count"] == 3

    publish_response = client.post(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/publish",
        headers=auth_header(token),
    )
    assert publish_response.status_code == 200, publish_response.text
    assert publish_response.json()["data"]["status"] == "PUBLISHED"

    # The niche detail GET now reports it live.
    detail = client.get(f"/api/v1/admin/review/catalog/niches/{niche_id}", headers=auth_header(token))
    combined = detail.json()["data"]["combined_questionnaire"]
    assert combined is not None
    assert combined["status"] == "PUBLISHED"
    assert combined["version_id"] == version_id

    # Discard-after-publish is a real 409 (only a DRAFT can be discarded).
    discard_after_publish = client.post(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/discard",
        headers=auth_header(token),
    )
    assert discard_after_publish.status_code == 409

    entries = await _admin_audit_entries_for(admin_user.id)
    assert any(
        e.action == "review.niche_questionnaire.generated" and e.target_id == niche_id and e.payload["success"]
        for e in entries
    )
    assert any(
        e.action == "review.niche_questionnaire.published"
        and e.target_id == version_id
        and e.payload["success"]
        for e in entries
    )


@pytest.mark.asyncio
async def test_discard_a_niche_draft(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    slug = f"test-niche-{uuid.uuid4().hex[:8]}"
    catalog_response = client.put(
        "/api/v1/admin/review/catalog",
        headers=auth_header(token),
        json={"niche": {"slug": slug, "name": "Test Niche"}, "services": [{"slug": "svc3", "name": "Service Three"}]},
    )
    niche_id = catalog_response.json()["data"]["niche"]["id"]

    generate_response = client.post(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts",
        headers=auth_header(token),
        json={},
    )
    version_id = generate_response.json()["data"]["id"]

    discard_response = client.post(
        f"/api/v1/admin/review/catalog/niches/{niche_id}/questionnaire-drafts/{version_id}/discard",
        headers=auth_header(token),
    )
    assert discard_response.status_code == 200
    assert discard_response.json()["data"]["status"] == "ARCHIVED"


@pytest.mark.asyncio
async def test_niche_questionnaire_draft_not_found_is_404_not_502(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.get(
        f"/api/v1/admin/review/catalog/niches/{uuid.uuid4()}/questionnaire-drafts/{uuid.uuid4()}",
        headers=auth_header(token),
    )
    assert response.status_code == 404


# ------------------------------------------------------------------ Business context
@pytest.mark.asyncio
async def test_business_context_set_for_real_business_is_audited_without_content(client):
    admin_user, token = await create_real_admin(roles=["SUPER_ADMIN"])
    business_id = await _create_review_business(name="Audit Test Business")

    response = client.put(
        f"/api/v1/admin/review/businesses/{business_id}/context",
        headers=auth_header(token),
        json={"brand_tone": "warm and concise", "additional_instructions": "never mention competitors by name"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["source"] == "SUPER_ADMIN"
    assert data["created_by_admin_id"] == str(admin_user.id)
    assert data["brand_tone"] == "warm and concise"

    entries = await _admin_audit_entries_for(admin_user.id)
    matching = [e for e in entries if e.action == "review.business_context.updated" and e.target_id == business_id]
    assert matching, "expected an audit entry for the context update"
    payload = matching[0].payload
    assert payload["success"] is True
    assert set(payload["changed_fields"]) == {"brand_tone", "additional_instructions"}
    # The actual sensitive text must never appear anywhere in the audit payload.
    assert "warm and concise" not in str(payload)
    assert "never mention competitors" not in str(payload)


@pytest.mark.asyncio
async def test_business_context_unknown_business_is_404(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    response = client.put(
        f"/api/v1/admin/review/businesses/{uuid.uuid4()}/context",
        headers=auth_header(token),
        json={"brand_tone": "x"},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_business_context_rejects_unknown_field(client):
    _, token = await create_real_admin(roles=["SUPER_ADMIN"])
    business_id = await _create_review_business(name="Reject Extra Field")
    response = client.put(
        f"/api/v1/admin/review/businesses/{business_id}/context",
        headers=auth_header(token),
        json={"brand_tone": "x", "not_a_real_field": "should 422"},
    )
    assert response.status_code == 422
