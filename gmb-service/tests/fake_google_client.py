"""A fake `GoogleBusinessProfileClient` standing in for Google in tests —
no real Google Cloud OAuth client exists in this environment to test
against (same situation instagram-service's `fake_graph_client.py`
documents for Meta). Mimics the shape of Google's real responses closely
enough to exercise `GmbOAuthService`/`LocationService` end to end.
"""

import uuid
from datetime import datetime, timezone

from app.services.google_client import GoogleOAuthGrantInvalidError
from sendlo_shared.exceptions import ExternalServiceException


class FakeGoogleBusinessProfileClient:
    def __init__(
        self,
        *,
        google_user_id: str | None = None,
        email: str = "owner@example.com",
        access_token: str = "fake-access-token",
        refresh_token: str | None = "fake-refresh-token",
        business_accounts: list[dict] | None = None,
        locations_by_account: dict[str, list[dict]] | None = None,
        profile_by_resource: dict[str, dict] | None = None,
        categories_by_name: dict[str, dict] | None = None,
    ) -> None:
        self.google_user_id = google_user_id or f"google-user-{uuid.uuid4().hex[:8]}"
        self.email = email
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.business_accounts = business_accounts or [{"name": "accounts/12345", "accountName": "Fake Business"}]
        self.locations_by_account = locations_by_account or {
            "accounts/12345": [
                {
                    "name": "accounts/12345/locations/67890",
                    "title": "Fake Location",
                    "storefrontAddress": {"addressLines": ["123 Main St"], "locality": "Faketown"},
                    "metadata": {"hasVoiceOfMerchant": True},
                }
            ]
        }
        self.revoked_tokens: list[str] = []
        # Audit XS-03: tokens whose revocation Google can't confirm right now (it raises, as the real client does).
        self.unrevokable_tokens: set[str] = set()
        self.refresh_calls = 0
        # Set True to simulate a refresh_token that Google has revoked —
        # `refresh_access_token` raises `GoogleOAuthGrantInvalidError`
        # (`invalid_grant`), exactly what the real client raises.
        self.refresh_should_fail = False
        # Any other token-endpoint outcome: an exception instance to raise
        # from `refresh_access_token` / `exchange_code_for_tokens` (takes
        # precedence over `refresh_should_fail`).
        self.refresh_error: Exception | None = None
        self.exchange_error: Exception | None = None
        # A refresh_token Google returns on refresh (OAuth 2.0 rotation).
        self.rotated_refresh_token: str | None = None
        # `refresh_token_expires_in` on the code exchange (time-limited grant).
        self.refresh_token_expires_in: int | None = None
        self.refresh_tokens_used: list[str] = []
        self.exchange_calls = 0

        # --- Profile sync (GMB-2) ---
        # Keyed by the BARE `locations/{id}` form `get_location` receives
        # (not the fully-qualified stored form) — a sensible default so
        # tests that don't care about profile-sync specifics (e.g.
        # `test_enable_then_disable_location`) get a clean success with no
        # extra setup.
        self.profile_by_resource: dict[str, dict] = profile_by_resource or {
            "locations/67890": {
                "name": "locations/67890",
                "title": "Fake Location",
                "storefrontAddress": {"addressLines": ["123 Main St"], "locality": "Faketown"},
                "phoneNumbers": {"primaryPhone": "+1 555-0100"},
                "websiteUri": "https://fake-location.example.com",
                "categories": {"primaryCategory": {"name": "gcid:restaurant", "displayName": "Restaurant"}},
                "regularHours": {
                    "periods": [
                        {
                            "openDay": "MONDAY",
                            "openTime": {"hours": 9},
                            "closeDay": "MONDAY",
                            "closeTime": {"hours": 17},
                        }
                    ]
                },
                "openInfo": {"status": "OPEN"},
                "metadata": {"placeId": "ChIJfake12345"},
            }
        }
        # location_resource (bare form) -> queue of (dict | Exception),
        # consumed one per `get_location` call for that resource — same
        # shape as `review_pages` below. Empty/missing queue falls back to
        # `profile_by_resource`.
        self.get_location_queue: dict[str, list] = {}
        self.get_location_calls = 0
        self.get_location_call_log: list[str] = []

        # --- Categories (GMB-10B-1) ---
        # category `name` id -> a `Category` dict (typically carrying
        # `serviceTypes: [{serviceTypeId, displayName}, ...]`). Default
        # `{}` -> `get_categories` always returns nothing resolved
        # (structured service items stay `resolved: false`), matching
        # tests that don't care about service-item resolution.
        self.categories_by_name: dict[str, dict] = categories_by_name or {}
        self.get_categories_calls = 0
        self.get_categories_call_log: list[list[str]] = []
        # Set to an Exception instance to simulate `categories.batchGet`
        # itself failing (permission/rate-limit/transport) — consumed
        # once, then cleared, mirroring the other "next call raises"
        # queues below.
        self.get_categories_should_raise: Exception | None = None

        # --- Review sync (Phase 2) ---
        # location_resource -> queue of (dict page | Exception), consumed
        # one per `list_reviews_page` call for that resource. A dict is
        # returned as-is; an Exception instance is raised. Empty/missing
        # queue returns one empty page (no reviews, no nextPageToken).
        self.review_pages: dict[str, list] = {}
        self.list_reviews_calls = 0
        self.list_reviews_call_log: list[tuple[str, str | None]] = []

        # --- Review reply read + publish (GMB-5) ---
        # review_resource -> queue of (dict | Exception), consumed one per
        # `get_review`/`update_review_reply` call for that resource — same
        # shape as `review_pages`/`get_location_queue` above. Empty/missing
        # `get_review_queue` returns a review with NO existing reply (the
        # common case); empty/missing `update_review_reply_queue` echoes
        # back a successful `ReviewReply` matching whatever `comment` was
        # sent, so a test that doesn't care about the exact response still
        # gets a realistic, self-consistent success.
        self.get_review_queue: dict[str, list] = {}
        self.get_review_calls = 0
        self.get_review_call_log: list[str] = []
        self.update_review_reply_queue: dict[str, list] = {}
        self.update_review_reply_calls = 0
        self.update_review_reply_call_log: list[tuple[str, str]] = []

        # --- Local Posts create + get (GMB-6) ---
        # location_resource -> queue of (dict | Exception), consumed one
        # per `create_local_post` call for that location. Empty/missing
        # queue echoes back a successful `LocalPost` (state LIVE, `name`
        # synthesized as "{location_resource}/localPosts/fake-{n}")
        # matching whatever `post` body was sent, so a test that doesn't
        # care about the exact response still gets a realistic,
        # self-consistent success.
        self.create_local_post_queue: dict[str, list] = {}
        self.create_local_post_calls = 0
        self.create_local_post_call_log: list[tuple[str, dict]] = []
        # post_resource -> queue of (dict | Exception), consumed one per
        # `get_local_post` call for that resource.
        self.get_local_post_queue: dict[str, list] = {}
        self.get_local_post_calls = 0
        self.get_local_post_call_log: list[str] = []
        # --- GMB-12H-1: Local Posts patch + delete ---
        # post_resource -> queue of (dict | Exception) / (None | Exception).
        # An empty queue: patch echoes a LIVE post with the sent fields
        # (a masked field absent from `fields` is cleared, like Google);
        # delete succeeds.
        self.patch_local_post_queue: dict[str, list] = {}
        self.patch_local_post_call_log: list[tuple[str, dict, list[str]]] = []
        self.delete_local_post_queue: dict[str, list] = {}
        self.delete_local_post_call_log: list[str] = []
        # --- GMB-12I-1: read-only list. location_resource -> queue of pages,
        # each `(posts, next_page_token)` or an Exception. Empty -> `([], None)`.
        self.list_local_posts_queue: dict[str, list] = {}
        self.list_local_posts_call_log: list[tuple[str, int, str | None]] = []
        # --- GMB-AUDIT-1: read-only audit calls. Each attribute is either a
        # value (returned on every call), an Exception (raised), or — for the
        # paged ones — a list consumed one page per call. `audit_call_log`
        # records every audit method name called, in order.
        self.audit_profile: dict | Exception | None = None  # None -> profile_by_resource
        self.google_updated: dict | Exception = {}
        self.location_attributes: dict | Exception = {"attributes": []}
        self.available_attributes: list | Exception = []
        self.audit_post_pages: list = []  # [(posts, next_token) | Exception]
        self.media_pages: list = []  # [dict | Exception]
        self.customer_media_count: int | None | Exception = 0
        self.daily_metrics: dict | Exception = {}
        self.keyword_pages: list = []  # [dict | Exception]
        # GMB-AUDIT-2 (read-only Verifications / Place Actions)
        self.voice_of_merchant: dict | Exception = {"hasVoiceOfMerchant": True, "hasBusinessAuthority": True}
        self.verification_pages: list = []  # [dict | Exception]
        self.action_link_pages: list = []
        self.action_type_pages: list = []
        self.audit_call_log: list[str] = []
        # --- GMB-PHOTOS-1: location media (startUpload -> bytes -> create; delete; list).
        # Each `*_queue` is a list of (value | Exception) consumed one per call; an empty
        # queue succeeds realistically. `media_call_log` records (method, detail) in order.
        self.start_media_upload_queue: list = []
        self.upload_media_bytes_queue: list = []
        self.create_location_media_queue: list = []
        self.delete_location_media_queue: list = []
        # media_name -> queue of (dict | Exception); empty -> {"name": media_name, "mediaFormat": "PHOTO"}
        self.get_location_media_queue: dict[str, list] = {}
        self.location_media_pages: list = []  # [(items, next_token) | Exception]
        self.media_call_log: list[tuple[str, str]] = []
        self.uploaded_media_bytes: list[bytes] = []
        self.created_media: list[dict] = []
        self.media_access_tokens: list[str] = []

    async def close(self) -> None:
        pass

    def build_authorization_url(self, *, state: str) -> str:
        return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"

    async def exchange_code_for_tokens(self, *, code: str) -> dict:
        self.exchange_calls += 1
        if self.exchange_error is not None:
            raise self.exchange_error
        response = {
            "access_token": self.access_token,
            "expires_in": 3600,
            "scope": "openid email https://www.googleapis.com/auth/business.manage",
            "token_type": "Bearer",
        }
        # Google omits the key entirely (not `null`) when it issues no refresh token.
        if self.refresh_token is not None:
            response["refresh_token"] = self.refresh_token
        if self.refresh_token_expires_in is not None:
            response["refresh_token_expires_in"] = self.refresh_token_expires_in
        return response

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        self.refresh_calls += 1
        self.refresh_tokens_used.append(refresh_token)
        if self.refresh_error is not None:
            raise self.refresh_error
        if self.refresh_should_fail:
            # What the real client raises for Google's 400 `invalid_grant`.
            raise GoogleOAuthGrantInvalidError(
                grant_type="refresh_token",
                http_status=400,
                oauth_error="invalid_grant",
                oauth_error_description="Token has been expired or revoked.",
            )
        response = {"access_token": f"refreshed-{self.refresh_calls}", "expires_in": 3600}
        if self.rotated_refresh_token is not None:
            response["refresh_token"] = self.rotated_refresh_token
        return response

    async def revoke_token(self, *, token: str) -> None:
        self.revoked_tokens.append(token)

    async def revoke_token_for_deletion(self, *, token: str) -> str:
        """Records every attempt in `revoked_tokens`, also one Google doesn't confirm."""
        answer = "already_invalid" if token in self.revoked_tokens else "revoked"
        self.revoked_tokens.append(token)
        if token in self.unrevokable_tokens:
            raise ExternalServiceException("Google token revocation failed")
        return answer

    async def get_userinfo(self, *, access_token: str) -> dict:
        return {"sub": self.google_user_id, "email": self.email, "email_verified": True}

    async def list_business_accounts(self, *, access_token: str) -> list[dict]:
        return self.business_accounts

    async def list_locations(self, *, access_token: str, account_resource: str) -> list[dict]:
        return self.locations_by_account.get(account_resource, [])

    async def get_location(self, *, access_token: str, location_resource: str) -> dict:
        self.get_location_calls += 1
        self.get_location_call_log.append(location_resource)
        queue = self.get_location_queue.get(location_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return self.profile_by_resource.get(location_resource, {})

    async def get_categories(
        self, *, access_token: str, category_names: list[str], language_code: str = "en"
    ) -> list[dict]:
        self.get_categories_calls += 1
        self.get_categories_call_log.append(list(category_names))
        if self.get_categories_should_raise is not None:
            exc = self.get_categories_should_raise
            self.get_categories_should_raise = None
            raise exc
        return [self.categories_by_name[name] for name in category_names if name in self.categories_by_name]

    async def list_reviews_page(
        self, *, access_token: str, location_resource: str, page_token: str | None = None, page_size: int = 50
    ) -> dict:
        self.list_reviews_calls += 1
        self.list_reviews_call_log.append((location_resource, page_token))
        queue = self.review_pages.get(location_resource)
        if not queue:
            return {"reviews": []}
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def get_review(self, *, access_token: str, review_resource: str) -> dict:
        self.get_review_calls += 1
        self.get_review_call_log.append(review_resource)
        queue = self.get_review_queue.get(review_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"name": review_resource, "reviewReply": {}}

    async def update_review_reply(self, *, access_token: str, review_resource: str, comment: str) -> dict:
        self.update_review_reply_calls += 1
        self.update_review_reply_call_log.append((review_resource, comment))
        queue = self.update_review_reply_queue.get(review_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"comment": comment, "updateTime": "2026-08-01T00:00:00Z", "reviewReplyState": "PENDING"}

    async def create_local_post(self, *, access_token: str, location_resource: str, post: dict) -> dict:
        self.create_local_post_calls += 1
        self.create_local_post_call_log.append((location_resource, post))
        queue = self.create_local_post_queue.get(location_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        name = f"{location_resource}/localPosts/fake-{self.create_local_post_calls}"
        response = {
            "name": name,
            "languageCode": post.get("languageCode"),
            "summary": post.get("summary"),
            "topicType": post.get("topicType"),
            "state": "LIVE",
        }
        # GMB-8: a realistic default success echoes back whatever
        # `callToAction` was sent (a real Google response would confirm
        # what it accepted) — only present when the request actually sent
        # one, matching Google's own "field omitted means no CTA" shape.
        if "callToAction" in post:
            response["callToAction"] = post["callToAction"]
        # GMB-10E: like Google, echo an accepted photo as a Google-hosted
        # MediaItem (its own `googleUrl`, NOT the `sourceUrl` we sent).
        if post.get("media"):
            response["media"] = [
                {
                    "name": f"{name}/media/fake-media-{self.create_local_post_calls}",
                    "mediaFormat": m.get("mediaFormat"),
                    "googleUrl": "https://lh3.googleusercontent.com/fake-hosted-copy",
                }
                for m in post["media"]
            ]
        return response

    async def get_local_post(self, *, access_token: str, post_resource: str) -> dict:
        self.get_local_post_calls += 1
        self.get_local_post_call_log.append(post_resource)
        queue = self.get_local_post_queue.get(post_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return {"name": post_resource, "state": "LIVE"}

    async def patch_local_post(
        self, *, access_token: str, post_resource: str, fields: dict, update_mask: list[str]
    ) -> dict:
        self.patch_local_post_call_log.append((post_resource, dict(fields), list(update_mask)))
        queue = self.patch_local_post_queue.get(post_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        response = {"name": post_resource, "state": "LIVE", "topicType": "STANDARD"}
        for field in update_mask:
            if field in fields:
                response[field] = fields[field]
        return response

    async def list_local_posts(
        self, *, access_token: str, location_resource: str, page_size: int, page_token: str | None = None
    ) -> tuple[list[dict], str | None]:
        self.list_local_posts_call_log.append((location_resource, page_size, page_token))
        queue = self.list_local_posts_queue.get(location_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return [], None

    async def delete_local_post(self, *, access_token: str, post_resource: str) -> None:
        self.delete_local_post_call_log.append(post_resource)
        queue = self.delete_local_post_queue.get(post_resource)
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
        return None


    # ------------------------------------------------------------------ GMB-PHOTOS-1
    def _media_next(self, queue: list, default):
        if queue:
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return default

    async def start_media_upload(self, *, access_token: str, location_resource: str) -> str:
        self.media_call_log.append(("start_media_upload", location_resource))
        self.media_access_tokens.append(access_token)
        return self._media_next(self.start_media_upload_queue, f"upload-ref-{uuid.uuid4().hex[:12]}")

    async def upload_media_bytes(self, *, access_token: str, upload_resource: str, data: bytes, content_type: str) -> None:
        self.media_call_log.append(("upload_media_bytes", upload_resource))
        self.media_access_tokens.append(access_token)
        self._media_next(self.upload_media_bytes_queue, None)
        self.uploaded_media_bytes.append(data)

    async def create_location_media(
        self, *, access_token: str, location_resource: str, upload_resource: str, category: str
    ) -> dict:
        self.media_call_log.append(("create_location_media", category))
        self.media_access_tokens.append(access_token)
        default = {
            "name": f"{location_resource}/media/fake-{len(self.created_media) + 1}",
            "mediaFormat": "PHOTO", "locationAssociation": {"category": category},
            "createTime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }
        item = self._media_next(self.create_location_media_queue, default)
        self.created_media.append(item)
        return item

    async def delete_location_media(self, *, access_token: str, media_name: str) -> None:
        self.media_call_log.append(("delete_location_media", media_name))
        self._media_next(self.delete_location_media_queue, None)

    async def get_location_media(self, *, access_token: str, media_name: str) -> dict:
        self.media_call_log.append(("get_location_media", media_name))
        return self._media_next(self.get_location_media_queue.setdefault(media_name, []),
                                {"name": media_name, "mediaFormat": "PHOTO"})

    async def list_location_media_page(
        self, *, access_token: str, location_resource: str, page_size: int = 100, page_token: str | None = None
    ) -> tuple[list[dict], str | None]:
        self.media_call_log.append(("list_location_media_page", page_token or ""))
        return self._media_next(self.location_media_pages, ([], None))

    # ------------------------------------------------------------------ audit
    def _audit(self, name: str, value):
        self.audit_call_log.append(name)
        if isinstance(value, Exception):
            raise value
        return value

    def _audit_page(self, name: str, pages: list, default):
        self.audit_call_log.append(name)
        if not pages:
            return default
        item = pages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def get_location_for_audit(self, *, access_token: str, location_resource: str) -> dict:
        if self.audit_profile is None:
            self.audit_call_log.append("get_location_for_audit")
            return self.profile_by_resource.get(location_resource, {})
        return self._audit("get_location_for_audit", self.audit_profile)

    async def get_google_updated(self, *, access_token: str, location_resource: str) -> dict:
        return self._audit("get_google_updated", self.google_updated)

    async def get_location_attributes(self, *, access_token: str, location_resource: str) -> dict:
        return self._audit("get_location_attributes", self.location_attributes)

    async def list_available_attributes(self, *, access_token: str, location_resource: str, max_pages: int = 5) -> list[dict]:
        return self._audit("list_available_attributes", self.available_attributes)

    async def list_local_posts_for_audit(
        self, *, access_token: str, location_resource: str, page_size: int = 100, page_token: str | None = None
    ) -> tuple[list[dict], str | None]:
        return self._audit_page("list_local_posts_for_audit", self.audit_post_pages, ([], None))

    async def list_media_page(
        self, *, access_token: str, location_resource: str, page_size: int = 100, page_token: str | None = None
    ) -> dict:
        return self._audit_page("list_media_page", self.media_pages, {"mediaItems": [], "totalMediaItemCount": 0})

    async def get_customer_media_count(self, *, access_token: str, location_resource: str) -> int | None:
        return self._audit("get_customer_media_count", self.customer_media_count)

    async def fetch_daily_metrics(self, *, access_token: str, location_resource: str, metrics: list[str], start, end) -> dict:
        return self._audit("fetch_daily_metrics", self.daily_metrics)

    async def list_search_keywords_monthly(
        self, *, access_token: str, location_resource: str, start, end, page_token: str | None = None
    ) -> dict:
        return self._audit_page("list_search_keywords_monthly", self.keyword_pages, {})

    async def get_voice_of_merchant_state(self, *, access_token: str, location_resource: str) -> dict:
        return self._audit("get_voice_of_merchant_state", self.voice_of_merchant)

    async def list_verifications(self, *, access_token: str, location_resource: str, page_token: str | None = None) -> dict:
        return self._audit_page("list_verifications", self.verification_pages, {})

    async def list_place_action_links(self, *, access_token: str, location_resource: str, page_token: str | None = None) -> dict:
        return self._audit_page("list_place_action_links", self.action_link_pages, {})

    async def list_place_action_types_for_location(
        self, *, access_token: str, location_resource: str, page_token: str | None = None
    ) -> dict:
        return self._audit_page("list_place_action_types_for_location", self.action_type_pages, {})


def invalid_request(*, status: int = 400, fields: tuple[str, ...] = (), message: str = "Invalid request"):
    """GMB-10E-FIX-1: the exception the REAL client raises for a 400/422 —
    `fields` are the `google.rpc.BadRequest` field paths Google named (empty
    = a generic rejection with no field information)."""
    from app.services.google_client import GoogleInvalidRequestError

    return GoogleInvalidRequestError(
        f"Google rejected the request ({status}): {message}",
        status_code=status,
        google_status="INVALID_ARGUMENT",
        field_paths=tuple(fields),
    )
