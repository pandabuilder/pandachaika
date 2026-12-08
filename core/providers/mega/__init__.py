from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from . import constants
    from .downloaders import MegaArchiveDownloader
    from .parsers import Parser
    from .settings import OwnSettings

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        downloaders=(MegaArchiveDownloader,),
        settings_class=OwnSettings,
        constants=constants,
    )
