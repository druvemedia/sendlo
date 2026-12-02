"""gmb_audit_fix_events.related_fix_id: exact attribution of post-resolution gate events (GMB-AUTOFIX M3 follow-up)

ADDITIVE and FORWARD-ONLY. One nullable column and one partial index on `gmb.gmb_audit_fix_events`; no existing
column, index, constraint, trigger or row is changed and nothing is backfilled (existing rows keep NULL — an old
`pending_gate_cleared` event is never attributed after the fact, so it is never reopened automatically).

  * `related_fix_id` UUID NULL — on a `pending_gate_cleared` / `pending_gate_reopened` event of a fix resolved
    `not_applied` (M3), the WAITING fix whose write attempt cleared / reopened that gate. It lets the executor reopen
    exactly the clearings of one waiting fix when that fix's write is definitively refused (R1) or proven not applied
    by reconciliation (`write_not_applied`), and never another waiting fix's. No foreign key on purpose: the waiting
    fix may later be deleted (retention, account purge), and ON DELETE SET NULL would UPDATE events that the
    `gmb_fix_events_guard` trigger (d8a3f5c2e917) keeps append-only for protected fixes — the delete would fail.
  * `ix_gmb_audit_fix_events_related` (related_fix_id, fix_id) WHERE related_fix_id IS NOT NULL — the per-waiting-fix
    lookup of outstanding clearings; only gate events carry the column, so the index stays small.

The append-only protections are untouched: `ALTER TABLE ... ADD COLUMN` is DDL (no row trigger fires) and existing
rows are not rewritten with values. New events are INSERTs, which the triggers allow.

DEPLOYMENT ORDER: apply this migration BEFORE deploying code that maps the column (the ORM selects and inserts it).
Earlier code ignores the column, so the migration can be applied ahead of the code with both fix flags off.

DOWNGRADE IS DESTRUCTIVE and is refused unless explicitly authorised: dropping the column destroys the attribution of
every gate event, after which no outstanding clearing can be reopened exactly (a proven no-write would then leave the
gate cleared). The supported rollback is a CODE rollback with both fix flags off, leaving this column in place. To run
the downgrade anyway, set SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=a7e2c9d4b3f1 in the migration process's environment.

Revision ID: a7e2c9d4b3f1
Revises: d8a3f5c2e917
Create Date: 2026-12-03 00:00:00.000000

"""
import os
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a7e2c9d4b3f1'
down_revision: Union[str, None] = 'd8a3f5c2e917'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_E = 'gmb_audit_fix_events'
_S = 'gmb'
_INDEX = 'ix_gmb_audit_fix_events_related'


def upgrade() -> None:
    op.add_column(_E, sa.Column('related_fix_id', postgresql.UUID(as_uuid=True), nullable=True), schema=_S)
    op.create_index(_INDEX, _E, ['related_fix_id', 'fix_id'], schema=_S,
                    postgresql_where=sa.text('related_fix_id IS NOT NULL'))


def downgrade() -> None:
    # Destructive: see the module docstring. Never a routine rollback.
    if os.environ.get('SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE') != revision:
        raise RuntimeError(
            'Refusing to downgrade a7e2c9d4b3f1: it permanently destroys the attribution of post-resolution gate '
            'events, after which outstanding gate clearings can no longer be reopened exactly. Roll back the CODE '
            'with both fix flags off instead. To destroy the data deliberately, set '
            'SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=a7e2c9d4b3f1.')
    op.drop_index(_INDEX, table_name=_E, schema=_S)
    op.drop_column(_E, 'related_fix_id', schema=_S)
