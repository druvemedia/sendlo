"""gate3 in-app channel

Revision ID: d6b2f4a9e173
Revises: f3a1c8e2b479
Create Date: 2026-08-18 00:00:00.000000

Notification Platform project, Gate 3:

1. Gate 1 audit finding: `in_app_notifications.delivery_id` had no
   idempotency guard — a dispatch-worker crash between "insert the in-app
   row" and "mark the delivery SENT" would let the next poll tick
   re-dispatch the same still-PENDING delivery and create a duplicate
   in-app row. Additive partial unique index closes this (see the model's
   own docstring).
2. Seeds a `workflow_failed`/IN_APP template+version, reusing the exact
   same `notification_key`/variable allowlist Gate 2's EMAIL template
   already uses — NOT a new notification, just a second channel for the
   same one. Broadens the existing seeded rule's `channels` from
   `["EMAIL"]` to `["EMAIL", "IN_APP"]` — the same rule now fans out to
   both channels, per "do not create a separate notification-sending
   path."
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d6b2f4a9e173"
down_revision: Union[str, None] = "f3a1c8e2b479"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"

WORKFLOW_FAILED_RULE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0003"  # from f3a1c8e2b479
WORKFLOW_FAILED_IN_APP_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0004"
WORKFLOW_FAILED_IN_APP_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0005"
SYSTEM_SEED_ADMIN_ID = "00000000-0000-0000-0000-000000000000"

_CONTENT = {
    "title": "Automation error",
    "body": "{{step_type}} failed: {{error_message}}",
    "icon": "warning",
    "action_url": "{{dashboard_url}}",
}
_VARIABLES_USED = ["step_type", "error_message", "dashboard_url"]


def upgrade() -> None:
    op.create_index(
        "ux_in_app_notifications_delivery_id", "in_app_notifications", ["delivery_id"],
        unique=True, schema=SCHEMA, postgresql_where=sa.text("delivery_id IS NOT NULL"),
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
            "id": WORKFLOW_FAILED_IN_APP_TEMPLATE_ID,
            "notification_key": "workflow_failed",
            "channel": "IN_APP",
            "name": "Workflow Step Failed (In-App)",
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
            "id": WORKFLOW_FAILED_IN_APP_VERSION_ID,
            "template_id": WORKFLOW_FAILED_IN_APP_TEMPLATE_ID,
            "version_number": 1,
            "status": "PUBLISHED",
            "content": json.dumps(_CONTENT),
            "variables_used": json.dumps(_VARIABLES_USED),
            "created_by": SYSTEM_SEED_ADMIN_ID,
        },
    )

    connection.execute(
        sa.text(f"UPDATE {SCHEMA}.notification_rules SET channels = CAST(:channels AS jsonb) WHERE id = :id"),
        {"channels": json.dumps(["EMAIL", "IN_APP"]), "id": WORKFLOW_FAILED_RULE_ID},
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(f"UPDATE {SCHEMA}.notification_rules SET channels = CAST(:channels AS jsonb) WHERE id = :id"),
        {"channels": json.dumps(["EMAIL"]), "id": WORKFLOW_FAILED_RULE_ID},
    )
    connection.execute(
        sa.text(f"DELETE FROM {SCHEMA}.notification_template_versions WHERE id = :id"),
        {"id": WORKFLOW_FAILED_IN_APP_VERSION_ID},
    )
    connection.execute(
        sa.text(f"DELETE FROM {SCHEMA}.notification_templates WHERE id = :id"),
        {"id": WORKFLOW_FAILED_IN_APP_TEMPLATE_ID},
    )
    op.drop_index("ux_in_app_notifications_delivery_id", table_name="in_app_notifications", schema=SCHEMA)
