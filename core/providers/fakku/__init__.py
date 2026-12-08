from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from . import constants, utilities, wanted
    from .matchers import TitleMatcher
    from .parsers import Parser
    from .settings import OwnSettings

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        matchers=(TitleMatcher,),
        standard_downloaders=("fake", "info"),
        settings_class=OwnSettings,
        resolve_url=utilities.resolve_url,
        wanted_generator=wanted.wanted_generator,
        wanted_params=tuple(wanted.WANTED_PARAMS),
        constants=constants,
        reliable_filesize=False,
    )
