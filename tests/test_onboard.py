"""`qap init <repo>`: detect the stack and write a qap.yaml that loads without edits."""

from __future__ import annotations

import json
import subprocess

import yaml

from qap.config import ProjectConfig
from qap.onboard import checklist, detect, render_yaml


def _repo(root, files: dict[str, str], remote: str | None = None):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(root)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", remote], check=True)
    return root


def test_vite_react_app_with_login_and_private_scope(tmp_path):
    repo = _repo(tmp_path / "quiz-app", {
        "package.json": json.dumps({"scripts": {"dev": "vite"},
                                    "dependencies": {"react": "19", "react-router-dom": "7", "@acme/ui": "1"},
                                    "devDependencies": {"vite": "8", "eslint": "9"}}),
        "package-lock.json": json.dumps({"packages": {"node_modules/@acme/ui": {
            "resolved": "https://npm.pkg.github.com/download/@acme/ui/1.0.0/abc"}}}),
        "eslint.config.js": "export default [];\n",
        "vite.config.js": "export default { server: { port: 3001, host: true } };\n",
        "src/main.jsx": "import Login from './pages/Login';\n"
                        "const r = <Routes><Route path=\"/\" element={<Home />} />"
                        "<Route path=\"/login\" element={<Login />} /></Routes>;\n",
        "src/pages/Login.jsx": "export default function Login() { return null; }\n",
    }, remote="git@github.com:acme/quiz-app.git")
    d = detect(repo)
    assert d.plugins == ["node", "web"] and d.web_app and d.framework == "React + Vite"
    assert d.base_url == "http://localhost:3001" and d.login_path == "/login"
    assert d.base_branch == "trunk" and d.github_repo == "acme/quiz-app" and d.linter == "eslint"
    assert d.npm_registries == {"@acme": "https://npm.pkg.github.com/"}
    text = render_yaml(d)
    (repo / "qap.yaml").write_text(text)
    cfg = ProjectConfig.load(repo / "qap.yaml")  # the written file must load as-is
    assert cfg.plugins == ["node", "web"] and cfg.web["login"]["user_env"] == "QUIZ_APP_TEST_USER"
    kinds = [s["type"] for s in cfg.bug_sources]
    assert kinds == ["crawl", "security", "lint"]
    assert cfg.node["registries"] == {"@acme": "https://npm.pkg.github.com/"}
    assert cfg.forge.type == "github" and cfg.forge.repo == "acme/quiz-app"
    missing = [line for ok, line in checklist(d, env={"LLM_MODEL": "openai/x"}) if not ok]
    assert any("QUIZ_APP_TEST_USER" in m for m in missing) and any("QAP_NPM_TOKEN" in m for m in missing)
    assert not any("LLM_MODEL" in m for m in missing)


def test_python_library_without_remote(tmp_path):
    repo = _repo(tmp_path / "money", {
        "pyproject.toml": "[project]\nname = 'money'\n[project.optional-dependencies]\ntest = ['pytest']\n"
                          "[tool.ruff]\nline-length = 100\n",
        "money/__init__.py": "def split(a, n):\n    return [a // n] * n\n",
    })
    d = detect(repo)
    assert d.plugins == ["python"] and not d.web_app and d.base_url is None
    assert d.python_install == "pip install -e '.[test]'" and d.linter == "ruff"
    data = yaml.safe_load(render_yaml(d))
    assert data["forge"] == {"type": "local", "remote": "../qap-remotes/money.git"}
    assert [s["type"] for s in data["bug_sources"]] == ["security", "lint"]
    assert "web" not in data


def test_python_backend_with_tooling_package_json(tmp_path):
    """A package.json that only holds tooling (no UI framework) doesn't make Python secondary."""
    repo = _repo(tmp_path / "api", {
        "requirements.txt": "fastapi\n", "requirements-dev.txt": "pytest\n",
        "package.json": json.dumps({"devDependencies": {"prettier": "3"}}),
    })
    d = detect(repo)
    assert d.plugins == ["python", "node"] and not d.web_app
    assert d.python_install == "pip install -r requirements.txt && pip install -r requirements-dev.txt"
