"""Human-readable (.md) + machine-readable (.json) artifacts under runs/<run_id>/,
and parsers that turn a human-edited .md back into Pydantic models."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

import jinja2
from pydantic import BaseModel

from qap.models import SolutionOption

TEMPLATES_DIR = Path(os.environ.get("QAP_TEMPLATES_DIR") or Path(__file__).resolve().parent.parent / "templates")

_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
    undefined=jinja2.StrictUndefined,
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
)


def render(template: str, **ctx: Any) -> str:
    return _env.get_template(template).render(**ctx)


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def write_pair(run_dir: Path, stem: str, md: str, data: Any) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    md_path = run_dir / f"{stem}.md"
    md_path.write_text(md)
    (run_dir / f"{stem}.json").write_text(json.dumps(_jsonable(data), indent=2, default=str))
    return md_path


# ----------------------------------------------------------------- 09_solutions.md parsing

_BUG_RE = re.compile(r"^## (BUG-\d+)\b.*$", re.M)
_OPT_RE = re.compile(r"^### \[( |x|X)\]\s+(\S+).*$", re.M)
_RISK_RE = re.compile(r"^- Risk:[ \t]*(\w+)", re.M | re.I)
_FILES_RE = re.compile(r"^- Files:[ \t]*(.*)$", re.M | re.I)


class SolutionsParseError(ValueError):
    pass


def _section(text: str, heading: str, next_headings: Iterable[str]) -> str:
    m = re.search(rf"^#### {heading}\s*$", text, re.M | re.I)
    if not m:
        return ""
    rest = text[m.end():]
    ends = [mm.start() for h in next_headings for mm in [re.search(rf"^#### {h}\s*$", rest, re.M | re.I)] if mm]
    return rest[: min(ends)].strip() if ends else rest.strip()


def parse_solutions_md(text: str) -> tuple[list[SolutionOption], dict[str, str | None]]:
    """Return (all options as edited, {bug_id: checked option id or None})."""
    options: list[SolutionOption] = []
    choices: dict[str, str | None] = {}
    bug_matches = list(_BUG_RE.finditer(text))
    if not bug_matches:
        raise SolutionsParseError("no '## BUG-xxx' sections found")
    for i, bm in enumerate(bug_matches):
        bug_id = bm.group(1)
        body = text[bm.end(): bug_matches[i + 1].start() if i + 1 < len(bug_matches) else len(text)]
        opt_matches = list(_OPT_RE.finditer(body))
        checked: list[str] = []
        used_ids: set[str] = {m.group(2) for m in opt_matches}
        n_custom = 0
        for j, om in enumerate(opt_matches):
            obody = body[om.end(): opt_matches[j + 1].start() if j + 1 < len(opt_matches) else len(body)]
            oid = om.group(2)
            if not oid.startswith(f"{bug_id}-S"):
                n_custom += 1
                k = 1
                while f"{bug_id}-S{k}" in used_ids:
                    k += 1
                oid = f"{bug_id}-S{k}"
                used_ids.add(oid)
            risk_m = _RISK_RE.search(obody)
            risk = (risk_m.group(1).lower() if risk_m else "medium")
            if risk not in ("low", "medium", "high"):
                raise SolutionsParseError(f"{oid}: risk must be low|medium|high, got {risk!r}")
            files_m = _FILES_RE.search(obody)
            files = [f.strip().strip("`") for f in (files_m.group(1) if files_m else "").split(",") if f.strip()]
            approach = _section(obody, "Approach", ["Tradeoffs"])
            if not approach:
                raise SolutionsParseError(f"{oid}: '#### Approach' section is empty or missing")
            options.append(SolutionOption(id=oid, bug_id=bug_id, approach=approach, files_touched=files,
                                          risk=risk, tradeoffs=_section(obody, "Tradeoffs", [])))
            if om.group(1).lower() == "x":
                checked.append(oid)
        if len(checked) > 1:
            raise SolutionsParseError(f"{bug_id}: tick at most one option (ticked {checked})")
        choices[bug_id] = checked[0] if checked else None
    return options, choices
