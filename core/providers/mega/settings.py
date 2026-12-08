from core.base.config_models import MegaProviderConfig
from core.base.types import ArchiveProviderSettings, _ProviderField


class OwnSettings(ArchiveProviderSettings):
    config_model_class = MegaProviderConfig
    config_model: MegaProviderConfig

    megadl_executable_path = _ProviderField[str]("general")
    megadl_executable_name = _ProviderField[str]("general")
    extra_megadl_arguments = _ProviderField[list[str]]("general")
