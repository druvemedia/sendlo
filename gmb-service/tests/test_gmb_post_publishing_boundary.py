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


def test_list_local_posts_is_reachable_only_from_the_publish_unknown_verification():
    """GMB-6 Step 9/FIX-A forbade list/content-based reconciliation; GMB-12I-1
    (explicitly approved) narrows that rule instead of dropping it: the
    read-only `list_local_posts` exists, but the ONLY caller in the codebase is
    the owner-triggered PUBLISH_UNKNOWN verification module — never publish,
    reconciliation of a known id, a worker, or any create fallback."""
    callers = [
        p.relative_to(_APP_DIR).as_posix()
        for p in _APP_DIR.rglob("*.py")
        if "list_local_posts(" in p.read_text(encoding="utf-8")
        and "def list_local_posts" not in p.read_text(encoding="utf-8")
    ]
    assert callers == ["services/gmb_post_publication_verification.py"]


def test_publication_verification_never_creates_patches_or_deletes():
    source = (_APP_DIR / "services" / "gmb_post_publication_verification.py").read_text(encoding="utf-8")
    for forbidden in ("create_local_post", "patch_local_post", "delete_local_post", "_publish_impl",
                      "_create_with_media_fallback", "_create_local_post_with_retry"):
        assert forbidden not in source, forbidden
    workers = (_APP_DIR / "workers")
    assert not any("verify_publication" in p.read_text(encoding="utf-8") for p in workers.rglob("*.py"))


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
# requirement. Nothing here constructs or sends an `event`/`offer`
# payload — GMB-6/GMB-8 never do (see `GmbPostType`'s own docstring for
# why). `callToAction` IS constructed for `UPDATE` posts as of GMB-8 —
# see `test_gmb_post_publishing_service.py`'s own structured-CTA tests
# for live verification of the actual payload construction.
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


# ----------------------------------------------------------------------
# GMB-8: structured callToAction (OWNER-INPUT-ONLY) static guards.
# ----------------------------------------------------------------------
def test_cta_action_type_enum_matches_the_authoritative_contract():
    """Exactly the six currently-supported, non-deprecated Google
    `callToAction.actionType` values — never the deprecated `GET_OFFER`,
    never an invented value."""
    from app.models.enums import GmbPostCtaActionType

    assert {t.value for t in GmbPostCtaActionType} == {
        "BOOK", "ORDER", "SHOP", "LEARN_MORE", "SIGN_UP", "CALL",
    }


def test_ai_generation_service_never_writes_structured_cta_fields():
    """GMB-8: structured CTA is OWNER-INPUT-ONLY — the AI generation
    service must never assign `cta_action_type`/`cta_url` (there isn't
    even a generation-stage column to assign — see
    `GmbPostGenerationAttempt`'s own docstring for why)."""
    generation_source = (_APP_DIR / "services" / "gmb_post_generation_service.py").read_text(encoding="utf-8")
    assert "cta_action_type" not in generation_source
    assert "cta_url" not in generation_source


def test_ai_output_schema_never_includes_structured_cta_fields():
    """The AI JSON-schema output contract stays exactly
    `{title, body, cta_text}` — GMB-8 adds no `cta_action_type`/`cta_url`
    output slot for the model to (mis)fill in."""
    prompts_source = (_APP_DIR / "services" / "ai" / "post_prompts.py").read_text(encoding="utf-8")
    assert "cta_action_type" not in prompts_source
    assert "cta_url" not in prompts_source
    input_source = (_APP_DIR / "services" / "ai" / "post_input.py").read_text(encoding="utf-8")
    assert "cta_action_type" not in input_source
    assert "cta_url" not in input_source


# ----------------------------------------------------------------------
# GMB-12H-1: live-post update/delete boundary.
# ----------------------------------------------------------------------
def test_patch_and_delete_local_post_are_only_called_from_the_post_publishing_service():
    for method in ("patch_local_post(", "delete_local_post("):
        callers = [
            p.relative_to(_APP_DIR).as_posix()
            for p in _APP_DIR.rglob("*.py")
            if method in p.read_text(encoding="utf-8") and f"def {method}" not in p.read_text(encoding="utf-8")
        ]
        assert callers == ["services/gmb_post_publishing_service.py"], (method, callers)


def test_live_post_actions_never_create_a_post():
    """`google_update`/`google_unpublish` (and their helpers) may only address
    the stored resource id — never `create_local_post`, never a list."""
    import inspect

    from app.services.gmb_post_publishing_service import GmbPostPublishingService as S

    for fn in (S.google_update, S.google_unpublish, S._patch_local_post_with_retry,
               S._delete_local_post_with_retry, S._live_post_account, S._action_failed):
        source = inspect.getsource(fn)
        assert "create_local_post" not in source and "_create_with_media_fallback" not in source
        assert "_publish_impl" not in source and "list_local_post" not in source


def test_unpublished_is_neither_publishable_nor_approvable():
    from app.models.enums import GmbPostWorkflowStatus
    from app.services.gmb_post_publishing_service import _APPROVABLE_WORKFLOW_STATES, _PUBLISHABLE_WORKFLOW_STATES

    assert GmbPostWorkflowStatus.UNPUBLISHED.value not in _PUBLISHABLE_WORKFLOW_STATES
    assert GmbPostWorkflowStatus.UNPUBLISHED.value not in _APPROVABLE_WORKFLOW_STATES
