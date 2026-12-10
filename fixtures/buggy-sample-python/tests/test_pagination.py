import pytest

from minishop.pagination import page_count, paginate


def test_page_count():
    assert page_count(0) == 1
    assert page_count(25, 10) == 3


def test_paginate_rejects_page_zero():
    with pytest.raises(ValueError):
        paginate([1, 2, 3], 0)
