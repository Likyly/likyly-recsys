#!/bin/sh
# Daily backup of the LIKYLY database (Supabase Postgres 17: schemas public + auth).
#
# Installed on the droplet in ~/app/likyly-backup/ and run by the deployer's crontab:
#   45 3 * * * $HOME/app/likyly-backup/backup_database.sh >> $HOME/backups/likyly/backup.log 2>&1
# Exit codes: 0 OK; 3 local dump OK but the off-site copy failed; anything else: no valid backup.
#
# - pg_dump in custom format (-Fc) from a postgres:17-alpine container, checked with
#   pg_restore --list (the main tables must be in it) before it is kept;
# - local copy in ~/backups/likyly (directory 700, files 600), 14 days: immediate restore;
# - off-site copy on the OVH hosting by SFTP, ENCRYPTED with GnuPG to the "LIKYLY database
#   backups" public key (~/app/likyly-backup/likyly-backup-public.asc). The private key is not on
#   the droplet: it stays with the operator (password manager), so a copy stolen from OVH is
#   unreadable. Files: likyly-jour-01..31 (rolling month) and likyly-mois-01..12 (one per month,
#   overwritten a year later): nothing older than 13 months, as the retention policy requires.
#
# Configuration outside the repository:
#   ~/app/recsys-env/application/api/.env   DATABASE_URL (written by the deploy workflow)
#   ~/app/likyly-backup/backup.env          (optional) OVH_BACKUP_TARGET, OVH_BACKUP_DIR, BACKUP_SSH_KEY
#   Without backup.env, the OVH target of ~/app/romkade-cloud/backup.env and ~/.ssh/romkade_backup
#   are reused (same OVH hosting). Without an OVH target at all, only the local copy is made.
#
# Restore test: restore_test.sh (same folder), at least every quarter.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
LOCAL_DIR="$HOME/backups/likyly"
KEEP_DAYS=14
IMAGE=postgres:17-alpine
PUBKEY="$HERE/likyly-backup-public.asc"
ENV_FILE="$HOME/app/recsys-env/application/api/.env"

# Only DATABASE_URL is read from the API's env file.
DATABASE_URL=$(grep -E '^DATABASE_URL=' "$ENV_FILE" | head -1 | cut -d= -f2-)
[ -n "$DATABASE_URL" ] || { echo "ERROR: DATABASE_URL not found in $ENV_FILE" >&2; exit 1; }
export DATABASE_URL

if [ -f "$HERE/backup.env" ]; then
  . "$HERE/backup.env"
elif [ -f "$HOME/app/romkade-cloud/backup.env" ]; then
  . "$HOME/app/romkade-cloud/backup.env"
  unset OVH_BACKUP_DIR
fi
DIR="${OVH_BACKUP_DIR:-backups/likyly-db}"
KEY="${BACKUP_SSH_KEY:-$HOME/.ssh/romkade_backup}"

umask 077
mkdir -p "$LOCAL_DIR"
chmod 700 "$LOCAL_DIR"
STAMP=$(date +%Y%m%d-%H%M%S)
OUT="$LOCAL_DIR/likyly-$STAMP.dump"
TMP="$OUT.tmp"
ENC="$OUT.gpg"
BATCH="$OUT.batch"
GNUPGHOME=$(mktemp -d)
export GNUPGHOME
trap 'rm -rf "$TMP" "$BATCH" "$ENC" "$GNUPGHOME"' EXIT

echo "$(date -Iseconds) start"
docker run --rm -e DATABASE_URL "$IMAGE" \
  sh -c 'pg_dump "$DATABASE_URL" -Fc --schema=public --schema=auth --no-owner --no-privileges' > "$TMP"

# Check: the dump must be readable and hold the main tables.
TOC=$(docker run --rm -i "$IMAGE" pg_restore --list < "$TMP")
for t in "public clients" "public interactions" "public products" "public placements" "auth users"; do
  echo "$TOC" | grep -q "TABLE DATA $t " || { echo "ERROR: table $t missing from the dump" >&2; exit 1; }
done
COUNTS=$(docker run --rm -e DATABASE_URL "$IMAGE" psql "$DATABASE_URL" -At -F " " -c \
  "select (select count(*) from public.clients), (select count(*) from public.interactions), (select count(*) from auth.users)")
set -- $COUNTS
mv "$TMP" "$OUT"
echo "$(date -Iseconds) local dump: $OUT ($(wc -c < "$OUT") bytes) - $1 workspace(s), $2 event(s), $3 account(s)"

# Local rotation: only our own dumps, older than KEEP_DAYS days.
find "$LOCAL_DIR" -maxdepth 1 -name 'likyly-*.dump' -mtime +"$KEEP_DAYS" -exec rm -f {} +

if [ -z "${OVH_BACKUP_TARGET:-}" ]; then
  echo "$(date -Iseconds) no OVH target configured: local copy only"
  exit 0
fi

gpg --batch --quiet --import "$PUBKEY"
gpg --batch --quiet --trust-model always --encrypt --recipient "LIKYLY database backups" --output "$ENC" "$OUT"

DAY="likyly-jour-$(date +%d).dump.gpg"
{
  echo "-mkdir $(dirname "$DIR")"
  echo "-mkdir $DIR"
  echo "put $ENC $DIR/$DAY"
  echo "chmod 600 $DIR/$DAY"
  if [ "$(date +%d)" = "01" ]; then
    MONTH="likyly-mois-$(date +%m).dump.gpg"
    echo "put $ENC $DIR/$MONTH"
    echo "chmod 600 $DIR/$MONTH"
  fi
} > "$BATCH"
if ! sftp -q -b "$BATCH" -i "$KEY" -o BatchMode=yes -o IdentitiesOnly=yes "$OVH_BACKUP_TARGET" >/dev/null; then
  echo "ERROR: OVH upload failed (the local copy is kept: $OUT)" >&2
  exit 3
fi
echo "$(date -Iseconds) sent (encrypted): $DIR/$DAY"
