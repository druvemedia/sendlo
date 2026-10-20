"""GMB-AUDIT-UX-2.1: the approved plain-English display copy, and the evidence-line wording changes.

The copy is presentation only — the catalogue, stored findings and AI input are untouched — so these tests pin:
coverage of every check, the shared file's exact bytes (the frontend carries the same file), safe fallbacks, and
that the reworded evidence lines changed words only (same outcomes, values and numbers).
"""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from audit_test_utils import build_snapshot, raw_profile, raw_reviews

from app.services.audit import display_copy as D
from app.services.audit.catalog import CATALOG, CATALOG_BY_ID
from app.services.audit.checks._util import open_status_words
from app.services.audit.engine import run_checks
from app.services.audit.registry import Outcome

#: The frontend's `src/lib/gmb-audit-copy.json` must hash to the same value (its test pins it too). Changing the
#: copy means regenerating BOTH files and updating BOTH pins. The digest is of the file's canonical, LF-terminated bytes
#: — exactly the blob Git stores (`.gitattributes` pins `eol=lf` for it).
COPY_SHA256 = "2945b924b23a9bb10c4486960f3b9efa479284afa42d415599e3872a5899e47d"


def _canonical(raw: bytes) -> bytes:
    """The committed LF bytes of a checkout. The ONLY difference tolerated is a whole-file CRLF checkout (a Windows
    clone made with `core.autocrlf=true` before the `eol=lf` attribute existed); mixed endings or a stray CR are
    rejected, and every other byte must match the pin exactly."""
    lf = raw.replace(b"\r\n", b"\n")
    assert b"\r" not in lf, "display_copy.json contains a stray carriage return"
    assert raw.count(b"\r\n") in (0, lf.count(b"\n")), "display_copy.json mixes CRLF and LF line endings"
    return lf


def test_copy_file_is_the_approved_shared_version():
    assert hashlib.sha256(_canonical(Path(D.COPY_PATH).read_bytes())).hexdigest() == COPY_SHA256


def test_the_pin_is_line_ending_independent_but_still_exact():
    lf = _canonical(Path(D.COPY_PATH).read_bytes())
    crlf = lf.replace(b"\n", b"\r\n")
    # The same approved copy, checked out either way, hashes to the one pinned digest…
    assert hashlib.sha256(_canonical(lf)).hexdigest() == COPY_SHA256
    assert hashlib.sha256(_canonical(crlf)).hexdigest() == COPY_SHA256
    # …while any content change still fails, in either line-ending form.
    edited = lf.replace(b"Looks good", b"Looks fine", 1)
    assert edited != lf
    assert hashlib.sha256(_canonical(edited)).hexdigest() != COPY_SHA256
    assert hashlib.sha256(_canonical(edited.replace(b"\n", b"\r\n"))).hexdigest() != COPY_SHA256
    # A partly converted file is never accepted as the approved one.
    mixed = crlf[: crlf.index(b"\r\n") + 2] + lf.split(b"\n", 1)[1]  # first line CRLF, the rest LF
    with pytest.raises(AssertionError, match="mixes CRLF and LF"):
        _canonical(mixed)
    with pytest.raises(AssertionError, match="stray carriage return"):
        _canonical(lf.replace(b"\n", b"\r", 1))


def test_git_checks_the_copy_out_with_lf_on_every_platform():
    attributes = Path(__file__).resolve().parents[2] / ".gitattributes"
    rules = attributes.read_text(encoding="utf-8").splitlines() if attributes.exists() else []
    assert "gmb-service/app/services/audit/display_copy.json text eol=lf" in rules


def test_every_catalogue_check_has_complete_copy_and_nothing_extra():
    checks = D.copy()["checks"]
    assert set(checks) == set(CATALOG_BY_ID)
    for cid, c in checks.items():
        assert c["title"] and c["about"] and c["next_step"], cid
        assert c["about_kind"] in ("why", "what") and c["next_step_kind"] in ("action", "tip"), cid


def test_informational_checks_are_never_worded_as_a_fix():
    # Every INFO-severity check is OBSERVED-only, so its advice must be a tip, not an action.
    for spec in CATALOG:
        if spec.severity.value == "INFO":
            assert D.check(spec.check_id)["next_step_kind"] == "tip", spec.check_id


def test_status_labels_stay_distinct_for_every_outcome():
    labels = {o.value: D.outcome_label(o.value) for o in Outcome}
    assert labels == {"PASS": "Looks good", "FAIL": "Needs fixing", "PARTIAL": "Partly met", "UNKNOWN": "We couldn't check this",
                      "NA": "Doesn't apply to you", "OBSERVED": "For your information"}
    assert len(set(labels.values())) == len(labels)
    assert D.outcome_count("FAIL", 1) == "1 needs fixing" and D.outcome_count("FAIL", 8) == "8 need fixing"


def test_unknown_check_ids_fall_back_to_the_stored_text():
    f = {"check_id": "NEW_001", "title": "Stored title", "recommendation": "Stored recommendation."}
    assert D.title(f) == "Stored title" and D.next_step(f) == ("Stored recommendation.", "action") and D.about(f) is None
    assert D.title({"title": "No id at all"}) == "No id at all"
    assert D.area("SOMETHING_NEW", "Stored label") == ("Stored label", "")
    assert D.outcome_label("SOMETHING_NEW") == "SOMETHING_NEW"
    assert D.sendlo_action({"key": "NEW_KEY", "label": "Stored label"}) == "Stored label"


def test_check_references_in_evidence_stay_traceable():
    assert D.plain_refs("No owner photos (see PHO_001)") == "No owner photos (see “Have you uploaded your own photos?”, PHO_001)"
    assert D.plain_refs("Something (see XYZ_999)") == "Something (see XYZ_999)"
    assert D.plain_refs(None) is None


def test_score_explanation_matches_the_scoring_engine():
    text = D.text("score_explainer", n=135)
    # scoring.py: PASS 1 · PARTIAL 0.5 · FAIL 0 · UNKNOWN/NA/OBSERVED excluded; severity weights.
    assert "a partly met check counts as half" in text and "never count as zero" in text
    assert "Important checks count for more" in text and "not your position on Google Search or Maps" in text


def test_band_labels_keep_the_compliance_wording():
    assert D.band("ACTION_REQUIRED")[0] == "Action required" and D.band("NEEDS_ATTENTION")[0] == "Needs attention"


# ------------------------------------------------------------------------------- evidence-line wording
@pytest.mark.parametrize("status, words", [("OPEN", "open"), ("CLOSED_PERMANENTLY", "permanently closed"),
                                           ("CLOSED_TEMPORARILY", "temporarily closed"),
                                           ("OPEN_FOR_BUSINESS_UNSPECIFIED", "OPEN_FOR_BUSINESS_UNSPECIFIED (Google's open status)")])
def test_open_status_words_never_hide_an_unknown_code(status, words):
    assert open_status_words(status) == words


def _by_check(snap) -> dict:
    return {f.check_id: f for f in run_checks(snap)}


def test_reworded_evidence_lines_keep_outcomes_values_and_numbers():
    p = raw_profile()
    p["openInfo"] = {"status": "CLOSED_TEMPORARILY"}
    snap = build_snapshot(profile=p, reviews=raw_reviews(14, answered=False),
                          google_updated={"location": {"phoneNumbers": {"primaryPhone": "+91 99999 00000"}}, "diffMask": "phoneNumbers"})
    f = _by_check(snap)
    # Open status: the code stays in the values, the words say the same thing.
    assert f["RSK_002"].outcome == Outcome.FAIL and f["RSK_002"].values == {"open_status": "CLOSED_TEMPORARILY"}
    assert f["RSK_002"].detail == "Google shows the business as temporarily closed"
    assert f["RSK_001"].outcome == Outcome.PASS and f["RSK_001"].detail == "Google shows the business as temporarily closed"
    assert f["HRS_007"].detail.startswith("Google shows the business as temporarily closed; regular hours ")
    # Google's changes: count and field names kept.
    assert f["RSK_005"].outcome == Outcome.FAIL and f["RSK_005"].detail == "Google changed 1 detail on your profile: phoneNumbers"
    # Medians stay labelled as medians.
    assert re.fullmatch(r"Typical post length: \d+ characters \(median\)", f["PST_012"].detail)
    for fid in ("PHO_001", "PHO_008", "PST_001", "PST_002", "ATT_001", "ATT_002", "RSK_008", "RSK_010"):
        assert re.search(r"\d", f[fid].detail) or fid in ("RSK_008", "RSK_010"), fid


def test_category_overlap_line_says_exactly_what_the_heuristic_measures():
    """CAT_004 passes when ANY word (4+ letters) of the Sendlo category appears in a Google category — a shared word,
    not a full match — so its evidence line must not claim more than that."""
    from app.services.audit.snapshot import SendloConfig

    f = _by_check(build_snapshot(sendlo=SendloConfig(account_scope="openid https://www.googleapis.com/auth/business.manage",
                                                     category="Hair salon")))["CAT_004"]
    assert "match" not in (f.detail or "")
    assert f.detail in ("Your Sendlo business type shares a word with one of your Google categories",
                        "Your Sendlo business type shares no words with your Google categories")


def test_missing_data_lines_never_read_as_a_failure():
    from app.services.audit.snapshot import SendloConfig

    f = _by_check(build_snapshot(sendlo=SendloConfig(account_scope=None)))
    assert f["RSK_008"].outcome == Outcome.UNKNOWN and f["RSK_008"].detail == "We have no record of the access you gave Sendlo"


def test_ai_sensitive_evidence_lines_are_unchanged():
    """Performance trends, year-on-year and search-term (brand) lines feed the AI validator's trend, year-on-year
    and brand-search rules (ai.py), so UX-2.1 left their wording exactly as it was."""
    src = Path(__file__).parent.parent / "app/services/audit/checks/relevance_performance_risk.py"
    text = src.read_text()
    for unchanged in ('f"{len(missing)} of {len(top)} top search terms are not reflected on the profile"',
                      'f"{non_brand} of {len(top)} top search terms are not brand searches ({share}%)"',
                      '"The business name has no distinctive word to tell brand searches apart"',
                      'f"{a} impressions vs {b} in the same period last year ({change:+d}%)"',
                      '"Not enough impressions to compare"'):
        assert unchanged in text, unchanged
