"""rc2-ai — per-business questionnaire overrides + AI generation metadata

Revision ID: d3f9a1c05e82
Revises: c8e2f0a15d47
Create Date: 2026-09-03 00:00:00.000000

Additive:
  - `question_sets.business_id` (nullable FK) so a business can have its own
    AI-generated questionnaire for a service, resolved ahead of the global
    template. The old single `UNIQUE(service_id)` becomes two partial
    unique indexes (one global row per service; one override per
    (service, business)).
  - `question_set_versions` gains authoring provenance columns
    (`generated_by` MANUAL|AI + provider/model/hash/snapshot/tokens/actor
    ids/source version/timestamp).

Downgrade restores the single unique constraint and drops the columns —
it refuses (actionable RAISE) if any per-business question set already
exists, since collapsing them would be lossy.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d3f9a1c05e82"
down_revision: Union[str, None] = "c8e2f0a15d47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.execute(
        f"CREATE TYPE {SCHEMA}.question_set_generated_by_enum AS ENUM ('MANUAL', 'AI')"
    )
    generated_by_enum = postgresql.ENUM(
        name="question_set_generated_by_enum", schema=SCHEMA, create_type=False
    )

    # --- question_sets.business_id + index rework ---
    op.add_column("question_sets", sa.Column("business_id", sa.UUID(), nullable=True), schema=SCHEMA)
    op.create_foreign_key(
        "fk_review_question_sets_business_id",
        "question_sets",
        "businesses",
        ["business_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="CASCADE",
    )
    op.drop_constraint(
        "uq_review_question_sets_service_id", "question_sets", schema=SCHEMA, type_="unique"
    )
    op.create_index(
        "uq_review_qs_global_per_service",
        "question_sets",
        ["service_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("business_id IS NULL"),
    )
    op.create_index(
        "uq_review_qs_business_per_service",
        "question_sets",
        ["service_id", "business_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("business_id IS NOT NULL"),
    )
    op.create_index("ix_review_qs_business_id", "question_sets", ["business_id"], schema=SCHEMA)

    # --- question_set_versions authoring provenance ---
    op.add_column(
        "question_set_versions",
        sa.Column("generated_by", generated_by_enum, server_default="MANUAL", nullable=False),
        schema=SCHEMA,
    )
    for name, col in (
        ("generation_provider", sa.String(length=64)),
        ("generation_model", sa.String(length=128)),
        ("generation_input_hash", sa.String(length=64)),
        ("generated_by_admin_id", sa.String(length=64)),
    ):
        op.add_column("question_set_versions", sa.Column(name, col, nullable=True), schema=SCHEMA)
    op.add_column(
        "question_set_versions",
        sa.Column("generation_input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "question_set_versions",
        sa.Column("generation_prompt_tokens", sa.Integer(), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "question_set_versions",
        sa.Column("generation_completion_tokens", sa.Integer(), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "question_set_versions",
        sa.Column("generated_by_user_id", sa.UUID(), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "question_set_versions",
        sa.Column("source_version_id", sa.UUID(), nullable=True),
        schema=SCHEMA,
    )
    op.add_column(
        "question_set_versions",
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM {SCHEMA}.question_sets WHERE business_id IS NOT NULL) THEN
            RAISE EXCEPTION 'Cannot downgrade rc2-ai: {SCHEMA}.question_sets has per-business overrides. Remove them before downgrading.';
          END IF;
        END $$;
        """
    )

    for name in (
        "generated_at",
        "source_version_id",
        "generated_by_user_id",
        "generation_completion_tokens",
        "generation_prompt_tokens",
        "generation_input_snapshot",
        "generated_by_admin_id",
        "generation_input_hash",
        "generation_model",
        "generation_provider",
        "generated_by",
    ):
        op.drop_column("question_set_versions", name, schema=SCHEMA)
    op.execute(f"DROP TYPE IF EXISTS {SCHEMA}.question_set_generated_by_enum")

    op.drop_index("ix_review_qs_business_id", table_name="question_sets", schema=SCHEMA)
    op.drop_index("uq_review_qs_business_per_service", table_name="question_sets", schema=SCHEMA)
    op.drop_index("uq_review_qs_global_per_service", table_name="question_sets", schema=SCHEMA)
    op.create_unique_constraint(
        "uq_review_question_sets_service_id", "question_sets", ["service_id"], schema=SCHEMA
    )
    op.drop_constraint(
        "fk_review_question_sets_business_id", "question_sets", schema=SCHEMA, type_="foreignkey"
    )
    op.drop_column("question_sets", "business_id", schema=SCHEMA)
