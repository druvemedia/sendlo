"""GMB-AUTOFIX M2.5: two-person manual resolution of W5 fixes — writes that may be on Google but that the worker can
no longer reconcile by reading (see `app.services.fix.executor`, "W5").

Reached only through `POST /api/v1/internal/gmb/fixes/{fix_id}/resolution` (and its read routes), which require
admin-service's credential. admin-service decides WHO may act (its own RBAC permission, dedicated to this); this
service takes the acting administrator only from the `X-Admin-User-ID` header that comes with that credential, never
from a request body. It does not authenticate the administrator itself: the credential is currently shared by every
service, so the id is as trustworthy as every holder of it (runbook §3.3, "Trust model"). It enforces the rest:

  1. `request`  — administrator A states the outcome (`applied` | `not_applied`), the evidence method (allowlisted),
                  an evidence REFERENCE, when the evidence was observed (not before the write started, not in the
                  future) and a reason code. Only an UNRESOLVED W5 fix qualifies, and it may have one open request.
  2. `approve`  — administrator B (never A) confirms that request id and outcome. In ONE transaction: the `approved`
                  history row, the fix's M2.2 `manual_*` summary and a `manual_resolution_<outcome>` fix event.
  3. `reject`   — any administrator closes an open request (a reason code); the fix stays unresolved.

A repeat of the exact same step by the same administrator returns the recorded state (idempotent); anything else that
conflicts with the record is refused (409). Ordinary SQL is held to the same rules by triggers (migration
d8a3f5c2e917): the history is append-only, the summary is write-once and equal to its approval, and neither can be
deleted — not against a superuser / table owner (see the migration). Nothing here calls Google, claims, executes, re-sends or creates a fix: a waiting fix is claimed later by the
worker, which makes its own fresh read (`executor.claim_due` / `_execute`).
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.gmb_audit_fix import ACTOR_ADMIN, GmbAuditFix, GmbAuditFixEvent
from app.models.gmb_audit_fix_resolution import (
    ACTION_ID_PATTERN,
    APPROVED,
    EVIDENCE_METHODS,
    EVIDENCE_REF_PATTERN,
    OUTCOME_APPLIED,
    OUTCOME_NOT_APPLIED,
    REASON_PATTERN,
    REJECTED,
    REQUESTED,
    GmbAuditFixResolution,
)
from app.services.fix.executor import (
    MANUAL_RESOLUTION_REQUIRED,
    UNKNOWN_ORIGIN_ESCALATION,
    _pending_gate_cleared,
    _pending_origin,
    _unreadable_unresolved,
    _w5_gate_open,
    stored_key_versions,
)
from app.services.fix.service import _conflict
from sendlo_shared.exceptions import NotFoundException, UnauthorizedException, ValidationException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.fix_resolution")

OUTCOMES = (OUTCOME_APPLIED, OUTCOME_NOT_APPLIED)
LIST_STATES = ("unresolved", "awaiting_approval", "resolved", "all")


class AdminActor:
    """The acting administrator: the `X-Admin-User-ID` header that came with admin-service's credential (never a
    request body). Validated as an id here, not authenticated here."""

    def __init__(self, admin_user_id: str, action_id: str | None) -> None:
        try:
            self.admin_user_id = uuid.UUID(str(admin_user_id))
        except (TypeError, ValueError):
            raise UnauthorizedException("Invalid acting admin identity") from None
        if action_id is not None and not re.fullmatch(ACTION_ID_PATTERN, action_id):
            raise ValidationException("Invalid admin action id",
                                      errors=[{"field": "X-Admin-Action-ID", "code": "INVALID_ACTION_ID"}])
        self.action_id = action_id


def _invalid(field: str, code: str, message: str) -> ValidationException:
    return ValidationException(message, errors=[{"field": field, "code": code, "message": message}])


def _open_request_exists(fix):
    request, closing = aliased(GmbAuditFixResolution), aliased(GmbAuditFixResolution)
    return exists().where(request.fix_id == fix.id, request.action == REQUESTED, ~exists().where(
        closing.request_id == request.id, closing.action != REQUESTED))


def _escalated(fix):
    event = aliased(GmbAuditFixEvent)
    return exists().where(event.fix_id == fix.id, event.code == MANUAL_RESOLUTION_REQUIRED)


class GmbFixResolutionService:
    def __init__(self, session: AsyncSession) -> None:
        self._db = session

    # ------------------------------------------------------------------ reads
    async def _db_now(self) -> datetime:
        return await self._db.scalar(select(func.now()))

    async def _history(self, fix_id: uuid.UUID) -> list[GmbAuditFixResolution]:
        return list(await self._db.scalars(select(GmbAuditFixResolution).where(
            GmbAuditFixResolution.fix_id == fix_id).order_by(GmbAuditFixResolution.created_at,
                                                            GmbAuditFixResolution.id)
            .execution_options(populate_existing=True)))

    async def _is_w5(self, fix_id: uuid.UUID) -> bool:
        return bool(await self._db.scalar(select(exists().where(GmbAuditFix.id == fix_id,
                                                               _unreadable_unresolved(GmbAuditFix)))))

    async def detail(self, fix_id: uuid.UUID) -> dict:
        fix = await self._db.get(GmbAuditFix, fix_id, populate_existing=True)
        if fix is None:
            raise NotFoundException("Fix not found")
        return await self._view(fix)

    async def _view(self, fix: GmbAuditFix) -> dict:
        now = await self._db_now()
        facts = (await self._db.execute(select(
            _unreadable_unresolved(GmbAuditFix).label("w5"), _pending_origin(GmbAuditFix).label("pending_origin"),
            _w5_gate_open(GmbAuditFix, now).label("gate_open"), _escalated(GmbAuditFix).label("escalated"),
            _pending_gate_cleared(GmbAuditFix).label("gate_cleared"))
            .where(GmbAuditFix.id == fix.id))).one()
        history = await self._history(fix.id)
        return _fix_view(fix, history, facts, now)

    async def list(self, *, state: str, limit: int, offset: int) -> dict:
        """W5 fixes and resolved fixes for administrators: no profile content, no owner data beyond ids."""
        if state not in LIST_STATES:
            raise _invalid("state", "INVALID_STATE", f"state must be one of {', '.join(LIST_STATES)}")
        f = GmbAuditFix
        w5, opened, resolved = _unreadable_unresolved(f), _open_request_exists(f), f.manual_resolution.is_not(None)
        condition = {"unresolved": and_(w5, ~opened), "awaiting_approval": and_(w5, opened), "resolved": resolved,
                     "all": or_(w5, resolved)}[state]
        now = await self._db_now()
        total = int(await self._db.scalar(select(func.count()).select_from(f).where(condition)) or 0)
        rows = (await self._db.execute(select(
            f, w5.label("w5"), _pending_origin(f).label("pending_origin"), _w5_gate_open(f, now).label("gate_open"),
            _escalated(f).label("escalated"), _pending_gate_cleared(f).label("gate_cleared")).where(condition)
            .order_by(f.google_request_started_at, f.id).limit(limit).offset(offset))).all()
        items = [_fix_view(row[0], await self._history(row[0].id), row, now) for row in rows]
        # EVERY resource-key version stored on any retained fix — the same set claims require (`stored_key_versions`,
        # used by `FixExecutor._claim_keyring`). A version listed here must not be retired: without it, NOTHING is
        # claimed (fail closed). A version not listed is carried by no fix at all.
        versions = await stored_key_versions(self._db)
        return {"items": items, "total": total,
                "key_versions_in_use": [{"version": f"v{v}", "fixes": n} for v, n in versions]}

    # ------------------------------------------------------------------ the two-person workflow
    async def act(self, *, fix_id: uuid.UUID, actor: AdminActor, body) -> tuple[dict, bool]:
        """Returns `(view, created)`; `created` is False for an idempotent repeat."""
        fix = await self._db.scalar(select(GmbAuditFix).where(GmbAuditFix.id == fix_id).with_for_update()
                                    .execution_options(populate_existing=True))
        if fix is None:
            raise NotFoundException("Fix not found")
        history = await self._history(fix.id)
        if body.action == "request":
            created = await self._request(fix, history, actor, body)
        elif body.action == "approve":
            created = await self._approve(fix, history, actor, body)
        else:
            created = await self._reject(fix, history, actor, body)
        if created:
            await self._db.commit()
        else:
            await self._db.rollback()  # nothing to write; releases the row lock
        fix = await self._db.get(GmbAuditFix, fix_id, populate_existing=True)
        return await self._view(fix), created

    @staticmethod
    def _approval(history):
        return next((r for r in history if r.action == APPROVED), None)

    @staticmethod
    def _closing(history, request_id):
        return next((r for r in history if r.request_id == request_id and r.action != REQUESTED), None)

    def _open_request(self, history):
        return next((r for r in history if r.action == REQUESTED and self._closing(history, r.id) is None), None)

    async def _request(self, fix: GmbAuditFix, history, actor: AdminActor, body) -> bool:
        self._check_evidence(body)
        approval = self._approval(history)
        if approval is not None:
            asked = next(r for r in history if r.id == approval.request_id)
            if _same_request(asked, actor, body):
                return False  # the request that was approved, repeated by its requester
            raise _conflict("This fix has already been resolved.", "FIX_ALREADY_RESOLVED")
        pending = self._open_request(history)
        if pending is not None:
            if _same_request(pending, actor, body):
                return False
            raise _conflict("This fix already has a resolution request waiting for approval.",
                            "RESOLUTION_REQUEST_PENDING", request_id=str(pending.id))
        if not await self._is_w5(fix.id):
            raise _conflict("Only a write that may be on Google and can no longer be checked (W5) can be resolved "
                            "manually.", "FIX_NOT_UNRESOLVED_WRITE")
        now = await self._db_now()
        if body.observed_at > now:  # recorded exactly as given: never adjusted
            raise _invalid("observed_at", "OBSERVED_IN_FUTURE", "observed_at is in the future")
        if fix.google_request_started_at is None or body.observed_at < fix.google_request_started_at:
            raise _invalid("observed_at", "OBSERVED_BEFORE_WRITE",
                           "evidence observed before the write started can't show its outcome")
        row_id = uuid.uuid4()
        self._db.add(GmbAuditFixResolution(
            id=row_id, fix_id=fix.id, request_id=row_id, action=REQUESTED, admin_user_id=actor.admin_user_id,
            admin_action_id=actor.action_id, outcome=body.outcome, evidence_method=body.evidence_method,
            evidence_ref=body.evidence_ref, observed_at=body.observed_at, reason=body.reason))
        self._event(fix, "manual_resolution_requested")
        await self._db.flush()
        logger.warning("gmb_fix.manual_resolution_requested", extra={
            "fix_id": str(fix.id), "request_id": str(row_id), "outcome": body.outcome})
        return True

    async def _approve(self, fix: GmbAuditFix, history, actor: AdminActor, body) -> bool:
        approval = self._approval(history)
        if approval is not None:
            if (approval.request_id == body.request_id and approval.admin_user_id == actor.admin_user_id
                    and approval.outcome == body.outcome):
                return False
            raise _conflict("This fix has already been resolved.", "FIX_ALREADY_RESOLVED")
        request = self._request_row(history, body.request_id)
        closing = self._closing(history, request.id)
        if closing is not None:
            raise _conflict("This resolution request was already closed.", "RESOLUTION_REQUEST_CLOSED")
        if request.admin_user_id == actor.admin_user_id:
            raise _conflict("A second administrator must approve this request: the requester can't approve it.",
                            "SAME_ADMINISTRATOR")
        if request.outcome != body.outcome:
            raise _conflict("The approval must confirm the requested outcome.", "RESOLUTION_OUTCOME_MISMATCH")
        if not await self._is_w5(fix.id):
            raise _conflict("This fix is no longer an unresolved write.", "FIX_NOT_UNRESOLVED_WRITE")
        self._db.add(GmbAuditFixResolution(
            id=uuid.uuid4(), fix_id=fix.id, request_id=request.id, action=APPROVED,
            admin_user_id=actor.admin_user_id, admin_action_id=actor.action_id, outcome=request.outcome))
        await self._db.flush()
        # The summary equals the approval it comes from (the database checks it, and checks at COMMIT that the
        # approval has its summary). `now()` is the transaction's time: the approval row's `created_at` too.
        await self._db.execute(update(GmbAuditFix).where(GmbAuditFix.id == fix.id).values(
            manual_resolution=request.outcome, manual_resolved_at=func.now(),
            manual_requested_by=request.admin_user_id, manual_approved_by=actor.admin_user_id,
            manual_evidence_ref=request.evidence_ref, manual_observed_at=request.observed_at,
            manual_reason=request.reason))
        self._event(fix, f"manual_resolution_{request.outcome}")
        await self._db.flush()
        logger.warning("gmb_fix.manual_resolution_recorded", extra={
            "fix_id": str(fix.id), "request_id": str(request.id), "outcome": request.outcome})
        return True

    async def _reject(self, fix: GmbAuditFix, history, actor: AdminActor, body) -> bool:
        if self._approval(history) is not None:
            raise _conflict("This fix has already been resolved.", "FIX_ALREADY_RESOLVED")
        request = self._request_row(history, body.request_id)
        closing = self._closing(history, request.id)
        if closing is not None:
            if (closing.action == REJECTED and closing.admin_user_id == actor.admin_user_id
                    and closing.reason == body.reason):
                return False
            raise _conflict("This resolution request was already closed.", "RESOLUTION_REQUEST_CLOSED")
        if not re.fullmatch(REASON_PATTERN, body.reason):
            raise _invalid("reason", "INVALID_REASON", "reason must be a lowercase code")
        self._db.add(GmbAuditFixResolution(
            id=uuid.uuid4(), fix_id=fix.id, request_id=request.id, action=REJECTED,
            admin_user_id=actor.admin_user_id, admin_action_id=actor.action_id, reason=body.reason))
        self._event(fix, "manual_resolution_request_rejected")
        await self._db.flush()
        logger.warning("gmb_fix.manual_resolution_request_rejected", extra={
            "fix_id": str(fix.id), "request_id": str(request.id)})
        return True

    @staticmethod
    def _request_row(history, request_id) -> GmbAuditFixResolution:
        request = next((r for r in history if r.id == request_id and r.action == REQUESTED), None)
        if request is None:
            raise NotFoundException("Resolution request not found for this fix")
        return request

    @staticmethod
    def _check_evidence(body) -> None:
        # Repeats the schema's validation: the database refuses the same values anyway.
        if body.outcome not in OUTCOMES:
            raise _invalid("outcome", "INVALID_OUTCOME", "outcome must be applied or not_applied")
        if body.evidence_method not in EVIDENCE_METHODS:
            raise _invalid("evidence_method", "INVALID_EVIDENCE_METHOD", "unknown evidence method")
        if not re.fullmatch(EVIDENCE_REF_PATTERN, body.evidence_ref):
            raise _invalid("evidence_ref", "INVALID_EVIDENCE_REF", "evidence_ref must be an identifier")
        if not re.fullmatch(REASON_PATTERN, body.reason):
            raise _invalid("reason", "INVALID_REASON", "reason must be a lowercase code")
        if body.observed_at.tzinfo is None:
            raise _invalid("observed_at", "OBSERVED_AT_NAIVE", "observed_at needs a time zone")

    def _event(self, fix: GmbAuditFix, code: str) -> None:
        """A value-free fix event; the status never changes (a resolution claims, executes or re-sends nothing)."""
        self._db.add(GmbAuditFixEvent(fix_id=fix.id, from_status=fix.status, to_status=fix.status, actor=ACTOR_ADMIN,
                                      code=code))


def _same_request(row: GmbAuditFixResolution, actor: AdminActor, body) -> bool:
    return (row.admin_user_id == actor.admin_user_id and row.outcome == body.outcome
            and row.evidence_method == body.evidence_method and row.evidence_ref == body.evidence_ref
            and row.reason == body.reason and row.observed_at == body.observed_at)


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _row_view(row: GmbAuditFixResolution) -> dict:
    return {"id": str(row.id), "request_id": str(row.request_id), "action": row.action,
            "admin_user_id": str(row.admin_user_id), "admin_action_id": row.admin_action_id, "outcome": row.outcome,
            "evidence_method": row.evidence_method, "evidence_ref": row.evidence_ref,
            "observed_at": _iso(row.observed_at), "reason": row.reason, "created_at": _iso(row.created_at)}


def _fix_view(fix: GmbAuditFix, history, facts, now: datetime) -> dict:
    """Administrator view of one fix's write-outcome state. Metadata only: no profile content, no stored key."""
    closed = {r.request_id for r in history if r.action != REQUESTED}
    open_request = next((r for r in history if r.action == REQUESTED and r.id not in closed), None)
    started = fix.google_request_started_at
    pending_origin = bool(facts.pending_origin)
    horizon = fix.pending_recheck_until if pending_origin else (started + UNKNOWN_ORIGIN_ESCALATION if started else None)
    resolution = None
    if fix.manual_resolution is not None:
        resolution = {"outcome": fix.manual_resolution, "resolved_at": _iso(fix.manual_resolved_at),
                      "requested_by": str(fix.manual_requested_by), "approved_by": str(fix.manual_approved_by),
                      "evidence_ref": fix.manual_evidence_ref, "observed_at": _iso(fix.manual_observed_at),
                      "reason": fix.manual_reason}
    return {
        "fix_id": str(fix.id), "fix_kind": fix.fix_kind, "update_mask": fix.update_mask, "status": fix.status,
        "failure_code": fix.failure_code, "location_id": str(fix.gmb_location_id),
        "unresolved_write": bool(facts.w5), "origin": "pending" if pending_origin else "unknown",
        "gate_open": bool(facts.gate_open) if facts.w5 else None,
        "escalated": bool(facts.escalated), "escalation_at": _iso(horizon),
        # M3: after `not_applied`, writes of this profile and field wait until a fresh read shows hasPendingEdits
        # explicitly false ("open" until then, then "cleared"); null for any other fix.
        "pending_gate": (("cleared" if facts.gate_cleared else "open")
                         if fix.manual_resolution == OUTCOME_NOT_APPLIED else None),
        "write_started_at": _iso(started), "completed_at": _iso(fix.completed_at),
        "pending_recheck_until": _iso(fix.pending_recheck_until),
        "age_seconds": int((now - started).total_seconds()) if started else None,
        "resource_key_version": f"v{fix.resource_key_version}" if fix.resource_key_version else None,
        "open_request": _row_view(open_request) if open_request else None,
        "resolution": resolution,
        "history": [_row_view(r) for r in history],
    }
