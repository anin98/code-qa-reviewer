"""Stage 10: Agentic MD — apply the G4 decisions, render one self-contained spec per approved fix."""

from __future__ import annotations

from langgraph.runtime import Runtime

from qap.artifacts import render
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.models import AgenticSpec, GateDecision, SolutionOption, VerifiedBug


def apply_g4(state: PipelineState, d: Deps) -> None:
    project, run_id = d.project.project, state["run_id"]
    for raw in state.get("g4_decisions", []):
        dec = GateDecision.model_validate(raw)
        d.store.record_gate_event(run_id, dec)
        for opt in dec.edited_options:
            d.store.put_solution(project, run_id, opt)
    for bug_id, dec in state.get("g4", {}).items():
        status = {"approve": "approved", "wontfix": "wontfix", "needs-human": "needs-human"}[dec["action"]]
        d.store.set_bug_status(project, bug_id, status)


def render_spec(d: Deps, bug: VerifiedBug, solution: SolutionOption, out_of_scope: str = "") -> str:
    feature = None  # phase 3: look up bug.feature_id in the feature list
    return render(
        "agentic_spec.md.j2",
        bug=bug,
        solution=solution,
        repo=d.project.forge.repo or d.project.project,
        branch=d.project.resolved_base_branch(),
        feature_name=feature.name if feature else "n/a",
        entry_points=", ".join(feature.entry_points) if feature else "n/a",
        description=bug.description or bug.title,
        failure_lines=bug.evidence.failure_output.splitlines() or ["(none recorded)"],
        suite_command=d.suite_command,
        out_of_scope=out_of_scope or "Anything not needed to make the reproduction test pass.",
    )


def spec_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    project, run_id = d.project.project, state["run_id"]
    apply_g4(state, d)
    specs: dict[str, str] = {}
    spec_dir = d.run_dir(run_id) / "specs"
    spec_dir.mkdir(parents=True, exist_ok=True)
    for bug_id, dec in state.get("g4", {}).items():
        if dec["action"] != "approve":
            continue
        bug = d.store.get_bug(project, bug_id)
        sol = next(o for o in d.store.list_solutions(project, run_id, bug_id) if o.id == dec["solution_id"])
        path = spec_dir / f"{bug_id}.md"
        path.write_text(render_spec(d, bug, sol, dec.get("out_of_scope", "")))
        d.store.put_spec(project, run_id, AgenticSpec(bug_id=bug_id, chosen_solution_id=sol.id, path=str(path)))
        specs[bug_id] = str(path)
    return {"specs": specs, "funnel": {**state.get("funnel", {}), "approved_g4": len(specs)}}
