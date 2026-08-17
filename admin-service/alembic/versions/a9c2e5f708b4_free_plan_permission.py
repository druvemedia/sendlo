"""free plan permission

Revision ID: a9c2e5f708b4
Revises: e6a2c9f3d817
Create Date: 2026-08-17 00:00:01.000000

Super Admin Control Plane project (Free Plan §6f/D2, approved 2026-08-17):
adds `plans.free.write`, gating `PATCH /admin/plans/free` — deliberately
NOT `plans.write` (which ADMIN already holds, per
`c3d8f2a591b7_subscriptions_write_permission.py`'s precedent of a route
needing a narrower grant than its sibling routes). The Free plan's limits/
features apply to every free-tier user platform-wide with no per-user
override to fall back on for most of them, so editing it is deliberately
scoped tighter than editing an ordinary paid plan.

Granted to ZERO roles explicitly, including ADMIN — SUPER_ADMIN holds it
implicitly (the existing special-case in `app/services/rbac_service.py`
requires no code change here, same as every other permission in this
table). `plans.read` (already existing, already granted to ADMIN/FINANCE)
continues to gate `GET /admin/plans/free` — read access is unchanged;
only the write path is narrowed.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a9c2e5f708b4'
down_revision: Union[str, None] = 'e6a2c9f3d817'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("plans.free.write", "Edit the canonical Free plan's limits/features (SUPER_ADMIN only)"),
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
    # No role_permissions rows inserted — zero explicit grants. SUPER_ADMIN
    # holds this implicitly; every other role is denied by the existing
    # default-deny behavior in `RbacService.has_permission`.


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
