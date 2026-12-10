"""Request validation for the inventory API."""


class ValidationError(ValueError):
    pass


def validate_new_item(body) -> dict:
    """Return a clean {name, quantity} dict or raise ValidationError (-> HTTP 400)."""
    if not isinstance(body, dict):
        raise ValidationError("body must be a JSON object")
    name = body.get("name")
    if not isinstance(name, str) or not 1 <= len(name) <= 200:
        raise ValidationError("name must be a string of 1-200 characters")
    quantity = body.get("quantity")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise ValidationError("quantity must be an integer >= 0")
    return {"name": name, "quantity": quantity}


def parse_positive_int(value: str | None, default: int, maximum: int | None = None) -> int:
    """Parse a query parameter that must be a positive integer."""
    if value is None:
        return default
    try:
        n = int(value)
    except ValueError:
        raise ValidationError(f"expected an integer, got {value!r}") from None
    if n < 1 or (maximum is not None and n > maximum):
        raise ValidationError(f"out of range: {n}")
    return n
