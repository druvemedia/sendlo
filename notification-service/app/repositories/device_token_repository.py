"""Persistence for `DeviceToken` (plan §12, Gate 5). Re-registering the
same `(user_id, device_id)` upserts in place — a rotated token overwrites
`credential` and revalidates `is_valid=True` (a fresh registration
presumes whatever staleness existed before is now fixed). Idempotent under
a concurrent double-registration race for a brand-new `(user_id,
device_id)` via the existing `uq_device_tokens_user_device` constraint
plus this codebase's standard nested-savepoint-and-refetch-on-conflict
idiom (see `NotificationPreferenceRepository.get_or_create_for_user` for
the same shape).
"""

import hashlib
import uuid

from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.device_token_hash import token_hash as compute_token_hash
from app.models.device_token import DeviceToken
from app.models.enums import Platform


def _user_lock_key(user_id: uuid.UUID) -> int:
    digest = hashlib.sha256(f"notification.device_tokens:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class DeviceTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_user(self, user_id: uuid.UUID) -> None:
        """M-A Phase 1: this user's device-token lock, held until the caller's transaction ends. Taken by a
        registration before it writes and by `invalidate_all_for_user` before it updates, so the two never
        overlap. Without it, an "every session revoked" update running while a registration is in flight
        skips the row being registered (under READ COMMITTED it sees the committed, still-invalid row, or
        no row at all for a new device), and the registration then commits a valid token for an account
        whose sessions were all ended."""
        await self._session.execute(select(func.pg_advisory_xact_lock(_user_lock_key(user_id))))

    async def get_by_id(self, device_token_id: uuid.UUID) -> DeviceToken | None:
        return await self._session.get(DeviceToken, device_token_id)

    async def get_by_id_for_user(self, *, device_token_id: uuid.UUID, user_id: uuid.UUID) -> DeviceToken | None:
        stmt = select(DeviceToken).where(DeviceToken.id == device_token_id, DeviceToken.user_id == user_id)
        return await self._session.scalar(stmt)

    async def get_by_user_and_device(self, *, user_id: uuid.UUID, device_id: str) -> DeviceToken | None:
        stmt = select(DeviceToken).where(DeviceToken.user_id == user_id, DeviceToken.device_id == device_id)
        return await self._session.scalar(stmt)

    async def invalidate_token_elsewhere(
        self, *, platform: Platform, token_hash: str, keep_user_id: uuid.UUID, keep_device_id: str
    ) -> int:
        """Unified Notifications Phase 0: one valid row per physical token.
        Invalidates every OTHER valid row holding this token (another user,
        or the same user under an older device id). Returns how many."""
        result = await self._session.execute(
            update(DeviceToken)
            .where(
                DeviceToken.platform == platform,
                DeviceToken.token_hash == token_hash,
                DeviceToken.is_valid.is_(True),
                or_(DeviceToken.user_id != keep_user_id, DeviceToken.device_id != keep_device_id),
            )
            .values(is_valid=False)
            # "fetch": objects already loaded in this session see the new value (else a later
            # re-registration in the same session would set is_valid=True as a no-op).
            .execution_options(synchronize_session="fetch")
        )
        return result.rowcount or 0

    def _apply(
        self, token: DeviceToken, *, platform: Platform, credential: dict, token_hash: str | None,
        apns_environment: str | None, app_version: str | None, session_id: uuid.UUID | None,
    ) -> None:
        token.platform = platform
        # M-A Phase 2: bound to the session that registered it last (a device that signed in again moves to
        # its new session; a legacy NULL row is bound here the first time it registers).
        token.session_id = session_id
        token.credential = credential
        token.token_hash = token_hash
        token.apns_environment = apns_environment
        token.app_version = app_version
        token.is_valid = True
        token.last_seen_at = datetime.now(timezone.utc)

    async def upsert(
        self, *, user_id: uuid.UUID, platform: Platform, device_id: str, credential: dict,
        token_hash: str | None = None, apns_environment: str | None = None, app_version: str | None = None,
        session_id: uuid.UUID | None = None,
    ) -> DeviceToken:
        token, _ = await self.register(
            user_id=user_id, platform=platform, device_id=device_id, credential=credential,
            token_hash=token_hash, apns_environment=apns_environment, app_version=app_version,
            session_id=session_id,
        )
        return token

    async def register(
        self, *, user_id: uuid.UUID, platform: Platform, device_id: str, credential: dict,
        token_hash: str | None = None, apns_environment: str | None = None, app_version: str | None = None,
        session_id: uuid.UUID | None = None,
    ) -> tuple[DeviceToken, int]:
        """Registers (or refreshes) `(user_id, device_id)`. Returns the row and
        how many other rows holding the same token were invalidated. Retries
        once if a concurrent registration of the same device or the same
        token wins the race (both are unique indexes)."""
        if token_hash is None:
            token_hash = compute_token_hash(platform, credential)
        fields = {
            "platform": platform, "credential": credential, "token_hash": token_hash,
            "apns_environment": apns_environment, "app_version": app_version, "session_id": session_id,
        }
        invalidated = 0
        for attempt in range(2):
            try:
                async with self._session.begin_nested():
                    if token_hash is not None:
                        invalidated += await self.invalidate_token_elsewhere(
                            platform=platform, token_hash=token_hash, keep_user_id=user_id, keep_device_id=device_id
                        )
                    existing = await self.get_by_user_and_device(user_id=user_id, device_id=device_id)
                    if existing is not None:
                        self._apply(existing, **fields)
                        token = existing
                    else:
                        token = DeviceToken(user_id=user_id, device_id=device_id)
                        self._apply(token, **fields)
                        self._session.add(token)
                    await self._session.flush()
            except IntegrityError:
                if attempt == 1:
                    raise
                continue
            await self._session.refresh(token)
            return token, invalidated
        raise AssertionError("unreachable")

    async def enforce_device_cap(self, *, user_id: uuid.UUID, max_devices: int, keep_id: uuid.UUID) -> int:
        """Unified Notifications Phase 0: at most `max_devices` rows per user.
        Deletes the excess, invalid rows first, then the least recently seen
        (never `keep_id`, the device that just registered). Delivery history
        survives through `ON DELETE SET NULL`. Returns how many were deleted."""
        rows = list(
            await self._session.scalars(
                select(DeviceToken)
                .where(DeviceToken.user_id == user_id)
                .order_by(
                    DeviceToken.is_valid.desc(),
                    func.coalesce(DeviceToken.last_seen_at, DeviceToken.updated_at, DeviceToken.created_at).desc(),
                    DeviceToken.id.desc(),
                )
                .with_for_update()
            )
        )
        if len(rows) <= max_devices:
            return 0
        keep = [r for r in rows if r.id == keep_id] + [r for r in rows if r.id != keep_id]
        excess = keep[max_devices:]
        for token in excess:
            await self._session.delete(token)
        await self._session.flush()
        return len(excess)

    async def invalidate_all_for_user(self, user_id: uuid.UUID) -> int:
        """Unified Notifications Phase 0: every session was revoked, so no
        device of this user should keep receiving pushes until it signs in and
        registers again.

        M-A Phase 1: under the user's lock (`lock_user`), so a registration in flight either commits first
        (and its row is invalidated here) or waits for this transaction (and then runs its own session check,
        which the ended session fails)."""
        return await self._invalidate(user_id)

    async def invalidate_other_sessions(self, user_id: uuid.UUID, *, kept_session_id: uuid.UUID) -> int:
        """M-A Phase 2: every session of the user ended except `kept_session_id` (a phone change keeps the
        session that made it). Rows of that session stay valid; every other row, including rows with no
        session (NULL), is switched off. Same lock as `invalidate_all_for_user`."""
        return await self._invalidate(user_id, DeviceToken.session_id.is_distinct_from(kept_session_id))

    async def invalidate_session(self, user_id: uuid.UUID, *, session_id: uuid.UUID) -> int:
        """M-A Phase 2: one session ended (logout, refresh-token reuse). Its rows are switched off, and so are
        the user's rows with no session (NULL): registered before Phase 2, they may belong to it. Same lock as
        `invalidate_all_for_user`."""
        return await self._invalidate(
            user_id, or_(DeviceToken.session_id == session_id, DeviceToken.session_id.is_(None))
        )

    async def _invalidate(self, user_id: uuid.UUID, *conditions) -> int:
        await self.lock_user(user_id)
        result = await self._session.execute(
            update(DeviceToken)
            .where(DeviceToken.user_id == user_id, DeviceToken.is_valid.is_(True), *conditions)
            .values(is_valid=False)
            # "fetch": objects already loaded in this session see the new value (else a later
            # re-registration in the same session would set is_valid=True as a no-op).
            .execution_options(synchronize_session="fetch")
        )
        return result.rowcount or 0

    async def list_valid_for_user(self, user_id: uuid.UUID) -> list[DeviceToken]:
        stmt = select(DeviceToken).where(DeviceToken.user_id == user_id, DeviceToken.is_valid.is_(True))
        return list(await self._session.scalars(stmt))

    async def list_all_for_user(self, user_id: uuid.UUID) -> list[DeviceToken]:
        """Gate 8 admin support view: EVERY device token for a user,
        valid or not — unlike `list_valid_for_user` (the dispatch
        pipeline's own fan-out query), an admin diagnosing "why isn't
        this user getting push" needs to see invalidated tokens too, not
        just currently-usable ones."""
        stmt = select(DeviceToken).where(DeviceToken.user_id == user_id).order_by(DeviceToken.created_at.desc())
        return list(await self._session.scalars(stmt))

    async def delete_for_user(self, *, device_token_id: uuid.UUID, user_id: uuid.UUID) -> bool:
        token = await self.get_by_id_for_user(device_token_id=device_token_id, user_id=user_id)
        if token is None:
            return False
        await self._session.delete(token)
        await self._session.flush()
        return True

    async def delete_all_for_user(self, user_id: uuid.UUID) -> int:
        """Gate 9 hard-delete saga step — EVERY token for a user, unlike
        `delete_for_user` above (a single, creator-selected token via the
        creator-facing unregister endpoint). Must run AFTER `Notification
        DeliveryRepository.delete_for_user` clears any `device_token_id`
        FK references into this table."""
        result = await self._session.execute(delete(DeviceToken).where(DeviceToken.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0

    async def save(self, token: DeviceToken) -> DeviceToken:
        await self._session.flush()
        # See `NotificationRuleRepository.save()`'s comment (Gate 2) — same
        # `onupdate=func.now()` MissingGreenlet hazard on `updated_at`.
        await self._session.refresh(token)
        return token
