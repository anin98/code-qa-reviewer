"""Right lane (reactive): stage 5 Simulation & Reproduction → 6 Info (G3)."""

from __future__ import annotations

from langgraph.runtime import Runtime

from qap import progress
from qap.artifacts import write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.mdformat import render_items
from qap.models import Candidate, GateDecision, ReportOutcome, ReproReview
from qap.sandbox import trim
from qap.sources import load_reports

MAX_G3_LOOPS = 2


def repro_md(run_id: str, outcomes: list[ReportOutcome]) -> str:
    head = (f"# Info: reproduction evidence — run {run_id}\n\n**Gate G3.** For each reproduced report, check the "
            "test reproduces the *reported* behaviour. Keep `[x]` to accept; untick and write `#### reviewer_notes` "
            f"to send it back to reproduction (max {MAX_G3_LOOPS} times); untick with no notes to reject it. "
            f"Then `qap review {run_id} G3 --edit` (or `--approve`, or `--reject --bug BR-001 --reason \"notes\"` "
            "to send back).\n\n")
    review = [o for o in outcomes if o.status == "reproduced"]
    other = [o for o in outcomes if o.status != "reproduced"]
    parts = [head]
    for o in review:
        item = ReproReview(id=o.report.id, title=o.report.title, status=o.status, reviewer_notes=o.reviewer_notes)
        parts.append(render_items([item], title_field="title", inline=["status"], blocks=["reviewer_notes"]).rstrip())
        c = o.candidate
        # *_readonly blocks are shown for review and ignored when the file is re-parsed.
        parts.append(f"#### report_readonly\n{o.report.body}\n")
        if c:
            parts.append(f"#### test_readonly\n`{c.test.path}`\n```\n{c.test.content}\n```\n")
            parts.append(f"#### failure_readonly\n```\n{trim(c.first_output, 2500)}\n```\n")
    if other:
        parts.append("\n---\n# Not reproduced / rejected (no action needed)\n")
        for o in other:
            parts.append(f"- **{o.report.id}** ({o.status}): {o.report.title} — {o.reason}")
    return "\n".join(parts) + "\n"


def reports_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    run_id = state["run_id"]
    funnel = dict(state.get("funnel", {}))
    outcomes = {o.report.id: o for o in d.store.list_items(run_id, "report", ReportOutcome)}
    todo = state.get("reports_todo")
    if todo is None:  # first pass: load sources, skip reports already in the VLOB
        known = {oid for b in d.store.list_bugs(d.project.project) for oid in b.origin_ids + b.duplicates}
        source_errors: list[str] = []
        reports = load_reports(d.project, source_errors, deps=d, run_id=run_id)
        for e in source_errors:
            progress.step(f"  ⚠ Bug source failed: {e}"[:300])
        if source_errors:
            funnel["source_errors"] = len(source_errors)
            d.store.set_run_status(run_id, "running", {"source_errors": source_errors})
        cap = d.project.max_items.get("reports", 30)
        fresh = [r for r in reports if r.id not in known][:cap]
        funnel["reports"] = len(fresh)
        funnel["reports_already_known"] = len(reports) - len(fresh)
        for r in fresh:
            outcomes[r.id] = ReportOutcome(report=r)
        todo = [r.id for r in fresh]
    notes = state.get("g3_notes", {})
    budget = d.project.budgets.reproduce
    names = {p.name for p in d.plugins}
    ctxs: dict[str, object] = {}
    for rid in todo:
        o = outcomes[rid]
        # A report can name the plugin that suits it (crawler findings → web/Playwright); else the primary one.
        plugin = d.plugin_named(o.report.plugin) if o.report.plugin in names else d.plugin
        ctx = ctxs.setdefault(plugin.name, d.ctx(plugin, run_id))
        o.reviewer_notes = notes.get(rid, o.reviewer_notes)
        try:
            res = plugin.reproduce(ctx, o.report, notes=o.reviewer_notes, max_iterations=budget.max_attempts)
        except Exception as e:
            o.status, o.reason = "parked", f"reproduction crashed: {type(e).__name__}: {e}"[:400]
            d.store.put_item(run_id, "report", o, id_field="report")
            continue
        o.attempts += res.attempts
        o.reason = res.reason
        if res.verdict == "reproduced" and res.test and res.evidence:
            o.status = "reproduced"
            o.candidate = Candidate(id=f"CR-{rid}", source="right_lane", origin_ids=[rid],
                                    title=res.title or o.report.title, description=res.description, test=res.test,
                                    first_output=res.evidence.failure_output, plugin=plugin.name)
        elif res.verdict == "not_a_bug":
            o.status = "not_a_bug"
        else:
            o.status = "not_reproduced"  # parked: a human can write the test and `qap import-bug`
            o.reason = f"{res.verdict}: {res.reason}"
        d.store.put_item(run_id, "report", o, id_field="report")
    all_outcomes = sorted(outcomes.values(), key=lambda o: o.report.id)
    path = write_pair(d.run_dir(run_id), "06_repro", repro_md(run_id, all_outcomes), all_outcomes)
    n = sum(1 for o in all_outcomes if o.status == "reproduced")
    if n:
        d.notifier.gate_waiting(run_id=run_id, gate_id="G3", summary=f"{n} report(s) reproduced",
                                artifact_path=str(path))
    funnel["reproduced"] = sum(1 for o in all_outcomes if o.status in ("reproduced", "approved"))
    return {"reports_todo": [], "funnel": funnel}


def apply_g3_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    """Side effects of G3 (kept out of the gate node, which may replay)."""
    d = runtime.context
    run_id = state["run_id"]
    for raw in state.get("g3_decisions", []):
        d.store.record_gate_event(run_id, GateDecision.model_validate(raw))
    outcomes = {o.report.id: o for o in d.store.list_items(run_id, "report", ReportOutcome)}
    todo: list[str] = []
    notes: dict[str, str] = {}
    approved: list[str] = []
    for rid, dec in state.get("g3", {}).items():
        o = outcomes[rid]
        if dec["action"] == "approve":
            o.status = "approved"
            approved.append(o.candidate.id)
            d.store.put_item(run_id, "candidate", o.candidate)
        elif dec["action"] == "sendback" and o.loops < MAX_G3_LOOPS:
            o.loops += 1
            o.reviewer_notes = dec.get("notes", "")
            notes[rid] = o.reviewer_notes
            todo.append(rid)
        elif dec["action"] == "sendback":
            o.status, o.reason = "parked", f"G3 sent back {MAX_G3_LOOPS} times; parked for a human"
        else:
            o.status, o.reason = "rejected_g3", dec.get("notes") or "rejected at G3"
        d.store.put_item(run_id, "report", o, id_field="report")
    return {"reports_todo": todo, "g3_notes": notes, "g3": {}, "g3_decisions": [],
            "candidate_ids": state.get("candidate_ids", []) + approved}
