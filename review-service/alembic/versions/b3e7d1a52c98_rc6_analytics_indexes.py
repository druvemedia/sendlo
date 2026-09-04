"""rc6 — owner analytics supporting indexes

Revision ID: b3e7d1a52c98
Revises: c4d8e02f9a15
Create Date: 2026-09-04 00:00:00.000000

Additive, index-only. RC-6 owner analytics runs date-range group-by
queries over the existing RC-1..RC-5 operational tables; these composite
`(campaign_id, <timestamp>)` indexes keep those scans index-bound. No new
table, no enum, no column, no data change.

Fully reversible — `downgrade()` drops exactly these six indexes. No data
guard is needed (index DDL is safe). `base -> head -> base -> head` is
clean.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b3e7d1a52c98"
down_revision: Union[str, None] = "c4d8e02f9a15"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"

_INDEXES = [
    ("ix_review_sessions_campaign_created", "review_sessions", ["campaign_id", "started_at"]),
    ("ix_review_sessions_campaign_rated", "review_sessions", ["campaign_id", "rated_at"]),
    (
        "ix_review_generated_reviews_campaign_created",
        "generated_reviews",
        ["campaign_id", "created_at"],
    ),
    ("ix_review_handoffs_campaign_created", "review_handoffs", ["campaign_id", "created_at"]),
    (
        "ix_review_collections_campaign_submitted",
        "review_collections",
        ["campaign_id", "submitted_at"],
    ),
    (
        "ix_review_private_feedback_campaign_submitted",
        "private_feedback",
        ["campaign_id", "submitted_at"],
    ),
]


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols, schema=SCHEMA)


def downgrade() -> None:
    for name, table, _cols in reversed(_INDEXES):
        op.drop_index(name, table_name=table, schema=SCHEMA)
