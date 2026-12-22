"""unified notifications phase 0: device-token ownership, SET NULL foreign keys, retention indexes

Upgrade:
- device_tokens: four nullable columns (token_hash, apns_environment, app_version, last_seen_at).
  token_hash is backfilled from each row's own credential, using the same rule as the
  application (sha256 hex of the APNs token lower-cased / FCM token / Web Push endpoint).
  Where two VALID rows hold the same physical token, every one but the most recently updated is
  set is_valid = false (never deleted), and then the partial unique index
  ux_device_tokens_valid_token_hash (platform, token_hash) WHERE is_valid is created.
- fk_notification_deliveries_device_token_id and fk_in_app_notifications_delivery_id are
  recreated with ON DELETE SET NULL.
- ix_notification_deliveries_created_at and ix_in_app_notifications_created_at for the
  retention sweep.

Downgrade: drops the indexes and columns and restores the two foreign keys without ON DELETE.
Rows invalidated by the duplicate-token step stay invalid (a client re-registers them).
The tables are small (production: 0 device tokens, 4 deliveries, 2 in-app rows on 2026-12-22),
so plain CREATE INDEX is used.

Revision ID: b5e2c8f1a9d3
Revises: f4d9a2b6e5c1
Create Date: 2026-12-22 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b5e2c8f1a9d3'
down_revision: Union[str, None] = 'f4d9a2b6e5c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "notification"


def upgrade() -> None:
    op.add_column('device_tokens', sa.Column('token_hash', sa.String(length=64), nullable=True), schema=SCHEMA)
    op.add_column('device_tokens', sa.Column('apns_environment', sa.String(length=16), nullable=True), schema=SCHEMA)
    op.add_column('device_tokens', sa.Column('app_version', sa.String(length=32), nullable=True), schema=SCHEMA)
    op.add_column(
        'device_tokens', sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True), schema=SCHEMA
    )

    op.execute(
        f"""
        UPDATE {SCHEMA}.device_tokens
        SET token_hash = encode(sha256(convert_to(src.token, 'UTF8')), 'hex')
        FROM (
            SELECT id,
                   CASE platform::text
                       WHEN 'IOS' THEN lower(credential->>'device_token')
                       WHEN 'ANDROID' THEN credential->>'registration_token'
                       WHEN 'WEB' THEN credential->>'endpoint'
                   END AS token
            FROM {SCHEMA}.device_tokens
        ) AS src
        WHERE src.id = {SCHEMA}.device_tokens.id AND src.token IS NOT NULL AND src.token <> ''
        """
    )
    op.execute(
        f"""
        UPDATE {SCHEMA}.device_tokens AS d
        SET is_valid = false
        WHERE d.is_valid AND d.token_hash IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM {SCHEMA}.device_tokens AS o
              WHERE o.platform = d.platform AND o.token_hash = d.token_hash AND o.is_valid
                AND (o.updated_at > d.updated_at OR (o.updated_at = d.updated_at AND o.id > d.id))
          )
        """
    )
    op.create_index(
        'ux_device_tokens_valid_token_hash', 'device_tokens', ['platform', 'token_hash'], unique=True,
        schema=SCHEMA, postgresql_where=sa.text('is_valid AND token_hash IS NOT NULL'),
    )

    op.drop_constraint(
        'fk_notification_deliveries_device_token_id', 'notification_deliveries', schema=SCHEMA, type_='foreignkey'
    )
    op.create_foreign_key(
        'fk_notification_deliveries_device_token_id', 'notification_deliveries', 'device_tokens',
        ['device_token_id'], ['id'], source_schema=SCHEMA, referent_schema=SCHEMA, ondelete='SET NULL',
    )
    op.drop_constraint(
        'fk_in_app_notifications_delivery_id', 'in_app_notifications', schema=SCHEMA, type_='foreignkey'
    )
    op.create_foreign_key(
        'fk_in_app_notifications_delivery_id', 'in_app_notifications', 'notification_deliveries',
        ['delivery_id'], ['id'], source_schema=SCHEMA, referent_schema=SCHEMA, ondelete='SET NULL',
    )

    op.create_index(
        'ix_notification_deliveries_created_at', 'notification_deliveries', ['created_at'], schema=SCHEMA
    )
    op.create_index('ix_in_app_notifications_created_at', 'in_app_notifications', ['created_at'], schema=SCHEMA)


def downgrade() -> None:
    op.drop_index('ix_in_app_notifications_created_at', table_name='in_app_notifications', schema=SCHEMA)
    op.drop_index('ix_notification_deliveries_created_at', table_name='notification_deliveries', schema=SCHEMA)

    op.drop_constraint(
        'fk_in_app_notifications_delivery_id', 'in_app_notifications', schema=SCHEMA, type_='foreignkey'
    )
    op.create_foreign_key(
        'fk_in_app_notifications_delivery_id', 'in_app_notifications', 'notification_deliveries',
        ['delivery_id'], ['id'], source_schema=SCHEMA, referent_schema=SCHEMA,
    )
    op.drop_constraint(
        'fk_notification_deliveries_device_token_id', 'notification_deliveries', schema=SCHEMA, type_='foreignkey'
    )
    op.create_foreign_key(
        'fk_notification_deliveries_device_token_id', 'notification_deliveries', 'device_tokens',
        ['device_token_id'], ['id'], source_schema=SCHEMA, referent_schema=SCHEMA,
    )

    op.drop_index('ux_device_tokens_valid_token_hash', table_name='device_tokens', schema=SCHEMA)
    op.drop_column('device_tokens', 'last_seen_at', schema=SCHEMA)
    op.drop_column('device_tokens', 'app_version', schema=SCHEMA)
    op.drop_column('device_tokens', 'apns_environment', schema=SCHEMA)
    op.drop_column('device_tokens', 'token_hash', schema=SCHEMA)
