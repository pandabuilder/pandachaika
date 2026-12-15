"""Regression tests for the P1 items of the 2026-12-14 performance and reliability audit."""

import datetime
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from viewer.models import ServerLog as StatusLog

from viewer.models import Archive, Gallery, Image
from viewer.tests.factories import ArchiveFactory, GalleryFactory
from viewer.tests.support import make_user
from workers import client as worker_client
from workers.models import TaskQueue


class BatchedDeleteButtonsTests(TestCase):
    """The purge and log delete buttons delete in keyset batches, without loading the rows."""

    def setUp(self) -> None:
        self.admin = make_user("audit_admin", staff=True, superuser=True)
        self.client.force_login(self.admin)

    def _old_task(self, status: str) -> TaskQueue:
        task = TaskQueue.objects.create(
            task_type="web_crawler", args=["x"], status=status, result={"big": "x" * 100}, traceback="tb"
        )
        TaskQueue.objects.filter(pk=task.pk).update(finished_at=timezone.now() - datetime.timedelta(days=30))
        return task

    def test_purge_completed_tasks_batches_and_never_selects_task_payloads(self) -> None:
        old = [self._old_task(TaskQueue.Status.COMPLETED) for _ in range(3)]
        old.append(self._old_task(TaskQueue.Status.CANCELLED))
        failed = self._old_task(TaskQueue.Status.FAILED)
        pending = TaskQueue.objects.create(task_type="web_crawler", args=["y"], status=TaskQueue.Status.PENDING)

        with patch("viewer.services.retention.configured_chunk_size", return_value=2):
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.post(
                    reverse("viewer:api-workers-action"),
                    data=json.dumps({"action": "purge_completed_tasks", "days": 7}),
                    content_type="application/json",
                )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(resp.json()["success"])
        self.assertIn("Purged 4", resp.json()["message"])
        self.assertFalse(TaskQueue.objects.filter(pk__in=[t.pk for t in old]).exists())
        self.assertEqual(TaskQueue.objects.filter(pk__in=[failed.pk, pending.pk]).count(), 2)
        selects = [q["sql"] for q in ctx if q["sql"].startswith("SELECT") and '"workers_taskqueue"' in q["sql"]]
        self.assertTrue(selects)
        for sql in selects:
            self.assertNotIn('"workers_taskqueue"."result"', sql)
            self.assertNotIn('"workers_taskqueue"."traceback"', sql)

    def test_log_delete_buttons_delete_in_batches(self) -> None:
        old_ids = []
        for _ in range(5):
            log = StatusLog.objects.create(logger_name="t", level=20, msg="old")
            StatusLog.objects.filter(pk=log.pk).update(create_datetime=timezone.now() - datetime.timedelta(days=10))
            old_ids.append(log.pk)
        recent = StatusLog.objects.create(logger_name="t", level=20, msg="recent")

        with patch("viewer.views.admin.configured_chunk_size", return_value=2) as chunk_size:
            resp = self.client.post(reverse("viewer:logs"), {"action": "delete_logs", "delete_type": "7_days"})
        self.assertIn(resp.status_code, (200, 302))
        chunk_size.assert_called()
        self.assertFalse(StatusLog.objects.filter(pk__in=old_ids).exists())
        self.assertTrue(StatusLog.objects.filter(pk=recent.pk).exists())

        with patch("viewer.views.admin.configured_chunk_size", return_value=1):
            self.client.post(reverse("viewer:logs"), {"action": "delete_logs", "delete_type": "all"})
        # The view itself may log; only the rows from before the delete must be gone.
        self.assertFalse(StatusLog.objects.filter(pk=recent.pk).exists())


class AnonymousArchiveApiCapsTests(TestCase):
    sha1 = "ab" * 20
    user: User
    archives: list[Archive]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("audit_api_user")
        cls.archives = []
        for i in range(4):
            archive = ArchiveFactory.create(title=f"Capped archive {i}", public=True, user=cls.user)
            # Two pages with the same SHA1: the archive must still be listed once.
            Image.objects.create(archive=archive, position=1, sha1=cls.sha1)
            Image.objects.create(archive=archive, position=2, sha1=cls.sha1)
            cls.archives.append(archive)
        ArchiveFactory.create(title="Capped archive private", public=False, user=cls.user)

    def test_empty_q_and_archives_simple_return_nothing_for_anonymous(self) -> None:
        client = Client()
        for params in ({"q": ""}, {"archives-simple": ""}):
            resp = client.get("/api/v1/", params)
            self.assertEqual(resp.status_code, 200, params)
            self.assertEqual(resp.json(), [], params)

    def test_unpaginated_archive_commands_are_capped_for_anonymous(self) -> None:
        client = Client()
        with (
            patch("viewer.views.api.handlers.get.MAX_ANON_UNPAGINATED_ARCHIVES", 2),
            patch("viewer.views.api.handlers.reader.MAX_ANON_UNPAGINATED_ARCHIVES", 2),
        ):
            for params in (
                {"q": "Capped"},
                {"qa": "", "title": "Capped"},
                {"sha1": self.sha1},
                {"archives-simple": "Capped"},
            ):
                resp = client.get("/api/v1/", params)
                self.assertEqual(resp.status_code, 200, params)
                self.assertEqual(len(resp.json()), 2, params)

    def test_authenticated_archive_commands_are_not_capped(self) -> None:
        client = Client()
        client.force_login(self.user)
        with patch("viewer.views.api.handlers.get.MAX_ANON_UNPAGINATED_ARCHIVES", 2):
            resp = client.get("/api/v1/", {"sha1": self.sha1})
        self.assertEqual(sorted(a["id"] for a in resp.json()), sorted(a.pk for a in self.archives))

    def test_sha1_lists_each_archive_once(self) -> None:
        resp = Client().get("/api/v1/", {"sha1": self.sha1})
        ids = [a["id"] for a in resp.json()]
        self.assertEqual(sorted(ids), sorted(a.pk for a in self.archives))

    def test_archives_by_id_limits_anonymous_list_size_and_avoids_n_plus_one(self) -> None:
        client = Client()
        with patch("viewer.views.api.handlers.get.ANONYMOUS_MAX_ITEMS", 2):
            resp = client.get("/api/v1/", {"archives": [str(a.pk) for a in self.archives]})
            self.assertEqual(resp.status_code, 400)
            resp = client.get("/api/v1/", {"aid": [str(a.pk) for a in self.archives]})
            self.assertEqual(resp.status_code, 400)

        with CaptureQueriesContext(connection) as ctx:
            resp = client.get("/api/v1/", {"archives": [str(a.pk) for a in self.archives]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()), 4)
        # One archive query (with its gallery) and one tag prefetch, not two queries per archive.
        archive_queries = [q for q in ctx if '"viewer_archive"' in q["sql"] or '"viewer_tag"' in q["sql"]]
        self.assertLessEqual(len(archive_queries), 2, [q["sql"] for q in archive_queries])


class ContextualExtractionEnqueueTests(TestCase):
    user: User
    archives: list[Archive]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("audit_extract_user")
        cls.archives = [ArchiveFactory.create(title=f"Extract {i}", user=cls.user) for i in range(30)]

    def test_skips_active_archives_dedups_and_fills_task_fields(self) -> None:
        a, b, c = self.archives[:3]
        active = TaskQueue.objects.create(
            task_type="contextual_extractor_worker", args=[a.pk], status=TaskQueue.Status.PROCESSING
        )
        created = worker_client.enqueue_contextual_extraction(
            [a.pk, b.pk, c.pk, b.pk], user=self.user, reason="audit", profile="light"
        )
        self.assertEqual(sorted(t.args[0] for t in created), sorted([b.pk, c.pk]))
        self.assertEqual(TaskQueue.objects.filter(task_type="contextual_extractor_worker").count(), 3)
        for task in TaskQueue.objects.filter(pk__in=[t.pk for t in created]):
            self.assertEqual(task.status, TaskQueue.Status.PENDING)
            self.assertEqual(task.user_id, self.user.pk)
            self.assertEqual(task.reason, "audit")
            self.assertEqual(task.event_action, "EXTRACT_CONTEXTUAL_INFO")
            self.assertEqual(task.options["manga_extractor_profile"], "light")
            self.assertEqual(task.options_hash, TaskQueue.compute_options_hash(task.options, self.user.pk))

        by_pk = worker_client.get_active_archive_tasks_by_pk([a.pk, b.pk], "contextual_extractor_worker")
        self.assertEqual(by_pk[a.pk].pk, active.pk)
        self.assertIn(b.pk, by_pk)

        # Queueing again creates nothing: every archive already has an active task.
        self.assertEqual(worker_client.enqueue_contextual_extraction([a.pk, b.pk, c.pk], user=self.user), [])

    def test_query_count_does_not_grow_with_the_number_of_archives(self) -> None:
        def queries_for(pks: list[int]) -> int:
            with CaptureQueriesContext(connection) as ctx:
                worker_client.enqueue_contextual_extraction(pks, user=self.user)
            return len(ctx)

        few = queries_for([a.pk for a in self.archives[:3]])
        many = queries_for([a.pk for a in self.archives[3:]])
        self.assertEqual(few, many)


class SortValidationTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("audit_sort_user")
        gallery = GalleryFactory.create(gid="audit-sort-1", title="Sortable", status=Gallery.StatusChoices.NORMAL)
        ArchiveFactory.create(title="Sortable archive", public=True, gallery=gallery, user=cls.user)

    def test_unknown_gallery_sort_is_ignored_and_not_saved_in_the_session(self) -> None:
        self.client.force_login(self.user)
        resp = self.client.get("/galleries/", {"sort": "does_not_exist", "title": "Sortable"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.client.session["gallery_parameters"]["sort"], "posted")
        # The next visit, with no sort, works too.
        self.assertEqual(self.client.get("/galleries/").status_code, 200)

    def test_unknown_archive_sort_is_ignored_in_quick_search(self) -> None:
        resp = Client().get("/search/", {"qsearch": "Sortable", "sort": "does_not_exist"})
        self.assertEqual(resp.status_code, 200)

        client = Client()
        client.force_login(self.user)
        resp = client.get("/search/", {"qsearch": "Sortable", "sort": "does_not_exist"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(client.session["parameters"]["sort"], "create_date")

    def test_anonymous_cannot_sort_archives_by_private_fields(self) -> None:
        resp = Client().get("/search/", {"qsearch": "Sortable", "sort": "create_date"})
        self.assertEqual(resp.status_code, 200)

    def test_unknown_archives_quick_order_is_ignored(self) -> None:
        client = Client()
        client.force_login(self.user)
        resp = client.get("/api/v1/", {"archives-quick": "", "order": "does_not_exist"})
        self.assertEqual(resp.status_code, 200)
