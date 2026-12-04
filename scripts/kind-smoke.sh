#!/usr/bin/env bash
# The kind smoke test (D51): build every image, install the Helm chart into a throwaway kind
# cluster with fake providers, and run `helm test` (one call through runtime, gateway and
# Postgres, then the dashboard's proxies). No keys, nothing paid.
#
#   make kind-smoke                 # create the cluster if needed, build, install, test
#   KEEP=1 make kind-smoke          # leave the cluster up afterwards (kind delete cluster --name ringleader-smoke)
#   SKIP_BUILD=1 make kind-smoke    # reuse the :smoke images already built
set -euo pipefail

CLUSTER=${CLUSTER:-ringleader-smoke}
NS=ringleader
RELEASE=ringleader
cd "$(dirname "$0")/.."

need() { command -v "$1" >/dev/null || { echo "kind-smoke: $1 is not installed" >&2; exit 1; }; }
for tool in docker kind kubectl helm openssl; do need "$tool"; done

images=(
  "ringleader/tool-gateway apps/tool-gateway/Dockerfile"
  "ringleader/dashboard apps/dashboard/Dockerfile"
  "ringleader/postcall-api apps/postcall/Dockerfile --target api"
  "ringleader/postcall-worker apps/postcall/Dockerfile --target worker --build-arg SPACY_MODEL=en_core_web_sm"
  "ringleader/crew-worker apps/postcall-crew/Dockerfile"
  "ringleader/voice-runtime apps/voice-runtime/Dockerfile"
  "ringleader/voice-runtime-smoke apps/voice-runtime/Dockerfile --target smoke"
)

if [[ -z "${SKIP_BUILD:-}" ]]; then
  for spec in "${images[@]}"; do
    read -r name dockerfile extra <<<"$spec"
    echo "== build $name"
    # shellcheck disable=SC2086
    docker build -q -f "$dockerfile" $extra -t "$name:smoke" . >/dev/null
  done
fi

if ! kind get clusters | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --wait 120s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null
cleanup() {
  status=$?
  if [[ $status -ne 0 ]]; then
    echo "== FAILED: pods, events and logs" >&2
    kubectl -n "$NS" get pods -o wide >&2 || true
    kubectl -n "$NS" get events --sort-by=.lastTimestamp | tail -40 >&2 || true
    for pod in $(kubectl -n "$NS" get pods -o name 2>/dev/null); do
      echo "--- $pod" >&2
      kubectl -n "$NS" logs "$pod" --all-containers --tail=60 >&2 || true
    done
  fi
  if [[ -z "${KEEP:-}" ]]; then kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true; fi
  exit $status
}
trap cleanup EXIT

echo "== load images into kind"
for spec in "${images[@]}"; do
  read -r name _ <<<"$spec"
  kind load docker-image --name "$CLUSTER" "$name:smoke" >/dev/null
done

kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl config set-context --current --namespace "$NS" >/dev/null

# Fresh random credentials, created as the Secrets the chart expects (docs/DEPLOYMENT.md).
hex() { openssl rand -hex 32; }
pg_password=$(hex)
secret() { kubectl create secret generic "$1" "${@:2}" --dry-run=client -o yaml | kubectl apply -f - >/dev/null; }
secret smoke-postgres --from-literal=password="$pg_password"
secret ringleader-database \
  --from-literal=DATABASE_URL="postgresql://ringleader:$pg_password@postgres:5432/ringleader"
secret ringleader-temporal-codec \
  --from-literal=TEMPORAL_PAYLOAD_KEY="$(openssl rand -base64 32)" \
  --from-literal=CODEC_SERVER_TOKEN="$(hex)"
secret ringleader-gateway \
  --from-literal=ADMIN_TOKEN="$(hex)" \
  --from-literal=OPERATOR_TOKENS="Smoke operator=$(hex)"
secret ringleader-customer-clinic-demo --from-literal=TOOL_GATEWAY_TOKEN="$(hex)"

echo "== fixtures: Postgres and Temporal"
# Fresh each run: a kept cluster's Postgres would still have the last run's password.
helm uninstall "$RELEASE" --wait >/dev/null 2>&1 || true
kubectl delete -f deploy/kind/fixtures.yaml --ignore-not-found --wait >/dev/null
kubectl apply -f deploy/kind/fixtures.yaml >/dev/null
kubectl rollout status deploy/postgres --timeout=180s
kubectl rollout status deploy/temporal --timeout=180s

echo "== helm install"
helm upgrade --install "$RELEASE" deploy/helm/ringleader \
  -f deploy/helm/values/clinic-demo.yaml -f deploy/kind/smoke-values.yaml \
  --wait --timeout 15m

echo "== helm test"
helm test "$RELEASE" --logs --timeout 5m

echo "== drain: a runtime pod's grace period covers the drain"
grace=$(kubectl get deploy "$RELEASE-runtime-clinic-demo" \
  -o jsonpath='{.spec.template.spec.terminationGracePeriodSeconds}')
[[ "$grace" -gt 30 ]] || { echo "terminationGracePeriodSeconds $grace is not above the 30 s drain" >&2; exit 1; }
echo "kind-smoke: ok"
