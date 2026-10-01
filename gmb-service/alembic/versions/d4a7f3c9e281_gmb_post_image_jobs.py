"""gmb_post_image_jobs

GMB-12C: five purely additive columns on `gmb_post_generation_attempts` for
the asynchronous thumbnail job and its observability (see
`GmbPostGenerationAttempt`'s module docstring):

  * `image_attempt_count` — how many times an image run was started for this
    attempt (bounds stale-PENDING recovery). NOT NULL, server default 0, so
    existing rows read as "never started" without a backfill.
  * `image_started_at` — when the current/last image run started; NULL on a
    PENDING row means "queued, not started". Also the run's claim token.
  * `image_rejection_reason` — the short image-validation reason code
    (e.g. `too_small`) when an image was rejected; never provider text.
  * `image_latency_ms` — duration of the last finished image run.
  * `image_provider_attempts` — providers tried by the router on the last
    successful chain (> 1 means a fallback occurred).

Nothing existing is altered or dropped; no backfill. The downgrade drops
exactly these five columns.

Revision ID: d4a7f3c9e281
Revises: c5e8a2f71d09
Create Date: 2026-10-01 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd4a7f3c9e281'
down_revision: Union[str, None] = 'c5e8a2f71d09'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_post_generation_attempts'


def upgrade() -> None:
    op.add_column(
        _T, sa.Column('image_attempt_count', sa.Integer(), nullable=False, server_default=sa.text('0')), schema='gmb'
    )
    op.add_column(_T, sa.Column('image_started_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('image_rejection_reason', sa.String(length=64), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('image_latency_ms', sa.Integer(), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('image_provider_attempts', sa.SmallInteger(), nullable=True), schema='gmb')


def downgrade() -> None:
    op.drop_column(_T, 'image_provider_attempts', schema='gmb')
    op.drop_column(_T, 'image_latency_ms', schema='gmb')
    op.drop_column(_T, 'image_rejection_reason', schema='gmb')
    op.drop_column(_T, 'image_started_at', schema='gmb')
    op.drop_column(_T, 'image_attempt_count', schema='gmb')
