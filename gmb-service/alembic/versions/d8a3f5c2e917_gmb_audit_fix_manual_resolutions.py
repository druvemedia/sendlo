"""gmb_audit_fix_resolutions: append-only two-person manual-resolution history + write-once protection
(GMB-AUTOFIX M2.5)

ADDITIVE and FORWARD-ONLY. One new table, its CHECKs and indexes, and PL/pgSQL triggers. No existing column, index,
constraint or row is changed; the M2.2 `manual_*` columns on `gmb_audit_fixes` keep their meaning and constraints.

THE MODEL. A manual resolution of a W5 fix (a write that may be on Google and can no longer be reconciled) takes two
distinct administrators, each authenticated by admin-service, in two separate requests:

  * `gmb_audit_fix_resolutions` — the APPEND-ONLY history. A `requested` row carries the outcome (`applied` |
    `not_applied`), the evidence method, the evidence REFERENCE, when the evidence was observed and a reason code,
    and the requesting administrator. An `approved` row (a different administrator, the same outcome) or a
    `rejected` row (any administrator, a reason code) closes that request; each request is closed at most once and a
    fix is approved at most once.
  * `gmb_audit_fixes.manual_*` (M2.2) — the fix's own, final summary of its ONE approved resolution: written in the
    same transaction as the `approved` row and equal to it field by field (outcome, requester, approver, evidence
    reference, observation time, reason, approval time). The evidence METHOD lives only in the history.

WHAT THE DATABASE ENFORCES — on ordinary SQL statements (INSERT / UPDATE / DELETE / TRUNCATE) issued under the
intended application permissions, whatever code issues them (the API, a script, a console):
  1. history rows can never be UPDATEd, DELETEd or TRUNCATEd (`gmb_fix_resolutions_append_only`);
  2. an `approved` row needs an open request of the same fix whose requester id DIFFERS from the approver id, with
     the same outcome; a new request needs no open request and no approval for the fix, whose summary must still be
     empty (`gmb_fix_resolutions_guard`, which locks the fix row so concurrent inserts are serialised under READ
     COMMITTED — the isolation level the application uses);
  3. once set, the fix's `manual_*` summary can never change; it can only be set (by UPDATE) to exactly the values of
     an `approved` history row (`gmb_fix_manual_resolution_guard`), and a fix can never be INSERTed with a summary
     already in it (`gmb_fix_no_presolved_insert`) — there is no session setting or other switch that relaxes this;
  4. an `approved` row whose fix summary is not equal to it when the transaction COMMITS fails the whole transaction
     (deferred constraint trigger `gmb_fix_resolution_committed`) — the history and the summary are written together
     or not at all;
  5. a PROTECTED fix — an unresolved W5 fix (`gmb_fix_is_unresolved_w5`, the SQL twin of the executor's
     `_unreadable_unresolved`; a test pins their equality), a resolved fix, or one with any history — can't be
     deleted, directly or by a cascade from its location (`gmb_fix_manual_resolution_guard`; history also through
     `ON DELETE RESTRICT`); the columns that classify and coordinate it can't be changed
     (`gmb_fix_coordination_guard`), and its events can't be changed or deleted (`gmb_fix_events_guard`; the event
     log can't be TRUNCATEd at all) — so it can't be "declassified" first and deleted afterwards either.

WHAT IT DOES NOT ENFORCE:
  * Identities. The database checks that the requester id and the approver id are two DIFFERENT values; it can't
    check that they belong to two real administrators. gmb-service takes them from the `X-Admin-User-ID` header of a
    request carrying `ADMIN_SERVICE_CREDENTIAL`. Today that credential is the same in every service (shared
    settings), so any service, or anyone holding any service's environment, can present any administrator id. The
    route has no public nginx location and the gmb container has no host port, but that does not make the forwarded
    identity trustworthy against another credential holder. Stronger options — a credential held ONLY by
    admin-service, or an administrator identity assertion signed by admin-service and verified here — are NOT
    implemented; one of them is a deployment prerequisite for relying on the two-person rule.
  * A superuser or a sufficiently privileged table owner. Such a role can disable or drop the triggers, set
    `session_replication_role = replica`, or drop the table. TODAY THE APPLICATION ROLE IS THAT ROLE: production runs
    the stock Postgres image with `POSTGRES_USER=sendlo`, which makes `sendlo` a superuser and the owner of every
    table, and every service connects as it. So the triggers above stop mistakes and ordinary SQL, not a holder of
    that credential. Stronger enforcement needs a separate NON-superuser application role (no table ownership, no
    TRIGGER / DDL privilege), with migrations run by a separately controlled owner/migration role. That separation
    is NOT implemented; it is a deployment prerequisite.

DOWNGRADE IS DESTRUCTIVE (it drops every manual-resolution history row and the protection) and is refused unless
SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=d8a3f5c2e917 is set. Roll back the CODE instead, with both fix flags off.

Revision ID: d8a3f5c2e917
Revises: 4bb17dfc6184
Create Date: 2026-12-02 00:00:00.000000

"""
import os
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'd8a3f5c2e917'
down_revision: Union[str, None] = '4bb17dfc6184'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_T = 'gmb_audit_fix_resolutions'
_S = 'gmb'

# Identical to `app.models.gmb_audit_fix_resolution.RESOLUTION_CHECKS` (a test asserts they match).
CHECKS = (
    ('ck_gmb_audit_fix_resolutions_action', "action IN ('requested', 'approved', 'rejected')"),
    ('ck_gmb_audit_fix_resolutions_outcome', "outcome IS NULL OR outcome IN ('applied', 'not_applied')"),
    ('ck_gmb_audit_fix_resolutions_method',
     "evidence_method IS NULL OR evidence_method IN "
     "('owner_confirmed_google_ui', 'google_support_case', 'runbook_read_only_check')"),
    ('ck_gmb_audit_fix_resolutions_evidence_ref_format',
     "evidence_ref IS NULL OR evidence_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{2,63}$'"),
    ('ck_gmb_audit_fix_resolutions_reason_format', "reason IS NULL OR reason ~ '^[a-z][a-z0-9_]{2,47}$'"),
    ('ck_gmb_audit_fix_resolutions_action_id_format',
     "admin_action_id IS NULL OR admin_action_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$'"),
    ('ck_gmb_audit_fix_resolutions_observed_not_after_record',
     'observed_at IS NULL OR observed_at <= created_at'),
    ('ck_gmb_audit_fix_resolutions_shape',
     "(action = 'requested' AND request_id = id AND outcome IS NOT NULL AND evidence_method IS NOT NULL "
     "AND evidence_ref IS NOT NULL AND observed_at IS NOT NULL AND reason IS NOT NULL) OR "
     "(action = 'approved' AND request_id <> id AND outcome IS NOT NULL AND evidence_method IS NULL "
     "AND evidence_ref IS NULL AND observed_at IS NULL AND reason IS NULL) OR "
     "(action = 'rejected' AND request_id <> id AND reason IS NOT NULL AND outcome IS NULL "
     "AND evidence_method IS NULL AND evidence_ref IS NULL AND observed_at IS NULL)"),
)

_FUNCTIONS = (
    # 1. Append-only history.
    """
CREATE FUNCTION gmb.gmb_fix_resolutions_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'gmb_audit_fix_resolutions is append-only (% refused)', TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$
""",
    # 2. Two-person rule and request lifecycle, serialised per fix.
    """
CREATE FUNCTION gmb.gmb_fix_resolutions_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    summary text;
    requester uuid;
    requested_outcome text;
BEGIN
    SELECT f.manual_resolution INTO summary FROM gmb.gmb_audit_fixes f WHERE f.id = NEW.fix_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'manual resolution: fix % does not exist', NEW.fix_id
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF summary IS NOT NULL OR EXISTS (
            SELECT 1 FROM gmb.gmb_audit_fix_resolutions r WHERE r.fix_id = NEW.fix_id AND r.action = 'approved') THEN
        RAISE EXCEPTION 'manual resolution: fix % is already resolved', NEW.fix_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF NEW.action = 'requested' THEN
        IF EXISTS (
                SELECT 1 FROM gmb.gmb_audit_fix_resolutions q
                WHERE q.fix_id = NEW.fix_id AND q.action = 'requested' AND NOT EXISTS (
                    SELECT 1 FROM gmb.gmb_audit_fix_resolutions c WHERE c.request_id = q.id AND c.action <> 'requested')) THEN
            RAISE EXCEPTION 'manual resolution: fix % already has an open request', NEW.fix_id
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    END IF;
    SELECT q.admin_user_id, q.outcome INTO requester, requested_outcome FROM gmb.gmb_audit_fix_resolutions q
        WHERE q.id = NEW.request_id AND q.fix_id = NEW.fix_id AND q.action = 'requested';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'manual resolution: request % is not a request of fix %', NEW.request_id, NEW.fix_id
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF NEW.action = 'approved' THEN
        IF requester = NEW.admin_user_id THEN
            RAISE EXCEPTION 'manual resolution: the requester cannot approve their own request'
                USING ERRCODE = 'check_violation';
        END IF;
        IF requested_outcome IS DISTINCT FROM NEW.outcome THEN
            RAISE EXCEPTION 'manual resolution: the approval must confirm the requested outcome'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$
""",
    # 3a. The SQL twin of the executor's `_unreadable_unresolved` (W5): keep them identical (a test pins it).
    """
CREATE FUNCTION gmb.gmb_fix_is_unresolved_w5(f gmb.gmb_audit_fixes) RETURNS boolean LANGUAGE sql STABLE AS $$
SELECT f.google_request_started_at IS NOT NULL AND f.manual_resolution IS NULL AND (
    (f.status = 'FAILED' AND (
        starts_with(coalesce(f.failure_code, ''), 'outcome_unverifiable_')
        OR f.failure_code = 'pending_review_timeout'
        OR ((f.failure_code IS NULL
             OR f.failure_code NOT IN ('write_not_applied', 'attempts_exhausted', 'readback_mismatch'))
            AND EXISTS (SELECT 1 FROM gmb.gmb_audit_fix_events e WHERE e.fix_id = f.id AND e.to_status = 'FAILED'
                        AND e.from_status IN ('UNKNOWN', 'ACCEPTED_PENDING_GOOGLE')))))
    OR (f.status = 'CANCELLED' AND EXISTS (
        SELECT 1 FROM gmb.gmb_audit_fix_events e WHERE e.fix_id = f.id AND e.to_status = 'CANCELLED'
        AND e.from_status IN ('EXECUTING', 'UNKNOWN', 'ACCEPTED_PENDING_GOOGLE'))))
$$
""",
    # 3b. Protected: unresolved W5, resolved, or with resolution history.
    """
CREATE FUNCTION gmb.gmb_fix_is_protected(f gmb.gmb_audit_fixes) RETURNS boolean LANGUAGE sql STABLE AS $$
SELECT f.manual_resolution IS NOT NULL OR gmb.gmb_fix_is_unresolved_w5(f)
    OR EXISTS (SELECT 1 FROM gmb.gmb_audit_fix_resolutions r WHERE r.fix_id = f.id)
$$
""",
    # 3c. The fix's summary: set once, only to an approved history row, then immutable; a protected row undeletable.
    """
CREATE FUNCTION gmb.gmb_fix_manual_resolution_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF gmb.gmb_fix_is_protected(OLD) THEN
            RAISE EXCEPTION 'fix % is protected (unresolved W5, resolved, or with resolution history) and cannot be deleted', OLD.id
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF OLD.manual_resolution IS NOT NULL THEN
        IF (NEW.manual_resolution, NEW.manual_resolved_at, NEW.manual_requested_by, NEW.manual_approved_by,
            NEW.manual_evidence_ref, NEW.manual_observed_at, NEW.manual_reason)
           IS DISTINCT FROM
           (OLD.manual_resolution, OLD.manual_resolved_at, OLD.manual_requested_by, OLD.manual_approved_by,
            OLD.manual_evidence_ref, OLD.manual_observed_at, OLD.manual_reason) THEN
            RAISE EXCEPTION 'manual resolution: the record of fix % is immutable', OLD.id
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.manual_resolution IS NULL AND NEW.manual_resolved_at IS NULL AND NEW.manual_requested_by IS NULL
       AND NEW.manual_approved_by IS NULL AND NEW.manual_evidence_ref IS NULL AND NEW.manual_observed_at IS NULL
       AND NEW.manual_reason IS NULL THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
            SELECT 1 FROM gmb.gmb_audit_fix_resolutions a
            JOIN gmb.gmb_audit_fix_resolutions q ON q.id = a.request_id AND q.fix_id = a.fix_id
            WHERE a.fix_id = NEW.id AND a.action = 'approved' AND q.action = 'requested'
              AND a.outcome = NEW.manual_resolution AND a.created_at = NEW.manual_resolved_at
              AND q.admin_user_id = NEW.manual_requested_by AND a.admin_user_id = NEW.manual_approved_by
              AND q.evidence_ref = NEW.manual_evidence_ref AND q.observed_at = NEW.manual_observed_at
              AND q.reason = NEW.manual_reason) THEN
        RAISE EXCEPTION 'manual resolution: fix % has no matching approved resolution', NEW.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$
""",
    # 3d. No fix is ever INSERTed with a manual-resolution summary already in it (no bypass switch).
    """
CREATE FUNCTION gmb.gmb_fix_no_presolved_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.manual_resolution IS NOT NULL OR NEW.manual_resolved_at IS NOT NULL OR NEW.manual_requested_by IS NOT NULL
       OR NEW.manual_approved_by IS NOT NULL OR NEW.manual_evidence_ref IS NOT NULL OR NEW.manual_observed_at IS NOT NULL
       OR NEW.manual_reason IS NOT NULL THEN
        RAISE EXCEPTION 'manual resolution: a fix cannot be inserted already resolved (%)', NEW.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$
""",
    # 3e. The columns that classify / coordinate a protected fix are frozen (no "declassify, then delete").
    """
CREATE FUNCTION gmb.gmb_fix_coordination_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (OLD.manual_resolution IS NOT NULL OR gmb.gmb_fix_is_unresolved_w5(OLD))
       AND (NEW.status, NEW.failure_code, NEW.google_request_started_at, NEW.pending_recheck_until, NEW.completed_at,
            NEW.resource_key, NEW.resource_key_version, NEW.update_mask, NEW.fix_kind, NEW.before_hash,
            NEW.gmb_location_id, NEW.user_id)
           IS DISTINCT FROM
           (OLD.status, OLD.failure_code, OLD.google_request_started_at, OLD.pending_recheck_until, OLD.completed_at,
            OLD.resource_key, OLD.resource_key_version, OLD.update_mask, OLD.fix_kind, OLD.before_hash,
            OLD.gmb_location_id, OLD.user_id) THEN
        RAISE EXCEPTION 'fix % is protected (unresolved W5 or resolved): its coordination columns are immutable', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$
""",
    # 3f. Events of a protected fix are append-only; the event log can't be truncated. A cascade from a fix that was
    # itself allowed to go finds no parent row any more, and is not affected.
    """
CREATE FUNCTION gmb.gmb_fix_events_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    parent gmb.gmb_audit_fixes%ROWTYPE;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION 'gmb_audit_fix_events can''t be truncated'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    SELECT * INTO parent FROM gmb.gmb_audit_fixes f WHERE f.id = OLD.fix_id;
    IF FOUND AND gmb.gmb_fix_is_protected(parent) THEN
        RAISE EXCEPTION 'events of protected fix % are append-only (% refused)', OLD.fix_id, TG_OP
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$
""",
    # 4. At COMMIT, every approved row's fix carries exactly that resolution.
    """
CREATE FUNCTION gmb.gmb_fix_resolution_committed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
            SELECT 1 FROM gmb.gmb_audit_fixes f
            WHERE f.id = NEW.fix_id AND f.manual_resolution = NEW.outcome
              AND f.manual_approved_by = NEW.admin_user_id AND f.manual_resolved_at = NEW.created_at) THEN
        RAISE EXCEPTION 'manual resolution: approval % was not recorded on fix %', NEW.id, NEW.fix_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NULL;
END;
$$
""",
)

_TRIGGERS = (
    "CREATE TRIGGER gmb_fix_resolutions_no_update_delete BEFORE UPDATE OR DELETE ON gmb.gmb_audit_fix_resolutions "
    "FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_resolutions_append_only()",
    "CREATE TRIGGER gmb_fix_resolutions_no_truncate BEFORE TRUNCATE ON gmb.gmb_audit_fix_resolutions "
    "FOR EACH STATEMENT EXECUTE FUNCTION gmb.gmb_fix_resolutions_append_only()",
    "CREATE TRIGGER gmb_fix_resolutions_guard BEFORE INSERT ON gmb.gmb_audit_fix_resolutions "
    "FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_resolutions_guard()",
    "CREATE CONSTRAINT TRIGGER gmb_fix_resolution_committed AFTER INSERT ON gmb.gmb_audit_fix_resolutions "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.action = 'approved') "
    "EXECUTE FUNCTION gmb.gmb_fix_resolution_committed()",
    "CREATE TRIGGER gmb_fix_manual_resolution_update BEFORE UPDATE OF manual_resolution, manual_resolved_at, "
    "manual_requested_by, manual_approved_by, manual_evidence_ref, manual_observed_at, manual_reason "
    "ON gmb.gmb_audit_fixes FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_manual_resolution_guard()",
    "CREATE TRIGGER gmb_fix_manual_resolution_delete BEFORE DELETE ON gmb.gmb_audit_fixes "
    "FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_manual_resolution_guard()",
    "CREATE TRIGGER gmb_fix_no_presolved_insert BEFORE INSERT ON gmb.gmb_audit_fixes "
    "FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_no_presolved_insert()",
    "CREATE TRIGGER gmb_fix_coordination_guard BEFORE UPDATE OF status, failure_code, google_request_started_at, "
    "pending_recheck_until, completed_at, resource_key, resource_key_version, update_mask, fix_kind, before_hash, "
    "gmb_location_id, user_id ON gmb.gmb_audit_fixes FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_coordination_guard()",
    "CREATE TRIGGER gmb_fix_events_guard BEFORE UPDATE OR DELETE ON gmb.gmb_audit_fix_events "
    "FOR EACH ROW EXECUTE FUNCTION gmb.gmb_fix_events_guard()",
    "CREATE TRIGGER gmb_fix_events_no_truncate BEFORE TRUNCATE ON gmb.gmb_audit_fix_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION gmb.gmb_fix_events_guard()",
)
TRIGGER_NAMES = (
    ('gmb_audit_fix_resolutions', 'gmb_fix_resolutions_no_update_delete'),
    ('gmb_audit_fix_resolutions', 'gmb_fix_resolutions_no_truncate'),
    ('gmb_audit_fix_resolutions', 'gmb_fix_resolutions_guard'),
    ('gmb_audit_fix_resolutions', 'gmb_fix_resolution_committed'),
    ('gmb_audit_fixes', 'gmb_fix_manual_resolution_update'),
    ('gmb_audit_fixes', 'gmb_fix_manual_resolution_delete'),
    ('gmb_audit_fixes', 'gmb_fix_no_presolved_insert'),
    ('gmb_audit_fixes', 'gmb_fix_coordination_guard'),
    ('gmb_audit_fix_events', 'gmb_fix_events_guard'),
    ('gmb_audit_fix_events', 'gmb_fix_events_no_truncate'),
)
# Dropped in reverse order on downgrade (`gmb_fix_is_protected` uses `gmb_fix_is_unresolved_w5` and the history table,
# so the history table is dropped only after the functions that read it).
_FUNCTION_NAMES = ('gmb_fix_resolutions_append_only', 'gmb_fix_resolutions_guard', 'gmb_fix_is_unresolved_w5',
                   'gmb_fix_is_protected', 'gmb_fix_manual_resolution_guard', 'gmb_fix_no_presolved_insert',
                   'gmb_fix_coordination_guard', 'gmb_fix_events_guard', 'gmb_fix_resolution_committed')


def upgrade() -> None:
    op.create_table(
        _T,
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('fix_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey(f'{_S}.gmb_audit_fixes.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('request_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('action', sa.String(length=16), nullable=False),
        sa.Column('admin_user_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('admin_action_id', sa.String(length=64), nullable=True),
        sa.Column('outcome', sa.String(length=16), nullable=True),
        sa.Column('evidence_method', sa.String(length=32), nullable=True),
        sa.Column('evidence_ref', sa.String(length=64), nullable=True),
        sa.Column('observed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('reason', sa.String(length=48), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.UniqueConstraint('id', 'fix_id', name='uq_gmb_audit_fix_resolutions_id_fix'),
        sa.ForeignKeyConstraint(['request_id', 'fix_id'], [f'{_S}.{_T}.id', f'{_S}.{_T}.fix_id'],
                                name='fk_gmb_audit_fix_resolutions_request', ondelete='RESTRICT'),
        *(sa.CheckConstraint(condition, name=name) for name, condition in CHECKS),
        schema=_S,
    )
    op.create_index('uq_gmb_audit_fix_resolutions_one_approval', _T, ['fix_id'], unique=True, schema=_S,
                    postgresql_where=sa.text("action = 'approved'"))
    op.create_index('uq_gmb_audit_fix_resolutions_closed_once', _T, ['request_id'], unique=True, schema=_S,
                    postgresql_where=sa.text("action <> 'requested'"))
    op.create_index('ix_gmb_audit_fix_resolutions_fix', _T, ['fix_id', 'created_at'], schema=_S)
    for statement in (*_FUNCTIONS, *_TRIGGERS):
        op.execute(statement)


def downgrade() -> None:
    # Destructive: see the module docstring. Never a routine rollback.
    if os.environ.get('SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE') != revision:
        raise RuntimeError(
            'Refusing to downgrade d8a3f5c2e917: it permanently destroys the manual-resolution history and its '
            'write-once protection. Roll back the CODE with both fix flags off instead. To destroy the data '
            'deliberately, set SENDLO_ALLOW_DESTRUCTIVE_DOWNGRADE=d8a3f5c2e917.')
    for table, name in reversed(TRIGGER_NAMES):
        op.execute(f'DROP TRIGGER {name} ON {_S}.{table}')
    for name in reversed(_FUNCTION_NAMES):
        op.execute(f'DROP FUNCTION {_S}.{name}')
    op.drop_table(_T, schema=_S)
