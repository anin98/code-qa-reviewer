# Sandbox for generated tests and coding agents.
# No host credentials are baked in; qap passes only an explicit allow-list of env vars.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git curl ca-certificates nodejs npm ripgrep \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pytest hypothesis httpx
RUN npm install -g @anthropic-ai/claude-code && npm cache clean --force

RUN useradd --create-home --uid 1000 qap
USER qap
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 \
    IS_SANDBOX=1 \
    DISABLE_AUTOUPDATER=1
