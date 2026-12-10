"""Apply G5 decisions and close the run with its funnel summary."""

from __future__ import annotations

from langgraph.runtime import Runtime

from qap.artifacts import write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.models import GateDecision, PullRequest

FUNNEL_ORDER = ["features", "hypotheses", "tests_written", "failing_tests", "reports", "reproduced", "validated",
                "merged_duplicates", "rejected", "vlob_entries", "solution_options", "approved_g4", "prs_opened",
                "prs_approved_g5"]


def finalize_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    project, run_id = d.project.project, state["run_id"]
    for raw in state.get("g5_decisions", []):
        d.store.record_gate_event(run_id, GateDecision.model_validate(raw))
    approved = 0
    for bug_id, dec in state.get("g5", {}).items():
        pr = PullRequest.model_validate(state["outcomes"][bug_id]["pr"])
        if dec["action"] == "approve":
            # Approved at G5 = a human accepted the PR. Merging stays a human action on the forge.
            d.store.set_bug_status(project, bug_id, "fixed")
            approved += 1
        else:
            pr = d.forge.close_pr(pr, f"Closed at qap gate G5: {dec.get('reason') or 'no reason given'}")
            d.store.put_pr(project, run_id, pr)
            d.store.set_bug_status(project, bug_id, "needs-human")
    funnel = {**state.get("funnel", {}), "prs_approved_g5": approved}
    lines = [f"# Run summary — {run_id}", "", "| Stage | Count |", "|---|---|"]
    lines += [f"| {k} | {funnel[k]} |" for k in FUNNEL_ORDER if k in funnel]
    write_pair(d.run_dir(run_id), "99_summary", "\n".join(lines) + "\n", funnel)
    d.store.set_run_status(run_id, "done", {"funnel": funnel})
    return {"funnel": funnel}
