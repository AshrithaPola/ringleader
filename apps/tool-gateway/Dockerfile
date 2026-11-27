# Build context: the repo root (the gateway reads packages/ and deployments/ at runtime).
FROM node:24.22.3-alpine AS build
WORKDIR /app/apps/tool-gateway
COPY apps/tool-gateway/package.json apps/tool-gateway/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY apps/tool-gateway/ ./
RUN npm run build && npm prune --omit=dev

FROM node:24.22.3-alpine
ENV NODE_ENV=production
WORKDIR /app
COPY packages/ packages/
COPY deployments/ deployments/
COPY --from=build /app/apps/tool-gateway/package.json apps/tool-gateway/
COPY --from=build /app/apps/tool-gateway/node_modules apps/tool-gateway/node_modules
COPY --from=build /app/apps/tool-gateway/dist apps/tool-gateway/dist
COPY apps/tool-gateway/migrations apps/tool-gateway/migrations
WORKDIR /app/apps/tool-gateway
USER node
EXPOSE 8100
# Migrations take an advisory lock, so several replicas starting at once is safe.
CMD ["sh", "-c", "npx --no-install node-pg-migrate up --migrations-dir migrations --migrations-table pgmigrations && exec node dist/src/main.js"]
