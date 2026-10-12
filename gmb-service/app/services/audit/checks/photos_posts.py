"""Photo (PHO) and Posts & Content (PST) rules.

Photo categories are Google's own `locationAssociation.category` values set at
upload — never inferred from image content. Posts come from the live
`localPosts.list`, so posts made outside Sendlo count exactly the same."""

from __future__ import annotations

import statistics

from app.services.audit.checks._util import PHONE_RE, na, norm, observed, pct, same_site
from app.services.audit.registry import Domain, Outcome, Result, Severity, check
from app.services.audit.snapshot import AuditSnapshot, Source

M = (Source.MEDIA,)
_PH = Domain.PHOTOS


def _photos(snap: AuditSnapshot):
    return [m for m in snap.media.items if (m.media_format or "PHOTO") == "PHOTO"]


def _in_category(snap: AuditSnapshot, *cats: str) -> int:
    return sum(1 for m in snap.media.items if m.category in cats)


def _uncategorised(snap: AuditSnapshot) -> int:
    """Owner media Google holds without a specific category (ADDITIONAL / unspecified)."""
    return sum(1 for m in snap.media.items if m.category in (None, "", "ADDITIONAL", "CATEGORY_UNSPECIFIED"))


def _tag_detail(n: int, tag: str, snap: AuditSnapshot) -> str:
    """AUDIT-3.4: the API only proves how photos are TAGGED. An untagged photo may still show the premises, the
    team or the logo, so a zero says "0 tagged", plus how many photos carry no category at all."""
    u = _uncategorised(snap)
    text = f"{n} photo{'' if n == 1 else 's'} tagged as {tag}"
    return text + (f"; {u} owner photo{' has' if u == 1 else 's have'} no category" if not n and u else "")


def _storefront(snap: AuditSnapshot) -> bool:
    return bool(snap.profile and snap.profile.has_storefront_address)


# ------------------------------------------------------------------- PHOTOS
@check("PHO_001", domain=_PH, area="PHOTOS", severity=Severity.HIGH, title="Owner photos are present",
       description="Photos uploaded by the business.", rule=">= 1 owner media item", evidence=("owner_media",),
       recommendation="Upload photos of your business, team and work.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_001(snap: AuditSnapshot) -> Result:
    n = snap.media.owner_total or 0
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} photos and videos uploaded by you", {"owner_media": n})


@check("PHO_002", domain=_PH, area="PHOTOS", severity=Severity.MEDIUM, title="Enough owner photos",
       description="A fuller gallery shows customers what to expect.", rule="PASS >= 10; PARTIAL 1-9",
       evidence=("owner_media",), recommendation="Build the gallery up to at least 10 good photos.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_002(snap: AuditSnapshot) -> Result:
    n = snap.media.owner_total or 0
    if not n:
        return na("No owner photos (see PHO_001)")
    return Result(Outcome.PASS if n >= 10 else Outcome.PARTIAL, f"{n} photos and videos uploaded by you", {"owner_media": n})


@check("PHO_003", domain=_PH, area="PHOTOS", severity=Severity.HIGH, title="Logo is set",
       description="A logo identifies the business on Google.", rule=">= 1 media item in category LOGO",
       evidence=("logo_items",), recommendation="Upload your logo as the profile logo.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_003(snap: AuditSnapshot) -> Result:
    n = _in_category(snap, "LOGO")
    # The API shows which photo is TAGGED as the logo, not what Google's interface displays — say exactly that.
    detail = "Logo set" if n else (_tag_detail(0, "Logo", snap) + " — check the logo shown in your Google Business Profile")
    return Result(Outcome.PASS if n else Outcome.FAIL, detail, {"logo_items": n, "uncategorised_items": _uncategorised(snap)},
                  0.9 if snap.media.truncated else 1.0)


@check("PHO_004", domain=_PH, area="PHOTOS", severity=Severity.HIGH, title="Cover photo is set",
       description="The cover photo is the first image many customers see.", rule=">= 1 media item in category COVER",
       evidence=("cover_items",), recommendation="Choose a strong cover photo.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_004(snap: AuditSnapshot) -> Result:
    n = _in_category(snap, "COVER")
    return Result(Outcome.PASS if n else Outcome.FAIL, "Cover photo set" if n else "No cover photo", {"cover_items": n}, 0.9 if snap.media.truncated else 1.0)


@check("PHO_005", domain=_PH, area="PHOTOS", severity=Severity.MEDIUM, title="Exterior photos",
       description="Photos that help customers recognise the premises.", rule="storefront businesses: >= 1 EXTERIOR photo",
       evidence=("exterior_items",), recommendation="Add photos of the outside of your premises.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_005(snap: AuditSnapshot) -> Result:
    if not _storefront(snap):
        return na("No storefront")
    n = _in_category(snap, "EXTERIOR")
    return Result(Outcome.PASS if n else Outcome.FAIL, _tag_detail(n, "Exterior", snap),
                  {"exterior_items": n, "uncategorised_items": _uncategorised(snap)})


@check("PHO_006", domain=_PH, area="PHOTOS", severity=Severity.LOW, title="Interior photos",
       description="Photos of the inside of the premises.", rule="storefront businesses: >= 1 INTERIOR photo",
       evidence=("interior_items",), recommendation="Add photos of the inside of your premises.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_006(snap: AuditSnapshot) -> Result:
    if not _storefront(snap):
        return na("No storefront")
    n = _in_category(snap, "INTERIOR")
    return Result(Outcome.PASS if n else Outcome.FAIL, _tag_detail(n, "Interior", snap),
                  {"interior_items": n, "uncategorised_items": _uncategorised(snap)})


@check("PHO_007", domain=_PH, area="PHOTOS", severity=Severity.LOW, title="Work, team or product photos",
       description="Photos of the team, products, food or work in progress.", rule=">= 1 photo in AT_WORK, TEAMS, PRODUCT, FOOD_AND_DRINK or MENU",
       evidence=("work_team_product_items",), recommendation="Add photos of your team, products or work.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_007(snap: AuditSnapshot) -> Result:
    n = _in_category(snap, "AT_WORK", "TEAMS", "PRODUCT", "FOOD_AND_DRINK", "MENU")
    return Result(Outcome.PASS if n else Outcome.FAIL, _tag_detail(n, "team, work or product", snap),
                  {"work_team_product_items": n, "uncategorised_items": _uncategorised(snap)})


@check("PHO_008", domain=_PH, area="PHOTOS", severity=Severity.MEDIUM, title="Photos are fresh",
       description="How recently the latest owner photo was added.", rule="PASS <= 90 days; PARTIAL <= 180; FAIL older",
       evidence=("days_since_last_photo",), recommendation="Add new photos regularly.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_008(snap: AuditSnapshot) -> Result:
    times = [m.create_time for m in snap.media.items if m.create_time]
    if not times:
        return na()
    days = (snap.as_of - max(times)).days
    outcome = Outcome.PASS if days <= 90 else Outcome.PARTIAL if days <= 180 else Outcome.FAIL
    return Result(outcome, f"Your newest photo was added {days} days ago", {"days_since_last_photo": days})


@check("PHO_009", domain=_PH, area="PHOTOS", severity=Severity.LOW, title="Recent photo activity",
       description="Owner photos added in the last 90 days.", rule="PASS >= 3; PARTIAL 1-2; FAIL 0",
       evidence=("photos_last_90_days",), recommendation="Add a few new photos every month.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_009(snap: AuditSnapshot) -> Result:
    if not snap.media.items:
        return na()
    n = sum(1 for m in snap.media.items if m.create_time and (snap.as_of - m.create_time).days <= 90)
    outcome = Outcome.PASS if n >= 3 else Outcome.PARTIAL if n else Outcome.FAIL
    return Result(outcome, f"You added {n} photos in the last 90 days", {"photos_last_90_days": n})


@check("PHO_010", domain=_PH, area="PHOTOS", severity=Severity.LOW, title="Photo resolution",
       description="Photos smaller than Google's recommended 720 pixels.", rule="PASS when <= 20% of photos with known size have a side < 720px",
       evidence=("low_resolution", "measured"), recommendation="Replace small or low-resolution photos.", sources=M)
def pho_010(snap: AuditSnapshot) -> Result:
    sized = [m for m in _photos(snap) if m.width and m.height]
    if not sized:
        return na("No size information")
    low = sum(1 for m in sized if min(m.width, m.height) < 720)
    return Result(Outcome.PASS if pct(low, len(sized)) <= 20 else Outcome.PARTIAL, f"{low} of {len(sized)} photos below 720 pixels",
                  {"low_resolution": low, "measured": len(sized)})


@check("PHO_011", domain=_PH, area="PHOTOS", severity=Severity.LOW, title="Owner photos keep up with customer photos",
       description="When customer photos far outnumber owner photos, customers shape how the business looks.",
       rule="PASS customer <= owner; PARTIAL <= 2x owner; FAIL above", evidence=("owner_media", "customer_media"),
       recommendation="Add your own photos so the gallery shows the business the way you want.", sources=M, sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_011(snap: AuditSnapshot) -> Result:
    owner, customer = snap.media.owner_total or 0, snap.media.customer_total
    if customer is None or customer == 0:
        return na()
    outcome = Outcome.PASS if customer <= owner else Outcome.PARTIAL if customer <= 2 * owner else Outcome.FAIL
    return Result(outcome, f"{owner} photos from you, {customer} from customers", {"owner_media": owner, "customer_media": customer})


@check("PHO_012", domain=_PH, area="PHOTOS", severity=Severity.MEDIUM, title="Logo you uploaded to Sendlo is on Google",
       description="You have a logo in Sendlo but Google shows none.", rule="Sendlo logo present -> Google LOGO media present",
       evidence=("sendlo_logo", "google_logo"), recommendation="Upload the same logo to your Google profile.",
       sources=(Source.MEDIA, Source.SENDLO_CONFIG), sendlo_action="GOOGLE_MEDIA_WRITE")
def pho_012(snap: AuditSnapshot) -> Result:
    if not snap.sendlo.has_logo:
        return na("No logo in Sendlo")
    g = _in_category(snap, "LOGO") > 0
    detail = "Logo on Google" if g else "Logo in Sendlo; no photo on Google is tagged as the logo"
    return Result(Outcome.PASS if g else Outcome.FAIL, detail, {"sendlo_logo": True, "google_logo": g})


# -------------------------------------------------------------------- POSTS
LP = (Source.LOCAL_POSTS,)
_PS = Domain.POSTS


def _live(snap: AuditSnapshot):
    return sorted((p for p in snap.posts.items if p.state == "LIVE" and p.create_time), key=lambda p: p.create_time, reverse=True)


def _conf(snap: AuditSnapshot) -> float:
    return 0.8 if snap.posts.truncated else 1.0


@check("PST_001", domain=_PS, area="POSTS", severity=Severity.HIGH, title="Google posts are published",
       description="Live posts on the profile.", rule=">= 1 LIVE post (0 -> OBSERVED on an early-stage profile)",
       evidence=("live_posts",), recommendation="Start publishing Google posts about your services, news and offers.", sources=LP,
       sendlo_action="POST_CREATION")
def pst_001(snap: AuditSnapshot) -> Result:
    n = len(_live(snap))
    if n == 0 and snap.early_stage:
        return observed("No Google posts yet — a good habit to start early", live_posts=0)
    return Result(Outcome.PASS if n else Outcome.FAIL, f"{n} posts showing on your profile", {"live_posts": n}, _conf(snap))


@check("PST_002", domain=_PS, area="POSTS", severity=Severity.HIGH, title="Latest post is recent",
       description="Days since the newest live post.", rule="PASS <= 30 days; PARTIAL <= 60; FAIL older",
       evidence=("days_since_last_post",), recommendation="Publish fresh content and keep a consistent posting schedule.", sources=LP,
       sendlo_action="POST_SERIES")
def pst_002(snap: AuditSnapshot) -> Result:
    live = _live(snap)
    if not live:
        return na("No posts showing on your profile")
    days = (snap.as_of - live[0].create_time).days
    outcome = Outcome.PASS if days <= 30 else Outcome.PARTIAL if days <= 60 else Outcome.FAIL
    return Result(outcome, f"Your latest post was {days} days ago", {"days_since_last_post": days})


@check("PST_003", domain=_PS, area="POSTS", severity=Severity.MEDIUM, title="Posting activity over 90 days",
       description="Live posts created in the last 90 days.", rule="PASS >= 6; PARTIAL 2-5; FAIL 0-1",
       evidence=("posts_last_90_days",), recommendation="Aim for at least one post every two weeks.", sources=LP, sendlo_action="POST_SERIES")
def pst_003(snap: AuditSnapshot) -> Result:
    if not snap.posts.items and snap.early_stage:
        return na()
    n = sum(1 for p in _live(snap) if (snap.as_of - p.create_time).days <= 90)
    outcome = Outcome.PASS if n >= 6 else Outcome.PARTIAL if n >= 2 else Outcome.FAIL
    return Result(outcome, f"{n} posts in the last 90 days", {"posts_last_90_days": n}, _conf(snap))


@check("PST_004", domain=_PS, area="POSTS", severity=Severity.MEDIUM, title="Posting activity over 30 days",
       description="Live posts created in the last 30 days.", rule="PASS >= 2; PARTIAL 1; FAIL 0",
       evidence=("posts_last_30_days",), recommendation="Post at least twice a month.", sources=LP, sendlo_action="POST_SERIES")
def pst_004(snap: AuditSnapshot) -> Result:
    if not snap.posts.items and snap.early_stage:
        return na()
    n = sum(1 for p in _live(snap) if (snap.as_of - p.create_time).days <= 30)
    outcome = Outcome.PASS if n >= 2 else Outcome.PARTIAL if n == 1 else Outcome.FAIL
    return Result(outcome, f"{n} posts in the last 30 days", {"posts_last_30_days": n}, _conf(snap))


@check("PST_005", domain=_PS, area="POSTS", severity=Severity.LOW, title="No long posting gaps",
       description="Longest gap between consecutive posts in the last 90 days.", rule="PASS <= 21 days; PARTIAL <= 45; FAIL longer (needs >= 2 posts)",
       evidence=("longest_gap_days",), recommendation="Schedule posts in advance so there are no long silent periods.", sources=LP, sendlo_action="POST_SERIES")
def pst_005(snap: AuditSnapshot) -> Result:
    recent = [p.create_time for p in _live(snap) if (snap.as_of - p.create_time).days <= 90]
    if len(recent) < 2:
        return na()
    points = sorted(recent) + [snap.as_of]
    gap = max((b - a).days for a, b in zip(points, points[1:]))
    outcome = Outcome.PASS if gap <= 21 else Outcome.PARTIAL if gap <= 45 else Outcome.FAIL
    return Result(outcome, f"Longest gap between posts: {gap} days", {"longest_gap_days": gap})


@check("PST_006", domain=_PS, area="POSTS", severity=Severity.HIGH, title="No rejected posts",
       description="Posts Google rejected in the last 90 days.", rule="PASS when no REJECTED post was created in the last 90 days",
       evidence=("rejected_posts",), recommendation="Check rejected posts against Google's content policy before reposting.", sources=LP,
       sendlo_action="POST_CREATION")
def pst_006(snap: AuditSnapshot) -> Result:
    if not snap.posts.items:
        return na()
    n = sum(1 for p in snap.posts.items if p.state == "REJECTED" and p.create_time and (snap.as_of - p.create_time).days <= 90)
    return Result(Outcome.PASS if not n else Outcome.FAIL, f"{n} rejected posts in the last 90 days", {"rejected_posts": n})


def _last(snap: AuditSnapshot, n: int = 10):
    return _live(snap)[:n]


@check("PST_007", domain=_PS, area="POSTS", severity=Severity.MEDIUM, title="Posts include images",
       description="Share of the last 10 live posts with media.", rule="PASS >= 70%; PARTIAL 30-69%; FAIL < 30%",
       evidence=("with_media", "posts_checked"), recommendation="Add an image to every post.", sources=LP, sendlo_action="POST_IMAGES")
def pst_007(snap: AuditSnapshot) -> Result:
    last = _last(snap)
    if not last:
        return na()
    n = sum(1 for p in last if p.has_media)
    c = pct(n, len(last))
    outcome = Outcome.PASS if c >= 70 else Outcome.PARTIAL if c >= 30 else Outcome.FAIL
    return Result(outcome, f"{n} of the last {len(last)} posts have an image", {"with_media": n, "posts_checked": len(last)})


@check("PST_008", domain=_PS, area="POSTS", severity=Severity.MEDIUM, title="Posts include a call-to-action",
       description="Share of the last 10 live posts with a button (book, call, learn more...).", rule="PASS >= 50%; PARTIAL 20-49%; FAIL < 20%",
       evidence=("with_cta", "posts_checked"), recommendation="Add a call-to-action button to posts.", sources=LP, sendlo_action="POST_CTA")
def pst_008(snap: AuditSnapshot) -> Result:
    last = _last(snap)
    if not last:
        return na()
    n = sum(1 for p in last if p.cta_type)
    c = pct(n, len(last))
    outcome = Outcome.PASS if c >= 50 else Outcome.PARTIAL if c >= 20 else Outcome.FAIL
    return Result(outcome, f"{n} of your last {len(last)} posts have a button", {"with_cta": n, "posts_checked": len(last)})


@check("PST_009", domain=_PS, area="POSTS", severity=Severity.LOW, title="Post links point to your own website",
       description="Call-to-action links going to a different site than the profile website.", rule="every CTA URL shares the website's domain",
       evidence=("off_site_links", "links"), recommendation="Point post buttons at pages on your own website.",
       sources=(Source.LOCAL_POSTS, Source.PROFILE), sendlo_action="POST_CTA")
def pst_009(snap: AuditSnapshot) -> Result:
    urls = [p.cta_url for p in _last(snap, 20) if p.cta_url]
    if not urls or not snap.profile.website:
        return na()
    off = sum(1 for u in urls if not same_site(u, snap.profile.website))
    return Result(Outcome.PASS if not off else Outcome.PARTIAL, f"{off} of {len(urls)} post links go to another site", {"off_site_links": off, "links": len(urls)})


@check("PST_010", domain=_PS, area="POSTS", severity=Severity.LOW, title="Call buttons have a phone number behind them",
       description="'Call' buttons on posts when the profile has no phone number.", rule="no CALL CTA unless a primary phone is set",
       evidence=("call_buttons", "has_primary_phone"), recommendation="Add a phone number or change the post button.",
       sources=(Source.LOCAL_POSTS, Source.PROFILE), sendlo_action="POST_CTA")
def pst_010(snap: AuditSnapshot) -> Result:
    calls = sum(1 for p in _last(snap, 20) if p.cta_type == "CALL")
    if not calls:
        return na()
    ok = bool(snap.profile.primary_phone)
    return Result(Outcome.PASS if ok else Outcome.FAIL, f"{calls} posts have a Call button; your main phone number is {'listed' if ok else 'missing'}",
                  {"call_buttons": calls, "has_primary_phone": ok})


@check("PST_011", domain=_PS, area="POSTS", severity=Severity.LOW, title="Latest post is not an expired event",
       description="The newest post advertises an event that has already ended.", rule="newest live post's event end date is not in the past",
       evidence=("latest_post_expired",), recommendation="Publish a new post so an expired event is not the latest thing customers see.",
       sources=LP, sendlo_action="POST_CREATION")
def pst_011(snap: AuditSnapshot) -> Result:
    live = _live(snap)
    if not live or not live[0].event_end:
        return na()
    expired = live[0].event_end < snap.as_of.date()
    return Result(Outcome.PARTIAL if expired else Outcome.PASS, "Latest post is an ended event" if expired else "Latest event post is current",
                  {"latest_post_expired": expired})


@check("PST_012", domain=_PS, area="POSTS", severity=Severity.MEDIUM, title="Posts have substance",
       description="Median length of the last 10 posts.", rule="PASS median >= 100 characters; PARTIAL 50-99; FAIL < 50",
       evidence=("median_length",), recommendation="Write posts with enough detail to be useful (100+ characters).", sources=LP, sendlo_action="POST_CREATION")
def pst_012(snap: AuditSnapshot) -> Result:
    lengths = [len(p.summary or "") for p in _last(snap)]
    if not lengths:
        return na()
    median = int(statistics.median(lengths))
    outcome = Outcome.PASS if median >= 100 else Outcome.PARTIAL if median >= 50 else Outcome.FAIL
    return Result(outcome, f"Typical post length: {median} characters (median)", {"median_length": median})


@check("PST_013", domain=_PS, area="POSTS", severity=Severity.MEDIUM, title="No phone numbers in post text",
       description="Google's post policy does not allow phone numbers in the post text.", rule="no phone pattern in the last 20 posts",
       evidence=("posts_with_phone",), recommendation="Use the Call button instead of writing the number in the post.", sources=LP, sendlo_action="POST_CTA")
def pst_013(snap: AuditSnapshot) -> Result:
    last = _last(snap, 20)
    if not last:
        return na()
    n = sum(1 for p in last if PHONE_RE.search(p.summary or ""))
    return Result(Outcome.PASS if not n else Outcome.FAIL, f"{n} posts contain a phone number", {"posts_with_phone": n})


@check("PST_014", domain=_PS, area="POSTS", severity=Severity.LOW, title="Posts are not repeated",
       description="Identical post text among the last 20 posts.", rule="no repeated normalized post text",
       evidence=("repeated_posts",), recommendation="Vary your posts instead of re-posting the same text.", sources=LP, sendlo_action="POST_SERIES")
def pst_014(snap: AuditSnapshot) -> Result:
    texts = [norm(p.summary) for p in _last(snap, 20) if p.summary]
    if len(texts) < 2:
        return na()
    repeated = len(texts) - len(set(texts))
    return Result(Outcome.PASS if not repeated else Outcome.PARTIAL, f"{repeated} repeated posts in the last {len(texts)}", {"repeated_posts": repeated})


@check("PST_015", domain=_PS, area="POSTS", severity=Severity.INFO, title="Post types used",
       description="Mix of update, offer and event posts.", rule="reported only", evidence=("type_counts",),
       recommendation="Offers and events can highlight timely reasons to visit.", sources=LP)
def pst_015(snap: AuditSnapshot) -> Result:
    live = _live(snap)
    if not live:
        return na()
    counts: dict[str, int] = {}
    for p in live:
        counts[p.topic_type or "STANDARD"] = counts.get(p.topic_type or "STANDARD", 0) + 1
    return observed("Post types: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())), type_counts=counts)
