"""GMB-AUDIT-1 boundaries: the audit is READ-ONLY toward Google, and its new
client methods are reachable only from the audit collector."""

from __future__ import annotations

import ast
from pathlib import Path

from app.services.audit.collector import _AUDIT_GOOGLE_METHODS
from app.services.google_client import GoogleBusinessProfileClient

ROOT = Path(__file__).resolve().parents[1] / "app"
WRITE_METHODS = {
    "create_local_post", "patch_local_post", "delete_local_post", "update_review_reply",
    # GMB-PHOTOS-1: location media writes.
    "start_media_upload", "upload_media_bytes", "create_location_media", "delete_location_media",
}
AUDIT_FILES = [
    *sorted((ROOT / "services" / "audit").rglob("*.py")),
    ROOT / "services" / "gmb_audit_service.py",
    ROOT / "workers" / "gmb_audit_worker.py",
    ROOT / "api" / "v1" / "audits.py",
    ROOT / "repositories" / "gmb_audit_repository.py",
]
AUDIT_ONLY_CLIENT_METHODS = {
    "get_location_for_audit", "get_google_updated", "get_location_attributes", "list_available_attributes",
    "list_local_posts_for_audit", "list_media_page", "get_customer_media_count", "fetch_daily_metrics",
    "list_search_keywords_monthly",
}


def _called(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


def test_audit_code_never_calls_a_google_write():
    for path in AUDIT_FILES:
        assert not (_called(path) & WRITE_METHODS), path


def test_collector_allow_list_is_read_only_and_exists_on_the_real_client():
    assert not set(_AUDIT_GOOGLE_METHODS) & WRITE_METHODS
    for name in _AUDIT_GOOGLE_METHODS:
        assert callable(getattr(GoogleBusinessProfileClient, name)), name


def test_audit_only_client_methods_are_called_only_by_the_collector():
    collector = ROOT / "services" / "audit" / "collector.py"
    # Task 16: the analytics sync reads the same Performance API, and nothing else of the audit's.
    allowed = {ROOT / "services" / "performance_sync_service.py": {"fetch_daily_metrics", "list_search_keywords_monthly"}}
    for path in ROOT.rglob("*.py"):
        if path in (collector, ROOT / "services" / "google_client.py"):
            continue
        assert not (_called(path) & AUDIT_ONLY_CLIENT_METHODS) - allowed.get(path, set()), path


def test_audit_profile_mask_does_not_change_the_sync_profile_mask():
    """The enable-time/refresh profile sync keeps its own, narrower readMask."""
    assert GoogleBusinessProfileClient._PROFILE_READ_MASK == (
        "name,title,storefrontAddress,phoneNumbers,websiteUri,categories,regularHours,openInfo,metadata,serviceItems"
    )
    assert "profile" in GoogleBusinessProfileClient._AUDIT_READ_MASK.split(",")
