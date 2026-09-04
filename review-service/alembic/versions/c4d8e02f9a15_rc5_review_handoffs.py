"""rc5 — copy + Google redirect handoff

Revision ID: c4d8e02f9a15
Revises: f1a7c4e93d28
Create Date: 2026-09-04 00:00:00.000000

Additive. One new table `review.review_handoffs` — one row per session,
recording that the customer copied their finished review and/or was handed
the business's Google review link. Counts, first/last timestamps, the
`generated_reviews.id` current at the time, and a snapshot of the URL the
customer was sent to. **No review text** (that stays immutably on
`generated_reviews`). **No Google API state** — Sendlo does not submit to
Google.

No new enum type. No change to `session_state_enum`, `review_sessions`,
`review_collections`, `generated_reviews`, or any RC-1/2/3/4 object.

Downgrade drops the table and **refuses (actionable RAISE)** if any row
exists (it would discard customer copy/redirect handoff records).
`base -> head -> base -> head` is clean on a DB with no RC-5 rows (true on
a fresh CI database; CI never runs `downgrade`).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4d8e02f9a15"
down_revision: Union[str, None] = "f1a7c4e93d28"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.create_table(
        "review_handoffs",
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("review_collection_id", sa.UUID(), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("location_id", sa.UUID(), nullable=False),
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column("copied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_copied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("copy_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("copied_generated_review_id", sa.UUID(), nullable=True),
        sa.Column("redirected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_redirected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("redirect_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("redirected_generated_review_id", sa.UUID(), nullable=True),
        sa.Column("google_review_url", sa.String(length=2048), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], [f"{SCHEMA}.review_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["review_collection_id"], [f"{SCHEMA}.review_collections.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["campaign_id"], [f"{SCHEMA}.campaigns.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["location_id"], [f"{SCHEMA}.locations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["business_id"], [f"{SCHEMA}.businesses.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", name="uq_review_review_handoffs_session"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_review_review_handoffs_business_id", "review_handoffs", ["business_id"], schema=SCHEMA
    )
    op.create_index(
        "ix_review_review_handoffs_campaign_id", "review_handoffs", ["campaign_id"], schema=SCHEMA
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {SCHEMA}.review_handoffs) THEN
            RAISE EXCEPTION 'Cannot downgrade rc5: {SCHEMA}.review_handoffs has rows (customer copy/redirect handoff records). Archive them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index("ix_review_review_handoffs_campaign_id", table_name="review_handoffs", schema=SCHEMA)
    op.drop_index("ix_review_review_handoffs_business_id", table_name="review_handoffs", schema=SCHEMA)
    op.drop_table("review_handoffs", schema=SCHEMA)
