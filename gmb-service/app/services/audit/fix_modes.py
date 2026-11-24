"""GMB-AUTOFIX-P1: how an Action Center item can be resolved TODAY — a static, deterministic table.

Every catalogue check has exactly one entry (tested). The table never calls Google or an AI provider, never reads
the audit's evidence, and never changes anything: it tells the owner where the fix happens.

Modes (the names are the ones in `docs/audits/AI_GMB_AUDIT_AUTOFIX_READINESS.md` §7.2):

  GUIDED_EXISTING  an existing Sendlo workflow resolves it (reply to reviews, create posts, upload photos, …).
                   Sendlo writes to Google only through that workflow's own, already-consented steps.
  MANUAL_OUTSIDE   the owner makes the change in Google Business Profile; `manual.steps` says how. Includes every
                   change Sendlo must never make (business name, primary category, address, open/closed status,
                   verification, Google-made edits — owner decision D5).
  NONE             informational only (observed trends, reported facts); never raised as an action.

An entry may carry BOTH a workflow and manual steps: the workflow is the primary path for GUIDED_EXISTING, the
manual steps a fallback (or a related Sendlo screen for MANUAL_OUTSIDE). A GUIDED_EXISTING workflow that is not
available on this deployment (its feature flag is off) is reported with `available: false` and the response's
`mode` falls back to MANUAL_OUTSIDE, which is why every flag-gated workflow must have manual steps (tested).

Deliberately absent: anything "planned". Fix modes for P2–P4 (AI proposals, owner-entered facts written by Sendlo)
are added only when that phase ships, so no client can read a capability that does not exist yet.

Review requests never point at the Review Collector (owner decision D3) and their guidance follows Google's
policy: ask every customer, no incentives, no requested wording or rating.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.audit.catalog import CATALOG_BY_ID
from app.services.audit.registry import SENDLO_ACTIONS, SUSPENDED_SENDLO_ACTIONS

GUIDED_EXISTING = "GUIDED_EXISTING"
MANUAL_OUTSIDE = "MANUAL_OUTSIDE"
NONE = "NONE"
MODES = (GUIDED_EXISTING, MANUAL_OUTSIDE, NONE)
#: GMB-AUTOFIX-P2: reported INSTEAD of the static mode for the description checks, only while GMB_FIX_ENABLED.
#: Never part of the static table (which stays the source of truth whenever the flag is off).
AI_PROPOSAL = "AI_PROPOSAL"
AI_PROPOSAL_CHECKS = frozenset({"PRF_002", "PRF_003", "PRF_004", "PRF_005", "REL_001", "REL_002", "REL_003"})

#: Google's own entry point for managing a Business Profile (a fixed, public URL — never a per-location link).
GOOGLE_BUSINESS_PROFILE_URL = "https://business.google.com/"

_OPEN = ("Open your Business Profile on Google: search for your business name on Google while signed in to the "
         "account that manages it, or go to business.google.com.")


@dataclass(frozen=True)
class Workflow:
    key: str
    label: str
    #: Settings attribute that must be truthy for the workflow to be usable on this deployment, or None.
    flag: str | None = None


WORKFLOWS: dict[str, Workflow] = {w.key: w for w in (
    Workflow("REVIEW_REPLIES", "Reply to reviews in Sendlo"),
    Workflow("REVIEW_AUTOMATION", "Set up automatic replies to 4–5 star reviews"),
    Workflow("POSTS", "Create a Google post in Sendlo"),
    Workflow("POST_SERIES", "Schedule regular posts in Sendlo"),
    Workflow("LOCATION_PHOTOS", "Upload photos to Google with Sendlo", flag="gmb_location_photos_enabled"),
    Workflow("OWNER_SERVICES", "Review your services in Sendlo"),
    Workflow("BUSINESS_CONTEXT", "Update your business details in Sendlo"),
    Workflow("GOOGLE_RECONNECT", "Reconnect Google in Sendlo"),
)}

#: Manual guidance: fixed Sendlo text, no Google values. Menu names on Google change over time, so steps name the
#: section ("Edit profile", "Hours") rather than exact buttons.
GUIDANCE: dict[str, tuple[str, ...]] = {
    "BUSINESS_NAME": (
        _OPEN,
        "Check that the name matches your real-world name: the one on your signage, website and documents.",
        "Remove anything that is not part of that name, such as a location, services, keywords or a tagline. Google "
        "does not allow them and may suspend a profile that uses them.",
        "Changing the name may make Google ask you to verify the business again. Sendlo never changes your business "
        "name.",
    ),
    "CATEGORIES": (
        _OPEN,
        "Go to Edit profile and find the business category.",
        "Choose the primary category that best describes your core business.",
        "Add other categories only for what your business really is, using as few as you need. Categories are not "
        "keywords.",
        "Sendlo never changes your categories.",
    ),
    "DESCRIPTION": (
        _OPEN,
        "Go to Edit profile and open the description.",
        "In your own words, say what you do, the main services you offer and the area you serve.",
        "Keep it under 750 characters, with no links, phone numbers, prices or promotions, and don't repeat keywords "
        "or place names.",
    ),
    "PHONE": (
        _OPEN,
        "Go to Edit profile, then Contact, and check the phone number.",
        "Use a number that reaches this location directly and that you control.",
    ),
    "WEBSITE": (
        _OPEN,
        "Go to Edit profile, then Contact, and check the website.",
        "Use your own website's secure (https) address for this location — not a social media page or a link that "
        "redirects somewhere else.",
    ),
    "ADDRESS": (
        _OPEN,
        "Go to Edit profile, then Location, and check the address.",
        "Use the exact address where you serve customers. If customers don't visit you, remove the address and set "
        "a service area instead.",
        "Changing the address may make Google ask you to verify the business again. Sendlo never changes your "
        "address.",
    ),
    "SERVICE_AREA": (
        _OPEN,
        "Go to Edit profile, then Location, and open the service area.",
        "List the cities or areas you actually serve (Google allows up to 20).",
    ),
    "HOURS": (
        _OPEN,
        "Go to Edit profile, then Hours.",
        "Set the hours when customers can visit or contact you, and check every day of the week.",
    ),
    "SPECIAL_HOURS": (
        _OPEN,
        "Go to Edit profile, then Hours, and add special hours.",
        "Add holiday and other one-off hours before the date, so customers see the right times.",
    ),
    "MORE_HOURS": (
        _OPEN,
        "Go to Edit profile, then Hours, and add more hours.",
        "Add hours for things such as delivery, takeout or appointments, where Google offers them for your category.",
    ),
    "OPENING_DATE": (
        _OPEN,
        "Go to Edit profile and set the opening date.",
    ),
    "ATTRIBUTES": (
        _OPEN,
        "Go to Edit profile and open the section with details about your business (often called More or About).",
        "Answer the questions that are true for your business, such as accessibility, payment and service options.",
    ),
    "BOOKING_LINKS": (
        _OPEN,
        "Find the booking or ordering links in your profile.",
        "Add a secure (https) link for each booking or ordering action Google offers for your business, and mark the one "
        "you prefer customers to use.",
    ),
    "SERVICES": (
        _OPEN,
        "Go to Edit profile, then Services.",
        "Add each service you really offer, with a short description. Keep service names plain — no place names or "
        "promotions.",
    ),
    "CLOSED_STATUS": (
        _OPEN,
        "Go to Edit profile, then Hours, and check whether the business is shown as open, temporarily closed or "
        "permanently closed.",
        "Only mark the business closed if it really is. Sendlo never changes this status.",
    ),
    "VERIFICATION": (
        _OPEN,
        "Follow the verification or ownership steps Google shows for this profile.",
        "Only the owner can start verification with Google — Sendlo cannot do it for you.",
    ),
    "GOOGLE_ACTION_REQUIRED": (
        _OPEN,
        "Follow the instructions Google shows. If Google asks you to update information to meet its guidelines, "
        "make those changes in the profile.",
    ),
    "DUPLICATE": (
        "Search Google Maps for other listings of this business at the same location.",
        "If you find a duplicate, contact Google Business Profile support to have the listings merged or removed.",
    ),
    "GOOGLE_UPDATES": (
        _OPEN,
        "Review each change Google has suggested for your profile, then accept it or correct it.",
        "Sendlo never accepts or undoes Google's changes for you.",
    ),
    "POSTING_BLOCKED": (
        _OPEN,
        "Check for any verification or policy notice from Google and follow its instructions. Google posts become "
        "available again once Google allows posting on the profile.",
    ),
    "REVIEWS_ASK": (
        "Ask each customer for a review — not only the customers you expect to be happy.",
        "Share your Google review link: in your Business Profile on Google, choose the option to ask for reviews.",
        "Never offer discounts, gifts or other rewards for reviews, and never ask for particular wording or a "
        "particular star rating.",
    ),
    "REPLY_MODERATION": (
        "Google is still checking some of your replies. Google says this can take up to 30 days.",
        "Check again later. If Google doesn't approve a reply, edit it and publish it again.",
    ),
    "PHOTOS": (
        _OPEN,
        "Choose the option to add photos.",
        "Upload real, recent photos of your premises, team and work. Don't use stock images or AI-generated images.",
    ),
    "LOGO_COVER": (
        _OPEN,
        "Choose the option to add photos, then set your logo and your cover photo.",
        "Sendlo does not set your logo or cover photo.",
    ),
    "SEARCH_RELEVANCE": (
        "Make sure your description and services clearly say what you do and the area you serve, in the words "
        "your customers use.",
        "Never add search terms to your business name.",
    ),
}


@dataclass(frozen=True)
class FixSpec:
    mode: str
    workflow: str | None = None
    guidance: str | None = None


def _g(workflow: str, guidance: str | None = None) -> FixSpec:
    return FixSpec(GUIDED_EXISTING, workflow, guidance)


def _m(guidance: str, workflow: str | None = None) -> FixSpec:
    return FixSpec(MANUAL_OUTSIDE, workflow, guidance)


_INFO = FixSpec(NONE)


def _same(spec: FixSpec, *check_ids: str) -> dict[str, FixSpec]:
    return {c: spec for c in check_ids}


FIX_MODES: dict[str, FixSpec] = {
    # --- RISK: always the owner, on Google (except Sendlo's own connection) ---
    **_same(_m("CLOSED_STATUS"), "RSK_001", "RSK_002"),
    **_same(_m("VERIFICATION"), "RSK_003", "RSK_011"),
    "RSK_004": _m("DUPLICATE"),
    "RSK_005": _m("GOOGLE_UPDATES"),
    "RSK_006": _m("POSTING_BLOCKED"),
    "RSK_007": _m("BUSINESS_NAME"),
    **_same(_g("GOOGLE_RECONNECT"), "RSK_008", "RSK_009"),
    "RSK_010": _m("GOOGLE_ACTION_REQUIRED"),
    **_same(_INFO, "RSK_012", "VER_001"),
    # --- PROFILE ---
    **_same(_m("BOOKING_LINKS"), "ACT_001", "ACT_002", "ACT_003"),
    "ACT_004": _INFO,
    **_same(_m("ATTRIBUTES"), "ATT_001", "ATT_002", "ATT_003", "ATT_004", "ATT_005", "ATT_006", "ATT_007", "ATT_008"),
    **_same(_m("HOURS"), "HRS_001", "HRS_002", "HRS_003", "HRS_007"),
    **_same(_m("SPECIAL_HOURS"), "HRS_004", "HRS_005"),
    "HRS_006": _m("MORE_HOURS"),
    "PRF_001": _m("BUSINESS_NAME"),
    **_same(_m("DESCRIPTION"), "PRF_002", "PRF_003", "PRF_004", "PRF_005"),
    **_same(_m("PHONE"), "PRF_006", "PRF_007"),
    **_same(_m("WEBSITE"), "PRF_008", "PRF_009", "PRF_010"),
    **_same(_m("ADDRESS"), "PRF_011", "PRF_012"),
    **_same(_m("SERVICE_AREA"), "PRF_013", "PRF_014"),
    "PRF_015": _m("OPENING_DATE"),
    # Google's API documents the profile language as immutable; the Sendlo setting is what to align.
    "PRF_016": _g("BUSINESS_CONTEXT"),
    # Either side may be wrong: the Sendlo name, or a Google name that needs correcting.
    "PRF_017": _g("BUSINESS_CONTEXT", "BUSINESS_NAME"),
    # --- CATEGORIES ---
    **_same(_m("CATEGORIES"), "CAT_001", "CAT_002", "CAT_003"),
    "CAT_004": _g("BUSINESS_CONTEXT", "CATEGORIES"),
    "CAT_005": _m("SERVICES"),
    # --- SERVICES (publishing services to Google is not a Sendlo capability yet) ---
    **_same(_m("SERVICES"), "SVC_001", "SVC_002", "SVC_003", "SVC_004", "SVC_005", "SVC_006", "SVC_007", "SVC_009",
            "SVC_010"),
    # Compares Sendlo's services with Google's: the Sendlo list is the related screen.
    "SVC_008": _m("SERVICES", "OWNER_SERVICES"),
    # --- REPUTATION (never the Review Collector — D3) ---
    **_same(_m("REVIEWS_ASK"), "REV_001", "REV_003", "REV_004", "REV_005"),
    **_same(_g("REVIEW_REPLIES", "REVIEWS_ASK"), "REV_002", "REV_014", "REV_015"),
    **_same(_g("REVIEW_REPLIES"), "REV_006", "REV_007", "REV_008", "REV_009", "REV_011", "REV_012", "REV_017",
            "REV_018", "REV_019", "REV_020"),
    "REV_010": _g("REVIEW_AUTOMATION"),
    "REV_013": _m("REPLY_MODERATION"),
    **_same(_INFO, "REV_016", "REV_021"),
    # --- PHOTOS (gallery upload exists; logo/cover are the owner's, on Google) ---
    **_same(_g("LOCATION_PHOTOS", "PHOTOS"), "PHO_001", "PHO_002", "PHO_005", "PHO_006", "PHO_007", "PHO_008",
            "PHO_009", "PHO_010", "PHO_011"),
    **_same(_m("LOGO_COVER"), "PHO_003", "PHO_004", "PHO_012"),
    # --- POSTS ---
    **_same(_g("POSTS"), "PST_001", "PST_006", "PST_007", "PST_008", "PST_009", "PST_010", "PST_011", "PST_012",
            "PST_013"),
    **_same(_g("POST_SERIES"), "PST_002", "PST_003", "PST_004", "PST_005", "PST_014"),
    "PST_015": _INFO,
    # --- LOCAL RELEVANCE ---
    **_same(_INFO, "KWD_001", "KWD_003", "KWD_004"),
    **_same(_m("SEARCH_RELEVANCE"), "KWD_002", "REL_007"),
    **_same(_m("DESCRIPTION"), "REL_001", "REL_002", "REL_003"),
    **_same(_g("POSTS"), "REL_004", "REL_005"),
    "REL_006": _m("SERVICES"),
    # --- PERFORMANCE (trends are observations; three heuristics point at the contact detail behind them) ---
    **_same(_INFO, "PER_001", "PER_002", "PER_003", "PER_004", "PER_005", "PER_006", "PER_008", "PER_013", "PER_014"),
    "PER_007": _m("WEBSITE"),
    "PER_011": _m("PHONE"),
    "PER_012": _m("ADDRESS"),
}


def _validate() -> None:
    """Import-time integrity: a broken table fails loudly at startup, not on a read."""
    missing = sorted(set(CATALOG_BY_ID) - set(FIX_MODES))
    unknown = sorted(set(FIX_MODES) - set(CATALOG_BY_ID))
    if missing or unknown:
        raise RuntimeError(f"fix_modes out of sync with the catalogue: missing={missing} unknown={unknown}")
    for check_id, spec in FIX_MODES.items():
        if spec.mode not in MODES:
            raise RuntimeError(f"{check_id}: unknown mode {spec.mode}")
        if spec.workflow is not None and spec.workflow not in WORKFLOWS:
            raise RuntimeError(f"{check_id}: unknown workflow {spec.workflow}")
        if spec.guidance is not None and spec.guidance not in GUIDANCE:
            raise RuntimeError(f"{check_id}: unknown guidance {spec.guidance}")
        if spec.mode == GUIDED_EXISTING and spec.workflow is None:
            raise RuntimeError(f"{check_id}: GUIDED_EXISTING needs a workflow")
        if spec.mode == MANUAL_OUTSIDE and spec.guidance is None:
            raise RuntimeError(f"{check_id}: MANUAL_OUTSIDE needs guidance")
        if spec.mode == GUIDED_EXISTING and WORKFLOWS[spec.workflow].flag and spec.guidance is None:
            raise RuntimeError(f"{check_id}: a flag-gated workflow needs manual guidance as its fallback")
        if spec.mode == NONE and (spec.workflow or spec.guidance):
            raise RuntimeError(f"{check_id}: NONE carries no workflow or guidance")


_validate()


def fix_metadata(check_id: str, settings) -> dict:
    """The additive `fix` object of an Action Center item (see `docs/GMB_FRONTEND_INTEGRATION.md`)."""
    spec = FIX_MODES.get(check_id)
    if spec is None:  # a check removed from a later catalogue: nothing to guide
        return {"mode": NONE, "workflow": None, "manual": None}
    workflow = None
    mode = spec.mode
    if spec.workflow is not None:
        w = WORKFLOWS[spec.workflow]
        available = bool(getattr(settings, w.flag)) if w.flag else True
        workflow = {"key": w.key, "label": w.label, "available": available}
        if mode == GUIDED_EXISTING and not available:
            mode = MANUAL_OUTSIDE  # guaranteed to have guidance (see _validate)
    manual = None
    if spec.guidance is not None:
        manual = {"key": spec.guidance, "url": GOOGLE_BUSINESS_PROFILE_URL, "steps": list(GUIDANCE[spec.guidance])}
    if check_id in AI_PROPOSAL_CHECKS and getattr(settings, "gmb_fix_enabled", False) is True:
        # GMB-AUTOFIX-P2 (only while GMB_FIX_ENABLED): Sendlo can draft a description (AI or owner-written) and,
        # after the owner approves the exact text, publish it. The manual steps stay as the alternative.
        return {"mode": AI_PROPOSAL, "workflow": None, "manual": manual,
                "proposal": {"kind": "DESCRIPTION", "sources": ["AI", "OWNER"]}}
    return {"mode": mode, "workflow": workflow, "manual": manual}


def current_sendlo_action(check_id: str) -> dict | None:
    """The catalogue's CURRENT Sendlo action for a check, in the stored-finding dict shape, or None.

    An Action Center item lives across audits; it shows what Sendlo can do today, not the label snapshotted by the
    audit that last saw it (that snapshot may be a since-corrected or suspended mapping). A check that is no longer
    in the catalogue shows nothing."""
    spec = CATALOG_BY_ID.get(check_id)
    if spec is None or spec.sendlo_action is None or spec.sendlo_action in SUSPENDED_SENDLO_ACTIONS:
        return None
    action = SENDLO_ACTIONS[spec.sendlo_action]
    return {"key": spec.sendlo_action, "type": action["type"].value, "feature": action["feature"], "label": action["label"]}
