"""ai-1 — global provider config + questionnaire generation attempts

Revision ID: e1c4a9d7f2b3
Revises: d9a4c7e10b62
Create Date: 2026-09-07 00:00:00.000000

Additive. Two new tables, no change to any RC-1..RC-9 object:

  - `ai_provider_configs` — the global, admin-managed provider fallback
    chain (provider / model / enabled / priority). One row per provider;
    `priority` is unique and is the only ordering mechanism (no
    `is_default`). API keys are NEVER stored here.
  - `questionnaire_generation_attempts` — append-only history of real
    questionnaire draft generations, success or failure. `question_set_versions`
    stays immutable/versioned and unchanged; failed attempts land here and
    nowhere else. No secrets, no raw payloads, no full prompts.

No new enum type (both use plain string columns, matching
`generated_reviews.error_kind`'s established convention). `error_kind`
columns are `String(32)` — every `AIErrorKind` value fits.

Downgrade drops both tables. It **refuses (actionable RAISE)** if
`questionnaire_generation_attempts` has rows, since that would discard
generation-failure diagnostics. `base -> head -> base -> head` is clean on
a DB with no AI-1 rows (true on a fresh CI database; CI never runs
`downgrade`).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1c4a9d7f2b3"
down_revision: Union[str, None] = "d9a4c7e10b62"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.create_table(
        "ai_provider_configs",
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", name="uq_review_ai_provider_configs_provider"),
        sa.UniqueConstraint("priority", name="uq_review_ai_provider_configs_priority"),
        schema=SCHEMA,
    )

    op.create_table(
        "questionnaire_generation_attempts",
        sa.Column("business_id", sa.UUID(), nullable=True),
        sa.Column("service_id", sa.UUID(), nullable=False),
        sa.Column("question_set_version_id", sa.UUID(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("error_kind", sa.String(length=32), nullable=True),
        sa.Column("provider_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=True),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("actor_user_id", sa.UUID(), nullable=True),
        sa.Column("actor_admin_id", sa.String(length=64), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["business_id"], [f"{SCHEMA}.businesses.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], [f"{SCHEMA}.services.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["question_set_version_id"], [f"{SCHEMA}.question_set_versions.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_qga_service_id", "questionnaire_generation_attempts", ["service_id"], schema=SCHEMA)
    op.create_index("ix_review_qga_business_id", "questionnaire_generation_attempts", ["business_id"], schema=SCHEMA)
    op.create_index(
        "ix_review_qga_status_created",
        "questionnaire_generation_attempts",
        ["status", "created_at"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {SCHEMA}.questionnaire_generation_attempts) THEN
            RAISE EXCEPTION 'Cannot downgrade ai-1: {SCHEMA}.questionnaire_generation_attempts has rows (generation-failure diagnostics). Archive them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index("ix_review_qga_status_created", table_name="questionnaire_generation_attempts", schema=SCHEMA)
    op.drop_index("ix_review_qga_business_id", table_name="questionnaire_generation_attempts", schema=SCHEMA)
    op.drop_index("ix_review_qga_service_id", table_name="questionnaire_generation_attempts", schema=SCHEMA)
    op.drop_table("questionnaire_generation_attempts", schema=SCHEMA)
    op.drop_table("ai_provider_configs", schema=SCHEMA)
