"""subscriptions.write permission

Revision ID: c3d8f2a591b7
Revises: b2f6a1c8e4d7
Create Date: 2026-08-12 00:00:00.000000

Usage & Limits Tracking, Phase 3: `subscriptions.read` already existed but
nothing granted write access to a single subscription's state -
entitlement overrides and the Enterprise manual-assignment path both need
one. Deliberately a new, separate code from `plans.write` (editing the
shared `Plan` catalog is a different blast radius than mutating one
customer's subscription) - same one-permission-per-concern granularity
`f3a8c2d1e6b9`'s init migration already established.

Granted to ADMIN only (not SUPPORT/ANALYST/OPERATIONS, which only ever had
`subscriptions.read`); SUPER_ADMIN needs no explicit grant - it's
special-cased in `app/services/rbac_service.py` to implicitly hold every
permission.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c3d8f2a591b7'
down_revision: Union[str, None] = 'b2f6a1c8e4d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PERMISSION_CODE = "subscriptions.write"
_PERMISSION_DESCRIPTION = "Modify a subscription's plan assignment or entitlement override"
_GRANTED_TO_ROLE = "ADMIN"


def upgrade() -> None:
    permissions_table = sa.table(
        'permissions', sa.column('id', postgresql.UUID), sa.column('code', sa.String), sa.column('description', sa.Text),
        schema='admin',
    )
    role_permissions_table = sa.table(
        'role_permissions', sa.column('role_id', postgresql.UUID), sa.column('permission_id', postgresql.UUID),
        schema='admin',
    )

    permission_id = uuid.uuid4()
    op.bulk_insert(
        permissions_table,
        [{'id': permission_id, 'code': _PERMISSION_CODE, 'description': _PERMISSION_DESCRIPTION}],
    )

    connection = op.get_bind()
    role_id = connection.execute(
        sa.text('SELECT id FROM admin.admin_roles WHERE name = :name'), {'name': _GRANTED_TO_ROLE}
    ).scalar_one()
    op.bulk_insert(role_permissions_table, [{'role_id': role_id, 'permission_id': permission_id}])


def downgrade() -> None:
    connection = op.get_bind()
    permission_id = connection.execute(
        sa.text('SELECT id FROM admin.permissions WHERE code = :code'), {'code': _PERMISSION_CODE}
    ).scalar_one()
    connection.execute(
        sa.text('DELETE FROM admin.role_permissions WHERE permission_id = :pid'), {'pid': permission_id}
    )
    connection.execute(sa.text('DELETE FROM admin.permissions WHERE id = :pid'), {'pid': permission_id})
