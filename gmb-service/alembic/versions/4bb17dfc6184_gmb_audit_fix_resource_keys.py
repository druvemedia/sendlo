"""gmb_audit_fixes: resource keys + manual-resolution metadata (GMB-AUTOFIX M2.2, cross-account coordination)

ADDITIVE and FORWARD-ONLY. Nullable columns, CHECK constraints and two indexes on `gmb.gmb_audit_fixes`; no existing
column, index, constraint or row is changed and nothing is backfilled (legacy fixes keep NULL keys).

  * `resource_key` CHAR(64) + `resource_key_version` SMALLINT — the keyed pseudonym of the Google location a fix
    writes to (HMAC-SHA256, `app/services/fix/resource_key.py`). Never the raw Google identifier, never a secret.
    Both NULL or both set; exactly 64 lowercase hex characters (so CHAR padding can never yield a different value);
    version 1..9999 (`v1`..`v9999`).
  * `uq_gmb_audit_fixes_executing_resource` — at most one EXECUTING fix per stored resource key, across Sendlo
    accounts and location rows (a database backstop; NULL keys are not constrained).
    `ix_gmb_audit_fixes_resource` (resource_key, update_mask, status) — cross-account lookup by resource and field.
  * `manual_*` — a two-person manual resolution record: outcome (`applied` | `not_applied`), when it was recorded,
    the requesting and approving administrators (distinct; admin-service user ids, no cross-service FK), an evidence
    REFERENCE (an identifier such as a ticket id — the character set admits no free text or profile content), when
    the evidence was observed (not after the resolution) and a reason CODE. All NULL, or all set.

NOT ENFORCED HERE: write-once immutability of the manual-resolution record (a CHECK cannot see the previous value).
That needs an explicit design decision (trigger or append-only history table) before the resolution route (M2.5).

DOWNGRADE IS DESTRUCTIVE and is refused unless explicitly authorised. Dropping these columns permanently destroys
stored resource keys — they cannot be recomputed for fixes whose location's Google identifier has since been cleared
(retention) or whose account was deleted, so cross-account coordination for those fixes is lost — and destroys the
attribution and evidence of every manual resolution. The supported rollback is a CODE rollback with both fix flags
off, leaving this schema in place (earlier code ignores these columns). To run the downgrade anyway, set
SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=4bb17dfc6184 in the migration process's environment.

Revision ID: 4bb17dfc6184
Revises: f7c2a9d4e1b6
Create Date: 2026-11-26 00:00:00.000000

"""
import os
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '4bb17dfc6184'
down_revision: Union[str, None] = 'f7c2a9d4e1b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_F = 'gmb_audit_fixes'
_S = 'gmb'
_MANUAL = ('manual_resolution', 'manual_resolved_at', 'manual_requested_by', 'manual_approved_by',
           'manual_evidence_ref', 'manual_observed_at', 'manual_reason')

CHECKS = (
    ('ck_gmb_audit_fixes_resource_key_format', "resource_key IS NULL OR resource_key ~ '^[0-9a-f]{64}$'"),
    ('ck_gmb_audit_fixes_resource_key_version_range',
     'resource_key_version IS NULL OR resource_key_version BETWEEN 1 AND 9999'),
    ('ck_gmb_audit_fixes_resource_key_pair', '(resource_key IS NULL) = (resource_key_version IS NULL)'),
    ('ck_gmb_audit_fixes_manual_resolution_value',
     "manual_resolution IS NULL OR manual_resolution IN ('applied', 'not_applied')"),
    ('ck_gmb_audit_fixes_manual_evidence_ref_format',
     "manual_evidence_ref IS NULL OR manual_evidence_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$'"),
    ('ck_gmb_audit_fixes_manual_reason_format',
     "manual_reason IS NULL OR manual_reason ~ '^[a-z][a-z0-9_]{2,47}$'"),
    ('ck_gmb_audit_fixes_manual_all_or_none',
     '(manual_resolution IS NULL AND manual_resolved_at IS NULL AND manual_requested_by IS NULL '
     'AND manual_approved_by IS NULL AND manual_evidence_ref IS NULL AND manual_observed_at IS NULL '
     'AND manual_reason IS NULL) OR '
     '(manual_resolution IS NOT NULL AND manual_resolved_at IS NOT NULL AND manual_requested_by IS NOT NULL '
     'AND manual_approved_by IS NOT NULL AND manual_evidence_ref IS NOT NULL AND manual_observed_at IS NOT NULL '
     'AND manual_reason IS NOT NULL)'),
    ('ck_gmb_audit_fixes_manual_two_people',
     'manual_requested_by IS NULL OR manual_approved_by IS NULL OR manual_requested_by <> manual_approved_by'),
    ('ck_gmb_audit_fixes_manual_observed_before_resolved',
     'manual_observed_at IS NULL OR manual_resolved_at IS NULL OR manual_observed_at <= manual_resolved_at'),
)


def upgrade() -> None:
    op.add_column(_F, sa.Column('resource_key', sa.CHAR(length=64), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('resource_key_version', sa.SmallInteger(), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_resolution', sa.String(length=16), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_resolved_at', sa.DateTime(timezone=True), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_requested_by', postgresql.UUID(as_uuid=True), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_approved_by', postgresql.UUID(as_uuid=True), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_evidence_ref', sa.String(length=64), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_observed_at', sa.DateTime(timezone=True), nullable=True), schema=_S)
    op.add_column(_F, sa.Column('manual_reason', sa.String(length=48), nullable=True), schema=_S)
    for name, condition in CHECKS:
        op.create_check_constraint(name, _F, condition, schema=_S)
    op.create_index('uq_gmb_audit_fixes_executing_resource', _F, ['resource_key'], unique=True, schema=_S,
                    postgresql_where=sa.text("status = 'EXECUTING' AND resource_key IS NOT NULL"))
    op.create_index('ix_gmb_audit_fixes_resource', _F, ['resource_key', 'update_mask', 'status'], schema=_S)


def downgrade() -> None:
    # Destructive: see the module docstring. Never a routine rollback.
    if os.environ.get('SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE') != revision:
        raise RuntimeError(
            'Refusing to downgrade 4bb17dfc6184: it permanently destroys stored resource keys (cross-account '
            'coordination for fixes whose Google identifier is gone) and manual-resolution attribution and '
            'evidence. Roll back the CODE with both fix flags off instead. To destroy the data deliberately, set '
            'SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=4bb17dfc6184.')
    op.drop_index('ix_gmb_audit_fixes_resource', table_name=_F, schema=_S)
    op.drop_index('uq_gmb_audit_fixes_executing_resource', table_name=_F, schema=_S)
    for name, _ in reversed(CHECKS):
        op.drop_constraint(name, _F, type_='check', schema=_S)
    for column in reversed(('resource_key', 'resource_key_version') + _MANUAL):
        op.drop_column(_F, column, schema=_S)
