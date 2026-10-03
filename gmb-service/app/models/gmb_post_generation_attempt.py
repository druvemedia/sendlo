"""The `gmb.gmb_post_generation_attempts` table (AI-COMMON-4): one row per
AI post-generation attempt for one `GmbLocation`.

Unlike `GmbReplyGenerationAttempt` (one-per-review, append-only attempts
behind an `is_current` pointer), a post has no pre-existing domain object
to attach attempts to — generation itself is what creates a post draft.
Each row here IS one independently generated draft; there is no
"current"/regenerate-in-place concept, no attempt cap keyed to a single
entity (a business may legitimately want many different posts over time).
See `gmb_post_generation_service.py`'s module docstring.

FK to `gmb_locations.id` uses the SAME plain (no `ondelete=`) convention
`GmbBusinessContext`/`GmbAutomationSettings` already use for their own
location FK — unlike `GmbReplyGenerationAttempt.gmb_review_id`, whose
CASCADE was driven specifically by `GmbReview`'s Google-content-retention
policy, which has no analogue for locations (locations are not purged on
a retention schedule).

`input_snapshot` is REDACTED — structure/counts only, never the verbatim
owner-supplied topic/details/offer/event text (same discipline as
`GmbReplyGenerationAttempt.input_snapshot`).

--- GMB-6: owner workflow + publishing ---
`workflow_status`/`edited_*`/`approved_*`/`publish_*`/`google_post_*`
below are GMB-6 additions on top of the AI-COMMON-4 shape above. Unlike
`GmbReplyGenerationAttempt` (workflow fields on the "current" attempt of
many, selected via `is_current`), EVERY row here is its own independent
post — the owner edits/approves/publishes THIS SPECIFIC row directly by
its own id, no "current" pointer involved.

`approved_title`/`approved_body`/`approved_cta_text` freeze the COMPLETE
approved content at approval time (GMB-6 Step 7) — not just `body`,
even though only `approved_body` is actually sent to Google as `summary`
in this phase (see `GmbPostType`'s own docstring for why CTA/offer/event
structured data can never be safely published yet): freezing the whole
approved shape now means a future phase that DOES publish more fields
never has to guess what "the approved CTA" was.

`google_post_resource_id` is the fully-qualified LocalPost resource name
Google returned on a successful create
("accounts/{a}/locations/{l}/localPosts/{p}") — the ONLY Google-returned
LocalPost data persisted (never a raw response body). Per the same "no
identifier exemption" policy GMB-2 locked for review/location
identifiers, this is treated as Business Profile API Content too, capped
by `google_post_content_expires_at` and opportunistically cleared past
that window (see `GmbPostGenerationAttemptRepository
._apply_content_expiry`) — even though, unlike a review, Sendlo itself
created this resource from the owner's own approved content, the
identifier is still literally "returned by a Business Profile API call,"
which is the plain-text trigger for the policy. `publish_error` mirrors
`GmbLocation.profile_sync_error`'s convention: one sanitized message,
never a raw Google response.

--- GMB-8: structured callToAction (OWNER-INPUT-ONLY) ---
`edited_cta_action_type`/`edited_cta_url` and
`approved_cta_action_type`/`approved_cta_url` are GMB-8 additions.
Deliberately NO generation-stage `cta_action_type`/`cta_url` columns
exist — the AI never produces structured CTA data (see
`GmbPostCtaActionType`'s own docstring), so there is no "AI-generated
original" value for `approve()` to ever fall back to; the effective
value is always sourced directly from `edited_*`, which is itself a
structural guard against fabrication, not just a validation rule.
`cta_text` remains entirely independent free display text — never
parsed into, and never a fallback for, either of these two fields.
`*_cta_action_type` is a PLAIN STRING column (not a native Postgres
enum), matching `GmbReview.reply_state`'s own reasoning: this is
Google's own growing enum (`GmbPostCtaActionType` only mirrors it for
request-schema validation), so no `ALTER TYPE ... ADD VALUE` migration
is ever needed if Google adds a new action type later.

--- GMB-10B-2: topic identity (structured, for rotation history) ---
`topic_kind`/`topic_key`/`topic_label` record WHAT REAL TOPIC actually
drove this generation — distinct from `title`/`body` (the model's own,
possibly-paraphrased wording) and from `input_snapshot` (redacted
structure/counts only, never the topic text). See
`app.services.post_topic_selection` for the selection algorithm and the
exact `topic_kind` values. All three are nullable and NEVER backfilled
for rows created before this migration — a pre-GMB-10B-2 row simply has
no recorded topic identity (`NULL` means "unclassified/historical," never
"no topic was used").

  - `topic_kind`: a plain string (not a native Postgres enum — same
    growth reasoning as `workflow_status`/`error_kind` above): one of
    `"MANUAL"`, `"GOOGLE_SERVICE_STRUCTURED"`, `"GOOGLE_SERVICE_FREE_FORM"`,
    `"GOOGLE_PRIMARY_CATEGORY"`, `"NONE"` (the existing safe "no topic at
    all" fallback, still explicitly recorded, not left ambiguous with a
    historical/unclassified row). GMB-11C: `"GOOGLE_PRIMARY_CATEGORY"` is
    historical only — the category is no longer selected as a topic.
  - `topic_key`: the STABLE identity used for least-recently-used
    rotation history — `structuredServiceItem.serviceTypeId` for
    `GOOGLE_SERVICE_STRUCTURED`, a stable `category`+`display_name`
    composite for `GOOGLE_SERVICE_FREE_FORM` (Google gives free-form
    services no id of their own — see
    `post_topic_selection.free_form_topic_key`), the category name
    itself for `GOOGLE_PRIMARY_CATEGORY`, and `NULL` for `MANUAL`/`NONE`
    (a manual topic's own text is never treated as a rotation candidate —
    §14 of the GMB-10B-2 brief).
  - `topic_label`: the human-readable text actually fed to
    `GMBPostGenerationInput.topic` for this attempt — the manual topic
    text itself, or the Google service/category display name at
    selection time. Historical/reproducibility only; rotation history
    keys off `topic_key`, never this field (a re-synced service's
    `display_name` can legitimately change without losing its identity).

--- GMB-10D: AI-generated thumbnail (provenance + storage reference) ---
`image_*` columns describe at most ONE generated thumbnail per attempt, kept
entirely separate from `title`/`body`/`cta_text` (image generation never
alters post text). All nullable and additive: `image_status IS NULL` means a
pre-GMB-10D row (never considered), see `GmbPostImageStatus` for the values.
`image_object_key` is the key inside the GMB post-images bucket — an OPAQUE,
HMAC-derived name (never the raw attempt id), deterministic per attempt so a
retry or a crash between upload and DB update overwrites the same object
instead of orphaning a new one. The public URL is derived from the key at
read time (never stored, so a base-URL change cannot leave stale URLs).
`image_origin` is always `"AI_GENERATED"` today (the field exists so a later
owner-uploaded image is distinguishable). `image_logo_applied` records
whether a verified brand logo was composited on. NO provider secret, prompt
text, or raw provider response is stored. Google publication of this image
is NOT part of this model yet (GMB-10E).

--- GMB-12C: asynchronous image job + observability ---
Five additive columns (migration `d4a7f3c9e281`). An interactive request in
`remote` mode only QUEUES the image (`image_status="PENDING"`,
`image_started_at IS NULL`); a worker claims it with a DB compare-and-swap that
sets `image_started_at` (the run's claim token) and increments
`image_attempt_count`. A PENDING row whose `image_started_at` is older than the
stale threshold belongs to a dead run and is recovered, at most
`GMB_POST_IMAGE_MAX_ATTEMPTS` runs in total, then finalized FAILED
(`RECOVERY_EXHAUSTED`). `image_rejection_reason` is the short image-validation
reason code (never provider text), `image_latency_ms` the last finished run's
duration, `image_provider_attempts` how many providers the router tried for
the stored image (> 1 = fallback). On a FAILED run `image_provider`/
`image_model` name the last provider tried when the error says so.

--- GMB-10E: Google media publication + crash-window marker ---
Two nullable columns; everything else 10E needs already exists (`image_*` for
the source thumbnail, `google_post_resource_id`/`published_at`/`publish_error`
for the publication).
  - `google_media_status`: what happened to the thumbnail at the Google
    publish (NULL = not published yet / published before 10E):
      `ATTACHED`  — a `media[]` PHOTO item was sent AND Google's response
                    carries a PHOTO media item;
      `UNCONFIRMED` — sent, but Google's response carried no PHOTO media item
                    (the text post exists; Google may process media later);
      `TEXT_ONLY_NO_IMAGE` — the post had no eligible image (image_status
                    not SUCCEEDED: none/SKIPPED/FAILED/PENDING/EXPIRED);
      `TEXT_ONLY_OBJECT_MISSING` — image_status SUCCEEDED but the stored
                    object is gone/mismatched;
      `TEXT_ONLY_INELIGIBLE` — the image failed a Google requirement or its
                    public URL is not fetchable (key not this attempt's,
                    non-JPEG, too small/large, no public base URL);
      `TEXT_ONLY_MEDIA_REJECTED` — Google definitively rejected the media
                    (400/422), so the text-only post was published instead.
    The submitted `sourceUrl` is never stored: it is derived from
    `image_object_key` at publish time (10D's dynamic-URL design).
  - `google_create_started_at`: set and COMMITTED immediately before every
    Google create call and cleared once an outcome is recorded. If it is
    still set (with no resource id) when a publish starts, a previous attempt
    crashed between "Google may have created the post" and "we recorded it" —
    the outcome is AMBIGUOUS, so the post is moved to `PUBLISH_UNKNOWN`
    instead of blindly creating a second Google post. Only `edit()` clears it.

Indexed by `(gmb_location_id, topic_key, created_at)` — the exact shape
`GmbPostGenerationAttemptRepository.get_last_used_at_for_topic_keys`
needs for its one bounded, location-scoped `DISTINCT ON` query (never one
query per candidate service, never one per historical post — see that
method's own docstring).
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, Integer, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import GmbPostGenerationStatus, GmbPostType
from sendlo_shared.models import TimestampMixin, UUIDPrimaryKeyMixin


class GmbPostGenerationAttempt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One independently generated Google Business Profile post draft."""

    __tablename__ = "gmb_post_generation_attempts"

    gmb_location_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey(f"{Base.metadata.schema}.gmb_locations.id"), nullable=False, index=True
    )

    post_type: Mapped[GmbPostType] = mapped_column(
        Enum(
            GmbPostType,
            name="gmb_post_type_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    status: Mapped[GmbPostGenerationStatus] = mapped_column(
        Enum(
            GmbPostGenerationStatus,
            name="gmb_post_generation_status_enum",
            schema=Base.metadata.schema,
            native_enum=True,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
    )
    # Plain string ops taxonomy (mirrors GmbReplyGenerationAttempt.error_kind).
    error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # GMB-11E (FAILED attempts only): the validator's machine-readable reason for
    # rejecting the model output (`error_kind` stays the coarse VALIDATION_ERROR /
    # MALFORMED_OUTPUT), and that output's normalised provider finish reason when
    # the provider supplied one — never invented.
    rejection_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)

    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    body_char_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cta_text: Mapped[str | None] = mapped_column(String(255), nullable=True)

    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    input_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    succeeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-6: owner workflow — see module docstring ---
    # Plain string, not a native Postgres enum — see `GmbPostWorkflowStatus`.
    workflow_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    edited_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    edited_cta_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # --- GMB-8: structured callToAction (owner-input-only) — see module docstring ---
    edited_cta_action_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    edited_cta_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_body: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_cta_text: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approved_cta_action_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approved_cta_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-6: publishing — see module docstring ---
    publish_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    publish_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    google_post_resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    google_post_content_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # --- GMB-12H-1: owner actions on the live Google post ---
    # Last confirmed in-place update (`PATCH`) / confirmed delete (or Google
    # 404) of the post's Google resource. Neither ever extends retention.
    google_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    google_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-12H-2: approval provenance / recurring-series auto-approval ---
    # `approved_by`: OWNER | AUTOMATION_RULE for the current `approved_*`
    # snapshot (NULL for approvals made before this column existed).
    # `automation_consent_id` / `automation_check_version`: the post consent and
    # automation check tier that authorized the latest system approval (kept as
    # evidence if that approval is later withdrawn). `automation_hold_reason`:
    # why the system did not approve, or withdrew, it (`GmbPostAutomationHoldReason`).
    approved_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    automation_consent_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_post_automation_consents.id", name="fk_gmb_post_attempts_automation_consent"),
        nullable=True,
    )
    automation_check_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    automation_hold_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- GMB-10D: AI-generated thumbnail — see module docstring ---
    image_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    image_origin: Mapped[str | None] = mapped_column(String(32), nullable=True)
    image_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    image_object_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image_content_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_logo_applied: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    image_error_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    image_generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # --- GMB-12C: async image job + observability — see module docstring ---
    image_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    image_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    image_rejection_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_provider_attempts: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    # --- GMB-10E: Google media publication — see module docstring ---
    google_media_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    google_create_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # --- GMB-10G: recurring-series link (nullable; NULL for every ordinary post) ---
    # The occurrence this draft was generated for. A partial unique index allows at
    # most ONE `SUCCEEDED` draft per occurrence (a crash / retry can never create a
    # second one); FAILED attempts are not linked. `ON DELETE SET NULL`: deleting an
    # obsolete future occurrence never deletes a draft post.
    series_occurrence_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(f"{Base.metadata.schema}.gmb_post_series_occurrences.id", ondelete="SET NULL", use_alter=True, name="fk_gmb_attempts_series_occurrence"),
        nullable=True,
    )

    # --- GMB-10B-2: topic identity — see module docstring ---
    topic_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    topic_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    topic_label: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index(
            "ix_gmb_gmb_post_generation_attempts_location_created",
            "gmb_location_id",
            "created_at",
        ),
        Index(
            "ix_gmb_post_generation_attempts_location_topic_key_created",
            "gmb_location_id",
            "topic_key",
            "created_at",
        ),
        Index("ix_gmb_post_generation_attempts_image_retention", "image_status", "image_generated_at"),
        # GMB-10G: at most one SUCCEEDED draft per recurring occurrence.
        Index(
            "uq_gmb_post_attempts_series_occurrence_succeeded",
            "series_occurrence_id",
            unique=True,
            postgresql_where=text("status = 'SUCCEEDED'"),
        ),
    )
