"""Graph state. Kept small and JSON-serialisable: ids and decisions only.
Full records live in Postgres (qap.store) and runs/<run_id>/ files."""

from __future__ import annotations

from typing import Any, TypedDict


class PipelineState(TypedDict, total=False):
    run_id: str
    project: str
    lanes: list[str]  # any of "left", "right"; empty = fix-only (VLOB → PR)
    # left lane
    feature_plugin: dict[str, str]  # feature id -> plugin name
    g1_action: str
    g1_notes: str
    g1_loops: int
    g1_edited: list[dict[str, Any]] | None
    g1_decisions: list[dict[str, Any]]
    g2_kept: list[str]
    g2_edited: list[dict[str, Any]]
    g2_decisions: list[dict[str, Any]]
    # right lane
    reports_todo: list[str] | None  # None = load from sources
    g3: dict[str, dict[str, Any]]
    g3_notes: dict[str, str]
    g3_decisions: list[dict[str, Any]]
    # validation box → VLOB
    candidate_ids: list[str]
    vlob_scope: str  # "run" = only bugs verified in this run; default = every 'verified' bug
    bug_ids: list[str]
    # fix half
    solution_failures: dict[str, str]
    g4: dict[str, dict[str, Any]]
    g4_decisions: list[dict[str, Any]]
    specs: dict[str, str]
    outcomes: dict[str, dict[str, Any]]
    g5: dict[str, dict[str, Any]]
    g5_decisions: list[dict[str, Any]]
    funnel: dict[str, int]
