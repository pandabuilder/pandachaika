#!/usr/bin/env bash
# Restore a snapshot written by scripts/backup.sh into an install: database, config folder and media folder.
# DESTRUCTIVE: the target database is dropped and recreated. See docs/BACKUP.md.
set -Eeuo pipefail

# shellcheck source=lib/backup-common.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib/backup-common.sh"

usage() {
    cat <<EOF
Usage: $(basename "$0") [options] SNAPSHOT_DIR

Restores SNAPSHOT_DIR (BACKUP_ROOT/snapshots/<timestamp>, or BACKUP_ROOT/latest) into the install chosen by the
deployment options, then verifies the result against the snapshot's manifest.

Docker: the app services are stopped during the restore and started again at the end (their entrypoint applies
any newer migrations). Native: stop the web server and the workers first, and start them again afterwards.

The deployment files of a Docker install (deploy.tar.gz: .env, compose files, nginx, certs) and extra.tar.gz are
not restored by this script: on a new machine, extract deploy.tar.gz into the compose folder first.

$COMMON_OPTIONS_HELP

Restore:
  --media-src SRC       Media mirror to copy from, local or remote (host:/path) (default: the media_dest recorded
                        in the snapshot).
  --media-delete        Delete files from the media folder that the mirror doesn't have (default: keep them).
  --no-db               Don't restore the database.
  --no-config           Don't restore the config folder.
  --no-media            Don't restore the media folder.
  --no-recreate         Restore into the existing database, which must be empty, instead of dropping and creating
                        it (for a native install whose user can't create databases).
  --jobs N              Native: parallel pg_restore jobs (default: 1).
  --no-start            Docker: leave the app services stopped.
  --no-verify           Skip the verification at the end.
  --yes                 Don't ask for confirmation.
  -h, --help            Show this help.
EOF
}

MEDIA_SRC=""
MEDIA_DELETE=0
DO_DB=1
DO_CONFIG=1
DO_MEDIA=1
RECREATE=1
JOBS=1
START_APP=1
VERIFY=1
YES=0
SNAPSHOT=""

while [ $# -gt 0 ]; do
    parse_common_option "$@"
    if [ "$SHIFT_BY" -gt 0 ]; then
        shift "$SHIFT_BY"
        continue
    fi
    case "$1" in
    --media-src) MEDIA_SRC="${2:?}"; shift 2 ;;
    --media-delete) MEDIA_DELETE=1; shift ;;
    --no-db) DO_DB=0; shift ;;
    --no-config) DO_CONFIG=0; shift ;;
    --no-media) DO_MEDIA=0; shift ;;
    --no-recreate) RECREATE=0; shift ;;
    --jobs) JOBS="${2:?}"; shift 2 ;;
    --no-start) START_APP=0; shift ;;
    --no-verify) VERIFY=0; shift ;;
    --yes) YES=1; shift ;;
    -h | --help) usage; exit 0 ;;
    -*) die "Unknown option '$1' (see --help)." ;;
    *)
        [ -z "$SNAPSHOT" ] || die "Only one SNAPSHOT_DIR can be given."
        SNAPSHOT="$1"
        shift
        ;;
    esac
done

[ -n "$SNAPSHOT" ] || { usage >&2; exit 2; }
[ -d "$SNAPSHOT" ] || die "Snapshot '$SNAPSHOT' not found."
SNAPSHOT="$(cd "$SNAPSHOT" && pwd -P)"
[[ "$JOBS" =~ ^[1-9][0-9]*$ ]] || die "--jobs needs a positive number."
setup_mode
if [ "$DO_DB" = 1 ] && ! uses_db_service; then
    need pg_restore psql
    [ "$RECREATE" = 0 ] || need dropdb createdb
fi
[ "$DO_MEDIA" = 0 ] || need rsync

verify_snapshot_checksums "$SNAPSHOT"
info_value() { sed -n "s/^$1=//p" "$SNAPSHOT/backup.info" 2>/dev/null | head -n1; }

if [ "$DO_MEDIA" = 1 ] && [ -z "$MEDIA_SRC" ]; then
    MEDIA_SRC="$(info_value media_dest)"
    [ -n "$MEDIA_SRC" ] || die "The snapshot has no media mirror recorded: pass --media-src, or --no-media."
fi
[ "$DO_CONFIG" = 0 ] || [ -f "$SNAPSHOT/config.tar.gz" ] || die "The snapshot has no config.tar.gz (use --no-config)."
[ "$DO_DB" = 0 ] || [ -f "$SNAPSHOT/db.pgdump" ] || die "The snapshot has no db.pgdump (use --no-db)."

APP_STOPPED=0
if [ "$MODE" = docker ]; then
    # The settings are read from the config folder and .env, which exist before the restore on a working install.
    [ -n "$CONFIG_DIR" ] || CONFIG_DIR="$COMPOSE_DIR/config"
    [ -n "$MEDIA_DIR" ] || MEDIA_DIR="$COMPOSE_DIR/media"
    COLD_PREFIX=""
    if [ -f "$SNAPSHOT/backup.info" ]; then
        COLD_PREFIX="$(info_value cold_prefix_skipped)"
    fi
else
    load_app_env
fi

target_db_desc="native database ${PGDATABASE:-?} on ${PGHOST:-local socket}"
uses_db_service && target_db_desc="database of the '$DB_SERVICE' compose service"
cat >&2 <<EOF

About to restore snapshot $SNAPSHOT
  database: $([ "$DO_DB" = 1 ] && echo "DROP and recreate the $target_db_desc" || echo "skipped")
  config:   $([ "$DO_CONFIG" = 1 ] && echo "extract into $CONFIG_DIR (current one copied to $CONFIG_DIR.pre-restore-*)" || echo "skipped")
  media:    $([ "$DO_MEDIA" = 1 ] && echo "rsync $MEDIA_SRC/ -> $MEDIA_DIR/$([ "$MEDIA_DELETE" = 1 ] && echo ' (deleting extra files)')" || echo "skipped")

EOF
if [ "$YES" != 1 ]; then
    [ -t 0 ] || die "Not a terminal: pass --yes to confirm."
    read -r -p "Type 'restore' to continue: " answer
    [ "$answer" = restore ] || die "Aborted."
fi

START=$(date +%s)
restart_app() {
    if [ "$MODE" = docker ] && [ "$APP_STOPPED" = 1 ] && [ "$START_APP" = 1 ]; then
        log "Starting the services again (${app_services[*]})"
        "${COMPOSE[@]}" start "${app_services[@]}"
    fi
}
on_exit() {
    local code=$?
    if [ $code -ne 0 ]; then
        log "Restore FAILED (exit $code)."
        [ "$APP_STOPPED" = 1 ] && log "The app services were left stopped: fix the problem, then start them."
    fi
}
trap on_exit EXIT

if [ "$MODE" = docker ]; then
    mapfile -t services < <("${COMPOSE[@]}" ps --services --status running)
    app_services=()
    for s in "${services[@]}"; do
        [ "$s" = "$DB_SERVICE" ] || app_services+=("$s")
    done
    if [ "${#app_services[@]}" -gt 0 ]; then
        log "Stopping the running services except '$DB_SERVICE' (${app_services[*]})"
        "${COMPOSE[@]}" stop "${app_services[@]}"
        APP_STOPPED=1
    fi
    if uses_db_service; then
        "${COMPOSE[@]}" up -d "$DB_SERVICE"
        for _ in $(seq 60); do
            db_service_sh 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER"' && break
            sleep 1
        done
        db_service_sh 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER"' || die "The database service isn't ready."
    fi
fi

# 1. Config folder.
if [ "$DO_CONFIG" = 1 ]; then
    if [ -d "$CONFIG_DIR" ]; then
        backup_copy="$CONFIG_DIR.pre-restore-$(date -u +%Y%m%dT%H%M%SZ)"
        log "Copying the current config folder to $backup_copy"
        cp -a "$CONFIG_DIR" "$backup_copy"
    fi
    mkdir -p "$CONFIG_DIR"
    log "Extracting config.tar.gz into $CONFIG_DIR"
    tar -xzf "$SNAPSHOT/config.tar.gz" -C "$CONFIG_DIR"
    if [ "$MODE" = native ]; then
        # The database target stays the one read before the restore: the restored settings.yaml may point at the
        # server the backup came from. Tell when it does, since the app will use it from now on.
        restored_env="$(PANDA_CONFIG_DIR="$CONFIG_DIR/" app_manage backup_tools shell-env 2>/dev/null |
            grep -E '^export PG(HOST|PORT|DATABASE)=' || true)"
        target="${PGHOST:-}|${PGPORT:-}|${PGDATABASE:-}"
        restored_target="$(
            eval "$restored_env"
            printf '%s|%s|%s' "${PGHOST:-}" "${PGPORT:-}" "${PGDATABASE:-}"
        )"
        if [ -n "$restored_env" ] && [ "$restored_target" != "$target" ]; then
            warn "The restored settings.yaml points at another database than the one being restored"
            warn "(${PGHOST:-socket}:${PGPORT:-}/${PGDATABASE:-}). Fix its 'database' section before starting the app."
        fi
    fi
fi

# 2. Database.
if [ "$DO_DB" = 1 ]; then
    DB_START=$(date +%s)
    if uses_db_service; then
        log "Recreating the database in the '$DB_SERVICE' service"
        db_service_sh 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
        log "Restoring db.pgdump"
        db_service_sh 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error' <"$SNAPSHOT/db.pgdump"
    else
        [ -n "${PGDATABASE:-}" ] || die "No database name in the app settings."
        if [ "$RECREATE" = 1 ]; then
            log "Recreating database $PGDATABASE"
            dropdb --if-exists --force --maintenance-db=postgres "$PGDATABASE"
            createdb --maintenance-db=postgres "$PGDATABASE"
        else
            tables="$(psql -XAtc "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")"
            [ "$tables" = 0 ] || die "Database $PGDATABASE isn't empty ($tables tables): empty it or drop --no-recreate."
        fi
        log "Restoring db.pgdump ($JOBS jobs)"
        pg_restore -d "$PGDATABASE" --no-owner --exit-on-error --jobs "$JOBS" "$SNAPSHOT/db.pgdump"
    fi
    log "Database restored in $(human_duration $(($(date +%s) - DB_START)))"
fi

# 3. Media.
if [ "$DO_MEDIA" = 1 ]; then
    [ -n "$MEDIA_DIR" ] || die "No media folder known (use --media-dir)."
    mkdir -p "$MEDIA_DIR"
    rsync_args=(-a --partial --human-readable --stats)
    [ "$MEDIA_DELETE" = 0 ] || rsync_args+=(--delete-after)
    # Never write into the cold storage folder (the bucket mount).
    [ -z "$COLD_PREFIX" ] || rsync_args+=("--exclude=/$COLD_PREFIX/")
    log "Copying $MEDIA_SRC/ -> $MEDIA_DIR/"
    MEDIA_START=$(date +%s)
    rsync "${rsync_args[@]}" "$MEDIA_SRC/" "$MEDIA_DIR/" |
        grep -E '^(Number of (regular )?files|Total (transferred )?file size)' | sed 's/^/  /' >&2 || true
    log "Media restored in $(human_duration $(($(date +%s) - MEDIA_START)))"
fi

# 4. Verification against the manifest (before the app starts and migrates, so the result is about the snapshot).
VERIFY_CODE=0
if [ "$VERIFY" = 1 ] && [ -f "$SNAPSHOT/manifest.json" ]; then
    log "Verifying the restore"
    verify_args=(backup_tools verify -m - --sample 200)
    [ "$DO_MEDIA" = 1 ] || verify_args+=(--no-files)
    if [ "$MODE" = docker ]; then
        app_manage_oneoff "${verify_args[@]}" <"$SNAPSHOT/manifest.json" || VERIFY_CODE=$?
    else
        # Same database and folders as the restore, whatever the restored settings.yaml says.
        DATABASE_HOST="${PGHOST:-}" DATABASE_PORT="${PGPORT:-5432}" DATABASE_NAME="$PGDATABASE" \
            DATABASE_USERNAME="${PGUSER:-}" DATABASE_PASSWORD="${PGPASSWORD:-}" \
            PANDA_CONFIG_DIR="$CONFIG_DIR/" MEDIA_ROOT="$MEDIA_DIR/" \
            app_manage "${verify_args[@]}" <"$SNAPSHOT/manifest.json" || VERIFY_CODE=$?
    fi
fi

restart_app
APP_STOPPED=0
[ "$START_APP" = 1 ] || [ "$MODE" = native ] || log "The services were left stopped (--no-start)."

if [ "$VERIFY_CODE" -ne 0 ]; then
    die "The restore finished, but its verification failed (see above)."
fi
log "Restore done in $(human_duration $(($(date +%s) - START)))."
if [ "$MODE" = native ]; then
    log "Next: 'manage.py migrate' if this code is newer than the backup, then start the web server and workers."
fi
log "If Elasticsearch is enabled, rebuild its indexes: manage.py push-to-index -r -rg -rm"
