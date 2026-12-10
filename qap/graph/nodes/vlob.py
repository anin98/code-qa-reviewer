"""Stage 8: VLOB — select the verified bugs this run will carry to a fix."""

from __future__ import annotations

from langgraph.runtime import Runtime

from qap.artifacts import render, write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState


def vlob_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    project = d.project.project
    if state.get("bug_ids") or state.get("vlob_scope") == "run":
        bugs = [b for b in (d.store.get_bug(project, i) for i in state["bug_ids"]) if b]
        skipped = [b.id for b in bugs if b.status != "verified"]
        if skipped:
            print(f"[qap] skipping bugs not in 'verified' status: {', '.join(skipped)}")
        bugs = [b for b in bugs if b.status == "verified"]
    else:
        bugs = d.store.list_bugs(project, ["verified"])
    run_dir = d.run_dir(state["run_id"])
    write_pair(run_dir, "08_vlob", render("vlob.md.j2", project=project, run_id=state["run_id"], bugs=bugs), bugs)
    return {"bug_ids": [b.id for b in bugs], "funnel": {**state.get("funnel", {}), "vlob_entries": len(bugs)}}
