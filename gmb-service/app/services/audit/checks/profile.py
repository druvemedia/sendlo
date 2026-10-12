"""Profile Health rules: business information (PRF), hours (HRS) and
attributes (ATT). All read `snap.profile` / `snap.attributes` only."""

from __future__ import annotations

from datetime import timedelta

from app.services.audit.checks._util import (
    PROMO_WORDS,
    SOCIAL_HOSTS,
    contains_phrase,
    digits,
    has_contact_details,
    host,
    na,
    norm,
    observed,
    open_status_words,
    pct,
)
from app.services.audit.registry import Domain, Outcome, Result, Severity, check
from app.services.audit.snapshot import AuditSnapshot, Source

P = (Source.PROFILE,)
_D = Domain.PROFILE
_DESC_MAX = 750
_PROFILE_WRITE = "GOOGLE_PROFILE_WRITE"


def _service_area_only(snap: AuditSnapshot) -> bool:
    return snap.profile.service_area_type == "CUSTOMER_LOCATION_ONLY" and not snap.profile.has_storefront_address


# ------------------------------------------------------------------ PROFILE
@check("PRF_001", domain=_D, area="PROFILE", severity=Severity.CRITICAL, title="Business name is set",
       description="The profile shows a business name.", rule="title is non-empty",
       evidence=("title",), recommendation="Add your real-world business name to your Google profile.", sources=P)
def prf_001(snap: AuditSnapshot) -> Result:
    title = snap.profile.title
    return Result(Outcome.PASS if title else Outcome.FAIL, f"Business name: {title}" if title else "No business name", {"title": title})


@check("PRF_002", domain=_D, area="PROFILE", severity=Severity.HIGH, title="Business description is present",
       description="Customers can read what the business does.", rule="profile.description is non-empty",
       evidence=("description_length",), recommendation="Write a business description that explains what you offer and where.",
       sources=P, sendlo_action=_PROFILE_WRITE)
def prf_002(snap: AuditSnapshot) -> Result:
    d = snap.profile.description
    return Result(Outcome.PASS if d else Outcome.FAIL, f"Description has {len(d)} characters" if d else "No business description", {"description_length": len(d or "")})


@check("PRF_003", domain=_D, area="PROFILE", severity=Severity.MEDIUM, title="Description uses enough of the space available",
       description="Google allows up to 750 characters.", rule="PASS >= 250 chars; PARTIAL 100-249; FAIL < 100",
       evidence=("description_length",), recommendation="Expand your description to at least 250 characters covering services, location and what makes you different.",
       sources=P, sendlo_action=_PROFILE_WRITE)
def prf_003(snap: AuditSnapshot) -> Result:
    d = snap.profile.description
    if not d:
        return na("No description (see PRF_002)")
    n = len(d)
    outcome = Outcome.PASS if n >= 250 else Outcome.PARTIAL if n >= 100 else Outcome.FAIL
    return Result(outcome, f"Description length {n} of {_DESC_MAX} characters", {"description_length": n, "limit": _DESC_MAX})


@check("PRF_004", domain=_D, area="PROFILE", severity=Severity.MEDIUM, title="Description contains no links or contact details",
       description="Google's guidelines do not allow URLs, phone numbers or email addresses in the description.",
       rule="no URL, email or phone pattern in description", evidence=("contact_details_found",),
       recommendation="Remove links, phone numbers and email addresses from the description; use the dedicated profile fields instead.", sources=P)
def prf_004(snap: AuditSnapshot) -> Result:
    d = snap.profile.description
    if not d:
        return na()
    found = has_contact_details(d)
    return Result(Outcome.FAIL if found else Outcome.PASS, "Description contains a link or contact detail" if found else "No contact details in description", {"contact_details_found": found})


@check("PRF_005", domain=_D, area="PROFILE", severity=Severity.LOW, title="Description avoids promotional wording",
       description="Superlatives, prices and all-caps text read as advertising.", rule="no promotional terms; < 30% capitalised letters",
       evidence=("promotional_terms", "caps_ratio"), recommendation="Describe the business factually instead of using promotional claims.",
       sources=P, heuristic=True)
def prf_005(snap: AuditSnapshot) -> Result:
    d = snap.profile.description
    if not d:
        return na()
    terms = [w for w in PROMO_WORDS if contains_phrase(d, w) or (w.startswith("#") and w in d.lower())]
    letters = [c for c in d if c.isalpha()]
    caps = round(100 * sum(c.isupper() for c in letters) / len(letters)) if letters else 0
    bad = bool(terms) or caps >= 30
    return Result(Outcome.PARTIAL if bad else Outcome.PASS, f"Sales words found: {', '.join(terms) or 'none'}; {caps}% of letters in capitals",
                  {"promotional_terms": terms, "caps_ratio": caps}, confidence=0.7)


@check("PRF_006", domain=_D, area="PROFILE", severity=Severity.HIGH, title="Primary phone number is set",
       description="Customers can call directly from the profile.", rule="phoneNumbers.primaryPhone is non-empty",
       evidence=("has_primary_phone",), recommendation="Add a primary phone number to your Google profile.", sources=P)
def prf_006(snap: AuditSnapshot) -> Result:
    ok = bool(snap.profile.primary_phone)
    return Result(Outcome.PASS if ok else Outcome.FAIL, "Main phone number listed" if ok else "No main phone number", {"has_primary_phone": ok})


@check("PRF_007", domain=_D, area="PROFILE", severity=Severity.MEDIUM, title="Phone number looks valid",
       description="A phone number with 7-15 digits.", rule="digit count between 7 and 15", evidence=("digit_count",),
       recommendation="Check that the phone number on your profile is complete and correct.", sources=P)
def prf_007(snap: AuditSnapshot) -> Result:
    if not snap.profile.primary_phone:
        return na()
    n = len(digits(snap.profile.primary_phone))
    return Result(Outcome.PASS if 7 <= n <= 15 else Outcome.FAIL, f"Phone has {n} digits", {"digit_count": n})


@check("PRF_008", domain=_D, area="PROFILE", severity=Severity.HIGH, title="Website is set",
       description="Customers can visit the business website from the profile.", rule="websiteUri is non-empty",
       evidence=("has_website",), recommendation="Add your website to your Google profile.", sources=P)
def prf_008(snap: AuditSnapshot) -> Result:
    ok = bool(snap.profile.website)
    return Result(Outcome.PASS if ok else Outcome.FAIL, "Website listed" if ok else "No website", {"has_website": ok})


@check("PRF_009", domain=_D, area="PROFILE", severity=Severity.MEDIUM, title="Website link uses HTTPS",
       description="Secure links avoid browser warnings.", rule="websiteUri starts with https://", evidence=("https",),
       recommendation="Link to the https:// version of your website.", sources=P)
def prf_009(snap: AuditSnapshot) -> Result:
    w = snap.profile.website
    if not w:
        return na()
    ok = w.lower().startswith("https://")
    return Result(Outcome.PASS if ok else Outcome.FAIL, "Your website link is secure (https)" if ok else "Your website link isn't secure (no https)", {"https": ok})


@check("PRF_010", domain=_D, area="PROFILE", severity=Severity.LOW, title="Website is the business's own site",
       description="A social profile or link-in-bio page is weaker than an owned website.",
       rule="website host is not a social/link-in-bio host", evidence=("website_host",),
       recommendation="If you have your own website, link to it instead of a social profile.", sources=P)
def prf_010(snap: AuditSnapshot) -> Result:
    h = host(snap.profile.website)
    if not h:
        return na()
    social = any(h == s or h.endswith("." + s) for s in SOCIAL_HOSTS)
    return Result(Outcome.PARTIAL if social else Outcome.PASS, f"Your website: {h}", {"website_host": h, "social_or_link_page": social})


@check("PRF_011", domain=_D, area="PROFILE", severity=Severity.CRITICAL, title="Address or service area is defined",
       description="Google needs to know where the business is or where it serves.",
       rule="storefront address present OR service area places present", evidence=("has_address", "service_area_places"),
       recommendation="Add your business address, or the areas you serve if you visit customers.", sources=P)
def prf_011(snap: AuditSnapshot) -> Result:
    p = snap.profile
    ok = p.has_storefront_address or p.service_area_places > 0
    return Result(Outcome.PASS if ok else Outcome.FAIL, "Your location is set" if ok else "Neither an address nor a service area is set",
                  {"has_address": p.has_storefront_address, "service_area_places": p.service_area_places})


@check("PRF_012", domain=_D, area="PROFILE", severity=Severity.MEDIUM, title="Address is complete",
       description="Street, locality, region and postal code are all present.",
       rule="PASS all of addressLines, locality, administrativeArea, postalCode; PARTIAL if one missing",
       evidence=("missing_address_parts",), recommendation="Complete every part of your address on Google.", sources=P)
def prf_012(snap: AuditSnapshot) -> Result:
    p = snap.profile
    if not p.has_storefront_address:
        return na("No storefront address")
    missing = [k for k, v in (("street", p.address_lines), ("locality", p.locality),
                               ("region", p.administrative_area), ("postal_code", p.postal_code)) if not v]
    outcome = Outcome.PASS if not missing else Outcome.PARTIAL if len(missing) == 1 else Outcome.FAIL
    return Result(outcome, f"Missing address parts: {', '.join(missing) or 'none'}", {"missing_address_parts": missing})


@check("PRF_013", domain=_D, area="PROFILE", severity=Severity.HIGH, title="Service-area business lists the areas it serves",
       description="Businesses that visit customers should list their service areas.",
       rule="service-area-only business has >= 1 place", evidence=("service_area_places",),
       recommendation="List the towns or areas you serve.", sources=P)
def prf_013(snap: AuditSnapshot) -> Result:
    if not snap.profile.service_area_type:
        return na("Your profile isn't set up as a business that visits customers")
    n = snap.profile.service_area_places
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} service areas listed", {"service_area_places": n})


@check("PRF_014", domain=_D, area="PROFILE", severity=Severity.LOW, title="Service area is focused",
       description="Very broad service areas are hard to justify to customers.", rule="PASS <= 20 places; PARTIAL above",
       evidence=("service_area_places",), recommendation="Keep the service area to places you genuinely serve.", sources=P, heuristic=True)
def prf_014(snap: AuditSnapshot) -> Result:
    n = snap.profile.service_area_places
    if not n:
        return na()
    return Result(Outcome.PASS if n <= 20 else Outcome.PARTIAL, f"{n} service areas listed", {"service_area_places": n}, confidence=0.7)


@check("PRF_015", domain=_D, area="PROFILE", severity=Severity.LOW, title="Opening date is set",
       description="The date the business opened.", rule="openInfo.openingDate present", evidence=("opening_date",),
       recommendation="Add the date your business opened.", sources=P)
def prf_015(snap: AuditSnapshot) -> Result:
    d = snap.profile.opening_date
    if d and d > snap.as_of.date():
        return observed(f"Opening date is in the future ({d.isoformat()}), so the business hasn't opened yet", opening_date=d.isoformat())
    return Result(Outcome.PASS if d else Outcome.FAIL, f"Opening date: {d.isoformat()}" if d else "No opening date",
                  {"opening_date": d.isoformat() if d else None})


@check("PRF_016", domain=_D, area="PROFILE", severity=Severity.LOW, title="Profile language matches your Sendlo settings",
       description="Consistency between the Google profile language and the language Sendlo writes in.",
       rule="profile languageCode prefix == Sendlo context language prefix", evidence=("profile_language", "sendlo_language"),
       recommendation="Make sure Sendlo is set to the same language as your Google profile.",
       sources=(Source.PROFILE, Source.SENDLO_CONFIG), sendlo_action="BUSINESS_CONTEXT")
def prf_016(snap: AuditSnapshot) -> Result:
    g, s = snap.profile.language_code, snap.sendlo.language
    if not g or not s:
        return na()
    ok = g.split("-")[0].lower() == s.split("-")[0].lower()
    return Result(Outcome.PASS if ok else Outcome.PARTIAL, f"Google profile language {g}, Sendlo language {s}",
                  {"profile_language": g, "sendlo_language": s})


@check("PRF_017", domain=_D, area="PROFILE", severity=Severity.LOW, title="Business name matches your Sendlo settings",
       description="Consistency between the Google name and the name Sendlo uses in content.",
       rule="normalized names equal, or one contains the other", evidence=("names_match",),
       recommendation="Use the same business name in Sendlo as on Google.",
       sources=(Source.PROFILE, Source.SENDLO_CONFIG), sendlo_action="BUSINESS_CONTEXT", heuristic=True)
def prf_017(snap: AuditSnapshot) -> Result:
    g, s = norm(snap.profile.title), norm(snap.sendlo.business_name)
    if not g or not s:
        return na()
    ok = g == s or g in s or s in g
    return Result(Outcome.PASS if ok else Outcome.PARTIAL, "Names match" if ok else "Sendlo name differs from the Google name",
                  {"names_match": ok}, confidence=0.8)


# -------------------------------------------------------------------- HOURS
_DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def _span(period) -> int:
    """Open minutes, handling closes after midnight / on a later day."""
    if period.open_day not in _DAYS or period.close_day not in _DAYS:
        return -1
    start = _DAYS.index(period.open_day) * 1440 + period.open_minutes
    end = _DAYS.index(period.close_day) * 1440 + period.close_minutes
    if end <= start:
        end += 7 * 1440
    return end - start


@check("HRS_001", domain=_D, area="HOURS", severity=Severity.HIGH, title="Opening hours are set",
       description="Customers can see when the business is open.", rule="regularHours has >= 1 period (NA when permanently closed)",
       evidence=("period_count", "days_open"), recommendation="Add your regular opening hours.", sources=P)
def hrs_001(snap: AuditSnapshot) -> Result:
    if snap.profile.open_status == "CLOSED_PERMANENTLY":
        return na("Permanently closed")
    periods = snap.profile.regular_periods
    days = sorted({p.open_day for p in periods}, key=lambda d: _DAYS.index(d) if d in _DAYS else 9)
    return Result(Outcome.PASS if periods else Outcome.FAIL, f"Open {len(days)} days a week" if periods else "No opening hours",
                  {"period_count": len(periods), "days_open": days})


@check("HRS_002", domain=_D, area="HOURS", severity=Severity.MEDIUM, title="Opening hours are well-formed",
       description="No invalid, zero-length or overlapping periods.", rule="every period valid, non-zero length, no overlaps",
       evidence=("invalid_periods", "overlapping_pairs"), recommendation="Fix the opening hours so each day has valid, non-overlapping times.", sources=P)
def hrs_002(snap: AuditSnapshot) -> Result:
    periods = snap.profile.regular_periods
    if not periods:
        return na()
    invalid = sum(1 for p in periods if _span(p) <= 0 or p.open_minutes > 1440 or p.close_minutes > 1440)
    spans = []
    for p in periods:
        s = _span(p)
        if s > 0:
            start = _DAYS.index(p.open_day) * 1440 + p.open_minutes
            spans.append((start, start + s))
    spans.sort()
    overlaps = sum(1 for a, b in zip(spans, spans[1:]) if b[0] < a[1])
    ok = invalid == 0 and overlaps == 0
    return Result(Outcome.PASS if ok else Outcome.FAIL, f"{invalid} invalid periods, {overlaps} overlapping",
                  {"invalid_periods": invalid, "overlapping_pairs": overlaps})


@check("HRS_003", domain=_D, area="HOURS", severity=Severity.LOW, title="No implausibly short opening periods",
       description="A period under 2 hours is often a data-entry mistake.", rule="no period shorter than 120 minutes",
       evidence=("short_periods",), recommendation="Check any very short opening periods for mistakes.", sources=P, heuristic=True)
def hrs_003(snap: AuditSnapshot) -> Result:
    periods = snap.profile.regular_periods
    if not periods:
        return na()
    short = sum(1 for p in periods if 0 < _span(p) < 120)
    return Result(Outcome.PARTIAL if short else Outcome.PASS, f"{short} periods shorter than 2 hours", {"short_periods": short}, confidence=0.7)


@check("HRS_004", domain=_D, area="HOURS", severity=Severity.LOW, title="Special hours planned ahead",
       description="Holiday and special-event hours set in advance.", rule="PASS when >= 1 special-hours entry falls in the next 90 days",
       evidence=("upcoming_special_days",), recommendation="Add special hours for upcoming holidays and events.", sources=P, heuristic=True)
def hrs_004(snap: AuditSnapshot) -> Result:
    if snap.profile.open_status == "CLOSED_PERMANENTLY":
        return na()
    today = snap.as_of.date()
    horizon = today + timedelta(days=90)
    upcoming = sum(1 for s in snap.profile.special_periods if s.start and today <= s.start <= horizon)
    return Result(Outcome.PASS if upcoming else Outcome.FAIL, f"{upcoming} special-hours entries in the next 90 days",
                  {"upcoming_special_days": upcoming}, confidence=0.6)


@check("HRS_005", domain=_D, area="HOURS", severity=Severity.LOW, title="Special hours are not stale",
       description="Special hours that only cover past dates are not maintained.", rule="when special hours exist, >= 1 is today or later",
       evidence=("past_entries", "future_entries"), recommendation="Remove past special hours and add upcoming ones.", sources=P)
def hrs_005(snap: AuditSnapshot) -> Result:
    sp = snap.profile.special_periods
    if not sp:
        return na()
    today = snap.as_of.date()
    future = sum(1 for s in sp if (s.end or s.start) and (s.end or s.start) >= today)
    return Result(Outcome.PASS if future else Outcome.PARTIAL, f"{len(sp) - future} past and {future} current/future special-hours entries",
                  {"past_entries": len(sp) - future, "future_entries": future})


@check("HRS_006", domain=_D, area="HOURS", severity=Severity.LOW, title="Additional hours are set where supported",
       description="Some categories support extra hours (e.g. delivery, takeaway).", rule="when the category supports more-hours types, >= 1 is set",
       evidence=("supported_types", "set_types"), recommendation="Add the additional hours types your category supports, if they apply.",
       sources=(Source.PROFILE, Source.CATEGORIES))
def hrs_006(snap: AuditSnapshot) -> Result:
    supported = snap.catalog.more_hours_types if snap.catalog else []
    if not supported:
        return na("Category supports no additional hours")
    set_types = snap.profile.more_hours_type_ids
    return Result(Outcome.PASS if set_types else Outcome.PARTIAL, f"{len(set_types)} of {len(set(supported))} additional hours types set",
                  {"supported_types": len(set(supported)), "set_types": len(set_types)})


@check("HRS_007", domain=_D, area="HOURS", severity=Severity.MEDIUM, title="Hours are consistent with the open status",
       description="A closed business should not advertise regular opening hours.", rule="open_status CLOSED_* with regular hours -> PARTIAL",
       evidence=("open_status", "has_regular_hours"), recommendation="Make your open status and opening hours agree.", sources=P)
def hrs_007(snap: AuditSnapshot) -> Result:
    status = snap.profile.open_status
    if not status:
        return Result(Outcome.UNKNOWN, "Open status not reported")
    closed = status.startswith("CLOSED")
    bad = closed and snap.profile.has_regular_hours
    return Result(Outcome.PARTIAL if bad else Outcome.PASS, f"Google shows the business as {open_status_words(status)}; regular hours {'set' if snap.profile.has_regular_hours else 'not set'}",
                  {"open_status": status, "has_regular_hours": snap.profile.has_regular_hours})


# --------------------------------------------------------------- ATTRIBUTES
A = (Source.ATTRIBUTES,)


def _available(snap):
    return [a for a in snap.attributes.available if not a.deprecated]


def _set_ids(snap) -> set[str]:
    return {v.name for v in snap.attributes.set_values if v.has_value}


def _group_check(snap: AuditSnapshot, predicate, label: str) -> Result:
    group = [a for a in _available(snap) if predicate(a)]
    if not group:
        return na(f"Google offers no {label} details for your category")
    answered = sum(1 for a in group if a.name in _set_ids(snap))
    outcome = Outcome.PASS if answered else Outcome.FAIL
    return Result(outcome, f"{answered} of {len(group)} {label} details answered", {"answered": answered, "available": len(group)}, confidence=0.7)


def _is_accessibility(a) -> bool:
    return "wheelchair" in a.name or "accessib" in (a.group or "").lower()


def _is_payment(a) -> bool:
    return a.name.startswith("pay_") or "payment" in (a.group or "").lower()


_SERVICE_OPTION_PREFIXES = ("has_delivery", "has_takeout", "has_dine_in", "has_onsite", "has_curbside", "has_in_store",
                            "has_no_contact", "offers_online", "has_online", "serves_")


def _is_service_option(a) -> bool:
    return a.name.startswith(_SERVICE_OPTION_PREFIXES) or "service option" in (a.group or "").lower()


@check("ATT_001", domain=_D, area="ATTRIBUTES", severity=Severity.MEDIUM, title="Profile attributes are set",
       description="Attributes describe amenities, payments, accessibility and service options.", rule=">= 1 attribute has a value",
       evidence=("set_count",), recommendation="Answer the attributes that apply to your business in your Google profile.", sources=A)
def att_001(snap: AuditSnapshot) -> Result:
    n = len(_set_ids(snap))
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} profile details answered", {"set_count": n})


@check("ATT_002", domain=_D, area="ATTRIBUTES", severity=Severity.MEDIUM, title="Attribute coverage",
       description="Share of the attributes available to your category that you have answered.",
       rule="PASS >= 50%; PARTIAL 20-49%; FAIL < 20%", evidence=("answered", "available", "coverage_pct"),
       recommendation="Answer more of the attributes Google offers for your category.", sources=A)
def att_002(snap: AuditSnapshot) -> Result:
    avail = _available(snap)
    if not avail:
        return na("Google offers no profile details for this profile")
    answered = sum(1 for a in avail if a.name in _set_ids(snap))
    c = pct(answered, len(avail))
    outcome = Outcome.PASS if c >= 50 else Outcome.PARTIAL if c >= 20 else Outcome.FAIL
    unanswered = [a.display_name or a.name.replace("_", " ") for a in avail if a.name not in _set_ids(snap)]
    return Result(outcome, f"{answered} of {len(avail)} available profile details answered ({c}%)",
                  {"answered": answered, "available": len(avail), "coverage_pct": c, "unanswered_examples": unanswered[:10]})


@check("ATT_003", domain=_D, area="ATTRIBUTES", severity=Severity.LOW, title="Accessibility attributes answered",
       description="Accessibility information helps customers plan a visit.", rule=">= 1 available accessibility attribute answered",
       evidence=("answered", "available"), recommendation="Answer the accessibility attributes for your location.", sources=A, heuristic=True)
def att_003(snap: AuditSnapshot) -> Result:
    return _group_check(snap, _is_accessibility, "accessibility")


@check("ATT_004", domain=_D, area="ATTRIBUTES", severity=Severity.LOW, title="Payment attributes answered",
       description="Accepted payment methods.", rule=">= 1 available payment attribute answered",
       evidence=("answered", "available"), recommendation="Add the payment methods you accept.", sources=A, heuristic=True)
def att_004(snap: AuditSnapshot) -> Result:
    return _group_check(snap, _is_payment, "payment")


@check("ATT_005", domain=_D, area="ATTRIBUTES", severity=Severity.LOW, title="Service-option attributes answered",
       description="Delivery, takeaway, online appointments, on-site services and similar.", rule=">= 1 available service-option attribute answered",
       evidence=("answered", "available"), recommendation="Answer the service options that apply (e.g. online appointments, delivery).", sources=A, heuristic=True)
def att_005(snap: AuditSnapshot) -> Result:
    return _group_check(snap, _is_service_option, "service-option")


@check("ATT_006", domain=_D, area="ATTRIBUTES", severity=Severity.MEDIUM, title="Link attributes are set",
       description="Links such as booking, menu or ordering pages.", rule="when URL-type attributes are available, >= 1 is set",
       evidence=("answered", "available"), recommendation="Add booking, menu or ordering links where they apply.", sources=A)
def att_006(snap: AuditSnapshot) -> Result:
    return _group_check(snap, lambda a: (a.value_type or "") == "URL", "link")


def _is_booking_or_ordering(a) -> bool:
    text = f"{a.name} {(a.display_name or '')} {(a.group or '')}".lower()
    return any(w in text for w in ("appointment", "reservation", "reserv", "booking", "order"))


@check("ATT_008", domain=_D, area="ATTRIBUTES", severity=Severity.LOW, title="Appointment and ordering attributes answered",
       description="Attributes about appointments, reservations and ordering, when Google offers them for your category.",
       rule=">= 1 available appointment/reservation/ordering attribute answered (NA when none are offered)",
       evidence=("answered", "available"), recommendation="Answer whether customers need appointments, can reserve or can order.",
       sources=A, heuristic=True)
def att_008(snap: AuditSnapshot) -> Result:
    return _group_check(snap, _is_booking_or_ordering, "appointment and ordering")


@check("ATT_007", domain=_D, area="ATTRIBUTES", severity=Severity.LOW, title="Link attributes are complete",
       description="Link attributes with a value set.", rule="every set URL attribute carries a value",
       evidence=("url_attributes", "empty_url_attributes"), recommendation="Fill in or remove empty link attributes.", sources=A)
def att_007(snap: AuditSnapshot) -> Result:
    urls = [v for v in snap.attributes.set_values if (v.value_type or "") == "URL"]
    if not urls:
        return na()
    empty = sum(1 for v in urls if not v.has_value)
    return Result(Outcome.PASS if not empty else Outcome.PARTIAL, f"{len(urls)} link{'' if len(urls) == 1 else 's'} added, {empty} empty",
                  {"url_attributes": len(urls), "empty_url_attributes": empty})
