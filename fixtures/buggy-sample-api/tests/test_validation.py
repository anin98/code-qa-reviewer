import pytest

from app.validation import ValidationError, parse_positive_int, validate_new_item


def test_validate_new_item_ok():
    assert validate_new_item({"name": "widget", "quantity": 0}) == {"name": "widget", "quantity": 0}


@pytest.mark.parametrize("body", [None, [], {"name": "", "quantity": 1}, {"name": "a", "quantity": -1},
                                  {"name": "a", "quantity": True}, {"name": "a", "quantity": 1.5}])
def test_validate_new_item_rejects(body):
    with pytest.raises(ValidationError):
        validate_new_item(body)


def test_parse_positive_int():
    assert parse_positive_int(None, 10) == 10
    assert parse_positive_int("3", 10) == 3
    with pytest.raises(ValidationError):
        parse_positive_int("0", 10)
