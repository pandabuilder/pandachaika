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
from viewer.notifications.events import (
    FILE_CHECK_ISSUES,
    PROVIDER_BANNED,
    SCHEDULER_ERROR,
    SUBMISSION_NEW,
    TASK_FAILED,
    TEST,
    WANTED_GALLERY_FOUND,
    user_can_receive,
)
from viewer.notifications.payloads import MessageUnavailable, build_message

if typing.TYPE_CHECKING:
    from core.base.setup import Settings
    from viewer.models import ArchiveFileCheck, Gallery, WantedGallery
    from workers.models import TaskQueue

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


def _sequence(dedup_key: str, prefix: str) -> int:
    try:
        return int(dedup_key[len(prefix) :])
    except ValueError:
        return 0


def queue_throttled(
    channel: NotificationChannel,
    event_type: str,
    group_key: str,
    context: dict[str, typing.Any],
    cooldown: datetime.timedelta,
) -> NotificationDelivery | None:
    """Queue an event that can happen in bursts: the channel gets at most one notification per ``cooldown`` about it.

    The deliveries of the group are keyed ``<group_key>#<n>``. While the latest one isn't sent, new occurrences are
    merged into it. Once it's sent, the next one waits for the end of the cooldown, collecting what happens until then.
    """
    prefix = group_key + "#"
    for _ in range(3):
        now = timezone.now()
        with transaction.atomic():
            # Locked, so the dispatcher can't start sending it while the occurrence is merged in.
            latest = (
                NotificationDelivery.objects.select_for_update()
                .filter(channel=channel, dedup_key__startswith=prefix)
                .order_by("-pk")
                .first()
            )
            if latest is not None and latest.status in (
                NotificationDelivery.Status.WAITING,
                NotificationDelivery.Status.PENDING,
            ):
                if latest.merge_context(context):
                    latest.save(update_fields=["context"])
                return latest
        sequence = 1
        next_attempt_at = now
        if latest is not None:
            sequence = _sequence(latest.dedup_key, prefix) + 1
            if latest.status != NotificationDelivery.Status.CANCELLED:
                last_sent = latest.sent_at or latest.locked_at or latest.create_date
                next_attempt_at = max(now, last_sent + cooldown)
        try:
            with transaction.atomic():
                return NotificationDelivery.objects.create(
                    channel=channel,
                    event_type=event_type,
                    dedup_key="{}{}".format(prefix, sequence),
                    status=NotificationDelivery.Status.PENDING,
                    context=context,
                    next_attempt_at=next_attempt_at,
                )
        except IntegrityError:
            # Queued by another process at the same time: merge into that one.
            continue
    return None


def queue_event(
    event_type: str,
    dedup_key: str,
    context: dict[str, typing.Any],
    archive: Archive | None = None,
    channels: typing.Iterable[NotificationChannel] | None = None,
    cooldown: datetime.timedelta | None = None,
) -> list[NotificationDelivery]:
    """Queue the event for every channel receiving it (or the given ones). With an archive, it waits for its download.

    An event already queued for a channel (same ``dedup_key``) isn't queued again: if it wasn't sent yet, the new
    context is merged into it (e.g. one more wanted gallery matched the same archive).

    With a ``cooldown``, ``dedup_key`` names a group of events (e.g. the failures of a task type) of which a channel
    gets at most one notification per cooldown, see ``queue_throttled``.
    """
    if channels is None:
        channels = receiving_channels(event_type)
    if cooldown is not None and archive is None:
        throttled = [queue_throttled(channel, event_type, dedup_key, context, cooldown) for channel in channels]
        return [delivery for delivery in throttled if delivery is not None]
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


def operational_cooldown(crawler_settings: "Settings") -> datetime.timedelta:
    return datetime.timedelta(minutes=max(float(crawler_settings.notifications.operational_cooldown_minutes), 0.0))


def queue_operational(
    event_type: str, group_key: str, context: dict[str, typing.Any], crawler_settings: "Settings"
) -> list[NotificationDelivery]:
    """Queue an operational event, at most once per cooldown per channel (see ``queue_throttled``)."""
    if not notifications_enabled(crawler_settings):
        return []
    return queue_event(event_type, group_key, context, cooldown=operational_cooldown(crawler_settings))


def _now_iso() -> str:
    return timezone.now().isoformat()


def queue_task_failed(task: "TaskQueue", crawler_settings: "Settings") -> list[NotificationDelivery]:
    """A worker task failed. Failures of the same task type are sent together, at most once per cooldown."""
    error = task.error_message or ""
    if not error.strip() and task.traceback:
        # An exception without a message: its traceback's last line names it.
        error = [line for line in task.traceback.strip().splitlines() if line.strip()][-1]
    context = {
        "task_type": task.task_type,
        "failed_count": 1,
        "tasks": [
            {
                "id": task.pk,
                "error": error[:500],
                "reason": (task.reason or "")[:200],
                "at": _now_iso(),
            }
        ],
    }
    return queue_operational(TASK_FAILED, "{}:{}".format(TASK_FAILED, task.task_type), context, crawler_settings)


def queue_provider_banned(
    provider: str, seconds: float, url: str, crawler_settings: "Settings"
) -> list[NotificationDelivery]:
    """A provider banned the server. Repeated bans of the same provider are sent together, once per cooldown."""
    context = {
        "provider": provider,
        "ban_count": 1,
        "bans": [{"at": _now_iso(), "seconds": round(float(seconds)), "url": (url or "")[:500]}],
    }
    return queue_operational(PROVIDER_BANNED, "{}:{}".format(PROVIDER_BANNED, provider), context, crawler_settings)


def queue_scheduler_error(name: str, error: str, crawler_settings: "Settings") -> list[NotificationDelivery]:
    """A scheduler run failed. Errors of the same scheduler are sent together, once per cooldown."""
    context = {
        "scheduler": name,
        "error_count": 1,
        "errors": [{"at": _now_iso(), "error": (error or "")[:1000]}],
    }
    return queue_operational(SCHEDULER_ERROR, "{}:{}".format(SCHEDULER_ERROR, name), context, crawler_settings)


def queue_file_check_issues(check: "ArchiveFileCheck", crawler_settings: "Settings") -> list[NotificationDelivery]:
    """An archive file check finished with issues. One notification per check: each check is started on purpose."""
    if not notifications_enabled(crawler_settings) or not check.issue_count:
        return []
    return queue_event(FILE_CHECK_ISSUES, "{}:{}".format(FILE_CHECK_ISSUES, check.pk), {"check_id": check.pk})


def queue_submission(
    submit_group: str,
    reason: str,
    submitted_by: str,
    urls: list[dict[str, str]],
    extra: list[str],
    crawler_settings: "Settings",
) -> list[NotificationDelivery]:
    """Galleries were submitted. Submissions are sent together, at most once per cooldown."""
    context = {
        "submission_count": 1,
        "submissions": [
            {
                "group": str(submit_group),
                "at": _now_iso(),
                "reason": (reason or "")[:500],
                "user": submitted_by or "",
                "urls": [
                    {key: str(url.get(key) or "")[:500] for key in ("url", "status", "link", "reason")}
                    for url in urls[:100]
                ],
                "extra": [x[:500] for x in extra[:20]],
            }
        ],
    }
    return queue_operational(SUBMISSION_NEW, SUBMISSION_NEW, context, crawler_settings)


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
    if events.exists() and not events.exclude(status__in=DownloadEvent.FAILED_STATUSES).exists():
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
