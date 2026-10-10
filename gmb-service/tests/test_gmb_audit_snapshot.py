"""GMB-AUDIT-1 parsers: tolerant of the fields Google omits (zero values,
absent sections) and never inventing data."""

from __future__ import annotations

from datetime import date

from app.services.audit.snapshot import (
    parse_attributes,
    parse_catalog,
    parse_daily_metrics,
    parse_google_updated,
    parse_keywords,
    parse_media_item,
    parse_post,
    parse_profile,
    parse_review,
)


def test_empty_profile_parses_to_nothing_set():
    p = parse_profile({})
    assert p.title is None and p.description is None and p.primary_phone is None and p.website is None
    assert p.services == [] and p.regular_periods == [] and not p.has_storefront_address
    assert p.has_voice_of_merchant is None and p.duplicate_location is None


def test_time_of_day_omits_zero_fields():
    p = parse_profile({"regularHours": {"periods": [{"openDay": "MONDAY", "openTime": {}, "closeDay": "MONDAY", "closeTime": {"hours": 24}}]}})
    assert p.regular_periods[0].open_minutes == 0 and p.regular_periods[0].close_minutes == 1440


def test_structured_service_without_catalogue_name_stays_unnamed():
    p = parse_profile({"serviceItems": [{"structuredServiceItem": {"serviceTypeId": "job_type_id:x"}}]})
    assert p.services[0].name is None and p.services[0].service_type_id == "job_type_id:x"


def test_duplicate_location_present_means_duplicate():
    assert parse_profile({"metadata": {"duplicateLocation": "locations/2"}}).duplicate_location is True


def test_catalog_and_google_updated_masks():
    c = parse_catalog([{"serviceTypes": [{"serviceTypeId": "a", "displayName": "A"}, {"serviceTypeId": "b"}],
                        "moreHoursTypes": [{"hoursTypeId": "DELIVERY"}]}])
    assert c.service_types == {"a": "A"} and c.more_hours_types == ["DELIVERY"]
    g = parse_google_updated({"diffMask": "websiteUri, phoneNumbers", "pendingMask": ""})
    assert g.diff_fields == ["phoneNumbers", "websiteUri"] and g.pending_fields == []
    g = parse_google_updated({"diffMask": "metadata,phoneNumbers,metadata.mapsUri,name", "pendingMask": "metadata"})
    assert g.diff_fields == ["phoneNumbers"] and g.pending_fields == []


def test_attribute_ids_are_normalised():
    a = parse_attributes({"attributes": [{"name": "locations/1/attributes/pay_cash", "values": [True]},
                                          {"name": "attributes/has_wifi", "values": []}]},
                         [{"parent": "attributes/pay_cash", "valueType": "BOOL"}])
    assert [(v.name, v.has_value) for v in a.set_values] == [("pay_cash", True), ("has_wifi", False)]
    assert a.available[0].name == "pay_cash"


def test_review_post_media_parsing():
    r = parse_review({"starRating": "THREE", "createTime": "2026-10-01T10:00:00Z", "reviewReply": {"comment": "Thanks", "reviewReplyState": "REJECTED", "policyViolation": {"x": 1}}})
    assert r.rating == 3 and r.reply_state == "REJECTED" and r.reply_policy_violation
    p = parse_post({"state": "LIVE", "event": {"schedule": {"endDate": {"year": 2026, "month": 9, "day": 30}}}})
    assert p.event_end == date(2026, 9, 30) and not p.has_media and p.cta_type is None
    m = parse_media_item({"mediaFormat": "PHOTO", "dimensions": {"widthPixels": "640"}})
    assert m.width == 640 and m.height is None and m.category is None


def test_daily_metrics_missing_values_are_zero_and_keywords_keep_thresholds():
    raw = {"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": [{"dailyMetric": "CALL_CLICKS", "timeSeries": {"datedValues": [
        {"date": {"year": 2026, "month": 10, "day": 1}, "value": "4"},
        {"date": {"year": 2026, "month": 10, "day": 2}},
    ]}}]}]}
    assert parse_daily_metrics(raw) == {"CALL_CLICKS": {date(2026, 10, 1): 4, date(2026, 10, 2): 0}}
    kws = parse_keywords([{"searchKeywordsCounts": [{"searchKeyword": "a", "insightsValue": {"threshold": "15"}}]}])
    assert kws[0].value is None and kws[0].threshold == 15
