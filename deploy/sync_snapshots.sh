#!/bin/bash
# Copy new snapshot files from the server to this Mac. Never deletes a backup
# file and never overwrites one.
#
#   deploy/sync_snapshots.sh me@203.0.113.7
#   deploy/sync_snapshots.sh me@203.0.113.7 --allow-large   # skip the size limit
#
# The first argument can also be a full rsync source, such as a local folder
# ending in snapshots/.
#
# Settings (environment variables):
#   COLLECTOR_BACKUP_DIR  destination; default ~/kalshi-snapshot-backup
#   COLLECTOR_MAX_MB      size limit; default 250
set -euo pipefail

usage() { echo "usage: $0 USER@HOST [--allow-large]" >&2; exit 2; }

[ $# -ge 1 ] && [ $# -le 2 ] || usage
source=$1
allow_large=${2:-}
[ -z "$allow_large" ] || [ "$allow_large" = "--allow-large" ] || usage
case $source in
  -*) usage ;;
  *:*|/*) source=${source%/}/ ;;
  *) source=$source:/var/lib/collector/snapshots/ ;;
esac

destination=${COLLECTOR_BACKUP_DIR:-$HOME/kalshi-snapshot-backup}
max_mb=${COLLECTOR_MAX_MB:-250}
mkdir -p "$destination"

# Interrupted transfers leave no file under the final name, because rsync
# renames only when a copy is complete. Do not add --inplace or --partial.
options=(-rt --ignore-existing --exclude '.tmp-*')

listing=$(rsync "${options[@]}" --dry-run --out-format='%l %n' "$source" "$destination/")
read -r count bytes <<< "$(awk 'NF && !/\/$/ { n++; b += $1 } END { printf "%d %.0f\n", n, b }' <<< "$listing")"
echo "New files: $count ($(awk -v b="$bytes" 'BEGIN { printf "%.1f", b / 1000000 }') MB)"

if [ "$bytes" -gt $((max_mb * 1000000)) ] && [ -z "$allow_large" ]; then
  echo "That is over the ${max_mb} MB limit. Nothing was copied." >&2
  echo "To continue anyway, add --allow-large." >&2
  exit 1
fi

if [ "$count" -gt 0 ]; then
  rsync "${options[@]}" "$source" "$destination/"
fi

# File names start with the UTC time, so the last name is the newest.
newest=$(find "$destination" -type f -name '[0-9]*_*.jsonl.gz' | sed 's|.*/||' | sort | tail -n 1)
echo "Newest file in the backup: ${newest:-none}"
echo "Time now (UTC):            $(date -u +%Y%m%dT%H%M%SZ)"
