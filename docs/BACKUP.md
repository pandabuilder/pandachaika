# Backup and Restore

Three things make up an install, and all three are needed to bring it back:

| What | Where | Why it matters |
|------|-------|----------------|
| PostgreSQL database | `db` service (Docker) or your server | Every gallery, archive, tag, user, wanted gallery, setting stored in the database. |
| Config folder | `/config` (Docker: `./config`), or the folder with `settings.yaml` | `settings.yaml`, and `.django_secret_key` when `DJANGO_SECRET_KEY` isn't set. **API tokens are stored as HMACs keyed with the secret key and sessions are signed with it**: restore with another key and every token and login stops working. |
| Media folder | `/media` (Docker: `./media`), `locations.media_root` | The archives (`galleries/...`), thumbnails and extracted images (`images/...`), mentions. |

Docker installs also need their deployment files: `.env` (database password, often `DJANGO_SECRET_KEY`), the compose
files, `nginx/` and `certs/`.

Not needed in a backup (they're rebuilt): static files (`collectstatic` runs at container start), Elasticsearch
indexes (`manage.py push-to-index -r -rg -rm`, plus `-rc -pc` for the content index, or the Elasticsearch
Maintenance page), and logs. Archives offloaded to [cold storage](COLD_STORAGE.md) live in the bucket, which is their
copy: the backup skips `cold_storage.local_prefix` (the bucket mount), and the bucket's own versioning or replication
is what protects them.

The scripts in [`scripts/`](../scripts) do all of this, and check it:

| Script | What it does |
|--------|--------------|
| [`backup.sh`](../scripts/backup.sh) | Writes a snapshot (database dump, config, deployment files, manifest) and mirrors the media folder. |
| [`verify-restore.sh`](../scripts/verify-restore.sh) | **Restore drill**: restores a snapshot into a throwaway PostgreSQL container and checks it. Touches nothing of the running install. |
| [`restore.sh`](../scripts/restore.sh) | Restores a snapshot into an install (**drops and recreates its database**), then checks it. |

They need `bash`, `tar`, `rsync`, and either Docker Compose (Docker installs) or the PostgreSQL client tools
(`pg_dump`, `pg_restore`, `psql`, `createdb`, `dropdb`; same major version as the server or newer) for native installs.
`verify-restore.sh` always needs Docker, for its throwaway database. They were written for Linux.

## Backing up

```bash
# Docker Compose install in /srv/pandachaika, backups to /backup/panda:
scripts/backup.sh --compose-dir /srv/pandachaika --keep 14 /backup/panda

# Native install (run from the checkout; settings from PANDA_CONFIG_DIR, or settings.yaml in the checkout):
PANDA_CONFIG_DIR=/home/panda/pandabackup/ scripts/backup.sh --keep 14 /backup/panda
```

If you copied `docker-compose.yml` to another file, add `--compose-file docker-compose.local.yml`. If the config or
media folders aren't the default ones, pass `--config-dir` / `--media-dir` (host paths). `--help` lists every option.

Each run writes `BACKUP_ROOT/snapshots/<UTC timestamp>/` (and points `BACKUP_ROOT/latest` at it):

| File | Content |
|------|---------|
| `manifest.json` | What the dump is expected to contain, taken right before it: rows and highest id per table, applied migrations, a fingerprint of the secret key (not the key), archive totals, app and PostgreSQL versions. |
| `db.pgdump` | `pg_dump -Fc` (compressed custom format), read back with `pg_restore --list` to make sure it's complete. |
| `config.tar.gz` | The config folder, without logs. |
| `deploy.tar.gz` | Docker only: `.env`, compose files, `nginx/`, `certs/`. |
| `extra.tar.gz` | The `--extra PATH` files, if any (nginx config of a native install, systemd units...). |
| `backup.info`, `media-rsync.txt` | Where the media went, durations, rsync statistics. |
| `SHA256SUMS` | Checksums of the files above. |

A snapshot is written to `<timestamp>.partial` and only renamed when complete, so an interrupted run never looks like
a good snapshot. Two runs can't overlap on the same `BACKUP_ROOT`.

**The media folder** is mirrored with rsync to `BACKUP_ROOT/media/` (or `--media-dest`, which can be remote:
`user@host:/path`). It's one mirror shared by all snapshots, updated incrementally, which suits a library that is
mostly written once. By default nothing is deleted from the mirror, so older snapshots still find the files of archives
deleted since; `--media-delete` makes it an exact mirror instead (then only the latest snapshot matches it). If you
need point-in-time copies of the media too, point a deduplicating backup tool (restic, borg, ZFS/btrfs snapshots...)
at the mirror or the media folder, and keep using `backup.sh` for the database and config.

The order matters: manifest, then database, then media. Files written after the dump are just extra files in the
mirror; a database row always has its file in the mirror (unless it was already missing).

**The snapshot holds secrets** (database password, secret key, provider credentials in `settings.yaml`, TLS key). The
script writes it with `umask 077`; keep `BACKUP_ROOT` private, and encrypt it if it leaves the machine.

### Scheduling

A cron job, for example nightly at 03:30, followed by a weekly restore drill:

```cron
30 3 * * *  /srv/pandachaika-src/scripts/backup.sh --compose-dir /srv/pandachaika --keep 14 /backup/panda >>/var/log/panda-backup.log 2>&1
0 6 * * 0   /srv/pandachaika-src/scripts/verify-restore.sh --image ghcr.io/pandabuilder/pandachaika:master /backup/panda/latest >>/var/log/panda-backup.log 2>&1
```

Both exit non-zero on failure, so a monitoring wrapper (healthchecks.io, systemd `OnFailure=`...) can alert on it.

## Restore drill (verification)

A backup that was never restored isn't a backup. `verify-restore.sh` does the database part of a real restore, on a
copy, and checks the result:

```bash
# Run the app from this checkout (needs its Python environment):
scripts/verify-restore.sh /backup/panda/latest

# Or from the app image (Docker installs); use the version the backup was taken with, or newer:
scripts/verify-restore.sh --image ghcr.io/pandabuilder/pandachaika:master /backup/panda/latest
```

1. Checks `SHA256SUMS`.
2. Starts a throwaway `postgres:<major version from the manifest>` container on a private network and restores
   `db.pgdump` into it. The time it takes is printed: it's most of the time a real restore takes.
3. Runs `manage.py backup_tools verify` against it, with the snapshot's config (and its `.env` for Docker installs) and
   the media mirror mounted read only. Elasticsearch is disabled and no migration is applied.
4. Removes the container, its volume and the extracted config (`--keep` leaves the database running to look around).

The verification checks:

| Check | Fails when |
|-------|------------|
| migrations (manifest) | A migration applied at backup time is missing. (Migrations newer than the backup are only a warning: `migrate` applies them.) |
| secret key | The secret key differs from the one at backup time (tokens and sessions would all be invalid). |
| tables (durable) | Users, galleries, archives, tags, wanted galleries, archive groups, providers or filter presets have fewer rows, or a lower highest id, than the manifest. Other tables (tasks, logs, matches, extracted images...) are cleaned up as part of normal operation, so differences there are warnings. |
| archive files | A sampled archive's file is missing, or has another size than recorded (or another CRC32, with `--crc32`). Archives marked as deleted and archives in cold storage are skipped. |
| thumbnails, extracted images | Never fail (they can be regenerated), but missing ones are listed as warnings. |

Archive files are checked on a random sample (`--sample 200` by default). The seed defaults to the date, so each drill
checks other archives, and passing the same `--seed` checks the same ones again. `--all-archives` checks every archive
(a `stat` each), `--crc32` reads the sampled files to compare checksums. If some archives were already missing before
the backup (see the Archive File Check tool), `--allow-missing N` tolerates them.

The same checks can be run by hand on any database:

```bash
python manage.py backup_tools manifest -o manifest.json          # what backup.sh records
python manage.py backup_tools verify -m manifest.json --crc32    # what the drill runs
python manage.py backup_tools verify --no-files                  # without a manifest: migrations only
```

## Restoring

`restore.sh` restores a snapshot into an install and verifies it against the manifest. **It drops and recreates the
target database.** It shows what it's going to do and asks to type `restore` (or pass `--yes`).

```bash
# Docker: stops the running services (except the database), restores, verifies, starts them again.
scripts/restore.sh --compose-dir /srv/pandachaika /backup/panda/snapshots/20261207T033000Z

# Native: stop the web server and the workers first.
PANDA_CONFIG_DIR=/home/panda/pandabackup/ scripts/restore.sh /backup/panda/latest
```

- **Database**: `dropdb` + `createdb` + `pg_restore --no-owner --exit-on-error` (objects end up owned by the
  connecting user). For a native user without the right to create databases, create an empty database yourself and
  pass `--no-recreate`. `--jobs N` restores in parallel (native only).
- **Config**: the current folder is copied to `<config>.pre-restore-<timestamp>`, then `config.tar.gz` is extracted
  over it. On a native install, the target database is always the one configured *before* the restore; if the
  restored `settings.yaml` points at another one, a warning says so, fix its `database` section before starting.
- **Media**: rsync from the mirror recorded in the snapshot (or `--media-src`), without deleting anything unless
  `--media-delete`. The cold storage folder is never written to.
- `--no-db`, `--no-config`, `--no-media` restore only some parts.

Afterwards: if the code is newer than the backup, apply migrations (Docker does it at start), rebuild the Elasticsearch
indexes if used, and check a few pages.

### Restoring on a new machine

1. Install Docker and clone the repository, or install the app natively.
2. Copy the snapshot and the media mirror over (or mount them).
3. Docker: create the compose folder and extract `deploy.tar.gz` into it (`tar -xzf deploy.tar.gz -C /srv/pandachaika`),
   adjust `.env` / the compose file if paths or hosts changed, and start only the database:
   `docker compose up -d db`. Native: extract `config.tar.gz` into the config folder and point its `database` section
   at the new server (an empty database works, or one `restore.sh` can create).
4. Run `restore.sh` as above. Docker: `docker compose up -d` afterwards if the app services weren't running yet.
