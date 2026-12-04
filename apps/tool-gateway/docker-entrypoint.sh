#!/bin/sh
# migrate            apply database migrations, then exit (the Helm chart's pre-install Job)
# serve              serve the tools on :8100
# migrate-and-serve  both (the default: docker compose). Migrations take an advisory lock, so
#                    several replicas starting at once is safe.
set -eu
migrate() { npx --no-install node-pg-migrate up --migrations-dir migrations --migrations-table pgmigrations; }
case "${1:-migrate-and-serve}" in
  migrate) migrate ;;
  serve) exec node dist/src/main.js ;;
  migrate-and-serve) migrate && exec node dist/src/main.js ;;
  *) exec "$@" ;;
esac
