from io import StringIO

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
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
        self.assertIn("gallery_filesize_idx", gallery_index_names)
        self.assertIn("itemprop_hash_value_idx", [idx.name for idx in ItemProperties._meta.indexes])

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
            "gallery_filesize_idx": "viewer_gallery",
            "itemprop_hash_value_idx": "viewer_itemproperties",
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

    def test_hash_value_index_is_partial(self):
        # manga-extractor values (bubbles JSON) go past the btree row size limit, so only hash rows can be indexed.
        with connection.cursor() as cursor:
            cursor.execute("SELECT indexdef FROM pg_indexes WHERE indexname = 'itemprop_hash_value_idx'")
            (indexdef,) = cursor.fetchone()
        self.assertIn("WHERE ((tag)::text = 'hash-compare'::text)", indexdef)

        archive_type = ContentType.objects.get_for_model(Archive)
        ItemProperties.objects.create(
            content_type=archive_type, object_id=1, tag="manga-extractor", name="bubbles", value="x" * 10000
        )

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
        for position, phash in enumerate(phashes, start=1):
            image = Image.objects.create(archive=archive, archive_position=position, position=position)
            ItemProperties.objects.create(
                content_type=self.image_type, object_id=image.pk, tag="hash-compare", name="phash", value=phash
            )
        return archive

    def test_marks_archives_sharing_page_phashes(self):
        archive = self.make_archive("Source", ["a" * 16, "b" * 16, "c" * 16, "a" * 16])
        same = self.make_archive("Same pages", ["a" * 16, "b" * 16, "d" * 16])
        self.make_archive("Unrelated", ["e" * 16, "f" * 16])
        self.make_archive("Binned copy", ["a" * 16, "b" * 16, "c" * 16], binned=True)

        archive.create_phash_similarity_mark()

        mark = ArchiveManageEntry.objects.get(archive=archive, mark_reason="images_phash_similarity")
        self.assertIn("({})".format(same.pk), mark.mark_comment)
        self.assertIn("2 matches, other has 3", mark.mark_comment)  # "a" and "b"; the repeated "a" counts once
        self.assertEqual(mark.mark_comment.count("special-link"), 2)  # only "Same pages": not itself, not binned
        self.assertAlmostEqual(mark.mark_priority, 2 / 4 * 3.0)

    def test_no_mark_when_only_own_images_share_phashes(self):
        archive = self.make_archive("Repeated page", ["a" * 16, "a" * 16])

        archive.create_phash_similarity_mark()

        self.assertFalse(ArchiveManageEntry.objects.filter(archive=archive).exists())

    def test_similar_images_query_uses_literal_lists(self):
        archive = self.make_archive("Source", ["a" * 16, "b" * 16])
        self.make_archive("Same pages", ["a" * 16, "b" * 16])
        # Unrelated hash rows so the index is clearly the cheapest path. On a near-empty table the planner's costs
        # for itemprop_hash_value_idx and the primary key index (presorted on id for the DISTINCT) tie, and which
        # one wins depends on whatever stats autovacuum left behind from earlier tests.
        ItemProperties.objects.bulk_create(
            ItemProperties(
                content_type=self.image_type,
                object_id=1_000_000 + i,
                tag="hash-compare",
                name="phash",
                value=f"{i:016x}",
            )
            for i in range(1000)
        )

        with CaptureQueriesContext(connection) as ctx:
            archive.create_phash_similarity_mark()

        # A "NOT IN (subquery)" on the own rows makes Postgres skip itemprop_hash_value_idx and scan the whole table.
        lookup = next(q["sql"] for q in ctx.captured_queries if '"viewer_itemproperties"."value" IN' in q["sql"])
        self.assertNotIn("IN (SELECT", lookup.split('"viewer_itemproperties"."value" IN', 1)[1])

        with connection.cursor() as cursor:
            # Fresh stats for this transaction's rows, so the plan doesn't depend on earlier tests or autovacuum.
            cursor.execute("ANALYZE viewer_itemproperties")
            cursor.execute("EXPLAIN " + lookup)
            plan = "\n".join(row[0] for row in cursor.fetchall())
        self.assertIn("itemprop_hash_value_idx", plan)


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
