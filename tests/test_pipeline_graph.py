"""Graph-level tests: real nodes + test Postgres store, fake LLM, scripted executor,
local forge, unsafe local sandbox, in-memory checkpointer (allowed in unit tests only)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from qap.config import ProjectConfig, Settings
from qap.graph.deps import build_deps
from qap.graph.pipeline import build_graph, pending_interrupt, resume, start
from qap.models import GateDecision, VerifiedBug
from qap.validation.failure import NotReproduced, verify_failure
from tests.conftest import SEEDS
from tests.fakes.llm import FakeLLM

RECORDING = Path(__file__).parent / "fakes" / "recordings" / "phase1.json"


@pytest.fixture(autouse=True)
def _unsafe_local(monkeypatch):
    monkeypatch.setenv("QAP_ALLOW_UNSAFE_LOCAL_SANDBOX", "1")
    monkeypatch.setenv("QAP_SANDBOX", "local-unsafe")


@pytest.fixture
def env(target_repo, store, db_url, tmp_path):
    settings = Settings(database_url=db_url, runs_dir=tmp_path / "runs", data_dir=tmp_path / ".qap")
    project = ProjectConfig.load(target_repo["config"])
    deps = build_deps(settings, project, store, llm=FakeLLM.from_file(RECORDING, log_sink=store.log_llm_call))
    graph = build_graph().compile(checkpointer=InMemorySaver())
    return {**target_repo, "deps": deps, "graph": graph, "store": store, "settings": settings}


def import_seed_bug(env) -> VerifiedBug:
    d = env["deps"]
    rel = "tests/qap/test_split_amount_sums.py"
    content = (SEEDS / "test_split_amount_sums.py").read_text()
    ev = verify_failure(sandbox=d.sandbox, plugin=d.plugin, repo_path=d.project.repo_path, files={rel: content},
                        test_path=rel, test_command=f"{d.suite_command} {rel}", runs=3, setup=None, network=False,
                        timeout_s=120)
    bug = VerifiedBug(id=env["store"].new_bug_id(d.project.project), source="right_lane", origin_ids=["BR-001"],
                      title="split_amount drops the remainder", severity="high",
                      root_cause_guess="src/minishop/money.py split_amount ignores cents % parts", evidence=ev)
    env["store"].put_bug(d.project.project, bug)
    env["store"].put_bug_file(d.project.project, bug.id, rel, content)
    return bug


def test_verify_rejects_passing_test(env):
    d = env["deps"]
    with pytest.raises(NotReproduced, match="passed"):
        verify_failure(sandbox=d.sandbox, plugin=d.plugin, repo_path=d.project.repo_path,
                       files={"tests/qap/test_ok.py": "def test_ok():\n    assert True\n"},
                       test_path="tests/qap/test_ok.py", test_command=f"{d.suite_command} tests/qap/test_ok.py",
                       runs=3, setup=None, network=False, timeout_s=60)


def test_verify_rejects_erroring_test(env):
    d = env["deps"]
    with pytest.raises(NotReproduced, match="errored"):
        verify_failure(sandbox=d.sandbox, plugin=d.plugin, repo_path=d.project.repo_path,
                       files={"tests/qap/test_bad.py": "import does_not_exist\n"},
                       test_path="tests/qap/test_bad.py", test_command=f"{d.suite_command} tests/qap/test_bad.py",
                       runs=1, setup=None, network=False, timeout_s=60)


def test_full_flow_approve(env):
    bug = import_seed_bug(env)
    g, d, store, project = env["graph"], env["deps"], env["store"], env["deps"].project.project
    run_id = store.new_run_id(project)
    store.create_run(run_id, project, str(d.project.config_path))

    pending = start(g, d, run_id)
    assert pending["gate_id"] == "G4" and pending["pending"] == [bug.id]
    assert set(pending) >= {"gate_id", "run_id", "artifact_path", "summary", "options"}
    assert store.get_bug(project, bug.id).status == "solution_proposed"
    assert (env["settings"].runs_dir / run_id / "09_solutions.md").exists()
    assert len(store.list_solutions(project, run_id, bug.id)) == 2
    # the recording's first response is invalid → one retry was logged
    assert store.llm_usage(run_id)["calls"] == 2

    pending = resume(g, d, run_id, GateDecision(gate_id="G4", action="approve").model_dump(mode="json"))
    assert pending["gate_id"] == "G5"
    spec = (env["settings"].runs_dir / run_id / "specs" / f"{bug.id}.md").read_text()
    assert "divmod" in spec and "Don't modify or weaken" in spec
    prs = store.list_prs(project, run_id)
    assert len(prs) == 1 and prs[0].branch == f"qap/{bug.id}" and prs[0].flagged == []
    assert store.get_bug(project, bug.id).status == "pr_open"

    pending = resume(g, d, run_id, GateDecision(gate_id="G5", action="approve").model_dump(mode="json"))
    assert pending is None
    assert store.get_bug(project, bug.id).status == "fixed"
    assert [e["gate_id"] for e in store.gate_events(run_id)] == ["G4", "G5"]
    assert store.get_run(run_id)["status"] == "done"


def test_g4_reject_parks_bug_as_wontfix(env):
    bug = import_seed_bug(env)
    g, d, store, project = env["graph"], env["deps"], env["store"], env["deps"].project.project
    run_id = store.new_run_id(project)
    store.create_run(run_id, project, str(d.project.config_path))
    start(g, d, run_id)
    nxt = resume(g, d, run_id, GateDecision(gate_id="G4", action="reject", reason="by design").model_dump(mode="json"))
    assert nxt is None
    assert store.get_bug(project, bug.id).status == "wontfix"
    assert store.list_prs(project, run_id) == []


def test_g4_edit_choice_and_g5_reject_closes_pr(env):
    from qap.artifacts import parse_solutions_md

    bug = import_seed_bug(env)
    g, d, store, project = env["graph"], env["deps"], env["store"], env["deps"].project.project
    run_id = store.new_run_id(project)
    store.create_run(run_id, project, str(d.project.config_path))
    pending = start(g, d, run_id)
    md_path = Path(pending["artifact_path"])
    md = md_path.read_text()
    md = md.replace(f"### [x] {bug.id}-S1", f"### [ ] {bug.id}-S1").replace(f"### [ ] {bug.id}-S2", f"### [x] {bug.id}-S2")
    md = md.replace("Patch the last item", "Patch the last item")  # untouched text stays identical
    md_path.write_text(md)
    opts, choices = parse_solutions_md(md)
    dec = GateDecision(gate_id="G4", action="edit", choices={k: v for k, v in choices.items() if v},
                       edited_options=opts)
    pending = resume(g, d, run_id, dec.model_dump(mode="json"))
    spec = (env["settings"].runs_dir / run_id / "specs" / f"{bug.id}.md").read_text()
    assert "leftover" in spec  # option S2's approach text
    assert pending["gate_id"] == "G5"
    resume(g, d, run_id, GateDecision(gate_id="G5", action="reject", reason="prefer S1").model_dump(mode="json"))
    pr = store.list_prs(project, run_id)[0]
    assert pr.state == "closed"
    assert store.get_bug(project, bug.id).status == "needs-human"
    assert "prefer S1" in env["deps"].forge.read(pr.number)["comments"][0]


def test_executor_failure_parks_needs_human_without_pr(env, tmp_path):
    bug = import_seed_bug(env)
    (tmp_path / "patches" / "BUG-001.diff").write_text("garbage\n")
    g, d, store, project = env["graph"], env["deps"], env["store"], env["deps"].project.project
    run_id = store.new_run_id(project)
    store.create_run(run_id, project, str(d.project.config_path))
    start(g, d, run_id)
    nxt = resume(g, d, run_id, GateDecision(gate_id="G4", action="approve").model_dump(mode="json"))
    assert nxt is None
    assert store.get_bug(project, bug.id).status == "needs-human"
    assert store.list_prs(project, run_id) == []
    out = (env["settings"].runs_dir / run_id / "11_execution.json").read_text()
    assert "budget exhausted" in out


def test_partial_gate_decisions_replay_in_order(env):
    """Two bugs, decided one at a time: the gate interrupts again for the remainder."""
    b1 = import_seed_bug(env)
    b2 = import_seed_bug(env)
    g, d, store, project = env["graph"], env["deps"], env["store"], env["deps"].project.project
    run_id = store.new_run_id(project)
    store.create_run(run_id, project, str(d.project.config_path))
    pending = start(g, d, run_id)
    assert pending["pending"] == [b1.id, b2.id]
    pending = resume(g, d, run_id, GateDecision(gate_id="G4", action="reject", bug_ids=[b2.id]).model_dump(mode="json"))
    assert pending["gate_id"] == "G4" and pending["pending"] == [b1.id]
    pending = resume(g, d, run_id, GateDecision(gate_id="G4", action="approve").model_dump(mode="json"))
    assert store.get_bug(project, b2.id).status == "wontfix"
    assert pending["gate_id"] == "G5" and pending["pending"] == [b1.id]
