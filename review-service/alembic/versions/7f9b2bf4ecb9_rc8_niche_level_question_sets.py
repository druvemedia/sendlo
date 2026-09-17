"""RC-8: allow a QuestionSet to be scoped to a niche instead of a service

Revision ID: 7f9b2bf4ecb9
Revises: c7f4a01e8b53
Create Date: 2026-09-18 00:00:00.000000

Adds the smallest schema change needed for the combined-questionnaire
product decision: a customer selecting N services must answer ONE
combined questionnaire, not the union of N per-service question sets.

`question_sets.service_id` becomes nullable and a new nullable
`niche_id` (FK `niches.id`) is added. A row is scoped to exactly one of
the two (`ck_review_qs_exactly_one_scope`), mirroring the existing
service-level global/business-override uniqueness pattern one level up
for niches. No existing row is touched — every current `question_sets`
row keeps its `service_id` and gets `niche_id = NULL`, so today's
per-service questionnaires keep resolving exactly as before
(`QuestionnaireService` falls back to them whenever a niche has no
combined set configured yet).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7f9b2bf4ecb9"
down_revision: Union[str, None] = "c7f4a01e8b53"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.alter_column(
        "question_sets",
        "service_id",
        existing_type=sa.UUID(),
        nullable=True,
        schema=SCHEMA,
    )
    op.add_column(
        "question_sets",
        sa.Column("niche_id", sa.UUID(), nullable=True),
        schema=SCHEMA,
    )
    op.create_foreign_key(
        "fk_review_qs_niche_id",
        "question_sets",
        "niches",
        ["niche_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_review_qs_exactly_one_scope",
        "question_sets",
        "(service_id IS NOT NULL AND niche_id IS NULL) OR "
        "(service_id IS NULL AND niche_id IS NOT NULL)",
        schema=SCHEMA,
    )
    op.create_index(
        "ix_review_qs_niche_id",
        "question_sets",
        ["niche_id"],
        schema=SCHEMA,
    )
    op.create_index(
        "uq_review_qs_global_per_niche",
        "question_sets",
        ["niche_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("business_id IS NULL AND niche_id IS NOT NULL"),
    )
    op.create_index(
        "uq_review_qs_business_per_niche",
        "question_sets",
        ["niche_id", "business_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("niche_id IS NOT NULL AND business_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM {SCHEMA}.question_sets WHERE niche_id IS NOT NULL
          ) THEN
            RAISE EXCEPTION 'Cannot apply: {SCHEMA}.question_sets has niche-scoped rows. Remove them first.';
          END IF;
        END $$;
        """
    )
    op.drop_index("uq_review_qs_business_per_niche", table_name="question_sets", schema=SCHEMA)
    op.drop_index("uq_review_qs_global_per_niche", table_name="question_sets", schema=SCHEMA)
    op.drop_index("ix_review_qs_niche_id", table_name="question_sets", schema=SCHEMA)
    op.drop_constraint("ck_review_qs_exactly_one_scope", "question_sets", schema=SCHEMA, type_="check")
    op.drop_constraint("fk_review_qs_niche_id", "question_sets", schema=SCHEMA, type_="foreignkey")
    op.drop_column("question_sets", "niche_id", schema=SCHEMA)
    op.alter_column(
        "question_sets",
        "service_id",
        existing_type=sa.UUID(),
        nullable=False,
        schema=SCHEMA,
    )
