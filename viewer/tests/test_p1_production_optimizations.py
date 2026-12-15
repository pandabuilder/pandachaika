import argparse
from collections import defaultdict
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.db import connection
from django.http import HttpResponse, StreamingHttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from core.base.parsers import BaseParser
from core.base.setup import Settings
from core.base.types import GalleryData
from viewer.middleware import HeadNoBodyMiddleware
from viewer.models import Archive, FoundGallery, Gallery, Tag, WantedGallery
from viewer.services.content_index import ContentIndexService
from viewer.services.elasticsearch_index import ElasticsearchIndexService
from viewer.tests.factories import GalleryFactory
from viewer.tests.support import make_user


class ApiGallerySearchBoundsAndDeferTests(TestCase):
    user: User
    galleries: list[Gallery]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("p1_api_user")
        cls.galleries = [
            GalleryFactory.create(
                gid=f"p1-gid-{i}",
                provider="panda",
                title=f"Sample Gallery {i}",
                public=True,
                status=Gallery.StatusChoices.NORMAL,
                comment="secret comment",
                provider_metadata='{"big": "blob"}',
                extra_provider_data={"k": "v"},
            )
            for i in range(4)
        ]

    def test_anonymous_unpaginated_gallery_endpoints_are_capped_and_defer_heavy_columns(self) -> None:
        client = Client()
        with patch("viewer.views.api.handlers.get.MAX_ANON_UNPAGINATED_GALLERIES", 2):
            for key in ("g", "gc", "gs", "match"):
                with CaptureQueriesContext(connection) as ctx:
                    resp = client.get("/api/v1/", {key: "60763"})
                self.assertEqual(resp.status_code, 200, f"Unexpected status for {key}")
                payload = resp.json()
                self.assertEqual(len(payload), 2, f"Expected anonymous cap of 2 for {key}")

                gallery_sqls = [q["sql"] for q in ctx if '"viewer_gallery"' in q["sql"]]
                # Must be exactly 1 query against viewer_gallery (no N+1 deferred column loads).
                self.assertEqual(len(gallery_sqls), 1, f"Expected 1 gallery query for {key}, got: {gallery_sqls}")
                sql = gallery_sqls[0]
                self.assertNotIn('"provider_metadata"', sql)
                self.assertNotIn('"extra_provider_data"', sql)
                if key in ("g", "gc"):
                    self.assertNotIn('"comment"', sql)

    def test_authenticated_unpaginated_gallery_endpoints_are_not_capped(self) -> None:
        client = Client()
        client.force_login(self.user)
        with patch("viewer.views.api.handlers.get.MAX_ANON_UNPAGINATED_GALLERIES", 2):
            for key in ("g", "gc", "gs"):
                resp = client.get("/api/v1/", {key: ""})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(len(resp.json()), 4)

    def test_gsp_defers_heavy_gallery_columns_without_n_plus_one(self) -> None:
        client = Client()
        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/", {"gsp": "", "title": "Sample"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 4)
        select_sqls = [
            q["sql"]
            for q in ctx
            if '"viewer_gallery"' in q["sql"] and "COUNT(*)" not in q["sql"]
        ]
        self.assertEqual(len(select_sqls), 1)
        self.assertNotIn('"provider_metadata"', select_sqls[0])
        self.assertNotIn('"extra_provider_data"', select_sqls[0])


class CompareWantedFiltersOptimizationTests(TestCase):
    wanted: WantedGallery
    existing_normal: Gallery
    existing_submitted: Gallery

    @classmethod
    def setUpTestData(cls) -> None:
        cls.wanted = WantedGallery.objects.create(
            title="Wanted Match Rule",
            search_title="Matchable",
            should_search=True,
            found=False,
            keep_searching=True,
        )
        cls.existing_normal = GalleryFactory.create(
            gid="norm-1",
            provider="panda",
            title="Matchable Normal",
            origin=Gallery.OriginChoices.ORIGIN_NORMAL,
        )
        FoundGallery.objects.create(wanted_gallery=cls.wanted, gallery=cls.existing_normal)

        cls.existing_submitted = GalleryFactory.create(
            gid="sub-1",
            provider="panda",
            title="Matchable Submitted",
            origin=Gallery.OriginChoices.ORIGIN_SUBMITTED,
            status=Gallery.StatusChoices.NORMAL,
        )
        FoundGallery.objects.create(wanted_gallery=cls.wanted, gallery=cls.existing_submitted)

    def _make_parser(self) -> BaseParser:
        cfg = Settings(load_from_disk=False)
        cfg.silent_processing = True
        parser: BaseParser = BaseParser(cfg)
        parser.name = "panda"
        return parser

    def test_skips_foundgallery_query_when_no_wanted_filters_match(self) -> None:
        parser = self._make_parser()
        gd = GalleryData(gid="unmatched-1", provider="panda", title="Completely Different", tags=[])
        wanted_lists: dict[str, list[WantedGallery]] = defaultdict(list)

        with CaptureQueriesContext(connection) as ctx:
            parser.compare_gallery_with_wanted_filters(gd, "https://example/1", WantedGallery.objects.all(), wanted_lists)

        self.assertEqual(wanted_lists["unmatched-1"], [])
        found_queries = [q["sql"] for q in ctx if '"viewer_foundgallery"' in q["sql"]]
        self.assertEqual(found_queries, [])

    def test_standalone_foundgallery_query_uses_materialized_ids_without_nested_wanted_subquery(self) -> None:
        parser = self._make_parser()
        gd = GalleryData(gid="norm-1", provider="panda", title="Matchable Normal", tags=[])
        wanted_lists: dict[str, list[WantedGallery]] = defaultdict(list)

        with CaptureQueriesContext(connection) as ctx:
            parser.compare_gallery_with_wanted_filters(gd, "https://example/norm-1", WantedGallery.objects.all(), wanted_lists)

        self.assertEqual(wanted_lists["norm-1"], [])
        found_queries = [q["sql"] for q in ctx if '"viewer_foundgallery"' in q["sql"]]
        self.assertEqual(len(found_queries), 1)
        self.assertNotIn('"viewer_wantedgallery"', found_queries[0])
        self.assertNotIn('"provider_metadata"', found_queries[0])

    def test_prefetch_found_galleries_batches_lookup_and_preserves_submitted_behavior(self) -> None:
        parser = self._make_parser()
        gd_norm = GalleryData(gid="norm-1", provider="panda", title="Matchable Normal", tags=[])
        gd_sub = GalleryData(gid="sub-1", provider="panda", title="Matchable Submitted", tags=[])
        gd_new = GalleryData(gid="new-1", provider="panda", title="Matchable Brand New", tags=[])
        wanted_lists: dict[str, list[WantedGallery]] = defaultdict(list)

        with CaptureQueriesContext(connection) as ctx:
            with parser._prefetch_found_galleries(["norm-1", "sub-1", "new-1"]):
                for gd in (gd_norm, gd_sub, gd_new):
                    parser.compare_gallery_with_wanted_filters(
                        gd, f"https://example/{gd.gid}", WantedGallery.objects.all(), wanted_lists
                    )

        found_queries = [q["sql"] for q in ctx if '"viewer_foundgallery"' in q["sql"]]
        self.assertEqual(len(found_queries), 1)
        self.assertEqual(wanted_lists["norm-1"], [])
        self.assertEqual([w.pk for w in wanted_lists["sub-1"]], [self.wanted.pk])
        self.assertEqual([w.pk for w in wanted_lists["new-1"]], [self.wanted.pk])


class IndexAndServerHardeningTests(TestCase):
    def test_tag_trgm_and_archive_public_count_indexes_exist_in_model_and_db(self) -> None:
        tag_idx_names = {idx.name for idx in Tag._meta.indexes}
        self.assertIn("tag_name_trgm_gin", tag_idx_names)
        self.assertIn("tag_scope_trgm_gin", tag_idx_names)

        archive_idx_names = {idx.name for idx in Archive._meta.indexes}
        self.assertIn("archive_public_unbinned_id_idx", archive_idx_names)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE indexname IN (%s, %s, %s)",
                ["tag_name_trgm_gin", "tag_scope_trgm_gin", "archive_public_unbinned_id_idx"],
            )
            present = {row[0] for row in cursor.fetchall()}
        self.assertEqual(present, {"tag_name_trgm_gin", "tag_scope_trgm_gin", "archive_public_unbinned_id_idx"})


class GunicornHeadAndEsReplicasTests(SimpleTestCase):
    def test_head_middleware_strips_body_and_preserves_content_length(self) -> None:
        rf = RequestFactory()
        mw = HeadNoBodyMiddleware(lambda req: HttpResponse(b"hello world"))

        head_resp = mw(rf.head("/"))
        self.assertEqual(head_resp.content, b"")
        self.assertEqual(head_resp["Content-Length"], "11")

        get_resp = mw(rf.get("/"))
        self.assertEqual(get_resp.content, b"hello world")

    def test_head_middleware_closes_streaming_response(self) -> None:
        rf = RequestFactory()
        closed = False

        class _Stream:
            def __iter__(self):
                yield b"chunk"

            def close(self):
                nonlocal closed
                closed = True

        mw = HeadNoBodyMiddleware(lambda req: StreamingHttpResponse(_Stream()))
        resp = mw(rf.head("/stream"))
        self.assertTrue(closed)
        self.assertEqual(list(resp.streaming_content), [])

    def test_run_gunicorn_sets_keepalive_option(self) -> None:
        from server import run_gunicorn

        cfg = Settings(load_from_disk=False)
        self.assertEqual(cfg.webserver.keepalive, 65)
        cfg.webserver.keepalive = 70

        args = argparse.Namespace(
            port=None,
            socket_file=None,
            socket_queue_size=None,
            workers=None,
            threads=None,
            timeout=None,
            reload=False,
            pidfile=None,
            daemonize=False,
        )
        with (
            patch("server._prepare_wsgi_app", return_value=MagicMock()),
            patch("server._close_pools_and_connections"),
            patch("server.GunicornApplication") as mock_gapp,
        ):
            run_gunicorn(cfg, args)

        options = mock_gapp.call_args.args[1]
        self.assertEqual(options["keepalive"], 70)

    def test_es_number_of_replicas_applied_when_configured(self) -> None:
        with override_settings(ES_NUMBER_OF_REPLICAS=None):
            s_default = ElasticsearchIndexService.build_index_settings()
            self.assertNotIn("number_of_replicas", s_default["index"])

        with override_settings(ES_NUMBER_OF_REPLICAS=0):
            s_zero = ElasticsearchIndexService.build_index_settings()
            self.assertEqual(s_zero["index"]["number_of_replicas"], 0)

            fake_client = MagicMock()
            fake_client.indices.exists.return_value = False
            created = ContentIndexService.create_index(client=fake_client)
            self.assertTrue(created)
            sent_settings = fake_client.indices.create.call_args.kwargs["settings"]
            self.assertEqual(sent_settings["index"]["number_of_replicas"], 0)
