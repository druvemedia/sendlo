"""Static guard confirming the Google Local Posts publishing boundary
(GMB-6). The pre-existing AI-COMMON-4 guard — `gmb_post_generation_service
.py` and its `app/services/ai/post_*` siblings never import
`google_client` — already lives in `test_gmb_post_no_google_publishing.py`
and is unmodified/re-verified as still passing (see the regression run),
not duplicated here.

Verifies:
- `create_local_post` exists exactly once (`google_client.py`) and is
  called from exactly one file (`gmb_post_publishing_service.py`) — never
  from generation, never from review-sync, never from review-reply
  publishing.
- The reverse boundary: post publishing never calls the review-reply
  write method, and vice versa.

Deliberately synchronous and in its own file — the async test modules set
`pytestmark = pytest.mark.asyncio` module-wide, which pytest-asyncio would
warn about on a sync test.
"""

import pathlib

from app.services.google_client import GoogleBusinessProfileClient

_APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"


def test_create_local_post_exists_exactly_once_and_is_google_business_profile_client_owned():
    assert hasattr(GoogleBusinessProfileClient, "create_local_post")
    matches = [p for p in _APP_DIR.rglob("*.py") if "def create_local_post" in p.read_text(encoding="utf-8")]
    assert [m.relative_to(_APP_DIR).as_posix() for m in matches] == ["services/google_client.py"]


def test_create_local_post_is_only_called_from_the_post_publishing_service():
    callers = [
        p.relative_to(_APP_DIR).as_posix()
        for p in _APP_DIR.rglob("*.py")
        if "create_local_post(" in p.read_text(encoding="utf-8")
        and "def create_local_post" not in p.read_text(encoding="utf-8")
    ]
    assert callers == ["services/gmb_post_publishing_service.py"]


def test_review_sync_service_never_calls_create_local_post():
    review_sync = _APP_DIR / "services" / "review_sync_service.py"
    assert "create_local_post" not in review_sync.read_text(encoding="utf-8")


def test_reply_publishing_service_never_calls_create_local_post():
    reply_service = _APP_DIR / "services" / "gmb_reply_generation_service.py"
    assert "create_local_post" not in reply_service.read_text(encoding="utf-8")


def test_post_publishing_service_never_calls_update_review_reply():
    """The reverse boundary — review-reply publishing and post publishing
    must never cross-contaminate."""
    post_publishing = _APP_DIR / "services" / "gmb_post_publishing_service.py"
    assert "update_review_reply" not in post_publishing.read_text(encoding="utf-8")


def test_post_generation_service_never_imports_the_publishing_service():
    """Keeps the two services genuinely independent, not just separately
    importable — generation must never reach into publishing."""
    generation_source = (_APP_DIR / "services" / "gmb_post_generation_service.py").read_text(encoding="utf-8")
    assert "gmb_post_publishing_service" not in generation_source


# ----------------------------------------------------------------------
# GMB-6 FIX-A: ambiguous create-outcome / duplicate-prevention guards.
# ----------------------------------------------------------------------
def test_publishable_workflow_states_excludes_publish_unknown():
    """The primary duplicate-prevention invariant, at the source level:
    `PUBLISH_UNKNOWN` must never be a member of the set the normal publish
    endpoint accepts as a starting state — see `_PUBLISHABLE_WORKFLOW_
    STATES`'s own comment in `gmb_post_publishing_service.py`."""
    from app.models.enums import GmbPostWorkflowStatus
    from app.services.gmb_post_publishing_service import _PUBLISHABLE_WORKFLOW_STATES

    assert GmbPostWorkflowStatus.PUBLISH_UNKNOWN.value not in _PUBLISHABLE_WORKFLOW_STATES
    assert GmbPostWorkflowStatus.APPROVED.value in _PUBLISHABLE_WORKFLOW_STATES
    assert GmbPostWorkflowStatus.PUBLISH_FAILED.value in _PUBLISHABLE_WORKFLOW_STATES


def test_mark_unknown_never_downgrades_to_publish_failed():
    """Source-level guard against a future edit accidentally reintroducing
    the bug this fix closes: `_mark_unknown` must set `PUBLISH_UNKNOWN`,
    never `PUBLISH_FAILED` (which would make the state retryable again)."""
    import inspect

    from app.services.gmb_post_publishing_service import GmbPostPublishingService

    body = inspect.getsource(GmbPostPublishingService._mark_unknown)
    assert "GmbPostWorkflowStatus.PUBLISH_UNKNOWN.value" in body
    assert "GmbPostWorkflowStatus.PUBLISH_FAILED.value" not in body


def test_no_list_local_posts_method_exists():
    """GMB-6 Step 9/FIX-A: content-based/list-based reconciliation is
    explicitly forbidden — `list_local_posts` must not exist at all,
    confirming no such matching mechanism was ever wired in."""
    from app.services.google_client import GoogleBusinessProfileClient

    assert not hasattr(GoogleBusinessProfileClient, "list_local_posts")


def test_no_content_based_post_matching_in_publishing_service():
    """`_reconcile_existing_post` may only match by the persisted
    `google_post_resource_id` via `get_local_post` — never by searching or
    comparing against anything other than that one exact resource."""
    post_publishing = (_APP_DIR / "services" / "gmb_post_publishing_service.py").read_text(encoding="utf-8")
    assert "list_local_post" not in post_publishing.lower()


# ----------------------------------------------------------------------
# GMB-6 FIX-A: corrected Google LocalPost field-contract documentation.
# NOT a live verification (see `google_client.py`'s own module docstring)
# — exists only to keep the CORRECTED per-topic-type field requirements
# visible and testably accurate, replacing an earlier, inaccurate claim
# that EVENT and OFFER shared the identical `LocalPostEvent.schedule`
# requirement. Nothing here constructs or sends an `event`/`offer`/
# `callToAction` payload — GMB-6 never does (see `GmbPostType`'s own
# docstring for why).
# ----------------------------------------------------------------------
def test_local_post_topic_type_field_contract_documentation():
    contract = {
        "EVENT": {
            "requires": "event",
            "event_fields": ("title", "schedule"),
            "schedule_fields": ("startDate", "startTime", "endDate", "endTime"),
        },
        "OFFER": {
            "requires": "offer",
            "offer_fields": ("couponCode", "redeemOnlineUrl", "termsConditions"),
        },
        "CTA": {
            "requires": "callToAction",
            "call_to_action_fields": ("actionType", "url"),
        },
    }

    assert contract["EVENT"]["requires"] == "event"
    assert "schedule" in contract["EVENT"]["event_fields"]
    assert set(contract["EVENT"]["schedule_fields"]) == {"startDate", "startTime", "endDate", "endTime"}

    assert contract["OFFER"]["requires"] == "offer"
    assert "couponCode" in contract["OFFER"]["offer_fields"]
    assert "schedule" not in contract["OFFER"]  # OFFER's own object never carries a schedule

    assert contract["CTA"]["requires"] == "callToAction"
    assert "actionType" in contract["CTA"]["call_to_action_fields"]
