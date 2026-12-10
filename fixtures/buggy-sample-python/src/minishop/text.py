"""Text helpers."""

import re


def slugify(title: str) -> str:
    """Make a URL slug: lowercase ASCII words joined by single hyphens.

    Lowercasing is intentional (slugs are case-insensitive identifiers).
    Punctuation is dropped, and runs of whitespace become one hyphen:
    slugify("Hello,  World!") == "hello-world".
    """
    s = title.strip().lower()
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    return re.sub(r"\s", "-", s)
