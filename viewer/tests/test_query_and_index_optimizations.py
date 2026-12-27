from io import StringIO

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.db.models import F
from django.test import TestCase, RequestFactory
from django.test.utils import CaptureQueriesContext

from viewer.models import Archive, ArchiveFileEntry, ArchiveManageEntry, ArchiveTag, Gallery, Image, ItemProperties, Tag
from viewer.views.head.search import filter_archives, filter_archives_simple
from viewer.feeds import LatestArchivesFeed


class DatabaseIndexesOptimizationTest(TestCase):
    def test_model_indexes_defined(self):
        # Verify indexes defined on Archive
        archive_index_names = [idx.name for idx in Archive._meta.indexes]
        self.assertIn("archive_binned_pub_date_idx", archive_index_names)
        self.assertIn("archive_binned_create_idx", archive_index_names)
        self.assertIn("archive_source_type_idx", archive_index_names)
        self.assertIn("archive_reason_idx", archive_index_names)

        # Verify indexes defined on Gallery
        gallery_index_names = [idx.name for idx in Gallery._meta.indexes]
        self.assertIn("gallery_stat_pub_posted_idx", gallery_index_names)
        self.assertIn("gallery_stat_pub_create_idx", gallery_index_names)

        self.assertIn("archive_crc32_idx", archive_index_names)
        self.assertIn("archive_filesize_filecount_idx", archive_index_names)
        self.assertIn("archive_thumb_phash_idx", archive_index_names)
        self.assertIn("gallery_filesize_idx", gallery_index_names)
        self.assertIn("gallery_thumb_phash_idx", gallery_index_names)
        image_index_names = [idx.name for idx in Image._meta.indexes]
        self.assertIn("image_archive_pos_idx", image_index_names)
        self.assertIn("image_sha1", image_index_names)
        self.assertIn("image_phash_idx", image_index_names)

        # Verify index defined on Tag
        tag_index_names = [idx.name for idx in Tag._meta.indexes]
        self.assertIn("tag_name_idx", tag_index_names)

        # Verify index defined on ArchiveTag
        archivetag_index_names = [idx.name for idx in ArchiveTag._meta.indexes]
        self.assertIn("archivetag_tag_arch_idx", archivetag_index_names)

    def test_indexes_exist_in_db(self):
        expected_indexes = {
            "tag_name_idx": "viewer_tag",
            "archive_binned_pub_date_idx": "viewer_archive",
            "archive_binned_create_idx": "viewer_archive",
            "archive_source_type_idx": "viewer_archive",
            "archive_reason_idx": "viewer_archive",
            "archivetag_tag_arch_idx": "viewer_archivetag",
            "gallery_stat_pub_posted_idx": "viewer_gallery",
            "gallery_stat_pub_create_idx": "viewer_gallery",
            "archive_crc32_idx": "viewer_archive",
            "archive_filesize_filecount_idx": "viewer_archive",
            "archive_thumb_phash_idx": "viewer_archive",
            "gallery_filesize_idx": "viewer_gallery",
            "gallery_thumb_phash_idx": "viewer_gallery",
            "image_archive_pos_idx": "viewer_image",
            "image_sha1": "viewer_image",
            "image_phash_idx": "viewer_image",
            "archivetag_user_archive_idx": "viewer_archivetag",
            "archivemanage_arch_reason_idx": "viewer_archivemanageentry",
            "downloadevent_active_idx": "viewer_downloadevent",
            "eventlog_user_created_idx": "viewer_eventlog",
            "processedlinks_nonproc_idx": "viewer_processedlinks",
            "wanted_eligible_search_idx": "viewer_wantedgallery",
        }

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    i.relname AS index_name,
                    t.relname AS table_name
                FROM pg_class i
                JOIN pg_index idx ON idx.indexrelid = i.oid
                JOIN pg_class t ON t.oid = idx.indrelid
                WHERE i.relname = ANY(%s);
                """,
                [list(expected_indexes.keys())],
            )
            rows = cursor.fetchall()

        found = {row[0]: row[1] for row in rows}
        for index_name, table_name in expected_indexes.items():
            self.assertIn(index_name, found, f"Index {index_name} was not found in the database")
            self.assertEqual(found[index_name], table_name)

    def test_compact_hash_column_types_and_partial_indexes(self):
        # Verify PHashField is BIGINT, SHA1Field is BYTEA, and Gallery.rating is double precision in PostgreSQL.
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT table_name, column_name, data_type
                FROM information_schema.columns
                WHERE (table_name = 'viewer_image' AND column_name IN ('sha1', 'phash'))
                   OR (table_name = 'viewer_archive' AND column_name = 'thumbnail_phash')
                   OR (table_name = 'viewer_gallery' AND column_name IN ('thumbnail_phash', 'rating'))
                """
            )
            types = {(t, c): dt for t, c, dt in cursor.fetchall()}
        self.assertEqual(types[("viewer_image", "sha1")], "bytea")
        self.assertEqual(types[("viewer_image", "phash")], "bigint")
        self.assertEqual(types[("viewer_archive", "thumbnail_phash")], "bigint")
        self.assertEqual(types[("viewer_gallery", "thumbnail_phash")], "bigint")
        self.assertEqual(types[("viewer_gallery", "rating")], "double precision")

        # Verify high-bit pHashes (top bit set, >= 2^63) round-trip cleanly through signed BIGINT.
        archive = Archive.objects.create(title="High Bit Hash", thumbnail_phash="8000000000000000")
        img = Image.objects.create(
            archive=archive, archive_position=1, position=1, sha1="A" * 40, phash="FFFFFFFFFFFFFFFF"
        )
        archive.refresh_from_db()
        img.refresh_from_db()
        self.assertEqual(archive.thumbnail_phash, "8000000000000000")
        self.assertEqual(img.sha1, "a" * 40)
        self.assertEqual(img.phash, "ffffffffffffffff")
        self.assertTrue(Image.objects.filter(phash="ffffffffffffffff", sha1="a" * 40).exists())

        # Large manga-extractor JSON values still store in ItemProperties with no value index overhead,
        # and deleting the archive cascades to clean up ItemProperties automatically.
        archive_type = ContentType.objects.get_for_model(Archive)
        ItemProperties.objects.create(
            content_type=archive_type, object_id=archive.pk, tag="manga-extractor", name="bubbles", value="x" * 10000
        )
        archive.delete()
        self.assertFalse(ItemProperties.objects.filter(content_type=archive_type, object_id=archive.pk).exists())

    def test_no_missing_migrations(self):
        out = StringIO()
        call_command("makemigrations", "viewer", "--check", "--dry-run", stdout=out)


class PhashSimilarityMarkTest(TestCase):
    image_type: ContentType
    user: User

    @classmethod
    def setUpTestData(cls):
        cls.image_type = ContentType.objects.get_for_model(Image)
        cls.user = User.objects.create_user(username="phash_marks", password="pw")

    def make_archive(self, title: str, phashes: list[str], binned: bool = False) -> Archive:
        archive = Archive.objects.create(title=title, filecount=len(phashes), binned=binned, user=self.user)
        Image.objects.bulk_create(
            [
                Image(archive=archive, archive_position=position, position=position, phash=phash)
                for position, phash in enumerate(phashes, start=1)
            ]
        )
        return archive

    def test_marks_archives_sharing_page_phashes(self):
        archive = self.make_archive("Source", ["a" * 16, "b" * 16, "c" * 16, "a" * 16])
        same = self.make_archive("Same pages", ["a" * 16, "b" * 16, "d" * 16])
        self.make_archive("Unrelated", ["e" * 16, "f" * 16])
        self.make_archive("Binned copy", ["a" * 16, "b" * 16, "c" * 16], binned=True)

        archive.create_phash_similarity_mark()

        mark = ArchiveManageEntry.objects.get(archive=archive, mark_reason="images_phash_similarity")
        # Only "Same pages": not itself, not binned. "a" and "b"; the repeated "a" counts once.
        self.assertEqual(
            mark.mark_comment,
            "[[archive:{}]]: 2 matches, other has 3, [[compare:{},{}?algos=phash]]".format(same.pk, archive.pk, same.pk),
        )
        self.assertAlmostEqual(mark.mark_priority, 2 / 4 * 3.0)

    def test_no_mark_when_only_own_images_share_phashes(self):
        archive = self.make_archive("Repeated page", ["a" * 16, "a" * 16])

        archive.create_phash_similarity_mark()

        self.assertFalse(ArchiveManageEntry.objects.filter(archive=archive).exists())

    def test_similar_images_query_uses_phash_index(self):
        archive = self.make_archive("Source", ["a" * 16, "b" * 16])
        self.make_archive("Same pages", ["a" * 16, "b" * 16])
        noise = Archive.objects.create(title="Noise", filecount=1000, user=self.user)
        Image.objects.bulk_create(
            Image(archive=noise, archive_position=i + 1, position=i + 1, phash=f"{i:016x}")
            for i in range(1000)
        )

        with CaptureQueriesContext(connection) as ctx:
            archive.create_phash_similarity_mark()

        lookup = next(q["sql"] for q in ctx.captured_queries if '"viewer_image"."phash" IN' in q["sql"])
        self.assertNotIn("IN (SELECT", lookup.split('"viewer_image"."phash" IN', 1)[1])

        with connection.cursor() as cursor:
            cursor.execute("ANALYZE viewer_image")
            cursor.execute("EXPLAIN " + lookup)
            plan = "\n".join(row[0] for row in cursor.fetchall())
        self.assertIn("image_phash_idx", plan)


class QueryOptimizationsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user, _ = User.objects.get_or_create(id=1, defaults={"username": "testuser", "is_staff": True})
        cls.tag_parody = Tag.objects.create(name="touhou_project", scope="parody")
        cls.tag_lang = Tag.objects.create(name="translated", scope="language")
        cls.gallery = Gallery.objects.create(
            title="Test Gallery",
            provider="ex",
            gid=999991,
            public=True,
            status=Gallery.StatusChoices.NORMAL,
        )
        cls.archive = Archive.objects.create(
            title="Test Archive",
            gallery=cls.gallery,
            user=cls.user,
            public=True,
            binned=False,
            source_type="test",
            reason="irodori",
        )
        ArchiveTag.objects.create(archive=cls.archive, tag=cls.tag_parody, origin=ArchiveTag.ORIGIN_SYSTEM)
        ArchiveTag.objects.create(archive=cls.archive, tag=cls.tag_lang, origin=ArchiveTag.ORIGIN_USER)
        ArchiveFileEntry.objects.create(archive=cls.archive, file_name="001.jpg", file_size=1024)
        ArchiveFileEntry.objects.create(archive=cls.archive, file_name="002.jpg", file_size=2048)

    def setUp(self):
        self.factory = RequestFactory()

    def test_negative_tags_do_not_trigger_distinct(self):
        params = {"tags": "-language:translated", "title": "", "reason": "irodori"}
        qs_simple = filter_archives_simple(params, authenticated=True)
        sql_simple = str(qs_simple.query)
        self.assertNotIn("DISTINCT", sql_simple)

        request = self.factory.get("/search/")
        request.user = self.user
        qs_full = filter_archives(request, {}, params, authenticated=True)
        sql_full = str(qs_full.query)
        self.assertNotIn("DISTINCT", sql_full)

    def test_positive_tags_use_exists_without_distinct_and_avoid_duplicates(self):
        # Add a second matching tag to the same archive to ensure EXISTS never duplicates outer rows
        extra_tag = Tag.objects.create(name="touhou_project", scope="group")
        ArchiveTag.objects.create(archive=self.archive, tag=extra_tag, origin=ArchiveTag.ORIGIN_SYSTEM)

        params = {"tags": "touhou_project", "title": ""}
        qs_simple = filter_archives_simple(params, authenticated=True)
        sql_simple = str(qs_simple.query)
        self.assertIn("EXISTS", sql_simple)
        self.assertNotIn("DISTINCT", sql_simple)
        self.assertEqual(list(qs_simple.values_list("pk", flat=True)), [self.archive.pk])

        request = self.factory.get("/search/")
        request.user = self.user
        qs_full = filter_archives(request, {}, params, authenticated=True)
        sql_full = str(qs_full.query)
        self.assertIn("EXISTS", sql_full)
        self.assertNotIn("DISTINCT", sql_full)
        self.assertEqual(list(qs_full.values_list("pk", flat=True)), [self.archive.pk])

    def test_archive_details_optimizations(self):
        self.client.force_login(self.user)
        response = self.client.get(f"/archive/{self.archive.pk}/")
        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.context["tag_count"], 1)
        self.assertEqual(response.context["custom_tag_count"], 1)
        self.assertEqual(response.context["file_entry_total"], 3072)

    def test_gallery_details_select_related(self):
        self.client.force_login(self.user)
        response = self.client.get(f"/gallery/{self.gallery.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["gallery"].pk, self.gallery.pk)

    def test_latest_archives_feed_items_slice_and_prefetch(self):
        feed = LatestArchivesFeed()
        request = self.factory.get("/feed/")
        request.user = self.user

        with self.assertNumQueries(2):
            items = list(feed.items(request))
            self.assertGreaterEqual(len(items), 1)
            tags_str = feed.item_description(items[0])
            self.assertIn("touhou_project", tags_str)

    def test_part2_native_phash_distance_and_schema_optimizations(self):
        from django.db import IntegrityError, connection, transaction
        from viewer.models import Image, PHashDistance, phash_bit_distance, phash_within_distance
        from core.base.types import GalleryData

        # 1. Native PostgreSQL bit_count pHash fuzzy search across signed-int64 boundary
        self.assertEqual(phash_bit_distance("8000000000000000", "800000000000000f"), 4)
        self.assertEqual(phash_bit_distance("0000000000000000", "ffffffffffffffff"), 64)

        img_exact = Image.objects.create(archive=self.archive, position=10, phash="8000000000000000")
        img_close = Image.objects.create(archive=self.archive, position=11, phash="8000000000000005")  # d=2
        img_far = Image.objects.create(archive=self.archive, position=12, phash="7fffffffffffffff")  # d=64

        fuzzy = list(
            phash_within_distance(
                Image.objects.filter(archive=self.archive), "phash", "8000000000000000", max_distance=4
            ).order_by(PHashDistance("phash", "8000000000000000"))
        )
        self.assertEqual([i.pk for i in fuzzy], [img_exact.pk, img_close.pk])
        self.assertEqual([i.phash_distance for i in fuzzy], [0, 2])
        self.assertNotIn(img_far.pk, [i.pk for i in fuzzy])

        # 2. ArchiveTag unique constraint prevents duplicate (archive, tag, origin)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ArchiveTag.objects.create(
                    archive=self.archive, tag=self.tag_parody, origin=ArchiveTag.ORIGIN_SYSTEM
                )

        # 3. Gallery.extra_provider_data JSONField persists and renders on gallery & archive detail
        g_data = GalleryData(gid="extra-99", provider="panda", title="With Extra")
        g_data.extra_provider_data = [("parent", "text", "https://example.com/parent")]
        gal = Gallery.objects.update_or_create_from_values(g_data)
        self.assertEqual(gal.extra_provider_data, {"parent": "https://example.com/parent"})

        self.client.force_login(self.user)
        resp = self.client.get(f"/gallery/{gal.pk}/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "https://example.com/parent")

        # 4. Verify _like twin indexes were dropped on optimized enum/key CharFields
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE tablename IN (
                    'workers_taskqueue',
                    'viewer_archiveanalysisrun',
                    'viewer_archiveanalysisresult',
                    'viewer_archiverecreation',
                    'viewer_archivefilecheck',
                    'viewer_archivefilecheckissue',
                    'viewer_savedfilterpreset',
                    'viewer_archivegroup'
                )
                  AND indexname LIKE '%_like'
                """
            )
            like_indexes = [row[0] for row in cursor.fetchall()]
        # Only SavedFilterPreset.slug (unique SlugField) and ArchiveGroup.title_slug (unique SlugField) should remain
        for idx_name in like_indexes:
            self.assertIn("slug", idx_name)


class GallerySearchIndexTests(TestCase):
    """The queries can use their index: checked with the other plans disabled, since the test tables are tiny."""

    def plan(self, queryset, *disabled: str) -> str:
        with connection.cursor() as cursor:
            for setting in ("enable_seqscan", *disabled):
                cursor.execute(f"SET LOCAL {setting} = off")
        return queryset.explain()

    def test_galleries_by_posted_date(self) -> None:
        public = Gallery.objects.eligible_for_use(public=True)
        cases = [
            (Gallery.objects.order_by(F("posted").desc(nulls_last=True)), "gallery_posted_idx"),
            (public.order_by("posted"), "gallery_pub_norm_posted_idx"),
            (public.order_by("-posted"), "gallery_pub_norm_posted_idx"),
        ]
        for galleries, index in cases:
            with self.subTest(order=str(galleries.query.order_by)):
                self.assertIn(index, self.plan(galleries[:50], "enable_sort"))

    def test_galleries_by_uploader(self) -> None:
        # The condition of the archive searches (gallery__uploader__icontains). Only a bitmap scan can use the index.
        plan = self.plan(
            Gallery.objects.filter(uploader__icontains="someone"), "enable_indexscan", "enable_indexonlyscan"
        )
        self.assertIn("gallery_uploader_trgm_gin", plan)
