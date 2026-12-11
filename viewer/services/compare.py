import typing

from PIL import Image as PImage
from PIL import UnidentifiedImageError

from core.base import hashing
from core.base.image_ops import wide_grayscale_to_l

if typing.TYPE_CHECKING:
    from viewer.models import Archive, Gallery, Image


class CompareObjectsService:

    image_hash_functions = hashing.available_image_hash_functions
    file_hash_functions = hashing.available_file_hash_functions

    public_algorithms = ["sha1", "phash"]

    # code from imagehash library
    @staticmethod
    def alpha_remover(image):
        if image.mode != "RGBA":
            # imagehash converts to grayscale itself, which would clamp 16-bit values.
            return wide_grayscale_to_l(image)
        canvas = PImage.new("RGBA", image.size, (255, 255, 255, 255))
        canvas.paste(image, mask=image)
        return canvas.convert("RGB")

    @staticmethod
    def image_loader(hashfunc, hash_size=8):
        def inner_function(path: typing.IO | typing.BinaryIO | str):
            try:
                image = CompareObjectsService.alpha_remover(PImage.open(path))
                return str(hashfunc(image))
            except UnidentifiedImageError:
                return "null"

        return inner_function

    @classmethod
    def usable_algorithms(cls, algorithms: typing.Iterable[str], live_data: bool) -> list[str]:
        """The known algorithms out of ``algorithms``, in order and without repeats. Without live data, only the
        public ones (whose hashes are stored, so they never need the archive file)."""
        known = [x for x in dict.fromkeys(algorithms) if x in cls.image_hash_functions or x in cls.file_hash_functions]
        if not live_data:
            known = [x for x in known if x in cls.public_algorithms]
        return known

    @classmethod
    def hash_archive_images(
        cls,
        images_by_archive: "dict[Archive, list[Image]]",
        algorithms: list[str],
        live_data: bool,
    ) -> dict[str, dict[int, dict[int, str]]]:
        """Image hashes per algorithm, archive ID and image ``position`` (the same key the image endpoints use).

        Stored hashes are used when present: the image's sha1 field, else its "hash-compare" ItemProperties. With
        ``live_data``, archives without stored hashes are hashed from their file (slow). An archive with no hashes
        for an algorithm is left out of that algorithm's results.
        """
        from django.contrib.contenttypes.models import ContentType

        from viewer.models import Image, ItemProperties

        algorithms = cls.usable_algorithms(algorithms, live_data)
        all_image_ids = [image.pk for images in images_by_archive.values() for image in images]
        stored: dict[tuple[str, int], str] = {}
        if algorithms and all_image_ids:
            stored = {
                (name, object_id): value
                for name, object_id, value in ItemProperties.objects.filter(
                    content_type=ContentType.objects.get_for_model(Image),
                    tag="hash-compare",
                    name__in=algorithms,
                    object_id__in=all_image_ids,
                ).values_list("name", "object_id", "value")
            }

        results: dict[str, dict[int, dict[int, str]]] = {}
        for algorithm in algorithms:
            per_archive: dict[int, dict[int, str]] = {}
            for archive, images in images_by_archive.items():
                if algorithm == "sha1" and images and all(image.sha1 for image in images):
                    per_archive[archive.pk] = {image.position: str(image.sha1) for image in images}
                    continue
                stored_hashes = {
                    image.position: stored[(algorithm, image.pk)] for image in images if (algorithm, image.pk) in stored
                }
                if stored_hashes:
                    per_archive[archive.pk] = stored_hashes
                elif live_data and images:
                    if algorithm in cls.image_hash_functions:
                        function = cls.image_loader(cls.image_hash_functions[algorithm])
                    else:
                        function = cls.file_hash_functions[algorithm]
                    # Live hashing goes through the file, so it's keyed by archive_position.
                    position_of = {image.archive_position: image.position for image in images}
                    per_archive[archive.pk] = {
                        position_of[archive_position]: value
                        for archive_position, value in archive.hash_images_with_function(function).items()
                        if archive_position in position_of
                    }
            results[algorithm] = per_archive
        return results

    @classmethod
    def available_hash_algorithms(cls) -> tuple[str, ...]:
        """Return all supported thumbnail/file hash algorithm names."""
        return tuple(dict.fromkeys((*cls.image_hash_functions.keys(), *cls.file_hash_functions.keys())))

    @classmethod
    def hash_thumbnail(cls, fp: typing.IO | str, algorithm: str) -> str | None:
        chosen_algo = None

        if algorithm in cls.file_hash_functions:
            chosen_algo = cls.file_hash_functions[algorithm]

        if algorithm in cls.image_hash_functions:
            chosen_algo = cls.image_loader(cls.image_hash_functions[algorithm])

        if not chosen_algo:
            return None

        if isinstance(fp, str):
            with open(fp, "rb") as file_object:
                return chosen_algo(file_object)
        return chosen_algo(fp)

    @classmethod
    def batch_hash_thumbnails(
        cls,
        model: "type[Archive] | type[Gallery] | type[Image]",
        algorithm: str,
        *,
        force: bool = False,
        progress: typing.Callable[[int, int], None] | None = None,
    ) -> dict[str, int]:
        """Compute and persist ``hash-compare`` thumbnail hashes for ``model`` rows."""
        if algorithm not in cls.available_hash_algorithms():
            available = ", ".join(cls.available_hash_algorithms())
            raise ValueError(f"Unknown hash algorithm '{algorithm}'. Available: {available}.")

        from django.contrib.contenttypes.models import ContentType
        from viewer.models import Archive, Gallery, ItemProperties

        qs: typing.Any = model.objects.all()
        if model in (Archive, Gallery):
            qs = qs.exclude(thumbnail="")

        if not force:
            content_type = ContentType.objects.get_for_model(model)
            existing_ids = ItemProperties.objects.filter(
                content_type=content_type, tag="hash-compare", name=algorithm
            ).values_list("object_id", flat=True)
            qs = qs.exclude(pk__in=existing_ids)

        total = qs.count()
        hashed = 0
        skipped = 0
        for idx, obj in enumerate(qs.iterator(chunk_size=200), start=1):
            if obj.create_or_update_thumbnail_hash(algorithm):
                hashed += 1
            else:
                skipped += 1
            if progress is not None:
                progress(idx, total)

        return {"total": total, "hashed": hashed, "skipped": skipped}

    @classmethod
    def calculate_phash_for_zip_member(
            cls, arguments: tuple[str, str, str | None]
    ) -> tuple[str, str | None]:
        from core.base.process_pool import worker_calc_phash_for_zip_member

        return worker_calc_phash_for_zip_member(arguments)
