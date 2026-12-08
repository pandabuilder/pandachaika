"""Tests for the "No local thumbnail" filter and the "Refetch Thumbnail" action of /manage-galleries/."""

from unittest.mock import MagicMock, patch

from django.core.files.base import ContentFile
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import EventLog, Gallery
from viewer.tests.support import ClassTempMediaMixin, image_bytes, make_user, run_task
from workers.models import TaskQueue


class ManageGalleriesThumbnailTests(ClassTempMediaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = make_user("admin_user", superuser=True)
        cls.missing = Gallery.objects.create(
            gid="1", provider="panda", title="Missing", thumbnail_url="https://example.com/t/1.jpg"
        )
        cls.no_url = Gallery.objects.create(gid="2", provider="panda", title="No URL", thumbnail_url="")
        cls.null_url = Gallery.objects.create(gid="3", provider="panda", title="Null URL", thumbnail_url=None)
        cls.has_thumb = Gallery.objects.create(
            gid="4", provider="panda", title="Has thumb", thumbnail_url="https://example.com/t/4.jpg"
        )
        cls.has_thumb.thumbnail.save("4.jpg", ContentFile(image_bytes((1, 1))), save=True)

    def setUp(self):
        self.client.force_login(self.admin_user)
        self.url = reverse("viewer:manage-galleries")

    def test_missing_thumbnail_file_queryset(self):
        self.assertEqual(
            list(Gallery.objects.missing_thumbnail_file().values_list("pk", flat=True)), [self.missing.pk]
        )

    def test_missing_thumbnail_filter(self):
        resp = self.client.get(self.url, {"missing_thumbnail": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([g.pk for g in resp.context["results"]], [self.missing.pk])
        self.assertContains(resp, "No local thumbnail")

        resp_all = self.client.get(self.url)
        self.assertEqual(resp_all.context["results"].paginator.count, 4)

    def test_refetch_thumbnail_action_queues_selected_galleries_with_url(self):
        self.client.post(
            self.url,
            {
                "refetch_thumbnail": "1",
                "reason": "backfill",
                f"sel-{self.missing.pk}": str(self.missing.pk),
                f"sel-{self.no_url.pk}": str(self.no_url.pk),
                f"sel-{self.has_thumb.pk}": str(self.has_thumb.pk),
            },
        )
        task = TaskQueue.objects.get(task_type="gallery_thumbnail_worker")
        self.assertEqual(sorted(task.args), sorted([self.missing.pk, self.has_thumb.pk]))
        self.assertEqual(task.reason, "backfill")
        self.assertEqual(task.user, self.admin_user)

    def test_refetch_thumbnail_action_run_for_all_uses_filter(self):
        self.client.post(
            self.url + "?missing_thumbnail=1",
            {"refetch_thumbnail": "1", "run_for_all": "1"},
        )
        task = TaskQueue.objects.get(task_type="gallery_thumbnail_worker")
        self.assertEqual(task.args, [self.missing.pk])

    def test_refetch_thumbnail_action_without_url_queues_nothing(self):
        resp = self.client.post(
            self.url, {"refetch_thumbnail": "1", f"sel-{self.no_url.pk}": str(self.no_url.pk)}, follow=True
        )
        self.assertFalse(TaskQueue.objects.filter(task_type="gallery_thumbnail_worker").exists())
        self.assertContains(resp, "No selected galleries have a thumbnail URL.")

    def test_refetch_thumbnail_requires_permission(self):
        plain_client = Client()
        plain_client.force_login(make_user("plain", staff=True))
        plain_client.post(self.url, {"refetch_thumbnail": "1", f"sel-{self.missing.pk}": str(self.missing.pk)})
        self.assertFalse(TaskQueue.objects.filter(task_type="gallery_thumbnail_worker").exists())

    def test_worker_reports_fetched_and_failed(self):
        failing = Gallery.objects.create(
            gid="5", provider="panda", title="Failing", thumbnail_url="https://example.com/t/5.jpg"
        )
        task = TaskQueue.objects.create(
            task_type="gallery_thumbnail_worker",
            args=[self.missing.pk, failing.pk, self.no_url.pk],
            user=self.admin_user,
        )

        def fake_fetch(gallery_self, force_redownload=False, force_provider=None):
            return gallery_self.pk == self.missing.pk

        with patch.object(Gallery, "fetch_thumbnail", autospec=True, side_effect=fake_fetch):
            run_task(task)

        self.assertEqual(task.result, {"fetched": 1, "failed": 1, "failed_gallery_ids": [failing.pk]})
        events = EventLog.objects.filter(action="REFETCH_THUMBNAIL")
        self.assertEqual(events.count(), 2)
        self.assertEqual(events.get(object_id=failing.pk).result, "failed")

    def test_fetch_thumbnail_returns_false_on_error_status(self):
        from viewer.services import gallery_ingestion

        response = MagicMock(status_code=404)
        with patch.object(gallery_ingestion, "request_with_retries", return_value=response):
            self.assertFalse(self.missing.fetch_thumbnail())
        response.iter_content.assert_not_called()
        self.missing.refresh_from_db()
        self.assertFalse(self.missing.thumbnail)
