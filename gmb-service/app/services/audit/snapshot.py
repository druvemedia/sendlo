"""Normalized audit input. Checks read ONLY these dataclasses — never raw Google
JSON — so the deterministic engine is pure and every rule is unit-testable
with hand-built snapshots. The `parse_*` functions are the single place that
knows Google's response shapes for the audit (all verified against Google's
reference docs; tolerant of absent fields, which Google omits freely).

Everything here is held in memory for one audit run only. What gets persisted
is decided by the engine/service (see `GmbAudit`'s retention boundary).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import date, datetime

from app.services.google_client import parse_star_rating


class Source(str, enum.Enum):
    PROFILE = "PROFILE"
    CATEGORIES = "CATEGORIES"
    GOOGLE_UPDATED = "GOOGLE_UPDATED"
    ATTRIBUTES = "ATTRIBUTES"
    REVIEWS = "REVIEWS"
    LOCAL_POSTS = "LOCAL_POSTS"
    MEDIA = "MEDIA"
    PERFORMANCE = "PERFORMANCE"
    VERIFICATION = "VERIFICATION"  # GMB-AUDIT-2: Verifications API (read-only)
    ACTION_LINKS = "ACTION_LINKS"  # GMB-AUDIT-2: Place Actions API (read-only)
    SENDLO_CONFIG = "SENDLO_CONFIG"


#: Owner-facing name of each source ("where did this finding come from").
SOURCE_LABELS = {
    Source.PROFILE: "Google Business Profile",
    Source.CATEGORIES: "Google Business Profile categories",
    Source.GOOGLE_UPDATED: "Google Business Profile (Google updates)",
    Source.ATTRIBUTES: "Google Attributes",
    Source.REVIEWS: "Google Reviews",
    Source.LOCAL_POSTS: "Google Local Posts",
    Source.MEDIA: "Google Media",
    Source.PERFORMANCE: "Google Performance",
    Source.VERIFICATION: "Google Business Profile verification",
    Source.ACTION_LINKS: "Google booking and ordering links",
    Source.SENDLO_CONFIG: "Sendlo configuration",
}


class SourceState(str, enum.Enum):
    OK = "OK"
    TRUNCATED = "TRUNCATED"  # data is real but incomplete (page cap reached)
    FAILED = "FAILED"  # the call failed this run
    UNAVAILABLE = "UNAVAILABLE"  # not enabled/authorized for this project or location
    SKIPPED = "SKIPPED"  # a prerequisite source failed, so it was not attempted

    @property
    def usable(self) -> bool:
        return self in (SourceState.OK, SourceState.TRUNCATED)


@dataclass
class SourceResult:
    state: SourceState
    reason: str | None = None  # classified, value-free (never a URL, token or Google body)
    fetched_at: datetime | None = None

    @property
    def confidence(self) -> float:
        return {SourceState.OK: 1.0, SourceState.TRUNCATED: 0.8}.get(self.state, 0.0)

    def as_dict(self) -> dict:
        return {
            "state": self.state.value,
            "reason": self.reason,
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
        }


# ---------------------------------------------------------------- dataclasses
@dataclass
class Period:
    open_day: str
    open_minutes: int  # minutes after 00:00; 24:00 -> 1440
    close_day: str
    close_minutes: int


@dataclass
class SpecialPeriod:
    start: date | None
    end: date | None
    closed: bool


@dataclass
class ServiceItem:
    kind: str  # "structured" | "free_form"
    name: str | None  # free-form label, or resolved structured display name
    description: str | None
    service_type_id: str | None
    category: str | None
    has_price: bool


@dataclass
class Category:
    name: str  # "categories/gcid:..."
    display_name: str | None


@dataclass
class Profile:
    title: str | None = None
    description: str | None = None
    language_code: str | None = None
    primary_phone: str | None = None
    additional_phones: list[str] = field(default_factory=list)
    website: str | None = None
    address_lines: list[str] = field(default_factory=list)
    locality: str | None = None
    administrative_area: str | None = None
    postal_code: str | None = None
    region_code: str | None = None
    has_storefront_address: bool = False
    service_area_type: str | None = None  # CUSTOMER_LOCATION_ONLY | CUSTOMER_AND_BUSINESS_LOCATION
    service_area_places: int = 0
    opening_date: date | None = None
    open_status: str | None = None
    primary_category: Category | None = None
    additional_categories: list[Category] = field(default_factory=list)
    regular_periods: list[Period] = field(default_factory=list)
    has_regular_hours: bool = False
    special_periods: list[SpecialPeriod] = field(default_factory=list)
    more_hours_type_ids: list[str] = field(default_factory=list)
    services: list[ServiceItem] = field(default_factory=list)
    # metadata
    has_voice_of_merchant: bool | None = None
    duplicate_location: bool | None = None
    has_google_updated: bool | None = None
    has_pending_edits: bool | None = None
    can_operate_local_post: bool | None = None
    can_modify_service_list: bool | None = None
    maps_uri: str | None = None
    new_review_uri: str | None = None


@dataclass
class CategoryCatalog:
    """Google's own catalogue for the profile's categories (`categories.batchGet`)."""

    service_types: dict[str, str] = field(default_factory=dict)  # serviceTypeId -> displayName
    more_hours_types: list[str] = field(default_factory=list)


@dataclass
class GoogleUpdated:
    diff_fields: list[str] = field(default_factory=list)
    pending_fields: list[str] = field(default_factory=list)


@dataclass
class AttributeValue:
    name: str
    value_type: str | None
    has_value: bool


@dataclass
class AvailableAttribute:
    name: str
    value_type: str | None
    group: str | None
    deprecated: bool
    display_name: str | None = None


@dataclass
class Attributes:
    set_values: list[AttributeValue] = field(default_factory=list)
    available: list[AvailableAttribute] = field(default_factory=list)


@dataclass
class Review:
    rating: int | None
    create_time: datetime | None
    update_time: datetime | None
    comment: str | None
    reply_comment: str | None
    reply_update_time: datetime | None
    reply_state: str | None
    reply_policy_violation: bool
    media_count: int


@dataclass
class Reviews:
    total_count: int | None = None
    average_rating: float | None = None
    items: list[Review] = field(default_factory=list)
    truncated: bool = False


@dataclass
class LocalPost:
    state: str | None
    topic_type: str | None
    create_time: datetime | None
    update_time: datetime | None
    summary: str | None
    has_media: bool
    cta_type: str | None
    cta_url: str | None
    event_end: date | None


@dataclass
class Posts:
    items: list[LocalPost] = field(default_factory=list)
    truncated: bool = False


@dataclass
class MediaItem:
    media_format: str | None
    category: str | None
    create_time: datetime | None
    width: int | None
    height: int | None


@dataclass
class Media:
    owner_total: int | None = None
    items: list[MediaItem] = field(default_factory=list)
    customer_total: int | None = None
    truncated: bool = False


@dataclass
class Keyword:
    keyword: str
    value: int | None  # None when Google reports only a threshold
    threshold: int | None


@dataclass
class Performance:
    daily: dict[str, dict[date, int]] = field(default_factory=dict)  # metric -> {date: value}
    start: date | None = None
    end: date | None = None
    # Search keywords keep Google's MONTHLY granularity: one total per term for
    # each requested month range (never split into days).
    keywords: list[Keyword] = field(default_factory=list)  # current period
    keyword_months: tuple[date, date] | None = None  # (first month, last month) inclusive
    previous_keywords: list[Keyword] | None = None  # the preceding equal period; None = not collected
    previous_keyword_months: tuple[date, date] | None = None
    # Google sorts terms by count with every exact count first (live-verified
    # 2026-10-10), so a page cap only drops thresholded long-tail terms.
    keywords_truncated: bool = False
    previous_keywords_truncated: bool = False


@dataclass
class VerificationRecord:
    method: str | None
    state: str | None
    create_time: datetime | None


@dataclass
class Verification:
    """Verifications API state. `action` is Google's single recommended step to
    gain/keep control of the listing, or None when it reports none."""

    has_voice_of_merchant: bool = False
    has_business_authority: bool = False
    action: str | None = None  # WAIT_FOR_VOICE_OF_MERCHANT | VERIFY | RESOLVE_OWNERSHIP_CONFLICT | COMPLY_WITH_GUIDELINES
    has_pending_verification: bool = False
    compliance_reason: str | None = None  # RecommendationReason enum
    history: list[VerificationRecord] | None = None  # None = history not collected


@dataclass
class ActionLink:
    action_type: str
    provider_type: str | None
    uri: str
    is_preferred: bool
    is_editable: bool


@dataclass
class ActionLinks:
    applicable_types: list[str] | None = None  # None = Google did not say which types apply
    links: list[ActionLink] = field(default_factory=list)


@dataclass
class SendloConfig:
    """Sendlo-owned data only. Optional enrichment: an empty one is normal for a
    business that has never configured Sendlo, and every check reading it
    returns NA then — it never lowers a score."""

    business_name: str | None = None
    category: str | None = None
    language: str | None = None
    owner_services: list[str] = field(default_factory=list)
    has_logo: bool = False
    account_scope: str | None = None
    location_enabled: bool = False
    review_sync_status: str | None = None
    profile_sync_status: str | None = None


@dataclass
class AuditSnapshot:
    as_of: datetime
    sources: dict[Source, SourceResult]
    profile: Profile | None = None
    catalog: CategoryCatalog | None = None
    google_updated: GoogleUpdated | None = None
    attributes: Attributes | None = None
    reviews: Reviews | None = None
    posts: Posts | None = None
    media: Media | None = None
    performance: Performance | None = None
    verification: Verification | None = None
    action_links: ActionLinks | None = None
    sendlo: SendloConfig | None = None

    def usable(self, source: Source) -> bool:
        result = self.sources.get(source)
        return result is not None and result.state.usable

    @property
    def early_stage(self) -> bool:
        """A young profile. Volume/recency checks then record an OBSERVED
        outcome instead of failing — "missing because new" is not "missing
        despite an established profile". A known opening date decides on its
        own (within the last 12 months); without one, a profile with no
        reviews at all is treated as early-stage."""
        if self.profile and self.profile.opening_date:
            return (self.as_of.date() - self.profile.opening_date).days <= 365
        return bool(self.reviews is not None and (self.reviews.total_count or 0) == 0)


# -------------------------------------------------------------------- parsing
def parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_date(value) -> date | None:
    if not isinstance(value, dict):
        return None
    try:
        year, month, day = int(value.get("year") or 0), int(value.get("month") or 0), int(value.get("day") or 0)
        if not year or not month:
            return None
        return date(year, month, day or 1)
    except (TypeError, ValueError):
        return None


def _minutes(value) -> int:
    if not isinstance(value, dict):
        return 0
    return int(value.get("hours") or 0) * 60 + int(value.get("minutes") or 0)


def _category(raw) -> Category | None:
    if not isinstance(raw, dict) or not raw.get("name"):
        return None
    return Category(name=str(raw["name"]), display_name=raw.get("displayName"))


def parse_profile(raw: dict, *, service_type_names: dict[str, str] | None = None) -> Profile:
    names = service_type_names or {}
    phones = raw.get("phoneNumbers") or {}
    address = raw.get("storefrontAddress") or {}
    area = raw.get("serviceArea") or {}
    open_info = raw.get("openInfo") or {}
    metadata = raw.get("metadata") or {}
    categories = raw.get("categories") or {}
    hours = raw.get("regularHours") or {}
    special = raw.get("specialHours") or {}

    services: list[ServiceItem] = []
    for item in raw.get("serviceItems") or []:
        if not isinstance(item, dict):
            continue
        has_price = isinstance(item.get("price"), dict) and bool(item["price"])
        structured = item.get("structuredServiceItem")
        free_form = item.get("freeFormServiceItem")
        if isinstance(structured, dict) and structured.get("serviceTypeId"):
            type_id = str(structured["serviceTypeId"])
            services.append(ServiceItem("structured", names.get(type_id), structured.get("description"), type_id, None, has_price))
        elif isinstance(free_form, dict):
            label = free_form.get("label") or {}
            services.append(
                ServiceItem("free_form", label.get("displayName"), label.get("description"), None, free_form.get("category"), has_price)
            )

    periods = [
        Period(
            open_day=str(p.get("openDay") or ""),
            open_minutes=_minutes(p.get("openTime")),
            close_day=str(p.get("closeDay") or p.get("openDay") or ""),
            close_minutes=_minutes(p.get("closeTime")),
        )
        for p in hours.get("periods") or []
        if isinstance(p, dict)
    ]
    special_periods = [
        SpecialPeriod(parse_date(p.get("startDate")), parse_date(p.get("endDate")) or parse_date(p.get("startDate")), bool(p.get("closed")))
        for p in special.get("specialHourPeriods") or []
        if isinstance(p, dict)
    ]
    duplicate = metadata.get("duplicateLocation")
    return Profile(
        title=raw.get("title") or None,
        description=((raw.get("profile") or {}).get("description") or None),
        language_code=raw.get("languageCode"),
        primary_phone=phones.get("primaryPhone") or None,
        additional_phones=[p for p in phones.get("additionalPhones") or [] if p],
        website=raw.get("websiteUri") or None,
        address_lines=[line for line in address.get("addressLines") or [] if line],
        locality=address.get("locality") or None,
        administrative_area=address.get("administrativeArea") or None,
        postal_code=address.get("postalCode") or None,
        region_code=address.get("regionCode") or area.get("regionCode") or None,
        has_storefront_address=bool(address.get("addressLines") or address.get("locality")),
        service_area_type=area.get("businessType") or None,
        service_area_places=len(((area.get("places") or {}).get("placeInfos")) or []),
        opening_date=parse_date(open_info.get("openingDate")),
        open_status=open_info.get("status") or None,
        primary_category=_category(categories.get("primaryCategory")),
        additional_categories=[c for c in (_category(x) for x in categories.get("additionalCategories") or []) if c],
        regular_periods=periods,
        has_regular_hours=bool(periods),
        special_periods=special_periods,
        more_hours_type_ids=[str(m.get("hoursTypeId")) for m in raw.get("moreHours") or [] if isinstance(m, dict) and m.get("hoursTypeId")],
        services=services,
        has_voice_of_merchant=metadata.get("hasVoiceOfMerchant"),
        duplicate_location=bool(duplicate) if "duplicateLocation" in metadata else None,
        has_google_updated=metadata.get("hasGoogleUpdated"),
        has_pending_edits=metadata.get("hasPendingEdits"),
        can_operate_local_post=metadata.get("canOperateLocalPost"),
        can_modify_service_list=metadata.get("canModifyServiceList"),
        maps_uri=metadata.get("mapsUri"),
        new_review_uri=metadata.get("newReviewUri"),
    )


def parse_catalog(categories: list[dict]) -> CategoryCatalog:
    catalog = CategoryCatalog()
    for cat in categories:
        if not isinstance(cat, dict):
            continue
        for st in cat.get("serviceTypes") or []:
            if isinstance(st, dict) and st.get("serviceTypeId") and st.get("displayName"):
                catalog.service_types[str(st["serviceTypeId"])] = str(st["displayName"])
        for mh in cat.get("moreHoursTypes") or []:
            if isinstance(mh, dict) and mh.get("hoursTypeId"):
                catalog.more_hours_types.append(str(mh["hoursTypeId"]))
    return catalog


def _mask(value) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return []
    return sorted({part.strip() for part in value.split(",") if part.strip()})


# Output-only `Location` fields: Google lists them in `diffMask` (seen live 2026-10-10:
# "metadata,phoneNumbers"), but the owner cannot review or accept them, so they are
# never "Google updates awaiting review".
_OUTPUT_ONLY_FIELDS = ("metadata", "name")


def _reviewable(fields: list[str]) -> list[str]:
    return [f for f in fields if f.split(".", 1)[0] not in _OUTPUT_ONLY_FIELDS]


def parse_google_updated(raw: dict) -> GoogleUpdated:
    return GoogleUpdated(
        diff_fields=_reviewable(_mask(raw.get("diffMask"))),
        pending_fields=_reviewable(_mask(raw.get("pendingMask"))),
    )


def parse_attributes(set_raw: dict, available_raw: list[dict]) -> Attributes:
    values = []
    for a in (set_raw or {}).get("attributes") or []:
        if not isinstance(a, dict) or not a.get("name"):
            continue
        has_value = bool(a.get("values") or a.get("uriValues") or a.get("repeatedEnumValue"))
        values.append(AttributeValue(_attr_id(a["name"]), a.get("valueType"), has_value))
    available = [
        AvailableAttribute(_attr_id(m["parent"]), m.get("valueType"), m.get("groupDisplayName"), bool(m.get("deprecated")),
                           m.get("displayName") if isinstance(m.get("displayName"), str) else None)
        for m in available_raw or []
        if isinstance(m, dict) and m.get("parent")
    ]
    return Attributes(set_values=values, available=available)


def _attr_id(name: str) -> str:
    # "locations/1/attributes/has_wheelchair_accessible_entrance" or "attributes/x" -> "x"
    return str(name).rsplit("/", 1)[-1]


def parse_review(raw: dict) -> Review:
    reply = raw.get("reviewReply") or {}
    return Review(
        rating=parse_star_rating(raw.get("starRating")),
        create_time=parse_time(raw.get("createTime")),
        update_time=parse_time(raw.get("updateTime")),
        comment=(raw.get("comment") or None),
        reply_comment=(reply.get("comment") or None),
        reply_update_time=parse_time(reply.get("updateTime")),
        reply_state=reply.get("reviewReplyState"),
        reply_policy_violation=bool(reply.get("policyViolation")),
        media_count=len(raw.get("reviewMediaItems") or []),
    )


def parse_post(raw: dict) -> LocalPost:
    cta = raw.get("callToAction") or {}
    schedule = (raw.get("event") or {}).get("schedule") or {}
    return LocalPost(
        state=raw.get("state"),
        topic_type=raw.get("topicType"),
        create_time=parse_time(raw.get("createTime")),
        update_time=parse_time(raw.get("updateTime")),
        summary=raw.get("summary") or None,
        has_media=bool(raw.get("media")),
        cta_type=cta.get("actionType") or None,
        cta_url=cta.get("url") or None,
        event_end=parse_date(schedule.get("endDate")),
    )


def parse_media_item(raw: dict) -> MediaItem:
    dims = raw.get("dimensions") or {}
    assoc = raw.get("locationAssociation") or {}
    return MediaItem(
        media_format=raw.get("mediaFormat"),
        category=assoc.get("category"),
        create_time=parse_time(raw.get("createTime")),
        width=_int_or_none(dims.get("widthPixels")),
        height=_int_or_none(dims.get("heightPixels")),
    )


def _int_or_none(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_daily_metrics(raw: dict) -> dict[str, dict[date, int]]:
    out: dict[str, dict[date, int]] = {}
    for multi in raw.get("multiDailyMetricTimeSeries") or []:
        for series in (multi or {}).get("dailyMetricTimeSeries") or []:
            metric = (series or {}).get("dailyMetric")
            if not metric:
                continue
            bucket = out.setdefault(str(metric), {})
            for point in ((series.get("timeSeries") or {}).get("datedValues")) or []:
                day = parse_date((point or {}).get("date"))
                if day is not None:
                    bucket[day] = bucket.get(day, 0) + (_int_or_none(point.get("value")) or 0)
    return out


def parse_keywords(raw_pages: list[dict]) -> list[Keyword]:
    keywords = []
    for page in raw_pages:
        for item in (page or {}).get("searchKeywordsCounts") or []:
            if not isinstance(item, dict) or not item.get("searchKeyword"):
                continue
            value = (item.get("insightsValue") or {})
            keywords.append(Keyword(str(item["searchKeyword"]), _int_or_none(value.get("value")), _int_or_none(value.get("threshold"))))
    return keywords


# ------------------------------------------------------------ GMB-AUDIT-2 parsing
_VOM_ACTIONS = (
    ("waitForVoiceOfMerchant", "WAIT_FOR_VOICE_OF_MERCHANT"),
    ("verify", "VERIFY"),
    ("resolveOwnershipConflict", "RESOLVE_OWNERSHIP_CONFLICT"),
    ("complyWithGuidelines", "COMPLY_WITH_GUIDELINES"),
)


def parse_verification(state: dict, history_pages: list[dict] | None) -> Verification:
    """Proto3 JSON omits false booleans, so an absent flag is False (never None)."""
    state = state if isinstance(state, dict) else {}
    action = next((code for key, code in _VOM_ACTIONS if isinstance(state.get(key), dict)), None)
    verify = state.get("verify") if isinstance(state.get("verify"), dict) else {}
    comply = state.get("complyWithGuidelines") if isinstance(state.get("complyWithGuidelines"), dict) else {}
    history = None
    if history_pages is not None:
        history = []
        for page in history_pages:
            for v in (page or {}).get("verifications") or []:
                if isinstance(v, dict):
                    history.append(VerificationRecord(v.get("method"), v.get("state"), parse_time(v.get("createTime"))))
    return Verification(
        has_voice_of_merchant=state.get("hasVoiceOfMerchant") is True,
        has_business_authority=state.get("hasBusinessAuthority") is True,
        action=action,
        has_pending_verification=verify.get("hasPendingVerification") is True,
        compliance_reason=comply.get("recommendationReason") if isinstance(comply.get("recommendationReason"), str) else None,
        history=history,
    )


def parse_action_links(link_pages: list[dict], type_pages: list[dict] | None) -> ActionLinks:
    links = []
    for page in link_pages:
        for raw in (page or {}).get("placeActionLinks") or []:
            if not isinstance(raw, dict) or not raw.get("placeActionType") or not isinstance(raw.get("uri"), str):
                continue
            links.append(ActionLink(str(raw["placeActionType"]), raw.get("providerType"), raw["uri"],
                                    raw.get("isPreferred") is True, raw.get("isEditable") is True))
    applicable = None
    if type_pages is not None:
        applicable = sorted({
            str(m["placeActionType"])
            for page in type_pages for m in (page or {}).get("placeActionTypeMetadata") or []
            if isinstance(m, dict) and m.get("placeActionType") and m["placeActionType"] != "PLACE_ACTION_TYPE_UNSPECIFIED"
        })
    return ActionLinks(applicable_types=applicable, links=links)
