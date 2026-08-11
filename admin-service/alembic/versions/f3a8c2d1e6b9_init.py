"""init

Revision ID: f3a8c2d1e6b9
Revises:
Create Date: 2026-08-11 00:00:00.000000

"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'f3a8c2d1e6b9'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Seed RBAC reference data (roles + permission codes + the default mapping
# between them) as part of this migration, not a runtime script — unlike
# payment.plans (real, evolving business data seeded by a script), these
# rows are structural/reference data for the RBAC system itself, closer in
# spirit to an enum than to business data. SUPER_ADMIN is also
# special-cased in `app/services/rbac_service.py` to implicitly hold every
# permission regardless of these `role_permissions` rows, so a mistake here
# can never lock every admin out — this mapping only governs the
# non-SUPER_ADMIN roles in practice.
ROLE_NAMES = ["SUPER_ADMIN", "ADMIN", "SUPPORT", "ANALYST", "FINANCE", "OPERATIONS"]

PERMISSION_CODES = [
    ("dashboard.read", "View the platform dashboard/analytics overview"),
    ("users.read", "View creator/user accounts"),
    ("plans.read", "View plans and pricing"),
    ("plans.write", "Create or edit plans and pricing"),
    ("subscriptions.read", "View subscriptions"),
    ("payments.read", "View payments and invoices"),
    ("audit_logs.read", "View the admin action audit log"),
    ("admins.manage", "Create, disable, and manage admin users"),
    ("roles.manage", "Assign or revoke admin roles"),
]

ROLE_PERMISSIONS = {
    "SUPER_ADMIN": [code for code, _ in PERMISSION_CODES],
    "ADMIN": [
        "dashboard.read", "users.read", "plans.read", "plans.write",
        "subscriptions.read", "payments.read", "audit_logs.read",
    ],
    "SUPPORT": ["dashboard.read", "users.read", "subscriptions.read"],
    "ANALYST": ["dashboard.read", "users.read"],
    "FINANCE": ["dashboard.read", "plans.read", "subscriptions.read", "payments.read"],
    "OPERATIONS": ["dashboard.read", "users.read", "subscriptions.read"],
}


def upgrade() -> None:
    # Portable if run against a bare Postgres that never ran
    # infra/postgres/init-schemas.sql.
    op.execute("CREATE SCHEMA IF NOT EXISTS admin")

    op.create_table(
        'admin_users',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('email', sa.String(length=255), nullable=False),
        sa.Column('password_hash', sa.String(length=255), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default='true'),
        sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email', name='uq_admin_users_email'),
        schema='admin',
    )
    op.create_index('ix_admin_users_email', 'admin_users', ['email'], schema='admin')

    op.create_table(
        'admin_roles',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('name', sa.String(length=50), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('name', name='uq_admin_roles_name'),
        schema='admin',
    )

    op.create_table(
        'permissions',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('code', sa.String(length=100), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code', name='uq_permissions_code'),
        schema='admin',
    )

    op.create_table(
        'role_permissions',
        sa.Column('role_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('permission_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(['role_id'], ['admin.admin_roles.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['permission_id'], ['admin.permissions.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('role_id', 'permission_id'),
        schema='admin',
    )

    op.create_table(
        'admin_user_roles',
        sa.Column('admin_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('role_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(['admin_user_id'], ['admin.admin_users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['role_id'], ['admin.admin_roles.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('admin_user_id', 'role_id'),
        schema='admin',
    )

    op.create_table(
        'admin_audit_log',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('admin_user_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('action', sa.String(length=100), nullable=False),
        sa.Column('target_type', sa.String(length=50), nullable=True),
        sa.Column('target_id', sa.String(length=255), nullable=True),
        sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default='{}'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['admin_user_id'], ['admin.admin_users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        schema='admin',
    )
    op.create_index('ix_admin_audit_log_admin_user_id', 'admin_audit_log', ['admin_user_id'], schema='admin')
    op.create_index('ix_admin_audit_log_created_at', 'admin_audit_log', ['created_at'], schema='admin')
    op.create_index('ix_admin_audit_log_target_type', 'admin_audit_log', ['target_type'], schema='admin')

    # --- Seed RBAC reference data ---
    role_ids = {name: uuid.uuid4() for name in ROLE_NAMES}
    permission_ids = {code: uuid.uuid4() for code, _ in PERMISSION_CODES}

    admin_roles_table = sa.table(
        'admin_roles', sa.column('id', postgresql.UUID), sa.column('name', sa.String), sa.column('description', sa.Text),
        schema='admin',
    )
    permissions_table = sa.table(
        'permissions', sa.column('id', postgresql.UUID), sa.column('code', sa.String), sa.column('description', sa.Text),
        schema='admin',
    )
    role_permissions_table = sa.table(
        'role_permissions', sa.column('role_id', postgresql.UUID), sa.column('permission_id', postgresql.UUID),
        schema='admin',
    )

    op.bulk_insert(
        admin_roles_table,
        [{'id': role_ids[name], 'name': name, 'description': None} for name in ROLE_NAMES],
    )
    op.bulk_insert(
        permissions_table,
        [{'id': permission_ids[code], 'code': code, 'description': desc} for code, desc in PERMISSION_CODES],
    )
    op.bulk_insert(
        role_permissions_table,
        [
            {'role_id': role_ids[role_name], 'permission_id': permission_ids[code]}
            for role_name, codes in ROLE_PERMISSIONS.items()
            for code in codes
        ],
    )


def downgrade() -> None:
    op.drop_table('admin_audit_log', schema='admin')
    op.drop_table('admin_user_roles', schema='admin')
    op.drop_table('role_permissions', schema='admin')
    op.drop_table('permissions', schema='admin')
    op.drop_table('admin_roles', schema='admin')
    op.drop_table('admin_users', schema='admin')
