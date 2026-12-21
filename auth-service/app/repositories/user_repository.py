"""Persistence for `User`. No JWT issuance, no HTTP calls —
those are service-layer concerns. This layer only knows how to read/write rows.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.deleted_user_tombstone import DeletedUserTombstone
from app.models.enums import AvatarSource
from app.models.user import User
from sendlo_shared.exceptions import ConflictException


class UserRepository:
    """CRUD access to the `auth.users` table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        """Lets a sibling repository share this unit of work (same
        transaction) without the caller re-plumbing the session."""
        return self._session

    def savepoint(self):
        """A SAVEPOINT scope for an insert that may lose a uniqueness race
        (concurrent first-time OAuth sign-in for the same provider subject).
        If the block raises `IntegrityError`, only the savepoint is rolled
        back — the request's outer transaction stays usable, so the caller
        can re-read the winning row instead of failing the whole request.
        """
        return self._session.begin_nested()

    async def create_verified_user(
        self,
        *,
        name: str,
        email: str | None,
        phone: str | None = None,
        google_id: str | None = None,
        email_verified: bool = True,
    ) -> User:
        """The only way a `users` row comes into existence. Unified phone
        sign-in passes no email: the user adds one right after signing in.
        Google and Apple sign-in pass whatever the provider supplied.

        `email_verified` is **not** hardcoded to `True` for the Google path —
        it's passed through from Google's own `email_verified` claim, since a
        Workspace/G Suite account can have an unverified email.
        """
        now = datetime.now(timezone.utc)
        user = User(
            name=name,
            email=email,
            phone=phone,
            google_id=google_id,
            email_verified_at=now if email and email_verified else None,
            phone_verified_at=now if phone else None,
        )
        self._session.add(user)
        await self._session.flush()
        return user

    async def get_by_id(self, user_id: uuid.UUID, *, include_deleted: bool = False) -> User | None:
        stmt = select(User).where(User.id == user_id)
        if not include_deleted:
            stmt = stmt.where(User.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def get_locked_by_id(self, user_id: uuid.UUID) -> User | None:
        """`SELECT ... FOR UPDATE`, soft-deleted users included, always read
        as committed right now (never a copy loaded earlier in this session).
        Creating a deletion request and the manual hard delete's lock both
        start here, so they run one after the other (audit AD-10)."""
        stmt = (
            select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)

    async def get_by_email(self, email: str, *, include_deleted: bool = False) -> User | None:
        stmt = select(User).where(func.lower(User.email) == email.lower())
        if not include_deleted:
            stmt = stmt.where(User.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def get_by_phone(self, phone: str, *, include_deleted: bool = False) -> User | None:
        stmt = select(User).where(User.phone == phone)
        if not include_deleted:
            stmt = stmt.where(User.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def get_by_google_id(self, google_id: str, *, include_deleted: bool = False) -> User | None:
        stmt = select(User).where(User.google_id == google_id)
        if not include_deleted:
            stmt = stmt.where(User.deleted_at.is_(None))
        return await self._session.scalar(stmt)

    async def list_all(self) -> list[User]:
        """Used by `rebuild_capability_cache` (Milestone 10) to replay
        `CapabilityChangedEvent` for every account — not a request-path query.
        """
        stmt = select(User).where(User.deleted_at.is_(None))
        return list(await self._session.scalars(stmt))

    async def list_page(
        self, *, offset: int, limit: int, search: str | None = None
    ) -> tuple[list[User], int]:
        """Admin-scoped, paginated listing — used only by
        `app/api/v1/internal_users.py` (admin-service, via the service
        credential). Excludes soft-deleted accounts, same as every other
        read path in this repository. `search` matches (case-insensitive,
        substring) against name/email/phone.
        """
        filters = [User.deleted_at.is_(None)]
        if search:
            like = f"%{search.lower()}%"
            filters.append(
                func.lower(User.name).like(like)
                | func.lower(User.email).like(like)
                | func.lower(func.coalesce(User.phone, "")).like(like)
            )

        total = int(
            await self._session.scalar(select(func.count()).select_from(User).where(*filters)) or 0
        )
        stmt = select(User).where(*filters).order_by(User.created_at.desc()).offset(offset).limit(limit)
        items = list(await self._session.scalars(stmt))
        return items, total

    async def update_email(self, user: User, *, new_email: str) -> None:
        """Used by the authenticated change-email flow — distinct from
        registration, which never mutates an existing row's email.
        """
        user.email = new_email
        user.email_verified_at = datetime.now(timezone.utc)
        await self._session.flush()

    async def update_phone(self, user: User, *, new_phone: str) -> None:
        user.phone = new_phone
        user.phone_verified_at = datetime.now(timezone.utc)
        await self._session.flush()

    async def release_phone(self, user: User) -> None:
        user.phone = None
        user.phone_verified_at = None
        await self._session.flush()

    async def update_name(self, user: User, *, new_name: str) -> None:
        user.name = new_name
        await self._session.flush()

    async def update_avatar(self, user: User, *, url: str, source: AvatarSource) -> None:
        user.avatar_url = url
        user.avatar_source = source
        await self._session.flush()

    async def clear_avatar(self, user: User) -> None:
        user.avatar_url = None
        user.avatar_source = None
        await self._session.flush()

    async def link_google_account(self, user: User, *, google_id: str) -> None:
        """Raises `ConflictException` if `user` already has a *different*
        Google account linked — defense in depth alongside the DB's unique
        index on `google_id`, so a bug that somehow reaches this path fails
        with a clean application error instead of a raw `IntegrityError`. One
        Google account can never end up linked to two different Sendlo users.
        """
        if user.google_id is not None and user.google_id != google_id:
            raise ConflictException("A different Google account is already linked to this user")
        user.google_id = google_id
        await self._session.flush()

    async def unlink_google_account(self, user: User) -> None:
        user.google_id = None
        await self._session.flush()

    async def soft_delete(self, user: User) -> None:
        """Admin Control Plane project: also clears `is_active` — a deleted
        account must never be representable as `deleted_at IS NOT NULL AND
        is_active = True` (the exact contradictory-state risk the platform's
        admin-control-plane work is built to avoid elsewhere too). Login
        already excludes soft-deleted rows entirely via `get_by_email`/
        `get_by_phone`/`get_by_google_id`'s default `include_deleted=False`,
        so this is defense in depth for any future code path that looks up
        a user with `include_deleted=True` and checks `is_active` alone.
        """
        user.deleted_at = datetime.now(timezone.utc)
        user.is_active = False
        await self._session.flush()

    async def restore(self, user: User) -> None:
        """Admin Control Plane project: reverses `soft_delete` — clears
        `deleted_at` and reactivates the account (`is_active = True`).
        Restoring a merely-suspended (never deleted) user is `set_active`,
        not this — this method is specifically the soft-delete reversal."""
        user.deleted_at = None
        user.is_active = True
        await self._session.flush()

    async def set_active(self, user: User, *, is_active: bool) -> None:
        """Admin Control Plane project: the suspend/activate toggle —
        mirrors `AdminManagementService.set_active`'s convention for admin
        users in admin-service. Deliberately does not touch `deleted_at`;
        callers must not invoke this on a deleted user (see
        `AdminUserService.set_active`'s own guard)."""
        user.is_active = is_active
        await self._session.flush()

    async def hard_delete(self, user: User) -> None:
        """Super Admin Control Plane project — physically removes the row.
        `Session.user_id` has a real, same-schema FK with
        `ondelete="CASCADE"` (see `app/models/session.py`), so this also
        removes every session for this user at the database level, no
        separate call needed. `LoginAttempt` has no FK to `users` by
        design (an anti-fraud log keyed by identifier strings, meant to
        survive even an unknown/deleted identifier) — it is deliberately
        left untouched, matching the approved retention design (Super
        Admin Control Plane plan, Part C1). Only ever called after
        `AdminUserService.hard_delete` has already required the caller's
        confirmation/reason — this repository method itself has no
        additional guard, mirroring `PlanRepository.delete`'s own
        "the service layer is where the checks live" convention."""
        await self._session.delete(user)
        await self._session.flush()

    async def mark_deletion_requested(self, user: User, *, requested_at: datetime) -> None:
        """Sendlo V1.1: mirror an open `account_deletion_requests` row onto
        the user (login/refresh hot path). `requested_at` is the request's
        DB-clock timestamp, never an app-clock value."""
        user.deletion_requested_at = requested_at
        await self._session.flush()

    async def mark_deletion_locked(self, user: User) -> None:
        """H1.1b: the manual admin hard delete's lock — the SAME restriction
        mirror a self-service request sets (login/refresh refused, user in the
        restricted set), stamped with the DB clock. No request row exists for
        an admin hard delete, so nothing can lift it except the identity
        deletion itself."""
        user.deletion_requested_at = await self._session.scalar(select(func.now()))
        await self._session.flush()

    async def record_deletion_tombstone(self, user_id: uuid.UUID, *, keep_minutes: int) -> None:
        """H1 / H-1: write (or refresh) the deleted-user tombstone in the
        identity-deletion transaction, and prune tombstones that have left the
        window, so the table only ever holds recently deleted ids."""
        table = DeletedUserTombstone.__table__
        await self._session.execute(
            delete(table).where(table.c.deleted_at < func.now() - text("make_interval(mins => :keep)")),
            {"keep": keep_minutes},
        )
        stmt = pg_insert(table).values(user_id=user_id, deleted_at=func.now())
        await self._session.execute(
            stmt.on_conflict_do_update(index_elements=[table.c.user_id], set_={"deleted_at": func.now()})
        )
        await self._session.flush()

    async def clear_deletion_requested(self, user: User) -> None:
        """Sendlo V1.1: lift the deletion restriction after the request is
        CANCELLED or REJECTED. Does not touch `is_active` or `deleted_at` —
        an admin suspension stays in force (final audit §4.3)."""
        user.deletion_requested_at = None
        await self._session.flush()

    async def admin_update_profile(self, user: User, *, name: str | None = None, phone: str | None = None) -> None:
        """Admin-driven profile edit — unlike `update_name`/`update_phone`
        (used by the self-service, OTP-verified flows), this never sets
        `phone_verified_at`: an admin typing in a new phone number has not
        OTP-verified it, so the stored value must not silently claim a
        verification that never happened. `phone_verified_at` is cleared
        instead when `phone` changes."""
        if name is not None:
            user.name = name
        if phone is not None:
            user.phone = phone
            user.phone_verified_at = None
        await self._session.flush()
