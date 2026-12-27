import json
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase

from viewer.models import Archive


class ExpApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = User.objects.create_user(username="admin_user", password="password123")
        perm = Permission.objects.get(codename="expand_archive")
        cls.admin_user.user_permissions.add(perm)

        cls.regular_user = User.objects.create_user(username="regular_user", password="password123")
        cls.archive = Archive.objects.create(title="Test Archive", extracted=False, user=cls.admin_user)

    def setUp(self):
        self.admin_client = Client()
        self.admin_client.force_login(self.admin_user)

        self.regular_client = Client()
        self.regular_client.force_login(self.regular_user)

        self.anon_client = Client()

    def test_get_on_extract_archive_is_deprecated_and_rejected(self):
        response = self.admin_client.get(f"/r-api/archive/{self.archive.pk}/extract_archive/")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "POST")
        self.assertEqual(response["Deprecation"], "true")

        data = json.loads(response.content)
        self.assertEqual(data["result"], "error")
        self.assertIn("deprecated", data["message"])

    def test_get_on_reduce_archive_is_deprecated_and_rejected(self):
        response = self.admin_client.get(f"/r-api/archive/{self.archive.pk}/reduce_archive/")
        self.assertEqual(response.status_code, 405)
        self.assertIn("POST", response["Allow"])
        self.assertIn("DELETE", response["Allow"])
        self.assertEqual(response["Deprecation"], "true")

        data = json.loads(response.content)
        self.assertEqual(data["result"], "error")
        self.assertIn("deprecated", data["message"])

    @patch.object(Archive, "extract")
    def test_post_extract_archive_success(self, mock_extract):
        from workers.models import TaskQueue

        response = self.admin_client.post(f"/r-api/archive/{self.archive.pk}/extract_archive/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["result"], "queued")
        self.assertEqual(data["message"], "Extraction queued.")
        self.assertIsNotNone(data["task_id"])
        self.assertIsNotNone(data["status_url"])
        mock_extract.assert_not_called()
        task = TaskQueue.objects.get(pk=data["task_id"])
        self.assertEqual(task.task_type, "extract_worker")
        self.assertEqual(task.args, [self.archive.pk])

    def test_post_extract_archive_already_extracted_warning(self):
        self.archive.extracted = True
        self.archive.save()

        response = self.admin_client.post(f"/r-api/archive/{self.archive.pk}/extract_archive/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["result"], "warning")
        self.assertIn("already extracted", data["message"])

    @patch.object(Archive, "reduce")
    def test_post_reduce_archive_success(self, mock_reduce):
        from workers.models import TaskQueue

        self.archive.extracted = True
        self.archive.save()

        response = self.admin_client.post(f"/r-api/archive/{self.archive.pk}/reduce_archive/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["result"], "queued")
        self.assertEqual(data["message"], "Reduction queued.")
        self.assertIsNotNone(data["task_id"])
        mock_reduce.assert_not_called()
        task = TaskQueue.objects.get(pk=data["task_id"])
        self.assertEqual(task.task_type, "reduce_worker")
        self.assertEqual(task.args, [self.archive.pk])

    @patch.object(Archive, "reduce")
    def test_delete_reduce_archive_success(self, mock_reduce):
        from workers.models import TaskQueue

        self.archive.extracted = True
        self.archive.save()

        response = self.admin_client.delete(f"/r-api/archive/{self.archive.pk}/reduce_archive/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["result"], "queued")
        self.assertEqual(data["message"], "Reduction queued.")
        self.assertIsNotNone(data["task_id"])
        mock_reduce.assert_not_called()
        task = TaskQueue.objects.get(pk=data["task_id"])
        self.assertEqual(task.task_type, "reduce_worker")
        self.assertEqual(task.args, [self.archive.pk])

    def test_post_reduce_archive_already_reduced_warning(self):
        self.archive.extracted = False
        self.archive.save()

        response = self.admin_client.post(f"/r-api/archive/{self.archive.pk}/reduce_archive/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["result"], "warning")
        self.assertIn("already reduced", data["message"])

    def test_modifying_actions_permission_denied_for_regular_user(self):
        response = self.regular_client.post(f"/r-api/archive/{self.archive.pk}/extract_archive/")
        data = json.loads(response.content)
        self.assertEqual(data["result"], "error")
        self.assertIn("permission", data["message"])

        response = self.regular_client.post(f"/r-api/archive/{self.archive.pk}/reduce_archive/")
        data = json.loads(response.content)
        self.assertEqual(data["result"], "error")
        self.assertIn("permission", data["message"])

    def test_session_post_requires_csrf_token_and_bearer_skips_csrf(self):
        from viewer.models import UserLongLivedToken

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin_user)

        # Session-authenticated POST without CSRF token is rejected
        with patch.object(Archive, "extract"):
            rejected = csrf_client.post(f"/r-api/archive/{self.archive.pk}/extract_archive/")
        self.assertEqual(rejected.status_code, 403)
        rejected_data = rejected.json()
        self.assertEqual(rejected_data["error"]["code"], "csrf_failed")
        self.assertEqual(rejected_data["result"], "error")

        # Session-authenticated POST with valid CSRF token succeeds
        csrf_client.get("/api/v1/docs/")
        csrf_token = csrf_client.cookies["csrftoken"].value
        with patch.object(Archive, "extract"):
            accepted = csrf_client.post(
                f"/r-api/archive/{self.archive.pk}/extract_archive/",
                HTTP_X_CSRFTOKEN=csrf_token,
            )
        self.assertEqual(accepted.status_code, 200)

        # Bearer-token POST without CSRF token succeeds
        _, write_secret = UserLongLivedToken.create_for_user(self.admin_user, "exp-writer", scopes=["write"])
        token_client = Client(enforce_csrf_checks=True)
        with patch.object(Archive, "extract"):
            token_resp = token_client.post(
                f"/r-api/archive/{self.archive.pk}/extract_archive/",
                HTTP_AUTHORIZATION=f"Bearer {write_secret}",
            )
        self.assertEqual(token_resp.status_code, 200)

    def test_read_only_endpoint_rejects_post(self):
        response = self.admin_client.post(f"/r-api/archive/{self.archive.pk}/")
        self.assertEqual(response.status_code, 405)

        response = self.admin_client.post(f"/r-api/archive/{self.archive.pk}/image_list/")
        self.assertEqual(response.status_code, 405)

        response = self.admin_client.post("/r-api/archives/")
        self.assertEqual(response.status_code, 405)

    def test_read_only_endpoint_accepts_get(self):
        response = self.admin_client.get(f"/r-api/archive/{self.archive.pk}/")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["id"], self.archive.pk)

    @patch.object(Archive, "extract")
    def test_view_extract_idempotent(self, mock_extract):
        from workers.models import TaskQueue
        from workers import client

        response = self.admin_client.post(f"/archive/{self.archive.pk}/extract/", HTTP_REFERER="/archive/")
        self.assertEqual(response.status_code, 302)
        mock_extract.assert_not_called()

        tasks = TaskQueue.objects.filter(task_type="extract_worker")
        self.assertEqual(tasks.count(), 1)
        task = tasks.first()
        self.assertEqual(task.args, [self.archive.pk])
        self.assertEqual(task.options.get("resized"), False)
        self.assertTrue(client.is_archive_extracting(self.archive.pk))

        # Calling again while task is pending does not enqueue a duplicate task
        response = self.admin_client.post(f"/archive/{self.archive.pk}/extract/?resized=1", HTTP_REFERER="/archive/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TaskQueue.objects.filter(task_type="extract_worker").count(), 1)

        # Archive details page shows Extracting state while queued
        self.archive.crc32 = "AABBCCDD"
        self.archive.save()
        detail_resp = self.admin_client.get(f"/archive/{self.archive.pk}/")
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, f'data-task-id="{task.pk}"')
        self.assertContains(detail_resp, "Extracting: queued")

        # Once already extracted, calling /extract/ does not enqueue new tasks
        TaskQueue.objects.all().delete()
        self.archive.extracted = True
        self.archive.save()
        response = self.admin_client.post(f"/archive/{self.archive.pk}/extract/", HTTP_REFERER="/archive/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TaskQueue.objects.filter(task_type="extract_worker").count(), 0)
        mock_extract.assert_not_called()

    def test_archive_group_extract_all_enqueues_background_task(self):
        from viewer.models import ArchiveGroup, ArchiveGroupEntry
        from workers.models import TaskQueue

        perm_change = Permission.objects.get(codename="change_archivegroup")
        self.admin_user.user_permissions.add(perm_change)

        a2 = Archive.objects.create(title="Test Archive 2", extracted=True, user=self.admin_user)
        group = ArchiveGroup.objects.create(title="Test Group", title_slug="test-group", public=True)
        ArchiveGroupEntry.objects.create(archive_group=group, archive=self.archive, position=1)
        ArchiveGroupEntry.objects.create(archive_group=group, archive=a2, position=2)

        response = self.admin_client.post(
            f"/archive-group/{group.title_slug}/?extract_all=",
            HTTP_REFERER=f"/archive-group/{group.title_slug}/",
        )
        self.assertEqual(response.status_code, 302)
        tasks = TaskQueue.objects.filter(task_type="extract_worker")
        self.assertEqual(tasks.count(), 1)
        task = tasks.first()
        self.assertEqual(task.args, [self.archive.pk])
        self.assertEqual(task.options.get("resized"), True)

    def test_view_reduce_idempotent(self):
        from workers.models import TaskQueue

        self.archive.extracted = True
        self.archive.save()
        response = self.admin_client.post(f"/archive/{self.archive.pk}/reduce/", HTTP_REFERER="/archive/")
        self.assertEqual(response.status_code, 302)
        tasks = TaskQueue.objects.filter(task_type="reduce_worker")
        self.assertEqual(tasks.count(), 1)
        self.assertEqual(tasks.first().args, [self.archive.pk])

        self.archive.extracted = False
        self.archive.save()
        tasks.delete()
        response = self.admin_client.post(f"/archive/{self.archive.pk}/reduce/", HTTP_REFERER="/archive/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TaskQueue.objects.filter(task_type="reduce_worker").count(), 0)

    def test_view_public_synchronous_and_idempotent(self):
        from viewer.models import EventLog
        from workers.models import TaskQueue

        perm_publish = Permission.objects.get(codename="publish_archive")
        self.admin_user.user_permissions.add(perm_publish)

        # GET should be rejected with 405 Method Not Allowed
        get_resp = self.admin_client.get(f"/archive/{self.archive.pk}/public/", HTTP_REFERER="/archive/")
        self.assertEqual(get_resp.status_code, 405)

        # Without a zipped file, publish is refused synchronously without queueing
        response = self.admin_client.post(f"/archive/{self.archive.pk}/public/", HTTP_REFERER="/archive/")
        self.assertEqual(response.status_code, 302)
        self.archive.refresh_from_db()
        self.assertFalse(self.archive.public)
        self.assertEqual(TaskQueue.objects.filter(task_type="publish_worker").count(), 0)

        # With a file but no CRC32, publish is still refused
        with patch.object(Archive, "has_zipped_file", return_value=True):
            response = self.admin_client.post(f"/archive/{self.archive.pk}/public/", HTTP_REFERER="/archive/")
            self.assertEqual(response.status_code, 302)
            self.archive.refresh_from_db()
            self.assertFalse(self.archive.public)

            # With file and CRC32, publishes synchronously without touching the zip or queueing a worker task
            self.archive.crc32 = "AABBCCDD"
            self.archive.save()
            with (
                patch.object(Archive, "test_zip_file") as mock_test_zip,
                patch.object(Archive, "generate_thumbnails") as mock_thumbs,
                patch.object(Archive, "calculate_sha1_and_data_for_images") as mock_sha1,
            ):
                response = self.admin_client.post(f"/archive/{self.archive.pk}/public/", HTTP_REFERER="/archive/")
                self.assertEqual(response.status_code, 302)
                mock_test_zip.assert_not_called()
                mock_thumbs.assert_not_called()
                mock_sha1.assert_not_called()

        self.archive.refresh_from_db()
        self.assertTrue(self.archive.public)
        self.assertIsNotNone(self.archive.public_date)
        self.assertEqual(TaskQueue.objects.filter(task_type="publish_worker").count(), 0)
        self.assertEqual(
            EventLog.objects.filter(
                user=self.admin_user,
                action="PUBLISH_ARCHIVE",
                object_id=self.archive.pk,
                result="published",
            ).count(),
            1,
        )

        # Once already public, calling /public/ again does not re-publish or enqueue tasks
        with patch.object(Archive, "set_public") as mock_set_public:
            response = self.admin_client.post(f"/archive/{self.archive.pk}/public/", HTTP_REFERER="/archive/")
            self.assertEqual(response.status_code, 302)
            mock_set_public.assert_not_called()
        self.assertEqual(TaskQueue.objects.filter(task_type="publish_worker").count(), 0)

