"""POST-MGMT-1: the owner-facing views of `GET /gmb/locations/{id}/posts?status=`.

Production (2026-10-15, read-only): 45 of 109 post rows were FAILED AI
generation attempts — no text, no workflow state — listed as empty "drafts",
and the list was ordered by creation date only, burying published posts. With
a view, the list holds only usable posts (generation SUCCEEDED, non-blank
text), split by workflow state, and Published/Removed are ordered by
publication date. Without `status`, the original contract is unchanged.
Real app + real Postgres; rows seeded through the repository with real commits.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.db.session import database
from app.main import app
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from app.models.gmb_post_generation_attempt import GmbPostGenerationAttempt
from app.repositories.gmb_post_generation_attempt_repository import (
    GmbPostGenerationAttemptRepository,
    POST_LIST_VIEWS,
)
from tests.test_gmb_post_api import _auth_header, _post_api_env, _seed_enabled_location  # noqa: F401 - autouse fixture

_T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
_SEEDED: list[uuid.UUID] = []


@pytest.fixture(autouse=True)
def _delete_seeded_rows():
    """Removes every post (and audit) row this file seeded. They carry worker-visible state — e.g. the
    `image_pending` row is a PENDING image job — and the GLOBAL image/series workers would otherwise pick
    them up in later test files (this is what made `test_empty_scan_is_a_clean_no_op` order-dependent)."""
    yield
    if not _SEEDED:
        return
    from app.models.gmb_post_google_action import GmbPostGoogleActionRecord

    async def _impl():
        async with database.session_scope() as session:
            await session.execute(delete(GmbPostGoogleActionRecord).where(GmbPostGoogleActionRecord.post_id.in_(_SEEDED)))
            await session.execute(delete(GmbPostGenerationAttempt).where(GmbPostGenerationAttempt.id.in_(_SEEDED)))
            await session.commit()
        await database.dispose()

    asyncio.run(_impl())
    _SEEDED.clear()

# name -> (generation status, workflow, body, edited_body, created offset h, published offset h, image_status)
_ROWS = {
    "failed": (GmbPostGenerationStatus.FAILED, None, None, None, 1, None, None),
    "blank": (GmbPostGenerationStatus.SUCCEEDED, "GENERATED", "   ", None, 2, None, None),
    "generated": (GmbPostGenerationStatus.SUCCEEDED, "GENERATED", "Fresh draft", None, 3, None, None),
    "edited": (GmbPostGenerationStatus.SUCCEEDED, "EDITED", None, "Owner wrote this", 4, None, None),
    "image_pending": (GmbPostGenerationStatus.SUCCEEDED, "GENERATED", "Draft with image", None, 5, None, "PENDING"),
    "approved": (GmbPostGenerationStatus.SUCCEEDED, "APPROVED", "Approved post", None, 6, None, None),
    # Created LATER but published EARLIER than "published_new": order must follow publication.
    "published_old": (GmbPostGenerationStatus.SUCCEEDED, "PUBLISHED", "Older publication", None, 9, 10, None),
    "published_new": (GmbPostGenerationStatus.SUCCEEDED, "PUBLISHED", "Newer publication", None, 7, 20, None),
    "publish_failed": (GmbPostGenerationStatus.SUCCEEDED, "PUBLISH_FAILED", "Failed to publish", None, 11, None, None),
    "publish_unknown": (GmbPostGenerationStatus.SUCCEEDED, "PUBLISH_UNKNOWN", "Unconfirmed", None, 12, None, None),
    "unpublished": (GmbPostGenerationStatus.SUCCEEDED, "UNPUBLISHED", "Removed later", None, 8, 15, None),
}


def _seed_posts(location_id: str) -> dict[str, str]:
    async def _impl() -> dict[str, str]:
        ids: dict[str, str] = {}
        async with database.session_scope() as session:
            repo = GmbPostGenerationAttemptRepository(session)
            for name, (status, workflow, body, edited, created_h, published_h, image) in _ROWS.items():
                row = await repo.create(
                    gmb_location_id=uuid.UUID(location_id),
                    post_type=GmbPostType.UPDATE,
                    status=status,
                    workflow_status=workflow,
                    body=body,
                    edited_body=edited,
                    error_kind="VALIDATION_ERROR" if status == GmbPostGenerationStatus.FAILED else None,
                    rejection_reason="unsupported_service" if status == GmbPostGenerationStatus.FAILED else None,
                    created_at=_T0 + timedelta(hours=created_h),
                    published_at=_T0 + timedelta(hours=published_h) if published_h is not None else None,
                    image_status=image,
                )
                _SEEDED.append(row.id)
                ids[name] = str(row.id)
            await session.commit()
        await database.dispose()
        return ids

    return asyncio.run(_impl())


def _list(client, location_id, user, *, view=None, page=1, page_size=50):
    query = f"page={page}&page_size={page_size}" + (f"&status={view}" if view else "")
    return client.get(f"/api/v1/gmb/locations/{location_id}/posts?{query}", headers=_auth_header(user))


def _ids(resp) -> list[str]:
    return [item["id"] for item in resp.json()["data"]]


def _setup():
    owner = uuid.uuid4()
    location_id = _seed_enabled_location(owner)["location_id"]
    return owner, location_id, _seed_posts(location_id)


def test_without_a_view_the_original_contract_is_unchanged():
    owner, loc, ids = _setup()
    with TestClient(app) as client:
        resp = _list(client, loc, owner)
    assert resp.status_code == 200
    assert resp.json()["metadata"]["total"] == len(_ROWS)
    assert set(_ids(resp)) == set(ids.values())  # failed + blank still listed, as before


def test_every_view_excludes_failed_and_blank_attempts_and_holds_exactly_its_states():
    owner, loc, ids = _setup()
    expected = {
        "all": {k for k in ids if k not in ("failed", "blank")},
        "drafts": {"generated", "edited", "image_pending"},
        "pending": {"approved"},
        "published": {"published_old", "published_new"},
        "attention": {"publish_failed", "publish_unknown"},
        "removed": {"unpublished"},
        "discarded": set(),  # POST-MGMT-2: nothing discarded in this seed
    }
    assert set(expected) == set(POST_LIST_VIEWS)
    with TestClient(app) as client:
        for view, names in expected.items():
            resp = _list(client, loc, owner, view=view)
            assert resp.status_code == 200, view
            assert set(_ids(resp)) == {ids[n] for n in names}, view
            assert resp.json()["metadata"]["total"] == len(names), view
            assert ids["failed"] not in _ids(resp) and ids["blank"] not in _ids(resp)


def test_workflow_views_partition_all_no_post_appears_in_two_views():
    """The workflow-state views partition "all". "published" is publication HISTORY (POST-MGMT-3)
    and may overlap them (an edited live post is also a draft), so it is checked separately."""
    owner, loc, _ = _setup()
    seen: dict[str, str] = {}
    with TestClient(app) as client:
        all_ids = set(_ids(_list(client, loc, owner, view="all")))
        published = set(_ids(_list(client, loc, owner, view="published")))
        for view in POST_LIST_VIEWS:
            if view in ("all", "published", "discarded"):
                continue
            for post_id in _ids(_list(client, loc, owner, view=view)):
                assert post_id not in seen, f"{post_id} in both {seen.get(post_id)} and {view}"
                seen[post_id] = view
    assert set(seen) | published == all_ids
    assert published <= all_ids


def test_published_is_newest_publication_first_with_stable_pagination():
    owner, loc, ids = _setup()
    with TestClient(app) as client:
        first = _list(client, loc, owner, view="published", page=1, page_size=1)
        second = _list(client, loc, owner, view="published", page=2, page_size=1)
    assert _ids(first) == [ids["published_new"]]
    assert _ids(second) == [ids["published_old"]]
    assert first.json()["metadata"]["total"] == 2
    assert first.json()["data"][0]["published_at"] is not None


def test_drafts_keep_an_in_progress_image_and_the_owners_edited_text():
    owner, loc, ids = _setup()
    with TestClient(app) as client:
        data = {item["id"]: item for item in _list(client, loc, owner, view="drafts").json()["data"]}
    assert data[ids["image_pending"]]["image_status"] == "PENDING"
    assert data[ids["edited"]]["edited_body"] == "Owner wrote this"


def test_items_carry_the_generation_status():
    owner, loc, ids = _setup()
    with TestClient(app) as client:
        legacy = {item["id"]: item for item in _list(client, loc, owner).json()["data"]}
        failed = client.get(f"/api/v1/gmb/posts/{ids['failed']}", headers=_auth_header(owner))
    assert legacy[ids["failed"]]["status"] == "FAILED"
    assert legacy[ids["generated"]]["status"] == "SUCCEEDED"
    # A failed attempt is kept and still readable by id (operations), just never listed in a view.
    assert failed.status_code == 200
    assert failed.json()["data"]["status"] == "FAILED"


def test_an_unknown_view_is_rejected():
    owner, loc, _ = _setup()
    with TestClient(app) as client:
        assert _list(client, loc, owner, view="everything").status_code == 422


def test_views_are_owner_scoped_and_location_isolated():
    owner, loc, ids = _setup()
    other_owner, other_loc, other_ids = _setup()
    with TestClient(app) as client:
        assert _list(client, loc, uuid.uuid4(), view="published").status_code == 404
        assert _list(client, loc, other_owner, view="all").status_code == 404
        mine = set(_ids(_list(client, loc, owner, view="all")))
        theirs = set(_ids(_list(client, other_loc, other_owner, view="all")))
    assert mine.isdisjoint(theirs)
    assert ids["published_new"] in mine and other_ids["published_new"] in theirs


# ---------------------------------------------------------------- POST-MGMT-3: publication history
def _seed_history(location_id: str, owner: uuid.UUID) -> dict[str, str]:
    """Rows whose editable state moved on after a confirmed publication, plus removal audit rows."""
    from app.models.gmb_post_google_action import GmbPostGoogleActionRecord

    pub = lambda h: _T0 + timedelta(hours=h)  # noqa: E731
    rows = {
        # name -> (workflow, published offset h, removal audit offset h or None)
        "live": ("PUBLISHED", 10, None),
        "edited_after_publish": ("EDITED", 30, None),
        "reapproved_after_publish": ("APPROVED", 20, None),
        "republish_failed": ("PUBLISH_FAILED", 25, None),
        "removed": ("UNPUBLISHED", 5, 6),
        "removed_then_edited": ("EDITED", 7, 8),  # edit cleared google_deleted_at; the audit row remains
        "republished_after_removal": ("PUBLISHED", 40, 12),
        "never_published": ("EDITED", None, None),
    }

    async def _impl() -> dict[str, str]:
        ids: dict[str, str] = {}
        async with database.session_scope() as session:
            repo = GmbPostGenerationAttemptRepository(session)
            for i, (name, (workflow, published_h, removed_h)) in enumerate(rows.items()):
                row = await repo.create(
                    gmb_location_id=uuid.UUID(location_id), post_type=GmbPostType.UPDATE,
                    status=GmbPostGenerationStatus.SUCCEEDED, workflow_status=workflow,
                    body=f"Text of {name}", edited_body=f"Owner text of {name}" if workflow == "EDITED" else None,
                    created_at=_T0 + timedelta(hours=100 + i),
                    published_at=pub(published_h) if published_h is not None else None,
                )
                _SEEDED.append(row.id)
                if removed_h is not None:
                    session.add(GmbPostGoogleActionRecord(
                        user_id=owner, post_id=row.id, action="GOOGLE_DELETE", outcome="SUCCEEDED", created_at=pub(removed_h),
                    ))
                ids[name] = str(row.id)
            await session.commit()
        await database.dispose()
        return ids

    return asyncio.run(_impl())


def test_published_history_keeps_posts_whose_editable_state_moved_on():
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner)["location_id"]
    ids = _seed_history(loc, owner)
    with TestClient(app) as client:
        published = _list(client, loc, owner, view="published")
        drafts = set(_ids(_list(client, loc, owner, view="drafts")))
    by_id = {item["id"]: item for item in published.json()["data"]}
    # Newest publication first; never-published and removed-from-Google posts are not history.
    assert _ids(published) == [ids[n] for n in (
        "republished_after_removal", "edited_after_publish", "republish_failed", "reapproved_after_publish", "live",
    )]
    assert published.json()["metadata"]["total"] == 5
    # The edited post is in Published AND Drafts, keeping its real state and original timestamp.
    assert ids["edited_after_publish"] in drafts
    assert by_id[ids["edited_after_publish"]]["workflow_status"] == "EDITED"
    assert by_id[ids["edited_after_publish"]]["published_at"].startswith("2026-09-02T06:00:00")
    assert ids["removed_then_edited"] not in by_id and ids["never_published"] not in by_id


def test_published_history_paginates_by_publication_date():
    owner = uuid.uuid4()
    loc = _seed_enabled_location(owner)["location_id"]
    ids = _seed_history(loc, owner)
    with TestClient(app) as client:
        pages = [_list(client, loc, owner, view="published", page=p, page_size=2) for p in (1, 2, 3)]
    assert [_ids(p) for p in pages] == [
        [ids["republished_after_removal"], ids["edited_after_publish"]],
        [ids["republish_failed"], ids["reapproved_after_publish"]],
        [ids["live"]],
    ]
    assert {p.json()["metadata"]["total"] for p in pages} == {5}
