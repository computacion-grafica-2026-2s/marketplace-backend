---
inclusion: always
---

# marketplace-backend rules

This repository is the FastAPI backend of the parametric marketplace. The design lives in the platform repository (`marketplace-platform`, docs/). If a design document and the code disagree, stop and ask.

## Fixed architecture decisions
- PostgreSQL is the only datastore, including the job queue (`jobs` table, `FOR UPDATE SKIP LOCKED`). Do not add Redis, RabbitMQ, Kafka, MongoDB or any other broker or database.
- Modular monolith. A module changes only the tables it owns and calls other modules through their service interfaces. Domain code in `production` and `configuration` stays pure (no database, no HTTP).
- This repository owns the database schema (Alembic) and the contract schemas. Never duplicate SQLAlchemy models elsewhere.
- Stack: Python, FastAPI, SQLAlchemy 2, Alembic, Pydantic and Pydantic Settings, psycopg 3, pytest, httpx.

## Business rules that must never be broken
- Never reserve or decrement inventory at quotation time. Only the confirmation transaction reserves stock.
- Quotation snapshots (configuration, prices, schedule, assumptions, material rows) are immutable after calculation.
- Do not persist PDFs permanently. Temporary files only, random names, bounded retention.
- Do not invent prices, rates, formulas, lead times, product parameters or drawing rules. Use the PLACEHOLDER data from the docs and keep it labeled `PLACEHOLDER`.
- Unknown durations are never treated as zero. Use the UNAVAILABLE estimate state.
- Money and quantities use `Decimal` and `NUMERIC`. Never use float for them. API money values are decimal strings.
- Prices, quantities and statuses are never accepted from the client.

## Safety and quality
- Confirmation, reservations and all job handlers are idempotent. Test it.
- Parameterized SQL through SQLAlchemy only. Never build SQL from strings. Never `eval` formulas.
- Ownership is enforced in repository queries. Foreign ids return 404.
- Secrets only from environment variables. Never log passwords, tokens, confirm links or SMTP credentials. Only `*.example` env files are committed.
- Every task includes tests. Run ruff, mypy and pytest before finishing.
- Work on a branch and open a pull request. Do not push directly to `main`.
