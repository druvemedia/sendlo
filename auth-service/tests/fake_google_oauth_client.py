"""A hand-written stand-in for `GoogleOAuthClient` — no real Google
credentials in this environment. Lets `AuthService` tests drive
`login_with_google` against a controllable fake profile without going
through a real code exchange (that's covered separately, at the client
level, by `test_google_oauth_client.py`).
"""

from app.services.google_oauth_client import GoogleProfile


class FakeGoogleOAuthClient:
    def __init__(self, *, profile: GoogleProfile | None = None) -> None:
        self.profile = profile or GoogleProfile(
            sub="google-user-1", email="creator@example.com", email_verified=True, name="Ada Creator"
        )
        self.exchange_calls: list[dict] = []

    async def exchange_code(
        self, *, code: str, redirect_uri: str | None = None, code_verifier: str | None = None
    ) -> GoogleProfile:
        self.exchange_calls.append(
            {"code": code, "redirect_uri": redirect_uri, "code_verifier": code_verifier}
        )
        return self.profile
