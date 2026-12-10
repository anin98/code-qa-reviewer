"""Stage 9: Possible Solutions — 1–3 fix options per bug, then notify for G4."""

from __future__ import annotations

import re
from pathlib import Path

from langgraph.runtime import Runtime

from qap.artifacts import render, write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.models import SolutionOption, SolutionProposal, VerifiedBug

_PATH_RE = re.compile(r"([\w./-]+\.(?:py|ts|tsx|js|jsx|go|rb|java|rs))(?::(\d+))?")
MAX_SOURCE_FILES = 4
MAX_SOURCE_CHARS = 12_000


def relevant_sources(repo: Path, bug: VerifiedBug) -> dict[str, str]:
    """Phase 1 heuristic: repo files named in the failure output, then in root_cause_guess.
    Phase 3 replaces this with the code graph."""
    found: dict[str, str] = {}
    haystack = bug.evidence.failure_output + "\n" + bug.root_cause_guess + "\n" + bug.description
    for m in _PATH_RE.finditer(haystack):
        rel = m.group(1).lstrip("./")
        if rel == bug.evidence.test_path or rel in found:
            continue
        candidates = [repo / rel] + [p for p in repo.rglob(Path(rel).name) if ".git" not in p.parts][:3]
        for c in candidates:
            try:
                c = c.resolve()
                if c.is_file() and str(c).startswith(str(repo.resolve())):
                    key = str(c.relative_to(repo.resolve()))
                    if key != bug.evidence.test_path and key not in found:
                        found[key] = c.read_text(errors="replace")[:MAX_SOURCE_CHARS]
                    break
            except (OSError, ValueError):
                continue
        if len(found) >= MAX_SOURCE_FILES:
            break
    return found


def solutions_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    project, run_id = d.project.project, state["run_id"]
    budget = d.project.budgets.solutions
    bugs = [d.store.get_bug(project, b) for b in state.get("bug_ids", [])]
    options: list[SolutionOption] = []
    failures: dict[str, str] = {}
    for bug in bugs:
        assert bug is not None
        files = d.store.get_bug_files(project, bug.id)
        try:
            proposal = d.llm.structured(
                "solutions",
                {"project": project, "bug": bug, "test_source": files.get(bug.evidence.test_path, "(not stored)"),
                 "sources": relevant_sources(d.project.repo_path, bug)},
                SolutionProposal, run_id=run_id, stage="09_solutions", max_retries=budget.max_llm_retries,
            )
            if d.llm.last_call_tokens > budget.max_tokens:
                raise RuntimeError(f"token budget exceeded ({d.llm.last_call_tokens} > {budget.max_tokens})")
        except Exception as e:  # budget/validation/provider failure: park, never drop
            failures[bug.id] = f"{type(e).__name__}: {e}"[:500]
            continue
        for i, draft in enumerate(proposal.options, start=1):
            opt = SolutionOption(id=f"{bug.id}-S{i}", bug_id=bug.id, **draft.model_dump())
            d.store.put_solution(project, run_id, opt)
            options.append(opt)
        d.store.set_bug_status(project, bug.id, "solution_proposed")

    run_dir = d.run_dir(run_id)
    md = render("solutions.md.j2", run_id=run_id, bugs=bugs, options=options, failures=failures)
    path = write_pair(run_dir, "09_solutions", md, {"options": options, "failures": failures})
    summary = f"{len(bugs)} bug(s), {len(options)} option(s)" + (f", {len(failures)} need a human" if failures else "")
    d.notifier.gate_waiting(run_id=run_id, gate_id="G4", summary=summary, artifact_path=str(path))
    return {"solution_failures": failures,
            "funnel": {**state.get("funnel", {}), "solution_options": len(options)}}
