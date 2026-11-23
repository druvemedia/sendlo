"""GMB-AUDIT-4: the content of a downloadable audit report, built ONLY from the stored audit row.

Historical source of truth = what was stored when the audit ran: scores, band, risk gate, coverage,
confidence, per-source status and findings are presented exactly as recorded — never recalculated with a
newer scoring engine, prompt or catalogue. Nothing here calls Google or an AI provider.

One deliberate exception keeps old reports honest: a stored AI narrative is re-checked against the CURRENT
deterministic validator (`sanitize_analysis`, e.g. the AUDIT-3.4 year-on-year rule). Statements that fail it
are WITHHELD (never rewritten, never regenerated) and the report says how many. If the narrative cannot
pass at all, it is omitted with a note. The narrative only exists while the evidence tier is retained.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.models.enums import ACTIVE_AUDIT_STATUSES
from app.models.gmb_audit import GmbAudit
from app.services.audit import ai as A
from app.services.audit.engine import Finding
from app.services.audit.registry import Domain, Outcome, Severity, visible_sendlo_action
from app.services.audit.scoring import score_audit

REPORTABLE_STATUSES = ("COMPLETED", "PARTIAL")


@dataclass
class ReportContent:
    audit: dict                       # `audit_dict(...)` of the stored row (result + evidence tiers as exposed)
    findings: list[dict]              # `findings_list(...)` of the stored row
    narrative: dict | None = None     # the stored analysis after the current-rules re-check, or None
    narrative_source: str | None = None   # "AI" | "TEMPLATE" (as stored)
    withheld_statements: int = 0      # statements removed by the current-rules re-check
    narrative_note: str | None = None # why the narrative is absent / partly withheld
    deterministic_sections: list[str] = field(default_factory=list)
    location_name: str | None = None  # name within its retention (evidence tier, else location Content) or None
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def is_reportable(audit: GmbAudit) -> bool:
    return audit.status in REPORTABLE_STATUSES and audit.status not in ACTIVE_AUDIT_STATUSES and audit.findings is not None


def _rebuild_findings(audit: GmbAudit) -> list[Finding]:
    """The stored findings as engine `Finding`s (evidence detail/values joined while retained) — used only as
    validation context for the stored narrative, never to re-derive results."""
    ev = (audit.evidence or {}).get("findings", {})
    out = []
    for r in audit.findings or []:
        e = ev.get(r["finding_id"]) or {}
        out.append(Finding(
            finding_id=r["finding_id"], check_id=r["check_id"], rule_version=r["rule_version"],
            outcome=Outcome(r["outcome"]), severity=Severity(r["severity"]), domain=Domain(r["impact_area"]),
            area=r["area"], title=r["title"], recommendation=r["recommendation"], confidence=r["confidence"],
            sources=r["source"], sendlo_action=visible_sendlo_action(r["sendlo_action"]),
            created_at=datetime.fromisoformat(r["created_at"]), detail=e.get("detail"), values=e.get("values") or {},
        ))
    return out


def recheck_narrative(audit: GmbAudit, analysis: dict | None) -> tuple[dict | None, int, str | None, list[str]]:
    """`(narrative, withheld, note, deterministic_sections)` for a stored analysis under the current rules."""
    if not analysis:
        return None, 0, ("The written analysis is no longer available: it is kept only while the audit's "
                         "Google evidence is retained."), []
    try:
        findings = _rebuild_findings(audit)
        # Grounding context only (numbers a statement may cite) — never shown; the report shows stored scores.
        score = score_audit(findings)
        stored = {k: analysis.get(k) for k in A.AUDIT_AI_SCHEMA["required"]}
        cleaned, dropped = A.sanitize_analysis(stored, findings=findings, score=score)
    except A.AnalysisRejected:
        return None, 0, ("The written analysis stored with this audit does not meet Sendlo's current accuracy "
                         "rules, so it is not included. The scores and findings below are unaffected."), []
    except (KeyError, TypeError, ValueError):
        return None, 0, "The written analysis stored with this audit could not be read, so it is not included.", []
    # Keep Sendlo's own labels from the stored analysis (risk cards / steps inserted from the checks).
    stored_cards = {(p.get("title"), tuple(p.get("finding_ids") or ())): p for p in analysis.get("top_priorities") or []}
    for p in cleaned.get("top_priorities") or []:
        src = stored_cards.get((p.get("title"), tuple(p.get("finding_ids") or ())))
        if src and src.get("deterministic") is True:
            p["deterministic"] = True
    stored_steps = {(s.get("action"), tuple(s.get("finding_ids") or ())) for s in analysis.get("thirty_day_plan") or []
                    if s.get("deterministic") is True}
    for s in cleaned.get("thirty_day_plan") or []:
        if (s.get("action"), tuple(s.get("finding_ids") or ())) in stored_steps:
            s["deterministic"] = True
    sections = sorted(set(analysis.get("deterministic_sections") or []) | set(cleaned.get("deterministic_sections") or []))
    note = None
    if dropped:
        n = len(dropped)
        note = (f"{n} statement{'s' if n != 1 else ''} from the original written analysis did not meet Sendlo's "
                f"current accuracy rules and {'were' if n != 1 else 'was'} left out.")
    return cleaned, len(dropped), note, sections


def build_report_content(audit: GmbAudit, *, audit_data: dict, findings: list[dict],
                         location_name: str | None = None) -> ReportContent:
    narrative, withheld, note, sections = recheck_narrative(audit, audit_data.get("analysis"))
    return ReportContent(audit=audit_data, findings=findings, narrative=narrative,
                         narrative_source=audit_data.get("analysis_source"), withheld_statements=withheld,
                         narrative_note=note, deterministic_sections=sections, location_name=location_name)
