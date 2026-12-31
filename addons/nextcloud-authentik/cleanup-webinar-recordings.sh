#!/usr/bin/env bash
set -Eeuo pipefail

# Delete only webinar recordings older than RETENTION_DAYS.
NC_DIR="${NC_DIR:-/opt/nextcloud}"
RECORDINGS_USER="${RECORDINGS_USER:-recordings-publisher}"
RECORDINGS_FOLDER="${RECORDINGS_FOLDER:-Webinars}"
RETENTION_DAYS="${RETENTION_DAYS:-90}"
[[ $EUID -eq 0 ]] || { echo 'Run as root.' >&2; exit 1; }
[[ "$RETENTION_DAYS" =~ ^[0-9]+$ ]] || { echo 'RETENTION_DAYS must be numeric.' >&2; exit 1; }
cd "$NC_DIR"
TARGET="/var/www/html/data/$RECORDINGS_USER/files/$RECORDINGS_FOLDER"
docker compose exec -T app sh -c "find '$TARGET' -type f -mtime +$RETENTION_DAYS -print -delete"
docker compose exec -T app php occ files:scan --path="$RECORDINGS_USER/files/$RECORDINGS_FOLDER" --quiet
echo "Webinar cleanup completed: older than $RETENTION_DAYS days."
