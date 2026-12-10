"""LLM access. Every call goes through LiteLLM; nothing here names a provider.

`StructuredLLM.structured()` renders a versioned prompt from qap/prompts/, asks
for JSON matching a Pydantic model, validates it, and retries with the
validation error up to `max_retries` times. Every attempt is logged (prompt
version, model, tokens, latency) through `log_sink`.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TypeVar

import jinja2
import yaml
from pydantic import BaseModel, ValidationError

from qap import progress

PROMPTS_DIR = Path(__file__).parent / "prompts"
T = TypeVar("T", bound=BaseModel)


class LLMValidationError(RuntimeError):
    """The model never produced output that validated within the retry budget."""


@dataclass
class Prompt:
    name: str
    version: str
    system: str
    user_template: str

    @classmethod
    def load(cls, name: str) -> "Prompt":
        text = (PROMPTS_DIR / f"{name}.md").read_text()
        meta: dict[str, Any] = {}
        if text.startswith("---"):
            _, fm, text = text.split("---", 2)
            meta = yaml.safe_load(fm) or {}
        system, _, user = text.partition("<!-- user -->")
        return cls(name=name, version=str(meta.get("version", "0")), system=system.strip(), user_template=user.strip())

    def render(self, variables: dict[str, Any]) -> str:
        env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
        return env.from_string(self.user_template).render(**variables)

    def render_system(self, variables: dict[str, Any]) -> str:
        """The system part may use the same variables (e.g. an optional item limit)."""
        if "{{" not in self.system and "{%" not in self.system:
            return self.system
        return jinja2.Environment(undefined=jinja2.Undefined).from_string(self.system).render(**variables)


@dataclass
class Completion:
    text: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


LogSink = Callable[..., None]


def extract_json(text: str) -> Any:
    """Pull the first JSON object out of a model response (tolerates ``` fences / prose)."""
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        return json.loads(fence.group(1))
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in response")
    return json.loads(text[start : end + 1])


class StructuredLLM:
    model: str = "unknown"

    def __init__(self, log_sink: LogSink | None = None):
        self.log_sink = log_sink
        self.last_call_tokens = 0  # prompt+completion tokens across all retries of the last structured() call

    # Subclasses implement the raw call.
    def complete(self, messages: list[dict[str, str]]) -> Completion:  # pragma: no cover
        raise NotImplementedError

    def structured(
        self,
        prompt_name: str,
        variables: dict[str, Any],
        schema: type[T],
        *,
        run_id: str | None = None,
        stage: str | None = None,
        max_retries: int = 3,
    ) -> T:
        prompt = Prompt.load(prompt_name)
        schema_json = json.dumps(schema.model_json_schema(), indent=2)
        system = (
            f"{prompt.render_system(variables)}\n\nRespond with a single JSON object that validates against this JSON Schema. "
            f"No prose outside the JSON.\n\n{schema_json}"
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt.render(variables)}]
        last_error = ""
        self.last_call_tokens = 0
        for attempt in range(1, max_retries + 1):
            t0 = time.monotonic()
            err: str | None = None
            comp: Completion | None = None
            progress.doing(f"Waiting for the LLM ({self.model}): {prompt_name}"
                           + (f", retry {attempt}" if attempt > 1 else ""))
            try:
                comp = self.complete(messages)
                self.last_call_tokens += (comp.prompt_tokens or 0) + (comp.completion_tokens or 0)
                result = schema.model_validate(extract_json(comp.text))
                return result
            except (ValidationError, ValueError, json.JSONDecodeError) as e:
                err = f"{type(e).__name__}: {e}"
                last_error = err
                messages = messages + [
                    {"role": "assistant", "content": comp.text if comp else ""},
                    {"role": "user", "content": f"That output was invalid ({err}). Return corrected JSON only."},
                ]
            except Exception as e:  # provider/network errors: log, then re-raise
                err = f"{type(e).__name__}: {e}"
                raise
            finally:
                self._log(prompt, comp, t0, err, run_id, stage)
        raise LLMValidationError(f"{prompt_name}: no valid output after {max_retries} attempts; last error: {last_error}")

    def _log(self, prompt: Prompt, comp: Completion | None, t0: float, err: str | None,
             run_id: str | None, stage: str | None) -> None:
        secs = time.monotonic() - t0
        toks = f", {(comp.prompt_tokens or 0) + (comp.completion_tokens or 0):,} tokens" if comp else ""
        progress.step(f"  LLM {prompt.name}: {'ok' if err is None else 'failed: ' + err[:160]} ({secs:.1f}s{toks})")
        if not self.log_sink:
            return
        try:
            self.log_sink(
                run_id=run_id, stage=stage, prompt_name=prompt.name, prompt_version=prompt.version,
                model=self.model,
                prompt_tokens=comp.prompt_tokens if comp else None,
                completion_tokens=comp.completion_tokens if comp else None,
                latency_ms=int((time.monotonic() - t0) * 1000), ok=err is None, error=err,
            )
        except Exception:  # logging must never break the pipeline
            pass


class LiteLLMClient(StructuredLLM):
    def __init__(self, model: str, base_url: str | None = None, api_key: str | None = None,
                 log_sink: LogSink | None = None, temperature: float | None = None):
        super().__init__(log_sink)
        self.model = model
        self.base_url = base_url
        self.api_key = api_key
        # None = don't send it: some models (e.g. newer Claude) accept only their default.
        self.temperature = temperature

    def complete(self, messages: list[dict[str, str]]) -> Completion:
        import litellm

        kwargs: dict[str, Any] = {"model": self.model, "messages": messages, "drop_params": True}
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        if self.base_url:
            kwargs["api_base"] = self.base_url
        if self.api_key:
            kwargs["api_key"] = self.api_key
        # Stream: proxies such as Cloudflare drop a request whose first byte takes > ~100 s (HTTP 524);
        # a stream sends bytes as soon as the model starts. It also lets us show tokens arriving.
        kwargs.update(stream=True, stream_options={"include_usage": True},
                      timeout=float(os.environ.get("LLM_TIMEOUT_S") or 900), num_retries=1)
        status = progress.current_doing()
        parts: list[str] = []
        usage = None
        n = 0
        last = time.monotonic()
        for chunk in litellm.completion(**kwargs):
            usage = getattr(chunk, "usage", None) or usage
            for ch in getattr(chunk, "choices", None) or []:
                delta = getattr(ch, "delta", None)
                piece = getattr(delta, "content", None) if delta else None
                if piece:
                    parts.append(piece)
                    n += 1
            if time.monotonic() - last > 1.5:
                last = time.monotonic()
                progress.doing(f"{status} · receiving, {n} chunks so far")
        return Completion(
            text="".join(parts),
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
        )


def build_llm(settings: Any, log_sink: LogSink | None = None) -> StructuredLLM:
    """Real LiteLLM client, or recorded responses when QAP_LLM_FAKE points at a file."""
    if settings.llm_fake_path:
        from qap.testing.fake_llm import FakeLLM

        return FakeLLM.from_file(settings.llm_fake_path, log_sink=log_sink)
    temp = os.environ.get("LLM_TEMPERATURE") or None  # optional; unset = model default
    return LiteLLMClient(settings.llm_model, settings.llm_base_url, settings.llm_api_key, log_sink=log_sink,
                         temperature=float(temp) if temp else None)
