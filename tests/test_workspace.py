import subprocess

import pytest

from qap.workspace import PushRefused, assertion_changes, commit_all, git, safe_push


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    (r / "tests").mkdir(parents=True)
    (r / "tests" / "test_x.py").write_text("def test_a():\n    assert f(1) == 2\n    assert f(2) == 3\n")
    (r / "tests" / "test_repro.py").write_text("def test_r():\n    assert g() == 1\n")
    (r / "src.py").write_text("x = 1\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    commit_all(r, "base")
    return r


def test_flags_removed_assertion_and_repro_edit(repo):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "tests" / "test_x.py").write_text("def test_a():\n    assert f(1) == 2\n")
    (repo / "tests" / "test_repro.py").write_text("def test_r():\n    assert True\n")
    commit_all(repo, "agent")
    flags = assertion_changes(repo, base, protected=["tests/test_repro.py"])
    assert any("test_repro.py" in f for f in flags)
    assert any("test_x.py" in f and "f(2) == 3" in f for f in flags)


def test_source_only_change_not_flagged(repo):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "src.py").write_text("x = 2\n")
    (repo / "tests" / "test_new.py").write_text("def test_n():\n    assert 1\n")
    commit_all(repo, "fix")
    assert assertion_changes(repo, base, protected=["tests/test_repro.py"]) == []


@pytest.mark.parametrize("branch", ["main", "feature/x"])
def test_safe_push_refuses_non_qap_or_base(repo, tmp_path, branch):
    with pytest.raises(PushRefused):
        safe_push(repo, str(tmp_path / "nowhere.git"), branch, "main")


def test_safe_push_never_forces(repo, tmp_path):
    remote = tmp_path / "o.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "checkout", "-q", "-b", "qap/BUG-001")
    safe_push(repo, str(remote), "qap/BUG-001", "main")
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")  # diverge from what was pushed
    from qap.workspace import GitError

    with pytest.raises(GitError):
        safe_push(repo, str(remote), "qap/BUG-001", "main")
