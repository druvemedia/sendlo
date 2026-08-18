"""notification send permission

Revision ID: b7e4f2a9c153
Revises: a2d6f9c1e835
Create Date: 2026-08-19 00:00:00.000000

Notification Platform project, Gate 7 (plan §9): `notifications.send`
gates every route that actually commits to sending a manual campaign to
real recipients (create/schedule/send-now, cancel) — deliberately
separate from `notifications.write` (template/rule authoring), per H3's
already-established reasoning that an ADMIN can build content without
being trusted to blast the live user base. Granted to ZERO roles
explicitly, including ADMIN — SUPER_ADMIN holds it implicitly via
`RbacService.get_effective_permissions`'s all-permissions-for-SUPER_ADMIN
rule, same pattern as `users.hard_delete` (`d3b7f92c460a`) and
`subscriptions.hard_delete` (`f6a1c9d3e872`).
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'b7e4f2a9c153'
down_revision: Union[str, None] = 'a2d6f9c1e835'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("notifications.send", "Manually send/broadcast a notification campaign to real recipients (SUPER_ADMIN only)"),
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
