# marketplace-backend

FastAPI modular monolith on PostgreSQL for the parametric marketplace. PostgreSQL is the only
datastore (it also holds the job queue). This repository owns the database schema (Alembic) and
the contract schemas. The design documents live in the platform repository
(`marketplace-platform`, folder `docs/`).

Status: foundation (task B1), authentication (task B2), catalog and configuration (task B3), the planning engine (task B4), the quotation workflow with the job queue (task B5), the CAD coordination endpoints (task B6), email (task B7), orders with confirmation (task B8) and the admin API (task B9). It contains the project layout,
settings, database session, models for all 21 tables, the initial migration, `/api/v1/health` and
`/api/v1/health/ready`, the error envelope, correlation ids, JSON logging, Dockerfile and CI, and
the `/api/v1/auth/*` endpoints, the `/api/v1/products*` endpoints, the `/api/v1/quotations*` endpoints,
the `/api/v1/admin/*` endpoints, the quotation worker, the internal CAD API under `/api/v1/internal/cad/*`
and the seed script.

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
`DATABASE_URL`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_FROM`,
`CAD_WORKER_API_KEY`. The other variables have the defaults listed in `.env.example`. `CORS_ALLOWED_ORIGINS` is optional and empty by default (no CORS: no origin is allowed, which is right when the frontend serves the API through its same-origin proxy); set it to a comma-separated list of origins only when a browser calls the API directly. The API and both workers load the same settings.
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
- `tests/cad/`: the CAD coordination endpoints (credential and switches, claim and contract negotiation, concurrent claims, heartbeat, lock timeout recovery, result validation and storage, idempotency, failures, orphan cleanup, full flow). It reuses the template database fixtures of `tests/quotations/conftest.py`.
- `tests/quotations/`: the quotation workflow. `test_pricing.py` and `test_state_machine.py` are pure. The rest needs PostgreSQL and clones a migrated and seeded template database per test (`CREATE DATABASE ... TEMPLATE`): `test_job_queue.py` (enqueue, claim, backoff, DEAD, recovery, threads that race for jobs), `test_calculation.py` (table and chair scenario, snapshots, failure paths, retries, crash recovery), `test_quotation_api.py` (endpoints, atomic creation, idempotency key, ownership, end to end), `test_worker.py` (routing, periodic expiry, main loop, a real worker process stopped with SIGTERM), `test_seed_master_data.py` (sample master data).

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
- Rate limiter: in-process sliding window (`app/modules/authentication/rate_limit.py`), no Redis and no table. **Single-process only**: with several workers or containers the effective limit is multiplied by their number. By default the client IP is the TCP peer address and `X-Forwarded-For` is ignored, so behind a reverse proxy every client would share the proxy address. Set `TRUSTED_PROXY_SECRET` to deploy behind a proxy (see "Deployment behind a trusted proxy"). 429 uses code `RATE_LIMITED` and a `Retry-After` header.
- Expired and revoked `refresh_tokens` rows are not deleted yet (a cleanup job belongs with the later job-queue work).

#### Deployment behind a trusted proxy

When the browser talks only to the frontend and the frontend forwards `/api/v1/*` to this backend, the backend sees the frontend's address for every client. `TRUSTED_PROXY_SECRET` (optional, empty = off) lets the proxy tell the backend the real client IP. The single decision point is `app/core/client_ip.py`, used through `client_ip(request)` by the register, login and confirmation limiters. Refresh, logout and quotation creation have no per-IP limit (quotations are limited per user), and the access log does not record IPs.

Header contract (the proxy must send both on every forwarded request):

| Header | Value |
| --- | --- |
| `X-Proxy-Secret` | Exactly the value of `TRUSTED_PROXY_SECRET`. Sent once; a duplicated header is not trusted. |
| `X-Forwarded-For` | One IPv4 or IPv6 address: the real client's. The proxy must replace any value sent by the client, not append to it. |

Rules:

- Secret not configured: the TCP peer address is used and both headers are ignored, even if sent.
- Secret configured and `X-Proxy-Secret` correct (constant-time comparison): the client IP is the **last** element of `X-Forwarded-For` (several header lines count as one comma-separated list). The last element is the one written by the nearest hop, which is the trusted proxy; earlier elements are controlled by the client. Taking the first would let a client choose its own counter.
- Secret wrong or missing, `X-Forwarded-For` missing, or its last element not a valid IP (garbage, port, zone id, empty): the TCP peer address is used. There is no search for an earlier valid element.
- IPv6 addresses are normalised (compressed, lower case) so equivalent spellings share one counter.
- The secret has at least 16 characters (32 in `APP_ENV=production`, and never `replace_me`). Startup errors name `TRUSTED_PROXY_SECRET`, never its value. The secret and the `X-Proxy-Secret` header are not logged, echoed, or listed in OpenAPI.
- Keep the backend on a private network only reachable by the proxy; the secret is the second line of defence, not a replacement.
- Per-account login limits are unchanged and still apply across all clients.

TODO (not implemented, documented later item): password recovery (single-use token, 30 minutes, stored hashed, generic response that does not reveal whether the email exists). It needs the email sender and probably a table for reset tokens.

## Catalog and configuration
Endpoints (prefix `/api/v1`, any authenticated user, `require_user`):
| Endpoint | Notes |
|---|---|
| `GET /products` | Active `SELLABLE` products only (`id, code, name, description, category, image_reference`), ordered by name. |
| `GET /products/{id}` | Same shape. Inactive, `COMPONENT` and unknown ids all give 404 `NOT_FOUND`. Template ids are never returned. |
| `GET /products/{id}/parameters` | Parameter definitions ordered by `display_order`. |
| `POST /products/{id}/validate-configuration` | Body `{"configuration": {name: value}}` (other body fields give 422). Always 200 for a well-formed request: `{valid, normalized_configuration, errors: [{parameter, code, message}]}`. `normalized_configuration` is null when invalid. Nothing is persisted. |
| `POST /products/{id}/model` | Presigned GLB and poster links of the 3D model of a configuration, see "3D model catalog". 404 `MODEL_NOT_AVAILABLE` when there is none. |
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
## 3D model catalog (task T5)
Contract: `CONTRATO_CATALOGO_3D.md` (bucket layout, `manifest.json` schema_version 1). Models are built ahead of time and
uploaded to a private S3 bucket; the backend only **reads** it. With `CATALOG_ENABLED=false` (the default) nothing below is
active: no S3 client is created, quotations go to the CAD worker exactly as before and `POST /products/{id}/model` answers 404.

### Settings
| Variable | Default | Notes |
|---|---|---|
| `CATALOG_ENABLED` | `false` | `true` makes the five `S3_*` values required. The startup error names the missing variable, never a value |
| `S3_ENDPOINT`, `S3_BUCKET`, `S3_REGION` | none | Bucket coordinates (S3-compatible, for example Railway Buckets) |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | none | Secrets (`SecretStr`, never logged). Use a key with read access only |
| `S3_ADDRESSING_STYLE` | `auto` | `auto`, `virtual` (bucket in the hostname, as Railway documents) or `path` (bucket in the URL path, older buckets). Passed to botocore for reads and for presigned URLs. An unknown value stops startup |
| `CATALOG_REQUIRED_TEMPLATES` | empty | Comma-separated template ids (for example `music-box,exterior-study,interior-study`; lowercase letters, digits, `-`, `_`). Needs `CATALOG_ENABLED=true`. For these templates a bucket without `catalog/current.json` fails the quotation with `CATALOG_NOT_PUBLISHED`, and a manifest without the template or the combination with `MODEL_NOT_FOUND`; they never reach the CAD worker (its PDF is a mock). Other templates and an empty list behave as before |
| `CATALOG_MANIFEST_TTL_SECONDS` | `60` | Cache of the parsed manifest. After it, `catalog/current.json` is read again; `manifest.json` only when the version changed. During a bucket outage the cached manifest keeps being served |
| `CATALOG_URL_TTL_SECONDS` | `900` | Lifetime of the presigned GLB and poster URLs |

### Code (`app/infrastructure/catalog/`)
- `store.py`: the `CatalogStore` protocol (`get_document`, `get_object` with size and SHA-256 check, `presign_get`).
  `s3.py`: `S3CatalogStore` (boto3, SigV4, timeouts 5 s and 20 s, 2 attempts). `fake.py`: `FakeCatalogStore` for tests.
- `manifest.py`: pointer and manifest validation (unsupported `schema_version`, paths other than exactly `catalog/<version>/<group>/<file>` (pointer: `catalog/<version>/manifest.json`), duplicate
  combinations are refused) and the lookup by `(template_id, parameters)`: **exact string equality**, key order ignored.
  The backend spells a configuration as the manifest does (`configuration/domain.py`, `catalog_parameters`): ENUM `value`,
  numbers as canonical decimal strings (`"1200"`), booleans `"true"`/`"false"`.
- `service.py`: `CatalogService` (TTL cache, lookup, `presign`, verified PDF read). Only S3 `NoSuchKey` for `catalog/current.json`
  counts as an empty catalog (not published yet). `NoSuchBucket`, any other 404, 403, bad credentials or an unreachable
  endpoint are store errors (`CATALOG_MISCONFIGURED`, `CATALOG_ACCESS_DENIED` or the retryable `CATALOG_UNAVAILABLE`),
  logged by code only, and never fall back to the CAD flow.
- Errors (`errors.py`) have fixed messages and a `retryable` flag. S3 failures are classified by error code only
  (not found, access denied, unavailable/throttled); provider text, paths, URLs and credentials are never logged or stored.
- import-linter: `app.infrastructure.catalog` knows no feature module, and `boto3`/`botocore`/`catalog.s3` are imported
  only by the factory in `app/infrastructure/catalog/__init__.py` (used by `main.py` and the quotation worker). The
  layer contract of the modules is unchanged: `cad` (above `quotations`) holds the catalog job handler.

### Endpoint
`POST /api/v1/products/{product_id}/model` (public, no session; limited per client IP by
`MODEL_RATE_LIMIT_PER_MINUTE`, default 60, answering 429 `RATE_LIMITED`). Like `GET /products*` and `validate-configuration`,
it only returns catalog data. Body `{"configuration": {...}}` (extra fields give 422).
The configuration is validated and normalized with the same service as `validate-configuration`; an invalid one is 422
`VALIDATION_FAILED` with `details[].field = body.configuration.<parameter>`. Response 200:
`{"catalog_version", "glb_url", "poster_url", "expires_at", "parts": [{"name", "label"}]}` with presigned URLs (the PDF is never exposed).
Errors: 404 `MODEL_NOT_AVAILABLE` (no such combination, no model of that template, or catalog disabled); 404 `NOT_FOUND`
for an unknown, inactive or `COMPONENT` product (same as the other product endpoints); 503 `MODEL_SERVICE_UNAVAILABLE`
when the bucket cannot be read. The exported OpenAPI is `openapi/openapi.json` (`uv run python -m scripts.export_openapi`);
copy it to the frontend (`openapi/openapi.json`, then `npm run api:generate`).

### Quotation flow (where it hooks in, and why)
Decision point: the calculation (`quotations/calculation.py`, `_catalog_model`), exactly where it used to enqueue
`GENERATE_CAD_PDF`. It is the only place that knows the product, the normalized configuration and the run, the change is one
branch, and the job type, idempotency key (`cad:<quotation>:<run>`), states and email job stay as they were. No migration
and no new job type.
- Catalog off, or the manifest holds **no model of the product's template** (interior, drones for now): unchanged, the job
  goes to the CAD worker (`worker_type = CAD`).
- The manifest has models of the template but not this combination: the calculation fails with the new quotation
  `failure_reason` **`MODEL_NOT_FOUND`** (permanent, no job is queued, stock is not touched). The frontend maps the code to
  a Spanish message (`marketplace-frontend/src/lib/quotations/failure.ts`); the API never sends prose.
- Templates in `CATALOG_REQUIRED_TEMPLATES` skip the two rules above: no published catalog fails with
  **`CATALOG_NOT_PUBLISHED`**, and a manifest without the template or the combination with `MODEL_NOT_FOUND`.
- A non-retryable catalog error while the manifest is read (`CATALOG_ACCESS_DENIED` for refused credentials,
  `CATALOG_MISCONFIGURED` for a wrong bucket or endpoint, `CATALOG_MANIFEST_INVALID`) fails the quotation at once with
  that code as `failure_reason` and ends the job. Only the retryable `CATALOG_UNAVAILABLE` keeps the backoff.
- Found: `GENERATE_CAD_PDF` is queued with `worker_type = BACKEND` and `source = "catalog"` plus the PDF reference of the
  manifest (version, path, size, SHA-256; versions are immutable). The CAD worker never claims it. The quotation worker runs
  `modules/cad/catalog_flow.py`: it reads the PDF from the bucket (size and SHA-256 verified, `%PDF-` magic, `CAD_MAX_PDF_BYTES`),
  stores it with `storage.store_pdf` (same random `temp_pdf_ref`), then in one transaction moves the quotation
  `GENERATING_CAD` to `GENERATING_PDF` to `SENDING_EMAIL` and queues `SEND_QUOTATION_EMAIL` through the same helper as the
  worker path. The bucket is never read inside a database transaction.
- Retries: network, timeout, 5xx and throttling are retried with the job's backoff (3 attempts, 1 to 10 minutes). A SHA-256 or
  size mismatch, a missing object, refused credentials or a bad PDF end the job at once; the quotation fails with
  `CAD_GENERATION_FAILED` (`jobs.last_error` holds only the fixed code, such as `CATALOG_INTEGRITY`). A job that runs again after
  a crash finds the quotation moved, drops its new copy and succeeds.
- The calculation reads the manifest before its transaction (cached). A bucket outage with nothing cached makes the calculation
  retry (it also affects products without models while the catalog is enabled).
- Catalog turned off with catalog jobs in flight: the BACKEND worker always registers the handler; such a job fails with the
  non-retryable `CATALOG_DISABLED` and the quotation ends in `CAD_GENERATION_FAILED` (nothing stays `PENDING`). Turned on with
  old-flow quotations in flight: their jobs are `worker_type = CAD` and the CAD worker keeps serving them.
- Versions: the quotation PDF stays pinned to the version of its calculation (never changed mid-quotation); the endpoint
  resolves the GLB against the current version and reports it as `catalog_version`. Keep at least the last 3 versions in the
  bucket (contract section 2): deleting the version of a quotation in flight makes its job fail with `CATALOG_OBJECT_NOT_FOUND`.
- A COMMIT that raises in the PDF step has an unknown outcome: the temporary copy is kept (the email job may point at it),
  the job retries, and the hourly cleanup removes an unused copy. Only a failure before the COMMIT deletes the copy.
- Cleanup (`CLEANUP_TEMP_PDF` and the sweep) only deletes temporary copies: files of `CAD_TEMP_DIRECTORY`, or with `TEMP_PDF_STORE=s3`
  objects named `<32 hex>.pdf` directly under `TEMP_PDF_S3_PREFIX` (never under `catalog/`). It never deletes a catalog object.
- With `TEMP_PDF_STORE=s3` the copy is made with `CopyObject` and verified by reading it back (see "Temporary PDF storage"); the catalog key
  then also needs write access to the temporary prefix.
- Quotation `failure_reason` added: `MODEL_NOT_FOUND`.

## 3D catalog domain

`scripts/catalog_domain.py` prints the domain of the three templates with models (`music-box`, `exterior-study`,
`interior-study`: group, ENUM values in order, number of combinations). `tests/fixtures/catalog_domains.json` is a **copy**
of that output, and `tests/test_catalog_domain.py` fails when the two differ. The cad-worker repository keeps the same copy
(`tools/catalog-builder/tests/fixtures/catalog_domains.json`, task T4c) and compares it with what its generators declare.
The two repositories do not read each other, so the copies are kept equal by hand:

1. Change the seed (`scripts/seed.py`: a value, a parameter, a template) and the generator in cad-worker together; the
   contract (`CONTRATO_CATALOGO_3D.md`, section 4) is the tie-breaker when they disagree.
2. In this repo: `uv run python -m scripts.catalog_domain > tests/fixtures/catalog_domains.json`, then
   `uv run pytest tests/test_catalog_domain.py`.
3. Copy that file over `tools/catalog-builder/tests/fixtures/catalog_domains.json` in cad-worker (same keys, same order;
   compare with `diff` or `jq -S . a.json | diff - <(jq -S . b.json)`) and run `check-domain` and its tests there.
4. Open one PR in each repository and merge them together. Rebuild the catalog (cad-worker) before the seed reaches an
   environment, or its quotations fail with `MODEL_NOT_FOUND` (a template with models and a combination without).
5. A new ENUM value also needs an operation or formula that reads it (`p.<parameter>_<option>`), or its price will not
   change: the seed tests quote every combination, but they do not know what the business wants.

## Seed data
```bash
uv run python -m scripts.seed
```
Needs the normal settings (at least `DATABASE_URL`) and an up-to-date schema. Idempotent: rows are upserted
by `code` (products), `(product, name)` (parameters, components) or email (admin), and a second run creates
nothing. Rows not listed in the seed are left alone. The seed runs on every deploy, so it must not undo what the team
decided through the admin API. Field policy:

| Row | Created (row missing) | Refreshed on every run (row exists) | Never touched on an existing row |
|---|---|---|---|
| Product | every field | `product_type`, `inventor_template_id`, `inventor_template_version` (link to the 3D model) | `name`, `description`, `category`, `is_active` |
| Product parameter | every field | `inventor_parameter_name`; option values the seed lists and the row lacks are **appended** to `options` (ENUM) | `display_name`, option labels and order, `default_value`, `min_value`, `max_value`, `step_value`, `unit`, `is_required`, `display_order` |
| Component | every field | `component_product_id`, `quantity_formula` | `is_active` |
| Material, material price, transport rate, pricing parameter (sample data) | every field | nothing (prices and parameters use `ON CONFLICT DO NOTHING`) | everything, stock included |
| Operations and their links (sample data) | every field | follow the seed (see "Seed data: master data") | steps not in the seed |

Retired products are the one exception: `RETIRED_PRODUCT_CODES` always forces `is_active = false`.

To change an **existing** parameter definition (a label, a default, a limit, an option that already exists) either edit
it through the admin API or run `uv run python -m scripts.seed --refresh-parameters`, which resets every field of the
parameters the seed defines to the seed values (it never touches products, and it overwrites hand edits to those
parameters). A new option value in the 3D model needs no flag: it is appended on the next deploy, and the existing
options, labels and the default stay as they are.
- Reference data (every environment): 6 SELLABLE products (template ids `interior-study`, `exterior-study`, `music-box`, `drone-chassis`, version `PLACEHOLDER-1`):
  - `MUEBLE_INTERIOR`: `INTERIOR_DESK_3D` "Escritorio de estudio con silla" (template `interior-study`), ENUM parameters `ancho` ("120", "140", "160" cm), `cajon` (sin, con), `acabado` (roble, nogal, blanco): 18 combinations. Values and Spanish labels come from the generator of the cad-worker repo (`tools/model-generators/interior`).
  - `MUEBLE_EXTERIOR`: `EXTERIOR_TABLE_3D` "Mesa con bancas y sombrilla" (template `exterior-study`), ENUM parameters `forma` (rectangular, hexagonal), `capacidad` ("4", "6", "8"), `sombrilla` (ninguna, abierta, cerrada), `acabado` (madera, acero): 36 combinations
  - `CAJA_MUSICAL`: `MUSIC_BOX_3D` "Caja musical" (template `music-box`), ENUM parameters `diseno` (abanico, floral, llamas, mandala, rombos) and `tamano` (pequeno 110 x 80 x 65 mm, mediano 150 x 110 x 85, grande 200 x 140 x 105): 15 combinations
  - `CHASIS_DRON`: `DRONE_CHASSIS`, `DRONE_CHASSIS_LIGHT`, `DRONE_CHASSIS_HEAVY`
  18 parameters across the sellable products and no component products. The option values of the three 3D products are strings and exactly those of the 3D catalog manifest (`CONTRATO_CATALOGO_3D.md`, section 4). The data model is described in [docs/modelo-de-datos.md](docs/modelo-de-datos.md).
- **Retired products**: `RETIRED_PRODUCT_CODES` in `scripts/seed.py` (`INTERIOR_STUDY`, `INTERIOR_COMPACT`, `INTERIOR_WIDE`, `TABLE`, `CHAIR`, `EXTERIOR_STUDY`, `EXTERIOR_PERGOLA`, `EXTERIOR_GAZEBO`, `MUSIC_BOX_SMALL`, `MUSIC_BOX`, `MUSIC_BOX_LARGE`). The table and chair example no longer exists in the seed; tests that need a product made of components build it in `tests/legacy_interior.py`. Every run sets `is_active = false` on them (the only case where the seed overwrites `is_active`) when they exist (never deletes: quotations may reference them), so the public catalog no longer lists them. Idempotent.
- `uv run python -m scripts.catalog_domain` prints, as JSON, the group, the parameter values and the number of combinations of each template with 3D models (`music-box`: 15, `exterior-study`: 36, `interior-study`: 18), computed from the seed definitions without a database. See "3D catalog domain" below.
- Sample data (only when `APP_ENV` is `development` or `test`): an `ADMIN` user from `SEED_ADMIN_EMAIL` and `SEED_ADMIN_PASSWORD` when both are set (password at least 12 characters, not `replace_me`). An existing account with that email is never modified. No customer is created.
- **Every catalog value is PLACEHOLDER** (marked in descriptions, display names and option labels). Replace it with real data before real use. Materials, prices, operations and transport rates are PLACEHOLDER sample data too, see "Seed data: master data" below.

## Planning engine

Task B4. Pure domain code in `app/modules/production/domain/` (no database, HTTP or `float`), plus a
read-only adapter `app/modules/production/repository.py` that loads the domain structures from the
tables. Specification: `docs/phase1/02-bom-operations-dag.md`, `docs/phase2/01-requirements-and-pricing.md`
and `docs/phase2/02-scheduling-engine.md` of the platform repository. The quotation worker calls it (task B5, see "Quotation workflow and job queue").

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
   `UNKNOWN_IDENTIFIER` (no constants exist). ENUM options are booleans, see "ENUM options in formulas". Booleans count 1 and 0 in arithmetic. `and`, `or`, `not`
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

### ENUM options in formulas

A formula cannot read an ENUM parameter as a value (`p.sombrilla` is `UNKNOWN_IDENTIFIER`), but it can read each of its
options as a boolean named `p.<parameter>_<option>`: true for the option the customer chose, false for the others. A
boolean counts as 1 or 0 in arithmetic, so these are valid:

```text
quantity   4 * p.capacidad_4 + 6 * p.capacidad_6 + 8 * p.capacidad_8      people from the chosen capacity
quantity   2 + 3 * (1 - p.sombrilla_ninguna)                              3 more only when there is an umbrella
condition  not p.sombrilla_ninguna                                        the step exists only with an umbrella
condition  p.diseno_llamas or p.diseno_mandala                            detailed engraving
```

**Transformation of the option text** (`formula.option_identifier`, `enum_flag_name`): every character outside
`A-Z a-z 0-9 _` becomes `_`, case is kept, and the parameter name goes in front. The parser reads identifiers as
`[A-Za-z_][A-Za-z0-9_]*` (ASCII only) and `p.` must be followed by one of them, so:

| Option value | Name in a formula |
|---|---|
| `"4"` in `capacidad` | `p.capacidad_4` (a leading digit is fine: the parameter name comes first) |
| `"sin-cajon"` in `tipo` | `p.tipo_sin_cajon` |
| `"rojo claro"` in `color` | `p.color_rojo_claro` |
| `"sí"` in `color` | `p.color_s_` (non-ASCII characters also become `_`) |
| `"and"` in `op` | `p.op_and` (never a keyword, because of the prefix) |

**Collisions.** Two different sources can give the same name: `"a-b"` and `"a_b"` in one parameter; `x` with option
`y_z` and `x_y` with option `z`; an option and a plain numeric or boolean parameter (`capacidad` with `"4"` and a
BOOLEAN called `capacidad_4`). The same code (`formula.find_flag_collisions`) detects them in three places and refuses the
write, so a flag can never silently take another value:

- Creating or changing an ENUM parameter in the admin panel: options of the same parameter that give the same name are
  `422 VALIDATION_FAILED` on `body.options` (`app/modules/admin/products.py`).
- Creating or changing a parameter of a SELLABLE product: any collision among all its parameters is
  `422 INVALID_PRODUCT_STRUCTURE` with detail field `ENUM_FLAG_COLLISION` (`structure_check`). It also runs in every
  production write, before the formulas are checked.
- Calculation (`quotations/calculation.py`, `formula_parameters`): a collision that reached the database anyway fails the
  quotation with `PLANNING_DATA_INVALID` instead of overwriting a value, but only when a formula of the product reads the
  colliding name. The check uses the names of every parameter definition (as the structural validation does), not only the
  values received.

**Where the booleans come from.** `calculation.formula_parameters(definitions, normalized)` builds the values for a
quotation: numbers and booleans by name plus one boolean per option of every ENUM (all false when an optional ENUM was left
out). `structure_check.formula_parameter_names(rows)` gives the names the static rule V8 accepts (`p.sombrilla` is not one, a
mistyped option is `unknown parameter 'p.sombrilla_nada'`), and `evaluation_parameters` the values of the test evaluation
(the default option, else the first). The test evaluation checks one configuration, not every combination: the seed tests
quote all of them. Deleting an ENUM parameter is `409 PARAMETER_IN_USE` while an active formula or condition reads any of its
options, and removing or renaming an option that a formula reads is refused by the same structure check.

## Quotation workflow and job queue

Task B5. Customers request a quotation, a worker calculates it, and the result waits for the CAD
step (a later task). Specification: `docs/phase3/01-backend-architecture.md`,
`docs/phase3/04-reliability-and-security-policy.md`, `docs/phase2/01-requirements-and-pricing.md`,
`docs/phase1/03-quotations-orders-jobs.md` and `docs/phase1/04-state-machines.md` of the platform repository.

### Endpoints (prefix `/api/v1`, any authenticated user)

| Endpoint | Notes |
|---|---|
| `POST /quotations` | Body `{product_id, configuration, destination}`. Unknown fields (price, quantity, status, schedule, ...) give 422, also inside `destination`. Returns **202** with `{id, status, progress_step, failure_reason, expires_at, updated_at}`. The quotation (`PENDING`) and its `CALCULATE_QUOTATION` job are inserted in one transaction. `validity_days`, `currency` and `expires_at` come from `QUOTATION_VALIDITY_DAYS` and `DEFAULT_CURRENCY` at creation. Optional `Idempotency-Key` header (below). A product that is unknown, inactive or not `SELLABLE` gives 404. |
| `GET /quotations` | Own quotations, newest first. Query `page` (default 1), `page_size` (default 20, 1 to 100), `status`. Returns `{items, page, page_size, total}`. |
| `GET /quotations/{id}` | Detail as in the OpenAPI draft: `product`, `status`, `configuration`, `total_price {amount, currency}`, `price_breakdown [{label, amount}]`, `stage_durations`, `estimate_status`, `estimated_delivery_date`, `estimate_disclaimer`, `created_at`, `expires_at`, `order_id` (`null` until the quotation is confirmed). Snapshots, job payloads and the destination are not returned. |
| `GET /quotations/{id}/status` | Same shape as the 202 response. |

Ownership is part of the repository query (`WHERE user_id = :current_user`). A foreign id and an unknown
id both give the same 404 `NOT_FOUND`; admins see no other user's quotation through these endpoints.
Money is a decimal string with 2 decimals; durations are canonical decimal strings (`"5"`, `"0"`).
`price_breakdown` shows every line of the pricing snapshot rounded to 2 decimals for display only; the
total is rounded once from the unrounded lines, so displayed lines can differ from it by a cent.
Which lines customers should see is a business question (see open questions).

`destination`: `country_code` (`^[A-Z]{2}$`), optional `region_code` (1 to 20 characters), `city` (max 120),
`postal_code` (max 20), `address_line` (max 200); text is trimmed and may not be empty. Configuration errors come
back as 422 `VALIDATION_FAILED` with one detail per parameter: `field` `body.configuration.<parameter>`,
`issue` `"<CODE>: <message>"` (codes of the catalog section).

`failure_reason` carries a stable code, not prose: `MATERIAL_PRICE_MISSING`, `INVALID_FORMULA`,
`INVALID_PRODUCT_STRUCTURE`, `PLANNING_DATA_INVALID`, `CURRENCY_MISMATCH`, `DURATION_UNKNOWN`,
`CAD_MAPPING_INVALID`, `ESTIMATE_UNAVAILABLE` (status `REQUIRES_REVIEW`), `CALCULATION_FAILED`, and the 3D catalog codes `MODEL_NOT_FOUND`, `CATALOG_NOT_PUBLISHED`, `CATALOG_ACCESS_DENIED`, `CATALOG_MISCONFIGURED` and `CATALOG_MANIFEST_INVALID`
(transient errors that used up their retries). The frontend maps the codes to text.
`progress_step`: `PENDING` 1, `CALCULATING` and `REQUIRES_REVIEW` 2, `GENERATING_CAD` 3, `GENERATING_PDF` 4,
`SENDING_EMAIL` 5, `SENT`, `ACCEPTED` and `EXPIRED` 6, `FAILED` null.

**Idempotency-Key (decision, no schema change).** A table for client keys does not exist and the
snapshots are immutable, so the key is stored in the payload of the first calculation job as
`client_idempotency_key`. A repeated request finds a quotation of the same user, created within the last
24 hours, with the same product, normalized configuration and destination, whose job `calc:{id}:1` carries
the same key, and returns it (202, same body shape). A per-key PostgreSQL advisory lock makes concurrent
duplicates create one quotation. The same key with a different body creates a new quotation (it is not a
conflict). Keys are 1 to 200 printable characters (else 422) and are scoped to the user.

### Job queue (`app/infrastructure/job_queue/`)

| Piece | Behavior |
|---|---|
| `enqueue(session, ...)` | Runs in the caller's transaction (outbox). Unique `idempotency_key`: a second enqueue returns the existing job (`created=False`) and changes nothing. `max_attempts` comes from the retry table. |
| `claim_next(...)` | One `PENDING` job of the worker's `worker_type` and supported job types with `available_at <= now`, oldest first, `FOR UPDATE SKIP LOCKED`. Sets `PROCESSING`, `attempts + 1`, `locked_at`, `locked_by` and commits at once. The handler runs outside that transaction. |
| `mark_succeeded` / `mark_failed` | New transaction after the work. They act only while the job is still `PROCESSING`, locked by the same worker with the same attempt number; a worker whose job was recovered cannot overwrite the new run (`LOST`). |
| Failures | Retryable: `PENDING` again with `available_at = now + min(cap, base * 2^(attempt-1))` plus 0 to 10 percent jitter. Attempts used up: `DEAD`. `NonRetryableJobError`: `FAILED` at once. An optional hook runs in the same transaction when a job becomes final, and updates the parent row. |
| `recover_stuck` | `PROCESSING` jobs with `locked_at` older than the lock timeout go back to `PENDING` (lock cleared) or to `DEAD` when attempts are used up. Lock timeout per worker type: `JOB_LOCK_TIMEOUT_SECONDS` (default 600) for `BACKEND` jobs, `CAD_JOB_LOCK_TIMEOUT_SECONDS` (default 1800) for `CAD` jobs. The quotation worker runs both recoveries. |
| Time | Every function takes `now` (the workers take a `clock`), nothing sleeps in tests. |

Retry settings per job type (`policy.py`, from the policy document): `CALCULATE_QUOTATION` 3 attempts, 30 s base,
5 min cap; `GENERATE_CAD_PDF` 3, 1 min, 10 min; `SEND_QUOTATION_EMAIL` and `SEND_ORDER_CONFIRMATION_EMAIL`
6, 1 min, 1 h; `CLEANUP_TEMP_PDF` 5, 5 min, 1 h; `EXPIRE_QUOTATIONS` 1 attempt (the document says "n/a, scheduled
every 5 min": the next scheduled run is the retry). `last_error` holds only safe text (an exception class name, or the
safe message of a data error), never SQL or customer data.

### Worker (`app/workers/quotation_worker.py`)

```bash
uv run python -m app.workers.quotation_worker
```

Needs the normal settings. Several processes can run side by side. Job types: `CALCULATE_QUOTATION`,
`EXPIRE_QUOTATIONS` and `CLEANUP_TEMP_PDF` (real handler of task B6, see "CAD coordination"; more handlers through
`QuotationWorker.register(job_type, handler, on_final=None)`). Each loop: enqueue the expiry job when the
current 5-minute bucket is new (key `expire:{epoch // 300}`, so any number of workers queue it once), enqueue the hourly
orphan sweep of the temporary PDF directory (`CLEANUP_TEMP_PDF`, payload `{"sweep": true}`, key `cleanup-sweep:{epoch // 3600}`),
recover stuck jobs every 30 seconds (`BACKEND` jobs with `JOB_LOCK_TIMEOUT_SECONDS`, `CAD` jobs with `CAD_JOB_LOCK_TIMEOUT_SECONDS`;
a CAD job out of attempts becomes `DEAD` and fails its quotation with `CAD_GENERATION_FAILED`), claim and run one job, and wait `WORKER_POLL_INTERVAL_SECONDS` (default 2) only when no job
was due. SIGTERM and SIGINT stop it after the current job (exit code 0). Settings: `WORKER_POLL_INTERVAL_SECONDS`,
`JOB_LOCK_TIMEOUT_SECONDS` (see `.env.example`). `EXPIRE_QUOTATIONS` moves `SENT` and `SENDING_EMAIL` quotations past
`expires_at` to `EXPIRED` through the state machine (revoking confirmation tokens comes with the orders task).

### Calculation (`CALCULATE_QUOTATION`, `app/modules/quotations/calculation.py`)

1. Short transaction: `PENDING` (or `REQUIRES_REVIEW`) becomes `CALCULATING`. A rerun after a crash finds `CALCULATING`
   and continues. Any other status means the work is done: the handler returns `SKIPPED`.
2. One `REPEATABLE READ` transaction (one consistent view of master data): load the configuration and master data,
   `plan_quotation`, pricing, then write the `quotation_materials` rows, `pricing_snapshot`,
   `production_schedule_snapshot`, `assumptions_snapshot`, the five stage durations, `estimated_total_duration`,
   `estimate_status`, `estimated_delivery_date` and `total_price`, move the status to `GENERATING_CAD` and enqueue
   `GENERATE_CAD_PDF` (worker type `CAD`, key `cad:{quotation_id}:{run}`, payload per `cad-job.schema.json`). All
   snapshot columns are written in the same UPDATE that changes the status, never later (the database trigger forbids it).
3. Inputs: transport duration and price from `transport_rates` (the exact region row, else the country default row
   with `region_code` NULL; inactive rows do not exist; a region row wins even with an unknown duration), material
   prices as the latest `material_prices` row with `effective_from <= now`, pricing parameters as the latest row per key,
   optional fallbacks from `fallback_duration_days.PROCUREMENT` and `fallback_duration_days.TRANSPORTATION`, the
   calendar from `WORKING_DAYS` (no holidays source exists yet). "Now" is the worker's clock and the calculation date is
   its UTC date.
4. Materials with a required quantity of 0 get no `quotation_materials` row. Quantities are rounded half up to 4 decimals
   (the column scale) before pricing, so the stored rows, the snapshot and the total agree.
5. A calculation never writes to `materials` (`on_hand_quantity` and `reserved_quantity` stay as they are).

Failure paths: data errors (formula, DAG validation `V1` to `V8`, missing material price, currency mismatch, unusable CAD
mapping, missing product) roll the transaction back, set `FAILED` with the code in `failure_reason` in a separate
transaction and fail the job without retry. An unavailable estimate without fallback sets `REQUIRES_REVIEW` with
`estimate_status = UNAVAILABLE`, the schedule and assumptions snapshots (including the lower bound, labeled as such) and no price. Database and unexpected
errors are retried with backoff; when the attempts are used up the job is `DEAD` and the quotation `FAILED` with
`CALCULATION_FAILED`. The state machine has no `PENDING -> FAILED` edge, so a quotation that never reached
`CALCULATING` passes through it before failing.

State machine: `app/modules/quotations/state_machine.py` holds the transition table of the document and raises
`IllegalTransitionError`. Every status change of this task goes through `transition`.

### Pricing (`app/modules/quotations/pricing.py`, pure `Decimal` code)

Lines: `MATERIALS` (required quantity x unit price, regardless of stock), `MANUFACTURING`, `ASSEMBLY`, `PACKAGING`
(sum of the operation durations of that type on the schedule x `labor_rate_per_day.<TYPE>`), `TRANSPORT`
(`transport_rates.price`), `OVERHEAD`, `MARGIN`, `TAX`.

**Order chosen (a PROPOSAL pending business confirmation A-03):**
`subtotal` = the five cost lines. `overhead = subtotal x overhead_percent / 100` and
`margin = subtotal x margin_percent / 100`, both on the subtotal and added (they do not compound).
`tax = (subtotal + overhead + margin) x tax_percent / 100`. `total = subtotal + overhead + margin + tax`, rounded
**once**, half up, to 2 decimals. Worked check: 248.60 with the placeholder rates, and 279.68 with `margin_percent = 12.5`
(`248.60 x 1.125 = 279.675`). Only `pricing.py` changes if the business decides differently.

A missing or zero pricing parameter counts as 0 and sets `pricing_configured = false` in the snapshot (also a missing
transport price, listed as `transport_price` under `unconfigured`). A missing material price fails the calculation with
`MATERIAL_PRICE_MISSING` (never treated as 0). The snapshot stores the lines, every parameter value with its
`effective_from`, every material price used, labor days and rates, currency, rounding rule and `pricing-v1-proposal`.

## CAD coordination (task B6)

The CAD worker (mock or real Inventor, task C1) talks to the backend through the internal HTTP API, not through the
database. Specification: `docs/phase3/03-cad-and-email-contracts.md` and `docs/phase3/04-reliability-and-security-policy.md`.
Code: `app/modules/cad/` (`api.py`, `service.py`, `storage.py` (re-export), `cleanup.py`, `contract.py`, `contract/*.schema.json`).

### Access

- Prefix `/api/v1/internal/cad`. Only the bearer credential `CAD_WORKER_API_KEY` is accepted (dependency `require_cad_worker`,
  compared with `hmac.compare_digest` on SHA-256 digests). A missing or wrong value, and any browser JWT, give 401
  `INVALID_WORKER_CREDENTIAL`. The credential is also checked before the request body is read, so an unauthenticated client
  cannot make the server parse an upload. The key is never logged or echoed.
- `INTERNAL_API_ENABLED=false` or `CAD_WORKER_ENABLED=false` removes the routes (404, not in `/openapi.json`). The default is `true`
  in every environment: the credential is the protection, restrict `/api/v1/internal/` by network at the reverse proxy as well.

### Endpoints

| Endpoint | Behavior |
|---|---|
| `POST /jobs/claim` | Body `{worker_id, supported_contract_versions: ["1.0", ...]}` (unknown fields give 422). 200 with the stored `cad-job` payload, or 204. Claims the oldest due `GENERATE_CAD_PDF` job (`worker_type` CAD, `FOR UPDATE SKIP LOCKED`) whose `contract_version` has the same MAJOR as one of the worker's versions. |
| `POST /jobs/{job_id}/heartbeat` | Body `{worker_id}`. Sets `locked_at` to now while the job is `PROCESSING` and locked by that worker. 200 `{job_id, lock_expires_at}`. Another worker, or a job that is not `PROCESSING`: 409 `CAD_LOCK_NOT_HELD`. Unknown job (or not a CAD job): 404. |
| `POST /jobs/{job_id}/result` | `multipart/form-data`: text part `result` (JSON of `cad-result.schema.json`) and file part `pdf` (required when `success` is true, forbidden otherwise). 200 `{job_id, job_status, status}` where `status` is `RECORDED` or `DUPLICATE`. |

Claim order (decision): the job claim and the quotation transition `GENERATING_CAD` to `GENERATING_PDF` happen in ONE transaction
(`claim_in_session` in the queue module). If the quotation step fails, the claim rolls back and the job stays `PENDING`, so no
worker holds a job it was never told about. A requeued job (retryable failure, lock timeout) finds the quotation already in
`GENERATING_PDF`, which is accepted. The stored payload is validated against `cad-job.schema.json` before it is returned (it must
also carry the job's own id and quotation id). An invalid payload fails the job without retry and the quotation with
`CAD_PAYLOAD_INVALID`, then the next job is tried. A job whose quotation is not waiting for CAD output (for example `EXPIRED`) is
failed and skipped; the quotation is left alone.

Contract negotiation: the MAJOR of the job's `contract_version` must match one of `supported_contract_versions` (minor numbers may
differ). The filter is part of the claim query, so a job with an unsupported MAJOR stays `PENDING` and does not block compatible jobs behind
it. If only such jobs are waiting the answer is 204 and a warning is logged (`cad jobs wait but none has a contract version this worker supports`).

### Result handling

Order of the checks: credential, path and result JSON (422 `VALIDATION_FAILED`, details name the field and the violated rule, never the value),
`result.job_id` equals the path id (422), `pdf` part present exactly when `success` is true (422), job exists and is a CAD job (404 `NOT_FOUND`),
job state (below), then for a success the PDF: more than `CAD_MAX_PDF_BYTES` gives 413 `CAD_PDF_TOO_LARGE`; declared `size_bytes` or `sha256`
different from the upload, or bytes that do not start with `%PDF-`, give 422 `CAD_PDF_INVALID`.

The result endpoint has no `worker_id`, so the claim is identified by the job id: the job must be `PROCESSING`. (A different
`metadata.worker_id` than the claim's only logs a warning.) A result for a `PENDING` job gives 409 `CAD_JOB_NOT_CLAIMED`.

| Result | Effect |
|---|---|
| Success | The PDF is written first (below). Then ONE transaction: job `SUCCEEDED` with `result {temp_pdf_ref, pdf_sha256, size_bytes, pdf_retention_until}`, quotation `GENERATING_PDF` to `SENDING_EMAIL`, and `SEND_QUOTATION_EMAIL` queued (`BACKEND`, key `email:{quotation_id}:{run}` with `run` from the CAD job key, payload validated against `send-quotation-email-job.schema.json`, `pdf_retention_until` = now + `CAD_PDF_RETENTION_HOURS`). If the transaction fails, the file is deleted again. If the quotation is no longer `GENERATING_PDF`: job `FAILED`, file deleted, 409 `CAD_QUOTATION_STATE_INVALID`. |
| Failure, `retryable: true` | `mark_failed(retryable=True)`: job back to `PENDING` with backoff (1 min base, 10 min cap, doubling, plus 0 to 10 percent jitter). After the third attempt the job is `DEAD` and the quotation `FAILED` with `CAD_GENERATION_FAILED`. |
| Failure, `retryable: false` | Job `FAILED` and quotation `FAILED` with `failure_reason` `CAD_<category>` (for example `CAD_INVALID_GEOMETRY`). The category is a fixed enum of the schema. |

`error.message` is stored only in the job's `last_error` (as `<category>: <message>`, control characters replaced by spaces, at most 1000
characters). It never reaches `quotations.failure_reason` or any customer endpoint.

Idempotency (key: job id):

| Situation | Answer |
|---|---|
| Same success again for a `SUCCEEDED` job (same `pdf.sha256`) | 200 `DUPLICATE`, no second file, no second email job |
| Same failure again (same category and `retryable`) for a final job, or for a job waiting for its next attempt | 200 `DUPLICATE` |
| Any other result for a finished job (success vs failure, other hash or category) | 409 `CAD_RESULT_CONFLICT` |
| Failure repeated for a `PENDING` job that was NOT a recorded retry of that attempt | 409 `CAD_JOB_NOT_CLAIMED` |
| Concurrent identical uploads | One transaction wins (row lock), the others delete their file and answer `DUPLICATE` |

Limit: a duplicate failure of attempt 1 that arrives AFTER attempt 2 was claimed cannot be told apart from a result of attempt 2 (the
result has no attempt number); it would be applied to attempt 2. Workers should not resend a result after a successful 200.

### Temporary PDF storage (`app/infrastructure/pdf_store/`)
The PDF waits here between the CAD worker (or the catalog copy) and the email worker, the signed download and the cleanup. All users go
through one port, `TempPdfStore` (`put`, `read`, `delete`, `sweep`, `is_valid_ref`), chosen by `TEMP_PDF_STORE`:

| `TEMP_PDF_STORE` | Where the PDF lives | Services |
|---|---|---|
| `directory` (default) | `CAD_TEMP_DIRECTORY` | The backend, the quotation worker and the email worker must share that directory (the `cad-temp` volume of Docker Compose) |
| `s3` | `TEMP_PDF_S3_PREFIX` (default `tmp/`) of the private bucket | **No shared disk.** Backend and workers can be separate services (Railway) that only share the bucket |

`directory` is unchanged. The code that was in `app/modules/cad/storage.py` now lives in `app/infrastructure/pdf_store/directory.py`
(`storage.py` re-exports it). Modules depend on the port; only the entry points (`app/main.py`, both workers) call `build_pdf_store(settings)`.

#### The S3 store (`TEMP_PDF_STORE=s3`)
- **Settings.** Needs all five `S3_*` values (the startup error names each missing variable, never a value). The bucket is `S3_BUCKET`, or
  `TEMP_PDF_S3_BUCKET` when set (same endpoint and key; useful to keep scratch files out of the catalog bucket). `TEMP_PDF_S3_PREFIX` must end
  with `/`, may use letters, digits, `.`, `_`, `-` and `/`, and may not be inside `catalog/`. `CATALOG_ENABLED` is independent: a deployment may
  use the S3 store without the catalog. `.env.example` lists the three new variables.
- **Names and references.** The object key is `<prefix><secrets.token_hex(16)>.pdf`, generated here. A reference is checked against
  `^[a-f0-9]{32}\.pdf$` before every read or delete, so `../x`, a path, a wildcard or another object's key never reaches the bucket.
- **Atomic write.** One `PutObject` (or one `CopyObject`): S3 shows an object only when it is complete, so a reader never sees a partial PDF. No
  temporary names exist. The object carries `Content-Type: application/pdf` and a `sha256` metadata entry; no ACL is ever sent.
- **Read.** At most `CAD_MAX_PDF_BYTES + 1` bytes; a larger object, or one whose SHA-256 differs from the recorded one, reads as missing.
  `NoSuchKey` is `None`. The email worker still verifies the job's own `pdf_sha256` as before. Any other S3 error raises a
  `PdfStoreError` (see below) instead of looking like a missing PDF: an outage retries the email job, it does not fail the quotation.
- **Delete.** Idempotent (`False` when the object was not there; the store lists the exact key first, because `DeleteObject` succeeds for a missing key).
- **Orphan sweep.** `LastModified` against `CAD_PDF_RETENTION_HOURS`. Lists only the prefix, paginated (`ContinuationToken`, up to 1,000 keys per
  page), and considers only names that match the reference pattern directly under the prefix. Nested keys, other names and everything outside
  the prefix (the catalog included) are ignored.
- **Catalog copy.** The catalog flow asks the store to copy the manifest's PDF with `CopyObject` (inside the provider, `MetadataDirective=REPLACE`
  so the copy carries its own content type and hash), then reads the copy back and verifies size, SHA-256 and the `%PDF-` magic bytes before the
  reference exists. A copy that fails the check is deleted and the job fails without retry (`CATALOG_INTEGRITY`). If the server cannot copy
  (`NotImplemented`, `InvalidRequest`, `InvalidArgument`, HTTP 501) the object is downloaded, verified and uploaded instead. The store only
  reads sources whose path starts with `catalog/` and has no `..` or empty segment. The original is never modified or deleted.
  With `directory` the flow is as before (read from the bucket, verify, write to the directory).
- **Errors** (fixed messages, never provider text, keys, URLs or bucket names; the classifier is the catalog's): `TEMP_PDF_UNAVAILABLE`
  (network, timeout, 5xx, throttling: retryable), `TEMP_PDF_ACCESS_DENIED` (refused key or a key that cannot write: not retryable) and
  `TEMP_PDF_MISCONFIGURED` (`NoSuchBucket` or another 404 that is not `NoSuchKey`: not retryable). A catalog job ends in `CAD_GENERATION_FAILED`
  with that code in `jobs.last_error` after a non-retryable one; a retryable one keeps the job backoff. The CAD upload and the signed download
  answer 503 with the same code. An S3 outage while the email worker reads the PDF retries the job; a non-retryable store error fails the
  quotation with `EMAIL_PDF_MISSING`. boto3 and botocore log at WARNING, so no request URL reaches a log.
- **Privacy.** The PDFs hold the customer's configuration. The bucket must be private (the MinIO test checks that anonymous reads get 403). No
  public or presigned URL is ever produced for these objects. The signed download link points at this backend, which reads the object and
  returns the bytes; the client never gets a bucket URL.
- **Permissions.** Unlike the catalog (read-only), the key of the backend and of both workers needs `PutObject`, `GetObject`, `DeleteObject`,
  `ListBucket` on the prefix and `CopyObject` (read on `catalog/`, write on the temporary prefix). A read-only key makes every quotation
  fail with `TEMP_PDF_ACCESS_DENIED`.
- **Cost.** Per quotation: 1 copy (or put), 1 read-back (catalog path only), 1 read by the email worker, 1 list and 1 delete (cleanup), plus one
  list per hour for the sweep (more pages only above 1,000 temporary objects). A download link adds one read per click. Add a bucket
  lifecycle rule that expires `tmp/` after 2 days as a second safety net.
- **Import contract.** `app.infrastructure.pdf_store` joins `app.infrastructure.catalog` in "Infrastructure packages know no feature module",
  and `app.infrastructure.pdf_store.s3` joins `app.infrastructure.catalog.s3` in the S3 contract (neither `app.core`, `app.modules`, the job
  queue nor the email package may import them or boto3).
- **Tests.** `tests/pdf_store/` (fake S3 client, no network, with PostgreSQL for the flow tests) and `tests/integration/test_minio_pdf_store.py`
  (real MinIO, marked `integration`, excluded by default: `uv run pytest -m integration tests/integration`, see the module docstring for the `docker run`).

#### Deploying without a shared disk (Railway)
Set `TEMP_PDF_STORE=s3`, `TEMP_PDF_S3_PREFIX=tmp/` and the five `S3_*` values on the backend, the `quotation_worker` and the `email_worker`.
`CAD_TEMP_DIRECTORY` and the `cad-temp` volume are then not used and nothing needs mounting. The three services must point at the same bucket and prefix.

#### The directory store (`TEMP_PDF_STORE=directory`, `app/infrastructure/pdf_store/directory.py`)

- Directory `CAD_TEMP_DIRECTORY` (created with mode 0700 when missing). Never served over HTTP, never in a public path.
- `store_pdf(directory, content)` returns the reference: `secrets.token_hex(16)` + `.pdf`, matching `^[a-f0-9]{32}\.pdf$`. File mode 0600 (set
  with `fchmod`, so a permissive umask does not matter). The bytes go to a hidden `.<hex>.tmp` file (created with `O_EXCL | O_NOFOLLOW`),
  are flushed and then moved with `os.replace`, so a reader never sees a partial file. Nothing from the request (job id, multipart file name,
  result fields) is used in a name or path.
- `delete_pdf(directory, ref)`: validates the reference first (a bad one raises `ValueError`), removes regular files only, a missing file is `False`.
  `cleanup_orphans(directory, older_than)`: removes regular files that match the pattern and whose modification time is before `older_than`
  (plus hidden `.<hex>.tmp` leftovers of an interrupted write); symbolic links, directories and every other name are ignored, links are never followed.
- Upload size: `CAD_MAX_PDF_BYTES` is enforced while reading the file part. The ASGI server and the multipart parser still receive the body first
  (Starlette spools large uploads to disk), so also set a request body limit at the reverse proxy for `/api/v1/internal/`.

`CLEANUP_TEMP_PDF` (`app/modules/cad/cleanup.py`, registered in the quotation worker): payload `{"temp_pdf_ref": "<ref>"}` deletes that file (a
missing file is success, so a repeat is harmless; a reference that does not match the pattern fails the job without retry and is never used as a
path). Payload `{"sweep": true}` removes files older than `CAD_PDF_RETENTION_HOURS` whatever the job states, and the worker queues it once per hour.
The email worker (B7, see "Email") enqueues the per-file job after the provider accepted the message.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `INTERNAL_API_ENABLED` | `true` | `false` hides `/api/v1/internal/cad/*` (404) |
| `CAD_WORKER_ENABLED` | `true` | `false` also hides the internal routes |
| `CAD_WORKER_API_KEY` | required | Worker bearer credential (at least 32 characters and not `replace_me` in production) |
| `CAD_JOB_LOCK_TIMEOUT_SECONDS` | `1800` | A `PROCESSING` CAD job without heartbeat longer than this returns to `PENDING` |
| `CAD_MAX_PDF_BYTES` | `10485760` | Largest accepted PDF (413 above) |
| `TEMP_PDF_STORE` | `directory` | `directory` or `s3` (see "Temporary PDF storage"). `s3` makes the five `S3_*` values required |
| `TEMP_PDF_S3_PREFIX` | `tmp/` | Key prefix of the temporary PDFs with `s3` (ends with `/`, never inside `catalog/`) |
| `TEMP_PDF_S3_BUCKET` | empty | Optional separate bucket for the temporary PDFs (same endpoint and key); empty uses `S3_BUCKET` |
| `CAD_TEMP_DIRECTORY` | `/var/lib/marketplace/tmp` | Where PDFs are stored with `TEMP_PDF_STORE=directory` |
| `CAD_PDF_RETENTION_HOURS` | `24` | `pdf_retention_until` of the email job and the age limit of the sweep |
| `CAD_CONTRACT_VERSION` | `1.0` | Version written into new CAD job payloads (`MAJOR.MINOR`) |

### Error codes added by this task

`INVALID_WORKER_CREDENTIAL` (401), `CAD_LOCK_NOT_HELD` (409), `CAD_JOB_NOT_CLAIMED` (409), `CAD_RESULT_CONFLICT` (409), `CAD_QUOTATION_STATE_INVALID` (409),
`CAD_PDF_INVALID` (422), `CAD_PDF_TOO_LARGE` (413). Result documents that break the schema use the standard `VALIDATION_FAILED` (422).
Quotation `failure_reason` codes: `CAD_PAYLOAD_INVALID`, `CAD_GENERATION_FAILED` and `CAD_<category>` with `UNKNOWN_TEMPLATE`, `INVALID_PARAMETER`,
`MODEL_REBUILD_FAILED`, `INVALID_GEOMETRY`, `DRAWING_UPDATE_FAILED`, `EXPORT_FAILED`, `INVENTOR_UNAVAILABLE`, `TIMEOUT`, `INTERNAL`.

Dependencies added to the runtime set: `python-multipart` (form and file parsing) and `jsonschema` (contract validation, moved from the dev group).

## Email (task B7, providers and Spanish templates added later)

Specification: `docs/phase3/03-cad-and-email-contracts.md` (section 4), `docs/adr/0002-email-sender-interface.md`, `docs/phase2/03-confirmation-and-reservation.md`.

### Architecture

| Part | Where |
|---|---|
| `EmailSender` protocol, `EmailMessage`, `Attachment`, `SendResult`, `SmtpEmailSender`, `FakeEmailSender` | `app/infrastructure/email/` |
| Quotation handler (`SEND_QUOTATION_EMAIL`), order confirmation handler (`SEND_ORDER_CONFIRMATION_EMAIL`), rendering, Jinja2 templates (`templates/*.j2`, HTML autoescaped, plain text variant), `email_logs` access | `app/modules/notifications/` |
| Confirmation tokens (`tokens.py`, table `confirmation_tokens`) | `app/modules/orders/` |
| HMAC signing of download links | `app/core/signed_links.py` |
| Download endpoint | `app/modules/cad/download_api.py`, `download.py` |
| Worker process | `app/workers/email_worker.py` |

No schema change. Business code depends on the `EmailSender` protocol only; tests use `FakeEmailSender`, development uses `SmtpEmailSender` against Mailpit.

`SmtpEmailSender` uses `smtplib`: STARTTLS when `EMAIL_USE_STARTTLS=true`, login only when `EMAIL_USERNAME` is set, `EMAIL_TIMEOUT_SECONDS` on every socket operation. It never raises for a delivery problem and returns a `SendResult` instead. Retryable: timeouts, connection errors, disconnects, TLS errors, SMTP 4xx. Permanent: SMTP 5xx (also a 5xx greeting or a failed login), refused recipients, an invalid address or a header that cannot be built. The password is never logged and error text carries the exception class and SMTP code only.

### Worker

```bash
uv run python -m app.workers.email_worker
```

It polls like the quotation worker (`WORKER_POLL_INTERVAL_SECONDS`), claims only `SEND_QUOTATION_EMAIL` and `SEND_ORDER_CONFIRMATION_EMAIL` (`worker_type` BACKEND) and stops after the current job on SIGTERM or SIGINT. The quotation worker never claims those two types, and the email worker never claims the others. Recovery of jobs stuck in `PROCESSING` is limited to the types of each worker, so the final hooks of one worker never act on the jobs of the other. `CLEANUP_TEMP_PDF` jobs run in the quotation worker, so both workers must run in production.

### `SEND_QUOTATION_EMAIL`

1. `SENT`, `ACCEPTED`, `EXPIRED`, `FAILED`: succeed, send nothing. Any status other than `SENDING_EMAIL`: non-retryable error, nothing sent.
2. `expires_at` passed: quotation `EXPIRED` (state machine), live token revoked, PDF deleted, job succeeds, nothing sent.
3. The PDF is read through the storage helper from `temp_pdf_ref`, validated against `^[a-f0-9]{32}\.pdf$` first (a path-like value is never used). The SHA-256 is verified when the payload has it. A missing, altered or invalid file gives a non-retryable error and quotation `FAILED` with `EMAIL_PDF_MISSING`.
4. Short transaction (quotation row locked): revoke the live confirmation token, insert a new one. Exactly one live token exists at any time; each attempt issues its own.
5. Rendering uses the quotation snapshot (`pricing_snapshot`, `assumptions_snapshot`, `configuration`, `destination`, stage durations) and `quotation_materials`, not live master data. Parameter display names come from the product definition when a parameter still exists, otherwise the raw name is shown.
6. Delivery mode: `ATTACHMENT` when the PDF is at most `EMAIL_MAX_ATTACHMENT_BYTES` (capped at 3,500,000 bytes when `EMAIL_PROVIDER=brevo`, see "Settings"), otherwise `DOWNLOAD_LINK`.
7. `email_logs` row `PENDING`, `EmailSender.send` with no transaction open, then `ACCEPTED` (provider message id, `accepted_at`) or `FAILED` (safe text) in a new transaction.
8. On acceptance one transaction sets the quotation `SENT` (`sent_at`) and enqueues `CLEANUP_TEMP_PDF` (`cleanup:{quotation_id}:{run}`, payload `{temp_pdf_ref}`). The cleanup tolerates a missing file.
9. Retryable failure: the job returns to `PENDING` with backoff (6 attempts, 1 minute doubling to 1 hour) and the PDF stays. When the queue marks the job `DEAD` its final hook sets the quotation `FAILED` with `EMAIL_DELIVERY_FAILED`. A permanent failure sets that state at once.

Only `status`, `sent_at`, `failure_reason` and `completed_at` of the quotation are written. Delivery is at least once: if the process dies after the provider accepted the message and before `ACCEPTED` is stored, the retry sends again with a new token and revokes the earlier one. When an `ACCEPTED` log of the quotation already exists, the handler sends nothing and only completes step 8.

`SEND_ORDER_CONFIRMATION_EMAIL` loads the order (id from the job's `order_id` or payload), the quotation snapshot and the user, and sends a short text and HTML message (order id, product, confirmed date, delivery estimate with the disclaimer, link `APP_BASE_URL/orders/{order_id}`), logged with `message_type` `ORDER_CONFIRMATION`. It sends nothing when an `ACCEPTED` log exists for the order. Retry behavior is the same; a permanent failure or `DEAD` leaves the order unchanged. Orders are created in a later task, so the tests insert them directly.

### Confirmation token handling

`secrets.token_urlsafe(32)` (256 bits). Only the SHA-256 digest (bytes) is stored in `confirmation_tokens.token_hash`; its `expires_at` equals the quotation's. The raw token exists in memory, in the email body and in the link only. A partial unique index allows one live token per quotation. Revoked tokens stay in the table (`revoked_at`). Never logged: raw token, confirm link, download signature, SMTP credentials, recipient address in job errors, email bodies.

### Download endpoint

`GET /api/v1/downloads/quotations/{quotation_id}/pdf?expires=<unix seconds>&signature=<hex>` has no authentication header; the signature is the credential. `signature` is `HMAC-SHA256(APP_SECRET_KEY, "quotation-pdf:v1:{quotation_id}:{expires}")`, compared in constant time. It serves the PDF (`application/pdf`, `Cache-Control: no-store`, `attachment`) while the link is valid, the quotation is `SENT` and the file still exists. Everything else (bad or missing signature, expired link, unknown quotation, wrong status, missing file) is the same 404 `NOT_FOUND`. The file is found through the `temp_pdf_ref` of the quotation's email job, never through a path from the request. In download mode the cleanup job is scheduled for when the link expires (`DOWNLOAD_LINK_TTL_MINUTES`), so the link works for its whole lifetime. The link host is `API_PUBLIC_URL` (falls back to `APP_BASE_URL`).

### Providers

`EMAIL_PROVIDER` chooses the `EmailSender` built by the email worker (`build_sender`):

| Value | Sender | Needs |
|---|---|---|
| `smtp` (default) | `SmtpEmailSender` (`smtplib`, Mailpit locally) | `EMAIL_HOST`, `EMAIL_PORT`, optional `EMAIL_USERNAME`/`EMAIL_PASSWORD`/`EMAIL_USE_STARTTLS` |
| `brevo` | `BrevoEmailSender`: `POST {EMAIL_API_BASE_URL}/smtp/email` over HTTPS with the `api-key` header | `EMAIL_API_KEY`; `EMAIL_FROM` must be a verified sender of the Brevo account |

Use `brevo` where outbound SMTP ports are blocked (many PaaS hosts). Brevo answers 429 and 5xx are retried with the job
backoff; other 4xx (bad key, unverified sender, invalid parameter) fail permanently. The API key, the response body and the
recipient never reach logs or `email_logs.error_details`. `provider_message_id` is Brevo's `messageId`.

### Content

Both emails are multipart (text and HTML) and in Spanish. The HTML templates extend `templates/_layout.html.j2`, a
table-based layout with inline styles (header with the brand, hidden preheader, footer). Amounts use es-CO separators
(`1.234,50 USD`), dates are written out (`8 de diciembre de 2026`) and moments are shown in Colombia time (UTC-5). The
customer is greeted by name. Price lines are labelled in Spanish by their code; English disclaimers stored in older
quotation snapshots are shown in Spanish.

**3D viewer hint ("Cómo ver el modelo 3D").** The PDF is a 3D PDF that is interactive only in desktop Adobe Acrobat
Reader, which shows a yellow bar that the user must accept ("Opciones", "Confiar en este documento una vez/siempre").
The quotation email (both delivery modes, `ATTACHMENT` and `DOWNLOAD_LINK`; HTML and text) therefore has a short block
with these steps and a button "Ver el modelo en el navegador" to `{APP_BASE_URL}/quotations/{quotation_id}`, with a
sentence saying that the page requires login. The link comes from the new `QuotationEmailInput.viewer_url` (set in
`quotation_email.py`; when empty the browser alternative is left out) and never carries the confirmation token. The
order confirmation email has a shorter version of the hint linking to the existing `{APP_BASE_URL}/orders/{order_id}`
page (`order_url`). Values are escaped like the rest of the HTML templates. Sending and attachments are unchanged.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `EMAIL_PROVIDER` | `smtp` | `smtp` or `brevo` (see "Providers") |
| `EMAIL_HOST`, `EMAIL_PORT` | see `.env.example` | SMTP server, required when `EMAIL_PROVIDER=smtp` |
| `EMAIL_FROM` | see `.env.example` | Sender, `Display name <address>` or a bare address |
| `EMAIL_API_KEY` | empty | Brevo API key, required when `EMAIL_PROVIDER=brevo` |
| `EMAIL_API_BASE_URL` | `https://api.brevo.com/v3` | Brevo API base URL |
| `EMAIL_USERNAME`, `EMAIL_PASSWORD` | empty | Login happens only when the username is set |
| `EMAIL_USE_STARTTLS` | `false` | Upgrade the connection with STARTTLS |
| `EMAIL_TIMEOUT_SECONDS` | `30` | Socket timeout |
| `EMAIL_MAX_ATTACHMENT_BYTES` | `10485760` | Larger PDFs are sent as a download link. With `EMAIL_PROVIDER=brevo` the effective limit is at most 3,500,000 bytes, because Brevo rejects transactional attachments of 4 MB or more (HTTP 400, a permanent failure) |
| `DOWNLOAD_LINK_TTL_MINUTES` | `60` | Lifetime of the signed link |
| `API_PUBLIC_URL` | empty | Public origin of this API for the download link |

### Codes added by this task

Quotation `failure_reason`: `EMAIL_PDF_MISSING`, `EMAIL_DELIVERY_FAILED`. No new HTTP error codes: the download endpoint answers the existing `NOT_FOUND` (404).

### Manual check with Mailpit

Needs PostgreSQL and Docker. Use a development `.env` (see `.env.example`) with `EMAIL_HOST=127.0.0.1`, `EMAIL_PORT=1025` and a real `CAD_WORKER_API_KEY`.

```bash
docker run -d --name mailpit -p 127.0.0.1:1025:1025 -p 127.0.0.1:8025:8025 axllent/mailpit
uv run alembic upgrade head && uv run python -m scripts.seed
uv run uvicorn --factory app.main:create_app --no-access-log &
# creates a customer and a quotation, runs the calculation, then acts as the CAD worker over the internal HTTP API
uv run python -m scripts.dev_prepare_quotation_email --email customer@example.com
uv run python -m app.workers.email_worker      # sends the email; stop with Ctrl+C
uv run python -m app.workers.quotation_worker  # optional: runs CLEANUP_TEMP_PDF and deletes the PDF
```

Open <http://localhost:8025>: the message has the PDF attached and a "Confirm order" link. `--pdf-extra-bytes N` pads the PDF so that, with a small `EMAIL_MAX_ATTACHMENT_BYTES`, the download-link mode can be tried. Remove the container afterwards (`docker rm -f mailpit`).

## Orders and confirmation (task B8)

Specification: `docs/phase2/03-confirmation-and-reservation.md` of the platform repository. Stock is reserved
only here, never at quotation time.

### Endpoints (prefix `/api/v1`)

| Endpoint | Who | Notes |
|---|---|---|
| `GET /confirmations/{token}` | token only, no login | Read-only preview: `{quotation, can_confirm, reason}`. Never changes state and never marks the token used. |
| `POST /confirmations/{token}` | logged-in owner of the quotation, and the token | The confirmation transaction. 200 with the order, also on a repeat (same order). |
| `POST /quotations/{id}/confirm` | logged-in owner, no token | The same transaction from the quotation page. A foreign or unknown id is 404; the errors are those of the token flow (409, 410). It revokes the live token, so the emailed link afterwards returns the same order. Shares the confirmation rate limit. `GET /quotations/{id}` and the list return `can_confirm` (SENT, not expired, no order). |
| `GET /orders`, `GET /orders/{id}` | own orders | `page`, `page_size`, newest first. A foreign or unknown id is 404. |
| `PATCH /admin/orders/{id}/status` | admin | Body `{"status": "IN_PRODUCTION" \| "COMPLETED" \| "CANCELLED"}`. |

The order response is `id, quotation_id, status, confirmed_at` plus `product_name`, `total_price`
(`{amount, currency}`) and `estimated_delivery_date` taken from the quotation. The quotation response now carries
`order_id` once an order exists.

Preview answers: unknown or malformed token 404 `NOT_FOUND` (generic); revoked token 410 `TOKEN_REVOKED`;
expired quotation (time, token expiry or status `EXPIRED`) 410 `QUOTATION_EXPIRED`; status `ACCEPTED` 200 with
`can_confirm=false, reason=ALREADY_CONFIRMED`; any other status that is not `SENT` 404. When the revoked token
belongs to an expired quotation the answer is `QUOTATION_EXPIRED` (more useful than `TOKEN_REVOKED`).
Both confirmation endpoints send `Referrer-Policy: no-referrer` and `Cache-Control: no-store`, errors included.

### Confirmation algorithm (`app/modules/orders/confirmation.py`)

ONE transaction at READ COMMITTED with explicit row locks. **Lock order, always:** the token row
`FOR UPDATE`, the quotation row `FOR UPDATE`, then the material rows `ORDER BY id FOR UPDATE`
(`inventory.lock_materials` is the only place that locks them). Admin order transitions lock the order, then the
reservations, then materials in id order.

1. Lock the token by SHA-256 of the presented value. Unknown or malformed: 404.
2. Lock the quotation. Not the owner: the same 404 as an unknown token (identical body).
3. An order exists for the quotation: commit nothing, return it (200, no second reservation).
4. Expired (`now >= quotation.expires_at` or `token.expires_at`, or status already `EXPIRED`): a `SENT` or
   `SENDING_EMAIL` quotation becomes `EXPIRED` through the state machine, the token gets
   `last_outcome=REJECTED_EXPIRED` and is revoked, this is committed, then 410 `QUOTATION_EXPIRED`. Revoked
   token: 410 `TOKEN_REVOKED`. Status other than `SENT`: `last_outcome=REJECTED_STATUS`, committed, 409
   `INVALID_STATUS`.
5. Read the snapshot rows of `quotation_materials` with `required_quantity > 0` and lock those materials in id order.
6. Any material with `on_hand - reserved < required_quantity`: `last_outcome=REJECTED_STOCK` is committed and
   the whole confirmation is rejected with 409 `INSUFFICIENT_STOCK` (`details` lists material code and
   `missing <amount>`). No order, no reservation, no write to `materials`.
7. Success path only: insert the order (`CONFIRMED`), `reserved_quantity += quantity` and one `ACTIVE`
   reservation per material, quotation `ACCEPTED` (`completed_at`), token `used_at` and `last_outcome=CONFIRMED`,
   enqueue `SEND_ORDER_CONFIRMATION_EMAIL` with key `order-email:{order_id}`, commit.

All reservation writes are on the success path after the stock check, so a rejection cannot leave a partial
reservation. Any exception after those writes rolls the whole transaction back. The moment is the injected
clock (`app.state.clock`). `confirm_with_retry` repeats a confirmation that PostgreSQL aborted as a deadlock
victim (up to 3 attempts).

**Known lock-order inversion.** The email worker (issuing a token) and the quotation email expiry path lock the
quotation and then the token, the reverse of the confirmation. It can only collide when an email is re-sent while
the customer confirms with the old token. PostgreSQL then aborts one transaction: the confirmation is retried,
and the email job is retried by the queue. The expiry job avoids the collision by taking tokens with
`SKIP LOCKED`.

### Expiry job

`EXPIRE_QUOTATIONS` (quotation worker, every 5 minutes) now also revokes the live confirmation tokens of the
quotations it marks `EXPIRED`, in the same batch transaction (`on_expired` hook wired in the worker, because
`quotations` cannot import `orders`). A token held by a confirmation at that moment is skipped, and that
confirmation revokes it when it rejects. Confirmation checks expiry by itself and does not need the job.

### Admin order lifecycle (`app/modules/orders/admin.py`)

`CONFIRMED -> IN_PRODUCTION`; `IN_PRODUCTION -> COMPLETED` (reservations `CONSUMED`, `consumed_at`,
`on_hand_quantity` and `reserved_quantity` both decremented); `CONFIRMED | IN_PRODUCTION -> CANCELLED`
(reservations `RELEASED`, `released_at`, `reserved_quantity` decremented, `cancelled_at`). Anything else is 409
`INVALID_STATUS`, an unknown order 404, a non-admin 403. Each change writes an `admin_audit_log` row (action
`ORDER_STATUS_CHANGED`, entity `ORDER`, before and after `{"status": ...}`) in the same transaction.

### Reconciliation

`app.modules.inventory.service.find_discrepancies(session)` is read-only and returns the materials whose
`reserved_quantity` differs from the sum of their `ACTIVE` reservations (empty list: consistent). The admin
report endpoint arrives with task B9. The order tests run it after every test.

### Rate limit

GET and POST `/confirmations/{token}` share one limit: `CONFIRMATION_RATE_LIMIT_PER_MINUTE` (default 20) per client
IP, answered with 429 `RATE_LIMITED` and `Retry-After`. It reuses the in-process limiter of the authentication
module, so it is valid for a single backend process only (several processes multiply the limit). The "10 failed
token lookups per hour per IP" rule of the API summary is not implemented.

### Tokens in logs

The access log records the route template (`/confirmations/{token}`), never the concrete path. Nothing in the
orders module logs a token. Run uvicorn with `--no-access-log`.

### Tests (`tests/orders/`)

Scenarios C1 to C13, the privacy headers, the rate limit, the lifecycle, the expiry job and an end-to-end test through
the API with the real workers' handlers and the `FakeEmailSender`. `test_concurrency.py` uses separate database
connections in threads released on a barrier, 20 iterations per scenario: 2 and 8 simultaneous confirmations of
one quotation, 2 or 6 quotations competing for 1 or 3 slots of one material, 10 quotations with overlapping
material sets (no deadlock), a control showing that opposite lock orders do deadlock, and two tests that prove a
second confirmation really waits for the first one's locks.

### Codes added by this task

`QUOTATION_EXPIRED` (410), `TOKEN_REVOKED` (410), `INVALID_STATUS` (409), `INSUFFICIENT_STOCK` (409). `NOT_FOUND`
and `RATE_LIMITED` already existed.

### Settings

`CONFIRMATION_RATE_LIMIT_PER_MINUTE` (default 20). `CONFIRMATION_SHORTFALL_POLICY` stays `REJECT` (the only value).

## Admin API (task B9)

All routes under `/api/v1/admin/*` require `require_admin` (`401` unauthenticated, `403` for customers). Every write records an `admin_audit_log` row (`before_value` and `after_value`) in the same transaction.

- **Products & parameters** (`app/modules/admin/api.py`, `app/modules/admin/products.py`): `GET/POST /admin/products`, `GET/PATCH /admin/products/{id}`, `POST/PATCH/DELETE /admin/products/{id}/parameters`. Activating a `SELLABLE` product validates its full production structure; deleting or changing a parameter checks that active formulas/conditions remain valid.
- **Materials, prices, pricing parameters & transport rates** (`app/modules/materials/admin_api.py`): `GET/POST/PATCH /admin/materials`, `GET/POST /admin/prices`, `GET/POST /admin/pricing-parameters`, `GET/PUT /admin/transport-rates`. Material prices and pricing parameters are **append-only** (new `effective_from` rows, never `UPDATE`).
- **Inventory & reconciliation** (`app/modules/inventory/admin_api.py`): `PATCH /admin/inventory/{material_id}` (row-locked, rejects `on_hand < reserved_quantity` with `409`), `GET /admin/reports/stock-reconciliation`.
- **Production structure** (`app/modules/production/admin_api.py`, `structure_check.py`): CRUD for operations, dependencies, operation materials, product components, and component inputs. Edits run the B4 DAG (`V1`–`V8`) and formula validators and roll back invalid changes with field details.
- **Quotations, orders, jobs & audit log**: `GET /admin/quotations`, `GET /admin/quotations/{id}`, `POST /admin/quotations/{id}/recalculate` (for `REQUIRES_REVIEW` quotations, enqueues `CALCULATE_QUOTATION` with an incremented run number), `GET /admin/orders`, `GET /admin/orders/{id}`, `PATCH /admin/orders/{id}/status`, `GET /admin/jobs` (safe metadata only, never payloads or tokens), `POST /admin/jobs/{id}/retry` (`DEAD` or `FAILED` jobs), and `GET /admin/audit-log`.
- **Quotation creation rate limit**: `POST /api/v1/quotations` is limited by `QUOTATION_RATE_LIMIT_PER_HOUR` (default `10` per authenticated user per hour, `0` disables; in-process, single-process only).

## Seed data: master data

`python -m scripts.seed` also seeds, **only when `APP_ENV` is `development` or `test`**, PLACEHOLDER master data so every
sellable product can be quoted end to end:

- Materials with stock, lead time and price (`scripts/seed.py`, `MATERIALS`): `FASTENERS`, `WOOD_BOARD`, `VARNISH`,
  `TREATED_TIMBER`, `ANCHOR`, `FINE_WOOD`, `MUSIC_MECHANISM`, `FRAME_PLATE`, `DRONE_HARDWARE`, and for the 3D products
  `STEEL_TUBE`, `ANTICORROSIVE_PAINT`, `UMBRELLA_RIB`, `CANOPY_FABRIC`, `UMBRELLA_POLE`, `SOLID_WOOD`, `OAK_VENEER`,
  `WALNUT_VENEER`, `WHITE_LAMINATE`, `DRAWER_RUNNER`, `DRAWER_HANDLE`, `UPHOLSTERY_FABRIC` (`WOOD_TABLE`, `WOOD_CHAIR` and
  `ROOF_PANEL` stay for the tests and for databases that already use them). Prices in USD effective from 2000-01-01.
- A procedure for each sellable product (operations, dependencies, material formulas over the parameters, optional
  conditions). The 3D products read their ENUM options in the formulas (next section). Totals with the default options and
  the 3-day CO transport rate:

  | Product | Procedure (working days) | Default |
  |---|---|---|
  | `INTERIOR_DESK_3D` | Corte de tablero y largueros (1) > [Refuerzo central, 0.5, only 160 cm] > Acabado de la superficie (1) > Ensamble del escritorio y la silla (1) > [Instalación del cajón, 0.5, only with drawer] > Empaque > Transporte; in parallel Fabricación de la silla (1) and [Fabricación de la cajonera, 1.5, only with drawer] | 7 |
  | `EXTERIOR_TABLE_3D` | [Corte de vigas y tableros (2, wood) or Corte y soldadura de tubos (3, steel)] > [Cortes a inglete, 1, hexagonal only] > [Tratamiento para intemperie (2, wood) or Pintura anticorrosiva (1, steel)] > [Ensamble de bancas adicionales, 1, capacity 8 only] > Ensamble y anclaje (2); in parallel [Fabricación de la sombrilla (2), only with umbrella] > Empaque > Transporte | 10 |
  | `MUSIC_BOX_3D` | Corte y fresado (0.5 small, 1 medium, 1.5 large) > Grabado láser (1, or 2 for `llamas` and `mandala`) > Lacado (1); in parallel Afinación del mecanismo (1) > Montaje (1) > Empaque > Transporte | 8 |
  | `DRONE_*` | Corte CNC de placas (1 or 2, `FRAME_PLATE` = `0.04 + p.arm_count * p.arm_length * 0.00006`) > Refuerzo de brazos largos (1, only if `p.arm_length > 300`) > Ensamble (1) > Prueba de balance (1, only if `p.arm_count >= 6`) > Empaque > Transporte | 6, 6, 9 |

  Durations are fixed per operation, so an option changes the time through conditional steps, with one operation per
  alternative (the three cut sizes and the two engraving levels of the music box have one operation each, and only the one
  whose condition is true exists), and through material demand: when a configuration needs more material than is in stock,
  a procurement node with the material lead time is added before the operation (tested with the desk: 7 days with stock,
  12 without). Labor is paid per day of every active operation, so a longer variant also costs more. A run also deletes the
  generic `Assembly/Packaging/Transportation (PLACEHOLDER)` chain that earlier seed versions created, and the steps and
  link of the first 3D seed that the new procedures replace (`STALE_OPERATIONS`, `STALE_DEPENDENCIES`); steps added by
  hand are not touched. Material links of a seeded step that the current specification no longer lists (for example
  `ROOF_PANEL` on the umbrella step) are deleted on re-seeding. The data passes the same validator (V1 to V8) as admin edits, and every combination (15, 36 and
  18) is quoted without error in `tests/quotations/test_enum_options.py`.
- Quotation totals by option (USD, PLACEHOLDER data, defaults `rectangular`/6/`abierta`/`madera`, `abanico`/`mediano`,
  140/`sin`/`roble`; each row changes one option; the total includes the 15 USD transport and the working days are shown after the price):

  | Product | Option | Total (days) |
  |---|---|---|
  | Exterior table | default | 362.80 (10) |
  | | `capacidad` 4 / 6 / 8 | 328.30 (10) / 362.80 (10) / 418.90 (11) |
  | | `sombrilla` ninguna / abierta / cerrada | 262.50 (10) / 362.80 (10) / 362.80 (10) |
  | | `forma` rectangular / hexagonal | 362.80 (10) / 401.33 (11) |
  | | `acabado` madera / acero | 362.80 (10) / 395.90 (10) |
  | Music box | default | 151.50 (8) |
  | | `tamano` pequeno / mediano / grande | 135.98 (7.5) / 151.50 (8) / 170.94 (8.5) |
  | | `diseno` abanico, floral, rombos / llamas, mandala | 151.50 (8) / 171.50 (9) |
  | Desk | default | 207.96 (7) |
  | | `ancho` 120 / 140 / 160 | 200.76 (7) / 207.96 (7) / 229.96 (7.5) |
  | | `cajon` sin / con | 207.96 (7) / 275.86 (7.5) |
  | | `acabado` roble / nogal / blanco | 207.96 (7) / 218.04 (7) / 192.84 (7) |

- Transport rate: country `CO` (country default only), 3 days, 15.00 USD.
- Pricing parameters: `labor_rate_per_day.FABRICATION` 20, `.ASSEMBLY` 20, `.PACKAGING` 10, `overhead_percent`,
  `margin_percent`, `tax_percent` 0 (so quotations from seed data carry `pricing_configured = false`).
- Author of prices and parameters (`created_by`): the first admin; without one, an inactive system user
  `system@marketplace.invalid` with a random hash that is not a valid password hash (nobody can log in as it).

Stock, prices, rates and parameters are created when missing and **never overwritten** by a later run (they belong to the
admin once they exist). Operations and their links follow the seed like the catalog. With the seeded chair wood stock of 0 the
chair needs a 2-day procurement node beside the table fabrication; the total is still 10 working days, but which of the two
tied critical paths is "chosen" (and so the stage breakdown 0/5/1/1/3 versus 2/3/1/1/3) depends on the random UUIDs. With stock
for the chair the breakdown is 0/5/1/1/3.

### Updating the product texts of an existing database

The seed never overwrites `name` or `description` of a product that already exists, so changes to the customer-facing
wording in `scripts/seed.py` only reach new databases. For an existing database (for example production) run
`scripts/update_product_texts.py`. It sets only `name` and `description`, matched by `code`, for `MUSIC_BOX_3D`,
`EXTERIOR_TABLE_3D`, `INTERIOR_DESK_3D`, `DRONE_CHASSIS`, `DRONE_CHASSIS_LIGHT` and `DRONE_CHASSIS_HEAVY`, taking the values
from the seed. It never touches category, active flag or anything else, skips (and reports) a product that does not
exist, and is idempotent. It reads `DATABASE_URL` from the environment and never prints it.

```bash
uv run python -m scripts.update_product_texts --dry-run   # shows before/after, writes nothing
uv run python -m scripts.update_product_texts             # applies the changes
```

Always run `--dry-run` first and review the output.

## Layout

```text
app/
  main.py                  application factory (uvicorn --factory app.main:create_app)
  core/                    config, database, exceptions, correlation, logging, middleware, health
  modules/                 authentication users products configuration materials production
                           quotations orders inventory cad notifications
                           (models.py; auth, users, products and configuration also have api, schemas, service, repository or domain)
  infrastructure/          persistence (base, registry), job_queue (jobs model), email, inventor, catalog (S3 3D catalog)
  workers/                 quotation_worker.py, email_worker.py (more entry points in later tasks)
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

Password recovery, the CAD worker itself (in `marketplace-cad-worker`, task C1/C2), and customer order cancellation.
