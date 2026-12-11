"""Similarity checks between archives, recorded as generated system ``ArchiveManageEntry`` marks.

Each check owns one ``mark_reason``: it sets that mark's lines (one per similar archive, see
``viewer.services.mark_kinds``) when it finds something, and deletes it when it doesn't (marks set by a user,
``mark_user`` not null, are never deleted).
"""

import logging
import typing
from collections import Counter

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet

from core.base.tag_logic import ArchiveTagsComparer
from core.base.utilities import hamming_distance
from viewer.models.common import IMAGE_PHASH_BLACK, IMAGE_PHASH_WHITE, ItemProperties
from viewer.services.archive_marks import ArchiveMarkService
from viewer.services.mark_kinds import (  # noqa: F401  (the priorities were defined here)
    MAX_PRIORITY_GALLERY_PHASH,
    MAX_PRIORITY_PHASH,
    MAX_PRIORITY_SHA1,
    PHASH_ALGORITHM,
    PRIORITY_PHASH_TAGS,
    PRIORITY_SAME_CRC32,
    PRIORITY_SAME_FILE_INFO,
    PRIORITY_SAME_TITLE,
    Line,
)

if typing.TYPE_CHECKING:
    from viewer.models import Archive

logger = logging.getLogger(__name__)


class ArchiveSimilarityService:
    """Finds archives that look like duplicates or related releases of an archive, and marks it for review."""

    @classmethod
    def create_marks_for_similar_archives(
        cls,
        archive: "Archive",
        excluded_archives: list[int] | None = None,
        use_recycled_archives: bool = False,
    ) -> None:
        """Run every similarity check on the archive."""
        from viewer.models import Archive

        def others(**lookup: typing.Any) -> QuerySet["Archive"]:
            qs = Archive.objects.filter(**lookup).exclude(pk=archive.pk)
            if not use_recycled_archives:
                qs = qs.exclude(binned=True)
            return qs

        if archive.crc32:
            cls._mark_same_field_archives(archive, others(crc32=archive.crc32), "same_crc32", use_recycled_archives)

        if archive.filesize and archive.filecount:
            cls._mark_same_field_archives(
                archive,
                others(filesize=archive.filesize, filecount=archive.filecount),
                "same_file_info",
                use_recycled_archives,
            )

        if archive.title:
            cls._mark_same_field_archives(archive, others(title=archive.title), "same_title", use_recycled_archives)

        cls.create_sha1_similarity_mark(archive, excluded_archives, use_recycled_archives=use_recycled_archives)
        cls.create_phash_similarity_mark(
            archive,
            excluded_archives,
            use_recycled_archives=use_recycled_archives,
            match_similar_tags=settings.CRAWLER_SETTINGS.auto_match_phash_tags_archives,
        )
        cls.create_phash_gallery_similarity_mark(archive)

    @classmethod
    def create_sha1_similarity_mark(
        cls,
        archive: "Archive",
        excluded_archives: list[int] | None = None,
        use_recycled_archives: bool = False,
    ) -> None:
        """Mark the archive when other archives have pages with the same SHA1."""
        from viewer.models import Archive, Image

        lines: list[Line] = []
        images_from_archive = archive.image_set.filter(sha1__isnull=False)

        if images_from_archive:
            images_sha1 = images_from_archive.values_list("sha1", flat=True)

            # Archives with fewer images are not filtered out: they can be a partial copy.
            similar_images = Image.objects.filter(sha1__in=images_sha1).exclude(pk__in=images_from_archive)
            if not use_recycled_archives:
                similar_images = similar_images.exclude(archive__binned=True)
            similar_images = similar_images.distinct()

            if excluded_archives:
                similar_images = similar_images.exclude(archive__pk__in=excluded_archives)

            if similar_images:
                similar_images_pk = similar_images.values_list("pk", flat=True)
                archives_sha1 = Archive.objects.filter(image__in=similar_images_pk).distinct()

                for archive_sha1 in archives_sha1:
                    other_images_sha1 = archive_sha1.image_set.filter(sha1__isnull=False).values_list(
                        "sha1", flat=True
                    )
                    found_sha1 = list((Counter(images_sha1) & Counter(other_images_sha1)).elements())
                    lines.append(
                        Line(archive_sha1.pk, {"matches": len(found_sha1), "other_count": archive_sha1.filecount})
                    )

        ArchiveMarkService.set_generated_mark(
            archive, "images_sha1_similarity", lines, include_binned=use_recycled_archives
        )

    @classmethod
    def create_phash_similarity_mark(
        cls,
        archive: "Archive",
        excluded_archives: list[int] | None = None,
        use_recycled_archives: bool = False,
        match_similar_tags: bool = False,
    ) -> None:
        """Mark the archive when other archives have pages with the same pHash.

        With match_similar_tags, also mark the other archives that, from their tags, look like a translation of this
        one (or of a chapter of it).
        """
        from viewer.models import Archive, Image

        images_from_archive = archive.image_set.all()

        image_type = ContentType.objects.get_for_model(Image)

        images_phashes = ItemProperties.objects.filter(
            content_type=image_type, object_id__in=images_from_archive, tag="hash-compare", name=PHASH_ALGORITHM
        )

        phash_lines: list[Line] = []
        tag_lines: list[Line] = []

        own_phashes = list(images_phashes.values_list("pk", "value"))

        if own_phashes:
            images_phashes_values = [value for _, value in own_phashes]

            # Literal lists, not subqueries: with "NOT IN (subquery)" the planner counts the subquery's cost on each
            # probe of itemprop_hash_value_idx and falls back to scanning every ItemProperties row.
            similar_images = (
                ItemProperties.objects.filter(
                    tag="hash-compare",
                    name=PHASH_ALGORITHM,
                    content_type=image_type,
                    value__in=set(images_phashes_values),
                )
                .exclude(pk__in=[pk for pk, _ in own_phashes])
                .distinct()
            )

            if similar_images:
                similar_images_pk = similar_images.values_list("object_id", flat=True)
                archives_phash = Archive.objects.filter(image__in=similar_images_pk)
                if not use_recycled_archives:
                    archives_phash = archives_phash.exclude(binned=True)
                archives_phash = archives_phash.distinct()
                if excluded_archives:
                    archives_phash = archives_phash.exclude(pk__in=excluded_archives)
                current_tags = archive.tag_list() if match_similar_tags else []

                for archive_phash in archives_phash:
                    other_images_phash = ItemProperties.objects.filter(
                        tag="hash-compare",
                        name=PHASH_ALGORITHM,
                        content_type=image_type,
                        object_id__in=archive_phash.image_set.all(),
                    ).values_list("value", flat=True)
                    found_phash = list((Counter(images_phashes_values) & Counter(other_images_phash)).elements())

                    # All black or all white matching pages say nothing about the content.
                    if all(x == IMAGE_PHASH_BLACK for x in found_phash) or all(
                        x == IMAGE_PHASH_WHITE for x in found_phash
                    ):
                        continue

                    phash_lines.append(
                        Line(archive_phash.pk, {"matches": len(found_phash), "other_count": archive_phash.filecount})
                    )

                    if match_similar_tags:
                        compare_tags = archive_phash.tag_list()
                        tag_comparer = ArchiveTagsComparer(
                            archive, archive_phash, current_tags, compare_tags, found_phash
                        )

                        if tag_comparer.translation_of_raw_anthology():
                            tag_lines.append(
                                Line(
                                    archive_phash.pk,
                                    {
                                        "description": "Translation of chapter in {}".format(
                                            "magazine" if tag_comparer.compare_is_magazine else "tankoubon"
                                        )
                                    },
                                )
                            )

                        if tag_comparer.translation_of_raw_book():
                            tag_lines.append(
                                Line(
                                    archive_phash.pk,
                                    {"description": "Translation of {}".format(archive.get_es_category())},
                                )
                            )

        ArchiveMarkService.set_generated_mark(
            archive, "images_phash_similarity", phash_lines, include_binned=use_recycled_archives
        )
        ArchiveMarkService.set_generated_mark(
            archive, "phash_tags_similarity", tag_lines, include_binned=use_recycled_archives
        )

    @classmethod
    def create_phash_gallery_similarity_mark(cls, archive: "Archive") -> None:
        """Mark the archive when its thumbnail's pHash differs from its gallery's thumbnail pHash."""
        from viewer.models import Archive, Gallery

        lines: list[Line] = []
        gallery = archive.gallery
        if gallery:
            archive_type = ContentType.objects.get_for_model(Archive)
            gallery_type = ContentType.objects.get_for_model(Gallery)

            gallery_hash_object = ItemProperties.objects.filter(
                content_type=gallery_type,
                object_id=gallery.pk,
                tag="hash-compare",
                name=PHASH_ALGORITHM,
            ).first()

            archive_hash_object = ItemProperties.objects.filter(
                content_type=archive_type,
                object_id=archive.pk,
                tag="hash-compare",
                name=PHASH_ALGORITHM,
            ).first()

            if gallery_hash_object and archive_hash_object:
                hamming_value = hamming_distance(archive_hash_object.value, gallery_hash_object.value)

                if hamming_value > 0:
                    lines.append(
                        Line(gallery.pk, {"hamming": hamming_value, "hash_length": len(archive_hash_object.value)})
                    )

        ArchiveMarkService.set_generated_mark(archive, "gallery_phash_similarity", lines)

    @classmethod
    def _mark_same_field_archives(
        cls, archive: "Archive", similar: QuerySet["Archive"], mark_reason: str, use_recycled_archives: bool
    ) -> None:
        lines = [Line(pk) for pk in similar.values_list("pk", flat=True)]
        ArchiveMarkService.set_generated_mark(archive, mark_reason, lines, include_binned=use_recycled_archives)
