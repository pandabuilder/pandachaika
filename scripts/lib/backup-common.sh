# shellcheck shell=bash
# Shared helpers for scripts/backup.sh, scripts/restore.sh and scripts/verify-restore.sh (see docs/BACKUP.md).
#
# Two deployment modes are supported:
#   - Docker Compose (--compose-dir): manage.py runs in the app service, pg_dump/pg_restore in the db service.
#   - Native (default): manage.py runs with the local Python, pg_dump/pg_restore are the host's (use a version at
#     least as new as the PostgreSQL server).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

MODE=native
COMPOSE_DIR=""
COMPOSE_FILES=()
APP_SERVICE=pandachaika
DB_SERVICE=db
APP_DIR="$REPO_DIR"
PYTHON_CMD=()
CONFIG_DIR=""
MEDIA_DIR=""
COLD_PREFIX=""
COMPOSE=()

SNAPSHOT_RE='^[0-9]{8}T[0-9]{6}Z$'

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }
warn() { log "WARNING: $*"; }
die() {
    log "ERROR: $*"
    exit 1
}

need() {
    local cmd
    for cmd in "$@"; do
        command -v "$cmd" >/dev/null 2>&1 || die "'$cmd' is required but was not found in PATH."
    done
}

# Parses one of the deployment options shared by all scripts. Returns the number of arguments consumed (0 when $1
# isn't one of them) in SHIFT_BY.
parse_common_option() {
    SHIFT_BY=0
    case "$1" in
    --compose-dir)
        COMPOSE_DIR="${2:?--compose-dir needs a value}"
        MODE=docker
        SHIFT_BY=2
        ;;
    --compose-file)
        COMPOSE_FILES+=("${2:?--compose-file needs a value}")
        SHIFT_BY=2
        ;;
    --app-service)
        APP_SERVICE="${2:?--app-service needs a value}"
        SHIFT_BY=2
        ;;
    --db-service)
        DB_SERVICE="${2-}"
        SHIFT_BY=2
        ;;
    --app-dir)
        APP_DIR="${2:?--app-dir needs a value}"
        SHIFT_BY=2
        ;;
    --python)
        read -r -a PYTHON_CMD <<<"${2:?--python needs a value}"
        SHIFT_BY=2
        ;;
    --config-dir)
        CONFIG_DIR="${2:?--config-dir needs a value}"
        SHIFT_BY=2
        ;;
    --media-dir)
        MEDIA_DIR="${2:?--media-dir needs a value}"
        SHIFT_BY=2
        ;;
    esac
}

COMMON_OPTIONS_HELP='Deployment (pick the one matching the install):
  --compose-dir DIR     Docker Compose install in DIR (otherwise: native install).
  --compose-file FILE   Compose file to use, relative to --compose-dir (repeatable; default: compose'"'"'s own).
  --app-service NAME    Compose service running the app (default: pandachaika).
  --db-service NAME     Compose service running PostgreSQL (default: db). Pass "" when the database is external:
                        the host'"'"'s pg_dump/pg_restore then connect with the app'"'"'s database settings.
  --app-dir DIR         Native: checkout with manage.py (default: this repository).
  --python CMD          Native: Python to run manage.py with (default: APP_DIR/.venv/bin/python, else python3).
  --config-dir DIR      Folder holding settings.yaml (default: the app'"'"'s config dir; Docker: COMPOSE_DIR/config).
  --media-dir DIR       Media folder (default: the app'"'"'s MEDIA_ROOT; Docker: COMPOSE_DIR/media).'

setup_mode() {
    if [ "$MODE" = docker ]; then
        need docker
        [ -d "$COMPOSE_DIR" ] || die "Compose folder '$COMPOSE_DIR' doesn't exist."
        COMPOSE_DIR="$(cd "$COMPOSE_DIR" && pwd)"
        COMPOSE=(docker compose --project-directory "$COMPOSE_DIR")
        local f
        for f in "${COMPOSE_FILES[@]}"; do
            case "$f" in
            /*) COMPOSE+=(-f "$f") ;;
            *) COMPOSE+=(-f "$COMPOSE_DIR/$f") ;;
            esac
        done
    else
        [ -f "$APP_DIR/manage.py" ] || die "No manage.py in '$APP_DIR' (use --app-dir, or --compose-dir for Docker)."
        APP_DIR="$(cd "$APP_DIR" && pwd)"
        # An explicit config folder is also the one the app reads its settings from.
        [ -z "$CONFIG_DIR" ] || export PANDA_CONFIG_DIR="${CONFIG_DIR%/}/"
        if [ "${#PYTHON_CMD[@]}" -eq 0 ]; then
            if [ -x "$APP_DIR/.venv/bin/python" ]; then
                PYTHON_CMD=("$APP_DIR/.venv/bin/python")
            else
                PYTHON_CMD=(python3)
            fi
        fi
    fi
}

# Runs manage.py in the running app (docker compose exec, or the local Python).
app_manage() {
    if [ "$MODE" = docker ]; then
        "${COMPOSE[@]}" exec -T -u appuser \
            -e PANDA_CONFIG_DIR=/config/ -e MEDIA_ROOT=/media/ -e STATIC_ROOT=/static/ \
            "$APP_SERVICE" python manage.py "$@"
    else
        (cd "$APP_DIR" && "${PYTHON_CMD[@]}" manage.py "$@")
    fi
}

# Runs manage.py in a one-off app container, for when the app services are stopped (no migrations are applied).
app_manage_oneoff() {
    if [ "$MODE" = docker ]; then
        "${COMPOSE[@]}" run --rm --no-deps -T -e SKIP_MIGRATIONS=true \
            -e PANDA_CONFIG_DIR=/config/ -e MEDIA_ROOT=/media/ -e STATIC_ROOT=/static/ \
            "$APP_SERVICE" python manage.py "$@"
    else
        app_manage "$@"
    fi
}

# Loads the database connection (PG* variables) and folders from the app's own settings. Each variable is only
# accepted from an `export NAME=value` line, so log output can't end up being evaluated.
load_app_env() {
    local runner="${1:-app_manage}" output
    output="$("$runner" backup_tools shell-env)" || die "Couldn't read the app settings ('manage.py backup_tools shell-env' failed)."
    eval "$(printf '%s\n' "$output" | grep -E '^export (PG[A-Z]+|PANDA_BACKUP_[A-Z_]+)=')"
    COLD_PREFIX="${PANDA_BACKUP_COLD_PREFIX:-}"
    if [ "$MODE" = docker ]; then
        # Paths inside the container are not the host's: use the folders compose mounts by default.
        [ -n "$CONFIG_DIR" ] || CONFIG_DIR="$COMPOSE_DIR/config"
        [ -n "$MEDIA_DIR" ] || MEDIA_DIR="$COMPOSE_DIR/media"
        unset PANDA_BACKUP_CONFIG_DIR PANDA_BACKUP_MEDIA_ROOT
    else
        [ -n "$CONFIG_DIR" ] || CONFIG_DIR="${PANDA_BACKUP_CONFIG_DIR:-}"
        [ -n "$MEDIA_DIR" ] || MEDIA_DIR="${PANDA_BACKUP_MEDIA_ROOT:-}"
    fi
    CONFIG_DIR="${CONFIG_DIR%/}"
    MEDIA_DIR="${MEDIA_DIR%/}"
}

uses_db_service() {
    [ "$MODE" = docker ] && [ -n "$DB_SERVICE" ]
}

# Runs a command in the db service, with the credentials of its POSTGRES_* environment.
db_service_sh() {
    "${COMPOSE[@]}" exec -T "$DB_SERVICE" sh -c "$1"
}

checksum_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$@"
    else
        shasum -a 256 "$@"
    fi
}

checksum_verify() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum --quiet -c "$1"
    else
        shasum -a 256 --quiet -c "$1"
    fi
}

# Checks the SHA256SUMS of a snapshot folder.
verify_snapshot_checksums() {
    local snapshot="$1"
    [ -f "$snapshot/SHA256SUMS" ] || die "'$snapshot' has no SHA256SUMS: not a complete snapshot."
    (cd "$snapshot" && checksum_verify SHA256SUMS) || die "Checksums of '$snapshot' don't match: the snapshot is damaged."
    log "Snapshot checksums OK."
}

human_duration() {
    local s="$1"
    printf '%dh%02dm%02ds' $((s / 3600)) $((s % 3600 / 60)) $((s % 60))
}
