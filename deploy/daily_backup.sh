#!/bin/bash
# Run sync_snapshots.sh, and show a Mac notification if the backup fails or its
# newest data is over an hour old. Meant to be started by launchd.
#
#   deploy/daily_backup.sh collector
#
# Uses the same settings as sync_snapshots.sh, plus:
#   COLLECTOR_RETRY_SECONDS  wait before the one retry; default 60
set -uo pipefail

[ $# -eq 1 ] || { echo "usage: $0 HOST" >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
destination=${COLLECTOR_BACKUP_DIR:-$HOME/kalshi-snapshot-backup}

# Each alert starts with the local time the problem was detected.
alert() {
  local message
  message="$(date '+%b %-d, %-I:%M %p'): $1"
  echo "ALERT: $message"
  osascript -e 'on run argv' \
    -e 'display notification (item 1 of argv) with title "Kalshi backup problem"' \
    -e 'end run' "$message"
  exit 1
}

echo "=== $(date -u +%Y%m%dT%H%M%SZ)"
if ! output=$("$here/sync_snapshots.sh" "$1" 2>&1); then
  # A Mac that has just woken may not have a network yet.
  echo "$output"
  echo "Failed; trying once more."
  sleep "${COLLECTOR_RETRY_SECONDS:-60}"
  if ! output=$("$here/sync_snapshots.sh" "$1" 2>&1); then
    echo "$output"
    case $output in
      *"gcloud auth login"*) alert "Google login expired. Run: gcloud auth login" ;;
      *) alert "Backup failed. See the backup log." ;;
    esac
  fi
fi
echo "$output"

# Failed runs hold no market data, so they don't count as fresh.
newest=$(find "$destination" -type f \( -name '[0-9]*_full.jsonl.gz' -o -name '[0-9]*_burst.jsonl.gz' \) \
  | sed 's|.*/||' | sort | tail -n 1)
# macOS and Linux spell "an hour ago" differently.
cutoff=$(date -u -v-1H +%Y%m%dT%H%M%SZ 2>/dev/null || date -u -d '1 hour ago' +%Y%m%dT%H%M%SZ)
if [[ -z $newest || ${newest%%_*} < $cutoff ]]; then
  alert "No new market data for over an hour. The collector may have stopped."
fi
