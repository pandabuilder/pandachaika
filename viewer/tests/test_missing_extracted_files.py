"""Archives marked as extracted whose extracted files were deleted from disk, with their size not stored."""

import os
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import Archive, Image
from viewer.services.archive_extraction import ArchiveExtractionService
from viewer.services.archive_page_order import ArchivePageOrderService
from viewer.services.image_sizes import backfill_image_sizes
from viewer.tests.support import ClassTempMediaMixin, image_bytes, make_user, run_task
from viewer.tests.test_archive_flatten import make_archive
from workers.models import TaskQueue
from workers.result_summary import summarize_task


def png(color: int) -> bytes:
    return image_bytes((6, 8), (color, color, color), "PNG")


class MissingExtractedFilesTests(ClassTempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = make_user("missing_files_user", "manage_archive")
        self.archive = make_archive(self.user, "missing", {"001.png": png(1), "002.png": png(2)})
        self.break_archive(self.archive)

    @staticmethod
    def break_archive(archive: Archive) -> None:
        """Extracted pages whose files are gone, sizes not stored, no zip entries yet."""
        folder = f"images/extracted/archive_{archive.pk}"
        for image in Image.objects.filter(archive=archive):
            Image.objects.filter(pk=image.pk).update(
                extracted=True,
                image=f"{folder}/full/{image.position:03}.png",
                thumbnail=f"{folder}/thumb/{image.position:03}.png",
                image_width=None,
                image_height=None,
                thumbnail_width=None,
                thumbnail_height=None,
                zip_member=None,
            )
        Archive.objects.filter(pk=archive.pk).update(extracted=True)
        archive.refresh_from_db()

    def test_pages_load_without_their_files(self) -> None:
        images = list(Image.objects.filter(archive=self.archive).order_by("position"))

        self.assertEqual(len(images), 2)
        self.assertEqual((images[0].thumbnail_width, images[0].thumbnail_height), (None, None))

    def test_archive_page_opens_and_reduce_clears_the_pages(self) -> None:
        client = Client()
        client.force_login(self.user)
        self.assertEqual(client.get(reverse("viewer:archive", args=[self.archive.pk])).status_code, 200)

        self.assertTrue(ArchiveExtractionService.reduce(self.archive))

        self.archive.refresh_from_db()
        self.assertFalse(self.archive.extracted)
        self.assertFalse(Image.objects.filter(archive=self.archive, extracted=True).exists())
        self.assertFalse(Image.objects.filter(archive=self.archive).exclude(image="").exclude(image=None).exists())

    def test_backfill_stores_the_entries(self) -> None:
        totals = ArchivePageOrderService.backfill_all()

        self.assertEqual(totals["filled"], 2)
        self.assertEqual(
            list(self.archive.image_set.order_by("position").values_list("zip_member", flat=True)),
            ["001.png", "002.png"],
        )

    def test_backfill_goes_on_after_an_archive_that_fails(self) -> None:
        other = make_archive(self.user, "other", {"001.png": png(3)})
        Image.objects.filter(archive=other).update(zip_member=None)
        original = ArchivePageOrderService.backfill_zip_members.__func__  # type: ignore[attr-defined]

        def fail_on_first(cls: type[ArchivePageOrderService], archive: Archive):  # type: ignore[no-untyped-def]
            if archive.pk == self.archive.pk:
                raise ValueError("broken")
            return original(cls, archive)

        with (
            patch.object(ArchivePageOrderService, "backfill_zip_members", classmethod(fail_on_first)),
            self.assertLogs("viewer.services.archive_page_order", "ERROR"),
        ):
            totals = ArchivePageOrderService.backfill_all()

        self.assertEqual((totals["archives"], totals["unreadable"], totals["filled"]), (2, 1, 1))
        self.assertFalse(Image.objects.filter(archive=other, zip_member__isnull=True).exists())


class BackfillImageSizesTests(ClassTempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = make_user("image_sizes_user")
        self.archive = make_archive(self.user, "sizes", {"001.png": png(1), "002.png": png(2), "003.png": png(3)})
        folder = f"images/extracted/archive_{self.archive.pk}/thumb"
        os.makedirs(os.path.join(settings.MEDIA_ROOT, folder), exist_ok=True)
        files = {1: image_bytes((6, 8), (1, 1, 1), "PNG"), 3: b"not an image"}
        for image in Image.objects.filter(archive=self.archive):
            name = f"{folder}/{image.position:03}.png"
            if image.position in files:
                with open(os.path.join(settings.MEDIA_ROOT, name), "wb") as f:
                    f.write(files[image.position])
            Image.objects.filter(pk=image.pk).update(thumbnail=name, thumbnail_width=None, thumbnail_height=None)

    def sizes(self) -> list[tuple[int | None, int | None]]:
        return list(
            Image.objects.filter(archive=self.archive)
            .order_by("position")
            .values_list("thumbnail_width", "thumbnail_height")
        )

    def test_stores_the_sizes_it_can_read(self) -> None:
        with self.assertLogs("viewer.services.image_sizes", "WARNING"):
            totals = backfill_image_sizes()

        self.assertEqual(totals, {"filled": 1, "missing": 1, "unreadable": 1})
        self.assertEqual(self.sizes(), [(6, 8), (None, None), (None, None)])

        # Only rows without a size are read again.
        with patch("viewer.services.image_sizes.read_image_size", side_effect=OSError("unreadable")) as read:
            backfill_image_sizes()
        self.assertEqual(read.call_count, 2)

    def test_tools_page_runs_it_in_the_worker(self) -> None:
        client = Client()
        client.force_login(make_user("image_sizes_admin", superuser=True))

        response = client.post(reverse("viewer:tools-id", args=["backfill_image_sizes"]), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        task = TaskQueue.objects.get(task_type="image_sizes_backfill_worker")
        self.assertEqual(client.get(reverse("viewer:tools")).context["active_tasks"]["backfill_image_sizes"], task)
        duplicate = client.post(reverse("viewer:tools-api", args=["backfill_image_sizes"]))
        self.assertIn("already running", duplicate.json()["error"])

        with self.assertLogs("viewer.services.image_sizes", "WARNING"):
            task = run_task(task)

        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.result)
        self.assertEqual(self.sizes()[0], (6, 8))
        summary = summarize_task(task)
        assert summary is not None
        self.assertEqual(summary.text, "1 image size stored (1 missing, 1 unreadable)")
