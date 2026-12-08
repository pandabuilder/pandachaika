from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from core.base.types import ProviderSettings
    from . import constants, utilities
    from .matchers import TitleMatcher
    from .parsers import Parser

    return ProviderSpec(
        slug=constants.provider_name,
        name=constants.friendly_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        matchers=(TitleMatcher,),
        standard_downloaders=("fake", "info"),
        settings_class=ProviderSettings,
        resolve_url=utilities.resolve_url,
        constants=constants,
    )
