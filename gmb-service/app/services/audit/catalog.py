"""The versioned GMB audit check catalogue (CATALOG_VERSION in registry.py).

Order is the report order and fixes each check's finding id within an audit
(`F-001`...). Changing a rule's logic bumps its `rule_version`; adding or
removing checks bumps CATALOG_VERSION — old audits keep the versions they ran.
"""

from __future__ import annotations

import app.services.audit.checks  # noqa: F401  (registers every rule)
from app.services.audit.registry import CATALOG_VERSION, ENGINE_VERSION, CheckSpec, Domain, registered

_DOMAIN_ORDER = (
    Domain.RISK,
    Domain.PROFILE,
    Domain.CATEGORIES,
    Domain.SERVICES,
    Domain.REPUTATION,
    Domain.PHOTOS,
    Domain.POSTS,
    Domain.LOCAL_RELEVANCE,
    Domain.PERFORMANCE,
)

CATALOG: tuple[CheckSpec, ...] = tuple(
    sorted(registered(), key=lambda s: (_DOMAIN_ORDER.index(s.domain), s.check_id))
)
CATALOG_BY_ID = {s.check_id: s for s in CATALOG}

__all__ = ["CATALOG", "CATALOG_BY_ID", "CATALOG_VERSION", "ENGINE_VERSION"]


def catalog_as_dicts() -> list[dict]:
    """The catalogue's metadata (no rule functions) — for docs and tests."""
    return [
        {
            "check_id": s.check_id,
            "domain": s.domain.value,
            "area": s.area,
            "severity": s.severity.value,
            "title": s.title,
            "description": s.description,
            "rule": s.rule,
            "evidence_requirements": list(s.evidence_requirements),
            "recommendation": s.recommendation,
            "sources": [src.value for src in s.sources],
            "sendlo_action": s.sendlo_action,
            "measurability": s.measurability,
            "rule_version": s.rule_version,
        }
        for s in CATALOG
    ]
