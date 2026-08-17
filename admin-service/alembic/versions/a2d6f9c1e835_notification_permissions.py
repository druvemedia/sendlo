"""notification read/write permissions

Revision ID: a2d6f9c1e835
Revises: f6a1c9d3e872
Create Date: 2026-08-18 00:00:00.000000

Notification Platform project, Gate 2 (plan §9/H3): `notifications.read`
gates every `GET /admin/notifications/*` route (templates/versions/rules/
deliveries); `notifications.write` gates every mutation EXCEPT actually
dispatching a manual broadcast to real recipients, which is
`notifications.send` — not added by this migration, since no route in
Gate 2 needs it yet (manual campaigns are a later gate). Granted the same
role set `automations.read`/`instagram.read` already use for `.read`
(ADMIN, SUPPORT, FINANCE, OPERATIONS — this operational data is naturally
read alongside other product data by the same audiences; ANALYST stays
excluded, matching its narrow existing grant set).

`notifications.write` is granted to ADMIN only, per H3's explicit
reasoning: "an ADMIN could plausibly build templates without being able to
blast the user base" — template/rule authoring is a normal ADMIN-level
operational task, distinct from the (separately-gated, not-yet-added)
irreversible broadcast-send action.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'a2d6f9c1e835'
down_revision: Union[str, None] = 'f6a1c9d3e872'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_READ_CODE = ("notifications.read", "View notification templates, rules, and delivery logs")
_WRITE_CODE = ("notifications.write", "Author/edit notification templates and rules, retry deliveries")
PERMISSION_CODES = [_READ_CODE, _WRITE_CODE]
_READ_GRANTED_TO_ROLES = ["ADMIN", "SUPPORT", "FINANCE", "OPERATIONS"]
_WRITE_GRANTED_TO_ROLES = ["ADMIN"]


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
    read_role_ids = connection.execute(
        sa.text('SELECT id FROM admin.admin_roles WHERE name = ANY(:names)'), {'names': _READ_GRANTED_TO_ROLES}
    ).scalars().all()
    write_role_ids = connection.execute(
        sa.text('SELECT id FROM admin.admin_roles WHERE name = ANY(:names)'), {'names': _WRITE_GRANTED_TO_ROLES}
    ).scalars().all()

    op.bulk_insert(
        role_permissions_table,
        [{'role_id': role_id, 'permission_id': permission_ids[_READ_CODE[0]]} for role_id in read_role_ids]
        + [{'role_id': role_id, 'permission_id': permission_ids[_WRITE_CODE[0]]} for role_id in write_role_ids],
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
