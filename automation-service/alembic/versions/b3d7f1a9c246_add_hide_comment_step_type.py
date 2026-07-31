"""add hide_comment step type

Revision ID: b3d7f1a9c246
Revises: f2b8d4e6a1c9
Create Date: 2026-07-31 00:00:00.000000

Adds `HIDE_COMMENT` to `automation.step_type_enum` — the third implemented
workflow step type (see `sendlo_shared.enums.StepType`), verified against
Meta's comment-moderation API (`POST /{comment-id}` with `hide=true`). A
data migration, not a schema one, same as PUBLIC_REPLY's addition in
f2b8d4e6a1c9.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b3d7f1a9c246'
down_revision: Union[str, None] = 'f2b8d4e6a1c9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE automation.step_type_enum ADD VALUE IF NOT EXISTS 'HIDE_COMMENT'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented in f2b8d4e6a1c9/77d3803362ba.
    pass
