#!/usr/bin/env bash
set -euo pipefail
umask 077
: "${DATABASE_URL:?DATABASE_URL is required}"
: "${BACKUP_PASSPHRASE:?BACKUP_PASSPHRASE is required}"
[[ ${#BACKUP_PASSPHRASE} -ge 32 && "$BACKUP_PASSPHRASE" != *$'\n'* ]] || exit 2
export DATABASE_URL="${DATABASE_URL/+asyncpg/}"
export MSYS_NO_PATHCONV=1
image=postgres:16-alpine
mkdir -p backups
archive="backups/leadpulse-$(date -u +%Y%m%dT%H%M%SZ)-$$.dump.gpg"
gpg_batch() {
    gpg --batch --pinentry-mode loopback --passphrase-fd 3 --no-symkey-cache "$@" 3<<<"$BACKUP_PASSPHRASE"
}
# Run pg_dump in its own process namespace. Never emit the connection string or dump on errors.
docker run --rm --network "${BACKUP_NETWORK:-bridge}" -e DATABASE_URL "$image" \
    sh -c 'exec pg_dump --format=custom --no-privileges --no-owner "$DATABASE_URL" 2>/dev/null' |
    gpg_batch --symmetric --cipher-algo AES256 --output "$archive"
# Cold restore into an isolated throwaway server with no published port.
target=$(docker run -d --rm --network none -e POSTGRES_HOST_AUTH_METHOD=trust "$image")
trap 'docker stop -t 5 "$target" >/dev/null' EXIT
for attempt in {1..60}; do
    if docker exec "$target" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
    sleep 1
done
docker exec "$target" createdb -U postgres restore_test
gpg_batch --decrypt "$archive" |
    docker exec -i "$target" pg_restore --exit-on-error --no-owner --no-privileges -U postgres -d restore_test 2>/dev/null
docker exec "$target" psql -X -U postgres -d restore_test -v ON_ERROR_STOP=1 \
    -c 'SELECT version_num FROM alembic_version; SELECT count(*) FROM callback_requests;' >/dev/null
echo "Encrypted backup restored and schema checked."
