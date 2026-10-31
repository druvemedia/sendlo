"""GMB-PHOTOS-1 boundaries (static, same AST approach as `test_gmb_audit_boundary.py`):
the Google location-media methods are reachable only from the photo service; the photo
code never calls a post/review write, the audit-only media list, or anything of the
generated-post-image pipeline; and photo storage stays private and separate."""

from __future__ import annotations

import ast
from pathlib import Path

from app.services.google_client import GoogleBusinessProfileClient

ROOT = Path(__file__).resolve().parents[1] / "app"
PHOTO_SERVICE = ROOT / "services" / "location_photo_service.py"
PHOTO_FILES = [
    PHOTO_SERVICE,
    ROOT / "api" / "v1" / "location_photos.py",
    ROOT / "workers" / "location_photo_worker.py",
    ROOT / "repositories" / "gmb_location_photo_repository.py",
    ROOT / "services" / "image" / "photo_storage.py",
    ROOT / "services" / "image" / "photo_normalizer.py",
]
PHOTO_GOOGLE_METHODS = {
    "start_media_upload", "upload_media_bytes", "create_location_media", "delete_location_media",
    "list_location_media_page", "get_location_media",
}
OTHER_GOOGLE_WRITES = {"create_local_post", "patch_local_post", "delete_local_post", "update_review_reply"}


def _called(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}


def test_photo_google_methods_exist_on_the_real_client():
    for name in PHOTO_GOOGLE_METHODS:
        assert callable(getattr(GoogleBusinessProfileClient, name)), name


def test_photo_google_methods_are_called_only_by_the_photo_service():
    for path in ROOT.rglob("*.py"):
        if path in (PHOTO_SERVICE, ROOT / "services" / "google_client.py"):
            continue
        assert not (_called(path) & PHOTO_GOOGLE_METHODS), path


def test_photo_code_never_calls_post_or_review_writes_or_the_audit_media_list():
    for path in PHOTO_FILES:
        called = _called(path)
        assert not (called & OTHER_GOOGLE_WRITES), path
        assert "list_media_page" not in called, path  # audit-only (test_gmb_audit_boundary.py)


def test_photo_code_is_separate_from_the_generated_post_image_pipeline():
    for path in PHOTO_FILES:
        imported = _imports(path)
        assert "app.services.gmb_post_image_service" not in imported, path
        assert "app.services.image.image_storage" not in imported, path  # thumbnail/logo buckets
        assert "app.services.image.thumbnail_composer" not in imported, path
        assert "app.services.image.media_eligibility" not in imported, path


def test_photo_storage_is_private():
    source = (ROOT / "services" / "image" / "photo_storage.py").read_text(encoding="utf-8")
    assert "public_read=False" in source and "public_base_url" not in source.split('"""', 2)[2]
