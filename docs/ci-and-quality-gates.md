# CI & Quality Gates

Phase 0B — CI Foundation. This documents what `.github/workflows/ci.yml`
does, why it's shaped the way it is, how to reproduce it locally, and what
it deliberately doesn't do. It is not a platform-architecture document —
see `docs/architecture/` for that — so it isn't numbered into that set.

## What tooling already existed (audited before writing any CI)

- **Python 3.13** everywhere — every one of the 10 services' `Dockerfile`s
  is `FROM python:3.13-slim`, and `shared-lib/pyproject.toml` requires
  `>=3.13`. No version drift between services.
- **Dependencies**: each service has its own `requirements.txt`, including
  an editable install of the shared library (`-e ../shared-lib`).
  `shared-lib` itself is a `pyproject.toml`-based package with no
  dependency on any of the 10 services.
- **Test framework**: `pytest` + `pytest-asyncio` + `pytest-cov`, pinned to
  the same version floors (`pytest>=8.3.3`, `pytest-asyncio>=0.24.0`,
  `pytest-cov>=5.0.0`) in every one of the 10 services' `requirements.txt`.
  `shared-lib` doesn't declare these itself — every service happens to
  supply them via its own `requirements.txt`, but `shared-lib`'s own test
  suite has no service to borrow them from, so CI installs the same pinned
  versions directly for that one job (see the `shared-lib-tests` job) —
  this is applying the project's own existing convention, not introducing
  a new one.
- **Linting / formatting / type checking: none.** Verified by searching
  every `requirements.txt`, `shared-lib/pyproject.toml`, and the whole repo
  for `ruff`, `black`, `mypy`, `flake8`, `isort`, and any config file for
  any of them (`.flake8`, `ruff.toml`, `mypy.ini`, `setup.cfg`,
  `pyproject.toml` `[tool.*]` sections) — none exist anywhere. **This CI
  workflow does not add any of these stages.** Per the instructions this
  work was scoped under, established conventions are reused, not invented
  — if the project wants a linter/formatter/type-checker, that's a
  separate, deliberate decision for someone to make, not something CI
  should silently start enforcing.
- **Migrations**: Alembic, one independent history per service. No service
  runs its own migrations on startup (verified — no `alembic upgrade` call
  in any `app/main.py` or lifespan handler) — a real, already-migrated
  schema is a precondition for that service's tests, not something the
  test suite arranges for itself.
- **The established test philosophy, repo-wide, is "real infrastructure,
  fake only the true external boundary."** Verified directly: more than 50
  test files across every service explicitly document (in module or
  fixture docstrings) that they run against real Postgres, real Redis,
  and/or real RabbitMQ via docker-compose, and fake only genuine
  third-party network calls (Meta, Google, Razorpay, SMTP, MSG91) via
  `respx` or `monkeypatch`. `auth-service`'s API-layer tests additionally
  run against a **real MinIO** container end-to-end for avatar upload —
  it's the one service/test-file pair where that's true; everywhere else,
  MinIO is stood in for by a fake in unit-level tests
  (`auth-service/tests/fake_avatar_service.py`).
- **No CI/CD pipeline existed before this work.** No `.github/workflows/`,
  no other CI config, anywhere in the repository's history.

Given all of this, mocking infrastructure in CI (e.g. an in-memory fake
Postgres, `fakeredis`, a stubbed RabbitMQ) would produce a **false-green**
signal — it would test something other than what this codebase's own test
suites are designed to test. So CI provides real infrastructure, using the
project's own `docker-compose.yml`, rather than reimplementing
infrastructure as hand-written GitHub Actions `services:` blocks.

## What the workflow does

`.github/workflows/ci.yml` runs on every pull request, every push to
`main`, and on manual dispatch. Three jobs:

1. **`nginx-config`** — runs the repository's own `infra/nginx` config in a
   real `nginx:1.27-alpine` (no Compose, no services: every upstream is a
   stand-in container): `nginx -t`, WebSocket routing of both realtime
   streams, REST routing, and that no secret in a URL reaches the access or
   error log (`auth-service/tests/test_nginx_log_privacy.py`,
   `auth-service/tests/test_nginx_websocket_routing.py`,
   `auth-service/tests/test_nginx_whatsapp_realtime.py`). Those Docker-based
   tests skip in the auth-service job, which never pulls the images; here
   `NGINX_TESTS_REQUIRED=1` turns a skip into a failure.
2. **`shared-lib-tests`** — brings up real Redis + RabbitMQ (the only two
   infra dependencies any `shared-lib` test needs — verified, no
   `shared-lib` test touches Postgres or MinIO), installs `shared-lib`
   editable plus the project's own pinned pytest versions, runs its test
   suite.
3. **`service-tests`** — a 10-way matrix, one job per service
   (`fail-fast: false`, so one service's failure doesn't cancel the
   other nine). Each job: brings up real Postgres + Redis + RabbitMQ +
   MinIO, installs that service's `requirements.txt` **from inside the
   service's own directory** (see "Known gotcha" below), runs
   `alembic upgrade head` against that service's schema, then runs
   `pytest`.

Every failure is a real failure — the workflow uses no
`continue-on-error`, no `|| true`, and no test-skipping. If a check that
exists today fails, the job fails.

## Infrastructure: how CI gets Postgres/Redis/RabbitMQ/MinIO

CI runs the project's actual `docker-compose.yml` plus its actual
`docker-compose.dev.yml` (which is what publishes each infra
container's port to `localhost` — necessary since `pytest` runs directly
on the GitHub Actions runner, not inside the Docker network), plus one new
file, `docker-compose.ci.yml`, used **only** by CI (today it only
publishes CI-only host ports for usage-service/notification-service; see
its header comment). Nothing about local development or production
changes — a plain `docker compose up` never loads `docker-compose.ci.yml`.

### Compose-level variables CI must supply

Across all three Compose files there are exactly two `${VAR}`
interpolations (verify with `docker compose <files> config --variables`):

| Variable | Where | Required? | CI value source |
| --- | --- | --- | --- |
| `MINIO_ROOT_PASSWORD` | `docker-compose.yml` → `minio` | **Required** (`${VAR:?}`) | workflow-level `env:` in `ci.yml` (throwaway CI-only value) |
| `NGINX_HTTP_PORT` | `docker-compose.yml` → `nginx` | Optional (`:-8010`) | default; the Compose nginx never starts in CI (the `nginx-config` job runs its own) |

`MINIO_ROOT_PASSWORD` normally comes from the gitignored root `.env`
(see `.env.example`), which a clean runner never has. Two Compose
behaviours make this easy to get wrong:

- **Interpolation is project-wide.** Compose interpolates every service
  before honouring the service list, so a missing required variable fails
  *every* `docker compose` call — including the `shared-lib-tests` job's
  `up redis rabbitmq`, which never starts MinIO.
- **Interpolation happens per file, before overlays merge.** A literal
  `MINIO_ROOT_PASSWORD` in `docker-compose.ci.yml` (how CI used to set
  it, back when `docker-compose.yml` hardcoded the password) cannot
  satisfy `docker-compose.yml`'s `${MINIO_ROOT_PASSWORD:?...}`.

So CI defines `MINIO_ROOT_PASSWORD` once in the workflow-level `env:` of
`ci.yml`; every step inherits it, Compose reads it from the process
environment, and the auth-service/review-service jobs derive their
test-side `MINIO_SECRET_KEY` from the same value. `docker-compose.ci.yml`
deliberately sets no MinIO credentials, so there is one source of truth.
The production guard (`:?` in `docker-compose.yml`) is unchanged.

**Host env never reaches a container's environment on its own.**
Compose uses the workflow-level `MINIO_ROOT_PASSWORD` only for
interpolation; an app container gets its settings from its `env_file`.
So each place that talks to MinIO gets the value explicitly:

| Consumer | Where it runs | How it gets the CI MinIO password |
| --- | --- | --- |
| `minio` container | Compose | `${MINIO_ROOT_PASSWORD:?}` interpolation, from workflow `env:` |
| auth-service / review-service **tests** | natively on the runner | `MINIO_SECRET_KEY=${{ env.MINIO_ROOT_PASSWORD }}` → `$GITHUB_ENV` |
| admin-service job's **sibling containers** | Compose, `env_file` | `MINIO_SECRET_KEY=…` appended to the CI-generated `<svc>/.env`, only where that service's `.env.example` defines the key (today: auth-service, review-service) |

The sibling append mirrors `ADMIN_SERVICE_CREDENTIAL`'s (last occurrence
wins). Without it, the sibling auth-service kept `.env.example`'s
`change-me-minio-secret`, and any avatar call it made would fail with
MinIO `SignatureDoesNotMatch` (reproduced). No current admin-service test
reaches that path, which is why it went unnoticed.

### Every Compose invocation in CI

| Job / step | Command | Services | Needs service `.env`? |
| --- | --- | --- | --- |
| shared-lib-tests | `up -d --wait` | redis, rabbitmq | no |
| service-tests (all) | `up -d --wait` | postgres, redis, rabbitmq, minio | no |
| service-tests (admin-service) | `run --rm <svc> alembic upgrade head`, then `up -d --wait` | 9 siblings, incl. review-service (+ infra via `depends_on`) | yes; generated from `.env.example` in the same step |

All use `$COMPOSE_FILES` and the default project name `sendlo`, and all
need only `MINIO_ROOT_PASSWORD` from the environment. On failure, both
infra-using jobs dump `docker ps -a` and per-container `docker logs`,
filtered by the `com.docker.compose.project=sendlo` label. That step uses
plain `docker` rather than `docker compose ps/logs` because project-wide
Compose commands load every service's `env_file` (see the teardown gotcha
below). It is `continue-on-error`, so it never changes a job's outcome.

To check interpolation the way CI resolves it, from a clean checkout:

```bash
MINIO_ROOT_PASSWORD=ci-only-throwaway-minio-password \
  docker compose -f docker-compose.yml -f docker-compose.dev.yml -f docker-compose.ci.yml \
  config --quiet --no-env-resolution
```

`--no-env-resolution` is needed because `config` (unlike
`up <services>`) also insists every app service's gitignored `env_file`
exists, even when given a service list.

Every service's `Settings` defaults `database_url`/`redis_url`/`rabbitmq_url`
to `localhost` with the same `sendlo`/`sendlo` credentials
`docker-compose.yml`'s containers use — matching exactly what the override
file publishes — so **CI sets no `DATABASE_URL`/`REDIS_URL`/`RABBITMQ_URL`
env vars at all**; the defaults already line up.

**The one exception**: `auth-service`'s and `review-service`'s
`minio_endpoint` setting defaults to `minio:9000` (the docker-compose
*service* hostname), not `localhost`. Since `pytest` runs on the runner,
not inside the compose network, CI overrides
`MINIO_ENDPOINT`/`MINIO_ACCESS_KEY`/`MINIO_SECRET_KEY` for those two jobs
only.

## MinIO image

`docker-compose.yml` pins `minio/minio:RELEASE.2024-08-17T01-24-54Z`, and
**that image can no longer be pulled anonymously from anywhere**:

- Docker Hub: MinIO deleted `minio/minio` and `minio/mc` on 2026-09-11
  (`pull access denied … repository does not exist`).
- Quay: `quay.io/minio/minio` and `quay.io/minio/mc` have refused
  anonymous pulls since ~2026-09-24 (anonymous token grants no actions).
- `quay.io/minio/aistor/minio` (MinIO's commercial AIStor) still pulls,
  but without a license it starts with *"All S3 operations are denied"*.
  It needs a paid license, so it is not a drop-in.

The replacement, used by CI (`docker-compose.ci.yml`) and by new environments:

```
cgr.dev/chainguard/minio@sha256:4cf4831a2bbcf13ddca09c1cbcc9faff716dd3c4247e0babc32864b8ee8e0034
```

This is a multi-arch index digest (amd64 + arm64), MinIO
`RELEASE.2026-09-22T19-25-18Z`. It's a drop-in for the base service
definition: its entrypoint is `minio` (the `command: server /data
--console-address ":9001"` is unchanged), it bundles `mc` (the `mc ready
local` healthcheck is unchanged), and `/data` is world-writable, so a fresh
volume works under its non-root user (uid 65532). Environment, ports and
volume are unchanged. Verified against auth-service, review-service and
gmb-service's opt-in logo-storage integration tests.

Caveats:
- Chainguard's free tier publishes only `latest`. The digest pin keeps CI
  reproducible, and Chainguard's stated policy is that old digests keep
  working, but if this one is ever withdrawn, re-pin to the current
  `latest` digest (`docker buildx imagetools inspect
  cgr.dev/chainguard/minio:latest`). The durable fix is mirroring a
  chosen image into a registry this project controls (e.g. GHCR).
- Chainguard is not MinIO Inc. It builds from MinIO's source; this is a
  third-party image chosen because no anonymous official image remains.

### Which image an environment uses

`docker-compose.yml` reads the image from `MINIO_IMAGE` in the root `.env`:

| Environment | `MINIO_IMAGE` | Image |
|---|---|---|
| New: no `minio-data` volume yet (new developer machine, new staging) | the line in `.env.example` | the replacement above |
| Existing: has a `minio-data` volume | **leave it unset** | the old pin, from the host's image cache |
| CI | not used | the replacement, from `docker-compose.ci.yml` |

An existing environment therefore behaves exactly as before. It also keeps its
risk: the old image can't be downloaded again. If it is removed from the host
(`docker image prune -a`, a rebuilt server), MinIO can't start there. Keep a copy
with `docker save minio/minio:RELEASE.2024-08-17T01-24-54Z`.

### Existing volumes

**Don't set `MINIO_IMAGE` in an environment that has data without a migration
plan.** Nothing in this repository migrates the data.

- The old image runs as root, the replacement as uid 65532. It can't write to a
  volume whose files belong to root: it stops with a permission error and leaves
  the data as it is. Getting past that takes a `chown` or `user:` override.
- After that, the server would be about two years newer than the data. MinIO
  doesn't promise that an older release can read a volume a newer one has
  written, so expect no way back except the backup.
- That upgrade has **not** been tried: the old image can't be downloaded any more,
  so no volume written by it could be made for a test.

The safer migration is a copy: start the replacement on a new, empty volume, copy
the buckets over S3 (`mc mirror`), compare the object counts, set the bucket
policies again, then switch. It needs a backup, a maintenance window and the
owner's approval.

## Known gotcha: install from inside the service directory

`pip install -r <service>/requirements.txt` run from the repo root
**fails** (`../shared-lib is not a valid editable requirement`) — verified
locally. pip resolves a `-e <relative-path>` line inside a requirements
file relative to pip's current working directory, not the requirements
file's own location (unlike `-r` includes, which *do* resolve relative to
the requirements file). The workflow therefore runs the install step with
`working-directory: <service>`, exactly matching the README's own
documented local dev flow (`cd auth-service && pip install -r requirements.txt`).
If you ever see this exact error while changing the workflow, this is why.

## Known gotcha: `usage-service` needs `PYTHONPATH` set explicitly

The first real CI run failed on `usage-service` with
`ModuleNotFoundError: No module named 'app'` while collecting
`tests/conftest.py`. Root cause, confirmed by reproducing it locally with
plain `pytest` (no CI involved): `usage-service/tests/` is the **only**
`tests/` directory across the 10 services without its own `__init__.py`.
pytest's default import mode inserts a test file's own directory onto
`sys.path` unless that directory is itself a package (i.e. unless it has
`__init__.py`), in which case pytest walks up to the first ancestor that
*isn't* a package and inserts that instead. For the other 9 services, that
walk reaches the service root (since `tests/__init__.py` exists but
`<service>/__init__.py` doesn't), making `app` importable as a sibling
package. For `usage-service`, with no `tests/__init__.py`, the walk stops
at `tests/` itself, and `app` is never on `sys.path`.

This isn't a CI-specific bug — a developer running plain `pytest` from
inside `usage-service/` locally hits the exact same error. The fix applied
here is CI-only, per this phase's scope (no test files were added or
changed): the `service-tests` matrix job sets `PYTHONPATH` to the
service's own absolute directory before running `pytest`, for every
service in the matrix (not just `usage-service`) — harmless for the 9
services that already resolve this correctly on their own, and it fixes
`usage-service` without touching `usage-service/tests/` at all.

## Known gotcha: no explicit infrastructure teardown step

An earlier version of this workflow ended each job with a
`docker compose ... down -v` step. It was removed after the second real CI
run failed **every single job** — including `shared-lib-tests`, which
never even touches Postgres or MinIO — all at that one step, with
`env file .../<some-service>/.env not found`.

Root cause: unlike the `up -d --wait postgres redis rabbitmq minio` step,
which names the exact services to start, that `down -v` had no service
arguments, so Compose had to resolve `env_file:` for **every** one of the
10 app services defined in `docker-compose.yml` — not just the 4 infra
containers CI actually starts. On a real, clean checkout none of those 10
`.env` files exist (correctly — they're gitignored and CI never creates
them), so resolution failed, and because that was the last step in the
job, it failed the whole job regardless of whether the actual test step
had passed. Reproduced locally in an isolated `git worktree` (a checkout
with zero `.env` files, matching CI exactly): `docker compose config`,
which shares the same project-loading code as `down`, fails identically,
naming a different "missing" service each time it's run (Compose's Go map
iteration over services is unordered) — which is exactly the pattern seen
across different CI jobs' teardown failures.

The fix is to not run that step at all: GitHub-hosted runners are
single-use VMs destroyed immediately after the job ends, so tearing down
Compose's containers/volumes was hygiene, never a correctness requirement.
Scoping `down` to the same service names `up` uses was considered instead,
but local testing showed real ambiguity — `docker compose config`, even
when given the same service-name scoping, *still* required every
service's `env_file` to resolve — so removing the step entirely is the
more certain fix, not just the smaller one.

## Reproducing CI locally

```bash
# From the repo root (a clean checkout has no root .env, so supply the
# same throwaway value CI uses; with your own root .env, omit this):
export MINIO_ROOT_PASSWORD=ci-only-throwaway-minio-password
docker compose -f docker-compose.yml -f docker-compose.dev.yml -f docker-compose.ci.yml \
  up -d --wait postgres redis rabbitmq minio

cd auth-service   # or any other service
pip install -r requirements.txt
alembic upgrade head
pytest

# shared-lib:
pip install -e shared-lib
pip install "pytest>=8.3.3" "pytest-asyncio>=0.24.0" "pytest-cov>=5.0.0"
cd shared-lib && pytest
```

**Before running this locally**: check `docker compose ps` first. If your
Sendlo stack is already up (e.g. you're doing normal local development),
the commands above reuse the exact same container names
(`sendlo-postgres`, `sendlo-redis`, `sendlo-rabbitmq`, `sendlo-minio`) —
running them again is usually a harmless no-op against already-healthy
containers, but a config difference will force Docker to **recreate** that
container (e.g. exporting the CI `MINIO_ROOT_PASSWORD` in your shell
overrides your root `.env` value, so `minio` is recreated with it). This was hit
directly while building this workflow: running the CI infra command
against an already-running dev stack recreated `minio` and briefly
restarted `rabbitmq`. It's low-risk (named volumes persist data across a
recreate) but avoid running the CI reproduction steps against a shared or
long-running environment without checking first — prefer a disposable
machine/CI runner, which is what actually validates this workflow
end-to-end.

## Known limitations

- **No lint/format/type-check stage** — none exists in this codebase to
  reuse (see above). Adding one is a separate decision.
- **This workflow was validated statically**, not by a live end-to-end
  run against this exact repository's Docker infrastructure: YAML syntax,
  `docker compose config` (merge of all three compose files), `actionlint`
  (clean, one earlier shellcheck style warning fixed), and `pip install
  --dry-run` for `shared-lib` and every service's `requirements.txt` (all
  resolved cleanly, confirming the install-path fix above) were all run
  successfully. Bringing the actual infra containers up and running a full
  `alembic upgrade head` + `pytest` pass end-to-end in *this* environment
  was intentionally not done after discovering this repo's working
  directory has a live, already-running Sendlo stack attached to it (see
  the gotcha above). **Update**: the workflow's first real GitHub Actions
  run did happen, and did catch a real issue — `usage-service`'s missing
  `tests/__init__.py` (see the dedicated gotcha section above) — which is
  exactly the outcome this note anticipated.
- **Not every existing test currently passes — confirmed by CI's second
  real run, and deliberately not fixed here** (fixing tests/application
  code is out of this task's scope). Confirmed so far: `shared-lib`'s
  `tests/test_payment_events_registry.py` fails at collection
  (`SubscriptionCreatedEvent(...)` is missing the `plan_name`/
  `billing_interval`/`amount`/`renewal_mode` fields the current, v2 event
  model requires — interrupts collection, so none of shared-lib's other
  136 tests ran that pass); `auth-service`'s `tests/test_capability_events.py`
  constructs `AuthService(...)` without the `avatar_service` argument its
  `__init__` now requires (8 failures), plus one test
  (`test_internal_otp_api.py::test_otp_request_succeeds_with_valid_credential`)
  that attempts a real SMTP connection and gets a 502 instead of the
  expected 200; `instagram-service`'s `tests/test_e2e_matched_to_dm_sent.py`
  expects a DM without a watermark suffix but the sent message has one
  appended. `automation-service` has at least two more (in
  `test_migrate_automations_to_workflows.py` and `test_workflow_api.py`)
  not yet fully diagnosed. These are real, pre-existing defects CI is
  correctly surfacing — not something this CI-foundation work introduced,
  and not something it fixes.
- **`payment-service`'s webhook/subscription-worker integration tests and
  every service's respx-mocked tests** were not individually re-audited
  test-by-test for whether they need any additional stubbed environment
  variable (e.g. a dummy `RAZORPAY_KEY_ID`) beyond what each `Settings`
  class already defaults to. Every default observed during this audit was
  a usable placeholder (no field lacked a default), so no test is expected
  to fail for a missing setting — but this is inference from reading the
  settings classes, not from having run the full suite in this exact CI
  environment.

## Explicitly out of scope for this phase

Per this phase's own instructions: no Workspace/WhatsApp/integrations/Flow
Builder work, no service refactors, no API or schema changes (the only new
migration-adjacent file is `docker-compose.ci.yml`, which changes no
migration and no schema), no production deployment changes. Observability
(tracing/metrics, real dashboards) is Phase 0C and is explicitly not
started here — see `docs/architecture/12-observability.md`.
