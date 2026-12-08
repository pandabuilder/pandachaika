from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from core.base.types import DownloadProviderSettings
    from . import constants, utilities
    from .downloaders import GenericArchiveDownloader, GenericGalleryDLDownloader, GenericTorrentDownloader
    from .parsers import GenericParser

    return ProviderSpec(
        slug=constants.provider_name,
        description=constants.description,
        parsers=(GenericParser,),
        downloaders=(GenericTorrentDownloader, GenericArchiveDownloader, GenericGalleryDLDownloader),
        settings_class=DownloadProviderSettings,
        resolve_url=utilities.resolve_url,
        constants=constants,
    )
