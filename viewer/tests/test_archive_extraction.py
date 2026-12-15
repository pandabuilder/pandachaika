import io
import os
import tempfile
import typing
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
import numpy as np
from PIL import ExifTags, Image as PImage, ImageChops, ImageOps

from core.base.image_ops import downscale_upright, img_to_thumbnail
from core.base.process_pool import run_tasks_in_pool, shutdown_process_pool
from viewer.models import Archive
from viewer.services.archive_extraction import ArchiveExtractionService
from viewer.tests.pool_tasks import double_or_fail, double_or_kill_process
from viewer.tests.support import TempMediaMixin, zip_bytes


def make_image(
    size: tuple[int, int] = (120, 80), fmt: str = "JPEG", mode: str = "RGB", orientation: int | None = None
) -> bytes:
    # A gradient, so that a wrong rotation changes the image.
    im = PImage.merge(
        "RGB",
        (
            PImage.linear_gradient("L").resize(size),
            PImage.linear_gradient("L").rotate(90).resize(size),
            PImage.new("L", size, 90),
        ),
    ).convert(mode)
    exif = PImage.Exif()
    if orientation:
        exif[ExifTags.Base.Orientation] = orientation
    buf = io.BytesIO()
    im.save(buf, fmt, exif=exif)
    return buf.getvalue()


class DownscaleUprightTests(SimpleTestCase):
    @staticmethod
    def get_box(width: int, height: int) -> tuple[float, float]:
        return (150 if width > height else 90), 9999

    def assert_same_as_transposing_first(self, data: bytes) -> None:
        expected = ImageOps.exif_transpose(PImage.open(io.BytesIO(data))).convert("RGB")
        expected.thumbnail(self.get_box(*expected.size), PImage.Resampling.LANCZOS)

        result = downscale_upright(PImage.open(io.BytesIO(data)), self.get_box)

        self.assertEqual(result.mode, "RGB")
        self.assertEqual(result.size, expected.size)
        # As grayscale, to have a single maximum difference
        difference = ImageChops.difference(result, expected).convert("L").tobytes()
        self.assertLessEqual(max(difference), 6)

    def test_orientations(self) -> None:
        for fmt in ("JPEG", "PNG", "WEBP"):
            for size in ((1200, 800), (800, 1200)):
                for orientation in (None, *range(1, 9)):
                    with self.subTest(fmt=fmt, size=size, orientation=orientation):
                        self.assert_same_as_transposing_first(make_image(size, fmt, orientation=orientation))

    def test_modes(self) -> None:
        for fmt, mode in (
            ("JPEG", "L"),
            ("JPEG", "CMYK"),
            ("PNG", "L"),
            ("PNG", "LA"),
            ("PNG", "P"),
            ("PNG", "RGBA"),
            ("PNG", "1"),
            ("GIF", "P"),
        ):
            for orientation in (None, 6):
                with self.subTest(fmt=fmt, mode=mode, orientation=orientation):
                    self.assert_same_as_transposing_first(
                        make_image((400, 300), fmt, mode, None if fmt == "GIF" else orientation)
                    )

    def test_16_bit_grayscale_is_scaled_not_clamped(self) -> None:
        # Pillow's convert() clamps 16-bit values to 255, which turned these pages almost all white.
        gray = PImage.linear_gradient("L").resize((90, 120))
        wide = PImage.fromarray(np.asarray(gray, dtype=np.uint16) * 257)
        buf = io.BytesIO()
        wide.save(buf, "PNG")
        opened = PImage.open(io.BytesIO(buf.getvalue()))
        self.assertTrue(opened.mode.startswith("I"))

        result = downscale_upright(opened, self.get_box)

        self.assertEqual(result.mode, "RGB")
        self.assertEqual(result.size, gray.size)
        self.assertLessEqual(max(ImageChops.difference(result.convert("L"), gray).tobytes()), 1)

    def test_small_images_are_not_enlarged(self) -> None:
        self.assertEqual(
            downscale_upright(PImage.open(io.BytesIO(make_image((60, 40)))), self.get_box).size, (60, 40)
        )


class ImgToThumbnailTests(SimpleTestCase):
    @staticmethod
    def open_16_bit_png(values: np.ndarray) -> PImage.Image:
        buf = io.BytesIO()
        PImage.fromarray(values.astype(np.uint16)).save(buf, "PNG")
        return PImage.open(io.BytesIO(buf.getvalue()))

    def test_16_bit_grayscale_keeps_its_brightness(self) -> None:
        # Each image used to be stretched from its own darkest to brightest value: flat pages divided by zero, and
        # low-contrast ones came out with more contrast than the page.
        low_contrast = np.tile(np.linspace(20000, 50000, 300), (400, 1))
        for name, values in (
            ("white", np.full((400, 300), 65535)),
            ("black", np.zeros((400, 300))),
            ("gray", np.full((400, 300), 32896)),
            ("low contrast", low_contrast),
        ):
            with self.subTest(name):
                opened = self.open_16_bit_png(values)
                self.assertTrue(opened.mode.startswith("I"))

                result = img_to_thumbnail(opened)

                self.assertEqual(result.mode, "RGB")
                self.assertEqual(result.size, (250, 333))
                low, high = typing.cast(tuple[int, int], result.convert("L").getextrema())
                self.assertAlmostEqual(low, values.min() / 257, delta=2)
                self.assertAlmostEqual(high, values.max() / 257, delta=2)

    def test_wide_width_applies_only_to_images_wider_than_tall(self) -> None:
        self.assertEqual(img_to_thumbnail(PImage.new("RGB", (1000, 700))).size, (250, 175))
        self.assertEqual(img_to_thumbnail(PImage.new("RGB", (1000, 700)), wide_width=500).size, (500, 350))
        self.assertEqual(img_to_thumbnail(PImage.new("RGB", (700, 1000)), wide_width=500).size, (250, 357))
        # The height still limits wide images.
        self.assertEqual(img_to_thumbnail(PImage.new("RGB", (1100, 1000)), wide_width=500).size, (398, 362))

    def test_float_grayscale_is_scaled_from_0_to_1(self) -> None:
        result = img_to_thumbnail(PImage.new("F", (300, 400), 0.5))
        for value in typing.cast(tuple[int, int], result.convert("L").getextrema()):
            self.assertAlmostEqual(value, 0.5 * 255, delta=1)


class RunTasksInPoolTests(TestCase):
    def tearDown(self) -> None:
        shutdown_process_pool()
        super().tearDown()

    def test_results_are_in_order_and_activity_is_reported(self) -> None:
        on_task_done = MagicMock()
        self.assertEqual(run_tasks_in_pool(double_or_fail, range(10), on_task_done), [x * 2 for x in range(10)])
        self.assertEqual(on_task_done.call_count, 10)
        self.assertEqual(run_tasks_in_pool(double_or_fail, []), [])

    def test_task_errors_are_raised(self) -> None:
        with self.assertNoLogs("core.base.process_pool", level="WARNING"), self.assertRaises(ValueError):
            run_tasks_in_pool(double_or_fail, [1, -1, 2])

    def test_unavailable_pool_runs_in_process(self) -> None:
        with (
            patch("core.base.process_pool.get_process_pool", side_effect=RuntimeError("Pool unavailable")),
            self.assertLogs("core.base.process_pool", level="WARNING"),
        ):
            self.assertEqual(run_tasks_in_pool(double_or_fail, [1, 2]), [2, 4])

    def test_killed_process_runs_the_remaining_tasks_in_process(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            marker_path = os.path.join(folder, "killed")
            with self.assertLogs("core.base.process_pool", level="WARNING"):
                results = run_tasks_in_pool(
                    double_or_kill_process, [(x, os.getpid(), marker_path) for x in range(6)]
                )
            self.assertEqual(results, [0, 2, 4, 6, 8, 10])
            # The task did run in the pool
            self.assertTrue(os.path.exists(marker_path))

    def test_only_the_tasks_that_did_not_run_are_run_in_process(self) -> None:
        done: Future[int] = Future()
        done.set_result(100)
        cancelled: Future[int] = Future()
        cancelled.cancel()
        cancelled.set_running_or_notify_cancel()
        broken: Future[int] = Future()
        broken.set_exception(BrokenProcessPool("killed"))
        pool = MagicMock()
        pool.submit.side_effect = [done, cancelled, broken]
        with (
            patch("core.base.process_pool.get_process_pool", return_value=pool),
            self.assertLogs("core.base.process_pool", level="WARNING"),
        ):
            self.assertEqual(run_tasks_in_pool(double_or_fail, [1, 2, 3]), [100, 4, 6])


class ArchiveExtractionTests(TempMediaMixin, TestCase):
    user: User

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user(username="extractor", password="password123")

    def setUp(self) -> None:
        super().setUp()

    def create_archive(self, zip_data: bytes) -> Archive:
        archive = Archive.objects.create(title="Extraction", user=self.user)
        archive.zipped.save("extraction.zip", ContentFile(zip_data), save=True)
        archive.create_missing_images()
        return archive

    def extracted_files(self) -> list[str]:
        folder = os.path.join(self.media_root, "images", "extracted")
        return [name for _, _, names in os.walk(folder) for name in names]

    def assert_not_extracted(self, archive: Archive) -> None:
        archive.refresh_from_db()
        self.assertFalse(archive.extracted)
        self.assertFalse(archive.image_set.filter(extracted=True).exists())
        self.assertEqual(self.extracted_files(), [])

    def test_extract_keeps_the_files_and_their_order(self) -> None:
        pages = {f"{i:02d}.jpg": make_image((100 + i, 200)) for i in range(1, 8)}
        archive = self.create_archive(zip_bytes({**pages, "info.txt": b"text"}))
        activity_callback = MagicMock()
        setattr(archive, "_activity_callback", activity_callback)

        self.assertTrue(ArchiveExtractionService.extract(archive))

        archive.refresh_from_db()
        self.assertTrue(archive.extracted)
        self.assertGreaterEqual(activity_callback.call_count, len(pages))
        images = list(archive.image_set.all())
        self.assertEqual(len(images), len(pages))
        for image, data in zip(images, pages.values()):
            with open(image.image.path, "rb") as f:
                self.assertEqual(f.read(), data)
            self.assertEqual((image.image_width, image.image_height), (100 + image.position, 200))
            with PImage.open(image.thumbnail.path) as thumb:
                self.assertEqual(thumb.size, (image.thumbnail_width, image.thumbnail_height))

    def test_extract_resized_uses_the_upright_size(self) -> None:
        vertical = settings.CRAWLER_SETTINGS.vertical_image_max_width
        horizontal = settings.CRAWLER_SETTINGS.horizontal_image_max_width
        archive = self.create_archive(
            zip_bytes(
                {
                    "01.png": make_image((vertical * 2, vertical * 3), "PNG"),
                    "02.jpg": make_image((horizontal * 2, horizontal)),
                    # Stored as horizontal, shown as vertical
                    "03.jpg": make_image((vertical * 3, vertical * 2), orientation=6),
                }
            )
        )

        self.assertTrue(ArchiveExtractionService.extract(archive, resized=True))

        self.assertEqual(
            [(image.image_width, image.image_height) for image in archive.image_set.all()],
            [(vertical, vertical * 3 // 2), (horizontal, horizontal // 2), (vertical, vertical * 3 // 2)],
        )

    def test_extract_nested_zip(self) -> None:
        pages = [make_image((100 + i, 150)) for i in range(3)]
        nested = zip_bytes({"01.jpg": pages[1], "02.jpg": pages[2]})
        archive = self.create_archive(zip_bytes({"01.jpg": pages[0], "02.zip": nested}))

        self.assertTrue(ArchiveExtractionService.extract(archive))

        extracted = []
        for image in archive.image_set.all():
            with open(image.image.path, "rb") as f:
                extracted.append(f.read())
        self.assertEqual(extracted, pages)

    def test_corrupt_members_fail_without_leaving_files(self) -> None:
        text = b"some text that is stored uncompressed"
        page = make_image((300, 200), "PNG")
        nested_page = make_image((200, 300), "PNG")
        members = {
            "01.jpg": make_image(),
            "02.png": page,
            "03.zip": zip_bytes({"01.png": nested_page}),
            "info.txt": text,
        }
        zip_data = zip_bytes(members)
        for name, content in (("image", page), ("nested zip", nested_page), ("other file", text)):
            for resized in (False, True):
                with self.subTest(name=name, resized=resized):
                    # The last byte of a PNG is part of the CRC of its IEND chunk, which Pillow doesn't need.
                    position = zip_data.index(content) + len(content) - 1
                    corrupt = bytearray(zip_data)
                    corrupt[position] ^= 0xFF
                    archive = self.create_archive(bytes(corrupt))
                    with self.assertLogs("viewer.services.archive_extraction", level="ERROR"):
                        self.assertFalse(ArchiveExtractionService.extract(archive, resized=resized))
                    self.assert_not_extracted(archive)

    def test_invalid_image_fails_without_leaving_files(self) -> None:
        archive = self.create_archive(zip_bytes({"01.jpg": make_image(), "02.jpg": b"not an image"}))
        with self.assertRaises(OSError):
            ArchiveExtractionService.extract(archive)
        self.assert_not_extracted(archive)
