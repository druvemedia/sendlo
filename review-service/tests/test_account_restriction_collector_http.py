"""Sendlo V1.1 §5.7 — the public review collector's HTTP contract under
account restriction (sync TestClient; kept apart from the async gate tests
so no pooled connection crosses event loops)."""

from sendlo_shared.account_restrictions import RestrictionState


def test_public_collector_http_contract_when_restricted_or_unknown(monkeypatch):
    """HTTP level: restricted owner → 410 CAMPAIGN_INACTIVE; restriction
    state UNKNOWN → 503 TEMPORARILY_UNAVAILABLE (never served)."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import campaign_resolver
    from tests.test_public_collector_api import _seed_active_campaign

    class _Stub:
        def __init__(self, state):
            self._state = state

        async def state(self, user_id):
            return self._state

    token = _seed_active_campaign()
    with TestClient(app) as client:
        assert client.get(f"/api/v1/r/{token}").status_code == 200  # gate disabled by default
        monkeypatch.setattr(campaign_resolver, "restriction_gate", _Stub(RestrictionState.RESTRICTED))
        gone = client.get(f"/api/v1/r/{token}")
        assert gone.status_code == 410 and gone.json()["errors"][0]["code"] == "CAMPAIGN_INACTIVE"
        monkeypatch.setattr(campaign_resolver, "restriction_gate", _Stub(RestrictionState.UNKNOWN))
        unavailable = client.get(f"/api/v1/r/{token}")
        assert unavailable.status_code == 503
        assert unavailable.json()["errors"][0]["code"] == "TEMPORARILY_UNAVAILABLE"
