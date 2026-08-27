"""whatsapp-service's `WhatsAppClient` singleton.

One shared `httpx.AsyncClient` (connection pooling) reused across requests,
closed in the API process's own lifespan/shutdown — same pattern as
gmb-service's `app/core/google_client.py` and instagram-service's
`app/core/graph_client.py`.
"""

from app.core.config import get_settings
from app.services.whatsapp_client import WhatsAppClient

settings = get_settings()

whatsapp_client = WhatsAppClient(settings)
