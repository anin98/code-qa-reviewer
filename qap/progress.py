"""Live progress for a run: what qap is doing right now.

Two calls, usable from anywhere inside a graph node (LLM client, sandbox, plugins):

    progress.step("Found 18 features")      # a line in the log
    progress.doing("Asking the LLM: features")  # the spinner text / "now doing" in the UI

Events go to the run's event log in Postgres (the review UI polls it) and, when the CLI
turned the console on, to the terminal with a spinner and elapsed time.
"""

from __future__ import annotations

import contextvars
import sys
import threading
import time
from typing import Any, Callable

# (run_id, sink(run_id, kind, message)) for the node currently executing in this thread.
_current: contextvars.ContextVar[tuple[str, Callable[[str, str, str], None] | None] | None] = \
    contextvars.ContextVar("qap_progress", default=None)


def bind(run_id: str, sink: Callable[[str, str, str], None] | None) -> contextvars.Token:
    return _current.set((run_id, sink))


def unbind(token: contextvars.Token) -> None:
    _current.reset(token)


_doing: contextvars.ContextVar[str] = contextvars.ContextVar("qap_doing", default="")
_doing_saved: dict[str, tuple[float, str]] = {}  # run_id -> (when, base text) of the last stored "doing"


def _emit(kind: str, message: str) -> None:
    cur = _current.get()
    if cur and cur[1]:
        # "doing" updates can come every second (streamed LLM replies): store at most one per 5 s.
        now = time.monotonic()
        base = message.split(" · receiving")[0]
        when, last = _doing_saved.get(cur[0], (0.0, ""))
        if kind == "step" or base != last or now - when > 5:
            if kind == "doing":
                _doing_saved[cur[0]] = (now, base)
            try:
                cur[1](cur[0], kind, message)
            except Exception:  # progress must never break the pipeline
                pass
    _console.show(kind, message)


def step(message: str) -> None:
    _emit("step", message)


def doing(message: str) -> None:
    if " · receiving" not in message:
        _doing.set(message)
    _emit("doing", message)


def current_doing() -> str:
    return _doing.get() or "Waiting for the LLM"


def started(run_id: str, run_dir: Any, settings: Any = None) -> None:
    """Announce a new run on the terminal before any work starts."""
    if not _console.enabled:
        return
    import os

    ui = os.environ.get("QAP_UI_URL", "http://127.0.0.1:8000").rstrip("/")
    model = getattr(settings, "llm_model", "")
    with _console.lock:
        _console._clear()
        sys.stderr.write(f"Run {run_id}\n  Output folder: {run_dir}\n  LLM: {model}\n"
                         f"  Live view: run `uv run qap serve` and open {ui}/#/runs/{run_id}\n"
                         f"  Ctrl+C stops the run.\n\n")
        sys.stderr.flush()


def fmt_secs(s: float) -> str:
    s = int(s)
    return f"{s // 60}:{s % 60:02d}"


class _Console:
    """Terminal output: one line per step, a spinner line for the current activity."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self) -> None:
        self.enabled = False
        self.t0 = time.monotonic()
        self.text = ""
        self.since = time.monotonic()
        self.lock = threading.Lock()
        self.tty = False
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        self.enabled = True
        self.t0 = time.monotonic()
        self.tty = sys.stderr.isatty()
        if self.tty and not self._thread:
            self._stop.clear()
            self._thread = threading.Thread(target=self._spin, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
            self._thread = None
        with self.lock:
            self._clear()
            self.text = ""

    def _clear(self) -> None:
        if self.tty:
            sys.stderr.write("\r\033[K")

    def show(self, kind: str, message: str) -> None:
        if not self.enabled:
            return
        with self.lock:
            self.text, self.since = message, time.monotonic()
            if kind == "step" or not self.tty:
                self._clear()
                sys.stderr.write(f"  [{fmt_secs(time.monotonic() - self.t0)}] {message}\n")
                sys.stderr.flush()

    def _spin(self) -> None:
        i = 0
        while not self._stop.wait(0.15):
            with self.lock:
                if self.text:
                    frame = self.FRAMES[i % len(self.FRAMES)]
                    line = f"  {frame} {self.text} · {fmt_secs(time.monotonic() - self.since)}"
                    sys.stderr.write("\r\033[K" + line[:200])
                    sys.stderr.flush()
            i += 1


_console = _Console()


def console_on() -> None:
    _console.start()


def console_off() -> None:
    _console.stop()


STAGE_LABELS: dict[str, str] = {
    "features": "Stage 1–2 · Reading the code and listing features",
    "hypotheses": "Stage 3 · Guessing where bugs might be",
    "testing": "Stage 4 · Writing tests and running them in Docker",
    "reports": "Stage 5–6 · Reproducing bug reports",
    "apply_g3": "Applying your G3 decisions",
    "validate": "Stage 7 · Re-running failing tests to confirm they fail every time",
    "vlob": "Stage 8 · Updating the verified bug list",
    "solutions": "Stage 9 · Proposing fixes",
    "spec": "Stage 10 · Writing the fix spec",
    "execute": "Stage 11 · Coding agent writes the fix in Docker",
    "finalize": "Finishing the run",
}


def tracked(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a graph node: bind progress to its run and announce the stage."""
    from langgraph.runtime import Runtime

    from qap.graph.deps import Deps
    from qap.graph.state import PipelineState

    label = STAGE_LABELS.get(name)

    def node(state: PipelineState, runtime: Runtime[Deps]) -> dict:
        store = getattr(runtime.context, "store", None)
        token = bind(state.get("run_id", ""), getattr(store, "add_event", None))
        try:
            if label:
                step(f"▶ {label}")
            t = time.monotonic()
            out = fn(state, runtime)
            if label:
                step(f"✓ {label.split(' · ')[-1]} ({fmt_secs(time.monotonic() - t)})")
            return out
        finally:
            unbind(token)

    node.__name__ = getattr(fn, "__name__", name)
    return node
