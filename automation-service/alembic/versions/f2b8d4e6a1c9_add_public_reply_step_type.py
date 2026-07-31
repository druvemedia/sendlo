"""add public_reply step type

Revision ID: f2b8d4e6a1c9
Revises: c7b3e5a91f42
Create Date: 2026-07-31 00:00:00.000000

Adds `PUBLIC_REPLY` to `automation.step_type_enum` — the second
implemented workflow step type (see `sendlo_shared.enums.StepType`), a
public reply to the triggering comment (not a DM). A data migration, not a
schema one, same as `MatchType`'s STARTS_WITH/ENDS_WITH/REGEX growth in
77d3803362ba.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'f2b8d4e6a1c9'
down_revision: Union[str, None] = 'c7b3e5a91f42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE automation.step_type_enum ADD VALUE IF NOT EXISTS 'PUBLIC_REPLY'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented in 77d3803362ba for match_type_enum's
    # growth. Safe as long as no row uses PUBLIC_REPLY at downgrade time.
    pass
