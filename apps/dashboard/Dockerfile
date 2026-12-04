# syntax=docker/dockerfile:1.7
# The operator dashboard (D30): built with Vite, served by unprivileged nginx on :8080, which
# proxies /api to the gateway's admin API and /api/warehouse to the warehouse API, adding the
# admin token itself. Build context: the repo root.
#
#   docker build -f apps/dashboard/Dockerfile -t ringleader/dashboard .
#   docker run -e ADMIN_TOKEN=... -e GATEWAY_URL=http://gateway:8100 \
#              -e WAREHOUSE_API_URL=http://warehouse-api:8200 -p 8080:8080 ringleader/dashboard
#
# Base images pinned by digest (multi-arch index); bump tag and digest together.
ARG NODE_IMAGE=node:24.22.3-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5
ARG NGINX_IMAGE=nginxinc/nginx-unprivileged:1.29.4-alpine@sha256:a6c4f61f456b85b8fdf7ec7ab28cc3e299440e6fb4a9dea520e5fd8fd440025e

FROM ${NODE_IMAGE} AS build
WORKDIR /app
COPY apps/dashboard/package.json apps/dashboard/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY apps/dashboard/ ./
RUN npm run build

FROM ${NGINX_IMAGE}
# Only these are substituted, so nginx's own $uri survives.
ENV NGINX_ENVSUBST_FILTER="^(ADMIN_TOKEN|GATEWAY_URL|WAREHOUSE_API_URL)$" \
    GATEWAY_URL=http://ringleader-tool-gateway:8100 \
    WAREHOUSE_API_URL=http://ringleader-warehouse-api:8200
COPY apps/dashboard/nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
# The base image runs as uid 101 (nginx).
USER 101:101
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 CMD \
    wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
