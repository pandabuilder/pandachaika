import json

from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import Archive, ArchiveBookmark, UserArchivePrefs, UserLongLivedToken
from viewer.services.bookmarks import filter_favorite_archives
from viewer.tests.factories import ArchiveFactory
from viewer.tests.support import make_user


class BookmarkTestData:
    @classmethod
    def setUpTestData(cls):
        cls.reader = make_user("bookmark_reader")
        cls.other = make_user("bookmark_other")
        cls.archive = ArchiveFactory.create(gallery=None, title="Anthology", filecount=10)
        cls.archive.create_images(10)
        cls.other_archive = ArchiveFactory.create(gallery=None, title="Another book", title_jpn="別の本", filecount=4)
        cls.other_archive.create_images(4)

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.reader)
        self.url = reverse("viewer:api")

    def get(self, **params):
        return self.client.get(self.url, {"bookmarks": "", **params})

    def post(self, body, client=None, **headers):
        return (client or self.client).post(
            f"{self.url}?bookmark", json.dumps(body), content_type="application/json", **headers
        )

    def put(self, bookmark_id, body):
        return self.client.put(f"{self.url}?bookmark={bookmark_id}", json.dumps(body), content_type="application/json")

    def delete(self, bookmark_id):
        return self.client.delete(f"{self.url}?bookmark={bookmark_id}")


class BookmarkModelTests(BookmarkTestData, TestCase):
    def test_database_rejects_an_end_before_the_start(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArchiveBookmark.objects.create(user=self.reader, archive=self.archive, start_position=5, end_position=4)

    def test_database_rejects_position_zero(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArchiveBookmark.objects.create(user=self.reader, archive=self.archive, start_position=0, end_position=1)

    def test_bookmarks_go_with_their_archive(self):
        archive = ArchiveFactory.create(gallery=None, filecount=2)
        ArchiveBookmark.objects.create(user=self.reader, archive=archive, start_position=1, end_position=2)
        archive.delete()
        self.assertFalse(ArchiveBookmark.objects.filter(archive_id=archive.pk).exists())


class BookmarkCreateTests(BookmarkTestData, TestCase):
    def test_single_page(self):
        resp = self.post({"archive": self.archive.pk, "start_position": 3, "title": "  Good scene  "})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual((data["start_position"], data["end_position"]), (3, 3))
        self.assertEqual(data["title"], "Good scene")
        self.assertEqual(data["notes"], "")
        self.assertEqual(data["archive"]["id"], self.archive.pk)
        self.assertEqual(data["archive"]["title"], "Anthology")
        self.assertIsNone(data["thumbnail"])
        bookmark = ArchiveBookmark.objects.get(pk=data["id"])
        self.assertEqual(bookmark.user, self.reader)

    def test_range_with_notes(self):
        resp = self.post(
            {"archive": self.archive.pk, "start_position": 4, "end_position": 10, "title": "Ch. 2", "notes": "Best"}
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        bookmark = ArchiveBookmark.objects.get(pk=resp.json()["id"])
        self.assertEqual((bookmark.start_position, bookmark.end_position, bookmark.notes), (4, 10, "Best"))

    def test_invalid_bodies(self):
        cases = [
            ({"archive": self.archive.pk}, "start_position is required"),
            ({"archive": self.archive.pk, "start_position": "3"}, "start_position must be an integer"),
            ({"archive": self.archive.pk, "start_position": True}, "start_position must be an integer"),
            ({"archive": self.archive.pk, "start_position": 0}, "start_position must be 1 or higher"),
            ({"archive": self.archive.pk, "start_position": 5, "end_position": 4}, "can't be before"),
            ({"archive": self.archive.pk, "start_position": 5, "end_position": 11}, "has 10 pages"),
            ({"archive": self.archive.pk, "start_position": 11}, "has 10 pages"),
            ({"archive": self.archive.pk, "start_position": 1, "title": "x" * 201}, "at most 200"),
            ({"archive": self.archive.pk, "start_position": 1, "notes": 5}, "notes must be a string"),
            ({"archive": str(self.archive.pk), "start_position": 1}, "archive must be an archive ID"),
            ({"start_position": 1}, "archive must be an archive ID"),
        ]
        for body, message in cases:
            with self.subTest(body=body):
                resp = self.post(body)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(message, resp.content.decode())
        self.assertFalse(ArchiveBookmark.objects.exists())

    def test_missing_archive(self):
        resp = self.post({"archive": 999999, "start_position": 1})
        self.assertEqual(resp.status_code, 404)

    def test_page_count_falls_back_to_filecount_without_images(self):
        archive = ArchiveFactory.create(gallery=None, filecount=6)
        self.assertEqual(self.post({"archive": archive.pk, "start_position": 6}).status_code, 200)
        self.assertEqual(self.post({"archive": archive.pk, "start_position": 7}).status_code, 400)

    def test_anonymous_callers_get_401(self):
        anon = Client()
        self.assertEqual(anon.get(self.url, {"bookmarks": ""}).status_code, 401)
        self.assertEqual(self.post({"archive": self.archive.pk, "start_position": 1}, client=anon).status_code, 401)
        self.assertFalse(ArchiveBookmark.objects.exists())

    def test_read_only_token_cant_create(self):
        _, secret = UserLongLivedToken.create_for_user(self.reader, "readonly", scopes=["read"])
        auth = {"HTTP_AUTHORIZATION": f"Bearer {secret}"}
        resp = self.post({"archive": self.archive.pk, "start_position": 1}, client=Client(), **auth)
        self.assertEqual(resp.status_code, 401)  # The token isn't valid for writes.
        self.assertFalse(ArchiveBookmark.objects.exists())
        self.assertEqual(Client().get(self.url, {"bookmarks": ""}, **auth).status_code, 200)


class BookmarkListTests(BookmarkTestData, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        make = ArchiveBookmark.objects.create
        cls.late = make(user=cls.reader, archive=cls.archive, start_position=8, end_position=10, title="Ending")
        cls.early = make(user=cls.reader, archive=cls.archive, start_position=2, end_position=2, notes="the rooftop")
        cls.elsewhere = make(user=cls.reader, archive=cls.other_archive, start_position=1, end_position=4)
        cls.not_mine = make(user=cls.other, archive=cls.archive, start_position=1, end_position=1, title="Ending")

    def ids(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return [b["id"] for b in resp.json()["objects"]]

    def test_only_your_own_most_recent_first(self):
        self.assertEqual(self.ids(self.get()), [self.elsewhere.pk, self.early.pk, self.late.pk])

    def test_one_archive_in_page_order(self):
        self.assertEqual(self.ids(self.get(archive=self.archive.pk)), [self.early.pk, self.late.pk])
        self.assertEqual(self.get(archive="abc").status_code, 400)

    def test_search_matches_title_notes_and_archive_title(self):
        self.assertEqual(self.ids(self.get(q="ending")), [self.late.pk])
        self.assertEqual(self.ids(self.get(q="ROOFTOP")), [self.early.pk])
        self.assertEqual(self.ids(self.get(q="another")), [self.elsewhere.pk])
        self.assertEqual(self.ids(self.get(q="別の")), [self.elsewhere.pk])

    def test_pagination(self):
        data = self.get(limit=2, page=2).json()
        self.assertEqual((data["count"], data["num_pages"], data["number"]), (3, 2, 2))
        self.assertEqual([b["id"] for b in data["objects"]], [self.late.pk])
        self.assertFalse(data["has_next"])

    def test_thumbnail_is_the_start_pages_when_extracted(self):
        self.archive.image_set.filter(position=2).update(extracted=True, thumbnail="images/thumbs/page2.jpg")
        objects = {b["id"]: b for b in self.get(archive=self.archive.pk).json()["objects"]}
        self.assertTrue(objects[self.early.pk]["thumbnail"].endswith("images/thumbs/page2.jpg"))
        self.assertIsNone(objects[self.late.pk]["thumbnail"])

    def test_listing_query_count_doesnt_grow_with_bookmarks(self):
        with self.assertNumQueries(4):  # session, user, count, page.
            self.get()


class BookmarkUpdateDeleteTests(BookmarkTestData, TestCase):
    def setUp(self):
        super().setUp()
        self.bookmark = ArchiveBookmark.objects.create(
            user=self.reader, archive=self.archive, start_position=2, end_position=5, title="Old", notes="Keep me"
        )
        self.theirs = ArchiveBookmark.objects.create(
            user=self.other, archive=self.archive, start_position=1, end_position=1, title="Theirs"
        )

    def test_partial_update(self):
        resp = self.put(self.bookmark.pk, {"title": "New", "end_position": 6, "archive": self.other_archive.pk})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.bookmark.refresh_from_db()
        self.assertEqual(
            (self.bookmark.title, self.bookmark.notes, self.bookmark.start_position, self.bookmark.end_position),
            ("New", "Keep me", 2, 6),
        )
        self.assertEqual(self.bookmark.archive, self.archive)

    def test_update_keeps_the_range_valid(self):
        self.assertEqual(self.put(self.bookmark.pk, {"start_position": 6}).status_code, 400)
        self.assertEqual(self.put(self.bookmark.pk, {"end_position": 11}).status_code, 400)
        self.assertEqual(self.put(self.bookmark.pk, {"start_position": 5}).status_code, 200)
        self.bookmark.refresh_from_db()
        self.assertEqual((self.bookmark.start_position, self.bookmark.end_position), (5, 5))

    def test_someone_elses_bookmark_is_not_found(self):
        self.assertEqual(self.put(self.theirs.pk, {"title": "Mine now"}).status_code, 404)
        self.assertEqual(self.delete(self.theirs.pk).status_code, 404)
        self.theirs.refresh_from_db()
        self.assertEqual(self.theirs.title, "Theirs")

    def test_delete(self):
        self.assertEqual(self.delete(self.bookmark.pk).status_code, 200)
        self.assertFalse(ArchiveBookmark.objects.filter(pk=self.bookmark.pk).exists())
        self.assertEqual(self.delete(self.bookmark.pk).status_code, 404)
        self.assertEqual(self.delete("abc").status_code, 404)


class BookmarkedArchivesAreFavoritesTests(BookmarkTestData, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.favorite = ArchiveFactory.create(gallery=None, title="Favorite")
        cls.plain = ArchiveFactory.create(gallery=None, title="Plain")
        UserArchivePrefs.objects.create(user=cls.reader, archive=cls.favorite, favorite_group=1)
        UserArchivePrefs.objects.create(user=cls.reader, archive=cls.plain, favorite_group=0)

    def favorites(self, user, favorite_group=None):
        return set(filter_favorite_archives(Archive.objects.all(), user.pk, favorite_group).values_list("pk", flat=True))

    def test_without_bookmarks_the_query_doesnt_touch_them(self):
        qs = filter_favorite_archives(Archive.objects.all(), self.reader.pk)
        self.assertNotIn(ArchiveBookmark._meta.db_table, str(qs.query))
        self.assertEqual(self.favorites(self.reader), {self.favorite.pk})

    def test_bookmarked_archives_count_as_favorites(self):
        ArchiveBookmark.objects.create(user=self.reader, archive=self.archive, start_position=1, end_position=1)
        ArchiveBookmark.objects.create(user=self.other, archive=self.other_archive, start_position=1, end_position=1)
        self.assertEqual(self.favorites(self.reader), {self.favorite.pk, self.archive.pk})
        self.assertEqual(self.favorites(self.reader, favorite_group=1), {self.favorite.pk, self.archive.pk})
        self.assertEqual(self.favorites(self.reader, favorite_group=0), {self.plain.pk})
        self.assertEqual(self.favorites(self.other), {self.other_archive.pk})

    def test_archive_manager_and_archives_quick(self):
        ArchiveBookmark.objects.create(user=self.reader, archive=self.archive, start_position=1, end_position=1)
        expected = {self.favorite.pk, self.archive.pk}

        manager = make_user("bookmark_manager", "manage_archive")
        UserArchivePrefs.objects.create(user=manager, archive=self.favorite, favorite_group=1)
        ArchiveBookmark.objects.create(user=manager, archive=self.archive, start_position=1, end_position=1)
        client = Client()
        client.force_login(manager)
        resp = client.get(reverse("viewer:archive-manager"), {"json": "1", "only_favorites": "1"})
        self.assertEqual({r["id"] for r in json.loads(resp.content)["results"]}, expected)

        resp = self.client.get(self.url, {"archives-quick": "", "favorites": "1"})
        self.assertEqual({a["id"] for a in resp.json()["objects"]}, expected)
