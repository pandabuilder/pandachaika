import logging
import typing
from urllib.parse import urljoin

from django.conf import settings
from django.db.models import Q
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils.html import urlize, linebreaks

from viewer.models import Gallery, Archive, ArchiveTag, users_with_perm, WantedGallery, ArchiveGroupEntry
from viewer.models.change_log import (
    record_archive_custom_tag_delete,
    record_archive_custom_tag_save,
    record_delete,
    record_gallery_tags,
    record_save,
)
from core.base.utilities import normalize_crc32
from viewer.signals import wanted_gallery_found
from viewer.utils.functions import send_mass_html_mail

logger = logging.getLogger(__name__)
crawler_settings = settings.CRAWLER_SETTINGS


# Change log (GalleryChange / ArchiveChange): see viewer.models.change_log
for _tracked_model in (Gallery, Archive):
    post_save.connect(record_save, sender=_tracked_model, dispatch_uid=f"change_log_save_{_tracked_model.__name__}")
    post_delete.connect(record_delete, sender=_tracked_model, dispatch_uid=f"change_log_delete_{_tracked_model.__name__}")
m2m_changed.connect(record_gallery_tags, sender=Gallery.tags.through, dispatch_uid="change_log_gallery_tags")
post_save.connect(record_archive_custom_tag_save, sender=ArchiveTag, dispatch_uid="change_log_archive_custom_tag_save")
post_delete.connect(record_archive_custom_tag_delete, sender=ArchiveTag, dispatch_uid="change_log_archive_custom_tag_delete")


@receiver(pre_save, sender=Archive)
def normalize_archive_crc32(sender: type[Archive], instance: Archive, **kwargs: typing.Any) -> None:
    """Always store the CRC32 with 8 digits, whatever path saves the archive (forms, API imports, workers)."""
    if instance.crc32:
        instance.crc32 = normalize_crc32(instance.crc32)


# This handler is handling email notifications and ArchiveGroup, maybe it should be separated in 2 signals.
@receiver(wanted_gallery_found, sender=Gallery)
def wanted_gallery_found_handler(sender: typing.Any, **kwargs: typing.Any) -> None:
    gallery: Gallery = kwargs["gallery"]
    archive: Archive | None = kwargs["archive"]
    wanted_gallery_list: list[WantedGallery] = kwargs["wanted_gallery_list"]

    if archive:
        for wanted_gallery in wanted_gallery_list:
            if wanted_gallery.add_to_archive_group:
                if wanted_gallery.add_to_archive_group.is_dynamic:
                    logger.warning(
                        "WantedGallery #%s points to dynamic ArchiveGroup #%s; skipping manual entry creation.",
                        wanted_gallery.pk,
                        wanted_gallery.add_to_archive_group_id,
                    )
                    continue
                if not ArchiveGroupEntry.objects.filter(
                    archive=archive, archive_group=wanted_gallery.add_to_archive_group
                ).exists():
                    archive_group_entry = ArchiveGroupEntry(
                        archive=archive, archive_group=wanted_gallery.add_to_archive_group
                    )
                    archive_group_entry.save()

    notify_wanted_filters = [
        "({}, {})".format((x.title or "not set"), (x.reason or "not set"))
        for x in wanted_gallery_list
        if x.notify_when_found
    ]

    if not notify_wanted_filters:
        return

    # Mail users
    users_to_mail = users_with_perm(
        "viewer",
        "wanted_gallery_found",
        Q(email__isnull=False) | ~Q(email__exact=""),
        profile__notify_wanted_gallery_found=True,
    )

    if not users_to_mail.count():
        return

    main_url = crawler_settings.urls.main_webserver_url

    message = "Title: {}, source link: {}, link: {}\nFilters title, reason: {}\nGallery tags: {}".format(
        gallery.title,
        gallery.get_link(),
        urljoin(main_url, gallery.get_absolute_url()),
        ", ".join(notify_wanted_filters),
        "\n".join(gallery.tag_list_sorted()),
    )

    message += "\nYou can manage the archives in: {}".format(urljoin(main_url, reverse("viewer:manage-archives")))

    mails = users_to_mail.values_list("email", flat=True)

    try:
        logger.info("Wanted Gallery found: sending emails to enabled users.")
        # (subject, message, from_email, recipient_list)
        datatuples = tuple(
            [
                (
                    "Wanted Gallery match found",
                    message,
                    urlize(linebreaks(message)),
                    crawler_settings.mail_logging.from_,
                    (mail,),
                )
                for mail in mails
            ]
        )
        send_mass_html_mail(datatuples, fail_silently=True)
    except ValueError:
        logger.error("Failed sending emails: Invalid header found.")
