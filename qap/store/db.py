"""Postgres persistence: one table per model type, JSONB payload + indexed columns.

LangGraph checkpoints live in the tables PostgresSaver creates; these tables hold
the pipeline's own records.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Iterable, TypeVar

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pydantic import BaseModel

from qap.models import AgenticSpec, GateDecision, PullRequest, SolutionOption, VerifiedBug

M = TypeVar("M", bound=BaseModel)

SCHEMA = """
CREATE TABLE IF NOT EXISTS qap_counters (
    scope TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS qap_runs (
    run_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    config_path TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    payload JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS qap_runs_project ON qap_runs(project);
CREATE TABLE IF NOT EXISTS qap_verified_bugs (
    project TEXT NOT NULL,
    id TEXT NOT NULL,
    status TEXT NOT NULL,
    severity TEXT NOT NULL,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (project, id)
);
CREATE INDEX IF NOT EXISTS qap_bugs_status ON qap_verified_bugs(project, status);
CREATE TABLE IF NOT EXISTS qap_bug_files (
    project TEXT NOT NULL,
    bug_id TEXT NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY (project, bug_id, path)
);
CREATE TABLE IF NOT EXISTS qap_solution_options (
    project TEXT NOT NULL,
    id TEXT NOT NULL,
    bug_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (project, run_id, id)
);
CREATE TABLE IF NOT EXISTS qap_agentic_specs (
    project TEXT NOT NULL,
    run_id TEXT NOT NULL,
    bug_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (project, run_id, bug_id)
);
CREATE TABLE IF NOT EXISTS qap_pull_requests (
    project TEXT NOT NULL,
    run_id TEXT NOT NULL,
    bug_id TEXT NOT NULL,
    url TEXT NOT NULL,
    state TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (project, run_id, bug_id)
);
CREATE TABLE IF NOT EXISTS qap_gate_events (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    action TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS qap_llm_calls (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT,
    stage TEXT,
    prompt_name TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    latency_ms INTEGER,
    ok BOOLEAN NOT NULL,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS qap_llm_calls_run ON qap_llm_calls(run_id);
-- Live progress events (qap/progress.py); the review UI polls them.
CREATE TABLE IF NOT EXISTS qap_events (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS qap_events_run ON qap_events(run_id, id);
-- Per-run working records (features, hypotheses, reports, candidates, test results).
CREATE TABLE IF NOT EXISTS qap_items (
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    status TEXT,
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, kind, id)
);
"""


class Store:
    def __init__(self, database_url: str):
        self.url = database_url
        self.conn = psycopg.connect(database_url, autocommit=True, row_factory=dict_row)

    def close(self) -> None:
        self.conn.close()

    def setup(self) -> None:
        self.conn.execute(SCHEMA)

    # ------------------------------------------------------------------ ids
    def next_seq(self, scope: str) -> int:
        row = self.conn.execute(
            """INSERT INTO qap_counters(scope, value) VALUES (%s, 1)
               ON CONFLICT (scope) DO UPDATE SET value = qap_counters.value + 1
               RETURNING value""",
            (scope,),
        ).fetchone()
        return row["value"]

    def new_run_id(self, project: str, today: date | None = None) -> str:
        today = today or date.today()
        prefix = f"{project}-{today:%Y%m%d}"
        return f"{prefix}-{self.next_seq('run:' + prefix):03d}"

    def new_bug_id(self, project: str) -> str:
        return f"BUG-{self.next_seq('bug:' + project):03d}"

    # ------------------------------------------------------------------ runs
    def create_run(self, run_id: str, project: str, config_path: str, payload: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO qap_runs(run_id, project, config_path, status, payload) VALUES (%s,%s,%s,'running',%s)",
            (run_id, project, config_path, Jsonb(payload or {})),
        )

    def set_run_status(self, run_id: str, status: str, payload_patch: dict | None = None) -> None:
        self.conn.execute(
            """UPDATE qap_runs SET status=%s, updated_at=now(),
               payload = payload || %s WHERE run_id=%s""",
            (status, Jsonb(payload_patch or {}), run_id),
        )

    def get_run(self, run_id: str) -> dict | None:
        return self.conn.execute("SELECT * FROM qap_runs WHERE run_id=%s", (run_id,)).fetchone()

    def list_runs(self, project: str | None = None, limit: int = 50) -> list[dict]:
        if project:
            q = "SELECT * FROM qap_runs WHERE project=%s ORDER BY created_at DESC LIMIT %s"
            return self.conn.execute(q, (project, limit)).fetchall()
        return self.conn.execute("SELECT * FROM qap_runs ORDER BY created_at DESC LIMIT %s", (limit,)).fetchall()

    # ------------------------------------------------------------------ bugs
    def put_bug(self, project: str, bug: VerifiedBug) -> None:
        self.conn.execute(
            """INSERT INTO qap_verified_bugs(project, id, status, severity, payload)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (project, id) DO UPDATE
               SET status=EXCLUDED.status, severity=EXCLUDED.severity,
                   payload=EXCLUDED.payload, updated_at=now()""",
            (project, bug.id, bug.status, bug.severity, Jsonb(bug.model_dump(mode="json"))),
        )

    def get_bug(self, project: str, bug_id: str) -> VerifiedBug | None:
        row = self.conn.execute(
            "SELECT payload FROM qap_verified_bugs WHERE project=%s AND id=%s", (project, bug_id)
        ).fetchone()
        return VerifiedBug.model_validate(row["payload"]) if row else None

    def list_bugs(self, project: str, statuses: Iterable[str] | None = None) -> list[VerifiedBug]:
        if statuses is None:
            rows = self.conn.execute(
                "SELECT payload FROM qap_verified_bugs WHERE project=%s ORDER BY id", (project,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT payload FROM qap_verified_bugs WHERE project=%s AND status = ANY(%s) ORDER BY id",
                (project, list(statuses)),
            ).fetchall()
        return [VerifiedBug.model_validate(r["payload"]) for r in rows]

    def set_bug_status(self, project: str, bug_id: str, status: str) -> VerifiedBug:
        bug = self.get_bug(project, bug_id)
        if bug is None:
            raise KeyError(bug_id)
        bug.status = status  # type: ignore[assignment]
        self.put_bug(project, bug)
        return bug

    def put_bug_file(self, project: str, bug_id: str, path: str, content: str) -> None:
        self.conn.execute(
            """INSERT INTO qap_bug_files(project, bug_id, path, content) VALUES (%s,%s,%s,%s)
               ON CONFLICT (project, bug_id, path) DO UPDATE SET content=EXCLUDED.content""",
            (project, bug_id, path, content),
        )

    def get_bug_files(self, project: str, bug_id: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT path, content FROM qap_bug_files WHERE project=%s AND bug_id=%s", (project, bug_id)
        ).fetchall()
        return {r["path"]: r["content"] for r in rows}

    # ------------------------------------------------------------------ solutions / specs / PRs
    def put_solution(self, project: str, run_id: str, opt: SolutionOption) -> None:
        self.conn.execute(
            """INSERT INTO qap_solution_options(project, id, bug_id, run_id, payload) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (project, run_id, id) DO UPDATE SET payload=EXCLUDED.payload""",
            (project, opt.id, opt.bug_id, run_id, Jsonb(opt.model_dump(mode="json"))),
        )

    def list_solutions(self, project: str, run_id: str, bug_id: str | None = None) -> list[SolutionOption]:
        q = "SELECT payload FROM qap_solution_options WHERE project=%s AND run_id=%s"
        args: list[Any] = [project, run_id]
        if bug_id:
            q += " AND bug_id=%s"
            args.append(bug_id)
        rows = self.conn.execute(q + " ORDER BY id", args).fetchall()
        return [SolutionOption.model_validate(r["payload"]) for r in rows]

    def put_spec(self, project: str, run_id: str, spec: AgenticSpec) -> None:
        self.conn.execute(
            """INSERT INTO qap_agentic_specs(project, run_id, bug_id, payload) VALUES (%s,%s,%s,%s)
               ON CONFLICT (project, run_id, bug_id) DO UPDATE SET payload=EXCLUDED.payload""",
            (project, run_id, spec.bug_id, Jsonb(spec.model_dump(mode="json"))),
        )

    def put_pr(self, project: str, run_id: str, pr: PullRequest) -> None:
        self.conn.execute(
            """INSERT INTO qap_pull_requests(project, run_id, bug_id, url, state, payload)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (project, run_id, bug_id) DO UPDATE
               SET url=EXCLUDED.url, state=EXCLUDED.state, payload=EXCLUDED.payload""",
            (project, run_id, pr.bug_id, pr.url, pr.state, Jsonb(pr.model_dump(mode="json"))),
        )

    def list_prs(self, project: str, run_id: str) -> list[PullRequest]:
        rows = self.conn.execute(
            "SELECT payload FROM qap_pull_requests WHERE project=%s AND run_id=%s ORDER BY bug_id",
            (project, run_id),
        ).fetchall()
        return [PullRequest.model_validate(r["payload"]) for r in rows]

    # ------------------------------------------------------------------ per-run items
    def put_item(self, run_id: str, kind: str, item: BaseModel, id_field: str = "id",
                 status: str | None = None) -> None:
        data = item.model_dump(mode="json")
        v = data[id_field]
        item_id = v["id"] if isinstance(v, dict) else v
        self.conn.execute(
            """INSERT INTO qap_items(run_id, kind, id, status, payload) VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (run_id, kind, id) DO UPDATE
               SET status=EXCLUDED.status, payload=EXCLUDED.payload, updated_at=now()""",
            (run_id, kind, item_id, status or data.get("status"), Jsonb(data)),
        )

    def list_items(self, run_id: str, kind: str, model: type[M]) -> list[M]:
        rows = self.conn.execute(
            "SELECT payload FROM qap_items WHERE run_id=%s AND kind=%s ORDER BY id", (run_id, kind)
        ).fetchall()
        return [model.model_validate(r["payload"]) for r in rows]

    def delete_items(self, run_id: str, kind: str) -> None:
        self.conn.execute("DELETE FROM qap_items WHERE run_id=%s AND kind=%s", (run_id, kind))

    # ------------------------------------------------------------------ audit
    def record_gate_event(self, run_id: str, decision: GateDecision) -> None:
        self.conn.execute(
            "INSERT INTO qap_gate_events(run_id, gate_id, action, payload) VALUES (%s,%s,%s,%s)",
            (run_id, decision.gate_id, decision.action, Jsonb(decision.model_dump(mode="json"))),
        )

    def gate_events(self, run_id: str) -> list[dict]:
        return self.conn.execute(
            "SELECT * FROM qap_gate_events WHERE run_id=%s ORDER BY id", (run_id,)
        ).fetchall()

    def add_event(self, run_id: str, kind: str, message: str) -> None:
        self.conn.execute("INSERT INTO qap_events(run_id, kind, message) VALUES (%s,%s,%s)",
                          (run_id, kind, message[:500]))

    def events(self, run_id: str, limit: int = 200) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, kind, message, created_at FROM qap_events WHERE run_id=%s ORDER BY id DESC LIMIT %s",
            (run_id, limit),
        ).fetchall()
        return list(reversed(rows))

    def log_llm_call(self, **row: Any) -> None:
        cols = ["run_id", "stage", "prompt_name", "prompt_version", "model",
                "prompt_tokens", "completion_tokens", "latency_ms", "ok", "error"]
        self.conn.execute(
            f"INSERT INTO qap_llm_calls({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))})",
            [row.get(c) for c in cols],
        )

    def llm_usage(self, run_id: str) -> dict:
        return self.conn.execute(
            """SELECT count(*) AS calls, coalesce(sum(prompt_tokens),0) AS prompt_tokens,
                      coalesce(sum(completion_tokens),0) AS completion_tokens
               FROM qap_llm_calls WHERE run_id=%s""",
            (run_id,),
        ).fetchone()


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str)
