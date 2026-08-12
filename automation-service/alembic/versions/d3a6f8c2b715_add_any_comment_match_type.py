"""add any_comment match type

Revision ID: d3a6f8c2b715
Revises: a2c7e5f8d104
Create Date: 2026-08-13 00:00:00.000000

Adds `ANY_COMMENT` to `automation.match_type_enum` — a match type that
matches every valid incoming comment unconditionally, with no keyword
requirement (see automation-service/app/services/matcher.py::_matches).
A data migration, not a schema one, same as every prior enum-value
addition in this repo (e.g. f4b8d2a6c913_add_follow_gate_step_type.py).
No other column/index changes: `keyword`/`normalized_keyword` stay
NOT NULL — an ANY_COMMENT automation with no creator-supplied keyword
gets a default display label ("Any comment") at the service layer, not a
schema-level default.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd3a6f8c2b715'
down_revision: Union[str, None] = 'a2c7e5f8d104'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE automation.match_type_enum ADD VALUE IF NOT EXISTS 'ANY_COMMENT'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented in f2b8d4e6a1c9/77d3803362ba/f4b8d2a6c913.
    pass
