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
`main`, and on manual dispatch. Two jobs:

1. **`shared-lib-tests`** — brings up real Redis + RabbitMQ (the only two
   infra dependencies any `shared-lib` test needs — verified, no
   `shared-lib` test touches Postgres or MinIO), installs `shared-lib`
   editable plus the project's own pinned pytest versions, runs its test
   suite.
2. **`service-tests`** — a 10-way matrix, one job per service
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
`docker-compose.override.yml` (which is what publishes each infra
container's port to `localhost` — necessary since `pytest` runs directly
on the GitHub Actions runner, not inside the Docker network), plus one new
file, `docker-compose.ci.yml`, added by this task and used **only** by CI
(see its own header comment for why: `docker-compose.yml` hardcodes a
literal MinIO root password rather than reading it from an environment
variable, so CI supplies its own throwaway one instead of depending on
that committed value). Nothing about local development or production
changes — a plain `docker compose up` never loads `docker-compose.ci.yml`.

Every service's `Settings` defaults `database_url`/`redis_url`/`rabbitmq_url`
to `localhost` with the same `sendlo`/`sendlo` credentials
`docker-compose.yml`'s containers use — matching exactly what the override
file publishes — so **CI sets no `DATABASE_URL`/`REDIS_URL`/`RABBITMQ_URL`
env vars at all**; the defaults already line up.

**The one exception**: `auth-service`'s `minio_endpoint` setting defaults
to `minio:9000` (the docker-compose *service* hostname), not `localhost`
— the one inconsistency among an otherwise uniform set of infra defaults.
Since `pytest` runs on the runner, not inside the compose network, CI
overrides `MINIO_ENDPOINT`/`MINIO_ACCESS_KEY`/`MINIO_SECRET_KEY` for the
`auth-service` job only.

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
# From the repo root:
docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.ci.yml \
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
containers, but a config difference (like the CI-only MinIO password
override) will force Docker to **recreate** that container. This was hit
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
