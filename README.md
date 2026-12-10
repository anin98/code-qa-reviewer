# qa-pipeline (`qap`)

Universal, self-hosted, human-gated AI QA pipeline. Build spec: `QA_PIPELINE_HANDOFF.md` (add it to the repo root).
**Using it on your own repo: [docs/USAGE.md](docs/USAGE.md).**
Architecture and status: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Decisions: [docs/DECISIONS.md](docs/DECISIONS.md).

```bash
cp .env.example .env && docker compose up -d postgres && docker compose build sandbox
uv sync && uv run qap init
uv run qap import-bug -c target/qap.yaml --title "..." --test-file repro.py
uv run qap run -c target/qap.yaml          # pauses at G4
uv run qap review <run_id> G4 --approve    # → spec → agent → PR, pauses at G5
```
