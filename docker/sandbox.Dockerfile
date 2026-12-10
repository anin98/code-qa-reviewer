# Sandbox for generated tests and coding agents.
# No host credentials are baked in; qap passes only an explicit allow-list of env vars.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git curl ca-certificates nodejs npm ripgrep \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pytest hypothesis httpx

# Security scanners for the `security` bug source (decision #55).
# Semgrep rules are downloaded at build time so scans run offline (--network none).
RUN pip install --no-cache-dir semgrep \
 && mkdir -p /opt/semgrep \
 && (curl -fsSL https://semgrep.dev/c/p/default -o /opt/semgrep/default.yml || echo "semgrep rules not downloaded; scans will fetch them")
ARG TARGETARCH
ARG GITLEAKS_VERSION=8.21.2
RUN arch=$([ "$TARGETARCH" = "arm64" ] && echo arm64 || echo x64) \
 && curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${arch}.tar.gz" \
    | tar -xz -C /usr/local/bin gitleaks \
 && gitleaks version
RUN npm install -g @anthropic-ai/claude-code && npm cache clean --force

RUN useradd --create-home --uid 1000 qap
USER qap
WORKDIR /workspace
ENV PYTHONDONTWRITEBYTECODE=1 \
    IS_SANDBOX=1 \
    DISABLE_AUTOUPDATER=1
