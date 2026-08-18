"""gate6 scheduled checks

Revision ID: f4b8e1a7d395
Revises: e1a7c9d4f286
Create Date: 2026-08-19 00:00:00.000000

Notification Platform project, Gate 6: seeds the three real scheduled-
check notifications (subscription expiring soon, usage threshold reached,
Instagram token expiring soon) across all three built channels
(EMAIL/IN_APP/PUSH) — 9 templates + 9 published versions + 3
`SCHEDULED_CHECK`-type rules, one rule per check, each fanning out to all
three channels (same "one rule, multiple channels" shape every other
seeded rule in this schema already uses).

No schema change — Gate 6 needed no new columns/indexes/tables, only new
read-only endpoints in payment-service/usage-service/instagram-service
(outside this schema) and application code in this service.
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f4b8e1a7d395"
down_revision: Union[str, None] = "e1a7c9d4f286"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"
SYSTEM_SEED_ADMIN_ID = "00000000-0000-0000-0000-000000000000"

# fmt: off
SUBSCRIPTION_EMAIL_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0008"
SUBSCRIPTION_EMAIL_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0009"
SUBSCRIPTION_IN_APP_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d000a"
SUBSCRIPTION_IN_APP_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d000b"
SUBSCRIPTION_PUSH_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d000c"
SUBSCRIPTION_PUSH_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d000d"
SUBSCRIPTION_RULE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d000e"

USAGE_EMAIL_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d000f"
USAGE_EMAIL_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0010"
USAGE_IN_APP_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0011"
USAGE_IN_APP_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0012"
USAGE_PUSH_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0013"
USAGE_PUSH_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0014"
USAGE_RULE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0015"

INSTAGRAM_EMAIL_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0016"
INSTAGRAM_EMAIL_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0017"
INSTAGRAM_IN_APP_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0018"
INSTAGRAM_IN_APP_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d0019"
INSTAGRAM_PUSH_TEMPLATE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d001a"
INSTAGRAM_PUSH_VERSION_ID = "8f14e45f-ceea-467e-adc9-15b90c3d001b"
INSTAGRAM_RULE_ID = "8f14e45f-ceea-467e-adc9-15b90c3d001c"
# fmt: on

# Informational only (`variables_used` is an audit/display field, never
# read by rendering — that reads `variables` at dispatch time) — the set
# of `{{token}}`s each check's content actually references, matching
# `app/core/variable_allowlist.py`'s entries for these three keys.
_VARIABLES_USED = {
    "subscription_expiring_soon": ["status", "current_period_end"],
    "usage_threshold_reached": ["percent", "metric", "used", "limit"],
    "instagram_token_expiring_soon": ["username", "token_expires_at"],
}

# Each entry: (notification_key, category, [(channel, template_id, version_id, content), ...], rule_id)
_CHECKS = [
    (
        "subscription_expiring_soon",
        "BILLING",
        [
            (
                "EMAIL", SUBSCRIPTION_EMAIL_TEMPLATE_ID, SUBSCRIPTION_EMAIL_VERSION_ID,
                {
                    "subject": "Your subscription is expiring soon",
                    "blocks": [
                        {"type": "heading", "text": "Your plan is expiring soon"},
                        {
                            "type": "text",
                            "text": "Your {{status}} subscription expires on {{current_period_end}}. "
                            "Renew now to keep uninterrupted access.",
                        },
                        {"type": "button", "label": "Manage subscription", "url": "https://app.sendlo.app/billing"},
                        {"type": "footer"},
                    ],
                },
            ),
            (
                "IN_APP", SUBSCRIPTION_IN_APP_TEMPLATE_ID, SUBSCRIPTION_IN_APP_VERSION_ID,
                {
                    "title": "Subscription expiring soon",
                    "body": "Your {{status}} plan expires on {{current_period_end}}.",
                    "icon": "billing", "action_url": "/billing",
                },
            ),
            (
                "PUSH", SUBSCRIPTION_PUSH_TEMPLATE_ID, SUBSCRIPTION_PUSH_VERSION_ID,
                {
                    "title": "Subscription expiring soon",
                    "body": "Your {{status}} plan expires on {{current_period_end}}.",
                    "deep_link": "sendlo://billing", "image_url": None,
                },
            ),
        ],
        SUBSCRIPTION_RULE_ID,
    ),
    (
        "usage_threshold_reached",
        "PRODUCT",
        [
            (
                "EMAIL", USAGE_EMAIL_TEMPLATE_ID, USAGE_EMAIL_VERSION_ID,
                {
                    "subject": "You're at {{percent}}% of your {{metric}} limit",
                    "blocks": [
                        {"type": "heading", "text": "You're approaching your usage limit"},
                        {
                            "type": "text",
                            "text": "You've used {{used}} of {{limit}} for {{metric}} this period "
                            "({{percent}}%).",
                        },
                        {"type": "button", "label": "View usage", "url": "https://app.sendlo.app/usage"},
                        {"type": "footer"},
                    ],
                },
            ),
            (
                "IN_APP", USAGE_IN_APP_TEMPLATE_ID, USAGE_IN_APP_VERSION_ID,
                {
                    "title": "Usage threshold reached",
                    "body": "{{used}}/{{limit}} {{metric}} used ({{percent}}%).",
                    "icon": "usage", "action_url": "/usage",
                },
            ),
            (
                "PUSH", USAGE_PUSH_TEMPLATE_ID, USAGE_PUSH_VERSION_ID,
                {
                    "title": "Usage threshold reached",
                    "body": "{{used}}/{{limit}} {{metric}} used ({{percent}}%).",
                    "deep_link": "sendlo://usage", "image_url": None,
                },
            ),
        ],
        USAGE_RULE_ID,
    ),
    (
        "instagram_token_expiring_soon",
        "PRODUCT",
        [
            (
                "EMAIL", INSTAGRAM_EMAIL_TEMPLATE_ID, INSTAGRAM_EMAIL_VERSION_ID,
                {
                    "subject": "Your Instagram connection is expiring soon",
                    "blocks": [
                        {"type": "heading", "text": "Reconnect your Instagram account"},
                        {
                            "type": "text",
                            "text": "The connection for @{{username}} expires on {{token_expires_at}}. "
                            "Reconnect to avoid interrupting your automations.",
                        },
                        {
                            "type": "button", "label": "Manage connection",
                            "url": "https://app.sendlo.app/settings/instagram",
                        },
                        {"type": "footer"},
                    ],
                },
            ),
            (
                "IN_APP", INSTAGRAM_IN_APP_TEMPLATE_ID, INSTAGRAM_IN_APP_VERSION_ID,
                {
                    "title": "Instagram connection expiring soon",
                    "body": "@{{username}}'s connection expires on {{token_expires_at}}.",
                    "icon": "instagram", "action_url": "/settings/instagram",
                },
            ),
            (
                "PUSH", INSTAGRAM_PUSH_TEMPLATE_ID, INSTAGRAM_PUSH_VERSION_ID,
                {
                    "title": "Instagram connection expiring soon",
                    "body": "@{{username}}'s connection expires on {{token_expires_at}}.",
                    "deep_link": "sendlo://settings/instagram", "image_url": None,
                },
            ),
        ],
        INSTAGRAM_RULE_ID,
    ),
]


def upgrade() -> None:
    connection = op.get_bind()

    for notification_key, category, channel_rows, rule_id in _CHECKS:
        for channel, template_id, version_id, content in channel_rows:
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
                    "id": template_id,
                    "notification_key": notification_key,
                    "channel": channel,
                    "name": f"{notification_key} ({channel})",
                    "category": category,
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
                    "id": version_id,
                    "template_id": template_id,
                    "version_number": 1,
                    "status": "PUBLISHED",
                    "content": json.dumps(content),
                    "variables_used": json.dumps(_VARIABLES_USED[notification_key]),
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
                    :trigger_source, NULL, CAST(:channels AS jsonb), true
                )
                """
            ),
            {
                "id": rule_id,
                "notification_key": notification_key,
                "trigger_type": "SCHEDULED_CHECK",
                "trigger_source": notification_key,
                "channels": json.dumps(["EMAIL", "IN_APP", "PUSH"]),
            },
        )


def downgrade() -> None:
    connection = op.get_bind()
    for notification_key, _category, channel_rows, rule_id in _CHECKS:
        connection.execute(sa.text(f"DELETE FROM {SCHEMA}.notification_rules WHERE id = :id"), {"id": rule_id})
        for _channel, template_id, version_id, _content in channel_rows:
            connection.execute(
                sa.text(f"DELETE FROM {SCHEMA}.notification_template_versions WHERE id = :id"), {"id": version_id}
            )
            connection.execute(
                sa.text(f"DELETE FROM {SCHEMA}.notification_templates WHERE id = :id"), {"id": template_id}
            )
