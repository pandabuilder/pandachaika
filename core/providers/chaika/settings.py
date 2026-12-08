from core.base.config_models import ChaikaProviderConfig
from core.base.types import ArchiveProviderSettings, _ProviderField


class OwnSettings(ArchiveProviderSettings):
    config_model_class = ChaikaProviderConfig
    config_model: ChaikaProviderConfig

    url = _ProviderField[str]("general")
    metadata_url = _ProviderField[str]("general")
    feed_url = _ProviderField[str]("general")
    # Create the galleries from the crawled metadata, never download their archives.
    metadata_only = _ProviderField[bool]("general")
    # Create the galleries with their status in the crawled instance, instead of as normal.
    keep_source_status = _ProviderField[bool]("general")
