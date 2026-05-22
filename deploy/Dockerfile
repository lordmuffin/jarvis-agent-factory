# Jarvis Agent Factory — container image
#
# Multi-stage: build the venv with uv (frozen lockfile), then ship a slim
# runtime that bundles claude-code CLI + rsync + busybox cron.

FROM python:3.12-slim AS build

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -LsSf https://astral.sh/uv/install.sh | sh \
    && mv /root/.local/bin/uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY src/ ./src/
COPY README.md ./
RUN uv sync --frozen --no-dev

# ---------------------------------------------------------------------------

FROM python:3.12-slim AS runtime

ENV PATH=/app/.venv/bin:/usr/local/bin:$PATH \
    JAF_DATA_DIR=/data/state \
    JAF_AGENTS_DIR=/data/agents \
    JAF_VAULT_MASTER=/vault-master \
    JAF_REGISTRY_PATH=/data/state/agents.toml \
    PYTHONUNBUFFERED=1

# rsync for vaultsync, busybox-tools for cron, curl/jq for the claude-code
# installer, tini as PID 1.
RUN apt-get update && apt-get install -y --no-install-recommends \
        rsync busybox-static curl ca-certificates jq tini \
    && rm -rf /var/lib/apt/lists/* \
    && busybox --install -s /usr/local/sbin

# Claude Code CLI — installer drops into /root/.local/bin; symlink onto PATH.
RUN curl -fsSL https://claude.ai/install.sh | bash \
    && ln -s /root/.local/bin/claude /usr/local/bin/claude

WORKDIR /app
COPY --from=build /app /app

COPY deploy/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY deploy/crontab /etc/jaf-crontab
RUN chmod +x /usr/local/bin/entrypoint.sh

VOLUME ["/data", "/root/.claude"]

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
