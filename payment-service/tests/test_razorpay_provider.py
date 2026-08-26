"""Tests for `RazorpayProvider` against a mocked HTTP transport (`respx`),
not real Razorpay servers. Verifies request shapes and error-wrapping —
exact house style of instagram-service's `test_graph_client.py`.
"""

import httpx
import pytest
import respx

from app.core.config import Settings
from app.services.razorpay_provider import RazorpayProvider
from sendlo_shared.exceptions import ExternalServiceException

BASE_URL = "https://api.razorpay.com/v1"


def _make_provider() -> RazorpayProvider:
    settings = Settings(
        RAZORPAY_KEY_ID="test-key-id",
        RAZORPAY_KEY_SECRET="test-key-secret",
        RAZORPAY_BASE_URL=BASE_URL,
    )
    return RazorpayProvider(settings)


@pytest.mark.asyncio
@respx.mock
async def test_create_order_posts_expected_body():
    route = respx.post(f"{BASE_URL}/orders").mock(
        return_value=httpx.Response(200, json={"id": "order_abc", "amount": 100, "currency": "INR", "status": "created"})
    )
    provider = _make_provider()

    order = await provider.create_order(amount=100, currency="INR", receipt="receipt-1")

    assert order["id"] == "order_abc"
    sent_body = respx.calls[0].request.content
    assert b'"payment_capture":1' in sent_body or b'"payment_capture": 1' in sent_body
    await provider.close()
    assert route.called


@pytest.mark.asyncio
@respx.mock
async def test_create_plan_builds_item_object():
    respx.post(f"{BASE_URL}/plans").mock(return_value=httpx.Response(200, json={"id": "plan_abc"}))
    provider = _make_provider()

    plan = await provider.create_plan(name="Pro", amount=199900, currency="INR", period="monthly")

    assert plan["id"] == "plan_abc"
    await provider.close()


@pytest.mark.asyncio
@respx.mock
async def test_create_subscription_includes_start_at_when_given():
    respx.post(f"{BASE_URL}/subscriptions").mock(
        return_value=httpx.Response(200, json={"id": "sub_abc", "status": "created", "short_url": "https://rzp.io/i/abc"})
    )
    provider = _make_provider()

    sub = await provider.create_subscription(plan_id="plan_abc", total_count=1200, start_at=1234567890)

    assert sub["short_url"] == "https://rzp.io/i/abc"
    sent_body = respx.calls[0].request.content
    assert b"start_at" in sent_body
    await provider.close()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_subscription():
    respx.get(f"{BASE_URL}/subscriptions/sub_abc").mock(
        return_value=httpx.Response(200, json={"id": "sub_abc", "status": "active"})
    )
    provider = _make_provider()

    sub = await provider.fetch_subscription(provider_subscription_id="sub_abc")

    assert sub["status"] == "active"
    await provider.close()


@pytest.mark.asyncio
@respx.mock
async def test_cancel_subscription():
    respx.post(f"{BASE_URL}/subscriptions/sub_abc/cancel").mock(
        return_value=httpx.Response(200, json={"id": "sub_abc", "status": "cancelled"})
    )
    provider = _make_provider()

    result = await provider.cancel_subscription(provider_subscription_id="sub_abc", cancel_at_cycle_end=False)

    assert result["status"] == "cancelled"
    await provider.close()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_payment():
    respx.get(f"{BASE_URL}/payments/pay_abc").mock(
        return_value=httpx.Response(200, json={"id": "pay_abc", "status": "captured"})
    )
    provider = _make_provider()

    payment = await provider.fetch_payment(provider_payment_id="pay_abc")

    assert payment["status"] == "captured"
    await provider.close()


@pytest.mark.asyncio
@respx.mock
async def test_http_error_wrapped_as_external_service_exception():
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(401, json={"error": {"description": "bad auth"}}))
    provider = _make_provider()

    with pytest.raises(ExternalServiceException):
        await provider.create_order(amount=100, currency="INR", receipt="receipt-1")
    await provider.close()


@pytest.mark.asyncio
@respx.mock
async def test_http_error_message_is_sanitized_not_the_raw_body():
    """Phase 0C Stage 3, item 3: the exception message must carry
    Razorpay's documented error.code/description fields and the HTTP
    status, never the full raw response body."""
    huge_raw_body = {
        "error": {
            "code": "BAD_REQUEST_ERROR",
            "description": "The api key/secret provided is invalid",
            # Stands in for "whatever else a real error response might
            # contain" — must not leak through.
            "extra_noise": "x" * 5000,
        }
    }
    respx.post(f"{BASE_URL}/orders").mock(return_value=httpx.Response(401, json=huge_raw_body))
    provider = _make_provider()

    with pytest.raises(ExternalServiceException) as excinfo:
        await provider.create_order(amount=100, currency="INR", receipt="receipt-1")
    await provider.close()

    message = str(excinfo.value)
    assert "BAD_REQUEST_ERROR" in message
    assert "The api key/secret provided is invalid" in message
    assert "401" in message
    assert "x" * 5000 not in message
    assert len(message) < 500


@pytest.mark.asyncio
@respx.mock
async def test_transport_error_wrapped_as_external_service_exception():
    respx.post(f"{BASE_URL}/orders").mock(side_effect=httpx.ConnectTimeout("timed out"))
    provider = _make_provider()

    with pytest.raises(ExternalServiceException):
        await provider.create_order(amount=100, currency="INR", receipt="receipt-1")
    await provider.close()
