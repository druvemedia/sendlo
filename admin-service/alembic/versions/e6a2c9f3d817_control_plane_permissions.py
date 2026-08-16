"""control plane permissions

Revision ID: e6a2c9f3d817
Revises: d4e9f7a2b5c1
Create Date: 2026-08-16 00:00:00.000000

Admin Control Plane project: adds the 7 new permission codes needed by user
lifecycle management, the feature catalog, and plan lifecycle management —
see docs/ADMIN_CONTROL_PLANE_IMPLEMENTATION_PLAN.md §5.3/§7 for the full
rationale per code. SUPER_ADMIN needs no explicit grant (special-cased in
`app/services/rbac_service.py` to implicitly hold every permission).

Role grants (per the approved plan, §7, as amended in review):
  - users.update / users.suspend / users.restore: ADMIN, SUPPORT, OPERATIONS
    — the three roles that already read user data (`users.read`); suspend
    and restore are reversible, so granted alongside profile edits.
  - users.delete: ADMIN only — deliberately withheld from SUPPORT/OPERATIONS
    even though they get suspend/restore, since delete is the one
    genuinely hard-to-reverse user action (soft-delete, but still requires
    a separate restore action and revokes sessions immediately).
  - features.read: every role that already holds any read permission
    (ADMIN, SUPPORT, FINANCE, ANALYST, OPERATIONS) — feature metadata is
    informational, low-risk to read broadly.
  - features.write / plans.delete: ADMIN only — defining what a feature is,
    and archiving/deleting a plan, both have platform-wide blast radius
    beyond a single user or a single plan's own fields.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e6a2c9f3d817'
down_revision: Union[str, None] = 'd4e9f7a2b5c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("users.update", "Edit a creator/user account's profile fields"),
    ("users.suspend", "Activate or suspend a creator/user account"),
    ("users.delete", "Soft-delete a creator/user account"),
    ("users.restore", "Restore a soft-deleted creator/user account"),
    ("features.read", "View the feature catalog"),
    ("features.write", "Create or edit feature catalog entries"),
    ("plans.delete", "Archive, restore, or delete a plan"),
]

ROLE_PERMISSIONS = {
    "ADMIN": [
        "users.update", "users.suspend", "users.delete", "users.restore",
        "features.read", "features.write", "plans.delete",
    ],
    "SUPPORT": ["users.update", "users.suspend", "users.restore", "features.read"],
    "ANALYST": ["features.read"],
    "FINANCE": ["features.read"],
    "OPERATIONS": ["users.update", "users.suspend", "users.restore", "features.read"],
}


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
    role_names = list(ROLE_PERMISSIONS.keys())
    role_id_rows = connection.execute(
        sa.text('SELECT id, name FROM admin.admin_roles WHERE name = ANY(:names)'), {'names': role_names}
    ).all()
    role_ids = {name: role_id for role_id, name in role_id_rows}

    op.bulk_insert(
        role_permissions_table,
        [
            {'role_id': role_ids[role_name], 'permission_id': permission_ids[code]}
            for role_name, codes in ROLE_PERMISSIONS.items()
            for code in codes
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
