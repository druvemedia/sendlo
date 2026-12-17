"""Persistence for `InstagramAccount`. No Graph API calls, no OAuth flow logic —
those are service-layer concerns (see Milestone 4).
"""

import uuid
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.instagram_account import InstagramAccount
from sendlo_shared.exceptions import ConflictException

_ALREADY_CONNECTED_MESSAGE = "This Instagram account is already connected to another Sendlo workspace."


class InstagramAccountRepository:
    """CRUD access to the `instagram.instagram_accounts` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_by_instagram_user_id(
        self,
        *,
        user_id: uuid.UUID,
        instagram_user_id: str,
        access_token: str,
        token_expires_at: datetime | None = None,
        username: str | None = None,
        account_type: str | None = None,
        name: str | None = None,
        profile_picture_url: str | None = None,
        followers_count: int | None = None,
        media_count: int | None = None,
        biography: str | None = None,
        website: str | None = None,
        profile_refreshed_at: datetime | None = None,
    ) -> InstagramAccount:
        """Create or refresh the row for `instagram_user_id` (idempotent OAuth
        connect/reconnect for the SAME owner, or reconnect of a currently-
        disconnected account by ANY owner) — but raises `ConflictException`
        if the account is actively connected to a *different* `user_id`.

        `get_locked_by_instagram_user_id` locks the existing row (if any)
        for the rest of this request's transaction, so a second, concurrent
        connect attempt for the same `instagram_user_id` blocks until this
        one commits/rolls back, then re-reads the now-final state — closing
        the "both requests read connected=False, both proceed" race. For an
        `instagram_user_id` that has never been seen before, there is no row
        to lock; two concurrent first-time connects instead race on the
        table's `UNIQUE(instagram_user_id)` constraint at INSERT time,
        which we translate into the same friendly error below.
        """
        account = await self.get_locked_by_instagram_user_id(instagram_user_id)

        if account is not None and account.connected and account.user_id != user_id:
            raise ConflictException(_ALREADY_CONNECTED_MESSAGE)

        is_new = account is None
        if is_new:
            account = InstagramAccount(user_id=user_id, instagram_user_id=instagram_user_id)
            self._session.add(account)

        account.user_id = user_id
        account.access_token = access_token
        account.token_expires_at = token_expires_at
        account.username = username
        account.account_type = account_type
        account.name = name
        account.profile_picture_url = profile_picture_url
        account.followers_count = followers_count
        account.media_count = media_count
        account.biography = biography
        account.website = website
        account.profile_refreshed_at = profile_refreshed_at
        account.connected = True

        if is_new:
            try:
                await self._session.flush()
            except IntegrityError as exc:
                # Lost the race: another request inserted the same
                # instagram_user_id first, between our lookup and our
                # insert. Translate to the same friendly, non-leaky error
                # rather than a raw constraint-violation 500.
                await self._session.rollback()
                raise ConflictException(_ALREADY_CONNECTED_MESSAGE) from exc
        else:
            await self._session.flush()
        return account

    async def get_by_id(self, account_id: uuid.UUID) -> InstagramAccount | None:
        return await self._session.get(InstagramAccount, account_id)

    async def get_locked_by_id(self, account_id: uuid.UUID) -> InstagramAccount | None:
        """`get_by_id` with a row lock (`SELECT ... FOR UPDATE`) held for the
        rest of this transaction. Used by `token_refresh_worker`, so a
        reconnect or disconnect can't slip in between its check and its write.
        """
        stmt = select(InstagramAccount).where(InstagramAccount.id == account_id).with_for_update()
        return await self._session.scalar(stmt)

    async def get_by_instagram_user_id(self, instagram_user_id: str) -> InstagramAccount | None:
        stmt = select(InstagramAccount).where(
            InstagramAccount.instagram_user_id == instagram_user_id
        )
        return await self._session.scalar(stmt)

    async def get_locked_by_instagram_user_id(self, instagram_user_id: str) -> InstagramAccount | None:
        """Same as `get_by_instagram_user_id`, but takes a row lock
        (`SELECT ... FOR UPDATE`) held for the rest of this transaction —
        used only on the connect path, where a concurrent connect attempt
        for the same account must be serialized, not just read-then-write.
        """
        stmt = (
            select(InstagramAccount)
            .where(InstagramAccount.instagram_user_id == instagram_user_id)
            .with_for_update()
        )
        return await self._session.scalar(stmt)

    # --- LEGACY: Facebook Login for Business (commented out, not deleted) ---
    # async def get_by_facebook_page_id(self, facebook_page_id: str) -> InstagramAccount | None:
    #     """Used by webhook/automation flows to resolve an inbound Meta event to a Sendlo account."""
    #     stmt = select(InstagramAccount).where(
    #         InstagramAccount.facebook_page_id == facebook_page_id,
    #         InstagramAccount.connected.is_(True),
    #     )
    #     return await self._session.scalar(stmt)

    async def get_connected_by_instagram_user_id(self, instagram_user_id: str) -> InstagramAccount | None:
        """Used by webhook/automation flows to resolve an inbound Meta event
        to a Sendlo account — Meta's Instagram Login webhook payload carries
        this same id directly in `entry[].id` (see webhook-service's
        `payload_parser.py`), so no separate Page-id lookup exists anymore.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.instagram_user_id == instagram_user_id,
            InstagramAccount.connected.is_(True),
        )
        return await self._session.scalar(stmt)

    async def get_by_token_expiring_before(self, cutoff: datetime) -> list[InstagramAccount]:
        """Connected accounts whose long-lived token expires before
        `cutoff` — what `token_refresh_worker.py` polls to decide which
        accounts need a refresh call this pass.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.connected.is_(True),
            InstagramAccount.token_expires_at.is_not(None),
            InstagramAccount.token_expires_at <= cutoff,
        )
        return list(await self._session.scalars(stmt))

    async def list_token_refresh_due(self, cutoff: datetime) -> list[tuple[uuid.UUID, uuid.UUID]]:
        """`(id, user_id)` of the accounts `get_by_token_expiring_before`
        would return, the most urgent first. Ids only: `token_refresh_worker`
        reads each account again when its turn comes.
        """
        stmt = (
            select(InstagramAccount.id, InstagramAccount.user_id)
            .where(
                InstagramAccount.connected.is_(True),
                InstagramAccount.token_expires_at.is_not(None),
                InstagramAccount.token_expires_at <= cutoff,
            )
            .order_by(InstagramAccount.token_expires_at)
        )
        return [(row.id, row.user_id) for row in await self._session.execute(stmt)]

    async def get_by_profile_refresh_due(self, cutoff: datetime) -> list[InstagramAccount]:
        """Connected accounts whose profile data hasn't been refreshed since
        `cutoff` (or never) — what `profile_refresh_worker.py` polls each
        pass. Deliberately a separate query from `get_by_token_expiring_before`:
        token refresh is driven by Meta's 60-day expiry, profile refresh by
        a fixed cadence — conflating the two would mean profile data only
        updates on whatever schedule the token happens to need renewing.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.connected.is_(True),
            (InstagramAccount.profile_refreshed_at.is_(None))
            | (InstagramAccount.profile_refreshed_at <= cutoff),
        )
        return list(await self._session.scalars(stmt))

    async def list_for_user(self, user_id: uuid.UUID) -> list[InstagramAccount]:
        stmt = select(InstagramAccount).where(InstagramAccount.user_id == user_id)
        return list(await self._session.scalars(stmt))

    # ------------------------------------------------------------------
    # User hard-delete saga (Super Admin Control Plane project, Part
    # C1/H5) — used only by `AdminPurgeService.purge_user`, AFTER that
    # service has already made a best-effort attempt to revoke each
    # account's Meta-side webhook subscription (see that module — a real
    # external side effect, not just a DB row, per the plan's own explicit
    # requirement).
    # ------------------------------------------------------------------
    async def delete_for_user(self, user_id: uuid.UUID) -> int:
        result = await self._session.execute(delete(InstagramAccount).where(InstagramAccount.user_id == user_id))
        await self._session.flush()
        return result.rowcount or 0

    async def get_connected_for_user(self, user_id: uuid.UUID) -> InstagramAccount | None:
        """Unlike `list_for_user` (returns both connected and disconnected
        rows), this is "the account satisfying Milestone 10's capability
        gate for this user," if any.
        """
        stmt = select(InstagramAccount).where(
            InstagramAccount.user_id == user_id, InstagramAccount.connected.is_(True)
        )
        return await self._session.scalar(stmt)

    async def count_connected_for_user(self, user_id: uuid.UUID) -> int:
        """Usage & Limits Tracking, Phase 5: the `accounts` resource-count
        limit. Unlike `get_connected_for_user` (assumes at most one today),
        this genuinely counts - forward-looking for when a plan allows more
        than one connected account."""
        stmt = select(func.count()).select_from(InstagramAccount).where(
            InstagramAccount.user_id == user_id, InstagramAccount.connected.is_(True)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def list_all(self) -> list[InstagramAccount]:
        """Used by `rebuild_instagram_status` (Milestone 10) to replay
        `InstagramStatusChangedEvent` for every account — not a request-path query.
        """
        stmt = select(InstagramAccount)
        return list(await self._session.scalars(stmt))

    async def disconnect(self, account: InstagramAccount) -> None:
        account.connected = False
        await self._session.flush()

    async def save(self, account: InstagramAccount) -> None:
        """Flush pending in-place attribute changes on an already-tracked
        account — used by `token_refresh_worker` after updating
        `access_token`/`token_expires_at`/`last_refreshed_at` directly.
        """
        await self._session.flush()

    # ------------------------------------------------------------------
    # Admin-scoped (Super Admin Control Plane project) — used only by
    # `app/api/v1/internal_instagram_account.py`. Every other method above
    # is scoped to one `user_id`; these deliberately are not. Unlike
    # `list_all()` above (a full unpaginated dump for a one-off replay
    # script), these are request-path-safe.
    # ------------------------------------------------------------------
    async def list_page(self, *, offset: int, limit: int, connected: bool | None = None) -> tuple[list[InstagramAccount], int]:
        """All-users, paginated listing for the Admin Panel's Instagram
        screen — mirrors `payment-service`'s `SubscriptionRepository.list_page`
        shape exactly."""
        filters = [InstagramAccount.connected == connected] if connected is not None else []
        total = int(
            await self._session.scalar(select(func.count()).select_from(InstagramAccount).where(*filters)) or 0
        )
        stmt = (
            select(InstagramAccount).where(*filters).order_by(InstagramAccount.created_at.desc())
            .offset(offset).limit(limit)
        )
        items = list(await self._session.scalars(stmt))
        return items, total

    async def count_summary(self) -> dict[str, int]:
        """Total/connected/disconnected/token-expired counts for the Admin
        Panel's Instagram overview tile, one query. "Token expired" is
        computed the same way `oauth_service.py`'s own status derivation
        does — `token_expires_at <= now()` — not a stored status column
        (see `InstagramAccount`'s own docstring: state is derived, not
        stored, by design)."""
        now = func.now()
        stmt = select(
            func.count().label("total"),
            func.count().filter(InstagramAccount.connected.is_(True)).label("connected"),
            func.count().filter(InstagramAccount.connected.is_(False)).label("disconnected"),
            func.count().filter(InstagramAccount.token_expires_at.isnot(None), InstagramAccount.token_expires_at <= now).label(
                "token_expired"
            ),
        )
        row = (await self._session.execute(stmt)).one()
        return {
            "total": row.total,
            "connected": row.connected,
            "disconnected": row.disconnected,
            "token_expired": row.token_expired,
        }
