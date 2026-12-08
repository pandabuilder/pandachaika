from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from core.base.types import ProviderSettings
    from . import constants, wanted

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        settings_class=ProviderSettings,
        wanted_generator=wanted.wanted_generator,
        wanted_params=tuple(wanted.WANTED_PARAMS),
        constants=constants,
    )
