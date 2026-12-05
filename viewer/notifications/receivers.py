"""Queue notifications from the app's signals, so the code where things happen doesn't know about notifications."""

import logging
import typing

from django.conf import settings
from django.dispatch import receiver

from viewer.models import Gallery
from viewer.notifications.dispatch import queue_wanted_gallery_found
from viewer.signals import wanted_gallery_found

logger = logging.getLogger(__name__)


@receiver(wanted_gallery_found, sender=Gallery, dispatch_uid="notifications_wanted_gallery_found")
def notify_wanted_gallery_found(sender: typing.Any, **kwargs: typing.Any) -> None:
    try:
        queue_wanted_gallery_found(
            kwargs.get("gallery"),
            kwargs.get("archive"),
            kwargs.get("wanted_gallery_list") or [],
            settings.CRAWLER_SETTINGS,
        )
    except Exception:
        # Never break the download that sent the signal.
        logger.exception("Could not queue the wanted gallery found notifications")
