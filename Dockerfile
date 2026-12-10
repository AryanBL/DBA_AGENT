# DBA Agent image: the CLI, its prompts, and the Docker client used to
# validate/execute generated SQL through the host daemon socket.
FROM python:3.12-slim

# Static Docker CLI (client only, no daemon). Must exist for amd64 and arm64.
ARG DOCKER_CLI_VERSION=29.10.1

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DOCKER_HOST=unix:///var/run/docker.sock

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    rm -rf /var/lib/apt/lists/*; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) docker_arch=x86_64 ;; \
        arm64) docker_arch=aarch64 ;; \
        *) echo "Unsupported architecture for the Docker CLI: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://download.docker.com/linux/static/stable/${docker_arch}/docker-${DOCKER_CLI_VERSION}.tgz" \
        -o /tmp/docker.tgz; \
    tar -xzf /tmp/docker.tgz -C /tmp; \
    install -m 0755 /tmp/docker/docker /usr/local/bin/docker; \
    rm -rf /tmp/docker /tmp/docker.tgz; \
    docker --version

WORKDIR /app

# Install dependencies first so source edits do not invalidate the layer.
COPY pyproject.toml ./
COPY dba_agent ./dba_agent
RUN pip install --no-cache-dir .

# Diagnostics, offline test suite, and the reference scenario.
COPY check_gateway.py scenario.md ./
COPY tests ./tests

# Persisted at runtime through bind mounts defined in docker-compose.yml:
#   /app/output            generated documents, traces, llm-calls.jsonl
#   /app/.dba_agent        session state
RUN mkdir -p /app/output /app/.dba_agent

CMD ["dba-agent"]
