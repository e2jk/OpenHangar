#!/usr/bin/env bash
# Disposable PostgreSQL 19 rehearsal of a managed role cutover and first boot.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$(mktemp -d)"
PROJECT="oh-managed-roles-$$"
compose=(docker compose --project-name "$PROJECT" --file "$WORK/compose.yml" --env-file "$WORK/.env")
cleanup() {
  "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -r -- "$WORK"
}
trap cleanup EXIT
wait_for_job() {
  local container status
  container="$("${compose[@]}" ps --all --quiet "$1")" || return 1
  [ -n "$container" ] || return 1
  status="$(timeout 180 docker wait "$container")" || return 1
  [ "$status" = 0 ]
}
mkdir "$WORK/openhangar-managed"
cat > "$WORK/.env" <<'ENV'
TEST_POSTGRES_USER=openhangar
TEST_POSTGRES_PASSWORD=local-rehearsal-password
TEST_POSTGRES_DB=openhangar
ENV
cat > "$WORK/compose.yml" <<'YAML'
include:
  - openhangar-managed/database.yml
networks:
  test-backend:
    internal: true
services:
  test-web:
    image: postgres:19-alpine
    environment:
      PGPASSWORD: ${TEST_POSTGRES_PASSWORD}
    networks:
      - test-backend
    depends_on:
      oh-role-rehearsal-db:
        condition: service_healthy
    entrypoint:
      - psql
      - -X
      - -h
      - oh-role-rehearsal-db
      - -U
      - ${TEST_POSTGRES_USER}
      - -d
      - ${TEST_POSTGRES_DB}
      - -v
      - ON_ERROR_STOP=1
      - -Atc
      - SELECT rolsuper FROM pg_roles WHERE rolname = current_user
YAML
managed="$WORK/openhangar-managed/database.yml"
header=(web=test-web name=oh-role-rehearsal env=TEST data=./postgres backups=./backups networks=test-backend)
bash "$HERE/openhangar-database.sh" new "${header[@]}" \
  | sed 's|../postgres:/var/lib/postgresql|rehearsal-data:/var/lib/postgresql|' > "$WORK/current.yml"
printf '\nvolumes:\n  rehearsal-data:\n' >> "$WORK/current.yml"
# Create a legacy managed PG19 cluster using the same volume and app
# credentials, with default image entrypoint and no role step.
head -n 1 "$WORK/current.yml" > "$managed"
cat >> "$managed" <<'YAML'
services:
  oh-role-rehearsal-db:
    image: postgres:19-alpine
    environment:
      POSTGRES_DB: ${TEST_POSTGRES_DB}
      POSTGRES_USER: ${TEST_POSTGRES_USER}
      POSTGRES_PASSWORD: ${TEST_POSTGRES_PASSWORD}
    volumes:
      - rehearsal-data:/var/lib/postgresql
    networks:
      - test-backend
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -q -h 127.0.0.1 -U $$POSTGRES_USER -d $$POSTGRES_DB"]
      interval: 1s
      timeout: 2s
      retries: 30
volumes:
  rehearsal-data:
YAML
cp "$managed" "$WORK/legacy.yml"
root_hash=$(sha256sum "$WORK/compose.yml" "$WORK/.env")
"${compose[@]}" up -d --wait --wait-timeout 60 oh-role-rehearsal-db
"${compose[@]}" exec -T oh-role-rehearsal-db psql -X -U openhangar -d openhangar -v ON_ERROR_STOP=1 <<'SQL'
CREATE TYPE public.test_kind AS ENUM ('seed');
CREATE DOMAIN public.test_label AS text;
CREATE TABLE public.test_table (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind public.test_kind NOT NULL DEFAULT 'seed'
);
CREATE SEQUENCE public.test_loose_sequence;
CREATE VIEW public.test_view AS SELECT id FROM public.test_table;
CREATE MATERIALIZED VIEW public.test_materialized AS SELECT id FROM public.test_table;
CREATE FUNCTION public.test_count() RETURNS bigint LANGUAGE SQL AS 'SELECT count(*) FROM public.test_table';
INSERT INTO public.test_table DEFAULT VALUES;
SQL
"${compose[@]}" exec -T oh-role-rehearsal-db pg_dump -U openhangar -d openhangar --no-owner --no-acl > "$WORK/legacy.sql"

# An existing role with the reserved name must block the transition
# without renaming or demoting the live application login.
"${compose[@]}" exec -T oh-role-rehearsal-db psql -X -U openhangar -d openhangar \
  -v ON_ERROR_STOP=1 -c 'CREATE ROLE openhangar_bootstrap_admin NOLOGIN'
cp "$WORK/current.yml" "$managed"
"${compose[@]}" up -d oh-role-rehearsal-db oh-role-rehearsal-db-roles
if wait_for_job oh-role-rehearsal-db-roles; then
  echo 'Role transition should refuse the already occupied administrator name.' >&2
  exit 1
fi
cp "$WORK/legacy.yml" "$managed"
"${compose[@]}" up -d --wait --wait-timeout 60 oh-role-rehearsal-db
"${compose[@]}" exec -T oh-role-rehearsal-db psql -X -U openhangar -d openhangar \
  -Atc "SELECT rolsuper FROM pg_roles WHERE oid=10 AND rolname=current_user" | grep -qx t
"${compose[@]}" exec -T oh-role-rehearsal-db psql -X -U openhangar -d openhangar \
  -v ON_ERROR_STOP=1 -c 'DROP ROLE openhangar_bootstrap_admin'

cp "$WORK/current.yml" "$managed"
"${compose[@]}" up -d oh-role-rehearsal-db oh-role-rehearsal-db-roles
wait_for_job oh-role-rehearsal-db-roles
"${compose[@]}" up -d --wait --wait-timeout 120 oh-role-rehearsal-db
"${compose[@]}" run --rm --no-deps test-web | grep -qx f
test "$(sha256sum "$WORK/compose.yml" "$WORK/.env")" = "$root_hash"
"${compose[@]}" exec -T oh-role-rehearsal-db psql -X -U openhangar_bootstrap_admin -d openhangar   -Atc "SELECT rolsuper AND rolpassword IS NULL FROM pg_authid WHERE oid=10 AND rolname='openhangar_bootstrap_admin'" | grep -qx t

app_psql() {
  # shellcheck disable=SC2016 # Expanded inside the container.
  "${compose[@]}" exec -T oh-role-rehearsal-db sh -c 'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -w -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 "$@"' sh "$@"
}
app_psql -Atc 'INSERT INTO public.test_table DEFAULT VALUES RETURNING id' | grep -qx 2
app_psql -Atc 'SELECT public.test_count()' | grep -qx 2
app_psql -Atc "SELECT nextval('public.test_loose_sequence')" | grep -qx 1
app_psql -c 'REFRESH MATERIALIZED VIEW public.test_materialized'
app_psql -c 'CREATE TABLE public.migration_probe (value text)'
# shellcheck disable=SC2016 # Expanded inside the container.
"${compose[@]}" exec -T oh-role-rehearsal-db sh -c 'export PGPASSWORD="$POSTGRES_PASSWORD"; exec pg_dump -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --no-acl' > "$WORK/limited.sql"
app_psql -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'
app_psql < "$WORK/limited.sql" >/dev/null
app_psql -Atc 'SELECT count(*) FROM public.test_table' | grep -qx 2
app_psql -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;'
app_psql < "$WORK/legacy.sql" >/dev/null
app_psql -Atc 'SELECT count(*) FROM public.test_table' | grep -qx 1

"${compose[@]}" up -d --force-recreate oh-role-rehearsal-db-roles
wait_for_job oh-role-rehearsal-db-roles
"${compose[@]}" run --rm --no-deps test-web | grep -qx f
cp "$WORK/legacy.yml" "$managed"
"${compose[@]}" up -d --wait --wait-timeout 60 oh-role-rehearsal-db
"${compose[@]}" run --rm --no-deps test-web | grep -qx f

"${compose[@]}" down -v --remove-orphans
cp "$WORK/current.yml" "$managed"
"${compose[@]}" up -d
wait_for_job oh-role-rehearsal-db-roles
wait_for_job test-web
"${compose[@]}" logs --no-log-prefix test-web | grep -qx f
test "$(sha256sum "$WORK/compose.yml" "$WORK/.env")" = "$root_hash"
printf '%s\n' 'Managed PostgreSQL role rehearsal passed.'
