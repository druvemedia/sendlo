"""Metrics hook point (Prometheus), intentionally a no-op for now.

`configure_metrics` is called from `app_factory.create_app` whenever a
service sets `ENABLE_METRICS=true`, so the call site already exists
everywhere. The actual Prometheus client wiring (`/metrics` endpoint,
request counters/histograms) is deferred to Milestone 9 (production
hardening).
"""

from sendlo_shared.logging import get_logger

logger = get_logger("sendlo.metrics")


def configure_metrics(service_name: str) -> None:
    """Placeholder. Will expose a Prometheus `/metrics` endpoint in Milestone 9."""
    logger.info("metrics.not_yet_implemented", extra={"service": service_name})
