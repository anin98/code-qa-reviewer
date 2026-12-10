"""Phase 3, python target: stages 1–4 with G1/G2 find the seeded bugs with no manual test writing,
and every VLOB entry has a failing test. (The web-plugin acceptance is in test_e2e_phase3_web.py.)"""

from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from qap.config import ProjectConfig, Settings
from qap.graph.deps import build_deps
from qap.graph.pipeline import build_graph, resume, start
from qap.models import BugHypothesis, Candidate, Feature, GateDecision
from qap.service import Session, build_decision
from tests.fakes.llm import FakeLLM

RECORDING = Path(__file__).parent / "fakes" / "recordings" / "phase3_python.json"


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
    s = Session(settings=settings, store=store, project=project, deps=deps, graph=graph)
    return {"deps": deps, "graph": graph, "store": store, "project": project.project, "run_id": run_id,
            "settings": settings, "llm": llm, "s": s}


def _dec(**kw) -> dict:
    return GateDecision(**kw).model_dump(mode="json")


def test_left_lane_finds_seeded_bugs(env):
    g, d, store, run_id, s = env["graph"], env["deps"], env["store"], env["run_id"], env["s"]
    pending = start(g, d, run_id, lanes=["left"])
    assert pending["gate_id"] == "G1" and pending["pending"] == ["F-001", "F-002"]

    # G1 reject with notes → re-extraction sees the notes and adds the missing feature
    pending = resume(g, d, run_id, _dec(gate_id="G1", action="reject", reason="Missing: slug generation"))
    assert pending["gate_id"] == "G1" and pending["pending"] == ["F-001", "F-002", "F-003"]
    assert "Missing: slug generation" in env["llm"].calls[-1][1]["content"]

    # G1 edit: rename a feature in the markdown, keep all in scope
    md_path = env["settings"].runs_dir / run_id / "01_features.md"
    md_path.write_text(md_path.read_text().replace("F-003: Slugs", "F-003: URL slugs"))
    dec = build_decision(s, run_id, "G1", "edit")
    assert [i["name"] for i in dec.edited_items][-1] == "URL slugs"
    pending = resume(g, d, run_id, dec.model_dump(mode="json"))
    assert pending["gate_id"] == "G2" and len(pending["pending"]) == 5
    assert store.list_items(run_id, "feature", Feature)[-1].name == "URL slugs"

    # G2 edit: drop H-002, bump H-005 to P1
    md_path = env["settings"].runs_dir / run_id / "03_hypotheses.md"
    md = md_path.read_text().replace("## [x] H-002", "## [ ] H-002")
    md = md.replace("- priority: P3\n- risk: low\n#### rationale\nDocstring says punctuation",
                    "- priority: P1\n- risk: low\n#### rationale\nDocstring says punctuation")
    md_path.write_text(md)
    dec = build_decision(s, run_id, "G2", "edit")
    pending = resume(g, d, run_id, dec.model_dump(mode="json"))
    hyps = {h.id: h for h in store.list_items(run_id, "hypothesis", BugHypothesis)}
    assert hyps["H-005"].priority == "P1"

    # testing → validation → VLOB → G4
    assert pending["gate_id"] == "G4"
    bugs = store.list_bugs(env["project"])
    assert sorted(b.title for b in bugs) == ["paginate skips the first page", "slugify doesn't collapse whitespace",
                                            "split_amount drops the remainder"]
    for b in bugs:
        assert b.source == "left_lane" and b.evidence.fails_on_current
        assert b.evidence.test_path in store.get_bug_files(env["project"], b.id)
    cands = store.list_items(run_id, "candidate", Candidate)
    assert len(cands) == 3  # H-005 passed, H-002 was dropped at G2
    testing = (env["settings"].runs_dir / run_id / "04_testing.md").read_text()
    assert "test_h_005" in testing and "passed" in testing

    # Feature tree (UI read model): module → feature → guess → test result → bug
    from qap.tree import build_tree

    tree = build_tree(store, run_id, env["settings"].runs_dir / run_id)
    feats = [f for m in tree["modules"] for f in m["features"]]
    assert len(feats) == 3 and all(m["name"] and m["name"] != "(root)" for m in tree["modules"])
    assert all(f["module"] for f in feats)
    hyps_v = {h["id"]: h for f in feats for h in f["hypotheses"]}
    assert hyps_v["H-005"]["test"]["result"] == "passed" and hyps_v["H-005"]["candidate"] is None
    assert hyps_v["H-002"]["test"] is None  # dropped at G2, never tested
    with_bug = [h for h in hyps_v.values() if (h["candidate"] or {}).get("bug_id")]
    assert len(with_bug) == 3 and all(h["test"]["result"] == "failed" for h in with_bug)
    assert sum(m["counts"]["bugs"] for m in tree["modules"]) == 3
    assert tree["totals"]["failing"] == 3 and tree["reports"] == []


def test_g2_auto_approve_policy(env, target_repo):
    cfg = target_repo["config"]
    cfg.write_text(cfg.read_text() + "gates: {auto_approve: {G2: {risk: [low]}}}\n")
    d = build_deps(env["settings"], ProjectConfig.load(cfg), env["store"], llm=env["llm"])
    g, run_id = env["graph"], env["run_id"]
    start(g, d, run_id, lanes=["left"])
    resume(g, d, run_id, _dec(gate_id="G1", action="reject", reason="Missing: slug generation"))
    pending = resume(g, d, run_id, _dec(gate_id="G1", action="approve"))
    assert pending["gate_id"] == "G2" and pending["pending"] == ["H-004"]  # the only medium-risk one
    pending = resume(g, d, run_id, _dec(gate_id="G2", action="reject"))
    events = [e for e in env["store"].gate_events(run_id) if e["gate_id"] == "G2"]
    assert events[0]["payload"]["reviewer"] == "auto-policy"
    assert pending["gate_id"] == "G4"
    assert len(env["store"].list_bugs(env["project"])) == 2  # H-004 (slug) was rejected by the human
