from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from core.base.types import ArchiveProviderSettings
    from . import constants, utilities
    from .downloaders import ArchiveDownloader, GalleryDLDownloader, InfoDownloader
    from .matchers import TitleMatcher
    from .parsers import Parser

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        matchers=(TitleMatcher,),
        downloaders=(ArchiveDownloader, InfoDownloader, GalleryDLDownloader),
        settings_class=ArchiveProviderSettings,
        resolve_url=utilities.resolve_url,
        constants=constants,
    )
