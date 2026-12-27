# -*- coding: utf-8 -*-

from django.contrib.auth import get_user_model
from django.test import TestCase

from core.base.setup import Settings
from viewer.models import Archive
from workers import client
from workers.models import TaskQueue
from workers.runner import WorkerRunner

User = get_user_model()




class OnDemandWorkerTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="ondemanduser", password="password123")

    def setUp(self):
        self.settings = Settings(load_from_disk=False)
        self.settings.is_worker_process = False  # Simulates web process
        self.runner_settings = Settings(load_from_disk=False)
        self.runner = WorkerRunner(self.runner_settings, enable_schedulers=False)

    def test_completed_task_saves_the_result_its_handler_returned(self):
        from unittest.mock import patch

        task = TaskQueue.objects.create(task_type="database_prune", options={"entity": "event_log", "dry_run": True})
        claimed = self.runner.claim_next_job()
        self.assertEqual(claimed.pk, task.pk)
        summary = {"dry_run": True, "entity": "event_log", "total_deleted": 0, "entities": {}}
        with patch("viewer.services.retention.prune_database", return_value=summary):
            self.runner.execute_job(claimed)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED)
        self.assertEqual(task.result, summary)

    def test_handlers_without_a_dict_result_leave_it_null(self):
        from unittest.mock import patch

        task = TaskQueue.objects.create(task_type="folder_crawler", args=["/test/folder"])
        claimed = self.runner.claim_next_job()
        # A bare mock returns a MagicMock, which isn't a summary.
        with patch("core.local.foldercrawler.FolderCrawler.start_crawling"):
            self.runner.execute_job(claimed)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED)
        self.assertIsNone(task.result)

    def test_folder_crawler_enqueue_and_execution(self):
        from unittest.mock import patch

        task = client.enqueue(
            args=["/test/folder"],
            task_type="folder_crawler",
            override_options=self.settings,
            user=self.user,
            reason="testing folder crawl",
        )

        self.assertEqual(task.status, TaskQueue.Status.PENDING)
        self.assertEqual(task.task_type, "folder_crawler")
        self.assertEqual(task.args, ["/test/folder"])
        self.assertEqual(task.user, self.user)
        self.assertEqual(task.reason, "testing folder crawl")

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, task.pk)
        with patch("core.local.foldercrawler.FolderCrawler.start_crawling") as mock_crawl:
            self.runner.execute_job(claimed)
            mock_crawl.assert_called_once()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)

    def test_web_crawler_enqueue_and_execution(self):
        from unittest.mock import patch

        task = client.enqueue(
            args=["https://example.com/gallery/123"],
            task_type="web_crawler",
            override_options=self.settings,
            user=self.user,
            reason="crawl gallery",
        )

        self.assertEqual(task.status, TaskQueue.Status.PENDING)
        self.assertEqual(task.task_type, "web_crawler")
        self.assertEqual(task.args, ["https://example.com/gallery/123"])
        self.assertEqual(task.user, self.user)
        self.assertEqual(task.reason, "crawl gallery")

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, task.pk)
        with patch("core.web.crawler.WebCrawler.start_crawling") as mock_crawl:
            self.runner.execute_job(claimed)
            mock_crawl.assert_called_once()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)

    def test_archive_worker_fileinfo_enqueue_and_execution(self):
        from unittest.mock import patch
        from core.workers.archive_work import ArchiveWorker

        a1 = Archive.objects.create(title="Archive 1", crc32="11111111", user=self.user)
        a2 = Archive.objects.create(title="Archive 2", crc32="22222222", user=self.user)
        aw = ArchiveWorker(self.settings)

        aw.recalc_all_file_info(archives=[a1, a2], user=self.user)
        task = TaskQueue.objects.latest("pk")
        self.assertEqual(task.status, TaskQueue.Status.PENDING)
        self.assertEqual(task.task_type, "fileinfo_worker")
        self.assertEqual(task.args, [a1.pk, a2.pk])
        self.assertEqual(task.user, self.user)

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, task.pk)
        with patch.object(ArchiveWorker, "recalc_all_file_info") as mock_info:
            self.runner.execute_job(claimed)
            mock_info.assert_called_once()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)

    def test_archive_worker_thumbnails_enqueue_and_execution(self):
        from unittest.mock import patch
        from core.workers.archive_work import ArchiveWorker

        a1 = Archive.objects.create(title="Archive 1", crc32="33333333", user=self.user)
        aw = ArchiveWorker(self.settings)

        aw.regenerate_all_thumbs(archives=[a1], user=self.user)
        task = TaskQueue.objects.latest("pk")
        self.assertEqual(task.status, TaskQueue.Status.PENDING)
        self.assertEqual(task.task_type, "thumbnails_worker")
        self.assertEqual(task.args, [a1.pk])
        self.assertEqual(task.user, self.user)

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, task.pk)
        with patch.object(ArchiveWorker, "regenerate_all_thumbs") as mock_thumbs:
            self.runner.execute_job(claimed)
            mock_thumbs.assert_called_once()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)

    def test_archive_worker_extract_enqueue_and_execution(self):
        from unittest.mock import patch
        from core.workers.archive_work import ArchiveWorker
        from viewer.models import EventLog

        a1 = Archive.objects.create(title="Archive Extract 1", crc32="55555555", extracted=False, user=self.user)
        aw = ArchiveWorker(self.settings)

        aw.extract_archives(archives=[a1], resized=True, user=self.user)
        task = TaskQueue.objects.latest("pk")
        self.assertEqual(task.status, TaskQueue.Status.PENDING)
        self.assertEqual(task.task_type, "extract_worker")
        self.assertEqual(task.args, [a1.pk])
        self.assertEqual(task.options.get("resized"), True)
        self.assertEqual(task.user, self.user)
        self.assertTrue(client.is_archive_extracting(a1.pk))

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, task.pk)
        self.assertTrue(client.is_archive_extracting(a1.pk))

        def fake_extract(resized=False):
            a1.extracted = True
            a1.save()
            return True

        with patch.object(Archive, "extract", side_effect=fake_extract) as mock_extract:
            self.runner.execute_job(claimed)
            mock_extract.assert_called_once_with(resized=True)

        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)
        self.assertFalse(client.is_archive_extracting(a1.pk))
        self.assertTrue(
            EventLog.objects.filter(user=self.user, action="EXPAND_ARCHIVE", object_id=a1.pk, result="success").exists()
        )

    def test_archive_worker_publish_enqueue_and_execution(self):
        from unittest.mock import patch
        from core.workers.archive_work import ArchiveWorker
        from viewer.models import EventLog

        a1 = Archive.objects.create(title="Archive Publish 1", crc32="66666666", public=False, user=self.user)
        aw = ArchiveWorker(self.settings)

        aw.publish_archives(archives=[a1], reason="publish test", user=self.user)
        task = TaskQueue.objects.latest("pk")
        self.assertEqual(task.status, TaskQueue.Status.PENDING)
        self.assertEqual(task.task_type, "publish_worker")
        self.assertEqual(task.args, [a1.pk])
        self.assertEqual(task.reason, "publish test")
        self.assertEqual(task.user, self.user)
        self.assertTrue(client.is_archive_publishing(a1.pk))

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.pk, task.pk)
        self.assertTrue(client.is_archive_publishing(a1.pk))

        def fake_set_public(reason=""):
            a1.public = True
            a1.reason = reason
            a1.save()
            return True

        with (
            patch.object(Archive, "has_zipped_file", return_value=True),
            patch.object(Archive, "test_zip_file") as mock_test_zip,
            patch.object(Archive, "set_public", side_effect=fake_set_public) as mock_set_public,
        ):
            self.runner.execute_job(claimed)
            mock_test_zip.assert_not_called()
            mock_set_public.assert_called_once_with(reason="publish test")

        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)
        self.assertFalse(client.is_archive_publishing(a1.pk))
        self.assertTrue(
            EventLog.objects.filter(
                user=self.user,
                action="PUBLISH_ARCHIVE",
                object_id=a1.pk,
                result="published",
            ).exists()
        )

    def test_publish_archives_metadata_only_and_cold_storage(self):
        from unittest.mock import patch, PropertyMock
        from core.workers.archive_work import ArchiveWorker
        from viewer.models import Gallery

        gallery = Gallery.objects.create(gid="cold-pub-1", provider="panda", public=False)
        cold_archive = Archive.objects.create(
            title="Cold Archive",
            zipped="cold/test.zip",
            crc32="12345678",
            public=False,
            gallery=gallery,
            user=self.user,
        )
        missing_file_archive = Archive.objects.create(
            title="Missing File Archive",
            zipped="",
            crc32="87654321",
            public=False,
            user=self.user,
        )
        aw = ArchiveWorker(self.settings)

        with (
            patch.object(Archive, "is_cold_stored", new_callable=PropertyMock, return_value=True),
            patch.object(Archive, "test_zip_file") as mock_test_zip,
            patch.object(Archive, "generate_thumbnails") as mock_thumbs,
            patch.object(Archive, "calculate_sha1_and_data_for_images") as mock_sha1,
        ):
            result = aw.publish_archives(
                archives=[cold_archive, missing_file_archive],
                reason="cold publish",
                user=self.user,
                force_local=True,
            )
            mock_test_zip.assert_not_called()
            mock_thumbs.assert_not_called()
            mock_sha1.assert_not_called()

        self.assertEqual(result, {"published": 1, "already_public": 0, "skipped": 0, "failed": 1})
        cold_archive.refresh_from_db()
        gallery.refresh_from_db()
        missing_file_archive.refresh_from_db()
        self.assertTrue(cold_archive.public)
        self.assertIsNotNone(cold_archive.public_date)
        self.assertEqual(cold_archive.reason, "cold publish")
        self.assertTrue(gallery.public)
        self.assertFalse(missing_file_archive.public)

    def test_matching_targets_enqueue_and_execution(self):
        from unittest.mock import patch

        a1 = Archive.objects.create(title="Archive Match", crc32="44444444", user=self.user)

        # 1. match_unmatched_worker
        task = client.enqueue_matching_task(
            task_type="match_unmatched_worker",
            args=[a1],
            matching_kwargs={"fast_mode": True},
            user=self.user,
        )
        self.assertEqual(task.task_type, "match_unmatched_worker")
        self.assertEqual(task.args, [a1.pk])
        self.assertTrue(task.options.get("matching_kwargs", {}).get("fast_mode"))

        claimed = self.runner.claim_next_job()
        self.assertIsNotNone(claimed)
        with patch("viewer.utils.matching.generate_possible_matches_for_archives") as mock_m:
            self.runner.execute_job(claimed)
            mock_m.assert_called_once()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, TaskQueue.Status.COMPLETED)

        # 2. web_search_worker
        client.enqueue_matching_task(
            task_type="web_search_worker",
            args=[],
            provider="panda",
            matching_kwargs={},
            user=self.user,
        )
        claimed2 = self.runner.claim_next_job()
        self.assertIsNotNone(claimed2)
        self.assertEqual(claimed2.task_type, "web_search_worker")
        with patch("viewer.utils.matching.create_matches_wanted_galleries_from_providers") as mock_w:
            self.runner.execute_job(claimed2)
            mock_w.assert_called_once()
        claimed2.refresh_from_db()
        self.assertEqual(claimed2.status, TaskQueue.Status.COMPLETED)

        # 3. wanted_local_search_worker
        client.enqueue_matching_task(
            task_type="wanted_local_search_worker",
            args=[],
            provider="internal",
            matching_kwargs={},
            user=self.user,
        )
        claimed3 = self.runner.claim_next_job()
        self.assertIsNotNone(claimed3)
        self.assertEqual(claimed3.task_type, "wanted_local_search_worker")
        with patch("viewer.utils.matching.create_matches_wanted_galleries_from_providers_internal") as mock_l:
            self.runner.execute_job(claimed3)
            mock_l.assert_called_once()
        claimed3.refresh_from_db()
        self.assertEqual(claimed3.status, TaskQueue.Status.COMPLETED)

        # 4. match_unmatched_gallery_groups_worker
        client.enqueue_matching_task(
            task_type="match_unmatched_gallery_groups_worker",
            args=[],
            matching_kwargs={"mode": "groups"},
            user=self.user,
        )
        claimed4 = self.runner.claim_next_job()
        self.assertIsNotNone(claimed4)
        self.assertEqual(claimed4.task_type, "match_unmatched_gallery_groups_worker")
        with patch("viewer.utils.matching.generate_possible_matches_for_gallery_match_groups") as mock_g:
            self.runner.execute_job(claimed4)
            mock_g.assert_called_once()
        claimed4.refresh_from_db()
        self.assertEqual(claimed4.status, TaskQueue.Status.COMPLETED)

    def test_thread_exists_integration(self):
        import threading
        from core.base.utilities import thread_exists, thread_exists_in_db

        # Initially empty in DB
        self.assertFalse(thread_exists_in_db("fileinfo_worker"))
        self.assertFalse(thread_exists_in_db("recalc_all_file_info"))
        self.assertFalse(thread_exists_in_db("folder_crawler"))

        # When a fileinfo task is pending
        t1 = client.enqueue(task_type="fileinfo_worker", args=[])
        self.assertTrue(thread_exists_in_db("fileinfo_worker"))
        self.assertTrue(thread_exists_in_db("recalc_all_file_info"))
        self.assertFalse(thread_exists_in_db("folder_crawler"))

        # Local thread check does not see DB task
        self.assertFalse(thread_exists("fileinfo_worker"))

        # When completed, thread_exists_in_db returns False
        t1.status = TaskQueue.Status.COMPLETED
        t1.save()
        self.assertFalse(thread_exists_in_db("fileinfo_worker"))
        self.assertFalse(thread_exists_in_db("recalc_all_file_info"))

        # Local thread check detects actual running thread
        stop_event = threading.Event()
        dummy_thread = threading.Thread(name="test_local_thread_check", target=stop_event.wait, args=(5.0,))
        dummy_thread.daemon = True
        self.assertFalse(thread_exists("test_local_thread_check"))
        dummy_thread.start()
        try:
            self.assertTrue(thread_exists("test_local_thread_check"))
        finally:
            stop_event.set()
            dummy_thread.join(timeout=2.0)
        self.assertFalse(thread_exists("test_local_thread_check"))

    def test_worker_context_attributes(self):
        from core.workers.archive_work import ArchiveWorker
        from core.workers.holder import WorkerContext

        context = WorkerContext()
        self.assertIsNone(context.archive_worker)
        self.assertFalse(hasattr(context, "folder_crawler"))

        context.start_workers(self.settings)
        self.assertIsNotNone(context.archive_worker)
        self.assertIsInstance(context.archive_worker, ArchiveWorker)

        # Each WorkerContext instance owns its own timed_link_monitors list (no shared class-level state).
        other_context = WorkerContext()
        self.assertIsNot(context.timed_link_monitors, other_context.timed_link_monitors)

    def test_archive_worker_pool_counts_processed_and_failed(self):
        from unittest.mock import MagicMock
        from core.workers.archive_work import ArchiveWorker

        ok_archive = MagicMock()
        bad_archive = MagicMock()
        bad_archive.recalc_fileinfo.side_effect = RuntimeError("boom")

        aw = ArchiveWorker(self.settings, 2)
        result = aw._run_in_pool([ok_archive, bad_archive], lambda a: a.recalc_fileinfo(), "test_fi")
        self.assertEqual(result, {"processed": 1, "failed": 1})
        ok_archive.recalc_fileinfo.assert_called_once()
        bad_archive.recalc_fileinfo.assert_called_once()

    def test_enqueue_matching_task_helper(self):
        from unittest.mock import patch
        from viewer.models import Archive, WantedGallery

        a1 = Archive.objects.create(title="Match Test 1", crc32="99999991", user=self.user)
        a2 = Archive.objects.create(title="Match Test 2", crc32="99999992", user=self.user)

        # 1. Enqueue matching task for archives
        task1 = client.enqueue_matching_task(
            task_type="match_unmatched_worker",
            args=Archive.objects.filter(pk__in=[a1.pk, a2.pk]),
            matching_kwargs={"cutoff": 0.5, "filters": ("panda",)},
            user=self.user,
        )
        self.assertEqual(task1.task_type, "match_unmatched_worker")
        self.assertEqual(set(task1.args), {a1.pk, a2.pk})
        self.assertEqual(task1.options.get("matching_kwargs", {}).get("filters"), ["panda"])
        self.assertEqual(task1.user, self.user)

        claimed1 = self.runner.claim_next_job()
        self.assertEqual(claimed1.pk, task1.pk)
        with patch("viewer.utils.matching.generate_possible_matches_for_archives") as mock_match:
            self.runner.execute_job(claimed1)
            mock_match.assert_called_once()
        claimed1.refresh_from_db()
        self.assertEqual(claimed1.status, TaskQueue.Status.COMPLETED)

        # 2. Enqueue web search worker for wanted galleries
        w1 = WantedGallery.objects.create(title="Wanted 1")
        task2 = client.enqueue_matching_task(
            task_type="web_search_worker",
            args=[w1],
            provider="panda",
            matching_kwargs={"cutoff": 0.4, "max_matches": 5},
            user=self.user,
        )
        self.assertEqual(task2.task_type, "web_search_worker")
        self.assertEqual(task2.args, [w1.pk])
        self.assertEqual(task2.options.get("provider"), "panda")

        claimed2 = self.runner.claim_next_job()
        self.assertEqual(claimed2.pk, task2.pk)
        with patch("viewer.utils.matching.create_matches_wanted_galleries_from_providers") as mock_ws:
            self.runner.execute_job(claimed2)
            mock_ws.assert_called_once()
        claimed2.refresh_from_db()
        self.assertEqual(claimed2.status, TaskQueue.Status.COMPLETED)


