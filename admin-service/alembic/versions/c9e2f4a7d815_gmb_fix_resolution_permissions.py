"""gmb fix manual-resolution permissions (GMB-AUTOFIX M2.5)

Revision ID: c9e2f4a7d815
Revises: b5d9e3a7c1f4
Create Date: 2026-12-02 00:00:00.000000

Two-person manual resolution of a GMB fix whose Google write may have been applied but can no longer be checked
(gmb-service `POST /api/v1/internal/gmb/fixes/{id}/resolution`, proxied by
`/api/v1/admin/gmb/fixes/{id}/resolution`):

  * `gmb.fix_resolutions.read`    — list unresolved writes and their resolution history (evidence references and
                                    administrator ids; no profile content);
  * `gmb.fix_resolutions.resolve` — request, approve or reject a resolution. The requester and the approver must be
                                    two DIFFERENT administrators holding it (enforced by gmb-service and its database).

Granted to ZERO roles explicitly — SUPER_ADMIN holds them implicitly (every permission code), exactly like
`users.hard_delete` and `users.deletion_requests.review`. A dedicated resolver role, if wanted, is a later, explicit
`role_permissions` grant (roles.manage), not a default.

Additive only; downgrade removes the codes and any grant of them.
"""
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'c9e2f4a7d815'
down_revision: Union[str, None] = 'b5d9e3a7c1f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    (
        "gmb.fix_resolutions.read",
        "View GMB fixes whose Google write may be applied but can no longer be checked, and their manual resolutions",
    ),
    (
        "gmb.fix_resolutions.resolve",
        "Request, approve or reject a two-person manual resolution of such a GMB fix (SUPER_ADMIN only by default)",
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
