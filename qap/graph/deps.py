"""Runtime dependencies handed to every node through LangGraph's runtime context.

Context is *not* checkpointed: every process (`qap run`, `qap review` after a
restart) rebuilds it from the run's stored config path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from qap.config import ProjectConfig, Settings
from qap.executors.base import Executor, build_executor
from qap.llm import StructuredLLM, build_llm
from qap.notify import MultiNotifier, build_notifier
from qap.plugins.base import RunContext, TargetPlugin, plugins_for
from qap.sandbox import ProjectSandbox, Sandbox, build_sandbox
from qap.store import Store


@dataclass
class Deps:
    settings: Settings
    project: ProjectConfig
    store: Store
    llm: StructuredLLM
    base_sandbox: Sandbox
    notifier: MultiNotifier
    plugins: list[TargetPlugin]
    overrides: dict[str, Any] = field(default_factory=dict)  # tests inject forge/executor here
    _graph: Any = None

    @property
    def plugin(self) -> TargetPlugin:
        """Primary plugin: suite command, failure classification for VLOB bugs, stage 11 checks."""
        return self.plugins[0]

    def plugin_named(self, name: str) -> TargetPlugin:
        return next(p for p in self.plugins if p.name == name)

    def sandbox_for(self, plugin: TargetPlugin) -> Sandbox:
        return ProjectSandbox(self.base_sandbox, plugin.sandbox_profile(self.project, self.settings),
                              key=f"{self.project.project}-{plugin.name}".lower())

    @cached_property
    def sandbox(self) -> Sandbox:
        return self.sandbox_for(self.plugin)

    def code_graph(self):
        if self._graph is None:
            from qap.codegraph import index_repo

            self._graph = index_repo(self.project.repo_path)
        return self._graph

    def ctx(self, plugin: TargetPlugin, run_id: str | None) -> RunContext:
        return RunContext(project=self.project, run_id=run_id, run_dir=self.run_dir(run_id) if run_id else None,
                          sandbox=self.sandbox_for(plugin), llm=self.llm, store=self.store,
                          graph=self.code_graph())

    @cached_property
    def forge(self):
        if "forge" in self.overrides:
            return self.overrides["forge"]
        from qap.forge import build_forge

        return build_forge(self.project, self.settings)

    @cached_property
    def executor(self) -> Executor:
        if "executor" in self.overrides:
            return self.overrides["executor"]
        opts = dict(self.project.executor_options)
        if self.project.executor == "scripted" and "patch_dir" in opts and self.project.config_path:
            pd = Path(opts["patch_dir"])
            opts["patch_dir"] = str(pd if pd.is_absolute() else self.project.config_path.parent / pd)
        return build_executor(self.project.executor, opts)

    @property
    def suite_command(self) -> str:
        return self.project.suite_command or self.plugin.default_suite_command(self.project)

    def run_dir(self, run_id: str) -> Path:
        return self.settings.runs_dir / run_id


def build_deps(settings: Settings, project: ProjectConfig, store: Store, **overrides: Any) -> Deps:
    image = project.sandbox.image or settings.sandbox_image
    return Deps(
        settings=settings,
        project=project,
        store=store,
        llm=overrides.pop("llm", None) or build_llm(settings, log_sink=store.log_llm_call),
        base_sandbox=overrides.pop("sandbox", None) or build_sandbox(image),
        notifier=overrides.pop("notifier", None) or build_notifier(project),
        plugins=plugins_for(project),
        overrides=overrides,
    )
