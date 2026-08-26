"""All Razorpay REST API knowledge lives in this one class. No Razorpay SDK
calls, and no raw `httpx` calls to Razorpay's API, anywhere else in this
service. House style matches `instagram-service`'s `InstagramGraphClient`
and `auth-service`'s `GoogleOAuthClient`: an injectable `httpx.AsyncClient`
(what lets tests use `respx` without hitting Razorpay), a fixed
`base_url`/timeout, and every failure converted to `ExternalServiceException`
rather than retried here — the outbox worker's own backoff is the only
retry mechanism in this service, and it retries the *publish* step, not the
original Razorpay call.
"""

import httpx

from app.core.config import Settings
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger

logger = get_logger("payment-service.razorpay_provider")

_MAX_DIAGNOSTIC_LENGTH = 200


def _safe_razorpay_error_detail(response: httpx.Response) -> str:
    """Razorpay's documented error shape is `{"error": {"code": ...,
    "description": ...}}` — extracting just those two fields (and
    truncating) keeps the exception message diagnostic without embedding
    the full raw response body, which the shared exception handler would
    otherwise log verbatim via `AppException.message`.
    """
    try:
        body = response.json()
    except ValueError:
        return "non-JSON response"
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return "unexpected response shape"
    code = error.get("code", "unknown_error")
    description = error.get("description", "")
    detail = f"{code}: {description}" if description else str(code)
    return detail[:_MAX_DIAGNOSTIC_LENGTH]


class RazorpayProvider:
    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http_client or httpx.AsyncClient(
            base_url=settings.razorpay_base_url,
            auth=(settings.razorpay_key_id, settings.razorpay_key_secret),
            timeout=15.0,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _post(self, path: str, *, json_body: dict) -> dict:
        try:
            response = await self._http.post(path, json=json_body)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "razorpay.http_error", extra={"path": path, "status_code": exc.response.status_code}
            )
            raise ExternalServiceException(
                f"Razorpay request to {path} failed (status={exc.response.status_code}): "
                f"{_safe_razorpay_error_detail(exc.response)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("razorpay.transport_error", extra={"path": path, "error": str(exc)})
            raise ExternalServiceException(f"Razorpay request to {path} failed: {exc}") from exc
        return response.json()

    async def _get(self, path: str) -> dict:
        try:
            response = await self._http.get(path)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "razorpay.http_error", extra={"path": path, "status_code": exc.response.status_code}
            )
            raise ExternalServiceException(
                f"Razorpay request to {path} failed (status={exc.response.status_code}): "
                f"{_safe_razorpay_error_detail(exc.response)}"
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("razorpay.transport_error", extra={"path": path, "error": str(exc)})
            raise ExternalServiceException(f"Razorpay request to {path} failed: {exc}") from exc
        return response.json()

    # ------------------------------------------------------------------
    # Orders (one-time checkout)
    # ------------------------------------------------------------------
    async def create_order(self, *, amount: int, currency: str, receipt: str, notes: dict | None = None) -> dict:
        """POST /orders. `amount` in the smallest currency unit (paise).
        `payment_capture: 1` auto-captures on successful authorization — no
        manual capture step. Returns Razorpay's raw order object (`id` ==
        order_xxx, `amount`, `currency`, `status`).
        """
        return await self._post(
            "/orders",
            json_body={
                "amount": amount,
                "currency": currency,
                "receipt": receipt,
                "payment_capture": 1,
                "notes": notes or {},
            },
        )

    # ------------------------------------------------------------------
    # Plans (lazy, per our `plans` row)
    # ------------------------------------------------------------------
    async def create_plan(
        self,
        *,
        name: str,
        amount: int,
        currency: str,
        period: str,
        interval: int = 1,
        description: str | None = None,
    ) -> dict:
        """POST /plans. `period` is Razorpay's vocabulary ("monthly"/"yearly"
        for our two recurring `BillingInterval`s — see
        `_billing_interval_to_period` in `subscription_service.py`). Returns
        the raw plan object (`id` == plan_xxx).
        """
        return await self._post(
            "/plans",
            json_body={
                "period": period,
                "interval": interval,
                "item": {
                    "name": name,
                    "amount": amount,
                    "currency": currency,
                    "description": description or "",
                },
            },
        )

    # ------------------------------------------------------------------
    # Subscriptions
    # ------------------------------------------------------------------
    async def create_subscription(
        self,
        *,
        plan_id: str,
        total_count: int,
        customer_notify: bool = True,
        start_at: int | None = None,
        notes: dict | None = None,
    ) -> dict:
        """POST /subscriptions. `plan_id` is Razorpay's plan_xxx (not ours).
        `start_at` (unix timestamp, optional) defers the first charge — how
        `plan.trial_days` becomes a real trial. `total_count` is required by
        Razorpay's API (max billing cycles before auto-completion); we pass
        `settings.subscription_total_count` to emulate "renews until
        cancelled". Returns the raw subscription object (`id` == sub_xxx,
        `status`, `short_url` — the hosted checkout link the customer
        completes to authorize the mandate).
        """
        body: dict = {
            "plan_id": plan_id,
            "total_count": total_count,
            "customer_notify": 1 if customer_notify else 0,
            "quantity": 1,
            "notes": notes or {},
        }
        if start_at is not None:
            body["start_at"] = start_at
        return await self._post("/subscriptions", json_body=body)

    async def fetch_subscription(self, *, provider_subscription_id: str) -> dict:
        """GET /subscriptions/{id}. Used by `subscription_worker`'s
        reconciliation sweep to get Razorpay's authoritative current state
        when a webhook may have been missed."""
        return await self._get(f"/subscriptions/{provider_subscription_id}")

    async def cancel_subscription(self, *, provider_subscription_id: str, cancel_at_cycle_end: bool = False) -> dict:
        """POST /subscriptions/{id}/cancel."""
        return await self._post(
            f"/subscriptions/{provider_subscription_id}/cancel",
            json_body={"cancel_at_cycle_end": 1 if cancel_at_cycle_end else 0},
        )

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------
    async def fetch_payment(self, *, provider_payment_id: str) -> dict:
        """GET /payments/{id}."""
        return await self._get(f"/payments/{provider_payment_id}")

    async def create_refund(self, *, provider_payment_id: str, amount: int | None = None) -> dict:
        """POST /payments/{id}/refund. Admin Cancel + Refund: initiates a
        refund at Razorpay - the refund's actual completion/amount is
        confirmed asynchronously by the existing `refund.processed` webhook
        -> `PaymentService.record_refunded`, not by this call's response.
        Omitting `amount` is a full refund of the original payment, per
        Razorpay's own API contract - never guessed/computed here."""
        body: dict = {}
        if amount is not None:
            body["amount"] = amount
        return await self._post(f"/payments/{provider_payment_id}/refund", json_body=body)

    # ------------------------------------------------------------------
    # Operational
    # ------------------------------------------------------------------
    async def ping(self) -> bool:
        """`GET /billing/health`'s Razorpay-reachability check — a minimal
        authenticated read (`GET /payments?count=1`, the cheapest documented
        list endpoint), never raising: any failure (network, auth, Razorpay
        outage) just means "not reachable," which is exactly what a health
        probe should report, not propagate as an error to its own caller.
        Deliberately bypasses `_get`'s `ExternalServiceException` wrapping —
        this is the one call site that needs a bool, not an exception.
        """
        try:
            response = await self._http.get("/payments", params={"count": 1})
            response.raise_for_status()
            return True
        except httpx.HTTPError:
            return False
