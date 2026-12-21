import logging
import time
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from core.base.setup import Settings
from core.downloaders import postdownload
from core.downloaders.postdownload import (
    FTPSource,
    PostDownloader,
    SFTPSource,
    TransferSource,
    config_protocol,
    config_torrent_dir,
    parse_address,
)

crawler_settings = settings.CRAWLER_SETTINGS

FTPS_SECTION_KEY = "<ftps section>"
MAX_LISTED_NAMES = 20


class _CapturingHandler(logging.Handler):
    """Collects the warnings/errors (with their diagnostic hints) the transfer code logs while connecting."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class _CheckPostDownloader(PostDownloader):
    """PostDownloader whose connection configs come from a given mapping, so the plain 'ftps' section can be checked
    even when no ftp_configs entry points to it, without changing the loaded settings."""

    def __init__(self, settings: Settings, configs: dict[str, dict[str, Any]]) -> None:
        super().__init__(settings)
        self.configs = configs

    def connection_config(self, config_name: str) -> dict[str, Any] | None:
        return self.configs.get(config_name)


class Command(BaseCommand):
    verbosity = 1
    help = (
        "Check the remote connection configs used by the 'remote' download handler (the 'ftps' section and the "
        "'ftp_configs' entries): connect, log in and list the remote download folders, over FTPS or SFTP as each "
        "config's 'protocol' says. Read-only: nothing is transferred or changed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "names",
            nargs="*",
            help=(
                "ftp_configs entries to check. Default: every entry, which includes the names in "
                "download_ftp_torrent / download_ftp_hath (those not defined in ftp_configs use the 'ftps' section)."
            ),
        )
        parser.add_argument(
            "--ftps",
            action="store_true",
            help="Also check the 'ftps' section itself, even if no transfer uses it.",
        )
        parser.add_argument(
            "-p",
            "--path",
            action="append",
            default=[],
            help=(
                "Remote folder to list instead of the download folders (repeatable). Relative paths start at the "
                "login folder."
            ),
        )

    def handle(self, *args, **options):
        self.verbosity = options["verbosity"]
        ftp_configs: dict[str, dict[str, Any]] = crawler_settings.ftp_configs
        ftps_section = crawler_settings.ftps.to_dict()
        names: list[str] = options["names"] or list(ftp_configs.keys())

        unknown = [x for x in names if x not in ftp_configs]
        if unknown:
            raise CommandError(
                "Unknown ftp_configs entries: {}. Available: {}".format(
                    ", ".join(unknown), ", ".join(ftp_configs.keys()) or "(none)"
                )
            )

        configs = {name: ftp_configs[name] for name in names}
        # Key of the 'ftps' section check, apart from the entry names (it shows in the connection error logs).
        ftps_key = FTPS_SECTION_KEY
        if options["ftps"]:
            configs[ftps_key] = ftps_section
        if not configs:
            raise CommandError("No connection configs to check.")

        self.write_handlers()

        failed: list[str] = []
        for name, config in configs.items():
            label = "'ftps' section" if name == ftps_key else "ftp_configs['{}']".format(name)
            if name != ftps_key and config == ftps_section:
                label += " (from the 'ftps' section)"
            if not self.check_config(name, label, config, configs, options["path"]):
                failed.append(label)

        self.stdout.write("")
        if failed:
            raise CommandError("Failed: {}".format(", ".join(failed)))
        self.stdout.write(self.style.SUCCESS("All {} connection config(s) OK.".format(len(configs))))

    def write_handlers(self) -> None:
        handler = crawler_settings.download_handler
        torrent = crawler_settings.download_handler_torrent or handler
        hath = crawler_settings.download_handler_hath or handler
        self.stdout.write(
            "Torrent transfers: handler '{}'{}".format(
                torrent, ", config '{}'".format(crawler_settings.download_ftp_torrent) if torrent == "remote" else ""
            )
        )
        self.stdout.write(
            "H@H transfers:     handler '{}'{}".format(
                hath, ", config '{}'".format(crawler_settings.download_ftp_hath) if hath == "remote" else ""
            )
        )
        if "remote" not in (torrent, hath):
            self.stdout.write(self.style.WARNING("No transfer uses the 'remote' handler, these configs are unused."))

    def roles(self, name: str) -> list[str]:
        """Transfers that use this config: those whose handler is 'remote' and whose config name it is."""
        handler = crawler_settings.download_handler
        roles = []
        if (crawler_settings.download_handler_torrent or handler) == "remote" and (
            name == crawler_settings.download_ftp_torrent
        ):
            roles.append("torrent")
        if (
            crawler_settings.download_handler_hath or handler
        ) == "remote" and name == crawler_settings.download_ftp_hath:
            roles.append("H@H")
        return roles

    def folders_to_list(self, name: str, config: dict[str, Any], extra_paths: list[str]) -> list[tuple[str, str]]:
        """(description, remote path) pairs. The torrent folder is the config's 'remote_torrent_dir' (else the 'ftps'
        section's), the H@H folder comes from the panda provider whatever the config."""
        if extra_paths:
            return [("folder", path) for path in extra_paths]
        roles = self.roles(name)
        folders = []
        if "torrent" in roles or not roles:
            folders.append(("torrent folder", config_torrent_dir(crawler_settings, config)))
        panda = crawler_settings.providers.get("panda")
        hath_dir = getattr(panda, "remote_hath_dir", None) if panda else None
        if hath_dir and ("H@H" in roles or not roles):
            folders.append(("H@H folder", hath_dir))
        return folders

    def check_config(
        self,
        name: str,
        label: str,
        config: dict[str, Any],
        configs: dict[str, dict[str, Any]],
        extra_paths: list[str],
    ) -> bool:
        self.stdout.write("")
        roles = self.roles(name)
        self.stdout.write(
            self.style.MIGRATE_HEADING(
                "{}{}".format(label, " - used for {}".format(" and ".join(roles)) if roles else " - not used")
            )
        )
        try:
            protocol = config_protocol(config, label)
        except ValueError as e:
            self.stdout.write(self.style.ERROR("  FAIL  {}".format(e)))
            return False

        host, port = parse_address(config, 22 if protocol == "sftp" else 21)
        self.stdout.write(
            "  protocol: {}, server: {}:{}, user: {}".format(protocol, host, port, config.get("user") or "-")
        )
        if protocol == "sftp":
            if config.get("key_filename"):
                auth = "key file {}".format(config["key_filename"])
            elif config.get("passwd"):
                auth = "password"
            else:
                auth = "SSH agent / ~/.ssh keys"
            host_keys = (
                "not checked (no_certificate_check)"
                if config.get("no_certificate_check")
                else "~/.ssh/known_hosts"
                + (" + {}".format(config["known_hosts_file"]) if config.get("known_hosts_file") else "")
            )
            self.stdout.write("  auth: {}, host key: {}".format(auth, host_keys))
        else:
            self.stdout.write(
                "  certificate: {}".format("not checked" if config.get("no_certificate_check") else "checked")
            )

        capture = _CapturingHandler()
        postdownload.logger.addHandler(capture)
        source: TransferSource | None = None
        try:
            downloader = _CheckPostDownloader(crawler_settings, configs)
            start = time.perf_counter()
            try:
                # Root '.' is the login folder: FTP changes into it, and the folders below are listed by full path.
                source = (SFTPSource if protocol == "sftp" else FTPSource)(downloader, name, ".")
            except Exception as e:
                self.stdout.write(self.style.ERROR("  FAIL  could not connect: {}: {}".format(type(e).__name__, e)))
                for message in capture.messages:
                    self.stdout.write("        {}".format(message))
                return False
            self.stdout.write(
                self.style.SUCCESS("  OK    connected and logged in ({:.2f}s)".format(time.perf_counter() - start))
            )

            for description, path in self.folders_to_list(name, config, extra_paths):
                try:
                    entries = source.entries(path)
                except FileNotFoundError:
                    self.stdout.write(
                        self.style.WARNING("  WARN  {} {} not found or not listable".format(description, path))
                    )
                    continue
                except Exception as e:
                    self.stdout.write(
                        self.style.WARNING(
                            "  WARN  {} {} could not be listed: {}: {}".format(description, path, type(e).__name__, e)
                        )
                    )
                    continue
                folders = sum(1 for x in entries if x.is_dir)
                self.stdout.write(
                    self.style.SUCCESS(
                        "  OK    {} {}: {} folders, {} files".format(description, path, folders, len(entries) - folders)
                    )
                )
                if self.verbosity >= 2:
                    for entry in sorted(entries, key=lambda x: x.name)[:MAX_LISTED_NAMES]:
                        self.stdout.write("          {}{}".format(entry.name, "/" if entry.is_dir else ""))
                    if len(entries) > MAX_LISTED_NAMES:
                        self.stdout.write("          ... and {} more".format(len(entries) - MAX_LISTED_NAMES))
            return True
        finally:
            if source is not None:
                source.close()
            postdownload.logger.removeHandler(capture)
