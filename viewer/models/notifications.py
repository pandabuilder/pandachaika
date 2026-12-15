"""Notification channels users set up on their profile, and the outbox of the notifications sent to them.

The sending logic lives in ``viewer.notifications``: events are queued as ``NotificationDelivery`` rows (one per
channel) and the ``notification_dispatcher`` scheduler sends them.
"""

import typing

import django.utils.timezone as django_tz
from django.contrib.auth.models import User
from django.db import models


class NotificationChannel(models.Model):
    """Somewhere a user receives notifications (a Pushover account, a webhook, an email address), and which events."""

    class Kind(models.TextChoices):
        PUSHOVER = "pushover", "Pushover"
        WEBHOOK = "webhook", "Webhook"
        EMAIL = "email", "Email"

    class Meta:
        ordering = ["name", "pk"]
        permissions = (("use_webhook_notifications", "Can send notifications to webhooks"),)

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notification_channels")
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    enabled = models.BooleanField(default=True)
    # Settings of the channel kind (Pushover user key, webhook URL...), see viewer.notifications.channels.
    config = models.JSONField(default=dict, blank=True)
    # Keys of the event types this channel receives, see viewer.notifications.events.
    event_types = models.JSONField(default=list, blank=True)
    create_date = models.DateTimeField(auto_now_add=True)
    last_modified = models.DateTimeField(auto_now=True)
    last_sent_at = models.DateTimeField(blank=True, null=True)
    last_error = models.TextField(blank=True, default="")
    last_error_at = models.DateTimeField(blank=True, null=True)

    def __str__(self) -> str:
        return "{} ({})".format(self.name, self.get_kind_display())

    def receives(self, event_type: str) -> bool:
        return event_type in (self.event_types or [])


class NotificationDelivery(models.Model):
    """One notification for one channel: queued, waiting for its archive download, sent, failed or cancelled.

    ``context`` holds the ids of the objects the event is about. The message is built from them when it's sent, so it
    shows the final state of the archive (marks, CRC32, image data...).
    """

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting for the download"
        PENDING = "pending", "Pending"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    OPEN_STATUSES = (Status.WAITING, Status.PENDING, Status.SENDING)

    class Meta:
        ordering = ["-create_date", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["channel", "dedup_key"], name="unique_notification_delivery"),
        ]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="notification_delivery_due"),
        ]

    channel = models.ForeignKey(NotificationChannel, on_delete=models.CASCADE, related_name="deliveries", db_index=False)
    event_type = models.CharField(max_length=64)
    # Identifies the event, so a channel never gets the same notification twice (e.g. one per archive).
    dedup_key = models.CharField(max_length=200)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    context = models.JSONField(default=dict, blank=True)
    # The archive the notification is about: a waiting notification is sent once its download finishes.
    archive = models.ForeignKey(
        "viewer.Archive", on_delete=models.SET_NULL, blank=True, null=True, related_name="+"
    )
    # Title of the message, set when it's built, to list the notifications.
    title = models.CharField(max_length=250, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=django_tz.now)
    locked_at = models.DateTimeField(blank=True, null=True)
    last_error = models.TextField(blank=True, default="")
    create_date = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(blank=True, null=True)

    def __str__(self) -> str:
        return "{} to {} ({})".format(self.event_type, self.channel, self.status)

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN_STATUSES

    # Lists merged from many occurrences (failed tasks, errors) keep only the most recent items.
    MAX_CONTEXT_LIST_ITEMS = 50

    def merge_context(self, context: dict[str, typing.Any]) -> bool:
        """Add the values of another occurrence of the same event (e.g. more wanted galleries). True if it changed.

        Lists are combined (without duplicates, keeping the last ``MAX_CONTEXT_LIST_ITEMS``), ``*_count`` numbers are
        added up, and other values are only set when missing.
        """
        changed = False
        merged = dict(self.context or {})
        for key, value in context.items():
            current = merged.get(key)
            if key.endswith("_count") and isinstance(value, int) and isinstance(current, int):
                if value:
                    merged[key] = current + value
                    changed = True
            elif isinstance(value, list) and isinstance(current, list):
                combined = list(current) + [x for x in value if x not in current]
                combined = combined[-self.MAX_CONTEXT_LIST_ITEMS :]
                if combined != current:
                    merged[key] = combined
                    changed = True
            elif current is None and value is not None:
                merged[key] = value
                changed = True
        if changed:
            self.context = merged
        return changed
