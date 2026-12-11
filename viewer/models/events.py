import typing
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import QuerySet
import django.utils.timezone as django_tz
from django.utils.translation import gettext_lazy as _



class EventLog(models.Model):
    content_type = models.ForeignKey(ContentType, null=True, on_delete=models.SET_NULL)
    object_id = models.PositiveBigIntegerField(null=True)
    content_object = GenericForeignKey("content_type", "object_id")
    action = models.CharField(max_length=50, db_index=True)
    reason = models.CharField(max_length=200, blank=True, null=True, default="")
    data = models.CharField(max_length=2000, blank=True, null=True, default="")
    result = models.CharField(max_length=200, blank=True, null=True, default="")
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    create_date = models.DateTimeField(default=django_tz.now, db_index=True)

    class Meta:
        verbose_name_plural = "Event logs"
        ordering = ["-create_date"]
        permissions = (
            ("read_all_logs", "Can view a general log from all users"),
            ("read_activity_logs", "Can view a general log for all activity, no users"),
        )


# Generalization of the Auto_Search system, allowing multiple links per provider, and different frequencies.
# If there's pagination, it's handled by the parser. In that case, you should specify a stop page to avoid parsing all
# pages available on a feed.
# For now, we only deal with a URL and proxy as attributes passed down to the crawler,
# so it can work with already existing parsers.
# There should be a generic parser, with that we can enable the more generic parameters: query object, post, etc

class MonitoredLink(models.Model):
    name = models.CharField(max_length=200)
    url = models.URLField(max_length=2000)
    description = models.TextField(blank=True, default="")
    # Disabled until a generic handler for this parameters is implemented.
    # query_object = models.JSONField(blank=True, null=True)
    # post_request = models.BooleanField(default=False)
    # post_body = models.JSONField(blank=True, null=True)

    # This field could be considered redundant, each link should be associated automatically with a provider.
    provider = models.ForeignKey("viewer.Provider", on_delete=models.SET_NULL, null=True, blank=True)
    # Overrides whatever is setup on OwnSettings for each provider.
    proxy = models.CharField(max_length=200, blank=True, null=True)
    stop_page = models.IntegerField(blank=True, null=True)

    class StopOnSeenChoices(models.TextChoices):
        FOLLOW_GLOBAL = "follow_global", _("Follow global")
        ON = "on", _("On")
        OFF = "off", _("Off")

    stop_on_seen_link = models.CharField(
        max_length=20,
        choices=StopOnSeenChoices.choices,
        default=StopOnSeenChoices.FOLLOW_GLOBAL,
        help_text=_("Stop processing when encountering a link seen before (follow global setting, on, or off)."),
    )

    class AlreadySeenLinksMode(models.TextChoices):
        DONT_USE = "dont_use", _("Don't use already seen links")
        USE_BEFORE_NOW = "use_before_now", _("Use already links X time before from now")

    already_seen_links_mode = models.CharField(
        max_length=30,
        choices=AlreadySeenLinksMode.choices,
        default=AlreadySeenLinksMode.DONT_USE,
        help_text=_("When encountering an already seen link, whether to add previously processed links from the seen table."),
    )

    how_long_after_already_seen = models.DurationField(
        blank=True,
        null=True,
        default=None,
        help_text=_("Time duration before now to include already seen links (e.g. '1 00:00:00' for 1 day, '02:00:00' for 2 hours)."),
    )

    priority = models.IntegerField(
        default=10,
        blank=True,
        db_index=True,
        help_text="Priority for queue tasks. Lower value means higher priority.",
    )
    enabled = models.BooleanField(default=False)
    auto_start = models.BooleanField(default=False)
    # When separate_frequencies is off, `frequency` drives the whole pipeline in one go (capture links from the
    # index/feed pages, then call the API, compare and process). When it is on, `capture_frequency` only drives
    # the capture of new links (stored as pending ProcessedLinks), and `frequency` drives the processing of the
    # pending links (API calls, wanted/global filters, downloads).
    frequency = models.DurationField(
        help_text=_("Crawl interval. With separate frequencies enabled, this is the interval to process captured links."),
    )
    separate_frequencies = models.BooleanField(
        default=False,
        help_text=_("Capture new links from the pages/feeds and process them (API, comparison) on separate timers."),
    )
    capture_frequency = models.DurationField(
        blank=True,
        null=True,
        default=None,
        help_text=_("Interval to capture new links from the pages/feeds. Only used with separate frequencies."),
    )
    last_capture_run = models.DateTimeField(blank=True, null=True, editable=False)
    last_process_run = models.DateTimeField(blank=True, null=True, editable=False)

    use_limited_wanted_galleries = models.BooleanField(default=False)
    limited_wanted_galleries = models.ManyToManyField("viewer.WantedGallery", blank=True)

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    create_date = models.DateTimeField(default=django_tz.now, db_index=True)
    last_modified = models.DateTimeField(auto_now=True, blank=True, null=True)

    class Meta:
        verbose_name_plural = "Monitored Links"
        ordering = ["-create_date"]
        permissions = (("view_monitored_links", "Can view a general view of all monitored links"),)

    def __str__(self) -> str:
        return self.name

    @property
    def stop_on_seen(self) -> str:
        return self.stop_on_seen_link

    @stop_on_seen.setter
    def stop_on_seen(self, value: str) -> None:
        self.stop_on_seen_link = value

    @property
    def stop_on_seen_links(self) -> str:
        return self.stop_on_seen_link

    @stop_on_seen_links.setter
    def stop_on_seen_links(self, value: str) -> None:
        self.stop_on_seen_link = value

    @property
    def already_seen_mode(self) -> str:
        return self.already_seen_links_mode

    @already_seen_mode.setter
    def already_seen_mode(self, value: str) -> None:
        self.already_seen_links_mode = value

    @property
    def how_long_after_already_seen_mode(self) -> str:
        return self.already_seen_links_mode

    @how_long_after_already_seen_mode.setter
    def how_long_after_already_seen_mode(self, value: str) -> None:
        self.already_seen_links_mode = value

    @property
    def already_seen_duration(self) -> timedelta | None:
        return self.how_long_after_already_seen

    @already_seen_duration.setter
    def already_seen_duration(self, value: timedelta | None) -> None:
        self.how_long_after_already_seen = value

    @property
    def seen_links_window(self) -> timedelta | None:
        return self.how_long_after_already_seen

    @seen_links_window.setter
    def seen_links_window(self, value: timedelta | None) -> None:
        self.how_long_after_already_seen = value

    @property
    def uses_separate_frequencies(self) -> bool:
        return bool(self.separate_frequencies and self.capture_frequency)

    @property
    def shortest_interval(self) -> timedelta:
        """How often the scheduler needs to wake up for this link."""
        if self.capture_frequency is not None and self.uses_separate_frequencies:
            return min(self.frequency, self.capture_frequency)
        return self.frequency

    @property
    def scheduler_name(self) -> str:
        return f"link_monitor_{self.pk}"

    @property
    def is_running(self) -> bool:
        """Check whether this monitored link's scheduler is currently active."""
        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        if getattr(crawler_settings, "is_worker_process", False):
            workers = getattr(settings, "WORKERS", None)
            if workers:
                for lm in getattr(workers, "timed_link_monitors", []):
                    if lm.monitored_link.pk == self.pk:
                        return lm.is_running_locally()
        from workers.models import SchedulerState
        return SchedulerState.is_scheduler_running(self.scheduler_name)

    def get_scheduler_state(self) -> typing.Any | None:
        from workers.models import SchedulerState
        return SchedulerState.objects.filter(name=self.scheduler_name).first()

    def start_running(self) -> None:
        """Start running this monitored link. In webapp, dispatches command to worker process."""
        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        if getattr(crawler_settings, "is_worker_process", False):
            workers = getattr(settings, "WORKERS", None)
            if workers:
                for lm in getattr(workers, "timed_link_monitors", []):
                    if lm.monitored_link.pk == self.pk:
                        lm.start_running(timer=self.shortest_interval.total_seconds(), force_local=True)
                        return
        from workers.models import SchedulerState
        SchedulerState.request_command(self.scheduler_name, "start", str(self.shortest_interval.total_seconds()))

    def force_run(self) -> None:
        """Force an immediate execution of this monitored link."""
        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        if getattr(crawler_settings, "is_worker_process", False):
            workers = getattr(settings, "WORKERS", None)
            if workers:
                for lm in getattr(workers, "timed_link_monitors", []):
                    if lm.monitored_link.pk == self.pk:
                        lm.force_run(force_local=True)
                        return
        from workers.models import SchedulerState
        SchedulerState.request_command(self.scheduler_name, "force_run")

    def stop_running(self) -> None:
        """Stop running this monitored link."""
        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        if getattr(crawler_settings, "is_worker_process", False):
            workers = getattr(settings, "WORKERS", None)
            if workers:
                for lm in getattr(workers, "timed_link_monitors", []):
                    if lm.monitored_link.pk == self.pk:
                        lm.stop_running(force_local=True)
                        return
        from workers.models import SchedulerState
        SchedulerState.request_command(self.scheduler_name, "stop")

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        if self.priority is None:
            self.priority = 10
        is_new = self.pk is None
        super().save(*args, **kwargs)
        from workers.models import SchedulerState

        SchedulerState.objects.update_or_create(
            name=self.scheduler_name,
            defaults={
                "display_name": f"MonitoredLink: {self.name}",
                "schedule_type": "scheduler",
                "cycle_timer": self.shortest_interval.total_seconds(),
            },
        )

        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        is_worker = bool(getattr(crawler_settings, "is_worker_process", False))

        if is_worker:
            workers = getattr(settings, "WORKERS", None)
            if workers:
                is_present = False
                for timed_link_monitor in workers.timed_link_monitors:
                    if timed_link_monitor.monitored_link.pk == self.pk:
                        is_present = True
                        timed_link_monitor.monitored_link = self
                        timed_link_monitor.timer = self.frequency.total_seconds()
                        timed_link_monitor.original_timer = self.frequency
                        timed_link_monitor.link_name = self.name
                        if not self.enabled:
                            timed_link_monitor.stop_running(force_local=True)
                        elif timed_link_monitor.is_running_locally():
                            timed_link_monitor.stop_running(force_local=True)
                            timed_link_monitor.start_running(force_local=True)
                        break
                if not is_present and getattr(getattr(crawler_settings, "monitored_links", None), "enable", False):
                    workers.add_new_link_monitor(crawler_settings, self, start_thread=self.auto_start and self.enabled)
        else:
            if self.enabled:
                if is_new and self.auto_start:
                    SchedulerState.request_command(self.scheduler_name, "start", str(self.shortest_interval.total_seconds()))
                else:
                    SchedulerState.request_command(self.scheduler_name, "reload", str(self.shortest_interval.total_seconds()))
            else:
                SchedulerState.request_command(self.scheduler_name, "stop")

    def delete(self, *args: typing.Any, **kwargs: typing.Any) -> tuple[int, dict[str, int]]:
        sched_name = self.scheduler_name
        crawler_settings = getattr(settings, "CRAWLER_SETTINGS", None)
        is_worker = bool(getattr(crawler_settings, "is_worker_process", False))

        if is_worker:
            workers = getattr(settings, "WORKERS", None)
            if workers:
                for timed_link_monitor in list(workers.timed_link_monitors):
                    if timed_link_monitor.monitored_link.pk == self.pk:
                        timed_link_monitor.stop_running(force_local=True)
                        workers.timed_link_monitors.remove(timed_link_monitor)
            from workers.models import SchedulerState
            SchedulerState.objects.filter(name=sched_name).delete()
        else:
            from workers.models import SchedulerState
            SchedulerState.request_command(sched_name, "delete")

        deleted = super().delete(*args, **kwargs)
        return deleted


class MonitoredLinkRun(models.Model):
    """What a single crawler run of a monitored link found and did, to judge whether its configuration fits.

    A capture run (or the capture part of a full run) reports the links found on the index/feed pages, split in
    the ones never seen before by this monitored link and the ones already known from earlier runs (the overlap).
    A process run (or the process part of a full run) reports what happened to the links sent to the API."""

    class Kind(models.TextChoices):
        # Separate frequencies, capture phase: only stores the links found.
        CAPTURE = "capture", _("Capture")
        # Separate frequencies, process phase: only processes the stored links.
        PROCESS = "process", _("Process")
        # Single frequency: captures and processes in the same run.
        FULL = "full", _("Capture + process")

    class StopReason(models.TextChoices):
        SEEN_LINK = "seen_link", _("Reached a seen link")
        STOP_PAGE = "stop_page", _("Reached the stop page")
        END_OF_RESULTS = "end_of_results", _("End of results")
        FEED = "feed", _("Read the feed")
        NO_RESPONSE = "no_response", _("No response")
        REPEATED_PAGE = "repeated_page", _("Next page didn't change")

    monitored_link = models.ForeignKey(MonitoredLink, on_delete=models.CASCADE, related_name="runs")
    provider = models.ForeignKey("viewer.Provider", on_delete=models.SET_NULL, null=True, blank=True)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    started = models.DateTimeField(default=django_tz.now, db_index=True)
    # Empty while the run is ongoing (or if the worker died mid-run).
    finished = models.DateTimeField(blank=True, null=True)

    # Link capture.
    pages_crawled = models.PositiveIntegerField(default=0)
    links_found = models.PositiveIntegerField(default=0, help_text=_("Links read from the index/feed pages."))
    links_new = models.PositiveIntegerField(default=0, help_text=_("Found links never seen before by this monitored link."))
    links_known = models.PositiveIntegerField(
        default=0, help_text=_("Found links already seen by an earlier run (overlap between runs).")
    )
    stop_reason = models.CharField(max_length=30, choices=StopReason.choices, blank=True, default="")

    # Link processing.
    pending_loaded = models.PositiveIntegerField(default=0, help_text=_("Captured links taken from the pending queue."))
    recent_added = models.PositiveIntegerField(
        default=0, help_text=_("Already seen links added again by the 'already seen links' window.")
    )
    links_to_process = models.PositiveIntegerField(default=0, help_text=_("Links sent to the database check and API."))
    links_in_database = models.PositiveIntegerField(default=0, help_text=_("Links whose gallery was already in the database."))
    links_evaluated = models.PositiveIntegerField(default=0, help_text=_("Galleries whose metadata was fetched and checked."))
    links_accepted = models.PositiveIntegerField(default=0, help_text=_("Galleries passed on to the downloaders."))
    wanted_matches = models.PositiveIntegerField(default=0, help_text=_("Galleries that matched a wanted gallery."))
    links_banned = models.PositiveIntegerField(default=0, help_text=_("Galleries discarded by the banned data checks."))
    api_errors = models.PositiveIntegerField(default=0)
    pending_processed = models.PositiveIntegerField(default=0, help_text=_("Captured links processed by this run."))
    pending_retried = models.PositiveIntegerField(
        default=0, help_text=_("Captured links that couldn't be processed, left pending for the next run.")
    )
    pending_failed = models.PositiveIntegerField(default=0, help_text=_("Captured links given up on after too many attempts."))

    error = models.TextField(blank=True, default="")

    class Meta:
        verbose_name_plural = "Monitored link runs"
        ordering = ["-started"]
        indexes = [
            models.Index(fields=["monitored_link", "-started"], name="mlrun_link_started_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.monitored_link_id} {self.kind} {self.started}"

    @property
    def captures(self) -> bool:
        return self.kind in (self.Kind.CAPTURE, self.Kind.FULL)

    @property
    def processes(self) -> bool:
        return self.kind in (self.Kind.PROCESS, self.Kind.FULL)

    @property
    def duration(self) -> timedelta | None:
        if self.finished is None:
            return None
        return self.finished - self.started

    @property
    def overlap_ratio(self) -> float | None:
        """Share of the links found that an earlier run had already seen."""
        if not self.links_found:
            return None
        return self.links_known / self.links_found

    @property
    def reached_end(self) -> bool:
        """Whether the run read everything there was to read, so it couldn't have missed links."""
        return self.stop_reason in (
            self.StopReason.SEEN_LINK,
            self.StopReason.END_OF_RESULTS,
            self.StopReason.REPEATED_PAGE,
        )

    @property
    def possible_gap(self) -> bool:
        """Every link found was new and the run stopped before getting back to the known ones: the links published
        between the last page read and the previous run were never seen. Not meaningful for the very first run."""
        return bool(
            self.captures
            and self.finished is not None
            and self.links_new > 0
            and self.links_known == 0
            and not self.reached_end
            and self.stop_reason != self.StopReason.NO_RESPONSE
        )



class DownloadEventQuerySet(models.QuerySet):
    def in_progress(self, **kwargs: typing.Any) -> QuerySet:
        return self.filter(completed=False, **kwargs)

    def queued(self, **kwargs: typing.Any) -> QuerySet:
        return self.filter(completed=False, failed=False, status=DownloadEvent.Status.QUEUED, **kwargs)

    def downloading(self, **kwargs: typing.Any) -> QuerySet:
        return self.filter(completed=False, failed=False, status=DownloadEvent.Status.IN_PROGRESS, **kwargs)

    def completed(self, **kwargs: typing.Any) -> QuerySet:
        return self.filter(completed=True, failed=False, **kwargs)

    def failed(self, **kwargs: typing.Any) -> QuerySet:
        return self.filter(failed=True, **kwargs)


class DownloadEventManager(models.Manager["DownloadEvent"]):
    def get_queryset(self) -> DownloadEventQuerySet:
        return DownloadEventQuerySet(self.model, using=self._db)

    def in_progress(self, **kwargs: typing.Any) -> QuerySet:
        return self.get_queryset().in_progress(**kwargs)

    def queued(self, **kwargs: typing.Any) -> QuerySet:
        return self.get_queryset().queued(**kwargs)

    def downloading(self, **kwargs: typing.Any) -> QuerySet:
        return self.get_queryset().downloading(**kwargs)

    def completed(self, **kwargs: typing.Any) -> QuerySet:
        return self.get_queryset().completed(**kwargs)

    def failed(self, **kwargs: typing.Any) -> QuerySet:
        return self.get_queryset().failed(**kwargs)



class DownloadEvent(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    name = models.CharField()
    archive = models.ForeignKey("viewer.Archive", on_delete=models.SET_NULL, blank=True, null=True)
    gallery = models.ForeignKey("viewer.Gallery", on_delete=models.SET_NULL, blank=True, null=True)
    progress = models.FloatField(default=0.0)
    total_size = models.BigIntegerField(default=0)
    failed = models.BooleanField(default=False)
    completed = models.BooleanField(default=False)
    method = models.CharField()
    agent = models.CharField()
    download_id = models.CharField()
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.IN_PROGRESS,
        db_index=True,
    )
    provider = models.CharField(max_length=50, blank=True, default="", db_index=True)
    download_url = models.TextField(blank=True, default="")
    request_options = models.JSONField(default=dict, blank=True)
    attempts = models.IntegerField(default=0)
    max_attempts = models.IntegerField(default=3)
    error_message = models.TextField(blank=True, default="")
    priority = models.IntegerField(default=10, db_index=True)
    worker_pid = models.IntegerField(blank=True, null=True)
    create_date = models.DateTimeField(auto_now_add=True)
    started_date = models.DateTimeField("Started date", blank=True, null=True)
    completed_date = models.DateTimeField("Posted date", blank=True, null=True)

    objects = DownloadEventManager()

    @property
    def effective_status(self) -> str:
        """Return the effective status resolving any discrepancies with completed/failed booleans."""
        if self.completed:
            if self.failed:
                if self.status in (self.Status.FAILED, self.Status.CANCELLED):
                    return self.status
                return self.Status.FAILED
            if self.status != self.Status.COMPLETED:
                return self.Status.COMPLETED
            return self.status
        if self.failed:
            if self.status in (self.Status.FAILED, self.Status.CANCELLED):
                return self.status
            return self.Status.FAILED
        return self.status

    @property
    def effective_provider(self) -> str:
        """Return provider for this download event, falling back to linked gallery or archive provider."""
        if self.provider:
            return self.provider
        if self.gallery and self.gallery.provider:
            return str(self.gallery.provider)
        if self.archive:
            archive_gallery = getattr(self.archive, "gallery", None)
            if archive_gallery and getattr(archive_gallery, "provider", None):
                return str(archive_gallery.provider)
        return ""

    def sync_status_with_flags(self) -> None:
        """Synchronize status and completed/failed booleans."""
        if self.completed:
            if self.failed:
                if self.status not in (self.Status.FAILED, self.Status.CANCELLED):
                    self.status = self.Status.FAILED
            else:
                if self.status != self.Status.COMPLETED:
                    self.status = self.Status.COMPLETED
        elif self.failed:
            self.completed = True
            if self.status not in (self.Status.FAILED, self.Status.CANCELLED):
                self.status = self.Status.FAILED
        elif self.status == self.Status.COMPLETED:
            self.completed = True
        elif self.status in (self.Status.FAILED, self.Status.CANCELLED):
            self.completed = True
            self.failed = True

    def _recycle_empty_archive(self, reason: str = "") -> None:
        if self.archive_id:
            try:
                archive = self.archive
                if archive and not archive.crc32 and not archive.is_recycled():
                    qs = DownloadEvent.objects.filter(archive_id=archive.pk, completed=False).exclude(
                        status__in=[self.Status.COMPLETED, self.Status.FAILED, self.Status.CANCELLED]
                    )
                    if self.pk:
                        qs = qs.exclude(pk=self.pk)
                    if not qs.exists():
                        archive.move_to_recycle_bin(reason=reason or f"Download {self.status}")
            except Exception:
                pass

    def save(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        orig_status = self.status
        orig_completed = self.completed
        orig_failed = self.failed

        self.sync_status_with_flags()

        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields_set = set(update_fields)
            state_fields = {"status", "completed", "failed"}
            if (
                bool(update_fields_set & state_fields)
                or self.status != orig_status
                or self.completed != orig_completed
                or self.failed != orig_failed
            ):
                update_fields_set.update(state_fields)
            kwargs["update_fields"] = list(update_fields_set)

        super().save(*args, **kwargs)

        if self.status in (self.Status.FAILED, self.Status.CANCELLED) or self.failed:
            self._recycle_empty_archive(
                reason=f"Download {self.status}: {self.error_message or 'Download failed'}"
            )

    def finish_download(self):
        self.progress = 100
        self.completed = True
        self.status = self.Status.COMPLETED
        self.completed_date = django_tz.now()

    def set_as_failed(self, error_message: str = ""):
        self.failed = True
        self.completed = True
        self.status = self.Status.FAILED
        if error_message:
            self.error_message = error_message
        self.completed_date = django_tz.now()
        self._recycle_empty_archive(
            reason=f"Download failed: {error_message}" if error_message else "Download failed"
        )

    def set_as_cancelled(self):
        self.failed = True
        self.completed = True
        self.status = self.Status.CANCELLED
        self.completed_date = django_tz.now()
        self._recycle_empty_archive(reason="Download cancelled")

    def eta(self) -> datetime | None:
        ref_date = self.started_date or self.create_date
        if not ref_date:
            return None
        if ref_date.tzinfo is not None:
            now = datetime.now(ref_date.tzinfo)
        else:
            now = datetime.now()
        if self.progress <= 0:
            return None

        if self.progress >= 100:
            return now

        elapsed_time = now - ref_date

        remaining_seconds = elapsed_time.total_seconds() * ((100 / self.progress) - 1)

        return now + timedelta(seconds=remaining_seconds)


