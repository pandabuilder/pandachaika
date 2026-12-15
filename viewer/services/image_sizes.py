"""Store the width and height of image files whose size wasn't stored.

Django reads an image file every time its row is loaded when the row's width/height fields are empty, and never
saves what it read. Rows saved without their size (older extractions, for instance) are slower to load for as long as
the size is missing.
"""

import logging
import typing

from django.db import models
from django.db.models import Q
from PIL import Image as PImage

logger = logging.getLogger(__name__)

BATCH_SIZE = 500


def _image_fields() -> list[tuple[type[models.Model], str]]:
    from viewer.models import Archive, Gallery, Image, Mention

    return [
        (Image, "thumbnail"),
        (Image, "image"),
        (Archive, "thumbnail"),
        (Gallery, "thumbnail"),
        (Mention, "thumbnail"),
        (Mention, "image"),
    ]


def read_image_size(path: str) -> tuple[int, int]:
    """The image's (width, height), read from its header."""
    with PImage.open(path) as im:
        return im.size


def backfill_image_sizes(
    activity_cb: typing.Callable[[], typing.Any] | None = None,
    is_cancelled: typing.Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Store the size of every image file whose width or height is empty. Rows whose file is missing or can't be
    read keep it empty. Safe to run again: only rows without a size are read."""
    totals = {"filled": 0, "missing": 0, "unreadable": 0}
    for model, field_name in _image_fields():
        field = model._meta.get_field(field_name)
        assert isinstance(field, models.ImageField)
        # Not in django-stubs.
        width_field: str = getattr(field, "width_field")
        height_field: str = getattr(field, "height_field")
        assert width_field and height_field
        pending = (
            model._default_manager.exclude(**{f"{field_name}__isnull": True})
            .exclude(**{field_name: ""})
            .filter(Q(**{f"{width_field}__isnull": True}) | Q(**{f"{height_field}__isnull": True}))
            .order_by("pk")
        )
        last_pk = 0
        while True:
            if is_cancelled is not None and is_cancelled():
                return totals
            if activity_cb is not None:
                activity_cb()
            # Rows that can't be read keep an empty size, so the batches move forward by pk.
            rows = list(pending.filter(pk__gt=last_pk).values_list("pk", field_name)[:BATCH_SIZE])
            if not rows:
                break
            last_pk = rows[-1][0]
            to_update = []
            for pk, name in rows:
                try:
                    width, height = read_image_size(field.storage.path(name))
                except FileNotFoundError:
                    totals["missing"] += 1
                    continue
                except (OSError, ValueError, PImage.DecompressionBombError) as e:
                    logger.warning("Could not read the size of %s (%s %s): %s", name, model.__name__, pk, e)
                    totals["unreadable"] += 1
                    continue
                to_update.append(model(pk=pk, **{width_field: width, height_field: height}))
            if to_update:
                model._default_manager.bulk_update(to_update, [width_field, height_field])
                totals["filled"] += len(to_update)
    return totals
