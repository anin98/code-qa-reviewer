"""LangGraph assembly: both lanes, the validation box, and the fix half.

  left  : features(1-2) → G1 ─reject→ features
                              └→ hypotheses(3) → G2 → testing(4) ─┐
  right : reports(5) → info(6) → G3 → apply_g3 ─sendback→ reports │
                                          └──────────────────────┤
                                                    validate(7) ←┘
  fix   : vlob(8) → solutions(9) → G4 → spec(10) → execute(11) → G5 → finalize
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from qap import progress
from qap.graph.deps import Deps
from qap.graph.gates import MAX_G1_LOOPS, gate_g1, gate_g2, gate_g3, gate_g4, gate_g5
from qap.graph.nodes.execute import execute_node
from qap.graph.nodes.finalize import finalize_node
from qap.graph.nodes.left import features_node, hypotheses_node, testing_node
from qap.graph.nodes.right import apply_g3_node, reports_node
from qap.graph.nodes.solutions import solutions_node
from qap.graph.nodes.spec import spec_node
from qap.graph.nodes.validate import validate_node
from qap.graph.nodes.vlob import vlob_node
from qap.graph.state import PipelineState


def _start(state: PipelineState) -> str:
    lanes = state.get("lanes") or []
    return "features" if "left" in lanes else "reports" if "right" in lanes else "vlob"


def _after_left(state: PipelineState) -> str:
    """Where the left lane hands over: the right lane if requested, else validation."""
    return "reports" if "right" in (state.get("lanes") or []) else "validate"


def _after_g1(state: PipelineState) -> str:
    if state.get("g1_action") == "reject":
        return "features" if state.get("g1_loops", 0) <= MAX_G1_LOOPS else _after_left(state)
    return "hypotheses"


def _after_g3(state: PipelineState) -> str:
    return "reports" if state.get("reports_todo") else "validate"


def _after_vlob(state: PipelineState) -> str:
    return "solutions" if state.get("bug_ids") else "finalize"


def _after_spec(state: PipelineState) -> str:
    return "execute" if state.get("specs") else "finalize"


def _after_execute(state: PipelineState) -> str:
    return "gate_g5" if any(o.get("pr") for o in state.get("outcomes", {}).values()) else "finalize"


def build_graph() -> StateGraph:
    g = StateGraph(PipelineState, context_schema=Deps)
    for name, fn in [("features", features_node), ("gate_g1", gate_g1), ("hypotheses", hypotheses_node),
                     ("gate_g2", gate_g2), ("testing", testing_node), ("reports", reports_node),
                     ("gate_g3", gate_g3), ("apply_g3", apply_g3_node), ("validate", validate_node),
                     ("vlob", vlob_node), ("solutions", solutions_node), ("gate_g4", gate_g4), ("spec", spec_node),
                     ("execute", execute_node), ("gate_g5", gate_g5), ("finalize", finalize_node)]:
        g.add_node(name, fn if name.startswith("gate_") else progress.tracked(name, fn))
    g.add_conditional_edges(START, _start, ["features", "reports", "vlob"])
    # left lane
    g.add_edge("features", "gate_g1")
    g.add_conditional_edges("gate_g1", _after_g1, ["features", "hypotheses", "reports", "validate"])
    g.add_edge("hypotheses", "gate_g2")
    g.add_edge("gate_g2", "testing")
    g.add_conditional_edges("testing", _after_left, ["reports", "validate"])
    # right lane
    g.add_edge("reports", "gate_g3")
    g.add_edge("gate_g3", "apply_g3")
    g.add_conditional_edges("apply_g3", _after_g3, ["reports", "validate"])
    # validation box → fix half
    g.add_edge("validate", "vlob")
    g.add_conditional_edges("vlob", _after_vlob, ["solutions", "finalize"])
    g.add_edge("solutions", "gate_g4")
    g.add_edge("gate_g4", "spec")
    g.add_conditional_edges("spec", _after_spec, ["execute", "finalize"])
    g.add_conditional_edges("execute", _after_execute, ["gate_g5", "finalize"])
    g.add_edge("gate_g5", "finalize")
    g.add_edge("finalize", END)
    return g


@contextmanager
def postgres_checkpointer(database_url: str) -> Iterator[PostgresSaver]:
    with PostgresSaver.from_conn_string(database_url) as saver:
        saver.setup()
        yield saver


def thread_config(run_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": run_id}, "recursion_limit": 100}


def pending_interrupt(graph, run_id: str) -> dict | None:
    snap = graph.get_state(thread_config(run_id))
    for intr in snap.interrupts or ():
        return intr.value
    for task in snap.tasks or ():
        for intr in getattr(task, "interrupts", ()) or ():
            return intr.value
    return None


def start(graph, deps: Deps, run_id: str, bug_ids: list[str] | None = None, lanes: list[str] | None = None
          ) -> dict | None:
    init: dict[str, Any] = {"run_id": run_id, "project": deps.project.project, "bug_ids": bug_ids or [],
                            "lanes": lanes or []}
    if "right" in (lanes or []):
        init["reports_todo"] = None
    graph.invoke(init, thread_config(run_id), context=deps)
    return pending_interrupt(graph, run_id)


def resume(graph, deps: Deps, run_id: str, decision: dict) -> dict | None:
    graph.invoke(Command(resume=decision), thread_config(run_id), context=deps)
    return pending_interrupt(graph, run_id)
