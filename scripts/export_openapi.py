"""Write the OpenAPI document of the application to ``openapi/openapi.json`` (or the path given).

Usage: ``uv run python -m scripts.export_openapi [path]``. It needs no database and no real secrets: it
builds the app with placeholder settings only to read the generated schema. The frontend generates its
TypeScript types from this file (``OPENAPI_SOURCE`` of ``npm run api:generate``).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PLACEHOLDER_ENV = {
    "APP_ENV": "test",
    "APP_SECRET_KEY": "openapi-export-placeholder-not-a-secret",
    "APP_BASE_URL": "http://localhost:3000",
    "CORS_ALLOWED_ORIGINS": "http://localhost:3000",
    "DATABASE_URL": "postgresql+psycopg://user:pw@127.0.0.1:1/none",
    "EMAIL_HOST": "localhost",
    "EMAIL_PORT": "1025",
    "EMAIL_FROM": "quotations@example.invalid",
    "CAD_WORKER_API_KEY": "openapi-export-placeholder",
    "CATALOG_ENABLED": "false",
}
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "openapi" / "openapi.json"


def build_document() -> dict[str, object]:
    # Placeholders replace the environment on purpose: the export must not depend on the local .env.
    os.environ.update(PLACEHOLDER_ENV)
    from app.core.config import Settings
    from app.main import create_app

    document: dict[str, object] = create_app(Settings(_env_file=None)).openapi()
    return document


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else DEFAULT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(build_document(), indent=2, ensure_ascii=False) + "\n"
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
