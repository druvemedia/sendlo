"""rc3 — private feedback + review collection

Revision ID: a9c3f5e21b64
Revises: e5b2c8d10f47
Create Date: 2026-09-03 00:00:00.000000

Additive. Adds the two terminal `session_state_enum` values
(`PRIVATE_FEEDBACK_SUBMITTED`, `REVIEW_COLLECTED`) and two tables:

  - `private_feedback`    — the 1-3 star (PRIVATE) route's completion row
  - `review_collections`  — the 4-5 star (GOOGLE) route's completion row,
                            holding the customer's own words as source
                            content (no generated/AI columns)

Each has a `unique(session_id)` backstop against a duplicate submission.
All FKs are same-schema (`review`) with `ondelete=CASCADE` — no
cross-schema foreign key.

`ADD VALUE` runs inside the migration transaction (safe on PG 12+ because
the new values are not *used* in the same transaction — the new tables do
not default to them).

Downgrade drops both tables and rebuilds `session_state_enum` without the
two RC-3 values (Postgres cannot drop an enum value in place). It refuses
loudly if any `review_sessions` row already holds an RC-3 state, so a
downgrade never silently rewrites a live customer session. The
`base -> head -> base -> head` roundtrip is therefore only clean on a DB
with no RC-3 session data (true on a fresh CI database; CI never runs
`downgrade`).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9c3f5e21b64"
down_revision: Union[str, None] = "e5b2c8d10f47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def _completion_table(name: str, text_col: str, count_col: str) -> None:
    op.create_table(
        name,
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("location_id", sa.UUID(), nullable=False),
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column(text_col, sa.Text(), nullable=False),
        sa.Column(count_col, sa.Integer(), nullable=False),
        sa.Column(
            "submitted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], [f"{SCHEMA}.review_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["campaign_id"], [f"{SCHEMA}.campaigns.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["location_id"], [f"{SCHEMA}.locations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["business_id"], [f"{SCHEMA}.businesses.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", name=f"uq_review_{name}_session"),
        schema=SCHEMA,
    )
    op.create_index(f"ix_review_{name}_business_id", name, ["business_id"], schema=SCHEMA)
    op.create_index(f"ix_review_{name}_campaign_id", name, ["campaign_id"], schema=SCHEMA)


def upgrade() -> None:
    for value in ("PRIVATE_FEEDBACK_SUBMITTED", "REVIEW_COLLECTED"):
        op.execute(f"ALTER TYPE {SCHEMA}.session_state_enum ADD VALUE IF NOT EXISTS '{value}'")

    _completion_table("private_feedback", "feedback_text", "feedback_char_count")
    _completion_table("review_collections", "customer_words", "customer_words_char_count")


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM {SCHEMA}.review_sessions
            WHERE state::text IN ('PRIVATE_FEEDBACK_SUBMITTED', 'REVIEW_COLLECTED')
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade rc3: {SCHEMA}.review_sessions rows hold RC-3 states. Archive/resolve them before downgrading.';
          END IF;
        END $$;
        """
    )

    op.drop_index("ix_review_review_collections_campaign_id", table_name="review_collections", schema=SCHEMA)
    op.drop_index("ix_review_review_collections_business_id", table_name="review_collections", schema=SCHEMA)
    op.drop_table("review_collections", schema=SCHEMA)
    op.drop_index("ix_review_private_feedback_campaign_id", table_name="private_feedback", schema=SCHEMA)
    op.drop_index("ix_review_private_feedback_business_id", table_name="private_feedback", schema=SCHEMA)
    op.drop_table("private_feedback", schema=SCHEMA)

    # Rebuild session_state_enum without the RC-3 values (back to the
    # post-RC-2 value set). Postgres has no DROP VALUE.
    op.execute(f"ALTER TABLE {SCHEMA}.review_sessions ALTER COLUMN state DROP DEFAULT")
    op.execute(f"ALTER TYPE {SCHEMA}.session_state_enum RENAME TO session_state_enum_old")
    op.execute(
        f"CREATE TYPE {SCHEMA}.session_state_enum AS ENUM "
        "('STARTED', 'RATED', 'SERVICE_SELECTED', 'ANSWERING', 'QUESTIONNAIRE_COMPLETED', "
        "'COMPLETED', 'ABANDONED')"
    )
    op.execute(
        f"ALTER TABLE {SCHEMA}.review_sessions ALTER COLUMN state TYPE {SCHEMA}.session_state_enum "
        f"USING state::text::{SCHEMA}.session_state_enum"
    )
    op.execute(f"ALTER TABLE {SCHEMA}.review_sessions ALTER COLUMN state SET DEFAULT 'STARTED'")
    op.execute(f"DROP TYPE {SCHEMA}.session_state_enum_old")
