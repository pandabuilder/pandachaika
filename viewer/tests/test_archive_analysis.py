import io
import json
import os
import sys
import typing
import zipfile
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

from core.base.cancellation import TaskCancelledError
from core.base.config_models import ArchiveAnalysisSettings, ArchiveAnalysisToolConfig
from core.base.setup import Settings
from viewer.models import (
    Archive,
    ArchiveAnalysisResult,
    ArchiveAnalysisRun,
    ArchiveManageEntry,
    SavedFilterPreset,
)
from viewer.services.archive_analysis import (
    TASK_TYPE,
    apply_marks_for_results,
    build_analysis_command,
    create_analysis_run,
    parse_tool_output,
    run_analysis,
)
from viewer.tests.factories import ArchiveFactory
from viewer.tests.support import (
    TempMediaMixin,
    image_bytes,
    make_runner,
    make_user,
    mute_db_log_handler,
    run_pending_tasks,
    zip_bytes,
)
from workers.models import TaskQueue
from workers.result_summary import summarize_result


def _write_archive_zip(media_root: str, rel_name: str, payload: bytes) -> str:
    full_path = os.path.join(media_root, rel_name)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "wb") as f:
        f.write(payload)
    return full_path


def _sample_zip(pages: int = 2) -> bytes:
    img = image_bytes()
    return zip_bytes({f"{i:03d}.jpg": img for i in range(1, pages + 1)})


def _make_tool_settings(script_code: str, tmp_dir: str, **tool_kwargs: typing.Any) -> ArchiveAnalysisSettings:
    script_path = os.path.join(tmp_dir, "mock_analyzer.py")
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(script_code)
    tool = ArchiveAnalysisToolConfig(
        enable=True,
        name=tool_kwargs.pop("name", "Mock Analyzer"),
        description="Test analyzer",
        executable_path=f"{sys.executable} {script_path} {{archive}}",
        **tool_kwargs,
    )
    return ArchiveAnalysisSettings(enable=True, default_tool="mock", tools={"mock": tool})


class ArchiveAnalysisCommandAndParserTests(SimpleTestCase):
    def test_build_analysis_command_no_shell_injection(self) -> None:
        tool = ArchiveAnalysisToolConfig(
            enable=True,
            name="TestTool",
            executable_path="python3 analyzer.py --id {archive_id} {archive}",
            extra_arguments=["--samples", "4"],
        )
        malicious_path = "/media/test; rm -rf /; $(whoami).zip"
        argv = build_analysis_command(tool, malicious_path, archive_id=42, title="A; B")
        self.assertEqual(
            argv,
            ["python3", "analyzer.py", "--id", "42", malicious_path, "--samples", "4"],
        )

    def test_build_analysis_command_appends_archive_when_placeholder_omitted(self) -> None:
        tool = ArchiveAnalysisToolConfig(
            enable=True,
            executable_path="analyzer-bin --json",
            extra_arguments="--fast",
        )
        argv = build_analysis_command(tool, "/media/a.zip", archive_id=7)
        self.assertEqual(argv, ["analyzer-bin", "--json", "--fast", "/media/a.zip"])

    def test_build_analysis_command_rejects_empty_template(self) -> None:
        tool = ArchiveAnalysisToolConfig(enable=True, executable_path="   ")
        with self.assertRaises(ValueError):
            build_analysis_command(tool, "/media/a.zip", archive_id=1)

    def test_parse_tool_output_normalizes_fields_and_computes_savings(self) -> None:
        tool = ArchiveAnalysisToolConfig(
            enable=True,
            default_mark_reason="bloated_archive",
            default_priority=2.5,
        )
        stdout = (
            "debug line ignored\n"
            + json.dumps(
                {
                    "flagged": True,
                    "category": "png_mode_bloat",
                    "recommended_action": "convert_png_l",
                    "severity": 9.9,
                    "estimated_savings_pct": 60.0,
                    "mark_extra": "png_16bit;rec:convert_png_l",
                    "summary": "16-bit RGBA PNG on grayscale pages.",
                    "details": {"median_bpp": 3.2},
                }
            )
        )
        verdict = parse_tool_output(stdout, tool, disk_size=100_000_000)
        self.assertTrue(verdict.flagged)
        self.assertEqual(verdict.category, ArchiveAnalysisResult.Category.PNG_MODE_BLOAT)
        self.assertEqual(verdict.recommended_action, "convert_png_l")
        self.assertEqual(verdict.severity, 5.0)
        self.assertEqual(verdict.current_size, 100_000_000)
        self.assertEqual(verdict.estimated_savings_bytes, 60_000_000)
        self.assertEqual(verdict.estimated_new_size, 40_000_000)
        self.assertEqual(verdict.estimated_savings_pct, 60.0)
        self.assertEqual(verdict.mark_reason, "bloated_archive")
        self.assertEqual(verdict.mark_extra, "png_16bit;rec:convert_png_l")
        self.assertEqual(verdict.details["median_bpp"], 3.2)

    def test_parse_tool_output_invalid_json_raises(self) -> None:
        tool = ArchiveAnalysisToolConfig(enable=True)
        with self.assertRaises(ValueError):
            parse_tool_output("not json at all", tool)

    def test_result_summary_formats_archive_analysis(self) -> None:
        summary = summarize_result(
            TASK_TYPE,
            {"checked": 10, "ok": 7, "flagged": 2, "skipped": 1, "errors": 0},
        )
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertIn("10 checked", summary.text)
        self.assertIn("2 flagged", summary.text)
        self.assertEqual(summary.level, "partial")

        clean = summarize_result(TASK_TYPE, {"checked": 5, "ok": 5, "flagged": 0, "errors": 0})
        self.assertIsNotNone(clean)
        assert clean is not None
        self.assertEqual(clean.level, "ok")


class ArchiveAnalysisServiceAndWorkerTests(TempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        mute_db_log_handler(self)
        self.staff = make_user("analysis_staff", staff=True)
        self.clean_archive: Archive = ArchiveFactory(  # type: ignore[assignment]
            title="Clean Archive",
            zipped="galleries/clean.zip",
            filesize=5000,
            filecount=2,
        )
        self.bloated_archive: Archive = ArchiveFactory(  # type: ignore[assignment]
            title="Bloated Archive",
            zipped="galleries/bloated.zip",
            filesize=50_000_000,
            filecount=20,
        )
        self.missing_archive: Archive = ArchiveFactory(  # type: ignore[assignment]
            title="Missing File Archive",
            zipped="galleries/missing.zip",
            filesize=10_000,
            filecount=2,
        )
        _write_archive_zip(self.media_root, "galleries/clean.zip", _sample_zip(pages=2))
        _write_archive_zip(self.media_root, "galleries/bloated.zip", _sample_zip(pages=3))

        self.mock_script = """
import json, os, sys
path = sys.argv[1]
base = os.path.basename(path)
if 'bloated' in base:
    print(json.dumps({
        'flagged': True,
        'category': 'png_mode_bloat',
        'recommended_action': 'convert_png_l',
        'severity': 3.5,
        'current_size': 100000000,
        'estimated_savings_bytes': 60000000,
        'estimated_savings_pct': 60.0,
        'mark_reason': 'bloated_archive',
        'mark_extra': 'png_16bit;rec:convert_png_l',
        'summary': '16-bit RGBA PNG on grayscale pages.',
        'details': {'format': 'PNG', 'mode': 'RGBA', 'median_bpp': 3.1},
    }))
elif 'error' in base:
    sys.stderr.write('boom error')
    sys.exit(1)
else:
    print(json.dumps({'flagged': False, 'summary': 'Clean'}))
"""

    def test_run_analysis_records_flagged_clean_skipped_without_marks(self) -> None:
        cfg = _make_tool_settings(self.mock_script, self.media_root)
        run = create_analysis_run(
            tool_key="mock",
            scope=ArchiveAnalysisRun.Scope.ALL,
            write_marks=False,
            user=self.staff,
            settings_override=cfg,
        )
        self.assertEqual(run.status, ArchiveAnalysisRun.Status.QUEUED)
        self.assertIsNotNone(run.task)

        runner_settings = Settings(load_from_disk=False)
        runner_settings.archive_analysis = cfg
        runner = make_runner(runner_settings)
        run_pending_tasks(runner)

        run.refresh_from_db()
        self.assertEqual(run.status, ArchiveAnalysisRun.Status.COMPLETED)
        self.assertEqual(run.total, 3)
        self.assertEqual(run.checked, 3)
        self.assertEqual(run.ok_count, 1)
        self.assertEqual(run.flagged_count, 1)
        self.assertEqual(run.skipped_count, 1)
        self.assertEqual(run.error_count, 0)
        self.assertEqual(run.total_estimated_savings_bytes, 60_000_000)

        result = run.results.get()
        self.assertEqual(result.archive_id, self.bloated_archive.pk)
        self.assertEqual(result.category, ArchiveAnalysisResult.Category.PNG_MODE_BLOAT)
        self.assertEqual(result.recommended_action, "convert_png_l")
        self.assertFalse(result.marked)
        # Opt-in write_marks=False leaves ArchiveManageEntry untouched.
        self.assertFalse(ArchiveManageEntry.objects.filter(archive=self.bloated_archive).exists())

        # Promoting results to system marks later works cleanly.
        written = apply_marks_for_results(run.results.all())
        self.assertEqual(written, 1)
        result.refresh_from_db()
        self.assertTrue(result.marked)
        mark = ArchiveManageEntry.objects.get(archive=self.bloated_archive, mark_reason="bloated_archive")
        self.assertEqual(mark.origin, ArchiveManageEntry.ORIGIN_SYSTEM)
        self.assertEqual(mark.mark_extra, "png_16bit;rec:convert_png_l")
        self.assertEqual(mark.mark_priority, 3.5)

    def test_run_analysis_with_write_marks_and_clear_on_pass(self) -> None:
        cfg = _make_tool_settings(self.mock_script, self.media_root, clear_mark_on_pass=True)
        # Pre-existing stale system mark on clean_archive should be cleared on pass.
        ArchiveManageEntry.objects.create(
            archive=self.clean_archive,
            mark_reason="bloated_archive",
            mark_comment="Old bloat mark",
            mark_priority=2.0,
            mark_check=True,
            origin=ArchiveManageEntry.ORIGIN_SYSTEM,
        )
        run = create_analysis_run(
            tool_key="mock",
            scope=ArchiveAnalysisRun.Scope.ARCHIVES,
            archive_ids=[self.clean_archive.pk, self.bloated_archive.pk],
            write_marks=True,
            user=self.staff,
            settings_override=cfg,
        )
        run_analysis(run.pk, settings_override=cfg)

        self.assertFalse(
            ArchiveManageEntry.objects.filter(archive=self.clean_archive, mark_reason="bloated_archive").exists()
        )
        mark = ArchiveManageEntry.objects.get(archive=self.bloated_archive, mark_reason="bloated_archive")
        self.assertEqual(mark.mark_extra, "png_16bit;rec:convert_png_l")
        self.assertTrue(run.results.get(archive=self.bloated_archive).marked)

    def test_run_analysis_records_tool_error(self) -> None:
        err_archive: Archive = ArchiveFactory(  # type: ignore[assignment]
            title="Error Archive", zipped="galleries/error_case.zip", filesize=1000, filecount=1
        )
        _write_archive_zip(self.media_root, "galleries/error_case.zip", _sample_zip(pages=1))
        cfg = _make_tool_settings(self.mock_script, self.media_root)
        run = create_analysis_run(
            tool_key="mock",
            scope=ArchiveAnalysisRun.Scope.ARCHIVES,
            archive_ids=[err_archive.pk],
            user=self.staff,
            settings_override=cfg,
        )
        run_analysis(run.pk, settings_override=cfg)
        run.refresh_from_db()
        self.assertEqual(run.status, ArchiveAnalysisRun.Status.COMPLETED)
        self.assertEqual(run.error_count, 1)
        res = run.results.get(archive=err_archive)
        self.assertEqual(res.category, ArchiveAnalysisResult.Category.ERROR)
        self.assertIn("boom error", res.summary)

    def test_archives_are_analyzed_in_parallel(self) -> None:
        running_dir = os.path.join(self.media_root, "running")
        os.makedirs(running_dir)
        # Each analyzer reports how many analyzers were running while it was.
        script = f"""
import json, os, sys, time
marker = os.path.join({running_dir!r}, str(os.getpid()))
open(marker, 'w').close()
time.sleep(0.5)
running = len(os.listdir({running_dir!r}))
os.remove(marker)
print(json.dumps({{'flagged': True, 'category': 'other', 'summary': str(running)}}))
"""
        archives = [self.clean_archive, self.bloated_archive]
        for index in range(4):
            archive: Archive = ArchiveFactory(  # type: ignore[assignment]
                title=f"Parallel {index}", zipped=f"galleries/parallel_{index}.zip", filesize=1000, filecount=1
            )
            _write_archive_zip(self.media_root, f"galleries/parallel_{index}.zip", _sample_zip(pages=1))
            archives.append(archive)
        cfg = _make_tool_settings(script, self.media_root)
        cfg.parallel_archives = 3
        run = create_analysis_run(
            tool_key="mock",
            scope=ArchiveAnalysisRun.Scope.ARCHIVES,
            archive_ids=[archive.pk for archive in archives + [self.missing_archive]],
            user=self.staff,
            settings_override=cfg,
        )
        run_analysis(run.pk, settings_override=cfg)

        run.refresh_from_db()
        self.assertEqual(run.status, ArchiveAnalysisRun.Status.COMPLETED)
        self.assertEqual((run.total, run.checked, run.flagged_count, run.skipped_count), (7, 7, 6, 1))
        self.assertEqual(
            set(run.results.values_list("archive_id", flat=True)), {archive.pk for archive in archives}
        )
        concurrency = [int(summary) for summary in run.results.values_list("summary", flat=True)]
        self.assertGreater(max(concurrency), 1)
        self.assertLessEqual(max(concurrency), 3)

    def test_cancelling_a_parallel_run(self) -> None:
        cfg = _make_tool_settings(self.mock_script, self.media_root)
        cfg.parallel_archives = 2
        run = create_analysis_run(
            tool_key="mock",
            scope=ArchiveAnalysisRun.Scope.ARCHIVES,
            archive_ids=[self.clean_archive.pk, self.bloated_archive.pk],
            user=self.staff,
            settings_override=cfg,
        )
        checks: list[int] = []

        def is_cancelled() -> bool:
            # Cancelled once both analyzers are running.
            checks.append(1)
            return len(checks) > 2

        with self.assertRaises(TaskCancelledError):
            run_analysis(run.pk, is_cancelled=is_cancelled, settings_override=cfg)
        run.refresh_from_db()
        self.assertEqual(run.status, ArchiveAnalysisRun.Status.CANCELLED)
        self.assertFalse(run.results.exists())


class ArchiveAnalysisViewTests(TempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        mute_db_log_handler(self)
        self.staff = make_user("view_staff", staff=True)
        self.regular = make_user("view_regular", staff=False)
        self.url = reverse("viewer:archive-analysis")
        self.a1: Archive = ArchiveFactory(  # type: ignore[assignment]
            title="Alpha", zipped="galleries/alpha.zip", filesize=50_000_000, filecount=10
        )
        self.a2: Archive = ArchiveFactory(  # type: ignore[assignment]
            title="Beta", zipped="galleries/beta.zip", filesize=10_000_000, filecount=10
        )
        self.cfg = ArchiveAnalysisSettings(
            enable=True,
            default_tool="bloat",
            tools={
                "bloat": ArchiveAnalysisToolConfig(
                    enable=True,
                    name="Bloat Analyzer",
                    executable_path="echo '{}'",
                    default_mark_reason="bloated_archive",
                )
            },
        )

    def test_staff_only_access(self) -> None:
        self.client.force_login(self.regular)
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 302)

        self.client.force_login(self.staff)
        with patch.object(settings.CRAWLER_SETTINGS, "archive_analysis", self.cfg):
            res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Bloat Analyzer")

    def test_start_preset_status_api_and_result_actions(self) -> None:
        preset = SavedFilterPreset.objects.create(
            name="Large Archives",
            slug="large-archives",
            target=SavedFilterPreset.Target.ARCHIVE,
            owner=self.staff,
            filter_params={"title": "Alpha"},
        )
        self.client.force_login(self.staff)
        with patch.object(settings.CRAWLER_SETTINGS, "archive_analysis", self.cfg):
            res = self.client.post(
                self.url,
                {
                    "action": "start",
                    "tool_key": "bloat",
                    "scope": "preset",
                    "preset_id": str(preset.pk),
                },
            )
            self.assertEqual(res.status_code, 302)
            run = ArchiveAnalysisRun.objects.get()
            self.assertEqual(run.scope, ArchiveAnalysisRun.Scope.FILTER)
            self.assertEqual(run.filter_preset_id, preset.pk)
            self.assertEqual(TaskQueue.objects.filter(task_type=TASK_TYPE).count(), 1)

            status_data = self.client.get(reverse("viewer:api-archive-analysis-status", args=[run.pk])).json()
            self.assertEqual(status_data["id"], run.pk)
            self.assertEqual(status_data["tool_key"], "bloat")

            # Seed completed run with two findings to test filtering, sorting, mark writing, and dismiss.
            run.status = ArchiveAnalysisRun.Status.COMPLETED
            run.flagged_count = 2
            run.total_estimated_savings_bytes = 35_000_000
            run.save()
            r1 = ArchiveAnalysisResult.objects.create(
                run=run,
                archive=self.a1,
                category=ArchiveAnalysisResult.Category.PNG_MODE_BLOAT,
                recommended_action="convert_png_l",
                severity=3.5,
                current_size=50_000_000,
                estimated_new_size=20_000_000,
                estimated_savings_bytes=30_000_000,
                estimated_savings_pct=60.0,
                mark_reason="bloated_archive",
                mark_extra="png_16bit;rec:convert_png_l",
                summary="16-bit PNG bloat",
            )
            r2 = ArchiveAnalysisResult.objects.create(
                run=run,
                archive=self.a2,
                category=ArchiveAnalysisResult.Category.JPEG_OVERQUALITY,
                recommended_action="reencode_jpg",
                severity=2.2,
                current_size=10_000_000,
                estimated_new_size=5_000_000,
                estimated_savings_bytes=5_000_000,
                estimated_savings_pct=50.0,
                mark_reason="bloated_archive",
                mark_extra="jpg_q99;rec:reencode_jpg",
                summary="Q99 JPEG bloat",
            )

            partial = self.client.get(
                self.url,
                {"run": str(run.pk), "category": "png_mode_bloat", "sort": "savings", "partial": "results"},
            )
            self.assertEqual(partial.status_code, 200)
            self.assertContains(partial, "Alpha")
            self.assertNotContains(partial, "Beta")

            # Apply write_marks to filtered category only
            res_mark = self.client.post(
                self.url,
                {
                    "action": "results",
                    "run": str(run.pk),
                    "category": "png_mode_bloat",
                    "result_action": "write_marks",
                    "apply_to_all_filtered": "1",
                },
            )
            self.assertEqual(res_mark.status_code, 302)
            self.assertTrue(ArchiveManageEntry.objects.filter(archive=self.a1, mark_reason="bloated_archive").exists())
            self.assertFalse(ArchiveManageEntry.objects.filter(archive=self.a2).exists())

            # Dismiss r2
            res_dismiss = self.client.post(
                self.url,
                {
                    "action": "results",
                    "run": str(run.pk),
                    "result_action": "dismiss",
                    "result": [str(r2.pk)],
                },
            )
            self.assertEqual(res_dismiss.status_code, 302)
            self.assertFalse(ArchiveAnalysisResult.objects.filter(pk=r2.pk).exists())
            self.assertTrue(ArchiveAnalysisResult.objects.filter(pk=r1.pk).exists())

            # Delete finished run
            res_del = self.client.post(self.url, {"action": "delete_run", "run": str(run.pk)})
            self.assertEqual(res_del.status_code, 302)
            self.assertFalse(ArchiveAnalysisRun.objects.filter(pk=run.pk).exists())


class StandaloneBloatAnalyzerScriptTests(TempMediaMixin, SimpleTestCase):
    def test_bloat_analyzer_detects_rgba_grayscale_png_bloat(self) -> None:
        import importlib.util

        script_path = os.path.join(settings.BASE_DIR, "scripts", "archive_bloat_analyzer.py")
        spec = importlib.util.spec_from_file_location("archive_bloat_analyzer", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Build a synthetic grayscale-in-RGBA PNG zip (noisy grayscale pixels stored as 4-channel RGBA)
        import numpy as np

        rng = np.random.default_rng(12345)
        zip_path = os.path.join(self.media_root, "synthetic_rgba_gray.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            for i in range(4):
                gray = rng.integers(0, 256, size=(800, 600), dtype=np.uint8)
                rgba = np.stack([gray, gray, gray, np.full_like(gray, 255)], axis=-1)
                im = Image.fromarray(rgba, mode="RGBA")
                buf = io.BytesIO()
                im.save(buf, format="PNG", compress_level=0)
                zf.writestr(f"{i:03d}.png", buf.getvalue())

        verdict = mod.analyze_archive(
            zip_path,
            samples=3,
            min_savings_pct=30.0,
            min_savings_mb=0.5,
            use_resdet=False,
        )
        self.assertTrue(verdict["flagged"])
        self.assertEqual(verdict["category"], "png_mode_bloat")
        self.assertEqual(verdict["recommended_action"], "convert_png_l")
        self.assertGreater(verdict["estimated_savings_bytes"], 0)
        self.assertIn("gray_in_rgb", verdict["mark_extra"])
        self.assertIn("useless_alpha", verdict["mark_extra"])

    def test_bloat_analyzer_recommends_optimize_png_for_poorly_compressed_pngs(self) -> None:
        import importlib.util

        import numpy as np

        script_path = os.path.join(settings.BASE_DIR, "scripts", "archive_bloat_analyzer.py")
        spec = importlib.util.spec_from_file_location("archive_bloat_analyzer", script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Black and white dithering already in L, stored without compression: nothing to gain from a mode change,
        # JPEG blurs it, but deflate shrinks it a lot.
        rng = np.random.default_rng(7)
        zip_path = os.path.join(self.media_root, "uncompressed_l.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            for i in range(4):
                pixels = (rng.random((800, 600)) > 0.5).astype(np.uint8) * 255
                buf = io.BytesIO()
                Image.fromarray(pixels, mode="L").save(buf, format="PNG", compress_level=0)
                zf.writestr(f"{i:03d}.png", buf.getvalue())

        verdict = mod.analyze_archive(zip_path, samples=3, min_savings_mb=0.5, use_resdet=False)
        self.assertTrue(verdict["flagged"], verdict["summary"])
        self.assertEqual(verdict["category"], "container_bloat")
        self.assertEqual(verdict["recommended_action"], "optimize_png")
        self.assertIn("png_poor_compression", verdict["mark_extra"])
        self.assertGreater(verdict["details"]["png_recompress_savings_pct"], 50)

        # Under the threshold it's clean.
        verdict = mod.analyze_archive(zip_path, samples=3, min_savings_mb=0.5, use_resdet=False, min_lossless_pct=99)
        self.assertFalse(verdict["flagged"])
