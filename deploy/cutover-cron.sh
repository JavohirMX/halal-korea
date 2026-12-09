#!/usr/bin/env bash
# One-time cutover from the legacy host root crontab to the container `cron`
# service. Run on the server as root:
#
#   sudo bash deploy/cutover-cron.sh
#
# The script verifies the container scheduler and a local database backup
# before removing any host cron entries.
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "This script must run as root (use sudo)." >&2
  exit 1
fi

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${PROJECT_DIR}"

CRON_CONTAINER="$(docker-compose ps -q cron || true)"
if [[ -z "${CRON_CONTAINER}" ]]; then
  echo "The cron container is not present. Start it first:" >&2
  echo "  docker-compose up -d cron" >&2
  exit 1
fi

if [[ "$(docker inspect -f '{{.State.Running}}' "${CRON_CONTAINER}")" != "true" ]]; then
  echo "The cron container is not running. Check 'docker-compose logs cron'." >&2
  exit 1
fi

echo "Validating the container crontab..."
docker-compose exec -T cron supercronic -test /app/deploy/crontab

echo "Clearing cached Ramadan timetable images..."
docker-compose exec -T web python manage.py shell -c "from django.core.cache import cache; print(f'Cleared {cache.delete_pattern(\"*ramadan_img*\")} Ramadan image cache entries')" || echo "Ramadan image cache clear skipped"

if ! crontab -l 2>/dev/null | grep -q 'halal-korea'; then
  echo "No legacy halal-korea host cron entries found. Nothing to remove."
  exit 0
fi

echo "Legacy host cron entries found. Verifying a local database backup..."
docker-compose exec -T cron python manage.py backup_database --local-only --force

BACKUP_PATH="/tmp/root-crontab.legacy.$(date +%Y%m%d_%H%M%S).bak"
crontab -l > "${BACKUP_PATH}"
crontab -l | grep -v 'halal-korea' | crontab -
echo "Removed legacy host cron entries. Backup saved to ${BACKUP_PATH}"

if [[ -f logs/cron.log ]]; then
  LEGACY_LOG="logs/cron.log.legacy.$(date +%Y%m%d)"
  mv logs/cron.log "${LEGACY_LOG}"
  echo "Archived the noisy legacy log to ${LEGACY_LOG}"
fi

echo "Cutover complete. Current root crontab:"
crontab -l || true
