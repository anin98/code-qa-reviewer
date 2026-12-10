# Using `qap` on your own codebase

This guide is for anyone who wants to point qa-pipeline (`qap`) at a repository and get
proven bugs and fix PRs out of it. You don't need to know how `qap` is built. For that, see
[ARCHITECTURE.md](ARCHITECTURE.md).

## 1. What you get

`qap` reads your repo and finds bugs in two ways:

- **Left lane (find new bugs):** it lists your app's features, guesses where bugs might be,
  writes tests for those guesses and runs them.
- **Right lane (confirm reported bugs):** it takes bug reports (GitHub issues, markdown
  files, its own page crawler, your linter, security scanners) and writes a test that
  reproduces each one.

A bug is kept only if a test **fails on your current code, every time** (it runs the test
several times to rule out flakiness). Kept bugs go to a list called the **VLOB** (validated
list of bugs). For each one, `qap` proposes fixes. Once you pick a fix, a coding agent
(Claude Code) writes it in a Docker sandbox and opens a pull request.

Nothing moves forward without you. The run **stops at five review gates** and waits:

| Gate | You review | File in `runs/<run_id>/` |
|---|---|---|
| G1 | The feature list the LLM extracted | `01_features.md` |
| G2 | The bug guesses (hypotheses) to test | `03_hypotheses.md` |
| G3 | Reproductions of reported bugs | `06_repro.md` |
| G4 | Proposed fixes; pick one per bug | `09_solutions.md` |
| G5 | The pull request the agent opened | `11_execution.md` + the PR |

`qap` never merges anything, never pushes to your base branch and never force-pushes.
All generated tests and the coding agent run inside Docker, never directly on your machine.

## 2. What kind of repos it supports

Pick one or more **plugins** in your config. The first one listed is the main one.

| Plugin | Use it for | It runs | You must provide |
|---|---|---|---|
| `python` | Python libraries and backends | pytest | optionally `python.install` (e.g. `pip install -e .[test]`) |
| `node` | JS/TS code (React, Next.js, Node) | Vitest | nothing for public packages; `node.registries` + a token for private ones |
| `web` | A UI in the browser | Playwright | `web.base_url` and usually `web.start_command` |
| `api` | An HTTP API | pytest + httpx | `api.base_url`, `api.start_command`, optionally `api.openapi` |
| `job` | Cron jobs, Airflow DAGs, scripts | pytest | found automatically, or listed in `job.jobs` |

Working examples of each are in [`fixtures/`](../fixtures): look at the `qap.yaml` in
`buggy-sample-python`, `-node`, `-web`, `-api` and `-job`.

`web` and `api` test a **running** app. Only ever point them at a local or staging
instance, **never production**.

## 3. One-time setup (per machine)

You need: macOS or Linux, Docker, [uv](https://docs.astral.sh/uv/), Postgres, git.

```bash
cd "/path/to/code qa reviewer"
uv sync                                   # Python dependencies
cp .env.example .env                      # then fill it in (section 4)

# Postgres: either use your own, or start the bundled one (port 5433)
docker compose up -d postgres

# Sandbox images (one-time, a few minutes)
docker build -t qap-sandbox:latest -f docker/sandbox.Dockerfile docker
docker build -t qap-sandbox-web:latest -f docker/web.Dockerfile docker   # only if you use the web plugin (~4 GB)

uv run qap init                            # creates the database tables
uv run qap --help                          # check the CLI works
```

## 4. Keys and tokens (`.env`)

All secrets live in `.env` in the `qap` folder, never in the target repo. Only fill in what
you need:

| Variable | Needed for | When you can skip it |
|---|---|---|
| `DATABASE_URL` | always | never |
| `LLM_MODEL`, `LLM_API_KEY` (+ `LLM_BASE_URL` for a proxy) | every LLM stage | never. For an OpenAI-compatible server: `LLM_MODEL=openai/<model>` (e.g. `openai/qwen4-35b-a3b`) and `LLM_BASE_URL` ending in `/v1` |
| `QAP_EXECUTOR_ANTHROPIC_API_KEY` | the coding agent that writes the fix (after G4) | if you stop at G4 and fix bugs yourself |
| `GITHUB_TOKEN` | reading GitHub issues as bug reports, and opening PRs | if you use `forge: type: local` and file-based bug reports |
| `QAP_NPM_TOKEN` (or any name set in `node.token_env`) | installing private npm packages | if all your npm packages are public |
| `QAP_SLACK_WEBHOOK`, `SMTP_*` | notifications when a run reaches a gate | optional |

**GitHub token scopes:** use a fine-grained token limited to the one target repo, with
*Issues: read*, *Contents: read & write* and *Pull requests: read & write*.
**npm token for GitHub Packages:** must be a *classic* token with only `read:packages`; if
the org uses SSO, authorise it for the org.

## 5. Onboard a new codebase

### Step 1: let `qap init` write the config

```bash
uv run qap init "/path/to/your-repo"
```

It looks at the repo and writes `/path/to/your-repo/qap.yaml`, ready to run. It detects:

- the language and plugins (Node, Python, plus `web` for a browser app);
- the dev server URL, the login page, your linter and any private npm scopes;
- the base branch and the GitHub repo.

It then lists what's still missing on this machine, such as a test-account login in `.env`.
It never overwrites an existing `qap.yaml` unless you add `--force`.

You normally don't need to edit anything. If you want to, this is what a config looks like:

```yaml
project: your-repo                # a short name; used in branch names and the database
repo_path: .                      # the folder this file sits in
base_branch: main                 # PRs target this branch

plugins: [python]                 # or [node], [python, api], [node, web] ...

python:
  install: pip install -e .[test] # how to install your deps (runs once, then cached)

# Right lane: where bug reports come from (optional; remove the block to skip)
bug_sources:
  - type: file                    # markdown files, one bug per file: `# Title` line, then the details
    path: qa-reports/*.md
  # - type: github_issues         # needs GITHUB_TOKEN
  #   labels: [bug]
  #   limit: 20

# Where fix branches and PRs go
forge:
  type: local                     # safe for a first try: pushes to a local bare repo
  remote: ../qap-remotes/your-repo.git
  # type: github                  # real PRs; needs GITHUB_TOKEN
  # repo: your-org/your-repo

executor: claude_code             # the agent that writes fixes

sandbox:
  network: false                  # generated tests run offline
  timeout_s: 900

# Keep the first run small and cheap; raise later
max_items:                      # no limits by default; set numbers only to keep a run small
  # features: 40
  # hypotheses: 60
  # hypotheses_per_feature: 5
  reports: 10
```

For a local forge, create the bare repo once:
`git clone --bare /path/to/your-repo ../qap-remotes/your-repo.git`.

Extra settings by plugin:

```yaml
# node, with private packages
node:
  registries: {"@your-scope": https://npm.pkg.github.com/}
  token_env: QAP_NPM_TOKEN

# web: qap starts the app inside the sandbox, waits for ready_path, then runs Playwright
web:
  base_url: http://127.0.0.1:3000
  start_command: npm run start
  ready_path: /

# api
api:
  base_url: http://127.0.0.1:8080
  start_command: python app/server.py --port 8080
  ready_path: /health
  openapi: openapi.json           # optional, gives the LLM your endpoints
```

### Step 2: first run: find bugs only (left lane)

```bash
uv run qap run -c "/path/to/your-repo/qap.yaml" --lane left
```

The first run builds a cached dependency image for your repo, which can take a while. The
run stops at **G1** and prints the run id.

While it runs, the terminal shows each stage, every LLM call (with its time and tokens) and
each Docker step, with a spinner for whatever is running now. In the UI (`uv run qap serve`),
the run's page shows the same thing live.

### Step 3: review at each gate

Either use the web UI:

```bash
uv run qap serve --port 8000            # open http://127.0.0.1:8000
```

or the CLI:

```bash
uv run qap status                       # list runs and where each is waiting
uv run qap status <run_id>              # one run: gate, bugs, funnel

# Approve as-is
uv run qap review <run_id> G1 --approve

# Edit the markdown file first (untick items, fix wording), then:
uv run qap review <run_id> G1 --edit

# Reject and ask for a redo
uv run qap review <run_id> G1 --reject --reason "missed the billing module"
```

In the G1, G2 and G3 files, each item looks like `## [x] F-003: title`. Change `[x]` to `[ ]` to drop it.

Do this for G1, then G2. After G2, `qap` writes and runs the tests (results in
`04_testing.md`), and only bugs with a reliably failing test reach the VLOB (`08_vlob.md`).

### Step 4: choose fixes (G4) and review the PR (G5)

```bash
uv run qap review <run_id> G4 --approve                           # take the first proposed fix for each bug
uv run qap review <run_id> G4 --approve --choice BUG-001=BUG-001-S2   # pick a different option
uv run qap review <run_id> G4 --reject --bug BUG-003 --reason "not a bug"
```

The agent then writes the fix on a `qap/...` branch, runs your test suite and opens a PR.
At **G5** you review that PR:

```bash
uv run qap review <run_id> G5 --approve                      # marks the bug fixed; you merge on GitHub yourself
uv run qap review <run_id> G5 --reject --reason "wrong approach"   # closes the PR
```

### Step 5: other ways in

```bash
# Only confirm reported bugs (right lane)
uv run qap run -c qap.yaml --lane right

# You already have a failing test for a bug: add it straight to the VLOB
uv run qap import-bug -c qap.yaml --title "Totals ignore discounts" --test-file test_discount.py

# Only fix bugs already in the VLOB
uv run qap run -c qap.yaml --lane fix [--bug BUG-002]

# Both lanes at once (the default)
uv run qap run -c qap.yaml
```

## 5b. More ways to find bugs (all free to run)

These add **bug reports** to the right lane. Each report then gets a reproduction test and is
checked like any other: only reports whose test fails every time become bugs.

**Page crawler: errors, layout, accessibility, speed and security in a web app.** Start your
app yourself (local or staging, never production). `qap` opens every page in a real browser
(Playwright, in Docker) and checks:

| Check | What it reports |
|---|---|
| `errors` | console errors, uncaught exceptions, failed requests, server errors (5xx), error pages (4xx) |
| `layout` | at desktop **and** mobile size: page wider than the screen, overlapping buttons/links, broken images, cut-off text |
| `a11y` | serious/critical accessibility problems (axe-core), including low colour contrast and unlabeled buttons |
| `perf` | slow load, slow largest paint (LCP), layout shift (CLS), too much JavaScript, huge images, too many requests, plus Lighthouse audits on the first pages |
| `security` | secrets or admin tokens in the JavaScript sent to the browser, pages that open without login, mixed content; missing security headers and weak cookie flags (only for non-localhost URLs) |

It only loads pages: nothing is clicked or submitted (except the login form).

```yaml
bug_sources:
  - type: crawl
    base_url: http://localhost:3000   # localhost works: qap reaches it from Docker
    routes: auto                      # pages from the code graph; or a list: [/, /about]
    follow_links: true                # also visit links found on the pages
    login: {path: /login}             # optional; needs QAP_CRAWL_USER / QAP_CRAWL_PASSWORD in .env
    exclude: [admin]                  # extra words to skip (logout, delete, ... are always skipped)
    ignore: ["ResizeObserver loop"]   # error messages to ignore
    # checks: {perf: false}           # all five checks are on by default
    # perf: {lcp_ms: 4000, load_ms: 6000, lighthouse_pages: 5}
    # security: {protected: [/admin]} # default: found by itself (pages that send you to login)
    limit: 40
```

Use a **test account** for the login. The crawler finds the username and password fields itself;
if it can't, set `login.user_selector`, `password_selector` and `submit_selector` (CSS selectors).
Speed numbers from a dev server (`npm run dev`) are slower than production; for real speed
checks, point `base_url` at a production build (`npm run build && npm run preview`).

**Security scan: committed secrets and risky code.** gitleaks looks through the whole git
history for API keys and passwords (values are redacted), and Semgrep scans the code for
injection, XSS, unsafe eval and similar. Both run offline in Docker; your code doesn't leave
the machine.

```yaml
bug_sources:
  - type: security
    # tools: [gitleaks, semgrep]
    # severities: [ERROR, CRITICAL, HIGH]
    limit: 20
```

**Click-through tests (user journeys).** Add the `web` plugin and the left lane also writes
Playwright tests that click through several pages ("create a quiz → start it → join as a
participant"). Crawler findings are then reproduced with Playwright too.

```yaml
plugins: [node, web]
web:
  base_url: http://localhost:3000     # the app you started; or start_command: to start it in Docker
  login: {path: /login}               # tests start logged in (same .env variables as the crawler)
  test_data_prefix: qap-test-         # anything a test creates is named qap-test-…
```

These tests use the app's real backend, so they **create real data**. Everything they create
starts with `qap-test-`, so you can find and delete it. Point the app at a test database if
you have one.

**Lint: the project's own linter.** `qap` runs the linter the repo already uses (ESLint for
JS/TS, or ruff or flake8 for Python), with the repo's own config, inside Docker. Only errors
count. One report per rule and file.

```yaml
bug_sources:
  - type: lint
    limit: 20
    # command: "npx tsc --noEmit --pretty false"   # any other linter that prints file:line:col: message
    # exclude_rules: [no-console]
```

**Serena: better feature grouping.** [Serena](https://github.com/oraios/serena) uses real
language servers to find where each function is used. `qap` passes those "used by" links to
the LLM in stage 1, so features follow how the code is used, not only which folder it is in.
It needs `uv` (Serena is started with `uvx`); the first start downloads Serena and the
language server. Serena works on a temporary copy of your repo, and `qap` only uses its
read-only lookups. If Serena can't start, `qap` carries on without it.

```yaml
serena: {enabled: true}   # optional: max_symbols: 400, timeout_s: 300
```

**How modules are found.** For web apps and APIs, each top-level page or route is a module
(`/orders`, `/settings`), named the way your app's own navigation names it ("Order History").
Shared code is placed under the module that uses it, or under "Shared code" if several do.
Libraries without routes are grouped by folder.

## 6. Tips for a first run

- Start with `--lane left`, small `max_items` and `forge: type: local`. Switch to
  `type: github` only once the output looks right.
- Read `04_testing.md` after G2. If many tests *error* (rather than fail), the problem is
  usually the test setup: missing dependencies (`python.install`), imports of CSS or assets
  in JS code, or code that needs a browser. Fix the config and run again.
- Runs are saved in Postgres. You can close the terminal at a gate and come back days later.
- Everything a run produced is in `runs/<run_id>/`. Agent logs are in `runs/<run_id>/work/`.
- `gates.auto_approve` can skip low-risk items, e.g. `{G2: {risk: [low]}}`. Leave it empty
  until you trust the output.

## 7. Checklist for a new codebase

- [ ] `qap` set up on the machine (section 3) and `.env` filled in (section 4)
- [ ] `qap.yaml` in the target repo with the right plugin(s) and dependency install
- [ ] For `web`/`api`: a `start_command` that runs the app locally, or a staging URL
- [ ] Forge chosen: `local` for a trial, `github` + `GITHUB_TOKEN` for real PRs
- [ ] First run: `--lane left`, small caps; review G1 and G2
- [ ] Check `04_testing.md`; adjust config until tests run cleanly
- [ ] Then let it reach G4/G5
