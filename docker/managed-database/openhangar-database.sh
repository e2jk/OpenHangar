#!/usr/bin/env bash
# docker/managed-database/openhangar-database.sh — write an instance's
# managed database file (openhangar-managed/<name>.yml, included by its
# docker-compose.yml) from the template next to this script. It only prints:
# the caller decides where the result goes.
#
#   openhangar-database.sh new web=openhangar-web name=openhangar env=OPENHANGAR \
#       data=./openhangar/data/postgres backups=./openhangar/data/backups networks=backend
#       → a new file for these settings (the one-time setup)
#   openhangar-database.sh render <current managed file>
#       → the same instance's file from this version's template (the upgrade
#         script compares it with the current one, and replaces it if it changed)
#
# The settings live in the file's first line, so each file says which
# instance it belongs to: web (the instance's web service, which the upgrade
# script knows from its upgrade folder), name (the database services are
# <name>-db and <name>-db-upgrade), env (the prefix of its .env variables:
# <env>_POSTGRES_USER, ...), data and backups (the host folders, relative to
# docker-compose.yml, as in its own volumes; the file, one folder down, says
# ../ for them) and networks (comma-separated, declared in
# docker-compose.yml). One file per instance: several instances can share a
# compose file, each with its own database.
#
# This version of OpenHangar runs PostgreSQL 19; the upgrade image brings a
# PostgreSQL 18 database to it. A release that moves to a new major version
# changes these two lines (and docker/pg-upgrade), and every managed instance
# follows at its next one-click upgrade.
set -euo pipefail
# No file names expanded from a header read back from the host.
set -f

POSTGRES_IMAGE="postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f"
UPGRADE_IMAGE="ghcr.io/e2jk/openhangar-pg-upgrade:18-to-19@sha256:237fed65c3dcd463da31d65646efe11e12c70ee086eb8f77d9f7ce1b02939bf1"

MARK="# openhangar-managed-database:"
TEMPLATE="${OPENHANGAR_DATABASE_TEMPLATE:-$(dirname "${BASH_SOURCE[0]}")/database.yml.template}"
KEYS="web name env data backups networks"

die() { echo "openhangar-database: $*" >&2; exit 1; }

# The only characters a setting may hold: they end up in YAML and in .env
# variable names, so nothing that could start a new key or a list.
_check() {
  local key="$1" value="$2"
  case "${key}" in
    web|name) [[ "${value}" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ;;
    env) [[ "${value}" =~ ^[A-Z][A-Z0-9_]*$ ]] ;;
    data|backups) [[ "${value}" =~ ^\./[A-Za-z0-9._/-]+$ && "${value}" != *..* ]] ;;
    networks) [[ "${value}" =~ ^[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*$ ]] ;;
    *) die "unknown setting '${key}' (expected: ${KEYS})" ;;
  esac || die "invalid ${key}: '${value}'"
}

# Settings as "key=value" words → the header line, checked and complete.
_header() {
  local word key value out="" k
  declare -A seen=()
  for word in "$@"; do
    key="${word%%=*}"
    value="${word#*=}"
    [ "${key}" != "${word}" ] || die "expected key=value, got '${word}'"
    _check "${key}" "${value}"
    seen[${key}]="${value}"
  done
  for k in ${KEYS}; do
    [ -n "${seen[${k}]:-}" ] || die "missing setting '${k}'"
    out="${out} ${k}=${seen[${k}]}"
  done
  echo "${MARK}${out}"
}

_value() {  # _value <header> <key>
  local word
  for word in ${1#"${MARK}"}; do
    [ "${word%%=*}" = "$2" ] && { echo "${word#*=}"; return; }
  done
}

_render() {  # _render <header>
  local header="$1" networks="" net
  [ -r "${TEMPLATE}" ] || die "template ${TEMPLATE} not found"
  # Compose reads an included file's relative paths from that file's own
  # folder (openhangar-managed/), one level below docker-compose.yml.
  local data backups
  data="../$(_value "${header}" data | sed 's|^\./||')"
  backups="../$(_value "${header}" backups | sed 's|^\./||')"
  for net in $(_value "${header}" networks | tr ',' ' '); do
    networks="${networks}      - ${net}"$'\n'
  done
  while IFS= read -r line || [ -n "${line}" ]; do
    if [ "${line}" = "@HEADER@" ]; then
      echo "${header}"
    elif [ "${line}" = "@NETWORKS@" ]; then
      printf '%s' "${networks}"
    elif [ "${line}" = "@ROLES_SCRIPT@" ]; then
      # Compose turns $$ into a literal dollar for the container shell.
      sed 's/[$]/$$/g; /./s/^/        /' "$(dirname "${BASH_SOURCE[0]}")/roles.sh"
    else
      line="${line//@NAME@/$(_value "${header}" name)}"
      line="${line//@ENV@/$(_value "${header}" env)}"
      line="${line//@DATA@/${data}}"
      line="${line//@BACKUPS@/${backups}}"
      line="${line//@POSTGRES_IMAGE@/${POSTGRES_IMAGE}}"
      line="${line//@UPGRADE_IMAGE@/${UPGRADE_IMAGE}}"
      echo "${line}"
    fi
  done < "${TEMPLATE}"
}

case "${1:-}" in
  new)
    shift
    header="$(_header "$@")" || exit 1
    _render "${header}"
    ;;
  render)
    [ -r "${2:-}" ] || die "usage: $0 render <managed file>"
    first="$(head -n 1 "$2")"
    [[ "${first}" == "${MARK}"* ]] || die "$2 is not an OpenHangar managed database file"
    # Re-checked: the header is read back from a file on the host.
    # shellcheck disable=SC2086 # the header's words are the settings
    header="$(_header ${first#"${MARK}"})" || exit 1
    _render "${header}"
    ;;
  *)
    echo "usage: $0 new <key=value>... | render <managed file>" >&2
    exit 2
    ;;
esac
