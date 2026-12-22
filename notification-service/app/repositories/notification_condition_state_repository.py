"""`notification.notification_condition_states` (Unified Notifications Phase 1) — see the model."""

import uuid
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification_condition_state import NotificationConditionState


class NotificationConditionStateRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def apply(
        self, *, user_id: uuid.UUID, condition_key: str, subject_key: str, active: bool, occurred_at: datetime
    ) -> bool:
        """Records the condition's state as of `occurred_at`. Returns True only when this call turned
        it from not active to active (the one moment to notify). Race-safe: the row is created if
        missing, then locked, so concurrent events for the same subject are applied one at a time.
        An event older than the last one applied changes nothing."""
        await self.session.execute(
            insert(NotificationConditionState)
            .values(
                id=uuid.uuid4(), recipient_user_id=user_id, condition_key=condition_key, subject_key=subject_key,
                is_active=False,
            )
            .on_conflict_do_nothing(constraint="uq_notification_condition_states_subject")
        )
        state = (
            await self.session.execute(
                select(NotificationConditionState)
                .where(
                    NotificationConditionState.recipient_user_id == user_id,
                    NotificationConditionState.condition_key == condition_key,
                    NotificationConditionState.subject_key == subject_key,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        if state.last_event_occurred_at is not None and occurred_at < state.last_event_occurred_at:
            return False
        was_active = state.is_active
        state.last_event_occurred_at = occurred_at
        if active and not was_active:
            state.is_active, state.activated_at = True, occurred_at
        elif not active and was_active:
            state.is_active, state.resolved_at = False, occurred_at
        await self.session.flush()
        return active and not was_active

    async def get(self, *, user_id: uuid.UUID, condition_key: str, subject_key: str) -> NotificationConditionState | None:
        return (
            await self.session.execute(
                select(NotificationConditionState).where(
                    NotificationConditionState.recipient_user_id == user_id,
                    NotificationConditionState.condition_key == condition_key,
                    NotificationConditionState.subject_key == subject_key,
                )
            )
        ).scalar_one_or_none()

    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        result = await self.session.execute(
            delete(NotificationConditionState).where(NotificationConditionState.recipient_user_id == user_id)
        )
        return result.rowcount or 0
