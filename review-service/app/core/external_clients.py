"""Singletons for review-service's external dependencies — currently just
business branding image storage. Same reasoning auth-service's own
`external_clients.py` uses to keep this in one file: a thin,
single-purpose client with no shared state.
"""

from app.core.config import get_settings
from app.services.business_image_service import BusinessImageService
from sendlo_shared.storage import MinioObjectStorage

settings = get_settings()

business_image_storage = MinioObjectStorage(
    endpoint=settings.minio_endpoint,
    access_key=settings.minio_access_key,
    secret_key=settings.minio_secret_key,
    secure=settings.minio_secure,
    bucket=settings.minio_business_images_bucket,
    public_base_url=settings.business_image_public_base_url,
)
business_image_service = BusinessImageService(settings, storage=business_image_storage)
