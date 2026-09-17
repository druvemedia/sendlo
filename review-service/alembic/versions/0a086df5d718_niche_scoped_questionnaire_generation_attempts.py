"""RC-8: allow a questionnaire_generation_attempts row to be scoped to a
niche instead of a service

Revision ID: 0a086df5d718
Revises: 7f9b2bf4ecb9
Create Date: 2026-09-18 01:00:00.000000

The niche-level combined-questionnaire draft generation added by RC-8
(`QuestionnaireDraftService.generate_admin_niche_draft` /
`generate_owner_niche_draft`) still logs one attempt row per generation,
exactly like the legacy per-service path — but `service_id` was NOT NULL,
so a niche-scoped attempt had nowhere to record its subject. Mirrors the
`question_sets` niche_id/service_id scope split from
`7f9b2bf4ecb9` exactly. No existing row is touched — every current
`questionnaire_generation_attempts` row keeps its `service_id` and gets
`niche_id = NULL`.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0a086df5d718"
down_revision: Union[str, None] = "7f9b2bf4ecb9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"
TABLE = "questionnaire_generation_attempts"


def upgrade() -> None:
    op.alter_column(
        TABLE, "service_id", existing_type=sa.UUID(), nullable=True, schema=SCHEMA
    )
    op.add_column(TABLE, sa.Column("niche_id", sa.UUID(), nullable=True), schema=SCHEMA)
    op.create_foreign_key(
        "fk_review_qga_niche_id",
        TABLE,
        "niches",
        ["niche_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_review_qga_exactly_one_scope",
        TABLE,
        "(service_id IS NOT NULL AND niche_id IS NULL) OR "
        "(service_id IS NULL AND niche_id IS NOT NULL)",
        schema=SCHEMA,
    )
    op.create_index(f"ix_review_qga_niche_id", TABLE, ["niche_id"], schema=SCHEMA)


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM {SCHEMA}.{TABLE} WHERE niche_id IS NOT NULL
          ) THEN
            RAISE EXCEPTION 'Cannot apply: {SCHEMA}.{TABLE} has niche-scoped rows. Remove them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index("ix_review_qga_niche_id", table_name=TABLE, schema=SCHEMA)
    op.drop_constraint("ck_review_qga_exactly_one_scope", TABLE, schema=SCHEMA, type_="check")
    op.drop_constraint("fk_review_qga_niche_id", TABLE, schema=SCHEMA, type_="foreignkey")
    op.drop_column(TABLE, "niche_id", schema=SCHEMA)
    op.alter_column(
        TABLE, "service_id", existing_type=sa.UUID(), nullable=False, schema=SCHEMA
    )
