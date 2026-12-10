"""Phase 5 acceptance: the whole flow runs over HTTP (what the UI calls), no CLI.

Real Postgres test DB; recorded LLM; unsafe local sandbox (no Docker); scripted
executor + local forge from the target_repo fixture's qap.yaml.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qap.api.app import create_app
from qap.config import Settings
from tests.conftest import SEEDS
from tests.fakes.llm import FakeLLM

RECORDING = Path(__file__).parent / "fakes" / "recordings" / "phase1.json"


@pytest.fixture(autouse=True)
def _unsafe_local(monkeypatch):
    monkeypatch.setenv("QAP_ALLOW_UNSAFE_LOCAL_SANDBOX", "1")
    monkeypatch.setenv("QAP_SANDBOX", "local-unsafe")


@pytest.fixture
def client(db_url, tmp_path):
    settings = Settings(database_url=db_url, runs_dir=tmp_path / "runs", data_dir=tmp_path / ".qap")
    app = create_app(settings=settings, llm=FakeLLM.from_file(RECORDING))
    with TestClient(app) as c:
        yield c


def wait_for(client, run_id: str, predicate, timeout: float = 90) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        d = client.get(f"/api/runs/{run_id}").json()
        status = d["run"]["status"]
        if status == "failed":
            pytest.fail(f"run failed: {d['run']['payload'].get('error')}\n{d['run']['payload'].get('traceback')}")
        if predicate(status) and not d["busy"]:
            return d
        time.sleep(0.3)
    pytest.fail(f"timed out; last status {status}")


def test_full_flow_over_http(client, target_repo):
    cfg = str(target_repo["config"])

    # import the seeded bug (the endpoint verifies the test fails 3x first)
    r = client.post("/api/bugs/import", json={
        "config_path": cfg, "title": "split_amount drops the remainder", "severity": "high",
        "test_path": "tests/qap/test_split_amount_sums.py",
        "test_content": (SEEDS / "test_split_amount_sums.py").read_text(),
        "root_cause": "src/minishop/money.py split_amount ignores cents % parts", "origin": ["BR-001"]})
    assert r.status_code == 200, r.text
    bug_id = r.json()["id"]
    bad = client.post("/api/bugs/import", json={"config_path": cfg, "title": "x", "test_path": "tests/qap/test_ok.py",
                                                "test_content": "def test_ok():\n    assert True\n"})
    assert bad.status_code == 422 and "not added" in bad.json()["detail"]

    # start a fix-lane run → waits at G4
    r = client.post("/api/runs", json={"config_path": cfg, "lanes": ["fix"]})
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]
    d = wait_for(client, run_id, lambda s: s == "waiting:G4")
    assert d["pending"]["gate_id"] == "G4" and d["pending"]["pending"] == [bug_id]
    assert "09_solutions.md" in d["artifacts"]
    assert any(i["run_id"] == run_id for i in client.get("/api/inbox").json())

    # wrong gate → 409, run untouched
    r = client.post(f"/api/runs/{run_id}/gates/G5", json={"action": "approve"})
    assert r.status_code == 409

    # edit the solutions markdown in the "UI": tick S2 instead of S1, then submit the edit
    url = f"/api/runs/{run_id}/artifacts/09_solutions.md"
    text = client.get(url).text
    text = text.replace(f"### [x] {bug_id}-S1", f"### [ ] {bug_id}-S1").replace(f"### [ ] {bug_id}-S2",
                                                                              f"### [x] {bug_id}-S2")
    assert client.put(url, content=text).status_code == 200
    r = client.post(f"/api/runs/{run_id}/gates/G4", json={"action": "edit", "reviewer": "ui-test"})
    assert r.status_code == 202, r.text

    d = wait_for(client, run_id, lambda s: s == "waiting:G5")
    assert len(d["prs"]) == 1 and d["prs"][0]["branch"] == f"qap/{bug_id}"
    spec = client.get(f"/api/runs/{run_id}/artifacts/specs/{bug_id}.md").text
    assert "leftover" in spec  # option S2's approach made it into the spec

    # artifacts are read-only while not waiting? (still waiting at G5: editing allowed) — now approve G5
    r = client.post(f"/api/runs/{run_id}/gates/G5", json={"action": "approve"})
    assert r.status_code == 202
    d = wait_for(client, run_id, lambda s: s == "done")
    assert next(b for b in d["bugs"] if b["id"] == bug_id)["status"] == "fixed"
    assert [e["gate_id"] for e in d["gate_events"]] == ["G4", "G5"]
    assert d["gate_events"][0]["payload"]["reviewer"] == "ui-test"
    assert d["funnel"]["prs_opened"] == 1

    # editing after the run is done is refused
    assert client.put(url, content="x").status_code == 409
    assert run_id not in [i["run_id"] for i in client.get("/api/inbox").json()]


def test_unknown_lane_and_bad_config(client, target_repo):
    assert client.post("/api/runs", json={"config_path": str(target_repo["config"]), "lanes": ["nope"]}).status_code == 422
    assert client.post("/api/runs", json={"config_path": "/does/not/exist.yaml", "lanes": ["fix"]}).status_code == 422


@pytest.mark.parametrize("path", ["..%2F..%2Fsecret.md", "%2E%2E/%2E%2E/etc/passwd", "../x.md", "x.txt"])
def test_artifact_path_traversal_refused(client, path):
    r = client.get(f"/api/runs/some-run/artifacts/{path}")
    assert 400 <= r.status_code < 500


def test_webhook_signature(client, monkeypatch, target_repo):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("QAP_WEBHOOK_CONFIG", str(target_repo["config"]))
    body = json.dumps({"action": "opened", "issue": {"labels": [{"name": "bug"}]}}).encode()
    r = client.post("/api/webhooks/github", content=body,
                    headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": "sha256=deadbeef"})
    assert r.status_code == 401
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    # valid signature; the fixture config has no github_issues source → ignored, no run started
    r = client.post("/api/webhooks/github", content=body, headers={"X-GitHub-Event": "issues", "X-Hub-Signature-256": sig})
    assert r.status_code == 200 and "no matching label" in r.json()["ignored"]
    r = client.post("/api/webhooks/github", content=b"{}", headers={
        "X-GitHub-Event": "ping", "X-Hub-Signature-256": "sha256=" + hmac.new(b"s3cret", b"{}", hashlib.sha256).hexdigest()})
    assert r.status_code == 200


def test_ui_and_health(client):
    assert client.get("/healthz").json() == {"ok": True}
    r = client.get("/")
    assert r.status_code == 200 and "qap review" in r.text and "<script>" in r.text


def test_gate_message_links_to_ui(monkeypatch):
    from qap.notify.base import gate_message

    assert "review UI" not in gate_message("r-1", "G4", "s", "/a.md")
    monkeypatch.setenv("QAP_UI_URL", "http://qap.local:8000/")
    assert "http://qap.local:8000/#/runs/r-1" in gate_message("r-1", "G4", "s", "/a.md")
