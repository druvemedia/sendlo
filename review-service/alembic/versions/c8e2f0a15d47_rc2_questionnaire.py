"""rc2 — questionnaire engine

Revision ID: c8e2f0a15d47
Revises: b7d1e93a2c40
Create Date: 2026-09-03 00:00:00.000000

Additive: the niche/service/question-set catalog, the per-business adopt
list (`business_services`), the per-session questionnaire record
(`session_selected_services`, `session_answers`), `businesses.niche_id`,
`review_sessions.questionnaire_completed_at`, and three new
`session_state_enum` values.

Downgrade drops all of the above. Note: Postgres cannot remove an enum
value, so the `session_state_enum` downgrade recreates the type from the
RC-1 value set — clean on a DB with no RC-2 sessions, and it fails loudly
(the USING cast errors) if any session already holds an RC-2 state, which
is the intended "downgrade is only safe before RC-2 data exists" behaviour.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c8e2f0a15d47"
down_revision: Union[str, None] = "b7d1e93a2c40"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    # Enum types are created with raw DDL and then *referenced by name*
    # (values omitted, `create_type=False`) in the columns below, so
    # nothing re-emits `CREATE TYPE`.
    op.execute(
        f"CREATE TYPE {SCHEMA}.question_kind_enum AS ENUM "
        "('SINGLE_SELECT', 'MULTI_SELECT', 'TEXT')"
    )
    op.execute(
        f"CREATE TYPE {SCHEMA}.question_set_version_status_enum AS ENUM "
        "('DRAFT', 'PUBLISHED', 'ARCHIVED')"
    )
    question_kind_enum = postgresql.ENUM(
        name="question_kind_enum", schema=SCHEMA, create_type=False
    )
    qsv_status_enum = postgresql.ENUM(
        name="question_set_version_status_enum", schema=SCHEMA, create_type=False
    )

    # Extend the RC-1 session-state enum (PG 12+ allows ADD VALUE inside a
    # transaction as long as the value isn't *used* in the same tx).
    for value in ("SERVICE_SELECTED", "ANSWERING", "QUESTIONNAIRE_COMPLETED"):
        op.execute(f"ALTER TYPE {SCHEMA}.session_state_enum ADD VALUE IF NOT EXISTS '{value}'")

    # --- niches ---
    op.create_table(
        "niches",
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_review_niches_slug"),
        schema=SCHEMA,
    )

    # --- services ---
    op.create_table(
        "services",
        sa.Column("niche_id", sa.UUID(), nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["niche_id"], [f"{SCHEMA}.niches.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("niche_id", "slug", name="uq_review_services_niche_slug"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_services_niche_id", "services", ["niche_id"], schema=SCHEMA)

    # --- question_sets ---
    op.create_table(
        "question_sets",
        sa.Column("service_id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["service_id"], [f"{SCHEMA}.services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("service_id", name="uq_review_question_sets_service_id"),
        schema=SCHEMA,
    )

    # --- question_set_versions ---
    op.create_table(
        "question_set_versions",
        sa.Column("question_set_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", qsv_status_enum, server_default="DRAFT", nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["question_set_id"], [f"{SCHEMA}.question_sets.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("question_set_id", "version", name="uq_review_qsv_set_version"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_qsv_question_set_id", "question_set_versions", ["question_set_id"], schema=SCHEMA)
    op.create_index(
        "uq_review_qsv_one_published_per_set",
        "question_set_versions",
        ["question_set_id"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("status = 'PUBLISHED'"),
    )

    # --- questions ---
    op.create_table(
        "questions",
        sa.Column("question_set_version_id", sa.UUID(), nullable=False),
        sa.Column("kind", question_kind_enum, nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_required", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("max_length", sa.Integer(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["question_set_version_id"], [f"{SCHEMA}.question_set_versions.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_questions_qsv_id", "questions", ["question_set_version_id"], schema=SCHEMA)

    # --- answer_options ---
    op.create_table(
        "answer_options",
        sa.Column("question_id", sa.UUID(), nullable=False),
        sa.Column("value", sa.String(length=120), nullable=False),
        sa.Column("label", sa.String(length=500), nullable=False),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["question_id"], [f"{SCHEMA}.questions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("question_id", "value", name="uq_review_answer_options_question_value"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_answer_options_question_id", "answer_options", ["question_id"], schema=SCHEMA)

    # --- business_services (adopt list) ---
    op.create_table(
        "business_services",
        sa.Column("business_id", sa.UUID(), nullable=False),
        sa.Column("service_id", sa.UUID(), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["business_id"], [f"{SCHEMA}.businesses.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], [f"{SCHEMA}.services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "business_id", "service_id", name="uq_review_business_services_business_service"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_review_business_services_business_id", "business_services", ["business_id"], schema=SCHEMA
    )

    # --- session_selected_services ---
    op.create_table(
        "session_selected_services",
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("service_id", sa.UUID(), nullable=False),
        sa.Column("question_set_version_id", sa.UUID(), nullable=True),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], [f"{SCHEMA}.review_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], [f"{SCHEMA}.services.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["question_set_version_id"], [f"{SCHEMA}.question_set_versions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("session_id", "service_id", name="uq_review_sss_session_service"),
        schema=SCHEMA,
    )
    op.create_index("ix_review_sss_session_id", "session_selected_services", ["session_id"], schema=SCHEMA)

    # --- session_answers ---
    op.create_table(
        "session_answers",
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("question_id", sa.UUID(), nullable=False),
        sa.Column("question_set_version_id", sa.UUID(), nullable=False),
        sa.Column("selected_option_ids", postgresql.ARRAY(sa.UUID()), nullable=True),
        sa.Column("text_value", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], [f"{SCHEMA}.review_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["question_id"], [f"{SCHEMA}.questions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["question_set_version_id"], [f"{SCHEMA}.question_set_versions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "session_id", "question_id", name="uq_review_session_answers_session_question"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_review_session_answers_session_id", "session_answers", ["session_id"], schema=SCHEMA
    )

    # --- businesses.niche_id ---
    op.add_column(
        "businesses", sa.Column("niche_id", sa.UUID(), nullable=True), schema=SCHEMA
    )
    op.create_foreign_key(
        "fk_review_businesses_niche_id",
        "businesses",
        "niches",
        ["niche_id"],
        ["id"],
        source_schema=SCHEMA,
        referent_schema=SCHEMA,
        ondelete="SET NULL",
    )

    # --- review_sessions.questionnaire_completed_at ---
    op.add_column(
        "review_sessions",
        sa.Column("questionnaire_completed_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_column("review_sessions", "questionnaire_completed_at", schema=SCHEMA)

    op.drop_constraint("fk_review_businesses_niche_id", "businesses", schema=SCHEMA, type_="foreignkey")
    op.drop_column("businesses", "niche_id", schema=SCHEMA)

    op.drop_index("ix_review_session_answers_session_id", table_name="session_answers", schema=SCHEMA)
    op.drop_table("session_answers", schema=SCHEMA)
    op.drop_index("ix_review_sss_session_id", table_name="session_selected_services", schema=SCHEMA)
    op.drop_table("session_selected_services", schema=SCHEMA)
    op.drop_index(
        "ix_review_business_services_business_id", table_name="business_services", schema=SCHEMA
    )
    op.drop_table("business_services", schema=SCHEMA)
    op.drop_index("ix_review_answer_options_question_id", table_name="answer_options", schema=SCHEMA)
    op.drop_table("answer_options", schema=SCHEMA)
    op.drop_index("ix_review_questions_qsv_id", table_name="questions", schema=SCHEMA)
    op.drop_table("questions", schema=SCHEMA)
    op.drop_index(
        "uq_review_qsv_one_published_per_set", table_name="question_set_versions", schema=SCHEMA
    )
    op.drop_index("ix_review_qsv_question_set_id", table_name="question_set_versions", schema=SCHEMA)
    op.drop_table("question_set_versions", schema=SCHEMA)
    op.drop_table("question_sets", schema=SCHEMA)
    op.drop_index("ix_review_services_niche_id", table_name="services", schema=SCHEMA)
    op.drop_table("services", schema=SCHEMA)
    op.drop_table("niches", schema=SCHEMA)

    op.execute(f"DROP TYPE IF EXISTS {SCHEMA}.question_kind_enum")
    op.execute(f"DROP TYPE IF EXISTS {SCHEMA}.question_set_version_status_enum")

    # Rebuild session_state_enum without the RC-2 values. Refuse loudly (with
    # an actionable message) if any session already holds an RC-2 state —
    # downgrading then would mean silently rewriting live customer sessions.
    op.execute(
        f"""
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM {SCHEMA}.review_sessions
            WHERE state::text IN ('SERVICE_SELECTED', 'ANSWERING', 'QUESTIONNAIRE_COMPLETED')
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade rc2: {SCHEMA}.review_sessions rows hold RC-2 states. Archive/resolve them before downgrading.';
          END IF;
        END $$;
        """
    )
    op.execute(f"ALTER TABLE {SCHEMA}.review_sessions ALTER COLUMN state DROP DEFAULT")
    op.execute(f"ALTER TYPE {SCHEMA}.session_state_enum RENAME TO session_state_enum_old")
    op.execute(
        f"CREATE TYPE {SCHEMA}.session_state_enum AS ENUM "
        "('STARTED', 'RATED', 'COMPLETED', 'ABANDONED')"
    )
    op.execute(
        f"ALTER TABLE {SCHEMA}.review_sessions ALTER COLUMN state TYPE {SCHEMA}.session_state_enum "
        f"USING state::text::{SCHEMA}.session_state_enum"
    )
    op.execute(
        f"ALTER TABLE {SCHEMA}.review_sessions ALTER COLUMN state SET DEFAULT 'STARTED'"
    )
    op.execute(f"DROP TYPE {SCHEMA}.session_state_enum_old")
