"""gmb_accounts: remember a disconnect whose Google revocation is not confirmed yet (audit XS-03)

Additive only: four nullable columns, two integers with a constant default (no table rewrite) and a small partial
index. No existing row changes, so accounts disconnected before this revision are NOT revoked by it.

Task 9B: `credential_generation` counts the credentials a row has held (every connect or reconnect adds one) and
`revocation_generation` names the generation a pending revocation is for, so a retry never acts on newer credentials.
`revocation_last_call_at` is when Sendlo last asked Google to revoke this row's tokens; a reconnect that began before
then has its new grant confirmed with Google before it is stored.

Order: run this before the new code, which reads the columns. The old code ignores them.

Downgrade drops the columns: tokens of a disconnect still waiting for Google then stay stored, as before.

Revision ID: b8d3f6a1c5e9
Revises: a4c9e1f7b2d6
Create Date: 2026-12-17 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b8d3f6a1c5e9'
down_revision: Union[str, None] = 'a4c9e1f7b2d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('gmb_accounts', sa.Column('revocation_requested_at', sa.DateTime(timezone=True), nullable=True),
                  schema='gmb')
    op.add_column('gmb_accounts', sa.Column('revocation_next_attempt_at', sa.DateTime(timezone=True), nullable=True),
                  schema='gmb')
    op.add_column('gmb_accounts', sa.Column('revocation_attempts', sa.Integer(), server_default='0', nullable=False),
                  schema='gmb')
    op.add_column('gmb_accounts', sa.Column('credential_generation', sa.Integer(), server_default='0', nullable=False),
                  schema='gmb')
    op.add_column('gmb_accounts', sa.Column('revocation_generation', sa.Integer(), nullable=True), schema='gmb')
    op.add_column('gmb_accounts', sa.Column('revocation_last_call_at', sa.DateTime(timezone=True), nullable=True),
                  schema='gmb')
    op.create_index('ix_gmb_accounts_revocation_due', 'gmb_accounts', ['revocation_next_attempt_at'], schema='gmb',
                    postgresql_where=sa.text('revocation_next_attempt_at IS NOT NULL'))


def downgrade() -> None:
    op.drop_index('ix_gmb_accounts_revocation_due', table_name='gmb_accounts', schema='gmb')
    op.drop_column('gmb_accounts', 'revocation_last_call_at', schema='gmb')
    op.drop_column('gmb_accounts', 'revocation_generation', schema='gmb')
    op.drop_column('gmb_accounts', 'credential_generation', schema='gmb')
    op.drop_column('gmb_accounts', 'revocation_attempts', schema='gmb')
    op.drop_column('gmb_accounts', 'revocation_next_attempt_at', schema='gmb')
    op.drop_column('gmb_accounts', 'revocation_requested_at', schema='gmb')
