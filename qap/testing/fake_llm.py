"""Recorded-response LLM for unit tests and offline e2e runs (never for real runs).

Recording file (JSON):
    {"<prompt_name>": [{"match": "BUG-001", "response": {...} | "raw text"}, ...]}
The first entry whose `match` substring occurs in the rendered user prompt wins
(no `match` = matches anything). An entry may list several `responses` that are
returned in turn, to exercise the validation-retry path.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from qap.llm import Completion, LogSink, StructuredLLM


class FakeLLM(StructuredLLM):
    model = "fake/recorded"

    def __init__(self, recordings: dict[str, list[dict[str, Any]]], log_sink: LogSink | None = None):
        super().__init__(log_sink)
        self.recordings = recordings
        self.calls: list[list[dict[str, str]]] = []
        self._cursor: dict[int, int] = {}
        self._current_prompt: str | None = None

    @classmethod
    def from_file(cls, path: str | Path, log_sink: LogSink | None = None) -> "FakeLLM":
        return cls(json.loads(Path(path).read_text()), log_sink=log_sink)

    def structured(self, prompt_name, variables, schema, **kw):  # type: ignore[override]
        self._current_prompt = prompt_name
        return super().structured(prompt_name, variables, schema, **kw)

    def complete(self, messages: list[dict[str, str]]) -> Completion:
        self.calls.append(messages)
        user = messages[1]["content"]
        for entry in self.recordings.get(self._current_prompt or "", []):
            if entry.get("match") and entry["match"] not in user:
                continue
            if "responses" in entry:
                i = self._cursor.get(id(entry), 0)
                self._cursor[id(entry)] = i + 1
                resp = entry["responses"][min(i, len(entry["responses"]) - 1)]
            else:
                resp = entry["response"]
            text = resp if isinstance(resp, str) else json.dumps(resp)
            return Completion(text=text, prompt_tokens=len(user) // 4, completion_tokens=len(text) // 4)
        raise LookupError(f"FakeLLM: no recording for prompt {self._current_prompt!r}")
