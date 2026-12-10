"""Settings (from env / .env) and ProjectConfig (from the target's qap.yaml)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


class Settings(BaseModel):
    """Process-wide settings. Secrets come only from the environment."""

    database_url: str
    llm_model: str = "anthropic/claude-sonnet-5-5"
    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_fake_path: str | None = None  # QAP_LLM_FAKE: recorded responses (tests only)
    runs_dir: Path = Path("runs")
    data_dir: Path = Path(".qap")
    sandbox_image: str = "qap-sandbox:latest"
    github_token: str | None = None

    @classmethod
    def from_env(cls, load_dotenv_file: bool = True) -> "Settings":
        if load_dotenv_file:
            from dotenv import load_dotenv

            load_dotenv(override=False)
        env = os.environ
        db = env.get("DATABASE_URL")
        if not db:
            raise RuntimeError("DATABASE_URL is not set (see .env.example)")
        return cls(
            database_url=db,
            llm_model=env.get("LLM_MODEL") or cls.model_fields["llm_model"].default,
            llm_base_url=env.get("LLM_BASE_URL") or None,
            llm_api_key=env.get("LLM_API_KEY") or None,
            llm_fake_path=env.get("QAP_LLM_FAKE") or None,
            runs_dir=Path(env.get("QAP_RUNS_DIR") or "runs").resolve(),
            data_dir=Path(env.get("QAP_DATA_DIR") or ".qap").resolve(),
            sandbox_image=env.get("QAP_SANDBOX_IMAGE") or "qap-sandbox:latest",
            github_token=env.get("GITHUB_TOKEN") or None,
        )


class ForgeConfig(BaseModel):
    type: Literal["github", "local"] = "github"
    repo: str | None = None  # github: "owner/name"; inferred from origin if omitted
    remote: str | None = None  # local: path of a bare repo to push to


class SandboxConfig(BaseModel):
    image: str | None = None  # overrides QAP_SANDBOX_IMAGE
    setup: str | None = None  # e.g. "pip install -e .[test]"; runs before each test command
    network: bool = False  # network for *test* runs; agent runs always need network for the LLM API
    timeout_s: int = 600


class StageBudget(BaseModel):
    max_attempts: int = 2  # executor attempts / reproduction iterations
    max_llm_retries: int = 3  # validation retries per structured call
    max_tokens: int = 200_000  # token budget for the stage, per item
    timeout_s: int = 1800


class Budgets(BaseModel):
    solutions: StageBudget = Field(default_factory=lambda: StageBudget(max_attempts=1))
    reproduce: StageBudget = Field(default_factory=lambda: StageBudget(max_attempts=3))  # stage 5 iterations
    execute: StageBudget = Field(default_factory=StageBudget)


class ValidationConfig(BaseModel):
    flaky_runs: int = 3


class NotifyConfig(BaseModel):
    slack_webhook_env: str | None = None
    email_to_env: str | None = None


class ProjectConfig(BaseModel):
    project: str
    repo_path: Path = Path(".")
    base_branch: str | None = None  # default: the repo's current branch
    plugins: list[str] = Field(default_factory=lambda: ["python"])
    web: dict[str, Any] = Field(default_factory=dict)
    bug_sources: list[dict[str, Any]] = Field(default_factory=list)
    gates: dict[str, Any] = Field(default_factory=dict)
    executor: str = "claude_code"
    executor_options: dict[str, Any] = Field(default_factory=dict)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    forge: ForgeConfig = Field(default_factory=ForgeConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    suite_command: str | None = None  # default comes from the plugin
    budgets: Budgets = Field(default_factory=Budgets)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)

    # Per-plugin options, e.g. node: {registries: {...}, token_env: ...}; web: {base_url: ...}
    python: dict[str, Any] = Field(default_factory=dict)
    node: dict[str, Any] = Field(default_factory=dict)
    api: dict[str, Any] = Field(default_factory=dict)
    job: dict[str, Any] = Field(default_factory=dict)
    max_items: dict[str, int] = Field(default_factory=dict)  # caps: features, hypotheses_per_feature, reports
    serena: dict[str, Any] = Field(default_factory=dict)  # optional: {enabled: true, max_symbols, timeout_s}

    def plugin_options(self, name: str) -> dict[str, Any]:
        return dict(getattr(self, name, {}) or {})

    # Set by the loader, not by users.
    config_path: Path | None = None

    @classmethod
    def load(cls, path: str | Path) -> "ProjectConfig":
        path = Path(path).resolve()
        if path.is_dir():
            path = path / "qap.yaml"
        data = yaml.safe_load(path.read_text()) or {}
        cfg = cls.model_validate(data)
        cfg.config_path = path
        if not cfg.repo_path.is_absolute():
            cfg.repo_path = (path.parent / cfg.repo_path).resolve()
        if cfg.forge.remote and not Path(cfg.forge.remote).is_absolute() and "://" not in cfg.forge.remote:
            cfg.forge.remote = str((path.parent / cfg.forge.remote).resolve())
        return cfg

    def resolved_base_branch(self) -> str:
        if self.base_branch:
            return self.base_branch
        try:
            out = subprocess.run(
                ["git", "-C", str(self.repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            return out if out and out != "HEAD" else "main"
        except (subprocess.CalledProcessError, FileNotFoundError):
            return "main"
