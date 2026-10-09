"""Scoring (pure). Implements the GMB-AUDIT-0 model exactly:

  outcome   PASS 1 · PARTIAL 0.5 · FAIL 0 · UNKNOWN/NA/OBSERVED excluded
  severity  CRITICAL 8 · HIGH 5 · MEDIUM 3 · LOW 1 · INFO 0
  domain    100 * sum(w*r) / sum(w over evaluated checks)
  coverage  sum(w evaluated) / sum(w applicable), applicable = evaluated + UNKNOWN
            < 60% -> INSUFFICIENT_DATA (no number; missing data is never a zero)
  overall   domain-weighted mean of SCORED domains, weights re-normalised;
            < 50% of the domain weight available -> INSUFFICIENT_DATA
  risk      a gate, not a domain: a FAILED critical risk check caps the overall
            score at 40 (ACTION_REQUIRED); a FAILED high risk check caps it at 70.

None of this is a ranking. The score describes profile health/completeness and
observed performance against the business's own history.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.services.audit.engine import Finding
from app.services.audit.registry import DOMAIN_LABELS, DOMAIN_WEIGHTS, Domain, Outcome, Severity

MIN_DOMAIN_COVERAGE = 0.6
MIN_OVERALL_AVAILABLE_WEIGHT = 0.5
CRITICAL_CAP = 40
HIGH_CAP = 70

_EVALUATED = (Outcome.PASS, Outcome.PARTIAL, Outcome.FAIL)


@dataclass
class DomainScore:
    domain: Domain
    status: str  # SCORED | INSUFFICIENT_DATA
    score: int | None
    coverage: float
    confidence: float
    counts: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "domain": self.domain.value,
            "label": DOMAIN_LABELS[self.domain],
            "weight": DOMAIN_WEIGHTS.get(self.domain, 0),
            "status": self.status,
            "score": self.score,
            "coverage": round(self.coverage, 2),
            "confidence": round(self.confidence, 2),
            "counts": self.counts,
        }


@dataclass
class AuditScore:
    overall_score: int | None
    overall_band: str
    risk_gate: str  # NONE | HIGH | CRITICAL
    risk_findings: list[str]
    coverage: float
    confidence: float
    confidence_label: str
    domains: list[DomainScore]

    def domain_scores_dict(self) -> dict:
        out = {d.domain.value: d.as_dict() for d in self.domains}
        out["RISK"] = {
            "domain": "RISK",
            "label": DOMAIN_LABELS[Domain.RISK],
            "weight": 0,
            "status": "GATE",
            "gate": self.risk_gate,
            "failed_checks": self.risk_findings,
        }
        return out


def _domain_score(domain: Domain, findings: list[Finding]) -> DomainScore:
    counts = {o.value: 0 for o in Outcome}
    for f in findings:
        counts[f.outcome.value] += 1
    scored = [f for f in findings if f.severity.weight > 0]
    evaluated = [f for f in scored if f.outcome in _EVALUATED]
    applicable_w = sum(f.severity.weight for f in scored if f.outcome in _EVALUATED or f.outcome == Outcome.UNKNOWN)
    evaluated_w = sum(f.severity.weight for f in evaluated)
    coverage = evaluated_w / applicable_w if applicable_w else 0.0
    if not evaluated_w or coverage < MIN_DOMAIN_COVERAGE:
        return DomainScore(domain, "INSUFFICIENT_DATA", None, coverage, 0.0, counts)
    raw = sum(f.severity.weight * f.outcome.score for f in evaluated) / evaluated_w
    rule_conf = sum(f.severity.weight * f.confidence for f in evaluated) / evaluated_w
    return DomainScore(domain, "SCORED", round(100 * raw), coverage, coverage * rule_conf, counts)


def _band(score: int) -> str:
    if score >= 85:
        return "EXCELLENT"
    if score >= 70:
        return "GOOD"
    if score >= 50:
        return "NEEDS_ATTENTION"
    return "POOR"


def _confidence_label(value: float) -> str:
    return "HIGH" if value >= 0.8 else "MEDIUM" if value >= 0.6 else "LOW"


def score_audit(findings: list[Finding]) -> AuditScore:
    domains = [_domain_score(d, [f for f in findings if f.domain == d]) for d in DOMAIN_WEIGHTS]

    risk_failed = [f for f in findings if f.domain == Domain.RISK and f.outcome == Outcome.FAIL]
    if any(f.severity == Severity.CRITICAL for f in risk_failed):
        gate = "CRITICAL"
    elif any(f.severity == Severity.HIGH for f in risk_failed):
        gate = "HIGH"
    else:
        gate = "NONE"

    scored = [d for d in domains if d.status == "SCORED"]
    available_w = sum(DOMAIN_WEIGHTS[d.domain] for d in scored)
    total_w = sum(DOMAIN_WEIGHTS.values())

    # Audit coverage: share of all applicable weighted checks actually evaluated.
    non_risk = [f for f in findings if f.domain != Domain.RISK and f.severity.weight > 0]
    applicable = sum(f.severity.weight for f in non_risk if f.outcome in _EVALUATED or f.outcome == Outcome.UNKNOWN)
    evaluated = sum(f.severity.weight for f in non_risk if f.outcome in _EVALUATED)
    coverage = evaluated / applicable if applicable else 0.0

    if not scored or available_w / total_w < MIN_OVERALL_AVAILABLE_WEIGHT:
        return AuditScore(None, "INSUFFICIENT_DATA", gate, [f.check_id for f in risk_failed], coverage, 0.0, "LOW", domains)

    overall = sum(DOMAIN_WEIGHTS[d.domain] * d.score for d in scored) / available_w
    confidence = sum(DOMAIN_WEIGHTS[d.domain] * d.confidence for d in scored) / total_w
    overall_score = round(overall)
    if gate == "CRITICAL":
        overall_score = min(overall_score, CRITICAL_CAP)
    elif gate == "HIGH":
        overall_score = min(overall_score, HIGH_CAP)
    band = "ACTION_REQUIRED" if gate == "CRITICAL" else _band(overall_score)
    return AuditScore(overall_score, band, gate, [f.check_id for f in risk_failed], coverage, confidence,
                      _confidence_label(confidence), domains)
