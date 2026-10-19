"""Request/response schemas for AI-COMMON-4's post-generation endpoints,
plus GMB-6's owner edit/approve/publish endpoints.

`GmbPostGenerateRequest.post_type` is typed as `GmbPostType` so FastAPI/
Pydantic rejects an unknown post type with a 422 before the request ever
reaches the service (satisfies the "valid post type" validation
requirement structurally, not with hand-written code).

`GmbPostResponse` never carries `input_hash`, `input_snapshot`, or
`error_kind` — same principle as `GmbReplyResponse` (AI-COMMON-3):
informational fields only, never internal diagnostics. `title`/`body`/
`cta_text` remain the ORIGINAL AI-generated content (unchanged contract);
`edited_*`/`approved_*` are GMB-6 additions exposing the owner's own edit
and the frozen approval separately, same shape as `GmbReplyResponse`'s
`approved_text`. `google_post_resource_id` is deliberately NOT exposed —
same "internal Google resource addressing detail, not user-facing"
precedent already set for `google_review_resource`/`google_account_resource`.

GMB-8: `GmbPostEditRequest.cta_action_type`/`cta_url` are OWNER-INPUT-ONLY
structured `callToAction` fields, entirely independent of `cta_text` (see
`GmbPostCtaActionType`'s own docstring — never parsed from, and never a
fallback to/from, `cta_text`). `cta_action_type` is typed as
`GmbPostCtaActionType` so an unknown action type is rejected with a 422
before the request reaches the service, same structural-validation
principle as `post_type` above. Full-replace PUT semantics apply exactly
like every other field on this request: omitting these fields (or sending
`null`) means "no structured CTA," including clearing a previously-set
one — never a silent "leave unchanged."
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.core.config import get_settings
from app.schemas.post_schedule import GmbPostScheduleResponse
from app.schemas.post_series import GmbPostSeriesRef
from enum import Enum

from app.models.enums import GmbPostCtaActionType, GmbPostGenerationStatus, GmbPostType
from sendlo_shared.utils import utcnow


class GmbPostGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    post_type: GmbPostType
    topic: str | None = None
    details: str | None = None
    cta_text: str | None = None
    offer_details: str | None = None
    event_details: str | None = None


class GmbPublicationCheck(BaseModel):
    """GMB-12I-1 (read-only, route-filled, PUBLISH_UNKNOWN posts only): the latest
    completed "Check Google" result. Never carries a Google resource id."""

    outcome: str  # FOUND_LINKED | FOUND_EXPIRED | NOT_FOUND | AMBIGUOUS | FAILED
    reason: str | None = None  # classified reason for FAILED
    checked_at: datetime
    can_mark_not_published: bool



class GmbPostListView(str, Enum):
    """POST-MGMT-1: the owner-facing views of `GET /gmb/locations/{id}/posts?status=`.
    Which workflow states each contains is defined once, in
    `gmb_post_generation_attempt_repository.POST_LIST_VIEWS`."""

    ALL = "all"
    DRAFTS = "drafts"
    PENDING = "pending"
    PUBLISHED = "published"
    ATTENTION = "attention"
    REMOVED = "removed"
    DISCARDED = "discarded"


class GmbPostResponse(BaseModel):
    id: UUID
    gmb_location_id: UUID
    post_type: GmbPostType
    title: str | None
    body: str | None
    cta_text: str | None
    provider: str | None
    model: str | None
    created_at: datetime
    # POST-MGMT-1 (additive): the AI generation outcome, SUCCEEDED | FAILED. A
    # FAILED attempt has no text and no workflow state — it is not a draft.
    status: GmbPostGenerationStatus

    # --- GMB-6: owner workflow ---
    workflow_status: str | None  # GENERATED | EDITED | APPROVED | PUBLISHED | PUBLISH_FAILED | PUBLISH_UNKNOWN | UNPUBLISHED | DISCARDED
    edited_title: str | None
    edited_body: str | None
    edited_cta_text: str | None
    edited_at: datetime | None
    approved_title: str | None
    approved_body: str | None
    approved_cta_text: str | None
    approved_at: datetime | None
    published_at: datetime | None
    publish_error: str | None

    # --- GMB-8: structured callToAction (owner-input-only) ---
    edited_cta_action_type: str | None
    edited_cta_url: str | None
    approved_cta_action_type: str | None
    approved_cta_url: str | None

    # --- GMB-10D: AI-generated thumbnail (additive, read-only) ---
    # `image_status` is NULL for a post with no image requested (feature off
    # or created before GMB-10D); otherwise SKIPPED | PENDING | SUCCEEDED |
    # FAILED | EXPIRED. `image_url` is the public URL of the stored thumbnail,
    # present only when SUCCEEDED. The storage key itself is never serialised
    # (it is an internal field, excluded), nor is any provider/model detail.
    image_status: str | None = None
    image_object_key: str | None = Field(default=None, exclude=True)

    # --- GMB-10E: what happened to the thumbnail at publication (additive) ---
    # NULL until a publish outcome is recorded; then ATTACHED |
    # UNCONFIRMED | TEXT_ONLY_NO_IMAGE | TEXT_ONLY_INELIGIBLE |
    # TEXT_ONLY_OBJECT_MISSING | TEXT_ONLY_MEDIA_REJECTED. Never carries a URL, key or bucket.
    google_media_status: str | None = None

    # --- GMB-10F (additive, read-only): the post's most recent one-time schedule ---
    # `null` for a never-scheduled post, and also when the latest schedule was
    # CANCELLED (the post is then effectively unscheduled; the cancel/edit/
    # publish-now response that cancelled it already told the client). Filled by
    # the route layer (`app/api/v1/posts.py`), never a database column here.
    schedule: GmbPostScheduleResponse | None = None

    # --- GMB-10G (additive, read-only): the recurring series slot this post was
    # generated for, or `null` for an ordinary (non-recurring) post. Filled by the
    # route layer, never a column here.
    series: GmbPostSeriesRef | None = None

    # --- GMB-C2-2 (additive, read-only): the occurrence this draft was generated
    # for, straight from the post's own column. It is written in the SAME commit as
    # the draft (`GmbPostGenerationService.generate`), so it is present from the
    # moment the draft exists — before the worker links the slot to it — and a client
    # can tell the draft and the slot are the same work. NULL for an ordinary post.
    # (A partial unique index allows at most one SUCCEEDED draft per occurrence.)
    series_occurrence_id: UUID | None = None

    # --- GMB-12H-1 (additive, read-only): live Google post actions ---
    # Timestamps of the last confirmed in-place Google update and of the
    # confirmed unpublish. The resource id itself stays internal (excluded);
    # clients use the two `can_*` flags, never their own state logic.
    google_updated_at: datetime | None = None
    google_deleted_at: datetime | None = None

    # --- GMB-12H-2 (additive, read-only): approval provenance ---
    # OWNER | AUTOMATION_RULE (NULL for approvals made before 12H-2), and the
    # classified reason the system did not approve, or withdrew, a series draft.
    approved_by: str | None = None
    automation_hold_reason: str | None = None

    # --- GMB-12I-1 (additive, read-only): latest "Check Google" result for a
    # PUBLISH_UNKNOWN post; filled by the route layer, `null` otherwise.
    publication_check: GmbPublicationCheck | None = None
    google_post_resource_id: str | None = Field(default=None, exclude=True)
    google_post_content_expires_at: datetime | None = Field(default=None, exclude=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def google_post_may_exist(self) -> bool:
        """POST-SAFE-1 (additive, read-only): a failed publish left a Google post
        that may be live (the resource id stays internal). While true, edit and
        discard are refused with 409 `GOOGLE_POST_MAY_EXIST`; retrying the
        approved text stays safe (it reconciles, never creates)."""
        return self.workflow_status == "PUBLISH_FAILED" and bool(self.google_post_resource_id)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_update_on_google(self) -> bool:
        return self.can_unpublish_from_google and self.post_type == GmbPostType.UPDATE

    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_unpublish_from_google(self) -> bool:
        if self.workflow_status != "PUBLISHED" or not self.google_post_resource_id:
            return False
        # an id past its retention bound is about to be cleared: not actionable
        return self.google_post_content_expires_at is None or self.google_post_content_expires_at > utcnow()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def image_url(self) -> str | None:
        if self.image_status != "SUCCEEDED" or not self.image_object_key:
            return None
        return f"{get_settings().gmb_post_image_public_base_url.rstrip('/')}/{self.image_object_key}"

    model_config = ConfigDict(from_attributes=True)


class GmbPostEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    body: str = Field(min_length=1)
    cta_text: str | None = None
    cta_action_type: GmbPostCtaActionType | None = None
    cta_url: str | None = Field(default=None, max_length=2048)


class GmbPostMarkNotPublishedRequest(BaseModel):
    """GMB-12I-1: the owner's explicit confirmation is part of the request."""

    model_config = ConfigDict(extra="forbid")

    confirm: bool


class GmbPostGoogleUpdateRequest(GmbPostEditRequest):
    """GMB-12H-1: the complete new content for `POST /gmb/posts/{id}/google-update`
    — same fields and full-replace semantics as an edit; sending it is the
    owner's approval of exactly this content for the live Google post."""
