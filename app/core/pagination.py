"""One page of a list endpoint: ``{items, page, page_size, total}`` (``page_size`` is limited to 100)."""

from typing import Annotated

from fastapi import Query
from pydantic import BaseModel

MAX_PAGE_SIZE = 100

PageQuery = Annotated[int, Query(ge=1, description="1-based page number")]
PageSizeQuery = Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE, description="Items per page, at most 100")]


class Page[T](BaseModel):
    items: list[T]
    page: int
    page_size: int
    total: int
