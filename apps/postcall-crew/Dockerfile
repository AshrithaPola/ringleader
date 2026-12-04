# syntax=docker/dockerfile:1.7
# The post-call crew's Temporal worker (D34): its own uv project, because CrewAI pins pydantic
# and openai below the platform's. Build context: the repo root.
#
#   docker build -f apps/postcall-crew/Dockerfile -t ringleader/crew-worker .
#
# POSTCALL_CREW_LLM=fake runs the crew on the fake LLM (keyless; the kind smoke test).
# Base images are pinned by digest; bump tag and digest together.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app/apps/postcall-crew
COPY apps/postcall-crew/pyproject.toml apps/postcall-crew/uv.lock ./
COPY packages/postcall-models /app/packages/postcall-models
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY apps/postcall-crew/src src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

FROM ${PYTHON_IMAGE}
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /home/app --create-home app
ENV PATH=/app/apps/postcall-crew/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/app CREW_METRICS_PORT=9465
WORKDIR /app
COPY --from=build /app /app
COPY deployments deployments
USER 10001:10001
WORKDIR /app/apps/postcall-crew
EXPOSE 9465
HEALTHCHECK --interval=15s --timeout=3s --start-period=60s --retries=3 CMD \
    python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/metrics' % os.environ.get('CREW_METRICS_PORT', '9465'), timeout=2)"
CMD ["python", "-m", "postcall_crew.worker"]
