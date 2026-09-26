"""The `gmb.gmb_reply_generation_attempts` table (AI-COMMON-3): one
immutable row per AI reply-generation attempt for one `GmbReview`.

Mirrors review-service's `generated_reviews` shape (append-only attempts +
an `is_current` pointer) — see `docs/AI_COMMON_ARCHITECTURE_AUDIT.md` §16.

CASCADE on `gmb_review_id` is deliberate, not incidental: `GmbReview` rows
are Google-sourced "Content" under Google's Business Profile API content
policy and are hard-deleted in full once `content_retention_expires_at`
passes (see `GmbReview`'s own module docstring). A generated reply is
derived from that same Content (the review text it responds to), so it
must not outlive the review it was generated for — when the review is
purged, every attempt row about it is purged with it, automatically, via
the database, rather than needing its own separate retention sweep.

`input_snapshot` is REDACTED — structure/counts only, never the verbatim
review text (which is itself Content, same reasoning as
`generated_reviews.input_snapshot` in review-service).

--- GMB-4: owner workflow (edit/approve) ---
`workflow_status`/`edited_text`/`edited_at`/`approved_text`/`approved_at`
below are GMB-4 additions on top of the AI-COMMON-3 shape above — the
business owner's own actions on the CURRENT attempt's draft, never
touched by AI generation itself. See `GmbReplyWorkflowStatus`'s own
docstring for the state machine and `GmbReplyGenerationService.edit`/
`.approve` for the behavior. All nullable: a `FAILED` attempt, or a
`SUCCEEDED` one the owner hasn't touched yet, simply has none of these.
`approved_text` is a frozen snapshot — persisted separately from
`edited_text` precisely so a later edit (which reverts `workflow_status`
to `EDITED`) does not silently rewrite what was actually approved; it
remains the historical record of "the exact text approved, and when"
even after the row moves on.

--- GMB-5: publishing (Google review reply write) ---
`publish_attempted_at`/`published_at`/`publish_error` extend the SAME
plain-string `workflow_status` set with `PUBLISHED`/`PUBLISH_FAILED`/
`CONFLICT` — no native-enum migration needed, exactly the flexibility
GMB-4 built this column for. `publish_attempted_at` is set at the START
of every publish attempt (success or failure) so a `PUBLISH_FAILED`/
`CONFLICT` row still records when the last attempt happened; `published_at`
is set ONLY once Google's own state is confirmed to match `approved_text`
(see `GmbReplyGenerationService.publish` — never on a bare HTTP 200 alone).
`publish_error` mirrors `GmbLocation.profile_sync_error`'s exact
convention: one sanitized, human-readable message, never a raw Google
response. GMB-5 never publishes anything but `approved_text` itself — see
`GmbReplyGenerationService.publish`'s own docstring for the immutability
guarantee.

--- GMB-9C: provenance / owner-replace publishing ---
`origin`/`approved_by`/`published_text` below are GMB-9C additions, all
plain strings (see `GmbReplyOrigin`/`GmbReplyApprovedBy`'s own docstrings
for why, same reasoning as `workflow_status`).

`origin` is set once, at attempt creation (`GmbReplyGenerationService
._run_generation`/`._fail`), and never changes afterward — NOT NULL
because every attempt this codebase creates has a knowable origin (today,
always `OWNER`; see `GmbReplyOrigin`). `approved_by` is set only by
`.approve()`, mirroring `approved_at`/`approved_text`'s own "frozen at
approval time" semantics — nullable, `NULL` meaning "never approved."

`published_text` is the exact text last CONFIRMED as this attempt's own
successful Google publication (set only by `GmbReplyGenerationService
._mark_published`, from `approved_text` at the moment Google's own state
was confirmed to match it exactly — never on a bare HTTP 200, never on a
failed/conflicted/ambiguous outcome). It is deliberately NOT the same
field as `approved_text`: `approved_text` is overwritten by every
`approve()` call (including a later one for different text), while
`published_text` must survive an edit/re-approve untouched so `publish()`
can still recognize "Google currently shows what *I* last put there."

That is exactly the problem `published_text` solves. Before GMB-9C,
`publish()` could only ever see two cases — Google's current reply
exactly equals the NEW `approved_text` (idempotent success), or it does
not (unconditionally `CONFLICT`) — so an owner who edited and re-approved
an already-published reply could never actually replace it: Google's old
reply differs from the new approved text by definition, and `publish()`
had no way to tell "a stranger already replied here" apart from "that's
just my own earlier reply, of course it differs, I just changed it."
`published_text` makes that distinction possible with an EXACT string
comparison (see `GmbReplyGenerationService.publish`'s own docstring for
the four resulting cases) — never a substring, normalized, case- or
whitespace-insensitive, or hashed comparison, since it stands as this
attempt's own proof of what Sendlo itself actually put on Google.

--- GMB-9F: automation snapshots / hold reason ---
`review_revision_snapshot`/`star_rating_snapshot`/`hold_reason` below are
GMB-9F additions supporting the automation worker
(`GmbReplyGenerationService.automate_review`) — all nullable, never set
by the manual owner flow (`generate`/`edit`/`approve`/`publish`, all
unchanged by this phase).

`review_revision_snapshot`/`star_rating_snapshot` freeze the review's own
`google_update_time`/`star_rating` at the moment THIS attempt was
generated, so the mandatory pre-publish recheck can detect "the review
changed since we drafted this" (content or rating) without re-diffing the
review text itself — see `automate_review`'s own docstring for the full
race-condition list this defends.

`hold_reason` is why an automation attempt did NOT reach `PUBLISHED` — a
plain string, same reasoning as `origin`/`approved_by`/`workflow_status`
(this set is expected to grow; a plain string needs no `ALTER TYPE ...
ADD VALUE` migration to gain a value). It is layered ON TOP OF the
EXISTING `workflow_status` values, never a new state of its own: a held
automation attempt is most often left at `GENERATED` (visible to the
owner as an ordinary reviewable draft) with a non-NULL `hold_reason`
explaining why automation stopped short of approving/publishing it; a
Google-side conflict or a definitive publish failure still uses the
EXISTING `CONFLICT`/`PUBLISH_FAILED` values, with `hold_reason` set
alongside purely for a clearer audit trail.

Review-resource 404 values (additive, no migration — see
`GmbReviewNotFoundHold`): `GOOGLE_REVIEW_READ_NOT_FOUND` (Google's
`reviews.get` returned 404), `GOOGLE_REVIEW_REPLY_NOT_FOUND`
(`reviews.updateReply` returned 404 after a successful read),
`GOOGLE_REVIEW_REPLY_NOT_FOUND_RETRY_1`/`_RETRY_2` (further rungs of the
reply-write recovery ladder), `GOOGLE_REVIEW_NOT_FOUND_PERSISTENT` (the
ladder is exhausted) and `GOOGLE_REPLY_REJECTED` (Google reports the approved
reply as rejected / policy-violating while recovering a write 404 — an
owner-action state, never retried or regenerated). The ladder position lives ONLY in this string — that is
what lets a bounded multi-step recovery exist without a new column. They ride on `workflow_status=PUBLISH_FAILED`, are written for
OWNER attempts too (so the owner sees WHY the publish failed), never mean the
review was deleted, and never cause another AI generation or attempt row —
the same approved text is simply re-published once after a later successful
review sync, or by the owner's own retry.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, SmallInteger, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import GmbReplyGenerationStatus, GmbReplyOrigin
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbReplyGenerationAttempt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One immutable AI reply-generation attempt for one `GmbReview`."""

    __tablename__ = "gmb_reply_generation_attempts"

    gmb_review_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_reviews.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Denormalized for ownership checks/audit without a join back through
    # gmb_reviews -> gmb_locations -> gmb_accounts on every read.
    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False
    )

    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[GmbReplyGenerationStatus] = mapped_column(
        Enum(
            GmbReplyGenerationStatus,
            name="gmb_reply_generation_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # Plain string ops taxonomy (mirrors review-service's
    # generated_reviews.error_kind) — no enum migration needed to add a
    # new AIErrorKind value later.
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Partial-unique per review (see __table_args__) — the current reply,
    # O(1) to find, exactly like review-service's generated_reviews.
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    generated_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_text_char_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    input_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-4: owner workflow — see module docstring ---
    # Plain string, not a native Postgres enum — see `GmbReplyWorkflowStatus`'s
    # own docstring for why (this set grows in GMB-5/6).
    workflow_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    edited_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-5: publishing — see module docstring ---
    publish_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    publish_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    # --- GMB-9C: provenance / owner-replace publishing — see module docstring ---
    origin: Mapped[str] = mapped_column(
        String(32), nullable=False, default=GmbReplyOrigin.OWNER.value, server_default=GmbReplyOrigin.OWNER.value
    )
    approved_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    published_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- GMB-9F: automation snapshots / hold reason — see module docstring ---
    review_revision_snapshot: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    star_rating_snapshot: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    hold_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index(
            "uq_gmb_reply_generation_attempts_review_attempt",
            "gmb_review_id",
            "attempt",
            unique=True,
        ),
        # Exactly one true row per review (partial-unique) — mirrors
        # review-service's `uq_review_generated_reviews_current`.
        Index(
            "uq_gmb_reply_generation_attempts_current",
            "gmb_review_id",
            unique=True,
            postgresql_where=is_current,
        ),
    )
