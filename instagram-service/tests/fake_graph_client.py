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
        }
        self.subscribed_accounts: list[str] = []
        self.unsubscribed_accounts: list[str] = []
        self.sent_dms: list[dict] = []
        self.next_message_id: str | None = "fake-meta-message-id"
        self.raise_on_send: Exception | None = None

        # Token refresh (token_refresh_worker) controls.
        self.refresh_calls: list[str] = []
        self.next_refresh_token: str = "refreshed-long-lived-token"
        self.next_refresh_expires_in: int | None = 5184000
        self.raise_on_refresh: Exception | None = None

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
        return self.account_details

    async def subscribe_account_webhooks(self, *, access_token: str) -> bool:
        self.subscribed_accounts.append(access_token)
        return True

    async def unsubscribe_account_webhooks(self, *, access_token: str) -> bool:
        self.unsubscribed_accounts.append(access_token)
        return True

    async def send_dm(
        self, *, instagram_user_id: str, comment_id: str, message: str, access_token: str
    ) -> str | None:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent_dms.append(
            {
                "instagram_user_id": instagram_user_id,
                "comment_id": comment_id,
                "message": message,
                "access_token": access_token,
            }
        )
        return self.next_message_id
