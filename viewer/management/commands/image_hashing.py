from __future__ import annotations

import argparse
import time
from typing import Any

from django.core.management.base import BaseCommand

from viewer.models import Archive, Gallery, Image
from viewer.services.compare import CompareObjectsService


class Command(BaseCommand):
    help = "Batch compute pHash thumbnail/page hashes via CompareObjectsService."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("-a", "--archive", required=False, action="store_true", help="Create for Archives.")
        parser.add_argument("-g", "--gallery", required=False, action="store_true", help="Create for Galleries.")
        parser.add_argument("-i", "--image", required=False, action="store_true", help="Create for Images.")
        parser.add_argument(
            "-f",
            "--force",
            required=False,
            action="store_true",
            help="Force recalculation for all rows. Otherwise run for missing pHashes only.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        start = time.perf_counter()
        force = bool(options["force"])

        targets: list[tuple[str, type[Archive] | type[Gallery] | type[Image]]] = []
        if options["archive"]:
            targets.append(("Archives", Archive))
        if options["gallery"]:
            targets.append(("Galleries", Gallery))
        if options["image"]:
            targets.append(("Images", Image))

        if not targets:
            self.stdout.write("Nothing to do, pass at least one target flag (--archive, --gallery, --image).")
            return

        for label, model in targets:
            stats = CompareObjectsService.batch_hash_thumbnails(model, force=force)
            self.stdout.write(
                f"Create pHashes for {stats['total']} {label} "
                f"(hashed: {stats['hashed']}, skipped: {stats['skipped']})"
            )

        end = time.perf_counter()
        self.stdout.write(
            self.style.SUCCESS(
                "Time taken (seconds, minutes): {0:.2f}, {1:.2f}".format(end - start, (end - start) / 60)
            )
        )
