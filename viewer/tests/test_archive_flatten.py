import datetime
import io
import zipfile
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from core.base.process_pool import shutdown_process_pool
from core.base.utilities import calc_crc32
from viewer.models import (
    Archive,
    ArchiveBookmark,
    ArchiveGroup,
    ArchiveGroupEntry,
    ArchiveManageEntry,
    ArchiveReadSession,
    ArchiveTag,
    Image,
    Tag,
)
from viewer.services.archive_extraction import ArchiveExtractionService
from viewer.services.archive_flatten import ArchiveFlattenService
from viewer.services.archive_page_order import FOLDER_PAGE_ORDER_MARK, ArchivePageOrderService
from viewer.tests.support import ClassTempMediaMixin, image_bytes, make_user, run_task, zip_bytes
from workers.models import TaskQueue
from workers.result_summary import summarize_task


def png(color: int) -> bytes:
    return image_bytes((6, 8), (color, color, color), "PNG")


NESTED_MEMBERS = {
    "cover.png": png(10),
    "ch1.zip": zip_bytes({"001.png": png(20), "002.png": png(30)}),
    "ch2.zip": zip_bytes({"001.png": png(40)}),
}
# Pages in reading order (nested zips sort by their name, after "cover").
NESTED_PAGES = [png(20), png(30), png(40), png(10)]

FOLDER_MEMBERS = {"ch1/001.png": png(1), "ch1/002.png": png(2), "ch2/001.png": png(3)}


def make_archive(user: User, name: str, members: dict[str, bytes], ingest: bool = True, **fields) -> Archive:
    archive = Archive.objects.create(title=name, user=user, **fields)
    archive.zipped.save(f"{name}.zip", ContentFile(zip_bytes(members)), save=False)
    archive.save()
    if ingest:
        archive.ingest()
        archive.refresh_from_db()
    return archive


def page_bytes(archive: Archive) -> list[bytes]:
    pages = []
    for image in archive.image_set.order_by("position"):
        data = image.fetch_image_data(use_original_image=True)
        assert data is not None
        pages.append(data)
    return pages


class FlattenTestCase(ClassTempMediaMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.original_flatten = settings.CRAWLER_SETTINGS.flatten_nested_zips
        self.addCleanup(setattr, settings.CRAWLER_SETTINGS, "flatten_nested_zips", self.original_flatten)
        self.addCleanup(shutdown_process_pool)
        self.user = make_user("flatten_user", "modify_archive_tools", "manage_archive")


class IngestFlattenTests(FlattenTestCase):
    def test_new_archives_get_their_nested_zips_as_folders(self) -> None:
        settings.CRAWLER_SETTINGS.flatten_nested_zips = True
        archive = make_archive(self.user, "nested", NESTED_MEMBERS, crc32="DEADBEEF")

        with zipfile.ZipFile(archive.zipped.path) as flattened:
            self.assertEqual(sorted(flattened.namelist()), ["ch1/001.png", "ch1/002.png", "ch2/001.png", "cover.png"])
        self.assertEqual(archive.crc32, calc_crc32(archive.zipped.path))
        self.assertEqual(
            list(archive.image_set.order_by("position").values_list("zip_member", flat=True)),
            ["ch1/001.png", "ch1/002.png", "ch2/001.png", "cover.png"],
        )
        self.assertEqual(page_bytes(archive), NESTED_PAGES)
        self.assertEqual(archive.filecount, 4)
        self.assertFalse(archive.manage_entries.filter(mark_reason="found_nested_files").exists())

    def test_disabled_keeps_the_nested_zips(self) -> None:
        settings.CRAWLER_SETTINGS.flatten_nested_zips = False
        archive = make_archive(self.user, "kept", NESTED_MEMBERS)

        with zipfile.ZipFile(archive.zipped.path) as current_zip:
            self.assertIn("ch1.zip", current_zip.namelist())
        self.assertTrue(archive.manage_entries.filter(mark_reason="found_nested_files").exists())
        # Nested pages have no zip entry and are found by position, the top level page has one.
        self.assertEqual(
            list(archive.image_set.order_by("position").values_list("zip_member", flat=True)),
            [None, None, None, "cover.png"],
        )
        self.assertEqual(page_bytes(archive), NESTED_PAGES)

    def test_folders_are_read_folder_by_folder(self) -> None:
        archive = make_archive(self.user, "folders", FOLDER_MEMBERS)
        self.assertEqual(
            list(archive.image_set.order_by("position").values_list("zip_member", flat=True)),
            ["ch1/001.png", "ch1/002.png", "ch2/001.png"],
        )
        self.assertEqual(page_bytes(archive), [png(1), png(2), png(3)])

    def test_streamed_pages_use_the_stored_member(self) -> None:
        archive = make_archive(self.user, "stream", FOLDER_MEMBERS)
        image = archive.image_set.get(position=3)
        stream = ArchiveExtractionService.get_image_zip_stream(image)
        assert stream is not None
        generator, filename, content_type, size = stream
        self.assertEqual(b"".join(generator()), png(3))
        self.assertEqual((filename, content_type, size), ("001.png", "image/png", len(png(3))))


class FlattenArchiveTests(FlattenTestCase):
    def nested_archive(self, **fields) -> Archive:
        settings.CRAWLER_SETTINGS.flatten_nested_zips = False
        archive = make_archive(self.user, "nested", NESTED_MEMBERS, **fields)
        settings.CRAWLER_SETTINGS.flatten_nested_zips = True
        return archive

    def test_replaces_the_archive_and_keeps_its_data(self) -> None:
        archive = self.nested_archive(public=True, reason="kept reason")
        Archive.objects.filter(pk=archive.pk).update(create_date=timezone.now() - datetime.timedelta(days=30))
        archive.refresh_from_db()
        tag = Tag.objects.create(scope="artist", name="someone")
        ArchiveTag.objects.create(archive=archive, tag=tag, origin=ArchiveTag.ORIGIN_USER)
        group = ArchiveGroup.objects.create(title="Group", title_slug="group")
        ArchiveGroupEntry.objects.create(archive_group=group, archive=archive, position=1)
        bookmark = ArchiveBookmark.objects.create(user=self.user, archive=archive, start_position=2, end_position=3)
        now = timezone.now()
        ArchiveReadSession.objects.create(
            user=self.user, archive=archive, started=now, last_activity=now, last_position=2, max_position=3
        )
        ArchiveManageEntry.objects.create(
            archive=archive, mark_reason="note", mark_comment="hand written", origin=ArchiveManageEntry.ORIGIN_USER
        )
        # Pages edited by hand: the last page (cover) moved first, and the second page deleted.
        cover_sha1 = "a" * 40
        kept_phash = "0123456789abcdef"
        images = {image.archive_position: image for image in archive.image_set.all()}
        Image.objects.filter(pk=images[4].pk).update(position=1, sha1=cover_sha1)
        Image.objects.filter(pk=images[1].pk).update(position=2)
        Image.objects.filter(pk=images[3].pk).update(position=3, phash=kept_phash)
        images[2].delete()

        new_archive, error = ArchiveFlattenService.flatten_archive(archive, user=self.user, reason="cleanup")

        self.assertEqual(error, "")
        assert new_archive is not None
        archive.refresh_from_db()
        self.assertTrue(archive.is_recycled())
        self.assertIn(f"#{new_archive.pk}", archive.recycle_entry.reason)
        self.assertTrue(archive.recycle_entry.reason.startswith("cleanup"))

        with zipfile.ZipFile(new_archive.zipped.path) as flattened:
            self.assertNotIn("ch1.zip", flattened.namelist())
        self.assertEqual((new_archive.title, new_archive.reason, new_archive.public), ("nested", "kept reason", True))
        self.assertEqual(new_archive.create_date, archive.create_date)
        self.assertEqual((new_archive.filecount, new_archive.filesize), (archive.filecount, archive.filesize))
        self.assertEqual(new_archive.crc32, calc_crc32(new_archive.zipped.path))
        self.assertEqual(
            list(ArchiveTag.objects.filter(archive=new_archive).values_list("tag__name", "origin")),
            [("someone", ArchiveTag.ORIGIN_USER)],
        )

        new_images = list(new_archive.image_set.order_by("position"))
        self.assertEqual(
            [(image.position, image.zip_member) for image in new_images],
            [(1, "cover.png"), (2, "ch1/001.png"), (3, "ch2/001.png")],
        )
        self.assertEqual(new_images[0].sha1, cover_sha1)
        self.assertEqual(page_bytes(new_archive), [png(10), png(20), png(40)])
        self.assertEqual(new_images[2].phash, kept_phash)

        self.assertEqual(ArchiveGroupEntry.objects.get(archive_group=group).archive_id, new_archive.pk)
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.archive_id, new_archive.pk)
        self.assertTrue(ArchiveReadSession.objects.filter(archive=new_archive).exists())
        self.assertTrue(new_archive.manage_entries.filter(mark_reason="note").exists())
        self.assertFalse(new_archive.manage_entries.filter(mark_reason="found_nested_files").exists())

    def test_archives_without_nested_zips_are_skipped(self) -> None:
        archive = make_archive(self.user, "flat", FOLDER_MEMBERS)
        self.assertEqual(ArchiveFlattenService.flatten_archive(archive), (None, "The archive has no nested zips"))
        self.assertFalse(archive.is_recycled())

    def test_different_pages_leave_everything_as_it_was(self) -> None:
        archive = self.nested_archive()
        archive_count = Archive.objects.count()
        with patch("viewer.services.archive_flatten.check_same_pages", return_value="Page 1 is a different image"):
            new_archive, error = ArchiveFlattenService.flatten_archive(archive)
        self.assertIsNone(new_archive)
        self.assertIn("Page 1 is a different image", error)
        self.assertEqual(Archive.objects.count(), archive_count)
        self.assertFalse(archive.is_recycled())

    def test_manage_archives_shows_the_tools_with_the_permission(self) -> None:
        client = Client()
        client.force_login(self.user)
        content = client.get(reverse("viewer:manage-archives")).content.decode()
        self.assertIn('name="flatten_nested"', content)
        self.assertIn('name="fix_page_order"', content)
        client.force_login(make_user("no_tools_user", "manage_archive"))
        self.assertNotIn('name="flatten_nested"', client.get(reverse("viewer:manage-archives")).content.decode())

    def test_manage_archives_queues_and_runs_the_worker(self) -> None:
        archive = self.nested_archive()
        client = Client()
        client.force_login(self.user)
        client.post(reverse("viewer:manage-archives"), {f"sel-{archive.pk}": archive.pk, "flatten_nested": ""})

        task = run_task(TaskQueue.objects.get(task_type="flatten_nested_worker"))

        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.result)
        result = task.result or {}
        self.assertEqual(result["flattened"], 1)
        archive.refresh_from_db()
        self.assertTrue(archive.is_recycled())
        self.assertTrue(Archive.objects.filter(pk=result["new_archive_ids"][0]).exists())


class PageOrderTests(FlattenTestCase):
    def legacy_archive(self) -> Archive:
        """An archive numbered before zip_member existed: rows by position in the legacy listing, no entries."""
        archive = make_archive(self.user, "legacy", FOLDER_MEMBERS, ingest=False)
        archive.create_images(3)
        return archive

    def test_backfill_keeps_each_page_and_marks_interleaved_folders(self) -> None:
        archive = self.legacy_archive()
        before = page_bytes(archive)
        # The legacy order interleaves the folders.
        self.assertEqual(before, [png(1), png(3), png(2)])

        result = ArchivePageOrderService.backfill_zip_members(archive)

        assert result is not None
        self.assertEqual((result.filled, result.order_differs), (3, True))
        self.assertEqual(
            list(archive.image_set.order_by("position").values_list("zip_member", flat=True)),
            ["ch1/001.png", "ch2/001.png", "ch1/002.png"],
        )
        self.assertEqual(page_bytes(archive), before)
        mark = archive.manage_entries.get(mark_reason=FOLDER_PAGE_ORDER_MARK)
        self.assertIn("2 of 3 pages", mark.mark_comment)

    def test_fix_page_order_renumbers_folder_by_folder(self) -> None:
        archive = self.legacy_archive()
        ArchivePageOrderService.backfill_zip_members(archive)

        self.assertEqual(ArchivePageOrderService.fix_page_order(archive), "")

        self.assertEqual(page_bytes(archive), [png(1), png(2), png(3)])
        self.assertFalse(archive.manage_entries.filter(mark_reason=FOLDER_PAGE_ORDER_MARK).exists())

    def test_fix_page_order_refusals(self) -> None:
        archive = self.legacy_archive()
        self.assertIn("Store the zip entry of pages", ArchivePageOrderService.fix_page_order(archive))
        ArchivePageOrderService.backfill_zip_members(archive)
        Image.objects.filter(archive=archive, archive_position=1).update(position=9)
        self.assertEqual(ArchivePageOrderService.fix_page_order(archive), "The pages were reordered by hand")

    def test_command_backfills(self) -> None:
        archive = self.legacy_archive()
        flat = make_archive(self.user, "flat", {"1.png": png(1)})
        Image.objects.filter(archive=flat).update(zip_member=None)

        call_command("backfill_zip_members", stdout=io.StringIO())

        self.assertFalse(Image.objects.filter(archive__in=[archive, flat], zip_member__isnull=True).exists())
        self.assertTrue(archive.manage_entries.filter(mark_reason=FOLDER_PAGE_ORDER_MARK).exists())
        self.assertFalse(flat.manage_entries.filter(mark_reason=FOLDER_PAGE_ORDER_MARK).exists())

    def test_tools_page_runs_the_backfill_in_the_worker(self) -> None:
        archive = self.legacy_archive()
        client = Client()
        client.force_login(make_user("backfill_admin", superuser=True))

        response = client.post(reverse("viewer:tools-id", args=["backfill_zip_members"]), HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        task = TaskQueue.objects.get(task_type="zip_members_backfill_worker")
        self.assertEqual(client.get(reverse("viewer:tools")).context["active_tasks"]["backfill_zip_members"], task)
        duplicate = client.post(reverse("viewer:tools-api", args=["backfill_zip_members"]))
        self.assertIn("already running", duplicate.json()["error"])

        task = run_task(task)

        self.assertEqual(task.status, TaskQueue.Status.COMPLETED, task.result)
        self.assertEqual(
            task.result, {"archives": 1, "filled": 3, "interleaved": 1, "unreadable": 0, "remaining": 0}
        )
        self.assertFalse(archive.image_set.filter(zip_member__isnull=True).exists())
        summary = summarize_task(task)
        assert summary is not None
        self.assertEqual(summary.text, "1 archive: 3 pages filled, 1 with interleaved folders")

    def test_manage_archives_fix_page_order(self) -> None:
        archive = self.legacy_archive()
        ArchivePageOrderService.backfill_zip_members(archive)
        client = Client()
        client.force_login(self.user)
        client.post(reverse("viewer:manage-archives"), {f"sel-{archive.pk}": archive.pk, "fix_page_order": ""})

        task = run_task(TaskQueue.objects.get(task_type="fix_page_order_worker"))

        self.assertEqual((task.result or {})["fixed"], 1)
        self.assertEqual(page_bytes(archive), [png(1), png(2), png(3)])
