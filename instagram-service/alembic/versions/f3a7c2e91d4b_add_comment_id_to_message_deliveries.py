"""add comment_id to message_deliveries

Revision ID: f3a7c2e91d4b
Revises: 8a2f0c6d19bb
Create Date: 2026-07-30 00:00:00.000000

DM delivery was calling Instagram's generic Messaging Send API
(`recipient:{id:<user_id>}`), which only works after the recipient has
themselves first DM'd the account — never true for a fresh commenter, and
the actual cause of the 403s this migration's companion code change fixes.
The correct mechanism for a comment-triggered message is Instagram's
Private Reply API (`recipient:{comment_id:...}`), which needs the
triggering comment's id — not previously stored on this table.

No production data to preserve (dev environment). Existing rows predate
`comment_id` being tracked at all, so there is no correct value to
backfill them with — cleared rather than left nullable, consistent with
this project's established "no real users, no data to preserve" stance
(see the `facebook_page_id` drop migration for the same reasoning).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3a7c2e91d4b'
down_revision: Union[str, None] = '8a2f0c6d19bb'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("DELETE FROM instagram.message_deliveries")
    op.add_column(
        'message_deliveries',
        sa.Column('comment_id', sa.String(length=255), nullable=False),
        schema='instagram',
    )


def downgrade() -> None:
    op.drop_column('message_deliveries', 'comment_id', schema='instagram')
