"""GAP-3: response shapes for the owner reviews / private-feedback inbox.

Two distinct item types, one per authoritative source table — deliberately
NOT merged into one polymorphic "activity" shape, since `ReviewCollection`
(GOOGLE branch) and `PrivateFeedback` (PRIVATE branch) carry genuinely
different content and the PRIVATE branch never runs the RC-2 questionnaire
at all (no services selected, no questionnaire version, no AI generation,
no handoff) — see `SessionState` in `app/models/enums.py`. Inventing shared
fields for data that structurally cannot exist on one branch would be
misleading, not simplifying.

Content boundary: no `ip_hash` / `device` / `referrer` / `session_token` /
`public_token` / raw `input_snapshot`. `ReviewCollection.customer_words`
(the private source text an owner never needs — the customer-facing
`generated_text`/`edited_text` is what matters to them) is likewise never
exposed here, matching the task's explicit owner-facing field list.
"""

import uuid
from datetime import datetime

from pydantic import BaseModel


class InboxSelectedService(BaseModel):
    service_id: uuid.UUID
    slug: str
    name: str
    question_set_version_id: uuid.UUID


class InboxHandoffStatus(BaseModel):
    copied: bool
    copied_at: datetime | None
    redirected: bool
    redirected_at: datetime | None


class ReviewInboxItem(BaseModel):
    """One GOOGLE-branch (4-5 star) review activity record."""

    id: uuid.UUID
    session_id: uuid.UUID
    campaign_id: uuid.UUID
    location_id: uuid.UUID
    rating: int
    submission_status: str  # ReviewSession.state at read time
    generation_status: str | None  # current attempt's GeneratedReviewStatus, None if never attempted
    generated_text: str | None
    edited_text: str | None
    services_selected: list[InboxSelectedService]
    google_redirect: InboxHandoffStatus
    created_at: datetime


class FeedbackInboxItem(BaseModel):
    """One PRIVATE-branch (1-3 star) private-feedback record. The PRIVATE
    branch never runs the questionnaire, so there is no services/version
    reference and no generated-review/handoff data to attach — those
    fields simply do not exist for this branch, not merely omitted."""

    id: uuid.UUID
    session_id: uuid.UUID
    campaign_id: uuid.UUID
    location_id: uuid.UUID
    rating: int
    submission_status: str
    feedback_text: str
    created_at: datetime
