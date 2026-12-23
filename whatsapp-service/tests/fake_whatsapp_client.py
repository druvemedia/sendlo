"""A fake `WhatsAppClient` standing in for the Cloud API in tests — no real
WhatsApp Business Account/System User token exists in this environment to
test against (same situation gmb-service's `fake_google_client.py` and
instagram-service's `fake_graph_client.py` document).
"""

import itertools

from sendlo_shared.exceptions import ExternalServiceException

from app.services.whatsapp_client import WhatsAppCredentialsInvalidError


class FakeWhatsAppClient:
    def __init__(
        self,
        *,
        display_phone_number: str = "+1 555-010-0000",
        verified_name: str = "Fake Business",
        should_reject_credentials: bool = False,
        should_fail_send: bool = False,
    ) -> None:
        self.meta_app_id: str | None = None  # subscription management off, as by default
        self.display_phone_number = display_phone_number
        self.verified_name = verified_name
        self.should_reject_credentials = should_reject_credentials
        self.should_fail_send = should_fail_send
        self.get_phone_number_details_calls: list[tuple[str, str]] = []
        self.send_text_message_calls: list[dict] = []
        self._wamid_counter = itertools.count(1)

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

    async def send_text_message(self, *, access_token: str, phone_number_id: str, to: str, body: str) -> dict:
        self.send_text_message_calls.append(
            {"access_token": access_token, "phone_number_id": phone_number_id, "to": to, "body": body}
        )
        if self.should_fail_send:
            raise ExternalServiceException(
                "WhatsApp Cloud API request failed (status=500): 0: Internal error"
            )
        wa_message_id = f"wamid.fake-{next(self._wamid_counter)}"
        return {"messaging_product": "whatsapp", "contacts": [{"input": to, "wa_id": to}], "messages": [{"id": wa_message_id}]}
