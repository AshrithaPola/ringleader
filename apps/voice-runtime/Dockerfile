# syntax=docker/dockerfile:1.7
# The voice runtime (Twilio webhooks and media streams, one Pipecat pipeline per call).
# Build context: the repo root.
#
#   docker build -f apps/voice-runtime/Dockerfile -t ringleader/voice-runtime .
#   docker build -f apps/voice-runtime/Dockerfile --target smoke -t ringleader/voice-runtime-smoke .
#
# Base images are pinned by digest (multi-arch index); bump tag and digest together.
# The code keeps the repo's layout under /app: it finds packages/ and deployments/ from there.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first (cached until a lockfile or pyproject changes), then the code.
COPY pyproject.toml uv.lock ./
COPY apps/voice-runtime/pyproject.toml apps/voice-runtime/
COPY apps/postcall/pyproject.toml apps/postcall/
COPY apps/evals/pyproject.toml apps/evals/
COPY packages/postcall-models/pyproject.toml packages/postcall-models/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package voice-runtime --no-install-workspace
COPY apps/voice-runtime apps/voice-runtime
COPY packages packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package voice-runtime
# The knowledge embedding model (D40), baked in so a pod never downloads it at start.
RUN HOME=/home/app /app/.venv/bin/python -c \
    "from voice_runtime.knowledge import LocalEmbedder; LocalEmbedder()"

FROM ${PYTHON_IMAGE} AS runtime
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /home/app --create-home app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/app \
    HOST=0.0.0.0 PORT=8000
WORKDIR /app
COPY --from=build /app /app
COPY --from=build --chown=app:app /home/app/.cache /home/app/.cache
COPY deployments deployments
USER 10001:10001
EXPOSE 8000
# /livez stays 200 while draining (D44); Kubernetes uses /healthz for readiness.
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --retries=3 CMD \
    python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/livez' % os.environ.get('PORT', '8000'), timeout=2)"
# DEPLOYMENT picks the customer: deployments/<id>/deployment.yaml, or a mounted file.
CMD ["python", "-m", "voice_runtime.server"]

# The real server on the load test's fake providers (D44), for the kind smoke test (no keys).
FROM build AS smoke-build
COPY apps/evals apps/evals
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package evals

FROM runtime AS smoke
COPY --from=smoke-build /app /app
# The seed script: the chart's smoke mode seeds the demo data in an init container.
COPY scripts/seed scripts/seed
CMD ["python", "-m", "evals.load", "serve", "--host", "0.0.0.0", "--port", "8000", \
     "--gateway", "http://ringleader-tool-gateway:8100", "--patient-from-db"]

# Default target: production.
FROM runtime
