import os
import shutil
import stat
import struct
import tempfile
import zlib
from datetime import timedelta
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import py7zr
import rarfile
from django.test import TestCase, override_settings
from django.utils import timezone as django_tz

from core.base.setup import Settings
from core.base.utilities import convert_7z_to_zip, convert_rar_to_zip
from core.downloaders.postdownload import PostDownloader, TransferResult
from core.providers.panda.settings import OwnSettings as PandaSettings
from core.workers.download_progress import DownloadProgressChecker, TransferReason
from viewer.models import Archive, DownloadEvent, Gallery


def _rar4_block(head_type: int, flags: int, body: bytes, data: bytes = b"") -> bytes:
    head_size = 7 + len(body)
    header = struct.pack("<BHH", head_type, flags, head_size) + body
    crc = zlib.crc32(header) & 0xFFFF
    return struct.pack("<H", crc) + header + data


def write_test_rar(path: str, entries: list[tuple[str, bool, int, int, bytes]]) -> None:
    """Write a minimal valid RAR4 (stored, method 0x30) archive with explicit host_os and mode bits."""
    out = bytearray(b"Rar!\x1a\x07\x00")
    out += _rar4_block(0x73, 0x0000, b"\x00" * 6)
    for name, is_dir, host_os, attr, data in entries:
        name_bytes = name.encode("utf-8")
        flags = 0x8000 | (0x00E0 if is_dir else 0x0000)
        file_crc = zlib.crc32(data) & 0xFFFFFFFF
        body = (
            struct.pack("<LLBLLBBHL", len(data), len(data), host_os, file_crc, 0x58000000, 29, 0x30, len(name_bytes), attr)
            + name_bytes
        )
        out += _rar4_block(0x74, flags, body, data)
    out += _rar4_block(0x7B, 0x4000, b"")
    with open(path, "wb") as f:
        f.write(out)


def fake_process_success(archive):
    Archive.objects.filter(pk=archive.pk).update(crc32="ABCD1234")
    return True


class DownloadTransferTest(TestCase):
    """DownloadProgressChecker follows torrent/H@H downloads and transfers them when finished."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.media_dir = os.path.join(self.temp_dir, "media")
        self.torrent_dir = os.path.join(self.temp_dir, "torrents")
        self.hath_dir = os.path.join(self.temp_dir, "hath")
        for path in (self.media_dir, self.torrent_dir, self.hath_dir):
            os.makedirs(path)

        self.settings = Settings(load_from_disk=False)
        self.settings.MEDIA_ROOT = self.media_dir
        self.settings.download_handler = "local_copy"
        self.settings.torrent["download_dir"] = self.torrent_dir
        panda_settings = PandaSettings(self.settings, {})
        panda_settings.local_hath_folder = self.hath_dir
        self.settings.providers["panda"] = panda_settings

        self.web_queue = MagicMock()
        self.checker = DownloadProgressChecker(self.settings, web_queue=self.web_queue)
        # Run transfers inline instead of in the background pool.
        self.start_transfer = patch.object(
            self.checker,
            "_start_transfer",
            side_effect=lambda event, reason: self.checker.run_transfer(event.pk, reason),
        )

        media_override = override_settings(MEDIA_ROOT=self.media_dir)
        media_override.enable()
        self.addCleanup(media_override.disable)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def create_download(self, method, gid="123", filesize=0, download_id="abc"):
        gallery = Gallery.objects.create(gid=gid, provider="panda", title="Title", filesize=filesize)
        folder = "torrent" if method.startswith("torrent") else "hath"
        archive = Archive.objects.create(
            title="Title",
            zipped=f"galleries/{folder}/Title [{gid}].zip",
            crc32="",
            filesize=filesize,
            match_type=method,
            gallery=gallery,
            user=None,
        )
        event = DownloadEvent.objects.create(
            name=f"https://e-hentai.org/g/{gid}/token/",
            method=method,
            download_id=download_id,
            archive=archive,
            gallery=gallery,
        )
        return archive, event

    def write_torrent_file(self, gid="123", name="Title.zip"):
        os.makedirs(os.path.join(self.torrent_dir, gid), exist_ok=True)
        with ZipFile(os.path.join(self.torrent_dir, gid, name), "w") as zf:
            zf.writestr("001.jpg", b"image")

    def write_hath_folder(self, gid="123", data=b"0123456789"):
        folder = os.path.join(self.hath_dir, f"Title [{gid}]")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "001.jpg"), "wb") as f:
            f.write(data)
        with open(os.path.join(folder, "galleryinfo.txt"), "w") as f:
            f.write("info")

    def run_with_torrent_client(self, progress_result):
        client = MagicMock()
        client.connect.return_value = True
        client.get_download_progress.side_effect = lambda download_list: (
            progress_result(download_list) if callable(progress_result) else progress_result
        )
        with patch("core.workers.download_progress.get_torrent_client", return_value=client), self.start_transfer as start:
            self.checker.check_downloads()
        return start

    # Torrents

    def test_torrent_in_progress_only_updates_progress(self):
        _, event = self.create_download("torrent")
        start = self.run_with_torrent_client(lambda dl: [(dl[0][1], 40.0)])
        event.refresh_from_db()
        self.assertEqual(event.progress, 40.0)
        self.assertFalse(event.completed)
        start.assert_not_called()

    @patch.object(PostDownloader, "process_downloaded_archive", side_effect=fake_process_success)
    def test_torrent_finished_in_client_is_transferred(self, mock_process):
        archive, event = self.create_download("torrent")
        self.write_torrent_file()

        start = self.run_with_torrent_client(lambda dl: [(dl[0][1], 100.0)])

        start.assert_called_once()
        self.assertEqual(start.call_args.args[1], TransferReason.FINISHED)
        mock_process.assert_called_once()
        archive.refresh_from_db()
        self.assertTrue(os.path.isfile(archive.zipped.path))
        event.refresh_from_db()
        self.assertTrue(event.completed)
        self.assertFalse(event.failed)

    @patch.object(PostDownloader, "process_downloaded_archive", side_effect=fake_process_success)
    def test_torrent_removed_from_client_with_files_is_transferred(self, mock_process):
        _, event = self.create_download("torrent")
        self.write_torrent_file()

        start = self.run_with_torrent_client([])

        self.assertEqual(start.call_args.args[1], TransferReason.REMOVED_FROM_CLIENT)
        mock_process.assert_called_once()
        event.refresh_from_db()
        self.assertTrue(event.completed)
        self.assertFalse(event.failed)

    def test_torrent_removed_from_client_without_files_is_failed(self):
        archive, event = self.create_download("torrent")

        self.run_with_torrent_client([])

        event.refresh_from_db()
        self.assertTrue(event.failed)
        self.assertIn("removed from the client", event.error_message)
        archive.refresh_from_db()
        self.assertTrue(archive.binned)
        self.web_queue.enqueue_args_list.assert_not_called()

    def test_torrent_client_unreachable_keeps_download_in_progress(self):
        _, event = self.create_download("torrent")

        start = self.run_with_torrent_client(None)

        start.assert_not_called()
        event.refresh_from_db()
        self.assertFalse(event.completed)

    def test_transmission_ids_are_info_hashes_and_legacy_ids_still_work(self):
        from core.downloaders.torrent.transmission import Transmission

        client = Transmission()
        client.trans = MagicMock()
        added = MagicMock(id=7, hash_string="a" * 40)
        added.name = "Title"
        added.get_files.return_value = []
        client.trans.add_torrent.return_value = added
        self.assertEqual(client.add_torrent(b"data"), (True, "a" * 40))

        by_hash = MagicMock(id=7, hash_string="a" * 40, progress=50.0)
        legacy = MagicMock(id=3, hash_string="b" * 40, progress=20.0)
        client.trans.get_torrents.return_value = [by_hash, legacy]
        results = client.get_download_progress([("A" * 40, "new"), ("3", "old")])
        self.assertEqual(sorted(results), [("new", 50.0), ("old", 20.0)])

        client.trans.get_torrents.side_effect = Exception("down")
        self.assertIsNone(client.get_download_progress([("3", "old")]))

    # Torrent folder contents: whatever is inside <download dir>/<gid> is used, regardless of names

    def write_torrent_images(self, *parts, names=("001.jpg", "002.jpg")):
        folder = os.path.join(self.torrent_dir, *parts)
        os.makedirs(folder, exist_ok=True)
        for name in names:
            with open(os.path.join(folder, name), "wb") as f:
                f.write(b"image " + name.encode())

    def transfer_torrent(self, archive):
        with patch.object(PostDownloader, "process_downloaded_archive", return_value=True) as mock_process:
            result = PostDownloader(self.settings).transfer_torrent(archive)
        return result, mock_process

    def assert_zip_contents(self, archive, names):
        archive.refresh_from_db()
        with ZipFile(archive.zipped.path) as zf:
            self.assertEqual(sorted(zf.namelist()), sorted(names))

    def test_transfer_torrent_archive_named_unlike_archive(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_file(name="(C87) [Some Circle (Some Artist)] Different Name [English].zip")

        result, mock_process = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        mock_process.assert_called_once()
        self.assert_zip_contents(archive, ["001.jpg"])

    def test_transfer_torrent_root_folder_is_zipped(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_images("123", "Some Unrelated Folder Name")

        result, _ = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        self.assert_zip_contents(archive, ["001.jpg", "002.jpg"])

    def test_transfer_torrent_loose_images_are_zipped(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_images("123")

        result, _ = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        self.assert_zip_contents(archive, ["001.jpg", "002.jpg"])

    def test_transfer_torrent_archive_inside_root_folder(self):
        archive, _ = self.create_download("torrent")
        os.makedirs(os.path.join(self.torrent_dir, "123", "Folder"))
        self.write_torrent_file(gid=os.path.join("123", "Folder"), name="Other.cbz")

        result, _ = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        self.assert_zip_contents(archive, ["001.jpg"])

    def test_transfer_torrent_archive_with_extra_files(self):
        archive, _ = self.create_download("torrent")
        os.makedirs(os.path.join(self.torrent_dir, "123", "Folder"))
        self.write_torrent_file(gid=os.path.join("123", "Folder"), name="Title [ENG].zip")
        self.write_torrent_images("123", "Folder", names=("Thanks[x3n0] for UPload.txt", "info.nfo"))

        result, mock_process = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        mock_process.assert_called_once()
        self.assert_zip_contents(archive, ["001.jpg"])

    def test_transfer_torrent_extra_files_beside_root_folder_and_images(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_images("123", names=("readme.txt",))
        self.write_torrent_images("123", "Folder", names=("001.jpg", "002.png", "credits.txt"))

        result, _ = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        self.assert_zip_contents(archive, ["001.jpg", "002.png"])

    def test_transfer_torrent_only_extra_files_is_not_found(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_images("123", names=("readme.txt", "link.url"))

        self.assertEqual(self.transfer_torrent(archive)[0], TransferResult.NOT_FOUND)

    def test_transfer_torrent_partial_files_are_incomplete(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_images("123", names=("001.jpg", "002.jpg.!qB"))

        result, mock_process = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.INCOMPLETE)
        mock_process.assert_not_called()

    def test_transfer_torrent_ambiguous_contents_are_not_used(self):
        archive, _ = self.create_download("torrent")
        self.write_torrent_images("123", "First")
        self.write_torrent_images("123", "Second")
        self.assertEqual(self.transfer_torrent(archive)[0], TransferResult.NOT_FOUND)

        shutil.rmtree(os.path.join(self.torrent_dir, "123"))
        self.write_torrent_file(name="One.zip")
        self.write_torrent_file(name="Two.zip")
        self.assertEqual(self.transfer_torrent(archive)[0], TransferResult.NOT_FOUND)

    def test_transfer_torrent_missing_or_empty_folder_is_not_found(self):
        archive, _ = self.create_download("torrent")
        self.assertEqual(self.transfer_torrent(archive)[0], TransferResult.NOT_FOUND)
        os.makedirs(os.path.join(self.torrent_dir, "123"))
        self.assertEqual(self.transfer_torrent(archive)[0], TransferResult.NOT_FOUND)

    # H@H

    def test_hath_partial_folder_updates_progress(self):
        _, event = self.create_download("hath", filesize=20)
        self.write_hath_folder(data=b"0123456789")

        with self.start_transfer as start:
            self.checker.check_downloads()

        start.assert_not_called()
        event.refresh_from_db()
        self.assertEqual(event.progress, 50.0)
        self.assertFalse(event.completed)

    @patch.object(PostDownloader, "process_downloaded_archive", side_effect=fake_process_success)
    def test_hath_complete_folder_is_transferred(self, mock_process):
        archive, event = self.create_download("hath", filesize=10)
        self.write_hath_folder(data=b"0123456789")

        with self.start_transfer:
            self.checker.check_downloads()

        mock_process.assert_called_once()
        archive.refresh_from_db()
        with ZipFile(archive.zipped.path) as zf:
            self.assertEqual(zf.namelist(), ["001.jpg"])
        event.refresh_from_db()
        self.assertTrue(event.completed)
        self.assertEqual(event.progress, 100.0)

    def test_hath_folder_not_created_yet_keeps_waiting(self):
        _, event = self.create_download("hath", filesize=10)

        with self.start_transfer as start:
            self.checker.check_downloads()

        start.assert_not_called()
        event.refresh_from_db()
        self.assertFalse(event.completed)
        self.assertEqual(event.progress, 0.0)

    # Transfer outcomes

    @patch.object(PostDownloader, "process_downloaded_archive", return_value=False)
    def test_transfer_failing_validation_marks_download_failed(self, mock_process):
        _, event = self.create_download("hath", filesize=10)
        self.write_hath_folder(data=b"0123456789")

        self.checker.run_transfer(event.pk, TransferReason.FINISHED)

        event.refresh_from_db()
        self.assertTrue(event.failed)
        self.assertEqual(event.error_message, "Downloaded file failed validation")

    def test_transfer_error_is_retried_later(self):
        _, event = self.create_download("hath", filesize=10)

        with patch.object(PostDownloader, "transfer_archive", side_effect=ConnectionError("ftp down")):
            self.checker.run_transfer(event.pk, TransferReason.FINISHED)

        event.refresh_from_db()
        self.assertFalse(event.completed)
        self.assertTrue(self.checker._is_transferring(event))
        self.assertEqual(self.checker._transfers, {})

    def test_start_transfer_does_not_duplicate_running_transfer(self):
        _, event = self.create_download("hath", filesize=10)
        self.checker._executor = MagicMock()

        self.checker._start_transfer(event, TransferReason.FINISHED)
        self.checker._start_transfer(event, TransferReason.FINISHED)

        self.checker._executor.submit.assert_called_once()
        self.assertTrue(self.checker._is_transferring(event))

    def test_transfer_hath_reports_incomplete_folder(self):
        archive, _ = self.create_download("hath", filesize=100)
        self.write_hath_folder(data=b"0123456789")
        self.assertEqual(PostDownloader(self.settings).transfer_hath(archive), TransferResult.INCOMPLETE)

    # RAR / 7z conversion edge cases

    def test_transfer_torrent_rar_with_readonly_folder_and_restrictive_modes(self):
        archive, _ = self.create_download("torrent")
        self.settings.convert_others_to_zip = True
        self.settings.temp_directory_path = self.temp_dir
        os.makedirs(os.path.join(self.torrent_dir, "123"), exist_ok=True)
        rar_path = os.path.join(self.torrent_dir, "123", "[Jun] Princess [English][PSYN].rar")
        write_test_rar(
            rar_path,
            [
                # Windows folder with DOS_MODE_DIRECTORY (0x10) | DOS_MODE_READONLY (0x01) -> 0o555 on POSIX
                ("[Jun] Princess [English][PSYN]", True, rarfile.RAR_OS_WIN32, 0x11, b""),
                ("[Jun] Princess [English][PSYN]/001.jpg", False, rarfile.RAR_OS_WIN32, 0x20, b"img1"),
                # Unix folder with 0o555 and file with 0o000
                ("unix_ro", True, rarfile.RAR_OS_UNIX, 0o040555, b""),
                ("unix_ro/002.jpg", False, rarfile.RAR_OS_UNIX, 0o100000, b"img2"),
                ("__MACOSX/._001.jpg", False, rarfile.RAR_OS_UNIX, 0o100644, b"junk"),
            ],
        )

        result, mock_process = self.transfer_torrent(archive)

        self.assertEqual(result, TransferResult.PROCESSED)
        mock_process.assert_called_once()
        self.assert_zip_contents(archive, ["001.jpg", "002.jpg"])
        archive.refresh_from_db()
        with ZipFile(archive.zipped.path) as zf:
            self.assertEqual(zf.read("001.jpg"), b"img1")
            self.assertEqual(zf.read("002.jpg"), b"img2")

    def test_convert_rar_to_zip_bad_file_returns_minus_one_and_preserves_original(self):
        bad_path = os.path.join(self.temp_dir, "not_a_rar.zip")
        with open(bad_path, "wb") as f:
            f.write(b"not a rar")

        self.assertEqual(convert_rar_to_zip(bad_path, temp_path=self.temp_dir), -1)
        self.assertTrue(os.path.isfile(bad_path))
        self.assertFalse(os.path.exists(os.path.join(self.temp_dir, "not_a_rar.rar")))

    def test_convert_7z_to_zip_handles_restrictive_permissions_and_cleans_temp(self):
        src_dir = os.path.join(self.temp_dir, "src7z")
        sub_dir = os.path.join(src_dir, "ro_folder")
        os.makedirs(sub_dir)
        img_path = os.path.join(sub_dir, "001.jpg")
        with open(img_path, "wb") as f:
            f.write(b"7zimage")
        os.chmod(img_path, 0o444)
        os.chmod(sub_dir, 0o555)
        target_path = os.path.join(self.temp_dir, "converted.zip")
        staging_root = os.path.join(self.temp_dir, "staging7z")
        os.makedirs(staging_root)
        try:
            with py7zr.SevenZipFile(target_path, "w") as z7:
                z7.writeall(src_dir, arcname="")
        finally:
            os.chmod(sub_dir, 0o755)
            os.chmod(img_path, 0o644)

        self.assertEqual(convert_7z_to_zip(target_path, temp_path=staging_root), 0)
        with ZipFile(target_path) as zf:
            self.assertEqual(zf.namelist(), ["001.jpg"])
            self.assertEqual(zf.read("001.jpg"), b"7zimage")
        self.assertEqual(os.listdir(staging_root), [])
        self.assertEqual(stat.S_IMODE(os.stat(target_path).st_mode) & 0o600, 0o600)

    # Transfer retry backoff and max attempts

    def test_transfer_error_backs_off_and_marks_failed_after_max_attempts(self):
        archive, event = self.create_download("torrent")
        base_now = django_tz.now()
        expected_delays = [
            timedelta(minutes=5),
            timedelta(minutes=10),
            timedelta(minutes=20),
            timedelta(minutes=40),
        ]

        with patch.object(PostDownloader, "transfer_archive", side_effect=PermissionError("Permission denied")):
            for attempt_idx, expected_delay in enumerate(expected_delays, start=1):
                with patch("core.workers.download_progress.django_tz.now", return_value=base_now):
                    self.checker.run_transfer(event.pk, TransferReason.FINISHED)
                event.refresh_from_db()
                self.assertFalse(event.completed)
                self.assertFalse(event.failed)
                self.assertEqual(event.attempts, attempt_idx)
                self.assertEqual(event.max_attempts, self.checker.TRANSFER_MAX_ATTEMPTS)
                self.assertEqual(event.error_message, "Permission denied")
                self.assertEqual(self.checker._retry_after[event.pk], base_now + expected_delay)

            # Final attempt marks the download as failed and recycles the empty archive.
            with patch("core.workers.download_progress.django_tz.now", return_value=base_now):
                self.checker.run_transfer(event.pk, TransferReason.FINISHED)

        event.refresh_from_db()
        archive.refresh_from_db()
        self.assertTrue(event.completed)
        self.assertTrue(event.failed)
        self.assertEqual(event.status, DownloadEvent.Status.FAILED)
        self.assertEqual(event.attempts, self.checker.TRANSFER_MAX_ATTEMPTS)
        self.assertIn("Transfer failed after 5 attempts", event.error_message)
        self.assertIn("Permission denied", event.error_message)
        self.assertTrue(archive.binned)
        self.assertNotIn(event.pk, self.checker._retry_after)
        self.assertNotIn(event.pk, self.checker._retry_counts)

    def test_transfer_retry_delay_is_capped(self):
        self.assertEqual(self.checker._next_retry_delay(1), timedelta(minutes=5))
        self.assertEqual(self.checker._next_retry_delay(2), timedelta(minutes=10))
        self.assertEqual(self.checker._next_retry_delay(3), timedelta(minutes=20))
        self.assertEqual(self.checker._next_retry_delay(4), timedelta(minutes=40))
        self.assertEqual(self.checker._next_retry_delay(5), timedelta(hours=1))
        self.assertEqual(self.checker._next_retry_delay(10), timedelta(hours=1))

    def test_transfer_not_found_eventually_marks_failed(self):
        archive, event = self.create_download("torrent")
        self.checker.TRANSFER_MAX_ATTEMPTS = 2

        with patch.object(PostDownloader, "transfer_archive", return_value=TransferResult.NOT_FOUND):
            self.checker.run_transfer(event.pk, TransferReason.FINISHED)
            event.refresh_from_db()
            self.assertFalse(event.failed)
            self.assertEqual(event.attempts, 1)

            self.checker.run_transfer(event.pk, TransferReason.FINISHED)

        event.refresh_from_db()
        archive.refresh_from_db()
        self.assertTrue(event.failed)
        self.assertTrue(event.completed)
        self.assertIn("not found complete", event.error_message)
        self.assertTrue(archive.binned)

    def test_transfer_attempt_count_persists_across_checker_restart(self):
        _, event = self.create_download("torrent")
        event.attempts = DownloadProgressChecker.TRANSFER_MAX_ATTEMPTS - 1
        event.save(update_fields=["attempts"])

        fresh_checker = DownloadProgressChecker(self.settings, web_queue=self.web_queue)
        with patch.object(PostDownloader, "transfer_archive", side_effect=OSError("disk error")):
            fresh_checker.run_transfer(event.pk, TransferReason.FINISHED)

        event.refresh_from_db()
        self.assertTrue(event.failed)
        self.assertEqual(event.attempts, DownloadProgressChecker.TRANSFER_MAX_ATTEMPTS)
        self.assertIn("disk error", event.error_message)

    @patch.object(PostDownloader, "process_downloaded_archive", side_effect=fake_process_success)
    def test_transfer_recovery_after_transient_error_clears_error_and_retry_state(self, mock_process):
        _, event = self.create_download("hath", filesize=10)
        self.write_hath_folder(data=b"0123456789")

        with patch.object(PostDownloader, "transfer_archive", side_effect=ConnectionError("ftp down")):
            self.checker.run_transfer(event.pk, TransferReason.FINISHED)
        event.refresh_from_db()
        self.assertEqual(event.attempts, 1)
        self.assertEqual(event.error_message, "ftp down")

        self.checker.run_transfer(event.pk, TransferReason.FINISHED)

        event.refresh_from_db()
        self.assertTrue(event.completed)
        self.assertFalse(event.failed)
        self.assertEqual(event.error_message, "")
        self.assertNotIn(event.pk, self.checker._retry_after)
        self.assertNotIn(event.pk, self.checker._retry_counts)
