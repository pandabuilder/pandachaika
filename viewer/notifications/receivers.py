"""Queue notifications from the app's signals, so the code where things happen doesn't know about notifications."""

import logging
import typing

from django.conf import settings
from django.dispatch import receiver

from viewer.models import Gallery
from viewer.notifications import dispatch
from viewer.signals import (
    archive_file_check_finished,
    galleries_submitted,
    provider_banned,
    scheduler_error,
    task_failed,
    wanted_gallery_found,
)

logger = logging.getLogger(__name__)


@receiver(wanted_gallery_found, sender=Gallery, dispatch_uid="notifications_wanted_gallery_found")
def notify_wanted_gallery_found(sender: typing.Any, **kwargs: typing.Any) -> None:
    try:
        dispatch.queue_wanted_gallery_found(
            kwargs.get("gallery"),
            kwargs.get("archive"),
            kwargs.get("wanted_gallery_list") or [],
            settings.CRAWLER_SETTINGS,
        )
    except Exception:
        # Never break the download that sent the signal.
        logger.exception("Could not queue the wanted gallery found notifications")


# The operational receivers never raise: they run where something already went wrong (a failed task, a scheduler
# error), often while the database itself is the problem. Failing to queue the notification is only logged.


@receiver(task_failed, dispatch_uid="notifications_task_failed")
def notify_task_failed(sender: typing.Any, task: typing.Any = None, **kwargs: typing.Any) -> None:
    if task is None:
        return
    try:
        dispatch.queue_task_failed(task, settings.CRAWLER_SETTINGS)
    except Exception:
        logger.warning("Could not queue the task failed notifications for task #%s", task.pk, exc_info=True)


@receiver(provider_banned, dispatch_uid="notifications_provider_banned")
def notify_provider_banned(sender: typing.Any, **kwargs: typing.Any) -> None:
    try:
        dispatch.queue_provider_banned(
            kwargs.get("provider") or "", kwargs.get("seconds") or 0, kwargs.get("url") or "", settings.CRAWLER_SETTINGS
        )
    except Exception:
        logger.warning("Could not queue the provider ban notifications", exc_info=True)


@receiver(scheduler_error, dispatch_uid="notifications_scheduler_error")
def notify_scheduler_error(sender: typing.Any, **kwargs: typing.Any) -> None:
    try:
        dispatch.queue_scheduler_error(kwargs.get("name") or "", kwargs.get("error") or "", settings.CRAWLER_SETTINGS)
    except Exception:
        logger.warning("Could not queue the scheduler error notifications", exc_info=True)


@receiver(archive_file_check_finished, dispatch_uid="notifications_archive_file_check_finished")
def notify_archive_file_check_finished(sender: typing.Any, check: typing.Any = None, **kwargs: typing.Any) -> None:
    if check is None:
        return
    try:
        dispatch.queue_file_check_issues(check, settings.CRAWLER_SETTINGS)
    except Exception:
        logger.warning("Could not queue the file check notifications for check #%s", check.pk, exc_info=True)


@receiver(galleries_submitted, dispatch_uid="notifications_galleries_submitted")
def notify_galleries_submitted(sender: typing.Any, **kwargs: typing.Any) -> None:
    try:
        dispatch.queue_submission(
            kwargs.get("submit_group") or "",
            kwargs.get("reason") or "",
            kwargs.get("submitted_by") or "",
            list(kwargs.get("urls") or []),
            list(kwargs.get("extra") or []),
            settings.CRAWLER_SETTINGS,
        )
    except Exception:
        # Never break the submission.
        logger.exception("Could not queue the new submission notifications")
