import typing

from django.conf import settings
from django.db import models
import django.utils.timezone as django_tz


class ArchiveAnalysisRun(models.Model):
    """One run of an external archive quality/bloat/upscale analysis tool over a set of archives.

    Runs execute in a background worker (``archive_analysis`` task, see ``workers.runner``), which updates progress
    counters so ``/archive-analysis/`` can poll status live. Only flagged archives and errors are stored as
    ``ArchiveAnalysisResult`` rows, keeping normal clean archives lightweight.
    """

    class Scope(models.TextChoices):
        ALL = "all", "All archives"
        ARCHIVES = "archives", "Specific archives"
        FOLDERS = "folders", "Media subfolders"
        FILTER = "filter", "Archives matching a filter"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    FINISHED_STATUSES = (Status.COMPLETED, Status.FAILED, Status.CANCELLED)

    tool_key = models.CharField(max_length=100)
    tool_name = models.CharField(max_length=200, blank=True, default="")

    scope = models.CharField(max_length=20, choices=Scope.choices, default=Scope.ALL)
    archive_ids = models.JSONField(default=list, blank=True, help_text="Archive ids, for the 'archives' scope.")
    folders = models.JSONField(
        default=list, blank=True, help_text="Folders relative to MEDIA_ROOT, for the 'folders' scope."
    )
    filter_params = models.JSONField(
        default=dict, blank=True, help_text="Archive manager filter, for the 'filter' scope. Applied when the run starts."
    )
    filter_preset = models.ForeignKey(
        "viewer.SavedFilterPreset",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="analysis_runs",
        help_text="Saved filter preset used to start this run, if any (filter_params keeps the snapshot).",
    )
    filter_count = models.PositiveIntegerField(
        null=True, blank=True, help_text="Archives that matched the filter when the run was created."
    )
    include_binned = models.BooleanField(default=False)
    write_marks = models.BooleanField(
        default=False,
        help_text="When enabled, write system marks (ArchiveManageEntry) for flagged archives during the run.",
    )

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    task = models.ForeignKey(
        "workers.TaskQueue", null=True, blank=True, on_delete=models.SET_NULL, related_name="archive_analysis_runs"
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)

    total = models.PositiveIntegerField(default=0)
    checked = models.PositiveIntegerField(default=0)
    ok_count = models.PositiveIntegerField(default=0)
    flagged_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(
        default=0, help_text="Archives skipped (missing file or empty path)."
    )
    total_current_bytes = models.BigIntegerField(default=0)
    total_estimated_savings_bytes = models.BigIntegerField(default=0)

    current_item = models.CharField(max_length=500, blank=True, default="")
    error_message = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(default=django_tz.now, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["tool_key"], name="aarun_tool_key_idx"),
            models.Index(fields=["status"], name="aarun_status_idx"),
        ]

    def __str__(self) -> str:
        return f"ArchiveAnalysisRun #{self.pk} ({self.tool_key}, {self.scope}) - {self.status}"

    @property
    def is_finished(self) -> bool:
        return self.status in self.FINISHED_STATUSES

    @property
    def result_count(self) -> int:
        return self.flagged_count + self.error_count

    @property
    def display_tool_name(self) -> str:
        return self.tool_name or self.tool_key

    @property
    def scope_description(self) -> str:
        if self.scope == self.Scope.ARCHIVES:
            ids = [str(x) for x in self.archive_ids or []]
            shown = ", ".join(ids[:10])
            if len(ids) > 10:
                shown += f" (+{len(ids) - 10} more)"
            return f"{len(ids)} archive(s): {shown}"
        if self.scope == self.Scope.FOLDERS:
            return "Folders: " + ", ".join(self.folders or [])
        if self.scope == self.Scope.FILTER:
            from viewer.services.archive_selection import describe_filter

            matched = f" ({self.filter_count} when created)" if self.filter_count is not None else ""
            if self.filter_preset_id and self.filter_preset is not None:
                return f"Preset '{self.filter_preset.name}'{matched}: {describe_filter(self.filter_params or {})}"
            return f"Filter{matched}: {describe_filter(self.filter_params or {})}"
        return "All archives"

    def sync_with_task(self) -> bool:
        """Mark the run finished if its TaskQueue row ended without the worker updating this run."""
        if self.is_finished or self.task is None:
            return False
        from workers.models import TaskQueue

        task_status = self.task.status
        new_status = None
        if task_status == TaskQueue.Status.CANCELLED:
            new_status = self.Status.CANCELLED
        elif task_status == TaskQueue.Status.FAILED:
            new_status = self.Status.FAILED
        elif task_status == TaskQueue.Status.COMPLETED:
            new_status = self.Status.FAILED
        if new_status is None:
            return False
        self.status = new_status
        self.finished_at = self.task.finished_at or django_tz.now()
        if new_status == self.Status.FAILED and not self.error_message:
            self.error_message = self.task.error_message or "The worker task ended before the analysis finished."
        self.current_item = ""
        self.save(update_fields=["status", "finished_at", "error_message", "current_item", "updated_at"])
        return True

    def progress_dict(self) -> dict[str, typing.Any]:
        percent = 0.0
        if self.total > 0:
            percent = min(100.0, 100.0 * self.checked / self.total)
        if self.status == self.Status.COMPLETED:
            percent = 100.0
        elapsed = None
        if self.started_at:
            elapsed = ((self.finished_at or django_tz.now()) - self.started_at).total_seconds()
        return {
            "id": self.pk,
            "tool_key": self.tool_key,
            "tool_name": self.display_tool_name,
            "status": self.status,
            "status_display": self.get_status_display(),
            "is_finished": self.is_finished,
            "scope": self.scope,
            "scope_description": self.scope_description,
            "include_binned": self.include_binned,
            "write_marks": self.write_marks,
            "filter_count": self.filter_count,
            "filter_preset_id": self.filter_preset_id,
            "filter_preset_name": self.filter_preset.name if self.filter_preset else None,
            "filter_preset_slug": self.filter_preset.slug if self.filter_preset else None,
            "task_id": self.task_id,
            "task_status": self.task.status if self.task else None,
            "user": self.user.username if self.user else None,
            "total": self.total,
            "checked": self.checked,
            "ok_count": self.ok_count,
            "flagged_count": self.flagged_count,
            "error_count": self.error_count,
            "skipped_count": self.skipped_count,
            "result_count": self.result_count,
            "total_current_bytes": self.total_current_bytes,
            "total_estimated_savings_bytes": self.total_estimated_savings_bytes,
            "percent": round(percent, 2),
            "current_item": self.current_item,
            "error_message": self.error_message,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
        }


class ArchiveAnalysisResult(models.Model):
    """A flagged archive (or tool error) recorded during an ``ArchiveAnalysisRun``."""

    class Category(models.TextChoices):
        PNG_MODE_BLOAT = "png_mode_bloat", "PNG mode / depth bloat"
        CONTAINER_BLOAT = "container_bloat", "Container / format bloat"
        FAKE_PNG = "fake_png", "Fake PNG (JPEG traces)"
        JPEG_OVERQUALITY = "jpeg_overquality", "Over-saved JPEG"
        CLASSICAL_UPSCALE = "classical_upscale", "Classical upscale"
        EXTREME_RESOLUTION = "extreme_resolution", "Extreme resolution"
        OTHER = "other", "Other"
        ERROR = "error", "Analysis error"

    run = models.ForeignKey(ArchiveAnalysisRun, on_delete=models.CASCADE, related_name="results", db_index=False)
    archive = models.ForeignKey("viewer.Archive", on_delete=models.CASCADE, related_name="analysis_results")
    category = models.CharField(max_length=40, choices=Category.choices, default=Category.OTHER)
    recommended_action = models.CharField(
        max_length=60,
        blank=True,
        default="",
        help_text="Machine-readable recommendation token (e.g. convert_png_l, convert_webp, reencode_jpg, downscale).",
    )
    severity = models.FloatField(default=2.0, db_index=True)
    current_size = models.BigIntegerField(default=0)
    estimated_new_size = models.BigIntegerField(null=True, blank=True)
    estimated_savings_bytes = models.BigIntegerField(default=0, db_index=True)
    estimated_savings_pct = models.FloatField(null=True, blank=True)
    mark_reason = models.CharField(max_length=200, blank=True, default="")
    mark_extra = models.CharField(max_length=200, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    marked = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=django_tz.now)

    class Meta:
        ordering = ["-estimated_savings_bytes", "-severity", "-archive_id"]
        constraints = [
            models.UniqueConstraint(fields=["run", "archive"], name="unique_analysis_result_per_archive"),
        ]
        indexes = [
            models.Index(fields=["category"], name="aaresult_category_idx"),
            models.Index(
                fields=["recommended_action"],
                condition=~models.Q(recommended_action=""),
                name="aaresult_rec_action_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_category_display()}: archive {self.archive_id} (run #{self.run_id})"


class ArchiveRecreation(models.Model):
    """One recreation of an archive's file by an external recreation tool (``archive_recreation.tools``).

    - ``ingest``: the file of a new archive was optimized in place: ``archive`` and ``original_archive`` are the same
      archive, and the original file is gone.
    - ``review``: a new private archive (``archive``) was created next to the original, which stays until the new one
      is accepted (the original goes to the recycle bin) or rejected (the new one is deleted).
    - ``replace``: a new archive replaced the original right away, like accepting a review.

    Skipped and failed attempts are recorded too, with why in ``message``.
    """

    class Mode(models.TextChoices):
        INGEST = "ingest", "In place, at ingestion"
        REVIEW = "review", "New archive, for review"
        REPLACE = "replace", "New archive, replacing the original"
        IN_PLACE = "in_place", "In place, replacing the file"

    class Status(models.TextChoices):
        DONE = "done", "Done"
        REVIEW = "review", "Waiting for review"
        ACCEPTED = "accepted", "Accepted"
        REJECTED = "rejected", "Rejected"
        SKIPPED = "skipped", "Skipped"
        FAILED = "failed", "Failed"

    # The archive has the recreated file.
    APPLIED_STATUSES = (Status.DONE, Status.REVIEW, Status.ACCEPTED)

    original_archive = models.ForeignKey(
        "viewer.Archive", null=True, blank=True, on_delete=models.SET_NULL, related_name="recreations_as_original"
    )
    archive = models.ForeignKey(
        "viewer.Archive",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="recreations",
        help_text="The archive with the recreated file (the same archive for in place recreations).",
    )
    analysis_result = models.ForeignKey(
        ArchiveAnalysisResult, null=True, blank=True, on_delete=models.SET_NULL, related_name="recreations"
    )
    mode = models.CharField(max_length=20, choices=Mode.choices, default=Mode.REVIEW)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DONE)
    source = models.CharField(
        max_length=20, blank=True, default="", help_text="For ingestion: upload, download or folder."
    )
    tool_key = models.CharField(max_length=100, blank=True, default="")
    analysis_tool_key = models.CharField(max_length=100, blank=True, default="")
    action = models.CharField(max_length=60, blank=True, default="")
    category = models.CharField(max_length=40, blank=True, default="")
    analysis = models.JSONField(default=dict, blank=True, help_text="The analysis verdict given to the tool.")
    lossy = models.BooleanField(default=False, help_text="Some pages aren't pixel identical to the original's.")
    resized = models.BooleanField(default=False)
    before_size = models.BigIntegerField(null=True, blank=True, help_text="Size of the original zip file, in bytes.")
    after_size = models.BigIntegerField(null=True, blank=True, help_text="Size of the recreated zip file, in bytes.")
    before_filesize = models.BigIntegerField(
        null=True, blank=True, help_text="Archive.filesize (total size of the pages) before, to compare with galleries."
    )
    before_crc32 = models.CharField(max_length=10, blank=True, default="")
    after_crc32 = models.CharField(max_length=10, blank=True, default="")
    page_check = models.JSONField(default=dict, blank=True, help_text="Page by page comparison counts.")
    message = models.TextField(blank=True, default="")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    task = models.ForeignKey(
        "workers.TaskQueue", null=True, blank=True, on_delete=models.SET_NULL, related_name="archive_recreations"
    )
    created_at = models.DateTimeField(default=django_tz.now, db_index=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status"], name="arecreation_status_idx"),
            models.Index(
                fields=["action"],
                condition=~models.Q(action=""),
                name="arecreation_action_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"ArchiveRecreation #{self.pk} ({self.mode}, {self.status}): {self.original_archive_id} -> {self.archive_id}"

    @property
    def saved_bytes(self) -> int | None:
        if self.before_size is None or self.after_size is None:
            return None
        return self.before_size - self.after_size

    @property
    def saved_pct(self) -> float | None:
        saved = self.saved_bytes
        if saved is None or not self.before_size:
            return None
        return round(100.0 * saved / self.before_size, 1)

    @property
    def is_applied(self) -> bool:
        return self.status in self.APPLIED_STATUSES
