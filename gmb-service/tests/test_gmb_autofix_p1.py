"""GMB-AUTOFIX-P1: the static fix-mode table and its additive `fix` field on Action Center items, the Review Collector
suspension (owner decision D3) and the corrected photo capability labels.

Unit tests pin the table against the whole catalogue. API tests run against the real app + real Postgres/Redis
(fake Google client, template AI — no real Google or AI call) and cover the response contract, backward
compatibility, stored rows written before this change, the feature-flag fallback and tenant isolation.
Nothing here writes to Google: P1 adds no Google call of any kind.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

import app.api.deps as deps
from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.gmb_audit import GmbAudit
from app.services.audit import display_copy as D
from app.services.audit import fix_modes as FM
from app.services.audit.catalog import CATALOG, CATALOG_BY_ID, catalog_as_dicts
from app.services.audit.registry import (
    SENDLO_ACTIONS,
    SUSPENDED_SENDLO_ACTIONS,
    ActionType,
    Domain,
    Severity,
    check,
    visible_sendlo_action,
)
from app.services.audit.snapshot import Source
from tests.test_gmb_audit5_actions import NOW, F, _actions, _audit, _center_env, _followups, _patch  # noqa: F401
from tests.test_gmb_audit_api import API, _auth_header, _cleanup, _client, _env, _run_worker, _seed  # noqa: F401

#: Checks whose outcome is only ever OBSERVED although their severity is above INFO (the Performance trends).
OBSERVED_ONLY = {"PER_001", "PER_002", "PER_003", "PER_004", "PER_005", "PER_006"}
#: D5: Sendlo never modifies these — they must be manual, on Google, with no Sendlo workflow as the primary path.
NEVER_MODIFIED = {
    "PRF_001": "BUSINESS_NAME", "RSK_007": "BUSINESS_NAME",      # business name
    "CAT_001": "CATEGORIES",                                      # primary category
    "PRF_011": "ADDRESS", "PRF_012": "ADDRESS",                   # address
    "RSK_001": "CLOSED_STATUS", "RSK_002": "CLOSED_STATUS",       # open/closed status
    "RSK_003": "VERIFICATION", "RSK_011": "VERIFICATION",         # verification
    "RSK_010": "GOOGLE_ACTION_REQUIRED",
    "RSK_005": "GOOGLE_UPDATES",                                  # Google-made edits
}
REVIEW_REQUEST_CHECKS = ("REV_001", "REV_003", "REV_004", "REV_005")
GALLERY_PHOTO_CHECKS = ("PHO_001", "PHO_002", "PHO_005", "PHO_006", "PHO_007", "PHO_008", "PHO_009", "PHO_011")
LOGO_COVER_CHECKS = ("PHO_003", "PHO_004", "PHO_012")
#: Selective-solicitation wording Google's policy prohibits ("selectively solicit positive reviews").
_SELECTIVE_RE = re.compile(r"\b(happy|satisfied|positive|delighted|pleased)\s+(customers?|clients?|guests?)\b", re.I)


def _settings(**overrides):
    return get_settings().model_copy(update=overrides)


# ======================================================================================== the table (unit)
def test_every_catalogue_check_has_exactly_one_valid_fix_mode():
    assert set(FM.FIX_MODES) == set(CATALOG_BY_ID)
    assert len(FM.FIX_MODES) == len(CATALOG) == 135
    for check_id, spec in FM.FIX_MODES.items():
        assert spec.mode in FM.MODES, check_id
        if spec.mode == FM.GUIDED_EXISTING:
            assert spec.workflow in FM.WORKFLOWS, check_id
        if spec.mode == FM.MANUAL_OUTSIDE:
            assert spec.guidance in FM.GUIDANCE, check_id
        if spec.mode == FM.NONE:
            assert spec.workflow is None and spec.guidance is None, check_id


def test_only_informational_checks_have_no_fix_and_every_actionable_check_has_one():
    for spec in CATALOG:
        mode = FM.FIX_MODES[spec.check_id].mode
        if spec.severity is Severity.INFO or spec.check_id in OBSERVED_ONLY:
            assert mode == FM.NONE, spec.check_id
        else:
            # Anything that can be raised as an action (FAIL/PARTIAL above INFO) tells the owner where to fix it.
            assert mode in (FM.GUIDED_EXISTING, FM.MANUAL_OUTSIDE), spec.check_id


def test_the_table_is_validated_at_import_time(monkeypatch):
    monkeypatch.setitem(FM.FIX_MODES, "PRF_001", FM.FixSpec(FM.GUIDED_EXISTING, None, None))
    with pytest.raises(RuntimeError, match="needs a workflow"):
        FM._validate()
    monkeypatch.setitem(FM.FIX_MODES, "PRF_001", FM.FixSpec(FM.MANUAL_OUTSIDE, None, "NOPE"))
    with pytest.raises(RuntimeError, match="unknown guidance"):
        FM._validate()
    monkeypatch.setitem(FM.FIX_MODES, "PHO_001", FM.FixSpec(FM.GUIDED_EXISTING, "LOCATION_PHOTOS", None))
    monkeypatch.setitem(FM.FIX_MODES, "PRF_001", FM.FixSpec(FM.MANUAL_OUTSIDE, None, "BUSINESS_NAME"))
    with pytest.raises(RuntimeError, match="flag-gated workflow needs manual guidance"):
        FM._validate()
    monkeypatch.delitem(FM.FIX_MODES, "PHO_001")
    with pytest.raises(RuntimeError, match="missing=\\['PHO_001'\\]"):
        FM._validate()


def test_fields_sendlo_must_never_modify_are_manual_on_google():
    for check_id, guidance in NEVER_MODIFIED.items():
        spec = FM.FIX_MODES[check_id]
        assert spec.mode == FM.MANUAL_OUTSIDE and spec.workflow is None and spec.guidance == guidance, check_id
    for key in ("BUSINESS_NAME", "CATEGORIES", "ADDRESS", "CLOSED_STATUS", "GOOGLE_UPDATES"):
        assert any("Sendlo never" in step for step in FM.GUIDANCE[key]), key
    assert any("Sendlo cannot" in step for step in FM.GUIDANCE["VERIFICATION"])


def test_no_mode_or_workflow_promises_a_capability_that_does_not_exist():
    # P1 has no Sendlo-side Google profile write: no AI proposal / owner-input modes, no "planned" workflow.
    assert set(FM.MODES) == {"GUIDED_EXISTING", "MANUAL_OUTSIDE", "NONE"}
    assert set(FM.WORKFLOWS) == {"REVIEW_REPLIES", "REVIEW_AUTOMATION", "POSTS", "POST_SERIES", "LOCATION_PHOTOS",
                                 "OWNER_SERVICES", "BUSINESS_CONTEXT", "GOOGLE_RECONNECT"}
    text = " ".join(w.label for w in FM.WORKFLOWS.values()) + " ".join(" ".join(s) for s in FM.GUIDANCE.values())
    assert not re.search(r"\b(planned|coming soon|soon)\b", text, re.I)


def test_guidance_text_contains_no_links_or_contact_details_and_only_the_fixed_google_url():
    contact = re.compile(r"https?://|[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{8,}\d")
    for key, steps in FM.GUIDANCE.items():
        assert steps and all(isinstance(s, str) and s.strip() for s in steps), key
        for s in steps:
            assert not contact.search(s), (key, s)
    assert FM.GOOGLE_BUSINESS_PROFILE_URL == "https://business.google.com/"


# ========================================================================= Review Collector (D3, unit)
def test_no_check_points_at_the_suspended_review_collector():
    assert "REVIEW_COLLECTOR" in SUSPENDED_SENDLO_ACTIONS
    assert all(row["sendlo_action"] not in SUSPENDED_SENDLO_ACTIONS for row in catalog_as_dicts())
    for check_id in REVIEW_REQUEST_CHECKS:
        assert CATALOG_BY_ID[check_id].sendlo_action is None
        assert FM.FIX_MODES[check_id] == FM.FixSpec(FM.MANUAL_OUTSIDE, None, "REVIEWS_ASK")
        assert FM.current_sendlo_action(check_id) is None
    assert "REVIEW_COLLECTOR" not in FM.WORKFLOWS


def test_a_check_cannot_be_registered_with_a_suspended_action():
    with pytest.raises(ValueError, match="suspended"):
        check("ZZZ_999", domain=Domain.REPUTATION, area="REVIEWS", severity=Severity.LOW, title="t", description="d",
              rule="r", evidence=(), recommendation="x", sources=(Source.REVIEWS,), sendlo_action="REVIEW_COLLECTOR")


def test_review_request_wording_never_selects_happy_customers_and_forbids_incentives():
    for spec in CATALOG:
        assert not _SELECTIVE_RE.search(spec.recommendation), spec.check_id
        assert not _SELECTIVE_RE.search(D.copy()["checks"].get(spec.check_id, {}).get("next_step", "")), spec.check_id
    steps = " ".join(FM.GUIDANCE["REVIEWS_ASK"])
    assert "not only the customers you expect to be happy" in steps
    assert "Never offer discounts, gifts or other rewards" in steps
    assert "particular star rating" in steps


def test_visible_sendlo_action_hides_only_suspended_keys():
    collector = {"key": "REVIEW_COLLECTOR", "type": "SENDLO_AVAILABLE", "feature": "review_collector", "label": "x"}
    replies = {"key": "REVIEW_REPLIES", "type": "SENDLO_AVAILABLE", "feature": "review_reply_workflow", "label": "y"}
    assert visible_sendlo_action(collector) is None
    assert visible_sendlo_action(replies) is replies
    assert visible_sendlo_action(None) is None and visible_sendlo_action("REVIEW_COLLECTOR") is None


# ========================================================================= photo labels (unit)
def test_photo_upload_is_labelled_as_an_existing_capability_for_gallery_checks_only():
    media = SENDLO_ACTIONS["GOOGLE_MEDIA_WRITE"]
    assert media["type"] is ActionType.SENDLO_AVAILABLE and "planned" not in media["label"].lower()
    assert "Planned" not in D.copy()["sendlo_actions"]["GOOGLE_MEDIA_WRITE"]
    for check_id in GALLERY_PHOTO_CHECKS:
        assert CATALOG_BY_ID[check_id].sendlo_action == "GOOGLE_MEDIA_WRITE", check_id
        assert FM.FIX_MODES[check_id] == FM.FixSpec(FM.GUIDED_EXISTING, "LOCATION_PHOTOS", "PHOTOS"), check_id
    # Logo and cover (Google PROFILE/COVER) cannot be uploaded from Sendlo: no Sendlo action, manual on Google.
    for check_id in LOGO_COVER_CHECKS:
        assert CATALOG_BY_ID[check_id].sendlo_action is None, check_id
        assert FM.FIX_MODES[check_id] == FM.FixSpec(FM.MANUAL_OUTSIDE, None, "LOGO_COVER"), check_id
        assert FM.current_sendlo_action(check_id) is None


def test_photo_workflow_follows_the_feature_flag_and_falls_back_to_manual_steps():
    on = FM.fix_metadata("PHO_001", _settings(gmb_location_photos_enabled=True))
    assert on["mode"] == "GUIDED_EXISTING"
    assert on["workflow"] == {"key": "LOCATION_PHOTOS", "label": "Upload photos to Google with Sendlo", "available": True}
    assert on["manual"]["key"] == "PHOTOS"
    off = FM.fix_metadata("PHO_001", _settings(gmb_location_photos_enabled=False))
    assert off["mode"] == "MANUAL_OUTSIDE" and off["workflow"]["available"] is False
    assert off["manual"] == {"key": "PHOTOS", "url": "https://business.google.com/", "steps": list(FM.GUIDANCE["PHOTOS"])}


def test_fix_metadata_shapes():
    s = _settings()
    assert FM.fix_metadata("REV_006", s) == {
        "mode": "GUIDED_EXISTING", "workflow": {"key": "REVIEW_REPLIES", "label": "Reply to reviews in Sendlo",
                                                "available": True}, "manual": None}
    assert FM.fix_metadata("PER_001", s) == {"mode": "NONE", "workflow": None, "manual": None}
    svc = FM.fix_metadata("SVC_008", s)  # manual on Google, with the related Sendlo screen
    assert svc["mode"] == "MANUAL_OUTSIDE" and svc["workflow"]["key"] == "OWNER_SERVICES" and svc["manual"]["key"] == "SERVICES"
    assert FM.fix_metadata("ZZZ_404", s) == {"mode": "NONE", "workflow": None, "manual": None}  # a removed check


def test_current_sendlo_action_reflects_the_current_catalogue():
    assert FM.current_sendlo_action("PST_002")["key"] == "POST_SERIES"
    assert FM.current_sendlo_action("PHO_001") == {"key": "GOOGLE_MEDIA_WRITE", "type": "SENDLO_AVAILABLE",
                                                   "feature": "google_media_write",
                                                   "label": "Upload photos to Google with Sendlo"}
    assert FM.current_sendlo_action("PRF_001") is None and FM.current_sendlo_action("ZZZ_404") is None


# ============================================================================= API (real app + DB)
#: The Action Center item fields that existed before P1 — all must still be present, unchanged in shape.
PRE_P1_FIELDS = {"id", "location_id", "check_id", "severity", "impact_area", "area", "title", "recommendation",
                 "sendlo_action", "last_outcome", "status", "status_changed_at", "completed_at", "dismissed_at",
                 "dismiss_reason", "verification", "verified_at", "verified_by_audit_id", "first_detected_at",
                 "last_detected_at", "times_detected", "source", "expires_at", "version"}
_COLLECTOR = {"key": "REVIEW_COLLECTOR", "type": "SENDLO_AVAILABLE", "feature": "review_collector",
              "label": "Collect more reviews with Sendlo Review Collector"}
_MEDIA_PLANNED = {"key": "GOOGLE_MEDIA_WRITE", "type": "SENDLO_FUTURE", "feature": "google_media_write",
                  "label": "Upload photos to Google from Sendlo (planned)"}


def _with_action(finding: dict, action: dict | None) -> dict:
    return {**finding, "sendlo_action": action}


def test_real_audit_actions_all_carry_a_fix_and_never_an_informational_one():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = client.post(f"{API}/audits", json={"location_id": loc}, headers=_auth_header(owner)).json()["data"]["id"]
            _run_worker(client, g, audit_id)
            _followups(client)
            rows = _actions(client, owner, location_id=loc, page_size=50)
            assert rows
            for a in rows:
                assert PRE_P1_FIELDS <= set(a) and set(a) - PRE_P1_FIELDS == {"fix"}
                assert a["fix"] == FM.fix_metadata(a["check_id"], deps.settings)
                assert a["fix"]["mode"] in ("GUIDED_EXISTING", "MANUAL_OUTSIDE"), a["check_id"]
                assert (a["sendlo_action"] or {}).get("key") not in SUSPENDED_SENDLO_ACTIONS
    finally:
        _cleanup(loc)


def test_list_get_and_patch_responses_carry_fix_and_the_current_sendlo_action():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            # Rows as an audit recorded BEFORE this change would have left them.
            _audit(client, owner=owner, loc=loc, minutes_ago=10, findings=[
                _with_action(F("REV_001", "FAIL", finding_id="F-001"), _COLLECTOR),
                _with_action(F("PHO_001", "FAIL", finding_id="F-002"), _MEDIA_PLANNED),
                _with_action(F("PHO_003", "FAIL", finding_id="F-003"), _MEDIA_PLANNED),
                F("RSK_007", "PARTIAL", finding_id="F-004"),
            ])
            _followups(client)
            by_check = {a["check_id"]: a for a in _actions(client, owner, location_id=loc)}
            # Review Collector: hidden; the fix is the policy-safe manual guidance.
            assert by_check["REV_001"]["sendlo_action"] is None
            assert by_check["REV_001"]["fix"]["mode"] == "MANUAL_OUTSIDE"
            assert by_check["REV_001"]["fix"]["manual"]["key"] == "REVIEWS_ASK"
            # Gallery photo: the stale "planned" label is replaced by the existing capability.
            assert by_check["PHO_001"]["sendlo_action"]["type"] == "SENDLO_AVAILABLE"
            assert by_check["PHO_001"]["fix"]["workflow"]["key"] == "LOCATION_PHOTOS"
            # Logo: no Sendlo capability at all any more.
            assert by_check["PHO_003"]["sendlo_action"] is None and by_check["PHO_003"]["fix"]["manual"]["key"] == "LOGO_COVER"
            # Name stuffing: manual, never a Sendlo write.
            assert by_check["RSK_007"]["fix"] == {"mode": "MANUAL_OUTSIDE", "workflow": None,
                                                  "manual": FM.fix_metadata("RSK_007", deps.settings)["manual"]}
            one = client.get(f"{API}/actions/{by_check['REV_001']['id']}", headers=_auth_header(owner)).json()["data"]
            assert one == by_check["REV_001"]
            r = _patch(client, owner, one["id"], status="IN_PROGRESS", expected_version=one["version"])
            assert r.status_code == 200 and r.json()["data"]["fix"] == one["fix"]
            assert r.json()["data"]["sendlo_action"] is None
    finally:
        _cleanup(loc)


def test_fix_follows_the_photo_flag_of_this_deployment(monkeypatch):
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            _audit(client, owner=owner, loc=loc, minutes_ago=10, findings=[F("PHO_002", "PARTIAL")])
            _followups(client)
            monkeypatch.setattr(deps, "settings", deps.settings.model_copy(update={"gmb_location_photos_enabled": True}))
            on = _actions(client, owner, location_id=loc)[0]["fix"]
            monkeypatch.setattr(deps, "settings", deps.settings.model_copy(update={"gmb_location_photos_enabled": False}))
            off = _actions(client, owner, location_id=loc)[0]["fix"]
            assert on["mode"] == "GUIDED_EXISTING" and on["workflow"]["available"] is True
            assert off["mode"] == "MANUAL_OUTSIDE" and off["workflow"]["available"] is False and off["manual"]["steps"]
    finally:
        _cleanup(loc)


def test_fix_metadata_never_crosses_tenants():
    owner, intruder, g, g2 = uuid.uuid4(), uuid.uuid4(), _client(), _client()
    loc, other_loc = _seed(owner, g), _seed(intruder, g2)
    try:
        with TestClient(app) as client:
            _audit(client, owner=owner, loc=loc, minutes_ago=10, findings=[F("PRF_002", "FAIL")])
            _followups(client)
            aid = _actions(client, owner, location_id=loc)[0]["id"]
            assert client.get(f"{API}/actions/{aid}", headers=_auth_header(intruder)).status_code == 404
            assert _patch(client, intruder, aid, status="COMPLETED").status_code == 404
            assert _actions(client, intruder) == [] and _actions(client, intruder, location_id=loc) == []
    finally:
        _cleanup(loc)
        _cleanup(other_loc)


def test_stored_audits_no_longer_show_the_review_collector():
    owner, g = uuid.uuid4(), _client()
    loc = _seed(owner, g)
    try:
        with TestClient(app) as client:
            audit_id = uuid.uuid4()
            findings = [_with_action(F("REV_001", "FAIL", finding_id="F-001"), _COLLECTOR),
                        _with_action(F("PST_002", "FAIL", finding_id="F-002"),
                                     {"key": "POST_SERIES", "type": "SENDLO_AVAILABLE", "feature": "post_series",
                                      "label": "Set up a recurring post series"})]
            analysis = {"executive_summary": [], "sendlo_actions": [
                {"feature": "REVIEW_COLLECTOR", "text": "Collect more reviews", "finding_ids": ["F-001"]},
                {"feature": "POST_SERIES", "text": "Post regularly", "finding_ids": ["F-002"]}]}

            async def _insert():
                async with database.session_scope() as session:
                    session.add(GmbAudit(
                        id=audit_id, user_id=owner, gmb_location_id=uuid.UUID(loc), status="COMPLETED",
                        engine_version="1.1.0", catalog_version="2026.10.2", created_at=NOW - timedelta(minutes=5),
                        completed_at=NOW - timedelta(minutes=4), result_expires_at=NOW + timedelta(days=20),
                        findings=findings, evidence={"findings": {}, "business": None},
                        evidence_expires_at=NOW + timedelta(days=20), ai_analysis=analysis, ai_status="AI"))

            client.portal.call(_insert)
            listed = client.get(f"{API}/audits/{audit_id}/findings", headers=_auth_header(owner)).json()["data"]["findings"]
            by_check = {f["check_id"]: f for f in listed}
            assert by_check["REV_001"]["sendlo_action"] is None
            assert by_check["PST_002"]["sendlo_action"]["key"] == "POST_SERIES"  # other actions untouched
            data = client.get(f"{API}/audits/{audit_id}", headers=_auth_header(owner)).json()["data"]
            assert [a["feature"] for a in data["analysis"]["sendlo_actions"]] == ["POST_SERIES"]
    finally:
        _cleanup(loc)
