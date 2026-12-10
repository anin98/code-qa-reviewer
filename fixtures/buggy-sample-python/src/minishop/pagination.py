"""Pagination helpers."""

from typing import Sequence, TypeVar

T = TypeVar("T")


def paginate(items: Sequence[T], page: int, per_page: int = 10) -> list[T]:
    """Return the items on `page`. Pages are 1-based: page 1 is items[0:per_page]."""
    if page < 1:
        raise ValueError("page is 1-based")
    if per_page < 1:
        raise ValueError("per_page must be positive")
    start = page * per_page
    return list(items[start : start + per_page])


def page_count(total: int, per_page: int = 10) -> int:
    """Number of pages needed for `total` items."""
    return max(1, -(-total // per_page))
