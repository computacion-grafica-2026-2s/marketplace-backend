"""Pure planning domain of the production module.

No database, HTTP, FastAPI or SQLAlchemy code lives here (enforced by import-linter, see
``pyproject.toml``), and there is no ``float``: quantities and durations are ``Decimal``.
Entry points: ``planning.plan_quotation`` (whole pipeline), ``formula``, ``expansion``,
``validation``, ``requirements``, ``scheduling`` and ``working_calendar``.
"""
