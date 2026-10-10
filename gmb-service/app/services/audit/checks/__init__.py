"""Importing this package registers every audit rule (see `registry.check`)."""

from app.services.audit.checks import (  # noqa: F401
    categories_services,
    photos_posts,
    profile,
    relevance_performance_risk,
    reputation,
    verification_actions,
)
