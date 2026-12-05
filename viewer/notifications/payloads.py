"""Builds the message of a delivery from the objects it's about, when it's sent (so it has their final state)."""

import typing
from collections.abc import Callable
from urllib.parse import urljoin

from django.template.defaultfilters import filesizeformat
from django.urls import reverse

from viewer.notifications.events import TEST, WANTED_GALLERY_FOUND, NotificationMessage

if typing.TYPE_CHECKING:
    from core.base.setup import Settings
    from viewer.models import Archive, Gallery, NotificationDelivery, WantedGallery


class MessageUnavailable(Exception):
    """The objects the notification is about are gone: there's nothing to send."""


def absolute_url(crawler_settings: "Settings", path: str) -> str:
    if not path:
        return ""
    base = crawler_settings.urls.main_webserver_url or ""
    return urljoin(base, path) if base else path


def _isoformat(value: typing.Any) -> str | None:
    return value.isoformat() if value else None


def gallery_data(gallery: "Gallery", crawler_settings: "Settings") -> dict[str, typing.Any]:
    return {
        "id": gallery.pk,
        "gid": gallery.gid,
        "provider": gallery.provider,
        "title": gallery.title,
        "title_jpn": gallery.title_jpn,
        "category": gallery.category,
        "uploader": gallery.uploader,
        "posted": _isoformat(gallery.posted),
        "filecount": gallery.filecount,
        "filesize": gallery.filesize,
        "source_url": gallery.get_link(),
        "url": absolute_url(crawler_settings, gallery.get_absolute_url()),
        "tags": gallery.tag_list_sorted(),
    }


def archive_data(archive: "Archive", crawler_settings: "Settings") -> dict[str, typing.Any]:
    statistics = archive.archivestatistics_set.first()
    marks = archive.manage_entries.order_by("-mark_priority", "-mark_date")
    return {
        "id": archive.pk,
        "title": archive.title,
        "title_jpn": archive.title_jpn,
        "url": absolute_url(crawler_settings, archive.get_absolute_url()),
        "thumbnail_url": absolute_url(crawler_settings, archive.thumbnail.url) if archive.thumbnail else None,
        "crc32": archive.crc32,
        "filesize": archive.filesize,
        "filecount": archive.filecount,
        "match_type": archive.match_type,
        "source_type": archive.source_type,
        "reason": archive.reason,
        "public": archive.public,
        "create_date": _isoformat(archive.create_date),
        "gallery_id": archive.gallery_id,
        "tags": archive.tag_list_sorted(),
        "marks": [
            {
                "reason": mark.mark_reason,
                "comment": mark.mark_comment,
                "extra": mark.mark_extra,
                "priority": mark.mark_priority,
                "origin": mark.get_origin_display(),
                "status": mark.get_status_display(),
                "date": _isoformat(mark.mark_date),
            }
            for mark in marks
        ],
        "image_statistics": (
            {
                "width_mode": statistics.width_mode,
                "height_mode": statistics.height_mode,
                "width_average": statistics.width_average,
                "height_average": statistics.height_average,
                "filesize_average": statistics.filesize_average,
                "file_type_mode": statistics.file_type_mode,
                "file_type_match": statistics.file_type_match,
                "image_mode_mode": statistics.image_mode_mode,
                "is_horizontal_mode": statistics.is_horizontal_mode,
            }
            if statistics
            else None
        ),
    }


def wanted_gallery_data(wanted_gallery: "WantedGallery", crawler_settings: "Settings") -> dict[str, typing.Any]:
    return {
        "id": wanted_gallery.pk,
        "title": wanted_gallery.title,
        "title_jpn": wanted_gallery.title_jpn,
        "reason": wanted_gallery.reason,
        "book_type": wanted_gallery.book_type,
        "publisher": wanted_gallery.publisher,
        "url": absolute_url(crawler_settings, wanted_gallery.get_absolute_url()),
    }


def _build_wanted_gallery_found(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    from viewer.models import Archive, Gallery, WantedGallery

    context = delivery.context or {}
    archive = None
    if context.get("archive_id"):
        archive = delivery.archive or Archive.objects.filter(pk=context["archive_id"]).first()
    gallery = Gallery.objects.filter(pk=context["gallery_id"]).first() if context.get("gallery_id") else None
    if gallery is None and archive is not None:
        gallery = archive.gallery
    if gallery is None and archive is None:
        raise MessageUnavailable("The gallery and archive of this notification don't exist anymore.")
    wanted_galleries = list(WantedGallery.objects.filter(pk__in=context.get("wanted_gallery_ids") or []).order_by("pk"))

    title = (archive.title if archive else None) or (gallery.title if gallery else None) or "(no title)"
    lines = ["Title: {}".format(title)]
    if archive:
        details = [filesizeformat(archive.filesize or 0), "{} files".format(archive.filecount or 0)]
        if archive.crc32:
            details.append("CRC32 {}".format(archive.crc32))
        lines.append("Archive: {} ({})".format(absolute_url(crawler_settings, archive.get_absolute_url()), ", ".join(details)))
    if gallery:
        lines.append("Gallery: {}".format(absolute_url(crawler_settings, gallery.get_absolute_url())))
        lines.append("Source: {}".format(gallery.get_link()))
    if wanted_galleries:
        lines.append(
            "Wanted (title, reason): {}".format(
                ", ".join("({}, {})".format(x.title or "not set", x.reason or "not set") for x in wanted_galleries)
            )
        )
    if archive:
        marks = list(archive.manage_entries.order_by("-mark_priority", "-mark_date").values_list("mark_reason", flat=True))
        if marks:
            lines.append("Marks: {}".format(", ".join(x or "(no reason)" for x in marks)))
    # Last: the message is cut to fit some services (Pushover: 1024 characters).
    tags = gallery.tag_list_sorted() if gallery else archive.tag_list_sorted()  # type: ignore[union-attr]
    if tags:
        lines.append("Tags: {}".format(", ".join(tags)))

    url = absolute_url(crawler_settings, (archive or gallery).get_absolute_url())  # type: ignore[union-attr]
    return NotificationMessage(
        event_type=WANTED_GALLERY_FOUND,
        title="Wanted gallery found",
        message="\n".join(lines),
        url=url,
        url_title="Open archive" if archive else "Open gallery",
        data={
            "archive": archive_data(archive, crawler_settings) if archive else None,
            "gallery": gallery_data(gallery, crawler_settings) if gallery else None,
            "wanted_galleries": [wanted_gallery_data(x, crawler_settings) for x in wanted_galleries],
        },
    )


def _build_test(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    channel = delivery.channel
    return NotificationMessage(
        event_type=TEST,
        title="Test notification",
        message="Test notification for the channel '{}' of {}. If you can read this, it works.".format(
            channel.name, channel.user.get_username()
        ),
        url=absolute_url(crawler_settings, reverse("viewer:notification-settings")),
        url_title="Notification settings",
        data={"channel": {"id": channel.pk, "name": channel.name, "kind": channel.kind}},
    )


BUILDERS: dict[str, Callable[["NotificationDelivery", "Settings"], NotificationMessage]] = {
    WANTED_GALLERY_FOUND: _build_wanted_gallery_found,
    TEST: _build_test,
}


def build_message(delivery: "NotificationDelivery", crawler_settings: "Settings") -> NotificationMessage:
    builder = BUILDERS.get(delivery.event_type)
    if builder is None:
        raise MessageUnavailable("Unknown event type: {}".format(delivery.event_type))
    return builder(delivery, crawler_settings)
