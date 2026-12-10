"""Phase 2 acceptance (spec §9): of 5 seeded bug reports (3 real, 1 duplicate, 1 invalid),
the 3 real ones reach the VLOB, the duplicate is merged, and the invalid one is rejected with a reason.

In-process graph tests use the unsafe local sandbox; the CLI test (QAP_E2E=1) runs the
same flow through `qap` subprocesses, the Docker sandbox and PostgresSaver.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from qap.config import ProjectConfig, Settings
from qap.graph.deps import build_deps
from qap.graph.pipeline import build_graph, resume, start
from qap.models import Candidate, GateDecision, ReportOutcome
from tests.fakes.llm import FakeLLM

RECORDING = Path(__file__).parent / "fakes" / "recordings" / "phase2.json"


@pytest.fixture
def env(target_repo, store, db_url, tmp_path, monkeypatch):
    monkeypatch.setenv("QAP_ALLOW_UNSAFE_LOCAL_SANDBOX", "1")
    monkeypatch.setenv("QAP_SANDBOX", "local-unsafe")
    settings = Settings(database_url=db_url, runs_dir=tmp_path / "runs", data_dir=tmp_path / ".qap")
    project = ProjectConfig.load(target_repo["config"])
    llm = FakeLLM.from_file(RECORDING, log_sink=store.log_llm_call)
    deps = build_deps(settings, project, store, llm=llm)
    graph = build_graph().compile(checkpointer=InMemorySaver())
    run_id = store.new_run_id(project.project)
    store.create_run(run_id, project.project, str(project.config_path))
    return {"deps": deps, "graph": graph, "store": store, "project": project.project, "run_id": run_id,
            "settings": settings, "llm": llm}


def _dec(**kw) -> dict:
    return GateDecision(**kw).model_dump(mode="json")


def test_right_lane_acceptance(env):
    g, d, store, project, run_id = env["graph"], env["deps"], env["store"], env["project"], env["run_id"]
    pending = start(g, d, run_id, lanes=["right"])
    assert pending["gate_id"] == "G3"
    assert pending["pending"] == ["BR-001", "BR-002", "BR-003", "BR-004"]  # BR-005 rejected at stage 5

    outcomes = {o.report.id: o for o in store.list_items(run_id, "report", ReportOutcome)}
    assert outcomes["BR-005"].status == "not_a_bug" and "Lowercasing is intentional" in outcomes["BR-005"].reason
    assert outcomes["BR-002"].attempts == 2  # first test passed on current code → iterated
    md = (env["settings"].runs_dir / run_id / "06_repro.md").read_text()
    assert "## [x] BR-001" in md and "BR-005" in md

    pending = resume(g, d, run_id, _dec(gate_id="G3", action="approve"))
    assert pending["gate_id"] == "G4"
    bugs = store.list_bugs(project)
    assert len(bugs) == 3, [b.title for b in bugs]
    by_title = {b.title: b for b in bugs}
    split = by_title["split_amount drops the remainder"]
    assert split.origin_ids == ["BR-001"] and split.duplicates == ["BR-004"]
    assert {b.severity for b in bugs} == {"high", "medium"}
    assert all(b.evidence.fails_on_current and b.evidence.flaky_check_runs == 3 for b in bugs)
    assert all(b.source == "right_lane" for b in bugs)
    cands = {c.id: c for c in store.list_items(run_id, "candidate", Candidate)}
    assert cands["CR-BR-004"].status == "merged" and cands["CR-BR-004"].bug_id == split.id
    # every VLOB entry has its failing test stored for stage 11
    for b in bugs:
        assert b.evidence.test_path in store.get_bug_files(project, b.id)
    funnel = store.get_run(run_id)
    val = (env["settings"].runs_dir / run_id / "07_validation.md").read_text()
    assert "merged" in val and "verified" in val

    # Reproduction view (UI read model)
    from qap.tree import build_tree

    rep = {r["id"]: r for r in build_tree(store, run_id, env["settings"].runs_dir / run_id)["reports"]}
    assert len(rep) == 5 and rep["BR-005"]["status"] == "not_a_bug" and rep["BR-005"]["test"] is None
    assert rep["BR-001"]["candidate"]["bug_id"] == split.id and rep["BR-001"]["test"]["content"]
    assert rep["BR-004"]["candidate"]["status"] == "merged"


def test_g3_sendback_loops_then_parks(env):
    g, d, store, run_id = env["graph"], env["deps"], env["store"], env["run_id"]
    start(g, d, run_id, lanes=["right"])
    # send BR-003 back twice with notes (max loops = 2), approve the rest
    pending = resume(g, d, run_id, _dec(gate_id="G3", action="reject", bug_ids=["BR-003"],
                                        reason="also cover tabs and newlines"))
    assert pending["gate_id"] == "G3" and "BR-003" not in pending["pending"]
    pending = resume(g, d, run_id, _dec(gate_id="G3", action="approve"))
    # back at G3 for the re-reproduced report only
    assert pending["gate_id"] == "G3" and pending["pending"] == ["BR-003"]
    calls = [m for m in env["llm"].calls if "Bug report BR-003 " in m[1]["content"]]
    assert "also cover tabs and newlines" in calls[-1][1]["content"]
    pending = resume(g, d, run_id, _dec(gate_id="G3", action="reject", reason="still not it"))
    assert pending["gate_id"] == "G3" and pending["pending"] == ["BR-003"]
    pending = resume(g, d, run_id, _dec(gate_id="G3", action="reject", reason="third time"))
    out = {o.report.id: o for o in store.list_items(run_id, "report", ReportOutcome)}
    assert out["BR-003"].status == "parked" and out["BR-003"].loops == 2
    assert pending["gate_id"] == "G4"


def test_g3_edit_parses_markdown(env):
    from qap.service import Session, build_decision

    g, d, store, run_id = env["graph"], env["deps"], env["store"], env["run_id"]
    start(g, d, run_id, lanes=["right"])
    path = env["settings"].runs_dir / run_id / "06_repro.md"
    md = path.read_text()
    md = md.replace("## [x] BR-002", "## [ ] BR-002")  # unticked, no notes → reject
    md = md.replace("## [x] BR-003", "## [ ] BR-003")
    md = re.sub(r"(## \[ \] BR-003.*?#### reviewer_notes\n)", r"\1Please use a tab character too.\n", md, flags=re.S)
    path.write_text(md)
    s = Session(settings=env["settings"], store=store, project=d.project, deps=d, graph=g)
    dec = build_decision(s, run_id, "G3", "edit")
    assert dec.choices == {"BR-001": "approve", "BR-002": "reject", "BR-003": "sendback", "BR-004": "approve"}
    assert dec.notes["BR-003"].startswith("Please use a tab")


def test_known_reports_are_skipped_next_run(env):
    g, d, store, project = env["graph"], env["deps"], env["store"], env["project"]
    start(g, d, env["run_id"], lanes=["right"])
    resume(g, d, env["run_id"], _dec(gate_id="G3", action="approve"))
    run2 = store.new_run_id(project)
    store.create_run(run2, project, str(d.project.config_path))
    pending = start(g, d, run2, lanes=["right"])
    assert pending is None  # BR-005 is not a bug → nothing to review, nothing new in the VLOB
    outs = store.list_items(run2, "report", ReportOutcome)
    assert {o.report.id for o in outs} == {"BR-005"}  # the 4 now in VLOB (origins/duplicates) are skipped
