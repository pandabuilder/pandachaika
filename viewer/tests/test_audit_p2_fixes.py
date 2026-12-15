"""Regression tests for the P2 items of the 2026-12-14 performance and reliability audit."""

import io
import threading
from collections import defaultdict
import time
import zipfile
from unittest.mock import patch

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext

from core.base.process_pool import (
    calculate_phash_for_zip_member_tasks_in_pool,
    worker_calc_phash_for_zip_member,
)
from core.base.setup import Settings
from core.workers.archive_work import ArchiveWorker, _iter_archives
from core.workers.schedulers import BaseScheduler
from viewer.models import Archive, ArchiveGroup, ArchiveGroupEntry, Gallery, Image
from viewer.services.archive_groups import attach_group_previews
from viewer.services.archive_similarity import ArchiveSimilarityService
from viewer.tests.factories import ArchiveFactory, GalleryFactory
from viewer.tests.support import image_bytes, make_user, mute_db_log_handler, temp_dir, zip_bytes
from viewer.views.head.gallery import filter_galleries_simple
from viewer.views.head.search import filter_archives_simple
from workers import client as worker_client
from workers.models import SchedulerState, TaskQueue


class ActiveTaskLookupTests(TestCase):
    def test_archive_and_gallery_task_lookups_match_args_in_sql(self) -> None:
        extract = TaskQueue.objects.create(task_type="extract_worker", args=[5, 7], status=TaskQueue.Status.PENDING)
        reduce = TaskQueue.objects.create(task_type="reduce_worker", args=["7"], status=TaskQueue.Status.PROCESSING)
        TaskQueue.objects.create(task_type="extract_worker", args=[70], status=TaskQueue.Status.PENDING)
        TaskQueue.objects.create(task_type="extract_worker", args=[7], status=TaskQueue.Status.COMPLETED)

        found = worker_client.get_active_archive_tasks(7, {"extract": "extract_worker", "reduce": "reduce_worker"})
        self.assertEqual(found["extract"].pk, extract.pk)
        self.assertEqual(found["reduce"].pk, reduce.pk)
        self.assertEqual(worker_client.get_active_archive_tasks(8, {"extract": "extract_worker"}), {})

        link = "https://example.org/g/1/abc/"
        update = TaskQueue.objects.create(task_type="gallery_updater", args=[link], status=TaskQueue.Status.PENDING)
        thumb = TaskQueue.objects.create(
            task_type="gallery_thumbnail_worker", args=[3], status=TaskQueue.Status.PENDING
        )
        TaskQueue.objects.create(task_type="web_crawler", args=["https://example.org/g/2/x/"], status="pending")
        gallery_tasks = worker_client.get_active_gallery_tasks(3, link)
        self.assertEqual(gallery_tasks["recall_api"].pk, update.pk)
        self.assertEqual(gallery_tasks["refetch_thumbnail"].pk, thumb.pk)
        self.assertNotIn("download", gallery_tasks)

    def test_gallery_update_dedup_only_reads_tasks_with_the_links(self) -> None:
        queued = worker_client.enqueue_gallery_update(["https://a/1", "https://a/2"])
        TaskQueue.objects.create(task_type="gallery_updater", args=["https://other"], status="pending")
        # Everything already queued: the first task is returned, nothing new is created.
        self.assertEqual(worker_client.enqueue_gallery_update(["https://a/2"]).pk, queued.pk)
        new = worker_client.enqueue_gallery_update(["https://a/1", "https://a/3"])
        self.assertEqual(new.args, ["https://a/3"])


class EnqueueEachTests(TestCase):
    def test_one_task_per_entry_with_dedup_and_priority(self) -> None:
        user = make_user("enqueue_each_user")
        existing = worker_client.enqueue(args=[1], task_type="cold_storage_offload_worker", user=user, priority=10)
        with CaptureQueriesContext(connection) as ctx:
            tasks = worker_client.enqueue_each(
                [[1], [2], [3], [2]], "cold_storage_offload_worker", user=user, reason="why", priority=5
            )
        self.assertLessEqual(len(ctx), 4)
        self.assertEqual(tasks[0].pk, existing.pk)
        self.assertEqual(tasks[1].pk, tasks[3].pk)
        self.assertEqual(TaskQueue.objects.filter(task_type="cold_storage_offload_worker").count(), 3)
        existing.refresh_from_db()
        self.assertEqual(existing.priority, 5)
        created = TaskQueue.objects.get(pk=tasks[2].pk)
        self.assertEqual((created.args, created.user_id, created.reason), ([3], user.pk, "why"))
        self.assertEqual(created.options_hash, TaskQueue.compute_options_hash(created.options, user.pk))


class OrderingTiebreakerTests(TestCase):
    def test_listings_order_by_pk_after_the_sort_field(self) -> None:
        for qs in (
            filter_archives_simple({"sort": "category", "asc_desc": "desc"}, authenticated=True),
            filter_galleries_simple(defaultdict(str, {"sort": "category", "asc_desc": "asc"})),
        ):
            sql = str(qs.query)
            self.assertRegex(sql, r'ORDER BY .*"(viewer_archive|viewer_gallery)"\."id" (ASC|DESC)\s*$')

    def test_pages_neither_repeat_nor_skip_archives_with_equal_sort_values(self) -> None:
        user = make_user("tiebreak_user")
        gallery = GalleryFactory.create(gid="tie-1", category="Manga")
        created = {
            ArchiveFactory.create(title=f"Tie {i}", gallery=gallery, user=user, public=True).pk for i in range(9)
        }
        client = Client()
        client.force_login(user)
        seen: list[int] = []
        for page in (1, 2, 3):
            resp = client.get(
                "/api/v1/", {"archives-quick": "", "order": "reason", "page": page, "limit": 4, "title": "Tie"}
            )
            self.assertEqual(resp.status_code, 200)
            seen.extend(a["id"] for a in resp.json()["objects"])
        self.assertEqual(sorted(seen), sorted(created))


class GroupPreviewTests(TestCase):
    def test_previews_only_fetch_the_first_entries_of_each_group(self) -> None:
        user = make_user("group_preview_user")
        groups = []
        for g in range(2):
            group = ArchiveGroup.objects.create(title=f"Preview group {g}", public=True)
            for i in range(10):
                archive = ArchiveFactory.create(title=f"G{g} {i}", user=user, public=True)
                ArchiveGroupEntry.objects.create(archive_group=group, archive=archive, position=10 - i)
            groups.append(group)

        with CaptureQueriesContext(connection) as ctx:
            attach_group_previews(groups, authenticated=True, user=user, preview_limit=3)
        for group in groups:
            previews = group.preview_entries  # type: ignore[attr-defined]
            self.assertEqual([e.position for e in previews], [1, 2, 3])
            self.assertEqual(group.archive_count, 10)  # type: ignore[attr-defined]
        self.assertTrue(any("ROW_NUMBER()" in q["sql"] for q in ctx))


class StatusLogIndexTests(TestCase):
    def test_statuslog_time_index_exists(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'viewer_serverlog'"
            )
            indexes = dict(cursor.fetchall())
        self.assertIn("serverlog_create_dt_id_idx", indexes)
        self.assertIn("(create_datetime, id)", indexes["serverlog_create_dt_id_idx"])
        for expected in (
            "serverlog_task_id_idx",
            "serverlog_batch_id_idx",
            "serverlog_scheduler_idx",
            "serverlog_warn_err_dt_idx",
            "serverlog_request_id_idx",
        ):
            self.assertIn(expected, indexes)


class GidsBatchTests(TestCase):
    def test_gids_query_count_is_constant_and_replaced_is_kept(self) -> None:
        galleries = [
            GalleryFactory.create(gid=f"batch-{i}", provider="panda", public=True, status=Gallery.StatusChoices.NORMAL)
            for i in range(6)
        ]
        # batch-1 has a newer version (parent link), batch-2 is replaced by gid.
        GalleryFactory.create(gid="batch-1-new", provider="panda", parent_gallery=galleries[1])
        GalleryFactory.create(gid="batch-2-new", provider="panda", first_gallery_gid="batch-2")

        client = Client()

        def call(gids: list[str]) -> tuple[list[dict], int]:
            with CaptureQueriesContext(connection) as ctx:
                resp = client.get("/api/v1/", {"gids": gids})
            self.assertEqual(resp.status_code, 200)
            return resp.json(), len(ctx)

        few, few_queries = call(["batch-0", "batch-1"])
        many, many_queries = call([g.gid for g in galleries])
        self.assertEqual(few_queries, many_queries)
        replaced = {g["gid"]: g["replaced"] for g in many}
        self.assertEqual(replaced, {g.gid: g.is_replaced() for g in galleries})
        self.assertTrue(replaced["batch-1"])
        self.assertTrue(replaced["batch-2"])
        self.assertFalse(replaced["batch-0"])


class SimilarityMarkBatchTests(TestCase):
    def test_sha1_matches_are_counted_per_archive_without_a_query_per_archive(self) -> None:
        user = make_user("similarity_user")
        main = ArchiveFactory.create(title="Main", user=user, filecount=3)
        for position, sha1 in enumerate(["a" * 40, "a" * 40, "b" * 40], start=1):
            Image.objects.create(archive=main, position=position, sha1=sha1)
        others = []
        for n in range(5):
            other = ArchiveFactory.create(title=f"Other {n}", user=user, filecount=4)
            for position, sha1 in enumerate(["a" * 40, "b" * 40, "b" * 40, "c" * 40], start=1):
                Image.objects.create(archive=other, position=position, sha1=sha1)
            others.append(other)

        with patch("viewer.services.archive_similarity.ArchiveMarkService.set_generated_mark") as set_mark:
            with CaptureQueriesContext(connection) as ctx:
                ArchiveSimilarityService.create_sha1_similarity_mark(main)
        lines = set_mark.call_args.args[2]
        # Multiset intersection: one "a" (the other has one) and one "b" (main has one).
        self.assertEqual(
            sorted((line.target_id, line.data["matches"], line.data["other_count"]) for line in lines),
            sorted((o.pk, 2, 4) for o in others),
        )
        self.assertLessEqual(len(ctx), 3)


class ArchiveWorkChunkTests(TestCase):
    def test_iter_archives_loads_in_chunks_keeps_order_and_skips_deleted(self) -> None:
        user = make_user("chunk_user")
        archives = [ArchiveFactory.create(title=f"Chunk {i}", user=user) for i in range(5)]
        order = [archives[3].pk, archives[0].pk, archives[4].pk, archives[1].pk]
        Archive.objects.filter(pk=archives[4].pk).delete()
        self.assertEqual(
            [a.pk for a in _iter_archives(order, chunk_size=2)], [archives[3].pk, archives[0].pk, archives[1].pk]
        )
        qs = Archive.objects.filter(title__startswith="Chunk").order_by("-pk")
        self.assertEqual([a.pk for a in _iter_archives(qs, chunk_size=2)], list(qs.values_list("pk", flat=True)))

    def test_local_thumbnail_run_counts_archives_without_files_as_skipped(self) -> None:
        user = make_user("chunk_thumbs_user")
        archives = [ArchiveFactory.create(title=f"No file {i}", user=user) for i in range(3)]
        result = ArchiveWorker(Settings(load_from_disk=False)).regenerate_all_thumbs(
            archives=[a.pk for a in archives], force_local=True
        )
        self.assertEqual(result, {"processed": 0, "failed": 0, "skipped": 3})


class BulkActionTests(TestCase):
    def test_delete_files_action_queues_one_task(self) -> None:
        user = make_user("bulk_delete_user", staff=True, superuser=True)
        archives = [ArchiveFactory.create(title=f"Bulk delete {i}", user=user) for i in range(4)]
        client = Client()
        client.force_login(user)
        resp = client.post(
            "/manage-archives/",
            {"delete_files_archives": "1", "json": "1", **{f"sel-{a.pk}": str(a.pk) for a in archives}},
        )
        self.assertIn(resp.status_code, (200, 302))
        tasks = TaskQueue.objects.filter(task_type="delete_archive_worker")
        self.assertEqual(tasks.count(), 1)
        self.assertEqual(sorted(tasks.get().args), sorted(a.pk for a in archives))


class NestedZipPhashTests(TestCase):
    def test_pages_with_the_same_name_in_different_nested_zips_get_their_own_phash(self) -> None:
        folder = temp_dir(self)
        dark = image_bytes((64, 64), (10, 10, 10), "PNG")
        light = image_bytes((64, 64), (250, 250, 250), "PNG")
        stripes = io.BytesIO()
        from PIL import Image as PImage

        striped = PImage.new("RGB", (64, 64), (0, 0, 0))
        for x in range(0, 64, 8):
            for y in range(64):
                striped.putpixel((x, y), (255, 255, 255))
        striped.save(stripes, "PNG")
        outer = f"{folder}/outer.zip"
        with zipfile.ZipFile(outer, "w") as zf:
            zf.writestr("a.zip", zip_bytes({"001.png": dark, "002.png": stripes.getvalue()}))
            zf.writestr("b.zip", zip_bytes({"001.png": stripes.getvalue(), "002.png": light}))
        tasks: list[tuple[str, str, str | None]] = [
            (outer, "001.png", "a.zip"),
            (outer, "002.png", "a.zip"),
            (outer, "001.png", "b.zip"),
            (outer, "002.png", "b.zip"),
        ]
        results = calculate_phash_for_zip_member_tasks_in_pool(tasks)
        expected = [worker_calc_phash_for_zip_member(task)[1] for task in tasks]
        self.assertEqual(results, expected)
        self.assertNotEqual(results[0], results[2])


class SchedulerRestartTests(TestCase):
    def setUp(self) -> None:
        # The job threads log with their own database connection: rows they'd write to the server log would stay
        # after the test's transaction is rolled back.
        mute_db_log_handler(self)

    def test_force_run_never_overlaps_the_previous_run(self) -> None:
        active = []
        overlaps = []
        runs = []
        lock = threading.Lock()

        class SlowScheduler(BaseScheduler):
            thread_name = "slow_test_scheduler"

            def job(self) -> None:
                while not self.stop.is_set():
                    if self.stop.wait(timeout=self.wait_until_next_run()):
                        break
                    with lock:
                        active.append(1)
                        if len(active) > 1:
                            overlaps.append(1)
                    time.sleep(0.3)
                    runs.append(1)
                    with lock:
                        active.pop()
                    self.update_last_run(django_now(), persist=False)

        from django.utils.timezone import now as django_now

        scheduler = SlowScheduler(Settings(load_from_disk=False), timer=1)
        scheduler.start_running(force_local=True)
        time.sleep(0.1)  # The first run is in progress.
        scheduler.force_run(force_local=True)
        time.sleep(0.9)
        scheduler.stop_running(force_local=True)
        scheduler.job_thread.join(timeout=3)  # type: ignore[union-attr]
        self.assertEqual(overlaps, [])
        self.assertGreaterEqual(len(runs), 2)

    def test_a_command_is_executed_once_and_a_newer_one_is_kept(self) -> None:
        from workers.runner import WorkerRunner

        executed = []

        class CountingScheduler(BaseScheduler):
            thread_name = "counting_sched"

            def job(self) -> None:
                pass

            def force_run(self, force_local: bool = False) -> None:
                executed.append(1)
                # A new command arrives while this one runs.
                SchedulerState.request_command("counting_sched", "stop")

        settings = Settings(load_from_disk=False)
        runner = WorkerRunner(settings, enable_schedulers=True)
        scheduler = CountingScheduler(settings)
        original = runner.settings.workers.download_progress_checker
        runner.settings.workers.download_progress_checker = scheduler  # type: ignore[assignment]
        self.addCleanup(setattr, runner.settings.workers, "download_progress_checker", original)

        SchedulerState.request_command("counting_sched", "force_run")
        stale = list(SchedulerState.objects.exclude(command_requested=""))
        runner.check_scheduler_commands()
        # A second thread that read the command before it was claimed doesn't run it again.
        with patch.object(SchedulerState.objects, "exclude", return_value=stale):
            runner.check_scheduler_commands()
        self.assertEqual(executed, [1])
        self.assertEqual(SchedulerState.objects.get(name="counting_sched").command_requested, "stop")
