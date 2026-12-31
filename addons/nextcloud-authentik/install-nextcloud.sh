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
    BASE_DOMAIN SERVER_IP POSTGRES_CONTAINER

NC_DIR="${NC_DIR:-/opt/nextcloud}"
NC_DATA_DIR="${NC_DATA_DIR:-/srv/nextcloud/data}"
NC_HTTP_BIND="${NC_HTTP_BIND:-127.0.0.1:8081}"
NC_ADMIN_USER="${NC_ADMIN_USER:-ncadmin}"
SHARED_NETWORK="${SHARED_NETWORK:-element_default}"
ONLYOFFICE_ENABLED="${ONLYOFFICE_ENABLED:-false}"
ONLYOFFICE_DOMAIN="${ONLYOFFICE_DOMAIN:-office.example.com}"
ONLYOFFICE_HTTP_BIND="${ONLYOFFICE_HTTP_BIND:-127.0.0.1:18081}"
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
# The nextcloud:31-apache container runs as www-data (UID/GID 33) and dies on
# the first start with "Cannot create or write into the data directory
# /var/www/html/data" when the bind-mounted host directory stays root-owned.
chown -R 33:33 "${NC_DATA_DIR}"
chmod 0770 "${NC_DATA_DIR}"
cd "$NC_DIR"
umask 077

# Generate ONLYOFFICE JWT secret on first install (persisted 0600 in .env).
if [[ "$ONLYOFFICE_ENABLED" == true && -z "$ONLYOFFICE_JWT_SECRET" ]]; then
    ONLYOFFICE_JWT_SECRET="$(openssl rand -hex 32)"
fi

# Every variable referenced by compose.yml must exist in .env, otherwise
# Compose resolves it to an empty string or picks up a leftover shell value.
# printf keeps passwords with $, quotes or backslashes byte-exact.
{
    printf 'NC_DOMAIN=%s\n' "$NC_DOMAIN"
    printf 'NC_DATA_DIR=%s\n' "$NC_DATA_DIR"
    printf 'NC_HTTP_BIND=%s\n' "$NC_HTTP_BIND"
    printf 'SHARED_NETWORK=%s\n' "$SHARED_NETWORK"
    printf 'NC_PG_HOST=%s\n' "$NC_PG_HOST"
    printf 'NC_PG_DB=%s\n' "$NC_PG_DB"
    printf 'NC_PG_USER=%s\n' "$NC_PG_USER"
    printf 'NC_PG_PASSWORD=%s\n' "$NC_PG_PASSWORD"
    printf 'NC_ADMIN_USER=%s\n' "$NC_ADMIN_USER"
    printf 'NC_ADMIN_PASSWORD=%s\n' "$NC_ADMIN_PASSWORD"
    printf 'ONLYOFFICE_ENABLED=%s\n' "$ONLYOFFICE_ENABLED"
    printf 'ONLYOFFICE_DOMAIN=%s\n' "$ONLYOFFICE_DOMAIN"
    printf 'ONLYOFFICE_HTTP_BIND=%s\n' "$ONLYOFFICE_HTTP_BIND"
    printf 'ONLYOFFICE_JWT_SECRET=%s\n' "$ONLYOFFICE_JWT_SECRET"
} > .env
chmod 600 .env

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
if ! psql_super -tAc "SELECT 1 FROM pg_roles WHERE rolname='$NC_PG_USER'" 2>/dev/null | grep -qx 1; then
    psql_super -v ON_ERROR_STOP=1 <<SQL
CREATE ROLE "$NC_PG_USER" LOGIN PASSWORD $(sql_quote "$NC_PG_PASSWORD");
SQL
fi
if ! psql_super -tAc "SELECT 1 FROM pg_database WHERE datname='$NC_PG_DB'" 2>/dev/null | grep -qx 1; then
    psql_super -v ON_ERROR_STOP=1 <<SQL
CREATE DATABASE "$NC_PG_DB" OWNER "$NC_PG_USER";
SQL
fi
psql_super -c "GRANT CONNECT ON DATABASE \"$NC_PG_DB\" TO \"$NC_PG_USER\";" >/dev/null 2>&1 || true

cat > compose.yml <<'EOF'
services:
  app:
    image: nextcloud:31-apache
    # Pinned container names: the Traefik routes registered by this script and
    # the cleanup helpers address the containers by these stable names.
    container_name: nextcloud-app-1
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
    ports:
      - "${NC_HTTP_BIND}:80"
    volumes:
      - nextcloud:/var/www/html
      - ${NC_DATA_DIR}:/var/www/html/data
    networks:
      - nextcloud
      - shared
  onlyoffice:
    image: onlyoffice/documentserver:latest
    container_name: nextcloud-onlyoffice-1
    restart: unless-stopped
    profiles:
      - onlyoffice
    environment:
      JWT_ENABLED: "true"
      JWT_SECRET: ${ONLYOFFICE_JWT_SECRET}
    ports:
      - "${ONLYOFFICE_HTTP_BIND}:80"
    networks:
      - nextcloud
      - shared
networks:
  nextcloud:
  # The external network is referenced through a stable local key: Compose
  # interpolates values, not mapping keys, so `${SHARED_NETWORK}:` used as a
  # key would stay literal and break the external network lookup.
  shared:
    name: ${SHARED_NETWORK}
    external: true
volumes:
  nextcloud:
EOF
docker compose config >/dev/null
docker compose up -d app

if [[ "$ONLYOFFICE_ENABLED" == true ]]; then
    docker compose --profile onlyoffice up -d onlyoffice
fi

# Wait for the first-run installer to finish before any occ config change:
# php occ status must report the instance as installed (up to 120 seconds).
nextcloud_ready=false
for i in $(seq 1 60); do
    if docker exec -u www-data nextcloud-app-1 php occ status 2>/dev/null \
            | grep -q 'installed: *true'; then
        nextcloud_ready=true
        break
    fi
    sleep 2
done
[[ "$nextcloud_ready" == true ]] || {
    echo "Nextcloud did not report installed: true within 120 seconds;" \
         "see: docker compose logs app" >&2
    exit 1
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

# --- Traefik public routes ------------------------------------------------
# The main stack owns Traefik and watches its file-provider config
# /opt/element-stack/config/dynamic.yml (a JSON document). Register the
# companion routers right there: no extra fragment, no Traefik restart, and
# the update is idempotent (the same router/service keys always receive the
# same values, so a re-run changes nothing).
TRAEFIK_DYNAMIC="${TRAEFIK_DYNAMIC:-/opt/element-stack/config/dynamic.yml}"
command -v python3 >/dev/null || {
    echo 'python3 is required to register the Traefik routes.' >&2; exit 1; }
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

traefik_register_route nextcloud "$NC_DOMAIN" nextcloud "http://nextcloud-app-1:80"
if [[ "$ONLYOFFICE_ENABLED" == true ]]; then
    traefik_register_route onlyoffice "$ONLYOFFICE_DOMAIN" onlyoffice \
        "http://nextcloud-onlyoffice-1:80"
fi

echo "Nextcloud is listening on ${NC_HTTP_BIND}."
echo "Traefik routes registered in $TRAEFIK_DYNAMIC:"
echo "  https://$NC_DOMAIN -> http://nextcloud-app-1:80"
if [[ "$ONLYOFFICE_ENABLED" == true ]]; then
    echo "  https://$ONLYOFFICE_DOMAIN -> http://nextcloud-onlyoffice-1:80"
fi
echo "Create the 'recordings-publisher' user and the Webinars folder manually,"
echo "or run bootstrap helpers from this directory after OIDC is configured."
echo "Cleanup: ./cleanup-webinar-recordings.sh $ANSWERS_FILE"
