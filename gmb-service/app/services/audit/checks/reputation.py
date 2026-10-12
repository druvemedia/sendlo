"""Reputation rules (REV). Read `snap.reviews` (live `reviews.list`, newest
updates first, bounded by GMB_AUDIT_REVIEW_MAX_PAGES). Total count and average
rating come from Google's own summary fields, not from the fetched pages, so
truncation never distorts them; rate-style checks over the fetched pages carry
lower confidence when the page cap was hit.

No reviewer name, photo or id is read anywhere here."""

from __future__ import annotations

import statistics
from datetime import timedelta

from app.services.audit.checks._util import EMAIL_RE, PHONE_RE, URL_RE, has_contact_details, na, norm, observed, pct
from app.services.audit.registry import Domain, Outcome, Result, Severity, check
from app.services.audit.snapshot import AuditSnapshot, Review, Source

R = (Source.REVIEWS,)
_D = Domain.REPUTATION
_EXCERPT_CHARS = 280
_MAX_EXCERPTS = 15


def _items(snap: AuditSnapshot) -> list[Review]:
    return snap.reviews.items


def _conf(snap: AuditSnapshot) -> float:
    return 0.8 if snap.reviews.truncated else 1.0


def _within(snap: AuditSnapshot, days: int, *, offset: int = 0) -> list[Review]:
    end = snap.as_of - timedelta(days=offset)
    start = end - timedelta(days=days)
    return [r for r in _items(snap) if r.create_time and start < r.create_time <= end]


def _answered(r: Review) -> bool:
    return bool(r.reply_comment)


@check("REV_001", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="Review volume",
       description="How many Google reviews the profile has.",
       rule="PASS >= 10; PARTIAL 1-9; 0 -> OBSERVED on an early-stage profile, otherwise FAIL",
       evidence=("total_reviews",), recommendation="Ask satisfied customers for reviews as part of your routine.", sources=R,
       sendlo_action="REVIEW_COLLECTOR")
def rev_001(snap: AuditSnapshot) -> Result:
    n = snap.reviews.total_count or 0
    if n == 0:
        if snap.early_stage:
            return observed("No Google reviews yet — normal for a new profile; start collecting reviews early", total_reviews=0)
        return Result(Outcome.FAIL, "No Google reviews", {"total_reviews": 0})
    return Result(Outcome.PASS if n >= 10 else Outcome.PARTIAL, f"{n} Google reviews", {"total_reviews": n})


@check("REV_002", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="Average rating",
       description="Google's average star rating for the profile.", rule="PASS >= 4.3; PARTIAL 3.8-4.29; FAIL < 3.8",
       evidence=("average_rating", "total_reviews"), recommendation="Address the issues behind negative reviews and keep collecting reviews from happy customers.",
       sources=R)
def rev_002(snap: AuditSnapshot) -> Result:
    avg = snap.reviews.average_rating
    if not snap.reviews.total_count or avg is None:
        return na("No rating yet")
    avg = round(avg, 1)
    outcome = Outcome.PASS if avg >= 4.3 else Outcome.PARTIAL if avg >= 3.8 else Outcome.FAIL
    return Result(outcome, f"Average rating {avg} from {snap.reviews.total_count} reviews", {"average_rating": avg, "total_reviews": snap.reviews.total_count})


@check("REV_003", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Recent reviews",
       description="How recently the latest review arrived.", rule="PASS newest <= 90 days; PARTIAL <= 180; FAIL older",
       evidence=("days_since_last_review",), recommendation="Keep a steady flow of new reviews by asking recent customers.", sources=R,
       sendlo_action="REVIEW_COLLECTOR")
def rev_003(snap: AuditSnapshot) -> Result:
    times = [r.create_time for r in _items(snap) if r.create_time]
    if not times:
        return na()
    days = (snap.as_of - max(times)).days
    outcome = Outcome.PASS if days <= 90 else Outcome.PARTIAL if days <= 180 else Outcome.FAIL
    return Result(outcome, f"Latest review {days} days ago", {"days_since_last_review": days})


@check("REV_004", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Review momentum",
       description="New reviews in the last 90 days compared with the 90 days before.",
       rule="PASS last >= previous and > 0; PARTIAL fewer but > 0; FAIL 0 (OBSERVED on an early-stage profile)",
       evidence=("last_90_days", "previous_90_days"), recommendation="Make asking for reviews a routine step after every visit or job.",
       sources=R, sendlo_action="REVIEW_COLLECTOR")
def rev_004(snap: AuditSnapshot) -> Result:
    if not snap.reviews.total_count:
        return na()
    recent, prior = len(_within(snap, 90)), len(_within(snap, 90, offset=90))
    values = {"last_90_days": recent, "previous_90_days": prior}
    if recent == 0:
        if snap.early_stage:
            return observed("No new reviews in the last 90 days", **values)
        return Result(Outcome.FAIL, "No new reviews in the last 90 days", values, _conf(snap))
    outcome = Outcome.PASS if recent >= prior else Outcome.PARTIAL
    return Result(outcome, f"{recent} reviews in the last 90 days vs {prior} in the 90 days before", values, _conf(snap))


@check("REV_005", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Reviews in the last 30 days",
       description="At least one new review this month.", rule="PASS >= 1 review created in the last 30 days",
       evidence=("last_30_days",), recommendation="Ask this month's customers for a review.", sources=R, sendlo_action="REVIEW_COLLECTOR")
def rev_005(snap: AuditSnapshot) -> Result:
    if not snap.reviews.total_count:
        return na()
    n = len(_within(snap, 30))
    if n == 0 and snap.early_stage:
        return observed("No reviews in the last 30 days", last_30_days=0)
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} reviews in the last 30 days", {"last_30_days": n}, _conf(snap))


@check("REV_006", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="Review response rate",
       description="Share of reviews with an owner reply.", rule="PASS >= 80%; PARTIAL 40-79%; FAIL < 40%",
       evidence=("answered", "reviews_checked", "response_rate_pct"), recommendation="Reply to every review, positive and negative.",
       sources=R, sendlo_action="REVIEW_REPLIES")
def rev_006(snap: AuditSnapshot) -> Result:
    items = _items(snap)
    if not items:
        return na()
    answered = sum(1 for r in items if _answered(r))
    rate = pct(answered, len(items))
    outcome = Outcome.PASS if rate >= 80 else Outcome.PARTIAL if rate >= 40 else Outcome.FAIL
    return Result(outcome, f"{answered} of {len(items)} reviews have a reply ({rate}%)",
                  {"answered": answered, "reviews_checked": len(items), "response_rate_pct": rate}, _conf(snap))


@check("REV_007", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="Recent review response rate",
       description="Share of reviews from the last 90 days with an owner reply.", rule="PASS >= 80%; PARTIAL 40-79%; FAIL < 40%",
       evidence=("answered", "recent_reviews", "response_rate_pct"), recommendation="Reply to new reviews within a few days.",
       sources=R, sendlo_action="REVIEW_REPLIES")
def rev_007(snap: AuditSnapshot) -> Result:
    recent = _within(snap, 90)
    if not recent:
        return na("No reviews in the last 90 days")
    answered = sum(1 for r in recent if _answered(r))
    rate = pct(answered, len(recent))
    outcome = Outcome.PASS if rate >= 80 else Outcome.PARTIAL if rate >= 40 else Outcome.FAIL
    return Result(outcome, f"{answered} of {len(recent)} recent reviews have a reply ({rate}%)",
                  {"answered": answered, "recent_reviews": len(recent), "response_rate_pct": rate})


@check("REV_008", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="Negative reviews are answered",
       description="1-2 star reviews without an owner reply.", rule="PASS when no 1-2 star review is unanswered",
       evidence=("unanswered_negative",), recommendation="Reply calmly and helpfully to every negative review.", sources=R,
       sendlo_action="REVIEW_REPLIES")
def rev_008(snap: AuditSnapshot) -> Result:
    neg = [r for r in _items(snap) if r.rating is not None and r.rating <= 2]
    if not neg:
        return na("No 1-2 star reviews")
    n = sum(1 for r in neg if not _answered(r))
    return Result(Outcome.PASS if not n else Outcome.FAIL, f"{n} of {len(neg)} negative reviews unanswered",
                  {"unanswered_negative": n, "negative_reviews": len(neg)}, _conf(snap))


@check("REV_009", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="No old unanswered negative reviews",
       description="1-2 star reviews left unanswered for more than 7 days.", rule="PASS when none older than 7 days is unanswered",
       evidence=("stale_unanswered_negative",), recommendation="Answer negative reviews within a week.", sources=R,
       sendlo_action="REVIEW_REPLIES")
def rev_009(snap: AuditSnapshot) -> Result:
    neg = [r for r in _items(snap) if r.rating is not None and r.rating <= 2 and r.create_time]
    if not neg:
        return na()
    stale = sum(1 for r in neg if not _answered(r) and (snap.as_of - r.create_time).days > 7)
    return Result(Outcome.PASS if not stale else Outcome.FAIL, f"{stale} negative reviews unanswered for over 7 days",
                  {"stale_unanswered_negative": stale}, _conf(snap))


@check("REV_010", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Recent positive reviews are answered",
       description="4-5 star reviews from the last 30 days without a reply.", rule="PASS 0; PARTIAL 1-3; FAIL > 3",
       evidence=("unanswered_positive_30d",), recommendation="Thank customers who leave positive reviews.", sources=R,
       sendlo_action="REVIEW_AUTOMATION")
def rev_010(snap: AuditSnapshot) -> Result:
    pos = [r for r in _within(snap, 30) if r.rating is not None and r.rating >= 4]
    if not pos:
        return na()
    n = sum(1 for r in pos if not _answered(r))
    outcome = Outcome.PASS if n == 0 else Outcome.PARTIAL if n <= 3 else Outcome.FAIL
    return Result(outcome, f"{n} positive reviews from the last 30 days unanswered", {"unanswered_positive_30d": n})


@check("REV_011", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Reply speed",
       description="Median days from review to the owner's reply (Google reports the reply's last edit time).",
       rule="PASS median <= 2 days; PARTIAL <= 7; FAIL > 7", evidence=("median_reply_days", "replies_measured"),
       recommendation="Aim to reply within two days.", sources=R, sendlo_action="REVIEW_REPLIES", heuristic=True)
def rev_011(snap: AuditSnapshot) -> Result:
    gaps = [(r.reply_update_time - r.create_time).total_seconds() / 86400 for r in _items(snap)
            if r.reply_update_time and r.create_time and r.reply_update_time >= r.create_time]
    if len(gaps) < 3:
        return na("Too few replies to measure")
    median = round(statistics.median(gaps), 1)
    outcome = Outcome.PASS if median <= 2 else Outcome.PARTIAL if median <= 7 else Outcome.FAIL
    return Result(outcome, f"Typical reply time: {median} days (median of {len(gaps)} replies)", {"median_reply_days": median, "replies_measured": len(gaps)}, 0.7)


@check("REV_012", domain=_D, area="REVIEWS", severity=Severity.HIGH, title="Replies accepted by Google",
       description="Owner replies Google rejected or flagged for a policy issue.", rule="PASS when no reply is REJECTED or has a policy violation",
       evidence=("rejected_replies",), recommendation="Rewrite rejected replies so they follow Google's review-reply guidelines.", sources=R,
       sendlo_action="REVIEW_REPLIES")
def rev_012(snap: AuditSnapshot) -> Result:
    replied = [r for r in _items(snap) if _answered(r)]
    if not replied:
        return na()
    n = sum(1 for r in replied if r.reply_state == "REJECTED" or r.reply_policy_violation)
    return Result(Outcome.PASS if not n else Outcome.FAIL, f"{n} replies rejected or flagged by Google", {"rejected_replies": n})


@check("REV_013", domain=_D, area="REVIEWS", severity=Severity.LOW, title="Replies not stuck in moderation",
       description="Owner replies still pending Google's moderation.", rule="PASS when no reply is PENDING",
       evidence=("pending_replies",), recommendation="If replies stay pending for long, check them against Google's guidelines.", sources=R)
def rev_013(snap: AuditSnapshot) -> Result:
    replied = [r for r in _items(snap) if _answered(r)]
    if not replied:
        return na()
    n = sum(1 for r in replied if r.reply_state == "PENDING")
    return Result(Outcome.PASS if not n else Outcome.PARTIAL, f"{n} replies waiting for Google's approval (moderation)", {"pending_replies": n})


@check("REV_014", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Share of recent negative reviews",
       description="Share of 1-2 star reviews among the last 90 days' reviews.", rule="PASS <= 10%; PARTIAL 11-20%; FAIL > 20% (needs >= 5 recent reviews)",
       evidence=("negative_pct", "recent_reviews"), recommendation="Look for the recurring causes of recent negative reviews and fix them.", sources=R)
def rev_014(snap: AuditSnapshot) -> Result:
    recent = [r for r in _within(snap, 90) if r.rating is not None]
    if len(recent) < 5:
        return na("Fewer than 5 recent reviews")
    neg = pct(sum(1 for r in recent if r.rating <= 2), len(recent))
    outcome = Outcome.PASS if neg <= 10 else Outcome.PARTIAL if neg <= 20 else Outcome.FAIL
    return Result(outcome, f"{neg}% of the last 90 days' {len(recent)} reviews are 1-2 stars", {"negative_pct": neg, "recent_reviews": len(recent)})


@check("REV_015", domain=_D, area="REVIEWS", severity=Severity.MEDIUM, title="Recent rating trend",
       description="Average rating of the last 90 days compared with the overall average.",
       rule="PASS drop <= 0.1; PARTIAL drop <= 0.3; FAIL larger drop (needs >= 5 recent reviews)",
       evidence=("recent_average", "overall_average"), recommendation="Investigate what changed recently for customers.", sources=R)
def rev_015(snap: AuditSnapshot) -> Result:
    recent = [r.rating for r in _within(snap, 90) if r.rating is not None]
    overall = snap.reviews.average_rating
    if len(recent) < 5 or overall is None:
        return na("Fewer than 5 recent reviews")
    recent_avg = round(sum(recent) / len(recent), 1)
    drop = round(overall, 1) - recent_avg
    outcome = Outcome.PASS if drop <= 0.1 else Outcome.PARTIAL if drop <= 0.3 else Outcome.FAIL
    return Result(outcome, f"Last 90 days average {recent_avg} vs overall {round(overall, 1)}", {"recent_average": recent_avg, "overall_average": round(overall, 1)})


@check("REV_016", domain=_D, area="REVIEWS", severity=Severity.INFO, title="Rating distribution",
       description="How the fetched reviews spread across 1-5 stars.", rule="reported only", evidence=("distribution",),
       recommendation="Use the distribution to see whether issues are isolated or recurring.", sources=R)
def rev_016(snap: AuditSnapshot) -> Result:
    rated = [r.rating for r in _items(snap) if r.rating]
    if not rated:
        return na()
    dist = {str(s): rated.count(s) for s in range(5, 0, -1)}
    return observed("Stars: " + ", ".join(f"{k}★ {v}" for k, v in dist.items()), distribution=dist, reviews_checked=len(rated))


@check("REV_017", domain=_D, area="REVIEWS", severity=Severity.LOW, title="Replies are substantive",
       description="Replies under 20 characters (e.g. 'Thanks!').", rule="PASS <= 20% of replies short; PARTIAL above",
       evidence=("short_replies", "replies"), recommendation="Write replies that respond to what the customer actually said.", sources=R,
       sendlo_action="REVIEW_REPLIES")
def rev_017(snap: AuditSnapshot) -> Result:
    replies = [r.reply_comment for r in _items(snap) if r.reply_comment]
    if not replies:
        return na()
    short = sum(1 for c in replies if len(c.strip()) < 20)
    return Result(Outcome.PASS if pct(short, len(replies)) <= 20 else Outcome.PARTIAL, f"{short} of {len(replies)} replies under 20 characters",
                  {"short_replies": short, "replies": len(replies)})


@check("REV_018", domain=_D, area="REVIEWS", severity=Severity.LOW, title="Replies are not copy-pasted",
       description="The same reply text used again and again.", rule="FAIL when one identical reply is used >= 3 times and on > 30% of replies; PARTIAL when used >= 3 times",
       evidence=("most_repeated_reply_uses", "replies"), recommendation="Personalise replies instead of reusing the same text.", sources=R,
       sendlo_action="REVIEW_REPLIES")
def rev_018(snap: AuditSnapshot) -> Result:
    replies = [norm(r.reply_comment) for r in _items(snap) if r.reply_comment]
    if len(replies) < 3:
        return na()
    top = max(replies.count(x) for x in set(replies))
    outcome = Outcome.FAIL if top >= 3 and pct(top, len(replies)) > 30 else Outcome.PARTIAL if top >= 3 else Outcome.PASS
    return Result(outcome, f"Most repeated reply used {top} times across {len(replies)} replies", {"most_repeated_reply_uses": top, "replies": len(replies)})


@check("REV_019", domain=_D, area="REVIEWS", severity=Severity.LOW, title="Replies contain no contact details",
       description="Phone numbers, emails or links inside replies.", rule="no reply contains a URL, email or phone pattern",
       evidence=("replies_with_contact_details",), recommendation="Keep contact details out of review replies; invite customers to get in touch instead.", sources=R)
def rev_019(snap: AuditSnapshot) -> Result:
    replies = [r.reply_comment for r in _items(snap) if r.reply_comment]
    if not replies:
        return na()
    n = sum(1 for c in replies if has_contact_details(c))
    return Result(Outcome.PASS if not n else Outcome.PARTIAL, f"{n} replies contain contact details", {"replies_with_contact_details": n})


@check("REV_020", domain=_D, area="REVIEWS", severity=Severity.LOW, title="Edited reviews got a fresh look",
       description="Reviews the customer edited after the owner replied.", rule="PASS when no review was updated > 1 day after its reply",
       evidence=("edited_after_reply",), recommendation="Re-read reviews customers edited after your reply and update your reply if needed.",
       sources=R, sendlo_action="REVIEW_REPLIES")
def rev_020(snap: AuditSnapshot) -> Result:
    replied = [r for r in _items(snap) if r.reply_update_time and r.update_time]
    if not replied:
        return na()
    n = sum(1 for r in replied if r.update_time - r.reply_update_time > timedelta(days=1))
    return Result(Outcome.PASS if not n else Outcome.PARTIAL, f"{n} reviews edited after the reply", {"edited_after_reply": n})


def _excerpt(text: str) -> str:
    # Emails before links: the link pattern would otherwise take only the domain and leave "name@".
    clean = PHONE_RE.sub("[phone]", URL_RE.sub("[link]", EMAIL_RE.sub("[email]", text.strip())))
    return clean[:_EXCERPT_CHARS]


@check("REV_021", domain=_D, area="REVIEWS", severity=Severity.INFO, title="Review text available for theme analysis",
       description="Recent review texts (without reviewer details) used to identify what customers praise and complain about.",
       rule="reported only; >= 3 reviews with text", evidence=("excerpts",),
       recommendation="Use recurring themes to decide what to fix and what to highlight.", sources=R)
def rev_021(snap: AuditSnapshot) -> Result:
    with_text = sorted((r for r in _items(snap) if r.comment and r.rating), key=lambda r: r.create_time or snap.as_of, reverse=True)
    if len(with_text) < 3:
        return na("Too few written reviews")
    picked = with_text[:_MAX_EXCERPTS]
    excerpts = [{"ref": f"R{i + 1}", "rating": r.rating, "text": _excerpt(r.comment)} for i, r in enumerate(picked)]
    return observed(f"{len(excerpts)} recent written reviews available for theme analysis", excerpts=excerpts)
