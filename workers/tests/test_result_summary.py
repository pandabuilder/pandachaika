# -*- coding: utf-8 -*-
"""TaskQueue.result summaries (workers.result_summary) and the results the runner saves for each task type."""
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from viewer.models import Archive
from viewer.tests.support import make_runner
from workers.models import TaskQueue
from workers.result_summary import FAILED, OK, PARTIAL, summarize_result, summarize_task

User = get_user_model()


class SummarizeResultTests(SimpleTestCase):
    def test_counts_leave_out_zeros_and_flag_partial_failures(self):
        summary = summarize_result(
            "gallery_updater", {"requested": 4, "unsupported": ["x"], "fetched": 3, "updated": 3, "failed": 1}
        )
        assert summary is not None
        self.assertEqual(summary.text, "3 updated, 1 failed, 1 unsupported")
        self.assertEqual(summary.level, PARTIAL)
        self.assertEqual(summary.context, "warning")

    def test_nothing_done_and_something_failed_is_a_soft_failure(self):
        summary = summarize_result("extract_worker", {"extracted": 0, "skipped": 0, "failed": 2})
        assert summary is not None
        self.assertEqual(summary.text, "0 extracted, 2 failed")
        self.assertEqual(summary.level, FAILED)
        self.assertTrue(summary.needs_attention)

    def test_all_ok(self):
        summary = summarize_result("reduce_worker", {"reduced": 3, "skipped": 1, "failed": 0})
        assert summary is not None
        self.assertEqual(summary.text, "3 reduced, 1 skipped")
        self.assertEqual(summary.level, OK)
        self.assertFalse(summary.needs_attention)

    def test_task_type_aliases_use_the_same_formatter(self):
        summary = summarize_result("extract_archives", {"extracted": 1, "skipped": 0, "failed": 0})
        assert summary is not None
        self.assertEqual(summary.text, "1 extracted")

    def test_web_crawler_flags_all_links_failed(self):
        result = {
            "links": 3,
            "providers": ["panda"],
            "checked": 3,
            "new": 3,
            "existing": 0,
            "evaluated": 3,
            "accepted": 0,
            "banned": 0,
            "errors": 3,
            "wanted_matched": 0,
            "to_download": 0,
        }
        summary = summarize_result("web_crawler", result)
        assert summary is not None
        self.assertEqual(summary.level, FAILED)
        self.assertIn("all links failed", summary.text)

        result.update(errors=1, accepted=2, to_download=2)
        summary = summarize_result("webcrawler", result)
        assert summary is not None
        self.assertEqual(summary.text, "3 links: 3 new, 2 to download, 1 errors")
        self.assertEqual(summary.level, PARTIAL)

    def test_clone_and_split(self):
        ok = summarize_result("split_archive_worker", {"archive_id": 1, "new_archive_ids": [5, 6], "failed": 0})
        assert ok is not None
        self.assertEqual((ok.text, ok.level), ("split into #5, #6", OK))
        failed = summarize_result("clone_archive_worker", {"archive_id": 1, "new_archive_ids": [], "failed": 1, "error": "no images"})
        assert failed is not None
        self.assertEqual((failed.text, failed.level), ("cloned failed: no images", FAILED))

    def test_cold_storage(self):
        moved = summarize_result("cold_storage_offload_worker", {"archive_id": 1, "transferred": 1, "skipped": 0, "size": 3 * 1024 * 1024, "message": ""})
        assert moved is not None
        self.assertEqual(moved.text, "offloaded (3.0 MB)")
        skipped = summarize_result("cold_storage_restore_worker", {"archive_id": 1, "transferred": 0, "skipped": 1, "size": 0, "message": "not offloaded"})
        assert skipped is not None
        self.assertEqual(skipped.text, "skipped: not offloaded")

    def test_file_check_findings_are_partial(self):
        summary = summarize_result(
            "archive_file_check",
            {"check_id": 1, "status": "completed", "total": 3, "checked": 3, "ok": 2, "missing": 1, "size_mismatch": 0, "crc32_mismatch": 0, "errors": 0, "no_crc32": 0},
        )
        assert summary is not None
        self.assertEqual(summary.text, "3 checked, 2 ok, 1 missing")
        self.assertEqual(summary.level, PARTIAL)

    def test_send_email_nothing_sent_is_a_soft_failure(self):
        summary = summarize_result("send_email_worker", {"attempted": 2, "sent": 0})
        assert summary is not None
        self.assertEqual((summary.text, summary.level), ("0/2 emails sent", FAILED))

    def test_unknown_task_type_uses_its_counters(self):
        summary = summarize_result("something_new", {"done": 2, "failed": 1, "note": "x", "archive_id": 7})
        assert summary is not None
        self.assertEqual(summary.text, "2 done, 1 failed")
        self.assertEqual(summary.level, PARTIAL)

    def test_no_result_or_nothing_to_count(self):
        self.assertIsNone(summarize_result("extract_worker", None))
        self.assertIsNone(summarize_result("extract_worker", {}))
        self.assertIsNone(summarize_result("something_new", {"note": "x"}))

    def test_unexpected_shape_falls_back_instead_of_raising(self):
        summary = summarize_result("auto_wanted_worker", {"sources": "oops", "created": 2, "mentions": 0})
        assert summary is not None
        self.assertIn("2 created", summary.text)

    def test_only_completed_tasks_are_summarized(self):
        result = {"extracted": 1, "skipped": 0, "failed": 0}
        self.assertIsNotNone(summarize_task(SimpleNamespace(status="completed", task_type="extract_worker", result=result)))
        self.assertIsNone(summarize_task(SimpleNamespace(status="processing", task_type="extract_worker", result=result)))


class RunnerSavesResultsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="result_user", password="password123")

    def setUp(self):
        self.runner = make_runner()

    def run_task(self, **fields) -> TaskQueue:
        task = TaskQueue.objects.create(**fields)
        claimed = self.runner.claim_next_job()
        assert claimed is not None and claimed.pk == task.pk
        self.runner.execute_job(claimed)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.error_message)
        return task

    def test_extract_worker_counts_extracted_skipped_and_failed(self):
        done = Archive.objects.create(title="already", user=self.user, extracted=True, crc32="1")
        ok = Archive.objects.create(title="ok", user=self.user, extracted=False, crc32="2")
        bad = Archive.objects.create(title="bad", user=self.user, extracted=False, crc32="3")

        def fake_extract(archive_self, resized=False):
            return archive_self.pk == ok.pk

        with patch.object(Archive, "extract", fake_extract):
            task = self.run_task(task_type="extract_worker", args=[done.pk, ok.pk, bad.pk], user=self.user)
        self.assertEqual(task.result, {"extracted": 1, "skipped": 1, "failed": 1})

    def test_publish_worker_counts_binned_and_already_public(self):
        public = Archive.objects.create(title="public", user=self.user, public=True, crc32="1")
        binned = Archive.objects.create(title="binned", user=self.user, public=False, binned=True, crc32="2")
        task = self.run_task(task_type="publish_worker", args=[public.pk, binned.pk], user=self.user)
        self.assertEqual(task.result, {"published": 0, "already_public": 1, "skipped": 1, "failed": 0})

    def test_folder_crawler_saves_the_crawler_summary(self):
        summary = {"mode": "match", "files": 2, "matched": 1, "unmatched": 1}
        with patch("core.local.foldercrawler.FolderCrawler.start_crawling", return_value=summary):
            task = self.run_task(task_type="folder_crawler", args=["folder"])
        self.assertEqual(task.result, summary)

    def test_web_crawler_saves_totals_of_the_collector(self):
        class FakeCrawler:
            def __init__(self, settings):
                self.settings = settings

            def start_crawling(self, args):
                collector = self.settings.crawl_batch_collector
                collector.record_db_check("panda", total=2, existing=1, discarded=1)
                collector.record_metadata_check("panda", total_evaluated=1, accepted=0, errors=1)

        with patch("workers.runner.WebCrawler", FakeCrawler):
            task = self.run_task(task_type="web_crawler", args=["https://a.test/g/1", "https://a.test/g/2", "-f"])
        assert task.result is not None
        self.assertEqual(task.result["links"], 2)
        self.assertEqual(task.result["providers"], ["panda"])
        self.assertEqual((task.result["checked"], task.result["new"], task.result["existing"]), (2, 1, 1))
        self.assertEqual((task.result["evaluated"], task.result["errors"]), (1, 1))
        summary = summarize_task(task)
        assert summary is not None
        self.assertEqual(summary.level, FAILED)
        # The per-provider breakdown is still where split batches aggregate it.
        self.assertIn("panda", task.options["crawl_batch_stats"]["providers"])

    def test_cold_storage_saves_the_transfer(self):
        from viewer.services.cold_storage import TransferResult

        archive = Archive.objects.create(title="cold", user=self.user, crc32="1")
        transfer = TransferResult(archive_id=archive.pk, old_name="a.zip", new_name="b.zip", size=10)
        with patch("viewer.services.cold_storage.run_transfer_task", return_value=transfer):
            task = self.run_task(task_type="cold_storage_offload_worker", args=[archive.pk])
        self.assertEqual(
            task.result, {"archive_id": archive.pk, "transferred": 1, "skipped": 0, "size": 10, "message": ""}
        )

    def test_handler_returning_something_else_than_a_dict_saves_no_result(self):
        with patch("core.local.foldercrawler.FolderCrawler.start_crawling", return_value=None):
            task = self.run_task(task_type="folder_crawler", args=["folder"])
        self.assertIsNone(task.result)
