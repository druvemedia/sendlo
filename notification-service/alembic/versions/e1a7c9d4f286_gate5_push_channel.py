"""gate5 push channel

Revision ID: e1a7c9d4f286
Revises: d6b2f4a9e173
Create Date: 2026-08-19 00:00:00.000000

Notification Platform project, Gate 5:

1. Audit finding: `notification_deliveries` had no column identifying
   WHICH device a PUSH row targets, and its one existing dedup index
   (`triggering_event_id`+`notification_key`+`channel`+`recipient_user_id`)
   assumes one delivery row per recipient per channel — true for EMAIL/
   IN_APP, but plan §12 requires PUSH to fan out ONE ROW PER VALID DEVICE
   so a stale token on one of a user's N devices doesn't block/retry the
   others. Additive `device_token_id` FK column plus a PUSH-only partial
   dedup index closes this; the existing index is narrowed to exclude
   PUSH so it keeps its original per-recipient semantics for EMAIL/IN_APP
   unchanged (see both indexes' docstrings in the model).
2. Seeds a `workflow_failed`/PUSH template+version, reusing the same
   `notification_key`/variable allowlist Gates 2/3 already use for EMAIL/
   IN_APP — NOT a new notification, a third channel for the same one.
   Broadens the existing seeded rule's `channels` from
   `["EMAIL", "IN_APP"]` to `["EMAIL", "IN_APP", "PUSH"]` — the same rule
   now fans out to all three channels, per "do not create a separate
   notification-sending path."
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1a7c9d4f286"
down_revision: Union[str, None] = "d6b2f4a9e173"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"

WORKFLOW_FAILED_RULE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0003"  # from f3a1c8e2b479
WORKFLOW_FAILED_PUSH_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0006"
WORKFLOW_FAILED_PUSH_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0007"
SYSTEM_SEED_ADMIN_ID = "00000000-0000-0000-0000-000000000000"

_CONTENT = {
    "title": "Automation error",
    "body": "{{step_type}} failed: {{error_message}}",
    "deep_link": "sendlo://automations/{{automation_id}}",
    "image_url": None,
}
_VARIABLES_USED = ["step_type", "error_message", "automation_id"]


def upgrade() -> None:
    op.add_column(
        "notification_deliveries",
        sa.Column("device_token_id", sa.UUID(), nullable=True),
        schema=SCHEMA,
    )
    op.create_foreign_key(
        "fk_notification_deliveries_device_token_id",
        "notification_deliveries", "device_tokens", ["device_token_id"], ["id"],
        source_schema=SCHEMA, referent_schema=SCHEMA,
    )

    op.drop_index("ux_notification_deliveries_event_dedup", table_name="notification_deliveries", schema=SCHEMA)
    op.create_index(
        "ux_notification_deliveries_event_dedup", "notification_deliveries",
        ["triggering_event_id", "notification_key", "channel", "recipient_user_id"],
        unique=True, schema=SCHEMA,
        postgresql_where=sa.text("triggering_event_id IS NOT NULL AND channel != 'PUSH'"),
    )
    op.create_index(
        "ux_notification_deliveries_push_device_dedup", "notification_deliveries",
        ["triggering_event_id", "notification_key", "device_token_id"],
        unique=True, schema=SCHEMA,
        postgresql_where=sa.text(
            "triggering_event_id IS NOT NULL AND device_token_id IS NOT NULL AND channel = 'PUSH'"
        ),
    )

    connection = op.get_bind()

    connection.execute(
        sa.text(
            f"""
            INSERT INTO {SCHEMA}.notification_templates (
                id, notification_key, channel, name, category, preference_tier, is_system
            ) VALUES (
                :id, :notification_key, CAST(:channel AS {SCHEMA}.notification_channel_enum),
                :name, CAST(:category AS {SCHEMA}.notification_template_category_enum),
                CAST(:preference_tier AS {SCHEMA}.notification_preference_tier_enum), :is_system
            )
            """
        ),
        {
            "id": WORKFLOW_FAILED_PUSH_TEMPLATE_ID,
            "notification_key": "workflow_failed",
            "channel": "PUSH",
            "name": "Workflow Step Failed (Push)",
            "category": "AUTOMATION",
            "preference_tier": "OPTIONAL",
            "is_system": False,
        },
    )

    connection.execute(
        sa.text(
            f"""
            INSERT INTO {SCHEMA}.notification_template_versions (
                id, template_id, version_number, status, content, variables_used, created_by, published_at
            ) VALUES (
                :id, :template_id, :version_number,
                CAST(:status AS {SCHEMA}.notification_template_version_status_enum),
                CAST(:content AS jsonb), CAST(:variables_used AS jsonb), :created_by, now()
            )
            """
        ),
        {
            "id": WORKFLOW_FAILED_PUSH_VERSION_ID,
            "template_id": WORKFLOW_FAILED_PUSH_TEMPLATE_ID,
            "version_number": 1,
            "status": "PUBLISHED",
            "content": json.dumps(_CONTENT),
            "variables_used": json.dumps(_VARIABLES_USED),
            "created_by": SYSTEM_SEED_ADMIN_ID,
        },
    )

    connection.execute(
        sa.text(f"UPDATE {SCHEMA}.notification_rules SET channels = CAST(:channels AS jsonb) WHERE id = :id"),
        {"channels": json.dumps(["EMAIL", "IN_APP", "PUSH"]), "id": WORKFLOW_FAILED_RULE_ID},
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(f"UPDATE {SCHEMA}.notification_rules SET channels = CAST(:channels AS jsonb) WHERE id = :id"),
        {"channels": json.dumps(["EMAIL", "IN_APP"]), "id": WORKFLOW_FAILED_RULE_ID},
    )
    connection.execute(
        sa.text(f"DELETE FROM {SCHEMA}.notification_template_versions WHERE id = :id"),
        {"id": WORKFLOW_FAILED_PUSH_VERSION_ID},
    )
    connection.execute(
        sa.text(f"DELETE FROM {SCHEMA}.notification_templates WHERE id = :id"),
        {"id": WORKFLOW_FAILED_PUSH_TEMPLATE_ID},
    )

    op.drop_index("ux_notification_deliveries_push_device_dedup", table_name="notification_deliveries", schema=SCHEMA)
    op.drop_index("ux_notification_deliveries_event_dedup", table_name="notification_deliveries", schema=SCHEMA)
    op.create_index(
        "ux_notification_deliveries_event_dedup", "notification_deliveries",
        ["triggering_event_id", "notification_key", "channel", "recipient_user_id"],
        unique=True, schema=SCHEMA, postgresql_where=sa.text("triggering_event_id IS NOT NULL"),
    )

    op.drop_constraint(
        "fk_notification_deliveries_device_token_id", "notification_deliveries", schema=SCHEMA, type_="foreignkey"
    )
    op.drop_column("notification_deliveries", "device_token_id", schema=SCHEMA)
