"""Similarity checks between archives, recorded as system ``ArchiveManageEntry`` marks.

Each check owns one ``mark_reason``: it creates or refreshes that mark when it finds something, and deletes it when it
doesn't (marks set by a user, ``mark_user`` not null, are never deleted).
"""

import logging
import typing
from collections import Counter
from operator import itemgetter

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet
from django.urls import reverse

from core.base.tag_logic import ArchiveTagsComparer
from core.base.utilities import hamming_distance
from viewer.models.common import IMAGE_PHASH_BLACK, IMAGE_PHASH_WHITE, ItemProperties

if typing.TYPE_CHECKING:
    from viewer.models import Archive

logger = logging.getLogger(__name__)

PHASH_ALGORITHM = "phash"

# Mark priorities, higher is more urgent.
PRIORITY_SAME_CRC32 = 4.2
PRIORITY_SAME_FILE_INFO = 4.1
PRIORITY_SAME_TITLE = 0.5
PRIORITY_PHASH_TAGS = 0.5
# Upper bounds, scaled by the share of the archive's pages found in the other archive (or the hamming distance).
MAX_PRIORITY_SHA1 = 4.0
MAX_PRIORITY_PHASH = 3.0
MAX_PRIORITY_GALLERY_PHASH = 2.0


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
            cls._mark_same_field_archives(archive, others(crc32=archive.crc32), "same_crc32", PRIORITY_SAME_CRC32)

        if archive.filesize and archive.filecount:
            cls._mark_same_field_archives(
                archive,
                others(filesize=archive.filesize, filecount=archive.filecount),
                "same_file_info",
                PRIORITY_SAME_FILE_INFO,
            )

        if archive.title:
            cls._mark_same_field_archives(archive, others(title=archive.title), "same_title", PRIORITY_SAME_TITLE)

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
                per_archives_comment = []

                mark_priority = 0.0

                for archive_sha1 in archives_sha1:
                    other_images_sha1 = archive_sha1.image_set.filter(sha1__isnull=False).values_list(
                        "sha1", flat=True
                    )
                    found_sha1 = list((Counter(images_sha1) & Counter(other_images_sha1)).elements())

                    mark_priority = max(
                        mark_priority, cls._share_of_pages(archive, len(found_sha1)) * MAX_PRIORITY_SHA1
                    )
                    per_archives_comment.append(
                        (
                            len(found_sha1),
                            "(special-link):({})({}): {} matches, other has {}, (special-link):(compare)({})".format(
                                archive_sha1.pk,
                                archive_sha1.get_absolute_url(),
                                len(found_sha1),
                                archive_sha1.filecount,
                                cls._compare_url(archive.pk, archive_sha1.pk),
                            ),
                        )
                    )

                if per_archives_comment:
                    per_archives_comment.sort(key=itemgetter(0), reverse=True)
                    cls._set_system_mark(
                        archive,
                        "images_sha1_similarity",
                        "\n".join(x[1] for x in per_archives_comment),
                        mark_priority,
                    )
                    return

        cls._clear_system_mark(archive, "images_sha1_similarity")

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

        keep_phash_mark = False
        keep_tags_mark = False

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
                per_archives_comment = []
                per_tag_archives_comment = []
                current_tags = archive.tag_list() if match_similar_tags else []

                mark_priority = 0.0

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

                    compare_url = cls._compare_url(archive.pk, archive_phash.pk, algos=PHASH_ALGORITHM)

                    mark_priority = max(
                        mark_priority, cls._share_of_pages(archive, len(found_phash)) * MAX_PRIORITY_PHASH
                    )
                    per_archives_comment.append(
                        (
                            len(found_phash),
                            "(special-link):({})({}): {} matches, other has {}, (special-link):(compare)({})".format(
                                archive_phash.pk,
                                archive_phash.get_absolute_url(),
                                len(found_phash),
                                archive_phash.filecount,
                                compare_url,
                            ),
                        )
                    )

                    if match_similar_tags:
                        compare_tags = archive_phash.tag_list()
                        tag_comparer = ArchiveTagsComparer(
                            archive, archive_phash, current_tags, compare_tags, found_phash
                        )

                        if tag_comparer.translation_of_raw_anthology():
                            per_tag_archives_comment.append(
                                (
                                    archive_phash.pk,
                                    "(special-link):({})({}): Translation of chapter in {}, (special-link):(compare)({})".format(
                                        archive_phash.pk,
                                        archive_phash.get_absolute_url(),
                                        "magazine" if tag_comparer.compare_is_magazine else "tankoubon",
                                        compare_url,
                                    ),
                                )
                            )

                        if tag_comparer.translation_of_raw_book():
                            per_tag_archives_comment.append(
                                (
                                    archive_phash.pk,
                                    "(special-link):({})({}): Translation of {}, (special-link):(compare)({})".format(
                                        archive_phash.pk,
                                        archive_phash.get_absolute_url(),
                                        archive.get_es_category(),
                                        compare_url,
                                    ),
                                )
                            )

                if per_archives_comment:
                    per_archives_comment.sort(key=itemgetter(0), reverse=True)
                    cls._set_system_mark(
                        archive,
                        "images_phash_similarity",
                        "\n".join(x[1] for x in per_archives_comment),
                        mark_priority,
                    )
                    keep_phash_mark = True

                if per_tag_archives_comment:
                    per_tag_archives_comment.sort(key=itemgetter(0), reverse=True)
                    cls._set_system_mark(
                        archive,
                        "phash_tags_similarity",
                        "\n".join(x[1] for x in per_tag_archives_comment),
                        PRIORITY_PHASH_TAGS,
                    )
                    keep_tags_mark = True

        if not keep_phash_mark:
            cls._clear_system_mark(archive, "images_phash_similarity")

        if not keep_tags_mark:
            cls._clear_system_mark(archive, "phash_tags_similarity")

    @classmethod
    def create_phash_gallery_similarity_mark(cls, archive: "Archive") -> None:
        """Mark the archive when its thumbnail's pHash differs from its gallery's thumbnail pHash."""
        from viewer.models import Archive, Gallery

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
                    cls._set_system_mark(
                        archive,
                        "gallery_phash_similarity",
                        "Hamming distance to Gallery (thumbnail to thumbnail) (special-link):({})({}): "
                        "is greater than 0 (max is 16): {}".format(
                            gallery.pk,
                            gallery.get_absolute_url(),
                            hamming_value,
                        ),
                        (hamming_value / len(archive_hash_object.value)) * MAX_PRIORITY_GALLERY_PHASH,
                    )
                    return

        cls._clear_system_mark(archive, "gallery_phash_similarity")

    @classmethod
    def _mark_same_field_archives(
        cls, archive: "Archive", similar: QuerySet["Archive"], mark_reason: str, mark_priority: float
    ) -> None:
        similar_archives = list(similar)
        if similar_archives:
            cls._set_system_mark(
                archive,
                mark_reason,
                "\n".join("special-link:" + x.get_absolute_url() for x in similar_archives),
                mark_priority,
            )
        else:
            cls._clear_system_mark(archive, mark_reason)

    @staticmethod
    def _share_of_pages(archive: "Archive", found_count: int) -> float:
        # filecount can still be a string on an instance that was just filled from provider values.
        if archive.filecount and int(archive.filecount) > 0:
            return found_count / int(archive.filecount)
        return 0.0

    @staticmethod
    def _compare_url(archive_pk: int, other_pk: int, algos: str | None = None) -> str:
        url = reverse("viewer:compare-archives-viewer") + "?archives={}&archives={}".format(archive_pk, other_pk)
        if algos:
            url += "&algos={}".format(algos)
        return url

    @staticmethod
    def _set_system_mark(archive: "Archive", mark_reason: str, mark_comment: str, mark_priority: float) -> None:
        from viewer.models import ArchiveManageEntry

        ArchiveManageEntry.objects.update_or_create(
            archive=archive,
            mark_reason=mark_reason,
            defaults={
                "mark_comment": mark_comment,
                "mark_priority": mark_priority,
                "mark_check": True,
                "origin": ArchiveManageEntry.ORIGIN_SYSTEM,
            },
        )

    @staticmethod
    def _clear_system_mark(archive: "Archive", mark_reason: str) -> None:
        from viewer.models import ArchiveManageEntry

        ArchiveManageEntry.objects.filter(archive=archive, mark_reason=mark_reason, mark_user__isnull=True).delete()
