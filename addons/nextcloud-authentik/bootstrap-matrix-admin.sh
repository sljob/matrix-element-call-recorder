#!/usr/bin/env bash
set -Eeuo pipefail

# Bootstrap the first Synapse administrator before OIDC is enabled.
# Run on the Matrix host. Password is read from the answers file, never printed.
LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib"
# shellcheck source=lib/answers.sh
source "$LIB_DIR/answers.sh"

ANSWERS_FILE="${1:-/root/answers-companions.conf}"
load_answers "$ANSWERS_FILE"

require_keys MATRIX_ADMIN_USER MATRIX_ADMIN_PASSWORD BASE_DOMAIN

MATRIX_SERVER_NAME="${MATRIX_SERVER_NAME:-matrix.${BASE_DOMAIN}}"
MATRIX_ADMIN_USER="${MATRIX_ADMIN_USER:-}"
MATRIX_ADMIN_PASSWORD="${MATRIX_ADMIN_PASSWORD:-}"

[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
command -v docker >/dev/null || { echo 'Docker is required.' >&2; exit 1; }
[[ -n "$MATRIX_ADMIN_USER" && -n "$MATRIX_ADMIN_PASSWORD" ]] || {
  echo 'Set MATRIX_ADMIN_USER and MATRIX_ADMIN_PASSWORD.' >&2; exit 1;
}
[[ "$MATRIX_ADMIN_USER" =~ ^[a-z0-9._=-]+$ ]] || {
  echo 'MATRIX_ADMIN_USER contains invalid Matrix localpart characters.' >&2; exit 1;
}

docker inspect "$SYNAPSE_CONTAINER" >/dev/null 2>&1 || {
  echo "Container not found: $SYNAPSE_CONTAINER" >&2; exit 1;
}

MATRIX_ID="@$MATRIX_ADMIN_USER:$MATRIX_SERVER_NAME"
echo "Creating bootstrap administrator $MATRIX_ID if it does not exist."

# register_new_matrix_user is idempotent only for the existence check below.
if docker exec -e "MATRIX_ID=$MATRIX_ID" "$SYNAPSE_CONTAINER" sh -c "python3 - <<'PY'
import os, urllib.request, urllib.parse
user = os.environ['MATRIX_ID']
try:
    urllib.request.urlopen('http://127.0.0.1:8008/_synapse/admin/v2/users/' + urllib.parse.quote(user, safe=''), timeout=5)
    print('exists')
except Exception:
    print('missing')
PY" 2>/dev/null | grep -q '^exists$'; then
  echo 'Matrix administrator already exists; no changes made.'
  exit 0
fi

docker exec -e "MATRIX_ADMIN_USER=$MATRIX_ADMIN_USER" -e "MATRIX_ADMIN_PASSWORD=$MATRIX_ADMIN_PASSWORD" \
  "$SYNAPSE_CONTAINER" sh -c \
  'register_new_matrix_user -c /data/homeserver.yaml -u "$MATRIX_ADMIN_USER" -p "$MATRIX_ADMIN_PASSWORD" -a http://127.0.0.1:8008'

echo "Created $MATRIX_ID with Synapse administrator rights. Configure OIDC in Authentik, verify login, and only then disable local password login."
