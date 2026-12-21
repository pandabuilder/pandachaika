import errno
import stat
from io import StringIO
from unittest.mock import patch

import paramiko
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from core.base.setup import Settings
from core.providers.panda.settings import OwnSettings as PandaSettings


def sftp_attr(name: str, mode: int, size: int = 0) -> paramiko.SFTPAttributes:
    attr = paramiko.SFTPAttributes()
    attr.filename = name
    attr.st_mode = mode
    attr.st_size = size
    return attr


class CheckRemoteConnectionsTest(SimpleTestCase):
    def setUp(self):
        self.settings = Settings(
            load_from_config={
                "general": {"download_handler": "remote", "download_ftp_torrent": "seedbox"},
                "ftps": {
                    "address": "ftp.local",
                    "user": "ftp_user",
                    "passwd": "ftp_secret_456",
                    "remote_torrent_dir": "/remote/torrent",
                },
                "ftp_configs": {
                    "seedbox": {
                        "protocol": "sftp",
                        "address": "seedbox.local:2222",
                        "user": "secret_user",
                        "passwd": "secret_password_123",
                    },
                },
                "providers": {},
            }
        )
        panda_settings = PandaSettings(self.settings, {})
        panda_settings.remote_hath_dir = "/remote/hath"
        self.settings.providers["panda"] = panda_settings

        patches = {
            "settings": patch("viewer.management.commands.check_remote_connections.crawler_settings", self.settings),
            "ssh": patch("core.downloaders.postdownload.paramiko.SSHClient"),
            "socket": patch("core.downloaders.postdownload.socket.create_connection"),
            "ftp": patch("core.downloaders.postdownload.FTP_TLS"),
        }
        started = {}
        for key, p in patches.items():
            started[key] = p.start()
            self.addCleanup(p.stop)
        self.ssh = started["ssh"].return_value
        self.sftp = self.ssh.open_sftp.return_value
        self.sftp.listdir_attr.return_value = [
            sftp_attr("123", stat.S_IFDIR | 0o755),
            sftp_attr("file.zip", stat.S_IFREG | 0o644, 10),
        ]
        self.ftp_cls = started["ftp"]
        self.ftp = self.ftp_cls.return_value
        self.ftp.mlsd.return_value = [("456", {"type": "dir"}), ("a.jpg", {"type": "file", "size": "5"})]

    def run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("check_remote_connections", *args, stdout=out)
        return out.getvalue()

    def test_checks_every_entry_with_its_protocol(self):
        output = self.run_command()

        # 'seedbox' over SFTP lists the torrent folder, 'default' (the 'ftps' section) over FTPS lists the H@H folder.
        self.assertIn("ftp_configs['seedbox'] - used for torrent", output)
        self.assertIn("protocol: sftp, server: seedbox.local:2222, user: secret_user", output)
        self.sftp.listdir_attr.assert_called_once_with("/remote/torrent")
        self.assertIn("torrent folder /remote/torrent: 1 folders, 1 files", output)

        self.assertIn("ftp_configs['default'] (from the 'ftps' section) - used for H@H", output)
        self.assertIn("protocol: ftps, server: ftp.local:21, user: ftp_user", output)
        self.ftp.cwd.assert_called_once_with(".")
        self.ftp.mlsd.assert_called_once_with(path="/remote/hath", facts=["type", "size"])
        self.assertIn("H@H folder /remote/hath: 1 folders, 1 files", output)

        self.assertIn("All 2 connection config(s) OK.", output)
        self.assertNotIn("secret_password_123", output)
        self.assertNotIn("ftp_secret_456", output)
        self.sftp.close.assert_called_once()
        self.ftp.close.assert_called_once()

    def test_named_entry_and_custom_paths(self):
        output = self.run_command("seedbox", "--path", "/elsewhere", "-v", "2")

        self.sftp.listdir_attr.assert_called_once_with("/elsewhere")
        self.assertIn("folder /elsewhere: 1 folders, 1 files", output)
        self.assertIn("123/", output)
        self.assertIn("file.zip", output)
        self.ftp_cls.assert_not_called()
        self.assertIn("All 1 connection config(s) OK.", output)

    def test_ftps_section_check(self):
        self.settings.ftp_configs["default"] = {"protocol": "sftp", "address": "other.local"}

        output = self.run_command("--ftps")

        self.assertIn("'ftps' section - not used", output)
        # Unused configs list both download folders.
        self.ftp.mlsd.assert_any_call(path="/remote/torrent", facts=["type", "size"])
        self.ftp.mlsd.assert_any_call(path="/remote/hath", facts=["type", "size"])
        self.assertIn("All 3 connection config(s) OK.", output)

    def test_connection_failure_shows_hint(self):
        self.ssh.connect.side_effect = paramiko.AuthenticationException("Authentication failed.")
        out = StringIO()

        with self.assertRaisesMessage(CommandError, "Failed: ftp_configs['seedbox']"):
            call_command("check_remote_connections", stdout=out)

        output = out.getvalue()
        self.assertIn("FAIL  could not connect: ConnectionError", output)
        self.assertIn("SSH authentication failed on seedbox.local:2222", output)
        self.assertNotIn("secret_password_123", output)
        # The other config is still checked.
        self.assertIn("H@H folder /remote/hath: 1 folders, 1 files", output)

    def test_missing_folder_is_a_warning(self):
        self.sftp.listdir_attr.side_effect = OSError(errno.ENOENT, "No such file")

        output = self.run_command("seedbox")

        self.assertIn("WARN  torrent folder /remote/torrent not found or not listable", output)
        self.assertIn("All 1 connection config(s) OK.", output)

    def test_unsupported_protocol_fails(self):
        self.settings.ftp_configs["seedbox"]["protocol"] = "scp"

        with self.assertRaisesMessage(CommandError, "Failed: ftp_configs['seedbox']"):
            self.run_command("seedbox")

    def test_unknown_entry(self):
        with self.assertRaisesMessage(CommandError, "Unknown ftp_configs entries: nope. Available: seedbox, default"):
            self.run_command("nope")

    def test_configs_of_local_handlers_are_not_used(self):
        self.settings.download_handler_hath = "local"

        output = self.run_command()

        self.assertIn("H@H transfers:     handler 'local'\n", output)
        self.assertIn("ftp_configs['default'] (from the 'ftps' section) - not used", output)

    def test_entry_torrent_dir_takes_priority(self):
        self.settings.ftp_configs["seedbox"]["remote_torrent_dir"] = "/seedbox/torrent"

        output = self.run_command("seedbox")

        self.sftp.listdir_attr.assert_called_once_with("/seedbox/torrent")
        self.assertIn("torrent folder /seedbox/torrent: 1 folders, 1 files", output)
