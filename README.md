# marketplace-backend

FastAPI modular monolith on PostgreSQL for the parametric marketplace. PostgreSQL is the only
datastore (it also holds the job queue). This repository owns the database schema (Alembic) and
the contract schemas. The design documents live in the platform repository
(`marketplace-platform`, folder `docs/`).

Status: foundation (task B1) plus authentication (task B2). It contains the project layout,
settings, database session, models for all 21 tables, the initial migration, `/api/v1/health` and
`/api/v1/health/ready`, the error envelope, correlation ids, JSON logging, Dockerfile and CI, and
the `/api/v1/auth/*` endpoints. There is no business endpoint yet.

## Stack

Python 3.12 or newer (developed and tested on 3.14), FastAPI, SQLAlchemy 2, Alembic, Pydantic and
Pydantic Settings, psycopg 3, pytest, httpx, ruff, mypy. Dependencies are pinned in
`pyproject.toml` and locked in `uv.lock`.

## Setup

```bash
uv sync                      # creates .venv with runtime and dev dependencies
cp .env.example .env         # then replace every replace_me
```

Settings are read from environment variables and from `.env` (never committed). The application
refuses to start when a required variable is missing or invalid, and prints the names of the
offending variables (never their values). Required: `APP_ENV`, `APP_SECRET_KEY`, `APP_BASE_URL`,
`CORS_ALLOWED_ORIGINS`, `DATABASE_URL`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_FROM`,
`CAD_WORKER_API_KEY`. The other variables have the defaults listed in `.env.example`.
Extra rules: when `APP_ENV=production`, startup fails if `APP_SECRET_KEY` or `CAD_WORKER_API_KEY` is
`replace_me` (any letter case) or shorter than 32 characters (other environments accept the
placeholder). `CONFIRMATION_SHORTFALL_POLICY` accepts only `REJECT`.

Start a local PostgreSQL 16 (for example from the platform repository:
`docker compose -f compose/docker-compose.yml up postgres mailpit`) and point `DATABASE_URL` at it.

## Run

```bash
uv run alembic upgrade head
uv run uvicorn --factory app.main:create_app --reload --no-access-log
```

- API docs: <http://localhost:8000/docs>, OpenAPI: `/openapi.json`
- `GET /api/v1/health`: the process is up.
- `GET /api/v1/health/ready`: the database is reachable (503 otherwise).

`--no-access-log` matters: uvicorn's own access log prints raw paths, which would include
confirmation tokens. The application writes its own access log line per request, using the route
template (`/confirmations/{token}`) and never the query string or body.

Docker: `docker build -t marketplace-backend .` then run it with the variables above
(`--env-file`). The image listens on port 8000 and runs as a non-root user.

## Migrations

```bash
uv run alembic upgrade head                      # apply
uv run alembic check                             # fails when models and migrations differ
uv run alembic revision --autogenerate -m "..."  # new revision (review the result by hand)
uv run alembic downgrade base                    # development only
```

`migrations/versions/0001_initial_schema.py` reproduces `docs/phase1/schema.sql` of the platform
repository statement by statement (21 tables, 3 functions, 9 triggers, 67 indexes). Constraint and
index names are identical to the reference. Production migrations are forward-only and must stay
compatible with the previous app version (expand and contract).

## Tests

The database tests need a PostgreSQL 16 server. They create and drop their own databases, so give
them an admin URL for a throwaway server:

```bash
docker run -d --name pg_test -e POSTGRES_PASSWORD=pw -p 127.0.0.1:55433:5432 postgres:16-alpine
export TEST_DATABASE_URL=postgresql+psycopg://postgres:pw@127.0.0.1:55433/postgres
uv run pytest
docker rm -f pg_test
```

(Fish shell: `set -x TEST_DATABASE_URL ...`.) Tests fail, not skip, when `TEST_DATABASE_URL` is unset.

What is covered:

- `tests/test_migration_schema.py`: the migration versus `tests/reference/schema.sql` (a verbatim
  copy of the platform file) on a second empty database: table, constraint, index, trigger,
  function and column comparison; the SQLAlchemy models versus the reference; `alembic check`
  reports no drift (and detects a deliberate drift); downgrade and upgrade round trip.
- `tests/test_db_behavior.py`: the database behavior cases (case-insensitive unique email, stock
  check, quotation material arithmetic, snapshot immutability, quotation_materials guard, one order
  per quotation, job idempotency key, PROCESSING job lock fields, invalid statuses).
- `tests/test_auth.py`: register, login, me, refresh rotation and reuse, logout, roles, JWT
  rejection cases, cookie flags, rate limits, log hygiene.
- `tests/test_config.py`, `tests/test_health_and_errors.py`: settings (including the production secret rules), startup failure without
  `DATABASE_URL`, health endpoints, error envelope, correlation ids and log hygiene.

When the platform's `schema.sql` changes, copy it over `tests/reference/schema.sql` and add a new
migration revision.

Quality gates (also run in CI, `.github/workflows/ci.yml`):

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

## Authentication

Endpoints (prefix `/api/v1`):

| Endpoint | Notes |
|---|---|
| `POST /auth/register` | Body `name`, `email`, `password` (12 to 128 characters, no composition rules). Always creates a `CUSTOMER`; unknown body fields (such as `role`) give 422. 201 returns `{id, name, email, role}`. Duplicate email (case-insensitive): 409 `EMAIL_ALREADY_REGISTERED`. Limit 5 per hour per IP. |
| `POST /auth/login` | Returns `{access_token, token_type, expires_in}` and sets the refresh cookie. Unknown email, wrong password and inactive account all return the same 401 `INVALID_CREDENTIALS` (a dummy Argon2 hash is verified for unknown emails). Limit 5 per minute per IP and per account. |
| `POST /auth/refresh` | Uses the cookie. Rotates the refresh token. 401 `INVALID_REFRESH_TOKEN` when missing, unknown, expired or the user is inactive. Presenting an already used or revoked token revokes the whole token family. |
| `POST /auth/logout` | Revokes the family of the cookie token, clears the cookie, always 204. |
| `GET /auth/me` | Current user. 401 `UNAUTHENTICATED` without a valid bearer token. |

Design:

- Passwords: Argon2id (argon2-cffi library defaults; tune `time_cost` on production hardware toward about 250 ms).
- Access token: JWT HS256 signed with `APP_SECRET_KEY`, 15 minutes, claims `sub`, `role`, `exp`, `iat`, `jti`. Only HS256 is accepted (`none` and other algorithms are rejected). `require_user` loads the user from the database on every request, so the role and `is_active` come from the database, not the token.
- Refresh token: 256-bit random URL-safe string, only its SHA-256 is stored in `refresh_tokens`, valid 14 days, single use. Cookie `refresh_token`: HttpOnly, SameSite=Lax, path `/api/v1/auth`, `Secure` whenever `APP_ENV` is not `development` or `test`.
- Dependencies for routers: `require_user` and `require_admin` in `app/modules/authentication/dependencies.py` (401 without a valid token, 403 for a non-admin).
- Rate limiter: in-process sliding window (`app/modules/authentication/rate_limit.py`), no Redis and no table. **Single-process only**: with several workers or containers the effective limit is multiplied by their number. The client IP is the TCP peer address; `X-Forwarded-For` is not trusted, so behind a reverse proxy every client shares the proxy address until a trusted-proxy setting is added. 429 uses code `RATE_LIMITED` and a `Retry-After` header.
- Expired and revoked `refresh_tokens` rows are not deleted yet (a cleanup job belongs with the later job-queue work).

TODO (not implemented, documented later item): password recovery (single-use token, 30 minutes, stored hashed, generic response that does not reveal whether the email exists). It needs the email sender and probably a table for reset tokens.

## Layout

```text
app/
  main.py                  application factory (uvicorn --factory app.main:create_app)
  core/                    config, database, exceptions, correlation, logging, middleware, health
  modules/                 authentication users products configuration materials production
                           quotations orders inventory cad notifications
                           (each: models.py now; api, schemas, service, repository, domain later)
  infrastructure/          persistence (base, registry), job_queue (jobs model), email, inventor
  workers/                 worker entry points (later tasks)
migrations/                Alembic environment and revisions
tests/
```

Module rules: a module changes only the tables it owns and calls other modules through their
service interface; `production` and `configuration` domain code stays pure; routers hold no
business logic; services own transactions (the request session never commits by itself).

## Error envelope

```json
{"error": {"code": "NOT_FOUND", "message": "...", "correlation_id": "...", "details": [{"field": "...", "issue": "..."}]}}
```

Every response carries `X-Correlation-ID` (a valid incoming value is reused). Unexpected errors
return a generic `INTERNAL_ERROR` and are logged server-side only.

## Not yet implemented

Password recovery, business endpoints, seed data, workers, import-boundary lint rule (CI check listed
in the platform's phase 4 document).
