#!/bin/bash
# Consistent online copy of the memory and board databases (SQLite backup API; safe while the service runs).
# Usage: snapshot.sh DATA_DIR SNAPSHOT_DIR [KEEP=14]. Restore: stop the service, copy a snapshot over the DB, start it.
set -e
D=${1:?data dir}; S=${2:?snapshot dir}; K=${3:-14}; T=$(date +%Y%m%d-%H%M); mkdir -p "$S"
for db in memory board; do
  [ -f "$D/$db.db" ] && python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$D/$db.db" "$S/$db-$T.db"
  ls -1t "$S"/$db-*.db 2>/dev/null | tail -n +$((K + 1)) | xargs -r rm -f
done
