# Handoff: qa-pipeline (`qap`), as of 2026-12-10 (third session)

**Start a new chat with:**
> Read `docs/HANDOFF.md` in `/Users/rimes/Desktop/Rimes/code qa reviewer` and continue from there.

Then read [USAGE.md](USAGE.md) (how people use it), [ARCHITECTURE.md](ARCHITECTURE.md) (design and code map) and
[DECISIONS.md](DECISIONS.md) (60 numbered decisions; #53–60 are from the third session). The original build spec
(`QA_PIPELINE_HANDOFF.md`) is still **not in the repo**: ask the user for it and save it at the repo root.

## 1. What this is
A self-hosted, human-gated AI QA pipeline for **any** codebase. It takes a target repo and finds bugs in two ways:
- **left lane:** features → bug guesses (hypotheses) → generated tests;
- **right lane:** bug reports → reproduction tests.

It keeps only bugs proven by a test that fails every time (stage 7, which feeds the VLOB, the verified list of bugs). It then proposes fixes, writes a fix spec and has a coding agent open a PR. It pauses at gates G1–G5 for a human.

Stack: Python 3.12, LangGraph + Postgres checkpoints, LiteLLM, Pydantic 2, Typer, FastAPI, Docker sandbox, tree-sitter.

## 2. How the user works (follow these)
- **Keep it universal.** Nothing in `qap` may be specific to metstudio. Project-specific settings go only in the target's `qap.yaml`.
- **Keep it simple.** The user found the CLI too complicated. Give short, copy-paste commands, and don't write long explanations.
- **The LLM is the user's own Qwen**, not Claude: `LLM_MODEL=openai/qwen4-35b-a3b`, `LLM_BASE_URL=https://qwen.tanveer-munim.site/v1`, OpenAI-compatible, behind Cloudflare. Never assume a model name.
- **Don't run tests.** The user runs them; hand over the commands instead.
- **Don't open the UI in Chrome via MCP.** Give the URL; the user looks themselves.
- Don't create GitHub PRs or repos, or touch hosted services, without the user's OK. Secrets come only from `.env`. Never push to the base branch, never force-push, never merge.
- Record design choices in `docs/DECISIONS.md`.

## 3. What was done this session
| Area | Change | Where |
|---|---|---|
| LLM | No temperature sent by default (`LLM_TEMPERATURE` optional), `drop_params`, **streaming** (fixes Cloudflare 524 after ~100 s) | `qap/llm.py` |
| Progress | Live progress in the terminal (spinner, each stage, each LLM call with time and tokens, Docker steps) and in the UI (activity panel); stored in `qap_events` | `qap/progress.py` |
| Stage 1 | Runs one module at a time (≤80 entry points per call); every page/route is an entry point; **no feature limit by default** | `qap/plugins/base.py` |
| Modules | **App modules = top-level routes**, named from the app's own navigation code; shared code goes to the module that uses it, or "Shared code" | `qap/modules.py` |
| Stage 3 | **No limit on bug guesses by default** | `qap/graph/nodes/left.py`, `qap/prompts/hypotheses.md` |
| UI | Run page tabs: Overview / **Feature tree** (Graph = SVG node diagram, or List) / **Simulation & reproduction** | `qap/api/static/index.html`, `qap/tree.py`, `GET /api/runs/{id}/tree` |
| Bug source `crawl` | Playwright in `qap-sandbox-web` opens every page of a running app (optional login) and turns console errors, exceptions, failed requests, 5xx and 4xx into reports | `qap/crawl.py` |
| Bug source `lint` | Runs the target's **own** linter (ESLint / ruff / flake8 / any `command:`) in Docker; errors become reports | `qap/lint.py` |
| Serena (optional) | MCP language-server lookups add "used by" links for stage 1; read-only tools only; runs on a temporary copy of the repo | `qap/serena.py` |
| Docs | Onboarding / usage guide | `docs/USAGE.md` |

Tests added: `tests/test_crawl_lint.py`, `tests/test_modules.py`, plus tree checks in `test_phase3_left_lane.py` and
`test_phase2_right_lane.py`. Results:
- the last **full** run (`QAP_E2E=1`) passed with 107 tests, before the module and limit changes;
- after the module and limit changes, the fast suite passed with 96 passed and 13 skipped;
- after the final docs edit, **nothing was re-run**; the user runs the tests.

Semgrep was discussed but **not installed** (the user didn't approve it).

## 3b. Third session (2026-12-10)
| Area | Change | Where |
|---|---|---|
| Crawler checks | One browser pass per page now also checks **layout** (desktop + mobile: overflow, overlap, broken images, cut-off text), **a11y** (axe-core, serious/critical), **perf** (Performance API + Lighthouse on 5 pages, logged in), **browser security** (secrets/admin JWTs in shipped JS, pages open without login, mixed content; headers/cookies only off-localhost) | `qap/crawl.py` |
| Security source | `type: security`: gitleaks on git history (`--redact`) + Semgrep with rules baked into the image (offline) | `qap/security.py`, `docker/sandbox.Dockerfile` |
| Routing | `BugReport.plugin`: crawler reports are reproduced with `web` (Playwright) when enabled | `qap/models.py`, `qap/graph/nodes/right.py` |
| localhost | Chromium `--host-resolver-rules=MAP localhost <docker host>` instead of URL rewrite (tested on this Mac) | `qap/crawl.py`, `qap/plugins/web.py` |
| web plugin | Tests an app the user runs; `web.login` (globalSetup + storageState); `test_data_prefix` (`qap-test-`); journey guidance for stage 3 | `qap/plugins/web.py`, `qap/prompts/hypotheses.md` |
| Prompt bug | The system part of prompts was sent unrendered (raw `{% if %}`); now rendered | `qap/llm.py` |
| Routes | React/Vue Router routes from code, pointing at screen files; fake Next routes dropped in Vite apps | `qap/codegraph/__init__.py` |
| Onboarding | `qap init <repo>` detects everything and writes a working `qap.yaml` + a checklist | `qap/onboard.py`, `qap/cli.py` |

Images were **rebuilt** (gitleaks 8.21.2, Semgrep 1.189 + rules, axe-core 4.14, Lighthouse 13.8).
New tests: `tests/test_checks.py`, `tests/test_onboard.py`, one more in `tests/test_modules.py`. **None run yet**: the user runs them.
User decisions: click-through tests on Rimes-quiz use the **live Supabase** (data named `qap-test-…`); no LLM vision; no dependency audit.
Rimes-quiz (`/Users/rimes/Desktop/Rimes-quiz`, React 19 + Vite, port 3000, Supabase) has `qap.yaml` with `[node, web]`, crawl + security; it needs `RIMES_QUIZ_TEST_USER` / `RIMES_QUIZ_TEST_PASSWORD` in `.env`.
Not built: visual screenshot comparison against a baseline; `qap stop`.

## 4. Environment (this Mac)
- Repo: `/Users/rimes/Desktop/Rimes/code qa reviewer`. The path has spaces, so quote it. `git init` is done, but there are **no commits**.
- `uv sync`; the CLI is `uv run qap ...`. Postgres 17 runs locally, with databases `qap` (real use) and `qap_test` (tests).
- Docker data lives on an external drive. If the daemon is down: `hdiutil attach /Volumes/CORSAIR/DockerData.sparsebundle && open -a Docker`. The user's Dify containers start with Docker; leave them alone.
- Images: `qap-sandbox:latest` (Python + Node + Claude Code CLI), `qap-sandbox-web:latest` (Playwright 1.65.2). Prepared dependency images are named `qap-prep-<project>-<plugin>:<hash>`.
- `.env` status:
  - **set:** `LLM_MODEL`, `LLM_BASE_URL`, `LLM_API_KEY`, `QAP_NPM_TOKEN` (verified: it reads `@metstudio/charts` and `@metstudio/layers`), `QAP_CRAWL_USER`, `QAP_CRAWL_PASSWORD`;
  - **empty:** `QAP_EXECUTOR_ANTHROPIC_API_KEY` (needed for stage 11), `GITHUB_TOKEN` (needed for the GitHub issues source and for PRs at G5).
- Serena starts with `uvx --from git+https://github.com/oraios/serena serena` (already downloaded once). Override it with `QAP_SERENA_CMD`.

## 5. Target being tested: metstudio-webclient
`/Users/rimes/Desktop/Rimes/metstudio-webclient` is a Next.js 14.2 app (JS, `@/` alias, ESLint 8 with its own config). Its home screen has 13 modules. Module detection (no LLM) finds 24 modules, including all 13 with their home-screen names.

Its `qap.yaml` (untracked, written by us) has:
- `plugins: [node]`;
- bug sources `crawl` (`base_url: http://localhost:3000`, `login: {path: /login}`) and `lint`, with `github_issues` commented out;
- `serena: {enabled: true}`;
- the `github` forge `metstudio/metstudio-webclient`;
- `max_items: {reports: 10}` only.

**Blocker:** `@metstudio/charts@2.0.4`, as published, lists itself as a dependency through `file:.yalc/@metstudio/charts`, so a clean `npm ci` fails in Docker. That blocks stage 4 (generated tests), stage 5 reproduction and the lint source for metstudio. The crawler isn't affected: it uses the app the user runs with `npm run dev`. Options:
- **Preferred:** the user fixes the charts package and publishes 2.0.5.
- **Workaround:** add a generic `node.install:` override to `qap/plugins/node.py`. This hasn't been built yet.

## 6. Runs in the `qap` database
- `-001` and `-004` are paused at G1 with 0 features (old temperature and 524 errors).
- `-002`, `-003` and `-005` are `stopped`. `-005` has 20 features from the old grouping by folder.
- `-006` is done, with 0 features (probably a right-lane run).
- `-007` and `-008` were `running` when this was written. The user started `-008` (`--lane left`) after the module fix, and `qap serve` was running too. Check `uv run qap status` before assuming anything.

## 7. Open items / next steps
1. Resolve the metstudio `npm ci` blocker (see §5).
2. Look at `-008`'s Feature tree → Graph in the UI. The user wants a node graph, and modules matching their 13 home-screen modules.
3. **Possible bug:** in a demo with both lanes on the sample Python project, the left and right lanes found the same 3 bugs, but G4 listed 6. Cross-lane duplicates may not be merged in stage 7. This could also be a side effect of combining two sets of recorded replies. Check it.
4. **Security:** `.env.example` still contains what looks like a real `LLM_API_KEY` and the private `LLM_BASE_URL`. Clear both (ask the user first), and suggest rotating the key.
5. The simpler commands the user asked for earlier (`qap setup`, `qap check <repo>`, `qap continue`, terminal prompts at each gate) are proposed but **not built**.
6. Smaller items: the crawler's reports for runtime errors get reproduced with the primary plugin (Vitest for node), which may not suit browser-only errors, so consider routing them to the `web` plugin. `FORCE_COLOR=0` in the web profile. Full-graph e2e tests for the `web`, `api` and `job` plugins. The `openhands` executor and Test Agents path are untested.

## 8. Quick reference
```bash
cd "/Users/rimes/Desktop/Rimes/code qa reviewer"
uv run qap serve                                                  # UI: http://127.0.0.1:8000
uv run qap run -c ../metstudio-webclient/qap.yaml --lane left     # find bugs (features → tests)
uv run qap run -c ../metstudio-webclient/qap.yaml --lane right    # crawl + lint reports → reproduction
uv run qap status [<run_id>]
uv run qap review <run_id> G1..G5 --approve | --edit | --reject [--reason "..."]
uv run pytest -q ; QAP_E2E=1 uv run pytest -q                     # tests (the user runs these)
```
