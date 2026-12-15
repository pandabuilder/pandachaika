"""Make a new archive take the place of another one, whose file was rewritten (flattened, recreated).

Shared by ``viewer.services.archive_flatten`` and ``viewer.services.archive_recreation``:

- ``create_archive_copy``: a new Archive with the original's fields and options, for a new file, ingested.
- ``copy_archive_data``: tags (with their origin), matches, alternative sources and hand written marks.
- ``copy_properties``: contextual information of the archive and of its pages.
- ``move_reader_data``: groups, bookmarks, reading history, page statistics and preferences.
"""

import typing

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

if typing.TYPE_CHECKING:
    from viewer.models import Archive


def create_archive_copy(original: "Archive", new_file_name: str, **overrides: typing.Any) -> "Archive":
    """A new archive with the fields and options of ``original`` and the file ``new_file_name`` (relative to
    MEDIA_ROOT), ingested, with the original's creation date. ``overrides`` set fields before it is saved."""
    from viewer.models import Archive

    new_archive = Archive.objects.get(pk=original.pk)
    new_archive.pk = None
    new_archive._state.adding = True
    new_archive.zipped = new_file_name
    new_archive.crc32 = ""
    new_archive.thumbnail = ""
    new_archive.thumbnail_width = None
    new_archive.thumbnail_height = None
    new_archive.thumbnail_phash = None
    new_archive.extracted = False
    new_archive.filesize = None
    new_archive.filecount = None
    for name, value in overrides.items():
        setattr(new_archive, name, value)
    # Saved without ingesting first, so its freeze flags apply when ingesting syncs the gallery's title.
    super(Archive, new_archive).save()
    new_archive.ingest()
    Archive.objects.filter(pk=new_archive.pk).update(create_date=original.create_date)
    return new_archive


def copy_archive_data(original: "Archive", new_archive: "Archive") -> None:
    """Tags (replacing the ones ingesting set), matches, alternative sources and hand written marks. System marks
    are made again by the tools that make them."""
    from viewer.models import ArchiveManageEntry, ArchiveMatches, ArchiveTag

    ArchiveTag.objects.filter(archive=new_archive).delete()
    ArchiveTag.objects.bulk_create(
        ArchiveTag(archive=new_archive, tag_id=row.tag_id, origin=row.origin)
        for row in ArchiveTag.objects.filter(archive=original)
    )
    ArchiveMatches.objects.bulk_create(
        ArchiveMatches(
            archive=new_archive, gallery_id=row.gallery_id, match_type=row.match_type, match_accuracy=row.match_accuracy
        )
        for row in ArchiveMatches.objects.filter(archive=original)
    )
    new_archive.alternative_sources.set(original.alternative_sources.all())
    for mark in ArchiveManageEntry.objects.filter(archive=original, origin=ArchiveManageEntry.ORIGIN_USER):
        mark.pk = None
        mark._state.adding = True
        mark.archive = new_archive
        mark.save()


def copy_properties(
    original: "Archive",
    new_archive: "Archive",
    image_ids: dict[int, int],
) -> int:
    """Copy the contextual information properties of the archive and its pages.
    ``image_ids`` maps original image ids to new ones. Returns how many were copied."""
    from viewer.models import Archive, Image, ItemProperties

    archive_ct = ContentType.objects.get_for_model(Archive)
    image_ct = ContentType.objects.get_for_model(Image)
    copies = [
        ItemProperties(content_type=archive_ct, object_id=new_archive.pk, tag=prop.tag, name=prop.name, value=prop.value)
        for prop in ItemProperties.objects.filter(content_type=archive_ct, object_id=original.pk)
    ]
    copies.extend(
        ItemProperties(
            content_type=image_ct, object_id=image_ids[prop.object_id], tag=prop.tag, name=prop.name, value=prop.value
        )
        for prop in ItemProperties.objects.filter(content_type=image_ct, object_id__in=list(image_ids))
    )
    if copies:
        ItemProperties.objects.bulk_create(copies, ignore_conflicts=True)
        from viewer.services.content_index import ContentIndexService

        new_pk = new_archive.pk
        transaction.on_commit(lambda: ContentIndexService.index_archive(new_pk))
    return len(copies)


def move_reader_data(original: "Archive", new_archive: "Archive") -> None:
    """Groups, bookmarks, reading history, page statistics and user preferences follow the new archive."""
    from viewer.models import ArchiveBookmark, ArchiveGroupEntry, ArchivePageStat, ArchiveReadSession, UserArchivePrefs

    for model in (ArchiveGroupEntry, ArchiveBookmark, ArchiveReadSession, ArchivePageStat, UserArchivePrefs):
        model.objects.filter(archive=original).update(archive=new_archive)
