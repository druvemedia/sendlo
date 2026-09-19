"""gmb_oauth_states_state_unique_index

Revision ID: 2073b0afcbeb
Revises: a1f3c9d7e082
Create Date: 2026-09-20 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

revision: str = '2073b0afcbeb'
down_revision: Union[str, None] = 'a1f3c9d7e082'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The init migration created a redundant pair for `state`: a named
    # UNIQUE constraint (oauth_states_state_key) plus a separate non-unique
    # index (ix_gmb_oauth_states_state). The model's
    # `unique=True, index=True` on the same column actually represents a
    # single unique index, so collapse the two DB objects into that one.
    op.drop_index(
        "ix_gmb_oauth_states_state",
        table_name="oauth_states",
        schema="gmb",
    )

    op.drop_constraint(
        "oauth_states_state_key",
        "oauth_states",
        schema="gmb",
        type_="unique",
    )

    op.create_index(
        "ix_gmb_oauth_states_state",
        "oauth_states",
        ["state"],
        unique=True,
        schema="gmb",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_gmb_oauth_states_state",
        table_name="oauth_states",
        schema="gmb",
    )

    op.create_unique_constraint(
        "oauth_states_state_key",
        "oauth_states",
        ["state"],
        schema="gmb",
    )

    op.create_index(
        "ix_gmb_oauth_states_state",
        "oauth_states",
        ["state"],
        unique=False,
        schema="gmb",
    )
