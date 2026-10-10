"""GMB-AUDIT-1 request/response shapes.

The create request names only an already-connected location — the frontend
never submits Google profile data. Responses expose the result tier always and
the evidence tier (Google-derived values, AI narrative) only while it is within
its retention window; afterwards `evidence_available` is false and those
fields are null.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict

from app.models.enums import ACTIVE_AUDIT_STATUSES
from app.models.gmb_audit import GmbAudit
from app.services.gmb_audit_service import DISCLAIMER, evidence_available, summarize_findings

_STAGE_PROGRESS = {"QUEUED": 0, "COLLECTING": 25, "ANALYZING": 60, "AI_ANALYZING": 80, "COMPLETED": 100, "PARTIAL": 100, "FAILED": 100}


class AuditCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    location_id: uuid.UUID


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _confidence_label(value: float | None) -> str | None:
    if value is None:
        return None
    return "HIGH" if value >= 0.8 else "MEDIUM" if value >= 0.6 else "LOW"


def audit_dict(audit: GmbAudit) -> dict:
    now = datetime.now(timezone.utc)
    has_evidence = evidence_available(audit, now)
    terminal = audit.status not in ACTIVE_AUDIT_STATUSES
    data = {
        "id": str(audit.id),
        "location_id": str(audit.gmb_location_id),
        "audit_type": audit.audit_type,
        "status": audit.status,
        "progress_pct": _STAGE_PROGRESS.get(audit.status, 0),
        "is_terminal": terminal,
        "failure_reason": audit.failure_reason,
        "attempt_count": audit.attempt_count,
        "engine_version": audit.engine_version,
        "catalog_version": audit.catalog_version,
        "created_at": _iso(audit.created_at),
        "started_at": _iso(audit.started_at),
        "completed_at": _iso(audit.completed_at),
        "result": None,
        "business": None,
        "analysis": None,
        # GMB-AUDIT-2 (additive): evidence-tier chart/table data; null when
        # expired or for audits run before it existed.
        "performance": None,
        "search_keywords": None,
        "analysis_source": audit.ai_status,
        "evidence_available": has_evidence,
        "evidence_expires_at": _iso(audit.evidence_expires_at),
        "result_expires_at": _iso(audit.result_expires_at),
        "disclaimer": DISCLAIMER,
    }
    if audit.findings is not None:
        data["result"] = {
            "overall_score": audit.overall_score,
            "overall_band": audit.overall_band,
            "action_required": audit.risk_gate == "CRITICAL",
            "risk_gate": audit.risk_gate,
            "coverage_pct": round(100 * audit.coverage) if audit.coverage is not None else None,
            "confidence": round(audit.confidence, 2) if audit.confidence is not None else None,
            "confidence_label": _confidence_label(audit.confidence),
            "domain_scores": audit.domain_scores,
            "source_status": audit.source_status,
            "finding_counts": summarize_findings(audit.findings),
        }
    if has_evidence:
        data["business"] = (audit.evidence or {}).get("business")
        data["analysis"] = audit.ai_analysis
        data["performance"] = (audit.evidence or {}).get("performance")
        data["search_keywords"] = (audit.evidence or {}).get("search_keywords")
    return data


def findings_list(audit: GmbAudit, *, domain: str | None = None, outcome: str | None = None) -> list[dict]:
    has_evidence = evidence_available(audit)
    evidence = (audit.evidence or {}).get("findings", {}) if has_evidence else {}
    out = []
    for f in audit.findings or []:
        if domain and f["impact_area"] != domain:
            continue
        if outcome and f["outcome"] != outcome:
            continue
        ev = evidence.get(f["finding_id"])
        out.append({**f, "audit_id": str(audit.id), "evidence": ev})
    return out
