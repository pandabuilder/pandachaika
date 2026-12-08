from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from . import constants, utilities
    from .downloaders import (
        ArchiveDownloader,
        FakeDownloader,
        HathDownloader,
        InfoDownloader,
        PandaChaikaDownloader,
        TorrentAPIDownloader,
        TorrentDownloader,
        UrlSubmitDownloader,
    )
    from .matchers import CoverMatcher, ImageMatcher, TitleGidMatcher, TitleMatcher
    from .parsers import Parser
    from .settings import OwnSettings

    return ProviderSpec(
        slug=constants.provider_name,
        home_page=constants.home_page,
        parsers=(Parser,),
        matchers=(CoverMatcher, ImageMatcher, TitleMatcher, TitleGidMatcher),
        downloaders=(
            ArchiveDownloader,
            TorrentDownloader,
            TorrentAPIDownloader,
            HathDownloader,
            InfoDownloader,
            FakeDownloader,
            UrlSubmitDownloader,
            PandaChaikaDownloader,
        ),
        settings_class=OwnSettings,
        resolve_url=utilities.resolve_url,
        constants=constants,
    )
