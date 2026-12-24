"""Migration `b8d3f7a1c5e2`: in-app workflow failure alerts reach a user whatever their preferences say; the email
follows the email preference. Uses the seeded `workflow_failed` rule and templates exactly as the migrations leave
them, inside the conftest's rolled-back transaction."""

import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models.enums import Channel, DeliveryStatus, PreferenceTier
from app.models.notification_delivery import NotificationDelivery
from app.models.notification_preference import NotificationPreference
from app.models.notification_template import NotificationTemplate
from tests.test_rules_engine_service import _event, _service

pytestmark = pytest.mark.asyncio

_MIGRATION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "b8d3f7a1c5e2_workflow_failed_in_app_mandatory.py"
)
_spec = importlib.util.spec_from_file_location("workflow_failed_mandatory_migration", _MIGRATION)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)


async def _tiers(session) -> dict[Channel, PreferenceTier]:
    rows = await session.execute(
        select(NotificationTemplate.channel, NotificationTemplate.preference_tier).where(
            NotificationTemplate.notification_key == "workflow_failed"
        )
    )
    return {channel: tier for channel, tier in rows}


async def _statuses(session, *, email: bool, in_app: bool) -> dict[Channel, DeliveryStatus]:
    """What one workflow failure creates for a user with these preferences."""
    event = _event()
    session.add(
        NotificationPreference(
            user_id=uuid.UUID(event.user_id), optional_channels={"email": email, "push": True, "in_app": in_app}
        )
    )
    await session.flush()
    await _service(session).handle_event(event)
    rows = await session.execute(
        select(NotificationDelivery.channel, NotificationDelivery.status).where(
            NotificationDelivery.recipient_user_id == uuid.UUID(event.user_id),
            NotificationDelivery.notification_key == "workflow_failed",
        )
    )
    return {channel: status for channel, status in rows}


async def test_only_the_in_app_template_is_mandatory(db_session):
    assert await _tiers(db_session) == {
        Channel.IN_APP: PreferenceTier.MANDATORY,
        Channel.EMAIL: PreferenceTier.OPTIONAL,
        Channel.PUSH: PreferenceTier.OPTIONAL,
    }


@pytest.mark.parametrize("email", [True, False])
@pytest.mark.parametrize("in_app", [True, False])
async def test_in_app_is_always_delivered_and_email_follows_its_preference(db_session, email, in_app):
    assert await _statuses(db_session, email=email, in_app=in_app) == {
        Channel.IN_APP: DeliveryStatus.PENDING,
        Channel.EMAIL: DeliveryStatus.PENDING if email else DeliveryStatus.SUPPRESSED,
    }


async def test_downgrade_makes_it_optional_again_and_upgrade_restores_it(db_session):
    connection = await db_session.connection()
    await connection.run_sync(migration.set_tier, "OPTIONAL")
    assert (await _tiers(db_session))[Channel.IN_APP] == PreferenceTier.OPTIONAL
    assert (await _statuses(db_session, email=True, in_app=False))[Channel.IN_APP] == DeliveryStatus.SUPPRESSED

    await connection.run_sync(migration.set_tier, "MANDATORY")
    assert (await _tiers(db_session))[Channel.IN_APP] == PreferenceTier.MANDATORY
