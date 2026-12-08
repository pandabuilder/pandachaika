from core.base.config_models import FakkuProviderConfig
from core.base.types import ProviderSettings, _ProviderField


class OwnSettings(ProviderSettings):
    config_model_class = FakkuProviderConfig
    config_model: FakkuProviderConfig

    get_posted_date_from_feed = _ProviderField[bool]("general")
    get_posted_date_from_wayback = _ProviderField[bool]("general")
