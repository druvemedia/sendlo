"""Distributed tracing hook point (OpenTelemetry), intentionally a no-op for now.

`configure_tracing` is called from `app_factory.create_app` whenever a
service sets `ENABLE_TRACING=true`, so the call site already exists
everywhere. The actual OpenTelemetry SDK wiring (exporter, span processor,
FastAPI/SQLAlchemy/httpx instrumentation) is deferred to Milestone 9
(production hardening) — adding real tracing now, before there's a
collector to send spans to, would be dead weight.
"""

from sendlo_shared.logging import get_logger

logger = get_logger("sendlo.tracing")


def configure_tracing(service_name: str) -> None:
    """Placeholder. Will configure OpenTelemetry in Milestone 9."""
    logger.info("tracing.not_yet_implemented", extra={"service": service_name})
