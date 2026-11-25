"""deleted-user tombstones (H1 / H-1, 2026-11-24)

Revision ID: f4b8d2c6a1e9
Revises: e3a9c5b1d7f2
Create Date: 2026-11-24 00:00:00.000000

Additive only: `auth.deleted_user_tombstones (user_id PK, deleted_at)`.
Written in the identity-deletion transaction and pruned after
`ACCOUNT_DELETION_TOMBSTONE_MINUTES`; while present, the deleted id stays in
the account-restriction snapshot so a still-valid pre-lock access token is
refused by every gated service. No foreign key (the user row is gone). No
existing table or column changes.

Downgrade drops the table (deleted ids then leave the restricted set as soon
as the identity is deleted, i.e. the pre-H1 behaviour).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'f4b8d2c6a1e9'
down_revision: Union[str, None] = 'e3a9c5b1d7f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'deleted_user_tombstones',
        sa.Column('user_id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('deleted_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        schema='auth',
    )
    op.create_index(
        'ix_deleted_user_tombstones_deleted_at', 'deleted_user_tombstones', ['deleted_at'], schema='auth'
    )


def downgrade() -> None:
    op.drop_index('ix_deleted_user_tombstones_deleted_at', table_name='deleted_user_tombstones', schema='auth')
    op.drop_table('deleted_user_tombstones', schema='auth')
