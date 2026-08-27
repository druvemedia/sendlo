"""A fake `WhatsAppClient` standing in for the Cloud API in tests — no real
WhatsApp Business Account/System User token exists in this environment to
test against (same situation gmb-service's `fake_google_client.py` and
instagram-service's `fake_graph_client.py` document).
"""

from app.services.whatsapp_client import WhatsAppCredentialsInvalidError


class FakeWhatsAppClient:
    def __init__(
        self,
        *,
        display_phone_number: str = "+1 555-010-0000",
        verified_name: str = "Fake Business",
        should_reject_credentials: bool = False,
    ) -> None:
        self.display_phone_number = display_phone_number
        self.verified_name = verified_name
        self.should_reject_credentials = should_reject_credentials
        self.get_phone_number_details_calls: list[tuple[str, str]] = []

    async def close(self) -> None:
        pass

    async def get_phone_number_details(self, *, access_token: str, phone_number_id: str) -> dict:
        self.get_phone_number_details_calls.append((access_token, phone_number_id))
        if self.should_reject_credentials:
            raise WhatsAppCredentialsInvalidError(
                "WhatsApp credentials rejected (status=401): 190: Invalid OAuth access token"
            )
        return {
            "verified_name": self.verified_name,
            "display_phone_number": self.display_phone_number,
            "quality_rating": "GREEN",
        }
