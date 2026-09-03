"""require a pinned question_set_version on every selected service

Revision ID: e5b2c8d10f47
Revises: d3f9a1c05e82
Create Date: 2026-09-03 00:00:00.000000

Tightens the public service-selection contract: a service is selectable
only if a PUBLISHED questionnaire version resolves for it (the business's
own override, else the global template). Selection of a service without
one is rejected, so `session_selected_services.question_set_version_id`
can never be NULL — this migration enforces that at the schema level.

Refuses (actionable RAISE) if legacy rows already carry a NULL pin.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e5b2c8d10f47"
down_revision: Union[str, None] = "d3f9a1c05e82"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM {SCHEMA}.session_selected_services
            WHERE question_set_version_id IS NULL
          ) THEN
            RAISE EXCEPTION 'Cannot apply: {SCHEMA}.session_selected_services has rows with a NULL question_set_version_id. Remove/resolve them first.';
          END IF;
        END $$;
        """
    )
    op.alter_column(
        "session_selected_services",
        "question_set_version_id",
        existing_type=sa.UUID(),
        nullable=False,
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.alter_column(
        "session_selected_services",
        "question_set_version_id",
        existing_type=sa.UUID(),
        nullable=True,
        schema=SCHEMA,
    )
