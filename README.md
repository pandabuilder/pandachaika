# Panda Backup (PandaGallery / Chaika)

Backend, crawler, matcher, and web viewer for archiving, organizing, and serving manga/doujinshi galleries in `.zip` format.

Powers [panda.chaika.moe](https://panda.chaika.moe).

> [!NOTE]
> Code is managed internally on another repository. This repository is maintained as a mirror and pushed to periodically.

---

## Key Features

- **Multi-Provider Crawling & Downloading**: Supports 14 built-in providers (`panda` / E-Hentai & ExHentai, `chaika`, `fakku`, `nhentai`, `irodori`, `j18`, `wanimagazine`, `nyaa`, `mega`, `mugimugi`, `nexus`, `twodmarket`, `doujinshi_mirror`, and `generic`). Downloads via archive/GP/credits, direct links, or torrents (including remote Transmission + FTPS/SFTP transfers) and standardizes archives to `.zip` (with automatic `.rar`/`.7z` conversion).
- **Online & Offline Archive Matching**: Matches local `.zip` archives against online providers (by title, CRC32, filesize, or first-image hash) and offline against galleries already stored in PostgreSQL (`core/matching/`), with candidate scoring, batch match-group review, and similarity tools.
- **Web Viewer, Reader & Management UI**:
  - Fast archive/gallery search with PostgreSQL trigram indexes and optional **Elasticsearch 8.x** full-text search and wanted-gallery matching.
  - **Smart Views** (`SavedFilterPreset`): reusable, shareable, and public-safe saved filters across search, managers, file checks, RSS feeds, and admin reports.
  - **Archive Groups**: static ordered collections and live **Dynamic Groups** backed by Smart Views or custom rules, with Explorer, Extended checking view, and a drag-and-drop React visual editor (`/archive-group-editor/`).
  - **Wanted Galleries & Automation**: Wanted Galleries, [Auto Wanted](docs/AUTO_WANTED.md) provider polling, [Auto Updater](docs/AUTO_UPDATER.md) age-based metadata refresh, Monitored Links, and a Wanted Funnel analytics dashboard.
  - **Release Completeness**: Tracks missing issues across monthly, weekly, and numbered periodicals ([docs/RELEASE_SERIES.md](docs/RELEASE_SERIES.md)).
  - **Cold Storage**: Offloads infrequently accessed archives to S3-compatible object storage with presigned downloads ([docs/COLD_STORAGE.md](docs/COLD_STORAGE.md)).
  - **Public Submissions & Operations**: Interactive `/submit/` page with live backup checks, collaborator Submit Queue, Archive Manager, File Check, Database Maintenance & Retention, and diff-only Change Logs.
- **Built-in Background Workers**: Persistent PostgreSQL-backed `TaskQueue` and scheduler runner (`python manage.py run_workers`) with a live Workers Dashboard (`/stats/workers/`) — no external Celery/Redis broker required.
- **Versioned JSON API & OpenAPI 3.1**: Command-based API at `/api/v1/`, interactive Swagger UI at `/api/v1/docs/`, OpenAPI schema at `/api/v1/openapi.json`, remote crawler operations at `/api/v1/remote/`, and browser userscript integration.

> [!IMPORTANT]
> - Archives are managed as `.zip` files; unpacked directory galleries are not supported.
> - **PostgreSQL** (16/17) is required. **SQLite and MySQL are unsupported.**

---

## Architecture Overview

| Path | Responsibility |
| :--- | :--- |
| `core/` | Framework-agnostic engine: providers (`core/providers/`), downloaders, local folder crawler, offline/online matching, config loader, hashing, image ops, process pool, and S3 cold storage. |
| `viewer/` | Main Django app: split domain models (`viewer/models/`), business services (`viewer/services/`), web/collaborator/API views (`viewer/views/`), management commands, static assets, and bundled Vite/React apps (`viewer/assets/`). |
| `workers/` | PostgreSQL-backed `TaskQueue`, `SchedulerState`, batch tasks, and `run_workers` management command. |
| `pandabackup/` | Django project settings, root URL routing, WSGI/ASGI entrypoints. |
| `templates/` | Django HTML templates using the **Chaika Deep Navy** UI (`dm-pages.css` / `dm-pages.js`). |
| `docs/` | Deployment, feature, and JSON API documentation (`docs/api/openapi.json`). |

---

## Requirements

- **Python**: 3.13 – 3.15 (CI tests 3.14 and 3.15)
- **Package Manager**: [`uv`](https://docs.astral.sh/uv/) (dependencies are locked in `pyproject.toml` and `uv.lock`)
- **Database**: PostgreSQL 16 or 17
- **Optional**:
  - Elasticsearch 8.x (for full-text search and wanted-gallery matching)
  - Nginx (reverse proxy for static/media serving and TLS)
  - `unrar` (if converting `.rar` archives to `.zip`)

---

## Quick Start (Docker Compose — Recommended)

The recommended deployment uses Docker Compose with separate web (`pandachaika`), dedicated background worker (`worker`), PostgreSQL 17 (`db`), Nginx (`nginx`), and optional Elasticsearch 8.19 (`elasticsearch`):

```bash
git clone https://github.com/pandabuilder/pandachaika
cd pandachaika
cp sample.env .env
# Edit .env (set DJANGO_SECRET_KEY, database credentials, PUID/PGID, etc.)

# Start using published images (ghcr.io/pandabuilder/pandachaika):
docker compose up -d

# Or build locally from source:
docker compose -f docker-compose.build.yml up -d --build

# Include optional Elasticsearch 8.x:
docker compose --profile elasticsearch up -d
```

Create an admin user after startup:

```bash
docker compose exec -e PANDA_CONFIG_DIR=/config/ \
  -e DJANGO_SUPERUSER_USERNAME=pandauser \
  -e DJANGO_SUPERUSER_PASSWORD=SECRET_PASSWORD \
  pandachaika python manage.py createsuperuser --email admin@example.com --noinput
```

See the full [Docker Setup Guide](docs/DOCKER.md) for single-container vs. multi-container mode, volumes, Nginx/TLS setup, and image tags.

---

## Manual / Local Installation

1. **Configure settings**:
   Copy [`default.yaml`](default.yaml) to `settings.yaml` and edit it before starting (especially the `database` section and media/config paths). Environment variables from [`sample.env`](sample.env) can also override YAML settings.

2. **Install dependencies with `uv`**:
   ```bash
   # Production dependencies:
   uv sync --locked --no-dev

   # Development, linting, and test dependencies:
   uv sync --locked --group dev --group ci
   ```

3. **Initialize the database, providers, and static assets**:
   ```bash
   uv run python manage.py migrate
   uv run python manage.py providers --scan-register
   uv run python manage.py createsuperuser
   uv run python manage.py collectstatic --noinput
   uv run python manage.py compress
   ```

   If using Elasticsearch, enable it in `settings.yaml` (or via `ELASTICSEARCH_ENABLE=true` / `ELASTICSEARCH_URL`) and populate the indexes:
   ```bash
   uv run python manage.py push_to_index -r -rg -rm
   ```

4. **Run the web server and background worker**:
   ```bash
   # Web server (Gunicorn on Unix, Waitress on Windows):
   uv run python server.py

   # Or Django's auto-reloading dev server:
   uv run python manage.py runserver 0.0.0.0:8090

   # Background worker (TaskQueue consumer + configured schedulers):
   uv run python manage.py run_workers
   ```

5. **CLI crawlers**:
   - Web crawler: `uv run python manage.py web_crawler`
   - Local folder crawler: `uv run python manage.py folder_crawler`

### Proxy Support

To route outbound requests through a proxy, export standard proxy environment variables:

```bash
export HTTP_PROXY="http://10.10.1.10:3128"
export HTTPS_PROXY="http://10.10.1.10:1080"
```

---

## Development & Testing

Tests require PostgreSQL (and optionally Elasticsearch for ES integration tests). Using ephemeral Docker containers keeps local testing isolated and aligned with CI:

```bash
# Start ephemeral PostgreSQL 17 for tests:
docker run -d --rm --name pg-panda-test \
  -e POSTGRES_DB=pandaweb -e POSTGRES_USER=pandaadmin -e POSTGRES_PASSWORD=pandaadmin \
  -p 127.0.0.1:55432:5432 postgres:17

# Run pytest (creates and migrates test_pandaweb automatically):
DATABASE_ENGINE=postgresql DATABASE_NAME=pandaweb DATABASE_USERNAME=pandaadmin \
DATABASE_PASSWORD=pandaadmin DATABASE_HOST=127.0.0.1 DATABASE_PORT=55432 \
DEBUG=true MEDIA_ROOT=/tmp/media/ STATIC_ROOT=/tmp/static/ \
  uv run pytest --durations=20

# Static checks (matching CI):
uv run ruff check --exclude=".venv" .
uv run mypy --show-traceback core pandabackup viewer workers

# Regenerate static OpenAPI schema after changing viewer/views/api/registry.py:
uv run python manage.py openapi_schema --update

# Clean up test container:
docker rm -f pg-panda-test
```

---

## Documentation

- [Docker Setup Guide](docs/DOCKER.md)
- [Public JSON API Documentation](docs/api/README.md) ([OpenAPI 3.1 Schema](docs/api/openapi.json))
- [Auto Updater Schedules](docs/AUTO_UPDATER.md)
- [Auto Wanted Sources](docs/AUTO_WANTED.md)
- [Release Completeness](docs/RELEASE_SERIES.md)
- [Archive Cold Storage](docs/COLD_STORAGE.md)
- [Archive Quality & Bloat Analysis, Recreation / Optimization](docs/ARCHIVE_ANALYSIS.md)
- [Backup and Restore](docs/BACKUP.md)
- [Notifications (Pushover, webhooks, email)](docs/NOTIFICATIONS.md)
- [Custom Themes & Visual Styling](docs/THEMING.md)
- [Changelog](CHANGELOG.md)
