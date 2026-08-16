"""feature catalog

Revision ID: a1c4f8e2b6d3
Revises: e5b9c3a17d84
Create Date: 2026-08-16 00:00:00.000000

Admin Control Plane project: creates `payment.features`, the DB-backed
feature catalog that replaces `sendlo_shared.feature_registry.FEATURE_PATHS`
(a hardcoded Python frozenset) as the validation source for `Plan.features`/
`subscription_entitlement_overrides.features_override` leaf paths.
`AdminPlanService`/`EntitlementOverrideService` are updated in the same
project to validate against this table instead of the frozenset; the
frozenset module itself is left in place, unused by payment-service after
this change, since other services may still reference it informationally.

Purely additive, then a one-time data seed: no existing `Plan`/override row
is touched, and this migration seeds exactly the 16 leaf paths the frozenset
already recognized, each `status=ACTIVE`. `default_value` is new metadata
that did not exist before this table — it does not change any currently
computed effective feature value, since every plan currently seeded
(`app/scripts/seed_plans.py`) sets each of these keys explicitly; the
default only matters for a *future* plan that's silent on a key. Boolean
flags default to `false` (the conservative "off unless a plan opts in"
choice) except `branding.watermark.enabled`, seeded `true` — the watermark
is a downgrade-prevention mechanism, so the safe default in the absence of
an explicit plan setting is "watermarked," not "clean."
"""

import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a1c4f8e2b6d3"
down_revision: Union[str, None] = "e5b9c3a17d84"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (key, name, description, type, default_value, is_configurable)
_SEED_FEATURES: list[tuple[str, str, str, str, object, bool]] = [
    ("workflow.builder", "Workflow Builder", "Access to the visual workflow builder.", "BOOLEAN", False, False),
    ("workflow.wait_step", "Wait Step", "Ability to add a delay/wait step to a workflow.", "BOOLEAN", False, False),
    (
        "workflow.media_specific_automation",
        "Media-Specific Automation",
        "Trigger automations scoped to a specific post/reel.",
        "BOOLEAN",
        False,
        False,
    ),
    (
        "workflow.follow_gate",
        "Follow Gate",
        "Require the recipient to follow the account before receiving a workflow's content.",
        "BOOLEAN",
        False,
        True,
    ),
    ("instagram.enabled", "Instagram Automation", "Base access to Instagram comment/DM automation.", "BOOLEAN", False, False),
    (
        "instagram.interactive_buttons",
        "Interactive Buttons",
        "Send DMs with interactive quick-reply/button templates.",
        "BOOLEAN",
        False,
        False,
    ),
    ("instagram.public_reply", "Public Reply", "Automatically reply to a comment publicly.", "BOOLEAN", False, False),
    ("instagram.hide_comment", "Hide Comment", "Automatically hide the triggering comment.", "BOOLEAN", False, False),
    (
        "branding.watermark.enabled",
        "Sendlo Watermark",
        "Whether outgoing messages carry the Sendlo watermark.",
        "BOOLEAN",
        True,
        False,
    ),
    ("branding.watermark.type", "Watermark Type", "Watermark rendering type (text/image).", "CONFIG", "", False),
    ("branding.watermark.text", "Watermark Text", "Watermark text content, if type=text.", "CONFIG", "", False),
    ("branding.watermark.image", "Watermark Image", "Watermark image URL, if type=image.", "CONFIG", "", False),
    ("branding.watermark.position", "Watermark Position", "Watermark placement.", "CONFIG", "", False),
    ("branding.watermark.opacity", "Watermark Opacity", "Watermark opacity (0-1).", "NUMERIC", 0, False),
    ("branding.watermark.size", "Watermark Size", "Watermark size.", "CONFIG", "", False),
    ("support.priority", "Priority Support", "Access to priority support channel.", "BOOLEAN", False, False),
]


def upgrade() -> None:
    op.create_table(
        "features",
        sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("key", sa.String(length=150), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("type", sa.Enum("BOOLEAN", "NUMERIC", "CONFIG", name="feature_type_enum", schema="payment"), nullable=False),
        sa.Column(
            "default_value",
            sa.dialects.postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'false'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum("ACTIVE", "DEPRECATED", name="feature_status_enum", schema="payment"),
            server_default="ACTIVE",
            nullable=False,
        ),
        sa.Column("is_configurable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.UniqueConstraint("key", name="uq_features_key"),
        schema="payment",
    )

    import uuid

    connection = op.get_bind()
    for key, name, description, type_, default_value, is_configurable in _SEED_FEATURES:
        connection.execute(
            sa.text(
                """
                INSERT INTO payment.features (id, key, name, description, type, default_value, status, is_configurable)
                VALUES (:id, :key, :name, :description,
                        CAST(:type AS payment.feature_type_enum), CAST(:default_value AS jsonb),
                        CAST(:status AS payment.feature_status_enum), :is_configurable)
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "key": key,
                "name": name,
                "description": description,
                "type": type_,
                "default_value": json.dumps(default_value),
                "status": "ACTIVE",
                "is_configurable": is_configurable,
            },
        )


def downgrade() -> None:
    op.drop_table("features", schema="payment")
    # DROP TABLE does not drop native enum types — drop each explicitly so a
    # re-run of upgrade() after downgrade doesn't fail with "type already exists".
    for enum_name in ("feature_status_enum", "feature_type_enum"):
        sa.Enum(name=enum_name, schema="payment").drop(op.get_bind(), checkfirst=True)
