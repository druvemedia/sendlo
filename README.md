# Sendlo Backend

API-first backend for Sendlo: automatically send an Instagram DM when
someone comments a trigger keyword on a creator's post.

See [`docs/architecture.md`](docs/architecture.md) for the full system design
and [`infra/nginx/README.md`](infra/nginx/README.md) for the reverse proxy
added in Milestone 10.5.

## Services

- `auth-service` — registration, login, JWT issuance (port 8015)
- `instagram-service` — Meta OAuth, Graph API, sending DMs (port 8016)
- `automation-service` — automation CRUD, keyword matching engine (port 8017)
- `webhook-service` — Meta webhook verification & ingestion (port 8018)
- `payment-service` — Razorpay-backed one-time payments & subscriptions (port 8019)
- `gmb-service` — Google Business Profile OAuth, location discovery, AI review-reply automation (port 8022)
- `shared-lib` — shared config/database/cache/queue/security/logging code

Since Milestone 10.5, a single Nginx reverse proxy also sits in front of
all five services — see "Development vs. production" below.

## Local development

1. Copy each service's `.env.example` to `.env`:

   ```bash
   for svc in auth-service instagram-service automation-service webhook-service payment-service; do
     cp "$svc/.env.example" "$svc/.env"
   done
   cp .env.example .env   # DOMAIN / NGINX_HTTP_PORT / NGINX_HTTPS_PORT
   ```

   `payment-service/.env` also needs real Razorpay Test Mode credentials
   (`RAZORPAY_KEY_ID`/`RAZORPAY_KEY_SECRET`/`RAZORPAY_WEBHOOK_SECRET`) to
   actually reach Razorpay — everything else works with the defaults.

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

4. Seed subscription plans (no plan-authoring API exists on purpose — see
   `payment-service/app/scripts/seed_plans.py`; idempotent, safe to re-run
   after editing pricing):

   ```bash
   docker compose exec payment-service python -m app.scripts.seed_plans
   ```

## Development vs. production

**Development** (default, plain `docker compose up`): `docker-compose.override.yml`
is auto-loaded alongside `docker-compose.yml` and restores the direct
per-service host ports shown above, plus direct access to Postgres (`5432`),
Redis (`6379`), and RabbitMQ (`5672`/`15672`) — nothing about the day-to-day
workflow changes. Nginx also runs, reachable at `http://localhost` (port 80),
proxying the same services — see [`infra/nginx/README.md`](infra/nginx/README.md)
for the full route table.

**Production**: exclude the override file so only Nginx's ports are ever
published to the host:

```bash
docker compose -f docker-compose.yml up --build -d
# or: COMPOSE_FILE=docker-compose.yml docker compose up --build -d
```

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
