from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from core.base.types import TorrentProviderSettings
    from . import constants, utilities
    from .downloaders import NyaaTorrentDownloader
    from .parsers import Parser

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        downloaders=(NyaaTorrentDownloader,),
        settings_class=TorrentProviderSettings,
        resolve_url=utilities.resolve_url,
        constants=constants,
    )
