"""gate2 rules engine and email channel

Revision ID: f3a1c8e2b479
Revises: c8a1e5f3d942
Create Date: 2026-08-18 00:00:00.000000

Notification Platform project, Gate 2:

1. Additive `notification_deliveries.variables` column (JSONB, default
   `{}`) — the rules engine snapshots the recipient-relevant fields off the
   triggering event onto the delivery row at creation time, so the dispatch
   worker can render the (fixed, already-resolved) template version's
   content against them at send time without needing the original event
   again. Not present in Gate 1's schema (§5) — a genuine implementation-
   time discovery, not a scope change: rendering has to read variables from
   somewhere, and the delivery row is the only thing that persists between
   "an event was matched to a rule" and "a worker actually sends it."

2. Seeds one real template/version/rule, per your explicit Gate 2
   instruction — `workflow_failed`/EMAIL, triggered by the real
   `workflow_step.failed` domain event (chosen over `workflow.completed`
   because `WorkflowStepFailedEvent` carries a real `error_message` field,
   giving the seed template genuinely useful content instead of just a bare
   FAILED status). `created_by` on the seeded version uses the
   all-zeros UUID as an explicit "system seed, not an admin" sentinel.
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f3a1c8e2b479"
down_revision: Union[str, None] = "c8a1e5f3d942"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"

# Fixed across every environment, same reasoning as payment-service's
# `FREE_PLAN_ID` — known constants so this migration is deterministic and
# so any future migration/tooling can reference this exact seed row
# without a runtime lookup.
WORKFLOW_FAILED_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0001"
WORKFLOW_FAILED_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0002"
WORKFLOW_FAILED_RULE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0003"
SYSTEM_SEED_ADMIN_ID = "00000000-0000-0000-0000-000000000000"

_CONTENT = {
    "subject": "One of your automations hit an error",
    "preheader": "A workflow step failed and needs your attention",
    "blocks": [
        {"type": "heading", "text": "An automation step failed"},
        {"type": "text", "text": "Step type: {{step_type}}"},
        {"type": "text", "text": "Error: {{error_message}}"},
        {"type": "text", "text": "Attempts: {{attempts}}"},
        {"type": "button", "label": "View in dashboard", "url": "{{dashboard_url}}"},
        {"type": "divider"},
        {"type": "footer"},
    ],
}
_VARIABLES_USED = ["step_type", "error_message", "attempts", "dashboard_url"]


def upgrade() -> None:
    op.add_column(
        "notification_deliveries",
        sa.Column("variables", sa.dialects.postgresql.JSONB(), server_default="{}", nullable=False),
        schema=SCHEMA,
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
            "id": WORKFLOW_FAILED_TEMPLATE_ID,
            "notification_key": "workflow_failed",
            "channel": "EMAIL",
            "name": "Workflow Step Failed (Email)",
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
            "id": WORKFLOW_FAILED_VERSION_ID,
            "template_id": WORKFLOW_FAILED_TEMPLATE_ID,
            "version_number": 1,
            "status": "PUBLISHED",
            "content": json.dumps(_CONTENT),
            "variables_used": json.dumps(_VARIABLES_USED),
            "created_by": SYSTEM_SEED_ADMIN_ID,
        },
    )

    connection.execute(
        sa.text(
            f"""
            INSERT INTO {SCHEMA}.notification_rules (
                id, notification_key, trigger_type, trigger_source, condition, channels, enabled
            ) VALUES (
                :id, :notification_key, CAST(:trigger_type AS {SCHEMA}.notification_trigger_type_enum),
                :trigger_source, NULL, CAST(:channels AS jsonb), :enabled
            )
            """
        ),
        {
            "id": WORKFLOW_FAILED_RULE_ID,
            "notification_key": "workflow_failed",
            "trigger_type": "EVENT",
            "trigger_source": "workflow_step.failed",
            "channels": json.dumps(["EMAIL"]),
            "enabled": True,
        },
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(sa.text(f"DELETE FROM {SCHEMA}.notification_rules WHERE id = :id"), {"id": WORKFLOW_FAILED_RULE_ID})
    connection.execute(
        sa.text(f"DELETE FROM {SCHEMA}.notification_template_versions WHERE id = :id"),
        {"id": WORKFLOW_FAILED_VERSION_ID},
    )
    connection.execute(
        sa.text(f"DELETE FROM {SCHEMA}.notification_templates WHERE id = :id"), {"id": WORKFLOW_FAILED_TEMPLATE_ID}
    )
    op.drop_column("notification_deliveries", "variables", schema=SCHEMA)
