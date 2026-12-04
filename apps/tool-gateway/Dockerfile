# syntax=docker/dockerfile:1.7
# The tool gateway: the only thing that talks to the database for tools, and the schema's owner.
# Build context: the repo root (the gateway reads packages/ and deployments/ at runtime).
#
#   docker build -f apps/tool-gateway/Dockerfile -t ringleader/tool-gateway .
#   docker run ... ringleader/tool-gateway migrate | serve | migrate-and-serve (default)
#
# Base image pinned by digest (multi-arch index); bump tag and digest together.
ARG NODE_IMAGE=node:24.22.3-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5

FROM ${NODE_IMAGE} AS build
WORKDIR /app/apps/tool-gateway
COPY apps/tool-gateway/package.json apps/tool-gateway/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY apps/tool-gateway/ ./
RUN npm run build && npm prune --omit=dev

FROM ${NODE_IMAGE}
ENV NODE_ENV=production HOST=0.0.0.0 PORT=8100
WORKDIR /app
COPY packages/ packages/
COPY deployments/ deployments/
COPY --from=build /app/apps/tool-gateway/package.json apps/tool-gateway/
COPY --from=build /app/apps/tool-gateway/node_modules apps/tool-gateway/node_modules
COPY --from=build /app/apps/tool-gateway/dist apps/tool-gateway/dist
COPY apps/tool-gateway/migrations apps/tool-gateway/migrations
COPY --chmod=0755 apps/tool-gateway/docker-entrypoint.sh /usr/local/bin/gateway
WORKDIR /app/apps/tool-gateway
# The image's own unprivileged user (node, uid 1000), numeric so Kubernetes can check runAsNonRoot.
USER 1000:1000
EXPOSE 8100
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 CMD \
    wget -q -O /dev/null "http://127.0.0.1:${PORT}/healthz" || exit 1
ENTRYPOINT ["gateway"]
CMD ["migrate-and-serve"]
