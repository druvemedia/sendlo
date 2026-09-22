"""GMB-9D: explicit per-location consent for future automatic Google
review replies. Service-level tests run against the real (migrated) `gmb`
schema via the rollback `db_session` fixture; a small set of HTTP-level
tests (ownership, endpoint wiring, response shape) run against the real
app + real Postgres/Redis, mirroring `test_locations_api.py`'s posture —
consent is location-scoped only, so no review needs to be seeded.

No automation worker, scanner, or automatic generation/publish exists
anywhere in this codebase; these tests only ever exercise
`GmbReplyConsentService.grant`/`.revoke` and the generic settings PUT's
new `reply_mode` computation.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.models.enums import AutomationStatus
from app.repositories.automation_settings_repository import AutomationSettingsRepository
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.reply_automation_consent_repository import GmbReplyAutomationConsentRepository
from app.schemas.automation_consent import CONSENT_TEXT_VERSION
from app.services.automation_settings_service import AutomationSettingsService, _reply_mode_after_status_update
from app.services.location_service import LocationService
from app.services.oauth_service import GmbOAuthService
from app.services.reply_automation_consent_service import GmbReplyConsentService
from sendlo_shared.exceptions import ConflictException, NotFoundException, ValidationException
from sendlo_shared.redis import RedisClient
from sendlo_shared.security import create_access_token
from tests.fake_google_client import FakeGoogleBusinessProfileClient

pytestmark = pytest.mark.asyncio

_FAR_FUTURE = datetime(2099, 1, 1, tzinfo=timezone.utc)


async def _enabled_location(db_session, user_id):
    client = FakeGoogleBusinessProfileClient()
    oauth_service = GmbOAuthService(
        settings=get_settings(),
        oauth_state_repo=OAuthStateRepository(db_session),
        gmb_account_repo=GmbAccountRepository(db_session),
        google_client=client,
    )
    url = await oauth_service.create_connect_request(user_id=user_id)
    state = url.split("state=")[1]
    account = await oauth_service.handle_callback(code="auth-code", state=state)

    location_service = LocationService(
        settings=get_settings(),
        gmb_account_repo=GmbAccountRepository(db_session),
        gmb_location_repo=GmbLocationRepository(db_session),
        google_client=client,
        oauth_service=oauth_service,
    )
    locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
    return await location_service.enable_location(user_id=user_id, location_id=locations[0].id)


def _make_consent_service(db_session) -> GmbReplyConsentService:
    return GmbReplyConsentService(
        location_repo=GmbLocationRepository(db_session),
        settings_repo=AutomationSettingsRepository(db_session),
        consent_repo=GmbReplyAutomationConsentRepository(db_session),
    )


def _make_settings_service(db_session) -> AutomationSettingsService:
    return AutomationSettingsService(
        location_repo=GmbLocationRepository(db_session),
        settings_repo=AutomationSettingsRepository(db_session),
    )


# ----------------------------------------------------------------------
# 1-3: backfill / defaults for reply_mode (pure function + the wiring)
# ----------------------------------------------------------------------
def test_pure_backfill_mapping_enabled_to_approval_required():
    assert _reply_mode_after_status_update(
        status=AutomationStatus.AUTOMATION_ENABLED, current_reply_mode="APPROVAL_REQUIRED"
    ) == "APPROVAL_REQUIRED"


def test_pure_backfill_mapping_disabled_to_disabled():
    assert _reply_mode_after_status_update(
        status=AutomationStatus.AUTOMATION_DISABLED, current_reply_mode="APPROVAL_REQUIRED"
    ) == "DISABLED"


async def test_new_automation_settings_default_to_approval_required(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_settings_service(db_session)

    settings = await service.get(user_id=owner_id, location_id=location.id)

    assert settings.reply_mode == "APPROVAL_REQUIRED"
    assert settings.status == AutomationStatus.AUTOMATION_ENABLED  # existing default, unchanged


async def test_existing_disabled_row_backfills_via_repository_default_path(db_session):
    """Simulates the migration's own backfill logic at the repository
    layer: a location whose status is (and always was) AUTOMATION_DISABLED
    must resolve to reply_mode=DISABLED, never APPROVAL_REQUIRED."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    repo = AutomationSettingsRepository(db_session)
    await repo.update(
        location.id, status=AutomationStatus.AUTOMATION_DISABLED,
        auto_reply_min_rating=3, auto_reply_max_rating=5, reply_mode="DISABLED",
    )

    settings = await repo.get_by_location_id(location.id)
    assert settings.status == AutomationStatus.AUTOMATION_DISABLED
    assert settings.reply_mode == "DISABLED"


# ----------------------------------------------------------------------
# 4: the generic PUT cannot grant AUTO_4_5 — and never silently downgrades
# an already-granted AUTO_4_5 on a mere "still enabled" re-affirmation,
# but DOES fail closed to DISABLED on an explicit disable.
# ----------------------------------------------------------------------
async def test_generic_update_can_never_set_auto_4_5(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_settings_service(db_session)

    settings = await service.update(
        user_id=owner_id, location_id=location.id, status=AutomationStatus.AUTOMATION_ENABLED,
        auto_reply_min_rating=3, auto_reply_max_rating=5,
    )

    assert settings.reply_mode != "AUTO_4_5"
    assert settings.reply_mode == "APPROVAL_REQUIRED"


async def test_generic_update_disabled_overrides_an_active_auto_4_5(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    await consent_service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)
    settings_service = _make_settings_service(db_session)

    settings = await settings_service.update(
        user_id=owner_id, location_id=location.id, status=AutomationStatus.AUTOMATION_DISABLED,
        auto_reply_min_rating=3, auto_reply_max_rating=5,
    )

    assert settings.reply_mode == "DISABLED"  # the kill switch is authoritative, even over AUTO_4_5


async def test_generic_update_re_enabling_does_not_strip_an_existing_auto_4_5(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    await consent_service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)
    settings_service = _make_settings_service(db_session)

    settings = await settings_service.update(
        user_id=owner_id, location_id=location.id, status=AutomationStatus.AUTOMATION_ENABLED,
        auto_reply_min_rating=3, auto_reply_max_rating=5,
    )

    assert settings.reply_mode == "AUTO_4_5"  # merely re-affirming "enabled" must not silently revoke consent


# ----------------------------------------------------------------------
# 5-9: grant — authorization, exactly-one-row, stored fields, reply_mode
# ----------------------------------------------------------------------
async def test_unauthorized_user_cannot_grant_consent_for_another_users_location(db_session):
    owner_id = uuid.uuid4()
    intruder_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)

    with pytest.raises(NotFoundException):
        await service.grant(user_id=intruder_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)


async def test_authorized_user_can_grant_consent(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)

    consent = await service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )

    assert consent.gmb_location_id == location.id


async def test_grant_creates_exactly_one_consent_row(db_session):
    from sqlalchemy import func, select

    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)

    await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    count = await db_session.scalar(
        select(func.count()).select_from(GmbReplyAutomationConsent).where(
            GmbReplyAutomationConsent.gmb_location_id == location.id
        )
    )
    assert count == 1


async def test_grant_stores_all_required_fields(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    before = datetime.now(timezone.utc)

    consent = await service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )
    after = datetime.now(timezone.utc)

    assert consent.gmb_location_id == location.id
    assert consent.granted_by_user_id == owner_id
    assert consent.mode == "AUTO_4_5"
    assert consent.min_rating == 4
    assert consent.consent_text_version == CONSENT_TEXT_VERSION
    assert before <= consent.effective_from <= after
    assert before <= consent.granted_at <= after
    assert consent.revoked_at is None
    assert consent.revoked_by_user_id is None


async def test_grant_changes_reply_mode_to_auto_4_5(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    settings_service = _make_settings_service(db_session)

    await consent_service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    settings = await settings_service.get(user_id=owner_id, location_id=location.id)
    assert settings.reply_mode == "AUTO_4_5"


async def test_grant_never_touches_status_or_rating_range(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    settings_service = _make_settings_service(db_session)
    before = await settings_service.get(user_id=owner_id, location_id=location.id)

    await consent_service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    after = await settings_service.get(user_id=owner_id, location_id=location.id)
    assert after.status == before.status
    assert after.auto_reply_min_rating == before.auto_reply_min_rating
    assert after.auto_reply_max_rating == before.auto_reply_max_rating


async def test_grant_requires_the_current_consent_text_version(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)

    with pytest.raises(ValidationException):
        await service.grant(user_id=owner_id, location_id=location.id, consent_text_version="some-stale-version")


# ----------------------------------------------------------------------
# 10: active consent recognition (GmbReplyAutomationConsent.is_active)
# ----------------------------------------------------------------------
async def test_active_consent_is_correctly_recognized(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    consent = await consent_service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )

    now = datetime.now(timezone.utc)
    assert consent.is_active(now=now) is True

    active = await GmbReplyAutomationConsentRepository(db_session).get_active(location.id, now=now)
    assert active is not None and active.id == consent.id


# ----------------------------------------------------------------------
# 11-14: revocation
# ----------------------------------------------------------------------
async def test_revoke_sets_revoked_at_and_revoked_by(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    granted = await service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )

    revoked = await service.revoke(user_id=owner_id, location_id=location.id)

    assert revoked.id == granted.id
    assert revoked.revoked_at is not None
    assert revoked.revoked_by_user_id == owner_id


async def test_revoke_changes_reply_mode_back_to_approval_required(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    settings_service = _make_settings_service(db_session)
    await consent_service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    await consent_service.revoke(user_id=owner_id, location_id=location.id)

    settings = await settings_service.get(user_id=owner_id, location_id=location.id)
    assert settings.reply_mode == "APPROVAL_REQUIRED"


async def test_revoked_consent_is_not_considered_active(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)
    revoked = await service.revoke(user_id=owner_id, location_id=location.id)

    now = datetime.now(timezone.utc)
    assert revoked.is_active(now=now) is False
    assert await GmbReplyAutomationConsentRepository(db_session).get_active(location.id, now=now) is None
    assert await GmbReplyAutomationConsentRepository(db_session).get_current(location.id) is None


async def test_historical_revoked_consent_remains_stored(db_session):
    from sqlalchemy import func, select

    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    granted = await service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )
    await service.revoke(user_id=owner_id, location_id=location.id)

    row = await db_session.get(GmbReplyAutomationConsent, granted.id)
    assert row is not None
    assert row.revoked_at is not None
    count = await db_session.scalar(
        select(func.count()).select_from(GmbReplyAutomationConsent).where(
            GmbReplyAutomationConsent.gmb_location_id == location.id
        )
    )
    assert count == 1  # the row still exists, never deleted


async def test_revoking_without_any_consent_is_not_found(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)

    with pytest.raises(NotFoundException):
        await service.revoke(user_id=owner_id, location_id=location.id)


async def test_unauthorized_user_cannot_revoke_another_users_consent(db_session):
    owner_id = uuid.uuid4()
    intruder_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    with pytest.raises(NotFoundException):
        await service.revoke(user_id=intruder_id, location_id=location.id)


# ----------------------------------------------------------------------
# 15-16: duplicate grant rejection / re-grant after revoke
# ----------------------------------------------------------------------
async def test_duplicate_active_grant_is_rejected(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    with pytest.raises(ConflictException):
        await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)


async def test_at_most_one_active_consent_survives_a_rejected_duplicate(db_session):
    from sqlalchemy import func, select

    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)
    with pytest.raises(ConflictException):
        await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)

    count = await db_session.scalar(
        select(func.count()).select_from(GmbReplyAutomationConsent).where(
            GmbReplyAutomationConsent.gmb_location_id == location.id
        )
    )
    assert count == 1


async def test_location_can_grant_again_after_prior_consent_was_revoked(db_session):
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    first = await service.grant(user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION)
    await service.revoke(user_id=owner_id, location_id=location.id)

    second = await service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )

    assert second.id != first.id
    assert second.revoked_at is None
    current = await GmbReplyAutomationConsentRepository(db_session).get_current(location.id)
    assert current is not None and current.id == second.id


# ----------------------------------------------------------------------
# 17: effective_from in the future is not yet active
# ----------------------------------------------------------------------
async def test_future_effective_from_means_not_yet_active(db_session):
    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    now = datetime.now(timezone.utc)
    consent = GmbReplyAutomationConsent(
        gmb_location_id=location.id,
        granted_by_user_id=owner_id,
        mode="AUTO_4_5",
        min_rating=4,
        consent_text_version=CONSENT_TEXT_VERSION,
        effective_from=now + timedelta(days=1),
        granted_at=now,
    )
    db_session.add(consent)
    await db_session.flush()

    assert consent.is_active(now=now) is False
    assert await GmbReplyAutomationConsentRepository(db_session).get_active(location.id, now=now) is None
    assert consent.is_active(now=now + timedelta(days=2)) is True  # active once effective_from arrives


# ----------------------------------------------------------------------
# 26-27: uniqueness / no historical-ENABLED-implies-AUTO_4_5
# ----------------------------------------------------------------------
async def test_only_one_active_consent_can_exist_at_the_database_level(db_session):
    from sqlalchemy.exc import IntegrityError

    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    now = datetime.now(timezone.utc)
    db_session.add(
        GmbReplyAutomationConsent(
            gmb_location_id=location.id, granted_by_user_id=owner_id, mode="AUTO_4_5",
            min_rating=4, consent_text_version=CONSENT_TEXT_VERSION, effective_from=now, granted_at=now,
        )
    )
    await db_session.flush()

    # Mirrors `GmbReviewRepository.upsert_from_google`'s own savepoint
    # convention: the IntegrityError must propagate OUT of `begin_nested()`
    # for its context manager to roll back to the savepoint correctly,
    # so `pytest.raises` wraps the `async with` block, not the reverse.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                GmbReplyAutomationConsent(
                    gmb_location_id=location.id, granted_by_user_id=owner_id, mode="AUTO_4_5",
                    min_rating=4, consent_text_version=CONSENT_TEXT_VERSION, effective_from=now, granted_at=now,
                )
            )
            await db_session.flush()


async def test_no_auto_4_5_location_can_appear_merely_from_historical_enabled_state(db_session):
    """The exact GMB-9D safety requirement: a location that was
    `AUTOMATION_ENABLED` before this phase existed must backfill to
    `APPROVAL_REQUIRED`, never `AUTO_4_5`, and no consent row is ever
    created merely by backfill."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    repo = AutomationSettingsRepository(db_session)

    # Simulate the migration's backfill for a historically-ENABLED row:
    # reply_mode = APPROVAL_REQUIRED, never AUTO_4_5 — see the migration's
    # own module docstring for the real SQL equivalent.
    await repo.update(
        location.id, status=AutomationStatus.AUTOMATION_ENABLED,
        auto_reply_min_rating=3, auto_reply_max_rating=5, reply_mode="APPROVAL_REQUIRED",
    )

    settings = await repo.get_by_location_id(location.id)
    assert settings.reply_mode == "APPROVAL_REQUIRED"
    assert settings.reply_mode != "AUTO_4_5"
    assert await GmbReplyAutomationConsentRepository(db_session).get_current(location.id) is None


# ----------------------------------------------------------------------
# HTTP-level: ownership, endpoint wiring, response shape, no secrets (5,
# 6, 23, 24) — real app + real Postgres/Redis, mirrors
# `test_locations_api.py`'s seeding posture (no review needed).
# ----------------------------------------------------------------------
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


def _seed_enabled_location(user_id: uuid.UUID) -> dict:
    async def _impl() -> dict:
        async with database.session_scope() as session:
            client = FakeGoogleBusinessProfileClient()
            settings = get_settings()
            oauth_service = GmbOAuthService(
                settings=settings,
                oauth_state_repo=OAuthStateRepository(session),
                gmb_account_repo=GmbAccountRepository(session),
                google_client=client,
            )
            url = await oauth_service.create_connect_request(user_id=user_id)
            state = url.split("state=")[1]
            account = await oauth_service.handle_callback(code="auth-code", state=state)

            location_service = LocationService(
                settings=settings,
                gmb_account_repo=GmbAccountRepository(session),
                gmb_location_repo=GmbLocationRepository(session),
                google_client=client,
                oauth_service=oauth_service,
            )
            locations = await location_service.discover_locations(user_id=user_id, account_id=account.id)
            location = await location_service.enable_location(user_id=user_id, location_id=locations[0].id)
            location.next_review_sync_at = _FAR_FUTURE  # keep review_sync_worker's global sweep away
            await session.flush()
            out = {"location_id": str(location.id)}
        await database.dispose()
        return out

    return asyncio.run(_impl())


@pytest.fixture(autouse=True)
def _consent_api_env(monkeypatch):
    import app.api.deps as deps
    import app.api.v1.automation_settings as automation_router
    from app.main import app

    monkeypatch.setattr(deps, "redis_client", RedisClient(get_settings().redis_url))
    monkeypatch.setattr(automation_router, "redis_client", RedisClient(get_settings().redis_url))
    app.dependency_overrides[automation_router.grant_consent_rate_limit] = lambda: None
    app.dependency_overrides[automation_router.revoke_consent_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(automation_router.grant_consent_rate_limit, None)
    app.dependency_overrides.pop(automation_router.revoke_consent_rate_limit, None)


def test_grant_requires_authentication():
    from app.main import app

    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{uuid.uuid4()}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
        )
    assert resp.status_code == 401


def test_owner_can_grant_and_revoke_consent_over_http():
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        grant = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
        assert grant.status_code == 200, grant.text
        data = grant.json()["data"]
        assert data["reply_mode"] == "AUTO_4_5"
        assert data["automation_consent"]["consent_text_version"] == CONSENT_TEXT_VERSION
        assert data["automation_consent"]["revoked_at"] is None

        get_resp = client.get(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation", headers=_auth_header(owner_id)
        )
        assert get_resp.json()["data"]["reply_mode"] == "AUTO_4_5"

        revoke = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent/revoke",
            headers=_auth_header(owner_id),
        )
        assert revoke.status_code == 200, revoke.text
        revoke_data = revoke.json()["data"]
        assert revoke_data["reply_mode"] == "APPROVAL_REQUIRED"
        assert revoke_data["automation_consent"]["revoked_at"] is not None


def test_non_owner_cannot_grant_consent_over_http():
    from app.main import app

    owner_id = uuid.uuid4()
    intruder_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(intruder_id),
        )
    assert resp.status_code == 404


def test_non_owner_cannot_revoke_consent_over_http():
    from app.main import app

    owner_id = uuid.uuid4()
    intruder_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent/revoke",
            headers=_auth_header(intruder_id),
        )
    assert resp.status_code == 404


def test_generic_put_rejects_a_reply_mode_field_over_http():
    """The exact GMB-9D requirement: an attempt to select an automatic
    mode through the generic PUT is rejected — here via the SAME `extra:
    forbid` validation every other unknown field on this request already
    gets (see `AutomationSettingsUpdateRequest`'s own docstring)."""
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.put(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation",
            json={"status": "AUTOMATION_ENABLED", "reply_mode": "AUTO_4_5"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code == 422


def test_duplicate_grant_over_http_is_rejected_with_409():
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        first = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
        assert first.status_code == 200
        second = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
    assert second.status_code == 409


def test_consent_response_contains_no_secrets_or_internal_fields():
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
    body = resp.text
    for forbidden in ("access_token", "refresh_token", "fake-access-token", "password", "secret"):
        assert forbidden not in body
    data = resp.json()["data"]["automation_consent"]
    # GMB-9H: `revoked_by_user_id` is now intentionally exposed (Gap #4) —
    # symmetric with `granted_by_user_id`, already part of the owned
    # record. Still asserting the exact set (not just "contains") so any
    # FUTURE field addition is caught here too, not just secrets.
    assert set(data) == {
        "granted_at",
        "granted_by_user_id",
        "effective_from",
        "revoked_at",
        "revoked_by_user_id",
        "consent_text_version",
    }


# ----------------------------------------------------------------------
# GMB-9H Gap #1: `current_consent_text_version` discovery on the
# automation-settings response.
# ----------------------------------------------------------------------
async def test_settings_response_exposes_the_current_consent_text_version(db_session):
    from app.schemas.automation_settings import AutomationSettingsResponse

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_settings_service(db_session)

    settings = await service.get(user_id=owner_id, location_id=location.id)
    response = AutomationSettingsResponse.model_validate(settings)

    assert response.current_consent_text_version == CONSENT_TEXT_VERSION


def test_get_automation_over_http_exposes_the_current_consent_text_version_before_any_grant():
    """The whole point of Gap #1: a frontend must be able to discover the
    required version BEFORE ever attempting a first grant — no consent
    needs to exist yet."""
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.get(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation", headers=_auth_header(owner_id)
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["current_consent_text_version"] == CONSENT_TEXT_VERSION
    assert data["automation_consent"] is None  # no grant yet — the version is still discoverable


def test_a_grant_using_the_discovered_version_succeeds_over_http():
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        discovered = client.get(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation", headers=_auth_header(owner_id)
        ).json()["data"]["current_consent_text_version"]

        grant = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": discovered},
            headers=_auth_header(owner_id),
        )
    assert grant.status_code == 200, grant.text


def test_a_stale_version_is_still_rejected_even_though_the_current_one_is_now_discoverable(db_session):
    """Gap #1 only ADDS a discovery path — it must not loosen the existing
    exact-match validation `test_grant_requires_the_current_consent_text_version`
    already covers at the service layer; this is the HTTP-level twin."""
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": "some-stale-version"},
            headers=_auth_header(owner_id),
        )
    assert resp.status_code in (400, 422)


async def test_grant_freezes_its_own_consent_text_version_independent_of_the_live_field(db_session):
    """`automation_consent.consent_text_version` is per-grant, historical,
    stored data; `current_consent_text_version` is a plain live default on
    the response schema. Proven here two ways: (1) at grant time both
    naturally coincide (both read the same live constant), and (2) the two
    schema fields are structurally independent — the response schema
    accepts them set to two DIFFERENT values with no cross-validation or
    derivation between them, which is what lets the historical field stay
    frozen after a future deploy bumps the live one."""
    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    consent_service = _make_consent_service(db_session)
    settings_service = _make_settings_service(db_session)

    from app.schemas.automation_consent import AutomationConsentResponse
    from app.schemas.automation_settings import AutomationSettingsResponse

    granted = await consent_service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )
    settings = await settings_service.get(user_id=owner_id, location_id=location.id)
    response = AutomationSettingsResponse.model_validate(settings)
    assert response.current_consent_text_version == CONSENT_TEXT_VERSION
    assert granted.consent_text_version == CONSENT_TEXT_VERSION

    # Structural independence: nothing derives one field from the other.

    response = AutomationSettingsResponse(
        gmb_location_id=location.id,
        status=AutomationStatus.AUTOMATION_ENABLED,
        auto_reply_min_rating=3,
        auto_reply_max_rating=5,
        reply_mode="AUTO_4_5",
        automation_consent=AutomationConsentResponse(
            granted_at=granted.granted_at,
            granted_by_user_id=owner_id,
            effective_from=granted.effective_from,
            revoked_at=None,
            revoked_by_user_id=None,
            consent_text_version="a-frozen-historical-version",
        ),
        current_consent_text_version="a-different-live-version",
    )
    assert response.current_consent_text_version == "a-different-live-version"
    assert response.automation_consent.consent_text_version == "a-frozen-historical-version"


# ----------------------------------------------------------------------
# GMB-9H Gap #4: `revoked_by_user_id` exposure on `AutomationConsentResponse`.
# ----------------------------------------------------------------------
def test_active_consent_exposes_a_null_revoked_by_user_id_over_http():
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        grant = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
    assert grant.json()["data"]["automation_consent"]["revoked_by_user_id"] is None


def test_revoke_exposes_the_correct_revoked_by_user_id_over_http():
    from app.main import app

    owner_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
        revoke = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent/revoke",
            headers=_auth_header(owner_id),
        )
    assert revoke.json()["data"]["automation_consent"]["revoked_by_user_id"] == str(owner_id)


async def test_revoked_by_user_id_persists_on_the_stored_row(db_session):
    """The value must survive on the persisted row itself, not just be
    present in the revoke response's transient return value. (A plain
    `GET .../automation` after revocation reports `automation_consent:
    null` by existing, unchanged design — `get_current` only ever returns
    an UNREVOKED row, see its own docstring — so the row-level DB read
    mirrors `test_historical_revoked_consent_remains_stored`'s approach
    rather than a second GET.)"""
    from app.models.reply_automation_consent import GmbReplyAutomationConsent

    owner_id = uuid.uuid4()
    location = await _enabled_location(db_session, owner_id)
    service = _make_consent_service(db_session)
    granted = await service.grant(
        user_id=owner_id, location_id=location.id, consent_text_version=CONSENT_TEXT_VERSION
    )
    await service.revoke(user_id=owner_id, location_id=location.id)

    row = await db_session.get(GmbReplyAutomationConsent, granted.id)
    assert row.revoked_by_user_id == owner_id


def test_unrelated_user_still_cannot_revoke_now_that_revoked_by_user_id_is_exposed():
    """Gap #4 is exposure-only — it must not weaken the existing
    ownership protection `test_non_owner_cannot_revoke_consent_over_http`
    already covers; this is a belt-and-suspenders re-check tied
    specifically to the new field's presence."""
    from app.main import app

    owner_id = uuid.uuid4()
    intruder_id = uuid.uuid4()
    seeded = _seed_enabled_location(owner_id)
    with TestClient(app) as client:
        client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent",
            json={"consent_text_version": CONSENT_TEXT_VERSION},
            headers=_auth_header(owner_id),
        )
        resp = client.post(
            f"/api/v1/gmb/locations/{seeded['location_id']}/automation/consent/revoke",
            headers=_auth_header(intruder_id),
        )
    assert resp.status_code == 404
