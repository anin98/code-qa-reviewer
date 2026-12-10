"""Pydantic data models shared by every stage (spec §5).

The first block is the spec's models, field-for-field. The second block holds
supporting models the spec references (plugin protocol, gates, stage 11) but
doesn't define.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

TargetType = Literal["web", "api", "python", "job", "other"]
Risk = Literal["low", "medium", "high"]
Severity = Literal["critical", "high", "medium", "low"]
BugStatus = Literal[
    "verified",
    "solution_proposed",
    "approved",
    "in_progress",
    "pr_open",
    "fixed",
    "wontfix",
    "needs-human",
]


# --------------------------------------------------------------------------- spec §5


class Feature(BaseModel):
    id: str  # "F-001"
    name: str
    description: str
    entry_points: list[str]  # routes, CLI commands, functions, DAG ids
    source_refs: list[str]  # file:line
    target_type: TargetType
    in_scope: bool = True
    module: str = ""  # folder the feature lives in, e.g. "components/map" (set by qap, editable at G1)


def module_of(path: str) -> str:
    """Module of a source file or ref: its folder, without a leading src/, at most two levels."""
    parts = [p for p in path.split(":")[0].strip().strip("/").split("/") if p][:-1]
    if parts and parts[0] in ("src", "lib") and len(parts) > 1:
        parts = parts[1:]
    return "/".join(parts[:2]) or "(root)"


class BugHypothesis(BaseModel):
    id: str  # "H-001"
    feature_id: str | None
    title: str
    rationale: str
    category: Literal[
        "edge_case", "validation", "concurrency", "state", "security", "performance", "integration", "other"
    ]
    priority: Literal["P1", "P2", "P3"]
    risk: Risk
    test_strategy: str


class Evidence(BaseModel):
    test_path: str  # repo-relative path of the reproduction test
    test_command: str
    fails_on_current: bool  # MUST be True to enter VLOB
    failure_output: str  # trimmed stdout/stderr/trace
    artifacts: list[str] = Field(default_factory=list)
    flaky_check_runs: int  # re-runs used to confirm the failure is deterministic


class VerifiedBug(BaseModel):
    id: str  # "BUG-001"
    source: Literal["left_lane", "right_lane"]
    origin_ids: list[str]
    title: str
    severity: Severity
    root_cause_guess: str
    evidence: Evidence
    duplicates: list[str] = Field(default_factory=list)
    status: BugStatus = "verified"
    # Not in §5, but needed by the Agentic MD template (§8). Optional.
    description: str = ""
    feature_id: str | None = None


class SolutionOption(BaseModel):
    id: str  # "BUG-001-S1"
    bug_id: str
    approach: str
    files_touched: list[str]
    risk: Risk
    tradeoffs: str


class AgenticSpec(BaseModel):
    bug_id: str
    chosen_solution_id: str
    path: str  # runs/<run_id>/specs/BUG-001.md


# --------------------------------------------------------------------------- supporting


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BugReport(BaseModel):
    """Right-lane input (phase 2): an issue, a markdown report, an incident."""

    id: str
    title: str
    body: str
    source: str  # "file:reports/x.md", "github:owner/repo#12"
    plugin: str | None = None  # plugin to reproduce it with (e.g. "web" for browser problems); default: primary


class GeneratedTest(BaseModel):
    hypothesis_id: str | None = None
    path: str  # repo-relative
    content: str
    command: str


class TestResult(BaseModel):
    __test__ = False  # stop pytest collecting this class

    test: GeneratedTest
    exit_code: int
    output: str
    failed: bool  # failed *because of an assertion/exception*, not a collection/infra error


class SolutionDraft(BaseModel):
    """What the stage-9 LLM returns per option; ids are assigned by code."""

    approach: str
    files_touched: list[str]
    risk: Risk
    tradeoffs: str


class SolutionProposal(BaseModel):
    options: list[SolutionDraft] = Field(min_length=1, max_length=3)


class GateDecision(BaseModel):
    """Resume value for a gate. Parsed by the CLI/API *before* resuming, so the
    checkpoint holds the decision itself rather than a pointer to a mutable file."""

    gate_id: Literal["G1", "G2", "G3", "G4", "G5"]
    action: Literal["approve", "edit", "reject"]
    bug_ids: list[str] | None = None  # None = every pending item at this gate
    reason: str = ""
    # G4: bug_id -> chosen solution id (approve) ; edit carries full edited options
    choices: dict[str, str] = Field(default_factory=dict)
    edited_options: list[SolutionOption] = Field(default_factory=list)
    out_of_scope: str = ""  # G4 approve/edit: goes into the spec's "Out of scope" section
    edited_items: list[dict] = Field(default_factory=list)  # G1 features / G2 hypotheses parsed from the .md
    notes: dict[str, str] = Field(default_factory=dict)  # G3: report id -> reviewer notes
    reviewer: str = "cli"


class PullRequest(BaseModel):
    bug_id: str
    url: str
    number: int
    branch: str
    base: str
    flagged: list[str] = Field(default_factory=list)  # guardrail flags shown in the PR body
    state: Literal["open", "closed", "merged"] = "open"


class ExecutionOutcome(BaseModel):
    bug_id: str
    status: Literal["pr_open", "needs-human"]
    attempts: int
    branch: str
    pr: PullRequest | None = None
    reason: str = ""
    repro_passes: bool = False
    suite_passes: bool = False
    flagged: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- phases 2–4


class TestConventions(BaseModel):
    """How a plugin's tests look; fed to the LLM when it writes or repairs a test."""

    __test__ = False

    language: str  # "python", "javascript", ...
    framework: str  # "pytest", "vitest", "playwright", ...
    test_dir: str  # repo-relative dir for generated tests, e.g. "tests/qap"
    file_suffix: str  # "_test.py" style suffix the file name must end with, e.g. ".test.js"
    example: str  # a minimal, correct example test in this framework
    notes: str = ""  # imports, aliases, fixtures, base_url...


class TestDraft(BaseModel):
    """LLM output: one test file."""

    __test__ = False

    filename: str  # bare file name; the plugin places it under test_dir
    content: str


class ReproductionDraft(BaseModel):
    """Stage 5 LLM output for one bug report."""

    verdict: Literal["reproducible", "not_a_bug", "insufficient_info"]
    reason: str
    title: str
    expected_behaviour: str
    actual_behaviour: str
    test: TestDraft | None = None


class FeatureDraft(BaseModel):
    name: str
    description: str
    entry_points: list[str]
    source_refs: list[str]
    target_type: TargetType


class FeatureList(BaseModel):
    features: list[FeatureDraft]


class HypothesisDraft(BaseModel):
    title: str
    rationale: str
    category: Literal[
        "edge_case", "validation", "concurrency", "state", "security", "performance", "integration", "other"
    ]
    priority: Literal["P1", "P2", "P3"]
    risk: Risk
    test_strategy: str


class HypothesisList(BaseModel):
    hypotheses: list[HypothesisDraft]


class TriageVerdict(BaseModel):
    """Stage 7 LLM output: is this failing test a real bug, a duplicate, how severe?"""

    is_real_bug: bool
    reason: str
    duplicate_of: str | None = None  # an existing BUG-id or candidate id
    severity: Severity = "medium"
    title: str
    root_cause_guess: str


class Candidate(BaseModel):
    """A failing test on its way through stage 7. Left lane: from a hypothesis; right lane: from a report."""

    id: str  # "C-001"
    source: Literal["left_lane", "right_lane"]
    origin_ids: list[str]
    title: str
    description: str = ""
    feature_id: str | None = None
    test: GeneratedTest
    first_output: str = ""
    status: Literal["pending", "verified", "merged", "rejected", "parked"] = "pending"
    reason: str = ""
    bug_id: str | None = None  # set when verified or merged
    plugin: str = ""  # which plugin's runner/classifier applies
    signature: str = ""  # normalised failure signature (dedupe fast path)


class ReportOutcome(BaseModel):
    """Stage 5/6 record per bug report."""

    report: BugReport
    status: Literal["reproduced", "approved", "not_a_bug", "not_reproduced", "parked", "rejected_g3"] = "not_reproduced"
    reason: str = ""
    attempts: int = 0
    loops: int = 0  # G3 send-backs used
    reviewer_notes: str = ""
    candidate: Candidate | None = None


class ReproReview(BaseModel):
    """One G3 item in 06_repro.md (only these fields are re-parsed on edit)."""

    id: str
    title: str
    status: str = ""
    reviewer_notes: str = ""


class EntryPoint(BaseModel):
    """A code-graph node a plugin considers testable."""

    name: str  # "minishop.money.split_amount", "GET /api/users", "/dashboard"
    kind: str  # function | class | route | page | job | endpoint
    file: str
    line: int
    signature: str = ""
    doc: str = ""
