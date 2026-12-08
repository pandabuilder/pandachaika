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
