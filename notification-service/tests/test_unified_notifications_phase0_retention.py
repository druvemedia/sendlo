"""Unified Notifications Phase 0 — retention worker against committed rows.

All rows are created with `created_at` in 2001 and the sweep runs with
`now` = 2001-12-31, so the cutoffs (180 / 365 / 90 days) only ever reach this
test's own rows, never other data in the database. Each test removes its rows.
"""

import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.config import Settings
from app.db.session import database
from app.models.enums import Channel, DeliveryStatus
from app.models.in_app_notification import InAppNotification
from app.models.notification_delivery import NotificationDelivery
from app.workers import notification_retention_worker as retention

pytestmark = pytest.mark.asyncio

NOW = datetime(2001, 12, 31, tzinfo=timezone.utc)


def _at(month: int, day: int = 1) -> datetime:
    return datetime(2001, month, day, tzinfo=timezone.utc)


@pytest.fixture
def tag():
    return f"p0r_{uuid.uuid4().hex[:10]}"


@pytest_asyncio.fixture(autouse=True)
async def _cleanup(tag):
    yield
    async with database.session_scope() as session:
        await session.execute(delete(InAppNotification).where(InAppNotification.notification_key == tag))
        await session.execute(delete(NotificationDelivery).where(NotificationDelivery.notification_key == tag))
    await database.dispose()


async def _seed(tag: str) -> dict:
    """In-app: read 364d old (eligible), read 30d old (kept), unread 364d old (kept: < 365),
    unread created 2000-12-01 (eligible). Deliveries: SENT/FAILED 200d old (eligible),
    PENDING 200d old (kept: never deleted), SENT 30d old (kept). The eligible SENT delivery is
    referenced by the kept unread in-app row, to exercise ON DELETE SET NULL."""
    user = uuid.uuid4()
    ids: dict[str, uuid.UUID] = {}
    async with database.session_scope() as session:
        def delivery(name, status, created):
            row = NotificationDelivery(notification_key=tag, channel=Channel.IN_APP, recipient_user_id=user, status=status)
            session.add(row)
            return name, row, created

        def in_app(name, is_read, created, delivery_row=None):
            row = InAppNotification(
                user_id=user, notification_key=tag, title="t", body="b", is_read=is_read,
                delivery_id=delivery_row.id if delivery_row is not None else None,
            )
            session.add(row)
            return name, row, created

        deliveries = [
            delivery("d_sent_old", DeliveryStatus.SENT, _at(6, 14)),
            delivery("d_failed_old", DeliveryStatus.FAILED, _at(6, 14)),
            delivery("d_pending_old", DeliveryStatus.PENDING, _at(6, 14)),
            delivery("d_sent_recent", DeliveryStatus.SENT, _at(12, 1)),
        ]
        await session.flush()
        referenced = deliveries[0][1]
        notes = [
            in_app("n_read_old", True, _at(1, 1)),
            in_app("n_read_recent", True, _at(12, 1)),
            in_app("n_unread_364d", False, _at(1, 1), referenced),
            in_app("n_unread_old", False, datetime(2000, 12, 1, tzinfo=timezone.utc)),
        ]
        await session.flush()
        for name, row, created in deliveries + notes:
            row.created_at = created
            ids[name] = row.id
    return ids


async def _exists(model, row_id) -> bool:
    async with database.session_scope() as session:
        return (await session.scalar(select(model.id).where(model.id == row_id))) is not None


async def test_dry_run_counts_and_deletes_nothing(tag):
    ids = await _seed(tag)
    settings = Settings(NOTIFICATION_RETENTION_ENABLED=True, NOTIFICATION_RETENTION_DRY_RUN=True)

    report = await retention.run_once(settings=settings, now=NOW)

    assert report.dry_run is True
    assert (report.eligible_read_in_app, report.eligible_unread_in_app, report.eligible_deliveries) == (1, 1, 2)
    assert report.deleted_total == 0
    for name, row_id in ids.items():
        model = InAppNotification if name.startswith("n_") else NotificationDelivery
        assert await _exists(model, row_id), name


async def test_disabled_flag_forces_a_dry_run_even_when_deletion_is_requested(tag):
    ids = await _seed(tag)
    settings = Settings(NOTIFICATION_RETENTION_ENABLED=False, NOTIFICATION_RETENTION_DRY_RUN=False)

    report = await retention.run_once(settings=settings, dry_run=False, now=NOW)

    assert report.dry_run is True and report.deleted_total == 0
    assert await _exists(InAppNotification, ids["n_read_old"])


async def test_enabled_run_deletes_exactly_the_eligible_rows_in_batches(tag):
    ids = await _seed(tag)
    settings = Settings(
        NOTIFICATION_RETENTION_ENABLED=True, NOTIFICATION_RETENTION_DRY_RUN=False, NOTIFICATION_RETENTION_BATCH_SIZE=1,
    )

    report = await retention.run_once(settings=settings, now=NOW)

    assert report.dry_run is False
    assert (report.deleted_in_app, report.deleted_deliveries) == (2, 2)
    assert report.batches == 4  # batch size 1: every row its own committed batch
    assert report.errors == []
    gone = {"n_read_old", "n_unread_old", "d_sent_old", "d_failed_old"}
    for name, row_id in ids.items():
        model = InAppNotification if name.startswith("n_") else NotificationDelivery
        assert await _exists(model, row_id) is (name not in gone), name
    async with database.session_scope() as session:
        kept = await session.get(InAppNotification, ids["n_unread_364d"])
        assert kept.delivery_id is None, "its delivery record aged out; the notification stays"


async def test_a_second_sweep_finds_nothing_left(tag):
    await _seed(tag)
    settings = Settings(NOTIFICATION_RETENTION_ENABLED=True, NOTIFICATION_RETENTION_DRY_RUN=False)
    await retention.run_once(settings=settings, now=NOW)

    again = await retention.run_once(settings=settings, now=NOW)

    assert again.deleted_total == 0
    assert (again.eligible_read_in_app, again.eligible_unread_in_app, again.eligible_deliveries) == (0, 0, 0)


async def test_max_batches_bounds_one_sweep_and_the_next_sweep_resumes(tag):
    await _seed(tag)
    settings = Settings(
        NOTIFICATION_RETENTION_ENABLED=True, NOTIFICATION_RETENTION_DRY_RUN=False,
        NOTIFICATION_RETENTION_BATCH_SIZE=1, NOTIFICATION_RETENTION_MAX_BATCHES_PER_TICK=1,
    )

    first = await retention.run_once(settings=settings, now=NOW)
    second = await retention.run_once(settings=settings, now=NOW)
    third = await retention.run_once(settings=settings, now=NOW)

    assert (first.deleted_in_app, first.deleted_deliveries) == (1, 1)
    assert (second.deleted_in_app, second.deleted_deliveries) == (1, 1)
    assert third.deleted_total == 0
