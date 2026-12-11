from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from viewer.autocomplete_urls import urlpatterns as autocomplete_urlpatterns
from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveManageEntry,
    Gallery,
    GalleryMatchGroup,
    Tag,
    WantedGallery,
)
from viewer.tests.support import make_user


class AutocompleteViewsTest(TestCase):
    staff: User
    regular: User
    marker: User
    mark_viewer: User
    xss_payload: str
    pub_gallery: Gallery
    priv_gallery: Gallery
    deleted_gallery: Gallery
    pub_archive: Archive
    priv_archive: Archive
    empty_fields_archive: Archive
    pub_group: ArchiveGroup
    priv_group: ArchiveGroup
    wanted: WantedGallery
    match_group: GalleryMatchGroup
    mark_entry: ArchiveManageEntry
    tag_artist: Tag
    tag_custom: Tag

    @classmethod
    def setUpTestData(cls) -> None:
        cls.staff = make_user("ac_staff", staff=True)
        cls.regular = make_user("ac_regular")
        cls.marker = make_user("ac_marker", "viewer.mark_archive")
        cls.mark_viewer = make_user("ac_mark_viewer", "viewer.view_marks")

        cls.xss_payload = '"><img src=x onerror=alert(1)>'

        cls.pub_gallery = Gallery.objects.create(
            gid="123456",
            provider="panda",
            title=f"Public Gallery {cls.xss_payload}",
            title_jpn="パブリック",
            category="Doujinshi",
            uploader=f"up_{cls.xss_payload}",
            reason="pub_reason",
            dl_type="manual",
            public=True,
        )
        cls.priv_gallery = Gallery.objects.create(
            gid="654321",
            provider="fakku",
            title="Private Gallery",
            category="Manga",
            uploader="priv_up",
            reason="priv_reason",
            dl_type="failed",
            public=False,
        )
        cls.deleted_gallery = Gallery.objects.create(
            gid="999999",
            provider="panda",
            title="Deleted Gallery",
            status=Gallery.StatusChoices.DELETED,
            public=True,
        )

        cls.pub_archive = Archive.objects.create(
            title=f"Public Archive {cls.xss_payload}",
            title_jpn="アーカイブ",
            zipped="pub_ac.zip",
            source_type="chaika",
            reason=f"reason_{cls.xss_payload}",
            gallery=cls.pub_gallery,
            public=True,
            user=cls.staff,
        )
        cls.priv_archive = Archive.objects.create(
            title="Private Archive",
            zipped="priv_ac.zip",
            source_type="local",
            reason="priv_arc_reason",
            gallery=cls.priv_gallery,
            public=False,
            user=cls.staff,
        )
        cls.empty_fields_archive = Archive.objects.create(
            title="Empty Fields Archive",
            zipped="empty_ac.zip",
            source_type="",
            reason="",
            public=True,
            user=cls.staff,
        )

        cls.pub_group = ArchiveGroup.objects.create(
            title=f"Public Group {cls.xss_payload}",
            public=True,
            position=1,
        )
        cls.priv_group = ArchiveGroup.objects.create(
            title="Private Group",
            public=False,
            position=2,
        )

        cls.wanted = WantedGallery.objects.create(
            title=f"Wanted {cls.xss_payload}",
            search_title="search_special_term",
            public=True,
        )
        cls.match_group = GalleryMatchGroup.objects.create(
            title=f"Match Group {cls.xss_payload}",
        )

        cls.mark_entry = ArchiveManageEntry.objects.create(
            archive=cls.pub_archive,
            mark_reason=f"dup_{cls.xss_payload}",
            mark_priority=3,
            mark_user=cls.staff,
            status=ArchiveManageEntry.StatusChoices.NORMAL,
        )

        cls.tag_artist = Tag.objects.create(scope="artist", name="jane_doe", source="panda")
        cls.tag_custom = Tag.objects.create(scope="misc", name=f"xss_{cls.xss_payload}", source="user")

    def test_all_autocomplete_urls_reverse(self) -> None:
        self.assertGreaterEqual(len(autocomplete_urlpatterns), 35)
        for pattern in autocomplete_urlpatterns:
            self.assertIsNotNone(pattern.name)
            url = reverse(pattern.name)
            self.assertTrue(url.startswith("/"))

    def test_model_link_autocompletes_return_json_and_never_raw_html(self) -> None:
        self.client.force_login(self.staff)
        cases = [
            ("archive-autocomplete", "Public Archive", self.pub_archive.get_absolute_url()),
            ("gallery-autocomplete", "Public Gallery", self.pub_gallery.get_absolute_url()),
            ("gallery-all-autocomplete", "Deleted Gallery", self.deleted_gallery.get_absolute_url()),
            ("wanted-gallery-autocomplete", "search_special_term", self.wanted.get_absolute_url()),
            ("col-wanted-gallery-autocomplete", "search_special_term", self.wanted.get_col_absolute_url()),
            ("archive-group-autocomplete", "Public Group", self.pub_group.get_absolute_url()),
            ("gallery-match-group-autocomplete", "Match Group", self.match_group.get_absolute_url()),
        ]
        for url_name, query, expected_url in cases:
            with self.subTest(url_name=url_name):
                resp = self.client.get(reverse(url_name), {"q": query})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp["Content-Type"], "application/json")
                data = resp.json()
                self.assertIn("results", data)
                self.assertEqual(data["pagination"], {"more": False})
                self.assertEqual(len(data["results"]), 1)
                self.assertEqual(data["results"][0]["url"], expected_url)
                self.assertNotIn("<a ", resp.content.decode("utf-8"))

    def test_model_link_autocompletes_respect_anonymous_visibility(self) -> None:
        # Anonymous users only see public records, and never wanted/match groups.
        resp = self.client.get(reverse("archive-autocomplete"), {"q": "Archive"})
        texts = [item["text"] for item in resp.json()["results"]]
        self.assertIn(self.pub_archive.title, texts)
        self.assertNotIn(self.priv_archive.title, texts)

        resp = self.client.get(reverse("gallery-autocomplete"), {"q": "123456"})
        self.assertEqual([item["url"] for item in resp.json()["results"]], [self.pub_gallery.get_absolute_url()])

        resp = self.client.get(reverse("gallery-autocomplete"), {"q": "654321"})
        self.assertEqual(resp.json()["results"], [])

        resp = self.client.get(reverse("wanted-gallery-autocomplete"), {"q": "Wanted"})
        self.assertEqual(resp.json()["results"], [])

        resp = self.client.get(reverse("gallery-match-group-autocomplete"), {"q": "Match"})
        self.assertEqual(resp.json()["results"], [])

        resp = self.client.get(reverse("archive-group-autocomplete"), {"q": "Group"})
        group_texts = [item["text"] for item in resp.json()["results"]]
        self.assertIn(self.pub_group.title, group_texts)
        self.assertNotIn(self.priv_group.title, group_texts)

    def test_distinct_field_autocompletes_and_json_aliases(self) -> None:
        # Anonymous sees only public values and no empty values.
        resp = self.client.get(reverse("source-autocomplete"), {"q": ""})
        self.assertEqual(resp["Content-Type"], "application/json")
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["chaika"])

        # Authenticated sees private values too, and JSON alias matches identically.
        self.client.force_login(self.regular)
        for url_name in ("source-autocomplete", "source-json-autocomplete"):
            resp = self.client.get(reverse(url_name), {"q": ""})
            self.assertEqual([item["id"] for item in resp.json()["results"]], ["chaika", "local"])

        resp = self.client.get(reverse("reason-autocomplete"), {"q": "reason_"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], [self.pub_archive.reason])

        resp = self.client.get(reverse("uploader-autocomplete"), {"q": "up_"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], [self.pub_gallery.uploader])

        resp = self.client.get(reverse("provider-autocomplete"), {"q": "pan"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["panda"])

        resp = self.client.get(reverse("category-autocomplete"), {"q": "Dou"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["Doujinshi"])

        resp = self.client.get(reverse("gallery-provider-autocomplete"), {"q": "fak"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["fakku"])

        resp = self.client.get(reverse("gallery-category-json-autocomplete"), {"q": "Man"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["Manga"])

        resp = self.client.get(reverse("gallery-uploader-autocomplete"), {"q": "priv"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["priv_up"])

        resp = self.client.get(reverse("gallery-reason-autocomplete"), {"q": "priv"})
        self.assertEqual([item["id"] for item in resp.json()["results"]], ["priv_reason"])

    def test_mark_reason_autocomplete_permissions(self) -> None:
        # Regular authenticated user without mark permissions gets nothing on either endpoint.
        self.client.force_login(self.regular)
        self.assertEqual(self.client.get(reverse("archive-manager-reason-autocomplete"), {"q": "dup"}).json()["results"], [])
        self.assertEqual(
            self.client.get(reverse("archive-manager-reason-json-autocomplete"), {"q": "dup"}).json()["results"], []
        )

        # User with mark_archive can autocomplete on the mark form, but not the view_marks picker endpoint.
        self.client.force_login(self.marker)
        self.assertEqual(
            [item["id"] for item in self.client.get(reverse("archive-manager-reason-autocomplete"), {"q": "dup"}).json()["results"]],
            [self.mark_entry.mark_reason],
        )
        self.assertEqual(
            self.client.get(reverse("archive-manager-reason-json-autocomplete"), {"q": "dup"}).json()["results"], []
        )

        # User with view_marks sees mark reasons on both.
        self.client.force_login(self.mark_viewer)
        for url_name in ("archive-manager-reason-autocomplete", "archive-manager-reason-json-autocomplete"):
            self.assertEqual(
                [item["id"] for item in self.client.get(reverse(url_name), {"q": "dup"}).json()["results"]],
                [self.mark_entry.mark_reason],
            )

    def test_tag_autocompletes_with_modifiers_and_scopes(self) -> None:
        resp = self.client.get(reverse("tag-autocomplete"), {"q": "-artist:jane doe"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/json")
        self.assertEqual(
            resp.json()["results"],
            [{"id": "-artist:jane_doe", "text": "-artist:jane_doe", "selected_text": "-artist:jane_doe"}],
        )

        resp_json = self.client.get(reverse("tag-json-autocomplete"), {"q": "^artist:jane"})
        self.assertEqual(resp_json.status_code, 200)
        self.assertEqual(
            resp_json.json()["results"],
            [{"id": self.tag_artist.pk, "modifier": "^", "scope": "artist", "name": "jane_doe"}],
        )

    def test_dal_alight_select_autocompletes(self) -> None:
        self.client.force_login(self.staff)

        # ArchiveSelectAutocomplete (dal_alight) renders escaped HTML options and does not crash without a thumbnail.
        resp = self.client.get(reverse("archive-select-autocomplete"), {"q": "Public Archive"})
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        self.assertIn("Public Archive", body)
        self.assertNotIn("<img src=x", body)

        # NonCustomTagAutocomplete excludes user-sourced tags.
        resp = self.client.get(reverse("noncustomtag-autocomplete"), {"q": "xss_"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("xss_", resp.content.decode("utf-8"))

        resp = self.client.get(reverse("noncustomtag-autocomplete"), {"q": "-artist:jane"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("-artist:jane_doe", resp.content.decode("utf-8"))

        # GallerySelectAutocomplete matches by title.
        resp = self.client.get(reverse("gallery-select-autocomplete"), {"q": "Private Gallery"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f"({self.priv_gallery.pk}) (Private Gallery) fakku", resp.content.decode("utf-8"))
