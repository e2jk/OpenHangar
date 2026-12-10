#!/bin/sh
# Runs inside the pinned PostgreSQL image. The temporary superuser exists
# only inside the cutover transaction and never accepts a login.
set -eu
export PGPASSWORD="$POSTGRES_PASSWORD"
for attempt in $(seq 1 60); do
  if psql -X -w -h "$PGHOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc 'SELECT 1' >/dev/null 2>&1; then
    break
  fi
  if [ "$attempt" -eq 60 ]; then
    echo "Managed database did not accept the configured login." >&2
    exit 1
  fi
  sleep 2
done

psql -X -w -q -h "$PGHOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 <<'SQL'
\getenv app_role POSTGRES_USER
\getenv app_password POSTGRES_PASSWORD
SELECT current_user = :'app_role' AND EXISTS (
    SELECT 1 FROM pg_roles WHERE oid = 10 AND rolname = current_user AND rolsuper
) AS legacy, EXISTS (
    SELECT 1 FROM pg_roles WHERE oid = 10 AND rolname = 'openhangar_bootstrap_admin' AND rolsuper
) AND EXISTS (
    SELECT 1 FROM pg_roles r JOIN pg_database d ON d.datdba = r.oid
    WHERE d.datname = current_database() AND r.rolname = current_user
      AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
) AS ready
\gset
\if :ready
  \echo 'Managed database already uses its limited login.'
\elif :legacy
  BEGIN;
  SET LOCAL lock_timeout = '10s';
  SET LOCAL log_statement = 'none';
  SET LOCAL log_min_error_statement = 'panic';
  SELECT pg_advisory_xact_lock(7283910465);
  -- Revalidate after taking the lock. Refuse collisions rather than adopt
  -- a privileged role the operator may already use for another purpose.
  SELECT current_user = :'app_role' AND NOT EXISTS (
      SELECT 1 FROM pg_roles
      WHERE rolname IN ('openhangar_bootstrap_admin', 'openhangar_role_transition')
  ) AND NOT EXISTS (
      -- A blank password must keep the renamed role off the container
      -- network. Local loopback is not shared with the web container.
      SELECT 1 FROM pg_hba_file_rules
      WHERE error IS NOT NULL OR (
        type LIKE 'host%' AND auth_method NOT IN ('scram-sha-256','md5','password','reject')
        AND NOT COALESCE(
          (address = '127.0.0.1' AND netmask = '255.255.255.255')
          OR (address = '::1' AND netmask = 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'), false))
  ) AND COALESCE((
    -- The managed image's first socket rule admits all local users. A
    -- custom rule could strand the bootstrap admin after its password clears.
    SELECT auth_method = 'trust' AND 'all' = ANY(database) AND 'all' = ANY(user_name)
    FROM pg_hba_file_rules WHERE type = 'local' ORDER BY rule_number LIMIT 1
  ), false) AS clear
  \gset
  \if :clear
    CREATE ROLE openhangar_role_transition SUPERUSER NOLOGIN;
    SET SESSION AUTHORIZATION openhangar_role_transition;
    ALTER ROLE :"app_role" RENAME TO openhangar_bootstrap_admin;
    ALTER ROLE openhangar_bootstrap_admin PASSWORD NULL;
    CREATE ROLE :"app_role" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD :'app_password';
    SELECT format('ALTER DATABASE %I OWNER TO %I', current_database(), :'app_role')
    \gexec
    ALTER SCHEMA public OWNER TO :"app_role";
    SELECT format('ALTER %s %I.%I OWNER TO %I',
      CASE c.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
        WHEN 'm' THEN 'MATERIALIZED VIEW' WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END,
      n.nspname, c.relname, :'app_role')
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relowner = 10 AND c.relkind IN ('r','p','v','m','S','f')
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
        AND d.objid = c.oid AND d.deptype = 'e')
      AND (c.relkind != 'S' OR NOT EXISTS (
        SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
          AND d.objid = c.oid AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a','i')))
    ORDER BY c.relkind = 'S', c.oid
    \gexec
    SELECT format('ALTER %s %I.%I(%s) OWNER TO %I',
      CASE p.prokind WHEN 'a' THEN 'AGGREGATE' WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
      n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), :'app_role')
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public' AND p.proowner = 10
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass
        AND d.objid = p.oid AND d.deptype = 'e')
    \gexec
    SELECT format('ALTER %s %I.%I OWNER TO %I',
      CASE t.typtype WHEN 'd' THEN 'DOMAIN' ELSE 'TYPE' END,
      n.nspname, t.typname, :'app_role')
    FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
    WHERE n.nspname = 'public' AND t.typowner = 10
      AND (t.typrelid = 0 OR EXISTS (SELECT 1 FROM pg_class c WHERE c.oid = t.typrelid AND c.relkind = 'c'))
      AND NOT EXISTS (SELECT 1 FROM pg_type base WHERE base.typarray = t.oid)
      AND NOT EXISTS (SELECT 1 FROM pg_range r WHERE r.rngmultitypid = t.oid)
      AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_type'::regclass
        AND d.objid = t.oid AND d.deptype = 'e')
    \gexec
    RESET SESSION AUTHORIZATION;
    DROP ROLE openhangar_role_transition;
    COMMIT;
    -- The old password can no longer open bootstrap sessions. Retire
    -- already-connected backends holding that role too.
    SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity
    WHERE usesysid = 10 AND pid != pg_backend_pid() AND backend_type = 'client backend';
  \else
    \echo 'Managed role transition refused an existing role or authentication rule.'
    ROLLBACK;
  \endif
\endif
SQL

# Check the actual password-authenticated connection, not just pg_isready.
test "$(psql -X -w -h "$PGHOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc '
    SELECT count(*) FROM pg_roles r JOIN pg_database d ON d.datdba = r.oid
    WHERE d.datname = current_database() AND r.rolname = current_user
      AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
')" = 1 || { echo "Managed role setup refused the existing role state." >&2; exit 1; }
