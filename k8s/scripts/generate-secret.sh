#!/usr/bin/env bash
#
# Regenerate SealedSecret manifests from values in .env.
#
# Usage:
#   ./k8s/scripts/generate-secret.sh cloudflare         # cert-manager Cloudflare API token
#   ./k8s/scripts/generate-secret.sh pihole             # Pihole admin password
#   ./k8s/scripts/generate-secret.sh traefik-dashboard  # Traefik dashboard basic-auth
#   ./k8s/scripts/generate-secret.sh victoriametrics    # VictoriaMetrics remote-write basic-auth
#   ./k8s/scripts/generate-secret.sh apseline           # Apseline HUD secrets
#   ./k8s/scripts/generate-secret.sh authentik          # Authentik secret key + Postgres passwords
#   ./k8s/scripts/generate-secret.sh all                # regenerate all
#
# Secret values are read from k8s/.env (git-ignored; see k8s/.env.example).
# Requires kubectl + kubeseal on PATH and a reachable cluster — kubeseal fetches
# the sealed-secrets controller's public cert from the `infra` namespace.
#
# After running, commit the updated sealed-secret.yaml and let ArgoCD sync it.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
K8S_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="$K8S_ROOT/.env"

CONTROLLER_NS="infra"   # namespace running the sealed-secrets controller

# Public cert used for offline sealing (no cluster access needed). Override with
# SEALED_SECRETS_CERT; defaults to k8s/pub-cert.pem. Refresh it when the controller
# rotates keys:  kubeseal --controller-namespace infra --fetch-cert > pub-cert.pem
CERT_FILE="${SEALED_SECRETS_CERT:-$K8S_ROOT/pub-cert.pem}"

die() { echo "error: $*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: ./k8s/scripts/generate-secret.sh <target>

Targets:
  cloudflare         Cloudflare API token   -> k8s/manifests/infra/cert-manager/sealed-secret.yaml
  pihole             Pihole admin password  -> k8s/manifests/services/pihole/sealed-secret.yaml
  traefik-dashboard  Dashboard basic-auth   -> k8s/manifests/platform/traefik/dashboard-auth-sealed-secret.yaml
  victoriametrics    VM remote-write auth   -> k8s/manifests/services/external/victoriametrics-auth-sealed-secret.yaml
  apseline           Apseline HUD secrets   -> k8s/manifests/services/apseline/sealed-secret.yaml
  authentik          Authentik + its DB     -> k8s/manifests/platform/authentik/{sealed-secret,postgresql-sealed-secret}.yaml
  all                regenerate all

Values are read from k8s/.env (see k8s/.env.example).
EOF
}

require() {
  [[ -n "${!1:-}" ]] || die "$1 is not set in $ENV_FILE"
}

# reseal <secret-name> <namespace> <key> <value> <output-path-relative-to-k8s/>
reseal() {
  local name=$1 namespace=$2 key=$3 value=$4 outfile=$5
  local out="$K8S_ROOT/$outfile"
  mkdir -p "$(dirname "$out")"

  # Prefer offline sealing against a local public cert; fall back to fetching it
  # live from the controller (which requires a configured kubeconfig).
  local seal_args
  if [[ -f "$CERT_FILE" ]]; then
    seal_args=(--cert "$CERT_FILE")
  else
    seal_args=(--controller-namespace "$CONTROLLER_NS")
  fi

  kubectl create secret generic "$name" \
    --namespace "$namespace" \
    --from-literal="$key=$value" \
    --dry-run=client -o yaml \
  | kubeseal "${seal_args[@]}" -o yaml \
  > "$out"
  echo "  wrote $outfile  (secret $namespace/$name, key $key)"
}

# reseal_multi <secret-name> <namespace> <output-path-relative-to-k8s/> <key=value>...
# Same as reseal but for secrets with more than one key.
reseal_multi() {
  local name=$1 namespace=$2 outfile=$3; shift 3
  local out="$K8S_ROOT/$outfile"
  mkdir -p "$(dirname "$out")"

  local seal_args
  if [[ -f "$CERT_FILE" ]]; then
    seal_args=(--cert "$CERT_FILE")
  else
    seal_args=(--controller-namespace "$CONTROLLER_NS")
  fi

  local lits=() keys=() kv
  for kv in "$@"; do lits+=(--from-literal="$kv"); keys+=("${kv%%=*}"); done

  kubectl create secret generic "$name" \
    --namespace "$namespace" \
    "${lits[@]}" \
    --dry-run=client -o yaml \
  | kubeseal "${seal_args[@]}" -o yaml \
  > "$out"
  echo "  wrote $outfile  (secret $namespace/$name, keys: ${keys[*]})"
}

gen_cloudflare() {
  require CLOUDFLARE_API_TOKEN
  echo "cloudflare:"
  reseal cloudflare-api-token cert-manager api-token "$CLOUDFLARE_API_TOKEN" \
    manifests/infra/cert-manager/sealed-secret.yaml
}

gen_pihole() {
  require PIHOLE_PASSWORD
  echo "pihole:"
  reseal pihole-secrets networking PIHOLE_PASSWORD "$PIHOLE_PASSWORD" \
    manifests/services/pihole/sealed-secret.yaml
}

gen_traefik_dashboard() {
  require TRAEFIK_DASHBOARD_USER
  require TRAEFIK_DASHBOARD_PASSWORD
  # Traefik basicAuth expects htpasswd-format lines under key `users`.
  local htpasswd
  if command -v htpasswd >/dev/null 2>&1; then
    htpasswd="$(htpasswd -nbB "$TRAEFIK_DASHBOARD_USER" "$TRAEFIK_DASHBOARD_PASSWORD")"
  else
    htpasswd="$TRAEFIK_DASHBOARD_USER:$(openssl passwd -apr1 "$TRAEFIK_DASHBOARD_PASSWORD")"
  fi
  echo "traefik-dashboard:"
  reseal traefik-dashboard-auth traefik users "$htpasswd" \
    manifests/platform/traefik/dashboard-auth-sealed-secret.yaml
}

gen_victoriametrics() {
  require VICTORIAMETRICS_USER
  require VICTORIAMETRICS_PASSWORD
  local htpasswd
  if command -v htpasswd >/dev/null 2>&1; then
    htpasswd="$(htpasswd -nbB "$VICTORIAMETRICS_USER" "$VICTORIAMETRICS_PASSWORD")"
  else
    htpasswd="$VICTORIAMETRICS_USER:$(openssl passwd -apr1 "$VICTORIAMETRICS_PASSWORD")"
  fi
  echo "victoriametrics:"
  reseal victoriametrics-auth external users "$htpasswd" \
    manifests/services/external/victoriametrics-auth-sealed-secret.yaml
}

gen_apseline() {
  require APSELINE_SESSION_SECRET
  require CLOUDFLARE_API_TOKEN
  echo "apseline:"
  # OAUTH_CLIENT_SECRET is optional (OAuth is off by default); seal it empty if unset.
  reseal_multi apseline-secrets apps \
    manifests/services/apseline/sealed-secret.yaml \
    SESSION_SECRET="$APSELINE_SESSION_SECRET" \
    CLOUDFLARE_API_TOKEN="$CLOUDFLARE_API_TOKEN" \
    OAUTH_CLIENT_SECRET="${APSELINE_OAUTH_CLIENT_SECRET:-}"
}

gen_authentik() {
  require AUTHENTIK_SECRET_KEY
  require AUTHENTIK_PG_PASSWORD
  require AUTHENTIK_PG_ADMIN_PASSWORD
  echo "authentik:"
  # Loaded into the server/worker pods via global.envFrom. The chart's own
  # Secret still carries the non-secret settings (Postgres host, user, db).
  reseal_multi authentik-secrets authentik     manifests/platform/authentik/sealed-secret.yaml     AUTHENTIK_SECRET_KEY="$AUTHENTIK_SECRET_KEY"     AUTHENTIK_POSTGRESQL__PASSWORD="$AUTHENTIK_PG_PASSWORD"
  # The bundled Bitnami Postgres reads its passwords from auth.existingSecret,
  # under Bitnami's key names. Kept separate so the authentik pods never see
  # the superuser password. `password` must match AUTHENTIK_POSTGRESQL__PASSWORD.
  reseal_multi authentik-postgresql-auth authentik     manifests/platform/authentik/postgresql-sealed-secret.yaml     password="$AUTHENTIK_PG_PASSWORD"     postgres-password="$AUTHENTIK_PG_ADMIN_PASSWORD"
}

# --- entry point ---------------------------------------------------------

[[ $# -eq 1 ]] || { usage; exit 1; }
case "$1" in
  -h|--help) usage; exit 0 ;;
  cloudflare|pihole|traefik-dashboard|victoriametrics|apseline|authentik|all) target=$1 ;;
  *) usage; exit 1 ;;
esac

command -v kubectl  >/dev/null 2>&1 || die "kubectl not found on PATH"
command -v kubeseal >/dev/null 2>&1 || die "kubeseal not found on PATH"
[[ -f "$ENV_FILE" ]] || die ".env not found at $ENV_FILE (copy k8s/.env.example to k8s/.env)"

# Load .env WITHOUT sourcing it. Secrets routinely contain characters the shell
# would act on (spaces, ;, &, $, backticks), so `source` both corrupts values and
# lets .env run arbitrary commands. Parse each KEY=VALUE literally instead:
# values need no quoting and are taken verbatim to end-of-line.
#
# Trailing \r is stripped so a Windows/CRLF-edited .env doesn't bake it into a
# value (which silently corrupts secrets, e.g. an htpasswd user "admin\r").
# Surrounding quotes, if present, are stripped so old quoted .env files still work.
while IFS= read -r line || [[ -n "$line" ]]; do
  line="${line%$'\r'}"
  [[ -z "$line" || "$line" == '#'* ]] && continue
  [[ "$line" == *=* ]] || continue

  key="${line%%=*}"
  val="${line#*=}"

  # Ignore anything that isn't a plain shell-safe variable name.
  [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue

  if [[ ${#val} -ge 2 && ( "$val" == \"*\" || "$val" == \'*\' ) ]]; then
    val="${val:1:${#val}-2}"
  fi

  printf -v "$key" '%s' "$val"
  export "${key?}"
done < "$ENV_FILE"

case "$target" in
  cloudflare)        gen_cloudflare ;;
  pihole)            gen_pihole ;;
  traefik-dashboard) gen_traefik_dashboard ;;
  victoriametrics)   gen_victoriametrics ;;
  apseline)          gen_apseline ;;
  authentik)         gen_authentik ;;
  all)               gen_cloudflare; gen_pihole; gen_traefik_dashboard; gen_victoriametrics; gen_apseline; gen_authentik ;;
esac
