#!/bin/sh
# Restore test of the LIKYLY database backup (run at least every quarter, and after any change
# to backup_database.sh). Restores the latest local dump (schema public) into a throwaway
# postgres:17-alpine container, then compares row counts with the production database.
# Production is only read. Prints one line to copy into the review register
# (conformite/politiques/05-registre-revues.md).
#
#   ~/app/likyly-backup/restore_test.sh            latest dump in ~/backups/likyly
#   ~/app/likyly-backup/restore_test.sh FILE.dump  a given dump (e.g. an off-site copy decrypted
#                                                 on the operator's machine with the private key)
set -eu

IMAGE=postgres:17-alpine
# Postgres 17 with pgvector: products.embedding is an extensions.vector column, as on Supabase.
TEST_IMAGE=pgvector/pgvector:pg17
DUMP="${1:-$(ls -1t "$HOME"/backups/likyly/likyly-*.dump 2>/dev/null | head -1)}"
[ -n "$DUMP" ] && [ -f "$DUMP" ] || { echo "ERROR: no dump found" >&2; exit 1; }
ENV_FILE="$HOME/app/recsys-env/application/api/.env"
DATABASE_URL=$(grep -E '^DATABASE_URL=' "$ENV_FILE" | head -1 | cut -d= -f2-)
export DATABASE_URL

NAME="likyly-restore-test-$$"
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$NAME" -e POSTGRES_PASSWORD=restore-test "$TEST_IMAGE" >/dev/null
i=0
until docker exec "$NAME" pg_isready -U postgres >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "ERROR: test database did not start" >&2; exit 1; }; sleep 1
done
sleep 2
# Supabase installs its extensions in the "extensions" schema.
docker exec "$NAME" psql -U postgres -d postgres -q -c "create schema extensions; create extension vector schema extensions;"

START=$(date +%s)
# Must restore without a single error.
if ! docker exec -i "$NAME" pg_restore -U postgres -d postgres --schema=public --no-owner --no-privileges --exit-on-error < "$DUMP"; then
  echo "RESULT: FAILED (pg_restore error above)"; exit 1
fi
SECONDS_TAKEN=$(( $(date +%s) - START ))

QUERY="select (select count(*) from public.clients), (select count(*) from public.products), (select count(*) from public.placements), (select count(*) from public.interactions)"
RESTORED=$(docker exec "$NAME" psql -U postgres -d postgres -At -F " " -c "$QUERY")
LIVE=$(docker run --rm -e DATABASE_URL "$IMAGE" psql "$DATABASE_URL" -At -F " " -c "$QUERY")

echo "dump: $DUMP ($(wc -c < "$DUMP") bytes), restored in ${SECONDS_TAKEN}s"
echo "restored (workspaces products placements events): $RESTORED"
echo "live now (workspaces products placements events): $LIVE"
set -- $RESTORED
[ "${1:-0}" -gt 0 ] && [ "${4:-0}" -gt 0 ] || { echo "RESULT: FAILED (empty tables after restore)"; exit 1; }
echo "RESULT: OK - $(date +%Y-%m-%d) restore test, dump $(basename "$DUMP"), ${SECONDS_TAKEN}s, $1 workspaces / $4 events restored (live: $LIVE; newer events since the dump are expected)"
