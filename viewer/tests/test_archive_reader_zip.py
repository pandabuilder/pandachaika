from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import Client, TestCase
from django.urls import reverse

from core.base.process_pool import shutdown_process_pool
from viewer.models import Archive, ArchiveGroup, ArchiveGroupEntry, Image
from viewer.tests.support import ClassTempMediaMixin, image_bytes, make_user, zip_bytes

V1 = "/api/v1/"


def png(size: tuple[int, int], color: int) -> bytes:
    return image_bytes(size, (color, color, color), "PNG")


PAGES = {"001.png": png((30, 40), 1), "002.png": png((80, 40), 2), "003.png": png((30, 40), 3)}


class ReadFromZipTestCase(ClassTempMediaMixin, TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("zip_reader")

    def setUp(self) -> None:
        super().setUp()
        original = settings.CRAWLER_SETTINGS.viewer_read_from_zip
        self.addCleanup(setattr, settings.CRAWLER_SETTINGS, "viewer_read_from_zip", original)
        settings.CRAWLER_SETTINGS.viewer_read_from_zip = True
        self.addCleanup(shutdown_process_pool)
        self.client = Client()
        self.client.force_login(self.user)
        self.archive = self.make_archive("zip reader", public=True)

    def make_archive(self, title: str, **fields) -> Archive:
        archive = Archive.objects.create(title=title, user=self.user, **fields)
        archive.zipped.save(f"{title}.zip", ContentFile(zip_bytes(PAGES)), save=False)
        archive.save()
        archive.ingest()
        archive.refresh_from_db()
        return archive

    def reader(self, client: Client, archive: Archive, **params) -> dict:
        response = client.get(V1, {"archive-reader": archive.pk, **params})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def images(self, client: Client, archive: Archive, *positions: int) -> list[dict]:
        query = "&".join(f"i={position}" for position in positions)
        return client.get(f"{V1}?archive-images={archive.pk}&{query}").json()


class ReadFromZipTests(ReadFromZipTestCase):
    def test_logged_in_users_read_pages_from_the_zip(self) -> None:
        data = self.reader(self.client, self.archive, position=2)

        self.assertEqual((data["extracted"], data["readable"]), (False, True))
        page = self.archive.image_set.get(position=2)
        image_url = f"http://testserver{reverse('viewer:image-view', args=(page.pk,))}"
        thumb_url = f"http://testserver{reverse('viewer:archive-live-image', args=(self.archive.pk, 2))}"
        self.assertEqual(
            data["startImage"],
            {
                "id": page.pk,
                "position": 2,
                "url": image_url,
                "original_url": image_url,
                "thumbnail_url": thumb_url,
                "extracted": False,
                "is_horizontal": True,
                "width": 80,
                "height": 40,
            },
        )
        # The size read from the zip is stored.
        page.refresh_from_db()
        self.assertEqual((page.original_width, page.original_height), (80, 40))

        pages = self.images(self.client, self.archive, 3, 1)
        self.assertEqual([(p["position"], p["width"], p["height"]) for p in pages], [(3, 30, 40), (1, 30, 40)])
        response = self.client.get(pages[0]["url"])
        self.assertEqual(response.getvalue(), PAGES["003.png"])

    def test_anonymous_callers_need_a_login(self) -> None:
        anonymous = Client()
        self.assertEqual(anonymous.get(V1, {"archive-reader": self.archive.pk}).status_code, 401)
        self.assertEqual(anonymous.get(V1, {"archive-images": self.archive.pk, "i": 1}).status_code, 401)

    def test_off_needs_extraction(self) -> None:
        settings.CRAWLER_SETTINGS.viewer_read_from_zip = False
        data = self.reader(self.client, self.archive)
        self.assertEqual((data["readable"], data["startImage"]), (False, None))
        self.assertEqual(self.images(self.client, self.archive, 1), [])

    def test_pages_without_zip_entry_need_extraction(self) -> None:
        Image.objects.filter(archive=self.archive, position=3).update(zip_member=None)
        data = self.reader(self.client, self.archive)
        self.assertEqual((data["readable"], data["startImage"]), (False, None))

    def test_archive_lists_say_which_archives_are_readable(self) -> None:
        other = self.make_archive("missing entries")
        Image.objects.filter(archive=other, position=1).update(zip_member=None)

        objects = self.client.get(V1, {"archives-quick": "", "title": "zip"}).json()["objects"]
        self.assertEqual([(o["title"], o["readable"]) for o in objects], [("zip reader", True)])
        objects = self.client.get(V1, {"archives-quick": "", "title": "missing"}).json()["objects"]
        self.assertEqual([(o["title"], o["readable"]) for o in objects], [("missing entries", False)])

        settings.CRAWLER_SETTINGS.viewer_read_from_zip = False
        objects = self.client.get(V1, {"archives-quick": "", "title": "zip"}).json()["objects"]
        self.assertEqual([o["readable"] for o in objects], [False])

    def test_streamed_pages_are_cached_by_the_browser(self) -> None:
        page = self.archive.image_set.get(position=1)
        url = reverse("viewer:image-view", args=(page.pk,))

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        etag = response["ETag"]
        self.assertEqual(response["Cache-Control"], "private, max-age=86400")
        self.assertEqual(response["Content-Length"], str(len(PAGES["001.png"])))
        response.getvalue()

        not_modified = self.client.get(url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified["ETag"], etag)

        # Without a SHA1, the file's CRC32 and the page's entry.
        Image.objects.filter(pk=page.pk).update(sha1=None)
        self.assertEqual(self.client.get(url)["ETag"], f'"{self.archive.crc32}-001.png"')

    def test_nested_pages_are_not_streamed(self) -> None:
        page = self.archive.image_set.get(position=1)
        Image.objects.filter(pk=page.pk).update(zip_member=None)
        # Rows without an entry are found by position, except inside nested zips.
        self.assertEqual(self.client.get(reverse("viewer:image-view", args=(page.pk,))).status_code, 200)

        settings.CRAWLER_SETTINGS.flatten_nested_zips = False
        try:
            nested = Archive.objects.create(title="nested", user=self.user)
            nested.zipped.save("nested.zip", ContentFile(zip_bytes({"a.zip": zip_bytes(PAGES)})), save=False)
            nested.save()
            nested.ingest()
        finally:
            settings.CRAWLER_SETTINGS.flatten_nested_zips = True
        nested_page = nested.image_set.get(position=1)
        self.assertEqual(self.client.get(reverse("viewer:image-view", args=(nested_page.pk,))).status_code, 404)
        self.assertFalse(self.reader(self.client, nested)["readable"])


class ReadFromZipPagesTests(ReadFromZipTestCase):
    """The search and archive pages link to the image viewer for the archives it can read from the zip."""

    def viewer_url(self, archive: Archive) -> str:
        return reverse("viewer:new-image-viewer", args=[archive.pk, "1"])

    def search(self, client: Client, view: str) -> str:
        response = client.get(reverse("viewer:archive-search"), {"view": view})
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_search_links_archives_read_from_the_zip(self) -> None:
        nested = self.make_archive("nested pages")
        nested.image_set.filter(position=1).update(zip_member=None)

        html = self.search(self.client, "cover")
        # The viewer's queue isn't limited to extracted archives.
        self.assertIn(f'href="{self.viewer_url(self.archive)}">View</a>', html)
        self.assertNotIn(self.viewer_url(nested), html)

        staff = Client()
        staff.force_login(make_user("zip_reader_staff", staff=True))
        html = self.search(staff, "extended")
        self.assertIn(f'href="{self.viewer_url(self.archive)}">View online</a>', html)
        # Expanding is still offered.
        self.assertIn(reverse("viewer:archive-extract", args=[self.archive.pk]), html)

        settings.CRAWLER_SETTINGS.viewer_read_from_zip = False
        self.assertNotIn(self.viewer_url(self.archive), self.search(self.client, "cover"))
        Archive.objects.filter(pk=self.archive.pk).update(extracted=True)
        self.assertIn(f'href="{self.viewer_url(self.archive)}?extracted=1">View</a>', self.search(self.client, "cover"))

    def test_archive_page_view_online(self) -> None:
        staff = Client()
        staff.force_login(make_user("zip_reader_staff", staff=True))
        page = reverse("viewer:archive", args=[self.archive.pk])

        html = staff.get(page).content.decode()
        self.assertIn(f'href="{self.viewer_url(self.archive)}" id="view-online"', html)
        self.assertIn('id="btn-extract-archive"', html)

        settings.CRAWLER_SETTINGS.viewer_read_from_zip = False
        self.assertNotIn('id="view-online"', staff.get(page).content.decode())


class ReadFromZipGroupPagesTests(ReadFromZipTestCase):
    """The archive group pages link to the image viewer for the archives it can read from the zip."""

    def test_group_pages_link_archives_read_from_the_zip(self) -> None:
        nested = self.make_archive("nested pages")
        nested.image_set.filter(position=1).update(zip_member=None)
        group = ArchiveGroup.objects.create(title="Zip group", group_type=ArchiveGroup.GroupType.STATIC)
        ArchiveGroupEntry.objects.create(archive_group=group, archive=self.archive, position=1)
        ArchiveGroupEntry.objects.create(archive_group=group, archive=nested, position=2)
        admin = Client()
        admin.force_login(make_user("zip_group_admin", superuser=True))
        pages = {
            "list": (self.client, reverse("viewer:archive-groups")),
            **{
                f"detail {view}": (
                    self.client,
                    reverse("viewer:archive-group", args=[group.title_slug]) + f"?view={view}",
                )
                for view in ("grid", "list", "extended")
            },
            "edit": (admin, reverse("viewer:archive-group-edit", args=[group.pk])),
        }

        def links(client: Client, url: str) -> tuple[bool, bool]:
            html = client.get(url).content.decode()
            return (
                reverse("viewer:new-image-viewer", args=[self.archive.pk, "1"]) in html,
                reverse("viewer:new-image-viewer", args=[nested.pk, "1"]) in html,
            )

        for name, (client, url) in pages.items():
            with self.subTest(page=name):
                self.assertEqual(links(client, url), (True, False))

        settings.CRAWLER_SETTINGS.viewer_read_from_zip = False
        for name, (client, url) in pages.items():
            with self.subTest(page=name, read_from_zip=False):
                self.assertEqual(links(client, url), (False, False))
