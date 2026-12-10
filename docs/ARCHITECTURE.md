# Architecture

A self-hosted, human-gated AI QA pipeline. It takes a software project, finds
bugs, proves each one with a failing test, proposes fixes, and turns each
approved fix into an Agentic MD spec that a coding agent carries out as a PR.
The full build spec is `QA_PIPELINE_HANDOFF.md` (the handoff document; keep a copy at the repo root). This page summarises it and
records what is built.

## Principles
1. **Evidence over opinion.** A bug enters the VLOB only with an executable test that fails deterministically on the current code (`qap/validation/failure.py`).
2. **Human gates** G1–G5 pause the LangGraph run (`interrupt()`); state is checkpointed in Postgres, so a paused run survives restarts.
3. **Markdown artifacts.** Every stage writes `runs/<run_id>/NN_stage.md` + `.json`. Humans edit the `.md`; the pipeline re-parses it.
4. **Model-agnostic.** All LLM calls go through LiteLLM (`qap/llm.py`), configured by `LLM_*` env.
5. **Read-only by default.** Only stage 11 writes (a `qap/` branch + PR), after G4 approval.

## Flow

```
LEFT LANE (proactive)                    RIGHT LANE (reactive)
[1] Feature Extraction                   [5] Simulation & Reproduction
[2] Feature List ── G1 ─────────────────►[6] Info (repro evidence) ── G3
[3] Possible Bugs ── G2                          │
[4] Testing ───────────────────────────►[7] Validation & Triage (dedupe, flaky check, severity)
                                         [8] VLOB
                                         [9] Possible Solutions ── G4
                                         [10] Agentic MD (one per fix)
                                         [11] Execution → branch + PR ── G5
```

## Status by phase

| Phase | Scope | Status |
|---|---|---|
| 1 | Core + stages 8→11, G4, G5, `import-bug` | Built; acceptance passes offline (recorded LLM, scripted executor, local forge) |
| 2 | Right lane: bug sources, stage 5 reproduction, 6 info, G3, stage 7 validation | Built; acceptance passes (5 reports → 3 VLOB, 1 merged, 1 rejected) in-process and via CLI + Docker |
| 3 | Left lane: code graph, stages 1–4, G1/G2, `web` plugin | Built; python left lane passes; web plugin: see test_plugin_web.py |
| 4 | `api`, `job` plugins | Built; each fixture's seeded bugs are caught in the Docker sandbox |
| 5 | FastAPI + review UI, batched notifications with UI links | Built; whole flow runs over HTTP (tests/test_api.py) |
| + | `node` plugin (Vitest), for JS/Next.js targets | Built; Docker test with JSX-in-.js, `@/` alias, private registries |

Nothing has been run against a real LLM, the Claude Code executor or a hosted forge yet:
set `LLM_*`, `QAP_EXECUTOR_*`, `GITHUB_TOKEN` (and `QAP_NPM_TOKEN` for private npm packages).

## Code map

| Path | Role |
|---|---|
| `qap/cli.py` | Typer CLI: `init`, `import-bug`, `run --lane left/right/fix`, `review`, `status`, `execute`, `serve` |
| `qap/service.py` | Shared by CLI and API: sessions, start run, parse edits for every gate, resume |
| `qap/api/` | FastAPI backend + single-file review UI (`qap serve`) |
| `qap/codegraph/` | Tree-sitter indexer: symbols, routes (Next.js, FastAPI/Flask, Express), mentions |
| `qap/sources.py` | Right-lane inputs: markdown files, GitHub issues, and the sandboxed sources below |
| `qap/crawl.py` | Page crawler (Playwright in `qap-sandbox-web`): errors, layout, accessibility (axe-core), speed (+ Lighthouse), browser-side security |
| `qap/lint.py` | The target's own linter as a bug source |
| `qap/security.py` | gitleaks (git history) + Semgrep (offline rules baked into `qap-sandbox`) as a bug source |
| `qap/mdformat.py` | One editable `## [x] ID: title` markdown format for G1/G2/G3 artifacts |
| `qap/graph/nodes/left.py` | Stages 1–4 (features, hypotheses, testing) |
| `qap/graph/nodes/right.py` | Stages 5–6 (reproduction, info) + G3 effects |
| `qap/graph/nodes/validate.py` | Stage 7: flaky check, signature + LLM dedupe, triage/severity |
| `qap/config.py` | `Settings` (env) and `ProjectConfig` (target's `qap.yaml`) |
| `qap/models.py` | Pydantic models from spec §5, plus supporting ones (GateDecision, PullRequest, …) |
| `qap/llm.py` | LiteLLM wrapper: versioned prompt, JSON-schema output, validate, retry ≤3, log every attempt |
| `qap/prompts/*.md` | One prompt per stage, with `version:` front matter |
| `qap/store/db.py` | Postgres tables (JSONB payload + indexed columns) and repos |
| `qap/graph/pipeline.py` | `StateGraph` assembly, PostgresSaver, start/resume helpers |
| `qap/graph/gates.py` | G1–G5 interrupt nodes (batched per stage; partial decisions; auto-approve policy) |
| `qap/graph/nodes/` | Stage nodes: `vlob` (8), `solutions` (9), `spec` (10), `execute` (11), `finalize` |
| `qap/sandbox.py` | Docker runner: only the workspace mounted, allow-listed env, no network for tests |
| `qap/workspace.py` | Clone, branch, commit, guarded push, assertion-change detector |
| `qap/executors/` | `claude_code` (default), `openhands` (untested), `scripted` (tests/replays) |
| `qap/forge/` | `github` (REST, scoped token) and `local` (bare repo + PR JSON records) |
| `qap/plugins/` | `TargetPlugin` protocol, `BasePlugin` (shared LLM test generation/repair/reproduction), plugins `python`, `node`, `web`, `api` (+ `fuzz.py`), `job` |
| `qap/notify/` | Batched gate notifications: Slack webhook, SMTP |
| `templates/*.j2` | Markdown artifact templates, including the Agentic MD spec (§8) |
| `fixtures/buggy-sample-*` | Fixtures with seeded bugs: `python` (3 bugs, 5 reports), `node`, `web`, `api`, `job` |
| `fixtures/seeds/` | Ground truth, reproduction test and known-good patch, never shown to the pipeline |

## Phase 1 run, step by step

1. `qap import-bug` copies the repo's committed tree to a temp dir, adds the test, and runs it in the sandbox `validation.flaky_runs` times (default 3). It must *fail* every time with pytest exit 1. A pass or a collection error is refused. The bug and its test file go to Postgres.
2. `qap run` → **stage 8** selects `verified` bugs and writes `08_vlob.md`. → **stage 9** asks the LLM for 1–3 `SolutionOption`s per bug and writes `09_solutions.md` with the first option ticked. It sends one notification and interrupts at **G4**. The process exits.
3. `qap review <run> G4 --approve | --edit | --reject` (any later process). The CLI parses the decision (and for `--edit`, the edited markdown) *before* resuming, so the checkpoint stores the decision itself. → **stage 10** renders `specs/BUG-xxx.md`.
4. **Stage 11**, per bug:
   - Clone the base branch privately under `runs/<run>/work/`, create branch `qap/BUG-xxx`, and commit the reproduction test. Confirm it still fails.
   - Run the executor in the sandbox. Check that the reproduction passes and the full suite passes (up to `budgets.execute.max_attempts`, with feedback between attempts).
   - Flag any edits to the reproduction test or removed assertions in existing tests.
   - Commit, push (no force, `qap/*` only), and open the PR.
   - Any failure parks the bug as `needs-human`, with the reason in `11_execution.md`.
5. **G5**: `--approve` records acceptance and sets the bug to `fixed` (merging stays a human action on the forge). `--reject --reason` closes the PR with the reason and sets the bug to `needs-human`.

## Running it

```bash
cp .env.example .env            # set DATABASE_URL, LLM_*, QAP_EXECUTOR_*, GITHUB_TOKEN
docker compose up -d postgres   # or point DATABASE_URL at an existing Postgres
docker compose build sandbox    # builds qap-sandbox:latest
uv sync && uv run qap init path/to/target   # schema + starter qap.yaml
uv run qap import-bug -c path/to/target/qap.yaml --title "..." --test-file repro_test.py
uv run qap run -c path/to/target/qap.yaml            # both lanes; or --lane left / right / fix
uv run qap review <run_id> G1 --approve               # … G2, G3, G4, G5 as the run reaches them
uv run qap serve                                      # review UI on http://127.0.0.1:8000
```

Tests: `uv run pytest` (unit + graph tests; need Postgres at `QAP_TEST_DATABASE_URL`, default
`postgresql://localhost/qap_test`). Add `QAP_E2E=1` for the Phase 1 acceptance test (Docker).
Add `QAP_E2E_REAL_LLM=1` to use the real LLM and the claude_code executor.
