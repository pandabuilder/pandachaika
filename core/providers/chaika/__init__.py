from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from . import constants
    from .downloaders import PandaBackupHttpFileDownloader
    from .matchers import CleanTitleMatcher, FileSizeMatcher, HashMatcher, TitleMatcher, TitleMetaMatcher
    from .parsers import Parser
    from .settings import OwnSettings

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        matchers=(HashMatcher, TitleMatcher, CleanTitleMatcher, TitleMetaMatcher, FileSizeMatcher),
        downloaders=(PandaBackupHttpFileDownloader,),
        settings_class=OwnSettings,
        constants=constants,
    )
