#!/bin/sh
# Restore a backup made by backup_db.sh:  scripts/restore_db.sh backups/receptionist-<stamp>.dump
# Test this monthly together with the fallback drill.
set -eu
FILE=${1:?usage: restore_db.sh backups/<file>.dump}
docker compose stop app
docker compose exec -T db pg_restore -U receptionist -d receptionist --clean --if-exists "/backups/$(basename "$FILE")"
docker compose start app
