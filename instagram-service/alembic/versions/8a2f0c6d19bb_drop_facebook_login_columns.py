"""drop facebook login columns

Revision ID: 8a2f0c6d19bb
Revises: 0c1b06dd642e
Create Date: 2026-07-29 00:00:00.000000

Instagram Login migration: `facebook_page_id`/`business_account_id` were
Facebook-Login-era columns (no Facebook Page exists in the Instagram Login
flow, and `business_account_id` always just duplicated `instagram_user_id`).
Dropped outright rather than kept nullable — this project has no production
users/data to preserve (see the migration this project's Instagram Login
work was scoped against), so there is no backward-compatibility reason to
keep them.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8a2f0c6d19bb'
down_revision: Union[str, None] = '0c1b06dd642e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index(
        op.f('ix_instagram_instagram_accounts_facebook_page_id'),
        table_name='instagram_accounts',
        schema='instagram',
    )
    op.drop_column('instagram_accounts', 'facebook_page_id', schema='instagram')
    op.drop_column('instagram_accounts', 'business_account_id', schema='instagram')


def downgrade() -> None:
    op.add_column(
        'instagram_accounts',
        sa.Column('business_account_id', sa.String(length=255), nullable=True),
        schema='instagram',
    )
    op.add_column(
        'instagram_accounts',
        # Nullable on downgrade (unlike the original NOT NULL init
        # migration) — there is no data to backfill a real Page id into.
        sa.Column('facebook_page_id', sa.String(length=255), nullable=True),
        schema='instagram',
    )
    op.create_index(
        op.f('ix_instagram_instagram_accounts_facebook_page_id'),
        'instagram_accounts',
        ['facebook_page_id'],
        unique=False,
        schema='instagram',
    )
