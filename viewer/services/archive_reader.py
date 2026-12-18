"""Reading archives in the image viewer without extracting them (``viewer_read_from_zip``).

An archive is readable when it's extracted, or, for logged-in users with the setting on, when every page can be
read from its local zip: every page has its zip entry stored (``Image.zip_member``; pages inside nested zips never
have one, so those archives still need extracting). The pages of such an archive point at the image view, which
streams them from the zip.
"""

import logging
import os
import typing
import zipfile
import zlib

from django.conf import settings
from django.db.models import Exists, OuterRef, QuerySet
from django.http import HttpRequest
from django.urls import reverse
from PIL import Image as PImage

from core.base.types import DataDict

if typing.TYPE_CHECKING:
    from viewer.models import Archive, Image

logger = logging.getLogger(__name__)


def read_from_zip_enabled(user_is_authenticated: bool) -> bool:
    return user_is_authenticated and bool(settings.CRAWLER_SETTINGS.viewer_read_from_zip)


def _missing_members(archive_ref: typing.Any) -> Exists:
    from viewer.models import Image

    return Exists(Image.objects.filter(archive=archive_ref, zip_member__isnull=True))


def annotate_streamable(archives: "QuerySet[Archive]") -> "QuerySet[Archive]":
    """Adds ``pages_without_member`` to each archive, for ``is_readable`` (saves a query per archive)."""
    return archives.annotate(pages_without_member=_missing_members(OuterRef("pk")))


def can_stream(archive: "Archive") -> bool:
    """Whether every page of the archive can be read from its local zip."""
    if not archive.zipped.name or archive.is_cold_stored or archive.binned or archive.file_deleted:
        return False
    missing = getattr(archive, "pages_without_member", None)
    if missing is None:
        from viewer.models import Image

        missing = Image.objects.filter(archive=archive, zip_member__isnull=True).exists()
    return not missing and archive.filecount != 0


def is_readable(archive: "Archive", user_is_authenticated: bool) -> bool:
    """Whether the image viewer can show the archive to this user."""
    if archive.extracted:
        return True
    return read_from_zip_enabled(user_is_authenticated) and can_stream(archive)


def mark_readable(archives: typing.Iterable["Archive"], user_is_authenticated: bool) -> None:
    """Sets ``readable`` (``is_readable``) on each archive, for templates, with one query for all of them."""
    from viewer.models import Image

    archives = list(archives)
    pending = [archive for archive in archives if not archive.extracted]
    if pending and read_from_zip_enabled(user_is_authenticated):
        missing = set(
            Image.objects.filter(archive__in=pending, zip_member__isnull=True)
            .values_list("archive_id", flat=True)
            .distinct()
        )
        for archive in pending:
            setattr(archive, "pages_without_member", archive.pk in missing)
    for archive in archives:
        setattr(archive, "readable", is_readable(archive, user_is_authenticated))


def fill_page_dimensions(archive: "Archive", images: typing.Sequence["Image"]) -> None:
    """Read the dimensions of the pages that don't have them from the zip (only the image headers) and store
    them, so the viewer can lay out spreads before loading the pages."""
    from viewer.models import Image

    missing = [image for image in images if image.zip_member and not (image.original_width and image.original_height)]
    if not missing or not archive.zipped.name or not os.path.isfile(archive.zipped.path):
        return
    updated = []
    try:
        with zipfile.ZipFile(archive.zipped.path, "r") as my_zip:
            for image in missing:
                try:
                    with my_zip.open(typing.cast(str, image.zip_member)) as image_file, PImage.open(image_file) as im:
                        image.original_width, image.original_height = im.size
                    updated.append(image)
                except (KeyError, OSError, zlib.error, zipfile.BadZipFile, PImage.DecompressionBombError) as e:
                    logger.warning(
                        "Could not read the size of page %s of archive %s: %s", image.position, archive.pk, e
                    )
    except (zipfile.BadZipFile, NotImplementedError, OSError) as e:
        logger.error("Error reading zip file for archive %s: %s", archive.pk, e)
    if updated:
        Image.objects.bulk_update(updated, ["original_width", "original_height"])


def page_info(image: "Image", request: HttpRequest, from_zip: bool) -> DataDict:
    """The viewer's entry for a page: the extracted file, or with ``from_zip``, the page streamed from the zip."""
    if not from_zip:
        return image.dump_image(request)
    width, height = image.original_width, image.original_height
    image_url = request.build_absolute_uri(reverse("viewer:image-view", args=(image.pk,)))
    return {
        "id": image.pk,
        "position": image.position,
        "url": image_url,
        "original_url": image_url,
        "thumbnail_url": request.build_absolute_uri(
            reverse("viewer:archive-live-image", args=(image.archive_id, image.position))
        ),
        "extracted": False,
        "is_horizontal": width / height > 1 if width and height else False,
        "width": width,
        "height": height,
    }
