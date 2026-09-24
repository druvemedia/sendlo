"""gmb-10d.3 — global IMAGE provider config table

Revision ID: b5d8f2a91c47
Revises: 0a086df5d718
Create Date: 2026-09-25 00:00:00.000000

Purely additive: one new table, `ai_image_provider_configs` — the
admin-managed image-generation provider chain (provider / model / enabled /
priority), mirroring `ai_provider_configs` (UNIQUE provider, UNIQUE priority)
but independent of it. Nothing existing is altered; the text table, its rows
and every text reader are untouched; no data is copied from text rows (a text
model is not an image model). The table starts EMPTY, which means image
generation has no configured provider until a Super Admin saves one — nothing
is enabled by this migration. API keys are never stored here.

Downgrade drops only the new table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b5d8f2a91c47"
down_revision: Union[str, None] = "0a086df5d718"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.create_table(
        "ai_image_provider_configs",
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", name="uq_review_ai_image_provider_configs_provider"),
        sa.UniqueConstraint("priority", name="uq_review_ai_image_provider_configs_priority"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("ai_image_provider_configs", schema=SCHEMA)
