"""`job` target plugin: scheduled jobs (Airflow DAGs, crontab entries, configured jobs).

Three kinds of test:
  1. DAG/cron integrity (deterministic, no LLM): `integrity_tests(ctx)`. DAG files
     import cleanly (Airflow's DagBag when Airflow is installed in the sandbox,
     otherwise imports run against a permissive stub of the `airflow` package),
     dag_ids are unique, task_ids are unique per DAG, `>>`/`<<` dependencies have
     no cycles, schedules are valid cron/presets, and cron commands point at scripts
     that exist.
  2. Task unit tests (shared LLM path): task callables called directly with fixture inputs.
  3. Run-in-sandbox checks (deterministic): `run_checks(ctx)`. A cron entry that runs a
     repo Python script is executed with a fixture from `job.fixtures`, or with
     `--dry-run` when the script supports it, and must exit 0 and produce the expected files.

Options (qap.yaml → `job:`):
  jobs:      [{name, command, schedule}]: jobs not found in a crontab/DAG
  fixtures:  {<script stem or job name>: <repo-relative dir>}. The dir may hold
             `args` (arguments, where {fixture} and {out} are substituted) and
             `expected/` (files the run must write into {out}; JSON compared as data).
"""

from __future__ import annotations

import ast
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from qap.codegraph import EXCLUDE_DIRS
from qap.config import ProjectConfig
from qap.models import BugHypothesis, EntryPoint, Feature, GeneratedTest, TestConventions
from qap.plugins.base import RunContext
from qap.plugins.python import PythonPlugin

CRON_PRESETS = {"@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly", "@reboot"}
AIRFLOW_PRESETS = CRON_PRESETS | {"@once", "@continuous", "None", "none"}
_SCRIPT_RE = re.compile(r"(?:^|[\s;&|(])(?:python3?|\S*/python3?)\s+(?:-u\s+)?([\w./-]+\.py)\b(.*)$")
_FIELD_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
_NAMES = {"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
          "sun", "mon", "tue", "wed", "thu", "fri", "sat"}

EXAMPLE = '''from datetime import date

from jobs.report import build_report


def test_build_report_sums_quantities(tmp_path):
    (tmp_path / "in.csv").write_text("sku,qty\\nA,2\\nB,3\\n")
    assert build_report(tmp_path / "in.csv", date(2026, 1, 2))["total_qty"] == 5
'''


def valid_cron(schedule: str) -> bool:
    s = schedule.strip()
    if s in CRON_PRESETS:
        return True
    fields = s.split()
    if len(fields) != 5:
        return False
    for f, (lo, hi) in zip(fields, _FIELD_RANGES):
        for part in f.split(","):
            base, _, step = part.partition("/")
            if step and not step.isdigit():
                return False
            if base == "*":
                continue
            lo_hi = base.split("-")
            if len(lo_hi) > 2:
                return False
            for v in lo_hi:
                if v.lower() in _NAMES:
                    continue
                if not v.isdigit() or not lo <= int(v) <= hi:
                    return False
    return True


@dataclass
class CronEntry:
    file: str
    line: int
    schedule: str
    command: str

    @property
    def name(self) -> str:
        return f"{self.schedule} {self.command}"

    def script(self) -> tuple[str, str] | None:
        m = _SCRIPT_RE.search(self.command)
        return (m.group(1).lstrip("./"), m.group(2).strip()) if m else None


@dataclass
class DagInfo:
    file: str
    line: int
    dag_id: str
    schedule: str | None
    task_ids: list[str] = field(default_factory=list)
    callables: list[str] = field(default_factory=list)


def _iter_files(repo: Path):
    for p in sorted(repo.rglob("*")):
        rel = p.relative_to(repo)
        if p.is_file() and not any(part in EXCLUDE_DIRS for part in rel.parts):
            yield p, str(rel)


def find_cron_files(repo: Path) -> list[str]:
    out = []
    for p, rel in _iter_files(repo):
        parts = Path(rel).parts
        if p.name == "crontab" or p.suffix == ".cron" or (len(parts) > 1 and parts[-2] in ("cron", "cron.d")
                                                           and p.suffix in ("", ".txt", ".cron")):
            out.append(rel)
    return out


def parse_cron(text: str, file: str) -> list[CronEntry]:
    out = []
    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", line):
            continue
        if line.startswith("@"):
            sched, _, cmd = line.partition(" ")
        else:
            parts = line.split(None, 5)
            if len(parts) < 6:
                out.append(CronEntry(file, i, line, ""))  # malformed: integrity test reports it
                continue
            sched, cmd = " ".join(parts[:5]), parts[5]
        out.append(CronEntry(file, i, sched, cmd.strip()))
    return out


def _const_str(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def parse_dags(text: str, file: str) -> list[DagInfo]:
    """Find DAGs in one file: `DAG("id", ...)`, `with DAG(dag_id=...)`, `@dag(...)` functions."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return [DagInfo(file, 1, f"<syntax error in {file}>", None)]
    dags: list[DagInfo] = []
    task_ids: list[str] = []
    callables: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            kw = {k.arg: k.value for k in node.keywords if k.arg}
            if fn == "DAG":
                dag_id = _const_str(node.args[0]) if node.args else _const_str(kw.get("dag_id"))
                sched = kw.get("schedule", kw.get("schedule_interval"))
                sched_s = "None" if isinstance(sched, ast.Constant) and sched.value is None else _const_str(sched)
                dags.append(DagInfo(file, node.lineno, dag_id or f"<dynamic id at {file}:{node.lineno}>", sched_s))
            if "task_id" in kw and _const_str(kw["task_id"]):
                task_ids.append(_const_str(kw["task_id"]))
            if "python_callable" in kw:
                c = kw["python_callable"]
                callables.append(c.id if isinstance(c, ast.Name) else ast.unparse(c))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                call = d if isinstance(d, ast.Call) else None
                name = (call.func if call else d)
                name = name.attr if isinstance(name, ast.Attribute) else getattr(name, "id", "")
                if name == "dag":
                    kw = {k.arg: k.value for k in (call.keywords if call else []) if k.arg}
                    sched = kw.get("schedule", kw.get("schedule_interval"))
                    dags.append(DagInfo(file, node.lineno, _const_str(kw.get("dag_id")) or node.name,
                                        _const_str(sched)))
                elif name == "task":
                    task_ids.append(node.name)
                    callables.append(node.name)
    for d in dags:
        d.task_ids, d.callables = task_ids, callables
    return dags


def find_dag_files(repo: Path) -> list[str]:
    out = []
    for p, rel in _iter_files(repo):
        if p.suffix != ".py" or p.stat().st_size > 300_000:
            continue
        text = p.read_text(errors="replace")
        if "airflow" in text and ("DAG(" in text or "@dag" in text):
            out.append(rel)
    return out


INTEGRITY_TEMPLATE = '''"""DAG / cron integrity checks (generated by qap; deterministic, no LLM).

Runs from the repo root. When Airflow is importable the DAG files are loaded with
DagBag; otherwise they are imported against a permissive stub of the `airflow`
package, so any *other* import-time error still fails the test.
"""

import ast
import importlib.abc
import importlib.machinery
import json
import re
import runpy
import sys
import types
from pathlib import Path

import pytest

DAG_FILES = json.loads({dag_files!r})
CRON_FILES = json.loads({cron_files!r})
CRON_PRESETS = {{"@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly", "@reboot"}}
AIRFLOW_PRESETS = CRON_PRESETS | {{"@once", "@continuous", "None", "none"}}
RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
NAMES = {{"jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
         "sun", "mon", "tue", "wed", "thu", "fri", "sat"}}
SCRIPT_RE = re.compile(r"(?:^|[\\s;&|(])(?:python3?|\\S*/python3?)\\s+(?:-u\\s+)?([\\w./-]+\\.py)\\b")

try:
    import airflow  # noqa: F401
    HAVE_AIRFLOW = True
except Exception:
    HAVE_AIRFLOW = False


def valid_cron(s):
    s = s.strip()
    if s in CRON_PRESETS:
        return True
    fields = s.split()
    if len(fields) != 5:
        return False
    for f, (lo, hi) in zip(fields, RANGES):
        for part in f.split(","):
            base, _, step = part.partition("/")
            if step and not step.isdigit():
                return False
            if base == "*":
                continue
            bounds = base.split("-")
            if len(bounds) > 2:
                return False
            for v in bounds:
                if v.lower() in NAMES:
                    continue
                if not v.isdigit() or not lo <= int(v) <= hi:
                    return False
    return True


# ---------------------------------------------------------------- airflow stub (fallback only)
class _Stub:
    def __init__(self, *a, **k):
        self._kw = k

    def __call__(self, *a, **k):
        if len(a) == 1 and callable(a[0]) and not k:
            return a[0]  # bare decorator: @task / @dag
        return _Stub(*a, **k)

    def __getattr__(self, name):
        return _Stub()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __rshift__(self, other):
        return other

    def __lshift__(self, other):
        return other

    __rrshift__ = __rshift__
    __rlshift__ = __lshift__

    def __iter__(self):
        return iter(())


class _StubModule(types.ModuleType):
    __path__ = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Stub


class _AirflowFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path, target=None):
        if fullname == "airflow" or fullname.startswith("airflow."):
            return importlib.machinery.ModuleSpec(fullname, self, is_package=True)
        return None

    def create_module(self, spec):
        return _StubModule(spec.name)

    def exec_module(self, module):
        pass


def _load_with_stub(path):
    finder = _AirflowFinder()
    sys.meta_path.insert(0, finder)
    saved = {{k: v for k, v in sys.modules.items() if k == "airflow" or k.startswith("airflow.")}}
    sys.path.insert(0, str(Path(path).resolve().parent))
    sys.path.insert(0, str(Path.cwd()))
    try:
        runpy.run_path(path, run_name="qap_dag_check")
    finally:
        sys.meta_path.remove(finder)
        for k in [k for k in sys.modules if k == "airflow" or k.startswith("airflow.")]:
            del sys.modules[k]
        sys.modules.update(saved)
        sys.path[:2] = []


# ---------------------------------------------------------------- static facts
def _const(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _dags(path):
    tree = ast.parse(Path(path).read_text())
    dags, task_ids, edges = [], [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            kw = {{k.arg: k.value for k in node.keywords if k.arg}}
            if fn == "DAG":
                did = _const(node.args[0]) if node.args else _const(kw.get("dag_id"))
                sched = kw.get("schedule", kw.get("schedule_interval"))
                s = "None" if isinstance(sched, ast.Constant) and sched.value is None else _const(sched)
                dags.append((did, s))
            if _const(kw.get("task_id")):
                task_ids.append(_const(kw["task_id"]))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                call = d if isinstance(d, ast.Call) else None
                n = call.func if call else d
                n = n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", "")
                if n == "dag":
                    kw = {{k.arg: k.value for k in (call.keywords if call else []) if k.arg}}
                    dags.append((_const(kw.get("dag_id")) or node.name,
                                 _const(kw.get("schedule", kw.get("schedule_interval")))))
                elif n == "task":
                    task_ids.append(node.name)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.RShift, ast.LShift)):
            def names(n):
                if isinstance(n, ast.Name):
                    return [n.id]
                if isinstance(n, (ast.List, ast.Tuple)):
                    return [e.id for e in n.elts if isinstance(e, ast.Name)]
                if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.RShift, ast.LShift)):
                    return names(n.right)  # rightmost operand of a chain
                return []
            left, right = names(node.left), names(node.right)
            for a in left:
                for b in right:
                    edges.append((a, b) if isinstance(node.op, ast.RShift) else (b, a))
    return dags, task_ids, edges


def _has_cycle(edges):
    graph = {{}}
    for a, b in edges:
        graph.setdefault(a, set()).add(b)
    state = {{}}

    def visit(n):
        state[n] = 1
        for m in graph.get(n, ()):
            if state.get(m) == 1 or (state.get(m) is None and visit(m)):
                return True
        state[n] = 2
        return False

    return any(state.get(n) is None and visit(n) for n in list(graph))


# ---------------------------------------------------------------- tests
@pytest.mark.parametrize("path", DAG_FILES or [pytest.param(None, marks=pytest.mark.skip("no DAG files"))])
def test_dag_file_imports(path):
    compile(Path(path).read_text(), path, "exec")
    if HAVE_AIRFLOW:
        from airflow.models import DagBag

        bag = DagBag(dag_folder=path, include_examples=False)
        assert not bag.import_errors, bag.import_errors
        for dag in bag.dags.values():
            try:
                from airflow.utils.dag_cycle_tester import check_cycle

                check_cycle(dag)
            except ImportError:
                pass
    else:
        _load_with_stub(path)


def test_dag_ids_unique():
    seen = {{}}
    for path in DAG_FILES:
        for did, _ in _dags(path)[0]:
            assert did, f"{{path}}: DAG without a static dag_id"
            assert did not in seen, f"dag_id {{did!r}} defined in both {{seen[did]}} and {{path}}"
            seen[did] = path


@pytest.mark.parametrize("path", DAG_FILES or [pytest.param(None, marks=pytest.mark.skip("no DAG files"))])
def test_task_ids_unique_and_acyclic(path):
    dags, task_ids, edges = _dags(path)
    dupes = sorted({{t for t in task_ids if task_ids.count(t) > 1}})
    assert not dupes, f"{{path}}: duplicate task_id(s) {{dupes}}"
    assert not _has_cycle(edges), f"{{path}}: task dependency cycle in {{edges}}"


@pytest.mark.parametrize("path", DAG_FILES or [pytest.param(None, marks=pytest.mark.skip("no DAG files"))])
def test_dag_schedules_valid(path):
    for did, sched in _dags(path)[0]:
        if sched is None or sched in AIRFLOW_PRESETS:
            continue
        assert valid_cron(sched), f"{{path}}: DAG {{did!r}} has invalid schedule {{sched!r}}"


@pytest.mark.parametrize("path", CRON_FILES or [pytest.param(None, marks=pytest.mark.skip("no crontab files"))])
def test_crontab_valid(path):
    for i, raw in enumerate(Path(path).read_text().splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", line):
            continue
        if line.startswith("@"):
            sched, _, cmd = line.partition(" ")
        else:
            parts = line.split(None, 5)
            assert len(parts) == 6, f"{{path}}:{{i}}: malformed cron line {{line!r}}"
            sched, cmd = " ".join(parts[:5]), parts[5]
        assert valid_cron(sched), f"{{path}}:{{i}}: invalid schedule {{sched!r}}"
        m = SCRIPT_RE.search(cmd)
        if m and not m.group(1).startswith("/"):
            assert Path(m.group(1).lstrip("./")).is_file(), f"{{path}}:{{i}}: script {{m.group(1)}} not in repo"
'''


RUN_CHECK_TEMPLATE = '''"""Run-in-sandbox check for scheduled job `{job}` (generated by qap; deterministic).

Cron: {cron}
"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

SCRIPT = {script!r}
ARGS = {args!r}
FIXTURE = {fixture!r}
EXPECTED = json.loads({expected!r})


def test_run_{fn}(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    fixture = str(Path(FIXTURE).resolve()) if FIXTURE else ""
    args = shlex.split(ARGS.replace("{{fixture}}", fixture).replace("{{out}}", str(out)))
    p = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, f"{{SCRIPT}} exited {{p.returncode}}:\\n{{p.stdout[-2000:]}}\\n{{p.stderr[-2000:]}}"
    for name, want in EXPECTED.items():
        got_path = out / name
        assert got_path.is_file(), f"expected output file {{name}} was not written"
        got = got_path.read_text()
        if name.endswith(".json"):
            assert json.loads(got) == json.loads(want), f"{{name}}: got {{got}} want {{want}}"
        else:
            assert got.strip() == want.strip(), f"{{name}} differs"
'''


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "job"


class JobPlugin(PythonPlugin):
    name = "job"
    target_type = "job"

    def _opts(self, project: ProjectConfig) -> dict:
        return project.plugin_options("job")

    # ------------------------------------------------------------------ discovery
    def cron_entries(self, project: ProjectConfig) -> list[CronEntry]:
        out: list[CronEntry] = []
        for rel in find_cron_files(project.repo_path):
            out += parse_cron((project.repo_path / rel).read_text(errors="replace"), rel)
        for j in self._opts(project).get("jobs") or []:
            out.append(CronEntry("qap.yaml", 0, str(j.get("schedule", "@daily")), str(j.get("command", ""))))
        return out

    def dags(self, project: ProjectConfig) -> list[DagInfo]:
        out: list[DagInfo] = []
        for rel in find_dag_files(project.repo_path):
            out += parse_dags((project.repo_path / rel).read_text(errors="replace"), rel)
        return out

    def detect(self, project: ProjectConfig) -> bool:
        return bool(self._opts(project).get("jobs") or find_cron_files(project.repo_path)
                    or find_dag_files(project.repo_path))

    def conventions(self, project: ProjectConfig) -> TestConventions:
        return TestConventions(
            language="python", framework="pytest", test_dir="tests/qap", file_suffix=".py", example=EXAMPLE,
            notes=("Test job logic by calling the job's functions/task callables directly with small inputs "
                   "written to tmp_path (CSV/JSON files, dates). Don't import airflow (it isn't installed); "
                   "don't touch real data paths or the network. Pass explicit dates; never depend on today's "
                   "date. The repo root is on sys.path (import scripts as e.g. `from jobs.x import f`)."))

    def entry_points(self, ctx: RunContext) -> list[EntryPoint]:
        g = ctx.code_graph()
        eps: list[EntryPoint] = []
        job_files: set[str] = set()
        for d in self.dags(ctx.project):
            eps.append(EntryPoint(name=d.dag_id, kind="job", file=d.file, line=d.line,
                                  signature=f"schedule={d.schedule}", doc=f"tasks: {', '.join(d.task_ids)}"))
            for c in d.callables:
                for s in g.find(c.split(".")[-1])[:1]:
                    eps.append(EntryPoint(name=s.qualname, kind="function", file=s.file, line=s.line,
                                          signature=s.signature, doc=s.doc[:200]))
                    job_files.add(s.file)
        for c in self.cron_entries(ctx.project):
            eps.append(EntryPoint(name=c.name, kind="job", file=c.file, line=c.line, doc=c.command))
            sc = c.script()
            if sc:
                job_files.add(sc[0])
        for s in g.public_symbols():
            if s.file in job_files and not any(e.name == s.qualname for e in eps):
                eps.append(EntryPoint(name=s.qualname, kind=s.kind, file=s.file, line=s.line,
                                      signature=s.signature, doc=s.doc[:200]))
        return eps

    def extra_test_context(self, ctx: RunContext, hyp: BugHypothesis | None, feature: Feature | None) -> str:
        lines = [f"cron {c.file}:{c.line}: {c.name}" for c in self.cron_entries(ctx.project)]
        lines += [f"DAG {d.dag_id} ({d.file}:{d.line}) schedule={d.schedule} tasks={d.task_ids} "
                  f"callables={d.callables}" for d in self.dags(ctx.project)]
        return "Scheduled jobs:\n" + "\n".join(lines) if lines else ""

    # ------------------------------------------------------------------ deterministic tests
    def integrity_tests(self, ctx: RunContext) -> list[GeneratedTest]:
        dag_files = find_dag_files(ctx.project.repo_path)
        cron_files = find_cron_files(ctx.project.repo_path)
        if not dag_files and not cron_files:
            return []
        path = "tests/qap/test_qap_job_integrity.py"
        content = INTEGRITY_TEMPLATE.format(dag_files=json.dumps(dag_files), cron_files=json.dumps(cron_files))
        return [GeneratedTest(path=path, content=content, command=self.test_command(ctx.project, path))]

    def run_checks(self, ctx: RunContext) -> list[GeneratedTest]:
        repo = ctx.project.repo_path
        fixtures: dict = self._opts(ctx.project).get("fixtures") or {}
        tests: list[GeneratedTest] = []
        seen: set[str] = set()
        for c in self.cron_entries(ctx.project):
            sc = c.script()
            if not sc or not (repo / sc[0]).is_file() or sc[0] in seen:
                continue
            script, cron_args = sc
            stem = Path(script).stem
            fx = fixtures.get(stem) or fixtures.get(c.name)
            expected: dict[str, str] = {}
            if fx:
                fdir = repo / fx
                args = (fdir / "args").read_text().strip() if (fdir / "args").is_file() else ""
                exp = fdir / "expected"
                if exp.is_dir():
                    expected = {str(p.relative_to(exp)): p.read_text() for p in sorted(exp.rglob("*")) if p.is_file()}
            elif "--dry-run" in (repo / script).read_text(errors="replace"):
                args, fx = f"{cron_args} --dry-run".strip(), ""
            else:
                continue
            seen.add(script)
            path = f"tests/qap/test_qap_run_{_slug(stem)}.py"
            content = RUN_CHECK_TEMPLATE.format(job=stem, cron=c.name, script=script, args=args, fixture=fx or "",
                                                expected=json.dumps(expected, sort_keys=True), fn=_slug(stem))
            tests.append(GeneratedTest(path=path, content=content, command=self.test_command(ctx.project, path)))
        return tests
