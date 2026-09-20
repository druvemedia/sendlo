"""The `gmb.gmb_reply_automation_consents` table (GMB-9D): explicit,
auditable, per-location authorization for automatic Google review replies.

Product decision, locked: consent is PER LOCATION, never global, never
user-wide — a user explicitly grants it for one `GmbLocation` at a time
(see `GmbReplyConsentService.grant`).

Why this table exists at all, separate from `GmbAutomationSettings.reply_mode`:
Google's Business Profile API policy requires "the user's prior specific and
express consent" before automating or triggering review replies — a bare
on/off toggle (the pre-GMB-9D `AutomationStatus` kill switch) cannot prove
that consent was ever actually given, by whom, for which exact wording, or
when. This table is that proof: an append-only, never-deleted audit trail.
`reply_mode` is the fast, single-row FUTURE AUTHORIZATION CHECK an
automation phase would read; this table is the record of WHY that value is
allowed to say `AUTO_4_5` at all.

Rows are NEVER deleted, including on revoke (see `revoked_at`/
`revoked_by_user_id` below) — a revoked consent remains exactly as much a
part of the audit trail as a currently-active one. Sendlo-generated
metadata, not Google-sourced Content, so it is entirely outside the
Business Profile API content-retention policy that governs `GmbReview`/
`GmbReplyGenerationAttempt` — it must survive review-content deletion (no
FK relationship to either of those tables exists, so there is nothing here
for a review's retention sweep to ever touch).

At most one ACTIVE (unrevoked) consent per location — enforced by
`uq_gmb_reply_automation_consents_active_per_location`, a partial-unique
index on `gmb_location_id` filtered to `revoked_at IS NULL`. A second grant
attempt while one is already unrevoked is rejected (see
`GmbReplyConsentService.grant`), never silently creating a second live row;
this index is the database-level backstop for that check, same convention
as `GmbReplyGenerationAttempt`'s own `uq_..._current` partial-unique index.

Only `GmbReplyConsentService` ever writes to this table — see that
service's own module docstring for the full grant/revoke design and the
one authoritative `is_active` rule.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, SmallInteger, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbReplyAutomationConsent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One explicit consent grant (or, once revoked, its historical
    record) for one `GmbLocation`."""

    __tablename__ = "gmb_reply_automation_consents"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False, index=True
    )

    # No cross-schema FK — same convention as `GmbAccount.user_id`
    # elsewhere in this codebase: this is auth-service's user id, a
    # different Postgres schema this project does not FK across.
    granted_by_user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)

    # Plain string, matching `GmbReplyMode`'s own values — not a native
    # Postgres enum, same reasoning as that enum's own docstring. Always
    # `AUTO_4_5` in this phase (the only mode with a consent flow at all),
    # stored explicitly rather than assumed so a later phase that adds a
    # differently-scoped consent mode does not need a schema change here.
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    # Always 4 in this phase (see `GmbReplyMode.AUTO_4_5`'s own docstring
    # for why the range's ceiling is implied by the mode name itself, not
    # a separately stored max).
    min_rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # The exact consent text/version string the granting user acknowledged
    # — see `CONSENT_TEXT_VERSION` in `app/schemas/automation_consent.py`,
    # the single source of truth `GmbReplyConsentService.grant` validates
    # a request against before ever creating a row here. Stored verbatim
    # (not just "whatever the current version happens to be now") so a
    # later bump of that constant never silently rewrites what an EARLIER
    # grant actually acknowledged.
    consent_text_version: Mapped[str] = mapped_column(String(64), nullable=False)

    # When this grant actually takes effect — set to the grant time itself
    # today (`GmbReplyConsentService.grant` never backdates or schedules a
    # grant for later), but stored as its own column, separate from
    # `granted_at`, because "granted" and "in effect" are conceptually
    # different moments and a future phase may legitimately want them to
    # differ (see `is_active`, which checks THIS column, not `granted_at`).
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # NULL means "not revoked" — the ONLY way this pair is ever set is
    # `GmbReplyConsentService.revoke`; nothing else in this codebase writes
    # to either column, and neither is ever cleared back to NULL once set
    # (a re-grant after revocation creates a NEW row — see that service's
    # own docstring).
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    __table_args__ = (
        # Partial-unique: at most one row per location with `revoked_at
        # IS NULL` — see module docstring. `revoked_at` here refers to the
        # column object bound by the `mapped_column(...)` assignment
        # above, in this same class body (same pattern as
        # `GmbReplyGenerationAttempt`'s `uq_..._current` index using
        # `postgresql_where=is_current`).
        Index(
            "uq_gmb_reply_automation_consents_active_per_location",
            "gmb_location_id",
            unique=True,
            postgresql_where=revoked_at.is_(None),
        ),
    )

    def is_active(self, *, now: datetime) -> bool:
        """The ONE authoritative rule for "may this consent actually be
        relied on right now" — see `GmbReplyConsentService`'s module
        docstring. Deliberately never inferred from `AutomationStatus`,
        `reply_mode`, or OAuth connection state; only this row's own
        fields. `now` is always passed explicitly (never `datetime.now()`
        read inside this method) so a caller comparing several consents,
        or a test, uses one consistent instant throughout.
        """
        return self.mode == "AUTO_4_5" and self.revoked_at is None and self.effective_from <= now
