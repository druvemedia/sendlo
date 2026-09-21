"""gmb_reply_automation_attempt_fields

GMB-9F: three purely additive, nullable columns on
`gmb_reply_generation_attempts` — the minimum schema this phase's
automation worker needs, beyond what GMB-9C (`origin`/`approved_by`/
`published_text`) and GMB-9D (`gmb_reply_automation_consents`) already
provide. Nothing existing is altered, dropped, or renamed; no new table;
no cross-schema FK.

  - `review_revision_snapshot` (nullable timestamptz): the review's OWN
    `google_update_time` at the moment THIS attempt was generated — lets
    the final pre-publish recheck detect "the review's content changed
    since we drafted this reply" (the review-content-change race) without
    re-reading or re-diffing the review text itself.
  - `star_rating_snapshot` (nullable smallint): the review's OWN
    `star_rating` at generation time — same purpose, for the
    rating-change race (a 5-star review edited down to 2 stars between
    generation and publish must never be auto-published).
  - `hold_reason` (nullable varchar(64)): why an automation attempt did
    NOT reach `PUBLISHED` — a plain string, not a native Postgres enum
    (same reasoning as `workflow_status`/`origin`/`approved_by`: this set
    is expected to grow, and a plain string needs no `ALTER TYPE ... ADD
    VALUE` migration to gain a new value). `NULL` for every attempt that
    either isn't automation's or did succeed. Never set by the manual
    owner flow (`generate`/`edit`/`approve`/`publish`), which is
    untouched by this migration.

Deliberately does NOT duplicate GMB-9C's `origin`/`approved_by`/
`published_text` (already sufficient to distinguish an automation attempt
from an owner one, including for attempt-cap accounting — see
`GmbReplyGenerationAttemptRepository.count_for_review_by_origin`) or
GMB-9D's consent table. No new workflow states are added —
`workflow_status` keeps using exactly `GmbReplyWorkflowStatus`'s existing
GENERATED/EDITED/APPROVED/PUBLISHED/PUBLISH_FAILED/CONFLICT values; a held
automation attempt is represented as an existing state (most often
`GENERATED`) plus a non-NULL `hold_reason`, never a new state value.

Revision ID: c7a2f5e91b04
Revises: 8b4f2a6e9c31
Create Date: 2026-09-21 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c7a2f5e91b04'
down_revision: Union[str, None] = '8b4f2a6e9c31'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('review_revision_snapshot', sa.DateTime(timezone=True), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('star_rating_snapshot', sa.SmallInteger(), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('hold_reason', sa.String(length=64), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_reply_generation_attempts', 'hold_reason', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'star_rating_snapshot', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'review_revision_snapshot', schema='gmb')
