import logging

from django.db import models
from django.db.models import Q
from django.utils import timezone


class ServerLog(models.Model):
    """Application, worker, and scheduler log entry persisted to PostgreSQL."""

    class Source(models.TextChoices):
        UNKNOWN = "", "Unknown"
        WEB = "web", "Web"
        WORKER = "worker", "Worker"
        SCHEDULER = "scheduler", "Scheduler"
        CLI = "cli", "CLI"

    LEVEL_CHOICES = (
        (logging.NOTSET, "NotSet"),
        (logging.DEBUG, "Debug"),
        (logging.INFO, "Info"),
        (logging.WARNING, "Warning"),
        (logging.ERROR, "Error"),
        (logging.CRITICAL, "Critical"),
    )

    id = models.BigAutoField(primary_key=True)
    logger_name = models.CharField(max_length=128)
    level = models.PositiveSmallIntegerField(choices=LEVEL_CHOICES, default=logging.INFO)
    msg = models.TextField()
    trace = models.TextField(blank=True, null=True)
    create_datetime = models.DateTimeField(default=timezone.now)
    source = models.CharField(max_length=16, choices=Source.choices, blank=True, default=Source.UNKNOWN)
    task_id = models.BigIntegerField(null=True, blank=True)
    batch_id = models.CharField(max_length=64, blank=True, default="")
    scheduler_name = models.CharField(max_length=64, blank=True, default="")
    request_id = models.CharField(max_length=32, blank=True, default="")
    pid = models.IntegerField(null=True, blank=True)

    class Meta:
        ordering = ("-create_datetime", "-id")
        verbose_name = "Server log"
        verbose_name_plural = "Server logs"
        indexes = [
            models.Index(fields=["create_datetime", "id"], name="serverlog_create_dt_id_idx"),
            models.Index(
                fields=["task_id", "id"],
                condition=Q(task_id__isnull=False),
                name="serverlog_task_id_idx",
            ),
            models.Index(
                fields=["batch_id", "id"],
                condition=~Q(batch_id=""),
                name="serverlog_batch_id_idx",
            ),
            models.Index(
                fields=["scheduler_name", "id"],
                condition=~Q(scheduler_name=""),
                name="serverlog_scheduler_idx",
            ),
            models.Index(
                fields=["level", "create_datetime"],
                condition=Q(level__gte=logging.WARNING),
                name="serverlog_warn_err_dt_idx",
            ),
            models.Index(
                fields=["request_id", "id"],
                condition=~Q(request_id=""),
                name="serverlog_request_id_idx",
            ),
        ]

    def __str__(self) -> str:
        return self.msg
