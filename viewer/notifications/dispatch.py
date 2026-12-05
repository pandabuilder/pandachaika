"""Queues notifications (one ``NotificationDelivery`` per channel) and sends them.

Nothing is sent where the event happens: ``queue_event`` only writes rows, and ``process_notifications``, run by the
``notification_dispatcher`` scheduler of the worker process, sends them. So a slow or failing service never blocks or
breaks a crawl, failed sends are retried with backoff, and the same event is never sent twice to a channel.

A notification about an archive waits (``WAITING``) until the archive download finishes: torrents, H@H, queued
downloads and transfers finish long after the gallery is processed. It's cancelled if the download fails.
"""

import dataclasses
import datetime
import logging
import typing

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from viewer.models import Archive, DownloadEvent, NotificationChannel, NotificationDelivery
from viewer.notifications.channels import DeliveryError, get_channel, user_can_use_kind
from viewer.notifications.events import TEST, WANTED_GALLERY_FOUND, user_can_receive
from viewer.notifications.payloads import MessageUnavailable, build_message

if typing.TYPE_CHECKING:
    from core.base.setup import Settings
    from viewer.models import Gallery, WantedGallery

logger = logging.getLogger(__name__)

# A delivery left in SENDING longer than this (the worker died while sending) is sent again.
STALE_SENDING = datetime.timedelta(minutes=10)
MAX_RETRY_DELAY = datetime.timedelta(hours=1)
BATCH_SIZE = 100

ARCHIVE_READY = "ready"
ARCHIVE_WAITING = "waiting"
ARCHIVE_FAILED = "failed"


def notifications_enabled(crawler_settings: "Settings") -> bool:
    return bool(crawler_settings.notifications.enable)


def receiving_channels(event_type: str) -> list[NotificationChannel]:
    """Enabled channels subscribed to the event, whose user may receive it and use that kind of channel."""
    channels = NotificationChannel.objects.filter(
        enabled=True, user__is_active=True, event_types__contains=[event_type]
    ).select_related("user")
    return [
        channel
        for channel in channels
        if user_can_receive(channel.user, event_type) and user_can_use_kind(channel.user, channel.kind)
    ]


def queue_event(
    event_type: str,
    dedup_key: str,
    context: dict[str, typing.Any],
    archive: Archive | None = None,
    channels: typing.Iterable[NotificationChannel] | None = None,
) -> list[NotificationDelivery]:
    """Queue the event for every channel receiving it (or the given ones). With an archive, it waits for its download.

    An event already queued for a channel (same ``dedup_key``) isn't queued again: if it wasn't sent yet, the new
    context is merged into it (e.g. one more wanted gallery matched the same archive).
    """
    if channels is None:
        channels = receiving_channels(event_type)
    status = NotificationDelivery.Status.WAITING if archive is not None else NotificationDelivery.Status.PENDING
    deliveries = []
    for channel in channels:
        try:
            with transaction.atomic():
                delivery, created = NotificationDelivery.objects.get_or_create(
                    channel=channel,
                    dedup_key=dedup_key,
                    defaults={"event_type": event_type, "status": status, "context": context, "archive": archive},
                )
        except IntegrityError:
            # Queued by another process at the same time.
            continue
        if not created and delivery.status in (NotificationDelivery.Status.WAITING, NotificationDelivery.Status.PENDING):
            if delivery.merge_context(context):
                delivery.save(update_fields=["context"])
        deliveries.append(delivery)
    return deliveries


def queue_wanted_gallery_found(
    gallery: "Gallery | None",
    archive: Archive | None,
    wanted_galleries: typing.Iterable["WantedGallery"],
    crawler_settings: "Settings",
) -> list[NotificationDelivery]:
    """A gallery matching wanted galleries was processed. One notification per archive (or gallery, without one)."""
    if not notifications_enabled(crawler_settings):
        return []
    wanted_ids = sorted({x.pk for x in wanted_galleries if x.notify_when_found})
    if not wanted_ids or (gallery is None and archive is None):
        return []
    if archive is not None:
        dedup_key = "{}:archive:{}".format(WANTED_GALLERY_FOUND, archive.pk)
    else:
        dedup_key = "{}:gallery:{}".format(WANTED_GALLERY_FOUND, gallery.pk)  # type: ignore[union-attr]
    context = {
        "gallery_id": gallery.pk if gallery is not None else None,
        "archive_id": archive.pk if archive is not None else None,
        "wanted_gallery_ids": wanted_ids,
    }
    return queue_event(WANTED_GALLERY_FOUND, dedup_key, context, archive=archive)


def queue_test(channel: NotificationChannel) -> NotificationDelivery:
    """Queue a test notification for the channel (sent by the dispatcher, like any other)."""
    return NotificationDelivery.objects.create(
        channel=channel,
        event_type=TEST,
        dedup_key="{}:{}".format(TEST, timezone.now().timestamp()),
        context={},
    )


def archive_download_state(archive: Archive | None) -> str:
    """Whether the archive download finished (``ready``), is still going on, or failed."""
    if archive is None or archive.is_recycled():
        return ARCHIVE_FAILED
    events = DownloadEvent.objects.filter(archive=archive)
    if DownloadEvent.objects.in_progress(archive=archive).exists():
        return ARCHIVE_WAITING
    if archive.crc32:
        return ARCHIVE_READY
    if events.exists() and not events.filter(failed=False).exists():
        return ARCHIVE_FAILED
    # Created, but its download didn't start yet.
    return ARCHIVE_WAITING


def retry_delay(attempts: int) -> datetime.timedelta:
    return min(datetime.timedelta(minutes=1) * (2 ** max(attempts - 1, 0)), MAX_RETRY_DELAY)


@dataclasses.dataclass
class DispatchResult:
    released: int = 0
    cancelled: int = 0
    sent: int = 0
    retried: int = 0
    failed: int = 0
    pruned: int = 0

    def __bool__(self) -> bool:
        return any(dataclasses.astuple(self))


def _cancel(delivery: NotificationDelivery, reason: str) -> None:
    delivery.status = NotificationDelivery.Status.CANCELLED
    delivery.last_error = reason
    delivery.locked_at = None
    delivery.save(update_fields=["status", "last_error", "locked_at"])


def release_waiting(crawler_settings: "Settings", now: datetime.datetime, result: DispatchResult) -> None:
    """Make the notifications whose archive finished downloading ready to send, and cancel those that won't be."""
    max_wait = datetime.timedelta(hours=crawler_settings.notifications.wait_for_archive_hours)
    waiting = list(
        NotificationDelivery.objects.filter(status=NotificationDelivery.Status.WAITING).select_related("archive")
    )
    states: dict[int | None, str] = {}
    for delivery in waiting:
        if delivery.archive_id not in states:
            states[delivery.archive_id] = archive_download_state(delivery.archive)
        state = states[delivery.archive_id]
        if state == ARCHIVE_READY:
            updated = NotificationDelivery.objects.filter(
                pk=delivery.pk, status=NotificationDelivery.Status.WAITING
            ).update(status=NotificationDelivery.Status.PENDING, next_attempt_at=now)
            result.released += updated
        elif state == ARCHIVE_FAILED:
            _cancel(delivery, "The archive download failed, or the archive was deleted or recycled.")
            result.cancelled += 1
        elif now - delivery.create_date > max_wait:
            _cancel(delivery, "The archive download didn't finish in {} hours.".format(max_wait.total_seconds() / 3600))
            result.cancelled += 1


def recover_stale(now: datetime.datetime) -> None:
    NotificationDelivery.objects.filter(
        status=NotificationDelivery.Status.SENDING, locked_at__lt=now - STALE_SENDING
    ).update(status=NotificationDelivery.Status.PENDING, locked_at=None)


def claim(delivery_pk: int, now: datetime.datetime) -> bool:
    """Mark the delivery as being sent, unless another process already did. True when this call did it."""
    return bool(
        NotificationDelivery.objects.filter(pk=delivery_pk, status=NotificationDelivery.Status.PENDING).update(
            status=NotificationDelivery.Status.SENDING, locked_at=now, attempts=F("attempts") + 1
        )
    )


def send_delivery(delivery: NotificationDelivery, crawler_settings: "Settings", result: DispatchResult) -> None:
    """Send a claimed delivery, and record the outcome on it and on its channel."""
    channel = delivery.channel
    user = channel.user
    if not channel.enabled:
        _cancel(delivery, "The channel is disabled.")
        result.cancelled += 1
        return
    if not user_can_use_kind(user, channel.kind) or (
        delivery.event_type != TEST and not user_can_receive(user, delivery.event_type)
    ):
        _cancel(delivery, "The user can't receive this notification anymore.")
        result.cancelled += 1
        return

    now = timezone.now()
    try:
        message = build_message(delivery, crawler_settings)
        delivery.title = message.title[:250]
        get_channel(channel, crawler_settings).send(message, delivery)
    except MessageUnavailable as e:
        _cancel(delivery, str(e))
        result.cancelled += 1
        return
    except Exception as e:
        if isinstance(e, DeliveryError):
            error, retryable = str(e), e.retryable
        else:
            logger.exception("Unexpected error sending notification #%s", delivery.pk)
            error, retryable = "Unexpected error: {}".format(e), True
        delivery.last_error = error
        delivery.locked_at = None
        if retryable and delivery.attempts < crawler_settings.notifications.max_attempts:
            delivery.status = NotificationDelivery.Status.PENDING
            delivery.next_attempt_at = now + retry_delay(delivery.attempts)
            result.retried += 1
        else:
            delivery.status = NotificationDelivery.Status.FAILED
            result.failed += 1
        delivery.save(update_fields=["status", "title", "last_error", "locked_at", "next_attempt_at"])
        NotificationChannel.objects.filter(pk=channel.pk).update(last_error=error, last_error_at=now)
        logger.warning(
            "Notification #%s (%s) to channel '%s' failed (attempt %s): %s",
            delivery.pk,
            delivery.event_type,
            channel,
            delivery.attempts,
            error,
        )
        return

    delivery.status = NotificationDelivery.Status.SENT
    delivery.sent_at = now
    delivery.last_error = ""
    delivery.locked_at = None
    delivery.save(update_fields=["status", "title", "sent_at", "last_error", "locked_at"])
    NotificationChannel.objects.filter(pk=channel.pk).update(last_sent_at=now)
    result.sent += 1


def send_due(crawler_settings: "Settings", now: datetime.datetime, result: DispatchResult) -> None:
    due = list(
        NotificationDelivery.objects.filter(status=NotificationDelivery.Status.PENDING, next_attempt_at__lte=now)
        .order_by("next_attempt_at", "pk")
        .values_list("pk", flat=True)[:BATCH_SIZE]
    )
    for delivery_pk in due:
        if not claim(delivery_pk, now):
            continue
        delivery = NotificationDelivery.objects.select_related("channel__user", "archive").get(pk=delivery_pk)
        send_delivery(delivery, crawler_settings, result)


def prune(crawler_settings: "Settings", now: datetime.datetime, result: DispatchResult) -> None:
    cutoff = now - datetime.timedelta(days=crawler_settings.notifications.history_days)
    deleted, _ = (
        NotificationDelivery.objects.exclude(status__in=NotificationDelivery.OPEN_STATUSES)
        .filter(create_date__lt=cutoff)
        .delete()
    )
    result.pruned = deleted


def process_notifications(crawler_settings: "Settings") -> DispatchResult:
    """One dispatcher run: release the notifications whose download finished, send the due ones, prune old ones."""
    result = DispatchResult()
    now = timezone.now()
    release_waiting(crawler_settings, now, result)
    recover_stale(now)
    send_due(crawler_settings, now, result)
    prune(crawler_settings, now, result)
    return result
