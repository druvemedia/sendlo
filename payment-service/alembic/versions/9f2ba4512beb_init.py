"""init

Revision ID: 9f2ba4512beb
Revises:
Create Date: 2026-07-20 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "9f2ba4512beb"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS payment")

    op.create_table(
        "plans",
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), server_default="INR", nullable=False),
        sa.Column(
            "billing_interval",
            sa.Enum("MONTHLY", "YEARLY", "ONE_TIME", name="billing_interval_enum", schema="payment"),
            nullable=False,
        ),
        sa.Column("trial_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("provider_plan_id", sa.String(64), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_plans_slug"),
        schema="payment",
    )

    op.create_table(
        "subscriptions",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("plan_id", sa.UUID(), nullable=False),
        sa.Column("provider_subscription_id", sa.String(64), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "PENDING", "TRIAL", "ACTIVE", "PAST_DUE", "CANCELLED", "EXPIRED",
                name="subscription_status_enum", schema="payment",
            ),
            server_default="PENDING",
            nullable=False,
        ),
        sa.Column("trial_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_at_period_end", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("short_url", sa.String(512), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["plan_id"], ["payment.plans.id"], name="fk_subscriptions_plan_id"),
        sa.PrimaryKeyConstraint("id"),
        schema="payment",
    )
    op.create_index("ix_payment_subscriptions_user_id", "subscriptions", ["user_id"], unique=False, schema="payment")
    op.create_index("ix_payment_subscriptions_plan_id", "subscriptions", ["plan_id"], unique=False, schema="payment")
    op.create_index(
        "uq_subscriptions_provider_subscription_id", "subscriptions", ["provider_subscription_id"],
        unique=True, schema="payment", postgresql_where=sa.text("provider_subscription_id IS NOT NULL"),
    )
    op.create_index(
        "ux_subscriptions_user_active", "subscriptions", ["user_id"],
        unique=True, schema="payment",
        postgresql_where=sa.text("status IN ('PENDING', 'TRIAL', 'ACTIVE', 'PAST_DUE')"),
    )
    op.create_index("ix_subscriptions_user_status", "subscriptions", ["user_id", "status"], unique=False, schema="payment")

    op.create_table(
        "payments",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("plan_id", sa.UUID(), nullable=False),
        sa.Column("subscription_id", sa.UUID(), nullable=True),
        sa.Column("provider_order_id", sa.String(64), nullable=True),
        sa.Column("provider_payment_id", sa.String(64), nullable=True),
        sa.Column("provider_invoice_id", sa.String(64), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), server_default="INR", nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "CREATED", "AUTHORIZED", "CAPTURED", "FAILED", "REFUNDED",
                name="payment_status_enum", schema="payment",
            ),
            server_default="CREATED",
            nullable=False,
        ),
        sa.Column("method", sa.String(32), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_description", sa.Text(), nullable=True),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["plan_id"], ["payment.plans.id"], name="fk_payments_plan_id"),
        sa.ForeignKeyConstraint(["subscription_id"], ["payment.subscriptions.id"], name="fk_payments_subscription_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_payment_id", name="uq_payments_provider_payment_id"),
        schema="payment",
    )
    op.create_index("ix_payment_payments_user_id", "payments", ["user_id"], unique=False, schema="payment")
    op.create_index("ix_payment_payments_subscription_id", "payments", ["subscription_id"], unique=False, schema="payment")
    op.create_index("ix_payments_provider_order_id", "payments", ["provider_order_id"], unique=False, schema="payment")
    op.create_index("ix_payments_user_id_created_at", "payments", ["user_id", "created_at"], unique=False, schema="payment")

    op.create_table(
        "invoices",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("subscription_id", sa.UUID(), nullable=True),
        sa.Column("payment_id", sa.UUID(), nullable=True),
        sa.Column("provider_invoice_id", sa.String(64), nullable=False),
        sa.Column("provider_invoice_number", sa.String(64), nullable=True),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), server_default="INR", nullable=False),
        sa.Column(
            "status",
            sa.Enum("ISSUED", "PAID", "VOID", name="invoice_status_enum", schema="payment"),
            server_default="ISSUED",
            nullable=False,
        ),
        sa.Column("invoice_url", sa.String(1024), nullable=True),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["subscription_id"], ["payment.subscriptions.id"], name="fk_invoices_subscription_id"),
        sa.ForeignKeyConstraint(["payment_id"], ["payment.payments.id"], name="fk_invoices_payment_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider_invoice_id", name="uq_invoices_provider_invoice_id"),
        schema="payment",
    )
    op.create_index("ix_payment_invoices_user_id", "invoices", ["user_id"], unique=False, schema="payment")
    op.create_index("ix_payment_invoices_subscription_id", "invoices", ["subscription_id"], unique=False, schema="payment")
    op.create_index("ix_invoices_user_id_created_at", "invoices", ["user_id", "created_at"], unique=False, schema="payment")

    op.create_table(
        "webhook_events",
        sa.Column("provider_event_id", sa.String(64), nullable=True),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("payload_fingerprint", sa.String(64), nullable=False),
        sa.Column(
            "processing_status",
            sa.Enum("PENDING", "PUBLISHED", "FAILED", name="processing_status_enum", schema="payment"),
            server_default="PENDING",
            nullable=False,
        ),
        sa.Column("publish_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("payload_fingerprint", name="uq_webhook_events_payload_fingerprint"),
        schema="payment",
    )
    op.create_index("ix_payment_webhook_events_event_type", "webhook_events", ["event_type"], unique=False, schema="payment")
    op.create_index(
        "ux_webhook_events_provider_event_id", "webhook_events", ["provider_event_id"],
        unique=True, schema="payment", postgresql_where=sa.text("provider_event_id IS NOT NULL"),
    )
    op.create_index("ix_webhook_events_processing_status", "webhook_events", ["processing_status"], unique=False, schema="payment")

    op.create_table(
        "audit_log",
        sa.Column("entity_type", sa.String(32), nullable=False),
        sa.Column("entity_id", sa.UUID(), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema="payment",
    )
    op.create_index(
        "ix_audit_log_entity_type_entity_id_created_at", "audit_log",
        ["entity_type", "entity_id", "created_at"], unique=False, schema="payment",
    )


def downgrade() -> None:
    op.drop_table("audit_log", schema="payment")
    op.drop_table("webhook_events", schema="payment")
    op.drop_table("invoices", schema="payment")
    op.drop_table("payments", schema="payment")
    op.drop_table("subscriptions", schema="payment")
    op.drop_table("plans", schema="payment")

    # DROP TABLE does not drop native enum types — drop each explicitly so a
    # re-run of upgrade() after downgrade doesn't fail with "type already exists".
    for enum_name in (
        "processing_status_enum",
        "invoice_status_enum",
        "payment_status_enum",
        "subscription_status_enum",
        "billing_interval_enum",
    ):
        sa.Enum(name=enum_name, schema="payment").drop(op.get_bind(), checkfirst=True)
