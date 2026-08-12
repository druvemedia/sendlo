"""usage.read permission

Revision ID: d4e9f7a2b5c1
Revises: c3d8f2a591b7
Create Date: 2026-08-12 00:00:00.000000

Usage & Limits Tracking, Phase 10: the admin per-creator/platform usage
screens need their own permission code, not a reuse of `subscriptions.read`
- usage data (message/DM/comment/automation-run counts) is a different
concern from subscription state, same one-permission-per-concern
granularity `c3d8f2a591b7`'s own docstring already established.

Granted to the same roles `subscriptions.read` already has (ADMIN, SUPPORT,
FINANCE, OPERATIONS) - usage data is naturally read alongside subscription
data by the same audiences. SUPER_ADMIN needs no explicit grant - it's
special-cased in `app/services/rbac_service.py` to implicitly hold every
permission.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd4e9f7a2b5c1'
down_revision: Union[str, None] = 'c3d8f2a591b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_PERMISSION_CODE = "usage.read"
_PERMISSION_DESCRIPTION = "View creator and platform-wide plan usage"
_GRANTED_TO_ROLES = ["ADMIN", "SUPPORT", "FINANCE", "OPERATIONS"]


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
    role_ids = connection.execute(
        sa.text('SELECT id FROM admin.admin_roles WHERE name = ANY(:names)'), {'names': _GRANTED_TO_ROLES}
    ).scalars().all()
    op.bulk_insert(
        role_permissions_table,
        [{'role_id': role_id, 'permission_id': permission_id} for role_id in role_ids],
    )


def downgrade() -> None:
    connection = op.get_bind()
    permission_id = connection.execute(
        sa.text('SELECT id FROM admin.permissions WHERE code = :code'), {'code': _PERMISSION_CODE}
    ).scalar_one()
    connection.execute(
        sa.text('DELETE FROM admin.role_permissions WHERE permission_id = :pid'), {'pid': permission_id}
    )
    connection.execute(sa.text('DELETE FROM admin.permissions WHERE id = :pid'), {'pid': permission_id})
