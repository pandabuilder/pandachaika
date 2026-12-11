import logging
import typing

from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from viewer.models import Gallery, Archive, ArchiveTag, WantedGallery, ArchiveGroupEntry
from viewer.models.change_log import (
    record_archive_custom_tag_delete,
    record_archive_custom_tag_save,
    record_delete,
    record_gallery_tags,
    record_save,
)
from core.base.utilities import normalize_crc32
from viewer.signals import wanted_gallery_found

logger = logging.getLogger(__name__)


# Change log (GalleryChange / ArchiveChange): see viewer.models.change_log
for _tracked_model in (Gallery, Archive):
    post_save.connect(record_save, sender=_tracked_model, dispatch_uid=f"change_log_save_{_tracked_model.__name__}")
    post_delete.connect(record_delete, sender=_tracked_model, dispatch_uid=f"change_log_delete_{_tracked_model.__name__}")
m2m_changed.connect(record_gallery_tags, sender=Gallery.tags.through, dispatch_uid="change_log_gallery_tags")
post_save.connect(record_archive_custom_tag_save, sender=ArchiveTag, dispatch_uid="change_log_archive_custom_tag_save")
post_delete.connect(record_archive_custom_tag_delete, sender=ArchiveTag, dispatch_uid="change_log_archive_custom_tag_delete")


# Archive marks pointing at a deleted archive, gallery or wanted gallery: their references are deleted with it, then
# (after the transaction) the generated marks are rebuilt without the line and the others rendered as "deleted".
_MARK_TARGET_KWARG = {Archive: "archive_id", Gallery: "gallery_id", WantedGallery: "wanted_gallery_id"}


def collect_marks_to_refresh(sender: typing.Any, instance: typing.Any, **kwargs: typing.Any) -> None:
    from viewer.services.archive_marks import ArchiveMarkService

    instance._marks_to_refresh = ArchiveMarkService.marks_referencing(**{_MARK_TARGET_KWARG[sender]: instance.pk})


def refresh_marks_after_delete(sender: typing.Any, instance: typing.Any, **kwargs: typing.Any) -> None:
    from viewer.services.archive_marks import ArchiveMarkService

    ArchiveMarkService.schedule_refresh_marks(getattr(instance, "_marks_to_refresh", ()))


for _mark_target_model in _MARK_TARGET_KWARG:
    pre_delete.connect(
        collect_marks_to_refresh, sender=_mark_target_model, dispatch_uid=f"marks_collect_{_mark_target_model.__name__}"
    )
    post_delete.connect(
        refresh_marks_after_delete, sender=_mark_target_model, dispatch_uid=f"marks_refresh_{_mark_target_model.__name__}"
    )


@receiver(pre_save, sender=Archive)
def normalize_archive_crc32(sender: type[Archive], instance: Archive, **kwargs: typing.Any) -> None:
    """Always store the CRC32 with 8 digits, whatever path saves the archive (forms, API imports, workers)."""
    if instance.crc32:
        instance.crc32 = normalize_crc32(instance.crc32)


# The notifications of the same signal are queued by viewer.notifications.receivers.
@receiver(wanted_gallery_found, sender=Gallery)
def wanted_gallery_found_handler(sender: typing.Any, **kwargs: typing.Any) -> None:
    """Add the archive to the archive groups its wanted galleries point to."""
    archive: Archive | None = kwargs["archive"]
    wanted_gallery_list: list[WantedGallery] = kwargs["wanted_gallery_list"]

    if not archive:
        return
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
