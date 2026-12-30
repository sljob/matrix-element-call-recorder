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
    POSTGRES_CONTAINER SHARED_NETWORK

AUTHENTIK_DIR="${AUTHENTIK_DIR:-/opt/authentik}"
AUTHENTIK_DOMAIN="${AUTHENTIK_DOMAIN}"
AUTHENTIK_HTTP_BIND="${AUTHENTIK_HTTP_BIND:-127.0.0.1:19000}"
AUTHENTIK_HTTPS_BIND="${AUTHENTIK_HTTPS_BIND:-127.0.0.1:19443}"
AUTHENTIK_VERSION="${AUTHENTIK_VERSION:-2025.10}"
AUTHENTIK_PG_PASSWORD="${AUTHENTIK_PG_PASSWORD}"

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

if [[ ! -f .env ]]; then
  umask 077
  {
    printf 'AUTHENTIK_SECRET_KEY=%s\n' "$(openssl rand -base64 60 | tr -d '\n')"
    printf 'AUTHENTIK_ERROR_REPORTING__ENABLED=false\n'
    printf 'AUTHENTIK_WEB__BASE_URL=https://%s\n' "$AUTHENTIK_DOMAIN"
    printf 'COMPOSE_PORT_HTTP=%s\n' "$AUTHENTIK_HTTP_BIND"
    printf 'COMPOSE_PORT_HTTPS=%s\n' "$AUTHENTIK_HTTPS_BIND"
    printf 'AUTHENTIK_PG_PASSWORD=%s\n' "$AUTHENTIK_PG_PASSWORD"
  } > .env
  chmod 600 .env
fi

cat > compose.yml <<'EOF'
services:
  server:
    image: ghcr.io/goauthentik/server:${AUTHENTIK_VERSION}
    restart: unless-stopped
    command: server
    env_file: [.env]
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
    volumes: [./media:/media, ./custom-templates:/templates]
    networks: [authentik, element_default]
  worker:
    image: ghcr.io/goauthentik/server:${AUTHENTIK_VERSION}
    restart: unless-stopped
    command: worker
    env_file: [.env]
    environment:
      AUTHENTIK_POSTGRESQL__HOST: postgres
      AUTHENTIK_POSTGRESQL__PORT: 5432
      AUTHENTIK_POSTGRESQL__NAME: authentik
      AUTHENTIK_POSTGRESQL__USER: authentik
      AUTHENTIK_POSTGRESQL__PASSWORD: ${AUTHENTIK_PG_PASSWORD}
      AUTHENTIK_REDIS__HOST: redis
    volumes: [./media:/media, ./certs:/certs, ./custom-templates:/templates]
    networks: [authentik, element_default]
  redis:
    image: redis:7-alpine
    restart: unless-stopped
    volumes: [redis:/data]
    networks: [authentik]
volumes:
  redis:
networks:
  authentik:
  element_default:
    external: true
EOF

# Create a separate Authentik database/user inside the existing Matrix PostgreSQL.
if ! docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -tAc \"SELECT 1 FROM pg_roles WHERE rolname='authentik'\"" 2>/dev/null \
        | grep -qx 1; then
    PGPASSWORD="$AUTHENTIK_PG_PASSWORD" docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -c \"CREATE USER authentik WITH PASSWORD '\$PGPASSWORD';\""
fi
if ! docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='authentik'\"" 2>/dev/null \
        | grep -qx 1; then
    PGPASSWORD="$AUTHENTIK_PG_PASSWORD" docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -c \"CREATE DATABASE authentik OWNER authentik;\""
fi

docker compose config >/dev/null
docker compose pull
docker compose up -d

echo
echo 'Authentik containers are running.'
echo "Local HTTP endpoint: $AUTHENTIK_HTTP_BIND"
echo "Public URL to configure in Traefik: https://$AUTHENTIK_DOMAIN"
echo 'Open the initial setup page and create the akadmin password.'
echo 'Next: create OIDC providers for Matrix and Nextcloud, then enforce password policy and 2FA.'
