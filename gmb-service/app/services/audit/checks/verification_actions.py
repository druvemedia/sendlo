"""GMB-AUDIT-2: verification state (Verifications API) and booking / ordering
links (Place Actions API). Both are read-only collections.

Verification findings only ever restate what Google's VoiceOfMerchantState
reports — a missing field is never read as a problem. Action links are judged
only against the action types Google itself says apply to this location; a
type that does not apply is never a gap, and a link is never called broken
(Sendlo does not visit it), only checked for a valid HTTPS form."""

from __future__ import annotations

from urllib.parse import urlparse

from app.services.audit.checks._util import host, na, observed
from app.services.audit.registry import Domain, Outcome, Result, Severity, check
from app.services.audit.snapshot import AuditSnapshot, Source

V = (Source.VERIFICATION,)
L = (Source.ACTION_LINKS,)

_ACTION_LABELS = {
    "APPOINTMENT": "appointment booking",
    "ONLINE_APPOINTMENT": "online appointment",
    "DINING_RESERVATION": "table reservation",
    "FOOD_ORDERING": "food ordering",
    "FOOD_DELIVERY": "food delivery",
    "FOOD_TAKEOUT": "takeout ordering",
    "SHOP_ONLINE": "online shopping",
}
#: Google's RecommendationReason codes, in neutral words.
_COMPLIANCE_REASONS = {
    "BUSINESS_LOCATION_SUSPENDED": "the location is not currently shown to customers",
    "BUSINESS_LOCATION_DISABLED": "the location is disabled",
}


def _label(action_type: str) -> str:
    return _ACTION_LABELS.get(action_type, action_type.lower().replace("_", " "))


# ---------------------------------------------------------------- VERIFICATION
@check("RSK_010", domain=Domain.RISK, area="VERIFICATION", severity=Severity.CRITICAL,
       title="No guideline-compliance action required by Google",
       description="Google's verification service reports whether the location must take steps to comply with its guidelines.",
       rule="VoiceOfMerchantState has no complyWithGuidelines action", evidence=("google_reason",),
       recommendation="Open your Business Profile and follow Google's steps to comply with its guidelines.", sources=V)
def rsk_010(snap: AuditSnapshot) -> Result:
    v = snap.verification
    if v.action != "COMPLY_WITH_GUIDELINES":
        return Result(Outcome.PASS, "Google isn't asking you to take any steps to follow its guidelines")
    reason = _COMPLIANCE_REASONS.get(v.compliance_reason or "", "Google gave no specific reason")
    return Result(Outcome.FAIL, f"Google asks this location to comply with its guidelines: {reason}",
                  {"google_reason": v.compliance_reason})


@check("RSK_011", domain=Domain.RISK, area="VERIFICATION", severity=Severity.HIGH,
       title="No verification or ownership action required",
       description="Google's verification service reports whether the location must verify, resolve an ownership conflict, or wait for review.",
       rule="FAIL: verify or resolveOwnershipConflict; PARTIAL: waitForVoiceOfMerchant; PASS: hasVoiceOfMerchant with no action; UNKNOWN otherwise",
       evidence=("google_action", "has_pending_verification", "has_voice_of_merchant"),
       recommendation="Complete the verification or ownership step Google shows in your Business Profile.", sources=V)
def rsk_011(snap: AuditSnapshot) -> Result:
    v = snap.verification
    values = {"google_action": v.action, "has_pending_verification": v.has_pending_verification,
              "has_voice_of_merchant": v.has_voice_of_merchant}
    if v.action == "VERIFY":
        detail = ("A verification has started and can be completed" if v.has_pending_verification
                  else "Google asks this location to verify")
        return Result(Outcome.FAIL, detail, values)
    if v.action == "RESOLVE_OWNERSHIP_CONFLICT":
        return Result(Outcome.FAIL, "Google says this location duplicates another listing that is in good standing", values)
    if v.action == "WAIT_FOR_VOICE_OF_MERCHANT":
        return Result(Outcome.PARTIAL, "Google is reviewing this location. Your changes may wait until the review is done.", values)
    if v.action is None and v.has_voice_of_merchant:
        return Result(Outcome.PASS, "Verified and under owner control", values)
    if v.action == "COMPLY_WITH_GUIDELINES":
        return na("Covered by the check on following Google's guidelines")
    return Result(Outcome.UNKNOWN, "Google did not report a verification state", values)


@check("VER_001", domain=Domain.RISK, area="VERIFICATION", severity=Severity.INFO, title="Verification history",
       description="The verifications Google has recorded for this location (method and state).", rule="reported only",
       evidence=("verifications", "latest_state", "latest_method"),
       recommendation="Keep the verification method's contact details current in case Google asks again.", sources=V)
def ver_001(snap: AuditSnapshot) -> Result:
    history = snap.verification.history
    if history is None:
        return Result(Outcome.UNKNOWN, "Verification history was not available")
    if not history:
        return na("No verifications recorded")
    ordered = sorted(history, key=lambda r: r.create_time.isoformat() if r.create_time else "")
    latest = ordered[-1]
    rows = [{"method": r.method, "state": r.state, "date": r.create_time.date().isoformat() if r.create_time else None} for r in ordered[-5:]]
    return observed(f"{len(history)} verifications recorded; latest: {latest.state} by {latest.method}",
                    verifications=rows, latest_state=latest.state, latest_method=latest.method)


# --------------------------------------------------------------- ACTION LINKS
def _valid_https(uri: str) -> bool:
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.hostname) and "." in (parsed.hostname or "") and " " not in uri


@check("ACT_001", domain=Domain.PROFILE, area="ACTIONS", severity=Severity.MEDIUM,
       title="Booking or ordering links for the actions Google supports",
       description="Google lists which actions (e.g. appointment booking) are available for this location; each one can carry a link.",
       rule="NA when Google lists no action types; PASS when every listed type has a link; PARTIAL when some do; FAIL when none do",
       evidence=("applicable_actions", "actions_with_links", "actions_without_links"),
       recommendation="Add a booking or ordering link for each action Google offers your business.", sources=L)
def act_001(snap: AuditSnapshot) -> Result:
    al = snap.action_links
    if al.applicable_types is None:
        return Result(Outcome.UNKNOWN, "Google did not report which actions apply to this location")
    if not al.applicable_types:
        return na("Google lists no booking or ordering actions for this location")
    linked = {link.action_type for link in al.links}
    with_links = [t for t in al.applicable_types if t in linked]
    without = [t for t in al.applicable_types if t not in linked]
    values = {"applicable_actions": [_label(t) for t in al.applicable_types],
              "actions_with_links": [_label(t) for t in with_links], "actions_without_links": [_label(t) for t in without]}
    if not without:
        return Result(Outcome.PASS, f"Links set for every available action: {', '.join(values['actions_with_links'])}", values)
    if with_links:
        return Result(Outcome.PARTIAL, f"No link for: {', '.join(values['actions_without_links'])}", values)
    return Result(Outcome.FAIL, f"No link for the available actions: {', '.join(values['actions_without_links'])}", values)


@check("ACT_002", domain=Domain.PROFILE, area="ACTIONS", severity=Severity.MEDIUM, title="Action links are valid HTTPS links",
       description="Booking and ordering links should be well-formed HTTPS addresses (Sendlo does not open them).",
       rule="every link has scheme https and a host", evidence=("links_checked", "invalid_links"),
       recommendation="Replace any non-HTTPS or malformed booking/ordering link.", sources=L)
def act_002(snap: AuditSnapshot) -> Result:
    links = snap.action_links.links
    if not links:
        return na("No booking or ordering links")
    invalid = [f"{_label(link.action_type)} ({host(link.uri) or 'unreadable link'})" for link in links if not _valid_https(link.uri)]
    return Result(Outcome.FAIL if invalid else Outcome.PASS,
                  f"{len(invalid)} of {len(links)} booking or ordering links aren't complete, secure (https) addresses",
                  {"links_checked": len(links), "invalid_links": invalid})


@check("ACT_003", domain=Domain.PROFILE, area="ACTIONS", severity=Severity.LOW, title="A preferred link is chosen",
       description="When an action has several links, marking one as preferred tells Google which to show first.",
       rule="every action type with 2+ links has one marked preferred", evidence=("actions_without_preferred",),
       recommendation="Mark your main booking or ordering link as preferred.", sources=L)
def act_003(snap: AuditSnapshot) -> Result:
    by_type: dict[str, list] = {}
    for link in snap.action_links.links:
        by_type.setdefault(link.action_type, []).append(link)
    multi = {t: ls for t, ls in by_type.items() if len(ls) > 1}
    if not multi:
        return na("No booking or ordering action has more than one link")
    missing = [_label(t) for t, ls in multi.items() if not any(link.is_preferred for link in ls)]
    return Result(Outcome.PASS if not missing else Outcome.PARTIAL,
                  f"{len(missing)} of {len(multi)} booking or ordering actions with several links have no preferred link",
                  {"actions_without_preferred": missing})


@check("ACT_004", domain=Domain.PROFILE, area="ACTIONS", severity=Severity.INFO, title="Who provides the action links",
       description="Links you added yourself versus links from booking/ordering partners.", rule="reported only",
       evidence=("links",), recommendation="Make sure partner links point to your current booking or ordering page.", sources=L)
def act_004(snap: AuditSnapshot) -> Result:
    links = snap.action_links.links
    if not links:
        return na("No booking or ordering links")
    rows = [{"action": _label(link.action_type),
             "provider": {"MERCHANT": "you", "AGGREGATOR_3P": "a booking/ordering partner"}.get(link.provider_type or "", "unknown"),
             "site": host(link.uri), "preferred": link.is_preferred} for link in links]
    merchant = sum(1 for link in links if link.provider_type == "MERCHANT")
    return observed(f"{len(links)} booking or ordering links: {merchant} added by you, {len(links) - merchant} from partners", links=rows)
