"""deletion request review permission (Sendlo V1.1.1)

Revision ID: f8c2d6a1b4e9
Revises: e2b6a4d91f73
Create Date: 2026-11-05 00:00:01.000000

Sendlo V1.1 account deletion (docs/audits/ACCOUNT_DELETION_FINAL_AUDIT.md
§5.1): `users.deletion_requests.review` gates
`POST /admin/deletion-requests/{id}/approve` and `/reject`. Granted to ZERO
roles explicitly — SUPER_ADMIN holds it implicitly (every permission code),
exactly like `users.hard_delete` (`d3b7f92c460a`). ADMIN, SUPPORT and
OPERATIONS therefore cannot approve or reject. Viewing requests reuses the
existing `users.read`.

Additive only; downgrade removes the code and any grant of it.
"""
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'f8c2d6a1b4e9'
down_revision: Union[str, None] = 'e2b6a4d91f73'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    (
        "users.deletion_requests.review",
        "Approve or reject a user's account deletion request (SUPER_ADMIN only)",
    ),
]


def upgrade() -> None:
    permissions_table = sa.table(
        'permissions', sa.column('id', postgresql.UUID), sa.column('code', sa.String), sa.column('description', sa.Text),
        schema='admin',
    )
    op.bulk_insert(
        permissions_table,
        [{'id': uuid.uuid4(), 'code': code, 'description': desc} for code, desc in PERMISSION_CODES],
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
