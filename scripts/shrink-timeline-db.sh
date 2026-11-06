#!/usr/bin/env bash
#
# shrink-timeline-db.sh — compact an overgrown Cockatiel timeline database.
#
# The timeline DB keeps every chat row forever (by design), and turso 0.1.5 has
# no VACUUM, so the on-disk file never shrinks — even the noise-cull only frees
# pages it can't reclaim. After a long-running engine (and especially after a
# corruption recovery), the file can hold hundreds of MB of free/scratch pages.
#
# This script rewrites the DB into a compact file via sqlite3's `VACUUM INTO`
# (a non-destructive copy that reclaims all free space), verifies the result,
# then swaps it in. The original is preserved, never deleted.
#
# Run this with the engine STOPPED.
#
# usage: scripts/shrink-timeline-db.sh [path/to/cockatiel_data.db]

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB="${1:-$REPO_DIR/cockatiel_engine-rs/cockatiel_data.db}"

if ! command -v sqlite3 >/dev/null 2>&1; then
  echo "sqlite3 is required (it ships with macOS)." >&2
  exit 1
fi
if [ ! -f "$DB" ]; then
  echo "No database at: $DB" >&2
  exit 1
fi

# Refuse to run while the engine is up (same guard as repair-timeline-db.sh).
if pgrep -f "cockatiel-engine-rs" >/dev/null 2>&1; then
  echo "The engine is running (pgrep cockatiel-engine-rs) — stop it before compacting." >&2
  exit 1
fi
if [ -s "$DB-wal" ]; then
  echo "The WAL sidecar is non-empty — stop the engine before compacting." >&2
  exit 1
fi

BEFORE_SIZE="$(du -h "$DB" | cut -f1)"
STAMP="$(date +%Y%m%d-%H%M%S)"
TMP="$DB.compact.$STAMP"

echo "Compacting into $TMP (this can take a while on a large DB)..."
sqlite3 "$DB" "VACUUM INTO '$TMP';"

AFTER="$(sqlite3 "$TMP" 'PRAGMA integrity_check;' 2>&1 | head -1)"
if [ "$AFTER" != "ok" ]; then
  echo "Compaction produced an invalid file ($AFTER); leaving the original in place." >&2
  rm -f "$TMP"
  exit 1
fi

BACKUP="$DB.preshrink.$STAMP"
echo "integrity after: ok"
echo "Backing the original up to $BACKUP"
mv "$DB" "$BACKUP"
mv "$TMP" "$DB"
rm -f "$DB-wal" "$DB-shm"

AFTER_SIZE="$(du -h "$DB" | cut -f1)"
echo "Done: $BEFORE_SIZE -> $AFTER_SIZE. Restart Cockatiel. (The original is at $BACKUP; delete it once you're happy.)"
