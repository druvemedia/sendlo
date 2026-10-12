"""Local Relevance (REL), Performance (PER) and Risk & Policy (RSK) rules.

Performance is compared only with the business's OWN history — never with
other businesses, never framed as a ranking. Risk findings feed the risk gate
(scoring.py) instead of being averaged into a domain score."""

from __future__ import annotations

from datetime import date, timedelta

from app.services.audit.checks._util import contains_phrase, na, norm, observed, open_status_words, pct, words
from app.services.audit.registry import Domain, Outcome, Result, Severity, check
from app.services.audit.snapshot import AuditSnapshot, Source

P = (Source.PROFILE,)
_REL = Domain.LOCAL_RELEVANCE


def _service_names(snap: AuditSnapshot) -> list[str]:
    return [s.name for s in snap.profile.services if s.name]


def _category_phrases(snap: AuditSnapshot) -> list[str]:
    cats = [snap.profile.primary_category, *snap.profile.additional_categories]
    return [c.display_name for c in cats if c and c.display_name]


def _recent_post_text(snap: AuditSnapshot, days: int = 90) -> list[str]:
    return [p.summary for p in snap.posts.items
            if p.state == "LIVE" and p.summary and p.create_time and (snap.as_of - p.create_time).days <= days]


# ---------------------------------------------------------- LOCAL RELEVANCE
@check("REL_001", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.LOW, title="Description mentions what you are",
       description="Your category appears in the description in plain words.", rule="any category display name (or its main word) appears in the description",
       evidence=("category_in_description",), recommendation="Mention your main type of business in the description.", sources=P, heuristic=True)
def rel_001(snap: AuditSnapshot) -> Result:
    d, cats = snap.profile.description, _category_phrases(snap)
    if not d or not cats:
        return na()
    main_words = {w for c in cats for w in words(c) if len(w) > 3}
    hit = any(contains_phrase(d, c) for c in cats) or bool(main_words & set(words(d)))
    return Result(Outcome.PASS if hit else Outcome.FAIL, "Category mentioned in description" if hit else "Category not mentioned in description",
                  {"category_in_description": hit}, 0.7)


@check("REL_002", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.LOW, title="Description mentions where you are",
       description="Your town or area appears in the description.", rule="profile locality appears in the description",
       evidence=("locality_in_description", "locality"), recommendation="Mention the town or area you serve in your description.", sources=P, heuristic=True)
def rel_002(snap: AuditSnapshot) -> Result:
    d, loc = snap.profile.description, snap.profile.locality
    if not d or not loc:
        return na()
    hit = contains_phrase(d, loc)
    return Result(Outcome.PASS if hit else Outcome.FAIL, f"Locality '{loc}' {'is' if hit else 'is not'} mentioned in the description",
                  {"locality_in_description": hit, "locality": loc}, 0.8)


@check("REL_003", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.LOW, title="Description mentions your services",
       description="At least one listed service appears in the description.", rule=">= 1 service name appears in the description",
       evidence=("services_in_description",), recommendation="Mention your key services in the description.", sources=P, heuristic=True)
def rel_003(snap: AuditSnapshot) -> Result:
    d, names = snap.profile.description, _service_names(snap)
    if not d or not names:
        return na()
    n = sum(1 for s in names if contains_phrase(d, s))
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} of {len(names)} services mentioned in the description", {"services_in_description": n}, 0.7)


@check("REL_004", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.LOW, title="Posts talk about your services",
       description="Recent posts that mention a listed service.", rule="PASS >= 1 of the last 90 days' posts mentions a service",
       evidence=("posts_mentioning_services", "recent_posts"), recommendation="Write posts about specific services you offer.",
       sources=(Source.PROFILE, Source.LOCAL_POSTS), sendlo_action="POST_SERIES", heuristic=True)
def rel_004(snap: AuditSnapshot) -> Result:
    texts, names = _recent_post_text(snap), _service_names(snap)
    if not texts or not names:
        return na()
    n = sum(1 for t in texts if any(contains_phrase(t, s) for s in names))
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} of {len(texts)} recent posts mention a listed service",
                  {"posts_mentioning_services": n, "recent_posts": len(texts)}, 0.7)


@check("REL_005", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.LOW, title="Posts mention your area",
       description="Recent posts that mention the town or area.", rule="PASS >= 1 of the last 90 days' posts mentions the locality",
       evidence=("posts_mentioning_locality", "recent_posts"), recommendation="Mention your area in some posts (local events, local customers).",
       sources=(Source.PROFILE, Source.LOCAL_POSTS), sendlo_action="POST_SERIES", heuristic=True)
def rel_005(snap: AuditSnapshot) -> Result:
    texts, loc = _recent_post_text(snap), snap.profile.locality
    if not texts or not loc:
        return na()
    n = sum(1 for t in texts if contains_phrase(t, loc))
    return Result(Outcome.PASS if n else Outcome.PARTIAL, f"{n} of {len(texts)} recent posts mention {loc}",
                  {"posts_mentioning_locality": n, "recent_posts": len(texts)}, 0.7)


@check("REL_006", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.MEDIUM, title="Customers mention services you do not list",
       description="Standard services of your category that recent reviews mention but the profile does not list.",
       rule="no category-catalogue service appears in review text while missing from the services",
       evidence=("review_mentioned_unlisted",), recommendation="If you offer the services customers mention, add them to your profile.",
       sources=(Source.PROFILE, Source.CATEGORIES, Source.REVIEWS), sendlo_action="GOOGLE_SERVICES_WRITE", heuristic=True)
def rel_006(snap: AuditSnapshot) -> Result:
    catalogue = snap.catalog.service_types
    texts = [r.comment for r in snap.reviews.items if r.comment]
    if not catalogue or not texts:
        return na()
    listed_ids = {s.service_type_id for s in snap.profile.services if s.service_type_id}
    listed = {norm(n) for n in _service_names(snap)}
    gaps = [name for tid, name in catalogue.items()
            if tid not in listed_ids and norm(name) not in listed and any(contains_phrase(t, name) for t in texts)]
    return Result(Outcome.PASS if not gaps else Outcome.PARTIAL, f"{len(gaps)} services mentioned by customers but not listed",
                  {"review_mentioned_unlisted": gaps[:8]}, 0.6)


@check("REL_007", domain=_REL, area="LOCAL_RELEVANCE", severity=Severity.MEDIUM, title="Search terms are reflected on the profile",
       description="Non-brand search terms customers used that appear nowhere in the description, services or recent posts.",
       rule="PASS when every top non-brand keyword (up to 10) shares a word with the profile text; PARTIAL when some do not",
       evidence=("unreflected_keywords", "top_keywords"), recommendation="Make sure the services and topics people search for are described on your profile.",
       sources=(Source.PROFILE, Source.PERFORMANCE), heuristic=True)
def rel_007(snap: AuditSnapshot) -> Result:
    top = _top_keywords(snap, branded=False)
    if not top:
        return na("No keyword data")
    corpus = set(words(" ".join([snap.profile.description or "", *_service_names(snap), *_category_phrases(snap)])))
    if snap.posts:
        corpus |= set(words(" ".join(_recent_post_text(snap))))
    stop = {"near", "me", "best", "the", "in", "and", "for", "shop", "store"}
    if snap.profile.locality:
        stop |= set(words(snap.profile.locality))
    missing = [k.keyword for k in top if not ({w for w in words(k.keyword) if w not in stop and len(w) > 2} & corpus)]
    return Result(Outcome.PASS if not missing else Outcome.PARTIAL, f"{len(missing)} of {len(top)} top search terms are not reflected on the profile",
                  {"unreflected_keywords": missing, "top_keywords": [k.keyword for k in top]}, 0.6)


# -------------------------------------------------------------- PERFORMANCE
# GMB-AUDIT-2: trends are OBSERVED, never scored. Traffic moves for reasons the
# audit cannot see (season, demand, Google's own changes), so a decline is an
# observation with its exact periods — not a profile defect and never a cause.
# What IS scored is whether a channel the profile offers (website, phone,
# storefront) produces any customer action at all once there is enough traffic
# to judge.
PF = (Source.PERFORMANCE,)
_PER = Domain.PERFORMANCE
_IMPRESSIONS = ("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH",
                "BUSINESS_IMPRESSIONS_MOBILE_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH")
_ACTIONS = ("CALL_CLICKS", "BUSINESS_DIRECTION_REQUESTS", "WEBSITE_CLICKS")
#: Below this many impressions in 90 days, "no clicks" says nothing about the profile.
_MIN_IMPRESSIONS_90D = 50
_FLAT_PCT = 5


def _sum(snap: AuditSnapshot, metrics, start: date, end: date) -> int:
    total = 0
    for m in metrics:
        for day, value in snap.performance.daily.get(m, {}).items():
            if start <= day <= end:
                total += value
    return total


def _has_days(snap: AuditSnapshot, start: date, end: date) -> bool:
    """Google returns a dated point for every day it has data (a zero day simply
    has no value); a window with no points at all was not covered."""
    return any(start <= d <= end for series in snap.performance.daily.values() for d in series)


def _windows(snap: AuditSnapshot, days: int = 28):
    end = snap.performance.end
    cur = (end - timedelta(days=days - 1), end)
    prev = (cur[0] - timedelta(days=days), cur[0] - timedelta(days=1))
    return cur, prev


def _period(window) -> dict:
    return {"from": window[0].isoformat(), "to": window[1].isoformat()}


def _direction(change: int) -> str:
    return "flat" if abs(change) < _FLAT_PCT else "up" if change > 0 else "down"


def _trend(snap: AuditSnapshot, metrics, label: str) -> Result:
    if not snap.performance.end or not snap.performance.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    cur, prev = _windows(snap)
    if not _has_days(snap, *prev):
        return Result(Outcome.UNKNOWN, "No earlier period to compare with", {"current_period": _period(cur)})
    a, b = _sum(snap, metrics, *cur), _sum(snap, metrics, *prev)
    values = {"last_28_days": a, "previous_28_days": b, "current_period": _period(cur), "previous_period": _period(prev)}
    if a == 0 and b == 0:
        return observed(f"No {label} recorded in either 28-day period", **values)
    if b == 0:
        return observed(f"{a} {label} in the last 28 days (none in the 28 days before)", **values, direction="up")
    change = round(100 * (a - b) / b)
    values.update(change_pct=change, direction=_direction(change))
    return observed(f"{a} {label} in the last 28 days vs {b} in the 28 days before ({change:+d}%)", **values)


def _channel_check(snap: AuditSnapshot, metric: str, label: str) -> Result:
    end = snap.performance.end
    if not end or not snap.performance.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    start = end - timedelta(days=89)
    impressions = _sum(snap, _IMPRESSIONS, start, end)
    if impressions < _MIN_IMPRESSIONS_90D:
        return Result(Outcome.UNKNOWN, f"Too few impressions in 90 days to judge {label} ({impressions})",
                      {"impressions_90_days": impressions})
    n = _sum(snap, (metric,), start, end)
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} {label} in the last 90 days from {impressions} impressions",
                  {"count_90_days": n, "impressions_90_days": impressions, "period": _period((start, end))}, 0.7)


@check("PER_001", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Profile impressions trend",
       description="Times the profile was shown on Google Search and Maps (unique users per day), last 28 days vs the 28 days before.",
       rule="reported only (direction up/down/flat at +/-5%); never scored", evidence=("last_28_days", "previous_28_days", "change_pct"),
       recommendation="Track impressions over time; a single period's change has many possible causes.", sources=PF, rule_version="2")
def per_001(snap: AuditSnapshot) -> Result:
    return _trend(snap, _IMPRESSIONS, "profile impressions")


@check("PER_002", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Impressions compared with last year",
       description="Last 28 days compared with the same 28 days a year earlier.", rule="reported only; UNKNOWN without a year of history",
       evidence=("last_28_days", "same_period_last_year", "change_pct"), recommendation="Compare seasonal patterns before reacting to a year-on-year change.",
       sources=PF, rule_version="2")
def per_002(snap: AuditSnapshot) -> Result:
    perf = snap.performance
    if not perf.end or not perf.start or not perf.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    cur, _ = _windows(snap)
    ly = (cur[0] - timedelta(days=364), cur[1] - timedelta(days=364))
    if ly[0] < perf.start or not _has_days(snap, *ly):
        return Result(Outcome.UNKNOWN, "Less than a year of performance history")
    a, b = _sum(snap, _IMPRESSIONS, *cur), _sum(snap, _IMPRESSIONS, *ly)
    values = {"last_28_days": a, "same_period_last_year": b, "current_period": _period(cur), "last_year_period": _period(ly)}
    if b == 0:
        return observed(f"{a} impressions in the last 28 days; none in the same period last year", **values)
    change = round(100 * (a - b) / b)
    return observed(f"{a} impressions vs {b} in the same period last year ({change:+d}%)",
                    **values, change_pct=change, direction=_direction(change))


@check("PER_003", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Calls trend",
       description="Call-button clicks, last 28 days vs the 28 days before.", rule="reported only",
       evidence=("last_28_days", "previous_28_days", "change_pct"), recommendation="Keep the phone number and hours accurate so customers can call.",
       sources=PF, rule_version="2")
def per_003(snap: AuditSnapshot) -> Result:
    return _trend(snap, ("CALL_CLICKS",), "call clicks")


@check("PER_004", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Direction requests trend",
       description="Direction requests, last 28 days vs the 28 days before.", rule="reported only",
       evidence=("last_28_days", "previous_28_days", "change_pct"), recommendation="Check the map pin and address if direction requests fall.",
       sources=PF, rule_version="2")
def per_004(snap: AuditSnapshot) -> Result:
    return _trend(snap, ("BUSINESS_DIRECTION_REQUESTS",), "direction requests")


@check("PER_005", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Website clicks trend",
       description="Website-link clicks, last 28 days vs the 28 days before.", rule="reported only",
       evidence=("last_28_days", "previous_28_days", "change_pct"), recommendation="Make sure the website link works and posts link to useful pages.",
       sources=PF, rule_version="2")
def per_005(snap: AuditSnapshot) -> Result:
    return _trend(snap, ("WEBSITE_CLICKS",), "website clicks")


@check("PER_006", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Customer actions per 100 impressions",
       description="Calls + directions + website clicks per 100 impressions, last 28 days vs the 28 days before.",
       rule="reported only", evidence=("action_rate_last_28", "action_rate_previous_28"),
       recommendation="Strong photos, posts and an accurate profile help viewers act.", sources=PF, rule_version="2")
def per_006(snap: AuditSnapshot) -> Result:
    if not snap.performance.end or not snap.performance.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    cur, prev = _windows(snap)
    imp_a, imp_b = _sum(snap, _IMPRESSIONS, *cur), _sum(snap, _IMPRESSIONS, *prev)
    if not imp_a or not imp_b:
        return Result(Outcome.UNKNOWN, "Not enough impressions to compare")
    rate_a = round(100 * _sum(snap, _ACTIONS, *cur) / imp_a, 1)
    rate_b = round(100 * _sum(snap, _ACTIONS, *prev) / imp_b, 1)
    return observed(f"{rate_a} actions per 100 impressions in the last 28 days vs {rate_b} in the 28 days before",
                    action_rate_last_28=rate_a, action_rate_previous_28=rate_b,
                    current_period=_period(cur), previous_period=_period(prev))


@check("PER_007", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Website gets clicks",
       description="A website is listed but received no clicks in 90 days despite enough impressions.",
       rule=f"website set and >= {_MIN_IMPRESSIONS_90D} impressions in 90 days -> > 0 website clicks",
       evidence=("count_90_days", "impressions_90_days"), recommendation="Check that the website link is correct and working.",
       sources=(Source.PERFORMANCE, Source.PROFILE), heuristic=True, rule_version="2")
def per_007(snap: AuditSnapshot) -> Result:
    if not snap.profile.website:
        return na("No website listed")
    return _channel_check(snap, "WEBSITE_CLICKS", "website clicks")


@check("PER_008", domain=_PER, area="PERFORMANCE", severity=Severity.INFO, title="Where customers see the profile",
       description="Split of impressions between Search and Maps, mobile and desktop (last 28 days).", rule="reported only",
       evidence=("search", "maps", "mobile", "desktop"), recommendation="Use the split to decide where to focus (e.g. Maps photos vs Search descriptions).", sources=PF)
def per_008(snap: AuditSnapshot) -> Result:
    if not snap.performance.end:
        return na()
    cur, _ = _windows(snap)
    get = lambda *m: _sum(snap, m, *cur)  # noqa: E731
    values = {
        "search": get("BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH"),
        "maps": get("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_MAPS"),
        "mobile": get("BUSINESS_IMPRESSIONS_MOBILE_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH"),
        "desktop": get("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH"),
    }
    if not any(values.values()):
        return na()
    return observed(f"Last 28 days: Search {values['search']}, Maps {values['maps']}, mobile {values['mobile']}, desktop {values['desktop']}",
                    **values, period=_period(cur))


@check("PER_011", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Phone number gets calls",
       description="A phone number is listed but the call button was not used in 90 days despite enough impressions.",
       rule=f"phone set and >= {_MIN_IMPRESSIONS_90D} impressions in 90 days -> > 0 call clicks",
       evidence=("count_90_days", "impressions_90_days"), recommendation="Check that the listed phone number is correct and answered during opening hours.",
       sources=(Source.PERFORMANCE, Source.PROFILE), heuristic=True)
def per_011(snap: AuditSnapshot) -> Result:
    if not snap.profile.primary_phone:
        return na("No phone number listed")
    return _channel_check(snap, "CALL_CLICKS", "call clicks")


@check("PER_012", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Storefront gets direction requests",
       description="A storefront address is listed but no one requested directions in 90 days despite enough impressions.",
       rule=f"storefront address and >= {_MIN_IMPRESSIONS_90D} impressions in 90 days -> > 0 direction requests",
       evidence=("count_90_days", "impressions_90_days"), recommendation="Check that the address and map pin point to the right place.",
       sources=(Source.PERFORMANCE, Source.PROFILE), heuristic=True)
def per_012(snap: AuditSnapshot) -> Result:
    if not snap.profile.has_storefront_address:
        return na("No storefront address")
    return _channel_check(snap, "BUSINESS_DIRECTION_REQUESTS", "direction requests")


@check("PER_013", domain=_PER, area="PERFORMANCE", severity=Severity.INFO, title="Performance history available",
       description="How much daily performance history Google returned, and which comparisons it allows.",
       rule="reported only", evidence=("days_with_data", "first_day", "last_day", "year_over_year_possible"),
       recommendation="Comparisons become more reliable as more history accumulates.", sources=PF)
def per_013(snap: AuditSnapshot) -> Result:
    days = sorted({d for series in snap.performance.daily.values() for d in series})
    if not days:
        return Result(Outcome.UNKNOWN, "Google returned no daily performance data")
    yoy = (days[-1] - days[0]).days >= 364 + 27
    return observed(f"{len(days)} days of performance data from {days[0].isoformat()} to {days[-1].isoformat()}",
                    days_with_data=len(days), first_day=days[0].isoformat(), last_day=days[-1].isoformat(),
                    year_over_year_possible=yoy)


@check("PER_014", domain=_PER, area="PERFORMANCE", severity=Severity.INFO, title="Bookings through Google",
       description="Bookings made from the profile through Reserve with Google (last 90 days).", rule="reported only; NA when none recorded",
       evidence=("bookings_90_days",), recommendation="If you take bookings, keep your booking link and availability current.", sources=PF)
def per_014(snap: AuditSnapshot) -> Result:
    end = snap.performance.end
    if not end or not snap.performance.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    start = end - timedelta(days=89)
    n = _sum(snap, ("BUSINESS_BOOKINGS",), start, end)
    if not n:
        return na("No Reserve with Google bookings recorded")
    return observed(f"{n} bookings through Google in the last 90 days", bookings_90_days=n, period=_period((start, end)))


# ----------------------------------------------------------- SEARCH TERMS
# GMB-AUDIT-2: search terms are Local Relevance evidence (what people look for
# vs what the profile says). Google reports ONE count per term per requested
# month range, hides small counts behind a threshold, and the counts are
# impressions — never positions.
_SEARCH = (Source.PERFORMANCE,)


def _brand_words(snap: AuditSnapshot) -> set[str]:
    generic = set(words(" ".join(_category_phrases(snap)))) if snap.profile else set()
    generic |= {"the", "and", "pvt", "ltd", "private", "limited", "llp", "inc", "llc", "co", "company", "salon", "shop", "store"}
    return {w for w in words(snap.profile.title if snap.profile else "") if len(w) > 2 and w not in generic}


def _top_keywords(snap: AuditSnapshot, *, branded: bool | None = None, limit: int = 10):
    """Most-searched terms first (exact counts, then thresholds). `branded`
    filters by whether a term contains a distinctive word of the name."""
    perf = snap.performance
    if not perf or not perf.keywords:
        return []
    brand = _brand_words(snap)
    ranked = sorted(perf.keywords, key=lambda k: (k.value or 0, k.threshold or 0), reverse=True)
    if branded is not None:
        ranked = [k for k in ranked if bool(brand & set(words(k.keyword))) == branded]
    return ranked[:limit]


def _months(rng) -> dict | None:
    if not rng:
        return None
    return {"from_month": rng[0].strftime("%Y-%m"), "to_month": rng[1].strftime("%Y-%m")}


def _kw_row(k) -> dict:
    return {"keyword": k.keyword, "impressions": k.value, "below_threshold": k.value is None, "threshold": k.threshold}


@check("KWD_001", domain=_REL, area="SEARCH_TERMS", severity=Severity.INFO, title="Search terms customers used",
       description="Search terms that showed the profile in the last 3 complete months (Google hides exact counts below a threshold).",
       rule="reported only", evidence=("terms_reported", "top_terms", "months"),
       recommendation="Make sure your profile describes what people actually search for.", sources=_SEARCH)
def kwd_001(snap: AuditSnapshot) -> Result:
    top = _top_keywords(snap)
    if not top:
        return na("No search terms reported")
    perf = snap.performance
    return observed(f"{len(perf.keywords)} search terms reported; top: " + ", ".join(k.keyword for k in top[:5]),
                    terms_reported=len(perf.keywords), more_terms_not_collected=perf.keywords_truncated,
                    top_terms=[_kw_row(k) for k in top], months=_months(perf.keyword_months))


@check("KWD_002", domain=_REL, area="SEARCH_TERMS", severity=Severity.LOW, title="Discovery searches",
       description="Share of top search terms that do not contain the business name — people discovering you, not looking you up.",
       rule="PASS >= 30% non-brand; PARTIAL below; UNKNOWN when the name has no distinctive word", evidence=("non_brand_share_pct", "terms_checked"),
       recommendation="Describe your services and area clearly so new customers can discover you.", sources=_SEARCH + P, heuristic=True)
def kwd_002(snap: AuditSnapshot) -> Result:
    top = _top_keywords(snap, limit=20)
    if len(top) < 3:
        return na("Too few search terms")
    brand = _brand_words(snap)
    if not brand:
        return Result(Outcome.UNKNOWN, "The business name has no distinctive word to tell brand searches apart")
    non_brand = sum(1 for k in top if not (brand & set(words(k.keyword))))
    share = pct(non_brand, len(top))
    return Result(Outcome.PASS if share >= 30 else Outcome.PARTIAL, f"{non_brand} of {len(top)} top search terms are not brand searches ({share}%)",
                  {"non_brand_share_pct": share, "terms_checked": len(top), "brand_words": sorted(brand)}, 0.6)


@check("KWD_003", domain=_REL, area="SEARCH_TERMS", severity=Severity.INFO, title="Search-term changes",
       description="Terms with exact counts in both the last 3 complete months and the 3 months before, plus new terms.",
       rule="reported only; only exact counts are compared (thresholded terms are not)",
       evidence=("rising", "falling", "new_terms", "comparable_terms", "months", "previous_months"),
       recommendation="Write about the topics people are searching for more often.", sources=_SEARCH)
def kwd_003(snap: AuditSnapshot) -> Result:
    perf = snap.performance
    if not perf.keywords:
        return na("No search terms reported")
    if perf.previous_keywords is None:
        return Result(Outcome.UNKNOWN, "The earlier period's search terms were not available")
    before = {k.keyword: k.value for k in perf.previous_keywords if k.value is not None}
    now = {k.keyword: k.value for k in perf.keywords if k.value is not None}
    both = [(t, now[t], before[t]) for t in now if t in before]
    rising = sorted((x for x in both if x[1] > x[2]), key=lambda x: x[1] - x[2], reverse=True)[:5]
    falling = sorted((x for x in both if x[1] < x[2]), key=lambda x: x[2] - x[1], reverse=True)[:5]
    seen_before = {k.keyword for k in perf.previous_keywords}
    # A term missing from a TRUNCATED earlier list may just be in its uncollected tail.
    new_terms = [] if perf.previous_keywords_truncated else sorted(
        (t for t in now if t not in seen_before), key=lambda t: now[t], reverse=True)[:5]
    row = lambda x: {"keyword": x[0], "impressions": x[1], "previous_impressions": x[2]}  # noqa: E731
    return observed(f"{len(both)} terms have exact counts in both periods; {len(rising)} rose, {len(falling)} fell, {len(new_terms)} are new",
                    comparable_terms=len(both), rising=[row(x) for x in rising], falling=[row(x) for x in falling],
                    new_terms_checked=not perf.previous_keywords_truncated,
                    new_terms=[{"keyword": t, "impressions": now[t]} for t in new_terms],
                    months=_months(perf.keyword_months), previous_months=_months(perf.previous_keyword_months))


@check("KWD_004", domain=_REL, area="SEARCH_TERMS", severity=Severity.INFO, title="Local searches",
       description="Top search terms that name your locality or say 'near me'.", rule="reported only",
       evidence=("local_terms", "terms_checked"), recommendation="Mention the area you serve in your description and posts.",
       sources=_SEARCH + P, heuristic=True)
def kwd_004(snap: AuditSnapshot) -> Result:
    top = _top_keywords(snap, limit=20)
    if len(top) < 3:
        return na("Too few search terms")
    local = set(words(snap.profile.locality)) if snap.profile and snap.profile.locality else set()
    hits = [k.keyword for k in top if (local & set(words(k.keyword))) or "near me" in k.keyword]
    return observed(f"{len(hits)} of {len(top)} top search terms are local searches", local_terms=hits, terms_checked=len(top))


# --------------------------------------------------------------------- RISK
_RSK = Domain.RISK


@check("RSK_001", domain=_RSK, area="RISK", severity=Severity.CRITICAL, title="Business is not marked permanently closed",
       description="A permanently closed profile is no longer presented as an operating business.", rule="openInfo.status != CLOSED_PERMANENTLY",
       evidence=("open_status",), recommendation="If the business is operating, correct the open status on Google immediately.", sources=P)
def rsk_001(snap: AuditSnapshot) -> Result:
    s = snap.profile.open_status
    if not s:
        return Result(Outcome.UNKNOWN, "Open status not reported")
    return Result(Outcome.FAIL if s == "CLOSED_PERMANENTLY" else Outcome.PASS, f"Google shows the business as {open_status_words(s)}", {"open_status": s})


@check("RSK_002", domain=_RSK, area="RISK", severity=Severity.HIGH, title="Business is not marked temporarily closed",
       description="A temporarily closed profile tells customers not to visit.", rule="openInfo.status != CLOSED_TEMPORARILY",
       evidence=("open_status",), recommendation="Reopen the profile on Google as soon as the business is operating again.", sources=P)
def rsk_002(snap: AuditSnapshot) -> Result:
    s = snap.profile.open_status
    if not s:
        return Result(Outcome.UNKNOWN, "Open status not reported")
    return Result(Outcome.FAIL if s == "CLOSED_TEMPORARILY" else Outcome.PASS, f"Google shows the business as {open_status_words(s)}", {"open_status": s})


@check("RSK_003", domain=_RSK, area="RISK", severity=Severity.CRITICAL, title="Profile is verified and under owner control",
       description="Google's signal that the profile is verified and the owner can manage it.", rule="metadata.hasVoiceOfMerchant is true",
       evidence=("has_voice_of_merchant",), recommendation="Complete Google's verification for this profile. Until it is verified, owner changes may not appear.", sources=P)
def rsk_003(snap: AuditSnapshot) -> Result:
    v = snap.profile.has_voice_of_merchant
    if v is None:
        return Result(Outcome.UNKNOWN, "Verification state not reported")
    return Result(Outcome.PASS if v else Outcome.FAIL, "Verified" if v else "This profile has a significant verification risk: it is not verified", {"has_voice_of_merchant": v})


@check("RSK_004", domain=_RSK, area="RISK", severity=Severity.HIGH, title="No duplicate-location indicator",
       description="Google marks this location as a duplicate of another listing.", rule="metadata.duplicateLocation is empty",
       evidence=("duplicate_location",), recommendation="Resolve the duplicate listing with Google so customers see one profile.", sources=P)
def rsk_004(snap: AuditSnapshot) -> Result:
    d = snap.profile.duplicate_location
    if d is None:
        return Result(Outcome.PASS, "No duplicate indicator reported", {"duplicate_location": False})
    return Result(Outcome.FAIL if d else Outcome.PASS, "Google flags this profile as a duplicate" if d else "No duplicate indicator", {"duplicate_location": d})


@check("RSK_005", domain=_RSK, area="RISK", severity=Severity.HIGH, title="No unreviewed Google updates",
       description="Fields where what Google shows differs from what you set (Google or user suggested edits).",
       rule="getGoogleUpdated diffMask is empty (falls back to metadata.hasGoogleUpdated)", evidence=("fields_changed_by_google",),
       recommendation="Review the changes Google made to your profile and accept or correct them.", sources=P)
def rsk_005(snap: AuditSnapshot) -> Result:
    if snap.usable(Source.GOOGLE_UPDATED) and snap.google_updated is not None:
        diff = snap.google_updated.diff_fields
        return Result(Outcome.FAIL if diff else Outcome.PASS, f"Google changed {len(diff)} detail{'' if len(diff) == 1 else 's'} on your profile: {', '.join(diff) or 'none'}",
                      {"fields_changed_by_google": diff})
    flag = snap.profile.has_google_updated
    if flag is None:
        return Result(Outcome.UNKNOWN, "Google didn't say whether it changed anything on your profile")
    return Result(Outcome.FAIL if flag else Outcome.PASS, "Google changed some details that are waiting for your review" if flag else "No changes from Google waiting for your review",
                  {"fields_changed_by_google": ["(unspecified)"] if flag else []}, 0.8)


@check("RSK_012", domain=_RSK, area="RISK", severity=Severity.INFO, title="Your edits awaiting Google review",
       description="Profile fields you changed that Google has not published yet (getGoogleUpdated pendingMask).",
       rule="reported only; output-only fields ignored", evidence=("fields_pending_review",),
       recommendation="Pending edits usually publish after Google's review; avoid re-editing the same field meanwhile.",
       sources=(Source.GOOGLE_UPDATED,))
def rsk_012(snap: AuditSnapshot) -> Result:
    if snap.google_updated is None:
        return Result(Outcome.UNKNOWN, "Google didn't say whether it changed anything on your profile")
    pending = snap.google_updated.pending_fields
    if not pending:
        return na("No edits awaiting review")
    return observed(f"{len(pending)} detail{' you changed is' if len(pending) == 1 else 's you changed are'} waiting for Google's review: {', '.join(pending)}", fields_pending_review=pending)


@check("RSK_006", domain=_RSK, area="RISK", severity=Severity.HIGH, title="Posting is allowed",
       description="Google allows this location to publish posts.", rule="metadata.canOperateLocalPost is not false",
       evidence=("can_operate_local_post",), recommendation="Check the profile's status with Google — posting is currently not allowed.", sources=P)
def rsk_006(snap: AuditSnapshot) -> Result:
    v = snap.profile.can_operate_local_post
    if v is None:
        return Result(Outcome.UNKNOWN, "Posting permission not reported")
    return Result(Outcome.PASS if v else Outcome.FAIL, "Posting allowed" if v else "Google does not allow posting for this profile", {"can_operate_local_post": v})


@check("RSK_007", domain=_RSK, area="RISK", severity=Severity.HIGH, title="Business name is not stuffed",
       description="Names with separators plus a place or category word, or very long names, may break Google's naming guideline.",
       rule="PARTIAL when the name has a separator and contains the locality/category word, or has > 8 words",
       evidence=("name_flagged",), recommendation="Use only your real-world business name, without extra keywords or locations.", sources=P, heuristic=True)
def rsk_007(snap: AuditSnapshot) -> Result:
    title = snap.profile.title
    if not title:
        return na()
    has_sep = any(s in title for s in ("|", " - ", ",", "/"))
    extras = [snap.profile.locality, *_category_phrases(snap)]
    keyword = any(contains_phrase(title, e) for e in extras if e)
    flagged = (has_sep and keyword) or len(words(title)) > 8
    # Never FAIL: a real name may legitimately contain these; it is flagged for review only.
    return Result(Outcome.PARTIAL if flagged else Outcome.PASS, "Name may contain extra keywords" if flagged else "Name looks clean",
                  {"name_flagged": flagged}, 0.6)


@check("RSK_008", domain=_RSK, area="RISK", severity=Severity.HIGH, title="Sendlo has full Business Profile access",
       description="The Google connection granted the business.manage permission.", rule="stored OAuth scope includes business.manage",
       evidence=("scope_ok",), recommendation="Reconnect Google in Sendlo and allow Business Profile access.", sources=(Source.SENDLO_CONFIG,))
def rsk_008(snap: AuditSnapshot) -> Result:
    scope = snap.sendlo.account_scope
    if not scope:
        return Result(Outcome.UNKNOWN, "We have no record of the access you gave Sendlo")
    ok = "business.manage" in scope
    return Result(Outcome.PASS if ok else Outcome.FAIL, "Sendlo has access to your Business Profile" if ok else "Sendlo doesn't have access to your Business Profile", {"scope_ok": ok})


@check("RSK_009", domain=_RSK, area="RISK", severity=Severity.MEDIUM, title="Sendlo data sync is healthy",
       description="Sendlo's own review and profile sync for this location.", rule="no FAILED review or profile sync (NA if the location is not enabled in Sendlo)",
       evidence=("review_sync_status", "profile_sync_status"), recommendation="Reconnect Google or contact support if Sendlo sync keeps failing.",
       sources=(Source.SENDLO_CONFIG,))
def rsk_009(snap: AuditSnapshot) -> Result:
    s = snap.sendlo
    if not s.location_enabled:
        return na("Location not enabled in Sendlo")
    bad = s.review_sync_status == "FAILED" or s.profile_sync_status in ("FAILED", "EXPIRED")
    return Result(Outcome.PARTIAL if bad else Outcome.PASS, f"Review sync {s.review_sync_status}, profile sync {s.profile_sync_status}",
                  {"review_sync_status": s.review_sync_status, "profile_sync_status": s.profile_sync_status})
