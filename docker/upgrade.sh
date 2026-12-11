#!/usr/bin/env bash
# docker/upgrade.sh — pull the latest OpenHangar image and recreate the container.
#
# Run by docker/openhangar-launcher.sh, never directly from a folder the
# container can write to. Recommended cron setup — every minute, to catch the
# trigger file promptly:
#   * * * * * /opt/openhangar/openhangar-launcher.sh upgrade >> /opt/openhangar/openhangar-upgrade.log 2>&1
#
# The launcher verifies the image's signature, copies this script out of it
# and runs it with OPENHANGAR_SCRIPT_DIR (the folder holding .env) and
# OPENHANGAR_UPGRADE_HOST_DIR (the upgrade bind-mount folder) set.
# The script auto-detects which compose service owns the upgrade directory
# (safe when multiple OpenHangar instances share the same host) and reads the
# current image from the container itself — no hardcoded names or env-var keys.
#
# The upgrade folder is writable from the container: nothing here reads a
# file from it or writes through a path in it. Status files and the published
# copy of the log are written as new files renamed into place (a link the
# container left at that name is replaced, never followed); the full log
# stays next to .env, on the host side.
#
# NOTE: All logic is wrapped in main() so that bash parses the entire function
# body before execution begins.  This prevents the "read past file offset" bug
# that occurs when the container start overwrites this bind-mounted script mid-
# run with a new (different-length) version.
#
set -euo pipefail

main() {

# ── Parse arguments ────────────────────────────────────────────────────────────
DEBUG=0
for arg in "$@"; do
  case "$arg" in
    --debug) DEBUG=1 ;;
    *) echo "Unknown argument: ${arg}" >&2; exit 1 ;;
  esac
done

# Save fd 3 = original stderr so dbg() survives the ">>${LOG} 2>&1" redirect
# used around the pull/recreate block further below.
exec 3>&2
dbg() { [ "${DEBUG}" -eq 1 ] && echo "[DBG] $*" >&3 || true; }

# ── Locate script and upgrade directory ───────────────────────────────────────
SCRIPT_DIR="${OPENHANGAR_SCRIPT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
dbg "SCRIPT_DIR : ${SCRIPT_DIR}"

if [ -n "${OPENHANGAR_UPGRADE_HOST_DIR:-}" ]; then
  UPGRADE_DIR="${OPENHANGAR_UPGRADE_HOST_DIR}"
  dbg "UPGRADE_DIR: ${UPGRADE_DIR} (from the launcher)"
# When run from the cron copy outside the bind-mount dir (e.g. prod/upgrade.sh
# instead of prod/upgrade/upgrade.sh), the trigger files live one level down.
elif [ -d "${SCRIPT_DIR}/upgrade" ]; then
  UPGRADE_DIR="${SCRIPT_DIR}/upgrade"
  dbg "UPGRADE_DIR: ${UPGRADE_DIR} (upgrade/ subdirectory of SCRIPT_DIR)"
else
  UPGRADE_DIR="${SCRIPT_DIR}"
  dbg "UPGRADE_DIR: ${UPGRADE_DIR} (same as SCRIPT_DIR)"
fi

TRIGGER="${UPGRADE_DIR}/trigger"
RUNNING="${UPGRADE_DIR}/trigger.running"
DONE="${UPGRADE_DIR}/trigger.done"
FAILED="${UPGRADE_DIR}/trigger.failed"
# The full log lives on the host side (next to .env); a copy is published to
# the upgrade folder after each run.
LOG="${SCRIPT_DIR}/openhangar-upgrade.log"
PUBLISHED_LOG="${UPGRADE_DIR}/upgrade.log"

# Write $2 to $1 in the upgrade folder: a new file renamed into place.
_publish() {
  local tmp
  tmp="$(mktemp "${UPGRADE_DIR}/.publish.XXXXXX")"
  printf '%s\n' "$2" > "${tmp}"
  mv -fT "${tmp}" "$1" || rm -f "${tmp}"
}

dbg "TRIGGER    : ${TRIGGER} ($([ -f "${TRIGGER}" ] && echo "FOUND" || echo "not found"))"

# ── Deleting the database kept from before a PostgreSQL upgrade (#845) ──────
# The app asks for it, from the admin's confirmation, with an empty file of
# that fixed name; its content is never read. Everything else is worked out
# here: the container owning this upgrade folder, the database container of
# the same compose project, the host folder mounted at /var/lib/postgresql,
# and the version that database runs. Only folders of older versions are
# deleted, and only once the running version's own database is there.
CLEANUP="${UPGRADE_DIR}/cleanup-postgres"
_cleanup_postgres() {
  local web project dbhost db src running name deleted=0
  web="$(docker ps -q 2>/dev/null | while read -r cid; do
    docker inspect "$cid" --format '{{range .Mounts}}{{.Source}}|{{end}}' 2>/dev/null \
      | tr '|' '\n' | grep -qxF "${UPGRADE_DIR}" && { echo "$cid"; break; }
  done)"
  [ -n "${web}" ] || { echo "cleanup: no running container mounts ${UPGRADE_DIR}"; return 1; }
  project="$(docker inspect "${web}" --format '{{index .Config.Labels "com.docker.compose.project"}}')"
  # This instance's database: the host in the web container's database URL
  # (several instances may share the compose project), matched to a
  # container's compose service name or hostname.
  dbhost="$(docker inspect "${web}" --format '{{range .Config.Env}}{{println .}}{{end}}' \
    | sed -n 's|^OPENHANGAR_DATABASE_URL=[^@]*@\([^:/]*\).*|\1|p' | head -1)"
  [ -n "${dbhost}" ] || { echo "cleanup: no database host in the web container's settings"; return 1; }
  db="$(docker ps -q --filter "label=com.docker.compose.project=${project}" | while read -r cid; do
    docker inspect "$cid" --format '{{index .Config.Labels "com.docker.compose.service"}} {{.Config.Hostname}}' \
      | tr ' ' '\n' | grep -qxF "${dbhost}" || continue
    docker inspect "$cid" --format '{{range .Mounts}}{{.Destination}}|{{end}}' \
      | tr '|' '\n' | grep -qxF /var/lib/postgresql && { echo "$cid"; break; }
  done)"
  [ -n "${db}" ] || { echo "cleanup: no running database container in ${project}"; return 1; }
  src="$(docker inspect "${db}" --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Source}}{{end}}{{end}}')"
  # The version the database image runs, from its configuration (PG_MAJOR,
  # set by the official image): not a file the database's own user could
  # write.
  running="$(docker inspect "${db}" --format '{{range .Config.Env}}{{println .}}{{end}}' \
    | sed -n 's/^PG_MAJOR=\([0-9]*\)$/\1/p' | head -1)"
  [ -n "${running}" ] && [ -d "${src}" ] || { echo "cleanup: database folder or version unknown"; return 1; }
  # Read through the database image too: the files belong to its user.
  for name in $(docker run --rm --entrypoint ls -v "${src}:/pg:ro" "$(docker inspect -f '{{.Image}}' "${db}")" /pg); do
    [[ "${name}" =~ ^[0-9]+$ ]] && [ "${name}" -lt "${running}" ] || continue
    docker run --rm --entrypoint test -v "${src}:/pg:ro" "$(docker inspect -f '{{.Image}}' "${db}")" \
      -s "/pg/${running}/docker/PG_VERSION" || { echo "cleanup: no PostgreSQL ${running} database, nothing deleted"; return 1; }
    echo "cleanup: deleting the PostgreSQL ${name} database kept in ${src}/${name}"
    docker run --rm --entrypoint rm -v "${src}:/pg" "$(docker inspect -f '{{.Image}}' "${db}")" -rf -- "/pg/${name}"
    deleted=1
  done
  # The note the app shows; the app's own user owns it.
  docker exec "${web}" sh -c 'rm -f "${OPENHANGAR_BACKUP_FOLDER:-/data/backups}/postgres-upgrade.json"'
  [ "${deleted}" -eq 1 ] || echo "cleanup: no older database left to delete"
}
if [ -f "${CLEANUP}" ]; then
  rm -f "${CLEANUP}"
  _cleanup_postgres >>"${LOG}" 2>&1 || echo "cleanup of the old PostgreSQL database failed: see ${LOG}" >&3
fi

# Nothing to do if no trigger file exists
[ -f "${TRIGGER}" ] || { dbg "No trigger file — nothing to do."; exit 0; }

# Atomic rename prevents a second cron tick from double-triggering
mv -fT "${TRIGGER}" "${RUNNING}"
dbg "Trigger renamed to trigger.running."

# ── Locate .env / docker-compose.yml ─────────────────────────────────────────
COMPOSE_DIR="${SCRIPT_DIR}"
while [ "${COMPOSE_DIR}" != "/" ] && [ ! -f "${COMPOSE_DIR}/.env" ]; do
  COMPOSE_DIR="$(dirname "${COMPOSE_DIR}")"
done
[ -f "${COMPOSE_DIR}/.env" ] || { echo "ERROR: .env not found in any parent directory"; exit 1; }
ENV_FILE="$(readlink -f "${COMPOSE_DIR}/.env")"
dbg "COMPOSE_DIR: ${COMPOSE_DIR}"
dbg "ENV_FILE   : ${ENV_FILE}"

# Read optional overrides from .env; returns empty string (not a failure) when
# the key is absent — grep exits 1 on no match and pipefail would abort otherwise.
_env_val() { grep -E "^${1}=" "${ENV_FILE}" 2>/dev/null | cut -d= -f2 | tr -d "\"'" | head -1 || true; }

# Auto-detect which compose service owns this upgrade dir by comparing the host-
# side mount source paths reported by docker inspect.  Matching on the host path
# (not the container-internal /data/upgrade) is essential when multiple
# OpenHangar instances run on the same host: each instance has a distinct source
# directory so the lookup is unambiguous.
_detect_service() {
  docker ps -a --format '{{.ID}}' 2>/dev/null | while read -r cid; do
    if docker inspect "$cid" \
        --format '{{range .Mounts}}{{.Source}}|{{end}}' 2>/dev/null \
        | tr '|' '\n' | grep -qxF "${UPGRADE_DIR}"; then
      docker inspect "$cid" \
        --format '{{index .Config.Labels "com.docker.compose.service"}}' 2>/dev/null
      return
    fi
  done
}

# A bare 12- or 64-char hex string is a Docker image ID, never a real
# "repo:tag" reference. `docker ps`/`{{.Image}}` reports the original tag for
# a container only as long as that tag still points, locally, to the exact
# image the container is running — if some other process on the host (e.g.
# a second OpenHangar instance sharing the same image tag) has since moved
# the tag to a different digest, Docker silently reports the bare image ID
# instead, which `docker pull` cannot resolve against a registry.
_looks_like_image_ref() {
  [[ -n "$1" && ! "$1" =~ ^[0-9a-f]{12}$ && ! "$1" =~ ^[0-9a-f]{64}$ ]]
}

# Auto-detect the image used by a compose service from the container metadata.
_detect_image() {
  local ref
  ref="$(docker ps -a \
    --filter "label=com.docker.compose.service=${1}" \
    --format '{{.Image}}' 2>/dev/null | head -1)"
  _looks_like_image_ref "${ref}" && echo "${ref}"
}

# ── Resolve SERVICE ───────────────────────────────────────────────────────────
SERVICE="$(_env_val OPENHANGAR_SERVICE)"
if [ -n "${SERVICE}" ]; then
  dbg "SERVICE    : ${SERVICE} (OPENHANGAR_SERVICE from .env)"
else
  SERVICE="$(_detect_service)"
  if [ -n "${SERVICE}" ]; then
    dbg "SERVICE    : ${SERVICE} (auto-detected via docker inspect mount source)"
  else
    SERVICE="openhangar-web"
    dbg "SERVICE    : ${SERVICE} (built-in default — detection found nothing)"
  fi
fi

# ── Resolve IMAGE ─────────────────────────────────────────────────────────────
IMAGE="$(_env_val OPENHANGAR_IMAGE)"
if [ -n "${IMAGE}" ]; then
  dbg "IMAGE      : ${IMAGE} (OPENHANGAR_IMAGE from .env)"
else
  IMAGE="$(_detect_image "${SERVICE}")"
  if [ -n "${IMAGE}" ]; then
    dbg "IMAGE      : ${IMAGE} (auto-detected from container)"
  else
    IMAGE="ghcr.io/e2jk/openhangar:latest"
    dbg "IMAGE      : ${IMAGE} (built-in default — detection found nothing usable)"
  fi
fi

dbg "LOG        : ${LOG}"

# In debug mode, log() writes to both the log file (via the block redirect) and
# the terminal (fd 3 = saved original stderr).
if [ "${DEBUG}" -eq 1 ]; then
  log() { local m="[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; echo "${m}"; echo "${m}" >&3; }
else
  log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }
fi

# cosign verifies the SHA256 *digest* CI signed, never the floating tag —
# verifying a tag would leave a window (docker pull ... resolve digest ...
# verify) where the registry could serve a different image between the pull
# and the check. --certificate-identity-regexp pins verification to this
# repo's own ci.yml workflow, under every ref ci.yml's own publish_now logic
# can actually publish from:
#   refs/pull/<N>/merge — the ship/renovate PR that builds and
#     tests the exact image before it's published (the OIDC certificate
#     encodes the PR number, not the source branch name, since GitHub
#     doesn't expose the head ref in the SAN).
#   refs/tags/v* — a version-tag push.
#   refs/heads/main — a workflow_dispatch run targeting main: a human
#     manually re-running CI, or image-scan.yml's own auto-triggered
#     rebuild after finding a fixable CVE in the published image (see
#     .github/workflows/image-scan.yml) — a genuine publish_now=true
#     signing run, not "merging to main is a no-op" as this comment used
#     to assume before that auto-rebuild path existed.
# A signature from anywhere else (a fork, a different workflow, a
# compromised registry credential pushing under a stolen identity) is
# refused.
_verify_image_signature() {
  local image_ref="$1"
  # cron runs this script with a minimal PATH (typically just /usr/bin:/bin)
  # that usually excludes /usr/local/bin — where cosign ends up per our own
  # install instructions (docs/self-hosting.md) and most manual-install
  # guides upstream. Rather than requiring every self-hoster to edit their
  # crontab's PATH, fall back to that one well-known absolute path before
  # giving up. Deliberately narrow (not a broad multi-directory search):
  # this is the exact location we tell people to install it to, so it's the
  # only fallback that's actually load-bearing on our own documentation.
  local cosign_bin="cosign"
  if ! command -v cosign >/dev/null 2>&1; then
    if [ -x /usr/local/bin/cosign ]; then
      cosign_bin="/usr/local/bin/cosign"
    else
      # Refused unless explicitly allowed: an unverified image is run with
      # the database and every secret of the instance.
      if [ "$(_env_val OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE)" = "1" ]; then
        log "WARNING: cosign is not installed — upgrading WITHOUT verifying the image (OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE=1)."
        return 0
      fi
      log "ERROR: cosign is not installed, so the image cannot be verified: upgrade refused."
      log "Install cosign (https://docs.sigstore.dev/cosign/system_config/installation/), or set OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE=1 in .env to upgrade without verification."
      return 1
    fi
  fi
  local digest_ref
  digest_ref="$(docker image inspect "${image_ref}" --format '{{index .RepoDigests 0}}' 2>/dev/null || echo "")"
  if [ -z "${digest_ref}" ]; then
    if [ "$(_env_val OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE)" = "1" ]; then
      log "WARNING: no registry digest for ${image_ref} — upgrading WITHOUT verifying it (OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE=1)."
      return 0
    fi
    log "ERROR: could not resolve a digest reference for ${image_ref}, so it cannot be verified: upgrade refused."
    return 1
  fi
  log "Verifying image signature (cosign) for ${digest_ref}..."
  if "${cosign_bin}" verify \
      --certificate-oidc-issuer https://token.actions.githubusercontent.com \
      --certificate-identity-regexp '^https://github\.com/e2jk/OpenHangar/\.github/workflows/ci\.yml@refs/(pull/[0-9]+/merge|tags/v.*|heads/main)$' \
      "${digest_ref}" >/dev/null 2>&1; then
    log "Signature verified."
    SIGNATURE_VERIFIED=true
    return 0
  fi
  log "ERROR: cosign signature verification FAILED for ${digest_ref} — this image was not signed by this repository's CI. Aborting upgrade; the currently running container is left untouched."
  return 1
}

# ── The managed databases (docs/self-hosting.md, The managed database) ──────
# docker-compose.yml may include openhangar-managed/<name>.yml files, one per
# OpenHangar instance sharing it (the file's first line names its web
# service). Each upgrade regenerates all of them from the verified image's
# template, so the instances of one compose folder move to a new PostgreSQL
# version together. For each file that changed: a backup of that instance
# first (through its own web service), then the new file, then its database
# is started (its db-upgrade service runs before it). If that fails, its
# previous file goes back and its database restarts as it was (the upgrade
# leaves the old database folder untouched until the admin deletes it).
# Restart any other web service stopped for its role transition. The
# web service that triggered the upgrade is recreated at the end.
_managed_database_file() {  # _managed_database_file <file> <image> <work dir>
  local file="$1" image="$2" work="$3" header web name new
  header="$(head -n 1 "${file}")"
  web="$(sed -n 's/.* web=\([^ ]*\).*/\1/p' <<< "${header}")"
  name="$(sed -n 's/.* name=\([^ ]*\).*/\1/p' <<< "${header}")"
  new="${work}/${file##*/}"
  # The image's own script writes it, in a container with nothing but the
  # file to read: no network, no capabilities, read-only.
  if ! docker run --rm --network none --read-only --cap-drop ALL \
       --security-opt no-new-privileges:true \
       --volume "${file}:/managed.yml:ro" --entrypoint bash "${image}" \
       /usr/local/share/openhangar/managed-database/openhangar-database.sh render /managed.yml > "${new}"; then
    log "ERROR: could not regenerate ${file##*/}: left as it is."
    return 1
  fi
  cmp -s "${new}" "${file}" && return 0
  log "The database part of this release changed (${file##*/}): backing up ${web} first."
  if ! docker compose --file "${COMPOSE_DIR}/docker-compose.yml" --env-file "${ENV_FILE}" \
       exec -T "${web}" flask backup-now; then
    log "ERROR: the backup of ${web} failed: ${name}-db is left as it is."
    return 1
  fi
  cp -p "${file}" "${file}.previous" || return 1
  local roles="" stopped_web=false
  if grep -Fqx "  ${name}-db-roles:" "${new}"; then
    roles="${name}-db-roles"
    if ! grep -Fqx "  ${roles}:" "${file}"; then
      if ! docker compose --file "${COMPOSE_DIR}/docker-compose.yml" --env-file "${ENV_FILE}" \
           stop "${web}"; then
        log "ERROR: could not stop ${web} for its database role transition."
        return 1
      fi
      stopped_web=true
    fi
  fi
  log "Starting ${name}-db with the new file (a major version upgrade can take a while)..."
  if _replace_managed_database "${file}" "${new}" &&
     _start_managed_database "${name}-db" "${roles}"; then
    log "${name}-db is up."
    if [ "${stopped_web}" = true ] && [ "${web}" != "${SERVICE}" ]; then
      docker compose --file "${COMPOSE_DIR}/docker-compose.yml" --env-file "${ENV_FILE}" \
        up -d "${web}" || log "ERROR: ${web} did not start after its database role transition: check it by hand."
    fi
    return 0
  fi
  log "ERROR: ${name}-db did not start with the new file: putting the previous one back."
  docker logs "${name}-db-upgrade" 2>&1 | tail -n 40 || true
  if [ -n "${roles}" ]; then
    docker logs "${roles}" 2>&1 | tail -n 40 || true
  fi
  if ! _replace_managed_database "${file}" "${file}.previous"; then
    log "ERROR: could not restore ${file##*/}.previous: check it by hand."
    return 1
  fi
  docker compose --file "${COMPOSE_DIR}/docker-compose.yml" --env-file "${ENV_FILE}" \
    up -d --wait --wait-timeout 600 "${name}-db" || log "ERROR: ${name}-db did not start again either: check it by hand."
  if [ "${stopped_web}" = true ]; then
    docker compose --file "${COMPOSE_DIR}/docker-compose.yml" --env-file "${ENV_FILE}" \
      up -d "${web}" || log "ERROR: ${web} did not start again either: check it by hand."
  fi
  return 1
}

_replace_managed_database() {
  local file="$1" source="$2" temp
  temp="$(mktemp "${file}.tmp.XXXXXX")" || return 1
  if cp -p "${file}" "${temp}" && cat "${source}" > "${temp}" && mv -f "${temp}" "${file}"; then
    return 0
  fi
  rm -f "${temp}"
  return 1
}

_start_managed_database() {
  local database="$1" roles="$2"
  local compose=(docker compose --file "${COMPOSE_DIR}/docker-compose.yml" --env-file "${ENV_FILE}")
  if [ -n "${roles}" ]; then
    # The role job waits for SQL itself; database health depends on that job.
    # An exited one-shot is not a running service, so wait for its exit
    # separately before waiting on database health.
    "${compose[@]}" up -d "${database}" "${roles}" || return 1
    local container status
    container="$("${compose[@]}" ps --all --quiet "${roles}")" || return 1
    [ -n "${container}" ] || return 1
    status="$(timeout 3600 docker wait "${container}")" || return 1
    [ "${status}" = 0 ] || return 1
  fi
  "${compose[@]}" up -d --wait --wait-timeout 3600 "${database}"
}

_managed_databases() {
  local files=() f digest work ok=0
  for f in "${COMPOSE_DIR}"/openhangar-managed/*.yml; do
    [ -f "${f}" ] && [[ "$(head -n 1 "${f}")" == "# openhangar-managed-database:"* ]] && files+=("${f}")
  done
  [ "${#files[@]}" -gt 0 ] || { dbg "No managed database files."; return 0; }
  # The digest whose signature was just checked, never the floating tag.
  digest="$(docker image inspect "${IMAGE}" --format '{{index .RepoDigests 0}}' 2>/dev/null || true)"
  [ -n "${digest}" ] || { log "ERROR: no digest for ${IMAGE}: the database files are left as they are."; return 1; }
  if ! docker run --rm --network none --entrypoint test "${digest}" \
       -f /usr/local/share/openhangar/managed-database/database.yml.template; then
    log "This image carries no managed database template: the database files are left as they are."
    return 0
  fi
  work="$(mktemp -d)"
  for f in "${files[@]}"; do
    _managed_database_file "${f}" "${digest}" "${work}" || ok=1
  done
  rm -rf "${work}"
  return "${ok}"
}

# ── Pull latest image ──────────────────────────────────────────────────────────
RECREATE_AT=""
if {
  log "Upgrade triggered."
  log "Pulling ${IMAGE}..."
  OLD_ID=$(docker image inspect "${IMAGE}" --format '{{.Id}}' 2>/dev/null || echo "none")
  dbg "Current image digest: ${OLD_ID:0:19}"
  VERIFIED=true
  # Only a signature checked in this run lets the image write the database's
  # Compose file (which could otherwise ask for anything on this host): not
  # a failed pull, nor OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE.
  SIGNATURE_VERIFIED=false
  if docker pull "${IMAGE}"; then
    NEW_ID=$(docker image inspect "${IMAGE}" --format '{{.Id}}' 2>/dev/null || echo "none")
    dbg "Pulled image digest : ${NEW_ID:0:19}"
    if [ "${OLD_ID}" != "${NEW_ID}" ]; then
      log "New image pulled (${NEW_ID:0:19})."
    else
      log "Image unchanged — recreating container to pick up any config changes."
    fi
    _verify_image_signature "${IMAGE}" || VERIFIED=false
  else
    log "WARNING: Image pull failed — continuing with existing image."
  fi

  # ── The managed database, then the web container ───────────────────────────
  # A database that failed to move stays as it was; the web services still
  # get their new image (they work with either PostgreSQL version), and the
  # run is reported as failed so the admin sees it.
  DB_OK=true
  if [ "${VERIFIED}" = "true" ] && [ "${SIGNATURE_VERIFIED}" = "true" ]; then
    _managed_databases || DB_OK=false
  elif [ "${VERIFIED}" = "true" ]; then
    log "The image's signature was not checked in this run: the database files are left as they are."
  fi
  if [ "${VERIFIED}" = "true" ]; then
    RECREATE_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    log "Recreating ${SERVICE}..."
    docker compose --file "${COMPOSE_DIR}/docker-compose.yml" \
      --env-file "${ENV_FILE}" up -d --force-recreate "${SERVICE}"
    if [ "${DB_OK}" = "true" ]; then
      log "Upgrade complete."
    else
      log "Upgrade done, but a database could not move to this release's version: see above."
      false
    fi
  else
    log "Upgrade aborted."
    false
  fi
} >> "${LOG}" 2>&1; then
  _publish "${DONE}" "ok $(date -u +%FT%TZ)"
else
  _publish "${FAILED}" "fail $(date -u +%FT%TZ)"
fi

rm -f "${RUNNING}"
_publish "${PUBLISHED_LOG}" "$(tail -n 200 "${LOG}")"

# ── Remove dangling images to free disk space ──────────────────────────────────
docker image prune -f >> "${LOG}" 2>&1 || true

# ── In debug mode: show outcome and tail container startup logs ────────────────
if [ "${DEBUG}" -eq 1 ]; then
  if [ -f "${DONE}" ]; then
    dbg "Result     : SUCCESS ($(cat "${DONE}"))"
  elif [ -f "${FAILED}" ]; then
    dbg "Result     : FAILED  ($(cat "${FAILED}"))"
  fi
  if [ -n "${RECREATE_AT}" ]; then
    dbg "Container logs since recreate (10 s):"
    # Brief pause so the container has time to emit its first startup lines.
    sleep 2
    timeout 10 docker logs --follow --since "${RECREATE_AT}" "${SERVICE}" 2>&1 || true
  fi
fi

}

main "$@"
