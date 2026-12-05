import typing

from core.base.types import ProviderSettings

from . import constants

if typing.TYPE_CHECKING:
    from core.base.setup import Settings


class OwnSettings(ProviderSettings):
    def __init__(self, global_settings: "Settings", config: dict[str, typing.Any]) -> None:
        super().__init__(global_settings, config)
        self.archive_dl_folder = global_settings.archive_dl_folder
        self.url = constants.base_url
        self.metadata_url = constants.base_url
        self.feed_url = constants.feed_url
        # Create the galleries from the crawled metadata, never download their archives.
        self.metadata_only = False
        # Create the galleries with their status in the crawled instance, instead of as normal.
        self.keep_source_status = False


def parse_config(global_settings: "Settings", config: dict[str, typing.Any]) -> "OwnSettings":

    settings = OwnSettings(global_settings, config)

    if "general" in config:
        if "url" in config["general"]:
            settings.url = config["general"]["url"]
        if "metadata_url" in config["general"]:
            settings.metadata_url = config["general"]["metadata_url"]
        if "feed_url" in config["general"]:
            settings.feed_url = config["general"]["feed_url"]
        if "metadata_only" in config["general"]:
            settings.metadata_only = bool(config["general"]["metadata_only"])
        if "keep_source_status" in config["general"]:
            settings.keep_source_status = bool(config["general"]["keep_source_status"])
    if "locations" in config:
        if "archive_dl_folder" in config["locations"]:
            settings.archive_dl_folder = config["locations"]["archive_dl_folder"]
    return settings
