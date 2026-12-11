from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from viewer.models import Archive, ArchiveManageEntry, Gallery
from viewer.models.common import ItemProperties
from viewer.services.archive_similarity import ArchiveSimilarityService


class ArchiveSimilarityMarksTest(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="similarity", password="pw")

    def marks(self, archive: Archive) -> dict[str, ArchiveManageEntry]:
        return {m.mark_reason: m for m in ArchiveManageEntry.objects.filter(archive=archive)}

    def test_same_field_marks_follow_the_other_archives(self) -> None:
        archive = Archive.objects.create(
            title="Same", crc32="abcd1234", filesize=100, filecount=5, user=self.user
        )
        other = Archive.objects.create(title="Same", crc32="abcd1234", filesize=100, filecount=5, user=self.user)
        binned = Archive.objects.create(title="Same", crc32="abcd1234", user=self.user, binned=True)

        ArchiveSimilarityService.create_marks_for_similar_archives(archive)

        marks = self.marks(archive)
        self.assertEqual(set(marks), {"same_crc32", "same_file_info", "same_title"})
        self.assertEqual(marks["same_crc32"].mark_comment, "[[archive:{}]]".format(other.pk))
        self.assertTrue(marks["same_crc32"].generated)
        self.assertEqual(list(marks["same_crc32"].references.values_list("target_archive_id", flat=True)), [other.pk])
        self.assertEqual(marks["same_crc32"].mark_priority, 4.2)
        self.assertEqual(marks["same_file_info"].mark_priority, 4.1)
        self.assertEqual(marks["same_title"].mark_priority, 0.5)
        self.assertEqual(marks["same_crc32"].origin, ArchiveManageEntry.ORIGIN_SYSTEM)

        ArchiveSimilarityService.create_marks_for_similar_archives(archive, use_recycled_archives=True)

        self.assertEqual(
            self.marks(archive)["same_crc32"].mark_comment.split("\n"),
            ["[[archive:{}]]".format(x.pk) for x in Archive.objects.filter(pk__in=[other.pk, binned.pk])],
        )

        other.delete()
        binned.delete()
        ArchiveManageEntry.objects.create(
            archive=archive, mark_reason="same_title", mark_user=self.user, mark_comment="kept"
        )
        ArchiveManageEntry.objects.filter(archive=archive, mark_reason="same_title", mark_user__isnull=True).delete()

        ArchiveSimilarityService.create_marks_for_similar_archives(archive)

        # System marks go away with the other archives, but a user's mark stays.
        self.assertEqual(set(self.marks(archive)), {"same_title"})
        self.assertEqual(self.marks(archive)["same_title"].mark_comment, "kept")

    def test_gallery_phash_mark_is_cleared_once_the_thumbnails_match(self) -> None:
        gallery = Gallery.objects.create(gid="1", provider="panda", title="G")
        archive = Archive.objects.create(title="A", gallery=gallery, user=self.user)
        gallery_type = ContentType.objects.get_for_model(Gallery)
        archive_type = ContentType.objects.get_for_model(Archive)
        ItemProperties.objects.create(
            content_type=gallery_type, object_id=gallery.pk, tag="hash-compare", name="phash", value="0" * 16
        )
        archive_hash = ItemProperties.objects.create(
            content_type=archive_type, object_id=archive.pk, tag="hash-compare", name="phash", value="0" * 15 + "f"
        )

        ArchiveSimilarityService.create_phash_gallery_similarity_mark(archive)

        mark = self.marks(archive)["gallery_phash_similarity"]
        self.assertIn("(max is 16): 1", mark.mark_comment)
        self.assertAlmostEqual(mark.mark_priority or 0.0, 1 / 16 * 2.0)

        archive_hash.value = "0" * 16
        archive_hash.save()

        ArchiveSimilarityService.create_phash_gallery_similarity_mark(archive)

        self.assertNotIn("gallery_phash_similarity", self.marks(archive))
