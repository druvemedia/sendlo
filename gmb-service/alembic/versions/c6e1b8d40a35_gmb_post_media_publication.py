"""gmb_post_media_publication

GMB-10E: two purely additive, nullable columns on
`gmb_post_generation_attempts` (see `GmbPostGenerationAttempt`'s module
docstring for their semantics):

  * `google_media_status` — what happened to the generated thumbnail at the
    Google Local Post publish (attached / unconfirmed / text-only + why).
  * `google_create_started_at` — the crash-window marker set right before a
    Google create call and cleared when its outcome is recorded; a leftover
    value means "outcome unknown", never a blind second create.

Nothing existing is altered or dropped; existing rows get NULL for both and
remain fully readable. The image columns from 10D already describe the source
thumbnail, so no image column is duplicated.

Revision ID: c6e1b8d40a35
Revises: a9c3e5d7b214
Create Date: 2026-09-25 00:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c6e1b8d40a35'
down_revision: Union[str, None] = 'a9c3e5d7b214'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_post_generation_attempts'


def upgrade() -> None:
    op.add_column(_T, sa.Column('google_media_status', sa.String(length=32), nullable=True), schema='gmb')
    op.add_column(_T, sa.Column('google_create_started_at', sa.DateTime(timezone=True), nullable=True), schema='gmb')


def downgrade() -> None:
    op.drop_column(_T, 'google_create_started_at', schema='gmb')
    op.drop_column(_T, 'google_media_status', schema='gmb')
