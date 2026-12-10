"""Daily sales aggregation job. QA-pipeline fixture: contains seeded bugs.

Reads <data-dir>/<YYYY-MM-DD>/sales.csv for the day *before* --date (default: today)
and writes <out>/<date>.json with {"date", "sales_date", "rows", "total_qty", "revenue"}.
The CSV has a header row and the columns sku,qty,price.

Usage: python jobs/daily_sales.py --data-dir DIR --out DIR [--date YYYY-MM-DD] [--dry-run]
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import date
from pathlib import Path


def previous_day(d: date) -> date:
    """The calendar day before `d`, across month and year boundaries."""
    return date(d.year, d.month, d.day - 1)


def _parse_rows(reader) -> list[dict]:
    next(reader, None)
    return [{"sku": r[0], "qty": int(r[1]), "price": float(r[2])} for r in reader if r]


def read_sales(path: Path) -> list[dict]:
    """All data rows of a sales CSV (the header row is skipped)."""
    with open(path, newline="") as f:
        reader = csv.reader(f)
        next(reader, None)  # header
        return _parse_rows(reader)


def aggregate(rows: list[dict]) -> dict:
    return {"rows": len(rows), "total_qty": sum(r["qty"] for r in rows),
            "revenue": round(sum(r["qty"] * r["price"] for r in rows), 2)}


def run(data_dir: Path, out_dir: Path, run_date: date, dry_run: bool = False) -> dict:
    sales_date = previous_day(run_date)
    rows = read_sales(Path(data_dir) / sales_date.isoformat() / "sales.csv")
    report = {"date": run_date.isoformat(), "sales_date": sales_date.isoformat(), **aggregate(rows)}
    if not dry_run:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        (Path(out_dir) / f"{run_date.isoformat()}.json").write_text(json.dumps(report, indent=2))
    return report


def run_for_today() -> dict:
    """Airflow entry point."""
    return run(Path("/data/sales"), Path("/data/reports"), date.today())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--date", type=date.fromisoformat, default=date.today())
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    print(json.dumps(run(a.data_dir, a.out, a.date, a.dry_run)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
