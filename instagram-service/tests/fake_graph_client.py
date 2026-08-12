"""A hand-written stand-in for `InstagramGraphClient` used by service/API
tests — swaps out the real Meta HTTP calls (which this environment has no
credentials to make) while exercising `InstagramOAuthService`'s actual
business logic against the real, migrated `instagram` schema.

Instagram Login shape: no Facebook Pages, no page tokens — the account
that authorizes IS the account being connected, so there's nothing to
enumerate/discover here anymore (see the pre-migration version of this
file in git history for the Facebook Login for Business shape this replaced).
"""


class FakeInstagramGraphClient:
    def __init__(
        self,
        *,
        instagram_user_id: str = "fake-ig-user-id",
        account_details: dict | None = None,
    ) -> None:
        self.instagram_user_id = instagram_user_id
        self.account_details = account_details or {
            "user_id": instagram_user_id,
            "username": "fake_creator",
            "account_type": "BUSINESS",
            "name": "Fake Creator",
            "profile_picture_url": "https://example.com/fake-profile.jpg",
            "followers_count": 1234,
            "media_count": 56,
            "biography": "Just a fake creator for tests",
            "website": "https://example.com",
        }
        self.subscribed_accounts: list[str] = []
        self.unsubscribed_accounts: list[str] = []
        self.sent_dms: list[dict] = []
        self.next_message_id: str | None = "fake-meta-message-id"
        self.raise_on_send: Exception | None = None
        self.raise_on_get_account_details: Exception | None = None

        # Send API (an open conversation only — SendDMExecutor's
        # conversation_open branch), distinct from sent_dms (Private Reply).
        self.sent_messages: list[dict] = []
        self.raise_on_send_message: Exception | None = None

        # Public reply (PublicReplyExecutor) controls.
        self.public_replies: list[dict] = []
        self.next_reply_id: str | None = "fake-reply-comment-id"
        self.raise_on_reply: Exception | None = None

        # Hide comment (HideCommentExecutor) controls.
        self.hidden_comments: list[dict] = []
        self.next_hide_result: bool = True
        self.raise_on_hide: Exception | None = None

        # Token refresh (token_refresh_worker) controls.
        self.refresh_calls: list[str] = []
        self.next_refresh_token: str = "refreshed-long-lived-token"
        self.next_refresh_expires_in: int | None = 5184000
        self.raise_on_refresh: Exception | None = None

        # Media sync (MediaSyncService) controls. `media_pages` is consumed
        # in order, one page per `get_media` call — set it to a list of
        # `{"data": [...], "paging": {...}}` dicts to simulate multi-page
        # responses; defaults to one empty page (nothing to sync).
        self.media_pages: list[dict] = [{"data": [], "paging": {}}]
        self.get_media_calls: list[str | None] = []

        # Media URL refresh (media_url_refresh_worker) controls. Keyed by
        # platform_media_id; a ready-to-use "fresh" URL is synthesized for
        # any id not explicitly seeded, so most tests don't need to set
        # this up at all. `raise_on_get_media_url_fields` is checked before
        # any per-id lookup, for simulating a blanket Graph outage.
        self.media_url_fields: dict[str, dict] = {}
        self.get_media_url_fields_calls: list[str] = []
        self.raise_on_get_media_url_fields: Exception | None = None

        # Follow verification (Follow to Get Link) controls.
        # `next_is_user_follow_business=True/False` for a normal response;
        # `raise_on_get_user_follow_status` to simulate a Meta error
        # (MetaConsentRequiredError/MetaGraphRateLimitedError/generic
        # ExternalServiceException — set to whichever the test needs).
        self.get_user_follow_status_calls: list[dict] = []
        self.next_is_user_follow_business: bool | None = True
        self.raise_on_get_user_follow_status: Exception | None = None

    def build_authorization_url(self, *, state: str) -> str:
        return f"https://www.instagram.com/oauth/authorize?state={state}"

    async def exchange_code_for_short_lived_token(self, *, code: str) -> tuple[str, str]:
        return f"short-lived-for-{code}", self.instagram_user_id

    async def exchange_for_long_lived_token(self, *, short_lived_token: str) -> tuple[str, int | None]:
        return f"long-lived-for-{short_lived_token}", 5184000

    async def refresh_long_lived_token(self, *, current_token: str) -> tuple[str, int | None]:
        self.refresh_calls.append(current_token)
        if self.raise_on_refresh is not None:
            raise self.raise_on_refresh
        return self.next_refresh_token, self.next_refresh_expires_in

    async def get_instagram_account_details(self, *, access_token: str) -> dict:
        if self.raise_on_get_account_details is not None:
            raise self.raise_on_get_account_details
        return self.account_details

    async def subscribe_account_webhooks(self, *, access_token: str) -> bool:
        self.subscribed_accounts.append(access_token)
        return True

    async def unsubscribe_account_webhooks(self, *, access_token: str) -> bool:
        self.unsubscribed_accounts.append(access_token)
        return True

    async def send_dm(
        self,
        *,
        instagram_user_id: str,
        comment_id: str,
        message: str,
        access_token: str,
        buttons: list[dict] | None = None,
    ) -> str | None:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent_dms.append(
            {
                "instagram_user_id": instagram_user_id,
                "comment_id": comment_id,
                "message": message,
                "access_token": access_token,
                "buttons": buttons,
            }
        )
        return self.next_message_id

    async def send_message(
        self,
        *,
        instagram_user_id: str,
        recipient_id: str,
        message: str,
        access_token: str,
        buttons: list[dict] | None = None,
    ) -> str | None:
        if self.raise_on_send_message is not None:
            raise self.raise_on_send_message
        self.sent_messages.append(
            {
                "buttons": buttons,
                "instagram_user_id": instagram_user_id,
                "recipient_id": recipient_id,
                "message": message,
                "access_token": access_token,
            }
        )
        return self.next_message_id

    async def reply_to_comment(self, *, comment_id: str, message: str, access_token: str) -> str | None:
        if self.raise_on_reply is not None:
            raise self.raise_on_reply
        self.public_replies.append(
            {"comment_id": comment_id, "message": message, "access_token": access_token}
        )
        return self.next_reply_id

    async def hide_comment(self, *, comment_id: str, access_token: str) -> bool:
        if self.raise_on_hide is not None:
            raise self.raise_on_hide
        self.hidden_comments.append({"comment_id": comment_id, "access_token": access_token})
        return self.next_hide_result

    async def get_media(
        self, *, access_token: str, after: str | None = None, limit: int = 25
    ) -> dict:
        self.get_media_calls.append(after)
        if self.media_pages:
            return self.media_pages.pop(0)
        return {"data": [], "paging": {}}

    async def get_media_url_fields(self, *, media_id: str, access_token: str) -> dict:
        self.get_media_url_fields_calls.append(media_id)
        if self.raise_on_get_media_url_fields is not None:
            raise self.raise_on_get_media_url_fields
        return self.media_url_fields.get(
            media_id, {"media_url": f"https://fresh.example.com/{media_id}", "thumbnail_url": None}
        )

    async def get_user_follow_status(self, *, instagram_scoped_id: str, access_token: str) -> dict:
        self.get_user_follow_status_calls.append(
            {"instagram_scoped_id": instagram_scoped_id, "access_token": access_token}
        )
        if self.raise_on_get_user_follow_status is not None:
            raise self.raise_on_get_user_follow_status
        return {"is_user_follow_business": self.next_is_user_follow_business}
