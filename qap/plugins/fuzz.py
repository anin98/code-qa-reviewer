"""Deterministic OpenAPI schema fuzzing (spec §6, `api` plugin).

For each operation we derive a baseline valid request from the schema, then a
fixed list of boundary/invalid mutations (empty/huge strings, zero/negative/huge
numbers, wrong types, unknown enum values, missing required fields, non-object
bodies). The generated pytest file sends every case to the API and checks:
  * no 5xx response,
  * only documented status codes (unless the spec documents `default`),
  * 2xx JSON bodies contain the documented required properties.
No randomness: the same spec always produces the same file.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_CASES_PER_OP = 60
HTTP_METHODS = ("get", "post", "put", "patch", "delete")


# ---------------------------------------------------------------------- spec loading


def load_spec(source: str, repo_path: Path) -> dict | None:
    """Load an OpenAPI document from a repo-relative path or an http(s) URL (JSON or YAML)."""
    if not source:
        return None
    if re.match(r"https?://", source):
        import httpx

        text = httpx.get(source, timeout=20).text
    else:
        p = Path(source)
        p = p if p.is_absolute() else repo_path / p
        if not p.is_file():
            return None
        text = p.read_text()
    try:
        return json.loads(text)
    except ValueError:
        import yaml

        return yaml.safe_load(text)


def find_spec_file(repo_path: Path) -> str | None:
    for name in ("openapi.json", "openapi.yaml", "openapi.yml", "swagger.json", "docs/openapi.json",
                 "docs/openapi.yaml", "api/openapi.json", "api/openapi.yaml"):
        if (repo_path / name).is_file():
            return name
    return None


def resolve(node: Any, spec: dict, depth: int = 0) -> Any:
    """Inline local $refs (depth-limited, so recursive schemas terminate)."""
    if depth > 12:
        return {}
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/"):
            target: Any = spec
            for part in node["$ref"][2:].split("/"):
                target = target.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(target, dict) else {}
            return resolve(target, spec, depth + 1)
        return {k: resolve(v, spec, depth + 1) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve(v, spec, depth + 1) for v in node]
    return node


# ---------------------------------------------------------------------- operations


@dataclass
class Operation:
    method: str  # upper-case
    path: str
    operation_id: str
    summary: str
    parameters: list[dict] = field(default_factory=list)  # resolved
    body_schema: dict | None = None
    body_required: bool = False
    responses: dict[str, dict | None] = field(default_factory=dict)  # status -> JSON schema or None

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"


def operations(spec: dict) -> list[Operation]:
    ops: list[Operation] = []
    for path, item in sorted((spec.get("paths") or {}).items()):
        item = resolve(item, spec)
        shared = item.get("parameters", [])
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            params = {(p.get("in"), p.get("name")): p for p in shared + op.get("parameters", []) if isinstance(p, dict)}
            body = op.get("requestBody") or {}
            content = body.get("content") or {}
            body_schema = (content.get("application/json") or next(iter(content.values()), {}) or {}).get("schema")
            responses: dict[str, dict | None] = {}
            for code, resp in (op.get("responses") or {}).items():
                rc = (resp or {}).get("content") or {}
                responses[str(code)] = (rc.get("application/json") or {}).get("schema")
            ops.append(Operation(
                method=method.upper(), path=path,
                operation_id=op.get("operationId") or f"{method}_{re.sub(r'[^a-zA-Z0-9]+', '_', path).strip('_')}",
                summary=op.get("summary") or op.get("description", "")[:120],
                parameters=list(params.values()), body_schema=body_schema, body_required=bool(body.get("required")),
                responses=responses))
    return ops


# ---------------------------------------------------------------------- values


def example(schema: dict | None, depth: int = 0) -> Any:
    """A valid value for `schema` (best effort, deterministic)."""
    s = schema or {}
    if depth > 6:
        return None
    for key in ("example", "default"):
        if key in s:
            return copy.deepcopy(s[key])
    if s.get("enum"):
        return s["enum"][0]
    if "allOf" in s:
        merged: dict = {"type": "object", "properties": {}, "required": []}
        for part in s["allOf"]:
            merged["properties"].update(part.get("properties", {}))
            merged["required"] += part.get("required", [])
        return example(merged, depth + 1)
    for key in ("oneOf", "anyOf"):
        if s.get(key):
            return example(s[key][0], depth + 1)
    t = s.get("type") or ("object" if "properties" in s else "string")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t == "string":
        fmt = s.get("format", "")
        by_fmt = {"email": "qa@example.com", "date": "2026-01-01", "date-time": "2026-01-01T00:00:00Z",
                  "uuid": "00000000-0000-4000-8000-000000000000", "uri": "https://example.com", "ipv4": "127.0.0.1"}
        if fmt in by_fmt:
            return by_fmt[fmt]
        return "a" * max(int(s.get("minLength", 1)), 1)
    if t in ("integer", "number"):
        lo = s.get("minimum")
        if lo is None and s.get("exclusiveMinimum") is not None and not isinstance(s.get("exclusiveMinimum"), bool):
            lo = s["exclusiveMinimum"] + 1
        v = lo if lo is not None else 1
        if s.get("maximum") is not None and v > s["maximum"]:
            v = s["maximum"]
        return int(v) if t == "integer" else float(v)
    if t == "boolean":
        return True
    if t == "array":
        return [example(s.get("items"), depth + 1)]
    if t == "object":
        return {k: example(v, depth + 1) for k, v in sorted((s.get("properties") or {}).items())}
    return None


def mutations(schema: dict | None) -> list[tuple[str, Any]]:
    """Boundary/invalid values for one field, in a fixed order."""
    s = schema or {}
    t = s.get("type") or ("object" if "properties" in s else "string")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    out: list[tuple[str, Any]] = []
    if s.get("enum"):
        out.append(("unknown_enum", "__qap_unknown__"))
    if t == "string":
        out += [("empty_string", ""), ("long_string", "x" * 10_000), ("wrong_type_int", 12345), ("null", None)]
        if s.get("maxLength") is not None:
            out.append(("over_max_length", "x" * (int(s["maxLength"]) + 1)))
    elif t in ("integer", "number"):
        out += [("zero", 0), ("negative", -1), ("huge", 2**63), ("wrong_type_string", "not-a-number"), ("null", None)]
        if t == "integer":
            out.append(("fractional", 1.5))
        if s.get("minimum") is not None:
            out.append(("below_minimum", s["minimum"] - 1))
        if s.get("maximum") is not None:
            out.append(("above_maximum", s["maximum"] + 1))
    elif t == "boolean":
        out += [("wrong_type_string", "yes"), ("wrong_type_int", 2), ("null", None)]
    elif t == "array":
        out += [("empty_array", []), ("wrong_type_string", "not-an-array"), ("null_item", [None])]
    elif t == "object":
        out += [("empty_object", {}), ("wrong_type_string", "not-an-object")]
    # de-duplicate by value repr, keep first label
    seen: set[str] = set()
    uniq = []
    for label, v in out:
        k = json.dumps(v, sort_keys=True)
        if k not in seen:
            seen.add(k)
            uniq.append((label, v))
    return uniq


_OMIT = object()


def fuzz_cases(op: Operation) -> list[dict]:
    """Request cases for one operation. Each case: id, path_params, query, json, send_body, raw_body."""
    path_ps = [p for p in op.parameters if p.get("in") == "path"]
    query_ps = [p for p in op.parameters if p.get("in") == "query"]
    base_path = {p["name"]: example(p.get("schema")) for p in path_ps}
    base_query = {p["name"]: example(p.get("schema")) for p in query_ps if p.get("required")}
    base_body = example(op.body_schema) if op.body_schema else None

    def case(cid: str, path=None, query=None, body: Any = _OMIT, raw: str | None = None) -> dict:
        b = base_body if body is _OMIT else body
        return {"id": cid, "path_params": base_path if path is None else path,
                "query": base_query if query is None else query,
                "json": b, "send_body": op.body_schema is not None or raw is not None, "raw_body": raw}

    cases = [case("baseline")]
    for p in path_ps:
        for label, v in mutations(p.get("schema")):
            if v in ("", None) or isinstance(v, (list, dict)):
                continue  # would change which route matches, not what it receives
            cases.append(case(f"path_{p['name']}_{label}", path={**base_path, p["name"]: v}))
    for p in query_ps:
        for label, v in mutations(p.get("schema")):
            if v is None or isinstance(v, (list, dict)):
                continue
            cases.append(case(f"query_{p['name']}_{label}", query={**base_query, p["name"]: v}))
        if p.get("required"):
            cases.append(case(f"query_{p['name']}_missing", query={k: v for k, v in base_query.items() if k != p["name"]}))
    if op.body_schema is not None:
        props = (op.body_schema.get("properties") or {}) if isinstance(base_body, dict) else {}
        for name, sch in sorted(props.items()):
            for label, v in mutations(sch):
                cases.append(case(f"body_{name}_{label}", body={**base_body, name: v}))
        for name in op.body_schema.get("required", []) or []:
            if isinstance(base_body, dict):
                cases.append(case(f"body_{name}_missing", body={k: v for k, v in base_body.items() if k != name}))
        cases.append(case("body_empty_object", body={}))
        cases.append(case("body_array", body=[]))
        cases.append(case("body_not_json", body=None, raw="{not json"))
    return cases[:MAX_CASES_PER_OP]


# ---------------------------------------------------------------------- rendering

TEMPLATE = '''"""Schema fuzz test for {key} (generated by qap from the OpenAPI spec; deterministic).

Checks every case: no 5xx, only documented status codes, documented required
properties present in 2xx JSON bodies. Edit or delete freely.
"""

import json
import os
import re

import httpx
import pytest

BASE_URL = os.environ["QAP_BASE_URL"].rstrip("/")
HEADERS = {{"Authorization": os.environ["QAP_API_AUTH"]}} if os.environ.get("QAP_API_AUTH") else {{}}
METHOD = {method!r}
PATH = {path!r}
DOCUMENTED = json.loads({documented!r})
REQUIRED_2XX = json.loads({required!r})
CASES = json.loads({cases!r})


def _url(path_params):
    path = PATH
    for name, value in path_params.items():
        path = path.replace("{{" + name + "}}", str(value))
    return BASE_URL + path


def _documented(status):
    if not DOCUMENTED or "default" in DOCUMENTED:
        return True
    code = str(status)
    return code in DOCUMENTED or (code[0] + "XX") in DOCUMENTED or (code[0] + "xx") in DOCUMENTED


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_{fn}(case):
    kwargs = {{"params": case["query"], "headers": dict(HEADERS), "timeout": 15}}
    if case["raw_body"] is not None:
        kwargs["content"] = case["raw_body"]
        kwargs["headers"]["Content-Type"] = "application/json"
    elif case["send_body"]:
        kwargs["content"] = json.dumps(case["json"])
        kwargs["headers"]["Content-Type"] = "application/json"
    resp = httpx.request(METHOD, _url(case["path_params"]), **kwargs)
    assert resp.status_code < 500, (
        f"{{METHOD}} {{PATH}} [{{case['id']}}] -> server error {{resp.status_code}}: {{resp.text[:300]}}")
    assert _documented(resp.status_code), (
        f"{{METHOD}} {{PATH}} [{{case['id']}}] -> undocumented status {{resp.status_code}} "
        f"(documented: {{sorted(DOCUMENTED)}}): {{resp.text[:200]}}")
    required = REQUIRED_2XX.get(str(resp.status_code))
    if required and 200 <= resp.status_code < 300:
        body = resp.json()
        missing = [k for k in required if not isinstance(body, dict) or k not in body]
        assert not missing, f"{{METHOD}} {{PATH}} [{{case['id']}}] -> 2xx body missing {{missing}}"
'''


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "op"


def render_fuzz_test(op: Operation) -> str:
    required = {code: (schema or {}).get("required", []) for code, schema in op.responses.items()
                if code.startswith("2") and isinstance(schema, dict) and schema.get("required")}
    return TEMPLATE.format(
        key=op.key, method=op.method, path=op.path,
        documented=json.dumps(sorted(op.responses)), required=json.dumps(required, sort_keys=True),
        cases=json.dumps(fuzz_cases(op), sort_keys=True), fn=f"fuzz_{_slug(op.method + '_' + op.path)}")


def op_slug(op: Operation) -> str:
    return _slug(f"{op.method} {op.path}")
