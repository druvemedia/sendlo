"""init — Review Collector RC-1 schema

Revision ID: b7d1e93a2c40
Revises:
Create Date: 2026-09-03 00:00:00.000000

Creates the `review` schema: businesses, business_context_versions
(owner + super-admin provenance, versioned), locations, campaigns
(opaque public token), review_sessions (server-owned state machine), and
review_outbox (transactional outbox for `review.*` events).

Additive only — no other schema is touched.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b7d1e93a2c40"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    # Portable if run against a bare Postgres that never ran
    # infra/postgres/init-schemas.sql.
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")

    context_source_enum = sa.Enum(
        "BUSINESS_OWNER", "SUPER_ADMIN", name="context_source_enum", schema=SCHEMA
    )
    campaign_type_enum = sa.Enum(
        "RECEPTION", "BILLING", "STAFF", "WHATSAPP", "OTHER", name="campaign_type_enum", schema=SCHEMA
    )
    session_state_enum = sa.Enum(
        "STARTED", "RATED", "COMPLETED", "ABANDONED", name="session_state_enum", schema=SCHEMA
    )
    review_route_enum = sa.Enum("GOOGLE", "PRIVATE", name="review_route_enum", schema=SCHEMA)
    outbox_status_enum = sa.Enum(
        "PENDING", "PUBLISHED", "FAILED", name="outbox_status_enum", schema=SCHEMA
    )

    # --- businesses ---
    op.create_table(
        "businesses",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("niche", sa.String(length=120), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_businesses_user_id", "businesses", ["user_id"], schema=SCHEMA)

    # --- business_context_versions ---
    op.create_table(
        "business_context_versions",
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("source", context_source_enum, nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("brand_tone", sa.String(length=255), nullable=True),
        sa.Column("language", sa.String(length=16), server_default="en", nullable=False),
        sa.Column("preferred_terminology", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("services", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("products", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("areas_served", postgresql.ARRAY(sa.String(length=255)), nullable=True),
        sa.Column("emphasize", postgresql.ARRAY(sa.String(length=255)), nullable=True),
        sa.Column("avoid", postgresql.ARRAY(sa.String(length=255)), nullable=True),
        sa.Column("seo_keywords", postgresql.ARRAY(sa.String(length=255)), nullable=True),
        sa.Column("review_writing_preferences", sa.Text(), nullable=True),
        sa.Column("additional_instructions", sa.Text(), nullable=True),
        sa.Column("created_by_user_id", sa.UUID(), nullable=True),
        sa.Column("created_by_admin_id", sa.String(length=64), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["business_id"], [f"{SCHEMA}.businesses.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("business_id", "source", "version", name="uq_bcv_business_source_version"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_bcv_business_id", "business_context_versions", ["business_id"], schema=SCHEMA)
    op.create_index(
        "uq_bcv_active_per_source",
        "business_context_versions",
        ["business_id", "source"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("is_active"),
    )

    # --- locations ---
    op.create_table(
        "locations",
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("address", sa.String(length=1024), nullable=True),
        sa.Column("area_served", sa.String(length=255), nullable=True),
        sa.Column("google_review_url", sa.String(length=2048), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["business_id"], [f"{SCHEMA}.businesses.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_locations_business_id", "locations", ["business_id"], schema=SCHEMA)

    # --- campaigns ---
    op.create_table(
        "campaigns",
        sa.Column("location_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("campaign_type", campaign_type_enum, server_default="OTHER", nullable=False),
        sa.Column("public_token", sa.String(length=64), nullable=False),
        sa.Column("google_review_url", sa.String(length=2048), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("settings", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["location_id"], [f"{SCHEMA}.locations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("public_token", name="uq_review_campaigns_public_token"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_campaigns_location_id", "campaigns", ["location_id"], schema=SCHEMA)

    # --- review_sessions ---
    op.create_table(
        "review_sessions",
        sa.Column("campaign_id", sa.UUID(), nullable=False),
        sa.Column("session_token", sa.String(length=64), nullable=False),
        sa.Column("state", session_state_enum, server_default="STARTED", nullable=False),
        sa.Column("rating", sa.SmallInteger(), nullable=True),
        sa.Column("route", review_route_enum, nullable=True),
        sa.Column("device", sa.String(length=32), nullable=True),
        sa.Column("referrer", sa.String(length=512), nullable=True),
        sa.Column("ip_hash", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("rated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["campaign_id"], [f"{SCHEMA}.campaigns.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_token", name="uq_review_sessions_session_token"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_sessions_campaign_id", "review_sessions", ["campaign_id"], schema=SCHEMA)
    op.create_index(
        "ix_review_sessions_campaign_state", "review_sessions", ["campaign_id", "state"], schema=SCHEMA
    )

    # --- review_outbox ---
    op.create_table(
        "review_outbox",
        sa.Column("event_name", sa.String(length=100), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("processing_status", outbox_status_enum, server_default="PENDING", nullable=False),
        sa.Column("publish_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_review_outbox_processing_status", "review_outbox", ["processing_status"], schema=SCHEMA
    )


def downgrade() -> None:
    op.drop_index("ix_review_outbox_processing_status", table_name="review_outbox", schema=SCHEMA)
    op.drop_table("review_outbox", schema=SCHEMA)

    op.drop_index("ix_review_sessions_campaign_state", table_name="review_sessions", schema=SCHEMA)
    op.drop_index("ix_review_sessions_campaign_id", table_name="review_sessions", schema=SCHEMA)
    op.drop_table("review_sessions", schema=SCHEMA)

    op.drop_index("ix_review_campaigns_location_id", table_name="campaigns", schema=SCHEMA)
    op.drop_table("campaigns", schema=SCHEMA)

    op.drop_index("ix_review_locations_business_id", table_name="locations", schema=SCHEMA)
    op.drop_table("locations", schema=SCHEMA)

    op.drop_index("uq_bcv_active_per_source", table_name="business_context_versions", schema=SCHEMA)
    op.drop_index("ix_review_bcv_business_id", table_name="business_context_versions", schema=SCHEMA)
    op.drop_table("business_context_versions", schema=SCHEMA)

    op.drop_index("ix_review_businesses_user_id", table_name="businesses", schema=SCHEMA)
    op.drop_table("businesses", schema=SCHEMA)

    for enum_name in (
        "outbox_status_enum",
        "review_route_enum",
        "session_state_enum",
        "campaign_type_enum",
        "context_source_enum",
    ):
        sa.Enum(name=enum_name, schema=SCHEMA).drop(op.get_bind(), checkfirst=True)
