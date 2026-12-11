import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse

from workers import client as worker_client
from workers.models import TaskQueue

User = get_user_model()


class WebCrawlerTrackerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff = User.objects.create_superuser(
            username="crawler_admin",
            email="crawler_admin@example.com",
            password="testpassword",
        )
        cls.collab_a = User.objects.create_user(
            username="collab_a",
            email="collab_a@example.com",
            password="testpassword",
        )
        cls.collab_b = User.objects.create_user(
            username="collab_b",
            email="collab_b@example.com",
            password="testpassword",
        )
        perm = Permission.objects.get(codename="crawler_adder")
        cls.collab_a.user_permissions.add(perm)
        cls.collab_b.user_permissions.add(perm)
        cls.plain_user = User.objects.create_user(
            username="plain_user",
            email="plain@example.com",
            password="testpassword",
        )

    def setUp(self):
        self.client = Client()

    def test_web_crawler_ajax_enqueue_single_and_split_batch(self):
        self.client.force_login(self.staff)

        # Empty submission returns 400 JSON
        empty_resp = self.client.post(
            reverse("viewer:crawler"),
            data={"urls": "   \n  "},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(empty_resp.status_code, 400)
        self.assertFalse(empty_resp.json()["success"])

        # Single task submission
        single_resp = self.client.post(
            reverse("viewer:crawler"),
            data={"urls": "https://example.com/g/1\nhttps://example.com/g/2", "priority": "4", "reason": "single-run"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(single_resp.status_code, 200)
        single_data = single_resp.json()
        self.assertTrue(single_data["success"])
        self.assertIsNotNone(single_data["task_id"])
        self.assertIsNone(single_data["batch_id"])
        self.assertEqual(single_data["task_count"], 1)
        self.assertEqual(single_data["links_count"], 2)

        # Split batch submission while first task is still pending
        batch_resp = self.client.post(
            reverse("viewer:crawler"),
            data={
                "urls": "https://example.com/g/10\nhttps://example.com/g/11\nhttps://example.com/g/12",
                "split_size": "2",
                "reason": "split-run",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(batch_resp.status_code, 200)
        batch_data = batch_resp.json()
        self.assertTrue(batch_data["success"])
        self.assertIsNotNone(batch_data["batch_id"])
        self.assertEqual(batch_data["task_count"], 2)
        self.assertEqual(batch_data["links_count"], 3)

        # Status API returns both single task and grouped batch
        status_resp = self.client.get(
            reverse("viewer:api-web-crawler-status"),
            {"batch": batch_data["batch_id"]},
        )
        self.assertEqual(status_resp.status_code, 200)
        snap = status_resp.json()
        self.assertEqual(snap["summary"]["pending_tasks"], 3)
        self.assertEqual(snap["summary"]["active_batches"], 1)
        self.assertEqual(snap["selected"]["kind"], "batch")
        self.assertEqual(snap["selected"]["batch_id"], batch_data["batch_id"])
        self.assertEqual(snap["selected"]["total_blocks"], 2)
        self.assertEqual(len(snap["selected"]["blocks"]), 2)

        # Selecting the single task works cleanly
        single_status = self.client.get(
            reverse("viewer:api-web-crawler-status"),
            {"task": single_data["task_id"]},
        ).json()
        self.assertEqual(single_status["selected"]["kind"], "task")
        self.assertEqual(single_status["selected"]["task_id"], single_data["task_id"])
        self.assertEqual(single_status["selected"]["priority"], 4)

    def test_web_crawler_action_api_reprioritize_and_cancel(self):
        self.client.force_login(self.staff)
        t_single = worker_client.enqueue(
            args=["https://example.com/g/100"],
            task_type="web_crawler",
            user=self.staff,
            priority=8,
        )
        t_b1 = worker_client.enqueue(
            args=["https://example.com/g/201"],
            task_type="web_crawler",
            user=self.staff,
            priority=9,
            extra_options={"crawl_batch": {"id": "batchabc", "index": 1, "total": 2, "total_links": 2}},
        )
        t_b2 = worker_client.enqueue(
            args=["https://example.com/g/202"],
            task_type="web_crawler",
            user=self.staff,
            priority=9,
            extra_options={"crawl_batch": {"id": "batchabc", "index": 2, "total": 2, "total_links": 2}},
        )

        # Reprioritize single task
        resp = self.client.post(
            reverse("viewer:api-web-crawler-action"),
            data=json.dumps({"action": "reprioritize_task", "task_id": t_single.pk, "priority": 2}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        t_single.refresh_from_db()
        self.assertEqual(t_single.priority, 2)

        # Cancel single task
        resp = self.client.post(
            reverse("viewer:api-web-crawler-action"),
            data=json.dumps({"action": "cancel_task", "task_id": t_single.pk}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        t_single.refresh_from_db()
        self.assertEqual(t_single.status, TaskQueue.Status.CANCELLED)

        # Reprioritize batch
        resp = self.client.post(
            reverse("viewer:api-web-crawler-action"),
            data=json.dumps({"action": "reprioritize_batch", "batch_id": "batchabc", "priority": 3}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        t_b1.refresh_from_db()
        t_b2.refresh_from_db()
        self.assertEqual(t_b1.priority, 3)
        self.assertEqual(t_b2.priority, 3)

        # Cancel batch
        resp = self.client.post(
            reverse("viewer:api-web-crawler-action"),
            data=json.dumps({"action": "cancel_batch", "batch_id": "batchabc"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        t_b1.refresh_from_db()
        t_b2.refresh_from_db()
        self.assertEqual(t_b1.status, TaskQueue.Status.CANCELLED)
        self.assertEqual(t_b2.status, TaskQueue.Status.CANCELLED)

    def test_web_crawler_api_scopes_collaborator_and_blocks_staff_actions(self):
        other_task = worker_client.enqueue(
            args=["https://example.com/g/other-api"],
            task_type="web_crawler",
            user=self.collab_b,
        )
        self.client.force_login(self.collab_a)

        # Collaborator with crawler_adder can read web_crawler status, strictly scoped to own tasks
        resp = self.client.get(reverse("viewer:api-web-crawler-status"))
        self.assertEqual(resp.status_code, 200)
        snap = resp.json()
        self.assertNotIn(other_task.pk, [item["task_id"] for item in snap["items"]])

        # Folder crawler status remains staff-only
        self.assertEqual(
            self.client.get(reverse("viewer:api-web-crawler-status"), {"type": "folder_crawler"}).status_code,
            403,
        )

        # Staff-only batch/reprioritize actions are forbidden for collaborators
        for action_payload in (
            {"action": "cancel_batch", "batch_id": "abc"},
            {"action": "reprioritize_task", "task_id": other_task.pk, "priority": 1},
            {"action": "reprioritize_batch", "batch_id": "abc", "priority": 1},
        ):
            self.assertEqual(
                self.client.post(
                    reverse("viewer:api-web-crawler-action"),
                    data=json.dumps(action_payload),
                    content_type="application/json",
                ).status_code,
                403,
            )

        # Cannot cancel another user's task via api-web-crawler-action either
        self.assertEqual(
            self.client.post(
                reverse("viewer:api-web-crawler-action"),
                data=json.dumps({"action": "cancel_task", "task_id": other_task.pk}),
                content_type="application/json",
            ).status_code,
            404,
        )

    def test_user_crawler_ajax_and_strict_user_isolation(self):
        # Create a task for collab_b with a staff traceback
        other_task = worker_client.enqueue(
            args=["https://example.com/g/other"],
            task_type="web_crawler",
            user=self.collab_b,
            reason="other-user",
        )
        other_task.traceback = "SECRET TRACEBACK"
        other_task.worker_pid = 99999
        other_task.save(update_fields=["traceback", "worker_pid"])

        # Collab A queues via AJAX
        self.client.force_login(self.collab_a)
        resp = self.client.post(
            reverse("viewer:user-crawler"),
            data={"urls": "https://example.com/g/mine\n-f", "reason": "my-crawl"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["success"])
        self.assertIsNotNone(payload["task_id"])
        self.assertEqual(payload["rejected"], ["-f"])
        self.assertEqual(len(payload["url_results"]), 1)

        # Collab A status API only sees collab_a's tasks, never collab_b's
        status_resp = self.client.get(
            reverse("viewer:api-user-crawler-status"),
            {"task": other_task.pk},
        )
        self.assertEqual(status_resp.status_code, 200)
        snap = status_resp.json()
        item_ids = [item["task_id"] for item in snap["items"]]
        self.assertIn(payload["task_id"], item_ids)
        self.assertNotIn(other_task.pk, item_ids)
        self.assertEqual(snap["selected"]["task_id"], payload["task_id"])
        self.assertIsNone(snap["selected"]["worker_pid"])
        self.assertEqual(snap["selected"]["traceback"], "")

        # Collab A cannot cancel collab_b's task
        cancel_other = self.client.post(
            reverse("viewer:api-user-crawler-action"),
            data=json.dumps({"action": "cancel_task", "task_id": other_task.pk}),
            content_type="application/json",
        )
        self.assertEqual(cancel_other.status_code, 404)
        other_task.refresh_from_db()
        self.assertEqual(other_task.status, TaskQueue.Status.PENDING)

        # Collab A CAN cancel their own task
        cancel_own = self.client.post(
            reverse("viewer:api-user-crawler-action"),
            data=json.dumps({"action": "cancel_task", "task_id": payload["task_id"]}),
            content_type="application/json",
        )
        self.assertEqual(cancel_own.status_code, 200)
        own_task = TaskQueue.objects.get(pk=payload["task_id"])
        self.assertEqual(own_task.status, TaskQueue.Status.CANCELLED)

    def test_user_crawler_api_requires_permission(self):
        self.client.force_login(self.plain_user)
        for route in ("viewer:api-user-crawler-status", "viewer:api-web-crawler-status"):
            self.assertEqual(self.client.get(reverse(route)).status_code, 403)
        for route in ("viewer:api-user-crawler-action", "viewer:api-web-crawler-action"):
            self.assertEqual(
                self.client.post(
                    reverse(route),
                    data=json.dumps({"action": "cancel_task", "task_id": 1}),
                    content_type="application/json",
                ).status_code,
                403,
            )

    def test_folder_crawler_render_and_ajax_tracking(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse("viewer:folder-crawler"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Folder Crawler")
        self.assertContains(resp, "dm-pages.css")

        # Empty submission rejected on AJAX
        empty_resp = self.client.post(
            reverse("viewer:folder-crawler"),
            data={"commands": "   "},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(empty_resp.status_code, 400)

        # Valid AJAX enqueue
        ok_resp = self.client.post(
            reverse("viewer:folder-crawler"),
            data={"commands": "folder_a\nfolder_b", "reason": "scan-test"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(ok_resp.status_code, 200)
        payload = ok_resp.json()
        self.assertTrue(payload["success"])
        self.assertIsNotNone(payload["task_id"])

        # Status API with type=folder_crawler returns the task
        status_resp = self.client.get(
            reverse("viewer:api-web-crawler-status"),
            {"type": "folder_crawler", "task": payload["task_id"]},
        )
        self.assertEqual(status_resp.status_code, 200)
        snap = status_resp.json()
        self.assertEqual(snap["selected"]["task_id"], payload["task_id"])
        self.assertEqual(snap["selected"]["task_type"], "folder_crawler")

    def test_upload_archive_and_gallery_pages_render_chaika_deep_navy(self):
        self.client.force_login(self.staff)
        r_arch = self.client.get(reverse("viewer:upload-archive"))
        self.assertEqual(r_arch.status_code, 200)
        self.assertContains(r_arch, "dm-pages.css")
        self.assertContains(r_arch, "Upload Archive")

        r_gal = self.client.get(reverse("viewer:upload-gallery"))
        self.assertEqual(r_gal.status_code, 200)
        self.assertContains(r_gal, "dm-pages.css")
        self.assertContains(r_gal, "Import Metadata from JSON")
        self.assertContains(r_gal, "Create Gallery")
