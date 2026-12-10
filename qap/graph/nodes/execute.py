"""Stage 11: Execution — branch, reproduction commit, coding agent in the sandbox,
checks, push, PR.

Order per bug:
 1. private clone of the base branch under runs/<run_id>/work/<bug>
 2. branch qap/<bug>; commit the reproduction test; confirm it fails here
 3. executor edits files in the sandbox (up to budgets.execute.max_attempts)
 4. checks in the sandbox: reproduction passes, full suite passes
 5. guard: flag edits to the reproduction test / removed assertions in existing tests
 6. commit, push the qap/ branch (no force, never base), open the PR
Anything that fails or runs out of budget parks the bug as needs-human; no PR is opened.
"""

from __future__ import annotations

from pathlib import Path

from langgraph.runtime import Runtime

from qap.artifacts import write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.models import ExecutionOutcome, VerifiedBug
from qap.sandbox import trim
from qap.workspace import (GitError, PushRefused, assertion_changes, clone, commit_all, git,
                           remote_branch_exists, safe_push, write_files)


def _check(d: Deps, ws: Path, command: str) -> tuple[str, str]:
    sb = d.project.sandbox
    res = d.sandbox.run(command, ws, network=sb.network, timeout_s=sb.timeout_s)
    return d.plugin.classify_failure(res.exit_code, res.output), res.output


def pr_body(bug: VerifiedBug, spec_text: str, spec_path: str, outcome: ExecutionOutcome, suite: str) -> str:
    lines = [f"Automated fix for **{bug.id}**: {bug.title} (severity: {bug.severity}).", ""]
    if outcome.flagged:
        lines += ["> [!WARNING]", "> **Needs human attention: the guardrail flagged this diff.**"]
        lines += [f"> - {f}" for f in outcome.flagged] + [""]
    lines += [
        "### Checks (run in the qap sandbox)",
        f"- [x] Reproduction fails on base: `{bug.evidence.test_command}`",
        f"- [{'x' if outcome.repro_passes else ' '}] Reproduction passes with this change",
        f"- [{'x' if outcome.suite_passes else ' '}] Full suite passes: `{suite}`",
        f"- Executor attempts: {outcome.attempts}",
        "",
        f"Spec: `{spec_path}` (full text below). The fix approach was approved by a human at gate G4.",
        "",
        "<details><summary>Agentic MD spec</summary>",
        "",
        spec_text,
        "",
        "</details>",
        "",
        "_Opened by qap. qap never merges: review and merge this PR yourself (gate G5)._",
    ]
    return "\n".join(lines)


def execute_one(d: Deps, run_id: str, bug: VerifiedBug, spec_path: str) -> ExecutionOutcome:
    project = d.project
    budget = project.budgets.execute
    base = project.resolved_base_branch()
    ws = d.run_dir(run_id) / "work" / bug.id
    files = d.store.get_bug_files(project.project, bug.id)
    protected = list(files)
    forge = d.forge
    target = forge.push_target()

    branch = f"qap/{bug.id}"
    if remote_branch_exists(target, branch):  # a previous run already pushed this branch
        branch = f"qap/{bug.id}-{run_id.rsplit('-', 2)[-2]}{run_id.rsplit('-', 1)[-1]}"
    out = ExecutionOutcome(bug_id=bug.id, status="needs-human", attempts=0, branch=branch)

    clone(project.repo_path, ws, base)
    git(ws, "checkout", "--quiet", "-b", branch)
    write_files(ws, files)
    test_commit = commit_all(ws, f"test: add failing reproduction for {bug.id}\n\n{bug.title}")
    if test_commit is None:  # the test file is already in the base branch
        test_commit = git(ws, "rev-parse", "HEAD")

    verdict, output = _check(d, ws, bug.evidence.test_command)
    if verdict != "fail":
        out.reason = f"reproduction test does not fail on {base} any more ({verdict}):\n{trim(output, 1500)}"
        return out

    spec_text = Path(spec_path).read_text()
    feedback: str | None = None
    for attempt in range(1, budget.max_attempts + 1):
        out.attempts = attempt
        run = d.executor.run(spec_text=spec_text, bug_id=bug.id, workdir=ws, sandbox=d.sandbox,
                             attempt=attempt, feedback=feedback, timeout_s=budget.timeout_s)
        (d.run_dir(run_id) / "work" / f"{bug.id}.agent-{attempt}.log").write_text(run.log)
        if run.exit_code != 0:
            feedback = f"executor exited {run.exit_code}:\n{trim(run.log, 2000)}"
            continue
        r_verdict, r_out = _check(d, ws, bug.evidence.test_command)
        out.repro_passes = r_verdict == "pass"
        s_verdict, s_out = _check(d, ws, d.suite_command)
        out.suite_passes = s_verdict == "pass"
        if out.repro_passes and out.suite_passes:
            break
        feedback = ("reproduction: " + r_verdict + "\n" + trim(r_out, 1500) + "\n\nsuite: " + s_verdict + "\n"
                    + trim(s_out, 1500))
    else:
        out.reason = f"execute budget exhausted after {out.attempts} attempt(s); last feedback:\n{feedback}"
        return out

    # The agent may have committed on its own; compare everything against the reproduction commit.
    commit_all(ws, f"fix: {bug.id} {bug.title}\n\nApplied by qap ({project.executor}) from spec {Path(spec_path).name}.")
    if git(ws, "rev-parse", "HEAD") == test_commit:
        out.reason = "executor reported success but changed nothing"
        return out
    out.flagged = assertion_changes(ws, test_commit, protected)
    try:
        safe_push(ws, target, branch, base)
    except (GitError, PushRefused) as e:
        out.reason = f"push failed: {e}"
        return out
    out.pr = forge.open_pr(bug_id=bug.id, branch=branch, base=base, title=f"fix: {bug.id} {bug.title}",
                           body=pr_body(bug, spec_text, spec_path, out, d.suite_command))
    out.pr.flagged = out.flagged
    out.status = "pr_open"
    return out


def execute_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    project, run_id = d.project.project, state["run_id"]
    outcomes: dict[str, dict] = {}
    for bug_id, spec_path in state.get("specs", {}).items():
        bug = d.store.set_bug_status(project, bug_id, "in_progress")
        try:
            out = execute_one(d, run_id, bug, spec_path)
        except Exception as e:  # never drop silently: park with the reason
            out = ExecutionOutcome(bug_id=bug_id, status="needs-human", attempts=0, branch=f"qap/{bug_id}",
                                   reason=f"{type(e).__name__}: {e}")
        d.store.set_bug_status(project, bug_id, out.status)
        if out.pr:
            d.store.put_pr(project, run_id, out.pr)
        outcomes[bug_id] = out.model_dump(mode="json")

    md = ["# Execution — run " + run_id, ""]
    for b, o in outcomes.items():
        md.append(f"## {b}: {o['status']}")
        md.append(f"- Branch: `{o['branch']}` · attempts: {o['attempts']}")
        md.append(f"- Reproduction passes: {o['repro_passes']} · suite passes: {o['suite_passes']}")
        if o.get("pr"):
            md.append(f"- PR: {o['pr']['url']}")
        for f in o.get("flagged", []):
            md.append(f"- ⚠ flagged: {f}")
        if o.get("reason"):
            md += ["", "```", o["reason"], "```"]
        md.append("")
    path = write_pair(d.run_dir(run_id), "11_execution", "\n".join(md), outcomes)
    n_prs = sum(1 for o in outcomes.values() if o.get("pr"))
    if n_prs:
        d.notifier.gate_waiting(run_id=run_id, gate_id="G5", summary=f"{n_prs} PR(s) opened", artifact_path=str(path))
    return {"outcomes": outcomes, "funnel": {**state.get("funnel", {}), "prs_opened": n_prs}}
