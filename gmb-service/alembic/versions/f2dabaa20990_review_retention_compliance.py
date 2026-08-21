"""review_retention_compliance

Google Business Profile API content-retention compliance review: the
policy defines "Content" as any data provided through the API, with no
exemption for identifiers/ratings/timestamps/status fields. Reviews past
their retention window are now deleted wholesale (see
`GmbReviewRepository.delete_expired_reviews`) rather than partially
field-nulled, so the `content_purged_at` bookkeeping column this migration
drops no longer has a purpose — a deleted row has no "purged at" state to
record.

Revision ID: f2dabaa20990
Revises: b92c19f32044
Create Date: 2026-08-21 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f2dabaa20990'
down_revision: Union[str, None] = 'b92c19f32044'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column('gmb_reviews', 'content_purged_at', schema='gmb')


def downgrade() -> None:
    op.add_column('gmb_reviews', sa.Column('content_purged_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')
