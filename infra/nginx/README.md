# Sendlo — Nginx Reverse Proxy

Milestone 10.5. Puts a single public entry point in front of the four
FastAPI services (`auth-service`, `instagram-service`, `automation-service`,
`webhook-service`) that previously each published their own host port
directly. No business logic, authentication, JWT, capability checks, Redis,
RabbitMQ, Alembic, or API response body is touched by anything in this
directory — Nginx is a routing/TLS/compression layer only.

## Directory structure

```
infra/nginx/
├── nginx.conf          # process-wide settings: gzip, logging, timeouts,
│                        # buffers, server_tokens off, keepalive, the
│                        # WebSocket $connection_upgrade map
├── conf.d/
│   └── sendlo.conf      # upstreams, shared proxy headers, and every
│                        # server/location block (routing lives here)
├── ssl/
│   └── .gitkeep         # intentionally empty — no certificate is
│                        # committed to this repo; see "Enabling HTTPS"
└── README.md            # this file
```

## What's routed where

Every business API route is proxied at its **exact existing path** — the
frontend's URLs do not change, only the base URL/port does (see
`docs/frontend-integration/00-overview.md` §2.3, which documented "no
gateway exists yet" prior to this milestone and should be updated
alongside this change):

| Public path (via Nginx) | Proxies to |
|---|---|
| `/api/v1/auth/*` | `auth-service:8000` |
| `/api/v1/oauth/*`, `/api/v1/accounts*`, `/api/v1/instagram/*`, `/api/v1/media*` | `instagram-service:8000` |
| `/api/v1/automation*`, `/api/v1/message-templates*` | `automation-service:8000` |
| `/api/v1/webhook*` (except below) | `webhook-service:8000` |
| `/api/v1/webhook/razorpay`, `/api/v1/plans*`, `/api/v1/checkout*`, `/api/v1/subscription*`, `/api/v1/payments*`, `/api/v1/invoices*`, `/api/v1/billing*` | `payment-service:8000` |
| `/api/v1/analytics*` | `analytics-service:8000` |
| `/api/v1/admin*` | `admin-service:8000` |
| `/api/v1/usage*` | `usage-service:8000` |
| `/api/v1/notifications*`; `= /api/v1/notifications/realtime/stream` (WebSocket, 3600 s read timeout; refused while `NOTIFICATIONS_REALTIME_ENABLED` is off); `~ ^/api/v1/notifications/(?i)realtime` (the rest of that namespace, error log silenced so a ticket in a mistyped stream URL is never quoted) | `notification-service:8000` |
| `/api/v1/gmb*` | `gmb-service:8000` |
| `/api/v1/whatsapp*`; `= /api/v1/whatsapp/realtime/stream` (WebSocket, 3600 s read timeout); `~ ^/api/v1/whatsapp/(?i)realtime` (the rest of that namespace, error log silenced so a ticket in a mistyped stream URL is never quoted) | `whatsapp-service:8000` |
| `/api/v1/review*`; `/api/v1/r*` (90 s read timeout; also on the `sendlo.one` vhost) | `review-service:8000` |
| `/avatars/`, `/business-images/`, `/gmb-post-images/thumbnails/<sha1>.jpg` (GET/HEAD only) | `minio:9000` (public object reads) |
| `/{auth,instagram,automation,webhook,payment,analytics,admin-service,usage,notification-service,gmb,whatsapp,review}/health` | each service's own `/health` |
| `/{same prefixes}/docs`, `/{same prefixes}/openapi.json` | each service's own Swagger UI / OpenAPI document |
| `/nginx-health` | Nginx itself (does not touch any backend) |

> **Updated 2026-10-12** (SENDLO-BACKEND-DOC-AUDIT-1) from the active server blocks in
> `conf.d/sendlo.conf`. The table above previously listed only the original four services. Not routed on
> purpose: `/api/v1/internal/*` and `/api/v1/platform-analytics/*` (service-to-service only). The public
> `/openapi.json` documents nevertheless **describe** those internal routes. The commented-out HTTPS block
> at the bottom of `sendlo.conf` does **not** yet contain the payment `/billing`, analytics, admin, usage,
> notifications, gmb, whatsapp or review locations, so sync it before enabling. See
> [`docs/operations/runbook.md` §6.4](../../docs/operations/runbook.md#64-nginx).

`webhook-service` is proxied like every other service for consistency and
so its `/webhook/health`/`/webhook/docs` work the same way, but note it's
never called by frontend code — Meta calls `/api/v1/webhook/*` directly,
server-to-server.

### Swagger UI behind a path prefix

FastAPI's built-in `/docs` page embeds an **absolute**
(domain-root-relative) reference to `/openapi.json` in its returned HTML,
regardless of what prefix the browser used to reach the page. Fixing this
properly is normally done with uvicorn's `--root-path` flag or FastAPI's
`root_path=` constructor argument — both were deliberately avoided here
since this milestone's scope is explicitly "no service requires code
modification," and a `--root-path` flag baked into the Docker command would
also break the existing direct-port dev workflow (`docker-compose.dev.yml`)
where each service is still reachable unprefixed on its own port.

Instead, the `/auth/docs` (and equivalent per-service) locations in
`conf.d/sendlo.conf` use Nginx's `sub_filter` to rewrite that one embedded
string in the HTML response (e.g. `"/openapi.json"` → `"/auth/openapi.json"`),
with `Accept-Encoding ""` forwarded upstream so there's an uncompressed body
for `sub_filter` to match against. This is a routing-and-response-string
level fix, not an application change.

## Enabling HTTPS

No certificate is committed to this repo (`ssl/` ships with only
`.gitkeep`). `conf.d/sendlo.conf` already contains a fully-written but
**commented-out** HTTPS `server` block and HTTP→HTTPS redirect, ready to
activate:

**For real production (Let's Encrypt / certbot):**
1. Point your domain's DNS at the host running this Compose stack.
2. Obtain a certificate (e.g. via the official `certbot/certbot` Docker
   image against the webroot, or a DNS-01 challenge if behind Cloudflare)
   so that `fullchain.pem` and `privkey.pem` end up in `infra/nginx/ssl/`.
3. Uncomment the HTTPS `server {}` block and the `return 301 https://...`
   redirect in the HTTP `server {}` block, both in `conf.d/sendlo.conf`.
4. `docker compose restart nginx` (or re-run `docker compose up -d`).
5. Set up certificate renewal (certbot's own timer/cron) — out of scope
   for this milestone, since it depends on which ACME method/host
   environment you're deploying to.

**For a quick self-signed cert (staging/testing HTTPS locally):**
```bash
openssl req -x509 -nodes -days 365 -newkey rsa:2048 \
  -keyout infra/nginx/ssl/privkey.pem \
  -out infra/nginx/ssl/fullchain.pem \
  -subj "/CN=localhost"
```
Then uncomment the HTTPS block the same way. Browsers will show a
certificate-trust warning; that's expected for a self-signed cert.

## Dynamic upstream DNS resolution

Each `upstream` block in `conf.d/sendlo.conf` uses Nginx 1.27.3+'s
open-source `resolve` parameter (`server auth-service:8000 resolve;`,
plus a `zone <name> 64k;` line for the required shared memory) together
with `resolver 127.0.0.11 valid=10s;` in `nginx.conf` (`127.0.0.11` is
Docker's embedded DNS server on every container's network namespace).

Without this, Nginx resolves a `server` hostname **once**, when its
worker process starts, and caches that IP for the worker's entire
lifetime. If a backend container is later recreated independently of
Nginx — a crash-restart, a rolling redeploy, `docker compose up --no-deps
<service>` — Docker assigns it a new IP, and Nginx keeps sending traffic
to the old, now-dead address until Nginx itself is restarted. This is
not hypothetical: it was reproduced live during this milestone's
verification (Docker Desktop restarted and recreated `auth-service` with
a new IP; Nginx returned `502 Bad Gateway`/`connect() failed (111:
Connection refused)` until manually restarted). With `resolve` +
`resolver`, Nginx re-resolves each upstream hostname every 10 seconds and
picks up IP changes on its own — confirmed by forcing `auth-service` onto
a new IP and observing Nginx route correctly with no reload at all.
`keepalive` pooling (an explicit requirement) is unaffected; `resolve`
only changes when the IP is looked up, not how connections are pooled.

## Why there's no rate limiting here

The application already rate-limits via Redis (`sendlo_shared.redis.RedisClient.is_rate_limited`,
used per-endpoint across all four services, plus the OTP-specific
cooldown/daily-cap logic in auth-service). Duplicating that at the Nginx
layer was explicitly out of scope for this milestone — this proxy is
routing/TLS/compression only.

## Local development

`docker-compose.dev.yml` (loaded by plain `docker compose up` once the root `.env` sets `COMPOSE_FILE=docker-compose.yml:docker-compose.dev.yml`)
restores the direct host-port mappings every service had before this
milestone (`8015`–`8018`, plus Postgres/Redis/RabbitMQ), so nothing about
local development changes. Nginx runs *in addition to* those, reachable at
`localhost:80`. A real deployment should exclude the override file (e.g.
`docker compose -f docker-compose.yml up`, or set `COMPOSE_FILE=docker-compose.yml`)
so only Nginx's ports 80/443 are actually published.

## No secrets in logs

Query strings are never written to the access log, and locations that receive secrets in them silence the error log. Before
adding a `log_format`, an `access_log` or a location with a credential in its URL, read the comments in `nginx.conf` and
`conf.d/sendlo.conf`. `auth-service/tests/test_nginx_log_privacy.py` runs this configuration and reads what it logs.

## Real client IP

`conf.d/sendlo.conf` accepts `X-Forwarded-For` only from a proxy with a loopback or private address
(`set_real_ip_from`) and sends the services a single, overwritten value. Rate limits and one-time-code limits depend on
it. If a CDN with public addresses is added in front, add its ranges there. See
[`docs/operations/runbook.md` §6.3](../../docs/operations/runbook.md#63-client-ip-rate-limits-and-x-forwarded-for).
