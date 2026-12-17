"""GMB-PHOTOS-1: data access for business photos and their upload batches.

Every worker transition is a conditional UPDATE (compare-and-swap), same as the audit
and schedule workers: a claim moves QUEUED -> UPLOADING under a fresh `claim_token`
(exactly one worker wins), and every later write of that run is applied only while the
row is still UPLOADING under THAT token — a run taken over as stale can no longer move
the row, so two runs can never both report an outcome.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import GmbLocationPhotoStatus as S
from app.models.gmb_location_photo import INACTIVE_PHOTO_STATUSES, GmbLocationPhoto, GmbLocationPhotoBatch

P = GmbLocationPhoto


class GmbLocationPhotoRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------ batches
    async def get_batch(self, *, batch_id: uuid.UUID, location_id: uuid.UUID) -> GmbLocationPhotoBatch | None:
        return await self._session.scalar(
            select(GmbLocationPhotoBatch).where(
                GmbLocationPhotoBatch.id == batch_id, GmbLocationPhotoBatch.gmb_location_id == location_id
            )
        )

    async def find_batch_by_key(
        self, *, user_id: uuid.UUID, location_id: uuid.UUID, key_hash: str
    ) -> GmbLocationPhotoBatch | None:
        B = GmbLocationPhotoBatch
        return await self._session.scalar(
            select(B).where(B.created_by_user_id == user_id, B.gmb_location_id == location_id, B.idempotency_key_hash == key_hash)
        )

    async def list_for_batch(self, batch_id: uuid.UUID) -> list[GmbLocationPhoto]:
        return list(await self._session.scalars(select(P).where(P.batch_id == batch_id).order_by(P.batch_index, P.id)))

    # ------------------------------------------------------------------ photos
    async def active_sha256_exists(self, *, location_id: uuid.UUID, sha256: str) -> bool:
        """The same file is queued, uploading, on Google or possibly on Google. FAILED and REMOVED ones don't
        count: the owner may upload that file again (audit PH-02)."""
        return (
            await self._session.scalar(
                select(P.id).where(P.gmb_location_id == location_id, P.content_sha256 == sha256,
                                   P.status.not_in(INACTIVE_PHOTO_STATUSES))
            )
        ) is not None

    async def get(self, *, photo_id: uuid.UUID, location_id: uuid.UUID, for_update: bool = False) -> GmbLocationPhoto | None:
        stmt = select(P).where(P.id == photo_id, P.gmb_location_id == location_id)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return await self._session.scalar(stmt)

    async def get_by_id(self, photo_id: uuid.UUID) -> GmbLocationPhoto | None:
        return await self._session.scalar(select(P).where(P.id == photo_id).execution_options(populate_existing=True))

    async def list_for_location(
        self, *, location_id: uuid.UUID, status: str | None, page: int, page_size: int
    ) -> tuple[list[GmbLocationPhoto], int]:
        where = [P.gmb_location_id == location_id]
        if status is not None:
            where.append(P.status == status)
        total = await self._session.scalar(select(func.count()).select_from(P).where(*where))
        rows = await self._session.scalars(
            select(P).where(*where).order_by(P.created_at.desc(), P.batch_index, P.id)
            .offset((page - 1) * page_size).limit(page_size)
        )
        return list(rows), int(total or 0)

    async def list_linked_for_location(self, location_id: uuid.UUID) -> list[GmbLocationPhoto]:
        """PUBLISHED photos whose Google media name is still held (sync candidates)."""
        return list(await self._session.scalars(
            select(P).where(P.gmb_location_id == location_id, P.status == S.PUBLISHED.value,
                            P.google_media_name.is_not(None))
        ))

    async def delete_row(self, photo: GmbLocationPhoto) -> None:
        await self._session.execute(delete(P).where(P.id == photo.id))

    # ------------------------------------------------------------------ worker
    async def list_claimable(
        self, *, now: datetime, limit: int, exclude_location_ids: set[uuid.UUID] | None = None
    ) -> list[uuid.UUID]:
        stmt = (
            select(P.id)
            .where(P.status == S.QUEUED.value, or_(P.next_attempt_at.is_(None), P.next_attempt_at <= now))
            .order_by(P.created_at, P.batch_index, P.id)
            .limit(limit)
        )
        if exclude_location_ids:  # H1 / M-2: restricted owners' locations never take batch slots
            stmt = stmt.where(P.gmb_location_id.notin_(list(exclude_location_ids)))
        return list(await self._session.scalars(stmt))

    async def claim(self, photo_id: uuid.UUID) -> uuid.UUID | None:
        """QUEUED (and due) -> UPLOADING under a fresh token. Exactly one caller wins."""
        token = uuid.uuid4()
        stmt = (
            update(P)
            .where(P.id == photo_id, P.status == S.QUEUED.value,
                   or_(P.next_attempt_at.is_(None), P.next_attempt_at <= func.now()))
            .values(status=S.UPLOADING.value, claim_token=token, claimed_at=func.now(),
                    attempt_count=P.attempt_count + 1, updated_at=func.now())
            .returning(P.id)
            .execution_options(synchronize_session=False)
        )
        return token if (await self._session.execute(stmt)).first() is not None else None

    async def update_claimed(self, photo_id: uuid.UUID, *, token: uuid.UUID, **values) -> bool:
        """Apply `values` only while the row is still UPLOADING under `token`."""
        stmt = (
            update(P)
            .where(P.id == photo_id, P.status == S.UPLOADING.value, P.claim_token == token)
            .values(updated_at=func.now(), **values)
            .returning(P.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.execute(stmt)).first() is not None

    async def list_stale(self, *, ttl: timedelta, limit: int) -> list[tuple[uuid.UUID, uuid.UUID]]:
        rows = await self._session.execute(
            select(P.id, P.claim_token)
            .where(P.status == S.UPLOADING.value, P.claimed_at < func.now() - ttl)
            .order_by(P.claimed_at)
            .limit(limit)
        )
        return [(r[0], r[1]) for r in rows]

    async def takeover_stale(self, photo_id: uuid.UUID, *, old_token: uuid.UUID, max_attempts: int) -> str | None:
        """A run abandoned by a dead worker. If it had already SENT `media.create`
        (`google_create_started_at` set) Google may have created the photo -> UNKNOWN,
        never re-queued. Otherwise nothing was created: re-queue while attempts remain."""
        photo = await self._session.scalar(
            select(P).where(P.id == photo_id, P.status == S.UPLOADING.value, P.claim_token == old_token)
            .with_for_update().execution_options(populate_existing=True)
        )
        if photo is None:
            return None
        photo.claim_token = None
        photo.claimed_at = None
        if photo.google_create_started_at is not None:
            photo.status = S.UNKNOWN.value
            photo.failure_reason = "CREATE_OUTCOME_UNKNOWN"
            photo.failure_message = "The upload was interrupted after it was sent to Google; check the profile before retrying"
            photo.failure_retryable = True
            outcome = S.UNKNOWN.value
        elif photo.attempt_count >= max_attempts:
            photo.status = S.FAILED.value
            photo.failure_reason = "WORKER_INTERRUPTED"
            photo.failure_message = "The upload was interrupted; retry it"
            photo.failure_retryable = True
            outcome = S.FAILED.value
        else:
            photo.status = S.QUEUED.value
            photo.next_attempt_at = None
            outcome = S.QUEUED.value
        await self._session.flush()
        return outcome

    # ------------------------------------------------------------------ retention
    async def clear_expired_google_content(self, *, now: datetime, limit: int) -> int:
        """Clears `google_media_name` past its Content window (the photo stays PUBLISHED)."""
        ids = select(P.id).where(P.google_content_expires_at.is_not(None), P.google_content_expires_at <= now).limit(limit)
        result = await self._session.execute(
            update(P).where(P.id.in_(ids.scalar_subquery()))
            .values(google_media_name=None, google_content_expires_at=None, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        return result.rowcount or 0

    async def list_local_copies_expired(self, *, cutoff: datetime, limit: int) -> list[GmbLocationPhoto]:
        """Photos on (or removed from) Google whose private copy outlived its retention."""
        return list(await self._session.scalars(
            select(P).where(
                P.object_key.is_not(None),
                or_(
                    and_(P.status == S.PUBLISHED.value, P.published_at <= cutoff),
                    and_(P.status == S.REMOVED.value, P.removed_at <= cutoff),
                ),
            ).limit(limit)
        ))
