#!/bin/sh
# Nightly backup (P3-5). Run from cron on the host, e.g.: 15 2 * * * cd /srv/receptionist && scripts/backup_db.sh
# Keeps 14 days. Copy ./backups off the machine (object storage) as well.
set -eu
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
docker compose exec -T db pg_dump -U receptionist -d receptionist -Fc -f "/backups/receptionist-$STAMP.dump"
find ./backups -name 'receptionist-*.dump' -mtime +14 -delete
echo "backup written: backups/receptionist-$STAMP.dump"
