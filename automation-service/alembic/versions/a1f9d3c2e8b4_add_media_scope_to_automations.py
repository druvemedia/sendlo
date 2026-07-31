"""add media_scope to automations

Revision ID: a1f9d3c2e8b4
Revises: 4f8a2c19e6b7
Create Date: 2026-07-31 00:00:00.000000

Media-scoped automations: a creator can now attach an automation to one
specific piece of synced media (instagram-service's CreatorMedia,
identified here by its Meta-assigned `platform_media_id`, not our internal
CreatorMedia row UUID — see the model docstring) instead of every comment
on the account. Only ALL_MEDIA (today's only behavior, unchanged) and
SPECIFIC_MEDIA are implemented; LATEST_MEDIA/FUTURE_MEDIA/TAGGED_MEDIA are
reserved names, not yet added as enum values.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1f9d3c2e8b4'
down_revision: Union[str, None] = '4f8a2c19e6b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("CREATE TYPE automation.media_scope_enum AS ENUM ('ALL_MEDIA', 'SPECIFIC_MEDIA')")

    op.add_column(
        'automations', sa.Column('instagram_media_id', sa.String(length=255), nullable=True), schema='automation'
    )
    op.add_column(
        'automations',
        sa.Column(
            'media_scope',
            sa.Enum('ALL_MEDIA', 'SPECIFIC_MEDIA', name='media_scope_enum', schema='automation'),
            server_default='ALL_MEDIA',
            nullable=False,
        ),
        schema='automation',
    )

    # Replaces the single account+keyword unique index with two, split by
    # media_scope — Postgres unique indexes treat NULL as distinct per-row,
    # so a single index including instagram_media_id would not have
    # prevented two ALL_MEDIA rows (both NULL) from sharing a keyword.
    op.drop_index('ux_automations_account_keyword_active', table_name='automations', schema='automation')
    op.create_index(
        'ux_automations_account_keyword_active_all_media',
        'automations',
        ['instagram_account_id', 'normalized_keyword'],
        unique=True,
        schema='automation',
        postgresql_where=sa.text("deleted_at IS NULL AND media_scope = 'ALL_MEDIA'"),
    )
    op.create_index(
        'ux_automations_account_media_keyword_active',
        'automations',
        ['instagram_account_id', 'instagram_media_id', 'normalized_keyword'],
        unique=True,
        schema='automation',
        postgresql_where=sa.text("deleted_at IS NULL AND media_scope = 'SPECIFIC_MEDIA'"),
    )


def downgrade() -> None:
    op.drop_index('ux_automations_account_media_keyword_active', table_name='automations', schema='automation')
    op.drop_index('ux_automations_account_keyword_active_all_media', table_name='automations', schema='automation')
    op.create_index(
        'ux_automations_account_keyword_active',
        'automations',
        ['instagram_account_id', 'normalized_keyword'],
        unique=True,
        schema='automation',
        postgresql_where=sa.text('deleted_at IS NULL'),
    )

    op.drop_column('automations', 'media_scope', schema='automation')
    op.drop_column('automations', 'instagram_media_id', schema='automation')

    op.execute("DROP TYPE IF EXISTS automation.media_scope_enum")
