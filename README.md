# Sendlo Backend

API-first backend for Sendlo. It started as Instagram comment-to-DM
automation and now also covers billing, analytics, notifications, Google
Business Profile (reviews, replies, posts, audits), a WhatsApp inbox and the
Review Collector.

**Start at [`docs/README.md`](docs/README.md)**, the documentation map: architecture, API and endpoint
index, mobile and web integration, configuration, operations, and known gaps. `docs/architecture.md`
is historical; the current inventory is
[`docs/architecture/00-current-state.md`](docs/architecture/00-current-state.md). Read
[`AGENTS.md`](AGENTS.md) before changing anything architectural.

## Services

Dev host ports come from `docker-compose.dev.yml`. Every service is also reachable through Nginx.

- `auth-service` — registration, login, JWT issuance, OTP, Google sign-in, sessions, avatar (port 8015)
- `instagram-service` — Meta OAuth, Graph API, sending DMs, workflow execution (port 8016)
- `automation-service` — automation CRUD, keyword matching, workflow definitions, message templates (port 8017)
- `webhook-service` — Meta (Instagram + WhatsApp) webhook verification & ingestion (port 8018)
- `payment-service` — Razorpay checkout, subscriptions, invoices, plan/feature catalog (port 8019)
- `analytics-service` — event ingestion and creator/platform metrics (port 8020)
- `admin-service` — Super Admin auth/RBAC and audited proxy to other services' internal APIs (port 8021)
- `gmb-service` — Google Business Profile: reviews, AI replies, Local Posts, schedules/series, deep audits (port 8022)
- `whatsapp-service` — WhatsApp inbox, queued manual replies, realtime WebSocket (port 8025)
- `review-service` — Review Collector: businesses, campaigns, public customer flow, owner analytics (port 8026)
- `usage-service` — plan-usage ledger and reporting (Nginx only, no direct dev port)
- `notification-service` — templates, rules, email / in-app / push delivery (Nginx only, no direct dev port)
- `shared-lib` — shared config/database/cache/queue/security/logging code
- `ai-lib` — provider-neutral AI adapters and fallback router (used by gmb-service and review-service)

A single Nginx reverse proxy sits in front of all twelve services — see "Development vs. production" below.
Process, queue and migration details are in [`docs/operations/runbook.md`](docs/operations/runbook.md).

## Local development

1. Copy each service's `.env.example` to `.env`:

   ```bash
   for svc in auth-service instagram-service automation-service webhook-service payment-service \
              analytics-service admin-service usage-service notification-service gmb-service \
              whatsapp-service review-service; do
     cp "$svc/.env.example" "$svc/.env"
   done
   cp .env.example .env   # DOMAIN / NGINX_HTTP_PORT / NGINX_HTTPS_PORT
   ```

   `payment-service/.env` also needs real Razorpay Test Mode credentials
   (`RAZORPAY_KEY_ID`/`RAZORPAY_KEY_SECRET`/`RAZORPAY_WEBHOOK_SECRET`) to
   actually reach Razorpay. Set `MINIO_ROOT_PASSWORD` in the root `.env`
   (Compose refuses to start without it). Some `.env.example` files are
   incomplete (notably gmb-service's, which has no `MINIO_*` entries); the
   full list of variables and defaults is in
   [`docs/operations/configuration-reference.md`](docs/operations/configuration-reference.md).

2. Start everything:

   ```bash
   docker compose up --build
   ```

3. Check each service is healthy and browse its docs:

   - http://localhost:8015/health · http://localhost:8015/docs
   - http://localhost:8016/health · http://localhost:8016/docs
   - http://localhost:8017/health · http://localhost:8017/docs
   - http://localhost:8018/health · http://localhost:8018/docs
   - http://localhost:8019/health · http://localhost:8019/docs

RabbitMQ management UI: http://localhost:15672 (user/pass: `sendlo` / `sendlo`).

4. Apply database migrations. **No service runs them on startup**:

   ```bash
   for svc in auth-service instagram-service automation-service webhook-service payment-service \
              analytics-service admin-service usage-service notification-service gmb-service \
              whatsapp-service review-service; do
     docker compose exec "$svc" alembic upgrade head
   done
   ```

5. Seed subscription plans (no plan-authoring API exists on purpose — see
   `payment-service/app/scripts/seed_plans.py`; idempotent, safe to re-run
   after editing pricing):

   ```bash
   docker compose exec payment-service python -m app.scripts.seed_plans
   ```

## Development vs. production

**Development** (plain `docker compose up` with `COMPOSE_FILE=docker-compose.yml:docker-compose.dev.yml`
in the root `.env`, see `.env.example`): `docker-compose.dev.yml` is loaded alongside `docker-compose.yml` and restores the direct
per-service host ports shown above, plus direct access to Postgres (`5432`),
Redis (`6379`), and RabbitMQ (`5672`/`15672`) — nothing about the day-to-day
workflow changes. Nginx also runs, reachable at `http://localhost` (port 80),
proxying the same services — see [`infra/nginx/README.md`](infra/nginx/README.md)
for the full route table.

**Production and staging**: always name both the base file and the production
overlay, so only Nginx's ports are published and Redis/Postgres/RabbitMQ use the
credentials from the root `.env` (Redis requires a password):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up --build -d
```

Never set `COMPOSE_FILE` to include `docker-compose.dev.yml` on a server.

In this mode, `auth-service`/`instagram-service`/`automation-service`/
`webhook-service`/`payment-service` and Postgres/Redis/RabbitMQ are reachable only from
inside the `sendlo-network` Docker network — Nginx (ports 80/443) is the
only publicly exposed entry point. See
[`infra/nginx/README.md`](infra/nginx/README.md) for enabling HTTPS
(self-signed for staging, Let's Encrypt/certbot for real production).

## Running a single service outside Docker

```bash
cd auth-service
python -m venv .venv && source .venv/bin/activate   # or .venv\Scripts\activate on Windows
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8015
```

## Testing

Each service has its own `tests/` directory; `shared-lib` has its own too.

```bash
cd auth-service
pytest
```
