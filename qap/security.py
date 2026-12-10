"""`security` bug source: scan the target's code for security problems and turn findings into
bug reports for the right lane. Works for any language.

    bug_sources:
      - type: security
        # tools: [gitleaks, semgrep]      # default: both
        # severities: [ERROR, CRITICAL, HIGH]   # Semgrep levels that count
        # exclude_rules: []               # rule ids to skip (either tool)
        # paths: [src]                    # Semgrep: only these folders (default: whole repo)
        limit: 20

- gitleaks: secrets (API keys, passwords, private keys) in any commit of the git history.
  Secrets are redacted before anything is stored or shown to the LLM. A secret that was ever
  committed must be rotated, even if a later commit removed it.
- Semgrep: code patterns such as injection, XSS sinks, unsafe eval, weak crypto, using the
  registry's default rule pack, which is baked into the qap-sandbox image at build time. The
  scan runs with no network, so your code never leaves the machine.

Both run in the qap-sandbox image on a copy of the committed tree (gitleaks also reads the
history, mounted read-only). Findings still go through reproduction: a report only becomes a
bug when a test shows the problem.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from qap import progress
from qap.models import BugReport

GITLEAKS_OUT = ".qap-gitleaks.json"
SEMGREP_OUT = ".qap-semgrep.json"
SEMGREP_RULES = "/opt/semgrep/default.yml"
DEFAULT_SEVERITIES = ["ERROR", "CRITICAL", "HIGH"]


def _rid(prefix: str, key: str) -> str:
    return f"{prefix}-" + hashlib.sha1(key.encode()).hexdigest()[:8]


def parse_gitleaks(text: str) -> list[dict[str, Any]]:
    data = json.loads(text or "[]") or []
    return [{"rule": f.get("RuleID", "secret"), "description": f.get("Description", ""), "file": f.get("File", ""),
             "line": f.get("StartLine"), "commit": (f.get("Commit") or "")[:10], "date": (f.get("Date") or "")[:10]}
            for f in data]


def parse_semgrep(text: str, severities: list[str]) -> list[dict[str, Any]]:
    data = json.loads(text or "{}") or {}
    want = {s.upper() for s in severities}
    out = []
    for r in data.get("results", []):
        ex = r.get("extra") or {}
        sev = str(ex.get("severity", "")).upper()
        if want and sev not in want:
            continue
        meta = ex.get("metadata") or {}
        cwe = meta.get("cwe")
        out.append({"rule": r.get("check_id", "semgrep"), "file": str(r.get("path", "")).removeprefix("/workspace/"),
                    "line": (r.get("start") or {}).get("line"), "severity": sev,
                    "message": " ".join(str(ex.get("message", "")).split()),
                    "cwe": ", ".join(cwe) if isinstance(cwe, list) else (cwe or ""),
                    "refs": (meta.get("references") or [])[:2]})
    return out


def to_reports(leaks: list[dict[str, Any]], sast: list[dict[str, Any]], opts: dict[str, Any]) -> list[BugReport]:
    skip = set(opts.get("exclude_rules") or [])
    reports: list[BugReport] = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for f in leaks:
        if f["rule"] not in skip:
            groups.setdefault((f["rule"], f["file"]), []).append(f)
    for (rule, file), items in groups.items():
        where = "\n".join(f"- `{file}:{i['line']}` in commit {i['commit']} ({i['date']})" for i in items[:10])
        body = "\n".join([
            "Found automatically by gitleaks (secret scanner) in the git history. The secret value is redacted.", "",
            "## Actual", f"A {items[0]['description'] or rule} is committed:", where, "",
            "## Expected", "No secrets in the repository or its history. Secrets come from environment variables "
            "or a secret store, and any secret that was committed is rotated.", "",
            "## How a test can check this",
            f"Read `{file}` and expect it not to contain a value matching the `{rule}` pattern (check the pattern, "
            "never write the secret into the test). If the file no longer has it, the finding is history-only: "
            "say so; the fix is rotating the key.",
        ])
        reports.append(BugReport(id=_rid("SECRET", f"{rule}|{file}"), title=f"Secret committed ({rule}) in {file}"[:200],
                                 body=body, source=f"security:gitleaks:{file}"))
    sgroups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for f in sast:
        if f["rule"] not in skip:
            sgroups.setdefault((f["rule"], f["file"]), []).append(f)
    for (rule, file), items in sgroups.items():
        f0 = items[0]
        short = rule.split(".")[-1]
        lines = ", ".join(str(i["line"]) for i in items[:10])
        body = "\n".join([
            "Found automatically by Semgrep (security code scan).", "",
            "## Actual", f"`{file}` line(s) {lines}: {f0['message']}",
            *([f"CWE: {f0['cwe']}"] if f0["cwe"] else []), *[f"Reference: {r}" for r in f0["refs"]], "",
            "## Expected", "The code handles untrusted input safely (see the rule and references above).", "",
            "## How a test can check this",
            "Call the code with attacker-controlled input (for example `<img src=x onerror=alert(1)>`, `' OR 1=1 --`, "
            "`../../etc/passwd`) and assert it is escaped, rejected or has no effect.",
        ])
        reports.append(BugReport(id=_rid("SAST", f"{rule}|{file}"),
                                 title=f"Security ({f0['severity'].lower()}): {short} in {file}"[:200],
                                 body=body, source=f"security:semgrep:{file}:{f0['line']}"))
    return reports[: int(opts.get("limit", 20))]


def run_security(deps: Any, opts: dict[str, Any], run_id: str | None = None, sandbox: Any = None) -> list[BugReport]:
    from qap.workspace import copy_tree_snapshot

    repo = deps.project.repo_path
    tools = [t.lower() for t in (opts.get("tools") or ["gitleaks", "semgrep"])]
    if sandbox is None:
        from qap.sandbox import DockerSandbox

        sandbox = DockerSandbox(opts.get("image") or deps.project.sandbox.image or deps.settings.sandbox_image)
    leaks: list[dict[str, Any]] = []
    sast: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="qap-security-") as tmp:
        ws = copy_tree_snapshot(repo, Path(tmp) / "ws")
        os.chmod(ws, 0o777)
        if "gitleaks" in tools:
            progress.doing("Scanning git history for committed secrets (gitleaks)")
            cmd = (f"git config --global --add safe.directory '*' && gitleaks git /repo --redact --no-banner "
                   f"--exit-code 0 --report-format json --report-path /workspace/{GITLEAKS_OUT}")
            res = sandbox.run(cmd, ws, mounts={str(repo): "/repo"}, timeout_s=int(opts.get("timeout_s", 900)))
            out = ws / GITLEAKS_OUT
            if not out.is_file():
                raise RuntimeError(f"gitleaks failed (exit {res.exit_code}): {res.output[-600:]}")
            leaks = parse_gitleaks(out.read_text())
        if "semgrep" in tools:
            progress.doing("Scanning code for security problems (Semgrep, offline)")
            targets = " ".join(str(p) for p in (opts.get("paths") or ["."]))
            cmd = (f"if [ -s {SEMGREP_RULES} ]; then CFG={SEMGREP_RULES}; else CFG=p/default; fi; "
                   f"semgrep scan --config $CFG --metrics off --quiet --json --output {SEMGREP_OUT} "
                   f"--exclude node_modules --exclude 'tests/qap' {targets}")
            # Network only if the rules weren't baked into the image (older image).
            res = sandbox.run(cmd, ws, network=bool(opts.get("network", False)), timeout_s=int(opts.get("timeout_s", 900)))
            out = ws / SEMGREP_OUT
            if not out.is_file():
                raise RuntimeError(f"semgrep failed (exit {res.exit_code}): {res.output[-600:]}. If the image was "
                                   "built without rules, rebuild qap-sandbox or set `network: true` on this source.")
            sast = parse_semgrep(out.read_text(), opts.get("severities") or DEFAULT_SEVERITIES)
    reports = to_reports(leaks, sast, opts)
    progress.step(f"  Security scan: {len(leaks)} secret(s) in history, {len(sast)} code finding(s) → "
                  f"{len(reports)} report(s)")
    return reports
