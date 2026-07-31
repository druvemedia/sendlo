"""Service-layer tests for `MediaSyncService`, against the real (migrated)
`instagram` schema with `FakeInstagramGraphClient` standing in for Meta.
"""

import uuid

import pytest

from app.repositories.creator_media_repository import CreatorMediaRepository
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.media_sync_service import MediaSyncService
from sendlo_shared.exceptions import NotFoundException
from tests.fake_graph_client import FakeInstagramGraphClient

pytestmark = pytest.mark.asyncio


def _media_item(media_id: str | None = None, **overrides) -> dict:
    """`media_id` defaults to a fresh random id — `platform_media_id` has a
    real, table-wide unique constraint (mirroring Meta's actual globally
    unique media ids), so a hardcoded literal here can collide with a real
    committed row from an unrelated test file (confirmed: this happened
    the first time this helper used flat literals like "media-1").
    """
    media_id = media_id or f"media-{uuid.uuid4().hex[:10]}"
    defaults = {
        "id": media_id,
        "caption": f"caption for {media_id}",
        "media_type": "IMAGE",
        "media_product_type": "FEED",
        "media_url": f"https://example.com/{media_id}.jpg",
        "permalink": f"https://instagram.com/p/{media_id}",
        "timestamp": "2026-07-29T14:54:45+0000",
        "like_count": 10,
        "comments_count": 2,
    }
    defaults.update(overrides)
    return defaults


async def _make_account(db_session):
    repo = InstagramAccountRepository(db_session)
    return await repo.upsert_by_instagram_user_id(
        user_id=uuid.uuid4(), instagram_user_id=f"ig-{uuid.uuid4().hex[:8]}", access_token="fake-ig-token"
    )


def _make_service(db_session, graph_client) -> MediaSyncService:
    return MediaSyncService(
        account_repo=InstagramAccountRepository(db_session),
        media_repo=CreatorMediaRepository(db_session),
        graph_client=graph_client,
    )


async def test_sync_media_stores_all_items_on_first_sync(db_session):
    account = await _make_account(db_session)
    item_1, item_2 = _media_item(), _media_item()
    graph_client = FakeInstagramGraphClient()
    graph_client.media_pages = [{"data": [item_1, item_2], "paging": {}}]
    service = _make_service(db_session, graph_client)

    synced = await service.sync_media(user_id=account.user_id, account_id=account.id)

    assert {m.platform_media_id for m in synced} == {item_1["id"], item_2["id"]}
    assert len(graph_client.get_media_calls) == 1


async def test_sync_media_stops_early_at_first_already_known_item(db_session):
    """Incremental sync: Meta returns newest-first, so hitting a known item
    means everything after it is already synced — no reason to keep paging.
    """
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    media_repo = CreatorMediaRepository(db_session)
    already_synced_id = f"media-{uuid.uuid4().hex[:10]}"
    await media_repo.upsert_by_platform_media_id(
        creator_id=account.user_id, instagram_account_id=account.id, platform_media_id=already_synced_id
    )
    new_item = _media_item()
    graph_client.media_pages = [
        {
            "data": [new_item, _media_item(already_synced_id)],
            "paging": {"cursors": {"after": "cursor-1"}},
        }
    ]
    service = _make_service(db_session, graph_client)

    synced = await service.sync_media(user_id=account.user_id, account_id=account.id)

    assert [m.platform_media_id for m in synced] == [new_item["id"]]
    # Stopped after page 1 — never asked for page 2, even though `paging`
    # said one was available.
    assert len(graph_client.get_media_calls) == 1


async def test_sync_media_paginates_up_to_max_pages_for_a_fresh_account(db_session):
    account = await _make_account(db_session)
    page1_item, page2_item = _media_item(), _media_item()
    graph_client = FakeInstagramGraphClient()
    graph_client.media_pages = [
        {"data": [page1_item], "paging": {"cursors": {"after": "cursor-1"}}},
        {"data": [page2_item], "paging": {}},
    ]
    service = _make_service(db_session, graph_client)

    synced = await service.sync_media(user_id=account.user_id, account_id=account.id, max_pages=2)

    assert {m.platform_media_id for m in synced} == {page1_item["id"], page2_item["id"]}
    assert graph_client.get_media_calls == [None, "cursor-1"]


async def test_sync_media_rejects_other_users_account(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    service = _make_service(db_session, graph_client)

    with pytest.raises(NotFoundException):
        await service.sync_media(user_id=uuid.uuid4(), account_id=account.id)


async def test_list_media_returns_synced_items_and_total(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.media_pages = [{"data": [_media_item(), _media_item()], "paging": {}}]
    service = _make_service(db_session, graph_client)
    await service.sync_media(user_id=account.user_id, account_id=account.id)

    items, total = await service.list_media(user_id=account.user_id, account_id=account.id)

    assert total == 2
    assert len(items) == 2


async def test_get_media_rejects_other_users_media(db_session):
    account = await _make_account(db_session)
    graph_client = FakeInstagramGraphClient()
    graph_client.media_pages = [{"data": [_media_item()], "paging": {}}]
    service = _make_service(db_session, graph_client)
    synced = await service.sync_media(user_id=account.user_id, account_id=account.id)

    with pytest.raises(NotFoundException):
        await service.get_media(user_id=uuid.uuid4(), media_id=synced[0].id)
