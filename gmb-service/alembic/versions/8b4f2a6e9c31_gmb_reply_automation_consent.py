"""gmb_reply_automation_consent

GMB-9D: adds `gmb_automation_settings.reply_mode` (additive, `status` kept
unchanged) and the new `gmb_reply_automation_consents` table — the
explicit, auditable, per-location consent record a later automation phase
will require before it may ever generate or publish a reply unattended.
Purely additive; nothing existing is altered or dropped. No automation
worker, scanner, or automatic-attempt behavior is introduced anywhere by
this migration — see `GmbReplyConsentService`'s own module docstring.

Backfill (deterministic, derived only from each row's OWN existing
`status` — no value is invented, and NEVER `AUTO_4_5`):
  - `reply_mode` defaults to `'APPROVAL_REQUIRED'` for every row when the
    column is added (a constant-default `ADD COLUMN` is a metadata-only
    operation on Postgres 11+, not a table rewrite) — correct already for
    every row that was `AUTOMATION_ENABLED`.
  - One follow-up `UPDATE` sets `reply_mode = 'DISABLED'` for exactly the
    rows where `status = 'AUTOMATION_DISABLED'`.
No row is ever backfilled to `AUTO_4_5` — a location must never appear
authorized for automatic publishing merely because it historically had
the old `AUTOMATION_ENABLED` kill switch on.

`gmb_reply_automation_consents`: append-only, rows are never deleted (see
the model's own module docstring). `granted_by_user_id`/
`revoked_by_user_id` are plain UUID columns with NO foreign key — same
convention as `GmbAccount.user_id` elsewhere in this schema, since
auth-service's users table lives in a different Postgres schema this
project does not FK across. `gmb_location_id` DOES get a normal in-schema
FK, same as every other GMB-location-scoped table.

Two indexes: a plain btree on `gmb_location_id` (history/lookup queries),
and a partial-unique index on `gmb_location_id` WHERE `revoked_at IS NULL`
— enforces "at most one active (unrevoked) consent per location" at the
database level, the backstop `GmbReplyConsentService.grant`'s own
pre-check relies on for the race case.

Revision ID: 8b4f2a6e9c31
Revises: 3305f1c0e778
Create Date: 2026-09-21 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '8b4f2a6e9c31'
down_revision: Union[str, None] = '3305f1c0e778'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'gmb_automation_settings',
        sa.Column('reply_mode', sa.String(length=32), server_default='APPROVAL_REQUIRED', nullable=False),
        schema='gmb',
    )
    op.execute(
        "UPDATE gmb.gmb_automation_settings "
        "SET reply_mode = 'DISABLED' "
        "WHERE status = 'AUTOMATION_DISABLED'"
    )

    op.create_table(
        'gmb_reply_automation_consents',
        sa.Column('gmb_location_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('granted_by_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('mode', sa.String(length=32), nullable=False),
        sa.Column('min_rating', sa.SmallInteger(), nullable=False),
        sa.Column('consent_text_version', sa.String(length=64), nullable=False),
        sa.Column('effective_from', sa.DateTime(timezone=True), nullable=False),
        sa.Column('granted_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_by_user_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['gmb_location_id'], ['gmb.gmb_locations.id']),
        sa.PrimaryKeyConstraint('id'),
        schema='gmb',
    )
    op.create_index(
        op.f('ix_gmb_gmb_reply_automation_consents_gmb_location_id'),
        'gmb_reply_automation_consents',
        ['gmb_location_id'],
        unique=False,
        schema='gmb',
    )
    op.create_index(
        'uq_gmb_reply_automation_consents_active_per_location',
        'gmb_reply_automation_consents',
        ['gmb_location_id'],
        unique=True,
        schema='gmb',
        postgresql_where=sa.text('revoked_at IS NULL'),
    )


def downgrade() -> None:
    op.drop_index(
        'uq_gmb_reply_automation_consents_active_per_location',
        table_name='gmb_reply_automation_consents',
        schema='gmb',
    )
    op.drop_index(
        op.f('ix_gmb_gmb_reply_automation_consents_gmb_location_id'),
        table_name='gmb_reply_automation_consents',
        schema='gmb',
    )
    op.drop_table('gmb_reply_automation_consents', schema='gmb')
    op.drop_column('gmb_automation_settings', 'reply_mode', schema='gmb')
