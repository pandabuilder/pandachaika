import os
import subprocess
from unittest.mock import patch

from django.test import TestCase

from core.base.setup import Settings
from core.base.setup_utilities import GeneralUtils
from core.base.types import GalleryData
from core.providers.generic.downloaders import GenericGalleryDLDownloader
from core.providers.nexus.downloaders import GalleryDLDownloader as NexusGalleryDLDownloader
from viewer.tests.support import temp_dir


class GalleryDLDownloaderArgumentSafetyTests(TestCase):
    def setUp(self) -> None:
        self.temp_root = temp_dir(self)
        self.media_root = temp_dir(self)
        os.makedirs(os.path.join(self.media_root, "generic"), exist_ok=True)

        self.app_settings = Settings(load_from_disk=True)
        self.app_settings.temp_directory_path = self.temp_root
        self.app_settings.MEDIA_ROOT = self.media_root
        self.app_settings.gallery_dl.config_file = ""
        self.app_settings.gallery_dl.extra_arguments = ""
        self.gen_utils = GeneralUtils(self.app_settings)

    def _make_downloader(self, link: str, cls=GenericGalleryDLDownloader):
        downloader = cls(self.app_settings, self.gen_utils)
        downloader.own_settings.proxy = ""
        downloader.gallery = GalleryData(
            gid="123",
            provider=cls.provider,
            link=link,
            title="Sample Gallery",
        )
        return downloader

    def test_passes_end_of_options_marker_before_gallery_link(self) -> None:
        downloader = self._make_downloader("https://example.com/gallery/123")
        captured_cmd: list[str] = []
        captured_kwargs: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            captured_kwargs.update(kwargs)
            dest_dir = cmd[cmd.index("--dest") + 1]
            with open(os.path.join(dest_dir, "gallery.zip"), "wb") as fh:
                fh.write(b"zip")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with (
            patch("shutil.which", return_value="/usr/bin/gallery-dl"),
            patch("subprocess.run", side_effect=fake_run),
            patch("shutil.move"),
            patch.object(downloader, "create_download_event", return_value=None),
            patch("core.downloaders.handlers.get_zip_fileinfo_for_gallery", return_value=(128, 3)),
            patch("core.downloaders.handlers.calc_crc32", return_value="deadbeef"),
        ):
            downloader.start_download()

        self.assertEqual(downloader.return_code, 1)
        self.assertEqual(captured_kwargs.get("shell"), False)
        self.assertEqual(captured_cmd[0], "/usr/bin/gallery-dl")
        self.assertEqual(captured_cmd[-2:], ["--", "https://example.com/gallery/123"])

    def test_option_like_gallery_link_is_isolated_after_double_dash(self) -> None:
        malicious_link = "--exec=id"
        downloader = self._make_downloader(malicious_link)
        captured_cmd: list[str] = []

        def fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="Unsupported URL")

        with (
            patch("shutil.which", return_value="/usr/bin/gallery-dl"),
            patch("subprocess.run", side_effect=fake_run),
            patch.object(downloader, "create_download_event", return_value=None),
        ):
            downloader.start_download()

        self.assertEqual(downloader.return_code, 0)
        self.assertEqual(captured_cmd[-2:], ["--", malicious_link])
        self.assertNotIn(malicious_link, captured_cmd[:-1])

    def test_extra_arguments_are_parsed_with_shlex_split_in_subprocess_call(self) -> None:
        self.app_settings.gallery_dl.config_file = "/etc/gallery-dl/config.json"
        self.app_settings.gallery_dl.extra_arguments = (
            '--sleep 1-3 --cookies "/path/with spaces/cookies.txt" '
            "-o 'extractor.user-agent=Mozilla/5.0 (X11)'"
        )
        downloader = self._make_downloader("https://example.com/gallery/456")
        downloader.own_settings.proxy = "http://proxy.internal:8080"
        captured_cmd: list[str] = []

        def fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            dest_dir = cmd[cmd.index("--dest") + 1]
            with open(os.path.join(dest_dir, "gallery.zip"), "wb") as fh:
                fh.write(b"zip")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with (
            patch("shutil.which", return_value="/usr/bin/gallery-dl"),
            patch("subprocess.run", side_effect=fake_run),
            patch("shutil.move"),
            patch.object(downloader, "create_download_event", return_value=None),
            patch("core.downloaders.handlers.get_zip_fileinfo_for_gallery", return_value=(128, 3)),
            patch("core.downloaders.handlers.calc_crc32", return_value="deadbeef"),
        ):
            downloader.start_download()

        self.assertEqual(downloader.return_code, 1)
        dest_dir = captured_cmd[captured_cmd.index("--dest") + 1]
        self.assertEqual(
            captured_cmd,
            [
                "/usr/bin/gallery-dl",
                "--zip",
                "--dest",
                dest_dir,
                "--proxy",
                "http://proxy.internal:8080",
                "--config",
                "/etc/gallery-dl/config.json",
                "--sleep",
                "1-3",
                "--cookies",
                "/path/with spaces/cookies.txt",
                "-o",
                "extractor.user-agent=Mozilla/5.0 (X11)",
                "--",
                "https://example.com/gallery/456",
            ],
        )

    def test_extra_arguments_are_parsed_with_shlex_split(self) -> None:
        self.app_settings.gallery_dl.config_file = "/etc/gallery-dl/config.json"
        self.app_settings.gallery_dl.extra_arguments = (
            '--sleep 1-3 --cookies "/path/with spaces/cookies.txt" '
            "-o 'extractor.user-agent=Mozilla/5.0 (X11)'"
        )
        downloader = self._make_downloader("https://example.com/gallery/456")
        downloader.own_settings.proxy = "http://proxy.internal:8080"

        args = downloader.build_arguments("/tmp/dl-dir", "https://example.com/gallery/456")

        self.assertEqual(
            args,
            [
                "--zip",
                "--dest",
                "/tmp/dl-dir",
                "--proxy",
                "http://proxy.internal:8080",
                "--config",
                "/etc/gallery-dl/config.json",
                "--sleep",
                "1-3",
                "--cookies",
                "/path/with spaces/cookies.txt",
                "-o",
                "extractor.user-agent=Mozilla/5.0 (X11)",
                "--",
                "https://example.com/gallery/456",
            ],
        )

    def test_whitespace_only_extra_arguments_adds_no_tokens(self) -> None:
        self.app_settings.gallery_dl.extra_arguments = "   \t  "
        downloader = self._make_downloader("https://example.com/gallery/789")

        args = downloader.build_arguments("/tmp/dl-dir", "https://example.com/gallery/789")

        self.assertEqual(
            args,
            ["--zip", "--dest", "/tmp/dl-dir", "--", "https://example.com/gallery/789"],
        )

    def test_malformed_extra_arguments_fails_safely_and_cleans_temp_dir(self) -> None:
        self.app_settings.gallery_dl.extra_arguments = '--cookies "/path/unterminated'
        downloader = self._make_downloader("https://example.com/gallery/999")

        with (
            patch("shutil.which", return_value="/usr/bin/gallery-dl"),
            patch("subprocess.run") as mock_run,
            patch.object(downloader, "create_download_event") as mock_event,
            self.assertLogs("core.downloaders.handlers", level="ERROR") as log_cm,
        ):
            downloader.start_download()

        self.assertEqual(downloader.return_code, 0)
        self.assertEqual(downloader.fileDownloaded, 0)
        mock_run.assert_not_called()
        mock_event.assert_not_called()
        self.assertTrue(any("Invalid gallery_dl.extra_arguments" in msg for msg in log_cm.output))
        self.assertEqual(os.listdir(self.temp_root), [])

    def test_nexus_gallery_dl_downloader_inherits_argument_safety(self) -> None:
        self.app_settings.gallery_dl.extra_arguments = "-v --retries 2"
        downloader = self._make_downloader("-c /etc/passwd", cls=NexusGalleryDLDownloader)

        args = downloader.build_arguments("/tmp/dl-dir", "-c /etc/passwd")

        self.assertEqual(
            args,
            ["--zip", "--dest", "/tmp/dl-dir", "-v", "--retries", "2", "--", "-c /etc/passwd"],
        )
