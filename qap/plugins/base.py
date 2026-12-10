"""Target plugin protocol (spec §6) and `BasePlugin`, the shared LLM-driven implementation.

Plugins register under the `qap.plugins` entry-point group. Most plugins subclass
`BasePlugin` and only describe their target: how to detect it, what its tests
look like (`conventions`), how to run one (`test_command`), how to read the
result (`classify_failure`), what the sandbox needs (`sandbox_profile`) and
which code-graph nodes are entry points (`entry_points`). Test generation,
repair, running and reproduction are shared.
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from importlib.metadata import entry_points as _entry_points
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from qap.config import ProjectConfig
from qap.models import (module_of, BugHypothesis, BugReport, EntryPoint, Evidence, Feature, FeatureList, GeneratedTest,
                        ReproductionDraft, TestConventions, TestDraft, TestResult)
from qap import progress
from qap.sandbox import SandboxProfile, trim
from qap.workspace import copy_tree_snapshot, write_files


@dataclass
class RunContext:
    project: ProjectConfig
    run_id: str | None
    run_dir: Path | None
    sandbox: Any  # qap.sandbox.Sandbox bound to this plugin's profile
    llm: Any = None  # qap.llm.StructuredLLM
    store: Any = None  # qap.store.Store
    graph: Any = None  # qap.codegraph.CodeGraph (lazy: use ctx.code_graph())
    extra: dict[str, Any] = field(default_factory=dict)

    def code_graph(self):
        if self.graph is None:
            from qap.codegraph import index_repo

            self.graph = index_repo(self.project.repo_path)
        return self.graph


@dataclass
class ReproResult:
    """Richer than spec §6's `Evidence | None`: stage 6 needs the verdict and reason too."""

    verdict: str  # reproduced | not_a_bug | not_reproduced | insufficient_info
    reason: str
    title: str = ""
    description: str = ""
    test: GeneratedTest | None = None
    evidence: Evidence | None = None
    attempts: int = 0


@runtime_checkable
class TargetPlugin(Protocol):
    name: str

    def detect(self, project: ProjectConfig) -> bool: ...
    def extract_features(self, ctx: RunContext) -> list[Feature]: ...
    def generate_tests(self, ctx: RunContext, hyps: list[BugHypothesis]) -> list[GeneratedTest]: ...
    def run_tests(self, ctx: RunContext, tests: list[GeneratedTest]) -> list[TestResult]: ...
    def reproduce(self, ctx: RunContext, report: BugReport, notes: str = "") -> ReproResult: ...
    def default_suite_command(self, project: ProjectConfig) -> str: ...
    def classify_failure(self, exit_code: int, output: str) -> str: ...
    def sandbox_profile(self, project: ProjectConfig, settings: Any) -> SandboxProfile: ...
    def support_files(self, project: ProjectConfig) -> dict[str, str]: ...


def _slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:n] or "case"


class BasePlugin:
    name = "base"
    target_type = "other"
    max_hypotheses_per_feature = 5

    # ------------------------------------------------------------------ describe the target
    def detect(self, project: ProjectConfig) -> bool:  # pragma: no cover
        raise NotImplementedError

    def conventions(self, project: ProjectConfig) -> TestConventions:  # pragma: no cover
        raise NotImplementedError

    def test_command(self, project: ProjectConfig, test_path: str) -> str:  # pragma: no cover
        raise NotImplementedError

    def default_suite_command(self, project: ProjectConfig) -> str:  # pragma: no cover
        raise NotImplementedError

    def classify_failure(self, exit_code: int, output: str) -> str:  # pragma: no cover
        """'fail' (ran and failed an assertion/raised), 'pass', or 'error' (could not run)."""
        raise NotImplementedError

    def sandbox_profile(self, project: ProjectConfig, settings: Any) -> SandboxProfile:
        image = project.sandbox.image or settings.sandbox_image
        return SandboxProfile(base_image=image, setup=project.sandbox.setup, network=project.sandbox.network)

    def hypothesis_notes(self, project: ProjectConfig) -> str:
        """Extra guidance for stage 3 (bug guesses) that suits this kind of target. Default: none."""
        return ""

    def support_files(self, project: ProjectConfig) -> dict[str, str]:
        """Files generated tests need (e.g. a test-runner config); committed with the reproduction test."""
        return {}

    def entry_points(self, ctx: RunContext) -> list[EntryPoint]:
        g = ctx.code_graph()
        return [EntryPoint(name=s.qualname, kind=s.kind, file=s.file, line=s.line, signature=s.signature,
                           doc=s.doc[:200]) for s in g.public_symbols()]

    def extra_test_context(self, ctx: RunContext, hyp: BugHypothesis | None, feature: Feature | None) -> str:
        """Plugin-specific context for test writing (e.g. a page's accessibility snapshot)."""
        return ""

    def test_filename(self, base_id: str, draft_name: str) -> str:
        conv = self.conventions_cached
        stem = _slug(Path(draft_name).name.replace(conv.file_suffix, "").replace(Path(draft_name).suffix, ""))
        return f"{conv.test_dir}/{_slug(base_id)}_{stem}{conv.file_suffix}"

    # ------------------------------------------------------------------ shared behaviour
    conventions_cached: TestConventions

    def _conv(self, project: ProjectConfig) -> TestConventions:
        self.conventions_cached = self.conventions(project)
        return self.conventions_cached

    def sources_for(self, ctx: RunContext, refs: list[str], max_files: int = 4, max_chars: int = 10_000) -> dict[str, str]:
        """Resolve 'file:line', 'file' or symbol names to source text, for prompts."""
        g = ctx.code_graph()
        out: dict[str, str] = {}
        for ref in refs:
            file = ref.split(":")[0]
            if file in g.files and file not in out:
                out[file] = g.file_text(file, max_chars)
            else:
                for s in g.find(ref.split("(")[0].strip()):
                    if s.file not in out:
                        out[s.file] = g.file_text(s.file, max_chars)
                    break
            if len(out) >= max_files:
                break
        return out

    FEATURE_BATCH = 80  # entry points per LLM call; small repos fit in one call

    def extract_features(self, ctx: RunContext, notes: str = "") -> list[Feature]:
        """Stage 1, one module at a time: small calls are fast, and every feature gets a module."""
        eps = self.entry_points(ctx)[:600]
        if not eps:
            return []
        used: dict[tuple[str, str], list[str]] = {}
        if (ctx.project.serena or {}).get("enabled"):
            from qap.serena import used_by

            try:
                used = used_by(ctx.project.repo_path, eps, ctx.project.serena)
            except Exception as e:  # Serena is optional: carry on with folder-based grouping
                progress.step(f"  ⚠ Serena unavailable, continuing without it: {type(e).__name__}: {e}"[:300])
        # Every screen/endpoint counts, even when its logic lives only in the page file
        # (some plugins leave page files out of entry_points because unit tests can't reach them).
        graph = ctx.code_graph()
        have = {e.file for e in eps}
        for r in getattr(graph, "routes", []) or []:
            if r.kind in ("page", "endpoint") and r.file not in have:
                eps.append(EntryPoint(name=r.path or "/", kind="page" if r.kind == "page" else "endpoint",
                                      file=r.file, line=r.line))
                have.add(r.file)
        from qap.modules import build as build_modules, module_name

        app = build_modules(graph, used)
        if app.found:
            progress.step(f"  App modules from routes: {len(app.by_segment)} "
                          f"({', '.join(sorted(app.by_segment.values())[:8])}{'…' if len(app.by_segment) > 8 else ''})")
        by_module: dict[str, list[EntryPoint]] = {}
        for e in eps:
            by_module.setdefault(module_name(app, [e.file]), []).append(e)
        # Pack modules into batches of up to FEATURE_BATCH entry points; a bigger module is split into parts.
        chunks: list[tuple[str, list[EntryPoint]]] = []
        for mod in sorted(by_module):
            items = sorted(by_module[mod], key=lambda e: (e.file, e.line))  # keep a file's code together
            n_parts = -(-len(items) // self.FEATURE_BATCH)
            per = -(-len(items) // n_parts)
            chunks += [(mod, items[i:i + per]) for i in range(0, len(items), per)]
        batches: list[list[tuple[str, list[EntryPoint]]]] = []
        size = 0
        for mod, items in chunks:
            if not batches or size + len(items) > self.FEATURE_BATCH:
                batches.append([])
                size = 0
            batches[-1].append((mod, items))
            size += len(items)
        cap = ctx.project.max_items.get("features")  # None (default) = no limit
        features: list[Feature] = []
        errors: list[str] = []
        for k, batch in enumerate(batches, start=1):
            mods = list(dict.fromkeys(m for m, _ in batch))
            group = [e for _, items in batch for e in items]
            listing = "\n".join(f"{e.kind} {e.name}{e.signature}  {e.file}:{e.line}"
                                + (f" — {e.doc.splitlines()[0][:100]}" if e.doc else "")
                                + (f"  ← used by: {', '.join(used[(e.file, e.name)][:4])}"
                                   if (e.file, e.name) in used else "") for e in group)
            label = ", ".join(mods) if len(mods) <= 4 else f"{', '.join(mods[:4])} +{len(mods) - 4} more"
            if len(batches) > 1:
                progress.step(f"  Part {k}/{len(batches)}: {label} ({len(group)} entry points)")
            share = max(1, round(cap * len(group) / len(eps))) if cap and len(batches) > 1 else cap
            try:
                out = ctx.llm.structured("features", {
                    "project": ctx.project.project, "plugin": self.name, "target_type": self.target_type,
                    "entry_points": listing, "notes": notes, "max_features": share,
                    "modules": label if len(batches) > 1 else "",
                }, FeatureList, run_id=ctx.run_id, stage="01_features")
            except Exception as e:  # one slow/broken part must not lose the others
                if len(batches) == 1:
                    raise
                errors.append(f"{label}: {type(e).__name__}: {e}"[:300])
                progress.step(f"  ⚠ Part {k} failed, continuing: {type(e).__name__}")
                continue
            files_of = {e.name: e.file for e in group}
            for d in out.features:
                f = Feature(id=f"F-{len(features) + 1:03d}", **d.model_dump())
                files = [r.split(":")[0] for r in f.source_refs] + [files_of[n] for n in f.entry_points if n in files_of]
                f.module = module_name(app, files) if files else mods[0]
                features.append(f)
        if errors and not features:
            raise RuntimeError("feature extraction failed for every part: " + "; ".join(errors))
        self.extraction_errors = errors
        return features

    def generate_tests(self, ctx: RunContext, hyps: list[BugHypothesis], features: dict[str, Feature] | None = None
                       ) -> list[GeneratedTest]:
        conv = self._conv(ctx.project)
        tests: list[GeneratedTest] = []
        for h in hyps:
            feat = (features or {}).get(h.feature_id or "")
            refs = (feat.source_refs + feat.entry_points) if feat else []
            draft = ctx.llm.structured("generate_test", {
                "conventions": conv, "hypothesis": h, "feature": feat,
                "sources": self.sources_for(ctx, refs), "extra": self.extra_test_context(ctx, h, feat),
            }, TestDraft, run_id=ctx.run_id, stage="04_testing")
            path = self.test_filename(h.id, draft.filename)
            tests.append(GeneratedTest(hypothesis_id=h.id, path=path, content=draft.content,
                                       command=self.test_command(ctx.project, path)))
        return tests

    def _workspace(self, ctx: RunContext, files: dict[str, str]) -> tempfile.TemporaryDirectory:
        tmp = tempfile.TemporaryDirectory(prefix="qap-tests-")
        ws = copy_tree_snapshot(ctx.project.repo_path, Path(tmp.name) / "ws")
        write_files(ws, {**self.support_files(ctx.project), **files})
        return tmp

    def run_one(self, ctx: RunContext, ws: Path, test: GeneratedTest) -> TestResult:
        sb = ctx.project.sandbox
        res = ctx.sandbox.run(test.command, ws, timeout_s=sb.timeout_s)
        verdict = self.classify_failure(res.exit_code, res.output)
        return TestResult(test=test, exit_code=res.exit_code, output=trim(res.output), failed=verdict == "fail")

    def run_tests(self, ctx: RunContext, tests: list[GeneratedTest], repair: bool = True) -> list[TestResult]:
        """Run each test once. A test that *errors* (doesn't compile/collect/start) gets one
        LLM repair that may fix imports/setup/locators but must keep the assertions."""
        if not tests:
            return []
        conv = self._conv(ctx.project)
        results: list[TestResult] = []
        with self._workspace(ctx, {t.path: t.content for t in tests}) as tmp:
            ws = Path(tmp) / "ws"
            for t in tests:
                r = self.run_one(ctx, ws, t)
                if repair and not r.failed and self.classify_failure(r.exit_code, r.output) == "error":
                    fixed = self.repair_test(ctx, conv, t, r.output)
                    if fixed is not None:
                        write_files(ws, {fixed.path: fixed.content})
                        r = self.run_one(ctx, ws, fixed)
                results.append(r)
        return results

    def repair_test(self, ctx: RunContext, conv: TestConventions, test: GeneratedTest, output: str
                    ) -> GeneratedTest | None:
        try:
            draft = ctx.llm.structured("repair_test", {"conventions": conv, "test": test, "output": trim(output, 3000)},
                                       TestDraft, run_id=ctx.run_id, stage="04_repair")
        except Exception:
            return None
        if not assertions_preserved(test.content, draft.content):
            return None  # a "repair" that changes what is asserted is not a repair
        return test.model_copy(update={"content": draft.content})

    def reproduce(self, ctx: RunContext, report: BugReport, notes: str = "", max_iterations: int = 3) -> ReproResult:
        """Stage 5: write a test until it fails on current code for the reported reason (max N iterations)."""
        conv = self._conv(ctx.project)
        g = ctx.code_graph()
        refs = [s.qualname for s in g.public_symbols() if s.name in report.body or s.name in report.title][:6]
        sources = self.sources_for(ctx, refs)
        feedback = ""
        last: ReproResult = ReproResult(verdict="not_reproduced", reason="no attempt made")
        for attempt in range(1, max_iterations + 1):
            draft = ctx.llm.structured("reproduce", {
                "conventions": conv, "report": report, "sources": sources, "graph": g.summary(150),
                "feedback": feedback, "notes": notes, "extra": self.extra_test_context(ctx, None, None),
            }, ReproductionDraft, run_id=ctx.run_id, stage="05_reproduce")
            desc = f"Expected: {draft.expected_behaviour}\nActual: {draft.actual_behaviour}"
            if draft.verdict != "reproducible" or draft.test is None:
                return ReproResult(verdict=draft.verdict, reason=draft.reason, title=draft.title, description=desc,
                                   attempts=attempt)
            path = self.test_filename(report.id, draft.test.filename)
            test = GeneratedTest(path=path, content=draft.test.content, command=self.test_command(ctx.project, path))
            with self._workspace(ctx, {path: test.content}) as tmp:
                r = self.run_one(ctx, Path(tmp) / "ws", test)
            verdict = self.classify_failure(r.exit_code, r.output)
            last = ReproResult(verdict="not_reproduced", reason="", title=draft.title, description=desc, test=test,
                               attempts=attempt)
            if verdict == "fail":
                last.verdict, last.reason = "reproduced", draft.reason
                last.evidence = Evidence(test_path=path, test_command=test.command, fails_on_current=True,
                                         failure_output=r.output, flaky_check_runs=1)
                return last
            feedback = (f"Attempt {attempt}: the test "
                        + ("PASSED on the current code, so it does not trigger the reported bug."
                           if verdict == "pass" else "could not run (error, not an assertion failure).")
                        + f"\nOutput:\n{trim(r.output, 2500)}\nPrevious test:\n{test.content}")
            last.reason = f"after {attempt} attempt(s) the test still {'passes' if verdict == 'pass' else 'errors'}"
        return last


_ASSERT_LINE = re.compile(r"\b(assert\w*|expect\s*\(|pytest\.raises|toBe|toEqual|toThrow|toHave\w*|should)\b")


def assertions_preserved(before: str, after: str) -> bool:
    """True if every assertion line in `before` appears unchanged in `after` (whitespace-insensitive)."""
    norm = lambda s: re.sub(r"\s+", "", s)  # noqa: E731
    after_lines = {norm(ln) for ln in after.splitlines()}
    return all(norm(ln) in after_lines for ln in before.splitlines() if _ASSERT_LINE.search(ln))


# ---------------------------------------------------------------------- registry


def load_plugins() -> dict[str, type]:
    found: dict[str, type] = {}
    for ep in _entry_points(group="qap.plugins"):
        try:
            found[ep.name] = ep.load()
        except Exception:
            continue
    import importlib

    for name, path in BUILTINS.items():  # editable/dev installs without entry points
        if name not in found:
            try:
                mod, cls = path.split(":")
                found[name] = getattr(importlib.import_module(mod), cls)
            except (ImportError, AttributeError):
                continue
    return found


BUILTINS = {"python": "qap.plugins.python:PythonPlugin", "node": "qap.plugins.node:NodePlugin",
            "web": "qap.plugins.web:WebPlugin", "api": "qap.plugins.api:ApiPlugin", "job": "qap.plugins.job:JobPlugin"}


def plugins_for(project: ProjectConfig) -> list[TargetPlugin]:
    registry = load_plugins()
    missing = [p for p in project.plugins if p not in registry]
    if missing:
        raise ValueError(f"unknown plugin(s) {missing}; installed: {sorted(registry)}")
    return [registry[name]() for name in project.plugins]


def primary_plugin(project: ProjectConfig) -> TargetPlugin:
    return plugins_for(project)[0]
