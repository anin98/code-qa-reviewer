"""Failure signatures for dedupe (spec Phase 2 (b)): normalised failure lines + test targets."""

from __future__ import annotations

import hashlib
import re

_ERR_LINE = re.compile(r"^\s*(E\s+.*|.*(Error|Exception):.*|\s*Expected.*|\s*Received.*|.*AssertionError.*)$")
_NOISE = [
    (re.compile(r"0x[0-9a-f]+"), "0xADDR"),
    (re.compile(r"(/[\w.@-]+)+/"), "/"),  # absolute dirs
    (re.compile(r"\b\d+(\.\d+)?\s*m?s\b"), "Tms"),  # timings
    (re.compile(r":\d+(:\d+)?"), ":L"),  # line/col numbers
    (re.compile(r"\s+"), " "),
]


def normalise(output: str, max_lines: int = 12) -> str:
    lines = [ln for ln in output.splitlines() if _ERR_LINE.match(ln)][:max_lines]
    text = "\n".join(lines)
    for rx, rep in _NOISE:
        text = rx.sub(rep, text)
    return text.strip()


def test_targets(test_content: str, known_symbols: set[str]) -> list[str]:
    """Names of code-under-test symbols the test calls/imports."""
    idents = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", test_content))
    return sorted(idents & known_symbols)


def signature(output: str, test_content: str, known_symbols: set[str]) -> str:
    norm = normalise(output)
    if not norm:
        return ""
    targets = ",".join(test_targets(test_content, known_symbols))
    return hashlib.sha256(f"{targets}\n{norm}".encode()).hexdigest()[:16]
