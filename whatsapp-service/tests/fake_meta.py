"""A small stand-in for Meta's Graph API behind the REAL `WhatsAppClient`: it remembers tokens, WABAs, phone numbers and
app subscriptions, and records every call. Shapes follow Meta's documentation; it was never compared with live answers."""

import re
from urllib.parse import parse_qs

import httpx

from app.core.config import Settings
from app.services.whatsapp_client import WhatsAppClient

APP_ID, APP_SECRET, OTHER_APP_ID = "1111111111", "sendlo-app-secret", "2222222222"
SCOPES = ("whatsapp_business_management", "whatsapp_business_messaging")


def managed_settings(**extra) -> Settings:
    return Settings(META_APP_ID=APP_ID, META_APP_SECRET=APP_SECRET, **extra)


def _error(status: int, code: int, **extra) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": "secret detail from Meta", "code": code, **extra}})


class FakeMeta:
    def __init__(self) -> None:
        self.tokens: dict[str, dict] = {}
        self.numbers: dict[str, list[str]] = {}
        self.subscribed: dict[str, set[str]] = {}
        self.calls: list[tuple[str, str]] = []
        # path fragment -> answer to give instead (a response, or an exception to raise)
        self.failures: dict[tuple[str, str], object] = {}
        self.send_answer: httpx.Response | None = None
        self.page_size = 100
        # Called before each answer, e.g. to change the database while a check is running.
        self.on_call = None

    def add_account(self, waba_id: str, number: str, token: str, *, app_id: str = APP_ID, scopes=SCOPES, **token_data):
        self.numbers.setdefault(waba_id, []).append(number)
        self.tokens[token] = {"app_id": app_id, "is_valid": True, "scopes": list(scopes), **token_data}

    def client(self, **settings) -> WhatsAppClient:
        configured = managed_settings(**settings)
        return WhatsAppClient(
            configured,
            http_client=httpx.AsyncClient(
                base_url=configured.whatsapp_graph_api_base_url, transport=httpx.MockTransport(self._handle)
            ),
        )

    def count(self, method: str, fragment: str) -> int:
        return sum(1 for m, path in self.calls if m == method and fragment in path)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        path = re.sub(r"^/v\d+\.\d+", "", request.url.path)
        self.calls.append((request.method, path))
        if self.on_call is not None:
            await self.on_call(request.method, path)
        for (method, fragment), answer in self.failures.items():
            if method == request.method and fragment in path:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        bearer = request.headers["Authorization"].removeprefix("Bearer ")
        query = {key: values[0] for key, values in parse_qs(request.url.query.decode()).items()}

        if path == "/debug_token":
            if bearer != f"{APP_ID}|{APP_SECRET}":
                return _error(400, 190)
            token = self.tokens.get(query["input_token"])
            if token is None:
                return httpx.Response(200, json={"data": {"is_valid": False, "error": {"code": 190}, "scopes": []}})
            if token["app_id"] != APP_ID:
                return _error(400, 100)
            return httpx.Response(200, json={"data": {"type": "SYSTEM_USER", **token}})

        token = self.tokens.get(bearer)
        if token is None or not token["is_valid"]:
            return _error(401, 190)
        if path.endswith("/subscribed_apps"):
            apps = self.subscribed.setdefault(path.split("/")[1], set())
            if request.method == "POST":
                apps.add(token["app_id"])
            elif request.method == "DELETE":
                apps.discard(token["app_id"])
            else:
                data = [{"whatsapp_business_api_data": {"id": app, "name": "app"}} for app in sorted(apps)]
                return httpx.Response(200, json={"data": data})
            return httpx.Response(200, json={"success": True})
        if path.endswith("/phone_numbers"):
            numbers = self.numbers.get(path.split("/")[1])
            if numbers is None:
                return _error(400, 100)
            start = int(query.get("after", 0))
            end = start + self.page_size
            body = {"data": [{"id": n} for n in numbers[start:end]], "paging": {"cursors": {"after": str(end)}}}
            if end < len(numbers):
                body["paging"]["next"] = "https://graph.test/next"
            return httpx.Response(200, json=body)
        if path.endswith("/messages"):
            return self.send_answer or httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.calls)}"}]})
        return httpx.Response(200, json={"verified_name": "Shop", "display_phone_number": "+1 555-010-0000"})
