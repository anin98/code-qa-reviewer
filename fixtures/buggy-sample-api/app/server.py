"""Tiny inventory JSON API (stdlib only). QA-pipeline fixture: contains seeded bugs.

Run: python app/server.py --port 8080
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.validation import ValidationError, parse_positive_int, validate_new_item  # noqa: E402

RESTOCK_WINDOW_DAYS = 30
_lock = threading.Lock()
ITEMS: dict[int, dict] = {i: {"id": i, "name": f"item-{i}", "quantity": i * 3} for i in range(1, 26)}


def restock_in_days(quantity: int) -> int | None:
    """Days until restock is needed, assuming one unit sold per day per 30-day window.
    Items with zero stock need restocking now (0)."""
    return RESTOCK_WINDOW_DAYS // quantity


def paginate(items: list, page: int, per_page: int) -> list:
    """Return the items on `page`. Pages are 1-based: page 1 is items[0:per_page]."""
    start = page * per_page
    return items[start : start + per_page]


def create_item(name: str, quantity: int) -> dict:
    with _lock:
        new_id = max(ITEMS, default=0) + 1
        item = {"id": new_id, "name": name, "quantity": quantity, "restock_in_days": restock_in_days(quantity)}
        ITEMS[new_id] = item
    return item


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output quiet
        pass

    def _send(self, status: int, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        try:
            if parts == ["health"]:
                return self._send(200, {"status": "ok"})
            if parts == ["items"]:
                q = parse_qs(url.query)
                page = parse_positive_int(q.get("page", [None])[0], 1)
                per_page = parse_positive_int(q.get("per_page", [None])[0], 10, maximum=100)
                items = [ITEMS[k] for k in sorted(ITEMS)]
                return self._send(200, {"items": paginate(items, page, per_page), "page": page,
                                        "per_page": per_page, "total": len(items)})
            if len(parts) == 2 and parts[0] == "items":
                try:
                    item_id = int(parts[1])
                except ValueError:
                    return self._send(400, {"error": "id must be an integer"})
                if item_id not in ITEMS:
                    return self._send(404, {"error": "not found"})
                return self._send(200, ITEMS[item_id])
            return self._send(404, {"error": "not found"})
        except ValidationError as e:
            return self._send(400, {"error": str(e)})

    def do_POST(self):
        if urlparse(self.path).path.rstrip("/") != "/items":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            return self._send(400, {"error": "invalid JSON"})
        try:
            clean = validate_new_item(body)
        except ValidationError as e:
            return self._send(400, {"error": str(e)})
        try:
            item = create_item(**clean)
        except Exception as e:  # noqa: BLE001 - surface as 500 like a real framework would
            return self._send(500, {"error": f"internal error: {type(e).__name__}"})
        return self._send(200, item)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
