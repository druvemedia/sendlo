"""gmb_post_attempt_rejection_reason

GMB-11E: generation-attempt observability. Purely additive — two nullable
columns on `gmb.gmb_post_generation_attempts`:

  * `rejection_reason` — the stable, machine-readable validator reason
    (e.g. `insufficient_substance`, `unsupported_service`, `invalid_cta`) of a
    FAILED attempt whose model output was rejected. `error_kind` keeps its
    existing coarse value (`VALIDATION_ERROR` / `MALFORMED_OUTPUT`).
  * `finish_reason` — the provider's normalised finish reason (`stop`,
    `length`, `content_filter`, `other`) of that rejected output, when the
    provider supplied one; never invented.

Existing rows keep NULL. Downgrade drops exactly what upgrade added.

Revision ID: f3b9d27a6c15
Revises: e8a3c6d1f924
Create Date: 2026-09-29 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f3b9d27a6c15'
down_revision: Union[str, None] = 'e8a3c6d1f924'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_post_generation_attempts',
        sa.Column('rejection_reason', sa.String(length=64), nullable=True),
        schema='gmb',
    )
    op.add_column(
        'gmb_post_generation_attempts',
        sa.Column('finish_reason', sa.String(length=32), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_post_generation_attempts', 'finish_reason', schema='gmb')
    op.drop_column('gmb_post_generation_attempts', 'rejection_reason', schema='gmb')
