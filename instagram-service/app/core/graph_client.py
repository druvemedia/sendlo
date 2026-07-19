"""instagram-service's `InstagramGraphClient` singleton.

One shared `httpx.AsyncClient` (connection pooling) reused across requests,
closed on shutdown in `main.py`'s lifespan.
"""

from app.core.config import get_settings
from app.services.graph_client import InstagramGraphClient

settings = get_settings()

graph_client = InstagramGraphClient(settings)
