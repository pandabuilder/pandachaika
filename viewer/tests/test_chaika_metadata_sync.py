# -*- coding: utf-8 -*-
"""Copying the galleries of an instance to another one, through the chaika provider and the gsp API."""
import urllib.parse
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from core.base.setup import Settings
from core.providers.chaika.parsers import Parser as ChaikaParser
from viewer.models import Gallery

User = get_user_model()

SOURCE_URL = "https://source.example/"
GSP_URL = SOURCE_URL + "api/?gsp=&sort=create_date&asc_desc=asc&count=300&include_deleted=1"


def gallery_url(gid: int) -> str:
    return f"https://e-hentai.org/g/{gid}/abcdef{gid}/"


def api_gallery(gid: int, status: int = Gallery.StatusChoices.NORMAL, provider: str = "panda") -> dict:
    return {
        "id": gid - 1000,
        "gid": str(gid),
        "token": f"abcdef{gid}",
        "provider": provider,
        "title": f"Gallery {gid}",
        "posted": 1700000000,
        "tags": ["language:english"],
        "link": gallery_url(gid),
        "url": f"{SOURCE_URL}gallery/{gid - 1000}/",
        "thumbnail": "",
        "thumbnail_url": "",
        "status": status,
        "archives": [{"link": f"{SOURCE_URL}archive/{gid - 1000}/download/", "source": "web", "reason": ""}],
    }


def gsp_page(*galleries: dict, number: int = 1, num_pages: int = 1) -> MagicMock:
    response = MagicMock()
    response.json.return_value = {
        "galleries": list(galleries),
        "has_previous": number > 1,
        "has_next": number < num_pages,
        "num_pages": num_pages,
        "count": len(galleries) * num_pages,
        "number": number,
    }
    return response


class ChaikaMetadataSyncParserTests(TestCase):

    def setUp(self):
        self.parser = ChaikaParser(Settings(load_from_disk=True))
        self.parser.own_settings.url = SOURCE_URL
        self.parser.own_settings.stop_page_number = None
        self.parser.own_settings.metadata_only = False
        self.parser.own_settings.keep_source_status = False
        self.parser.settings.add_as_deleted = False
        downloaders_patch = patch.object(self.parser, "pass_gallery_data_to_downloaders")
        self.pass_to_downloaders = downloaders_patch.start()
        self.addCleanup(downloaders_patch.stop)

    def crawl(self, *pages: MagicMock, url: str = GSP_URL) -> MagicMock:
        with patch.object(self.parser, "web_request_function", side_effect=list(pages)) as request:
            self.parser.crawl_urls([url])
        return request

    def requested_pages(self, request: MagicMock) -> list[str]:
        return [urllib.parse.parse_qs(urllib.parse.urlparse(c.args[0]).query)["page"][0] for c in request.call_args_list]

    def test_paginated_search_reads_every_page(self):
        request = self.crawl(
            gsp_page(api_gallery(2001), number=1, num_pages=2),
            gsp_page(api_gallery(2002), number=2, num_pages=2),
        )
        self.assertEqual(self.requested_pages(request), ["1", "2"])
        self.assertTrue(all("include_deleted=1" in c.args[0] for c in request.call_args_list))
        galleries = Gallery.objects.filter(provider="panda").order_by("gid")
        self.assertEqual([(g.gid, g.get_link()) for g in galleries], [("2001", gallery_url(2001)), ("2002", gallery_url(2002))])
        self.assertEqual(self.pass_to_downloaders.call_count, 2)

    def test_paginated_search_starts_at_the_page_in_the_url(self):
        request = self.crawl(gsp_page(api_gallery(2003), number=3, num_pages=3), url=GSP_URL + "&page=3")
        self.assertEqual(self.requested_pages(request), ["3"])

    def test_paginated_search_stop_page(self):
        self.parser.own_settings.stop_page_number = 1
        request = self.crawl(gsp_page(api_gallery(2001), number=1, num_pages=5))
        self.assertEqual(request.call_count, 1)

    def test_paginated_search_no_response(self):
        self.crawl(None)
        self.assertFalse(Gallery.objects.exists())

    def test_metadata_only_creates_galleries_without_their_archives(self):
        self.parser.own_settings.metadata_only = True
        self.crawl(gsp_page(api_gallery(2001)))
        self.assertTrue(Gallery.objects.filter(gid="2001", provider="panda").exists())
        self.pass_to_downloaders.assert_not_called()

    def test_galleries_are_created_as_normal_by_default(self):
        self.parser.own_settings.metadata_only = True
        self.crawl(gsp_page(api_gallery(2001, status=Gallery.StatusChoices.DELETED)))
        self.assertEqual(Gallery.objects.get(gid="2001").status, Gallery.StatusChoices.NORMAL)

    def test_deleted_galleries_are_copied_as_deleted_without_their_archives(self):
        self.parser.own_settings.keep_source_status = True
        self.crawl(gsp_page(api_gallery(2001, status=Gallery.StatusChoices.DELETED), api_gallery(2002)))
        self.assertEqual(Gallery.objects.get(gid="2001").status, Gallery.StatusChoices.DELETED)
        self.assertEqual(Gallery.objects.get(gid="2002").status, Gallery.StatusChoices.NORMAL)
        self.assertEqual(self.pass_to_downloaders.call_count, 1)
        self.assertEqual(self.pass_to_downloaders.call_args.args[0][0].gid, "2002")

    def test_a_gallery_of_another_provider_with_the_same_gid_doesnt_hide_it(self):
        Gallery.objects.create(gid="2001", provider="nhentai", title="Same gid")
        self.parser.own_settings.metadata_only = True
        self.crawl(gsp_page(api_gallery(2001)))
        self.assertTrue(Gallery.objects.filter(gid="2001", provider="panda").exists())

    def test_galleries_already_in_the_database_are_skipped(self):
        Gallery.objects.create(gid="2001", provider="panda", title="Already here")
        self.crawl(gsp_page(api_gallery(2001), api_gallery(2002)))
        self.assertEqual(Gallery.objects.get(gid="2001", provider="panda").title, "Already here")
        self.assertEqual(self.pass_to_downloaders.call_count, 1)
        self.assertEqual(self.pass_to_downloaders.call_args.args[0][0].gid, "2002")

    def test_metadata_update_keeps_the_local_status(self):
        response = MagicMock()
        response.json.return_value = api_gallery(2001, status=Gallery.StatusChoices.NORMAL)
        with patch.object(self.parser, "web_request_function", return_value=response):
            galleries = self.parser.fetch_gallery_data_for_update([f"{SOURCE_URL}gallery/1001/"])
        self.assertEqual(len(galleries), 1)
        self.assertIsNone(galleries[0].status)


class GallerySearchIncludeDeletedApiTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="sync_user", password="pass")
        Gallery.objects.create(gid="3001", provider="panda", title="Sync Normal", public=True)
        Gallery.objects.create(
            gid="3002", provider="panda", title="Sync Deleted", public=True, status=Gallery.StatusChoices.DELETED
        )
        Gallery.objects.create(
            gid="3003", provider="panda", title="Sync Denied", public=True, status=Gallery.StatusChoices.DENIED
        )

    def setUp(self):
        self.auth_client = Client()
        self.auth_client.force_login(self.user)

    def gsp(self, client: Client, **params):
        return client.get(reverse("viewer:api"), {"gsp": "", "title": "Sync", "sort": "gid", **params})

    def test_default_returns_normal_galleries_only(self):
        data = self.gsp(self.auth_client).json()
        self.assertEqual([(g["gid"], g["status"]) for g in data["galleries"]], [("3001", Gallery.StatusChoices.NORMAL)])

    def test_include_deleted_returns_deleted_galleries_with_their_status(self):
        data = self.gsp(self.auth_client, include_deleted="1").json()
        self.assertEqual(
            sorted((g["gid"], g["status"]) for g in data["galleries"]),
            [("3001", Gallery.StatusChoices.NORMAL), ("3002", Gallery.StatusChoices.DELETED)],
        )

    def test_include_deleted_on_unpaginated_search(self):
        response = self.auth_client.get(reverse("viewer:api"), {"gs": "", "title": "Sync", "include_deleted": "1"})
        self.assertEqual(sorted(g["gid"] for g in response.json()), ["3001", "3002"])

    def test_include_deleted_requires_authentication(self):
        response = self.gsp(Client(), include_deleted="1")
        self.assertEqual(response.status_code, 401)
        response = Client().get(reverse("viewer:api"), {"gs": "", "title": "Sync", "include_deleted": "1"})
        self.assertEqual(response.status_code, 401)

    def test_anonymous_responses_dont_include_the_status(self):
        data = self.gsp(Client()).json()
        self.assertEqual([g["gid"] for g in data["galleries"]], ["3001"])
        self.assertNotIn("status", data["galleries"][0])

    def test_gallery_details_include_the_status_when_authenticated(self):
        deleted = Gallery.objects.get(gid="3002")
        data = self.auth_client.get(reverse("viewer:api"), {"gd": deleted.pk}).json()
        self.assertEqual(data["status"], Gallery.StatusChoices.DELETED)
        self.assertNotIn("status", Client().get(reverse("viewer:api"), {"gd": deleted.pk}).json())
