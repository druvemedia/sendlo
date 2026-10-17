"""POST-MGMT-2: discard / restore a post, over HTTP against the real app,
Postgres and Redis (Google is the fake client, the AI generator a fixed fake —
the same posture as `test_gmb_post_schedule_api`).

Rules under test: only an unpublished post (GENERATED / EDITED / APPROVED /
PUBLISH_FAILED) can be discarded; PUBLISH_UNKNOWN must be reconciled first;
PUBLISHED / UNPUBLISHED keep their history. A discarded row is kept, leaves
every list view except "discarded", cancels its active schedule, gives up its
series slot, and refuses every action but restore. Restore returns it to review
(GENERATED/EDITED) — never approved, scheduled or published.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings

from app.api.v1.posts import post_discard_rate_limit
from app.main import app
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.models.gmb_post_series import GmbPostSeriesOccurrence
from tests.series_test_utils import insert_occurrence, insert_series
from tests.test_gmb_post_schedule_api import _approved, _env, _schedule, fake_client  # noqa: F401 - fixtures
from tests.test_gmb_post_publish_api import _auth_header, _seed_enabled_location


_SERIES: list[uuid.UUID] = []


@pytest.fixture(autouse=True)
def _no_discard_limit():
    app.dependency_overrides[post_discard_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(post_discard_rate_limit, None)
    if _SERIES:
        # An ACTIVE series left behind would be materialized by the GLOBAL series worker in a later test file.
        from sqlalchemy import delete

        from app.models.gmb_post_series import GmbPostSeries

        async def fn(session):
            await session.execute(delete(GmbPostSeriesOccurrence).where(GmbPostSeriesOccurrence.series_id.in_(_SERIES)))
            await session.execute(delete(GmbPostSeries).where(GmbPostSeries.id.in_(_SERIES)))
        _with_session(fn)
        _SERIES.clear()


def _post(client, owner, post_id, action):
    return client.post(f"/api/v1/gmb/posts/{post_id}/{action}", headers=_auth_header(owner))


def _get(client, owner, post_id):
    return client.get(f"/api/v1/gmb/posts/{post_id}", headers=_auth_header(owner)).json()["data"]


def _view_ids(client, owner, location_id, view):
    resp = client.get(f"/api/v1/gmb/locations/{location_id}/posts?status={view}&page_size=100", headers=_auth_header(owner))
    return {item["id"] for item in resp.json()["data"]}


def _generate(client, owner, location_id) -> str:
    resp = client.post(
        f"/api/v1/gmb/locations/{location_id}/posts/generate", json={"post_type": "UPDATE", "topic": "x"},
        headers=_auth_header(owner),
    )
    return resp.json()["data"]["id"]


def _with_session(fn):
    """Runs `fn(session)` on its OWN engine and event loop — safe while a
    TestClient (which owns the app's shared engine) is open."""
    async def _impl():
        engine = create_async_engine(get_settings().database_url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                result = await fn(session)
                await session.commit()
                return result
        finally:
            await engine.dispose()
    return asyncio.run(_impl())


def _set(post_id: str, **values) -> None:
    async def fn(session):
        await session.execute(update(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id == uuid.UUID(post_id)).values(**values))
    _with_session(fn)


def _occurrence_for(owner: uuid.UUID, location_id: str, post_id: str, status: str) -> str:
    async def fn(session):
        series = await insert_series(session, SimpleNamespace(location_id=uuid.UUID(location_id), owner_id=owner))
        _SERIES.append(series.id)
        occ = await insert_occurrence(session, series, date.today(), status=status, post_id=uuid.UUID(post_id))
        return str(occ.id)
    return _with_session(fn)


def _occurrence(occ_id: str) -> tuple[str, str | None]:
    async def fn(session):
        row = await session.get(GmbPostSeriesOccurrence, uuid.UUID(occ_id))
        return (row.status, row.failure_reason)
    return _with_session(fn)


# ---------------------------------------------------------------- transitions
@pytest.mark.parametrize("start", ["GENERATED", "EDITED", "APPROVED", "PUBLISH_FAILED"])
def test_unpublished_posts_can_be_discarded_and_the_row_is_kept(start, fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        _set(post_id, workflow_status=start, edited_body="Owner text" if start == "EDITED" else None)
        resp = _post(client, owner, post_id, "discard")
        assert resp.status_code == 200
        assert resp.json()["data"]["workflow_status"] == "DISCARDED"
        kept = _get(client, owner, post_id)
    assert kept["workflow_status"] == "DISCARDED" and kept["body"]  # still stored, text intact


@pytest.mark.parametrize("start", ["PUBLISHED", "UNPUBLISHED", "PUBLISH_UNKNOWN"])
def test_posts_live_or_uncertain_on_google_cannot_be_discarded(start, fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        _set(post_id, workflow_status=start, published_at=None if start == "PUBLISH_UNKNOWN" else datetime(2026, 9, 1, 10, tzinfo=timezone.utc))
        resp = _post(client, owner, post_id, "discard")
        after = _get(client, owner, post_id)
    assert resp.status_code == 409
    assert after["workflow_status"] == start
    if start != "PUBLISH_UNKNOWN":
        assert after["published_at"] is not None  # publication history untouched


def test_a_discarded_post_refuses_edit_approve_and_publish(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        assert _post(client, owner, post_id, "discard").status_code == 200
        edit = client.put(f"/api/v1/gmb/posts/{post_id}", json={"body": "A fresh new body for the post"}, headers=_auth_header(owner))
        approve = _post(client, owner, post_id, "approve")
        publish = _post(client, owner, post_id, "publish")
        again = _post(client, owner, post_id, "discard")
        after = _get(client, owner, post_id)
    assert (edit.status_code, approve.status_code, publish.status_code, again.status_code) == (409, 409, 409, 409)
    assert after["workflow_status"] == "DISCARDED"


@pytest.mark.parametrize("edited, expected", [(False, "GENERATED"), (True, "EDITED")])
def test_restore_returns_to_review_and_never_approves_or_publishes(edited, expected, fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        _set(post_id, workflow_status="APPROVED", edited_body="Owner text" if edited else None,
             google_post_resource_id="accounts/1/locations/2/localPosts/3")
        assert _post(client, owner, post_id, "discard").status_code == 200
        resp = _post(client, owner, post_id, "restore")
        restored = resp.json()["data"]
        not_discarded = _post(client, owner, post_id, "restore")
    assert resp.status_code == 200
    assert restored["workflow_status"] == expected
    assert restored["published_at"] is None and restored["schedule"] is None
    assert not_discarded.status_code == 409  # only a discarded post can be restored
    assert fake_client.create_local_post_calls == 0  # nothing was sent to Google


def test_a_restored_post_must_be_approved_again_before_publishing(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        _set(post_id, workflow_status="APPROVED")
        _post(client, owner, post_id, "discard")
        _post(client, owner, post_id, "restore")
        publish = _post(client, owner, post_id, "publish")
    assert publish.status_code == 409


# ---------------------------------------------------------------- views
def test_discarded_posts_leave_every_view_but_discarded(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        kept = _generate(client, owner, loc)
        gone = _generate(client, owner, loc)
        _post(client, owner, gone, "discard")
        views = {v: _view_ids(client, owner, loc, v) for v in ("all", "drafts", "pending", "discarded")}
        legacy = client.get(f"/api/v1/gmb/locations/{loc}/posts?page_size=100", headers=_auth_header(owner)).json()["data"]
    assert gone in views["discarded"] and kept not in views["discarded"]
    assert gone not in views["all"] and gone not in views["drafts"] and kept in views["drafts"]
    assert gone in {p["id"] for p in legacy}  # the unfiltered legacy list still returns every row


# ---------------------------------------------------------------- authorization
def test_only_the_owner_can_discard_or_restore(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    stranger = uuid.uuid4()
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        assert _post(client, stranger, post_id, "discard").status_code == 404
        assert _get(client, owner, post_id)["workflow_status"] == "GENERATED"
        _post(client, owner, post_id, "discard")
        assert _post(client, stranger, post_id, "restore").status_code == 404
        assert _get(client, owner, post_id)["workflow_status"] == "DISCARDED"
        assert client.post(f"/api/v1/gmb/posts/{post_id}/discard").status_code == 401


# ---------------------------------------------------------------- schedule + series
def test_discarding_a_scheduled_post_cancels_its_schedule(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _loc = _approved(client, fake_client, owner)
        assert _schedule(client, owner, post_id).status_code in (200, 201)
        assert _get(client, owner, post_id)["schedule"]["status"] == "SCHEDULED"
        resp = _post(client, owner, post_id, "discard")
    assert resp.status_code == 200
    assert resp.json()["data"]["schedule"] is None  # the cancelled schedule is no longer exposed


@pytest.mark.parametrize("occ_status", ["AWAITING_APPROVAL"])
def test_a_discarded_series_draft_gives_up_its_slot(occ_status, fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        occ_id = _occurrence_for(owner, loc, post_id, occ_status)
        assert _post(client, owner, post_id, "discard").status_code == 200
    assert _occurrence(occ_id) == ("SKIPPED", "OWNER_SKIPPED")


def test_an_ended_series_occurrence_is_left_alone(fake_client):
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner, fake_client)["location_id"]
    with TestClient(app) as client:
        post_id = _generate(client, owner, loc)
        occ_id = _occurrence_for(owner, loc, post_id, "EXPIRED")
        assert _post(client, owner, post_id, "discard").status_code == 200
    assert _occurrence(occ_id)[0] == "EXPIRED"


def test_a_post_its_schedule_is_publishing_right_now_cannot_be_discarded(fake_client):
    from app.models.gmb_post_schedule import GmbPostSchedule

    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, _loc = _approved(client, fake_client, owner)
        assert _schedule(client, owner, post_id).status_code in (200, 201)

        async def claim(session):  # what the worker's claim does: SCHEDULED -> PUBLISHING
            await session.execute(update(GmbPostSchedule).where(GmbPostSchedule.post_id == uuid.UUID(post_id)).values(status="PUBLISHING"))
        _with_session(claim)

        try:
            resp = _post(client, owner, post_id, "discard")
            after = _get(client, owner, post_id)
        finally:
            # Never leave a PUBLISHING schedule behind: the schedule worker's GLOBAL stale-claim
            # recovery would pick it up in a later test file.
            async def release(session):
                await session.execute(update(GmbPostSchedule).where(GmbPostSchedule.post_id == uuid.UUID(post_id)).values(status="CANCELLED"))
            _with_session(release)
    assert resp.status_code == 409
    assert "cannot be discarded" in resp.json()["message"]
    assert after["workflow_status"] == "APPROVED"  # nothing changed



# ---------------------------------------------------------------- POST-MGMT-3: edit after publish
def test_editing_a_published_post_keeps_it_in_published_history_and_undiscardable(fake_client):
    owner = uuid.uuid4()
    with TestClient(app) as client:
        post_id, loc = _approved(client, fake_client, owner)
        published = _post(client, owner, post_id, "publish").json()["data"]
        assert published["workflow_status"] == "PUBLISHED"
        edited = client.put(
            f"/api/v1/gmb/posts/{post_id}", json={"body": "A new version of the post text"}, headers=_auth_header(owner)
        ).json()["data"]
        in_published = _view_ids(client, owner, loc, "published")
        in_drafts = _view_ids(client, owner, loc, "drafts")
        discard = _post(client, owner, post_id, "discard")
        after = _get(client, owner, post_id)
    assert edited["workflow_status"] == "EDITED"
    assert edited["published_at"] == published["published_at"]  # the original publication time is kept
    assert post_id in in_published and post_id in in_drafts
    assert discard.status_code == 409  # its earlier version is live on Google: never hidden by a discard
    assert after["workflow_status"] == "EDITED" and after["published_at"] == published["published_at"]
