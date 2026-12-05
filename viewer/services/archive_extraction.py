import contextlib
import logging
import mimetypes
import os
import typing
import zipfile
import zlib
from os.path import join as pjoin

from PIL import Image as PImage
from django.conf import settings

from core.base.utilities import get_images_from_zip
from viewer.services.media_cleanup import remove_archive_extracted_dirs

if typing.TYPE_CHECKING:
    from viewer.models import Archive, Image

logger = logging.getLogger(__name__)


class ArchiveExtractionService:
    """Service handling archive extraction, reduction, and zip safety checks."""

    @staticmethod
    def validate_zip_archive(zip_path: str) -> tuple[bool, str]:
        """Validate zip integrity and ensure no path traversal / Zip Slip entries exist."""
        if not os.path.isfile(zip_path):
            return False, f"Zip file does not exist: {zip_path}"

        try:
            with zipfile.ZipFile(zip_path, "r") as my_zip:
                bad_file = my_zip.testzip()
                if bad_file:
                    return False, f"Zip CRC check failed on member: {bad_file}"

                for member in my_zip.namelist():
                    # Reject absolute paths or paths containing traversal components
                    normalized = os.path.normpath(member)
                    if (
                        member.startswith("/")
                        or member.startswith("\\")
                        or normalized.startswith("..")
                        or "/../" in member
                        or "\\..\\" in member
                    ):
                        return False, f"Malicious path traversal detected in zip member: {member}"

        except (zipfile.BadZipFile, NotImplementedError, zlib.error) as e:
            return False, f"Invalid or corrupted zip archive: {e}"

        return True, ""

    @classmethod
    def extract_delete(cls, archive: "Archive") -> None:
        """Delete all extracted image files for the given archive."""
        extracted_images = list(archive.image_set.filter(extracted=True))

        if extracted_images:
            for img in extracted_images:
                img.image.delete(save=False)
                img.image = None
                img.thumbnail.delete(save=False)
                img.thumbnail = None
                img.extracted = False

            from viewer.models import Image

            Image.objects.bulk_update(extracted_images, ["image", "thumbnail", "extracted"])

        remove_archive_extracted_dirs(archive.pk)
        archive.extracted = False
        archive.simple_save()

    @classmethod
    def reduce(cls, archive: "Archive") -> bool:
        """Idempotently reduce extracted archive images back to compressed state."""
        if not archive.extracted:
            return False

        extracted_images = list(archive.image_set.filter(extracted=True))

        for img in extracted_images:
            img.image.delete(save=False)
            img.image = None
            img.thumbnail.delete(save=False)
            img.thumbnail = None
            img.extracted = False

        if extracted_images:
            from viewer.models import Image

            Image.objects.bulk_update(extracted_images, ["image", "thumbnail", "extracted"])

        remove_archive_extracted_dirs(archive.pk)
        archive.extracted = False
        archive.simple_save()
        return True

    @staticmethod
    def _test_zip_members(
        my_zip: zipfile.ZipFile, names: list[str], on_activity: typing.Callable[[], None] | None = None
    ) -> None:
        """Read the given members to check their CRC, like testzip(). Raises zipfile.BadZipFile if one is wrong."""
        for name in names:
            with my_zip.open(name) as member:
                while member.read(1024 * 1024):
                    pass
            if on_activity:
                on_activity()

    @classmethod
    def extract(cls, archive: "Archive", resized: bool = False, skip_zip_check: bool = False) -> bool:
        """Extract images from the archive's zip file to the media storage."""
        if archive.extracted:
            return False
        if not archive.zipped.name or not os.path.isfile(archive.zipped.path):
            return False

        from core.base.process_pool import ExtractImageTask, run_tasks_in_pool, worker_extract_image
        from viewer.models import Image, upload_imgpath, upload_thumbpath_handler

        zip_path = archive.zipped.path
        activity_cb = getattr(archive, "_activity_callback", None)
        on_activity = activity_cb if callable(activity_cb) else None

        non_extracted_images = archive.image_set.filter(extracted=False)
        if not non_extracted_images.exists():
            archive.generate_image_set(skip_zip_check=True)
        images_by_position = {img.archive_position: img for img in archive.image_set.filter(extracted=False)}

        max_widths = (
            (
                settings.CRAWLER_SETTINGS.vertical_image_max_width,
                settings.CRAWLER_SETTINGS.horizontal_image_max_width,
            )
            if resized
            else None
        )

        images: list[Image] = []
        image_names: list[tuple[str, str]] = []
        tasks: list[ExtractImageTask] = []

        try:
            with zipfile.ZipFile(zip_path, "r") as my_zip:
                for count, (member_name, nested_zip_name, full_name) in enumerate(
                    get_images_from_zip(my_zip), start=1
                ):
                    image = images_by_position.get(count)
                    if image is None:
                        continue
                    file_name = os.path.split(full_name.replace("\\", os.sep))[1]
                    img_name = upload_imgpath(archive, file_name)
                    thumb_name = upload_thumbpath_handler(image, file_name)
                    images.append(image)
                    image_names.append((img_name, thumb_name))
                    tasks.append(
                        ExtractImageTask(
                            zip_path=zip_path,
                            member_name=member_name,
                            nested_zip_name=nested_zip_name,
                            image_path=pjoin(settings.MEDIA_ROOT, img_name),
                            thumbnail_path=pjoin(settings.MEDIA_ROOT, thumb_name),
                            max_widths=max_widths,
                        )
                    )

                if not skip_zip_check:
                    # Extracting an image already checks its CRC, so testzip() would read all of them twice.
                    # Only the other members are tested here, including the nested zips.
                    extracted_members = {task.member_name for task in tasks if task.nested_zip_name is None}
                    cls._test_zip_members(
                        my_zip, [name for name in my_zip.namelist() if name not in extracted_members], on_activity
                    )

            os.makedirs(pjoin(settings.MEDIA_ROOT, f"images/extracted/archive_{archive.pk}/full/"), exist_ok=True)
            os.makedirs(pjoin(settings.MEDIA_ROOT, f"images/extracted/archive_{archive.pk}/thumb/"), exist_ok=True)

            try:
                results = run_tasks_in_pool(worker_extract_image, tasks, on_task_done=on_activity)
            except BaseException:
                # Nothing points to these files yet.
                for task in tasks:
                    for path in (task.image_path, task.thumbnail_path):
                        with contextlib.suppress(OSError):
                            os.unlink(path)
                raise
        except (zipfile.BadZipFile, NotImplementedError, zlib.error) as e:
            logger.error(
                "Error opening, testing or extracting zipfile for archive: %s on file: %s: %s",
                archive,
                zip_path,
                e,
            )
            return False

        images_to_update: list[Image] = []
        for image, (img_name, thumb_name), result in zip(images, image_names, results, strict=True):
            image.image.name = img_name
            if not image.image_height:
                image.image_width, image.image_height = result.image_size
            image.thumbnail = thumb_name
            image.thumbnail_width, image.thumbnail_height = result.thumbnail_size
            image.extracted = True
            images_to_update.append(image)

        if images_to_update:
            Image.objects.bulk_update(
                images_to_update,
                [
                    "image",
                    "thumbnail",
                    "thumbnail_width",
                    "thumbnail_height",
                    "image_width",
                    "image_height",
                    "extracted",
                ],
            )

        archive.extracted = True
        archive.simple_save()
        return True

    @classmethod
    def is_image_extracted_and_not_resized(cls, image: "Image") -> bool:
        """Check if an image is extracted on the filesystem in its original, unresized resolution."""
        if not image.extracted or not image.image:
            return False

        try:
            file_path = image.image.path
            if not os.path.isfile(file_path):
                return False
        except (ValueError, AttributeError):
            return False

        # If original dimensions are recorded, compare against extracted dimensions
        if image.original_width and image.original_height:
            w = image.image_width
            h = image.image_height
            if not w or not h:
                try:
                    with PImage.open(file_path) as im:
                        w, h = im.size
                except Exception:
                    return False
            if w != image.original_width or h != image.original_height:
                return False

        # If original file size is recorded, compare against disk file size
        # (shutil.copyfileobj preserves exact original size, while resized re-encodes)
        if image.image_size:
            try:
                if os.path.getsize(file_path) != image.image_size:
                    return False
            except OSError:
                return False
        elif not (image.original_width and image.original_height):
            # Neither dimensions nor size were cached on the model. Check against original zip if available.
            try:
                archive = image.archive
                if archive and archive.zipped.name and os.path.isfile(archive.zipped.path):
                    with zipfile.ZipFile(archive.zipped.path, "r") as my_zip:
                        filtered_files = get_images_from_zip(my_zip)
                        target = None
                        if image.archive_position and 1 <= image.archive_position <= len(filtered_files):
                            target = filtered_files[image.archive_position - 1]
                        elif image.image_name:
                            for f in filtered_files:
                                if os.path.split(f[2].replace("\\", os.sep))[1] == image.image_name:
                                    target = f
                                    break
                        if target:
                            if target[1] is None:
                                expected_size = my_zip.getinfo(target[0]).file_size
                            else:
                                with my_zip.open(target[1]) as nested_f:
                                    with zipfile.ZipFile(nested_f) as nested_zip:
                                        expected_size = nested_zip.getinfo(target[0]).file_size
                            if os.path.getsize(file_path) != expected_size:
                                return False
            except Exception:
                return False

        return True

    @classmethod
    def get_image_zip_stream(
        cls, image: "Image", chunk_size: int = 64 * 1024
    ) -> tuple[typing.Callable[[], typing.Generator[bytes, None, None]], str, str | None, int | None] | None:
        """
        Locate image in archive zip and return (stream_generator_factory, filename, content_type, file_size).
        Returns None if zip or image cannot be found.
        """
        archive = image.archive
        if not archive.zipped.name or not os.path.isfile(archive.zipped.path):
            return None

        zip_path = archive.zipped.path
        try:
            # No testzip() here: it reads the whole archive for every image. Archives are tested when they are
            # added, and a corrupt member makes the stream stop below instead.
            with zipfile.ZipFile(zip_path, "r") as my_zip:
                filtered_files = get_images_from_zip(my_zip)
                if not filtered_files:
                    return None

                target_tuple = None
                if image.archive_position and 1 <= image.archive_position <= len(filtered_files):
                    candidate = filtered_files[image.archive_position - 1]
                    cand_name = os.path.split(candidate[2].replace("\\", os.sep))[1]
                    if (
                        not image.image_name
                        or cand_name == image.image_name
                        or os.path.basename(candidate[0]) == image.image_name
                    ):
                        target_tuple = candidate

                if not target_tuple and image.image_name:
                    for cand in filtered_files:
                        cand_name = os.path.split(cand[2].replace("\\", os.sep))[1]
                        if cand_name == image.image_name or os.path.basename(cand[0]) == image.image_name:
                            target_tuple = cand
                            break

                if not target_tuple and 1 <= image.position <= len(filtered_files):
                    target_tuple = filtered_files[image.position - 1]

                if not target_tuple:
                    return None

                file_size = None
                try:
                    if target_tuple[1] is None:
                        file_size = my_zip.getinfo(target_tuple[0]).file_size
                    else:
                        with my_zip.open(target_tuple[1]) as nested_f:
                            with zipfile.ZipFile(nested_f) as nested_zip:
                                file_size = nested_zip.getinfo(target_tuple[0]).file_size
                except Exception:
                    file_size = image.image_size

                filename = image.image_name or os.path.basename(target_tuple[0])
                content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

        except Exception as e:
            logger.error("Error reading zip file for archive %s: %s", archive.pk, e)
            return None

        def stream_generator() -> typing.Generator[bytes, None, None]:
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    if target_tuple[1] is None:
                        with zf.open(target_tuple[0]) as current_img:
                            while chunk := current_img.read(chunk_size):
                                yield chunk
                    else:
                        with zf.open(target_tuple[1]) as current_zip:
                            with zipfile.ZipFile(current_zip) as my_nested_zip:
                                with my_nested_zip.open(target_tuple[0]) as current_img:
                                    while chunk := current_img.read(chunk_size):
                                        yield chunk
            except (zipfile.BadZipFile, zlib.error, OSError, EOFError) as e:
                # The response has already started, so the download ends short instead of failing with an error.
                logger.error(
                    "Error streaming image %s from the zip file of archive %s: %s", target_tuple[0], archive.pk, e
                )

        return stream_generator, filename, content_type, file_size

