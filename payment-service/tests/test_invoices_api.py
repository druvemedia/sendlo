"""API-layer tests for `/api/v1/invoices`."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.invoice import Invoice
from app.repositories.invoice_repository import InvoiceRepository
from sendlo_shared.security import create_access_token


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    settings = get_settings()
    token = create_access_token(
        subject=str(user_id), secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
        session_id=str(uuid.uuid4()), issuer=settings.jwt_issuer, audience=settings.jwt_audience,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


async def _make_committed_invoice(*, user_id: uuid.UUID) -> Invoice:
    async with database.session_scope() as session:
        invoice = await InvoiceRepository(session).create(
            Invoice(user_id=user_id, provider_invoice_id=f"inv_{uuid.uuid4().hex[:8]}", amount=100, currency="INR")
        )
    await database.dispose()
    return invoice


def test_list_invoices_requires_authentication(client):
    response = client.get("/api/v1/invoices")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_invoices_only_returns_own_invoices(client):
    user_id = uuid.uuid4()
    invoice = await _make_committed_invoice(user_id=user_id)
    await _make_committed_invoice(user_id=uuid.uuid4())

    response = client.get("/api/v1/invoices", headers=_auth_header(user_id))

    assert response.status_code == 200
    ids = {i["id"] for i in response.json()["data"]}
    assert ids == {str(invoice.id)}
