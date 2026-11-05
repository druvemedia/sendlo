"""Singletons for auth-service's external dependencies (email, SMS, Google
OAuth, avatar storage) — grouped in one file since each is a thin,
single-purpose client with no shared state, same reasoning
instagram-service uses to keep one `graph_client.py` rather than
fragmenting per Graph API concern.

Each is closed on shutdown in `main.py`'s lifespan.
"""

from app.core.config import get_settings
from app.services.apple_identity_client import AppleIdentityClient
from app.services.avatar_service import AvatarService
from app.services.avatar_storage import MinioAvatarStorage
from app.services.email_sender import EmailSender
from app.services.google_oauth_client import GoogleOAuthClient
from app.services.sms_sender import SmsSender
from sendlo_shared.storage import MinioObjectStorage

settings = get_settings()

email_sender = EmailSender(settings)
sms_sender = SmsSender(settings)
google_oauth_client = GoogleOAuthClient(settings)
# Constructed unconditionally (it does no I/O until used); every Apple code
# path checks `apple_identity_client.is_enabled` (APPLE_SIGN_IN_ENABLED).
apple_identity_client = AppleIdentityClient(settings)
avatar_storage = MinioAvatarStorage(settings)
avatar_service = AvatarService(settings, storage=avatar_storage)

# Sendlo V1.1.3 account deletion: a strict-deletion handle on the SAME
# avatars bucket (shared `MinioObjectStorage.delete_prefix_strict` raises on
# failure, unlike `MinioAvatarStorage.delete`, which is deliberately
# best-effort for the profile-photo replace path). Constructing it touches
# no bucket policy; it is only ever used to list/delete `{user_id}/` keys.
avatar_purge_storage = MinioObjectStorage(
    endpoint=settings.minio_endpoint,
    access_key=settings.minio_access_key,
    secret_key=settings.minio_secret_key,
    secure=settings.minio_secure,
    bucket=settings.minio_avatars_bucket,
    public_base_url=settings.avatar_public_base_url,
    public_read=True,
)
