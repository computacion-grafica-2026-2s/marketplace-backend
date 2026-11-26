"""Parameter type names and number formatting shared by the products and configuration modules.

This module depends only on ``app.core``. It lives in ``products`` because ``configuration`` depends on
``products`` (and not the other way round), see docs/phase3/01-backend-architecture.md.
"""

from app.core.decimals import canonical_decimal as canonical_decimal

# Values of product_parameters.data_type.
DATA_NUMBER = "NUMBER"
DATA_INTEGER = "INTEGER"
DATA_ENUM = "ENUM"
DATA_BOOLEAN = "BOOLEAN"
