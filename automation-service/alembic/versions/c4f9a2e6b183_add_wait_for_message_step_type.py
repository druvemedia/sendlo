"""add wait_for_message step type

Revision ID: c4f9a2e6b183
Revises: b3d7f1a9c246
Create Date: 2026-07-31 00:00:00.000000

Adds `WAIT_FOR_MESSAGE` to `automation.step_type_enum` — the fourth
implemented workflow step type (see `sendlo_shared.enums.StepType`),
verified live: a real connected Instagram Login account was subscribed to
the `messages` webhook field and delivered real inbound-DM webhooks,
confirming instagram-service can observe a fan's reply and resume a paused
execution. A data migration, not a schema one, same as PUBLIC_REPLY/
HIDE_COMMENT's additions in f2b8d4e6a1c9/b3d7f1a9c246.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c4f9a2e6b183'
down_revision: Union[str, None] = 'b3d7f1a9c246'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TYPE automation.step_type_enum ADD VALUE IF NOT EXISTS 'WAIT_FOR_MESSAGE'")


def downgrade() -> None:
    # NOTE: Postgres has no `ALTER TYPE ... DROP VALUE` — same accepted
    # limitation already documented in f2b8d4e6a1c9/77d3803362ba.
    pass
