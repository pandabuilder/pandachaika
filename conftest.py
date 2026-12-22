import contextlib
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True, scope="session")
def _scratch_media_root() -> Iterator[str]:
    """Nothing a test writes under MEDIA_ROOT may reach the configured media folder, so the whole run gets its own,
    removed at the end. Tests that look at what's in MEDIA_ROOT still get an empty one each (``TempMediaMixin``)."""
    from viewer.tests.support import enter_temp_media_root

    with contextlib.ExitStack() as stack:
        yield enter_temp_media_root(stack.callback, prefix="panda-test-run-media-")


@pytest.fixture(autouse=True)
def _no_periodic_settings_checks() -> Iterator[None]:
    """Keep the settings checks of ``ConfigReloadMiddleware`` out of the tests' requests.

    They run at most every few seconds, so their two queries landed on a random request and broke the tests that count
    queries. Forced checks (what the settings and crawler pages do) still run.
    """
    from django.conf import settings

    crawler_settings = settings.CRAWLER_SETTINGS
    crawler_settings.config_checked_at = crawler_settings.crawler_defaults_checked_at = float("inf")
    yield
    # Crawler defaults saved by a test are rolled back with it: without the checks, they'd stay applied.
    if crawler_settings.crawler_defaults_version is not None:
        crawler_settings.apply_crawler_defaults({}, None)
