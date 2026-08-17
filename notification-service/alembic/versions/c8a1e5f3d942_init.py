"""init

Revision ID: c8a1e5f3d942
Revises:
Create Date: 2026-08-18 00:00:00.000000

Notification Platform project, Gate 1 (scaffold): creates the
`notification` Postgres schema and all seven tables from
`docs/NOTIFICATION_PLATFORM_IMPLEMENTATION_PLAN.md` §5. Purely additive
against the rest of the platform — no existing service's schema is
touched, and this service consumes existing domain events/internal read
APIs read-only, never writing to another service's tables.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8a1e5f3d942"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"


def upgrade() -> None:
    # Portable if run against a bare Postgres that never ran
    # infra/postgres/init-schemas.sql.
    op.execute("CREATE SCHEMA IF NOT EXISTS notification")

    # ------------------------------------------------------------------
    # notification_templates — one row per (notification_key, channel).
    # ------------------------------------------------------------------
    op.create_table(
        "notification_templates",
        sa.Column("notification_key", sa.String(100), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("EMAIL", "PUSH", "IN_APP", "SMS", name="notification_channel_enum", schema=SCHEMA),
            nullable=False,
        ),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "category",
            sa.Enum(
                "AUTHENTICATION", "ONBOARDING", "AUTOMATION", "BILLING", "PRODUCT", "SECURITY", "SYSTEM",
                name="notification_template_category_enum", schema=SCHEMA,
            ),
            nullable=False,
        ),
        sa.Column(
            "preference_tier",
            sa.Enum(
                "MANDATORY", "OPTIONAL", "MARKETING", name="notification_preference_tier_enum", schema=SCHEMA,
            ),
            nullable=False,
        ),
        sa.Column("is_system", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("notification_key", "channel", name="uq_notification_templates_key_channel"),
        schema=SCHEMA,
    )

    # ------------------------------------------------------------------
    # notification_template_versions — append-only version history.
    # ------------------------------------------------------------------
    op.create_table(
        "notification_template_versions",
        sa.Column("template_id", sa.UUID(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "DRAFT", "PUBLISHED", "ARCHIVED", name="notification_template_version_status_enum", schema=SCHEMA,
            ),
            server_default="DRAFT",
            nullable=False,
        ),
        sa.Column("content", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column("variables_used", sa.dialects.postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["template_id"], ["notification.notification_templates.id"],
            name="fk_notification_template_versions_template_id", ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "template_id", "version_number", name="uq_notification_template_versions_template_version"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ux_notification_template_versions_one_published", "notification_template_versions", ["template_id"],
        unique=True, schema=SCHEMA, postgresql_where=sa.text("status = 'PUBLISHED'"),
    )

    # ------------------------------------------------------------------
    # notification_rules
    # ------------------------------------------------------------------
    op.create_table(
        "notification_rules",
        sa.Column("notification_key", sa.String(100), nullable=False),
        sa.Column(
            "trigger_type",
            sa.Enum("EVENT", "SCHEDULED_CHECK", name="notification_trigger_type_enum", schema=SCHEMA),
            nullable=False,
        ),
        sa.Column("trigger_source", sa.String(150), nullable=False),
        sa.Column("condition", sa.dialects.postgresql.JSONB(), nullable=True),
        sa.Column("channels", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("updated_by", sa.UUID(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_notification_rules_trigger", "notification_rules", ["trigger_type", "trigger_source"], schema=SCHEMA
    )

    # ------------------------------------------------------------------
    # notification_campaigns
    # ------------------------------------------------------------------
    op.create_table(
        "notification_campaigns",
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column("notification_key", sa.String(100), nullable=True),
        sa.Column("ad_hoc_content", sa.dialects.postgresql.JSONB(), nullable=True),
        sa.Column("segment_filter", sa.dialects.postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("channels", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "DRAFT", "SCHEDULED", "SENDING", "COMPLETED", "CANCELLED", "FAILED",
                name="notification_campaign_status_enum", schema=SCHEMA,
            ),
            server_default="DRAFT",
            nullable=False,
        ),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column("audience_estimate", sa.Integer(), nullable=True),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key", name="uq_notification_campaigns_idempotency_key"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_notification_campaigns_status_scheduled", "notification_campaigns", ["status", "scheduled_for"],
        schema=SCHEMA,
    )

    # ------------------------------------------------------------------
    # notification_deliveries — the delivery log AND the durable outbox.
    # ------------------------------------------------------------------
    op.create_table(
        "notification_deliveries",
        sa.Column("notification_key", sa.String(100), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("EMAIL", "PUSH", "IN_APP", "SMS", name="notification_channel_enum", schema=SCHEMA),
            nullable=False,
        ),
        sa.Column("recipient_user_id", sa.UUID(), nullable=True),
        sa.Column("recipient_admin_user_id", sa.UUID(), nullable=True),
        sa.Column("template_version_id", sa.UUID(), nullable=True),
        sa.Column("campaign_id", sa.UUID(), nullable=True),
        sa.Column("triggering_event_id", sa.String(150), nullable=True),
        sa.Column("correlation_id", sa.String(64), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "PENDING", "SENDING", "SENT", "DELIVERED", "FAILED", "BOUNCED", "SUPPRESSED",
                name="notification_delivery_status_enum", schema=SCHEMA,
            ),
            server_default="PENDING",
            nullable=False,
        ),
        sa.Column("provider", sa.String(50), nullable=True),
        sa.Column("provider_message_id", sa.String(150), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["template_version_id"], ["notification.notification_template_versions.id"],
            name="fk_notification_deliveries_template_version_id",
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["notification.notification_campaigns.id"],
            name="fk_notification_deliveries_campaign_id",
        ),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index(
        "ux_notification_deliveries_event_dedup", "notification_deliveries",
        ["triggering_event_id", "notification_key", "channel", "recipient_user_id"],
        unique=True, schema=SCHEMA, postgresql_where=sa.text("triggering_event_id IS NOT NULL"),
    )
    op.create_index(
        "ux_notification_deliveries_campaign_dedup", "notification_deliveries",
        ["campaign_id", "channel", "recipient_user_id"],
        unique=True, schema=SCHEMA, postgresql_where=sa.text("campaign_id IS NOT NULL"),
    )
    op.create_index(
        "ix_notification_deliveries_status_retry", "notification_deliveries", ["status", "next_retry_at"],
        schema=SCHEMA,
    )
    op.create_index(
        "ix_notification_deliveries_recipient_created", "notification_deliveries",
        ["recipient_user_id", "created_at"], schema=SCHEMA,
    )

    # ------------------------------------------------------------------
    # notification_preferences
    # ------------------------------------------------------------------
    op.create_table(
        "notification_preferences",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("marketing_opt_in", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "optional_channels", sa.dialects.postgresql.JSONB(),
            server_default='{"email": true, "push": true, "in_app": true}', nullable=False,
        ),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_notification_preferences_user_id"),
        schema=SCHEMA,
    )

    # ------------------------------------------------------------------
    # device_tokens
    # ------------------------------------------------------------------
    op.create_table(
        "device_tokens",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "platform", sa.Enum("IOS", "ANDROID", "WEB", name="notification_platform_enum", schema=SCHEMA),
            nullable=False,
        ),
        sa.Column("device_id", sa.String(255), nullable=False),
        sa.Column("credential", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column("is_valid", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "device_id", name="uq_device_tokens_user_device"),
        schema=SCHEMA,
    )
    op.create_index("ix_device_tokens_user_id", "device_tokens", ["user_id"], schema=SCHEMA)

    # ------------------------------------------------------------------
    # in_app_notifications
    # ------------------------------------------------------------------
    op.create_table(
        "in_app_notifications",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("notification_key", sa.String(100), nullable=False),
        sa.Column("delivery_id", sa.UUID(), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("icon_url", sa.String(500), nullable=True),
        sa.Column("action_url", sa.String(500), nullable=True),
        sa.Column("is_read", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["delivery_id"], ["notification.notification_deliveries.id"],
            name="fk_in_app_notifications_delivery_id",
        ),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index("ix_in_app_notifications_user_id", "in_app_notifications", ["user_id"], schema=SCHEMA)
    op.create_index(
        "ix_in_app_notifications_user_unread", "in_app_notifications", ["user_id", "is_read", "created_at"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("in_app_notifications", schema=SCHEMA)
    op.drop_table("device_tokens", schema=SCHEMA)
    op.drop_table("notification_preferences", schema=SCHEMA)
    op.drop_table("notification_deliveries", schema=SCHEMA)
    op.drop_table("notification_campaigns", schema=SCHEMA)
    op.drop_table("notification_rules", schema=SCHEMA)
    op.drop_table("notification_template_versions", schema=SCHEMA)
    op.drop_table("notification_templates", schema=SCHEMA)
