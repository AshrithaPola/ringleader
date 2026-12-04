# syntax=docker/dockerfile:1.7
# The post-call plane's main-workspace services (D37). Build context: the repo root.
#
#   --target worker   the Temporal worker: load, Presidio redaction, write results, warehouse.
#                     Production's spaCy model (en_core_web_lg, ~380 MB, D32); for CI,
#                     --build-arg SPACY_MODEL=en_core_web_sm skips it.
#   --target api      the codec server for the Temporal UI (D49) and the warehouse API (D38):
#                     small, no large model. CMD picks the codec server; the chart overrides it.
#
# Base images are pinned by digest; bump tag and digest together.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build-base
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY apps/voice-runtime/pyproject.toml apps/voice-runtime/
COPY apps/postcall/pyproject.toml apps/postcall/
COPY apps/evals/pyproject.toml apps/evals/
COPY packages/postcall-models/pyproject.toml packages/postcall-models/

FROM build-base AS build-api
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package postcall --no-install-workspace
COPY apps/voice-runtime apps/voice-runtime
COPY apps/postcall apps/postcall
COPY packages packages
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --package postcall

FROM build-base AS build-worker
ARG SPACY_MODEL=en_core_web_lg
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package postcall --no-install-workspace \
      $( [ "$SPACY_MODEL" = en_core_web_lg ] && echo --extra large-model )
COPY apps/voice-runtime apps/voice-runtime
COPY apps/postcall apps/postcall
COPY packages packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package postcall \
      $( [ "$SPACY_MODEL" = en_core_web_lg ] && echo --extra large-model )

FROM ${PYTHON_IMAGE} AS base
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /home/app --create-home app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/app
WORKDIR /app

FROM base AS api
COPY --from=build-api /app /app
COPY deployments deployments
USER 10001:10001
ENV HOST=0.0.0.0 CODEC_SERVER_PORT=8888
EXPOSE 8888 8200
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 CMD \
    python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('CODEC_SERVER_PORT', '8888'), timeout=2)"
CMD ["python", "-m", "postcall.codec_server"]

FROM base AS worker
ARG SPACY_MODEL=en_core_web_lg
COPY --from=build-worker /app /app
COPY deployments deployments
USER 10001:10001
ENV PRESIDIO_SPACY_MODEL=${SPACY_MODEL} POSTCALL_METRICS_PORT=9464
EXPOSE 9464
# Temporal workers serve no HTTP; the metrics endpoint answers once the worker's runtime is up.
HEALTHCHECK --interval=15s --timeout=3s --start-period=60s --retries=3 CMD \
    python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/metrics' % os.environ.get('POSTCALL_METRICS_PORT', '9464'), timeout=2)"
CMD ["python", "-m", "postcall.worker"]
