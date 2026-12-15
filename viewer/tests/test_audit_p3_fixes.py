"""Tests for the P3 items of the performance audit (TODO.md)."""

import io
import typing
from unittest.mock import patch

import imagehash
import numpy as np
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image as PImage
from PIL import JpegImagePlugin

from core.base.hashing import calc_phash
from core.base.image_ops import flatten_to_rgb, img_to_thumbnail
from core.base.setup import Settings
from core.workers.download_progress import DownloadProgressChecker
from viewer.models import Archive, DownloadEvent, Gallery, Image, UserArchivePrefs
from viewer.tests.factories import ArchiveFactory, GalleryFactory
from viewer.tests.support import make_user
from viewer.tests.test_archive_reader_zip import V1, ReadFromZipTestCase
from viewer.views.api.handlers.reader import MAX_ARCHIVE_IMAGES_POSITIONS


class DownloadProgressWriteTests(TestCase):
    def setUp(self) -> None:
        self.checker = DownloadProgressChecker(Settings(load_from_disk=False))

    def event(self, **fields) -> DownloadEvent:
        archive = Archive.objects.create(title="downloading", match_type="torrent", crc32="", user=None)
        event = DownloadEvent.objects.create(
            name="ev", method="torrent", download_id="d1", archive=archive, status="in_progress", **fields
        )
        return DownloadEvent.objects.select_related("archive").get(pk=event.pk)

    def test_unchanged_downloads_are_not_saved(self) -> None:
        event = self.event(progress=40.0)
        with patch.object(DownloadEvent, "save") as save:
            self.checker.check_torrent_progress(event, 40.0)
            self.checker.check_torrent_progress(event, None)
        save.assert_not_called()

    def test_progress_changes_are_saved(self) -> None:
        event = self.event(progress=40.0)
        self.checker.check_torrent_progress(event, 55.0)
        event.refresh_from_db()
        self.assertEqual(event.progress, 55.0)

    def test_the_loaded_archive_is_not_read_again(self) -> None:
        event = self.event(progress=40.0)
        with CaptureQueriesContext(connection) as queries:
            self.checker.check_torrent_progress(event, None)
        self.assertEqual(len(queries), 0)

    def test_an_archive_completed_since_it_was_loaded_is_not_deleted_after_the_lifespan(self) -> None:
        self.checker.settings.max_torrent_lifespan = 1
        self.checker.settings.max_torrent_lifespan_type = "seconds"
        event = self.event(progress=40.0)
        DownloadEvent.objects.filter(pk=event.pk).update(create_date=event.create_date.replace(year=2000))
        event.create_date = event.create_date.replace(year=2000)
        archive_pk = typing.cast(int, event.archive_id)
        Archive.objects.filter(pk=archive_pk).update(crc32="A1B2C3D4")

        self.checker.check_torrent_progress(event, None)

        event.refresh_from_db()
        self.assertEqual(event.status, DownloadEvent.Status.COMPLETED)
        self.assertTrue(Archive.objects.filter(pk=archive_pk).exists())


class ArchiveDetailPageTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("archive_page_reader")

    def setUp(self) -> None:
        self.client = Client()
        self.client.force_login(self.user)
        self.archive = typing.cast(Archive, ArchiveFactory(public=True))

    def test_viewing_an_archive_does_not_create_preferences(self) -> None:
        response = self.client.get(reverse("viewer:archive", args=(self.archive.pk,)))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(UserArchivePrefs.objects.exists())
        self.assertEqual(response.context["user_archive_preferences"].favorite_group, 0)

    def test_existing_preferences_are_shown(self) -> None:
        UserArchivePrefs.objects.create(user=self.user, archive=self.archive, favorite_group=1)
        response = self.client.get(reverse("viewer:archive", args=(self.archive.pk,)))
        self.assertEqual(response.context["user_archive_preferences"].favorite_group, 1)

    def test_images_are_paginated_without_loading_them_all(self) -> None:
        Image.objects.bulk_create(
            [Image(archive=self.archive, position=position, extracted=True) for position in range(1, 41)]
        )
        response = self.client.get(reverse("viewer:archive", args=(self.archive.pk,)), {"view": "thumbnails", "page": "2"})
        page = response.context["images"]
        self.assertEqual(page.paginator.count, 40)
        self.assertEqual([image.position for image in page.object_list], list(range(31, 41)))

    def test_archives_without_images_have_no_page(self) -> None:
        response = self.client.get(reverse("viewer:archive", args=(self.archive.pk,)))
        self.assertIsNone(response.context["images"])


class ManagerPagesQueryTests(TestCase):
    user: User

    @classmethod
    def setUpTestData(cls) -> None:
        cls.user = make_user("manager_staff", staff=True)

    def setUp(self) -> None:
        self.client = Client()
        self.client.force_login(self.user)

    def add_galleries(self, count: int) -> None:
        for _ in range(count):
            gallery = GalleryFactory(filesize=1000, filecount=10)
            ArchiveFactory(gallery=gallery, user=self.user, filesize=900, filecount=10)
            ArchiveFactory(gallery=gallery, user=self.user, filesize=1000, filecount=10)

    def query_count(self, url: str) -> int:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return len(queries)

    def test_archives_are_fetched_once_per_page(self) -> None:
        for name in ("viewer:repeated-archives", "viewer:archive-filesize-different"):
            with self.subTest(name):
                Gallery.objects.all().delete()
                self.add_galleries(2)
                few = self.query_count(reverse(name))
                self.add_galleries(4)
                many = self.query_count(reverse(name))
                self.assertEqual(few, many)


class ColourConversionTests(TestCase):
    def grayscale_images(self) -> list[PImage.Image]:
        values = np.random.default_rng(3).integers(0, 256, (300, 200), dtype=np.uint8)
        buf = io.BytesIO()
        PImage.fromarray(values.astype(np.uint16) * 257).save(buf, "PNG")
        return [
            PImage.fromarray(values),
            PImage.open(io.BytesIO(buf.getvalue())),
            PImage.fromarray(values.astype(np.float32) / 255),
            PImage.fromarray(values).convert("P"),
            PImage.fromarray(np.dstack([values, values // 2, 255 - values]).astype(np.uint8)),
        ]

    def test_phash_is_unchanged(self) -> None:
        for image in self.grayscale_images():
            with self.subTest(mode=image.mode):
                self.assertEqual(calc_phash(image), str(imagehash.phash(flatten_to_rgb(image))))

    def test_grayscale_thumbnails_match_converting_first(self) -> None:
        values = np.tile(np.linspace(0, 255, 400).astype(np.uint8), (600, 1))
        thumbnail = img_to_thumbnail(PImage.fromarray(values))
        expected = PImage.fromarray(values).convert("RGB")
        expected.thumbnail((250, 362.5), PImage.Resampling.LANCZOS)
        self.assertEqual(thumbnail.mode, "RGB")
        self.assertEqual(thumbnail.size, expected.size)
        difference = np.abs(np.asarray(thumbnail, dtype=int) - np.asarray(expected, dtype=int))
        self.assertLessEqual(int(difference.max()), 1)

    def test_jpeg_thumbnails_are_decoded_at_a_smaller_scale(self) -> None:
        buf = io.BytesIO()
        PImage.new("RGB", (4000, 6000), (10, 20, 30)).save(buf, "JPEG")
        with PImage.open(io.BytesIO(buf.getvalue())) as image, patch.object(
            JpegImagePlugin.JpegImageFile, "draft", autospec=True, side_effect=JpegImagePlugin.JpegImageFile.draft
        ) as draft:
            thumbnail = img_to_thumbnail(image)
        draft.assert_called()
        self.assertLessEqual(thumbnail.size[0], 250)
        self.assertEqual(thumbnail.size[1], 362)


class ArchiveImagesHandlerTests(ReadFromZipTestCase):
    def test_images_come_in_the_requested_order_once(self) -> None:
        pages = self.images(self.client, self.archive, 3, 1, 3, 2)
        self.assertEqual([page["position"] for page in pages], [3, 1, 2])

    def test_the_archive_is_read_once(self) -> None:
        Image.objects.filter(archive=self.archive).update(original_width=None, original_height=None)
        query = "&".join(f"i={position}" for position in (1, 2, 3))
        with CaptureQueriesContext(connection) as queries:
            pages = self.client.get(f"{V1}?archive-images={self.archive.pk}&{query}").json()
        self.assertEqual([page["width"] for page in pages], [30, 80, 30])
        archive_queries = [q["sql"] for q in queries if 'FROM "viewer_archive"' in q["sql"]]
        self.assertEqual(len(archive_queries), 1)
        self.assertNotIn('JOIN "viewer_archive"', " ".join(q["sql"] for q in queries if "viewer_image" in q["sql"]))

    def test_positions_must_be_integers(self) -> None:
        response = self.client.get(V1, {"archive-images": str(self.archive.pk), "i": ["1", "x"]})
        self.assertEqual(response.status_code, 400)

    def test_requested_positions_are_capped(self) -> None:
        positions = [str(position) for position in range(1, MAX_ARCHIVE_IMAGES_POSITIONS + 2)]
        response = self.client.get(V1, {"archive-images": str(self.archive.pk), "i": positions})
        self.assertEqual(response.status_code, 400)
        response = self.client.get(V1, {"archive-images": str(self.archive.pk), "i": positions[:-1]})
        self.assertEqual(response.status_code, 200)

