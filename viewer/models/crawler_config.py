"""Crawler configuration that staff change from the web UI, kept in the database instead of settings.yaml.

settings.yaml holds what a process needs to start (database, paths, binaries, credentials) and the global defaults.
What's edited routinely from the UI lives here, so a change reaches every process (web server workers and the
``run_workers`` runner) without rewriting the file or restarting anything:

- ``BanRule``: the global ban filters (they were ``general.banned_tags``, ``banned_uploaders`` and
  ``banned_search_queries``).
- ``BacklogSource``: the backlog search sources (they were ``backlog_search.urls``).
- ``CrawlerDefaults``: the crawler options saved with "Keep these settings" on the crawler pages, applied over the
  values in settings.yaml (see ``viewer.services.crawler_defaults``).
"""

from django.conf import settings
from django.db import models
import django.utils.timezone as django_tz


class BanRule(models.Model):
    """A global ban filter: galleries that match it are discarded when crawling (unless the crawl ignores them)."""

    class Kind(models.TextChoices):
        TAG = "tag", "Tag"
        UPLOADER = "uploader", "Uploader"
        SEARCH_QUERY = "search_query", "Search query"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    value = models.CharField(
        max_length=1000,
        help_text="Exact tag (scope:name), exact uploader name, or an Elasticsearch query_string expression.",
    )
    notes = models.TextField(blank=True, default="")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=django_tz.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "value"]
        constraints = [models.UniqueConstraint(fields=["kind", "value"], name="banrule_kind_value_unique")]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.value}"


class BacklogSource(models.Model):
    """A search URL used to look for a wanted gallery or a release series issue (backlog search).

    The query is appended to ``url`` URL-encoded, so ``url`` ends with the search parameter, e.g. ``...&f_search=``.
    """

    name = models.CharField(max_length=100, unique=True)
    url = models.URLField(max_length=2000, help_text="Search URL; the query is appended to it, URL-encoded.")
    active = models.BooleanField(default=True, help_text="Offered in the backlog search dialogs.")
    position = models.PositiveSmallIntegerField(default=0, help_text="Order in the backlog search dialogs.")
    notes = models.TextField(blank=True, default="")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=django_tz.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "name"]

    def __str__(self) -> str:
        return self.name


class CrawlerDefaults(models.Model):
    """The crawler options saved from the crawler pages ("Keep these settings"), over the values in settings.yaml.

    There's a single row (``load()``). Only the values that differ from settings.yaml are stored: an empty dict or a
    null means "use settings.yaml".
    """

    SINGLETON_PK = 1

    downloaders = models.JSONField(default=dict, blank=True, help_text="Downloader name to priority.")
    matchers = models.JSONField(default=dict, blank=True, help_text="Matcher name to priority.")
    replace_metadata = models.BooleanField(null=True, blank=True)
    non_current_links_as_deleted = models.BooleanField(null=True, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Crawler defaults"

    def __str__(self) -> str:
        return "Crawler defaults"

    @classmethod
    def load(cls) -> "CrawlerDefaults":
        obj, _ = cls.objects.get_or_create(pk=cls.SINGLETON_PK)
        return obj

    def is_empty(self) -> bool:
        return (
            not self.downloaders
            and not self.matchers
            and self.replace_metadata is None
            and self.non_current_links_as_deleted is None
        )
