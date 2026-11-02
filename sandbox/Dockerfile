# Sandbox for WEAVE checks and the Test agent: runs agent-written code with no network, no host access
# except the change's worktree (mounted at /work), as an unprivileged user.
FROM python:3.12-slim
RUN pip install --no-cache-dir pytest==9.2.0 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin weave
USER 10001
WORKDIR /work
