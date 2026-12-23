"""R1: website inbox filters on `GET /api/v1/notifications`.

* `category` (repeatable): website groups (`activity`, `billing`, `security`, `account`), resolved from each
  notification's IN_APP template category; no column, no migration.
* `unread_only`: unread notifications only.
* `metadata.total` counts what matches every filter; order is `created_at`, then `id`, both descending.
* every item has `category` (its group, or `null` when its template is gone); every existing field stays.
* `GET /unread-count` keeps `unread_count` and adds `by_category`.
* everything stays scoped to the signed-in user.

Repository and service checks run in each test's rolled-back transaction. The HTTP checks commit their own rows
(through `database.session_scope()`, like `test_notifications_api.py`) and delete them afterwards.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.core.notification_categories import (
    TEMPLATE_CATEGORY_GROUPS,
    NotificationGroup,
    group_of,
    template_categories_in,
)
from app.db.session import database
from app.main import app
from app.models.enums import Channel, PreferenceTier, TemplateCategory
from app.models.in_app_notification import InAppNotification
from app.models.notification_template import NotificationTemplate
from app.repositories.in_app_notification_repository import InAppNotificationRepository
from app.services.in_app_notification_service import InAppNotificationService
from sendlo_shared.security import create_access_token

ACTIVITY, BILLING, SECURITY, ACCOUNT = (
    NotificationGroup.ACTIVITY, NotificationGroup.BILLING, NotificationGroup.SECURITY, NotificationGroup.ACCOUNT,
)
T0 = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
RESPONSE_FIELDS = {"id", "notification_key", "title", "body", "icon_url", "action_url", "is_read", "read_at",
                   "created_at"}


# ============================================================================================== pure checks
def test_every_template_category_belongs_to_exactly_one_group():
    assert set(TEMPLATE_CATEGORY_GROUPS) == set(TemplateCategory)
    assert set(TEMPLATE_CATEGORY_GROUPS.values()) == set(NotificationGroup)


def test_the_documented_mapping():
    assert TEMPLATE_CATEGORY_GROUPS == {
        TemplateCategory.PRODUCT: ACTIVITY,
        TemplateCategory.AUTOMATION: ACTIVITY,
        TemplateCategory.BILLING: BILLING,
        TemplateCategory.SECURITY: SECURITY,
        TemplateCategory.AUTHENTICATION: SECURITY,
        TemplateCategory.SYSTEM: ACCOUNT,
        TemplateCategory.ONBOARDING: ACCOUNT,
    }
    assert [g.value for g in NotificationGroup] == ["activity", "billing", "security", "account"]


def test_a_missing_category_has_no_group():
    assert group_of(None) is None
    assert template_categories_in([]) == frozenset()
    assert template_categories_in([SECURITY, BILLING]) == {
        TemplateCategory.SECURITY, TemplateCategory.AUTHENTICATION, TemplateCategory.BILLING,
    }


# ===================================================================================== repository / service
class Keys:
    """One notification key per template category, plus a key without any template and one with an EMAIL
    template only (no IN_APP one), both of which have no group."""

    def __init__(self) -> None:
        tag = uuid.uuid4().hex[:10]
        self.of = {category: f"r1_{category.value.lower()}_{tag}" for category in TemplateCategory}
        self.no_template = f"r1_gone_{tag}"
        self.email_only = f"r1_email_only_{tag}"

    def templates(self) -> list[NotificationTemplate]:
        rows = [
            NotificationTemplate(notification_key=key, channel=Channel.IN_APP, name=key, category=category,
                                 preference_tier=PreferenceTier.OPTIONAL)
            for category, key in self.of.items()
        ]
        rows.append(NotificationTemplate(notification_key=self.email_only, channel=Channel.EMAIL, name="email only",
                                         category=TemplateCategory.SECURITY, preference_tier=PreferenceTier.OPTIONAL))
        return rows


async def _with_templates(session) -> Keys:
    keys = Keys()
    session.add_all(keys.templates())
    await session.flush()
    return keys


def _notif(user_id, key, *, read=False, at=T0, title=None) -> InAppNotification:
    return InAppNotification(
        user_id=user_id, notification_key=key, delivery_id=None, title=title or key, body="body",
        is_read=read, read_at=at if read else None, created_at=at,
    )


async def _seed(session, rows: list[InAppNotification]) -> list[InAppNotification]:
    session.add_all(rows)
    await session.flush()
    return rows


def _service(session) -> InAppNotificationService:
    return InAppNotificationService(in_app_repo=InAppNotificationRepository(session))


async def _everything(service, user_id, **filters) -> tuple[list[InAppNotification], int]:
    return await service.list_notifications(user_id=user_id, offset=0, limit=100, **filters)


@pytest_asyncio.fixture
async def mixed(db_session):
    """One user with one notification per template category (unread), a read BILLING one, and two without a
    group; another user with the same kinds of notifications."""
    keys = await _with_templates(db_session)
    me, other = uuid.uuid4(), uuid.uuid4()
    mine = await _seed(db_session, [
        *[_notif(me, key, at=T0 + timedelta(minutes=i)) for i, key in enumerate(keys.of.values())],
        _notif(me, keys.of[TemplateCategory.BILLING], read=True, at=T0 - timedelta(hours=1), title="old receipt"),
        _notif(me, keys.no_template, at=T0 - timedelta(minutes=5)),
        _notif(me, keys.email_only, at=T0 - timedelta(minutes=6)),
    ])
    await _seed(db_session, [_notif(other, key) for key in [*keys.of.values(), keys.no_template]])
    return db_session, keys, me, other, mine


def _keys_of(items) -> set[str]:
    return {n.notification_key for n in items}


@pytest.mark.asyncio
async def test_one_category(mixed):
    session, keys, me, _other, _mine = mixed
    items, total = await _everything(_service(session), me, groups=[ACTIVITY])
    assert _keys_of(items) == {keys.of[TemplateCategory.PRODUCT], keys.of[TemplateCategory.AUTOMATION]}
    assert total == len(items) == 2


@pytest.mark.asyncio
async def test_several_categories(mixed):
    session, keys, me, _other, _mine = mixed
    items, total = await _everything(_service(session), me, groups=[SECURITY, BILLING])
    assert _keys_of(items) == {
        keys.of[TemplateCategory.SECURITY], keys.of[TemplateCategory.AUTHENTICATION], keys.of[TemplateCategory.BILLING],
    }
    assert total == len(items) == 4  # two BILLING notifications: the unread one and the read one

    items, total = await _everything(_service(session), me, groups=[ACCOUNT, ACCOUNT])  # a repeat changes nothing
    assert _keys_of(items) == {keys.of[TemplateCategory.SYSTEM], keys.of[TemplateCategory.ONBOARDING]}
    assert total == 2

    items, total = await _everything(_service(session), me, groups=list(NotificationGroup))
    assert total == len(items) == len(TemplateCategory) + 1  # every grouped notification, none without a group


@pytest.mark.asyncio
async def test_unread_only(mixed):
    session, _keys, me, _other, mine = mixed
    items, total = await _everything(_service(session), me, unread_only=True)
    assert all(not n.is_read for n in items)
    assert total == len(items) == len(mine) - 1


@pytest.mark.asyncio
async def test_category_and_unread_only_together(mixed):
    session, keys, me, _other, _mine = mixed
    items, total = await _everything(_service(session), me, groups=[BILLING], unread_only=True)
    assert [n.notification_key for n in items] == [keys.of[TemplateCategory.BILLING]]
    assert items[0].is_read is False and total == 1

    # Reading one changes what the unread filter returns, and its total.
    await _service(session).mark_read(user_id=me, notification_id=items[0].id)
    assert await _everything(_service(session), me, groups=[BILLING], unread_only=True) == ([], 0)
    _items, total = await _everything(_service(session), me, groups=[BILLING])
    assert total == 2


@pytest.mark.asyncio
async def test_totals_follow_the_filters_on_every_page(mixed):
    session, _keys, me, _other, _mine = mixed
    service = _service(session)
    seen = []
    for offset in (0, 2, 4):
        page, total = await service.list_notifications(user_id=me, offset=offset, limit=2, unread_only=True)
        assert total == 9
        seen += page
    assert len(seen) == 6 and len({n.id for n in seen}) == 6
    last, total = await service.list_notifications(user_id=me, offset=8, limit=2, unread_only=True)
    assert total == 9 and len(last) == 1


@pytest.mark.asyncio
async def test_equal_timestamps_keep_one_order_across_pages(db_session):
    """Rows written in one transaction share `now()`; `id` breaks the tie, so pages never overlap or skip."""
    keys = await _with_templates(db_session)
    me = uuid.uuid4()
    rows = await _seed(db_session, [_notif(me, keys.of[TemplateCategory.PRODUCT], at=T0) for _ in range(7)])
    service = _service(db_session)
    expected = sorted((n.id for n in rows), reverse=True)  # same order as Postgres's uuid comparison

    for _attempt in range(3):
        paged = []
        for offset in range(0, 7, 2):
            page, total = await service.list_notifications(user_id=me, offset=offset, limit=2, groups=[ACTIVITY])
            assert total == 7
            paged += [n.id for n in page]
        assert paged == expected

    # A newer row still comes first; the tie-break only applies between equal timestamps.
    newest = (await _seed(db_session, [_notif(me, keys.of[TemplateCategory.PRODUCT], at=T0 + timedelta(seconds=1))]))[0]
    first, _ = await service.list_notifications(user_id=me, offset=0, limit=1)
    assert first[0].id == newest.id


@pytest.mark.asyncio
async def test_a_notification_without_an_in_app_template_has_no_category_but_is_still_listed(mixed):
    session, keys, me, _other, mine = mixed
    service = _service(session)
    items, total = await _everything(service, me)
    assert total == len(mine)
    groups = await service.groups_of(items)
    by_key = {n.notification_key: groups[n.id] for n in items}
    assert by_key[keys.no_template] is None
    assert by_key[keys.email_only] is None  # an EMAIL template is not the notification's category
    assert by_key[keys.of[TemplateCategory.PRODUCT]] == ACTIVITY
    assert by_key[keys.of[TemplateCategory.ONBOARDING]] == ACCOUNT

    for group in NotificationGroup:
        filtered, _ = await _everything(service, me, groups=[group])
        assert not _keys_of(filtered) & {keys.no_template, keys.email_only}


@pytest.mark.asyncio
async def test_another_users_notifications_never_appear(mixed):
    session, _keys, me, other, mine = mixed
    service = _service(session)
    for filters in ({}, {"groups": list(NotificationGroup)}, {"unread_only": True}, {"groups": [ACTIVITY],
                                                                                      "unread_only": True}):
        items, total = await _everything(service, me, **filters)
        assert all(n.user_id == me for n in items) and total <= len(mine)
    other_items, other_total = await _everything(service, other, groups=list(NotificationGroup))
    assert all(n.user_id == other for n in other_items) and other_total == len(TemplateCategory)
    assert await _everything(service, uuid.uuid4(), groups=[ACTIVITY]) == ([], 0)


@pytest.mark.asyncio
async def test_unread_summary_counts_every_group_and_the_total(mixed):
    session, _keys, me, other, _mine = mixed
    service = _service(session)
    total, by_group = await service.unread_summary(me)
    assert by_group == {ACTIVITY: 2, BILLING: 1, SECURITY: 2, ACCOUNT: 2}
    assert total == 9 == await service.unread_count(me)  # 7 grouped + 2 without a group
    assert await service.unread_summary(uuid.uuid4()) == (0, dict.fromkeys(NotificationGroup, 0))

    await service.mark_all_read(me)
    assert await service.unread_summary(me) == (0, dict.fromkeys(NotificationGroup, 0))
    other_total, _ = await service.unread_summary(other)
    assert other_total == len(TemplateCategory) + 1  # untouched


@pytest.mark.asyncio
async def test_seeded_templates_fall_into_the_expected_groups(db_session):
    """The keys seeded by migrations, as they are grouped today."""
    expected = {
        "workflow_failed": ACTIVITY, "gmb_review_received": ACTIVITY, "gmb_post_published": ACTIVITY,
        "gmb_reply_published": ACTIVITY, "payment_failed": BILLING, "subscription_renewed": BILLING,
        "account_security_alert": SECURITY, "gmb_connection_lost": ACCOUNT, "instagram_connection_lost": ACCOUNT,
        # Seeded as PRODUCT, so Activity (see the PR's limitations).
        "instagram_token_expiring_soon": ACTIVITY, "usage_threshold_reached": ACTIVITY,
    }
    categories = await InAppNotificationRepository(db_session).template_categories_for_keys(expected)
    assert set(categories) == set(expected)
    assert {key: group_of(category) for key, category in categories.items()} == expected


# ================================================================================================ HTTP path
settings = get_settings()


def _auth(user_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


async def _commit_fixture() -> tuple[Keys, uuid.UUID, uuid.UUID, dict[str, str]]:
    keys = Keys()
    me, other = uuid.uuid4(), uuid.uuid4()
    try:
        async with database.session_scope() as session:
            session.add_all(keys.templates())
            rows = [
                _notif(me, keys.of[TemplateCategory.PRODUCT], at=T0 + timedelta(minutes=3), title="review"),
                _notif(me, keys.of[TemplateCategory.BILLING], at=T0 + timedelta(minutes=2), title="payment"),
                _notif(me, keys.of[TemplateCategory.BILLING], read=True, at=T0 + timedelta(minutes=1), title="paid"),
                _notif(me, keys.no_template, at=T0, title="orphan"),
                _notif(other, keys.of[TemplateCategory.PRODUCT], title="someone else"),
            ]
            session.add_all(rows)
            await session.flush()
            ids = {r.title: str(r.id) for r in rows}
    finally:
        await database.dispose()
    return keys, me, other, ids


async def _commit_cleanup(keys: Keys, users: list[uuid.UUID]) -> None:
    try:
        async with database.session_scope() as session:
            await session.execute(delete(InAppNotification).where(InAppNotification.user_id.in_(users)))
            await session.execute(delete(NotificationTemplate).where(
                NotificationTemplate.notification_key.in_([*keys.of.values(), keys.email_only])
            ))
    finally:
        await database.dispose()


async def _leftovers(keys: Keys) -> int:
    try:
        async with database.session_scope() as session:
            return len((await session.execute(select(NotificationTemplate.id).where(
                NotificationTemplate.notification_key.in_([*keys.of.values(), keys.email_only])
            ))).all())
    finally:
        await database.dispose()


def test_the_list_filters_and_category_field_over_http():
    keys, me, other, ids = asyncio.run(_commit_fixture())
    try:
        with TestClient(app) as c:
            headers = _auth(me)

            # No filter: as before, plus `category` on every item.
            everything = c.get("/api/v1/notifications", headers=headers)
            assert everything.status_code == 200
            body = everything.json()
            assert body["metadata"]["total"] == 4
            assert [n["title"] for n in body["data"]] == ["review", "payment", "paid", "orphan"]
            for item in body["data"]:
                assert set(item) == RESPONSE_FIELDS | {"category"}
            assert [n["category"] for n in body["data"]] == ["activity", "billing", "billing", None]

            # Several categories, then unread only, then both; totals follow the filters.
            several = c.get("/api/v1/notifications?category=activity&category=billing", headers=headers).json()
            assert [n["title"] for n in several["data"]] == ["review", "payment", "paid"]
            assert several["metadata"]["total"] == 3
            unread = c.get("/api/v1/notifications", headers=headers, params={"unread_only": "true"}).json()
            assert [n["title"] for n in unread["data"]] == ["review", "payment", "orphan"]
            assert unread["metadata"]["total"] == 3
            both = c.get("/api/v1/notifications", headers=headers,
                         params={"category": "billing", "unread_only": "true", "page_size": 1}).json()
            assert [n["title"] for n in both["data"]] == ["payment"]
            assert both["metadata"] == {**both["metadata"], "page": 1, "page_size": 1, "total": 1}
            none = c.get("/api/v1/notifications", headers=headers, params={"category": "security"}).json()
            assert none["data"] == [] and none["metadata"]["total"] == 0

            # An unknown group is refused, not ignored.
            for bad in ("Activity", "BILLING", "other", ""):
                assert c.get("/api/v1/notifications", headers=headers, params={"category": bad}).status_code == 422

            # Unread count: same field as before, plus the breakdown.
            count = c.get("/api/v1/notifications/unread-count", headers=headers).json()["data"]
            assert count == {"unread_count": 3, "by_category": {"activity": 1, "billing": 1, "security": 0,
                                                               "account": 0}}

            # Detail and mark-read carry the category too; mark-all-read is unchanged.
            detail = c.get(f"/api/v1/notifications/{ids['payment']}", headers=headers).json()["data"]
            assert detail["category"] == "billing" and detail["is_read"] is False
            read = c.post(f"/api/v1/notifications/{ids['payment']}/read", headers=headers).json()["data"]
            assert read["category"] == "billing" and read["is_read"] is True
            orphan = c.get(f"/api/v1/notifications/{ids['orphan']}", headers=headers).json()["data"]
            assert orphan["category"] is None
            assert c.post("/api/v1/notifications/read-all", headers=headers).json()["data"] == {"marked_read": 2}
            assert c.get("/api/v1/notifications/unread-count", headers=headers).json()["data"]["unread_count"] == 0

            # The other user: never in my results, and mine never in theirs, whatever the filters.
            theirs = c.get("/api/v1/notifications?category=activity&unread_only=true", headers=_auth(other)).json()
            assert [n["title"] for n in theirs["data"]] == ["someone else"]
            assert c.get(f"/api/v1/notifications/{ids['review']}", headers=_auth(other)).status_code == 404
            assert c.post(f"/api/v1/notifications/{ids['review']}/read", headers=_auth(other)).status_code == 404
            assert c.get("/api/v1/notifications/unread-count", headers=_auth(other)).json()["data"] == {
                "unread_count": 1, "by_category": {"activity": 1, "billing": 0, "security": 0, "account": 0},
            }
            assert c.get("/api/v1/notifications?category=billing", headers=_auth(other)).json()["metadata"]["total"] == 0
    finally:
        asyncio.run(_commit_cleanup(keys, [me, other]))
    assert asyncio.run(_leftovers(keys)) == 0


def test_filters_still_need_a_signed_in_user():
    with TestClient(app) as c:
        assert c.get("/api/v1/notifications?category=billing&unread_only=true").status_code == 401
