"""gmb_reply_provenance

GMB-9C: adds provenance/publish-ownership columns to
`gmb_reply_generation_attempts` — `origin` (who/what created the
attempt), `approved_by` (who/what approved its current text), and
`published_text` (the exact text last confirmed as Sendlo's own
successful Google publication for this attempt — see
`GmbReplyGenerationAttempt`'s own module docstring for why `publish()`
needs this to safely let an owner replace their OWN earlier reply
without risking overwriting a foreign one). Purely additive; nothing
existing is altered or dropped.

Backfill (deterministic, derived only from data this schema already
persists — no value is invented):
  - `origin`: every row that exists before this migration was created by
    a manual, owner-triggered `generate()`/`regenerate()` call (GMB-9C is
    the first phase to add any other origin) — the column's own
    `'OWNER'` server default backfills every existing row when the
    column is added (a constant-default `ADD COLUMN` is a metadata-only
    operation on Postgres 11+, not a table rewrite), so no separate
    UPDATE is needed for it.
  - `approved_by`: set to `'OWNER'` for exactly the rows where
    `approved_at IS NOT NULL` — the existing, exact signal that the
    business owner's own `approve()` action happened for this attempt,
    regardless of what happened afterward (a later edit, a failed or
    conflicted publish, ...). Every other row (never approved) keeps
    `NULL`.
  - `published_text`: set to the row's own `approved_text` for exactly
    the rows where `published_at IS NOT NULL` — the existing, exact
    signal that a past successful publish confirmed Google's reply
    matched `approved_text` exactly (see
    `GmbReplyGenerationService._mark_published`, unchanged by this
    migration). `approved_text` is therefore the only historically
    correct value for what was actually published. Every other row
    (never successfully published) keeps `NULL`.

Revision ID: 3305f1c0e778
Revises: c4e7a91b5d30
Create Date: 2026-09-21 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '3305f1c0e778'
down_revision: Union[str, None] = 'c4e7a91b5d30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('origin', sa.String(length=32), server_default='OWNER', nullable=False),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('approved_by', sa.String(length=32), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_reply_generation_attempts',
        sa.Column('published_text', sa.Text(), nullable=True),
        schema='gmb',
    )

    # Deterministic backfill from existing, exact signals only — see the
    # module docstring above for why each WHERE clause is safe.
    op.execute(
        "UPDATE gmb.gmb_reply_generation_attempts "
        "SET approved_by = 'OWNER' "
        "WHERE approved_at IS NOT NULL"
    )
    op.execute(
        "UPDATE gmb.gmb_reply_generation_attempts "
        "SET published_text = approved_text "
        "WHERE published_at IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column('gmb_reply_generation_attempts', 'published_text', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'approved_by', schema='gmb')
    op.drop_column('gmb_reply_generation_attempts', 'origin', schema='gmb')
