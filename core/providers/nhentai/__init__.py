from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from core.base.types import TorrentProviderSettings
    from . import constants, utilities
    from .downloaders import InfoDownloader, TorrentDownloader, UrlSubmitDownloader
    from .matchers import TitleMatcher
    from .parsers import Parser

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        matchers=(TitleMatcher,),
        downloaders=(TorrentDownloader, InfoDownloader, UrlSubmitDownloader),
        settings_class=TorrentProviderSettings,
        resolve_url=utilities.resolve_url,
        constants=constants,
    )
