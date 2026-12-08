"""Tests for the backup manifest and restore verification (viewer.services.backup_verification, backup_tools)."""

import json
import os
import random
import shlex
import typing
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from core.base.utilities import calc_crc32
from viewer.models import Archive, EventLog, Tag
from viewer.services.backup_verification import (
    FAIL,
    OK,
    WARN,
    build_manifest,
    sample_rows,
    secret_key_fingerprint,
    verify_restore,
)
from viewer.tests.factories import ArchiveFactory, TagFactory
from viewer.tests.support import TempMediaMixin, temp_dir


class BackupVerificationTests(TempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        cold = settings.CRAWLER_SETTINGS.cold_storage
        self.addCleanup(setattr, cold, "enable", cold.enable)
        self.addCleanup(setattr, cold, "local_prefix", cold.local_prefix)

    def make_archive(self, name: str, content: bytes = b"zip-content") -> Archive:
        path = os.path.join(self.media_root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return typing.cast(Archive, ArchiveFactory(zipped=name, filesize=len(content), crc32=calc_crc32(path)))

    def checks(self, report) -> dict[str, str]:
        return {c.name: c.status for c in report.checks}

    def test_manifest_contents(self):
        self.make_archive("galleries/a.zip")
        manifest = build_manifest()
        self.assertEqual(manifest["format"], 1)
        self.assertEqual(manifest["tables"]["viewer.archive"]["count"], 1)
        self.assertIsNotNone(manifest["tables"]["viewer.archive"]["max_id"])
        self.assertIn("auth.user", manifest["tables"])
        self.assertIn("0001_initial", manifest["migrations"]["viewer"])
        self.assertEqual(manifest["secret_key_fingerprint"], secret_key_fingerprint())
        self.assertNotIn(settings.SECRET_KEY, json.dumps(manifest))
        self.assertEqual(manifest["archives"]["with_file"], 1)
        self.assertEqual(manifest["archives"]["total_filesize"], len(b"zip-content"))

    def test_verify_passes_on_the_same_data(self):
        for i in range(3):
            self.make_archive(f"galleries/{i}.zip")
        report = verify_restore(build_manifest(), sample=10, check_crc32=True)
        self.assertTrue(report.ok, [(c.name, c.message) for c in report.failed])
        self.assertEqual(self.checks(report)["archive files"], OK)
        self.assertEqual(self.checks(report)["secret key"], OK)

    def test_missing_durable_rows_fail(self):
        archive = self.make_archive("galleries/a.zip")
        self.make_archive("galleries/b.zip")
        manifest = build_manifest()
        Archive.objects.filter(pk=archive.pk).delete()
        report = verify_restore(manifest, check_files=False)
        self.assertEqual(self.checks(report)["tables (durable)"], FAIL)
        self.assertFalse(report.ok)

    def test_lower_max_id_of_durable_table_fails_even_with_same_count(self):
        TagFactory()
        manifest = build_manifest()
        # Same count, but the newest rows of the manifest are gone (e.g. a stale dump).
        manifest["tables"]["viewer.tag"]["max_id"] += 100
        report = verify_restore(manifest, check_files=False)
        self.assertEqual(self.checks(report)["tables (durable)"], FAIL)

    def test_fewer_rows_in_other_tables_only_warn(self):
        EventLog.objects.create(action="test", reason="x")
        manifest = build_manifest()
        EventLog.objects.all().delete()
        report = verify_restore(manifest, check_files=False)
        self.assertEqual(self.checks(report)["tables (other)"], WARN)
        self.assertTrue(report.ok)

    def test_new_rows_after_manifest_are_fine(self):
        manifest = build_manifest()
        self.make_archive("galleries/new.zip")
        report = verify_restore(manifest, sample=10)
        self.assertTrue(report.ok, [(c.name, c.message) for c in report.failed])
        self.assertEqual(self.checks(report)["tables (newer rows)"], OK)

    def test_missing_migration_fails(self):
        manifest = build_manifest()
        manifest["migrations"]["viewer"].append("9999_from_the_future")
        report = verify_restore(manifest, check_files=False)
        self.assertEqual(self.checks(report)["migrations (manifest)"], FAIL)

    def test_other_secret_key_fails(self):
        manifest = build_manifest()
        with override_settings(SECRET_KEY="another-secret-key-that-is-long-enough-for-django-0123456789"):
            report = verify_restore(manifest, check_files=False)
        self.assertEqual(self.checks(report)["secret key"], FAIL)

    def test_unsupported_manifest_format(self):
        report = verify_restore({"format": 99})
        self.assertEqual(self.checks(report)["manifest"], FAIL)

    def test_missing_file_fails_unless_allowed(self):
        archive = self.make_archive("galleries/a.zip")
        self.make_archive("galleries/b.zip")
        os.remove(os.path.join(self.media_root, archive.zipped.name))
        report = verify_restore(sample=10)
        self.assertEqual(self.checks(report)["archive files"], FAIL)
        self.assertIn("galleries/a.zip", report.failed[0].details[0])
        report = verify_restore(sample=10, allow_missing=1)
        self.assertEqual(self.checks(report)["archive files"], WARN)
        self.assertTrue(report.ok)

    def test_deleted_files_are_not_checked(self):
        archive = self.make_archive("galleries/a.zip")
        os.remove(os.path.join(self.media_root, archive.zipped.name))
        Archive.objects.filter(pk=archive.pk).update(file_deleted=True)
        self.make_archive("galleries/b.zip")
        report = verify_restore(all_archives=True)
        self.assertEqual(self.checks(report)["archive files"], OK)

    def test_size_and_crc32_mismatch_fail(self):
        archive = self.make_archive("galleries/a.zip")
        Archive.objects.filter(pk=archive.pk).update(filesize=999)
        self.assertEqual(self.checks(verify_restore(sample=10))["archive files"], FAIL)

        Archive.objects.filter(pk=archive.pk).update(filesize=len(b"zip-content"), crc32="00000000")
        self.assertEqual(self.checks(verify_restore(sample=10))["archive files"], OK)
        self.assertEqual(self.checks(verify_restore(sample=10, check_crc32=True))["archive files"], FAIL)

    def test_cold_storage_archives_are_skipped(self):
        cold = settings.CRAWLER_SETTINGS.cold_storage
        cold.enable = True
        cold.local_prefix = "galleries/cold"
        ArchiveFactory(zipped="galleries/cold/galleries/a.zip", filesize=10)
        self.make_archive("galleries/b.zip")
        report = verify_restore(all_archives=True)
        archive_check = next(c for c in report.checks if c.name == "archive files")
        self.assertEqual(archive_check.status, OK)
        self.assertIn("1 in cold storage skipped", archive_check.message)
        self.assertEqual(build_manifest()["archives"]["cold_storage"], 1)

    def test_missing_thumbnail_only_warns(self):
        archive = self.make_archive("galleries/a.zip")
        Archive.objects.filter(pk=archive.pk).update(thumbnail="images/thumbs/missing.jpg")
        report = verify_restore(sample=10)
        self.assertEqual(self.checks(report)["archive thumbnails"], WARN)
        self.assertTrue(report.ok)

    def test_missing_media_root_fails(self):
        with override_settings(MEDIA_ROOT=os.path.join(self.media_root, "nope")):
            report = verify_restore()
        self.assertEqual(self.checks(report)["media root"], FAIL)

    def test_sample_rows_is_reproducible_and_unique(self):
        tags = [TagFactory() for _ in range(30)]
        qs = Tag.objects.all()
        first = [t.pk for t in sample_rows(qs, 10, random.Random(5))]
        second = [t.pk for t in sample_rows(qs, 10, random.Random(5))]
        self.assertEqual(first, second)
        self.assertEqual(len(first), len(set(first)))
        self.assertLessEqual(len(first), 10)
        self.assertGreater(len(first), 0)
        # A sample at least as big as the table returns every row.
        self.assertEqual(len(list(sample_rows(qs, 100, random.Random(1)))), len(tags))
        self.assertEqual(len(list(sample_rows(qs, None, random.Random(1)))), len(tags))
        self.assertEqual(list(sample_rows(Tag.objects.none(), 10, random.Random(1))), [])


class BackupToolsCommandTests(TestCase):
    def setUp(self) -> None:
        self.tmp = temp_dir(self, prefix="backup-tools-test-")

    def test_manifest_then_verify(self):
        manifest_path = os.path.join(self.tmp, "manifest.json")
        call_command("backup_tools", "manifest", "-o", manifest_path, stderr=StringIO())
        with open(manifest_path) as f:
            self.assertEqual(json.load(f)["format"], 1)

        out = StringIO()
        call_command("backup_tools", "verify", "-m", manifest_path, "--no-files", stdout=out)
        self.assertIn("Restore verification passed", out.getvalue())

        out = StringIO()
        call_command("backup_tools", "verify", "-m", manifest_path, "--no-files", "--json", stdout=out)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])

    def test_manifest_to_stdout(self):
        out = StringIO()
        call_command("backup_tools", "manifest", stdout=out)
        self.assertIn("viewer.archive", json.loads(out.getvalue())["tables"])

    def test_verify_failure_raises(self):
        manifest_path = os.path.join(self.tmp, "manifest.json")
        call_command("backup_tools", "manifest", "-o", manifest_path, stderr=StringIO())
        with open(manifest_path) as f:
            manifest = json.load(f)
        manifest["secret_key_fingerprint"] = "0" * 16
        with open(manifest_path, "w") as f:
            json.dump(manifest, f)
        with self.assertRaises(CommandError):
            call_command("backup_tools", "verify", "-m", manifest_path, "--no-files", stdout=StringIO())

    def test_unreadable_manifest(self):
        with self.assertRaises(CommandError):
            call_command("backup_tools", "verify", "-m", os.path.join(self.tmp, "missing.json"), stdout=StringIO())

    def test_shell_env_is_shell_quoted(self):
        db = settings.DATABASES["default"]
        out = StringIO()
        with override_settings(MEDIA_ROOT="/srv/media with space/"):
            call_command("backup_tools", "shell-env", stdout=out)
        lines = out.getvalue().splitlines()
        self.assertTrue(all(line.startswith("export ") for line in lines))
        values = dict(shlex.split(line[len("export ") :])[0].split("=", 1) for line in lines)
        self.assertEqual(values["PGDATABASE"], db["NAME"])
        self.assertEqual(values["PANDA_BACKUP_MEDIA_ROOT"], "/srv/media with space/")
        self.assertIn("PANDA_BACKUP_COLD_PREFIX", values)
