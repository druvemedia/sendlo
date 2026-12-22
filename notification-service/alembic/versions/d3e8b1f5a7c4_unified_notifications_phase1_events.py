"""unified notifications phase 1: condition state table, event templates and rules

1. New table `notification.notification_condition_states` (additive): one row per user,
   condition and subject, so one unresolved condition (an Instagram account that must be
   reconnected) is announced once. See the model's docstring.

2. Seeds the Phase 1 notification templates (each with one PUBLISHED version) and their rules.
   The rules engine's own code decides which events can notify at all
   (`app/services/event_notifications.py`): first-sync review backfills, replays, abandoned
   checkouts and failed sign-ins never do, whatever these rows say.

   | notification_key | trigger | channels (tier) |
   |---|---|---|
   | gmb_review_received | gmb.review.discovered | IN_APP, PUSH (optional) |
   | gmb_reply_published | gmb.reply.published, origin AUTOMATION | IN_APP, PUSH (optional) |
   | gmb_post_published | gmb.post.published | IN_APP, PUSH (optional) |
   | gmb_post_failed | gmb.post.failed | IN_APP, PUSH, EMAIL (optional) |
   | gmb_connection_lost | gmb.status.changed | IN_APP, PUSH, EMAIL (optional) |
   | instagram_connected | instagram_account.connected | IN_APP (optional) |
   | instagram_connection_lost | instagram_status.changed, reason token_refresh_failed | IN_APP, PUSH, EMAIL (optional) |
   | instagram_disconnected | instagram_status.changed, reason user_disconnected | IN_APP (optional) |
   | account_security_alert | auth.security_event, 5 actions | IN_APP, PUSH (mandatory) |
   | payment_succeeded | payment.succeeded | IN_APP (optional) |
   | payment_failed | payment.failed | IN_APP (optional) |
   | payment_refunded | payment.refunded | IN_APP (optional), EMAIL (mandatory) |
   | subscription_activated | subscription.activated | IN_APP (optional) |
   | subscription_renewed | subscription.renewed | IN_APP (optional) |
   | subscription_cancelled | subscription.cancelled | IN_APP, EMAIL (optional) |
   | subscription_expired | subscription.expired | IN_APP, EMAIL (mandatory), PUSH (optional) |
   | trial_started | trial.started | IN_APP (optional) |

   Security notices have no EMAIL template: auth-service already emails them itself.

   Ids are deterministic (uuid5 of the key and channel), so re-running is a no-op: a template
   whose (notification_key, channel) already exists is left alone (an admin may have made it),
   and a rule is added only when no rule for that key and trigger exists.

   Every rule is seeded DISABLED (`enabled = false`): deploying this migration and the new image
   sends nothing. Each rule is enabled deliberately, per notification key, by an administrator
   (admin-service `PATCH /api/v1/admin/notifications/rules/{rule_id}`) once product has approved it.
   Re-running the seed never enables a rule and never changes an existing rule, so an
   administrator's enabled/disabled choice is kept.

Order: run this before (or with) the new notification-service image; the old image ignores the
new rules (no extractor for those events) and never reads the new table.

Downgrade: removes the seeded rules (nothing fires any more), then each seeded template whose
versions no delivery references; templates already used for a delivery are kept (deliveries
reference their versions) but have no rule. Drops the condition-state table.

Revision ID: d3e8b1f5a7c4
Revises: c9a4d7e2f6b8
Create Date: 2026-12-22 12:00:00.000000

"""
import json
import re
import uuid
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd3e8b1f5a7c4'
down_revision: Union[str, None] = 'c9a4d7e2f6b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"
SYSTEM_SEED_ADMIN_ID = "00000000-0000-0000-0000-000000000000"
_NAMESPACE = uuid.UUID("8f14e45f-ceea-467e-adc9-15b90c3d0200")
_VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")

M, O = "MANDATORY", "OPTIONAL"


def _in_app(title: str, body: str, icon: str, action_url: str) -> dict:
    return {"title": title, "body": body, "icon": icon, "action_url": action_url}


def _push(title: str, body: str, deep_link: str) -> dict:
    return {"title": title, "body": body, "deep_link": deep_link, "image_url": None}


def _email(subject: str, preheader: str, heading: str, text: str, button_label: str, url: str) -> dict:
    return {
        "subject": subject,
        "preheader": preheader,
        "blocks": [
            {"type": "heading", "text": heading},
            {"type": "text", "text": text},
            {"type": "button", "label": button_label, "url": url},
            {"type": "divider"},
            {"type": "footer"},
        ],
    }


_REVIEW = "A customer left a new review on your Google Business Profile."
_AUTO_REPLY = "Sendlo posted an automatic reply to a Google review."
_POST_LIVE = "Your scheduled Google post is now live."
_GMB_LOST = ("Sendlo can no longer reach your Google Business Profile. Reconnect it to keep reviews "
             "and posts up to date.")
_IG_LOST = ("{{account_label}} was disconnected because Instagram no longer accepts its sign-in. "
            "Reconnect it to keep your automations running.")
_EXPIRED = "Your {{plan_name}} plan has ended. Choose a plan in Billing to keep using paid features."

# (notification_key, trigger_source, condition, category, [(channel, tier, content), ...])
SPECS: list[tuple[str, str, dict | None, str, list[tuple[str, str, dict]]]] = [
    ("gmb_review_received", "gmb.review.discovered", None, "PRODUCT", [
        ("IN_APP", O, _in_app("New Google review", _REVIEW, "google", "/gmb")),
        ("PUSH", O, _push("New Google review", _REVIEW, "sendlo://gmb/review/{{gmb_review_id}}")),
    ]),
    ("gmb_reply_published", "gmb.reply.published", {"origin": "AUTOMATION"}, "AUTOMATION", [
        ("IN_APP", O, _in_app("Automatic reply posted", _AUTO_REPLY, "google", "/gmb")),
        ("PUSH", O, _push("Automatic reply posted", _AUTO_REPLY, "sendlo://gmb/review/{{gmb_review_id}}")),
    ]),
    ("gmb_post_published", "gmb.post.published", None, "PRODUCT", [
        ("IN_APP", O, _in_app("Scheduled post published", _POST_LIVE, "google", "/gmb")),
        ("PUSH", O, _push("Scheduled post published", _POST_LIVE, "sendlo://gmb/post/{{post_id}}")),
    ]),
    ("gmb_post_failed", "gmb.post.failed", None, "PRODUCT", [
        ("IN_APP", O, _in_app("Scheduled post not published", "{{failure_message}}", "warning", "/gmb")),
        ("PUSH", O, _push("Scheduled post not published", "{{failure_message}}", "sendlo://gmb/post/{{post_id}}")),
        ("EMAIL", O, _email("Your scheduled Google post was not published", "A scheduled post needs your attention",
                            "A scheduled post was not published", "{{failure_message}}", "Open Sendlo", "/gmb")),
    ]),
    ("gmb_connection_lost", "gmb.status.changed", None, "SYSTEM", [
        ("IN_APP", O, _in_app("Reconnect Google Business Profile", _GMB_LOST, "warning", "/gmb")),
        ("PUSH", O, _push("Reconnect Google Business Profile", _GMB_LOST, "sendlo://gmb")),
        ("EMAIL", O, _email("Reconnect your Google Business Profile", "Sendlo lost access to your Google account",
                            "Your Google Business Profile is disconnected", _GMB_LOST, "Reconnect", "/gmb")),
    ]),
    ("instagram_connected", "instagram_account.connected", None, "SYSTEM", [
        ("IN_APP", O, _in_app("Instagram connected", "{{account_label}} is connected to Sendlo.", "instagram",
                              "/instagram")),
    ]),
    ("instagram_connection_lost", "instagram_status.changed", {"reason": "token_refresh_failed"}, "SYSTEM", [
        ("IN_APP", O, _in_app("Reconnect Instagram", _IG_LOST, "instagram", "/instagram")),
        ("PUSH", O, _push("Reconnect Instagram", _IG_LOST, "sendlo://connected-accounts")),
        ("EMAIL", O, _email("Reconnect your Instagram account", "Your automations are paused until you reconnect",
                            "Your Instagram account is disconnected", _IG_LOST, "Reconnect", "/instagram")),
    ]),
    ("instagram_disconnected", "instagram_status.changed", {"reason": "user_disconnected"}, "SYSTEM", [
        ("IN_APP", O, _in_app("Instagram disconnected", "{{account_label}} was disconnected from Sendlo.", "instagram",
                              "/instagram")),
    ]),
    ("account_security_alert", "auth.security_event",
     {"action": ["PHONE_CHANGED", "EMAIL_CHANGED", "SESSIONS_REVOKED", "GOOGLE_LINKED", "GOOGLE_UNLINKED"]},
     "SECURITY", [
        ("IN_APP", M, _in_app("{{security_title}}", "{{security_message}}", "security", "/settings")),
        ("PUSH", M, _push("{{security_title}}", "{{security_message}}", "sendlo://security")),
    ]),
    ("payment_succeeded", "payment.succeeded", None, "BILLING", [
        ("IN_APP", O, _in_app("Payment received", "We received your payment of {{amount}}.", "billing", "/billing")),
    ]),
    ("payment_failed", "payment.failed", None, "BILLING", [
        ("IN_APP", O, _in_app("Payment failed", "Your payment of {{amount}} didn't go through. You can try again "
                              "from Billing.", "billing", "/billing")),
    ]),
    ("payment_refunded", "payment.refunded", None, "BILLING", [
        ("IN_APP", O, _in_app("Refund issued", "{{refund_kind}} of {{amount}} was issued for your payment.", "billing",
                              "/billing")),
        ("EMAIL", M, _email("Your Sendlo refund", "A refund was issued for your payment", "Refund issued",
                            "{{refund_kind}} of {{amount}} was issued for your payment.", "View billing", "/billing")),
    ]),
    ("subscription_activated", "subscription.activated", None, "BILLING", [
        ("IN_APP", O, _in_app("Plan active", "Your {{plan_name}} plan is now active.", "billing", "/billing")),
    ]),
    ("subscription_renewed", "subscription.renewed", None, "BILLING", [
        ("IN_APP", O, _in_app("Plan renewed", "Your {{plan_name}} plan was renewed for {{amount}}.", "billing",
                              "/billing")),
    ]),
    ("subscription_cancelled", "subscription.cancelled", None, "BILLING", [
        ("IN_APP", O, _in_app("Plan cancelled", "Your {{plan_name}} plan has been cancelled.", "billing", "/billing")),
        ("EMAIL", O, _email("Your Sendlo plan was cancelled", "Your plan has been cancelled", "Plan cancelled",
                            "Your {{plan_name}} plan has been cancelled.", "View billing", "/billing")),
    ]),
    ("subscription_expired", "subscription.expired", None, "BILLING", [
        ("IN_APP", M, _in_app("Plan ended", _EXPIRED, "billing", "/billing")),
        ("EMAIL", M, _email("Your Sendlo plan has ended", "Choose a plan to keep using paid features", "Your plan has ended",
                            _EXPIRED, "Choose a plan", "/billing")),
        ("PUSH", O, _push("Plan ended", _EXPIRED, "sendlo://billing")),
    ]),
    ("trial_started", "trial.started", None, "BILLING", [
        ("IN_APP", O, _in_app("Trial started", "Your free trial runs until {{trial_end}}.", "billing", "/billing")),
    ]),
]


def _id(*parts: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, ":".join(parts)))


def template_id(key: str, channel: str) -> str:
    return _id(key, channel, "template")


def version_id(key: str, channel: str) -> str:
    return _id(key, channel, "version")


def rule_id(key: str) -> str:
    return _id(key, "rule")


def _variables_used(node) -> list[str]:
    found: list[str] = []

    def walk(value) -> None:
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str):
            for name in _VARIABLE.findall(value):
                if name not in found:
                    found.append(name)

    walk(node)
    return found


def _name(key: str, channel: str) -> str:
    return f"{key.replace('_', ' ').capitalize()} ({channel.replace('_', '-').lower()})"


def upgrade() -> None:
    op.create_table(
        'notification_condition_states',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('recipient_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('condition_key', sa.String(100), nullable=False),
        sa.Column('subject_key', sa.String(150), nullable=False),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('last_event_occurred_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('activated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.UniqueConstraint('recipient_user_id', 'condition_key', 'subject_key',
                            name='uq_notification_condition_states_subject'),
        schema=SCHEMA,
    )
    seed_templates_and_rules(op.get_bind())


def seed_templates_and_rules(connection) -> None:
    """Inserts each missing template (with its PUBLISHED version 1) and each missing rule. Rules are
    inserted DISABLED. Anything that already exists is left exactly as it is: a re-run never enables
    a rule, re-enables one an administrator disabled, or edits a template."""
    for key, trigger_source, condition, category, channels in SPECS:
        for channel, tier, content in channels:
            exists = connection.execute(
                sa.text(
                    f"SELECT 1 FROM {SCHEMA}.notification_templates "
                    f"WHERE notification_key = :k AND channel = CAST(:c AS {SCHEMA}.notification_channel_enum)"
                ),
                {"k": key, "c": channel},
            ).first()
            if exists:
                continue
            connection.execute(
                sa.text(
                    f"""
                    INSERT INTO {SCHEMA}.notification_templates (
                        id, notification_key, channel, name, category, preference_tier, is_system
                    ) VALUES (
                        :id, :key, CAST(:channel AS {SCHEMA}.notification_channel_enum), :name,
                        CAST(:category AS {SCHEMA}.notification_template_category_enum),
                        CAST(:tier AS {SCHEMA}.notification_preference_tier_enum), false
                    )
                    """
                ),
                {"id": template_id(key, channel), "key": key, "channel": channel, "name": _name(key, channel),
                 "category": category, "tier": tier},
            )
            connection.execute(
                sa.text(
                    f"""
                    INSERT INTO {SCHEMA}.notification_template_versions (
                        id, template_id, version_number, status, content, variables_used, created_by, published_at
                    ) VALUES (
                        :id, :template_id, 1, CAST('PUBLISHED' AS {SCHEMA}.notification_template_version_status_enum),
                        CAST(:content AS jsonb), CAST(:variables_used AS jsonb), :created_by, now()
                    )
                    """
                ),
                {"id": version_id(key, channel), "template_id": template_id(key, channel),
                 "content": json.dumps(content), "variables_used": json.dumps(_variables_used(content)),
                 "created_by": SYSTEM_SEED_ADMIN_ID},
            )

        has_rule = connection.execute(
            sa.text(
                f"SELECT 1 FROM {SCHEMA}.notification_rules WHERE notification_key = :k AND trigger_source = :s"
            ),
            {"k": key, "s": trigger_source},
        ).first()
        if has_rule:
            continue
        connection.execute(
            sa.text(
                f"""
                INSERT INTO {SCHEMA}.notification_rules (
                    id, notification_key, trigger_type, trigger_source, condition, channels, enabled
                ) VALUES (
                    :id, :key, CAST('EVENT' AS {SCHEMA}.notification_trigger_type_enum), :source,
                    CAST(:condition AS jsonb), CAST(:channels AS jsonb), false
                )
                """
            ),
            {"id": rule_id(key), "key": key, "source": trigger_source,
             "condition": json.dumps(condition) if condition is not None else None,
             "channels": json.dumps([channel for channel, _tier, _content in channels])},
        )


def downgrade() -> None:
    connection = op.get_bind()
    for key, _source, _condition, _category, channels in SPECS:
        connection.execute(sa.text(f"DELETE FROM {SCHEMA}.notification_rules WHERE id = :id"), {"id": rule_id(key)})
        for channel, _tier, _content in channels:
            used = connection.execute(
                sa.text(
                    f"SELECT 1 FROM {SCHEMA}.notification_deliveries d "
                    f"JOIN {SCHEMA}.notification_template_versions v ON v.id = d.template_version_id "
                    f"WHERE v.template_id = :t LIMIT 1"
                ),
                {"t": template_id(key, channel)},
            ).first()
            if used:
                continue
            connection.execute(
                sa.text(f"DELETE FROM {SCHEMA}.notification_template_versions WHERE template_id = :t"),
                {"t": template_id(key, channel)},
            )
            connection.execute(
                sa.text(f"DELETE FROM {SCHEMA}.notification_templates WHERE id = :t"), {"t": template_id(key, channel)}
            )
    op.drop_table('notification_condition_states', schema=SCHEMA)
