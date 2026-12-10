"""Left lane (proactive): stage 1 Feature Extraction → 2 Feature List (G1) →
3 Possible Bugs (G2) → 4 Testing."""

from __future__ import annotations

from langgraph.runtime import Runtime

from qap.artifacts import write_pair
from qap.graph.deps import Deps
from qap.graph.state import PipelineState
from qap.mdformat import render_items
from qap import progress
from qap.models import BugHypothesis, Candidate, Feature, GateDecision, HypothesisList, TestResult, module_of
from qap.sandbox import trim

DETERMINISTIC_HOOKS = ("extra_tests", "fuzz_tests", "integrity_tests", "run_checks")

FEATURE_FIELDS = dict(title_field="name", inline=["module", "target_type", "entry_points", "source_refs"],
                      blocks=["description"])
HYP_FIELDS = dict(title_field="title", inline=["feature_id", "category", "priority", "risk"],
                  blocks=["rationale", "test_strategy"])


def features_md(run_id: str, features: list[Feature], notes: str = "") -> str:
    head = (f"# Feature List — run {run_id}\n\n**Gate G1.** Check the features are correct and complete. "
            "Untick (`## [ ]`) features that are out of scope; edit names, descriptions, entry points; add "
            "missing ones as `## [x] NEW: name`. Then `qap review " + run_id + " G1 --edit` "
            "(or `--approve`, or `--reject --reason \"what's wrong\"` to re-extract with your notes).\n\n")
    if notes:
        head += f"> Re-extracted with reviewer notes: {notes}\n\n"
    return head + render_items(features, checked=[f.in_scope for f in features], **FEATURE_FIELDS)


def hypotheses_md(run_id: str, hyps: list[BugHypothesis]) -> str:
    head = (f"# Possible Bugs / Edge Cases — run {run_id}\n\n**Gate G2.** Untick hypotheses not worth testing; "
            "adjust `priority` (P1–P3). Then `qap review " + run_id + " G2 --edit` (or `--approve`, or "
            "`--reject --bug H-002` to drop items).\n\n")
    return head + render_items(hyps, **HYP_FIELDS)


# --------------------------------------------------------------------------- stage 1 (+2)


def features_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    run_id = state["run_id"]
    notes = state.get("g1_notes", "")
    features: list[Feature] = []
    owner: dict[str, str] = {}
    plugin_of: list[str] = []
    cap = d.project.max_items.get("features")  # None (default) = keep every feature found
    errors: list[str] = []
    for plugin in d.plugins:
        try:
            got = plugin.extract_features(d.ctx(plugin, run_id), notes=notes)
        except NotImplementedError:
            continue
        except Exception as e:  # one plugin failing must not sink the lane
            errors.append(f"{plugin.name}: {type(e).__name__}: {e}"[:300])
            continue
        errors += [f"{plugin.name}: {e}" for e in getattr(plugin, "extraction_errors", [])]
        for f in got:
            if not f.module:
                refs = [module_of(r) for r in f.source_refs]
                f.module = max(set(refs), key=refs.count) if refs else "(root)"
            features.append(f)
            plugin_of.append(plugin.name)
    kept = sorted(zip(features, plugin_of), key=lambda fp: fp[0].module)[:cap]  # stable; [:None] keeps all
    features = []
    for i, (f, pname) in enumerate(kept, start=1):  # number them in module order
        f.id = f"F-{i:03d}"
        owner[f.id] = pname
        features.append(f)
    for e in errors:
        progress.step(f"  ⚠ {e}"[:300])
    d.store.delete_items(run_id, "feature")
    for f in features:
        d.store.put_item(run_id, "feature", f)
    md = features_md(run_id, features, notes)
    if errors:
        md += "\n> Extraction errors: " + "; ".join(errors) + "\n"
    path = write_pair(d.run_dir(run_id), "01_features", md, {"features": features, "plugin": owner})
    d.notifier.gate_waiting(run_id=run_id, gate_id="G1", summary=f"{len(features)} feature(s) extracted",
                            artifact_path=str(path))
    return {"feature_plugin": owner, "funnel": {**state.get("funnel", {}), "features": len(features)}}


# --------------------------------------------------------------------------- stage 3


def _apply_g1(state: PipelineState, d: Deps) -> list[Feature]:
    run_id = state["run_id"]
    for raw in state.get("g1_decisions", []):
        d.store.record_gate_event(run_id, GateDecision.model_validate(raw))
    edited = state.get("g1_edited")
    if edited is not None:
        d.store.delete_items(run_id, "feature")
        for f in edited:
            d.store.put_item(run_id, "feature", Feature.model_validate(f))
    return d.store.list_items(run_id, "feature", Feature)


def hypotheses_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    run_id = state["run_id"]
    features = [f for f in _apply_g1(state, d) if f.in_scope]
    owner = dict(state.get("feature_plugin", {}))
    per_feature = d.project.max_items.get("hypotheses_per_feature")  # None (default) = no limit
    cap = d.project.max_items.get("hypotheses")  # None (default) = no limit
    hyps: list[BugHypothesis] = []
    errors: list[str] = []
    for f in features:
        plugin = d.plugin_named(owner.get(f.id, d.plugin.name))
        ctx = d.ctx(plugin, run_id)
        try:
            out = d.llm.structured("hypotheses", {"feature": f, "max_items": per_feature,
                                                  "notes": getattr(plugin, "hypothesis_notes", lambda p: "")(d.project),
                                                  "sources": plugin.sources_for(ctx, f.source_refs + f.entry_points)},
                                   HypothesisList, run_id=run_id, stage="03_hypotheses",
                                   max_retries=d.project.budgets.solutions.max_llm_retries)
        except Exception as e:
            errors.append(f"{f.id}: {type(e).__name__}: {e}"[:300])
            continue
        for h in out.hypotheses[:per_feature]:
            hyps.append(BugHypothesis(id=f"H-{len(hyps) + 1:03d}", feature_id=f.id, **h.model_dump()))
        if cap and len(hyps) >= cap:
            break
    hyps = hyps[:cap]
    d.store.delete_items(run_id, "hypothesis")
    for h in hyps:
        d.store.put_item(run_id, "hypothesis", h)
    md = hypotheses_md(run_id, hyps) + ("\n> Errors: " + "; ".join(errors) + "\n" if errors else "")
    path = write_pair(d.run_dir(run_id), "03_hypotheses", md, hyps)
    d.notifier.gate_waiting(run_id=run_id, gate_id="G2", summary=f"{len(hyps)} hypothesis(es) for "
                            f"{len(features)} feature(s)", artifact_path=str(path))
    return {"funnel": {**state.get("funnel", {}), "hypotheses": len(hyps)}}


# --------------------------------------------------------------------------- stage 4


def testing_node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
    d = runtime.context
    run_id = state["run_id"]
    for raw in state.get("g2_decisions", []):
        d.store.record_gate_event(run_id, GateDecision.model_validate(raw))
    all_hyps = {h.id: h for h in d.store.list_items(run_id, "hypothesis", BugHypothesis)}
    for raw in state.get("g2_edited", []):  # edited priorities/text
        h = BugHypothesis.model_validate(raw)
        all_hyps[h.id] = h
        d.store.put_item(run_id, "hypothesis", h)
    kept = [all_hyps[i] for i in state.get("g2_kept", []) if i in all_hyps]
    kept.sort(key=lambda h: h.priority)
    features = {f.id: f for f in d.store.list_items(run_id, "feature", Feature)}
    owner = state.get("feature_plugin", {})
    test_dir = d.run_dir(run_id) / "04_tests"
    results: list[TestResult] = []
    plugin_of: dict[str, str] = {}
    errors: list[str] = []
    for plugin in d.plugins:
        mine = [h for h in kept if owner.get(h.feature_id or "", d.plugin.name) == plugin.name]
        ctx = d.ctx(plugin, run_id)
        tests = []
        try:
            if mine:
                tests += plugin.generate_tests(ctx, mine, features)
            # Deterministic, plugin-generated tests (API schema fuzzing, DAG integrity, job run checks).
            for hook in DETERMINISTIC_HOOKS:
                fn = getattr(plugin, hook, None)
                if callable(fn):
                    tests += fn(ctx)
            tests = list({t.path: t for t in tests}.values())  # same file from two hooks → run once
            for t in tests:
                (test_dir / t.path).parent.mkdir(parents=True, exist_ok=True)
                (test_dir / t.path).write_text(t.content)
            got = plugin.run_tests(ctx, tests)
        except NotImplementedError:
            continue
        except Exception as e:
            errors.append(f"{plugin.name}: {type(e).__name__}: {e}"[:400])
            continue
        for r in got:
            plugin_of[r.test.path] = plugin.name
        results += got

    candidates: list[Candidate] = []
    for r in results:
        if not r.failed:
            continue
        h = all_hyps.get(r.test.hypothesis_id or "")
        c = Candidate(id=f"CL-{len(candidates) + 1:03d}", source="left_lane",
                      origin_ids=[f"{h.id}@{run_id}"] if h else [r.test.path], title=h.title if h else f"Failing check {r.test.path}",
                      description=h.rationale if h else "", feature_id=h.feature_id if h else None, test=r.test,
                      first_output=trim(r.output), plugin=plugin_of.get(r.test.path, d.plugin.name))
        candidates.append(c)
        d.store.put_item(run_id, "candidate", c)

    lines = [f"# Testing — run {run_id}", "", "| Test | Hypothesis | Result |", "|---|---|---|"]
    for r in results:
        verdict = "**failed** → candidate" if r.failed else ("passed" if r.exit_code == 0 else "error")
        lines.append(f"| `{r.test.path}` | {r.test.hypothesis_id or '—'} | {verdict} |")
    if errors:
        lines += ["", "Errors: " + "; ".join(errors)]
    write_pair(d.run_dir(run_id), "04_testing", "\n".join(lines) + "\n",
               [{"path": r.test.path, "hypothesis_id": r.test.hypothesis_id, "exit_code": r.exit_code,
                 "failed": r.failed, "output": trim(r.output, 1500)} for r in results])
    funnel = {**state.get("funnel", {}), "tests_written": len(results), "failing_tests": len(candidates)}
    return {"candidate_ids": state.get("candidate_ids", []) + [c.id for c in candidates], "funnel": funnel}
