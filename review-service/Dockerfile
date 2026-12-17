# Build context is the repo root (see docker-compose.yml) so that this
# service, `shared-lib`, and `ai-lib` are all visible to the build.
FROM python:3.13-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY shared-lib /shared-lib
# AI-COMMON-2: provider-neutral AI infrastructure (extracted in AI-COMMON-1).
COPY ai-lib /ai-lib
COPY review-service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY review-service/ .

RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

# Trust X-Forwarded-For/X-Forwarded-Proto from Nginx (the only thing that
# can reach this container in production) — same as every other service.
# The public collector routes rate-limit by client IP, so the real client
# IP must survive the proxy hop.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips=127.0.0.0/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fd00::/8"]
