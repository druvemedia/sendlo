"""GMB-AUDIT-1 test fixtures: realistic RAW Google payloads (the shapes the
real APIs return) for a healthy, established salon, plus a builder that turns
them into an `AuditSnapshot` through the real parsers. Tests mutate a copy of
the raw payload to create each scenario."""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone

from app.services.audit.snapshot import (
    AuditSnapshot,
    Media,
    Performance,
    Posts,
    Reviews,
    SendloConfig,
    Source,
    SourceResult,
    SourceState,
    parse_attributes,
    parse_catalog,
    parse_daily_metrics,
    parse_action_links,
    parse_google_updated,
    parse_verification,
    parse_keywords,
    parse_media_item,
    parse_post,
    parse_profile,
    parse_review,
)

NOW = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)


def ts(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")


def _period(day: str, open_h: int, close_h: int) -> dict:
    return {"openDay": day, "openTime": {"hours": open_h}, "closeDay": day, "closeTime": {"hours": close_h}}


def raw_profile() -> dict:
    return {
        "name": "locations/67890",
        "languageCode": "en",
        "title": "Skyra Beauty Parlour",
        "phoneNumbers": {"primaryPhone": "+91 98765 43210", "additionalPhones": ["+91 22 1234 5678"]},
        "categories": {
            "primaryCategory": {"name": "categories/gcid:beauty_salon", "displayName": "Beauty Salon"},
            "additionalCategories": [{"name": "categories/gcid:hair_salon", "displayName": "Hair Salon"}],
        },
        "storefrontAddress": {
            "regionCode": "IN", "postalCode": "400703", "administrativeArea": "Maharashtra",
            "locality": "Vashi", "addressLines": ["Shop 4, Sector 17"],
        },
        "websiteUri": "https://skyra.example",
        "regularHours": {"periods": [_period(d, 10, 20) for d in ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY")]},
        "specialHours": {"specialHourPeriods": [{"startDate": {"year": 2026, "month": 11, "day": 1}, "closed": True}]},
        "openInfo": {"status": "OPEN", "openingDate": {"year": 2019, "month": 3, "day": 1}},
        "metadata": {
            "hasVoiceOfMerchant": True, "canOperateLocalPost": True, "canModifyServiceList": True,
            "hasGoogleUpdated": False, "hasPendingEdits": False, "mapsUri": "https://maps.google.com/?cid=1",
            "newReviewUri": "https://g.page/r/x/review",
        },
        "profile": {"description": (
            "Skyra Beauty Parlour is a beauty salon in Vashi offering haircuts, hair colouring, facials and bridal "
            "makeup. Our trained stylists use quality products and every visit starts with a consultation so the "
            "result suits you. Walk in or book an appointment for weekday and Saturday visits in Vashi."
        )},
        "serviceItems": [
            {"structuredServiceItem": {"serviceTypeId": "job_type_id:haircut", "description": "Cut and style for all hair types"}},
            {"structuredServiceItem": {"serviceTypeId": "job_type_id:hair_coloring", "description": "Global colour, highlights and balayage"}},
            {"freeFormServiceItem": {"category": "categories/gcid:beauty_salon", "label": {"displayName": "Facials", "description": "Cleanup and hydrating facials for every skin type"}}, "price": {"currencyCode": "INR", "units": "800"}},
            {"freeFormServiceItem": {"category": "categories/gcid:beauty_salon", "label": {"displayName": "Bridal makeup", "description": "Trial session plus wedding-day makeup at the salon"}}},
            {"freeFormServiceItem": {"category": "categories/gcid:beauty_salon", "label": {"displayName": "Manicure", "description": "Classic and gel manicures with nail care"}}},
        ],
    }


def raw_categories() -> list[dict]:
    return [
        {"name": "categories/gcid:beauty_salon", "displayName": "Beauty Salon",
         "serviceTypes": [{"serviceTypeId": "job_type_id:haircut", "displayName": "Haircut"},
                          {"serviceTypeId": "job_type_id:hair_coloring", "displayName": "Hair coloring"},
                          {"serviceTypeId": "job_type_id:waxing", "displayName": "Waxing"}],
         "moreHoursTypes": []},
    ]


def raw_reviews(n: int = 30, *, answered: bool = True) -> list[dict]:
    out = []
    for i in range(n):
        review = {
            "reviewId": f"r{i}", "name": f"accounts/1/locations/67890/reviews/r{i}",
            "reviewer": {"displayName": f"Customer {i}", "isAnonymous": False},
            "starRating": "FIVE" if i % 10 else "FOUR",
            "comment": f"Lovely haircut and friendly staff, visit number {i}.",
            "createTime": ts(3 + i * 5), "updateTime": ts(3 + i * 5),
        }
        if answered:
            review["reviewReply"] = {"comment": f"Thank you for visiting Skyra, see you again soon ({i}).", "updateTime": ts(2 + i * 5)}
        out.append(review)
    return out


def raw_posts(n: int = 8, *, every_days: int = 10) -> list[dict]:
    return [
        {
            "name": f"accounts/1/locations/67890/localPosts/p{i}",
            "summary": f"New this month at our Vashi salon: hair colouring consultations and a fresh haircut offer, post {i}. Book your visit today.",
            "createTime": ts(2 + i * every_days), "updateTime": ts(2 + i * every_days),
            "state": "LIVE", "topicType": "STANDARD",
            "callToAction": {"actionType": "BOOK", "url": "https://skyra.example/book"},
            "media": [{"mediaFormat": "PHOTO"}],
        }
        for i in range(n)
    ]


def raw_media() -> dict:
    cats = ["LOGO", "COVER", "EXTERIOR", "INTERIOR", "AT_WORK", "TEAMS", "PRODUCT"] + ["ADDITIONAL"] * 5
    items = [
        {"mediaFormat": "PHOTO", "locationAssociation": {"category": c}, "createTime": ts(10 + i * 7),
         "dimensions": {"widthPixels": 1200, "heightPixels": 900}}
        for i, c in enumerate(cats)
    ]
    return {"mediaItems": items, "totalMediaItemCount": len(items)}


def raw_attributes() -> tuple[dict, list[dict]]:
    set_raw = {"name": "locations/67890/attributes", "attributes": [
        {"name": "attributes/has_wheelchair_accessible_entrance", "valueType": "BOOL", "values": [True]},
        {"name": "attributes/pay_credit_card", "valueType": "BOOL", "values": [True]},
        {"name": "attributes/offers_online_appointments", "valueType": "BOOL", "values": [True]},
        {"name": "attributes/url_appointment", "valueType": "URL", "uriValues": [{"uri": "https://skyra.example/book"}]},
    ]}
    available = [
        {"parent": "attributes/has_wheelchair_accessible_entrance", "valueType": "BOOL", "groupDisplayName": "Accessibility"},
        {"parent": "attributes/pay_credit_card", "valueType": "BOOL", "groupDisplayName": "Payments"},
        {"parent": "attributes/offers_online_appointments", "valueType": "BOOL", "groupDisplayName": "Service options"},
        {"parent": "attributes/url_appointment", "valueType": "URL", "groupDisplayName": "Links"},
        {"parent": "attributes/has_restroom", "valueType": "BOOL", "groupDisplayName": "Amenities"},
    ]
    return set_raw, available


def raw_daily_metrics(*, start, end, impressions_per_day: int = 100, recent_factor: float = 1.0) -> dict:
    series = []
    metrics = {
        "BUSINESS_IMPRESSIONS_MOBILE_MAPS": impressions_per_day,
        "BUSINESS_IMPRESSIONS_MOBILE_SEARCH": impressions_per_day // 2,
        "CALL_CLICKS": 3, "BUSINESS_DIRECTION_REQUESTS": 4, "WEBSITE_CLICKS": 5,
    }
    for metric, base in metrics.items():
        values = []
        day = start
        while day <= end:
            v = base * (recent_factor if (end - day).days < 28 else 1.0)
            values.append({"date": {"year": day.year, "month": day.month, "day": day.day}, "value": str(int(v))})
            day += timedelta(days=1)
        series.append({"dailyMetric": metric, "timeSeries": {"datedValues": values}})
    return {"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": series}]}


def ok(at: datetime = NOW) -> SourceResult:
    return SourceResult(SourceState.OK, fetched_at=at)


def build_snapshot(
    *,
    profile: dict | None = None,
    categories: list | None = None,
    reviews: list | None = None,
    total_reviews: int | None = None,
    average_rating: float | None = 4.8,
    posts: list | None = None,
    media: dict | None = None,
    customer_media: int | None = 3,
    attributes: tuple | None = None,
    google_updated: dict | None = None,
    sendlo: SendloConfig | None = None,
    performance: Performance | None = None,
    voice_of_merchant: dict | None = None,
    verifications: list | None = None,
    action_links: list | None = None,
    action_types: list | None = None,
    states: dict | None = None,
) -> AuditSnapshot:
    profile = copy.deepcopy(profile if profile is not None else raw_profile())
    categories = categories if categories is not None else raw_categories()
    reviews = reviews if reviews is not None else raw_reviews()
    posts = posts if posts is not None else raw_posts()
    media = media if media is not None else raw_media()
    set_raw, available = attributes if attributes is not None else raw_attributes()
    catalog = parse_catalog(categories)
    sources = {s: ok() for s in Source}
    sources[Source.PERFORMANCE] = SourceResult(SourceState.UNAVAILABLE, "performance_api_not_enabled")
    if performance is not None:
        sources[Source.PERFORMANCE] = ok()
    for src, state in (states or {}).items():
        sources[src] = SourceResult(state, "test")
    return AuditSnapshot(
        as_of=NOW,
        sources=sources,
        profile=parse_profile(profile, service_type_names=catalog.service_types),
        catalog=catalog,
        google_updated=parse_google_updated(google_updated or {}),
        attributes=parse_attributes(set_raw, available),
        reviews=Reviews(
            total_count=len(reviews) if total_reviews is None else total_reviews,
            average_rating=average_rating if reviews or total_reviews else None,
            items=[parse_review(r) for r in reviews],
        ),
        posts=Posts(items=[parse_post(p) for p in posts]),
        media=Media(owner_total=media.get("totalMediaItemCount"), items=[parse_media_item(m) for m in media.get("mediaItems", [])],
                    customer_total=customer_media),
        performance=performance,
        # GMB-AUDIT-2 defaults: a verified location in good standing with one
        # COMPLETED verification, and no action types / links.
        verification=parse_verification(
            voice_of_merchant if voice_of_merchant is not None else {"hasVoiceOfMerchant": True, "hasBusinessAuthority": True},
            [{"verifications": verifications if verifications is not None else
              [{"method": "SMS", "state": "COMPLETED", "createTime": "2025-01-05T10:00:00Z"}]}],
        ),
        action_links=parse_action_links(
            [{"placeActionLinks": action_links or []}],
            None if action_types == "unknown" else [{"placeActionTypeMetadata": [{"placeActionType": t} for t in (action_types or [])]}],
        ),
        sendlo=sendlo or SendloConfig(account_scope="openid email https://www.googleapis.com/auth/business.manage"),
    )


def performance_from(raw: dict, *, start, end, keywords: list[dict] | None = None,
                     previous_keywords: list[dict] | None = None) -> Performance:
    perf = Performance(daily=parse_daily_metrics(raw), start=start, end=end)
    perf.keywords = parse_keywords([{"searchKeywordsCounts": keywords or []}])
    perf.keyword_months = (date(2026, 7, 1), date(2026, 9, 1))
    if previous_keywords is not None:
        perf.previous_keywords = parse_keywords([{"searchKeywordsCounts": previous_keywords}])
        perf.previous_keyword_months = (date(2026, 4, 1), date(2026, 6, 1))
    return perf
