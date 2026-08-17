"""Gate 1 (scaffold): the FastAPI app boots and `/health` reports real
database connectivity — proves `create_app()`/`app/main.py` wiring works
before any route exists."""

from fastapi.testclient import TestClient

from app.main import app


def test_health_reports_database_connectivity():
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["status"] == "healthy"
    assert body["data"]["service"] == "notification-service"
    assert body["data"]["dependencies"]["database"] == "healthy"
