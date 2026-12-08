from core.base.config_models import DoujinshiMirrorProviderConfig
from core.base.types import ProviderSettings, _ProviderField


class OwnSettings(ProviderSettings):
    config_model_class = DoujinshiMirrorProviderConfig
    config_model: DoujinshiMirrorProviderConfig
    use_model_default_wait_timer = True

    # Base URL of the doujinshi-browser server, e.g. https://doujinshi.example.com/. Empty: provider disabled.
    url = _ProviderField[str]("general")
