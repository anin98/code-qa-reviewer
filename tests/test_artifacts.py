import pytest

from qap.artifacts import SolutionsParseError, parse_solutions_md, render
from qap.models import Evidence, SolutionOption, VerifiedBug


def _bug(i: int) -> VerifiedBug:
    return VerifiedBug(id=f"BUG-00{i}", source="right_lane", origin_ids=["manual"], title=f"bug {i}",
                       severity="high", root_cause_guess="?", evidence=Evidence(
                           test_path="tests/t.py", test_command="pytest tests/t.py", fails_on_current=True,
                           failure_output="AssertionError", flaky_check_runs=3))


OPTS = [
    SolutionOption(id="BUG-001-S1", bug_id="BUG-001", approach="Use divmod.\n\nSecond paragraph.",
                   files_touched=["src/a.py", "src/b.py"], risk="low", tradeoffs="Small."),
    SolutionOption(id="BUG-001-S2", bug_id="BUG-001", approach="Patch the last item.",
                   files_touched=["src/a.py"], risk="medium", tradeoffs="Contradicts docs."),
    SolutionOption(id="BUG-002-S1", bug_id="BUG-002", approach="Fix offset.", files_touched=[], risk="high",
                   tradeoffs=""),
]


def _md() -> str:
    return render("solutions.md.j2", run_id="r-1", bugs=[_bug(1), _bug(2)], options=OPTS, failures={})


def test_roundtrip_default_ticks_first_option():
    options, choices = parse_solutions_md(_md())
    assert options == OPTS
    assert choices == {"BUG-001": "BUG-001-S1", "BUG-002": "BUG-002-S1"}


def test_edit_retick_and_custom_option():
    md = _md().replace("### [x] BUG-001-S1", "### [ ] BUG-001-S1").replace("### [ ] BUG-001-S2", "### [x] BUG-001-S2")
    md = md.replace("### [x] BUG-002-S1", "### [ ] BUG-002-S1")
    md += ("\n### [x] CUSTOM\n- Risk: low\n- Files: src/pagination.py\n\n#### Approach\nUse (page-1)*per_page.\n\n"
           "#### Tradeoffs\nNone.\n")
    options, choices = parse_solutions_md(md)
    assert choices["BUG-001"] == "BUG-001-S2"
    custom = [o for o in options if o.bug_id == "BUG-002" and o.id == "BUG-002-S2"]
    assert custom and custom[0].approach == "Use (page-1)*per_page." and choices["BUG-002"] == "BUG-002-S2"


def test_untick_all_means_no_choice():
    md = _md().replace("### [x] BUG-002-S1", "### [ ] BUG-002-S1")
    _, choices = parse_solutions_md(md)
    assert choices["BUG-002"] is None


def test_two_ticks_rejected():
    md = _md().replace("### [ ] BUG-001-S2", "### [x] BUG-001-S2")
    with pytest.raises(SolutionsParseError):
        parse_solutions_md(md)


def test_bad_risk_rejected():
    with pytest.raises(SolutionsParseError):
        parse_solutions_md(_md().replace("- Risk: medium", "- Risk: whatever"))
