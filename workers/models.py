# -*- coding: utf-8 -*-
from datetime import timedelta, datetime
import hashlib
import json
import logging
import time
from typing import Any

import django.utils.timezone as django_tz
from django.conf import settings
from django.db import models, transaction
from django.db.models import F, Q, QuerySet

logger = logging.getLogger(__name__)


class TaskQueue(models.Model):

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    task_type = models.CharField(max_length=50, default="web_crawler")
    args = models.JSONField(default=list, help_text="Command line arguments or URLs for the task.")
    options = models.JSONField(default=dict, blank=True, help_text="Serialized override options.")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="queued_tasks",
        help_text="User who initiated the task.",
    )
    reason = models.CharField(max_length=500, blank=True, default="")
    event_action = models.CharField(max_length=50, blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
    )
    priority = models.IntegerField(default=10, help_text="Lower value means higher priority.")
    created_at = models.DateTimeField(default=django_tz.now, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default="")
    traceback = models.TextField(blank=True, default="")
    result = models.JSONField(
        null=True,
        blank=True,
        help_text="What the task did, as recorded by the worker when it completed (counts, created objects). "
        "Null when the task type records nothing.",
    )
    worker_pid = models.IntegerField(null=True, blank=True)
    attempts = models.PositiveIntegerField(
        default=0,
        help_text="Times a worker started this task. Reverting a task on a clean shutdown does not count.",
    )
    max_attempts = models.PositiveIntegerField(
        default=3,
        help_text="Maximum starts before an interrupted task is failed instead of being re-queued.",
    )
    not_before = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Do not start the task before this time (used to delay a task, e.g. during a provider ban).",
    )
    options_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text=(
            "Hash of the options and user the task was queued with. Two tasks with the same type and args are only "
            "duplicates when this matches too."
        ),
    )

    class Meta:
        ordering = ["priority", "created_at", "id"]
        indexes = [
            models.Index(fields=["status", "priority", "created_at"]),
            models.Index(fields=["task_type"], name="taskqueue_task_type_idx"),
            models.Index(
                fields=["priority", "created_at", "id"],
                condition=Q(status="pending"),
                name="taskqueue_pending_order_idx",
            ),
            models.Index(
                fields=["task_type"],
                condition=Q(status="processing"),
                name="taskqueue_processing_type_idx",
            ),
            models.Index(
                fields=["-finished_at", "-id"],
                condition=Q(status__in=["completed", "failed", "cancelled"]),
                name="taskqueue_finished_order_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"TaskQueue #{self.pk} ({self.task_type}) - {self.status}"

    @staticmethod
    def compute_options_hash(options: Any, user_id: int | None) -> str:
        """Hash of what, besides its type and args, changes what a task does: its options (which also carry the
        archive reason of crawler tasks) and its user. The task's own reason is only a label.

        Keep in sync with the backfill in migration 0011_taskqueue_options_hash.
        """
        payload = json.dumps(
            {"options": options or {}, "user": user_id},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Computed once, from what the task was queued with: options written while it runs (batch stats, results)
        # don't change it.
        if not self.options_hash:
            self.options_hash = self.compute_options_hash(self.options, self.user_id)
            update_fields = kwargs.get("update_fields")
            if update_fields is not None and "options_hash" not in update_fields:
                kwargs["update_fields"] = [*update_fields, "options_hash"]
        super().save(*args, **kwargs)

    @classmethod
    def startable(cls, now: datetime | None = None) -> QuerySet["TaskQueue"]:
        """Pending tasks whose ``not_before`` time (if any) has passed."""
        now = now or django_tz.now()
        return cls.objects.filter(status=cls.Status.PENDING).filter(Q(not_before__isnull=True) | Q(not_before__lte=now))

    @classmethod
    def release_interrupted(cls, queryset: QuerySet["TaskQueue"], reason: str) -> tuple[int, int]:
        """Release PROCESSING tasks whose worker died, without it being a clean shutdown.

        Each of these counts as a started attempt. Tasks that used up their attempts are failed instead of being
        re-queued, so a task that crashes the worker (out of memory, segfault) can't crash it on every restart.

        :return: (re-queued count, failed count)
        """
        processing = queryset.filter(status=cls.Status.PROCESSING)
        failed_pks = list(processing.filter(attempts__gte=F("max_attempts")).values_list("pk", flat=True))
        failed = 0
        if failed_pks:
            failed = cls.objects.filter(pk__in=failed_pks, status=cls.Status.PROCESSING).update(
                status=cls.Status.FAILED,
                finished_at=django_tz.now(),
                worker_pid=None,
                error_message=reason,
            )

            def send_failed_signals() -> None:
                for task in cls.objects.filter(pk__in=failed_pks, status=cls.Status.FAILED):
                    task.send_failed_signal()

            transaction.on_commit(send_failed_signals)
        requeued = queryset.filter(status=cls.Status.PROCESSING).update(status=cls.Status.PENDING, worker_pid=None)
        return requeued, failed

    def send_failed_signal(self) -> None:
        """Tell the rest of the app (notifications) that this task failed. Never raises."""
        try:
            from viewer.signals import task_failed

            task_failed.send(sender=TaskQueue, task=self)
        except Exception:
            logger.warning("Could not send the task failed signal for Task #%s", self.pk, exc_info=True)

    def mark_failed(self, error_message: str, traceback_text: str = "") -> bool:
        """Mark this running task failed, unless it already finished or was cancelled. True when it was marked."""
        self.refresh_from_db()
        if self.status != self.Status.PROCESSING:
            return False
        self.status = self.Status.FAILED
        self.finished_at = django_tz.now()
        self.error_message = error_message
        update_fields = ["status", "finished_at", "error_message"]
        if traceback_text:
            self.traceback = traceback_text
            update_fields.append("traceback")
        self.save(update_fields=update_fields)
        self.send_failed_signal()
        return True

    @property
    def wanted(self) -> list[str]:
        """Extract wanted-mode metadata for template display compatibility."""
        opts = self.options if isinstance(self.options, dict) else {}
        crawl_req = opts.get("crawl_request")
        if isinstance(crawl_req, dict):
            ids = crawl_req.get("restrict_wanted_gallery_ids")
            if isinstance(ids, list) and ids:
                return [str(i) for i in ids]
            if crawl_req.get("wanted_only"):
                return ["wanted_only"]
        args_list = self.args if isinstance(self.args, list) else []
        wanted_items = []
        for i, arg in enumerate(args_list):
            if arg in ("-wanted", "--wanted") and i + 1 < len(args_list):
                wanted_items.append(args_list[i + 1])
            elif arg.startswith("-wanted="):
                wanted_items.append(arg.split("=", 1)[1])
        return wanted_items

    @property
    def override_options(self) -> dict[str, Any]:
        """Task options as a dict (empty when unset), for template display."""
        return self.options if isinstance(self.options, dict) else {}


class WorkerProcess(models.Model):
    pid = models.IntegerField(primary_key=True)
    hostname = models.CharField(max_length=150, blank=True, default="")
    worker_type = models.CharField(max_length=50, default="general")
    started_at = models.DateTimeField(default=django_tz.now)
    last_heartbeat = models.DateTimeField(default=django_tz.now, db_index=True)
    status = models.CharField(max_length=20, default="running")
    # The ConfigGeneration this process has loaded settings.yaml for (None: it never checked).
    config_generation = models.PositiveBigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-last_heartbeat"]

    def __str__(self) -> str:
        return f"Worker PID {self.pid} on {self.hostname} ({self.status})"

    @classmethod
    def is_any_worker_running(cls, threshold_seconds: int = 30) -> bool:
        cutoff = django_tz.now() - timedelta(seconds=threshold_seconds)
        return cls.objects.filter(status="running", last_heartbeat__gte=cutoff).exists()

    @classmethod
    def cleanup_dead_workers(cls, threshold_seconds: int = 60) -> int:
        cutoff = django_tz.now() - timedelta(seconds=threshold_seconds)
        with transaction.atomic():
            stopped_count = cls.objects.filter(status="running", last_heartbeat__lt=cutoff).update(status="stopped")
            active_pids = list(
                cls.objects.filter(status="running", last_heartbeat__gte=cutoff).values_list("pid", flat=True)
            )
            SchedulerState.objects.filter(is_running=True, worker_pid__isnull=False).exclude(
                worker_pid__in=active_pids
            ).update(is_running=False)
            TaskQueue.release_interrupted(
                TaskQueue.objects.filter(status=TaskQueue.Status.PROCESSING, worker_pid__isnull=False).exclude(
                    worker_pid__in=active_pids
                ),
                reason="Worker stopped unexpectedly while running this task too many times.",
            )
            try:
                from django.db.models.functions import Greatest
                from viewer.models import DownloadEvent

                DownloadEvent.objects.filter(
                    status=DownloadEvent.Status.IN_PROGRESS,
                    worker_pid__isnull=False,
                ).exclude(download_url="").exclude(worker_pid__in=active_pids).update(
                    status=DownloadEvent.Status.QUEUED,
                    worker_pid=None,
                    progress=0.0,
                    attempts=Greatest(F("attempts") - 1, 0),
                )
            except Exception:
                logger.warning("Could not release the downloads of dead workers", exc_info=True)
        return stopped_count


class ConfigGeneration(models.Model):
    """The settings.yaml generation: applying the file bumps it, and every process reloads the file when it sees it.

    A single row (``SINGLETON_PK``); no row means generation 0 (never applied since the processes started reading
    it). See ``viewer.services.config_reload``.
    """

    SINGLETON_PK = 1

    generation = models.PositiveBigIntegerField(default=0)
    requested_at = models.DateTimeField(null=True, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # settings.yaml keys that changed with the last apply (dotted paths), and the ones a reload can't apply.
    changed_keys = models.JSONField(default=list, blank=True)
    restart_needed = models.JSONField(default=dict, blank=True)

    def __str__(self) -> str:
        return f"settings.yaml generation {self.generation}"


class SchedulerState(models.Model):
    """Tracks state and control commands for background schedulers across process boundaries."""

    TYPE_SCHEDULER = "scheduler"
    TYPE_CONTROL = "control"
    CONTROL_NAMES = frozenset({"worker_runner", "worker_process"})

    name = models.CharField(max_length=100, primary_key=True)
    display_name = models.CharField(max_length=200, blank=True, default="")
    schedule_type = models.CharField(max_length=50, default=TYPE_SCHEDULER)
    is_running = models.BooleanField(default=False, db_index=True)
    last_run = models.DateTimeField(null=True, blank=True)
    next_run = models.DateTimeField(null=True, blank=True)
    cycle_timer = models.FloatField(default=0.0)
    worker_pid = models.IntegerField(null=True, blank=True)
    last_heartbeat = models.DateTimeField(null=True, blank=True, db_index=True)
    command_requested = models.CharField(max_length=50, blank=True, default="")
    command_arg = models.CharField(max_length=255, blank=True, default="")
    extra_data = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        status_str = "RUNNING" if self.is_running else "STOPPED"
        return f"SchedulerState {self.name} [{status_str}] (worker: {self.worker_pid})"

    @property
    def thread_name(self) -> str:
        return self.name

    @property
    def timer(self) -> float:
        return self.cycle_timer

    @property
    def current_last_run(self) -> datetime | None:
        return self.last_run

    @property
    def is_active(self) -> bool:
        """Check if this scheduler is actively running based on heartbeat threshold."""
        if not self.is_running:
            return False
        if self.last_heartbeat:
            cutoff = django_tz.now() - timedelta(seconds=30)
            return self.last_heartbeat >= cutoff
        return self.is_running

    @classmethod
    def is_scheduler_running(cls, name: str, threshold_seconds: int = 30) -> bool:
        """Check if scheduler is actively running in a live worker process."""
        cutoff = django_tz.now() - timedelta(seconds=threshold_seconds)
        return cls.objects.filter(
            name=name,
            is_running=True,
            last_heartbeat__gte=cutoff,
        ).exists()

    @classmethod
    def schedulers(cls) -> QuerySet["SchedulerState"]:
        """Return periodic scheduler rows, excluding internal IPC control rows."""
        return cls.objects.exclude(schedule_type=cls.TYPE_CONTROL)

    @classmethod
    def request_command(
        cls,
        name: str,
        command: str,
        arg: str = "",
        schedule_type: str | None = None,
    ) -> None:
        """Request a control command (start, stop, force_run, restart) to be processed by the worker runner."""
        defaults: dict[str, Any] = {
            "command_requested": command,
            "command_arg": arg,
        }
        effective_type = schedule_type or (cls.TYPE_CONTROL if name in cls.CONTROL_NAMES else None)
        if effective_type is not None:
            defaults["schedule_type"] = effective_type
        cls.objects.update_or_create(
            name=name,
            defaults=defaults,
        )

    @classmethod
    def get_all_statuses(cls, threshold_seconds: int = 30) -> dict[str, bool]:
        """Return dict of {name: is_running} for all known schedulers."""
        cutoff = django_tz.now() - timedelta(seconds=threshold_seconds)
        qs = cls.schedulers()
        active_names = set(
            qs.filter(is_running=True, last_heartbeat__gte=cutoff).values_list("name", flat=True)
        )
        all_names = list(qs.values_list("name", flat=True))
        return {name: (name in active_names) for name in all_names}


class ProviderRateLimit(models.Model):
    """Tracks rate limit call timestamps per provider across threads, processes, and hosts."""

    name = models.CharField(max_length=100, primary_key=True)
    calls = models.IntegerField(default=1)
    period = models.FloatField(default=1.0)
    call_timestamps = models.JSONField(default=list, blank=True)
    cooldown_until = models.FloatField(default=0.0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        if self.cooldown_until and self.cooldown_until > time.time():
            remaining = self.cooldown_until - time.time()
            return f"ProviderRateLimit {self.name} ({self.calls} calls / {self.period}s) [cooldown: {remaining:.1f}s]"
        return f"ProviderRateLimit {self.name} ({self.calls} calls / {self.period}s)"

