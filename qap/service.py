"""Operations shared by the CLI and the HTTP API: start runs, read state, decide gates.

Gate decisions are fully parsed here (including human-edited markdown) *before*
the graph resumes, so the checkpoint holds exactly what the human decided.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from qap.artifacts import SolutionsParseError, parse_solutions_md
from qap.config import ProjectConfig, Settings
from qap.mdformat import MdParseError, parse_items
from qap.models import BugHypothesis, Feature, GateDecision, ReproReview


class DecisionError(ValueError):
    """The decision can't be applied (wrong gate, unknown ids, unparsable edit)."""


@dataclass
class Session:
    settings: Settings
    store: Any
    project: ProjectConfig
    deps: Any
    graph: Any


@contextmanager
def open_session(config_path: str | Path | None = None, run_id: str | None = None,
                 settings: Settings | None = None, **dep_overrides: Any) -> Iterator[Session]:
    from qap.graph.deps import build_deps
    from qap.graph.pipeline import build_graph, postgres_checkpointer
    from qap.store import Store

    settings = settings or Settings.from_env()
    store = Store(settings.database_url)
    store.setup()
    try:
        if config_path is None:
            run = store.get_run(run_id) if run_id else None
            if not run:
                raise DecisionError(f"unknown run {run_id!r}")
            config_path = run["config_path"]
        project = ProjectConfig.load(config_path)
        deps = build_deps(settings, project, store, **dep_overrides)
        with postgres_checkpointer(settings.database_url) as saver:
            yield Session(settings, store, project, deps, build_graph().compile(checkpointer=saver))
    finally:
        store.close()


LANES = {"left", "right", "fix"}


def start_run(s: Session, lanes: list[str] | None = None, bug_ids: list[str] | None = None) -> tuple[str, dict | None]:
    from qap.graph.pipeline import start

    lanes = lanes or ["left", "right"]
    bad = set(lanes) - LANES
    if bad:
        raise DecisionError(f"unknown lane(s) {sorted(bad)}; use left, right, fix")
    run_id = s.store.new_run_id(s.project.project)
    s.store.create_run(run_id, s.project.project, str(s.project.config_path), {"lanes": lanes})
    from qap import progress

    progress.started(run_id, s.settings.runs_dir / run_id, s.settings)
    try:
        pending = start(s.graph, s.deps, run_id, bug_ids, [ln for ln in lanes if ln != "fix"])
    except Exception as e:
        s.store.set_run_status(run_id, "failed", {"error": f"{type(e).__name__}: {e}"[:2000]})
        raise
    mark_status(s, run_id, pending)
    return run_id, pending


def mark_status(s: Session, run_id: str, pending: dict | None) -> None:
    from qap.graph.pipeline import thread_config

    funnel = (s.graph.get_state(thread_config(run_id)).values or {}).get("funnel") or {}
    if pending:
        s.store.set_run_status(run_id, f"waiting:{pending['gate_id']}", {"pending": pending, "funnel": funnel})
    else:
        run = s.store.get_run(run_id)
        if run and not run["status"].startswith("done"):
            s.store.set_run_status(run_id, "done", {"pending": None})
        else:
            s.store.set_run_status(run_id, run["status"] if run else "done", {"pending": None})


def pending_gate(s: Session, run_id: str) -> dict | None:
    from qap.graph.pipeline import pending_interrupt

    return pending_interrupt(s.graph, run_id)


def build_decision(s: Session, run_id: str, gate_id: str, action: str, *, bug_ids: list[str] | None = None,
                   choices: dict[str, str] | None = None, reason: str = "", out_of_scope: str = "",
                   reviewer: str = "cli") -> GateDecision:
    gate_id = gate_id.upper()
    pending = pending_gate(s, run_id)
    if not pending:
        raise DecisionError(f"run {run_id} is not waiting at any gate")
    if pending["gate_id"] != gate_id:
        raise DecisionError(f"run {run_id} is waiting at {pending['gate_id']}, not {gate_id}")
    if action not in ("approve", "edit", "reject"):
        raise DecisionError(f"unknown action {action!r}")
    if bug_ids and set(bug_ids) - set(pending["pending"]):
        raise DecisionError(f"not pending at {gate_id}: {sorted(set(bug_ids) - set(pending['pending']))}")
    if gate_id == "G1" and bug_ids:
        raise DecisionError("G1 decides the whole feature list; --bug isn't supported there")
    choices = dict(choices or {})
    md_path = Path(pending["artifact_path"])
    dec: dict[str, Any] = dict(gate_id=gate_id, action=action, bug_ids=bug_ids or None, reason=reason,
                               choices=choices, out_of_scope=out_of_scope, reviewer=reviewer)
    try:
        if action == "edit":
            text = md_path.read_text()
            if gate_id == "G1":
                prev = {f.id: f.model_dump() for f in s.store.list_items(run_id, "feature", Feature)}
                items = parse_items(text, Feature, title_field="name", id_prefix="F-", defaults=prev)
                dec["edited_items"] = [{**f.model_dump(mode="json"), "in_scope": keep} for keep, f in items]
            elif gate_id == "G2":
                prev = {h.id: h.model_dump() for h in s.store.list_items(run_id, "hypothesis", BugHypothesis)}
                items = parse_items(text, BugHypothesis, title_field="title", id_prefix="H-", defaults=prev)
                dec["edited_items"] = [h.model_dump(mode="json") for keep, h in items if keep]
            elif gate_id == "G3":
                items = parse_items(text, ReproReview, title_field="title", id_prefix="X-")
                for keep, r in items:
                    dec["choices"][r.id] = "approve" if keep else ("sendback" if r.reviewer_notes else "reject")
                    if r.reviewer_notes:
                        dec.setdefault("notes", {})[r.id] = r.reviewer_notes
            elif gate_id == "G4":
                options, parsed = parse_solutions_md(text)
                dec["choices"] = {b: c for b, c in parsed.items() if c}
                dec["edited_options"] = [o for o in options if o.bug_id in (bug_ids or pending["pending"])]
            else:
                raise DecisionError("G5 has no edit action: request changes on the forge, then approve or reject")
        elif action == "approve" and gate_id == "G4":
            known = {o.id for b in pending["pending"] for o in s.store.list_solutions(s.project.project, run_id, b)}
            bad = [v for v in choices.values() if v not in known]
            if bad:
                raise DecisionError(f"unknown solution id(s): {bad}")
    except (MdParseError, SolutionsParseError) as e:
        raise DecisionError(f"could not parse {md_path.name}: {e}") from e
    return GateDecision.model_validate(dec)


def decide(s: Session, run_id: str, gate_id: str, action: str, **kw: Any) -> dict | None:
    from qap.graph.pipeline import resume

    decision = build_decision(s, run_id, gate_id, action, **kw)
    s.store.set_run_status(run_id, "running")
    try:
        nxt = resume(s.graph, s.deps, run_id, decision.model_dump(mode="json"))
    except Exception as e:
        s.store.set_run_status(run_id, "failed", {"error": f"{type(e).__name__}: {e}"[:2000]})
        raise
    mark_status(s, run_id, nxt)
    return nxt


def list_artifacts(settings: Settings, run_id: str) -> list[str]:
    root = settings.runs_dir / run_id
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and p.suffix in (".md", ".json") and "work" not in p.relative_to(root).parts[:1])


def artifact_path(settings: Settings, run_id: str, name: str) -> Path:
    root = (settings.runs_dir / run_id).resolve()
    p = (root / name).resolve()
    if not str(p).startswith(str(root) + "/") or p.suffix not in (".md", ".json"):
        raise DecisionError("invalid artifact path")
    return p
