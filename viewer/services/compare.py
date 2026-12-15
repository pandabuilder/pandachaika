import typing

from core.base import hashing

if typing.TYPE_CHECKING:
    from viewer.models import Archive, Gallery, Image


class CompareObjectsService:
    """Perceptual (pHash) and cryptographic (SHA-1) hashing and comparison helpers."""

    algorithms: tuple[str, ...] = hashing.OBLIGATORY_HASH_ALGORITHMS

    @classmethod
    def usable_algorithms(cls, requested: typing.Iterable[str] | None = None) -> list[str]:
        """Supported algorithms out of ``requested`` (in order, deduplicated), or both when omitted (None)."""
        if requested is None:
            return list(cls.algorithms)
        return [algo for algo in dict.fromkeys(requested) if algo in cls.algorithms]

    @classmethod
    def hash_archive_images(
        cls,
        images_by_archive: "dict[Archive, list[Image]]",
        algorithms: typing.Iterable[str] | None = None,
    ) -> dict[str, dict[int, dict[int, str]]]:
        """Image hashes per algorithm, archive ID and image ``position`` from stored ``Image.sha1`` / ``Image.phash``."""
        selected = cls.usable_algorithms(algorithms)
        results: dict[str, dict[int, dict[int, str]]] = {}
        for algorithm in selected:
            per_archive: dict[int, dict[int, str]] = {}
            for archive, images in images_by_archive.items():
                if algorithm == "sha1":
                    stored = {image.position: image.sha1 for image in images if image.sha1}
                else:
                    stored = {image.position: image.phash for image in images if image.phash}
                if stored:
                    per_archive[archive.pk] = stored
            results[algorithm] = per_archive
        return results

    @classmethod
    def hash_thumbnail(cls, fp: typing.IO[bytes] | typing.BinaryIO | str) -> str | None:
        """Compute the 16-char lowercase hexadecimal pHash of a thumbnail path or file-like object."""
        return hashing.calc_phash_from_file(fp)

    @classmethod
    def batch_hash_thumbnails(
        cls,
        model: "type[Archive] | type[Gallery] | type[Image]",
        *,
        force: bool = False,
        progress: typing.Callable[[int, int], None] | None = None,
    ) -> dict[str, int]:
        """Compute and persist ``thumbnail_phash`` (or ``Image.phash``) for ``model`` rows."""
        from viewer.models import Archive, Gallery

        qs: typing.Any = model.objects.all()
        if model in (Archive, Gallery):
            qs = qs.exclude(thumbnail="")
            if not force:
                qs = qs.filter(thumbnail_phash__isnull=True)
        elif not force:
            qs = qs.filter(phash__isnull=True)

        total = qs.count()
        hashed = 0
        skipped = 0
        for idx, obj in enumerate(qs.iterator(chunk_size=200), start=1):
            if obj.create_or_update_thumbnail_hash():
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
