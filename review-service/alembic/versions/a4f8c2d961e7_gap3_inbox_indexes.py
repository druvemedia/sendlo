"""gap3 — owner inbox supporting indexes

Revision ID: a4f8c2d961e7
Revises: e1c4a9d7f2b3
Create Date: 2026-09-11 00:00:00.000000

GAP-3 (owner reviews / private-feedback inbox): the inbox's primary query
path filters `WHERE business_id = :business_id [AND campaign_id = ...]`
ordered by `submitted_at DESC, id DESC` (see
`app/repositories/review_inbox_repository.py`). Both tables already have a
single-column `business_id` index and a `(campaign_id, submitted_at)`
composite (from `b3e7d1a52c98`, for RC-6 analytics) — neither is
sort-optimal for the business-wide, no-campaign-filter case, which is the
inbox's default view. This adds the missing `(business_id, submitted_at)`
composite on both tables so that path stays index-bound.

Additive, index-only. No new table, no enum, no column, no data change.
Fully reversible — `downgrade()` drops exactly these two indexes.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4f8c2d961e7"
down_revision: Union[str, None] = "e1c4a9d7f2b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"

_INDEXES = [
    (
        "ix_review_collections_business_submitted",
        "review_collections",
        ["business_id", "submitted_at"],
    ),
    (
        "ix_review_private_feedback_business_submitted",
        "private_feedback",
        ["business_id", "submitted_at"],
    ),
]


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols, schema=SCHEMA)


def downgrade() -> None:
    for name, table, _cols in reversed(_INDEXES):
        op.drop_index(name, table_name=table, schema=SCHEMA)
