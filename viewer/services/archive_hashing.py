import io
import logging
import os
import typing
import zipfile
import zlib

from core.base.types import ArchiveStatisticsCalculator
from core.base.utilities import ZipImageLocator, calc_crc32, sha1_from_file_object

if typing.TYPE_CHECKING:
    from viewer.models import Archive

logger = logging.getLogger(__name__)


class ArchiveHashingService:
    """Service handling obligatory SHA-1, pHash, and CRC32 hash calculations for archives and images."""

    @classmethod
    def calculate_archive_crc32(cls, archive: "Archive", use_pool: bool = True) -> str:
        """Compute the CRC32 checksum of the archive's zip file."""
        if not archive.zipped.name or not os.path.isfile(archive.zipped.path):
            return ""
        return calc_crc32(archive.zipped.path, use_pool=use_pool)

    @classmethod
    def calculate_sha1_and_data_for_images(
        cls,
        archive: "Archive",
        process_image_data: bool = True,
        process_other_data: bool = True,
        process_archive_statistics: bool = True,
        skip_zip_check: bool = False,
    ) -> bool:
        """Compute SHA-1, pHash, dimensions, and metadata for images within the archive."""
        if not archive.zipped.name or not os.path.isfile(archive.zipped.path):
            return False
        my_zip = None
        try:
            my_zip = zipfile.ZipFile(archive.zipped.path, "r")
            if not skip_zip_check:
                bad_file = my_zip.testzip()
                if bad_file:
                    logger.error(
                        "Zip file CRC check failed on file %s for archive: %s on file: %s",
                        bad_file,
                        archive,
                        archive.zipped.path,
                    )
                    my_zip.close()
                    return False
        except (zipfile.BadZipFile, NotImplementedError, zlib.error) as e:
            logger.error(
                "Error opening or testing zipfile for archive: %s on file: %s: %s",
                archive,
                archive.zipped.path,
                e,
            )
            if my_zip:
                my_zip.close()
            return False

        from viewer.models import ArchiveStatistics, Image

        activity_cb = getattr(archive, "_activity_callback", None)

        image_set = archive.image_set.all().order_by("archive_position")

        archive_statistics = None
        archive_stats_calc = None
        if process_archive_statistics:
            archive_statistics, _ = ArchiveStatistics.objects.get_or_create(archive=archive)
            archive_stats_calc = ArchiveStatisticsCalculator()

        images_to_update: list[Image] = []
        phash_tasks: list[tuple[str, str, str | None]] = []
        phash_task_images: list[Image] = []
        member_to_image_map: dict[str, Image] = {}

        for image, filename_tuple in ZipImageLocator(my_zip).entries_for(image_set):
            if callable(activity_cb):
                activity_cb()
            image_filename, nested_zip_filename, _ = filename_tuple

            if not image:
                continue

            if process_image_data:
                phash_tasks.append((archive.zipped.path, image_filename, nested_zip_filename))
                phash_task_images.append(image)

            if nested_zip_filename is None:
                with my_zip.open(image_filename) as current_zip_img:
                    if process_image_data:
                        image.sha1 = sha1_from_file_object(current_zip_img)
                        image.set_attributes_from_image(
                            current_zip_img,
                            my_zip.getinfo(image_filename).file_size,
                            os.path.basename(image_filename),
                        )
            else:
                with my_zip.open(nested_zip_filename) as current_zip:
                    nested_zip_data = io.BytesIO(current_zip.read())
                    with zipfile.ZipFile(nested_zip_data) as my_nested_zip:
                        with my_nested_zip.open(image_filename) as current_zip_img:
                            if process_image_data:
                                image.sha1 = sha1_from_file_object(current_zip_img)
                                image.set_attributes_from_image(
                                    current_zip_img,
                                    my_nested_zip.getinfo(image_filename).file_size,
                                    os.path.basename(image_filename),
                                )

            member_to_image_map[image_filename] = image
            if image.image_name and image.image_name not in member_to_image_map:
                member_to_image_map[image.image_name] = image

            if process_image_data:
                images_to_update.append(image)

            if process_archive_statistics and archive_stats_calc is not None:
                archive_stats_calc.set_values(
                    filesize=image.image_size,
                    height=image.original_height,
                    width=image.original_width,
                    image_mode=image.image_mode,
                    is_horizontal=image.image_width / image.image_height > 1
                    if image.image_width and image.image_height
                    else False,
                    file_type=os.path.splitext(image_filename)[1],
                )

        if phash_tasks:
            from core.base.process_pool import calculate_phash_for_zip_members_in_pool

            phash_results = calculate_phash_for_zip_members_in_pool(phash_tasks)
            for (_, image_filename, _), image in zip(phash_tasks, phash_task_images):
                hash_val = phash_results.get(image_filename)
                if hash_val:
                    image.phash = hash_val

            for filename, hash_val in phash_results.items():
                if not hash_val:
                    continue
                image_from_name = member_to_image_map.get(filename) or member_to_image_map.get(
                    os.path.basename(filename)
                )
                if image_from_name and not image_from_name.phash:
                    image_from_name.phash = hash_val

        if images_to_update:
            Image.objects.bulk_update(
                images_to_update,
                [
                    "sha1",
                    "phash",
                    "image_size",
                    "original_height",
                    "original_width",
                    "image_format",
                    "image_mode",
                    "image_name",
                ],
            )

        if process_archive_statistics and archive_stats_calc is not None and archive_statistics is not None:
            cls._save_archive_statistics(archive_statistics, archive_stats_calc)

        if process_other_data and archive.archivefileentry_set.exists():
            for file_entry in archive.archivefileentry_set.all():
                with my_zip.open(file_entry.file_name) as current_other_file:
                    file_entry.sha1 = sha1_from_file_object(current_other_file)
                    file_entry.save(update_fields=["sha1"])

        my_zip.close()
        return True

    @staticmethod
    def _save_archive_statistics(archive_statistics: typing.Any, calc: ArchiveStatisticsCalculator) -> None:
        archive_statistics.filesize_average = calc.mean("filesize")
        archive_statistics.height_average = calc.mean("height")
        archive_statistics.width_average = calc.mean("width")
        archive_statistics.height_mode = calc.mode("height")
        archive_statistics.width_mode = calc.mode("width")
        archive_statistics.height_stddev = calc.stddev("height")
        archive_statistics.width_stddev = calc.stddev("width")
        archive_statistics.is_horizontal_mode = calc.mode("is_horizontal") or False
        archive_statistics.image_mode_mode = calc.mode("image_mode")
        archive_statistics.file_type_mode = calc.mode("file_type")
        archive_statistics.file_type_match = calc.eq_to_value("file_type", archive_statistics.file_type_mode)
        archive_statistics.save()

    @staticmethod
    def image_missing_fields(image: typing.Any) -> list[str]:
        """Names of the file data fields that aren't set on the image (excluding phash, handled in pool)."""
        missing = [
            field
            for field in ("sha1", "image_format", "image_mode", "image_name")
            if not getattr(image, field)
        ]
        missing.extend(
            field
            for field in ("image_size", "original_width", "original_height")
            if getattr(image, field) is None
        )
        return missing

    @classmethod
    def fill_missing_image_data(cls, archive: "Archive") -> dict[str, int] | None:
        """Calculate only the image data that is missing: SHA-1, pHash, size, dimensions, format, mode, and name.

        Images that already have all their data aren't read from the zip. Returns the number of images
        updated and pHashes added, or None when the archive has no file.
        """
        if not archive.zipped.name or not os.path.isfile(archive.zipped.path):
            return None

        from viewer.models import ArchiveStatistics, Image

        images = list(archive.image_set.all().order_by("archive_position"))
        missing_by_pk = {image.pk: cls.image_missing_fields(image) for image in images}
        needs_phash = {image.pk for image in images if not image.phash}
        has_statistics = ArchiveStatistics.objects.filter(archive=archive).exists()
        result = {"images": 0, "phash": 0}

        if not images or (not needs_phash and not any(missing_by_pk.values()) and has_statistics):
            return result

        activity_cb = getattr(archive, "_activity_callback", None)
        try:
            my_zip = zipfile.ZipFile(archive.zipped.path, "r")
        except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError) as e:
            logger.error("Error opening zipfile for archive: %s on file: %s: %s", archive, archive.zipped.path, e)
            return None

        images_to_update_by_pk: dict[int, Image] = {}
        data_updated_pks: set[int] = set()
        phash_tasks: list[tuple[str, str, str | None]] = []
        phash_task_images: list[Image] = []
        archive_stats_calc = ArchiveStatisticsCalculator()

        with my_zip:
            for image, (image_filename, nested_zip_filename, _) in ZipImageLocator(my_zip).entries_for(images):
                if callable(activity_cb):
                    activity_cb()

                if image.pk in needs_phash:
                    phash_tasks.append((archive.zipped.path, image_filename, nested_zip_filename))
                    phash_task_images.append(image)

                missing = missing_by_pk.get(image.pk) or []
                if missing:
                    try:
                        cls._fill_image_fields(my_zip, image, image_filename, nested_zip_filename, missing)
                        images_to_update_by_pk[image.pk] = image
                        data_updated_pks.add(image.pk)
                    except (zipfile.BadZipFile, NotImplementedError, zlib.error, OSError, KeyError) as e:
                        logger.error(
                            "Error reading image %s from archive: %s on file: %s: %s",
                            image_filename,
                            archive,
                            archive.zipped.path,
                            e,
                        )

                archive_stats_calc.set_values(
                    filesize=image.image_size,
                    height=image.original_height,
                    width=image.original_width,
                    image_mode=image.image_mode,
                    is_horizontal=image.image_width / image.image_height > 1
                    if image.image_width and image.image_height
                    else False,
                    file_type=os.path.splitext(image_filename)[1],
                )

        if phash_tasks:
            from core.base.process_pool import calculate_phash_for_zip_members_in_pool

            phash_results = calculate_phash_for_zip_members_in_pool(phash_tasks)
            phash_added = 0
            for (_, image_filename, _), image in zip(phash_tasks, phash_task_images):
                hash_val = phash_results.get(image_filename)
                if hash_val:
                    image.phash = hash_val
                    images_to_update_by_pk[image.pk] = image
                    phash_added += 1
            result["phash"] = phash_added

        if images_to_update_by_pk:
            Image.objects.bulk_update(
                list(images_to_update_by_pk.values()),
                [
                    "sha1",
                    "phash",
                    "image_size",
                    "original_height",
                    "original_width",
                    "image_format",
                    "image_mode",
                    "image_name",
                ],
            )
            result["images"] = len(data_updated_pks)

        if data_updated_pks or not has_statistics:
            archive_statistics, _ = ArchiveStatistics.objects.get_or_create(archive=archive)
            cls._save_archive_statistics(archive_statistics, archive_stats_calc)

        return result

    @staticmethod
    def _fill_image_fields(
        my_zip: zipfile.ZipFile,
        image: typing.Any,
        image_filename: str,
        nested_zip_filename: str | None,
        missing: list[str],
    ) -> None:
        """Read one image from the zip and set only the fields listed in ``missing``."""
        from viewer.models import Image

        if nested_zip_filename is None:
            file_size = my_zip.getinfo(image_filename).file_size
            data = my_zip.read(image_filename)
        else:
            with my_zip.open(nested_zip_filename) as current_zip:
                with zipfile.ZipFile(io.BytesIO(current_zip.read())) as my_nested_zip:
                    file_size = my_nested_zip.getinfo(image_filename).file_size
                    data = my_nested_zip.read(image_filename)

        calculated = Image(image_size=file_size, image_name=os.path.basename(image_filename))
        calculated.set_attributes_from_image(io.BytesIO(data), file_size, os.path.basename(image_filename))
        calculated.sha1 = sha1_from_file_object(io.BytesIO(data))
        for field in missing:
            setattr(image, field, getattr(calculated, field))
