#!/usr/bin/env bash
# scripts/test-installer.sh — the installer end to end, in a real image (#875):
# build the image (or take IMAGE=...), run `init` into an empty folder,
# start the stack with a plain `docker compose up -d`, and check that the app
# gets ready, that /setup opens only with the token, that `doctor` finds
# nothing, and that a second `init` refuses the folder. Cleans up after itself.
#
#   scripts/test-installer.sh                # local mode, image built from this tree
#   IMAGE=ghcr.io/e2jk/openhangar:latest scripts/test-installer.sh
#
# Heavy (image build, a database): run it under the shared heavy-jobs lock.
# Local mode only: the Traefik mode needs ports 80/443 and a real name; its
# files are checked by tests/test_installer.py.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${IMAGE:-}"
PROJECT="ohinstalltest$$"
PORT="${PORT:-15087}"
WORK="$(mktemp -d "${HOME}/.cache/openhangar-installer-test.XXXXXX")"

log() { echo "[installer-test] $*"; }
compose() { docker compose --project-name "${PROJECT}" --project-directory "${WORK}" "$@"; }

cleanup() {
  log "cleaning up"
  compose down --volumes --remove-orphans >/dev/null 2>&1 || true
  # The database and the setup job leave root- and uid-1000-owned files.
  docker run --rm -v "${WORK}:/w" alpine:3 rm -rf /w/openhangar >/dev/null 2>&1 || true
  rm -rf "${WORK}" "${WORK}.out"
}
trap cleanup EXIT

if [ -z "${IMAGE}" ]; then
  IMAGE="openhangar:installer-test"
  log "building ${IMAGE}"
  docker build --quiet -f "${ROOT}/docker/Dockerfile" -t "${IMAGE}" "${ROOT}" >/dev/null
fi

installer() {
  docker run --rm --user "$(id -u):$(id -g)" -v "${WORK}:/install" "${IMAGE}" "$@"
}

log "init (local mode) into ${WORK}"
installer init --mode local --port "${PORT}" --yes > "${WORK}.out"
cat "${WORK}.out"
grep -q 'AGE-SECRET-KEY-1' "${WORK}.out" || { log "FAIL: no backup key shown"; exit 1; }
URL="$(grep -o "http://127.0.0.1:${PORT}/setup?token=[0-9a-f]*" "${WORK}.out")"
rm -f "${WORK}.out"
[ "$(stat -c %a "${WORK}/.env")" = 600 ] || { log "FAIL: .env is not private"; exit 1; }

# The test runs next to other stacks: our image, and container names of its
# own (the samples' fixed names would collide with a dev instance).
sed -i "s|^OPENHANGAR_IMAGE=.*|OPENHANGAR_IMAGE=${IMAGE}|" "${WORK}/.env"
sed -i "s|container_name: openhangar-|container_name: ${PROJECT}-|" \
  "${WORK}/docker-compose.yml" "${WORK}/openhangar-managed/openhangar.yml"

log "docker compose up -d"
compose up -d

log "waiting for the web service to be healthy"
for _ in $(seq 1 90); do
  status="$(docker inspect -f '{{.State.Health.Status}}' "${PROJECT}-web" 2>/dev/null || true)"
  [ "${status}" = healthy ] && break
  sleep 2
done
[ "${status}" = healthy ] || { compose logs --tail 80; log "FAIL: web not healthy (${status})"; exit 1; }

code_without="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${PORT}/setup")"
body_without="$(curl -s "http://127.0.0.1:${PORT}/setup")"
code_with="$(curl -s -o /dev/null -w '%{http_code}' "${URL}")"
log "/setup without token: ${code_without}; with token: ${code_with}"
if grep -q 'setup token' <<<"${body_without}" && [ "${code_with}" = 200 ]; then
  log "setup gate works"
else
  log "FAIL: the setup page isn't gated by the token"; exit 1
fi

log "doctor"
installer doctor
log "a second init must refuse"
if installer init --mode local --yes >/dev/null 2>&1; then
  log "FAIL: init wrote over an existing install"; exit 1
fi
log "PASS"
