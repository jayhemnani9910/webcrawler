#!/usr/bin/env bash
set -euo pipefail
BASEDIR="$(cd "$(dirname "$0")/.." && pwd)"
DB_PATH="${WPS_DB_PATH:-$BASEDIR/watcher.db}"
BACKUP_DIR="${BACKUP_DIR:-$BASEDIR/backups}"
# sqlite3 would create a missing file, and the backup of nothing looked fine.
if [ ! -s "$DB_PATH" ]; then
  echo "No database at $DB_PATH; set WPS_DB_PATH" >&2
  exit 1
fi
command -v sqlite3 >/dev/null || { echo "The sqlite3 command is not installed" >&2; exit 1; }
mkdir -p "$BACKUP_DIR"
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$BACKUP_DIR/watcher.db.$TS.sql"
echo "Backing up $DB_PATH to $OUT"
# -init: a ~/.sqliterc can change what is printed.
CHECK="$(sqlite3 -batch -init /dev/null -cmd '.timeout 30000' "$DB_PATH" 'PRAGMA quick_check(1);')" || true
sqlite3 -batch -init /dev/null -cmd '.timeout 30000' "$DB_PATH" .dump > "$OUT" || CHECK=failed
# .dump of a locked or damaged database often looks fine, it only ends in ROLLBACK.
if [ "$CHECK" != "ok" ] || [ "$(tail -n 1 "$OUT")" != "COMMIT;" ]; then
  rm -f "$OUT"
  echo "Backup FAILED: $DB_PATH is locked or damaged" >&2
  exit 1
fi
gzip -f "$OUT"
echo "Backup complete: ${OUT}.gz"
