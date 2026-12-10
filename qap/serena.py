"""Optional: Serena (an MCP server backed by real language servers) adds "used by" links to the
entry points the feature extractor sees, so features follow how code is actually used, not
only which folder it sits in. Works for every language Serena supports.

qap.yaml:

    serena:
      enabled: true
      max_symbols: 400     # entry points to look up (each is one language-server query)
      timeout_s: 300       # total time budget; whatever is done by then is used

qap only calls Serena's read-only tools (find_referencing_symbols). Serena runs on a
temporary copy of the repo, because it writes a .serena/ folder into the project it opens.
Command: QAP_SERENA_CMD, default `uvx --from git+https://github.com/oraios/serena serena`.
If Serena can't start, qap carries on without it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from qap import progress

DEFAULT_CMD = "uvx --from git+https://github.com/oraios/serena serena"
READ_ONLY_TOOLS = {"find_referencing_symbols", "find_symbol", "get_symbols_overview"}


class SerenaError(RuntimeError):
    pass


class SerenaClient:
    """Minimal MCP stdio client (JSON-RPC, one message per line)."""

    def __init__(self, project_dir: Path, start_timeout_s: float = 180):
        cmd = shlex.split(os.environ.get("QAP_SERENA_CMD") or DEFAULT_CMD) + [
            "start-mcp-server", "--project", str(project_dir), "--transport", "stdio",
            "--agent-interface", "tools", "--enable-web-dashboard", "False", "--open-web-dashboard", "False",
            "--enable-gui-log-window", "False", "--log-level", "ERROR"]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         text=True, bufsize=1, cwd=str(project_dir))
        except FileNotFoundError as e:
            raise SerenaError(f"cannot start Serena ({cmd[0]} not found)") from e
        self.q: Queue = Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "qap", "version": "0.1"}}, timeout=start_timeout_s)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            line = line.strip()
            if line.startswith("{"):
                try:
                    self.q.put(json.loads(line))
                except ValueError:
                    pass
        self.q.put(None)

    def _send(self, msg: dict) -> None:
        if self.proc.poll() is not None:
            raise SerenaError("Serena exited")
        self.proc.stdin.write(json.dumps(msg) + "\n")  # type: ignore[union-attr]
        self.proc.stdin.flush()  # type: ignore[union-attr]

    def request(self, method: str, params: dict, timeout: float = 60) -> Any:
        self.next_id += 1
        rid = self.next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        end = time.monotonic() + timeout
        while True:
            try:
                msg = self.q.get(timeout=max(0.1, end - time.monotonic()))
            except Empty:
                raise SerenaError(f"{method}: no answer in {timeout:.0f}s") from None
            if msg is None:
                raise SerenaError("Serena exited")
            if msg.get("id") == rid:
                if "error" in msg:
                    raise SerenaError(f"{method}: {msg['error'].get('message', msg['error'])}")
                return msg.get("result")

    def call(self, tool: str, args: dict, timeout: float = 60) -> str:
        if tool not in READ_ONLY_TOOLS:
            raise SerenaError(f"qap only uses Serena's read-only tools, not {tool}")
        res = self.request("tools/call", {"name": tool, "arguments": args}, timeout=timeout) or {}
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise SerenaError(text[:300])
        return text

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def _files_in(text: str) -> list[str]:
    """Referencing files from Serena's answer (JSON with relative_path keys, or plain text)."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    found: list[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("relative_path", "file", "path") and isinstance(v, str):
                    found.append(v)
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    if isinstance(data, dict) and data and all(("/" in k or "." in k) for k in data):
        found = list(data)  # {"path/to/file": {kind: [symbols]}}
    elif data is not None:
        walk(data)
    else:
        found = re.findall(r"relative_path['\"]?\s*[:=]\s*['\"]([^'\"]+)", text)
    return list(dict.fromkeys(found))


def used_by(repo: Path, entry_points: list[Any], opts: dict[str, Any]) -> dict[tuple[str, str], list[str]]:
    """(file, name) -> other files that reference that entry point. Best effort, time-boxed."""
    from qap.workspace import copy_tree_snapshot

    limit = int(opts.get("max_symbols", 400))
    budget = float(opts.get("timeout_s", 300))
    out: dict[tuple[str, str], list[str]] = {}
    with tempfile.TemporaryDirectory(prefix="qap-serena-") as tmp:
        snap = copy_tree_snapshot(repo, Path(tmp) / "repo")
        progress.doing("Starting Serena (language server; first start can take a few minutes)")
        client = SerenaClient(snap)
        try:
            t0 = time.monotonic()
            eps = entry_points[:limit]
            for i, e in enumerate(eps, start=1):
                left = budget - (time.monotonic() - t0)
                if left <= 0:
                    progress.step(f"  Serena: time budget used up after {i - 1}/{len(eps)} symbols")
                    break
                if i % 10 == 1:
                    progress.doing(f"Serena: finding where code is used ({i}/{len(eps)})")
                name = e.name.split(".")[-1].split("/")[-1]
                try:
                    text = client.call("find_referencing_symbols", {"name_path": name, "relative_path": e.file},
                                       timeout=min(60, left))
                except SerenaError:
                    continue
                files = [f for f in _files_in(text) if f != e.file]
                files.sort(key=lambda f: bool(re.search(r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)\.", f)))
                if files:
                    out[(e.file, e.name)] = files
            progress.step(f"  Serena: usage links for {len(out)} of {len(eps)} entry points")
        finally:
            client.close()
    return out
