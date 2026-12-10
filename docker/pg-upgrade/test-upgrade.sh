#!/usr/bin/env bash
# Rehearse the PostgreSQL major upgrade (#845) with synthetic data: an old
# database is upgraded by the image built from ./Dockerfile, then the new
# server must accept a password login over the network (the web container's
# way in) and hold the same rows; a second run must do nothing; and the old
# image must still start on the untouched old folder (the way back).
#
#   docker/pg-upgrade/test-upgrade.sh <upgrade image> <old image> <new image>
set -euo pipefail

UPGRADE=$1 OLD_IMAGE=$2 NEW_IMAGE=$3
work=$(mktemp -d)
net="pgup-test-$$"
cleanup() {
    docker rm -f "$net-old" "$net-new" "$net-back" >/dev/null 2>&1 || true
    docker network rm "$net" >/dev/null 2>&1 || true
    # The folders belong to the containers' users: remove them from a container.
    docker run --rm -v "$work:/w" "$OLD_IMAGE" sh -c 'rm -rf /w/*' >/dev/null 2>&1 || true
    rmdir "$work" 2>/dev/null || true
}
trap cleanup EXIT
mkdir -p "$work/pg" "$work/backups"
docker network create "$net" >/dev/null
env=(-e POSTGRES_USER=openhangar -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=openhangar)

wait_ready() { until docker exec "$1" pg_isready -U openhangar >/dev/null 2>&1; do sleep 1; done; sleep 2; }
rows() {  # rows <container>: the test table's content, over TCP with the password
    docker run --rm --network "$net" -e PGPASSWORD=pw "$NEW_IMAGE" \
        psql -h "$1" -U openhangar -d openhangar -Atc "SELECT string_agg(name, ',' ORDER BY id) FROM flight_check"
}

docker run -d --name "$net-old" --network "$net" "${env[@]}" -v "$work/pg:/var/lib/postgresql" "$OLD_IMAGE" >/dev/null
wait_ready "$net-old"
docker exec "$net-old" psql -U openhangar -d openhangar -qc \
    "CREATE TABLE flight_check (id int PRIMARY KEY, name text); INSERT INTO flight_check SELECT g, 'f' || g FROM generate_series(1, 500) g; CREATE INDEX ON flight_check (name);"
if [ "${4:-}" = renamed ]; then
    roles_script="$(dirname "${BASH_SOURCE[0]}")/../managed-database/roles.sh"
    docker exec -i -e PGHOST=127.0.0.1 "$net-old" sh < "$roles_script"
    docker exec "$net-old" psql -X -U openhangar -d openhangar -Atc \
        'SELECT rolsuper FROM pg_roles WHERE rolname=current_user' | grep -qx f
fi
before=$(rows "$net-old")
docker stop "$net-old" >/dev/null

# A database still pinned to the old image: nothing done.
docker run --rm -e POSTGRES_USER=openhangar -e DB_IMAGE="$OLD_IMAGE" -v "$work/pg:/var/lib/postgresql" "$UPGRADE" \
    | grep -q "nothing to do" || { echo "FAIL: upgraded for a database pinned to the old image"; exit 1; }
folders=$(docker run --rm -v "$work/pg:/pg" "$OLD_IMAGE" ls /pg)
if printf '%s\n' "$folders" | grep -qx "$(printf '%s' "${NEW_IMAGE#postgres:}" | cut -d- -f1)"; then
    echo "FAIL: a new-version folder appeared for a database pinned to the old image"; exit 1
fi

# The backups folder belongs to the app: a symlink left in the note's place
# must be replaced, not written through (root, next to the database folder).
echo canary > "$work/pg/canary"
ln -s /var/lib/postgresql/canary "$work/backups/postgres-upgrade.json"
docker run --rm -e POSTGRES_USER=openhangar -e DB_IMAGE="$NEW_IMAGE" -v "$work/pg:/var/lib/postgresql" -v "$work/backups:/data/backups" "$UPGRADE"
[ "$(cat "$work/pg/canary")" = canary ] || { echo "FAIL: the note was written through a symlink"; exit 1; }
[ ! -L "$work/backups/postgres-upgrade.json" ] && test -s "$work/backups/postgres-upgrade.json" \
    || { echo "FAIL: no upgrade note"; exit 1; }
[ "$(stat -c %u "$work/pg/canary")" = "$(id -u)" ] || { echo "FAIL: the symlink's target was handed to the app"; exit 1; }

docker run -d --name "$net-new" --network "$net" "${env[@]}" -v "$work/pg:/var/lib/postgresql" "$NEW_IMAGE" >/dev/null
wait_ready "$net-new"
after=$(rows "$net-new")
[ "$before" = "$after" ] || { echo "FAIL: rows differ after the upgrade"; exit 1; }
docker stop "$net-new" >/dev/null

docker run --rm -e POSTGRES_USER=openhangar -v "$work/pg:/var/lib/postgresql" "$UPGRADE" | grep -q "nothing to upgrade" \
    || { echo "FAIL: a second run didn't recognise the upgraded database"; exit 1; }

docker run -d --name "$net-back" --network "$net" "${env[@]}" -v "$work/pg:/var/lib/postgresql" "$OLD_IMAGE" >/dev/null
wait_ready "$net-back"
[ "$(rows "$net-back")" = "$before" ] || { echo "FAIL: the old database changed"; exit 1; }
echo "OK: upgraded, same rows, second run a no-op, old database intact"
