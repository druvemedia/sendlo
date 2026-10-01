"""gmb_occurrence_generation_block_reason

GMB-11F: pre-generation failure fidelity. Purely additive — one nullable
column on `gmb.gmb_post_series_occurrences`:

  * `generation_block_reason` — a stable `GmbPostGenerationBlockReason` code
    (e.g. `NO_TOPIC_AVAILABLE`) when an occurrence's latest generation try was
    refused BEFORE any AI call, so no generation-attempt row exists for it.

Existing rows keep NULL; no data is rewritten. Downgrade drops exactly what
upgrade added.

Revision ID: a7c2e5d91b34
Revises: f3b9d27a6c15
Create Date: 2026-09-29 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a7c2e5d91b34'
down_revision: Union[str, None] = 'f3b9d27a6c15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_post_series_occurrences',
        sa.Column('generation_block_reason', sa.String(length=48), nullable=True),
        schema='gmb',
    )


def downgrade() -> None:
    op.drop_column('gmb_post_series_occurrences', 'generation_block_reason', schema='gmb')
