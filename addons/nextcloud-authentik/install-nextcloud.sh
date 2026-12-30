#!/usr/bin/env bash
# Install Nextcloud (+ optional ONLYOFFICE Document Server) as companions of
# the Matrix stack.
#
# Reads configuration from an external answers file (KEY=VALUE), e.g.:
#   bash install-nextcloud.sh /root/answers-companions.conf
#
# Alignment with the main Matrix stack (installer/install.py):
#   * shares the external Docker network `element_default`;
#   * reuses the shared PostgreSQL container `element-postgres-1`;
#   * creates dedicated database `nextcloud` and role `nextcloud`;
#   * publishes the app only on localhost; Traefik provides the public route.
#
# All secrets come from the 0600 answers file and are never printed.
set -Eeuo pipefail

LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib"
# shellcheck source=lib/answers.sh
source "$LIB_DIR/answers.sh"

ANSWERS_FILE="${1:-/root/answers-companions.conf}"
load_answers "$ANSWERS_FILE"

require_keys NC_DOMAIN NC_PG_PASSWORD NC_ADMIN_PASSWORD \
    NC_DATA_DIR NC_HTTP_BIND BASE_DOMAIN SERVER_IP POSTGRES_CONTAINER \
    SHARED_NETWORK

NC_DIR="${NC_DIR:-/opt/nextcloud}"
NC_DATA_DIR="${NC_DATA_DIR:-/srv/nextcloud/data}"
NC_HTTP_BIND="${NC_HTTP_BIND:-127.0.0.1:8081}"
NC_ADMIN_USER="${NC_ADMIN_USER:-ncadmin}"
ONLYOFFICE_ENABLED="${ONLYOFFICE_ENABLED:-false}"
ONLYOFFICE_DOMAIN="${ONLYOFFICE_DOMAIN:-office.example.com}"
ONLYOFFICE_HTTP_BIND="${ONLYOFFICE_HTTP_BIND:-127.0.0.1:8082}"
ONLYOFFICE_JWT_SECRET="${ONLYOFFICE_JWT_SECRET:-}"
NC_PG_HOST="${NC_PG_HOST:-postgres}"
NC_PG_DB="${NC_PG_DB:-nextcloud}"
NC_PG_USER="${NC_PG_USER:-nextcloud}"

[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
command -v docker >/dev/null || { echo 'Docker is required.' >&2; exit 1; }
docker compose version >/dev/null || { echo 'Docker Compose v2 is required.' >&2; exit 1; }

# Guard against an empty/placeholder value leaking from the example template.
if [[ "$NC_DOMAIN" == example.com ]]; then
    echo "Edit NC_DOMAIN in $ANSWERS_FILE (still example.com)." >&2; exit 1; fi

# Ensure the shared Postgres container exists before touching databases.
if ! docker inspect "$POSTGRES_CONTAINER" >/dev/null 2>&1; then
    echo "PostgreSQL container not found: $POSTGRES_CONTAINER" >&2
    echo 'Install the Matrix stack first (installer/install.py --install).' >&2
    exit 1
fi

# Only localhost clients talk to Nextcloud directly; Traefik handles public TLS.
if ! docker network inspect "$SHARED_NETWORK" --format '{{range $c, $i := .Containers}}{{$i.Name}} {{end}}' 2>/dev/null \
        | tr ' ' '\n' | grep -qx "$POSTGRES_CONTAINER"; then
    echo "Container $POSTGRES_CONTAINER is not on network $SHARED_NETWORK." >&2
    exit 1
fi

install -d -m 0750 "$NC_DIR" "$NC_DATA_DIR"
cd "$NC_DIR"
umask 077

# Generate ONLYOFFICE JWT secret on first install (persisted 0600 in .env).
if [[ "$ONLYOFFICE_ENABLED" == true && -z "$ONLYOFFICE_JWT_SECRET" ]]; then
    ONLYOFFICE_JWT_SECRET="$(openssl rand -hex 32)"
fi

cat > .env <<EOF
NC_DOMAIN=$NC_DOMAIN
NC_DATA_DIR=$NC_DATA_DIR
NC_HTTP_BIND=$NC_HTTP_BIND
NC_PG_HOST=$NC_PG_HOST
NC_PG_DB=$NC_PG_DB
NC_PG_USER=$NC_PG_USER
NC_ADMIN_USER=$NC_ADMIN_USER
NC_DATA_DIR=$NC_DATA_DIR
ONLYOFFICE_DOMAIN=$ONLYOFFICE_DOMAIN
ONLYOFFICE_ENABLED=$ONLYOFFICE_ENABLED
ONLYOFFICE_JWT_SECRET=$ONLYOFFICE_JWT_SECRET
EOF
chmod 600 .env

# Idempotent PostgreSQL role/database creation inside the shared container.
if ! docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -tAc \"SELECT 1 FROM pg_roles WHERE rolname='$NC_PG_USER'\"" 2>/dev/null \
        | grep -qx 1; then
    PGPASSWORD="$NC_PG_PASSWORD" docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -c \"CREATE ROLE $NC_PG_USER LOGIN PASSWORD '\$PGPASSWORD';\""
fi
if ! docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='$NC_PG_DB'\"" 2>/dev/null \
        | grep -qx 1; then
    PGPASSWORD="$NC_PG_PASSWORD" docker exec "$POSTGRES_CONTAINER" sh -c \
        "PGPASSWORD=\"\$$POSTGRES_PASSWORD\" psql -U synapse -d postgres -c \"CREATE DATABASE $NC_PG_DB OWNER $NC_PG_USER;\""
fi
PGPASSWORD="$NC_PG_PASSWORD" docker exec "$POSTGRES_CONTAINER" sh -c \
    "psql -U synapse -d postgres -c \"GRANT CONNECT ON DATABASE $NC_PG_DB TO $NC_PG_USER;\"" 2>/dev/null || true

cat > compose.yml <<'EOF'
services:
  app:
    image: nextcloud:31-apache
    restart: unless-stopped
    environment:
      POSTGRES_HOST: ${NC_PG_HOST}
      POSTGRES_DB: ${NC_PG_DB}
      POSTGRES_USER: ${NC_PG_USER}
      POSTGRES_PASSWORD: ${NC_PG_PASSWORD}
      NEXTCLOUD_ADMIN_USER: ${NC_ADMIN_USER}
      NEXTCLOUD_ADMIN_PASSWORD: ${NC_ADMIN_PASSWORD}
      NEXTCLOUD_TRUSTED_DOMAINS: ${NC_DOMAIN}
      NEXTCLOUD_DATA_DIR: /var/www/html/data
      NEXTCLOUD_DEFAULT_QUOTA: 1G
    ports: ["${NC_HTTP_BIND}:80"]
    volumes:
      - nextcloud:/var/www/html
      - ${NC_DATA_DIR}:/var/www/html/data
    networks: [nextcloud, ${SHARED_NETWORK}]
  onlyoffice:
    image: onlyoffice/documentserver:latest
    restart: unless-stopped
    profiles: [onlyoffice]
    environment:
      JWT_ENABLED: "true"
      JWT_SECRET: ${ONLYOFFICE_JWT_SECRET}
    ports: ["${ONLYOFFICE_HTTP_BIND}:80"]
    networks: [nextcloud, ${SHARED_NETWORK}]
    restart: unless-stopped
networks:
  nextcloud:
  ${SHARED_NETWORK}:
    external: true
volumes:
  nextcloud:
EOF
docker compose config >/dev/null
docker compose up -d app

if [[ "$ONLYOFFICE_ENABLED" == true ]]; then
    docker compose --profile onlyoffice up -d onlyoffice
fi

for i in $(seq 1 60); do
    docker compose exec -T app php occ status >/dev/null 2>&1 && break
    sleep 2
done
docker compose exec -T app php occ status >/dev/null || {
    echo "Nextcloud did not become ready; see: docker compose logs app" >&2; exit 1;
}

docker compose exec -T app php occ config:system:set trusted_proxies 0 --value=127.0.0.1 >/dev/null
docker compose exec -T app php occ config:system:set overwrite.cli.url --value="https://${NC_DOMAIN}" >/dev/null
docker compose exec -T app php occ background:cron >/dev/null
docker compose exec -T app php occ config:system:set maintenance_window_start --type=integer --value=1 >/dev/null
docker compose exec -T app php occ config:system:set default_phone_region --value=RU >/dev/null

# ONLYOFFICE integration with the shared JWT secret.
if [[ "$ONLYOFFICE_ENABLED" == true ]]; then
    docker compose exec -T app php occ app:install onlyoffice >/dev/null 2>&1 || true
    docker compose exec -T app php occ config:system:set onlyoffice DocumentServerUrl --value="https://${ONLYOFFICE_DOMAIN}" >/dev/null
    docker compose exec -T app php occ config:system:set onlyoffice Secret --value="$ONLYOFFICE_JWT_SECRET" >/dev/null
fi

# Authoritative Traefik dynamic fragment for cloud.example.com (+ ONLYOFFICE).
# This file belongs to the main Traefik config directory and is watched there;
# it is intentionally NOT auto-mounted into this compose project so the main
# stack keeps full control of Traefik.
TRAEFIK_FRAGMENT="${NC_DIR}/traefik-companions.yml"
cat > "$TRAEFIK_FRAGMENT" <<EOF
# Nextcloud + ONLYOFFICE Traefik dynamic routes (companion of matrix stack)
# Place this file next to the main dynamic.yml (e.g. /opt/element-stack/config/)
# and ensure the Traefik providers.file watch directory includes it.
http:
  routers:
    cloud-router:
      rule: "Host(\`${NC_DOMAIN}\`)"
      entryPoints: [websecure]
      tls:
        certResolver: letsencrypt
      service: cloud-svc
  services:
    cloud-svc:
      loadBalancer:
        servers:
          - url: "http://app:80"
EOF

if [[ "$ONLYOFFICE_ENABLED" == true ]]; then
cat >> "$TRAEFIK_FRAGMENT" <<EOF
http:
  routers:
    onlyoffice-router:
      rule: "Host(\`${ONLYOFFICE_DOMAIN}\`)"
      entryPoints: [websecure]
      tls:
        certResolver: letsencrypt
      service: onlyoffice-svc
  services:
    onlyoffice-svc:
      loadBalancer:
        servers:
          - url: "http://app:80"
EOF
fi

echo "Nextcloud is listening on ${NC_HTTP_BIND}."
echo "Public route must be added to Traefik: see $TRAEFIK_FRAGMENT."
echo "Create the 'recordings-publisher' user and the Webinars folder manually,"
echo "or run bootstrap helpers from this directory after OIDC is configured."
echo "Cleanup: ./cleanup-webinar-recordings.sh $ANSWERS_FILE"
