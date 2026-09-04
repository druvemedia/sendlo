"""rc7 — retention: redaction marker + supporting indexes

Revision ID: d9a4c7e10b62
Revises: b3e7d1a52c98
Create Date: 2026-09-04 00:00:00.000000

Additive. RC-7 ships the `review-retention-worker`, which (1) redacts
customer free-text and weak session identifiers from sessions whose
retention anchor is older than the configured window and (2) prunes
long-PUBLISHED `review_outbox` rows. **No session row is ever deleted.**

This migration adds only:

  - `review_sessions.redacted_at TIMESTAMPTZ NULL` — the single idempotency
    marker. `redacted_at IS NOT NULL` means that session's customer-content
    cleanup has completed. There is no per-child marker.
  - The existing global `UNIQUE (session_token)` constraint is replaced by
    a **partial** unique index `WHERE redacted_at IS NULL`. Redaction blanks
    `session_token` to '' (the column is NOT NULL); the partial index keeps
    uniqueness for every live session while letting many redacted rows share
    the '' sentinel. No public code path ever looks a session up by ''.
  - `ix_review_sessions_redact_candidates (started_at) WHERE redacted_at IS NULL`
    — bounds the redact-candidate scan.
  - `ix_review_outbox_published_processed (processed_at) WHERE processing_status = 'PUBLISHED'`
    — bounds the outbox-prune scan.

No new table, no enum change, no `session_state_enum` change, no change to
`generated_reviews` or any RC-1..RC-6 object other than the additive
`review_sessions.redacted_at` column and the `session_token` uniqueness
reshape.

Downgrade restores the plain `UNIQUE (session_token)` constraint and drops
the column + three indexes. It **refuses (actionable RAISE)** if any
`session_token` value is duplicated (which redaction to '' would cause),
since restoring a global unique constraint over that data is impossible.
`base -> head -> base -> head` is clean on a DB with no redacted rows (true
on a fresh CI database; CI never runs `downgrade`).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d9a4c7e10b62"
down_revision: Union[str, None] = "b3e7d1a52c98"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.add_column(
        "review_sessions",
        sa.Column("redacted_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )

    # Global unique constraint -> partial unique index (live sessions only).
    op.drop_constraint(
        "uq_review_sessions_session_token", "review_sessions", schema=SCHEMA, type_="unique"
    )
    op.create_index(
        "uq_review_sessions_session_token",
        "review_sessions",
        ["session_token"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("redacted_at IS NULL"),
    )

    op.create_index(
        "ix_review_sessions_redact_candidates",
        "review_sessions",
        ["started_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("redacted_at IS NULL"),
    )
    op.create_index(
        "ix_review_outbox_published_processed",
        "review_outbox",
        ["processed_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("processing_status = 'PUBLISHED'"),
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM {SCHEMA}.review_sessions
            GROUP BY session_token HAVING count(*) > 1
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade rc7: {SCHEMA}.review_sessions has duplicate session_token values (redaction blanks them to ''''). A global UNIQUE (session_token) cannot be restored over this data.';
          END IF;
        END $$;
        """
    )

    op.drop_index(
        "ix_review_outbox_published_processed", table_name="review_outbox", schema=SCHEMA
    )
    op.drop_index(
        "ix_review_sessions_redact_candidates", table_name="review_sessions", schema=SCHEMA
    )
    op.drop_index("uq_review_sessions_session_token", table_name="review_sessions", schema=SCHEMA)
    op.create_unique_constraint(
        "uq_review_sessions_session_token", "review_sessions", ["session_token"], schema=SCHEMA
    )

    op.drop_column("review_sessions", "redacted_at", schema=SCHEMA)
