"""optional customer_words on review_collections

Revision ID: f6a2b8d43c91
Revises: a4f8c2d961e7
Create Date: 2026-09-13 00:00:00.000000

The customer's free-text "own words" (Step 3 of the public flow) is being
made optional at the product level: the structured questionnaire answers
already ground the AI review, so a customer may finish the GOOGLE route
with no free text. This drops the `NOT NULL` constraint on
`review_collections.customer_words` so "no text supplied" can be stored as
genuinely absent (`NULL`), not an empty string — `CompletionService` no
longer writes `""` for this column.

Additive/relaxing only. No data is rewritten on upgrade. `downgrade()`
backfills any `NULL` rows to `""` before restoring `NOT NULL`, since a
real downgrade must leave the column in a state Postgres will accept.
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f6a2b8d43c91"
down_revision: Union[str, None] = "a4f8c2d961e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "review"


def upgrade() -> None:
    op.alter_column(
        "review_collections", "customer_words", nullable=True, schema=SCHEMA
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE {SCHEMA}.review_collections SET customer_words = '' WHERE customer_words IS NULL"
    )
    op.alter_column(
        "review_collections", "customer_words", nullable=False, schema=SCHEMA
    )
