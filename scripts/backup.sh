#!/usr/bin/env bash
# Back up a Panda Backup install: PostgreSQL, the config folder (settings.yaml, .django_secret_key) and the media
# folder. See docs/BACKUP.md.
set -Eeuo pipefail

# shellcheck source=lib/backup-common.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib/backup-common.sh"

usage() {
    cat <<EOF
Usage: $(basename "$0") [options] BACKUP_ROOT

Writes a snapshot to BACKUP_ROOT/snapshots/<UTC timestamp>/ (manifest.json, db.pgdump, config.tar.gz, and
deploy.tar.gz / extra.tar.gz when there is something to put there, SHA256SUMS), then mirrors the media folder to
BACKUP_ROOT/media/ with rsync.

$COMMON_OPTIONS_HELP

Backup:
  --media-dest DEST     rsync destination of the media mirror, local or remote (host:/path)
                        (default: BACKUP_ROOT/media).
  --media-delete        Delete files from the mirror that were deleted from the media folder (default: keep them,
                        so older snapshots still find their files).
  --no-media            Skip the media folder.
  --no-config           Skip the config folder.
  --extra PATH          Also archive PATH into extra.tar.gz (repeatable), e.g. the nginx config or systemd units.
  --rsync-opt OPT       Extra rsync option (repeatable), e.g. --rsync-opt=--bwlimit=50M.
  --keep N              Keep only the N newest snapshots (default: keep all).
  -h, --help            Show this help.
EOF
}

MEDIA_DEST=""
MEDIA_DELETE=0
DO_MEDIA=1
DO_CONFIG=1
EXTRA_PATHS=()
RSYNC_OPTS=()
KEEP=0
BACKUP_ROOT=""

while [ $# -gt 0 ]; do
    parse_common_option "$@"
    if [ "$SHIFT_BY" -gt 0 ]; then
        shift "$SHIFT_BY"
        continue
    fi
    case "$1" in
    --media-dest) MEDIA_DEST="${2:?}"; shift 2 ;;
    --media-delete) MEDIA_DELETE=1; shift ;;
    --no-media) DO_MEDIA=0; shift ;;
    --no-config) DO_CONFIG=0; shift ;;
    --extra) EXTRA_PATHS+=("${2:?}"); shift 2 ;;
    --rsync-opt=*) RSYNC_OPTS+=("${1#--rsync-opt=}"); shift ;;
    --rsync-opt) RSYNC_OPTS+=("${2:?}"); shift 2 ;;
    --keep) KEEP="${2:?}"; shift 2 ;;
    -h | --help) usage; exit 0 ;;
    -*) die "Unknown option '$1' (see --help)." ;;
    *)
        [ -z "$BACKUP_ROOT" ] || die "Only one BACKUP_ROOT can be given."
        BACKUP_ROOT="$1"
        shift
        ;;
    esac
done

[ -n "$BACKUP_ROOT" ] || { usage >&2; exit 2; }
[[ "$KEEP" =~ ^[0-9]+$ ]] || die "--keep needs a number."
need tar gzip
[ "$DO_MEDIA" = 0 ] || need rsync
setup_mode
if ! uses_db_service; then
    need pg_dump pg_restore
fi

umask 077
mkdir -p "$BACKUP_ROOT/snapshots"
BACKUP_ROOT="$(cd "$BACKUP_ROOT" && pwd)"
[ -n "$MEDIA_DEST" ] || MEDIA_DEST="$BACKUP_ROOT/media"

# One backup at a time (cron runs that overlap would write the same mirror).
if command -v flock >/dev/null 2>&1; then
    exec 9>"$BACKUP_ROOT/.backup.lock"
    flock -n 9 || die "Another backup is running on '$BACKUP_ROOT'."
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
SNAPSHOT="$BACKUP_ROOT/snapshots/$STAMP"
WORK="$SNAPSHOT.partial"
mkdir "$WORK"
cleanup() {
    local code=$?
    if [ $code -ne 0 ] && [ -d "$WORK" ]; then
        log "Backup failed, removing the incomplete snapshot $WORK"
        rm -rf "$WORK"
    fi
}
trap cleanup EXIT

START=$(date +%s)
log "Snapshot $STAMP ($MODE install) -> $SNAPSHOT"

log "Reading the app settings"
load_app_env

# 1. Manifest, right before the dump: what the dump is expected to contain (counts, migrations, key fingerprint).
log "Writing the manifest"
app_manage backup_tools manifest >"$WORK/manifest.json"

# 2. Database, in pg_dump's custom format (compressed, restorable selectively and in parallel).
log "Dumping the database"
DB_START=$(date +%s)
if uses_db_service; then
    db_service_sh 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' >"$WORK/db.pgdump"
    db_service_sh 'pg_restore --list >/dev/null' <"$WORK/db.pgdump" || die "The dump can't be read back."
else
    pg_dump -Fc -f "$WORK/db.pgdump"
    pg_restore --list "$WORK/db.pgdump" >/dev/null || die "The dump can't be read back."
fi
DB_SECONDS=$(($(date +%s) - DB_START))
log "Database dumped ($(du -h "$WORK/db.pgdump" | cut -f1), $(human_duration "$DB_SECONDS"))"

# 3. Config folder: settings.yaml and .django_secret_key (API tokens and sessions depend on it). Logs are skipped.
if [ "$DO_CONFIG" = 1 ]; then
    if [ -n "$CONFIG_DIR" ] && [ -d "$CONFIG_DIR" ]; then
        log "Archiving the config folder $CONFIG_DIR"
        tar -czf "$WORK/config.tar.gz" -C "$CONFIG_DIR" \
            --exclude='./*.log' --exclude='./*.log.[0-9]*' --exclude='./*.lock' .
        if [ ! -f "$CONFIG_DIR/settings.yaml" ]; then
            warn "No settings.yaml in $CONFIG_DIR (fine if the install is configured with environment variables only)."
        fi
    else
        warn "Config folder '$CONFIG_DIR' not found, skipped (use --config-dir)."
    fi
fi

# 4. Compose deployment files (.env holds the database password and maybe DJANGO_SECRET_KEY), and --extra paths.
if [ "$MODE" = docker ]; then
    deploy_files=()
    for f in .env docker-compose*.yml docker-compose*.yaml compose*.yml compose*.yaml nginx certs; do
        [ -e "$COMPOSE_DIR/$f" ] && deploy_files+=("$f")
    done
    if [ "${#deploy_files[@]}" -gt 0 ]; then
        log "Archiving the deployment files (${deploy_files[*]})"
        tar -czf "$WORK/deploy.tar.gz" -C "$COMPOSE_DIR" "${deploy_files[@]}"
    fi
fi
if [ "${#EXTRA_PATHS[@]}" -gt 0 ]; then
    log "Archiving the extra paths (${EXTRA_PATHS[*]})"
    extra_abs=()
    for p in "${EXTRA_PATHS[@]}"; do
        [ -e "$p" ] || die "--extra path '$p' doesn't exist."
        extra_abs+=("$(cd "$(dirname "$p")" && pwd)/$(basename "$p")")
    done
    tar -czf "$WORK/extra.tar.gz" -P "${extra_abs[@]}"
fi

# 5. Media mirror. The cold storage folder is skipped: it's usually the bucket mounted read-only, and copying it
# would download every offloaded archive (the bucket is its own copy).
MEDIA_SECONDS=0
if [ "$DO_MEDIA" = 1 ]; then
    if [ -z "$MEDIA_DIR" ] || [ ! -d "$MEDIA_DIR" ]; then
        die "Media folder '$MEDIA_DIR' not found (use --media-dir)."
    fi
    rsync_args=(-a --partial --human-readable --stats)
    [ "$MEDIA_DELETE" = 0 ] || rsync_args+=(--delete-after)
    [ -z "$COLD_PREFIX" ] || rsync_args+=("--exclude=/$COLD_PREFIX/")
    rsync_args+=("${RSYNC_OPTS[@]}")
    case "$MEDIA_DEST" in
    *:*) ;;
    *) mkdir -p "$MEDIA_DEST" ;;
    esac
    log "Mirroring $MEDIA_DIR/ -> $MEDIA_DEST/${COLD_PREFIX:+ (skipping $COLD_PREFIX/)}"
    MEDIA_START=$(date +%s)
    rsync "${rsync_args[@]}" "$MEDIA_DIR/" "$MEDIA_DEST/" >"$WORK/media-rsync.txt"
    MEDIA_SECONDS=$(($(date +%s) - MEDIA_START))
    grep -E '^(Number of (regular )?files|Total (transferred )?file size)' "$WORK/media-rsync.txt" | sed 's/^/  /' >&2 || true
fi

cat >"$WORK/backup.info" <<EOF
timestamp=$STAMP
mode=$MODE
host=$(hostname)
config_dir=$CONFIG_DIR
media_dir=$MEDIA_DIR
media_dest=$([ "$DO_MEDIA" = 1 ] && printf '%s' "$MEDIA_DEST")
media_delete=$MEDIA_DELETE
cold_prefix_skipped=$COLD_PREFIX
db_seconds=$DB_SECONDS
media_seconds=$MEDIA_SECONDS
EOF

(cd "$WORK" && checksum_file -- * >SHA256SUMS.tmp && mv SHA256SUMS.tmp SHA256SUMS)
mv "$WORK" "$SNAPSHOT"
ln -sfn "snapshots/$STAMP" "$BACKUP_ROOT/latest"

if [ "$KEEP" -gt 0 ]; then
    mapfile -t snapshots < <(find "$BACKUP_ROOT/snapshots" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' |
        grep -E "$SNAPSHOT_RE" | sort)
    excess=$((${#snapshots[@]} - KEEP))
    for ((i = 0; i < excess; i++)); do
        log "Removing old snapshot ${snapshots[$i]}"
        rm -rf "${BACKUP_ROOT:?}/snapshots/${snapshots[$i]}"
    done
fi

log "Backup done in $(human_duration $(($(date +%s) - START))): $SNAPSHOT"
