"""Human-in-the-loop gates (spec §4) as LangGraph interrupt nodes.

A gate node is pure apart from `interrupt()`: LangGraph re-executes the node
from the top on every resume, replaying earlier resume values in order, so all
side effects (DB status changes, closing PRs, audit events) happen in the node
*after* the gate. A gate may interrupt several times: a decision can cover a
subset of the pending items (`bug_ids`), and the gate asks again for the rest.
Notifications go out once per stage, from the node *before* the gate.
"""

from __future__ import annotations

from typing import Any

from langgraph.runtime import Runtime
from langgraph.types import interrupt

from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.models import GateDecision

OPTIONS = ["approve", "edit", "reject"]


def gate_payload(gate_id: str, run_id: str, artifact_path: str, summary: str, pending: list[str]) -> dict[str, Any]:
    return {"gate_id": gate_id, "run_id": run_id, "artifact_path": artifact_path, "summary": summary,
            "options": OPTIONS, "pending": pending}


def _targets(dec: GateDecision, pending: list[str]) -> list[str]:
    if dec.bug_ids is None:
        return list(pending)
    unknown = set(dec.bug_ids) - set(pending)
    if unknown:
        raise ValueError(f"{dec.gate_id}: {sorted(unknown)} not pending at this gate (pending: {pending})")
    return list(dec.bug_ids)


# ------------------------------------------------------------------------- G4


def gate_g4(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    project, run_id = d.project.project, state["run_id"]
    pending = list(state.get("bug_ids", []))
    options = {b: d.store.list_solutions(project, run_id, b) for b in pending}
    decisions: dict[str, dict[str, Any]] = {}
    raw: list[dict[str, Any]] = []

    # Auto-approve policy (off by default): gates.auto_approve.G4.risk: [low]
    allowed = (d.project.gates.get("auto_approve") or {}).get("G4", {}).get("risk") or []
    if allowed:
        auto = [b for b in pending if options[b] and options[b][0].risk in allowed]
        if auto:
            dec = GateDecision(gate_id="G4", action="approve", bug_ids=auto, reviewer="auto-policy",
                               choices={b: options[b][0].id for b in auto})
            raw.append(dec.model_dump(mode="json"))
            for b in auto:
                decisions[b] = {"action": "approve", "solution_id": options[b][0].id, "reason": "auto-policy"}
            pending = [b for b in pending if b not in auto]

    artifact = str(d.run_dir(run_id) / "09_solutions.md")
    while pending:
        n_opts = sum(len(options[b]) for b in pending)
        resume = interrupt(gate_payload("G4", run_id, artifact,
                                        f"Pick one fix approach for each of {len(pending)} bug(s) ({n_opts} options).",
                                        pending))
        dec = GateDecision.model_validate(resume)
        raw.append(dec.model_dump(mode="json"))
        targets = _targets(dec, pending)
        edited = {o.id: o for o in dec.edited_options}
        for b in targets:
            if dec.action == "reject":
                decisions[b] = {"action": "wontfix", "reason": dec.reason}
                continue
            if dec.action == "edit":
                chosen = dec.choices.get(b)
                valid = chosen and (chosen in edited or any(o.id == chosen for o in options[b]))
            else:  # approve: explicit --choice, else the recommended (first) option
                chosen = dec.choices.get(b) or (options[b][0].id if options[b] else None)
                valid = chosen and any(o.id == chosen for o in options[b])
            if valid:
                decisions[b] = {"action": "approve", "solution_id": chosen, "reason": dec.reason,
                                "out_of_scope": dec.out_of_scope}
            else:
                decisions[b] = {"action": "needs-human", "reason": dec.reason or "no fix option chosen at G4"}
        pending = [b for b in pending if b not in targets]
    return {"g4": decisions, "g4_decisions": raw}


# ------------------------------------------------------------------------- G5


def gate_g5(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    run_id = state["run_id"]
    prs = {b: o["pr"] for b, o in state.get("outcomes", {}).items() if o.get("pr")}
    pending = sorted(prs)
    decisions: dict[str, dict[str, Any]] = {}
    raw: list[dict[str, Any]] = []
    artifact = str(d.run_dir(run_id) / "11_execution.md")
    while pending:
        listing = "; ".join(f"{b}: {prs[b]['url']}" for b in pending)
        resume = interrupt(gate_payload("G5", run_id, artifact,
                                        f"Review {len(pending)} PR(s) on the forge: {listing}", pending))
        dec = GateDecision.model_validate(resume)
        if dec.action == "edit":
            raise ValueError("G5 has no edit action: request changes on the forge, then approve or reject")
        raw.append(dec.model_dump(mode="json"))
        targets = _targets(dec, pending)
        for b in targets:
            decisions[b] = {"action": dec.action, "reason": dec.reason}
        pending = [b for b in pending if b not in targets]
    return {"g5": decisions, "g5_decisions": raw}


# ------------------------------------------------------------------------- G1

MAX_G1_LOOPS = 3


def gate_g1(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    """Feature list review: approve, edit (features re-parsed from 01_features.md), or reject → re-extract."""
    d = runtime.context
    run_id = state["run_id"]
    from qap.models import Feature

    feats = d.store.list_items(run_id, "feature", Feature)
    resume = interrupt(gate_payload("G1", run_id, str(d.run_dir(run_id) / "01_features.md"),
                                    f"Review {len(feats)} feature(s): correct, complete, in scope?",
                                    [f.id for f in feats]))
    dec = GateDecision.model_validate(resume)
    raw = state.get("g1_decisions", []) + [dec.model_dump(mode="json")]
    out: dict[str, Any] = {"g1_decisions": raw, "g1_action": dec.action}
    if dec.action == "edit":
        out["g1_edited"] = dec.edited_items
    elif dec.action == "reject":
        out["g1_notes"] = dec.reason or "Reviewer rejected the feature list without notes; re-check coverage."
        out["g1_loops"] = state.get("g1_loops", 0) + 1
    return out


# ------------------------------------------------------------------------- G2


def gate_g2(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    """Hypothesis review. Auto-approve policy (gates.auto_approve.G2.risk) keeps matching items without asking."""
    d = runtime.context
    run_id = state["run_id"]
    from qap.models import BugHypothesis

    hyps = d.store.list_items(run_id, "hypothesis", BugHypothesis)
    pending = [h.id for h in hyps]
    kept: list[str] = []
    edited: list[dict] = []
    raw: list[dict[str, Any]] = []
    allowed = (d.project.gates.get("auto_approve") or {}).get("G2", {}).get("risk") or []
    if allowed:
        auto = [h.id for h in hyps if h.risk in allowed]
        if auto:
            raw.append(GateDecision(gate_id="G2", action="approve", bug_ids=auto, reviewer="auto-policy")
                       .model_dump(mode="json"))
            kept += auto
            pending = [p for p in pending if p not in auto]
    artifact = str(d.run_dir(run_id) / "03_hypotheses.md")
    while pending:
        resume = interrupt(gate_payload("G2", run_id, artifact,
                                        f"Choose which of {len(pending)} hypothesis(es) to test.", pending))
        dec = GateDecision.model_validate(resume)
        raw.append(dec.model_dump(mode="json"))
        targets = _targets(dec, pending)
        if dec.action == "approve":
            kept += targets
        elif dec.action == "edit":
            keep = {i["id"] for i in dec.edited_items}
            kept += [t for t in targets if t in keep]
            edited += [i for i in dec.edited_items if i["id"] in targets]
        pending = [p for p in pending if p not in targets]
    return {"g2_kept": kept, "g2_edited": edited, "g2_decisions": raw}


# ------------------------------------------------------------------------- G3


def gate_g3(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    """Reproduction review. approve → validation; reject/send back with notes → reproduce again
    (max 2 loops, then parked); edit → per-report choice parsed from 06_repro.md."""
    d = runtime.context
    run_id = state["run_id"]
    from qap.models import ReportOutcome

    pending = [o.report.id for o in d.store.list_items(run_id, "report", ReportOutcome) if o.status == "reproduced"]
    decisions: dict[str, dict[str, Any]] = {}
    raw: list[dict[str, Any]] = []
    artifact = str(d.run_dir(run_id) / "06_repro.md")
    while pending:
        resume = interrupt(gate_payload("G3", run_id, artifact,
                                        f"Check {len(pending)} reproduction(s) match the reported behaviour.",
                                        pending))
        dec = GateDecision.model_validate(resume)
        raw.append(dec.model_dump(mode="json"))
        targets = _targets(dec, pending)
        for rid in targets:
            if dec.action == "approve":
                decisions[rid] = {"action": "approve"}
            elif dec.action == "reject":
                decisions[rid] = {"action": "sendback", "notes": dec.notes.get(rid) or dec.reason}
            else:  # edit: choices[rid] in approve|sendback|reject
                choice = dec.choices.get(rid, "approve")
                decisions[rid] = {"action": choice, "notes": dec.notes.get(rid, "")}
        pending = [p for p in pending if p not in targets]
    return {"g3": decisions, "g3_decisions": raw}
