"""Singletons for auth-service's three external dependencies (email, SMS,
Google OAuth) — grouped in one file since each is a thin, single-purpose
client with no shared state, same reasoning instagram-service uses to keep
one `graph_client.py` rather than fragmenting per Graph API concern.

Each is closed on shutdown in `main.py`'s lifespan.
"""

from app.core.config import get_settings
from app.services.email_sender import EmailSender
from app.services.google_oauth_client import GoogleOAuthClient
from app.services.sms_sender import SmsSender

settings = get_settings()

email_sender = EmailSender(settings)
sms_sender = SmsSender(settings)
google_oauth_client = GoogleOAuthClient(settings)
