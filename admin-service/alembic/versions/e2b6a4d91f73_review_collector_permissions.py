"""review collector permissions

Revision ID: e2b6a4d91f73
Revises: b7e4f2a9c153
Create Date: 2026-09-11 00:00:00.000000

GAP-2 (Review Collector Super Admin surface): adds the five `review_*`
permission codes gating `/api/v1/admin/review/*` (GAP-1's new proxy routes) —
`review_ai.read`, `review_ai.manage`, `review_catalog.read`,
`review_catalog.manage`, `review_context.manage`. These codes have existed
in the FRONTEND-5 frontend's type catalog since that phase, purely for
typing — this is the first time any admin actually holds them.

No explicit `role_permissions` row is inserted for any role, including
SUPER_ADMIN: `RbacService.get_effective_permissions` special-cases
SUPER_ADMIN to implicitly hold every row in `permissions`, so inserting the
codes here is sufficient on its own (same as `c7d4b91a2e63`'s own note).

Deliberately NOT granted to ADMIN/SUPPORT/FINANCE/OPERATIONS/ANALYST, unlike
`c7d4b91a2e63`'s `automations.read`/`instagram.read` (broad read-alongside-
operational-data grant). These five permissions gate mutating, platform-wide
configuration — the global AI provider chain, the global review catalog and
its questionnaires, and a business's SUPER_ADMIN review-context override —
not passive visibility into existing operational data. Every phase of the
Review Collector Super Admin frontend work (FRONTEND-1 Scope C onward)
describes this surface as Super-Admin-only; this migration keeps that
boundary server-side rather than widening it on assumption.
"""
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'e2b6a4d91f73'
down_revision: Union[str, None] = 'b7e4f2a9c153'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PERMISSION_CODES = [
    ("review_ai.read", "View the global Review Collector AI provider fallback chain (review-service)"),
    ("review_ai.manage", "Modify the global Review Collector AI provider fallback chain (review-service)"),
    ("review_catalog.read", "View the global Review Collector catalog and questionnaire drafts (review-service)"),
    (
        "review_catalog.manage",
        "Modify the global Review Collector catalog; generate/publish/discard questionnaire drafts (review-service)",
    ),
    ("review_context.manage", "Set a business's SUPER_ADMIN Review Collector context override (review-service)"),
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
    # No role_permissions rows — SUPER_ADMIN gets these implicitly (see docstring).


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
