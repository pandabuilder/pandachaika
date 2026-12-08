#!/usr/bin/env bash
# Restore drill: restores a snapshot written by scripts/backup.sh into a throwaway PostgreSQL container and checks it
# with 'manage.py backup_tools verify'. Nothing of the running install is touched. See docs/BACKUP.md.
set -Eeuo pipefail

# shellcheck source=lib/backup-common.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib/backup-common.sh"

usage() {
    cat <<EOF
Usage: $(basename "$0") [options] SNAPSHOT_DIR

1. Checks the snapshot's SHA256SUMS.
2. Starts a throwaway PostgreSQL container and restores db.pgdump into it (timed: that's most of a real restore).
3. Runs 'manage.py backup_tools verify' against it, with the snapshot's config (settings.yaml, .django_secret_key)
   and the media mirror (read only): migrations, SECRET_KEY, row counts against manifest.json, and archive files
   (size, optionally CRC32) on a reproducible random sample.
4. Removes the container, its data and the extracted config. Exits non-zero if anything failed.

Needs Docker. The app runs either from this checkout (default) or from the app image (--image).

Options:
  --image IMAGE         Run the app from this image instead of this checkout, e.g.
                        ghcr.io/pandabuilder/pandachaika:2.0.0 (use the version the backup was taken with, or newer).
  --app-dir DIR         Checkout with manage.py (default: this repository).
  --python CMD          Python to run manage.py with (default: APP_DIR/.venv/bin/python, else python3).
  --pg-image IMAGE      PostgreSQL image (default: postgres:<major version recorded in the manifest>).
  --media-dir DIR       Media mirror to check the files in (default: the media_dest recorded in the snapshot).
  --env-file FILE       Environment file with DJANGO_SECRET_KEY etc., for installs configured by environment (default
                        for Docker installs: the .env in the snapshot's deploy.tar.gz).
  --sample N            Random archives/thumbnails/images to check (default: 200).
  --seed N              Seed of the random sample (default: today's date, so each day checks other files).
  --all-archives        Check the file of every archive.
  --crc32               Also check the CRC32 of the checked archive files (reads them).
  --allow-missing N     Missing archive files tolerated (default: 0).
  --no-files            Only check the database.
  --keep                Keep the PostgreSQL container running at the end, to look around.
  -h, --help            Show this help.
EOF
}

IMAGE=""
PG_IMAGE=""
ENV_FILE=""
VERIFY_ARGS=()
SAMPLE=200
SEED="$(date -u +%Y%m%d)"
NO_FILES=0
KEEP=0
SNAPSHOT=""

while [ $# -gt 0 ]; do
    case "$1" in
    --app-dir | --python | --media-dir)
        parse_common_option "$@"
        shift "$SHIFT_BY"
        ;;
    --image) IMAGE="${2:?}"; shift 2 ;;
    --pg-image) PG_IMAGE="${2:?}"; shift 2 ;;
    --env-file) ENV_FILE="${2:?}"; shift 2 ;;
    --sample) SAMPLE="${2:?}"; shift 2 ;;
    --seed) SEED="${2:?}"; shift 2 ;;
    --all-archives | --crc32) VERIFY_ARGS+=("$1"); shift ;;
    --allow-missing) VERIFY_ARGS+=(--allow-missing "${2:?}"); shift 2 ;;
    --no-files) NO_FILES=1; shift ;;
    --keep) KEEP=1; shift ;;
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
need docker tar
[ -n "$IMAGE" ] || setup_mode
for f in manifest.json db.pgdump; do
    [ -f "$SNAPSHOT/$f" ] || die "The snapshot has no $f."
done

info_value() { sed -n "s/^$1=//p" "$SNAPSHOT/backup.info" 2>/dev/null | head -n1; }

if [ -z "$PG_IMAGE" ]; then
    pg_major="$(sed -n 's/.*"server_version": "\([0-9][0-9]*\).*/\1/p' "$SNAPSHOT/manifest.json" | head -n1)"
    PG_IMAGE="postgres:${pg_major:-17}"
fi

if [ "$NO_FILES" = 1 ]; then
    VERIFY_ARGS+=(--no-files)
else
    if [ -z "$MEDIA_DIR" ]; then
        MEDIA_DIR="$(info_value media_dest)"
        [ -n "$MEDIA_DIR" ] || die "The snapshot has no media mirror recorded: pass --media-dir, or --no-files."
    fi
    case "$MEDIA_DIR" in
    *:*) die "The media mirror '$MEDIA_DIR' is remote: mount it and pass --media-dir, or use --no-files." ;;
    esac
    [ -d "$MEDIA_DIR" ] || die "Media folder '$MEDIA_DIR' not found."
    MEDIA_DIR="$(cd "$MEDIA_DIR" && pwd -P)"
fi
VERIFY_ARGS+=(--sample "$SAMPLE" --seed "$SEED")

START=$(date +%s)
verify_snapshot_checksums "$SNAPSHOT"

ID="panda-verify-$(date -u +%Y%m%d%H%M%S)-$$"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/$ID.XXXXXX")"
NETWORK="$ID"
DB_CONTAINER="$ID-db"
DB_NAME=panda_verify
DB_USER=panda_verify
DB_PASSWORD="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"

cleanup() {
    local code=$?
    if [ "$KEEP" = 1 ]; then
        log "Kept container $DB_CONTAINER (network $NETWORK). Connect with:"
        log "  docker exec -it $DB_CONTAINER psql -U $DB_USER $DB_NAME"
        log "Remove with: docker rm -f $DB_CONTAINER && docker network rm $NETWORK"
    else
        docker rm -f -v "$DB_CONTAINER" >/dev/null 2>&1 || true
        docker network rm "$NETWORK" >/dev/null 2>&1 || true
    fi
    # The app container may have changed the owner of the extracted config.
    rm -rf "$TMP" 2>/dev/null || docker run --rm -v "$TMP:/tmp-clean" "${IMAGE:-$PG_IMAGE}" rm -rf /tmp-clean/config ||
        true
    rm -rf "$TMP" 2>/dev/null || warn "Couldn't remove $TMP."
    if [ $code -eq 0 ]; then
        log "Restore drill PASSED in $(human_duration $(($(date +%s) - START)))."
    else
        log "Restore drill FAILED."
    fi
}
trap cleanup EXIT

# Config: settings.yaml and .django_secret_key, from the snapshot.
mkdir -p "$TMP/config"
if [ -f "$SNAPSHOT/config.tar.gz" ]; then
    tar -xzf "$SNAPSHOT/config.tar.gz" -C "$TMP/config"
else
    warn "The snapshot has no config.tar.gz: the app runs with default settings."
fi
if [ -z "$ENV_FILE" ] && [ -f "$SNAPSHOT/deploy.tar.gz" ] && tar -tzf "$SNAPSHOT/deploy.tar.gz" .env >/dev/null 2>&1; then
    tar -xzf "$SNAPSHOT/deploy.tar.gz" -C "$TMP" .env
    ENV_FILE="$TMP/.env"
    log "Using the .env from deploy.tar.gz."
fi

log "Starting $PG_IMAGE as $DB_CONTAINER"
docker network create "$NETWORK" >/dev/null
pg_publish=()
[ -n "$IMAGE" ] || pg_publish=(-p 127.0.0.1::5432)
docker run -d --name "$DB_CONTAINER" --network "$NETWORK" "${pg_publish[@]}" \
    -e POSTGRES_DB="$DB_NAME" -e POSTGRES_USER="$DB_USER" -e POSTGRES_PASSWORD="$DB_PASSWORD" \
    "$PG_IMAGE" >/dev/null
# The image's init runs a temporary server on the Unix socket only: wait for TCP, which is the final server.
for _ in $(seq 120); do
    docker exec "$DB_CONTAINER" pg_isready -q -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" 2>/dev/null && break
    sleep 1
done
docker exec "$DB_CONTAINER" pg_isready -q -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" ||
    die "PostgreSQL didn't start (docker logs $DB_CONTAINER)."

log "Restoring db.pgdump ($(du -h "$SNAPSHOT/db.pgdump" | cut -f1))"
RESTORE_START=$(date +%s)
docker exec -i "$DB_CONTAINER" pg_restore -U "$DB_USER" -d "$DB_NAME" --no-owner --exit-on-error <"$SNAPSHOT/db.pgdump"
RESTORE_SECONDS=$(($(date +%s) - RESTORE_START))
log "Database restored in $(human_duration "$RESTORE_SECONDS")"

log "Verifying (${VERIFY_ARGS[*]})"
if [ -n "$IMAGE" ]; then
    app_env=()
    [ -z "$ENV_FILE" ] || app_env+=(--env-file "$ENV_FILE")
    media_mount=()
    [ "$NO_FILES" = 1 ] || media_mount=(-v "$MEDIA_DIR:/media:ro")
    docker run --rm -i --network "$NETWORK" "${app_env[@]}" "${media_mount[@]}" \
        -v "$TMP/config:/config" \
        -e PUID="$(id -u)" -e PGID="$(id -g)" -e SKIP_MIGRATIONS=true \
        -e DATABASE_ENGINE=postgresql -e DATABASE_HOST="$DB_CONTAINER" -e DATABASE_PORT=5432 \
        -e DATABASE_NAME="$DB_NAME" -e DATABASE_USERNAME="$DB_USER" -e DATABASE_PASSWORD="$DB_PASSWORD" \
        -e ELASTICSEARCH_ENABLE=false -e DATABASE_POOLING_ENABLE=false \
        "$IMAGE" python manage.py backup_tools verify -m - "${VERIFY_ARGS[@]}" <"$SNAPSHOT/manifest.json"
else
    port="$(docker port "$DB_CONTAINER" 5432/tcp | head -n1 | sed 's/.*://')"
    (
        unset DJANGO_SECRET_KEY
        if [ -n "$ENV_FILE" ]; then
            set -a
            # shellcheck disable=SC1090
            . "$ENV_FILE"
            set +a
        fi
        cd "$APP_DIR"
        export DATABASE_ENGINE=postgresql DATABASE_HOST=127.0.0.1 DATABASE_PORT="$port" DATABASE_NAME="$DB_NAME" \
            DATABASE_USERNAME="$DB_USER" DATABASE_PASSWORD="$DB_PASSWORD" PANDA_CONFIG_DIR="$TMP/config/" \
            ELASTICSEARCH_ENABLE=false DATABASE_POOLING_ENABLE=false
        if [ "$NO_FILES" = 0 ]; then
            export MEDIA_ROOT="$MEDIA_DIR/"
        fi
        "${PYTHON_CMD[@]}" manage.py backup_tools verify -m - "${VERIFY_ARGS[@]}" <"$SNAPSHOT/manifest.json"
    )
fi
