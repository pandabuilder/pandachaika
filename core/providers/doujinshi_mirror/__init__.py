"""A mirror of doujinshi.org (MugiMugi): the doujinshi-browser server, a read-only JSON API over a dump of the site.

Metadata only (like fakku): the parser and the wanted generator add galleries without archives, through the ``info``
(or ``fake``) downloader, and the title matcher links archives to its books.

The server has no fixed address, so it's configured with ``providers.doujinshi_mirror.general.url`` and nothing that is
stored depends on it: gids are the book ids (``mugi-B<id>``, the same as the old ``mugimugi`` provider, so a book is
recognised in both), gallery URLs are built from the current setting when shown, and thumbnails are stored with their
URL on the original image server (https://img.doujinshi.org/<size>/<bucket>/<id>.jpg), fetched from the current mirror
(``utilities.resolve_thumbnail_url``).
"""

from core.base.providers import ProviderSpec


def get_provider() -> ProviderSpec:
    from . import constants, utilities, wanted
    from .matchers import TitleMatcher
    from .parsers import Parser
    from .settings import OwnSettings

    return ProviderSpec(
        slug=constants.provider_name,
        name=constants.friendly_name,
        home_page=constants.home_page,
        description=constants.description,
        parsers=(Parser,),
        matchers=(TitleMatcher,),
        standard_downloaders=("fake", "info"),
        settings_class=OwnSettings,
        resolve_url=utilities.resolve_url,
        resolve_thumbnail_url=utilities.resolve_thumbnail_url,
        wanted_generator=wanted.wanted_generator,
        wanted_params=tuple(wanted.WANTED_PARAMS),
        constants=constants,
    )
