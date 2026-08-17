"""user hard delete permission

Revision ID: d3b7f92c460a
Revises: e2f4a8c15d97
Create Date: 2026-08-17 00:00:04.000000

Super Admin Control Plane project (Part C1/H5): `users.hard_delete` gates
`POST /admin/users/{id}/hard-delete` and `POST /admin/operations/{id}/retry`
— deliberately separate from `users.delete` (soft-delete, ADMIN-held) since
a hard delete is irreversible and cross-service. Granted to ZERO roles
explicitly, including ADMIN — SUPER_ADMIN holds it implicitly, same pattern
as `plans.free.write` (`a9c2e5f708b4`). `GET /admin/operations/{id}` (status
read) is gated by the existing `users.read` instead — visibility into an
in-flight/completed operation is not itself dangerous.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd3b7f92c460a'
down_revision: Union[str, None] = 'e2f4a8c15d97'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("users.hard_delete", "Permanently delete a user across every owning service (SUPER_ADMIN only)"),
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
