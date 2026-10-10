"""Types + registry for the versioned audit check catalogue.

A check is a pure function `(AuditSnapshot) -> Result` registered with its full
metadata via `@check(...)`. The engine — not the check — handles missing
sources: if any source in `sources` is not usable, the check is not called and
its outcome is UNKNOWN. A check returns NA when it does not apply to this
profile and OBSERVED for a fact worth reporting that must not be scored (e.g.
"0 reviews" on an early-stage profile).
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass, field

from app.services.audit.snapshot import AuditSnapshot, Source

CATALOG_VERSION = "2026.10.2"
ENGINE_VERSION = "1.1.0"


class Outcome(str, enum.Enum):
    PASS = "PASS"
    PARTIAL = "PARTIAL"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"  # the data needed was not available this run
    NA = "NA"  # does not apply to this profile
    OBSERVED = "OBSERVED"  # reported, never scored

    @property
    def score(self) -> float | None:
        return {Outcome.PASS: 1.0, Outcome.PARTIAL: 0.5, Outcome.FAIL: 0.0}.get(self)


class Severity(str, enum.Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    INFO = "INFO"

    @property
    def weight(self) -> int:
        return {"CRITICAL": 8, "HIGH": 5, "MEDIUM": 3, "LOW": 1, "INFO": 0}[self.value]


class Domain(str, enum.Enum):
    PROFILE = "PROFILE"
    CATEGORIES = "CATEGORIES"
    SERVICES = "SERVICES"
    REPUTATION = "REPUTATION"
    PHOTOS = "PHOTOS"
    POSTS = "POSTS"
    LOCAL_RELEVANCE = "LOCAL_RELEVANCE"
    PERFORMANCE = "PERFORMANCE"
    RISK = "RISK"  # a gate, never a weighted domain


DOMAIN_WEIGHTS = {
    Domain.PROFILE: 20,
    Domain.CATEGORIES: 10,
    Domain.SERVICES: 10,
    Domain.REPUTATION: 20,
    Domain.PHOTOS: 10,
    Domain.POSTS: 10,
    Domain.LOCAL_RELEVANCE: 5,
    Domain.PERFORMANCE: 15,
}

DOMAIN_LABELS = {
    Domain.PROFILE: "Profile Health",
    Domain.CATEGORIES: "Categories",
    Domain.SERVICES: "Service Coverage",
    Domain.REPUTATION: "Reputation",
    Domain.PHOTOS: "Photos",
    Domain.POSTS: "Posts & Content",
    Domain.LOCAL_RELEVANCE: "Local Relevance",
    Domain.PERFORMANCE: "Performance",
    Domain.RISK: "Risk & Policy",
}


class ActionType(str, enum.Enum):
    SENDLO_AVAILABLE = "SENDLO_AVAILABLE"
    SENDLO_FUTURE = "SENDLO_FUTURE"
    OWNER_ACTION = "OWNER_ACTION"


#: Existing (or explicitly future) Sendlo capabilities a finding can point at.
#: Mapping only — a Sendlo feature being enabled never changes any outcome.
SENDLO_ACTIONS: dict[str, dict] = {
    "POST_CREATION": {"type": ActionType.SENDLO_AVAILABLE, "feature": "post_generation", "label": "Create a Google post with Sendlo"},
    "POST_SERIES": {"type": ActionType.SENDLO_AVAILABLE, "feature": "post_series", "label": "Set up a recurring post series"},
    "POST_IMAGES": {"type": ActionType.SENDLO_AVAILABLE, "feature": "post_images", "label": "Add images to posts with Sendlo"},
    "POST_CTA": {"type": ActionType.SENDLO_AVAILABLE, "feature": "post_cta", "label": "Add a call-to-action button to posts"},
    "REVIEW_REPLIES": {"type": ActionType.SENDLO_AVAILABLE, "feature": "review_reply_workflow", "label": "Reply to reviews with Sendlo"},
    "REVIEW_AUTOMATION": {"type": ActionType.SENDLO_AVAILABLE, "feature": "review_reply_automation", "label": "Automate replies to 4-5 star reviews"},
    "REVIEW_COLLECTOR": {"type": ActionType.SENDLO_AVAILABLE, "feature": "review_collector", "label": "Collect more reviews with Sendlo Review Collector"},
    "BUSINESS_CONTEXT": {"type": ActionType.SENDLO_AVAILABLE, "feature": "business_context", "label": "Update your Sendlo business details"},
    "OWNER_SERVICES": {"type": ActionType.SENDLO_AVAILABLE, "feature": "owner_services", "label": "Add your services to Sendlo"},
    "GOOGLE_SERVICES_WRITE": {"type": ActionType.SENDLO_FUTURE, "feature": "google_services_write", "label": "Publish services to Google from Sendlo (planned)"},
    "GOOGLE_PROFILE_WRITE": {"type": ActionType.SENDLO_FUTURE, "feature": "google_profile_write", "label": "Update profile details on Google from Sendlo (planned)"},
    "GOOGLE_MEDIA_WRITE": {"type": ActionType.SENDLO_FUTURE, "feature": "google_media_write", "label": "Upload photos to Google from Sendlo (planned)"},
}


@dataclass
class Result:
    outcome: Outcome
    detail: str | None = None  # human-readable, MAY contain Google values -> evidence tier
    values: dict = field(default_factory=dict)  # evidence values (Google-derived) -> evidence tier
    confidence: float = 1.0  # rule-level confidence (heuristics < 1)


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    domain: Domain
    area: str  # report sub-section: PROFILE, HOURS, ATTRIBUTES, ...
    severity: Severity
    title: str  # fixed Sendlo text (result tier — no Google values)
    description: str
    rule: str
    evidence_requirements: tuple[str, ...]
    recommendation: str  # fixed Sendlo text (result tier)
    sources: tuple[Source, ...]
    fn: Callable[[AuditSnapshot], Result]
    sendlo_action: str | None = None
    measurability: str = "DETERMINISTIC"  # or "HEURISTIC"
    rule_version: str = "1"


_REGISTRY: dict[str, CheckSpec] = {}


def check(
    check_id: str,
    *,
    domain: Domain,
    area: str,
    severity: Severity,
    title: str,
    description: str,
    rule: str,
    evidence: tuple[str, ...],
    recommendation: str,
    sources: tuple[Source, ...],
    sendlo_action: str | None = None,
    heuristic: bool = False,
    rule_version: str = "1",
):
    if sendlo_action is not None and sendlo_action not in SENDLO_ACTIONS:
        raise ValueError(f"{check_id}: unknown sendlo_action {sendlo_action}")

    def decorator(fn: Callable[[AuditSnapshot], Result]) -> Callable[[AuditSnapshot], Result]:
        if check_id in _REGISTRY:
            raise ValueError(f"duplicate check id {check_id}")
        _REGISTRY[check_id] = CheckSpec(
            check_id=check_id,
            domain=domain,
            area=area,
            severity=severity,
            title=title,
            description=description,
            rule=rule,
            evidence_requirements=evidence,
            recommendation=recommendation,
            sources=sources,
            fn=fn,
            sendlo_action=sendlo_action,
            measurability="HEURISTIC" if heuristic else "DETERMINISTIC",
            rule_version=rule_version,
        )
        return fn

    return decorator


def registered() -> list[CheckSpec]:
    return list(_REGISTRY.values())
