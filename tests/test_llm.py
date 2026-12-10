import pytest

from qap.llm import LLMValidationError
from qap.models import SolutionProposal
from tests.fakes.llm import FakeLLM

GOOD = {"options": [{"approach": "x", "files_touched": ["a.py"], "risk": "low", "tradeoffs": "t"}]}
VARS = {"project": "p", "bug": {"id": "BUG-1", "title": "t", "severity": "low", "description": "",
                                "root_cause_guess": "", "evidence": {"test_command": "c", "test_path": "p",
                                                                     "failure_output": "f"}},
        "test_source": "", "sources": {}}


def test_retries_until_valid_and_logs_each_attempt():
    log = []
    llm = FakeLLM({"solutions": [{"responses": ["not json", {"options": []}, GOOD]}]}, log_sink=lambda **r: log.append(r))
    out = llm.structured("solutions", VARS, SolutionProposal, run_id="r", stage="09")
    assert out.options[0].approach == "x"
    assert [r["ok"] for r in log] == [False, False, True]
    assert all(r["prompt_version"] == "1" and r["run_id"] == "r" for r in log)
    assert llm.last_call_tokens > 0


def test_gives_up_after_max_retries():
    llm = FakeLLM({"solutions": [{"response": "nope"}]})
    with pytest.raises(LLMValidationError):
        llm.structured("solutions", VARS, SolutionProposal, max_retries=2)
    assert len(llm.calls) == 2


def test_fenced_json_accepted():
    import json

    llm = FakeLLM({"solutions": [{"response": "Here:\n```json\n" + json.dumps(GOOD) + "\n```"}]})
    assert llm.structured("solutions", VARS, SolutionProposal).options[0].risk == "low"
