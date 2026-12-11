"""Tests for typed WebCrawlRequest / FolderCrawlRequest dataclasses, WorkerRunner dispatch, and CLI management commands."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from core.base.crawl_requests import ArgumentParserError, FolderCrawlRequest, WebCrawlRequest
from core.base.setup import Settings
from core.local.foldercrawler import FolderCrawler
from core.web.crawler import WebCrawler
from viewer.models import Gallery
from viewer.tests.support import make_runner
from workers import client
from workers.serialization import deserialize_settings_options


class CrawlRequestSerializationTests(SimpleTestCase):
    def test_web_crawl_request_payload_round_trip(self):
        req = WebCrawlRequest(
            urls=["https://example.com/g/1/a", "https://example.com/g/2/b"],
            retry_failed=True,
            retry_failed_provider="panda",
            wanted_only=True,
            include_providers=["panda", "chaika"],
            exclude_providers=["fakku"],
            preselect_wanted_matches=[("123", 42), ("456", 99)],
            restrict_wanted_gallery_ids=[7, 8, 9],
            queue_archive_downloads=False,
            dispatch_gallery_creation=True,
            ignore_global_filters=True,
            stop_nested=True,
            link_child="111",
            link_newer="222",
            capture_links_only=True,
            reason="batch",
            details="notes",
        )
        payload = req.to_payload()
        self.assertNotIn("urls", payload)
        restored = WebCrawlRequest.from_payload(payload, urls=req.urls)
        self.assertEqual(restored, req)

    def test_web_crawl_request_cli_fixes_retry_failed_and_repeated_rwg(self):
        req_all = WebCrawlRequest.from_argv(["--retry-failed"])
        self.assertTrue(req_all.retry_failed)
        self.assertIsNone(req_all.retry_failed_provider)

        req_prov = WebCrawlRequest.from_argv(["--retry-failed", "panda"])
        self.assertTrue(req_prov.retry_failed)
        self.assertEqual(req_prov.retry_failed_provider, "panda")

        # Repeated --restrict-wanted-galleries accumulates all IDs instead of overwriting
        req_rwg = WebCrawlRequest.from_argv(
            ["https://example.com/feed", "-wanted", "--restrict-wanted-galleries", "10", "--restrict-wanted-galleries", "20"]
        )
        self.assertEqual(req_rwg.urls, ["https://example.com/feed"])
        self.assertTrue(req_rwg.wanted_only)
        self.assertEqual(req_rwg.restrict_wanted_gallery_ids, [10, 20])

        with self.assertRaises(ArgumentParserError):
            WebCrawlRequest.from_argv(["--definitely-not-a-real-flag"])

    def test_folder_crawl_request_payload_and_cli_round_trip(self):
        req = FolderCrawlRequest.from_argv(["-rtt", "rename", "incoming/a.zip", "incoming/b.zip"])
        self.assertTrue(req.rename_to_title)
        self.assertTrue(req.rename_to_title_apply)
        self.assertEqual(req.folders, ["incoming/a.zip", "incoming/b.zip"])

        req_dry = FolderCrawlRequest.from_argv(["-aftt", "display"])
        self.assertTrue(req_dry.all_filenames_to_title)
        self.assertFalse(req_dry.all_filenames_to_title_apply)

        req_apply = FolderCrawlRequest.from_argv(["-aftt", "rename"])
        self.assertTrue(req_apply.all_filenames_to_title)
        self.assertTrue(req_apply.all_filenames_to_title_apply)

        restored = FolderCrawlRequest.from_payload(req.to_payload(), folders=req.folders)
        self.assertEqual(restored, req)

    def test_deserialize_declarative_settings_overrides(self):
        base = Settings(load_from_disk=False)
        base.downloaders = {"panda_archive": 1, "panda_info": 2, "chaika_info": 3}

        resolved = deserialize_settings_options(
            base,
            {
                "add_as_deleted": True,
                "providers": {"panda": {"auto_process_parent": True}},
                "crawl_request": {"wanted_only": True},
            },
        )
        self.assertTrue(resolved.add_as_deleted)
        self.assertTrue(resolved.stop_nested)
        self.assertEqual(resolved.downloaders["panda_archive"], -1)
        self.assertEqual(resolved.downloaders["panda_info"], 1)
        self.assertFalse(hasattr(resolved, "crawl_request"))
        # Base settings remain untouched
        self.assertFalse(base.add_as_deleted)
        self.assertEqual(base.downloaders["panda_archive"], 1)


class CrawlRequestExecutionTests(TestCase):
    def test_enqueue_and_execute_typed_web_and_folder_requests(self):
        web_req = WebCrawlRequest(
            urls=["https://example.com/g/1/abc"],
            wanted_only=True,
            restrict_wanted_gallery_ids=[5, 6],
            ignore_global_filters=True,
        )
        web_task = client.enqueue_web_crawler(web_req, override_options={"silent_processing": True})
        self.assertEqual(web_task.args, ["https://example.com/g/1/abc"])
        self.assertEqual(web_task.options["crawl_request"]["restrict_wanted_gallery_ids"], [5, 6])
        self.assertEqual(web_task.wanted, ["5", "6"])

        runner = make_runner()
        claimed = runner.claim_next_job()
        self.assertIsNotNone(claimed)
        with patch("core.web.crawler.WebCrawler.start_crawling") as mock_web:
            runner.execute_job(claimed)
            mock_web.assert_called_once()
            received_req = mock_web.call_args.args[0]
            self.assertIsInstance(received_req, WebCrawlRequest)
            self.assertEqual(received_req, web_req)

        folder_req = FolderCrawlRequest(folders=["incoming"], force_rematch=True, match_mode="offline")
        folder_task = client.enqueue_folder_crawler(folder_req)
        self.assertEqual(folder_task.args, ["incoming"])
        self.assertEqual(folder_task.options["crawl_request"]["match_mode"], "offline")

        claimed_folder = runner.claim_next_job()
        self.assertIsNotNone(claimed_folder)
        with patch("core.local.foldercrawler.FolderCrawler.start_crawling", return_value={"mode": "match"}) as mock_folder:
            runner.execute_job(claimed_folder)
            mock_folder.assert_called_once()
            received_folder = mock_folder.call_args.args[0]
            self.assertIsInstance(received_folder, FolderCrawlRequest)
            self.assertEqual(received_folder, folder_req)

    def test_legacy_argv_task_still_executes_in_worker(self):
        legacy_task = client.enqueue(args=["https://example.com/g/9/xyz", "--wanted-only"], task_type="web_crawler")
        self.assertNotIn("crawl_request", legacy_task.options)

        runner = make_runner()
        claimed = runner.claim_next_job()
        self.assertIsNotNone(claimed)
        with patch("core.web.crawler.WebCrawler.crawl") as mock_crawl:
            runner.execute_job(claimed)
            mock_crawl.assert_called_once()
            received_req = mock_crawl.call_args.args[0]
            self.assertIsInstance(received_req, WebCrawlRequest)
            self.assertEqual(received_req.urls, ["https://example.com/g/9/xyz"])
            self.assertTrue(received_req.wanted_only)

    def test_retry_failed_without_provider_queries_all_failed_galleries(self):
        Gallery.objects.create(gid="f1", provider="panda", dl_type="failed", token="aaa")
        Gallery.objects.create(gid="f2", provider="chaika", dl_type="failed")
        crawler_settings = Settings(load_from_disk=False)
        crawler = WebCrawler(crawler_settings)

        mock_parser = MagicMock()
        mock_parser.name = "panda"
        mock_parser.supports_link_capture = False
        mock_parser.provider_ban = None
        mock_parser.filter_accepted_urls.side_effect = lambda urls: list(urls)

        with patch.object(crawler_settings.provider_context, "get_parsers", return_value=[mock_parser]):
            crawler.crawl(WebCrawlRequest(retry_failed=True))

        mock_parser.crawl_urls_caller.assert_called_once()
        # Original settings must not be mutated in place
        self.assertFalse(crawler_settings.retry_failed)

    def test_management_commands_delegate_to_crawlers(self):
        with patch.object(WebCrawler, "crawl") as mock_web_crawl:
            call_command("web_crawler", "https://example.com/g/1/a", "--wanted-only", "--ignore-global-filters")
            mock_web_crawl.assert_called_once()
            req = mock_web_crawl.call_args.args[0]
            self.assertIsInstance(req, WebCrawlRequest)
            self.assertEqual(req.urls, ["https://example.com/g/1/a"])
            self.assertTrue(req.wanted_only)
            self.assertTrue(req.ignore_global_filters)

        with patch.object(FolderCrawler, "crawl") as mock_folder_crawl:
            call_command("folder_crawler", "incoming", "--force-rematch", "--match-mode", "offline")
            mock_folder_crawl.assert_called_once()
            freq = mock_folder_crawl.call_args.args[0]
            self.assertIsInstance(freq, FolderCrawlRequest)
            self.assertEqual(freq.folders, ["incoming"])
            self.assertTrue(freq.force_rematch)
            self.assertEqual(freq.match_mode, "offline")
