# syntax=docker/dockerfile:1
# WEAVE control plane: console, orchestrator and agents, one instance per user.
# Agent-written code never runs in this image: checks and tests run in the sandbox (sandbox/Dockerfile locally,
# a gVisor sandbox pod on Kubernetes). With neither available, checks fail closed.
#
# Build one of the two images:
#   docker build -t weave:dev .                      # model via ANTHROPIC_API_KEY (anthropic backend)
#   docker build --target cli -t weave:dev-cli .     # model via Claude Code + CLAUDE_CODE_OAUTH_TOKEN (see cli stage)
#
# 1. Create the repo each cell works on, in the SAME volume the console will use. cells.toml's demo cell expects
#    /data/repos/k8s-restore; without it every change escalates with "repository folder not found".
#   docker run --rm -v weave-data:/data -v weave-keys:/keys weave:dev demo-init
# 2. Start the console, then open the one-time login link from `docker logs weave`:
#   docker run -d --name weave -p 8765:8765 -v weave-data:/data -v weave-keys:/keys -e ANTHROPIC_API_KEY weave:dev
#   docker run -d --name weave -p 8765:8765 -v weave-data:/data -v weave-keys:/keys -e CLAUDE_CODE_OAUTH_TOKEN weave:dev-cli
# Pass credentials by name (-e VAR) from your shell's environment; never type them into the command or the image.
#
# Mounts: /data = WEAVE_HOME (database, worktrees, repos, knowledge index); /keys = audit HMAC key and head anchor,
# kept on a separate mount so a copy of /data cannot forge the audit chain. The models are baked in, offline.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---- build: dependencies into /opt/venv, then the embedding + rerank models into /opt/weave/models ------------
FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY weave ./weave
COPY policy.toml cells.toml ./
# The one networked step: fetch-models is the only command WEAVE lets download anything. Throwaway home and keys.
RUN WEAVE_HOME=/tmp/weave-build WEAVE_KEYS=/tmp/weave-build-keys WEAVE_MODELS=/opt/weave/models \
    /opt/venv/bin/python -m weave fetch-models \
 && rm -rf /tmp/weave-build /tmp/weave-build-keys
# kubectl: the Kubernetes sandbox (cells with sandbox = "k8s") starts check pods with it. Checksum-verified.
ARG KUBECTL_VERSION=v1.37.3
ARG TARGETARCH=amd64
RUN /opt/venv/bin/python -c "import hashlib, sys, urllib.request as u; \
base = 'https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl'; \
data = u.urlopen(base).read(); want = u.urlopen(base + '.sha256').read().decode().split()[0]; \
got = hashlib.sha256(data).hexdigest(); \
sys.exit('kubectl checksum mismatch') if got != want else open('/usr/local/bin/kubectl', 'wb').write(data)" \
 && chmod 755 /usr/local/bin/kubectl && /usr/local/bin/kubectl version --client

# ---- runtime ------------------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# git: worktrees, commits and merges. tini: PID 1 that forwards signals and reaps git child processes.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tini \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home --home-dir /home/weave --shell /usr/sbin/nologin weave \
 && mkdir -p /data /keys \
 && chown 10001:10001 /data /keys \
 && chmod 700 /keys
COPY --from=build /opt/venv /opt/venv
COPY --from=build --chown=10001:10001 /opt/weave/models /opt/weave/models
COPY --from=build /usr/local/bin/kubectl /usr/local/bin/kubectl
WORKDIR /app
COPY policy.toml cells.toml ./
COPY demo ./demo
COPY weave ./weave

# WEAVE_BACKEND=anthropic: the claude-cli backend needs a developer's local Claude Code login, which no container has.
# Pass ANTHROPIC_API_KEY at run time. Never bake it in.
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WEAVE_HOME=/data \
    WEAVE_KEYS=/keys \
    WEAVE_MODELS=/opt/weave/models \
    WEAVE_BIND=0.0.0.0 \
    WEAVE_BACKEND=anthropic

USER 10001
EXPOSE 8765
VOLUME ["/data", "/keys"]
# The console answers only on 127.0.0.1/localhost (plus WEAVE_ALLOWED_HOSTS) and needs a session cookie, so an HTTP
# probe would see 400/403. A TCP connect is enough to know uvicorn is up.
HEALTHCHECK --interval=30s --timeout=3s --start-period=60s \
    CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 8765), 2).close()"]
ENTRYPOINT ["tini", "--", "python", "-m", "weave"]
CMD ["web"]

# ---- cli: the same image plus Claude Code, for one developer without an API key ------------------------------
#   docker build --target cli -t weave:dev-cli .
#   claude setup-token        (on your machine, once) then pass it: -e CLAUDE_CODE_OAUTH_TOKEN
# Uses WEAVE's claude-cli backend: `claude -p` with every tool disabled, in an empty temp directory.
# A subscription token is personal: for your own dev use, never for a shared or multi-user deployment.
FROM runtime AS cli
ARG CLAUDE_CODE_VERSION=2.1.334
USER root
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
USER 10001
RUN curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_CODE_VERSION} \
 && /home/weave/.local/bin/claude --version
ENV PATH=/home/weave/.local/bin:$PATH \
    WEAVE_BACKEND=claude-cli \
    DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1

# The default build (no --target) stays the plain image above.
FROM runtime
