"""Git workspace management for stage 11 (and for import-time verification).

All git writes happen here, on the host, in a private clone under the run
directory. The pipeline never touches the user's own checkout. Pushing is
restricted to `qap/` branches, never forced, never to the base branch.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

BOT_NAME = "qap-bot"
BOT_EMAIL = "qap-bot@users.noreply.local"


class GitError(RuntimeError):
    pass


class PushRefused(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", *args],
        capture_output=True, text=True,
    )
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed:\n{p.stdout}{p.stderr}")
    return p.stdout.strip()


def clone(source: str | Path, dest: Path, base_branch: str) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(
        ["git", "clone", "--quiet", "--branch", base_branch, str(source), str(dest)],
        capture_output=True, text=True,
    )
    if p.returncode != 0:
        raise GitError(f"git clone failed:\n{p.stderr}")
    # Sandbox setup may symlink dependencies into the workspace; never commit them.
    with open(dest / ".git" / "info" / "exclude", "a") as f:
        f.write("\n/node_modules\n__pycache__/\n.pytest_cache/\n/test-results/\n/playwright-report/\n")
    return dest


def copy_tree_snapshot(repo: Path, dest: Path) -> Path:
    """Copy the committed tree of `repo` (HEAD) to dest, without .git. Used for verification runs."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", "HEAD"], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    return dest


def write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = (root / rel).resolve()
        if not str(p).startswith(str(root.resolve())):
            raise ValueError(f"refusing to write outside workspace: {rel}")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def commit_all(repo: Path, message: str) -> str | None:
    git(repo, "add", "-A")
    if not git(repo, "status", "--porcelain"):
        return None
    git(repo, "commit", "--quiet", "--no-verify", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def remote_branch_exists(remote: str, branch: str) -> bool:
    p = subprocess.run(["git", "ls-remote", "--heads", remote, branch], capture_output=True, text=True)
    return bool(p.stdout.strip())


def safe_push(repo: Path, remote: str, branch: str, base_branch: str) -> None:
    """Push `branch` to `remote`. Refuses anything but a fresh qap/ branch."""
    if branch == base_branch or not branch.startswith("qap/"):
        raise PushRefused(f"refusing to push {branch!r} (base is {base_branch!r}; only qap/* branches)")
    # No --force, no +refspec: a non-fast-forward is rejected by git itself.
    git(repo, "push", "--quiet", remote, f"refs/heads/{branch}:refs/heads/{branch}")


TEST_PATH_RE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|[^/]*\.(spec|test)\.[jt]sx?$)")
ASSERTION_RE = re.compile(r"\b(assert\w*|expect\s*\(|pytest\.raises|self\.assert\w+|should\.)")


def assertion_changes(repo: Path, base_ref: str, protected: list[str]) -> list[str]:
    """Flag diffs that remove/modify assertions in tests that existed at base_ref,
    and any change at all to the protected (reproduction) test files."""
    flags: list[str] = []
    changed = [f for f in git(repo, "diff", "--name-only", f"{base_ref}..HEAD").splitlines() if f]
    for path in changed:
        if path in protected:
            flags.append(f"reproduction test `{path}` was modified")
            continue
        if not TEST_PATH_RE.search(path):
            continue
        existed = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{base_ref}:{path}"],
                                 capture_output=True).returncode == 0
        if not existed:
            continue
        diff = git(repo, "diff", "-U0", f"{base_ref}..HEAD", "--", path)
        removed = [ln[1:].strip() for ln in diff.splitlines()
                   if ln.startswith("-") and not ln.startswith("---") and ASSERTION_RE.search(ln)]
        if removed:
            flags.append(f"existing test `{path}` had assertions removed/changed: " + "; ".join(removed[:5]))
    return flags
