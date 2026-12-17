"""GMB-AUDIT-1: the audit's API-facing service (`GmbAuditService`) and its
worker-side runner (`GmbAuditRunner`).

The API never calls Google: it validates ownership/usability and queues a row.
The worker claims it and runs the pipeline, committing after every stage so a
polling client sees real progress:

  QUEUED -> COLLECTING (fresh read-only Google collection)
         -> ANALYZING (deterministic engine + scoring)
         -> AI_ANALYZING (AI enrichment, validated; template fallback)
         -> COMPLETED | PARTIAL   (FAILED only when no usable result exists)

See `GmbAudit` for the retention boundary between evidence and results.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.models.enums import ACTIVE_AUDIT_STATUSES as ACTIVE_STATUSES, GmbAuditStatus as S
from app.models.gmb_audit import GmbAudit
from app.models.gmb_location import GmbLocation
from app.repositories.gmb_account_repository import GmbAccountRepository
from app.repositories.gmb_audit_repository import ActiveAuditExists, GmbAuditRepository
from app.repositories.gmb_location_repository import GmbLocationRepository
from app.services.audit.ai import AuditAnalyzer, build_ai_input, finding_counts
from app.services.audit.catalog import CATALOG_VERSION, ENGINE_VERSION
from app.services.audit.collector import AuditCollector
from app.services.audit.engine import run_checks
from app.services.audit.presentation import keyword_summary, performance_summary
from app.services.audit.registry import Outcome
from app.services.audit.scoring import score_audit
from app.services.audit.snapshot import Source, SourceState
from sendlo_shared.exceptions import ConflictException, ExternalServiceException, NotFoundException
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit")

GOOGLE_SOURCES = tuple(s for s in Source if s is not Source.SENDLO_CONFIG)
#: The profile's own Content. An audit needs at least one of these to be worth
#: anything; Performance, Verification and Action Links are optional enrichment
#: and never rescue an audit whose profile data could not be read.
CORE_SOURCES = (Source.PROFILE, Source.CATEGORIES, Source.GOOGLE_UPDATED, Source.ATTRIBUTES,
                Source.REVIEWS, Source.LOCAL_POSTS, Source.MEDIA)

DISCLAIMER = (
    "This audit measures the health and completeness of your Google Business Profile and your own observed "
    "performance. It does not measure, predict or guarantee where your business appears in Google Search or Maps."
)


def _conflict(message: str, reason: str) -> ConflictException:
    return ConflictException(message, errors=[{"code": reason}])


class GmbAuditService:
    def __init__(self, *, db, settings, audit_repo: GmbAuditRepository, location_repo: GmbLocationRepository,
                 account_repo: GmbAccountRepository) -> None:
        self._db = db
        self._settings = settings
        self._audits = audit_repo
        self._locations = location_repo
        self._accounts = account_repo

    async def create(self, *, user_id: uuid.UUID, location_id: uuid.UUID) -> tuple[GmbAudit, bool]:
        """Queues an audit for an already-connected location. Returns
        `(audit, created)`; a second request while one is running returns the
        running audit (`created=False`) instead of starting another."""
        location = await self._locations.get_owned_by_user(location_id=location_id, user_id=user_id, now=datetime.now(timezone.utc))
        if location is None:
            raise NotFoundException("Google Business Profile location not found")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is None or not account.connected:
            raise _conflict("The Google account for this location is not connected; reconnect it to run an audit", "ACCOUNT_DISCONNECTED")
        if location.google_location_resource is None:
            raise _conflict(
                "Google Business Profile data for this location has expired; open your locations again to refresh it",
                "LOCATION_CONTENT_EXPIRED",
            )
        existing = await self._audits.get_active_for_location(location.id)
        if existing is not None:
            return existing, False
        try:
            audit = await self._audits.insert(
                user_id=user_id, location_id=location.id, engine_version=ENGINE_VERSION, catalog_version=CATALOG_VERSION
            )
        except ActiveAuditExists:
            # Lost a race with a concurrent create — return the winner's audit.
            existing = await self._audits.get_active_for_location(location.id)
            if existing is None:
                raise
            return existing, False
        return audit, True

    async def get(self, *, user_id: uuid.UUID, audit_id: uuid.UUID) -> GmbAudit:
        audit = await self._audits.get_owned(audit_id=audit_id, user_id=user_id)
        if audit is None:
            raise NotFoundException("Audit not found")
        return audit

    async def get_for_report(self, *, user_id: uuid.UUID, audit_id: uuid.UUID) -> tuple[GmbAudit, GmbLocation | None]:
        """GMB-AUDIT-4: an owned, finished audit with a stored result (404 / 409 otherwise) and its location —
        read without the expiry-clearing write (`now` omitted); names are guarded at presentation."""
        from app.services.audit.report import is_reportable

        audit = await self.get(user_id=user_id, audit_id=audit_id)
        if audit.status in ACTIVE_STATUSES:
            raise _conflict("This audit is still running; the report is available once it finishes", "AUDIT_NOT_FINISHED")
        if not is_reportable(audit):
            raise _conflict("This audit did not produce a result, so there is no report to download", "REPORT_NOT_AVAILABLE")
        return audit, await self._locations.get_by_id(audit.gmb_location_id)

    async def history(self, *, user_id: uuid.UUID, location_id: uuid.UUID | None, statuses: tuple[str, ...] | None,
                      offset: int, limit: int) -> tuple[list[tuple[GmbAudit, GmbLocation]], int]:
        """GMB-AUDIT-4: the caller's own audits (ownership enforced in the query, never from the request)."""
        return await self._audits.list_owned(user_id=user_id, location_id=location_id, statuses=statuses,
                                             offset=offset, limit=limit)


def evidence_available(audit: GmbAudit, now: datetime | None = None) -> bool:
    """Read-time guard: expired evidence is never presented, even before the
    sweep has physically cleared it."""
    now = now or datetime.now(timezone.utc)
    return bool(audit.evidence is not None and audit.evidence_expires_at and audit.evidence_expires_at > now)


class GmbAuditRunner:
    def __init__(self, *, db, settings, audit_repo: GmbAuditRepository, location_repo: GmbLocationRepository,
                 account_repo: GmbAccountRepository, collector: AuditCollector, analyzer: AuditAnalyzer) -> None:
        self._db = db
        self._settings = settings
        self._audits = audit_repo
        self._locations = location_repo
        self._accounts = account_repo
        self._collector = collector
        self._analyzer = analyzer

    def _result_expiry(self, now: datetime) -> datetime:
        return now + timedelta(days=self._settings.gmb_audit_result_retention_days)

    async def run(self, audit_id: uuid.UUID) -> str:
        token = await self._audits.claim(audit_id)
        if token is None:
            return "claim_lost"
        await self._db.commit()
        try:
            return await self._run_claimed(audit_id, token)
        except Exception:
            logger.exception("gmb_audit.run_crashed", extra={"audit_id": str(audit_id)})
            await self._db.rollback()
            await self._audits.fail(audit_id, token=token, reason="internal_error",
                                    result_expires_at=self._result_expiry(datetime.now(timezone.utc)))
            await self._db.commit()
            return "failed"

    async def _fail(self, audit_id, token, reason: str) -> str:
        await self._audits.fail(audit_id, token=token, reason=reason, result_expires_at=self._result_expiry(datetime.now(timezone.utc)))
        await self._db.commit()
        logger.info("gmb_audit.failed", extra={"audit_id": str(audit_id), "reason": reason})
        return "failed"

    async def _run_claimed(self, audit_id: uuid.UUID, token: uuid.UUID) -> str:
        audit = await self._audits.get(audit_id)
        location = await self._locations.get_by_id(audit.gmb_location_id, now=datetime.now(timezone.utc))
        if location is None or location.google_location_resource is None:
            return await self._fail(audit_id, token, "location_unavailable")
        account = await self._accounts.get_by_id(location.gmb_account_id)
        if account is not None and account.user_id != audit.user_id:
            # Task 9B: an audit queued by a previous owner (also one left over from before Task 9 stopped such work at
            # the transfer) never runs with the new owner's Google token or stores their data under the previous
            # owner. It ends before any Google or AI call, which also frees the location for the new owner's audit.
            logger.info("gmb_audit.previous_owner_work_refused", extra={"audit_id": str(audit_id)})
            return await self._fail(audit_id, token, "ownership_changed")
        if account is None or not account.connected:
            return await self._fail(audit_id, token, "account_disconnected")

        # ---- COLLECTING
        try:
            snap = await self._collector.collect(location=location, account=account)
        except ExternalServiceException:
            # The access token itself could not be obtained/refreshed.
            return await self._fail(audit_id, token, "google_auth_failed")
        if not any(snap.usable(s) for s in CORE_SOURCES):
            return await self._fail(audit_id, token, "no_google_data")

        # ---- ANALYZING
        if not await self._audits.advance(audit_id, token=token, to_status=S.ANALYZING):
            return "claim_lost"
        await self._db.commit()
        findings = run_checks(snap)
        score = score_audit(findings)

        # ---- AI_ANALYZING
        if not await self._audits.advance(audit_id, token=token, to_status=S.AI_ANALYZING):
            return "claim_lost"
        await self._db.commit()
        unavailable = [s.value for s in GOOGLE_SOURCES if not snap.usable(s)]
        profile = snap.profile
        ai_input = build_ai_input(
            findings=findings,
            score=score,
            primary_category=(profile.primary_category.display_name if profile and profile.primary_category else None),
            locality=profile.locality if profile else None,
            early_stage=snap.early_stage,
            unavailable_sources=unavailable,
            business_name=profile.title if profile else None,
            categories=[c.display_name for c in ([profile.primary_category, *profile.additional_categories] if profile else [])
                        if c and c.display_name],
        )
        analysis = await self._analyzer.analyze(findings=findings, score=score, ai_input=ai_input)

        # ---- finalize
        now = datetime.now(timezone.utc)
        fetched = [r.fetched_at for s, r in snap.sources.items() if s in GOOGLE_SOURCES and r.fetched_at]
        evidence_from = min(fetched) if fetched else now
        degraded = any(snap.sources[s].state in (SourceState.FAILED, SourceState.UNAVAILABLE, SourceState.SKIPPED)
                       for s in GOOGLE_SOURCES if s in snap.sources)
        status = S.PARTIAL if degraded else S.COMPLETED
        values = {
            "overall_score": score.overall_score,
            "overall_band": score.overall_band,
            "risk_gate": score.risk_gate,
            "coverage": round(score.coverage, 4),
            "confidence": round(score.confidence, 4),
            "domain_scores": score.domain_scores_dict(),
            "source_status": {s.value: r.as_dict() for s, r in snap.sources.items()},
            "findings": [f.result_dict() for f in findings],
            "ai_status": analysis.status,
            "ai_fallback_reason": analysis.fallback_reason,
            "ai_provider": analysis.provider,
            "ai_model": analysis.model,
            "evidence": {
                "business": {
                    "name": profile.title if profile else None,
                    "primary_category": ai_input["business"]["primary_category"],
                    "locality": profile.locality if profile else None,
                    "early_stage_profile": snap.early_stage,
                },
                "findings": {f.finding_id: f.evidence_dict() for f in findings},
                # GMB-AUDIT-2: chart/table data (Google Content -> evidence tier only).
                "performance": performance_summary(snap.performance),
                "search_keywords": keyword_summary(snap.performance),
            },
            "ai_analysis": analysis.analysis,
            "evidence_expires_at": evidence_from + timedelta(days=self._settings.gmb_audit_evidence_retention_days),
            "result_expires_at": self._result_expiry(now),
        }
        if not await self._audits.finalize(audit_id, token=token, status=status, values=values):
            return "claim_lost"
        await self._db.commit()
        logger.info("gmb_audit.completed", extra={
            "audit_id": str(audit_id), "status": status.value, "overall_score": score.overall_score,
            "ai_status": analysis.status, "ai_fallback_reason": analysis.fallback_reason,
            **{k: v for k, v in finding_counts(findings).items()},
        })
        return status.value.lower()


def summarize_findings(findings: list[dict]) -> dict:
    counts = {o.value: 0 for o in Outcome}
    for f in findings or []:
        counts[f["outcome"]] = counts.get(f["outcome"], 0) + 1
    return counts


