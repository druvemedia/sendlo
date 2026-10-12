"""Category (CAT) and Service Coverage (SVC) rules.

"Missing services" are never invented: the only candidate services are the
ones Google's own category catalogue lists for the profile's categories
(`categories.batchGet` serviceTypes) or the owner entered in Sendlo."""

from __future__ import annotations

from app.services.audit.checks._util import STUFFING_WORDS, contains_phrase, na, norm, pct, words
from app.services.audit.registry import Domain, Outcome, Result, Severity, check
from app.services.audit.snapshot import AuditSnapshot, Source

P = (Source.PROFILE,)
PC = (Source.PROFILE, Source.CATEGORIES)


# --------------------------------------------------------------- CATEGORIES
@check("CAT_001", domain=Domain.CATEGORIES, area="CATEGORIES", severity=Severity.CRITICAL, title="Primary category is set",
       description="The primary category is the main signal of what the business is.", rule="categories.primaryCategory present",
       evidence=("primary_category",), recommendation="Choose the primary category that best describes your business.", sources=P)
def cat_001(snap: AuditSnapshot) -> Result:
    c = snap.profile.primary_category
    return Result(Outcome.PASS if c else Outcome.FAIL, f"Primary category: {c.display_name or c.name}" if c else "No primary category",
                  {"primary_category": (c.display_name or c.name) if c else None})


@check("CAT_002", domain=Domain.CATEGORIES, area="CATEGORIES", severity=Severity.MEDIUM, title="Additional categories are used",
       description="Additional categories describe other things the business genuinely offers.", rule="PASS >= 1 additional category",
       evidence=("additional_categories",), recommendation="Add additional categories that accurately describe other parts of your business — only ones that genuinely apply.", sources=P)
def cat_002(snap: AuditSnapshot) -> Result:
    extra = [c.display_name or c.name for c in snap.profile.additional_categories]
    return Result(Outcome.PASS if extra else Outcome.FAIL, f"{len(extra)} additional categories", {"additional_categories": extra})


@check("CAT_003", domain=Domain.CATEGORIES, area="CATEGORIES", severity=Severity.LOW, title="No duplicated categories",
       description="Additional categories should not repeat the primary category or each other.", rule="no duplicate category ids",
       evidence=("duplicates",), recommendation="Remove duplicated categories.", sources=P)
def cat_003(snap: AuditSnapshot) -> Result:
    if not snap.profile.additional_categories:
        return na()
    ids = [c.name for c in snap.profile.additional_categories]
    primary = snap.profile.primary_category.name if snap.profile.primary_category else None
    dupes = len(ids) - len(set(ids)) + (1 if primary in ids else 0)
    return Result(Outcome.PASS if not dupes else Outcome.FAIL, f"{dupes} duplicated categories", {"duplicates": dupes})


@check("CAT_004", domain=Domain.CATEGORIES, area="CATEGORIES", severity=Severity.MEDIUM, title="Category matches how you describe the business in Sendlo",
       description="The Google category agrees with the business category set in Sendlo.",
       rule="any word of the Sendlo category appears in the Google primary/additional category names",
       evidence=("google_categories", "sendlo_category"), recommendation="Check that your Google category reflects what you actually do; update Sendlo if it is the one that is out of date.",
       sources=(Source.PROFILE, Source.SENDLO_CONFIG), sendlo_action="BUSINESS_CONTEXT", heuristic=True)
def cat_004(snap: AuditSnapshot) -> Result:
    s = snap.sendlo.category
    cats = [c.display_name for c in [snap.profile.primary_category, *snap.profile.additional_categories] if c and c.display_name]
    if not s or not cats:
        return na()
    s_words = {w for w in words(s) if len(w) > 3}
    hit = any(s_words & set(words(c)) for c in cats)
    return Result(Outcome.PASS if hit else Outcome.PARTIAL, "Your Sendlo business type shares a word with one of your Google categories" if hit else "Your Sendlo business type shares no words with your Google categories",
                  {"google_categories": cats, "sendlo_category": s}, confidence=0.6)


@check("CAT_005", domain=Domain.CATEGORIES, area="CATEGORIES", severity=Severity.MEDIUM, title="Structured services belong to your categories",
       description="Structured services should come from your own categories' service list.",
       rule="every structured serviceTypeId is in the categories' serviceTypes", evidence=("foreign_service_types",),
       recommendation="Review services that do not belong to your current categories.", sources=PC)
def cat_005(snap: AuditSnapshot) -> Result:
    structured = [s for s in snap.profile.services if s.kind == "structured"]
    if not structured or not snap.catalog.service_types:
        return na()
    foreign = sum(1 for s in structured if s.service_type_id not in snap.catalog.service_types)
    return Result(Outcome.PASS if not foreign else Outcome.PARTIAL, f"{foreign} services picked from Google's list don't belong to your categories",
                  {"foreign_service_types": foreign})


# ----------------------------------------------------------------- SERVICES
def _names(snap: AuditSnapshot) -> list[str]:
    return [s.name for s in snap.profile.services if s.name]


@check("SVC_001", domain=Domain.SERVICES, area="SERVICES", severity=Severity.HIGH, title="Services are listed",
       description="Services tell customers (and Google) what you offer.", rule=">= 1 service item", evidence=("service_count",),
       recommendation="Add the services you offer to your Google profile.", sources=P, sendlo_action="GOOGLE_SERVICES_WRITE")
def svc_001(snap: AuditSnapshot) -> Result:
    n = len(snap.profile.services)
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} services listed", {"service_count": n})


@check("SVC_002", domain=Domain.SERVICES, area="SERVICES", severity=Severity.MEDIUM, title="Enough services are listed",
       description="A fuller service list covers more of what customers look for.", rule="PASS >= 5; PARTIAL 1-4",
       evidence=("service_count",), recommendation="List every service you offer, not only the main one.", sources=P, sendlo_action="GOOGLE_SERVICES_WRITE")
def svc_002(snap: AuditSnapshot) -> Result:
    n = len(snap.profile.services)
    if not n:
        return na("No services (see SVC_001)")
    return Result(Outcome.PASS if n >= 5 else Outcome.PARTIAL, f"{n} services listed", {"service_count": n})


@check("SVC_003", domain=Domain.SERVICES, area="SERVICES", severity=Severity.HIGH, title="Coverage of your category's standard services",
       description="Share of the services Google lists for your categories that appear on the profile.",
       rule="PASS >= 50%; PARTIAL 20-49%; FAIL < 20% (by serviceTypeId or exact name)",
       evidence=("covered", "catalogue_size", "coverage_pct", "missing_examples"),
       recommendation="Add the standard services from your category that you actually offer.", sources=PC, sendlo_action="GOOGLE_SERVICES_WRITE")
def svc_003(snap: AuditSnapshot) -> Result:
    catalogue = snap.catalog.service_types
    if not catalogue:
        return na("Google lists no standard services for these categories")
    present_ids = {s.service_type_id for s in snap.profile.services if s.service_type_id}
    present_names = {norm(n) for n in _names(snap)}
    covered = [tid for tid, name in catalogue.items() if tid in present_ids or norm(name) in present_names]
    c = pct(len(covered), len(catalogue))
    missing = [name for tid, name in catalogue.items() if tid not in covered][:8]
    outcome = Outcome.PASS if c >= 50 else Outcome.PARTIAL if c >= 20 else Outcome.FAIL
    return Result(outcome, f"{len(covered)} of {len(catalogue)} standard services listed ({c}%)",
                  {"covered": len(covered), "catalogue_size": len(catalogue), "coverage_pct": c, "missing_examples": missing})


@check("SVC_004", domain=Domain.SERVICES, area="SERVICES", severity=Severity.MEDIUM, title="Services have descriptions",
       description="Descriptions explain each service.", rule="PASS >= 80% described; PARTIAL 30-79%; FAIL < 30%",
       evidence=("described", "service_count"), recommendation="Add a short description to each service.", sources=P, sendlo_action="GOOGLE_SERVICES_WRITE")
def svc_004(snap: AuditSnapshot) -> Result:
    services = snap.profile.services
    if not services:
        return na()
    described = sum(1 for s in services if s.description)
    c = pct(described, len(services))
    outcome = Outcome.PASS if c >= 80 else Outcome.PARTIAL if c >= 30 else Outcome.FAIL
    return Result(outcome, f"{described} of {len(services)} services have a description", {"described": described, "service_count": len(services)})


@check("SVC_005", domain=Domain.SERVICES, area="SERVICES", severity=Severity.LOW, title="Service descriptions are informative",
       description="Very short descriptions add little.", rule="described services have >= 40 characters",
       evidence=("short_descriptions",), recommendation="Expand short service descriptions.", sources=P)
def svc_005(snap: AuditSnapshot) -> Result:
    described = [s for s in snap.profile.services if s.description]
    if not described:
        return na()
    short = sum(1 for s in described if len(s.description) < 40)
    return Result(Outcome.PASS if not short else Outcome.PARTIAL, f"{short} of {len(described)} descriptions under 40 characters", {"short_descriptions": short})


@check("SVC_006", domain=Domain.SERVICES, area="SERVICES", severity=Severity.LOW, title="No duplicate services",
       description="The same service listed twice.", rule="normalized service names are unique", evidence=("duplicates",),
       recommendation="Remove duplicate services.", sources=P)
def svc_006(snap: AuditSnapshot) -> Result:
    names = [norm(n) for n in _names(snap)]
    if not names:
        return na()
    dupes = len(names) - len(set(names))
    return Result(Outcome.PASS if not dupes else Outcome.FAIL, f"{dupes} duplicate services", {"duplicates": dupes})


@check("SVC_007", domain=Domain.SERVICES, area="SERVICES", severity=Severity.LOW, title="Service names are plain",
       description="Service names stuffed with places or promotional words.", rule="no service name contains the locality or promotional words",
       evidence=("stuffed_names",), recommendation="Name services plainly; avoid adding place names or words like 'best'.", sources=P, heuristic=True)
def svc_007(snap: AuditSnapshot) -> Result:
    names = _names(snap)
    if not names:
        return na()
    locality = snap.profile.locality
    stuffed = [n for n in names if (locality and contains_phrase(n, locality)) or any(contains_phrase(n, w) or (w.startswith("#") and w in n) for w in STUFFING_WORDS)]
    return Result(Outcome.PASS if not stuffed else Outcome.PARTIAL, f"{len(stuffed)} service names include extra place or sales words", {"stuffed_names": stuffed[:5]}, confidence=0.7)


@check("SVC_008", domain=Domain.SERVICES, area="SERVICES", severity=Severity.MEDIUM, title="Services you entered in Sendlo are on Google",
       description="Services you told Sendlo you offer but that are not on the Google profile.",
       rule="each active Sendlo owner service name appears among the Google service names", evidence=("missing_on_google",),
       recommendation="Add the services you listed in Sendlo to your Google profile.", sources=(Source.PROFILE, Source.SENDLO_CONFIG), sendlo_action="GOOGLE_SERVICES_WRITE")
def svc_008(snap: AuditSnapshot) -> Result:
    owner = snap.sendlo.owner_services
    if not owner:
        return na("No services entered in Sendlo")
    google = {norm(n) for n in _names(snap)}
    missing = [o for o in owner if norm(o) not in google]
    outcome = Outcome.PASS if not missing else Outcome.PARTIAL if len(missing) < len(owner) else Outcome.FAIL
    return Result(outcome, f"{len(missing)} of {len(owner)} Sendlo services are not on Google", {"missing_on_google": missing[:10]})


@check("SVC_009", domain=Domain.SERVICES, area="SERVICES", severity=Severity.LOW, title="Services mentioned in the description are listed",
       description="Standard services of your category that your description mentions but the service list lacks.",
       rule="no category-catalogue service name appears in the description while missing from the services",
       evidence=("mentioned_not_listed",), recommendation="List the services you already mention in your description.",
       sources=PC, sendlo_action="GOOGLE_SERVICES_WRITE", heuristic=True)
def svc_009(snap: AuditSnapshot) -> Result:
    d = snap.profile.description
    if not d or not snap.catalog.service_types:
        return na()
    present_ids = {s.service_type_id for s in snap.profile.services if s.service_type_id}
    present_names = {norm(n) for n in _names(snap)}
    gaps = [name for tid, name in snap.catalog.service_types.items()
            if contains_phrase(d, name) and tid not in present_ids and norm(name) not in present_names]
    return Result(Outcome.PASS if not gaps else Outcome.PARTIAL, f"{len(gaps)} services mentioned but not listed", {"mentioned_not_listed": gaps[:8]}, confidence=0.7)


@check("SVC_010", domain=Domain.SERVICES, area="SERVICES", severity=Severity.LOW, title="Prices are shown on services",
       description="Prices help customers decide.", rule=">= 1 service has a price", evidence=("priced",),
       recommendation="Add prices (or price ranges) to services where that is appropriate.", sources=P)
def svc_010(snap: AuditSnapshot) -> Result:
    services = snap.profile.services
    if not services:
        return na()
    priced = sum(1 for s in services if s.has_price)
    return Result(Outcome.PASS if priced else Outcome.PARTIAL, f"{priced} of {len(services)} services show a price", {"priced": priced})
