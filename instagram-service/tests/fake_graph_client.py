"""A hand-written stand-in for `InstagramGraphClient` used by service/API
tests — swaps out the real Meta HTTP calls (which this environment has no
credentials to make) while exercising `InstagramOAuthService`'s actual
business logic against the real, migrated `instagram` schema.
"""


class FakeInstagramGraphClient:
    def __init__(
        self,
        *,
        pages: list[dict] | None = None,
        instagram_business_account_ids: dict[str, str | None] | None = None,
        account_details: dict[str, dict] | None = None,
    ) -> None:
        self.pages = pages if pages is not None else [
            {"id": "page-1", "name": "Creator Page", "access_token": "fake-page-token"}
        ]
        self.instagram_business_account_ids = instagram_business_account_ids or {
            "page-1": "fake-ig-user-id"
        }
        self.account_details = account_details or {
            "fake-ig-user-id": {"username": "fake_creator", "account_type": "BUSINESS"}
        }
        self.subscribed_pages: list[str] = []
        self.unsubscribed_pages: list[str] = []
        self.sent_dms: list[dict] = []
        self.next_message_id: str | None = "fake-meta-message-id"
        self.raise_on_send: Exception | None = None

    def build_authorization_url(self, *, state: str) -> str:
        return f"https://www.facebook.com/v21.0/dialog/oauth?state={state}"

    async def exchange_code_for_short_lived_token(self, *, code: str) -> str:
        return f"short-lived-for-{code}"

    async def exchange_for_long_lived_token(self, *, short_lived_token: str) -> tuple[str, int | None]:
        return f"long-lived-for-{short_lived_token}", 5184000

    async def get_facebook_pages(self, *, user_access_token: str) -> list[dict]:
        return self.pages

    async def get_instagram_business_account_id(self, *, page_id: str, page_access_token: str) -> str | None:
        return self.instagram_business_account_ids.get(page_id)

    async def get_instagram_account_details(self, *, instagram_user_id: str, page_access_token: str) -> dict:
        return self.account_details[instagram_user_id]

    async def subscribe_page_webhooks(self, *, page_id: str, page_access_token: str) -> bool:
        self.subscribed_pages.append(page_id)
        return True

    async def unsubscribe_page_webhooks(self, *, page_id: str, page_access_token: str) -> bool:
        self.unsubscribed_pages.append(page_id)
        return True

    async def send_dm(
        self, *, instagram_user_id: str, recipient_id: str, message: str, page_access_token: str
    ) -> str | None:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent_dms.append(
            {
                "instagram_user_id": instagram_user_id,
                "recipient_id": recipient_id,
                "message": message,
                "page_access_token": page_access_token,
            }
        )
        return self.next_message_id
