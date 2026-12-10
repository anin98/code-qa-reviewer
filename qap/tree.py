"""Read model for the UI's feature tree and reproduction views.

Module → feature → bug hypothesis → generated test result → candidate → verified bug,
plus the right lane's bug reports with their reproduction outcome.
Built from the run's stored items and 04_testing.json; read-only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from qap.models import BugHypothesis, Candidate, Feature, ReportOutcome, module_of


def _test_results(run_dir: Path) -> list[dict[str, Any]]:
    p = run_dir / "04_testing.json"
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text())
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _result(t: dict[str, Any]) -> str:
    return "failed" if t.get("failed") else ("passed" if t.get("exit_code") == 0 else "error")


def _cand(c: Candidate | None) -> dict[str, Any] | None:
    if not c:
        return None
    return {"id": c.id, "status": c.status, "reason": c.reason, "bug_id": c.bug_id}


def build_tree(store: Any, run_id: str, run_dir: Path) -> dict[str, Any]:
    features = store.list_items(run_id, "feature", Feature)
    hyps = store.list_items(run_id, "hypothesis", BugHypothesis)
    cands = store.list_items(run_id, "candidate", Candidate)
    reports = store.list_items(run_id, "report", ReportOutcome)
    tests = _test_results(run_dir)

    test_by_hyp = {t["hypothesis_id"]: t for t in tests if t.get("hypothesis_id")}
    cand_by_hyp: dict[str, Candidate] = {}
    cand_by_id = {c.id: c for c in cands}
    for c in cands:
        for o in c.origin_ids:
            cand_by_hyp[o.split("@")[0]] = c

    def hyp_view(h: BugHypothesis) -> dict[str, Any]:
        t = test_by_hyp.get(h.id)
        return {
            **h.model_dump(mode="json"),
            "test": {"path": t["path"], "result": _result(t), "exit_code": t.get("exit_code"),
                     "output": t.get("output", "")} if t else None,
            "candidate": _cand(cand_by_hyp.get(h.id)),
        }

    hyps_by_feature: dict[str, list[BugHypothesis]] = {}
    for h in hyps:
        hyps_by_feature.setdefault(h.feature_id or "", []).append(h)

    modules: dict[str, dict[str, Any]] = {}

    def module(name: str) -> dict[str, Any]:
        return modules.setdefault(name, {"name": name, "features": [],
                                         "counts": {"features": 0, "hypotheses": 0, "tested": 0, "failing": 0,
                                                    "bugs": 0}})

    for f in features:
        m = module(f.module or (module_of(f.source_refs[0]) if f.source_refs else "(root)"))
        hv = [hyp_view(h) for h in hyps_by_feature.get(f.id, [])]
        m["features"].append({**f.model_dump(mode="json"), "hypotheses": hv})
        c = m["counts"]
        c["features"] += 1
        c["hypotheses"] += len(hv)
        c["tested"] += sum(1 for h in hv if h["test"])
        c["failing"] += sum(1 for h in hv if h["test"] and h["test"]["result"] == "failed")
        c["bugs"] += sum(1 for h in hv if (h["candidate"] or {}).get("bug_id"))

    orphan = [hyp_view(h) for h in hyps if (h.feature_id or "") not in {f.id for f in features}]
    tested_hyps = set(test_by_hyp)
    checks = [{"path": t["path"], "result": _result(t), "exit_code": t.get("exit_code"), "output": t.get("output", ""),
               "candidate": _cand(next((c for c in cands if t["path"] in c.origin_ids), None))}
              for t in tests if not t.get("hypothesis_id") or t["hypothesis_id"] not in tested_hyps]

    repro = []
    for o in reports:
        c = cand_by_id.get(o.candidate.id) if o.candidate else None
        c = c or o.candidate
        repro.append({
            "id": o.report.id, "title": o.report.title, "source": o.report.source, "body": o.report.body,
            "status": o.status, "reason": o.reason, "attempts": o.attempts, "reviewer_notes": o.reviewer_notes,
            "test": {"path": c.test.path, "command": c.test.command, "content": c.test.content,
                     "output": c.first_output} if c else None,
            "candidate": _cand(c),
        })

    return {
        "modules": sorted(modules.values(), key=lambda m: m["name"]),
        "unassigned_hypotheses": orphan,
        "other_checks": checks,
        "reports": repro,
        "totals": {"modules": len(modules), "features": len(features), "hypotheses": len(hyps),
                   "tests": len(tests), "failing": sum(1 for t in tests if t.get("failed")),
                   "reports": len(reports),
                   "reproduced": sum(1 for o in reports if o.status in ("reproduced", "approved"))},
    }
