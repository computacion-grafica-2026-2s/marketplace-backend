# marketplace-backend

FastAPI modular monolith on PostgreSQL for the parametric marketplace. PostgreSQL is the only
datastore (it also holds the job queue). This repository owns the database schema (Alembic) and
the contract schemas. The design documents live in the platform repository
(`marketplace-platform`, folder `docs/`).

Status: foundation (task B1), authentication (task B2), catalog and configuration (task B3) and the planning engine (task B4). It contains the project layout,
settings, database session, models for all 21 tables, the initial migration, `/api/v1/health` and
`/api/v1/health/ready`, the error envelope, correlation ids, JSON logging, Dockerfile and CI, and
the `/api/v1/auth/*` endpoints, the `/api/v1/products*` endpoints and the seed script.

## Stack

Python 3.12 or newer (developed and tested on 3.14), FastAPI, SQLAlchemy 2, Alembic, Pydantic and
Pydantic Settings, psycopg 3, pytest, hypothesis, httpx, ruff, mypy, import-linter. Dependencies are pinned in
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

- `tests/test_configuration_domain.py`: the pure validation rules (every error code, decimal
  normalization, canonical JSON) and the CAD parameter mapping validated against
  `tests/contract/cad-job.schema.json` (copy of the platform schema, source commit in
  `tests/contract/README.md`).
- `tests/test_catalog_api.py`: the product endpoints on a seeded database. `tests/test_seed.py`: seed
  idempotency (also through `python -m scripts.seed` run twice), reference versus sample data, admin.

- `tests/production/`: the planning engine. Pure tests need no database (formula, validator G1 to G12,
  requirements E1 to E6, scheduling scenarios 1 to 14, hypothesis properties, calendar, purity and
  import-linter). `test_repository.py` needs PostgreSQL (placeholder table and chair rows).
When the platform's `schema.sql` changes, copy it over `tests/reference/schema.sql` and add a new
migration revision.

Quality gates (also run in CI, `.github/workflows/ci.yml`):

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports && uv run pytest
```
`lint-imports` enforces the contracts in `pyproject.toml` (`[tool.importlinter]`): the production
domain package imports nothing from fastapi, starlette, sqlalchemy, psycopg, alembic, pydantic,
`app.core`, `app.infrastructure` or any other module; the feature modules follow the dependency
direction of `docs/phase3/01-backend-architecture.md` (layers: orders, cad, notifications above
quotations above configuration, production, inventory above materials, products); nothing under
`app.core`, `app.modules` or `app.infrastructure` imports `app.main` or `app.workers`. The
authentication and users modules are not in the layer contract because they already import each
other. Contracts only cover what holds today; extend them as modules arrive.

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

## Catalog and configuration
Endpoints (prefix `/api/v1`, any authenticated user, `require_user`):
| Endpoint | Notes |
|---|---|
| `GET /products` | Active `SELLABLE` products only (`id, code, name, description, category, image_reference`), ordered by name. |
| `GET /products/{id}` | Same shape. Inactive, `COMPONENT` and unknown ids all give 404 `NOT_FOUND`. Template ids are never returned. |
| `GET /products/{id}/parameters` | Parameter definitions ordered by `display_order`. |
| `POST /products/{id}/validate-configuration` | Body `{"configuration": {name: value}}` (other body fields give 422). Always 200 for a well-formed request: `{valid, normalized_configuration, errors: [{parameter, code, message}]}`. `normalized_configuration` is null when invalid. Nothing is persisted. |
Error codes per parameter (one per parameter, plus one `UNKNOWN_PARAMETER` per extra key): `REQUIRED`,
`OUT_OF_RANGE`, `NOT_IN_STEP`, `NOT_INTEGER`, `INVALID_OPTION`, `WRONG_TYPE`, `UNKNOWN_PARAMETER`.
Check order for numbers: type, integer, range, step. Steps count from `min_value` (from 0 when there is none).
A required parameter that is missing is `REQUIRED` even if it has a default; an optional one takes its
default, or is left out when it has none. All rules come from `product_parameters` rows.
Numeric representation (decision recorded here, differs from the draft OpenAPI, which says `number`):
- Numbers are parsed as `Decimal` (never float for arithmetic). `"1200"`, `1200`, `1200.0` and `"1.2e3"` normalize to the same value. Booleans and non-numeric text are `WRONG_TYPE`; values of 10^14 or more are `OUT_OF_RANGE`.
- In API responses (`min_value`, `max_value`, `step_value`, numeric `default_value`, numeric entries of `normalized_configuration`) numbers are **canonical decimal strings**: plain notation, no exponent, no trailing zeros (`"1200"`, `"12.5"`, `"0"`). ENUM values are strings and BOOLEAN values are JSON booleans. `configuration_to_json` sorts keys, so a configuration always serializes to the same bytes.
- The CAD mapping (`app/modules/configuration/domain.py`, `map_to_cad_parts(template, definitions, normalized)`) returns the `product` and `parameters` parts of the cad-job payload. There NUMBER and INTEGER values are JSON numbers (an int when integral, otherwise a float), as the contract schema requires. Parameters without `inventor_parameter_name` are not sent. A product without template id and version raises `CadMappingError`.
Module layout: `configuration/domain.py` is pure (no database, no HTTP). `configuration/service.py` loads definitions through `products/service.py`. The route for validation lives in `configuration/api.py`.
## Seed data
```bash
uv run python -m scripts.seed
```
Needs the normal settings (at least `DATABASE_URL`) and an up-to-date schema. Idempotent: rows are upserted
by `code` (products), `(product, name)` (parameters, components) or email (admin), and a second run creates
nothing. A product row that exists is reset to the seed values; rows not listed in the seed are left alone.
- Reference data (every environment): products `INTERIOR_STUDY`, `EXTERIOR_STUDY`, `MUSIC_BOX`, `DRONE_CHASSIS` (SELLABLE, template ids `interior-study`, `exterior-study`, `music-box`, `drone-chassis`, version `PLACEHOLDER-1`) and `TABLE`, `CHAIR` (COMPONENT), 2 or 3 parameters per sellable product (11 in total) and the `INTERIOR_STUDY` components `table` and `chair` (`quantity_formula` `1`).
- Sample data (only when `APP_ENV` is `development` or `test`): an `ADMIN` user from `SEED_ADMIN_EMAIL` and `SEED_ADMIN_PASSWORD` when both are set (password at least 12 characters, not `replace_me`). An existing account with that email is never modified. No customer is created.
- **Every catalog value is PLACEHOLDER** (marked in descriptions, display names and option labels). Replace it with real data before real use. Materials, operations, prices and transport rates are not seeded yet.

## Planning engine

Task B4. Pure domain code in `app/modules/production/domain/` (no database, HTTP or `float`), plus a
read-only adapter `app/modules/production/repository.py` that loads the domain structures from the
tables. Specification: `docs/phase1/02-bom-operations-dag.md`, `docs/phase2/01-requirements-and-pricing.md`
and `docs/phase2/02-scheduling-engine.md` of the platform repository. Nothing calls it yet (B5 will).

| File | Content |
|---|---|
| `formula.py` | Custom tokenizer and recursive-descent parser. No `eval`, `exec` or `ast` on user text. `parse_quantity`, `parse_condition`, `check_formula` |
| `validation.py`, `expansion.py` | Rules V1 to V8 (`validate_product`, `validate_expanded`), `expand_product` |
| `requirements.py` | `compute_requirements`, `build_schedule_graph` (generated procurement nodes) |
| `scheduling.py` | `schedule`: Kahn order, CPM, unknown propagation, fallbacks, critical paths, stage breakdown |
| `working_calendar.py` | Working-day calendar, Day 0 rule, `delivery_date` |
| `planning.py` | `plan_quotation`: the whole pipeline in one call |
| `model.py`, `errors.py`, `graph.py` | Frozen dataclasses (Decimal only), error types, graph helpers |

Callers (B5) map `DagValidationError`, `FormulaError` and `PlanningDataError` to `FAILED`, and an
`UNAVAILABLE` estimate to `REQUIRES_REVIEW`. `known_lower_bound_days` is a lower bound only and is never
a delivery time.

Design decisions where the documents are silent (each is also in the docstring of its module):

1. **Identifiers.** Domain ids are `str` (the adapter uses `str(uuid)`). Structures are frozen
   dataclasses, not Pydantic models.
2. **Node key.** The ids of the component rows on the path, then the operation id, joined by `/`
   (`<component id>/<operation id>`; the product's own operations have just the operation id). The same
   catalog component used twice gives two instances. Procurement nodes use `procurement:<material id>`.
   The tie-break "lowest node key" is plain string order of these keys. The document says the chosen
   critical path of the table and chair example is T1, F1, F2, F3. With the literal ids `T1` and `C1`
   the key order would pick `C1` (`C` sorts before `T`), so the tests use component ids `c1-table` and
   `c2-chair` that sort the table first. With real UUIDs the choice is deterministic but arbitrary. Only
   the stage breakdown of tied paths can change with it, never the total.
3. **Unknown durations in ES/EF.** An unknown node has `duration_days = None` and `ef = None`, and keeps
   its `es` when all predecessors are known. Everything downstream has `es = ef = None`. The status is
   `UNAVAILABLE` whenever any duration is unknown after fallbacks. Then `total_days`, the critical path and
   the breakdown are empty, and only `known_lower_bound_days` is filled (unknown counted as 0).
4. **Critical paths.** All tied paths are recorded, capped at 100 (`critical_paths_truncated` says so).
   The chosen path starts at the terminal with the lowest key among those with `EF == total` and walks to the
   predecessor with the lowest key among those with `EF == ES`. The breakdown always has the five stages
   (zero when absent) and sums to the total.
5. **Fallbacks** are looked up by node type (`OperationType`) and apply only to unknown durations. Used
   nodes are flagged `used_fallback`.
6. **Terminal rule V5** on an expanded graph: no node is `NO_TERMINAL`. Otherwise the terminals must be
   exactly one `TRANSPORTATION` node with a `PACKAGING` node upstream, else `BAD_TERMINAL`. Applies to
   `SELLABLE` products only. `expand_product` does not enforce V5 (`validate_expanded` and `plan_quotation`
   do), so an emptied graph is reported on its own.
7. **Formula language.** `parse_quantity` accepts the arithmetic grammar only, `parse_condition` the
   boolean grammar and must give a boolean. Bare identifiers parse but always fail with
   `UNKNOWN_IDENTIFIER` (no constants exist). Booleans count 1 and 0 in arithmetic. `and`, `or`, `not`
   accept booleans only and short-circuit. `not` binds tighter than `and`, `and` tighter than `or`, and
   comparisons do not chain. Numbers have no exponent. `round(x, n)` rounds half up, `n` from 0 to 12.
   Only the final quantity must be non-negative. Limits: 1000 characters, nesting depth 50. Arithmetic
   uses a local 28-digit `decimal` context.
8. **Multiplicity** 0 removes the component's operations (edges reconnected, no material demand), like a
   skipped operation. A negative multiplicity fails with `NEGATIVE_RESULT`.
9. **Consumers.** An operation consumes a material only when its quantity (formula x multiplicity) is
   above zero. A zero quantity creates no procurement edge.
10. **Terminals of a component** are its operations without an outgoing dependency to another operation of
    the same component instance. They are computed before skipped operations are removed, so a skipped
    terminal is bridged by the reconnection rule.
11. **Validation details.** A dependency that touches an unknown or inactive operation is `ORPHAN_EDGE`.
    One that joins two products (also one whose other end is outside the loaded catalog) is
    `CROSS_PRODUCT_EDGE`. A component input that refers to an inactive or unknown component is
    `ORPHAN_EDGE`, and to a component of another product `CROSS_PRODUCT_EDGE`. `validate_product` does not
    evaluate conditions (everything counts as active, multiplicity 1) and checks V8 parameter names only
    when a set of names is passed.
12. **Calendar.** Weekdays follow `date.weekday()` (Monday is 0). A holiday on the first candidate day moves
    Day 0 on. `to_snapshot` returns the dict meant for `assumptions_snapshot`.
13. **Repository adapter.** Read-only. Loads inactive operations and components (the domain ignores them
    and reports edges to them) and follows only active catalog components. It reads the `products` and
    `materials` models directly (allowed by the layer contract, since `production` sits above both).
    Transport rates and prices are not read there.

Property tests use Hypothesis with 300 examples per property and no deadline.

## Layout

```text
app/
  main.py                  application factory (uvicorn --factory app.main:create_app)
  core/                    config, database, exceptions, correlation, logging, middleware, health
  modules/                 authentication users products configuration materials production
                           quotations orders inventory cad notifications
                           (models.py; auth, users, products and configuration also have api, schemas, service, repository or domain)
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

Password recovery, quotation and order endpoints, admin endpoints, materials/operations/price seed data, workers. The planning engine (above) is not yet called by any endpoint or job: that is task B5.
