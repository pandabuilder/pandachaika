"""Replace an archive that has nested zips with a new archive where they are folders.

The new archive gets a new file (``core.base.zip_flatten``), written only when its pages are identical to the
original's, in the same order. It copies the original's metadata, tags, matches, page data and edits (hand
reordered or deleted pages), takes over its groups, bookmarks, reading history and preferences, and the original
goes to the recycle bin with a reason pointing to its replacement.
"""

import logging
import os
import typing
import zipfile
import zlib

from django.conf import settings
from django.db import transaction

from core.base.utilities import available_filename
from core.base.zip_flatten import FlattenError, check_same_pages, flatten_nested_zips, nested_zip_names
from viewer.services.archive_replacement import (
    copy_archive_data,
    copy_properties,
    create_archive_copy,
    move_reader_data,
)

if typing.TYPE_CHECKING:
    from django.contrib.auth.models import User

    from viewer.models import Archive

logger = logging.getLogger(__name__)

NESTED_FILES_MARK = "found_nested_files"

# Page data that is the same for identical images.
COPIED_IMAGE_FIELDS = (
    "sha1",
    "phash",
    "image_size",
    "original_height",
    "original_width",
    "image_format",
    "image_mode",
    "image_name",
)


class ArchiveFlattenService:
    @classmethod
    def flatten_archive(
        cls, archive: "Archive", user: "User | None" = None, reason: str = ""
    ) -> "tuple[Archive | None, str]":
        """Create the flattened replacement of ``archive`` and recycle the original. Returns the new archive, or
        None and why nothing was done."""
        if archive.is_recycled():
            return None, "The archive is in the recycle bin"
        if not archive.zipped.name or archive.is_cold_stored or not os.path.isfile(archive.zipped.path):
            return None, "The archive has no local file"
        zip_path = archive.zipped.path
        try:
            with zipfile.ZipFile(zip_path, "r") as my_zip:
                if not nested_zip_names(my_zip):
                    return None, "The archive has no nested zips"
        except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError) as e:
            return None, f"Could not read the zip file: {e}"

        new_file_name = available_filename(settings.MEDIA_ROOT, archive.zipped.name)
        new_file_path = os.path.join(settings.MEDIA_ROOT, new_file_name)
        try:
            result = flatten_nested_zips(
                zip_path, new_file_path, temp_dir=settings.CRAWLER_SETTINGS.temp_directory_path
            )
            if not result.changed:
                os.remove(new_file_path)
                return None, "None of the nested zips is a valid zip"
            difference = check_same_pages(zip_path, new_file_path)
            if difference:
                os.remove(new_file_path)
                return None, f"The flattened file has different pages: {difference}"
        except (FlattenError, zipfile.BadZipFile, NotImplementedError, zlib.error, OSError, EOFError) as e:
            if os.path.exists(new_file_path):
                os.remove(new_file_path)
            return None, f"Could not flatten the zip file: {e}"

        try:
            with transaction.atomic():
                new_archive = cls._create_replacement(archive, new_file_name)
                recycle_reason = f"Replaced by archive #{new_archive.pk}, with its nested zips as folders"
                if reason:
                    recycle_reason = f"{reason} ({recycle_reason})"
                archive.move_to_recycle_bin(reason=recycle_reason[:200], user=user)
        except BaseException:
            if os.path.exists(new_file_path):
                os.remove(new_file_path)
            raise

        logger.info(
            "Flattened archive %s into archive %s: %s",
            archive.pk,
            new_archive.pk,
            ", ".join(f"{name} -> {folder}/" for name, folder in result.folders.items()),
        )
        return new_archive, ""

    @classmethod
    def _create_replacement(cls, archive: "Archive", new_file_name: str) -> "Archive":
        from viewer.models import Archive, ArchiveStatistics

        original = Archive.objects.get(pk=archive.pk)
        new_archive = create_archive_copy(original, new_file_name)
        copy_archive_data(original, new_archive)

        image_ids = cls._copy_images(original, new_archive)
        copy_properties(original, new_archive, image_ids)

        if ArchiveStatistics.objects.filter(archive=original).exists():
            new_archive.fill_missing_image_data()

        move_reader_data(original, new_archive)

        new_archive.refresh_from_db()
        new_archive.simple_save()
        return new_archive

    @staticmethod
    def _copy_images(original: "Archive", new_archive: "Archive") -> dict[int, int]:
        """Copy the page data and the page edits of the original. Its pages were checked to be the same, in the
        same order, so page N of one is page N of the other. Returns new image id by original image id."""
        from viewer.models import Image

        new_by_position = {image.archive_position: image for image in new_archive.image_set.all()}
        image_ids: dict[int, int] = {}
        to_update = []
        for old in original.image_set.all():
            new = new_by_position.pop(old.archive_position, None)
            if new is None:
                continue
            for field in COPIED_IMAGE_FIELDS:
                value = getattr(old, field)
                if value not in (None, ""):
                    setattr(new, field, value)
            new.position = old.position
            to_update.append(new)
            image_ids[old.pk] = new.pk
        if to_update:
            Image.objects.bulk_update(to_update, [*COPIED_IMAGE_FIELDS, "position"])
        # Pages deleted from the original (the zip keeps them) are deleted here too.
        if new_by_position:
            Image.objects.filter(pk__in=[image.pk for image in new_by_position.values()]).delete()
        return image_ids
