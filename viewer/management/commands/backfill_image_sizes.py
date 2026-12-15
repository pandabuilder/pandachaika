from __future__ import annotations

import time
from typing import Any

from django.core.management.base import BaseCommand

from viewer.services.image_sizes import backfill_image_sizes


class Command(BaseCommand):
    help = (
        "Store the width and height of the image files saved without them (page images and thumbnails, archive, "
        "gallery and mention thumbnails). Without a stored size, the file is read every time its row is loaded. "
        "Files missing from disk keep an empty size. Safe to run again: only rows without a size are read. Also "
        'available in /tools/ as "Store missing image sizes".'
    )

    def handle(self, *args: Any, **options: Any) -> None:
        start = time.perf_counter()
        totals = backfill_image_sizes()
        self.stdout.write(
            self.style.SUCCESS(
                f"{totals['filled']} image sizes stored, {totals['missing']} files missing, "
                f"{totals['unreadable']} unreadable, in {time.perf_counter() - start:.1f}s"
            )
        )
