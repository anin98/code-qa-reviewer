"""`lint` bug source: run the target project's *own* linter in the sandbox and turn its errors
into bug reports for the right lane. No rules of qap's own; works for any language.

qap.yaml:

    bug_sources:
      - type: lint
        # command: auto            # auto-detects ESLint (JS/TS) or ruff / flake8 (Python) from the repo
        # command: "npx eslint . -f json -o .qap-lint.out --quiet"
        # format: auto             # eslint-json | ruff-json | text (file:line:col: message)
        # plugin: node             # which plugin's prepared sandbox (dependencies) to run in
        exclude_rules: []          # rule ids to skip
        limit: 20                  # max reports (one report per rule + file)

The linter runs in the plugin's prepared Docker image, where the project's dependencies
(and so its linter and lint config) are already installed. Only error-level findings count.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from qap import progress
from qap.models import BugReport

OUT = ".qap-lint.out"
ESLINT_CONFIGS = [".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml", ".eslintrc.yaml",
                  "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs", "eslint.config.ts"]


def detect(repo: Path) -> tuple[str, str] | None:
    """(command, format) for the linter this repo already uses, or None."""
    pkg = repo / "package.json"
    has_eslint_cfg = any((repo / f).is_file() for f in ESLINT_CONFIGS)
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text())
        except ValueError:
            data = {}
        deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
        if "eslint" in deps and (has_eslint_cfg or "eslintConfig" in data):
            return f"npx --no-install eslint . -f json -o {OUT} --quiet", "eslint-json"
    py_text = " ".join((repo / f).read_text(errors="replace") for f in
                       ("pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.cfg")
                       if (repo / f).is_file())
    if re.search(r"\bruff\b", py_text) or (repo / "ruff.toml").is_file() or (repo / ".ruff.toml").is_file():
        return f"ruff check . --output-format json --output-file {OUT} --exit-zero", "ruff-json"
    if re.search(r"\bflake8\b", py_text) or (repo / ".flake8").is_file():
        return f"flake8 . --output-file {OUT} --exit-zero", "text"
    return None


Finding = dict[str, Any]  # {rule, file, line, col, message}


def parse(text: str, fmt: str, repo_prefix: str = "/workspace/") -> list[Finding]:
    def rel(p: str) -> str:
        return p.split(repo_prefix, 1)[-1].lstrip("./") if p else p

    out: list[Finding] = []
    if fmt == "eslint-json":
        for f in json.loads(text or "[]"):
            for m in f.get("messages", []):
                if m.get("severity", 2) >= 2:
                    out.append({"rule": m.get("ruleId") or "parse-error", "file": rel(f.get("filePath", "")),
                                "line": m.get("line"), "col": m.get("column"), "message": m.get("message", "")})
    elif fmt == "ruff-json":
        for m in json.loads(text or "[]"):
            loc = m.get("location") or {}
            out.append({"rule": m.get("code") or "ruff", "file": rel(m.get("filename", "")), "line": loc.get("row"),
                        "col": loc.get("column"), "message": m.get("message", "")})
    else:  # file:line[:col]: [CODE] message  (flake8, pylint --output-format=parseable, tsc, mypy, ...)
        for ln in text.splitlines():
            m = re.match(r"^(.+?):(\d+)(?::(\d+))?:\s*(?:(?:error|warning)\s*)?([A-Z]+\d+|[\w-]+(?=:))?:?\s*(.*)$", ln)
            if m:
                out.append({"rule": m.group(4) or "lint", "file": rel(m.group(1)), "line": int(m.group(2)),
                            "col": int(m.group(3)) if m.group(3) else None, "message": m.group(5).strip()})
    return out


def to_reports(findings: list[Finding], opts: dict[str, Any], tool: str) -> list[BugReport]:
    skip = set(opts.get("exclude_rules") or [])
    groups: dict[tuple[str, str], list[Finding]] = {}
    for f in findings:
        if f["rule"] in skip or not f["file"]:
            continue
        groups.setdefault((f["rule"], f["file"]), []).append(f)
    reports = []
    for (rule, file), items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        rid = "LINT-" + hashlib.sha1(f"{rule}|{file}".encode()).hexdigest()[:8]
        first = items[0]
        more = f" (+{len(items) - 1} more)" if len(items) > 1 else ""
        body = "\n".join([
            f"Found by the project's own linter ({tool}), rule `{rule}`. A lint error is not always a bug: "
            "reproduce it with a test that shows wrong behaviour, or mark it not a bug.", "",
            "## Locations", *[f"- `{file}:{i['line']}`: {i['message']}" for i in items[:20]],
        ])
        reports.append(BugReport(id=rid, title=f"{rule} in {file}:{first['line']}: {first['message'][:100]}{more}"[:200],
                                 body=body, source=f"lint:{file}:{first['line']}"))
    return reports[: int(opts.get("limit", 20))]


def run_lint(deps: Any, opts: dict[str, Any], run_id: str | None) -> list[BugReport]:
    repo = deps.project.repo_path
    command, fmt = opts.get("command"), opts.get("format", "auto")
    if not command or command == "auto":
        found = detect(repo)
        if not found:
            raise ValueError("lint source: no linter configured in this repo (ESLint, ruff or flake8); "
                             "set `command:` to run another one")
        command, fmt = found
    elif fmt == "auto":
        fmt = "eslint-json" if "eslint" in command else "ruff-json" if "ruff" in command else "text"
    plugin = deps.plugin_named(opts["plugin"]) if opts.get("plugin") else deps.plugin
    ctx = deps.ctx(plugin, run_id)
    tool = command.split()[2] if command.startswith("npx") else command.split()[0]
    progress.doing(f"Running the project's linter in Docker: {tool}")
    with plugin._workspace(ctx, {}) as tmp:
        ws = Path(tmp) / "ws"
        res = ctx.sandbox.run(command, ws, timeout_s=int(opts.get("timeout_s", 900)))
        out = ws / OUT
        text = out.read_text(errors="replace") if out.is_file() else res.output
    try:
        findings = parse(text, fmt)
    except ValueError as e:
        raise RuntimeError(f"lint output could not be read ({fmt}, exit {res.exit_code}): {res.output[-600:]}") from e
    if not findings and res.exit_code not in (0, 1):
        raise RuntimeError(f"linter failed (exit {res.exit_code}): {res.output[-600:]}")
    reports = to_reports(findings, opts, tool)
    progress.step(f"  Linter ({tool}): {len(findings)} error(s) in "
                  f"{len({f['file'] for f in findings})} file(s) → {len(reports)} report(s)")
    return reports
