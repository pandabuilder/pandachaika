"""Tests for the empty media folder cleanup (service, Tools entry and worker task)."""

import os
import shutil
import tempfile
import time
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from core.base.cancellation import TaskCancelledError
from core.base.setup import Settings
from viewer.models import Archive, Gallery
from viewer.services.archive_extraction import ArchiveExtractionService
from viewer.services.media_cleanup import cleanup_empty_media_dirs, remove_empty_parent_dirs
from workers.models import TaskQueue
from workers.runner import WorkerRunner

OLD = time.time() - 10 * 86400


def _make_dir(root: str, rel: str) -> str:
    path = os.path.join(root, rel)
    os.makedirs(path, exist_ok=True)
    return path


def _make_file(root: str, rel: str) -> str:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


def _age_all_dirs(root: str) -> None:
    """Make every folder below root old, deepest first so parents keep the old mtime."""
    for dirpath, _, _ in os.walk(root, topdown=False):
        os.utime(dirpath, (OLD, OLD))


class CleanupEmptyMediaDirsTests(TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.media = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_removes_empty_trees_and_keeps_files(self):
        # Reduced archive: full/ and thumb/ empty, so the whole archive folder goes.
        _make_dir(self.media, "images/extracted/archive_1/full")
        _make_dir(self.media, "images/extracted/archive_1/thumb")
        # Extracted archive: its files stay, along with their folders.
        kept_image = _make_file(self.media, "images/extracted/archive_2/full/a.jpg")
        _make_dir(self.media, "images/extracted/archive_2/thumb")
        kept_thumb = _make_file(self.media, "images/thumbs/archive_3/cover.jpg")
        _make_dir(self.media, "images/thumbs/archive_4")
        _make_dir(self.media, "images/gallery_thumbs/5")
        # Files directly in a root are never touched.
        kept_mention = _make_file(self.media, "mentions/loose.jpg")
        _make_dir(self.media, "mentions/7/sub")
        # Folders outside the generated media roots are never touched.
        _make_dir(self.media, "images/wanted_images_result/3")
        _age_all_dirs(self.media)

        results = cleanup_empty_media_dirs(media_root=self.media)

        self.assertFalse(os.path.exists(os.path.join(self.media, "images/extracted/archive_1")))
        self.assertFalse(os.path.exists(os.path.join(self.media, "images/extracted/archive_2/thumb")))
        self.assertTrue(os.path.isfile(kept_image))
        self.assertTrue(os.path.isfile(kept_thumb))
        self.assertTrue(os.path.isfile(kept_mention))
        self.assertFalse(os.path.exists(os.path.join(self.media, "images/thumbs/archive_4")))
        self.assertFalse(os.path.exists(os.path.join(self.media, "images/gallery_thumbs/5")))
        self.assertFalse(os.path.exists(os.path.join(self.media, "mentions/7")))
        self.assertTrue(os.path.isdir(os.path.join(self.media, "images/wanted_images_result/3")))
        # The roots themselves stay, even when they end up empty.
        self.assertTrue(os.path.isdir(os.path.join(self.media, "images/gallery_thumbs")))

        self.assertEqual(results["images/extracted"]["removed"], 4)  # archive_1, its full/ and thumb/, archive_2/thumb
        self.assertEqual(results["images/thumbs"]["removed"], 1)
        self.assertEqual(results["images/gallery_thumbs"]["removed"], 1)
        self.assertEqual(results["mentions"]["removed"], 2)
        self.assertNotIn("images/wanted_images_result", results)

    def test_recent_folders_are_kept(self):
        _make_dir(self.media, "images/extracted/archive_1/full")
        _make_dir(self.media, "images/extracted/archive_1/thumb")
        _age_all_dirs(self.media)
        # Just touched, e.g. by an extraction about to write into it.
        os.utime(os.path.join(self.media, "images/extracted/archive_1/full"), None)

        results = cleanup_empty_media_dirs(media_root=self.media)

        self.assertTrue(os.path.isdir(os.path.join(self.media, "images/extracted/archive_1/full")))
        self.assertFalse(os.path.exists(os.path.join(self.media, "images/extracted/archive_1/thumb")))
        self.assertEqual(results["images/extracted"]["removed"], 1)
        self.assertEqual(results["images/extracted"]["skipped_recent"], 1)

    def test_parent_age_is_read_before_its_children_are_removed(self):
        _make_dir(self.media, "images/thumbs/archive_9/sub")
        _age_all_dirs(self.media)

        cleanup_empty_media_dirs(media_root=self.media)

        # Removing sub/ refreshes archive_9's mtime; it must still count as old.
        self.assertFalse(os.path.exists(os.path.join(self.media, "images/thumbs/archive_9")))

    def test_dry_run_removes_nothing(self):
        _make_dir(self.media, "images/extracted/archive_1/full")
        _make_dir(self.media, "images/extracted/archive_1/thumb")
        _age_all_dirs(self.media)

        results = cleanup_empty_media_dirs(media_root=self.media, dry_run=True)

        self.assertTrue(os.path.isdir(os.path.join(self.media, "images/extracted/archive_1/full")))
        self.assertEqual(results["images/extracted"]["removed"], 3)

    def test_symlinked_folders_are_not_followed(self):
        target = tempfile.mkdtemp()
        try:
            _make_dir(target, "inner")
            os.makedirs(os.path.join(self.media, "images/thumbs"))
            os.symlink(target, os.path.join(self.media, "images/thumbs/archive_1"))
            _age_all_dirs(self.media)

            cleanup_empty_media_dirs(media_root=self.media)

            self.assertTrue(os.path.isdir(os.path.join(target, "inner")))
            self.assertTrue(os.path.islink(os.path.join(self.media, "images/thumbs/archive_1")))
        finally:
            shutil.rmtree(target)

    def test_cancellation_stops_the_scan(self):
        for i in range(600):
            _make_dir(self.media, f"images/gallery_thumbs/{i}")
        with self.assertRaises(TaskCancelledError):
            cleanup_empty_media_dirs(media_root=self.media, is_cancelled=lambda: True)

    def test_management_command_dry_run(self):
        _make_dir(self.media, "images/thumbs/archive_1")
        _age_all_dirs(self.media)
        out = StringIO()
        with override_settings(MEDIA_ROOT=self.media):
            call_command("cleanup_media_dirs", "--dry-run", stdout=out)
        self.assertIn("1 empty folders would be removed", out.getvalue())
        self.assertTrue(os.path.isdir(os.path.join(self.media, "images/thumbs/archive_1")))


class CleanupMediaDirsToolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser(
            username="media_cleanup_admin", password="password123", email="admin@example.com"
        )

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.admin)

    def test_tool_enqueues_and_worker_records_result(self):
        fake_results = {"images/thumbs": {"scanned": 3, "removed": 2, "skipped_recent": 1, "errors": 0}}
        with patch("viewer.services.media_cleanup.cleanup_empty_media_dirs", return_value=fake_results) as mock_cleanup:
            resp = self.client.post(reverse("viewer:tools-id", args=["cleanup_media_dirs"]), HTTP_HX_REQUEST="true")
            self.assertEqual(resp.status_code, 200)
            mock_cleanup.assert_not_called()
            task = TaskQueue.objects.get(task_type="media_cleanup_worker")
            self.assertIn(f'data-task-id="{task.pk}"', resp.content.decode())

            tools_resp = self.client.get(reverse("viewer:tools"))
            self.assertEqual(tools_resp.context["active_tasks"]["cleanup_media_dirs"], task)

            api_dup = self.client.post(reverse("viewer:tools-api", args=["cleanup_media_dirs"]))
            self.assertIn("already running", api_dup.json()["error"])

            task.status = TaskQueue.Status.PROCESSING
            task.save(update_fields=["status"])
            WorkerRunner(Settings(load_from_disk=False), enable_schedulers=False).execute_job(task)
            task.refresh_from_db()

            mock_cleanup.assert_called_once()
            self.assertFalse(mock_cleanup.call_args.kwargs["dry_run"])
            self.assertEqual(task.status, TaskQueue.Status.COMPLETED)
            self.assertEqual(task.result, fake_results)

            api_resp = self.client.post(reverse("viewer:tools-api", args=["cleanup_media_dirs"]))
            self.assertEqual(api_resp.status_code, 200)
            self.assertIn("task_id", api_resp.json())

    def test_tool_requires_post(self):
        resp = self.client.get(reverse("viewer:tools-id", args=["cleanup_media_dirs"]))
        self.assertEqual(resp.status_code, 405)
        self.assertFalse(TaskQueue.objects.filter(task_type="media_cleanup_worker").exists())


class RemoveEmptyDirsOnDeleteTests(TestCase):
    """Folders are removed as soon as reducing or deleting empties them."""

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        media_override = override_settings(MEDIA_ROOT=self.media)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.user = get_user_model().objects.create_user(username="media_cleanup_user", password="password123")

    def extracted_archive(self) -> Archive:
        from viewer.tests.test_archive_extraction import make_image, make_zip

        archive = Archive.objects.create(title="Cleanup", user=self.user)
        archive.zipped.save(
            "cleanup.zip", ContentFile(make_zip({"01.jpg": make_image(), "02.jpg": make_image()})), save=True
        )
        self.assertTrue(ArchiveExtractionService.extract(archive))
        archive.refresh_from_db()
        self.assertTrue(os.path.isdir(self.extracted_dir(archive)))
        return archive

    def extracted_dir(self, archive: Archive) -> str:
        return os.path.join(self.media, f"images/extracted/archive_{archive.pk}")

    def test_reduce_removes_the_extracted_folders(self):
        archive = self.extracted_archive()
        self.assertTrue(archive.reduce())
        self.assertFalse(os.path.exists(self.extracted_dir(archive)))
        self.assertTrue(os.path.isfile(archive.zipped.path))

    def test_extract_delete_removes_the_extracted_folders(self):
        archive = self.extracted_archive()
        archive.extract_delete()
        self.assertFalse(os.path.exists(self.extracted_dir(archive)))

    def test_delete_all_files_removes_extracted_and_thumbnail_folders(self):
        archive = self.extracted_archive()
        archive.thumbnail.save("cover.jpg", ContentFile(b"x"), save=True)
        thumb_dir = os.path.dirname(archive.thumbnail.path)
        self.assertTrue(thumb_dir.endswith(f"images/thumbs/archive_{archive.pk}"))

        archive.delete_all_files()

        self.assertFalse(os.path.exists(self.extracted_dir(archive)))
        self.assertFalse(os.path.exists(thumb_dir))
        self.assertTrue(os.path.isdir(os.path.join(self.media, "images/thumbs")))

    def test_reduce_keeps_folders_holding_other_files(self):
        archive = self.extracted_archive()
        stray = _make_file(self.media, f"images/extracted/archive_{archive.pk}/full/stray.jpg")
        archive.reduce()
        self.assertTrue(os.path.isfile(stray))
        self.assertFalse(os.path.exists(os.path.join(self.extracted_dir(archive), "thumb")))

    def test_gallery_delete_removes_the_thumbnail_folder(self):
        gallery = Gallery.objects.create(gid="555", token="t", provider="panda", title="G")
        gallery.thumbnail.save("thumb.jpg", ContentFile(b"x"), save=True)
        thumb_dir = os.path.dirname(gallery.thumbnail.path)
        self.assertTrue(thumb_dir.endswith(f"images/gallery_thumbs/{gallery.pk}"))

        gallery.delete()

        self.assertFalse(os.path.exists(thumb_dir))

    def test_remove_empty_parent_dirs_stops_at_the_root_and_ignores_other_folders(self):
        _make_dir(self.media, "mentions/7/tn")
        self.assertEqual(remove_empty_parent_dirs("mentions/7/tn/x.jpg"), 2)
        self.assertTrue(os.path.isdir(os.path.join(self.media, "mentions")))

        _make_dir(self.media, "galleries/archive_uploads")
        self.assertEqual(remove_empty_parent_dirs("galleries/archive_uploads/x.zip"), 0)
        self.assertTrue(os.path.isdir(os.path.join(self.media, "galleries/archive_uploads")))
        self.assertEqual(remove_empty_parent_dirs("images/thumbs/x.jpg"), 0)
        self.assertEqual(remove_empty_parent_dirs(""), 0)
