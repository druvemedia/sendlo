"""automation and instagram read permissions

Revision ID: c7d4b91a2e63
Revises: a9c2e5f708b4
Create Date: 2026-08-17 00:00:02.000000

Super Admin Control Plane project: adds `automations.read`/`instagram.read`,
gating the new Automations/Instagram Admin Panel screens
(`GET /admin/automations*`, `GET /admin/instagram-accounts*`) — both were a
confirmed MISSING gap (zero admin-service integration in either service)
per the project's audit.

Granted to the same roles `usage.read` already has (ADMIN, SUPPORT,
FINANCE, OPERATIONS) — same reasoning as `d4e9f7a2b5c1`'s own docstring:
this operational/product data is naturally read alongside usage/subscription
data by the same audiences. ANALYST is deliberately excluded, matching its
existing narrow grant set (dashboard.read, users.read, features.read only).
SUPER_ADMIN needs no explicit grant (implicit, per `rbac_service.py`).
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c7d4b91a2e63'
down_revision: Union[str, None] = 'a9c2e5f708b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("automations.read", "View platform-wide automations/workflows (automation-service)"),
    ("instagram.read", "View platform-wide Instagram connections (instagram-service)"),
]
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

    permission_ids = {code: uuid.uuid4() for code, _ in PERMISSION_CODES}
    op.bulk_insert(
        permissions_table,
        [{'id': permission_ids[code], 'code': code, 'description': desc} for code, desc in PERMISSION_CODES],
    )

    connection = op.get_bind()
    role_ids = connection.execute(
        sa.text('SELECT id FROM admin.admin_roles WHERE name = ANY(:names)'), {'names': _GRANTED_TO_ROLES}
    ).scalars().all()
    op.bulk_insert(
        role_permissions_table,
        [
            {'role_id': role_id, 'permission_id': permission_ids[code]}
            for role_id in role_ids
            for code, _ in PERMISSION_CODES
        ],
    )


def downgrade() -> None:
    connection = op.get_bind()
    codes = [code for code, _ in PERMISSION_CODES]
    permission_ids = connection.execute(
        sa.text('SELECT id FROM admin.permissions WHERE code = ANY(:codes)'), {'codes': codes}
    ).scalars().all()
    connection.execute(
        sa.text('DELETE FROM admin.role_permissions WHERE permission_id = ANY(:pids)'), {'pids': permission_ids}
    )
    connection.execute(sa.text('DELETE FROM admin.permissions WHERE id = ANY(:pids)'), {'pids': permission_ids})
