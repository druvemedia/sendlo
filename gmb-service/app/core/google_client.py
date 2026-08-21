"""gmb-service's `GoogleBusinessProfileClient` singleton.

One shared `httpx.AsyncClient` (connection pooling) reused across both the
API process and the review-sync-worker process, closed in each process's
own lifespan/shutdown. Moved here (Phase 2) from `app/api/deps.py`, where
it was defined directly in Phase 1 — same instance, same behavior, just
relocated so a worker doesn't need to import from the API layer to reach
it (mirrors instagram-service's `app/core/graph_client.py`).
"""

from app.core.config import get_settings
from app.services.google_client import GoogleBusinessProfileClient

settings = get_settings()

google_client = GoogleBusinessProfileClient(settings)
