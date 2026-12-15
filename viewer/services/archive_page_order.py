"""Zip entries of pages (``Image.zip_member``) and the folder aware page order.

Archives ingested before ``Image.zip_member`` existed were numbered with the legacy order, which sorts by file name
and ignores folders: pages of different folders sharing names ("ch1/001.jpg", "ch2/001.jpg") got interleaved.
``backfill_zip_members`` stores the entry of every page as it is numbered now, so nothing moves, and marks the
archives whose pages the folder aware order would put elsewhere. ``fix_page_order`` renumbers those.
"""

import logging
import os
import typing
import zipfile
import zlib
from dataclasses import dataclass

from core.base.utilities import get_images_from_zip, zip_has_nested_containers

if typing.TYPE_CHECKING:
    from viewer.models import Archive

logger = logging.getLogger(__name__)

FOLDER_PAGE_ORDER_MARK = "folder_page_order"


@dataclass
class BackfillResult:
    filled: int = 0
    order_differs: bool = False


class ArchivePageOrderService:
    @staticmethod
    def _local_zip_path(archive: "Archive") -> str | None:
        if not archive.zipped.name or archive.is_cold_stored:
            return None
        path = archive.zipped.path
        return path if os.path.isfile(path) else None

    @staticmethod
    def moved_pages(legacy: list[str], natural: list[str]) -> int:
        """How many pages are at a different position in the folder aware order."""
        return sum(1 for old, new in zip(legacy, natural) if old != new)

    @classmethod
    def backfill_zip_members(cls, archive: "Archive") -> BackfillResult | None:
        """Store the zip entry of the archive's pages that don't have one, keeping the page each row points to now
        (``archive_position`` in the legacy order). Marks the archive with ``folder_page_order`` when the folder
        aware order differs. Pages inside nested zips keep no entry. None when the archive has no readable file."""
        from viewer.models import Image
        from viewer.services.archive_marks import ArchiveMarkService

        zip_path = cls._local_zip_path(archive)
        if zip_path is None:
            return None
        try:
            with zipfile.ZipFile(zip_path, "r") as my_zip:
                legacy = get_images_from_zip(my_zip, legacy_order=True)
                has_nested = zip_has_nested_containers(my_zip)
                natural = [] if has_nested else get_images_from_zip(my_zip)
        except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError) as e:
            logger.error("Error reading the zip file of archive %s: %s", archive, e)
            return None

        result = BackfillResult()
        to_update = []
        # Only the columns it needs: loading a whole row reads its files when their size wasn't stored.
        for image in archive.image_set.filter(zip_member__isnull=True).only("pk", "archive_position", "zip_member"):
            if 1 <= image.archive_position <= len(legacy):
                member, nested, _ = legacy[image.archive_position - 1]
                if nested is None:
                    image.zip_member = member
                    to_update.append(image)
        if to_update:
            Image.objects.bulk_update(to_update, ["zip_member"])
        result.filled = len(to_update)

        if natural:
            legacy_names = [entry[0] for entry in legacy]
            natural_names = [entry[0] for entry in natural]
            if legacy_names != natural_names:
                result.order_differs = True
                ArchiveMarkService.set_system_mark(
                    archive,
                    FOLDER_PAGE_ORDER_MARK,
                    "Pages from different folders are interleaved: {} of {} pages move when ordered folder by "
                    "folder. Use \"Fix page order\" to renumber them.".format(
                        cls.moved_pages(legacy_names, natural_names), len(natural_names)
                    ),
                    1.0,
                )
        return result

    @classmethod
    def backfill_all(
        cls,
        archive_ids: typing.Iterable[int] | None = None,
        limit: int = 0,
        activity_cb: typing.Callable[[], typing.Any] | None = None,
        is_cancelled: typing.Callable[[], bool] | None = None,
        on_interleaved: typing.Callable[[int], typing.Any] | None = None,
    ) -> dict[str, int]:
        """``backfill_zip_members`` on every archive with pages without an entry (or the given ones), oldest
        first. Safe to run again: archives whose pages all have an entry aren't read."""
        from viewer.models import Archive

        archives = Archive.objects.filter(image__zip_member__isnull=True).exclude(zipped="").distinct().order_by("pk")
        if archive_ids is not None:
            archives = archives.filter(pk__in=list(archive_ids))
        pending = list(archives.values_list("pk", flat=True))
        if limit:
            pending = pending[:limit]

        totals = {"archives": 0, "filled": 0, "interleaved": 0, "unreadable": 0, "remaining": 0}
        for archive_id in pending:
            if is_cancelled is not None and is_cancelled():
                break
            if activity_cb is not None:
                activity_cb()
            archive = Archive.objects.filter(pk=archive_id).first()
            if archive is None:
                continue
            try:
                result = cls.backfill_zip_members(archive)
            except Exception:
                # One broken archive must not stop a run over the whole instance: it's retried on the next run.
                logger.exception("Could not store the zip entries of archive %s", archive_id)
                result = None
            totals["archives"] += 1
            if result is None:
                totals["unreadable"] += 1
                continue
            totals["filled"] += result.filled
            if result.order_differs:
                totals["interleaved"] += 1
                if on_interleaved is not None:
                    on_interleaved(archive_id)
        totals["remaining"] = (
            Archive.objects.filter(pk__in=pending, image__zip_member__isnull=True).distinct().count()
        )
        return totals

    @classmethod
    def fix_page_order(cls, archive: "Archive") -> str:
        """Renumber the archive's pages folder by folder. Returns an empty string when done (or nothing moved),
        otherwise why it wasn't done. Bookmarks and reading history keep their page numbers, so they can point
        at other pages afterwards."""
        from viewer.models import Image
        from viewer.services.archive_marks import ArchiveMarkService

        zip_path = cls._local_zip_path(archive)
        if zip_path is None:
            return "The archive has no local file"
        try:
            with zipfile.ZipFile(zip_path, "r") as my_zip:
                if zip_has_nested_containers(my_zip):
                    return "The archive has nested zips: flatten it instead"
                natural = [entry[0] for entry in get_images_from_zip(my_zip)]
        except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError) as e:
            return f"Could not read the zip file: {e}"

        images = list(archive.image_set.all().order_by("archive_position"))
        if any(not image.zip_member for image in images):
            return 'Some pages have no zip entry stored yet: run "Store the zip entry of pages" in /tools/ first'
        if any(image.position != image.archive_position for image in images):
            return "The pages were reordered by hand"
        new_positions = {member: position for position, member in enumerate(natural, start=1)}
        if any(image.zip_member not in new_positions for image in images):
            return "Some pages are not in the zip file"

        first_page_before = images[0].zip_member if images else None
        moved = []
        for image in images:
            position = new_positions[typing.cast(str, image.zip_member)]
            if image.archive_position != position:
                image.archive_position = position
                image.position = position
                moved.append(image)
        if moved:
            Image.objects.bulk_update(moved, ["archive_position", "position"])
            new_first = min(images, key=lambda image: image.position).zip_member if images else None
            if new_first != first_page_before:
                archive.generate_thumbnails()
        ArchiveMarkService.clear_system_mark(archive, FOLDER_PAGE_ORDER_MARK)
        logger.info("Renumbered %s pages of archive %s folder by folder", len(moved), archive)
        return ""
