from __future__ import annotations

from qap.config import ProjectConfig, Settings


def build_forge(project: ProjectConfig, settings: Settings):
    if project.forge.type == "local":
        from qap.forge.local import LocalForge

        if not project.forge.remote:
            raise ValueError("forge.type=local needs forge.remote (path to a bare repo)")
        return LocalForge(project.forge.remote)
    from qap.forge.github import GitHubForge, repo_from_origin

    repo = project.forge.repo or repo_from_origin(project.repo_path)
    return GitHubForge(repo, settings.github_token or "")
