"""add platform to oauth_states

Revision ID: a1b2c3d4e5f6
Revises: e5a1c9d3f728
Create Date: 2026-08-10 00:00:00.000000

Adds `platform` to `oauth_states` — which client (web/ios/android) started
this connect attempt, so the callback can 302 the user back to the right
place after Meta redirects it to the backend. Backfilled `'web'` for any
row that predates this column (harmless — such rows are always already
expired/used by the time this migration would run against real data).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, None] = 'e5a1c9d3f728'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'oauth_states',
        sa.Column('platform', sa.String(length=16), nullable=False, server_default='web'),
        schema='instagram',
    )
    op.alter_column('oauth_states', 'platform', server_default=None, schema='instagram')


def downgrade() -> None:
    op.drop_column('oauth_states', 'platform', schema='instagram')
