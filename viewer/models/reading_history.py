"""Reading history: what users read in the image viewer, for the ones who turned it on.

Only the image viewer records it (``POST ?reading-progress``), and only for users with
``Profile.track_reading_history`` while ``reading_history.enable`` is set. Pages are referenced by ``Image.position``,
as bookmarks are: the reader API addresses pages by position, and that's a good enough approximation of the image.
"""

from django.contrib.auth.models import User
from django.db import models
from django.db.models import Q


class ArchiveReadSession(models.Model):
    """One sitting reading an archive: it's continued until ``reading_history.session_gap_minutes`` pass without
    reading it.

    ``pages`` is the sequence of views, in the order they started: ``[offset_ms, duration_ms, position, ...]`` per
    view, where ``offset_ms`` is when the view started relative to ``started``, and the positions are the pages shown
    together (two in double page mode). It keeps at most ``reading_history.max_session_views`` views; the totals
    keep counting after that.
    """

    class Meta:
        indexes = [
            models.Index(fields=["user", "-last_activity"], name="read_session_user_recent"),
            models.Index(fields=["user", "archive", "-last_activity"], name="read_session_user_archive"),
            models.Index(fields=["last_activity"], name="read_session_last_activity"),
        ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reading_sessions", db_index=False)
    archive = models.ForeignKey("viewer.Archive", on_delete=models.CASCADE, related_name="reading_sessions")
    started = models.DateTimeField()
    last_activity = models.DateTimeField()
    # The page of the latest view: where to resume.
    last_position = models.PositiveIntegerField()
    max_position = models.PositiveIntegerField()
    # Time with pages on screen (a double page view counts once).
    active_ms = models.PositiveBigIntegerField(default=0)
    views = models.PositiveIntegerField(default=0)
    pages = models.JSONField(default=list, blank=True)

    def __str__(self) -> str:
        return f"{self.user} reading archive {self.archive_id} on {self.started:%Y-%m-%d %H:%M}"


class ArchivePageStat(models.Model):
    """How many times, and for how long, a user viewed a page of an archive: all time totals, kept when the
    sessions are pruned."""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "archive", "position"], name="archive_page_stat_unique"),
            models.CheckConstraint(condition=Q(position__gte=1), name="archive_page_stat_valid_position"),
        ]
        indexes = [
            models.Index(fields=["archive", "position"], name="archive_page_stat_page"),
        ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="page_stats", db_index=False)
    archive = models.ForeignKey("viewer.Archive", on_delete=models.CASCADE, related_name="page_stats", db_index=False)
    position = models.PositiveIntegerField()
    view_count = models.PositiveIntegerField(default=0)
    dwell_ms = models.PositiveBigIntegerField(default=0)
    last_viewed = models.DateTimeField()

    def __str__(self) -> str:
        return f"{self.user}: archive {self.archive_id} page {self.position} ({self.view_count} views)"
