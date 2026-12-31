#!/usr/bin/env bash
set -Eeuo pipefail

# Authentik installation for Matrix + Nextcloud SSO.
# Uses the existing Matrix PostgreSQL container on element_default.
LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib"
# shellcheck source=lib/answers.sh
source "$LIB_DIR/answers.sh"

ANSWERS_FILE="${1:-/root/answers-companions.conf}"
load_answers "$ANSWERS_FILE"

require_keys AUTHENTIK_DOMAIN AUTHENTIK_PG_PASSWORD BASE_DOMAIN SERVER_IP \
    POSTGRES_CONTAINER

AUTHENTIK_DIR="${AUTHENTIK_DIR:-/opt/authentik}"
AUTHENTIK_DOMAIN="${AUTHENTIK_DOMAIN}"
AUTHENTIK_HTTP_BIND="${AUTHENTIK_HTTP_BIND:-127.0.0.1:19000}"
AUTHENTIK_HTTPS_BIND="${AUTHENTIK_HTTPS_BIND:-127.0.0.1:19443}"
AUTHENTIK_VERSION="${AUTHENTIK_VERSION:-2025.10}"
AUTHENTIK_PG_PASSWORD="${AUTHENTIK_PG_PASSWORD}"
SHARED_NETWORK="${SHARED_NETWORK:-element_default}"

[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
command -v docker >/dev/null || { echo 'Docker is required.' >&2; exit 1; }
docker compose version >/dev/null || { echo 'Docker Compose v2 is required.' >&2; exit 1; }
command -v openssl >/dev/null || { echo 'openssl is required.' >&2; exit 1; }
if [[ -z "$AUTHENTIK_DOMAIN" || "$AUTHENTIK_DOMAIN" == example.com ]]; then
    echo "Set AUTHENTIK_DOMAIN in $ANSWERS_FILE." >&2; exit 1
fi
if [[ -z "$AUTHENTIK_VERSION" || "$AUTHENTIK_VERSION" == "2026.11" ]]; then
    echo "Set AUTHENTIK_VERSION (stable tag, e.g. 2025.10) in $ANSWERS_FILE." >&2; exit 1
fi

install -d -m 0750 "$AUTHENTIK_DIR"
cd "$AUTHENTIK_DIR"
[[ -n "$AUTHENTIK_PG_PASSWORD" ]] || { echo 'Set AUTHENTIK_PG_PASSWORD to the PostgreSQL password.' >&2; exit 1; }

# The authentik server and worker run as UID/GID 1000 inside the container.
# Docker creates bind-mount sources as root, so without an explicit chown the
# first database migration dies with "PermissionError: [Errno 13] '/media/public'".
install -d -m 0750 media custom-templates certs
chown -R 1000:1000 media custom-templates certs

if [[ ! -f .env ]]; then
  umask 077
  {
    printf 'AUTHENTIK_SECRET_KEY=%s\n' "$(openssl rand -base64 60 | tr -d '\n')"
    printf 'AUTHENTIK_ERROR_REPORTING__ENABLED=false\n'
    printf 'AUTHENTIK_WEB__BASE_URL=https://%s\n' "$AUTHENTIK_DOMAIN"
    printf 'COMPOSE_PORT_HTTP=%s\n' "$AUTHENTIK_HTTP_BIND"
    printf 'COMPOSE_PORT_HTTPS=%s\n' "$AUTHENTIK_HTTPS_BIND"
    printf 'AUTHENTIK_PG_PASSWORD=%s\n' "$AUTHENTIK_PG_PASSWORD"
    printf 'AUTHENTIK_VERSION=%s\n' "$AUTHENTIK_VERSION"
    printf 'SHARED_NETWORK=%s\n' "$SHARED_NETWORK"
  } > .env
  chmod 600 .env
fi

cat > compose.yml <<'EOF'
services:
  server:
    image: ghcr.io/goauthentik/server:${AUTHENTIK_VERSION}
    # Pinned container name: the Traefik route registered by this script and
    # cleanup helpers address the server by this stable name.
    container_name: authentik-server-1
    restart: unless-stopped
    command: server
    env_file:
      - .env
    environment:
      AUTHENTIK_POSTGRESQL__HOST: postgres
      AUTHENTIK_POSTGRESQL__PORT: 5432
      AUTHENTIK_POSTGRESQL__NAME: authentik
      AUTHENTIK_POSTGRESQL__USER: authentik
      AUTHENTIK_POSTGRESQL__PASSWORD: ${AUTHENTIK_PG_PASSWORD}
      AUTHENTIK_REDIS__HOST: redis
    ports:
      - "${COMPOSE_PORT_HTTP}:9000"
      - "${COMPOSE_PORT_HTTPS}:9443"
    volumes:
      - ./media:/media
      - ./custom-templates:/templates
    networks:
      - authentik
      - shared
  worker:
    image: ghcr.io/goauthentik/server:${AUTHENTIK_VERSION}
    restart: unless-stopped
    command: worker
    env_file:
      - .env
    environment:
      AUTHENTIK_POSTGRESQL__HOST: postgres
      AUTHENTIK_POSTGRESQL__PORT: 5432
      AUTHENTIK_POSTGRESQL__NAME: authentik
      AUTHENTIK_POSTGRESQL__USER: authentik
      AUTHENTIK_POSTGRESQL__PASSWORD: ${AUTHENTIK_PG_PASSWORD}
      AUTHENTIK_REDIS__HOST: redis
    volumes:
      - ./media:/media
      - ./certs:/certs
      - ./custom-templates:/templates
    networks:
      - authentik
      - shared
  redis:
    image: redis:7-alpine
    restart: unless-stopped
    volumes:
      - redis:/data
    networks:
      - authentik
volumes:
  redis:
networks:
  authentik:
  # The external network is referenced through a stable local key: Compose
  # interpolates values, not mapping keys, so `${SHARED_NETWORK}:` used as a
  # key would stay literal and break the external network lookup.
  shared:
    name: ${SHARED_NETWORK}
    external: true
EOF

# --- superuser access to the shared PostgreSQL ---------------------------
# The password of the PostgreSQL "synapse" superuser lives in the 0600 secret
# file created by the main installer (host:
# /opt/element-stack/config/secrets/postgres.password, bind-mounted into the
# container at /run/secrets/postgres.password); the legacy fallback is the
# POSTGRES_PASSWORD environment of the container (docker inspect). The
# password never appears in argv: SQL that carries secrets arrives on stdin.
psql_super() {
    docker exec -i "$POSTGRES_CONTAINER" sh -c '
        set -eu
        if [ -r /run/secrets/postgres.password ]; then
            PGPASSWORD="$(cat /run/secrets/postgres.password)"
        elif [ -n "${POSTGRES_PASSWORD:-}" ]; then
            PGPASSWORD="$POSTGRES_PASSWORD"
        else
            echo "PostgreSQL superuser password not found: expected" \
                 "/run/secrets/postgres.password (host:" \
                 "/opt/element-stack/config/secrets/postgres.password) or" \
                 "POSTGRES_PASSWORD in the container environment." >&2
            exit 1
        fi
        exec psql -U synapse -d postgres "$@"
    ' psql-super "$@"
}

# Single-quoted SQL string literal (a literal quote is escaped as '').
sql_quote() {
    local value="$1"
    printf "'%s'" "${value//\'/\'\'}"
}

# Idempotent role/database creation inside the shared container.
if ! psql_super -tAc "SELECT 1 FROM pg_roles WHERE rolname='authentik'" 2>/dev/null | grep -qx 1; then
    psql_super -v ON_ERROR_STOP=1 <<SQL
CREATE ROLE authentik LOGIN PASSWORD $(sql_quote "$AUTHENTIK_PG_PASSWORD");
SQL
fi
if ! psql_super -tAc "SELECT 1 FROM pg_database WHERE datname='authentik'" 2>/dev/null | grep -qx 1; then
    psql_super -v ON_ERROR_STOP=1 <<SQL
CREATE DATABASE authentik OWNER authentik;
SQL
fi

docker compose config >/dev/null
docker compose pull
docker compose up -d

# --- Traefik public route ------------------------------------------------
# Register the public Authentik router in the main stack's dynamic config
# (JSON document of the Traefik file provider); the update is idempotent.
TRAEFIK_DYNAMIC="${TRAEFIK_DYNAMIC:-/opt/element-stack/config/dynamic.yml}"
command -v python3 >/dev/null || {
    echo 'python3 is required to register the Traefik route.' >&2; exit 1; }
[[ -f "$TRAEFIK_DYNAMIC" ]] || {
    echo "Traefik dynamic config not found: $TRAEFIK_DYNAMIC" >&2
    echo 'Install the main Matrix stack first (installer/install.py --install).' >&2
    exit 1
}

traefik_register_route() {
    # traefik_register_route <router> <host> <service> <backend-url>
    python3 - "$TRAEFIK_DYNAMIC" "$1" "$2" "$3" "$4" <<'PY'
import json
import os
import sys

path, router, host, service, url = sys.argv[1:6]
try:
    with open(path, encoding="utf-8") as fh:
        config = json.load(fh)
except (OSError, ValueError) as exc:
    raise SystemExit("cannot read the Traefik dynamic config %s: %s" % (path, exc))
http = config.setdefault("http", {})
http.setdefault("routers", {})[router] = {
    "rule": "Host(`%s`)" % host,
    "entryPoints": ["secure"],
    "tls": {},
    "service": service,
}
http.setdefault("services", {})[service] = {
    "loadBalancer": {"servers": [{"url": url}]}
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(config, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

traefik_register_route authentik "$AUTHENTIK_DOMAIN" authentik "http://authentik-server-1:9000"

echo
echo 'Authentik containers are running.'
echo "Local HTTP endpoint: $AUTHENTIK_HTTP_BIND"
echo "Traefik route registered in $TRAEFIK_DYNAMIC:"
echo "  https://$AUTHENTIK_DOMAIN -> http://authentik-server-1:9000"
echo 'Open the initial setup page and create the akadmin password.'
echo 'Next: create OIDC providers for Matrix and Nextcloud, then enforce password policy and 2FA.'
