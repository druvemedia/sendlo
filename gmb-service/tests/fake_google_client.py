"""A fake `GoogleBusinessProfileClient` standing in for Google in tests —
no real Google Cloud OAuth client exists in this environment to test
against (same situation instagram-service's `fake_graph_client.py`
documents for Meta). Mimics the shape of Google's real responses closely
enough to exercise `GmbOAuthService`/`LocationService` end to end.
"""

import uuid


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
        self.refresh_calls = 0

    async def close(self) -> None:
        pass

    def build_authorization_url(self, *, state: str) -> str:
        return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"

    async def exchange_code_for_tokens(self, *, code: str) -> dict:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_in": 3600,
            "scope": "openid email https://www.googleapis.com/auth/business.manage",
            "token_type": "Bearer",
        }

    async def refresh_access_token(self, *, refresh_token: str) -> dict:
        self.refresh_calls += 1
        return {"access_token": f"refreshed-{self.refresh_calls}", "expires_in": 3600}

    async def revoke_token(self, *, token: str) -> None:
        self.revoked_tokens.append(token)

    async def get_userinfo(self, *, access_token: str) -> dict:
        return {"sub": self.google_user_id, "email": self.email, "email_verified": True}

    async def list_business_accounts(self, *, access_token: str) -> list[dict]:
        return self.business_accounts

    async def list_locations(self, *, access_token: str, account_resource: str) -> list[dict]:
        return self.locations_by_account.get(account_resource, [])
