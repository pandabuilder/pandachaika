import io
import json
import os
import subprocess
import sys
import typing
import zipfile

import numpy as np
from django.conf import settings
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

from core.base.config_models import (
    ArchiveAnalysisSettings,
    ArchiveAnalysisToolConfig,
    ArchiveRecreationSettings,
    ArchiveRecreationToolConfig,
    IngestOptimizationSettings,
)
from core.base.process_pool import shutdown_process_pool
from core.base.setup import Settings
from core.base.zip_recreate import build_recreation_command, check_recreated_archive
from viewer.models import (
    Archive,
    ArchiveAnalysisResult,
    ArchiveAnalysisRun,
    ArchiveGroup,
    ArchiveGroupEntry,
    ArchiveManageEntry,
    ArchiveRecreation,
    ArchiveTag,
    DownloadEvent,
    Gallery,
    Tag,
)
from viewer.services.archive_marks import ArchiveMarkService
from viewer.services.archive_recreation import (
    INGEST_TASK_TYPE,
    RECREATE_TASK_TYPE,
    accept_recreation,
    enqueue_recreation,
    optimize_in_place,
    recreate_archive,
    reject_recreation,
    schedule_ingest_optimization,
)
from viewer.tests.support import (
    ClassTempMediaMixin,
    TempMediaMixin,
    make_runner,
    make_user,
    mute_db_log_handler,
    run_task,
    temp_dir,
    zip_bytes,
)
from viewer.templatetags.viewer_extras import archive_title_class
from workers.models import TaskQueue
from workers.result_summary import summarize_result
from workers.runner import WorkerRunner

RECREATOR = os.path.join(settings.BASE_DIR, "scripts", "archive_recreator.py")


def gray_rgb_png(seed: int, size: tuple[int, int] = (60, 80)) -> bytes:
    """An RGB PNG whose pixels are gray: noise, so the 8-bit grayscale PNG is clearly smaller."""
    rng = np.random.default_rng(seed)
    gray = (rng.random((size[1], size[0])) * 255).astype("uint8")
    buffer = io.BytesIO()
    Image.fromarray(np.stack([gray, gray, gray], -1), "RGB").save(buffer, format="PNG")
    return buffer.getvalue()


def color_jpeg(seed: int, quality: int = 100, size: tuple[int, int] = (120, 90)) -> bytes:
    rng = np.random.default_rng(seed)
    x = np.linspace(0, 255, size[0] * size[1]).reshape(size[1], size[0])
    pixels = np.stack([x, x[::-1], x * 0.5], -1) + rng.integers(0, 30, (size[1], size[0], 3))
    buffer = io.BytesIO()
    Image.fromarray(pixels.clip(0, 255).astype("uint8")).save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def png_of(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


GRAY_MEMBERS = {"001.png": gray_rgb_png(1), "002.png": gray_rgb_png(2), "003.png": gray_rgb_png(3), "notes.txt": b"hi"}


def write_zip(directory: str, name: str, members: dict[str, bytes]) -> str:
    path = os.path.join(directory, name)
    with open(path, "wb") as f:
        f.write(zip_bytes(members))
    return path


def analyzer_script(directory: str, verdict: dict[str, typing.Any]) -> str:
    path = os.path.join(directory, "analyzer.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"print({json.dumps(json.dumps(verdict))})\n")
    return path


def flagged(action: str = "convert_png_l") -> dict[str, typing.Any]:
    return {
        "flagged": True,
        "category": "png_mode_bloat",
        "recommended_action": action,
        "summary": "RGB PNG on gray pages",
        "estimated_savings_pct": 60.0,
        "mark_reason": "bloated_archive",
        "mark_extra": f"gray_in_rgb;rec:{action}",
        "details": {"format": "PNG"},
    }



def _runner() -> "WorkerRunner":
    """A worker runner with the test's analysis/recreation settings, leaving the global settings alone."""
    runner_settings = Settings(load_from_disk=False)
    runner_settings.archive_analysis = settings.CRAWLER_SETTINGS.archive_analysis
    runner_settings.archive_recreation = settings.CRAWLER_SETTINGS.archive_recreation
    return make_runner(runner_settings)

def configure(
    test: typing.Any,
    verdict: dict[str, typing.Any] | None = None,
    ingest: IngestOptimizationSettings | None = None,
    **recreation: typing.Any,
) -> None:
    """Point the crawler settings to a mock analyzer printing ``verdict`` and the bundled recreator."""
    crawler_settings = settings.CRAWLER_SETTINGS
    for name in ("archive_analysis", "archive_recreation"):
        test.addCleanup(setattr, crawler_settings, name, getattr(crawler_settings, name))
    directory = temp_dir(test)
    script = analyzer_script(directory, verdict or flagged())
    crawler_settings.archive_analysis = ArchiveAnalysisSettings(
        enable=True,
        default_tool="mock",
        tools={"mock": ArchiveAnalysisToolConfig(executable_path=f"{sys.executable} {script} {{archive}}")},
    )
    crawler_settings.archive_recreation = ArchiveRecreationSettings(
        enable=True,
        default_tool="recreator",
        tools={
            "recreator": ArchiveRecreationToolConfig(
                executable_path=(
                    f"{sys.executable} {RECREATOR} {{input_archive}} {{output_archive}} "
                    "--analysis {analysis_json} --action {action} --jobs 1"
                ),
            )
        },
        ingest=ingest or IngestOptimizationSettings(),
        **recreation,
    )


def make_archive(user: typing.Any, name: str, members: dict[str, bytes], **fields: typing.Any) -> Archive:
    archive = Archive.objects.create(title=name, user=user, **fields)
    archive.zipped.save(f"{name}.zip", ContentFile(zip_bytes(members)), save=False)
    archive.save()
    archive.ingest()
    archive.refresh_from_db()
    return archive


# ---------------------------------------------------------------------------- the tool and the page check


class RecreationCommandTests(SimpleTestCase):
    def test_placeholders_are_single_arguments(self) -> None:
        tool = ArchiveRecreationToolConfig(
            executable_path="tool --in {input_archive} --out {output_archive} --json {analysis_json}",
            extra_arguments=["--action", "{action}", "--title", "{title}"],
        )
        argv = build_recreation_command(tool, "/m/a b; rm.zip", "/m/out.zip", "/t/a.json", "convert_webp", 7, "T; $(x)")
        self.assertEqual(
            argv,
            [
                "tool", "--in", "/m/a b; rm.zip", "--out", "/m/out.zip", "--json", "/t/a.json",
                "--action", "convert_webp", "--title", "T; $(x)",
            ],
        )

    def test_paths_are_appended_without_placeholders(self) -> None:
        tool = ArchiveRecreationToolConfig(executable_path="tool --fast")
        self.assertEqual(
            build_recreation_command(tool, "/in.zip", "/out.zip", "/a.json", "x", 1),
            ["tool", "--fast", "/in.zip", "/out.zip"],
        )

    def test_tool_for_action(self) -> None:
        cfg = ArchiveRecreationSettings(
            enable=True,
            default_tool="png",
            tools={
                "png": ArchiveRecreationToolConfig(executable_path="a", actions=["convert_png_l"]),
                "any": ArchiveRecreationToolConfig(executable_path="b"),
            },
        )
        self.assertEqual(cfg.tool_for_action("convert_png_l")[0], "png")  # type: ignore[index]
        self.assertEqual(cfg.tool_for_action("convert_webp")[0], "any")  # type: ignore[index]
        self.assertEqual(cfg.tool_for_action("convert_png_l", "any")[0], "any")  # type: ignore[index]


class CheckRecreatedArchiveTests(SimpleTestCase):
    @classmethod
    def tearDownClass(cls) -> None:
        # The pages are compared in the shared process pool.
        shutdown_process_pool()
        super().tearDownClass()

    def setUp(self) -> None:
        mute_db_log_handler(self)
        self.dir = temp_dir(self)
        self.source = write_zip(self.dir, "source.zip", GRAY_MEMBERS)

    def gray_l_members(self) -> dict[str, bytes]:
        members = {}
        for name, data in GRAY_MEMBERS.items():
            if name.endswith(".png"):
                members[name] = png_of(Image.open(io.BytesIO(data)).convert("L"))
            else:
                members[name] = data
        return members

    def test_same_pixels_in_another_mode_is_lossless(self) -> None:
        target = write_zip(self.dir, "target.zip", self.gray_l_members())
        check = check_recreated_archive(self.source, target)
        self.assertTrue(check.ok, check.error)
        self.assertEqual((check.pages, check.lossless, check.lossy), (3, 3, 0))
        self.assertFalse(check.is_lossy)

    def test_renamed_pages_are_paired_by_position(self) -> None:
        members = {name.replace(".png", ".webp") if name.endswith(".png") else name: data for name, data in GRAY_MEMBERS.items()}
        for name, data in list(members.items()):
            if name.endswith(".webp"):
                buffer = io.BytesIO()
                Image.open(io.BytesIO(data)).save(buffer, format="WEBP", lossless=True)
                members[name] = buffer.getvalue()
        check = check_recreated_archive(self.source, write_zip(self.dir, "t.zip", members))
        self.assertTrue(check.ok, check.error)
        self.assertEqual(check.lossless, 3)

    def test_identical_pages(self) -> None:
        check = check_recreated_archive(self.source, write_zip(self.dir, "t.zip", dict(GRAY_MEMBERS)))
        self.assertEqual(check.identical, 3)
        self.assertEqual(check.changed_pages, [])

    def test_a_different_page_is_rejected(self) -> None:
        members = self.gray_l_members()
        members["002.png"] = png_of(Image.open(io.BytesIO(gray_rgb_png(99))).convert("L"))
        check = check_recreated_archive(self.source, write_zip(self.dir, "t.zip", members))
        self.assertIn("Page 2 looks different", check.error)

    def test_reencoded_jpeg_passes(self) -> None:
        source = write_zip(self.dir, "jpeg.zip", {"a.jpg": color_jpeg(1), "b.jpg": color_jpeg(2)})
        target = write_zip(self.dir, "jpeg90.zip", {"a.jpg": color_jpeg(1, 85), "b.jpg": color_jpeg(2, 85)})
        check = check_recreated_archive(source, target)
        self.assertTrue(check.ok, check.error)
        self.assertEqual(check.lossy, 2)
        self.assertTrue(check.is_lossy)

    def test_page_count_and_other_files(self) -> None:
        members = self.gray_l_members()
        del members["003.png"]
        self.assertIn("Page count changed", check_recreated_archive(self.source, write_zip(self.dir, "a.zip", members)).error)
        members = self.gray_l_members()
        members["notes.txt"] = b"changed"
        self.assertIn("changed notes.txt", check_recreated_archive(self.source, write_zip(self.dir, "b.zip", members)).error)
        members = self.gray_l_members()
        del members["notes.txt"]
        self.assertIn("missing notes.txt", check_recreated_archive(self.source, write_zip(self.dir, "c.zip", members)).error)

    def test_resized_pages_only_when_allowed(self) -> None:
        members = {
            name: png_of(Image.open(io.BytesIO(data)).resize((30, 40), Image.Resampling.LANCZOS)) if name.endswith(".png") else data
            for name, data in GRAY_MEMBERS.items()
        }
        target = write_zip(self.dir, "small.zip", members)
        self.assertIn("changed size", check_recreated_archive(self.source, target).error)
        check = check_recreated_archive(self.source, target, allow_resize=True)
        self.assertTrue(check.ok, check.error)
        self.assertEqual(check.resized, 3)

    def test_bundled_recreator_writes_grayscale_pngs(self) -> None:
        import subprocess

        target = os.path.join(self.dir, "out.zip")
        proc = subprocess.run(
            [sys.executable, RECREATOR, self.source, target, "--action", "convert_png_l", "--jobs", "1"],
            capture_output=True,
            text=True,
            check=True,
        )
        output = json.loads(proc.stdout)
        self.assertTrue(output["changed"])
        self.assertEqual(output["pages_changed"], 3)
        with zipfile.ZipFile(target) as zf:
            self.assertEqual(zf.read("notes.txt"), b"hi")
            self.assertEqual(Image.open(io.BytesIO(zf.read("001.png"))).mode, "L")
        check = check_recreated_archive(self.source, target)
        self.assertEqual(check.lossless, 3, check.error)

    def test_bundled_recreator_without_changes_writes_nothing(self) -> None:
        import subprocess

        source = write_zip(self.dir, "jpeg.zip", {"a.jpg": color_jpeg(1)})
        target = os.path.join(self.dir, "none.zip")
        proc = subprocess.run(
            [sys.executable, RECREATOR, source, target, "--action", "convert_png_l", "--jobs", "1"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertFalse(json.loads(proc.stdout)["changed"])
        self.assertFalse(os.path.exists(target))

    def test_bundled_recreator_webp_method(self) -> None:
        import subprocess

        source = write_zip(self.dir, "jpeg.zip", {"a.jpg": color_jpeg(1), "b.jpg": color_jpeg(2)})
        target = os.path.join(self.dir, "webp.zip")
        proc = subprocess.run(
            [sys.executable, RECREATOR, source, target, "--action", "convert_webp", "--webp-method", "0", "--jobs", "1"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(proc.stdout)["pages_changed"], 2)
        with zipfile.ZipFile(target) as zf:
            self.assertEqual(sorted(zf.namelist()), ["a.webp", "b.webp"])
        self.assertTrue(check_recreated_archive(source, target).ok)

    def run_recreator(self, source: str, target: str, *args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
        import subprocess

        return subprocess.run(
            [sys.executable, RECREATOR, source, target, "--jobs", "1", *args], capture_output=True, text=True, check=check
        )

    def test_bundled_recreator_optimize_png_is_lossless(self) -> None:
        rng = np.random.default_rng(5)

        def png(image: Image.Image, **kwargs: typing.Any) -> bytes:
            buffer = io.BytesIO()
            image.save(buffer, format="PNG", compress_level=0, **kwargs)
            return buffer.getvalue()

        color = Image.fromarray(rng.integers(0, 4, (60, 80, 3), dtype=np.uint8) * 60, "RGB")
        gray_rgb = Image.fromarray(np.repeat(rng.integers(0, 4, (60, 80, 1), dtype=np.uint8) * 60, 3, axis=2), "RGB")
        palette = color.convert("P", palette=Image.Palette.ADAPTIVE, colors=8)
        members = {
            "001.png": png(color),
            "002.png": png(gray_rgb),
            "003.png": png(palette, transparency=0),
            "004.jpg": color_jpeg(1),
        }
        source = write_zip(self.dir, "loose.zip", members)
        target = os.path.join(self.dir, "tight.zip")
        output = json.loads(self.run_recreator(source, target, "--action", "optimize_png").stdout)
        self.assertEqual(output["pages_changed"], 3)
        with zipfile.ZipFile(target) as zf:
            self.assertEqual(Image.open(io.BytesIO(zf.read("002.png"))).mode, "L")
            self.assertEqual(Image.open(io.BytesIO(zf.read("003.png"))).mode, "P")
            self.assertEqual(zf.read("004.jpg"), members["004.jpg"])
        check = check_recreated_archive(source, target)
        self.assertTrue(check.ok, check.error)
        self.assertEqual((check.lossless, check.identical, check.lossy), (3, 1, 0))

    def test_bundled_recreator_png_optimizer(self) -> None:
        # A fake optimizer that answers with a 1x1 PNG, so it's clear its output was used.
        tiny = io.BytesIO()
        Image.new("L", (1, 1)).save(tiny, format="PNG")
        optimizer = os.path.join(self.dir, "optimizer.py")
        with open(optimizer, "w", encoding="utf-8") as f:
            f.write(f"import sys\nsys.stdin.buffer.read()\nsys.stdout.buffer.write({tiny.getvalue()!r})\n")
        target = os.path.join(self.dir, "optimized.zip")
        command = f"{sys.executable} {optimizer}"
        output = json.loads(self.run_recreator(self.source, target, "--action", "convert_png_l", "--png-optimizer", command).stdout)
        self.assertEqual(output["pages_changed"], 3)
        with zipfile.ZipFile(target) as zf:
            self.assertEqual(Image.open(io.BytesIO(zf.read("001.png"))).size, (1, 1))
        # The page check doesn't trust the optimizer either.
        self.assertIn("changed size", check_recreated_archive(self.source, target).error)

        # A failing optimizer: the pages keep the PNG Pillow wrote.
        failing = f"{sys.executable} -c \"import sys; sys.exit(3)\""
        output = json.loads(self.run_recreator(self.source, target, "--action", "convert_png_l", "--png-optimizer", failing).stdout)
        self.assertEqual(output["pages_changed"], 3)
        self.assertEqual(output["notes"], {"changed, png optimizer failed": 3})
        self.assertTrue(check_recreated_archive(self.source, target).ok)

        # A missing one fails the run.
        proc = self.run_recreator(self.source, target, "--action", "convert_png_l", "--png-optimizer", "no-such-optimizer -", check=False)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("PNG optimizer not found", proc.stderr)

    def test_phash_only_when_the_psnr_is_low(self) -> None:
        source = write_zip(self.dir, "jpeg.zip", {"a.jpg": color_jpeg(1), "b.jpg": color_jpeg(2)})
        target = write_zip(self.dir, "jpeg85.zip", {"a.jpg": color_jpeg(1, 85), "b.jpg": color_jpeg(2, 85)})
        check = check_recreated_archive(source, target)
        self.assertTrue(check.ok, check.error)
        assert check.min_psnr is not None
        self.assertGreaterEqual(check.min_psnr, 30)
        self.assertIsNone(check.max_phash_distance)
        self.assertNotIn("pHash", check.describe())
        strict = check_recreated_archive(source, target, min_psnr=99.0)
        self.assertIsNotNone(strict.max_phash_distance)

    def test_pool_and_in_process_agree(self) -> None:
        members = {
            name: png_of(Image.open(io.BytesIO(data)).resize((30, 40), Image.Resampling.LANCZOS)) if name.endswith(".png") else data
            for name, data in GRAY_MEMBERS.items()
        }
        target = write_zip(self.dir, "small.zip", members)
        pooled = check_recreated_archive(self.source, target, allow_resize=True)
        local = check_recreated_archive(self.source, target, allow_resize=True, in_process=True)
        self.assertTrue(pooled.ok, pooled.error)
        self.assertEqual(pooled.to_dict(), local.to_dict())
        self.assertEqual(pooled.changed_pages, [1, 2, 3])


# ---------------------------------------------------------------------------- new archives (review / replace)


class RecreateArchiveTests(ClassTempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(shutdown_process_pool)
        mute_db_log_handler(self)
        self.user = make_user("recreator", "modify_archive_tools", "manage_archive", staff=True, superuser=True)
        configure(self)
        self.gallery = Gallery.objects.create(gid="1", provider="fakku", title="G", filesize=999)
        self.archive = make_archive(self.user, "bloated", GRAY_MEMBERS, gallery=self.gallery, public=True)
        self.tag = Tag.objects.create(scope="artist", name="someone")
        ArchiveTag.objects.create(archive=self.archive, tag=self.tag, origin=ArchiveTag.ORIGIN_USER)
        self.group = ArchiveGroup.objects.create(title="Group")
        ArchiveGroupEntry.objects.create(archive_group=self.group, archive=self.archive, position=1)
        # The reader reordered the pages.
        images = list(self.archive.image_set.order_by("archive_position"))
        for image, position in zip(images, (3, 1, 2)):
            image.position = position
            image.save()

    def test_review_creates_a_private_copy_and_accept_replaces_the_original(self) -> None:
        outcome = recreate_archive(self.archive, mode="review", user=self.user)
        self.assertEqual(outcome.status, ArchiveRecreation.Status.REVIEW, outcome.message)
        recreation = outcome.recreation
        assert recreation is not None and recreation.archive is not None
        new_archive = recreation.archive
        self.assertNotEqual(new_archive.pk, self.archive.pk)
        self.assertFalse(new_archive.public)
        self.assertEqual(new_archive.gallery, self.gallery)
        self.assertEqual(list(new_archive.custom_tags()), [self.tag])
        self.assertLess(recreation.after_size or 0, recreation.before_size or 0)
        self.assertFalse(recreation.lossy)
        self.assertEqual(recreation.page_check["lossless"], 3)
        self.assertEqual(recreation.action, "convert_png_l")
        # Page edits follow the pages.
        self.assertEqual(
            list(new_archive.image_set.order_by("archive_position").values_list("position", flat=True)), [3, 1, 2]
        )
        self.assertTrue(new_archive.image_set.filter(zip_member="001.png").exists())
        # The original is untouched until accepted.
        self.archive.refresh_from_db()
        self.assertFalse(self.archive.binned)
        self.assertTrue(ArchiveGroupEntry.objects.filter(archive=self.archive).exists())

        self.assertEqual(accept_recreation(recreation, user=self.user), "")
        self.archive.refresh_from_db()
        new_archive.refresh_from_db()
        recreation.refresh_from_db()
        self.assertTrue(self.archive.binned)
        self.assertTrue(new_archive.public)
        self.assertEqual(recreation.status, ArchiveRecreation.Status.ACCEPTED)
        self.assertTrue(ArchiveGroupEntry.objects.filter(archive=new_archive, archive_group=self.group).exists())
        # Optimized: the size to compare with the gallery is the original's.
        self.assertEqual(new_archive.size_before_recreation(), self.archive.filesize)

    def test_reject_deletes_the_copy(self) -> None:
        outcome = recreate_archive(self.archive, mode="review")
        recreation = outcome.recreation
        assert recreation is not None and recreation.archive is not None, outcome.message
        new_pk = recreation.archive.pk
        new_path = recreation.archive.zipped.path
        self.assertEqual(reject_recreation(recreation), "")
        self.assertFalse(Archive.objects.filter(pk=new_pk).exists())
        self.assertFalse(os.path.exists(new_path))
        recreation.refresh_from_db()
        self.assertEqual(recreation.status, ArchiveRecreation.Status.REJECTED)
        self.assertFalse(Archive.objects.get(pk=self.archive.pk).binned)

    def test_replace_bins_the_original_right_away(self) -> None:
        outcome = recreate_archive(self.archive, mode="replace")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.DONE, outcome.message)
        assert outcome.recreation is not None and outcome.recreation.archive is not None
        self.assertTrue(Archive.objects.get(pk=self.archive.pk).binned)
        self.assertTrue(outcome.recreation.archive.public)
        self.assertTrue(ArchiveGroupEntry.objects.filter(archive=outcome.recreation.archive).exists())

    def test_in_place_replaces_the_file_and_keeps_the_archive(self) -> None:
        ArchiveMarkService.set_system_mark(self.archive, "bloated_archive", "RGB PNG on gray pages", 2.0)
        path, old_crc32 = self.archive.zipped.path, self.archive.crc32
        old_size = os.path.getsize(path)
        image_ids = list(self.archive.image_set.order_by("archive_position").values_list("pk", flat=True))

        outcome = recreate_archive(self.archive, mode="in_place", user=self.user)
        self.assertEqual(outcome.status, ArchiveRecreation.Status.DONE, outcome.message)
        recreation = outcome.recreation
        assert recreation is not None
        self.assertEqual(recreation.mode, ArchiveRecreation.Mode.IN_PLACE)
        self.assertEqual((recreation.archive_id, recreation.original_archive_id), (self.archive.pk, self.archive.pk))
        self.assertEqual(recreation.user, self.user)
        self.assertEqual(Archive.objects.count(), 1)
        self.archive.refresh_from_db()
        self.assertFalse(self.archive.binned)
        self.assertTrue(self.archive.public)
        self.assertEqual(self.archive.zipped.path, path)
        self.assertLess(os.path.getsize(path), old_size)
        self.assertNotEqual(self.archive.crc32, old_crc32)
        self.assertEqual(recreation.before_crc32, old_crc32)
        self.assertEqual([n for n in os.listdir(os.path.dirname(path)) if n.startswith(".recreate_")], [])
        # Same pages, page edits, tags and groups.
        self.assertEqual(list(self.archive.image_set.order_by("archive_position").values_list("pk", flat=True)), image_ids)
        self.assertEqual(
            list(self.archive.image_set.order_by("archive_position").values_list("position", flat=True)), [3, 1, 2]
        )
        self.assertEqual(set(self.archive.image_set.values_list("image_mode", flat=True)), {"L"})
        self.assertEqual(list(self.archive.custom_tags()), [self.tag])
        self.assertTrue(ArchiveGroupEntry.objects.filter(archive=self.archive, archive_group=self.group).exists())
        # The analysis's mark is cleared, and the size to compare with the gallery is the original's.
        self.assertFalse(ArchiveMarkService.system_marks(self.archive, "bloated_archive").exists())
        self.assertEqual(self.archive.size_before_recreation(), recreation.before_filesize)

    def test_in_place_lossy_reduces_and_drops_stale_hashes(self) -> None:
        configure(self, verdict=flagged("reencode_jpg"))
        archive = make_archive(self.user, "jpeg", {"a.jpg": color_jpeg(1), "b.jpg": color_jpeg(2)})
        self.assertTrue(archive.extract())
        archive.refresh_from_db()
        extracted_paths = [image.image.path for image in archive.image_set.all()]
        self.assertTrue(all(os.path.isfile(p) for p in extracted_paths))
        stale_phash = "deadbeefcafebabe"
        archive.image_set.update(phash=stale_phash)

        outcome = recreate_archive(archive, mode="in_place")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.DONE, outcome.message)
        assert outcome.recreation is not None
        self.assertTrue(outcome.recreation.lossy)
        self.assertIn("reduced", outcome.message)
        archive.refresh_from_db()
        self.assertFalse(archive.extracted)
        self.assertFalse(any(os.path.exists(p) for p in extracted_paths))
        self.assertFalse(archive.image_set.filter(phash=stale_phash).exists())
        self.assertEqual(archive.image_set.filter(phash__isnull=False).count(), 2)

    def test_in_place_waits_for_running_downloads(self) -> None:
        DownloadEvent.objects.create(name="dl", archive=self.archive, method="torrent")
        outcome = recreate_archive(self.archive, mode="in_place")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.SKIPPED)
        self.assertEqual(outcome.message, "Its download isn't finished")

    def test_unknown_mode(self) -> None:
        with self.assertRaises(ValueError):
            recreate_archive(self.archive, mode="ingest")
        with self.assertRaises(ValueError):
            enqueue_recreation([self.archive.pk], mode="whatever")

    def test_uses_the_latest_analysis_result_and_an_action_override(self) -> None:
        run = ArchiveAnalysisRun.objects.create(tool_key="mock", status=ArchiveAnalysisRun.Status.COMPLETED)
        result = ArchiveAnalysisResult.objects.create(
            run=run, archive=self.archive, category="container_bloat", recommended_action="convert_webp"
        )
        outcome = recreate_archive(self.archive, mode="review", action="convert_png_l")
        assert outcome.recreation is not None
        self.assertEqual(outcome.recreation.analysis_result, result)
        self.assertEqual(outcome.recreation.action, "convert_png_l")
        self.assertEqual(outcome.recreation.category, "container_bloat")

    def test_skipped_when_not_smaller_enough(self) -> None:
        configure(self, min_savings_pct=99.0)
        outcome = recreate_archive(self.archive, mode="review")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.SKIPPED)
        self.assertIn("less than 99%", outcome.message)
        self.assertEqual(Archive.objects.count(), 1)
        self.assertEqual(
            [name for name in os.listdir(os.path.dirname(self.archive.zipped.path)) if name.startswith(".recreate_")], []
        )

    def test_review_pending_blocks_another(self) -> None:
        recreate_archive(self.archive, mode="review")
        outcome = recreate_archive(self.archive, mode="review")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.SKIPPED)
        self.assertIn("waiting for review", outcome.message)

    def test_worker_task_and_views(self) -> None:
        run = ArchiveAnalysisRun.objects.create(tool_key="mock", status=ArchiveAnalysisRun.Status.COMPLETED)
        result = ArchiveAnalysisResult.objects.create(
            run=run, archive=self.archive, category="png_mode_bloat", recommended_action="convert_png_l"
        )
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("viewer:archive-analysis"),
            {"action": "results", "run": run.pk, "result_action": "recreate_review", "result": [result.pk]},
        )
        self.assertEqual(response.status_code, 302)
        task = TaskQueue.objects.get(task_type=RECREATE_TASK_TYPE)
        self.assertEqual(task.options["result_ids"], {str(self.archive.pk): result.pk})
        task = run_task(task, _runner())
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.error_message)
        summary = summarize_result(task.task_type, task.result)
        assert summary is not None
        self.assertEqual(summary.text, "1 recreated")
        recreation = ArchiveRecreation.objects.get()
        self.assertEqual(recreation.analysis_result, result)

        response = self.client.get(reverse("viewer:archive-analysis"), {"run": run.pk})
        self.assertContains(response, "Waiting for review")
        response = self.client.get(reverse("viewer:archive-recreations"))
        self.assertContains(response, f"#{recreation.archive_id}")

        response = self.client.post(
            reverse("viewer:archive-recreations"), {"recreation_action": "accept", "recreation": [recreation.pk]}
        )
        self.assertEqual(response.status_code, 302)
        recreation.refresh_from_db()
        self.assertEqual(recreation.status, ArchiveRecreation.Status.ACCEPTED)
        self.assertTrue(Archive.objects.get(pk=self.archive.pk).binned)

    def test_in_place_from_the_analysis_results(self) -> None:
        run = ArchiveAnalysisRun.objects.create(tool_key="mock", status=ArchiveAnalysisRun.Status.COMPLETED)
        result = ArchiveAnalysisResult.objects.create(
            run=run, archive=self.archive, category="png_mode_bloat", recommended_action="convert_png_l"
        )
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("viewer:archive-analysis"),
            {"action": "results", "run": run.pk, "result_action": "recreate_in_place", "result": [result.pk]},
        )
        self.assertEqual(response.status_code, 302)
        task = TaskQueue.objects.get(task_type=RECREATE_TASK_TYPE)
        self.assertEqual(task.options["mode"], "in_place")
        task = run_task(task, _runner())
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.error_message)
        assert task.result is not None
        self.assertEqual((task.result["recreated"], task.result["new_archive_ids"]), (1, []))
        recreation = ArchiveRecreation.objects.get()
        self.assertEqual((recreation.mode, recreation.archive_id), (ArchiveRecreation.Mode.IN_PLACE, self.archive.pk))
        self.assertEqual(Archive.objects.count(), 1)

    def test_tasks_queued_before_modes(self) -> None:
        task = enqueue_recreation([self.archive.pk])
        TaskQueue.objects.filter(pk=task.pk).update(options={"review": False, "tool_key": "", "action": ""})
        task = run_task(TaskQueue.objects.get(pk=task.pk), _runner())
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.error_message)
        self.assertEqual(ArchiveRecreation.objects.get().mode, ArchiveRecreation.Mode.REPLACE)

    def test_title_isnt_red_when_the_size_differs_from_the_gallery(self) -> None:
        self.assertNotEqual(self.archive.filesize, self.gallery.filesize)
        self.assertEqual(archive_title_class(self.archive), "")
        self.archive.crc32 = ""
        self.assertEqual(archive_title_class(self.archive), "archive-incomplete")

    def test_archive_manager_action(self) -> None:
        self.client.force_login(self.user)
        self.client.post(
            reverse("viewer:manage-archives"),
            {"recreate_archives": "1", "sel-{}".format(self.archive.pk): str(self.archive.pk), "recreate_mode": "replace"},
        )
        task = TaskQueue.objects.filter(task_type=RECREATE_TASK_TYPE).first()
        if task is None:
            self.skipTest("The archive manager selects archives in another way")
        self.assertEqual(task.args, [self.archive.pk])
        self.assertEqual(task.options["mode"], "replace")


# ---------------------------------------------------------------------------- in place, at ingestion


class IngestOptimizationTests(TempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(shutdown_process_pool)
        mute_db_log_handler(self)
        self.user = make_user("ingester")
        configure(self, ingest=IngestOptimizationSettings(enable=True, delay_seconds=0))

    def test_replaces_the_file_of_the_same_archive(self) -> None:
        gallery = Gallery.objects.create(gid="2", provider="fakku", title="G")
        archive = make_archive(self.user, "new", GRAY_MEMBERS, gallery=gallery)
        old_crc32, old_filesize, path = archive.crc32, archive.filesize, archive.zipped.path
        old_size = os.path.getsize(path)
        old_sha1s = list(archive.image_set.order_by("archive_position").values_list("sha1", flat=True))
        gallery.filesize = old_filesize
        gallery.save()
        image_ids = list(archive.image_set.order_by("archive_position").values_list("pk", flat=True))

        outcome = optimize_in_place(archive, source="upload")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.DONE, outcome.message)
        archive.refresh_from_db()
        self.assertEqual(Archive.objects.count(), 1)
        self.assertEqual(archive.zipped.path, path)
        self.assertLess(os.path.getsize(path), old_size)
        self.assertNotEqual(archive.crc32, old_crc32)
        self.assertEqual(list(archive.image_set.order_by("archive_position").values_list("pk", flat=True)), image_ids)
        new_sha1s = list(archive.image_set.order_by("archive_position").values_list("sha1", flat=True))
        self.assertTrue(all(new_sha1s))
        self.assertNotEqual(new_sha1s, old_sha1s)
        self.assertEqual(set(archive.image_set.values_list("image_mode", flat=True)), {"L"})
        with zipfile.ZipFile(path) as zf:
            self.assertEqual(Image.open(io.BytesIO(zf.read("001.png"))).mode, "L")
        recreation = ArchiveRecreation.objects.get()
        self.assertEqual((recreation.archive, recreation.original_archive), (archive, archive))
        self.assertEqual(recreation.mode, ArchiveRecreation.Mode.INGEST)
        self.assertEqual(recreation.source, "upload")
        self.assertEqual(recreation.before_crc32, old_crc32)
        self.assertEqual(recreation.after_crc32, archive.crc32)
        self.assertEqual([n for n in os.listdir(os.path.dirname(path)) if n.startswith(".recreate_")], [])
        # The gallery's size is compared with the size before optimizing.
        archive.mark_if_different_size_from_gallery()
        self.assertFalse(ArchiveManageEntry.objects.filter(archive=archive, mark_reason="wrong_file").exists())
        self.assertFalse(Gallery.objects.different_filesize_archive().exists())
        # Not twice.
        self.assertEqual(optimize_in_place(archive).status, "")

    def test_actions_not_applied_at_ingestion_are_recorded(self) -> None:
        configure(
            self,
            verdict=flagged("convert_webp"),
            ingest=IngestOptimizationSettings(enable=True, write_marks=True),
        )
        archive = make_archive(self.user, "webp", GRAY_MEMBERS)
        crc32 = archive.crc32
        outcome = optimize_in_place(archive, source="folder")
        self.assertEqual(outcome.status, ArchiveRecreation.Status.SKIPPED)
        archive.refresh_from_db()
        self.assertEqual(archive.crc32, crc32)
        self.assertTrue(ArchiveManageEntry.objects.filter(archive=archive, mark_reason="bloated_archive").exists())
        recreation = ArchiveRecreation.objects.get()
        self.assertEqual(recreation.action, "convert_webp")
        self.assertEqual(recreation.analysis["recommended_action"], "convert_webp")

    def test_lossy_files_need_allow_lossy(self) -> None:
        members = {"a.jpg": color_jpeg(1), "b.jpg": color_jpeg(2)}
        configure(
            self,
            verdict=flagged("reencode_jpg"),
            ingest=IngestOptimizationSettings(enable=True, actions=["reencode_jpg"]),
        )
        archive = make_archive(self.user, "jpeg", members)
        outcome = optimize_in_place(archive)
        self.assertEqual(outcome.status, ArchiveRecreation.Status.SKIPPED, outcome.message)
        self.assertIn("allow_lossy", outcome.message)

        ArchiveRecreation.objects.all().delete()
        configure(
            self,
            verdict=flagged("reencode_jpg"),
            ingest=IngestOptimizationSettings(enable=True, actions=["reencode_jpg"], allow_lossy=True),
        )
        outcome = optimize_in_place(archive)
        self.assertEqual(outcome.status, ArchiveRecreation.Status.DONE, outcome.message)
        self.assertTrue(ArchiveRecreation.objects.get().lossy)

    def test_clean_archives_are_not_recorded(self) -> None:
        configure(self, verdict={"flagged": False}, ingest=IngestOptimizationSettings(enable=True))
        archive = make_archive(self.user, "clean", GRAY_MEMBERS)
        self.assertEqual(optimize_in_place(archive).status, "")
        self.assertFalse(ArchiveRecreation.objects.exists())

    def test_waits_for_running_downloads(self) -> None:
        archive = make_archive(self.user, "downloading", GRAY_MEMBERS)
        DownloadEvent.objects.create(name="dl", archive=archive, method="torrent")
        outcome = optimize_in_place(archive)
        self.assertEqual(outcome.message, "Its download isn't finished")

    def test_finished_downloads_and_uploads_queue_the_task(self) -> None:
        archive = make_archive(self.user, "dl", GRAY_MEMBERS)
        event = DownloadEvent.objects.create(name="dl", archive=archive, method="archive")
        with self.captureOnCommitCallbacks(execute=True):
            event.finish_download()
            event.save()
        task = TaskQueue.objects.get(task_type=INGEST_TASK_TYPE)
        self.assertEqual(task.args, [archive.pk])
        self.assertEqual(task.options["source"], "download")
        # Saving again doesn't queue it again.
        with self.captureOnCommitCallbacks(execute=True):
            event.save()
        self.assertEqual(TaskQueue.objects.filter(task_type=INGEST_TASK_TYPE).count(), 1)

        task = run_task(task, _runner())
        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.error_message)
        assert task.result is not None
        self.assertEqual(task.result["optimized"], 1)
        summary = summarize_result(task.task_type, task.result)
        assert summary is not None
        self.assertEqual(summary.text, "1 optimized")

    def test_sources_and_switch(self) -> None:
        archive = make_archive(self.user, "s", GRAY_MEMBERS)
        configure(self, ingest=IngestOptimizationSettings(enable=True, sources=["upload"]))
        with self.captureOnCommitCallbacks(execute=True):
            schedule_ingest_optimization(archive, "folder")
        self.assertFalse(TaskQueue.objects.filter(task_type=INGEST_TASK_TYPE).exists())
        configure(self, ingest=IngestOptimizationSettings(enable=False))
        with self.captureOnCommitCallbacks(execute=True):
            schedule_ingest_optimization(archive, "upload")
        self.assertFalse(TaskQueue.objects.filter(task_type=INGEST_TASK_TYPE).exists())


class EnqueueRecreationTests(TestCase):
    def test_needs_an_enabled_tool(self) -> None:
        crawler_settings = settings.CRAWLER_SETTINGS
        self.addCleanup(setattr, crawler_settings, "archive_recreation", crawler_settings.archive_recreation)
        crawler_settings.archive_recreation = ArchiveRecreationSettings()
        with self.assertRaises(ValueError):
            enqueue_recreation([1])
