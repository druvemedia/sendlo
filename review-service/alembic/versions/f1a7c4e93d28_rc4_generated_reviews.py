"""rc4 — AI-generated customer review

Revision ID: f1a7c4e93d28
Revises: a9c3f5e21b64
Create Date: 2026-09-04 00:00:00.000000

Additive. One new enum type and one new table:

  - `generated_review_status_enum` (`SUCCEEDED`, `FAILED`)
  - `generated_reviews` — one row per AI-review generation *attempt* for a
    GOOGLE / 4-5 star session. Append-only; a partial-unique
    `(session_id) WHERE is_current` points at the latest successful
    attempt. Customer edits live in `edited_text` on the same row,
    separate from the immutable `generated_text`. `error_kind` is a plain
    string (ops taxonomy, no enum). `input_snapshot` is redacted (no
    verbatim customer words / answer text).

No change to `session_state_enum`, `review_sessions`, `review_collections`,
or any RC-1/2/3 object. RC-4 adds no new session state — generation status
lives only on `generated_reviews`.

Downgrade drops the table and type; it refuses (actionable RAISE) if any
`generated_reviews` row exists, since that would discard customer-visible
generated / edited text. `base -> head -> base -> head` is clean on a DB
with no RC-4 rows (true on a fresh CI database; CI never runs `downgrade`).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f1a7c4e93d28"
down_revision: Union[str, None] = "a9c3f5e21b64"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.execute(
        f"CREATE TYPE {SCHEMA}.generated_review_status_enum AS ENUM ('SUCCEEDED', 'FAILED')"
    )
    status_enum = postgresql.ENUM(
        name="generated_review_status_enum", schema=SCHEMA, create_type=False
    )

    op.create_table(
        "generated_reviews",
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("review_collection_id", sa.UUID(), nullable=False),
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("location_id", sa.UUID(), nullable=False),
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("status", status_enum, nullable=False),
        sa.Column("error_kind", sa.String(length=32), nullable=True),
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("generated_text", sa.Text(), nullable=True),
        sa.Column("generated_text_char_count", sa.Integer(), nullable=True),
        sa.Column("edited_text", sa.Text(), nullable=True),
        sa.Column("edited_text_char_count", sa.Integer(), nullable=True),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("input_hash", sa.String(length=64), nullable=True),
        sa.Column("input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("question_set_version_ids", postgresql.ARRAY(sa.UUID()), nullable=False),
        sa.Column("service_ids", postgresql.ARRAY(sa.UUID()), nullable=False),
        sa.Column("succeeded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint(
            "session_id", "attempt", name="uq_review_generated_reviews_session_attempt"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "uq_review_generated_reviews_current",
        "generated_reviews",
        ["session_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("is_current"),
    )
    op.create_index(
        "ix_review_generated_reviews_session_id", "generated_reviews", ["session_id"], schema=SCHEMA
    )
    op.create_index(
        "ix_review_generated_reviews_review_collection_id",
        "generated_reviews",
        ["review_collection_id"],
        schema=SCHEMA,
    )
    op.create_index(
        "ix_review_generated_reviews_business_id", "generated_reviews", ["business_id"], schema=SCHEMA
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {SCHEMA}.generated_reviews) THEN
            RAISE EXCEPTION 'Cannot downgrade rc4: {SCHEMA}.generated_reviews has rows (customer-visible generated/edited text). Archive them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index("ix_review_generated_reviews_business_id", table_name="generated_reviews", schema=SCHEMA)
    op.drop_index(
        "ix_review_generated_reviews_review_collection_id",
        table_name="generated_reviews",
        schema=SCHEMA,
    )
    op.drop_index("ix_review_generated_reviews_session_id", table_name="generated_reviews", schema=SCHEMA)
    op.drop_index("uq_review_generated_reviews_current", table_name="generated_reviews", schema=SCHEMA)
    op.drop_table("generated_reviews", schema=SCHEMA)
    op.execute(f"DROP TYPE IF EXISTS {SCHEMA}.generated_review_status_enum")
