"""Crawler defaults saved from the crawler pages ("Keep these settings"), kept in the database (``CrawlerDefaults``).

They replace the settings.yaml values of the downloader and matcher priorities, ``replace_metadata`` and
``non_current_links_as_deleted``. Every process applies them to its own base settings with
``refresh_crawler_defaults``: the web server before showing or queueing a crawl, the worker runner before each task
it starts (and every few seconds, for its schedulers). So a save applies everywhere without writing settings.yaml or
restarting anything.

Task options are queued as the differences from the base settings, so the web server and the worker runner need the
same base: both refresh before queueing / running a task.
"""

from __future__ import annotations

import logging
import time
import typing
from collections.abc import Mapping

from django.db import DatabaseError, transaction

from viewer.models import CrawlerDefaults

if typing.TYPE_CHECKING:
    from core.base.setup import Settings

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 5.0


def refresh_crawler_defaults(settings: Settings, *, force: bool = False) -> bool:
    """Apply the saved crawler defaults to ``settings`` if they changed since the last time. True if applied.

    Without ``force`` the database is checked at most every ``REFRESH_SECONDS``.
    """
    now = time.monotonic()
    if not force and now - settings.crawler_defaults_checked_at < REFRESH_SECONDS:
        return False
    settings.crawler_defaults_checked_at = now
    try:
        row = (
            CrawlerDefaults.objects.filter(pk=CrawlerDefaults.SINGLETON_PK)
            .values("downloaders", "matchers", "replace_metadata", "non_current_links_as_deleted", "updated_at")
            .first()
        )
    except DatabaseError:
        logger.debug("Could not read the crawler defaults", exc_info=True)
        return False
    version = row["updated_at"] if row else None
    if version == settings.crawler_defaults_version:
        return False
    settings.apply_crawler_defaults(row or {}, version)
    return True


def _merge_priorities(saved: dict[str, int], submitted: Mapping[str, int], file_values: Mapping[str, int]) -> dict[str, int]:
    merged = dict(saved)
    for name, priority in submitted.items():
        if file_values.get(name) == priority:
            merged.pop(name, None)
        else:
            merged[name] = priority
    return merged


def save_crawler_defaults(
    settings: Settings,
    *,
    downloaders: Mapping[str, int] | None = None,
    matchers: Mapping[str, int] | None = None,
    replace_metadata: bool | None = None,
    non_current_links_as_deleted: bool | None = None,
    user: typing.Any = None,
) -> CrawlerDefaults:
    """Save crawler defaults (None: leave that value as it is) and apply them to ``settings``.

    Only what differs from settings.yaml is stored, so the file still decides the rest.
    """
    refresh_crawler_defaults(settings, force=True)
    file_values = settings.file_crawler_defaults()
    with transaction.atomic():
        CrawlerDefaults.objects.get_or_create(pk=CrawlerDefaults.SINGLETON_PK)
        obj = CrawlerDefaults.objects.select_for_update().get(pk=CrawlerDefaults.SINGLETON_PK)
        if downloaders is not None:
            obj.downloaders = _merge_priorities(obj.downloaders or {}, downloaders, file_values["downloaders"])
        if matchers is not None:
            obj.matchers = _merge_priorities(obj.matchers or {}, matchers, file_values["matchers"])
        if replace_metadata is not None:
            obj.replace_metadata = None if replace_metadata == file_values["replace_metadata"] else replace_metadata
        if non_current_links_as_deleted is not None:
            obj.non_current_links_as_deleted = (
                None
                if non_current_links_as_deleted == file_values["non_current_links_as_deleted"]
                else non_current_links_as_deleted
            )
        if user is not None and getattr(user, "is_authenticated", False):
            obj.user = user
        obj.save()
    refresh_crawler_defaults(settings, force=True)
    return obj


def reset_crawler_defaults(settings: Settings) -> None:
    """Forget the saved crawler defaults: settings.yaml decides again."""
    CrawlerDefaults.objects.filter(pk=CrawlerDefaults.SINGLETON_PK).delete()
    refresh_crawler_defaults(settings, force=True)


def saved_overrides(settings: Settings) -> dict[str, typing.Any]:
    """What the saved defaults change from settings.yaml, to show on the crawler pages."""
    row = CrawlerDefaults.objects.filter(pk=CrawlerDefaults.SINGLETON_PK).first()
    if row is None or row.is_empty():
        return {}
    file_values = settings.file_crawler_defaults()
    result: dict[str, typing.Any] = {"updated_at": row.updated_at, "user": row.user}
    for key in ("downloaders", "matchers"):
        changes = {name: (file_values[key].get(name), value) for name, value in (getattr(row, key) or {}).items()}
        if changes:
            result[key] = changes
    for flag in settings.CRAWLER_DEFAULT_FLAGS:
        value = getattr(row, flag)
        if value is not None:
            result[flag] = (file_values[flag], value)
    return result
