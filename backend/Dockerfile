# syntax=docker/dockerfile:1
FROM python:3.12-slim AS builder

WORKDIR /app
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc python3-dev libc6-dev && \
    rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir --target=/deps -r requirements.txt

# Pin the playit agent binaries (v1.0.10, the version the backend CLI/API
# integration is built against) with SHA-256 verification per architecture.
# Unsupported architectures skip the download and the backend reports a
# structured missing-binary error at runtime instead of failing the build.
FROM python:3.12-slim AS playit-binaries
ARG TARGETARCH
RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates curl && \
    rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    target_arch="${TARGETARCH:-$(uname -m)}"; \
    case "${target_arch}" in \
        amd64|x86_64) \
            arch=amd64; \
            cli_sha=6fd54d147ae1d3232b22c1c1f4aa3d13cf16d889e840ca2d3f90b4f50a2e7301; \
            daemon_sha=2df7d9f10227ab312b1ad341853db4e8a8243df5cfcdbae58713a4271711c339 ;; \
        arm64|aarch64) \
            arch=aarch64; \
            cli_sha=b126b4164c03838598c8f33f209d76f6acf1c257d07900c0af2d461b9647099f; \
            daemon_sha=4c0db3e7b3a8158e249441c2f0b73f54e83429395890c7b1ca45fd7a6303d763 ;; \
        *) \
            echo "playit binaries are not bundled for architecture '${target_arch}'" >&2; \
            touch /playit /playitd; \
            exit 0 ;; \
    esac; \
    curl -fsSL -o /playit "https://github.com/playit-cloud/playit-agent/releases/download/v1.0.10/playit-cli-linux-${arch}"; \
    curl -fsSL -o /playitd "https://github.com/playit-cloud/playit-agent/releases/download/v1.0.10/playit-linux-${arch}"; \
    echo "${cli_sha}  /playit" | sha256sum -c -; \
    echo "${daemon_sha}  /playitd" | sha256sum -c -; \
    chmod 0755 /playit /playitd

FROM python:3.12-slim

# Install git required by Advanced Mode versioning & branch workflows
RUN apt-get update && \
    apt-get install -y --no-install-recommends git && \
    rm -rf /var/lib/apt/lists/*

# Copy static standalone Docker CLI binary for Docker-outside-of-Docker (DooD) support
COPY --from=docker:27.5.1-cli /usr/local/bin/docker /usr/local/bin/docker

# Install the checksum-verified playit binaries downloaded above (when the
# target architecture is supported; empty placeholders are skipped).
COPY --from=playit-binaries /playit /tmp/playit-bin-playit
COPY --from=playit-binaries /playitd /tmp/playit-bin-playitd
RUN if [ -s /tmp/playit-bin-playit ] && [ -s /tmp/playit-bin-playitd ]; then \
        install -m 0755 /tmp/playit-bin-playit /usr/local/bin/playit && \
        install -m 0755 /tmp/playit-bin-playitd /usr/local/bin/playitd; \
    fi

RUN addgroup --system --gid 1001 app && \
    adduser --system --uid 1001 --gid 1001 app && \
    mkdir -p /deps && chown app:app /deps

WORKDIR /app

COPY --from=builder --chown=app:app /deps /deps
COPY --chown=app:app . .

ENV PYTHONPATH=/deps:/app \
    PATH=/deps/bin:/usr/local/bin:/usr/local/sbin:/usr/bin:/usr/sbin:/bin:/sbin \
    PYTHONUNBUFFERED=1 \
    ONX_DEPLOYMENT_PROFILE=vps \
    ONX_PANEL_BIND_HOST=0.0.0.0 \
    ONX_PANEL_BIND_PORT=8000 \
    ONX_DATABASE_URL=sqlite+aiosqlite:////app/data/onx.db

# Create data dirs with correct ownership before switching to non-root
USER root
RUN mkdir -p /app/data/servers /app/data/backups /app/data/host-state /app/config && \
    chown -R app:app /app/data /app/config
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)" || exit 1

# Use a shell wrapper so alembic runs before uvicorn starts
ENTRYPOINT ["/bin/sh", "-c"]
CMD ["alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --loop asyncio"]
