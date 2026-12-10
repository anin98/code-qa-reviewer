"""One editable markdown format for every gate's list artifact (G1 features, G2
hypotheses, G3 reproductions):

    ## [x] F-001: Name of the item
    - target_type: python
    - entry_points: a.b, c.d
    #### description
    Free text, any length.

`[x]` keeps the item (in scope / worth testing / reproduction OK), `[ ]` drops it.
`- key: value` lines are scalar or comma-separated list fields; `#### key` starts
a free-text block that runs to the next `####` or `##`.
"""

from __future__ import annotations

import re
import typing
from typing import Any, Iterable

from pydantic import BaseModel, ValidationError

_ITEM_RE = re.compile(r"^## \[( |x|X)\]\s+([A-Za-z]+-[\w-]+|NEW):?\s*(.*)$", re.M)
_FIELD_RE = re.compile(r"^- ([a-z_]+):[ \t]*(.*)$", re.M)
_BLOCK_RE = re.compile(r"^#### ([a-z_]+)\s*$", re.M)


class MdParseError(ValueError):
    pass


def _is_list(model: type[BaseModel], field: str) -> bool:
    ann = model.model_fields[field].annotation
    return typing.get_origin(ann) is list or ann is list


def render_items(items: Iterable[BaseModel], *, title_field: str, inline: list[str], blocks: list[str],
                 checked: Iterable[bool] | None = None, id_field: str = "id") -> str:
    items = list(items)
    marks = list(checked) if checked is not None else [True] * len(items)
    out: list[str] = []
    for item, mark in zip(items, marks):
        data = item.model_dump(mode="json")
        out.append(f"## [{'x' if mark else ' '}] {data[id_field]}: {data[title_field]}")
        for f in inline:
            v = data.get(f)
            v = ", ".join(map(str, v)) if isinstance(v, list) else ("" if v is None else v)
            out.append(f"- {f}: {v}")
        for b in blocks:
            out += [f"#### {b}", str(data.get(b) or "").strip(), ""]
        out.append("")
    return "\n".join(out)


def parse_items(text: str, model: type[BaseModel], *, title_field: str, id_prefix: str,
                defaults: dict[str, Any] | None = None, id_field: str = "id") -> list[tuple[bool, BaseModel]]:
    """Parse items back into `model`. `## [x] NEW: title` adds an item (id assigned here).
    Fields not present in the markdown come from `defaults` (e.g. the original item)."""
    found = list(_ITEM_RE.finditer(text))
    if not found:
        raise MdParseError("no '## [x] ID: title' items found")
    ids = {m.group(2) for m in found}
    out: list[tuple[bool, BaseModel]] = []
    n = 0
    for i, m in enumerate(found):
        body = text[m.end(): found[i + 1].start() if i + 1 < len(found) else len(text)]
        item_id = m.group(2)
        if item_id == "NEW":
            n += 1
            while f"{id_prefix}{n:03d}" in ids:
                n += 1
            item_id = f"{id_prefix}{n:03d}"
            ids.add(item_id)
        data: dict[str, Any] = dict((defaults or {}).get(item_id, {}))
        data[id_field] = item_id
        data[title_field] = m.group(3).strip()
        block_starts = list(_BLOCK_RE.finditer(body))
        head = body[: block_starts[0].start()] if block_starts else body
        for fm in _FIELD_RE.finditer(head):
            key, val = fm.group(1), fm.group(2).strip()
            if key not in model.model_fields:
                continue
            if _is_list(model, key):
                data[key] = [v.strip() for v in val.split(",") if v.strip()]
            elif val.lower() in ("none", "null", "") and model.model_fields[key].default is None:
                data[key] = None
            elif model.model_fields[key].annotation is bool:
                data[key] = val.lower() in ("true", "yes", "1")
            else:
                data[key] = val
        for j, bm in enumerate(block_starts):
            key = bm.group(1)
            end = block_starts[j + 1].start() if j + 1 < len(block_starts) else len(body)
            if key in model.model_fields:
                data[key] = body[bm.end():end].strip()
        try:
            obj = model.model_validate(data)
        except ValidationError as e:
            raise MdParseError(f"{item_id}: {e.errors()[0]['loc']}: {e.errors()[0]['msg']}") from e
        out.append((m.group(1).lower() == "x", obj))
    return out
