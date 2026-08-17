"""subscription hard delete permission

Revision ID: f6a1c9d3e872
Revises: d3b7f92c460a
Create Date: 2026-08-17 00:00:05.000000

Super Admin Control Plane project (Part C2): `subscriptions.hard_delete`
gates `DELETE /admin/subscriptions/{id}` — deliberately separate from
`subscriptions.write` (which ADMIN already holds, per
`c3d8f2a591b7_subscriptions_write_permission.py`, and which already gates
cancel/admin-assign/entitlement-override actions). A hard delete is
irreversible and physically removes the row, so — same reasoning as
`users.hard_delete` (`d3b7f92c460a`) — it is granted to ZERO roles
explicitly; SUPER_ADMIN holds it implicitly.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'f6a1c9d3e872'
down_revision: Union[str, None] = 'd3b7f92c460a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("subscriptions.hard_delete", "Permanently delete a subscription row (SUPER_ADMIN only)"),
]


def upgrade() -> None:
    permissions_table = sa.table(
        'permissions', sa.column('id', postgresql.UUID), sa.column('code', sa.String), sa.column('description', sa.Text),
        schema='admin',
    )
    permission_ids = {code: uuid.uuid4() for code, _ in PERMISSION_CODES}
    op.bulk_insert(
        permissions_table,
        [{'id': permission_ids[code], 'code': code, 'description': desc} for code, desc in PERMISSION_CODES],
    )
    # No role_permissions rows — zero explicit grants, SUPER_ADMIN implicit.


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
