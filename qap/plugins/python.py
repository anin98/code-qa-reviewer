"""Python target plugin: pytest (+ Hypothesis for property-based tests)."""

from __future__ import annotations

import re
from pathlib import Path

from qap.config import ProjectConfig
from qap.models import TestConventions
from qap.plugins.base import BasePlugin, _slug
from qap.sandbox import SandboxProfile

# pytest exit codes: 0 ok, 1 tests failed, 2 interrupted, 3 internal error, 4 usage error, 5 no tests collected
_COLLECTION_ERR = re.compile(r"(ERROR collecting|ImportError while importing|errors? during collection)", re.I)

EXAMPLE = '''from hypothesis import given, strategies as st

from mypkg.money import split_amount


def test_split_preserves_total_example():
    assert sum(split_amount(100, 3)) == 100


@given(st.integers(min_value=0, max_value=10**6), st.integers(min_value=1, max_value=50))
def test_split_preserves_total_property(cents, parts):
    assert sum(split_amount(cents, parts)) == cents
'''


class PythonPlugin(BasePlugin):
    name = "python"
    target_type = "python"

    def detect(self, project: ProjectConfig) -> bool:
        root = project.repo_path
        return any((root / f).exists() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"))

    def conventions(self, project: ProjectConfig) -> TestConventions:
        src = "src/" if (project.repo_path / "src").is_dir() else ""
        return TestConventions(
            language="python", framework="pytest + hypothesis", test_dir="tests/qap", file_suffix=".py",
            example=EXAMPLE,
            notes=(f"Import the package under test by its module path ({src or 'repo root'} is on sys.path). "
                   "pytest and hypothesis are installed. Prefer an explicit example test plus, where the "
                   "hypothesis is about a general property, one @given property test."))

    def test_filename(self, base_id: str, draft_name: str) -> str:
        stem = _slug(Path(draft_name).stem.removeprefix("test_"))
        return f"tests/qap/test_{_slug(base_id)}_{stem}.py"

    def test_command(self, project: ProjectConfig, test_path: str) -> str:
        return f"python -m pytest -q -p no:cacheprovider {test_path}"

    def default_suite_command(self, project: ProjectConfig) -> str:
        return "python -m pytest -q -p no:cacheprovider"

    def classify_failure(self, exit_code: int, output: str) -> str:
        if exit_code == 0:
            return "pass"
        if exit_code == 1 and not _COLLECTION_ERR.search(output):
            return "fail"
        return "error"

    def sandbox_profile(self, project: ProjectConfig, settings) -> SandboxProfile:
        opts = project.plugin_options("python")
        install = opts.get("install")  # e.g. "pip install -r requirements.txt" (runs once, cached)
        key_files = [f for f in ("requirements.txt", "requirements-dev.txt", "pyproject.toml", "setup.py",
                                 "setup.cfg", "poetry.lock", "uv.lock") if (project.repo_path / f).exists()]
        return SandboxProfile(
            base_image=project.sandbox.image or settings.sandbox_image,
            prepare=(f"set -e; cp -r /src /tmp/src && cd /tmp/src && {install}" if install else None),
            key_files=key_files,
            setup=project.sandbox.setup,
            env={"PYTHONPATH": "/workspace/src:/workspace"},
            network=project.sandbox.network,
        )
