# Sandbox for the `web` plugin: Playwright + Chromium, python3 (for static fixture servers), git.
# Version of @playwright/test MUST match the base image tag.
FROM mcr.microsoft.com/playwright:v1.65.2-noble

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# @playwright/test lives in /opt/pw; per-run setup symlinks it into /workspace/node_modules
# (or, for repos with their own deps, into /deps/node_modules) so ESM/TS specs resolve it.
RUN mkdir -p /opt/pw && cd /opt/pw && npm init -y >/dev/null \
 && npm install --no-audit --no-fund @playwright/test@1.65.2 \
 && npm cache clean --force

# Page checks for the crawler and web tests (decision #54): axe-core (accessibility, contrast)
# and Lighthouse (speed, best practices), driven through Playwright's own Chromium.
RUN cd /opt/pw && npm install --no-audit --no-fund axe-core lighthouse && npm cache clean --force

# Claude Code for the experimental Playwright Test Agents path.
RUN npm install -g @anthropic-ai/claude-code && npm cache clean --force

# Non-root user `qap` (uid 1000 if free; the base image's pwuser may already own 1000).
RUN (id -u qap >/dev/null 2>&1) || (useradd --create-home --uid 1000 qap 2>/dev/null || useradd --create-home qap)
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    IS_SANDBOX=1 \
    DISABLE_AUTOUPDATER=1 \
    CI=1
USER qap
WORKDIR /workspace
