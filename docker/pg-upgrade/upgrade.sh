#!/bin/sh
# Upgrade OpenHangar's database to a new PostgreSQL major version, in place,
# before the database container starts (#845). See ./Dockerfile.
#
# - nothing to do (a new install, or already upgraded): exit 0 at once;
# - the old version's database found and the new one missing: pg_upgrade it
#   into the new version's folder, copying (the old folder is left as it
#   was), with the old database's connection settings, then update the
#   planner statistics and leave a note for OpenHangar's admin page;
# - not enough disk space, or any step failing: exit non-zero, so the
#   database (and OpenHangar) don't start on an empty new database.
set -eu

ROOT=/var/lib/postgresql
OLD="$ROOT/$OLD_MAJOR/docker"
NEW="$ROOT/$NEW_MAJOR/docker"
NOTE_DIR="${OPENHANGAR_BACKUP_FOLDER:-/data/backups}"
SUPERUSER="${POSTGRES_USER:-postgres}"

log() { echo "openhangar-pg-upgrade: $*"; }

# Only when the database will run the new version: the compose files pass
# the database's image as DB_IMAGE. A .env still pinning the old version
# (OPENHANGAR_POSTGRES_IMAGE_TAG) keeps the database where it is; upgrading
# then would leave a copy the database never uses, and that stale copy
# would be the one a later switch starts on.
if [ -n "${DB_IMAGE:-}" ] && ! printf '%s' "$DB_IMAGE" | grep -Eq "(^|/)postgres:$NEW_MAJOR([-.@]|$)"; then
    log "the database image is $DB_IMAGE, not PostgreSQL $NEW_MAJOR: nothing to do."
    exit 0
fi

if [ -s "$NEW/PG_VERSION" ]; then
    log "PostgreSQL $NEW_MAJOR database present: nothing to upgrade."
    exit 0
fi
if [ ! -s "$OLD/PG_VERSION" ]; then
    log "no PostgreSQL $OLD_MAJOR database: nothing to upgrade (a new install)."
    exit 0
fi

# The copy needs about as much free space as the old database takes.
need_kb=$(du -sk "$OLD" | cut -f1)
free_kb=$(df -Pk "$ROOT" | awk 'NR == 2 { print $4 }')
if [ $((need_kb * 11 / 10 + 102400)) -gt "$free_kb" ]; then
    log "ERROR: upgrading needs about $((need_kb / 1024 + 100)) MB free next to the"
    log "database, and only $((free_kb / 1024)) MB are. Free some space and start again;"
    log "nothing was changed."
    exit 1
fi

# Discover the install role by its catalog identity. Managed installations
# may already have renamed it; the .env login then belongs to the web role.
_install_role() (
    local_socket=$(mktemp -d)
    chown postgres:postgres "$local_socket"
    old_bin=/usr/local/pg-old/bin
    started=false
    # shellcheck disable=SC2329 # Called by the EXIT trap in this subshell.
    cleanup() {
        if [ "$started" = true ]; then
            gosu postgres "$old_bin/pg_ctl" -D "$OLD" -m fast -w stop >/dev/null
        fi
        rmdir "$local_socket"
    }
    trap cleanup EXIT
    gosu postgres "$old_bin/pg_ctl" -D "$OLD" \
        -o "-c listen_addresses='' -k $local_socket" -w start >&2
    started=true
    for candidate in openhangar_bootstrap_admin "$SUPERUSER"; do
        if [ "$(gosu postgres "$old_bin/psql" -X -w -h "$local_socket" \
            -U "$candidate" -d template1 -Atc \
            'SELECT 1 FROM pg_roles WHERE oid = 10 AND rolname = current_user AND rolsuper' 2>/dev/null)" = 1 ]; then
            printf '%s\n' "$candidate"
            exit 0
        fi
    done
    log "ERROR: could not connect locally as the PostgreSQL installation role." >&2
    exit 1
)
SUPERUSER=$(_install_role)

log "upgrading the PostgreSQL $OLD_MAJOR database to $NEW_MAJOR ($((need_kb / 1024)) MB)."
work="$ROOT/$NEW_MAJOR"
mkdir -p "$NEW"
chown -R postgres:postgres "$work"
chmod 700 "$NEW"
# A failed attempt leaves a partial new folder: remove it, the old one is intact.
failed() {
    status=$?
    [ "$status" -eq 0 ] && return
    # Show why before removing the partial new folder (its logs go with it).
    for f in "$NEW"/pg_upgrade_output.d/*/log/*.log "$NEW"/log/*.log; do
        [ -f "$f" ] && { log "--- $f"; tail -n 20 "$f"; }
    done
    rm -rf "$NEW"
    log "upgrade failed: the PostgreSQL $OLD_MAJOR database is unchanged."
}
trap failed EXIT

# Same superuser, encoding and locale as the old database (the image's).
gosu postgres initdb --username="$SUPERUSER" --encoding=UTF8 \
    --locale="${LANG:-en_US.utf8}" -D "$NEW" >/dev/null
# The image's entrypoint sets these on a database it creates; initdb doesn't.
gosu postgres cp "$OLD/pg_hba.conf" "$NEW/pg_hba.conf"
echo "listen_addresses = '*'" >> "$NEW/postgresql.conf"

cd "$work"
gosu postgres pg_upgrade \
    --old-bindir=/usr/local/pg-old/bin --new-bindir=/usr/local/bin \
    --old-datadir="$OLD" --new-datadir="$NEW" \
    --username="$SUPERUSER" --copy

# pg_upgrade doesn't carry planner statistics over.
gosu postgres pg_ctl -D "$NEW" -o "-c listen_addresses=''" -w start >/dev/null
gosu postgres vacuumdb --username="$SUPERUSER" --all --analyze-in-stages --quiet
gosu postgres pg_ctl -D "$NEW" -m fast -w stop >/dev/null
rm -f "$work"/delete_old_cluster.sh
trap - EXIT

# A note for OpenHangar's admin page: the old database can be deleted once
# the upgraded one works (Configuration → Backups).
# The folder belongs to the app's user: written under a new name, then
# renamed over the note, so a symlink left there is replaced, never followed
# (this runs as root, next to the database folder).
if [ -d "$NOTE_DIR" ] && [ -w "$NOTE_DIR" ]; then
    note=$(mktemp "$NOTE_DIR/.postgres-upgrade.XXXXXX")
    printf '{"old_major": %s, "new_major": %s, "upgraded_at": "%s", "old_size_mb": %s, "old_folder": "%s"}\n' \
        "$OLD_MAJOR" "$NEW_MAJOR" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        "$((need_kb / 1024))" "$OLD_MAJOR" > "$note"
    chmod 644 "$note"
    # OpenHangar (uid 1000) removes it once the old database is deleted.
    chown -h 1000:1000 "$note" 2>/dev/null || true
    mv -f "$note" "$NOTE_DIR/postgres-upgrade.json"
fi
log "done: PostgreSQL $NEW_MAJOR now serves the upgraded database. The old one is"
log "kept in the postgres folder's $OLD_MAJOR/ subfolder until you delete it."
