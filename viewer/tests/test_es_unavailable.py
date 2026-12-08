"""The Elasticsearch pages and endpoints while Elasticsearch is down: they answer with a "search unavailable" error
(a 503, not a server error) and never fall back to searching the database."""

import contextlib
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import elasticsearch
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from elasticsearch.dsl import Q, Search

from viewer.services.content_search import ContentSearchService
from viewer.services.es_availability import SEARCH_UNAVAILABLE_MESSAGE
from viewer.views import elasticsearch as es_views


def down_client() -> elasticsearch.Elasticsearch:
    # Nothing listens on the discard port: every request is a real ConnectionError.
    return elasticsearch.Elasticsearch("http://127.0.0.1:9", request_timeout=1, max_retries=0)


@contextlib.contextmanager
def elasticsearch_down() -> Iterator[CaptureQueriesContext]:
    client = down_client()
    with contextlib.ExitStack() as stack:
        stack.enter_context(override_settings(ES_ENABLED=True, ES_CLIENT=client))
        stack.enter_context(patch.object(es_views, "es_client", client))
        # The module only imports these when it starts with a client.
        stack.enter_context(patch.object(es_views, "elasticsearch", elasticsearch, create=True))
        stack.enter_context(patch.object(es_views, "Search", Search, create=True))
        stack.enter_context(patch.object(es_views, "Q", Q, create=True))
        yield stack.enter_context(CaptureQueriesContext(connection))


def searched_tables(queries: CaptureQueriesContext) -> list[str]:
    return [
        q["sql"] for q in queries.captured_queries if '"viewer_archive"' in q["sql"] or '"viewer_gallery"' in q["sql"]
    ]


@override_settings(COMPRESS_ENABLED=False, COMPRESS_OFFLINE=False)
class ElasticsearchDownTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = User.objects.create_user("es_down_user", password="password")

    def test_search_pages_show_the_error_without_searching_the_database(self) -> None:
        for url_name in ("viewer:es-index-view", "viewer:es-gallery-index-view"):
            with (
                self.subTest(url_name),
                elasticsearch_down() as queries,
                self.assertLogs("viewer.views.elasticsearch", "WARNING"),
                self.assertLogs("django.request", "ERROR"),
            ):
                response = self.client.get(reverse(url_name), {"q": "title:alpha", "sort": "size"})
            self.assertEqual(response.status_code, 503)
            self.assertContains(response, escape(SEARCH_UNAVAILABLE_MESSAGE), status_code=503)
            # The search form keeps the query to try again.
            self.assertContains(response, 'value="title:alpha"', status_code=503)
            self.assertEqual(searched_tables(queries), [])

    def test_gallery_metadata_recall_queues_nothing(self) -> None:
        self.user.user_permissions.add(
            *Permission.objects.filter(codename="update_metadata", content_type__app_label="viewer")
        )
        self.client.force_login(self.user)
        with (
            elasticsearch_down(),
            self.assertLogs("viewer.views.elasticsearch", "WARNING"),
            self.assertLogs("django.request", "ERROR"),
            patch.object(es_views, "galleries_update_metadata") as update,
        ):
            response = self.client.post(reverse("viewer:es-gallery-index-view") + "?q=alpha", {"recall_api": "1"})
        self.assertEqual(response.status_code, 503)
        self.assertContains(response, escape(SEARCH_UNAVAILABLE_MESSAGE), status_code=503)
        self.assertNotContains(response, "No galleries updated.", status_code=503)
        update.assert_not_called()

    def test_json_endpoints_answer_a_503_error(self) -> None:
        requests: list[tuple[str, dict[str, str | list[str]]]] = [
            ("viewer:es-suggest-view", {"q": "alpha"}),
            ("viewer:es-title-pk-suggest", {"q": "1"}),
            ("viewer:es-archive-simple", {"q": "1"}),
            ("viewer:es-archives-simple", {"q": ["1", "2"]}),
            ("viewer:es-autocomplete-view", {"q": "alpha"}),
            ("viewer:es-title-text-suggest-view", {"q": "alpha"}),
            ("viewer:es-archive-json", {"q": "alpha"}),
            ("viewer:es-gallery-json", {"q": "alpha"}),
        ]
        for url_name, params in requests:
            with (
                self.subTest(url_name),
                elasticsearch_down() as queries,
                self.assertLogs("viewer.views.elasticsearch", "WARNING"),
                self.assertLogs("django.request", "ERROR"),
            ):
                response = self.client.get(reverse(url_name), params)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {"error": "search_unavailable", "message": SEARCH_UNAVAILABLE_MESSAGE})
            self.assertEqual(searched_tables(queries), [])

    @override_settings(ES_CONTENT_ENABLED=True)
    def test_content_search_says_it_is_unavailable(self) -> None:
        self.client.force_login(self.user)
        with elasticsearch_down(), self.assertLogs("viewer.views.content_search", "WARNING") as logs:
            searched = self.client.get(reverse("viewer:content-search"), {"q": "hello"})
            landing = self.client.get(reverse("viewer:content-search"))
        for response in (searched, landing):
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Content search is unavailable right now")
        self.assertEqual({record.levelname for record in logs.records}, {"WARNING"})

    @override_settings(ES_CONTENT_ENABLED=True)
    def test_content_search_still_reports_other_failures(self) -> None:
        self.client.force_login(self.user)
        refused = elasticsearch.BadRequestError("parsing_exception", meta=MagicMock(status=400), body={})
        with (
            elasticsearch_down(),
            patch.object(ContentSearchService, "search", side_effect=refused),
            self.assertLogs("viewer.views.content_search", "ERROR"),
        ):
            response = self.client.get(reverse("viewer:content-search"), {"q": "hello"})
        self.assertContains(response, "The search failed")
        self.assertNotContains(response, "Content search is unavailable right now")
