"""Reloading settings.yaml in every process: the web server workers and the worker runners.

settings.yaml is read by each process when it starts. Applying a changed file (settings editor "Apply changes", or the
``reload_settings`` tool) bumps the generation in ``workers.ConfigGeneration``; every process checks it (the web
server in ``ConfigReloadMiddleware``, the worker runner in its loop and before each task, at most every
``CHECK_SECONDS`` otherwise) and reloads the file when it's newer than the one it loaded.

Some keys are only read when a process starts (Django settings, database connections, the schedulers' timers):
a reload doesn't change them, and ``restart_needed`` says which process has to be restarted for them.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import threading
import time
import typing
from datetime import timedelta

import django.utils.timezone as django_tz
import yaml
from django.db import DatabaseError, transaction
from django.db.models import F

from workers.models import ConfigGeneration, WorkerProcess

if typing.TYPE_CHECKING:
    from core.base.setup import Settings

logger = logging.getLogger(__name__)

CHECK_SECONDS = 5.0

WEB = "web"
WORKERS = "workers"
SERVER = "server"

RESTART_LABELS = {
    WEB: "web server (Tools > Restart web server)",
    WORKERS: "workers (Tools > Restart workers)",
    SERVER: "server process itself (stop and start it: bind address, port and worker count)",
}

# settings.yaml keys (dotted prefixes) read only when a process starts, and which processes. Best effort: a key
# missing here is reloaded, but whatever read it at start keeps the old value.
_STARTUP_ONLY: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("database", (WEB, WORKERS)),
    ("elasticsearch", (WEB, WORKERS)),
    ("mail_logging", (WEB, WORKERS)),
    ("general.db_engine", (WEB, WORKERS)),
    ("general.django_secret_key", (WEB, WORKERS)),
    ("general.django_debug_mode", (WEB, WORKERS)),
    ("general.force_log_level", (WEB, WORKERS)),
    ("general.sql_log_level", (WEB, WORKERS)),
    ("general.disable_sql_log", (WEB, WORKERS)),
    ("general.sql_log_", (WEB, WORKERS)),
    ("locations.media_root", (WEB, WORKERS)),
    ("locations.static_root", (WEB,)),
    ("locations.static_overrides_dir", (WEB,)),
    ("locations.log_location", (WEB, WORKERS)),
    ("urls.media_url", (WEB,)),
    ("urls.static_url", (WEB,)),
    ("urls.viewer_main_url", (WEB,)),
    ("urls.behind_proxy", (WEB,)),
    ("urls.cors_", (WEB,)),
    ("webserver", (SERVER,)),
    ("general.process_pool_workers", (WORKERS,)),
    ("general.parallel_post_downloaders", (WORKERS,)),
    ("general.queue_archive_downloads", (WORKERS,)),
    ("general.archive_download_queue_", (WORKERS,)),
    ("general.download_progress_checker_", (WORKERS,)),
    ("archive_download_queue", (WORKERS,)),
    ("auto_wanted.startup", (WORKERS,)),
    ("auto_wanted.cycle_timer", (WORKERS,)),
    ("autoupdater.startup", (WORKERS,)),
    ("monitored_links.enable", (WORKERS,)),
    ("retention.enabled", (WORKERS,)),
    ("retention.schedule_interval_hours", (WORKERS,)),
    ("admin_report.enable", (WORKERS,)),
    ("admin_report.check_interval_minutes", (WORKERS,)),
    ("notifications.enable", (WORKERS,)),
    ("notifications.dispatch_interval_seconds", (WORKERS,)),
)


@dataclasses.dataclass
class ReloadRequest:
    generation: int
    changed: list[str]
    restart_needed: dict[str, list[str]]


_reload_lock = threading.Lock()


def changed_paths(old: typing.Any, new: typing.Any, prefix: str = "") -> list[str]:
    """Dotted paths of the values that differ between two parsed settings.yaml (lists compare as a whole)."""
    if isinstance(old, dict) and isinstance(new, dict):
        paths: list[str] = []
        for key in list(old) + [k for k in new if k not in old]:
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in old or key not in new:
                paths.append(path)
            else:
                paths.extend(changed_paths(old[key], new[key], path))
        return paths
    return [] if old == new else [prefix or "(root)"]


def restart_needed(paths: typing.Iterable[str]) -> dict[str, list[str]]:
    """The changed keys a reload can't apply, by the process to restart (``web``, ``workers``, ``server``)."""
    result: dict[str, list[str]] = {}
    for path in paths:
        scopes_hit: set[str] = set()
        for key_prefix, scopes in _STARTUP_ONLY:
            covers_key = path == key_prefix or path.startswith(
                key_prefix if key_prefix.endswith("_") else key_prefix + "."
            )
            # A whole section added or removed ("general") covers the startup-only keys in it.
            in_section = key_prefix.startswith(path + ".")
            if covers_key or in_section:
                scopes_hit.update(scopes)
        for scope in sorted(scopes_hit):
            result.setdefault(scope, []).append(path)
    return result


def settings_file_path(settings: Settings) -> str:
    return os.path.join(settings.default_dir, "settings.yaml")


def read_settings_file(settings: Settings) -> dict[str, typing.Any]:
    with open(settings_file_path(settings), "r", encoding="utf-8-sig") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


def current_generation() -> int:
    value = (
        ConfigGeneration.objects.filter(pk=ConfigGeneration.SINGLETON_PK)
        .values_list("generation", flat=True)
        .first()
    )
    return int(value or 0)


def request_config_reload(settings: Settings, *, user: typing.Any = None) -> ReloadRequest:
    """Make every process reload settings.yaml (this one right away). The file should be validated before.

    ``changed`` compares the file with what this process has loaded; ``restart_needed`` with what it read when it
    started (the other processes may have started at another time).
    """
    new_config = read_settings_file(settings)
    changed = changed_paths(settings.config or {}, new_config)
    restart = restart_needed(changed_paths(settings.startup_config or settings.config or {}, new_config))
    with transaction.atomic():
        ConfigGeneration.objects.get_or_create(pk=ConfigGeneration.SINGLETON_PK)
        ConfigGeneration.objects.filter(pk=ConfigGeneration.SINGLETON_PK).update(
            generation=F("generation") + 1,
            requested_at=django_tz.now(),
            requested_by=user if user is not None and getattr(user, "is_authenticated", False) else None,
            changed_keys=changed,
            restart_needed=restart,
        )
        generation = current_generation()
    logger.info(
        "Requested a settings.yaml reload in every process (generation %d): %s",
        generation,
        ", ".join(changed) or "no changes",
    )
    check_config_reload(settings, force=True)
    return ReloadRequest(generation=generation, changed=changed, restart_needed=restart)


def check_config_reload(settings: Settings, *, force: bool = False) -> bool:
    """Reload settings.yaml into ``settings`` if a newer generation was applied. True if reloaded.

    Without ``force`` the database is checked at most every ``CHECK_SECONDS``. The first check of a process only
    reloads when a generation was ever applied (the process read the file when it started). A file that can't be
    loaded is logged and skipped until the next generation.
    """
    now = time.monotonic()
    if not force and now - settings.config_checked_at < CHECK_SECONDS:
        return False
    settings.config_checked_at = now
    try:
        generation = current_generation()
    except DatabaseError:
        logger.debug("Could not read the settings.yaml generation", exc_info=True)
        return False
    if generation == settings.config_generation:
        return False
    with _reload_lock:
        if generation == settings.config_generation:
            return False
        first_check = settings.config_generation is None
        settings.config_generation = generation
        if first_check and generation == 0:
            return False
        try:
            settings.load_config_from_file()
        except Exception:
            logger.exception("Could not reload settings.yaml (generation %d): keeping the settings loaded before", generation)
            return False
    from viewer.services.crawler_defaults import refresh_crawler_defaults

    refresh_crawler_defaults(settings, force=True)
    logger.info("Reloaded settings.yaml (generation %d).", generation)
    return True


def reload_status(threshold_seconds: int = 60) -> dict[str, typing.Any]:
    """The applied generation and the one each running worker runner has loaded (the web server workers don't
    register anywhere: they reload within ``CHECK_SECONDS`` of their next request)."""
    row = ConfigGeneration.objects.filter(pk=ConfigGeneration.SINGLETON_PK).first()
    cutoff = django_tz.now() - timedelta(seconds=threshold_seconds)
    workers = [
        {"pid": w.pid, "hostname": w.hostname, "config_generation": w.config_generation}
        for w in WorkerProcess.objects.filter(status="running", last_heartbeat__gte=cutoff).order_by("hostname", "pid")
    ]
    return {
        "generation": row.generation if row else 0,
        "requested_at": row.requested_at.isoformat() if row and row.requested_at else None,
        "requested_by": str(row.requested_by) if row and row.requested_by else None,
        "changed_keys": row.changed_keys if row else [],
        "restart_needed": row.restart_needed if row else {},
        "workers": workers,
        "workers_current": sum(1 for w in workers if row and w["config_generation"] == row.generation),
    }
