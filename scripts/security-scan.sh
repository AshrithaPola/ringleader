#!/usr/bin/env bash
# Security scans (docs/SECURITY.md): dependency vulnerabilities, secrets, static analysis.
# Fails on any finding. CI runs it in the `security` job; `make security` runs it here.
#   needs: uv, npm, gitleaks; semgrep runs through uvx at a pinned version.
set -euo pipefail
cd "$(dirname "$0")/.."
SEMGREP_VERSION=1.188.0
PIP_AUDIT_VERSION=2.10.1
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

echo "== pip-audit: the platform's Python dependencies, then the crew's (D34)"
# Locked versions only; local workspace packages and the spaCy model wheel (a URL) are skipped.
uv export --locked --no-dev --all-packages --format requirements-txt --no-hashes --quiet \
  | grep -vE '^(-e |\.|file:)|en-core-web' > "$tmp/main.txt"
(cd apps/postcall-crew && uv export --locked --no-dev --format requirements-txt --no-hashes --quiet) \
  | grep -vE '^(-e |\.|file:)' > "$tmp/crew.txt"
for req in "$tmp/main.txt" "$tmp/crew.txt"; do
  uvx "pip-audit==$PIP_AUDIT_VERSION" -r "$req" --no-deps --disable-pip --progress-spinner off
done

echo "== npm audit: the gateway and the dashboard (what ships: no dev dependencies)"
for app in apps/tool-gateway apps/dashboard; do
  (cd "$app" && npm audit --omit=dev --audit-level=low)
done

echo "== gitleaks: the whole git history"
gitleaks git . --no-banner --redact --config .gitleaks.toml

echo "== semgrep: Python, TypeScript, Dockerfiles, workflows"
uvx "semgrep==$SEMGREP_VERSION" scan --metrics off --error --quiet \
  --config p/default --config p/python --config p/typescript --config p/dockerfile \
  --exclude '**/node_modules' --exclude '**/.venv' --exclude '**/dist' .
echo "security: ok"
