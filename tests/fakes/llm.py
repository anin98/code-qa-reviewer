"""Fake LLM used by unit tests (spec §11). Implementation lives in qap.testing so
the CLI can load it in subprocess-based e2e tests via QAP_LLM_FAKE."""

from qap.testing.fake_llm import FakeLLM

__all__ = ["FakeLLM"]
