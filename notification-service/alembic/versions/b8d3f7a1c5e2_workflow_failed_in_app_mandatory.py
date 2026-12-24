"""in-app workflow failure alerts are always delivered

Revision ID: b8d3f7a1c5e2
Revises: a4f1c8e2d9b7
Create Date: 2026-12-25 00:00:00.000000

Product decision (2026-12-25): a user cannot switch off the in-app `workflow_failed` notification. Its IN_APP
template moves from the OPTIONAL to the MANDATORY tier, which `RulesEngineService._is_suppressed` never checks
against preferences. EMAIL and PUSH stay OPTIONAL and follow each user's channel preferences. One row changes;
no rule is enabled, no preference is edited and nothing already suppressed is sent.

Works with the previous image too: the tier is read from this row on every event. Downgrade restores OPTIONAL.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8d3f7a1c5e2"
down_revision: Union[str, None] = "a4f1c8e2d9b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"


def set_tier(connection, tier: str) -> None:
    connection.execute(
        sa.text(
            f"UPDATE {SCHEMA}.notification_templates "
            f"SET preference_tier = CAST(:tier AS {SCHEMA}.notification_preference_tier_enum), updated_at = now() "
            f"WHERE notification_key = 'workflow_failed' AND channel = 'IN_APP'"
        ),
        {"tier": tier},
    )


def upgrade() -> None:
    set_tier(op.get_bind(), "MANDATORY")


def downgrade() -> None:
    set_tier(op.get_bind(), "OPTIONAL")
