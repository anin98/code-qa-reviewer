"""`qap` command line: init, import-bug, run, review, status, execute."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

import typer

from qap.config import ProjectConfig, Settings
from qap.models import GateDecision, VerifiedBug

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Human-gated AI QA pipeline.")


@contextmanager
def _session(config_path: Path | None = None, run_id: str | None = None) -> Iterator[tuple]:
    from qap.graph.deps import build_deps
    from qap.graph.pipeline import build_graph, postgres_checkpointer
    from qap.store import Store

    settings = Settings.from_env()
    store = Store(settings.database_url)
    store.setup()
    try:
        if config_path is None:
            run = store.get_run(run_id) if run_id else None
            if not run:
                raise typer.BadParameter(f"unknown run {run_id!r}")
            config_path = Path(run["config_path"])
        project = ProjectConfig.load(config_path)
        deps = build_deps(settings, project, store)
        with postgres_checkpointer(settings.database_url) as saver:
            graph = build_graph().compile(checkpointer=saver)
            yield settings, store, project, deps, graph
    finally:
        store.close()


def _report(store, run_id: str, pending: dict | None) -> None:
    if pending:
        typer.echo(f"\n⏸  Run {run_id} is waiting at gate {pending['gate_id']}")
        typer.echo(f"   {pending['summary']}")
        typer.echo(f"   Artifact: {pending['artifact_path']}")
        typer.echo(f"   Pending: {', '.join(pending['pending'])}")
        acts = "--approve | --edit | --reject" if pending["gate_id"] != "G5" else "--approve | --reject --reason ..."
        typer.echo(f"   Next: qap review {run_id} {pending['gate_id']} {acts}")
    else:
        run = store.get_run(run_id)
        typer.echo(f"\n✔ Run {run_id} finished ({run['status']}).")
        _print_funnel((run["payload"] or {}).get("funnel", {}))


def _print_funnel(funnel: dict) -> None:
    from qap.graph.nodes.finalize import FUNNEL_ORDER

    if funnel:
        typer.echo("   Funnel: " + " → ".join(f"{k}={funnel[k]}" for k in FUNNEL_ORDER if k in funnel))


# ------------------------------------------------------------------------- init


@app.command()
def init(target: Path = typer.Argument(None, help="Repo to set up: writes a ready-to-run qap.yaml into it"),
         force: bool = typer.Option(False, "--force", help="Overwrite an existing qap.yaml")) -> None:
    """Set up qap: database tables, and (with a repo path) a qap.yaml detected from the repo."""
    from qap.graph.pipeline import postgres_checkpointer
    from qap.store import Store

    settings = Settings.from_env()
    store = Store(settings.database_url)
    store.setup()
    store.close()
    with postgres_checkpointer(settings.database_url):
        pass
    typer.echo("✔ Database ready.")
    if not target:
        return
    from qap.onboard import checklist, detect, render_yaml

    target = target.resolve()
    if not (target / ".git").exists():
        raise typer.BadParameter(f"{target} is not a git repo (qap tests the committed code)")
    d = detect(target)
    cfg = target / "qap.yaml"
    if cfg.exists() and not force:
        typer.echo(f"• {cfg} already exists; left unchanged (use --force to rewrite it).")
    else:
        cfg.write_text(render_yaml(d))
        typer.echo(f"✔ Wrote {cfg}")
    typer.echo(f"  {d.framework or ', '.join(d.plugins)} · branch {d.base_branch} · "
               + (f"app at {d.base_url}" if d.web_app else "no web UI")
               + (f" · login {d.login_path}" if d.login_path else "") + (f" · linter {d.linter}" if d.linter else ""))
    for n in d.notes:
        typer.echo(f"  ! {n}")
    todo = [line for ok, line in checklist(d) if not ok]
    if todo:
        typer.echo("\nStill needed:")
        for line in todo:
            typer.echo(f"  ✗ {line}")
    typer.echo("\nThen:")
    if d.web_app:
        typer.echo(f"  1. start the app so it answers at {d.base_url}")
    typer.echo(f'  {"2" if d.web_app else "1"}. uv run qap run -c "{cfg}"')


# ------------------------------------------------------------------------- import-bug


@app.command("import-bug")
def import_bug(
    config: Path = typer.Option(Path("qap.yaml"), "--config", "-c", help="Target's qap.yaml"),
    title: str = typer.Option(..., help="One-line bug title"),
    test_file: Path = typer.Option(..., "--test-file", exists=True, dir_okay=False,
                                   help="Reproduction test (must fail on current code)"),
    dest: Optional[str] = typer.Option(None, help="Repo-relative path for the test (default tests/qap/<name>)"),
    test_command: Optional[str] = typer.Option(None, help="Command that runs just this test"),
    severity: str = typer.Option("medium", help="critical|high|medium|low"),
    root_cause: str = typer.Option("unknown", help="Best guess at the root cause"),
    description: str = typer.Option("", help="Wrong vs expected behaviour"),
    origin: list[str] = typer.Option(["manual"], help="Origin ids (issue numbers, report ids)"),
) -> None:
    """Add a bug to the VLOB manually. The test is run in the sandbox first and must fail deterministically."""
    from qap.graph.deps import build_deps
    from qap.store import Store
    from qap.validation.failure import NotReproduced, verify_failure

    settings = Settings.from_env()
    project = ProjectConfig.load(config)
    store = Store(settings.database_url)
    store.setup()
    try:
        deps = build_deps(settings, project, store)
        rel = dest or f"tests/qap/{test_file.name}"
        command = test_command or deps.plugin.test_command(project, rel)
        files = {**deps.plugin.support_files(project), rel: test_file.read_text()}
        sb = project.sandbox
        typer.echo(f"Verifying in sandbox ({project.validation.flaky_runs} runs): {command}")
        try:
            evidence = verify_failure(
                sandbox=deps.sandbox, plugin=deps.plugin, repo_path=project.repo_path,
                files=files, test_path=rel, test_command=command,
                runs=project.validation.flaky_runs, setup=None, network=sb.network, timeout_s=sb.timeout_s)
        except NotReproduced as e:
            typer.echo(f"✘ Not added to VLOB: {e}", err=True)
            raise typer.Exit(1)
        bug = VerifiedBug(id=store.new_bug_id(project.project), source="right_lane", origin_ids=origin,
                          title=title, severity=severity, root_cause_guess=root_cause, evidence=evidence,
                          description=description)
        store.put_bug(project.project, bug)
        for path, content in files.items():
            store.put_bug_file(project.project, bug.id, path, content)
        typer.echo(f"✔ {bug.id} added to VLOB ({severity}): {title}")
    finally:
        store.close()


# ------------------------------------------------------------------------- run


@app.command()
def run(
    config: Path = typer.Option(Path("qap.yaml"), "--config", "-c"),
    lane: list[str] = typer.Option(["left", "right"], "--lane",
                                   help="left (find bugs), right (reproduce reports), fix (VLOB → PR only)"),
    bug: list[str] = typer.Option([], "--bug", help="fix lane: limit to these VLOB ids (default: all 'verified')"),
) -> None:
    """Start a run. Default: both lanes → validation → VLOB → solutions → G4 → spec → execute → G5."""
    from qap.service import DecisionError, open_session, start_run

    from qap import progress

    progress.console_on()
    try:
        with open_session(config_path=config) as s:
            run_id, pending = start_run(s, lane, bug)
            progress.console_off()
            _report(s.store, run_id, pending)
    except DecisionError as e:
        typer.echo(f"✘ {e}", err=True)
        raise typer.Exit(1)


# ------------------------------------------------------------------------- review


@app.command()
def review(
    run_id: str = typer.Argument(...),
    gate_id: str = typer.Argument(..., help="G1 … G5"),
    approve: bool = typer.Option(False, "--approve"),
    reject: bool = typer.Option(False, "--reject"),
    edit: bool = typer.Option(False, "--edit", help="re-read the human-edited artifact (G1–G4)"),
    bug: list[str] = typer.Option([], "--bug", help="Apply the decision to these items only"),
    choice: list[str] = typer.Option([], "--choice", help="G4 approve: BUG-001=BUG-001-S2"),
    reason: str = typer.Option("", "--reason", help="G1 reject: notes for re-extraction; G3 reject: notes for "
                                                    "re-reproduction; G4/G5: why"),
    out_of_scope: str = typer.Option("", "--out-of-scope", help="G4: text for the spec's 'Out of scope'"),
    reviewer: str = typer.Option("cli", "--reviewer"),
) -> None:
    """Resume a run paused at a gate."""
    from qap.service import DecisionError, decide, open_session

    if sum([approve, reject, edit]) != 1:
        raise typer.BadParameter("pass exactly one of --approve, --reject, --edit")
    action = "approve" if approve else "reject" if reject else "edit"
    choices = {k.strip(): v.strip() for k, _, v in (c.partition("=") for c in choice)}
    from qap import progress

    progress.console_on()
    try:
        with open_session(run_id=run_id) as s:
            nxt = decide(s, run_id, gate_id, action, bug_ids=bug or None, choices=choices, reason=reason,
                         out_of_scope=out_of_scope, reviewer=reviewer)
            progress.console_off()
            _report(s.store, run_id, nxt)
    except DecisionError as e:
        typer.echo(f"✘ {e}", err=True)
        raise typer.Exit(1)


# ------------------------------------------------------------------------- status


@app.command()
def status(run_id: Optional[str] = typer.Argument(None), project: Optional[str] = typer.Option(None)) -> None:
    """List runs, or show one run's gate, bugs and funnel."""
    from qap.store import Store

    settings = Settings.from_env()
    store = Store(settings.database_url)
    store.setup()
    try:
        if not run_id:
            for r in store.list_runs(project):
                typer.echo(f"{r['run_id']:40} {r['status']:14} {r['updated_at']:%Y-%m-%d %H:%M}")
            return
        r = store.get_run(run_id)
        if not r:
            raise typer.BadParameter(f"unknown run {run_id}")
        typer.echo(f"Run {run_id}: {r['status']}  (project {r['project']})")
        _print_funnel((r["payload"] or {}).get("funnel", {}))
        for pr in store.list_prs(r["project"], run_id):
            typer.echo(f"   PR {pr.bug_id}: {pr.url} [{pr.state}]" + (" ⚠ flagged" if pr.flagged else ""))
        for e in store.gate_events(run_id):
            typer.echo(f"   {e['created_at']:%H:%M} {e['gate_id']} {e['action']} by {e['payload'].get('reviewer')}")
        usage = store.llm_usage(run_id)
        typer.echo(f"   LLM: {usage['calls']} call(s), {usage['prompt_tokens']}+{usage['completion_tokens']} tokens")
        typer.echo("   VLOB:")
        for b in store.list_bugs(r["project"]):
            typer.echo(f"     {b.id} [{b.status}] {b.severity}: {b.title}")
    finally:
        store.close()


# ------------------------------------------------------------------------- execute


@app.command()
def execute(
    spec: Path = typer.Argument(..., exists=True, help="An Agentic MD spec (e.g. a hand-edited one)"),
    bug: str = typer.Option(..., "--bug"),
    config: Path = typer.Option(Path("qap.yaml"), "--config", "-c"),
) -> None:
    """Run stage 11 on one spec outside a gated run, e.g. to retry a needs-human bug.
    Its PR still goes through normal code review on the forge."""
    from qap.graph.nodes.execute import execute_one

    with _session(config_path=config) as (settings, store, project, deps, graph):
        b = store.get_bug(project.project, bug)
        if not b:
            raise typer.BadParameter(f"unknown bug {bug}")
        run_id = store.new_run_id(project.project)
        store.create_run(run_id, project.project, str(project.config_path), {"kind": "execute-only"})
        out = execute_one(deps, run_id, b, str(spec.resolve()))
        store.set_bug_status(project.project, bug, out.status)
        if out.pr:
            store.put_pr(project.project, run_id, out.pr)
        store.set_run_status(run_id, "done", {"outcome": out.model_dump(mode="json")})
        typer.echo(json.dumps(out.model_dump(mode="json"), indent=2))


# ------------------------------------------------------------------------- serve


@app.command()
def serve(host: str = typer.Option("127.0.0.1"), port: int = typer.Option(8000)) -> None:
    """Run the review UI + HTTP API (phase 5)."""
    import uvicorn
    from dotenv import load_dotenv

    from qap.api.app import create_app

    load_dotenv(override=False)
    uvicorn.run(create_app(), host=host, port=port)


if __name__ == "__main__":
    app()
