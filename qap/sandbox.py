"""Run commands inside throwaway Docker containers.

Guardrails (spec §10):
- Only the workspace directory is mounted. No host home, no docker socket, no SSH agent.
- The environment is empty apart from the explicit `env` allow-list a caller passes.
- Test runs get no network unless the project opts in; agent runs need network
  for the LLM API, and still receive no git credentials (git push happens on the host).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from qap import progress


@dataclass
class SandboxResult:
    exit_code: int
    output: str
    timed_out: bool = False


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def trim(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    head = limit // 4
    return text[:head] + f"\n... [{len(text) - limit} chars trimmed] ...\n" + text[-(limit - head):]


class Sandbox:
    def run(self, command: str, workdir: Path, *, env: dict[str, str] | None = None,
            network: bool = False, timeout_s: int = 600, mounts: dict[Path, str] | None = None,
            setup: str | None = None, image: str | None = None) -> SandboxResult:  # pragma: no cover
        raise NotImplementedError


@dataclass
class SandboxProfile:
    """What a plugin needs from the sandbox.

    prepare   runs once per dependency fingerprint as root, with the repo mounted read-only
              at /src; the container is then committed as a cached image. Use it to install
              dependencies (e.g. into /deps). Secrets are mounted as files only for this step,
              so they never end up in the image.
    setup     runs before every command inside /workspace (e.g. symlink /deps/node_modules,
              start the app under test).
    """

    base_image: str
    prepare: str | None = None
    key_files: list[str] = field(default_factory=list)  # repo files that fingerprint `prepare`
    setup: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    network: bool = False  # network for test runs
    prepare_network: bool = True
    secret_files: dict[str, str] = field(default_factory=dict)  # container path -> host env var


class DockerSandbox(Sandbox):
    def __init__(self, image: str):
        self.image = image

    def ensure_image(self, dockerfile_dir: Path | None = None) -> None:
        probe = subprocess.run(["docker", "image", "inspect", self.image], capture_output=True)
        if probe.returncode == 0:
            return
        if dockerfile_dir is None:
            dockerfile_dir = Path(__file__).resolve().parent.parent / "docker"
        subprocess.run(
            ["docker", "build", "-t", self.image, "-f", str(dockerfile_dir / "sandbox.Dockerfile"), str(dockerfile_dir)],
            check=True,
        )

    def image_exists(self, tag: str) -> bool:
        return subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0

    def prepare_image(self, profile: SandboxProfile, workdir: Path, key: str) -> str:
        """Build (once) and return the prepared image for this profile + dependency fingerprint."""
        if not profile.prepare:
            return profile.base_image
        h = hashlib.sha256((profile.base_image + "\0" + profile.prepare).encode())
        for rel in sorted(profile.key_files):
            f = Path(workdir) / rel
            h.update(rel.encode() + b"\0" + (f.read_bytes() if f.is_file() else b"-"))
        tag = f"qap-prep-{key}:{h.hexdigest()[:12]}"
        if self.image_exists(tag):
            return tag
        name = f"qap-prep-{uuid.uuid4().hex[:8]}"
        t_prep = time.monotonic()
        progress.doing(f"Installing the project's dependencies in Docker (first time only, can take minutes)")
        with tempfile.TemporaryDirectory(prefix="qap-secrets-") as sec:
            args = ["docker", "run", "--name", name, "--user", "root",
                    "--network", "bridge" if profile.prepare_network else "none",
                    "-v", f"{Path(workdir).resolve()}:/src:ro"]
            for i, (target, env_var) in enumerate(profile.secret_files.items()):
                if os.environ.get(env_var):
                    sf = Path(sec) / f"s{i}"
                    sf.write_text(os.environ[env_var])
                    args += ["-v", f"{sf}:{target}:ro"]
            args += [profile.base_image, "bash", "-lc", profile.prepare]
            p = subprocess.run(args, capture_output=True, text=True, timeout=3600)
        try:
            if p.returncode != 0:
                raise RuntimeError(f"sandbox prepare failed (exit {p.returncode}):\n{trim(p.stdout + p.stderr, 3000)}")
            subprocess.run(["docker", "commit", "--change", "USER qap", "--change", "WORKDIR /workspace",
                            name, tag], check=True, capture_output=True)
            progress.step(f"  Dependencies installed and cached as {tag} ({time.monotonic() - t_prep:.0f}s)")
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        return tag

    def run(self, command, workdir, *, env=None, network=False, timeout_s=600, mounts=None, setup=None,
            image=None):
        workdir = Path(workdir).resolve()
        args = [
            "docker", "run", "--rm", "-i",
            "--network", "bridge" if network else "none",
            *(["--add-host", "host.docker.internal:host-gateway"] if network else []),
            "--memory", "4g", "--pids-limit", "512",
            "--security-opt", "no-new-privileges",
            "-v", f"{workdir}:/workspace", "-w", "/workspace",
        ]
        for host, target in (mounts or {}).items():
            args += ["-v", f"{Path(host).resolve()}:{target}:ro"]
        for k, v in (env or {}).items():
            args += ["-e", f"{k}={v}"]
        script = f"{setup} && {command}" if setup else command
        progress.doing(f"Running in Docker: {command[:90]}")
        args += ["-e", "NO_COLOR=1", "-e", "FORCE_COLOR=0"]
        args += [image or self.image, "bash", "-lc", script]
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s)
            return SandboxResult(p.returncode, strip_ansi((p.stdout or "") + (p.stderr or "")))
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            return SandboxResult(124, out + f"\n[qap] timed out after {timeout_s}s", timed_out=True)


class LocalUnsafeSandbox(Sandbox):
    """Runs on the host. Only for the pipeline's own unit tests; refuses to start
    unless QAP_ALLOW_UNSAFE_LOCAL_SANDBOX=1."""

    def __init__(self) -> None:
        if os.environ.get("QAP_ALLOW_UNSAFE_LOCAL_SANDBOX") != "1":
            raise RuntimeError("LocalUnsafeSandbox is for unit tests only (set QAP_ALLOW_UNSAFE_LOCAL_SANDBOX=1)")

    def run(self, command, workdir, *, env=None, network=False, timeout_s=600, mounts=None, setup=None,
            image=None):
        script = f"{setup} && {command}" if setup else command
        for host, target in (mounts or {}).items():  # emulate read-only mounts by path rewrite
            script = script.replace(target.rstrip("/") + "/", str(Path(host).resolve()) + "/")
        base_env ={k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
        base_env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            p = subprocess.run(["bash", "-c", script], cwd=workdir, capture_output=True, text=True,
                               timeout=timeout_s, env={**base_env, **(env or {})})
            return SandboxResult(p.returncode, strip_ansi(p.stdout + p.stderr))
        except subprocess.TimeoutExpired:
            return SandboxResult(124, f"[qap] timed out after {timeout_s}s", timed_out=True)


class ProjectSandbox(Sandbox):
    """A sandbox bound to one plugin's profile: prepared image, per-run setup, env, network."""

    def __init__(self, inner: Sandbox, profile: SandboxProfile, key: str):
        self.inner = inner
        self.profile = profile
        self.key = key

    def run(self, command, workdir, *, env=None, network=False, timeout_s=600, mounts=None, setup=None,
            image=None):
        if isinstance(self.inner, DockerSandbox):
            image = image or self.inner.prepare_image(self.profile, Path(workdir), self.key)
        steps = [s for s in (self.profile.setup, setup) if s]
        return self.inner.run(command, workdir, env={**self.profile.env, **(env or {})},
                              network=network or self.profile.network, timeout_s=timeout_s, mounts=mounts,
                              setup=" && ".join(steps) or None, image=image)


def build_sandbox(image: str) -> Sandbox:
    if os.environ.get("QAP_SANDBOX") == "local-unsafe":
        return LocalUnsafeSandbox()
    return DockerSandbox(image)
