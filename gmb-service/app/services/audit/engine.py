"""Deterministic audit engine: runs the catalogue against one snapshot.

Pure (no I/O). The AI layer never feeds back into this: findings and scores
are fixed before AI runs. A check whose sources are not usable is not run —
UNKNOWN; a rule that raises is logged and recorded UNKNOWN too, so one bad
rule can never fail an audit.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.services.audit.catalog import CATALOG
from app.services.audit.registry import SENDLO_ACTIONS, CheckSpec, Domain, Outcome, Result, Severity
from app.services.audit.snapshot import SOURCE_LABELS, AuditSnapshot
from sendlo_shared.logging import get_logger

logger = get_logger("gmb-service.audit_engine")


@dataclass
class Finding:
    finding_id: str
    check_id: str
    rule_version: str
    outcome: Outcome
    severity: Severity
    domain: Domain
    area: str
    title: str
    recommendation: str
    confidence: float
    sources: list[str]
    sendlo_action: dict | None
    created_at: datetime
    # Evidence tier (Google-derived): cleared by the retention sweep.
    detail: str | None = None
    values: dict = field(default_factory=dict)

    def result_dict(self) -> dict:
        """Result tier: Sendlo-generated, no Google values."""
        return {
            "finding_id": self.finding_id,
            "check_id": self.check_id,
            "rule_version": self.rule_version,
            "outcome": self.outcome.value,
            "severity": self.severity.value,
            "impact_area": self.domain.value,
            "area": self.area,
            "title": self.title,
            "current_state": _current_state(self.outcome, self.title),
            "recommendation": self.recommendation,
            "confidence": round(self.confidence, 2),
            "source": self.sources,
            "sendlo_action": self.sendlo_action,
            "created_at": self.created_at.isoformat(),
        }

    def evidence_dict(self) -> dict:
        return {"detail": self.detail, "values": self.values}


def _current_state(outcome: Outcome, title: str) -> str:
    """Fixed, value-free status line (result tier)."""
    return {
        Outcome.PASS: f"Meets: {title}",
        Outcome.PARTIAL: f"Partly meets: {title}",
        Outcome.FAIL: f"Does not meet: {title}",
        Outcome.UNKNOWN: "Not evaluated: the data needed was not available in this audit",
        Outcome.NA: "Not applicable to this profile",
        Outcome.OBSERVED: "Observed (not scored)",
    }[outcome]


def _sendlo_action(spec: CheckSpec, outcome: Outcome) -> dict | None:
    if spec.sendlo_action is None or outcome not in (Outcome.FAIL, Outcome.PARTIAL, Outcome.OBSERVED):
        return None
    action = SENDLO_ACTIONS[spec.sendlo_action]
    return {"key": spec.sendlo_action, "type": action["type"].value, "feature": action["feature"], "label": action["label"]}


def run_checks(snap: AuditSnapshot, *, catalog: tuple[CheckSpec, ...] = CATALOG) -> list[Finding]:
    findings: list[Finding] = []
    for index, spec in enumerate(catalog, start=1):
        missing = [s for s in spec.sources if not snap.usable(s)]
        if missing:
            result = Result(Outcome.UNKNOWN, "Data unavailable: " + ", ".join(SOURCE_LABELS[s] for s in missing),
                            {"missing_sources": [s.value for s in missing]}, confidence=0.0)
        else:
            try:
                result = spec.fn(snap)
            except Exception:  # noqa: BLE001 - one bad rule must never fail the audit
                logger.exception("gmb_audit.rule_error", extra={"check_id": spec.check_id})
                result = Result(Outcome.UNKNOWN, "This check could not be evaluated", {"rule_error": True}, confidence=0.0)
        source_conf = min((snap.sources[s].confidence for s in spec.sources if s in snap.sources), default=1.0)
        findings.append(
            Finding(
                finding_id=f"F-{index:03d}",
                check_id=spec.check_id,
                rule_version=spec.rule_version,
                outcome=result.outcome,
                severity=spec.severity,
                domain=spec.domain,
                area=spec.area,
                title=spec.title,
                recommendation=spec.recommendation,
                confidence=max(0.0, min(1.0, result.confidence * source_conf)) if result.outcome != Outcome.UNKNOWN else 0.0,
                sources=[SOURCE_LABELS[s] for s in spec.sources],
                sendlo_action=_sendlo_action(spec, result.outcome),
                created_at=snap.as_of,
                detail=result.detail,
                values=result.values,
            )
        )
    return findings
