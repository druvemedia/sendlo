"""GMB-AUDIT-2: compact, chart-ready summaries of Performance and search-term
data for the report. They are Google Content, so they live ONLY in the audit's
evidence tier (`gmb_audits.evidence`) — cleared by the existing retention sweep
and hidden by `evidence_available` once expired. Nothing here is scored.

Missing data stays missing: a week with no data points is `null`, never 0
(Google returns a point for every covered day; a zero day just has no value).
"""

from __future__ import annotations

from datetime import date, timedelta

from app.services.audit.snapshot import Performance

#: Chart series -> the Google DailyMetric values they sum.
SERIES = {
    "search_impressions": ("BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH"),
    "maps_impressions": ("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_MAPS"),
    "calls": ("CALL_CLICKS",),
    "website_clicks": ("WEBSITE_CLICKS",),
    "direction_requests": ("BUSINESS_DIRECTION_REQUESTS",),
    "bookings": ("BUSINESS_BOOKINGS",),
}
WEEKS = 26
KEYWORD_ROWS = 25


def _week_value(perf: Performance, metrics, start: date, end: date) -> int | None:
    covered = False
    total = 0
    for m in metrics:
        for day, value in perf.daily.get(m, {}).items():
            if start <= day <= end:
                covered = True
                total += value
    return total if covered else None


def performance_summary(perf: Performance | None) -> dict | None:
    if perf is None or not perf.end or not perf.daily:
        return None
    weeks = []
    for i in range(WEEKS - 1, -1, -1):
        w_end = perf.end - timedelta(days=7 * i)
        w_start = w_end - timedelta(days=6)
        if perf.start and w_start < perf.start:
            continue
        row = {"week_start": w_start.isoformat(), "week_end": w_end.isoformat()}
        for name, metrics in SERIES.items():
            row[name] = _week_value(perf, metrics, w_start, w_end)
        weeks.append(row)
    return {
        "granularity": "WEEK",
        "data_through": perf.end.isoformat(),
        "history_from": perf.start.isoformat() if perf.start else None,
        "series": list(SERIES),
        "weeks": weeks,
    }


def _rows(keywords) -> list[dict]:
    ranked = sorted(keywords, key=lambda k: (k.value or 0, k.threshold or 0), reverse=True)[:KEYWORD_ROWS]
    return [{"keyword": k.keyword, "impressions": k.value, "below_threshold": k.value is None, "threshold": k.threshold}
            for k in ranked]


def _months(rng) -> dict | None:
    if not rng:
        return None
    return {"from_month": rng[0].strftime("%Y-%m"), "to_month": rng[1].strftime("%Y-%m")}


def keyword_summary(perf: Performance | None) -> dict | None:
    if perf is None or perf.keyword_months is None:
        return None
    return {
        "granularity": "MONTH_RANGE",
        "current": {"months": _months(perf.keyword_months), "terms_reported": len(perf.keywords),
                    "more_terms_not_collected": perf.keywords_truncated, "top": _rows(perf.keywords)},
        "previous": None if perf.previous_keywords is None else {
            "months": _months(perf.previous_keyword_months), "terms_reported": len(perf.previous_keywords),
            "top": _rows(perf.previous_keywords),
        },
    }
