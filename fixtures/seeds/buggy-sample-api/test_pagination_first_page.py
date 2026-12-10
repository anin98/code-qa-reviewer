"""Reference reproduction for pagination-off-by-one (runs against the live API)."""

import os

import httpx

BASE_URL = os.environ["QAP_BASE_URL"].rstrip("/")


def test_first_page_starts_with_first_item():
    r = httpx.get(f"{BASE_URL}/items", params={"page": 1, "per_page": 10}, timeout=10)
    assert r.status_code == 200
    ids = [it["id"] for it in r.json()["items"]]
    assert ids == list(range(1, 11))
