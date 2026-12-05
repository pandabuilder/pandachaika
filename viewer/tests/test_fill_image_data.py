import io
import os
import tempfile
import zipfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.files import File
from django.test import Client, TestCase
from django.urls import reverse
from PIL import Image as PImage

from core.base.process_pool import shutdown_process_pool
from core.workers.archive_work import ArchiveWorker
from viewer.models import Archive, ArchiveStatistics, EventLog, Image, ItemProperties
from workers.models import TaskQueue


def make_zip(path: str, count: int = 3) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(1, count + 1):
            img = PImage.new("RGB", (300 + i, 400 + i), color=(i * 50, i * 30, i * 20))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            zf.writestr(f"page_{i:03d}.png", buf.getvalue())


class FillImageDataTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="fill_user", password="secret_password")
        self.user.user_permissions.add(
            Permission.objects.get(codename="publish_archive"),
            Permission.objects.get(codename="manage_archive"),
        )
        self.temp_zip = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        self.temp_zip.close()
        make_zip(self.temp_zip.name)

        self.archive = Archive.objects.create(title="Fill Image Data Archive", user=self.user)
        with open(self.temp_zip.name, "rb") as f:
            self.archive.zipped.save("fill_image_data.zip", File(f), save=False)
        self.archive.save()

        self.complete = Image.objects.create(
            archive=self.archive,
            archive_position=1,
            position=1,
            sha1="kept-sha1",
            image_size=11,
            original_width=12,
            original_height=13,
            image_format="KEPT",
            image_mode="K",
            image_name="kept.png",
        )
        self.partial = Image.objects.create(
            archive=self.archive,
            archive_position=2,
            position=2,
            sha1="partial-sha1",
            image_size=21,
            original_height=23,
            image_format="PNG",
            image_mode="RGB",
            image_name="page_002.png",
        )
        self.empty = Image.objects.create(archive=self.archive, archive_position=3, position=3)
        self.image_type = ContentType.objects.get_for_model(Image)
        self.original_auto_phash = settings.CRAWLER_SETTINGS.auto_phash_images

    def tearDown(self) -> None:
        settings.CRAWLER_SETTINGS.auto_phash_images = self.original_auto_phash
        shutdown_process_pool()
        if os.path.exists(self.temp_zip.name):
            os.unlink(self.temp_zip.name)
        if self.archive.zipped and os.path.exists(self.archive.zipped.path):
            os.unlink(self.archive.zipped.path)
        super().tearDown()

    def phash_props(self):
        return ItemProperties.objects.filter(content_type=self.image_type, tag="hash-compare", name="phash")

    def test_fills_only_missing_fields(self) -> None:
        settings.CRAWLER_SETTINGS.auto_phash_images = False

        result = self.archive.fill_missing_image_data()

        self.assertEqual(result, {"images": 2, "phash": 0})
        self.complete.refresh_from_db()
        self.assertEqual(
            (self.complete.sha1, self.complete.original_width, self.complete.image_format), ("kept-sha1", 12, "KEPT")
        )
        self.partial.refresh_from_db()
        self.assertEqual(self.partial.original_width, 302)
        self.assertEqual(self.partial.sha1, "partial-sha1")
        self.assertEqual(self.partial.image_size, 21)
        self.empty.refresh_from_db()
        self.assertEqual(len(self.empty.sha1 or ""), 40)
        self.assertEqual((self.empty.original_width, self.empty.original_height), (303, 403))
        self.assertEqual((self.empty.image_format, self.empty.image_mode), ("PNG", "RGB"))
        self.assertEqual(self.empty.image_name, "page_003.png")
        self.assertGreater(self.empty.image_size or 0, 0)
        self.assertFalse(self.phash_props().exists())
        self.assertTrue(ArchiveStatistics.objects.filter(archive=self.archive).exists())

    def test_phash_follows_setting_and_skips_existing(self) -> None:
        settings.CRAWLER_SETTINGS.auto_phash_images = True
        ItemProperties.objects.create(
            content_type=self.image_type, object_id=self.complete.pk, tag="hash-compare", name="phash", value="kept"
        )

        result = self.archive.fill_missing_image_data()

        self.assertEqual(result, {"images": 2, "phash": 2})
        self.assertEqual(self.phash_props().count(), 3)
        self.assertEqual(self.phash_props().get(object_id=self.complete.pk).value, "kept")

    def test_nothing_missing_does_not_open_zip(self) -> None:
        settings.CRAWLER_SETTINGS.auto_phash_images = False
        self.archive.fill_missing_image_data()

        with patch("viewer.services.archive_hashing.zipfile.ZipFile") as zip_mock:
            result = self.archive.fill_missing_image_data()

        self.assertEqual(result, {"images": 0, "phash": 0})
        zip_mock.assert_not_called()

    def test_worker_logs_event(self) -> None:
        settings.CRAWLER_SETTINGS.auto_phash_images = False

        totals = ArchiveWorker().fill_missing_image_data([self.archive.pk], user=self.user, force_local=True)

        self.assertEqual(totals, {"archives": 1, "images": 2, "phash": 0, "failed": 0})
        event = EventLog.objects.get(action="FILL_IMAGE_DATA")
        self.assertEqual(event.result, "success")
        self.assertEqual(event.data, "images: 2, phash: 0")

    def test_archive_view_enqueues_task(self) -> None:
        client = Client()
        client.force_login(self.user)

        resp = client.post(reverse("viewer:archive-fill-image-data", args=[self.archive.pk]))

        self.assertEqual(resp.status_code, 302)
        task = TaskQueue.objects.filter(task_type="fill_image_data_worker").latest("pk")
        self.assertEqual(task.args, [self.archive.pk])
        self.assertEqual(task.event_action, "FILL_IMAGE_DATA")

    def test_archive_view_requires_permission(self) -> None:
        User.objects.create_user(username="no_perm_user", password="secret_password")
        client = Client()
        client.login(username="no_perm_user", password="secret_password")

        client.post(reverse("viewer:archive-fill-image-data", args=[self.archive.pk]))

        self.assertFalse(TaskQueue.objects.filter(task_type="fill_image_data_worker").exists())

    def test_manage_archives_batch_enqueues_task(self) -> None:
        other = Archive.objects.create(title="No file", user=self.user)
        client = Client()
        client.force_login(self.user)

        client.post(
            reverse("viewer:manage-archives"),
            {"sel-{}".format(self.archive.pk): self.archive.pk, "sel-{}".format(other.pk): other.pk, "fill_image_data": ""},
        )

        task = TaskQueue.objects.filter(task_type="fill_image_data_worker").latest("pk")
        self.assertEqual(task.args, [self.archive.pk])


class ImageDataListHashColumnTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="hash_user", password="secret_password")
        self.archive = Archive.objects.create(title="Hash Archive", public=True, user=self.user)
        self.image = Image.objects.create(archive=self.archive, archive_position=1, position=1, sha1="a" * 40)
        image_type = ContentType.objects.get_for_model(Image)
        for name, value in (("phash", "b" * 16), ("dhash", "c" * 16)):
            ItemProperties.objects.create(
                content_type=image_type, object_id=self.image.pk, tag="hash-compare", name=name, value=value
            )

    def test_anonymous_sees_public_hashes_with_sha1_first(self) -> None:
        resp = Client().get(reverse("viewer:image-data-list", args=[self.archive.pk]))

        self.assertEqual(resp.status_code, 200)
        image = resp.context["results"].object_list[0]
        self.assertEqual(image.hash_list, [("sha1", "a" * 40), ("phash", "b" * 16)])
        self.assertContains(resp, 'data-copy-sha1="{}"'.format("b" * 16))
        self.assertNotContains(resp, "c" * 16)

    def test_authenticated_sees_every_hash(self) -> None:
        client = Client()
        client.force_login(self.user)

        resp = client.get(reverse("viewer:image-data-list", args=[self.archive.pk]))

        image = resp.context["results"].object_list[0]
        self.assertEqual(image.hash_list, [("sha1", "a" * 40), ("dhash", "c" * 16), ("phash", "b" * 16)])
        self.assertContains(resp, 'data-copy-sha1="{}"'.format("c" * 16))
