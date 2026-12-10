"""HTTP API + review UI (spec Phase 5).

    uv run uvicorn 'qap.api.app:create_app' --factory --port 8000

Every mutating call that can take minutes (start a run, resume a gate) runs in a
background thread with its own session; requests return immediately and the UI
polls. A per-run lock rejects double submits with 409.

GitHub webhook: POST /api/webhooks/github starts a right-lane run for the project
whose qap.yaml path is in env QAP_WEBHOOK_CONFIG, when an issue is opened/labeled
with one of the labels in that project's `github_issues` bug source. If env
GITHUB_WEBHOOK_SECRET is set, the X-Hub-Signature-256 header must match.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import traceback
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from qap.config import ProjectConfig, Settings
from qap.service import (LANES, DecisionError, artifact_path, build_decision, decide, list_artifacts, mark_status,
                         open_session)

STATIC = Path(__file__).parent / "static"


class StartRun(BaseModel):
    config_path: str
    lanes: list[str] = Field(default_factory=lambda: ["left", "right"])
    bug_ids: list[str] = Field(default_factory=list)


class GateAction(BaseModel):
    action: str
    bug_ids: list[str] | None = None
    choices: dict[str, str] = Field(default_factory=dict)
    reason: str = ""
    out_of_scope: str = ""
    reviewer: str = "ui"


class ImportBug(BaseModel):
    config_path: str
    title: str
    test_path: str  # repo-relative destination, e.g. tests/qap/test_x.py
    test_content: str
    test_command: str | None = None
    severity: str = "medium"
    root_cause: str = "unknown"
    description: str = ""
    origin: list[str] = Field(default_factory=lambda: ["manual"])


def _jsonable(row: dict | None) -> dict | None:
    return json.loads(json.dumps(row, default=str)) if row is not None else None


def create_app(settings: Settings | None = None, **dep_overrides: Any) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(title="qap review", version="0.1.0")
    busy: set[str] = set()
    busy_lock = threading.Lock()

    # -------------------------------------------------------------- helpers
    def store():
        from qap.store import Store

        s = Store(settings.database_url)
        s.setup()
        return s

    def claim(run_id: str) -> None:
        with busy_lock:
            if run_id in busy:
                raise HTTPException(409, f"run {run_id} is already running")
            busy.add(run_id)

    def release(run_id: str) -> None:
        with busy_lock:
            busy.discard(run_id)

    def background(run_id: str, fn) -> None:
        def work():
            try:
                fn()
            except Exception as e:
                st = store()
                try:
                    st.set_run_status(run_id, "failed", {"error": f"{type(e).__name__}: {e}"[:2000],
                                                         "traceback": traceback.format_exc()[-4000:]})
                finally:
                    st.close()
            finally:
                release(run_id)

        threading.Thread(target=work, name=f"qap-{run_id}", daemon=True).start()

    def start_in_background(config_path: str, lanes: list[str], bug_ids: list[str]) -> str:
        bad = set(lanes) - LANES
        if bad or not lanes:
            raise HTTPException(422, f"lanes must be a non-empty subset of {sorted(LANES)}")
        try:
            project = ProjectConfig.load(config_path)
        except (OSError, ValueError) as e:
            raise HTTPException(422, f"cannot load config: {e}")
        st = store()
        try:
            run_id = st.new_run_id(project.project)
            st.create_run(run_id, project.project, str(project.config_path), {"lanes": lanes})
        finally:
            st.close()
        claim(run_id)

        def job():
            from qap.graph.pipeline import start

            with open_session(config_path=project.config_path, settings=settings, **dep_overrides) as s:
                pending = start(s.graph, s.deps, run_id, bug_ids, [ln for ln in lanes if ln != "fix"])
                mark_status(s, run_id, pending)

        background(run_id, job)
        return run_id

    # -------------------------------------------------------------- read
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/runs")
    def runs(project: str | None = None):
        st = store()
        try:
            return [_jsonable(r) for r in st.list_runs(project, limit=200)]
        finally:
            st.close()

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        st = store()
        try:
            r = st.get_run(run_id)
            if not r:
                raise HTTPException(404, f"unknown run {run_id}")
            payload = r["payload"] or {}
            return {
                "run": _jsonable(r),
                "busy": run_id in busy,
                "pending": payload.get("pending") if str(r["status"]).startswith("waiting:") else None,
                "funnel": payload.get("funnel", {}),
                "bugs": [b.model_dump(mode="json") for b in st.list_bugs(r["project"])],
                "prs": [p.model_dump(mode="json") for p in st.list_prs(r["project"], run_id)],
                "gate_events": [_jsonable(e) for e in st.gate_events(run_id)],
                "llm_usage": _jsonable(st.llm_usage(run_id)),
                "events": [_jsonable(e) for e in st.events(run_id, limit=60)],
                "artifacts": list_artifacts(settings, run_id),
            }
        finally:
            st.close()

    @app.get("/api/inbox")
    def inbox():
        st = store()
        try:
            out = []
            for r in st.list_runs(None, limit=500):
                if str(r["status"]).startswith("waiting:"):
                    out.append({"run_id": r["run_id"], "project": r["project"], "status": r["status"],
                                "updated_at": str(r["updated_at"]), "pending": (r["payload"] or {}).get("pending")})
            return out
        finally:
            st.close()

    @app.get("/api/runs/{run_id}/tree")
    def run_tree(run_id: str):
        from qap.tree import build_tree

        st = store()
        try:
            if not st.get_run(run_id):
                raise HTTPException(404, f"unknown run {run_id}")
            return build_tree(st, run_id, settings.runs_dir / run_id)
        finally:
            st.close()

    @app.get("/api/runs/{run_id}/artifacts/{name:path}")
    def get_artifact(run_id: str, name: str):
        try:
            p = artifact_path(settings, run_id, name)
        except DecisionError as e:
            raise HTTPException(400, str(e))
        if not p.is_file():
            raise HTTPException(404, "no such artifact")
        return PlainTextResponse(p.read_text(), media_type="text/markdown" if p.suffix == ".md" else "application/json")

    @app.put("/api/runs/{run_id}/artifacts/{name:path}")
    async def put_artifact(run_id: str, name: str, request: Request):
        try:
            p = artifact_path(settings, run_id, name)
        except DecisionError as e:
            raise HTTPException(400, str(e))
        if p.suffix != ".md" or not p.is_file():
            raise HTTPException(400, "only existing .md artifacts can be edited")
        st = store()
        try:
            r = st.get_run(run_id)
        finally:
            st.close()
        if not r or not str(r["status"]).startswith("waiting:") or run_id in busy:
            raise HTTPException(409, "artifacts can only be edited while the run waits at a gate")
        p.write_text((await request.body()).decode())
        return {"saved": name}

    # -------------------------------------------------------------- write
    @app.post("/api/runs", status_code=202)
    def create_run(body: StartRun):
        return {"run_id": start_in_background(body.config_path, body.lanes, body.bug_ids)}

    @app.post("/api/runs/{run_id}/gates/{gate_id}", status_code=202)
    def gate(run_id: str, gate_id: str, body: GateAction):
        claim(run_id)
        try:
            with open_session(run_id=run_id, settings=settings, **dep_overrides) as s:
                build_decision(s, run_id, gate_id, body.action, bug_ids=body.bug_ids, choices=body.choices,
                               reason=body.reason, out_of_scope=body.out_of_scope, reviewer=body.reviewer)
        except DecisionError as e:
            release(run_id)
            msg = str(e)
            raise HTTPException(409 if "waiting" in msg or "not pending" in msg else 422, msg)
        except Exception:
            release(run_id)
            raise

        def job():
            with open_session(run_id=run_id, settings=settings, **dep_overrides) as s:
                decide(s, run_id, gate_id, body.action, bug_ids=body.bug_ids, choices=body.choices,
                       reason=body.reason, out_of_scope=body.out_of_scope, reviewer=body.reviewer)

        st = store()
        try:
            st.set_run_status(run_id, "running")
        finally:
            st.close()
        background(run_id, job)
        return {"run_id": run_id, "accepted": body.action}

    @app.post("/api/bugs/import")
    def import_bug(body: ImportBug):
        """Same as `qap import-bug`: the test must fail deterministically in the sandbox first."""
        from qap.graph.deps import build_deps
        from qap.models import VerifiedBug
        from qap.validation.failure import NotReproduced, verify_failure

        try:
            project = ProjectConfig.load(body.config_path)
        except (OSError, ValueError) as e:
            raise HTTPException(422, f"cannot load config: {e}")
        st = store()
        try:
            deps = build_deps(settings, project, st, **dep_overrides)
            command = body.test_command or deps.plugin.test_command(project, body.test_path)
            files = {**deps.plugin.support_files(project), body.test_path: body.test_content}
            sb = project.sandbox
            try:
                ev = verify_failure(sandbox=deps.sandbox, plugin=deps.plugin, repo_path=project.repo_path,
                                    files=files, test_path=body.test_path, test_command=command,
                                    runs=project.validation.flaky_runs, setup=None, network=sb.network,
                                    timeout_s=sb.timeout_s)
            except NotReproduced as e:
                raise HTTPException(422, f"not added to VLOB: {e}")
            bug = VerifiedBug(id=st.new_bug_id(project.project), source="right_lane", origin_ids=body.origin,
                              title=body.title, severity=body.severity, root_cause_guess=body.root_cause,
                              evidence=ev, description=body.description)
            st.put_bug(project.project, bug)
            for path, content in files.items():
                st.put_bug_file(project.project, bug.id, path, content)
            return bug.model_dump(mode="json")
        finally:
            st.close()

    @app.post("/api/webhooks/github", status_code=202)
    async def github_webhook(request: Request):
        raw = await request.body()
        secret = os.environ.get("GITHUB_WEBHOOK_SECRET")
        if secret:
            sig = request.headers.get("X-Hub-Signature-256", "")
            want = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, want):
                raise HTTPException(401, "bad signature")
        if request.headers.get("X-GitHub-Event") != "issues":
            return JSONResponse({"ignored": "not an issues event"}, status_code=200)
        event = json.loads(raw or b"{}")
        if event.get("action") not in ("opened", "labeled"):
            return JSONResponse({"ignored": f"action {event.get('action')}"}, status_code=200)
        cfg = os.environ.get("QAP_WEBHOOK_CONFIG")
        if not cfg:
            raise HTTPException(503, "QAP_WEBHOOK_CONFIG is not set")
        project = ProjectConfig.load(cfg)
        wanted = {lab for src in project.bug_sources if src.get("type") == "github_issues"
                  for lab in src.get("labels", ["bug"])}
        labels = {lab.get("name") for lab in (event.get("issue") or {}).get("labels", [])}
        if not wanted & labels:
            return JSONResponse({"ignored": "no matching label"}, status_code=200)
        return {"run_id": start_in_background(str(project.config_path), ["right"], [])}

    # -------------------------------------------------------------- UI
    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
