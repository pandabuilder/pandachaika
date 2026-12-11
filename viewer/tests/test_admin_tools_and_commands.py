"""Tests for the unified admin tools registry and modernized management commands."""

from __future__ import annotations

from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import Archive, Gallery, Image, ItemProperties, UserLongLivedToken
from viewer.services.compare import CompareObjectsService
from viewer.tests.support import TempMediaMixin, image_bytes
from viewer.views.admin_api import READ_ONLY_TOOLS, SUPERUSER_ONLY_TOOLS
from viewer.views.admin_tools import ADMIN_TOOLS
from workers.models import TaskQueue


class AdminToolsRegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff = User.objects.create_user(username="tools_staff", password="pw", is_staff=True)
        cls.superuser = User.objects.create_superuser(username="tools_super", email="s@example.com", password="pw")

    def setUp(self):
        self.client = Client()

    def test_registry_derives_api_sets_consistently(self):
        self.assertEqual(SUPERUSER_ONLY_TOOLS, frozenset({"settings", "validate_settings", "reload_settings"}))
        self.assertEqual(
            READ_ONLY_TOOLS,
            frozenset({"config_schema", "settings_schema", "default_config", "threads_status"}),
        )
        # All shared tools must be POST-only
        for name, spec in ADMIN_TOOLS.items():
            if spec.surfaces == frozenset({"view", "api"}):
                self.assertEqual(spec.methods, frozenset({"POST"}), f"Shared tool {name} must be POST-only")

    def test_retry_failed_enqueues_typed_request_via_both_surfaces(self):
        self.client.force_login(self.staff)

        resp_view = self.client.post(reverse("viewer:tools-id", args=["retry_failed"]))
        self.assertEqual(resp_view.status_code, 302)
        task = TaskQueue.objects.filter(task_type="web_crawler").latest("pk")
        self.assertEqual(task.args, [])
        self.assertTrue(task.options["crawl_request"]["retry_failed"])

        TaskQueue.objects.all().delete()
        resp_api = self.client.post(reverse("viewer:tools-api", args=["retry_failed"]))
        self.assertEqual(resp_api.status_code, 200)
        self.assertEqual(resp_api.json(), {})
        api_task = TaskQueue.objects.filter(task_type="web_crawler").latest("pk")
        self.assertTrue(api_task.options["crawl_request"]["retry_failed"])

    def test_threads_status_and_clear_possible_matches_via_registry(self):
        self.client.force_login(self.staff)
        resp = self.client.get(reverse("viewer:tools-api", args=["threads_status"]))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("data", resp.json())

        resp_clear = self.client.post(reverse("viewer:tools-api", args=["clear_all_archive_possible_matches"]))
        self.assertEqual(resp_clear.status_code, 200)
        self.assertIn("Clearing all possible matches", resp_clear.json()["message"])


class ModernizedManagementCommandsTests(TempMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="cmd_user", password="pw")

    def test_archive_processing_enqueue_and_filters_file_deleted(self):
        live = Archive.objects.create(title="Live", zipped="live.zip", crc32="aabbccdd", user=self.user)
        deleted = Archive.objects.create(
            title="Deleted", zipped="del.zip", crc32="11223344", file_deleted=True, user=self.user
        )
        no_crc = Archive.objects.create(title="NoCrc", zipped="nocrc.zip", crc32="", user=self.user)

        out = StringIO()
        call_command("archive_processing", "--all", "--data", "--enqueue", stdout=out)
        task = TaskQueue.objects.get(task_type="calculate_sha1_worker")
        self.assertEqual(task.args, [live.pk])
        self.assertNotIn(deleted.pk, task.args)
        self.assertNotIn(no_crc.pk, task.args)
        self.assertIn("Enqueued calculate_sha1_worker task", out.getvalue())

        out_fill = StringIO()
        call_command("archive_processing", "--id", str(live.pk), "--fill-missing", "--enqueue", stdout=out_fill)
        fill_task = TaskQueue.objects.get(task_type="fill_image_data_worker")
        self.assertEqual(fill_task.args, [live.pk])
        self.assertIn("Enqueued fill_image_data_worker task", out_fill.getvalue())

    def test_archive_processing_local_runs_via_worker_layer(self):
        live = Archive.objects.create(title="Local", zipped="local.zip", crc32="aabbccdd", user=self.user)
        out = StringIO()
        with patch.object(Archive, "calculate_sha1_and_data_for_images", return_value=True) as mock_calc:
            call_command("archive_processing", "--id", str(live.pk), "--data", stdout=out)
        mock_calc.assert_called_once()
        self.assertIn("Processed 1 archive(s), failed: 0.", out.getvalue())

    def test_image_hashing_validates_algorithm_and_batches_via_service(self):
        with self.assertRaises(CommandError):
            call_command("image_hashing", "--archive", "--algorithm", "nonexistent_algo")

        from django.core.files.base import ContentFile

        gallery = Gallery.objects.create(gid="ih-1", provider="panda", title="Hashed Gallery")
        gallery.thumbnail.save(
            "g_thumb.png", ContentFile(image_bytes((32, 32), (20, 40, 60), "PNG")), save=True
        )
        archive = Archive.objects.create(title="Hashed Archive", zipped="h.zip", user=self.user)
        archive.thumbnail.save(
            "a_thumb.png", ContentFile(image_bytes((32, 32), (60, 40, 20), "PNG")), save=True
        )
        img = Image.objects.create(archive=archive, archive_position=1, position=1, extracted=True)
        img.thumbnail.save(
            "i_thumb.png", ContentFile(image_bytes((32, 32), (10, 80, 30), "PNG")), save=True
        )

        out = StringIO()
        call_command("image_hashing", "--archive", "--gallery", "--image", "--algorithm", "phash", stdout=out)
        self.assertEqual(ItemProperties.objects.filter(tag="hash-compare", name="phash").count(), 3)
        self.assertIn("hashed: 1", out.getvalue())

        # Second run without --force skips all already-hashed rows
        stats = CompareObjectsService.batch_hash_thumbnails(Archive, "phash", force=False)
        self.assertEqual(stats, {"total": 0, "hashed": 0, "skipped": 0})

        # Run with --force re-hashes existing rows
        stats_forced = CompareObjectsService.batch_hash_thumbnails(Archive, "phash", force=True)
        self.assertEqual(stats_forced, {"total": 1, "hashed": 1, "skipped": 0})

    def test_standardized_command_names_and_legacy_aliases(self):
        # user_management and legacy user-management both work and handle missing --user-id gracefully
        out_missing = StringIO()
        call_command("user_management", "--user-id", "999999", stdout=out_missing)
        self.assertIn("Invalid user.", out_missing.getvalue())

        out_create = StringIO()
        call_command("user_management", "-un", self.user.username, "--create-token", "std_tok", stdout=out_create)
        self.assertIn("Successfully created token named: std_tok", out_create.getvalue())
        self.assertTrue(UserLongLivedToken.objects.filter(user=self.user, name="std_tok").exists())

        out_del = StringIO()
        call_command("user-management", "-un", self.user.username, "--delete-token", "std_tok", stdout=out_del)
        self.assertFalse(UserLongLivedToken.objects.filter(user=self.user, name="std_tok").exists())

        # push_to_index and legacy push-to-index both invoke the same Command class
        for cmd_name in ("push_to_index", "push-to-index"):
            out_es = StringIO()
            call_command(cmd_name, stdout=out_es)
            self.assertIn("Nothing to do", out_es.getvalue())
