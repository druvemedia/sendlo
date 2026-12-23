"""status for held WhatsApp events whose content was deleted after the retention period (WA-3)

Additive: one enum value. Code from before this revision never selects EXPIRED rows.

Revision ID: d4e9b7f2a6c8
Revises: c3d8a6f1e2b7
Create Date: 2026-12-23 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

revision: str = 'd4e9b7f2a6c8'
down_revision: Union[str, None] = 'c3d8a6f1e2b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE webhook.processing_status_enum ADD VALUE IF NOT EXISTS 'EXPIRED'")


def downgrade() -> None:
    # PostgreSQL can't drop an enum value. EXPIRED rows keep it on purpose: as FAILED they could be requeued, and the
    # customer's inbox would receive empty messages.
    pass
