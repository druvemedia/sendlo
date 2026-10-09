"""Local Relevance (REL), Performance (PER) and Risk & Policy (RSK) rules.

Performance is compared only with the business's OWN history — never with
other businesses, never framed as a ranking. Risk findings feed the risk gate
(scoring.py) instead of being averaged into a domain score."""

from __future__ import annotations

from datetime import date, timedelta

from app.services.audit.checks._util import contains_phrase, na, norm, observed, pct, words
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
PF = (Source.PERFORMANCE,)
_PER = Domain.PERFORMANCE
_IMPRESSIONS = ("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_DESKTOP_SEARCH",
                "BUSINESS_IMPRESSIONS_MOBILE_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH")
_ACTIONS = ("CALL_CLICKS", "BUSINESS_DIRECTION_REQUESTS", "WEBSITE_CLICKS")


def _sum(snap: AuditSnapshot, metrics, start: date, end: date) -> int:
    total = 0
    for m in metrics:
        for day, value in snap.performance.daily.get(m, {}).items():
            if start <= day <= end:
                total += value
    return total


def _windows(snap: AuditSnapshot, days: int = 28):
    end = snap.performance.end
    cur = (end - timedelta(days=days - 1), end)
    prev = (cur[0] - timedelta(days=days), cur[0] - timedelta(days=1))
    return cur, prev


def _trend(snap: AuditSnapshot, metrics, label: str) -> Result:
    if not snap.performance.end or not snap.performance.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    cur, prev = _windows(snap)
    a, b = _sum(snap, metrics, *cur), _sum(snap, metrics, *prev)
    values = {"last_28_days": a, "previous_28_days": b}
    if a == 0 and b == 0:
        return Result(Outcome.UNKNOWN, f"No {label} recorded in the last 56 days", values)
    if b == 0:
        return observed(f"{a} {label} in the last 28 days (none in the 28 days before)", **values)
    change = round(100 * (a - b) / b)
    values["change_pct"] = change
    outcome = Outcome.PASS if change >= -5 else Outcome.PARTIAL if change >= -20 else Outcome.FAIL
    return Result(outcome, f"{a} {label} in the last 28 days vs {b} in the 28 days before ({change:+d}%)", values)


@check("PER_001", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Profile impressions trend",
       description="Times the profile was shown on Google Search and Maps, last 28 days vs the 28 days before.",
       rule="PASS change >= -5%; PARTIAL -5% to -20%; FAIL below -20%", evidence=("last_28_days", "previous_28_days", "change_pct"),
       recommendation="If impressions fell, review recent profile changes and keep content fresh.", sources=PF)
def per_001(snap: AuditSnapshot) -> Result:
    return _trend(snap, _IMPRESSIONS, "profile impressions")


@check("PER_002", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Impressions compared with last year",
       description="Last 28 days compared with the same 28 days a year earlier.", rule="PASS change >= -5%; PARTIAL -5% to -20%; FAIL below -20% (needs a year of data)",
       evidence=("last_28_days", "same_period_last_year", "change_pct"), recommendation="Compare seasonal patterns before reacting to a year-on-year change.", sources=PF)
def per_002(snap: AuditSnapshot) -> Result:
    perf = snap.performance
    if not perf.end or not perf.start:
        return Result(Outcome.UNKNOWN, "No performance data")
    cur, _ = _windows(snap)
    ly = (cur[0] - timedelta(days=364), cur[1] - timedelta(days=364))
    if ly[0] < perf.start:
        return Result(Outcome.UNKNOWN, "Less than a year of performance history")
    a, b = _sum(snap, _IMPRESSIONS, *cur), _sum(snap, _IMPRESSIONS, *ly)
    if b == 0:
        return Result(Outcome.UNKNOWN, "No impressions recorded a year ago", {"last_28_days": a, "same_period_last_year": 0})
    change = round(100 * (a - b) / b)
    outcome = Outcome.PASS if change >= -5 else Outcome.PARTIAL if change >= -20 else Outcome.FAIL
    return Result(outcome, f"{a} impressions vs {b} in the same period last year ({change:+d}%)",
                  {"last_28_days": a, "same_period_last_year": b, "change_pct": change})


@check("PER_003", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Calls trend",
       description="Call clicks, last 28 days vs the 28 days before.", rule="PASS change >= -5%; PARTIAL -5% to -20%; FAIL below -20%",
       evidence=("last_28_days", "previous_28_days", "change_pct"), recommendation="Keep the phone number and hours accurate so customers can call.", sources=PF)
def per_003(snap: AuditSnapshot) -> Result:
    return _trend(snap, ("CALL_CLICKS",), "call clicks")


@check("PER_004", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Direction requests trend",
       description="Direction requests, last 28 days vs the 28 days before.", rule="PASS change >= -5%; PARTIAL -5% to -20%; FAIL below -20%",
       evidence=("last_28_days", "previous_28_days", "change_pct"), recommendation="Check the map pin and address if direction requests fall.", sources=PF)
def per_004(snap: AuditSnapshot) -> Result:
    return _trend(snap, ("BUSINESS_DIRECTION_REQUESTS",), "direction requests")


@check("PER_005", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Website clicks trend",
       description="Website clicks, last 28 days vs the 28 days before.", rule="PASS change >= -5%; PARTIAL -5% to -20%; FAIL below -20%",
       evidence=("last_28_days", "previous_28_days", "change_pct"), recommendation="Make sure the website link works and posts link to useful pages.", sources=PF)
def per_005(snap: AuditSnapshot) -> Result:
    return _trend(snap, ("WEBSITE_CLICKS",), "website clicks")


@check("PER_006", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Customer actions trend",
       description="Calls + directions + website clicks per 100 impressions, last 28 days vs the 28 days before.",
       rule="PASS rate change >= -10%; PARTIAL -10% to -30%; FAIL below -30%", evidence=("action_rate_last_28", "action_rate_previous_28"),
       recommendation="Strengthen photos, posts and the call-to-action so more viewers act.", sources=PF)
def per_006(snap: AuditSnapshot) -> Result:
    if not snap.performance.end or not snap.performance.daily:
        return Result(Outcome.UNKNOWN, "No performance data")
    cur, prev = _windows(snap)
    imp_a, imp_b = _sum(snap, _IMPRESSIONS, *cur), _sum(snap, _IMPRESSIONS, *prev)
    if not imp_a or not imp_b:
        return Result(Outcome.UNKNOWN, "Not enough impressions to compare")
    rate_a = round(100 * _sum(snap, _ACTIONS, *cur) / imp_a, 1)
    rate_b = round(100 * _sum(snap, _ACTIONS, *prev) / imp_b, 1)
    values = {"action_rate_last_28": rate_a, "action_rate_previous_28": rate_b}
    if rate_b == 0:
        return observed(f"{rate_a} actions per 100 impressions in the last 28 days", **values)
    change = round(100 * (rate_a - rate_b) / rate_b)
    outcome = Outcome.PASS if change >= -10 else Outcome.PARTIAL if change >= -30 else Outcome.FAIL
    return Result(outcome, f"{rate_a} actions per 100 impressions vs {rate_b} before", values)


@check("PER_007", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Website gets clicks",
       description="A website is listed but received no clicks in 90 days.", rule="website set -> > 0 website clicks in the last 90 days",
       evidence=("website_clicks_90_days",), recommendation="Check that the website link is correct and working.",
       sources=(Source.PERFORMANCE, Source.PROFILE), heuristic=True)
def per_007(snap: AuditSnapshot) -> Result:
    if not snap.profile.website or not snap.performance.end:
        return na()
    end = snap.performance.end
    n = _sum(snap, ("WEBSITE_CLICKS",), end - timedelta(days=89), end)
    impressions = _sum(snap, _IMPRESSIONS, end - timedelta(days=89), end)
    if impressions == 0:
        return Result(Outcome.UNKNOWN, "No impressions recorded in 90 days")
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} website clicks in the last 90 days", {"website_clicks_90_days": n}, 0.7)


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
    return observed(f"Last 28 days: Search {values['search']}, Maps {values['maps']}, mobile {values['mobile']}, desktop {values['desktop']}", **values)


def _brand_words(snap: AuditSnapshot) -> set[str]:
    return {w for w in words(snap.profile.title if snap.profile else "") if len(w) > 2}


def _top_keywords(snap: AuditSnapshot, *, branded: bool | None = None, limit: int = 10):
    perf = snap.performance
    if not perf or not perf.keywords:
        return []
    brand = _brand_words(snap)
    ranked = sorted(perf.keywords, key=lambda k: (k.value or 0, k.threshold or 0), reverse=True)
    if branded is not None:
        ranked = [k for k in ranked if bool(brand & set(words(k.keyword))) == branded]
    return ranked[:limit]


@check("PER_009", domain=_PER, area="PERFORMANCE", severity=Severity.INFO, title="Top search terms",
       description="Search terms customers used to find the profile (last 3 months; Google hides exact counts below a threshold).",
       rule="reported only", evidence=("keywords",), recommendation="Make sure your profile describes what people actually search for.", sources=PF)
def per_009(snap: AuditSnapshot) -> Result:
    top = _top_keywords(snap)
    if not top:
        return na("No search terms reported")
    kw = [{"keyword": k.keyword, "impressions": k.value, "below_threshold": k.value is None, "threshold": k.threshold} for k in top]
    return observed(f"{len(snap.performance.keywords)} search terms reported; top: " + ", ".join(k.keyword for k in top[:5]), keywords=kw)


@check("PER_010", domain=_PER, area="PERFORMANCE", severity=Severity.MEDIUM, title="Discovery searches",
       description="Share of top search terms that do not contain the business name (people discovering you, not looking you up).",
       rule="PASS >= 30% non-brand; PARTIAL below", evidence=("non_brand_share_pct", "terms_checked"),
       recommendation="Describe your services and area clearly so new customers can discover you.", sources=PF, heuristic=True)
def per_010(snap: AuditSnapshot) -> Result:
    top = _top_keywords(snap, limit=20)
    if len(top) < 3:
        return na("Too few search terms")
    brand = _brand_words(snap)
    non_brand = sum(1 for k in top if not (brand & set(words(k.keyword))))
    share = pct(non_brand, len(top))
    return Result(Outcome.PASS if share >= 30 else Outcome.PARTIAL, f"{non_brand} of {len(top)} top search terms are not brand searches ({share}%)",
                  {"non_brand_share_pct": share, "terms_checked": len(top)}, 0.7)


# --------------------------------------------------------------------- RISK
_RSK = Domain.RISK


@check("RSK_001", domain=_RSK, area="RISK", severity=Severity.CRITICAL, title="Business is not marked permanently closed",
       description="A permanently closed profile is no longer presented as an operating business.", rule="openInfo.status != CLOSED_PERMANENTLY",
       evidence=("open_status",), recommendation="If the business is operating, correct the open status on Google immediately.", sources=P)
def rsk_001(snap: AuditSnapshot) -> Result:
    s = snap.profile.open_status
    if not s:
        return Result(Outcome.UNKNOWN, "Open status not reported")
    return Result(Outcome.FAIL if s == "CLOSED_PERMANENTLY" else Outcome.PASS, f"Open status: {s}", {"open_status": s})


@check("RSK_002", domain=_RSK, area="RISK", severity=Severity.HIGH, title="Business is not marked temporarily closed",
       description="A temporarily closed profile tells customers not to visit.", rule="openInfo.status != CLOSED_TEMPORARILY",
       evidence=("open_status",), recommendation="Reopen the profile on Google as soon as the business is operating again.", sources=P)
def rsk_002(snap: AuditSnapshot) -> Result:
    s = snap.profile.open_status
    if not s:
        return Result(Outcome.UNKNOWN, "Open status not reported")
    return Result(Outcome.FAIL if s == "CLOSED_TEMPORARILY" else Outcome.PASS, f"Open status: {s}", {"open_status": s})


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
        return Result(Outcome.FAIL if diff else Outcome.PASS, f"{len(diff)} profile fields changed by Google: {', '.join(diff) or 'none'}",
                      {"fields_changed_by_google": diff})
    flag = snap.profile.has_google_updated
    if flag is None:
        return Result(Outcome.UNKNOWN, "Google-update state not reported")
    return Result(Outcome.FAIL if flag else Outcome.PASS, "Google has updated fields awaiting review" if flag else "No Google updates pending",
                  {"fields_changed_by_google": ["(unspecified)"] if flag else []}, 0.8)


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
        return Result(Outcome.UNKNOWN, "Granted scope not recorded")
    ok = "business.manage" in scope
    return Result(Outcome.PASS if ok else Outcome.FAIL, "Business Profile access granted" if ok else "Business Profile access not granted", {"scope_ok": ok})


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
