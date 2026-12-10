"""Stage 7: Validation & Triage — the box every candidate bug passes before the VLOB.

  (a) re-run the failing test `validation.flaky_runs` times in a fresh sandbox workspace;
      any pass or error rejects it (flaky / not evidence)
  (b) dedupe: identical normalised failure signature → merge without asking the LLM;
      otherwise the triage LLM compares it with known bugs and this batch
  (c) the triage LLM also rejects failures that come from a wrong expectation in the
      test (the code does what it documents) and assigns severity + root-cause guess
"""

from __future__ import annotations

from langgraph.runtime import Runtime

from qap.artifacts import write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.models import Candidate, TriageVerdict, VerifiedBug
from qap.sandbox import trim
from qap.validation.failure import NotReproduced, verify_failure
from qap.validation.signature import signature, test_targets


def validate_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    run_id, project = state["run_id"], d.project.project
    cands = {c.id: c for c in d.store.list_items(run_id, "candidate", Candidate)}
    batch = [cands[i] for i in state.get("candidate_ids", []) if i in cands and cands[i].status == "pending"]
    graph = d.code_graph()
    symbols = {s.name for s in graph.symbols}

    sig_index: dict[str, str] = {}
    known: list[dict] = []
    for b in d.store.list_bugs(project):
        files = d.store.get_bug_files(project, b.id)
        sig = signature(b.evidence.failure_output, files.get(b.evidence.test_path, ""), symbols)
        if sig:
            sig_index.setdefault(sig, b.id)
        known.append({"id": b.id, "title": b.title, "root_cause": b.root_cause_guess})

    new_bugs: list[str] = []
    by_candidate: dict[str, str] = {}

    def merge(c: Candidate, bug_id: str, why: str) -> None:
        bug = d.store.get_bug(project, bug_id)
        for oid in c.origin_ids:
            if oid not in bug.duplicates and oid not in bug.origin_ids:
                bug.duplicates.append(oid)
        d.store.put_bug(project, bug)
        c.status, c.bug_id, c.reason = "merged", bug_id, why

    for c in batch:
        plugin = d.plugin_named(c.plugin) if c.plugin else d.plugin
        sb = d.project.sandbox
        files = {**plugin.support_files(d.project), c.test.path: c.test.content}
        try:
            ev = verify_failure(sandbox=d.sandbox_for(plugin), plugin=plugin, repo_path=d.project.repo_path,
                                files=files, test_path=c.test.path, test_command=c.test.command,
                                runs=d.project.validation.flaky_runs, setup=None, network=sb.network,
                                timeout_s=sb.timeout_s)
        except NotReproduced as e:
            c.status, c.reason = "rejected", f"flaky check: {e}"[:800]
            d.store.put_item(run_id, "candidate", c)
            continue
        c.signature = signature(ev.failure_output, c.test.content, symbols)
        if c.signature and c.signature in sig_index:
            merge(c, sig_index[c.signature], f"identical failure signature {c.signature}")
            d.store.put_item(run_id, "candidate", c)
            continue
        ctx = d.ctx(plugin, run_id)
        try:
            v = d.llm.structured("triage", {
                "candidate": c, "failure": trim(ev.failure_output, 3000), "known": known,
                "sources": plugin.sources_for(ctx, test_targets(c.test.content, symbols)),
            }, TriageVerdict, run_id=run_id, stage="07_triage",
                max_retries=d.project.budgets.solutions.max_llm_retries)
        except Exception as e:  # never drop: park with the reason
            c.status, c.reason = "parked", f"triage failed: {type(e).__name__}: {e}"[:500]
            d.store.put_item(run_id, "candidate", c)
            continue
        if not v.is_real_bug:
            c.status, c.reason = "rejected", f"not a bug: {v.reason}"
            d.store.put_item(run_id, "candidate", c)
            continue
        dup = v.duplicate_of
        target = by_candidate.get(dup or "") or (dup if dup and d.store.get_bug(project, dup) else None)
        if target:
            merge(c, target, f"duplicate of {target}: {v.reason}")
            d.store.put_item(run_id, "candidate", c)
            continue
        bug = VerifiedBug(id=d.store.new_bug_id(project), source=c.source, origin_ids=c.origin_ids, title=v.title,
                          severity=v.severity, root_cause_guess=v.root_cause_guess, evidence=ev,
                          description=c.description, feature_id=c.feature_id)
        d.store.put_bug(project, bug)
        for path, content in files.items():
            d.store.put_bug_file(project, bug.id, path, content)
        c.status, c.bug_id, c.reason = "verified", bug.id, v.reason
        d.store.put_item(run_id, "candidate", c)
        new_bugs.append(bug.id)
        by_candidate[c.id] = bug.id
        if c.signature:
            sig_index[c.signature] = bug.id
        known.append({"id": bug.id, "title": bug.title, "root_cause": bug.root_cause_guess})
        known.append({"id": c.id, "title": f"(candidate of {bug.id}) {c.title}", "root_cause": bug.root_cause_guess})

    lines = [f"# Validation & Triage — run {run_id}", "", "| Candidate | Origin | Outcome | Bug | Reason |",
             "|---|---|---|---|---|"]
    for c in batch:
        reason = c.reason.replace("\n", " ").replace("|", "\\|")[:200]
        lines.append(f"| {c.id} | {', '.join(c.origin_ids)} | {c.status} | {c.bug_id or '—'} | {reason} |")
    write_pair(d.run_dir(run_id), "07_validation", "\n".join(lines) + "\n", batch)
    count = lambda s: sum(1 for c in batch if c.status == s)  # noqa: E731
    funnel = {**state.get("funnel", {}), "validated": count("verified"), "merged_duplicates": count("merged"),
              "rejected": count("rejected") + count("parked")}
    return {"bug_ids": new_bugs, "vlob_scope": "run", "funnel": funnel}
